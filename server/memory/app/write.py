"""memory.set and memory.update / update_by_id: the Expand and Revise write
path. Its helpers are imported and patched here, where they live."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from fastapi import HTTPException

from server.code.app.member_writes import assert_own_row
from server.core import audit_label, org_quota, pg
from server.core.background import gather_or_cancel
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    ChecksRequiredError,
    LoomServerError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.hashing import sha256_value as _content_sha256
from server.core.nesting import MAX_NESTING, nests_past
from server.core.vectors import codes_state
from server.embedding import get_embedder
from server.identity.app.namespace_autoregister import ownerless_advisory
from server.identity.app.request_scope import request_scope
from server.llm import customer
from server.memory.api.models_common import proposal_next_hint
from server.memory.api.models_crud import (
    MemorySetInput,
    MemorySetOutput,
)
from server.memory.app import (
    blacklist_guard,
    change_requests,
    graph_holders,
    kind_status,
    labels,
    older_notes,
    pg_admission,
    pin_guard,
    private_notes,
    scan_ceiling,
    set_after_answer,
    write_notes,
)
from server.memory.app import provenance as app_provenance
from server.memory.app.provenance import stored_evidence_class
from server.memory.app.reused_vectors import ReusedVectors
from server.memory.app.set_commit import (
    VerdictStale,
    _refuse_as_commit,
    _set_after_write,
    _set_conflict_verdict,
    _set_dry_run_answer,
    _set_dual_write,
    _set_embed,
    _set_merge,
    _set_plain_insert,
    _SetWrite,
    _store_label_state,
    as_said,
    count_attribute_tags,
    count_write,
    finished,
    set_peers,
    settled,
)
from server.memory.domain import fact_scope, memory_stage, protection, review_policy
from server.memory.domain import labels as label_rules
from server.memory.domain import lock as _lock
from server.memory.domain import provenance as _prov
from server.memory.domain.conflicts import pinned_key_text
from server.memory.domain.entity_sentinels import PARSE_FAILED_SENTINEL, public_entities
from server.memory.domain.expire_reasons import carried_reason, is_sweep_tombstone
from server.memory.domain.files import files_for_set
from server.memory.domain.graph_quality import canonical_entities
from server.memory.domain.labels import LabelSet, Pair
from server.memory.domain.procedural_contract import retype_for as _procedural_retype
from server.memory.domain.record_kinds import PRIVATE_TO, carry_state, state_writer
from server.memory.domain.resolved_head import stale_hash_refusal
from server.memory.domain.value_shape import value_shape_advisories
from server.memory.store import (
    conflict_candidates,
    key_write_lock,
    pg_memory,
    protection_gate,
    review_gate,
)
from server.memory.store.conflict_candidates import PinnedHolder
from server.memory.store.lifecycle import finish_followups
from server.memory.store.pg_memory import ContendedBeforeCommitError, HeadMoved
from server.memory.store.rows import (
    Identity,
    MemoryRow,
    json_column,
    next_version,
    served_now,
    version_over,
)
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

MEMORY_SET = "memory.set"


# Leaf module (no internal imports) shared with memory.app.retrieval to
# avoid a circular import.
from server.memory.domain.memory_types import (  # noqa: E402
    NOT_SEARCHABLE_ADVISORIES,
    is_embedded,
    is_searchable_type,
)

# Terminal failure shapes of `memory.set`, keyed by the `code` of the refusal's detail: an
# HTTPException's `detail` or a LoomServerError's `to_detail()`. Mapped once at the handler
# boundary rather than counted at each raise site, so no refusal branch goes uncounted (a
# namespace whose writes are all refused must not look identical to one receiving no
# traffic). A code not mapped here counts by its status: `rejected` for a 4xx, `error`
# otherwise.
_WRITE_OUTCOME_BY_ERROR_CODE: dict[str, str] = {
    "PINNED_CONFLICT": "rejected",
    "BLACKLISTED": "blacklisted",
    "CHAR_LIMIT_EXCEEDED": "too_large",
    "PRECONDITION_FAILED": "precondition_failed",
}


# A failure that is no refusal: a 5xx, or an exception that carries no detail.
_WRITE_OUTCOME_UNMAPPED = "error"


async def _supersede_other_name(w: _SetWrite) -> None:
    """Tombstone the key's live versions under the other name than the row `w` stored
    (`labels.supersede_other_name`, which logs a failure and leaves it). A proposal, sent
    or made one by the review rule and stored as a duplicate too, retires no fact: an
    accepted version under the other name stays live, which past the proposal's guard
    (`_refuse_proposal_over_fact`) is one the caller is not served. Under Postgres each
    tombstone is its own commit, after the row's: a commit's idempotency record names
    every revision it holds, which a replay of the write answers with, and its erasure and
    refused-value checks judge every row, so a version the caller is not served would be
    named to it or refuse its write."""
    if w.pair is None:
        return
    others = w.pair.others(w.memory_row["namespace"])
    if w.input.proposed:
        others = tuple(r for r in others if not review_policy.holds_fact(r))
    await labels.supersede_other_name(others, MEMORY_SET)


def served_sha256(row: Any) -> str:
    """The hash `if_match_sha256` is checked against: the one memory.get serves for the row."""
    return "" if row is None else served_content_sha256(row.value)


def _absent(existing: Any) -> bool:
    """Whether `if_match_sha256='absent'` holds over the key's own row: none, or one that
    expired."""
    expires_at = getattr(existing, "expires_at", None)
    return existing is None or (expires_at is not None and expires_at <= naive_utc_now())


def _kept_tags(input: MemorySetInput, existing: Any) -> list[str]:
    """The tags of a restatement of `existing`, which keeps its scope when the write names
    none, and its repositories, unless the write's tags say it in full (`_states_scope`)."""
    if input._states_scope:
        return input.tags
    tags = input.tags
    if input._branch_unknown:
        tags = fact_scope.without_fallback(tags, existing.tags)
    protected = protection_gate.holds(existing)
    return fact_scope.restated_tags(tags, existing.tags, protected=protected)


def _writer(input: MemorySetInput) -> Identity:
    return Identity(**{field: getattr(input, field) for field in Identity.model_fields})


async def _key_holder(
    input: MemorySetInput, tags: list[str], ch: Any, *, own_pin: bool = False
) -> PinnedHolder | None:
    """The pinned row that holds the write's key in the scope of `tags`, under any identity,
    or under another one for a write that pins or says its own pinned row again (`own_pin`).
    A person's write that pins asks for none."""
    key, scope_id = input.memory_key, fact_scope.scope_id(tags, input.session_id)
    pins = input.pinned or own_pin
    guarded = [key] if not pins or protection_gate.judges() else []
    holders = await conflict_candidates.pinned_key_holders(
        ch, _writer(input), guarded, [scope_id], others=pins
    )
    return holders.get((key, scope_id))


async def _over_note(
    input: MemorySetInput, existing: MemoryRow | None, holder: PinnedHolder | None, ch: Any
) -> tuple[MemorySetInput, PinnedHolder | None]:
    """A write over a private note with the tags its version stores, and the pinned row that
    holds the key in their scope, which the note's team is part of: `holder` was read for
    the tags the write names. Over any other row, both as they are."""
    if existing is None or not private_notes.private_to(existing):
        return input, holder
    tags = carry_state(input.tags, existing.tags)
    if tags == input.tags:
        return input, holder
    return input.model_copy(update={"tags": tags}), await _key_holder(input, tags, ch)


async def _guard_existing_row(
    existing: Any, input: MemorySetInput, retyped_from: str, holder: PinnedHolder | None = None
) -> tuple[bool, MemorySetOutput | None]:
    """What the live row under this key, and the pinned row that holds the key and scope
    under any identity (`holder`), permit a memory.set to do.

    Returns ``(restated, refusal)``. A byte-identical value is a restatement: it passes every
    guard, and a restatement of a pinned row keeps the pin. A changed value meets the lock
    first, then the pin: a write that does not itself pin never evicts a pinned row, nor
    stands beside one — 409 PINNED_CONFLICT, the refusal a close write against a pinned
    peer gets, applied also to the same key the peer search excludes. A restatement that
    keeps its row's scope answers to the pin there. Where only people change protected
    memories, an agent's new pin, and a new text or scope under a pin it has, stands beside
    none either (423, `pin_guard.pin_refusal`), and an entry a bulk write writes alone is
    answered as one of its batch is, by the protection before the pin. A dry run answers the
    refusal as a verdict instead of raising. `existing` is the version the request is served
    (`_set_fetch_existing`): a version it is not served meets no guard.
    """
    assert_own_row(existing, op="memory.set")  # a code-namespace member's rows
    sha, restated = _content_sha256(input.value), False
    if existing is not None:
        existing_sha = getattr(existing, "content_sha256", "") or served_sha256(existing)
        restated = sha == existing_sha
        if not restated:
            _lock.assert_unlocked(existing, "value", op="memory.set")
        if input.clear_expiry or input.ttl_seconds is not None:
            _lock.assert_unlocked(existing, "expire", op="memory.set")
    if not restated and input._audited_as != MEMORY_SET:
        try:
            await protection_gate.refuse_early([existing], "text")
        except protection.MemoryProtectedError as e:
            if not input.dry_run:
                raise
            blocker: str = e.extra["memory_id"]
            return False, _pinned_dry_run_output(
                input, blocker, retyped_from, e.message, e.to_detail()
            )
    own_pin = bool(getattr(existing, "pinned", False))
    if restated and (
        (kept := _kept_tags(input, existing)) != input.tags or (holder is not None and holder.own)
    ):
        # A pinned row that reads serve stands where it stood. One they do not comes back to
        # them, beside whoever else holds the key there.
        holder = (
            None
            if own_pin and served_now(existing)
            else await _key_holder(input, kept, get_client(), own_pin=own_pin)
        )
    if input.pinned or (own_pin and restated):
        over = None
        if holder is not None and not pin_guard.pin_stands(
            existing, holder.scope_id, restated=restated
        ):
            over = await pin_guard.pin_refusal(holder, input, input.value)
        if over is None:
            input.pinned = True
            return restated, None
        if input.dry_run:
            return restated, _pinned_dry_run_output(
                input, over.extra["memory_id"], retyped_from, over.message, over.to_detail()
            )
        await change_requests.explain(over)
        raise over
    change: protection.RefusedChange | None
    if own_pin:
        blocker = str(getattr(existing, "memory_id", "") or "")
        change = protection.change_of(existing, "text", input.value, written=input)
    elif (
        holder is None
        # A create over the writer's own row is told that the row exists.
        or (input.if_match_sha256 == "absent" and not _absent(existing))
        or not pin_guard.refuses(
            holder, sha, existing if restated else None, valid_to=input.valid_to
        )
    ):
        return restated, None
    else:
        blocker = pin_guard.blocker_id(holder)
        change = pin_guard.held_change(holder, input, input.value)
    refusal = await pin_guard.offered_refusal(input.memory_key, blocker, change)
    if input.dry_run:
        return restated, _pinned_dry_run_output(
            input,
            blocker,
            retyped_from,
            pinned_key_text(input.memory_key),
            labels.refused_detail(refusal),
        )
    raise refusal


def _pinned_dry_run_output(
    input: MemorySetInput, blocker: str, retyped_from: str, why: str, refusal: dict[str, Any]
) -> MemorySetOutput:
    out = MemorySetOutput(
        retyped_from=retyped_from,
        version=0,
        pinned=False,
        memory_id=blocker,
        content_sha256=_content_sha256(input.value),
        namespace=input.namespace,
        memory_key=input.memory_key,
        conflict_verdict="rejected",
        next=f"verdict=rejected: {why}",
        noop=True,
        dry_run=True,
    )
    out._refusal = refusal
    return out


async def handle_memory_set_op(input: MemorySetInput) -> MemorySetOutput:
    """memory.set over the wire: the write's label is computed first (`handle_memory_set`
    with `labelled`), and the earlier notes near it are listed (`older_notes`)."""
    near = input._near = [] if older_notes.wanted(input) else None
    out = await handle_memory_set(input, labelled=True)
    return await older_notes.beside(input, out, near) if near else out


async def _write_label(input: MemorySetInput, op: str) -> LabelSet:
    """The label of a memory.set or memory.pin write (`labels.label_for_write`); the label
    set and removal entries of the label its row stores are stored right before the row
    (`_store_label_state`). A label that holds a person's entry makes the row that
    person's (`user_id`)."""
    ctx = labels.WriteContext.current(input.org, input.namespace, op, dry_run=input.dry_run)
    refs = [labels.parse_ref(r) for r in input.derived_from or ()]
    label = await labels.label_for_write(ctx, labels.Declared.of(input, refs))
    await labels.file_under_person(ctx, label, input)
    return label


async def handle_memory_set(
    input: MemorySetInput,
    *,
    op: str = MEMORY_SET,
    retry_what: str = "the write",
    labelled: bool = False,
) -> MemorySetOutput:
    """Count the write outcome for every terminal shape, then delegate; a write that stored
    a row flags its namespace's scan ceiling (`scan_ceiling.flag_write`).

    Successful shapes are counted inside `_handle_memory_set` where the conflict
    verdict is known. Failures are counted here so a branch added later cannot
    silently stop being counted: mapped codes get their specific outcome, an
    unmapped 4xx (an HTTPException or a Loom error, a refused body among them) and a
    required suite's refusal are `rejected`, and anything else — including the driver
    failures a ClickHouse outage actually raises — is `error`. A dry run is no write: what
    it raises counts no outcome, as the verdict it answers counts none.

    The write's ontology notes are read once its row is built, before it writes anything
    (`_set_read_notes`), and answered only when it states its facts on a row
    (`_states_facts`).

    `labelled` (the wire handlers) computes the write's label first, once, before any
    lock or retry, so a refusal of the label is counted as the write's own are. The label
    rides the input to the row it stores (in the target's derived shadow when it names a
    namespace) and to the audit receipt, and the answer says whether it was computed and,
    for a row it stored, the namespaces the row's label names: the computed label with
    the served version's added (`labels.stored_label`).
    """

    def count(outcome: str) -> None:
        if not input.dry_run:
            count_write(outcome)

    try:
        if labelled:
            input._label = await _write_label(input, op)
        out = await _handle_memory_set(input, op=op, retry_what=retry_what)
    except protection.MemoryProtectedError:
        count("protected")
        raise
    except ChecksRequiredError as e:
        # A required suite's refusal is the namespace's rule, not a failure of the store.
        # The request carried the held value, so the hash of a `high` row is its own.
        count("rejected")
        e.mark_value_carried()
        raise
    except (HTTPException, LoomServerError) as e:
        detail = e.detail if isinstance(e, HTTPException) else e.to_detail()
        code = detail.get("code", "") if isinstance(detail, dict) else ""
        outcome = _WRITE_OUTCOME_BY_ERROR_CODE.get(str(code))
        if outcome is None:
            # Classify an UNMAPPED shape on the HTTP status, not the code string. A 4xx is
            # still a caller/policy refusal even when its code is not one of the four we map;
            # only 5xx is infrastructure, so a policy problem never points the operator at
            # infrastructure.
            outcome = "rejected" if 400 <= e.status_code < 500 else _WRITE_OUTCOME_UNMAPPED
        count(outcome)
        raise
    except Exception:
        # Infrastructure failures do NOT arrive as HTTPException: server/core/ch.py raises driver
        # exceptions or a bare RuntimeError, and the repository and namespace_types modules
        # raise no HTTPException at all. Counted here so a ClickHouse outage shows as
        # `error`, then re-raised untouched — this is an accounting hook, not error handling.
        count(_WRITE_OUTCOME_UNMAPPED)
        raise
    # A first write that registered the name with no owner says who completes it.
    if ownerless := ownerless_advisory(input.org, input.namespace):
        out.advisories = [*out.advisories, ownerless]
    label = input._label
    if not out.noop:  # a merge or a dry run stores nothing
        scan_ceiling.flag_write(input.org, input.namespace)
        if label is not None:
            labels.count_stored(op, label)
    if label is None:
        return out
    # The answer names the namespaces of the label the row stores, the served version's
    # added (`_SetWrite.label`).
    stored = out._label or label
    return out.model_copy(update=labels.reply_fields(stored, stored=not out.noop))


async def _set_resolve_type(input: MemorySetInput) -> tuple[MemorySetInput, str, str]:
    """Phase 1 of memory.set: settle the memory type the write is stored under.

    Returns the (possibly rebound) input, the type resolved after the classify
    hook but before the procedural retype — the retention default and the
    non-searchable warning key off it — and the type a retype moved away from
    ("" when none).
    """
    from server.observability.otel import traced

    # Optional classify hook overrides the caller-supplied type. Fail-open:
    # any failure falls back to input.memory_type. Rebind via model_copy so
    # every downstream reference sees the resolved type.
    if input.classify:
        try:
            from server.memory.app.classify import classify as _classify
            from server.memory.app.classify import get_namespace_classify_config
            from server.memory.app.namespace_types import list_type_configs

            # Spanned so the classify hook's share of the write path's cost is attributable.
            with traced("classify.config"):
                endpoint, prompt_template = await get_namespace_classify_config(
                    input.org,
                    input.namespace,
                )
            if endpoint:
                with traced("classify.type_configs"):
                    registered = await list_type_configs(input.org, input.namespace)
                valid_types = [r["memory_type"] for r in registered]
                # An outbound HTTP call to a namespace admin's endpoint, on the write path.
                with traced("classify.call", endpoint_configured=True):
                    classified = await _classify(
                        org=input.org,
                        namespace=input.namespace,
                        endpoint=endpoint,
                        prompt_template=prompt_template,
                        value=json.dumps(input.value),
                        valid_types=valid_types,
                    )
                if classified:
                    input = input.model_copy(update={"memory_type": classified})
        except customer.HOLDS:
            raise  # a refusal or an unread switch, not a classifier fault
        except Exception as e:  # noqa: BLE001 — classify failure keeps the caller-supplied type
            degradations.partial("classify", "caller_type_kept", e)
            log.warning("classify failed (non-fatal); using caller-supplied type: %s", e)
    resolved_memory_type = input.memory_type

    # The procedural type keeps its contract at every door: a procedural declaration on a
    # value that is not a procedure body is stored as semantic, tagged with where it came
    # from, and the response says so. The value is untouched.
    retyped_from = ""
    _retype = _procedural_retype(input.memory_type, input.value)
    if _retype is not None:
        retyped_from = input.memory_type
        input = input.model_copy(
            update={
                "memory_type": _retype.memory_type,
                "tags": [
                    *(input.tags or []),
                    *[t for t in _retype.tags if t not in (input.tags or [])],
                ],
            }
        )
        log.info(
            "memory.set retyped procedural→%s key=%r ns=%s: %s",
            _retype.memory_type,
            input.memory_key,
            input.namespace,
            _retype.reason,
        )

    # Server-side non-searchable-type guard. memory.search never returns episodic or
    # profile rows (an episodic row has no embedding; a profile row's serves only
    # profile.render and search.query) — durable, recallable content written there (e.g. PR
    # summaries stored as episodic) is invisible to recall. MCP strips these from the type
    # enum, but the SDK/HTTP path can still send them, so the guard belongs HERE,
    # server-side. Warn loudly (greppable + a telemetry counter) rather than reject, since a
    # caller may deliberately store a non-searchable record.
    if not is_searchable_type(resolved_memory_type):
        log.warning(
            "memory.set wrote a NON-SEARCHABLE memory_type=%r (org=%s ns=%s "
            "key=%s): memory.search will NOT return it. Use 'semantic' for recallable "
            "memories.",
            resolved_memory_type,
            input.org,
            input.namespace,
            input.memory_key,
        )
    return input, resolved_memory_type, retyped_from


class _KeyReads(NamedTuple):
    """What phase 2 of memory.set read (`_set_fetch_existing`)."""

    # The scheduled write-config prefetch.
    cfg_task: Any
    # The key's head under the name the row lands in, of whichever label set wrote it, a
    # deleted one too: what the row's version and commit are held to.
    head: Any
    # The pinned row that holds the key and scope under any identity.
    holder: PinnedHolder | None
    # The key's live versions under its target and the target's derived shadow, split by
    # the request's label scope (`labels.split_key`).
    pair: Pair[Any]
    # The label the row stores (`labels.stored_label`), None for an unlabelled row.
    label: LabelSet | None


async def _set_fetch_existing(input: MemorySetInput, ch: Any) -> _KeyReads:
    """Phase 2 of memory.set: the key's versions, the pinned row that holds the key and
    scope under any identity, and the write-config prefetch.

    The key's live versions under its target and the target's derived shadow are read in
    one statement, whatever the caller's label scope admits, and split by it: the guards,
    the precondition and every value carried forward read only the version the request is
    served (`pair.served`), and a hidden version is never compared, inherited, counted or
    named. The stored label adds the served version's label to the write's own
    (`labels.stored_label`), refused `label_too_wide` where that widens it past the limit
    (`labels.held_to_width`), and selects the name the row lands in; the head under that
    name, whatever the label scope admits, a deleted one too, is what the row's version
    and commit are held to. One a blacklist sweep deleted has the pattern check that
    follows read the patterns again (`blacklist_guard.read_again`). A write that pins asks
    for no pinned row, but for an agent's, which may stand beside no protected one.
    """
    # Fetch existing up front to preserve fields that survive an update
    # (created_at, expires_at). The namespace's write config rides the same round trip.
    import server.memory.store as _mr
    from server.memory.app import conflicts as _cf
    from server.observability.otel import traced

    _cfg_task = _cf.start_write_config(
        input.org, input.namespace, input.memory_type, input.memory_key
    )
    identity = _writer(input)
    with traced("ch.query.existing_memory"):
        # The guard sees the latest version under either name; a deleted head comes in the
        # same read, and the write goes above it.
        found: list[Any] = await gather_or_cancel(
            _mr.live_heads_of_key(
                identity,
                input.memory_key,
                scope=request_scope(),
                strong=True,
                include_tombstoned=True,
            ),
            _key_holder(input, input.tags, ch),
        )
    heads, holder = found
    pair = await labels.split_key(identity, [h for h in heads if h.tombstoned_at is None])
    replaced = (
        label_rules.row_label(pair.served) if pair.served is not None else label_rules.UNLABELLED
    )
    stored = label_rules.stored_label(replaced, input._label)
    if stored is not None:
        labels.held_to_width(stored, replaced)
    stored_in = _stored_in(input, stored)
    head = next((h for h in heads if h.namespace == stored_in), None)
    if head is not None and is_sweep_tombstone(head):
        blacklist_guard.read_again()
    return _KeyReads(_cfg_task, head, holder, pair, stored)


async def _set_expiry(
    input: MemorySetInput,
    existing: Any,
    _cfg_task: Any,
    resolved_memory_type: str,
    *,
    held: bool = False,
) -> datetime | None:
    """Phase 3 of memory.set: the expiry the new version row carries. `held`: an agent's
    restatement of a protected row, which sets none the caller did not send."""
    from server.memory.app import conflicts as _cf
    from server.observability.otel import traced

    expires_at = None
    if input.clear_expiry:
        # Explicit "never expire" — skip defaults so a tag retention can't
        # immediately re-stamp an expiry.
        expires_at = None
    elif input.ttl_seconds is not None:
        expires_at = datetime.now(UTC) + timedelta(seconds=input.ttl_seconds)
    elif (
        existing is not None
        and existing.expires_at is not None
        and existing.expires_at > naive_utc_now()
    ):
        # Preserve a LIVE expiry — edits to other fields must not silently
        # change the user's expiry choice. A past expiry is not preserved:
        # re-setting an expired key is a fresh write, not a revival of a
        # row the reads already hide.
        expires_at = existing.expires_at
    elif held or _lock.refuses(existing, "expire"):
        # A read_only lock and a protected row refuse an expiry change, so the type's
        # retention is not applied.
        expires_at = None
    else:
        # New row (or had no expiry) — apply per-type retention default
        # if declared. NULL → table-level TTL.
        with traced("ch.query.type_config"):
            type_cfg = await _cf.type_config_for(_cfg_task, input, resolved_memory_type)
        if type_cfg.retention_days > 0:
            expires_at = datetime.now(UTC) + timedelta(days=type_cfg.retention_days)
    return expires_at


def nested_value_refusal() -> HTTPException:
    """The 422 of a write whose value nests past `MAX_NESTING`, and of one that would keep
    the string a read served in place of such a value (`rows.serves_unread_text`)."""
    return HTTPException(
        status_code=422,
        detail=ValidationError(
            f"the value to store nests arrays and objects more than {MAX_NESTING} deep"
        ).to_detail(),
    )


async def _set_prepare_value(w: _SetWrite) -> None:
    """Phase 4 of memory.set: serialize the value and gate it before any write.

    Sets serialized_value, new_sha, the reinforcement fields, the sensitivity
    tier, the sensitive retention (expires_at, on_expire) and the label tags
    on `w.input`. Raises 422 VALIDATION_FAILED for a value nested past `MAX_NESTING`,
    CHAR_LIMIT_EXCEEDED / BLACKLISTED.
    """
    from server.observability.otel import traced

    input, existing, expires_at, restated = w.input, w.existing, w.expires_at, w.restated

    # Every `memory.set` passes here, one a handler builds around an argument too, so none
    # stores a value nested past what a restore accepts.
    if nests_past(input.value, MAX_NESTING):
        raise nested_value_refusal()
    serialized_value = json.dumps(input.value)
    new_sha = _content_sha256(input.value)

    # The set path honors the caller's key (no cross-key consolidation), so a new or changed
    # value starts at 1. A byte-identical restatement of the live value is the frequency
    # signal: the version row carries base + 1, and the usage fold propagates the base to the
    # embeddings row's search-side boost.
    reinforcement_count_for_insert = (
        int(getattr(existing, "reinforcement_count", 1) or 1) + 1 if restated else 1
    )
    last_reinforced_at_for_insert = naive_utc_now()
    # When the fact was last said, for the maintenance age rule: a restatement is a fresh
    # mention; a new value keeps the caller's/extractor's date (NULL here — the bulk path
    # sets it).
    mentioned_at_for_insert = last_reinforced_at_for_insert if restated else None

    # Server-enforced char cap, measured against the canonical JSON form
    # (what we store). NULL = no cap.
    if input.char_limit is not None and len(serialized_value) > input.char_limit:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "CHAR_LIMIT_EXCEEDED",
                "message": (
                    f"value length {len(serialized_value)} exceeds char_limit {input.char_limit}"
                ),
                "value_length": len(serialized_value),
                "char_limit": input.char_limit,
            },
        )

    # Blacklist enforcement ("Refuse") — raises 422 BLACKLISTED before any
    # write if `value` matches a global/org/namespace pattern.
    from server.memory.app.blacklist_guard import enforce_on_insert

    with traced("blacklist.enforce"):
        await enforce_on_insert(
            org=input.org,
            namespace=input.namespace,
            value=serialized_value,
            policy=w.policy if pg.enabled() else None,
        )

    # Sensitivity tier: the caller's level, else a held row's own, as memory.bulk_set keeps it,
    # else detected from the value. 'high' rows take the non-embedded path below.
    from server.memory.app.sensitivity_level import decoded_text, resolve_level

    # Detected on the decoded value: in the stored JSON a token after a newline loses its
    # word boundary.
    decoded_value = await decoded_text(serialized_value)
    if w.held and not input.sensitivity:
        effective_sensitivity = existing.sensitivity
    else:
        effective_sensitivity = await resolve_level(input.sensitivity, decoded_value)
    # A sensitive row carries its retention window: the caller's or the type's expiry stays
    # when shorter; on_expire defaults to the sensitive post-action when the caller set none.
    from server.memory.domain.sensitive_retention import sensitive_retention

    # A restatement of a held row that leaves its level and end alone starts no window, which
    # would end sooner what a person stands behind.
    unchanged = w.held and (effective_sensitivity, expires_at) == (
        existing.sensitivity,
        existing.expires_at,
    )
    expires_at, _sens_on_expire, _sens_windowed = sensitive_retention(
        sensitivity="" if unchanged else effective_sensitivity,
        expires_at=expires_at,
        on_expire=input.on_expire
        or ((getattr(existing, "on_expire", "") or "") if existing is not None else ""),
        now=datetime.now(UTC),
        settings=settings,
    )
    # A new expiry from the retention window is an expiry change: a read_only lock refuses
    # it as it refuses a ttl_seconds (423, refused_action 'expire'), as memory.bulk_set does.
    if expires_at != w.expires_at:
        _lock.assert_unlocked(existing, "expire", op="memory.set")
    # Protected-attribute label: a tag, never a refusal.
    from server.memory.domain.sensitivity import attribute_tags

    _attr_tags = attribute_tags(decoded_value, input.tags or [])
    if _attr_tags:
        input = input.model_copy(update={"tags": [*(input.tags or []), *_attr_tags]})
    # The sensitivity tier rides the tags too: the embeddings table has no sensitivity
    # column, and the ranking demotes labelled rows on questions that did not ask for a
    # contact detail.
    from server.memory.domain.sensitivity import sensitivity_tags

    _sens_tags = sensitivity_tags(effective_sensitivity, input.tags or [])
    if _sens_tags:
        input = input.model_copy(update={"tags": [*(input.tags or []), *_sens_tags]})
        count_attribute_tags(_attr_tags)
    w.input = input
    w.serialized_value = serialized_value
    w.new_sha = new_sha
    w.reinforcement_count = reinforcement_count_for_insert
    w.last_reinforced_at = last_reinforced_at_for_insert
    w.mentioned_at = mentioned_at_for_insert
    w.effective_sensitivity = effective_sensitivity
    w.expires_at = expires_at
    w.on_expire = _sens_on_expire


async def _set_check_if_match(w: _SetWrite) -> None:
    """Phase 5 of memory.set: the if_match_sha256 precondition (409 PRECONDITION_FAILED).

    The hash is checked against the version the request is served
    (`_set_fetch_existing`), read strongly under the key lock, which a conditional write
    holds from that read to its insert: the hash, the stored label and the versions the
    write supersedes come from that one read. `absent` holds when the request is served no
    version, or one that expired. A version the request is not served is never compared,
    so a key whose only version is hidden answers as a key with none. Under Postgres the
    commit holds the write to the served version under whichever name it is stored
    (`commit_set_rows`). Absence keeps an expired physical row for exact commit admission.
    """
    input, existing = w.input, w.existing
    if not input.if_match_sha256:
        return
    if input.if_match_sha256 == "absent" and _absent(existing):
        return
    current_sha = served_sha256(existing)
    if current_sha != input.if_match_sha256:
        raise stale_hash_refusal(existing, current_sha)


async def _set_read_notes(w: _SetWrite) -> write_notes.Noted:
    """The write's ontology notes and the entity types it stores (`write_notes`), read from
    the namespace's cached vocabulary before anything is written. Its `entity_types` are
    judged against the entities its built row names: those it sends, else those of the
    head whose value it restates (`_head_entities`). A dry run states nothing, so it reads
    nothing."""
    input = w.input
    if input.dry_run:
        return write_notes.Noted([], None)
    entities = public_entities(w.memory_row["entities"])
    stated = write_notes.Stated(input.relations, input.entity_types, entities)
    (noted,) = await write_notes.for_writes(input.org, input.namespace, [stated])
    return noted


def _head_entities(w: _SetWrite) -> list[str]:
    """The entities a write that sends none takes from the head it replaces when it keeps
    the head's text, as a revision that keeps its value does, so the entity worker does not
    tag the same text again. The parse-failure mark is not taken: it is about the model's
    replies, not the text, and an empty list lets the worker try again."""
    existing = w.existing
    if existing is None or existing.content_sha256 != w.new_sha:
        return []
    return [e for e in existing.entities if e != PARSE_FAILED_SENTINEL]


def _stored_in(input: MemorySetInput, label: LabelSet | None) -> str:
    """The namespace the write's row is stored in: the target, or its derived shadow for a
    row whose label (`_SetWrite.label`) names a namespace."""
    return input.namespace if label is None else labels.store_namespace(input.namespace, label)


def _set_build_memory_row(w: _SetWrite) -> None:
    """Phase 6 of memory.set: the loom.memory version row, every column filled.

    Sets memory_id, had_existing_row, the server-stamped writer_actor and
    source_class, and memory_row itself: under the target's derived shadow with the label
    columns of the label it stores (`_SetWrite.label`) when that names a namespace
    (`labels`). Nothing is written here.
    """
    import uuid as _uuid

    input, existing, version = w.input, w.existing, w.version
    serialized_value, new_sha, expires_at = w.serialized_value, w.new_sha, w.expires_at
    reinforcement_count_for_insert = w.reinforcement_count
    last_reinforced_at_for_insert = w.last_reinforced_at
    mentioned_at_for_insert = w.mentioned_at
    effective_sensitivity, _sens_on_expire = w.effective_sensitivity, w.on_expire

    # Carry forward the original created_at across updates (else the RMT
    # winner takes the schema-default now() and loses the creation moment).
    # updated_at always stamps to now.
    now_naive = naive_utc_now()
    preserved_created_at = (
        existing.created_at if existing is not None and existing.created_at else now_naive
    )
    memory_id = (
        existing.memory_id
        if existing is not None and bool(getattr(existing, "memory_id", ""))
        else str(_uuid.uuid4())
    )
    # Captured here because `existing` is rebound inside the merge branch below. It
    # distinguishes a first write to this key from a new version of one that already
    # existed — both insert a row and reuse the same memory_id, but "learning something new"
    # vs "restating what we had" is the question the writes panel asks.
    had_existing_row = existing is not None

    # Server-decided provenance: the writer from the token, the class from the op +
    # source_trace convention; the body may only downgrade to external / imported.
    writer_actor = app_provenance.writer_actor()
    # The server's own trace (`MemorySetInput._trace`) stands in for the caller's.
    source_trace = getattr(input, "_trace", "") or input.source_trace
    source_class = _prov.source_class_for(
        default="asserted",
        requested=getattr(input, "source_class", None),
        source_trace=source_trace,
    )

    memory_row = {
        "org": input.org,
        "namespace": input.namespace,
        "agent": input.agent,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "run_id": input.run_id,
        "memory_key": input.memory_key,
        "memory_type": input.memory_type,
        "value": serialized_value,
        "value_json": json_column(input.value, serialized_value),
        "confidence": input.confidence,
        "source_trace": source_trace,
        "actor": writer_actor,
        "source_class": source_class,
        # A new value states its own class: one the caller left out stores '', and a
        # restatement keeps the live value's (`_evidence_class`).
        "evidence_class": w.evidence_class,
        # The embedding row below carries it too; the row every mirror copies from must.
        "source_resource_id": input.source_resource_id,
        "version": version,
        "tombstoned_at": None,
        "expires_at": expires_at,
        "valid_at": input.valid_at,
        "valid_to": input.valid_to,
        "char_limit": input.char_limit,
        "pinned": 1 if input.pinned else 0,
        "pinned_by": protection.pin_mark(existing, persons=w.persons_pin, mark=w.hold_mark),
        "memory_id": memory_id,
        # The head's reserved tags (kind status, set-aside, decision people) are the
        # server's: a caller's tags replace only the others.
        "tags": carry_state(input.tags or (), existing.tags if existing is not None else ()),
        "created_at": preserved_created_at,
        "updated_at": now_naive,
        "content_sha256": new_sha,
        "reinforcement_count": reinforcement_count_for_insert,
        "last_reinforced_at": last_reinforced_at_for_insert,
        "mentioned_at": mentioned_at_for_insert,
        # A lock rides every version row: a permitted write (a no_delete value change, a
        # read_only restatement) keeps it.
        "lock_mode": getattr(existing, "lock_mode", "") or "" if existing is not None else "",
        "lock_reason": getattr(existing, "lock_reason", "") or "" if existing is not None else "",
        "lock_until": getattr(existing, "lock_until", None) if existing is not None else None,
        "locked_by": getattr(existing, "locked_by", "") or "" if existing is not None else "",
        "locked_at": getattr(existing, "locked_at", None) if existing is not None else None,
        # Expiry post-action: the caller's, else the row's.
        "on_expire": _sens_on_expire,
        "expire_reason": (input.expire_reason or "")[:512]
        or (carried_reason(getattr(existing, "expire_reason", "")) if existing is not None else ""),
        # Canonical, as search reads them; the embedding row copies them. This key must be
        # present: `ch.insert` derives its column list from `rows[0].keys()`, so an omission
        # silently writes the schema default. `find_unentitied_memories` selects on
        # `empty(loom.memory.entities)`, so a row without the caller's entities looks
        # unentitied to the entity_extractor worker, which re-extracts, finds nothing for a
        # short value, and writes its `["_none_"]` sentinel to BOTH tables — destroying the
        # caller's entities. The caller's, else the head's when the text is unchanged.
        "entities": canonical_entities(input.entities or []) or _head_entities(w),
        # The caller's files, else those the value names, else the row's.
        "files": files_for_set(input.files, input.value, serialized_value, existing),
        "concepts": [],
        "sensitivity": effective_sensitivity,
    }
    memory_row |= app_provenance.vouched(existing, new_sha, at=now_naive)
    if input._grounding:
        # What the row rests on: the document an accepted curator's draft cites, or the
        # checked references of a proposal's citations.
        memory_row["grounding"] = input._grounding
        memory_row["evidence"] = input._evidence
    if existing is not None:
        # A revision: every column not set above (usage counters, lineage) comes
        # from the live row; the builder resets the ones about the old value.
        import server.memory.store as memory_repo

        memory_row = memory_repo.build_revision_row(
            existing,
            memory_row,
            clear_expiry=input.clear_expiry,
            capture_origin=app_provenance.revision_capture_origin(
                str(existing.content_sha256 or ""), str(memory_row.get("content_sha256") or "")
            ),
        )
    else:
        import server.memory.store as memory_repo

        memory_row = memory_repo.build_first_version_row(
            memory_row, now=now_naive, capture_origin=app_provenance.capture_origin()
        )
    if w.label is not None:
        # The stored label, in place of the one carried from the row it replaces.
        memory_row.update(namespace=_stored_in(input, w.label), **labels.label_columns(w.label))
        # The request's other audit rows name the row it stores only to its readers.
        audit_label.note(memory_row)
    w.memory_id = memory_id
    w.had_existing_row = had_existing_row
    w.writer_actor = writer_actor
    w.source_class = source_class
    w.memory_row = memory_row


async def _handle_memory_set(
    input: MemorySetInput, *, op: str = "memory.set", retry_what: str = "the write"
) -> MemorySetOutput:
    """memory.set; a conditional write and a pin hold the key's write lock from their read
    to their insert, as a resolver write does, so a retirement never lands between them
    unseen: under Postgres, one on another replica sends the write back at its commit."""
    if input.private:
        note, addressed = await private_notes.as_note(input)
        # About the person's own namespace it is a plain save: a note under its key stays one.
        with state_writer((PRIVATE_TO,) if addressed.home != addressed.team else ()):
            out = await _handle_memory_set(note, op=op, retry_what=retry_what)
        return await private_notes.told(out, addressed)
    input = as_said(input, input.session_id)
    if input.if_match_sha256 == "absent" and input.agent == "*":
        raise ValidationError("if_match_sha256='absent' requires a concrete agent")
    if input.citations:
        # Once, before any lock and any retry: the checked references ride the input.
        from server.memory.app import proposal_citations

        await proposal_citations.attach(input)
    if not (input.if_match_sha256 or input.pinned):
        return await _memory_set_phases(input)
    # A pin rewrites the row from its read: a retirement landing between the two would be
    # written over by the pinned copy, active again, so the pin holds the lock across both.
    # Under Postgres that keeps out this process's retirements; the commit's head recheck
    # sends the pin back when another replica's landed. The key has one lock for its
    # target and the target's derived shadow (`key_write_lock.lock_name`), so a write
    # stored under either name and an unpin or a retirement of that row serialize on it.
    if not input.if_match_sha256:  # a pin: busy, the answer says what to retry
        async with key_write_lock.key_lock_for(
            input.org,
            input.namespace,
            input.agent,
            input.user_id,
            input.session_id,
            input.memory_key,
            what=retry_what,
            operation=op,
        ):
            return await _memory_set_phases(input)
    async with key_write_lock.key_write_locks.hold(
        input.org,
        input.namespace,
        input.agent,
        input.user_id,
        input.session_id,
        input.memory_key,
    ):
        return await _memory_set_phases(input)


async def _memory_set_phases(input: MemorySetInput) -> MemorySetOutput:
    """memory.set, as its phases in order (each `_set_*` above says what it does). A pass
    reads the namespace's rules once: what its guard or its review step reads, its commit
    check takes (`review_policy.known`).

    A write whose key's head changed before its commit starts over (HeadMoved), reusing its
    vectors, at most LOOM_PG_ADMISSION_ROUNDS times: under the Postgres authority for any
    change, on ClickHouse for a blacklist sweep's deletion, which the patterns the write
    was checked against may predate."""
    embedder = ReusedVectors(get_embedder)
    spent = blacklist_guard.regex_work_spent()
    for _ in range(settings.pg_admission_rounds):
        blacklist_guard.rewind_regex_work(spent)
        try:
            with review_policy.known():
                return await _memory_set_once(input.model_copy(), embedder=embedder)
        except HeadMoved:
            continue
    raise ContendedBeforeCommitError(f"{input.memory_key!r} kept changing during this write")


async def _verdict_generations(w: _SetWrite) -> dict[tuple[str, str], int]:
    """The generations a Postgres-authority verdict is reached at: the check must see
    every commit through them, in the target and, for a write stored apart, in the shadow,
    whose rows of the write's own label set are its peers too (`label_scope.beside_write`);
    the commit judges both. A verdict that reads no peer (`memory_stage.reads_no_peer`)
    captures only the policy's: no commit to the namespace in between can move it."""
    if memory_stage.reads_no_peer(w.memory_row):
        return dict(w.policy)
    namespaces = dict.fromkeys((w.input.namespace, w.stored_in))
    captured: dict[tuple[str, str], int] = {}
    for generations in await gather_or_cancel(
        *(pg_admission.capture(w.input.org, ns) for ns in namespaces)
    ):
        captured |= generations
    return {**captured, **w.policy}


async def _evidence_class(input: MemorySetInput, restated: MemoryRow | None) -> str:
    """The evidence class a set stores: the caller's (`stored_evidence_class`), else, on a
    restatement of the live value, the class that value holds, so a reinforcement that
    states none, or one before every live process stores the class, keeps what its first
    writer stated; else ''."""
    declared = await stored_evidence_class(input.evidence_class)
    if not declared and restated is not None:
        return restated.evidence_class
    return declared or ""


async def _pin_maker(input: MemorySetInput) -> str:
    """Who a new pin of the write records as its maker: the maker of the pin it carries
    from a stored row, else the request (`provenance.hold_mark`)."""
    if input._carried_pin is not None:
        return input._carried_pin
    return await app_provenance.hold_mark() if input.pinned else ""


def _as_restated(input: MemorySetInput, head: MemoryRow) -> tuple[MemorySetInput, str]:
    """A restatement of the live `head`: refused when it would make a pinned row undecided
    (a pin decides), else with the tags `_kept_tags` keeps, and the advisory that names a
    scope it kept ("" for none)."""
    if head.pinned and input.stage == "undecided":
        raise ValidationError(
            "A pin decides: unpin the memory before stage='undecided'.",
            field="stage",
            memory_key=input.memory_key,
        )
    kept = _kept_tags(input, head)
    if kept == input.tags:
        return input, ""
    return input.model_copy(update={"tags": kept}), fact_scope.kept_advisory(input.tags, kept)


def _as_held(input: MemorySetInput, head: MemoryRow) -> MemorySetInput:
    """An agent's restatement of the protected `head`, which weakens nothing it holds: its
    type and end stay, as its scope and repositories do (`_kept_tags`), and its confidence is
    not lowered. A scope or an end the write names itself stays in it, for the commit to
    refuse another scope or an earlier end. An end that has passed is not kept, as a past
    expiry is not (`_set_expiry`): reads would hide the text the write says is true."""
    valid_to = input.valid_to
    if valid_to is None and head.valid_to is not None and head.valid_to > naive_utc_now():
        valid_to = head.valid_to
    return input.model_copy(
        update={
            "memory_type": head.memory_type,
            "valid_to": valid_to,
            "confidence": max(input.confidence, head.confidence),
        }
    )


async def _memory_set_once(input: MemorySetInput, *, embedder: Any = None) -> MemorySetOutput:
    """One pass of memory.set's phases. The shared request state is `w` (_SetWrite).
    Early returns: a lock/pin refusal, the non-embedded path, a dry-run 'rejected', a
    merge, a dry run. `embedder`: one holding the vectors an earlier pass computed."""
    ch = get_client()
    version = next_version()

    input, resolved_memory_type, retyped_from = await _set_resolve_type(input)
    _cfg_task, head, holder, pair, stored_label = await _set_fetch_existing(input, ch)
    existing = pair.served
    input, holder = await _over_note(input, existing, holder, ch)
    if existing is None and not input.dry_run:
        # A new live head as the caller sees the key, refused at the org's limit before
        # anything is embedded: a hidden version is never counted.
        await org_quota.refuse(input.org, org_quota.MEMORIES, 1)

    # As sent: the guard sets `pinned` for a restatement of a pinned row too.
    carried = input._carried_pin
    persons_pin = input.pinned and (
        protection_gate.own_call() if carried is None else carried == ""
    )
    # Before the guards: what they checked, the namespace's rules among it, is what the commit
    # holds the write to.
    policy = await pg_memory.policy_generations(input.org) if pg.enabled() else {}
    # Same key, same bytes → a reinforcement. A lock or a pin refuses a changed value before
    # anything is embedded.
    _restated, _pin_refusal = await _guard_existing_row(existing, input, retyped_from, holder)
    held = _restated and protection_gate.holds(existing)
    if held and existing is not None:
        resolved_memory_type = existing.memory_type  # `_as_held` keeps it
    # A base64, double-encoded or over-cap value is stored as given (a value is a value), and
    # so is a type memory.search leaves out: the answer says so once per line, a dry run
    # included, by the type the classify hook resolved or a held row keeps, so the agent can
    # fix its side.
    advice = value_shape_advisories(input.value, resolved_memory_type)
    if unsearchable := NOT_SEARCHABLE_ADVISORIES.get(resolved_memory_type):
        advice.append(unsearchable)
    if _pin_refusal is not None:
        _pin_refusal.advisories = [*_pin_refusal.advisories, *advice]
        return _pin_refusal
    if _restated and existing is not None:
        input, kept_advice = _as_restated(input, existing)
        if kept_advice:
            advice.append(kept_advice)
    if input._branch_unknown and fact_scope.fact_scope_of(input.tags) == "session":
        advice.append(input._branch_unknown)

    if held and existing is not None:
        input = _as_held(input, existing)
    expires_at = await _set_expiry(input, existing, _cfg_task, resolved_memory_type, held=held)

    w = _SetWrite(
        input=input,
        version=version,
        retyped_from=retyped_from,
        existing=existing,
        expires_at=expires_at,
        restated=_restated,
        held=held,
        persons_pin=persons_pin,
        hold_mark=await _pin_maker(input),
        head=head,
        evidence_class=await _evidence_class(input, existing if _restated else None),
        policy=policy,
        pair=pair,
        label=stored_label,
    )
    review = await _review_outcome(w, ch)
    pin_step = await _agents_pin_step(w, ch)
    try:
        out = await _set_decided(w, ch, _cfg_task, embedder, review=review)
    finally:
        if w.inserted:  # whether a follow-up failed or not
            await _after_stored(w)
    _answer_stored(out, w, pin_step)
    if review and _waits_for_review(out):
        out.advisories = [review_policy.set_advisory(review), *out.advisories]
    out.advisories = [*out.advisories, *advice]
    if out.status == "proposed" and not out.next:
        out.next = proposal_next_hint(input.namespace)
    return out


def _answer_stored(out: MemorySetOutput, w: _SetWrite, pin_step: str) -> None:
    """What the answer says of what the write stored: its label, the row (none on a noop),
    the step an agent's pin takes, and, once the row it stored or merged into states its
    facts (`_set_merge` decides a merge's), its notes and the count of its types."""
    out._label = w.label
    if not out.noop:
        out._row = w.memory_row
        if w.memory_row["pinned_by"] == protection.AGENT:  # not a person's pin said again
            out.next = " ".join(filter(None, [out.next, pin_step]))
        # A row stored apart states no fact in the target (`_relations_and_follow`).
        out._states_facts = graph_holders.states_graph_facts(w.memory_row) and not w.stored_apart
    if out._states_facts:
        out.ontology_notes = write_notes.answered(w.noted.notes)
        out._types_resolved = len(w.noted.types or {})


async def _after_stored(w: _SetWrite) -> None:
    """What follows once the row is in. The key's versions under the other name go
    (`_supersede_other_name`, which never raises: the row stands): a crash between the two
    leaves two live versions, which reads resolve by the served one, never a key with
    neither. Then the status of the hypotheses this row's evidence or retype changes, judged
    over the version the caller is served, which the row's fields come from (over a hidden
    one it is a new row): a retry finds the row as the head."""
    await _supersede_other_name(w)
    await kind_status.after_set([w.memory_row], [w.existing])


async def _review_outcome(w: _SetWrite, ch: Any) -> str:
    """The rule that makes this write a proposal, or the empty string. Asked
    once a pass. Under the rule a covered write is stored as a proposal, as a write that
    sent `proposed` is; a restatement of the served row is stored as it is. A failed read
    refuses the write with 503. A write that sent `proposed` itself reads no rule: its
    row is never one the commit check judges. A write stored apart (`_stored_in` of the
    label it stores) is never held for review, since no reviewer of the target may read
    what it was derived from: one that sends `proposed`, or that the rule would hold, is
    refused 403 `review_required`."""
    input = w.input
    apart = _stored_in(input, w.label) != input.namespace
    if apart and input.proposed:
        raise _held_apart()
    writer = review_gate.writer()
    if input.proposed or not review_policy.decides(
        input.user_id,
        input.session_id,
        dry_run=input.dry_run,
    ):
        return ""
    scope = input.org, input.namespace
    rules = await review_gate.rule_of(ch, *scope)
    rule = await review_gate.rule_for(*scope, writer, rules[scope])
    if not review_policy.proposes(rule, w.existing, w.restated):
        return ""
    if apart:
        raise _held_apart()
    w.input = input.model_copy(update={"proposed": True})
    return rule


async def _agents_pin_step(w: _SetWrite, ch: Any) -> str:
    """The `next` of a pin an agent makes where only people change protected memories; '' for
    any other write. Asked before the commit, which takes the same read of the rule."""
    input = w.input
    if input.dry_run or not input.pinned or w.hold_mark != protection.AGENT:
        return ""
    guarded = await protection_gate.of(input.org, input.namespace, ch=ch)
    return protection.AGENTS_PIN if guarded else ""


def _held_apart() -> AuthInsufficientError:
    """The refusal of a write stored apart that would be held as a proposal."""
    return AuthInsufficientError(review_policy.HELD_APART, reason="review_required")


def _waits_for_review(out: MemorySetOutput) -> bool:
    """Whether the answer is of a row stored as a proposal, or of a dry run of one: a
    merge, a duplicate and a rejection add no served content."""
    if out.dry_run:
        return out.conflict_verdict not in ("merge", "duplicate", "rejected")
    return out.status == "proposed"


async def _set_decided(
    w: _SetWrite, ch: Any, _cfg_task: Any, embedder: Any, *, review: str
) -> MemorySetOutput:
    """The phases of a pass once the review rule's outcome is known. `review`: the rule
    stores the write as a proposal, so a key that holds a fact refuses it after the
    refusals a direct write meets."""
    input, head = w.input, w.head
    await _set_prepare_value(w)
    if input.proposed and not review:
        await _refuse_proposal_over_fact(w)
    await _set_check_if_match(w)
    if review:
        await _refuse_proposal_over_fact(w, review=review)
    if input.if_match_sha256:
        # The precondition's head was read under the key lock: the version is drawn after
        # it, so only a delete that lands after the read is above it (write_fence).
        w.version = next_version()
    # Above the head it writes over, one from a replica whose clock is ahead included:
    # under Postgres the commit keeps the newer head, a delete's tombstone too.
    if head is not None:
        w.version = version_over(head, w.version)
    if w.existing is not None and w.existing is not head:
        # Above the served version under the other name too, so the new row is the
        # newest the pair serves even before that version is tombstoned.
        w.version = version_over(w.existing, w.version)
    _set_build_memory_row(w)
    w.noted = await _set_read_notes(w)

    # Non-searchable type, or a 'high' sensitivity row: single insert is the
    # only work — no embedding row means no search leg can return it.
    if not is_embedded(w.input.memory_type, w.effective_sensitivity):
        _stamp_lifecycle(w.memory_row, None, w.input)
        await _store_label_state(w)
        return await finished(w, _set_plain_insert(w, ch))

    # Searchable: prepare the embedding too, validating its width before calling
    # the embedder. Memory commits before its embedding row is published.
    await codes_state.refuse_width("memory_embeddings", get_embedder().dim)
    if set_after_answer.answers_before_verdict(w):
        # An ordinary new memory under ClickHouse alone: its vectors and verdict follow the
        # answer.
        return await finished(w, set_after_answer.insert_then_judge(w, ch, _cfg_task, embedder))
    await _set_embed(w, embedder)

    deadline = time.monotonic() + settings.pg_admission_deadline_ms / 1000
    w.admission_deadline = deadline
    while True:
        if pg.enabled() and w.peer_rows is None:
            w.generations = await _verdict_generations(w)
        _cfg, conflict_result, peers_out, _rejected_dry_run = await _set_conflict_verdict(
            w, _cfg_task
        )
        if _rejected_dry_run is not None:
            return _rejected_dry_run

        if conflict_result.verdict == "merge":
            return await _set_merge(w, ch, _cfg, conflict_result, peers_out)

        # duplicate tier: very-high similarity, canonical-form mismatch.
        # Insert proceeds (unlike merge) with status='duplicate' +
        # duplicate_of pointing at the canonical, surfaced to the caller.
        duplicate_of_id = _stamp_lifecycle(w.memory_row, conflict_result, w.input)

        if w.input.dry_run:
            # The verdict is the answer, unless the commit would refuse the row's value.
            # No loom.memory row, no embedding row, no conflict marks, no supersession, no
            # entity projection, no audit hash (that row records writes; none happened),
            # no write tick. The version is 0 so nothing can mistake it for one.
            await _refuse_as_commit(w, ch)
            return _set_dry_run_answer(w, conflict_result, peers_out, duplicate_of_id)

        await _store_label_state(w)
        try:
            conflict_result = await settled(w, _set_dual_write(w, ch, _cfg, conflict_result))
            break
        except VerdictStale:
            # Writes that are each other's peers commit one at a time; past the
            # deadline the namespace is busier than its admissions can follow.
            if time.monotonic() >= deadline:
                raise ContendedBeforeCommitError(
                    f"commits to {input.namespace!r} kept changing this write's verdict"
                ) from None
            _set_build_memory_row(w)  # the next verdict stamps a fresh row
    if conflict_result.verdict == "clear":
        peers_out = []  # a conflict the mark found no live peer for: none to resolve
    elif conflict_result.verdict == "conflict":
        # As it landed: a refused substitution answers with the peers left live.
        peers_out = set_peers(conflict_result)

    return await finished(
        w,
        finish_followups(
            _set_after_write(w, ch, _cfg, conflict_result, duplicate_of_id, peers_out),
            name="memory.set.after_write",
        ),
    )


def _stamp_lifecycle(
    memory_row: dict[str, Any], conflict_result: Any, input: MemorySetInput
) -> str:
    """The row's lifecycle status before either insert; returns `duplicate_of`.
    A duplicate verdict (the canonical already holds the fact) wins over
    `proposed` (a fact on trial). The plain insert checks no peer and passes no
    verdict: its proposal waits for review like any other."""
    if conflict_result is not None and conflict_result.verdict == "duplicate":
        dup = conflict_result.duplicate_of_id or ""
        memory_row["status"], memory_row["duplicate_of"] = "duplicate", dup
        return dup
    if input.proposed:
        memory_row["status"] = "proposed"
        memory_row["requires_review"] = 1
    return ""


async def _refuse_proposal_over_fact(w: _SetWrite, *, review: str = "") -> None:
    """A proposal may not land on a key that holds an established fact: under any identity
    of the namespace, or in a version of the key under either name that the request is
    served (`w.pair`) — same-key supersession would retire that fact in favour of an
    untested one. A version the request is not served refuses nothing, under either name
    (`key_holds_established_fact` reads both names through the label scope): under the
    other name the proposal leaves it live (`_supersede_other_name`), and under the name
    it lands in it is written over, as by any write. `review`: the namespace's review rule
    made the write a proposal, and the refusal names the correction."""
    import server.memory.store as memory_repo

    input, pair = w.input, w.pair
    held = pair is not None and any(map(review_policy.holds_fact, pair.admitted(pair.live)))
    if not held:
        held = await memory_repo.key_holds_established_fact(
            input.org, input.namespace, input.memory_key
        )
    if held:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "KEY_HOLDS_FACT",
                "message": review_policy.over_fact(review)
                if review
                else (
                    f"{input.memory_key!r} already holds an accepted fact in "
                    f"{input.namespace}; a proposal would retire it. Propose "
                    "under a new key, or revise the fact without `proposed`; under a "
                    "required regression suite the direct write needs passing results "
                    "first."
                ),
            },
        )
