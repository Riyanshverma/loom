"""The `knowledge.suites.decision_sample` and `knowledge.suites.decision_label` operation
declarations; their wire models are in `models_decision_strata`."""

from __future__ import annotations

from server.knowledge.api.models_decision_strata import (
    DecisionLabelInput,
    DecisionLabelOutput,
    DecisionSampleInput,
    DecisionSampleOutput,
)
from server.knowledge.app.decision_labels import handle_decision_label, label_audit_subject
from server.knowledge.app.decision_strata import handle_decision_sample, sample_audit_subject
from server.operations.base import Operation, Role

# Admin, as every suite op that reads a suite back: the measurement owner draws, reads,
# reports on and closes the sample.
knowledge_suites_decision_sample = Operation(
    name="knowledge.suites.decision_sample",
    maturity="experimental",
    input_model=DecisionSampleInput,
    output_model=DecisionSampleOutput,
    handler=handle_decision_sample,
    # A repeated draw draws a second task, which is refused while the first is open.
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=sample_audit_subject,
)

# Writer: a labeller acts only on the sampled items they claimed through their own read;
# every other suite op that reads a suite back stays admin.
knowledge_suites_decision_label = Operation(
    name="knowledge.suites.decision_label",
    maturity="experimental",
    input_model=DecisionLabelInput,
    output_model=DecisionLabelOutput,
    handler=handle_decision_label,
    # A claim's retry with its key replays the claim; a label names the version it replaces.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=label_audit_subject,
)

OPERATIONS = [knowledge_suites_decision_sample, knowledge_suites_decision_label]
