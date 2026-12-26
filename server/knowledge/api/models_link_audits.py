"""Wire models of `knowledge.links.audit`: a namespace admin's audit of one reference
extractor version of a source (docs/architecture/links.md#extractor-audits)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.knowledge.domain.reference_rules import RULE_ID
from server.operations.arguments import PerItemInput

AuditAction = Literal["status", "sample", "label"]
AuditLabel = Literal["correct", "incorrect"]


class KnowledgeLinksAuditInput(PerItemInput, AudienceInput):
    """Audit one extractor version of a source: read its label counts and Wilson interval
    (status), draw samples of its live links with their source span and both ends (sample),
    or label one sample (label). A namespace admin's, on the namespace the source is
    registered in; sample and label, which show item text, a person's over HTTP alone.
    `include_per_item` false or "own" leaves a mirrored source's samples out: none is
    drawn or shown, and a label of one answers as a missing sample. So does an
    `audience`, which is shown only the samples whose owner and ends it reads too."""

    org: str
    namespace: str
    action: AuditAction = Field(
        "status",
        description="status reads the counts; sample also answers samples to label; label"
        " labels one sample.",
    )
    source: str = Field(..., min_length=1, max_length=128, description="The source's name.")
    extractor: str = Field(
        ..., pattern=RULE_ID, description="The extractor's id in the source's profile."
    )
    version: int | None = Field(
        None, ge=1, description="The extractor's version. Default: the one the profile runs now."
    )
    count: int = Field(20, ge=1, le=100, description="Samples to answer (sample).")
    sample_id: str | None = Field(
        None, pattern=r"^[0-9a-f]{16}$", description="The sample to label (label)."
    )
    label: AuditLabel | None = Field(None, description="The sample's label (label).")
    context_chars: int = Field(
        200, ge=0, le=1_000, description="Characters of text shown either side of a span."
    )


class LinkAuditEnd(BaseModel):
    """An item a sample names: its owner, or one end of its link."""

    address: str
    # Its title, for an item the caller may read; `masked` for a titled end stored in a
    # namespace where a field class is hidden from the request; null for an entity.
    title: Annotated[str | None, CONTENT] = None
    # The namespace to read it in; null for an entity.
    namespace: str | None = None
    # live; revised (changed since the link was written); gone (deleted); or unresolved
    # (an entity no item stands for).
    state: Literal["live", "revised", "gone", "unresolved"]


class LinkAuditSpan(BaseModel):
    """The match that asserted a sample's link, in the owner's text at the revision the
    sample was drawn at."""

    # Its characters in the text: start, end.
    start: int
    end: int
    text: Annotated[str, CONTENT]
    # Up to `context_chars` characters of the text before the match, and after it.
    before: Annotated[str, CONTENT]
    after: Annotated[str, CONTENT]


class LinkAuditSample(BaseModel):
    """One link of the extractor version, drawn for a person to label."""

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    sample_id: str
    owner: LinkAuditEnd
    # The owner's revision the sample was drawn at, which its span counts characters in.
    owner_revision: int
    relation: str
    from_: LinkAuditEnd = Field(..., alias="from")
    to: LinkAuditEnd
    # null when the owner changed since the sample was drawn and no longer holds the
    # match: `stale` is true, the call retires the sample, and no text of another
    # revision is served.
    span: LinkAuditSpan | None = None
    stale: bool = False
    label: Literal["unlabelled", "correct", "incorrect"]


class KnowledgeLinksAuditOutput(AudienceEcho):
    """The extractor version's labels, their Wilson 95% interval, the verdict against the
    precision floor and the authority its links serve at; with sample, the samples drawn."""

    source: str
    extractor: str
    version: int
    # default: a rule Loom ships; deployment: one the profile holds inline. Null for an
    # earlier version, whose origin the profile no longer names.
    origin: Literal["default", "deployment"] | None = None
    # What its links are read as: strong, or lead wherever links are read.
    serving: Literal["strong", "lead"]
    verdict: Literal["passing", "undecided", "below_floor"]
    labels: int
    correct: int
    incorrect: int
    unlabelled: int
    # The interval's bounds; null with no label yet.
    lower_bound: float | None = None
    upper_bound: float | None = None
    floor: float
    min_labels: int
    # More correct labels after which the version's links serve strong: those that pass
    # an inline rule, those that lift a shipped rule's share of correct labels to the
    # floor. Null when they serve strong already, for an earlier version, and when no
    # number does (a floor of 1.0).
    labels_to_promote: int | None = None
    # The samples the caller may read: every owner and end readable.
    samples: list[LinkAuditSample] = Field(default_factory=list)
