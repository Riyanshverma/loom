"""The saga's steps: the ordered (step name, store function) tables of the
user, namespace and session sagas, the few steps with logic of their own (the code
index purge, the documents and their blobs), and the residue census that ends
every saga. `server.erasure.app.saga` runs them in order and checkpoints
each."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from server.auth import alias_rows, namespace_labels, namespace_rows
from server.auth.grant_claims import account_change, collections_change, group_change
from server.code.app.index import erasing
from server.code.app.index.retire import code_tables_keyed_by_namespace, refresh_code_views
from server.core import grant_cache, keyed_hash, leases, pg, pg_groups
from server.core.ch import decision_reads, own_write_reads, sequential_reads
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import BackendUnavailableError, caller_text
from server.core.listed_names import quoted_scope
from server.core.naming import is_mirror_name, is_reserved_name, shadow_of
from server.core.principals import personal_name
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import methods, pg_state
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES, VectorClass
from server.core.vectors.index.domain import (
    BUILD,
    CLUSTERING,
    DROP_DONE,
    DROP_PENDING,
    IVF,
    METHOD,
    RESET_ERASURE,
    SEARCH_HOLD_SECONDS,
    VERIFYING,
    IndexSpec,
)
from server.erasure.app import label_reach
from server.erasure.domain import receipts
from server.erasure.domain.failure_reason import NONCURRENT_UNEXPIRED_REASON
from server.erasure.domain.held_scope import DocFilter, HeldScope
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.receipts import NONCURRENT_RESIDUE
from server.erasure.domain.scopes import ERASURE_ACTOR
from server.erasure.domain.step_claims import StepClaimBusy
from server.erasure.store import census as erasure_census
from server.erasure.store import hold_waits as wait_store
from server.erasure.store import memory_names, outside_rows, speaker_suppressions
from server.erasure.store import pg_ledger as erasure_pg_ledger
from server.erasure.store import refusals as refusal_steps
from server.erasure.store import steps_archive_imports as archive_steps
from server.erasure.store import steps_compliance_exports as compliance_export_steps
from server.erasure.store import steps_discussion_turns as discussion_turn_steps
from server.erasure.store import steps_entities as entity_steps
from server.erasure.store import steps_graph as graph_steps
from server.erasure.store import steps_held as held_steps
from server.erasure.store import steps_index_vectors as index_vector_steps
from server.erasure.store import steps_item_links as item_link_steps
from server.erasure.store import steps_labels as label_steps
from server.erasure.store import steps_ledgers as ledger_steps
from server.erasure.store import steps_lineage as lineage_steps
from server.erasure.store import steps_living_documents as living_steps
from server.erasure.store import steps_memory as memory_steps
from server.erasure.store import steps_pg as pg_steps
from server.erasure.store import steps_principals as principal_steps
from server.erasure.store import steps_proven as proven_steps
from server.erasure.store.mutations import (
    MutationsAhead,
    completed,
    current_doc_filter,
    current_saga,
    doc_filter_scope,
    find_pending_mutation,
    namespaces_of,
    recorded,
    recorded_at,
    step_scope,
    step_tag,
    wait_for_saga_mutations,
)
from server.erasure.store.predicates import CONSENT_NS, CONSENT_PERSON
from server.erasure.store.rows import RequestRow
from server.identity.app import ontology_refs
from server.knowledge.app import (
    ingest_jobs,
    mail_guard,
    org_identity,
    source_claims,
    speaker_documents,
    vector_copy_state,
    vector_ivf_maintenance,
)
from server.knowledge.app import mirrors as knowledge_mirrors
from server.knowledge.app.mcp_worker_credentials import REVOKE_WAIT_S, revoke_for_namespaces
from server.knowledge.app.sources import retire_frozen_sources, retire_sources_of
from server.knowledge.domain.attribution_optout import COLUMN as OPT_OUT
from server.knowledge.domain.attribution_optout import forget_adder
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.app import (
    decision_purge,
    entity_key,
    entity_person_erasure,
    graph_write_marks,
    kind_status,
    run_feedback,
)
from server.memory.app.code_links import queue_lease
from server.memory.domain.lineage import ERASURE_CAUSE
from server.memory.domain.run_reads import ERASED_KIND
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.observability import budget
from server.workers.registry import DEADLINE_CAP_SECONDS

log = logging.getLogger(__name__)

_NS = str | Sequence[str]


class ErasureResidueError(RuntimeError):
    """The post-erasure census found rows in scope. Raised inside the
    verify step so the step is NOT recorded as completed: the recovery
    worker re-runs the incomplete steps and verifies again."""

    def __init__(self, per_table: dict[str, int]) -> None:
        self.per_table = per_table
        self.count = sum(per_table.values())
        residue = {t: n for t, n in per_table.items() if n}
        super().__init__(f"residue after erasure: {residue}")


class NoncurrentUnexpiredError(ErasureResidueError):
    """The census found nothing left but the erased originals a versioned document bucket
    keeps as noncurrent versions with no rule to expire them. No step can delete them:
    its text tells the requester what the operator does."""

    def __init__(self, per_table: dict[str, int]) -> None:
        super().__init__(per_table)
        self.args = (NONCURRENT_UNEXPIRED_REASON,)


class ErasureStepError(RuntimeError):
    """A saga step failed. Names the step and `caller_text` of the cause, which the
    ledger's `failure_reason` and the `erasure.failed` audit event carry to the
    requester. A backend's text (a statement, an address, a remote's response) stays
    in the log; a residue failure keeps its census counts, since they name what is left,
    and a `NoncurrentUnexpiredError` is its text alone."""

    def __init__(self, step: str, cause: BaseException) -> None:
        self.step = step
        self.cause = cause
        if isinstance(cause, NoncurrentUnexpiredError):
            super().__init__(NONCURRENT_UNEXPIRED_REASON)
            return
        detail = caller_text(cause)
        if isinstance(cause, ErasureResidueError) and (counts := str(cause).strip()):
            detail = f"{type(cause).__name__}: {counts}"
        super().__init__(f"{step}: {detail}")


def mirrors_reached(scope: _NS) -> int:
    """The mirrors of a namespace scope `erased_scope` expanded, which a receipt names as
    reached."""
    return sum(1 for ns in namespaces_of(scope) if is_mirror_name(ns))


async def _step_verify_residue(
    org: str, scope_type: str, scope_value: str | Sequence[str], holder: dict[str, Any]
) -> int:
    """Verified forgetting: count what is still live in scope across every
    substrate the read paths touch. Fills `holder` for the terminal
    checkpoint; zero is the only pass. A namespace scope also counts the objects left
    in the document bucket, current and noncurrent, and leaves what the bucket does with
    an erased original (`holder["bucket"]`) and how many mirrors it reached
    (`holder["mirrors"]`, the ones `erased_scope` added) for the receipt."""
    spellings = await census_spellings(org, scope_type, scope_value)
    per_table = await erasure_census.residue_census(
        org,
        scope_type,
        scope_value,
        spellings=spellings,
        contact_keys=await census_contact_keys(org, scope_type, scope_value),
    )
    if scope_type == "namespace":
        counts, holder["bucket"] = await erasure_census.bucket_census(org, scope_value)
        per_table.update(counts)
        holder["mirrors"] = mirrors_reached(scope_value)
    holder["per_table"] = per_table
    holder["count"] = sum(per_table.values())
    holder["verified_at"] = datetime.now(UTC).replace(tzinfo=None)
    if holder["count"]:
        hot = {t for t, n in per_table.items() if n}
        if hot == {NONCURRENT_RESIDUE}:
            raise NoncurrentUnexpiredError(per_table)
        raise ErasureResidueError(per_table)
    return 0


async def _step_purge_code_index_by_ns(org: str, namespace: _NS) -> int:
    """A code namespace's repository index — every
    loom.code_* table keyed by (org, namespace) — leaves with the namespace, once no
    work begun before the erasure was recorded may still write it."""
    await erasing.refuse_while_in_use(org, namespaces_of(namespace), recorded())
    # The parts of its compiler-tier uploads kept in the bucket, under the Postgres authority.
    await memory_steps.delete_scip_parts_by_namespace(org, namespace)
    return await memory_steps.purge_code_index_by_namespace(
        org,
        namespace,
        code_tables=code_tables_keyed_by_namespace,
        refresh_views=refresh_code_views,
    )


async def _step_purge_ontology_code_refs_by_ns(org: str, namespace: _NS) -> int:
    """The vocabulary refs anchored in the code namespaces, and their owed items, leave
    with the index, under the refs leases: no follow slice, register or confirm writes
    there while they go, and one that starts after sees the erasure in the ledger. A
    lease held past the wait raises, and the saga runs the step again."""
    async with ontology_refs.purge_leases(org, namespaces_of(namespace)) as holding:
        if not holding:
            return 0
        n = await memory_steps.delete_ontology_code_refs_by_namespace(org, holding)
        await ontology_refs.forget_owed(org, holding)
    return n


# how long a code-link erasure waits for a linking pass to give up the queue lease: longer
# than the link worker's pass deadline (a test holds it so)
_LINK_PASS_WAIT_S = DEADLINE_CAP_SECONDS
_SOURCE_RETIRE_WAIT_S = 30.0  # not a setting: well inside a request and the recovery pass


async def census_spellings(org: str, scope_type: str, scope_value: object) -> list[str]:
    """The spellings a census of the scope counts misses under: the user's, for a user
    scope (`folded_spellings`), and none for any other."""
    if scope_type != "user_id":
        return []
    return await folded_spellings(org, str(scope_value))


async def folded_spellings(org: str, user_id: str) -> list[str]:
    """Every spelling the directory ties to the user (`aliases.spellings`, unverified
    ties included, as a revocation reaches), so a miss stored under any of them, folded
    when the tie stood differently, is found. A failed directory read raises: the step
    fails closed and the saga retries it."""
    from server.auth.aliases import spellings

    # Lower-cased, as MISS_ASKER compares them; spellings includes the user id.
    return sorted({s.lower() for s in await spellings(org, user_id)})


async def names_the_users(org: str, user_ids: Sequence[str]) -> Callable[[Mapping[str, Any]], bool]:
    """Whether a reminder or question task names one of the users under a spelling the
    directory ties to them: a task their erasures' `pg_tasks.delete` deletes. With no user,
    no directory read and no task matches."""
    spellings = sorted({s for user_id in user_ids for s in await folded_spellings(org, user_id)})
    return pg_steps.names_the_user(spellings)


async def _step_delete_search_misses_by_user(org: str, user_id: str) -> int:
    """The user's misses, and first the gap builds of the namespaces they asked in, found
    through those misses: derived rows the next pass rebuilds without the user."""
    spellings = await folded_spellings(org, user_id)
    n = await ledger_steps.delete_knowledge_gaps_by_user(org, spellings)
    return n + await ledger_steps.delete_search_misses_by_user(org, spellings)


async def _step_delete_code_search_trace_by_user(org: str, user_id: str) -> int:
    """The user's code traces and outcome rows: those filed under the user id, and those
    made with a token of any of the user's spellings (`CODE_CALLER`)."""
    return await ledger_steps.delete_code_search_trace_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )


async def _step_delete_live_handles_by_user(org: str, user_id: str) -> int:
    """The user's stored live result pages: those filed under the user id, and those
    stored with a token of any of the user's spellings (`CODE_CALLER`)."""
    return await ledger_steps.delete_live_handles_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )


async def _step_delete_link_suggestions_by_user(org: str, user_id: str) -> int:
    """The suggestions naming a row of the user, or that the user decided or captured under
    any of the user's spellings, and the jobs and rejections of the user."""
    return await memory_steps.delete_link_suggestions_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )


async def _step_delete_change_requests_by_user(org: str, user_id: str) -> int:
    """The change requests on the user's memories and those the user made, under any of the
    user's spellings, and the user's name on the requests they decided."""
    return await memory_steps.delete_change_requests_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )


async def _step_delete_run_ledger_by_user(org: str, user_id: str) -> int:
    """The rows of the user's runs: those filed under the user id, and those whose person
    is one of the user's spellings (`CODE_CALLER`)."""
    return await ledger_steps.delete_run_ledger_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )


async def _step_delete_knowledge_reports_by_user(org: str, user_id: str) -> int:
    """The reports the user filed, and the user's name on the reports they took."""
    return await ledger_steps.delete_knowledge_reports_by_user(
        org, await folded_spellings(org, user_id)
    )


async def _step_delete_pg_reports_by_user(org: str, user_id: str) -> int:
    """Under the Postgres authority, the reports the user filed, and the user's name and
    words on those they maintained, under any of the user's spellings."""
    return await pg_steps.delete_pg_reports_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_corrections_by_user(org: str, user_id: str) -> int:
    """The corrections that rest on the user, and the user's name on those they decided."""
    return await ledger_steps.delete_corrections_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_pg_corrections_by_user(org: str, user_id: str) -> int:
    """Under the Postgres authority, the corrections that rest on the user, and the user's
    name and words on those they decided, under any of the user's spellings."""
    return await pg_steps.delete_pg_corrections_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_read_receipts_by_user(org: str, user_id: str) -> int:
    """The receipts that name the user, in `loom.read_receipts` and
    `loom.read_receipts_private`: as the end user (`user_id`), the token's subject
    (`actor`), the person read for (`person`) or a `user:` entry of the audience, under any
    spelling the directory ties to the user."""
    return await ledger_steps.delete_read_receipts_by_user(
        org, await folded_spellings(org, user_id)
    )


async def _step_delete_answer_feedback_by_user(org: str, user_id: str) -> int:
    """The user's labels and notes, the answers they asked, and answers for them alone,
    under any spelling the directory ties to the user."""
    return await ledger_steps.delete_answer_feedback_by_user(
        org, await folded_spellings(org, user_id)
    )


async def _step_delete_decision_strata_by_user(org: str, user_id: str) -> int:
    """The user's claims, labels and adjudications, and the decision samples they drew,
    under any spelling the directory ties to the user."""
    return await ledger_steps.delete_decision_strata_by_user(
        org, await folded_spellings(org, user_id)
    )


async def _step_delete_run_reads_by_user(org: str, user_id: str) -> int:
    """The runs' reads that name the user in `subjects`: as end user, token subject, run
    family or one of the request's principals, under any spelling the directory ties to
    the user (`_forget_recorded_reads`)."""
    n = await ledger_steps.delete_run_reads_by_user(org, await folded_spellings(org, user_id))
    await _forget_recorded_reads(org)
    return n


async def _step_delete_pg_run_reads_by_user(org: str, user_id: str) -> int:
    """`_step_delete_run_reads_by_user` under the Postgres authority."""
    n = await pg_steps.delete_pg_run_reads_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )
    await _forget_recorded_reads(org)
    return n


async def _step_delete_run_reads_by_session(org: str, namespace: str, session_id: str) -> int:
    """The runs' reads of one session of `namespace` (`_forget_recorded_reads`)."""
    n = await ledger_steps.delete_run_reads_by_session(org, namespace, session_id)
    await _forget_recorded_reads(org)
    return n


async def _step_delete_pg_run_reads_by_session(org: str, namespace: str, session_id: str) -> int:
    """`_step_delete_run_reads_by_session` under the Postgres authority."""
    n = await pg_steps.delete_pg_run_reads_by_session(org, namespace, session_id)
    await _forget_recorded_reads(org)
    return n


async def _step_delete_run_reads_by_ns(org: str, namespace: _NS) -> int:
    """The runs' reads of the namespace (`_forget_recorded_reads`): a read after the step
    that gave it a new incarnation stores a row under that one, which this deletes, and a
    mirror or a shadow has no incarnation of its own."""
    n = await ledger_steps.delete_run_reads_by_namespace(org, namespace)
    await _forget_recorded_reads(org)
    return n


async def _step_delete_pg_run_reads_by_ns(org: str, namespace: _NS) -> int:
    """`_step_delete_run_reads_by_ns` under the Postgres authority."""
    n = await pg_steps.delete_pg_run_reads_by_namespace(org, namespace)
    await _forget_recorded_reads(org)
    return n


async def _step_delete_pg_run_read_items_by_ns(org: str, namespace: _NS) -> int:
    """The item entries of the runs' reads of the namespace (`_step_delete_run_reads_by_ns`)."""
    n = await pg_steps.delete_pg_run_read_items_by_namespace(org, namespace)
    await _forget_recorded_reads(org)
    return n


async def _step_delete_pg_run_read_items_by_user(org: str, user_id: str) -> int:
    """The item entries of the runs' reads that name the user in `subjects`, as
    `_step_delete_pg_run_reads_by_user` matches them (`_forget_recorded_reads`)."""
    n = await pg_steps.delete_pg_run_read_items_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )
    await _forget_recorded_reads(org)
    return n


async def _step_delete_pg_run_read_items_by_session(
    org: str, namespace: str, session_id: str
) -> int:
    """The item entries of the runs' reads of one session of `namespace`
    (`_forget_recorded_reads`)."""
    n = await pg_steps.delete_pg_run_read_items_by_session(org, namespace, session_id)
    await _forget_recorded_reads(org)
    return n


async def _forget_recorded_reads(org: str) -> None:
    """Move the org's watermark of runs' reads (`run_reads.ERASED_KIND`), so each process
    records again a read it remembers recording, whose row the step may have deleted. On
    every run, whatever the delete counted: a rerun after a delete that landed before a
    crash finds no row, and must still move it."""
    await grant_cache.changed(org, kind=ERASED_KIND)


async def _step_delete_label_sets_by_user(org: str, user_id: str) -> int:
    """The label sets that hold a person entry of the user, plain or in a bot's form, under
    any spelling the directory ties to the user."""
    return await label_steps.delete_label_sets_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_pg_label_sets_by_user(org: str, user_id: str) -> int:
    """`_step_delete_label_sets_by_user` under the Postgres authority."""
    return await pg_steps.delete_pg_label_sets_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )


async def _step_recompute_kinds_of_user(org: str, user_id: str) -> int:
    """The status of the hypotheses the user's experiments assessed, set again once the
    user's rows are tombstoned: those experiments no longer count. As the process, over
    each whole namespace, never the user's scope."""
    return await kind_status.after_erased_user(org, user_id, actor=ERASURE_ACTOR)


async def _step_delete_code_links_by_user(org: str, user_id: str) -> int:
    """The user's code links, erased under the link worker's queue lease, which every
    cursor write is under: no pass then publishes a cursor it read before the erasure."""
    async with queue_lease(wait_s=_LINK_PASS_WAIT_S):
        return await memory_steps.delete_code_links_by_user(org, user_id)


async def _step_delete_code_links_by_ns(org: str, namespace: _NS) -> int:
    """The namespace's code links, as `_step_delete_code_links_by_user`."""
    async with queue_lease(wait_s=_LINK_PASS_WAIT_S):
        return await memory_steps.delete_code_links_by_namespace(org, namespace)


async def _step_delete_living_documents_by_user(org: str, user_id: str) -> int:
    """The parse records, anchors, marks and links of the documents the user wrote, by
    whole key, under any spelling the directory ties to the user, and the links naming
    the user's documents, with the user's name blanked where a namespace's anchor rules
    or a repository's documents options record them as a setter; the anchor reconcile
    then parses the documents still live again, so another writer's anchors and marks
    come back from the text, and observes the pages built from the user's documents,
    which find them gone. The pages whose rests_on edges go are queued to settle their
    decision marks (a decision whose only writer was the user holds no row now) before
    the deletes, since a retried step finds no link row naming them, and again after:
    an item served while the deletes run reads an edge they then delete. The rows
    deleted, not those rewritten."""
    from server.knowledge.app import anchor_reconcile

    spellings = await folded_spellings(org, user_id)
    resting = await living_steps.resting_pages_by_user(org, spellings)
    await anchor_reconcile.focus(org, documents=sorted(resting), live_only=True, settle=True)
    deleted, documents = await living_steps.delete_by_user(org, spellings)
    await anchor_reconcile.focus(
        org, documents=sorted(documents | resting), live_only=True, settle=True
    )
    return deleted


async def _step_delete_living_documents_by_ns(org: str, namespace: _NS) -> int:
    """The namespace's parse records, anchors, marks, anchor rules and links, the links
    naming its documents or resting on its decisions, and its decisions' addresses in
    other namespaces' decision marks; the anchor reconcile then observes the pages of
    other namespaces built from them, which find them gone. The pages resting on its
    decisions are queued first to settle their decision marks, then scrubbed, before
    the deletes: once the scrub and the deletes land, no row names them, and a retried
    step would find none. They are queued again after, with the pages whose edges were
    scrubbed: an item served while the writes run reads an edge they then change."""
    from server.knowledge.app import anchor_reconcile

    resting = await living_steps.resting_pages_by_namespace(org, namespace)
    await anchor_reconcile.focus(org, documents=sorted(resting), live_only=True, settle=True)
    await living_steps.scrub_namespace_addresses(org, resting, namespace)
    deleted, scrubbed = await living_steps.delete_by_namespace(org, namespace)
    await anchor_reconcile.focus(
        org, documents=sorted(scrubbed | resting), live_only=True, settle=True
    )
    return deleted


async def _step_delete_document_drafts_by_user(org: str, user_id: str) -> int:
    """Every version of each document draft the user wrote, decided or authorized, under
    any spelling the directory ties to the user."""
    return await living_steps.delete_drafts_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_document_drafts_by_ns(org: str, namespace: _NS) -> int:
    """The namespace's document drafts."""
    return await living_steps.delete_drafts_by_namespace(org, namespace)


async def _step_release_erased(org: str, namespace: _NS) -> int:
    """The namespace's legal holds placed by the second the erasure was recorded in:
    active ones marked `erased_at` (they keep enforcing, and a release writes them
    scrubbed), released ones scrubbed to their numbers, in ClickHouse and then in their
    record. A hold placed later is neither."""
    from server.knowledge.app import legal_holds

    cut = recorded_at()
    marked = await legal_holds.mark_erased(org, namespaces_of(namespace), placed_before=cut)
    scrubbed = await ledger_steps.scrub_released_holds_by_namespace(
        org, namespace, placed_before=cut
    )
    await legal_holds.record(scrubbed)
    return marked + len(scrubbed)


async def _step_delete_discussion_turns_by_user(org: str, user_id: str) -> int:
    """The turn maps of the documents the user wrote, by whole key, under any spelling the
    directory ties to the user."""
    return await discussion_turn_steps.delete_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_discussion_turns_by_ns(org: str, namespace: _NS) -> int:
    """The namespace's turn maps."""
    return await discussion_turn_steps.delete_by_namespace(org, namespace)


async def _step_delete_item_links_by_user(org: str, user_id: str) -> int:
    """The links, end rows and aliases the user wrote, those with an end at the user's
    person entity and the person: assertions the user made, whoever owns them, by whole
    key under every spelling the directory ties to the user."""
    return await item_link_steps.delete_links_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_document_facets_by_user(org: str, user_id: str) -> int:
    """The facet values and derivation records the user wrote and the person facet values
    naming the user, by whole key under every spelling the directory ties to the user."""
    return await item_link_steps.delete_facets_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_link_audits_by_user(org: str, user_id: str) -> int:
    """The extractor audit samples the user labelled or that end at the user's person
    entity, by whole key under every spelling the directory ties to the user."""
    return await item_link_steps.delete_audits_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_archive_imports_by_user(org: str, user_id: str) -> int:
    """The user's name on the archive import decisions they made, blanked under any
    spelling the directory ties to the user."""
    return await archive_steps.blank_by_user(org, await folded_spellings(org, user_id))


async def _step_scrub_compliance_exports_by_user(org: str, user_id: str) -> int:
    """The user's name on the evidence pack exports they made, blanked under any spelling
    the directory ties to the user; the exports stay."""
    return await compliance_export_steps.blank_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_archive_imports_by_ns(org: str, namespace: _NS) -> int:
    """The namespace's archive import jobs and decisions."""
    return await archive_steps.delete_by_namespace(org, namespace)


async def _step_delete_documents_by_ns(org: str, namespace: _NS, *, rows_only: bool = False) -> int:
    """Erase the namespace's uploaded originals, then delete its
    whole-document rows. The originals go first, while
    the rows their erasure is stamped on still exist. One step owns both, so
    the census rows for loom.documents and loom.document_blobs re-open it.
    `rows_only`, which a replay after a ClickHouse restore sets (`replay.replay`): the
    originals step deletes no object of the bucket (`_step_erase_blobs_by_ns`)."""
    await _step_erase_blobs_by_ns(org, namespace, rows_only=rows_only)
    await memory_steps.delete_ingestions_by_namespace(org, namespace)
    return await memory_steps.delete_documents_by_namespace(org, namespace)


async def _step_delete_usage_events_by_ns(org: str, namespace: _NS) -> int:
    """The namespace's usage events, under its credit-retraction claim, which a
    retraction holds until its compensation can no longer land: none lands after this."""
    saga, _ = current_saga()
    async with run_feedback.retractions_held(org, namespaces_of(namespace), saga=saga):
        return await ledger_steps.delete_usage_events_by_namespace(org, namespace)


async def _step_scrub_events_by_user(org: str, user_id: str) -> int:
    """The user's ledger rows, those answered to them under any of their spellings
    included, and spend rollup rows, then this process's cached spend of the org, which
    may hold the user's figure (`budget.forget_org`)."""
    scrubbed = await memory_steps.scrub_events_by_user(
        org, user_id, await folded_spellings(org, user_id)
    )
    budget.forget_org(org)
    return scrubbed


async def _step_scrub_usage_labels_by_user(org: str, user_id: str) -> int:
    """The usage labels the user posted, under every spelling of their principal, in the
    namespaces that held one when read, each under its credit-retraction claim as for a
    namespace. A label posted in another namespace after the read is left alone: the
    census counts the user's labels across the org, so the saga runs the step again, and
    the rerun claims that namespace."""
    spellings = await folded_spellings(org, user_id)
    namespaces = await ledger_steps.usage_label_namespaces(org, spellings)
    if not namespaces:
        return 0
    saga, _ = current_saga()
    async with run_feedback.retractions_held(org, namespaces, saga=saga):
        return await ledger_steps.scrub_usage_labels_by_user(org, spellings, namespaces)


async def _step_scrub_stewardship_by_user(org: str, user_id: str) -> int:
    """The user as a steward and as the principal that assigned or reviewed, under every
    spelling the directory ties to them. The items stay, unassigned."""
    return await ledger_steps.scrub_stewardship_by_user(org, await folded_spellings(org, user_id))


async def _step_scrub_decision_reviews_by_user(org: str, user_id: str) -> int:
    """The user as the reviewer of a decision, under every spelling the directory ties to
    them, with their reason and note. The records stay, by `<erased>`."""
    return await ledger_steps.scrub_decision_reviews_by_user(
        org, await folded_spellings(org, user_id)
    )


# The identity of a shared proven-query record: agent, user and session `-`.
_PROVEN_IDENTITY: Final = ("-", "-", "-")


async def _step_purge_proven_queries_by_user(org: str, user_id: str) -> int:
    """The shared proven-query records the user alone wrote, found by the principal their
    actor names under every spelling the directory ties to them, in ClickHouse's rows and
    history and in the Postgres authority, as the census counts them
    (`steps_proven.proven_records`), purged with every version, copy and search row
    (`decision_purge.purge_keys`, with no lineage). A key another writer also wrote a
    version at, in either store, stays. A key a purge leaves unconfirmed is purged again
    once the purge's own mutations, which carry the step's tag, finish, each waited for up
    to `erasure_mutation_wait_s` (`_own_mutations_waited`). With none of them left, a
    mutation another writer runs on a purge table holds the rest back (`MutationsAhead`,
    whose attempt the saga gives back); with none of those either, the step purges once
    more, then fails, and the saga runs it again, which finds the key by its history."""
    own = (await proven_steps.proven_records(org, await folded_spellings(org, user_id))).own()
    every = [(ns, *_PROVEN_IDENTITY, k) for ns, k in sorted(own)]
    if not every:
        return 0
    saga, _ = current_saga()
    tag = step_tag()
    left, idle = every, False
    while True:
        done = await decision_purge.purge_keys(
            org,
            left,
            identity=_PROVEN_IDENTITY,
            lineage=False,
            cause=ERASURE_CAUSE,
            pass_id=saga,
            vectors="now",
            saga=saga,
            tag=tag,
        )
        left = sorted(set(left) - set(done))
        if not left:
            return len(every)
        if await _own_mutations_waited(tag):
            idle = False
            continue
        unconfirmed = f"{len(left)} of {len(every)} proven-query records are not confirmed purged"
        if await decision_purge.mutations_running():
            raise MutationsAhead(f"{unconfirmed}: another writer's mutation runs first")
        if idle:
            raise RuntimeError(unconfirmed)
        idle = True


async def _own_mutations_waited(tag: str) -> bool:
    """Whether a mutation carrying the step's `tag` was pending on a purge table; each
    such table's is waited out (`wait_for_saga_mutations`). Outside a saga a mutation
    carries no tag, so none is the step's."""
    if not tag:
        return False
    waited = False
    for table in decision_purge.MUTATION_TABLES:
        if await find_pending_mutation(table, tag) is not None:
            await wait_for_saga_mutations(table)
            waited = True
    return waited


async def _step_scrub_pg_principals_by_user(org: str, user_id: str) -> int:
    """Under the Postgres authority, the user as the verifier, the lock holder, the resolver
    or the writer of a memory head or journal row of any writer (`MEMORY_PRINCIPALS`),
    under every spelling the directory ties to them, then the wait for the publishers that
    may still send one as it was."""
    return await pg_steps.scrub_pg_principals(org, await folded_spellings(org, user_id))


async def _step_scrub_principals_by_user(org: str, user_id: str) -> int:
    """The user as the verifier, the lock holder, the resolver or the writer of a memory of
    any writer, on every version of its rows and its history, under every spelling the
    directory ties to them (`MEMORY_PRINCIPALS`). The checks, the locks, the markers and
    the versions stay, by `<erased>`, as the review records do."""
    return await memory_steps.scrub_principals_by_user(org, await folded_spellings(org, user_id))


async def _step_blank_requester_by_user(org: str, user_id: str) -> int:
    """The user as a source removal's requester and as the admin who wrote, confirmed or
    removed a source's rules and changes, under every spelling the directory ties to them.
    The rows stay, the requester blank and the admin `<erased>`."""
    return await ledger_steps.blank_source_requester_by_user(
        org, await folded_spellings(org, user_id)
    )


async def _step_delete_pg_tasks_by_user(org: str, user_id: str) -> int:
    """Under the Postgres authority, the reminder tasks whose brief names the user and the
    questions addressed to them or posted by their token, under every spelling the
    directory ties to them."""
    return await pg_steps.delete_pg_tasks_by_user(org, await folded_spellings(org, user_id))


async def _step_delete_person_tasks_by_user(org: str, user_id: str) -> int:
    """The reminder tasks whose brief names the user and the questions addressed to them
    or posted by their token, under every spelling the directory ties to them."""
    return await ledger_steps.delete_person_tasks_by_user(org, await folded_spellings(org, user_id))


async def _step_scrub_schema_checks_by_user(org: str, user_id: str) -> int:
    """The user as the principal that wrote a schema-check row, under every spelling the
    directory ties to them. The rows stay."""
    return await ledger_steps.scrub_schema_checks_by_user(org, await folded_spellings(org, user_id))


async def _step_scrub_pg_schema_checks_by_user(org: str, user_id: str) -> int:
    """The schema-check definitions the user wrote, in Postgres, under every spelling the
    directory ties to them. The rows stay."""
    return await pg_steps.scrub_pg_schema_checks_by_user(org, await folded_spellings(org, user_id))


async def _step_scrub_entity_decisions_by_user(org: str, user_id: str) -> int:
    """The user as the principal that made or revoked an identity decision, under every
    spelling the directory ties to them. The decisions stay, in force or revoked as they
    were."""
    return await ledger_steps.scrub_entity_decisions_by_user(
        org, await folded_spellings(org, user_id)
    )


async def erase_entity_person(
    org: str,
    contact_keys: Sequence[str],
    *,
    user_id: str | None,
    spellings: Sequence[str] = (),
    namespaces: Sequence[str] | None = None,
) -> int:
    """The person's entity rows (`entity_person_erasure.plan`) in every namespace of the
    org, or in `namespaces` alone: the mention links naming them, their alias rows and
    pair rows, then, with `spellings`, the user as the principal of the pair rows left,
    then their records last, so a cut run leaves the records the census counts and the
    rerun plans again from them. BackendUnavailableError when a row the records anchor is
    still stored after its delete: the records stay, and the saga runs the step again. No
    hold filter binds the deletes: the plan is read from the records the step deletes, so
    a release leg could not find a held document's mention links of the person again."""
    p = await entity_person_erasure.plan(org, contact_keys, user_id=user_id, namespaces=namespaces)
    rows = _dependents(p, contact_keys, namespaces)
    counts = await entity_steps.delete_entity_dependents(org, rows)
    scrubbed = await ledger_steps.scrub_entity_pairs_by_user(org, spellings) if spellings else 0
    left = {t: n for t, n in (await entity_steps.entity_dependents_left(org, rows)).items() if n}
    if left:
        raise BackendUnavailableError(
            f"entity rows of the person remain after their deletes: {left}"
        )
    counts[entity_steps.RECORDS_TABLE] = await entity_steps.delete_entity_records_of(
        org, p.own, p.joined, contact_keys, user_id, namespaces
    )
    log.info(
        "erasure: %s entity rows of a person deleted %s, pair rows scrubbed %d",
        org,
        counts,
        scrubbed,
    )
    return sum(counts.values()) + scrubbed


async def entity_person_residue(
    org: str, contact_keys: Sequence[str], namespaces: Sequence[str] | None
) -> dict[str, int]:
    """The person's entity rows `erase_entity_person` deletes still stored, per table,
    planned again in the same reach: the speaker erasure's census of them."""
    p = await entity_person_erasure.plan(org, contact_keys, user_id=None, namespaces=namespaces)
    out = await entity_steps.entity_dependents_left(org, _dependents(p, contact_keys, namespaces))
    out[entity_steps.RECORDS_TABLE] = await entity_steps.entity_records_left(
        org, p.own, p.joined, contact_keys, None, namespaces
    )
    return out


def _dependents(
    p: entity_person_erasure.PersonPlan,
    contact_keys: Sequence[str],
    namespaces: Sequence[str] | None,
) -> entity_steps.Dependents:
    """The rows the records of the plan `p` anchor, in the erasure's reach."""
    return entity_steps.Dependents(
        address_keys=p.address_keys,
        owners=p.alias_owners,
        keyed=p.end_keys,
        ends=sorted(p.ends),
        kept_rows=p.kept_rows,
        contact_keys=contact_keys,
        reach=namespaces,
    )


# The ledger row of the user saga whose steps or census run (`pinning_in`); None outside one.
_PIN_ROW: contextvars.ContextVar[Mapping[str, Any] | None] = contextvars.ContextVar(
    "loom_erasure_pin_row", default=None
)


async def pin_person_hashes(org: str, user_id: str, row: RequestRow) -> None:
    """Pin in user saga `row`, once, the person hashes of the emails the directory ties to
    the user as verified, which `personal.retire` unties later in the saga: in the row's
    `detail`, which each checkpoint writes, and under Postgres in the saga's Postgres ledger
    row too, which keeps the first pin and which a replay after a ClickHouse restore reads.
    Each run writes the pin there again. Raises when the directory cannot be read."""
    hashes = receipts.pinned_person_hashes(row)
    if hashes is None:
        hashes = await _verified_person_hashes(org, user_id)
        row["detail"] = receipts.pin_detail(hashes, str(row.get("detail") or ""))
    if pg.enabled():
        await erasure_pg_ledger.pin_person_hashes(org, str(row["id"]), hashes)


@contextmanager
def pinning_in(row: Mapping[str, Any]) -> Iterator[None]:
    """Inside the block, `verified_contact_keys` keys the person hashes the ledger row
    `row` of a user saga pins (`pin_person_hashes`)."""
    token = _PIN_ROW.set(row)
    try:
        yield
    finally:
        _PIN_ROW.reset(token)


async def verified_contact_keys(org: str, user_id: str) -> list[str]:
    """The entity person keys of the user's verified emails (`aliases.verified_spellings`):
    an address the account only claims reaches no one's entity rows, since a tie to
    another person's address would erase theirs. Inside `pinning_in`, the emails' person
    hashes are those the saga's row pins, so its steps, its census, a resume, a replay
    and `loom erasure-re-verify` key the same ones; the directory is read only when the
    row pins none. Raises when the directory cannot be read, or when the user has an
    email and the entity hash key cannot be loaded: the step fails closed and the saga
    runs it again."""
    row = _PIN_ROW.get()
    hashes = None if row is None else receipts.pinned_person_hashes(row)
    if hashes is None:
        hashes = await _verified_person_hashes(org, user_id)
    if not hashes:
        return []
    return await scope_entity_keys(hashes)


async def _verified_person_hashes(org: str, user_id: str) -> list[str]:
    """The person hashes of the emails the directory ties to the user as verified."""
    from server.auth.aliases import verified_spellings

    spellings = await verified_spellings(org, user_id)
    return sorted(
        {person_hash(org, "email", s) for s in spellings if keyed_hash.contains_contact(s)}
    )


async def scope_entity_keys(email_hashes: Iterable[str]) -> list[str]:
    """The entity person keys of a stored speaker scope's emails, which it holds as
    `person_hash(org, "email", e)` values: the keys `person_identity.email_keys` draws
    from each clear email, sorted and distinct. EntityKeyUnavailable while the entity hash
    key cannot be loaded: the caller fails closed."""
    await entity_key.ensure()
    return keyed_hash.contact_keys(email_hashes)


async def census_contact_keys(org: str, scope_type: str, scope_value: object) -> list[str]:
    """The entity person keys a census of the scope counts a person's entity rows under:
    the user's verified emails' (`verified_contact_keys`, those the saga's row pins
    inside `pinning_in`) for a user scope, none for any other."""
    if scope_type != "user_id":
        return []
    return await verified_contact_keys(org, str(scope_value))


async def _step_erase_entity_person_by_user(org: str, user_id: str) -> int:
    """The user's entity rows in every namespace of the org (`erase_entity_person`), found
    by their verified emails and their user id, and the user as the principal that wrote
    or revoked a pair row left, under every spelling the directory ties to them: those
    decisions stay, in force or revoked as they were."""
    return await erase_entity_person(
        org,
        await verified_contact_keys(org, user_id),
        user_id=user_id,
        spellings=await folded_spellings(org, user_id),
    )


async def _step_revoke_grants_by_user(org: str, user_id: str) -> int:
    """Every grant naming the user as a principal, `user:<user_id>`, revoked (which moves
    the watermark) and then deleted; then the user's id off the grants they gave others and
    the invitations they made. Returns the grants revoked. Under Postgres `pg_grants.revoke`
    has revoked and deleted the head's grants and `pg_invites.forget_maker` has taken the
    user off the invitations, which are Postgres rows, and this step deletes the frozen
    ClickHouse rows and sends Postgres nothing."""
    from server.identity.app.invites import forget_maker

    principal = "user:" + user_id
    revoked = 0
    if not pg.enabled():
        revoked = await _revoke_and_forget_granter(org, principal)
        await forget_maker(org, principal)
    await principal_steps.delete_grant_rows_of_user(org, user_id)
    return revoked


async def _step_delete_consents_by_user(org: str, user_id: str) -> int:
    """The consents naming the user under any of their spellings, as the person who gave
    one or opted out of a group consent, the org admin who set a group consent, or the
    operator who revoked one: each unended one revoked, then every version deleted.
    Returns the rows deleted."""
    return await _delete_consents(
        org, CONSENT_PERSON, {"spellings": await folded_spellings(org, user_id)}
    )


async def _step_delete_consents_by_ns(org: str, namespace: _NS) -> int:
    """The consents that name the namespace: one whose newest version names it revoked if
    unended, then every version deleted; one narrowed since, whose newest version no longer
    names it, keeps that version, and only its older versions that name it are deleted."""
    scope = namespace if isinstance(namespace, str) else list(namespace)
    return await _delete_consents(org, CONSENT_NS, {"ns": scope})


async def _delete_consents(org: str, where: str, params: dict[str, Any]) -> int:
    """The consents with a version `where` matches. One whose newest version matches too
    is ended: revoked first while unended, an expired one too while a token minted under
    it may live (`consent.revoke`: its tokens refused, then its tombstone with the
    restrictive record), then every version deleted, so no older version is served as the
    consent again. One whose newest version does not match stays as that version, and
    only its older versions that match are deleted. A consent revoked already is left as
    it is, so a resumed saga writes nothing twice. Returns the rows deleted."""
    from server.auth import consent
    from server.memory.app.provenance import writer_actor

    matched = await principal_steps.matched_consents(org, where, params, unended=consent.UNENDED)
    revoked = [
        consent.ConsentKey(c.bot_id, c.person_id, c.consent_id)
        for c in matched
        if c.named and c.unended
    ]
    await consent.revoke_each(org, revoked, by=writer_actor("-"), reason="erasure")
    ended = [c.consent_id for c in matched if c.named]
    narrowed = {c.consent_id: c.version for c in matched if not c.named}
    deleted = await principal_steps.delete_consents(org, ended)
    return deleted + await principal_steps.delete_older_versions(org, where, params, narrowed)


async def _step_revoke_pg_grants_by_user(org: str, user_id: str) -> int:
    """`grants.revoke` in the Postgres head: each grant revoked in its own transaction, the
    user's id off the grants they gave, then their rows deleted with the step's mark."""
    revoked = await _revoke_and_forget_granter(org, "user:" + user_id)
    await pg_steps.delete_pg_grants_by_user(org, user_id)
    return revoked


async def _step_forget_pg_invite_maker_by_user(org: str, user_id: str) -> int:
    """The invitations of `grants.revoke` in their Postgres table: the user's id off every
    invitation they made and each open one closed, each under its claim in a transaction
    of its own, then the step's mark. Returns the invitations changed."""
    from server.identity.app.invites import forget_maker

    changed = await forget_maker(org, "user:" + user_id)
    await pg_steps.mark_pg_step(org)
    return changed


async def _revoke_and_forget_granter(org: str, principal: str) -> int:
    """Revoke every grant naming `principal`, each under its claim, and blank it as the
    issuer of the grants it gave others. Returns the grants revoked."""
    from server.identity.app.grants import forget_granter, revoke_subject
    from server.memory.app.provenance import writer_actor

    revoked = await revoke_subject(org, principal, actor=writer_actor("-"), erasure=True)
    await forget_granter(org, principal)
    return revoked


async def _step_remove_from_groups_by_user(org: str, user_id: str) -> int:
    """Each group under the claim a SCIM change of it holds, so a PATCH that
    read the group first cannot put the user back. Under Postgres the groups are a
    head, which `pg_groups.remove_member` changes, and this step takes the user out
    of the ClickHouse groups its copy left frozen."""
    if pg.enabled():
        await principal_steps.remove_from_frozen_groups(org, user_id)
        return 0
    removed = 0
    groups = await principal_steps.groups_of_user(org, user_id)
    if not groups:
        return 0
    async with grant_cache.announced(org, kind=grant_cache.GROUPS):
        for group_id in groups:
            async with group_change(org, group_id):
                removed += await principal_steps.remove_from_group(org, group_id, user_id)
    return removed


async def _step_remove_from_pg_groups_by_user(org: str, user_id: str) -> int:
    """`groups.remove_member` in the Postgres head: each group under its SCIM claim, each
    removal in its own transaction moving the groups generation, then the step's mark."""
    removed = 0
    member = "user:" + user_id
    for group_id in await pg_groups.member_groups(org, member):
        async with group_change(org, group_id):
            removed += await pg_groups.remove_member(org, group_id, member)
    await pg_steps.mark_pg_step(org)
    return removed


async def _step_retire_personal_collection_by_user(org: str, user_id: str) -> int:
    """Under the directory row's claim (`_retire_personal`). Under Postgres the directory is
    a head, which `pg_personal.retire` rewrites, and ClickHouse holds its mirror."""
    if pg.enabled():
        return 0
    return await _retire_personal(org, user_id, principal_steps.retire_personal_collection_by_user)


async def _step_retire_pg_personal_collection_by_user(org: str, user_id: str) -> int:
    return await _retire_personal(org, user_id, pg_steps.retire_pg_personal_collection_by_user)


async def _retire_personal(
    org: str, user_id: str, retire: Callable[[str, str], Awaitable[int]]
) -> int:
    """`retire` under the personal collection's directory claim, which `namespace.delete`
    holds too."""
    from server.auth.authz import identity_write

    async with account_change(org, personal_name(org, "user:" + user_id)):
        with identity_write(org):
            return await retire(org, user_id)


async def _step_retire_knowledge_sources_by_ns(org: str, namespace: _NS) -> int:
    """Before every step that deletes a document or a job, so no source writes back what
    the later steps erase. Under the Postgres authority `pg_knowledge_sources.retire` has
    retired the sources just before, and this step retires the rows the first boot left in
    ClickHouse."""
    from server.core import pg

    if pg.enabled():
        return await retire_frozen_sources(org, namespaces_of(namespace))
    return await retire_sources_of(org, namespaces_of(namespace), wait_s=_SOURCE_RETIRE_WAIT_S)


async def _step_delete_catalog_index_by_ns(org: str, namespace: _NS) -> int:
    """The namespace's catalogue lines, under each namespace's index lease: a refresh
    that read the sources before `knowledge_sources.retire` writes no line after the
    delete, and one that starts later finds no source to index."""
    # The catalogue's imports reach the document writes, which import this module.
    from server.knowledge.app import catalog_section

    names = namespaces_of(namespace)
    async with catalog_section.index_leases(org, names, wait_s=_SOURCE_RETIRE_WAIT_S):
        return await ledger_steps.delete_catalog_index_by_namespace(org, namespace)


async def _step_retire_pg_knowledge_sources_by_ns(org: str, namespace: _NS) -> int:
    """Under the Postgres authority, before every step that deletes a document or a job:
    the sources retired as `knowledge_sources.retire` retires them on ClickHouse alone,
    under each namespace's lease, then any registry row still active or holding a
    credential retired in the statement that marks the step (a Postgres restore's replay
    finds those)."""
    names = namespaces_of(namespace)
    retired = await retire_sources_of(org, names, wait_s=_SOURCE_RETIRE_WAIT_S)
    return retired + await pg_steps.retire_pg_sources_by_namespace(org, names)


async def _step_count_media_jobs_by_ns(org: str, namespace: _NS) -> int:
    """The scope's audio and video jobs that wait for or run their transcription, in the
    store that holds the jobs: the calls the step that deletes the jobs cuts or keeps from
    starting (`JOB_DELETE_STEPS`), as a running call's watch reads its job gone. After the
    sources' retirement, so no turn queues another. It changes nothing, so a resumed saga
    that skips it loses only the count."""
    return await ingest_jobs.open_transcriptions(org, namespaces_of(namespace))


async def _step_revoke_worker_credentials_by_ns(org: str, namespace: _NS) -> int:
    """Before the step that deletes the namespace's worker account rows, the only record
    of where a person's upstream token is: each account's worker deletes the token, and
    the step fails, to run again, while one has not confirmed. The account table exists
    only under the Postgres authority."""
    from server.core import pg

    if not pg.enabled():
        return 0
    return await revoke_for_namespaces(org, namespaces_of(namespace), wait_s=REVOKE_WAIT_S)


async def mirrors_of(
    org: str, namespace: _NS, *, live_only: bool = False, ch: _CHClient | None = None
) -> dict[str, str]:
    """The named namespaces' mirrors (`knowledge_mirrors.mirrors_of`), read from every
    replica's writes; a mirror has none of its own."""
    if not (named := [ns for ns in namespaces_of(namespace) if not is_mirror_name(ns)]):
        return {}
    with sequential_reads():
        return await knowledge_mirrors.mirrors_of(org, named, live_only=live_only, ch=ch)


@asynccontextmanager
async def erased_scope(
    org: str, scope_type: str, scope_value: _NS, *, ch: _CHClient | None = None
) -> AsyncIterator[_NS]:
    """The scope a namespace step erases and a census counts: every named namespace, the
    derived shadow of each that is not a reserved name (`naming.shadow_of`), and every
    mirror they have had."""
    names = namespaces_of(scope_value) if scope_type == "namespace" else []
    mirrors = list(await mirrors_of(org, names, ch=ch))
    shadows = [shadow_of(ns) for ns in names if ns and not is_reserved_name(ns)]
    if not mirrors and not shadows and not any(is_mirror_name(ns) for ns in names):
        yield scope_value
        return
    # A scope that names one of its own mirrors or shadows lists it once.
    yield list(dict.fromkeys([*names, *shadows, *mirrors]))


async def _step_delete_label_state_by_ns(org: str, namespace: _NS) -> int:
    """The namespaces' label state and the label settings of each named one, so a later
    owner of the name inherits none (`steps_labels`); then every process drops the org's
    cached label state. The rows deleted."""
    n = await label_steps.delete_label_state_by_namespace(org, namespace)
    named = [ns for ns in namespaces_of(namespace) if ns and not is_reserved_name(ns)]
    settings_rows = await label_steps.delete_label_settings_by_namespace(org, named)
    if named:
        # On every run, whatever the delete counted: a rerun after a delete that landed
        # before a crash finds no row, and must still move the watermark.
        await grant_cache.changed(org, kind=namespace_labels.KIND)
    return n + settings_rows


async def _step_bump_incarnations_by_ns(org: str, namespace: _NS) -> int:
    """Each named namespace's new incarnation (`namespace_labels.bump_incarnation`): the
    second the erasure was recorded times 10^9, so a resumed or replayed run writes the
    same one. A label entry of an earlier incarnation is then held by no reader. The ledger
    records whole seconds, so two erasures of a name recorded in one second share an
    incarnation. A mirror or a shadow has none of its own. The namespaces written."""
    named = [ns for ns in namespaces_of(namespace) if ns and not is_reserved_name(ns)]
    if named:
        incarnation = label_reach.incarnation_at(recorded().timestamp())
        await namespace_labels.bump_incarnation(org, named, incarnation)
    return len(named)


async def _step_forget_mirrors_by_ns(org: str, namespace: _NS) -> int:
    """After every Loom step that erases a mirror's rows, before the backends and the
    census: writes the named namespaces' live mirrors `deleted`, so the name registered
    again gets a new one; a scope of only mirrors forgets none. Under the Postgres
    authority the rows the first boot left in ClickHouse; `pg_knowledge_mirrors.forget`
    then forgets the Postgres rows."""
    from server.core import pg

    if pg.enabled():
        named = [ns for ns in namespaces_of(namespace) if not is_mirror_name(ns)]
        return await knowledge_mirrors.forget_frozen(org, named)
    found = await mirrors_of(org, namespace, live_only=True)
    await knowledge_mirrors.forget_mirrors(org, found)
    return len(found)


async def _step_forget_pg_knowledge_mirrors_by_ns(org: str, namespace: _NS) -> int:
    named = [ns for ns in namespaces_of(namespace) if not is_mirror_name(ns)]
    return await pg_steps.forget_pg_knowledge_mirrors_by_namespace(org, named)


async def _step_forget_optout_adder_by_user(org: str, user_id: str) -> int:
    """The user as the admin who added people to a namespace's attribution opt-out list,
    under every spelling the directory ties to them: each such entry's `added_by` is
    blanked under the namespace's directory claim, the whole row carried. The entries
    stay: a person's opt-out outlives the admin who recorded it. The entries blanked. A
    list this build does not read (a newer build's) stops no other: the step blanks every
    list it reads, then fails, so a later run reaches the rest. A replay of a completed
    erasure names the second it completed in (`completed`): an entry the user added in a
    later second is a new write and keeps its adder. The head's rewrite takes a second
    above the row and never the clock (`keep_date`), so the row keeps the date of its last
    writer, which the check after a Postgres failover reads."""
    forms = frozenset(ledger_steps.requester_forms(await folded_spellings(org, user_id)))
    through = completed()
    with own_write_reads():
        listed = await principal_steps.opt_out_lists(org)

    def edit(held: dict[str, Any] | None) -> dict[str, Any] | None:
        return held and {**held, OPT_OUT: forget_adder(held.get(OPT_OUT), forms, through)[0]}

    blanked, unread = 0, 0
    for namespace in sorted(listed):
        try:
            if not forget_adder(listed[namespace], forms, through)[1]:
                continue
        except ValueError:
            unread += 1
            continue
        async with account_change(org, namespace):
            with own_write_reads():
                row = await principal_steps.namespace_row(org, namespace)
            try:
                stored, n = forget_adder((row or {}).get(OPT_OUT), forms, through)
            except ValueError:
                unread += 1
                continue
            if row is None or n == 0:
                continue
            stamp = max(naive_utc_now_seconds(), row["updated_at"] + timedelta(seconds=1))
            await namespace_rows.write(
                org, [{**row, OPT_OUT: stored, "updated_at": stamp}], edit=edit, keep_date=True
            )
            blanked += n
    if unread:
        raise ValueError(f"{unread} attribution opt-out lists did not read")
    return blanked


async def _step_forget_collection_owner_by_user(org: str, user_id: str) -> int:
    """The tree's rows, and under ClickHouse-only the directory's. Under Postgres the tree
    and the directory are heads, which `pg_collections.forget_owner` rewrites, and this
    step blanks the user in the ClickHouse tree the head's copy left frozen: no writer but
    the copy touches it, so no claim covers it."""
    if pg.enabled():
        await principal_steps.forget_frozen_owner(org, user_id)
        return 0
    created = await principal_steps.collections_created_by(org, user_id)
    return await _forget_owner(
        org, user_id, created, principal_steps.forget_collection_owner_by_user
    )


async def _step_rewrite_org_identity_members_by_user(org: str, user_id: str) -> int:
    """The user out of the org identity source's memberships, while their spellings still
    hold their verified aliases: their addresses written `erased` first, so every later
    write of a turn holds them out; then, once the designated source's turns that read the
    lists before those rows have ended, each membership row naming them rewritten without
    them, and every older version that names them deleted. A turn still running past the
    wait fails the step (SpeakerTurnsRunning) and the saga's rerun repeats it."""
    from server.erasure.app import speaker_saga  # it imports this module

    spellings = await folded_spellings(org, user_id)
    await org_identity.write_erased(org, [s for s in spellings if "@" in s])
    src = await org_identity.source_of(org)
    if src is not None:
        running = await speaker_documents.running_turns(org, [src.namespace])
        await speaker_documents.wait_turns_end(
            running,
            deadline=time.monotonic() + speaker_saga.turn_wait_max_s(),
            poll_s=speaker_saga.TURN_WAIT_POLL_S,
        )
    rewritten = await org_identity.rewrite_members(org, spellings)
    return rewritten + await ledger_steps.delete_org_identity_members_by_user(org, spellings)


async def _alias_names(org: str, user_id: str) -> tuple[list[str], list[str]]:
    """The user's spellings, which find the aliases whose person they are, and of them the
    addresses the claim check counts as the user's (`alias_rows.addresses_of`), which find
    the aliases at an address of theirs."""
    spellings = await folded_spellings(org, user_id)
    return spellings, await alias_rows.addresses_of(org, spellings, _default_client())


async def _keep_alias_addresses(org: str, spellings: list[str], addresses: list[str]) -> None:
    """The address of every alias row the step deletes, in any state, recorded in the
    address history before the delete, under the org's alias lease the caller holds: a mail
    source's guard still refuses a mailbox at an address that was the user's alias once the
    row is gone. The user's own spellings stay refused by the `erased` rows
    `org_identity_members.rewrite` wrote."""
    held = await alias_rows.stored_addresses(org, spellings, addresses, _default_client())
    await mail_guard.keep_alias_addresses(org, held)


async def _step_delete_pg_person_aliases_by_user(org: str, user_id: str) -> int:
    """The user's email aliases out of the Postgres head, their addresses kept in the
    address history first, and the user's name off the aliases they entered for others,
    under the org's alias lease, so no claim or proof that read a row before the change
    writes it back."""
    spellings, addresses = await _alias_names(org, user_id)
    async with alias_rows.claim_lease(org):
        await _keep_alias_addresses(org, spellings, addresses)
        return await pg_steps.delete_pg_person_aliases_by_user(org, spellings, addresses)


async def _step_delete_person_aliases_by_user(org: str, user_id: str) -> int:
    """The user's email aliases in ClickHouse, and the user's name off the aliases they
    entered for others, under ClickHouse-only under the org's alias lease, their addresses
    kept in the address history first, moving the org's grants watermark once the mutation
    returns or raises, as `alias_rows.write` does: the cached grant maps hold a person's
    verified aliases. Under Postgres the head's step ran first and kept the addresses, and
    this one changes the rows the head's copy left in ClickHouse, which no writer touches."""
    spellings, addresses = await _alias_names(org, user_id)
    if pg.enabled():
        return await principal_steps.delete_person_aliases_by_user(org, spellings, addresses)
    async with alias_rows.claim_lease(org), grant_cache.announced(org):
        await _keep_alias_addresses(org, spellings, addresses)
        return await principal_steps.delete_person_aliases_by_user(org, spellings, addresses)


async def _step_forget_pg_collection_owner_by_user(org: str, user_id: str) -> int:
    created = await pg_steps.pg_collections_created_by(org, user_id)
    return await _forget_owner(org, user_id, created, pg_steps.forget_pg_collection_owner_by_user)


async def _forget_owner(
    org: str, user_id: str, created: list[str], forget: Callable[[str, str], Awaitable[int]]
) -> int:
    """`forget` under each `created` collection's directory claim, then the tree's, so
    neither a `namespace.delete` nor a move that lands meanwhile writes back what it read."""
    from server.auth.authz import identity_write

    async with AsyncExitStack() as held:
        for namespace in created:
            await held.enter_async_context(account_change(org, namespace))
        await held.enter_async_context(collections_change(org))
        # The tree cache holds parents; the person memo also reads these owners.
        with identity_write(org):
            return await forget(org, user_id)


_Sleep = Callable[[float], Awaitable[None]]
# The user and namespace sagas' step that erases the scope's originals and deletes its
# documents: the one a replay after a ClickHouse restore keeps to the restored rows.
DOCUMENTS_TOMBSTONE_STEP = "documents.tombstone"
# The user saga's step that rewrites the user's name on other writers' documents. The
# ledger's `steps_completed` stores the name: renaming it makes a resumed saga's
# checkpoint name a step no build runs.
DOCUMENT_PEOPLE_STEP = "document_people.scrub"
# The most rewrites of the names on other writers' documents one run of that step makes:
# each one after the first answers a write that stored a name back.
_PEOPLE_PASSES = 3  # not a setting: a run that still finds a name fails, and the saga retries
# Past the source claim's TTL, what the store's clock and this process's may differ by.
_CLAIM_MARGIN_S = 5.0  # not a setting: bounds a clock difference, not a workload
_CLAIM_POLL_S = 1.0  # not a setting: paces the reads inside the claim's TTL


async def _wait_out_writes(org: str, addresses: Collection[tuple[str, str]], sleep: _Sleep) -> None:
    """Return once no document write that held the claim of one of `addresses`
    (namespace, source_uri) when the call began still runs: such a write may have read
    a row before the rewrite the caller just ended and store it after. The claims are
    read a page of names at a time, and a page is done at the first read that finds none
    of its claims live. Every page is done once the claim's TTL and a margin have passed:
    a claim is never renewed, so one live then was taken after the rewrite, and its write
    reads the row under it."""
    from server.core import pg

    names = sorted(source_claims.claim_name(org, ns, uri) for ns, uri in addresses)
    if pg.enabled():  # a name Postgres cannot store is a claim no write holds there
        names = [name for name in names if not pg.unstorable(name)]
    pages = list(chunks(names))
    deadline = time.monotonic() + source_claims.SOURCE_CLAIM_S + _CLAIM_MARGIN_S
    while True:
        pages = [page for page in pages if await leases.any_live(page) is not None]
        if not pages or time.monotonic() > deadline:
            return
        await sleep(_CLAIM_POLL_S)


async def _scrub_document_people(org: str, spellings: Sequence[str], sleep: _Sleep) -> int:
    """ERASED in place of the user where another writer's document names them as its
    publisher from a draft, its protector or the reviewer of its hidden passages: in the
    Postgres authority's heads and owed rows first, then on ClickHouse's versions, both
    under the legal-hold filter (a held document keeps the names). The rewrite takes no
    claim and moves no version, so a write that read a name before it may store it after:
    the step waits out the writes of the addresses it rewrote (`_wait_out_writes`), looks
    again, and rewrites again, until a read finds no name. StepClaimBusy, with no holder,
    when the read after `_PEOPLE_PASSES` rewrites still finds one: the saga runs the step
    again, and the server log names how many addresses and which namespaces. A run that
    finds no name waits out no write, a resumed one too; its Postgres rewrite still waits
    out the publishers an earlier run left (`scrub_pg_document_people`). Recovery's
    stale threshold counts from the saga's last checkpoint, not from the end of a rewrite,
    and `loom erasure-re-verify --resume` and a legal hold's release leg run the step
    under no threshold: a write the run before met less than a claim's TTL and the margin
    before the resume can store the name after this run ends, and a later
    `loom erasure-re-verify --completed-since` with `--resume` rewrites it. The versions
    rewritten."""
    rewritten, step = 0, current_saga()[1]
    run = uuid.uuid4().hex[:8]  # names this run's rewrites apart from every other run's
    for rewrites in range(_PEOPLE_PASSES + 1):
        heads = await pg_steps.scrub_pg_document_people(org, spellings)
        named = {*heads.addresses, *await living_steps.documents_naming(org, spellings)}
        if not named:
            return rewritten
        if rewrites == _PEOPLE_PASSES:
            # A name found on the last pass fails the step, the heads just rewritten
            # too: no wait follows that rewrite, so a write may still store the name.
            break
        if not rewrites:
            # No run finds the rewrite of a run before it by its own tag. One left
            # pending is waited on here, by the saga's tags: while it keeps failing
            # this run fails with its reason, and a slow one is not sent again.
            await wait_for_saga_mutations(living_steps.DOCUMENTS)
        # The rewrite's count gates its mutation: read where the address read was, it
        # finds the versions that read found. Every rewrite is the same statement, in
        # this run and in a run the saga repeats: under a step name of its own its
        # mutation has its own tag, so the wait reads its state, never that of a
        # finished one.
        with sequential_reads(), step_scope(f"{step}#{run}.{rewrites}"):
            rewritten += await living_steps.scrub_document_people(org, spellings)
        await _wait_out_writes(org, named, sleep)
    log.warning(
        "erasure %s: %d document addresses still name the user after %d rewrites, in %s",
        current_saga()[0],
        len(named),
        _PEOPLE_PASSES,
        ", ".join(sorted({quoted_scope(org, ns) for ns, _ in named})),
    )
    raise StepClaimBusy(
        f"documents still name the user after {_PEOPLE_PASSES} rewrites: writes in flight"
        " stored the name again; recovery retries",
        holder=None,
        saga=current_saga()[0],
    )


async def _step_delete_documents_by_user(org: str, user_id: str, *, rows_only: bool = False) -> int:
    """The user's originals first, as `_step_delete_documents_by_ns`, then the documents
    they wrote. Their name on the documents of other writers is
    `_step_scrub_document_people_by_user`'s. `rows_only`, which a replay after a
    ClickHouse restore sets (`replay.replay`): the originals step runs on the restored
    ClickHouse rows alone (`steps_memory.erase_blobs_by_user`)."""
    await memory_steps.erase_blobs_by_user(org, user_id, rows_only=rows_only)
    await memory_steps.delete_ingestions_by_user(org, user_id)
    return await memory_steps.delete_documents_by_user(org, user_id)


async def _step_scrub_document_people_by_user(
    org: str, user_id: str, *, sleep: _Sleep = asyncio.sleep, before: datetime | None = None
) -> int:
    """The user's name on the documents of other writers (`_scrub_document_people`).
    With `before`, a replay's bound (`replay.replay`): the second after the one its
    erasure completed in. One rewrite of the names set before it, in the Postgres
    authority's heads and owed rows and then on ClickHouse's versions, as
    `loom erasure-re-verify --completed-since` bounds it. A name set from the bound on
    is a write that erasure did not cover and stays, and the reconcile runs beside no
    document write, so there is none to wait out."""
    spellings = await folded_spellings(org, user_id)
    if before is None:
        return await _scrub_document_people(org, spellings, sleep)
    await pg_steps.scrub_pg_document_people(org, spellings, before=before)
    with sequential_reads():  # the rewrite's count gates its mutation
        return await living_steps.scrub_document_people(org, spellings, before=before)


async def held_by_address(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    erasure_id: str,
    spellings: Sequence[str] | None = None,
    names_before: datetime | None = None,
    held: HeldScope | None = None,
    ch: _CHClient | None = None,
) -> DocFilter | None:
    """The filter that leaves a scope's held documents out of a Postgres statement, by
    address (`HeldScope.by_address`), for a run of the completed erasure `erasure_id`:
    a user's (`scope_type` "user_id") or a namespace scope's ("namespace"). A caller
    reads it once and hands it to every statement it runs for one step, so each leaves
    out the same documents. None with no held namespace, and without the Postgres
    authority, where no such statement runs and no hold is read. It keeps the held
    addresses of the scope (`held_scope`) that a `waiting` row of the erasure names
    (`hold_waits.waiting_addresses`, one read): the documents a run of the erasure
    skipped beside a hold and recorded. With `names_before`, a name rewrite's bound, it
    also keeps the held addresses where a version ClickHouse stores still names the
    user with a name set before it (`held_documents_naming_before`, one read of the
    same addresses), whether a row names them or not, and whether ClickHouse lists the
    document as held or only a head committed in Postgres and not yet published holds
    it: ClickHouse's side of the rewrite leaves out every held document of the scope,
    so the rewrite touches such a document in neither store. The head at any other held
    address is left to the statement, as a document outside the holds. The filter also
    carries, of the originals the held documents of the scope's held namespaces name,
    those the user's own upload records name, read with the held scope, whose upload
    records a user's catalog step keeps.
    A caller whose step also runs a ClickHouse statement through `beside_holds` reads
    the held scope once (`held_steps.held_scope`) and hands it to both as `held`, so
    both stores run beside one read of the holds: the filter is built from that scope,
    and no held namespace and no scope is read here. A scope comes with the spellings
    it was read under, empty for a namespace's: TypeError with none.
    HoldsUnreadable when the holds, the wait rows or the named versions cannot be read.
    `spellings`: the user's, when the caller read them. `ch`: the client the reads go
    through."""
    if held is not None and spellings is None:
        # Read here, the named versions would be read under other spellings than the scope.
        raise TypeError("a held scope comes with the spellings it was read under")
    if not pg.enabled():
        return None
    if held is None:
        holders = await held_steps.scope_holders(org, scope_type, scope, ch=ch)
        if not holders[0]:
            return None
    elif held.empty():
        return None
    user_id = str(scope) if scope_type == "user_id" else ""
    if user_id and spellings is None:
        spellings = await folded_spellings(org, user_id)
    if held is None:
        held = await held_steps.held_scope(
            org,
            scope_type,
            scope,
            user_id=user_id,
            spellings=spellings or (),
            holders=holders,
            ch=ch,
        )
    addresses = [(ns, uri) for ns, uri, _ in held.docs]
    try:
        kept = await wait_store.waiting_addresses(org, erasure_id, addresses, ch=ch)
        if names_before is not None:
            kept |= await living_steps.held_documents_naming_before(
                org, spellings or (), addresses, before=names_before, ch=ch
            )
    except Exception as e:  # an unread wait row or version may be one the filter keeps
        raise HoldsUnreadable(type(e).__name__) from e
    return held.by_address(kept)


async def scrub_pg_document_people_beside_holds(
    org: str, spellings: Sequence[str], held: DocFilter | None, *, before: datetime
) -> int:
    """The Postgres side of a user's name rewrite alone, beside legal holds, for the
    replay of a completed erasure after a Postgres restore (`replay.replay`) and for
    `loom erasure-re-verify --completed-since`: ERASED in place of the user (`spellings`)
    in the heads and owed rows of other writers' documents that name them with a name set
    before `before`, but those `held` leaves out (`held_by_address`, read by the caller).
    One rewrite, with no wait on claims: the reconcile runs with the deployment stopped,
    and the re-verify waits out no document write. A write beside the re-verify reads
    ClickHouse's copy at the head's version; where that copy still names the user, a
    later run rewrites what the write stored.
    The held documents are left out by address and not through `beside_holds`: past one
    filter that runs a page of the addresses whose ClickHouse rows still name the user,
    and after a completed erasure only held documents do, so no page would reach the
    other heads of a held namespace. The values rewritten, one per person column of a
    head or owed row."""
    with doc_filter_scope(held):
        heads = await pg_steps.scrub_pg_document_people(org, spellings, before=before)
    return heads.rewritten


async def count_pg_document_people_beside_holds(
    org: str, spellings: Sequence[str], held: DocFilter | None, *, before: datetime
) -> int:
    """The heads and owed rows `scrub_pg_document_people_beside_holds` would rewrite:
    those of the Postgres authority that name the user with a name set before `before`,
    but those `held` leaves out."""
    with doc_filter_scope(held):
        return await pg_steps.count_pg_document_people(org, spellings, before=before)


async def _step_delete_pg_document_catalog_by_user(org: str, user_id: str) -> int:
    """In a run of the erasure or of a release runner beside a legal hold, first the
    originals this step's own read finds the user's to erase, whole, as
    `documents.tombstone` erases them: the stored versions of a held document can differ
    from those that step read, and a resume runs this step alone, so the read that
    deletes an original's catalog row and upload record also deletes its bytes. Then the
    catalog rows of the user's originals again, which a Postgres restore can bring back,
    and the upload records Postgres holds of them. A replay after a Postgres restore
    deletes those Postgres rows alone: it runs this step by itself, with no hold filter
    or beside a hold under the filter by address, and ClickHouse holds what the user
    wrote after the erasure."""
    erased = 0
    f = current_doc_filter()
    if f is not None and not f.by_address:
        erased = await memory_steps.erase_blobs_by_user(org, user_id)
    own = await memory_steps.own_uploaded_originals(org, user_id)
    return erased + await pg_steps.delete_pg_document_catalog_by_user(org, user_id, own)


async def _step_scrub_decision_sources_by_user(org: str, user_id: str) -> int:
    return await lineage_steps.scrub_user_edges(org, user_id)


async def _step_delete_decision_proposals_by_user(org: str, user_id: str) -> int:
    return await lineage_steps.delete_proposals_by_user(org, user_id)


async def _step_delete_decision_proposals_by_ns(org: str, namespace: _NS) -> int:
    return await lineage_steps.delete_proposals_by_namespace(org, namespace)


async def _step_delete_decision_sources_by_ns(org: str, namespace: _NS) -> int:
    """Delete the edges of the namespace's decisions, then stamp the other namespaces'
    edges quoting its documents."""
    deleted = await lineage_steps.delete_edges_by_namespace(org, namespace)
    return deleted + await lineage_steps.scrub_cross_edges(org, namespace)


async def _step_erase_blobs_by_ns(org: str, namespace: _NS, *, rows_only: bool = False) -> int:
    """Delete the uploaded originals of the namespace(s), stamp
    `blob_erased_at` on their documents, then delete the record of who
    uploaded them. Returns the originals deleted. With `rows_only` the originals'
    ClickHouse rows go and no object of the bucket
    (`steps_memory.delete_document_blobs_by_namespace`)."""
    n = await memory_steps.delete_document_blobs_by_namespace(org, namespace, rows_only=rows_only)
    await memory_steps.stamp_blobs_erased(org, namespace)
    await memory_steps.delete_blob_uploads_by_namespace(org, namespace)
    return n


async def _step_delete_pg_document_catalog_by_ns(org: str, namespace: _NS) -> int:
    """The Postgres rows of the namespaces' originals, after `documents.tombstone`
    erased their bytes. Beside a legal hold, first the catalog rows of each held
    namespace's originals whose bytes are gone and that no held head names, with their
    upload records: those the erasure erased, read from the stores, since the documents
    that named them are deleted. Then the rows outside the held namespaces and, inside
    them, the upload records whose original has no catalog row, but one young enough to
    belong to an upload that is still storing its bytes. An original whose bytes stay
    keeps its catalog row and its upload records, and so does one a held head names,
    whether a store holds its bytes or not. A replay after a Postgres restore runs the
    same step on the restored rows, under the filter by address."""
    gone = await memory_steps.delete_catalog_rows_without_bytes(org, namespace)
    return gone + await pg_steps.delete_pg_document_catalog_by_namespace(org, namespace)


# The state tables of the class indexes, whose `build` row's cursor and recall sample are
# keys of base rows: they encode key columns such as a user id or an entity's text.
_CLASS_STATE_TABLES = frozenset(spec.state_table for spec in CLASS_INDEXES.values())


async def wait_out_fill(
    spec: IndexSpec, org: str, namespaces: Sequence[str] | None, sleep: _Sleep
) -> None:
    """Wait until no fill statement of these namespaces' index builds can still commit,
    or of every namespace of the org for None: one that read a source row before the
    step that removed it ended would write its vector back after the drop. Nothing,
    unless a build filled inside the statement's time limit."""
    wait_s = await index_state.fill_wait_seconds(spec, org, namespaces)
    if wait_s > 0:
        await sleep(wait_s)


async def _drop_index_by_user(spec: IndexSpec, org: str, user_id: str, sleep: _Sleep) -> int:
    """The whole index of every namespace that holds a vector of the user, asked to be
    built again before the drop and after it. The first request stops the build's
    fill and marks the drop as to come; the second makes a build that overlapped the
    drop one no search may use. A saga that stopped between the two finds its
    namespaces by the first request when it resumes. Before it reads which namespaces
    hold the user's vectors it waits out every fill statement of the org: one that
    read the user's source rows before the earlier steps removed them has then
    committed, so the namespace it filled is among them, and a fill that started later
    copies no row of the user from the source table. A build's swap, which the build
    stamps as a fill, can still move staging rows filled before those steps into the
    index table after the wait: the staging table is read first and dropped first
    (`steps_index_vectors.namespaces_of_user`, `drop_index_by_namespace`), so the
    namespace is found in one table or the other, and a swap after the staging drop
    moves no row. That is the step's one wait for a fill, a fill time limit at most: a
    fill that commits after the drop holds no vector of the user, and the build the
    second request starts drops what it wrote. Between the first request and the drop
    the step waits `SEARCH_HOLD_SECONDS`: a search that read the state before that
    request may still read the index, and a dropped partition would answer it with none
    of the other users' rows. The user's own rows are retired by then, so no search
    returns one meanwhile."""
    await wait_out_fill(spec, org, None, sleep)
    namespaces = sorted(
        {
            *await index_vector_steps.namespaces_of_user(org, user_id, table=spec.index_table),
            *await index_state.pending_drops(spec, org),
        }
    )
    return await _drop_and_rebuild(spec, org, namespaces, sleep)


async def _drop_and_rebuild(
    spec: IndexSpec, org: str, namespaces: Sequence[str], sleep: _Sleep
) -> int:
    """Drop the index of `namespaces` and have it built again, keeping its state: a reset
    request marking the drop, `SEARCH_HOLD_SECONDS`, the partition drop, then the request
    that makes an overlapping build one no search uses (`_drop_index_by_user`). A class
    index's `build` row leaves with the partitions, before that request: its cursor and
    recall sample may be keys of the erased rows, and the build the request starts
    begins with no row."""
    if not namespaces:
        return 0
    await index_state.request_reset(
        spec, org, namespaces, RESET_ERASURE, actor=ERASURE_ACTOR, drop=DROP_PENDING
    )
    await sleep(SEARCH_HOLD_SECONDS)
    dropped = await index_vector_steps.drop_index_by_namespace(
        org, namespaces, table=spec.index_table
    )
    if spec.state_table in _CLASS_STATE_TABLES:
        await ledger_steps.delete_index_build_row(org, namespaces, table=spec.state_table)
    await index_state.request_reset(
        spec, org, namespaces, RESET_ERASURE, actor=ERASURE_ACTOR, drop=DROP_DONE
    )
    return dropped


async def _drop_index_by_ns(spec: IndexSpec, org: str, namespace: _NS, sleep: _Sleep) -> int:
    """The namespace's whole index and its staging rows, after the same wait, then its
    index state: no method row is left to say the erased namespace has an index. Where
    the state is Postgres's, the rows left in the ClickHouse table (a copy's source, or a
    restore's) are deleted here and the state by the step `pg_vector_state.delete`."""
    await wait_out_fill(spec, org, namespaces_of(namespace), sleep)
    dropped = await index_vector_steps.drop_index_by_namespace(
        org, namespace, table=spec.index_table
    )
    await ledger_steps.delete_index_state_by_namespace(org, namespace, table=spec.state_table)
    return dropped


async def _clustered_of(
    org: str, user_id: str, state: vector_copy_state.ClusterState
) -> tuple[list[str], list[str]]:
    """Of the org's namespaces, in its `state`, where the user wrote a document: those
    whose `ivf` build is under way, whose generation goes with the user's erasure, since
    a training it ran may have sampled the vectors of the user's chunk rows not copied
    yet, and the build trains again (a build where the user wrote nothing keeps its
    progress); and those that serve a generation, whose every cluster the erasure moves,
    since a centroid may hold the vector of a row of the user's the copy's retention TTL
    took."""
    states, rows = state
    building = {
        s.namespace for s in states if s.method == IVF and s.build in (CLUSTERING, VERIFYING)
    }
    serving = {
        str(r["namespace"])
        for r in rows
        if r["slot"] == methods.GENERATION_SLOT and methods.generation_of(str(r["value"] or ""))
    }
    with own_write_reads(), decision_reads():
        written = set(
            await memory_steps.with_documents_of(org, user_id, sorted(building | serving))
        )
    return sorted(building & written), sorted(serving & written)


async def _forget_centroids(org: str, namespaces: Sequence[str]) -> None:
    """Delete every generation of the document centroids of `namespaces`, the copies an
    earlier build's back-fill clustered that no read serves
    (`vector_copy_state.trained_namespaces`), whose centroids are means of a sample of chunk
    rows; then each copy's row that names a generation the back-fill trained forgets it
    (`vector_copy_state.forget_clusters`),
    and only then each `generation` row a check named one in meanwhile names none,
    keeping only the keys of its detail the next training reads
    (`methods.GENERATION_RETRAIN_KEYS`), so reads scan the copy as one cluster. A saga
    that stops before the forget finds the same namespaces again. The delete takes no
    legal hold's filter: a centroid belongs to no document, so a release runner, whose
    filter keeps every other statement to its documents' rows, deletes them too."""
    keep = set(namespaces)
    with doc_filter_scope(None):
        await memory_steps.delete_document_centroids(org, sorted(keep))
    await vector_copy_state.forget_clusters(org, keep, actor=ERASURE_ACTOR)
    rows = await index_state.read_slots(DOCUMENT_INDEX, [methods.GENERATION_SLOT], org=org)
    for row in rows:
        if row["value"] and row["namespace"] in keep:
            detail = row["detail"]
            await index_state.write_slot(
                DOCUMENT_INDEX,
                org,
                str(row["namespace"]),
                methods.GENERATION_SLOT,
                "",
                detail=json.dumps(
                    {k: detail[k] for k in methods.GENERATION_RETRAIN_KEYS if k in detail}
                ),
                actor=ERASURE_ACTOR,
            )


async def wait_out_copy_fill(org: str, namespaces: Sequence[str] | None, sleep: _Sleep) -> None:
    """Wait until no batch or training of the copy back-fill of a build of the previous
    release, which may still serve beside this one, in these namespaces, or in any of the
    org for None, can still write: a batch that read a chunk row before `chunks.supersede`
    ended would write its copy row back after the delete, and a training that sampled it
    would write centroids the erasure did not see. The back-fill records each one's start
    on the namespace's `copy/documents` row first."""
    wait_s = await memory_steps.fill_wait_seconds(memory_steps.COPY_FILL, org, namespaces)
    if wait_s > 0:
        await sleep(wait_s)


async def _step_delete_chunk_ivf_by_user(
    org: str, user_id: str, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The vector copy rows of the user's chunks. It first waits out every fill of the org,
    the index builds' and an earlier build's copy back-fill's: one that read the user's
    chunk rows before `chunks.supersede` ended has then committed, so the namespaces read
    next hold its rows, and a training that sampled them has written its centroids. The
    centroids that back-fill trained and no read serves, for the namespaces the step
    touches, are deleted and their clusters forgotten (`_forget_centroids`). Then each
    namespace that holds a row of the user, and each where the user wrote a document whose
    `ivf` build is under way or that serves a generation (`_clustered_of`), is re-centred
    under its clusters lease before the rows go
    (`vector_ivf_maintenance.recentre_and_delete`). A saga that stops inside the step finds
    the same namespaces again by the rows and documents left, and goes on from the clusters
    its earlier runs moved."""
    await wait_out_fill(DOCUMENT_INDEX, org, None, sleep)
    await wait_out_copy_fill(org, None, sleep)
    scope = memory_steps.chunk_ivf_of_user(user_id)
    erased = memory_steps.erasable(scope)
    models = await vector_ivf_maintenance.erased_models(org, erased)
    state = await vector_copy_state.cluster_state(org)
    if trained := vector_copy_state.trained_namespaces(state, models):
        await _forget_centroids(org, trained)
        # a build may have moved on while the centroids were deleted
        state = await vector_copy_state.cluster_state(org)
    building, serving = await _clustered_of(org, user_id, state)
    return await vector_ivf_maintenance.recentre_and_delete(
        org,
        erased,
        lambda ns, model: memory_steps.delete_chunk_ivf(org, ns, model, scope),
        models=models,
        building=building,
        whole=serving,
        erasure=current_saga()[0],
    )


async def _step_delete_chunk_ivf_by_ns(
    org: str, namespace: _NS, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The namespace's vector copy rows, once no fill of the index builds or of the copy
    back-fill begun before `chunks.supersede` ended can write one back. With no
    legal-hold filter every row goes, with the namespace's centroids and its
    `generation` and `maintenance` rows (`vector_ivf_maintenance.clear_namespaces`);
    under one, the rows of the documents it erases go once every cluster of these
    namespaces is re-centred from the rows the holds keep
    (`vector_ivf_maintenance.recentre_and_delete`), since a centroid may hold the vector
    of a row of an erased document the copy's retention TTL took."""
    names = namespaces_of(namespace)
    await wait_out_copy_fill(org, names, sleep)
    await wait_out_fill(DOCUMENT_INDEX, org, names, sleep)
    if current_doc_filter() is None:
        return await vector_ivf_maintenance.clear_namespaces(
            org, names, lambda ns: memory_steps.delete_chunk_ivf_by_namespace(org, ns)
        )
    scope = memory_steps.chunk_ivf_of_namespaces(names)
    return await vector_ivf_maintenance.recentre_and_delete(
        org,
        memory_steps.erasable(scope),
        lambda ns, model: memory_steps.delete_chunk_ivf(org, ns, model, scope),
        whole=names,
        namespaces=names,
        erasure=current_saga()[0],
    )


async def _wait_out_terms_fill(org: str, namespaces: Sequence[str] | None, sleep: _Sleep) -> None:
    """Wait until no fill statement of the postings worker in these namespaces can
    still write a posting, or in any namespace of the org for None: one that read a
    chunk before `chunks.supersede` ended would write its postings after the delete.
    The worker records each fill statement's start before it sends it, and a statement
    that starts later reads no erased chunk. Nothing, unless a namespace filled inside
    the fence."""
    wait_s = await memory_steps.fill_wait_seconds(memory_steps.TERMS_FILL, org, namespaces)
    if wait_s > 0:
        await sleep(wait_s)


async def _step_erase_chunk_terms_by_user(
    org: str, user_id: str, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The postings of the user's chunks, once no fill statement of the org that began
    before the chunk step ended can still write one."""
    await _wait_out_terms_fill(org, None, sleep)
    return await memory_steps.delete_chunk_terms_by_user(org, user_id)


async def _step_erase_chunk_terms_by_ns(
    org: str, namespace: _NS, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The namespace's postings, after the same wait on its own fill statements."""
    await _wait_out_terms_fill(org, namespaces_of(namespace), sleep)
    return await memory_steps.delete_chunk_terms_by_namespace(org, namespace)


async def delete_chunk_terms_of_fill(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> bool:
    """Every posting of the namespace, for the postings worker's answer to a reset: the
    term rows, then every row once none is left, as the namespace's erasure deletes
    them. The rows are derived from chunks `loom.chunks` still holds, and the worker
    writes them again. False when a chunk written during the delete kept term rows: the
    chunk rows stay, and a sweep would read their chunks as filled."""
    _rows, every = await memory_steps.delete_namespace_chunk_terms(org, namespace, ch=ch)
    return every


async def _step_drop_chunk_vectors_by_user(
    org: str, user_id: str, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The document index of every namespace that holds a chunk of the user
    (`_drop_index_by_user`), after `chunks.supersede`."""
    return await _drop_index_by_user(DOCUMENT_INDEX, org, user_id, sleep)


async def _step_drop_chunk_vectors_by_ns(
    org: str, namespace: _NS, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The namespace's document index and its state (`_drop_index_by_ns`). A namespace
    with an active legal hold keeps its index state: its partitions are dropped and the
    build refills them from the chunks the hold kept (`rebuild_document_index`). No
    statement deletes a vector row: the table is partitioned by namespace and carries an
    HNSW index, so a row delete would rewrite every part."""
    names = namespaces_of(namespace)
    f = current_doc_filter()
    if f is not None and f.mode == "include":
        held = names
    else:
        held = await held_steps.held_namespaces(org, "namespace", names)
    if not held:
        return await _drop_index_by_ns(DOCUMENT_INDEX, org, namespace, sleep)
    others = [n for n in names if n not in held]
    dropped = await rebuild_document_index(org, held, sleep=sleep)
    if others:
        dropped += await _drop_index_by_ns(DOCUMENT_INDEX, org, others, sleep)
    return dropped


async def rebuild_document_index(
    org: str, namespaces: Sequence[str], *, sleep: _Sleep = asyncio.sleep
) -> int:
    """Drop the document index of `namespaces` and have it built again from their live
    chunks, keeping its state: the sequence `_drop_index_by_user` runs (a fill wait, then
    `_drop_and_rebuild`). For a namespace whose held documents stay while the erasure or
    a release deletes the others."""
    names = sorted(set(namespaces))
    if not names:
        return 0
    await wait_out_fill(DOCUMENT_INDEX, org, names, sleep)
    return await _drop_and_rebuild(DOCUMENT_INDEX, org, names, sleep)


# The steps that delete rows of a document table (`mutations.DOC_FILTER_KINDS`) or
# rewrite a user's name on them: every one runs beside legal holds, and the release
# runner runs exactly these for released documents (`chunk_vectors.drop` aside, which
# keeps a held namespace's index state).
DOCUMENT_STEPS: frozenset[str] = frozenset(
    {
        "pg_knowledge.delete",
        "chunks.supersede",
        "chunk_terms.erase",
        "chunk_ivf.recentre",
        "chunk_vectors.drop",
        DOCUMENTS_TOMBSTONE_STEP,
        DOCUMENT_PEOPLE_STEP,
        "pg_document_catalog.delete",
        "living_documents.delete",
        "document_drafts.delete",
        "discussion_turns.delete",
        "discussion_turns.delete_by_user",
        "item_links.delete",
        "document_facets.delete",
    }
)


async def beside_holds(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    run: Callable[[], Awaitable[int]],
    *,
    user_id: str = "",
    held: HeldScope | None = None,
    spellings: Sequence[str] | None = None,
    covered_before: datetime | None = None,
    in_force_from: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Run a document step so that it skips the documents a legal hold covers: with no
    held document as it always ran; with the held ones' keys fitting one filter, once
    under it; else once outside the held namespaces and once per page of their erasable
    documents. HoldsUnreadable when the holds cannot be read: the step fails, and the
    saga runs it again. `held` and `spellings`: the held scope and the spellings it was
    read under, when the caller already read them (`held_by_address` takes the same
    scope): no held namespace, scope or directory is read then, and the pages take
    those spellings. The two come together, the spellings empty for a namespace's
    scope: TypeError with one alone.
    `covered_before`: the bound of a replay after a ClickHouse restore. The step then
    also skips the documents of the heads Postgres holds that the erasure covered
    (`held_steps.covered_heads`), whatever holds are active: they are read after the
    active holds and before the stored versions, and a scope with no active hold and no
    such head runs as it always ran, with no read of the user's spellings. A read that
    fails is HoldsUnreadable too. The scope is read here under it: TypeError with `held`.
    `in_force_from` comes with it: the second before the erasure was requested, and a
    hold released before it kept no head of the erasure, so the read counts none.
    `ch`: the client the step itself writes through."""
    if held is None:
        if spellings is not None:
            raise TypeError("spellings come with the held scope they were read under")
        holders = await held_steps.scope_holders(org, scope_type, scope, ch=ch)
        covered = await held_steps.covered_heads(
            org, scope_type, scope, before=covered_before, in_force_from=in_force_from
        )
        if not holders[0] and not covered:
            return await run()
        spellings = await folded_spellings(org, user_id) if scope_type == "user_id" else []
        held = await held_steps.held_scope(
            org,
            scope_type,
            scope,
            user_id=user_id,
            spellings=spellings,
            holders=holders,
            covered=covered,
            ch=ch,
        )
    elif covered_before is not None:
        # The caller's scope was read under no bound: it lacks the heads the bound covers.
        raise TypeError("a held scope its caller read takes no bound of covered heads")
    elif spellings is None:
        # Read lazily, the pages of a large held set would run under other spellings
        # than the scope they are cut from.
        raise TypeError("a held scope comes with the spellings it was read under")
    if held.empty():
        return await run()
    if (f := held_steps.exclusion(held)) is not None:
        with doc_filter_scope(f):
            return await run()
    with doc_filter_scope(held.outside()):
        n = await run()
    async for page in held_steps.erasable_pages(
        org, scope_type, scope, held, user_id=user_id, spellings=spellings, ch=ch
    ):
        with doc_filter_scope(page):
            n += await run()
    return n


# The user and namespace sagas' step that records the held documents the document steps
# skipped. Every run of a saga runs it, whatever its checkpoint names, and so does a
# replay after a ClickHouse restore. The ledger's `steps_completed` stores the name.
HOLD_WAITS_STEP = "erasure_hold_waits.record"


async def record_held_waits(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    erasure_id: str,
    reference: str,
    before: datetime | None = None,
    in_force_from: datetime | None = None,
) -> int:
    """The `erasure_hold_waits.record` step: one wait row per held document of the scope
    (`held_scope`: one that still holds a row in it, and for a user's scope also one
    that names an original of the user's upload records, whoever wrote it), with the
    holds covering it, so the release leg finishes
    the erasure for it once they are released. A `waiting` row is written again above its
    version, and a `done` row stays done. `before`: a replay's bound, the second after
    the one its erasure completed in; a held head a delivery still owes is recorded only
    when the erasure covered it, by its last commit or by its writer and the times of
    its text, its names and its first commit, or, for a user's scope, when another
    writer wrote it, it does not name the user and a row of the user's is stored at its
    address, in ClickHouse or as a delivery not yet settled in Postgres (`held_scope`).
    Under the bound the record also reads the heads Postgres holds that the erasure
    covered, whatever holds are active and whatever deliveries they owe
    (`held_steps.covered_heads`, after the active holds, with `in_force_from`, the
    second before the erasure was requested), and writes a row for each with
    the active holds that cover it, an empty list when none does: the release leg runs
    such a row on its next pass. With no active hold and no such head it writes none and
    reads no spelling.
    Each row carries `reference`, the reference of the erasure's ledger row, empty for none.
    The rows written."""
    from server.erasure.app import hold_waits
    from server.knowledge.app import legal_holds

    user = scope_type == "user_id"
    kind = "user_id" if user else "namespace"
    holders = await held_steps.scope_holders(org, kind, scope)
    covered = await held_steps.covered_heads(
        org, kind, scope, before=before, in_force_from=in_force_from
    )
    if not holders[0] and not covered:
        return 0
    user_id = str(scope) if user else ""
    spellings = await folded_spellings(org, user_id) if user else []
    held = await held_steps.held_scope(
        org,
        kind,
        scope,
        user_id=user_id,
        spellings=spellings,
        holders=holders,
        covered=covered,
        before=before,
    )
    written = 0
    for ns in held.namespaces:
        names = {uri: name for ns_, uri, name in held.docs if ns_ == ns}
        if not names:
            continue
        hs = await legal_holds.held_set(org, ns)
        by_tags = await legal_holds.held_documents(org, ns, sorted(names), held=hs)
        holds = {
            uri: by_tags.get(uri) or hs.covers(name or None, uri) for uri, name in names.items()
        }
        written += await hold_waits.record_waits(
            org,
            ns,
            erasure_id,
            scope_type,
            holds,
            reference=reference,
            user_id=user_id if user else "-",
            source_names=names,
        )
    return written


async def _step_drop_memory_vectors_by_user(
    org: str, user_id: str, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The memory index of every namespace that holds a vector or a memory row of the
    user (`_drop_index_by_user`): a summary or a shared copy built from the user's
    memories is a search document of another identity in their namespace."""
    return await _drop_index_by_user(MEMORY_INDEX, org, user_id, sleep)


async def _step_drop_memory_vectors_by_ns(
    org: str, namespace: _NS, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The namespace's memory index and its state (`_drop_index_by_ns`)."""
    return await _drop_index_by_ns(MEMORY_INDEX, org, namespace, sleep)


async def _step_drop_memory_chunk_vectors_by_user(
    org: str, user_id: str, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The memory chunk index of every namespace that holds a chunk vector or a memory
    row of the user (`_drop_index_by_user`): the chunks of no user under the user's
    memories and of a summary of them leave with the user's own."""
    return await _drop_index_by_user(MEMORY_CHUNK_INDEX, org, user_id, sleep)


async def _step_drop_memory_chunk_vectors_by_ns(
    org: str, namespace: _NS, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The namespace's memory chunk index and its staging rows, after the wait of
    `_drop_index_by_ns`, which reads the chunk index's own `build` row. Its state is the
    memory index's table, which `memory_vectors.drop` deletes after this step."""
    await wait_out_fill(MEMORY_CHUNK_INDEX, org, namespaces_of(namespace), sleep)
    return await index_vector_steps.drop_index_by_namespace(
        org, namespace, table=MEMORY_CHUNK_INDEX.index_table
    )


async def _step_drop_entity_class_vectors_by_user(
    org: str, user_id: str, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The entity index of every namespace that holds a vector or a memory row of the
    user (`_drop_index_by_user`): an entity row of another user can name a memory key of
    the user. After `entity_vectors.delete` and `summaries.tombstone`, which remove the
    rows it copies, and before `memory.retire`, which deletes the memory rows that name
    those namespaces. The code, tracker and other classes copy no row of a person."""
    return await _drop_index_by_user(CLASS_INDEXES["entities"], org, user_id, sleep)


async def _step_mark_conversation_class_vectors_by_user(org: str, user_id: str) -> int:
    """Ask for the conversation index of each namespace that may hold a copy of a turn
    of the user to be built again, its drop to come: one whose graph holds a row of the
    user, or a turn of the user (`steps_index_vectors.CONVERSATIONS_USER_NAMESPACES`), or
    where the user saved a message (`steps_pg.erased_messages`) and the state holds a
    `method` or `build` row: no graph is built or kept without them. A save writes no
    index row, so the copy of a turn written unowned and saved by the user names no
    user, and only the turn's own row names its namespace. Before
    `conversations.tombstone`, which deletes those rows; `class_vectors.drop_conversations`
    finds the namespaces by this request (`index_state.pending_drops`). Deletes nothing."""
    spec = CLASS_INDEXES["conversations"]
    found = await index_vector_steps.namespaces_of_user(org, user_id, table=spec.index_table)
    saved = {namespace for namespace, *_ in (await pg_steps.erased_messages(org)).saved}
    if saved:
        # Read now, as a decision read: a short answer would keep a graph that holds a
        # copy of a saved turn. A state that cannot be read keeps every saved namespace.
        with decision_reads():
            rows = await index_state.state_rows(spec, org, fresh=True)
        if rows is not None:
            saved &= {str(r["namespace"]) for r in rows if r.get("slot") in (METHOD, BUILD)}
    namespaces = sorted({*found, *saved})
    if namespaces:
        await index_state.request_reset(
            spec, org, namespaces, RESET_ERASURE, actor=ERASURE_ACTOR, drop=DROP_PENDING
        )
    return 0


async def _step_drop_conversation_class_vectors_by_user(
    org: str, user_id: str, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The conversation index of every namespace `class_vectors.mark_conversations` asked
    to drop or that holds a vector of the user (`_drop_index_by_user`), after
    `conversations.tombstone` and `summaries.tombstone`, which remove the turns and
    digests it copies."""
    return await _drop_index_by_user(CLASS_INDEXES["conversations"], org, user_id, sleep)


async def _step_drop_conversation_class_vectors_by_session(
    org: str, namespace: str, session_id: str, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The namespace's conversation index, built again from its live turns, when its
    graph or staging table holds a turn of the session, or an earlier run of the step
    left its drop to come: after `conversations.tombstone`, which deletes the turns it
    copies. No row leaves a graph one by one, so every partition of the namespace goes
    (`_drop_and_rebuild`), and its reads scan until the build is ready again."""
    spec = CLASS_INDEXES["conversations"]
    await wait_out_fill(spec, org, [namespace], sleep)
    held = await index_vector_steps.holds_session_turns(org, namespace, session_id)
    if not held and namespace not in await index_state.pending_drops(spec, org):
        return 0
    return await _drop_and_rebuild(spec, org, [namespace], sleep)


async def _step_drop_class_vectors_by_ns(
    org: str, namespace: _NS, *, sleep: _Sleep = asyncio.sleep
) -> int:
    """The namespace's index of each class with a shared graph table, and its state
    (`_drop_index_by_ns`)."""
    dropped = 0
    for spec in CLASS_INDEXES.values():
        dropped += await _drop_index_by_ns(spec, org, namespace, sleep)
    return dropped


async def drop_class_vectors_of_build(cls: VectorClass, org: str, namespace: str) -> int:
    """Every partition of the namespace in the class's graph table and its staging table,
    for the class's index build, as `drop_chunk_vectors_of_build` is for the document
    index: the rows are copies of vectors the class's base tables still hold."""
    return await index_vector_steps.drop_index_by_namespace(
        org, namespace, table=CLASS_INDEXES[cls].index_table
    )


async def delete_class_vector_build_row(cls: VectorClass, org: str, namespace: str) -> None:
    """The class index's `build` row of a namespace that holds no `method` row."""
    await ledger_steps.delete_index_build_row(org, namespace, table=CLASS_INDEXES[cls].state_table)


async def _step_prune_entity_names_by_user(org: str, user_id: str) -> int:
    """`entity_names.prune`, once the graph projections recorded in flight in the user's
    namespaces have ended. A projection a `memory.set` left running checks its row once,
    before `memory.tombstone` may run, and writes the alias map and blocking keys after:
    landing after the prune's recount, its rows would keep a name only the user's text
    held. One that begins after the tombstone finds no row and writes nothing. The waits
    end together at `STALE_PENDING_S`, when the record of every projection begun before the
    step is stale. A projection is not waited on once its record is stale, or when it has
    none: its begin failed or, under the ClickHouse authority, claimed no slot."""
    ch = _default_client()
    deadline = time.monotonic() + graph_write_marks.STALE_PENDING_S
    for ns in sorted(await memory_steps.user_namespaces(org, user_id, ch=ch)):
        await graph_write_marks.wait_projections(org, ns, wait_s=deadline - time.monotonic())
    return await memory_steps.prune_entity_names_by_user(org, user_id, ch=ch)


async def drop_chunk_vectors_without_index(org: str, namespace: str) -> int:
    """The index rows of a namespace that has no index: what a write left that put its
    rows in after `_step_drop_chunk_vectors_by_ns`, or under a method that was turned off and whose
    index the build has dropped since. No search reads them and no build fills them,
    so there is no wait, and no reset unless the caller finds the method turned on
    once the drop is done. The caller leaves an index the build has still to drop to
    the build (`vector_index.drop_to_come`): a search may still read that one."""
    return await index_vector_steps.drop_partitions_by_namespace(org, namespace)


async def drop_chunk_vectors_of_build(org: str, namespace: str) -> int:
    """Every partition of the namespace in the index table and its staging table, for
    the index build: before it copies the namespace's chunks again, once the method is
    turned off, and for a namespace that holds index rows and no method row. The build
    waits out its own fill statements before it calls this; the rows are copies of
    chunks `loom.chunks` still holds."""
    return await index_vector_steps.drop_index_by_namespace(
        org, namespace, table=DOCUMENT_INDEX.index_table
    )


async def drop_vector_partitions_of_build(
    org: str, namespace: str, table: str, keep: Collection[str]
) -> int:
    """The namespace's partitions of `table`, an index table or its staging table, but
    those whose id `keep` names, for the index build: a staging table's rows it no
    longer needs, and the index table's partitions that the staging table's parts do
    not replace."""
    return await index_vector_steps.drop_partitions_by_namespace(
        org, namespace, table=table, keep=keep
    )


async def delete_chunk_vector_build_row(org: str, namespace: str) -> None:
    """The `off` build row of a namespace that holds no `method` row, which the index
    build's sweep deletes: what the build left of a row a build wrote after an erasure
    deleted the namespace's state, or of a graph of the class default it turned off."""
    from server.core import pg

    if pg.enabled():
        await pg_state.delete_build_row(org, namespace)
    else:
        await ledger_steps.delete_index_build_row(org, namespace)


async def drop_memory_vectors_of_build(org: str, namespace: str) -> int:
    """Every partition of the namespace in `loom.memory_vectors` and its staging table,
    for the memory index build, as `drop_chunk_vectors_of_build` is for the document
    index: the rows are copies of vectors `loom.memory_embeddings` still holds."""
    return await index_vector_steps.drop_index_by_namespace(
        org, namespace, table=MEMORY_INDEX.index_table
    )


async def delete_memory_vector_build_row(org: str, namespace: str) -> None:
    """The memory index's `build` row of a namespace that holds no `method` row."""
    await ledger_steps.delete_index_build_row(org, namespace, table=MEMORY_INDEX.state_table)


async def drop_memory_chunk_vectors_of_build(org: str, namespace: str) -> int:
    """Every partition of the namespace in `loom.memory_chunk_vectors` and its staging
    table, for the memory chunk index build: the rows are copies of vectors
    `loom.memory_chunks` still holds."""
    return await index_vector_steps.drop_index_by_namespace(
        org, namespace, table=MEMORY_CHUNK_INDEX.index_table
    )


async def delete_memory_chunk_vector_build_row(org: str, namespace: str) -> None:
    """The memory chunk index's `build` row of a namespace that holds no `method` row."""
    await ledger_steps.delete_index_build_row(
        org,
        namespace,
        table=MEMORY_CHUNK_INDEX.state_table,
        slot=MEMORY_CHUNK_INDEX.slot(BUILD),
    )


UserStep = tuple[str, Callable[[str, str], Awaitable[int]]]
NamespaceStep = tuple[str, Callable[[str, _NS], Awaitable[int]]]
# A session step takes (org, namespace, session id).
SessionStep = tuple[str, Callable[[str, str, str], Awaitable[int]]]


async def forget_copy_by_ns(org: str, namespace: _NS) -> int:
    """The namespace's rows out of a `loom authority migrate` pre-copy, if one exists."""
    from server.core import authority_copy

    if (copy := await authority_copy.marker()) is None:
        return 0
    return await authority_copy.forget(
        copy, org, [namespace] if isinstance(namespace, str) else namespace
    )


async def forget_copy_by_user(org: str, user_id: str) -> int:
    """The user's namespaces out of a `loom authority migrate` pre-copy, if one exists:
    those holding a row of the user, a document head of any writer that names the user,
    whose name `document_people.scrub` rewrites in ClickHouse before this runs, or a
    memory head of any writer that names the user as a principal
    `memory_principals.scrub` rewrites there (the writer by the user's own memories, the
    same after that rewrite); counts those rows."""
    from server.core import authority_copy

    if (copy := await authority_copy.marker()) is None:
        return 0
    spellings = await folded_spellings(org, user_id)
    names = [s for s in spellings if not pg.unstorable(s)]
    return await authority_copy.forget_user(
        copy,
        org,
        user_id,
        spellings=spellings,
        named=pg_steps.pg_people(),
        encoded=pg_steps.pg_encoded_people(),
        bound=pg_steps.pg_people_args(names, await memory_names.named_memories(org, spellings)),
        widen=pg_steps.pg_people_spellings,
    )


# The steps that run after the memory steps; each deletes its own tables.
_LATE_STEPS_NS: tuple[NamespaceStep, ...] = (
    ("conversations.tombstone", ledger_steps.delete_conversations_by_namespace),
    ("context_blobs.tombstone", ledger_steps.delete_context_blobs_by_namespace),
    ("session_briefs.delete", ledger_steps.delete_session_briefs_by_namespace),
    ("memory_exposures.delete", ledger_steps.delete_memory_exposures_by_namespace),
    ("read_receipts.delete", ledger_steps.delete_read_receipts_by_namespace),
    ("run_reads.delete", _step_delete_run_reads_by_ns),
    ("pg_run_reads.delete", _step_delete_pg_run_reads_by_ns),
    ("pg_run_read_items.delete", _step_delete_pg_run_read_items_by_ns),
    ("answer_feedback.delete", ledger_steps.delete_answer_feedback_by_namespace),
    ("decision_strata.delete", ledger_steps.delete_decision_strata_by_namespace),
    ("memory_usage_events.delete", _step_delete_usage_events_by_ns),
    ("search_trace_log.delete", ledger_steps.delete_search_trace_log_by_namespace),
    ("code_search_trace.delete", ledger_steps.delete_code_search_trace_by_namespace),
    ("live_handles.delete", ledger_steps.delete_live_handles_by_namespace),
    ("search_misses.delete", ledger_steps.delete_search_misses_by_namespace),
    ("knowledge_gaps.delete", ledger_steps.delete_knowledge_gaps_by_namespace),
    ("knowledge_reports.delete", ledger_steps.delete_knowledge_reports_by_namespace),
    ("speaker_suppressions.delete", speaker_suppressions.delete_entries_by_namespace),
    ("speaker_outside_rows.delete", outside_rows.delete_namespace),
    ("corrections.delete", ledger_steps.delete_corrections_by_namespace),
    # Under the Postgres authority, the reports' and the corrections' heads.
    ("pg_reports.delete", pg_steps.delete_pg_reports_by_namespace),
    ("pg_corrections.delete", pg_steps.delete_pg_corrections_by_namespace),
    ("events.delete", ledger_steps.delete_events_by_namespace),
    ("memory_drops.delete", ledger_steps.delete_memory_drops_by_namespace),
    ("delete_version_checks.delete", ledger_steps.delete_delete_version_checks_by_namespace),
    ("memory_webhook_outbox.delete", ledger_steps.delete_memory_webhook_outbox_by_namespace),
    ("learnings_queue.delete", ledger_steps.delete_learnings_queue_by_namespace),
    ("pg_learnings.delete", pg_steps.delete_pg_learnings_by_namespace),
    ("namespace_guides.delete", ledger_steps.delete_namespace_guides_by_namespace),
    ("stewardship.delete", ledger_steps.delete_stewardship_by_namespace),
    ("decision_reviews.delete", ledger_steps.delete_decision_reviews_by_namespace),
    ("schema_checks.delete", ledger_steps.delete_schema_checks_by_namespace),
    ("skills.delete", ledger_steps.delete_skills_by_namespace),
    ("knowledge_suites.delete", ledger_steps.delete_knowledge_suites_by_namespace),
    ("tasks.delete", ledger_steps.delete_tasks_by_namespace),
    ("agent_runs.delete", ledger_steps.delete_agent_runs_by_namespace),
    # Under the Postgres authority, the run ids claimed by begins that never released them.
    ("pg_run_claims.delete", pg_steps.delete_pg_run_claims_by_namespace),
    ("run_ledger.delete", ledger_steps.delete_run_ledger_by_namespace),
    ("curation.tombstone", ledger_steps.delete_curation_by_namespace),
    ("consolidation_runs.delete", ledger_steps.delete_consolidation_runs_by_namespace),
    ("projection_failures.delete", ledger_steps.delete_projection_failures_by_namespace),
    ("idempotency.delete", ledger_steps.delete_idempotency_by_namespace),
    ("instance_transfers.drop", ledger_steps.drop_instance_transfers),
    ("code_index.purge", _step_purge_code_index_by_ns),
    ("ontology_code_refs.purge", _step_purge_ontology_code_refs_by_ns),
)
_LATE_STEPS_USER: tuple[UserStep, ...] = (
    ("tasks.delete", ledger_steps.delete_task_events_by_user),
    ("conversations.tombstone", ledger_steps.delete_conversations_by_user),
    ("context_blobs.tombstone", ledger_steps.delete_context_blobs_by_user),
    ("session_briefs.delete", ledger_steps.delete_session_briefs_by_user),
    ("memory_exposures.delete", ledger_steps.delete_memory_exposures_by_user),
    ("read_receipts.delete", _step_delete_read_receipts_by_user),
    ("run_reads.delete", _step_delete_run_reads_by_user),
    ("pg_run_reads.delete", _step_delete_pg_run_reads_by_user),
    ("pg_run_read_items.delete", _step_delete_pg_run_read_items_by_user),
    ("answer_feedback.delete", _step_delete_answer_feedback_by_user),
    ("decision_strata.delete", _step_delete_decision_strata_by_user),
    ("code_search_trace.delete", _step_delete_code_search_trace_by_user),
    ("live_handles.delete", _step_delete_live_handles_by_user),
    ("search_misses.delete", _step_delete_search_misses_by_user),
    ("knowledge_reports.delete", _step_delete_knowledge_reports_by_user),
    ("speaker_outside_rows.delete", outside_rows.delete_user),
    ("corrections.delete", _step_delete_corrections_by_user),
    ("pg_reports.delete", _step_delete_pg_reports_by_user),
    ("pg_corrections.delete", _step_delete_pg_corrections_by_user),
    ("events.delete", ledger_steps.delete_events_by_user),
    ("delete_version_checks.delete", ledger_steps.delete_delete_version_checks_by_user),
    ("memory_webhook_outbox.delete", ledger_steps.delete_memory_webhook_outbox_by_user),
    ("agent_runs.delete", ledger_steps.delete_agent_runs_by_user),
    # Under the Postgres authority, the run ids the user's begins claimed and never released.
    ("pg_run_claims.delete", pg_steps.delete_pg_run_claims_by_user),
    ("run_ledger.delete", _step_delete_run_ledger_by_user),
    ("learnings_queue.delete", ledger_steps.delete_learnings_queue_by_user),
    ("pg_learnings.delete", pg_steps.delete_pg_learnings_by_user),
    ("consolidation_runs.delete", ledger_steps.delete_consolidation_runs_by_user),
    ("projection_failures.delete", ledger_steps.delete_projection_failures_by_user),
    # Org-wide, not by the stamped subject: a replay a service account stored
    # while acting for the user carries the user's text under the account's
    # subject. A cache, so deleting more costs only misses.
    ("idempotency.delete", ledger_steps.delete_idempotency_by_user),
    # Org-wide: a stored bundle holds the user's rows among the org's others.
    ("instance_transfers.drop", ledger_steps.drop_instance_transfers),
)


# The Postgres authority's own steps, each marking itself in `erasure_ledger.pg_steps`.
PG_ONLY_STEPS = frozenset(
    {
        "pg_memory.delete",
        "pg_knowledge.delete",
        "pg_threads.delete",
        "pg_conversation_states.delete",
        "pg_context_offloads.delete",
        "pg_cell_jobs.delete",
        "pg_suites.delete",
        "pg_learnings.delete",
        "pg_run_claims.delete",
        "pg_schema_checks.erase",
        "pg_tasks.delete",
        "pg_vector_state.delete",
        "pg_task_outbox.delete",
        "pg_working_memory.delete",
        "pg_document_catalog.delete",
        "pg_curation.delete",
        "pg_knowledge_sources.retire",
        "pg_source_push.delete",
        "pg_knowledge_mirrors.forget",
        "pg_records.delete",
        "pg_grants.revoke",
        "pg_invites.forget_maker",
        "pg_groups.remove_member",
        "pg_personal.retire",
        "pg_collections.forget_owner",
        "pg_reports.delete",
        "pg_corrections.delete",
        "pg_person_aliases.delete",
        "pg_memory_principals.scrub",
        "pg_label_state.delete",
        "pg_run_reads.delete",
        "pg_run_read_items.delete",
    }
)

# The steps only a Postgres-authority saga runs: those, the capture of what the
# deliveries `pg_memory.delete` removed landed, and the revocation of the worker
# credentials its account rows name. The last marks nothing in Postgres and no restore
# replays it: a worker's secret mount is not a restored store.
PG_AUTHORITY_STEPS = PG_ONLY_STEPS | {"memory.refusals.delivered", "worker_credentials.revoke"}


# The steps only a ClickHouse-authority saga runs: the removal from a `loom authority
# migrate` pre-copy, which under the Postgres authority is the authority itself.
CH_AUTHORITY_STEPS = frozenset({"authority_copy.forget"})

# The namespace step that counts the transcriptions an erasure cuts, and the steps that
# delete the jobs it counts. Run after one of those, the count reads none: a saga resumed
# past one (started by a build without the count) records no count, not a false 0.
MEDIA_JOBS_CUT = "media_jobs.cut"
JOB_DELETE_STEPS = frozenset({"pg_knowledge.delete", DOCUMENTS_TOMBSTONE_STEP})


def authority_steps[StepT: tuple[str, Any]](steps: tuple[StepT, ...]) -> list[StepT]:
    """The steps a saga runs: each authority's own steps only under that authority."""
    from server.core import pg

    other = CH_AUTHORITY_STEPS if pg.enabled() else PG_AUTHORITY_STEPS
    return [s for s in steps if s[0] not in other]


# The loom-side steps of a user erasure over (org, user_id), in saga order.
# The step names are stored in the ledger's `steps_completed`: renaming one
# makes a resumed saga run it again.
USER_STEPS: tuple[UserStep, ...] = (
    ("memory.refusals", refusal_steps.capture_user),
    # First: the authority's copy, then the wait for its publishers, so every
    # ClickHouse copy the steps below look for has landed.
    ("pg_memory.delete", pg_steps.delete_pg_memory_by_user),
    # The one capture of what a delivery writes, once nothing a removed delivery sent can
    # still land.
    ("memory.refusals.delivered", refusal_steps.capture_delivered_by_user),
    ("pg_knowledge.delete", pg_steps.delete_pg_knowledge_by_user),
    # Before the jobs step, which fences the publications of the heads they delete.
    ("pg_threads.delete", pg_steps.delete_pg_threads_by_user),
    ("pg_conversation_states.delete", pg_steps.delete_pg_conversation_states_by_user),
    # Before `context_blobs.tombstone`, which deletes the rows a head names.
    ("pg_context_offloads.delete", pg_steps.delete_pg_context_offloads_by_user),
    # The user's record heads, before the jobs step, which waits out every send of a record
    # job, and before `records.tombstone`, which then finds every row a send landed.
    ("pg_records.delete", pg_steps.delete_pg_records_by_user),
    # The jobs carrying the user's content, before any ClickHouse step: it waits out the
    # leases of the runs it fences.
    ("pg_cell_jobs.delete", pg_steps.delete_pg_cell_jobs_by_user),
    # The reminder and question tasks that name the user, before `tasks.person_delete`
    # deletes ClickHouse's.
    ("pg_tasks.delete", _step_delete_pg_tasks_by_user),
    ("pg_working_memory.delete", pg_steps.delete_pg_working_memory_by_user),
    # The shared proven-query records the user wrote (agent, user and session `-`), found
    # by their actor: no step below matches them by user id, and `memory_principals.scrub`
    # rewrites the actor the step finds them by.
    ("memory.proven_query_by_actor", _step_purge_proven_queries_by_user),
    ("memory.tombstone", memory_steps.tombstone_memory_by_user),
    # The summaries built from the user's memories, under another identity: retired
    # with the user's rows, before the steps that remove what was derived from either.
    ("consolidated.tombstone", graph_steps.tombstone_consolidated_dependents_by_user),
    # An experiment written after the step is recomputed by its own write.
    ("kinds.recompute", _step_recompute_kinds_of_user),
    # The search rows of the user, of those summaries and of the shared copies of either,
    # once neither can be promoted again: the copies' are found through the copies.
    ("memory_embeddings.tombstone", graph_steps.delete_search_rows_by_user),
    ("code_links.delete", _step_delete_code_links_by_user),
    ("working_memory.tombstone", memory_steps.delete_working_memory_by_user),
    # The copies' search rows again, then the copies: a checkpoint that names
    # `memory_embeddings.tombstone` from a build where it took only the user's own rows
    # leaves the copies' rows to this step.
    ("shared.tombstone", memory_steps.delete_shared_by_user),
    # The history a read at a past record time serves a shared copy from.
    ("shared_versions.delete", memory_steps.delete_shared_versions_by_user),
    # The memory index's partitions of every namespace that holds a vector or a memory
    # row of the user, after the last step that removes the search documents they are
    # copies of, and before `memory.retire`, which deletes those memory rows.
    ("memory_vectors.drop", _step_drop_memory_vectors_by_user),
    ("agent_events.scrub", _step_scrub_events_by_user),
    ("memory_usage_events.scrub", _step_scrub_usage_labels_by_user),
    ("derived_facts.delete", memory_steps.delete_derived_facts_by_user),
    ("memory_reinforcement.delete", memory_steps.delete_memory_reinforcement_by_user),
    ("raw_evidence.delete", memory_steps.delete_raw_evidence_by_user),
    ("link_suggestions.delete", _step_delete_link_suggestions_by_user),
    ("change_requests.delete", _step_delete_change_requests_by_user),
    ("memory_chunks.tombstone", memory_steps.delete_memory_chunks_by_user),
    # The memory chunk index's partitions, after the step that removes the chunks they
    # are copies of, and before `memory.retire`, whose rows name the namespaces.
    ("memory_chunk_vectors.drop", _step_drop_memory_chunk_vectors_by_user),
    ("source_links.tombstone", graph_steps.delete_source_links_by_user),
    ("entity_vectors.delete", graph_steps.delete_entity_vectors_by_user),
    # The alias map rows and upgrade entries of the names only the user's rows held, read
    # from those rows before the links below and `memory.retire` delete them.
    ("entity_names.prune", _step_prune_entity_names_by_user),
    # With the links, the triples, edges and community rows only this user's memories (or
    # summaries of them) carried, read from the links first.
    ("graph_links.delete", graph_steps.delete_graph_links_by_user),
    # The answer text that quoted the user's memories or a summary of them: the
    # exact-prompt cache, the precedents and code.ask's answer cache, by the keys each
    # row was shown. After the summaries' tombstone, so no new answer can quote one.
    ("llm_response_cache.delete", graph_steps.delete_llm_response_cache_by_user),
    ("ask_precedents.delete", graph_steps.delete_ask_precedents_by_user),
    ("code_answers.delete", graph_steps.delete_code_answers_by_user),
    # After the cache steps, which read a summary's history.
    ("memory_versions.delete", memory_steps.delete_memory_versions_by_user),
    ("summaries.tombstone", graph_steps.delete_summaries_by_user),
    ("records.tombstone", graph_steps.delete_records_by_user),
    ("session_outcomes.delete", memory_steps.delete_session_outcomes_by_user),
    # The entity index's partitions of every namespace that holds a vector or a memory row
    # of the user, once its entity rows and summaries are gone, while the memory rows
    # still name their namespaces.
    ("class_vectors.drop_entities", _step_drop_entity_class_vectors_by_user),
    # Last of the steps that find rows by the user's memory keys: the memory rows are
    # deleted here, not in `memory.tombstone`, so those steps can read them. It also deletes
    # the search rows and shared copies written since, the user's included, then rebuilds
    # the spelling counts of the user's namespaces.
    ("memory.retire", graph_steps.retire_memory_by_user),
    # The knowledge the user wrote, in any namespace of the org; chunks first, as for a
    # namespace.
    ("chunks.supersede", memory_steps.delete_chunks_by_user),
    # The postings of the user's chunks, found by their chunk rows and not through
    # loom.chunks, whose rows the step above deleted. The step first waits out a fill
    # statement of the postings worker that began before the step above ended.
    ("chunk_terms.erase", _step_erase_chunk_terms_by_user),
    # The vector copies of the user's chunks, after the chunks they copy and before the
    # documents, which name the namespaces whose `ivf` build may have sampled them. Each
    # clustered copy it touches is re-centred from the rows left before they go.
    ("chunk_ivf.recentre", _step_delete_chunk_ivf_by_user),
    # The index table's partitions of every namespace that holds a row of the user,
    # after the chunks they are copies of.
    ("chunk_vectors.drop", _step_drop_chunk_vectors_by_user),
    # The lineage edges quoting the user's documents, stamped `erasure` with no text:
    # after the chunks (nothing new is mined from them) and before the documents step,
    # while the documents still name an edge written before its `doc_user_id` was known.
    ("decision_sources.scrub", _step_scrub_decision_sources_by_user),
    # The proposals quoting the user's documents, found as the edges are.
    ("decision_proposals.delete_by_user", _step_delete_decision_proposals_by_user),
    (DOCUMENTS_TOMBSTONE_STEP, _step_delete_documents_by_user),
    # The upload records Postgres holds, once `documents.tombstone` has read them to erase
    # the user's originals.
    ("pg_document_catalog.delete", _step_delete_pg_document_catalog_by_user),
    # After the documents, as the parse records: a draft held after this step is residue
    # the census finds, and a resumed saga runs it again.
    ("document_drafts.delete", _step_delete_document_drafts_by_user),
    # After the documents: a parse that read a document before its delete and wrote
    # after this step is residue the census finds, and a resumed saga runs it again.
    ("living_documents.delete", _step_delete_living_documents_by_user),
    # After the documents, as the step above: a map written by a write that read its
    # document before the tombstone is residue the census finds.
    ("discussion_turns.delete_by_user", _step_delete_discussion_turns_by_user),
    # After the documents, as the steps above: a derivation that read an item before its
    # tombstone and wrote after these steps leaves residue the census finds, and a resumed
    # saga runs them again.
    ("item_links.delete", _step_delete_item_links_by_user),
    ("document_facets.delete", _step_delete_document_facets_by_user),
    ("link_audits.delete", _step_delete_link_audits_by_user),
    # The user's name on the archive import decisions they made; the decisions stay.
    ("archive_imports.delete", _step_delete_archive_imports_by_user),
    # The user's name on the evidence pack exports they made; the exports stay.
    ("compliance_exports.scrub", _step_scrub_compliance_exports_by_user),
    # The user in the org identity source's memberships, found by their spellings while
    # those still hold their verified aliases: before the alias steps.
    ("org_identity_members.rewrite", _step_rewrite_org_identity_members_by_user),
    # The user's email aliases, found by the spellings the directory ties to them while it
    # still does, and their name on the aliases they entered for others: the head's rows
    # under Postgres, then the ClickHouse rows.
    ("pg_person_aliases.delete", _step_delete_pg_person_aliases_by_user),
    ("person_aliases.delete", _step_delete_person_aliases_by_user),
    # The user as a principal (`user:<user_id>`): what a grant, an invitation, a group or
    # the tree still says about them. Under Postgres the grants, the groups, the directory
    # and the tree are heads and the invitations a Postgres table, each with its step ahead
    # of the ClickHouse one. The invitations' step follows the grants': a link made while
    # it runs admits nobody, since its maker's grants are revoked.
    ("pg_grants.revoke", _step_revoke_pg_grants_by_user),
    ("pg_invites.forget_maker", _step_forget_pg_invite_maker_by_user),
    ("grants.revoke", _step_revoke_grants_by_user),
    # The consents the user gave bots, approved or revoked: each revoked, then deleted.
    ("delegation_consents.delete", _step_delete_consents_by_user),
    # An assignment made after the step can name the user again: the census counts that
    # row, and a resumed saga runs the step again.
    ("stewardship.scrub", _step_scrub_stewardship_by_user),
    # A review written after the step can name the user again: the census counts that
    # row, and a resumed saga runs the step again.
    ("decision_reviews.scrub", _step_scrub_decision_reviews_by_user),
    # The attestations the reviews project and those a person or a check made on any
    # memory, the locks the user placed, the conflicts they settled and the versions they
    # wrote of memories not their own: the Postgres heads and rows first, whose publishers
    # the step waits out, so the ClickHouse rewrite after it finds every copy.
    # An act made after the steps can name the user again: the census counts that row, and
    # a resumed saga runs the steps again.
    ("pg_memory_principals.scrub", _step_scrub_pg_principals_by_user),
    ("memory_principals.scrub", _step_scrub_principals_by_user),
    # A rule or change written after the step can name the user again: the step counts
    # again itself, and a resumed saga runs it again.
    ("source_rules.blank_requester", _step_blank_requester_by_user),
    # A definition written after the step can name the user again: the census counts
    # that row, and a resumed saga runs the step again. Then the definitions Postgres
    # holds, as for a namespace.
    ("schema_checks.scrub", _step_scrub_schema_checks_by_user),
    ("pg_schema_checks.erase", _step_scrub_pg_schema_checks_by_user),
    # An identity decision made after the step can name the user again: the census counts
    # that row, and a resumed saga runs the step again.
    ("entity_decisions.scrub", _step_scrub_entity_decisions_by_user),
    ("entity.erase_person", _step_erase_entity_person_by_user),
    # The reminder and question tasks that name the user. A transition a person makes
    # after the step can write a row version that still holds the brief: the census
    # counts it, and a resumed saga runs the step again.
    ("tasks.person_delete", _step_delete_person_tasks_by_user),
    ("pg_groups.remove_member", _step_remove_from_pg_groups_by_user),
    ("groups.remove_member", _step_remove_from_groups_by_user),
    ("pg_personal.retire", _step_retire_pg_personal_collection_by_user),
    ("personal.retire", _step_retire_personal_collection_by_user),
    ("pg_collections.forget_owner", _step_forget_pg_collection_owner_by_user),
    ("collections.forget_owner", _step_forget_collection_owner_by_user),
    # An entry added after the step can name the user again: the step finds it when a
    # resumed saga runs it again.
    ("namespaces.forget_optout_adder", _step_forget_optout_adder_by_user),
    # Last of the counted steps, after the scrub: a refresh of the table that
    # read the ledger before the scrub landed has most likely finished by now.
    # That is a bound in time, not an order: one still running could write the
    # row back, and the user's later calls write a new one.
    ("subject_last_seen.delete", memory_steps.delete_last_seen_by_user),
    # While the user's turns still name the namespaces whose conversation index copies
    # them: before `conversations.tombstone`, the late steps' first delete of a turn.
    ("class_vectors.mark_conversations", _step_mark_conversation_class_vectors_by_user),
    *_LATE_STEPS_USER,
    # The conversation index's partitions of every namespace that holds a vector of the
    # user or that `class_vectors.mark_conversations` named, after `conversations.tombstone`
    # above removes the turns they are copies of.
    ("class_vectors.drop_conversations", _step_drop_conversation_class_vectors_by_user),
    ("label_state.delete", _step_delete_label_sets_by_user),
    ("pg_label_state.delete", _step_delete_pg_label_sets_by_user),
    # The saga runs it after the external backends too: it fails while a read after its
    # last rewrite still finds a name, so only the removal from a pre-copy, the record
    # of held documents and the census stand behind it. Every run of the saga runs it,
    # whatever the checkpoint holds: a name stored after a checkpointed rewrite is
    # counted under `documents.tombstone`, which rewrites none.
    (DOCUMENT_PEOPLE_STEP, _step_scrub_document_people_by_user),
    # Last, after every step that removes memory content and after the rewrite of the
    # user's name, which changes rows the copy holds: the pre-copy's next pass copies
    # the user's namespaces again from what they left.
    ("authority_copy.forget", forget_copy_by_user),
)

# The loom-side steps of a namespace erasure over (org, namespace or list), in
# saga order. Names as for USER_STEPS.
NAMESPACE_STEPS: tuple[NamespaceStep, ...] = (
    # First: a label entry written under the namespace's earlier incarnation is held by no
    # reader from here on, whatever the steps below leave.
    ("namespace_incarnations.bump", _step_bump_incarnations_by_ns),
    # Right after: the rows of other namespaces labelled with an erased name, or carrying a
    # removal of one, that the request's plan admits (`label_reach`).
    (label_reach.STEP, label_reach.erase_label_reached),
    ("memory.refusals", refusal_steps.capture_namespace),
    # The Postgres registry's sources retired, then the rows the first boot left in
    # ClickHouse; the push setup likewise.
    ("pg_knowledge_sources.retire", _step_retire_pg_knowledge_sources_by_ns),
    ("knowledge_sources.retire", _step_retire_knowledge_sources_by_ns),
    # Before the first step that deletes jobs in either store (`JOB_DELETE_STEPS`).
    (MEDIA_JOBS_CUT, _step_count_media_jobs_by_ns),
    # After the sources' retirement, so no further turn writes a job row.
    ("archive_imports.delete", _step_delete_archive_imports_by_ns),
    ("knowledge_source_push.delete", ledger_steps.delete_source_push_by_namespace),
    ("pg_source_push.delete", pg_steps.delete_pg_source_push_by_namespace),
    ("pg_memory.delete", pg_steps.delete_pg_memory_by_namespace),
    ("memory.refusals.delivered", refusal_steps.capture_delivered_by_namespace),
    # Before `pg_knowledge.delete` removes the account rows that name the tokens.
    ("worker_credentials.revoke", _step_revoke_worker_credentials_by_ns),
    # Early, as a credential's: no bot reads as a person here once the consent is revoked.
    ("delegation_consents.delete", _step_delete_consents_by_ns),
    ("pg_knowledge.delete", pg_steps.delete_pg_knowledge_by_namespace),
    ("pg_threads.delete", pg_steps.delete_pg_threads_by_namespace),
    ("pg_conversation_states.delete", pg_steps.delete_pg_conversation_states_by_namespace),
    ("pg_context_offloads.delete", pg_steps.delete_pg_context_offloads_by_namespace),
    # As for a user: the heads before the jobs step and `records.tombstone`.
    ("pg_records.delete", pg_steps.delete_pg_records_by_namespace),
    ("pg_cell_jobs.delete", pg_steps.delete_pg_cell_jobs_by_namespace),
    ("pg_tasks.delete", pg_steps.delete_pg_tasks_by_namespace),
    # After the tasks, so no transition commits another event: the events not yet sent,
    # once no send of them can land, before `tasks.delete` deletes those that landed.
    ("pg_task_outbox.delete", pg_steps.delete_pg_task_outbox_by_namespace),
    ("pg_working_memory.delete", pg_steps.delete_pg_working_memory_by_namespace),
    ("pg_curation.delete", pg_steps.delete_pg_curation_by_namespace),
    ("query_history_sources.delete", ledger_steps.delete_query_history_by_namespace),
    ("live_sources.delete", ledger_steps.delete_live_sources_by_namespace),
    ("memory.tombstone", memory_steps.delete_memory_by_namespace),
    ("memory_embeddings.tombstone", memory_steps.delete_embeddings_by_namespace),
    ("shared.tombstone", memory_steps.delete_shared_by_namespace),
    ("shared_versions.delete", memory_steps.delete_shared_versions_by_namespace),
    ("memory_versions.delete", memory_steps.delete_memory_versions_by_namespace),
    ("code_links.delete", _step_delete_code_links_by_ns),
    ("working_memory.tombstone", memory_steps.delete_working_memory_by_namespace),
    (
        "entity_canonical_map.tombstone",
        memory_steps.delete_entity_canonical_map_by_namespace,
    ),
    ("entity_name_keys.delete", memory_steps.delete_entity_name_keys_by_namespace),
    ("entity_decisions.delete", memory_steps.delete_entity_decisions_by_namespace),
    ("entity_records.delete", memory_steps.delete_entity_records_by_namespace),
    ("entity_pairs.delete", memory_steps.delete_entity_pairs_by_namespace),
    ("derived_facts.delete", memory_steps.delete_derived_facts_by_namespace),
    ("memory_reinforcement.delete", memory_steps.delete_memory_reinforcement_by_namespace),
    ("raw_evidence.delete", memory_steps.delete_raw_evidence_by_namespace),
    ("link_suggestions.delete", memory_steps.delete_link_suggestions_by_namespace),
    ("change_requests.delete", memory_steps.delete_change_requests_by_namespace),
    ("memory_chunks.tombstone", memory_steps.delete_memory_chunks_by_namespace),
    ("source_links.tombstone", graph_steps.delete_source_links_by_namespace),
    ("graph_links.delete", graph_steps.delete_graph_links_by_namespace),
    ("entity_graph.delete", graph_steps.delete_entity_graph_by_namespace),
    ("entity_vectors.delete", graph_steps.delete_entity_vectors_by_namespace),
    ("summaries.tombstone", graph_steps.delete_summaries_by_namespace),
    ("records.tombstone", graph_steps.delete_records_by_namespace),
    # The lineage edges of the namespace's decisions, and the text other namespaces'
    # edges quote of its documents.
    ("decision_sources.delete", _step_delete_decision_sources_by_ns),
    # The proposals of the namespace's decisions, and those quoting its documents.
    ("decision_proposals.delete", _step_delete_decision_proposals_by_ns),
    ("entity_communities.delete", graph_steps.delete_entity_communities_by_namespace),
    ("ask_precedents.delete", graph_steps.delete_ask_precedents_by_namespace),
    ("llm_response_cache.delete", graph_steps.delete_llm_response_cache_by_namespace),
    ("code_answers.delete", graph_steps.delete_code_answers_by_namespace),
    ("procedure_runs.delete", memory_steps.delete_procedure_runs_by_namespace),
    ("query_nodes.delete", memory_steps.delete_query_nodes_by_namespace),
    ("session_outcomes.delete", memory_steps.delete_session_outcomes_by_namespace),
    ("term_aggregates.delete", memory_steps.delete_term_aggregates_by_namespace),
    # The chunks go first; documents.tombstone then deletes the original blob bytes and
    # the whole-document rows.
    ("chunks.supersede", memory_steps.delete_chunks_by_namespace),
    # The postings of the namespace's chunks: the words of the text the step above deleted.
    ("chunk_terms.erase", _step_erase_chunk_terms_by_ns),
    ("chunk_ivf.recentre", _step_delete_chunk_ivf_by_ns),
    # The centroids of the namespace's clustered copies: means of the vectors above.
    ("vector_centroids.delete", memory_steps.delete_vector_centroids_by_namespace),
    ("chunk_vectors.drop", _step_drop_chunk_vectors_by_ns),
    # After the drop, as on ClickHouse: the index's state under the Postgres authority.
    ("pg_vector_state.delete", pg_steps.delete_pg_vector_state_by_namespace),
    # Before the memory index's drop, which deletes the state both indexes keep: the
    # chunk index's wait reads its `build` row.
    ("memory_chunk_vectors.drop", _step_drop_memory_chunk_vectors_by_ns),
    ("memory_vectors.drop", _step_drop_memory_vectors_by_ns),
    (DOCUMENTS_TOMBSTONE_STEP, _step_delete_documents_by_ns),
    ("pg_document_catalog.delete", _step_delete_pg_document_catalog_by_ns),
    ("document_drafts.delete", _step_delete_document_drafts_by_ns),
    ("living_documents.delete", _step_delete_living_documents_by_ns),
    ("legal_holds.release_erased", _step_release_erased),
    ("discussion_turns.delete", _step_delete_discussion_turns_by_ns),
    ("item_links.delete", item_link_steps.delete_links_by_namespace),
    ("document_facets.delete", item_link_steps.delete_facets_by_namespace),
    ("link_audits.delete", item_link_steps.delete_audits_by_namespace),
    ("label_state.delete", _step_delete_label_state_by_ns),
    ("pg_label_state.delete", pg_steps.delete_pg_label_state_by_namespace),
    *_LATE_STEPS_NS,
    # The class indexes and their state, after the steps that delete the rows they are
    # copies of (`conversations.tombstone` and `code_index.purge` above).
    ("class_vectors.drop", _step_drop_class_vectors_by_ns),
    # The schema-check definitions Postgres holds. `schema_checks.delete` above deleted the
    # namespace's ClickHouse rows: its results, and the definitions the first
    # Postgres-mode boot copied and left there.
    ("pg_schema_checks.erase", pg_steps.delete_pg_schema_checks_by_namespace),
    # The suites' Postgres rows, after `knowledge_suites.delete` deleted their ClickHouse
    # rows: a page of the boot's copy that read one of those has committed its copy by the
    # time this step holds the suite locks.
    ("pg_suites.delete", pg_steps.delete_pg_suites_by_namespace),
    # After every step that removes memory content: the pre-copy's next pass copies the
    # namespace again from what they left.
    ("authority_copy.forget", forget_copy_by_ns),
    # Before the catalogue lines' delete, so a refresh that read an approved version
    # before this step leaves no composite line behind.
    ("knowledge_composites.delete", ledger_steps.delete_composites_by_namespace),
    ("knowledge_source_listings.delete", ledger_steps.delete_source_listings_by_namespace),
    ("knowledge_source_stats.delete", ledger_steps.delete_source_stats_by_namespace),
    ("knowledge_catalog_index.delete", _step_delete_catalog_index_by_ns),
    ("knowledge_source_passes.delete", ledger_steps.delete_source_passes_by_namespace),
    ("knowledge_group_members.delete", ledger_steps.delete_group_members_by_namespace),
    ("knowledge_mirrors.forget", _step_forget_mirrors_by_ns),
    ("pg_knowledge_mirrors.forget", _step_forget_pg_knowledge_mirrors_by_ns),
    # Last: a rule saved while the saga ran is deleted by it.
    ("copy_rules.delete", ledger_steps.delete_copy_rules_by_namespace),
)


async def _step_drop_transfers_of_session(org: str, namespace: str, session_id: str) -> int:
    """The org's stored instance-transfer bundles, as every erasure drops them: a bundle is
    one tar of the org's rows, this session's turns among them."""
    del session_id  # a bundle is dropped whole
    return await ledger_steps.drop_instance_transfers(org, namespace)


# The steps of a session erasure over (org, namespace, session id), in saga order. The
# names are those the namespace and user scopes use for the same tables, so a census row
# has one owner name in every scope. A session's raw turns are ClickHouse's under either
# authority, but for its deferred extraction requests, which under the Postgres authority
# are jobs. Only that authority's fencing steps, of the jobs, the thread heads and the
# message heads, come first: the jobs' step fences the session's requests, so no run of
# them writes after it, and the heads' steps wait out the heads' publications, so
# `conversations.tombstone` finds every row they land.
SESSION_STEPS: tuple[SessionStep, ...] = (
    ("pg_cell_jobs.delete", pg_steps.delete_pg_cell_jobs_by_session),
    ("pg_threads.delete", pg_steps.delete_pg_threads_by_session),
    ("pg_conversation_states.delete", pg_steps.delete_pg_conversation_states_by_session),
    ("conversations.tombstone", ledger_steps.delete_conversations_by_session),
    # The namespace's conversation index, once the turns it copies are gone.
    ("class_vectors.drop_conversations", _step_drop_conversation_class_vectors_by_session),
    ("raw_evidence.delete", memory_steps.delete_raw_evidence_by_session),
    ("link_suggestions.delete", memory_steps.delete_link_suggestions_by_session),
    ("change_requests.delete", memory_steps.delete_change_requests_by_session),
    ("run_ledger.delete", ledger_steps.delete_run_ledger_by_session),
    ("run_reads.delete", _step_delete_run_reads_by_session),
    ("pg_run_reads.delete", _step_delete_pg_run_reads_by_session),
    ("pg_run_read_items.delete", _step_delete_pg_run_read_items_by_session),
    ("instance_transfers.drop", _step_drop_transfers_of_session),
)


def steps_for(scope_type: str) -> tuple[tuple[str, Any], ...]:
    """The Loom steps of a scope's saga, in saga order: a user's, a session's, a speaker's
    (each takes the run, `speaker_saga.SpeakerRun`), and a namespace's for every namespace
    scope (one name or a list)."""
    if scope_type == "user_id":
        return USER_STEPS
    if scope_type == "session":
        return SESSION_STEPS
    if scope_type == "speaker":
        # It reaches the knowledge plane's writers, some of which import this module.
        from server.erasure.app import speaker_saga

        return speaker_saga.SPEAKER_STEPS
    return NAMESPACE_STEPS
