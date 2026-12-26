"""The residue census: every substrate the read paths touch, the saga step
that owns it in each scope, and the count that proves a saga left nothing.

`_CENSUS` is the one registry the census, the sagas' step lists and a
resumed saga's re-opened steps all read; `STEP_ONLY_TABLES` and
`NO_MEMORY_CONTENT` classify the rest of the schema. `CANONICAL_OWNER_TABLES`
classifies auth-owner registries erased by their private lifecycle, and
`TRANSIENT_TABLES` the tables a command keeps only while it runs. Two counts are not a
table's: `OBJECT_RESIDUE`, the scope's originals in the document bucket, which
re-opens `documents.tombstone`, and under the Postgres authority `PART_RESIDUE`, the
scope's compiler-tier upload parts there, which re-opens `code_index.purge`. A namespace
scope's census also counts `NONCURRENT_RESIDUE`, the erased originals a versioned bucket
keeps as noncurrent versions with no rule to expire them, which no step can delete.
`PERSON_ID_TABLES` names, for each table that can hold a person's identifiers, the
person erasure's step that erases them or why none does.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from clickhouse_connect.driver.exceptions import ClickHouseError

from server.core import authority_copy, ch_params, object_store, pg
from server.core.ch import decision_reads, sequential_reads
from server.core.errors import BACKEND_NOT_NOW, EgressRefused
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.erasure.domain.held_scope import HeldScope
from server.erasure.domain.receipts import NONCURRENT_RESIDUE, BucketReach
from server.erasure.domain.scopes import (
    MEMORY_PRINCIPALS,
    RESOLVER,
    SESSION_NAMESPACE_COLUMNS,
    WRITER,
    parse_session_scope,
    session_columns,
)
from server.erasure.store import memory_names, steps_held
from server.erasure.store.mutations import (
    DOC_FILTER_KINDS,
    count_deadline,
    doc_filter_scope,
    doc_filter_sql,
    namespaces_of,
    ns_list_predicate,
    recorded_at,
)
from server.erasure.store.predicates import (
    ANSWER_NS_EQ,
    CHANGE_REQUEST_DECIDED,
    CHANGE_REQUEST_PERSON,
    CODE_CALLER_UP_TO,
    CONSENT_NS,
    CONSENT_PERSON,
    CORRECTION_PERSON,
    DECISION_PERSON,
    DOCUMENT_PERSON,
    DRAFT_PERSON,
    EDGE_NS_EQ,
    ENTITY_PAIR_PERSON,
    ENTITY_PERSON,
    ENTITY_PERSON_BRANCHES,
    FEEDBACK_NS_EQ,
    FEEDBACK_PERSON_UP_TO,
    HANDLE_CALLER_UP_TO,
    HOOK_CALLER_UP_TO,
    JOB_PERSON,
    LABEL_ACTOR,
    MIRROR_NS_EQ,
    MISS_ASKER,
    NS_EQ,
    ORG_IDENTITY_MEMBERS,
    ORPHAN_LEARNINGS,
    OUTSIDE_ROW_USER,
    PAYLOAD_UID,
    PERSON_TASKS,
    PROPOSAL_NS_EQ,
    RECEIPT_READER_UP_TO,
    REPORT_PERSON,
    RUN_INTENT_CALLER_UP_TO,
    RUN_READ_READER_UP_TO,
    RUN_ROW_CALLER_UP_TO,
    RUN_STATE_CALLER_UP_TO,
    SESSION_TURN_COPIES,
    STEWARD_OR_ACTOR,
    STRATA_NS_EQ,
    STRATA_PERSON_UP_TO,
    SUGGESTION_ERASED,
    SUGGESTION_PERSON,
    UID,
    USER_CHUNKS,
    USER_COMMUNITY_ROWS,
    USER_CONFLICT_RECORD_IDS,
    USER_DOC_EDGE_MATCH,
    USER_DOC_EDGES,
    USER_GRAPH_KEYS,
    USER_LIVE_SEARCH_NAMESPACES,
    USER_MEMORY_KEYS,
    USER_PARENT_KEYS,
    USER_PRECEDENT_KEYS,
    USER_PROMOTED,
    USER_RECORD_IDS,
    USER_SHARED_COPY_ROWS,
    USER_SUMMARIES,
    USER_SUMMARY_CHUNKS,
    USER_SUMMARY_IDS,
    USER_SUMMARY_VECTORS,
    USER_WINDOW_KEYS,
    session_pred,
    user_params,
)
from server.erasure.store.provider_copies import copy_residue
from server.erasure.store.speaker_code_rows import CODE_ROWS
from server.erasure.store.steps_item_links import (
    ALIAS_USER,
    END_USER,
    FACET_USER,
    LABEL_NS,
    LABEL_USER,
    LINK_USER,
    SPELLED,
)
from server.erasure.store.steps_labels import LABEL_SET_USER
from server.erasure.store.steps_memory import (
    PRINCIPAL_TABLES,
    SESSION_OUTCOME_TABLES,
    TERM_AGGREGATE_TABLES,
    catalog_rows_without_bytes,
    count_principals,
)
from server.erasure.store.steps_pg import (
    GONE_ROWS_KEYS,
    GOVERNANCE_OUTBOX_REASON,
    PG_CENSUS,
    GoneRows,
    count_upload_records_as_read,
    erased_message_terms,
    erased_messages,
    pg_census,
    pg_people,
    pg_people_args,
    pg_people_spellings,
    pg_residue,
)
from server.erasure.store.steps_proven import (
    PG_PROVEN_RESIDUE,
    PROVEN_RESIDUE,
    PROVEN_STEP,
    proven_records,
)
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.source_bindings import (
    NATIVE_ACCOUNT_BINDING,
    WORKER_ACCOUNT_ROWS,
    WORKER_HISTORY,
    worker_owner_rows,
)
from server.memory.domain.spelling_rollup_sql import TABLE as SPELLING_TABLE
from server.settings import settings

log = logging.getLogger(__name__)

# The census key of the scope's objects in the document bucket, and the step that owns them.
OBJECT_RESIDUE = "objects.document_originals"
_OBJECT_OWNER = "documents.tombstone"
# The same for the parts of the scope's compiler-tier uploads kept there.
PART_RESIDUE = "objects.code_scip_parts"
_PART_OWNER = "code_index.purge"

# A user scope's count of the memory versions of any writer that name the user as the
# principal of an act on the memory (`steps_memory.count_principals`), by census key
# (`<column>:<table>`, a column of `MEMORY_PRINCIPALS`), and the step that rewrites them,
# beside the `Substrate` entries of those tables, which count the user's own rows.
PRINCIPAL_RESIDUE = {f"{c}:{t}": t for t in PRINCIPAL_TABLES for c in MEMORY_PRINCIPALS}
_PRINCIPAL_OWNER = "memory_principals.scrub"
# Those of the writer and the resolver, counted on the memories `memory_names` reads.
_BY_MEMORY_RESIDUE = frozenset(f"{c}:{t}" for t in PRINCIPAL_TABLES for c in (WRITER, RESOLVER))

# Canonical sign-in owners are independent of namespace and end-user scopes.
# Their private lifecycle physically erases provider identity and credential history;
# sealed PII is counted here rather than exempted as non-memory configuration.
CANONICAL_OWNER_TABLES: dict[str, str] = {
    "loom.connected_accounts": "connected_accounts.erase",
}


# One census row per substrate: the user-scope predicate (None → namespace-only), and the
# saga step that owns it in each scope. The census counts every row in scope, a tombstoned
# one too, and zero is the only pass. The session scope counts only the rows with a
# `session_step`.
@dataclass(frozen=True)
class Substrate:
    table: str
    user_pred: str | None
    ns_step: str
    user_step: str | None
    # The namespace-scope predicate for a table the plain `namespace` column does not
    # scope alone: "1" counts org-wide (no namespace column), ANSWER_NS_EQ a code answer
    # asked in the namespace or quoting its memory; None → the namespace predicate.
    ns_pred: str | None = None
    # Counted with sequential consistency: a replica behind an acknowledged write would
    # count zero and pass the census with the row live.
    sequential: bool = False
    # The step that owns the table in the session scope; "" → not counted there. The
    # session's rows are found by `scopes.SESSION_TABLES`, or org-wide when `ns_pred` is
    # "1", or by `session_where` for a table that has no session column.
    session_step: str = ""
    session_where: str | None = None
    # The rows of the scope no count takes as residue (None: every row is).
    not_residue: str | None = None
    # The step that owns the table in the speaker scope; "" -> not counted there. A
    # speaker census is `speaker_saga.speaker_residue`, never a count of this table's
    # predicate.
    speaker_step: str = ""
    # Filled only under the Postgres authority: counted only there.
    pg_only: bool = False
    # The branches of a `user_pred` that ORs columns no one skip index serves together,
    # each counted in a statement of its own through its column's index; () -> counted
    # whole.
    user_branches: tuple[str, ...] = ()

    def counted_in(self, scope_type: str) -> bool:
        if self.pg_only and not pg.enabled():
            return False
        if scope_type == "session":
            return bool(self.session_step)
        if scope_type == "speaker":
            return bool(self.speaker_step)
        return scope_type == "namespace" or self.user_pred is not None

    def owner(self, scope_type: str) -> str | None:
        if scope_type == "session":
            return self.session_step or None
        if scope_type == "speaker":
            return self.speaker_step or None
        return self.ns_step if scope_type == "namespace" else self.user_step

    def predicate(self, scope_type: str) -> str | None:
        """The rows of a scope (namespace|user_id|session), one namespace's by
        `{ns:String}`; None when the scope does not count the table. A session's rows are
        found by `session_where`, by the columns `session_columns` names, in the namespace
        of the column `SESSION_NAMESPACE_COLUMNS` names, or org-wide for a substrate whose
        `ns_pred` is "1" (the transfer orgs)."""
        if not self.counted_in(scope_type):
            return None
        if scope_type == "session":
            if not self.session_step:
                return None
            if self.session_where is not None:
                return self.session_where
            if self.ns_pred == "1":
                return "1"
            ns_column = SESSION_NAMESPACE_COLUMNS.get(self.table, "namespace")
            return session_pred(*session_columns(self.table), namespace_column=ns_column)
        return (self.ns_pred or NS_EQ) if scope_type == "namespace" else self.user_pred

    def counted(self, scope_type: str) -> tuple[str, ...]:
        """The predicates a census of the scope counts the table's rows by, one statement
        each, whose counts sum to the rows of `predicate(scope_type)`: a user scope's
        `user_branches`, each without the rows of those before it, or the predicate whole;
        none when the scope does not count the table."""
        pred = self.predicate(scope_type)
        if pred is None:
            return ()
        if scope_type == "user_id" and self.user_branches:
            b = self.user_branches
            return tuple(p + "".join(f" AND NOT ({q})" for q in b[:i]) for i, p in enumerate(b))
        return (pred,)


_HOLDS_TEXT = "(answer != '' OR citations != '')"
# A negative entry holds only the question it was asked.
_HOLDS_QUESTION = "(answer != '' OR citations != '' OR question != '')"

# Every `loom.code_*` table keyed by (org, namespace) that `code_index.purge` deletes from:
# symbols, edges, files, forge mirrors, watermarks, caches. The step reads the set from
# `system.columns` at run time; this tuple is the static twin the registry classifies, and a
# unit test holds the two to the schema so a new code table is classified the day it lands.
# All of them are counted: the step closes when ClickHouse reports its mutation done, and a
# part restored from a backup can report done without deleting its rows, so the census is
# the only check that the rows are gone.
CODE_INDEX_TABLES: tuple[str, ...] = (
    "loom.code_call_sites_unresolved",
    "loom.code_caller_guards",
    "loom.code_chunks",
    "loom.code_chunks_prefix",
    "loom.code_commit_cache",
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
    "loom.code_search_memo",
    "loom.code_summaries",
    "loom.code_symbol_ids",
    "loom.code_symbol_names",
    "loom.code_symbol_stats",
    "loom.code_symbols",
    "loom.code_term_freq",
    "loom.code_test_facets",
    "loom.code_test_map",
    "loom.code_unit_risk",
    "loom.code_unit_signal",
)

# The code tables whose rows a change's author wrote, or that read a change by its author
# (`code_pr_decision_reads`, by the change's number): a person erasure's step for them
# strips the text of the rows of the code-host logins matched to the person, and its
# census (`speaker_saga.speaker_residue`) counts those that still hold text.
CODE_ROWS_STEP = "speaker.code_rows"
CODE_AUTHOR_TABLES: tuple[str, ...] = tuple(CODE_ROWS)

_CENSUS: tuple[Substrate, ...] = (
    # Sealed provider setup is namespace configuration; retirement fences writers
    # before the settled deletion, including historical credential versions.
    Substrate("loom.knowledge_source_push", None, "knowledge_source_push.delete", None),
    # A live source's specs: an admin's operation definitions, card text and golden
    # parameters, deleted with the namespace beside the registrations.
    Substrate("loom.live_specs", None, "live_sources.delete", None),
    # In the user scope `memory.tombstone` only stamps these rows, which the later steps
    # read the user's keys from; `memory.retire` owns them and deletes them.
    # A live summary built from the user's memories counts too: `memory.retire` retires
    # one written since `consolidated.tombstone`.
    Substrate(
        "loom.memory",
        f"({UID} OR {USER_SUMMARIES})",
        "memory.tombstone",
        "memory.retire",
        speaker_step="speaker.decisions",
    ),
    # In the user scope, the shared copies promoted from the user's memories or from a
    # summary of them, which hold the full value. `memory.retire` owns them there, with
    # their history and search rows: on a rerun for a copy promoted since, it reads the
    # copy's namespace before deleting it, then rebuilds that namespace's spelling counts.
    Substrate("loom.shared", USER_PROMOTED, "shared.tombstone", "memory.retire"),
    # Every version of a shared copy, which a read at a past record time serves from. In
    # the user scope the count is of the rows the step deletes: the copies promoted from
    # the user's own memories and those promoted from a summary of them. The summaries
    # are read at census time from loom.memory's tombstoned rows, their history deleted:
    # a summary rebuilt without the user, which only the deleted history named, is not
    # counted, and once `memory.retire` has deleted them that half reads 0, as
    # `USER_CHUNKS` does. `shared_versions.delete` deletes them early; `memory.retire` owns
    # them in the user scope, with the copies.
    Substrate(
        "loom.shared_versions",
        USER_PROMOTED,
        "shared_versions.delete",
        "memory.retire",
    ),
    # In the user scope, the user's search rows, those of the summaries built from the
    # user's memories and those of the shared copies. `memory_embeddings.tombstone` deletes
    # them early; `memory.retire` owns them: on a rerun for a row written since, it reads
    # that row's namespace before deleting it, then rebuilds the namespace's spelling
    # counts.
    Substrate(
        "loom.memory_embeddings",
        f"({UID} OR {USER_SUMMARIES} OR {USER_SHARED_COPY_ROWS})",
        "memory_embeddings.tombstone",
        "memory.retire",
    ),
    # The user's history and that of the summaries built from the user's memories.
    Substrate(
        "loom.memory_versions",
        f"({UID} OR {USER_SUMMARIES})",
        "memory_versions.delete",
        "memory_versions.delete",
        speaker_step="speaker.decisions",
    ),
    Substrate(
        "loom.memory_code_links",
        UID,
        "code_links.delete",
        "code_links.delete",
    ),
    Substrate("loom.memory_code_link_queue", UID, "code_links.delete", "code_links.delete"),
    # The PRs and issues a memory's text names: its identity and key, no text.
    Substrate("loom.memory_event_refs", UID, "code_links.delete", "code_links.delete"),
    Substrate("loom.memory_instruction_refs", UID, "code_links.delete", "code_links.delete"),
    Substrate(
        "loom.working_memory",
        UID,
        "working_memory.tombstone",
        "working_memory.tombstone",
    ),
    Substrate(
        "loom.memory_evidence",
        UID,
        "raw_evidence.delete",
        "raw_evidence.delete",
        session_step="raw_evidence.delete",
    ),
    Substrate(
        "loom.memory_extraction_queue",
        UID,
        "raw_evidence.delete",
        "raw_evidence.delete",
        session_step="raw_evidence.delete",
    ),
    # User corrections hold a turn's excerpt and model text read from it.
    Substrate(
        "loom.memory_user_corrections",
        UID,
        "raw_evidence.delete",
        "raw_evidence.delete",
        session_step="raw_evidence.delete",
    ),
    # Suggestions hold a model's reason and quote about two rows and a decider's note: erased
    # with either end's writer, the decider and the capture writers.
    Substrate(
        "loom.memory_suggestion_jobs",
        JOB_PERSON,
        "link_suggestions.delete",
        "link_suggestions.delete",
        session_step="link_suggestions.delete",
    ),
    Substrate(
        "loom.memory_suggestions",
        SUGGESTION_ERASED,
        "link_suggestions.delete",
        "link_suggestions.delete",
        session_step="link_suggestions.delete",
    ),
    Substrate(
        "loom.memory_suggestion_rejections",
        SUGGESTION_PERSON,
        "link_suggestions.delete",
        "link_suggestions.delete",
        session_step="link_suggestions.delete",
    ),
    # A request holds the text and the reason an agent sent for a memory: erased with the
    # memory's user, the asker and either session. The user scope also counts the decisions
    # the user made, until the step replaces their name in them.
    Substrate(
        "loom.memory_change_requests",
        f"({CHANGE_REQUEST_PERSON} OR {CHANGE_REQUEST_DECIDED})",
        "change_requests.delete",
        "change_requests.delete",
        session_step="change_requests.delete",
    ),
    Substrate(
        "loom.memory_chunks",
        f"({USER_CHUNKS} OR {USER_SUMMARY_CHUNKS})",
        "memory_chunks.tombstone",
        "memory_chunks.tombstone",
    ),
    Substrate(
        "loom.memory_belief_sources",
        USER_PARENT_KEYS,
        "source_links.tombstone",
        "source_links.tombstone",
    ),
    Substrate(
        "loom.memory_chunk_sources",
        USER_PARENT_KEYS,
        "source_links.tombstone",
        "source_links.tombstone",
    ),
    Substrate(
        "loom.entity_triple_memories",
        USER_GRAPH_KEYS,
        "graph_links.delete",
        "graph_links.delete",
    ),
    Substrate(
        "loom.entity_triple_rows",
        f"({UID} OR {USER_SUMMARY_IDS})",
        "graph_links.delete",
        "graph_links.delete",
    ),
    Substrate(
        "loom.entity_edge_memories",
        USER_GRAPH_KEYS,
        "graph_links.delete",
        "graph_links.delete",
    ),
    Substrate(
        "loom.entity_edge_rows",
        f"({UID} OR {USER_SUMMARY_IDS})",
        "graph_links.delete",
        "graph_links.delete",
    ),
    Substrate(
        "loom.entity_type_rows",
        f"({UID} OR {USER_SUMMARY_IDS})",
        "graph_links.delete",
        "graph_links.delete",
    ),
    Substrate("loom.session_summaries", UID, "summaries.tombstone", "summaries.tombstone"),
    Substrate("loom.entity_summaries", UID, "summaries.tombstone", "summaries.tombstone"),
    Substrate("loom.memory_records", UID, "records.tombstone", "records.tombstone"),
    Substrate("loom.memory_record_versions", UID, "records.tombstone", "records.tombstone"),
    Substrate(
        "loom.memory_record_fields",
        USER_RECORD_IDS,
        "records.tombstone",
        "records.tombstone",
    ),
    Substrate(
        "loom.memory_record_conflicts",
        USER_CONFLICT_RECORD_IDS,
        "records.tombstone",
        "records.tombstone",
    ),
    Substrate("loom.derived_facts", UID, "derived_facts.delete", "derived_facts.delete"),
    # The usage fold's side table (keyed by identity + memory_key).
    Substrate(
        "loom.memory_reinforcement",
        UID,
        "memory_reinforcement.delete",
        "memory_reinforcement.delete",
    ),
    # The three derived tables reach the user scope through the keys of the window they
    # quote (cache, precedents) or the entities only the user's memories or summaries of
    # them linked (communities) — parent-key predicates, as for the graph links. Read at
    # census time from loom.memory's tombstoned rows and the edge links; once
    # `memory.retire` has deleted the memory rows the predicates read 0, as
    # `USER_CHUNKS` does.
    Substrate(
        "loom.entity_communities",
        USER_COMMUNITY_ROWS,
        "entity_communities.delete",
        "graph_links.delete",
    ),
    Substrate(
        "loom.memory_ask_precedents",
        USER_PRECEDENT_KEYS,
        "ask_precedents.delete",
        "ask_precedents.delete",
    ),
    Substrate(
        "loom.llm_response_cache",
        USER_WINDOW_KEYS,
        "llm_response_cache.delete",
        "llm_response_cache.delete",
    ),
    # code.ask's answer cache: an answer asked in the namespace quotes its code, and one
    # that quoted memory excerpts names their namespace and keys. Every version holding
    # text counts in the namespace scope, its question included: a negative entry holds
    # no more, and a tombstone keeps the question.
    Substrate(
        "loom.code_answers",
        f"{USER_MEMORY_KEYS} AND {_HOLDS_TEXT}",
        "code_answers.delete",
        "code_answers.delete",
        ns_pred=f"{ANSWER_NS_EQ} AND {_HOLDS_QUESTION}",
    ),
    # User scope deletes the triples/edges only the user's memories (or summaries of
    # them) carried, through the link tables — but the census cannot count
    # them by user (no user axis), so they are namespace-only rows here.
    Substrate("loom.entity_edges", None, "entity_graph.delete", None),
    Substrate("loom.entity_triples", None, "entity_graph.delete", None),
    # The alias map holds names taken from memory text. Namespace axis only, as the edges:
    # a user erasure's `entity_names.prune` removes the names only the user's rows held,
    # judged while those rows exist, and counts what it deleted again itself, since a
    # census after the saga could no longer tell the user's names from anyone's.
    Substrate("loom.entity_canonical_map", None, "entity_canonical_map.tombstone", None),
    # The map's blocking keys hold the names it maps and parts of them. Namespace axis only,
    # as the map: `entity_names.prune` deletes a gone name's keys with its map rows.
    Substrate("loom.entity_name_keys", None, "entity_name_keys.delete", None),
    # Identity decisions: names, reasons and the principals that made and revoked them.
    # A namespace erasure deletes them; a user's replaces the user as either principal,
    # empties their words, and the decision stays as it is in force. The one-time pass's
    # entries the user's names alone gave are `entity_names.prune`'s, checked by it. A
    # decision made after the scrub is counted on any replica.
    Substrate(
        "loom.entity_decisions",
        DECISION_PERSON,
        "entity_decisions.delete",
        "entity_decisions.scrub",
        sequential=True,
    ),
    # Entity records: the identity rows of a namespace's entity kinds, written by catalogues
    # and identity streams, their match-key values keyed hashes only. A namespace erasure
    # deletes them; a user's or a person's deletes the person's records (those holding a
    # person key of one of their emails, or written under their user id) with the records
    # one hop joins to them, after the aliases, pairs and mention links that name them.
    Substrate(
        "loom.entity_records",
        ENTITY_PERSON,
        "entity_records.delete",
        "entity.erase_person",
        sequential=True,
        speaker_step="speaker.entities",
        user_branches=ENTITY_PERSON_BRANCHES,
    ),
    # Entity pairs: the suggestions the entity pass writes and the decisions namespace
    # admins make on entity addresses. A namespace erasure deletes them; a user's or a
    # person's deletes those naming the person's records, and a user's replaces the user
    # as the principal that decided or revoked another pair, empties their words, and that
    # decision stays in force.
    Substrate(
        "loom.entity_pairs",
        ENTITY_PAIR_PERSON,
        "entity_pairs.delete",
        "entity.erase_person",
        sequential=True,
        speaker_step="speaker.entities",
    ),
    # The entity boost's table, deleted by `entity_vectors.delete`.
    Substrate(
        "loom.entity_vectors",
        f"(user_id = {{uid:String}} OR {USER_PARENT_KEYS} OR {USER_SUMMARY_VECTORS})",
        "entity_vectors.delete",
        "entity_vectors.delete",
    ),
    # The readable tables the review found outside the census.
    Substrate(
        "loom.conversations",
        UID,
        "conversations.tombstone",
        "conversations.tombstone",
        session_step="conversations.tombstone",
    ),
    Substrate(
        "loom.conversation_threads",
        UID,
        "conversations.tombstone",
        "conversations.tombstone",
        session_step="conversations.tombstone",
    ),
    Substrate(
        "loom.conversation_embeddings",
        UID,
        "conversations.tombstone",
        "conversations.tombstone",
        session_step="conversations.tombstone",
    ),
    # The projection of the Postgres authority's message heads: a user's by saver.
    Substrate(
        "loom.conversation_states",
        UID,
        "conversations.tombstone",
        "conversations.tombstone",
        session_step="conversations.tombstone",
        pg_only=True,
    ),
    Substrate(
        "loom.context_blobs",
        UID,
        "context_blobs.tombstone",
        "context_blobs.tombstone",
    ),
    Substrate(
        "loom.session_briefs",
        UID,
        "session_briefs.delete",
        "session_briefs.delete",
    ),
    Substrate(
        "loom.session_brief_revisions",
        UID,
        "session_briefs.delete",
        "session_briefs.delete",
    ),
    Substrate(
        "loom.session_brief_marks",
        UID,
        "session_briefs.delete",
        "session_briefs.delete",
    ),
    Substrate(
        "loom.memory_exposures",
        UID,
        "memory_exposures.delete",
        "memory_exposures.delete",
    ),
    # Which revision of an item a read's answer carried: the namespace's items, and in
    # the user scope the reads that name the user (as the end user, the token's subject,
    # the person read for or an audience member) up to the second the erasure was recorded
    # in. The user's later calls keep adding rows. The private store holds the receipts of
    # mirrored and reserved items and of reads made while diagnostics were private. A
    # person erasure takes the receipts that name the person by an identifier that is no
    # Loom user id.
    Substrate(
        "loom.read_receipts",
        RECEIPT_READER_UP_TO,
        "read_receipts.delete",
        "read_receipts.delete",
        speaker_step="speaker.receipts",
    ),
    Substrate(
        "loom.read_receipts_private",
        RECEIPT_READER_UP_TO,
        "read_receipts.delete",
        "read_receipts.delete",
        speaker_step="speaker.receipts",
    ),
    # An answer's record names its asker and audience, and every namespace it read with the
    # items it cited there; a label holds its labeler's words. The namespace scope counts
    # the rows of answers asked in or reading the namespace (FEEDBACK_NS_EQ). The user
    # scope counts up to the second the erasure was recorded in, as receipts do: a person
    # who is still labelling keeps adding rows.
    Substrate(
        "loom.answer_feedback",
        FEEDBACK_PERSON_UP_TO,
        "answer_feedback.delete",
        "answer_feedback.delete",
        ns_pred=FEEDBACK_NS_EQ,
        sequential=True,
    ),
    # A decision stratum's rows name its owner and labellers and the items it sampled; a
    # label holds spans and dates, never an item's words. The namespace scope counts the
    # rows of the namespace's tasks and of items stored there (STRATA_NS_EQ), so a
    # mirror's erasure counts its items of the collection's task. The user scope counts up
    # to the second the erasure was recorded in, as answer feedback does.
    Substrate(
        "loom.decision_strata",
        STRATA_PERSON_UP_TO,
        "decision_strata.delete",
        "decision_strata.delete",
        ns_pred=STRATA_NS_EQ,
        sequential=True,
    ),
    # A run's record of the namespaces it read names the reader in `subjects`: a
    # namespace erasure deletes the reads of the namespace (an item's under its mirror), a
    # user's the reads the user made or that were made for them, a session's the reads of
    # the session, by the namespace its requests named as their own. A document's purge
    # deletes the reads of its address (`item`).
    Substrate(
        "loom.run_reads",
        RUN_READ_READER_UP_TO,
        "run_reads.delete",
        "run_reads.delete",
        session_step="run_reads.delete",
    ),
    # The usage ledger names, on an agent's label, the run and the principal that posted
    # it: a namespace erasure deletes the namespace's events, a user's scrubs the labels
    # the user posted (the counts stay, as the totals summed them).
    Substrate(
        "loom.memory_usage_events",
        LABEL_ACTOR,
        "memory_usage_events.delete",
        "memory_usage_events.scrub",
    ),
    Substrate("loom.search_trace_log", None, "search_trace_log.delete", None),
    Substrate("loom.search_misses", MISS_ASKER, "search_misses.delete", "search_misses.delete"),
    # A gap names no user, so the census counts it in the namespace scope only; the
    # user's search_misses.delete step also deletes the builds of the user's namespaces.
    Substrate("loom.knowledge_gaps", None, "knowledge_gaps.delete", None),
    # A report holds its reporter's words; the user scope also counts the reports the user
    # took, until the step clears their name from them.
    Substrate(
        "loom.knowledge_reports",
        REPORT_PERSON,
        "knowledge_reports.delete",
        "knowledge_reports.delete",
        sequential=True,
    ),
    # A correction holds references with revisions and hashes and the values its change
    # plan proposes, and names the people it rests on; the user scope also counts the
    # corrections the user decided, until the step clears their name from them.
    Substrate(
        "loom.corrections",
        CORRECTION_PERSON,
        "corrections.delete",
        "corrections.delete",
        sequential=True,
    ),
    # Who let which bot read as them, on which namespaces: identifiers, no memory content.
    # A consent whose newest version is in the scope is revoked first when live, then every
    # version deleted; one narrowed out of a namespace since keeps its newest version, and
    # only its older versions that name the namespace are deleted.
    Substrate(
        "loom.delegation_consents",
        CONSENT_PERSON,
        "delegation_consents.delete",
        "delegation_consents.delete",
        ns_pred=CONSENT_NS,
        sequential=True,
    ),
    # When each mirrored source last listed, under its mirror's name: names and times.
    Substrate("loom.knowledge_source_listings", None, "knowledge_source_listings.delete", None),
    # The catalogue's item names, counts and clocks of each source, a mirrored source's
    # under its mirror's name with the access lists its copies carry: derived, rebuilt by
    # the next refresh from the copies a person erasure rewrote, and gone after 7 days.
    Substrate("loom.knowledge_source_stats", None, "knowledge_source_stats.delete", None),
    # The catalogue index: each card's line (its configured name and admin text, an item's
    # name of a source shown to the whole namespace) and its vector, tombstones, and each
    # namespace's refresh marker, which holds a time alone.
    # Derived and rebuilt by the next refresh; no user's content, so no user step.
    Substrate("loom.knowledge_catalog_index", None, "knowledge_catalog_index.delete", None),
    # What each pass of a source did, in counts, codes and times, and the source's name;
    # a mirrored source's counts under its mirror's name: gone after 90 days.
    Substrate("loom.knowledge_source_passes", None, "knowledge_source_passes.delete", None),
    # Source-scoped ACL evidence, under the mirror: retain none after its erasure. The org
    # identity source's rows sit under no namespace (org scope), which no namespace erasure
    # reaches: a user erasure rewrites those naming the user without them and deletes every
    # older version that does, after writing the user's addresses `erased`, so no later
    # turn writes them back. Counted with sequential consistency, every version.
    Substrate(
        "loom.knowledge_group_members",
        ORG_IDENTITY_MEMBERS,
        "knowledge_group_members.delete",
        "org_identity_members.rewrite",
        sequential=True,
    ),
    # A replayed response body quotes whatever the op returned. The rows name the
    # org the call acted in, the caller's subject and no end user, and a namespace
    # only in what the answer records for its replay (`row_namespace`, the namespace
    # that held the row of a call addressed by a row's id, `handler_checks`, the
    # namespaces the call's handler checked, `served_namespaces`, the ones it noted it
    # served from, and `served_items`, the mirrors of the documents it served), so both
    # scopes clear and count the org's rows (a cache — the cost is one miss per retried
    # key); see delete_idempotency_by_user.
    Substrate(
        "loom.idempotency",
        "1",
        "idempotency.delete",
        "idempotency.delete",
        ns_pred="1",
    ),
    # A stored bundle of an instance transfer holds the org's rows of every scope, and an
    # import's map and plan name its subjects, so every scope counts the rows naming the
    # org's transfers, org-wide, and the step drops each such transfer whole.
    Substrate(
        "loom.instance_transfer_orgs",
        "1",
        "instance_transfers.drop",
        "instance_transfers.drop",
        ns_pred="1",
        sequential=True,  # a transfer indexed after the step's read must fail the census
        session_step="instance_transfers.drop",
    ),
    # A code call's trace and outcome rows, and a code hook's event rows: in the user scope
    # those filed under the user id or made with the user's token, up to the second the
    # erasure was recorded in (a call's `ts`, an event's `ingested_at`). The user's later
    # calls keep adding rows.
    Substrate(
        "loom.code_search_trace",
        CODE_CALLER_UP_TO,
        "code_search_trace.delete",
        "code_search_trace.delete",
    ),
    Substrate(
        "loom.code_search_outcome",
        CODE_CALLER_UP_TO,
        "code_search_trace.delete",
        "code_search_trace.delete",
    ),
    Substrate(
        "loom.code_hook_events",
        HOOK_CALLER_UP_TO,
        "code_search_trace.delete",
        "code_search_trace.delete",
    ),
    # The stored pages of live results cut to their reply budget: upstream rows and the
    # call that made them. In the user scope those filed under the user id or stored with
    # the user's token, up to the second the erasure was recorded in; the TTL drops the
    # rest, a whole part at a time, within 90 minutes of their expiry.
    Substrate(
        "loom.live_handles",
        HANDLE_CALLER_UP_TO,
        "live_handles.delete",
        "live_handles.delete",
    ),
    Substrate("loom.events", UID, "events.delete", "events.delete"),
    Substrate("loom.memory_drops", None, "memory_drops.delete", None),
    # memory.delete_version's owed checks: a row's identity and key, 30-day TTL.
    Substrate(
        "loom.delete_version_checks",
        UID,
        "delete_version_checks.delete",
        "delete_version_checks.delete",
    ),
    # Memory webhook events: a row's identity, key and id, never its text; read for 3
    # days, a day's part dropped within about 4 (the TTL drops whole parts). An
    # erasure's own memory.erased announcements (no key, user '-') and its notices to
    # source owners (a source's name and id, user '-') are not residue.
    Substrate(
        "loom.memory_webhook_outbox",
        UID,
        "memory_webhook_outbox.delete",
        "memory_webhook_outbox.delete",
        not_residue="event_type IN ('memory.erased', 'source.erasure_notice')",
    ),
    # Each entity's degree, by name. Namespace axis only, as the map: `entity_names.prune`
    # deletes a gone name's degree rows with its map rows.
    Substrate("loom.entity_degree", None, "entity_graph.delete", None),
    # In the user scope: a bot rule left with no supporter, and a curator's draft whose
    # missing-knowledge report is gone, each while it still holds its text.
    Substrate(
        "loom.learnings_queue",
        ORPHAN_LEARNINGS,
        "learnings_queue.delete",
        "learnings_queue.delete",
        # The predicate reads the reports: a replica behind an acknowledged one would
        # count the draft that answers it as residue.
        sequential=True,
    ),
    Substrate(
        "loom.learnings_supporters",
        UID,
        "learnings_queue.delete",
        "learnings_queue.delete",
    ),
    # A namespace's guide: free text its writers wrote about the namespace.
    Substrate("loom.namespace_guides", None, "namespace_guides.delete", None),
    # Who answers for a shared memory and each review of it: keys, principals and
    # content hashes. A namespace erasure deletes the namespace's rows; a user's blanks
    # the user as steward and as the principal that assigned or reviewed, and the item
    # stays, unassigned.
    Substrate(
        "loom.stewardship_events",
        STEWARD_OR_ACTOR,
        "stewardship.delete",
        "stewardship.scrub",
    ),
    # A decision's review records: who confirmed, corrected or marked it wrong, with their
    # reason and note, no decision text. A namespace erasure deletes the namespace's rows;
    # a user's replaces the user as the reviewer and clears their reason and note, and the
    # row stays.
    Substrate(
        "loom.decision_reviews",
        user_pred=LABEL_ACTOR,
        ns_step="decision_reviews.delete",
        user_step="decision_reviews.scrub",
        speaker_step="speaker.decisions",
    ),
    # A namespace's schema checks: the tables and columns its maintainers declared,
    # content hashes and principals, no memory or document text. A namespace erasure
    # deletes the namespace's rows; a user's replaces the user as the principal that
    # wrote a row, and the row stays.
    Substrate(
        "loom.knowledge_schema_checks",
        LABEL_ACTOR,
        "schema_checks.delete",
        "schema_checks.scrub",
        sequential=True,
    ),
    # A namespace's skills: the text of every revision its writers saved. No user
    # axis: `user_id` is '-' on every row.
    Substrate("loom.skills", None, "skills.delete", None),
    Substrate("loom.skill_reviews", None, "skills.delete", None),
    # A namespace's regression suites: cases its administrators wrote, which quote the
    # expected answers. No user axis: a user's erasure does not reach a case.
    Substrate("loom.knowledge_suites", None, "knowledge_suites.delete", None),
    # The results a runner recorded for a suite's cases: no case text, but `config`
    # values are free text the runner wrote. No user axis.
    Substrate("loom.knowledge_suite_results", None, "knowledge_suites.delete", None),
    # The draft cases writers filed for a suite: each holds a prompt and an expected
    # answer, and a dismissed draft's text stays until this step. No user axis: a
    # user's erasure does not reach a draft.
    Substrate("loom.knowledge_suite_drafts", None, "knowledge_suites.delete", None),
    # Task inbox plane: the brief and the notes quote source
    # and issue text; keyed on the inbox's owner namespace. Its user axis is the
    # reminder task, whose brief names the accounts that should act, and the question,
    # addressed to a person or posted by their token.
    Substrate("loom.tasks", PERSON_TASKS, "tasks.delete", "tasks.person_delete"),
    Substrate("loom.task_events", UID, "tasks.delete", "tasks.delete"),
    Substrate("loom.agent_runs", UID, "agent_runs.delete", "agent_runs.delete"),
    # A run's live state: in the user scope the rows of the user's runs, by user id or by
    # the run's person, up to the second the erasure was recorded in.
    Substrate(
        "loom.run_state",
        RUN_STATE_CALLER_UP_TO,
        "run_ledger.delete",
        "run_ledger.delete",
        session_step="run_ledger.delete",
    ),
    # The checks a run reported: in the user scope those of the runs filed under the user
    # id and those the user reported, up to the second the erasure was recorded in.
    Substrate(
        "loom.run_checks",
        RUN_ROW_CALLER_UP_TO,
        "run_ledger.delete",
        "run_ledger.delete",
        session_step="run_ledger.delete",
    ),
    # What a run is changing, the same way, by when each key was first reported.
    Substrate(
        "loom.run_intents",
        RUN_INTENT_CALLER_UP_TO,
        "run_ledger.delete",
        "run_ledger.delete",
        session_step="run_ledger.delete",
    ),
    # The commits and pull requests a run produced: in the user scope those of the runs
    # filed under the user id or whose person the user is, recorded up to the second the
    # erasure was recorded in.
    Substrate(
        "loom.code_run_links",
        RUN_ROW_CALLER_UP_TO,
        "run_ledger.delete",
        "run_ledger.delete",
        session_step="run_ledger.delete",
    ),
    Substrate("loom.operator_edges", None, "curation.tombstone", None),
    Substrate("loom.conflict_allowlist", None, "curation.tombstone", None),
    Substrate("loom.memory_categories", None, "curation.tombstone", None),
    Substrate(
        "loom.consolidation_runs",
        UID,
        "consolidation_runs.delete",
        "consolidation_runs.delete",
    ),
    # A failure's payload names its writer (a bulk write's identity).
    Substrate(
        "loom.memory_projection_failures",
        PAYLOAD_UID,
        "projection_failures.delete",
        "projection_failures.delete",
    ),
    # The repository index, counted for a namespace scope and owned by `code_index.purge`; no
    # user axis (the rows are the repository's, not a subject's). The change history names
    # its authors by their code-host logins, so a person erasure counts those tables too.
    *(
        Substrate(
            table,
            None,
            "code_index.purge",
            None,
            speaker_step=CODE_ROWS_STEP if table in CODE_AUTHOR_TABLES else "",
        )
        for table in CODE_INDEX_TABLES
    ),
    # The vocabulary refs anchored in a code namespace hold copies of its declaration heads
    # and member lines, no memory content: they leave with the code namespace, as its
    # index does. Its `namespace` column is the vocabulary's namespace, whose erasure
    # leaves them, as it leaves the vocabulary itself.
    Substrate(
        "loom.ontology_code_refs",
        None,
        "ontology_code_refs.purge",
        None,
        ns_pred="code_namespace = {ns:String}",
    ),
    # The knowledge plane: chunk text, and the whole documents with their uploaded
    # originals, every version. A user's are the ones they wrote (`user_id`), and the
    # documents that name them as the person who published a revision from a draft,
    # protected it or showed its hidden passages (`PERSON_COLUMNS`), whose names
    # `document_people.scrub` blanks; an original shared with another writer's document
    # stays, so originals are counted by namespace only.
    Substrate("loom.chunks", UID, "chunks.supersede", "chunks.supersede"),
    # The postings of loom.chunks: the words of each chunk's text and, on its chunk row,
    # its address and writer. A namespace counts every row; a user the chunk rows that
    # carry their `user_id`, as term rows carry none. A delete removes a chunk's term rows
    # first and its chunk row last, so a user's chunk row left reopens the step.
    Substrate("loom.chunk_terms", UID, "chunk_terms.erase", "chunk_terms.erase"),
    # The narrow coded copy of each chunk's vector under the chunk's identity, one row a
    # version. Deleted by row: by user through `user_bloom`, by namespace, by document
    # under legal holds.
    Substrate("loom.chunk_ivf", UID, "chunk_ivf.recentre", "chunk_ivf.recentre"),
    # Centroids are means of a scope's vectors, with no identity column, so no count
    # finds a user in them. A namespace erasure deletes them. The user and document
    # steps `chunk_ivf.recentre` recompute each cluster that holds an erased row from the
    # rows left before those rows are deleted (every cluster of a namespace that holds a
    # document of the user, since the copy's retention TTL takes rows unrecorded), then
    # delete every older generation, and delete and forget the clusters the copy
    # back-fill trained that no read serves yet.
    # A held namespace's are computed from the documents its holds keep, so its rows are
    # not counted (`steps_held.RETRAINED_TABLES`).
    Substrate("loom.vector_centroids", None, "vector_centroids.delete", None),
    Substrate(
        "loom.documents",
        f"({UID} OR {DOCUMENT_PERSON})",
        "documents.tombstone",
        "documents.tombstone",
        speaker_step="speaker.rewrite",
    ),
    Substrate("loom.document_blobs", None, "documents.tombstone", None),
    # Lineage edges of mined decisions: quotes are document text, and `speaker` and
    # `speaker_keys` the outcome quote's speaker label and person keys. Every row of the
    # scope counts. In the user scope the edges holding text of the user's documents count:
    # every edge is the extractor's (`user_id` '-'), so the user is found by
    # `doc_user_id` or through the documents; the scrub step stamps them
    # `cause = 'erasure'` with no text or speaker, and leaves the decision rows as they are.
    Substrate(
        "loom.decision_sources",
        user_pred=USER_DOC_EDGES,
        ns_step="decision_sources.delete",
        user_step="decision_sources.scrub",
        ns_pred=EDGE_NS_EQ,
        speaker_step="speaker.decisions",
    ),
    # Proposed versions of mined decisions awaiting review: a record and quotes of a
    # document, each quote with its speaker. A namespace's rows are its decisions' and
    # those quoting its documents; a user's, those quoting a document the user wrote, found
    # as the edges are. Every version goes. The speaker scope does not count the table: a
    # speaker erasure reaches a proposal only through its key, whose purge deletes the
    # key's proposals. No writer stores a proposal yet, and one needs the speaker erasure
    # to judge a proposal by its own quotes first.
    Substrate(
        "loom.decision_proposals",
        user_pred=USER_DOC_EDGE_MATCH,
        ns_step="decision_proposals.delete",
        user_step="decision_proposals.delete_by_user",
        ns_pred=PROPOSAL_NS_EQ,
    ),
    # What Loom derives from a document's text: its sections, frontmatter properties and
    # anchor warnings, and one row per anchor with the declaration as written. A user's
    # keys go whole, so every version counts.
    Substrate("loom.document_parses", UID, "living_documents.delete", "living_documents.delete"),
    Substrate("loom.document_anchors", UID, "living_documents.delete", "living_documents.delete"),
    # Turn maps: speaker labels, participants and their emails per document revision; a
    # user's keys go whole, so every version counts.
    Substrate(
        "loom.discussion_turns",
        user_pred=UID,
        ns_step="discussion_turns.delete",
        user_step="discussion_turns.delete_by_user",
        speaker_step="speaker.rewrite",
    ),
    # One person's hashed identifiers per namespace, which keep the person's turns out
    # of later discussion writes: a namespace erasure deletes them; a speaker census does
    # not count them (a guard, not content).
    Substrate(
        "loom.speaker_suppressions",
        user_pred=None,
        ns_step="speaker_suppressions.delete",
        user_step=None,
    ),
    # The rows a person erasure left outside its reach: keys, bases and org-salted person
    # and run hashes, no text. A decision's or memory's key holds its agent, user and
    # session: a user erasure deletes the rows whose key names the user, as it deletes the
    # user's memories, and a session erasure, which keeps the memories written in the
    # session, keeps them. A namespace erasure deletes them; a speaker census does not
    # count them (a record, not content).
    Substrate(
        "loom.speaker_outside_rows",
        OUTSIDE_ROW_USER,
        "speaker_outside_rows.delete",
        "speaker_outside_rows.delete",
    ),
    # The marks of sections that may be stale: their parts hold declarations (document
    # text) and commit authors. A user's open keys and episodes go whole; the events hold
    # no text and go by the user's rows.
    *(
        Substrate(table, UID, "living_documents.delete", "living_documents.delete")
        for table in (
            "loom.document_open_marks",
            "loom.document_marks",
            "loom.document_mark_events",
        )
    ),
    # The documents a page was built from: the page's edges, each naming its source's
    # address and owner. Erasing a source scrubs it from other namespaces' edges, so a
    # row in scope is one declared in it or one still naming a document in it.
    *(
        Substrate(
            table,
            "(user_id = {uid:String} OR target_user_id = {uid:String})",
            "living_documents.delete",
            "living_documents.delete",
            ns_pred="(namespace = {ns:String} OR target_namespace = {ns:String})",
        )
        for table in ("loom.document_links", "loom.document_link_targets")
    ),
    # Links between items and entities (docs/architecture/links.md): an owner item's
    # assertions, their two end rows (written by item_link_ends_mv, which carries no
    # delete) and the aliases its writes asserted. A user's rows are those they wrote,
    # those with an end at their person entity and the person: assertions they made,
    # whoever owns them. A person erasure's entity step deletes the mention links, their
    # target checks and the entity alias rows that name the person's entity records, and
    # counts what it left.
    *(
        Substrate(
            table, pred, "item_links.delete", "item_links.delete", speaker_step="speaker.entities"
        )
        for table, pred in (
            ("loom.item_links", LINK_USER),
            ("loom.item_link_ends", END_USER),
            ("loom.link_target_checks", LINK_USER),
            ("loom.address_aliases", ALIAS_USER),
            ("loom.address_alias_owners", ALIAS_USER),
        )
    ),
    # An item's typed facet values (a person value is the person's entity address), the
    # same rows keyed by item (document_facet_items_mv), and the record of what was
    # derived from which revision.
    Substrate(
        "loom.document_facets", FACET_USER, "document_facets.delete", "document_facets.delete"
    ),
    Substrate(
        "loom.document_facet_items",
        FACET_USER,
        "document_facets.delete",
        "document_facets.delete",
    ),
    Substrate("loom.item_derivations", SPELLED, "document_facets.delete", "document_facets.delete"),
    # Extractor audit samples: addresses and spans of an owner item, and the labelling
    # admin; a namespace's are its sources' samples and those of its items.
    Substrate(
        "loom.link_audit_labels",
        LABEL_USER,
        "link_audits.delete",
        "link_audits.delete",
        ns_pred=LABEL_NS,
    ),
    # Agents' held edits of documents: the text, the change note and the author, decider
    # and token creator. A user's drafts go whole, every version at once. Counted with
    # sequential consistency.
    Substrate(
        "loom.document_drafts",
        DRAFT_PERSON,
        "document_drafts.delete",
        "document_drafts.delete",
        sequential=True,
    ),
    # Who uploaded each original: a user's rows go with their originals.
    Substrate("loom.blob_uploads", UID, "documents.tombstone", "documents.tombstone"),
    # Server-side ingestion: an upload names its file and its uploader; a job holds
    # the document's title, description, metadata and file name. Both go with the
    # documents.
    Substrate(
        "loom.knowledge_uploads",
        UID,
        "documents.tombstone",
        "documents.tombstone",
    ),
    Substrate("loom.knowledge_ingestions", UID, "documents.tombstone", "documents.tombstone"),
    # A cancel names its job and who asked for it.
    Substrate(
        "loom.knowledge_ingest_cancels",
        UID,
        "documents.tombstone",
        "documents.tombstone",
    ),
    # The datasets typed from an ingested file's tables: their catalog (sheet and
    # column names) and their rows (the cell values) go with the documents.
    Substrate("loom.datasets", UID, "documents.tombstone", "documents.tombstone"),
    # The credential-shaped values the screen held out of a document: each sealed, with a
    # masked preview of the text around it. They go with the documents.
    Substrate("loom.knowledge_held_items", UID, "documents.tombstone", "documents.tombstone"),
    Substrate("loom.dataset_rows", UID, "documents.tombstone", "documents.tombstone"),
    # The index table for document vectors: a copy of each indexed chunk's vector under
    # the chunk's identity. Its step drops whole partitions, so every row of a namespace
    # in scope leaves, and any row counts.
    Substrate("loom.chunk_vectors", UID, "chunk_vectors.drop", "chunk_vectors.drop"),
    # The staging table a build of that index fills and checks before it moves the parts
    # in: the same copies, dropped by the same step before the index table.
    Substrate("loom.chunk_vectors_staging", UID, "chunk_vectors.drop", "chunk_vectors.drop"),
    # The index table for memory search vectors: a copy of each indexed search
    # document's vector under its identity, scope, key and version. Its step drops whole
    # partitions, so every row of a namespace in scope leaves, and any row counts.
    Substrate("loom.memory_vectors", UID, "memory_vectors.drop", "memory_vectors.drop"),
    # Its staging table, as the document index's.
    Substrate("loom.memory_vectors_staging", UID, "memory_vectors.drop", "memory_vectors.drop"),
    # The index table for memory chunk vectors: a copy of each indexed chunk's vector
    # under its identity, key and version. Its step drops whole partitions, as the memory
    # index's does.
    Substrate(
        "loom.memory_chunk_vectors", UID, "memory_chunk_vectors.drop", "memory_chunk_vectors.drop"
    ),
    # Its staging table, as the document index's.
    Substrate(
        "loom.memory_chunk_vectors_staging",
        UID,
        "memory_chunk_vectors.drop",
        "memory_chunk_vectors.drop",
    ),
    # The shared graph tables of the conversation and entity classes, and their staging
    # tables: a copy of each indexed turn's, digest's and entity row's vector under its
    # identity, base table, key and version. Their steps drop whole partitions, so every
    # row of a namespace in scope leaves, and any row counts. A user erasure drops the
    # entity index before `memory.retire` and the conversation index after
    # `conversations.tombstone`, and so does a session erasure, which counts the copies of
    # the session's turns.
    *(
        Substrate(
            table,
            UID,
            "class_vectors.drop",
            "class_vectors.drop_conversations",
            session_step="class_vectors.drop_conversations",
            session_where=SESSION_TURN_COPIES,
        )
        for table in ("loom.conversations_hnsw", "loom.conversations_hnsw_staging")
    ),
    *(
        Substrate(table, UID, "class_vectors.drop", "class_vectors.drop_entities")
        for table in ("loom.entities_hnsw", "loom.entities_hnsw_staging")
    ),
    # Those of the code, tracker and other classes: copies of the vectors of a code
    # namespace's chunks and file cards, of a tracker's items and of a namespace's
    # categories. No user axis: no copy is of a person's row or of memory text. A
    # namespace erasure drops them with the class's state.
    *(
        Substrate(table, None, "class_vectors.drop", None)
        for cls in ("code", "tracker", "other")
        for table in (f"loom.{cls}_hnsw", f"loom.{cls}_hnsw_staging")
    ),
    # The spelling counts a whole-namespace search reads and its trace shows. No user
    # axis: the user scope counts the namespaces where a search row of the user is still
    # live, whose counts may still hold it, and `memory.retire` rebuilds them.
    Substrate(
        SPELLING_TABLE, USER_LIVE_SEARCH_NAMESPACES, "term_aggregates.delete", "memory.retire"
    ),
    # Label state (docs/architecture/labels.md): which label entries each of a shadow's
    # set ids stands for, a target's removal entries and the items per-item labels carry;
    # namespace names, set ids, person entries and item addresses, no content. A user's
    # sets are those that hold the user's person entry; a removal entry and an item name
    # no person. An item belongs to the namespace of its mirror.
    Substrate("loom.label_sets", LABEL_SET_USER, "label_state.delete", "label_state.delete"),
    Substrate("loom.label_removals", None, "label_state.delete", None),
    Substrate("loom.label_item_sets", None, "label_state.delete", None, ns_pred=MIRROR_NS_EQ),
)

# Steps that mutate a table the census does not count, with the reason. The
# registry test holds each saga's step list to `_CENSUS` owners ∪ these, so a
# step cannot appear without saying whether the census sees its table.
#   entity_names.prune               — the alias map rows, their blocking keys, the
#                                       degree rows and the one-time pass's entries of
#                                       the names only the user's rows held:
#                                       namespace-axis census tables, whose user rows
#                                       the step counts again itself before the user's
#                                       rows go.
#   agent_events.scrub               — identity and what each call addressed
#                                       rewritten, rows kept for cost;
#                                       the user's rows of the hourly spend
#                                       rollup deleted and counted by the step
#                                       itself. Not counted here: a namespace
#                                       erasure keeps the rollup's namespace
#                                       rows, as it keeps the events.
#   subject_last_seen.delete         — an end user's newest-call row: an
#                                       identifier, no memory content.
#   consolidated.tombstone           — loom.memory rows under another identity,
#                                       their search rows, code links and event
#                                       refs. The memory and search rows count
#                                       the summaries in both scopes; their
#                                       loom.memory_code_links and
#                                       loom.memory_event_refs rows only in the
#                                       namespace scope. `memory.retire` (the
#                                       user-scope owner of loom.memory) runs the
#                                       same pass again.
#   procedure_runs / query_nodes / session_outcomes / term_aggregates .delete
#                                    — derived ledgers without a read path
#                                       into memory content; not censused.
#                                       The spelling counts that
#                                       term_aggregates.delete also deletes
#                                       are read by a search: a census row.
#   code_index.purge                 — loom.code_term_df, which a refreshable view
#                                       replaces whole from the tables the step
#                                       purges; `refresh_code_views` rebuilds it,
#                                       and a count before the rebuild finishes
#                                       would fail an erasure that is done; and
#                                       loom.code_repo_audience, a code table keyed
#                                       by namespace that holds audience names, no
#                                       memory content. Every other code table is a
#                                       census row.
STEP_ONLY_TABLES: dict[str, tuple[str, ...]] = {
    # A `loom authority migrate` pre-copy's Postgres rows: counted, while the copy
    # exists, by `authority_copy.residue` with the Postgres substrates, not by this
    # registry of ClickHouse tables.
    "authority_copy.forget": (),
    # Captures retained hash-only consent policy; this auxiliary step erases no table.
    "memory.refusals": (),
    # Writes each erased namespace's new incarnation (loom.namespace_incarnations, which
    # holds no memory content); erases no table.
    "namespace_incarnations.bump": (),
    # Erases a label namespace's reached rows in other namespaces, whose own census rows
    # count them; the residue census counts the scope only.
    "label_reached.erase": (),
    # Captures again what the removed deliveries landed; erases no table.
    "memory.refusals.delivered": (),
    # Deletes a namespace's vector index state from Postgres, which holds no memory
    # content (`steps_pg.PG_NO_MEMORY_CONTENT`); erases no ClickHouse table.
    "pg_vector_state.delete": (),
    # Counts the scope's open transcriptions for the receipt; erases no table. The jobs it
    # counts are deleted by `pg_knowledge.delete` or `documents.tombstone`.
    "media_jobs.cut": (),
    # Records, then sends, the notices to the owners of the table and push sources the
    # erasure reached: the ledger row's detail and the owner webhook's event, which names
    # a source and no person and is no residue; erases no table.
    "source_owner.capture": (),
    "source_owner.notify": (),
    # Writes again the status of the hypotheses the user's experiments assessed, whose
    # `kind-status-by:` tag names an experiment key; erases no table.
    "kinds.recompute": (),
    # Has each worker delete the token an account row names, then deletes the confirmed
    # rows of `loom.mcp_worker_accounts`, which `pg_knowledge.delete` owns in the census.
    "worker_credentials.revoke": (),
    # Deletes rows of four census tables of the namespace axis (the alias map, its
    # blocking keys, the degree rows and the identity decisions) and fails while any of
    # the rows it deleted is still stored.
    "entity_names.prune": (),
    # Rewrites a user's name on rows of `loom.documents`, which `documents.tombstone`
    # owns in the census and whose count includes the versions that name the user, and
    # fails while a version still names them.
    "document_people.scrub": (),
    "agent_events.scrub": (
        "loom.agent_events",
        "loom.agent_events_private",
        "loom.agent_spend_hourly",
    ),
    "subject_last_seen.delete": ("loom.subject_last_seen",),
    "consolidated.tombstone": (
        "loom.memory",
        "loom.memory_embeddings",
        "loom.memory_code_links",
        "loom.memory_event_refs",
    ),
    "procedure_runs.delete": ("loom.procedure_runs",),
    "query_nodes.delete": ("loom.query_nodes",),
    "session_outcomes.delete": SESSION_OUTCOME_TABLES,
    # The spelling counts are a census row; the other aggregates are not.
    "term_aggregates.delete": tuple(t for t in TERM_AGGREGATE_TABLES if t != SPELLING_TABLE),
    "code_index.purge": ("loom.code_term_df", "loom.code_repo_audience"),
    # Who began each still-open run (KeeperMap: ids and user ids, no run text); dropped
    # beside the runs, not counted. Under the Postgres authority the first boot empties it,
    # and the claims are deleted by `pg_run_claims.delete`, the step right after this one.
    "agent_runs.delete": ("loom.agent_run_claims",),
    # What a grant, an invitation, a group and the collection tree say about a user
    # as a principal: identifiers, and a grant's reason (free text its granter wrote,
    # blanked in the rows rewritten); no memory content; rewritten, not counted.
    "grants.revoke": ("loom.namespace_grants", "loom.namespace_invites"),
    # A person's extra email addresses, with their state and who entered them: identifiers,
    # no memory content. The user's rows are deleted, and the user's name comes off the rows
    # they entered for others; not counted.
    "person_aliases.delete": ("loom.person_aliases",),
    "groups.remove_member": ("loom.principal_groups",),
    "personal.retire": ("loom.namespaces",),
    # Deactivates the namespace's sources and clears their credentials, their reads_as
    # mappings (the emails and group names a bot's labels read as), their tier overrides
    # (`tier_override`: an admin's free-text reason and actor id), and a crawl's
    # selected addresses, approval and registrant: configuration an admin wrote (ids,
    # names, a filter's name fragment), and each source's controls (an assigned source's
    # first-run window among them: a day count, and the unfurl option: the hosts, limits
    # and key patterns an admin wrote), pending changes (values, change ids, counts and
    # admin subjects) and kept items (item ids, item times, reasons), deleted by the step;
    # no memory or document content. And the exclusion rules (typed values, which may
    # name a participant, and notes; a document rule's note is the excluded document's
    # title) and the controls' `exclude_authors` (upstream member or bot ids, which may
    # name a person): deleted with the namespace; not by a user erasure, since a rule
    # naming a person keeps that person's meetings out and a list naming a person keeps
    # that person's posts out; a speaker erasure rewrites a document rule's note that
    # names the person (source_rules.retitle_document_notes), so no title naming an
    # erased speaker stays.
    # And the source cards: an admin's description and tags of a source and its items,
    # the contract choices and note on the terms an admin set, and who wrote them; no
    # memory content. And what each source's full listing did not read: addresses (chat
    # channel and thread ids, issue and page addresses), reasons and rule ids, no content
    # and no person; deleted with the namespace, never counted, and gone after 30 days.
    "knowledge_sources.retire": (
        "loom.knowledge_sources",
        "loom.knowledge_source_controls",
        "loom.knowledge_source_changes",
        "loom.knowledge_source_kept_items",
        "loom.knowledge_source_rules",
        "loom.knowledge_source_cards",
        "loom.knowledge_source_unread",
    ),
    # The requester of a source removal and the admins who wrote, confirmed or removed a
    # source's rules and changes, on the namespace-axis tables `knowledge_sources.retire`
    # deletes: blanked in a user erasure and counted again by the step itself.
    "source_rules.blank_requester": (
        "loom.knowledge_source_rules",
        "loom.knowledge_source_changes",
    ),
    # Connection metadata and sealed credentials, no query text; removed so the source
    # cannot draft again into the erased namespace.
    "query_history_sources.delete": ("loom.query_history_sources",),
    # Connection settings, a sealed credential, the target's schema description and a
    # tier override (`tier_override`: an admin's free-text reason and actor id); no memory
    # content. Removed so an erased namespace cannot be read again.
    "live_sources.delete": ("loom.live_sources",),
    # A namespace's composite reads: an admin's descriptions and declarations, no memory
    # value and no person. Every version is deleted, so an approved one stops serving its
    # card and no other can be approved again by the digest the audit log keeps.
    "knowledge_composites.delete": ("loom.knowledge_composites",),
    # A namespace's copy rules: namespace names, typed predicates and the owner's
    # subject; and each rule's last run: times, counts and codes. No memory
    # value in either; deleted for the destination and for the source alike, not counted.
    "copy_rules.delete": ("loom.memory_copy_rules", "loom.memory_copy_rule_runs"),
    # Which `acl-` namespaces hold a namespace's mirrored documents: names only, no
    # content. Every step also purges the mirrors; this one writes them `deleted`.
    "knowledge_mirrors.forget": ("loom.knowledge_mirrors",),
    "collections.forget_owner": ("loom.collections", "loom.namespaces"),
    # The admin who added each entry of a namespace's attribution opt-out list; the
    # entries, hashes and masked hints of the people who opted out, stay. No content.
    "namespaces.forget_optout_adder": ("loom.namespaces",),
    # A namespace's document rules: a repository id, switches and the setters' names; no
    # document text. Deleted with the namespace; a user erasure blanks the user's names.
    "living_documents.delete": ("loom.document_rules",),
    # A chat source's archive import jobs (ids, counts, channel ids and names, part
    # hashes) and the deciding principals; no message text. Deleted with the namespace; a
    # user erasure blanks the user's name on the decisions they made, as
    # living_documents.delete blanks a rules setter.
    "archive_imports.delete": ("loom.knowledge_source_archive_imports",),
    # One row per evidence pack export: ids, the window, sections, sizes and the manifest's
    # digest, and the exporting principal; never pack content. A user erasure blanks the
    # user's name on the exports they made, as archive_imports.delete blanks a decider.
    "compliance_exports.scrub": ("loom.compliance_exports",),
    # A matter name and admin subjects; a hold released before its namespace's erasure is
    # scrubbed to its number and its older versions deleted; an active hold outlives the
    # erasure by design, is marked erased_at and is written scrubbed when it is released.
    "legal_holds.release_erased": ("loom.legal_holds",),
    # Addresses of held documents an erasure skipped, with the ledger's own scope values and
    # reference: written by this step, kept while a hold keeps the documents (counting them
    # would fail the census of every erasure a hold outlives), finished by the release leg's
    # run_released and deleted with every version by hold_waits.delete_done 90 days after
    # they finished, once the ledger row they extend has expired; the audit row
    # erasure.hold_wait.finished (an address hash, no user id) is the lasting record.
    "erasure_hold_waits.record": ("loom.erasure_hold_waits",),
    # The org's other cache: its cached query vectors (never their text), deleted
    # org-wide beside the replay bodies at both scopes but not counted, since any
    # search in the org refills them between the step and the census.
    "idempotency.delete": ("loom.embedding_cache",),
    # A stored bundle's bytes, deleted, and the ledger rows of the transfers naming the
    # org, left `deleted` with no map, plan or result: found through the counted rows that
    # name its orgs, before those are deleted. Under the Postgres authority, where every
    # transfer is a job, the step deletes the jobs (`pg:loom.jobs`, kind
    # `instance_transfer`) in place of ledger rows, and refuses while the ledger holds one
    # of the transfers, which no boot has carried into a job yet.
    "instance_transfers.drop": ("loom.instance_transfer_parts", "loom.instance_transfers"),
    # The state of a namespace's document vector index and of its postings: names, a
    # method or state word, counters, version ids and a cursor that is a copy of a
    # `loom.chunks` key; no chunk text and no vector.
    # A namespace erasure deletes its rows after the drop, a user erasure writes its
    # reset requests there; not counted. The step's census rows are `loom.chunk_vectors`
    # and its staging table.
    # Under the Postgres authority the state is Postgres's (`pg_vector_state.delete`
    # deletes a namespace's) and this step deletes the rows the ClickHouse table holds.
    "chunk_vectors.drop": ("loom.chunk_vector_state",),
    # The same for the memory index (and its purge and size rows: requests and counts);
    # its census rows are `loom.memory_vectors` and its staging table.
    "memory_vectors.drop": ("loom.memory_vector_state",),
    # The memory chunk index's `build` and purge rows, in the memory index's table: a
    # user erasure writes its reset requests there, and a namespace erasure leaves its
    # rows to `memory_vectors.drop`. Its census rows are `loom.memory_chunk_vectors` and
    # its staging table.
    "memory_chunk_vectors.drop": ("loom.memory_vector_state",),
    # The same for each class with a shared graph table, whose `build` row's cursor and
    # recall sample are base rows' keys, which can encode a user id or an entity's text:
    # a user or session erasure deletes that row of each namespace whose index it drops.
    # Its census rows are the class's graph and staging tables.
    "class_vectors.drop": (
        "loom.code_vector_state",
        "loom.conversations_vector_state",
        "loom.entities_vector_state",
        "loom.tracker_vector_state",
        "loom.other_vector_state",
    ),
    # Asks for the conversation index of each namespace that may hold a copy of a turn of
    # the user to be dropped, a reset request in its state table, while the turns still
    # name those namespaces; erases no table. `class_vectors.drop_conversations` drops it.
    "class_vectors.mark_conversations": (),
}

# Every other `loom.*` table in schemas/schema.sql, with the reason it holds
# no memory content in scope (or cannot be scoped). The registry test fails on
# a CREATE TABLE that is in none of the three lists, so a new table is
# classified the day it lands.
NO_MEMORY_CONTENT: dict[str, str] = {
    "loom.governance_outbox": GOVERNANCE_OUTBOX_REASON,
    "loom.knowledge_mirror_latch": (
        "One deployment-wide enablement timestamp; no identity or content. Tenant erasure "
        "cannot lift protection; only the deployment mirror eraser clears this row last."
    ),
    "loom.security_canaries": (
        "Security canary results: one row per check of a round with its name, pass, fail or "
        "not_run, and a status code or a reason word; no content, token or secret."
    ),
    "loom.analysis_canary": (
        "One constant row in a reserved scope (org '', namespace '') that insights.query's "
        "probe reads; no content."
    ),
    "loom.analysis_secrets": (
        "One row: insights.query's sealed scope key and analyst password; no org, "
        "namespace or content."
    ),
    "loom.knowledge_hold_key": (
        "One row: the deployment's sealed key that held values are keyed under; no org, "
        "namespace or content."
    ),
    "loom.entity_hash_key": (
        "One row: the deployment's sealed key that entity records' match keys and person "
        "keys are keyed under; no org, namespace or content."
    ),
    "loom.sql_access": (
        "Which (org, namespace) each SQL user of the SQL surface reads: ClickHouse user "
        "names and scopes, no content."
    ),
    "loom.assistant_service": (
        "Retained assistant provisioning metadata (email and agent id) and its "
        "sealed password and API key; no org, namespace or content."
    ),
    "loom.chunk_supersessions": (
        "One row per retired knowledge ingestion — (org, namespace, "
        "embedding_model, source_uri, doc_version, superseded_at), each a copy of a "
        "loom.chunks key; no chunk text. It narrows what loom.chunks serves and goes where "
        "that table's purge goes: a purge deletes the chunks it names, and a row left "
        "behind names no chunk."
    ),
    "loom.document_removals": (
        "Addresses, address hashes, causes, item times and hold numbers of removed "
        "documents, the version of the head a privacy removal read, with how each "
        "removal was decided: mechanisms, listing sizes and "
        "digests, profile digests, and the author entries that emptied a chat copy, each "
        "member or bot id as its digest; no title or text. The record a removal or "
        "retirement leaves so the purge and knowledge.restore know why the document went."
    ),
    # -- telemetry derived from the ledger -----------------------------------
    "loom_telemetry.sli_minute": (
        "Request counts and latency quantiles per minute, operation and org, rolled up "
        "from loom.agent_events by a materialized view — counters keyed by operation and "
        "org name, no memory, conversation, document or code content; expires after 400 days."
    ),
    "loom.write_trace": (
        "One row per request that wrote a memory or its shared copy, record, working "
        "memory entry or conversation message and per step it ran after its answer: the "
        "org, the namespace, the operation, the request id and timings, no content, key, "
        "agent or user; the request id joins loom.agent_events, which the erasure scrubs. "
        "Expires after 30 days."
    ),
    # -- configuration, not content ------------------------------------------
    "loom.deployment_config": (
        "The deployment's published settings every replica checks itself against (one "
        "JSON row, no secrets) and the last restore's times and outcome — configuration, "
        "keyed by name, holding no memory, conversation, document or code content."
    ),
    "loom.provider_configuration": (
        "Deployment-wide model settings and encrypted API credentials with rebuild "
        "checkpoints; no memory, conversation, document or code content. "
        "Operator configuration is not owned by a data-plane principal."
    ),
    "loom.qa_sources": (
        "A tracker source a person registered (host, database, read-only user, "
        "an encrypted password, the tracker namespaces reading it, or for store loom a "
        "store_spec of namespace names, kinds, facet fields and relation names) — deployment "
        "configuration keyed by (org, name), holding no memory or record content; retired by "
        "active=false, a version that keeps no password."
    ),
    "loom.task_inboxes": (
        "An inbox a namespace admin registered (owner agent, posters, "
        "accepted disclosure, lease defaults) — configuration keyed by (org, inbox), "
        "holding no task text."
    ),
    "loom.task_poster_policies": (
        "Trust per poster and kind (deny/review/auto, caps, evidence "
        "field names, streak) — policy keyed by (org, inbox, poster, kind), no task text."
    ),
    "loom.task_leases": (
        "The live lease per task in ClickHouse Keeper (task id, owner "
        "label, fence, lease_until) — identifiers only, deleted on the terminal transition "
        "and by the lease sweep's reconcile for a task that is gone or ended."
    ),
    "loom.memory_webhook_attempts": (
        "The webhook worker's record per event (event id, status, attempt count, next "
        "attempt, last HTTP status and error): it holds no key or identity, so an event's "
        "erasure leaves nothing here to send or to read back; read for 3 days, a day's part "
        "is dropped within about 4."
    ),
    "loom.memory_webhooks": (
        "A webhook a namespace admin registered (URL, the name of the environment "
        "variable holding its signing secret, event types) — configuration keyed by "
        "(org, namespace, webhook_id), holding no memory content and no principal id: "
        "who registered it is in the audited webhook.register row."
    ),
    "loom.task_webhook_cursor": (
        "The signed-webhook delivery cursor per inbox (last acknowledged "
        "event seq, attempts, next try, last HTTP status) — identifiers only, no task text."
    ),
    "loom.code_repos": (
        "A repository entry a person added (GitHub owner/name, branch, "
        "join rule, an encrypted fetch token) — deployment configuration keyed by "
        "(org, namespace), holding no memory or source content; retired by active=false, "
        "a version that keeps no token. "
        "An operator entry's retirement is a removed page row naming the repository and "
        "the admin who retired it."
    ),
    "loom.control_state": (
        "Versioned control state of a feature, one JSON value per key (`<feature>:<subject>`): "
        "names and ids of what the feature controls, holding no memory or source content; the "
        "owning feature deletes its subject's key."
    ),
    "loom.code_repo_groups": "group names and member namespaces; changes are in the audit log",
    # -- no tenant axis: cannot be scoped by namespace or user -----------------
    "loom.audit_checkpoints": (
        "hash-chain checkpoints over the audit log and the read receipts: window times, "
        "counts, digests and a note the audit key signs over them; no org, person or content."
    ),
    "loom.audit_removal_markers": (
        "removal markers of the audit chain: stream, record time, record hash, reason, "
        "removal id; no org, person or content."
    ),
    "loom.blacklist_version": "singleton version counter for the blacklist cache.",
    "loom.acl_versions": (
        "change counts per org and kind for the grant cache; an org name, a kind and a number."
    ),
    "loom.worker_status": (
        "worker health per pass: worker name, launcher label, status, "
        "counters, a bounded error text and a resume cursor; `namespace` is the label of "
        "the namespace a pass reached, not a tenant axis over memory rows; the sensitivity "
        "sweep's cursor names an org, a namespace and an agent, never a user or a memory "
        "key, and so do the repair walk cursors of embedding_worker and entity_extractor, "
        "beside the walk's start time and a count of the agent's keys passed; the "
        "document_blob_gc cursor is a bucket key: an "
        "org, a namespace and an original's sha256, no bytes; the knowledge_source_requests "
        "cursor names an org, a namespace and a document source, no document; the "
        "knowledge_source_retire cursor "
        "names a queued source's id and its org's hash, and for the copy age scan an org's "
        "hash, a namespace and an assigned document source, no document; the "
        "knowledge_retired_purge cursor is a loom.chunk_supersessions key: an org, a "
        "namespace, an embedding model, a document's address and an ingestion stamp, no "
        "text; no user axis, no memory row; 30-day TTL."
    ),
    "loom.qa_link_candidates": (
        "issue and PR numbers of the public tracker record with scores and titles, keyed by "
        "org + tracker namespace; no memory row, no user axis."
    ),
    "loom.qa_item_embeddings": (
        "QA reference data, no memory content, namespace-scoped: the "
        "public tracker record's issue and PR numbers, titles and the vectors loom's tracker_embed "
        "pass computed over them, keyed by org + tracker namespace; no memory row, no user axis."
    ),
    "loom.code_backport_gaps": (
        "PR numbers, titles and backport verdicts of the public code record per release "
        "branch, keyed by org + code namespace; no memory row, no user axis."
    ),
    "loom.revoked_tokens": "auth plane: revoked JWT ids.",
    "loom.machine_identities": (
        "auth plane: registered bots, their public keys, flags, redirect URIs and identity "
        "and group labels; no memory."
    ),
    "loom.org_model_calls": "whether an org's data may go to a model, and who said so; no memory.",
    "loom.org_retention": "an org's default retention in days, and who set it; no memory.",
    "loom.content_screen_terms": (
        "an org's outbound screen terms and detector actions, authored by its admins; policy "
        "of what an answer may carry, not subject data."
    ),
    "loom.org_directory": (
        "with no router, each org's row: display name, origin, version, state, when it was "
        "suspended, moved to deleting and deleted, and its owner claim's hash and times; no "
        "memory, no subject or email. A deleted org's row is kept, so its name stays retired."
    ),
    "loom.org_deletions": (
        "with no router, the org_delete job's record of each org it erases: its step, its "
        "place in each step, the time its stop wait started and the org's final usage sums; "
        "no memory content, kept after the org is deleted."
    ),
    "loom.org_admins": (
        "auth plane, with no router: the account subjects that are org admins of an org (by a "
        "redeemed owner claim, org.admin.add or org.update add_org_admin), and when each was "
        "granted or revoked; no memory content. A revoked row is kept, as a revoked grant is, "
        "and no erasure deletes a row: org.admin.remove or org.update remove_org_admin "
        "revokes one."
    ),
    "loom.retention_restamps": (
        "the retention ledger: org, namespace and table names with the times of the "
        "changes each table's restamp and the lowerings its TTL recalculation covered; "
        "no memory."
    ),
    "loom.retention_backfills": (
        "per table and stamp, how far the retention backfill got: an org and namespace "
        "name as its resume point and times; no memory."
    ),
    "loom.retention_tables": (
        "per managed table, its default retention and when its restamp runs and TTL "
        "recalculations started; no tenant, no memory."
    ),
    "loom.extraction_policies": "the operator's rules for what extraction stores; no memory.",
    "loom.sso_links": (
        "auth plane: verified account links and signed issuer/domain evidence; no memory content."
    ),
    "loom.scim_users": (
        "auth plane: the people the identity provider provisions (email, the emails "
        "list it sent, userName, active) and the subjects a deactivation revoked; no memory."
    ),
    "loom.oauth_signin_state": (
        "auth plane: sign-in state (codes, devices, sessions) in Keeper, or in Postgres "
        "under the Postgres authority, including optional verified sign-in email metadata; "
        "no memory content."
    ),
    "loom.oauth_state": (
        "auth plane: OAuth client registrations, refresh grants with optional verified "
        "sign-in email metadata, and owed revocations; no memory content."
    ),
    "loom.service_accounts": "auth plane: service-account definitions.",
    "loom.user_state": "per-subject UI state (default namespace).",
    # -- ledgers of the erasure itself, kept by design ----------
    "loom.erasure_requests": "the erasure ledger; scope_value names the scope, 90-day TTL.",
    "loom.speaker_erasure_items": (
        "a speaker erasure's write-ahead lists and a person preview's record: addresses, "
        "memory ids, revisions read, name, form, turn, quote-run and matched-line hashes, "
        "and the memory keys of decisions and added memories; no other text; 90-day TTL."
    ),
    "loom.erasure_reversals": "reversal ledger: memory ids/keys restored after an erasure.",
    "loom.audit_log": (
        "the audit trail, including of the deletion itself; `subject` names keys, ids, "
        "principals and vocabulary values, and a row built from an op's input holds other "
        "text as its length alone (`audit.input_subject`)."
    ),
    # -- counters and aggregates: ids or counts, no text -----------------------
    "loom.memory_usage_totals": "SummingMergeTree of the usage ledger; counts by memory_id.",
    "loom.memory_served_daily": "agent reads that returned a memory, per day; counts by memory_id.",
    "loom.memory_exposure_breadth_hourly": "hourly exposure breadth per actor/agent; no keys.",
    "loom.agent_cost_rollup_daily": "cost aggregates per (org, namespace, agent, day, operation).",
    "loom.usage_meter": (
        "the billing record: each process's running request counts, model spend and "
        "published revisions per (org, day, meter), and under the Postgres authority the "
        "cost rollup's ClickHouse work and bytes held per org, with '-' for work of no "
        "org; numbers keyed by org name, no namespace, user or content; expires after "
        "400 days."
    ),
    "loom.namespace_finding_counts": (
        "counts of findings per (org, namespace, day): rule codes and kind names the "
        "server defines, counts, severities and rule versions; no key, value, user, "
        "agent or sample."
    ),
    "loom.stored_advice": (
        "context.pack's advice per (org, namespace, kind, agent, window): counts, shares, "
        "flags and the server's own codes and texts; no key, value, user or sample; expires "
        "7 days after it was computed."
    ),
    "loom.agent_turn_usage": "token counts and cost per turn; no text.",
    "loom.namespace_write_marks": "last-write marks per plane (AggregatingMergeTree).",
    "loom.namespace_write_keys": "each namespace's last-write time as a Keeper key.",
    "loom.graph_projections": (
        "ids and start times of graph projections in flight and each namespace's last "
        "graph-write time, as Keeper keys."
    ),
    "loom.auth_attempts": "keyed hashes of sign-in identifiers and client addresses; 1-day TTL.",
    "loom.keyring_readers": "each process's host, pid and keyring refresh interval; 1-day TTL.",
    "loom.carry_acks": "each process's host, pid and column-list fingerprints; 1-day TTL.",
    "loom.storage_authority": "the deployment's memory authority, epoch and id; no tenant data.",
    "loom.deployment_moves": (
        "each `loom deployment move` and `loom instance absorb` this store took part in: its "
        "id (an absorb's names its orgs, or `*` for all of them), role, the two stores' "
        "addresses without credentials, their shapes, its state and who ran it (the "
        "operator's process, or the platform admin who asked for an absorb through "
        "`instance.absorb`); no tenant data."
    ),
    "loom.move_partitions": (
        "the partitions a `loom deployment move` or `loom instance absorb` copied: table "
        "name, partition id (a hash for a tenant key), the source part set's hash, row count "
        "and checksum, and the org names an absorb copied; no tenant data."
    ),
    "loom.authority_copy": (
        "whether a `loom authority migrate` pre-copy exists, its deployment id and copy id; "
        "no tenant data."
    ),
    "loom.instances": "one heartbeat row per Loom process: build, fingerprints, host; no content.",
    "loom.backup_points": (
        "One row per native backup attempt of a table group: its point, status, migration "
        "head, table names, sizes and the hash of its path; and one per restore drill: its "
        "verdict, step timings and counts; no org, namespace or content."
    ),
    "loom.upstream_budgets_km": (
        "one upstream budget per org, credential id, upstream and method class (KeeperMap): "
        "rates, times, a fencing token, and each drawing principal as a pseudonymous digest, "
        "dropped at the key's next write once idle for two leases, else kept until the org's "
        "deletion; no content. The org's keys are deleted with it."
    ),
    "loom.cell_heartbeats": (
        "per Loom process, its LOOM_CELL, tenancy mode and configuration fingerprint; no content."
    ),
    "loom.frontend_assets": "the dashboard's built JS, CSS and fonts; no tenant data; 30-day TTL.",
    "loom.embedder_calibration": "similarity thresholds per embedder model; no content.",
    "loom.usage_acted_credits": "hashes of credited write/read pairs; no text; 3-day TTL.",
    "loom.policy_decisions": (
        "request-level policy verdicts: rule ids, error codes, latency; no memory text; "
        "90-day TTL ages the identity columns out."
    ),
    # -- namespace registry and configuration ---------------------------------
    "loom.signing_keys": "sealed token signing keys; no subject data.",
    "loom.audit_keys": (
        "Ed25519 audit keys, the private part sealed; deployment-wide, no subject data."
    ),
    "loom.runtime_overrides": (
        "operator rate-limit, latency-budget and setting overrides: numbers and "
        "operator-written names and patterns (namespaces, orgs, agents, tool globs), "
        "no memory content."
    ),
    "loom.namespace_types": "per-type retention/dedup configuration.",
    "loom.namespace_visits": (
        "last-seen per (subject, namespace): the picker's new flag and the take-up a visit records."
    ),
    "loom.namespace_policies": "admin-authored access policies (effect, actions, condition).",
    "loom.namespace_ontology": (
        "admin-registered kinds/names for the ontology, with the usage notes and code refs "
        "an admin declared, each entity type's parent type, the label of the file or "
        "starter that set a term, and the entity kinds' specs: patterns and field names, "
        "no values."
    ),
    "loom.ontology_files": (
        "the last applied version per ontology file and namespace: the source label and "
        "commit id an admin or CI sent, the plan digest, a count, and the applying "
        "principal; the document is never stored."
    ),
    "loom.namespace_snapshots": (
        "counts and the source namespace of each snapshot; the payload is returned "
        "to the caller and never stored."
    ),
    "loom.namespace_calibration_result": "calibrated thresholds per namespace; numbers only.",
    "loom.categories": "namespace taxonomy (name, description, summary) authored by the operator",
    "loom.memory_schemas": "admin-authored record schemas.",
    "loom.memory_schema_fields": "fields of the admin-authored record schemas.",
    "loom.profile_schemas": (
        "admin-authored profile schemas: property names and descriptions; each user's "
        "profile built from one is a loom.memory row."
    ),
    "loom.blacklist": "consent patterns authored by admins; policy, not subject data.",
    "loom.memory_refusals": (
        "durable deletion consent fingerprints; no removed plaintext or TTL. "
        "Retained so erasure cannot permit the same value to be learned again."
    ),
    "loom.org_identity_people": (
        "org-scoped: each address the org identity source's directory lists or listed, only "
        "as its keyed hash, with a state. A refusal record that outlives the person on "
        "purpose: a user erasure writes the user's addresses `erased` "
        "(`org_identity_members.rewrite`), which keeps them out of every later directory "
        "turn; deleted with the org."
    ),
    "loom.person_address_history": (
        "org-scoped: each address a provisioning write dropped from a user row, and the "
        "address of each alias row a user erasure deleted (its alias step, "
        "`pg_person_aliases.delete` or `person_aliases.delete`), only as its org-salted "
        "hash, with when it was first and last seen. A refusal record that outlives the "
        "person on purpose: a user erasure leaves it, as it leaves the keep-out entries, so "
        "a mail source's personal-mailbox guard still refuses a mailbox at an address that "
        "was the person's; deleted with the org."
    ),
    "loom.org_identity_groups": (
        "org-scoped: the org identity source's directory groups, their ids, display names, "
        "addresses and the ids of the groups they hold; no person. Deleted with the org."
    ),
    # -- tracker plane: org-shared reference data mirrored from CI, not anyone's
    # memory; rebuilt from the source, never read into a memory answer.
    "loom.qa_test_daily": (
        "tracker plane: per-test daily roll-up of the public CI history (counts, hours, "
        "PR numbers); re-rolled from the source by the tracker_test_daily worker, "
        "no memory content."
    ),
    "loom.qa_fail_hours": ("tracker plane: failing tests and PR heads per CI hour; counts only."),
    "loom.qa_rollup_days": ("tracker plane: the roll-up worker's ledger per day; counts only."),
    "loom.namespace_incarnations": (
        "a counter per erased namespace: the second its erasure was recorded times 10^9; "
        "no content. It outlives the erasure, so a label entry of an earlier incarnation is "
        "held by no reader."
    ),
    "loom.namespace_label_settings": (
        "a namespace's label options: namespace names, bot subjects, a role, two switches "
        "and who set them; no content. `label_state.delete` deletes a namespace's row with "
        "it, so a later owner of the name inherits none."
    ),
}


_PRINCIPALS = (
    "none: Loom principals and their sign-in addresses, which a user erasure or the "
    "account's own lifecycle erases; a person erasure never names a Loom user"
)
_REQUESTER = (
    "none: who asked for a removal or a change, an address or a Loom principal: the "
    "record of the request, which a user erasure blanks (`source_rules.blank_requester`)"
)
# A table that can hold a person's identifiers (an address, an upstream account id, a member
# list, an upstream author, login or speaker, a requester, an addressee) names the person
# erasure's step that erases them, which is its census row's `speaker_step`, or
# "none: <why no person erasure step does>".
# tests/unit/test_every_table_is_classified.py finds each such table by its columns.
PERSON_ID_TABLES: Mapping[str, str] = {
    "loom.assistant_service": "none: the assistant's own service account address",
    **dict.fromkeys(CODE_AUTHOR_TABLES, CODE_ROWS_STEP),
    "loom.code_repo_groups": "none: its members are repository namespaces, not people",
    "loom.content_screen_terms": (
        "none: the org admin who wrote each term, kept as the audit log keeps an actor; "
        "a person erasure never names a Loom user"
    ),
    # A Loom user's connected upstream account: its id and sealed address.
    "loom.connected_accounts": _PRINCIPALS,
    "loom.decision_sources": "speaker.decisions",
    "loom.discussion_turns": "speaker.rewrite",
    **dict.fromkeys(
        ("loom.document_marks", "loom.document_open_marks"),
        "none: the marked code's last commit author as the repository records it; the "
        "namespace's erasure deletes the mark",
    ),
    # A person kind's records hold its person keys, and its contact match keys are
    # `<name>:<person key>`; a pair row holds the person keys of the records it names.
    "loom.entity_pairs": "speaker.entities",
    "loom.entity_records": "speaker.entities",
    "loom.erasure_requests": (
        "none: who asked for each erasure, kept with the ledger for 90 days; a person "
        "erasure stores a requester that is the person as its hash, and a user erasure "
        "pins the person hashes of the user's verified emails in its detail, which the "
        "Postgres ledger keeps in `person_hashes`"
    ),
    "loom.knowledge_group_members": (
        "none: an upstream group's members, the access evidence each sync reads again; a "
        "person erasure removes a person's words, not their access"
    ),
    "loom.knowledge_source_changes": _REQUESTER,
    "loom.knowledge_source_rules": _REQUESTER,
    "loom.live_sources": "none: a live source's service login, configuration an admin entered",
    "loom.memory_change_requests": (
        "none: who asked for a change, a Loom principal and its session, run or request, "
        "hashed; a user erasure deletes the requests the user made "
        "(`change_requests.delete`), and a person erasure never names a Loom user"
    ),
    "loom.memory_user_corrections": _PRINCIPALS,
    "loom.namespace_invites": _PRINCIPALS,
    "loom.namespaces": _PRINCIPALS,
    "loom.oauth_state": _PRINCIPALS,
    "loom.operator_edges": _PRINCIPALS,
    "loom.org_identity_groups": (
        "none: the org directory's groups by id, display name and the group's own "
        "addresses, no person's; their members are rows of loom.knowledge_group_members"
    ),
    # A Loom user's extra sign-in addresses, which `person_aliases.delete` deletes.
    "loom.person_aliases": _PRINCIPALS,
    "loom.principal_groups": _PRINCIPALS,
    "loom.read_receipts": "speaker.receipts",
    "loom.read_receipts_private": "speaker.receipts",
    # The person an item was read as (`reader_person`) is the token's subject, which the
    # row's `actor` holds (a signed-in person, or the person a delegation or a strict
    # trusted caller reads as), or that subject's login handle under a person audience,
    # or the creator a personal token reads as, a Loom user; the person it was read for
    # (`delegator`) is the token's subject. A user erasure matches every spelling of its
    # user, so it finds the row by either. Postgres' `run_read_items` holds the same two.
    "loom.run_reads": (
        "none: the reader `actor` names, or a personal token's creator, both in `subjects`, "
        "by which a user erasure deletes the row; a person erasure takes a reader's identity "
        "only from the receipts, the op ledger and its spend rollups (`speaker.receipts`)"
    ),
    "loom.scim_users": _PRINCIPALS,
    "loom.session_brief_revisions": _PRINCIPALS,
    "loom.session_briefs": _PRINCIPALS,
    "loom.speaker_suppressions": "none: keyed person hashes only, the keep-out guard",
    "loom.sso_links": _PRINCIPALS,
    # A question's addressee, a Loom principal, whose question a user erasure deletes.
    "loom.tasks": _PRINCIPALS,
}


# Tables a command creates and drops within its own run, outside schemas/schema.sql, each
# with why no erasure step reaches it. None is a census row: no erasure runs while one
# exists. A cell scan refuses a leftover one as unclassified.
TRANSIENT_TABLES: dict[str, str] = {
    "loom.restore_backlog": (
        "A reconcile after a ClickHouse restore copies the memory rows it republishes here, "
        "scoped by (org, namespace, user_id) as loom.memory, while every server and worker "
        "is stopped, so no erasure runs beside it; the command drops it before it starts "
        "and when it ends, and a server's boot drops one a run cut off left "
        "(`restore_backlog.drop_leftover`) before any erasure can run."
    ),
}


def content_tables() -> frozenset[str]:
    """Every table that can hold memory content: the census substrates, the tables only a
    saga step reaches, the canonical owners and, as `pg:<table>`, the Postgres census. A
    path of `governance_journal.REMOVAL_PATHS` covers each delete from them
    (`tests/unit/test_governance_removal_paths.py`)."""
    return frozenset(
        {
            *(s.table for s in _CENSUS),
            *(t for tables in STEP_ONLY_TABLES.values() for t in tables),
            *CANONICAL_OWNER_TABLES,
            *PG_CENSUS,
        }
    )


def classified_tables() -> dict[str, str]:
    """Every table the registry knows → which list holds it
    (`census` | `step_only` | `no_memory_content` | `canonical_owner`)."""
    out: dict[str, str] = {}
    for sub in _CENSUS:
        out[sub.table] = "census"
    for tables in STEP_ONLY_TABLES.values():
        for t in tables:
            out.setdefault(t, "step_only")
    for t in NO_MEMORY_CONTENT:
        out.setdefault(t, "no_memory_content")
    for t in CANONICAL_OWNER_TABLES:
        out.setdefault(t, "canonical_owner")
    return out


async def connected_account_residue(
    org: str,
    subject: str,
    kind: str,
    *,
    keep_connection: str | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Count every historical row for one canonical owner, never a namespace/user id.

    Disconnect may retain exactly its empty inactive marker. A canonical-person
    deletion passes no marker and counts every row, including that identity key.
    """
    predicate = "org = {org:String} AND subject = {subject:String} AND kind = {kind:String}"
    params = {"org": org, "subject": subject, "kind": kind}
    if keep_connection is not None:
        predicate += (
            " AND NOT (connection_id = {keep:String} AND NOT active "
            "AND account_id = '' AND workspace_id = '' AND account_email_enc = '' "
            "AND credential_enc = '' AND empty(scopes) AND refresh_id = '' "
            "AND connected_at IS NULL)"
        )
        params["keep"] = keep_connection
    row = await (ch or _default_client()).query_one(
        "SELECT count() AS n FROM loom.connected_accounts WHERE " + predicate,
        params=params,
    )
    if row is None or "n" not in row:
        raise RuntimeError("connected_account_census_unavailable")
    return int(row["n"])


async def connected_source_residue(
    org: str,
    namespace: str,
    subject: str,
    kind: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Canonical-owner deletion includes historical bindings, without matching user_id.
    Under the Postgres authority the registry's Postgres rows count with the frozen
    ClickHouse ones."""
    held = 0
    if pg.enabled():
        held = await _pg_registry_count(
            "org = $1 AND namespace = $2 AND owner_subject = $3 "
            f"AND credential_mode = 'connected' AND source_kind = $4 AND NOT {WORKER_HISTORY}",
            org,
            namespace,
            subject,
            kind,
        )
    row = await (ch or _default_client()).query_one(
        "SELECT count() AS n FROM loom.knowledge_sources "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND owner_subject = {{owner:String}} AND {NATIVE_ACCOUNT_BINDING}",
        params={"org": org, "ns": namespace, "owner": subject, "kind": kind},
    )
    if row is None or "n" not in row:
        raise RuntimeError("connected_source_census_unavailable")
    return held + int(row["n"])


async def worker_source_residue(
    org: str, subject: str, *, before: int | None, ch: _CHClient | None = None
) -> int:
    """An owner's worker rows in every namespace, counted raw with sequential
    consistency, so a namespace the erasure's listing missed still counts. Under the
    Postgres authority the registry's Postgres rows count with the frozen ClickHouse ones."""
    held = 0
    if pg.enabled():
        registered = "" if before is None else " AND floor(extract(epoch FROM created_at)) < $3"
        held = await _pg_registry_count(
            f"org = $1 AND owner_subject = $2 AND {WORKER_HISTORY}{registered}",
            org,
            subject,
            *([] if before is None else [before]),
        )
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM loom.knowledge_sources WHERE {worker_owner_rows(before)}",
            params={"org": org, "owner": subject, "before": before},
        )
    if row is None or "n" not in row:
        raise RuntimeError("worker_source_census_unavailable")
    return held + int(row["n"])


async def worker_account_residue(
    org: str, connections: Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """The org's raw worker rows bound to `connections` in every namespace
    (`WORKER_ACCOUNT_ROWS`), counted with sequential consistency, so a row another
    replica wrote still counts. Under the Postgres authority the registry's Postgres
    rows count with the frozen ClickHouse ones."""
    total = 0
    if pg.enabled():
        total = await _pg_registry_count(
            f"org = $1 AND {WORKER_HISTORY} AND owner_subject <> '' "
            "AND connection_id = ANY($2::text[])",
            org,
            list(connections),
        )
    with sequential_reads():
        for part in ch_params.chunks(list(connections)):
            row = await (ch or _default_client()).query_one(
                f"SELECT count() AS n FROM loom.knowledge_sources WHERE {WORKER_ACCOUNT_ROWS}",
                params={"org": org, "connections": part},
            )
            if row is None or "n" not in row:
                raise RuntimeError("worker_source_census_unavailable")
            total += int(row["n"])
    return total


async def _pg_registry_count(where: str, *args: Any) -> int:
    """The Postgres registry rows `where` matches; none holds text Postgres cannot store."""
    if pg.unstorable(list(args)):
        return 0
    return int(
        await pg.fetchval(f"SELECT count(*) FROM loom.knowledge_sources WHERE {where}", *args)
    )


def _pg_census(scope_type: str) -> dict[str, str]:
    """The Postgres authority's substrates a scope counts, only under that authority: a
    session's are `steps_pg.PG_SESSION`. A speaker census counts its own
    (`speaker_saga.speaker_residue`)."""
    if scope_type == "speaker":
        return {}
    return pg_census(scope_type) if pg.enabled() else {}


def scope_predicate(table: str, scope_type: str) -> str | None:
    """The census predicate of `table`'s rows in a scope (`Substrate.predicate`); None
    for a table the census leaves out."""
    return next((s.predicate(scope_type) for s in _CENSUS if s.table == table), None)


def _principal_keys(scope_type: str) -> list[str]:
    """`PRINCIPAL_RESIDUE`'s keys, which only a user scope counts."""
    return list(PRINCIPAL_RESIDUE) if scope_type == "user_id" else []


def _proven_keys(scope_type: str) -> list[str]:
    """The keys of the user's shared proven-query records left (`_proven_residue`), which
    only a user scope counts: ClickHouse's (`steps_proven.PROVEN_RESIDUE`) and, under the
    Postgres authority, its own (`PG_PROVEN_RESIDUE`)."""
    if scope_type != "user_id":
        return []
    return [*PROVEN_RESIDUE, *(PG_PROVEN_RESIDUE if pg.enabled() else ())]


def _mapped_code_vector_tables() -> list[str]:
    """Extra chunk tables configured in LOOM_CODE_VECTOR_TABLES outside the static
    schema registry: counted in namespace scope and owned by code_index.purge."""
    from server.core import ch_names
    from server.core.vectors.code_tables import mapping

    known = {ch_names.split_table(t) for t in classified_tables()}
    extra_by_key: dict[tuple[str, str], str] = {}
    for t, _dim in sorted(mapping().values()):
        key = ch_names.split_table(t)
        if key not in known and key not in extra_by_key:
            extra_by_key[key] = t
    return sorted(extra_by_key.values())


def _substrates(scope_type: str) -> tuple[Substrate, ...]:
    if scope_type != "namespace":
        return _CENSUS
    extra = _mapped_code_vector_tables()
    if not extra:
        return _CENSUS
    return (*_CENSUS, *(Substrate(t, None, "code_index.purge", None) for t in extra))


async def _live_substrates(scope_type: str, ch: _CHClient) -> tuple[Substrate, ...]:
    if scope_type != "namespace":
        return _CENSUS
    extra = _mapped_code_vector_tables()
    if not extra:
        return _CENSUS
    from server.core.vectors.code_tables import eligible_mapped_tables

    eligible, _ = await eligible_mapped_tables(ch, extra)
    if not eligible:
        return _CENSUS
    return (*_CENSUS, *(Substrate(t, None, "code_index.purge", None) for t in eligible))


def census_tables(scope_type: str) -> list[str]:
    """The substrates the census covers for a scope (exposed for tests/docs): the
    ClickHouse tables, a user's principal keys (`PRINCIPAL_RESIDUE`) and proven-query
    keys (`_proven_keys`), then the Postgres authority's (`pg:`)."""
    return [
        *(s.table for s in _substrates(scope_type) if s.counted_in(scope_type)),
        *_principal_keys(scope_type),
        *_proven_keys(scope_type),
        *_pg_census(scope_type),
    ]


# Census tables a namespace lookup leaves out: each row sits beside rows the lookup reads
# already. The link queue and the LLM cache are a week-long queue and cache, not ordered
# by org; a code link goes with its loom.memory row, and so does an event ref; an upload
# records who uploaded which original, and a usage event a request's use of a memory,
# with no content; a document's anchors go with its loom.documents row (and are ordered
# by code namespace), and so do its mark events (ordered by repository); a message's state
# rows go with its loom.conversations rows; a link's end rows go with its loom.item_links
# row and an alias with its loom.address_alias_owners row, the same rows ordered by end
# and by alias.
_BESIDE_OTHER_ROWS = frozenset(
    {
        "loom.conversation_states",
        "loom.memory_code_link_queue",
        "loom.llm_response_cache",
        "loom.memory_code_links",
        "loom.memory_event_refs",
        "loom.blob_uploads",
        "loom.memory_usage_events",
        "loom.document_anchors",
        "loom.document_mark_events",
        "loom.item_link_ends",
        "loom.address_aliases",
    }
)


# Census tables a namespace lookup leaves out because no read serves their rows to an
# owner of the name. A run's record of the namespaces it read is read back only by run
# key (`run_reads.reads_of`); it holds names, no content, and is kept
# `run_reads_retention_days`. A read of a name that holds nothing leaves one, so counting
# it would take the name from the writer who searched it first.
_NOT_INHERITED = frozenset({"loom.run_reads"})


def namespace_tables() -> list[str]:
    """The census tables that hold a namespace's rows under its `namespace` column:
    the namespace scope's substrates less those with a predicate of their own (counted
    org-wide, or by the namespace asked in and the memory namespace quoted), those
    whose rows sit beside rows of the others (`_BESIDE_OTHER_ROWS`) and those no read
    serves to an owner of the name (`_NOT_INHERITED`)."""
    left_out = _BESIDE_OTHER_ROWS | _NOT_INHERITED
    return [s.table for s in _CENSUS if s.ns_pred is None and s.table not in left_out]


def step_owners(scope_type: str) -> dict[str, tuple[str, ...]]:
    """Saga step → the census tables it owns in `scope_type` (namespace|user_id|session)."""
    out: dict[str, list[str]] = {}
    for s in _substrates(scope_type):
        if not s.counted_in(scope_type):
            continue
        step = s.owner(scope_type)
        if step is not None:
            out.setdefault(step, []).append(s.table)
    if keys := _principal_keys(scope_type):
        out[_PRINCIPAL_OWNER] = keys
    if keys := _proven_keys(scope_type):
        out[PROVEN_STEP] = keys
    for table, step in _pg_census(scope_type).items():
        out.setdefault(step, []).append(table)
    return {k: tuple(v) for k, v in out.items()}


def parse_residue(residue: Mapping[str, Any] | str | None) -> dict[str, int]:
    """The ledger's per-table residue (JSON or dict) as counts; {} when unreadable."""
    if not residue:
        return {}
    if isinstance(residue, str):
        raw = residue
        try:
            residue = json.loads(raw) if raw.strip() else {}
        except ValueError:
            log.warning("erasure: unreadable residue %r; nothing re-opened", raw[:120])
            return {}
    if not isinstance(residue, Mapping):
        return {}
    return {str(t): int(n or 0) for t, n in residue.items()}


def steps_to_reopen(residue: Mapping[str, Any] | str | None, scope_type: str) -> set[str]:
    """The steps a resumed saga must run again: the owners of every table the
    last census found rows in. A checkpoint says a step ran;
    the census says what it left. When they disagree the census wins — the
    steps are count-first and idempotent, so re-running one over a clean
    table costs a single count(). `residue` is the ledger's per-table map
    (`parse_residue`); `OBJECT_RESIDUE` re-opens `documents.tombstone`, `PART_RESIDUE`
    `code_index.purge`, and other keys the registry does not know are ignored:
    `NONCURRENT_RESIDUE` among them, since no step can delete a noncurrent version (a
    lifecycle rule the operator adds expires it)."""
    hot = {t for t, n in parse_residue(residue).items() if n > 0}
    if not hot:
        return set()
    if scope_type == "speaker":
        return _speaker_reopen(hot)
    reopen = {_OBJECT_OWNER} if OBJECT_RESIDUE in hot else set()
    if PART_RESIDUE in hot:
        reopen.add(_PART_OWNER)
    # A pre-copy's rows, counted only while it exists (`authority_copy.residue`).
    if hot & set(authority_copy.residue_tables()):
        reopen.add("authority_copy.forget")
    hot |= {"loom." + t for t in hot if not t.startswith(("loom.", "pg:", "copy:"))}
    return reopen | {
        step for step, tables in step_owners(scope_type).items() if any(t in hot for t in tables)
    }


# A speaker census's keys that are not tables, by the step that owns them: rows below a
# rewritten head, and an `erased` document's removal record not yet written
# (`versions:<table>`), a purged decision's Postgres rows
# (`decisions:pg:<table>`), an exclusion rule's note still naming the person
# (`notes:loom.knowledge_source_rules`), ledger and spend rollup rows still naming
# them (`events:<table>`, tables the census does not count in any scope of its own), and
# the rows of the derived documents, memories and shadow rows it erased or scrubbed
# (`derived:<table>`), and those of the rows the requester added that it erased
# (`added:<table>`); a kept decision's scrubbed versions still holding text
# (`decision_scrub:<table>`) and its rows still holding the person's keys
# (`decision_people:<table>`).
SPEAKER_PREFIXES: dict[str, str] = {
    "versions:": "speaker.purge_versions",
    "decisions:": "speaker.decisions",
    "decision_scrub:": "speaker.decisions",
    "decision_people:": "speaker.decisions",
    "derived:": "speaker.derived",
    "added:": "speaker.added",
    "notes:": "speaker.rewrite",
    "events:": "speaker.receipts",
}


def _speaker_reopen(hot: set[str]) -> set[str]:
    reopen = {step for p, step in SPEAKER_PREFIXES.items() if any(t.startswith(p) for t in hot)}
    tables = hot | {
        "loom." + t for t in hot if not t.startswith(("loom.", "pg:", *SPEAKER_PREFIXES))
    }
    return reopen | {
        step for step, owned in step_owners("speaker").items() if any(t in tables for t in owned)
    }


async def residue_census(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
    spellings: Sequence[str] | None = None,
    contact_keys: Sequence[str] | None = None,
) -> dict[str, int]:
    """Rows still in scope, per substrate: ClickHouse's tables (`table_residue`),
    the Postgres authority's, a user's shared proven-query records in both
    (`_proven_residue`) and, while a `loom authority migrate` pre-copy exists, its rows
    (`authority_copy.residue`). A user scope's `spellings` are the user's spellings,
    the user id among them, lower-cased: what a step keyed by spelling deletes under; its
    `contact_keys` the entity person keys of the user's verified emails. Bucket objects
    are not counted here: see `object_residue`, which a namespace scope's verify and
    `evidence_census` add. A session scope counts in Postgres the thread head, the
    message heads, the extraction jobs, the runs' reads and their item entries alone, and
    in a pre-copy nothing. Decision statements: a short count passes an erasure with rows
    live."""
    with decision_reads():
        named = await _user_named(org, scope_type, spellings, ch=ch)
        out = await table_residue(
            org,
            scope_type,
            scope_value,
            ch=ch,
            spellings=spellings,
            named=named,
            contact_keys=contact_keys,
        )
        held_ns, held, originals = await _pg_held(
            org, scope_type, scope_value, spellings or (), ch=ch
        )
        out.update(
            await pg_residue(
                org,
                scope_type,
                scope_value,
                spellings=spellings or (),
                held_documents=held,
                held_namespaces=held_ns,
                held_originals=originals,
                gone=await _gone_rows(org, scope_type, held_ns, ch=ch),
                named=named,
            )
        )
        out.update(await _proven_residue(org, scope_type, spellings, ch=ch))
        if scope_type != "session":
            out.update(
                await _pre_copy_residue(org, scope_type, scope_value, spellings or (), named, ch=ch)
            )
    return out


async def _user_named(
    org: str, scope_type: str, spellings: Sequence[str] | None, *, ch: _CHClient | None
) -> memory_names.Named | None:
    """A user scope's memories whose versions name the user as their writer or in a marker
    (`memory_names`), which its counts of ClickHouse, of the Postgres authority and of a
    pre-copy each take: read once a census. None for any other scope."""
    if scope_type != "user_id":
        return None
    return await memory_names.named_memories(org, spellings or (), ch=ch)


async def _proven_residue(
    org: str, scope_type: str, spellings: Sequence[str] | None, *, ch: _CHClient | None
) -> dict[str, int]:
    """A user scope's shared proven-query records left (`_proven_keys`), counted from the
    one read of both stores the step purges by (`steps_proven.proven_records`), so a key
    either store shows another writer at is in neither store's count. Nothing for any
    other scope."""
    if scope_type != "user_id":
        return {}
    return (await proven_records(org, spellings or (), ch=ch)).residue()


async def _proven_or_unread(
    org: str,
    scope_type: str,
    spellings: Sequence[str] | None,
    errors: dict[str, Exception],
    *,
    ch: _CHClient | None,
) -> dict[str, int]:
    """`_proven_residue` for evidence: a read that fails counts none of the records and
    files its error in `errors` under the store it could not read, so every other count
    stands."""
    try:
        return await _proven_residue(org, scope_type, spellings, ch=ch)
    except pg.AuthorityMismatch:
        raise  # another deployment's database: a refusal, not a store that failed
    except Exception as e:  # noqa: BLE001 — the other counts stand; the caller reports the error
        errors[_unread_store(e)] = e
        return {}


async def _pre_copy_residue(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    spellings: Sequence[str],
    named: memory_names.Named | None,
    *,
    ch: _CHClient | None,
) -> dict[str, int]:
    """A `loom authority migrate` pre-copy's rows of the scope while one exists, nothing
    otherwise, counted as `pg_residue` counts the Postgres authority's: for a user, the
    document heads that name the user as a person and the memory heads that name them as a
    principal `memory_principals.scrub` rewrites too, the writer by the user's own
    memories in `named` (`_user_named`), and never a document a legal hold keeps, which a
    pass copies again after the erasure's removal."""
    copy = await authority_copy.marker(ch)
    if copy is None:
        return {}
    _, held, _ = await steps_held.held_addresses(
        org, scope_type, scope_value, spellings=spellings, ch=ch
    )
    return await authority_copy.residue(
        copy,
        org,
        scope_type,
        scope_value,
        spellings=spellings,
        named=pg_people(),
        bound=None
        if named is None
        else pg_people_args([s for s in spellings if not pg.unstorable(s)], named),
        held=held,
        widen=pg_people_spellings,
    )


async def _pg_held(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    spellings: Sequence[str],
    *,
    ch: _CHClient | None,
) -> tuple[list[str], list[tuple[str, str]], list[tuple[str, str]]]:
    """The scope's held namespaces and the documents a legal hold keeps, whose Postgres
    rows are not residue, and for a user scope the originals those documents name that
    the user's own upload records name, whose upload records are not either."""
    if not pg.enabled() or scope_type == "session":
        return [], [], []
    return await steps_held.held_addresses(org, scope_type, scope_value, spellings=spellings, ch=ch)


async def _gone_rows(
    org: str, scope_type: str, held_ns: Sequence[str], *, ch: _CHClient | None
) -> GoneRows:
    """What a namespace scope's `pg_document_catalog.delete` deletes in its held
    namespaces by its walk (`steps_memory.catalog_rows_without_bytes`), counted a page
    at a time as the walk goes: the catalog rows whose bytes are gone and whose original
    no held head names, and the upload records the step deletes with each page of them.
    The census walks as the step does, so it counts no row the step keeps. Nothing for
    another scope, and nothing with no held namespace."""
    if scope_type != "namespace" or not held_ns:
        return GoneRows()
    catalog = uploaders = 0
    async for namespace, gone in catalog_rows_without_bytes(org, held_ns, ch=ch):
        catalog += len(gone)
        uploaders += await count_upload_records_as_read(org, namespace, gone)
    return GoneRows(catalog, uploaders)


def _unread_store(e: Exception) -> str:
    """The store a walk of the held namespaces failed to read. The bucket for a listing:
    one the store failed or refused, one the outbound host allowlist refused, since the
    listing is the walk's only send that check sees, and one with no bucket client
    installed. ClickHouse for an error of its driver or of its client, a statement past
    its deadline and a busy pool among them (`BACKEND_NOT_NOW`). Postgres otherwise,
    which holds the pages the walk reads and the upload records it counts. Both reads
    are pooled, and a busy Postgres pool is checked before ClickHouse's errors, since
    `BACKEND_NOT_NOW` holds its base class. Holds that could not be read are filed under
    the store whose read failed."""
    if isinstance(e, HoldsUnreadable) and isinstance(e.__cause__, Exception):
        e = e.__cause__
    if isinstance(e, (object_store.ObjectStoreError, EgressRefused)):
        return "bucket"
    if object_store.client_missing(e):
        return "bucket"
    if isinstance(e, pg.PgPoolBusyError):
        return "postgres"
    return "clickhouse" if isinstance(e, (ClickHouseError, *BACKEND_NOT_NOW)) else "postgres"


async def _gone_rows_or_unread(
    org: str,
    scope_type: str,
    held_ns: Sequence[str],
    errors: dict[str, Exception],
    *,
    ch: _CHClient | None,
) -> GoneRows | None:
    """`_gone_rows` for evidence: a walk that fails answers None and files its error in
    `errors` under the store it could not read, so every other count stands."""
    try:
        return await _gone_rows(org, scope_type, held_ns, ch=ch)
    except pg.AuthorityMismatch:
        raise  # another deployment's database: a refusal, not a store that failed
    except Exception as e:  # noqa: BLE001 — the other counts stand; the caller reports the error
        errors[_unread_store(e)] = e
        return None


async def table_residue(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
    spellings: Sequence[str] | None = None,
    named: memory_names.Named | None = None,
    contact_keys: Sequence[str] | None = None,
) -> dict[str, int]:
    """Rows still in scope per ClickHouse table, one count() per table, or per branch of
    its user predicate (`Substrate.counted`): every row, a tombstoned one too, since an
    erasure deletes them all. A user scope needs the user's `spellings` and `contact_keys`
    (`saga_steps.census_spellings`, `saga_steps.census_contact_keys`): a count without
    either passes with rows left. It counts the writer and the resolver on the memories
    `named`, read here unless the caller read them (`_user_named`)."""
    if scope_type == "speaker":
        raise TypeError("a speaker census is speaker_saga.speaker_residue")
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    ns_list = isinstance(scope_value, (list, tuple))
    if scope_type == "namespace":
        params["ns"] = [str(x) for x in scope_value] if ns_list else scope_value
    elif scope_type == "session":
        session = parse_session_scope(str(scope_value))
        params["ns"], params["sid"] = session.namespace, session.session_id
    else:
        if spellings is None:
            # A census without them would count misses under the subject's own spelling
            # only, and pass while those filed under another remain.
            raise TypeError("a user-scope census needs the user's spellings (census_spellings)")
        if contact_keys is None:
            # A census without them would count no entity record of the person, and pass
            # while the person's records, pairs and mention links remain.
            raise TypeError(
                "a user-scope census needs the user's contact keys (census_contact_keys)"
            )
        # The spellings a step keyed by spelling deletes under (`search_misses`), the
        # principals the user's usage labels carry (`LABEL_ACTOR`), the user's person
        # entity as link ends name it and their person asserters, and the entity person
        # keys of their verified emails.
        params |= user_params(org, scope_value, spellings, contact_keys)
        # Where the count of the user's read receipts, code calls, answer feedback and
        # decision stratum rows stops (`RECEIPT_READER_UP_TO`, `CODE_CALLER_UP_TO`,
        # `HOOK_CALLER_UP_TO`, `FEEDBACK_PERSON_UP_TO`, `STRATA_PERSON_UP_TO`).
        params["recorded_at"] = recorded_at()
    # The rows a legal hold keeps are not residue: the document steps skipped them. Of a
    # user's upload records, those of an original a held head not yet published names too.
    unpublished = await steps_held.bind_held(
        params, org, scope_type, scope_value, uploads=True, ch=ch
    )
    out: dict[str, int] = {}
    for sub in await _live_substrates(scope_type, ch):
        preds = sub.counted(scope_type)
        if not preds:
            continue
        if ns_list:  # the rewrite the steps' count_then_mutate applies
            preds = tuple(map(ns_list_predicate, preds))
        tail = (f" AND NOT ({sub.not_residue})" if sub.not_residue else "") + (
            steps_held.held_exclusion(
                sub.table, scope_type, params.get("held_ns"), unpublished=unpublished
            )
        )
        out[sub.table] = 0
        for pred in preds:
            with (
                count_deadline(scope_type),
                sequential_reads() if sub.sequential else contextlib.nullcontext(),
            ):
                row = await ch.query_one(
                    f"SELECT count() AS n FROM {sub.table} WHERE org = {{org:String}} AND "
                    f"{pred}{tail}",
                    params=params,
                )
            out[sub.table] += int((row or {}).get("n") or 0)
    if scope_type == "user_id":
        for table, n in (await _erased_message_residue(org, params, ch)).items():
            out[table] += n
        out.update(await count_principals(org, params["spellings"], named=named, ch=ch))
    out.update(await copy_residue(org, scope_type, scope_value, ch=ch))
    return out


async def document_residue(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    keys: steps_held.ReleaseKeys,
    *,
    skip: Sequence[str] = (),
    spellings: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Rows of a release runner's documents still stored, per address, under its include
    filter and the scope's census predicate: one grouped count per document table but
    `skip`. A chunk-term row counts against the document its version belongs to (a
    posting row stores no address), a catalog or upload row of an original against every
    document `keys.originals` maps it to. Decision statements: a short count releases a
    document with rows live."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    if scope_type == "namespace":
        params["ns"] = scope if isinstance(scope, str) else list(scope)
    else:
        # No document table's predicate names an entity person key.
        params |= user_params(org, scope, spellings, ())
        params["recorded_at"] = recorded_at()
    out: dict[str, int] = dict.fromkeys((uri for _, uri in keys.filter.docs), 0)
    seen: set[str] = set()
    with doc_filter_scope(keys.filter), sequential_reads(), decision_reads():
        for sub in _CENSUS:
            kind = DOC_FILTER_KINDS.get(sub.table)
            pred = sub.predicate(scope_type)
            if kind is None or pred is None or sub.table in skip or sub.table in seen:
                continue
            seen.add(sub.table)
            if not isinstance(params.get("ns", ""), str):
                pred = ns_list_predicate(pred)
            if kind == "version":
                rows = await _versions_left(org, keys, ch=ch)
                for version_id, n in rows.items():
                    uri = keys.versions.get(version_id)
                    if uri is not None:
                        out[uri] = out.get(uri, 0) + n
                continue
            if kind == "pending":
                continue
            held, held_params = doc_filter_sql(sub.table)
            # A link or alias row counts against the item that asserts it.
            group, group_by = {
                "doc": ("source_uri", "source_uri"),
                "owner_doc": ("owner_uri AS source_uri", "source_uri"),
            }.get(kind, ("namespace, toString(sha256) AS sha", "namespace, sha"))
            rows_ = await ch.query_all(
                f"SELECT {group}, count() AS n FROM {sub.table} "
                f"WHERE org = {{org:String}} AND {pred}{held} GROUP BY {group_by}",
                params={**params, **held_params},
            )
            for r in rows_:
                n = int(r["n"])
                if kind in ("doc", "owner_doc"):
                    uri = str(r["source_uri"])
                    if uri in out:
                        out[uri] += n
                    continue
                for uri in keys.originals.get((str(r["namespace"]), str(r["sha"])), ()):
                    out[uri] = out.get(uri, 0) + n
    return out


async def _versions_left(
    org: str, keys: steps_held.ReleaseKeys, *, ch: _CHClient
) -> dict[int, int]:
    """Rows of loom.chunk_terms per version of `keys.versions`, chunk and posting rows
    alike: the chunk-term step deletes both by version id."""
    if not keys.versions:
        return {}
    namespaces = sorted({ns for ns, _ in keys.filter.docs})
    rows = await query_all_sliced(
        ch,
        "SELECT version_id, count() AS n FROM loom.chunk_terms WHERE org = {org:String} "
        "AND namespace IN {nss:Array(String)} AND version_id IN {v:Array(UInt64)} "
        "GROUP BY version_id",
        {"org": org, "nss": namespaces, "v": sorted(keys.versions)},
        "v",
    )
    return {int(r["version_id"]): int(r["n"]) for r in rows}


async def _erased_message_residue(
    org: str, params: dict[str, Any], ch: _CHClient
) -> dict[str, int]:
    """Under the Postgres authority, the rows of the message keys the running user erasure
    recorded (`steps_pg.erased_messages`) that name another user, added to their tables'
    counts; nothing when it recorded none, or outside a saga."""
    out: dict[str, int] = {}
    for table, pred, extra in erased_message_terms(await erased_messages(org)):
        with count_deadline("user_id"):
            row = await ch.query_one(
                f"SELECT count() AS n FROM {table} WHERE org = {{org:String}} AND {pred} "
                "AND user_id != {uid:String}",
                params={**params, **extra},
            )
        out[table] = out.get(table, 0) + int((row or {}).get("n") or 0)
    return out


async def evidence_census(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    *,
    ch: _CHClient | None = None,
    spellings: Sequence[str] | None = None,
    contact_keys: Sequence[str] | None = None,
) -> tuple[dict[str, int], dict[str, Exception]]:
    """`residue_census` for evidence, not a verdict: ClickHouse's tables, then Postgres
    and the bucket each on its own, so a store that cannot be read (often why a step
    failed) costs only its own counts. A walk of the held namespaces that fails costs what
    it adds to the counts of its tables (`GONE_ROWS_KEYS`), which are short without it. A
    short count above zero is answered: it is a lower bound, as `object_residue`'s is,
    and reopens the table's step. A short count of zero is left out, as an unread
    store's counts are, so a resume reads the ledger's count of that table. A user's read
    of the memories naming them (`_user_named`, which reads the Postgres authority too)
    that fails costs every count that takes it: Postgres's, a pre-copy's and ClickHouse's
    of the writer and the resolver, which are left out. A user's shared proven-query
    records are read from both stores at once (`_proven_residue`), so a read of either
    that fails costs those counts in both, under the store that failed.
    Returns the counts and each such store's error."""
    errors: dict[str, Exception] = {}
    try:
        named = await _user_named(org, scope_type, spellings, ch=ch)
    except pg.AuthorityMismatch:
        raise  # another deployment's database: a refusal, not a store that failed
    except Exception as e:  # noqa: BLE001 — the other counts stand; the caller reports the error
        errors[_unread_store(e)] = e
        out = await table_residue(
            org,
            scope_type,
            scope_value,
            ch=ch,
            spellings=spellings,
            named=memory_names.Named(),
            contact_keys=contact_keys,
        )
        out = {t: n for t, n in out.items() if t not in _BY_MEMORY_RESIDUE}
        out.update(await _proven_or_unread(org, scope_type, spellings, errors, ch=ch))
        return out, errors
    out = await table_residue(
        org,
        scope_type,
        scope_value,
        ch=ch,
        spellings=spellings,
        named=named,
        contact_keys=contact_keys,
    )
    try:
        held_ns, held, originals = await _pg_held(
            org, scope_type, scope_value, spellings or (), ch=ch
        )
        gone = await _gone_rows_or_unread(org, scope_type, held_ns, errors, ch=ch)
        counts = await pg_residue(
            org,
            scope_type,
            scope_value,
            spellings=spellings or (),
            held_documents=held,
            held_namespaces=held_ns,
            held_originals=originals,
            gone=GoneRows() if gone is None else gone,
            named=named,
        )
        if gone is None:
            counts = {t: n for t, n in counts.items() if n or t not in GONE_ROWS_KEYS}
        out.update(counts)
        if scope_type != "session":  # a pre-copy holds nothing of a session
            out.update(
                await _pre_copy_residue(org, scope_type, scope_value, spellings or (), named, ch=ch)
            )
    except pg.AuthorityMismatch:
        raise  # another deployment's database: a refusal, not a store that failed
    except Exception as e:  # noqa: BLE001 — the counts above stand; the caller reports the error
        errors["postgres"] = e
    out.update(await _proven_or_unread(org, scope_type, spellings, errors, ch=ch))
    if scope_type == "namespace":
        try:
            out.update(await bucket_residue(org, scope_value))
        except Exception as e:  # noqa: BLE001 — as above
            errors["bucket"] = e
    return out, errors


async def bucket_census(
    org: str, scope_value: str | Sequence[str]
) -> tuple[dict[str, int], BucketReach | None]:
    """A namespace verify step's counts of the document bucket: `bucket_residue` and,
    with a bucket configured, `NONCURRENT_RESIDUE`, both over one reading of the scope's
    legal holds; and what the bucket does with an erased original, None with no bucket."""
    if not settings.document_s3_bucket:
        return await bucket_residue(org, scope_value), None
    held = await steps_held.held_scope(org, "namespace", scope_value)
    out = await bucket_residue(org, scope_value, held=held)
    out[NONCURRENT_RESIDUE], reach = await noncurrent_residue(org, scope_value, held=held)
    return out, reach


async def bucket_residue(
    org: str, scope_value: str | Sequence[str], *, held: HeldScope | None = None
) -> dict[str, int]:
    """The erased namespaces' objects left in the document bucket: their originals
    (`object_residue`) and, under the Postgres authority, their compiler-tier upload
    parts (`part_residue`)."""
    out = {OBJECT_RESIDUE: await object_residue(org, scope_value, held=held)}
    if pg.enabled():
        out[PART_RESIDUE] = await part_residue(org, scope_value)
    return out


async def object_residue(
    org: str, scope_value: str | Sequence[str], *, held: HeldScope | None = None
) -> int:
    """Objects left under the erased namespaces' prefixes: after the step, any
    is residue. Each prefix counts up to one listing page of the scope's own keys
    (`_owned_on_first_page`), so a census that runs before the step reports "at
    least" that many rather than listing the whole namespace. With no bucket
    configured there are none to count (a row naming one fails the step itself).
    `held`: the scope's legal holds, when the caller read them."""
    bucket = settings.document_s3_bucket
    if not bucket:
        return 0
    if held is None:
        held = await steps_held.held_scope(org, "namespace", scope_value)
    left = 0
    for n in namespaces_of(scope_value):
        prefix = object_store.namespace_prefix(org, n)
        left += await _owned_on_first_page(
            bucket, prefix, _originals_of(org, n, kept=held.keeps_object)
        )
    return left


async def noncurrent_residue(
    org: str, scope_value: str | Sequence[str], *, held: HeldScope
) -> tuple[int, BucketReach]:
    """The erased namespaces' originals a versioned document bucket keeps as noncurrent
    versions that no lifecycle rule expires (`noncurrent_left` under each prefix, a key a
    legal hold in `held` keeps left out), and what the bucket does with them. In a bucket
    that is not versioned, or under a rule covering the prefix, none is residue: the rule
    removes them by the receipt's bound. A refused versioning or lifecycle read raises
    ObjectStoreError: the census fails, and so does the saga. The caller checks that a
    bucket is configured."""
    bucket = settings.document_s3_bucket
    rules = await object_store.bucket_rules_async(bucket, object_store.root_prefix())
    if rules.error:
        raise object_store.ObjectStoreError(
            f"object store read lifecycle failed ({rules.error})", operation="read lifecycle"
        )
    reach = BucketReach(rules.versioned, rules.days, True)
    if not rules.versioned or rules.days is not None:
        return 0, reach
    left = 0
    for n in namespaces_of(scope_value):
        prefix = object_store.namespace_prefix(org, n)
        left += await object_store.noncurrent_left(
            bucket, prefix, _originals_of(org, n, kept=held.keeps_object)
        )
    return left, reach


async def part_residue(org: str, scope_value: str | Sequence[str]) -> int:
    """The compiler-tier upload parts left under the erased namespaces' prefixes, each
    counted as `object_residue` counts originals; none with no bucket configured, and
    none under ClickHouse-only."""
    bucket = object_store.scip_bucket()
    if not bucket:
        return 0
    left = 0
    for n in namespaces_of(scope_value):
        prefix = object_store.scip_namespace_prefix(org, n)
        left += await _owned_on_first_page(bucket, prefix, _parts_of(org, n))
    return left


def _originals_of(
    org: str, namespace: str, *, kept: Callable[[str, str], bool]
) -> Callable[[str], bool]:
    """An original of the namespace that no legal hold keeps (`kept(namespace, sha)`)."""

    def owned(key: str) -> bool:
        return object_store.in_namespaces(key, org, {namespace}) and not _kept_key(key, kept)

    return owned


def _parts_of(org: str, namespace: str) -> Callable[[str], bool]:
    return lambda key: object_store.in_scip_scope(key, org, {namespace})


async def _owned_on_first_page(bucket: str, prefix: str, owned: Callable[[str], bool]) -> int:
    """The scope's own keys on the first listing page under its prefix that holds
    any: after a prefix change another scope's keys can fill the pages before them."""
    after = ""
    while True:
        page = await object_store.list_page(bucket, prefix, start_after=after)
        found = sum(1 for o in page.objects if owned(o.key))
        if found or not page.more or not page.objects:
            return found
        after = page.objects[-1].key


def _kept_key(key: str, kept: Callable[[str, str], bool]) -> bool:
    scope = object_store.scope_of(key)
    return scope is not None and kept(scope[1], scope[2])


async def connected_restore_residue(*, ch: _CHClient | None = None) -> int:
    """Offline restore purges all account and native connected-source history in this
    deployment."""
    from server.core.ch import set_query_tag

    set_query_tag("erasure.connected_accounts.restore")
    client = ch or _default_client()
    total = 0
    connected = f"credential_mode = 'connected' AND NOT {WORKER_HISTORY}"
    if pg.enabled():
        # The registry's Postgres rows, with the frozen ClickHouse ones counted below.
        total = await _pg_registry_count(connected)
    with sequential_reads():
        for table, predicate in (
            ("loom.connected_accounts", "1"),
            ("loom.knowledge_sources", connected),
        ):
            row = await client.query_one(f"SELECT count() AS n FROM {table} WHERE {predicate}")
            if row is None or "n" not in row:
                raise RuntimeError("connected_restore_census_unavailable")
            total += int(row["n"])
    return total
