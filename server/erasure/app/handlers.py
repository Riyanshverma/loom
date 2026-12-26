"""Erasure plane handlers — the four `erasure.*` ops. They validate the
request and authorize the caller against its scope, then delegate: the saga
engine (steps, checkpoints, resume, residue census) lives in
`server.erasure.app.saga`; export, status and list read the erasure
store directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast

import pydantic

from server.auth import aliases, authz, machines, pg_service_accounts, sharing
from server.auth import context as auth_context
from server.auth.directory import ClassificationUnavailable, repositories_read_once
from server.auth.fail_closed import note_answered_unverified, noting_failures
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView, admits_org_wide
from server.code.app.audit_names import listed_namespaces
from server.core import audit_label, ch, mode_steps, pg, request_work
from server.core.ch_params import has_one_of, one_of
from server.core.cursors import decode_bound_cursor, encode_bound_cursor, not_issued
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import (
    BACKEND_NOT_NOW,
    AuthInsufficientError,
    BackendUnavailableError,
    NamespaceNotFoundError,
    OverloadedError,
    ValidationError,
    unverified_class,
)
from server.core.hashing import valid_unicode
from server.core.key_range import key_json
from server.core.listed_names import quoted_name
from server.core.naming import RESERVED_REFUSED, sent_name_refusal
from server.core.principals import COLLECTION_PREFIX, personal_name
from server.core.read_envelope import NextCall
from server.erasure.api.erasure import (
    AddedOutcome,
    CopyReachedOut,
    ErasureExportInput,
    ErasureExportOutput,
    ErasureExportSection,
    ErasureListInput,
    ErasureListOutput,
    ErasureListRow,
    ErasureRequestInput,
    ErasureRequestOutput,
    ErasureStatus,
    ErasureStatusInput,
    ErasureStatusOutput,
    HeldDerived,
    MemoriesWrittenLeft,
    OwnerNotice,
    SourceWithoutReader,
    SpeakerReceiptId,
    SpeakerReceiptMirror,
    WaitingOnHold,
)
from server.erasure.app import (
    hold_waits,
    label_reach,
    person_export,
    speaker_added,
    speaker_derived,
    speaker_saga,
)
from server.erasure.app.saga import (
    audit_namespace,
    begin_erasure,
    run_erasure_detached,
    run_saga,
    saga_session,
)
from server.erasure.app.saga_steps import folded_spellings
from server.erasure.app.speaker_authz import SagaScope, saga_view
from server.erasure.domain import export_pages
from server.erasure.domain.failure_reason import caller_audit_subject, shown_reason
from server.erasure.domain.owner_notices import NoticeRecord, cut_of, notices_of
from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.receipts import (
    COPIES_REACHED,
    HELD_OUTSIDE,
    REACHED_AT,
    codes_only,
    outside_left,
    reached_namespaces,
    reached_stamp,
)
from server.erasure.domain.scope_sentences import (
    ADDED_NAMESPACES_LABEL,
    DERIVED_LINE,
    HELD_SENTENCE,
    OUTSIDE_LINE,
    SCOPE_SENTENCES,
    UNATTRIBUTED_CLAUSE,
    USER_ERASURE_SENTENCE,
    requester_view,
)
from server.erasure.domain.scopes import (
    PERSON_DERIVED_MIGRATION,
    SESSION_ERASURE_MIGRATION,
    SPEAKER_ERASURE_MIGRATION,
    SPEAKER_SCOPE_EMAILS,
    SPEAKER_SCOPE_EMAILS_BY_PATH,
    SPEAKER_SCOPE_HELD,
    SPEAKER_SCOPE_HELD_BY_PATH,
    SPEAKER_SCOPE_NAMESPACES,
    SpeakerScope,
    hashed_identifiers,
    held_speaker_namespaces,
    names_ignored_keys,
    names_purge,
    names_reserved,
    only_reserved,
    parse_namespace_list,
    parse_session_scope,
    parse_speaker_scope,
    read_speaker_scope,
    scope_namespaces,
    shown_scope,
    speaker_fence_of,
    speaker_summary_of,
    summary_of_scope,
)
from server.erasure.store import exports as erasure_exports
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import pg_ledger as erasure_pg_ledger
from server.erasure.store import writes_left
from server.erasure.store.ledger import REACHED_NAMESPACES
from server.erasure.store.rows import RequestStatusRow
from server.erasure.store.stamped import may_have_tombstoned
from server.identity.app.policy_gate import gate_row
from server.insights.app import export_receipts
from server.knowledge.app import removal_requests
from server.knowledge.app.sources_unread import sources_without_reader
from server.memory.app.copy_rule_audit import readable_sources, scoped_ledger_row
from server.memory.app.provenance import session_owner, writer_actor
from server.memory.domain.sensitivity import reads_high
from server.observability import audit, degradations
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)


def _scope_for_reader(auth: AuthInfo | None, scope_type: str, scope_value: str) -> str:
    """A saga's scope as its reader gets it: whole to a platform admin, the only reader of
    a mirror's saga; without its mirrors (`shown_scope`) to everyone else; a speaker
    scope as its summary to every reader."""
    if authz.is_platform_admin(auth) and scope_type != "speaker":
        return scope_value
    return shown_scope(scope_type, scope_value)


async def _admin_of_scope_namespace(input: ErasureRequestInput) -> bool:
    """Whether the caller is ADMIN on the one namespace a namespace or session scope names
    (a scoped token's ns_roles entry is its ceiling there); False for another scope."""
    if input.scope_type == "namespace":
        return await authz.row_in_scope(input.org, input.scope_value, Role.ADMIN)
    if input.scope_type == "session":
        namespace = parse_session_scope(input.scope_value).namespace
        return await authz.row_in_scope(input.org, namespace, Role.ADMIN)
    return False


async def _refuse_hidden_namespace(input: ErasureRequestInput, auth: AuthInfo) -> None:
    """An org admin's org-wide view erases a namespace, a session or a namespace list only
    where an org-wide read shows every namespace it names
    (`auth_context.org_wide_read_shows`). One the read hides
    (a restricted namespace it holds no grant and claim for, a namespace whose default
    label it does not hold, a repository its reach does not cover) refuses the whole
    request, before any saga, with the 404 `namespace.adopt`
    answers an unknown name with. That 404 names no reason, though an unknown name's
    erasure is admitted, so it tells a hidden name from a missing one. No namespace saga
    is left that its requester cannot read; a session saga's status still asks admin of
    the namespace of anyone but the session's owner. Only the names sent are read, and a
    name refused for sure is refused whatever else could not be read. Otherwise a
    restricted namespace's direct grant, the restricted set or the grant behind a
    namespace a default label names that could not be read answers a retryable 403 that
    names no classification, as the gate's own refusal does,
    and the repository registry or a repository's cached grant map that could not be read
    the gate's 503. A user erasure reaches every namespace, and a collection is erased
    though not read."""
    names = scope_namespaces(input.scope_type, input.scope_value)
    gate = authz.CachedGate(auth, input.org)
    unverified = False
    # A store that could not be read: raised once no name is refused for sure, and after
    # the retryable 403 of a name left undecided.
    outage: ClassificationUnavailable | BackendUnavailableError | None = None
    with repositories_read_once(names):
        for ns in names:
            try:
                shown = await auth_context.org_wide_read_shows(gate, ns)
            except (ClassificationUnavailable, BackendUnavailableError) as e:
                outage = e
                continue
            if shown is None:
                unverified = True
            elif not shown:
                raise NamespaceNotFoundError(
                    f"{quoted_name(ns)} is not a namespace of org {quoted_name(input.org)}"
                )
    if unverified:
        note_answered_unverified()
        raise AuthInsufficientError(
            f"cannot erase in {quoted_name(input.org)}: Loom could not tell which namespaces "
            "this caller may read; retry",
            **unverified_class("AUTH_INSUFFICIENT", True),
        )
    if isinstance(outage, ClassificationUnavailable):
        raise BackendUnavailableError(
            "the repository registry could not be read", operation="code_repos"
        ) from outage
    if outage is not None:
        raise outage


async def require_session_rollout() -> None:
    """A `session` scope is written only once every live replica runs the migration that
    knows it: a build before it refuses the scope type on every ledger read (rolling-upgrade
    rule 3). Until then a retryable 503."""
    if not await machines.fleet_at(ch.get_client(), SESSION_ERASURE_MIGRATION):
        raise OverloadedError(
            "not every replica erases a session yet; retry once the rollout is done",
            retry_after_s=30,
        )


async def _require_preview_rollout(
    input: ErasureRequestInput,
    migration: int,
    holds: Callable[[str, SpeakerScope], Awaitable[bool]],
) -> None:
    """A confirmation whose preview record holds a row `holds` finds, in any state, is
    accepted only once every live replica runs `migration`; until then a retryable 503
    `rollout_incomplete`, nothing erased, while the preview is served. The record is read
    only while the fleet is behind."""
    if await machines.fleet_at(ch.get_client(), migration):
        return
    scope = parse_speaker_scope(input.scope_value)
    if scope.preview_id and await holds(input.org, scope):
        raise machines.rollout_refusal()


async def require_derived_rollout(input: ErasureRequestInput) -> None:
    """A preview record holding a derived document, memory or shadow row, other than a
    decision (a kept row's earlier versions are scrubbed too), waits for the step that
    judges them (`PERSON_DERIVED_MIGRATION`): a build before it would resume the saga
    without `speaker.derived` and pass its census with the rows left."""
    await _require_preview_rollout(input, PERSON_DERIVED_MIGRATION, speaker_derived.holds_derived)


async def require_per_item_rollout(input: ErasureRequestInput) -> None:
    """A preview record holding a per-item derived row (one stored in a mirror, whose label
    carries items, or built from a copy behind a mirror line), or one of the person's
    copies behind a mirror line the request includes (a `mirror` row), waits until every
    replica tells such rows apart and erases those copies as sources
    (`PERSON_PER_ITEM_MIGRATION`): a build before it would count the row in the receipt's
    derived figures, record it outside its reach for any admin to list, and keep a row
    built from a copy its request includes."""
    await _require_preview_rollout(input, PERSON_PER_ITEM_MIGRATION, speaker_derived.holds_per_item)


async def require_reference_rollout() -> None:
    """A request's `reference` is stored only once every live replica keeps it: a build
    before the migration would drop it on its next checkpoint of the saga."""
    if not await machines.fleet_at(ch.get_client(), SPEAKER_ERASURE_MIGRATION):
        raise OverloadedError(
            "Not every Loom replica stores an erasure's reference yet; retry in a minute, "
            "or send the request without a reference.",
            retry_after_s=30,
        )


def _require_encodable_names(input: ErasureRequestInput) -> None:
    """Refuse a request whose `session` or `namespace_list` scope spells, inside its own
    JSON, a name holding a lone surrogate: no stored row holds one and no statement can
    bind it, so its saga could not finish. The request is checked, not the scope parsers:
    they also read a stored saga's scope, which stays readable so its saga can end."""
    if input.scope_type == "session":
        session = parse_session_scope(input.scope_value)
        names = [session.namespace, session.session_id]
    elif input.scope_type == "namespace_list":
        names = parse_namespace_list(input.scope_value)
    elif input.scope_type == "speaker":
        scope = parse_speaker_scope(input.scope_value)
        names = [
            *scope.namespaces,
            *scope.emails,
            *scope.slack_user_ids,
            *scope.speaker_names,
            *scope.upstream_ids,
            *scope.mirrors,
        ]
        # Every address the scope names: the saga hashes each one before it writes.
        for by_uri in (scope.selection, scope.titles):
            names += [u for docs in by_uri.values() for u in docs]
        names += [
            x for docs in scope.selection.values() for labels in docs.values() for x in labels
        ]
    else:
        return  # the scope value is the name itself, which the model refuses
    if not all(valid_unicode(name) for name in names):
        raise ValidationError(
            "`scope_value` names a namespace or session id holding a lone surrogate (half "
            "of a UTF-16 pair), which UTF-8 cannot encode",
            field="scope_value",
        )


async def handle_erasure_request(input: ErasureRequestInput) -> ErasureRequestOutput:
    _require_encodable_names(input)
    # Scope-specific authz beyond the wire-level WRITER check: erasure needs
    # admin on the target. namespace and session scopes → ADMIN on the namespace;
    # user_id and namespace_list span namespaces → the org-wide view.
    auth = auth_context.current_auth()
    if input.scope_type == "speaker":
        return await _request_speaker(input, auth)
    # Only a platform admin's token names a reserved name; with auth off nobody does.
    if names_reserved(input.scope_type, input.scope_value) and not authz.is_platform_admin(auth):
        refused = f"{RESERVED_REFUSED}: only a platform admin erases one"
        raise AuthInsufficientError(
            authz.unwielded_note(refused, authz.wielding_admits(auth), auth)
        )
    if auth is not None:
        # A platform admin erases any scope: the role alone decides, reading no gate.
        allowed = authz.is_platform_admin(auth) or await _admin_of_scope_namespace(input)
        if not allowed and authz.org_wide_admin(auth, input.org):
            await _refuse_hidden_namespace(input, auth)
            allowed = True
        if not allowed:
            target = ""
            if input.scope_type in ("namespace", "session"):
                named = scope_namespaces(input.scope_type, input.scope_value)[0]
                target = f"admin on the target {quoted_name(named)}, "
            raise AuthInsufficientError(
                authz.unwielded_note(
                    f"erasure on scope_type={input.scope_type!r} requires {target}an org admin "
                    f"of org {quoted_name(input.org)} signed in itself, or a platform admin; "
                    f"principal {quoted_name(auth.subject)} doesn't have it",
                    authz.wielding_admits(auth),
                    auth,
                )
            )
    if input.scope_type == "session":
        await require_session_rollout()
    if input.reference:
        await require_reference_rollout()
    await hold_waits.require_holds_rollout(input.org, input.scope_type, input.scope_value)

    ignored = _removed_purge(input)
    async with saga_session():
        detail = ""
        if input.scope_type in ("namespace", "namespace_list"):
            detail = await label_reach.plan_detail(
                input.org, scope_namespaces(input.scope_type, input.scope_value)
            )
        input, row, erasure_id, now = await begin_erasure(input, detail=detail)
        out = await run_saga(
            input=input,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=set(),
        )
    out.ignored_args = ignored
    if input.scope_type == "user_id":
        out.memories_written_left, out.memories_written_left_truncated = await _written_left(
            "erasure.request", input.org, input.scope_value
        )
    if row.get("mirror_marked"):
        return ErasureRequestOutput.model_validate(codes_only(out.model_dump()))
    # Sequential: the saga wrote its hold rows moments ago, perhaps on another replica.
    with ch.sequential_reads():
        held = await _hold_fields(
            "erasure.request", input.org, [(erasure_id, input.scope_type, input.scope_value)]
        )
    if (fields := held.get(erasure_id)) is not None:
        _set_hold_fields(out, fields)
    return out


async def _request_speaker(
    input: ErasureRequestInput, auth: AuthInfo | None
) -> ErasureRequestOutput:
    """A speaker erasure: authorized and checked against its preview before anything is
    written, then registered and run detached (it outlives any call); the answer is the
    saga's id, `in_progress`."""
    # Before prepare, which loses model_fields_set and stores the scope without the keys.
    ignored = [*_removed_purge(input), *names_ignored_keys(input.scope_value)]
    reach = await speaker_saga.authorize(input, auth)
    detail = speaker_saga.registered_detail(auth, reach)
    await require_derived_rollout(input)
    await require_per_item_rollout(input)
    # Before the request's read: a failed registration hands back what that read found.
    started_s = int(time.time())
    report = None
    if input.report_id:
        namespaces = parse_speaker_scope(input.scope_value).namespaces
        report = await removal_requests.report_for_erasure(input.org, namespaces, input.report_id)
    input = await speaker_saga.prepare(
        input,
        decisions_reach=reach,
        report=("", "") if report is None else (report["namespace"], report["report_id"]),
    )
    erasure_id = await _run_for_report(input, report, started_s, detail)
    with ch.sequential_reads():
        row = await erasure_ledger.fetch_request_status(erasure_id)
    return ErasureRequestOutput(
        erasure_id=erasure_id,
        status="in_progress",
        steps=[],
        requested_at=row["requested_at"] if row is not None else datetime.now(UTC),
        ignored_args=ignored,
    )


async def _run_for_report(
    input: ErasureRequestInput, report: dict[str, Any] | None, started_s: int, detail: str
) -> str:
    """Register and start the saga with its first `detail`; a removal request it answers
    is taken for it first, under the saga's id, and handed back as it was read after
    `started_s` when the registration fails."""
    if report is None:
        return await run_erasure_detached(input, detail=detail)
    erasure_id = str(uuid.uuid4())
    await removal_requests.take_for_erasure(report, erasure_id)
    try:
        return await run_erasure_detached(input, erasure_id=erasure_id, detail=detail)
    except Exception:
        await removal_requests.release_for_erasure(report, erasure_id, started_s)
        raise


async def speaker_status_as_caller(erasure_id: str) -> ErasureStatusOutput | None:
    """`erasure.status` of a speaker saga as the current caller reads it
    (`_authorize_status_read` decides); None when it is not found, not readable to the
    caller, or no speaker saga. Read with sequential consistency: a removal request
    decides on it right after its own write, while the saga may complete on another
    replica."""
    with ch.sequential_reads():
        out = await handle_erasure_status(ErasureStatusInput(erasure_id=erasure_id))
    return out if out.found and out.scope_type == "speaker" else None


def _removed_purge(input: ErasureRequestInput) -> list[str]:
    """`["purge"]` when the request sent the removed field, or a namespace list's object
    carries it: every erasure deletes, whatever it says."""
    in_list = input.scope_type == "namespace_list" and names_purge(input.scope_value)
    return ["purge"] if "purge" in input.model_fields_set or in_list else []


async def erase_session(
    org: str, namespace: str, session_id: str, *, requester: str
) -> ErasureRequestOutput:
    """The erasure of one session's raw turns, for an op that deletes a session (its
    caller authorized the delete). Refused with a retryable 503 until every replica knows
    the scope (`require_session_rollout`)."""
    input = ErasureRequestInput(
        org=org,
        scope_type="session",
        scope_value=json.dumps({"namespace": namespace, "session_id": session_id}, sort_keys=True),
        requester=requester,
    )
    await require_session_rollout()
    async with saga_session():
        input, row, erasure_id, now = await begin_erasure(input)
        return await run_saga(
            input=input,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=set(),
        )


async def erase_namespace(org: str, namespace: str, *, requester: str) -> ErasureRequestOutput:
    """An erasure of one namespace, as a one-name `namespace_list` scope, for an op
    that deletes it with what it holds (`collection.delete`, whose transport checked
    admin on it)."""
    input = ErasureRequestInput(
        org=org,
        scope_type="namespace_list",
        scope_value=json.dumps({"namespaces": [namespace]}),
        requester=requester,
    )
    await hold_waits.require_holds_rollout(org, input.scope_type, input.scope_value)
    async with saga_session():
        detail = await label_reach.plan_detail(org, [namespace])
        input, row, erasure_id, now = await begin_erasure(input, detail=detail)
        out = await run_saga(
            input=input,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=set(),
        )
    return (
        ErasureRequestOutput.model_validate(codes_only(out.model_dump()))
        if row.get("mirror_marked")
        else out
    )


def _serialize_row(row: Mapping[str, object]) -> dict[str, object]:
    """Bytes decoded; datetimes, UUIDs and Decimals stay for Pydantic's JSON dump."""
    return {
        k: v.decode("utf-8", errors="replace") if isinstance(v, bytes) else v
        for k, v in row.items()
    }


# ============================================================
# erasure.export
# ============================================================

# A section's page: its rows as served, and the position of its next page (None: the last).
_Page = tuple[list[dict[str, object]], dict[str, Any] | None]
# A per-user section's page within one subject: its rows and the key of its last row while
# more follow; an empty key reads the subject again from its first row.
_KeyPage = tuple[list[dict[str, object]], tuple[Any, ...] | None]


@dataclass(frozen=True)
class _Export:
    """What every section of one export call reads by."""

    request: ErasureExportInput
    shown: erasure_exports.Shown
    as_of: datetime  # naive UTC: the instant the first page answered as of
    # The scopes the per-user sections read, in turn: the export's own, or the Loom user
    # ids of an org-wide person export.
    subjects: tuple[tuple[str, str], ...]
    person: person_export.Person | None = None

    @property
    def org(self) -> str:
        return self.request.org

    @property
    def limit(self) -> int:
        return self.request.section_limit


def _page(rows: Sequence[Any], limit: int, key: erasure_exports.Key) -> _KeyPage:
    """A read of `limit + 1` rows cut to its page (`page_cut`) and serialized."""
    kept, after = erasure_exports.page_cut(rows, limit, key)
    return [_serialize_row(r) for r in kept], after


async def _export_memory(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned: bool,
    limit: int,
    shown: erasure_exports.Shown,
    after: Sequence[Any] | None = None,
) -> _KeyPage:
    # Under Postgres the authority's heads: ClickHouse may trail it.
    read = erasure_exports.export_memory_heads if pg.enabled() else erasure_exports.export_memory
    rows = await read(
        org,
        scope_type,
        scope_value,
        include_tombstoned=include_tombstoned,
        limit=limit + 1,
        shown=shown,
        after=after,
    )
    return _page(rows, limit, erasure_exports.MEMORY_KEY)


# The label columns a memory row is read with, for its audit row alone (`_audit_high_rows`).
_MEMORY_LABEL = ("input_namespaces", "label_set_id", "reach_removed")
# Conversation rows carry no label; their text decides, as for raw evidence.
_CONVERSATION_TEXT = ("content", "reasoning", "metadata")
_THREAD_TEXT = ("title", "metadata")
_MEMORY_SUBJECT = {"memory_key": "memory_key", "memory_id": "memory_id", "version": "version"}
# The sections whose rows can be high: memories (a person's derived memories, quoting
# decisions and added rows too) and conversation text. Each maps the fields of a high
# row's `memory.sensitive_read` subject to the row's fields that hold them: a person's
# derived rows and quoting decisions hold the memory's key as `key`.
_HIGH_SUBJECTS: dict[str, Mapping[str, str]] = {
    "memory": _MEMORY_SUBJECT,
    "derived_rows": _MEMORY_SUBJECT | {"memory_key": "key"},
    "decisions": _MEMORY_SUBJECT | {"memory_key": "key"},
    "added_rows": _MEMORY_SUBJECT,
    "conversations": {"agent": "agent", "thread_id": "thread_id", "msg_id": "msg_id"},
    "conversation_threads": {"agent": "agent", "thread_id": "thread_id"},
}


async def _audit_high_rows(
    org: str, rows: list[dict[str, object]], subject: Mapping[str, str], *, labelled: bool
) -> None:
    """The export serves high rows on purpose; each one it serves is audited as a key read
    is, its subject's fields read from the row's fields `subject` names, and with
    `labelled`, a memory section's row, with its label (`audit_label.subject_field`): the
    other sections' rows carry no label columns."""
    by_ns: dict[str, list[dict[str, object]]] = {}
    for r in rows:
        if r.get("sensitivity") == "high":
            audited = {name: r[field] for name, field in subject.items()}
            labels = audit_label.subject_field(r) if labelled else {}
            by_ns.setdefault(str(r["namespace"]), []).append({**audited, **labels})
    for ns, subjects in by_ns.items():
        await audit.emit_many(
            "memory.sensitive_read",
            org=org,
            namespace=ns,
            actor=writer_actor("-"),
            subjects=subjects,
        )


async def _export_knowledge(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    limit: int,
    shown: erasure_exports.Shown,
    after: Sequence[Any] | None = None,
) -> _KeyPage:
    """The chunks of the scope's namespaces, or every chunk one user wrote."""
    # person-only: an erasure export returns the stored text whole
    rows = await erasure_exports.export_knowledge(
        org, scope_type, scope_value, limit=limit + 1, shown=shown, after=after
    )
    return _page(rows, limit, erasure_exports.KNOWLEDGE_KEY)


def _label_high(rows: list[dict[str, object]], fields: tuple[str, ...]) -> None:
    """Set `sensitivity` to 'high' on each row whose text reads as high, as a
    labelled memory row carries it, so the export audits it the same way."""
    for r in rows:
        r["sensitivity"] = "high" if any(reads_high(str(r[f])) for f in fields) else ""


async def _export_conversations(
    export: _Export, scope_type: str, scope_value: str, after: Sequence[Any] | None
) -> _KeyPage:
    """A page of turns: `section_limit` rows and the byte budget, whichever ends it
    first. A page that served nothing though rows were measured (written or deleted
    meanwhile) reads again from its own position."""
    turns, more = await erasure_exports.export_conversations(
        export.org,
        scope_type,
        scope_value,
        include_tombstoned=export.request.include_tombstoned,
        limit=export.limit,
        max_bytes=settings.erasure_export_conversation_max_bytes,
        as_of=export.as_of,
        shown=export.shown,
        after=after,
    )
    rows = [_serialize_row(r) for r in turns]
    # A turn can be megabytes long, so the check runs off the event loop.
    await asyncio.to_thread(_label_high, rows, _CONVERSATION_TEXT)
    if not more:
        return rows, None
    last = erasure_exports.CONVERSATION_KEY.of(turns[-1]) if turns else tuple(after or ())
    return rows, last


async def _export_threads(
    export: _Export, scope_type: str, scope_value: str, after: Sequence[Any] | None
) -> _KeyPage:
    # Under Postgres the thread heads: ClickHouse holds their projection.
    read = (
        erasure_exports.export_conversation_thread_heads
        if pg.enabled()
        else erasure_exports.export_conversation_threads
    )
    threads = await read(
        export.org,
        scope_type,
        scope_value,
        include_tombstoned=export.request.include_tombstoned,
        limit=export.limit + 1,
        shown=export.shown,
        after=after,
    )
    rows, last = _page(threads, export.limit, erasure_exports.THREAD_KEY)
    await asyncio.to_thread(_label_high, rows, _THREAD_TEXT)
    return rows, last


async def _export_agent_events(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    limit: int,
    shown: erasure_exports.Shown,
    after: Sequence[Any] | None = None,
    as_of: datetime | None = None,
) -> _KeyPage:
    rows = await erasure_exports.export_agent_events(
        org, scope_type, scope_value, limit=limit + 1, shown=shown, after=after, as_of=as_of
    )
    return _page(rows, limit, erasure_exports.LEDGER_KEY)


def _recorded_scope(org: str, scope_type: str, scope_value: str) -> str:
    """The scope an export's record keeps: a namespace list as the names the export read,
    `{"namespaces": [...]}`, as a saga's record keeps it, and a person's request as its
    preview, namespaces and identifier hashes, never an identifier in clear. The audit
    filter reads the names with ClickHouse JSON functions, which neither strip a name nor
    take a repeated key's last value as Python does, so the list as sent could name a
    namespace other than one the export read."""
    if scope_type == "speaker":
        scope = parse_speaker_scope(scope_value)
        recorded = {
            "preview_id": scope.preview_id,
            "namespaces": list(scope.namespaces),
            "identifiers": hashed_identifiers(org, scope),
        }
        return json.dumps(recorded, sort_keys=True)
    if scope_type != "namespace_list":
        return scope_value
    return json.dumps({"namespaces": scope_namespaces(scope_type, scope_value)})


async def _export_audit_log(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    limit: int,
    shown: erasure_exports.Shown,
    after: Sequence[Any] | None = None,
    as_of: datetime | None = None,
    earlier: Sequence[str] = (),
) -> _KeyPage:
    """Audit rows about this subject. A namespace scope filters by tag, each name of a
    list's; user_id scope filters by substring over the JSON `subject` blob (no native
    user_id column) — coarse but adequate for an export — less the rows naming one of
    `earlier`, the user ids read before it."""
    if scope_type != "user_id":
        rows = await erasure_exports.export_audit_namespaces(
            org,
            scope_namespaces(scope_type, scope_value),
            limit=limit + 1,
            shown=shown,
            after=after,
            as_of=as_of,
        )
    else:
        rows = await erasure_exports.export_audit_by_subject_substring(
            org,
            scope_value,
            limit=limit + 1,
            shown=shown,
            after=after,
            as_of=as_of,
            earlier=earlier,
        )
    return _page(rows, limit, erasure_exports.AUDIT_KEY)


async def _as_the_caller_reads(
    org: str, evt_rows: list[dict[str, object]], aud_rows: list[dict[str, object]]
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """The ledger and audit sections as the caller reads them: an audit row that names a
    labelled row only when the caller's label scope admits its label
    (`audit_label.served`), an erasure failure an older build wrote with the driver's text
    is cut, a copy's source is named only to a caller who reads it, with one check per
    source of both sections, and a repository group edit's members, or a trunk access
    change's branches, only to one `code.repos` lists them to."""
    shown = await audit_label.served(org, [str(r.get("subject")) for r in aud_rows])
    aud_rows = [r for r, kept in zip(aud_rows, shown, strict=True) if kept]
    events = [(str(r.get("event_type")), str(r.get("subject"))) for r in aud_rows]
    readable = await readable_sources(org, events, op="erasure.export", ledger_rows=evt_rows)
    listed = await listed_namespaces(org, events)
    ledger = [scoped_ledger_row(r, readable) for r in evt_rows]
    audited = [
        {
            **r,
            "subject": caller_audit_subject(
                event, subject, readable_sources=readable, listed_namespaces=listed
            ),
        }
        for r, (event, subject) in zip(aud_rows, events, strict=True)
    ]
    return ledger, audited


async def _user_rows(
    export: _Export, section: str, subject: int, after: Sequence[Any] | None
) -> _KeyPage:
    """One page of a per-user section within the subject at index `subject`."""
    org, limit, shown = export.org, export.limit, export.shown
    scope_type, scope_value = export.subjects[subject]
    if section == "memory":
        return await _export_memory(
            org,
            scope_type,
            scope_value,
            include_tombstoned=export.request.include_tombstoned,
            limit=limit,
            shown=shown,
            after=after,
        )
    if section == "knowledge":
        return await _export_knowledge(
            org, scope_type, scope_value, limit=limit, shown=shown, after=after
        )
    if section == "conversations":
        return await _export_conversations(export, scope_type, scope_value, after)
    if section == "conversation_threads":
        return await _export_threads(export, scope_type, scope_value, after)
    if section == "agent_events":
        rows, last = await _export_agent_events(
            org, scope_type, scope_value, limit=limit, shown=shown, after=after, as_of=export.as_of
        )
        ledger, _ = await _as_the_caller_reads(org, rows, [])
        return ledger, last
    # A row whose subject names several of a person's user ids (or one id inside
    # another) is served under the first of them alone.
    rows, last = await _export_audit_log(
        org,
        scope_type,
        scope_value,
        limit=limit,
        shown=shown,
        after=after,
        as_of=export.as_of,
        earlier=[value for _type, value in export.subjects[:subject]],
    )
    _, audited = await _as_the_caller_reads(org, [], rows)
    return audited, last


_SECTION_KEYS: dict[str, erasure_exports.Key] = {
    "memory": erasure_exports.MEMORY_KEY,
    "knowledge": erasure_exports.KNOWLEDGE_KEY,
    "conversations": erasure_exports.CONVERSATION_KEY,
    "conversation_threads": erasure_exports.THREAD_KEY,
    "agent_events": erasure_exports.LEDGER_KEY,
    "audit_log": erasure_exports.AUDIT_KEY,
}


async def _user_page(export: _Export, section: str, after: Mapping[str, Any] | None) -> _Page:
    """A per-user section's page: each subject's rows in turn, the position holding the
    key of the last row served (`k`) and, in a person's export, the user id whose rows
    it reads (`u`). A subject with no rows left passes to the next in the same call."""
    values = [value for _type, value in export.subjects]
    i, raw = 0, []
    if after is not None:
        raw = list(after["k"])
        if "u" in after:
            if after["u"] not in values:
                raise not_issued()
            i = values.index(after["u"])
    key = _SECTION_KEYS[section]

    def position(i: int, last: list[Any]) -> dict[str, Any]:
        return {"k": last} if export.person is None else {"u": values[i], "k": last}

    while i < len(values):
        rows, last = await _user_rows(export, section, i, key.load(raw) if raw else None)
        if last is not None:
            return rows, position(i, key_json(last))
        i, raw = i + 1, []
        if rows:
            return rows, (position(i, []) if i < len(values) else None)
    return [], None


async def _receipts_page(export: _Export, after: Mapping[str, Any] | None) -> _Page:
    """The read receipts of the scope the caller reads, as `audit.reads` decides who reads
    which: a namespace's, a list's names', a user's under every spelling the directory ties
    to it, or a person's identifiers in the namespaces the preview searched."""
    request = export.request
    org, scope_type, scope_value = request.org, request.scope_type, request.scope_value
    namespace = scope_value if scope_type == "namespace" else None
    names: list[str] | None = None
    people: list[str] | None = None
    if scope_type == "user_id":
        people = sorted({s.lower() for s in await aliases.spellings(org, scope_value)})
    elif export.person is not None:
        names = list(export.person.namespaces)
        people = await person_export.receipt_people(export.person)
    elif scope_type == "namespace_list":
        names = scope_namespaces(scope_type, scope_value)
    return await export_receipts.export_page(
        org,
        namespace=namespace,
        namespaces=names,
        people=people,
        as_of=export.as_of.replace(tzinfo=UTC),
        after=after,
        limit=export.limit,
    )


async def _section_page(export: _Export, section: str, after: Mapping[str, Any] | None) -> _Page:
    """One page of `section` from `after` (None: its first), each high row it serves
    audited as a read by key is."""
    if section == export_pages.RECEIPTS:
        return await _receipts_page(export, after)
    if section in export_pages.PERSON_SECTIONS:
        assert export.person is not None  # a person section is a `speaker` export's alone
        rows, nxt = await person_export.page(export.person, section, after, export.limit)
        page: _Page = (cast(list[dict[str, object]], rows), nxt)
    else:
        page = await _user_page(export, section, after)
    if subject := _HIGH_SUBJECTS.get(section):
        await _audit_high_rows(export.org, page[0], subject, labelled=section == "memory")
    if section == "memory":
        # Read for the audit rows alone: no reader is served a row's label columns.
        page = ([{k: v for k, v in r.items() if k not in _MEMORY_LABEL} for r in page[0]], page[1])
    return page


async def _export_shown(
    input: ErasureExportInput, auth: AuthInfo | None, *, users: Sequence[str]
) -> erasure_exports.Shown:
    """What an export may show its caller, applied in each read before its LIMIT, so a
    hidden row never takes the place of one the caller may see. The input carries no
    `namespace`, so the transport bound an org-only check. A namespace export is
    authorized against the namespace itself (a restricted one needs the two-factor ADMIN
    check). A user export spans every namespace of the org, and a namespace-list export
    names several: both need the org-wide view, and read less the restricted namespaces,
    the repositories its reach does not cover, the namespaces whose default label it does
    not hold and the collections this caller may not read (an org admin may erase what it
    may not read); the personal collections of `users` are theirs to have exported."""
    hidden: set[str] = set()
    # The collections the export may show; None: every one (no auth, a platform admin).
    readable_collections: list[str] | None = None
    if auth is not None:
        if input.scope_type == "namespace":
            try:
                await authz.check_authorized(
                    auth, Role.ADMIN, org=input.org, namespace=input.scope_value
                )
            except PermissionError as e:
                raise AuthInsufficientError(str(e)) from e
            if input.scope_value == "-":
                # The org's own audit rows hold the erasures that span namespaces, shown as
                # an org-wide read shows them (`erasure_audit.erasure_rows_shown`).
                hidden = set(await auth_context.org_wide_read_hidden(input.org))
                readable_collections = await auth_context.readable_collections(input.org)
        else:
            if not authz.org_wide_admin(auth, input.org):
                raise AuthInsufficientError(
                    authz.unwielded_note(
                        f"erasure.export scope_type={input.scope_type!r} needs an org admin "
                        f"of org {quoted_name(input.org)} signed in itself, or a platform admin",
                        authz.wielding_admits(auth),
                        auth,
                    )
                )
            hidden = set(await auth_context.org_wide_read_hidden(input.org))
            if "*" in hidden:  # the restricted set or the registry is unread: an outage
                raise AuthInsufficientError(
                    f"cannot export {quoted_name(input.org)}: Loom could not tell which "
                    "namespaces this caller may read; retry",
                    **unverified_class("AUTH_INSUFFICIENT", True),
                )
            readable_collections = await auth_context.readable_collections(input.org)
            if readable_collections is not None:
                personal = [personal_name(input.org, "user:" + u) for u in users]
                readable_collections = [*readable_collections, *personal]
    return erasure_exports.Shown(
        hidden=tuple(sorted(hidden)),
        collections=None
        if readable_collections is None
        else tuple(sorted(set(readable_collections))),
    )


def _next_call(
    input: ErasureExportInput, scope: Sequence[str], cursor: export_pages.Cursor
) -> NextCall:
    """The call for a section's next page: the same arguments and its cursor."""
    sent = input.model_dump(mode="json", exclude_none=True, exclude={"cursor", "last_cursor"})
    return NextCall(
        op=export_pages.OP, arguments={**sent, "cursor": export_pages.encode(scope, cursor)}
    )


def _export_sections(
    input: ErasureExportInput,
    auth: AuthInfo | None,
    person: person_export.Person | None,
    per_user: bool,
    cursor: export_pages.Cursor | None,
) -> tuple[str, ...]:
    """The sections a page answers: every one the export holds on its first page, else
    the cursor's alone. A cursor of a section the export no longer holds is refused: 403
    for a per-user section of a person's export whose requester lost the org-wide role
    since it was issued, else as never issued."""
    sections = export_pages.sections_of(input.scope_type, per_user=per_user)
    if cursor is None:
        return sections
    if person is not None and not person.org_wide and cursor.section in export_pages.USER_SECTIONS:
        raise AuthInsufficientError(
            authz.unwielded_note(
                f"erasure.export section {cursor.section!r} of a person needs an org admin "
                f"of org {quoted_name(input.org)} signed in itself, or a platform admin",
                authz.wielding_admits(auth),
                auth,
            )
        )
    if cursor.section not in sections:
        raise not_issued()
    return (cursor.section,)


async def handle_erasure_export(input: ErasureExportInput) -> ErasureExportOutput:
    now = naive_utc_now()
    if names_reserved(input.scope_type, input.scope_value):
        raise AuthInsufficientError(f"{RESERVED_REFUSED}: no export names one")
    # Every page is authorized again before its cursor is read: a requester who lost the
    # role is refused before anything of the walk is.
    auth = auth_context.current_auth()
    person = None
    shown = erasure_exports.Shown()
    if input.scope_type == "speaker":
        person = await person_export.person(input.org, input.scope_value, auth)
    else:
        users = (input.scope_value,) if input.scope_type == "user_id" else ()
        shown = await _export_shown(input, auth, users=users)
    scope = export_pages.cursor_scope(
        auth.subject if auth is not None else "",
        input.org,
        input.scope_type,
        input.scope_value,
        input.requester,
        input.section_limit,
        input.include_tombstoned,
    )
    cursor = None
    if input.cursor:
        cursor = export_pages.decode(
            input.cursor,
            scope,
            now=time.time(),
            ttl_s=settings.search_page_ttl_s,
            last=input.last_cursor,
        )
    subjects: tuple[tuple[str, str], ...] = ((input.scope_type, input.scope_value),)
    if person is not None:
        # Resolving who is a Loom user can read the org's whole ledger: the first page
        # does, and its cursors carry the answer.
        if cursor is not None:
            loom_users = cursor.user_ids
        else:
            loom_users = await person_export.loom_users(input.org, person.scope)
        person = replace(person, loom_users=loom_users)
        # The per-user sections are an org-wide requester's alone, read with its view,
        # and only for a person who is a Loom user.
        subjects = tuple(("user_id", u) for u in person.user_ids)
        if subjects:
            shown = await _export_shown(input, auth, users=person.user_ids)
    sections = _export_sections(input, auth, person, bool(subjects), cursor)
    as_of = to_naive_utc(cursor.as_of) if cursor is not None else now
    export = _Export(input, shown, as_of, subjects, person)
    issued = int(time.time())
    carried = person.loom_users if person is not None else ()
    pages: dict[str, ErasureExportSection] = {}
    for section in sections:
        rows, nxt = await _section_page(export, section, cursor.after if cursor else None)
        follow = None
        if nxt is not None:
            at = export_pages.Cursor(section, nxt, as_of, issued, carried)
            follow = _next_call(input, scope, at)
        pages[section] = ErasureExportSection(
            rows=rows, count=len(rows), truncated=follow is not None, next=follow
        )
    _note_exported(input, tuple(section.rows for section in pages.values()))
    counts = {name: section.count for name, section in pages.items()}
    # The answer's sections, and a person's fields beside them on its first page.
    body: dict[str, Any] = dict(pages)
    if person is not None and cursor is None:
        body |= person_export.fields(person, await person_export.matched_ids(person))
    recorded: dict[str, Any] = {
        "scope_type": input.scope_type,
        "scope_value": _recorded_scope(input.org, input.scope_type, input.scope_value),
        "requester": input.requester,
        "counts": counts,
    }
    if cursor is not None:
        recorded["section"] = cursor.section
    await audit.emit(
        event_type="erasure.exported",
        org=input.org,
        namespace=audit_namespace(input.scope_type, input.scope_value),
        actor=writer_actor(input.requester) or "-",
        subject=recorded,
        request_id=str(uuid.uuid4()),
    )
    return ErasureExportOutput(
        exported_at=now,
        as_of=as_of,
        org=input.org,
        scope_type=input.scope_type,
        scope_value=input.scope_value,
        requester=input.requester,
        counts=counts,
        **body,
    )


def _note_exported(
    input: ErasureExportInput, sections: tuple[list[dict[str, object]], ...]
) -> None:
    """Note the namespaces the export serves from as its run's reads
    (`request_work.note_served`): the one a namespace export names, which its answer
    speaks of even where it holds no row, and that of each row it serves. The answer can
    hold every section at `section_limit`, too many values for the record to read back
    from it."""
    if input.scope_type == "namespace":
        request_work.note_served(input.scope_value)
    for rows in sections:
        for row in rows:
            namespace = row.get("namespace")
            if isinstance(namespace, str):
                request_work.note_served(namespace)


async def _reads_unnamed(auth: AuthInfo | None, row_org: str, namespace: str) -> bool | None:
    """Who reads the status of an erasure of a namespace no call may name, one past the
    bound a call may send (`sent_name_refusal`), which the row check opens to nobody:
    every caller with auth off, a platform admin, whose role alone requests that erasure,
    and an org-wide admin of the saga's org from whom an org-wide read does not hide the
    namespace (`auth_context.org_wide_read_shows`, the one name decided as a namespace
    list's status and `erasure.request` decide each of theirs). One it hides from that
    admin is an erasure `erasure.request` refuses. Where a grant or the restricted set
    could not be read the refusal is the server's, as the list's is. None for a namespace
    within the bound."""
    if not sent_name_refusal("namespace", namespace):
        return None
    if auth is None or authz.is_platform_admin(auth):
        return True
    if not authz.org_wide_admin(auth, row_org):
        return False
    shown = await auth_context.org_wide_read_shows(authz.CachedGate(auth, row_org), namespace)
    if shown is None:
        note_answered_unverified()
    return bool(shown)


async def _authorize_status_read(
    row: RequestStatusRow, detail: Mapping[str, Any]
) -> bool | OrgWideView:
    """Whether the current principal may read this saga's status: for a speaker saga read
    by a principal, the caller's view of the org it was decided on (`_status_view`), which
    names the namespaces past its scope the receipt shows, or False. `detail`: the saga's,
    decoded (`_detail_of`).

    The op is addressed by erasure_id alone — no org in the body for the transport authz to
    scope — so the saga row itself is the authority. Namespace-scoped sagas require the
    token to cover (org, scope_value), grant fallback included. A user_id saga's status
    names the erased user, and its id reaches every memory webhook of the org that takes
    `memory.erased`, so it needs the org-wide view that requesting one needs, held by a
    token of the saga's org. A session saga names a namespace, a session and who deleted
    it: its requester reads it while they may read the namespace, and so does an admin of
    the namespace. A namespace list needs flat membership of the saga's org and no
    namespace it names hidden from an org-wide read by the caller, and without the org-wide
    view (an org-wide admin's, or a `*` claim's that is not delegated) every name one the
    gate admits it to. False on refusal, and on a backend failure in any saga's check, so
    the caller answers found=False exactly as for an unknown id — a 403, 503 or 504 would
    confirm the id exists and name its org. With auth disabled (LOOM_AUTH_REQUIRED=false) a
    namespace or a session saga goes through the same row check, which admits a call with no
    principal and notes the saga's namespace, so that namespace's history rules judge the
    read; any other saga is True, but one whose scope names mirrors and code stores only,
    which only a platform admin's token reads. A namespace or a session saga of a namespace
    past the bound a call may send is read with auth off, by a platform admin, and by an
    org-wide admin from whom an org-wide read does not hide the namespace (`_reads_unnamed`).
    """
    auth = auth_context.current_auth()
    scope_type = str(row["scope_type"])
    if only_reserved(scope_type, str(row["scope_value"])):
        return authz.is_platform_admin(auth)
    row_org = str(row["org"])
    if scope_type in ("namespace", "session"):
        if scope_type == "namespace":
            namespace, role = str(row["scope_value"]), Role.VIEWER
        else:
            namespace = parse_session_scope(str(row["scope_value"])).namespace
            # With no principal the row check admits at either role: the viewer's is asked.
            own = auth is None or str(row["requester"]) == session_owner()
            role = Role.VIEWER if own else Role.ADMIN
        try:
            if (verdict := await _reads_unnamed(auth, row_org, namespace)) is not None:
                return verdict
            # An org admin may erase a collection its grants do not open (a deleted
            # one's documents go no other way), so it sees that erasure's status.
            if (
                scope_type == "namespace"
                and auth is not None
                and sharing.is_collection(namespace)
                and authz.org_wide_admin(auth, row_org)
            ):
                return True
            return await authz.row_in_scope(row_org, namespace, role, files_row=True)
        except (ClassificationUnavailable, *BACKEND_NOT_NOW):  # the registry, SCIM, a grant map
            # Refused as the server's, never a 503 or 504 that would tell the id exists.
            note_answered_unverified()
            return False
    if auth is None:
        return True
    if scope_type == "speaker":
        view = await _status_view(auth, row, _detail_reached(detail))
        return False if view is None else view
    if scope_type == "user_id":
        return auth.org in ("*", row_org) and authz.org_wide_admin(auth, row_org)
    # A namespace list spans namespaces, and a scoped token's authority is its
    # namespaces — org membership is a flat token's gate, never a scoped one's. One that
    # names a namespace an org-wide read hides from the caller is not its to read, as the
    # list leaves it out: its scope would name the namespace.
    if auth.org not in ("*", row_org) or auth.has_ns_roles():
        return False
    try:
        named = parse_namespace_list(str(row["scope_value"]))
    except ValueError:  # a value no ledger row holds: `begin_erasure` stores the parsed list
        return False
    # Every name is read, as the request reads them: one refused for sure refuses unmarked,
    # and otherwise one that could not be decided marks the refusal the server's.
    gate = authz.CachedGate(auth, row_org)
    member = not (authz.org_wide_admin(auth, row_org) or auth_context.flat_star_claim(auth))
    unverified = False
    for ns in named:
        try:
            shown = await auth_context.org_wide_read_shows(gate, ns)
            if shown and member:
                shown = await gate.admits(ns, Role.VIEWER)
        except (ClassificationUnavailable, *BACKEND_NOT_NOW):  # the registry, a grant map
            shown = None
        if shown is False:
            return False
        unverified |= shown is None
    if unverified:
        note_answered_unverified()
    return not unverified


async def handle_erasure_status(input: ErasureStatusInput) -> ErasureStatusOutput:
    with repositories_read_once():  # its views and hold waits read the registry once
        return await _erasure_status(input)


async def _status_view(
    auth: AuthInfo, row: RequestStatusRow, reached: Sequence[str]
) -> OrgWideView | None:
    """The caller's view of the org when it may read a speaker saga's status
    (`speaker_authz.saga_view`), else None. `reached`: the namespaces past its scope its
    `detail` holds, whose admins read it too. A failed grant check refuses as the
    server's."""
    value = str(row["scope_value"])
    try:
        namespaces, refused = sorted(parse_speaker_scope(value).namespaces), False
    except ValueError:
        namespaces, refused = sorted(set(held_speaker_namespaces(value))), True
    scope = SagaScope(tuple(namespaces), refused, tuple(reached))
    try:
        return await saga_view(auth, str(row["org"]), scope)
    except (ClassificationUnavailable, *BACKEND_NOT_NOW):  # a grant map, as below
        # Refused as the server's, never a 503 or 504 that would tell the id exists.
        note_answered_unverified()
        return None


async def _erasure_status(input: ErasureStatusInput) -> ErasureStatusOutput:
    row = await erasure_ledger.fetch_request_status(input.erasure_id)
    if row is None:
        return ErasureStatusOutput(found=False, erasure_id=input.erasure_id)
    # Each read once for the whole answer: a speaker scope can name many addresses.
    detail = _detail_of(row)
    allowed = await _authorize_status_read(row, detail)
    # A speaker saga read by a principal is admitted with the view its read was decided
    # on, which names the namespaces past its scope its receipt shows.
    view = allowed if isinstance(allowed, OrgWideView) else None
    if not allowed:
        return ErasureStatusOutput(found=False, erasure_id=input.erasure_id)
    await gate_row("erasure.status")
    auth = auth_context.current_auth()
    scope_type, scope_value = str(row["scope_type"]), str(row["scope_value"])
    speaker = read_speaker_scope(scope_value) if scope_type == "speaker" else None
    out = ErasureStatusOutput(
        found=True,
        erasure_id=str(row["id"]),
        org=row["org"],
        scope_type=scope_type,
        scope_value=(
            summary_of_scope(speaker)
            if scope_type == "speaker"
            else _scope_for_reader(auth, scope_type, scope_value)
        ),
        requester=row["requester"],
        status=cast("ErasureStatus", row["status"]),
        current_step=int(row["current_step"]),
        requested_at=row["requested_at"],
        completed_at=row["completed_at"],
        # A build from before the upgrade stored the driver's text; it is cut here.
        failure_reason=shown_reason(str(row["failure_reason"] or "")) or None,
        residue_count=int(row.get("residue_count") or 0),
        residue=_parse_counts(row.get("residue")) or {},
        verified_at=row.get("verified_at"),
        census=_parse_counts(row.get("census")),
        storage_clear_at=row.get("storage_clear_at"),
        purge=not may_have_tombstoned(row, completed=row["status"] == "completed"),
        reference=str(row.get("reference") or ""),
    )
    out.copies_reached = _detail_copies(out.erasure_id, detail, row.get("completed_at"))
    if pg.enabled() and out.status == "completed":
        out.keys_retired = await _keys_retired(str(row["org"]), out.erasure_id)
    notices, cut = _detail_notices(detail)
    counts = _detail_counts(detail) if scope_type == "speaker" else {}
    if scope_type == "speaker":
        _set_speaker_counts(out, counts)
        _set_speaker_receipt(out, speaker, detail, auth)
        _set_outside_fields(out, auth, speaker, detail, view)
        out.user_erasure_sentence = USER_ERASURE_SENTENCE
        # A source past the scope is named, or counted, only to a reader who sees its
        # namespace.
        named, shown = set(out.reached_namespaces or ()), _shown_by(auth, view)
        notices = [n for n in notices if n.namespace in named or shown(n.namespace)]
        cut = {ns: n for ns, n in cut.items() if ns in named or shown(ns)}
    out.owner_notices = [_notice_view(n) for n in notices]
    out.owner_notices_cut = sum(cut.values())
    if scope_type == "user_id":
        out.sources_without_reader, out.sources_without_reader_truncated = await _sources_left(
            str(row["org"])
        )
        out.memories_written_left, out.memories_written_left_truncated = await _written_left(
            "erasure.status", str(row["org"]), scope_value
        )
    # `codes_only` keeps the sources: they are the organization's present collections,
    # name no mirror or code store, and are no part of the receipt.
    if row.get("mirror_marked") and not authz.is_platform_admin(auth):
        return ErasureStatusOutput.model_validate(codes_only(out.model_dump()))
    # After the withheld answer, as `erasure.list` withholds them: a mirror receipt names
    # no derived or added row and no held document.
    if scope_type == "speaker" and speaker_derived.ran(row.get("steps_completed") or ()):
        await _set_derived_fields(out, str(row["org"]), counts)
    if scope_type == "speaker":
        await _set_added_fields(out, str(row["org"]), speaker, _shown_by(auth, view), counts)
    if label_reach.STEP in (row.get("steps_completed") or ()):
        # The rows other namespaces hold labelled with an erased name that its plan left.
        out.derived_outside_scope = label_reach.outside(str(row.get("detail") or ""))
    fields = (
        await _hold_fields(
            "erasure.status",
            str(row["org"]),
            [(out.erasure_id, scope_type, scope_value)],
        )
    ).get(out.erasure_id)
    if fields is not None:
        _set_hold_fields(out, fields)
    return out


async def _hold_fields(
    op: str, org: str, erasures: list[tuple[str, str, str]]
) -> dict[str, hold_waits.HoldFields]:
    """The legal-hold fields of the erasures for the caller; none, noted in `degraded`,
    when they cannot be read: an answer never fails on holds."""
    erasures = [
        e for e in erasures if e[1] in ("user_id", "namespace", "namespace_list", "speaker")
    ]
    if not erasures:
        return {}
    try:
        return await hold_waits.hold_fields(org, erasures)
    except Exception as e:  # noqa: BLE001 — an answer never fails on holds
        log.warning("%s: erasure hold fields unread: %s", op, type(e).__name__)
        degradations.partial(op, "hold_fields_unread", e)
        return {}


def _set_hold_fields(
    out: ErasureRequestOutput | ErasureStatusOutput | ErasureListRow,
    fields: hold_waits.HoldFields,
) -> None:
    out.held_skipped = fields.held_skipped
    out.waiting_on_holds = (
        None
        if fields.waiting_on_holds is None
        else [WaitingOnHold(**w) for w in fields.waiting_on_holds]
    )
    out.holds_partial = fields.holds_partial


async def _keys_retired(org: str, erasure_id: str) -> bool | None:
    """The receipt's `keys_retired` from Postgres's ledger; None, noted, when it could not
    be read: the status answers from ClickHouse's ledger without it."""
    try:
        return await erasure_pg_ledger.keys_retired(org, erasure_id)
    except Exception as e:  # noqa: BLE001 — the status answers without the receipt
        log.warning("erasure.status: keys_retired unread (%s)", type(e).__name__)
        degradations.partial("erasure.status", "keys_retired_unread")
        return None


async def _sources_left(org: str) -> tuple[list[SourceWithoutReader] | None, bool]:
    """The organization's sources in collections no one reads now, and whether more exist
    than are listed; `(None, False)` when a read failed: never a partial list or "none"."""
    try:
        sources, truncated = await sources_without_reader(org)
    except Exception as e:  # noqa: BLE001 — the status answers without the list
        log.warning("erasure.status: sources without a reader unread (%s)", type(e).__name__)
        degradations.partial("erasure.status", "sources_without_reader_unread")
        return None, False
    listed = [SourceWithoutReader(namespace=ns, name=name, kind=kind) for ns, name, kind in sources]
    return listed, truncated


async def _written_left(
    op: str, org: str, user_id: str
) -> tuple[list[MemoriesWrittenLeft] | None, bool]:
    """The memories the user wrote under their own account, deleted ones included, which a
    user erasure's scope (the rows filed under the user id) does not reach, in the
    namespaces an org-wide read shows the caller, and whether more namespaces hold one than
    are listed. Their writers are the user's spellings and every token the person made,
    directly or below a token of theirs, revoked or expired ones included
    (`writes_left.memories_written_left`). `(None, False)` when a read failed: never a
    partial list or "none"."""
    try:
        shown = erasure_exports.Shown()
        if auth_context.current_auth() is not None:
            hidden = set(await auth_context.org_wide_read_hidden(org))
            if "*" in hidden:
                raise BackendUnavailableError("the namespaces this caller may read are unread")
            collections = await auth_context.readable_collections(org)
            shown = erasure_exports.Shown(
                hidden=tuple(sorted(hidden)),
                collections=None if collections is None else tuple(sorted(set(collections))),
            )
        if pg.enabled():
            await mode_steps.ready(pg_service_accounts.STEP)  # the statement reads its tokens
        counts, truncated = await writes_left.memories_written_left(
            org, user_id, await folded_spellings(org, user_id), shown=shown
        )
    except Exception as e:  # noqa: BLE001 — the answer goes out without the counts
        log.warning(
            "%s: memories written under the user's own account unread (%s)", op, type(e).__name__
        )
        degradations.partial(op, "memories_written_left_unread")
        return None, False
    return [MemoriesWrittenLeft(namespace=ns, memories=n) for ns, n in counts], truncated


_SPEAKER_COUNTS = (
    "documents_rewritten",
    "turns_removed",
    "titles_rewritten",
    "titles_kept",
    "decisions_purged",
    "decisions_outside_scope",
    "decisions_person_removed",
    "found_after_preview",
    "name_only_not_erased",
    "deleted_documents_purged",
    "copies_purged",
    "already_removed",
    "code_rows_stripped",
)


def _detail_of(row: Mapping[str, Any]) -> dict[str, Any]:
    """A saga's `detail`, decoded once for the whole answer; {} for none, and for one that
    does not decode to an object."""
    raw = str(row.get("detail") or "")
    try:
        detail = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def _detail_counts(detail: Mapping[str, Any]) -> dict[str, int]:
    """The counts a speaker saga's `detail` holds; {} for none."""
    counts = detail.get("counts")
    return {str(k): int(v) for k, v in counts.items()} if isinstance(counts, dict) else {}


def _notice_view(n: NoticeRecord) -> OwnerNotice:
    """A recorded notice as the receipt lists it: no ids, no event."""
    return OwnerNotice(
        source=n.source,
        namespace=n.namespace,
        channel=n.channel,
        state=n.state,
        reason=n.reason,
        documents=n.documents,
    )


def _detail_notices(detail: Mapping[str, Any]) -> tuple[list[NoticeRecord], dict[str, int]]:
    """The owner notices a saga's `detail` holds, and the sources past their bound by
    namespace; none of either for none."""
    return notices_of(detail) or [], cut_of(detail)


def _detail_reached(detail: Mapping[str, Any]) -> list[str]:
    """The namespaces past its scope where a speaker saga erased or scrubbed a decision or
    derived row, as its `detail` holds them; [] for none."""
    reached = detail.get("reached")
    return [str(ns) for ns in reached] if isinstance(reached, list) else []


def _shown_by(auth: AuthInfo | None, view: OrgWideView | None) -> Callable[[str], bool]:
    """Whether a person receipt names a namespace past its scope to the caller: any for no
    caller, else as the caller's `view` shows it (none with no view)."""
    return lambda ns: auth is None or (view is not None and admits_org_wide(ns, view))


def _set_outside_fields(
    out: ErasureStatusOutput,
    auth: AuthInfo | None,
    scope: SpeakerScope | None,
    detail: Mapping[str, Any],
    view: OrgWideView | None,
) -> None:
    """A person receipt's namespaces reached, from its stored scope (None: unreadable) and
    its saga's detail, the ones past its scope only as the caller's `view` shows them (none
    with no view), and, when its saga recorded them, the copies it left outside its reach
    with who erases them."""
    out.reached_namespaces = reached_namespaces(
        scope.namespaces if scope else (), _detail_reached(detail), _shown_by(auth, view)
    )
    out.outside_left = outside_left(detail)
    out.outside_line = OUTSIDE_LINE if out.outside_left is not None else None


def _detail_copies(
    erasure_id: str, detail: Mapping[str, Any], completed_at: datetime | None
) -> list[CopyReachedOut] | None:
    """The stores a receipt's `detail` names as reached, each labelled, when the run that
    wrote them ended the saga (their stamp is the row's `completed_at`); None when it names
    none (a receipt written without them, a replayed one with no detail), while the saga
    runs, when another run ended it since (an older build's, which keeps the record as it
    was), and when any entry does not read, never a partial list."""
    entries, stamp = detail.get(COPIES_REACHED), detail.get(REACHED_AT)
    if entries is None or completed_at is None or stamp != reached_stamp(completed_at):
        return None
    try:
        return [CopyReachedOut.of(e) for e in entries]
    except (TypeError, AttributeError, pydantic.ValidationError):
        log.warning("erasure.status: unreadable copies_reached on %s", erasure_id)
        return None


def _set_speaker_receipt(
    out: ErasureStatusOutput,
    scope: SpeakerScope | None,
    detail: Mapping[str, Any],
    auth: AuthInfo | None,
) -> None:
    """A speaker erasure's receipt fields, from its stored scope (None: unreadable) and its
    saga's detail: the upstream ids matched, the listed documents the request left out,
    its mirror lines (a count for a platform admin only), the source kinds whose upstream
    keeps an original, the copies no erasure reaches, and the fixed words for what it
    leaves inside a unit another author is credited with and for what it covered, worded
    for the kind of view its requester confirmed it from
    (`scope_sentences.requester_view`), whoever reads it."""
    chosen = scope.mirrors if scope else {}
    if scope:
        out.left_out = sum(
            not labels for docs in scope.narrowed.values() for labels in docs.values()
        )
    platform = auth is None or authz.is_platform_admin(auth)
    erased = detail.get("mirror_lines") or {}
    out.matched_ids = [SpeakerReceiptId.model_validate(i) for i in detail.get("matched_ids") or ()]
    out.mirror_lines = [
        SpeakerReceiptMirror(
            code=code,
            choice=choice,
            count=int(erased.get(code, 0)) if platform and choice == "include" else None,
        )
        for code, choice in sorted(chosen.items())
    ]
    out.upstream_holders = [str(k) for k in detail.get("upstream_holders") or ()]
    out.held_outside = list(HELD_OUTSIDE)
    out.unattributed = UNATTRIBUTED_CLAUSE
    reach = scope.decisions_reach if scope else "scope"
    out.scope_sentence = SCOPE_SENTENCES[requester_view(reach, detail.get("view"))]


def _set_speaker_counts(
    out: ErasureStatusOutput | ErasureListRow, counts: Mapping[str, int]
) -> None:
    for key in _SPEAKER_COUNTS:
        if hasattr(out, key):
            setattr(out, key, int(counts.get(key, 0)))


async def _derived_fields(
    op: str, org: str, counts: Mapping[str, Mapping[str, int]]
) -> dict[str, speaker_derived.DerivedFields]:
    """The derived rows of each person erasure (erasure id -> its saga's counts) for the
    caller; when their held documents cannot be read, the saga's counts alone, noted in
    `degraded`: an answer never fails on holds."""
    if not counts:
        return {}
    try:
        return await speaker_derived.status_fields(org, counts)
    except Exception as e:  # noqa: BLE001 — an answer never fails on holds
        log.warning("%s: held derived documents unread: %s", op, type(e).__name__)
        degradations.partial(op, "held_derived_unread", e)
        return {eid: speaker_derived.DerivedFields.of(c, []) for eid, c in counts.items()}


def _set_derived_counts(
    out: ErasureStatusOutput | ErasureListRow,
    fields: speaker_derived.DerivedFields,
    included: Collection[str] = (),
) -> None:
    """A person receipt's derived counts, and for a platform admin alone the per-item rows
    each mirror line counts (`derived`): no other reader learns such a row exists. Each
    line `out` answers carries the figure, and a mirror whose line counts a row and that
    `out` answers no line for gets one, `include` when `included` names it, else `leave`,
    as a line the request does not name is left."""
    out.derived_erased = fields.erased
    out.derived_scrubbed = fields.scrubbed
    out.derived_outside_scope = fields.outside
    auth = auth_context.current_auth()
    if auth is not None and not authz.is_platform_admin(auth):
        return
    lines = {m.code: m for m in out.mirror_lines or ()}
    for code in fields.lines.keys() - lines.keys():
        lines[code] = SpeakerReceiptMirror(
            code=code, choice="include" if code in included else "leave"
        )
    for m in lines.values():
        m.derived = fields.lines.get(m.code, 0)
    out.mirror_lines = [lines[code] for code in sorted(lines)]


def _included_mirrors(scope_value: str) -> tuple[str, ...]:
    """The mirrors a speaker saga's stored or fence scope includes; none for one the
    parser refuses."""
    try:
        return speaker_fence_of(scope_value).mirrors
    except ValueError:
        return ()


async def _set_derived_fields(
    out: ErasureStatusOutput, org: str, counts: Mapping[str, int]
) -> None:
    """A person receipt's derived rows, the held documents read for the caller, and its
    fixed lines: only once its saga ran `speaker.derived`."""
    out.held_sentence = HELD_SENTENCE
    out.derived_line = DERIVED_LINE
    found = await _derived_fields("erasure.status", org, {out.erasure_id: counts})
    fields = found[out.erasure_id]
    _set_derived_counts(out, fields)
    out.held_derived = [HeldDerived(namespace=ns, source_uri=uri) for ns, uri in fields.held]


async def _set_added_fields(
    out: ErasureStatusOutput,
    org: str,
    scope: SpeakerScope | None,
    shown: Callable[[str], bool],
    counts: Mapping[str, int],
) -> None:
    """A person receipt's rows added from the identifier search, each one the caller
    reads (`speaker_added.status_fields`), and the namespaces reached only for them (as
    its stored scope names them) under their label, as the caller's view shows them
    (`shown`); the rows are left out, noted in `degraded`, when they cannot be read. An
    erasure whose scope keeps no `added_sha256` changed no added row, so its step recorded
    none: nothing is read."""
    names = scope.added_namespaces if scope else ()
    out.added_namespaces = [ns for ns in names if shown(ns)]
    out.added_namespaces_label = ADDED_NAMESPACES_LABEL
    if scope is None or not scope.added_sha256:
        out.added_rows, out.added_rows_total = [], 0
        out.added_erased = {"document": 0, "memory": 0}
        return
    try:
        fields = await speaker_added.status_fields(org, out.erasure_id, counts)
    except Exception as e:  # noqa: BLE001 — an answer never fails on its added rows
        log.warning("erasure.status: added rows unread: %s", type(e).__name__)
        degradations.partial("erasure.status", "added_rows_unread", e)
        return
    out.added_rows = [AddedOutcome.model_validate(r) for r in fields.rows]
    out.added_rows_total = fields.total
    out.added_erased = fields.erased


def _parse_counts(raw: str | None) -> dict[str, int] | None:
    """A ledger column of per-table counts; None when it is empty or does not parse."""
    try:
        data = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else None


# The most namespaces a caller's speaker-saga admin test reads, 16 grants at a time.
_ADMIN_NAMESPACES_MAX = 2000  # not a setting: bounds the grant checks of one read


async def _admin_namespaces(org: str, names: list[str]) -> list[str]:
    """The first _ADMIN_NAMESPACES_MAX of the caller's member namespaces, `names`, that it
    administers."""
    names = names[:_ADMIN_NAMESPACES_MAX]
    out: list[str] = []
    for i in range(0, len(names), 16):
        part = names[i : i + 16]
        held = await asyncio.gather(*(authz.row_in_scope(org, ns, Role.ADMIN) for ns in part))
        out += [ns for ns, ok in zip(part, held, strict=True) if ok]
    return out


# No speaker saga: a view a failed read cut shows none, as `visible_scopes` serves none.
_NO_SPEAKER_SAGA = " AND scope_type != 'speaker'"


async def _speaker_view(
    auth: AuthInfo,
    org: str,
    hidden: list[str],
    cut: bool,
    params: dict[str, object],
    *,
    held: str,
    shares: list[str] | None = None,
) -> str:
    """The set form of `speaker_authz.saga_view`'s view test: no speaker saga naming a
    namespace `hidden` from the caller, or a collection it may not read, and none whose
    namespaces cannot be read unless the view hides nothing. No speaker saga
    (`_NO_SPEAKER_SAGA`) while a read the view needs failed: `cut`, marking the answer the
    server's, or the read of the collections the caller reads (`_collections_read`).
    `shares` are those collections when the list already read them.

    The terms read `held`, the namespaces each scope holds, a refused one's included, by
    path or from a parse as the rest of the caller's filter reads a scope (`_list_scope`)."""
    if cut:
        note_answered_unverified()
        return _NO_SPEAKER_SAGA
    readable = None  # a platform admin reads every collection
    if not authz.is_platform_admin(auth):
        readable = await _collections_read(auth, org) if shares is None else shares
        if readable is None:
            return _NO_SPEAKER_SAGA
    named, bound = has_one_of(held, hidden, "sp_hidden")
    where = f" AND NOT (scope_type = 'speaker' AND {named})"
    params.update(bound)
    if readable is not None:
        where += (
            f" AND NOT (scope_type = 'speaker' AND arrayExists(n -> startsWith(n, "
            f"{{sp_col_prefix:String}}) AND NOT has({{sp_col_readable:Array(String)}}, n), "
            f"{held}))"
        )
        params["sp_col_prefix"] = COLLECTION_PREFIX
        params["sp_col_readable"] = readable
    if hidden or readable is not None:
        # A refused scope whose namespaces cannot be read is checked against no view.
        where += f" AND NOT (scope_type = 'speaker' AND empty({held}))"
    return where


async def _collections_read(auth: AuthInfo, org: str) -> list[str] | None:
    """The collections the caller may read, for `erasure.list`'s view; None, marking the
    answer the server's, when a read they need failed without an outage, which leaves
    only the caller's own collection (`sharing.readable`): what it leaves out may be a
    collection the caller reads."""
    readable, cut = await noting_failures(sharing.readable(auth, org))
    if cut:
        note_answered_unverified()
        return None
    return readable


async def _list_scope(org: str) -> tuple[str, dict[str, Any]] | None:
    """The erasure.list rows the caller may see, as (WHERE fragment, params); None = none.

    The org-wide view (every scope type, user_id sagas included) is erasure.request's. Even
    that view leaves out the restricted namespaces the caller holds no grant + claim for,
    the namespaces whose default label it does not hold and the repositories an org
    admin's reach does not cover (`auth_context.org_wide_read_hidden`), session sagas in
    them and namespace-list sagas naming one included. A namespace-wildcard flat token
    sees every namespace's sagas under the same restricted rule; everyone else sees the
    namespace sagas of the namespaces it may read (restricted ones only with the grant).
    Outside the org-wide view a caller sees only its own session sagas
    (`session_owner`), in namespaces it may see. Only a platform admin sees a saga
    whose scope names mirrors and code stores only. A speaker saga is listed exactly when
    `speaker_authz.saga_view` serves it: to an org-wide admin, or an admin of one of its
    namespaces or of one past them where it erased or scrubbed a decision or derived row
    (`detail.reached`), whose view reaches every namespace of its scope. One whose stored
    scope the parser refuses for the parts the list reads (its shape, version, keys,
    namespaces or identifier kinds: `SPEAKER_SCOPE_NAMESPACES`) is listed to an org-wide
    admin alone, whose view reaches every namespace the scope holds
    (`SPEAKER_SCOPE_HELD_BY_PATH`); when those cannot be read, only through a view that
    hides nothing. While a read the view needs failed, the
    hidden namespaces' or the collections' (`_collections_read`), no speaker saga is listed
    and the answer is the server's; a `*` claim that is no org admin's, whose namespace
    sagas the collections filter, lists no saga of any type while they cannot be told, and
    an org-wide reader none while its hidden namespaces cannot be told at all (`["*"]`), as
    status serves it no speaker saga then. A flat member's namespaces and its speaker view
    take one read of the collections it reads. A scoped or delegated token's namespaces are
    its grants, to which the resolver adds no shared collection, so its list reads the
    collections only for its speaker view."""
    auth = auth_context.current_auth()
    if auth is None:
        return erasure_ledger.NOT_ONLY_RESERVED, {}
    me = session_owner()
    admin_view = authz.org_wide_admin(auth, org)
    if admin_view or auth_context.flat_star_claim(auth):
        # A namespace whose check failed is hidden (`cut`): its sagas are left out, and the
        # speaker view marks the answer the server's. Where the shares cannot be read and
        # nothing is listed, `_collections_read` marks it.
        hidden, cut = await noting_failures(auth_context.org_wide_read_hidden(org))
        if hidden == ["*"]:
            return None
        params: dict[str, object] = {}
        shares: list[str] | None = None
        where = "" if authz.is_platform_admin(auth) else erasure_ledger.NOT_ONLY_RESERVED
        # Only a `*` claim with the admin role lists speaker sagas through an admin term.
        admin_term = not admin_view and auth.has_role(Role.ADMIN)
        if not admin_view:
            # Namespace sagas and the caller's own session sagas, and with the admin role
            # (which every namespace grants such a token) speaker sagas whose stored scope
            # names namespaces: one that names none is an org-wide admin's to read. A
            # collection's erasures show only to whom the collection shows, and to an org
            # admin, who may request them.
            speaker = (
                f" OR (scope_type = 'speaker' AND notEmpty({SPEAKER_SCOPE_NAMESPACES}))"
                if admin_term
                else ""
            )
            where += (
                " AND (scope_type = 'namespace'"
                f" OR (scope_type = 'session' AND requester = {{me:String}}){speaker})"
                " AND (scope_type != 'namespace'"
                " OR NOT startsWith(scope_value, {col_prefix:String})"
                " OR scope_value IN {col_readable:Array(String)})"
            )
            shares = await _collections_read(auth, org)
            if shares is None:
                return None
            params["me"] = me
            params["col_prefix"] = COLLECTION_PREFIX
            params["col_readable"] = shares
        if hidden:
            # The three terms read the one set of parameters.
            named, bound = one_of("scope_value", hidden, "hidden")
            in_session, _ = one_of("JSONExtractString(scope_value, 'namespace')", hidden, "hidden")
            in_list, _ = has_one_of(erasure_ledger.LIST_NAMESPACES, hidden, "hidden")
            where += (
                f" AND NOT ((scope_type = 'namespace' AND {named})"
                f" OR (scope_type = 'session' AND {in_session})"
                f" OR (scope_type = 'namespace_list' AND {in_list}))"
            )
            params.update(bound)
        # An admin term parses each scope, and the view reads the held namespaces from that
        # parse. A filter with none, an org-wide admin's among them, makes no full parse:
        # its view reads them by path, as its `person_email` term reads the emails.
        held = SPEAKER_SCOPE_HELD if admin_term else SPEAKER_SCOPE_HELD_BY_PATH
        where += await _speaker_view(auth, org, hidden, cut, params, held=held, shares=shares)
        return where, params
    # A flat token's namespaces hold the collections it reads: one read of them, for its
    # namespaces and its speaker view alike. A failed one leaves only its own collection:
    # what that leaves out may be one it reads, so the answer is the server's (marked by
    # the speaker view, or below). A scoped or delegated token's namespaces are its grants,
    # to which the resolver adds no shared collection: they take no read of the
    # collections, and its speaker view reads them itself.
    shares, shares_cut = (
        (None, False)
        if auth.creator or auth.has_ns_roles()
        else await noting_failures(sharing.readable(auth, org))
    )
    ns_list = await auth_context.rollup_member_namespaces(org, shares=shares)
    if not ns_list:
        if shares_cut:
            note_answered_unverified()
        return None
    hidden, cut = await noting_failures(auth_context.restricted_namespaces_hidden_from(org))
    params = {"nslist": ns_list, "me": me}
    speaker = ""
    if hidden != ["*"]:
        params["admin_ns"] = admin_ns = await _admin_namespaces(org, ns_list)
        if admin_ns:
            # A speaker saga is listed as `saga_view` serves it: to an admin of one of
            # its namespaces or of one it reached past them, through the caller's view,
            # which also leaves out the repositories the gate does not admit it to.
            repositories, repositories_cut = await noting_failures(
                auth_context.repositories_hidden(auth, org)
            )
            if repositories != ["*"]:
                hidden, cut = sorted({*hidden, *repositories}), cut or repositories_cut
                # A scope the parser refuses names no namespace and reaches none.
                speaker = (
                    f" OR (scope_type = 'speaker' AND notEmpty({SPEAKER_SCOPE_NAMESPACES})"
                    f" AND hasAny(arrayConcat({SPEAKER_SCOPE_NAMESPACES}, {REACHED_NAMESPACES}),"
                    " {admin_ns:Array(String)}))"
                )
    where = (
        " AND ((scope_type = 'namespace' AND scope_value IN {nslist:Array(String)})"
        " OR (scope_type = 'session' AND requester = {me:String}"
        f" AND JSONExtractString(scope_value, 'namespace') IN {{nslist:Array(String)}}){speaker})"
    )
    if speaker:
        where += await _speaker_view(
            auth, org, hidden, cut or shares_cut, params, held=SPEAKER_SCOPE_HELD, shares=shares
        )
    elif shares_cut:
        note_answered_unverified()
    return where, params


def _person_where(
    org: str, email: str, org_admin: bool, params: dict[str, Any], scope_where: str
) -> str:
    """The rows of one person's erasures: speaker sagas whose stored scope holds the
    email's hash, and (for an org-wide admin) user sagas of that user id. The emails are
    read from the parse the filter's admin term makes (`SPEAKER_SCOPE_NAMESPACES` in
    `scope_where`, `_list_scope`'s), and by path in a filter with none, as its view reads
    the held namespaces."""
    try:
        params["person"] = person_hash(org, "email", email)
    except ValueError:
        params["person"] = ""
    params["person_email"] = email.strip().lower()
    params["org_admin"] = org_admin
    parsed = SPEAKER_SCOPE_NAMESPACES in scope_where
    emails = SPEAKER_SCOPE_EMAILS if parsed else SPEAKER_SCOPE_EMAILS_BY_PATH
    return (
        f" AND ((scope_type = 'speaker' AND has({emails}, {{person:String}}))"
        " OR (scope_type = 'user_id' AND lowerUTF8(scope_value) = {person_email:String}"
        " AND {org_admin:Bool}))"
    )


async def _administers_any(auth: AuthInfo | None, org: str, params: Mapping[str, Any]) -> bool:
    """Whether the caller is admin anywhere in `org`; `params` are `_list_scope`'s, whose
    member and admin namespaces are not read twice."""
    if auth is None or authz.org_wide_admin(auth, org):
        return True
    if auth_context.flat_star_claim(auth):
        return auth.has_role(Role.ADMIN)
    if "admin_ns" in params:
        return bool(params["admin_ns"])
    return bool(await _admin_namespaces(org, params["nslist"]))


def _person_key(input: ErasureListInput) -> str:
    """What binds a list cursor to its `person_email`: the email's hash, '' for none."""
    if not input.person_email:
        return ""
    try:
        return person_hash(input.org, "email", input.person_email)
    except ValueError:
        return "-"  # a blank email lists nothing, and its cursor fits no other list


def _shown_scope_of_row(auth: AuthInfo | None, r: Mapping[str, Any]) -> str:
    if str(r["scope_type"]) == "speaker":
        namespaces = list(r.get("speaker_namespaces") or [])
        if not namespaces:  # a scope the parser refuses, shown as erasure.status shows it
            return summary_of_scope(None)
        return speaker_summary_of(
            namespaces,
            int(r.get("n_emails") or 0),
            int(r.get("n_slack") or 0),
            int(r.get("n_names") or 0),
            int(r.get("n_upstream") or 0),
        )
    return _scope_for_reader(auth, str(r["scope_type"]), str(r["scope_value"]))


async def handle_erasure_list(input: ErasureListInput) -> ErasureListOutput:
    """Audit-shaped roll-up of the org's erasures the caller may see: the
    org-wide view for an org admin, the namespace sagas of the caller's own
    namespaces otherwise. Every answer, an empty one included, says what a user
    erasure erases."""
    with repositories_read_once():  # its scope, views and hold waits read the registry once
        out = await _erasure_list(input)
    out.user_erasure_sentence = USER_ERASURE_SENTENCE
    return out


async def _erasure_list(input: ErasureListInput) -> ErasureListOutput:
    # A person's list binds the email's hash too; a list without one keeps the scope a
    # build before `person_email` issued its cursors under.
    person = _person_key(input)
    cursor_scope = ("erasure.list", input.org, input.status or "", *([person] if person else []))
    after = decode_bound_cursor(input.cursor, cursor_scope) if input.cursor else None
    scope = await _list_scope(input.org)
    if scope is None:
        return ErasureListOutput(rows=[])
    auth = auth_context.current_auth()
    where, params = scope[0], dict(scope[1])
    if input.person_email:
        if not await _administers_any(auth, input.org, params):
            return ErasureListOutput(rows=[])
        org_admin = auth is None or authz.org_wide_admin(auth, input.org)
        where += _person_where(input.org, input.person_email, org_admin, params, where)
    read = await erasure_ledger.list_requests(
        input.org,
        status=input.status or None,
        limit=input.limit + 1,
        scope_where=where,
        scope_params=params,
        after=after,
    )
    rows = read[: input.limit]
    next_cursor = None
    if len(read) > input.limit:
        next_cursor = encode_bound_cursor(
            cursor_scope, rows[-1]["requested_at"], str(rows[-1]["id"])
        )
    if not authz.is_platform_admin(auth):
        rows = [codes_only(r) if r.get("mirror_marked") else r for r in rows]
    # One read of the page's wait rows; a withheld mirror receipt carries no hold field.
    fields = await _hold_fields(
        "erasure.list",
        input.org,
        [
            (str(r["id"]), str(r["scope_type"]), str(r["scope_value"]))
            for r in rows
            if not (r.get("mirror_marked") and not authz.is_platform_admin(auth))
        ],
    )
    out = ErasureListOutput(
        rows=[
            ErasureListRow(
                erasure_id=str(r["id"]),
                scope_type=str(r["scope_type"]),
                scope_value=_shown_scope_of_row(auth, r),
                requester=str(r["requester"]),
                reference=str(r.get("reference") or ""),
                status=cast("ErasureStatus", r["status"]),
                requested_at=r["requested_at"],
                completed_at=r["completed_at"],
                failure_reason=shown_reason(str(r.get("failure_reason") or "")),
                steps_completed_count=int(r.get("steps_completed_count") or 0),
                reversals_count=int(r.get("reversals_count") or 0),
                residue_count=int(r.get("residue_count") or 0),
                verified_at=r.get("verified_at"),
            )
            for r in rows
        ],
        next_cursor=next_cursor,
        truncated=next_cursor is not None,
    )
    counts = {
        row_out.erasure_id: {str(k): int(n) for k, n in dict(r.get("speaker_counts") or {}).items()}
        for row_out, r in zip(out.rows, rows, strict=True)
        if row_out.scope_type == "speaker"
    }
    # Derived counts only for a saga that ran its derived step; `codes_only` emptied a
    # withheld mirror receipt's steps above, so it answers none.
    derived = await _derived_fields(
        "erasure.list",
        input.org,
        {
            row_out.erasure_id: counts[row_out.erasure_id]
            for row_out, r in zip(out.rows, rows, strict=True)
            if row_out.erasure_id in counts and speaker_derived.ran(r.get("steps_completed") or ())
        },
    )
    for row_out, r in zip(out.rows, rows, strict=True):
        if row_out.erasure_id in counts:
            _set_speaker_counts(row_out, counts[row_out.erasure_id])
        if (found := derived.get(row_out.erasure_id)) is not None:
            included = _included_mirrors(str(r["scope_value"])) if found.lines else ()
            _set_derived_counts(row_out, found, included)
        if (f := fields.get(row_out.erasure_id)) is not None:
            _set_hold_fields(row_out, f)
    return out
