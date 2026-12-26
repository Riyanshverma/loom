"""The fields a labelled write takes and answers (docs/architecture/labels.md).

A write that stores content (`memory.set`, `memory.pin`, `knowledge.upsert`, the
working-memory writes) may say what it came from beyond what its run recorded: a run it
derives from (`derived_from_run`) and the namespaces of content its run did not record
(`labels`, `[]` for content from outside Loom). The answer says whether the server computed
the write's label (`label_checked`) and the namespaces it names (`input_namespaces`).
"""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import BaseModel, Field, StringConstraints

from server.core.naming import NAMESPACE_MAX_LEN
from server.operations.base import MCP_HIDDEN

# not a setting: the wire contract's bound on the references one memory write may cite,
# the default of the documents' `knowledge_derived_from_max`
DERIVED_FROM_REFS_MAX: Final = 50
# not a setting: the wire contract's bound on the namespaces `labels` may name,
# write_label_max_namespaces' upper bound
LABELS_MAX: Final = 64

LabelName = Annotated[str, StringConstraints(min_length=1, max_length=NAMESPACE_MAX_LEN)]
# 'memory:<namespace>/<key>' or 'knowledge:<namespace>/<source_uri>'.
DerivedRef = Annotated[
    str,
    StringConstraints(
        min_length=10, max_length=1024, pattern=r"^(memory|knowledge):[^/\s]{1,128}/\S.*$"
    ),
]
# The items a write cites as what its content came from: each one the writer reads joins
# the label. One definition for every op and entry that takes `derived_from`.
DerivedFrom = Annotated[
    list[DerivedRef] | None,
    Field(
        max_length=DERIVED_FROM_REFS_MAX,
        examples=[["memory:notes/plan"]],
        json_schema_extra=MCP_HIDDEN,
        description=(
            "Items this write was derived from, as memory:<namespace>/<key> or "
            "knowledge:<namespace>/<source_uri>; each one the writer reads joins the label. "
            "Default none."
        ),
    ),
]


class LabelFields(BaseModel):
    """What a write declares it came from, beside what its run recorded."""

    derived_from_run: str = Field(
        default="",
        max_length=128,
        json_schema_extra=MCP_HIDDEN,
        description=(
            "A run whose recorded reads this write derives from; they join its label. Default none."
        ),
    )
    labels: list[LabelName] | None = Field(
        default=None,
        max_length=LABELS_MAX,
        description=(
            "Source namespaces beyond the run's reads; [] for content from outside Loom. "
            "Default none."
        ),
    )
    derived_from_complete: bool = Field(
        default=False,
        json_schema_extra=MCP_HIDDEN,
        description=(
            "From a bot registered to declare derivations: build the label from the "
            "write's declarations alone; refused 422 declares_derivation_required from "
            "any other writer. Default false."
        ),
    )


class LabelReply(BaseModel):
    """Whether the server computed the write's label, and what the stored label names."""

    label_checked: bool | None = Field(
        default=None,
        description=(
            "True when the server computed this write's label; null from a server that does "
            "not check labels."
        ),
    )
    input_namespaces: list[str] = Field(
        default_factory=list,
        description=(
            "Namespaces the label of the stored row names; empty when the write stored it "
            "in the namespace itself, or stored no row (a merge, a restatement or a dry run)."
        ),
    )
