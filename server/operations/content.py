"""Which fields of an op's models hold content, and whether an op answers any.

Content is text or row values that a document, memory, record, code file or upstream
wrote: a reader's permission governs who may see it. Every string-like field of every
op's output model is classified, in this order:

1. tagged `Annotated[..., CONTENT]` in its model: content;
2. a key of `NOT_CONTENT` (`server.operations.content_census`): not content, for the
   reason it gives;
3. a name in `CONTENT_NAMES`: content;
4. a name in `NOT_CONTENT_NAMES`, or a suffix in `NOT_CONTENT_SUFFIXES`: not content;
5. otherwise unclassified, which `tests/unit/test_op_content_fields.py` refuses.

A field is string-like when a leaf of its type is not one known to hold no text:
numbers, booleans, times, ids, enums and `Literal` values carry none, while `str`,
`bytes`, `Any`, a reference that does not resolve and any other type count as text. A
mapping's keys are leaves as much as its values, so a map of counts keyed by labels is
classified like a list of the labels. The walk goes into nested pydantic models,
TypedDicts and dataclasses, a generic one's fields read from its class, and a record that
allows keys it does not declare has them classified as one more field, `*`. A tag marks
a field of any type, rows of numbers included.
`Operation.returns_content` is derived from this, never declared. `path` is in neither
name rule, so each code file path is judged where it is declared.

`CENSUS` gives each op that answers content its census class, which decides how a call
serves per-item content (`server.core.per_item_scope`); `Operation.census_class` reads it.
"""

from __future__ import annotations

import dataclasses
import functools
import inspect
import types
from collections.abc import (
    Collection,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    MutableSequence,
    MutableSet,
    Sequence,
    Set,
)
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Final,
    Literal,
    NewType,
    NotRequired,
    Required,
    TypeAliasType,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import UUID

import typing_extensions
from pydantic import AwareDatetime, BaseModel, NaiveDatetime

from server.core.content_tag import CONTENT, ContentTag
from server.core.per_item_scope import CensusClass
from server.operations.content_census import NOT_CONTENT

if TYPE_CHECKING:
    from server.operations.base import Operation

__all__ = [
    "CENSUS",
    "CONTENT",
    "CONTENT_NAMES",
    "EXTRA",
    "NOT_CONTENT_NAMES",
    "NOT_CONTENT_SUFFIXES",
    "REASONS",
    "UNREVIEWED",
    "ContentTag",
    "FieldVerdict",
    "census_class",
    "classify",
    "content_fields",
    "content_names",
    "field_key",
    "record_fields",
    "returns_content",
    "text_shape",
    "unclassified",
]

# A field of one of these names is content wherever it appears, unless the census says
# otherwise for the model that declares it.
CONTENT_NAMES: Final = frozenset({
    "answer", "body", "chunk", "code", "content", "excerpt", "qualified_name", "quote", "rows",
    "snippet", "summary", "text", "title", "value", "values",
})  # fmt: skip

# A field of one of these names is never content, and why.
NOT_CONTENT_NAMES: Final[Mapping[str, str]] = {
    "org": "id", "namespace": "id", "namespaces": "id", "agent": "id", "user_id": "id",
    "session_id": "id", "actor": "id", "memory_id": "id", "memory_key": "id", "key": "id",
    "id": "id", "ref": "id", "run_id": "id", "trace_run_id": "id", "subject": "id",
    "name": "own_name", "label": "own_name", "repo": "own_name", "branch": "own_name",
    "status": "enum", "kind": "enum", "state": "enum", "mode": "enum", "role": "enum",
    "tier": "enum", "type": "enum", "verdict": "enum", "outcome": "enum", "severity": "enum",
    "source_class": "enum", "memory_type": "enum", "reason": "enum", "phase": "enum",
    "content_sha256": "hash", "sha": "hash", "commit": "hash", "as_of": "time",
    "next": "cursor", "next_cursor": "cursor", "source_uri": "address", "uri": "address",
    "url": "address", "link": "address", "source_link": "address", "embedding_model": "config",
    "model": "config", "provider": "config", "ignored_args": "server_text", "error": "error",
}  # fmt: skip

# A field whose name ends in one of these is never content, and why.
NOT_CONTENT_SUFFIXES: Final[Mapping[str, str]] = {
    "_id": "id", "_ids": "id", "_at": "time", "_sha256": "hash", "_sha": "hash", "_hash": "hash",
    "_digest": "hash", "_cursor": "cursor", "_key": "id", "_keys": "id", "_uri": "address",
    "_url": "address", "_kind": "enum", "_status": "enum", "_state": "enum", "_code": "enum",
    "_codes": "enum", "_name": "own_name", "_names": "own_name", "_namespace": "id",
    "_namespaces": "id", "_type": "enum", "_mode": "enum", "_reason": "enum", "_role": "enum",
    "_version": "version", "_ref": "id", "_model": "config", "_subject": "id",
}  # fmt: skip

# How each op that answers content serves per-item content (`server.core.per_item_scope`),
# and each read whose answer names rows without their text (`memory.keys`, `task.counts`).
# A bulk read pages or exports a scope's rows; a recall read is what a client recalls into
# a session; a rendered block is shown to readers Loom cannot check one by one; every
# other content op is a read. An op with no class answers no content:
# `tests/unit/test_census_classes.py` refuses a content op that has none.
_BULK: Final = (
    "memory.bulk_get", "memory.export_evidence", "memory.keys", "memory.list",
    "namespace.snapshot",
)  # fmt: skip
_RECALL: Final = ("context.pack", "memory.for_file", "session.brief_get")
_RENDERED: Final = ("decision.pr_block", "memory.instructions_plan")
_READ: Final = (
    "assistant.ask", "assistant.feedback.list",
    "blacklist.list", "code.agent_use", "code.ask", "code.backport_gap",
    "code.backport_gaps", "code.bisect_candidates", "code.blame_range", "code.branch.diff",
    "code.callees", "code.callers", "code.catch_up", "code.changed_paths", "code.context_pack",
    "code.context_packs", "code.conventions", "code.coverage.watch", "code.coverage_claim",
    "code.diagram", "code.draft_doc", "code.draft_targets", "code.edit_context", "code.enclosing",
    "code.examples", "code.files", "code.first_build", "code.grep", "code.history", "code.impact",
    "code.index_errors", "code.index_status", "code.map", "code.outline", "code.path_guards",
    "code.pr_check", "code.read", "code.recent_commits", "code.rename_plan",
    "code.repo.set_documents", "code.repo_group.list", "code.repo_group.set", "code.repos",
    "code.review_brief", "code.search", "code.session_timeline", "code.setting_facts",
    "code.symbol", "code.symbol_history", "code.test_gate", "code.test_home", "code.tests_for",
    "code.trace", "code.verify", "code.verify_citations", "code.why", "collection.list",
    "conflicts.allowlist_list", "conflicts.list", "conflicts.propose_revision", "context.fetch",
    "context.offload", "conversation.get", "conversation.list",
    "conversation.list_saved_messages", "conversation.search",
    "conversation.search_saved_messages", "conversation.threads", "curator.status",
    "decision.outcome", "decision.precedents", "decision.record", "decision.review_queue",
    "entity.decide", "entity.history", "entity.suggestions", "erasure.export",
    "erasure.speaker_preview", "experiment.record", "facts.list", "facts.path", "facts.related",
    "facts.traverse", "governance.declassify", "governance.labelled_list", "hypothesis.record",
    "inbox.list", "inbox.register", "insights.query",
    "instance.bundle.get_part", "knowledge.add", "knowledge.bulk_add", "knowledge.catalog",
    "knowledge.citations.check", "knowledge.corrections.apply", "knowledge.corrections.cancel",
    "knowledge.corrections.checkpoint", "knowledge.corrections.close",
    "knowledge.corrections.get", "knowledge.corrections.list", "knowledge.corrections.open",
    "knowledge.covering", "knowledge.dataset_approve", "knowledge.dataset_get",
    "knowledge.dedup_list", "knowledge.delete", "knowledge.draft_decide", "knowledge.gaps.list",
    "knowledge.get", "knowledge.grep", "knowledge.ingest_status", "knowledge.inspect",
    "knowledge.legal_hold.get", "knowledge.legal_hold.list", "knowledge.legal_hold.place",
    "knowledge.legal_hold.release", "knowledge.legal_hold.update", "knowledge.links.audit",
    "knowledge.list", "knowledge.outline", "knowledge.query", "knowledge.reports.get",
    "knowledge.reports.list", "knowledge.search", "knowledge.source.add", "knowledge.source.check",
    "knowledge.source.held", "knowledge.source.inspect", "knowledge.source.list",
    "knowledge.source.live", "knowledge.source.rotate", "knowledge.source.set_rules",
    "knowledge.source.update", "knowledge.source.worker_assign",
    "knowledge.source.worker_resources", "knowledge.suites.get", "knowledge.synthesize",
    "knowledge.update_metadata", "knowledge.upsert", "learnings.list", "live.query",
    "live.source.add", "live.source.approve", "live.source.check", "live.source.list",
    "live.source.rotate", "memory.aggregate", "memory.append_batch", "memory.ask",
    "memory.auto_retirements", "memory.backlinks", "memory.brief", "memory.bulk_set",
    "memory.chain", "memory.change_requests", "memory.changes", "memory.clean_up",
    "memory.consolidate",
    "memory.definitions.disputes", "memory.definitions.list", "memory.demonstrate",
    "memory.digests", "memory.evidence",
    "memory.get", "memory.get_by_id", "memory.health", "memory.history", "memory.import_curated",
    "memory.inspect", "memory.lineage", "memory.move", "memory.outline", "memory.pin",
    "memory.proposals", "memory.provenance", "memory.recall", "memory.record.conflicts",
    "memory.record.history", "memory.record.query", "memory.record.write", "memory.related",
    "memory.search", "memory.search_trace", "memory.search_trace_log", "memory.set",
    "memory.set_aside", "memory.set_from_messages", "memory.stack", "memory.suggestions",
    "memory.timeline", "memory.user_corrections.list", "memory_schema.list", "namespace.browse",
    "namespace.confirm_ontology", "namespace.export_ontology", "namespace.get",
    "namespace.guide_get", "namespace.guide_history", "namespace.guide_set", "namespace.list",
    "namespace.list_categories", "namespace.list_mine", "namespace.list_ontology",
    "namespace.ontology_verbs", "namespace.plan_ontology", "namespace.apply_ontology",
    "namespace.register_ontology", "namespace.search_categories",
    "namespace.set_inherited_ontology", "namespace.summary", "namespace.taxonomy",
    "namespace.try_ontology", "namespace.tune", "namespace.validate",
    "namespace.worklist", "observe.record", "ops.projection_failures.list", "org.model_calls",
    "org.set_model_calls",
    "policy.list", "policy.set", "procedure.evolve", "procedure.fork", "procedure.list",
    "procedure.locate", "procedure.match", "procedure.revise", "profile.render",
    "profile.structured", "question.answer", "question.ask", "requirement.record", "run.active",
    "run.get", "run.intent", "run.list", "run.reliance", "search.query", "session.brief_list",
    "session.brief_save", "session.receipt",
    "skill.check", "skill.decide", "skill.fork", "skill.get", "skill.list",
    "skill.save", "stewardship.assign", "stewardship.get", "stewardship.list",
    "stewardship.review", "task.accept", "task.block", "task.cancel", "task.claim",
    "task.complete", "task.counts", "task.create", "task.defer", "task.fail", "task.get",
    "task.heartbeat", "task.history", "task.list", "task.progress", "task.pull", "task.reassign",
    "task.reopen", "task.resume", "task.unblock", "task.update", "task.updates", "task.wont_do",
    "tracker.answer", "tracker.component", "tracker.contract", "tracker.duplicate_check",
    "tracker.flaky", "tracker.item", "tracker.links", "tracker.release", "tracker.similar",
    "tracker.test_signal", "working_memory.get", "working_memory.render",
)  # fmt: skip
CENSUS: Final[Mapping[str, CensusClass]] = {
    **dict.fromkeys(_BULK, CensusClass.BULK),
    **dict.fromkeys(_RECALL, CensusClass.RECALL),
    **dict.fromkeys(_RENDERED, CensusClass.RENDERED),
    **dict.fromkeys(_READ, CensusClass.READ),
}

# The reasons a census entry may give, besides "not_content:<why>" in plain words.
REASONS: Final = frozenset({
    "address", "config", "count", "cursor", "enum", "error", "hash", "id", "own_name",
    "server_text", "time", "version",
})  # fmt: skip

# The census value `scripts/codegen/content_census.py --write` gives a field nobody
# reviewed yet: it classifies nothing.
UNREVIEWED: Final = "?"

# The field a record's undeclared keys are classified as, when it allows them: a
# TypedDict tags them `extra_items=Annotated[Any, CONTENT]`.
EXTRA: Final = "*"

Verdict = Literal["content", "not_content", "unclassified"]


@dataclass(frozen=True)
class FieldVerdict:
    # "<module>:<qualname>.<field>" of the model that declares the field
    key: str
    # dotted from the walked model, a list's or set's items as `[]` and a mapping's keys
    # and values as `{}`: "results[].snippet"
    path: str
    verdict: Verdict
    # "tag", "name", or the reason of a census entry or name rule; "" when unclassified
    why: str


def field_key(model: type, name: str) -> str:
    """The census key of `model`'s field `name`: the class in its MRO that declares the
    field, so a subclass that inherits it shares its parent's key (a TypedDict, which
    keeps no such MRO, is its own owner). A parametrized generic model shares its
    origin's key; a created model is keyed by its own qualname."""
    owner = next(
        (
            c
            for c in model.__mro__
            if issubclass(c, BaseModel) and name in inspect.get_annotations(c)
        ),
        model,
    )
    return f"{owner.__module__}:{owner.__qualname__}.{name}"


def classify(model: type[BaseModel]) -> list[FieldVerdict]:
    """A verdict for each string-like or tagged field of `model` and of every model
    nested in it, each model once, at the first path that reaches it."""
    return list(_verdicts(model))


def content_fields(model: type[BaseModel]) -> list[str]:
    """The paths of `model`'s content fields."""
    return [v.path for v in _verdicts(model) if v.verdict == "content"]


@functools.cache
def content_names(model: type[BaseModel]) -> frozenset[str]:
    """The names of `model`'s own fields that hold content, by the rules `classify` applies
    to each, for a walk over an answer that visits every model it nests."""
    out = set()
    for name, tp, tagged in _fields(model):
        shape = _Shape(tagged=tagged)
        _scan(tp, "", shape)
        if (shape.text or shape.tagged) and _verdict(
            model, name, name, shape.tagged
        ).verdict == "content":
            out.add(name)
    return frozenset(out)


def unclassified(model: type[BaseModel]) -> list[FieldVerdict]:
    """The string-like fields of `model` that no tag, census entry or name rule
    classifies."""
    return [v for v in _verdicts(model) if v.verdict == "unclassified"]


def returns_content(op: Operation) -> bool:
    """Whether `op`'s answer holds a content field."""
    return _holds_content(op.output_model)


def census_class(op: Operation) -> CensusClass | None:
    """`op`'s class in `CENSUS`; None for an op that has none."""
    return CENSUS.get(op.name)


@functools.cache
def _holds_content(model: type[BaseModel]) -> bool:
    return any(v.verdict == "content" for v in _verdicts(model))


@dataclass
class _Shape:
    """What a field's type holds: text, a content tag, and the models nested in it, each
    with the path suffix that reaches it."""

    text: bool = False
    tagged: bool = False
    models: list[tuple[type, str]] = field(default_factory=list)
    aliases: set[object] = field(default_factory=set)


_SEQUENCES: Final = frozenset({
    list, tuple, set, frozenset, Sequence, MutableSequence, Set, MutableSet, Collection,
    Iterable,
})  # fmt: skip
_MAPPINGS: Final = frozenset({dict, Mapping, MutableMapping})
# `type X = ...` makes the first; pydantic's JsonValue is the second, a class of its own
# before Python 3.15.
_ALIASES: Final = (TypeAliasType, typing_extensions.TypeAliasType)
# The qualifiers a TypedDict key may wrap its type in.
_QUALIFIERS: Final = frozenset({NotRequired, Required, typing_extensions.ReadOnly})
# The leaves that hold no text (pydantic's datetime markers are classes of their own).
# Any other leaf counts as text, so a rule or a review decides a type the walk does not
# know.
_NO_TEXT: Final = (
    types.NoneType, int, float, Decimal, date, time, timedelta, UUID, Enum, AwareDatetime,
    NaiveDatetime,
)  # fmt: skip


def _scan(tp: Any, suffix: str, shape: _Shape) -> None:
    origin = get_origin(tp)
    if origin is Annotated:
        shape.tagged |= any(isinstance(m, ContentTag) for m in tp.__metadata__)
        _scan(tp.__origin__, suffix, shape)
    elif isinstance(tp, _ALIASES):
        if tp not in shape.aliases:  # an alias may name itself, as JsonValue does
            shape.aliases.add(tp)
            _scan(tp.__value__, suffix, shape)
    elif isinstance(tp, NewType):
        _scan(tp.__supertype__, suffix, shape)
    elif origin is Union or origin is types.UnionType:
        for arg in get_args(tp):
            _scan(arg, suffix, shape)
    elif origin is Literal:
        return
    elif origin in _QUALIFIERS:
        _scan(get_args(tp)[0], suffix, shape)
    elif origin in _MAPPINGS or tp in _MAPPINGS:
        for arg in get_args(tp) or (Any, Any):  # the key type, then the value type
            _scan(arg, suffix + "{}", shape)
    elif origin in _SEQUENCES or tp in _SEQUENCES:
        for arg in get_args(tp) or (Any,):
            if arg is not Ellipsis:
                _scan(arg, suffix + "[]", shape)
    elif _is_record(tp):
        shape.models.append((tp, suffix))
    elif _is_record(origin):  # a generic record with its parameters: its class's fields
        shape.models.append((origin, suffix))
    elif not (isinstance(tp, type) and issubclass(tp, _NO_TEXT)):
        shape.text = True


def _is_record(tp: Any) -> bool:
    """Whether `tp` is a class whose fields the walk reads: a pydantic model, a TypedDict
    of either module or a dataclass."""
    return isinstance(tp, type) and (
        issubclass(tp, BaseModel)
        or typing_extensions.is_typeddict(tp)
        or dataclasses.is_dataclass(tp)
    )


def _fields(record: type) -> Iterator[tuple[str, Any, bool]]:
    """Each field of a pydantic model, a TypedDict or a dataclass: its name, its type, and
    whether pydantic moved a content tag off the type into the field's metadata. A record
    that allows keys it does not declare ends with them as the field `EXTRA`, typed by a
    TypedDict's `extra_items` and otherwise untyped."""
    if issubclass(record, BaseModel):
        if not record.__pydantic_complete__:
            # Resolve forward references now, as the model's first validation would.
            record.model_rebuild(raise_errors=False)
        for name, info in record.model_fields.items():
            yield name, info.annotation, any(isinstance(m, ContentTag) for m in info.metadata)
        if record.model_config.get("extra") == "allow":
            yield EXTRA, Any, False
        return
    try:
        hints = get_type_hints(record, include_extras=True)
    except NameError:  # an unresolved name reads as text
        hints = dict(inspect.get_annotations(record))
    if dataclasses.is_dataclass(record):
        hints = {f.name: hints.get(f.name, f.type) for f in dataclasses.fields(record)}
    for name, tp in hints.items():
        yield name, tp, False
    extra = getattr(record, "__extra_items__", typing_extensions.NoExtraItems)
    if extra is not typing_extensions.NoExtraItems:
        yield EXTRA, extra, False
    elif getattr(record, "__pydantic_config__", {}).get("extra") == "allow":
        yield EXTRA, Any, False


def _verdict(model: type, name: str, path: str, tagged: bool) -> FieldVerdict:
    key = field_key(model, name)
    if tagged:
        return FieldVerdict(key, path, "content", "tag")
    reason = NOT_CONTENT.get(key, UNREVIEWED)
    if reason != UNREVIEWED:
        return FieldVerdict(key, path, "not_content", reason)
    if name in CONTENT_NAMES:
        return FieldVerdict(key, path, "content", "name")
    reason = NOT_CONTENT_NAMES.get(name) or next(
        (why for suffix, why in NOT_CONTENT_SUFFIXES.items() if name.endswith(suffix)), ""
    )
    return FieldVerdict(key, path, "not_content" if reason else "unclassified", reason)


def text_shape(tp: Any) -> tuple[bool, list[tuple[type, str]]]:
    """How the walk reads a field typed `tp`: whether a leaf of it outside the records
    nested in it holds text, and each such record with the path suffix that reaches it (a
    list's or set's items as `[]`, a mapping's keys and values as `{}`)."""
    shape = _Shape()
    _scan(tp, "", shape)
    return shape.text, shape.models


def record_fields(record: type) -> Iterator[tuple[str, Any]]:
    """Each field of a record the walk reads (a pydantic model, a TypedDict or a
    dataclass) with its type, the undeclared keys of one that allows them as `EXTRA`."""
    for name, tp, _tagged in _fields(record):
        yield name, tp


@functools.cache
def _verdicts(model: type[BaseModel]) -> tuple[FieldVerdict, ...]:
    out: list[FieldVerdict] = []
    seen: set[type] = set()

    def walk(m: type, prefix: str) -> None:
        seen.add(m)
        for name, tp, tagged in _fields(m):
            shape = _Shape(tagged=tagged)
            _scan(tp, "", shape)
            path = prefix + name
            if shape.text or shape.tagged:
                out.append(_verdict(m, name, path, shape.tagged))
            for nested, suffix in shape.models:
                if nested not in seen:
                    walk(nested, f"{path}{suffix}.")

    walk(model, "")
    return tuple(out)
