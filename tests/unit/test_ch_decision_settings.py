"""Decision statements run with the query condition cache off (`server/core/ch.py`).

A statement whose answer decides access, erasure or existence sends
`use_query_condition_cache = 0`, through `ch.decision_settings()` or inside a
`ch.decision_reads()` block. A defect these fail on: a decision funnel that sends a
statement outside the block, a caller's own value that turns the cache back on inside it,
a task spawned in the block that loses it, and the block tied to sequential reads, which
would take the cache from the mirror candidate stream too. A new decision statement adds
its funnel to `FUNNELS`; the provisioning census, which needs the attach fixtures, has its
case in `tests/unit/test_cell_scim_precondition.py`, and the registry reads have their
cases below: those of whether a namespace is a repository's, which the unit fixtures stand
in for, and `REGISTRY_READS`, the repository registry's and the tracker registry's read of
a binding's store, each with the consistency it is sent at.
One function sends every ClickHouse statement of the erasure's held steps
(`server/erasure/store/steps_held.py`), which a case below checks by the module's source.
The legal hold store's reads that a deleting path asks have one funnel, which calls the
functions this file imported before the unit suite's stand-ins replace them, and the check
under a tombstone write has its own. The statements a purge or a hold release picks its
rows by, which read the legal holds in their own text, have one funnel each, and so has
the head read of a document purge's hold check.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import math
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import numpy as np
import pytest
from fastapi import HTTPException

from server.assistant.store import feedback as feedback_store
from server.auth import (
    agents,
    alias_rows,
    aliases,
    authz,
    ceiling_access,
    consent,
    identity_index,
    jit,
    local_orgs,
    namespace_labels,
    namespace_rows,
    org_claims,
    personal_namespace,
    reader_identity,
    revocation,
    scim,
    scim_people,
    self_signup,
)
from server.auth.alias_rows import AliasClaim

# Imported before the unit suite's stand-ins replace the module's function for every gate
# check and its reads of an org's removal entries and label sets for every test
# (`_no_label_state`).
from server.auth.namespace_labels import _load as load_label_settings
from server.auth.namespace_labels import _load_any_set, _load_removals
from server.auth.reader_identity import ReaderIdentity
from server.cli import authority_switch, doctor_rollback, instance_export, journal_widening
from server.cli.journal_replay import Opened
from server.code.api.models_repos import CodeRepoAddBranchInput
from server.code.app import person_rows, repo_admin
from server.code.app.index import mirrors, repo_registry, retire
from server.code.app.index import registry as code_registry
from server.code.store.index import CodeRepo, code_repo_audience, preview_parts, preview_rows
from server.core import (
    absorbs_here,
    backup_points,
    ch,
    control_state,
    governance_replay,
    grant_cache,
    idempotency,
    lease_writes,
    org_admins,
    pg,
)
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError
from server.core.label_scope import LABEL_READER_MIGRATION
from server.core.label_scope import ItemRef as LabelItem
from server.core.store import governance_outbox
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_INDEXES
from server.erasure.app import (
    label_reach,
    org_delete,
    saga_steps,
    speaker_added,
    speaker_derived,
    speaker_entries,
    speaker_outside,
    speaker_preview,
    speaker_saga,
)
from server.erasure.domain.held_scope import HeldScope, include
from server.erasure.domain.scopes import SpeakerScope, parse_speaker_scope
from server.erasure.domain.speaker_match import HashedPerson, runs_record
from server.erasure.store import (
    census,
    derived_rows,
    hold_waits,
    outside_rows,
    removal_markers,
    speaker_code_rows,
    speaker_items,
    speaker_suppressions,
    steps_held,
    steps_index_vectors,
    steps_living_documents,
    steps_memory,
    steps_pg,
    steps_principals,
    steps_proven,
)
from server.erasure.store.org_deletions import Deletion
from server.erasure.store.predicates import CONSENT_PERSON
from server.erasure.store.speaker_items import (
    PREVIEW_ADDED,
    PREVIEW_DERIVED,
    PREVIEW_DOC,
    PREVIEW_NAMESPACE,
    PREVIEW_ROWS,
    PREVIEW_RUNS,
    Item,
    decision_item,
    dumps,
    key_text,
)
from server.erasure.store.steps_held import ReleaseKeys
from server.identity.app import (
    direct_roles,
    namespace_classification,
    namespace_kinds,
    public_grant,
)
from server.identity.domain import relations
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.identity.domain.relations import RelationDef
from server.identity.store import grants as grants_store
from server.identity.store import instance_transfers, namespace_census, public_previews
from server.identity.store import namespaces as namespaces_repo
from server.insights.store import sql_access as sql_access_store
from server.knowledge.api.models_access_explain import KnowledgeAccessExplainInput
from server.knowledge.api.models_findings import KnowledgeLinksConfirmInput
from server.knowledge.api.models_source_locate import KnowledgeSourceLocateInput
from server.knowledge.api.models_sources import KnowledgeSourceWorkerAssignInput
from server.knowledge.app import (
    access_explain,
    assigned_sources,
    copy_freshness,
    findings,
    item_check,
    item_links_write,
    recording_summaries,
    restore_reconcile,
    revocation_purge,
    source_access,
    source_locate,
    source_search,
    source_worker_turns,
    vector_ivf_maintenance,
)
from server.knowledge.app import document_removals as removals_app
from server.knowledge.app import legal_holds as legal_holds_app
from server.knowledge.app import sources as source_ops
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.discussion import Turn, section_map
from server.knowledge.domain.item_links import ItemRef, Writer
from server.knowledge.domain.legal_holds import EMPTY, HeldSet, held_params
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_controls import Controls
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.domain.vector_copy import CopyRows
from server.knowledge.store import (
    archive_imports,
    catalog,
    discussion_turns,
    document_facets,
    document_purge,
    document_removals,
    documents,
    entity_catalog_state,
    held_items,
    ingestions,
    item_links,
    legal_holds,
    link_checks,
    person_addresses,
    retired_purge,
    revocation_queue,
    source_controls,
    source_governance,
    source_retirements,
    speaker_matches,
    transcribed_audio,
    vector_centroids,
    vector_copy,
    vector_recentre,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import composites as composite_store
from server.knowledge.store import decision_strata as decision_strata_store
from server.knowledge.store import facet_query as facet_query_store
from server.knowledge.store import field_classes as field_class_store
from server.knowledge.store import group_members as identity_groups
from server.knowledge.store import mirrors as knowledge_mirrors
from server.knowledge.store import org_identity as org_identity_store
from server.knowledge.store import rolling as rolling_store
from server.knowledge.store import screen_terms as screen_terms_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.ingestions import Lane

# Imported before the unit suite's stand-in replaces the module's function for every read
# of a namespace's active holds and of the erasures waiting at an address
# (`_no_legal_holds`).
from server.knowledge.store.legal_holds import active_count as _active_count
from server.knowledge.store.legal_holds import active_namespaces as _active_namespaces
from server.knowledge.store.legal_holds import active_rows as _active_rows
from server.knowledge.store.legal_holds import waiting_erasure_of as _waiting_erasure_of

# Imported before the unit suite's stand-ins replace the module's functions for every
# source removal and profile apply (`audit_retirements`).
from server.knowledge.store.link_audits import retire_sources as retire_audit_sources
from server.knowledge.store.link_audits import retire_versions as retire_audit_versions

# Imported before the unit suite's stand-in replaces the module's function for every read
# of copy stamps (`_no_assigned_sources`).
from server.knowledge.store.source_retirements import switched_in
from server.live.domain import reduce as live_reduce
from server.live.store import handles as live_handles
from server.live.store import sources as live_sources
from server.live.store import specs as live_specs
from server.memory.api.models_records import MemoryRecordWriteInput, RecordFieldInput
from server.memory.app import (
    curation,
    decision_cascade_acts,
    decision_current,
    decision_lineage_write,
    decision_people_read,
    decision_purge,
    decision_versions_read,
    declassify,
    derived_erasure,
    entity_person_erasure,
    labels,
    person_identity,
    run_reads,
    speaker_decisions,
)
from server.memory.domain.decision_scope import scope_of
from server.memory.store import (
    Identity,
    MemoryRow,
    decision_sources,
    entity_records,
    history,
    label_heads_by_identity_keys,
    label_heads_by_keys,
    label_item_sets,
    label_sets,
    review_gate,
)
from server.memory.store import decision_purge as decision_purge_store
from server.memory.store import declassify as declassify_store
from server.memory.store import shared as shared_repo
from server.observability import invocation
from server.tracker.app import github_feed as tracker_feed
from server.tracker.app import loom_gate
from server.tracker.app import registry_sources as tracker_registry
from server.tracker.domain.scope import ReadScope
from tests.unit import speaker_world as sw

OFF = {"use_query_condition_cache": 0}
# Kept before the unit suite's stand-in replaces it for every read of withheld sources.
_WITHHOLDING_CARDS = catalog_store.withholding_cards


def test_decision_settings_is_a_new_dict_on_every_call() -> None:
    first = ch.decision_settings()
    first["max_threads"] = 1
    assert ch.decision_settings() == OFF


def test_inside_the_block_a_statement_sends_the_cache_off_over_the_callers_value() -> None:
    sql = "SELECT 1"
    asked = {"use_query_condition_cache": 1, "max_threads": 2}
    with ch.decision_reads():
        sent = ch.statement_settings(sql, asked)
    assert sent["use_query_condition_cache"] == 0 and sent["max_threads"] == 2
    assert asked["use_query_condition_cache"] == 1  # the caller's dict is left as it was


def test_outside_the_block_nothing_is_added() -> None:
    assert "use_query_condition_cache" not in ch.statement_settings("SELECT 1")
    with ch.decision_reads():
        pass
    assert not ch.decision_reads_var.get()


async def test_a_task_spawned_inside_the_block_inherits_it() -> None:
    async def settings_of_a_statement() -> dict[str, Any]:
        await asyncio.sleep(0)
        return ch.statement_settings("SELECT 1")

    with ch.decision_reads():
        task = asyncio.create_task(settings_of_a_statement())
    assert (await task)["use_query_condition_cache"] == 0
    assert "use_query_condition_cache" not in await asyncio.create_task(settings_of_a_statement())


class _Counts(dict[str, Any]):
    """A read row in which every count reads 0."""

    def __missing__(self, key: str) -> int:
        return 0


# The start of the membership statement, which the recorder keeps of each statement.
_MEMBERSHIPS = "deleted, arrayExists(m -> lowerUTF8(trimBoth(m))"


class _SettingsRecorder:
    """A client that answers every read with no rows (a count row of zeros) and records
    the settings `CHClient` would send with each statement."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def _record(self, sql: str, settings: dict[str, Any] | None) -> None:
        self.sent.append((" ".join(sql.split())[:120], ch.statement_settings(sql, settings)))

    async def query_all(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self._record(sql, settings)
        return []

    async def query_one(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        self._record(sql, settings)
        return _Counts()

    async def execute(
        self, sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> int:
        self._record(sql, settings)
        return 0

    async def insert(self, table: str, rows: Any, **_: Any) -> None:
        """A write is no decision statement: not recorded."""

    @asynccontextmanager
    async def raw_stream(
        self, sql: str, params: Any = None, *, settings: dict[str, Any] | None = None
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        self._record(sql, settings)

        async def body() -> AsyncIterator[bytes]:
            for chunk in ():
                yield chunk

        yield body()


async def _label_sets_read() -> None:
    """The loader's read of a shadow's label sets, past this process's copy."""
    namespace_labels._shadow_sets.clear()
    await namespace_labels.shadow_sets("acme", ["c~derived"])


async def _through(module: Any, read: Awaitable[Any], client: _SettingsRecorder) -> None:
    """`read`, with `module`'s own binding of `get_client` answering `client`."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "get_client", lambda: client)
        await read


async def _held_name(client: _SettingsRecorder) -> None:
    """A claim's read of what holds a name, its live org admin branch included. The
    recorder's row holds the name, so the claim is refused."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(org_admins, "local", lambda: True)
        with pytest.raises(HTTPException):
            await self_signup.refuse_empowered(client, "acme", "team")


async def _rollback_check(client: _SettingsRecorder) -> None:
    """`loom doctor --rollback-to` below the reader release: its reads of the bot writers,
    the registered bots and the labelled state, which decide whether a rollback is safe.
    The doctor sends each over HTTP with `ch.query_settings()`."""

    def query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        client.sent.append((" ".join(sql.split())[:120], ch.query_settings()))
        return [_Counts()]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        doctor_rollback.rollback_checks(LABEL_READER_MIGRATION - 1, query=query)


async def _mirror_documents_after_restore(client: _SettingsRecorder) -> None:
    """The reconcile's read, after a Postgres restore, of a document under a mirror's name
    once the registry names none: its answer sets the latch."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.core.pg.enabled", lambda: True)
        patch.setattr(knowledge_mirrors.pg_knowledge_mirrors, "any_live", _no_registered_mirror)
        assert await knowledge_mirrors.any_live(ch=client) is True  # type: ignore[arg-type]
    assert [sql[:40] for sql, _ in client.sent] == ["SELECT 1 AS live FROM loom.documents WHE"]


async def _no_registered_mirror() -> bool:
    return False


async def _mirror_check(client: _SettingsRecorder) -> None:
    """The plan's permission check: the statements of one checked batch."""

    async def check(self: ReadPlan, candidates: list[Any], *, chunks: bool = False) -> list[Any]:
        await ch.get_client().query_all("SELECT doc FROM loom.documents FINAL")
        return []

    plan = ReadPlan("acme", sources={("acl-mirror", "s1"): "docs"})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ReadPlan, "_check", check)
        await plan.check([{"chunk_idx": 0}])
    assert not plan.failed


async def _mirror_confirm(client: _SettingsRecorder) -> None:
    """The plan's read of the rows of the copies past their source's recheck age, which
    decides the copies a recheck asks about: a wrong read serves one."""
    key = ("acl-mirror", "11111111-2222-4333-8444-555555555555")
    plan = ReadPlan(
        "acme",
        sources={key: "docs"},
        listing_starts={key: datetime(2026, 1, 1, tzinfo=UTC)},
        recheck_ages={key: source_access.RecheckAge(60, "gdrive")},
    )
    document = {
        "namespace": key[0],
        "source_uri": f"gdrive:f1#{key[1]}",
        "tags": [f"source-id:{key[1]}"],
    }
    copy = source_access.Admitted("docs", dict(document), document)
    # No row comes back: the copy is withheld.
    assert await plan.confirm([copy]) == []
    assert not plan.failed
    # The rows' read (`documents.page_documents`), whose table the record cuts off.
    assert [sql[:48] for sql, _ in client.sent] == [
        "SELECT namespace, source_uri, title, source_link"
    ]


async def _mirror_admission(client: _SettingsRecorder) -> None:
    """The plan's admission of a mirrored source's access sets, which decides the counts a
    catalogue reader sees: the source's scope read again and the reader's groups read
    fresh."""
    real_scope = ReadPlan._refresh_scope

    async def refresh_scope(self: ReadPlan) -> None:
        bound, reader = self.sources, self.reader
        await real_scope(self)  # no row comes back: the binding is kept as it was
        self.sources, self.reader = bound, reader

    plan = ReadPlan(
        "acme",
        sources={("acl-mirror", "s1"): "docs"},
        reader=ReaderIdentity("ada", frozenset({"ada@example.com"}), frozenset()),
    )
    team = to_json(AccessList(groups=("eng@example.com",)))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ReadPlan, "_refresh_scope", refresh_scope)
        assert await plan.admits([("acl-mirror", "s1", team)]) == frozenset()
    assert not plan.failed
    assert any(_MEMBERSHIPS in sql for sql, _ in client.sent)


async def _fresh_access_check(client: _SettingsRecorder) -> None:
    """A fresh read's check of a mirrored item's current list: the reader's verified
    identity, the list's canonical owner and the source's group evidence."""
    record = client.query_all
    contact = {
        "namespace": "ada",
        "owner_email": "ada",
        "contact_email": "ada@example.com",
        "password_hash": "",
        "hosted_domain": "",
        "issuer": "",
    }

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        # The reader's verified contact row (`resolve_reader`), so the group evidence is
        # read too.
        return [contact] if "s.hosted_domain" in sql else rows

    access = AccessList(owner="bob@example.com", groups=("eng@example.com",))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        admitted = await source_access.current_access_admits(
            "acme", "acl-mirror", "s1", access, reader="ada", bound_s=3600
        )
    assert not admitted
    assert any(_MEMBERSHIPS in sql for sql, _ in client.sent)


async def _access_explanation(client: _SettingsRecorder) -> None:
    """An admin's explanation of why a person can or cannot read an item: the registry,
    the namespace's mirror, the copy, the person's verified identity, grant and org admin
    row, the source's listing and its group evidence."""
    record = client.query_all
    mirror = "acl-" + "1" * 24
    answers = {
        "FROM loom.knowledge_sources": {
            "namespace": "docs",
            "name": "notes",
            "credential_mode": "shared",
            "source_id": "s1",
            "owner_subject": "",
            "worker_subject": "",
        },
        "FROM loom.knowledge_mirrors": {"mirror": mirror, "namespace": "docs"},
        "FROM loom.documents": {
            "namespace": mirror,
            "source_uri": "kb://acme/notes.md#s1",
            "superseded_at": None,
            "access_json": to_json(AccessList(groups=("eng@example.com",))),
        },
        "s.hosted_domain": {
            "namespace": "ada",
            "owner_email": "ada",
            "contact_email": "ada@example.com",
            "password_hash": "",
            "hosted_domain": "",
            "issuer": "",
        },
    }

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return [row for marker, row in answers.items() if marker in sql] or rows

    body = KnowledgeAccessExplainInput(
        org="acme", namespace="docs", item="kb://acme/notes.md", principal="ada"
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr("server.core.org_admins.get_client", lambda: client)
        await access_explain.handle_knowledge_access_explain(body)
    assert any(_MEMBERSHIPS in sql for sql, _ in client.sent)
    assert any("loom.org_admins" in sql for sql, _ in client.sent)


async def _label_reached_step(client: _SettingsRecorder) -> None:
    """A namespace erasure's step over one namespace a label of the erased name reaches:
    the keys it takes whole, the counts of its deletes, its documents and the rows its plan
    leaves."""
    from server.erasure.store.mutations import recorded_scope

    async def reached(org: str, names: Any, *, before: int) -> dict[str, labels.Reached]:
        return {"team": labels.Reached((), ("ops#5:everyone",))}

    row = {"detail": json.dumps({"label_reach": {"team": [0]}})}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(labels, "label_reached_rows", reached)
        patch.setattr(label_reach.pg, "enabled", lambda: False)
        with label_reach.request_scope(row), recorded_scope(datetime(2026, 1, 1, tzinfo=UTC)):
            await label_reach.erase_label_reached("acme", "ops")
    assert any("loom.documents" in sql for sql, _ in client.sent)


async def _link_check(client: _SettingsRecorder) -> None:
    """An admin's check of where a link and an address stand: the namespace's sources, their
    sync states and mirror, the documents that store the link, the heads at the address,
    the keep-out entries that hold it and the exclusion lists. The namespace has no
    mirror, so no copy stream runs."""
    body = KnowledgeSourceLocateInput(
        org="acme", namespace="docs", entries=["https://example.com/page", "notion:page"]
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.knowledge.store.source_documents.get_client", lambda: client)
        await source_locate.handle_knowledge_source_locate(body)
    assert any("AS whole_hits" in sql for sql, _ in client.sent)
    assert any("DISTINCT source_uri, source_link" in sql for sql, _ in client.sent)


async def _conversation_marks(client: _SettingsRecorder) -> None:
    """A user erasure's mark of the conversation indexes it drops: the namespaces of the
    user's copies, and the state of a namespace where the user saved a message."""
    conversations = CLASS_INDEXES["conversations"]

    async def erased_messages(org: str) -> steps_pg.ErasedMessages:
        return steps_pg.ErasedMessages(saved=[("team", "t-1", "agent", "m-1")], released=[])

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(steps_pg, "erased_messages", erased_messages)
        await saga_steps._step_mark_conversation_class_vectors_by_user("acme", "ada")
    index_state.forget(conversations, "acme")  # the fresh read is kept as the org's state
    # The recorder keeps a statement's first 120 characters, which end before the state
    # read's table: it is the one statement that selects a slot.
    assert any(sql.startswith("SELECT namespace, slot, value") for sql, _ in client.sent)


async def _speaker_census(client: _SettingsRecorder) -> None:
    """The speaker erasure's census of one decision the saga recorded, of one it kept with
    an earlier version scrubbed, a proposal deleted and the person's keys cleared, and of
    the code rows of a person matched by an upstream id: the logins a step read before are
    read again."""
    kept = ("docs", "notes", "-", "-", "decision-2")
    change = {"scrub": {"00000000-0000-0000-0000-0000000000a1": [3]}, "proposals": ["p1"]}

    async def recorded(kind: str, namespace: str | None, **_: Any) -> AsyncIterator[list[Item]]:
        if kind == "decision":
            yield [decision_item(("docs", "notes", "-", "-", "decision-1"))]
        if kind == speaker_items.DECISION_KEPT:
            value = speaker_items.dumps({**change, "clear": True})
            yield [(kind, "docs", speaker_items.key_text(kept), value)]

    async def values(kind: str, namespace: str, keys: Any) -> dict[str, str]:
        return {}

    run = SimpleNamespace(
        org="acme",
        scope=SimpleNamespace(namespaces=("docs",), emails=(), person_keys=("pk-1",)),
        namespaces=(),
        recorded=recorded,
        values=values,
        person=HashedPerson(
            "acme", frozenset(), frozenset(), frozenset(), uids=frozenset({"a" * 64})
        ),
        principals={},
        code_logins=("read-before",),
        _person_keys=None,
        code_namespaces=lambda: ["docs"],
    )
    run.logins = lambda: speaker_saga.SpeakerRun.logins(run)  # type: ignore[arg-type]
    run.person_keys = lambda: speaker_saga.SpeakerRun.person_keys(run)  # type: ignore[arg-type]
    await speaker_saga.speaker_residue(run)  # type: ignore[arg-type]
    assert any("lowerUTF8(author) AS login" in sql for sql, _ in client.sent)
    # The kept decision's reads are among those checked.
    for table in ("loom.decision_proposals", "loom.memory_record_fields", "loom.memory FINAL"):
        assert any(f"count() AS n FROM {table}" in sql for sql, _ in client.sent), table


Rows = list[dict[str, Any]]


def _answering(
    client: _SettingsRecorder,
    answers: Mapping[str, Rows | Callable[[dict[str, Any]], Rows]],
    read: list[str],
) -> Callable[..., Awaitable[Rows]]:
    """`client.query_all`, answering a statement that names a marker of `answers` with its
    rows, or with the rows a function of the statement's parameters gives, and keeping
    every statement's text in `read`."""
    record = client.query_all

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> Rows:
        rows = await record(sql, params, settings, **kw)
        read.append(sql)
        answer = next((a for marker, a in answers.items() if marker in sql), rows)
        return answer(params or {}) if callable(answer) else answer

    return query_all


def _speaker_run(*listed: str) -> speaker_saga.SpeakerRun:
    """A speaker run in one scope namespace whose request selects the person in each
    address of `listed`. It reads the saga's items through the client, so the selection
    and the labels the preview showed are statements the funnel checks (the preview record
    it reads holds nothing). Her code login and person keys were read before."""
    req = sw.request(selection={sw.NS: {uri: ["Ana Ruiz"] for uri in listed}})
    return dataclasses.replace(
        sw.run_of(sw.stored(req)), code_logins=("ana",), _person_keys=frozenset({"pk-1"})
    )


async def _speaker_selection(client: _SettingsRecorder) -> None:
    """A speaker run's read of a namespace's selection and of the labels its preview
    showed, read once with no block open: the run keeps it for whichever step reads it
    first (`speaker.rewrite` reads it outside any block), and the judgement of the
    decisions, the version purge and the census decide by what it kept."""
    uri = "zoom://acme/meetings/planning"
    run = _speaker_run(uri)
    assert list(await run.selection(sw.NS)) == [uri]
    assert await run.shown(sw.NS) == {}
    assert len(client.sent) == 1, client.sent


async def _speaker_quoting_below(client: _SettingsRecorder) -> None:
    """The judgement `speaker.purge_versions` runs before it purges every row of an
    address: the selection and the labels the preview showed, which judge a turn below a
    head, the served decision edge citing a version of it, the map of that version, where
    the person speaks, and the decision's row. What it answers is purged for good."""
    uri = "zoom://acme/meetings/planning"
    said = sw.meeting(uri, [("Ana Ruiz", sw.SHIP)], revision=1)
    edge = sw.mined_edge(sw.decision("k1", uri), sw.NS, uri, 1, 1)
    answers = {
        "FROM loom.decision_sources": [decision_sources._row(edge, 1) | {"changed_at": sw.WHEN}],
        "FROM loom.discussion_turns": [
            dict(discussion_turns.turn_row(said.row, said.turn_map, version=1))
        ],
    }
    read: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        await speaker_saga._purge_quoting_below(_speaker_run(), sw.NS, {uri: None})
    # The preview record the selection and the labels shown come from, the edge, the map
    # it cites, then the row of the decision quoting her there.
    assert "loom.speaker_erasure_items" in read[0], read
    assert ["loom.decision_sources" in r for r in read[1:]] == [True, False, False], read
    assert "loom.discussion_turns" in read[2], read


async def _speaker_recorded_decisions(client: _SettingsRecorder) -> None:
    """`speaker.decisions` in one namespace: the selection, which lists one document, its
    page loaded live, then deleted, where it has no head either, and the edges citing any
    version of it; the decisions mined late from a document the saga recorded, and those
    read back from the changes the person authored. The step records and purges what they
    answer."""
    uri = "zoom://acme/meetings/planning"
    document = [{"namespace": sw.NS, "key": uri, "value": '{"rev": 3}'}]
    read: list[str] = []
    answers = {
        # The saga's record of the document; the preview record holds nothing.
        "FROM loom.speaker_erasure_items": lambda p: document if p["kind"] == "document" else [],
        "FROM loom.code_pr_history": [{"pr_number": 7}],
    }
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(person_rows, "citation_repositories", lambda org: {sw.NS: "acme/app"})
        await speaker_saga._record_decisions(_speaker_run(uri), sw.NS)
    # The selection first, then the listed page's two loads, the edges citing the document
    # with no head, the late edges, the changes the person authored and the edges reading
    # them back.
    assert "loom.speaker_erasure_items" in read[0], read
    assert sum("FROM loom.documents" in r for r in read) == 2, read
    assert sum("FROM loom.decision_sources" in r for r in read) == 3, read
    assert any("loom.code_pr_history" in r for r in read), read


async def _speaker_gone_judgement(client: _SettingsRecorder) -> None:
    """`speaker.rewrite`'s judgement of a listed document that has no head: the passages
    its preview showed there, their runs, and every stored copy of the address, of which
    one still holds a run of her turn. The step records what it answers, `erased` here
    (every row of the address purged), else `already_removed`."""
    uri = "zoom://acme/meetings/planning"
    record = {
        PREVIEW_DOC: {"turns": [{"hash": "t1", "id": "p1"}]},
        PREVIEW_RUNS: runs_record(sw.ORG, {"t1": sw.SHIP}),
    }
    answers = {
        "FROM loom.speaker_erasure_items": lambda p: [
            {"key": uri, "value": dumps(record[p["kind"]])}
        ],
        "FROM loom.documents": [{"source_uri": uri, "kept": sw.SHIP, "cut": 0}],
    }
    read: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        held = await speaker_saga._copies_holding(_speaker_run(uri), sw.NS, {uri: None})
    assert held == {uri}
    # The preview record's passages and their runs, then the address's stored copies.
    assert ["loom.speaker_erasure_items" in r for r in read] == [True, True, False], read


async def _speaker_held_addresses(client: _SettingsRecorder) -> None:
    """The saga's read of the addresses of a page it holds: the items it listed `held`,
    then the wait rows of the erasure at those addresses, read at sequential consistency
    for the run's org, the page's namespace and the erasure. An address both name is left
    by `speaker.purge_versions` and the census to the release of its hold; a listed one no
    wait row names is among the page's unheld."""
    uri = "zoom://acme/meetings/planning"
    waiting = {"erasure_id": sw.ERASURE_ID, "source_uri": uri, "state": "waiting"}
    bound = {"org": sw.ORG, "ns": sw.NS, "eid": sw.ERASURE_ID, "uris": [uri]}

    def of_the_run(rows: Rows) -> Callable[[dict[str, Any]], Rows]:
        """`rows` for a statement bound to the run's org, the page's namespace, the
        erasure and the listed address; no row for any other."""
        return lambda p: rows if all(p.get(k) == v for k, v in bound.items()) else []

    for rows, unheld in (([waiting], []), ([], [uri])):
        answers: dict[str, Rows | Callable[[dict[str, Any]], Rows]] = {
            "FROM loom.speaker_erasure_items": [{"key": uri, "value": ""}],
            "FROM loom.erasure_hold_waits": of_the_run(rows),
        }
        read: list[str] = []
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(client, "query_all", _answering(client, answers, read))
            assert await speaker_saga._unheld(_speaker_run(uri), sw.NS, {uri: {}}) == unheld
        # The items listed `held`, then the wait rows at those addresses.
        assert ["loom.speaker_erasure_items" in r for r in read] == [True, False], read
        assert "FROM loom.erasure_hold_waits" in read[1], read
        sequential = [s.get("select_sequential_consistency") for _sql, s in client.sent[-2:]]
        assert sequential == [1, 1], client.sent[-2:]


async def _speaker_preview_copy(client: _SettingsRecorder) -> None:
    """`speaker.suppress`'s copy of the preview record under the erasure's id: the
    record's marker, young enough to copy, then each kind of its rows a page at a time, a
    short page ending the kind. Every step erases by the copy: a listed document it misses
    leaves the selection."""
    uri = "zoom://acme/meetings/planning"
    marker = dumps({"at": naive_utc_now().isoformat()})
    rows = {
        PREVIEW_NAMESPACE: [{"namespace": sw.NS, "key": "", "value": marker}],
        PREVIEW_DOC: [{"namespace": sw.NS, "key": uri, "value": dumps({"matched": []})}],
    }
    answers = {"FROM loom.speaker_erasure_items": lambda p: rows.get(p["kind"], [])}
    read: list[str] = []
    copied: list[Item] = []

    async def record(items: Sequence[Item]) -> None:
        copied.extend(items)

    run = sw.run_of(sw.stored(sw.request(preview_id=sw.PREVIEW_ID)))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(run, "record", record)
        await speaker_saga._copy_preview(run)
    # The document, then the namespace's marker, last.
    assert [(kind, key) for kind, _ns, key, _v in copied] == [
        (PREVIEW_DOC, uri),
        (PREVIEW_NAMESPACE, ""),
    ]
    # The saga's person row and the record's (none, so no added row is read), the marker,
    # then a page of each kind of row.
    assert len(read) == 2 + 1 + len(PREVIEW_ROWS), read


async def _speaker_preview_held(client: _SettingsRecorder) -> None:
    """Whether a stored speaker scope's saga can still erase by its preview record, for a
    namespace whose record is past its TTL and whose copy the saga holds: the record's
    marker, then the copy's. A saga answered lost is listed for re-issue, and its
    `speaker.suppress` fails `preview_stale`."""
    copy = [{"namespace": sw.NS, "key": "", "value": "{}"}]
    answers = {
        "FROM loom.speaker_erasure_items": lambda p: copy if p["id"] == sw.ERASURE_ID else []
    }
    read: list[str] = []
    scope = sw.stored(sw.request(preview_id=sw.PREVIEW_ID))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        assert not await speaker_saga.preview_lost(sw.ORG, sw.ERASURE_ID, scope)
    assert len(read) == 2, read


async def _speaker_prepare_record(client: _SettingsRecorder) -> None:
    """A confirmation's read of one namespace's preview record: its marker, young enough to
    confirm, then the documents it listed, which the confirmation judges and erases."""
    uri = "zoom://acme/meetings/planning"
    marker = dumps({"at": naive_utc_now().isoformat()})
    rows = {
        PREVIEW_NAMESPACE: [{"namespace": sw.NS, "key": "", "value": marker}],
        PREVIEW_DOC: [{"namespace": sw.NS, "key": uri, "value": dumps({"matched": []})}],
    }
    answers = {"FROM loom.speaker_erasure_items": lambda p: rows.get(p["kind"], [])}
    read: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        record = await speaker_items.read_preview(sw.ORG, sw.PREVIEW_ID, sw.NS, ch=client)  # type: ignore[arg-type]
    assert record == {uri: {"matched": []}}
    assert len(read) == 2, read


async def _speaker_upstream_keys(client: _SettingsRecorder) -> None:
    """A person erasure preview's read of the person keys that the person's upstream ids
    name in each searched source's identity stream: the confirmation stores them and clears
    them from the decisions it reaches, and its census counts by the same keys."""

    async def kinds(org: str, namespace: str) -> dict[str, Any]:
        return {"employee": SimpleNamespace(person=True)}

    srcs = SimpleNamespace(active=[SimpleNamespace(namespace="docs", kind="slack", name="chat")])
    ids = SimpleNamespace(chat=(SimpleNamespace(kind="slack", id="u01"),), items=())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(person_identity, "load_entity_kinds", kinds)
        await speaker_preview._upstream_keys("acme", srcs, ids, {"docs"})  # type: ignore[arg-type]
    assert any("FROM loom.entity_records FINAL" in sql for sql, _ in client.sent)


async def _speaker_people_fields(client: _SettingsRecorder) -> None:
    """The speaker erasure's read of the decisions whose people fields hold the person's
    keys: each namespace's keys a page at a time, for an org-wide confirmation the
    namespaces holding a decision record, and the read of which of them a read serves,
    which decides whether the confirmation may delete them, then their judgement."""
    key = ("docs", "notes", "-", "-", "decision-3")
    real_holding, real_served = decision_purge_store.keys_holding, speaker_decisions.served_keys
    served: list[list[Any]] = []

    # The first page answers one decision after sending its statement, so the reads after
    # it run too.
    async def keys_holding(*a: Any, after: Any, **kw: Any) -> list[Any]:
        await real_holding(*a, after=after, **kw)
        return [key] if after is None else []

    async def served_keys(org: str, keys: Any) -> set[Any]:
        served.append(list(keys))
        return await real_served(org, keys)

    async def values(*_a: Any, **_kw: Any) -> dict[str, str]:
        return {}

    async def record(*_a: Any, **_kw: Any) -> None:
        return None

    person = HashedPerson("acme", frozenset(), frozenset(), frozenset())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(decision_purge_store, "keys_holding", keys_holding)
        patch.setattr(speaker_decisions, "served_keys", served_keys)
        for reach in ("scope", "org"):
            run = SimpleNamespace(
                org="acme",
                scope=SimpleNamespace(namespaces=("docs",), decisions_reach=reach),
                namespaces=("docs",),
                person=person,
                values=values,
                record=record,
            )
            await speaker_saga._record_holding(run, frozenset({"pk-1"}))  # type: ignore[arg-type]
    assert served == [[key], [key]]
    for sql in (
        "SELECT DISTINCT memory_key, identity_agent",
        "SELECT DISTINCT namespace FROM loom.memory_records",
    ):
        assert any(sent.startswith(sql) for sent, _ in client.sent), sql


async def _speaker_kept_decisions(client: _SettingsRecorder) -> None:
    """The reads that decide what a person erasure changes on a decision it keeps: the
    stored records it judges by, the records it rewrites, the active record and the edges
    a version stamp left, the memory ids of the scrubbed memory versions and the version
    each redacts, the proposals still stored, and the live rows holding the person's
    people tags and their heads."""
    key = ("docs", "notes", "-", "-", "decision-2")
    rid = "00000000-0000-0000-0000-0000000000a1"
    real_ids, real_heads = decision_purge_store.version_ids, decision_purge_store.tagged_heads

    async def stamp(*_a: Any, **_kw: Any) -> int:
        return 0

    # Each read sends its statement, then answers a row, so the reads after it run too.
    async def version_ids(*a: Any, **kw: Any) -> dict[Any, str]:
        await real_ids(*a, **kw)
        return {(key, 3): "00000000-0000-0000-0000-0000000000b2"}

    async def tagged_heads(*a: Any, **kw: Any) -> list[Any]:
        await real_heads(*a, **kw)
        return [("acme", *key)]

    async def redact_version(*_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace(refused_head=False)

    person = HashedPerson("acme", frozenset(), frozenset(), frozenset())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(speaker_decisions.store, "stamp_versions", stamp)
        patch.setattr(decision_purge_store, "version_ids", version_ids)
        patch.setattr(decision_purge_store, "tagged_heads", tagged_heads)
        patch.setattr(curation, "redact_version", redact_version)
        await speaker_decisions.judge_keys(
            "acme",
            [key],
            speaker_decisions.quoted_in({}),
            person_keys=("pk-1",),
            needles=person.needles,
        )
        await speaker_decisions.restamp_kept("acme", key, {rid}, person_keys=("pk-1",))
        await speaker_decisions.scrub_versions("acme", key, {rid: (3,)}, redacted_by="erasure")
        await speaker_decisions.delete_proposals("acme", key, ["p1"])
        await speaker_decisions.clear_people("acme", key, ("pk-1",))
    for sql in (
        "SELECT DISTINCT memory_key, identity_agent, user_id, session_id FROM loom.memory_records",
        "SELECT toString(record_id) AS rid",
        "SELECT DISTINCT namespace, agent, user_id, session_id, memory_key, version",
        "SELECT org, toString(memory_id) AS memory_id, namespace",
        "SELECT count() AS n FROM loom.decision_proposals",
        "SELECT agent, user_id, session_id, memory_key FROM loom.memory FINAL",
        "SELECT memory_id, org, namespace, agent, user_id, session_id, memory_key",
    ):
        assert any(sent.startswith(sql) for sent, _ in client.sent), sql


async def _speaker_release(client: _SettingsRecorder) -> None:
    """The speaker runner of a released hold, which reports a document erased."""
    doc = "doc://acme/meetings/planning"

    async def entry(org: str, namespace: str, entry_id: str) -> SimpleNamespace:
        return SimpleNamespace()

    rows = [{"source_uri": doc, "suppression_entry": "entry-1"}]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(speaker_entries, "entry", entry)
        await speaker_saga.erase_released("acme", "docs", [doc], erasure_id="e-1", rows=rows)


async def _speaker_derived_release(client: _SettingsRecorder) -> None:
    """The release runners of a person erasure's held derived documents, which read the
    holds and the rows a release deletes: the whole document, or its quoting revisions."""
    doc = "doc://acme/notes"
    rows = [{"source_uri": doc, "decision_keys": ["revision:1"]}]
    await speaker_derived.release_scrub("acme", "docs", [doc], erasure_id="e-1", rows=rows)
    await speaker_derived.release_erase("acme", "docs", [doc], erasure_id="e-1", rows=rows)


async def _speaker_derived_step(client: _SettingsRecorder) -> None:
    """`speaker.derived` over one recorded memory built from a listed document: the
    record's pages, the source's selection, runs and loads, the row's head and its stored
    versions; then the recorded erase, whose judged head a write moved (the head read and
    the version above it), judged again and kept, and the counts. The step erases, scrubs
    and keeps by what they answer."""
    uri = "zoom://acme/meetings/planning"
    key = derived_rows.memory_key_text("memory", (sw.NS, "bot", "-", "-", "notes/ship"))
    sources = [[sw.NS, uri]]
    derived = {"kind": "memory", "namespace": sw.NS, "sources": sources}
    record = {
        PREVIEW_DERIVED: {"key": key, "value": dumps(derived)},
        PREVIEW_DOC: {"key": uri, "value": dumps({"matched": ["h1"]})},
        PREVIEW_RUNS: {"key": uri, "value": dumps({"runs": ["r1"]})},
        speaker_derived.ITEM: {
            "key": key,
            "value": dumps({**derived, "action": "erase", "head": 1}),
        },
    }

    def items(p: dict[str, Any]) -> Rows:
        found = record.get(p["kind"])
        # The judged rows a page reads; none judged yet when read by key.
        if found is None or (p["kind"] == speaker_derived.ITEM and "keys" in p):
            return []
        return [{"namespace": sw.NS, **found}]

    head = {
        **dict(
            zip(
                ("namespace", "agent", "user_id", "session_id", "memory_key"),
                (sw.NS, "bot", "-", "-", "notes/ship"),
                strict=True,
            )
        ),
        "memory_id": "m-1",
        "top": 2,
        "value": '"Kept for later"',
        "label_set_id": 0,
        "gone": False,
        "tombstoned": False,
        "sensitivity": "",
    }
    answers = {"FROM loom.speaker_erasure_items": items, "max(version) AS top": [head]}
    read: list[str] = []
    one = client.query_one

    async def head_read(sql: str, *args: Any, **kw: Any) -> dict[str, Any] | None:
        # The erase's head read by key finds no row at the judged version.
        row = await one(sql, *args, **kw)
        return None if "memory_key = {key:String}" in sql else row

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(client, "query_one", head_read)
        assert await speaker_derived.step(_speaker_run()) == 1
    assert sum("max(version) AS top" in r for r in read) == 2, read
    assert any("HAVING max(redacted_at IS NOT NULL) = 0" in r for r in read), read


async def _speaker_outside_judgement(client: _SettingsRecorder) -> None:
    """`speaker.decisions`' judgement of the copies left outside a reach: a decision of the
    preview record, on its listed source's runs; one an earlier erasure left that the reach
    holds; and one the confirmation leaves, naming the person, its texts and its sources'
    runs read to record it. Then the copies the step counts for its receipt, those it
    marks once purged, and those a replay writes again. The step purges, keeps, records
    and marks by what they answer."""
    uri = "zoom://acme/meetings/planning"
    here = key_text((sw.NS, "extractor", "-", "-", "k1"))
    there = key_text(("ops", "extractor", "-", "-", "k2"))
    earlier = "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4"  # the erasure that left `there`
    items = {
        PREVIEW_DERIVED: (sw.NS, here, {"kind": "decision", "source_keys": [uri]}),
        PREVIEW_DOC: (sw.NS, uri, {"matched": ["h1"]}),
        PREVIEW_RUNS: (sw.NS, uri, {"runs": ["r1"]}),
        speaker_outside.LEFT: ("ops", there, {"kind": "decision", "basis": "names", "version": 1}),
        speaker_outside.JUDGED: (
            "ops",
            outside_rows.judged_item_key(there, earlier),
            {"kind": "decision"},
        ),
    }

    def item(p: dict[str, Any]) -> Rows:
        if (found := items.get(p["kind"])) is None:
            return []
        ns, key, value = found
        return [{"namespace": ns, "key": key, "value": dumps(value)}]

    held = {
        "namespace": "ops",
        "row_key": there,
        "erasure_id": earlier,
        "kind": "decision",
        "basis": "quotes",
        "label_set_id": 0,
        "per_item": 0,
        "mirror_line": "",
        "person_sha256": [],
        "runs_sha256": [],
        "recorded_at": sw.WHEN,
        "removed_by": "",
    }
    answers = {"FROM loom.speaker_erasure_items": item, "FROM loom.speaker_outside_rows": [held]}
    found = dataclasses.replace(sw.decision("k2", uri, ns="ops", naming=True), sources=(uri,))
    run = _speaker_run()
    read: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        await speaker_outside.judge_decisions(run, [(sw.NS, found)], lambda: speaker_saga.Runs(run))
        await speaker_outside.note_recorded(run, "speaker.decisions", ("decision",))
        await speaker_outside.mark(run, ("decision",))
        await speaker_outside.restore(run, ("decision",))
    # The copies earlier erasures left, then the row the mark reads; the record's source
    # and the left decision's, loaded live then deleted, once each.
    assert sum("FROM loom.speaker_outside_rows" in r for r in read) == 2, read
    assert sum("FROM loom.documents" in r for r in read) == 4, read
    assert run.detail["outside_recorded"] == {"speaker.decisions": 1}


def _gated_scope() -> SpeakerScope:
    """A confirmation's scope of the preview `sw.PREVIEW_ID` that includes a mirror line."""
    mirrors = {"acl-0123456789abcdef01234567": "include"}
    req = sw.request(preview_id=sw.PREVIEW_ID, namespaces=["docs"], mirrors=mirrors)
    return parse_speaker_scope(json.dumps(req))


async def _speaker_derived_gate(client: _SettingsRecorder) -> None:
    """The confirmation gate's read of whether a preview record holds a derived row: a
    short answer lets a replica without `speaker.derived` run the saga."""
    assert not await speaker_derived.holds_derived("acme", _gated_scope())


async def _speaker_per_item_gate(client: _SettingsRecorder) -> None:
    """The confirmation gate's reads of whether a preview record holds a per-item derived
    row or a copy of the person's behind a mirror line: a short answer lets a replica that
    keeps a row built from a copy run the saga."""
    assert not await speaker_derived.holds_per_item("acme", _gated_scope())


async def _person_export_per_item_added(client: _SettingsRecorder) -> None:
    """The person export's read of which added rows the preview recorded as a per-item
    derived row, which it leaves out when the request admits no per-item row: a short
    answer serves one."""
    rows = [("ops", "upload://ops/notes", {"kind": "document"})]
    assert await speaker_added.recorded_per_item("acme", sw.PREVIEW_ID, rows) == set()


async def _speaker_added_step(client: _SettingsRecorder) -> None:
    """`speaker.added` over a kept memory and document its requester added from the
    identifier search: the saga's copy of the record and the outcomes recorded, the
    document's head and holds, the memory's versions to redact once its head is
    tombstoned, and the counts. The step erases and records by what they answer."""
    memory_id = "11111111-1111-4111-8111-111111111111"
    memory = {"kind": "memory", "label": "erased_whole", "mkey": ["agent", "-", "-", "fact"]}
    added = [
        {"namespace": "ops", "key": memory_id, "value": dumps({**memory, "memory_id": memory_id})},
        {
            "namespace": "ops",
            "key": "upload://ops/notes",
            "value": dumps({"kind": "document", "label": "erased_whole"}),
        },
    ]
    answers = {
        "FROM loom.speaker_erasure_items": lambda p: added if p["kind"] == PREVIEW_ADDED else []
    }
    read: list[str] = []

    async def tombstone_id(org: str, key: Any, **_: Any) -> bool:
        return False

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", _answering(client, answers, read))
        patch.setattr(derived_erasure, "tombstone_id", tombstone_id)
        assert await speaker_added.step(_speaker_run()) == 0
    assert any(derived_rows._UNREDACTED_BY_IDS == r for r in read), read


async def _label_reached_release(client: _SettingsRecorder) -> None:
    """The release runner of a label namespace erasure's held document, which reads the
    holds and the versions a release deletes, then runs the document steps (the clustered
    copies' lease taken)."""
    doc = "doc://acme/notes"
    rows = [{"source_uri": doc, "decision_keys": label_reach.version_keys([1])}]

    @asynccontextmanager
    async def lease(org: str, ns: str, *, wait_s: float = 0.0) -> AsyncIterator[bool]:
        yield True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(vector_ivf_maintenance, "clusters_lease", lease)
        await label_reach.release_reached(
            "acme", "team~derived", [doc], erasure_id="e-1", rows=rows
        )
    assert any("loom.documents" in sql for sql, _ in client.sent)


async def _hold_release_residue(client: _SettingsRecorder) -> None:
    """The count of a released document's rows that the release runner reads before
    reporting it erased."""
    doc_filter = include(chunks, [("docs", "doc://a")], [1], [11], [])
    assert doc_filter is not None
    keys = ReleaseKeys(doc_filter, versions={11: "doc://a"})
    await census.document_residue("acme", "namespace", "docs", keys, ch=client)  # type: ignore[arg-type]


async def _erasable_pages(client: _SettingsRecorder) -> None:
    """The pages of a held namespace's unheld documents, which an erasure beside a legal
    hold deletes under include filters: the read of the first page, which lists none."""
    pages = steps_held.erasable_pages(
        "acme",
        "user_id",
        "ada",
        HeldScope(namespaces=("legal",)),
        user_id="ada",
        spellings=["ada"],
        ch=client,  # type: ignore[arg-type]
    )
    assert [page async for page in pages] == []


async def _held_originals(client: _SettingsRecorder) -> None:
    """A document purge's hold read: the count of the namespace's active holds, sent and
    then answered as one hold, and the originals the stored versions of its held
    documents name. Both statements read at sequential consistency."""

    async def one_hold(org: str, namespace: str, *, ch: Any = None) -> int:
        await _active_count(org, namespace, ch=ch)
        return 1

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legal_holds, "active_count", one_hold)
        await legal_holds.held_originals("acme", "docs", ["a" * 64], ch=client)  # type: ignore[arg-type]
    count, originals = (sql for sql, _ in client.sent)
    assert "count() AS n FROM loom.legal_holds" in count
    assert "arrayJoin([blob_path, artifact_sha256])" in originals
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _held_originals_under_postgres(client: _SettingsRecorder) -> None:
    """A document purge's hold read under the Postgres authority, for a hash the originals
    statement leaves: after the count and the originals, the namespace's hold rows, sent
    and then answered as one hold on a source, and the addresses whose stored versions
    name the hash, sent and then answered as one address, whose head committed in
    Postgres the hold may cover. All four statements read at sequential consistency."""
    addresses_naming = legal_holds.addresses_naming

    async def one_hold(org: str, namespace: str, *, ch: Any = None) -> int:
        await _active_count(org, namespace, ch=ch)
        return 1

    async def hold_on_a_source(org: str, namespace: str, *, ch: Any = None) -> list[dict[str, Any]]:
        await _active_rows(org, namespace, ch=ch)
        at, by = datetime(2026, 12, 3, 9, 30), "human:ana@acme.com"
        row = {"org": org, "namespace": namespace, "hold_no": 1, "state": "active"}
        row |= {"reason": "M", "targets": [("source", "plans", "")], "version": 1}
        row |= {"placed_by": by, "placed_at": at, "updated_by": by, "updated_at": at}
        return [row | {"released_by": "", "released_at": None, "erased_at": None}]

    async def one_address(
        org: str, namespace: str, shas: list[str], *, ch: Any = None
    ) -> dict[str, list[str]]:
        await addresses_naming(org, namespace, shas, ch=ch)
        return {"doc://a": list(shas)}

    async def no_head(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legal_holds.pg, "enabled", lambda: True)
        patch.setattr(legal_holds, "active_count", one_hold)
        patch.setattr(legal_holds, "addresses_naming", one_address)
        patch.setattr(legal_holds.pg_documents, "heads", no_head)
        patch.setattr(legal_holds, "active_rows", hold_on_a_source)
        await legal_holds.held_originals("acme", "docs", ["a" * 64], ch=client)  # type: ignore[arg-type]
    count, originals, holds, addresses = (sql for sql, _ in client.sent)
    assert "count() AS n FROM loom.legal_holds" in count
    assert "arrayJoin([blob_path, artifact_sha256])" in originals
    assert holds.startswith("SELECT org, namespace, hold_no, state, reason, targets")
    assert addresses.startswith("SELECT source_uri, groupUniqArray(sha) AS shas")
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


def _sequential(
    drive: Callable[[_SettingsRecorder], Awaitable[Any]],
) -> Callable[[_SettingsRecorder], Awaitable[None]]:
    """`drive`, each of whose statements reads at sequential consistency."""

    async def driven(client: _SettingsRecorder) -> None:
        await drive(client)
        assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)

    return driven


async def _retired_purge_candidates(client: _SettingsRecorder) -> None:
    """The documents a retired-version purge may purge, with hold parameters and
    without: one statement each at sequential consistency."""
    for holds in (held_params("org-a", ["a"], owners={}), None):
        await retired_purge.purgeable_documents(
            client,  # type: ignore[arg-type]
            "org-a",
            "a",
            ["doc://made-up/one"],
            deleted_before=datetime(2026, 1, 1),
            written_before=1,
            holds=holds,
        )
    assert len(client.sent) == 2
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _tombstone_purge_page(client: _SettingsRecorder) -> None:
    """A page of the old-tombstone purge, with hold parameters and without: one
    statement each at sequential consistency, and the purge of the page's keys is
    called outside both scopes."""
    scopes: list[tuple[bool, bool]] = []

    async def purge(*_: Any) -> int:
        scopes.append((ch.sequential_reads_active(), ch.decision_reads_var.get()))
        return 0

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(document_purge, "purge_tombstones", purge)
        for holds in (held_params("org-a", ["a"], owners={}), None):
            page = await document_purge.purge_page(
                "org-a",
                "loom.document_parses",
                None,
                holds=holds,
                ch=client,  # type: ignore[arg-type]
            )
            assert page == (None, 0)
    assert scopes == [(False, False), (False, False)]
    assert len(client.sent) == 2
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _purge_hold_check(client: _SettingsRecorder) -> None:
    """A document purge's hold check beside a hold that names a source: the head tags
    of the batch's addresses, one statement at sequential consistency."""
    record = Removal(
        removal_id="r1",
        kind="privacy",
        cause="source_removed",
        state="removed",
        source_name="",
        item_type="",
        item_time=None,
        hold_ids=(),
        pass_id="p",
        source_uri="doc://made-up/one",
    )

    async def a_hold_on_a_source(org: str, namespace: str) -> HeldSet:
        return HeldSet({"plans": (1,)}, {})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(removals_app.legal_holds, "held_set", a_hold_on_a_source)
        assert await removals_app._defer_held("org-a", "a", [record], "p", []) == ([record], 0)
    assert len(client.sent) == 1
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _hold_reads_of_a_deleting_path(client: _SettingsRecorder) -> None:
    """The reads of a namespace's legal holds a deleting path asks before it deletes or
    keeps (`server.knowledge.store.legal_holds`), whoever calls them: the ten statements
    labelled below. The registry rows are read from ClickHouse here, as under the
    ClickHouse authority."""
    mirror = "acl-0123456789abcdef01234567"
    record = client.query_all

    async def one_held_namespace(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return [{"namespace": "team"}] if sql.startswith("SELECT DISTINCT namespace") else rows

    await _active_rows("org-a", mirror, ch=client)  # type: ignore[arg-type]
    await legal_holds.source_tags_of("org-a", "team", ["doc://a"], ch=client)  # type: ignore[arg-type]
    await _active_count("org-a", "team", ch=client)  # type: ignore[arg-type]
    await _active_namespaces("org-a", [mirror], ch=client)  # type: ignore[arg-type]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", one_held_namespace)
        held = await _active_namespaces("org-a", None, ch=client)  # type: ignore[arg-type]
        assert held == {"team", "team~derived"}
    await _waiting_erasure_of("org-a", ["team"], ["doc://a"], ch=client)  # type: ignore[arg-type]
    await legal_holds.held_params_of("org-a", [mirror], ch=client)  # type: ignore[arg-type]
    assert len(client.sent) == 10
    # The consistency each statement asks for itself, in the order sent.
    assert [sent.get("select_sequential_consistency") for _, sent in client.sent] == [
        None,  # active_rows: the mirror's registry row
        None,  # active_rows: the hold rows
        None,  # source_tags_of
        None,  # active_count
        None,  # active_namespaces of a mirror: its registry row
        None,  # active_namespaces of a mirror: the namespaces with a hold
        None,  # active_namespaces of the org: the namespaces with a hold
        None,  # active_namespaces of the org: their mirrors
        1,  # waiting_erasure_of
        None,  # held_params_of: the mirror's registry row
    ]


def _hold_on_a_source(namespace: str, source: str) -> dict[str, Any]:
    """The row of one active hold of `namespace` in `org-a` that names `source`."""
    at = datetime(2026, 1, 1)
    return {
        "org": "org-a",
        "namespace": namespace,
        "hold_no": 1,
        "state": "active",
        "reason": "",
        "targets": [("source", source, "")],
        "placed_by": "",
        "placed_at": at,
        "updated_by": "",
        "updated_at": at,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": 1,
    }


async def _tombstone_hold_check(client: _SettingsRecorder) -> None:
    """The read under every write of a tombstone (`documents._refuse_held`), which calls
    the store's reads itself: the namespace's active holds, sent and then answered as one
    hold that names a source, and the head tags of the address written. Both statements
    read at sequential consistency."""
    hold = _hold_on_a_source("team", "api")

    async def one_hold(org: str, namespace: str, *, ch: Any = None) -> list[dict[str, Any]]:
        await _active_rows(org, namespace, ch=ch)
        return [hold]

    row = {"org": "org-a", "namespace": "team", "source_uri": "doc://a", "tags": []}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legal_holds, "active_rows", one_hold)
        await documents._refuse_held([row])  # type: ignore[list-item]
    assert len(client.sent) == 2
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _held_documents_by_address(client: _SettingsRecorder) -> None:
    """The read by address a source's pass asks beside a batch it rewrites or purges (the
    app's `legal_holds.held_documents`): the namespace's active holds, sent and then
    answered as one hold that names a source, and the head tags of the addresses asked.
    Both statements read at sequential consistency."""
    hold = _hold_on_a_source("a", "plans")

    async def one_hold(org: str, namespace: str, *, ch: Any = None) -> list[dict[str, Any]]:
        await _active_rows(org, namespace, ch=ch)
        return [hold]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(legal_holds, "active_rows", one_hold)
        assert await legal_holds_app.held_documents("org-a", "a", ["doc://made-up/one"]) == {}
    holds, tags = (sql for sql, _ in client.sent)
    assert holds.startswith("SELECT org, namespace, hold_no, state, reason, targets")
    assert tags.startswith("SELECT source_uri, arrayFilter(x -> startsWith(x, 'source:')")
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _list_ties(client: _SettingsRecorder) -> None:
    """A list's verified ties, which decide whether a bot answers under a group's audience:
    the persons' accounts and the verified aliases at their addresses, the admission of an
    alias found, then the other verified emails of a handle found that was not asked."""
    record = client.query_all
    # ada's account, and bob's alias at the other address asked.
    keys = ("tie_key", "owner_email", "contact_email", "alias")
    listed = [
        ("ada@example.com", "ada", "ada@example.com", 0),
        ("bo@chat.example", "bob", "bo@chat.example", 1),
    ]
    found = iter([[dict(zip(keys, row, strict=True)) for row in listed]])

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return next(found, rows)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        await aliases.verified_ties("acme", ["ada@example.com", "bo@chat.example"], ch=client)
    assert len(client.sent) == 3


async def _alias_holders(client: _SettingsRecorder) -> None:
    """The persons a list of addresses, and the addresses granted on a namespace, name as
    verified aliases, which fold the grants a reconciler reads before it grants again
    (`grants.resolve`): the verified aliases at the addresses, then the admission of an
    alias found."""
    record = client.query_all
    keys = ("tie_key", "owner_email", "contact_email", "alias")
    found = iter([[dict(zip(keys, ("bo@chat.example", "bob", "bo@chat.example", 1), strict=True))]])

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        return next(found, rows)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        await aliases.alias_holders(
            "acme", ["ada@example.com", "bo@chat.example"], granted_on=["docs"], ch=client
        )
    assert len(client.sent) == 2


async def _alias_removal_reread(client: _SettingsRecorder) -> None:
    """A retirement page's re-read of the directory aliases it picked, which keeps one
    changed since the pick, under the org's alias lease, stood in."""
    picked = alias_rows.AliasRow(
        "acme", "ada", "ada2@example.com", alias_rows.DIRECTORY, "verified", "", None, 1
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(alias_rows.leases, "cluster_lease", _held)
        await alias_rows.remove_unchanged("acme", [picked])
    assert len(client.sent) == 1


async def _org_deletion_count(client: _SettingsRecorder) -> None:
    """The count that closes an org's deletion once it reads zero."""
    record = Deletion(org="acme", stop_from=datetime(2026, 1, 1), d_s=0.0, step=org_delete.COUNT)

    async def saved(_record: Deletion) -> None:
        return None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(org_delete.org_admins, "local", lambda: True)
        patch.setattr(org_delete.store, "save", saved)
        await org_delete._count(org_delete._Pass([record], 60, record.stop_from))
    assert record.step == org_delete.CLOSE


async def _catalog_walk(client: _SettingsRecorder) -> None:
    """The walk of a held namespace's catalog, which a namespace erasure's step and its
    census read beside a legal hold: one page of one original with no bytes row, so the
    walk also reads the namespace's holds and the originals the held heads name."""
    sha = "a" * 64

    async def page(org: str, namespace: str, after: str, limit: int, root: str) -> list[Any]:
        return [] if after else [steps_pg.CatalogRow(sha, "", False, datetime(2026, 1, 1))]

    async def no_bytes_row(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        client._record(sql, settings)
        return [{"sha": sha}] if sql == steps_memory._NO_BYTES_ROW else []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(steps_pg, "catalog_page", page)
        patch.setattr(client, "query_all", no_bytes_row)
        walked = [
            rows
            async for _, rows in steps_memory.catalog_rows_without_bytes(
                "acme",
                ["held"],
                ch=client,  # type: ignore[arg-type]
            )
        ]
    assert [[row.sha for row in rows] for rows in walked] == [[sha]]
    assert len(client.sent) == 3  # the bytes rows, the holds, the held heads' originals


async def _byte_step(client: _SettingsRecorder) -> None:
    """The byte step of a user's erasure with no bucket and one original of the user's
    own: the read of the user's originals, the batch's re-read, the bucket count and the
    count before each of its three mutations, which decide the originals and the rows
    deleted. Each count reads 0, so no mutation is sent."""
    own = {"namespace": "docs", "sha": "a" * 64}

    async def own_original(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        client._record(sql, settings)
        return [own] if "FROM loom.blob_uploads" in sql else []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: False)
        patch.setattr(steps_memory.settings, "document_s3_bucket", "")
        patch.setattr(client, "query_all", own_original)
        await steps_memory.erase_blobs_by_user(
            "acme",
            "ana",
            ch=client,  # type: ignore[arg-type]
        )
    assert len(client.sent) == 6


async def _own_uploaded_originals(client: _SettingsRecorder) -> None:
    """Under the Postgres authority, the read of which originals of the user's upload
    records are still the user's alone, which decides the catalog rows deleted again: one
    batch, with nothing owed to another writer in Postgres."""
    own = ("docs", "a" * 64)

    async def uploaded_by(org: str, user_id: str) -> list[tuple[str, str]]:
        return [own]

    async def none_owed(org: str, user_id: str, pairs: list[Any]) -> set[tuple[str, str]]:
        return set()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pg, "enabled", lambda: True)
        patch.setattr(steps_pg, "uploaded_by", uploaded_by)
        patch.setattr(steps_memory, "_others_owed_originals", none_owed)
        await steps_memory.own_uploaded_originals(
            "acme",
            "ana",
            ch=client,  # type: ignore[arg-type]
        )
    assert len(client.sent) == 1
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


async def _provisioning_decision(client: _SettingsRecorder) -> None:
    """A name of a token of `acme` decided in `globex` on a cell that requires
    provisioning, as far as the link-time read, whose row refuses the token."""
    address = "ada@example.com"
    account = {"account_count": 1, "account_bytes": len(address), "accounts": [(address, 1)]}

    async def owners(sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        client._record(sql, None)
        return [{"owner": "ada", "oversized": 0}]

    async def one_row(sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        client._record(sql, None)
        return account  # the link-time read asks only whether a row came back

    async def unkept(key: tuple[Any, ...], read: Callable[[str], Awaitable[bool]]) -> bool:
        return await read(str(key[-1]))  # no memo: a kept answer sends no statement

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", owners)
        patch.setattr(client, "query_one", one_row)
        patch.setattr(scim_people, "requires_provisioning", lambda: True)
        patch.setattr(authz, "remembered", unkept)
        assert await scim_people.refuses_subject("ada", org="globex", home="acme", issued_at=0)
    assert "loom.sso_links" in client.sent[-1][0]


async def _receipt_marking(client: _SettingsRecorder) -> None:
    """The statements that decide which receipts an erasure marks before it deletes them:
    the receipt stream's start, the hours holding such receipts, each slice's insert of
    their markers and the check that finds none of them unmarked."""

    async def one(sql: str, params: Any = None, settings: Any = None, **_: Any) -> Any:
        client._record(sql, settings)  # the stream's start; no receipt unmarked
        return _Counts(applied_at=datetime(2026, 1, 1))

    async def hours(sql: str, params: Any = None, settings: Any = None, **_: Any) -> Any:
        client._record(sql, settings)
        return [_Counts(h=datetime(2026, 1, 1), n=1)]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_one", one)
        patch.setattr(client, "query_all", hours)
        await removal_markers.mark_erased(
            "loom.read_receipts",
            "org = {org:String}",
            {"org": "acme"},
            ch=client,  # type: ignore[arg-type]
        )
    assert client.sent[-2][0].startswith("INSERT INTO loom.audit_removal_markers")
    assert client.sent[-1][0].startswith("SELECT count() AS unmarked FROM loom.read_receipts")


async def _scim_deactivation(client: _SettingsRecorder) -> None:
    """The SCIM deactivation check of one address under the ClickHouse authority, whose
    row refuses the address."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(scim.pg, "enabled", lambda: False)
        assert await scim.any_deactivated(["ada@example.com"], org="acme")
    assert "loom.scim_users" in client.sent[-1][0]


async def _group_consents_covering(client: _SettingsRecorder) -> None:
    """The group consents of a person's groups and their opt-outs: read only for a person
    in some group, so the membership read answers one."""

    async def groups_of(org: str, principal: str) -> list[str]:
        return ["group:support-team"]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("server.auth.sharing.groups_of", groups_of)
        await consent.covering("acme", "ada", ["ada"], bot="helpdesk")


async def _erasure_recentre(client: _SettingsRecorder) -> None:
    """An erasure's reads of the clustered copies, as far as the clusters of the serving
    generation of `team` that hold a row of the user: the namespaces that hold one, the
    clusters a purge recorded, the `generation` row, the generation and those clusters
    (none, from the recording client)."""
    row, generation = vector_ivf_maintenance.generation_row, vector_centroids.read_generation

    @asynccontextmanager
    async def lease(org: str, ns: str, *, wait_s: float = 0.0) -> AsyncIterator[bool]:
        yield True

    async def serving(org: str, ns: str) -> tuple[int, dict[str, Any]]:
        await row(org, ns)
        return 2, {vector_ivf_maintenance.OF_MEMBERS: 2}

    async def held(*args: Any, **kw: Any) -> vector_centroids.Generation:
        await generation(*args, **kw)
        return vector_centroids.Generation(
            np.array([1], dtype=np.uint32), np.ones((1, 2), dtype=np.float32), {1: 3}
        )

    async def deleted(ns: str, model: str) -> int:
        return 0

    erased = CopyRows("user_id = {uid:String}", {"uid": "ada"})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(vector_ivf_maintenance, "clusters_lease", lease)
        patch.setattr(vector_ivf_maintenance, "generation_row", serving)
        patch.setattr(vector_centroids, "read_generation", held)
        patch.setattr(vector_centroids, "get_client", lambda: client)
        await vector_ivf_maintenance.recentre_and_delete("acme", erased, deleted)
        await vector_ivf_maintenance.recentre_and_delete(
            "acme", erased, deleted, models={"team": ["m1"]}
        )
    assert "groupUniqArray(cid)" in client.sent[-2][0]


async def _purge_record(client: _SettingsRecorder) -> None:
    """The reads of the clusters that hold a copy row a purge deletes, before and after
    the delete, which it records for their re-centre (none, from the recording client).
    Each reads with sequential consistency: a copy committed on another replica just
    before is seen."""
    where, params = "source_uri = {uri:String}", {"uri": "doc://acme/a"}

    async def delete() -> None:
        pass

    await vector_recentre.delete_recorded(
        "acme",
        "team",
        delete,
        where=where,
        params=params,
        ch=client,  # type: ignore[arg-type]
    )
    assert [sent.get("select_sequential_consistency") for _sql, sent in client.sent] == [1, 1]


async def _clustered_of(client: _SettingsRecorder) -> None:
    """The namespaces a user erasure re-centres though they may hold no row of the user:
    the builds of the org, of which `team` trains, the generations served, and of those
    the namespaces where the user wrote a document."""
    states = index_state.org_build_states

    async def building(*args: Any, **kw: Any) -> list[vi.IndexState]:
        await states(*args, **kw)
        return [
            vi.index_state(
                {"org": "acme", "namespace": "team", "method": vi.IVF, "build": vi.CLUSTERING}
            )
        ]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(index_state, "org_build_states", building)
        state = await saga_steps.vector_copy_state.cluster_state("acme")
        assert await saga_steps._clustered_of("acme", "ada", state) == ([], [])
    assert len(client.sent) == 3


async def _scim_addresses(client: _SettingsRecorder) -> None:
    """The provisioning users' addresses a mail source's personal-mailbox guard reads,
    under the ClickHouse authority."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(scim.pg, "enabled", lambda: False)
        await scim.addresses_held("acme", ["ada@example.com"])
    assert "arrayPushFront(addresses, email)" in client.sent[-1][0]


async def _restricted_rows(read: Callable[[], Awaitable[Any]]) -> None:
    """A read of the restricted or closed directory rows, which every restricted check
    stands on, with no snapshot kept: a fresh one answers with no statement."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(namespace_classification, "_cache", {})
        patch.setattr(namespace_classification, "_closed", {})
        await read()


async def _directory_rows(client: _SettingsRecorder) -> None:
    """The read of an org's namespace kinds and soft-deleted namespaces, with no snapshot
    kept: a short answer keeps a soft-deleted holder of a memory id, whose row an op
    addressed by the id alone then reads or writes."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(namespace_kinds, "_cache", {})
        assert await namespace_kinds.deleted("acme", fail_closed=True) == frozenset()


class _AddStopped(Exception):
    pass


async def _repo_add_registry_read(client: _SettingsRecorder) -> None:
    """The registry read an add of a repository makes under its claim, whose snapshot decides
    whether the repository is already indexed. The add is stopped at its next check."""

    @asynccontextmanager
    async def claim(org: str, namespace: str) -> AsyncIterator[None]:
        yield

    async def taken(org: str, namespace: str) -> bool:
        raise _AddStopped

    read = repo_registry.read_registry
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(repo_admin, "account_change", claim)
        patch.setattr(repo_admin, "_namespace_taken", taken)
        patch.setattr(repo_admin, "current_caller", lambda: ("ada", None))
        patch.setattr(repo_admin.reg, "read_registry", lambda: read(client))
        patch.setattr(repo_registry, "set_registry_repos", lambda *_: None)
        patch.setattr(repo_registry, "_LOADED_AT", repo_registry._LOADED_AT)
        patch.setattr(repo_registry.settings, "code_self_service_enabled", True)
        patch.setattr(repo_registry.pg, "enabled", lambda: False)
        patch.setattr(repo_admin.code_repos, "configured_repos", lambda: [])
        with pytest.raises(_AddStopped):
            await repo_admin._register(
                org="acme",
                namespace="code-x",
                repo="o/x",
                git_remote="https://github.com/o/x",
                provider="github",
                branch="main",
                remote_head="abc",
                entry=repo_admin.EntryKeywords(
                    classification="standard",
                    join_policy="open",
                    github_token="",
                    path_prefixes=[],
                    exclude=[],
                ),
            )


async def _withheld_sources(client: _SettingsRecorder) -> None:
    """The withhold cards of a namespace, which decide whether a native source's documents
    are left out of every read."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(catalog_store, "withholding_cards", _WITHHOLDING_CARDS)
        await copy_freshness._read_withholding("acme", ["team"], client)


async def _aggregate(client: _SettingsRecorder, read: Callable[[], Awaitable[Any]]) -> None:
    """A read of one aggregate with no GROUP BY, which ClickHouse answers with one row even
    when no row matches."""
    record = client.query_all

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        await record(sql, params, settings, **kw)
        return [_Counts()]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        await read()


async def _feed_retirement(client: _SettingsRecorder) -> None:
    """A tracker feed record's retirement: the check for rows before the cut-off, then one
    page, which reads the binding again, lists the items past retention, reads which of
    their copies a hold keeps, tombstones the rest, reads that each is a tombstone and
    deletes their rows. The controls and holds a page reads again are the deployment's."""
    every, one = client.query_all, client.query_one
    binding = {"source_namespace": "docs", "source_name": "notes", "source_id": "s1"}

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await every(sql, params, settings, **kw)
        expired = {"number": 4, "is_pr": 0, "updated_at": datetime(2020, 1, 1)}
        return [expired] if "GROUP BY number" in sql else rows

    async def query_one(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> dict[str, Any] | None:
        row = await one(sql, params, settings, **kw)
        if "AS now_ms" in sql:  # the record clock the tombstones' version reads
            return {"now_ms": 2, "prior_ms": 1}
        if "AS found" in sql:  # a row before the cut-off
            return {"found": 1}
        return binding if "FROM feed_retention" in sql else row

    @asynccontextmanager
    async def lease(name: str, **_: Any) -> AsyncIterator[Callable[[bool], None]]:
        yield lambda uncertain: None

    source = KnowledgeSource(org="acme", namespace="docs", name="notes", kind="mcp", source_id="s1")
    held = HeldSet({}, {"source-doc:s2:acme/widgets#1": (1,)})
    retention = tracker_feed.FeedRetention(source, datetime(2001, 1, 1, tzinfo=UTC), None)
    controls = Controls("s1", retention_days=365)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr(client, "query_one", query_one)
        patch.setattr(tracker_feed, "fenced", lease)
        patch.setattr(tracker_feed, "require_owner", AsyncMock(return_value=8))
        patch.setattr(tracker_feed.audit, "emit_strict", AsyncMock())
        patch.setattr(
            tracker_feed.source_controls, "controls_for_turn", AsyncMock(return_value=controls)
        )
        patch.setattr(tracker_feed.legal_holds, "held_set", AsyncMock(return_value=held))
        retired = await tracker_feed._retire(
            client,  # type: ignore[arg-type]
            tracker_feed._PROVIDERS["github"],
            "acme",
            "acme/widgets",
            "owner",
            "target",
            retention,
            resume_until=math.inf,
        )
    assert retired == 1
    assert [sql.split()[:3] for sql, _ in client.sent[-3:]] == [
        ["DELETE", "FROM", "feed_documents"],
        ["DELETE", "FROM", "feed_comments"],
        ["DELETE", "FROM", "feed_issues"],
    ]


_ITEM = source_retirements.Retirement("acme", "docs", "notes", "s1", "mcp", "docs")
_REVOCATION = revocation_queue.Revocation(
    "acme",
    "docs",
    "notes",
    "s1",
    "gdrive",
    ("docs",),
    "source-id:s1",
    "",
    "credential_revoked",
    datetime(2026, 4, 1, 9, 0, tzinfo=UTC),
    datetime(2026, 4, 1, 10, 0, tzinfo=UTC),
)
# A worker source, whose sync state says whether it read its upstream again.
_ASSIGNED = KnowledgeSource(
    "acme", "docs", "notes", "gdrive", "s1", credential_mode="worker", worker_subject="agent:w"
)
# A recording source, whose transcripts' removals take their summaries.
_CALLS = KnowledgeSource("acme", "docs", "calls", "recording", "s2")
# A stored meeting map with a turn of the suppression placeholder's shape.
_REMOVED_TURN = dataclasses.replace(
    section_map(kind="meeting", item_type="meeting_transcript", item_time=None),
    turns=(Turn(1, "", -1, None, None, None, 0, len(PLACEHOLDER), "", None),),
)
_SPEC = "a" * 64
_HANDLE = "lh_t5m2k0_" + "0" * 32
_REDUCTION = live_reduce.resolve(
    live_reduce.Plan(("status",), (live_reduce.Aggregate("count", None),), (), 1000),
    [("id", "UInt64"), ("status", "String")],
)
assert isinstance(_REDUCTION, live_reduce.Resolved)
_JOB = "ai_" + "0" * 24
_HEAD = MemoryRow(
    memory_id="22222222-2222-2222-2222-222222222222",
    org="acme",
    namespace="team",
    agent="a",
    user_id="-",
    session_id="-",
    memory_key="deploy_day",
    memory_type="semantic",
    value="Tuesday",
    version=1,
    expires_at=None,
    confidence=1.0,
    pinned=False,
    created_at=datetime(2026, 1, 1),
)


async def _deleted_item_retraction(client: _SettingsRecorder) -> None:
    """A deleted item's retraction: the reads of its live links, aliases and record,
    which choose what it tombstones."""
    gone = item_links_write.Entry(
        ItemRef("acme", "docs", "kb://acme/notes.md", 1),
        Writer(actor="ops@example.com", source_class=""),
    )
    await item_links_write._retract("acme", "docs", [gone], item_links_write.EVERY_ASSERTER)


async def _decision_purge_reads(client: _SettingsRecorder) -> None:
    """The decision purge's reads: the rows derived from a decision a provider's terms
    purge, the suggestions it deletes, a group's reads before its deletes (a busy fence
    stops it there), what its mutations take, and its residue check."""
    c: Any = client
    await decision_purge_store.identities_at("acme", "team", ["note:a"], ch=c)
    await decision_purge_store.suggestion_prints(
        "acme", "team", ["note:a"], [("agent-x", "u1", "s1", "note:b")], ch=c
    )
    await decision_purge_store.mutations_due(
        "acme", "team", {("agent-x", "u1", "s1", "note:a"): {"m1"}}, ch=c
    )

    @asynccontextmanager
    async def busy(names: list[str], **_: Any) -> AsyncIterator[Any]:
        raise lease_writes.FenceUnavailableError("busy", kind="busy")
        yield

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(lease_writes, "fenced_many", busy)
        group = await decision_purge._purge_group(
            "acme",
            "team",
            ("agent-x", "u1", "s1"),
            ["note:a"],
            derived=True,
            vectors="window",
            due_by=None,
        )
    assert group == []
    await decision_purge_store.residue("acme", "team", ["note:a"], {"note:a": {"m1"}}, ch=c)


async def _derived_purge_reads(client: _SettingsRecorder) -> None:
    """The reads that decide which rows a provider's terms purge with a decision and how:
    the edges into its key, a derived decision's own terms marks, the edges a wait between
    decisions is traced along, whether a promoted row is live to be demoted, and whether a
    derived memory head is live to be tombstoned."""
    acts = decision_cascade_acts
    c: Any = client
    await shared_repo.promotion_heads("acme", "team", ["note:s"], ch=c)
    head: Any = SimpleNamespace(created_at=datetime(2026, 12, 1, tzinfo=UTC))
    batch = acts.Batch(
        "acme", "team", "p1", {"decision:k": head}, {}, lambda ref: True, {}, Counter()
    )
    due = datetime(2026, 12, 2, tzinfo=UTC)
    assert await acts.purge_derived_of(
        batch, ["decision:k"], cause="rolling_expired", due_by=due, purging=()
    ) == {"decision:k"}
    assert await acts._terms_marked(batch, ["decision:e"]) == set()
    assert await acts._waiting_on(batch, {"decision:e"}, ["decision:k"]) == set()
    row = ("acme", "team", "agent-x", "-", "-", "note:x")
    assert await acts._leave_reads(batch, [row], {}, "rolling_expired") == ([row], set())


async def _mirror_owner_of_a_classed_read(client: _SettingsRecorder) -> None:
    """The owner of a mirror a classed read touches, whose declarations mask its copies,
    under the ClickHouse authority."""
    from server.knowledge.app import field_masking

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(field_masking.mirrors.pg, "enabled", lambda: False)
        await field_masking._declaring("acme", {"acl-" + "d" * 24})


async def _grant_class_carry(client: _SettingsRecorder) -> None:
    """The read of a grant's field classes that a write omitting them carries over, under
    the ClickHouse authority."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(grants_store.pg, "enabled", lambda: False)
        await grants_store._live_classes("acme", [("docs", "ada")], ch=client)  # type: ignore[arg-type]


_FINDING_HEAD = {
    "namespace": "eng",
    "schema_name": "finding",
    "memory_key": "k1",
    "rid": "00000000-0000-0000-0000-0000000000f2",
    "identity_agent": "bot",
    "user_id": "-",
    "session_id": "-",
    "record_json": '{"item": "issue://example/app/2"}',
}
_FINDING_LINK = '{"address_field":"item","relation":"suspected_cause","title_field":""}'


async def _finding_relations(org: str, namespace: str) -> relations.RelationIndex:
    return relations.index([RelationDef("suspected_cause", to_types=("item:record",))])


async def _links_open() -> bool:
    return True


@asynccontextmanager
async def _held(name: str, **_: Any) -> AsyncIterator[bool]:
    yield True


async def _finding_writer(client: _SettingsRecorder, write: Callable[[], Awaitable[Any]]) -> None:
    """One of a finding's two writers under its lease, the lease and the registry stood
    in: the record's head read, which `_FINDING_HEAD` answers, and the owner's live links,
    which decide what it asserts and retracts."""
    record = client.query_all
    read: set[str] = set()

    async def query_all(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        rows = await record(sql, params, settings, **kw)
        if "FROM loom.memory_records" in sql:
            read.add("head")
            return [_FINDING_HEAD]
        if f"FROM {item_links.LINK_TABLE} " in sql:
            read.add("links")
        return rows

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", query_all)
        patch.setattr("server.core.pg.enabled", lambda: False)
        patch.setattr(findings.leases, "holding", _held)
        patch.setattr(findings, "load_relations", _finding_relations)
        patch.setattr(item_links_write, "load_relations", _finding_relations)
        patch.setattr(item_links_write, "links_open", _links_open)
        await write()
    assert read == {"head", "links"}


async def _finding_record_written(client: _SettingsRecorder) -> None:
    """A record write's finding, asserted while its record is the key's newest."""

    async def write() -> None:
        inp = MemoryRecordWriteInput(
            org="acme",
            namespace="eng",
            schema_name="finding",
            memory_key="k1",
            fields={"item": RecordFieldInput(value="issue://example/app/2")},
            agent="bot",
        )
        finding = await findings.prepare(inp, _FINDING_LINK, "k1")
        assert finding is not None
        assert await findings.record_written(finding, record_id=_FINDING_HEAD["rid"])

    await _finding_writer(client, write)


async def _finding_confirmation(client: _SettingsRecorder) -> None:
    """A person's confirmation of a finding, from the head read under the lease on; the
    schema read before it only refuses early, so it is stood in."""

    async def schema(org: str, namespace: str, name: str) -> dict[str, Any]:
        return {"name": name, "status": "active", "link_json": _FINDING_LINK}

    async def write() -> None:
        body = KnowledgeLinksConfirmInput(
            org="acme",
            namespace="eng",
            finding="record:eng/finding/k1",
            from_address="issue://example/app/2",
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(findings.document_rules, "require_person", lambda act: None)
            patch.setattr(findings.memory_records, "schema_row", schema)
            patch.setattr(findings, "writer_actor", lambda: "human:ana@example.com")
            assert (await findings.handle_knowledge_links_confirm(body)).written

    await _finding_writer(client, write)


async def _lineage_erase(client: _SettingsRecorder) -> None:
    """A decision's lineage erase: the read of its lineage rows, live and tombstoned,
    which chooses the keys it deletes."""

    async def opened() -> bool:
        return True

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(item_links_write, "links_open", opened)
        await item_links_write.assert_lineage_links(
            ItemRef("acme", "team", decision_address("team", "deploy_day"), 0),
            (),
            writer=Writer(actor="ops@example.com", source_class="derived"),
            erase=True,
        )


_LABEL_ITEM = LabelItem("acl-" + "a" * 24, "https://docs.example.com/a")

# A mined decision of the extractor, and a document placing a candidate onto it.
_DECISION = ("team", "loom-decisions", "-", "-", "decision:" + "a" * 32)
_PLACING = decision_lineage_write.PlaceContext(
    org="acme",
    scope=scope_of("team"),
    doc_namespace="docs",
    source_uri="design/retries.md",
    section="",
    doc_revision=1,
    doc_metadata={},
    doc_user_id="-",
    item_time=None,
    texts=(),
    cited=(),
    classify=None,
    widened=True,
)


async def _content_placement(client: _SettingsRecorder) -> None:
    """A content shard's `placement` reads, which decide what a read serves, whether `place`
    may issue an id and whether a writer's head insert lands."""
    from server.core import content_directory, content_placement

    entry = content_directory.Entry(
        "acme", "team", 7, 11, content_directory.one_entry(1, 1), "active", 1, 1
    )
    await content_placement.rows(client, 7, [11])
    await content_directory.held(client, 7, [11])
    await content_placement.admits(client, entry)


# Each decision funnel, driven against the recording client.
async def _duplicate_preview(client: _SettingsRecorder) -> None:
    from server.memory.api.models_graph import MemoryDedupListInput
    from server.memory.app.dedup import handle_memory_dedup_list

    read = client.query_all

    async def rows(sql: str, **kwargs: Any) -> list[dict[str, Any]]:
        assert ch.sequential_reads_active()
        await read(sql, **kwargs)
        if "AS dup_count" in sql:
            return [{"canonical_id": "00000000-0000-0000-0000-000000000001", "dup_count": 1}]
        return []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_all", rows)
        await handle_memory_dedup_list(MemoryDedupListInput(org="acme", namespace="ns"))
    assert len(client.sent) == 2
    assert not ch.sequential_reads_active()


async def _screen_term_reads(client: _SettingsRecorder) -> None:
    """The reads of an org's outbound screen terms, which decide what an answer for a
    shared audience may carry: the screen's probe and load
    (`outbound_screen.current_terms`) and a page of the list. Each reads at sequential
    consistency too, so a change through one replica applies to the next screen on
    another."""
    recorder: Any = client
    await screen_terms_store.probe("acme", ch=recorder)
    await screen_terms_store.load("acme", 10, ch=recorder)
    await screen_terms_store.page("acme", after="", limit=10, contains="x", ch=recorder)
    assert len(client.sent) == 3
    assert all(sent.get("select_sequential_consistency") == 1 for _, sent in client.sent)


# An agent's change of an assignment over MCP, which keeps the digest the source holds.
_ASSIGNMENT = KnowledgeSourceWorkerAssignInput(
    org="acme",
    namespace="docs",
    name="wiki",
    worker_subject="sa:docs-sync",
    reader="http_mapped",
    ref="pages-1",
    generation=1,
    profile_digest="ab" * 32,
    selection="selected",
    items=[{"id": "page-1"}],
)


async def _assignment_bound_under_lease(client: _SettingsRecorder) -> None:
    """The handler's read, under the sources lease, of the digest the source holds: the
    recording client holds no source, so the call is refused."""
    with pytest.MonkeyPatch.context() as patch, invocation.bind({"transport": "mcp"}):
        patch.setattr(assigned_sources, "current_caller", lambda: ("ada", None))
        request = assigned_sources._request(_ASSIGNMENT)
        with pytest.raises(AuthInsufficientError):
            await assigned_sources._require_bound_over_mcp(request)


FUNNELS: dict[str, Callable[[_SettingsRecorder], Awaitable[Any]]] = {
    "namespace review gates": lambda c: review_gate.rule_of(c, "acme", "team"),  # type: ignore[arg-type]
    "duplicate preview": _duplicate_preview,
    "content placement reads": _content_placement,
    "decision purge reads": _decision_purge_reads,
    "derived purge reads": _derived_purge_reads,
    # Whether an exported namespace still owes a deletion a legal hold kept back, or holds
    # a copy a person erasure left unjudged.
    "instance export owed deletions": lambda c: instance_export._refuse_owed_deletions(
        c, {"acme": ["team"]}
    ),
    "erasure residue census": lambda c: census.residue_census(
        "acme",
        "user_id",
        "ada",
        ch=c,  # type: ignore[arg-type]
        contact_keys=[],
        spellings=["ada"],
    ),
    # The shared proven-query records a user erasure purges by their writer.
    "proven query rows": lambda c: steps_proven.proven_query_rows(
        "acme",
        ["ada"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Of those, the keys another writer also wrote a version at, which the step leaves.
    "proven query shared keys": lambda c: steps_proven.shared_keys(
        "acme",
        ["ada"],
        {("team", "proven_query:orders:a:1")},
        ch=c,  # type: ignore[arg-type]
    ),
    "speaker erasure census": _speaker_census,
    "speaker people-field decisions": _speaker_people_fields,
    "speaker upstream person keys": _speaker_upstream_keys,
    "speaker kept decisions": _speaker_kept_decisions,
    "outbound screen term reads": _screen_term_reads,
    "speaker release runner": _speaker_release,
    "speaker selection": _speaker_selection,
    "speaker decisions below a head": _speaker_quoting_below,
    "speaker decisions step": _speaker_recorded_decisions,
    "speaker gone judgement": _speaker_gone_judgement,
    "speaker held addresses": _speaker_held_addresses,
    "speaker preview copy": _speaker_preview_copy,
    "speaker preview held": _speaker_preview_held,
    # The confirmation's reads of the preview record: a namespace's listed documents, and
    # the hashes of the ids the preview found by the person's stored identity, which the
    # stored scope and its keep-out entry take.
    "speaker prepare record": _speaker_prepare_record,
    "speaker prepare identified": lambda c: speaker_items.read_identified(
        "acme",
        "00000000-0000-0000-0000-000000000001",
        ["docs"],
        limit=21,
        ch=c,  # type: ignore[arg-type]
    ),
    # The person's code-host logins and the changes they authored, which decide the code
    # rows a person erasure strips and the decisions read back from them it purges.
    "speaker code logins": lambda c: speaker_code_rows.logins_of(
        "acme",
        ["docs"],
        {"a" * 64},
        prefix="p",
        ch=c,  # type: ignore[arg-type]
    ),
    "speaker authored changes": lambda c: speaker_code_rows.authored_changes(
        "acme",
        "docs",
        ["octo-ana"],
        after=0,
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # The copies below a gone passage's head, which decide `erased` or `already_removed`.
    "speaker retained copies": lambda c: speaker_matches.retained_text(
        "acme",
        "docs",
        {"doc://acme/meetings/planning": (2, 2)},
        per=64,
        cap=100,
        total=1_000,
        ch=c,  # type: ignore[arg-type]
    ),
    # The mirror documents any stored version of which names the person, which decide what
    # a speaker saga purges in an included mirror and what its census counts there.
    "speaker mirror versions": lambda c: speaker_matches.named_in_any_version(
        "acme",
        "docs",
        prefix="p",
        hashes={"a" * 64},
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "speaker derived step": _speaker_derived_step,
    "speaker outside judgement": _speaker_outside_judgement,
    "speaker derived gate": _speaker_derived_gate,
    "speaker per-item gate": _speaker_per_item_gate,
    "speaker derived release runners": _speaker_derived_release,
    "speaker added step": _speaker_added_step,
    "person export per-item added rows": _person_export_per_item_added,
    "hold release residue": _hold_release_residue,
    # The live grants a person's spellings fold onto, which decide the grants a reconciler
    # writes (`grants.resolve`).
    "grants a spelling folds onto": lambda c: grants_store.covering(
        "acme",
        "docs",
        ["ada@example.com"],
        held={"ada2@example.com": "ada"},
        ch=c,  # type: ignore[arg-type]
    ),
    # The reads of the legal holds an erasure works beside (`steps_held._read`), whose
    # answers say which documents and originals its steps keep. First the two at the
    # addresses of the held heads committed in Postgres and not yet published: where a
    # row of the user's is stored, and the originals the versions stored there name.
    "user rows at unpublished held heads": lambda c: steps_held._users_rows_at(
        "acme",
        ["legal"],
        ["ada"],
        [("legal", "doc://held")],
        owners={},
        ch=c,  # type: ignore[arg-type]
    ),
    "versions stored at unpublished held heads": lambda c: steps_held._stored_at(
        "acme",
        steps_held.Unpublished([("legal", "doc://held", "", "", "")], []),
        user=True,
        ch=c,  # type: ignore[arg-type]
    ),
    "held namespaces": lambda c: steps_held._holders("acme", ["legal"], ch=c),  # type: ignore[arg-type]
    "hold targets": lambda c: steps_held.held_sets("acme", ["legal"], owners={}, ch=c),  # type: ignore[arg-type]
    "held scope": lambda c: steps_held.held_scope(
        "acme",
        "user_id",
        "ada",
        user_id="ada",
        spellings=["ada"],
        holders=(["legal"], {}),
        ch=c,  # type: ignore[arg-type]
    ),
    "erasable pages beside a hold": _erasable_pages,
    "hold release keys": lambda c: steps_held.release_keys(
        "acme",
        "legal",
        ["doc://held"],
        ch=c,  # type: ignore[arg-type]
    ),
    # A user's runner also reads the user's uploads and jobs not yet stored as a version.
    "hold release keys of a user": lambda c: steps_held.release_keys(
        "acme",
        "legal",
        ["doc://held"],
        user_id="ada",
        ch=c,  # type: ignore[arg-type]
    ),
    "hold release vectors": lambda c: steps_held.released_have_vectors(
        "acme",
        "legal",
        ["doc://held"],
        ch=c,  # type: ignore[arg-type]
    ),
    # The originals a document purge keeps beside a hold, read next to its delete.
    "purge held originals": _held_originals,
    "purge held originals under postgres": _held_originals_under_postgres,
    # The statements a purge or a hold release picks its rows by, each a decision
    # statement in the store function that sends it, and the head tags a document purge's
    # hold check reads.
    "retired version purge candidates": _retired_purge_candidates,
    "old tombstone purge page": _tombstone_purge_page,
    "document purge hold check": _purge_hold_check,
    "hold release free records": _sequential(
        lambda c: document_removals.free_deferred(
            "org-a",
            "a",
            holds=held_params("org-a", ["a"], owners={}),
            after=("", ""),
            upto="g",
            limit=10,
            ch=c,  # type: ignore[arg-type]
        )
    ),
    "erasure release free waits": _sequential(
        lambda c: hold_waits.free_waiting_rows("org-a", "a", 10, ch=c)  # type: ignore[arg-type]
    ),
    # The count after a release's rebuild: an address with no vector left finishes its row.
    "erasure release vectors left": _sequential(
        lambda c: hold_waits.released_vectors_left(
            "org-a",
            "a",
            ["doc://held"],
            user_id="ada",
            ch=c,  # type: ignore[arg-type]
        )
    ),
    # The hold store's reads every deleting path asks, each a decision statement in the
    # hold read that asks it, and the check under a tombstone write, which calls them.
    "hold reads of a deleting path": _hold_reads_of_a_deleting_path,
    "tombstone hold check": _tombstone_hold_check,
    # The read by address beside a batch a source's pass rewrites or purges.
    "held documents by address": _held_documents_by_address,
    "erasure catalog walk": _catalog_walk,
    # The byte step of a user's erasure: its reads and counts decide the originals and the
    # rows deleted.
    "erasure byte step": _byte_step,
    "erasure own uploaded originals under postgres": _own_uploaded_originals,
    "erasure wait rows": lambda c: hold_waits.waiting_addresses(
        "acme",
        "00000000-0000-0000-0000-000000000001",
        [("legal", "doc://held")],
        ch=c,  # type: ignore[arg-type]
    ),
    # A name rewrite after a completed erasure keeps the held heads this read answers.
    "held documents naming a user": lambda c: steps_living_documents.held_documents_naming_before(
        "acme",
        ["ada"],
        [("legal", "doc://held")],
        before=datetime(2026, 1, 1),
        ch=c,  # type: ignore[arg-type]
    ),
    # What a re-verify's count of the versions naming a user takes off: those at the
    # addresses its name rewrite keeps.
    "named versions at kept addresses": lambda c: steps_living_documents.count_document_people_at(
        "acme",
        ["ada"],
        [("legal", "doc://held")],
        before=datetime(2026, 1, 1),
        held={},
        ch=c,  # type: ignore[arg-type]
    ),
    # What a namespace erasure of a label namespace reaches and which of it its requester
    # may erase, then what its step erases and counts.
    "label reach plan": lambda c: label_reach.plan_detail("acme", ["ops"]),
    "label reached step": _label_reached_step,
    "label reached release runner": _label_reached_release,
    # The removal entries a reconcile stores in the restored summary, which decide whether
    # the rows carrying them read as written.
    "labels.carried_removals": lambda c: label_sets.carried_removals(),
    "directory spellings": lambda c: aliases.spellings("acme", "ada@example.com"),
    # The grants a widening's confirm hashes.
    "namespace grants": lambda c: direct_roles.namespace_grants("acme", "team"),
    # Whether a person or a group holds a grant on a trusted caller's ceiling (whoami).
    "ceiling people or groups granted": lambda c: (
        ceiling_access.namespaces_granted_to_people_or_groups("acme", ["team"])
    ),
    # A namespace's person grouping decides whether a facet count is refused.
    "person grouping": lambda c: namespaces_repo.person_grouping(
        "acme",
        ["team"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a name or an org holds rows decides whether a new owner may claim it.
    "name in use": lambda c: namespace_census.in_use(
        "acme",
        "team",
        ["loom.memory"],
        ch=c,  # type: ignore[arg-type]
    ),
    "org in use": lambda c: namespace_census.org_in_use("acme", ch=c),  # type: ignore[arg-type]
    # Whether a name is registered and who owns it, which a claim reads before the in-use
    # check: a sign-up's and a first write's, an auto-claim's, JIT's, a workload trust's,
    # the directory row the other paths read, and the org admin row JIT reads.
    "namespace registry row check": lambda c: namespace_rows.registered("acme", "team", ch=c),
    "JIT registry row": lambda c: _through(jit, jit.registry_row("acme", "team"), c),
    "JIT org admin row": lambda c: _through(org_admins, jit.admin_row_live("acme", "team"), c),
    "workload trust registry row": lambda c: _through(
        agents, agents._registry_row("acme", "bot-team"), c
    ),
    "org claim account check": lambda c: _through(
        namespace_rows, org_claims._account_exists("acme", "team"), c
    ),
    # What else a claim reads before it provisions: what holds the name, whether the email
    # has an account, JIT's accounts of the email, and whether the org has any row.
    "name held": _held_name,
    "sign-up email in use": lambda c: self_signup.email_in_use(c, "acme", "ada@example.com"),
    "JIT accounts of an email": lambda c: _through(
        jit, jit.accounts_naming("acme", "ada@example.com"), c
    ),
    "org registry rows": lambda c: identity_index.holds_registry_rows("acme"),
    # Whether an owner grant was ever written, which decides whether one is written over a
    # revoked one: a workload trust's and JIT's.
    "workload trust owner grant": lambda c: _through(
        agents, agents._granted("acme", "bot-team", "ada"), c
    ),
    "JIT owner grant": lambda c: _through(
        jit, jit._ever_granted("acme", {"namespace": "team", "owner": "ada"}), c
    ),
    # An org's own row, which decides its create, update, delete, claim and in-use check.
    "org row": lambda c: _through(local_orgs, local_orgs._read("acme"), c),
    "personal namespace owner": lambda c: personal_namespace.namespace_owner(c, "acme", "team"),
    "namespace directory row": lambda c: namespaces_repo.fetch_row(
        "acme",
        "team",
        ch=c,  # type: ignore[arg-type]
    ),
    # The bench names the collector erases with no recheck.
    "bench gc candidates": lambda c: namespace_census.bench_gc_candidates(
        idle_hours=24,
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # The spellings naming a person, verified aliases too, whether one admits them, and the
    # check an alias write runs.
    "verified aliases": lambda c: aliases.verified_tie("acme", "ada", ch=c),
    "list's verified ties": _list_ties,
    "aliases a grant fold reads": _alias_holders,
    "alias admission": lambda c: alias_rows.admitted("acme", {("ada", "ada2@example.com")}, c),
    "alias claim check": lambda c: alias_rows.check(
        "acme", [AliasClaim("ada", "ada2@example.com", alias_rows.ADMIN, alias_rows.PENDING)]
    ),
    # The addresses a user erasure takes as the user's, which find the aliases it deletes.
    "erased user's alias addresses": lambda c: alias_rows.addresses_of(
        "acme", ["ada", "ada@example.com"], c
    ),
    # The org identity source's directory: whose account a record's primary is, the
    # directory aliases a retirement picks and the re-read that keeps one changed since.
    "directory record persons": lambda c: alias_rows.persons_of("acme", ["ada@example.com"]),
    "directory aliases a retirement picks": lambda c: alias_rows.directory_aliases(
        "acme", after=("", ""), limit=10
    ),
    "directory alias removal re-read": _alias_removal_reread,
    # A person's entity records, which name every row the person erasure deletes, and the
    # counts of those rows left, which gate the records' delete and pass the census.
    "person entity plan": lambda c: entity_person_erasure.plan("acme", ["k"], user_id="ada"),
    "person entity rows left": lambda c: saga_steps.entity_person_residue("acme", ["k"], ["eng"]),
    "org deletion count": _org_deletion_count,
    "repository add registry read": _repo_add_registry_read,
    "erased receipt markers": _receipt_marking,
    "provisioning decision": _provisioning_decision,
    "scim deactivation check": _scim_deactivation,
    # A person's consent to a bot, by bot and person and by its whole key, the consents a
    # disable revokes, and those an erasure revokes, the unended ones, before it deletes them.
    "delegation consent": lambda c: consent.live("acme", "helpdesk", "ada"),
    "delegation consent by key": lambda c: consent._by_key(
        "acme", consent.ConsentKey("helpdesk", "ada", "c" * 32)
    ),
    "a bot's unended consents": lambda c: consent.unended("acme", "helpdesk"),
    "erased user's consents": lambda c: steps_principals.matched_consents(
        "acme",
        CONSENT_PERSON,
        {"spellings": ["ada"]},
        unended=consent.UNENDED,
        ch=c,  # type: ignore[arg-type]
    ),
    # The consents a person lists, cut to their view, the orgs a deployment-wide credential
    # list reads them of, and the one a revoke names by its id.
    "delegation consent listing": lambda c: consent.listing(
        "acme", persons=["ada"], view=None, limit=10
    ),
    "orgs holding a live consent": lambda c: consent.live_orgs(),
    "delegation consent by id": lambda c: consent.by_id("acme", "c" * 32),
    # An org admin's group consents: the live one of a bot and group a set or a revoke
    # changes, the org's count a set caps, the ones that hold a person (and their opt-out)
    # an exchange, a person's listing and an opt-out read, and the admin's listing.
    "group consent of a bot and group": lambda c: consent.admin_live(
        "acme", "helpdesk", "support-team"
    ),
    "group consents of an org": lambda c: consent.admin_count("acme"),
    "group consents covering a person": _group_consents_covering,
    # A person's own consent that binds audiences, which refuses them a group consent's token.
    "delegation consent that binds audiences": lambda c: consent.binding_consent(
        "acme", "helpdesk", ["ada", "user:ada"]
    ),
    "group consent listing": lambda c: consent.admin_listing("acme", view=None, limit=10),
    # The namespaces whose vector index an erasure drops: those holding a row of the
    # user, and the namespace of an erased session when its conversation graph holds a turn.
    # Then the partitions of those namespaces it drops.
    "erased user's index namespaces": lambda c: steps_index_vectors.namespaces_of_user(
        "acme",
        "ada",
        table="loom.conversations_hnsw",
        ch=c,  # type: ignore[arg-type]
    ),
    "erased namespaces' index partitions": lambda c: steps_index_vectors.drop_index_by_namespace(
        "acme",
        ["team"],
        table="loom.conversations_hnsw",
        ch=c,  # type: ignore[arg-type]
    ),
    "erased session's graph turns": lambda c: steps_index_vectors.holds_session_turns(
        "acme",
        "team",
        "s-1",
        ch=c,  # type: ignore[arg-type]
    ),
    # The namespaces an erasure that stopped before its drop asked to drop, which a user
    # or session erasure drops too, and the class state a user erasure marks them by.
    "erasure's pending index drops": lambda c: index_state.pending_drops(
        CLASS_INDEXES["conversations"], "acme"
    ),
    "erased user's conversation index marks": _conversation_marks,
    "revocation refresh": lambda c: revocation.refresh(),
    "revocation keyed read": lambda c: revocation._read_revocations(["ada-token"]),
    "revocation outright read": lambda c: revocation.revoked_outright("ada-token"),
    "grant load": lambda c: grant_cache._load(("acme", "ada@example.com"), None, None),
    # The removal entries that decide which labelled rows a read hides.
    "label removals": lambda c: _load_removals("acme"),
    # Whether the org holds a label set: a keyed call's refusal row keeps its arguments
    # where it holds none and no removal entry.
    "label sets held": lambda c: _load_any_set("acme"),
    "restricted namespaces of an org": lambda c: _restricted_rows(
        lambda: namespace_classification.restricted_set("acme")
    ),
    "restricted namespaces of several orgs": lambda c: _restricted_rows(
        lambda: namespace_classification.restricted_sets(["acme", "globex"])
    ),
    "namespace kinds and soft-deleted namespaces of an org": _directory_rows,
    # `loom sql-access grant` refuses a scope that names one of them.
    "restricted namespaces a SQL grant refuses": lambda c: sql_access_store.restricted(
        "acme",
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a mirror is live, which sets the latch: the boot's registry read, and the
    # reconcile's read of the documents after a Postgres restore.
    "mirror registry at boot": lambda c: knowledge_mirrors.any_registered(ch=c),  # type: ignore[arg-type]
    "mirror documents after a restore": _mirror_documents_after_restore,
    "mirror permission check": _mirror_check,
    "mirror recheck row read": _mirror_confirm,
    "mirror access set admission": _mirror_admission,
    "fresh read access check": _fresh_access_check,
    # Whether an address a bot mapping names is a person's, which drops it from what the bot
    # reads, and the uncached check that refuses a mapping adding one.
    "mapped person check": lambda c: reader_identity.check_persons("acme", ["desk@example.com"]),
    "mapping person refusal": lambda c: source_ops._refuse_persons(
        "acme", {"desk": ("user:desk@example.com", "group:support")}
    ),
    "access explanation": _access_explanation,
    "link check": _link_check,
    "retirement page": lambda c: source_retirements.page(("", ""), ch=c),  # type: ignore[arg-type]
    "identity stream group retirement": lambda c: identity_groups.older_than(
        "acme",
        "acl-mirror",
        "s1",
        datetime(2026, 1, 1, tzinfo=UTC),
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "identity stream over-cap presence": lambda c: identity_groups.holds_cap(
        "acme",
        "acl-mirror",
        "s1",
        ch=c,  # type: ignore[arg-type]
    ),
    "identity stream over-cap count": lambda c: identity_groups.over_cap_members(
        "acme",
        "acl-mirror",
        "s1",
        cap=2,
        bound=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "retirement pending": lambda c: source_retirements.pending(_ITEM, ch=c),  # type: ignore[arg-type]
    "withheld sources": _withheld_sources,
    # The tags that say whether an address a read holds is a withheld source's document.
    "withheld tags": lambda c: copy_freshness.kept(
        Withheld(org="acme", tagged=frozenset({("team", "source:wiki")})),
        "acme",
        "team",
        ["kb/notes.md"],
        ch=c,
    ),
    # A tracker binding's statement over Loom's store while a native withhold applies in a
    # read namespace (`ReadScope.decides`): what it leaves out decides what the caller reads.
    "tracker statement under a native withhold": lambda c: loom_gate.query_rows(
        "SELECT 1",
        {},
        scope=ReadScope("d", ("team",), decides=True),
        tag="items",
        max_execution_s=1.0,
        query_settings=None,
    ),
    "revocation entries": lambda c: revocation_queue.of_sources(
        "acme",
        "docs",
        ["s1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "revocation pending page": lambda c: revocation_queue.pending_page(("", "", ""), ch=c),  # type: ignore[arg-type]
    "revocation receipt lookup": lambda c: revocation_queue.receipt_filed(_REVOCATION, ch=c),  # type: ignore[arg-type]
    # The walk that decides which copies a revocation purge removes, the residue counts
    # that decide it is done, and the addresses whose read receipts its finish deletes.
    "revocation copy walk": lambda c: source_store.sync_copies(
        "acme",
        "docs",
        tag="source-id:s1",
        since=datetime(1970, 1, 1, tzinfo=UTC),
        live=True,
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "removal state counts": lambda c: document_removals.state_counts(
        "acme",
        "docs",
        cause="credential_revoked",
        source_name="notes",
        since=_REVOCATION.learned_at,
        ch=c,  # type: ignore[arg-type]
    ),
    # The follow candidates of a source governance holds over the absent share.
    "open follow candidates": lambda c: document_removals.count_candidates(
        "acme",
        "docs",
        cause="store_deleted",
        change_id="follow_store:11111111-2222-4333-8444-000000000001",
        source_name="calls",
        ch=c,  # type: ignore[arg-type]
    ),
    "deferring holds": lambda c: document_removals.deferring_holds(
        "acme",
        "docs",
        cause="credential_revoked",
        source_name="notes",
        since=_REVOCATION.learned_at,
        ch=c,  # type: ignore[arg-type]
    ),
    # The heads that keep a namespace document's recalled receipts at a mirror copy's
    # answered address.
    "revocation registry heads": lambda c: revocation_purge._answered_alone(
        "acme", "docs", ["drive/a#s1"]
    ),
    # The mode that queues and walks a revocation purge, the sync state that cancels one
    # or keeps a released copy, and the done entries whose released copies' receipts go.
    "revocation mode read": lambda c: revocation_purge.rolling_ids([_ASSIGNED]),
    "revocation read again": lambda c: revocation_purge._read_again_at(_ASSIGNED),
    "released revocation verdicts": lambda c: revocation_purge.revoked_verdicts(_ASSIGNED, []),
    "revocation held page": lambda c: revocation_queue.held_page(("", "", ""), ch=c),  # type: ignore[arg-type]
    "revocation receipt addresses": lambda c: document_removals.source_addresses(
        "acme",
        "docs",
        cause="credential_revoked",
        source_name="notes",
        since=_REVOCATION.learned_at,
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # The probe that sends a done entry's counts and receipt deletes after a release.
    "revocation release probe": lambda c: document_removals.changed_since(
        "acme",
        ["docs"],
        cause="credential_revoked",
        source_name="notes",
        since=_REVOCATION.learned_at,
        ch=c,  # type: ignore[arg-type]
    ),
    # The purged records that decide which restored heads a reconcile deletes or leaves
    # unpublished, which claimed deliveries a publication sends, and which heads still
    # owed a read of a namespace's own document serves.
    "purged removal records": lambda c: document_removals.purges(
        [("acme", "docs", "a" * 64)],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether ClickHouse holds a row at or above a head committed before a purge: a row
    # the read misses makes a published head the head of a purged document.
    "heads a purged record matches by time": lambda c: restore_reconcile._unpublished(
        c, {("acme", "docs", "kb://a"): 3}
    ),
    "retirement switches": lambda c: switched_in(  # type: ignore[arg-type]
        "acme", ["docs", "wiki"], limit=5, ch=c
    ),
    # The registry rows a namespace erasure writes retired, on ClickHouse and in the
    # ClickHouse leg under Postgres.
    "retired mapped sources": lambda c: source_store.retire_mapped("acme", ["docs"], ch=c),  # type: ignore[arg-type]
    "retired frozen sources": lambda c: source_store.retire_frozen("acme", ["docs"], ch=c),  # type: ignore[arg-type]
    "removal copy page": lambda c: source_governance.stored_addresses(
        "acme",
        "docs",
        "s1",
        after="",
        page=500,
        ch=c,  # type: ignore[arg-type]
    ),
    "restorable copy page": lambda c: source_store.sync_copies(
        "acme",
        "docs",
        tag="source:notes",
        since=datetime(2026, 1, 1),
        after="",
        limit=500,
        ch=c,  # type: ignore[arg-type]
    ),
    # Over MCP, an assignment keeps the profile digest its source holds, or is refused:
    # checked before admission, and again under the sources lease.
    "assigned digest a person binds": lambda c: assigned_sources.assign_person_fields(_ASSIGNMENT),
    "assigned digest under the lease": _assignment_bound_under_lease,
    "removal change read": lambda c: source_controls.removal_change_of(
        "acme",
        "docs",
        "notes",
        "s1",
        ch=c,  # type: ignore[arg-type]
    ),
    "idempotency replay": lambda c: idempotency._stored("key-1"),
    "turn key marker read": lambda c: idempotency.read_marker(
        idempotency.Scope(key="key-1", org="acme", subject="alice")
    ),
    # What a retry replays once the switch hands the authority to Postgres.
    "authority switch idempotency copy": lambda c: authority_switch._copy_idempotency(c, None),
    "transcription quota read": lambda c: transcribed_audio.seconds_today(
        "acme",
        "docs",
        operation="worker.knowledge_transcribe",
        private=False,
        ch=c,  # type: ignore[arg-type]
    ),
    "control state read": lambda c: control_state.KeeperControlState(c).read("f:k"),
    "control state prefix read": lambda c: control_state.KeeperControlState(c).read_prefix("f:"),
    # A reconcile after a Postgres restore ends a transfer by this read.
    "transfer org index": lambda c: instance_transfers.indexed_orgs(["t-1"], ch=c),  # type: ignore[arg-type]
    # Whether an absorb not landed brings an org, which refuses an import into it and an
    # org created under its name.
    "unlanded absorbs": lambda c: absorbs_here.unlanded(c, ["acme"]),
    # Whether a derived shadow holds deletion refusals an export would leave behind.
    "export shadow probe": lambda c: instance_export.refuse_shadow_refusals(c, {"acme": ["n"]}),
    "archive import job": lambda c: archive_imports.job("acme", "docs", "chat", _JOB, ch=c),  # type: ignore[arg-type]
    "archive import jobs of a source": lambda c: archive_imports.jobs_of(
        "acme",
        "docs",
        "chat",
        ch=c,  # type: ignore[arg-type]
    ),
    "archive import jobs of an org": lambda c: archive_imports.active_in_org("acme", ch=c),  # type: ignore[arg-type]
    # Where a preview resumes, and whether it starts over.
    "archive import index": lambda c: archive_imports.index_of("acme", "docs", "chat", _JOB, ch=c),  # type: ignore[arg-type]
    # Whether a preview stops for a person's cancel.
    "archive import cancel": lambda c: archive_imports.cancel_requested(
        "acme",
        "docs",
        "chat",
        _JOB,
        ch=c,  # type: ignore[arg-type]
    ),
    "archive import copies": lambda c: archive_imports.import_copies(
        "acme",
        "docs",
        "chat://acme/",
        "src:chat",
        _JOB,
        after="",
        ch=c,  # type: ignore[arg-type]
    ),
    # What an undo counts, and the removals its end counts again.
    "archive import undo count": lambda c: _aggregate(
        c,
        lambda: archive_imports.undo_figures(
            "acme",
            "docs",
            "chat://acme/",
            "src:chat",
            _JOB,
            b"",
            ch=c,  # type: ignore[arg-type]
        ),
    ),
    "archive import undo removals": lambda c: _aggregate(
        c,
        lambda: archive_imports.removed_since(
            "acme",
            "docs",
            "chat://acme/",
            "src:chat",
            _JOB,
            datetime(2026, 1, 1, tzinfo=UTC),
            ch=c,  # type: ignore[arg-type]
        ),
    ),
    "source copies": lambda c: source_store.every_copy("acme", "docs", "source:notes", ch=c),  # type: ignore[arg-type]
    "source copies at addresses": lambda c: source_store.revisions_at(
        "acme",
        "docs",
        "source:notes",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    "source addresses another writer wrote": lambda c: source_store.written_by_others(
        "acme",
        "docs",
        "source:notes",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    "rolling source addresses past their age": lambda c: rolling_store.stale_addresses(
        "acme",
        "docs",
        "source:notes",
        stale_before=datetime(2026, 1, 1),
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    # Which uploads of a worker's batch are written, and which answer unchanged.
    "documents at a batch's addresses": lambda c: source_store.documents_at(
        "acme",
        "docs",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a put's document is held, which decides whether the first-run window keeps
    # it out.
    "copy a put's window reads": lambda c: source_worker_turns.holds_copy(
        _ASSIGNED, "docs", "kb://acme/notes.md", "page-1"
    ),
    "source revalidation page": lambda c: source_store.revalidation_page(
        "acme",
        "docs",
        "source:notes",
        "",
        500,
        ch=c,  # type: ignore[arg-type]
    ),
    "source document count": lambda c: source_store.count_documents(
        "acme", "docs", "source:notes", ch=c
    ),  # type: ignore[arg-type]
    "source item count": lambda c: source_store.count_items("acme", "docs", "source:pages", ch=c),  # type: ignore[arg-type]
    # The summaries a recording turn retires, and those a transcript's removal takes.
    "summaries whose transcript is gone": lambda c: source_store.summary_orphans(
        "acme",
        "docs",
        "source:calls",
        limit=500,
        ch=c,  # type: ignore[arg-type]
    ),
    "summaries behind their transcript": lambda c: source_store.summaries_moved(
        "acme",
        "docs",
        "source:calls",
        after=(datetime(2026, 12, 1, 10, tzinfo=UTC), "https://api.example.com/v2/meetings/m1"),
        limit=100,
        ch=c,  # type: ignore[arg-type]
    ),
    "a stored transcript's map a summary is judged on": lambda c: recording_summaries._stored_maps(
        "acme", [("docs", "https://api.example.com/v2/meetings/m1/recordings", 1)]
    ),
    "summaries a transcript's removal takes": lambda c: removals_app._summaries_of(
        "acme", "docs", _CALLS, ["https://api.example.com/v2/meetings/m1/recordings"]
    ),
    "a stored transcript's turns an erasure took out": lambda c: recording_summaries._lost_turns(
        _CALLS, "https://api.example.com/v2/meetings/m1/recordings", _REMOVED_TURN
    ),
    "source container counts": lambda c: source_store.container_counts(
        "acme", "docs", "source:tracker", ch=c
    ),  # type: ignore[arg-type]
    "source addresses in containers": lambda c: source_store.addresses_in(
        "acme",
        "docs",
        "source:tracker",
        ["team-1"],
        limit=1000,
        ch=c,  # type: ignore[arg-type]
    ),
    "keyed revision replay": lambda c: history.revision_by_client_op(_HEAD, "key-1", since=0, ch=c),  # type: ignore[arg-type]
    "live source head": lambda c: live_sources.head("acme", "team", "events", ch=c),  # type: ignore[arg-type]
    "live source count": lambda c: live_sources.count_namespace("acme", "team", ch=c),  # type: ignore[arg-type]
    # The hosts the outbound host check lists for an org's live calls.
    "live approved hosts": lambda c: live_sources.approved_hosts(ch=c),  # type: ignore[arg-type]
    # What an approval activates, and which operations and card texts a caller is shown.
    "live spec rows": lambda c: live_specs.rows("acme", "team", "events", _SPEC, ch=c),  # type: ignore[arg-type]
    "live active operations": lambda c: live_specs.active_operations(
        "acme",
        [("team", "events", _SPEC)],
        ch=c,  # type: ignore[arg-type]
    ),
    "live spec headers": lambda c: live_specs.headers(
        "acme",
        [("team", "events", _SPEC)],
        ch=c,  # type: ignore[arg-type]
    ),
    # The stored schema cards of a live source, which decide the cards a run writes and
    # retires, and those a remove retires.
    "live schema card page": lambda c: documents.fields_under(
        "acme",
        "team",
        "live-card:events:",
        "",
        500,
        ch=c,  # type: ignore[arg-type]
    ),
    # The operation row a probe write carries forward.
    "live operation row": lambda c: live_specs.op_row(
        "acme", "team", "events", _SPEC, "errors", ch=c
    ),  # type: ignore[arg-type]
    # The pending spec a namespace admin reviews before approving it.
    "live spec keyed rows": lambda c: live_specs.keyed_rows(
        "acme",
        [("team", "events", _SPEC)],
        ch=c,  # type: ignore[arg-type]
    ),
    # Which entity catalogues run, and which ones no approved spec declares any more.
    "live approved catalogues": lambda c: live_specs.approved_catalogues(ch=c),  # type: ignore[arg-type]
    # The state an entity catalogue's commit, failure or removal rewrites.
    "entity catalogue state": lambda c: entity_catalog_state.read_state(
        "acme", "team", "events:services", ch=c
    ),  # type: ignore[arg-type]
    # Which stored pages of a cut live result a caller is served, and whether the org may
    # store another.
    "live handle pages": lambda c: live_handles.pages("acme", _HANDLE, "p" * 64, 0, 1000, ch=c),  # type: ignore[arg-type]
    "live handle rows": lambda c: live_handles.page_rows("acme", _HANDLE, "p" * 64, [0], ch=c),  # type: ignore[arg-type]
    "live handle head": lambda c: live_handles.head("acme", _HANDLE, 900, ch=c),  # type: ignore[arg-type]
    "live handle org bytes": lambda c: live_handles.org_bytes("acme", ch=c),  # type: ignore[arg-type]
    # What a reduction of a handle reads: which namespaces hold its pages, and its groups.
    "live handle meta": lambda c: live_handles.meta_rows("acme", _HANDLE, "p" * 64, ch=c),  # type: ignore[arg-type]
    "live handle reduction": lambda c: live_handles.reduce_rows(
        _REDUCTION,
        org="acme",
        namespaces=["team"],
        handle_id=_HANDLE,
        principal="p" * 64,
        max_execution_s=30,
        max_bytes=1 << 20,
        ch=c,  # type: ignore[arg-type]
    ),
    # A document write lets a value back into its text by a person's decision, and keeps
    # the held rows whose placeholders its text still holds.
    "held value decisions": lambda c: held_items.decisions_for(
        "acme",
        "docs",
        ["kb://acme/notes.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    "held values a text keeps": lambda c: held_items.held_by_ref(
        "acme",
        "docs",
        "kb://acme/notes.md",
        ["0123abcd"],
        ch=c,  # type: ignore[arg-type]
    ),
    # A write that does not land puts these back; a move copies these where it goes.
    "held rows a write replaces": lambda c: held_items.stored_rows(
        "acme",
        "docs",
        [("kb://acme/notes.md", "0123abcd")],
        ch=c,  # type: ignore[arg-type]
    ),
    "held rows a move copies": lambda c: held_items.rows_of(
        "acme",
        "docs",
        "kb://acme/notes.md",
        ch=c,  # type: ignore[arg-type]
    ),
    # A namespace admin releases or purges the held row this answers, and a purge keeps
    # the document's decisions these read.
    "held item an admin decides": lambda c: held_items.item(
        "acme",
        "docs",
        "wiki",
        "0123456789abcdef01234567",
        ch=c,  # type: ignore[arg-type]
    ),
    "held decisions a purge keeps": lambda c: held_items.carry_decisions(
        "acme",
        "docs",
        {"kb://acme/notes.md": 3},
        ch=c,  # type: ignore[arg-type]
    ),
    # A person erasure judges each decision by these two.
    "decision version read": lambda c: decision_versions_read.versions(
        "acme", "team", ["decision:" + "a" * 32], with_proposals=True
    ),
    "decision people read": lambda c: decision_people_read.naming(
        "acme", ["team"], ["k1"], limit=10
    ),
    # A source's removal, a refused one's records, a deleted item's retraction and a
    # decision's lineage erase choose the link rows they retract, delete or leave to
    # derive again.
    "removed source's link retraction": lambda c: item_links.retract_source_rows(
        "acme",
        "docs",
        "notes",
        ("field:",),
        actor="ops@example.com",
        now_ns=1,
        links_per_item=2_000,
        ch=c,  # type: ignore[arg-type]
    ),
    "refused removal's records marked pending": lambda c: item_links.mark_source_pending(
        "acme",
        "docs",
        "notes",
        actor="ops@example.com",
        now_ns=1,
        ch=c,  # type: ignore[arg-type]
    ),
    "deleted item's link retraction": _deleted_item_retraction,
    # What a removed source's, and a stopped inline version's, audit retirement lists is
    # what stops counting toward a verdict.
    "removed source's audit retirement": lambda c: retire_audit_sources(
        "acme",
        "docs",
        ["notes"],
        ch=c,  # type: ignore[arg-type]
    ),
    "stopped inline version's audit retirement": lambda c: retire_audit_versions(
        "acme",
        "docs",
        "notes",
        [("ticket_refs", 2)],
        ch=c,  # type: ignore[arg-type]
    ),
    # A finding's two writers assert and retract by the record's head and the owner's
    # links they read under the finding's lease.
    "finding record write": _finding_record_written,
    "finding confirmation": _finding_confirmation,
    "decision lineage erase": _lineage_erase,
    # The sources retired in the last day are those the governance pass may retract.
    "sources retired since": lambda c: source_store.retired_since(
        datetime(2026, 1, 1, tzinfo=UTC),
        ch=c,  # type: ignore[arg-type]
    ),
    # Of those, the ones whose sync state holds an open removal mark are retracted: the
    # pass reads the marks, and reads them again under each source's turn lease.
    "retired sources' removal marks": lambda c: source_store.read_removal_marks(
        "acme",
        {("docs", "notes"): "src_1"},
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a source removed in the last day still holds items decides its retraction.
    "retired source's held items": lambda c: item_links.holds_items(
        "acme",
        "docs",
        "notes",
        ch=c,  # type: ignore[arg-type]
    ),
    # The link target check's erasure fence keeps a check row only while this read finds
    # its link.
    "link target check fence": lambda c: link_checks.linked_keys(
        "acme",
        "docs",
        [("kb://acme/notes.md", "stated:text", "mentions", 1, 2)],
        ch=c,  # type: ignore[arg-type]
    ),
    # Which version of a composite read serves, and what a change of one writes.
    "composite read versions": lambda c: composite_store.rows("acme", "eng", "blocker_fixes"),
    "composite read serving": lambda c: composite_store.serving("acme", ["eng"], cap=10),
    "composite read listing": lambda c: composite_store.listing(
        "acme", "eng", name="", states=["approved"], cap=10
    ),
    "composite read names": lambda c: composite_store.names("acme", "eng"),
    # The owners of a kind's keys decide which records an origin may write.
    "entity record owners": lambda c: entity_records.owners(
        "acme",
        "team",
        "service",
        ["billing"],
        ch=c,  # type: ignore[arg-type]
    ),
    # A key-ordered page of an origin's live records decides what a catalogue's snapshot
    # retires; the whole rows of the keys it retires decide what each retired version
    # copies; the keys retired before the history window decide what is deleted; and
    # whether any retired record is left decides that a removed catalogue is done.
    "entity records of an origin": lambda c: entity_records.live_of_origin(
        "acme",
        "team",
        "service",
        "catalog:directory/services",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "entity records retired": lambda c: entity_records.retire(
        "acme",
        "team",
        "service",
        "catalog:directory/services",
        ["billing"],
        datetime(2026, 1, 1),
        ch=c,  # type: ignore[arg-type]
    ),
    "entity records expired": lambda c: entity_records.expired(
        "acme",
        "team",
        "service",
        "catalog:directory/services",
        history_days=180,
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "entity records retired left": lambda c: entity_records.retired_left(
        "acme",
        "team",
        "service",
        "catalog:directory/services",
        ch=c,  # type: ignore[arg-type]
    ),
    # The gate's label step decides every request on the first; a label check on the second.
    "namespace label settings": lambda c: load_label_settings("acme"),
    "namespace incarnations": lambda c: namespace_labels._incarnations("acme", ["team"]),
    # Which repositories an audience reads, the rows a writer of them compares and
    # replaces, and whether a configuration change is audited already.
    "repository audience grants": lambda c: code_repo_audience.load_org("acme"),
    "repository audience rows": lambda c: code_repo_audience.read_many("acme", ["code-app"]),
    "repository audience change audited": lambda c: code_repo_audience.change_audited(
        "acme", "code-app", "code.repo.audience_grants", "c" * 64
    ),
    "embedded preview inventory": lambda c: preview_parts.inventory(CodeRepo()._ch),
    "embedded preview symbol vote": lambda c: preview_rows.vote_names(
        CodeRepo()._ch, "acme", "code-app"
    ),
    "fuzzy symbol vote": lambda c: CodeRepo().symbols_fuzzy(
        "acme", "code-app", "quota", vote_only=True
    ),
    # The oldest replay start of a restorable backup decides which journal keys go.
    "journal keys a backup still needs": lambda c: backup_points.oldest_replay_start(
        730,
        ch=c,  # type: ignore[arg-type]
    ),
    # A journal replay writes a restrictive change again by the restored head it reads.
    "journal replay head": lambda c: governance_replay.heads(
        "loom.service_accounts",
        [{"org": "acme", "name": "ci"}],
        ch=c,
    ),
    # A restore writes the audit event of a lost widening change this read does not find.
    "restore widening events written": lambda c: journal_widening.written(
        "0123456789abcdef:",
        ["acme"],
        datetime(2026, 1, 1),
        ch=c,
    ),
    # A restore files a lost widening change's event on its org, naming no namespace, when
    # this read does not find its namespace.
    "restore widening namespaces": lambda c: journal_widening.restored_namespaces(
        [
            Opened(
                seq=1,
                record_id="r-1",
                kind="namespace_grants",
                org="acme",
                namespace="team",
                committed_at=datetime(2026, 1, 1),
                doc={"filed_on": "namespace"},
            )
        ],
        ch=c,
    ),
    "clustered copies an erasure re-centres": _erasure_recentre,
    "clustered copies a user erasure re-centres whole": _clustered_of,
    "clusters a purge records": _purge_record,
    # A copy under the clusters lease deletes the copies of the rows these miss.
    "copy rows a rewrite batch still finds": lambda c: vector_copy.held_keys(
        "acme",
        "team",
        model="m1",
        keys=[(1, 2, "doc://acme/a", 0, 1)],
        ch=c,  # type: ignore[arg-type]
    ),
    "split copies whose rows a purge took": lambda c: vector_copy.unheld_copies(
        "acme",
        "team",
        model="m1",
        cid=2,
        to=5,
        ch=c,  # type: ignore[arg-type]
    ),
    # The field class declarations decide which values a read masks.
    "field class declarations": lambda c: field_class_store.declarations(
        "acme",
        ch=c,  # type: ignore[arg-type]
    ),
    "values an item holds under a hidden field": lambda c: field_class_store.item_values(
        "acme",
        [("docs", "kb://acme/notes.md")],
        [("docs", "customer")],
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "grant field classes carried over": _grant_class_carry,
    "the owner of a mirror a classed read touches": _mirror_owner_of_a_classed_read,
    # The org identity source: which source is designated, and which removed one still
    # holds evidence to retire.
    "org identity source": lambda c: source_store.org_identity_sources(
        "acme",
        limit=8,
        ch=c,  # type: ignore[arg-type]
    ),
    "removed org identity sources": lambda c: source_store.retired_org_identity_sources(
        limit=8,
        ch=c,  # type: ignore[arg-type]
    ),
    # A turn's keep-out read, the address lookup and an evidence read by address.
    "erased directory addresses": lambda c: org_identity_store.erased(
        "acme",
        ["h1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "known directory addresses": lambda c: org_identity_store.known(
        "acme",
        ["h1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "directory groups by address": lambda c: org_identity_store.groups_by_email(
        "acme",
        ["eng@example.com"],
        ch=c,  # type: ignore[arg-type]
    ),
    # What a turn's flattening reads, and what a retirement or an erasure rewrites.
    "directory groups a turn listed": lambda c: org_identity_store.turn_groups(
        "acme",
        datetime(2026, 1, 1, tzinfo=UTC),
        ch=c,  # type: ignore[arg-type]
    ),
    "directory groups' own members": lambda c: org_identity_store.direct_members(
        "acme",
        ["g1"],
        datetime(2026, 1, 1, tzinfo=UTC),
        ch=c,  # type: ignore[arg-type]
    ),
    "directory people re-read": lambda c: org_identity_store.people_of(
        "acme",
        ["h1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "directory people a turn did not list": lambda c: org_identity_store.unlisted_people(
        "acme",
        datetime(2026, 1, 1, tzinfo=UTC),
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "directory groups re-read": lambda c: org_identity_store.groups_of(
        "acme",
        ["g1"],
        ch=c,  # type: ignore[arg-type]
    ),
    "directory groups a turn did not list": lambda c: org_identity_store.unlisted_groups(
        "acme",
        datetime(2026, 1, 1, tzinfo=UTC),
        after="",
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "org memberships naming an erased user": lambda c: org_identity_store.naming_keys(
        "acme",
        ["ada@example.com"],
        after=("", ""),
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "org memberships naming an erased user, read whole": lambda c: (
        org_identity_store.members_naming(
            "acme",
            ["ada@example.com"],
            [("org-identity", "g1")],
            ch=c,  # type: ignore[arg-type]
        )
    ),
    # A placement decides on its target read again under the decision's lease, and a new
    # proposal supersedes the pending ones this reads.
    "decision placement target": lambda c: decision_lineage_write._reread(
        _PLACING, decision_lineage_write._Found(_DECISION[4], "m1", "", "", 1.0)
    ),
    "pending proposals a placement supersedes": lambda c: decision_lineage_write._pending(
        "acme", _DECISION
    ),
    # A placement folds the edges this reads, and a retire counts them as other sources.
    "decision edges a placement or a retire decides on": lambda c: decision_current.key_edges(
        "acme", _DECISION, None
    ),
    # A retire tombstones the versions this reads.
    "decision versions a retire tombstones": lambda c: decision_current.held_versions(
        "acme", "team", _DECISION[4]
    ),
    # A namespace erasure's receipt counts the transcriptions it cuts by this read.
    "open transcriptions of an erased namespace": lambda c: ingestions.open_in_lane(
        "acme",
        ["team", "acl-" + "0" * 24],
        lane=Lane.TRANSCRIBE,
        ch=c,  # type: ignore[arg-type]
    ),
    # The governance journal's drainer drops an outbox day once these ids are all held and
    # the rows it read of the absent ones journalled, and reads a straggler window's ids
    # only when its count differs.
    "outbox day ids before the day is dropped": lambda c: governance_outbox.day_ids(
        date(2026, 3, 1),
        governance_outbox.FIRST_ID,
        10,
        in_pg=False,
        ch=c,  # type: ignore[arg-type]
    ),
    "outbox rows of the absent ids before the day is dropped": lambda c: (
        governance_outbox.rows_by_id(
            datetime(2026, 3, 1),
            datetime(2026, 3, 2),
            [governance_outbox.FIRST_ID],
            in_pg=False,
            ch=c,  # type: ignore[arg-type]
        )
    ),
    "outbox straggler window count": lambda c: governance_outbox.window_count(
        datetime(2026, 3, 1),
        datetime(2026, 3, 2),
        in_pg=False,
        ch=c,  # type: ignore[arg-type]
    ),
    "outbox straggler window ids": lambda c: governance_outbox.window_ids(
        datetime(2026, 3, 1),
        datetime(2026, 3, 2),
        (datetime(2026, 3, 1), governance_outbox.FIRST_ID),
        10,
        in_pg=False,
        ch=c,  # type: ignore[arg-type]
    ),
    # A run's record labels its writes: its begin row, its levels and its markers.
    "run record": lambda c: run_reads.reads_of("acme", "run:r1"),
    # The heads of the memories and documents a write cites decide its label.
    "label heads of cited memories": lambda c: label_heads_by_keys(
        Identity(org="acme", namespace="team", agent="*", user_id="*", session_id="*"),
        ["k1", "k2"],
        scope=WHOLE_NAMESPACE,
        ch=c,  # type: ignore[arg-type]
    ),
    # The heads a write revises pick the version it keeps the label of.
    "label heads of revised keys": lambda c: label_heads_by_identity_keys(
        [("acme", "team", "a", "-", "-", "k1")],
        ch=c,  # type: ignore[arg-type]
    ),
    "label heads of cited documents": lambda c: documents.head_reach(
        "acme",
        "team",
        ["a.md", "b.md"],
        ch=c,  # type: ignore[arg-type]
    ),
    # A search's facet counts admit a mirror's copies by the list each group carries, and
    # count them by the admission term that picks the copies of the admitted lists.
    "facet counts' access-list groups": lambda c: document_facets.mirror_groups(
        ["org = {org:String}", "namespace IN {nss:Array(String)}"],
        {"org": "acme", "nss": ["acl-mirror"]},
        mirrors=["acl-mirror"],
        source_tags=["source-id:s1"],
        coarse=["anyone"],
        groups=2,
        ch=c,  # type: ignore[arg-type]
    ),
    "facet counts over admitted mirrored copies": lambda c: document_facets.counts(
        ["org = {org:String}", "namespace IN {nss:Array(String)}", document_facets.admission_sql()],
        {"org": "acme", "nss": ["docs", "acl-mirror"]},
        fields=["component"],
        values=10,
        mirrors=True,
        ch=c,  # type: ignore[arg-type]
    ),
    # A facets dataset aggregates and measures the fields of the same count set.
    "facets dataset presence over admitted mirrored copies": lambda c: document_facets.presence(
        ["org = {org:String}", "namespace IN {nss:Array(String)}", document_facets.admission_sql()],
        {"org": "acme", "nss": ["docs", "acl-mirror"]},
        columns=[("component", "keyword")],
        mirrors=True,
        ch=c,  # type: ignore[arg-type]
    ),
    "facets dataset aggregate over admitted mirrored copies": lambda c: facet_query_store.run(
        "SELECT count() FROM loom.chunks WHERE org = {org:String}",
        {"org": "acme"},
        mirrors=True,
        ch=c,  # type: ignore[arg-type]
    ),
    # A shadow's label sets decide which of its rows a read admits.
    "label sets of a shadow": lambda c: _label_sets_read(),
    # A labelled write stores its label set unless the shadow holds it live.
    "label set of a labelled write": lambda c: label_sets.stored_set("acme", "c~derived", 1),
    # A labelled write stores a removal entry again unless the summary holds it live.
    "removal entries of a labelled write": lambda c: label_sets.removal_entries(
        "acme", "c", [("e1", 0, "everyone")]
    ),
    # The copies earlier person erasures left that a confirmation erases, and which of
    # them it marks judged.
    "outside rows a confirmation erases": lambda c: outside_rows.for_person(
        "acme",
        ["ops"],
        ["a" * 64],
        kinds=["decision"],
        limit=10,
        ch=c,  # type: ignore[arg-type]
    ),
    "outside rows a confirmation marks": lambda c: outside_rows.mark_removed(
        "acme",
        [("ops", '["ops","extractor","-","-","k1"]', "9b0e4c1d-2a3f-4b5c-8d6e-7f8091a2b3c4")],
        "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
        ch=c,  # type: ignore[arg-type]
    ),
    # The erasures that left a namespace's copies unjudged, which refuse its export.
    "outside rows an export refuses on": lambda c: outside_rows.left_in(
        "acme",
        "ops",
        limit=5,
        ch=c,  # type: ignore[arg-type]
    ),
    "rollback check": _rollback_check,
    "tracker feed retirement": _feed_retirement,
    # A source's card says whether an entry that declares nothing is refused or labelled.
    "source card derived flag": lambda c: catalog.card_derived("acme", "docs", "notes", "s1", ch=c),  # type: ignore[arg-type]
    # A label's items, which decide whether a row whose label carries them is served, the
    # namespace each item's reach is checked on, and the sets that hold an item that left.
    "label item sets": lambda c: namespace_labels.item_sets("acme", [7]),
    "item check mirror owners": lambda c: item_check.check("acme", [_LABEL_ITEM]),
    "label item sets holding an item": lambda c: label_item_sets.sets_holding(
        "acme", [_LABEL_ITEM]
    ),
    # From those sets to the label sets that carry them and the rows those label: what a
    # person erasure finds as built from its items behind a mirror line.
    "label sets carrying an item set": lambda c: label_sets.carrying("acme", [7]),
    "rows whose label carries an item set": lambda c: derived_rows.labelled_keys(
        "acme",
        [("docs~derived", 7)],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a document linked into a mirror a search read up to its bound is hidden.
    "links into a mirror a search cut": lambda c: derived_rows.links_into(
        "acme",
        [("docs", "wiki://acme/notes")],
        ["acl-0123456789abcdef01234567"],
        ch=c,  # type: ignore[arg-type]
    ),
    # Whether a purge retired a set, which decides the id a write stores its items under.
    "label item set retired": lambda c: label_item_sets.retired("acme", 7),
    # The sets a whole purge of a document retires, which no reader reads again.
    "purge retires item sets": lambda c: document_purge._retire_item_sets(
        document_purge._ITEM_SCOPE,
        {"org": "acme", "ns": "docs", "full": ["doc://a"]},
        c,  # type: ignore[arg-type]
    ),
    # The newest derivation record at a change's closing owner, which decides whether a
    # whole purge of a document there deletes the change's record too.
    "purge closing records": lambda c: document_purge._closing_records(
        "acme",
        "docs",
        ["code:closing/github://o/n/pull/5"],
        c,  # type: ignore[arg-type]
    ),
    # The shadow's label sets that carry no items: an export leaves every other row behind.
    "export plain label sets": lambda c: instance_export._plain_label_sets(
        c, "acme", "docs~derived"
    ),
    # Who may label an assistant answer's run is decided on its answer row.
    "answer run lookup": lambda c: feedback_store.answer_by_run(
        "acme", "assistant-" + "0" * 32, retention=365
    ),
    # A draw of a decision sample is refused while the namespace's task is open.
    "decision sample open task": lambda c: decision_strata_store.latest_task("acme", "policies"),
    # A get or close of a named task answers 404 for a task of another namespace, and a
    # close writes only over an open one.
    "decision sample named task": lambda c: decision_strata_store.task("acme", "policies", "t1"),
    # A labeller acts only on a set they hold a claim on, and a claim seats a labeller by
    # the claims read after its own.
    "decision label sets": lambda c: decision_strata_store.set_rows(
        "acme", "policies", "t1", ["s1"]
    ),
    "decision label item": lambda c: decision_strata_store.item_set_rows(
        "acme", "policies", "t1", "i1"
    ),
    "decision label held": lambda c: decision_strata_store.held_by(
        "acme", "policies", "t1", "ana@example.com", "labelling", after="", limit=21
    ),
    "decision label scan": lambda c: decision_strata_store.claim_scan(
        "acme", "policies", "t1", kind="labelling", labeller="ana@example.com", seed=7
    ),
    # Whether a close settles an answer report is decided on the label it reads.
    "answer label lookup": lambda c: feedback_store.label_of(
        "acme", "assistant-" + "0" * 32, "ada@example.com", retention=365
    ),
    # A grant of a collection to the public confirms only its caller's own dry run, and
    # never a collection whose directory row says restricted.
    "public grant confirm's dry run record": lambda c: public_previews.recorded(
        "acme",
        "col-launch",
        "a" * 64,
        "human:ana",
        ch=c,  # type: ignore[arg-type]
    ),
    "public grant classification": lambda c: public_grant.stored_restricted("acme", "col-launch"),
    # The confirm's hash: the collection's grants, label settings and lapsing removals.
    "public grant hash": lambda c: public_grant.stored_hash("acme", "col-launch"),
    # The person stores a mail source's personal-mailbox guard reads, and the card whose
    # mailboxes each claim decides.
    "mail guard provisioning addresses": _scim_addresses,
    "mail guard account addresses": lambda c: alias_rows.held_by_accounts(
        "acme", ["ada@example.com"]
    ),
    "mail guard released account addresses": lambda c: alias_rows.released_by_accounts(
        "acme", ["ada@example.com"]
    ),
    "mail guard alias addresses": lambda c: alias_rows.addresses_named("acme", ["ada@example.com"]),
    "mail guard address history": lambda c: person_addresses.held([("acme", "a" * 64)]),
    "mail guard keep-out hashes": lambda c: speaker_suppressions.email_hashes_held(
        "acme",
        ["a" * 64],
        ch=c,  # type: ignore[arg-type]
    ),
    "source card mail fields": lambda c: catalog.read_mail("acme", "docs", [("notes", "s1")], ch=c),  # type: ignore[arg-type]
    # A declassification's confirm widens exactly the rows its selection reads, and a
    # reviewed confirm settles the writes these read.
    "declassify selection": lambda c: declassify_store.select(
        "acme",
        "team",
        declassify_store.Selector(run="r1"),
        entries=["legal#0"],
        removals=["legal#0:public"],
        cap=11,
    ),
    "reviewed declared writes": lambda c: declassify.reviewed_writes("acme", "team", "r1", cap=10),
}


# The funnels whose store the unit suite stands in for in every other test
# (`tests/unit/conftest.py`), by the marker that keeps the real one.
_STOOD_IN = {
    "mail guard address history": pytest.mark.address_history,
    "source card mail fields": pytest.mark.source_controls,
}


@pytest.mark.registry_rows  # the registry's own reads are the statements
@pytest.mark.parametrize("self_service", [True, False])
async def test_the_registry_reads_of_a_repository_namespace_are_decision_reads(
    monkeypatch: pytest.MonkeyPatch, self_service: bool
) -> None:
    """Whether a namespace is a repository's admits or refuses platform or org admin
    authority on it and decides whether a retired repository's ref rows are deleted: the
    point read and the read of an org's namespaces are current and send the condition
    cache off, with self-service on and for the gate's read with it off."""
    client = _SettingsRecorder()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr("server.settings.settings.code_self_service_enabled", self_service)
    off_too = not self_service
    assert not await repo_registry.registered("acme", "code-gone", self_service_off_too=off_too)
    assert not await repo_registry.registered_namespaces("acme", self_service_off_too=off_too)
    assert len(client.sent) == 2
    for _sql, sent in client.sent:
        assert (sent["use_query_condition_cache"], sent["select_sequential_consistency"]) == (0, 1)
    assert not ch.decision_reads_var.get()


# An operator entry: with no registry row, `live_row` answers None for it.
_ENTRY = SimpleNamespace(org="acme", namespace="code-app", source="config")


async def _registry_snapshot(client: _SettingsRecorder) -> None:
    """The read of the registry's rows into the snapshot a process serves."""
    with pytest.MonkeyPatch.context() as patch:
        # Set to itself, so the context restores the stamp the read writes.
        patch.setattr(repo_registry, "_LOADED_AT", repo_registry._LOADED_AT)
        assert await repo_registry.read_registry(client)


async def _tracker_active_store(client: _SettingsRecorder) -> None:
    """The keyed read of the store a tracker binding reads, past this process's copy."""
    tracker_registry.forget_active("acme", "issues")
    try:
        await tracker_registry.active_store("acme", "issues")
    finally:
        tracker_registry.forget_active("acme", "issues")


async def _page_entry_retirement(client: _SettingsRecorder) -> None:
    """A page entry's retirement: the count of its live row, then the insert that selects
    the row again and writes it inactive."""
    record = client.query_one

    async def live(
        sql: str, params: Any = None, settings: dict[str, Any] | None = None, **kw: Any
    ) -> dict[str, Any]:
        await record(sql, params, settings, **kw)
        return {"n": 1}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_one", live)
        assert await retire.deactivate_registry_row(client, "acme", "code-app")
    assert [sql.split()[0] for sql, _ in client.sent] == ["SELECT", "INSERT"]


async def _branch_entry_directory_row(client: _SettingsRecorder) -> None:
    """The directory row of the entry a branch is added from, read for the access the
    branch takes; the classification snapshot answers with no statement, and the entry's
    registry row is the caller's to read (none here)."""

    async def unrestricted(org: str, namespace: str) -> bool:
        return False

    entry = repo_registry.row_to_config({"org": "acme", "namespace": "code-app", "repo": "o/x"})
    asked = CodeRepoAddBranchInput(
        org="acme", namespace="code-app", branch="dev", inherits_trunk_access=False
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(namespace_classification, "is_restricted", unrestricted)
        await repo_admin._taken_from(asked, entry, None)
    assert "loom.namespaces" in client.sent[-1][0]


async def _repository_directory_row(client: _SettingsRecorder) -> None:
    """The directory row the repository handlers decide by."""
    await repo_admin._directory_row(client, "acme", "code-app")
    assert "loom.namespaces" in client.sent[-1][0]


# The registry's other reads that decide, each driven against the recording client, and
# whether the function reads at sequential consistency itself.
REGISTRY_READS: dict[str, tuple[Callable[[_SettingsRecorder], Awaitable[Any]], bool]] = {
    # The repository cap admits or refuses an add on it.
    "repository count": (lambda c: repo_registry.active_count("acme", c), False),
    # `code.repo.set_access` refuses a removed branch on it, or writes its next version;
    # `code.repo.add_branch` refuses on it, or seals the branch's row from its token.
    "row an access change replaces and a branch add opens": (
        lambda c: repo_registry.live_row(_ENTRY, c),
        True,
    ),
    # A registration takes a name back restricted by it, `code.repo.set_access` holds a
    # write to it and finds a branch's access in it, and a retirement is refused by it.
    # Each caller that decides access reads it in order, under its claims or its own
    # `sequential_reads()`.
    "directory row the repository handlers decide by": (_repository_directory_row, False),
    # `code.repo.add_branch` registers the branch restricted or closed by it, and reads
    # it in order itself: its first read holds no claim.
    "directory row a branch takes its entry's access from": (
        _branch_entry_directory_row,
        True,
    ),
    # The registrar registers, opens, narrows or widens the namespace's directory row by
    # it, under claims that make the read current
    # (`tests/unit/test_registry_narrow_only.py`).
    "row a directory write follows": (lambda c: code_registry._access_row(_ENTRY, c), False),
    # The authorization gate reads the snapshot before it asks `registered`, and the
    # vocabulary reconcile pass names the retired repositories from it; a caller that
    # needs it current reads it under its own `sequential_reads()`.
    "snapshot": (_registry_snapshot, False),
    # A short answer leaves a repository listed whose namespace the removal then erases.
    # The removal's account claim makes both statements current.
    "retirement of a page entry": (_page_entry_retirement, False),
    # A host's sweeps remove the mirror, checkouts and caches of an entry it leaves out.
    "active rows a sweep keeps": (lambda c: mirrors._active_entries("mirror sweep"), False),
    # Every tracker request serves from the store this read names, and a retired binding's
    # namespaces serve nothing; it reads in order itself.
    "store a tracker binding reads": (_tracker_active_store, True),
}


@pytest.mark.parametrize("read", sorted(REGISTRY_READS))
async def test_a_registry_read_that_decides_sends_the_cache_off(
    read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each statement of a registry read that admits, refuses, retires or lists what is
    kept sends the condition cache off, and reads at sequential consistency where the
    function asks for it itself."""
    drive, current = REGISTRY_READS[read]
    client = _SettingsRecorder()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    await drive(client)
    assert client.sent, "the read sent no statement"
    for sql, sent in client.sent:
        assert sent.get("use_query_condition_cache") == 0, sql
        assert sent.get("select_sequential_consistency") == (1 if current else None), sql
    assert not ch.decision_reads_var.get()


@pytest.mark.claim_cap  # the grant cache reads through its own statement here
@pytest.mark.page_documents  # a copy's row read is a decision statement too
@pytest.mark.review_gate  # exercise the namespace rule read instead of the all-off fixture
@pytest.mark.parametrize(
    "funnel", [pytest.param(f, marks=_STOOD_IN.get(f, ())) for f in sorted(FUNNELS)]
)
async def test_every_statement_of_a_decision_funnel_sends_the_cache_off(
    funnel: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _SettingsRecorder()
    for module in (
        "server.core.ch",
        "server.core.idempotency",
        "server.auth.scim",
        "server.auth.alias_rows",
    ):
        monkeypatch.setattr(f"{module}.get_client", lambda: client)
    await FUNNELS[funnel](client)
    assert client.sent, "the funnel sent no statement"
    on = [sql for sql, sent in client.sent if sent.get("use_query_condition_cache") != 0]
    assert on == [], on
    assert not ch.decision_reads_var.get()


async def test_the_feed_retention_binding_a_run_reads_first_keeps_the_condition_cache() -> None:
    """No statement with a JOIN reads `feed_retention`, so the binding a run reads first is
    a plain read, and a repository that follows no source sends no setting a record server
    older than the condition cache refuses. A repository that follows a source reads the
    server's version, also a plain read, and with a window that starts after the cut-off
    reads which of its streams hold rows as a decision, before any request."""
    client = _SettingsRecorder()
    binding: dict[str, Any] = {}

    async def query_one(sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        await client.query_all(sql, params)  # recorded
        if "AS version" in sql:
            return {"version": "25.3.1.1"}
        return (binding or None) if "FROM feed_retention" in sql else None

    async def retention() -> tracker_feed.FeedRetention | None:
        return await tracker_feed._retention(client, "acme", "acme/widgets", 8, deletes=True)  # type: ignore[arg-type]

    source = KnowledgeSource(org="acme", namespace="docs", name="notes", kind="mcp", source_id="s1")
    controls = Controls("s1", retention_days=365, backfill_days=30)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(client, "query_one", query_one)
        assert await retention() is None
        [(sql, sent)] = client.sent
        assert "FROM feed_retention" in sql and "use_query_condition_cache" not in sent
        binding.update(source_namespace="docs", source_name="notes", source_id="s1")
        patch.setattr(tracker_feed.read_item, "source", AsyncMock(return_value=source))
        patch.setattr(tracker_feed.domain, "follows_retention", lambda src, repo: True)
        patch.setattr(
            tracker_feed.source_controls, "controls_for_turn", AsyncMock(return_value=controls)
        )
        patch.setattr(tracker_feed.legal_holds, "held_set", AsyncMock(return_value=EMPTY))
        bound = await retention()
    assert bound is not None and bound.cutoff is not None
    (_, first), (_, version), (sql, sent) = client.sent[1:]
    assert "use_query_condition_cache" not in first and "use_query_condition_cache" not in version
    assert "DISTINCT stream" in sql and sent.get("use_query_condition_cache") == 0


async def test_the_mirror_candidate_stream_keeps_the_condition_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stream reads under `sequential_reads()` and keeps the cache: a short stream loses
    hits but admits none, since every candidate it yields still passes the mirror's
    permission check."""
    client = _SettingsRecorder()
    monkeypatch.setattr(source_search.store, "get_client", lambda: client)
    monkeypatch.setattr(source_search.pg, "enabled", lambda: False)

    async def admits_none(batch: list[Any], *, chunks: bool = False) -> list[Any]:
        return []

    plan = SimpleNamespace(
        discovery_sources={("acl-mirror", "s1"): "docs"},
        discovery_reader=None,
        check=admits_none,
        discovery_keys=lambda: ["anyone"],
        failed=False,
        unread=False,
    )
    query = HybridSearchQuery("acme", ("docs",), "notes", [1.0], 2, tokens=["notes"])
    assert await source_search.collect_leg(plan, query, "semantic", limit=2) == []  # type: ignore[arg-type]
    assert not plan.failed
    [(_sql, sent)] = client.sent
    assert sent["select_sequential_consistency"] == 1
    assert "use_query_condition_cache" not in sent


# The calls that hand a statement to a ClickHouse client, or fetch one.
_SENDS = frozenset(
    {
        "query_one",
        "query_all",
        "query_all_sliced",
        "query_columns",
        "raw_bytes",
        "raw_stream",
        "execute",
        "insert",
        "_default_client",
        "get_client",
    }
)


def _sent_outside_read(source: str) -> list[tuple[str, int]]:
    """(name, line) of each call of `_SENDS` in `source` outside its function `_read`."""
    tree = ast.parse(source)
    inside: set[int] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name == "_read":
            inside = {id(node) for node in ast.walk(fn)}
    assert inside, "the module has no _read"
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in inside:
            continue
        f = node.func
        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
        if name in _SENDS:
            found.append((name, node.lineno))
    return found


def test_every_statement_of_the_held_steps_is_sent_by_their_one_read() -> None:
    """`steps_held._read` enters the decision block, and no other call of the module hands
    a statement to a ClickHouse client or fetches one, so every ClickHouse statement of the
    module is a decision statement, one no funnel above reaches included. The scan reads
    the module's own source. It does not see a statement another module's function sends,
    a statement text built here and sent elsewhere, nor a client's method handed on by
    reference and called under another name."""
    assert _sent_outside_read(Path(steps_held.__file__).read_text()) == []


def test_the_scan_of_the_held_steps_names_a_statement_sent_past_the_read() -> None:
    """A listed call outside `_read` is named whether it is written as a client's method
    or as a bare name."""
    source = (
        "async def _read(ch, sql):\n"
        "    return await ch.query_all(sql)\n"
        "\n"
        "async def held(ch, sql):\n"
        "    return await ch.query_all(sql)\n"
        "\n"
        "async def sliced(sql):\n"
        '    return await query_all_sliced(_default_client(), sql, {}, "k")\n'
    )
    assert _sent_outside_read(source) == [
        ("query_all", 5),
        ("query_all_sliced", 8),
        ("_default_client", 8),
    ]


def test_the_scan_of_the_held_steps_names_a_columnar_and_a_raw_read_past_the_read() -> None:
    """The client's columnar read and its raw read hand a statement to ClickHouse too."""
    source = (
        "async def _read(ch, sql):\n"
        "    return await ch.query_all(sql)\n"
        "\n"
        "async def held(ch, sql):\n"
        "    await ch.query_columns(sql)\n"
        "    return await ch.raw_bytes(sql)\n"
    )
    assert sorted(_sent_outside_read(source)) == [("query_columns", 5), ("raw_bytes", 6)]
