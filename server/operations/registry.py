"""The operation registry: every wire-op group, flattened and indexed by name.

Transports (HTTP, MCP), the SDK generators and the docs read ALL_OPERATIONS
and OPERATIONS_BY_NAME from here. Adding an operation = declare it in its
group module's ``OPERATIONS`` list; adding a group = import the module and
append it to ``_OPERATION_MODULES``. The package ``__init__`` imports nothing,
so a domain api module can import ``server.operations.base`` without loading
every other domain.
"""

from __future__ import annotations

from server.assistant.api import ops as assistant
from server.code.api import ops as code
from server.code.api import ops_agent_use as code_agent_use
from server.code.api import ops_coverage_watch as code_watch
from server.code.api import ops_diagram as code_diagram
from server.code.api import ops_draft_doc as code_draft_doc
from server.code.api import ops_rename as code_rename
from server.code.api import ops_repo_groups as code_repo_groups
from server.core.admission import Criticality
from server.erasure.api import ops as erasure
from server.help.api import ops as help_docs
from server.identity.api import ops_admin_users as admin_users
from server.identity.api import ops_aliases as person_aliases
from server.identity.api import ops_collections as collections
from server.identity.api import ops_credentials as credentials
from server.identity.api import ops_delegation as delegation
from server.identity.api import ops_deployment as deployment
from server.identity.api import ops_grants as grants
from server.identity.api import ops_instance as instance
from server.identity.api import ops_members_in as members_in
from server.identity.api import ops_model_calls as model_calls
from server.identity.api import ops_namespace as namespace
from server.identity.api import ops_ontology as ontology
from server.identity.api import ops_org as org_admin
from server.identity.api import ops_org_admins as org_admins
from server.identity.api import ops_org_domains as org_domains
from server.identity.api import ops_org_identity as org_identity
from server.identity.api import ops_org_issuers as org_issuers
from server.identity.api import ops_org_retention as org_retention
from server.identity.api import ops_org_scim as org_scim
from server.identity.api import ops_org_sso as org_sso
from server.identity.api import ops_policy as policy
from server.identity.api import ops_skills as skills
from server.insights.api import ops_agents as agents
from server.insights.api import ops_analysis as analysis
from server.insights.api import ops_audit as audit
from server.insights.api import ops_compliance as compliance
from server.insights.api import ops_cost as cost
from server.insights.api import ops_mentor as mentor
from server.insights.api import ops_ops as ops
from server.insights.api import ops_session as coding_session
from server.insights.api import ops_sql_access as sql_access
from server.insights.api import ops_ui as ui
from server.insights.api import ops_usage as usage
from server.knowledge.api import ops_access_explain as knowledge_access_explain
from server.knowledge.api import ops_archive_import as knowledge_archive_import
from server.knowledge.api import ops_catalog as knowledge_catalog
from server.knowledge.api import ops_citations as knowledge_citations
from server.knowledge.api import ops_composite as knowledge_composite
from server.knowledge.api import ops_connections as connections
from server.knowledge.api import ops_content_screen as content_screen
from server.knowledge.api import ops_conversations as conversations
from server.knowledge.api import ops_corrections as knowledge_corrections
from server.knowledge.api import ops_covering as knowledge_covering
from server.knowledge.api import ops_decision_strata as knowledge_decision_strata
from server.knowledge.api import ops_drafts as knowledge_drafts
from server.knowledge.api import ops_findings as knowledge_findings
from server.knowledge.api import ops_gaps as knowledge_gaps
from server.knowledge.api import ops_grep as knowledge_grep
from server.knowledge.api import ops_held as knowledge_held
from server.knowledge.api import ops_knowledge as knowledge
from server.knowledge.api import ops_legal_holds as knowledge_legal_holds
from server.knowledge.api import ops_link_audits as knowledge_link_audits
from server.knowledge.api import ops_query_history as query_history
from server.knowledge.api import ops_reports as knowledge_reports
from server.knowledge.api import ops_schema_checks as schema_checks
from server.knowledge.api import ops_source_health as knowledge_source_health
from server.knowledge.api import ops_source_live as knowledge_source_live
from server.knowledge.api import ops_source_push as knowledge_source_push
from server.knowledge.api import ops_source_worker as knowledge_source_worker
from server.knowledge.api import ops_sources as knowledge_sources
from server.knowledge.api import ops_suites as knowledge_suites
from server.knowledge.api import ops_vector_search as knowledge_vector_search
from server.knowledge.api import ops_worker_setup as knowledge_worker_setup
from server.live.api import ops as live
from server.live.api import ops_catalogues as live_catalogues
from server.live.api import ops_sources as live_sources
from server.memory.api import ops_blacklist as blacklist
from server.memory.api import ops_brief as memory_brief
from server.memory.api import ops_calibration as calibration
from server.memory.api import ops_conflicts as conflicts
from server.memory.api import ops_context as context
from server.memory.api import ops_context_offload as context_offload
from server.memory.api import ops_copy_rules as copy_rules
from server.memory.api import ops_curator as curator
from server.memory.api import ops_decision as decision
from server.memory.api import ops_declassify as declassify
from server.memory.api import ops_demonstrate as demonstrate
from server.memory.api import ops_entity as entity
from server.memory.api import ops_extraction_policy as extraction_policy
from server.memory.api import ops_facts as facts
from server.memory.api import ops_kinds as kinds
from server.memory.api import ops_learnings as learnings
from server.memory.api import ops_loom_search as search
from server.memory.api import ops_memory as memory
from server.memory.api import ops_observe as observe
from server.memory.api import ops_procedure as procedure
from server.memory.api import ops_profile as profile
from server.memory.api import ops_records as memory_records
from server.memory.api import ops_session_brief as session_brief
from server.memory.api import ops_stewardship as stewardship
from server.memory.api import ops_user_corrections as user_corrections
from server.memory.api import ops_webhook as webhook
from server.memory.api import ops_working_memory as working_memory
from server.operations.base import Operation
from server.tasks.api import ops_question as question
from server.tasks.api import ops_revision as run_revision
from server.tasks.api import ops_run as run
from server.tasks.api import ops_task as task
from server.tracker.api import ops as tracker

# One entry per wire-op group. Order is not semantic.
_OPERATION_MODULES = (
    memory,
    declassify,
    memory_brief,
    memory_records,
    knowledge,
    knowledge_source_worker,
    knowledge_sources,
    knowledge_source_health,
    knowledge_catalog,
    knowledge_composite,
    knowledge_access_explain,
    knowledge_archive_import,
    knowledge_legal_holds,
    knowledge_link_audits,
    knowledge_held,
    knowledge_findings,
    knowledge_source_live,
    knowledge_worker_setup,
    connections,
    knowledge_source_push,
    knowledge_gaps,
    knowledge_reports,
    knowledge_corrections,
    knowledge_citations,
    query_history,
    schema_checks,
    live_sources,
    live_catalogues,
    live,
    help_docs,
    conversations,
    context,
    context_offload,
    copy_rules,
    learnings,
    blacklist,
    webhook,
    extraction_policy,
    conflicts,
    erasure,
    cost,
    coding_session,
    usage,
    analysis,
    sql_access,
    assistant,
    decision,
    kinds,
    demonstrate,
    audit,
    compliance,
    namespace,
    ontology,
    mentor,
    ops,
    grants,
    collections,
    agents,
    admin_users,
    instance,
    deployment,
    org_admin,
    org_admins,
    model_calls,
    org_retention,
    org_identity,
    org_scim,
    org_sso,
    org_issuers,
    org_domains,
    credentials,
    person_aliases,
    delegation,
    members_in,
    facts,
    profile,
    working_memory,
    session_brief,
    procedure,
    search,
    observe,
    run,
    run_revision,
    calibration,
    code,
    code_watch,
    code_repo_groups,
    code_diagram,
    code_agent_use,
    code_rename,
    code_draft_doc,
    policy,
    tracker,
    task,
    question,
    ui,
    curator,
    skills,
    stewardship,
    knowledge_suites,
    knowledge_decision_strata,
    knowledge_vector_search,
    knowledge_grep,
    knowledge_covering,
    knowledge_drafts,
    content_screen,
    user_corrections,
    entity,
)


def index_by_name(ops: list[Operation]) -> dict[str, Operation]:
    """The registry keyed by op name. Raises ValueError when two ops share a
    name or an MCP tool name (`a.b_c` and `a_b.c` both derive `loom_a_b_c`):
    a dict built over duplicates keeps the last one silently, so one op
    would shadow the other on HTTP, MCP and the SDK tables alike. Raises it too
    for `dry_run_replays=False` on an op whose input takes no boolean `dry_run`,
    the field the gate reads the switch by."""
    by_name: dict[str, Operation] = {}
    by_tool: dict[str, str] = {}
    for op in ops:
        if op.name in by_name:
            raise ValueError(f"operation {op.name!r} is declared twice")
        if op.mcp_tool_name in by_tool:
            raise ValueError(
                f"operations {by_tool[op.mcp_tool_name]!r} and {op.name!r} "
                f"share the MCP tool name {op.mcp_tool_name!r}"
            )
        field = op.input_model.model_fields.get("dry_run")
        if not op.dry_run_replays and (field is None or field.annotation is not bool):
            raise ValueError(
                f"operation {op.name!r} declares dry_run_replays=False and its input "
                "takes no boolean dry_run"
            )
        by_name[op.name] = op
        by_tool[op.mcp_tool_name] = op.name
    return by_name


ALL_OPERATIONS: list[Operation] = [op for mod in _OPERATION_MODULES for op in mod.OPERATIONS]

OPERATIONS_BY_NAME: dict[str, Operation] = index_by_name(ALL_OPERATIONS)


def retains_no_payload(name: str) -> bool:
    """`Operation.retains_no_payload` for a caller holding only the op's name; False for
    a name no op has."""
    op = OPERATIONS_BY_NAME.get(name)
    return op is not None and op.retains_no_payload


def criticality(name: str) -> Criticality:
    """`Operation.criticality` for a caller holding only the op's name; interactive for
    a name no op has."""
    op = OPERATIONS_BY_NAME.get(name)
    return op.criticality if op is not None else "interactive"


__all__ = [
    "ALL_OPERATIONS",
    "OPERATIONS_BY_NAME",
    "criticality",
    "index_by_name",
    "retains_no_payload",
]
