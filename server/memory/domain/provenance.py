"""Who wrote a memory row, and what kind of source it came from.

Two columns on `loom.memory`, stamped by the server on every
write and never taken from the request body:

* `actor` — `human:<subject>` or `process:<subject>`, the kind decided by the
  token (`memory.domain.trust.actor_for`), exactly as memory.verify already does.
  A worker whose rows a read must tell from any caller's writes as its own kind
  (`worker:structured-profile`). Empty only when no auth context exists (dev mode,
  internal workers that pass no fallback).
* `source_class` — how the content entered memory. One of
  `asserted` (the caller wrote it directly), `extracted` (an LLM lifted it
  from conversation), `observed` (observe.record), `derived` (consolidation
  or reflection over other memories), `imported` (copied from another
  namespace, restored, or brought in through a bundle), `external` (content
  the caller got from a tool, a page, a document — not endorsed by anyone).

The caller may only *downgrade*: it can declare `external`, `imported` or
`derived` for a write; it cannot claim `asserted` for extracted content or
promote anything. `derived` is declarable so an OKF bundle re-importing loom's
own inferences keeps them marked as inferences. Both columns are stamped here
because identity that reaches the transport (`enduser.id` on the span) is
otherwise dropped before the row.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final, Literal, NamedTuple, TypeGuard, get_args

from server.core.errors import ValidationError
from server.core.ifc import copied_class
from server.memory.domain.delete_marks import AMEND_TRACE, trace_body

SOURCE_CLASSES: Final[frozenset[str]] = frozenset(
    {"asserted", "extracted", "observed", "derived", "imported", "external"}
)
# What a request body is allowed to say about its own write: only a downgrade.
# `derived`: an inference over other memories is lower
# standing than an assertion, so declaring it is a downgrade too.
DeclaredSourceClass = Literal["derived", "external", "imported"]
CALLER_DECLARABLE: Final[frozenset[str]] = frozenset(get_args(DeclaredSourceClass))


def is_declarable(source_class: str) -> TypeGuard[DeclaredSourceClass]:
    return source_class in CALLER_DECLARABLE


def fenced_class(stored: str) -> str:
    """The class a read names so the fence can read a record: `stored` when it is one of
    `SOURCE_CLASSES`, else `imported`, so a row written before rows stored a class, or
    one a read names `unknown`, is fenced as copied text."""
    return stored if stored in SOURCE_CLASSES else "imported"


def copied_of(*stored: str) -> str:
    """The class text built from records of the `stored` classes is served under, the
    copied class only (`ifc.copied_class`): `imported` when one of them names it or no
    known class (`fenced_class`), else `external` when one names it, else '' (every one
    was written in Loom, or there is none)."""
    copied = {copied_class(fenced_class(s)) for s in stored} - {""}
    return "imported" if "imported" in copied else "external" if copied else ""


# The memory hits whose `source_class` names only the copied class of the text they
# repeat, '' for Loom's own text: a chunk and the neighbour served beside it, a session
# digest, an entity summary and a current-state observation (`chunk_class`,
# `summary_sources._classed`), and a governed definition (`definitions._name_class`),
# which no `source` marks. Any other hit's '' names no class (a row that stores none, a
# computed date interval) and is read as copied text; a record hit names the class its
# typed record is read by (`fenced_class`).
COPIED_FORM_SOURCES: Final[frozenset[str]] = frozenset(
    {"chunk", "summary", "entity_summary", "observation"}
)


def hit_class(hit: Any) -> str | None:
    """The class a memory hit adds to text built from it, as `copied_of` reads it: the
    `source_class` it names, or None for a hit that names only a copied class (of
    `COPIED_FORM_SOURCES` by its `source`, or `governed`) and names none, its text being
    Loom's own."""
    stored = str(getattr(hit, "source_class", "") or "")
    copied_form = str(getattr(hit, "source", "") or "") in COPIED_FORM_SOURCES or bool(
        getattr(hit, "governed", False)
    )
    return None if copied_form and not stored else stored


def hits_copied_class(hits: Iterable[Any]) -> str:
    """The copied class of text built from memory `hits` (`copied_of` over `hit_class`):
    '' when every one is Loom's own text, or there is none."""
    return copied_of(*(c for h in hits if (c := hit_class(h)) is not None))


# The classes strictest first: copied text, named `imported` over `external` as
# `copied_of` names a mix (both are fenced alike), a model's inference over memories,
# what a model lifted from a conversation, what Loom observed, and what a writer stated.
_STRICTEST_FIRST: Final = ("imported", "external", "derived", "extracted", "observed", "asserted")


def strictest_of(own: str, *others: str) -> str:
    """The class text a write of class `own` builds with text of the `others` classes is
    stored with: the strictest of them (`_STRICTEST_FIRST`), a class that is none of
    `SOURCE_CLASSES` read as `imported` (`fenced_class`), so text kept from a copied
    record stays copied and text kept from a model's inference is not stored as Loom's
    own statement."""
    classes = {fenced_class(c) for c in (own, *others)}
    return next(c for c in _STRICTEST_FIRST if c in classes)


# The mark of an OKF import (`loom import`). It starts the `source_trace` of every row
# the import writes (`okf:<the concept's path in the bundle>`), the `source_url` of
# every raw chunk it writes (`okf:<the chunk's file>`), and the tags it adds to a row,
# such as `okf:type:<type>` and `okf:verified_by:<actor>`.
OKF_TRACE_PREFIX: Final = "okf:"

# A source some stored chunks carry from an evidence import of a chunk sent with none;
# `memory.import_evidence` stores `okf:import` there (`okf_evidence.imported_trace`). It is
# no `okf:` mark (`is_okf_trace`), but the chunk it names was imported.
OKF_IMPORT_SOURCE: Final = "okf-import"

# source_trace conventions already in the data → class.
_TRACE_PREFIXES: Final[tuple[tuple[str, str], ...]] = (
    ("pipeline:set_from_messages", "extracted"),
    ("conversation:", "extracted"),
    # A promoted learnings candidate (`learning:<candidate_id>`): the rule was
    # extracted from conversations before a reviewer approved it.
    ("learning:", "extracted"),
    ("observe.record", "observed"),
    # The observe-extract worker's step events and session
    # hints (`observe.extract:event:…`, `observe.extract:hint`) summarise tool
    # observations; written through memory.set by a worker they would otherwise
    # be stamped `asserted`.
    ("observe.extract:", "observed"),
    # A session-outcome contrast reflection (`contrast:<neg><<pos>`) is an
    # inference over two sessions, not a statement.
    ("contrast:", "derived"),
    ("consolidate.", "derived"),
    ("memory.consolidate", "derived"),
    ("profile.fold", "derived"),
    ("reflection:", "derived"),
    (OKF_TRACE_PREFIX, "imported"),
    ("curated_doc://", "imported"),
)


# The address a curated import stores in its trace when its caller named none.
CURATED_DOC_UNNAMED: Final = "curated_doc"

# not a setting: the longest id a source read binds; a longer one names no source
_REF_MAX_CHARS = 512

# The kinds whose references a read can look up.
LOOKUP_KINDS: Final[frozenset[str]] = frozenset(
    {"conversation", "learning", "run", "contrast", "document", "memory"}
)
# What a read of a stated source answers; "" when the state could not be read.
SourceState = Literal["readable", "unavailable", "none", "not_recorded", ""]


class TraceSource(NamedTuple):
    """What a `source_trace` says of a row's source: its kind and the ids it names."""

    kind: str
    refs: tuple[str, ...]


def _ref(text: str) -> str:
    """`text` as a reference: stripped, or '' for one that is empty or too long to bind."""
    ref = text.strip()
    return ref if 0 < len(ref) <= _REF_MAX_CHARS else ""


def _candidate_ref(text: str) -> str:
    """`text` as a candidate id, a UUID in the canonical text its row serves; '' for
    any other."""
    ref = _ref(text)
    try:
        return ref if ref and str(uuid.UUID(ref)) == ref else ""
    except ValueError:
        return ""


def _contrast_refs(text: str) -> tuple[str, ...]:
    """Both sessions of `<session><<session>`, in that order; none unless both are named.
    The session `-` is the row of no session."""
    first, _, second = text.partition("<")
    refs = (_ref(first), _ref(second))
    return refs if all(r and r != "-" for r in refs) else ()


def _states_memory(trace: str) -> bool:
    """Whether `trace` states a memory of another namespace its writer took the text from,
    `memory:<namespace>/<key>`: `memory:` then a namespace, so an app's `memory://` address
    is no memory source."""
    return trace.startswith("memory:") and trace[7:8] not in ("", "/")


def _memory_ref(text: str) -> str:
    """`<namespace>/<key>` as a reference: '' unless both are named. A namespace name holds
    no `/`, so the key is everything after the first one."""
    ref = _ref(text)
    namespace, _, key = ref.partition("/")
    return ref if namespace and key else ""


def _document_refs(text: str) -> tuple[str, ...]:
    """The address of `<address>#<heading>`: the text up to the first `#`."""
    address = _ref(text.partition("#")[0])
    return (address,) if address and address != CURATED_DOC_UNNAMED else ()


def classify_trace(source_trace: str) -> TraceSource:
    """The kind of source `source_trace` states, and the ids it names. The first rule
    that matches the stripped trace decides. `refs` is empty for a kind no read can
    look up, and for a trace of a kind in `LOOKUP_KINDS` that names nothing: an empty
    or over-long id, a candidate id that is no UUID, a contrast without two sessions, a
    curated import with no address. The trace is what the writer stated; nothing here
    verifies it. A move's marker is no part of what the writer stated."""
    s = trace_body(source_trace).strip()
    if not s:
        return TraceSource("manual", ())
    if s.startswith("conversation:"):
        ref = _ref(s.removeprefix("conversation:"))
        return TraceSource("conversation", (ref,) if ref else ())
    if s.startswith("learning:"):
        ref = _candidate_ref(s.removeprefix("learning:"))
        return TraceSource("learning", (ref,) if ref else ())
    if s.startswith("run:"):
        ref = _ref(s.removeprefix("run:"))
        return TraceSource("run", (ref,) if ref else ())
    if s.startswith("contrast:"):
        return TraceSource("contrast", _contrast_refs(s.removeprefix("contrast:")))
    if s.startswith("curated_doc://"):
        return TraceSource("document", _document_refs(s.removeprefix("curated_doc://")))
    if _states_memory(s):
        ref = _memory_ref(s.removeprefix("memory:"))
        return TraceSource("memory", (ref,) if ref else ())
    if s.startswith(("extract:", "pipeline:set_from_messages")):
        return TraceSource("extracted", ())
    if s.startswith("observe"):
        return TraceSource("observed", ())
    if s.startswith(("consolidate", "memory.consolidate", "profile.fold")):
        return TraceSource("consolidated", ())
    if "://" in s:
        return TraceSource("app", ())
    return TraceSource("other", ())


def settled_state(source: TraceSource) -> Literal["not_recorded", "none"] | None:
    """The state of a source no read decides: `not_recorded` for a row with no trace,
    `none` for a kind Loom can look nothing up for and for a trace that names no
    reference. None when the references decide it: `readable` when the caller can read
    every one, else `unavailable`."""
    if source.kind == "manual":
        return "not_recorded"
    if source.kind not in LOOKUP_KINDS or not source.refs:
        return "none"
    return None


# The principal a pipeline stage acts FOR when no request is in flight. The extraction-queue
# worker replays a request the token enqueued hours earlier; the CLI imports on an
# operator's behalf. Neither has an auth context, so without this `writer_actor()` would
# read ''. The variable carries an already-formed `kind:subject` (the kind was decided by
# the token at enqueue time, never by the body) and is read only when `current_auth()` is
# None: a live request's own principal always wins.
pipeline_actor_var: ContextVar[str] = ContextVar("loom_pipeline_actor", default="")
# The verified capture origin of the token a pipeline acts for (a replayed deferred write).
pipeline_capture_origin_var: ContextVar[str] = ContextVar(
    "loom_pipeline_capture_origin", default=""
)
# Whom the raw turns a pipeline writes belong to (`session_owner()`): the owner a deferred
# extraction stored at enqueue, so a replay stamps the person, not the worker.
pipeline_session_owner_var: ContextVar[str] = ContextVar("loom_pipeline_session_owner", default="")

# The worker's own principal when the queue row names nobody (a payload with
# no `enqueued_by`, or a row a dev-mode server enqueued).
EXTRACTION_WORKER_ACTOR: Final = "process:extraction-worker"
# The opener of every correction the curator's pass prepares.
CURATOR_ACTOR: Final = "process:curator"
# The suggestion pass's own principal when a job names no enqueuer.
LINK_SUGGESTIONS_ACTOR: Final = "process:link-suggestions-worker"
# The writer of the review drafts a person's `wrong` label on an assistant answer files;
# each draft names the labeler as its reporter.
ANSWER_FEEDBACK_ACTOR: Final = "process:answer-feedback"


@contextmanager
def pipeline_actor(
    actor: str, *, capture_origin: str = "", session_owner: str = ""
) -> Iterator[None]:
    """Run a block as `actor` (`kind:subject`) for every write that has no
    auth context of its own. Empty `actor` leaves the fallback chain as it
    was. `capture_origin` is the verified origin of the token the block acts
    for, and `session_owner` whom the raw turns it writes belong to; a nested
    stage acts for no token, so both start again from ''."""
    token = pipeline_actor_var.set(str(actor or ""))
    origin = pipeline_capture_origin_var.set(str(capture_origin or ""))
    owner = pipeline_session_owner_var.set(str(session_owner or ""))
    try:
        yield
    finally:
        pipeline_session_owner_var.reset(owner)
        pipeline_capture_origin_var.reset(origin)
        pipeline_actor_var.reset(token)


CLI_ACTOR_PREFIX: Final = "process:cli:"


def cli_actor(command: str) -> str:
    """The principal a `loom <command>` invocation writes as."""
    return CLI_ACTOR_PREFIX + (str(command or "").strip() or "unknown")


# The actors Loom's own jobs and commands write as when no token stands behind a write: a
# pipeline, never a principal. A model call for such a row is made for the row's namespace
# (server/llm/identity.py), not for the pipeline. Every `process:<name>` literal under
# server/ is one of these, or a `loom` command's (tests/unit/test_model_call_writers.py).
# A source's identity stream, which records the source's users as entity records.
IDENTITY_STREAM_ACTOR: Final = "process:identity-stream"
# An entity catalogue's refresh, which records a live operation's rows as entity records.
ENTITY_CATALOG_ACTOR: Final = "process:entity-catalog"
PIPELINE_ACTORS: Final = frozenset(
    {
        IDENTITY_STREAM_ACTOR,
        ENTITY_CATALOG_ACTOR,
        "process:memory_refusal",
        "process:session_contrast",
        # The rewrite of the stored meeting maps a namespace's attribution opt-out names.
        "process:attribution-opt-out",
        # The online answer judge's rows (`answer_judge.JUDGE_ACTOR`).
        "process:answer-judge",
        ANSWER_FEEDBACK_ACTOR,
        EXTRACTION_WORKER_ACTOR,
        "process:boot-copy",
        "process:budget_warning",
        "process:capture_review",
        "process:code-vector-index",
        "process:code_coverage_notify",
        # The code-repos refresher's decision of a branch's inheritance.
        "process:code_inheritance",
        "process:code_rename",
        "process:consolidation",
        "process:conversations-vector-index",
        "process:copy-rule-runs",
        CURATOR_ACTOR,
        "process:embedding-rebuild",
        "process:entities-vector-index",
        # The alias rows an entity address decision owns, and the suggestion rows it settles.
        "process:entity-decision",
        # The entity suggestion pass's suggestion rows.
        "process:entity-resolution",
        "process:erasure",
        # The rewrite of a document whose held value an admin released or purged.
        "process:held-values",
        "process:knowledge-chunk-terms",
        "process:knowledge-vector-index",
        "process:knowledge-write",
        # The label upkeep worker's summary entries (`label_upkeep.ACTOR`).
        "process:label-upkeep",
        LINK_SUGGESTIONS_ACTOR,
        # The live_registration_check worker's notice of a refused live source.
        "process:live_check",
        "process:loom",
        # The decision_cascade worker's review leg (`decision_review.RECONCILE_ACTOR`).
        "process:loom-review-reconcile",
        "process:memory-redact",
        "process:memory-refusals",
        "process:memory-vector-index",
        "process:namespace_reminder",
        "process:other-vector-index",
        "process:period_digest",
        "process:proposal_policy",
        "process:session_brief",
        "process:source-push",
        "process:task_lease_sweep",
        "process:tracker-github-feed",
        "process:tracker-linear-feed",
        "process:tracker-vector-index",
        "process:user_corrections",
    }
)


def is_pipeline_actor(actor: str) -> bool:
    """Whether `actor` is a pipeline's own (`PIPELINE_ACTORS`, a command's), no principal's."""
    return actor in PIPELINE_ACTORS or actor.startswith(CLI_ACTOR_PREFIX)


def class_from_trace(source_trace: str) -> str:
    """Class implied by a source_trace convention, or '' when it says nothing. The
    trace of a bounded correction is read behind its `amend:` prefix, and that of a
    set-aside version (a moved set-aside decision's) behind memory.set_aside's."""
    s = trace_body(source_trace).strip().removeprefix(AMEND_TRACE).strip()
    if s == OKF_IMPORT_SOURCE:
        return "imported"
    for prefix, cls in _TRACE_PREFIXES:
        if s.startswith(prefix):
            return cls
    return "imported" if _states_memory(s) else ""


def is_okf_trace(source_trace: str | None) -> bool:
    """Whether `source_trace` is an OKF import's: its body starts with `OKF_TRACE_PREFIX`,
    behind a set-aside prefix and before a move marker. The trace of another import, such
    as a curated document's, is not one."""
    return trace_body(source_trace).startswith(OKF_TRACE_PREFIX)


def source_class_for(
    *,
    default: str,
    requested: str | None = None,
    source_trace: str = "",
) -> str:
    """Decide the stored class for one write.

    Precedence: a caller-declared downgrade (`external` / `imported` / `derived`) wins;
    then the class the source_trace convention implies; then the operation's
    default. Any other requested value is a 422 — the body may not promote.
    """
    req = (requested or "").strip()
    if req:
        if req not in SOURCE_CLASSES:
            raise ValidationError(f"source_class {req!r} is not one of {sorted(SOURCE_CLASSES)}")
        if not is_declarable(req):
            raise ValidationError(
                f"source_class {req!r} is decided by the server; a caller may only "
                f"declare {sorted(CALLER_DECLARABLE)}"
            )
        return req
    implied = class_from_trace(source_trace)
    if implied:
        return implied
    if default not in SOURCE_CLASSES:
        raise ValueError(f"bad default source_class {default!r}")
    return default


REPO_TAG_PREFIX = "repo:"


def repo_from_tags(tags: Iterable[str]) -> str:
    """The repository id the first `repo:<id>` tag of a capture names (the plugin tags every
    capture from a checkout with one), '' when none does: what a kept turn's `metadata.repo`
    holds, so session search can keep to one repository."""
    for tag in tags:
        text = str(tag).strip()
        if text.startswith(REPO_TAG_PREFIX) and len(text) > len(REPO_TAG_PREFIX):
            return text[len(REPO_TAG_PREFIX) :]
    return ""


def chunk_class(*chunks: Mapping[str, Any]) -> str:
    """The class the text of verbatim chunks is served under, each chunk a row of a chunk
    statement: the strictest (`copied_of`) of the classes its parent key's live rows store
    (`parent_classes`), since a chunk is cut from a memory's value or from the messages its
    memories were extracted from, and of the class its own trace (`source_url`) implies
    (`class_from_trace`, such as an OKF import's `okf:<file>`); a trace that implies none
    adds none. `imported` when the read found no live row of a chunk's parent, so a chunk
    no readable memory stands behind is fenced as copied text."""
    parents = [list(c.get("parent_classes") or ()) for c in chunks]
    if not parents or not all(parents):
        return "imported"
    traced = [t for c in chunks if (t := class_from_trace(str(c.get("source_url") or "")))]
    return copied_of(*(stored for classes in parents for stored in classes), *traced)
