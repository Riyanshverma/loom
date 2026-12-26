"""Wire models of `namespace.export_ontology`, `namespace.plan_ontology`,
`namespace.apply_ontology` and `namespace.list_ontology_starters`: a namespace's vocabulary
as a `loom-ontology/1` document, what applying one or a starter vocabulary does, and the
starter vocabularies Loom ships (docs/features/ontology-files.md)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.core.input_bounds import ClosedModel
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.identity.api.models_namespace_catalog import (
    SHA256_OR_ABSENT,
    SOURCE_LABEL_MAX,
    AppliedFile,
    OntologyKind,
)
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyChars, ReplyResume

DocumentFormat = Literal["yaml", "json"]


class NamespaceExportOntologyInput(ReplyResume, PerItemInput, AudienceInput):
    """Export this namespace's vocabulary as a loom-ontology/1 YAML or JSON file; code refs
    you cannot read are counted, never named."""

    org: str
    namespace: str
    # The document's format, yaml by default: yaml writes comments above a term (the seed's
    # fields at export for a seed term it follows or copies, and the count of its code refs
    # left out); json has none.
    format: DocumentFormat = "yaml"
    # Add each term's meta (sha256, updated_at, changed_by, source), Loom's version of it,
    # which changes with every write to the term in Loom; off by default.
    with_meta: bool = False


class ExportPartial(BaseModel):
    # Code refs left out of the document, in repositories you cannot read.
    code_refs_hidden: int = 0
    # Terms this server cannot read, as kind/name, left out of the document.
    unreadable: list[str] = Field(default_factory=list)


class NamespaceExportOntologyOutput(AudienceEcho):
    # The loom-ontology/1 document.
    document: Annotated[str, CONTENT]
    # The document's format, as asked.
    format: DocumentFormat
    # Terms the document holds.
    terms: int
    # What the document leaves out.
    partial: ExportPartial


# ─── namespace.plan_ontology, namespace.apply_ontology ───────────────────────

PlanAction = Literal[
    "same",
    "add",
    "change",
    "kept",
    "conflict",
    "retire",
    "follow",
    "hide",
    "show",
    "refused",
    "untouched",
]
LayerMove = Literal["follow", "copy", "hide", "show"]
_TermName = Annotated[str, Field(min_length=1, max_length=200)]
# A starter vocabulary's name, or name@version.
STARTER_PATTERN = r"^[a-z]+(@[0-9]+)?$"


class TermRef(ClosedModel):
    kind: OntologyKind
    name: _TermName


class ExpectRow(ClosedModel):
    kind: OntologyKind
    name: _TermName
    # The term's sha256 in this namespace when the plan read it, or 'absent'.
    sha256: str = Field(pattern=SHA256_OR_ABSENT)


class OntologyFileInput(PerItemInput, AudienceInput):
    """The fields a plan and an apply of a loom-ontology/1 file share: the plan's input adds
    `reply_chars`, which an apply, a write, does not take."""

    org: str
    namespace: str
    # The ontology document, loom-ontology/1, at most 2 MiB (document_too_large); send it
    # or starter.
    document: Annotated[str, CONTENT] | None = None
    # A starter vocabulary, name or name@version (namespace.list_ontology_starters lists
    # them); send it or document.
    starter: str | None = Field(default=None, max_length=64, pattern=STARTER_PATTERN)
    # Format of document.
    format: DocumentFormat = "yaml"
    # The version of this file Loom last applied, in the document's format; turns on the
    # three-way check.
    base: Annotated[str, CONTENT] | None = None
    # create_only never changes an existing term; a starter is always create_only.
    mode: Literal["create_update", "create_only"] = "create_update"
    # Also retire terms not in the file (with base: only terms base listed).
    prune: bool = False
    # Terms whose conflicts take the file's values.
    take_file: list[TermRef] = Field(default_factory=list, fail_fast=True)
    # Terms whose conflicts and changes keep Loom's values.
    keep_loom: list[TermRef] = Field(default_factory=list, fail_fast=True)
    # Only these terms; every other is untouched.
    only: list[TermRef] | None = Field(default=None, fail_fast=True)
    # Allow a prune when the file names another scope.
    retarget: bool = False
    # Label of the file, such as repo:path, recorded with the apply; a plan answers its
    # last applied version.
    source: str | None = Field(default=None, min_length=1, max_length=SOURCE_LABEL_MAX)
    # Commit of the file, recorded with the apply.
    commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,40}$")
    # Keep each changed term's recorded source; for edits built from listed terms, not
    # from a file or a starter.
    keep_source: bool = False
    # stop writes nothing when any term is refused or a conflict is unresolved; skip
    # leaves refused terms out, and an unresolved conflict still stops.
    on_refusal: Literal["stop", "skip"] = "stop"
    # Status of created terms; follow entries are written in their layer state.
    status: Literal["accepted", "pending"] = "accepted"


class NamespacePlanOntologyInput(ReplyChars, OntologyFileInput):
    """Preview what a loom-ontology/1 file or a starter vocabulary would change; writes nothing."""


class NamespaceApplyOntologyInput(OntologyFileInput):
    """Apply a loom-ontology/1 file or a starter vocabulary as planned now, or as a plan previewed.

    An optional expect from a plan makes the apply write what that plan previewed: a term
    written whose sha256 moved since, or a write the plan did not list, is a conflict
    changed_since_preview and nothing is written. Left out, the apply writes what the
    server plans now, with no such check."""

    # One line: the TypeScript SDK's JSDoc of the field is its first 160 characters.
    expect: list[ExpectRow] | None = Field(
        default=None,
        fail_fast=True,
        description="Optional: a plan's expect, to write what it previewed and refuse a term "
        "changed since (changed_since_preview); left out, the apply writes what it plans now.",
    )


class PlanRefusal(BaseModel):
    reason: str
    field: str
    # Why, as a sentence starting "Not applied:".
    text: str


class PlanField(BaseModel):
    # The field, or layer, status or memory_facts.
    field: str
    # Its value in the base, in Loom, in the file and as the apply writes it; null at its
    # default or in a version that lacks the term.
    base: Annotated[Any, CONTENT] = None
    loom: Annotated[Any, CONTENT] = None
    file: Annotated[Any, CONTENT] = None
    result: Annotated[Any, CONTENT] = None
    # True on a field both Loom and the file changed.
    conflict: bool = False


class PlanRow(BaseModel):
    kind: str
    name: str
    # What an apply does to the term.
    action: PlanAction
    # Why a conflict is one: changed_in_loom, both_added or changed_since_preview.
    cause: str = ""
    # Who last changed the term in Loom, and when.
    by: str = ""
    at: datetime | None = None
    # The fields that differ between the versions.
    fields: list[PlanField] = Field(default_factory=list)
    # What applying the row does, in one sentence.
    consequence: str = ""
    # The term's sha256 in this namespace now, or 'absent'.
    sha256: str
    # Set on a refused row.
    refusal: PlanRefusal | None = None
    # follow, copy, hide or show when the row moves a seed relation's layer.
    layer_move: LayerMove | None = None
    # On a follow or copy of a seed relation: its shared fields as they are now.
    inherited: Annotated[dict[str, Any] | None, CONTENT] = None
    # What writing the row as planned (a conflict as the file's) does to the number of
    # accepted entity types.
    type_delta: int = Field(default=0, ge=-1, le=1)


class NamespacePlanOntologyOutput(AudienceEcho):
    org: str
    namespace: str
    # One row per term, by kind and name.
    rows: list[PlanRow]
    # Rows per action.
    totals: dict[str, int]
    # The plan's digest; an apply of the same plan answers the same one.
    plan_sha256: str
    # Send as apply's expect to apply exactly what this plan previewed.
    expect: list[ExpectRow]
    # Set when the file names another scope: "This file was exported from acme/billing."
    scope_mismatch: str | None = None
    # The version of this source Loom last applied, when source is sent; null when none is
    # recorded, and on apply.
    last_applied: AppliedFile | None = None
    # Set when the namespace has no accepted entity type and the plan accepts one.
    first_types: str | None = None
    # Accepted entity types before this plan; add each row's type_delta for the count
    # after it.
    types_accepted: int = 0
    # How many accepted entity types extraction offers per input, those the input names
    # first.
    offered_per_input: int = 0
    # The starter planned, as name@version, when starter is sent; null for a document.
    version: str | None = None


class AppliedCounts(BaseModel):
    # Term rows this apply stored; 0 when every term already matched.
    written: int
    # The refused terms on_refusal skip left out.
    skipped: list[TermRef] = Field(default_factory=list)
    # Whether the apply recorded source's version: false without source, and when only or
    # a skipped refusal left terms out, so the next three-way plan, from the version
    # recorded before, plans those terms again.
    recorded: bool = False
    # The starter, as name@version, that every term row this apply stored records as its
    # source; '' when it stored none, or rows of another source or of several starters.
    starter: str = ""


class NamespaceApplyOntologyOutput(NamespacePlanOntologyOutput):
    # What the apply wrote: the term rows it stored and the refused terms it left out.
    applied: AppliedCounts


# ─── namespace.list_ontology_starters ────────────────────────────────────────


class NamespaceListOntologyStartersInput(ReplyResume):
    """List the starter vocabularies plan_ontology and apply_ontology take, with their terms."""

    org: str = ""


class StarterTerm(BaseModel):
    kind: OntologyKind
    name: str
    # When to use the term, as extraction reads it.
    description: str
    # Other names the term takes.
    aliases: list[str] = Field(default_factory=list)
    # seed for a relation from the seed, which the starter follows and uses for memory
    # facts; '' for a term of the starter's own.
    follow: Literal["", "seed"] = ""


class OntologyStarter(BaseModel):
    # The starter's name, as plan_ontology's starter takes it.
    name: str
    # This document's version, so name@version names it.
    version: int
    # The starter's newest version; a starter without a version is its newest.
    latest: int
    title: str
    # What the starter holds, in one line.
    summary: str
    # Its terms, by kind and name as the document lists them.
    terms: list[StarterTerm]


class NamespaceListOntologyStartersOutput(BaseModel):
    # Each starter's versions, the newest last.
    starters: list[OntologyStarter]
