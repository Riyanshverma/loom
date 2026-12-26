"""Namespace registry handlers: register, list, get, delete, browse.

Self-service membership is namespace_membership.py, snapshot/restore
namespace_snapshot.py, taxonomy and categories namespace_catalog.py.

Wire models live in server/identity/api/models.py; the Operation registry is
in server/identity/api/ops_namespace.py.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple

from clickhouse_connect.driver.exceptions import ClickHouseError

from server.auth import (
    fail_closed,
    identity_index,
    machines,
    namespace_labels,
    namespace_rows,
    working,
)
from server.auth.aliases import lowered, subject_aliases, verified_owner
from server.auth.claim_codes import CLAIMED_TAG
from server.auth.grant_claims import account_change, retention_clauses_change
from server.auth.sharing import PERSONAL_ALIAS, is_collection, is_personal
from server.core import (
    governance_journal,
    grant_cache,
    instances,
    pg,
    pg_grants,
    pg_namespace_types,
    pg_registry,
    request_work,
)
from server.core.ch import CHClient, get_client, own_write_reads, query_step_tag
from server.core.ch_params import none_of
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import (
    BackendUnavailableError,
    BadConfigError,
    HoldsUnreadableError,
    PreconditionFailedError,
    RetentionAppliesError,
    ValidationError,
)
from server.core.governance_fields import WRITER_PROPOSALS_MIGRATION
from server.core.grant_sql import UNENDED_GRANT
from server.core.listed_names import quoted_name, quoted_scope
from server.core.naming import (
    RESERVED_REFUSED,
    SSO_NAMESPACE_PREFIX,
    WILDCARD_REFUSED,
    is_reserved_name,
    reserved_for_sso,
)
from server.core.numbers import float32_shown
from server.core.principals import COLLECTION_PREFIX, is_public
from server.core.retention_stamps import EPOCH
from server.core.ttl_cache import MISS, TtlCache
from server.identity.api.models import (
    NamespaceBrowseInput,
    NamespaceBrowseOutput,
    NamespaceDeleteInput,
    NamespaceDeleteOutput,
    NamespaceGetInput,
    NamespaceGetOutput,
    NamespaceListInput,
    NamespaceListOutput,
    NamespaceRegisterInput,
    NamespaceRegisterOutput,
    ProtectedCounts,
    _BrowseEntry,
    _NamespaceEntry,
)
from server.identity.app import (
    answer_defaults,
    attribution_settings,
    capture_switches,
    decision_categories,
    facet_grouping,
    label_settings,
    namespace_classification,
    namespace_kinds,
    namespace_lifecycle,
    registration,
    retention_stamp,
    reviewers,
)
from server.identity.app.grants import listed_subject, public_reserved
from server.identity.app.namespace_autoregister import classify_kind, refuse_new_name
from server.identity.app.policy_gate import gate_row
from server.identity.domain import join_policy as _jp
from server.identity.domain import settings_preview
from server.identity.domain.account_ties import owner_moved
from server.identity.domain.clean_up import clean_up_auto_of
from server.identity.store import grants as grants_repo
from server.identity.store import namespace_guides
from server.identity.store import namespaces as namespaces_repo
from server.identity.store import retention as retention_repo
from server.knowledge.api.models_anchors import DocumentRulesOut
from server.knowledge.app import client_channel, document_rules, legal_holds
from server.knowledge.app.sources import (
    deactivate_namespace_sources,
    is_personal_namespace,
    sources_lease,
)
from server.knowledge.domain.legal_holds import HoldsUnreadable, unreadable_message
from server.memory.app import namespace_retrieval_defaults as _rd
from server.memory.app.namespace_types import declared_row
from server.memory.app.provenance import writer_actor
from server.memory.domain import code_change, curator, protection, review_policy
from server.observability import audit, budget, degradations
from server.observability.budget_shape import note_budget_shape
from server.operations.base import Role, grant_rank

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.identity.api.models_labels import LabelSettingsOut

log = logging.getLogger(__name__)


def resolve_subject(input_subject: str | None = None) -> str:
    """Return the caller's identity for a self-service op.

    Reads the request-scoped auth ContextVar; falls back to an explicit
    `subject` field in dev mode. Raises `ValidationError` when neither
    is available.
    """
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is not None and auth.subject:
        return auth.subject
    if input_subject:
        return input_subject
    # Single-user mode has no authenticated caller; synthesize a stable
    # identity so self-service ops work without auth scaffolding.
    from server.settings import settings

    if settings.effective_identity_provider() == "single-user":
        return "you"
    from server.core.errors import ValidationError

    raise ValidationError(
        "no authenticated caller; either supply a JWT (with "
        "LOOM_AUTH_REQUIRED=true) or pass `subject` in the request body"
    )


async def _is_admin(
    auth: AuthInfo | None, org: str, namespace: str, caller: str, *, hides_answer: bool = True
) -> bool:
    """ADMIN on (org, namespace). An authenticated caller is decided by the
    canonical check, so a scoped token's ns_roles entry is its ceiling there;
    with auth off the caller's own grant decides, as it always has. `hides_answer`
    as `row_in_scope` reads it."""
    from server.auth.authz import _lookup_grant, row_in_scope

    if auth is not None:
        return await row_in_scope(org, namespace, Role.ADMIN, hides_answer=hides_answer)
    grant_role = await _lookup_grant(org, namespace, caller)
    return grant_role is not None and grant_role.value >= Role.ADMIN.value


async def scoped_token_reaches(org: str, namespace: str, required_role: Role) -> bool:
    """Whether a token with a role map (`ns_roles`) holds `required_role` on (org, namespace)
    by the gate's own check (`row_in_scope`: its map entry, its write claim and its
    subject's grant cap), and whether a token without one writes there by its write claim
    (`ns_write`). True for any other caller, whom the path's own check decides. A scoped
    token is its own ceiling: it registers a new name, restores into a new target or
    completes a first write's registration only where its map or its write claim reaches,
    as `collection.create` does."""
    from server.auth.authz import row_in_scope
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None:
        return True
    if not auth.has_ns_roles():
        return not auth.write_namespaces or auth.can_write(org, namespace)
    return await row_in_scope(org, namespace, required_role)


async def insert_admin_grant(ch: CHClient, org: str, namespace: str, subject: str) -> None:
    """Insert the admin grant of the namespace `subject` created, or restored a snapshot
    into, on `(org, namespace)`: for `subject`, or a delegated token's creator
    (`registration.admin_grantee`), granted by that grantee, as `grant_self_admin` does. A
    restore into a namespace that exists writes it again.

    Idempotent — re-inserting replaces the prior row on RMT merge.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    grantee = registration.admin_grantee(namespace, subject)
    await grants_repo.insert_rows(
        [
            {
                "org": org,
                "namespace": namespace,
                "subject": grantee,
                "role": "admin",
                "granted_at": now,
                "granted_by": grantee,
                "revoked_at": None,
                "expires_at": None,
                "reason": "",
                "version": time.time_ns(),
            }
        ],
        ch=ch,
    )


def _row_kind(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, *, holds_rows: bool = False
) -> str:
    """The kind of the registry row a call writes. A new name takes the kind sent; with
    none sent, `bench` for a bench traffic class, else the name's (`classify_kind`), the
    same call the first-write hook makes, so registering a bench-prefixed name first and
    writing to it second lands the same row as the bare write would. A registered
    namespace takes the kind sent, else its stored one (an empty one reads as `memory`),
    whatever its name or the class sent. `bench` is a new name's only: the idle collection
    (`namespace_gc`) erases a bench namespace, so a registered namespace of another kind
    refuses it, and a name with no registry row that holds rows (`holds_rows`) takes
    `bench` from its name only: outside the bench prefixes it refuses the kind sent and
    keeps its name's kind under a bench class."""
    if existing is None:
        named = classify_kind(input.namespace)
        if holds_rows and named != "bench":
            if input.kind == "bench":
                raise ValidationError(
                    f"{quoted_name(input.namespace)} holds rows, and kind 'bench' is given "
                    "to a name that holds rows only under a bench prefix: leave kind out to "
                    f"register it as a {named} namespace, or register a new name as bench",
                    field="kind",
                    reason="bench_on_in_use",
                )
            return input.kind or named
        if input.kind is None and input.traffic_class == "bench":
            return "bench"
        return input.kind or named
    stored = str(existing.get("kind") or "memory")
    if input.kind == "bench" and stored != "bench":
        raise ValidationError(
            f"{quoted_name(input.namespace)} is registered as a {stored} namespace, and kind "
            "'bench' is given to a new name only: leave kind out to keep its kind, or "
            "register a new name as bench",
            field="kind",
            reason="bench_on_registered",
        )
    return input.kind or stored


def registry_row(
    input: NamespaceRegisterInput,
    existing: dict[str, Any] | None,
    now: datetime,
    *,
    retention_lowered: bool = False,
    retention_lengthened: bool = False,
    holds_rows: bool = False,
) -> dict[str, Any]:
    """The loom.namespaces row `namespace.register` writes for `input`.

    One builder for every path that creates a registry row — the register handler and the
    first-write auto-registration — so a row born from a bare write carries the same
    defaults and preserve-on-update rules as one born from the form. The row is the whole
    write: per-namespace TTL policy is never applied here, so inserting it issues no ALTER.
    `holds_rows` is the handler's read of a name with no registry row (`_row_kind`).
    """
    # Lazy: the auto-register module imports the operation registry, which imports this one.
    from server.auth.agents import TAG_PREFIX as MACHINE_TAG
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG

    # A workload trust's mark is the trust's to give, and an agent claim's mark the
    # claim's: dropped from the form, carried forward from the row. Only a trust's
    # mark binds the owner.
    stored = [str(t) for t in (existing or {}).get("tags") or [] if str(t).startswith(MACHINE_TAG)]
    trust_made = [t for t in stored if t != CLAIMED_TAG]
    # Omitted tags keep the row's; a list sent replaces them.
    sent = input.tags if input.tags is not None else (existing or {}).get("tags") or []
    tags = [str(t) for t in sent if not str(t).startswith(MACHINE_TAG)] + stored
    owner = existing["owner_email"] if existing and trust_made else input.owner_email
    if existing:
        # The `auto-registered` marker, the owner a first write named's right to edit the
        # row (`owner_completes`), is the row's like a machine mark: never taken from the
        # form, carried forward until the owner changes, as a corrected owner does not
        # inherit the right of the one a first write named.
        marked = AUTO_REGISTER_TAG in (existing.get("tags") or [])
        kept = marked and owner == str(existing.get("owner_email") or "")
        tags = [t for t in tags if t != AUTO_REGISTER_TAG] + ([AUTO_REGISTER_TAG] if kept else [])
    if input.traffic_class:
        # The traffic class rides the row as the onboarding kit's tag
        # `traffic_class:<value>`: one tag, which a class sent replaces.
        from server.observability.traffic_class import TAG_PREFIX

        tags = [t for t in tags if not str(t).startswith(TAG_PREFIX)]
        tags.append(f"{TAG_PREFIX}{input.traffic_class}")
    # Preserve the logging toggle on omit (None) — a settings-only re-register must not
    # silently re-enable a disabled namespace. A BRAND-NEW namespace starts False:
    # transcript capture is opt-in, so it waits for someone to ask for it rather than
    # arriving on and relying on the owner to notice and refuse.
    logging_on = (
        input.conversation_logging_enabled
        if input.conversation_logging_enabled is not None
        else (bool(existing["conversation_logging_enabled"]) if existing else False)
    )
    stored_classification = str((existing or {}).get("classification") or "standard")
    classification = input.classification or stored_classification
    return {
        "org": input.org,
        "namespace": input.namespace,
        # An agent's namespace is bound to the agent (its exchange checks it).
        "owner_email": owner,
        "description": _set_or_stored(input.description, existing, "description", ""),
        # A collection's title is collection.create's to set; never from this form.
        "title": str((existing or {}).get("title") or ""),
        "kind": _row_kind(input, existing, holds_rows=holds_rows),
        "tags": tags,
        # The classification is carried forward, and set from the form only to restrict
        # (`admit_restrict` judged it). A restricted row stays restricted through every
        # settings write; widening is a separate, audited operator step.
        "classification": classification,
        # The join policy is carried forward unless the form set it; a settings-only write
        # never resets how a namespace is joined. The write that restricts the row leaves
        # it closed or approval.
        "join_policy": _join_policy(
            input, existing, restricts=classification != stored_classification
        ),
        # The retrieval defaults are carried forward unless the form set them; `{}` (all
        # knobs unset) stores '' and clears them.
        "retrieval_defaults": (
            _rd.serialize(input.retrieval_defaults)
            if input.retrieval_defaults is not None
            else str((existing or {}).get("retrieval_defaults") or "")
        ),
        # …and a restricted row is never public, whatever the form said.
        "visibility": (
            "private"
            if classification == "restricted"
            else _set_or_stored(input.visibility, existing, "visibility", "private")
        ),
        "active": _set_or_stored(input.active, existing, "active", True),
        # No reader left; the full row still carries the stored value.
        "auto_promote_enabled": bool((existing or {}).get("auto_promote_enabled") or False),
        "conversation_logging_enabled": logging_on,
        "conversation_logging_set_at": _logging_set_at(input, existing, logging_on),
        # Tri-state (None = inherit the server default): an omitted value keeps the
        # stored choice, so an unrelated settings write never resets someone's
        # privacy choice; an explicit null returns it to inherit. The write below
        # calls `capture_consent.invalidate`, so a toggle skips the 60 s cache.
        "capture_generation_io": _sent_or_stored(input, existing, "capture_generation_io"),
        "coverage_sweep": _sent_or_stored(input, existing, "coverage_sweep"),
        "user_corrections": _set_or_stored(
            input.user_corrections, existing, "user_corrections", None
        ),
        "link_suggestions": _set_or_stored(
            input.link_suggestions, existing, "link_suggestions", None
        ),
        "consolidation_enabled": _set_or_stored(
            input.consolidation_enabled, existing, "consolidation_enabled", False
        ),
        "daily_cost_cap_usd": _set_or_stored(
            input.daily_cost_cap_usd, existing, "daily_cost_cap_usd", 0.0
        ),
        "daily_user_cost_cap_usd": _set_or_stored(
            input.daily_user_cost_cap_usd, existing, "daily_user_cost_cap_usd", 0.0
        ),
        "budget_alert_inbox": _set_or_stored(
            input.budget_alert_inbox, existing, "budget_alert_inbox", ""
        ),
        "reminder_inbox": _set_or_stored(input.reminder_inbox, existing, "reminder_inbox", ""),
        # Same tri-state rule: an explicit null inherits LOOM_CONFLICT_THRESHOLD.
        "conflict_threshold": _sent_or_stored(input, existing, "conflict_threshold"),
        "retention_days": _set_or_stored(input.retention_days, existing, "retention_days", 0),
        "warm_days": _set_or_stored(input.warm_days, existing, "warm_days", 0),
        **_retention_change(input, existing, now, retention_lowered, retention_lengthened),
        "requires_approval": _set_or_stored(
            input.requires_approval, existing, "requires_approval", False
        ),
        "rerank_endpoint": _set_or_stored(input.rerank_endpoint, existing, "rerank_endpoint", ""),
        "rerank_prompt_template": _set_or_stored(
            input.rerank_prompt_template, existing, "rerank_prompt_template", ""
        ),
        "classify_endpoint": _set_or_stored(
            input.classify_endpoint, existing, "classify_endpoint", ""
        ),
        "classify_prompt_template": _set_or_stored(
            input.classify_prompt_template, existing, "classify_prompt_template", ""
        ),
        "default_conflict_policy": _set_or_stored(
            input.default_conflict_policy, existing, "default_conflict_policy", "auto_reinforce"
        ),
        "captured_conflict_policy": _form_value_or_stored(
            input, existing, "captured_conflict_policy", "manual_review"
        ),
        "captured_conflict_confidence": _form_value_or_stored(
            input, existing, "captured_conflict_confidence", 0.98
        ),
        "auto_promote_gate": str((existing or {}).get("auto_promote_gate") or "k_supporters"),
        "evidence_threshold": int((existing or {}).get("evidence_threshold") or 5),
        # Preserved unless the form set it.
        "proposal_policy": (
            _serialize_proposal_policy(input.proposal_policy)
            if input.proposal_policy is not None
            else str((existing or {}).get("proposal_policy") or "")
        ),
        "code_change_policy": _set_or_stored(
            input.code_change_policy, existing, "code_change_policy", ""
        ),
        # Preserved unless the form set it, a mode this build does not know included.
        "curator_mode": _set_or_stored(input.curator_mode, existing, "curator_mode", ""),
        **{rule.column: _person_rule(input, existing, rule.column) for rule in PERSON_RULES},
        "clean_up_auto": _set_or_stored(input.clean_up_auto, existing, "clean_up_auto", ""),
        # Preserve auth fields written by self_signup, else a
        # settings-only update wipes the user's login silently.
        "contact_email": ((existing or {}).get("contact_email") or ""),
        "password_hash": ((existing or {}).get("password_hash") or ""),
        "released_aliases": list((existing or {}).get("released_aliases") or []),
        # An omitted lifecycle field keeps the stored column (`namespace_lifecycle.patch_of`).
        **namespace_lifecycle.stored(existing),
        **namespace_lifecycle.patch_of(input),
        # An omitted set keeps the stored one; [] clears it.
        answer_defaults.FIELD: _set_or_stored(
            answer_defaults.sent(input), existing, answer_defaults.FIELD, []
        ),
        # An omitted list keeps the stored one (`decision_categories.patch_of`).
        **decision_categories.stored(existing),
        **decision_categories.patch_of(input),
        # Changed only by a confirmed opt-out change (`attribution_settings`), which the
        # handler sets on this row; every other write carries the stored list.
        "attribution_opt_out": str((existing or {}).get("attribution_opt_out") or "[]"),
        # Preserved unless the form set it, a value this build does not know included.
        "facet_person_grouping": _set_or_stored(
            input.facet_person_grouping, existing, "facet_person_grouping", "allow"
        ),
        # Not on the form: a re-register keeps the namespace's own override and birth date.
        "duplicate_threshold": (existing or {}).get("duplicate_threshold"),
        "created_at": (existing or {}).get("created_at") or now,
        "updated_at": now,
    }


def _logging_set_at(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, logging_on: bool
) -> int:
    """When the Record conversations switch was last changed, in epoch milliseconds: now
    when this write sends the flag and the row is new or held the other value, else the
    stored stamp (0 for a new row). A settings save that leaves the switch alone keeps
    the stamp, so no member is told about recording again. An off sent to a row that is
    off with no stamp is stamped too: `logging_never_set` would otherwise rest on this
    call's audit row, which lands after the answer."""
    stored = int((existing or {}).get("conversation_logging_set_at") or 0)
    if input.conversation_logging_enabled is None:
        return stored
    unchanged = (
        existing is not None and bool(existing.get("conversation_logging_enabled")) == logging_on
    )
    if unchanged and (logging_on or stored):
        return stored
    return int(time.time() * 1000)


def _retention_change(
    input: NamespaceRegisterInput,
    existing: dict[str, Any] | None,
    now: datetime,
    retention_lowered: bool,
    retention_lengthened: bool = False,
) -> dict[str, Any]:
    old = existing or {}
    before = (int(old.get("retention_days") or 0), int(old.get("warm_days") or 0))
    after = (
        before[0] if input.retention_days is None else int(input.retention_days),
        before[1] if input.warm_days is None else int(input.warm_days),
    )
    return retention_change(
        existing, after, now, lowered=retention_lowered, lengthened=retention_lengthened
    )


def retention_change(
    existing: dict[str, Any] | None,
    after: tuple[int, int],
    now: datetime,
    *,
    lowered: bool,
    lengthened: bool,
) -> dict[str, Any]:
    """When the namespace's own retention or tiering last changed, and when a change last
    shortened (`lowered`) or lengthened (`lengthened`) what its rows keep, both judged by
    the caller: the `retention_recalc` worker follows a lowering, and the TTL clauses hold
    a lengthening until its restamp. Carried forward when `after`, the new
    (retention_days, warm_days), is what `existing` holds."""
    old = existing or {}
    before = (int(old.get("retention_days") or 0), int(old.get("warm_days") or 0))
    changed = old.get("retention_changed_at") or EPOCH
    lowered_at = old.get("retention_lowered_at") or EPOCH
    lengthened_at = old.get("retention_lengthened_at") or EPOCH
    if after != before:
        changed = now
        if lowered:
            lowered_at = now
        if lengthened:
            lengthened_at = now
    return {
        "retention_changed_at": changed,
        "retention_lowered_at": lowered_at,
        "retention_lengthened_at": lengthened_at,
    }


def _set_or_stored(value: Any, existing: dict[str, Any] | None, column: str, fresh: Any) -> Any:
    """`value` when the caller set it, else the stored column, else a fresh row's `fresh`."""
    if value is not None:
        return value
    stored = (existing or {}).get(column)
    return fresh if stored is None else stored


def _switch(value: Any) -> bool | None:
    """A stored tri-state switch as served: None when never set."""
    return None if value is None else bool(value)


def _sent_or_stored(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, field: str
) -> Any:
    """A tri-state setting whose None means inherit: the sent value, even an
    explicit null, else the stored one (None on a fresh row)."""
    if field in input.model_fields_set:
        return getattr(input, field)
    return (existing or {}).get(field)


def _form_value_or_stored(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, field: str, fresh: Any
) -> Any:
    """An omitted settings field keeps the row read under account_change; an explicit
    field value is the administrator's edit. Fresh rows use the field's default."""
    if field in input.model_fields_set:
        return getattr(input, field)
    stored = (existing or {}).get(field)
    return fresh if stored is None else stored


def _serialize_proposal_policy(policy: Any) -> str:
    from server.memory.domain.proposal_policy import serialize_policy

    return serialize_policy(policy)


def _parse_proposal_policy(raw: Any) -> Any:
    from server.memory.domain.proposal_policy import parse_policy

    return parse_policy(raw)


def refuse_curator_mode(row: dict[str, Any]) -> None:
    """Refuse the registry row `row` when it holds a curator mode other than `off` where
    no pass may read: a namespace of another kind holds no memory, and a person's own
    namespace is never read by one. `off` is taken everywhere. `row` is the row the call
    writes: a mode the call omits is kept from the stored row, so it is judged with the
    kind and the owner the same call gives the namespace."""
    mode = curator.stored_mode(row["curator_mode"])
    if mode == curator.MODE_OFF:
        return
    namespace, kind = row["namespace"], row["kind"]
    turn_off = f"send curator_mode {curator.MODE_OFF!r}"
    if kind != "memory":
        raise ValidationError(
            f"only a memory namespace takes curator_mode {mode!r}, and this call leaves "
            f"{namespace!r} a {kind} namespace holding it; {turn_off}"
        )
    # Claimed at signup whether the row is active or soft-deleted: a restore reactivates
    # a soft-deleted row with every column it holds.
    if is_personal_namespace(namespace, claimed_at_signup=row["owner_email"] == namespace):
        raise ValidationError(
            f"{namespace!r} is a person's own namespace and takes no curator mode but "
            f"{curator.MODE_OFF!r}, and this call leaves it holding {mode!r}; {turn_off}, "
            "or set the mode on a shared namespace",
            code="PERSONAL_NAMESPACE",
        )


def _join_policy(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, *, restricts: bool
) -> str:
    """The join policy a write stores: the form's, else the stored one; the write that
    restricts the row (`restricts`) stores `approval` unless that is `closed` or
    `approval`."""
    policy = (
        input.join_policy
        if input.join_policy is not None
        else str((existing or {}).get("join_policy") or "inherit")
    )
    return policy if not restricts or policy in ("closed", "approval") else "approval"


async def admit_restrict(input: NamespaceRegisterInput, existing: dict[str, Any] | None) -> str:
    """Refuse turning `existing` restricted unless it is a registered namespace whose
    classification this op writes (not a repository's or a tracker's), a person on a server that
    requires sign-in sends it, and that person would pass the restricted gate at admin
    once it is restricted: a live direct admin grant of their own, and a token that names
    the namespace or their own sign-in. Answers the person's actor, which the change's
    audit row names. The caller has passed `require_admin_of_existing`. Nothing is written
    on a refusal."""
    from server.auth.authz import (
        UnwieldedRefusal,
        note_admitted,
        restricted_refusal,
        unwielded_note,
    )
    from server.auth.context import current_auth
    from server.core.errors import AuthInsufficientError
    from server.memory.domain import trust
    from server.settings import settings

    if existing is None:
        raise ValidationError(
            "register the namespace first; classification restricts a registered namespace",
            reason="restrict_unregistered",
        )
    kind = str(existing.get("kind") or "")
    if kind == "code":
        raise ValidationError(
            "a repository's namespace is restricted with code.repo.set_access, the one writer "
            "of its classification",
            reason="restrict_repository",
        )
    if kind == "tracker":
        raise ValidationError(
            "a tracker namespace is restricted by its tracker source's namespace mapping "
            "(tracker.source.set_mapping, restricted), the one writer of its classification",
            reason="restrict_tracker",
        )
    person = reviewers.person()
    if person is None or not settings.auth_actually_required():
        auth = current_auth()
        if settings.auth_actually_required() and auth is not None and auth.subject:
            raise AuthInsufficientError("Only a person can restrict a namespace.")
        raise ValidationError("Sign in to restrict a namespace.", reason="signed_out")
    refused = await restricted_refusal(person, Role.ADMIN, input.org, input.namespace)
    if refused is not None:
        refusal = (
            f"restricting {quoted_name(input.namespace)} needs a direct admin grant of your "
            "own there, and your sign-in or a token that names it; with this token you would "
            "lose access"
        )
        # Where wielding a held platform_admin would pass, the gate says so.
        noted = isinstance(refused, UnwieldedRefusal)
        raise AuthInsufficientError(
            unwielded_note(refusal, noted, person), reason="restrict_would_lock_out"
        ) from refused
    # Decided here and not by the gate, which notes what it admits. An owner completing
    # the registration passed no admin check in `require_admin_of_existing`, so without
    # this note the call's stored answer would record none.
    note_admitted(person, input.org, input.namespace, Role.ADMIN)
    return trust.actor_for(person.subject, is_service_account=False)


class PersonRule(NamedTuple):
    """A rule of a namespace only a person changes (`admit_person_rule`)."""

    column: str  # of loom.namespaces, and the field of the register
    changes: str  # what changes, in the refusals
    needs: str  # what a server that requires no sign-in cannot do
    migration: int  # every live replica runs it before the rule turns on
    behind: str  # the refusal until then
    admits: Callable[[], bool]  # whether the caller is one who may change it


PERSON_RULES: Final = (
    PersonRule(
        "review_policy",
        "a namespace's review policy",
        "independent review cannot be turned on",
        review_policy.REVIEW_POLICY_MIGRATION,
        "not every replica enforces the review policy; retry after the rollout",
        lambda: reviewers.person() is not None,
    ),
    PersonRule(
        "writer_proposals",
        "whether writers must submit proposals",
        "writer proposals cannot be required",
        WRITER_PROPOSALS_MIGRATION,
        machines.ROLLOUT_INCOMPLETE,
        reviewers.own_call,
    ),
    # A person's own call, as for the memories it protects: an agent holding a token its
    # person made would turn it off and then change them.
    PersonRule(
        "memory_protection",
        "whether memories are protected",
        "memories cannot be protected",
        protection.MEMORY_PROTECTION_MIGRATION,
        machines.ROLLOUT_INCOMPLETE,
        reviewers.own_call,
    ),
)


async def admit_person_rule(rule: PersonRule, after: str, ch: CHClient) -> str:
    """Refuse a change of a namespace's `rule` to the stored `after` unless a person makes
    it, and a turn-on unless the server requires sign-in and every live replica enforces
    the rule. Answers the person's actor, which the change's audit row names. The caller
    has passed the admin check."""
    from server.auth.context import current_auth
    from server.core.errors import AuthInsufficientError, OverloadedError
    from server.memory.domain import trust
    from server.settings import settings

    principal = current_auth()
    if principal is None or not principal.subject:
        raise ValidationError(f"Sign in to change {rule.changes}.", reason="signed_out")
    if not rule.admits():
        raise AuthInsufficientError(f"Only a person can change {rule.changes}.")
    if review_policy.rule_on(after):
        if not settings.auth_actually_required():
            raise ValidationError(
                f"This server does not require sign-in, so {rule.needs}.", reason="signed_out"
            )
        # An older build stores what the rule refuses, and an unread fleet refuses.
        if not await machines.fleet_at(ch, rule.migration):
            raise OverloadedError(rule.behind, retry_after_s=30, reason="rollout_incomplete")
    note_budget_shape("review_policy")
    return trust.actor_for(principal.subject, is_service_account=False)


def _person_rule(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, column: str
) -> str:
    """The stored value of a `PERSON_RULES` column: the form's word, or without one what is
    stored, a word this build does not know included."""
    word = getattr(input, column)
    if word is not None:
        return review_policy.stored(word)
    return str((existing or {}).get(column) or "")


def _is_auto_registered_owner(existing: dict[str, Any], caller: str) -> bool:
    """True when `existing` was written by the first-write hook and `caller` is the owner it
    named."""
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG

    tags = [str(t) for t in (existing.get("tags") or [])]
    owner = str(existing.get("owner_email") or "")
    return AUTO_REGISTER_TAG in tags and bool(caller) and owner == caller


async def require_admin_of_existing(
    existing: dict[str, Any],
    org: str,
    namespace: str,
    caller: str,
    *,
    visibility: str | None,
    owner_may_complete: bool = True,
) -> None:
    """Refuse `caller` unless it may rewrite the registered (active or soft-deleted) row
    `existing`: the check `namespace.register` and `namespace.restore` both apply.
    `owner_may_complete=False` refuses the auto-registered owner who holds no admin. A
    restore passes it, since it writes grants (completing the registration grants
    nothing); so does a change of the attribution opt-out list, which only an admin
    reads, of a label setting or of the decision categories."""
    from server.auth.context import current_auth

    auth = current_auth()
    # A token with a role map that names no role here is refused first, in the words a
    # free or standard name gets: a restricted row's own refusal would tell it apart.
    if auth is not None and auth.has_ns_roles() and auth.effective_role(org, namespace) is None:
        raise await registration.not_admin_error(org, namespace, caller)
    # A restricted row is updated only by a principal who passes the two-factor ADMIN
    # check for it — a flat admin whose claim is `*`, the auto-registered owner and an
    # inherited grant do not qualify — and it never becomes public.
    if str(existing.get("classification") or "standard") == "restricted":
        from server.auth.authz import UnwieldedRefusal, restricted_refusal, unwielded_note
        from server.core.errors import AuthInsufficientError

        if auth is not None and (
            refused := await restricted_refusal(auth, Role.ADMIN, org, namespace)
        ):
            # Where wielding a held platform_admin would pass, the gate says so.
            noted = isinstance(refused, UnwieldedRefusal)
            refusal = f"{quoted_name(caller)} cannot update {quoted_scope(org, namespace)}"
            raise AuthInsufficientError(unwielded_note(refusal, noted, auth)) from refused
        if visibility == "public":
            raise AuthInsufficientError(
                f"{quoted_scope(org, namespace)} is restricted and cannot be made public"
            )
    completes = owner_may_complete and await owner_completes(existing, org, namespace, caller)
    if not completes and not await _is_admin(auth, org, namespace, caller):
        raise await registration.not_admin_error(org, namespace, caller)


async def owner_completes(existing: dict[str, Any], org: str, namespace: str, caller: str) -> bool:
    """Whether `caller` may complete the registration of `existing` without admin
    (`owners_complete`, for one row)."""
    return namespace in await owners_complete(org, {namespace: existing}, caller)


async def owners_complete(org: str, rows: dict[str, dict[str, Any]], caller: str) -> set[str]:
    """The namespaces of `rows` (registry rows by name) whose registration `caller` may
    complete without admin. A first write's row names the person who used the token as
    owner (none on a name in use, or for a service account's token:
    `namespace_autoregister.row_owner`), who may complete the form while nobody else holds
    a live grant there (the form sets who may join), one read for every row. A restricted
    row is never completed so: only its two-factor admin updates it. Only a token its
    principal uses itself completes it (`principal_own`): a role map, a delegated token, a
    subject acted for and a third-party client's session reach no further than their
    claim. A write claim bounds it as it bounded the first write."""
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is not None and not auth.principal_own:
        return set()
    asked = [
        ns
        for ns, row in rows.items()
        if _is_auto_registered_owner(row, caller)
        and str(row.get("classification") or "standard") != "restricted"
        and await scoped_token_reaches(org, ns, Role.WRITER)
    ]
    if not asked:
        return set()
    held = await grants_repo.held_by_others(
        org, asked, await subject_aliases(org, caller), ch=get_client()
    )
    return set(asked) - held


def refuse_sso_name(namespace: str) -> None:
    """A new namespace may not take a name single sign-on creates from an email."""
    if reserved_for_sso(namespace):
        raise ValidationError(
            f"'{SSO_NAMESPACE_PREFIX}' names are reserved for the accounts single sign-on creates"
        )


def refuse_unwritable_name(namespace: str) -> None:
    """A collection, an end user's personal one included, is reached only through its
    grants; no namespace operation writes its rows. `@me` names one only once the gate
    maps it, so the literal name is refused too. A mirror's or a code store's name is the
    index's alone. `*` names every namespace a token reaches, never one."""
    if namespace == "*":
        raise ValidationError(WILDCARD_REFUSED)
    if is_collection(namespace) or namespace == PERSONAL_ALIAS:
        raise ValidationError("a collection is changed with the collection operations only")
    if is_reserved_name(namespace):
        raise ValidationError(RESERVED_REFUSED)


async def _refuse_foreign_inboxes(input: NamespaceRegisterInput) -> None:
    """Refuse an inbox setting that names anything but a task inbox this namespace owns:
    whoever reads the inbox reads what the namespace sends there. An ownership read that
    fails raises, so an inbox that cannot be checked is not stored."""
    from server.tasks.app.inbox_notices import inbox_owned_by

    for field in ("budget_alert_inbox", "reminder_inbox"):
        inbox = getattr(input, field)
        if inbox and not await inbox_owned_by(input.org, input.namespace, inbox):
            raise ValidationError(
                f"{field} must name an existing task inbox owned by this namespace"
            )


async def _refuse_warm_days_without_a_volume(input: NamespaceRegisterInput, ch: Any) -> None:
    """A `warm_days` no table could apply is refused, not stored: no managed table's
    storage policy has the warm volume, as on ClickHouse Cloud, which has none."""
    if not input.warm_days:
        return
    from server.settings import settings
    from server.storage.retention_overrides import warm_volume_tables

    try:
        tables = await warm_volume_tables(ch, settings)
    except (ClickHouseError, OSError) as e:
        raise BackendUnavailableError("the storage policies could not be read") from e
    if not tables:
        raise ValidationError(
            f"warm_days needs the warm volume {settings.tiering_warm_volume_name!r} in a "
            "managed table's storage policy; none has it"
        )


async def _judge_retention(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, ch: Any
) -> tuple[bool, bool]:
    """Whether the call's `retention_days` shortens, and whether it lengthens, what the
    namespace's rows keep on some table, which depends on its org's default."""
    old_days = int((existing or {}).get("retention_days") or 0)
    if input.retention_days in (None, old_days):
        return False, False
    from server.settings import settings
    from server.storage.retention_overrides import lengthens_retention, lowers_retention

    new_days = int(input.retention_days)
    org_days = await _org_days(input.org, ch)
    return (
        lowers_retention(settings, old_days, new_days, org_days),
        lengthens_retention(settings, old_days, new_days, org_days),
    )


async def _org_days(org: str, ch: Any) -> int:
    """The org's default retention in days, 0 for none."""
    try:
        return (await retention_repo.org_days([org], ch=ch)).get(org, 0)
    except (ClickHouseError, OSError) as e:
        raise BackendUnavailableError("the retention state could not be read") from e


async def _clean_up_before(
    org: str, row: dict[str, Any], existing: dict[str, Any] | None, ch: Any
) -> str | None:
    """The stored `clean_up_auto` the write of `row` replaces with another; None when it
    keeps it. Refuses turning it on where memories are removed by age (none are under the
    Postgres authority): the clean-up leaves such a namespace alone."""
    before = str((existing or {}).get("clean_up_auto") or "")
    if row["clean_up_auto"] == before:
        return None
    if row["clean_up_auto"] and not pg.enabled():
        from server.settings import settings

        if row["retention_days"] or await _org_days(org, ch) or settings.retention_memory_days:
            raise RetentionAppliesError(
                "This namespace removes memories by age, so Loom does not expire single ones "
                "here on its own."
            )
    return before


async def _refuse_table_ttl_under_holds(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None
) -> None:
    """Refuse turning on or changing the namespace's own retention while a legal hold of
    it is active, where that retention reaches the documents or their chunks: a table
    TTL deletes by age and cannot honour a hold. Called under the namespace's directory
    row, which `knowledge.legal_hold.place` takes before it writes a hold."""
    from server.storage.retention_overrides import namespace_retention_applies

    old_days = int((existing or {}).get("retention_days") or 0)
    if not input.retention_days or input.retention_days == old_days:
        return
    if not (
        namespace_retention_applies("loom.documents") or namespace_retention_applies("loom.chunks")
    ):
        return
    try:
        held = await legal_holds.active_hold_count(input.org, input.namespace)
    except HoldsUnreadable as e:
        raise HoldsUnreadableError(unreadable_message("holds")) from e
    if held:
        raise BadConfigError(
            "This namespace has active legal holds, and a namespace retention deletes "
            "documents by age, which can't honour them. Use a source's retention instead.",
            reason="table_ttl",
            ttl="namespace",
            retention_days=input.retention_days,
        )


@asynccontextmanager
async def retention_admitted(
    row: dict[str, Any], existing: dict[str, Any] | None, lengthens: bool, ch: Any
) -> AsyncIterator[None]:
    """Hold the write of `row` under the retention admission its change needs. Under the
    Postgres authority a lengthening must fit the hold lists; on a ClickHouse-only
    deployment a new or changed value of the namespace's own must keep every TTL under
    `max_query_size`. Neither checks a change that only shrinks the clauses."""
    from server.storage import retention_admission, retention_state

    stamped = retention_state.stamped_clauses()
    old = existing or {}
    grows = any(row[c] and row[c] != int(old.get(c) or 0) for c in ("retention_days", "warm_days"))
    if not (lengthens if stamped else grows):
        yield
        return
    org, namespace = row["org"], row["namespace"]
    async with retention_clauses_change():
        try:
            if stamped:
                await retention_admission.admit(ch, org, namespace)
            else:
                await retention_admission.admit_named(
                    ch, org, namespace, int(row["retention_days"]), int(row["warm_days"])
                )
        except (ClickHouseError, OSError) as e:
            raise BackendUnavailableError("the retention state could not be read") from e
        yield


async def _applies_by(ch: Any, org: str, lowers: bool, lengthens: bool) -> datetime | None:
    """The estimate `retention_applies_by` answers; None when it cannot be read, since
    the change itself is written."""
    from server.storage import retention_admission

    try:
        return await retention_admission.applies_by(ch, org, lowers=lowers, lengthens=lengthens)
    except (ClickHouseError, OSError):
        log.warning("namespace.register: the retention estimate for %s could not be read", org)
        return None


def _forget_cached_settings(org: str, namespace: str) -> None:
    """Drop this replica's cached copies of the namespace's settings, so a change a user
    just made applies to its next request here instead of waiting out each cache's 60 s
    TTL. Non-fatal: the caches expire on their own regardless."""
    try:
        from server.observability import capture_consent as _consent

        _consent.invalidate(org, namespace)
    except Exception:  # noqa: BLE001 — the cache expires on its own
        pass
    try:
        from server.memory.app import coverage_sweep_gate as _sweep_gate

        _sweep_gate.invalidate(org, namespace)
    except Exception:  # noqa: BLE001 — the cache expires on its own
        pass
    from server.memory.app.proposals import invalidate_policy
    from server.memory.app.protected_marks import forget_rule

    invalidate_policy(org, namespace)
    forget_rule(org, namespace)
    for switch in capture_switches.SWITCHES:
        switch.forget(org, namespace)
    budget.forget(org, namespace)


def _reactivated(existing: dict[str, Any] | None, row: dict[str, Any]) -> dict[str, Any] | None:
    """The stored row of an account with a contact email that a register puts back to
    active (`active=True` on a soft-deleted row), else None."""
    if existing is None or existing.get("active") or not row["active"]:
        return None
    return existing if existing.get("contact_email") else None


async def reaches_new_name(org: str, namespace: str) -> bool:
    """Whether the caller may make `namespace` as a new name: a scoped token only where it
    writes (`scoped_token_reaches`)."""
    return await scoped_token_reaches(org, namespace, Role.WRITER)


async def refuse_unreached_name(org: str, namespace: str, caller: str) -> None:
    """Refuse a new name the caller does not reach (`reaches_new_name`) with 403
    `AUTH_INSUFFICIENT`. A path that asks this before its taken-name check gives a free
    name and a taken one outside the token's reach the same answer."""
    if not await reaches_new_name(org, namespace):
        raise await registration.not_admin_error(org, namespace, caller)


async def refuse_taken_name(org: str, namespace: str, caller: str, ch: Any) -> None:
    """Refuse a first registration of, or a restore into, a name a scoped token does not
    write, one single sign-on reserves, one in use, or one of another alphabet than the
    rule's that holds no rows (`refuse_new_name`). The scoped token's refusal comes first
    and gives the in-use answer, so it does not tell whether the name is in use, a
    reserved name included."""
    await refuse_unreached_name(org, namespace, caller)
    refuse_sso_name(namespace)
    if await registration.refused_as_in_use(org, namespace, ch=ch):
        raise await registration.not_admin_error(org, namespace, caller)
    await refuse_new_name(org, namespace, ch=ch)


async def _bench_name_holds_rows(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, ch: Any
) -> bool:
    """Whether a first registration that would make its name `bench` names one outside
    the bench prefixes that holds rows (`directory().in_use`, less the rows a request
    writes about itself). Read only for that call, whoever the caller is: a name under a
    bench prefix is `bench` by its name, and any other call writes no `bench`. Raises
    when the census cannot be read."""
    from server.auth.directory import directory

    if existing is not None or classify_kind(input.namespace) == "bench":
        return False
    if _row_kind(input, None) != "bench":
        return False
    return await directory().in_use(input.org, input.namespace, ch=ch, skip_request_traces=True)


async def _write_registered(
    ch: CHClient,
    org: str,
    row: dict[str, Any],
    types: list[dict[str, Any]],
    *,
    rule_changed: bool,
) -> None:
    """Write a registered row. Under Postgres the claim cap's account ties and the call's
    types commit with it, and it waits for its mirror row at the end of the handler
    (`pg_registry.landing`); ClickHouse-only writes the types after the admin grant. A
    changed rule is in the table before the call answers: the next write, through any
    replica, reads it."""
    if pg.enabled():
        # The types are written inside the row's write (`beside`): before governed_write
        # records a narrowing that never commits.
        pg_namespace_types.refuse(types)
    await namespace_rows.write(
        org,
        [row],
        grants=True,
        ch=ch,
        settings={"async_insert": 0, "wait_for_async_insert": 1} if rule_changed else None,
        beside=lambda conn: pg_namespace_types.put(conn, types),
    )


def _refuse_public_owner(owner: str, existing: dict[str, Any] | None) -> None:
    """No account takes the reserved name `public` as its owner. One that holds it
    already, from before it was reserved, keeps it while its stored owner is sent back."""
    if is_public(owner) and owner != str((existing or {}).get("owner_email") or ""):
        raise public_reserved("'public' is a reserved name: pick a different owner")


async def _with_owner(
    input: NamespaceRegisterInput, existing: dict[str, Any] | None, caller: str
) -> NamespaceRegisterInput:
    """`input` with the owner the call writes, as the directory stores it: an email verified
    for an account names its login handle, so `admin.users` lists the person once; otherwise
    the owner of an active row, or the subject of a live grant, that matches `owner_email`
    in any case (`listed_subject`). No owner, the caller, the stored owner and any owner on
    a server that requires no token, which has no accounts to name, are written as sent,
    with nothing read. An owner who is nobody in the org is refused: written, it would list
    a user nobody signs in as."""
    from server.settings import settings

    owner = input.owner_email
    stored = str((existing or {}).get("owner_email") or "")
    if input.expected_owner_email is not None and (
        existing is None or input.expected_owner_email != stored
    ):
        raise PreconditionFailedError(
            "The namespace or its owner changed. Check the current owner before saving."
        )
    _refuse_public_owner(owner, existing)
    if owner in ("", caller, stored) or not settings.auth_actually_required():
        return input
    # The account first: an old row owned under its email would list the person twice.
    held = await verified_owner(input.org, owner) if "@" in owner else None
    # A handle, or an email no account verifies (a person whose tokens carry it): as an
    # active row or a live grant stores it.
    held = held or await listed_subject(input.org, owner)
    if held is None:
        raise ValidationError(
            f"owner_email {quoted_name(owner)} names nobody in org {quoted_name(input.org)}: "
            'send your own subject, "" for no owner, or the subject a person of the org '
            "holds a grant or a namespace under, or an email verified for their account",
            field="owner_email",
            reason="owner_unknown",
        )
    # An account made before `public` was reserved may sign in under it.
    _refuse_public_owner(held, existing)
    return input.model_copy(update={"owner_email": held})


async def _record_rule_changes(
    input: NamespaceRegisterInput,
    existing: dict[str, Any] | None,
    row: dict[str, Any],
    *,
    restricted_by: str,
    rules_by: dict[str, tuple[str, str]],
    clean_up_was: str | None,
    regrouped: bool,
    actor: str,
) -> None:
    """The audit rows of the rules a register stored: the restriction, which this process
    also enforces at once, each person rule with its stored value before and the person
    who changed it (`rules_by`), then the automatic clean-up (None when kept) and the
    person grouping, which `actor` changed."""
    if restricted_by:
        # This process enforces at once; every other within the classification's TTL.
        namespace_classification.note_restricted(input.org, input.namespace)
        await audit.emit(
            "namespace.classification",
            org=input.org,
            namespace=input.namespace,
            actor=restricted_by,
            subject={"from": "standard", "to": "restricted", "join_policy": row["join_policy"]},
        )
    for column, (was, rule_by) in rules_by.items():
        await audit.emit(
            f"namespace.{column}",
            org=input.org,
            namespace=input.namespace,
            actor=rule_by,
            subject={
                "from": review_policy.served(was),
                "to": review_policy.served(row[column]),
            },
        )
    if clean_up_was is not None:
        await audit.emit(
            "namespace.clean_up_auto",
            org=input.org,
            namespace=input.namespace,
            actor=actor,
            subject={"from": clean_up_was, "to": row["clean_up_auto"]},
        )
    if regrouped:
        await facet_grouping.record_change(
            input.org,
            input.namespace,
            facet_grouping.policy_of(existing),
            facet_grouping.policy_of(row),
            actor=actor,
        )


async def _admit_registration_update(
    input: NamespaceRegisterInput, existing: dict[str, Any], caller: str
) -> None:
    """Check access and ownership before planning a change to an existing namespace."""
    # Only an admin reads the attribution opt-out list (`namespace.get`), so only
    # an admin changes it, label settings, the rule for writer proposals or the decision
    # categories. An owner completing registration may have no grant.
    await require_admin_of_existing(
        existing,
        input.org,
        input.namespace,
        caller,
        visibility=input.visibility,
        owner_may_complete=not attribution_settings.changes(input)
        and not label_settings.sent(input)
        and input.writer_proposals is None
        and not decision_categories.patch_of(input),
    )
    # The check admitted the caller on this namespace: its history rules judge the
    # update before a row is written, and the call's ledger row is filed there. A
    # first registration admits the caller on no namespace and asks none.
    request_work.note_row_namespace(input.org, input.namespace)
    await gate_row("namespace.register")
    if owner_moved(existing, input.owner_email):
        # The account's login signs in as its owner, and the claim cap ties the
        # owner to the email: neither may move to someone else here.
        raise PreconditionFailedError(
            f"{input.namespace!r} is an account with a login, owned by "
            f"{existing.get('owner_email')!r}: send that owner_email to update its "
            "settings. To hand it to someone else, release it (loom claim-release), "
            "which ends its grants and its login."
        )


@pg_registry.landing()
async def handle_namespace_register(
    input: NamespaceRegisterInput,
) -> NamespaceRegisterOutput:
    ch = get_client()
    caller = resolve_subject()
    refuse_unwritable_name(input.namespace)

    # Create-or-update. Fresh row ⇒ caller (a delegated token: its creator) becomes
    # admin; existing row ⇒ only an admin may update it. The whole stored row is read, so
    # every setting the call omits (and the login fields the form never carries) is
    # written forward.
    # Held from the read to the write: a release or a password set rewrites the row too.
    # `released` runs what the call starts once the lock is released, even when a later
    # write fails: a task started under the lock would keep its statement bound and
    # sequential reads.
    async with AsyncExitStack() as released, account_change(input.org, input.namespace):
        existing = await namespaces_repo.fetch_row(input.org, input.namespace, ch=ch)

        if existing is not None:
            await _admit_registration_update(input, existing, caller)
        else:
            await refuse_taken_name(input.org, input.namespace, caller, ch)
        input = await _with_owner(input, existing, caller)

        # A previewed change (the attribution opt-out list, the default label or the bots
        # it works for) is planned before anything is judged or written: its dry run, or
        # a call sent without the dry run's value, answers the previews and writes nothing
        # at all, and a stale value refuses the call whole.
        opt_out = await attribution_settings.plan(input, existing, ch, actor=writer_actor(caller))
        labels = await label_settings.plan(
            input, ch, caller=caller, collection=False, fresh=existing is None
        )
        verdict = settings_preview.judge(
            input,
            attribution=opt_out.hash if opt_out is not None else "",
            labels=labels.labels_hash if labels is not None else "",
        )
        if verdict.dry_run:
            return await _dry_run(input, existing, opt_out, labels, verdict)
        await _refuse_foreign_inboxes(input)
        await _refuse_warm_days_without_a_volume(input, ch)
        await _refuse_table_ttl_under_holds(input, existing)
        now = naive_utc_now_seconds()
        # The call's per-tag config registry; the underlying column is `memory_type`.
        types = [declared_row(input.org, input.namespace, cfg, now) for cfg in input.tag_registry]
        lowers, lengthens = await _judge_retention(input, existing, ch)
        row = registry_row(
            input,
            existing,
            now,
            retention_lowered=lowers,
            retention_lengthened=lengthens,
            holds_rows=await _bench_name_holds_rows(input, existing, ch),
        )
        if opt_out is not None:
            row.update(opt_out.column())
        refuse_curator_mode(row)
        await namespace_lifecycle.admit(input.namespace, namespace_lifecycle.patch_of(input), ch)
        await answer_defaults.admit(row[answer_defaults.FIELD], existing, ch)
        await decision_categories.admit(decision_categories.patch_of(input), ch)
        for switch in capture_switches.SWITCHES:
            await switch.admit(input, existing, ch)
        # Each rule this call changes: its stored value before, and the person who did it.
        rules_by = {
            rule.column: (was, await admit_person_rule(rule, row[rule.column], ch))
            for rule in PERSON_RULES
            if row[rule.column] != (was := str((existing or {}).get(rule.column) or ""))
        }
        clean_up_was = await _clean_up_before(input.org, row, existing, ch)
        regrouped = await facet_grouping.admit(input.facet_person_grouping, existing, ch)
        # A row already restricted changes nothing and writes no audit row.
        restricted_by = (
            await admit_restrict(input, existing)
            if input.classification == "restricted"
            and str((existing or {}).get("classification") or "standard") != "restricted"
            else ""
        )
        change, setter = await _admit_document_rules(input)
        # An account this call reactivates gets its row of the router's email-to-org index
        # first, and one it deactivates loses it after (`identity_index.account_gone`).
        revived = _reactivated(existing, row)
        indexed = identity_index.bounded() if revived else nullcontext()
        async with retention_admitted(row, existing, lengthens, ch), indexed:
            if revived:
                await identity_index.account_reactivated(revived, input.org)
            # A changed rule, clean-up, opt-out list or person grouping is in the table
            # before the call answers.
            await _write_registered(
                ch,
                input.org,
                row,
                types,
                rule_changed=bool(rules_by or restricted_by or regrouped)
                or clean_up_was is not None
                or opt_out is not None,
            )
        await _record_rule_changes(
            input,
            existing,
            row,
            restricted_by=restricted_by,
            rules_by=rules_by,
            clean_up_was=clean_up_was,
            regrouped=regrouped,
            actor=writer_actor(caller),
        )
        if opt_out is not None:
            released.callback(attribution_settings.start_rewrite, input.org, input.namespace)
            await attribution_settings.audit_change(
                input.org, input.namespace, opt_out, actor=writer_actor(caller)
            )
        await _after_registered(ch, input, existing, row, types, caller)
        if labels is not None and labels.changed:
            # Last under the account lock, so two setting changes never drop each other's:
            # a label write that fails leaves the stored row whole, its creator's admin
            # grant included, and a retry sends the label settings again. The document
            # rules the call names are stored once it succeeds, outside the lock.
            await label_settings.apply(
                input.org,
                input.namespace,
                labels,
                verdict.value if labels.labels_hash else "",
                actor=writer_actor(caller),
            )

    # Per-namespace TTL policy is NOT re-applied here. The namespace row is the source of
    # truth; the supervisor's retention_reconcile worker recomposes the table TTLs on its
    # timer and alters only the tables whose clause changed. Inline, it would be one
    # full-table mutation per managed table per registration (hundreds an hour on ClickHouse
    # Cloud from bench namespaces alone).

    return NamespaceRegisterOutput(
        registered=True,
        created=existing is None,
        namespace=input.namespace,
        updated_at=now,
        visibility=row["visibility"],
        classification=row["classification"],
        retention_applies_by=await _applies_by(ch, input.org, lowers, lengthens),
        review_policy=review_policy.served(row["review_policy"]),
        writer_proposals=review_policy.served(row["writer_proposals"]),
        memory_protection=review_policy.served(row["memory_protection"]),
        clean_up_auto=clean_up_auto_of(row["clean_up_auto"]),
        document_rules=await _document_rules_set(input, change, setter),
        attribution_preview=opt_out.preview(verdict.shown) if opt_out is not None else None,
        label_preview=labels.preview(verdict.shown) if labels is not None else None,
        label_settings=(
            await label_settings.settings_out(input.org, input.namespace, labels.new)
            if labels is not None
            else None
        ),
        label_person_writes=input.label_person_writes,
    )


def registration_audit_subject(
    input: NamespaceRegisterInput, response: dict[str, Any]
) -> dict[str, Any]:
    """A registration's audit subject: the shared one (`attribution_settings.audit_subject`)
    with the answer's `registered` and `created`, which the input's `dry_run` does not
    tell."""
    return {
        **attribution_settings.audit_subject(input, response),
        "registered": response["registered"],
        "created": response["created"],
    }


async def _after_registered(
    ch: Any,
    input: NamespaceRegisterInput,
    existing: dict[str, Any] | None,
    row: dict[str, Any],
    types: list[dict[str, Any]],
    caller: str,
) -> None:
    """What follows a registered row: this process's caches, the router's email index,
    the creator's admin grant and, under ClickHouse alone, the tag registry's rows."""
    retention_stamp.forget(input.org, input.namespace)
    if not pg.enabled():
        # The claim cap reads which accounts tie a person's spellings from this table.
        await grant_cache.changed(input.org)
        if existing is not None and bool(existing.get("active")) != bool(row["active"]):
            # Brought back or soft-deleted: an op by memory id here counts it a holder of
            # its ids, or no longer one, at once.
            namespace_kinds.forget(input.org)
    if existing is not None and existing.get("active") and not row["active"]:
        await identity_index.account_gone(str(existing.get("contact_email") or ""), input.org)
    # Drop this process's class for the name; `note_registered` says when it keeps the row's.
    from server.identity.app.traffic_class_registry import note_registered

    note_registered(input.org, input.namespace, row)
    # Under ClickHouse-only the next search in this process runs the defaults just written;
    # under Postgres the commit dropped the entry and the next search reads the head.
    _rd.note_registered(input.org, input.namespace, row)

    if existing is None:
        await insert_admin_grant(ch, input.org, input.namespace, caller)

    # Under Postgres the types committed with the namespace's row.
    if types and not pg.enabled():
        await ch.insert(
            "loom.namespace_types",
            types,
            settings={"async_insert": 0, "wait_for_async_insert": 1},
        )

    _forget_cached_settings(input.org, input.namespace)


async def _dry_run(
    input: NamespaceRegisterInput,
    existing: dict[str, Any] | None,
    opt_out: attribution_settings.Change | None,
    labels: label_settings.Plan | None,
    verdict: settings_preview.Verdict,
) -> NamespaceRegisterOutput:
    """A dry run's answer: the preview of each previewed change of the call, with its one
    value, and the label settings as stored; nothing written."""
    stored = existing or {}
    return NamespaceRegisterOutput(
        registered=False,
        namespace=input.namespace,
        updated_at=stored.get("updated_at") or naive_utc_now_seconds(),
        visibility="public" if str(stored.get("visibility") or "") == "public" else "private",
        classification=(
            "restricted" if str(stored.get("classification") or "") == "restricted" else "standard"
        ),
        review_policy=review_policy.served(stored.get("review_policy")),
        writer_proposals=review_policy.served(stored.get("writer_proposals")),
        memory_protection=review_policy.served(stored.get("memory_protection")),
        clean_up_auto=clean_up_auto_of(stored.get("clean_up_auto")),
        attribution_preview=opt_out.preview(verdict.shown) if opt_out is not None else None,
        label_preview=labels.preview(verdict.shown) if labels is not None else None,
        label_settings=(
            await label_settings.settings_out(input.org, input.namespace, labels.old)
            if labels is not None
            else None
        ),
        label_person_writes=input.label_person_writes,
    )


async def _admit_document_rules(
    input: NamespaceRegisterInput,
) -> tuple[document_rules.RulesChange | None, str]:
    """The document rules change the call names and the setter it is stored as, resolved
    and judged before the call writes anything: a repository the caller cannot read, or a
    change the review refuses, refuses the whole call."""
    change = await document_rules.rules_change(
        input.org,
        document_repo=input.document_repo,
        document_auto_anchors=input.document_auto_anchors,
        protected_prefixes=input.protected_prefixes,
        document_review=input.document_review,
    )
    setter = document_rules.review_setter()
    if change is not None:
        await document_rules.admit_rules_change(input.org, input.namespace, change, actor=setter)
    return change, setter


async def _document_rules_set(
    input: NamespaceRegisterInput, change: document_rules.RulesChange | None, actor: str
) -> DocumentRulesOut | None:
    """Store the document rules the call names, as `actor`, once its namespace is
    registered; None when it names none."""
    if change is None:
        return None
    note_budget_shape("document_rules")
    return await document_rules.set_namespace_rules(
        input.org,
        input.namespace,
        change,
        actor=actor,
        channel=client_channel.resolve(None, actor=actor),
    )


# The columns `namespace.list` answers with, read from either store.
_LISTED = (
    "namespace",
    "kind",
    "owner_email",
    "description",
    "tags",
    "active",
    "conversation_logging_enabled",
    "capture_generation_io",
    "coverage_sweep",
    "consolidation_enabled",
    "daily_cost_cap_usd",
    "daily_user_cost_cap_usd",
    "budget_alert_inbox",
    "reminder_inbox",
    "conflict_threshold",
    "retention_days",
    "warm_days",
    "visibility",
    "curator_mode",
    "review_policy",
    "writer_proposals",
    "memory_protection",
    "clean_up_auto",
    "user_corrections",
    "link_suggestions",
    "classification",
    "created_at",
    "updated_at",
)


async def _listed_in_head(
    input: NamespaceListInput, readable: list[str] | None, hidden: list[str], after: str | None
) -> list[dict[str, Any]]:
    """`namespace.list`'s page from the Postgres head, and one row past it."""
    args: list[Any] = [input.org]

    def bound(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    where = ["org = $1"]
    if readable is not None:
        prefix, names = bound(COLLECTION_PREFIX), bound(readable)
        where.append(f"(NOT starts_with(namespace, {prefix}) OR namespace = ANY({names}::text[]))")
    where.append(f"namespace <> ALL({bound(hidden)}::text[])")
    if after is not None:
        where.append(f"namespace > {bound(after)}")
    if input.active_only:
        where.append("active")
    if input.tags:
        where.append(f"tags && {bound(input.tags)}::text[]")
    return await pg_registry.select(
        _LISTED, " AND ".join(where), *args, order=("namespace",), limit=input.limit + 1
    )


async def _listed_in_clickhouse(
    input: NamespaceListInput, readable: list[str] | None, hidden: list[str], after: str | None
) -> list[dict[str, Any]]:
    """`namespace.list`'s page from ClickHouse, and one row past it."""
    from server.auth.context import collections_where

    collections, params = collections_where(readable)
    # Always bound, the empty list included, so a list that fits one parameter adds no
    # second statement text.
    not_hidden, bound = none_of("namespace", hidden, "ns_hidden")
    where = ["org = {org:String}" + collections, not_hidden]
    params.update({"org": input.org, "lim": input.limit + 1, **bound})
    if after is not None:
        where.append("namespace > {after:String}")
        params["after"] = after
    if input.active_only:
        where.append("active = true")
    if input.tags:
        where.append("hasAny(tags, {tags:Array(String)})")
        params["tags"] = input.tags
    columns = ", ".join(
        f"toString({c}) AS {c}" if c in ("visibility", "classification") else c for c in _LISTED
    )
    return await get_client().query_all(
        f"""
        SELECT {columns}
        FROM loom.namespaces FINAL
        WHERE {" AND ".join(where)}
        ORDER BY namespace
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def handle_namespace_list(input: NamespaceListInput) -> NamespaceListOutput:
    from server.auth.context import listing_hidden_from, readable_collections
    from server.code.domain.index.repos import derived_once

    # A restricted namespace shows only to whom its gate admits at viewer, org and
    # platform admins included, and one with a default label only to a request that holds
    # it, as the gate answers it to any other as missing. Asked first, so with the
    # restricted set unread nothing else is read.
    with derived_once():  # the gate is asked of each restricted or labelled namespace
        hidden = await listing_hidden_from(input.org)
    if hidden == ["*"]:
        # The answer lists no namespace; the note tells it from a filter nothing matches.
        degradations.partial("identity", "restricted_unread")
        return NamespaceListOutput(rows=[])
    # A collection shows only to whom its grants reach, org admins included;
    # a platform admin sees every one. A failed read leaves only the caller's own
    # collection: the rest is listed, noted `collections_unread` and counted as the
    # server's failure, as `restricted_unread` is.
    readable, cut = await fail_closed.noting_failures(readable_collections(input.org))
    if cut:
        fail_closed.note_answered_unverified()
        degradations.partial("identity", "collections_unread")
    scope = ("namespace.list", input.org, str(input.active_only), *input.tags)
    after = decode_bound_key(input.cursor, scope) if input.cursor else None
    if pg.enabled():
        rows = await _listed_in_head(input, readable, hidden, after)
    else:
        rows = await _listed_in_clickhouse(input, readable, hidden, after)
    page = rows[: input.limit]
    next_cursor = None
    if len(rows) > input.limit:
        next_cursor = encode_bound_key(scope, str(page[-1]["namespace"]))
    return NamespaceListOutput(
        rows=[
            _NamespaceEntry(
                kind=str(r.get("kind") or "memory"),
                namespace=r["namespace"],
                owner_email=r["owner_email"],
                description=r["description"],
                tags=list(r["tags"]),
                active=bool(r["active"]),
                consolidation_enabled=bool(r.get("consolidation_enabled") or False),
                daily_cost_cap_usd=float(r.get("daily_cost_cap_usd") or 0.0),
                daily_user_cost_cap_usd=float(r.get("daily_user_cost_cap_usd") or 0.0),
                budget_alert_inbox=str(r.get("budget_alert_inbox") or ""),
                reminder_inbox=str(r.get("reminder_inbox") or ""),
                conflict_threshold=(
                    float(r["conflict_threshold"]) if r["conflict_threshold"] is not None else None
                ),
                retention_days=int(r.get("retention_days") or 0),
                warm_days=int(r.get("warm_days") or 0),
                visibility=r.get("visibility") or "private",
                curator_mode=curator.stored_mode(r.get("curator_mode")),
                review_policy=review_policy.served(r.get("review_policy")),
                writer_proposals=review_policy.served(r.get("writer_proposals")),
                memory_protection=review_policy.served(r.get("memory_protection")),
                clean_up_auto=clean_up_auto_of(r.get("clean_up_auto")),
                user_corrections=_switch(r.get("user_corrections")),
                link_suggestions=_switch(r.get("link_suggestions")),
                classification=(
                    "restricted" if r.get("classification") == "restricted" else "standard"
                ),
                created_at=r["created_at"],
                # An auto-registered row's version is the epoch; it was last changed when made.
                updated_at=max(r["updated_at"], r["created_at"]),
            )
            for r in page
        ],
        next_cursor=next_cursor,
        truncated=next_cursor is not None,
    )


# The registry columns namespace.get answers, as its ClickHouse statement reads them.
_GET_COLUMNS = (
    "namespace",
    "kind",
    "owner_email",
    "description",
    "tags",
    "active",
    "conversation_logging_enabled",
    "conversation_logging_set_at",
    "capture_generation_io",
    "coverage_sweep",
    "consolidation_enabled",
    "daily_cost_cap_usd",
    "daily_user_cost_cap_usd",
    "budget_alert_inbox",
    "reminder_inbox",
    "conflict_threshold",
    "retention_days",
    "warm_days",
    "visibility",
    "requires_approval",
    "join_policy",
    "retrieval_defaults",
    "rerank_endpoint",
    "classify_endpoint",
    "default_conflict_policy",
    "captured_conflict_policy",
    "captured_conflict_confidence",
    "proposal_policy",
    "code_change_policy",
    "curator_mode",
    "review_policy",
    "writer_proposals",
    "memory_protection",
    "clean_up_auto",
    "user_corrections",
    "link_suggestions",
    "classification",
    "archived_on",
    "preferred_namespaces",
    "archived_down_rank_factor",
    "attribution_opt_out",
    "facet_person_grouping",
    "assistant_default_namespaces",
    "decision_categories",
    "created_at",
    "updated_at",
)


async def _registry_row(org: str, namespace: str) -> dict[str, Any] | None:
    """The namespace's registry row with its org's default retention days
    (`org_retention_days`); under the Postgres authority, the head's row and the org's
    default from one Postgres statement."""
    if pg.enabled():
        return await pg_registry.row(org, namespace, (*_GET_COLUMNS, pg_registry.ORG_DAYS))
    return await get_client().query_one(
        """
        SELECT namespace, kind, owner_email, description, tags, active,
               conversation_logging_enabled, conversation_logging_set_at,
               capture_generation_io,
               coverage_sweep,
               consolidation_enabled,
               daily_cost_cap_usd, daily_user_cost_cap_usd, budget_alert_inbox,
               reminder_inbox,
               conflict_threshold,
               retention_days, warm_days,
               toString(visibility) AS visibility,
               requires_approval,
               toString(join_policy) AS join_policy,
               retrieval_defaults,
               ifNull(rerank_endpoint, '') AS rerank_endpoint,
               ifNull(classify_endpoint, '') AS classify_endpoint,
               ifNull(default_conflict_policy, '') AS default_conflict_policy,
               ifNull(captured_conflict_policy, 'manual_review') AS captured_conflict_policy,
               ifNull(captured_conflict_confidence, 0.98) AS captured_conflict_confidence,
               proposal_policy,
               code_change_policy,
               curator_mode,
               review_policy,
               writer_proposals,
               memory_protection,
               clean_up_auto,
               user_corrections,
               link_suggestions,
               toString(classification) AS classification,
               archived_on, preferred_namespaces, archived_down_rank_factor,
               attribution_opt_out,
               facet_person_grouping,
               assistant_default_namespaces,
               decision_categories,
               created_at, updated_at,
               (SELECT any(retention_days) FROM loom.org_retention FINAL
                WHERE org = {org:String}) AS org_retention_days
        FROM loom.namespaces FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
        LIMIT 1
        """,
        params={"org": org, "ns": namespace},
    )


async def handle_namespace_get(input: NamespaceGetInput) -> NamespaceGetOutput:
    # Sequential: a replica a save has not reached answers the row from before it.
    with own_write_reads():
        row = await _registry_row(input.org, input.namespace)
    if row is None:
        return NamespaceGetOutput(found=False, namespace=input.namespace)
    # Per-tag registry rows live on a sibling table (loom.namespace_types).
    # Fetch them out-of-band so the caller sees the full config in one
    # round-trip.
    from server.memory.app.namespace_types import list_type_configs
    from server.settings import settings

    ns_retention = int(row.get("retention_days") or 0)
    # The namespace's own value, else its org's default, else the deployment's.
    effective_conv_retention = (
        ns_retention
        or int(row.get("org_retention_days") or 0)
        or max(0, settings.retention_conversations_days)
    )

    # One reach for both served lists: a namespace named in each is asked once.
    reach = namespace_lifecycle.reach_of(input.org)
    tag_registry, guides, ownership, rules, completes, preferred = await asyncio.gather(
        list_type_configs(input.org, input.namespace),
        namespace_guides.summaries(input.org, [input.namespace]),
        _ownership(input.org, input.namespace, row),
        document_rules.served_of(input.org, input.namespace),
        _caller_completes(input.org, input.namespace, row),
        namespace_lifecycle.served_preferred(row.get("preferred_namespaces") or [], reach),
    )
    admin = await _caller_administers(input.org, input.namespace)
    defaults = await answer_defaults.served(answer_defaults.stored_of(row), reach, admin=admin)
    guide = guides.get(input.namespace) or {"revision": 0, "summary": ""}
    rules_note = await document_rules.rules_note(input.org, input.namespace, rules)
    return NamespaceGetOutput(
        found=True,
        namespace=row["namespace"],
        owner_email=row["owner_email"],
        kind=str(row.get("kind") or "memory"),
        description=row["description"],
        tags=list(row["tags"]),
        active=bool(row["active"]),
        capture_generation_io=_switch(row.get("capture_generation_io")),
        coverage_sweep=_switch(row.get("coverage_sweep")),
        user_corrections=_switch(row.get("user_corrections")),
        link_suggestions=_switch(row.get("link_suggestions")),
        conversation_logging_enabled=(
            # Absent column reads as off, matching the gate in
            # conversation_repo.namespace_logging_enabled — the dashboard's
            # Conversations page must not show the Record conversations switch
            # on for a namespace that isn't recording.
            False
            if row.get("conversation_logging_enabled") is None
            else bool(row["conversation_logging_enabled"])
        ),
        conversation_logging_set_at=int(row.get("conversation_logging_set_at") or 0),
        own=ownership.own,
        own_with_personal_token=ownership.own_with_personal_token,
        completes_registration=completes,
        logging_never_set=ownership.logging_never_set,
        consolidation_enabled=bool(row.get("consolidation_enabled") or False),
        daily_cost_cap_usd=float(row.get("daily_cost_cap_usd") or 0.0),
        daily_user_cost_cap_usd=float(row.get("daily_user_cost_cap_usd") or 0.0),
        budget_alert_inbox=str(row.get("budget_alert_inbox") or ""),
        reminder_inbox=str(row.get("reminder_inbox") or ""),
        conflict_threshold=(
            float(row["conflict_threshold"]) if row["conflict_threshold"] is not None else None
        ),
        retention_days=ns_retention,
        effective_retention_conversations_days=effective_conv_retention,
        warm_days=int(row.get("warm_days") or 0),
        visibility=row.get("visibility") or "private",
        requires_approval=bool(row.get("requires_approval", False)),
        join_policy=str(row.get("join_policy") or "inherit"),
        effective_join_policy=_jp.effective_join_policy(row),
        retrieval_defaults=_rd.parse(row.get("retrieval_defaults")) or None,
        rerank_endpoint=row.get("rerank_endpoint") or "",
        classify_endpoint=row.get("classify_endpoint") or "",
        default_conflict_policy=row.get("default_conflict_policy") or "auto_reinforce",
        captured_conflict_policy=row.get("captured_conflict_policy") or "manual_review",
        captured_conflict_confidence=float(row.get("captured_conflict_confidence") or 0.98),
        proposal_policy=_parse_proposal_policy(row.get("proposal_policy")),
        code_change_policy=code_change.policy_of(str(row.get("code_change_policy") or "")),
        curator_mode=curator.stored_mode(row.get("curator_mode")),
        review_policy=review_policy.served(row.get("review_policy")),
        writer_proposals=review_policy.served(row.get("writer_proposals")),
        memory_protection=review_policy.served(row.get("memory_protection")),
        clean_up_auto=clean_up_auto_of(row.get("clean_up_auto")),
        writer_proposals_exempt=admin and reviewers.own_call(),
        writer_proposals_ready=await instances.fleet_at_cached(WRITER_PROPOSALS_MIGRATION),
        memory_protection_ready=await instances.fleet_at_cached(
            protection.MEMORY_PROTECTION_MIGRATION
        ),
        protected_counts=(
            await _protected_counts(input.org, input.namespace)
            if admin and input.protected_counts
            else None
        ),
        tag_registry=tag_registry,
        # Only on the found branch: the transport's restricted gate has already admitted the
        # caller to this row, so the word says nothing the caller could not read.
        classification=("restricted" if row.get("classification") == "restricted" else "standard"),
        guide_revision=int(guide["revision"]),
        guide_summary=str(guide["summary"]),
        document_rules=rules,
        document_rules_note=rules_note,
        archived_on=row.get("archived_on"),
        preferred_namespaces=preferred,
        archived_down_rank_factor=float32_shown(row.get("archived_down_rank_factor")),
        decision_categories=list(row.get("decision_categories") or []),
        assistant_default_namespaces=defaults,
        # A deployment bound every reader of the namespace may see; it names no member.
        assistant_max_namespaces=int(settings.assistant_max_namespaces),
        attribution_opt_out=attribution_settings.read_back(row) if admin else None,
        # A policy, not data: every viewer reads it.
        facet_person_grouping=facet_grouping.policy_of(row),
        label_person_writes=await _labels_people_writes(input.org, input.namespace),
        label_settings=await _label_settings_read(input.org, input.namespace),
        created_at=row["created_at"],
        updated_at=max(row["updated_at"], row["created_at"]),
    )


async def _labels_people_writes(org: str, namespace: str) -> bool | None:
    """Whether people's writes into the namespace are labelled from their runs' reads, from
    the org's cached label settings, which every viewer reads; None when they cannot be
    read, which decides only that field."""
    try:
        return await namespace_labels.label_person_writes(org, namespace)
    except namespace_labels.LabelStateUnavailable:
        return None


async def _label_settings_read(org: str, namespace: str) -> LabelSettingsOut | None:
    """The namespace's label settings as the caller reads them back; none when they cannot
    be read, noted, as `collection.list` answers them. With auth on the gate read the same
    label state before the handler ran, so this is an auth-off read or a later failure."""
    try:
        return await label_settings.settings_out(org, namespace)
    except Exception as e:  # noqa: BLE001 — the settings answer without the label settings
        degradations.partial("namespace.get", "label_settings_unread", e)
        return None


async def _caller_administers(org: str, namespace: str) -> bool:
    """Admin-only settings (the whole default answer set among them, outside a narrowed
    audience) and the exemption from writer proposals require a verified grant. Return
    False if it cannot be read."""
    from server.auth.context import current_auth

    try:
        caller = resolve_subject()
        return await _is_admin(current_auth(), org, namespace, caller, hides_answer=False)
    except Exception as e:  # noqa: BLE001 — the settings answer without the opt-out list
        degradations.partial("namespace.get", "admin_unread", e)
        return False


# How many memories each namespace's protection covers, None when too many to count.
_protected: Final[TtlCache[tuple[str, str], ProtectedCounts | None]] = TtlCache(
    60.0,  # not a setting: how long a namespace's settings may show an older count
    name="identity.protected_counts",
)


async def _protected_counts(org: str, namespace: str) -> ProtectedCounts | None:
    """The memories `memory_protection` covers in the namespace; None when they are too
    many to count or the count failed."""
    from server.memory.app import protected_marks

    held = _protected.get((org, namespace), MISS)
    if held is not MISS:
        return held
    try:
        with query_step_tag("protected_counts"):
            counts = await protected_marks.protected_counts(org, namespace)
    except Exception as e:  # noqa: BLE001 — the settings answer without the counts
        degradations.partial("namespace.get", "protected_counts_unread", e)
        return None
    out = None if counts is None else ProtectedCounts(pinned=counts[0], verified=counts[1])
    _protected.put((org, namespace), out)
    return out


@dataclass(frozen=True, slots=True)
class _Ownership:
    own: bool
    own_with_personal_token: bool
    logging_never_set: bool


async def _caller_completes(org: str, namespace: str, row: dict[str, Any]) -> bool:
    """Whether the caller may complete the registration of `row` without admin
    (`owner_completes`). With sign-in off, for a token with no subject, and when the
    grants cannot be read, False: `namespace.register` decides again."""
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None or not auth.subject:
        return False
    try:
        return await owner_completes(row, org, namespace, auth.subject)
    except Exception as e:  # noqa: BLE001 — the settings answer without the owner's flag
        degradations.partial("namespace.get", "owner_unread", e)
        return False


# The ops the owner a first write named calls with no role while it may complete the
# registration: it reads the row `namespace.register` lets it update.
OWNER_READ_OPS = frozenset({"namespace.get"})


async def owner_reads(auth: Any, op_name: str, org: str | None, namespace: str | None) -> bool:
    """True when `auth` is the owner a first write named who may complete the registration
    of (org, namespace)'s live row (`owner_completes`), calling an op that reads it. Asked
    once the role gate refused; the token must still pass the gate on the org alone at
    the viewer role, as `namespace.register` does, so every refusal but the namespace's
    stands (another org, an ended subject, an end user). The row is read for that owner
    alone, so under an audience that narrows the request (`server.auth.reach`) the
    refusal stands too. An unread row admits nobody, and the refusal is counted as the
    server's (`fail_closed.note_unreadable`)."""
    from server.auth import reach
    from server.auth.authz import check_authorized
    from server.auth.fail_closed import note_unreadable
    from server.auth.gateway import is_end_user
    from server.core.errors import IdentityIncompleteError

    if auth is None or not org or not namespace or op_name not in OWNER_READ_OPS:
        return False
    if reach.narrowed():
        return False
    # Only a token its principal uses itself (`owners_complete`), asked of `auth` itself.
    if auth.org != org or not auth.subject or is_end_user(auth) or not auth.principal_own:
        return False
    try:
        await check_authorized(auth, Role.VIEWER, org=org, deployment_scoped=True)
    except (PermissionError, IdentityIncompleteError):
        return False
    try:
        row = await _registry_row(org, namespace)
        return (
            row is not None
            and bool(row.get("active"))
            and await owner_completes(row, org, namespace, auth.subject)
        )
    except Exception as e:  # noqa: BLE001 — an unread owner admits nobody: the refusal stands
        from server.core.logging_config import log_value

        note_unreadable()
        log.warning(
            "namespace owner read check failed for %s/%s: %s",
            log_value(org),
            log_value(namespace),
            log_value(e),
        )
        return False


async def _ownership(org: str, namespace: str, row: dict[str, Any]) -> _Ownership:
    """Whether the namespace is the caller's own and, if not, whether a "My coding agent"
    token of this token's person would be; and, in an own namespace whose recording is
    off with no stored change time, whether anybody ever set the switch. A soft-deleted
    namespace is nobody's own, as `check_may_set_logging` reads it."""
    from server.auth.context import current_auth
    from server.auth.own_namespace import caller_owns, creator_owns

    auth = current_auth()
    owner = str(row.get("owner_email") or "") if row.get("active") else ""
    if not await caller_owns(org, namespace, owner, auth):
        return _Ownership(
            own=False,
            own_with_personal_token=await creator_owns(org, namespace, owner, auth),
            logging_never_set=False,
        )
    unset = not row.get("conversation_logging_enabled") and not row.get(
        "conversation_logging_set_at"
    )
    return _Ownership(
        own=True,
        own_with_personal_token=False,
        logging_never_set=unset and await _never_audited(org, namespace),
    )


async def _never_audited(org: str, namespace: str) -> bool:
    """No audit row ever set the namespace's recording switch. An unread audit log
    answers False: "never set" lets a plugin turn recording on, so it fails closed."""
    try:
        return not await namespaces_repo.logging_ever_set(org, namespace)
    except Exception as e:  # noqa: BLE001 — an unread audit reads as "set" and never fails the get
        log.warning("recording switch audit unread for %s/%s: %s", org, namespace, e)
        return False


async def namespace_title(org: str, namespace: str) -> str:
    """The namespace's directory title, else its name: how a notice to people outside
    Loom names it. A failed read raises."""
    labels = await namespaces_repo.labels(org, [namespace])
    return (labels.get(namespace) or {}).get("title") or namespace


async def namespace_is_own(org: str, namespace: str, auth: AuthInfo | None = None) -> bool:
    """Whether `namespace` is the caller's own (`caller_owns`), for a caller that holds only
    its name: one primary-key read of its directory row, no cache, so a changed owner
    applies on the next call. A failed read, an unknown and a soft-deleted namespace are
    not own: own is a privilege."""
    from server.auth.context import current_auth
    from server.auth.own_namespace import caller_owns
    from server.settings import settings

    auth = current_auth() if auth is None else auth
    if not settings.auth_actually_required():
        return True
    try:
        row = await namespaces_repo.fetch_row(org, namespace)
    except Exception as e:  # noqa: BLE001 — own is a privilege: an unread row is not own
        log.warning("own-namespace read failed for %s/%s: %s", org, namespace, e)
        return False
    if not row or not row.get("active"):
        return False
    return await caller_owns(org, namespace, str(row.get("owner_email") or ""), auth)


async def others_places(org: str, namespaces: Collection[str]) -> frozenset[str]:
    """The names among `namespaces` that are another person's own place: one by its form
    (`is_own_namespace`), or one named after its owner, that the caller does not own
    (`caller_owns`). An admin's role opens none of them. A name with no directory row is
    judged by its form; a failed read raises."""
    from server.auth.context import current_auth
    from server.auth.own_namespace import caller_owns
    from server.auth.personal_namespace import is_own_namespace
    from server.settings import settings

    if not namespaces or not settings.auth_actually_required():
        return frozenset()
    auth = current_auth()
    owners = await namespaces_repo.owners(org, sorted(namespaces))
    places = [ns for ns in namespaces if is_own_namespace(ns) or owners.get(ns) == ns]
    return frozenset(
        [ns for ns in places if not await caller_owns(org, ns, owners.get(ns, ""), auth)]
    )


async def handle_namespace_delete(
    input: NamespaceDeleteInput,
) -> NamespaceDeleteOutput:
    """Soft-delete a namespace.

    Writes a new ReplacingMergeTree row with `active=false`. Existing
    data in `loom.memory` / `loom.knowledge` etc. is untouched —
    callers who want the data deleted should issue an
    `erasure.request(scope_type='namespace', scope_value=<ns>)` first.

    Idempotent: deleting an already-inactive namespace returns
    `deleted=False`. Deleting a namespace that was never registered
    writes no directory row (returns deleted=False). Registered or not, the
    namespace's document sources are retired, their credentials cleared.
    A collection is refused: it goes with what it holds, through
    `collection.delete`.
    """
    if is_personal(input.namespace):
        # It goes with its user's erasure, which also takes the user's id off its row.
        raise ValidationError("a personal collection goes only with its user's erasure")
    if is_collection(input.namespace):
        # MCP serves this op and not collection.delete: the text names where a person asks.
        raise ValidationError(
            "a collection is deleted with what it holds: an admin of the collection picks "
            "Delete collection in its menu on the dashboard's Documents page, or sends "
            "collection.delete over HTTP, with an SDK or with `loom call`"
        )
    return await delete_namespace(input.org, input.namespace, record=True)


@pg_registry.landing()
async def delete_namespace(
    org: str, namespace: str, *, record: bool = False
) -> NamespaceDeleteOutput:
    """`namespace.delete`'s write, which `record`s its removal, and `collection.delete`'s
    once its purge ran, inside that op's removal."""

    ch = get_client()
    # The sources lease first, as code.repo.remove takes it, so an add sees the delete.
    async with (
        sources_lease(org, namespace),
        account_change(org, namespace),
        AsyncExitStack() as recorded,
    ):
        # Read under the lock a placement writes under: a hold placed first refuses the
        # delete, and one placed after finds the namespace removed (`namespace_gc` then
        # skips it while the hold is active).
        from server.knowledge.app.legal_holds import assert_namespace_not_held

        await assert_namespace_not_held(org, namespace, removal="delete")
        if record:
            # Once no hold refuses the delete, before its first write. namespace_gc deletes
            # what the namespace holds once it is idle: this record covers it.
            await recorded.enter_async_context(
                governance_journal.removal(
                    "namespace.delete",
                    org=org,
                    namespace=namespace,
                    body={"namespace": namespace},
                    actor=writer_actor(),
                )
            )
        # SELECT * so the soft-delete row mirrors EVERY column forward; a
        # partial RMT insert would reset omitted columns to schema defaults.
        existing = await namespaces_repo.fetch_row(org, namespace, ch=ch)
        # A source never outlives its namespace with its credential.
        retired = await deactivate_namespace_sources(org, namespace)
        now = naive_utc_now_seconds()
        if existing is None:
            # A collection whose create stopped before its directory row still
            # has a tree row the gate admits by: retire it.
            from server.identity.app.collections import retire

            closed = is_collection(namespace) and await retire(org, namespace)
            return NamespaceDeleteOutput(
                deleted=closed, namespace=namespace, updated_at=now, sources_retired=retired
            )
        active = bool(existing.get("active", False))
        if active:
            # Never behind the row it replaces: on a tie the row inserted last wins.
            closed_row = {
                **existing,
                "active": False,
                "updated_at": max(now, existing["updated_at"]),
            }
            # The claim cap reads which accounts tie a person's spellings from this row.
            await namespace_rows.write(
                org,
                [closed_row],
                edit=lambda held: held and {**held, "active": False},
                grants=True,
                ch=ch,
            )
            namespace_kinds.forget(org, namespace)  # its fan-outs here stop reading it at once
        if existing.get("kind") == "collection":
            # The tree last, and on every delete: only it decides access, so a
            # delete cut short before it is retried (the gate still admits it)
            # and closes the collection then. Retiring twice changes nothing.
            from server.identity.app.collections import retire

            await retire(org, namespace)
        if not active:
            return NamespaceDeleteOutput(
                deleted=False, namespace=namespace, updated_at=now, sources_retired=retired
            )
    if not pg.enabled():
        # The claim cap reads which accounts tie a person's spellings from this table.
        await grant_cache.changed(org)
    await identity_index.account_gone(str(existing.get("contact_email") or ""), org)
    return NamespaceDeleteOutput(
        deleted=True, namespace=namespace, updated_at=now, sources_retired=retired
    )


_Standing = Literal["none", "pending", "member"]
# `_my_standing`'s rows on the grants' head (`pg_grants.person_grants`).
_PG_STANDING = f"""
    SELECT namespace, role, status
    FROM {pg_grants.person_grants("namespace, role, status", UNENDED_GRANT)} AS g
"""


async def _my_standing(org: str, subject: str) -> dict[str, tuple[_Standing, str]]:
    """namespace → (my_status, my_role) from the live rows `subject` holds under any of
    their spellings, the rows `namespace.join` counts as theirs (`holds_live_row`; under
    their own spelling alone when the directory cannot be read, `subject_aliases`):
    `member` with the highest role for an active grant, `pending` for a request alone."""
    subjects = lowered(await subject_aliases(org, subject))
    if pg.enabled():
        rows = await pg.fetch_rows(_PG_STANDING, org, subjects)
    else:
        rows = await get_client().query_all(
            """
        SELECT namespace, role, ifNull(status, '') AS status
        FROM loom.namespace_grants FINAL
        WHERE org = {org:String} AND lower(subject) IN {subjects:Array(String)}
          AND {unended}
        """.replace("{unended}", UNENDED_GRANT),
            params={"org": org, "subjects": subjects},
        )
    out: dict[str, tuple[_Standing, str]] = {}
    for r in rows:
        ns, role = str(r["namespace"]), str(r.get("role") or "")
        held = out.get(ns)
        if str(r.get("status") or "active") == "pending":
            out.setdefault(ns, ("pending", ""))
        elif held is None or held[0] == "pending" or grant_rank(role) > grant_rank(held[1]):
            out[ns] = ("member", role)
    return out


def _delegated_role(
    auth: Any, org: str, namespace: str, *, creator_role: str, own_role: str, restricted: bool
) -> str:
    """A delegated token's `my_role`: the role its gate admits it at, from its creator's
    active role and its own (`authz.delegated_role`); "" for none."""
    from server.auth.authz import delegated_role, grant_role

    role = delegated_role(
        auth,
        org,
        namespace,
        creator=grant_role(creator_role),
        own=grant_role(own_role),
        restricted=restricted,
    )
    return "" if role is None else role.name.lower()


async def _working_role(auth: Any, org: str, namespace: str) -> str:
    """The role the working rule admits a bot's run for a person at on `namespace`, its
    working namespace (`working.listing_role`); "" for none."""
    role = await working.listing_role(auth, org, namespace)
    return "" if role is None else role.name.lower()


async def _restricted_names(org: str) -> set[str] | None:
    """Every namespace of `org` restricted by its directory row or its repository
    config; None when the directory cannot be read."""
    from server.auth.directory import ClassificationUnavailable, directory

    try:
        names = set(await directory().restricted_set(org))
    except ClassificationUnavailable:
        return None
    return names | directory().restricted_code_namespaces(org)


def _guide_shown(row: dict[str, Any], role: str, hidden: set[str] | None) -> bool:
    """Whether a directory row shows its guide's summary: a public row's to the
    org, a private code row's (listed to everyone) to a caller listed with a role
    there (`my_role`, a delegated token's as its gate admits it), and never a
    restricted row's, whose reads take a live grant and a token naming it or the
    person's own sign-in. Unknown restrictions (`hidden` None) show none."""
    if hidden is None or str(row["namespace"]) in hidden:
        return False
    return row.get("visibility") == "public" or bool(role)


# `join_policy.effective_join_policy` resolving to approval: the word itself, or `inherit` on a
# row that is not public or asks for approval.
_APPROVAL_SQL = (
    "(toString(n.join_policy) = 'approval' OR (toString(n.join_policy) = 'inherit' "
    "AND NOT (toString(n.visibility) = 'public' AND NOT n.requires_approval)))"
)


_PG_APPROVAL_SQL = (
    "(n.join_policy = 'approval' OR (n.join_policy = 'inherit' "
    "AND NOT (n.visibility = 'public' AND NOT n.requires_approval)))"
)


@dataclass(frozen=True)
class _BrowseFilter:
    """What a directory page of `handle_namespace_browse` lists, rendered for either store."""

    org: str
    limit: int
    # The repositories their config restricts.
    config_restricted: list[str]
    # The closed rows the caller may see; None: every closed row.
    closed_shown: list[str] | None
    query: str
    # The restricted names, whose guide summaries a query does not match; None: unread, and
    # no summary matches.
    hidden: list[str] | None
    # The namespaces with a default label the request does not hold, none of them listed.
    labelled: list[str]
    kinds: list[str]


async def _clickhouse_browse(f: _BrowseFilter) -> list[dict[str, Any]]:
    """The directory page in ClickHouse."""
    where = [
        "n.org = {org:String}",
        "n.active = true",
        "(toString(n.visibility) = 'public' OR (ifNull(n.kind, 'memory') = 'code'))",
        # A restricted row stays out of the directory, as the join answers a stranger there,
        # except a restricted *repository* whose rule resolves to approval
        # (`join_policy.listed_when_restricted`), so a person can find it and ask; its
        # contents stay behind the grant. Restricted by its directory row or, as the join
        # reads it too, its repository config.
        "((toString(n.classification) != 'restricted' "
        "AND n.namespace NOT IN {config_restricted:Array(String)}) "
        f"OR (ifNull(n.kind, 'memory') = 'code' AND {_APPROVAL_SQL}))",
        # A collection is never joined (its grants open it), so it is not in the directory.
        "NOT startsWith(n.namespace, {col_prefix:String})",
    ]
    params: dict[str, Any] = {
        "org": f.org,
        "lim": f.limit,
        "col_prefix": COLLECTION_PREFIX,
        "config_restricted": f.config_restricted,
    }
    if f.labelled:
        # The gate answers each as missing: left out before the LIMIT, as a restricted row is.
        not_labelled, bound = none_of("n.namespace", f.labelled, "labelled")
        where.append(not_labelled)
        params.update(bound)
    if f.closed_shown is not None:
        where.append(
            "(toString(n.join_policy) != 'closed' OR n.namespace IN {closed_shown:Array(String)})"
        )
        params["closed_shown"] = f.closed_shown
    if f.query:
        match = [
            "positionCaseInsensitive(n.namespace, {q:String}) > 0",
            "positionCaseInsensitive(n.description, {q:String}) > 0",
        ]
        # A guide summary matches only where the row shows it, in SQL, before the LIMIT:
        # whether a row (or a page's other rows) comes back must not spell out a summary the
        # caller may not see. Unknown restrictions match none.
        if f.hidden is not None:
            not_hidden, bound = none_of("n.namespace", f.hidden, "hidden")
            match.append(
                "(toString(n.visibility) = 'public' "
                f"AND {not_hidden} "
                f"AND n.namespace IN ({namespace_guides.SUMMARY_MATCH_SQL}))"
            )
            params.update(bound)
        where.append("(" + " OR ".join(match) + ")")
        params["q"] = f.query
    if f.kinds:
        where.append("ifNull(n.kind, 'memory') IN {kinds:Array(String)}")
        params["kinds"] = f.kinds
    return await get_client().query_all(
        f"""
        SELECT
            n.namespace AS namespace,
            n.description AS description,
            n.kind AS kind,
            n.owner_email AS owner_email,
            n.requires_approval AS requires_approval,
            toString(n.visibility) AS visibility,
            toString(n.join_policy) AS join_policy,
            n.created_at AS created_at,
            ifNull(g.member_count, 0) AS member_count
        FROM (SELECT * FROM loom.namespaces FINAL) AS n
        LEFT JOIN (
            SELECT org, namespace, count(DISTINCT subject) AS member_count
            FROM loom.namespace_grants FINAL
            WHERE {UNENDED_GRANT}
            GROUP BY org, namespace
        ) AS g
        ON g.org = n.org AND g.namespace = n.namespace
        WHERE {" AND ".join(where)}
        ORDER BY member_count DESC, namespace
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def _pg_browse(f: _BrowseFilter) -> list[dict[str, Any]]:
    """The directory page on the Postgres heads, as `_clickhouse_browse` filters it. A guide
    summary match is read from ClickHouse first and bound."""
    args: list[Any] = []

    def arg(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    org = arg(f.org)
    where = [
        f"n.org = {org}",
        "n.active",
        "(n.visibility = 'public' OR n.kind = 'code')",
        f"((n.classification <> 'restricted' AND n.namespace <> ALL({arg(f.config_restricted)}))"
        f" OR (n.kind = 'code' AND {_PG_APPROVAL_SQL}))",
        f"NOT starts_with(n.namespace, {arg(COLLECTION_PREFIX)})",
    ]
    if f.labelled:
        where.append(f"n.namespace <> ALL({arg(f.labelled)})")
    if f.closed_shown is not None:
        shown = arg(f.closed_shown)
        where.append(f"(n.join_policy <> 'closed' OR n.namespace = ANY({shown}))")
    if f.query:
        # positionCaseInsensitive folds ASCII letters alone, as lower() on "C" text does.
        q = f'lower({arg(f.query)}::text COLLATE "C")'
        match = [
            f"strpos(lower(n.namespace), {q}) > 0",
            f'strpos(lower(n.description COLLATE "C"), {q}) > 0',
        ]
        if f.hidden is not None:
            guided = await get_client().query_all(
                namespace_guides.SUMMARY_MATCH_SQL, params={"org": f.org, "q": f.query}
            )
            hidden = arg(f.hidden)
            matched = arg([str(r["namespace"]) for r in guided])
            match.append(
                f"(n.visibility = 'public' AND n.namespace <> ALL({hidden})"
                f" AND n.namespace = ANY({matched}))"
            )
        where.append("(" + " OR ".join(match) + ")")
    if f.kinds:
        where.append(f"n.kind = ANY({arg(f.kinds)})")
    return await pg.fetch_rows(
        f"""
        SELECT n.namespace, n.description, n.kind, n.owner_email, n.requires_approval,
               n.visibility, n.join_policy, n.created_at,
               coalesce(g.member_count, 0) AS member_count
        FROM loom.namespaces AS n
        LEFT JOIN (
            SELECT namespace, count(DISTINCT subject) AS member_count
            FROM loom.namespace_grants
            WHERE org = {org} AND {UNENDED_GRANT}
            GROUP BY namespace
        ) AS g ON g.namespace = n.namespace
        WHERE {" AND ".join(where)}
        ORDER BY member_count DESC, n.namespace
        LIMIT {arg(f.limit)}
        """,
        *args,
    )


async def handle_namespace_browse(
    input: NamespaceBrowseInput,
) -> NamespaceBrowseOutput:
    """List the namespaces of an org a person may join — the directory users
    page through.

    Discoverable rows are `visibility = public` plus every standard code namespace (a code
    index is joined, not inherited, so it must be findable even where an operator left the
    row private). A `closed` row is listed only with `include_closed`, and then only to a
    caller with a grant or request there (a delegated token's own or its creator's), a flat
    admin (a delegated token only where its creator holds an admin grant in the org) or a
    caller with auth off, as `code.repos` lists one; a restricted
    namespace (by its directory row or its repository config) is not listed (its existence
    is part of what is kept), except a restricted repository (a `code` directory row) whose
    rule resolves to approval, which a person may find and ask for. A namespace with a
    default label the request does not hold is not listed either, as the gate answers it as
    missing (`namespace_labels.hidden_names`). Each row carries the resolved join policy and
    the caller's standing on it, so a client can render Join / Request / Pending without a
    second call: for a delegated token, its own grant or request, which its leave or
    withdraw ends, and the role its gate admits (`authz.delegated_role`, or on its bot's
    working namespace the working rule's, `working.listing_role`), as `code.repos`
    reports them; for a delegation token, only on the namespaces its role map names, so no
    closed namespace outside the consent is listed to it. Member counts come from a LEFT
    JOIN against `namespace_grants FINAL`, so an empty namespace shows `0` rather than
    omitting the row.
    """
    from server.auth.authz import lists_as_flat_admin
    from server.auth.context import current_auth
    from server.auth.directory import directory
    from server.code.domain.index.repos import RegistryUnread, derived_once, repo_for_namespace

    auth = current_auth()
    # A member under any spelling. A delegated token's gate reads its creator's rows, and
    # its leave or withdraw its own, so both are read.
    creator = auth.creator if auth is not None else ""
    who = creator or resolve_subject(None)
    if creator and auth is not None and auth.subject != creator:
        gate_standing, own_standing = await asyncio.gather(
            _my_standing(input.org, creator), _my_standing(input.org, auth.subject)
        )
    else:
        gate_standing = own_standing = await _my_standing(input.org, who) if who else {}
    if auth is not None and auth.act:
        # A delegation token (its subject the person, its creator) learns of the person's
        # grants and requests only where its role map names the namespace, as
        # `namespace.list_mine` lists them: never a membership outside the consent.
        gate_standing = own_standing = {
            ns: held
            for ns, held in own_standing.items()
            if auth.effective_role(input.org, ns) is not None
        }
    # To a caller with no grant or request there, `namespace.join` answers a closed row as
    # an absent name, so it is kept in SQL, before the LIMIT, as a restricted one is: a
    # page's length must not tell one is there either. A flat admin sees them all (adopt),
    # a delegated token only where its creator would (`lists_as_flat_admin`), and so does a
    # caller with auth off, as `code.repos` lists every entry to one.
    closed_shown = None
    if not (input.include_closed and (auth is None or await lists_as_flat_admin(auth, input.org))):
        closed_shown = (
            sorted(set(gate_standing) | set(own_standing)) if input.include_closed else []
        )
    # the restricted and labelled names, then each code row is asked for its entry
    with derived_once():
        hidden = await _restricted_names(input.org)
        labelled = await namespace_labels.hidden_names(auth, input.org)
        browse = _BrowseFilter(
            org=input.org,
            limit=input.limit,
            config_restricted=sorted(directory().restricted_code_namespaces(input.org)),
            closed_shown=closed_shown,
            query=input.query or "",
            hidden=None if hidden is None else sorted(hidden),
            labelled=labelled,
            kinds=list(input.kinds or []),
        )
        rows = await (_pg_browse(browse) if pg.enabled() else _clickhouse_browse(browse))
        guides = await namespace_guides.summaries(input.org, [str(r["namespace"]) for r in rows])

        out: list[_BrowseEntry] = []
        for r in rows:
            policy = _jp.effective_join_policy(r)
            standing: tuple[_Standing, str] = gate_standing.get(r["namespace"], ("none", ""))
            status, own_role = own_standing.get(r["namespace"], ("none", ""))
            role = standing[1]
            # With the restrictions unread, the gate refuses every namespace but a repository
            # its config restricts: none is listed with a role, understated, never overstated.
            # A bot's working namespace takes the higher of the two roles the gate admits at.
            if creator:
                role = (
                    ""
                    if hidden is None
                    else max(
                        _delegated_role(
                            auth,
                            input.org,
                            r["namespace"],
                            creator_role=standing[1],
                            own_role=own_role,
                            restricted=r["namespace"] in hidden,
                        ),
                        await _working_role(auth, input.org, r["namespace"]),
                        key=grant_rank,
                    )
                )
            is_code = str(r.get("kind") or "memory") == "code"
            try:  # a label: none until the registry is read and skipped entries are known
                cfg = repo_for_namespace(input.org, r["namespace"]) if is_code else None
            except RegistryUnread:
                cfg = None
            guide = guides.get(r["namespace"]) if _guide_shown(r, role, hidden) else None
            out.append(
                _BrowseEntry(
                    kind=str(r.get("kind") or "memory"),
                    namespace=r["namespace"],
                    description=r["description"],
                    owner_email=r["owner_email"],
                    member_count=int(r["member_count"]),
                    requires_approval=bool(r.get("requires_approval", False)),
                    created_at=r["created_at"],
                    join_policy=policy,
                    visibility=str(r.get("visibility") or "public"),
                    my_status=status,
                    my_role=role,
                    repo=str(getattr(cfg, "repo", "") or ""),
                    branch=str(getattr(cfg, "git_branch", "") or ""),
                    guide_revision=int(guide["revision"]) if guide else 0,
                    guide_summary=str(guide["summary"]) if guide else "",
                )
            )
    return NamespaceBrowseOutput(rows=out)
