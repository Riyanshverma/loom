"""memory.* CRUD + key-addressed lifecycle ops.

get / set / pin / delete / restore / clear / list / touch and the opaque-UUID
addressing pair (get_by_id / update_by_id) plus redact.
"""

from __future__ import annotations

import operator
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from server.core.content_tag import CONTENT
from server.core.ifc import EvidenceClass, copied_class
from server.core.naming import SENTINEL, present
from server.core.read_envelope import AudienceEcho, AudienceInput, Coverage
from server.identity.domain.ontology_notes import NoteKind, NoteReason
from server.knowledge.api.models_citations import Citation
from server.memory.api.models_common import (
    AS_OF_HELP,
    KNOWN_AS_OF_HELP,
    FileRefs,
    HoldsPrivateNotes,
    IdentityName,
    MemorySetPeer,
    MemoryType,
    OlderNote,
    PastTimeItem,
    PrivateNoteOptional,
    ReviewedVersion,
    _Identity,
    version_number,
    without_past_time_fields,
    without_unscoped_fields,
)
from server.memory.api.models_declassify import LabelView
from server.memory.api.models_instructions import InstructionRef
from server.memory.api.models_kinds import KindStateOptional
from server.memory.api.models_labels import DerivedFrom, LabelFields, LabelReply
from server.memory.api.models_replaced import NamesReplaced, without_names_replaced
from server.memory.api.models_trust import (
    DecisionPeopleOptional,
    DecisionTrustOptional,
    QuoteOut,
    ReviewEntry,
    without_unset_trust,
)
from server.memory.api.models_upstream import UpstreamChange
from server.memory.domain import memory_stage
from server.memory.domain.code_change import CodeState, DependencyChange
from server.memory.domain.delete_marks import caller_trace
from server.memory.domain.event_refs import EventRef
from server.memory.domain.expire_reasons import caller_reason
from server.memory.domain.fact_scope import FactScope, OnlyFor, wire_of
from server.memory.domain.graph_quality import (
    MAX_ENTITY_CHARS,
    MAX_TRIPLES_PER_ROW,
    canonical_entity_text,
    canonical_relation,
    fits_entity,
)
from server.memory.domain.labels import LabelSet
from server.memory.domain.memory_stage import MemoryStage, SaidBy
from server.memory.domain.redaction_lineage import caller_redaction_reason
from server.memory.domain.review_state import CallerReview
from server.memory.domain.search_text import canonicalize_verb
from server.memory.domain.sensitivity import Sensitivity
from server.memory.domain.use_guidance import UseGuidance
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_WITHHELD, MCP_HIDDEN
from server.operations.read_projection import ProjectedRow
from server.operations.read_projection import project as _project_fields
from server.operations.reply_shape import ReplyResume

# The most pairs one write's `entity_types` holds.
MAX_ENTITY_TYPES = 32  # not a setting: a wire bound the request schema and SDKs publish
# An entity as a write names it, and an entity type by its name or an alias: the bound
# the vocabulary puts on a term's name.
EntityName = Annotated[str, StringConstraints(min_length=1, max_length=200)]
TypeName = Annotated[str, StringConstraints(min_length=1, max_length=200)]
# A write's `entity_types`: entity -> type.
EntityTypes = Annotated[dict[EntityName, TypeName], CONTENT]


def entity_types_field() -> Any:
    """The `entity_types` field of a memory write: none sent by default, at most
    `MAX_ENTITY_TYPES` pairs, refused at its first invalid pair, left out of the MCP
    listing as `relations` is."""
    return Field(
        default=None, max_length=MAX_ENTITY_TYPES, fail_fast=True, json_schema_extra=MCP_HIDDEN
    )


class MemoryGetInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    # The agent whose row is tried first; none named ('-') tries the row written under no agent.
    agent: str = SENTINEL
    # The key to read: tried under this identity, then the same user's row under any
    # agent. A `chunk:<session_id>:<index>` key returns that chunk and its neighbours.
    memory_key: str
    # Version precondition: the version the caller already
    # holds. When the live row still carries it, the response is
    # `unchanged: true` with the row's id, version, type, class, `updated_at` and `pinned`
    # and no body — a poll that holds the row pays one point read and no payload. None =
    # always return the body.
    if_version: int | None = None
    # Opt-in: the per-agent read breakdown and served_count / last_served_at; off by
    # default to keep get cheap.
    include_recall_breakdown: bool = False
    # Record time: the answer a read with no time field would have given at that instant,
    # from the key's version history. None = what is held now.
    known_as_of: datetime | None = Field(default=None, description=KNOWN_AS_OF_HELP)
    # World time: the version whose content held on that date, among those held at
    # `known_as_of` (now when it is not sent). None = no world-time question.
    as_of: datetime | None = Field(default=None, description=AS_OF_HELP)
    # That exact revision of the key, by its version stamp, whatever was written after
    # it; not with `known_as_of` or `as_of` (422 AS_OF_AMBIGUOUS). Send the answer's
    # `version_text`: a decimal string is accepted, since a nanosecond version is above
    # 2^53, which a JavaScript number rounds.
    version: int | str | None = Field(default=None, json_schema_extra=MCP_HIDDEN)

    @field_validator("version")
    @classmethod
    def _decimal_version(cls, v: int | str | None) -> int | None:
        return None if v is None else version_number(v)

    # With a time field: withhold a version whose world start was not stated by its
    # writer (the answer is `no_recorded_assertion` and the coverage counts it). Refused
    # without a time field.
    stated_dates_only: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Output fields to keep (`value`, `tags`, `status`, …); the answer also keeps `found`,
    # `unchanged` and `source_class`, and `resolved_from`, `next`, `searched`, `audience`
    # and what marks a private note when set. With a time field it also keeps `verdict`,
    # `coverage`, `withheld` and `since`. An unknown name is a 422. Empty (the default) =
    # every field.
    fields: list[str] = Field(default_factory=list, max_length=64)
    # Serve the live canonical a `status='duplicate'` row
    # points to (its `duplicate_of`, same org and namespace, up to three
    # hops) instead of the exact row; the response then carries
    # `resolved_from` = the key asked for and `canonical_key` = the key
    # served. Off by default: the exact row. A duplicate whose
    # canonical is gone, tombstoned or not live is served as itself.
    follow: bool = False
    # True also answers the decision's review records, oldest first, with a correction's
    # text before and after; reject reasons and notes only to writers. Unlisted on MCP:
    # every read carries `confirmation`, and the history is for a person reading it.
    include_reviews: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # True also answers `shared`. Unlisted on MCP: the dashboard's drawer reads it to offer
    # Stop sharing only for a key the namespace shares.
    include_shared: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # True also answers `embedding_models`, from one keyed read of the row's vectors.
    # Unlisted on MCP: an operator checks with it that an import or a re-embed left the row
    # searchable under the current model.
    include_embedding_models: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # True also answers `entity_types`: the served entity type of each entity of `entities`
    # that has one; facts.list and facts.related serve a relation end's. Unlisted on MCP:
    # the dashboard's Memory inspector reads it.
    with_entity_types: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Not on the wire. An in-process read-modify-write (procedure.evolve,
    # record_run, revise) sets this so the point lookup reads with sequential
    # consistency and never sees a previous version as current.
    _strong_read: bool = False


class _RecallByAgent(BaseModel):
    agent: str
    count: int
    last_at: datetime | None = None


class CodeLink(BaseModel):
    """A memory's link to code.

    `state`: `fresh`, `moved` (followed to a new place), `changed` (its code changed
    since commit `changed_since`), `unresolved` (renamed or removed and not followed)
    or `missing` (the code is gone)."""

    code_namespace: str
    path: Annotated[str, CONTENT]
    symbol: Annotated[str, CONTENT] = ""  # '' for a file link
    # The definition's first and last line at the link's last check; 0 for a file link and
    # for code that was not found.
    start_line: int = 0
    end_line: int = 0
    state: CodeState
    changed_since: str = ""
    # the `revise` policy's corrected claim; '' when none
    suggestion: Annotated[str, CONTENT] = ""
    # The path and symbol the memory was written against, when the link is now at another
    # (`was_symbol` '' for a file link): the memory's text still names these. Both '' for a
    # link where it was written, and for code that was not found.
    was_path: Annotated[str, CONTENT] = ""
    was_symbol: Annotated[str, CONTENT] = ""
    # Somebody said the memory is still true after this mark was made (`memory.verify`), so
    # `code_state` counts the link as `fresh`. Left out when false.
    confirmed: bool = False

    @model_serializer(mode="wrap")
    def _omit_unconfirmed(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not self.confirmed:
            data.pop("confirmed", None)
        return data


class CodeStateOptional(BaseModel):
    """The code state of a served memory. A model that lists this base calls
    `without_unset_code_state` in its serializer."""

    # The state of the code this memory is linked to, as last indexed: the worst of its
    # links in repositories the caller may read. `known_version` compares the memories, not
    # their code. Left out for a memory with no such link.
    code_state: CodeState | Literal[""] = ""
    # The first indexed commit at which that code was changed, not found again or gone.
    # Left out for code in another state, and when no commit is known.
    changed_since: str = ""


class DependenciesOptional(BaseModel):
    """The code a served memory's linked code relies on, where that changed. A model that
    lists this base calls `without_unset_code_state` in its serializer."""

    # The functions, methods and constants that the memory's linked code calls or reads and
    # that changed since the memory was written: at most 5, the last recorded first. One
    # hop, over the calls and reads the code index resolved, so an empty list does not say
    # that nothing changed. Only memory.get answers it, and not while `code_state` is
    # `changed`, `unresolved` or `missing`. Left out when empty.
    dependencies_changed: list[DependencyChange] = Field(default_factory=list)
    # How many more there are than `dependencies_changed` lists. Left out when 0.
    dependencies_changed_more: int = 0
    # The same as one sentence, with what to do about it. Left out when empty.
    dependencies_note: Annotated[str, CONTENT] = ""


def without_unset_code_state(data: dict[str, Any]) -> dict[str, Any]:
    """`data` without the `CodeStateOptional` and `DependenciesOptional` fields that are
    empty."""
    for name in (*CodeStateOptional.model_fields, *DependenciesOptional.model_fields):
        if not data.get(name):
            data.pop(name, None)
    return data


class MemoryGetOutput(
    ProjectedRow,
    PastTimeItem,
    CodeStateOptional,
    DependenciesOptional,
    DecisionTrustOptional,
    DecisionPeopleOptional,
    KindStateOptional,
    PrivateNoteOptional,
    AudienceEcho,
):
    # `_projection` (a ProjectedRow) is the requested field whitelist plus
    # `read_projection.GET_ALWAYS` (`GET_AT_ALWAYS` with a time field), or None = every
    # field. This row's own serializer first drops the fields a plain answer leaves out
    # while unset.
    @model_serializer(mode="wrap")
    def _omit_unset_canonical_and_project(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        # `canonical_key` is on the wire only for a row whose
        # status is `duplicate`; every other read's payload is unchanged.
        data: dict[str, Any] = handler(self)
        if self.canonical_key is None:
            data.pop("canonical_key", None)
        # `resolved_from` only on an answer given by another row.
        if self.resolved_from is None:
            data.pop("resolved_from", None)
        # An org that never synced an instruction file pays no tokens for the field.
        if not self.instruction_refs:
            data.pop("instruction_refs", None)
        # A memory that names no PR or issue, and every bulk_get entry, pays no tokens for it.
        if not self.events:
            data.pop("events", None)
        if not self.next:
            data.pop("next", None)
        # Only a row the namespace's protection covers says so.
        if not self.protected:
            data.pop("protected", None)
        # A row whose writer stated no evidence class pays no tokens for it.
        if not self.evidence_class:
            data.pop("evidence_class", None)
        # Nor does a row that is about no file.
        if not self.files:
            data.pop("files", None)
        # A row whose upstream did not change, and every bulk_get entry, pays nothing either.
        if not self.upstream_changes:
            data.pop("upstream_changes", None)
            data.pop("upstream_changes_more", None)
        without_names_replaced(data)
        without_unscoped_fields(data)
        without_unset_code_state(data)
        # The verdict and its item fields only on an answer for another time; the
        # coverage on the answer itself, not on an entry of a bulk read.
        if self.verdict is None:
            without_past_time_fields(data)
        if self.coverage is None:
            data.pop("coverage", None)
        without_unset_trust(data, self)
        if self.use_guidance is None:
            data.pop("use_guidance", None)
        if self.shared is None:
            data.pop("shared", None)
        if self.embedding_models is None:
            data.pop("embedding_models", None)
        if not self._entity_types_read:
            data.pop("entity_types", None)
        # Then the caller's field whitelist, when one was sent.
        return _project_fields(data, self._projection)

    @model_validator(mode="after")
    def _derived(self) -> MemoryGetOutput:
        self.version_text = None if self.version is None else str(self.version)
        self.mark_private(self.tags)
        return self

    # False when no live, unexpired row of this user holds the key. With a time field:
    # true when a version answers (`verdict` is `value` or `redacted`).
    found: bool
    # On a miss of a get that named no user, the user_id the key is live under and how to
    # read it; left out of the response when empty.
    next: str = ""
    # On `found: false`, one sentence that says where the read looked: the namespace asked
    # and, for a caller who can have any, their private notes. Left out of any other answer.
    searched: str = Field(default="", exclude_if=operator.not_)
    # The caller's own namespace, on a private note of theirs that answers for a key the
    # namespace asked holds no row of; left out of any other answer.
    namespace: str = Field(default="", exclude_if=operator.not_)
    # What the answer covers and what it may leave out: the past-time block on an answer
    # to a request that sent a time field, else the memory read and what the request's
    # audience withheld. Absent from an entry of a bulk read.
    coverage: Coverage | None = None
    # True when `if_version` matched the live row: id, version, type, class, `updated_at`
    # and `pinned` below, no body.
    unchanged: bool = False
    # Stable row id, surfaced so a key-recalled row can record an outcome
    # without a second lookup.
    memory_id: str = ""
    # The stored value as written (text, object, list or scalar).
    value: dict[str, Any] | list[Any] | str | int | float | bool | None = None
    # The row's memory type; None when not found.
    memory_type: MemoryType | None = None
    # The writer's confidence in the fact, 0..1 (a `demote` expiry lowers it).
    confidence: float | None = None
    # Nanosecond version of the live row; send it back as `if_version` to poll.
    version: int | None = None
    # The same version as a decimal string, exact for a JavaScript caller (the number is
    # above 2^53, which JSON.parse rounds): send this one to memory.delete_version. Set
    # from `version`, so every answer carrying one carries both.
    version_text: str | None = None
    # When the key was first written; kept across later versions.
    created_at: datetime | None = None
    # Last write to this key; distinct from created_at, which is preserved across updates.
    updated_at: datetime | None = None
    # When the row expires (memory.get hides it after that;
    # memory.list serves it until the expiry sweep, and memory.bulk_get does too, except a
    # high one); None = no expiry.
    expires_at: datetime | None = None
    # Post-action on expiry ('' = tombstone) and its reason.
    on_expire: str = ""
    # Why the expiry was set, as the writer gave it; '' when none.
    expire_reason: Annotated[str, CONTENT] = ""
    # Real-world time the fact became true (distinct from created_at = when recorded).
    # NULL when neither caller nor extractor supplied one.
    valid_at: datetime | None = None
    # Closing bound of the fact's stated validity ("until 2024"); NULL = open
    # interval, the common case. Read paths drop a row past its valid_to the
    # way they drop one past expires_at.
    valid_to: datetime | None = None
    # Date the fact is ABOUT (distinct from valid_at) and how precisely the
    # source pinned it (0..1 per the extraction rubric; 0 = unscored).
    temporal_anchor: datetime | None = None
    # How precisely the source pinned `temporal_anchor`, 0..1; 0 = unscored.
    temporal_confidence: float = 0.0
    # True when the row was saved pinned (`pinned=true` or `memory.pin`): a write that
    # does not pin never replaces it (409 PINNED_CONFLICT).
    pinned: bool = False
    # Who wrote the live version (`human:<subject>` / `process:<subject>`) and how
    # the content entered memory (asserted | extracted | observed | derived |
    # imported | external).
    actor: str = ""
    # How the content entered memory: asserted | extracted | observed | derived |
    # imported | external; `imported` for a row that stores none or an unknown one; for a
    # `chunk:` key its copied class, '' for Loom's own text; '' when not found.
    source_class: str = ""
    # How the writer knows the fact: firsthand | reported | inferred; left out when the
    # writer stated none.
    evidence_class: str = ""
    # The row's label, to a reader of the row: the namespaces it is hidden from readers
    # without, and the removals that lapsed. Absent for an unlabelled row.
    label: LabelView | None = Field(default=None, exclude_if=lambda value: value is None)
    # The writer's provenance pointer, e.g. "conversation:<thread_id>"; '' when none.
    # A read-then-write sends it back to keep it on the new version, unless it starts
    # with a prefix `source_trace` refuses. Free text its writer sent.
    source_trace: Annotated[str, CONTENT] = ""
    # The resource the fact was lifted from (memory.provenance cites it); '' when none.
    source_resource_id: str = ""
    # Writer agent of the resolved row. Surfaced so a cross-agent read
    # (agent="*") can tell callers which agent owns the row — the dashboard's search
    # re-fetch needs it to render + re-open a hit found outside the preload.
    agent: str = ""
    # The resolved row's user and session: a write back to this row (restore, verify)
    # names them, since a key repeats across users and sessions.
    user_id: str = ""
    session_id: str = ""
    # Lifecycle state from loom.memory.status.
    status: str | None = None
    # The code this memory is linked to: each link's path, symbol, lines, state (`fresh`,
    # `moved`, `changed`, `unresolved` or `missing`), the `revise` policy's suggestion, and
    # the path and symbol it was written against when the code has since moved.
    code: list[CodeLink] = Field(default_factory=list)
    # The PRs, issues and branches this memory's current text names, each with its item's
    # state and whether it makes the memory out of date now (`marks`); only items in
    # repositories the caller may read. Left out when there is none.
    events: list[EventRef] = Field(default_factory=list)
    # The repositories whose instruction files carry this memory, or whose review declined
    # or kept its line: each ref's repository, file, commit, state and whether it is at the
    # memory's current version. Left out when there is none.
    instruction_refs: list[InstructionRef] = Field(default_factory=list)
    # The upstream rows this memory rests on (`depends_on` and `derived_from` edges) that
    # changed after it was written or last confirmed: at most 10, newest change first,
    # one per edge, changed row and change. A row revised and then refuted or set aside
    # lists both. Left out when none changed.
    upstream_changes: list[UpstreamChange] = Field(default_factory=list)
    # How many more changes there are than `upstream_changes` lists.
    upstream_changes_more: int = 0
    # What this memory names that a decision was about, when that decision was replaced or
    # set aside after the memory was written or last confirmed: at most 3, newest first. A
    # fact to check, not a verdict; `text` says it in a line and names the memory to open.
    # Left out when there is none. It goes when the text is corrected, or when the person
    # says to keep it and you send memory.verify.
    names_replaced: list[NamesReplaced] = Field(default_factory=list)
    # How many more there are than `names_replaced` lists.
    names_replaced_more: int = 0
    # The outcome quote of a mined decision with its turn, speaker, offset and link; null
    # for a recorded decision and one mined before quotes were recorded. Left out, with
    # `source_gone`, for a row that is no decision.
    quote: QuoteOut | None = None
    # True for a decision mined from a document that was removed, kept because a person
    # stood behind it: its quotes can no longer be checked.
    source_gone: bool = False
    # A decision's review records, oldest first, with `include_reviews`; left out otherwise
    # and for a row that is no decision.
    reviews: list[ReviewEntry] | None = None
    # The review actions you may take on a decision now (decision.review): confirm,
    # withdraw (your own confirmation). Left out for a row that is no decision.
    review_actions: list[str] | None = None
    # Each review action shown closed to you -> why: writer_required, not_participant,
    # no_participant_emails or person_required. Left out for a row that is no decision.
    review_refusals: dict[str, str] | None = None
    # For each action in review_refusals: the sentence to show beside it, written for you
    # and for where the decision came from. Names your own verified email when the refusal
    # is that you are not on the attendee list; never anyone else's.
    review_refusal_text: dict[str, str] | None = None
    # True when one of your verified emails is among the recorded emails of the meeting's
    # attendees or of the people of the chat, email thread or issue thread the decision was
    # mined from.
    caller_participant: bool | None = None
    # Your own standing review of this decision: confirm, correct (your edit, which you
    # confirmed) or reject (your mark); '' when none of yours stands.
    caller_review: CallerReview | None = None
    # For a decision row, how to use it: follow, validate as a lead or recheck its source,
    # with the reasons. Left out for a row that is no decision.
    use_guidance: UseGuidance | None = None
    # For a `status='superseded'` row, the memory_id of the row
    # that replaced it ('' otherwise) — the bundle turns it into a
    # `supersedes` edge on the newer row.
    superseded_by: str = ""
    # The row this one duplicates (status='duplicate'), and the
    # verdict the row shows on read, derived from `status` (active → clear,
    # conflicted → conflict, duplicate, superseded).
    duplicate_of: str = ""
    # clear | conflict | duplicate | superseded, as described above.
    conflict_verdict: str = ""
    # For a `status='duplicate'` row, the memory_key of the
    # canonical that answers for it ("" when that row is conflicted, itself a
    # duplicate, or gone, the orphan case `memory.resolve_orphan_duplicates`
    # repairs). Absent from the payload for every other status. On a
    # `follow: true` read that served the canonical it is the key served.
    canonical_key: str | None = None
    # On an answer given by another row, the memory_key the caller asked for: a
    # `follow: true` read that served a duplicate's canonical, or a memory.bulk_get
    # chunk id answered by its parent fact. Absent otherwise.
    resolved_from: str | None = None
    # Surfaced so an in-place tag edit can preserve existing tags/entities
    # rather than clobbering them.
    tags: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Entity names stored on the row (lowercased), internal sentinels left out.
    entities: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # The repo files this memory is about; left out when it names none.
    files: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # SHA-256 of the live value (canonical JSON); pass back as if_match_sha256
    # for a no-clobber update against the value THIS read saw.
    content_sha256: str = ""
    # Server-enforced char cap on `value` (NULL = no cap).
    char_limit: int | None = None
    # Recall credits: reads by a credited reader (memory.search with auto_touch, from a
    # client that posts outcomes), folded from loom.memory_usage_*; no ranking reads it.
    # A context pack, a memory.ask or an uncredited search adds none: see served_count.
    recall_count: int = 0
    # When a credited read last returned the row; None = no credit yet.
    last_recalled_at: datetime | None = None
    # Agent reads that recalled the key, credited or not, never below recall_count; only with
    # include_recall_breakdown=True, else None. Counted over the key's live rows inside the
    # reader's scope; which ops count: docs/features/observability/cost-and-usage.md.
    served_count: int | None = None
    # When an agent read last returned the key; None = none recorded, or not asked for.
    last_served_at: datetime | None = None
    # Attestation (memory.verify). `verification` is derived against the live
    # content hash: human | process | stale (content changed since) | none.
    verified_by: str = ""
    # When the attestation in `verified_by` was made; None = never attested, or revoked.
    verified_at: datetime | None = None
    # human | process: attested and unchanged since; stale: the content changed
    # after the attestation; none.
    verification: str = "none"
    # True where the namespace's `memory_protection` is `people` and a person pinned the
    # row or verified its current text: only a person may change it. Left out otherwise.
    protected: bool = False
    # Who said it, from the row's `source_role:user` and `source_role:assistant` tags
    # (memory_stage.said_by_of); "" for a row with neither.
    said_by: SaidBy = ""
    # decided | undecided | "" (memory_stage.stage_of): undecided is an idea put forward and
    # never decided, which automatic recall (session start, prompts, file edits, the stack)
    # leaves out; "" for a row outside coding captures and decisions.
    stage: MemoryStage = ""
    # The tags to write in place of `tags` when a person decides this row, which reads
    # undecided by its tags (memory_stage.adopted_tags(tags, ("user",))). [] for any other row.
    kept_tags: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Where the row applies, from its tags (`fact_scope`): `session`, `branch` or `person`
    # for a row kept for one session, branch or person. Left out on a row that applies
    # everywhere.
    fact_scope: FactScope = "everywhere"
    # The branch a branch row is kept for: its first `branch:` tag, as stored, that is a
    # branch name in the form a line names one (`fact_scope.wire_of`); left out on any
    # other row and when no tag is in that form.
    fact_branch: str = ""
    # Whose a person row is: `(applies to you)` for the caller's, `(applies to <writer>)`
    # when its last writer is its person, else `(applies to one person)`; left out on any
    # other row.
    fact_scope_label: str = ""
    # Lock in force (memory.lock). '' = unlocked or lapsed.
    lock_mode: str = ""
    # Why the lock was set, as the locker gave it; '' when unlocked.
    lock_reason: Annotated[str, CONTENT] = ""
    # When the lock lapses; None = open-ended, or no lock.
    lock_until: datetime | None = None
    # Who set the lock (`human:<subject>` / `process:<subject>` under auth); '' when unlocked.
    locked_by: str = ""
    # Agent reads of the key per named agent (last 30 days, credited or not); populated
    # only when include_recall_breakdown=True.
    recall_by_agent: list[_RecallByAgent] = Field(default_factory=list)
    # '' | low | medium | high. A 'high' read is audited.
    sensitivity: str = ""
    # With include_shared: whether the namespace holds a live shared copy under the key
    # (memory.promote's, from whichever agent's row), which memory.demote removes. Left out
    # otherwise.
    shared: bool | None = None
    # With include_embedding_models: the embedding models holding a vector of this row's
    # text, sorted; a search that serves the row ranks it by its query model's vector. A
    # vector stored with this `content_sha256`, or with no hash, counts. Empty for a row
    # waiting for its vector, one never embedded (`high`, or a type that is not embedded),
    # and one whose vectors are of another text. Left out otherwise.
    embedding_models: list[str] | None = None
    # With with_entity_types: entity -> type, the served type of each entity of `entities`
    # that has one, as facts reads label it. Null when the type read failed, which is not
    # the same as none typed. Left out otherwise.
    entity_types: Annotated[dict[str, str] | None, CONTENT] = None
    # Not on the wire: the answer read `entity_types`, so it sends the field, null too.
    _entity_types_read: bool = PrivateAttr(default=False)


# A (subject, relation, object) fact a point write names: at most MAX_TRIPLES_PER_ROW a
# row, each part capped at 256, a subject or object as written and once normalised. The
# lengths the triple writer needs are checked on the canonical form it stores, so "I"
# (stored as "user") is a subject and "  " is refused rather than dropped. A bulk entry's
# `relations` stay unchecked: an extractor's surplus is cut, not refused. When the
# canonical form dropped something, the refusal says what it was stored as and why, since
# "has" and "is a" look long enough until the copula is dropped; a part that is only too
# short ("x") just says so.
def _canonical_at_least(min_chars: int, canonical: Any, dropped: str, needs: str) -> AfterValidator:
    def check(raw: str) -> str:
        stored = canonical(raw)
        if len(stored) >= min_chars:
            return raw
        if stored == raw.strip().lower():  # nothing dropped, only lowercased
            raise ValueError(f"{raw!r} is too short: {needs}")
        raise ValueError(f"{raw!r} is stored as {stored!r} ({dropped} are dropped); {needs}")

    return AfterValidator(check)


def _refuse_long_normalised(raw: str) -> str:
    if not fits_entity(raw):
        raise ValueError(f"{raw!r} is longer than {MAX_ENTITY_CHARS} characters once normalised")
    return raw


def _relation_verb(raw: str) -> str:
    return canonical_relation(canonicalize_verb(raw)).verb


_ENTITY_DROPS = "articles, possessives and punctuation"
_FactSubject = Annotated[
    str,
    Field(max_length=MAX_ENTITY_CHARS),
    AfterValidator(_refuse_long_normalised),
    _canonical_at_least(
        2,
        canonical_entity_text,
        _ENTITY_DROPS,
        "a subject needs at least 2 characters, such as a name",
    ),
]
_FactRelation = Annotated[
    str,
    Field(max_length=256),
    _canonical_at_least(
        2,
        _relation_verb,
        "copulas, auxiliaries and punctuation",
        "a relation needs at least 2 characters: name it with a content verb such as 'owns'",
    ),
]
_FactObject = Annotated[
    str,
    Field(max_length=MAX_ENTITY_CHARS),
    AfterValidator(_refuse_long_normalised),
    _canonical_at_least(
        1, canonical_entity_text, _ENTITY_DROPS, "an object needs at least 1 character"
    ),
]
Fact = tuple[_FactSubject, _FactRelation, _FactObject]

# The quotes one proposal may rest on.
MAX_PROPOSAL_CITATIONS = 10  # not a setting: the wire contract's bound


class MemorySetInput(LabelFields, _Identity, PerItemInput, AudienceInput):
    namespace: str = Field(description="The namespace to write to; MCP fills your default one.")
    # The key to write; a write to a key that already holds a row adds a new version.
    memory_key: str
    # Coarse classification axis (drives procedural memory + tag_registry
    # policy lookups). Prefer `tags` for finer-grained discrimination.
    memory_type: MemoryType = "semantic"
    # The fact itself: plain text, or a JSON object, list or scalar. The ledger row keeps
    # only its length: the row's tier can carry over from a held row the write restates
    # (`write.py`), which the call alone does not tell.
    value: Annotated[dict[str, Any] | list[Any] | str | int | float | bool, LEDGER_WITHHELD]
    # Flexible classification, filterable at recall via MemorySearchInput.tags;
    # per-tag retention/dedup/conflict policy via NamespaceRegisterInput.tag_registry.
    tags: list[str] = Field(default_factory=list, fail_fast=True)
    # Whether anyone decided it: `undecided` stores an idea nobody has settled, which a
    # search serves with that label and automatic recall leaves out. A pin decides, so
    # `undecided` with `pinned` is refused.
    stage: MemoryStage = Field(
        default="",
        description="`undecided` for an idea nobody has settled ('maybe', 'what if we'); "
        "default decided.",
    )
    # Where it applies: the session the call names (the `X-Loom-Lineage` header, else
    # `session_id`, else `X-Loom-Conversation-Id`) or its branch (`X-Loom-Branch`, else a
    # `branch:` tag other than main and master) of its repository (`X-Loom-Repo`, else a
    # `repo:<id>` tag). A call that names no branch or no repository keeps it for the session
    # and says so in `advisories` (`branch_unknown`); one that names no session either is
    # refused (422 SCOPE_UNKNOWN). Never who can read it.
    only_for: OnlyFor = Field(
        default="",
        description="Keep a one-off ('for now') to this `session` or `branch` (tag "
        "`branch:<name>`), under a key no rule has. Default everywhere.",
    )
    # The memory is stored in the person's own namespace, which the answer names, and never
    # in the team's. A token that is not the person's is refused (403 PRIVATE_UNAVAILABLE),
    # and so is every call while a server that would save it in the team's namespace may
    # still answer (503 OVERLOADED), when the MCP listing leaves the field out.
    private: bool = Field(
        default=False,
        description="Save this for the person only: their own namespace, shown beside this "
        "one. For working guesses, local quirks and scratch notes, not for what the team "
        "should follow. The answer must say `private: true`; if it does not, tell the user "
        "the note was not kept private.",
    )
    # Explicit entities for a point write. Stored (lowercased) on the embedding
    # row so memory.timeline / entity_filter can find it without waiting on LLM
    # extraction — which never tags a point write under a fake/keyless provider.
    entities: list[str] = Field(default_factory=list, fail_fast=True)
    # The (subject, relation, object) facts the value states, written to the fact
    # graph and linked to the row as a `memory.bulk_set` entry's are: a single-valued
    # fact closes the older one it replaces and, under `newest_wins`, retires the rows
    # behind it. A revision that names a fact keeps it however it is worded; one naming
    # none keeps a fact only while it repeats the old words. A 'high' row's facts, and a
    # proposal's, are not graphed. Not in the MCP listing.
    relations: Annotated[list[Fact], LEDGER_WITHHELD] = Field(
        default_factory=list,
        max_length=MAX_TRIPLES_PER_ROW,
        examples=[[["alice", "owns", "billing"]]],
        json_schema_extra=MCP_HIDDEN,
    )
    # The type of each entity this memory names in `entities` or as an end of
    # `relations`, by the name or an alias of an accepted entity type: stored as the
    # entity's typing in this memory. A sent map sets the value's types exactly, `{}`
    # clearing them. A type that names no accepted type, and an entity the write does not
    # name, get a note and are not stored. Not in the MCP listing.
    entity_types: EntityTypes | None = entity_types_field()
    # The repo files this memory is about (repo-relative path
    # or bare filename); memory.for_file serves it before an edit of them.
    # Unset = detected from the value; a rewrite that detects none keeps the
    # row's; [] clears.
    files: FileRefs | None = None
    # The writer's own confidence in the fact, 0..1 (1.0 = certain).
    confidence: float = 1.0
    # Provenance tag of the write (`conversation:<id>`, `curated_doc://…`); a known
    # prefix decides `source_class` (`conversation:` → extracted), and
    # `memory.delete_version:`, `memory.withdraw_version:`, `copy_rule:`, `correction:`,
    # `memory.set_aside:` and `live.proven:` are refused. Not in the MCP listing.
    source_trace: str = Field(default="", json_schema_extra=MCP_HIDDEN)
    # Declare that this content came from outside (a tool result, a page, a
    # document): `external`, or `imported`. The server decides every other
    # class from the token and the operation; a body may only downgrade.
    source_class: str | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # How the writer knows the fact: `firsthand` (seen or done itself), `reported` (told by
    # someone else) or `inferred` (concluded from other facts); '' states none. Not in the
    # MCP listing.
    evidence_class: EvidenceClass = Field(default="", json_schema_extra=MCP_HIDDEN)
    # Provenance pointer to the primary source this fact was cited from — a file
    # path, document id, or URL. Stored on the embedding row (bloom-indexed), so
    # it's filterable and surfaces in memory.provenance.
    source_resource_id: str = ""
    # Expire the row this many seconds from now. None keeps a live expiry of the row,
    # else applies the type's retention default (no expiry when it has none).
    ttl_seconds: int | None = None
    # Force expires_at=NULL, ignoring per-type/namespace retention defaults.
    clear_expiry: bool = False
    # What happens when expires_at passes: '' keeps the row's
    # current action (tombstone for a new row); 'demote' clears the expiry and
    # scales confidence down; 'anonymize' replaces the value with a marker
    # and drops the embeddings, keeping the shell row. Applied by the sweep.
    on_expire: Literal["", "tombstone", "demote", "anonymize"] = ""
    # Why the expiry is set (at most 512 chars, not starting with `blacklist.sweep:`); ''
    # keeps the row's current reason. The ledger row keeps only its length.
    expire_reason: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=512)
    # Real-world time the fact became true (distinct from created_at and from
    # temporal_anchor). NULL = unknown; as-of reads fall through to temporal_anchor,
    # then created_at, each only when it is before `valid_to`.
    valid_at: datetime | None = None
    # Closing bound of the fact's stated validity ("until 2024"); NULL = open
    # interval. Read paths drop a row past its valid_to the way they drop one
    # past expires_at.
    valid_to: datetime | None = None
    pinned: bool = Field(
        default=False,
        description="Keep a standing fact ('always remember X') over later conflicting "
        "writes; default false.",
    )
    # Call the namespace's classify_endpoint to derive memory_type from `value`.
    # Classifier wins iff non-empty and inside tag_registry; else caller's value. Fail-open.
    classify: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Require the live row's SHA-256, or 'absent' for no unexpired row under this
    # exact identity (concrete agent required); mismatch, or a live row the caller may not
    # read, is 409, empty skips checking.
    if_match_sha256: str = ""
    # Server-enforced char cap on the stringified value (422 on exceed). Persists
    # on the row so a later set without char_limit reuses the stored cap. NULL = no cap.
    char_limit: int | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Sensitivity tier. 'high' = never embedded, searched or in a recency pack;
    # read by key only, audited. '' = detect from the value: credentials, card
    # numbers, SSNs, PINs high; email, phone, IBAN medium.
    sensitivity: Sensitivity = ""
    # True runs the write's checks and stores nothing: it answers the conflict verdict,
    # peers and `next`, or the refusal the write gives the value (422 for a blacklist
    # pattern or an earlier deletion). No loom.memory row, no embedding row, no audit
    # hash, no usage event, no supersession; `version` is 0, `noop` is true. A close
    # pinned row answers the verdict `rejected`, not 409. The organization's memory
    # limit and the commit's own admission (a required regression suite, memory
    # protection, a head another write changed) are not answered. For "would this be a
    # new fact, a restatement or a contradiction?" before committing to a key.
    dry_run: bool = False
    # `set_after_answer.answers_before_verdict` names the writes that answer `pending`. A
    # call over MCP waits by default (`mcp_defaults`). Not in the MCP listing.
    wait_for_verdict: bool = Field(
        default=False,
        description="Wait for the conflict verdict, `peers` and `older`; default false: an "
        "unpinned new key may answer `pending`. A call over MCP waits unless it sends false.",
        json_schema_extra=MCP_HIDDEN,
    )
    # A proposal (`status='proposed'`) is served to a read that passes `include_proposed`,
    # and live only once a human administrator accepts it (`memory.proposal_decide`):
    # its proposer only on their own call, where the namespace's `review_policy` is
    # `off`. `memory.proposals` lists it with the graded
    # runs that used it; under an owner-set `auto` policy, `run.grade` rejects
    # it once its failed graded runs reach `reject_after_fails` (0 = never),
    # and no policy accepts it. A proposal never retires, supersedes or
    # conflict-flags an established fact; a key that already holds one is
    # refused (409 KEY_HOLDS_FACT) — propose under a new key.
    proposed: bool = Field(
        default=False,
        description="Store as a proposal, searchable once an admin of the namespace "
        "accepts it; default false.",
    )
    # The quotes a proposal rests on, checked as `knowledge.citations.check` checks them;
    # the row keeps a reference to each cited document revision and no quoted text. A
    # quote is a document's text, so the ledger row keeps only their length.
    citations: Annotated[list[Citation], LEDGER_WITHHELD] = Field(
        default_factory=list,
        max_length=MAX_PROPOSAL_CITATIONS,
        description=(
            f"With `proposed`, up to {MAX_PROPOSAL_CITATIONS} quotes the proposal rests "
            "on, each a document reference and the quoted words; default none."
        ),
    )
    # Not on the wire: the row's `grounding` and `evidence` columns, which the review
    # that accepts a curator's draft (`learnings.review`) and a proposal's checked
    # `citations` set and no `memory.set` body can. A private attribute is no field, so
    # validation never reads either from a transport. A `memory.bulk_set` entry sets
    # both columns, so neither proves a review.
    _grounding: str = PrivateAttr(default="")
    _evidence: str = PrivateAttr(default="")
    derived_from: DerivedFrom = None
    # Not on the wire: the row's `source_trace` when the server writes one of the
    # prefixes `source_trace` refuses, as the accept of a correction plan does, or the
    # move marker, as memory.move does. The field's validator runs for a model the server
    # builds too, so the server's trace is no field.
    _trace: str = PrivateAttr(default="")
    # Not on the wire: the tags say in full where the row applies, as memory.move's do, so a
    # repeat of a scoped row's text that names no scope applies everywhere.
    _states_scope: bool = PrivateAttr(default=False)
    # Not on the wire: `pinned` keeps the pin of a stored row, whose `pinned_by` this is
    # (`provenance.carried_pin`), as a decision's rewrite and memory.move do. None: the
    # caller asks for the pin.
    _carried_pin: str | None = PrivateAttr(default=None)
    # Not on the wire: `only_for` said `branch` and the call names none, so the tags keep the
    # memory for its session (`set_commit.as_said`); this is what the answer advises then
    # (`fact_scope.branch_advisory`), "" otherwise.
    _branch_unknown: str = PrivateAttr(default="")
    # Not on the wire: the label `memory.set` computed for the write before it ran, which
    # its audit row records; None for an in-process caller that computes none.
    _label: LabelSet | None = PrivateAttr(default=None)
    # Not on the wire: whether a `merge` verdict reinforces the row merged into; off for
    # an entry of a bulk write that reinforces nothing (memory.import) written alone.
    _reinforce: bool = PrivateAttr(default=True)
    # Not on the wire: the op its audit row names; a bulk write's entry written alone for
    # its label is audited as the bulk op.
    _audited_as: str = PrivateAttr(default="memory.set")
    # Not on the wire: where the verdict's check leaves the identities and similarities of its
    # nearest candidates, for `older_notes`; None notes nothing.
    _near: list[Any] | None = PrivateAttr(default=None)

    @property
    def input_namespaces(self) -> tuple[str, ...]:
        """The namespaces the write's label names, under a row's own name for them, so a
        refusal reads them of an input as of a version row."""
        return self._label.entries if self._label is not None else ()

    @field_validator("expire_reason")
    @classmethod
    def _expire_reason(cls, v: str) -> str:
        return caller_reason(v)

    @field_validator("source_trace")
    @classmethod
    def _source_trace(cls, v: str) -> str:
        return caller_trace(v)


class OntologyNote(BaseModel):
    """What the namespace's vocabulary made of one term a write used.

    A note never means the write failed."""

    # The kind of term: `relation_verb` or `entity_type`.
    kind: NoteKind
    # The verb, type or entity as the write spelled it.
    name: str
    # alias (stored under the verb it names), unregistered, pending, retired (a verb the
    # vocabulary does not accept), type_unregistered, type_pending, type_ambiguous (a type
    # not stored), entity_not_named (a type given for an entity the write does not name,
    # not stored) or endpoint_type (an end of another type than the verb expects). An
    # extraction drops a type for an entity its fact does not name without a note.
    reason: NoteReason
    # The registered verb the fact was stored under; "" when nothing was stored under one.
    stored_as: str = ""
    # One sentence for the writer: what was stored, and what to do, if anything.
    text: str
    # The accepted term closest to `name`; "" for none.
    suggest: str = ""


def ontology_notes_field() -> Any:
    """The `ontology_notes` field of a write's answer: left out when empty, so an answer in
    a namespace with no vocabulary is unchanged."""
    return Field(default_factory=list, exclude_if=lambda notes: not notes)


class MemorySetOutput(LabelReply, AudienceEcho):
    version: int  # nanosecond version assigned by the server
    # True when the stored row is pinned: a write with `pinned=true`, or a restatement
    # of a pinned row.
    pinned: bool = False
    memory_id: str = ""  # UUID assigned to this insert; usable with memory.get_by_id
    # SHA-256 of the just-written value; usable as if_match_sha256 on next write.
    content_sha256: str = ""
    # The written row's lifecycle status (`active`, `conflicted`, `duplicate`,
    # `proposed`), as stored once the conflict check flagged it; "" on a write that
    # stored no row (merge, dry run).
    status: str = ""
    # Set when this write was tagged status='duplicate': memory_id of the
    # canonical semantically-identical row. Empty for non-duplicate writes.
    duplicate_of: str = ""
    # Echoed so a tool-call response carries citable factual data.
    namespace: str = ""
    # The key the request named; on a `merge` see `merged_into_key`.
    memory_key: str = ""
    # On a `merge` the store already held this content under
    # ANOTHER key; nothing was written at `memory_key`, so a get/lock/update of
    # it finds no row. This names the key that holds it ("" when it is this one).
    merged_into_key: str = ""
    # What this answer fell back on or left out (a provider, a store read or a gate),
    # each `source: effect (kind)`, such as `classify: caller_type_kept (ReadTimeout)`;
    # left out of the response when empty.
    degraded: list[str] = []
    # Set when the declared memory_type did not fit the value and the row was
    # stored under another type (currently: 'procedural' on a value that is not
    # a procedure body → 'semantic', tagged retyped_from:procedural). Empty when the
    # declared type was kept.
    retyped_from: str = ""
    # What the write-time conflict check decided about THIS write — clear | merge |
    # duplicate | conflict | refines | rejected (the last only on a dry run; a real write
    # answers 409). "pending" for a new memory that answered once stored: the check runs
    # after the answer, and a duplicate or conflict it finds shows on the row's `status`
    # (`memory.get`, `conflicts.list`). Empty when no check ran (a non-searchable type, a
    # 'high' sensitivity row).
    conflict_verdict: str = ""
    # The rows the verdict was reached against (closest first, at most five):
    # the key is the handle for memory.update, the excerpt what the store
    # holds. Empty on `clear`.
    peers: list[MemorySetPeer] = Field(default_factory=list)
    # Earlier notes near this one that it may have made untrue, nearest first, at most
    # `memory_set_older_max`; most still hold, and `next` says what to do. Only for a caller
    # that waits for the verdict; left out when empty.
    older: list[OlderNote] = Field(default_factory=list, exclude_if=operator.not_)
    # A short machine hint naming the op to reach for: memory.update(key) on a
    # conflict, memory.restore of each other key the write replaced, the key to read on
    # a merge into another key, memory.set with pinned=true on a merge the store has seen
    # before, what to do with the notes in `older`, who decides a row stored as a proposal,
    # who can protect an agent's pin where only people change protected memories, ""
    # otherwise.
    next: str = ""
    # True when this call wrote nothing: a `merge` (the store already held the
    # fact; its row was reinforced instead) or a dry run.
    noop: bool = False
    # Echo of the request's dry_run so a tool-call transcript is unambiguous.
    dry_run: bool = False
    # One line per thing the writer should know about the write: a shape of the value
    # to fix on the agent's side (base64, JSON inside a string, an oversized value),
    # `not_searchable: ...` for a type memory.search leaves out (episodic, profile), and
    # `review_required: ...` when the namespace's review rule stored the write as a
    # proposal, `scope_kept: ...` when a restatement that names no scope kept the row's
    # session, branch or person, `everywhere_kept: ...` when a restatement's `repo:` tag was
    # not stored as the row applies in every repository, `repository_kept: ...` when it was not
    # as a person stands behind the row, `branch_unknown: ...` when a write with
    # `only_for: "branch"` was kept for its session, `still_undecided: ...` when a decided
    # write merged into a memory nobody decided, and `ownerless_namespace: ...` when this
    # first write registered the namespace with no owner. A line may begin with its code and a
    # colon. The write succeeded regardless; this is advice, not a verdict.
    advisories: list[str] = Field(default_factory=list)
    # Verbatim chunk rows this write added to the chunk plane
    # for a long searchable value (0 for a short value, a non-searchable type,
    # a merge or a dry run). Chunks are a second way to find the row, not a
    # condition of the write: a chunk failure leaves the row in and this 0.
    chunks_written: int = 0
    # Notes on terms this write used that the namespace's vocabulary does not hold as
    # written. A note never means the write failed; nothing needs retrying. Empty, and
    # left out of the answer, when the write states no fact: a dry run, a proposal, a
    # 'high' row, or a merge into another writer's row.
    ontology_notes: list[OntologyNote] = ontology_notes_field()
    # True when the memory was saved as the person's private note, in `namespace`, their own.
    # An answer to `private: true` without it is a failed save. The three fields are left out
    # of every other answer.
    private: bool = Field(default=False, exclude_if=operator.not_)
    # The team namespace the private note is about; left out when that is the person's own.
    private_to: str = Field(default="", exclude_if=operator.not_)
    # Said when the team's namespace records conversations: the note is private, the
    # conversation it was written in is not.
    recorded_conversation_note: str = Field(default="", exclude_if=operator.not_)
    # Not on the wire: the row this write stored, for an in-process caller that ranks it
    # without reading it back (`standing.behind`); empty when nothing was stored.
    _row: dict[str, Any] = PrivateAttr(default_factory=dict)
    # Not on the wire: whether the write states its `relations` and `entity_types` on a row
    # that may hold graph facts (`graph_holders.states_graph_facts`), the row it stored or,
    # on a merge, the writer's own row, and not in the target's derived shadow; its
    # `ontology_notes` are answered only then.
    _states_facts: bool = PrivateAttr(default=False)
    # Not on the wire: the pairs of the write's `entity_types` that resolved, once it states
    # its facts: those it stores as type rows. A bulk write adds them to its
    # `types_resolved` for an entry it wrote alone.
    _types_resolved: int = PrivateAttr(default=0)
    # Not on the wire: the label the write stored, or would store: its own with the
    # replaced version's added (`labels.stored_label`), which the answer names.
    _label: LabelSet | None = PrivateAttr(default=None)
    # Not on the wire: the detail of the refusal the write raises where its dry run answers
    # the verdict `rejected` (a pinned key, a pinned peer, or an agent's pin beside a
    # protected memory); None for any other answer.
    _refusal: dict[str, Any] | None = PrivateAttr(default=None)


class MemoryDeleteInput(_Identity):
    # The key to delete: tried under this identity, then the same user's row under
    # any agent.
    memory_key: str


class MemoryDeleteVersionInput(_Identity):
    # The key to delete, under this exact identity: another agent's row of it is never read.
    # `agent` must be concrete, not "*".
    memory_key: str
    # The version to delete, as memory.get answered it. A row rewritten since is kept. A
    # decimal string is accepted: a nanosecond version is above 2^53, which a JavaScript
    # number rounds.
    version: int | str
    # True withdraws the version: its tombstone, check, derived rows and removal record
    # are written as for any delete, and no refusal is recorded, so the same text can be
    # written again and the version restored. For a caller removing its own copy of a
    # source, as `loom import --prune` does. The name holds the word `version` on purpose:
    # a server a release behind refuses the call as a misspelling of `version`, where it
    # would serve any other name as a refusing delete.
    withdraw_version: bool = False

    @field_validator("version")
    @classmethod
    def _decimal(cls, v: int | str) -> int:
        return version_number(v)


class MemoryUnpinInput(_Identity):
    """Remove the write-time pin from one live memory.

    This is deliberately a separate operation from ``memory.pin``: pin stays
    idempotently reinforcing, while unpin is the privileged loosening action.
    """

    # The key to unpin: tried under this identity, then the same user's row
    # under any agent, matching memory.delete's key resolution.
    memory_key: str


class MemoryUnpinOutput(BaseModel):
    unpinned: bool  # False when the key is absent or already unpinned.
    reason: str = ""  # "not_found" | "not_pinned" on an idempotent no-op.
    memory_id: str = ""
    version: int | None = None


class MemoryDeleteOutput(BaseModel):
    """Soft-deleted via tombstone (new row with `tombstoned_at = now()`).

    The delete records a permanent refusal of the removed value: memory.restore does
    not reverse this tombstone, and a later write for the same user in the namespace
    whose value is or contains it is refused.
    """

    # True when a live row was found and a tombstone version written over it.
    tombstoned: bool
    # Nanosecond version of the tombstone row; when nothing was found, a fresh
    # number that no row carries.
    version: int
    # False when no live row of this key exists for the caller's user under any agent or
    # session (under the `*` agent with a session named, in that session) — already
    # deleted, or never written.
    found: bool = True
    # When nothing was deleted, why, and the user_id the key is live under when the call
    # named no user (under the `*` agent with a session named, in that session); "" when a
    # row was deleted.
    next: str = ""
    # Consolidated summaries you can read built from this key (tag `src:<key>`): retired
    # when none of their sources survive, else downgraded to `conflicted`.
    dependents_tombstoned: int = 0
    # Summaries you can read built from this key that keep a live source: set to
    # `conflicted`.
    dependents_downgraded: int = 0


class MemoryDeleteVersionOutput(BaseModel):
    # True when the row still had `version` and a tombstone was written over it.
    tombstoned: bool
    # Nanosecond version of the tombstone row; 0 when nothing was deleted.
    version: int = 0
    # False when no live row of this key exists under this identity.
    found: bool = True
    # "version_changed" when the live row no longer carries `version`, or moved on while
    # the delete ran (its tombstone then stays in the key's history, under the newer row).
    reason: str = ""
    # Consolidated summaries you can read built from this key (tag `src:<key>`): retired
    # when none of their sources survive, else downgraded to `conflicted`.
    dependents_tombstoned: int = 0
    # Summaries you can read built from this key that keep a live source: set to
    # `conflicted`.
    dependents_downgraded: int = 0


class MemoryRestoreInput(_Identity):
    """Reverse an automatic retirement or a withdrawal when no refusal blocks the value.
    A withdrawal is a version removed by `memory.delete_version` with `withdraw_version`;
    a deletion or an erasure records the refusal. An `agent` of `*` answers 422: name the
    agent the row was written under."""

    # The key to restore, under this exact identity (no namespace-wide fallback).
    memory_key: str
    # Precondition: restore only a row still retired behind this memory, as a
    # `memory.auto_supersede` record names it; a row deleted, revived or retired
    # behind another memory since is left as it is.
    if_superseded_by: str = ""
    # Precondition: restore only a row still retired (`superseded`), never undo a
    # delete. For a caller that cannot see which memory the row retired behind;
    # `if_superseded_by` implies it, so either is enough and both are harmless.
    only_if_superseded: bool = False


class MemoryRestoreOutput(BaseModel):
    # True when a live version was written back; False on a no-op, a miss or `expired`.
    restored: bool
    # Empty / None when nothing was tombstoned or superseded for this key (no-op).
    memory_id: str | None = None
    # Version of the restored row, or of the already-live row on a no-op.
    version: int | None = None
    # Surfaces "you missed the window" cleanly rather than 404-ing.
    expired: bool = False
    # True when the deleted row's text was redacted: there is nothing to bring back.
    redacted: bool = False
    # What the row was restored FROM: "tombstoned" (a tombstone with no refusal, such as an
    # expiry, a decision retired with its document, a conflict drop, a duplicate resolve
    # or a withdrawal) or "superseded" (an automatic retirement reversed). Empty on a
    # no-op.
    from_status: str = ""


class MemoryStatusesInput(ReplyResume):
    """The current status of some memories, by id: which automatic retirements still
    stand (the Review queue's Auto-resolved tab reads it)."""

    org: str
    namespace: str
    # Ids this namespace does not hold are left out, including one replaced by a racing
    # first write of the same key. An id past 64 characters refuses the request; a
    # malformed one is left out.
    memory_ids: list[Annotated[str, Field(max_length=64)]] = Field(
        ..., min_length=1, max_length=5000
    )


class MemoryStatus(BaseModel):
    memory_id: str
    # The row's status now (`active`, `conflicted`, `superseded`, ...); `deleted` when
    # tombstoned.
    status: str
    # The memory a `superseded` row is retired behind; empty otherwise.
    superseded_by: str = ""
    # Past its `expires_at` and not swept yet: recall no longer serves it, and
    # `memory.touch` with `clear_expiry` brings it back.
    expired: bool = False


class MemoryStatusesOutput(BaseModel):
    # One entry per id the namespace holds inside the read scope.
    rows: list[MemoryStatus] = Field(default_factory=list)


class MemoryAutoRetirementsInput(ReplyResume, PerItemInput, AudienceInput):
    """The memories Loom retired on its own (the conflict resolver, `newest_wins`),
    newest record first, inside the request's read scope."""

    org: str
    namespace: str
    # Only records written at or after this time; unset, the last 30 days.
    since: datetime | None = None
    # Retired memories per page, 1 to 200 (default 50). A record's entries are never split
    # across pages, so a page can hold more; under a narrowed read scope it can hold fewer,
    # even none, with `next_cursor` set.
    limit: int = Field(default=50, ge=1, le=200)
    # The `next_cursor` of the previous page; unset, the newest page.
    cursor: str | None = None


class MemoryAutoRetirement(BaseModel):
    # When the retirement was recorded.
    ts: datetime
    # Why it retired: `conflict_resolver`, `same_key_newest_wins`,
    # `newest_wins_contradiction`, `value_update`, `kept_in_review` (its writer kept a
    # session memory that replaces it), `decision_supersedes` (a decision.record named it
    # in `supersedes`), or `clean_up_misleading` or `clean_up_unused` (the automatic clean-up
    # expired it: nothing replaced it).
    reason: str
    memory_id: str
    memory_key: str
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    # The memory it retired behind, and that memory's key.
    superseded_by: str = ""
    superseded_by_key: str = ""
    # The conflict resolver's label for the pair (`update`); empty on other paths.
    label: str = ""
    # The re-read after the write could not confirm the retirement took effect.
    unconfirmed: bool = False
    # The conflict resolver's judgement; empty (None for the confidence) on other paths.
    judge_verdict: Annotated[str, CONTENT] = ""
    judge_confidence: float | None = None
    judge_model: str = ""
    judge_prompt_version: str = ""
    # Captured-memory settlement metadata; empty on other automatic paths.
    applied_policy: str = ""
    winner_capture_origin: str = ""
    retired_capture_origin: str = ""
    # Why the clean-up expired it ("Misled 3 times, used once"); empty on other paths.
    detail: Annotated[str, CONTENT] = ""


class MemoryAutoRetirementsOutput(AudienceEcho):
    # One row per retired memory, newest record first. `memory.statuses` tells which
    # still stand; `memory.restore` undoes one. A memory the clean-up expired takes
    # `memory.touch` with `clear_expiry` until the expiry sweep deletes it, and
    # `memory.restore` after.
    rows: list[MemoryAutoRetirement] = Field(default_factory=list)
    # Pass back as `cursor` for the next, older page; None when this page is the last.
    next_cursor: str | None = None


class MemoryClearInput(BaseModel):
    """Bulk-tombstone memories in one scope.

    At least one of `user_id` or `agent` must name a concrete value other than `'-'`;
    anything wider is refused at the handler (use `erasure.request` with
    `scope_type: namespace`).
    `confirm_subject` must equal one of those concrete values — guards against UI-dropdown
    accidents.
    """

    org: str
    namespace: str
    # The user whose rows are cleared (`'-'` for rows with no user); `'*'` or unset clears
    # every user's.
    user_id: str | None = None
    # The agent whose rows are cleared; `'*'` clears every agent's, and unset clears every
    # agent's over HTTP but only the calling client's over MCP.
    agent: str | None = None
    # Must equal the concrete `user_id` or `agent` being cleared (`'*'` and `'-'` never
    # confirm); anything else is a 400.
    confirm_subject: str = Field(..., min_length=1, max_length=256)


class MemoryClearOutput(BaseModel):
    """Tombstone (not hard-delete) across loom.memory + loom.memory_embeddings.
    Cleared values get the permanent refusal a memory.delete records: memory.restore
    brings none back, and a later write for the same user in the namespace whose value
    is or contains one is refused."""

    # UTC time the clear ran.
    cleared_at: datetime
    rows_affected: dict[str, int]  # {table_name: rows_tombstoned}
    total: int  # sum across all tables
    # Live rows in scope that carried a lock in force and were left alone.
    locked_skipped: int = 0
    # Live rows in scope that were left because a person pinned or verified them and the
    # namespace's `memory_protection` lets only a person's own call delete one.
    skipped_protected: int = 0


class MemoryTouchInput(_Identity):
    """Change only a memory's expiry: set a new TTL (`ttl_seconds`) or clear
    it (`clear_expiry`), for one key or up to 1,000 (`memory_keys`). Use
    `clear_expiry_at_version` to clear only one reviewed revision, without
    rewriting its value, entities, conflict state or reinforcement. The embedding rows
    get the new expiry by a versioned re-emit."""

    # One key to touch; send it or `memory_keys`, not both.
    memory_key: str = ""
    # Many keys of the same identity in one call — one read,
    # one loom.memory insert, one batched embedding re-emit.
    memory_keys: list[str] = Field(default_factory=list, max_length=1000)
    # Send one of ttl_seconds, clear_expiry or clear_expiry_at_version.
    ttl_seconds: int | None = Field(default=None, ge=1)
    # "never expire" — expires_at becomes NULL, and the row's `on_expire` and
    # `expire_reason` go with it.
    clear_expiry: bool = False
    # Clear only the named version of one memory_key. An integer or its decimal
    # text. Send this alone so a server that ignores it has no expiry to apply.
    clear_expiry_at_version: ReviewedVersion | None = None
    # Optionally re-declare the post-action alongside the new expiry.
    on_expire: Literal["", "tombstone", "demote", "anonymize"] = ""
    # Why the new expiry is set (at most 512 chars, not starting with `blacklist.sweep:`);
    # '' keeps the row's reason, unless `clear_expiry` drops it.
    expire_reason: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=512)

    @field_validator("expire_reason")
    @classmethod
    def _expire_reason(cls, v: str) -> str:
        return caller_reason(v)

    @model_validator(mode="after")
    def _shape(self) -> MemoryTouchInput:
        if bool(self.memory_key) == bool(self.memory_keys):
            raise ValueError("pass exactly one of `memory_key` or `memory_keys`")
        if self.clear_expiry_at_version is not None:
            if (
                self.memory_keys
                or self.clear_expiry
                or self.ttl_seconds is not None
                or self.on_expire
                or self.expire_reason
            ):
                raise ValueError(
                    "pass only memory_key and clear_expiry_at_version to clear one version"
                )
            return self
        if (self.ttl_seconds is not None) == bool(self.clear_expiry):
            raise ValueError(
                "use one of ttl_seconds, clear_expiry: true or clear_expiry_at_version"
            )
        return self


class _MemoryVersionOutput(BaseModel):
    # Nanosecond version. Absent on a miss or when only individual results have versions.
    version: int | None = None
    # The same version as decimal text for a client whose numbers can round it.
    version_text: str | None = None

    @model_validator(mode="after")
    def _set_version_text(self) -> _MemoryVersionOutput:
        self.version_text = None if self.version is None else str(self.version)
        return self


class MemoryTouchResult(_MemoryVersionOutput):
    memory_key: str
    # False when the key doesn't exist (or is tombstoned), or is one of `skipped_protected`.
    touched: bool
    expires_at: datetime | None = None


class MemoryTouchOutput(_MemoryVersionOutput):
    touched: bool  # single key: False when it doesn't exist; many: any touched
    # The new expiry of the touched rows; None when cleared or none touched.
    expires_at: datetime | None = None
    # With `memory_keys`, one row per asked key.
    results: list[MemoryTouchResult] = Field(default_factory=list)
    # With `memory_keys`, how many keys were touched; 0 for one key.
    touched_count: int = 0
    # With `memory_keys`, the keys left as they are: the new expiry would end a memory a
    # person pinned or verified sooner, which the namespace's `memory_protection` lets only
    # a person's own call do. A call for one key answers 423 LOCKED instead.
    skipped_protected: list[str] = Field(default_factory=list)


class MemoryListInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    """List memory keys under this identity, optionally filtered.

    Capped at 1000 entries per call and paged by `offset`. `sort_by`:
    "recency" (created_at DESC) or "score" (most helpful first: reported use,
    citations and evidence count, being shown does not).
    `quotas` enforces per-memory_type slot counts when sort_by=score, e.g.
    {"observation": 8, "principle": 5} returns at most 13 rows.

    With `known_as_of` or `as_of` the list is read from the version history: the keys
    held at that time, in key order, paged by `cursor`, with a `coverage` block.
    """

    # Only keys that start with this string; None or '' = every key.
    prefix: str | None = None
    # Only rows of this memory type; None = every type.
    memory_type: MemoryType | None = None
    # Exact-match on source_trace — e.g. "conversation:<thread_id>" to list the
    # memories a given conversation produced. A moved row matches its trace as written.
    source_trace: str | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # At most this many entries; `truncated` says when more exist.
    limit: int = Field(default=100, ge=1, le=1000)
    # Page offset for paginated browsing (recency sort). Rows [offset, offset+limit).
    offset: int = Field(default=0, ge=0)
    # The two counts (`total`, `today`) and the
    # namespace version, no rows — for a caller that shows a number (the
    # Setup page's namespace total). Hidden from the MCP listing.
    count_only: bool = False
    # The preview length the caller shows. Each
    # entry's `value` is cut to this many characters (the stored preview is
    # 2,048); `value_truncated` says when the row holds more. Hidden from the
    # MCP listing; agents keep the full preview.
    preview_chars: int = Field(default=2048, ge=40, le=2048)
    # `recency` (newest first) or `score` (the most helpful first, by what readers
    # reported: use, citations and evidence, less harm; then the newest). Being shown
    # does not count, and a pinned memory keeps the count it was written with.
    sort_by: Literal["recency", "score"] = "recency"
    # With `sort_by: score`, the most entries per memory type (`{"principle": 5}`);
    # a type not named, or at 0, is uncapped. Ignored for `recency`.
    quotas: dict[str, int] | None = Field(default=None, fail_fast=True)
    # Also return tombstoned rows; memory.restore brings one back within 14 days unless
    # its value is refused.
    include_tombstoned: bool = False
    # `status='duplicate'` rows are skipped (their canonical is
    # in the same scan) unless asked for.
    include_duplicates: bool = False
    # `status='superseded'` rows (a later write replaced them)
    # are skipped unless asked for; a served entry carries its `status`.
    include_superseded: bool = False
    # `status='proposed'` rows (facts on trial) are skipped
    # unless asked for; `memory.proposals` lists them with their graded counts.
    include_proposed: bool = False
    # World time: for each key, the version whose content held on that date, among those
    # held at `known_as_of` (now when it is not sent), read from the version history as
    # memory.get's `as_of` reads it. None = no world-time question.
    as_of: datetime | None = None
    # Record time: the keys a list with no time field would have returned at that
    # instant, from the version history, in key order. None = what is held now.
    known_as_of: datetime | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # With a time field: leave out an entry whose world start was not stated by its
    # writer (the coverage counts it). Refused without a time field.
    stated_dates_only: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # The `next_cursor` of the previous page of a list at another time. Send it with
    # the same time fields and filters as the first request: every page then reads the
    # first page's record time. `limit` may change. None = the first page.
    cursor: str | None = Field(default=None, max_length=4096, json_schema_extra=MCP_HIDDEN)
    # Only rows carrying any one of these tags, in any case; empty = no tag filter.
    tags: list[str] = Field(default_factory=list, max_length=64)
    # Require every one of `tags` instead of any one; default off. Not in the MCP listing:
    # the dashboard's stacked tag chips set it.
    tags_every: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Only the private notes about this team's namespace. Send it with your own namespace,
    # which `private_namespace` names, to read past the 50 a team's list shows. '' = no
    # filter. Hidden from the MCP listing.
    private_to: str = Field(default="", json_schema_extra=MCP_HIDDEN)
    # Only rows whose value or key holds this text, any case (a high row by its key
    # only) — the keyword filter of a browse page's search box, which must find every
    # row that names a word (a ranked search returns its top k and misses the rest).
    # A scan of the namespace's values; None or '' = no filter. Hidden from
    # the MCP listing: agents search with memory.search.
    contains: str | None = Field(default=None, max_length=200, json_schema_extra=MCP_HIDDEN)
    # Only the memory whose id starts with this marker's 12 hex digits ("loom:<12>.<8>", the
    # marker an instruction-file line or a rules PR carries), in this namespace. The
    # dashboard's search box sends it for a pasted marker. '' = no filter.
    marker: str = Field(
        default="", pattern=r"^(loom:[0-9a-f]{12}\.[0-9a-f]{8})?$", json_schema_extra=MCP_HIDDEN
    )
    # Only memories a repository's instruction file carries (`present`, a kept line included)
    # or whose line a review declined (`declined`, an undone decline left out). '' = no
    # filter. Hidden from the MCP listing: the dashboard's Status select sends it.
    instruction_state: Literal["", "present", "declined"] = Field(
        default="", json_schema_extra=MCP_HIDDEN
    )
    # Only memories kept for one session, one branch or one person (`fact_scope`), or the
    # session and branch memories that `ended` (the session idled, the branch merged). '' =
    # no filter. Hidden from the MCP listing: the dashboard's Status select sends it.
    applies: Literal["", "session", "branch", "person", "ended"] = Field(
        default="", json_schema_extra=MCP_HIDDEN
    )
    # Only pinned rows. The dashboard's Pinned status reads with it so a pinned row older
    # than the rows one read returns is still listed. Hidden from the MCP listing:
    # agents get pinned rows from the session context.
    pinned_only: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Only rows whose status is `conflicted`, each listed as its own row (another agent's or
    # user's row under the same key is not). The dashboard's Conflicted status reads with
    # it. Hidden from the MCP listing: agents read conflicts with conflicts.list.
    conflicted_only: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Only rows that read undecided (memory_stage.UNDECIDED_SQL): an idea put forward and
    # never decided, or a coding capture's preference, decision or constraint said by the
    # assistant alone. Hidden from the MCP listing: agents meet undecided rows labelled in
    # search.
    undecided_only: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Only deleted rows within the 14-day grace window, and rows past an expiry that deletes
    # them (`expired`), newest first whatever `sort_by` says; `restore_refused` marks a
    # row a restore would refuse, for a caller with the role a restore needs. Hidden from
    # the MCP listing: it is a recovery view.
    deleted_only: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Fields to keep; each entry also keeps `memory_key`, `sensitivity`, `said_by`, `stage`,
    # `kind_state`, `protected`, `expired`, `instruction_refs`, `private`, `private_to`, the
    # scope and code state fields and a copied row's `source_class`. A deleted entry also
    # keeps `restore_refused`, and an entry of a list at another time `verdict`, `withheld`,
    # `since` and `source_class`. Empty = every field. See MemoryGetInput.fields.
    fields: list[str] = Field(default_factory=list, max_length=64)
    # The `namespace_version` a previous answer
    # carried. When the namespace's newest version is still that one the
    # answer is `unchanged: true` with no rows, no total and no today-count
    # — a poll that learns "nothing moved" costs one small read. A first page
    # still carries the caller's private notes, which the version leaves out.
    # Omit it (agents, first loads) for the full answer.
    # A decimal STRING on the wire: the version is a nanosecond timestamp
    # above 2^53, which a JavaScript client rounds when it is a number.
    known_version: int | str | None = None
    # Not on the wire. False skips the count behind `today`: the list of the private notes
    # beside a team's page has no use for it.
    _count_today: bool = True
    # Not on the wire. The loop time the page's `restore_refused` marks are read by, None
    # for the lookup's own bound alone: the list of the private notes beside a team's
    # page is cut at a time of its own, and its marks stop short of it.
    _marks_by: float | None = None


class _MemoryListEntry(
    ProjectedRow,
    PastTimeItem,
    CodeStateOptional,
    DecisionTrustOptional,
    KindStateOptional,
    PrivateNoteOptional,
):
    # `_projection` is the requested field whitelist plus
    # `read_projection.LIST_ENTRY_ALWAYS` (and `verdict`, `withheld` and `since` on a list
    # at another time), or None = every field. The serializer drops a non-copied
    # `source_class` only from an entry of today's list.
    @model_serializer(mode="wrap")
    def _omit_past_time_fields_and_project(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        # The verdict, its item fields and the version's provenance only on an entry of
        # a list at another time: an entry of today's list keeps its shape, but for the
        # class of a row copied from outside Loom, by which the prompt fence tells its
        # text (`prompt_fence.fence_untrusted`).
        data: dict[str, Any] = handler(self)
        if self.verdict is None:
            without_past_time_fields(data, "actor", "valid_to")
            if not copied_class(self.source_class):
                data.pop("source_class", None)
        # An org that never synced an instruction file pays no tokens for the field.
        if not self.instruction_refs:
            data.pop("instruction_refs", None)
        # Only a row the namespace's protection covers says so.
        if not self.protected:
            data.pop("protected", None)
        if not self.expired:
            data.pop("expired", None)
        if not self.restore_refused:
            data.pop("restore_refused", None)
        without_unscoped_fields(data)
        without_unset_code_state(data)
        without_unset_trust(data, self)
        return _project_fields(data, self._projection)

    memory_key: str
    # The row's id, as memory.get answers it: what knowledge.list `deleted_only` names in
    # `decisions_restorable_ids`. "" where the list does not read it (a list at another
    # time that serves no value).
    memory_id: str = ""
    memory_type: MemoryType
    confidence: float
    version: int
    # The same version as a decimal string, exact for a JavaScript caller; set from
    # `version`.
    version_text: str = ""
    # Provenance, e.g. "conversation:<thread_id>" for seeder-promoted facts; free text
    # its writer sent.
    source_trace: Annotated[str, CONTENT] = ""
    created_at: datetime
    # Last write to this key; distinct from created_at. NULL = never updated.
    updated_at: datetime | None = None
    expires_at: datetime | None = None
    # Past its `expires_at` and waiting for the sweep to delete it: recall no longer serves
    # it. Left out unless true.
    expired: bool = False
    valid_at: datetime | None = None  # real-world time the fact became true; NULL = unsupplied
    tombstoned_at: datetime | None = None  # None for live rows
    # On a `deleted_only` list, for a caller who holds the role memory.restore needs on
    # the namespace: the refusal policy holds this deleted row's whole text as a deleted
    # value, so a restore of it is refused. It is the row a deletion removed, or another
    # deleted row of its user with the same text. Left out unless true, and an entry
    # without the mark says nothing: a viewer's entry carries none, and neither does one
    # of a read narrowed to a user, a session or an audience, a `high` row, a row whose
    # value is not text or is longer than its preview, a row whose text respells a refused
    # one or holds it inside other text, or any row when the caller's role or the policy
    # could not be read, or not in time (`degraded` then names `restore_refusals_unread`).
    restore_refused: bool = False
    # Lifecycle state from loom.memory.status, so a superseded row served on
    # request is recognisable.
    status: str = "active"
    pinned: bool = False
    verified_by: str = ""
    verification: str = "none"  # human | process | stale | none
    # True where the namespace's `memory_protection` is `people` and a person pinned the
    # row or verified its current text: only a person may change it. Left out otherwise.
    protected: bool = False
    # Who said it and whether anyone decided it, as on memory.get; derived from `tags`,
    # `memory_type`, `pinned` and `verification`. `stage` rides every projected entry.
    said_by: SaidBy = ""
    stage: MemoryStage = ""
    # Where the row applies, from `tags`, as on memory.get; left out on a row that
    # applies everywhere.
    fact_scope: FactScope = "everywhere"
    # The branch a branch row is kept for, from `tags`, as on memory.get: left out on any
    # other row and when no `branch:` tag is a branch name in a line's form.
    fact_branch: str = ""
    # Whose a person row is, as on memory.get, which the list sets; left out on any other
    # row.
    fact_scope_label: str = ""
    # A session or branch row whose session idled or whose branch merged; left out
    # unless true.
    fact_scope_ended: bool = False
    evidence_count: int = 1
    recall_count: int = 0
    last_recalled_at: datetime | None = None
    tags: Annotated[list[str], CONTENT] = Field(default_factory=list)
    entities: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Writer's identity tuple, so cross-agent list views (agent="*") can re-issue
    # per-row memory.get with the strict identity that wrote each row.
    agent: str = ""
    user_id: str = ""
    session_id: str = ""
    # Serialized value, for the header search bar's client-side substring filter.
    value: dict[str, Any] | list[Any] | str | int | float | bool | None = None
    # The row's value is longer than the `value`
    # sent (the preview was cut), so a caller that needs the whole value
    # reads the row; the stored hash and cap ride so it need not otherwise.
    # A high row comes with no value, no hash and no entities: read it by key.
    value_truncated: bool = False
    content_sha256: str = ""
    char_limit: int | None = None
    # Sensitivity tier ('' | low | medium | high); the server withholds a high row's value.
    sensitivity: str = ""
    # Who wrote the version served (`actor`) and when its content stops holding
    # (`valid_to`), only on an entry of a list at another time; how its content came to
    # be held (`source_class`, `server.core.ifc`) there, and on an entry of today's list
    # when the row was copied from outside Loom (`imported`, `external`), by which the
    # prompt fence tells its text. A row that stores no class, or one this build does not
    # know, names `imported` (`provenance.fenced_class`).
    actor: str = ""
    source_class: str = ""
    valid_to: datetime | None = None
    # The row's label, to a reader of the row: the namespaces it is hidden from readers
    # without, and the removals that lapsed. Absent for an unlabelled row.
    label: LabelView | None = Field(default=None, exclude_if=lambda value: value is None)
    # The repositories whose instruction files carry this memory, or whose review declined
    # or kept its line, as on memory.get. Comes with every entry, projected or not, and is
    # left out when there is none.
    instruction_refs: list[InstructionRef] = Field(default_factory=list)

    @model_validator(mode="after")
    def _derived(self) -> _MemoryListEntry:
        self.version_text = str(self.version)
        self.said_by = memory_stage.said_by_of(self.tags)
        self.stage = memory_stage.stage_of(
            self.memory_type,
            self.tags,
            person_attested=self.verification == "human",
            pinned=self.pinned,
        )
        self.fact_scope, self.fact_branch = wire_of(self.tags)
        self.mark_private(self.tags)
        return self


class MemoryListOutput(AudienceEcho, HoldsPrivateNotes):
    @model_serializer(mode="wrap")
    def _omit_past_time_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # `next_cursor` only on a list at another time.
        data: dict[str, Any] = handler(self)
        if self.coverage is None:
            data.pop("coverage", None)
        if self.coverage is None or self.coverage.clock is None:
            data.pop("next_cursor", None)
        return data

    # The matching rows in the requested order; empty on an `unchanged` poll.
    entries: list[_MemoryListEntry]
    # true when more rows matched than `limit`, or, on a list at another time, when the
    # page ended before the end of the scope
    truncated: bool
    # Rows this page read from `offset`, those left out included: the next page's offset is
    # `offset + rows_read`, which `len(entries)` understates when the authority dropped a
    # row or a row's listed version was gone before its value was read. Such a row's key
    # was written again, or erased, while the page was read.
    rows_read: int = 0
    # Total rows matching this scope (ignores `limit`), so callers can show
    # "N of TOTAL". 0 on an `unchanged` poll, which carries no counts.
    total: int = 0
    # Of `total`, how many were created since UTC midnight today — the true
    # "today" count (not the truncated page count the day-group headers show).
    today: int = 0
    # The namespace's newest memory version (any
    # agent, any status — every write moves it). Send it back as
    # `known_version` to learn cheaply whether anything changed. "" when the
    # namespace has no rows, the read did not compute it, or a write landed while the
    # rows were read.
    namespace_version: str = ""
    # True when `known_version` matched: entries, total and today were not
    # read and are their defaults, but a first page still carries the private
    # notes below. A client reads those on every poll: a saved note does not
    # move `namespace_version`.
    unchanged: bool = False
    # When a `prefix` listing is empty, how many rows under
    # the prefix it left out as `duplicate`/`superseded`, and the flag that
    # serves them. 0 / "" otherwise.
    # A prefix listing is a lookup by name, so an empty one names what it hid.
    hidden: int = 0
    # A sentence naming those hidden rows and the flag that lists them; '' otherwise.
    hidden_hint: str = ""
    # What the list covers and what it may leave out: the memory read and what the
    # request's audience withheld, or the past-time block on an answer to a request that
    # sent a time field. Such an answer is in key order and carries no counts: `total`,
    # `today` and `hidden` are 0.
    coverage: Coverage | None = None
    # On a list at another time, the position after this page: send it as `cursor` with
    # the same time fields and filters. Set exactly when `truncated` is true.
    next_cursor: str | None = None
    # The parts of the answer that could not be read, as "<op>: <what is missing>":
    # `memory.list: code_links_dropped` when no entry could carry its `code_state`,
    # `memory.list: private_notes_unread` when some private notes are missing. Those are the
    # caller's own notes below, not read in time or with no room in the reply.
    # `memory.list: restore_refusals_unread` says the page's deleted entries were not
    # checked for `restore_refused`. Left out when the answer is whole.
    degraded: list[str] = Field(default_factory=list)
    # On a first page, an `unchanged` one included, the caller's own private notes about
    # this namespace that pass the list's filters (its `agent` aside), in the list's own
    # order and at most 50, each with `private: true`. They are in no count above. Left out,
    # as the two fields below are, for a caller who has none.
    private_entries: list[_MemoryListEntry] = Field(default_factory=list, exclude_if=operator.not_)
    # How many of those notes there are; the one private field of a `count_only` answer.
    private_total: int = Field(default=0, exclude_if=operator.not_)
    # The caller's own namespace, which holds them. Past 50, list it with `private_to` set
    # to this namespace.
    private_namespace: str = Field(default="", exclude_if=operator.not_)


# ============================================================
# memory.get_by_id / memory.update_by_id — opaque-UUID addressing
# ============================================================


# The most keys one memory.keys answer carries.
MEMORY_KEYS_MAX = 100_000  # not a setting: a wire bound the request schema and SDKs publish


class MemoryKeysInput(ReplyResume, PerItemInput):
    org: str
    namespace: str
    # The most keys to answer; `truncated` says when the namespace holds more.
    limit: int = Field(default=MEMORY_KEYS_MAX, ge=1, le=MEMORY_KEYS_MAX)


class MemoryKeyRef(BaseModel):
    agent: str
    user_id: str
    session_id: str
    memory_key: str


class MemoryKeysOutput(BaseModel):
    # The identity and key of every row memory.list serves with every identity at "*",
    # `include_superseded` and `include_duplicates`, read by one statement, so the set is
    # the namespace at one moment (memory.list reads a page at a time). Deleted, rejected
    # and proposed rows are left out.
    keys: list[MemoryKeyRef]
    # True when the namespace holds more than `limit` such rows.
    truncated: bool = False


class MemoryGetByIdInput(ReplyResume, PerItemInput, AudienceInput):
    org: str
    memory_id: str  # UUID returned by memory.set
    # Record time and world time, as on memory.get: the answer comes from the version
    # history of the id's key and carries a verdict and a coverage block.
    known_as_of: datetime | None = Field(default=None, description=KNOWN_AS_OF_HELP)
    as_of: datetime | None = Field(default=None, description=AS_OF_HELP)
    # With a time field: withhold a version whose world start its writer did not state.
    stated_dates_only: bool = False
    # True answers a 'high' row without its value or hash, and audits no sensitive read.
    omit_high_value: bool = False
    # True also answers the decision's review records, oldest first, with a correction's
    # text before and after; reject reasons and notes only to writers. Unlisted on MCP:
    # every read carries `confirmation`, and the history is for a person reading it.
    include_reviews: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # True also answers `entity_types`, as on memory.get. Unlisted on MCP.
    with_entity_types: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)


class MemoryGetByIdOutput(
    PastTimeItem,
    CodeStateOptional,
    DecisionTrustOptional,
    DecisionPeopleOptional,
    KindStateOptional,
    AudienceEcho,
    _MemoryVersionOutput,
):
    @model_serializer(mode="wrap")
    def _omit_past_time_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.verdict is None:
            without_past_time_fields(data, "status")
        if self.coverage is None:
            data.pop("coverage", None)
        if not self.instruction_refs:
            data.pop("instruction_refs", None)
        if not self.upstream_changes:
            data.pop("upstream_changes", None)
            data.pop("upstream_changes_more", None)
        without_names_replaced(data)
        if self.use_guidance is None:
            data.pop("use_guidance", None)
        if not self._entity_types_read:
            data.pop("entity_types", None)
        without_unset_code_state(data)
        return without_unset_trust(data, self)

    # False when no live row carries this id in the org, its namespace is soft-deleted or
    # the caller cannot read it, or the caller can read more than one holding it (a
    # restored namespace keeps the ids; use memory.get by key). With a time field: true
    # when a version of the id's key answers (`verdict` is `value` or `redacted`).
    found: bool
    # What the answer covers: the past-time block with a time field, else the memory read
    # and what the request's audience withheld.
    coverage: Coverage | None = None
    # The lifecycle status of the version served; only with a time field.
    status: str | None = None
    # The id asked for; '' when not found.
    memory_id: str = ""
    namespace: str = ""
    agent: str = ""
    user_id: str = ""
    session_id: str = ""
    # The row's key; '' when not found.
    memory_key: str = ""
    # The row's memory type; None when not found.
    memory_type: MemoryType | None = None
    # The stored value as written (text, object, list or scalar).
    value: dict[str, Any] | list[Any] | str | int | float | bool | None = None
    # The writer's confidence in the fact, 0..1.
    confidence: float | None = None
    # When the key was first written; kept across later versions.
    created_at: datetime | None = None
    # When the row expires; None = no expiry.
    expires_at: datetime | None = None
    # Real-world time the fact became true; None when never supplied.
    valid_at: datetime | None = None
    # End of the fact's stated validity; None = open interval.
    valid_to: datetime | None = None
    # True when the row was saved pinned.
    pinned: bool = False
    # SHA-256 of the live value (canonical JSON); pass back as if_match_sha256
    # on the next memory.update_by_id for a no-clobber update.
    content_sha256: str = ""
    # Who attested the row (`human:<subject>` / `process:<subject>`); '' = none.
    verified_by: str = ""
    # When that attestation was made; None = none.
    verified_at: datetime | None = None
    # human | process: attested and unchanged since; stale: the content changed
    # after the attestation; none.
    verification: str = "none"
    # '' | low | medium | high. A 'high' read is audited.
    sensitivity: str = ""
    # Who wrote the live version and how it entered memory.
    actor: str = ""
    # How the content entered memory: asserted | extracted | observed | derived |
    # imported | external; `imported` for a row that stores no class or an unknown one
    # (`provenance.fenced_class`); '' when not found.
    source_class: str = ""
    # The row's label, to a reader of the row: the namespaces it is hidden from readers
    # without, and the removals that lapsed. Absent for an unlabelled row.
    label: LabelView | None = Field(default=None, exclude_if=lambda value: value is None)
    # Lock in force and expiry post-action.
    lock_mode: str = ""
    # Why the lock was set; '' when unlocked or lapsed.
    lock_reason: Annotated[str, CONTENT] = ""
    # When the lock lapses; None = open-ended, or no lock.
    lock_until: datetime | None = None
    # Who set the lock (`human:<subject>` / `process:<subject>` under auth); '' when unlocked.
    locked_by: str = ""
    # What the expiry sweep does when `expires_at` passes: tombstone | demote |
    # anonymize; '' = tombstone.
    on_expire: str = ""
    # Why the expiry was set, as the writer gave it; '' when none.
    expire_reason: Annotated[str, CONTENT] = ""
    # The repositories whose instruction files carry this memory, or whose review declined
    # or kept its line, as on memory.get. Left out when there is none.
    instruction_refs: list[InstructionRef] = Field(default_factory=list)
    # The upstream changes, as on memory.get. Left out when none changed.
    upstream_changes: list[UpstreamChange] = Field(default_factory=list)
    # How many more changes there are than `upstream_changes` lists.
    upstream_changes_more: int = 0
    # What this memory names that a replaced or set-aside decision was about, as on
    # memory.get. Left out when there is none. It goes when the text is corrected, or when
    # the person says to keep it and you send memory.verify.
    names_replaced: list[NamesReplaced] = Field(default_factory=list)
    # How many more there are than `names_replaced` lists.
    names_replaced_more: int = 0
    # The outcome quote of a mined decision with its turn, speaker, offset and link; null
    # for a recorded decision and one mined before quotes were recorded. Left out, with
    # `source_gone`, for a row that is no decision.
    quote: QuoteOut | None = None
    # True for a decision mined from a document that was removed, kept because a person
    # stood behind it: its quotes can no longer be checked.
    source_gone: bool = False
    # A decision's review records, oldest first, with `include_reviews`; left out otherwise
    # and for a row that is no decision.
    reviews: list[ReviewEntry] | None = None
    # The review actions you may take on a decision now (decision.review): confirm,
    # withdraw (your own confirmation). Left out for a row that is no decision.
    review_actions: list[str] | None = None
    # Each review action shown closed to you -> why: writer_required, not_participant,
    # no_participant_emails or person_required. Left out for a row that is no decision.
    review_refusals: dict[str, str] | None = None
    # For each action in review_refusals: the sentence to show beside it, written for you
    # and for where the decision came from. Names your own verified email when the refusal
    # is that you are not on the attendee list; never anyone else's.
    review_refusal_text: dict[str, str] | None = None
    # True when one of your verified emails is among the recorded emails of the meeting's
    # attendees or of the people of the chat, email thread or issue thread the decision was
    # mined from.
    caller_participant: bool | None = None
    # Your own standing review of this decision: confirm, correct (your edit, which you
    # confirmed) or reject (your mark); '' when none of yours stands.
    caller_review: CallerReview | None = None
    # For a decision row, how to use it: follow, validate as a lead or recheck its source,
    # with the reasons. Left out for a row that is no decision.
    use_guidance: UseGuidance | None = None
    # With with_entity_types: entity -> type for each of the row's entities that has one (the
    # entities memory.get serves), as on memory.get; {} for a 'high' row answered without
    # its value, whose entity names are withheld with it; null when the type read failed.
    # Left out otherwise.
    entity_types: Annotated[dict[str, str] | None, CONTENT] = None
    # Not on the wire: as MemoryGetOutput's.
    _entity_types_read: bool = PrivateAttr(default=False)


# The validity fields of memory.update and memory.update_by_id. A bound left out keeps the
# row's own; an offset is converted to UTC and the time cut to the second.
_VALID_AT_UPDATE = (
    "ISO 8601 time the memory starts to hold (no offset means UTC); omitted keeps it."
)
_VALID_TO_UPDATE = "ISO 8601 time it stops holding, exclusive; omitted keeps it."
_CLEAR_VALID_TO_UPDATE = "Reopen by dropping the end, not with `valid_to`; default false."


def _refuse_end_and_clear(valid_to: datetime | None, clear_valid_to: bool) -> None:
    if valid_to is not None and clear_valid_to:
        raise ValueError("pass `valid_to` or `clear_valid_to: true`, not both")


class MemoryUpdateByIdInput(BaseModel):
    """Update a row by id; retryable 503 `ADMISSION_CONTENDED` if the row changes during the call.
    That refusal writes no memory version; read the current row before retrying."""

    org: str
    # The row's stable id (from `memory.set` or a read), org-wide.
    memory_id: str
    # None = keep the current value (a tags/concepts-only rewrite). A revision is labelled
    # no lower than the row it revises, so the ledger row keeps only the value's length.
    value: Annotated[
        dict[str, Any] | list[Any] | str | int | float | bool | None, LEDGER_WITHHELD
    ] = None
    # Replace the row's tags / concept keys (None = keep). The whole row is
    # re-emitted either way (ReplacingMergeTree) and its embedding is
    # recomputed.
    tags: list[str] | None = Field(default=None, fail_fast=True)
    # Replace the row's code concepts (symbol, library and error names); None keeps
    # them.
    concepts: list[str] | None = Field(default=None, fail_fast=True)
    # No-clobber precondition; same shape as MemorySetInput.if_match_sha256.
    if_match_sha256: str = ""
    # Char cap, same as MemorySetInput. Write-through: pass back the row's current
    # char_limit to preserve it across updates.
    char_limit: int | None = None
    # An expired row answers 409 EXPIRED unless the caller says revive=True,
    # which also clears the expiry.
    revive: bool = False
    # Entities the new value names: [] names none, and unset keeps the row's entities the
    # new value still names.
    entities: list[str] | None = Field(default=None, fail_fast=True)
    # The facts the new value states, as MemorySetInput.relations; [] states none.
    relations: Annotated[list[Fact], LEDGER_WITHHELD] = Field(
        default_factory=list, max_length=MAX_TRIPLES_PER_ROW, json_schema_extra=MCP_HIDDEN
    )
    # The types of the entities the new value names, as MemorySetInput.entity_types;
    # None keeps the types of the entities the new value still names, `{}` clears them.
    # Not in the MCP listing.
    entity_types: EntityTypes | None = entity_types_field()
    # How the writer knows the new value, as MemorySetInput.evidence_class; None keeps the
    # row's. Not in the MCP listing.
    evidence_class: EvidenceClass | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Not on the wire: the pairs of `entity_types` that name an accepted type, by canonical
    # entity (`write_notes.for_writes`), which the revision stores; None when it sent none
    # or its namespace's vocabulary is unread or accepts no type.
    _types: dict[str, str] | None = PrivateAttr(default=None)

    valid_at: datetime | None = Field(default=None, description=_VALID_AT_UPDATE)
    valid_to: datetime | None = Field(default=None, description=_VALID_TO_UPDATE)
    clear_valid_to: bool = Field(default=False, description=_CLEAR_VALID_TO_UPDATE)

    @model_validator(mode="after")
    def _validity(self) -> MemoryUpdateByIdInput:
        _refuse_end_and_clear(self.valid_to, self.clear_valid_to)
        return self


class MemoryValiditySpan(BaseModel):
    """The `valid_at` and `valid_to` a version holds; None for a bound it does not have."""

    valid_at: datetime | None = None
    valid_to: datetime | None = None


def validity_span_field() -> Any:
    """The `span` field of an update's answer: the written version's validity, both bounds
    None when nothing was written. A call that sends `valid_at`, `valid_to` or
    `clear_valid_to` is answered it, and so is a committed replay; other answers leave it
    out. A server that ignores those fields never sends it."""
    return Field(default=None, exclude_if=lambda span: span is None)


class MemoryUpdateByIdOutput(BaseModel):
    # False when memory_id has no live row in a namespace the caller can write that is
    # not soft-deleted, or the caller can write more than one holding a live row of it
    # (a restored namespace keeps the ids; use memory.update by key there).
    updated: bool
    # Nanosecond version of the written row; 0 when nothing was written.
    new_version: int = 0
    content_sha256: str = ""  # SHA-256 of the just-written value
    # The semantic conflict verdict on the new value, as
    # memory.set computes it — "" when the check did not run (flag off or a
    # non-searchable type), else clear | duplicate | merge | conflict | refines.
    conflict_verdict: str = ""
    # How many existing rows the conflict check matched the new value to.
    conflict_peers: int = 0
    # Set when the new value restates or near-duplicates another row: that
    # row's memory_id (mirrors MemorySetOutput.duplicate_of).
    duplicate_of: str = ""
    # "committed" when a call resent with its idempotency key answers the revision an
    # earlier send wrote, whose answer was lost: nothing is written again, and the
    # conflict fields are not recomputed. "" otherwise.
    idempotent_replay: str = ""
    span: MemoryValiditySpan | None = validity_span_field()
    # Notes on terms this write used that the namespace's vocabulary does not hold as
    # written. A note never means the write failed; nothing needs retrying. Empty, and
    # left out of the answer, when the revision states no fact (a 'high' row) or wrote
    # nothing (a replay).
    ontology_notes: list[OntologyNote] = ontology_notes_field()
    # Not on the wire: whether the revision states its `relations` on its row
    # (`graph_holders.states_graph_facts`); its `ontology_notes` are answered only then.
    _states_facts: bool = PrivateAttr(default=False)


class MemoryApplyEverywhereInput(BaseModel):
    """Make a memory kept for one session, branch or person apply everywhere, as a new
    version that drops its scope tags; `undo` restores the scope the last one removed.
    Name the memory by `memory_id`, or by `namespace` and `memory_key`."""

    org: str
    memory_id: str = Field(
        default="", description="The memory's id; or name it by namespace and memory_key."
    )
    namespace: str = Field(
        default="", description="The namespace that holds memory_key; read only with a key."
    )
    memory_key: str = Field(
        default="", description="The memory's key, with namespace; or name it by memory_id."
    )
    agent: str = Field(
        default="",
        description="Narrows a key to one writer's agent; '*' or empty matches any writer.",
    )
    user_id: str = Field(
        default="", description="Narrows a key to this user's rows; '' or '-' matches any."
    )
    session_id: str = Field(
        default="", description="Narrows a key to this session's rows; '' or '-' matches any."
    )
    undo: bool = Field(
        default=False, description="True restores the scope the last apply-everywhere removed."
    )
    if_match_sha256: str = Field(
        default="", description="The content hash from the read; a changed memory answers 409."
    )


class MemoryApplyEverywhereOutput(BaseModel):
    # True when a new version was written.
    applied: bool
    # Why nothing was written: `not_found` (no live row the caller can write),
    # `not_scoped` (it applies everywhere already), `nothing_to_undo` (its last change was
    # not an apply everywhere) or `history_behind` (its history is not caught up: retry).
    reason: Literal["", "not_found", "not_scoped", "nothing_to_undo", "history_behind"] = ""
    # The memory's id; '' when not found.
    memory_id: str = ""
    # The memory's key; '' when not found.
    memory_key: str = ""
    # The namespace that holds the memory; '' when not found.
    namespace: str = ""
    # Where the memory applied before the call (`fact_scope`); '' when not found.
    scope_before: str = ""
    # Where it applies after the call; the same as `scope_before` when nothing was written.
    scope_after: str = ""
    # The branch of the branch scope the call removed or restored, or of the one the
    # memory keeps when nothing was written, as memory.get serves it; '' for any other
    # scope and when no `branch:` tag is a branch name in a line's form.
    fact_branch: str = ""
    # The written version; None when nothing was written.
    new_version: int | None = None
    # The SHA-256 of the written version's value; '' when nothing was written.
    content_sha256: str = ""
    # The conflict verdict of the written version, as memory.update_by_id answers it; None
    # when nothing was written.
    conflict_verdict: str | None = None
    # The memory_id of the row the written version restates, '' for none; None when
    # nothing was written.
    duplicate_of: str | None = None


class MemoryUpdateInput(BaseModel):
    """Update a fact by key; retryable 503 `ADMISSION_CONTENDED` if the row changes during the call.
    That refusal writes no memory version; read the current row before retrying. The op
    for "the fact changed or got more specific".

    Resolves `memory_key` namespace-wide when no identity field is given —
    the row's agent / user_id / session_id are whatever wrote it, which the
    caller who just read the key through search or ask usually does not
    hold. Exactly one live row → the update_by_id path (lock, expiry,
    hash precondition, new version, embedding refresh). None → updated=False
    with reason="not_found". Several → 409 AMBIGUOUS_KEY listing them, so
    the caller narrows by identity or falls back to memory.update_by_id.
    """

    org: str
    namespace: str
    # The key to update, resolved across the namespace unless an identity field
    # below narrows it.
    memory_key: str
    # None = keep the current value (a tags/concepts-only rewrite). A revision is labelled
    # no lower than the row it revises, so the ledger row keeps only the value's length.
    value: Annotated[
        dict[str, Any] | list[Any] | str | int | float | bool | None, LEDGER_WITHHELD
    ] = None
    # Narrows the key to rows written by this agent; "", "-" or "*" = any agent.
    agent: str = ""
    # Narrows the key to this user's rows; "" or "-" = any user.
    user_id: str = ""
    # Narrows the key to this session's rows; "" or "-" = any session.
    session_id: str = ""
    # The run this revision is made under: stamped on the new
    # version's row so the run ledger and the `acted` fold see that this run
    # rewrote the key. Not a filter — the key is resolved as above. "" keeps
    # the row's own run_id.
    run_id: str = Field(default="", max_length=128)
    # Replace the row's tags (lowercased); None keeps them, [] clears them.
    tags: list[str] | None = Field(default=None, fail_fast=True)
    # Replace the row's code concepts (symbol, library and error names); None keeps
    # them.
    concepts: list[str] | None = Field(default=None, fail_fast=True)
    # New confidence for the written version (None = keep the row's).
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    # Why the fact changed. Nothing stores it: the call's ledger row keeps its length.
    reason: Annotated[str, LEDGER_WITHHELD] = Field(default="", max_length=500)
    # Content hash the live row must still carry, else 409 PRECONDITION_FAILED;
    # '' skips the check.
    if_match_sha256: str = ""
    # Char cap on the new value (422 on exceed); None = no cap on the new version,
    # so pass the row's cap back to keep it.
    char_limit: int | None = None
    # Allow updating an expired row (else 409 EXPIRED); the update clears its expiry.
    revive: bool = False
    # Entities the new value names: [] names none, and unset keeps the row's entities the
    # new value still names.
    entities: list[str] | None = Field(default=None, fail_fast=True)
    # The facts the new value states, as MemorySetInput.relations; [] states none.
    relations: Annotated[list[Fact], LEDGER_WITHHELD] = Field(
        default_factory=list, max_length=MAX_TRIPLES_PER_ROW, json_schema_extra=MCP_HIDDEN
    )
    # The types of the entities the new value names, as MemorySetInput.entity_types;
    # None keeps the types of the entities the new value still names, `{}` clears them.
    # Not in the MCP listing.
    entity_types: EntityTypes | None = entity_types_field()
    # Not on the wire: as MemoryUpdateByIdInput's.
    _types: dict[str, str] | None = PrivateAttr(default=None)

    valid_at: datetime | None = Field(default=None, description=_VALID_AT_UPDATE)
    valid_to: datetime | None = Field(default=None, description=_VALID_TO_UPDATE)
    clear_valid_to: bool = Field(default=False, description=_CLEAR_VALID_TO_UPDATE)

    @model_validator(mode="after")
    def _validity(self) -> MemoryUpdateInput:
        _refuse_end_and_clear(self.valid_to, self.clear_valid_to)
        return self


class MemoryUpdateCandidate(BaseModel):
    memory_id: str
    agent: str = ""
    user_id: str = ""
    session_id: str = ""
    version: int = 0
    status: str = ""


class MemoryUpdateOutput(BaseModel):
    # True when a new version was written; False with `reason` otherwise.
    updated: bool
    # Stable id of the updated row; '' when not found.
    memory_id: str = ""
    # The row's key (the asked key when not found).
    memory_key: str = ""
    # Nanosecond version of the written row; 0 when nothing was written.
    new_version: int = 0
    # SHA-256 of the new value; send it as `if_match_sha256` on the next write.
    content_sha256: str = ""
    # "" on success; "not_found" when no live row carries the key.
    reason: str = ""
    # Filled only when the key resolved to several rows (also in the 409 detail).
    candidates: list[MemoryUpdateCandidate] = Field(default_factory=list)
    # See MemoryUpdateByIdOutput.
    conflict_verdict: str = ""
    # How many existing rows the conflict check matched the new value to.
    conflict_peers: int = 0
    # memory_id of the row the new value restates, when the check found one.
    duplicate_of: str = ""
    # See MemoryUpdateByIdOutput.
    idempotent_replay: str = ""
    span: MemoryValiditySpan | None = validity_span_field()
    # Notes on terms this write used that the namespace's vocabulary does not hold as
    # written. A note never means the write failed; nothing needs retrying. Empty, and
    # left out of the answer, when the revision states no fact (a 'high' row) or wrote
    # nothing (a replay).
    ontology_notes: list[OntologyNote] = ontology_notes_field()


class MemoryAmendInput(BaseModel):
    """Correct what a memory says about a past period that is over.

    Records `value` as what the key held from `valid_from` up to, not including,
    `valid_to`. The current text is kept and stays the newest version, so a read with no
    time field answers as before. A read about a date inside the period answers `value`
    from the record time of this call onward; a read as recorded before it answers what
    was held then. When the period ends after the current text's start, or the current
    text has no known start, that start moves to the end of the period.

    The key is resolved as memory.update resolves it. The call writes nothing memory.set
    would refuse for the caller and the key (another member's row, a locked key, a
    refused value, a row held for review), and nothing to a key with no live row: a
    deleted key answers `reason: "not_found"`.
    """

    org: str
    namespace: str
    # The key to correct, resolved across the namespace unless an identity field below
    # narrows it.
    memory_key: str
    # The corrected text for the period. A correction is labelled no lower than the row it
    # corrects, so the ledger row keeps only its length.
    value: Annotated[dict[str, Any] | list[Any] | str | int | float | bool, LEDGER_WITHHELD]
    # Start of the period, inclusive; a time without an offset is UTC, cut to the second.
    valid_from: datetime
    # End of the period, exclusive: after `valid_from`, not in the future and not after
    # the current text's own end. A time without an offset is UTC, cut to the second.
    valid_to: datetime
    # Narrows the key to rows written by this agent; "", "-" or "*" = any agent.
    agent: str = ""
    # Narrows the key to this user's rows; "" or "-" = any user.
    user_id: str = ""
    # Narrows the key to this session's rows; "" or "-" = any session.
    session_id: str = ""
    # Why the period is corrected: lands in the audit row, not on the memory.
    reason: str = Field(default="", max_length=500)
    # Where the corrected text came from, as MemorySetInput.source_trace.
    source_trace: str = ""
    # Content hash the current text must still carry, else 409 PRECONDITION_FAILED;
    # unset skips the check.
    if_match_sha256: str | None = None

    @field_validator("source_trace")
    @classmethod
    def _source_trace(cls, v: str) -> str:
        return caller_trace(v)


class MemoryAmendOutput(BaseModel):
    # True when the correction was written; False with `reason` otherwise.
    amended: bool
    # "" on success; "not_found" when no live row carries the key.
    reason: str = ""
    # Stable id of the corrected memory; "" when not found.
    memory_id: str = ""
    # The row's key (the asked key when not found).
    memory_key: str = ""
    # Version of the correction; null when nothing was written.
    correction_version: int | None = None
    # Version of the current text's new copy, the key's newest; null when nothing was
    # written.
    head_version: int | None = None
    # SHA-256 of the corrected value; "" when nothing was written.
    content_sha256: str = ""
    # The current text's stated start after the call; null when it states none.
    head_valid_from: datetime | None = None


class MemoryRedactInput(BaseModel):
    """Scrub the value of a historical memory row, preserving its audit entry.
    Refuses the live head (caller must memory.delete first).

    Addressed by (memory_id, version): every version of a memory shares one
    memory_id, so the version is what identifies the specific historical row.
    For secret-leak / PII scrubbing. Orthogonal to memory.delete: delete
    tombstones the memory; redact scrubs one historical row, and the later versions of
    its key that copy its text (a touch, a lock, the delete's tombstone; the live head
    left alone), so a restore of the deleted key brings no text back (it answers
    `redacted: true`).

    The version is looked up in loom.memory_versions, the history mirror, which
    keeps every version (a merge of loom.memory folds non-head versions into the
    head, but not the mirror). For a durable scrub of live data, delete and
    re-set the head.
    """

    org: str
    # The id every version of the memory shares; `version` picks the historical row.
    memory_id: str
    # The target row's version, from memory.set or memory.history. A decimal string is
    # accepted: a nanosecond version is above 2^53, which a JavaScript number rounds.
    version: int | str
    # Short justification; the audit row keeps its length alone. "person erasure" is
    # refused: a person erasure's own scrub stores it.
    reason: str = ""
    redacted_by: str = ""  # actor for the audit row (caller-supplied)

    @field_validator("version")
    @classmethod
    def _decimal(cls, v: int | str) -> int:
        return version_number(v)

    @field_validator("reason")
    @classmethod
    def _not_reserved(cls, v: str) -> str:
        return caller_redaction_reason(v)


class MemoryRedactOutput(BaseModel):
    # False when memory_id or that version is not found, or the caller is not admin of
    # its namespace.
    redacted: bool
    refused_head: bool = False  # True when the target was the live head
    # UTC time of the scrub; None when nothing was redacted.
    redacted_at: datetime | None = None
    # The cached answers (the model response cache and code.ask's) whose window or quoted
    # memory keys held the redacted key, a profile key the redact reached or a shared
    # copy's key, deleted with it: the stored text that quoted the value. A profile key is
    # shared by every user's profile, so its rows are deleted across the org.
    cache_rows_deleted: int = 0
    # Stored `memory.ask` precedents that quoted the redacted key, a profile key the
    # redact reached or a shared copy's key, deleted with it, across the org for a
    # profile key.
    precedent_rows_deleted: int = 0
    # The typed records of a decision, requirement, hypothesis or experiment deleted with the
    # redacted versions they were written with: records, not rows. 0 for any other memory
    # and on a repeat.
    records_deleted: int = 0


class MemorySweepExpiredInput(BaseModel):
    """Run one expiry-sweep pass now — the same pass the
    `memory_expiry_sweep` worker runs on its interval, scoped to one namespace.
    `dry_run=True` reports what would happen."""

    org: str
    # The namespace swept; required, so the gate checks the caller's admin role
    # there (the worker sweeps every namespace).
    namespace: str
    # Maximum rows due for expiry or a scheduled confidence change in this pass.
    limit: int = Field(default=500, ge=1, le=5000)
    # True counts and samples what the pass would do, writing nothing.
    dry_run: bool = False

    @model_validator(mode="after")
    def _names_a_namespace(self) -> MemorySweepExpiredInput:
        # Blank or "-" reads as no namespace at the gate, and the scan as the whole
        # org. Refused, never rewritten: the gate reads the field verbatim.
        if present(self.namespace) is None:
            raise ValueError("namespace: name the namespace to sweep")
        return self


class MemorySweepExpiredOutput(BaseModel):
    # Candidates read for expiry or a scheduled confidence change.
    scanned: int = 0
    # Rows tombstoned (or that would be, under `dry_run`).
    tombstoned: int = 0
    # Rows processed for demotion, including observation timers. A dry run counts candidates.
    demoted: int = 0
    # Rows anonymized: value replaced by a marker, embeddings tombstoned, the shell row
    # kept (or would be, under `dry_run`).
    anonymized: int = 0
    # Rows skipped when the pass encounters a lock. An expiry hides a row from reads.
    # An observation timer alone leaves the row readable.
    locked_skipped: int = 0
    # Candidates skipped after renewal, deletion or source-head contention, including
    # unchanged candidates left in a batch refused again.
    moved_skipped: int = 0
    # Echo of the request's `dry_run`.
    dry_run: bool = False
    # Up to 20 handled rows. `expired_at` gives the expiry or the observation timer's deadline.
    sample: list[dict[str, Any]] = Field(default_factory=list)
    # Errors of the pass (`scan:`, `insert:`, `mirror:`); empty on a clean run.
    failures: list[str] = Field(default_factory=list)


# ============================================================
# memory.verify — attest to one row; the attestation binds to its content.
#
# Reinforce with provenance. `pinned` protects a fact from conflict eviction
# and says nothing about who checked it; `confidence` is the writer's own
# number. `memory.verify` records an actor (`human:<subject>` or
# `process:<subject>`, decided from the caller's token, never the body) and
# the canonical content hash attested to. Readers derive a state —
# human / process / stale / none — against the current hash, so an edit after
# the attestation shows as `stale` rather than silently keeping the badge.
# ============================================================


class MemoryVerifyInput(BaseModel):
    """Attest or revoke, refusing content other than `if_match_sha256` with 409
    `PRECONDITION_FAILED` and a source that changes during the call with retryable 503
    `ADMISSION_CONTENDED`. A refusal writes no memory version; read the current row
    before retrying.

    Address the row by `memory_id`, or by `namespace` + `memory_key` with the
    writer identity (`agent`, `user_id`, `session_id`; default '-').

    Under auth the actor is the caller's token subject, prefixed `human:` or
    `process:` (service account). `actor` is read only when no auth context
    exists (dev mode) and must then be well-formed. `revoke=True` clears the
    attestation.

    """

    org: str
    # The row to attest, by id; '' = address it by `namespace` + `memory_key`.
    memory_id: str = ""
    namespace: str = ""
    agent: str = "-"
    user_id: IdentityName = "-"
    session_id: IdentityName = "-"
    # With `namespace` and the writer identity, the row to attest when no
    # `memory_id` is sent.
    memory_key: str = ""
    # True clears the attestation instead of making one.
    revoke: bool = False
    # The `content_sha256` `memory.get` or `memory.get_by_id` returned for the content
    # being attested or revoked: another live hash answers 409 `PRECONDITION_FAILED`
    # and writes nothing; '' checks nothing.
    if_match_sha256: str = ""
    # Attester recorded without auth (`human:` / `process:` + subject; '' is `human:you`
    # on an HTTP call from the machine that runs a single-user server only that machine
    # reaches), while under auth the token decides.
    actor: str = ""


class MemoryVerifyOutput(BaseModel):
    # False when the row does not exist, has expired or the caller cannot write its
    # namespace; by memory_id, also when that namespace is soft-deleted or the caller
    # can write several holding it (a restore keeps ids; pass namespace + memory_key).
    found: bool
    # False only when revoking a row with no attestation: every attestation writes a
    # version, a repeat by the same actor too.
    changed: bool = False
    # Stable id of the attested row; '' when not found.
    memory_id: str = ""
    # The row's key; '' when not found.
    memory_key: str = ""
    namespace: str = ""
    # The attester now on the row; '' after a revoke. With `attestation_kept`, the person
    # who attested before this call. For a decision, the earliest person other than its
    # writer whose confirmation stands at this content (else the writer), from those people
    # made themselves before those agents made for them; `verified_at` is the newest such
    # confirmation, or your repeat of one.
    verified_by: str = ""
    # When the attestation was made; None after a revoke.
    verified_at: datetime | None = None
    # State against the live content hash: human | process | stale | none.
    verification: str = "none"
    # Version of the row after the call (the new row's when `changed`).
    version: int = 0
    # Canonical hash the attestation is bound to (== the row's live hash).
    content_sha256: str = ""
    # The memory's code showed as changed, unresolved or missing before this call, or code it
    # relies on as changed, and no read shows that now until the code changes again. False
    # when it showed no such mark, when its code links could not be read, and for a revoke.
    marks_cleared: bool = False
    # This was not a person's own call and a person's attestation binds this content: the
    # attestation stays as it was, its time included, and the marks are cleared. For a
    # decision, True when a person's own confirmation stands at this content.
    attestation_kept: bool = False
