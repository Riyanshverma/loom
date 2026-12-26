"""Knowledge plane operations.

A document is cut into windows sized in the serving embedder's tokens per content class
(`knowledge_window_tokens_<class>`, `knowledge_window_stride_share`); a short one is one
window.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Annotated, Any, ClassVar, Final, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StringConstraints,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

from server.code.domain.index.remote import RepoReference
from server.core.content_tag import CONTENT
from server.core.evidence import (
    Alternate,
    Authority,
    Evidence,
    FetchEvidence,
    FoldReason,
    SyncedFrom,
)
from server.core.ifc import UNKNOWN, EvidenceClass, ItemMeta, ifc_of
from server.core.input_bounds import ClosedModel
from server.core.naming import NAMESPACE_MAX_LEN
from server.core.read_envelope import (
    Applied,
    AudienceEcho,
    AudienceInput,
    Coverage,
    CoverageNotes,
    CoverageView,
    Cut,
    LegCoverage,
    RerankLeg,
    SourceCoverage,
    VectorLeg,
)
from server.core.tag_sql import BlankFreeTags
from server.knowledge.api.models_access import AccessListIn
from server.knowledge.api.models_anchors import (
    AnchorOut,
    AnchorWarningOut,
    AutomaticOut,
    CheckStateOut,
    ClientChannelIn,
    ConfirmIn,
    ConfirmResultOut,
    DecisionWarningOut,
    DerivedFromIn,
    DerivedFromOut,
    DraftOut,
    LastDecisionOut,
    LinkWarningOut,
    MarkOut,
    MarkRef,
    OpenDraftOut,
    PartOut,
    ReplacedByOut,
    ReplacesOut,
    RestsOnOut,
)
from server.knowledge.api.models_discussion import (
    DiscussionDocument,
    DiscussionHit,
    TranscribedByOut,
)
from server.knowledge.api.models_docset import (
    EXCLUDE_WIRE_MAX,
    FIELDS_MAX,
    SOURCE_FILTER_WIRE_MAX,
    TABLE_KEYS,
    URI_PREFIXES_MAX,
    DateBasis,
    FieldName,
    LiteralOutcome,
    LiteralPass,
    LiteralText,
    Preference,
    RecheckPermissions,
    ReplyFormat,
    Rewrite,
    SeenRef,
    SnippetChars,
    SourceKind,
    SourceName,
    WholeIdentifier,
    clean_uri_prefixes,
    known_source_classes,
)
from server.knowledge.api.models_facets import (
    FACET_COUNT_FIELDS_WIRE,
    FACET_COUNTS_DESCRIPTION,
    FACET_VALUES_DESCRIPTION,
    FACETS_DESCRIPTION,
    FacetField,
    FacetFieldCounts,
    FacetFilters,
)
from server.knowledge.api.models_legal_holds import omit_none
from server.knowledge.api.models_links import (
    EntityLive,
    ExpandRequest,
    Graph,
    LinkedItem,
    LinkedTo,
    LinksRequest,
    NodeCut,
    NotLinked,
)
from server.knowledge.api.models_live_search import (
    KnowledgeLiveHit,
    KnowledgeLiveResults,
    LiveSourceRef,
)
from server.knowledge.api.models_query import (
    MAX_DATASETS,
    KnowledgeQueryOutput,
    QueryDataset,
)
from server.knowledge.domain.anchor_grammar import ScopeVia
from server.knowledge.domain.answer_plan import CALCULATION_SOURCE
from server.knowledge.domain.datasets import DatasetType
from server.knowledge.domain.decision_links import DECISIONS_MAX, ChangeKind
from server.knowledge.domain.deleted_reasons import DeletedReason
from server.knowledge.domain.discussion import TURNS_CURSOR_CHARS, CitedSpan, Kind
from server.knowledge.domain.docset import FacetPredicate
from server.knowledge.domain.documents import SEARCH_TOP_K_WIRE_MAX
from server.knowledge.domain.drafts import NOTE_CHARS_MAX
from server.knowledge.domain.frontmatter import (
    PROPERTY_FILTERS_MAX,
    PROPERTY_KEY_CHARS_MAX,
    PROPERTY_VALUE_CHARS_MAX,
    Frontmatter,
)
from server.knowledge.domain.hidden_text import Served
from server.knowledge.domain.hit_folding import CopyKey, CopyRank
from server.knowledge.domain.lifecycle import LifecycleOption
from server.knowledge.domain.media import MAX_TERM_CHARS, MAX_VOCABULARY, TranscribedBy
from server.knowledge.domain.provenance import DeclaredAuthorKind, MachineAuthored
from server.knowledge.domain.source_fields import MAX_DATE_CHARS, MAX_LINK_CHARS
from server.knowledge.domain.text_owner import TextOwner
from server.knowledge.domain.transcript_upload import (
    MAX_EMAIL_CHARS,
    MAX_NAME_CHARS,
    MAX_PARTICIPANTS,
)
from server.knowledge.domain.write_outcome import (
    REVISION_MAX,
    BulkOutcome,
    ChangeOutcome,
    DocumentCurrent,
    Outcome,
)
from server.live.domain.model import LegResult
from server.memory.api.models_crud import CodeLink
from server.memory.api.models_declassify import LabelView
from server.memory.api.models_entity import RecordState
from server.memory.api.models_labels import LabelFields, LabelReply
from server.memory.domain.read_receipts import Item, ReceiptedDocument
from server.memory.domain.rerank_names import RerankName
from server.memory.domain.use_guidance import UseGuidance
from server.operations.arguments import PerItemInput
from server.operations.base import LEDGER_WITHHELD, MCP_HIDDEN
from server.operations.read_projection import ProjectedRow, project, wire_names
from server.operations.reply_shape import ReplyChars, ReplyResume
from server.settings.catalog import DERIVED_FROM_CEILING, FETCH_ITEMS_CEILING, REPLACES_CEILING

# ============================================================
# Models
# ============================================================


# The other namespaces a read names, each checked as a read of its own: refused when
# unreadable by `knowledge.search` and `knowledge.list` (`readable_namespaces`), left out
# and counted by `search.query` (`readable_named`) and `assistant.ask` (`readable_subset`).
# At most `NAMED_NAMESPACES_MAX`.
# not a setting: the wire bound of an input list, which the op schema publishes and the
# tracker's search cut derives from
NAMED_NAMESPACES_MAX: Final = 100
NamedNamespaces = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=256)]],
    Field(max_length=NAMED_NAMESPACES_MAX),
]

# The worst state of the code a knowledge section describes, as a hit or a cited chunk
# serves it: the memory hit's names, '' for a section that tracks no code.
SectionCodeState = Literal["", "fresh", "moved", "changed", "unresolved", "missing", "unknown"]


# One `replaces` entry: a document's address as written.
ReplacesEntry = Annotated[str, Field(min_length=1, max_length=2048)]
# One `decisions` entry: a decision key as written, with an optional trailing comment.
DecisionEntry = Annotated[str, Field(min_length=1, max_length=300)]
# How a writer says it knows a document's text. None is not '' (unknown), and a tool listing
# does not show '', so the first 120 characters, which every profile keeps, say what None does.
SentEvidenceClass = Annotated[
    EvidenceClass | None,
    Field(
        description="How the writer knows the text; left out, unchanged text keeps its class "
        "and new text has none; `firsthand` is seen or done, `reported` told by someone else, "
        "`inferred` concluded from other facts."
    ),
]


class KnowledgeAddInput(PerItemInput, AudienceInput):
    org: str
    namespace: str
    # The document's stable identifier in the namespace; `get`, `upsert` and `delete` name
    # it. A new document is not stored at a `catalog://` address, a catalogue card's.
    source_uri: str
    # The document's extracted text; it is split into chunks, and each chunk is embedded.
    # The secret screen reads it, the title and the description, and the original bytes
    # hold it too: the ledger row keeps only their lengths.
    content: Annotated[str, LEDGER_WITHHELD]
    # Document title, stored on the document and in each chunk's context, which heads
    # the chunk's embedded text and is scored by the lexical leg.
    title: Annotated[str, LEDGER_WITHHELD] = ""
    # Stored (with the title) in each chunk's context, so both search legs carry
    # doc-level context.
    description: Annotated[str, LEDGER_WITHHELD] = ""
    # Labels stored on the document and on every chunk; search and list filter on them.
    tags: list[str] = Field(default_factory=list, fail_fast=True)
    # Free-form JSON stored with the document and on every chunk; `knowledge.get` returns it.
    metadata: dict[str, Any] = Field(default_factory=dict)
    # An https link to where the document came from, with a host and no user name, at
    # most 2,048 characters: stored in `metadata` as `source_link` and never fetched.
    # A write that omits it stores a document with none.
    source_link: str | None = Field(default=None, max_length=MAX_LINK_CHARS)
    # When the document's source last changed: ISO 8601 with an offset, from 1970 up
    # to 2100, stored in UTC in `metadata` as `source_modified_at`. A write that omits
    # it stores a document with none, dated by its write time.
    source_modified_at: str | None = Field(default=None, max_length=MAX_DATE_CHARS)
    # Original file bytes (base64), preserved alongside extracted text so
    # users can download exactly what they uploaded.
    original_bytes_b64: Annotated[str | None, LEDGER_WITHHELD] = None
    # Name of the uploaded file; empty keeps the prior document's name when its blob carries over.
    original_filename: str = ""
    # Media type of `original_bytes_b64`; empty keeps the prior blob's type when it carries over.
    blob_content_type: str = ""
    # The agent writing the document, stored on it and on every chunk for
    # provenance; an end-user token's signed `agent` takes its place. Empty = '-'.
    agent: str = Field(default="", max_length=128)
    # The session the document was written in (a chat, an agent run): stored on
    # it and on every chunk, and `knowledge.search` filters on it. Empty = '-'.
    session_id: str = Field(default="", max_length=256)
    # What the content is, when it is not the writer's own: `derived` (an agent
    # wrote it from other content), `external` (fetched: a page, a tool's
    # result) or `imported`. The server decides every other class.
    source_class: str | None = None
    # Declare the text machine-written, `bot` or `agent`; '' lets Loom decide from the
    # writer.
    author_kind: DeclaredAuthorKind = ""
    evidence_class: SentEvidenceClass = None
    # Store only over this live revision, the `revision` knowledge.get answered: 0 stores
    # only when no document is live at `source_uri`, another number only when the live
    # revision is that number. A mismatch stores nothing and answers `outcome: conflict`
    # with `current`. No value names a live document at revision 0, which no write
    # numbered: write it once without the field, which numbers it. None (the default)
    # writes over whatever is live.
    expected_revision: int | None = Field(default=None, ge=0, le=REVISION_MAX)
    # Built from: up to knowledge_derived_from_max (50 by default) source documents and the
    # revision of each this text was made from; the page is marked when one changes or is
    # deleted. Sending it replaces the stored list and stores the text as `derived` ([] as
    # the writer's class); omitting it keeps the list. Sent with the text and class the
    # document already holds, nothing is stored (`unchanged`) and the list still applies:
    # naming a source's live revision clears its mark (a rebuild). Without
    # expected_revision, a rebuild whose document another write changed in the meantime
    # answers 409; send it again.
    derived_from: list[DerivedFromIn] | None = Field(default=None, max_length=DERIVED_FROM_CEILING)
    # Documents this one replaces (supersession, renames): up to knowledge_replaces_max (10
    # by default) addresses in this namespace, or knowledge:<namespace>/<source_uri> in
    # another you can write. Their open marks close and readers see this document as their
    # replacement. Sending it replaces the list the field declared; omitting it keeps it.
    replaces: list[ReplacesEntry] | None = Field(default=None, max_length=REPLACES_CEILING)
    # Decisions this document rests on, merged into the decisions: list of its frontmatter
    # (each once, comments kept): decision:<16 hex> (this namespace),
    # <namespace>/decision:<16 hex> or memory:<namespace>/decision:<16 hex>, optionally
    # followed by a # comment. A key that cannot be linked is stored and named in
    # decision_warnings. It only adds keys: remove one from the frontmatter text. 422
    # decisions_need_text without content.
    decisions: list[DecisionEntry] = Field(default_factory=list, max_length=DECISIONS_MAX)

    # Agent drafts

    # What this write changes and why, up to 500 characters; kept on the revision (or the
    # draft) and shown to reviewers.
    change_note: str = Field(default="", max_length=NOTE_CHARS_MAX)
    # Under Agent drafts: the content_sha256 of your open draft of this document, which
    # this write then replaces. Omitting `derived_from` or `replaces` keeps the draft's.
    expected_draft_sha256: str | None = Field(default=None, min_length=64, max_length=64)


# ---- Safe concurrent writes (FR-25..FR-28) ----


class _DocumentWriteAnswer(BaseModel):
    # What the call did: `published` (a new revision is live), `unchanged` (the live
    # document already held what was sent; nothing was stored), `conflict` (the document
    # changed since the read the call names, such as its `expected_revision`, or the write
    # did not build on your draft; nothing was stored, see `current`), `deleted`,
    # `updated` (knowledge.update_metadata stored a change), or, for an add or upsert,
    # `draft` (under Agent drafts the write is held for a person's review; readers keep
    # the live revision). Null from a server that does not report it, as `revision` and
    # `written` are.
    outcome: Outcome | None = None
    # The live revision after the call; 0 when no document is live.
    revision: int | None = None
    # True when the call stored something (outcome `published`, `deleted` or `updated`),
    # as skill.save's.
    written: bool | None = None
    # True when the outcome is `conflict`: nothing was stored and `current` names the live
    # revision, as skill.save's.
    conflict: bool = False
    # With `conflict`: the live revision, its content hash, who wrote it and when; null
    # otherwise.
    current: DocumentCurrent | None = None
    # The stale marks this call settled: each section's mark and the anchors it closed (a
    # text change, a removed section or anchor, a delete). Empty when the call stored
    # nothing; without its anchoring's when that was deferred.
    marks_cleared: list[MarkRef] = Field(default_factory=list)
    # The document's marks still open after the call, with their open anchors, as the
    # call last read them; empty when it read none, as when it stored nothing or its
    # anchoring was deferred.
    marks_open: list[MarkRef] = Field(default_factory=list)


class _DocumentChangeAnswer(_DocumentWriteAnswer):
    # What the call did: `published` (a new revision is live), `unchanged` (the live
    # document already held what was sent; nothing was stored), `conflict` (the document
    # changed since the read the call names, such as its `expected_revision`; nothing was
    # stored, see `current`), `deleted`, or `updated` (knowledge.update_metadata stored a
    # change). Null from a server that does not report it, as `revision` and `written`
    # are.
    outcome: ChangeOutcome | None = None


class _TextWriteAnswer(_DocumentWriteAnswer):
    # One sentence for the agent: when the call stored nothing because of a conflict, why
    # and what to do; when it stored the text with anchors it could not track, how many
    # and the first; when it was held as a draft, what to tell the user; '' otherwise.
    note: str = ""
    # With `draft`: the draft that holds this write; with a conflict over your open draft,
    # that draft. '' otherwise.
    draft_id: str = ""
    # That draft's content_sha256: send it as expected_draft_sha256 on your next write of
    # this document.
    content_sha256: str = ""
    # Under Agent drafts: what became of your last draft of this document within 30 days
    # (published, rejected with the person's note, or outdated); null for none.
    last_decision: LastDecisionOut | None = None


class KnowledgeAddOutput(_TextWriteAnswer, AudienceEcho):
    # Id of the document version this call wrote (a fresh UUID per write); with
    # `unchanged` or `conflict`, the live document's ('' when none is live).
    doc_id: str
    # How many chunks the content was split into and embedded.
    chunks_created: int
    # Embedding model that produced the chunk vectors.
    embedding_model: str
    # Dimension of the chunk vectors.
    embedding_dim: int
    # Echo the JWT-bound namespace so agents cite it instead of guessing.
    namespace: str = ""
    # Echo of the input `source_uri`.
    source_uri: str = ""
    # Anchors the write could not track; the document is stored either way.
    anchor_warnings: list[AnchorWarningOut] = Field(default_factory=list)
    # Frontmatter values not served as properties, each `key: why`; the document is
    # stored either way.
    properties_skipped: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Frontmatter `replaces` or `supersedes` entries stored but not linked; the document
    # is stored either way.
    link_warnings: list[LinkWarningOut] = Field(default_factory=list)
    # decisions: entries stored but not linked, or still linked to a decision that left,
    # and decisions argument items not merged; the document is stored either way.
    decision_warnings: list[DecisionWarningOut] = Field(default_factory=list)


class KnowledgeUpsertInput(LabelFields, KnowledgeAddInput):
    """The fields of knowledge.add, and what the write declares it came from beside what its
    run recorded. Behavior: replaces existing chunks for the same (org, namespace,
    source_uri); old chunks are superseded by listing their ingestion in
    loom.chunk_supersessions, so searches return the latest content while the rows stay
    for audit and time-travel."""

    # The label columns the wire handler computed for the write (`labels.label_columns`),
    # which the document and its chunks store; empty keeps the head's. Never on the wire.
    _label_columns: dict[str, Any] = PrivateAttr(default_factory=dict)


class KnowledgeUpsertOutput(LabelReply, _TextWriteAnswer, AudienceEcho):
    # Id of the document version this call wrote (a fresh UUID per write); with
    # `unchanged` or `conflict`, the live document's ('' when none is live).
    doc_id: str
    # How many chunks the new content was split into and embedded.
    chunks_created: int
    # How many live chunks of the prior version were superseded; 0 on a first write.
    chunks_superseded: int
    # Embedding model that produced the chunk vectors.
    embedding_model: str
    # Dimension of the chunk vectors.
    embedding_dim: int
    # Content-hash dedup surfacing: warn-not-block — the upsert succeeds
    # either way; the caller decides whether to reuse the existing doc.
    duplicate_of_uri: str = ""
    # New chunks whose content hash already lives under a different `source_uri`.
    duplicate_chunk_count: int = 0
    # Echo the JWT-bound namespace so agents cite it instead of guessing.
    namespace: str = ""
    # Echo of the input `source_uri`.
    source_uri: str = ""
    # Anchors the write could not track; the document is stored either way.
    anchor_warnings: list[AnchorWarningOut] = Field(default_factory=list)
    # Frontmatter values not served as properties, each `key: why`; the document is
    # stored either way.
    properties_skipped: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Frontmatter `replaces` or `supersedes` entries stored but not linked; the document
    # is stored either way.
    link_warnings: list[LinkWarningOut] = Field(default_factory=list)
    # decisions: entries stored but not linked, or still linked to a decision that left,
    # and decisions argument items not merged; the document is stored either way.
    decision_warnings: list[DecisionWarningOut] = Field(default_factory=list)


# The hit fields only a search at a past record time carries.
_PAST_TIME_HIT_FIELDS = ("doc_version", "recorded_at", "since", "superseded_at", "restored_since")
# The information-flow label of a document a `knowledge.get` answer or item holds beside
# its `source_class` (`server.core.ifc`), which only one that found a document carries.
_LABEL_FIELDS = ("audience_label", "machine_authored", "_meta")
# The fields of a `knowledge.get` answer only a read at a past record time or of a
# revision carries.
_PAST_TIME_GET_FIELDS = (
    "as_recorded",
    "passages",
    "doc_version",
    "recorded_at",
    "since",
    "superseded_at",
    "restored_since",
    "history_coverage",
)


class DecisionChangeOut(BaseModel):
    """A changed decision the hit's document rests on, as you may know of it.

    It changed after the document was written or last confirmed; key, kind and successor
    are empty when you cannot read it."""

    # The decision, as <namespace>/decision:<hex>.
    key: str = ""
    kind: ChangeKind | Literal[""] = ""
    # The decision that superseded it, as <namespace>/decision:<hex>; '' when none or
    # unreadable.
    successor: str = ""
    readable: bool


class _SearchHit(Evidence):
    model_config = ConfigDict(serialize_by_alias=True)

    @model_serializer(mode="wrap")
    def _omit_past_time(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.since is None:
            for name in _PAST_TIME_HIT_FIELDS:
                data.pop(name, None)
        if not self.glossary_name:
            data.pop("glossary_name", None)  # only a hit the glossary added carries it
        if not self.hidden_spans:
            data.pop("hidden_spans", None)
        if not self.author_kind:
            data.pop("author_kind", None)
        if not self.alternates:
            data.pop("alternates", None)  # only a hit copies folded into carries it
        if not self.snippet_truncated:
            data.pop("snippet_truncated", None)  # only a hit `snippet_chars` cut carries it
        if self.linked is None:  # only a hit of a search that sent `expand` carries them
            data.pop("linked", None)
        if self.linked_cut is None:
            data.pop("linked_cut", None)
        if self.facets is None:  # only a hit of a search whose `fields` names them
            data.pop("facets", None)
        return data

    @field_serializer("meta")
    def _label(self, _: ItemMeta | None) -> ItemMeta:
        # Built from the label fields on every dump, so it never disagrees with them. The
        # attribute stays None: a computed field would be missing from the validation
        # schema the SDK types and the operation reference are generated from.
        return ifc_of(self.source_class, self.audience_label, self.machine_authored)

    use_guidance: UseGuidance | None = None
    source_uri: str
    chunk_idx: int
    content: str
    tags: Annotated[list[str], CONTENT]
    distance: float  # cosine distance; 0=identical, 2=opposite
    similarity: float  # 1 - distance (caller-friendly)
    namespace: str = ""  # source namespace; populated on cross-namespace search
    ingested_at: datetime | None = None  # when the document's text was written
    # The document's title; '' when it has none or its row was not found.
    title: str = ""
    # The https link to the document at its source, as the document's `metadata` holds
    # it under `source_link`; None when it holds none, or one that is not such a link.
    source_link: str | None = None
    # When the document's source last changed, ISO 8601 in UTC, as its `metadata` holds
    # it under `source_modified_at`; None when it holds none, or no such time.
    source_modified_at: str | None = None
    # Who said the cited text and when, for a chunk of a meeting or chat; null for any
    # other document.
    discussion: DiscussionHit | None = None
    # Where in the document this chunk sits: the heading
    # breadcrumb as a list and as "A > B > C". Empty for unstructured text.
    section_path: Annotated[list[str], CONTENT] = Field(default_factory=list)
    section: Annotated[str, CONTENT] = ""
    # Raw BM25 over the query tokens (0 when the lexical leg did not fire)
    # and the ranking score: fused reciprocal rank in hybrid mode,
    # similarity in semantic mode, BM25 in lexical mode. A search ordered by date
    # (`order: "recent"`) scores nothing: both are 0, `similarity` is 0 and `distance` 1.
    lexical_score: float = 0.0
    score: float = 0.0
    # Plane marker (search-quality telemetry keys cosine metrics on it): `knowledge`,
    # or `knowledge_recent` on a hit of a search ordered by date, whose `distance` is
    # no cosine.
    source: str = "knowledge"
    # narrow_spans=True: the sentence window of this chunk nearest the query,
    # its character offsets in the chunk's whole text (`content`, unless a snippet cut
    # it), and its own similarity.
    # Empty / 0 when narrowing was not requested or the chunk is one window.
    span: Annotated[str, CONTENT] = ""
    span_start: int = 0
    span_end: int = 0
    span_similarity: float = 0.0
    # Other chunks that ranked in the candidate set and were folded into this one: of its
    # section (`collapse_sections`; the section is the unit, so one hit per section
    # leaves room for a second section), and under `collapse_documents` the document's
    # other passages with the chunks each of those stood for.
    siblings_folded: int = 0
    # True when `snippet_chars` cut `content` to a part of the passage: `text_range` then
    # names that part, and `next` reads the whole passage. Absent otherwise.
    snippet_truncated: bool = False
    # The copies of this passage the search folded into the hit (`dedupe`), in rank
    # order, each one you read: the same text, the same link at its source at the same
    # chunk, or a document this one replaces and its copies; under `collapse_documents`
    # also those of the document's other passages it folded. The hit is served in the
    # best-ranked copy's place, with that copy's ranking (`similarity`, `distance`,
    # `score`, `lexical_score`, `matched_by`, `rerank_score`, `ranked_by`) when its text
    # is the hit's, else with its own. Absent when none was.
    alternates: list[Alternate] = Field(default_factory=list)
    # The document's provenance: the agent and session that wrote it ('-' for
    # none) and its class (`asserted` for a writer's own content; `derived`,
    # `external` or `imported` as the writer declared; `imported` for a document
    # that stores none or one Loom does not know).
    agent: str = "-"
    session_id: str = "-"
    source_class: str = ""
    # Who wrote the passage: `person`, `bot` or `agent`; left out when unknown.
    author_kind: str = ""
    # The document revision this chunk was written as and the document's format (`sql`,
    # `markdown`, ...; '' for text a caller extracted), as the chunk records them: a
    # citation names the revision it read. 0 and '' for a chunk written before they were
    # recorded.
    revision: int = 0
    format: str = ""
    # For a chunk of an extracted file: its blocks' type (`sql_statement`, `toml_table`,
    # `paragraph`, `mixed`, ...) and where it sits in the source (`line_start`,
    # `line_end`, a key path, `page_start`/`page_end` for a PDF's pages or a deck's
    # slides, `sheet` and `row_start`/`row_end` for a sheet's, a CSV or a Parquet
    # file's rows); '' and no place for text a caller extracted. The locator of any hit
    # also names who wrote its text (`authors`, `authors_total`): one author per passage
    # a chat or meeting hit cites (`discussion_hits.attach_discussion`), at most
    # `knowledge_hit_authors_max`, else the item's author its source names. None when
    # it holds neither.
    block_type: str = ""
    locator: Annotated[dict[str, Any] | None, CONTENT] = None
    # The query's identifier-shaped terms this chunk defines or reads (a table, a TOML
    # key path), and its terms under a key kind in `kinds` (`<kind>:<term>`), from the
    # exact-key leg of a hybrid search; empty otherwise.
    keys_matched: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # With `glossary`: the name of the query's definition this passage holds, which
    # brought it in after the ordinary hits; absent on an ordinary hit.
    glossary_name: str = ""
    # True when the section is unanswered questions alone, or dated notes with no decision.
    noise: bool = False
    # The passages of the hit's document that reads leave out (comments, hidden markup,
    # held secrets) and the tag-character runs removed from it when it was written;
    # absent at 0.
    hidden_spans: int = 0
    # For a chunk of a document a source wrote (a sync's copy, a worker's upload, an MCP
    # worker source's copy, a repository's file): the source and its kind, the
    # document's id at the host, how old the copy's text is at most and who uploaded it.
    # None for every other chunk.
    synced_from: SyncedFrom | None = None
    # The worst state of the code the hit's section describes: fresh, moved, changed,
    # unresolved, missing, or unknown when Loom could not check its repository or read
    # its marks; '' when the section tracks no code. Same names and meaning as on memory
    # hits.
    code_state: SectionCodeState = ""
    # The newest commit that changed or removed the code when `code_state` is changed,
    # unresolved or missing (for code that changes again while marked, the newest that
    # changed its file), and the commit its worst anchor was anchored at; '' otherwise and
    # for a caller who cannot read the repository.
    code_changed_since: str = ""
    code_rev: str = ""
    # The section's anchors whose code is now at another path or name, as on memory hits.
    code_moved: list[CodeLink] = Field(default_factory=list)
    # Every anchor of the section that left fresh: state, channel, change kind, commits,
    # new place.
    stale_anchors: list[PartOut] = Field(default_factory=list)
    # The documents this page was built from that changed since (revised, deleted, no
    # longer available, or back to the text used), as you may know of them.
    derived_from_changes: list[DerivedFromOut] = Field(default_factory=list)
    # The live document that replaces this one, as you may know of it; read that one
    # instead. Null when none does.
    replaced_by: ReplacedByOut | None = None
    # The decisions this document rests on that changed since it was written or
    # confirmed, as you may know of them.
    decision_changes: list[DecisionChangeOut] = Field(default_factory=list)
    # Where the document's text is changed.
    text_owner: TextOwner | None = None
    # What changed, where to fix the text and what to check, for this hit; '' when
    # nothing does.
    stale_note: Annotated[str, CONTENT] = ""
    # With `known_as_of`: the stamp of the ingestion that wrote this chunk.
    doc_version: int | None = None
    # With `known_as_of`: that stamp as a time.
    recorded_at: datetime | None = None
    # With `known_as_of`: `current` when the ingestion is live now and is of the
    # document's current revision, else `changed`.
    since: Literal["current", "changed"] | None = None
    # With `known_as_of`: when the ingestion was retired; null while it is live.
    superseded_at: datetime | None = None
    # With `known_as_of`: true when a restore recorded without the delete's time followed
    # the time asked, so the document may have been deleted then.
    restored_since: bool | None = None
    # Hidden text
    # Why the original hid this text: hidden_slide or hidden_sheet on any hit; a detected
    # reason only with include_hidden. '' for none.
    hidden: str = ""
    # With `expand.links`: the links of the hit's document you may read and the item at
    # each one's other end, as knowledge.get with `links` serves them; absent when it has
    # none, and on every hit of a search without `expand`.
    linked: list[LinkedItem] | None = None
    # With `expand.links`: the links past `linked`, how many when counted, and the
    # knowledge.get that reads them; absent when `linked` holds every link. A reply
    # budget that leaves `linked` out counts its links here too, reason `reply_budget`.
    linked_cut: NodeCut | None = None
    # With `fields` naming `facets`: the item's facet values by field, each field's values
    # sorted, as knowledge.get serves them; `{}` for an item with none, and `["masked"]`
    # for a field whose class your access does not include. Absent on every hit of a
    # search whose `fields` does not name it.
    facets: Annotated[dict[str, list[str]] | None, CONTENT] = None
    # The audience the namespace that stores the hit's row declares, read from its reach
    # settings: `public`, `internal`, `members`, `personal`, `restricted:<namespace>`,
    # `item_access` or `labelled`; `unknown` when they could not be read. Under a named
    # audience, `members`, `labelled` and `restricted:<namespace>` read as the audience the
    # hit was served for (`group:<id>` or `user:<person>` as sent, `internal`, `public`).
    audience_label: str = UNKNOWN
    # True when the passage's stored author kind (`author_kind`) is a bot's or an agent's,
    # or a turn of a meeting or chat the hit cites was written by a bot, an app or an
    # agent, as its turn map stores the author; false when none was, or none is known.
    machine_authored: bool = False
    # `{"ifc": {source_class, audience_label, machine_authored}}`: the hit's
    # information-flow label (`server.core.ifc`), `source_class` `unknown` when empty.
    # Null only from a server that does not label.
    meta: ItemMeta | None = Field(default=None, alias="_meta")
    # The chunk's context (title, description, breadcrumb), shown to a reranker; not served.
    _context: str = PrivateAttr(default="")
    # A mirrored chunk's stored document, `(mirror, source_uri)`; not served.
    _stored_at: tuple[str, str] | None = PrivateAttr(default=None)
    # Where the chunk's text starts in its document's text, -1 when the chunk records no
    # place, and the line it starts on (None when not recorded); and whether the document
    # is a meeting or a chat (`discussion_kind`, '' for neither, None before its row is
    # read). Not served: they place `discussion` and `text_range`.
    _char_start: int = PrivateAttr(default=-1)
    _line_start: int | None = PrivateAttr(default=None)
    _discussion_kind: Kind | Literal[""] | None = PrivateAttr(default=None)
    # Whether the document may be a copy of a rolling source (`rolling.may_be_rolling`);
    # None before its row is read, which counts as rolling. Not served: a reader that
    # keeps text derived from the hit past its request reads it.
    _rolling: bool | None = PrivateAttr(default=None)
    # The transcriber that wrote a machine transcript (`media.transcribed_by_of`); None for
    # any other document. Not served: the discussion block carries it.
    _transcribed_by: TranscribedBy | None = PrivateAttr(default=None)
    # The recording source whose switch gates the hit's recording link
    # (`discussion.link_source_of`); None for any other document. Not served.
    _link_source: tuple[str, str] | None = PrivateAttr(default=None)
    # The document's date a search ordered by date sorted this hit by; not served.
    _dated_at: datetime | None = PrivateAttr(default=None)
    # The document version of the chunk the hit serves: with the date and the address,
    # the hit's row in a search ordered by date; not served.
    _doc_version: int = PrivateAttr(default=0)
    # Whether the source of a worker's copy is syncing (`source_freshness`); '' for a
    # hit that is no such copy. Not served: the hit's `use_guidance` carries it.
    _source_state: str = PrivateAttr(default="")
    # The section key ('' the document level) of the open mark that ranks the hit lower
    # (`hit_marks.apply`); None when none does. Not served: a surface that serves the hit
    # as text leads it with `stale_note`, and the ledger names the section.
    _lowered_by: str | None = PrivateAttr(default=None)
    # The other hits of its document `collapse_documents` folded into the hit, which
    # `siblings_folded` counts too. Not served: the answer's fold count reads it.
    _documents_folded: int = PrivateAttr(default=0)
    # The similarity and match kinds of each copy folded into the hit (`dedupe`), the
    # hit's own included, as the search ranked them. Not served: `search.query`'s
    # similarity floor keeps the hit when one of them clears it.
    _copy_ranks: tuple[CopyRank, ...] = PrivateAttr(default=())
    # The part `[start, end)` of the whole passage a snippet serves
    # (`hit_evidence.place_snippets`), None when the hit is not cut: its discussion
    # describes that part, and `hit_evidence.snip` cuts `content` to it. Not served.
    _snippet: tuple[int, int] | None = PrivateAttr(default=None)
    # The whole passage `hit_evidence.snip` cut `content` from; None when the hit is not
    # cut. Not served: `passage_text` reads it.
    _passage: str | None = PrivateAttr(default=None)
    # True when a live recheck of the caller's access to the hit's item, asked for with
    # `recheck_permissions`, admitted the caller; not served. A per-item hit among the
    # first `n` is named in `coverage.recheck_unavailable` unless this is set or another
    # recheck of the request admitted its item (`permission_recheck.item_notes`).
    _recheck_admitted: bool = PrivateAttr(default=False)

    @property
    def passage_text(self) -> str:
        """The hit's whole passage: `content`, or the text a snippet cut it from. What
        decides which hits an answer holds reads it, so `snippet_chars` changes none."""
        return self.content if self._passage is None else self._passage


class KnowledgeSearchInput(ReplyChars, PerItemInput, AudienceInput):
    org: str
    namespace: str
    # Natural-language query; it is embedded for the vector leg and tokenized for BM25.
    query: str
    # Keep only chunks carrying at least one of these tags, exact case; empty = no tag
    # filter. A blank tag is dropped.
    tags: BlankFreeTags = Field(default_factory=list, fail_fast=True)
    # Require every one of `tags` on the chunk's document instead of any one; default off.
    tags_every: bool = False
    # Leave out chunks whose document carries any one of these tags, exact case, at most
    # 64; empty (the default) leaves none out. A blank tag is dropped.
    exclude_tags: BlankFreeTags = Field(default_factory=list, max_length=64)
    # Keep only chunks whose text was written in the last this many seconds, whatever
    # the source's date. Unset = any age.
    since_seconds: int | None = None
    # Keep only chunks of documents dated at or after this time, ISO 8601 with an
    # offset: by `date`, a document's `source_modified_at` (its write time when it has
    # none) or its creation time. Unset = no lower bound.
    since: AwareDatetime | None = None
    # Keep only chunks of documents dated at or before this time, by the date `since`
    # compares; one earlier than `since` is refused (DATE_RANGE_EMPTY). Unset = no upper
    # bound.
    until: AwareDatetime | None = None
    # The date `since` and `until` compare: unset, each document's own (a recording copy's
    # meeting start, every other document's last change); modified, the source's last
    # change, else the write time; created, when the document was created at its source (a
    # document with no creation time is left out and counted in
    # `coverage.trimmed.no_created_at`).
    date: DateBasis | None = None
    # Keep only documents from these sources, by name, their mirrored copies included; a
    # name the caller cannot read is refused (`unknown_source`). At most
    # `search_sources_max` names. Empty = every source.
    sources: list[SourceName] = Field(default_factory=list, max_length=SOURCE_FILTER_WIRE_MAX)
    # Keep only documents from sources of these kinds (a source's `kind`), or the chunks
    # that hold a term of the query as a key (`<kind>:<term>`) of a key kind a source's
    # extractor declares; with `sources`, both must hold. A key kind needs a term
    # (`key_kind_needs_query`). At most `search_sources_max` kinds. Empty = every kind.
    kinds: list[SourceKind] = Field(default_factory=list, max_length=SOURCE_FILTER_WIRE_MAX)
    # Keep only documents with a visible link to the item at `address`, of `relations`
    # (unset: any), `direction` read from the address's side (default both). A link counts
    # only when the caller reads the item that asserts it and both its ends. Unset = no
    # such filter.
    linked_to: LinkedTo | None = None
    # Keep only documents with no visible link of `relations`, `direction` read from the
    # document's side. Unset = no such filter.
    not_linked: NotLinked | None = None
    # The link filters as the documents they keep and leave out
    # (`link_filters.LinkFilterTerms`), set in process by a caller that compiled them
    # before any section reads, so the search compiles them no second time. Never on the
    # wire.
    _links: Any = PrivateAttr(default=None)
    # At most this many hits are returned (1 to `search_top_k_max`, 100 by default).
    top_k: int = Field(default=5, ge=1, le=SEARCH_TOP_K_WIRE_MAX)
    # "this" → input.namespace only, and for a collection the collections inside it the
    # caller reads, up to `knowledge_search_max_namespaces` (with `known_as_of`, the
    # collection alone); "all_mine" → also the caller's own namespaces, up to the same
    # cap. Ignored when `namespaces` names the set; unset for an end-user token means
    # "this".
    namespace_scope: Literal["this", "all_mine"] = "all_mine"
    # Search `namespace` and exactly these (an agent's collection, `@me`)
    # instead of a fan-out; each must be one the caller may read, else the call
    # is refused (403). Empty = `namespace_scope` decides.
    namespaces: NamedNamespaces = Field(default_factory=list)
    # hybrid: the vector leg, the BM25 lexical leg and the exact-key leg (the query's
    # identifiers looked up in an extracted file's chunk keys) fused by reciprocal rank;
    # semantic: vector only;
    # lexical: BM25 only.
    search_mode: Literal["hybrid", "semantic", "lexical"] = "hybrid"
    # recent: the documents that hold a word of the query, newest first by their last
    # change, one unscored hit per document; it reads by words alone, so it serves
    # `search_mode` as lexical with no reranker and no `narrow_spans`, each named in
    # `applied`. With no word in the query it needs `contains` or a filter (`sources`,
    # `kinds`, `uri_prefix`, `tags`, `since`, `until`, `facets`, `linked_to`,
    # `not_linked`). Default relevance: hits best first.
    order: Literal["relevance", "recent"] = "relevance"
    # The `next_cursor` of the page before, to read the next page of a search with
    # `order: "recent"`; send it with the same query and filters (`top_k` may change).
    # Unset reads the first page.
    cursor: str | None = None
    # The handle a reply cut by its budget names in `cut.next` for the hits it left out.
    # A page runs no search: each hit is read again under the caller's current access, in
    # its first place, and one that changed or that the caller may no longer read is
    # counted in `coverage.withheld.changed_since_page`. One unknown, expired (after
    # `search_page_ttl_s`) or parked for another caller answers no hits with
    # `abstain_code: "page_expired"`: run the search again. Empty (the default) runs the
    # search.
    page: str = Field(default="", max_length=120)
    # all: keep only chunks whose text or context holds every word of the query (a run
    # of letters or digits, or a word ICU's dictionaries find in Chinese, Japanese,
    # Thai, Lao, Khmer or Myanmar text, of three bytes or more), in every mode; a query
    # of more than 32 words is refused (TOO_MANY_TOKENS). Default any: one word is
    # enough for the lexical leg.
    match: Literal["any", "all"] = "any"
    # Keep only chunks whose text holds this exact string, in any case (1-200
    # characters): an error code, a UUID, a hyphenated name, a quoted line, which words
    # would split. Every mode filters by it; with `order: "recent"` the query needs no
    # word. Unset = no such filter.
    contains: LiteralText = None
    contains_whole: WholeIdentifier = False
    # auto: identifier-shaped words of the query (ids, symbols, file names, quoted text)
    # also run as whole-identifier passes over the documents in hybrid mode, and their
    # hits rank first; off: no such passes. Default off.
    literal: LiteralPass = Field(default="off", json_schema_extra=MCP_HIDDEN)
    # Weight of the lexical leg in reciprocal-rank fusion (hybrid mode).
    # 1.0 = equal weight; lower it for queries whose tokens are ubiquitous
    # in the corpus (paths, boilerplate) where the lexical leg cannot
    # discriminate.
    lexical_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    # Needle reads: also return, per hit, the two-sentence
    # window of the chunk nearest the query as `span`, so a caller after one
    # fact reads a sentence instead of the whole chunk. One extra
    # batched embed call over the returned hits' windows; the chunk is kept.
    narrow_spans: bool = False
    # List every cited turn of a meeting or chat hit, up to 20, instead of the first and
    # last; default false.
    include_turns: bool = False
    # Keep one hit per (document, section): the best-ranked chunk represents
    # its section and reports how many siblings it folded. Chunks without a
    # section (headless documents) are never folded. False returns raw chunks.
    collapse_sections: bool = True
    # Keep at most one hit per document, its best-ranked passage, whose `siblings_folded`
    # counts the chunks of the others too; default false.
    collapse_documents: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Fold copies of one passage (the same text, the same link at its source at the same
    # chunk, or a document another hit's document replaces) into one hit that lists the
    # others in `alternates`; default false.
    dedupe: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Refs not to serve again, such as the hits' `ref` of an earlier answer; a hit one of
    # whose `alternates` is excluded is left out too. At most `search_exclude_max`.
    # Empty = none.
    exclude: list[SeenRef] = Field(
        default_factory=list,
        max_length=EXCLUDE_WIRE_MAX,
        fail_fast=True,
        json_schema_extra=MCP_HIDDEN,
    )
    # Bounded ranking preferences of the hits ranked by relevance: recent (a newer
    # passage ranks higher, by a decay on its age; never a filter), current (a passage of a
    # document neither replaced nor archived), authoritative (a passage ranks higher by its
    # source's grade: most for primary, less for authoritative and corroborating, not at
    # all unrated). Not applied to an order by date. Empty = none.
    prefer: list[Preference] = Field(
        default_factory=list, max_length=3, json_schema_extra=MCP_HIDDEN
    )
    # on: also rank hits by a model's hypothetical answer to the query, when the
    # deployment allows it (`search_rewrite_enabled`); served off otherwise, and named in
    # `applied`. Default off.
    rewrite: Rewrite = Field(default="off", json_schema_extra=MCP_HIDDEN)
    # Directory scope: only chunks whose source_uri starts
    # with one of these prefixes. A subtree of a hierarchical corpus
    # (`docs/guides/`, `repo://x/src/`) becomes a primary-key range on
    # loom.chunks, so scoping is cheaper than the unscoped search, not a
    # post-filter. Empty = whole namespace.
    uri_prefix: list[str] = Field(default_factory=list, max_length=URI_PREFIXES_MAX)
    # Only chunks of documents written in one of these sessions (a chat's own
    # attachments, an agent run's output). Empty = every session.
    session_ids: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=64
    )
    # Only chunks of documents that store one of these classes, e.g. ["asserted"] for
    # what people and their agents wrote as their own, not what an agent derived or
    # fetched; one that stores no class matches none, though its hits name `imported`.
    # Empty = every class.
    source_classes: list[str] = Field(default_factory=list, max_length=8)
    # Only chunks of documents in these formats: an ingested file's `format` (`sql`,
    # `toml`, `markdown`, ...), or '' for every other document, a synced one included
    # whatever `knowledge.inspect` names it (`knowledge.get` returns null for those).
    # A chunk written before formats were recorded is ''. Empty = every format.
    formats: list[Annotated[str, Field(max_length=32)]] = Field(default_factory=list, max_length=16)
    # Only chunks of these block types (`sql_statement`, `toml_table`, `toml_key`,
    # `heading`, `paragraph`, `code`, `mixed`, ...). Empty = every type; text a caller
    # extracted has none, so any entry leaves it out.
    block_types: list[Annotated[str, Field(min_length=1, max_length=32)]] = Field(
        default_factory=list, max_length=16
    )
    # Reranker for the fused head: "" = the deployment default
    # (LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT), "none" = off, "builtin:openai[:<model>]",
    # "builtin:cohere[:<model>]", "builtin:local[:<alias>]" or an endpoint name in
    # LOOM_RERANK_ENDPOINTS_JSON (no URL).
    rerank: RerankName = ""
    # Rank this request by the exact scan of every namespace, whatever its method:
    # slower, highest recall; coverage names it `requested`. Default false.
    brute_force: bool = False
    # Record time: search the passages `namespace` served at that instant, ranked with
    # today's model, with a `coverage` block. One namespace is read: `namespaces`, an
    # explicit `namespace_scope: "all_mine"`, `order: "recent"`, `cursor`,
    # `live_sources`, `glossary`, `sources`, `kinds` and `date: "created"` are refused
    # with it. None = what is held now.
    known_as_of: datetime | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Experimental: also return, after the hits, passages that hold another name of a
    # governed definition the query names (docs/features/knowledge.md). Default off.
    glossary: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # With `glossary`: the namespaces whose definitions are compared (at most 8, `@me` the
    # caller's personal collection), each one the caller may read, else the call is
    # refused (403). Empty = `namespace` alone.
    glossary_namespaces: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=8, json_schema_extra=MCP_HIDDEN
    )
    live_sources: list[LiveSourceRef] = Field(
        default_factory=list,
        max_length=3,
        description=(
            "Live connected sources to search now, in this order (at most 3, each "
            "`{namespace, name}`); the answer's `live` section reports one outcome for "
            "each. Empty runs no live search."
        ),
    )
    # How much the coverage block lists: `summary` keeps it within 1,000 characters,
    # `full` lists every source and namespace; default `summary`.
    coverage: CoverageView = "summary"
    # Cut each hit's text to at most this many characters (40 to 4,000) around the
    # `contains` match, else the part holding the most query words, else its head; a cut
    # hit carries `snippet_truncated` and a `next` that reads the whole passage. Unset =
    # the whole passage.
    snippet_chars: SnippetChars = None
    # How many top per-item hits to recheck live at the source (0 to 50, capped by
    # knowledge_search_recheck_max_items); default 0.
    recheck_permissions: RecheckPermissions = 0
    # Only these hit fields, by name, beside those every hit keeps: its `source_class` and
    # `audience_label`, a document hit's `source_uri`, `namespace`, `ref`, `next` and the
    # rest of its label (`machine_authored`, `_meta`), a live result's `id`, `url` and
    # `source`. An unknown name is refused (reason `unknown_field`). Unset = every field
    # but a document hit's `facets`, which are read only when named.
    fields: list[FieldName] | None = Field(default=None, max_length=FIELDS_MAX)
    # table: `results` and `live.results` as `columns`, `rows` (one array per hit, null
    # where a hit lacks the field) and `constants` (the columns equal on every hit).
    # Default objects: one object per hit.
    format: ReplyFormat = "objects"
    # How hits of archived sources and namespaces rank: `include` (the default) keeps
    # their rank, `down_rank` multiplies their score by the namespace's factor,
    # `exclude_archived` leaves them out and counts them in coverage.
    lifecycle: LifecycleOption = "include"
    # Passages bots or agents wrote: `demote` (the default) ranks them after the rest,
    # `include` ranks them as any other, `exclude` leaves them out.
    machine_authored: MachineAuthored = "demote"
    # Hidden text
    # Also return text the original file hid (white text, hidden runs, invisible PDF
    # text), each hit saying why. A person's token over HTTP only; refused to agents and
    # over MCP.
    include_hidden: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # What to add to each hit once the hits are ranked, which moves none: `links` adds the
    # links of its document you may read under `linked`. Refused with `known_as_of`;
    # unset adds nothing.
    expand: ExpandRequest | None = None
    # Facets: refused with `known_as_of`, which reads no facet. A field no source in scope
    # declares refuses with `unknown_facet`, naming the declared ones, and a condition on a
    # field whose class your access does not include with 403 `field_class_not_granted`,
    # naming it in `field`.
    facets: FacetFilters | None = Field(default=None, description=FACETS_DESCRIPTION)
    # At most knowledge_facet_count_max_fields; more refuses with `limit_exceeded`.
    facet_counts: list[FacetField] | None = Field(
        default=None,
        min_length=1,
        max_length=FACET_COUNT_FIELDS_WIRE,
        fail_fast=True,
        description=FACET_COUNTS_DESCRIPTION,
    )
    # No wire maximum: past the setting it is served at the setting and named in `applied`.
    facet_values: int | None = Field(
        default=None, ge=1, json_schema_extra=MCP_HIDDEN, description=FACET_VALUES_DESCRIPTION
    )
    # The facet conditions and counted fields as resolved against the declared fields
    # (`facet_reads.FacetAsk`), set in process by a caller that resolved them before any
    # section reads, so the search resolves them no second time. Never on the wire.
    _facets: Any = PrivateAttr(default=None)

    # The options `search.query` does not take, each with why; the op reference lists them
    # and `tests/unit/test_search_option_parity.py` keeps the list whole. Not a field.
    parity_exceptions: ClassVar[Mapping[str, str]] = {
        "cursor": (
            "The date-order continuation; search.query continues a listing by the page in "
            "its cut.next."
        ),
        "since_seconds": "The relative form of since; search.query takes the instant.",
        "live_sources": (
            "The connected-source search; search.query asks connected sources with live."
        ),
        "glossary": "A block of definitions after the hits, which a fused answer has no place for.",
        "glossary_namespaces": "The namespaces the glossary compares.",
        "include_hidden": "A person's HTTP-only option, refused to agents and over MCP.",
        "machine_authored": "search.query ranks passages bots or agents wrote after the rest.",
    }

    @field_validator("live_sources")
    @classmethod
    def _named_once(cls, v: list[LiveSourceRef]) -> list[LiveSourceRef]:
        named = [(ref.namespace, ref.name) for ref in v]
        if len(set(named)) != len(named):
            raise ValueError("live_sources names a source more than once")
        return v

    @model_validator(mode="after")
    def _glossary_namespaces_need_glossary(self) -> KnowledgeSearchInput:
        if self.glossary_namespaces and not self.glossary:
            raise ValueError("glossary_namespaces needs glossary: true")
        return self

    @field_validator("source_classes")
    @classmethod
    def _known_classes(cls, v: list[str]) -> list[str]:
        return known_source_classes(v)

    @field_validator("uri_prefix")
    @classmethod
    def _clean_prefixes(cls, v: list[str]) -> list[str]:
        return clean_uri_prefixes(v)


class VectorIndexSkip(BaseModel):
    # A searched namespace this search ranked otherwise than by its vector search method:
    # one whose method is `hnsw` or `ivf` by its scan, any by the exact scan under
    # `brute_force`, or one whose complete coded copy a read could not rank.
    namespace: str
    # Why: `building` (the index or the coded copy is not ready), `merging` (its parts
    # hold too many rows to rescore for this page size), `filtered` (the request's
    # filters keep too few of its rows or narrow a clustered namespace, a source of the
    # namespace is withheld, the caller's label condition leaves rows of a clustered
    # namespace out, the request reads hidden chunks, or a filtered read of the index
    # came back short), `permission` (label removals the caller does not hold leave too
    # few of its rows), `page_size` (the request asks for too many rows),
    # `version_resolved` (the request reads a past record time), `requested`
    # (`brute_force`), `unverified` (nothing vouched for the index in the last ten
    # minutes), `cold` (a ClickHouse replica has not loaded the index since it started
    # or dropped it from its cache, or a read of the index passed
    # vector_index_read_timeout_ms), `failed` (a read of the index, the clusters or the
    # copy failed or came back short, or a read of the clusters or the copy timed out) or
    # `below_min_size` (the namespace follows the class default, `hnsw`, and holds fewer
    # chunks than knowledge_vector_index_min_chunks, so no index is built for it).
    reason: str


class GlossaryDefinition(BaseModel):
    # The governed definition a search applied: the namespace it is shared in, its key,
    # the revision of its shared copy, the promotion that wrote that copy and the
    # SHA-256 of the value read.
    namespace: str
    memory_key: str
    version: int
    promotion_event: str
    content_sha256: str


GlossaryStatus = Literal["expanded", "no_match", "ambiguous", "capped", "timed_out", "failed"]


class GlossaryResult(BaseModel):
    # What `glossary` did: `expanded` (the compared namespaces agree on every name the
    # query holds; passages that hold the definition's other names were added within
    # `top_k`, which may be none), `no_match` (the query names no governed definition),
    # `ambiguous` (a name the query holds has different values in two compared
    # namespaces), `capped` (a compared
    # namespace holds more than `memory_shared_definitions_max` definitions), `timed_out`
    # (matching ran out of its work bound or past `memory_term_leg_wait_ms`) or `failed`
    # (reading a compared namespace's definitions, or the pass over the other names,
    # failed). Nothing is added but under `expanded`.
    status: GlossaryStatus
    # `expanded`: the definition applied, one entry per compared namespace that holds it
    # with the same value. `ambiguous`: each alternative. Empty otherwise.
    definitions: list[GlossaryDefinition] = Field(default_factory=list)


class KnowledgeSearchOutput(AudienceEcho):
    # Hits best first (empty when nothing matched): when `reranked_by` is set, the
    # reranked head in the reranker's order, then the rest by `score`; else by `score`
    # (then similarity). With `knowledge_noise_filter` on, noise sections then move
    # below the hits close to the query. With `order: "recent"`: one hit per document,
    # newest first by the document's date, then namespace and `source_uri` descending.
    # With `glossary`, the passages it adds follow, each with its `glossary_name`.
    results: list[_SearchHit]
    # The reranker that ordered `results`; empty when no reranker ran, it failed, it ran
    # past its time limit, or it kept the fused order.
    reranked_by: str = ""
    # Embedding model the query was embedded with; only chunks of this model are searched.
    embedding_model: str
    # Namespaces of the caller an all_mine search, or the collections inside a collection
    # a "this" search, did not read because it stops at `knowledge_search_max_namespaces`;
    # address one by name to search it.
    namespaces_skipped: list[str] = Field(default_factory=list)
    # Candidates left out as not served: under the Postgres authority an older version
    # being retired, a deleted document or a write not committed; under the ClickHouse
    # authority the older version of a document being replaced.
    stale_dropped: int = 0
    # The methods that ranked the vector leg: `brute_force` (a scan, exact or codes first),
    # `hnsw` (a namespace's graph, approximate), `ivf` (its clusters, approximate), or more
    # than one; empty for none. A scan reads the chunks, or a namespace's complete coded
    # copy. `coverage.legs[].vector` names the method of each namespace.
    vector_methods: list[str] = Field(default_factory=list)
    # Each namespace ranked otherwise than by its method, as `{namespace, reason}`:
    # `building`, `merging`, `filtered`, `permission`, `page_size`, `version_resolved`,
    # `requested`, `unverified`, `cold`, `failed` or `below_min_size`. A namespace
    # scanned in place of its copy read is named too, `failed` when that read failed.
    # Empty when there is none.
    vector_index_skipped: list[VectorIndexSkip] = Field(default_factory=list)
    # What ranked the lexical leg: `postings` (a namespace's stored term counts), `text`
    # (its chunks' text) or both, when the search read namespaces in both states; empty
    # when no lexical leg ranked (`semantic` mode, `order: "recent"`).
    lexical_methods: list[str] = Field(default_factory=list)
    # The legs (`lexical`, `keys`) whose chunks of one score at the end of the page
    # outnumbered the rows the ranking read, so the vector read's short list chose which
    # of them the page holds; empty when there is none. The exact-key leg scores a chunk
    # by how many of the query's keys it holds.
    tie_shortlisted_legs: list[str] = Field(default_factory=list)
    # With `order: "recent"`: the `cursor` that reads the next page, or null when no
    # document follows this page. A page can hold fewer than `top_k` hits and still
    # have one. Absent in relevance order, which is not paged.
    next_cursor: str | None = None
    # What the request's `live_sources` returned and one outcome per source; absent
    # when the request named none. It is not paged: a request that sends `cursor` and
    # `live_sources` searches the live sources again.
    live: KnowledgeLiveResults | None = None
    # What the answer covers and may leave out: the documents leg, the sources of the
    # namespaces read and how current each is, the copies left out for their state, and
    # one sentence. An answer to a request that sent `known_as_of` carries the past-time
    # block instead.
    coverage: Coverage | None = None
    # What the served hits' code states compare and, when a repository document's section
    # is marked, that a branch fix clears at the merge; '' when no hit names code.
    code_note: str = ""
    # What the request's `glossary` did; absent when the request did not send it.
    glossary: GlossaryResult | None = None
    # Each request option served otherwise than sent, such as the factor a `lifecycle:
    # down_rank` used; absent when there is none.
    applied: list[Applied] = Field(default_factory=list)
    # With `dedupe`: how many hits folded into another hit's `alternates`, by why; absent
    # when none did.
    dedupe_collapsed: dict[FoldReason, int] = Field(default_factory=dict)
    # `page_expired` when the request's `page` is unknown or expired, with no hits;
    # absent otherwise.
    abstain_code: str | None = None
    # With `format: "table"`, in place of `results`: the fields of each row of `rows`, in
    # the order the hits first hold them, an object of scalars as one `<field>.<key>`
    # column per key. Absent otherwise, and when no hit matched (`results` is `[]`).
    columns: list[str] | None = None
    # With `format: "table"`: one array per hit, in `results` order, a cell per column of
    # `columns`, null where the hit lacks the field.
    rows: Annotated[list[list[Any]] | None, CONTENT] = None
    # With `format: "table"`: the columns present and equal on every hit, by name, left
    # out of `rows`; `{}` for a single hit.
    constants: Annotated[dict[str, Any] | None, CONTENT] = None
    # With `facet_counts`: each field's values counted over every readable item that
    # passes the request's filters and literal predicates, whatever the ranking (the count
    # set), and under `masked` where your access does not include the field's class;
    # absent without `facet_counts`, or when the counts could not be read, which the
    # coverage's `facet_counts` leg says.
    facet_counts: Annotated[dict[str, FacetFieldCounts] | None, CONTENT] = None
    # Not on the wire: the coverage leg of counts that left items out, could not be read or
    # ran past the caller's cut, and whether the request's mirror checks failed while they
    # ran, which leaves the documents leg partly searched; the op's handler puts both in
    # `coverage`.
    _facet_leg: LegCoverage | None = PrivateAttr(default=None)
    _facet_mirrors_unread: bool = PrivateAttr(default=False)
    # Not on the wire: the request's resolved facet conditions, which the glossary's pass
    # filters by without resolving them again.
    _facet_filters: tuple[FacetPredicate, ...] = PrivateAttr(default=())
    # Not on the wire: the query's vector, which the glossary's pass reuses, and whether
    # these hits miss the query (a knowledge gap), which the glossary judges again.
    _query_vec: list[float] = PrivateAttr(default_factory=list)
    _missed: bool = PrivateAttr(default=False)
    # The live legs of the `live` section, as served: its read receipts. Not served.
    _live_legs: tuple[LegResult, ...] = PrivateAttr(default=())
    # Not on the wire: the sources of the namespaces searched, read beside the search,
    # and whether that read failed; the op's handler puts them in `coverage`.
    _sources: list[SourceCoverage] = PrivateAttr(default_factory=list)
    _sources_unread: bool = PrivateAttr(default=False)
    # Not on the wire: how the keyword ranking scored (`lexical_leg.LexicalPath`; None
    # when none ranked), which the coverage's documents leg names.
    _lexical: str | None = PrivateAttr(default=None)
    # Not on the wire: whether the vector reads were warm or cold (`leg_work.Tier`;
    # None when none was measured), which the coverage's documents leg names.
    _tier: str | None = PrivateAttr(default=None)
    # Not on the wire: what the literal passes did (None when no literal applied), which
    # the coverage's documents leg names.
    _literal: LiteralOutcome | None = PrivateAttr(default=None)
    # Not on the wire: how the vector leg ranked each namespace searched, which the
    # coverage's documents leg names (`vector`).
    _vector: list[VectorLeg] = PrivateAttr(default_factory=list)
    # Not on the wire: the coverage notes of these results, which the op's handler puts in
    # `coverage`. Every producer extends them with `add`; none assigns the slot, so the
    # notes of every producer on one render reach the answer. `model_copy` shares the
    # slot, so an output that merges several searches' hits takes a new one
    # (`CoverageNotes.joined`).
    _coverage_notes: CoverageNotes = PrivateAttr(default_factory=CoverageNotes)
    # Not on the wire: the namespaces an `all_mine` search ended before, on a close hit of
    # those it reads first (`search_private_first`).
    _unreached: tuple[str, ...] = PrivateAttr(default=())
    # Not on the wire: whether the search of a repository's documents that joins this one
    # was dropped (`repo_docs.RepoSearch.dropped`).
    _repo_dropped: bool = PrivateAttr(default=False)
    # Not on the wire: the hits `lifecycle: exclude_archived` left out of the ranking,
    # which the op's handler counts in `coverage.trimmed`.
    _archived_trimmed: int = PrivateAttr(default=0)
    # Not on the wire: the documents a creation-date filter left out for recording no
    # creation time, which the op's handler counts in `coverage.trimmed`.
    _no_created_at: int = PrivateAttr(default=0)
    # Not on the wire: the reranker a search ordered by date skipped (None when none
    # would have applied), which the coverage's documents leg names.
    _rerank: RerankLeg | None = PrivateAttr(default=None)
    # Not on the wire: on a parked page, the blob it was read from, the index in it of each
    # served hit's ref and of the first ref the page did not read (None at the list's
    # end): where a further cut continues (`parked.park`).
    _parked_page: tuple[str, list[int], int | None] | None = PrivateAttr(default=None)
    # Not on the wire: with `dedupe` and `exclude`, what the excluded hits the search found
    # share with their copies (`hit_copies.seen_copies`): a search whose hits join these
    # leaves out the copies among its own.
    _seen_copies: frozenset[CopyKey] = PrivateAttr(default=frozenset())

    @property
    def query_vec(self) -> list[float]:
        return self._query_vec

    @property
    def missed(self) -> bool:
        return self._missed

    @model_serializer(mode="wrap")
    def _drop_absent_live(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if data.get("live") is None:
            data.pop("live", None)
        # A search ordered by date sets `next_cursor`, null included; no other answer
        # carries the key.
        if "next_cursor" not in self.model_fields_set:
            data.pop("next_cursor", None)
        # `coverage` only on an answer that sets it: a search's own answer always does.
        if self.coverage is None:
            data.pop("coverage", None)
        if self.glossary is None:
            data.pop("glossary", None)
        if not self.applied:
            data.pop("applied", None)
        if not self.dedupe_collapsed:
            data.pop("dedupe_collapsed", None)
        if self.abstain_code is None:
            data.pop("abstain_code", None)
        if self.facet_counts is None:
            data.pop("facet_counts", None)
        return omit_none(data, TABLE_KEYS)  # set by the transport, for a table


# The hits `fields` projects on `knowledge.search`: a document hit, and a live source's
# result; the fields it may name are theirs, as they are served (`_meta`).
KNOWLEDGE_HIT_MODELS: tuple[type[BaseModel], ...] = (_SearchHit, KnowledgeLiveHit)
KNOWLEDGE_HIT_FIELDS: frozenset[str] = frozenset().union(
    *(wire_names(m) for m in KNOWLEDGE_HIT_MODELS)
)


class _KnowledgeBulkEntry(LabelFields):
    content: str
    source_uri: str
    title: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list, fail_fast=True)
    metadata: dict[str, Any] = Field(default_factory=dict)
    # As `knowledge.add`'s: an https link to where the document came from.
    source_link: str | None = Field(default=None, max_length=MAX_LINK_CHARS)
    # As `knowledge.add`'s: when the document's source last changed, with an offset.
    source_modified_at: str | None = Field(default=None, max_length=MAX_DATE_CHARS)
    # As `knowledge.add`'s, for this entry: a mismatch answers `conflict` in its
    # `outcomes` entry, and the other entries are written.
    expected_revision: int | None = Field(default=None, ge=0, le=REVISION_MAX)
    # As `knowledge.add`'s, for this entry.
    derived_from: list[DerivedFromIn] | None = Field(default=None, max_length=DERIVED_FROM_CEILING)
    # As `knowledge.add`'s, for this entry.
    replaces: list[ReplacesEntry] | None = Field(default=None, max_length=REPLACES_CEILING)
    # As `knowledge.add`'s: what this entry changes and why.
    change_note: str = Field(default="", max_length=NOTE_CHARS_MAX)
    # As `knowledge.add`'s: the content_sha256 of your open draft of this document.
    expected_draft_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    # As `knowledge.add`'s: `bot` or `agent` declares this entry's text machine-written.
    author_kind: DeclaredAuthorKind = ""
    evidence_class: SentEvidenceClass = None
    access: AccessListIn | None = Field(
        None,
        description="An access list, refused with the whole call (422 VALIDATION_FAILED, "
        "reason `access_needs_source`): only an upload to a mirrored source stores one. An "
        "entry without one is written for every reader of the namespace.",
    )

    # The label columns a source worker's batch computed for the entry
    # (`labels.label_columns`), which its document and chunks store; empty keeps the
    # head's. Never on the wire.
    _label_columns: dict[str, Any] = PrivateAttr(default_factory=dict)


class KnowledgeBulkAddInput(PerItemInput, AudienceInput):
    """Batched ingestion: many documents in one CH round-trip.

    Same per-doc behavior as `knowledge.add`: each entry replaces the document at its
    `source_uri`, whose earlier chunk versions are retired, under both authorities, as
    `knowledge.upsert` does. With `replace` an entry its live document already matches
    is not written. Chunking still applies per-doc per the configured policy.
    An entry with `expected_revision` is written only over that live revision; a
    conflicting entry is answered in `outcomes` and the others are written.
    """

    org: str
    namespace: str
    # The documents to add (1-500), each chunked and embedded like a `knowledge.add`;
    # each `source_uri` at most once, or the call is refused (422) with nothing written.
    entries: Annotated[list[_KnowledgeBulkEntry], LEDGER_WITHHELD] = Field(
        ..., min_length=1, max_length=500, fail_fast=True
    )
    # The agent writing the documents, stored on each and on every chunk for
    # provenance; an end-user token's signed `agent` takes its place. Empty = '-'.
    agent: str = Field(default="", max_length=128)
    # The session the documents were written in (a chat, an agent run): stored on
    # each and on every chunk, and `knowledge.search` filters on it. Empty = '-'.
    session_id: str = Field(default="", max_length=256)
    # What the content is, when it is not the writer's own: `derived` (an agent
    # wrote it from other content), `external` (fetched: a page, a tool's
    # result) or `imported`. The server decides every other class.
    source_class: str | None = None
    # True skips an entry whose live document has the same title, description, content,
    # tags and metadata and names it in `unchanged`; with or without it an entry
    # replaces the document at its `source_uri`. False (the default) writes every entry.
    replace: bool = False


class _KnowledgeBulkEntryResult(BaseModel):
    source_uri: str
    doc_id: str
    chunks_created: int


class _KnowledgeEntryRefusal(BaseModel):
    # The error code the entry would have answered alone: `CHECKS_REQUIRED` for a text a
    # required regression suite holds, `LOCKED` for new text on a repository's document
    # or an agent's write that a protected document refuses, `AUTH_INSUFFICIENT`
    # (`review_required`) for an agent's entry Agent drafts would hold that sends
    # `replaces: []` or names one over a document no write numbered, `DRAFT_LIMIT` past
    # the drafts limits, `OVERLOADED` when the review settings changed meanwhile.
    code: str
    # That error's `reason`; '' when it has none.
    reason: str = ""
    # That error's `refused_action`: `bulk_add` for the entry's own document, `replaces`
    # for a protected one its `replaces` names; '' when it has none.
    refused_action: str = ""
    # With `refused_action` `replaces`: that entry of `replaces`, as sent.
    declared: str = ""
    # That error's message, for an entry refused for its label or written alone for it
    # (an invalid field named first, as `field: message`); '' for the batch's own
    # refusals, which the code and reason name.
    message: str = ""


class _KnowledgeBulkEntryOutcome(LabelReply):
    source_uri: str
    # As `knowledge.add`'s `outcome`, or `refused`: the entry was not written, and
    # `refused` says why (`VALIDATION_FAILED` with the label's reason, such as
    # `derivation_required`, for an entry whose label a write of it alone would refuse,
    # or `labelled_entries_over_limit` for one to be written alone for its label past the
    # first 200 of the call, which another call writes).
    outcome: BulkOutcome
    # The entry's live revision after the call; 0 when none is live.
    revision: int
    # True when this entry was written.
    written: bool
    # True when the entry's `expected_revision` was not its live revision.
    conflict: bool = False
    # With `conflict`: the live revision, its content hash, who wrote it and when.
    current: DocumentCurrent | None = None
    # With `refused`: why.
    refused: _KnowledgeEntryRefusal | None = None
    # As knowledge.add's: the draft that holds this entry, and its content_sha256.
    draft_id: str = ""
    content_sha256: str = ""
    # Anchors the written entry could not track; the entry is stored either way.
    anchor_warnings: list[AnchorWarningOut] = Field(default_factory=list)
    # Frontmatter values of the written entry not served as properties, each `key: why`;
    # the entry is stored either way.
    properties_skipped: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # As knowledge.add's: the entry's frontmatter replaces stored but not linked.
    link_warnings: list[LinkWarningOut] = Field(default_factory=list)
    # As knowledge.add's: the marks this entry's write settled, and those still open.
    marks_cleared: list[MarkRef] = Field(default_factory=list)
    marks_open: list[MarkRef] = Field(default_factory=list)


class DocumentChecksHeld(BaseModel):
    """A document text a required regression suite holds.

    The entry a 409 `CHECKS_REQUIRED` of a document write lists for the address."""

    source_uri: str
    # The required suite that covers the address, and its current revision.
    suite: str
    revision: int
    # The state of the text under that revision; '' for a token narrowed below the
    # namespace, which also reads no counts (null).
    state: str = ""
    # The deciding result set's cases by outcome, and the revision's cases whose pinned
    # evidence changed or is gone, left out of those counts: only a publish that pins
    # the current evidence clears them.
    passed: int | None = None
    failed: int | None = None
    unavailable: int | None = None
    drifted: int | None = None
    # The hash of the document's title and text, to record results under with
    # knowledge.suites.submit_results (`source_uri`); the same write is then stored.
    content_sha256: str = ""


class KnowledgeBulkAddOutput(AudienceEcho):
    # One result per entry written, in input order: its `source_uri`, new `doc_id` and
    # chunk count.
    written: list[_KnowledgeBulkEntryResult]
    # With `replace`: the `source_uri` of each entry skipped because its live document
    # already matches it, in input order. Empty without `replace`.
    unchanged: list[str] = Field(default_factory=list)
    # The entries not written because a required regression suite holds their text, in
    # input order; the other entries are written. Once an administrator of the
    # namespace records passing results for an entry's `content_sha256`, the same entry
    # is written.
    skipped_checks_required: list[DocumentChecksHeld] = Field(default_factory=list)
    # One per entry, in input order: what was done with it. Null from a server that does
    # not report it.
    outcomes: list[_KnowledgeBulkEntryOutcome] | None = None
    # The documents the `derived_from` lists of the entries written or rebuilt name. Null
    # from a server that does not read `derived_from`.
    sources_linked: int | None = None
    # The documents the `replaces` lists of the entries written or rebuilt name. Null from
    # a server that does not read `replaces`.
    replaces_linked: int | None = None
    # How many entries sent `labels` and had their label computed from them. Null from a
    # server that does not take per-entry labels.
    labels_applied: int | None = None
    # Embedding model that produced the chunk vectors.
    embedding_model: str
    # Dimension of the chunk vectors.
    embedding_dim: int


class LineRange(BaseModel):
    """A range of a document's lines, both ends included, counted from 1."""

    # The first line to return, from 1.
    start: int = Field(ge=1)
    # The last line to return. Past the document's end the range stops there.
    end: int = Field(ge=1)


# The input fields a `knowledge.get` refused for its reply budget offers to narrow by.
GET_NARROW: tuple[str, ...] = ("chars", "lines", "fields")


# Closed: an unknown key is refused by name, so a misspelt `end` never reads to the end.
class CharRange(ClosedModel):
    """A span of a document's text in characters, counted from 0, `end` exclusive."""

    # The first character, from 0.
    start: int = Field(ge=0)
    # One past the last character; null reads to the end of the text. Past the end, the
    # range stops there.
    end: int | None = Field(default=None, ge=0)


# Closed: an unknown key is refused by name, so a misspelt `chars` never reads the whole text.
class FetchItem(ClosedModel):
    """One document of a `knowledge.get` that reads several."""

    # The document to fetch.
    source_uri: str = Field(min_length=1)
    # The namespace it is read in; unset reads the call's `namespace`. A namespace you
    # cannot read answers as a missing document.
    namespace: str | None = Field(default=None, min_length=1)
    # Only these lines of its text, as the call's `lines` reads them.
    lines: LineRange | None = None
    # Only these characters of its text, as the call's `chars` reads them; not with `lines`.
    chars: CharRange | None = None


class KnowledgeGetInput(ReplyResume, PerItemInput, AudienceInput):
    """Fetch a single document by source_uri, or a `catalog://` catalogue card, or several
    by `items`.

    Returns the latest non-superseded version by default; set
    `include_superseded=True` to read an old (soft-deleted) row.
    """

    org: str
    namespace: str
    # The document to fetch; `catalog://<namespace>/<card>` reads a source's catalogue
    # card as Markdown, and `catalog://<namespace>/<type>/<card>` a provider's, such as
    # `registration/<live source>`; `entity:<kind>/<key>` reads an entity record in
    # `entity_record` and the items that mention it in `graph`. Leave it unset with
    # `items`: a call names one of the two (reason `source_uri_required`).
    source_uri: str = ""
    # Several documents in one call, answered in `items` in this order, each read as
    # current and whole or by its own `lines` or `chars`, at most
    # `knowledge_fetch_max_items` (reason `limit_exceeded`); with `links`, at most
    # `knowledge_links_traverse_max_seeds`, those past the first `knowledge_fetch_max_items`
    # deferred. Not with `source_uri` or another field of a single document's read (reason
    # `items_with_source_uri`). Past the reply budget the rest answer `deferred: true`,
    # and `cut.next` reads them.
    items: list[FetchItem] | None = Field(
        default=None, min_length=1, max_length=FETCH_ITEMS_CEILING
    )
    # Also return a soft-deleted or superseded version; False returns only the live one.
    include_superseded: bool = False
    # Record time: the document as it was recorded at that instant, with a
    # `history_coverage` block; a document changed since answers its passages of then.
    # Not with `revision` (422 AS_OF_AMBIGUOUS) or `include_superseded`. None = the
    # document as it is now.
    known_as_of: datetime | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # The document at this published revision (1, 2, ...), by the passages of the newest
    # ingestion that records it, with a `history_coverage` block. Not with `known_as_of`
    # or `include_superseded`. None = the document as it is now.
    revision: int | None = Field(default=None, ge=1, json_schema_extra=MCP_HIDDEN)
    # Only these lines of the text (from 1), split at each line feed. The answer's
    # `revision` and `content_sha256` stay the whole document's: never write a range
    # back as the whole text. At a past time, refused on a document held then as the
    # passages of an earlier ingestion (PAST_TIME_UNSUPPORTED). None reads the whole text.
    lines: LineRange | None = None
    # Only these characters of the text (from 0, `end` exclusive), as `body_total` counts
    # them. Not with `lines` (VALIDATION_FAILED, reason `chars_with_lines`) or
    # `include_turns`; at a past time, refused as `lines` is. None reads the whole text.
    # Past the reply budget a read is served a page at a time: `cut.next` reads on.
    chars: CharRange | None = None
    # Sent by the `cut.next` of a read at a past time, never set by a caller: what its
    # `reply_offset` counts, characters of the span the read asks for (`chars`) or
    # passages of an earlier ingestion (`passages`); a read of now counts characters. A
    # document written again between pages can change the answer's form: a continuation
    # that counts the other unit is then served from the start with `set_changed`, and
    # one with `lines` or `chars` that meets passages is refused (PAST_TIME_UNSUPPORTED).
    reply_unit: Literal["chars", "passages"] | None = Field(
        default=None, json_schema_extra=MCP_HIDDEN
    )
    # Only these answer fields (of each item, with `items`), by name, beside `found`,
    # `source_uri`, `namespace`, `source_class` and the rest of the document's label
    # (`audience_label`, `machine_authored`, `_meta`), `deferred`, what says which answer
    # it is (`replaced_by`, `your_draft`, `draft`, and at another time `as_recorded`,
    # `since`, `history_coverage`) and what says which span the answer holds and how it
    # continues (`range`, `complete`, `evidence`, `body_total`, `truncated`, `cut`,
    # `set_changed`, and with `fresh` `fresh` and `fresh_unavailable`), the answer's
    # `audience`, and with `links` the graph and how it was read (`applied`,
    # `ignored_args`, `namespaces_unread_count`): a read with `links` that names
    # `source_uri` alone reads the graph alone, and any other names read the document. An
    # unknown name is refused (reason `unknown_field`). Unset = every field.
    fields: list[FieldName] | None = Field(default=None, max_length=FIELDS_MAX)
    # Also read each document served from its source now, and on an entity address run
    # the live operation its kind binds, answered in `fresh` or `fresh_unavailable` and
    # never stored; false serves the stored copy or record alone.
    fresh: bool = False
    # Hidden text
    # Also return the passages the original hid, each listed in hidden_passages. A
    # person's token over HTTP only; refused to agents and over MCP.
    include_hidden: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Also return every turn of a meeting or chat document, 200 a page, in
    # `discussion.turns`, each with its char range in the whole document's text; false
    # returns the discussion fields without turns. Not with `known_as_of` or `revision`
    # (PAST_TIME_UNSUPPORTED), nor with `lines`, whose slice the ranges would not count
    # (VALIDATION_FAILED).
    include_turns: bool = False
    # The `discussion.next_turns_cursor` of the page before, to read the next 200 turns;
    # needs include_turns. Unset reads the first page.
    turns_cursor: str | None = Field(default=None, max_length=TURNS_CURSOR_CHARS)
    # Text bots or agents wrote: `exclude` leaves out a meeting or chat document's turns
    # they wrote, and the text of a document one of them wrote, at the current revision
    # only; `demote` (the default) and `include` serve the whole document.
    machine_authored: MachineAuthored = "demote"

    # Agent drafts

    # `mine`: also serve your open draft of this document with its text.
    draft: Literal["mine"] | None = None
    # Read this draft of the document with its text: a writer of the namespace, its author,
    # or, for a draft with `drafted_from: "code"` on a repository's trunk, any reader of
    # the trunk.
    draft_id: str | None = Field(default=None, min_length=36, max_length=36)

    # Linked items, hop by hop: relations, direction, depth, limit per node and cursor;
    # strong links unless authority says otherwise; derived: links computed at read from
    # the namespace's rules. With `items`, one graph walks from every item. The answer's
    # `graph` holds them; unset reads none.
    links: LinksRequest | None = None
    # `facets`: each of the item's facet values also names its rule and where it came
    # from (a metadata path, the title or the text with its span, a map entry, a template
    # generation or the facets it was derived from), in `facet_explain`. Unset explains
    # nothing.
    explain: Literal["facets"] | None = None
    # The person holders memo (`person_identity.HoldersMemo`) of the call of several
    # documents this read is an item of, set in process on each item's read so the call
    # reads each person key's holders once; None for a read of one document. Never on the
    # wire.
    _person_holders: Any = PrivateAttr(default=None)
    # The records the entity addresses among the items of the call of several documents
    # this read is an item of serve, by address as sent, each record's namespace judged
    # before any item is read (`entity_fetch.gated_records`); set in process on each
    # item's read, None for a read of one document. Never on the wire.
    _entity_records: Any = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _unit_of_a_page(self) -> KnowledgeGetInput:
        # It names what a `reply_offset` counts: without one there is no page to count.
        if self.reply_offset is None and self.reply_unit is not None:
            raise ValueError(
                "reply_unit continues a page: send it with reply_offset, as cut.next gives it"
            )
        return self


class KnowledgeFacetExplain(BaseModel):
    """Where one facet value of an item came from."""

    field: str
    value: Annotated[str, CONTENT]
    # The value type: keyword, enum, number, version, datetime, duration, boolean, person
    # or address.
    type: str
    # The source profile's facet rule that produced it.
    rule_id: str
    # What the rule read: metadata.<path>, title, text, or derived (other facets).
    input: str
    # The value's characters, start and end: in the title, or in the text this answer
    # serves (before a page's cut, without the passages it leaves out). None unless the
    # value was read from the revision this answer serves, and when such a passage
    # overlaps the value.
    span: tuple[int, int] | None = None
    # Up to 160 characters of the served title or text at the span, sent with the span.
    excerpt: Annotated[str | None, CONTENT] = None
    # The map entry that gave the value, by its index in the rule.
    entry: int | None = None
    # The template generation the item matched.
    generation: str | None = None
    # The facet fields a derived value was computed from.
    inputs: list[str] | None = None
    # The machine block the value was read from: its rule id and version, `<id>@<version>`.
    block: str | None = None
    # Who wrote that block, case-folded.
    author: Annotated[str | None, CONTENT] = None
    # The dataset a dictionary rule named the value from, `<source uri>#<dataset id>`, and
    # the snapshot it read.
    dataset: str | None = None
    snapshot: str | None = None

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(
            handler(self),
            (
                "span",
                "excerpt",
                "entry",
                "generation",
                "inputs",
                "block",
                "author",
                "dataset",
                "snapshot",
            ),
        )


class UnfurledRange(BaseModel):
    """Where a quoted section sits in `content`, in characters, end exclusive."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)


class UnfurledSection(BaseModel):
    """A page a link in the item pointed to, quoted after the item's text."""

    url: str = Field(description="The link the page was read from.")
    fetched_at: datetime = Field(description="When Loom read the page, UTC.")
    range: UnfurledRange = Field(
        description="The section's place in the whole served text, as the hidden passages "
        "count it, even when the call pages the text."
    )
    source_class: Literal["external"] = Field(
        default="external",
        description="The section's text is the page's, not the item's: its chunks are "
        "external text, and links in it are leads.",
    )


class Unfurled(BaseModel):
    """The pages a source's write quoted after the item's text from links to the hosts
    its admin listed, and the links it did not quote."""

    sections: list[UnfurledSection] = Field(default_factory=list)
    skipped: dict[str, int] = Field(
        default_factory=dict,
        description="The links not quoted, by outcome: capability_url (it may carry a key), "
        "not_allowlisted, over_limit and failed.",
    )


class HiddenPassageOut(BaseModel):
    """A passage of the returned text that the original file hid."""

    # The passage's hash.
    passage_sha256: str
    # Why the original hid it: `low_contrast`, `vanish`, `hidden_slide`, ...
    reason: str
    # What a read prints beside it: "[hidden in the original: white text]".
    label: str
    # Where a person finds it in the original: "paragraph 12", "page 3".
    place: str
    # Its offsets in `content`, in characters, end exclusive.
    start: int
    end: int
    # True when default reads leave it out (a hidden slide or sheet is served, labelled).
    excluded: bool


class DocumentPassage(BaseModel):
    """One passage of a document as an earlier ingestion wrote it."""

    # Its place in the document, from 0.
    chunk_idx: int
    # The passage's text.
    content: str
    # The heading breadcrumb the passage sits under; empty for unstructured text.
    section_path: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # The stamp of the ingestion that wrote it.
    doc_version: int
    # The document revision it was written as; 0 when the chunk records none.
    revision: int = 0
    # Hidden text
    # Why the original hid the passage's text (`hidden_slide`, `hidden_sheet`; any reason
    # with include_hidden); '' for none.
    hidden: str = ""


class KnowledgeOutlineInput(ReplyResume, PerItemInput, AudienceInput):
    """A document's table of contents, as recorded on its chunks at ingest,
    and optionally one section's assembled text.

    The move a reader makes with a long document: look at the outline, pick
    the section, read that. `section_path` selects a section by its heading
    breadcrumb (as returned in `sections[].path`); `include_children` folds
    its subsections in. A document whose chunks carry no headings reports
    `structured=False` and an empty outline."""

    org: str
    namespace: str
    # The document to outline.
    source_uri: str
    # Heading breadcrumb of the section to return as `section_content`;
    # empty returns the outline only.
    section_path: list[str] = Field(default_factory=list, fail_fast=True)
    # When True, `section_content` also includes the section's subsections.
    include_children: bool = True
    # Hidden text
    # Also outline and return the chunks whose text the original hid, each led by its
    # label in `section_content`. A person's token over HTTP only; refused to agents and
    # over MCP.
    include_hidden: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)


class _OutlineEntry(BaseModel):
    path: Annotated[list[str], CONTENT]
    title: str
    depth: int
    chunk_idxs: list[int]
    chars: int
    # The section's stable key, which survives a rename of its heading; '' when the
    # document has no current parse record.
    section_key: str = ""
    # How to name the section to Loom: its title when no other heading has it, else its
    # heading path, with ` [n]` for the n-th of same-named siblings.
    address: Annotated[str, CONTENT] = ""
    # The hash of the section's text as the parse record holds it.
    section_sha256: str = ""
    # The anchors this section declares.
    anchors: list[AnchorOut] = Field(default_factory=list)
    # The section's open stale mark (its code changed since the text was written); null
    # when none is open.
    mark: MarkOut | None = None


class KnowledgeOutlineOutput(AudienceEcho):
    # False when no live document has this `source_uri`; the rest is then empty.
    found: bool
    # Echo of the input `source_uri`.
    source_uri: str
    # Document title.
    title: str = ""
    # The document's source class: `imported` or `external` for text copied from outside
    # Loom or read live, whose title and section text an MCP reply fences (not the
    # headings `sections` lists); '' when nothing was found.
    source_class: str = ""
    # True when the chunks carry section headings; False means `sections` is empty.
    structured: bool = False
    # How many chunks the document has for the current embedding model.
    chunk_count: int = 0
    # The table of contents in document order: each heading's path, depth, chunks and size.
    sections: list[_OutlineEntry] = Field(default_factory=list)
    # When `section_path` was given: the section's text (its chunks in order)
    # and the chunk indices it came from. None when no chunk matched.
    section_content: Annotated[str | None, CONTENT] = None
    # Chunk indices `section_content` was assembled from; empty when none matched.
    section_chunk_idxs: list[int] = Field(default_factory=list)
    # The anchors of the whole document, of its preamble and of sections no entry of
    # `sections` lists, each naming its `section`.
    document_anchors: list[AnchorOut] = Field(default_factory=list)
    # The open marks of the whole document, of its preamble and of sections no entry of
    # `sections` lists, each naming its `section`.
    document_marks: list[MarkOut] = Field(default_factory=list)
    # What is wrong with the anchors the document's last write declared.
    anchor_warnings: list[AnchorWarningOut] = Field(default_factory=list)
    # Where the document's repository scope comes from: its namespace's repository
    # (`trunk`), a `repo:` tag (`tag`), its `loom-repo:` frontmatter (`frontmatter`), its
    # namespace's default repository (`default`), or none (`none`; `placed` for a
    # repository's own document written into a collection, which anchors nothing).
    scope_via: ScopeVia = "none"
    # The names of the scope's repositories the caller reads.
    repositories: list[str] = Field(default_factory=list)
    # True when the anchors were recorded from the document's current text; False while
    # its parse is behind, or for a document read from a source.
    anchors_current: bool = False
    # Whether the names the document writes as code become anchors and what turned them
    # off, for a caller who reads every repository of its scope; None otherwise.
    automatic: AutomaticOut | None = None
    # Hidden text
    # Chunks whose text the original hid, left out of the outline and `section_content`.
    hidden_omitted: int = 0


class KnowledgeSynthesizeInput(PerItemInput, AudienceInput):
    """Complete a task over WHOLE documents, not a search slice:
    every active chunk of the named documents is read in order, in windows
    that respect section boundaries, each window is noted once, and the notes
    are folded into the answer. With datasets, the task is also answered by a
    calculation over all their rows (knowledge.query), proposed by the model
    from their schemas and checked and run by the server. For summaries and
    questions whose evidence is spread across a long text or a table."""

    org: str
    namespace: str
    # Named user whose synthesis spend is checked; a token's user pin takes precedence.
    user_id: str = "-"
    # The documents to read in full (up to 50; this, `datasets` or both); unknown URIs
    # contribute nothing.
    source_uris: list[str] = Field(default_factory=list, max_length=50)
    # Source datasets to calculate over (up to 4, as knowledge.query takes them, a facets
    # dataset refused); one plan is proposed for the task, checked against their schemas
    # and run over every row.
    datasets: list[QueryDataset] = Field(default_factory=list, max_length=MAX_DATASETS)
    # What to do with the documents and datasets: a question to answer or a summary to write.
    task: str = Field(min_length=1, max_length=4000)
    # Characters of document text per map call; the reduce folds notes into batches of the
    # same size, and a calculation's note is at most half of it.
    window_chars: int = Field(default=24000, ge=2000, le=120000)
    # Cap on the answer's length in characters; a longer answer is cut and ends with `…`.
    max_answer_chars: int = Field(default=8000, ge=200, le=40000)
    # Cap on map calls; a corpus needing more is answered from the first
    # `max_windows` windows and `truncated` is set.
    max_windows: int = Field(default=64, ge=1, le=512)
    # List every turn each cited chunk of a meeting or chat covers, up to 20, in
    # `cited_chunks[i].discussion`, instead of the first and last; default false.
    include_turns: bool = False
    # Hidden text
    # Also read the chunks whose text the original hid, each led by its label. A person's
    # token over HTTP only; refused to agents and over MCP.
    include_hidden: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)

    @model_validator(mode="after")
    def _documents_and_datasets_hold(self) -> KnowledgeSynthesizeInput:
        if not self.source_uris and not self.datasets:
            raise ValueError("name source_uris, datasets or both")
        # With a dataset, a document by that name would cite as the calculation does.
        if self.datasets and CALCULATION_SOURCE in self.source_uris:
            raise ValueError(f"{CALCULATION_SOURCE!r} names the calculation, not a document")
        aliases = [d.alias for d in self.datasets]
        if len(set(aliases)) != len(aliases):
            raise ValueError("each dataset needs an alias of its own")
        return self


class SynthesizeCalculation(KnowledgeQueryOutput):
    """The calculation run for the task: knowledge.query's result (its columns, rows,
    row ids, completeness and receipt) and how the answer cites it."""

    # How the answer cites it: `knowledge.query#1`.
    citation: str


class _CitedChunk(BaseModel):
    source_uri: str
    chunk_idx: int
    # The document revision the chunk was written as (0 for a chunk written before it was
    # recorded), and where the chunk sits in the source for an extracted file
    # (`line_start`, `line_end`, a key path, ...; None for text a caller extracted).
    revision: int = 0
    locator: Annotated[dict[str, Any] | None, CONTENT] = None
    # The worst state of the code the chunk's section describes, as on knowledge hits; ''
    # when the section tracks no code.
    code_state: SectionCodeState = ""
    # Who said the chunk's text and when, for a chunk of a meeting or chat, each turn's
    # char range in the document's text; null for any other document.
    discussion: DiscussionHit | None = None
    # The chunk's place in its stored document, which places `discussion`; not served.
    _cited: CitedSpan | None = PrivateAttr(default=None)


class KnowledgeSynthesizeOutput(AudienceEcho):
    # The task's answer, citing chunks as `[source#idx]` and the calculation as
    # `[knowledge.query#1]`; empty when it abstained.
    answer: str
    # How many windows were read (one LLM map call each).
    windows: int
    # How many chunks the read windows covered.
    chunks_read: int
    # How many of the named documents had chunks to read.
    documents: int
    # How many fold rounds merged the notes into the answer; 1 when they fit one call.
    reduce_rounds: int
    # Distinct `source#idx` (or `source#a-b`, or a list of them for a window spanning
    # documents) citations in the answer, and `knowledge.query#1`, in the order found; each
    # names chunks the passes read or the calculation run.
    citations: list[str] = Field(default_factory=list)
    # Each chunk the kept `citations` name, once, in the order first cited: its revision
    # and its locator, so a caller can open the passage the answer came from.
    cited_chunks: list[_CitedChunk] = Field(default_factory=list)
    # Citations the model wrote naming a chunk the passes did not read, or a calculation not
    # run; removed from `answer`.
    unsupported_citations: list[str] = Field(default_factory=list)
    # True when the documents needed more than `max_windows` windows and only the first were read.
    truncated: bool = False
    # True when there is no answer to give; `abstain_reason` says why.
    abstain: bool = False
    # Why it abstained: `budget_capped` (over the cost cap), `llm_disabled`
    # (LOOM_LLM_PROVIDER=none), `no_chunks` (nothing to read), `needs_clarification`,
    # `ambiguous`, `invalid_plan` (see `clarification`) or `empty_answer`.
    abstain_reason: str = ""
    # ambiguous: the question to ask; invalid_plan: why no plan held; needs_clarification:
    # the dataset to approve (knowledge.dataset_approve); empty otherwise.
    clarification: Annotated[str, CONTENT] = ""
    # The calculation run over the datasets, cited in `answer` as `[knowledge.query#1]`.
    calculations: list[SynthesizeCalculation] = Field(default_factory=list)
    # LLM that wrote the notes and the answer; empty when it abstained before any call.
    model: str = ""
    # Hidden text
    # Chunks of the named documents whose text the original hid, not read.
    hidden_omitted: int = 0


class EntityOut(BaseModel):
    """The entity record an `entity:<kind>/<key>` address reads: its identity alone, as
    its catalogue or identity stream recorded it."""

    # Its address, `entity:<kind>/<key>`.
    address: str
    kind: str
    key: str
    # The namespace that holds the record.
    namespace: str
    # Its display names.
    names: Annotated[list[str], CONTENT]
    # Its identity attributes, by name, as its kind declares them.
    attributes: Annotated[dict[str, str], CONTENT]
    # live, or retired: its writer stopped recording it.
    state: RecordState
    # When it was retired; null while live.
    retired_at: datetime | None = None
    # When a write first and last recorded it.
    first_seen: datetime
    last_seen: datetime
    # The catalogue or identity stream that writes it: `catalog:<source>/<operation>` or
    # `stream:<source>`.
    origin: str
    # The other records of its namespace and kind joined to it by a verified key or a
    # decision, at most 8.
    joined: list[str]
    # Its kind's live binding as the call that reads its current state, which only a read
    # with `fresh` runs; null when the kind binds none.
    live: EntityLive | None = None


class DocumentAnswer(FetchEvidence):
    """One document as `knowledge.get` answers it: the answer of a read of one, and each
    item of a read of several."""

    model_config = ConfigDict(serialize_by_alias=True)

    @model_serializer(mode="wrap")
    def _omit_past_time(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # The fields of a read at a past time ride only on an answer to a request that
        # sent `known_as_of` or `revision`.
        data: dict[str, Any] = handler(self)
        if self.history_coverage is None:
            for name in _PAST_TIME_GET_FIELDS:
                data.pop(name, None)
        if not self.found:  # no document, no label: a missing one and an unreadable one alike
            for name in _LABEL_FIELDS:
                data.pop(name, None)
        if not self.bidi_controls:
            data.pop("bidi_controls", None)
        if not self.machine_omitted:
            data.pop("machine_omitted", None)
        # The hold fields ride only on an answer to a namespace admin, the fresh ones only
        # on an answer to a request that sent `fresh`, the facet ones only on an answer
        # about an item that has facets, and `entity_record` only on an entity address's.
        omitted = omit_none(
            data,
            (
                "on_hold",
                "hold_ids",
                "fresh",
                "fresh_unavailable",
                "facets",
                "facet_explain",
                "unfurled",
                "entity_record",
            ),
        )
        return self._shaped(project(omitted, self._projection))

    def _shaped(self, data: dict[str, Any]) -> dict[str, Any]:
        """`data` as this kind of answer serves it."""
        return data

    # False when no document matched; every other field except `source_uri`,
    # `replaced_by` and the drafts (`your_draft`, `draft`, `drafts`: a new document held
    # as a draft has them) is then None (and, on a read with `known_as_of` or `revision`,
    # `history_coverage`).
    found: bool
    # The document's identifier (the input `source_uri` when not found).
    source_uri: str
    # Document title.
    title: str | None = None
    # The document's description; '' when it has none. An upsert replaces it whole: send
    # it back with the title, tags and metadata to keep it.
    description: Annotated[str | None, CONTENT] = None
    # The document's extracted text: the whole text, or the span `chars` or `lines` asks
    # for (lines joined by "\n"); past the reply budget, the page `range` names, and
    # `cut.next` reads on.
    content: str | None = None
    # The document's tags.
    tags: Annotated[list[str] | None, CONTENT] = None
    # The document's metadata JSON; `{}` when it was empty or unreadable.
    metadata: Annotated[dict[str, Any] | None, CONTENT] = None
    # When this version's text was written.
    ingested_at: datetime | None = None
    # True when the returned version is soft-deleted or superseded.
    superseded: bool | None = None
    # Id of the returned document version.
    doc_id: str | None = None
    # The source's revision (1, 2, ... per source_uri); 0 for a document no write numbered.
    revision: int | None = None
    # Where the text came from: `asserted` (a writer's own), `derived`, `external` (read
    # from an upstream) or `imported` (copied from a source, and the class of a document
    # that stores none or one Loom does not know).
    source_class: str | None = None
    # Who wrote the text: `person`, `bot` or `agent`; '' when unknown.
    author_kind: str | None = None
    # How its writer knows the text: `firsthand`, `reported` or `inferred`; '' when
    # unknown.
    evidence_class: str | None = None
    # The row's label, to a reader of the row: the namespaces it is hidden from readers
    # without, and the removals that lapsed. Absent for an unlabelled document.
    label: LabelView | None = Field(default=None, exclude_if=lambda value: value is None)
    # For a file Loom extracted (knowledge.ingest): the format it was extracted as.
    format: str | None = None
    # For an extracted file: the extractor's parser and version that read it.
    parser: str | None = None
    # Deprecated: read `extraction`, which holds the same report; a later contract makes
    # `coverage` the shared coverage block.
    coverage: dict[str, Any] | None = None
    # For an extracted file: what was extracted (unit, total, extracted, failed, lost).
    extraction: dict[str, Any] | None = None
    # The hash the document's row stores for its title and text, unchanged by an edit
    # to spacing or line breaks alone; the whole text's, also with `lines`. Opaque: send it
    # back as `if_match_sha256` of stewardship.review and compare it with no other hash.
    # None on a row stored without one, and when a field class the caller does not read
    # masked the title or text this answer serves.
    content_sha256: str | None = None
    # The https link to where the document came from, as its `metadata` holds it under
    # `source_link`; None when it holds none, or one that is not such a link.
    source_link: str | None = None
    # When the document's source last changed, ISO 8601 in UTC, as its `metadata` holds
    # it under `source_modified_at`; None when it holds none, or no such time.
    source_modified_at: str | None = None
    # When the item was created at its source, ISO UTC, as a search hit of it says; null
    # when the source does not say, and on an `identified` answer.
    created_at: str | None = None
    # How far readers may rely on the document's source, as its namespace's admin graded
    # it and a search hit of it says; `unrated` for a source with no grade, a document no
    # source wrote, a deleted one and a read with `known_as_of` or `revision`.
    authority: Authority = "unrated"
    # For a live document a source wrote, where the copy came from, as a search hit of it
    # says: the source and its kind, the document's id at the host, how old the copy's text
    # is at most and who uploaded it. Null for every other document, for a deleted one and
    # on a read with `known_as_of` or `revision`.
    synced_from: SyncedFrom | None = None
    # The scalar values of the document's YAML frontmatter, as text, by key: up to
    # knowledge_frontmatter_properties_max keys (32 by default) of 64 characters, values
    # of up to 256. None for a copy of a source and on an `identified` answer, which
    # returns no text. Read from the text the answer serves: a frontmatter line it leaves
    # out (a hidden passage, or under `machine_authored: exclude` a document a machine
    # wrote or a turn one wrote) declares none.
    properties: Annotated[dict[str, str] | None, CONTENT] = None
    # Where the document's text is changed. Null, as `write_note` and `stale_sections`
    # are, when not found and on a read with `known_as_of` or `revision`: the three
    # describe the document now.
    text_owner: TextOwner | None = None
    # One line on how to change this document: the revision to send as
    # expected_revision, or where its text is owned.
    write_note: str | None = None
    # Every open mark of the document, the document level first, then by section order:
    # empty when it has none, null when its marks could not be read (`degraded` names
    # `marks_unread`).
    stale_sections: list[MarkOut] | None = None
    # The documents this one was built from, each with its state now, as you may know of
    # them; [] when it names none, null when they were not read (as stale_sections).
    derived_from: list[DerivedFromOut] | None = None
    # The live document that replaces this one, as you may know of it; also on
    # `found: false` for a deleted address a live document replaces (a rename). Null
    # when none does.
    replaced_by: ReplacedByOut | None = None
    # The documents this one replaces, each with who declared it and whether it is still
    # live, as you may know of them; [] when it replaces none, null when not read. When
    # the answer leaves out text of the frontmatter, as for `properties`, a `frontmatter`
    # one only while the frontmatter it serves still names it.
    replaces: list[ReplacesOut] | None = None
    # The decisions this document rests on, in frontmatter order, as you may know of
    # them; [] when it names none, null when its marks or its links were not read
    # (degraded names marks_unread or links_unread) or no parse record holds its text yet.
    # When the answer leaves out text of the frontmatter, as for `properties`, only those
    # the frontmatter it serves still names.
    rests_on: list[RestsOnOut] | None = None
    # Whether an agent's change of the document is refused: a person protected it, or a
    # protected prefix of its namespace covers it.
    protected: bool | None = None
    # Who protected the document and when (UTC); '' and null when only a prefix covers it.
    protected_by: str | None = None
    protected_at: datetime | None = None
    # The protected prefix of its namespace that covers it; null when none does.
    protected_prefix: str | None = None
    # What the live revision's write changes and why, as its writer sent it.
    change_note: Annotated[str | None, CONTENT] = None
    # The person who published the live revision from an agent's draft ('' for a direct
    # write).
    published_by: str | None = None
    # Your draft of the document: your newest open one from any session, whose
    # content_sha256 your next write sends as expected_draft_sha256, else the last one
    # decided within 30 days; without its text. It, `draft` and `drafts` are also served
    # with `found: false`, for the drafts of a deleted document.
    your_draft: DraftOut | None = None
    # With its text: the draft `draft_id` names (a writer of the namespace, its author, or,
    # for a draft with `drafted_from: "code"` on a repository's trunk, any reader of the
    # trunk, who is served no `review`), or with `draft: "mine"` the open one `your_draft`
    # names; null for a draft you may not read.
    draft: DraftOut | None = None
    # For a writer of the namespace: every draft of the document from the last 30 days,
    # open first, then the newest, without their text; null for a viewer.
    drafts: list[DraftOut] | None = None
    # With `known_as_of` or `revision`: `exact` when the answer is the document's current
    # row, unchanged since the time asked; `identified` when it is an earlier ingestion's
    # passages, with today's title, description, tags and metadata; else ''.
    as_recorded: Literal["", "exact", "identified"] = ""
    # On an `identified` answer: the passages in document order. `content`, `format`,
    # `parser`, `coverage` and `content_sha256` are then null: the full text of an
    # earlier ingestion is not stored.
    passages: list[DocumentPassage] | None = None
    # With `known_as_of` or `revision`: the stamp of the newest ingestion answered.
    doc_version: int | None = None
    # With `known_as_of` or `revision`: that stamp as a time.
    recorded_at: datetime | None = None
    # With `known_as_of` or `revision`: `current` when what is answered is what the
    # document holds now, `changed` when it was written again since, `deleted` when it
    # is deleted now.
    since: Literal["current", "changed", "deleted"] | None = None
    # With `known_as_of` or `revision`: when the answered ingestion was retired; null
    # while it is live.
    superseded_at: datetime | None = None
    # With `known_as_of`: true when a restore recorded without the delete's time followed
    # the time asked, so the document may have been deleted then.
    restored_since: bool | None = None
    # With `known_as_of` or `revision`: what the answer covers and what it may leave
    # out. The extraction's report is `coverage`.
    history_coverage: Coverage | None = None
    # Hidden text
    # Hidden passages left out of `content` (or of `passages`); a whole-text write built
    # on this read drops them.
    hidden_omitted: int = 0
    # The sentence saying so; '' when nothing was left out.
    hidden_note: str = ""
    # The passages present in `content` that the original hid (hidden slides and sheets,
    # and every one with include_hidden), offsets into `content`.
    hidden_passages: list[HiddenPassageOut] = Field(default_factory=list)
    # The bidirectional control characters `content` holds, kept as written: they can
    # make text read in another order than it is stored. Absent at 0.
    bidi_controls: int = 0
    # The pages its source's write quoted after the item's text from links to the hosts its
    # admin listed, and the links it did not quote; absent when the write neither quoted
    # nor skipped a link, and `sections` empty when it skipped every one.
    unfurled: Unfurled | None = None
    # With machine_authored `exclude`: the turns bots or agents wrote left out of
    # `content`, or 1 when one of them wrote the whole document. Absent at 0.
    machine_omitted: int = 0
    # The document's meeting or chat fields: kind, topic, participants, links, time
    # precision and, with include_turns, a page of turns; null for any other document, on
    # a read at a past time, and when its turn map could not be read on a read without
    # include_turns (`degraded` names `discussion_unread`).
    discussion: DiscussionDocument | None = None
    # True when the reply holds part of the span asked for: `cut` says where it stopped.
    truncated: bool = False
    # Where the reply stopped, with `cut.next`, the call that reads on.
    cut: Cut | None = None
    # True when the text a continuation read is not the text its first page read (the
    # document changed): the pages do not join, and `complete` is false.
    set_changed: bool | None = None
    # The ranges of the stored text the read left out, for the marks' heading lines; not
    # served.
    _hidden_cuts: tuple[tuple[int, int], ...] = PrivateAttr(default=())
    # The text the read serves from and the passages of it the original hid, which a page
    # is cut from; not served.
    _served: Served | None = PrivateAttr(default=None)
    # The frontmatter the served text holds, read with the cut ranges blanked, when a cut
    # reaches the stored one; None while the stored one is served whole. Not served.
    _cut_frontmatter: Frontmatter | None = PrivateAttr(default=None)
    # What the page planner held for the answer beside its page's text, its margin
    # included; None when no page was cut to a reply budget. Not served.
    _beside_page: int | None = PrivateAttr(default=None)
    # A source's copy the read served, as its read receipt names it (in its mirror); None
    # for a namespace's own document. Not served.
    _source_copy: ReceiptedDocument | None = PrivateAttr(default=None)
    # The catalogue card the read served, as its read receipt names it; None for a
    # document. Not served.
    _card: Item | None = PrivateAttr(default=None)
    # The fields `fields` asked for and those every answer keeps (`read_projection`); None
    # serves every field. Not served.
    _projection: frozenset[str] | None = PrivateAttr(default=None)
    # The coverage leg of an entity's fresh read: the live source it read and its state,
    # or why none was read (`entity_fresh`); None for any other answer. Not served: this
    # answer's `coverage` is the extraction report, which names no leg.
    _fresh_leg: LegCoverage | None = PrivateAttr(default=None)

    # Legal holds, answered to a namespace admin only
    # Whether a legal hold preserves the document: it can't be deleted or moved.
    on_hold: bool | None = None
    # The holds that preserve it ("H-7"), lowest first.
    hold_ids: list[str] | None = None

    # The item's current facet values by field, each list sorted: the values its source's
    # profile read of it, but none read from text the answer leaves out, and `["masked"]`
    # for a field whose class your access does not include. Absent when it has none, and
    # on a read with `known_as_of` or `revision`.
    facets: Annotated[dict[str, list[str]] | None, CONTENT] = None
    # With `explain: "facets"`: one entry per facet value, naming its rule and where it
    # came from. Absent otherwise.
    facet_explain: list[KnowledgeFacetExplain] | None = None

    # For an `entity:<kind>/<key>` address: the entity record you read there, which has no
    # text, revision or draft. Absent for a document.
    entity_record: EntityOut | None = None

    # The audience the namespace that stores the document's row declares, read from its
    # reach settings: `public`, `internal`, `members`, `personal`,
    # `restricted:<namespace>`, `item_access` or `labelled`; `unknown` when they could
    # not be read. Under a named audience, `members`, `labelled` and
    # `restricted:<namespace>` read as the audience the document was served for
    # (`group:<id>` or `user:<person>` as sent, `internal`, `public`).
    audience_label: str = UNKNOWN
    # True when the document's stored author kind is a bot's or an agent's, or a turn of a
    # meeting or chat that shares a character with `range` was written by a bot, an app
    # or an agent, as its turn map stores the author. Only a read with `include_turns`
    # reads the turns' authors: without it, false means not known to be machine-authored.
    machine_authored: bool = False
    # `{"ifc": {source_class, audience_label, machine_authored}}`: the document's
    # information-flow label (`server.core.ifc`), `source_class` `unknown` when empty.
    # Null only from a server that does not label.
    meta: ItemMeta | None = Field(default=None, alias="_meta")

    @field_serializer("meta")
    def _label(self, _: ItemMeta | None) -> ItemMeta:
        # As a hit's: built from the label fields on every dump.
        return ifc_of(self.source_class or "", self.audience_label, self.machine_authored)


# What a deferred item of a read of several documents serves: its address alone.
_DEFERRED_ITEM_FIELDS = frozenset({"found", "source_uri", "namespace", "deferred"})
# What the answer of a read of several documents serves beside its items: their graph
# too, with `links`.
_ITEMS_ANSWER_FIELDS = frozenset(
    {
        "found",
        "source_uri",
        "items",
        "truncated",
        "cut",
        "audience",
        "graph",
        "applied",
        "ignored_args",
        "namespaces_unread_count",
    }
)


class FetchItemOut(DocumentAnswer):
    """One document of a read of several (`items`), at the place the call named it."""

    # False when no document matched or you cannot read its namespace, alike; null when
    # it was deferred. Wider than a read of one document's, which is never null.
    found: bool | None = None  # type: ignore[assignment]
    # True when the item was not read, past the reply budget: the answer's `cut.next`
    # reads it.
    deferred: bool = False

    def _shaped(self, data: dict[str, Any]) -> dict[str, Any]:
        return project(data, _DEFERRED_ITEM_FIELDS) if self.deferred else data


class KnowledgeGetOutput(DocumentAnswer, AudienceEcho):
    # With `items`: each document in the order the call named it, its `namespace` the one
    # it was read in; the answer then holds `found` (true when any item was found),
    # `source_uri` '', `truncated`, `cut` and the `audience` sent, and with `links` also
    # `graph`, `applied`, `ignored_args` and `namespaces_unread_count`, and no other
    # field. Absent on a read of one document.
    items: list[FetchItemOut] | None = None

    # Links, answered to a request that sent `links`
    # The links the caller may read, walked from the document or from every item: each
    # item read and each item reached as nodes, each logical link once as an edge. Null
    # when `links` was not sent.
    graph: Graph | None = None
    # The `links` fields served otherwise than sent: a `depth` past
    # `knowledge_links_traverse_max_hops` is walked at that depth.
    applied: list[Applied] = Field(default_factory=list)
    # The request fields this answer did not apply: `links` and `explain` on a read at a
    # past time, `links` on a read of a catalogue card, and `links.derived` on a read of
    # several documents, which serves no derived link.
    ignored_args: list[str] | None = None
    # The caller's namespaces past the fan-out cap, whose links the graph does not read.
    namespaces_unread_count: int | None = Field(default=None, ge=0)

    def _shaped(self, data: dict[str, Any]) -> dict[str, Any]:
        # The links fields ride only on an answer to a request that sent `links`.
        if not self.applied:
            data.pop("applied", None)
        data = omit_none(data, ("graph", "ignored_args", "namespaces_unread_count"))
        if self.items is not None:
            return project(data, _ITEMS_ANSWER_FIELDS)
        data.pop("items", None)
        return data


class KnowledgeListInput(ReplyChars, PerItemInput, AudienceInput):
    """Paginated listing of the documents of one namespace or several, for curation tools."""

    org: str
    namespace: str
    # Also list the documents of these namespaces (or `@me`), each read-checked (403 for the
    # first refused), with a `next_cursor` that holds only for the same namespaces; empty =
    # `namespace` alone.
    namespaces: NamedNamespaces = Field(default_factory=list)
    # Documents carrying any one of these tags, in any case.
    tags: list[str] = Field(default_factory=list, fail_fast=True)
    # Require every one of `tags` instead of any one; default off. Not in the MCP listing:
    # the dashboard's stacked tag chips set it.
    tags_every: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Leave out a document carrying any one of these tags, as written, at most 8; empty
    # (the default) leaves none out. Not in the MCP listing: a repository's list of
    # attached documents sets it to leave out the documents made from its files.
    tags_none: list[str] = Field(default_factory=list, max_length=8, json_schema_extra=MCP_HIDDEN)
    # Documents dated at or after this time, ISO 8601 with an offset: a document's date
    # is its `source_modified_at`, or its write time when it has none. Unset = no lower
    # bound.
    since: AwareDatetime | None = None
    # Documents dated at or before this time, by the date `since` compares; one earlier
    # than `since` is refused (DATE_RANGE_EMPTY). Unset = no upper bound.
    until: AwareDatetime | None = None
    # Directory scope: documents whose source_uri starts
    # with one of these prefixes; empty = no prefix filter.
    uri_prefix: list[str] = Field(default_factory=list, max_length=8)
    # Match a literal part of the document address in any case. Empty matches
    # every address. Not with delimiter or deleted_only.
    uri_contains: str = Field(default="", max_length=2048)
    # Also list soft-deleted and superseded documents (their `superseded` is True). A
    # replaced document is live and listed whatever this says; see `exclude_replaced`.
    include_superseded: bool = False
    # Only documents whose frontmatter property equals the value exactly, for every pair
    # (up to 4); reads no document text. Empty (the default) filters nothing. Does not
    # combine with `delimiter`.
    property_equals: dict[
        Annotated[str, Field(min_length=1, max_length=PROPERTY_KEY_CHARS_MAX)],
        Annotated[str, Field(min_length=1, max_length=PROPERTY_VALUE_CHARS_MAX)],
    ] = Field(default_factory=dict, max_length=PROPERTY_FILTERS_MAX, fail_fast=True)
    # Leave out the documents a live document replaces (they are live and listed
    # otherwise, only demoted in search); `include_superseded` is the other way round: it
    # brings back deleted documents.
    exclude_replaced: bool = False
    # Newest first by write time (`ingested`, the default) or by the date `since` compares
    # (`recent`), so an import written in one hour lists by its sources' dates. With
    # `stale`, `stale_since` lists the oldest open mark first, and documents whose marks
    # are all moved code (or body changes a repository labels) after the others.
    order: Literal["ingested", "recent", "stale_since"] = "ingested"
    # At most this many rows per page (1-500), with `delimiter` rows and prefixes together;
    # `next_cursor` fetches the next page.
    limit: int = Field(default=50, ge=1, le=500)
    # The `next_cursor` of the page before, sent with the same `order`, namespaces (or
    # `repo`) and, with `delimiter`, `uri_prefix`; one made under another order, or one of
    # a list by time sent with `delimiter`, is refused (CURSOR_ORDER_CHANGED).
    cursor: str | None = None
    # "/" lists one folder: the documents directly under `uri_prefix` (one prefix; none
    # lists the top) and, in `prefixes`, each next path segment with its document count,
    # in path order and cursor pages. Combines with the tag, date, namespace,
    # include_superseded and exclude_replaced filters, not with `order` or `property_equals`
    # (filter_combination).
    delimiter: Literal["/"] | None = None
    # The output fields the caller reads (a whitelist
    # resolved against the row model, as memory.list's is); unset,
    # every field. `namespace`, `source_uri` and `source_class` always ride, and so does
    # each field of `_LIST_WHEN_SET` (`server.knowledge.app.document_reads`) whose value
    # is neither null nor the value that map gives a document without it, and a held
    # document's `on_hold` and `hold_ids`. The Documents page names the eleven fields
    # its rows render and leaves out content_preview, a third of an unprojected page.
    fields: list[str] | None = Field(default=None, fail_fast=True)
    # Only documents with an open draft (writers of their namespace only); `drafts` then
    # lists every author's drafts of the last 30 days.
    has_open_draft: bool = False
    # Only documents you hold a draft of from the last 30 days; `drafts` then lists your
    # drafts (open, outdated, published or rejected) with their notes.
    my_drafts: bool = False
    # Only protected documents: protected one by one, or under a protected prefix. Agents:
    # these are the documents you must not write; tell the user what should change.
    protected: bool = False

    # Living documents

    # Only documents with an open mark: a section whose described code changed, moved or
    # went, a source it was built from changed, or a decision it rests on changed. Default
    # off.
    stale: bool = False
    # With `stale`: the stale sections of this repository (its id, owner/name or a code
    # namespace), in its trunk code namespace and every namespace you can read, in place of
    # `namespace` and `namespaces`; an unknown repository lists nothing. '' for no
    # repository filter.
    repo: RepoReference = Field(default="", max_length=256)
    # With stale: only documents whose open mark has this cause: code (their code changed),
    # source (a document they are built from changed) or decision (a decision they rest on
    # changed). 422 cause_needs_stale without stale. Not with `delimiter` or `deleted_only`.
    cause: Literal["code", "source", "decision"] | None = None
    # Only documents that rest on this decision: <namespace>/decision:<16 hex>,
    # memory:<namespace>/decision:<16 hex>, or decision:<16 hex> in a list of one namespace
    # without `repo`. Not with `delimiter` or `deleted_only`.
    rests_on: str = Field(default="", max_length=300)
    # Only documents you are responsible for, as stewardship.list's `mine` means it.
    # Default off.
    mine: bool = False
    # Only documents holding text their original hid (white text, hidden runs, invisible PDF
    # text): the Documents page's Holds hidden text. Not with `delimiter`. Default off.
    holds_hidden_text: bool = False
    # Only DOCX, HTML and PDF documents whose latest extraction did not check for hidden
    # text (loom docs recheck-hidden reads it). Not with `delimiter`. Default off.
    hidden_not_checked: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)

    # List deleted documents still inside the 89-day restore window, newest deletion first
    # (`deleted_at`), with why and by whom they were deleted and the decisions a restore
    # brings back. Documents deleted for good for privacy are not listed. Combines with
    # `uri_prefix`, `limit`, `cursor` and `fields` only (filter_combination); default false.
    deleted_only: bool = False


_LIST_HOLD_FIELDS = frozenset({"on_hold", "hold_ids"})


class _KnowledgeListEntry(ProjectedRow):
    # Where the document is: `namespace`, or one of `namespaces` (`@me` as the personal
    # namespace it names).
    namespace: str
    source_uri: str
    title: str
    # Its source class: `imported` or `external` for text copied from outside Loom, whose
    # title, preview, properties and repository path an MCP reply fences. Rides whatever
    # `fields` names.
    source_class: str = ""
    # The meeting's topic for a transcript whose store names one; '' otherwise.
    topic: Annotated[str, CONTENT] = ""
    description: Annotated[str, CONTENT] = ""
    tags: Annotated[list[str], CONTENT]
    ingested_at: datetime
    chunk_count: int
    superseded: bool
    # Original-file metadata; has_blob is True when an original binary
    # was preserved at upload time and can be downloaded.
    has_blob: bool = False
    blob_size: int = 0
    blob_content_type: str = ""
    original_filename: Annotated[str, CONTENT] = ""
    # First ~200 chars of extracted text, for list snippets.
    content_preview: Annotated[str, CONTENT] = ""
    # The https link to where the document came from; None when it has none.
    source_link: str | None = None
    # When the document's source last changed, ISO 8601 in UTC; None when it has no
    # source date.
    source_modified_at: str | None = None
    # How many anchor warnings the document's latest parse record holds, 0 without one;
    # the record can be of an older text (knowledge.outline's `anchors_current`).
    anchor_warnings: int = 0
    # How many decisions warnings the document's latest parse record holds (entries not
    # linked, linked entries whose decision changed, decision keys under replaces or
    # supersedes), 0 without one.
    decision_warnings: int = 0
    # The document's frontmatter properties, as `knowledge.get` serves them, `{}` when it
    # has none; None while its text is not parsed yet (written by an older server), for a
    # deleted document and for a copy of a source. Rides whatever `fields` names unless
    # None.
    properties: Annotated[dict[str, str] | None, CONTENT] = None
    # As knowledge.get's, on a protected document only; null otherwise.
    protected: bool | None = None
    protected_by: str | None = None
    protected_at: datetime | None = None
    protected_prefix: str | None = None

    # Living documents

    # Where the document's text is changed.
    text_owner: TextOwner | None = None
    # The document's open marks, the document level first, then by section order.
    marks: list[MarkOut] = Field(default_factory=list)
    # The repositories (ids) whose code the document's sections track.
    tracks_code_in: list[str] = Field(default_factory=list)
    # With `stale` or `mine`: the document's steward and the account that should act, as
    # stewardship.list names them, '' for nobody; null on another list, and on a stale
    # list when its namespace's items could not be read (`stewards_unread` in the
    # degradation notes).
    steward: str | None = None
    responsible: str | None = None
    # To a writer of the namespace: the document's open drafts waiting for a person,
    # oldest first, each with the sections publishing it clears; null to another reader.
    open_drafts: list[OpenDraftOut] | None = None
    # Hidden text
    # Whether the latest extraction checked the text for passages the original hid; null
    # for text no extraction checks (written to Loom, mirrored Markdown).
    hidden_checked: bool | None = None
    # The text holds a passage the original hid (a detected reason).
    holds_hidden_text: bool = False
    # A hidden passage arrived since a person last chose which ones agents read.
    hidden_new_since_review: bool = False
    # The person who last chose which hidden passages agents read; '' for nobody.
    hidden_reviewed_by: str = ""
    # The live document that replaces this one, as you may know of it; null when none
    # does.
    replaced_by: ReplacedByOut | None = None
    # Whether a legal hold preserves the document, and which ("H-7"); namespace admins
    # only, and on no read narrowed to an audience. Otherwise both ride whatever `fields`
    # names on a document a hold preserves.
    on_hold: bool | None = None
    hold_ids: list[str] | None = None

    # Deleted documents (`deleted_only`)

    # When it was deleted (UTC); null unless `deleted_only`.
    deleted_at: datetime | None = None
    # Why it was deleted: `person` (a person's knowledge.delete or bulk delete), `moved`
    # (knowledge.move took it to another namespace), `excluded` (its source's exclusion
    # list names it: a restored copy is retired again, so let it back in instead),
    # `source_retired` (its source is no longer active here), `store_retired` (its source
    # no longer lists it), `copy_expired` (its source's copies expired or lost access);
    # "" when nothing recorded says.
    deleted_reason: DeletedReason = ""
    # The source the reason names, for `excluded`, `source_retired`, `store_retired` and
    # `copy_expired`; "" otherwise.
    deleted_source: str = ""
    # The person who deleted it (or moved it, excluded it, or removed its source), from
    # the delete's audit row, for namespace writers; '' for other callers, for a sync's
    # own delete and when no row names it.
    deleted_by: str = ""
    # With `moved`: the namespace the move took it to, where it is restored or moved back
    # from, when the caller may read it; "" otherwise.
    moved_to: str = ""
    # Decisions the cascade retired for it (any age), in namespaces the caller may read.
    decisions_retired: int = 0
    # Of those, the ones a restore now brings back (retired less than 14 days ago, or not
    # retired yet); `decisions_restorable_until` is when the first of them stops being so.
    decisions_restorable: int = 0
    decisions_restorable_until: datetime | None = None
    # The memory ids of the decisions `decisions_restorable` counts, at most 50, so a
    # decision's Recently deleted row can offer to restore its document instead.
    decisions_restorable_ids: list[str] = Field(default_factory=list)
    # Its source's retention has passed for it: a restore makes it live again and the
    # source's next retention pass deletes it for good. False when no source retention
    # applies, or when the source's retention settings cannot be read (governance then
    # deletes nothing).
    past_retention: bool = False
    # That retention in days when `past_retention` is true; 0 otherwise.
    retention_days: int = 0
    # The document as its read receipt names it (a source's copy is listed at another
    # address than it is stored at); None names the listed address at revision 0. Not
    # served.
    _receipt: ReceiptedDocument | None = PrivateAttr(default=None)

    @model_serializer(mode="wrap")
    def _project(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # The lists set the hold fields once a row's projection is fixed, so a held
        # document's row keeps both here. A reader that named them would get a 422 from a
        # replica still on a build without them.
        keep = self._projection
        if keep is not None and self.on_hold:
            keep = keep | _LIST_HOLD_FIELDS
        return project(omit_none(handler(self), _LIST_HOLD_FIELDS), keep)


class DirectoryPrefix(BaseModel):
    """One next path segment of a folder listing."""

    # The namespace that holds the documents under it.
    namespace: str
    # The listed prefix plus the next segment, ending in "/": send it as `uri_prefix` to
    # list it.
    prefix: Annotated[str, CONTENT]
    # How many documents the request's filters keep under it, at any depth.
    documents: int


class KnowledgeListOutput(AudienceEcho):
    # Documents in the request's `order`: newest first by `ingested_at`, or with
    # `order: "recent"` by the date `since` compares; with `order: "stale_since"`, the
    # oldest open mark first, and documents whose marks all sort last after the others.
    # With `delimiter`: the documents directly under `uri_prefix`, in path order
    # (namespace, then address).
    rows: list[_KnowledgeListEntry]
    # With `delimiter`: each next path segment under `uri_prefix`, in path order; empty
    # otherwise.
    prefixes: list[DirectoryPrefix] = Field(default_factory=list)
    # Pass as `cursor` for the next page; None when this is the last page. A
    # `stale_since` page can hold fewer rows than `limit` while a cursor follows: a
    # marked document with no live row is left out.
    next_cursor: str | None = None
    # With `has_open_draft` or `my_drafts`: the drafts of the listed namespaces and
    # `uri_prefix`, open first, then the newest, at most 200; empty otherwise.
    drafts: list[DraftOut] = Field(default_factory=list)

    # Living documents

    # The check state of each repository the rows' marks and anchors name and, with
    # `stale`, of each one the namespaces' documents describe that you can read, or of
    # `repo`: answered with no rows too, so an empty list never reads as nothing stale.
    checked: list[CheckStateOut] = Field(default_factory=list)
    # With `mine`, when nothing listed is yours to act on: why; '' otherwise.
    mine_note: str = ""
    # The cursor that resumes after row i, which a reply cut to its budget names in its
    # continuation; None when the rows have none (the `stale_since` order, `delimiter`).
    _row_cursor: Callable[[int], str] | None = PrivateAttr(default=None)


class KnowledgeDeleteInput(PerItemInput, AudienceInput):
    """Soft-delete a document by source_uri: writes its tombstone.

    The tombstone retires the chunk versions older than it (a write committing beside
    the delete keeps its own). Searches stop returning it immediately; the row stays
    until an erasure, or a retention TTL an operator set under the ClickHouse authority,
    removes it.

    To erase a user's data, use the erasure plane — it cascades across
    external systems too.
    """

    org: str
    namespace: str
    # The document to soft-delete.
    source_uri: str
    # Delete only this live revision, the `revision` knowledge.get answered; a document
    # at another revision answers `outcome: conflict` with `current` and is kept. No value
    # names a live document at revision 0, which no write numbered. None (the default)
    # deletes whatever is live.
    expected_revision: int | None = Field(default=None, ge=0, le=REVISION_MAX)


class KnowledgeDeleteOutput(_DocumentChangeAnswer, AudienceEcho):
    # True when a live document was tombstoned, or leftover chunks of a deleted or never
    # committed source were retired.
    deleted: bool
    # The chunks the delete retired; 0 when it had none, or when a deleted source was
    # written again while the delete ran. For a live document,
    # those it held when the delete read it and, under the ClickHouse authority, those a
    # write that stamped an older version stored while the delete ran; with no document
    # row, those older than the orphan age; already deleted, those up to its tombstone.
    # A write that stamped a later version keeps its own chunks.
    chunks_tombstoned: int


class KnowledgeMoveInput(BaseModel):
    """Move documents to another namespace of the org: a collection, `@me` (an end user's
    own collection), or a namespace.

    Each keeps its chunks and their vectors, its original file, its tables, its title,
    description and tags, its author and its date, and takes the sharing of the place it
    goes to. Where it was, it is deleted, and `knowledge.restore` there answers `moved`: it is
    restored, or moved back, from the place it went to. Needs writer on both namespaces. A
    document with a label set, entries or any removal refuses the whole call (422
    `LABELLED_COPY_REFUSED`, naming each such document), and nothing moves. A document
    stored in the namespace's derived shadow answers `not_found`: the move reads only
    `namespace`."""

    org: str
    # Where the documents are.
    namespace: str
    # Where they go: a collection, `@me` (an end user's own collection) or a namespace of
    # the same org.
    to_namespace: str = Field(min_length=1, max_length=NAMESPACE_MAX_LEN)
    # The documents to move, by source, at most 50 a call; a source named twice moves once.
    source_uris: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1, max_length=50)


# Why a document did not move; "" once it moved.
MoveReason = Literal["", "not_found", "exists", "synced", "busy", "erased", "suppressed"]


class _KnowledgeMoveResult(BaseModel):
    source_uri: str
    moved: bool = False
    # Why it did not move: not_found, exists, synced, busy (call again shortly), erased or
    # suppressed; each is described in docs/features/knowledge.md#moving-documents.
    reason: MoveReason = ""
    # The id of the speaker suppression entry that kept this document out of the target
    # namespace; '' otherwise.
    suppression_entry: str = ""


class KnowledgeMoveOutput(BaseModel):
    # False when the caller cannot write to `to_namespace`: nothing moved.
    found: bool
    # Where the documents went (`@me` resolved to the end user's own collection).
    to_namespace: str = ""
    # One per distinct source asked for, in the order first asked.
    results: list[_KnowledgeMoveResult] = Field(default_factory=list)


class KnowledgeRestoreInput(BaseModel):
    """Undo a `knowledge.delete` or `knowledge.bulk_delete` of one document.

    The deleted revision and its chunks are live again; what an erasure retired never is."""

    org: str
    namespace: str
    # The deleted document to restore.
    source_uri: str
    # Precondition: restore only when the deleted document is at this revision (from
    # `knowledge.get` with `include_superseded=true`); None restores whatever was deleted.
    if_revision: int | None = None


class DecisionsNotRestored(BaseModel):
    """The retired decisions a document restore did not bring back, by why."""

    # A newer row or another writer's took the key, or a person deleted it since.
    replaced: int = 0
    # Retired more than 14 days ago.
    expired: int = 0


class KnowledgeRestoreOutput(BaseModel):
    # True when the document and its chunks were made live again.
    restored: bool
    # Why nothing was restored, "" when it was (the reasons: docs/features/knowledge.md).
    # `purged`: the document was deleted for good for privacy (`purge_cause`), so no copy
    # is left to restore. `moved`: a move took it to another namespace (`moved_to`), its one
    # restore point.
    reason: Literal[
        "",
        "not_found",
        "live",
        "revision_mismatch",
        "not_restorable",
        "expired",
        "purged",
        "moved",
    ] = ""
    # With reason `moved`: the namespace the document went to, where it is restored (from
    # that namespace's Recently deleted, when it was deleted there) or moved back from, when
    # the caller may read it; "" otherwise.
    moved_to: str = ""
    # With reason `purged`: what removed it: retention, store_deleted, rule,
    # channel_change, optout, erasure, credential_revoked, source_removed, rolling_expired
    # (the copy reached the end of its source's rolling window) or excluded_author; ""
    # otherwise.
    purge_cause: Literal[
        "",
        "retention",
        "store_deleted",
        "rule",
        "channel_change",
        "optout",
        "erasure",
        "credential_revoked",
        "source_removed",
        "rolling_expired",
        "excluded_author",
    ] = ""
    # With reason `purged`: when it was purged, or when it was removed while its purge is
    # still to run (UTC); null otherwise.
    purged_at: datetime | None = None
    # The id of the document the answer is about: the restored one, the live one, or the
    # deleted one left retired.
    doc_id: str = ""
    # That document's revision; None when no document was found.
    revision: int | None = None
    # Chunks searchable again after the restore.
    chunks_restored: int = 0
    # The stored original: `kept` (downloadable again), `gone` (the sweep had removed
    # it, so the restored document has none) or `none` (it never had one).
    original: Literal["kept", "gone", "none"] = "none"
    # Decisions mined from this document that the cascade had retired and this call
    # restored (at most 200; the lineage worker restores the rest within 15 minutes).
    # Counts only decisions in namespaces the caller may read.
    decisions_restored: int = 0
    # Retired decisions not restored: `replaced` (a newer row or another writer's took the
    # key, or a person deleted it since) and `expired` (retired more than 14 days ago).
    decisions_not_restored: DecisionsNotRestored = Field(default_factory=DecisionsNotRestored)


class KnowledgeUpdateMetadataInput(PerItemInput, AudienceInput):
    """Edit doc-level metadata (title, description, tags, automatic anchors, content checks,
    the documents it replaces), or confirm that a stale section still holds after its code
    changed (`confirm`). Leaves chunk embeddings and stored context alone unless
    reindex=True. To change content, use knowledge.upsert; to rename the URI, write the
    document at the new address with `replaces` naming the old one, then delete the old
    one: source_uri is the stable identifier the agent cites and isn't editable.
    """

    org: str
    namespace: str
    # The live document to edit; an unknown or deleted one is a 404.
    source_uri: str
    # None means "leave unchanged" (sparse update); empty string is an
    # explicit clear. The secret screen masks it and the description.
    title: Annotated[str | None, LEDGER_WITHHELD] = None
    # New description; None leaves it unchanged, empty string clears it.
    description: Annotated[str | None, LEDGER_WITHHELD] = None
    # New tag list, replacing the old one; None leaves it unchanged, `[]` clears it.
    tags: list[str] | None = Field(default=None, fail_fast=True)
    # Whether names this document writes as code become anchors where its repository and
    # namespace allow them; false turns them off for this document until set true again,
    # through every later write and sync. None leaves it unchanged.
    auto_anchors: bool | None = None
    # Set the documents this one replaces without changing its text (the forms and limit
    # of knowledge.upsert's `replaces`); None leaves them unchanged.
    replaces: list[ReplacesEntry] | None = Field(default=None, max_length=REPLACES_CEILING)
    # False keeps this document out of the content checks (near-duplicate sections, size
    # budgets) across writes, mirror passes and syncs; true puts it back; None leaves it.
    check: bool | None = None
    # When True, rewrite every chunk with the new title + description in its
    # context (re-embedded, re-scored by the lexical leg), routed through the upsert
    # flow for identical supersession semantics (same content, fresh chunks). It runs
    # also when the metadata is already current. A document ingested from a file is
    # refused (422): ingest it again instead.
    reindex: bool = False
    # Edit only this live revision, the `revision` knowledge.get answered; a document at
    # another revision answers `outcome: conflict` with `current` and is left as it is.
    # No value names a live document at revision 0, which no write numbered (an edit does
    # not number it). None (the default) edits whatever is live.
    expected_revision: int | None = Field(default=None, ge=0, le=REVISION_MAX)

    # --- living documents: confirm ---

    # Close the stale mark of each listed section after you read its change; each entry
    # names the commit you read. All or nothing: when the code changed again since one
    # entry's commit, nothing of the call is written.
    confirm: list[ConfirmIn] | None = Field(default=None, max_length=50)
    # Why the sections still hold; required from an agent when `confirm` is sent.
    note: str = Field(default="", max_length=500)
    # The client the person confirms through; over MCP the channel recorded is `mcp`.
    client_channel: ClientChannelIn = Field(default="http", json_schema_extra=MCP_HIDDEN)

    # --- hidden text ---

    # Hidden passages every reader is served, still labelled: passage hashes from
    # knowledge.get include_hidden's hidden_passages, or "all_current" for every passage
    # the document holds now; [] serves none again. A person only, never over MCP. None
    # leaves it.
    hidden_visible: Annotated[list[str], Field(fail_fast=True)] | Literal["all_current"] | None = (
        Field(default=None, json_schema_extra=MCP_HIDDEN)
    )

    # --- living documents: protection ---

    # True protects the document: an agent's change of it is refused until a person
    # removes the protection (false), which its setter or an admin of the namespace may
    # do. A person's call over HTTP only. None leaves it unchanged.
    protected: bool | None = Field(default=None, json_schema_extra=MCP_HIDDEN)


class KnowledgeUpdateMetadataOutput(_DocumentChangeAnswer, AudienceEcho):
    # True when the title, description, tags, automatic-anchor switch, content-check
    # switch, the documents it replaces, the hidden passages served or protection changed;
    # a reindex's rewrite shows in chunks_reindexed.
    updated: bool
    # Echo the post-update state so the client doesn't need to refetch.
    title: str = ""
    # The document's description after the call.
    description: Annotated[str, CONTENT] = ""
    # The document's tags after the call.
    tags: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # The document's automatic-anchor switch after the call.
    auto_anchors: bool = True
    # The document's content-check switch after the call: false keeps it out of the
    # content checks.
    check: bool = True
    # Count of chunks re-embedded when reindex=True; 0 otherwise.
    chunks_reindexed: int = 0
    # The document's own protection after the call, who protected it and when (UTC); a
    # protected prefix may still cover it (knowledge.get's `protected_prefix`).
    protected: bool = False
    protected_by: str = ""
    protected_at: datetime | None = None
    # One result per `confirm` entry, in the order sent. A confirm that closes a mark
    # answers `updated` and lists it in `marks_cleared`; when an entry's section's code
    # changed again since its commit, the outcome is `conflict` and nothing of the call
    # is stored. A confirm reads the open marks too, so a call whose anchoring did not
    # run lists in `marks_open` the marks as the confirm left them.
    confirm_results: list[ConfirmResultOut] = Field(default_factory=list)
    # On a confirm conflict: which section changed again and what to read before
    # confirming it; '' otherwise.
    note: Annotated[str, CONTENT] = ""
    # The hidden passages served after the call, when it set `hidden_visible`; else null.
    hidden_visible: list[str] | None = None


class KnowledgeBulkDeleteInput(BaseModel):
    """Soft-delete multiple documents by source_uri, in one commit.

    One tombstone per live document, each retiring its source's older chunk versions.
    Symmetric with knowledge.bulk_add. The per-doc result counts the live chunks each
    uri held when the delete read it and, under the ClickHouse authority, those a write
    that stamped an older version stored while the delete ran (for one with no document
    row, only those older than the orphan age; for one already deleted, only those up
    to its tombstone), 0 for one written again while the delete ran. A write that
    stamped a later version keeps its own chunks. A document under legal hold refuses
    the whole call (423 `LEGAL_HOLD`, `detail.held` naming every held address); nothing
    is deleted.
    """

    org: str
    namespace: str
    # The documents to soft-delete (1-500).
    source_uris: list[str] = Field(..., min_length=1, max_length=500)


class _KnowledgeBulkDeleteResult(BaseModel):
    source_uri: str
    # The chunks the delete retired, counted as `knowledge.delete`'s; 0 if written again
    # while the delete ran.
    chunks_tombstoned: int


class KnowledgeBulkDeleteOutput(BaseModel):
    # One result per input URI, in input order, with its tombstoned chunk count (0 if none).
    deleted: list[_KnowledgeBulkDeleteResult]
    # Sum of each source's count, a source named twice counted once (`deleted` repeats it).
    total_chunks_tombstoned: int


class KnowledgeReadsInput(ReplyResume):
    """How often agents opened each document over the last `days` (`knowledge.get`
    ledger rows; dashboard, assistant and bench traffic left out). Opened, not
    found — what a search returned is not recorded for knowledge."""

    org: str
    namespace: str
    # Look-back window in days (1-30).
    days: int = Field(7, ge=1, le=30)
    # empty = every document read in the window
    source_uris: list[str] = Field(default_factory=list, max_length=200)


class KnowledgeReadsOutput(BaseModel):
    # The look-back window the counts cover, in days, after clamping to 1-30.
    window_days: int
    # [{source_uri, reads, agents, last_read_at}], most read first
    reads: list[dict[str, Any]] = Field(default_factory=list)


class KnowledgeDedupListInput(PerItemInput, AudienceInput):
    """List cross-URI doc duplicates and (optionally) chunk-overlap
    clusters. ADMIN-only."""

    org: str
    namespace: str
    # At most this many clusters of each kind (1-200).
    limit: int = Field(default=50, ge=1, le=200)
    # Also return chunk-level clusters (identical chunks under different URIs).
    include_chunk_clusters: bool = False


class _KnowledgeDocCluster(BaseModel):
    content_sha256: str
    doc_count: int
    docs: Annotated[list[dict[str, object]], CONTENT] = Field(default_factory=list)


class _KnowledgeChunkCluster(BaseModel):
    content_sha256: str
    chunk_count: int
    uri_count: int
    samples: Annotated[list[dict[str, object]], CONTENT] = Field(default_factory=list)


class KnowledgeDedupListOutput(AudienceEcho):
    # Groups of documents under different URIs whose content hash is identical.
    doc_clusters: list[_KnowledgeDocCluster] = Field(default_factory=list)
    # Groups of identical chunks across URIs; empty unless `include_chunk_clusters`.
    chunk_clusters: list[_KnowledgeChunkCluster] = Field(default_factory=list)


class KnowledgeDedupResolveInput(BaseModel):
    """Resolve one document duplicate pair.

    Decisions:
      keep_canonical — soft-supersede the duplicate doc + its chunks.
      swap           — soft-supersede the canonical instead.

    `confirm_duplicate_uri` must equal `duplicate_uri` (defense).
    """

    org: str
    namespace: str
    # The document of the pair that `keep_canonical` keeps.
    canonical_uri: str
    # The document of the pair that `keep_canonical` supersedes.
    duplicate_uri: str
    # `keep_canonical` supersedes `duplicate_uri`; `swap` supersedes `canonical_uri`.
    decision: Literal["keep_canonical", "swap"]
    # Must equal `duplicate_uri`, or the call fails with 400 and nothing changes.
    confirm_duplicate_uri: str = Field(..., min_length=1, max_length=2048)


class KnowledgeDedupResolveOutput(BaseModel):
    # Echo of the input `canonical_uri`.
    canonical_uri: str
    # Echo of the input `duplicate_uri`.
    duplicate_uri: str
    # Echo of the input `decision`.
    decision: str
    # The URI that was soft-superseded.
    superseded_uri: str = ""


class KnowledgeMediaParticipant(ClosedModel):
    # Names and emails are never echoed in a refusal.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # A participant's display name.
    name: str = Field(min_length=1, max_length=MAX_NAME_CHARS)
    # The participant's email address; '' for none.
    email: str = Field(default="", max_length=MAX_EMAIL_CHARS)


class KnowledgeIngestTranscription(ClosedModel):
    # The language tag the speech is in (`en`, `pt-BR`), or `auto` to detect it.
    language: str = Field(
        default="auto", max_length=30, pattern=r"^(auto|[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3})$"
    )
    # Label speakers; unset follows whether the transcriber declares `speakers`.
    diarize: bool | None = None
    # Words the transcriber should prefer: names, product terms.
    vocabulary: list[Annotated[str, StringConstraints(min_length=1, max_length=MAX_TERM_CHARS)]] = (
        Field(default_factory=list, max_length=MAX_VOCABULARY)
    )
    # Who took part; fills the transcript's participants, never a speaker label. Validation
    # stops at the first invalid person, so a long list builds one error, not one a field.
    participants: list[KnowledgeMediaParticipant] = Field(
        default_factory=list, max_length=MAX_PARTICIPANTS, fail_fast=True
    )
    # An https link to the recording; a passcode in it is stripped.
    recording_link: str = Field(default="", max_length=MAX_LINK_CHARS)
    # When the recording started, ISO 8601 with an offset; dates the meeting.
    started_at: datetime | None = None


class KnowledgeIngestOptions(BaseModel):
    # The file's format when its name does not say (`markdown`, `html`, `text`, `sql`,
    # `toml`, `transcript`, `audio`, `video`, ...); it never overrides what the bytes are.
    format: str = ""
    # The text encoding when it is not UTF-8 and the file has no byte-order mark.
    encoding: str = ""
    # The SQL dialect (`clickhouse`, `postgres`, `mysql`, ...); empty detects it.
    sql_dialect: str = ""


class KnowledgeIngestInput(BaseModel):
    """Extract an uploaded file (the extractor service parses it, the server
    checks what it returns; the server converts a transcript upload, `.vtt` or
    `.transcript.json`, itself) and publish it as a document revision,
    asynchronously: the answer names the job, and `knowledge.ingest_status`
    follows it."""

    org: str
    namespace: str
    # The `upload_id` POST /v1/knowledge.upload returned for the file; '' with
    # `recheck_hidden`.
    upload_id: str = ""
    # The document's stable identifier in the namespace; a later ingest of the same
    # source_uri publishes its next revision. A new document is not stored at a
    # `catalog://` address, a catalogue card's.
    source_uri: str
    # Document title; empty takes the upload's file name, or for a `.transcript.json`
    # upload the file's own `title` when it has one. The secret screen masks it and the
    # description.
    title: Annotated[str, LEDGER_WITHHELD] = ""
    # Prepended with the title to each chunk before embedding.
    description: Annotated[str, LEDGER_WITHHELD] = ""
    # Labels stored on the document and every chunk.
    tags: list[str] = Field(default_factory=list, fail_fast=True)
    # Free-form JSON stored with the document and every chunk.
    metadata: dict[str, Any] = Field(default_factory=dict)
    # As `knowledge.add`'s: an https link to where the document came from, stored in
    # `metadata` as `source_link` and never fetched.
    source_link: str | None = Field(default=None, max_length=MAX_LINK_CHARS)
    # As `knowledge.add`'s: when the document's source last changed, ISO 8601 with an
    # offset, stored in UTC in `metadata` as `source_modified_at`.
    source_modified_at: str | None = Field(default=None, max_length=MAX_DATE_CHARS)
    # Publish only if the source's live revision is this one (0: no live document);
    # unset publishes over whatever is live.
    expected_revision: int | None = Field(default=None, ge=0)
    # Publish an extraction that lost part of the source (coverage incomplete),
    # marked `partial`; off fails it instead. An audio or video transcript is published
    # either way, `partial` when it lacks something (its coverage's `lost`).
    allow_partial: bool = False
    # Overrides for what the file cannot say about itself.
    options: KnowledgeIngestOptions = Field(default_factory=KnowledgeIngestOptions)
    # Speech-to-text options for an audio or video upload. On any other format they have
    # no effect and are named in ignored_args, which there means only that.
    transcription: KnowledgeIngestTranscription | None = None
    # The agent writing the document; an end-user token's signed agent takes its place.
    agent: str = Field(default="", max_length=128)
    # The session the document was written in. Empty = '-'.
    session_id: str = Field(default="", max_length=256)
    # `derived`, `external` or `imported` when the content is not the writer's own.
    source_class: str | None = None
    # Re-extract this live document from its stored original to check it for hidden text, in
    # place of an upload: nothing is published when the extracted text differs from the live
    # revision (the job fails `text_changed`). Writer role; for loom docs recheck-hidden.
    recheck_hidden: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)


class KnowledgeIngestOutput(BaseModel):
    # The job's id; `knowledge.ingest_status` and `knowledge.ingest_cancel` take it.
    ingestion_id: str
    # `pending` until a worker takes it; `failed` for an audio or video upload this
    # deployment does not transcribe: no transcriber takes it, or it is past the byte
    # bound (`knowledge.ingest_status` says why).
    state: str
    source_uri: str
    namespace: str = ""
    # Arguments sent that have no effect on this upload (`transcription` on a file that
    # is not audio or video).
    ignored_args: list[str] = Field(default_factory=list)


class KnowledgeIngestStatusInput(ReplyResume, PerItemInput, AudienceInput):
    """A knowledge.ingest job's state, stage, coverage, failure and published
    revision."""

    org: str
    namespace: str
    # The `ingestion_id` knowledge.ingest returned.
    ingestion_id: str


class KnowledgeIngestMediaStatus(BaseModel):
    # The media's length as the transcriber measured it, in seconds; null before the call.
    seconds: float | None = None
    # The transcriber that wrote the transcript; null before the call.
    transcribed_by: TranscribedByOut | None = None


class KnowledgeIngestStatusOutput(AudienceEcho):
    # False when no job of this id is in the namespace; every other field is then empty.
    found: bool
    # The job asked about.
    ingestion_id: str
    source_uri: str = ""
    # pending, processing, ready, partial, failed or cancelled.
    state: str = ""
    # Where a processing job is, or where it last ran: transcribe (audio and video),
    # parse, embed or publish; empty once it published.
    stage: str = ""
    # Runs of the job so far, a retry after a transient failure included.
    attempts: int = 0
    # Why it failed (`no_text`, `transcript_invalid`, `retries_exhausted`, `no_extractor`,
    # `too_long`, ...), `retrying` while it waits for its next attempt, why an audio or
    # video job waits (`over_quota`, `over_budget`, `extractor_busy`, ...), or
    # `turn_map_retrying` while a published transcript waits to write its turns; empty
    # otherwise.
    error_code: str = ""
    # The failure in words, for a person; empty when it did not fail.
    error_message: str = ""
    # The format the file was extracted as, empty before extraction.
    format: str = ""
    # What the extraction covered (unit, total, extracted, failed, lost).
    coverage: dict[str, Any] | None = None
    # The extractor's warnings about the file.
    warnings: list[str] = Field(default_factory=list)
    # Chunks published, 0 until the job publishes.
    chunks: int = 0
    # The revision the job published, 0 until it does.
    revision: int = 0
    # The revision the job requires to be live when it publishes; None for any.
    expected_revision: int | None = None
    # The uploaded file's name.
    filename: Annotated[str, CONTENT] = ""
    # Whether the document is searchable from this job: ready (published), pending
    # (not yet), failed (it will not be) or cancelled.
    retrieval: str = ""
    # Whether knowledge.ingest_cancel was called for the job.
    cancel_requested: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # An audio or video job's media: its length and transcriber, once transcribed.
    media: KnowledgeIngestMediaStatus | None = None
    # A pending job's next try, while it waits or after a transient failure.
    next_attempt_at: datetime | None = None


class KnowledgeIngestCancelInput(BaseModel):
    org: str
    namespace: str
    # The `ingestion_id` knowledge.ingest returned.
    ingestion_id: str


class KnowledgeIngestCancelOutput(BaseModel):
    # False when no job of this id is in the namespace.
    found: bool
    # The job's state after the call: `cancelled` for a job that had not started, its
    # running state when the worker will stop it, `pending` for a published transcript
    # still writing its turns, or the state it ended in.
    state: str = ""
    # True when this call stopped the job, or asked the worker to.
    cancelled: bool = False


class KnowledgeIngestRetryInput(BaseModel):
    """Run a failed knowledge.ingest job again from its stored upload, so no content is
    sent again. The job keeps its identity and its first writer's authorship; its
    attempts start over. Refused with 409 PRECONDITION_FAILED and a `reason`:
    `cancel_requested` for a cancelled job, `original_gone` once its upload is no longer
    stored, `superseded` when the document's text was written, or the document deleted,
    after the job was submitted. A namespace administrator's call."""

    org: str
    namespace: str
    # The `ingestion_id` knowledge.ingest returned.
    ingestion_id: str = Field(..., max_length=64)


class KnowledgeIngestRetryOutput(BaseModel):
    # False when no job of this id is in the namespace.
    found: bool
    # The job's state after the call: `pending` when this call queued it again, else the
    # state it is in (a pending or processing job runs already; ready, partial and
    # cancelled jobs are not run again).
    state: str = ""
    # True when this call queued the job again.
    retried: bool = False
    # When a pending job runs next; for a job held on a dependency, the hold's end.
    next_attempt_at: datetime | None = None


class KnowledgeFormatsInput(ReplyResume):
    """The document formats this deployment reads, as `knowledge.ingest` sends
    them to its extractors, and the upload's limits."""

    org: str
    namespace: str


class KnowledgeFormat(BaseModel):
    # The format's name, as `knowledge.ingest_status` and a document's `format` say it.
    format: str
    # The file name extensions that name it, without the dot.
    extensions: list[str] = Field(default_factory=list)
    # The media types that name it, when the file name does not.
    media_types: list[str] = Field(default_factory=list)
    # True when an extractor a file of this format can go to declares it, false when none
    # does (an ingest fails `format_unavailable`, or `no_extractor` for audio and video),
    # null while that service cannot be read.
    available: bool | None = None
    # Audio and video: the longest media this deployment transcribes, in seconds, the lower
    # of knowledge_stt_max_media_seconds and the transcriber's own bound; longer ends
    # too_long.
    max_media_seconds: int | None = None


class KnowledgeFormatsOutput(BaseModel):
    # Every format the server routes, sorted by name.
    formats: list[KnowledgeFormat] = Field(default_factory=list)
    # The largest file POST /v1/knowledge.upload stores, in bytes.
    max_upload_bytes: int = 0
    # Extensions the upload refuses by name (`doc`, `xls`, `ppt`).
    refused_extensions: list[str] = Field(default_factory=list)
    # The format of a file whose name and media type name none.
    default_format: str = ""


# ============================================================
# knowledge.dataset_get / knowledge.dataset_approve
# ============================================================


class DatasetColumnOut(BaseModel):
    # The column's name, from the table's header (a repeated one as `<name> (2)`).
    name: str
    # The type its values are held as: string, number, bool, date, datetime,
    # time or duration (seconds).
    type: str
    # What the extractor inferred: one of the types, or `mixed` when the values differ.
    inferred: str
    # False when every slot of its type was taken: its values are not stored.
    stored: bool


class DatasetClarificationOut(BaseModel):
    # mixed_types, generated_name, duplicate_name, header_like_data or past_capacity.
    code: str
    # The column it is about; empty when it is about the table.
    column: str
    # What was found, in words.
    detail: Annotated[str, CONTENT]


class DatasetRejectedOut(BaseModel):
    # The row's place among the table's rows, from 1.
    row: int
    # The column whose value did not fit.
    column: str
    # Why it did not fit its column's type.
    reason: Annotated[str, CONTENT]


class DatasetOut(BaseModel):
    # The dataset's id, the same in every revision of its source.
    dataset_id: str
    # The ingested source it was published from.
    source_uri: str
    # The sheet's name, or the CSV or Parquet file's.
    name: str
    # The XLSX sheet the table came from; empty for a CSV or Parquet file.
    sheet: Annotated[str, CONTENT] = ""
    # The source's first row the table came from: its header row (from 1), or for a
    # source whose names are no row of it (a Parquet file) its first row of data,
    # 0 when it has none.
    row_start: int = 0
    # The source's last row the table came from.
    row_end: int = 0
    # The source revision the dataset was published from.
    revision: int
    # The snapshot serving it; knowledge.dataset_approve names the one it approves.
    snapshot_id: str
    # inferred, needs_clarification or approved.
    schema_state: str
    # The columns in the table's order, each with the type its values are held as.
    columns: list[DatasetColumnOut]
    # What a person must answer before the schema is trusted; approving answers them.
    clarifications: list[DatasetClarificationOut] = Field(default_factory=list)
    # Rows stored.
    row_count: int
    # Rows left out because a value did not fit its column's type (a cell
    # error, a text in a number column).
    rejected_rows: int = 0
    # The first rejected rows, with why.
    rejected: list[DatasetRejectedOut] = Field(default_factory=list)
    # False when the extraction did not keep every value of the table: rows or
    # values past a budget, merges not spread, formulas saved without values.
    complete: bool = True
    # Who approved the schema (it carries to a later revision with the same
    # columns); empty until approved.
    approved_by: str = ""
    # When the schema was approved; None until approved.
    approved_at: datetime | None = None
    # When this revision's dataset was first written.
    created_at: datetime | None = None
    # The first `sample_rows` rows, each a map of column to value (a number
    # past 2^53 as text).
    rows: list[dict[str, Any]] = Field(default_factory=list)


class KnowledgeDatasetGetInput(ReplyResume, PerItemInput, AudienceInput):
    """The typed datasets an ingested file's tables became: their schemas,
    what needs a person's answer, the rows rejected and, on request, the first
    rows."""

    org: str
    namespace: str
    # The ingested source whose datasets are read.
    source_uri: str
    # One dataset of the source; empty for all of them.
    dataset_id: str = ""
    # Rows to return of each dataset, from its first (of the first 20 datasets).
    sample_rows: int = Field(default=0, ge=0, le=50)


class KnowledgeDatasetGetOutput(AudienceEcho):
    # False when the source has no live document; `datasets` is then empty.
    found: bool
    # The live document's revision.
    revision: int = 0
    # The live revision's datasets, in the order of the file's tables.
    datasets: list[DatasetOut] = Field(default_factory=list)


class KnowledgeDatasetApproveInput(PerItemInput, AudienceInput):
    """Approve a dataset's schema, retyping the columns named: its rows are
    typed again from the stored extraction under a new snapshot. A later
    revision of the source with the same columns keeps the approval."""

    org: str
    namespace: str
    # The ingested source whose dataset is approved.
    source_uri: str
    # The dataset to approve, as knowledge.dataset_get names it.
    dataset_id: str = Field(min_length=1)
    # The snapshot the caller reviewed (knowledge.dataset_get); refused once another serves.
    snapshot_id: str
    # Column name to the type it is held as; the columns not named keep theirs.
    columns: dict[str, DatasetType] = Field(default_factory=dict, max_length=1024, fail_fast=True)


class KnowledgeDatasetApproveOutput(AudienceEcho):
    # False when the source or the dataset is not live; a later revision, or
    # another approval that retyped the dataset, since the read is 409
    # PRECONDITION_FAILED (read it again).
    found: bool
    # The dataset as approved; None when not found.
    dataset: DatasetOut | None = None
    # True when a retyped column made a new snapshot.
    retyped: bool = False
