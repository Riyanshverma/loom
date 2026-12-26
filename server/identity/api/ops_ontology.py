"""Team vocabulary operations beside the registry's register and list
(`ops_namespace.py`): the confirmation of a possibly stale entry, the try of what a prompt
or a file read delivers to agents, the follow, hide, show and memory-facts use of a seed
term, the verbs facts store outside the vocabulary, the export of the vocabulary as a
loom-ontology/1 document, the plan and apply of one or of a starter vocabulary, and the
list of the starter vocabularies."""

from __future__ import annotations

from server.identity.api.models_ontology_confirm import (
    NamespaceConfirmOntologyInput,
    NamespaceConfirmOntologyOutput,
)
from server.identity.api.models_ontology_files import (
    NamespaceApplyOntologyInput,
    NamespaceApplyOntologyOutput,
    NamespaceExportOntologyInput,
    NamespaceExportOntologyOutput,
    NamespaceListOntologyStartersInput,
    NamespaceListOntologyStartersOutput,
    NamespacePlanOntologyInput,
    NamespacePlanOntologyOutput,
)
from server.identity.api.models_ontology_inherited import (
    NamespaceOntologyVerbsInput,
    NamespaceOntologyVerbsOutput,
    NamespaceSetInheritedOntologyInput,
    NamespaceSetInheritedOntologyOutput,
)
from server.identity.api.models_ontology_try import (
    NamespaceTryOntologyInput,
    NamespaceTryOntologyOutput,
)
from server.identity.app.namespace_ontology_confirm import (
    confirm_audit_subject,
    handle_namespace_confirm_ontology,
)
from server.identity.app.namespace_ontology_try import handle_namespace_try_ontology
from server.identity.app.ontology_files import (
    handle_namespace_export_ontology,
    handle_namespace_list_ontology_starters,
)
from server.identity.app.ontology_inherited import (
    handle_namespace_ontology_verbs,
    handle_namespace_set_inherited_ontology,
    set_inherited_audit_subject,
)
from server.identity.app.ontology_plan_apply import (
    apply_audit_subject,
    handle_namespace_apply_ontology,
    handle_namespace_plan_ontology,
)
from server.operations.base import Operation, Role
from server.operations.reply_shape import OFFSET, ReplyShape

namespace_confirm_ontology = Operation(
    name="namespace.confirm_ontology",
    maturity="experimental",
    input_model=NamespaceConfirmOntologyInput,
    output_model=NamespaceConfirmOntologyOutput,
    handler=handle_namespace_confirm_ontology,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=confirm_audit_subject,
)

namespace_try_ontology = Operation(
    name="namespace.try_ontology",
    maturity="experimental",
    input_model=NamespaceTryOntologyInput,
    output_model=NamespaceTryOntologyOutput,
    handler=handle_namespace_try_ontology,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # the coding-agent plugins send a prompt's text
    session_content=True,
)

namespace_set_inherited_ontology = Operation(
    name="namespace.set_inherited_ontology",
    maturity="experimental",
    input_model=NamespaceSetInheritedOntologyInput,
    output_model=NamespaceSetInheritedOntologyOutput,
    handler=handle_namespace_set_inherited_ontology,
    idempotent=True,
    required_role=Role.ADMIN,
    # dry runs included: a preview of a change is recorded as one
    audit=True,
    audit_subject=set_inherited_audit_subject,
)

namespace_ontology_verbs = Operation(
    name="namespace.ontology_verbs",
    maturity="experimental",
    input_model=NamespaceOntologyVerbsInput,
    output_model=NamespaceOntologyVerbsOutput,
    handler=handle_namespace_ontology_verbs,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

namespace_export_ontology = Operation(
    name="namespace.export_ontology",
    maturity="experimental",
    input_model=NamespaceExportOntologyInput,
    output_model=NamespaceExportOntologyOutput,
    handler=handle_namespace_export_ontology,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # A reply past its budget cuts the document, and a replay reads it on from the cut:
    # the pages joined are the file.
    reply_shape=ReplyShape(kind="ranges", paths=("document",), resume=OFFSET),
)

namespace_plan_ontology = Operation(
    name="namespace.plan_ontology",
    maturity="experimental",
    input_model=NamespacePlanOntologyInput,
    output_model=NamespacePlanOntologyOutput,
    handler=handle_namespace_plan_ontology,
    idempotent=True,
    # a plan writes nothing, so a viewer token previews a file
    required_role=Role.VIEWER,
    audit=False,
    # An apply sent the plan's `expect` writes what the plan previewed: a cut plan would
    # hide rows the apply then writes unseen, so one past the reply budget is refused,
    # never cut.
    reply_shape=ReplyShape(kind="whole", narrow=("only",)),
)

namespace_apply_ontology = Operation(
    name="namespace.apply_ontology",
    maturity="experimental",
    input_model=NamespaceApplyOntologyInput,
    output_model=NamespaceApplyOntologyOutput,
    handler=handle_namespace_apply_ontology,
    # an unchanged document writes no term row
    idempotent=True,
    required_role=Role.ADMIN,
    # one row per written term from the handler, and this summary row
    audit=True,
    audit_subject=apply_audit_subject,
)

namespace_list_ontology_starters = Operation(
    name="namespace.list_ontology_starters",
    maturity="experimental",
    input_model=NamespaceListOntologyStartersInput,
    output_model=NamespaceListOntologyStartersOutput,
    handler=handle_namespace_list_ontology_starters,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # Loom's own documents, the same for every caller: no namespace to check
    skip_namespace_authz=True,
    deployment_scoped=True,
)

OPERATIONS: list[Operation] = [
    namespace_confirm_ontology,
    namespace_try_ontology,
    namespace_set_inherited_ontology,
    namespace_ontology_verbs,
    namespace_export_ontology,
    namespace_plan_ontology,
    namespace_apply_ontology,
    namespace_list_ontology_starters,
]
