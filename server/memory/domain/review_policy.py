"""A namespace's review rules and which writes they cover.

Each storage authority checks new shared content against the rule for the requesting
writer. The commit function reads the namespace settings and checks the caller's role
before its commit section (`server/memory/store/review_gate.py`).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, NamedTuple, TypeGuard

from server.core.errors import AuthInsufficientError, OverloadedError
from server.core.naming import is_shadow
from server.memory.domain import trust
from server.memory.domain.proposal_review import (
    other_name,
    permitted,
    row_field,
    row_identity,
    rule_scope,
    served_sha256,
)
from server.memory.domain.temporal_sql import SERVED_STATUSES

OFF = "off"
INDEPENDENT = "independent"
WRITER_PROPOSALS = "required"
MEMBER_REQUIRED = (
    "Writers submit shared memories for review here. Propose a new fact with "
    "memory.set or ask an admin to review a correction."
)
MEMBER_ADVISORY = (
    "review_required: Your memory is a proposal. An admin must accept it "
    "before it appears in team recall."
)
MEMBER_OVER_FACT = (
    "This key already holds a shared fact. Submit a correction with "
    "knowledge.corrections.open for an admin to review."
)
# The migration that adds `loom.namespaces.review_policy`: the rule is turned on only
# once every live replica runs it, since an older build stores what the rule refuses.
REVIEW_POLICY_MIGRATION = 188

# (org, namespace) -> the stored rule of the namespace, '' for a namespace with no row.
Rules = Mapping[tuple[str, str], str]


class NamespaceRules(NamedTuple):
    """The stored rules of a namespace, each empty for a namespace with no row."""

    review: str = ""
    protection: str = ""
    writer_proposals: str = ""


# (org, namespace) -> what one read of the namespace's row answers for all three rules.
ReadRules = Mapping[tuple[str, str], NamespaceRules]

RULE_UNREAD = "the namespace's rules could not be read; nothing was written"
# The reason of a `conflicts.bulk_accept` item whose rule could not be read. The call
# answers its other items, so the item carries the 503's text and what to do about it.
ITEM_RULE_UNREAD = f"{RULE_UNREAD}. Send the item again."
REVIEW_REQUIRED = (
    "This namespace requires independent review: a service account or a pipeline cannot "
    "change shared memory here. Prepare a correction for an admin to accept, or have a "
    "person make the change."
)
# The refusal of a write derived from other namespaces that would be held for review: it
# is stored apart from the namespace, where none of its reviewers may read it.
HELD_APART = (
    "This write is derived from namespaces the reviewers of this namespace may not read, so "
    "it cannot be held as a proposal for them: send it without proposed, into a namespace "
    "whose review rule does not hold it."
)
# The refusal of a guide save by a writer who is not a person.
GUIDE_ADMIN_REQUIRED = "Only an admin signed in directly can edit or restore this guide."
GUIDE_REVIEW_REQUIRED = "This namespace requires independent review: a person saves the guide."

# What `memory.set` answers a covered write it stores as a proposal: a line of
# `advisories` that begins with its code and a colon, so a client can match it.
SET_ADVISORY = (
    "review_required: This namespace requires independent review: the write is stored as a "
    "proposal and is served after an admin accepts it."
)
# The 409 `KEY_HOLDS_FACT` of a covered `memory.set` over a key that holds a fact.
SET_OVER_FACT = (
    "The key holds an accepted fact and this namespace requires independent review. "
    "Prepare a correction (`knowledge.corrections.open`) for an admin to accept."
)

_known: ContextVar[dict[tuple[str, str], NamespaceRules] | None] = ContextVar(
    "review_policy_known", default=None
)
_restoring: ContextVar[bool] = ContextVar("review_policy_restoring", default=False)
_judging: ContextVar[bool] = ContextVar("review_policy_judging", default=False)
_must_publish: ContextVar[bool] = ContextVar("review_policy_must_publish", default=False)


def stored(word: str) -> str:
    """The column value of a wire word: `off` is stored as ''."""
    return "" if word == OFF else word


def served(raw: Any) -> str:
    """The wire word of a stored value: `off` for '', else the stored word."""
    return str(raw or "") or OFF


def rule_on(raw: Any) -> bool:
    """Whether a stored value turns the rule on: every value but ''."""
    return str(raw or "") != ""


def is_person(actor: str) -> bool:
    """Whether a writer (`server.memory.app.provenance.writer_actor`) is a person. A
    service account, a pipeline, a command and a write with no identity are not."""
    return actor.startswith(trust.HUMAN_PREFIX)


def is_served(row: Any) -> bool:
    """Whether keyed reads serve the row: undeleted, `active` or `conflicted`."""
    return (
        row is not None
        and row_field(row, "status") in SERVED_STATUSES
        and row_field(row, "tombstoned_at") is None
    )


def shared_scope(row: Any) -> bool:
    """Whether the row is in the scope the whole namespace reads: no user, no session."""
    return (
        str(row_field(row, "user_id") or "-") == "-"
        and str(row_field(row, "session_id") or "-") == "-"
    )


def candidate(row: Any) -> bool:
    """Whether the rule judges the row: one the whole namespace is served."""
    return shared_scope(row) and is_served(row)


def applies(user_id: str, session_id: str) -> bool:
    """Whether this write needs the namespace's review rules."""
    return user_id == "-" and session_id == "-" and not restoring_now()


@contextmanager
def known(rules: ReadRules | None = None) -> Iterator[None]:
    """One pass of an operation, which reads a namespace's rules once: the ones it already
    read (`rules`) and the ones a step of it reads (`keep`) are handed to the commit check of
    its writes."""
    token = _known.set({**known_rules(), **(rules or {})})
    try:
        yield
    finally:
        _known.reset(token)


def keep(rules: ReadRules) -> None:
    """Hold rules just read until the pass ends (`known`); outside one, nothing holds them."""
    held = _known.get()
    if held is not None:
        held.update(rules)


def known_rules() -> ReadRules:
    return _known.get() or {}


@contextmanager
def restoring() -> Iterator[None]:
    """The restore permit: the rows written inside were served where they came from."""
    token = _restoring.set(True)
    try:
        yield
    finally:
        _restoring.reset(token)


def restoring_now() -> bool:
    return _restoring.get()


@contextmanager
def judging() -> Iterator[None]:
    """The judging permit: a dry run inside is judged as the write of the person who
    will accept it. A correction plan's dry run enters it; a write that stores a row
    ignores it."""
    token = _judging.set(True)
    try:
        yield
    finally:
        _judging.reset(token)


def judging_now() -> bool:
    return _judging.get()


@contextmanager
def require_publication() -> Iterator[None]:
    """Leave publication to the commit check. A move retires its source and a
    correction records its item as applied. Neither may do that for a proposal
    still waiting for review."""
    token = _must_publish.set(True)
    try:
        yield
    finally:
        _must_publish.reset(token)


def decides(user_id: str, session_id: str, *, dry_run: bool) -> bool:
    """Whether the rule decides what a `memory.set` stores: a covered write
    (`applies`) except a dry run of a correction plan and a write whose caller
    requires publication."""
    if _must_publish.get() or (dry_run and judging_now()):
        return False
    return applies(user_id, session_id)


def holds_fact(row: Any) -> bool:
    """A live row its key holds as an accepted fact (`reads.keys_holding_facts`): one it
    serves, or one marked a duplicate of another row, which serves nothing."""
    return is_served(row) or (
        row is not None
        and row_field(row, "status") == "duplicate"
        and row_field(row, "tombstoned_at") is None
    )


def set_advisory(rule: str) -> str:
    return MEMBER_ADVISORY if rule == WRITER_PROPOSALS else SET_ADVISORY


def over_fact(rule: str) -> str:
    return MEMBER_OVER_FACT if rule == WRITER_PROPOSALS else SET_OVER_FACT


def proposes(rule: Any, existing: Any, restated: bool) -> bool:
    """Whether a covered `memory.set` is stored as a proposal under the stored `rule`:
    every write but a restatement of the fact its key holds under this identity, which
    adds no content and which a proposal could not land on. A restatement of a pending
    proposal stays a proposal."""
    return rule_on(rule) and not (restated and holds_fact(existing))


def compared(row: Any, rules: Rules) -> bool:
    """Whether `enforce_policy` compares `row` with its target's head too: a covered row
    stored in a derived shadow, whose text the target may serve already."""
    return (
        is_shadow(str(row_field(row, "namespace")))
        and candidate(row)
        and rule_on(rules.get(rule_scope(row)))
    )


def enforce_policy(
    rows: Sequence[Mapping[str, Any]], current: Mapping[Any, Any], *, writer: str, rules: Rules
) -> None:
    """Refuse new served content from a writer subject to either review rule. `current`
    holds the heads read for the rows' identity keys and for the target's keys of
    `compared` ones. A rewrite that keeps what its key serves passes (a pin, a
    usage counter, an expiry, a lock, a `conflicted` mark), and so does a row of a derived
    shadow that says what the target serves, as does a row that serves
    nothing (a supersession, a deletion, a proposal) and a write the review handler
    granted its exact permit. A candidate whose namespace `rules` does not name
    refuses with 503: an unread rule stores nothing."""
    if restoring_now():
        return
    heads = {row_identity(head): head for head in current.values() if head is not None}
    for row in rows:
        if not candidate(row):
            continue
        scope = rule_scope(row)
        if scope not in rules:
            raise OverloadedError(RULE_UNREAD, retry_after_s=1)
        if is_person(writer) and rules[scope] != WRITER_PROPOSALS:
            continue
        if not rule_on(rules[scope]):
            continue
        head = heads.get(row_identity(row))
        target = heads.get(other_name(row_identity(row))) if compared(row, rules) else None
        if any(is_served(h) and served_sha256(h) == served_sha256(row) for h in (head, target)):
            continue
        if permitted(head, row):
            continue
        message = MEMBER_REQUIRED if rules[scope] == WRITER_PROPOSALS else REVIEW_REQUIRED
        raise AuthInsufficientError(message, reason="review_required")


def refused(e: BaseException) -> TypeGuard[AuthInsufficientError]:
    """Whether `e` is the rule's refusal, and no other 403."""
    return isinstance(e, AuthInsufficientError) and e.extra.get("reason") == "review_required"


def unread(e: BaseException) -> bool:
    """Whether `e` is the 503 of a rule that could not be read, and no other 503."""
    return isinstance(e, OverloadedError) and e.message == RULE_UNREAD


# ---------------------------------------------------------------- every writing op
#
# An op is a route when its handler can change which content a reader of the shared
# scope (`user_id` and `session_id` both '-') is served from `loom.memory`, from the
# shared tier or from the guide. The mechanism of its write decides the outcome.
# `tests/unit/test_review_policy_routes.py` fails for an op that is not read-only and
# is in neither table.

PROPOSAL = "proposal"
PER_ENTRY = "per_entry"
COMMIT_CHECK = "commit_check"
OP_REFUSAL = "op_refusal"
ADDS_NOTHING = "adds_nothing"
PERSON_ONLY = "person_only"
# The outcomes of a route that can bring new content.
ADDS_CONTENT = (PROPOSAL, PER_ENTRY, COMMIT_CHECK, OP_REFUSAL)


@dataclass(frozen=True)
class Route:
    """What the rule answers a writer who is not a person on `ops`."""

    outcome: str
    ops: tuple[str, ...]
    says: str


ROUTES: tuple[Route, ...] = (
    Route(
        PROPOSAL,
        (
            "decision.outcome",
            "decision.record",
            "experiment.record",
            "hypothesis.record",
            "memory.import_curated",
            "memory.pin",
            "memory.set",
            "procedure.add",
            "procedure.evolve",
            "procedure.fork",
            "procedure.revise",
            "profile.append",
            "profile.replace",
            "profile.set",
            "question.answer",
            "requirement.record",
            "run.complete",
        ),
        "writes through memory.set: a new key is stored as a proposal, and a key that "
        "holds a fact answers 409 KEY_HOLDS_FACT",
    ),
    Route(
        PROPOSAL,
        ("memory.user_corrections.accept",),
        "writes through memory.set or memory.pin and answers 200: a new key is stored as a "
        "proposal and answered `proposed`, a team key that holds other text answers "
        "`reason: team_key_held`, and a refused write, 409 KEY_HOLDS_FACT included, "
        "answers its code in `reason` and leaves the offer open",
    ),
    Route(
        PER_ENTRY,
        (
            "memory.bulk_set",
            "memory.extraction_retry_mine",
            "memory.import",
            "memory.set_from_messages",
        ),
        "writes through the bulk write, or queues an extraction that does: each new key is "
        "stored as a proposal and each key that holds a fact is left and named",
    ),
    Route(
        COMMIT_CHECK,
        (
            "memory.amend",
            "memory.append_batch",
            "memory.apply_everywhere",
            "memory.consolidate_apply",
            "memory.copy_to",
            "memory.cross_promote",
            "memory.dedup_resolve",
            "memory.move",
            "memory.move_to_team",
            "memory.resolve_orphan_duplicates",
            "memory.restore",
            "memory.update",
            "memory.update_by_id",
            "observe.record",
        ),
        "inserts a memory row at the commit boundary, which refuses new served content of "
        "the shared scope with 403 review_required",
    ),
    Route(
        OP_REFUSAL,
        ("learnings.review", "memory.promote"),
        "adds a row to the shared tier, or promotes a candidate: refused before the first "
        "write, and a candidate stays pending",
    ),
    Route(
        OP_REFUSAL,
        ("conflicts.bulk_accept", "conflicts.resolve"),
        "settles a conflict that names a shared row: refused before the write; a bulk "
        "accept answers the item `failed` with the rule's text",
    ),
    Route(
        OP_REFUSAL,
        ("namespace.guide_set", "namespace.tune_apply"),
        "saves the guide: refused before the revision is written; a tune proposal for "
        "the guide answers `failed` with the refusal",
    ),
    Route(
        OP_REFUSAL,
        ("memory.consolidate", "namespace.restore", "namespace.rollback"),
        "rewrites many shared rows at once (a merge, a snapshot restore into an existing "
        "namespace, a rollback): refused before its first write, and a merge before any "
        "model call; a dry run is refused too",
    ),
    Route(
        ADDS_NOTHING,
        (
            "blacklist.add",
            "blacklist.sweep",
            "facts.expire_by_adapter",
            "memory.apply",
            "memory.clear",
            "memory.dedup_collapse",
            "memory.delete",
            "memory.demote",
            "memory.link",
            "memory.lock",
            "memory.outcome",
            "memory.outcome_run",
            "memory.redact",
            "memory.reindex",
            "memory.reject",
            "memory.set_aside",
            "memory.suggestion_decide",
            "memory.sweep_expired",
            "memory.touch",
            "memory.unlock",
            "memory.unpin",
            "memory.verify",
            "observe.crystallize",
            "run.grade",
            "run.retract_credit",
            "stewardship.review",
        ),
        "removes content or rewrites a row with the content its key serves (a delete, a "
        "demotion, a lock, a set-aside, an accepted kind, a usage label, an attestation, an "
        "expiry, a rejection, a redaction): allowed",
    ),
    Route(
        ADDS_NOTHING,
        ("memory.delete_version",),
        "tombstones the head version it names and serves no earlier version in its place: allowed",
    ),
    Route(
        ADDS_NOTHING,
        ("decision.review",),
        "a writer who is not a person may only confirm, which writes the attestation of the "
        "content the decision serves; a correction, a mark and a withdraw are a person's: "
        "allowed",
    ),
    Route(
        ADDS_NOTHING,
        ("memory.instructions_sync",),
        "records which memories a repository's instruction files carry, so a session in that "
        "repository is served them through its file instead of recall: allowed",
    ),
    Route(
        PERSON_ONLY,
        ("memory.change_request_decide",),
        "accepts an agent's text for a pinned or protected memory: taken only on a person's "
        "own call, whose revision it is, and judged again at its commit",
    ),
    Route(
        PERSON_ONLY,
        ("knowledge.corrections.apply", "memory.proposal_decide"),
        "accepts a proposal or a correction plan: taken only from a signed-in person, but for "
        "a session memory its writer keeps where the namespace is its own, which the rule "
        "does not cover",
    ),
)

OTHER_RECORD = (
    "writes a record this rule does not cover, such as a document, a link or a link audit's "
    "samples and labels, a run, a report, a correction, a task, code, identity or configuration"
)
OWN_REVIEW = "a record with its own review path"
NOT_SERVED = "stores a candidate or a draft that no recall serves"
READS = "reads only: its role, its audit row or its model call keeps it off the read-only list"


def _named_once(*groups: tuple[str, tuple[str, ...]]) -> dict[str, str]:
    """The groups as one table; an op named in two is a mistake, refused here."""
    table: dict[str, str] = {}
    for reason, names in groups:
        for name in names:
            if name in table:
                raise ValueError(f"{name} is named twice in NO_SHARED_CONTENT")
            table[name] = reason
    return table


# Every other op that is not read-only, with why the rule does not judge it.
NO_SHARED_CONTENT: dict[str, str] = _named_once(
    (
        READS,
        (
            "admin.users",
            "assistant.feedback.list",
            "compliance.export",
            "credentials.list",
            "curator.status",
            "delegation.admin_consent.list",
            "deployment.status",
            "entity.suggestions",
            "erasure.speaker_preview",
            "erasure.suppressions_list",
            "grants.list_invites",
            "grants.resolve",
            "inbox.principals",
            "instance.transfer.get",
            "instance.transfer.list",
            "knowledge.access.explain",
            "knowledge.corrections.get",
            "knowledge.corrections.list",
            "knowledge.dedup_list",
            "knowledge.gaps.list",
            "knowledge.legal_hold.get",
            "knowledge.legal_hold.list",
            "knowledge.query_history.list",
            "knowledge.source.list_org",
            "knowledge.source.locate",
            "knowledge.source.push_status",
            "knowledge.source.worker_assign_preview",
            "knowledge.source.worker_preview",
            "knowledge.source.worker_profiles",
            "knowledge.source.worker_resources",
            "knowledge.suites.get",
            "knowledge.suites.list",
            "knowledge.suites.results",
            "memory.dedup_list",
            "memory.definitions.list",
            "memory.exposure_summary",
            "namespace.list",
            "ops.health",
            "ops.projection_failures.list",
            "org.domain.add",
            "org.domain.list",
            "org.get",
            "org.identity_source",
            "org.issuers.get",
            "org.list",
            "org.model_calls",
            "org.retention",
            "org.sso.get",
            "usage.month",
            "webhook.deliveries",
            "webhook.list",
        ),
    ),
    (
        OWN_REVIEW,
        (
            # A person's own decision, confirmed by the hash of its dry run: it keeps each
            # row's text, pin and attestation and narrows its label.
            "governance.declassify",
            "memory_schema.approve",
            "memory_schema.propose",
            "memory_schema.register",
            "knowledge.composite.approve",
            "knowledge.composite.remove",
            "knowledge.composite.set",
            "knowledge.draft_decide",
            "skill.decide",
            "skill.delete",
            "skill.fork",
            "skill.review",
            "skill.save",
        ),
    ),
    (
        NOT_SERVED,
        (
            "code.draft_doc",
            "knowledge.gaps.draft",
            "knowledge.suites.add_draft",
            "knowledge.suites.dismiss_drafts",
            "memory.copy_rule.run",
            "memory.suggest_change",
        ),
    ),
    (
        OTHER_RECORD,
        (
            "assistant.ask",
            "assistant.feedback.close",
            "assistant.feedback.submit",
            "blacklist.remove",
            "code.calibrate",
            "code.coverage.unwatch",
            "code.coverage.watch",
            "code.hook_events",
            "code.outcome",
            "code.paths_ingest",
            "code.refresh",
            "code.reindex",
            "code.repo.add",
            "code.repo.add_branch",
            "code.repo.remove",
            "code.repo.remove_all",
            "code.repo.set_access",
            "code.repo.set_documents",
            "code.repo.set_pr_decisions",
            "code.repo.set_source",
            "code.repo_group.delete",
            "code.repo_group.set",
            "code.scip_ingest",
            "collection.budget_set",
            "collection.create",
            "collection.delete",
            "collection.document_rules_set",
            "collection.move",
            "collection.settings_set",
            "conflicts.allowlist_remove",
            "connection.disconnect",
            "context.offload",
            "conversation.append",
            "conversation.compact",
            "conversation.create",
            "conversation.delete",
            "conversation.import",
            "conversation.save_message",
            "conversation.set_logging",
            "conversation.undo_import",
            "conversation.unsave_message",
            "conversation.update",
            "cost.record_turns",
            "curator.opinions_request",
            "delegation.admin_consent.revoke",
            "delegation.admin_consent.set",
            "delegation.consent_link",
            "delegation.grant",
            "delegation.revoke",
            "entity.decide",
            "erasure.export",
            "erasure.request",
            "erasure.suppressions_remove",
            "extraction_policy.clear",
            "extraction_policy.set",
            "grants.accept_invite",
            "grants.approve",
            "grants.cancel_invite",
            "grants.create",
            "grants.invite",
            "grants.revoke",
            "grants.share_agent",
            "grants.unshare_agent",
            "inbox.policy_set",
            "inbox.register",
            "instance.absorb",
            "instance.bundle.get_part",
            "instance.bundle.put_part",
            "instance.export",
            "instance.import",
            "instance.transfer.delete",
            "knowledge.add",
            "knowledge.bulk_add",
            "knowledge.bulk_delete",
            "knowledge.corrections.cancel",
            "knowledge.corrections.checkpoint",
            "knowledge.corrections.close",
            "knowledge.corrections.open",
            "knowledge.dataset_approve",
            "knowledge.dedup_resolve",
            "knowledge.delete",
            "knowledge.ingest",
            "knowledge.ingest_cancel",
            "knowledge.ingest_retry",
            "knowledge.legal_hold.place",
            "knowledge.legal_hold.release",
            "knowledge.legal_hold.update",
            "knowledge.links.audit",
            "knowledge.links.confirm",
            "knowledge.move",
            "knowledge.query_history.add",
            "knowledge.query_history.remove",
            "knowledge.reports.evidence",
            "knowledge.reports.request_removal",
            "knowledge.reports.submit",
            "knowledge.reports.update",
            "knowledge.restore",
            "knowledge.schema_checks.run",
            "knowledge.schema_checks.set",
            "knowledge.source.add",
            "knowledge.source.check",
            "knowledge.source.exclude",
            "knowledge.source.held",
            "knowledge.source.import_archive",
            "knowledge.source.push_configure",
            "knowledge.source.push_confirm",
            "knowledge.source.remove",
            "knowledge.source.rotate",
            "knowledge.source.set_retention",
            "knowledge.source.set_rules",
            "knowledge.source.sync_now",
            "knowledge.source.update",
            "knowledge.source.worker.claim",
            "knowledge.source.worker.commit",
            "knowledge.source.worker.put",
            "knowledge.source.worker.put_batch",
            "knowledge.source.worker.put_identities",
            "knowledge.source.worker.renew",
            "knowledge.source.worker.stored",
            "knowledge.source.worker_approve",
            "knowledge.source.worker_assign",
            "knowledge.source.worker_disconnect",
            "knowledge.source.worker_enroll",
            "knowledge.source.worker_link",
            "knowledge.source.worker_register",
            "knowledge.source.worker_unlink",
            "knowledge.suites.decision_label",
            "knowledge.suites.decision_sample",
            "knowledge.suites.publish",
            "knowledge.suites.submit_results",
            "knowledge.synthesize",
            "knowledge.update_metadata",
            "knowledge.upsert",
            "knowledge.vector_search_set",
            "live.catalogue.confirm",
            "live.source.add",
            "live.source.approve",
            "live.source.check",
            "live.source.remove",
            "live.source.rotate",
            "live.source.set_spec",
            "memory.assign_category",
            "memory.copy_rule.delete",
            "memory.copy_rule.set",
            "memory.import_evidence",
            "memory.record.write",
            "memory.user_corrections.decline",
            "memory.user_corrections.dismiss",
            "memory.user_corrections.undecline",
            "namespace.apply_ontology",
            "namespace.cancel_request",
            "namespace.confirm_ontology",
            "namespace.delete",
            "namespace.join",
            "namespace.leave",
            "namespace.mark_seen",
            "namespace.register",
            "namespace.register_category",
            "namespace.register_ontology",
            "namespace.remove_category",
            "namespace.set_inherited_ontology",
            "namespace.snapshot",
            "ops.projection_failures.resolve",
            "ops.projection_failures.retry",
            "org.admin.add",
            "org.admin.remove",
            "org.create",
            "org.delete",
            "org.domain.remove",
            "org.domain.verify",
            "org.issuers.delete",
            "org.issuers.set",
            "org.scim.issue",
            "org.scim.revoke",
            "org.set_identity_source",
            "org.set_model_calls",
            "org.set_retention",
            "org.sso.delete",
            "org.sso.set",
            "org.update",
            "person.alias_add",
            "person.alias_confirm",
            "person.alias_remove",
            "policy.delete",
            "policy.set",
            "procedure.record_run",
            "profile_schema.clear",
            "profile_schema.set",
            "question.ask",
            "run.begin",
            "run.intent",
            "run.progress",
            "session.brief_close",
            "session.brief_delete",
            "session.brief_save",
            "stewardship.assign",
            "task.accept",
            "task.block",
            "task.cancel",
            "task.claim",
            "task.complete",
            "task.create",
            "task.defer",
            "task.fail",
            "task.heartbeat",
            "task.progress",
            "task.pull",
            "task.reassign",
            "task.reopen",
            "task.resume",
            "task.unblock",
            "task.update",
            "task.wont_do",
            "tracker.source.add",
            "tracker.source.remove",
            "tracker.source.rotate",
            "tracker.source.set_audience",
            "tracker.source.set_mapping",
            "ui.vitals",
            "webhook.register",
            "webhook.remove",
            "working_memory.append",
            "working_memory.delete",
            "working_memory.replace",
            "working_memory.set",
        ),
    ),
)


def route_ops(*outcomes: str) -> tuple[str, ...]:
    """The ops of every route with one of `outcomes`, sorted."""
    return tuple(sorted(op for r in ROUTES if r.outcome in outcomes for op in r.ops))
