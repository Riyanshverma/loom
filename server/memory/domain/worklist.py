"""The kinds of thing that wait for a person's decision, in the order a worklist lists
them, and what one worklist read found."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

from server.knowledge.domain.drafts import OpenDraft
from server.memory.domain.definitions import CURATOR_DRAFT_KIND, LIVE_OPERATION_DRAFT_KIND

# The roles a kind may be listed at, lowest first; a caller lists a kind whose role is
# not above its own.
LISTING_ROLES: tuple[str, ...] = ("viewer", "writer", "admin")


@dataclass(frozen=True)
class Kind:
    kind: str
    # Why a row of this kind waits.
    reason: str
    # The op that settles a row of this kind, and the role that settles one: the op's own,
    # or above it where the op's handler asks more of a caller.
    settle_op: str
    settle_role: str
    # True for a kind of live memory rows, which the ranking statement lists; a kind
    # that is not one is read by its lister (`server.memory.app.worklist.LISTERS`).
    row: bool = True
    # The lowest role that may list the kind: one of `LISTING_ROLES`.
    listing_role: str = "viewer"
    # Raised when the kind's predicate changes. Not on the wire.
    rule_version: int = 1


# The kind of the memories agents reported as misleading more often than used, the first
# group of the clean-up report (`server.memory.app.clean_up`).
MISLEADING_MEMORY = "misleading_memory"
# The kind of the served facts whose cited document changed or is gone. Its rows are not
# found by a predicate over the row: the citing rule names them
# (`server.memory.app.curator_citing.stale_citing`), and the ranking statement lists
# those ids.
EVIDENCE_CHANGED = "evidence_changed"
# The kind of the document sections with an open mark, listed by the knowledge plane.
STALE_SECTION = "stale_section"
# The kind of the accepted vocabulary entries whose code refs read renamed, changed or
# missing, listed by the identity plane: one entry a vocabulary entry.
STALE_TERM = "stale_term"
# The kind of the rows that rest on a memory that changed after they were written or last
# confirmed (`server.memory.app.upstream_worklist`): one entry a row and edge.
UPSTREAM_CHANGED = "upstream_changed"
# The kind of the memories that name something a replaced or set-aside decision was about
# (`server.memory.app.names_replaced_worklist`): one entry a memory.
NAMES_REPLACED = "names_replaced"
# The kind of the entity suggestions waiting for a namespace admin
# (`server.memory.app.entity_suggestions`): one entry an entity kind.
ENTITY_SUGGESTION = "entity_suggestion"
# The kind of the agents' document drafts waiting for a person, listed by the knowledge
# plane.
DOCUMENT_DRAFT = "document_draft"
# The kind of the decisions of meetings and threads no person confirmed yet, listed as
# `decision.review_queue` lists them by default.
DISCUSSION_DECISION = "discussion_decision"
# The kind of the rows stored as a duplicate of another live row.
DUPLICATE = "duplicate"
# The kind of the candidates a seeder proposed for promotion, but the curator's drafted
# answers and the proposed live operations, which are kinds of their own.
LEARNING = "learning"
# The kind of the pending link and kind suggestions the suggestion pass made
# (`server.memory.app.link_suggestions`).
LINK_SUGGESTION = "link_suggestion"
# The kind of the memories agents ask a person to change
# (`server.memory.app.change_requests`): one entry a memory.
CHANGE_REQUEST = "change_request"
# The kind of the Slack channels a follow item matched that wait for their notice, listed
# by the knowledge plane: one entry a channel.
CHANNEL_PENDING_NOTICE = "channel_pending_notice"
# The kind of the public Slack channels a propose item offered that wait for an admin's
# confirmation, listed by the knowledge plane: one entry a channel.
CHANNEL_PROPOSED = "channel_proposed"
# The kind of the source extractor versions whose links serve as leads until their audit
# passes, listed by the knowledge plane: one entry a version.
EXTRACTOR_AUDIT_DUE = "extractor_audit_due"
# The kind of the labels people gave assistant answers that wait for the home namespace's
# admins, listed by the assistant plane: one entry a run and labeler.
ANSWER_REPORT = "answer_report"

# The kind of a run's labelled rows, or its Declared complete writes, in a target that asks
# for review (`declassify_review`), listed by `server.memory.app.labelled_list`: one entry
# a run and target. Its target kind is `labelled_rows` or `declared_complete`, its target
# key the target and its ref the run.
LABELLED_OUTPUT = "labelled_output"

# Who else settles a kind whose settling op the owner rule lists (`agents.OWNER_OPS`):
# the agent is admitted by that rule, not by a role, so `settle_role` does not name it.
OWNER_SETTLES = "in an agent's own namespace that agent settles it too"

# One entry per kind, in the order every answer keeps: what is served wrong first, then
# what waits unserved. `server.memory.store.worklist.KIND_SQL` holds the predicate of
# each `row` kind but `EVIDENCE_CHANGED` under the same name, in the same order.
KINDS: tuple[Kind, ...] = (
    Kind(
        kind="conflict",
        reason=(
            "The row contradicts another live row of the namespace; both stay marked as "
            "conflicted until the pair is settled. An admin of the namespace settles it; "
            f"{OWNER_SETTLES}."
        ),
        settle_op="conflicts.resolve",
        settle_role="admin",
    ),
    Kind(
        kind="definition_dispute",
        reason=(
            "Two or more current definitions of one name in the namespace disagree and "
            "none is preferred, so a reader is served one of them or told to ask. A writer "
            "revises the definition that is wrong; an admin can instead record that both "
            "apply."
        ),
        settle_op="memory.update_by_id",
        settle_role="writer",
        row=False,
    ),
    Kind(
        kind="user_contradicted",
        reason=(
            "Two or more people said in coding sessions that were served this memory that "
            "it is wrong, and it still holds the text they saw. A writer revises it, which "
            "clears the mark; if it still holds, an admin dismisses the corrections with "
            "memory.user_corrections.dismiss."
        ),
        settle_op="memory.update_by_id",
        settle_role="writer",
        row=False,
    ),
    Kind(
        kind=MISLEADING_MEMORY,
        reason=(
            "Agents reported more than once that this memory misled them, and more often than "
            "it helped. A writer corrects it, expires it or, when it is right, verifies it; "
            "each takes it off this list."
        ),
        settle_op="memory.update_by_id",
        settle_role="writer",
        row=False,
    ),
    Kind(
        kind=EVIDENCE_CHANGED,
        reason=(
            "The fact cites a document whose title or text has changed since it was "
            "cited, or that was deleted. Read the document and save the fact's text, "
            "changed or not: the save stands behind the text as it is now."
        ),
        settle_op="memory.update_by_id",
        settle_role="writer",
    ),
    Kind(
        kind=UPSTREAM_CHANGED,
        reason=(
            "The memory rests on another through a depends_on or derived_from edge, and that "
            "memory was revised, superseded, retired, expired, refuted or set aside after "
            "this one was written or last confirmed; a refutation or set-aside counts even "
            "when it came before someone other than this memory's writer linked the two. "
            "Read the change first. A writer settles the note on the edge by writing the edge "
            "again with memory.link, which settles it for every row at the memory's key; when "
            "the upstream was replaced at another key, point the edge at the replacement "
            "instead, since an edge left on the old key never raises a note again. Revising "
            "the memory (memory.update_by_id), verifying it (memory.verify) or, for a "
            "requirement, hypothesis, experiment or decision not already set aside or "
            "refuted, setting it aside (memory.set_aside) also settles its note and leaves "
            "its edges where they are. A memory set aside with reason premise and the "
            "upstream's key as its note also waits when that upstream is no longer refuted or "
            "set aside (reinstated): writing the edge again keeps the memory set aside, and "
            "memory.set_aside with restore brings it back. The settle applies to the memory "
            "that rests on the change, never to the upstream."
        ),
        settle_op="memory.link",
        settle_role="writer",
        row=False,
    ),
    Kind(
        kind=ENTITY_SUGGESTION,
        reason=(
            "Entity suggestions of one kind wait for a namespace admin: name-only mentions and "
            "records that share a name or a reused key. Same or Different through "
            "entity.decide, after a dry run, settles each pair."
        ),
        settle_op="entity.decide",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind=STALE_SECTION,
        reason=(
            "A document section may no longer match what it describes: code it is anchored "
            "to changed, moved or went, or a document it was built from changed. A writer "
            "fixes the text where it is owned (knowledge.upsert; a repository document's "
            "file, which the mirror copies) or, after reading the change, confirms it with "
            "knowledge.update_metadata."
        ),
        settle_op="knowledge.update_metadata",
        settle_role="writer",
        row=False,
        listing_role="viewer",
    ),
    Kind(
        kind=STALE_TERM,
        reason=(
            "A team vocabulary term may no longer match its code: a code ref it points at was "
            "renamed, changed or removed since the term was accepted or last confirmed. A "
            "namespace admin reads what changed, then confirms it still holds "
            "(namespace.confirm_ontology) or edits the term (namespace.register_ontology)."
        ),
        settle_op="namespace.confirm_ontology",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind="report",
        reason=(
            "Someone reported that knowledge is missing, incorrect or outdated, and the "
            "report is open, taken or waits for evidence. A namespace admin takes it, then "
            "resolves it with the revision that corrected the target or dismisses it with "
            "a reason."
        ),
        settle_op="knowledge.reports.update",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind=ANSWER_REPORT,
        reason=(
            "A person labelled an assistant answer wrong, partly correct or unsure and wrote a "
            "note. A namespace admin reads the label in Review queue, Reports, Answers, opens "
            "the reports of the items the answer cited, and closes it; only an admin who "
            "reads every namespace the answer read reads the note and closes it."
        ),
        settle_op="assistant.feedback.close",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind="stale_verification",
        reason=(
            "The row's verification went stale: its content changed after someone "
            "verified it, or its stored content hash cannot confirm the verification. "
            "Verifying it again stands behind the content as it is, and revoking "
            "withdraws the verification."
        ),
        settle_op="memory.verify",
        settle_role="writer",
    ),
    Kind(
        kind="review",
        reason=(
            "The item is under stewardship and its review needs a person: no review is "
            "recorded, the content changed since the last one, the last one asked for a "
            "correction or for evidence, the review ran out, or the item is unavailable. A "
            "signed-in person who can write the namespace records a review; an agent's "
            "token cannot. An unavailable item leaves the list when it is live again or an "
            "admin ends its stewardship."
        ),
        settle_op="stewardship.review",
        settle_role="writer",
        row=False,
    ),
    Kind(
        kind=DISCUSSION_DECISION,
        reason=(
            "A decision mined from a meeting or a chat conversation in the last 30 days waits "
            "for a person: readers are served it as unconfirmed. A writer of the namespace "
            "confirms it, corrects it or marks it wrong, and a person who took part in the "
            "conversation confirms it with read access. The count can hold a decision a "
            "review confirmed moments ago."
        ),
        settle_op="decision.review",
        # Above the op's viewer role, which admits a participant for its own conversations.
        settle_role="writer",
        row=False,
    ),
    Kind(
        kind="proposal",
        reason=(
            "The row was written as a proposal and waits for a person to accept or reject "
            "it. A signed-in admin of the namespace who did not propose it accepts it, and "
            "an admin rejects it; in a namespace that is its writer's own, the writer keeps "
            "or drops a session memory it wrote. Outside the caller's own namespace a "
            "session memory another writer captured waits unseen for its writer and is not "
            "counted, as memory.proposals leaves it out. Its served count holds the reads of "
            "every live copy of its key; 0 means no read returned the key, and a read returns "
            "a proposal only when it asks for proposals."
        ),
        settle_op="memory.proposal_decide",
        # Above the op's writer role, which admits a writer for its own session memories.
        settle_role="admin",
        # 2: another writer's session memory outside the caller's own namespace is left out.
        rule_version=2,
    ),
    Kind(
        kind=LINK_SUGGESTION,
        reason=(
            "Loom suggested a kind or a link for a memory a coding session wrote. A writer "
            "accepts it, which writes the edge or kind, or rejects it, which stops it coming "
            "back."
        ),
        settle_op="memory.suggestion_decide",
        settle_role="writer",
        row=False,
        listing_role="viewer",
    ),
    Kind(
        kind=CHANGE_REQUEST,
        reason=(
            "An agent asks to change a memory that a person pinned or verified, or that is "
            "pinned, and its own write was refused. A person who may write to the namespace "
            "reads what it asks with memory.change_requests and rejects it, or accepts a new "
            "text, which is then their own change and keeps the pin. They make any other "
            "change on the memory, which settles the request."
        ),
        settle_op="memory.change_request_decide",
        settle_role="writer",
        row=False,
        listing_role="viewer",
    ),
    Kind(
        kind=DUPLICATE,
        reason=(
            "The row was stored as a duplicate of another live row of the namespace, the "
            "same fact in other words, and readers are served the other row in its place. "
            "An admin keeps one of the two, which deletes the other (it can be restored for "
            "14 days), or keeps both. A duplicate whose other row was deleted is made active "
            "again by memory.resolve_orphan_duplicates."
        ),
        settle_op="memory.dedup_resolve",
        settle_role="admin",
        listing_role="admin",
    ),
    Kind(
        kind=LEARNING,
        reason=(
            "A seeder proposed a candidate for promotion: a fact several memories support, a "
            "rule people told an assistant, or a definition drafted from the query history "
            "or a knowledge gap, which only an admin is shown. It is not a fact, and no "
            "reader is served it until an admin promotes or rejects it."
        ),
        settle_op="learnings.review",
        settle_role="admin",
        row=False,
    ),
    Kind(
        kind=CURATOR_DRAFT_KIND,
        reason=(
            "The curator drafted an answer to a repeated question or to a missing-knowledge "
            "report from a shared document. It is a candidate, not a fact, and no reader "
            "is served it until an admin accepts or rejects it."
        ),
        settle_op="learnings.review",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind=LIVE_OPERATION_DRAFT_KIND,
        reason=(
            "People ran one statement shape on a live source often enough that Loom "
            "proposes it as a named operation of the source. No reader can call it until "
            "an admin approves it into the source's spec, which runs its golden check, or "
            "rejects it."
        ),
        settle_op="learnings.review",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind="skill_draft",
        reason=(
            "Writers can approve another person's skill draft. An administrator can publish it, "
            "send it back or approve it so the author can publish that revision."
        ),
        settle_op="skill.decide",
        settle_role="admin",
        row=False,
        listing_role="writer",
    ),
    Kind(
        kind=DOCUMENT_DRAFT,
        reason=(
            "An agent's edit to a published document, or its new document that replaces one, "
            "is held as a draft: readers get the published revision until a person with "
            "writer role publishes the draft, or rejects it with a note."
        ),
        settle_op="knowledge.draft_decide",
        settle_role="writer",
        row=False,
        listing_role="writer",
    ),
    Kind(
        kind="suite_draft",
        reason=(
            "An agent filed a draft case for the regression suite, and nobody has taken or "
            "dismissed it. A draft is in no revision of the suite until an admin publishes "
            "a case under its id; an admin who dismisses it ends the wait too."
        ),
        settle_op="knowledge.suites.publish",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind=EXTRACTOR_AUDIT_DUE,
        reason=(
            "A source extractor version serves its links as leads because its audit has too "
            "few labels or its precision's Wilson lower bound is below the floor. A namespace "
            "admin labels samples on Review queue → Link audits until the bound passes, or "
            "changes the rule and applies a new version."
        ),
        settle_op="knowledge.links.audit",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind=CHANNEL_PENDING_NOTICE,
        reason=(
            "The source's app joined a channel its follow item matches, and nothing of the "
            "channel is read until a namespace admin posts the source's notice in it and "
            "confirms it with knowledge.source.update confirm_channels and members_notified. A "
            "channel not to be read leaves the list, with nothing read, after two syncs once the "
            "app is removed from it, or at once under an exclude pattern. A channel read "
            "before the source's decision mining was turned on waits too, with state "
            "mining_pending_notice: it is read, and none of its documents is mined until an "
            "admin posts the notice, which now says a model reads the channel, and confirms "
            "it the same way."
        ),
        settle_op="knowledge.source.update",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind=CHANNEL_PROPOSED,
        reason=(
            "A public channel the source's propose item matches. Loom never joins a channel: "
            "a namespace admin who wants it read posts the source's notice there, confirms "
            "it with knowledge.source.update confirm_channels and members_notified, and adds "
            "the app. A channel not to be read leaves the list at once under an exclude "
            "pattern."
        ),
        settle_op="knowledge.source.update",
        settle_role="admin",
        row=False,
        listing_role="admin",
    ),
    Kind(
        kind="question",
        reason=(
            "An agent asked a person a question and waits for the answer. A writer of the "
            "namespace answers it with question.answer, or dismisses it with task.cancel; "
            "the list holds the questions for the caller and for anyone."
        ),
        settle_op="question.answer",
        settle_role="writer",
        row=False,
        listing_role="viewer",
    ),
    Kind(
        kind="correction",
        reason=(
            "The correction stopped before it ended, or ended with a change plan that waits "
            "for review. A signed-in admin of the namespace who did not prepare the plan "
            "accepts it; the correction's opener or an admin rejects it, or cancels a "
            "correction that stopped."
        ),
        settle_op="knowledge.corrections.apply",
        settle_role="admin",
        row=False,
        listing_role="writer",
    ),
    Kind(
        kind=LABELLED_OUTPUT,
        reason=(
            "A run wrote rows labelled with this namespace, or declared rows complete, into "
            "a target that asks for review. A holder of the label's declassify role "
            "declassifies labelled rows; the target's admins or declassify-role holders mark "
            "a declared-complete run reviewed."
        ),
        settle_op="governance.declassify",
        settle_role="viewer",
        row=False,
        listing_role="viewer",
    ),
    Kind(
        kind=NAMES_REPLACED,
        reason=(
            "The memory names something a replaced or set-aside decision was about. Read the "
            "decision, then correct the memory; if a person says it still holds, confirm it "
            "with memory.verify."
        ),
        settle_op="memory.verify",
        settle_role="writer",
        row=False,
    ),
)

# The kinds that count a caller below admin less than an admin: only its own corrections
# and questions, no drafted definition among the learnings, as `learnings.list` shows
# none below admin, and only the labelled outputs whose declassify role it holds. A stored
# count is an admin's read, so `finding_history.shown_worklist` shows it to an admin alone.
NARROWED_BELOW_ADMIN: frozenset[str] = frozenset(
    {"correction", LABELLED_OUTPUT, LEARNING, "question"}
)

# What the served count holds, said once on every answer.
SERVED_COVERS = (
    "The served count holds retrieval reads by a named agent or consumer; it leaves out "
    "key lookups, dashboard and assistant reads, evaluation reads, benchmark runs and "
    "reads that name neither an agent nor a consumer."
)

# The newest runs of a key whose run rows one read looks for.
# not a setting: it bounds the run rows one call reads to 50 a listed key, and two
# deployments' numbers stay comparable
RUNS_EXAMINED = 50

# What a grade on an item says and which runs were graded, said once on every answer.
GRADED_COVERS = (
    "A grade is its run's: a failed run that was served this key does not show the key "
    f"caused the failure. Grades are read for the newest {RUNS_EXAMINED} runs of a key, "
    "and only for runs stored in this namespace."
)

# Whether the run numbers could be read. `recorded`: the deployment records read
# receipts and the read answered. `not_recorded`: it records none, and no read was
# made. `unavailable`: the read failed.
RunsEvidence = Literal["recorded", "not_recorded", "unavailable"]

# The target kinds stewardship addresses: an entry of another kind names no steward.
STEWARDED_KINDS = ("memory", "document")


def run_numbers(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """The five run fields of an item, from its key's row of the run read. A key with no
    row was served to no run in the window. A readable run whose stored grade is neither
    `pass` nor `fail` is `ungraded`, so the grades sum to the readable runs; a run with
    no run row in the namespace takes no grade."""
    runs, examined, readable, passed, failed = (
        int((row or {}).get(name) or 0)
        for name in ("runs", "runs_examined", "runs_readable", "passed", "failed")
    )
    return {
        "runs": runs,
        "runs_examined": examined,
        "runs_readable": readable,
        "grades": {"pass": passed, "fail": failed, "ungraded": readable - passed - failed},
        "runs_sampled": examined < runs,
    }


@dataclass(frozen=True)
class Steward:
    """Who looks after one target: the named steward ('' for none), the account that
    should act ('' when nobody can) and the word for what keeps the steward from acting
    ('' when nothing does)."""

    steward: str = ""
    responsible: str = ""
    steward_problem: str = ""


@dataclass(frozen=True)
class Stewards:
    """What one stewardship derivation names: the steward of each target under
    stewardship, by `(target_kind, target_key, agent)` with a document's agent `-`, and
    the namespace's fallback steward with what keeps it from acting ('' for none)."""

    by_target: Mapping[tuple[str, str, str], Steward]
    fallback: str = ""
    fallback_problem: str = ""


def steward_fields(
    stewards: Stewards | None,
    target_kind: str,
    target_key: str,
    agent: str,
    *,
    shared: bool = True,
    any_agent: bool = False,
) -> dict[str, Any]:
    """The three steward fields of an item or an entry, by name. `None`: no one steward
    is known of a memory or a document, because no derivation was read, or because the
    target is a memory named by its key alone (`any_agent`) whose rows under different
    agents have different stewards. `''`: nobody is named, which is also the answer for a
    target stewardship does not address: another target kind, a memory row that is a
    user's or a session's (`shared` is False), or a target the derivation holds no
    steward for. A document is one target whatever agent names it."""
    unknown = {"steward": None, "responsible": None, "steward_problem": None}
    if target_kind not in STEWARDED_KINDS or not shared:
        return asdict(Steward())
    if stewards is None:
        return unknown
    if any_agent and target_kind == "memory":
        named = {
            steward
            for (kind, key, _), steward in stewards.by_target.items()
            if (kind, key) == (target_kind, target_key)
        }
        return unknown if len(named) > 1 else asdict(next(iter(named), Steward()))
    target = (target_kind, target_key, "-" if target_kind == "document" else agent)
    return asdict(stewards.by_target.get(target, Steward()))


@dataclass(frozen=True)
class Listed:
    """One waiting row under one kind, with its key's served reads over the window, the
    row's own all-time usage totals, its steward and the runs its key was served to."""

    kind: str
    memory_key: str
    memory_id: str
    version: int
    agent: str
    user_id: str
    session_id: str
    source_class: str
    sensitivity: str
    updated_at: datetime
    # Who verified the row and when, under any kind: '' and None when nobody did.
    verified_by: str
    verified_at: datetime | None
    served_count: int
    served_agents: int
    last_served_at: datetime | None
    used_count: int
    harm_count: int
    # Under `EVIDENCE_CHANGED`, the citing rule's code for the row's cited document:
    # `source_changed` or `source_gone`. '' under every other kind.
    state: str = ""
    # Who looks after the row (`steward_fields`).
    steward: str | None = ""
    responsible: str | None = ""
    steward_problem: str | None = ""
    # The runs the row's key was served to (`run_numbers`): all None unless the answer's
    # run evidence is `recorded`.
    runs: int | None = None
    runs_examined: int | None = None
    runs_readable: int | None = None
    grades: dict[str, int] | None = None
    runs_sampled: bool | None = None
    # The row's memory type: the answer serves a decision's trust fields by it.
    memory_type: str = ""


@dataclass(frozen=True)
class Entry:
    """One waiting thing that is not a memory row. It holds no value or text of the
    thing it names, and no count but an entity kind's open suggestions."""

    kind: str
    # What waits: `memory`, `document`, `definition`, `skill`, `suite`, `report`,
    # `correction`, `task`, `channel` (its key is the Slack source), `ontology` (a
    # vocabulary term; its key is `<kind>/<name>`), `extractor` (a source extractor
    # version; its key is `<source>/<id>@<version>`), `live_source` (its key is the live
    # source's name), `entity_kind` (its key is the kind), `answer` (an assistant answer;
    # its key is the run id), or `labelled_rows` or `declared_complete` (its key is the
    # target).
    target_kind: str
    target_key: str
    # '-' when the target has no agent.
    agent: str
    # The id the settling op takes; '' when the target is the address.
    ref: str
    # The revision that waits, for a target with numbered revisions; never a memory
    # version.
    revision: int | None
    # The kind's own state word.
    state: str
    # The short name a list shows.
    label: str
    waiting_since: datetime
    # Who looks after the target (`steward_fields`).
    steward: str | None = ""
    responsible: str | None = ""
    steward_problem: str | None = ""
    # Under `UPSTREAM_CHANGED` the rest of the dependent row's writer identity, the
    # edge's newest change as the wire lists it, how many rows at the upstream key changed
    # on the edge, how many notes the upstream's change raises, and the dependent row's
    # kind (`record_kinds`) and its own state, refuted or set aside, each None unless it
    # has one. None under every other kind, but the identity under `NAMES_REPLACED`.
    user_id: str | None = None
    session_id: str | None = None
    upstream: Mapping[str, Any] | None = None
    upstream_changed_rows: int | None = None
    upstream_dependents_flagged: int | None = None
    dependent_kind: str | None = None
    dependent_state: str | None = None
    # Under `NAMES_REPLACED`, with the memory's `user_id` and `session_id`, the newest
    # replaced decision it names something of, as the wire lists it; None under every other
    # kind.
    replaced: Mapping[str, Any] | None = None
    # Under `NAMES_REPLACED`, the memory's source class, by which the MCP fence tells a
    # copied memory's mark; None under every other kind.
    source_class: str | None = None
    # On a stale section, to a writer of the namespace: the document's open drafts, each
    # with the marks publishing it clears; None to another reader and on other kinds.
    open_drafts: tuple[OpenDraft, ...] | None = None
    # Under `ENTITY_SUGGESTION`, the kind's open suggestions; None under every other kind.
    open_count: int | None = None


@dataclass(frozen=True)
class NotListed:
    """A kind that was not read for the caller: it has no total."""

    kind: str
    # `role`: the kind's listing role is above the caller's. `unavailable`: its read
    # failed.
    cause: str
    listing_role: str
    # The error code of a failed read; '' when the cause is the role.
    code: str


@dataclass(frozen=True)
class Caller:
    """Who reads the worklist: the highest of `LISTING_ROLES` the caller holds on the
    namespace, and the token's subject."""

    role: str
    subject: str


def may_list(kind: Kind, caller: Caller) -> bool:
    """Whether the caller's role reaches the kind's listing role."""
    return LISTING_ROLES.index(caller.role) >= LISTING_ROLES.index(kind.listing_role)


@dataclass(frozen=True)
class Counted:
    """One kind read for the caller, with its whole count. `capped`: the read stopped
    at a scan cap, so `total` is a floor. `groups`: under `UPSTREAM_CHANGED` the changed
    upstream keys with an open note, and under `NAMES_REPLACED` the decisions its memories
    are listed under, a floor too when capped; None under every other kind.
    `open_conflicts`: under `conflict` the open conflicts, two rows that name each other
    being one; None under every other kind. `open_total`: under `ENTITY_SUGGESTION` the
    open suggestions across its entity kinds, whose number is `total`; None under every
    other kind."""

    kind: Kind
    total: int
    capped: bool
    groups: int | None = None
    open_conflicts: int | None = None
    open_total: int | None = None


@dataclass(frozen=True)
class Waiting:
    """One worklist read: the kinds read for the caller in table order, the memory rows
    and the other entries listed under the limit in that order, the kinds that were not
    read, the kind names the call gave that the table does not hold, the served reads
    the namespace recorded in the window, whether the run numbers could be read, and the
    namespace's fallback steward with what keeps it from acting ('' for none, None when
    no stewardship derivation was read)."""

    kinds: list[Counted]
    items: list[Listed]
    entries: list[Entry]
    not_listed: list[NotListed]
    unknown_kinds: list[str]
    served_total: int
    runs_evidence: RunsEvidence
    fallback_steward: str | None
    fallback_problem: str | None
