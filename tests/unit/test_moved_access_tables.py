"""The censuses of the tables moved to Postgres: every statement on `loom.namespaces` and
how it reads under the Postgres authority, where the table is the head's mirror
(`server.core.pg_registry`), and every statement on `loom.namespace_grants`,
`loom.principal_groups`, `loom.principal_group_members` and `loom.collections`, whose heads
hold every row (`server.core.pg_grants`, `server.core.pg_groups`).

Each function whose statement names the table, directly or through a module constant, or
that reads the mirror through `pg_registry.patching` or `pg_registry.skipping`, is listed
with what it is:

- `orgs`, `patch`, `skip`: a mirror read under that scope (`server.core.pg_mirrors`), with
  what its caller answers when the barrier gives up (503 MIRROR_BEHIND) and, after a `;`,
  why it reads the mirror and not the head: `beside` the ClickHouse tables its statement
  reads, or the reason `OWN_REASON` gives it; a `skip` scan never waits, and an org owing a
  delivery waits for a later pass;
- `pg`: a Postgres statement on the head; `copy`: the boot copy's read of its source, or a
  user erasure's change of the frozen source a copy left;
- `ch_only`: run only under ClickHouse-only, the head's writer or reader standing in for it
  under Postgres (`BRANCHED_BY` lists every caller of one that does not branch itself);
- `gauge`: the gauges' client, outside the guard; `builder`: a statement another listed
  function runs, after a `;` the tables it reads beside when that function reads the mirror;
  `mention`: a table list or a view's text, no read of the rows.

A new site or a new caller of a `BRANCHED_BY` function fails until it is listed, and `skip`
is a closed list (`SKIP`)."""

from __future__ import annotations

import ast
import functools
import importlib
import re
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TABLE = "loom.namespaces"

# The mirror reads kept off the head for a reason other than the ClickHouse tables they read
# beside, and the reason each entry gives.
_NO_HEAD_INDEX = (
    "a count over every org's rows that no head index serves, so it stays on the column store"
)
OWN_REASON = {
    "server/observability/otel_probes.py::_agent_marks": _NO_HEAD_INDEX,
}

# The governance journal names every governed table in its inventory and its guard
# (`server.core.governance_fields`, `server.core.governance_journal`), as do the backup
# groups, the drainer's coverage and the journal replay of `loom reconcile`
# (`server.core.governance_replay`, `server.cli.journal_replay`): each table with a head
# lists the same functions, each a mention that reads no row.
_INVENTORY = "mention: the governance inventory's tables"
_REMOVALS = "mention: the removal paths' tables (REMOVAL_PATHS)"
_RULES = "mention: the governed fields' rules a replay plans a version by"
_KEYS = "mention: the table's key in the governance inventory"
GOVERNANCE_SITES = {
    **{
        f"server/core/governance_fields.py::{name}": _INVENTORY
        for name in (
            "_carried",
            "_column_default",
            "_committed",
            "_rewritten",
            "_rules",
            "_settled",
            "_unnamed_redo",
            "record_key",
            "rows_by_key",
            "unclassified_fields",
        )
    },
    **{
        f"server/core/governance_journal.py::{name}": _INVENTORY
        for name in (
            "_check",
            "_count",
            "_entered",
            "_named",
            "_pg_targets",
            "_rule",
            "governed_write",
            "observe_insert",
            "observe_statement",
            "removal",
            "ungoverned",
        )
    },
    "server/cli/journal_replay.py::_unfit": f"{_KEYS}, which a record's entry names",
    "server/cli/journal_replay.py::family": "mention: the governance inventory's tables, a record kind's family",
    "server/cli/journal_replay.py::groups_of": _REMOVALS,
    "server/cli/journal_replay.py::unreplayed": _REMOVALS,
    "server/cli/journal_widening.py::_fragments": "mention: the governed fields' rules a widening report reads a record's fields by",
    "server/cli/journal_widening.py::_key": f"{_KEYS}, which a record's entry names",
    "server/cli/journal_widening.py::_readable": f"{_KEYS}, whether the head is read by it (head_store)",
    "server/core/backup_groups.py::group_of": "mention: the backup groups' table lists",
    "server/core/backup_groups.py::listed": "mention: the backup groups' table lists, by which a restore cuts the retention ledgers' entries",
    "server/core/governance_journal.py::refuse_keyed_apart": "mention: the Postgres heads (PG_GOVERNANCE_TABLES), by which it refuses a head keyed apart under Postgres",
    "server/core/governance_replay.py::_field_updates": _RULES,
    "server/core/governance_replay.py::_new_row": _RULES,
    "server/core/governance_replay.py::head_store": "mention: the Postgres heads (PG_GOVERNANCE_TABLES), where a replay finds the table's head",
    "server/core/governance_replay.py::key_of": _KEYS,
    "server/core/governance_replay.py::pg_unwritable": f"{_KEYS}, whether its Postgres head takes a replayed version",
    "server/workers/governance_journal_drainer.py::coverage_steps": "mention: the governed fields a coverage record lists",
}
# The governance journal's read and write of a head with the ClickHouse table's key
# (`TABLE_KEYS` `in_postgres`): the registry's, the grants' and the tree's.
KEYED_HEAD_SITES = {
    "server/core/governance_journal.py::stored_rows": (
        "pg: the stored rows a governed write compares and a replay plans over, from the head "
        "(on the caller's connection when it holds one)"
    ),
    "server/core/governance_replay.py::pg_update": (
        "pg: the version-guarded update write_pg runs on the head, a replayed version"
    ),
}

SITES = {
    **GOVERNANCE_SITES,
    **KEYED_HEAD_SITES,
    "server/auth/agents.py::_made": "ch_only: the head's writer or reader under Postgres",
    "server/auth/agents.py::_registry_row": "ch_only: the head's writer or reader under Postgres",
    "server/auth/alias_rows.py::_accounts_in_clickhouse": "ch_only: pg_alias_rows.accounts joins the heads under Postgres",
    "server/auth/alias_rows.py::released_by_accounts": "ch_only: the head under Postgres",
    "server/auth/pg_alias_rows.py::accounts": "pg: the heads joined",
    "server/auth/pg_alias_rows.py::released": "pg: the head",
    "server/auth/aliases.py::_account_held": "pg: the heads joined",
    "server/auth/aliases.py::_rows_in_clickhouse": "ch_only: _rows_in_postgres joins the heads under Postgres",
    "server/auth/aliases.py::_rows_in_postgres": "pg: the heads joined",
    "server/auth/aliases.py::_ties_in_clickhouse": "ch_only: _ties_in_postgres joins the heads under Postgres",
    "server/auth/aliases.py::_ties_in_postgres": "pg: the heads joined",
    "server/auth/aliases.py::account_handle": "ch_only: pg_registry.select reads the head under Postgres",
    "server/auth/aliases.py::held_by_loom_principal": "ch_only: pg_grants.subject_held and _account_held read the heads under Postgres",
    "server/auth/default_namespace.py::_warn_on_stranded_namespaces": "ch_only: the head's writer or reader under Postgres",
    "server/auth/default_namespace.py::ensure_default_namespace_cached": "ch_only: the head's writer or reader under Postgres",
    "server/auth/delegation.py::_clickhouse_account": "ch_only: _PG_ACCOUNT joins the heads under Postgres",
    "server/auth/delegation.py::_creator_account": "pg: the heads joined (_PG_ACCOUNT)",
    "server/auth/identity_index.py::holds_registry_rows": "ch_only: the head's writer or reader under Postgres",
    "server/auth/identity_index.py::named": "ch_only: the head's writer or reader under Postgres",
    "server/auth/jit.py::accounts_naming": "ch_only: the head's writer or reader under Postgres",
    "server/auth/jit.py::registry_row": "ch_only: the head's writer or reader under Postgres",
    "server/auth/local_orgs.py::unregistered": "ch_only: none under Postgres (org.list's unregistered)",
    "server/auth/login.py::_check_credentials": "ch_only: the head's writer or reader under Postgres",
    "server/auth/login.py::_refreshed_account": "pg: the heads joined",
    "server/auth/login.py::refreshed_roles": "ch_only: _refreshed_account joins the heads under Postgres",
    "server/auth/login.py::resolve_identity_for_email": "ch_only: pg_sso_links.reaching joins the heads under Postgres",
    "server/auth/machines.py::active_namespaces": "ch_only: the head's writer or reader under Postgres",
    "server/auth/namespace_rows.py::_journalled": (
        "mention: the table its governed write classifies, in the head's transaction"
    ),
    "server/auth/namespace_rows.py::registered": "ch_only: the head's writer or reader under Postgres",
    "server/auth/namespace_rows.py::run": "ch_only: the head's writer or reader under Postgres",
    "server/auth/namespace_rows.py::write": "mention: the table its governed write classifies",
    "server/auth/personal_namespace.py::namespace_owner": "ch_only: the head's writer or reader under Postgres",
    "server/auth/reader_identity.py::resolve_reader": "ch_only: pg_sso_links.reader_rows joins the heads under Postgres",
    "server/auth/pg_scim.py::inactive_reaching": "pg: the heads joined",
    "server/auth/scim.py::_held_by_another_inactive": "ch_only: pg_scim.inactive_reaching joins the heads under Postgres",
    "server/auth/scim.py::_orgs_beyond": "ch_only: _PG_ORGS_BEYOND reads the heads under Postgres",
    "server/auth/scim.py::_subjects": "ch_only: pg_sso_links.reaching joins the heads under Postgres",
    "server/auth/scim_people.py::contacts": "ch_only: _PG_CONTACTS joins the heads under Postgres",
    "server/auth/scim_people.py::holder": "ch_only: _PG_HOLDER joins the heads under Postgres",
    "server/auth/scim_people.py::linked_since": "ch_only: pg_sso_links.linked_since joins the heads under Postgres",
    "server/auth/scim_people.py::owner": "ch_only: _PG_OWNER joins the heads under Postgres",
    "server/auth/self_signup.py::email_in_use": "ch_only: the head's writer or reader under Postgres",
    "server/auth/self_signup.py::refuse_empowered": "ch_only: _HEADS_HELD reads the heads under Postgres, the other legs stay in ClickHouse",
    "server/auth/sso_links.py::_passwordless": "ch_only: the head's writer or reader under Postgres",
    "server/auth/sso_links.py::link_live": "ch_only: the head's writer or reader under Postgres",
    "server/auth/pg_sso_links.py::linked_since": "pg: the heads joined",
    "server/auth/pg_sso_links.py::reached": "pg: the heads joined",
    "server/auth/pg_sso_links.py::reaching": "pg: the heads joined",
    "server/auth/pg_sso_links.py::reader_rows": "pg: the heads joined",
    "server/auth/pg_sso_links.py::unlinked": "pg: the heads joined",
    "server/auth/pg_sso_links.py::unlinked_at": "pg: the heads joined",
    "server/auth/sso_links.py::reached_by_sso": "ch_only: pg_sso_links.reached joins the heads under Postgres",
    "server/auth/sso_links.py::reaching": "ch_only: pg_sso_links.reaching joins the heads under Postgres",
    "server/auth/sso_links.py::unlinked_accounts": "ch_only: pg_sso_links.unlinked joins the heads under Postgres",
    "server/auth/sso_links.py::unlinked_in_domain": "ch_only: pg_sso_links.unlinked_at joins the heads under Postgres",
    "server/boot.py::warn_collection_named_namespaces": "ch_only: the head's writer or reader under Postgres",
    "server/cli/cell_scan.py::pg_classified": "pg: the Postgres tables a cell scan classifies",
    "server/cli/cell_scim.py::_page_sql": "ch_only: the head's keyset page under Postgres (_pg_page)",
    "server/cli/cell_scim.py::check": "mention: the census kinds it reads through _page",
    "server/cli/consolidate_pg.py::source_orgs": "pg: an absorb's read of the source's head, its orgs",
    "server/cli/consolidate_pg.py::own_retention": (
        "pg: an absorb's read of the source's head, its namespaces with retention of their own"
    ),
    "server/cli/hygiene.py::_gc_candidates": "orgs: the command fails; beside memory",
    "server/cli/hygiene.py::_gc_memoryless_explicit": "ch_only: the head's writer or reader under Postgres",
    "server/cli/instance_export.py::_export": "ch_only: the head's writer or reader under Postgres",
    "server/cli/instance_export.py::revocations": "ch_only: the head's writer or reader under Postgres",
    "server/cli/instance_import.py::_insert_admitted": "ch_only: the head's writer or reader under Postgres",
    "server/cli/instance_import.py::_narrow": "ch_only: the head's writer or reader under Postgres",
    "server/cli/instance_import.py::load_target": "ch_only: the head's writer or reader under Postgres",
    "server/cli/journal_replay.py::rebuild_mirrors": "pg: the restore's rebuild of the mirror from the head a replay wrote (pg_registry.rebuild_mirror)",
    "server/code/app/index/ingest_pass.py::_inactive_namespaces": "ch_only: the head's writer or reader under Postgres",
    "server/code/app/repos.py::_policy_rows": "ch_only: the head's writer or reader under Postgres",
    "server/core/content_directory.py::_read_org": (
        "pg: the head, whether a name with no content directory row was created"
    ),
    "server/core/governance_replay.py::version_column": "mention: the version column a replay writes for a table not versioned by `version` (VERSION_COLUMNS)",
    "server/core/grant_cache.py::_pg_read_sql": "pg: the heads joined",
    "server/core/grant_cache.py::_read": "ch_only: _read_in_postgres joins the heads under Postgres",
    "server/core/pg_registry.py::_copy_page": "copy: the boot copy",
    "server/core/pg_registry.py::_read_keys": "pg: the head's own statements",
    "server/core/pg_registry.py::_upsert_sql": "pg: the head's own statements",
    "server/core/pg_registry.py::autoregister": "pg: the head's own statements",
    "server/core/pg_registry.py::count": "pg: the head's own statements",
    "server/core/pg_registry.py::count_first": "pg: the head's own statements",
    "server/core/pg_registry.py::exists": "pg: the head's own statements",
    "server/core/pg_registry.py::fetch": "pg: the head's own statements",
    "server/core/pg_registry.py::matches": "pg: the head's own statements",
    "server/core/pg_registry.py::orgs": "pg: the head's own statements",
    "server/core/pg_registry.py::page": "copy: the boot copy",
    "server/core/pg_registry.py::patching": "builder: patching sites",
    "server/core/pg_registry.py::put": "pg: the head's own statements",
    "server/core/pg_registry.py::rebuild_mirror": "pg: the restore's rebuild",
    "server/core/pg_registry.py::register_mirror": "pg: the head's own statements",
    "server/core/pg_registry.py::rewrite": "pg: the head's own statements",
    "server/core/pg_registry.py::row": "pg: the head's own statements",
    "server/core/pg_registry.py::select": "pg: the head's own statements",
    "server/core/pg_registry.py::source": "builder: patching sites",
    "server/core/pg_registry.py::term": "builder: skipping sites",
    "server/core/pg_registry.py::walk": "pg: the head's own statements",
    "server/erasure/app/org_delete.py::_pg_batches": "pg: org deletion's Postgres batches",
    "server/erasure/app/storage_clear.py::_deleted_tables": "mention: the erasure census's step tables",
    "server/erasure/store/census.py::classified_tables": "mention: the erasure census's step tables",
    "server/erasure/store/census.py::content_tables": "mention: the tables a removal path covers",
    "server/erasure/store/org_deletions.py::org_namespaces": "orgs: 503; beside memory and documents",
    "server/erasure/store/org_scope.py::pg_counts": "pg: org deletion's Postgres counts",
    "server/erasure/store/retention_backfill.py::_pair_items": "pg: _head_pair_items under Postgres",
    "server/erasure/store/retention_recalc.py::due": "patch: the pass runs again; beside retention_restamps (and the org defaults, bound from Postgres)",
    "server/erasure/store/retention_restamp.py::pending": "patch: the pass runs again; beside retention_restamps (and the org defaults, bound from Postgres)",
    "server/erasure/store/stamped.py::owner_steps": "mention: the erasure census's step tables",
    "server/erasure/store/steps_pg.py::_access_writes": "pg: the failover check's count of later access writes",
    "server/erasure/store/steps_pg.py::pg_holds_org": "pg: org_in_use's Postgres leg",
    "server/erasure/store/steps_principals.py::collections_created_by": "ch_only: the directory leg, skipped under Postgres, where it reads the tree alone",
    "server/erasure/store/steps_principals.py::forget_collection_owner_by_user": "ch_only: the directory leg, skipped under Postgres, where it rewrites the tree alone",
    "server/erasure/store/steps_principals.py::namespace_row": "ch_only: the head's writer or reader under Postgres",
    "server/erasure/store/steps_principals.py::opt_out_lists": "ch_only: the head's writer or reader under Postgres",
    "server/erasure/store/steps_principals.py::retire_personal_collection_by_user": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/account_admin.py::_verified_elsewhere": "ch_only: its Postgres branch joins the heads",
    "server/identity/app/account_admin.py::_account_naming": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/admin_users.py::_contacts": "ch_only: its Postgres branch joins the heads",
    "server/identity/app/admin_users.py::_memberships": "builder: _clickhouse_page",
    "server/identity/app/admin_users.py::_pg_memberships": "pg: the heads",
    "server/identity/app/grants.py::_enforce_code_ceiling": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/identity_reindex.py::reconcile_org": "ch_only: _PG_ACCOUNTS joins the heads under Postgres",
    "server/identity/app/me_routes.py::me_sharing_summary": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/namespace.py::_clickhouse_browse": "ch_only: _pg_browse reads the heads under Postgres",
    "server/identity/app/namespace.py::_pg_browse": "pg: the heads, the guide matches bound",
    "server/identity/app/namespace.py::_listed_in_clickhouse": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/namespace.py::_registry_row": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/namespace_classification.py::_org_rows": "ch_only: _restricted_in_head reads the head under Postgres",
    "server/identity/app/namespace_classification.py::_orgs_rows": "ch_only: _restricted_in_head reads each org's head under Postgres",
    "server/identity/app/namespace_kinds.py::_read": "ch_only: _read_listened under Postgres",
    "server/identity/app/namespace_membership.py::_membership_rows": "ch_only: _pg_membership_rows reads the heads under Postgres",
    "server/identity/app/namespace_membership.py::_pg_membership_rows": "pg: the heads, then namespace_visits apart",
    "server/identity/app/namespace_membership.py::_namespace_meta": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/namespace_visibility.py::visibility_map": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/password_link.py::sso_accounts": "ch_only: the head's writer or reader under Postgres",
    "server/identity/app/traffic_class_registry.py::registry_class": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/grants.py::_person_of": "pg: the heads joined",
    "server/identity/store/grants.py::covering": "ch_only: _pg_covering on the heads under Postgres",
    "server/identity/store/grants.py::member_count": "ch_only: _persons and the grants head under Postgres",
    "server/identity/store/grants.py::pending_to_decide": "ch_only: _PG_PENDING reads the heads under Postgres",
    "server/identity/store/grants.py::people_page": "ch_only: _persons and the grants head under Postgres",
    "server/identity/store/namespace_census.py::bench_gc_candidates": "patch: the pass runs again; beside memory and namespace_write_marks",
    "server/identity/store/namespace_census.py::unregistered_live": "patch: the command fails; beside memory",
    "server/identity/store/namespaces.py::account_handle": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::active_kind": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::answer_defaults": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::classifications": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::directory_columns": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::fetch_row": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::holds_account": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::holds_login_email": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::is_active": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::labels": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::login_emails": "ch_only: _PG_LOGIN_EMAILS joins the heads under Postgres",
    "server/identity/store/namespaces.py::owners": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/namespaces.py::unclaimed_rows": "ch_only: agent_claim._proven reads the head under Postgres",
    "server/identity/store/namespaces.py::switch": "ch_only: the head's writer or reader under Postgres",
    "server/identity/store/retention.py::namespace_days": "ch_only: the head's writer or reader under Postgres",
    "server/insights/app/analytics_export.py::export_day": "builder: analytics_export.parquet",
    "server/insights/store/admin.py::directory_orgs": "ch_only: the head's reader under Postgres",
    "server/insights/store/adoption_telemetry.py::_reading": "builder: domain_snapshot, window_report",
    "server/insights/store/adoption_telemetry.py::_registered_users": "builder: window_report",
    "server/insights/store/adoption_telemetry.py::_registered_users_pg": "builder: window_report",
    "server/insights/store/adoption_telemetry.py::domain_snapshot": "patch: the pass runs again; beside agent_events",
    "server/insights/store/adoption_telemetry.py::window_report": "patch: the pass runs again; beside agent_events",
    "server/insights/store/analytics_export.py::_hashed": "builder: parquet",
    "server/insights/store/analytics_export.py::parquet": "patch: the pass runs again; beside memory",
    "server/insights/store/pg_sql_access.py::restricted": "pg: the head",
    "server/insights/store/sql_access.py::restricted": "ch_only: pg_sql_access.restricted reads the head under Postgres",
    "server/knowledge/store/attribution_optout.py::namespaces_with_lists": "ch_only: the head's writer or reader under Postgres",
    "server/knowledge/store/attribution_optout.py::read_list": "ch_only: the head's writer or reader under Postgres",
    "server/knowledge/store/connected_accounts.py::_clickhouse_standing": "ch_only: _PG_STANDING joins the heads under Postgres",
    "server/knowledge/store/connected_accounts.py::account_active": "pg: the heads joined (_PG_STANDING)",
    "server/knowledge/store/conversations.py::namespace_logging_enabled": "ch_only: the head's writer or reader under Postgres",
    "server/knowledge/store/conversations.py::session_reach_rows": "ch_only: the head's writer or reader under Postgres",
    "server/knowledge/store/conversations.py::titler_candidates": "skip: waits for a later pass; beside conversations and conversation_threads",
    "server/knowledge/store/conversations.py::turns_to_embed": "patch: the pass runs again; beside conversations and conversation_embeddings",
    "server/knowledge/store/entity_catalog_state.py::held_catalogues": "orgs: ops.incidents names sources_unread; beside code_index_state",
    "server/knowledge/store/item_derive.py::directory_orgs": "ch_only: pg_registry.orgs reads the head under Postgres",
    "server/knowledge/store/legal_holds.py::namespace_retention_days": "ch_only: the head's writer or reader under Postgres",
    "server/knowledge/store/pg_sources.py::_served": "pg: failing_sources' and notice_waiting_sources' join of the head",
    "server/knowledge/store/pg_sources.py::org_page": "pg: org_sources_page's read of the head",
    "server/knowledge/store/pg_sources.py::org_totals": "pg: org_sources_totals' read of the head",
    "server/knowledge/store/sources.py::_failing_sources_sql": "ch_only: _pg_failing_sources under Postgres",
    "server/knowledge/store/sources.py::_notice_waiting_sql": "ch_only: pg_sources.notice_waiting_sources under Postgres",
    "server/knowledge/store/sources.py::_org_page_sql": "ch_only: pg_sources.org_page under Postgres",
    "server/knowledge/store/sources.py::_org_totals_sql": "ch_only: pg_sources.org_totals under Postgres",
    "server/knowledge/store/sources.py::directory_row": "ch_only: the head's writer or reader under Postgres",
    "server/knowledge/store/sources.py::inactive_namespaces": "ch_only: the head's writer or reader under Postgres",
    "server/knowledge/store/sources.py::is_agent_home": "ch_only: the head's writer or reader under Postgres",
    "server/knowledge/store/sources.py::trust_made": "ch_only: the head's writer or reader under Postgres",
    "server/memory/app/classify.py::get_namespace_classify_config": "ch_only: the head's writer or reader under Postgres",
    "server/memory/app/coverage_sweep_gate.py::_load": "ch_only: the head's writer or reader under Postgres",
    "server/memory/app/entity_communities.py::_opted_in_namespaces": "skip: waits for a later pass; beside entity_edges",
    "server/memory/app/entity_communities.py::_walked_namespaces": "skip: waits for a later pass; beside agent_events",
    "server/memory/app/namespace_retrieval_defaults.py::resolve": "ch_only: the head's writer or reader under Postgres",
    "server/memory/app/period_digest.py::_fetch_namespaces": "skip: waits for a later pass; beside session_summaries",
    "server/memory/app/proposals.py::policy_for": "ch_only: the head's writer or reader under Postgres",
    "server/memory/app/rerank.py::get_namespace_rerank_config": "ch_only: the head's writer or reader under Postgres",
    "server/memory/store/clean_up.py::clean_up_namespaces": "ch_only: pg_registry.select reads the head under Postgres",
    "server/memory/store/code_links.py::code_change_policies": "ch_only: the head's writer or reader under Postgres",
    "server/memory/store/conflict_resolver.py::owed_rows": "skip: waits for a later pass; beside memory_embeddings",
    "server/memory/store/conflict_resolver.py::queued_namespaces": "skip: waits for a later pass; beside memory_embeddings",
    "server/memory/store/conflict_resolver.py::unjudged_conflicted_rows": "skip: waits for a later pass; beside memory_embeddings",
    "server/memory/store/conflicts.py::namespace_write_row": "ch_only: the head's writer or reader under Postgres",
    "server/memory/store/curator.py::opted_in": "ch_only: the head's writer or reader under Postgres",
    "server/memory/store/curator.py::pass_mode": "ch_only: the head's writer or reader under Postgres",
    "server/memory/store/past_time.py::bounds_and_heads": "ch_only: no memory window under Postgres",
    "server/memory/store/private_notes.py::owned_namespaces": "ch_only: pg_registry.select reads the head under Postgres",
    "server/memory/store/protected_reads.py::namespaces_with_rule": "ch_only: pg_registry.select reads the head under Postgres",
    "server/memory/store/profile_schemas.py::list_active": "skip: waits for a later pass; beside profile_schemas",
    "server/memory/store/reminders.py::named_inboxes": "ch_only: the head's writer or reader under Postgres",
    "server/memory/store/reminders.py::reminder_inbox": "ch_only: the head's writer or reader under Postgres",
    "server/memory/store/review_gate.py::read": "ch_only: the head's writer or reader under Postgres",
    "server/memory/store/sweeps.py::find_expired_candidates": "ch_only: no retention TTL under Postgres",
    "server/memory/workers/profile_consolidation.py::run_pass": "skip: waits for a later pass; beside memory",
    "server/observability/budget.py::_spend": "builder: spend_sql",
    "server/observability/budget.py::spend_sql": "ch_only: the head's caps and the spend apart under Postgres (_read)",
    "server/observability/capture_consent.py::_read": "ch_only: the head's writer or reader under Postgres",
    "server/observability/integrity_census.py::slice_sql": "gauge: the census reads it twice (_registered_again)",
    "server/observability/otel_probes.py::_agent_marks": f"patch: read again the next period; {_NO_HEAD_INDEX}",
    "server/observability/otel_probes.py::_probe_agent_trusts": "gauge: a deployment total",
    "server/storage/retention_admission.py::_org_backlog": "orgs: the pass runs again; beside retention_restamps",
    "server/storage/retention_overrides.py::fetch_namespace_overrides": "ch_only: the head's writer or reader under Postgres",
    "server/storage/retention_state.py::holds": "patch: the pass runs again; beside retention_restamps (and the org defaults, bound from Postgres)",
    "server/tracker/app/sources.py::_directory_rows": "ch_only: the head's writer or reader under Postgres",
}

# The grants' census: every statement on `loom.namespace_grants`. Under Postgres the head
# holds every row and the copy leaves the ClickHouse rows frozen: no grant read or write
# reaches them but the copy and a user erasure (`copy`); a statement over every table with
# an `org` column (org deletion, the org name probe, the held-bytes count) still sees them,
# naming no table here. So any other ClickHouse statement naming the table runs under
# ClickHouse-only alone; the kinds are those of the registry's census without a mirror.
GRANTS = "loom.namespace_grants"
GRANT_SITES = {
    **GOVERNANCE_SITES,
    **KEYED_HEAD_SITES,
    "server/auth/agents.py::_granted": "ch_only: the head under Postgres",
    "server/auth/aliases.py::held_by_loom_principal": "ch_only: pg_grants.subject_held reads the head under Postgres",
    "server/auth/aliases.py::_ties_in_clickhouse": "ch_only: _ties_in_postgres reads the granted addresses on the head under Postgres",
    "server/auth/aliases.py::_ties_in_postgres": "pg: the head, the addresses granted on some namespaces",
    "server/auth/authz.py::read_grant_role": "ch_only: the head under Postgres",
    "server/auth/ceiling_access.py::namespaces_granted_to_people_or_groups": "ch_only: _PG_GRANTED reads the head under Postgres",
    "server/auth/context.py::_granted_namespaces": "ch_only: the head under Postgres",
    "server/auth/delegation.py::_clickhouse_account": "ch_only: _PG_ACCOUNT reads the heads under Postgres",
    "server/auth/delegation.py::_creator_account": "pg: the heads joined (_PG_ACCOUNT)",
    "server/auth/jit.py::_admission": "ch_only: the head under Postgres",
    "server/auth/jit.py::_ever_granted": "ch_only: the head under Postgres",
    "server/auth/personal_namespace.py::ensure_personal_namespace_cached": "ch_only: the head under Postgres",
    "server/auth/scim.py::_orgs_beyond": "ch_only: the head under Postgres",
    "server/auth/self_signup.py::_write_grant": "mention: the table its governed write classifies",
    "server/auth/self_signup.py::refuse_empowered": "ch_only: the head under Postgres",
    "server/auth/self_signup.py::write": "ch_only: the head under Postgres",
    "server/cli/cell_scan.py::pg_classified": "mention: the Postgres tables a cell scan classifies",
    "server/cli/instance_export.py::_export": "ch_only: the head under Postgres",
    "server/cli/instance_import.py::_held_grants": "ch_only: the head under Postgres",
    "server/cli/instance_import.py::load_target": "ch_only: the head under Postgres",
    "server/code/app/index/maintainers.py::_grant_row": "ch_only: the head under Postgres",
    "server/code/app/index/maintainers.py::_grant_rows": "ch_only: the head under Postgres",
    "server/code/app/index/maintainers.py::_holds_operator_admin": "ch_only: the head under Postgres",
    "server/code/app/index/maintainers.py::_still_admin": "ch_only: the head under Postgres",
    "server/code/app/index/maintainers.py::_write_grants": "ch_only: the head under Postgres",
    "server/code/app/index/maintainers.py::_write_subject": "mention: the table its governed write classifies",
    "server/code/app/index/maintainers.py::holds_own_admin": "ch_only: the head under Postgres",
    "server/code/app/repos.py::_keyed_grants": "ch_only: the head under Postgres",
    "server/code/app/repos.py::_maintained_entries": "ch_only: the head under Postgres",
    "server/core/grant_cache.py::_read": "ch_only: the ranks from the head under Postgres (_read_in_postgres)",
    "server/core/pg_grants.py::_copy_page": "copy: the boot copy",
    "server/core/pg_grants.py::count": "pg: the head's own statements",
    "server/core/pg_grants.py::delete_subject": "pg: the head's own statements",
    "server/core/pg_grants.py::exists": "pg: the head's own statements",
    "server/core/pg_grants.py::page": "copy: the boot copy",
    "server/core/pg_grants.py::person_grants": "pg: the head, one person's grants per spelling, in the reads that call it",
    "server/core/pg_grants.py::put": "pg: the head's own statements",
    "server/core/pg_grants.py::subject_held": "pg: the head's own statements",
    "server/erasure/app/ledger_reads.py::pg_answered_tables": "mention: PG_IN_USE_FROZEN, the legs in_use leaves out under Postgres",
    "server/erasure/app/org_delete.py::_pg_batches": "pg: org deletion's Postgres batches",
    "server/erasure/app/storage_clear.py::_deleted_tables": "mention: the erasure census's step tables",
    "server/erasure/store/census.py::classified_tables": "mention: the erasure census's step tables",
    "server/erasure/store/census.py::content_tables": "mention: the tables a removal path covers",
    "server/erasure/store/org_scope.py::pg_counts": "pg: org deletion's Postgres counts",
    "server/erasure/store/stamped.py::owner_steps": "mention: the erasure census's step tables",
    "server/erasure/store/steps_pg.py::_access_writes": "pg: the failover check's count of later access writes",
    "server/erasure/store/steps_pg.py::pg_holds_namespace": "pg: in_use's Postgres leg",
    "server/erasure/store/steps_pg.py::pg_holds_org": "pg: org_in_use's Postgres leg",
    "server/erasure/store/steps_pg.py::pg_residue": "mention: PG_IN_USE_TABLES, whose grants it skips as no census table",
    "server/erasure/store/steps_principals.py::delete_grant_rows_of_user": "copy: a user erasure's delete, of the copy's frozen rows too under Postgres",
    "server/identity/app/account_admin.py::_carry_revoked": "ch_only: the head under Postgres",
    "server/identity/app/account_admin.py::_grants_under": "ch_only: the head under Postgres",
    "server/identity/app/account_admin.py::_namespaces_granted": "ch_only: the head under Postgres",
    "server/identity/app/admin_users.py::_memberships": "builder: _clickhouse_page",
    "server/identity/app/admin_users.py::_pg_memberships": "pg: the head",
    "server/identity/app/claim_release.py::_release": "ch_only: the head under Postgres",
    "server/identity/app/grants.py::_invitation_gone": "ch_only: the head under Postgres",
    "server/identity/app/identity_reindex.py::reconcile_org": "ch_only: the head under Postgres",
    "server/identity/app/me_callers.py::caller_admin_of": "ch_only: the head under Postgres",
    "server/identity/app/me_callers.py::caller_role_on": "ch_only: the head under Postgres",
    "server/identity/app/me_routes.py::me_sharing_summary": "ch_only: the head under Postgres",
    "server/identity/app/me_service_accounts.py::_listed_clickhouse": "ch_only: the head under Postgres",
    "server/identity/app/namespace.py::_my_standing": "ch_only: the head under Postgres",
    "server/identity/app/namespace.py::_clickhouse_browse": "ch_only: the head under Postgres",
    "server/identity/app/namespace.py::_pg_browse": "pg: the head",
    "server/identity/app/namespace_membership.py::list_namespace_admins": "ch_only: the head under Postgres",
    "server/identity/app/namespace_membership.py::_membership_rows": "ch_only: the head under Postgres",
    "server/identity/app/namespace_snapshot.py::handle_namespace_snapshot": "ch_only: the head under Postgres",
    "server/identity/app/token_grants.py::_live_grants": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::_governed": "mention: the table its governed write classifies",
    "server/identity/store/grants.py::_granted_subjects": "pg: the head",
    "server/identity/store/grants.py::_live_classes": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::_pg_people": "pg: the head",
    "server/identity/store/grants.py::_pg_state": "pg: the head",
    "server/identity/store/grants.py::active_on": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::active_admin_subjects": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::count_active_admins": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::covering": "ch_only: _pg_covering on the head under Postgres",
    "server/identity/store/grants.py::find_active_grant": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::find_any_grant": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::granted_spelling": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::held_by_others": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::lineage_grants": "pg: the head, a collection lineage's live ranks",
    "server/identity/store/grants.py::list_active": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::live_rows_of": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::member_count": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::newest_row": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::pending_to_decide": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::people_page": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::ranked_live_grants": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::reader_counts": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::rows_granted_by": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::stored_spellings": "ch_only: the head under Postgres",
    "server/identity/store/grants.py::write": "ch_only: the head under Postgres",
    "server/identity/store/namespace_census.py::in_use": "ch_only: the live-grant leg, left out under Postgres (pg_answered_tables), where pg_holds_namespace reads the head",
    "server/knowledge/store/connected_accounts.py::_clickhouse_standing": "ch_only: _PG_STANDING reads the heads under Postgres",
    "server/knowledge/store/connected_accounts.py::account_active": "pg: the heads joined (_PG_STANDING)",
    "server/knowledge/store/sources.py::lent_by": "ch_only: the head under Postgres",
    "server/tasks/store/repo.py::list_grant_subjects": "ch_only: the head under Postgres",
    "server/tracker/app/sources.py::_caller_grants": "ch_only: the head under Postgres",
}
GRANT_KINDS = ("pg", "copy", "ch_only", "builder", "mention")

# The groups' and the tree's censuses, as the grants' (`server.core.pg_groups`), but a user
# erasure updates the frozen rows rather than deleting them.
GROUPS = "loom.principal_groups"
GROUP_SITES = {
    **GOVERNANCE_SITES,
    # The groups' head is keyed apart from the ClickHouse table (`TABLE_KEYS` `in_postgres`
    # unset): under Postgres `stored_rows` refuses a group, whose governed write passes the
    # head's row as its stored row, and a replay skips or lists a group's record
    # (`governance_replay.head_store`, `governance_replay.pg_unwritable`).
    "server/core/governance_journal.py::stored_rows": "ch_only: refused under Postgres (refuse_keyed_apart), where scim_groups._write passes the head's row (pg_groups.group) and a replay skips or lists a group's record (head_store, pg_unwritable)",
    "server/core/governance_replay.py::pg_update": "mention: the table's key in the governance inventory, write_pg never updating a group's head (pg_unwritable)",
    "server/auth/sharing.py::_load_groups": "ch_only: _member_groups, _live_groups, pg_groups.listed and pg_groups.members_of read the head under Postgres",
    "server/auth/sharing.py::group_names": "ch_only: the head under Postgres",
    "server/cli/cell_scan.py::pg_classified": "mention: the Postgres tables a cell scan classifies",
    "server/cli/journal_widening.py::ids": "mention: the sets a widening event names in full (_NAMED)",
    "server/cli/journal_widening.py::members": "mention: the sets a widening event names in full or counts (_NAMED, _VALUES)",
    "server/core/pg_groups.py::_copy_group": "copy: the boot copy",
    "server/core/pg_groups.py::display_names": "pg: the head's own statements",
    "server/core/pg_groups.py::group": "pg: the head's own statements",
    "server/core/pg_groups.py::group_page": "pg: the head's own statements",
    "server/core/pg_groups.py::group_values": "mention: the table's name in a refusal",
    "server/core/pg_groups.py::groups_copy_step": "copy: the boot copy",
    "server/core/pg_groups.py::groups_with_members": "pg: the head's own statements",
    "server/core/pg_groups.py::listed": "pg: the head's own statements",
    "server/core/pg_groups.py::member_groups": "pg: the head's own statements",
    "server/core/pg_groups.py::members_of": "pg: the head's own statements",
    "server/core/pg_groups.py::memberships": "pg: the head's own statements",
    "server/core/pg_groups.py::remove_member": "pg: the head's own statements",
    "server/core/pg_groups.py::write_group": "pg: the head's own statements",
    "server/erasure/app/org_delete.py::_pg_batches": "pg: org deletion's Postgres batches",
    "server/erasure/app/storage_clear.py::_deleted_tables": "mention: the erasure census's step tables",
    "server/erasure/store/census.py::classified_tables": "mention: the erasure census's step tables",
    "server/erasure/store/census.py::content_tables": "mention: the tables a removal path covers",
    "server/erasure/store/org_scope.py::pg_counts": "pg: org deletion's Postgres counts",
    "server/erasure/store/stamped.py::owner_steps": "mention: the erasure census's step tables",
    "server/erasure/store/steps_pg.py::_access_writes": "pg: the failover check's count of later access writes",
    "server/erasure/store/steps_pg.py::pg_holds_org": "pg: org_in_use's Postgres leg",
    "server/erasure/store/steps_principals.py::groups_of_user": "ch_only: the head under Postgres",
    "server/erasure/store/steps_principals.py::remove_from_frozen_groups": "copy: a user erasure's update of the copy's frozen rows under Postgres",
    "server/erasure/store/steps_principals.py::remove_from_group": "ch_only: the head under Postgres",
    "server/identity/app/scim_groups.py::_stored_version": "ch_only: Postgres versions the row under its lock",
    "server/identity/app/scim_groups.py::_write": "mention: the table its governed write classifies",
    "server/identity/app/scim_groups.py::fetch_group": "ch_only: the head under Postgres",
    "server/identity/app/scim_groups.py::list_groups": "ch_only: the head under Postgres",
    "server/identity/app/scim_groups.py::write": "ch_only: the head under Postgres",
    "server/insights/store/cost.py::scan_source": "ch_only: the head's memberships, sent beside the statement under Postgres (scan_table)",
}
MEMBERS = "loom.principal_group_members"
MEMBER_SITES = {
    "server/cli/cell_scan.py::pg_classified": "mention: the Postgres tables a cell scan classifies",
    "server/core/governance_journal.py::_pg_targets": "mention: the Postgres heads the governance guard checks",
    "server/core/governance_journal.py::refuse_keyed_apart": "mention: the Postgres heads (PG_GOVERNANCE_TABLES), by which it refuses a head keyed apart under Postgres",
    "server/core/governance_replay.py::head_store": "mention: the Postgres heads (PG_GOVERNANCE_TABLES), where a replay finds the table's head",
    "server/core/pg_groups.py::_copy_group": "copy: the boot copy",
    "server/core/pg_groups.py::group": "pg: the head's own statements",
    "server/core/pg_groups.py::group_page": "pg: the head's own statements",
    "server/core/pg_groups.py::groups_with_members": "pg: the head's own statements",
    "server/core/pg_groups.py::listed": "pg: the head's own statements",
    "server/core/pg_groups.py::member_groups": "pg: the head's own statements",
    "server/core/pg_groups.py::members_of": "pg: the head's own statements",
    "server/core/pg_groups.py::memberships": "pg: the head's own statements",
    "server/core/pg_groups.py::remove_member": "pg: the head's own statements",
    "server/core/pg_groups.py::write_group": "pg: the head's own statements",
    "server/erasure/app/org_delete.py::_pg_batches": "pg: org deletion's Postgres batches",
    "server/erasure/store/org_scope.py::pg_counts": "pg: org deletion's Postgres counts",
    "server/erasure/store/steps_pg.py::_access_writes": "pg: the failover check's count of later access writes",
}
COLLECTIONS = "loom.collections"
COLLECTION_SITES = {
    **GOVERNANCE_SITES,
    **KEYED_HEAD_SITES,
    "server/auth/sharing.py::tree_rows": "ch_only: the head under Postgres",
    "server/cli/cell_scan.py::pg_classified": "mention: the Postgres tables a cell scan classifies",
    "server/core/pg_groups.py::_copy_collection": "copy: the boot copy",
    "server/core/pg_groups.py::children": "pg: the head's own statements",
    "server/core/pg_groups.py::collection": "pg: the head's own statements",
    "server/core/pg_groups.py::collection_values": "mention: the table's name in a refusal",
    "server/core/pg_groups.py::collections_copy_step": "copy: the boot copy",
    "server/core/pg_groups.py::forget_owner": "pg: the head's own statements",
    "server/core/pg_groups.py::owned": "pg: the head's own statements",
    "server/core/pg_groups.py::tree_rows": "pg: the head's own statements",
    "server/core/pg_groups.py::write_collections": "pg: the head's own statements",
    "server/erasure/app/ledger_reads.py::pg_answered_tables": "mention: PG_IN_USE_FROZEN, the legs in_use leaves out under Postgres",
    "server/erasure/app/org_delete.py::_pg_batches": "pg: org deletion's Postgres batches",
    "server/erasure/app/storage_clear.py::_deleted_tables": "mention: the erasure census's step tables",
    "server/erasure/store/census.py::classified_tables": "mention: the erasure census's step tables",
    "server/erasure/store/census.py::content_tables": "mention: the tables a removal path covers",
    "server/erasure/store/org_scope.py::pg_counts": "pg: org deletion's Postgres counts",
    "server/erasure/store/stamped.py::owner_steps": "mention: the erasure census's step tables",
    "server/erasure/store/steps_pg.py::_access_writes": "pg: the failover check's count of later access writes",
    "server/erasure/store/steps_pg.py::pg_holds_namespace": "pg: in_use's Postgres leg",
    "server/erasure/store/steps_pg.py::pg_holds_org": "pg: org_in_use's Postgres leg",
    "server/erasure/store/steps_pg.py::pg_residue": "mention: PG_IN_USE_TABLES, whose tree rows it skips as no census table",
    "server/erasure/store/steps_principals.py::collections_created_by": "ch_only: the heads under Postgres",
    "server/erasure/store/steps_principals.py::forget_collection_owner_by_user": "ch_only: the heads under Postgres",
    "server/erasure/store/steps_principals.py::forget_frozen_owner": "copy: a user erasure's update of the copy's frozen rows under Postgres",
    "server/identity/store/collections.py::children": "ch_only: the head under Postgres",
    "server/identity/store/collections.py::fetch": "ch_only: the head under Postgres",
    "server/identity/store/collections.py::run": "ch_only: the head under Postgres",
    "server/identity/store/collections.py::stored_version": "ch_only: Postgres versions the row under its lock",
    "server/identity/store/collections.py::write_rows": "mention: the table its governed write classifies",
    "server/identity/store/namespace_census.py::in_use": "ch_only: the live-collection leg, left out under Postgres (pg_answered_tables), where pg_holds_namespace reads the head",
}
# Every census of a head with no mirror, by its table.
HEADS = {
    GRANTS: GRANT_SITES,
    GROUPS: GROUP_SITES,
    MEMBERS: MEMBER_SITES,
    COLLECTIONS: COLLECTION_SITES,
}

# The scans that may leave out the orgs owing a registry delivery: their work for such an
# org waits for a later pass, and leaving it out admits, deletes, keeps and records nothing
# for good.
SKIP = {site for site, entry in SITES.items() if entry.startswith("skip:")}
SKIP_SITES = {
    "server/knowledge/store/conversations.py::titler_candidates",
    "server/memory/app/entity_communities.py::_opted_in_namespaces",
    "server/memory/app/entity_communities.py::_walked_namespaces",
    "server/memory/app/period_digest.py::_fetch_namespaces",
    "server/memory/store/conflict_resolver.py::owed_rows",
    "server/memory/store/conflict_resolver.py::queued_namespaces",
    "server/memory/store/conflict_resolver.py::unjudged_conflicted_rows",
    "server/memory/store/profile_schemas.py::list_active",
    "server/memory/workers/profile_consolidation.py::run_pass",
}

# A `ch_only` function that does not branch itself, and every function that calls it, each
# with a mode branch of its own or of the function `BRANCH_FROM` names for it.
BRANCHED_BY: dict[str, tuple[str, ...]] = {
    "server/auth/alias_rows.py::_accounts_in_clickhouse": (
        "server/auth/alias_rows.py::_account_holders",
        "server/auth/alias_rows.py::_handles",
        "server/auth/alias_rows.py::_read_for_check",
        "server/auth/alias_rows.py::admitted",
        "server/auth/alias_rows.py::persons_of",
    ),
    "server/auth/aliases.py::_rows_in_clickhouse": ("server/auth/aliases.py::_rows",),
    "server/auth/aliases.py::_ties_in_clickhouse": ("server/auth/aliases.py::_tie_rows",),
    "server/auth/context.py::_granted_namespaces": (
        "server/auth/context.py::resolve_my_namespaces",
        "server/auth/context.py::_delegated_namespaces",
    ),
    "server/auth/delegation.py::_clickhouse_account": (
        "server/auth/delegation.py::_creator_account",
    ),
    "server/knowledge/store/connected_accounts.py::_clickhouse_standing": (
        "server/knowledge/store/connected_accounts.py::account_active",
    ),
    "server/cli/cell_scim.py::_page_sql": ("server/cli/cell_scim.py::_page",),
    "server/identity/app/me_service_accounts.py::_listed_clickhouse": (
        "server/identity/app/me_service_accounts.py::me_service_accounts_list",
    ),
    "server/identity/app/namespace.py::_clickhouse_browse": (
        "server/identity/app/namespace.py::handle_namespace_browse",
    ),
    "server/identity/app/namespace.py::_listed_in_clickhouse": (
        "server/identity/app/namespace.py::handle_namespace_list",
    ),
    "server/identity/app/namespace_classification.py::_org_rows": (
        "server/identity/app/namespace_classification.py::restricted_set",
    ),
    "server/identity/app/namespace_classification.py::_orgs_rows": (
        "server/identity/app/namespace_classification.py::restricted_sets",
    ),
    "server/identity/store/namespaces.py::unclaimed_rows": (
        "server/identity/app/agent_claim.py::_proven",
    ),
    "server/knowledge/store/sources.py::_failing_sources_sql": (
        "server/knowledge/store/sources.py::failing_sources",
    ),
    "server/knowledge/store/sources.py::_notice_waiting_sql": (
        "server/knowledge/store/sources.py::notice_waiting_sources",
    ),
    "server/knowledge/store/sources.py::_org_page_sql": (
        "server/knowledge/store/sources.py::org_sources_page",
    ),
    "server/knowledge/store/sources.py::_org_totals_sql": (
        "server/knowledge/store/sources.py::org_sources_totals",
    ),
    "server/observability/budget.py::spend_sql": ("server/observability/budget.py::_read",),
    "server/erasure/store/steps_principals.py::retire_personal_collection_by_user": (
        "server/erasure/app/saga_steps.py::_step_retire_personal_collection_by_user",
    ),
    "server/identity/store/namespace_census.py::in_use": (
        "server/identity/app/directory.py::in_use",
    ),
    "server/erasure/store/steps_principals.py::groups_of_user": (
        "server/erasure/app/saga_steps.py::_step_remove_from_groups_by_user",
    ),
    "server/erasure/store/steps_principals.py::remove_from_group": (
        "server/erasure/app/saga_steps.py::_step_remove_from_groups_by_user",
    ),
    "server/erasure/store/steps_principals.py::collections_created_by": (
        "server/erasure/app/saga_steps.py::_step_forget_collection_owner_by_user",
    ),
    "server/erasure/store/steps_principals.py::forget_collection_owner_by_user": (
        "server/erasure/app/saga_steps.py::_step_forget_collection_owner_by_user",
    ),
    "server/auth/sharing.py::_load_groups": (
        "server/auth/sharing.py::groups_of",
        "server/auth/sharing.py::groups_with_members",
        "server/auth/sharing.py::listed_in",
        "server/auth/sharing.py::members_by_group",
    ),
    "server/identity/app/scim_groups.py::_stored_version": (
        "server/identity/app/scim_groups.py::create_group",
    ),
    "server/identity/store/collections.py::stored_version": (
        "server/identity/app/collections.py::_write_new",
    ),
}

# A caller listed in `BRANCHED_BY` whose mode branch lives in the function it calls for the
# statement's arguments.
BRANCH_FROM: dict[str, str] = {
    "server/identity/app/directory.py::in_use": (
        "server/erasure/app/ledger_reads.py::pg_answered_tables"
    ),
}

KINDS = ("orgs", "patch", "skip", "pg", "copy", "ch_only", "gauge", "builder", "mention")
_SQL = re.compile(r"\b(SELECT|INSERT|FROM|INTO|JOIN|UPDATE|DELETE|TABLE|EXCHANGE)\b")


def _names_table(text: str, table: str) -> bool:
    named = re.search(re.escape(table) + r"(?!\w)", text)
    return bool(named) and (bool(_SQL.search(text)) or text.strip() in (table, table + " FINAL"))


@functools.cache
def _modules() -> dict[str, ast.Module]:
    return {
        p.relative_to(ROOT).as_posix(): ast.parse(p.read_text())
        for p in sorted((ROOT / "server").rglob("*.py"))
    }


@functools.cache
def _docstrings(tree: ast.AST) -> set[int]:
    out = set()
    for node in ast.walk(tree):
        kinds = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        if isinstance(node, kinds) and node.body and isinstance(node.body[0], ast.Expr):
            out.add(id(node.body[0].value))
    return out


def _literal(node: ast.AST, docs: set[int], table: str) -> bool:
    return any(
        isinstance(n, ast.Constant)
        and isinstance(n.value, str)
        and id(n) not in docs
        and _names_table(n.value, table)
        for n in ast.walk(node)
    )


def _module_name(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


def _imports(tree: ast.Module, by_name: dict[str, str]) -> dict[str, tuple[str, str | None]]:
    """Each name a module imports from a server module: (that module's path, the constant
    it names), or (the imported module's path, None) for a module."""
    out: dict[str, tuple[str, str | None]] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module in by_name:
            for alias in node.names:
                sub = f"{node.module}.{alias.name}"
                local = alias.asname or alias.name
                if sub in by_name:
                    out[local] = (by_name[sub], None)
                else:
                    out[local] = (by_name[node.module], alias.name)
    return out


def _constants(modules: dict[str, ast.Module], table: str) -> Callable[[str, ast.AST], bool]:
    """Whether a node of a module refers to a constant whose value names `table`, through
    other constants of its own or imported ones too."""
    by_name = {_module_name(p): p for p in modules}
    imports = {p: _imports(t, by_name) for p, t in modules.items()}
    found: dict[str, set[str]] = {p: set() for p in modules}

    def refers(path: str, node: ast.AST) -> bool:
        for n in ast.walk(node):
            if isinstance(n, ast.Name):
                if n.id in found[path]:
                    return True
                source, name = imports[path].get(n.id, ("", None))
                if name is not None and name in found.get(source, set()):
                    return True
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
                source, name = imports[path].get(n.value.id, ("", ""))
                if name is None and n.attr in found.get(source, set()):
                    return True
        return False

    changed = True
    while changed:
        changed = False
        for path, tree in modules.items():
            docs = _docstrings(tree)
            for node in tree.body:
                if not isinstance(node, ast.Assign | ast.AnnAssign) or node.value is None:
                    continue
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if not isinstance(target, ast.Name) or target.id in found[path]:
                        continue
                    if _literal(node.value, docs, table) or refers(path, node.value):
                        found[path].add(target.id)
                        changed = True
    return refers


def _functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]


def _own_nodes(fn: ast.AST) -> list[ast.AST]:
    """`fn`'s nodes but those of the functions defined inside it."""
    inner = {id(n) for f in _functions(fn) if f is not fn for n in ast.walk(f)}
    return [n for n in ast.walk(fn) if id(n) not in inner]


def _calls(nodes: list[ast.AST], owner: str, attr: str) -> list[ast.Call]:
    return [
        n
        for n in nodes
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == attr
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == owner
    ]


@functools.cache
def _sites(table: str = TABLE) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    modules = _modules()
    refers = _constants(modules, table)
    out = {}
    for path, tree in modules.items():
        docs = _docstrings(tree)
        for fn in _functions(tree):
            nodes = _own_nodes(fn)
            named = any(
                isinstance(n, ast.Constant)
                and isinstance(n.value, str)
                and id(n) not in docs
                and _names_table(n.value, table)
                for n in nodes
            )
            through = any(refers(path, n) for n in nodes if isinstance(n, ast.Name | ast.Attribute))
            scoped = table == TABLE and (
                _calls(nodes, "pg_registry", "patching") or _calls(nodes, "pg_registry", "skipping")
            )
            if named or through or scoped:
                out[f"{path}::{fn.name}"] = fn
    return out


def _branches(site: str) -> bool:
    """Whether `site`'s function calls `pg.enabled()`; its docstring does not count."""
    path, name = site.split("::")
    (fn,) = [f for f in _functions(_modules()[path]) if f.name == name]
    return bool(_calls(list(ast.walk(fn)), "pg", "enabled"))


@functools.cache
def _text(path: str) -> str:
    return (ROOT / path).read_text()


def _callers(site: str) -> set[str]:
    """The functions of server/ that name `site`'s function: in its own module, imported by
    name, or as an attribute of its module imported by name. A name outside any function
    counts as `<module>`."""
    path, name = site.split("::")
    module = _module_name(path)
    out: set[str] = set()
    for p, tree in _modules().items():
        if name not in _text(p):
            continue
        names = {name} if p == path else set()
        modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if node.module == module and alias.name == name:
                        names.add(alias.asname or name)
                    elif f"{node.module}.{alias.name}" == module:
                        modules.add(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                modules |= {a.asname for a in node.names if a.name == module and a.asname}
        for owner, label in [(tree, "<module>"), *((fn, fn.name) for fn in _functions(tree))]:
            for n in _own_nodes(owner):
                if (isinstance(n, ast.Name) and n.id in names) or (
                    isinstance(n, ast.Attribute)
                    and n.attr == name
                    and isinstance(n.value, ast.Name)
                    and n.value.id in modules
                ):
                    out.add(f"{p}::{label}")
    return out


@pytest.mark.parametrize("table, sites", [(TABLE, SITES), *HEADS.items()])
def test_every_statement_on_a_moved_table_is_listed(table: str, sites: dict[str, str]) -> None:
    found = set(_sites(table))
    assert sorted(found - sites.keys()) == [], (
        f"a function reads or writes {table}: list it in its census with how it reads "
        "under the Postgres authority"
    )
    assert sorted(sites.keys() - found) == [], "a census entry names no such statement"


@pytest.mark.parametrize(
    "kinds, sites", [(KINDS, SITES), *((GRANT_KINDS, sites) for sites in HEADS.values())]
)
def test_each_entry_names_a_known_kind(kinds: tuple[str, ...], sites: dict[str, str]) -> None:
    for site, entry in sites.items():
        assert entry.split(":", 1)[0] in kinds, site


def test_each_mirror_read_declares_its_scope() -> None:
    sites = _sites()
    for site, entry in SITES.items():
        kind = entry.split(":", 1)[0]
        nodes = _own_nodes(sites[site])
        if kind == "orgs":
            declared = [
                c
                for c in _calls(nodes, "pg_mirrors", "reading")
                if c.args and "pg_mirrors.orgs(" in ast.unparse(c.args[0])
            ]
        elif kind in ("patch", "skip"):
            helper = "patching" if kind == "patch" else "skipping"
            declared = _calls(nodes, "pg_registry", helper)
        else:
            continue
        assert declared, f"{site} is listed as {kind} but declares no such scope"


def _strings(value: object) -> list[str]:
    """A constant's text: a string, or the strings a dict, list or tuple holds."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    return [v for v in value if isinstance(v, str)] if isinstance(value, list | tuple) else []


def _read_text(site: str) -> str:
    """What a site's statements are built from: its source and that of the functions of its
    module it calls, and the text of the constants these name, their module's own or
    imported."""
    path = site.split("::")[0]
    module = importlib.import_module(_module_name(path))
    fn = _sites()[site]
    called = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
    texts: list[str] = []
    for f in [fn, *(f for f in _functions(_modules()[path]) if f.name in called)]:
        texts.append(ast.unparse(f))
        scope = dict(vars(module))
        for n in ast.walk(f):
            if isinstance(n, ast.ImportFrom) and n.module and not n.level:
                source = importlib.import_module(n.module)
                scope.update({a.asname or a.name: getattr(source, a.name, None) for a in n.names})
        for n in ast.walk(f):
            if isinstance(n, ast.Name):
                texts += _strings(scope.get(n.id))
            elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
                texts += _strings(getattr(scope.get(n.value.id), n.attr, None))
    return "\n".join(texts)


def _beside(reason: str) -> list[str]:
    """The tables a `beside ...` reason names, its parenthesised notes left out."""
    listed = re.sub(r"\s*\([^)]*\)", "", reason).removeprefix("beside ")
    return [t for t in re.split(r",\s*|\s+and\s+", listed) if t]


def test_each_mirror_read_says_why_it_is_not_on_the_head() -> None:
    for site, entry in SITES.items():
        kind, _, rest = entry.partition(":")
        answer, _, reason = (part.strip() for part in rest.partition(";"))
        if kind in ("orgs", "patch", "skip"):
            assert answer and reason, (
                f"{site} reads the mirror: a read of loom.namespaces alone reads the head, "
                "so its entry says what keeps it on the mirror after a ';'"
            )
        if site in OWN_REASON:
            assert reason == OWN_REASON[site], site
        elif reason:
            assert reason.startswith("beside "), (
                f"{site}: only an OWN_REASON site stays on the mirror for a reason other than "
                "the ClickHouse tables it reads beside"
            )
            text = _read_text(site)
            for table in _beside(reason):
                assert re.search(rf"\bloom\.{table}(?!\w)", text), (
                    f"{site} says it reads beside {table}, but no statement of it names "
                    f"loom.{table}"
                )


def test_the_skip_list_is_closed() -> None:
    assert SKIP == SKIP_SITES, (
        "only a scan whose deferral admits, deletes, keeps and records nothing for good "
        "skips the orgs owing a delivery; any other read with no org declares patch"
    )


@pytest.mark.parametrize("sites", [SITES, *HEADS.values()])
def test_a_clickhouse_only_statement_runs_behind_a_mode_branch(sites: dict[str, str]) -> None:
    for site, entry in sites.items():
        if not entry.startswith("ch_only:"):
            continue
        for caller in BRANCHED_BY.get(site, (site,)):
            branch = BRANCH_FROM.get(caller, caller)
            assert _branches(branch), site
            if branch != caller:
                assert caller in _callers(branch), site


def test_branched_by_lists_every_caller() -> None:
    ch_only = {
        site
        for sites in [SITES, *HEADS.values()]
        for site, entry in sites.items()
        if entry.startswith("ch_only:")
    }
    assert sorted(BRANCHED_BY.keys() - ch_only) == [], "a BRANCHED_BY entry names no ch_only site"
    found = {site: sorted(_callers(site)) for site in BRANCHED_BY}
    listed = {site: sorted(callers) for site, callers in BRANCHED_BY.items()}
    assert found == listed, (
        "BRANCHED_BY must list exactly the callers of each function: an unlisted caller with "
        "no mode branch would run its ClickHouse-only statement under Postgres"
    )
    callers = set().union(*BRANCHED_BY.values())
    assert sorted(BRANCH_FROM.keys() - callers) == [], "a BRANCH_FROM entry names no listed caller"
