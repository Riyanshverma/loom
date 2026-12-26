"""Who may change a document, and what an act on one becomes: published, held as a draft
for a person under Agent drafts or whenever Loom drafted it from code, or refused because
the document's text is mirrored from a repository file, because a person protected it
(one by one or under a protected address prefix), or because agent changes there need a
person's review.

`ROUTES` classifies every route that writes or removes a document (`knowledge.*` ops and
the internal writers named `internal:<name>`), and `NO_DOCUMENT_CHANGE` every other
`knowledge.*` op that is not read-only, with why it changes no document;
`tests/unit/test_document_review_routes.py` keeps each such op in exactly one of them.
`SCOPE_SETTERS` lists the setting changes judged as a confirm on every document of their
scope. Pure: `server.knowledge.app.document_rules` reads the rules and hands them in.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from server.code.domain.pr_links import OWNER_PREFIX as CLOSING_OWNER_PREFIX
from server.core.errors import ValidationError
from server.knowledge.domain.addresses import parse_entity
from server.knowledge.domain.catalog_card import CARD_URI_SCHEME
from server.knowledge.domain.sources import (
    LIVE_CARDS_REVIEW_ROUTE,
    REPO_DOCUMENTS_ACTOR,
    SYNC_WORKER_ACTOR,
)
from server.memory.domain import review_policy

# The migrations that add protection and Agent drafts: each is turned on only once every
# replica runs it.
PROTECTION_MIGRATION = 238
POLICY_MIGRATION = 241
PREFIXES_MAX = 20  # not a setting: a namespace's protected prefixes (FR-48)
PREFIX_CHARS_MAX = 1024  # not a setting: a document address bound

# `refuse` routes change or remove a document without new text: `decide` publishes them
# on every owner, and refuses an agent's on a protected document or under Agent drafts
RouteOutcome = Literal[
    "text_write", "create", "per_entry", "refuse", "job", "person_only", "exempt", "always_draft"
]
# the outcomes that store new text: refused on a repository's document
TEXT_OUTCOMES = frozenset({"text_write", "create", "per_entry", "job", "always_draft"})
# the outcomes whose text an agent's write under Agent drafts holds as a draft
DRAFT_OUTCOMES = frozenset({"text_write", "per_entry"})
# the outcomes of the routes that store a caller's text (`knowledge.add`, `.upsert`,
# `.bulk_add`, `.ingest`): none stores a new document at a catalogue card's address or
# an entity record's
CALLER_TEXT_OUTCOMES = frozenset({"text_write", "per_entry", "job"})
# The routes that only remove a document: the one way a caller clears a document from an
# address no caller's route stores at, such as one an import or a build before the
# refusal stored
REMOVAL_ROUTES = frozenset({"knowledge.delete", "knowledge.bulk_delete", "knowledge.dedup_resolve"})
# the outcomes whose act over a live document needs a person under Agent drafts: a draft
# holds no original for a job, and a promotion held as one would answer as published
REVIEWED_OVER_LIVE = frozenset({"job", "create"})


@dataclass(frozen=True)
class Route:
    outcome: RouteOutcome
    ops: tuple[str, ...]  # registered op names, or "internal:<name>"
    says: str  # what protection, the repository mirror and Agent drafts answer it


ROUTES: tuple[Route, ...] = (
    Route(
        "text_write",
        ("knowledge.upsert", "knowledge.add"),
        "stores text at the address: refused on a repository's document (423 "
        "mirrored_from_repository), whose text is edited in its file and committed; an "
        "agent's write to a protected document or under a protected prefix answers 423 "
        "document_protected; under agent_drafts an agent's write to a published document "
        "is held as a draft",
    ),
    Route(
        "per_entry",
        ("knowledge.bulk_add",),
        "as knowledge.upsert, entry by entry: a refused entry answers `refused`, a held one "
        "`draft`, the others proceed",
    ),
    Route(
        "job",
        ("knowledge.ingest",),
        "queues an extraction: the submit is refused on a repository's document (423 "
        "mirrored_from_repository), and for an agent on a protected document or under a "
        "protected prefix (423 document_protected), and queues nothing; under agent_drafts "
        "an agent's new revision of a published document answers 403 review_required (only "
        "text edits can be held as drafts); a job queued earlier is judged again before its "
        "parse and under the claim at publish, and fails with the same reason",
    ),
    Route(
        "create",
        ("learnings.review",),
        "a person's promotion writes a new learning:// document: refused for an agent under "
        "a protected prefix; under agent_drafts an agent's promotion over a live document "
        "answers 403 review_required",
    ),
    Route(
        "refuse",
        (
            "knowledge.update_metadata",
            "knowledge.delete",
            "knowledge.bulk_delete",
            "knowledge.move",
            "knowledge.restore",
            "knowledge.dedup_resolve",
            "knowledge.dataset_approve",
        ),
        "changes or removes a document without new text: allowed on a repository's document, "
        "whose next mirror pass writes its file's text again; an agent's call on a protected "
        "document answers 423 (bulk_delete and move refuse the whole call); under "
        "agent_drafts an agent's call answers 403 review_required",
    ),
    Route(
        "always_draft",
        ("internal:code_draft",),
        "stores text as a draft for any caller, the first version too; publishing needs a person",
    ),
    Route(
        "person_only",
        ("knowledge.draft_decide", "collection.document_rules_set"),
        "a person's decision: refused to agent tokens and over MCP",
    ),
    Route(
        "exempt",
        (
            "knowledge.source.worker.put",
            "knowledge.source.worker.put_batch",
            "knowledge.source.worker.commit",
            "knowledge.source.worker.claim",
            "knowledge.source.remove",
            "knowledge.source.exclude",
            "knowledge.source.set_rules",
            "knowledge.source.held",
            "instance.import",
            "internal:repo-documents",
            LIVE_CARDS_REVIEW_ROUTE,
            "internal:source-sync",
            "internal:source-retire",
            "internal:rechunk",
            "internal:reindex",
            "internal:recheck-hidden",
            "internal:erasure",
            "internal:retention",
            "internal:privacy-removal",
            "internal:namespace-delete",
            "internal:attribution-opt-out",
            "internal:held-release",
            "internal:held-purge",
        ),
        "the text's owner (a source, the repository mirror, a live source's schema cards, an "
        "operator command, erasure, retention, a privacy removal, namespace deletion, an "
        "attribution opt-out, a namespace admin's release or purge of a held value) or a "
        "rewrite of the stored revision's own text: never refused",
    ),
)

_WRITES_NOTHING = (
    "writes no document: a report, a correction, a suite case or result, a gap draft, query "
    "history, a schema check"
)
_CONFIGURES = (
    "configures a source, a worker, an index or ingestion; the source's sync writer, exempt "
    "from review, writes its documents"
)
_READS = "reads only, behind a writer, admin or org admin role, an audit row or a model call"
_HOLDS = "records, changes or releases a legal hold, which keeps documents and writes none"
_RETENTION = (
    "sets a source's retention: the governance pass, exempt from review "
    "(internal:retention), deletes the documents past it"
)
_LINKS = (
    "stores an extractor's sampled links and a person's labels on them, or a person's "
    "assertion of a link, and no document"
)
_COMPOSITES = (
    "stores, approves, discards or retires a declared set of reads and its catalogue card, "
    "and writes no document"
)

NO_DOCUMENT_CHANGE: Mapping[str, str] = {
    **dict.fromkeys(
        (
            "knowledge.reports.submit",
            "knowledge.reports.request_removal",
            "knowledge.reports.update",
            "knowledge.reports.evidence",
            "knowledge.corrections.open",
            "knowledge.corrections.cancel",
            "knowledge.corrections.checkpoint",
            "knowledge.corrections.close",
            "knowledge.corrections.apply",
            "knowledge.suites.publish",
            "knowledge.suites.add_draft",
            "knowledge.suites.dismiss_drafts",
            "knowledge.suites.submit_results",
            "knowledge.gaps.draft",
            "knowledge.query_history.add",
            "knowledge.query_history.remove",
            "knowledge.schema_checks.set",
            "knowledge.schema_checks.run",
        ),
        _WRITES_NOTHING,
    ),
    **dict.fromkeys(
        (
            "knowledge.source.add",
            "knowledge.source.update",
            "knowledge.source.check",
            "knowledge.source.rotate",
            "knowledge.source.sync_now",
            "knowledge.source.worker_assign",
            "knowledge.source.push_configure",
            "knowledge.source.push_confirm",
            "knowledge.source.worker_approve",
            "knowledge.source.worker_enroll",
            "knowledge.source.worker_link",
            "knowledge.source.worker_unlink",
            "knowledge.source.worker_disconnect",
            "knowledge.source.worker_register",
            "knowledge.source.import_archive",
            "knowledge.vector_search_set",
            "knowledge.ingest_cancel",
        ),
        _CONFIGURES,
    ),
    **dict.fromkeys(
        (
            "knowledge.access.explain",
            "knowledge.dedup_list",
            "knowledge.synthesize",
            "knowledge.corrections.get",
            "knowledge.corrections.list",
            "knowledge.gaps.list",
            "knowledge.suites.get",
            "knowledge.suites.list",
            "knowledge.suites.results",
            "knowledge.query_history.list",
            "knowledge.source.push_status",
            "knowledge.source.worker_profiles",
            "knowledge.source.worker_resources",
            "knowledge.source.worker_preview",
            "knowledge.source.worker_assign_preview",
            "knowledge.source.list_org",
            "knowledge.source.locate",
            "knowledge.legal_hold.list",
            "knowledge.legal_hold.get",
        ),
        _READS,
    ),
    **dict.fromkeys(
        (
            "knowledge.legal_hold.place",
            "knowledge.legal_hold.update",
            "knowledge.legal_hold.release",
        ),
        _HOLDS,
    ),
    **dict.fromkeys(("knowledge.links.audit", "knowledge.links.confirm"), _LINKS),
    **dict.fromkeys(
        (
            "knowledge.composite.set",
            "knowledge.composite.approve",
            "knowledge.composite.remove",
        ),
        _COMPOSITES,
    ),
    "knowledge.source.set_retention": _RETENTION,
    "knowledge.ingest_retry": "reopens an ingestion job, whose run is reviewed as its first was",
    "knowledge.source.worker.renew": (
        "renews a worker turn's share of its source's upstream budget; the turn's put, "
        "exempt from review, writes its documents"
    ),
    "knowledge.source.worker.stored": (
        "lists the copies a worker source holds and renews the turn's share of its "
        "source's upstream budget; it writes no document"
    ),
    "knowledge.source.worker.put_identities": (
        "writes a worker source's users as entity records and its groups' members, which "
        "an access list's group entry reads, and no document"
    ),
    "knowledge.suites.decision_label": (
        "claims, labels, adjudicates or gives back the items of a measurement sample, which "
        "it names by reference, and writes no document"
    ),
    "knowledge.suites.decision_sample": (
        "draws, reads or closes a measurement sample of the namespace's mined decisions and "
        "documents, which names its items by reference and writes no document"
    ),
}

# writers whose act is never refused: they own the text they write
EXEMPT_ACTORS: frozenset[str] = frozenset({SYNC_WORKER_ACTOR, REPO_DOCUMENTS_ACTOR})
# The writer of a hidden-text recheck's publish (`internal:recheck-hidden`): it stores the
# live revision's own text again, with the passages its original hid marked.
RECHECK_HIDDEN_ACTOR = "worker:recheck-hidden"

# A setting change that closes the marks of many documents at once, judged as a confirm on
# every document of its scope before it is stored (`document_rules.judge_scope_change`).
ScopeAct = Literal[
    "auto_anchors_off",
    "auto_anchor_exclude",
    "document_auto_anchors_off",
    "document_repo",
    "source_repo",
]
SCOPE_SETTERS: tuple[tuple[str, ScopeAct], ...] = (
    ("code.repo.set_documents", "auto_anchors_off"),
    ("code.repo.set_documents", "auto_anchor_exclude"),
    ("namespace.register", "document_auto_anchors_off"),
    ("namespace.register", "document_repo"),
    ("knowledge.source.update", "source_repo"),
)


@dataclass(frozen=True)
class ProtectedPrefix:
    prefix: str  # '' covers every document of the namespace
    set_by: str
    set_at: datetime


@dataclass(frozen=True)
class ReviewRules:
    """What a namespace's rules say of its documents' review."""

    protected_prefixes: tuple[ProtectedPrefix, ...] = ()
    # 'off' or 'agent_drafts' as stored; any word but 'off' reads as on (fail closed)
    document_review: str = "off"


NO_RULES = ReviewRules()  # a namespace without a rules row

Decision = Literal["publish", "draft", "locked", "review_required", "mirrored"]


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    protected_by: str = ""  # the document's protector, else the covering prefix's setter
    protected_at: datetime | None = None
    prefix: str | None = None  # the covering prefix ('' covers the namespace), None when none


_BY_NAME = {op: r for r in ROUTES for op in r.ops}


def route(name: str) -> Route:
    """The route `name` (an op or `internal:<name>`) is classified under; KeyError for one
    no route names."""
    return _BY_NAME[name]


def is_person(actor: str) -> bool:
    """Whether `actor` writes as a person (a `human:` actor); every other one is an agent."""
    return review_policy.is_person(actor)


def rules_decide(route_name: str, *, actor: str) -> bool:
    """Whether the namespace's rules can decide `actor`'s acts through `route_name`: never
    for an exempt route or actor, a person's act, or a person."""
    outcome = route(route_name).outcome
    exempt = outcome in ("exempt", "person_only") or actor in EXEMPT_ACTORS
    return not exempt and not is_person(actor)


def needs_rules(route_name: str, *, actor: str, owner_kind: str) -> bool:
    """Whether `decide` reads the namespace's rules for this act: where they can decide it
    (`rules_decide`), except new text on a repository's document (refused whatever they
    say)."""
    if not rules_decide(route_name, actor=actor):
        return False
    return not (owner_kind == "repository" and route(route_name).outcome in TEXT_OUTCOMES)


def refuse_reserved_address(route_name: str, uri: str, *, exists: bool) -> None:
    """ValidationError 422 for a caller's act through `route_name` at an address no
    document belongs at. `closing_address`: any act at a `code:closing/` address, whether
    or not a document is live there, but an exempt route's (a source's, an import's, an
    internal rewrite's) and a removal (`REMOVAL_ROUTES`). The code plane owns each
    change's closing links and derivation record there (`pr_links.OWNER_PREFIX`), and a
    document an exempt route stores there keeps no record of its own
    (`item_links_write._at_closing_owner`). Then, for a write that stores a caller's text
    and would store a new document where no live document is (`exists`), at an address
    `knowledge.get` reads as something else: `card_address` at a `catalog://` address, a
    catalogue card's, and `entity_address` at an `entity:<kind>/<key>` address, an entity
    record's. A write over a live document at one of those two, which an earlier release
    stored, is not refused, nor is an internal writer's, such as a speaker erasure's
    rewrite or a reindex."""
    outcome = route(route_name).outcome
    if (
        uri.startswith(CLOSING_OWNER_PREFIX)
        and outcome != "exempt"
        and route_name not in REMOVAL_ROUTES
    ):
        raise ValidationError(
            f"A {CLOSING_OWNER_PREFIX} address holds the code plane's closing links of a "
            "change: store the document at another source_uri.",
            reason="closing_address",
            field="source_uri",
        )
    if exists or outcome not in CALLER_TEXT_OUTCOMES:
        return
    if uri.startswith(CARD_URI_SCHEME):
        raise ValidationError(
            f"A {CARD_URI_SCHEME} address names a catalogue card, which knowledge.get reads: "
            "store the document at another source_uri.",
            reason="card_address",
            field="source_uri",
        )
    if parse_entity(uri) is not None:
        raise ValidationError(
            "An entity:<kind>/<key> address names an entity record, which knowledge.get "
            "reads: store the document at another source_uri.",
            reason="entity_address",
            field="source_uri",
        )


def covering_prefix(uri: str, prefixes: Sequence[ProtectedPrefix]) -> ProtectedPrefix | None:
    """The longest of `prefixes` that `uri` starts with ('' covers every address), case
    sensitive as addresses are; None when none does."""
    covering = [p for p in prefixes if uri.startswith(p.prefix)]
    return max(covering, key=lambda p: len(p.prefix), default=None)


def decide(
    route_name: str,
    *,
    actor: str,
    owner_kind: str,
    uri: str = "",
    exists: bool = False,
    protected_by: str = "",
    protected_at: datetime | None = None,
    rules: ReviewRules = NO_RULES,
    replaces_existing: bool = False,
) -> Verdict:
    """The verdict on `actor`'s act through `route_name` on the document at `uri`, whose
    text `owner_kind` owns, which is live when `exists`, and which `protected_by` protected
    ('' for none): an exempt route or actor publishes; new text on a repository's document
    by anyone but the mirror is `mirrored`; an agent's act on a protected document, or on
    any address under a protected prefix of `rules`, is `locked`; the code drafter's
    route (`always_draft`) holds every other write as a draft, a person's too; a person
    publishes. Under Agent drafts an agent's text write to a live document, or one whose
    `replaces` newly names a live document (`replaces_existing`), is a `draft`; its other
    changes to a document, and a job or a promotion over a live one, are
    `review_required`. Anything else publishes."""
    r = route(route_name)
    if r.outcome == "exempt" or actor in EXEMPT_ACTORS:
        return Verdict("publish")
    if owner_kind == "repository" and r.outcome in TEXT_OUTCOMES:
        return Verdict("mirrored")
    if r.outcome == "always_draft":
        # Every document drafted from code waits for a person, whoever asks and whatever
        # the policy; a protection still refuses an agent, as it does any agent's write.
        verdict = protection(
            actor=actor, uri=uri, protected_by=protected_by, protected_at=protected_at, rules=rules
        )
        return verdict if verdict.decision == "locked" else Verdict("draft")
    if is_person(actor):
        return Verdict("publish")
    if r.outcome == "person_only":
        raise ValueError(f"{route_name} is a person's act; its handler refuses agents first")
    verdict = protection(
        actor=actor, uri=uri, protected_by=protected_by, protected_at=protected_at, rules=rules
    )
    if verdict.decision == "locked" or not policy_on(rules):
        return verdict
    if r.outcome in DRAFT_OUTCOMES and (exists or replaces_existing):
        return Verdict("draft")
    if r.outcome == "refuse" or (r.outcome in REVIEWED_OVER_LIVE and exists):
        return Verdict("review_required")
    return verdict


def protection(
    *,
    actor: str,
    uri: str,
    protected_by: str = "",
    protected_at: datetime | None = None,
    rules: ReviewRules = NO_RULES,
) -> Verdict:
    """The protection's verdict on `actor`'s act on the document at `uri`, which
    `protected_by` protected ('' for none): a person publishes; an agent's act on a
    protected document, or on any address under a protected prefix of `rules`, is
    `locked`; anything else publishes. A document a write's `replaces` names is judged by
    this alone: naming it stores none of its text."""
    if is_person(actor):
        return Verdict("publish")
    covering = covering_prefix(uri, rules.protected_prefixes)
    prefix = covering.prefix if covering is not None else None
    if protected_by:
        return Verdict("locked", protected_by, protected_at, prefix)
    if covering is not None:  # a prefix covers the documents under it, existing and new
        return Verdict("locked", covering.set_by, covering.set_at, prefix)
    return Verdict("publish")


def policy_on(rules: ReviewRules) -> bool:
    """Whether Agent drafts holds in the namespace: any stored word but 'off' reads as on,
    so an unknown value fails closed."""
    return rules.document_review != "off"


def refused_action(route_name: str, *, confirm: bool = False) -> str:
    """What a refusal says was refused: the op's last segment (`upsert`, `delete`, ...),
    `confirm` for a metadata edit carrying one, `create` for a promotion, and the internal
    route's name."""
    if confirm:
        return "confirm"
    if route(route_name).outcome == "create":
        return "create"
    return route_name.rpartition(".")[2].removeprefix("internal:")


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def normalized_prefixes(sent: Sequence[str]) -> tuple[str, ...]:
    """`sent` with each prefix once, in order. 422 `prefixes` for more than PREFIXES_MAX,
    or, with the `index` of the one at fault, for one longer than PREFIX_CHARS_MAX
    characters or holding a control character."""
    prefixes = tuple(dict.fromkeys(sent))
    if len(prefixes) > PREFIXES_MAX:
        raise _bad_prefixes(f"protected_prefixes: at most {PREFIXES_MAX}")
    for i, p in enumerate(prefixes):
        if len(p) > PREFIX_CHARS_MAX:
            raise _bad_prefixes(f"protected_prefixes[{i}]: longer than {PREFIX_CHARS_MAX}", i)
        if _CONTROL.search(p):
            raise _bad_prefixes(f"protected_prefixes[{i}]: holds a control character", i)
    return prefixes


def _bad_prefixes(message: str, index: int | None = None) -> ValidationError:
    extra = {} if index is None else {"index": index}
    return ValidationError(message, reason="prefixes", field="protected_prefixes", **extra)
