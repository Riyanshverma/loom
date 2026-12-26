"""Wire models for the `collection` operations."""

from __future__ import annotations

import unicodedata
from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from server.code.domain.index.remote import OptionalRepoReference
from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.identity.api.models import (
    AnswerDefaultsField,
    ArchivedOnField,
    DecisionCategoriesField,
    DownRankFactorField,
    FacetPersonGroupingField,
    PreferredNamespacesField,
)
from server.identity.api.models_attribution import (
    AttributionPreviewField,
    DryRunField,
    OptOutAddField,
    OptOutReadField,
    OptOutRemoveField,
    PreviewShaField,
)
from server.identity.api.models_labels import (
    DeclassifyReviewField,
    DeclassifyRoleField,
    DefaultLabelField,
    LabelPersonWritesField,
    LabelPreviewField,
    LabelSettingsReadField,
    LabelSettingsWrittenField,
    WorkingForField,
)
from server.identity.domain.collection_names import SHAPING
from server.identity.domain.facet_grouping import GroupingPolicy
from server.knowledge.api.models_anchors import ClientChannelIn, DocumentRulesOut
from server.operations.arguments import PerItemInput
from server.operations.base import MCP_HIDDEN
from server.operations.reply_shape import ReplyResume

# Format characters a title keeps: the joiners emoji and some scripts need, the soft
# hyphen, and the tag characters of subdivision flags. When titles are compared the soft
# hyphen is ignored and the joiners and tags count (collection_names.title_key).
_KEPT_FORMAT = SHAPING | {"\u00ad"}
# Characters outside the format category that draw as nothing or break a line.
_HIDDEN = frozenset("\u034f\u3164\u115f\u1160\uffa0\u2800\u2028\u2029")


def _hidden(ch: str) -> bool:
    """A character that would let two titles look alike, or reorder how one reads."""
    cat = unicodedata.category(ch)
    return cat == "Cc" or (cat == "Cf" and ch not in _KEPT_FORMAT) or ch in _HIDDEN


class CollectionCreateInput(BaseModel):
    """Create a collection: a namespace read and written only through grants.
    Name it, or give it a title and the server derives the name."""

    org: str
    namespace: str = Field(
        default="",
        description="The collection's name, also its namespace ('col-' then lowercase "
        "letters, digits and '-'), ignored with `derive_name`.",
    )
    title: str = Field(
        default="",
        max_length=200,
        description="What the collection is called on screen (at most 200 characters, no "
        "control or invisible ones; titles repeat across the org); '' for none.",
    )
    derive_name: bool = Field(
        default=False,
        description="Derive the name from `title`, not `namespace`; a title used under the "
        "parent (top level: the caller's own) answers that one. Default false.",
    )
    parent: str = Field(
        default="",
        description="The collection it sits in and inherits grants from; '' for a top-level one.",
    )
    description: str = Field(
        default="",
        max_length=2000,
        description="What the collection holds, shown beside its name (at most 2000 "
        "characters); '' for none.",
    )

    # Stripped before the length is checked: the limit is on the title kept.
    @field_validator("title", mode="before")
    @classmethod
    def _title(cls, v: object) -> object:
        if not isinstance(v, str):
            return v
        # One spelling for one text: an accent typed as one character or as two is the same.
        v = unicodedata.normalize("NFC", v.strip())
        if any(_hidden(ch) for ch in v):
            raise ValueError("a title holds no control or invisible characters")
        return v

    @model_validator(mode="after")
    def _named(self) -> CollectionCreateInput:
        if self.derive_name and not self.title:
            raise ValueError("derive_name needs a title")
        if not self.derive_name and not self.namespace:
            raise ValueError("give the collection a name, or a title with derive_name")
        return self


class CollectionCreateOutput(BaseModel):
    namespace: str
    parent: str = Field(description="The collection it sits in; '' for a top-level one.")
    # False when the collection already existed: the caller's own by that name, or the one
    # the title already names there.
    created: bool
    title: str = Field(default="", description="The collection's title; '' for none.")


class CollectionMoveInput(BaseModel):
    """Put a collection under another one, or detach it."""

    org: str
    namespace: str
    parent: str = Field(
        default="",
        description="The new parent collection; '' detaches it, keeping only its own grants.",
    )


class CollectionMoveOutput(BaseModel):
    namespace: str
    parent: str = Field(description="The collection it now sits in; '' once detached.")
    moved: bool  # False when it already sat there


class CollectionBudgetSetInput(BaseModel):
    """Change only a collection's spend caps and warning destination."""

    org: str
    namespace: str
    daily_cost_cap_usd: float | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        allow_inf_nan=False,
        description="Collection cap in USD over the current hour and the 24 before it, at "
        "most 1,000,000; 0 inherits the server default, omit keeps it, null is refused.",
    )
    daily_user_cost_cap_usd: float | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        allow_inf_nan=False,
        description="Named-user cap in USD over the current hour and the 24 before it, at "
        "most 1,000,000; 0 inherits the server default, omit keeps it, null is refused.",
    )
    budget_alert_inbox: str | None = Field(
        default=None,
        max_length=128,
        description="An existing task inbox owned by this collection; "
        "'' disables warnings, omit keeps it, null is refused.",
    )


class CollectionBudgetSetOutput(BaseModel):
    namespace: str
    changed: bool = Field(
        description="Whether the stored policy differed and a new row was written."
    )
    daily_cost_cap_usd: float = Field(
        description="The stored collection cap; 0 inherits the default."
    )
    daily_user_cost_cap_usd: float = Field(
        description="The stored named-user cap; 0 inherits the default."
    )
    budget_alert_inbox: str = Field(description="The stored warning inbox; '' sends no warnings.")


class CollectionSettingsSetInput(BaseModel):
    """Change only the settings sent of a collection: its archive (the date it is archived
    from, the namespaces that replace it and the factor a down-ranked search multiplies its
    hits by), the categories its mined decisions take, its default answer set, its
    attribution opt-out list, whether reads may group by its person facets and its label
    settings, a change of the list, the default label or the bots it works for previewed
    then confirmed."""

    org: str
    namespace: str
    archived_on: ArchivedOnField = None
    preferred_namespaces: PreferredNamespacesField = None
    archived_down_rank_factor: DownRankFactorField = None
    decision_categories: DecisionCategoriesField = None
    assistant_default_namespaces: AnswerDefaultsField = None
    attribution_opt_out_add: OptOutAddField = None
    attribution_opt_out_remove: OptOutRemoveField = None
    facet_person_grouping: FacetPersonGroupingField = None
    dry_run: DryRunField = False
    preview_sha256: PreviewShaField = None
    default_label: DefaultLabelField = None
    working_for: WorkingForField = None
    declassify_role: DeclassifyRoleField = None
    label_person_writes: LabelPersonWritesField = None
    declassify_review: DeclassifyReviewField = None


class CollectionSettingsSetOutput(BaseModel):
    namespace: str
    changed: bool = Field(
        description="Whether the stored settings differed and a new row was written."
    )
    archived_on: date | None = Field(
        default=None, description="The stored archive date; null when none is set."
    )
    preferred_namespaces: list[str] = Field(
        default_factory=list,
        description="The stored replacements, only those the caller reaches.",
    )
    archived_down_rank_factor: float | None = Field(
        default=None,
        description="The stored down-rank factor; null uses the server's setting.",
    )
    decision_categories: list[str] = Field(
        default_factory=list,
        description="The stored decision categories; [] mines into the defaults.",
    )
    attribution_preview: AttributionPreviewField = None
    label_person_writes: bool | None = Field(
        default=None,
        description="Whether people's writes here are labelled from their runs' reads, as "
        "this call stores it (a dry run: would store it); null when the call did not name "
        "label_person_writes.",
    )
    label_preview: LabelPreviewField = None
    label_settings: LabelSettingsWrittenField = None


class CollectionDocumentRulesSetInput(BaseModel):
    """Set a collection's rules for its documents: Agent drafts, protected prefixes,
    automatic anchors and the repository its documents describe. They cover this
    collection only, not the collections inside it. A person's change only."""

    org: str
    # A collection (a `col-` name); a namespace takes its rules on `namespace.register`.
    namespace: str
    # Agent drafts: `agent_drafts` holds an agent's text edit of a published document here
    # as a draft a person publishes or rejects, and refuses its other changes to one; `off`
    # publishes them. None keeps the stored value.
    document_review: Literal["off", "agent_drafts"] | None = None
    # The address prefixes under which only a person may change a document, created or
    # existing ('' covers every document): the whole list, replacing the stored one. None
    # keeps the stored list.
    protected_prefixes: list[str] | None = Field(default=None, max_length=20)
    # Whether names written as code in this collection's documents become anchors
    # (automatic anchors). None keeps the stored value; a fresh collection has them on.
    document_auto_anchors: bool | None = None
    # The repository this collection's documents describe when they name none themselves:
    # a repository id, `owner/name` or a remote URL the caller reads. '' clears it; None
    # keeps the stored value.
    document_repo: OptionalRepoReference = Field(default=None, max_length=256)
    # The client the person set the rules from, for the audit row.
    client_channel: ClientChannelIn = Field(default="http", json_schema_extra=MCP_HIDDEN)


class CollectionDocumentRulesSetOutput(BaseModel):
    namespace: str
    # The collection's rules as stored after the call.
    rules: DocumentRulesOut
    # The collections inside this one, at any depth, that the caller reaches and that lack
    # a rule this call set (a prefix or Agent drafts they do not hold, another automatic
    # anchors switch or repository), nearest first, then by name, at most 100: the rules
    # cover this collection only.
    children_without: list[str]


class CollectionListInput(ReplyResume, PerItemInput, AudienceInput):
    """List the collections the caller can read, by name."""

    org: str
    limit: int = Field(default=500, ge=1, le=10_000, description="Collections per page.")
    include_document_counts: bool = Field(
        default=False,
        description="Include the live document count directly in each collection; default false.",
    )
    cursor: str | None = Field(
        default=None, description="The `next_cursor` of the previous page; none for the first."
    )


class _CollectionEntry(BaseModel):
    namespace: str
    parent: str
    personal: bool
    role: str  # the caller's role there: viewer, writer or admin
    description: Annotated[str, CONTENT] = ""  # what it holds, as `collection.create` was given it
    title: str = ""  # what it is called on screen; '' for none (then its name)
    document_count: int | None = Field(
        default=None,
        description="Live documents directly in this collection, excluding children; "
        "null unless requested.",
    )
    in_sessions: bool | None = Field(
        default=None,
        description="Whether you took the collection up, so the coding plugins' file hook "
        "offers its documents; null when the state could not be read, or where the "
        "knowledge fan-out does not read collections of its kind.",
    )
    # The collection's rules for its documents (`collection.document_rules_set`); null
    # when it holds none, or they could not be read.
    document_rules: DocumentRulesOut | None = None
    # The date the collection is archived from; null when none is set.
    archived_on: date | None = None
    # The namespaces that replace it, only those the caller reaches.
    preferred_namespaces: list[str] = Field(default_factory=list)
    # The factor a search's lifecycle down_rank multiplies its archived hits by; null
    # when the server's setting applies.
    archived_down_rank_factor: float | None = None
    # The categories its mined decisions take; [] when it stores none, which mines into
    # the defaults; null when its registry row was not read.
    decision_categories: list[str] | None = None
    # The namespaces an answer here reads when its request names none: whole to an admin
    # of the collection outside a narrowed audience, else only those the caller reaches.
    assistant_default_namespaces: list[str] = Field(default_factory=list)
    attribution_opt_out: OptOutReadField = None
    # `deny` when facet counts and facets group_by over person-typed fields are refused
    # here, else `allow`; null when it could not be read.
    facet_person_grouping: GroupingPolicy | None = None
    # Whether people's writes here are labelled from their runs' reads
    # (`label_person_writes`); null when the label settings could not be read.
    label_person_writes: bool | None = None
    label_settings: LabelSettingsReadField = None


class CollectionListOutput(AudienceEcho):
    collections: list[_CollectionEntry] = Field(
        description="The collections the caller can read on this page, by name, with the "
        "caller's role and the collection's title and description."
    )
    next_cursor: str | None = Field(
        default=None, description="Pass as `cursor` for the next page; none on the last."
    )


class CollectionDeleteInput(BaseModel):
    """Delete a collection with what it holds: a purging erasure of the
    namespace (documents, chunks, originals, memory leave the disk), then it
    leaves the directory and the tree, and its name is never used again."""

    org: str
    namespace: str


class CollectionDeleteOutput(BaseModel):
    namespace: str
    deleted: bool  # False when it was already deleted
    erasure_id: str = Field(
        default="",
        description="The erasure of what the collection held; `erasure.status` follows it.",
    )
    erasure_status: str = Field(
        default="",
        description="That erasure's outcome: `completed`, `failed` while the recovery "
        "worker retries it, or `in_progress` while another run of it is still at work or "
        "when the call stopped it a minute before its write deadline, for the recovery "
        "worker to resume once its row is stale.",
    )
