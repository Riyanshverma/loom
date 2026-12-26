"""Removal requests: a participant with read access asks a namespace's admins to take a
meeting transcript, a chat, issue, change request or email thread, a page that names who
wrote its blocks, or a discussion decision out of Loom, or their own words in it, and reads
what was done (docs/architecture/knowledge-reports.md, "Removal requests").

A removal request is a knowledge report of kind `remove`. It is filed by
`knowledge.reports.request_removal` (viewer), never by `knowledge.reports.submit`, and it
is resolved by what an admin did (`resolution_action`), never by a revision:

- `excluded`: the item is out of Loom's reads (a restorable exclusion).
- `deleted_for_good`, `rule_added`: the item's privacy removal record. The request reads
  `taken` until the record is `removed` or `purged`; `after_removals`, which
  `document_removals` calls as records change, resolves it then.
- `speaker_erasure`: a speaker erasure. The request reads `taken` until the erasure
  finishes: its saga completed and no document of it waits on a legal hold (`after_saga`,
  from the saga, and `after_waits_done`, from the release of a hold's waits). It then
  resolves with its note replaced. A saga abandoned for good hands its requests back to
  their assignees (`after_abandoned`, and `settle_taken` for a request taken as it was
  abandoned).
- `declined`: dismissed with a reason the requester reads.

The requester never reads a hold. The stored action also holds what the server sets and
never serves: the `address` of the item a document action took out, and `saga` on a
speaker erasure's action once its saga completed with documents left waiting.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any, Literal

from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.erasure.app import hold_waits
from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX
from server.knowledge.api.models_reports import (
    KnowledgeReportsRequestRemovalInput,
    KnowledgeReportsRequestRemovalOutput,
    KnowledgeReportsUpdateInput,
    ResolutionActionWire,
)
from server.knowledge.app import document_removals, document_state, record_writes, reports
from server.knowledge.domain import reports as rules
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import json_object
from server.knowledge.store import reports as reports_store
from server.memory.domain.lineage import DISCUSSION_ORIGINS
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The document actions a removal record settles.
_RECORD_KINDS = ("rule_added", "deleted_for_good")
_GONE = ("removed", "purged")
# Where a speaker erasure stands for the requests it answers: its saga is still running,
# failed and waits for the recovery worker to resume it, was abandoned for good, completed
# with documents waiting on a legal hold, or finished.
type ErasureProgress = Literal["running", "failed", "abandoned", "held", "done"]


def _not_recorded() -> rules.ReportRefused:
    """One refusal for every document action Loom has not done, so the answer never says
    why: a live item, no privacy record, or a decision that cites no document."""
    return rules.ReportRefused(
        "Loom has not removed or excluded this item; do that first, then resolve.",
        reason="removal_not_recorded",
    )


def _not_discussion() -> ValidationError:
    return ValidationError(
        "only a meeting transcript, a chat, issue, change request or email thread, a page"
        " that names who wrote its blocks, or a decision from a meeting or thread can be"
        " asked to be removed",
        reason="not_discussion",
    )


# ---- Filing ----


async def handle_knowledge_reports_request_removal(
    input: KnowledgeReportsRequestRemovalInput,
) -> KnowledgeReportsRequestRemovalOutput:
    """File a removal request, or return the one the same person already filed about the
    same item asking the same, in the state it is in now; a dismissed (declined) one opens
    again with the new note. The target is read as the caller reads it: one they cannot
    read answers as not found, as an absent one does."""
    await reports.require_fleet(rules.REMOVAL_REQUEST_MIGRATION)
    started_s = int(time.time())
    person = await record_writes.person(input.org)
    if not person and settings.auth_actually_required():
        raise AuthInsufficientError("the token names no person; a removal request needs one")
    row = {
        **reports.blank_version(input.org, input.namespace, person or "-"),
        "kind": "remove",
        "remove_what": input.remove_what,
        "problem": input.note.strip(),
        **await _removal_target(input),
    }
    report_id = row["report_id"] = _removal_report_id(row)
    existing = await reports_store.latest(input.org, input.namespace, report_id)
    if existing is not None and existing["state"] != "dismissed":
        return KnowledgeReportsRequestRemovalOutput(report_id=report_id, state=existing["state"])

    async def change() -> KnowledgeReportsRequestRemovalOutput:
        # Under the Postgres authority a new request meets another filing of it as the
        # insert's conflict, and a reopen a head changed since its read: both read again.
        async with reports.turn(input.org, input.namespace, report_id) as held:
            if not held:
                raise reports.busy()
            head = await reports_store.latest(input.org, input.namespace, report_id)
            if head is not None and head["state"] != "dismissed":
                return KnowledgeReportsRequestRemovalOutput(
                    report_id=report_id, state=head["state"]
                )
            version = row if head is None else _reopened(head, row)
            people = {version["reporter"], version["user_id"]}
            await reports.write_version(version, version["reporter"], started_s, people, read=head)
        return KnowledgeReportsRequestRemovalOutput(report_id=report_id, state="open")

    return await reports.rereading(change, reports.refuse_busy)


def request_audit_subject(
    input: KnowledgeReportsRequestRemovalInput, response: Any
) -> dict[str, Any]:
    """What a request's audit row records: the report id and what is asked. The note and
    the target's address stay in the report, which an erasure reaches, and out of the
    audit log, which outlives it."""
    report_id = response.get("report_id") if isinstance(response, Mapping) else response.report_id
    return {
        "report_id": str(report_id or ""),
        "remove_what": input.remove_what,
        "target_kind": "document" if input.target.source_uri else "memory",
    }


def _removal_report_id(row: dict[str, Any]) -> str:
    """The same person asking to remove the same thing from the same item gets the same
    id, whatever note they add: the note is not hashed, unlike a problem report's text. A
    document is its resolved address, so a link and the address file one request; a
    memory is its row, named by its identity tuple."""
    basis = [
        row["org"],
        row["namespace"],
        row["reporter"],
        "remove",
        row["target_kind"],
        row["target_key"],
        row["remove_what"],
    ]
    if row["target_kind"] == "memory":
        basis += [row["agent"], row["user_id"], row["session_id"]]
    return hashlib.sha256(json.dumps(basis).encode()).hexdigest()[:32]


def _reopened(existing: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """A declined request asked again: its next version back in the queue, with no
    assignee, action or reason, and the new note and target read."""
    targets = ("target_version", "target_sha256", "target_copy", "problem")
    return {
        **existing,
        **{k: row[k] for k in targets},
        "version": int(existing["version"]) + 1,
        "state": "open",
        "assignee": "",
        "resolution_action": "",
        "reason": "",
        "reason_by": "",
        "updated_at": naive_utc_now(),
    }


async def _removal_target(input: KnowledgeReportsRequestRemovalInput) -> dict[str, Any]:
    """The target columns of a request, read as the caller reads the item: a document by
    its address or a Slack or Drive link to it (`sources.document_address`), read in the
    namespace's own copy as `knowledge.get` reads it; a decision by its memory id, read
    in the namespace as `memory.get_by_id` reads it. NotFoundError for an item the caller
    cannot read or that is gone, with one message whatever the reason; `not_discussion`
    for a document that is no meeting, chat or page that names who wrote its blocks
    (`rules.removal_item`), and for a memory that is no decision from a meeting or chat."""
    org, namespace = input.org, input.namespace
    if input.target.source_uri:
        from server.knowledge.app import sources
        from server.knowledge.app.document_reads import document_copy

        value = input.target.source_uri.strip()
        missing = NotFoundError(f"document {value[:200]!r} was not found")
        address = await sources.document_address(org, namespace, value)
        read = await document_copy(org, namespace, address, "", publish=False) if address else None
        if address is None or read is None:
            raise missing
        doc, copy = read
        if not rules.removal_item(json_object(doc.metadata)):
            raise _not_discussion()
        return {
            "target_kind": "document",
            "target_key": address,
            "target_version": doc.revision,
            "target_sha256": doc.content_sha256,
            "target_copy": copy,
        }
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app.handlers import handle_memory_get_by_id

    memory_id = input.target.memory_id.strip()
    # In the request's namespace: a namespace restored from it holds the same ids.
    got = await handle_memory_get_by_id(
        MemoryGetByIdInput(org=org, memory_id=memory_id), in_namespace=namespace
    )
    if not got.found:
        raise NotFoundError(f"memory {memory_id[:64]!r} was not found")
    if got.memory_type != "decision" or got.origin not in DISCUSSION_ORIGINS:
        raise _not_discussion()
    return {
        "agent": got.agent,
        "user_id": got.user_id,
        "session_id": got.session_id,
        "target_kind": "memory",
        "target_key": got.memory_key,
        "target_version": int(got.version or 0),
        "target_sha256": got.content_sha256,
    }


async def admin_fields(row: dict[str, Any]) -> tuple[str, str]:
    """What a removal request shows the namespace's admins: the reporter's verified email
    and, for a decision, the address of the meeting or thread it cites; '' for either
    when there is none. An email the directory cannot read now is '', noted as degraded."""

    async def email() -> str:
        from server.auth.aliases import verified_spellings

        try:
            spellings = await verified_spellings(row["org"], row["reporter"])
        except Exception as e:  # noqa: BLE001 — an unread directory leaves the email out of a read
            degradations.partial("knowledge", "requester_email_unread", e)
            return ""
        return next((s for s in spellings if "@" in s), "")

    return await asyncio.gather(email(), _cited_document(row))


async def _cited_document(row: dict[str, Any]) -> str:
    """The meeting or thread a decision target cites in its own namespace; '' for a
    document target and for a decision that cites none."""
    if row["target_kind"] != "memory":
        return ""
    from server.memory.app import speaker_decisions

    key = (row["namespace"], row["agent"], row["user_id"], row["session_id"], row["target_key"])
    return (await speaker_decisions.cited_documents(row["org"], [key])).get(key, "")


# ---- Resolving (`knowledge.reports.update`) ----


def check_update(input: KnowledgeReportsUpdateInput) -> None:
    """What an update of a removal request may carry, before anything is read: no
    reference or revision, no evidence request, and `resolution_action` with a resolve or
    a dismiss, in a pairing `check_resolution_action` accepts."""
    if input.action == "request_evidence":
        raise rules.removal_takes_no_evidence()
    if (
        input.resolution_kind
        or input.resolution_key
        or input.resolution_agent
        or input.resolution_revision
    ):
        raise rules.ReportRefused(
            "a removal request takes resolution_action, not a reference",
            reason="reference_misplaced",
        )
    ra = input.resolution_action
    if ra is None:
        if input.action in ("resolve", "dismiss"):
            raise rules.ReportRefused(
                "resolve or decline a removal request with resolution_action",
                reason="resolution_action_missing",
            )
        return
    rules.check_resolution_action(
        input.action, resolution_kind=ra.kind, ref=ra.ref, reason=ra.reason
    )


async def resolved_columns(
    row: dict[str, Any], ra: ResolutionActionWire, maintainer: str
) -> dict[str, Any]:
    """The columns a resolution action writes once Loom's state is read: the action, and
    `taken` with the caller as assignee while what was done has not finished (a running
    or held erasure, a removal record not yet `removed`). A held erasure's action records
    that its saga completed. A speaker erasure that finished also replaces the note,
    which may quote the person; one that failed or was abandoned is refused."""
    ref = ra.ref.strip()
    if ra.kind == "declined":
        return {
            "resolution_action": rules.resolution_action_text("declined", "", ra.reason.strip())
        }
    if ra.kind == "speaker_erasure":
        progress = await erasure_progress(row["org"], row["namespace"], ref)
        if progress in ("failed", "abandoned"):
            raise rules.ReportRefused(
                "this erasure did not finish; resume it, or start one with report_id",
                reason="speaker_erasure_failed",
            )
        state: Literal["resolved", "taken"] = "resolved" if progress == "done" else "taken"
        text = rules.resolution_action_text(ra.kind, ref, "", saga_completed=progress == "held")
    else:
        state, address, item = await document_removal_state(row["org"], row, ra.kind)
        text = rules.resolution_action_text(ra.kind, ref, "", address, item=item)
    columns: dict[str, Any] = {"state": state, "resolution_action": text}
    if state == "taken":
        columns["assignee"] = maintainer
    elif ra.kind == "speaker_erasure":
        columns["problem"] = rules.NOTE_REMOVED
    return columns


async def erasure_progress(org: str, namespace: str, erasure_id: str) -> ErasureProgress:
    """Where the speaker erasure `erasure_id` stands for a request in `namespace`. The
    erasure is read as the caller reads `erasure.status`: one refusal for an id that is
    unknown, another org's, not a speaker erasure, not readable to the caller, or whose
    scope lacks the namespace, so the answer never says whether an id exists elsewhere.
    A failed saga is `abandoned` once the recovery worker gave up on it."""
    from server.erasure.app import handlers as erasure_handlers

    st = await erasure_handlers.speaker_status_as_caller(erasure_id)
    if st is None or st.org != org or namespace not in _summary_namespaces(st.scope_value):
        raise rules.ReportRefused(
            "no speaker erasure with this id covers this namespace",
            reason="speaker_erasure_unknown",
        )
    if st.status == "failed":
        abandoned = (st.failure_reason or "").startswith(ABANDONED_REASON_PREFIX)
        return "abandoned" if abandoned else "failed"
    if st.status != "completed":
        return "running"
    return "held" if await hold_waits.erasures_waiting(org, [erasure_id]) else "done"


def _summary_namespaces(scope_value: str | None) -> list[str]:
    """The namespaces a speaker saga's summary names (`speaker_summary`)."""
    try:
        names = json.loads(scope_value or "{}").get("namespaces")
    except (ValueError, AttributeError):
        return []
    return [str(n) for n in names] if isinstance(names, list) else []


async def document_removal_state(
    org: str, row: dict[str, Any], kind: str
) -> tuple[Literal["resolved", "taken"], str, rules.RemovalItem | Literal[""]]:
    """(state, address, item) of a document action on a request: the item the action
    took out (the target, or a decision's cited document), whether Loom has done it, and
    what the item is (`rules.removal_item`) as its newest stored row says, which still
    names it once it is purged ('' when it already is). `excluded` resolves once no live
    head is at the address. `deleted_for_good` and `rule_added` read the item's privacy
    removal record: `removed` or `purged` resolves, `candidate` (a rule change's pending
    hour) and `deferred` (a legal hold) leave it `taken`. Anything else is refused
    `removal_not_recorded`."""
    namespace = row["namespace"]
    address = row["target_key"] if row["target_kind"] == "document" else await _cited_document(row)
    if not address:
        raise _not_recorded()
    head = (await document_state.head_facts(org, namespace, [address])).get(address)
    item = rules.removal_item(head.metadata) if head is not None else ""
    if kind == "excluded":
        if head is not None and not head.deleted:
            raise _not_recorded()
        return "resolved", address, item
    record = await document_removals.removal_of(org, namespace, address)
    if record is None:
        raise _not_recorded()
    return ("resolved" if record.state in _GONE else "taken"), address, item


async def settle_taken(
    org: str, namespace: str, report_id: str, kind: str, ref: str
) -> dict[str, Any] | None:
    """Read again what a `taken` version waits on, once it is written: the erasure or the
    removal record may have finished between the update's read and its write, and its
    finisher found nothing taken then. A held erasure's completion is recorded on the
    request, as `after_saga` records it, and the waits read again, as it reads them; an
    abandoned erasure hands the request back, as `after_abandoned` does. A saga still
    running, or failed and resumed later, settles it itself. Answers the last version
    written, None for none."""
    if kind != "speaker_erasure":
        return await settle_removal(org, namespace, report_id)
    try:
        progress = await erasure_progress(org, namespace, ref)
    except rules.ReportRefused:
        return None
    if progress == "abandoned":
        return await _hand_back(org, namespace, report_id, ref)
    if progress in ("running", "failed"):
        return None
    if progress == "done":
        return await finish(org, namespace, report_id, ref)
    marked = await mark_completed(org, namespace, report_id, ref)
    if await hold_waits.erasures_waiting(org, [ref]):
        return marked
    return await finish(org, namespace, report_id, ref) or marked


# ---- Finishing ----


async def _write_next_version(
    row: dict[str, Any], changes: dict[str, Any], started_s: int
) -> dict[str, Any]:
    """Write the report's next version with `changes`, as its assignee, the admin whose
    action it finishes."""
    writer = row["assignee"] or "-"
    next_row = {
        **row,
        **changes,
        "version": int(row["version"]) + 1,
        "updated_at": naive_utc_now(),
    }
    people = {*reports.people_named(row), *reports.people_named(next_row), writer}
    await reports.write_version(next_row, writer, started_s, people, read=row)
    return next_row


def _taken_for(row: dict[str, Any] | None, kinds: Collection[str]) -> dict[str, str] | None:
    """The stored action of a removal request held `taken` for one of `kinds`; None for
    any other report."""
    if row is None or row["kind"] != "remove" or row["state"] != "taken":
        return None
    action = rules.parse_resolution_action(row["resolution_action"])
    return action if action is not None and action["kind"] in kinds else None


async def _rewrite_taken_by(
    org: str,
    namespace: str,
    report_id: str,
    erasure_id: str,
    changes: Callable[[dict[str, str]], dict[str, Any] | None],
    *,
    started_s: int | None = None,
) -> dict[str, Any] | None:
    """Write the request's next version with `changes(action)` if it is still taken by
    the speaker erasure `erasure_id`, under its claim (`reports.turn`). Answers the version
    written, None when nothing was (another erasure took it over, an admin changed it,
    `changes` answered None, or another change holds its claim or kept moving its head).
    `started_s`: when the caller read what `changes` writes back, if before this call."""
    if started_s is None:
        started_s = int(time.time())

    async def change() -> dict[str, Any] | None:
        async with reports.turn(org, namespace, report_id) as held:
            if not held:
                log.warning("removal request %s not changed: another change holds it", report_id)
                return None
            row = await reports_store.latest(org, namespace, report_id)
            action = _taken_for(row, ("speaker_erasure",))
            if row is None or action is None or action["ref"] != erasure_id:
                return None
            update = changes(action)
            return None if update is None else await _write_next_version(row, update, started_s)

    def kept_moving() -> None:
        log.warning("removal request %s not changed: its head kept moving", report_id)

    return await reports.rereading(change, kept_moving)


async def finish(
    org: str, namespace: str, report_id: str, erasure_id: str
) -> dict[str, Any] | None:
    """Resolve the request if it is still taken by the speaker erasure `erasure_id`, its
    note replaced by `NOTE_REMOVED`; the reporter stays."""
    resolved = {"state": "resolved", "problem": rules.NOTE_REMOVED}
    return await _rewrite_taken_by(org, namespace, report_id, erasure_id, lambda _: resolved)


async def mark_completed(
    org: str, namespace: str, report_id: str, erasure_id: str
) -> dict[str, Any] | None:
    """Record on a request still taken by the speaker erasure `erasure_id` that its saga
    completed, which the release of the erasure's last wait reads (`after_waits_done`).
    None as well when the request already records it."""
    completed = rules.resolution_action_text("speaker_erasure", erasure_id, "", saga_completed=True)
    return await _rewrite_taken_by(
        org,
        namespace,
        report_id,
        erasure_id,
        lambda action: None if action["saga"] else {"resolution_action": completed},
    )


async def _hand_back(
    org: str, namespace: str, report_id: str, erasure_id: str
) -> dict[str, Any] | None:
    """Put a request still taken by the speaker erasure `erasure_id` back to its assignee
    with no action."""
    return await _rewrite_taken_by(
        org, namespace, report_id, erasure_id, lambda _: {"resolution_action": ""}
    )


type _RequestWrite = Callable[[str, str, str, str], Awaitable[dict[str, Any] | None]]


async def _each_taken_by(org: str, erasure_id: str, write: _RequestWrite) -> int:
    """Call `write` on each removal request taken by the speaker erasure `erasure_id`, a
    page at a time: a page goes on after the last request of the one before, so a request
    `write` leaves taken is read once. A write that fails (a write fence or a report lock
    not taken in time, a user erasure running) is logged and the next request still
    written, since the erasure's hooks do not run again. Answers how many versions it
    wrote."""
    written, after = 0, ("", "")
    while True:
        page = await reports_store.taken_by_erasure(org, erasure_id, after=after)
        for namespace, report_id in page:
            try:
                version = await write(org, namespace, report_id, erasure_id)
            except Exception as e:  # noqa: BLE001 — one request's failure leaves the others
                log.warning(
                    "removal request %s not changed for erasure %s: %s",
                    report_id,
                    erasure_id,
                    type(e).__name__,
                )
                continue
            if version is not None:
                written += 1
        if len(page) < reports_store.TAKEN_PAGE:
            return written
        after = page[-1]


async def finish_by_erasure(org: str, erasure_id: str) -> int:
    """Finish every removal request taken by the speaker erasure `erasure_id`: the ones
    its request named and any an admin resolved with it. Answers how many resolved."""
    return await _each_taken_by(org, erasure_id, finish)


# A saga's completion and a release of its waits each write before they read what the
# other wrote, and both read with sequential consistency: the saga writes its completed
# row and the completion marks, then reads the waits; a release writes the waits done,
# then reads the marks and the waits. Whichever reads second sees the other's write and
# finishes the requests. The completion is read from the requests, not from the erasure's
# ledger row, whose TTL drops it while a hold may still keep a document.


async def after_saga(org: str, erasure_id: str) -> None:
    """A completed speaker saga, its completed row written: the requests taken for it
    resolve once no document of it waits on a legal hold. While some wait, each records
    that the saga completed (`mark_completed`), and the release of the last wait
    resolves them (`after_waits_done`)."""
    if not await reports_store.taken_by_erasure(org, erasure_id, limit=1):
        return
    if await hold_waits.erasures_waiting(org, [erasure_id]):
        await _each_taken_by(org, erasure_id, mark_completed)
        # A release that marked the last wait done before these marks found none of them.
        if await hold_waits.erasures_waiting(org, [erasure_id]):
            return
    await finish_by_erasure(org, erasure_id)


async def after_waits_done(org: str, erasure_ids: Sequence[str]) -> None:
    """The release hook of speaker erasures: each erasure of `erasure_ids` with a request
    that records its saga completed, and no document left waiting, resolves the requests
    taken for it. A release can free the last wait of a saga still running its later
    steps: none of its requests records a completion, and `after_saga` finishes them.
    Safe to call again: a resolved request is no longer taken."""
    completed = await reports_store.completed_taking(org, list(erasure_ids))
    if not completed:
        return
    waiting = await hold_waits.erasures_waiting(org, sorted(completed))
    for erasure_id in sorted(completed - waiting):
        await finish_by_erasure(org, erasure_id)


async def after_abandoned(org: str, erasure_id: str) -> int:
    """A speaker saga abandoned for good: each request taken for it goes back to its
    assignee with no action, as a cancelled rule change's does (`settle_removal`), so the
    requester reads no outcome and the admin acts on it again. Answers how many went
    back."""
    return await _each_taken_by(org, erasure_id, _hand_back)


async def after_removals(org: str, namespace: str, removals: Sequence[Removal]) -> int:
    """The finish hook of a document action: the requests taken until one of these
    privacy records' items is removed settle (`settle_removal`). No read without a privacy
    record. Answers the versions written."""
    addresses = sorted({r.source_uri for r in removals if r.kind == "privacy" and r.source_uri})
    if not addresses:
        return 0
    written, after = 0, ""
    while True:
        page = await reports_store.taken_by_document(org, namespace, addresses, after=after)
        for report_id in page:
            if await settle_removal(org, namespace, report_id) is not None:
                written += 1
        if len(page) < reports_store.TAKEN_PAGE:
            return written
        after = page[-1]


async def settle_removal(org: str, namespace: str, report_id: str) -> dict[str, Any] | None:
    """A request taken for `rule_added` or `deleted_for_good` against its item's removal
    record now: `removed` or `purged` resolves it; no privacy record (the rule change was
    cancelled, or its sweep left the item) puts it back to its assignee with no action,
    so the requester reads no outcome; `candidate` and `deferred` leave it. Answers the
    version written, None for none (also when another change holds the claim or kept
    moving the head: the record's next transition or the admin's next resolve settles
    it)."""
    started_s = int(time.time())

    async def change() -> dict[str, Any] | None:
        async with reports.turn(org, namespace, report_id) as held:
            if not held:
                return None
            row = await reports_store.latest(org, namespace, report_id)
            action = _taken_for(row, _RECORD_KINDS)
            if row is None or action is None:
                return None
            record = await document_removals.removal_of(org, namespace, action["address"])
            if record is None:
                return await _write_next_version(row, {"resolution_action": ""}, started_s)
            if record.state not in _GONE:
                return None
            return await _write_next_version(row, {"state": "resolved"}, started_s)

    return await reports.rereading(change, lambda: None)


# ---- A speaker erasure started from a request (`erasure.request` with `report_id`) ----


async def report_for_erasure(
    org: str, namespaces: Collection[str], report_id: str
) -> dict[str, Any]:
    """The removal request a speaker erasure answers: kind `remove`, in one of the
    scope's namespaces, open, needing evidence or taken by anyone (the erasure's caller
    administers every scope namespace, and any admin may take a report). Refused
    `report_not_open` otherwise. Written only once every replica stores the action."""
    await reports.require_fleet(rules.REMOVAL_REQUEST_MIGRATION)
    row = await reports_store.latest_in(org, sorted(namespaces), report_id)
    if row is None or row["kind"] != "remove" or row["state"] not in rules.OPEN_STATES:
        raise ValidationError(
            "the removal request is not open in these namespaces; reopen a resolved or"
            " dismissed one first",
            reason="report_not_open",
        )
    return row


async def take_for_erasure(report: dict[str, Any], erasure_id: str) -> None:
    """Take the request for the erasure `erasure_id` before the saga is registered:
    `taken` by the caller, its action naming the erasure, so a request another erasure
    took is taken over and the newer erasure resolves it."""
    org, namespace, report_id = report["org"], report["namespace"], report["report_id"]
    started_s = int(time.time())
    assignee = await record_writes.person(org) or "-"
    async with reports.turn(org, namespace, report_id) as held:
        if not held:
            raise reports.busy()
        # Read after started_s: a user erasure clears names in place, keeping the version,
        # so only a head read since then carries its clear forward.
        row = await reports_store.latest(org, namespace, report_id)
        if row is None or int(row["version"]) != int(report["version"]):
            raise reports.busy()
        next_row = {
            **row,
            "state": "taken",
            "assignee": assignee,
            "resolution_action": rules.resolution_action_text("speaker_erasure", erasure_id, ""),
            "version": int(row["version"]) + 1,
            "updated_at": naive_utc_now(),
        }
        try:
            await reports.write_version(
                next_row, assignee, started_s, {*reports.people_named(row), assignee}, read=row
            )
        except reports.HeadMoved:
            raise reports.busy() from None


async def release_for_erasure(report: dict[str, Any], erasure_id: str, started_s: int) -> None:
    """Hand back a request taken for an erasure whose registration failed: its state,
    assignee and action as `report_for_erasure` read them, after `started_s`. The write
    waits for the user erasures run since then, so it stores no name one of them cleared.
    Best effort: the registration's own error is what the caller reads."""
    as_read = {k: report[k] for k in ("state", "assignee", "resolution_action")}
    try:
        await _rewrite_taken_by(
            report["org"],
            report["namespace"],
            report["report_id"],
            erasure_id,
            lambda _: as_read,
            started_s=started_s,
        )
    except Exception as e:  # noqa: BLE001 — the registration's error must reach its caller
        log.warning("removal request %s not handed back: %s", report["report_id"], type(e).__name__)
