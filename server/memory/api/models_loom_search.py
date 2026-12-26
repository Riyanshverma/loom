"""search.query — one question over memory, profile, knowledge, conversations and
authorized tracker records. A scoped defect report gets a duplicate verdict.

The same fan-out the MCP `loom_search` tool answers with (the op's tool name
is `loom_search`; MCP serves it through a synthetic descriptor that keeps its
hand-written schema and renders a text summary and a lean result). Over HTTP
and the SDKs the op returns the assembled sections as they are.
"""

from __future__ import annotations

import operator
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, ClassVar, Literal, get_args

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    field_validator,
    model_serializer,
    with_config,
)
from typing_extensions import TypedDict

from server.core.content_tag import CONTENT
from server.core.evidence import MatchedBy
from server.core.ifc import UNKNOWN
from server.core.read_envelope import (
    Applied,
    AudienceEcho,
    AudienceInput,
    Coverage,
    CoverageView,
    Cut,
    Envelope,
    NextCall,
    without_unset_envelope,
)
from server.core.tag_sql import BlankFreeTags
from server.knowledge.api.models_conversations import _ConversationHit
from server.knowledge.api.models_discussion import DiscussionHit
from server.knowledge.api.models_docset import (
    EXCLUDE_WIRE_MAX,
    FIELDS_MAX,
    SOURCE_FILTER_WIRE_MAX,
    TABLE_KEYS,
    URI_PREFIXES_MAX,
    DateBasis,
    FieldName,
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
from server.knowledge.api.models_knowledge import NamedNamespaces, _SearchHit
from server.knowledge.api.models_legal_holds import omit_none
from server.knowledge.api.models_links import (
    ExpandRequest,
    LinkedItem,
    LinkedTo,
    NodeCut,
    NotLinked,
)
from server.knowledge.api.models_live_search import LiveSourceRef
from server.knowledge.domain.catalog_card import CardState, IndexCardType
from server.knowledge.domain.documents import SEARCH_TOP_K_WIRE_MAX
from server.knowledge.domain.lifecycle import LifecycleOption
from server.live.domain import cards
from server.live.domain.model import LegResult, ProbeState
from server.memory.api.models_common import HoldsPrivateNotes
from server.memory.api.models_facts import TypeName
from server.memory.api.models_search import (
    SEARCH_BODY_BUDGET_MAX,
    SEARCH_BODY_BUDGET_MIN,
    TypeCheck,
    _MemorySearchHit,
)
from server.memory.domain.quote_turns import LinkKind
from server.memory.domain.rerank_names import RerankName
from server.memory.domain.search_types import RecentNote
from server.memory.domain.use_guidance import UseGuidance
from server.operations.arguments import PerItemInput
from server.operations.base import MCP_HIDDEN
from server.operations.read_projection import wire_names
from server.operations.reply_shape import ReplyChars

# The corpora `search.query` searches; the live sources are asked for by `live`.
# `catalog` is searched on a first page alone.
SectionName = Literal["memory", "knowledge", "profile", "conversations", "tracker", "catalog"]
# What each memory hit of `search.query` carries, when the call names it.
BodiesMode = Literal["full", "excerpt", "none", "unit"]
BODIES: tuple[str, ...] = get_args(BodiesMode)


class SearchInput(ReplyChars, PerItemInput, AudienceInput):
    """Search every plane of the caller's Loom content in one call.

    Knowledge hits under the similarity floor are counted in
    `coverage.trimmed.below_floor`; send `min_similarity: 0` to serve them.

    `namespace` is the namespace the search addresses (and is authorized
    against); `namespace_scope="all_mine"` also reads the caller's own
    memory-kind namespaces, see
    docs/concepts/identities-and-namespaces.md#reading-several-namespaces. `page` is the
    handle of an earlier answer's `cut.next` or `memory.cut.next`."""

    org: str
    namespace: str
    agent: str = "-"
    # The question, searched in every plane at once. Leave empty to list items matching
    # the filters newest first (`order`).
    query: str
    # Keep only hits whose text holds this exact string, in any case (1-200 characters):
    # an error code, an id, a quoted line. The knowledge section filters by it, and the
    # conversation section lists the past-session turns holding it, newest first; memory,
    # profile, tracker and live sources are skipped (`coverage.legs[].reason`
    # `filtered_out`). Unset or blank = no such filter.
    contains: LiteralText = None
    contains_whole: WholeIdentifier = False
    # all: keep only knowledge chunks whose text or context holds every word of the query;
    # the other sections are skipped. Default any.
    match: Literal["any", "all"] = "any"
    # Keep only documents whose address starts with one of these prefixes (at most 8);
    # the other sections are skipped. Empty = no such filter.
    uri_prefix: list[str] = Field(
        default_factory=list, max_length=URI_PREFIXES_MAX, json_schema_extra=MCP_HIDDEN
    )
    # auto: identifier-shaped words of the query (ids, symbols, file names, quoted text)
    # also run as whole-identifier passes over the documents, and their hits rank first;
    # off: no such passes. Default auto.
    literal: LiteralPass = Field(default="auto", json_schema_extra=MCP_HIDDEN)
    # Knowledge hits under this similarity are left out and counted in
    # `coverage.trimmed.below_floor`; 0 turns the floor off. A literal match is never left
    # out, nor under `literal: "auto"` a match by words or by key. Unset = the
    # deployment's floor.
    min_similarity: float | None = Field(default=None, ge=0.0, le=1.0, json_schema_extra=MCP_HIDDEN)
    # At most this many hits per section (1 to `search_top_k_max`, 100 by default);
    # conversations cap it at 200, tracker search at 50, duplicate checks at 10.
    top_k: int = Field(default=5, ge=1, le=SEARCH_TOP_K_WIRE_MAX)
    # Tag filter for the memory and knowledge legs, any one of these (every one under
    # `tags_every`); profile, conversations and tracker search ignore it.
    tags: BlankFreeTags = Field(default_factory=list, fail_fast=True)
    # Require every one of `tags` instead of any one, in the memory and knowledge legs;
    # default off.
    tags_every: bool = False
    # Leave out memory rows and documents carrying any one of these tags, as written (at
    # most 64, default none); profile, conversations and tracker search ignore it, and
    # live sources are not searched with it.
    exclude_tags: BlankFreeTags = Field(default_factory=list, max_length=64)
    # The first page's memory rows whose `kind:<name>` tag names one of these come first,
    # around the rows that keep their places (the home fact that leads, rows placed by
    # something other than rank), each group in rank order; empty = rank order.
    kinds_first: list[str] = Field(default_factory=list, max_length=16)
    # Memory, knowledge, profile and conversation scope: `this` reads the addressed
    # namespace (for knowledge, a collection and the collections inside it the caller
    # reads), `all_mine` adds readable memory-kind namespaces; unset is `all_mine`, or
    # `this` with a time field. Tracker search independently reads authorized tracker
    # namespaces. Ignored when `namespaces` names the set.
    namespace_scope: Literal["this", "all_mine"] | None = None
    # Search only these namespaces (at most 100; `@me` is the end user's personal
    # collection), in every section, instead of `namespace_scope`'s; the addressed
    # namespace only when listed. A name the caller cannot read, or that does not exist,
    # is left out and counted in `namespaces_unread_count`, never named or refused. Not
    # with `known_as_of` or `as_of`. Empty = `namespace_scope` decides.
    namespaces: NamedNamespaces = Field(default_factory=list, json_schema_extra=MCP_HIDDEN)
    # ISO time: answer from what was recorded by then, memory and the documents of the
    # addressed namespace; profile, conversations, tracker and live sources are skipped
    # (`coverage.legs[].reason` `not_at_record_time`).
    known_as_of: datetime | None = None
    # ISO date: answer about what held on that date, from memory alone: documents have no
    # such date.
    as_of: datetime | None = None
    # Keep only memory rows and documents dated at or after this time, ISO 8601 with an
    # offset: a row's valid_at (a meeting decision's said time), a document's date by
    # `date`, else the write time. Profile, conversations and tracker ignore it; live
    # sources are not searched with it. Unset = no bound.
    since: AwareDatetime | None = None
    # Keep only memory rows and documents dated at or before this time, by the date `since`
    # compares; one earlier than `since` is refused (DATE_RANGE_EMPTY). Unset = no bound.
    until: AwareDatetime | None = None
    # The date `since` and `until` compare: unset, each document's own (a recording copy's
    # meeting start, every other document's last change); modified, the source's last
    # change, else the write time; created, when the document was created at its source (a
    # document with no creation time is left out and counted in
    # `coverage.trimmed.no_created_at`).
    date: DateBasis | None = None
    # Keep only documents from these sources, by name, their mirrored copies included;
    # memory, profile, conversations and tracker are skipped (`filtered_out`). A name the
    # caller cannot read is refused (`unknown_source`). At most `search_sources_max`
    # names. Empty = every source.
    sources: list[SourceName] = Field(default_factory=list, max_length=SOURCE_FILTER_WIRE_MAX)
    # Keep only documents from sources of these kinds (a source's `kind`), or the chunks
    # that hold a term of the query as a key (`<kind>:<term>`) of a key kind a source's
    # extractor declares; with `sources`, both must hold. A key kind needs a term
    # (`key_kind_needs_query`). At most `search_sources_max` kinds. Empty = every kind.
    kinds: list[SourceKind] = Field(default_factory=list, max_length=SOURCE_FILTER_WIRE_MAX)
    # Keep only documents with a visible link to the item at `address`, of `relations`
    # (unset: any), `direction` read from the address's side (default both); memory,
    # profile, conversations, tracker, the catalogue and live sources are skipped
    # (`filtered_out`). A link counts only when the caller reads the item that asserts it
    # and both its ends. Unset = no such filter.
    linked_to: LinkedTo | None = None
    # Keep only documents with no visible link of `relations`, `direction` read from the
    # document's side; the other sections are skipped as for `linked_to`. Unset = no such
    # filter.
    not_linked: NotLinked | None = None
    # relevance: best first. recent: newest first by last change; the knowledge section
    # reads by words in date order with no reranker and pages past `top_k` by its
    # `cut.next`, conversations list newest first, and memory, profile and tracker are
    # skipped (`order_recent`). Unset: relevance when the query holds a word; with none,
    # recent when `contains` or a filter (`sources`, `kinds`, `uri_prefix`, `tags`,
    # `since`, `until`, `facets`, `linked_to`, `not_linked`) is sent, else refused
    # (ORDER_RECENT_NEEDS_A_WORD).
    order: Literal["relevance", "recent"] | None = None
    # Named `memory.search` preset for the memory leg (`fast`, `balanced`, `quality`, ...);
    # empty = the server's defaults.
    recipe: Literal["", "fast", "balanced", "quality", "verbatim", "code", "temporal", "graph"] = ""
    # What each hit carries; unset serves each section's stored unit, a memory hit's
    # write-time clip (a `kind:summary` row its head, `next` reads the rest) and a
    # document's matched passage, whatever the namespace's retrieval defaults set.
    # `excerpt` (the first `memory_search_excerpt_chars` of a memory hit; a decision or a
    # constraint as stored), `full` (the stored clip), `none` (keys and scores only) or
    # `unit` (whole memory values within `body_budget_tokens`).
    bodies: BodiesMode | None = None
    # Tokens `bodies: "unit"` spends on whole memory values, 200 to 32,000; unset spends
    # memory.search's 4,000. A shared row past it keeps its clip and names this search with
    # a larger budget where one serves it whole within the reply.
    body_budget_tokens: int | None = Field(
        default=None,
        ge=SEARCH_BODY_BUDGET_MIN,
        le=SEARCH_BODY_BUDGET_MAX,
        json_schema_extra=MCP_HIDDEN,
    )
    # Every section unwithheld, and the ranking terms of each memory hit.
    explain: bool = False
    # Search the asker's connected sources and the search operations of the live sources
    # of the namespaces read, storing only the connected-source hits a reply budget cuts,
    # as a short-lived live handle that `cut.next_live` pages; off by default. Not run with
    # tags, `exclude_tags`, `since`, `until`, `reviewed_only` or a page.
    live: StrictBool = False
    # Milliseconds the live sources may take, default `knowledge_live_search_timeout_s`,
    # clamped to `knowledge_live_search_timeout_max_s` and named in `applied` when clamped.
    live_deadline_ms: StrictInt | None = Field(default=None, ge=1, le=600_000)
    # Keep only memory rows that a person other than their writer attested at their current
    # content. Only the memory section answers; `knowledge`, `profile` and `conversations`
    # answer `{"results": [], "skipped": "reviewed_only"}`, and the tracker section and live
    # sources are not run. Send it on every page call. Not combinable with `bodies: "unit"`
    # or a time field.
    reviewed_only: bool = False
    # Memories naming an entity of this type or a subtype, by its name or an alias; other
    # sections skipped. Only the memory section answers, its `type_check` naming the
    # namespaces it was checked on ranked hits in or not searched; `knowledge`, `profile`
    # and `conversations` answer `{"results": [], "skipped": "entity_type"}` (or
    # "reviewed_only" beside it), and the tracker section and live sources are not run.
    # Not combinable with a time field.
    entity_type: TypeName | None = None
    include_scoped: bool = Field(
        default=False,
        description=(
            "True also returns memories kept for one session, branch or person, each "
            "labelled; pass true when the user refers to this task, session or branch; "
            "default false leaves them out."
        ),
    )
    # Also serve the memory rows a later write replaced, each with `status: superseded` and,
    # in a search with no time field, the key that replaced it (`superseded_by`) and when
    # (`superseded_at`): what was used before, or why it changed.
    # A value its own writer rewrote under the same key leaves no such row: `memory.history`
    # reads it. Default false.
    include_superseded: bool = False
    # A page handle from an earlier answer, to read the hits it left out: the `page` of a
    # cut reply's `cut.next`, or of the memory section's `cut.next`, which reads the memory
    # leg's next page, or of the knowledge section's `cut.next`, which reads the next
    # documents of a search ordered by date. A cut reply's page runs no search: each hit
    # is read again under the caller's current access, in its first place, and one that
    # changed or that the caller may no longer read is counted in
    # `coverage.withheld.changed_since_page`; a page of a search ordered by date then reads
    # the documents after the last one listed. One unknown,
    # expired (after `search_page_ttl_s`) or parked for another caller answers no hits with
    # `abstain_code: "page_expired"`: run the search again. Empty = the first page.
    page: str = Field(default="", max_length=120)
    # List every cited turn of a meeting or chat knowledge hit, up to 20; default false.
    include_turns: bool = False
    # The corpora to search, each named once; unset searches every one. A corpus left
    # out is not searched, its section answers `{"results": [], "skipped": "sections"}`
    # (the tracker's and the catalogue's are absent) and coverage does not list it. On a
    # later page `catalog` holds only the card hits the first page's cut parked.
    sections: list[SectionName] | None = Field(default=None, min_length=1, max_length=8)
    # How much the coverage block lists: `summary` keeps it within 1,000 characters,
    # `full` lists every leg, source and namespace; default `summary`.
    coverage: CoverageView = "summary"
    # Cut each knowledge hit's text to at most this many characters (40 to 4,000) around
    # the `contains` match, else the part holding the most query words, else its head; a
    # cut hit carries `snippet_truncated` and a `next` that reads the whole passage. Other
    # sections' hits are not cut. Unset = the whole passage.
    snippet_chars: SnippetChars = None
    # How many top per-item knowledge hits to recheck live at the source (0 to 50, capped
    # by knowledge_search_recheck_max_items); default 0.
    recheck_permissions: RecheckPermissions = 0
    # Only these hit fields, by name, in every section; each hit also keeps what
    # addresses it (a document's `source_uri`, a memory's `memory_key`), its `namespace`,
    # `ref`, `next`, `source_class` and `audience_label`, and a knowledge hit the rest of
    # its label (`machine_authored`, `_meta`). An unknown name is refused (reason
    # `unknown_field`). Unset = every field but a knowledge hit's `facets`, which are read
    # only when named.
    fields: list[FieldName] | None = Field(default=None, max_length=FIELDS_MAX)
    # table: each section's `results` as `columns`, `rows` (one array per hit, null where
    # a hit lacks the field) and `constants` (the columns equal on every hit). Default
    # objects: one object per hit.
    format: ReplyFormat = "objects"
    # How knowledge hits of archived sources and namespaces rank, as on knowledge.search:
    # `include` (the default) keeps their rank, `down_rank` multiplies their score by the
    # namespace's factor, `exclude_archived` leaves them out and counts them in coverage.
    lifecycle: LifecycleOption = Field(default="include", json_schema_extra=MCP_HIDDEN)
    # Refs not to serve again, such as those of an earlier answer: a document hit's, a
    # catalogue card hit's or a conversation turn's `ref`, a memory key, or the
    # `catalog://` address a catalogue hit's `next` reads. A knowledge hit one of whose
    # `alternates` is excluded is left out too. At most `search_exclude_max`. Empty = none.
    exclude: list[SeenRef] = Field(
        default_factory=list,
        max_length=EXCLUDE_WIRE_MAX,
        fail_fast=True,
        json_schema_extra=MCP_HIDDEN,
    )
    # Fold copies of one passage (the same text, the same link at its source at the same
    # chunk, or a document another hit's document replaces) into one knowledge hit that
    # lists the others in `alternates`; default true.
    dedupe: bool = Field(default=True, json_schema_extra=MCP_HIDDEN)
    # Keep at most one knowledge hit per document, its best-ranked passage, whose
    # `siblings_folded` counts the chunks of the others too; default false.
    collapse_documents: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Bounded ranking preferences of the knowledge hits ranked by relevance: recent (a newer
    # passage ranks higher, by a decay on its age; never a filter), current (a passage of a
    # document neither replaced nor archived), authoritative (a passage ranks higher by its
    # source's grade: most for primary, less for authoritative and corroborating, not at
    # all unrated). Not applied to an order by date. Empty = none.
    prefer: list[Preference] = Field(
        default_factory=list, max_length=3, json_schema_extra=MCP_HIDDEN
    )
    # on: also rank knowledge hits by a model's hypothetical answer to the query, when the
    # deployment allows it (`search_rewrite_enabled`); served off otherwise, and named in
    # `applied`. Default off.
    rewrite: Rewrite = Field(default="off", json_schema_extra=MCP_HIDDEN)
    # The knowledge section's mode. hybrid: the vector leg, the BM25 lexical leg and the
    # exact-key leg fused by reciprocal rank; semantic: vector only; lexical: BM25 only.
    # When sent, the memory section ranks lexical or semantic alike, and the conversation
    # section takes it unless the call asks for exact text. Default hybrid.
    search_mode: Literal["hybrid", "semantic", "lexical"] = Field(
        default="hybrid", json_schema_extra=MCP_HIDDEN
    )
    # Weight of the knowledge section's lexical leg in hybrid fusion, 0 to 1; default 1.
    lexical_weight: float = Field(default=1.0, ge=0.0, le=1.0, json_schema_extra=MCP_HIDDEN)
    # Also return, per knowledge hit, the two-sentence window of the chunk nearest the
    # query as `span`; default false.
    narrow_spans: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Keep one knowledge hit per (document, section), the best-ranked chunk, which counts
    # the others it folded; false returns raw chunks. Default true.
    collapse_sections: bool = Field(default=True, json_schema_extra=MCP_HIDDEN)
    # Only documents written in one of these sessions; the other sections are skipped
    # (`filtered_out`). Not with `as_of`. Empty = every session.
    session_ids: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=64, json_schema_extra=MCP_HIDDEN
    )
    # Only chunks of documents that store one of these classes, e.g. ["asserted"], and
    # the other sections are skipped (`filtered_out`); a document that stores no class
    # matches none, though its hits name `imported`. Not with `as_of`. Empty = every
    # class.
    source_classes: list[str] = Field(
        default_factory=list, max_length=8, examples=[["asserted"]], json_schema_extra=MCP_HIDDEN
    )
    # Only documents in these formats (`sql`, `markdown`, ..., or '' for a document with
    # none); the other sections are skipped (`filtered_out`). Not with `as_of`. Empty =
    # every format.
    formats: list[Annotated[str, Field(max_length=32)]] = Field(
        default_factory=list, max_length=16, json_schema_extra=MCP_HIDDEN
    )
    # Only document chunks of these block types (`heading`, `paragraph`, `code`, ...); the
    # other sections are skipped (`filtered_out`). Not with `as_of`. Empty = every type.
    block_types: list[Annotated[str, Field(min_length=1, max_length=32)]] = Field(
        default_factory=list, max_length=16, json_schema_extra=MCP_HIDDEN
    )
    # Rank the documents by the exact scan of every namespace, whatever its vector search
    # method: slower, highest recall; coverage names it `requested`. Default false.
    brute_force: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # Reranker for the knowledge section's fused head: "" = the deployment default
    # (LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT), "none" = off, "builtin:openai[:<model>]",
    # "builtin:cohere[:<model>]", "builtin:local[:<alias>]" or an endpoint name in
    # LOOM_RERANK_ENDPOINTS_JSON (no URL). A skip is named in the knowledge leg's
    # `coverage.legs[].rerank`.
    rerank: RerankName = Field(default="", examples=["none"], json_schema_extra=MCP_HIDDEN)
    # What to add to each knowledge hit once the answer is ranked, which moves none:
    # `links` adds the links of its document you may read under `linked`. Refused with a
    # time field; unset adds nothing.
    expand: ExpandRequest | None = None
    # Facet conditions, as on knowledge.search: only the knowledge section reads them,
    # every other section answers `skipped: "filtered_out"`. Refused with a time field, and
    # one on a field whose class your access does not include with 403
    # `field_class_not_granted`, naming it in `field`.
    facets: FacetFilters | None = Field(default=None, description=FACETS_DESCRIPTION)
    # Facet fields to count over every readable knowledge item that passes the filters,
    # answered under the top-level `facet_counts`; as on knowledge.search.
    facet_counts: list[FacetField] | None = Field(
        default=None,
        min_length=1,
        max_length=FACET_COUNT_FIELDS_WIRE,
        fail_fast=True,
        description=FACET_COUNTS_DESCRIPTION,
    )
    facet_values: int | None = Field(
        default=None, ge=1, json_schema_extra=MCP_HIDDEN, description=FACET_VALUES_DESCRIPTION
    )

    # The options knowledge.search does not take, each with why, and those both take that
    # this op reads otherwise, each with how; the op reference lists both and
    # `tests/unit/test_search_option_parity.py` keeps them whole. Not fields.
    parity_exceptions: ClassVar[Mapping[str, str]] = {
        "agent": "The reading agent of the memory section.",
        "as_of": "A memory validity time, which documents have none of.",
        "bodies": "What each memory hit carries.",
        "body_budget_tokens": "Tokens of whole memory values under bodies unit.",
        "explain": (
            "Shows why each memory hit ranked and every section a leading answer holds back; "
            "knowledge.search has neither."
        ),
        "include_scoped": "A memory option: rows kept for one session, branch or person.",
        "include_superseded": "A memory option: rows a later write replaced.",
        "kinds_first": "A memory option: rows of these kinds first.",
        "live": "Asks the connected sources; knowledge.search reads stored documents.",
        "live_deadline_ms": "Bounds the connected sources that live asks.",
        "min_similarity": (
            "The similarity floor of the knowledge section, which knowledge.search does not apply."
        ),
        "recipe": "A memory search preset.",
        "reviewed_only": "A memory filter: rows a person other than their writer attested.",
        "entity_type": "A memory filter: rows naming an entity of this type.",
        "sections": "Picks the corpora; knowledge.search reads documents alone.",
    }
    parity_differences: ClassVar[Mapping[str, str]] = {
        "namespaces": (
            "A name the caller cannot read, or that does not exist, is left out and counted "
            "in namespaces_unread_count, where knowledge.search refuses the call."
        ),
        "namespace_scope": (
            "Unset reads all_mine, or this with a time field; knowledge.search defaults to "
            "all_mine."
        ),
        "query": (
            "A query with no word lists newest first under a filter; knowledge.search keeps "
            "relevance order unless order is recent."
        ),
        "order": (
            "Unset follows the query, relevance with a word and recent without; "
            "knowledge.search defaults to relevance."
        ),
        "dedupe": "Copies of one passage fold by default; knowledge.search folds none by default.",
        "fields": (
            "Takes the hit fields of every section, such as memory_key, where knowledge.search "
            "refuses a name its document and live hits lack."
        ),
        "format": (
            "A table renders the hits of every section; knowledge.search renders its "
            "document and live hits."
        ),
        "literal": (
            "Defaults to auto, which also runs whole-identifier passes over the documents; "
            "knowledge.search defaults to off."
        ),
    }

    @field_validator("contains")
    @classmethod
    def _blank_contains_is_none(cls, v: str | None) -> str | None:
        return v if v is None or v.strip() else None

    @field_validator("uri_prefix")
    @classmethod
    def _clean_prefixes(cls, v: list[str]) -> list[str]:
        return clean_uri_prefixes(v)

    @field_validator("source_classes")
    @classmethod
    def _known_classes(cls, v: list[str]) -> list[str]:
        return known_source_classes(v)

    @field_validator("sections")
    @classmethod
    def _each_section_once(cls, v: list[SectionName] | None) -> list[SectionName] | None:
        return list(dict.fromkeys(v)) if v is not None else None


# A filter only memory rows carry: under one the memory section alone answers, and every
# other section reports itself skipped, naming it.
MemoryFilter = Literal["reviewed_only", "entity_type"]


def memory_filter(input: SearchInput) -> MemoryFilter | None:
    """The filter `input` sends that only memory rows carry, `reviewed_only` first when
    both are sent; None for neither."""
    if input.reviewed_only:
        return "reviewed_only"
    return "entity_type" if input.entity_type is not None else None


class LiveSearchHit(BaseModel):
    """One ephemeral result from the asker's connected source."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=1024)
    title: str = Field(max_length=1024)
    url: str = Field(min_length=1, max_length=4096)
    provider: Literal["gdrive", "notion", "linear"]
    content: str = Field(default="", max_length=200)
    live: Literal[True] = True
    # Read live from an upstream: its title and text are fenced wherever a model reads them
    # (`prompt_fence.fence_untrusted`).
    source_class: Literal["external"] = "external"
    # The connected source the hit came from: the namespace it is registered in and its
    # name there; null from a build that does not state it.
    source: LiveSourceRef | None = None
    # Read through the asker's own connected account, so only the asker may see it.
    audience_label: Literal["personal"] = "personal"


class LiveRowHit(BaseModel):
    """One row a live source's search operation answered."""

    model_config = ConfigDict(extra="forbid")

    # The operation that answered it, `<namespace>/<live source>/<operation>`.
    op: str
    namespace: str
    # The live source's name.
    source: str
    # The row's `id`, `title` and `url` columns; the URL is always http or https.
    id: str = Field(min_length=1, max_length=cards.HIT_ID_MAX)
    title: str = Field(max_length=cards.HIT_TITLE_MAX)
    url: str = Field(min_length=1, max_length=cards.HIT_URL_MAX)
    # The row's `content` column, cut to 200 characters; empty without one or under
    # `bodies: "none"`.
    content: str = Field(default="", max_length=cards.HIT_EXCERPT_MAX)
    live: Literal[True] = True
    # Read live from an upstream: its title and text are fenced wherever a model reads them
    # (`prompt_fence.fence_untrusted`).
    source_class: Literal["external"] = "external"


class LiveSearchResults(BaseModel):
    """Connected-source hits and live-source rows; a cut's dropped hits stay in its live handle."""

    model_config = ConfigDict(extra="forbid")

    live: Literal[True] = True
    results: list[LiveSearchHit] = Field(default_factory=list)
    # Hits of the live sources' search operations, after the connected-source hits; at
    # most `top_k` and `knowledge_live_search_max_hits`. Absent when none answered.
    # `fields` and `format` shape `results` only: these stay whole objects.
    op_results: list[LiveRowHit] = Field(default_factory=list)
    # With `format: "table"`, in place of `results` when it holds a hit: the fields of
    # each row of `rows`, `rows` (one array per hit) and `constants` (the columns equal
    # on every hit). Absent otherwise.
    columns: list[str] | None = None
    rows: Annotated[list[list[Any]] | None, CONTENT] = None
    constants: Annotated[dict[str, Any] | None, CONTENT] = None

    @model_serializer(mode="wrap")
    def _drop_absent(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # The table keys are set by the transport, for a table.
        data = omit_none(handler(self), TABLE_KEYS)
        if not data.get("op_results"):
            data.pop("op_results", None)
        return data


def _preserve_section_order(value: Any, handler: ValidatorFunctionWrapHandler) -> dict[str, Any]:
    parsed: dict[str, Any] = handler(value)
    # Match the assembled response's wire order after validating newly typed fields.
    return {key: parsed[key] for key in value if key in parsed}


# The characters of a quoted document's title a search hit serves.
SOURCE_TITLE_CHARS = 200


class DecisionQuoteHit(BaseModel):
    """Where a mined decision's outcome quote was said, without the quoted words."""

    # The quoted document's title: the meeting, thread, ticket or page, cut at
    # SOURCE_TITLE_CHARS characters.
    source_title: Annotated[str, CONTENT] = ""
    # Who said the quoted words, as the transcript or chat labels them; '' when unknown.
    speaker: Annotated[str, CONTENT] = ""
    # When the quoted turn was said, ISO 8601 UTC; null when unknown.
    said_at: datetime | None = None
    # Milliseconds from the start of the turn's recording file to the turn; null for chat.
    offset_start_ms: int | None = None
    # The recording file the turn is in, from 1; 0 for chat and a quote with no turn.
    recording_file: int = 0
    # Where the quote starts, for people: "12:34 into the recording"; '' with no offset.
    offset_text: str = ""
    # Where the quote can be opened: the recording, the transcript or the chat message;
    # '' when none is known.
    link: str = ""
    # What `link` opens: recording, transcript or chat; '' with no link.
    link_kind: LinkKind = ""
    # The read of the quoted document, whole.
    next: NextCall | None = None


@with_config(ConfigDict(extra="allow", json_schema_extra={"additionalProperties": {}}))
class SearchSectionHit(  # type: ignore[call-arg]  # mypy does not read PEP 728 `extra_items`
    TypedDict, total=False, extra_items=Annotated[Any, CONTENT]
):
    """A plane's hit with guidance for the maintained revision it serves. Its other keys
    are the plane's own hit, text included."""

    use_guidance: UseGuidance | None
    # A knowledge hit of a meeting or chat: who said the cited text and when.
    discussion: DiscussionHit | None
    quote: Annotated[
        DecisionQuoteHit | None,
        Field(
            description="Where a mined decision's quote was said; first page only, absent at "
            "another time, for an unreadable document or past the guidance bound; memory.get "
            "reads it."
        ),
    ]
    # A knowledge hit of a search with `expand.links`: the links of its document you may
    # read and the item at each one's other end; absent when it has none.
    linked: list[LinkedItem]
    # The links past `linked` and the knowledge.get that reads them; absent when `linked`
    # holds every link. A reply budget that leaves `linked` out counts its links here
    # too, reason `reply_budget`.
    linked_cut: NodeCut


@with_config(ConfigDict(extra="allow", json_schema_extra={"additionalProperties": {}}))
class SearchSection(  # type: ignore[call-arg]  # mypy does not read PEP 728 `extra_items`
    TypedDict, total=False, extra_items=Annotated[Any, CONTENT]
):
    """A sparse plane result including its own fields, hits and leg errors. Its other
    keys are the plane's own answer, which may hold text."""

    results: list[Annotated[SearchSectionHit, WrapValidator(_preserve_section_order)]]
    error: str
    # Where the section's own list stops short: the memory section's `cut.next` reads the
    # memory leg's next page, and under `order: "recent"` the knowledge section's reads
    # the next documents. Absent when the section holds every hit it found.
    cut: Cut
    # With `format: "table"`, in place of `results` when it holds a hit: the fields of each
    # row of `rows`, `rows` (one array per hit) and `constants` (the columns equal on
    # every hit).
    columns: list[str]
    rows: Annotated[list[list[Any]], CONTENT]
    constants: Annotated[dict[str, Any], CONTENT]


class CatalogSearchHit(BaseModel):
    """A catalogue card the query names or means: where to read, never an answer.

    Its `next` fetches the whole card (`catalog://<namespace>/<card>`, and a provider's
    card under its type, such as `catalog://<namespace>/registration/<live source>`); an
    item's fetches its source's card, and an operation's calls it."""

    # source, item, registration (a live source), operation (one of its approved
    # operations) or composite (an approved composite read).
    type: IndexCardType
    name: str
    namespace: str
    kind: str
    # The first sentence of the card's or the item's description; null for an item the
    # reader sees by name alone, or one with no description.
    description: Annotated[str | None, CONTENT] = None
    # How the source is read (`index`, `rolling(<days>)`, `cache(<ttl>s)`, `live`,
    # `none`); null for an item the reader sees by name alone.
    mode: str | None = None
    # The card's state (`CatalogCard.state`).
    state: CardState
    # The card's address, which `knowledge.get` reads in `namespace`: an item's is its
    # source's card, and an operation's its live source's.
    source_uri: str = ""
    # The hit's stable ref: the same card gives the same ref on every search, and
    # `exclude` takes it. It names no stored address.
    ref: str = ""
    # How the hit matched: `key` for a card the query names exactly, else `meaning`, and
    # `words` when its line holds a word of the query.
    matched_by: list[MatchedBy] = Field(default_factory=list)
    # An operation's last golden-parameter probe: ok, failing or unknown; null for every
    # other hit.
    probe_state: ProbeState | None = None
    # A catalogue hit carries no record time: it says where to look.
    evidence: Literal["discovery"] = "discovery"
    # How to read on: `knowledge.get` of the card, or for an operation a `live.query` call
    # with its golden parameters that can be sent unchanged.
    next: NextCall | None = None
    # Who may read the card: its namespace's audience label, under a named audience the
    # audience it was served for; `item_access` for an operation but under an audience that
    # narrows the read, since its card lists it to the roles and subjects it admits;
    # `unknown` when the label could not be read.
    audience_label: str = UNKNOWN


class CatalogSearchSection(TypedDict, total=False):
    """The catalogue cards the query named exactly, then those it means, best first."""

    results: list[CatalogSearchHit]
    error: str
    skipped: str
    cut_off: str
    # With `format: "table"`, in place of `results` when it holds a hit.
    columns: list[str]
    rows: Annotated[list[list[Any]], CONTENT]
    constants: Annotated[dict[str, Any], CONTENT]


class SearchOutput(Envelope, AudienceEcho, HoldsPrivateNotes):
    """The sections, each `{"results": [...], ...}` as its plane's search
    returns it, `{"error": ..., "results": []}` when that leg failed, or
    `{"results": [], "cut_off": "deadline"}` when the search's deadline cut it.
    `tracker` carries similar issues and PRs; a duplicate-check verdict leads for a
    defect report. `coverage` says what each section's leg did, the hits the
    answer-first rules held back and why, and the namespaces the fan-out did not read."""

    # The search models of `memory.results`, in their order. A dumped row has lost the
    # stored version its text came from, which the read receipt records. Private, never
    # on the wire.
    _memory_hits: list[Any] = PrivateAttr(default_factory=list)
    # The same for `memory.private_results`.
    _private_hits: list[Any] = PrivateAttr(default_factory=list)
    # The live legs of the `live` section, as served: its read receipts. Private, never on
    # the wire.
    _live_legs: tuple[LegResult, ...] = PrivateAttr(default=())
    # On a parked page, the blob it was read from, the index in it of each served hit's
    # ref and of the first ref the page did not read (None at the list's end): where a
    # further cut continues (`parked.park`). Private, never on the wire.
    _parked_page: tuple[str, list[int], int | None] | None = PrivateAttr(default=None)
    # The repository namespace whose documents a code scope added to the knowledge
    # section ("" for none): a cut parks it, and its pages read those documents' refs
    # as that leg searched them (`parked.park`). Private, never on the wire.
    _repo_namespace: str = PrivateAttr(default="")
    # The readable names of the request's `namespaces` (None when it names none): a cut
    # parks them in place of the names sent (`parked.park`). Private, never on the wire.
    _named: tuple[str, ...] | None = PrivateAttr(default=None)
    # The namespace the memory section's search was addressed to (`fanout.memory_home`),
    # which holds each of its rows that names none: a cut parks such a row naming it when
    # it is not the request's (`parked.park`). "" on a page. Private, never on the wire.
    _memory_home: str = PrivateAttr(default="")
    # Under `entity_type`, the check of the memory search's own pass
    # (`MemorySearchOutput._pass_type_check`): a cut parks it with the memory rows it
    # leaves out, which a page answers again (`parked.park`). Private, never on the wire.
    _memory_type_check: TypeCheck | None = PrivateAttr(default=None)
    # Under `order: "recent"`, where the listing continues: a cut parks the hits it left
    # out with it (`parked.parker`). Private, never on the wire.
    _recent: RecentNote | None = PrivateAttr(default=None)

    @model_serializer(mode="wrap")
    def _drop_absent_sections(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # The envelope fields as a `SparseEnvelope` leaves them out: the transport writes
        # `truncated` and `cut` on a reply it cuts to its budget.
        data = without_unset_envelope(handler(self))
        for key in ("tracker", "live", "catalog", "facet_counts", "abstain_code"):
            if data.get(key) is None:
                data.pop(key, None)
        return data

    # What the answer covers: each section's leg (searched, partly searched past a
    # namespace limit, cut off by the deadline, unavailable, or skipped by the request),
    # the hits held back behind a leading answer, and one sentence. An answer for another
    # time adds the past-time fields: memory and, at a record time, the documents of the
    # addressed namespace are searched then, and the other legs are skipped
    # (`not_at_record_time`). Set on every answer; the null default lets a client of
    # this build decode a previous build's answer, which has a block only for another
    # time.
    coverage: Coverage | None = None
    # How many names of the request's `namespaces` were not searched because the caller
    # cannot read them or they do not exist, counted alike and never named. Absent when
    # the request names no namespaces.
    namespaces_unread_count: int | None = Field(default=None, ge=0)
    # Issue/PR matches, less the `duplicate_dropped` rows that a served knowledge hit
    # names, or a scoped defect report's duplicate-check verdict even with no matches;
    # absent for empty general search or an unavailable, failed or timed-out leg. A match
    # is left out when its `url` is the hit's `source_link`; `duplicate_dropped` is absent
    # when none was.
    tracker: Annotated[dict[str, Any] | None, CONTENT] = None
    # Ephemeral connected-source hits and live-source rows; absent unless the optional
    # live section answered.
    live: LiveSearchResults | None = None
    # When no section holds a hit, one sentence that says where the memory and knowledge
    # sections looked: the namespaces, the caller's private notes if they can have any, and
    # what they did not search in time; absent when neither ran. Over MCP an answer whose
    # memory section abstains and whose other sections are empty says it too.
    searched: str = Field(default="", exclude_if=operator.not_)
    # With `facet_counts`: the knowledge section's counts, as knowledge.search answers
    # them, a field whose class your access does not include counted under `masked`;
    # absent otherwise, or when the counts could not be read or ran past the section's
    # deadline (coverage says why).
    facet_counts: Annotated[dict[str, FacetFieldCounts] | None, CONTENT] = None
    # Request options served differently from how they were asked, such as a
    # `live_deadline_ms` past its ceiling; absent when every option was served as sent.
    applied: list[Applied] = Field(default_factory=list)
    # `page_expired` when the request's `page` is unknown, expired or parked for another
    # caller, with no hits: run the search again. Absent otherwise.
    abstain_code: str | None = None
    # On a later page of a search ordered by date: true when a document it lists was
    # written, or its scope (namespaces, sources) changed, since the first page was read,
    # so the pages may miss or repeat a document; false when neither. Write times hold
    # whole seconds, so a write in the second that page was read counts. Absent otherwise.
    set_changed: bool | None = None
    # The `memory.search` result plus the scoped repository's decisions, rendered as a
    # reader block, without the hits the calibration flagged below its threshold
    # (unless every hit is flagged). Its `private_results` are the caller's own private
    # notes about the namespace, as `memory.search` answers them.
    memory: Annotated[SearchSection, WrapValidator(_preserve_section_order)] = {}
    # The `knowledge.search` result plus the scoped repository's documents, less the hits
    # under the similarity floor (`min_similarity`), which keeps a literal match and, under
    # the default `literal: "auto"`, a match by words or by key. The hits it left out are
    # counted in `below_floor_dropped`, absent when none was. Its coverage is the answer's
    # `knowledge` leg.
    knowledge: Annotated[SearchSection, WrapValidator(_preserve_section_order)] = {}
    # Profile sections whose label or text matches the query words, then by meaning.
    profile: Annotated[dict[str, Any], CONTENT] = Field(default_factory=dict)
    # The `conversation.search` hits under `results`.
    conversations: Annotated[dict[str, Any], CONTENT] = Field(default_factory=dict)
    # Catalogue cards the query names, then those whose line it means at the catalogue
    # similarity floor (`mcp_loom_search_catalog_min_similarity`) or above, each as its
    # reader is shown it. Absent when the request's `sections` leave it out, at another
    # time (`known_as_of`, `as_of`), and when the deployment turns it off
    # (`mcp_loom_search_catalog_enabled`) for a request that names no `sections`. On a
    # later page it holds the card hits the first page's cut parked, each read again, and
    # is absent when the cut parked none.
    catalog: CatalogSearchSection | None = None


# The fields a tracker record of the `tracker` section carries, each where it is set: those
# of a duplicate-check item the reader acts on, the rest being the fit's bookkeeping.
TRACKER_HIT_FIELDS: tuple[str, ...] = (
    "namespace",
    "kind",
    "number",
    "title",
    "state",
    "url",
    "confidence",
    "relation",
    "why",
    # The linked fix or in-progress pull request, and the release
    "links",
    "fixed_in",
    "fixed_in_source",
    "backported_to",
)
# The lists of tracker records a `tracker` section holds: `results`, and a duplicate
# check's `closest` and `nearest` beside it.
TRACKER_ITEM_LISTS: tuple[str, ...] = ("results", "closest", "nearest")
# The hits `fields` projects on `search.query`: a hit of any section but the profile's and
# the tracker's, whose records `TRACKER_HIT_FIELDS` names. A memory or knowledge hit also
# carries `SearchSectionHit`'s keys.
SEARCH_HIT_MODELS: tuple[type[BaseModel], ...] = (
    _SearchHit,
    _MemorySearchHit,
    _ConversationHit,
    LiveSearchHit,
    CatalogSearchHit,
)
# The hit fields `fields` may name, as they are served (`_meta`): those of a hit of any
# section but the profile's, and not those only the live section's `op_results` carry,
# which `fields` leaves whole.
SEARCH_HIT_FIELDS: frozenset[str] = frozenset().union(
    *(wire_names(m) for m in SEARCH_HIT_MODELS),
    SearchSectionHit.__annotations__,
    TRACKER_HIT_FIELDS,
)
