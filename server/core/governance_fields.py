"""The governance inventory: which column changes of which tables widen or restrict access,
and the pure classification of one write by them.

A governance table holds a grant, a policy, a limit or a revocation. Each of its columns is
governed, with a rule saying whether a committed value restricts or widens access
(`GOVERNED_FIELDS`), or ordinary, with the reason it governs nothing (`ORDINARY_FIELDS`).
A row whose key marks it as another kind of row takes that kind's rules (`ROW_KINDS`).
`classify` compares a key's stored row with the row a write commits and returns the
restrictive and the widening fields of that one change; `governance_journal.governed_write`
writes them as at most two outbox records around the write. A field in neither list, a
write-once column changed in place, or a value a `per_value` rule does not list is a
classification error, which the journal's guard counts (tests/unit/test_governance_fields.py
ties both lists to `schemas/schema.sql`).

No I/O: core and the standard library only.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, Literal

from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.core.environment_tier import TIERS
from server.core.field_classes import FIELD_CLASSES_MIGRATION
from server.core.ifc import HOLD_COLUMNS_MIGRATION
from server.core.label_scope import (
    LABEL_MIGRATION,
    LABEL_READER_MIGRATION,
    PER_ITEM_MIGRATION,
)

Effect = Literal["restrictive", "widening"]
FiledOn = Literal["namespace", "org", "deployment"]
FieldKind = Literal[
    "rank",
    "per_value",
    "set_diff",
    "limit",
    "flag_on_restrictive",
    "flag_off_restrictive",
    "presence",
    "any_restrictive",
    "parent_reach",
]

# The ClickHouse migration that created the outbox, from which a build writes records:
# `machines.fleet_at(ch, OUTBOX_MIGRATION)` holds once every live replica runs it
# (`instances.schema_version` counts ClickHouse migrations). Every inventory entry is
# covered from it.
OUTBOX_MIGRATION: Final = 279
# The namespace writer rule must be enforced on every live replica before it can be set.
WRITER_PROPOSALS_MIGRATION: Final = 411
# The broadest place a record is filed wins when one change holds fields of several.
_FILED_ORDER: Final[tuple[FiledOn, ...]] = ("namespace", "org", "deployment")


@dataclass(frozen=True)
class FieldRule:
    """How a committed value of one governed field is journalled.

    A field named "" is the row itself: its creation (no stored row) and its removal (no
    committed row). With `json_path` the field is a key inside a JSON column: the first
    item names the column, each later one a key, and a string met on the way is decoded
    as JSON again. A field reads as `default` on a side with no row, so a new row records
    only what differs from the column default. With `live_when` the field counts only
    while each named column holds the value, or one of the values of a tuple, and reads as
    absent otherwise (a grant's role while the grant is active)."""

    kind: FieldKind
    filed_on: FiledOn
    redo: str = ""  # the op or route that makes a widening change again
    no_redo: str = ""  # a rule that can widen with no `redo`: why no op makes it again
    order: tuple[str, ...] = ()  # rank: least access first; another value, or none, below
    # per_value: each value's effect: None records nothing, and "both" is a value another
    # rule resolves (a namespace's `inherit` follows its org), so a change to it records
    # both. A committed value it does not list is a classification error (`classify`). A
    # word, or a number for a column that stores one.
    values: Mapping[str | int, Effect | Literal["both"] | None] = field(default_factory=dict)
    lower_restricts: bool = True  # limit: a lower value restricts (else a higher one)
    unlimited: tuple[Any, ...] = (None,)  # limit: the values that mean no limit
    set_restricts: bool = True  # presence: setting restricts (else setting widens)
    added_restricts: bool = False  # set_diff: an added member restricts, a removed widens
    # set_diff: an empty set bounds nothing, the widest value, so its first member
    # restricts and the last one removed widens
    empty_widest: bool = False
    items: Literal["", "json_pairs", "jwks", "comma"] = ""  # set_diff: how members parse
    json_path: tuple[str, ...] = ()
    default: Any = None
    live_when: Mapping[str, Any] = field(default_factory=dict)
    carries_row: bool = False  # "": the record holds the row's columns `_carried` names
    since: int = OUTBOX_MIGRATION
    # per_value: the field says what kind of row this is, so a new row records its value's
    # effect, a restriction too, as a row rule would (a consent table's grant or opt-out).
    row_kind: bool = False
    # per_value: the op that makes a committed value again, where `redo` is not it.
    redo_by_value: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class TableKey:
    """A governance table's key, the ClickHouse type of each key column (for the stored-row
    read), whether the table is a Postgres head under the Postgres authority, and the
    DEFAULT of each governed or write-once column whose DEFAULT is not its type's empty
    value: what an insert that omits the column commits (tests/unit/test_governance_fields.py
    ties the key and the defaults to `schemas/schema.sql`)."""

    columns: tuple[tuple[str, str], ...]
    in_postgres: bool = False
    defaults: Mapping[str, Any] = field(default_factory=dict)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.columns)


_GRANT_ROLES: Final = ("viewer", "writer", "admin")
# The exclusion rule kinds of a source (`server.knowledge.domain.source_rules.RULE_KINDS`):
# a rule of one keeps the items it matches out; a profile rule only shapes what is derived.
EXCLUSION_RULE_KINDS: Final = (
    "title_contains",
    "participant",
    "meeting",
    "occurrence",
    "thread",
    "document",
    "author",
    "label",
    "container",
    "path_prefix",
    "min_length",
)
_UNSET: Final = (None, 0)


_NS_REDO = "namespace.register"
_SA_REDO = "/v1/me/service_accounts.create"
_BOT_REDO = "/v1/admin/bots.create"
# The ClickHouse migration that adds a bot's flag columns, the one constant naming it
# (schemas/migrations/321_bot_flags.sql; tests/unit/test_bot_flags.py ties it to the file).
BOT_FLAG_COLUMNS_MIGRATION: Final = 321
_SETTINGS_REDO = "/v1/admin/settings.set"
# A crawled source's next pass writes its memberships again; an identity turn writes them
# within half the source's bound unasked.
_GROUPS_REDO = "knowledge.source.sync_now"
_CONSENT_REDO = "delegation.grant"
_GROUP_CONSENT_REDO = "delegation.admin_consent.set"
# schemas/migrations/335_delegation_consents.sql, which creates the consents table.
_CONSENTS_SINCE: Final = 335
# schemas/migrations/351_group_consents.sql, which adds a consent's kind, group and approver.
_CONSENT_KINDS_SINCE: Final = 351
# schemas/migrations/357_consent_audiences.sql, which adds a consent's audiences column.
_CONSENT_AUDIENCES_SINCE: Final = 357
# schemas/migrations/339_branch_inheritance.sql, which adds a branch's inheritance column.
_INHERITANCE_SINCE: Final = 339
# schemas/migrations/354_repo_audience.sql, which creates the repository audience table.
_REPO_AUDIENCE_SINCE: Final = 354
# schemas/migrations/365_source_pause_gate.sql, from which a native source's pause is stored.
_SOURCE_PAUSE_SINCE: Final = 365
_LABELS = "loom.namespace_label_settings"
# schemas/migrations/416_grant_expiry.sql, which adds a grant's expiry.
_GRANT_EXPIRY_SINCE: Final = 416
# schemas/migrations/424_knowledge_source_tier.sql, which adds a source's tier columns.
_SOURCE_TIER_SINCE: Final = 424
_LIVE_GRANT = {"status": "active", "revoked_at": None}
_OPEN_INVITE = {"state": "open"}
_EXCLUSION = {"kind": EXCLUSION_RULE_KINDS}


def _bot_flag(
    kind: FieldKind, *, since: int = BOT_FLAG_COLUMNS_MIGRATION, **rule: Any
) -> FieldRule:
    """A bot flag column's rule: filed on the bot's org, journalled from its migration."""
    return FieldRule(kind, "org", _BOT_REDO, since=since, **rule)


GOVERNED_FIELDS: Final[Mapping[tuple[str, str], FieldRule]] = {
    # -- grants: a live grant is active with no revocation stamp
    ("loom.namespace_grants", "status"): FieldRule(
        "per_value",
        "namespace",
        "grants.create",
        values={"active": "widening", "revoked": "restrictive", "pending": None},
        default="active",
    ),
    ("loom.namespace_grants", "revoked_at"): FieldRule("presence", "namespace", "grants.create"),
    ("loom.namespace_grants", "role"): FieldRule(
        "rank", "namespace", "grants.create", order=_GRANT_ROLES, default="", live_when=_LIVE_GRANT
    ),
    # A class listed lets the subject read the values of the fields declaring it; a
    # revocation lists none, so it reads as each class removed.
    ("loom.namespace_grants", "field_classes"): FieldRule(
        "set_diff", "namespace", "grants.create", since=FIELD_CLASSES_MIGRATION
    ),
    # An earlier expiry restricts; none is no limit.
    ("loom.namespace_grants", "expires_at"): FieldRule(
        "limit", "namespace", "grants.create", live_when=_LIVE_GRANT, since=_GRANT_EXPIRY_SINCE
    ),
    # -- namespaces
    ("loom.namespaces", "visibility"): FieldRule(
        "per_value",
        "namespace",
        _NS_REDO,
        values={"private": "restrictive", "public": "widening"},
        default="private",
    ),
    # `inherit` follows the org's policy, which may be either.
    ("loom.namespaces", "join_policy"): FieldRule(
        "per_value",
        "namespace",
        _NS_REDO,
        values={
            "closed": "restrictive",
            "approval": "restrictive",
            "open": "widening",
            "inherit": "both",
        },
        default="inherit",
    ),
    ("loom.namespaces", "requires_approval"): FieldRule(
        "flag_on_restrictive", "namespace", _NS_REDO, default=False
    ),
    ("loom.namespaces", "password_hash"): FieldRule("presence", "namespace", _NS_REDO, default=""),
    ("loom.namespaces", "classification"): FieldRule(
        "per_value",
        "namespace",
        _NS_REDO,
        values={"restricted": "restrictive", "standard": "widening"},
        default="standard",
    ),
    ("loom.namespaces", "daily_cost_cap_usd"): FieldRule(
        "limit", "namespace", _NS_REDO, unlimited=_UNSET, default=0
    ),
    ("loom.namespaces", "daily_user_cost_cap_usd"): FieldRule(
        "limit", "namespace", _NS_REDO, unlimited=_UNSET, default=0
    ),
    ("loom.namespaces", "retention_days"): FieldRule(
        "limit", "namespace", _NS_REDO, unlimited=_UNSET, default=0
    ),
    ("loom.namespaces", "active"): FieldRule(
        "flag_off_restrictive", "namespace", _NS_REDO, default=True
    ),
    # -- a namespace's label settings, written once every replica applies default labels:
    # a namespace added to the default label restricts who reads the rows, a bot added to
    # working_for widens what its writes read as; declassify_role by its class, as the
    # label settings journal it. A collection's are made again by collection.settings_set,
    # since namespace.register refuses a collection's name (the journal page says so).
    (_LABELS, "default_label"): FieldRule(
        "set_diff", "namespace", _NS_REDO, added_restricts=True, since=LABEL_READER_MIGRATION
    ),
    (_LABELS, "working_for"): FieldRule(
        "set_diff", "namespace", _NS_REDO, since=LABEL_READER_MIGRATION
    ),
    (_LABELS, "declassify_role"): FieldRule(
        "per_value",
        "namespace",
        _NS_REDO,
        values={"admin": "restrictive", "group": "widening"},
        default="admin",
        since=LABEL_READER_MIGRATION,
    ),
    (_LABELS, "label_person_writes"): FieldRule(
        "flag_on_restrictive", "namespace", _NS_REDO, default=False, since=LABEL_READER_MIGRATION
    ),
    (_LABELS, "declassify_review"): FieldRule(
        "flag_on_restrictive", "namespace", _NS_REDO, default=False, since=LABEL_READER_MIGRATION
    ),
    ("loom.namespaces", "owner_email"): FieldRule("any_restrictive", "namespace", default=""),
    ("loom.namespaces", "conversation_logging_enabled"): FieldRule(
        "flag_off_restrictive", "namespace", _NS_REDO, default=False
    ),
    ("loom.namespaces", "capture_generation_io"): FieldRule(
        "flag_off_restrictive", "namespace", _NS_REDO, default=False
    ),
    ("loom.namespaces", "released_aliases"): FieldRule("set_diff", "namespace", _NS_REDO),
    # `people` keeps agents from changing what a person pinned or verified.
    ("loom.namespaces", "memory_protection"): FieldRule(
        "per_value",
        "namespace",
        _NS_REDO,
        values={"people": "restrictive", "": "widening"},
        default="",
        since=HOLD_COLUMNS_MIGRATION,
    ),
    ("loom.namespaces", "writer_proposals"): FieldRule(
        "per_value",
        "namespace",
        _NS_REDO,
        values={"required": "restrictive", "": "widening"},
        default="",
        since=WRITER_PROPOSALS_MIGRATION,
    ),
    # -- legal holds: a hold keeps rows from deletion
    ("loom.legal_holds", ""): FieldRule(
        "presence", "namespace", "knowledge.legal_hold.release", live_when={"state": "active"}
    ),
    ("loom.legal_holds", "state"): FieldRule(
        "per_value",
        "namespace",
        "knowledge.legal_hold.release",
        values={"active": "restrictive", "released": "widening"},
    ),
    ("loom.legal_holds", "targets"): FieldRule(
        "set_diff", "namespace", "knowledge.legal_hold.update", added_restricts=True
    ),
    # -- revocations
    ("loom.revoked_tokens", ""): FieldRule(
        "presence",
        "deployment",
        no_redo="a revocation is deleted only past its token's expiry, which then refuses it",
    ),
    ("loom.revoked_tokens", "issued_before"): FieldRule(
        "limit",
        "deployment",
        lower_restricts=False,
        no_redo="no op lowers a cutoff (`/v1/admin/revoke_subject` only ever moves it later)",
    ),
    # -- collections
    ("loom.collections", "deleted"): FieldRule(
        "flag_on_restrictive", "namespace", "collection.create", default=False
    ),
    ("loom.collections", "parent"): FieldRule(
        "parent_reach", "namespace", "collection.move", default=""
    ),
    ("loom.collections", "owner"): FieldRule("any_restrictive", "namespace", default=""),
    # -- source exclusion rules
    ("loom.knowledge_source_rules", ""): FieldRule(
        "presence", "namespace", "knowledge.source.set_rules", live_when=_EXCLUSION
    ),
    ("loom.knowledge_source_rules", "removed_at"): FieldRule(
        "presence",
        "namespace",
        "knowledge.source.set_rules",
        set_restricts=False,
        live_when=_EXCLUSION,
    ),
    # -- sources: `namespace` serves every item to every reader of the collection;
    # `mirrored` and `observed` each admit a reader per item
    ("loom.knowledge_sources", "access"): FieldRule(
        "per_value",
        "namespace",
        "knowledge.source.update",
        values={"mirrored": "restrictive", "namespace": "widening", "observed": "restrictive"},
        default="namespace",
    ),
    ("loom.knowledge_sources", "active"): FieldRule(
        "flag_off_restrictive", "namespace", "knowledge.source.update", default=True
    ),
    ("loom.knowledge_sources", "pending_delete"): FieldRule(
        "flag_on_restrictive", "namespace", "knowledge.source.add", default=False
    ),
    # The assignment's pause flag, as `sources.assigned_sources_page` reads it.
    ("loom.knowledge_sources", "paused"): FieldRule(
        "flag_on_restrictive",
        "namespace",
        "knowledge.source.update",
        json_path=("config_json", "worker_assignment", "paused"),
        default=False,
    ),
    # A native source's pause, in its options (`sources.PAUSED`): on, Loom starts no turn
    # or live read of the source, and resuming lets its upstream's content in again.
    ("loom.knowledge_sources", "sync_paused"): FieldRule(
        "flag_on_restrictive",
        "namespace",
        "knowledge.source.update",
        json_path=("options_json", "paused"),
        default=False,
        since=_SOURCE_PAUSE_SINCE,
    ),
    # A source's environment tier. Whether it syncs follows the deployment's tier, a
    # setting, so a change may hold the source or let its upstream's content in again.
    ("loom.knowledge_sources", "tier"): FieldRule(
        "per_value",
        "namespace",
        "knowledge.source.update",
        values=dict.fromkeys(("", *TIERS), "both"),
        default="",
        since=_SOURCE_TIER_SINCE,
    ),
    # A namespace admin's override, which lets a source of another tier than the
    # deployment's sync (`server.core.environment_tier`). Its reason is never recorded.
    ("loom.knowledge_sources", "tier_override"): FieldRule(
        "presence",
        "namespace",
        "knowledge.source.update",
        set_restricts=False,
        default="",
        since=_SOURCE_TIER_SINCE,
    ),
    # On, search and listing show the source's org-wide and link-shared copies to every
    # reader their list admits (`sources.discovers_org_wide`).
    ("loom.knowledge_sources", "discover_org_wide"): FieldRule(
        "flag_off_restrictive",
        "namespace",
        "knowledge.source.update",
        json_path=("options_json", "discover_org_wide"),
        default=False,
    ),
    # A mirrored source's bot mapping, `{label: [principal, ...]}`: a bot that declares a
    # label reads the copies whose lists name one of its principals (`sources.READS_AS`),
    # so each added label and principal pair widens and each removed one restricts.
    ("loom.knowledge_sources", "reads_as"): FieldRule(
        "set_diff",
        "namespace",
        "knowledge.source.update",
        items="json_pairs",
        json_path=("options_json", "reads_as"),
    ),
    # On, the source's identity turns write the org's people, directory aliases and
    # flattened memberships, which every source declaring `group_evidence: org` reads.
    ("loom.knowledge_sources", "org_identity"): FieldRule(
        "flag_off_restrictive",
        "org",
        "org.set_identity_source",
        json_path=("options_json", "org_identity"),
        default=False,
    ),
    # Where the source's group entries find their members: its own evidence, or the org
    # identity source's; and whether a group entry may match the directory's addresses.
    ("loom.knowledge_sources", "group_evidence"): FieldRule(
        "per_value",
        "namespace",
        "knowledge.source.update",
        json_path=("options_json", "group_evidence", "mode"),
        values={"source": "restrictive", "org": "widening"},
        default="source",
    ),
    ("loom.knowledge_sources", "group_evidence_authoritative"): FieldRule(
        "flag_off_restrictive",
        "namespace",
        "knowledge.source.update",
        json_path=("options_json", "group_evidence", "authoritative_directory"),
        default=False,
    ),
    # -- directory groups and source groups
    ("loom.principal_groups", "members"): FieldRule("set_diff", "org", "/scim/v2/Groups"),
    ("loom.principal_groups", "deleted"): FieldRule(
        "flag_on_restrictive", "org", "/scim/v2/Groups", default=False
    ),
    # A group's members are the readers its entries admit; a source's over-cap row has
    # rules of its own (`ROW_KINDS`).
    ("loom.knowledge_group_members", "members"): FieldRule("set_diff", "namespace", _GROUPS_REDO),
    ("loom.knowledge_group_members", "deleted"): FieldRule(
        "flag_on_restrictive", "namespace", _GROUPS_REDO, default=False
    ),
    ("loom.scim_users", "active"): FieldRule(
        "flag_off_restrictive", "org", "/scim/v2/Users", default=True
    ),
    ("loom.scim_users", "deleted"): FieldRule(
        "flag_on_restrictive", "org", "/scim/v2/Users", default=False
    ),
    ("loom.scim_users", "subjects"): FieldRule("set_diff", "org", "/scim/v2/Users"),
    # -- service accounts and personal tokens
    ("loom.service_accounts", "revoked_at"): FieldRule("presence", "org", _SA_REDO),
    ("loom.service_accounts", "roles"): FieldRule("set_diff", "org", _SA_REDO),
    ("loom.service_accounts", "namespaces"): FieldRule("set_diff", "org", _SA_REDO),
    ("loom.service_accounts", "ns_roles"): FieldRule(
        "set_diff", "org", _SA_REDO, items="json_pairs", default="{}"
    ),
    ("loom.service_accounts", "expires_at"): FieldRule("limit", "org", _SA_REDO),
    ("loom.service_accounts", "inherit_creator_grants"): FieldRule(
        "flag_off_restrictive", "org", _SA_REDO, default=True
    ),
    # -- sign-in links
    ("loom.sso_links", "linked"): FieldRule(
        "flag_off_restrictive", "org", "/v1/admin/sso.link", default=False
    ),
    # -- repositories
    ("loom.code_repos", "classification"): FieldRule(
        "per_value",
        "namespace",
        "code.repo.set_access",
        values={"restricted": "restrictive", "standard": "widening"},
        default="standard",
    ),
    ("loom.code_repos", "join_policy"): FieldRule(
        "per_value",
        "namespace",
        "code.repo.set_access",
        values={"closed": "restrictive", "approval": "restrictive", "open": "widening"},
        default="open",
    ),
    ("loom.code_repos", "active"): FieldRule(
        "flag_off_restrictive", "namespace", "code.repo.add", default=True
    ),
    # Whether a branch takes its trunk's readers: 1 opens it to them; 2 (undecided) reads
    # as 0 until the code-repos refresher decides it.
    ("loom.code_repos", "inherits_trunk_access"): FieldRule(
        "per_value",
        "namespace",
        "code.repo.set_access",
        values={0: "restrictive", 1: "widening", 2: None},
        default=2,
        since=_INHERITANCE_SINCE,
    ),
    # The audiences a repository is served to: an added grant widens, a removed one
    # restricts.
    ("loom.code_repo_audience", "audience_grants"): FieldRule(
        "set_diff", "namespace", "code.repo.set_access", since=_REPO_AUDIENCE_SINCE
    ),
    ("loom.code_repo_groups", "members"): FieldRule("set_diff", "org", "code.repo_group.set"),
    ("loom.code_repo_groups", "is_deleted"): FieldRule(
        "flag_on_restrictive", "org", "code.repo_group.set", default=False
    ),
    # -- org administrators and retention
    ("loom.org_admins", ""): FieldRule("presence", "org", "org.admin.add", set_restricts=False),
    ("loom.org_admins", "revoked_at"): FieldRule("presence", "org", "org.admin.add"),
    ("loom.org_retention", "retention_days"): FieldRule(
        "limit", "org", "org.set_retention", unlimited=_UNSET, default=0
    ),
    # -- invitations
    ("loom.namespace_invites", ""): FieldRule(
        "presence", "namespace", "grants.invite", set_restricts=False, live_when=_OPEN_INVITE
    ),
    ("loom.namespace_invites", "state"): FieldRule(
        "per_value",
        "namespace",
        "grants.invite",
        values={"open": "widening", "cancelled": "restrictive", "accepted": None},
        default="open",
    ),
    ("loom.namespace_invites", "role"): FieldRule(
        "rank", "namespace", "grants.invite", order=_GRANT_ROLES, live_when=_OPEN_INVITE
    ),
    ("loom.namespace_invites", "expires_at"): FieldRule(
        "limit", "namespace", "grants.invite", live_when=_OPEN_INVITE
    ),
    # -- bots
    ("loom.machine_identities", "active"): FieldRule(
        "flag_off_restrictive", "org", _BOT_REDO, default=True
    ),
    ("loom.machine_identities", "ns_roles"): FieldRule("set_diff", "org", _BOT_REDO),
    ("loom.machine_identities", "public_keys"): FieldRule(
        "set_diff", "org", _BOT_REDO, items="jwks", default=""
    ),
    ("loom.machine_identities", "platform_admin"): FieldRule(
        "flag_off_restrictive", "deployment", _BOT_REDO, default=False
    ),
    ("loom.machine_identities", "max_token_s"): FieldRule("limit", "org", _BOT_REDO, default=3600),
    ("loom.machine_identities", "max_access_token_s"): FieldRule(
        "limit", "org", _BOT_REDO, default=3600
    ),
    ("loom.machine_identities", "max_agents"): FieldRule("limit", "org", _BOT_REDO, default=1000),
    # A bot's flags (server/auth/bot_flags.py): a narrowing flag set restricts, and an
    # attribute that lets it act for more widens.
    **{
        ("loom.machine_identities", flag): _bot_flag("flag_on_restrictive", default=False)
        for flag in ("read_only", "grants_only", "require_audience")
    },
    ("loom.machine_identities", "grants_only_max_role"): _bot_flag(
        "rank", order=("", "writer"), default=""
    ),
    ("loom.machine_identities", "acting_for"): _bot_flag(
        "per_value",
        values={"": "widening", "attribution": "widening", "strict": "restrictive"},
        default="",
    ),
    ("loom.machine_identities", "delegation"): _bot_flag(
        "per_value", values={"": "restrictive", "consented": "widening"}, default=""
    ),
    ("loom.machine_identities", "public_client"): _bot_flag("flag_off_restrictive", default=False),
    # A companion lets another bot continue this bot's runs, and a bot that declares what
    # its writes derive from is trusted with that: naming either widens, clearing restricts.
    # A bot name holds no comma, so the companion reads as a set of one, and a change of
    # companion records both.
    ("loom.machine_identities", "companion_writer"): _bot_flag(
        "set_diff", items="comma", since=LABEL_MIGRATION
    ),
    ("loom.machine_identities", "declares_derivation"): _bot_flag(
        "flag_off_restrictive", default=False, since=LABEL_MIGRATION
    ),
    # A bot that keeps contexts apart has fewer of its writes attributed to per-item reads,
    # so more readers read them: setting the flag widens, clearing it restricts.
    ("loom.machine_identities", "isolates_contexts"): _bot_flag(
        "flag_off_restrictive", default=False, since=PER_ITEM_MIGRATION
    ),
    **{
        ("loom.machine_identities", attribute): _bot_flag("set_diff")
        for attribute in ("redirect_uris", "reads_as", "audience_groups")
    },
    # -- a consent to a bot reading as a person, or as a group's members: a new consent, a
    # namespace or a role added and a later expiry widen; a revoke, an earlier expiry and a
    # member's opt-out of a bot's group consents restrict
    ("loom.delegation_consents", "kind"): FieldRule(
        "per_value",
        "org",
        _CONSENT_REDO,
        values={"person": "widening", "admin_group": "widening", "opt_out": "restrictive"},
        row_kind=True,
        redo_by_value={"person": _CONSENT_REDO, "admin_group": _GROUP_CONSENT_REDO},
        since=_CONSENT_KINDS_SINCE,
    ),
    ("loom.delegation_consents", "ns_roles"): FieldRule(
        "set_diff", "org", _CONSENT_REDO, since=_CONSENTS_SINCE
    ),
    # The audiences its tokens are bound to: none binds nothing, so the first one restricts
    # and the last one removed widens; between, an added one widens.
    ("loom.delegation_consents", "audiences"): FieldRule(
        "set_diff", "org", _CONSENT_REDO, empty_widest=True, since=_CONSENT_AUDIENCES_SINCE
    ),
    ("loom.delegation_consents", "expires_at"): FieldRule(
        "limit", "org", _CONSENT_REDO, since=_CONSENTS_SINCE
    ),
    ("loom.delegation_consents", "revoked"): FieldRule(
        "flag_on_restrictive", "org", _CONSENT_REDO, default=False, since=_CONSENTS_SINCE
    ),
    # -- blacklist: a lifted pattern lets its matches be written again
    ("loom.blacklist", "tombstoned_at"): FieldRule(
        "presence", "namespace", "blacklist.remove", set_restricts=False
    ),
    # -- a person erasure's keep-out entries
    ("loom.speaker_suppressions", ""): FieldRule(
        "presence",
        "namespace",
        "erasure.suppressions_remove",
        live_when={"state": "active"},
        carries_row=True,
    ),
    ("loom.speaker_suppressions", "state"): FieldRule(
        "per_value",
        "namespace",
        "erasure.suppressions_remove",
        values={"removed": "widening", "active": None},
        default="active",
    ),
    # The documents an entry keeps out by their hash: one removed lets that document back.
    # A row without the column reads it as absent on both sides, so it records nothing.
    ("loom.speaker_suppressions", "added_sha256"): FieldRule(
        "set_diff", "namespace", "erasure.suppressions_remove", added_restricts=True
    ),
    # -- runtime overrides: this entry only marks `value` governed; classification takes the
    # rule of the row's kind (`override_rule`: OVERRIDE_LIMITS, GOVERNED_SETTINGS), and a
    # cleared override reads as the value its writer says applies without one
    ("loom.runtime_overrides", "value"): FieldRule("limit", "deployment", _SETTINGS_REDO),
}

# Rows of a governance table that a key column's value marks as another kind of row, with
# the rules that replace the table's own for such a row: (table, column, value) -> field
# -> rule, naming every governed field of the table.
ROW_KINDS: Final[Mapping[tuple[str, str, str], Mapping[str, FieldRule]]] = {
    # A source's over-cap row (`group` '', which no access list names) holds the readers
    # its group entries no longer admit: the row and an added reader restrict, a removed
    # reader or the row's tombstone lifts the cap. Its record carries the readers.
    ("loom.knowledge_group_members", "group", ""): {
        "": FieldRule("presence", "namespace", _GROUPS_REDO, carries_row=True),
        "members": FieldRule("set_diff", "namespace", _GROUPS_REDO, added_restricts=True),
        "deleted": FieldRule("flag_off_restrictive", "namespace", _GROUPS_REDO, default=False),
    },
}

# The per-item read defaults, least access first: items checked per reader are served to
# nobody, to people only, or to any reader.
_PER_ITEM_ORDER: Final = ("off", "people", "any")

# Runtime settings whose override widens or restricts, each with the setting's default, which
# a cleared override falls back to; any other setting is ordinary.
GOVERNED_SETTINGS: Final[Mapping[str, FieldRule]] = {
    "self_signup_new_org": FieldRule(
        "flag_off_restrictive", "deployment", _SETTINGS_REDO, default=False
    ),
    # 0 turns the sign-up limit off
    "self_signup_orgs_per_identity": FieldRule(
        "limit", "deployment", _SETTINGS_REDO, unlimited=_UNSET, default=5
    ),
    "self_signup_orgs_per_domain": FieldRule(
        "limit", "deployment", _SETTINGS_REDO, unlimited=_UNSET, default=20
    ),
    "knowledge_source_self_service_enabled": FieldRule(
        "flag_off_restrictive", "deployment", _SETTINGS_REDO, default=True
    ),
    # A listed domain is one no org may verify and whose first sign-in joins no org.
    "platform_public_email_domains": FieldRule(
        "set_diff",
        "deployment",
        _SETTINGS_REDO,
        items="comma",
        added_restricts=True,
        default="",
    ),
    # How long a mirrored source's access lists are trusted after they were read: a
    # higher cap lets a source trust a copy's list for longer.
    "knowledge_source_permission_lag_max_seconds": FieldRule(
        "limit", "deployment", _SETTINGS_REDO, default=21_600
    ),
    # The window a token's writes are attributed to the per-item reads of its run: a longer
    # one attributes more writes, so raising it restricts.
    "labels_token_run_window_s": FieldRule(
        "limit", "deployment", _SETTINGS_REDO, lower_restricts=False, default=28_800
    ),
    # The most items a write's per-item label holds: a lower one keeps more writes from
    # other readers.
    "write_label_max_items": FieldRule("limit", "deployment", _SETTINGS_REDO, default=64),
    # The most items a kept row's label holds: past it a write is refused and nothing is
    # stored, so a lower one refuses more writes.
    "kept_label_max_items": FieldRule("limit", "deployment", _SETTINGS_REDO, default=4_096),
    "knowledge_recall_per_item_default": FieldRule(
        "rank", "deployment", _SETTINGS_REDO, order=_PER_ITEM_ORDER, default="any"
    ),
    "knowledge_bulk_per_item_default": FieldRule(
        "rank", "deployment", _SETTINGS_REDO, order=_PER_ITEM_ORDER, default="any"
    ),
}

# The `GOVERNED_SETTINGS` keys the settings catalog does not define yet, each with what
# adds the setting. The change that defines one takes its key out, and the rule applies
# from then on (tests/unit/test_governance_fields.py).
PENDING_SETTINGS: Final[Mapping[str, str]] = {
    "write_label_max_items": "per-item write labels",
    "kept_label_max_items": "per-item write labels",
    "knowledge_recall_per_item_default": "per-item read defaults",
    "knowledge_bulk_per_item_default": "per-item read defaults",
}

# Override kinds whose value is a limit: the keys of the value that hold its numbers (none:
# the value itself; `budget.*` values are milliseconds or "<n>x" of the class budget) and
# its rule; a rate limit's capacity and rate each limit, and so does each bound of a bot's
# own quota, where an unset bound adds no limit. An org's record is filed on the org its key
# names first; a namespace's rate limit names no org, so it is filed on the deployment.
_RATE_REDO = "/v1/admin/ratelimit.set"
_BUDGET_REDO = "/v1/admin/budget.set"
_QUOTA_REDO = "/v1/admin/tenant_quota.set"
_RATE_PARTS = ("capacity", "rate")
OVERRIDE_LIMITS: Final[Mapping[str, tuple[tuple[str, ...], FieldRule]]] = {
    "ratelimit.namespace": (_RATE_PARTS, FieldRule("limit", "deployment", _RATE_REDO)),
    "ratelimit.org": (_RATE_PARTS, FieldRule("limit", "org", _RATE_REDO)),
    "ratelimit.subject": (
        ("rate_per_s", "burst", "daily_requests", "daily_cost_usd"),
        FieldRule("limit", "org", _RATE_REDO, unlimited=_UNSET),
    ),
    "budget.op": ((), FieldRule("limit", "deployment", _BUDGET_REDO)),
    "budget.consumer": ((), FieldRule("limit", "deployment", _BUDGET_REDO)),
    "tenant.quota": (("limit",), FieldRule("limit", "org", _QUOTA_REDO, unlimited=_UNSET)),
    "tenant.inflight": (
        ("per_process",),
        FieldRule("limit", "org", "/v1/admin/tenant_inflight.set", unlimited=_UNSET),
    ),
}
# Quota units whose 0 is no room rather than no limit (`org_quota.default_limit`): an org
# held to 0 repository indexes may add none, so 0 is the tightest limit there.
QUOTA_UNIT_RULES: Final[Mapping[str, FieldRule]] = {
    "code_repos": FieldRule("limit", "org", _QUOTA_REDO),
}

WRITE_ONCE: Final = (
    "written once with the entry and carried by its row record; never changed in place"
)
_KEY = "the row's key"
_BOOK = "bookkeeping: who and when, and the row version"
_IDENTITY = "the identity columns of the writer"
_LABEL = "a label or description; no access or limit"
_BEHAVIOUR = "behaviour, not access"
_FIXED = "fixed when the row is created"
_SECRET = "sealed credential bytes; who reads the copy follows access, rules and grants"
_CRAWL = "worker crawl state"
_PG_LOOKUP = "a Postgres lookup or ordering column the store derives from the row"
_DIRECTORY = "directory attributes; the person's reach follows active, deleted and subjects"
_INDEX = "what the branch indexes and how; readers follow classification, join policy and grants"
_TOKEN_CHECK = "how the bot's tokens are matched and verified"
_PENDING = "a request awaiting a decision; access follows status and role"


def _ordinary(table: str, reason: str, *columns: str) -> dict[tuple[str, str], str]:
    return {(table, c): reason for c in columns}


ORDINARY_FIELDS: Final[Mapping[tuple[str, str], str]] = {
    **_ordinary("loom.namespace_grants", _KEY, "org", "namespace", "subject"),
    **_ordinary("loom.namespace_grants", _BOOK, "granted_at", "granted_by", "version"),
    **_ordinary("loom.namespace_grants", _PENDING, "pending_role", "pending_since"),
    **_ordinary("loom.namespace_grants", _LABEL, "reason"),
    **_ordinary("loom.namespaces", _KEY, "org", "namespace"),
    **_ordinary(_LABELS, _KEY, "org", "namespace"),
    **_ordinary(_LABELS, _BOOK, "set_by", "set_at", "version"),
    **_ordinary("loom.namespaces", _LABEL, "description", "title", "tags", "kind"),
    **_ordinary(
        "loom.namespaces",
        _BOOK,
        "created_at",
        "updated_at",
        "retention_changed_at",
        "retention_lowered_at",
        "retention_lengthened_at",
        "conversation_logging_set_at",
    ),
    **_ordinary(
        "loom.namespaces",
        _BEHAVIOUR,
        "auto_promote_enabled",
        "learnings_review_enabled",
        "conflict_threshold",
        "warm_days",
        "conversation_seeder_enabled",
        "duplicate_threshold",
        "rerank_endpoint",
        "rerank_prompt_template",
        "default_conflict_policy",
        "auto_promote_gate",
        "evidence_threshold",
        "classify_endpoint",
        "classify_prompt_template",
        "consolidation_enabled",
        "coverage_sweep",
        "retrieval_defaults",
        "proposal_policy",
        "code_change_policy",
        "curator_mode",
        "captured_conflict_policy",
        "captured_conflict_confidence",
        "review_policy",
        "clean_up_auto",
        "user_corrections",
        "link_suggestions",
        "archived_on",
        "preferred_namespaces",
        "archived_down_rank_factor",
        "decision_categories",
    ),
    **_ordinary(
        "loom.namespaces",
        "the people whose meeting turns read as Participant; no access",
        "attribution_opt_out",
    ),
    **_ordinary(
        "loom.namespaces",
        "whether a read may group by a person facet; who reads which item is unchanged",
        "facet_person_grouping",
    ),
    **_ordinary(
        "loom.namespaces",
        "the namespaces an answer reads when its request names none, each within the "
        "asker's reach; no access",
        "assistant_default_namespaces",
    ),
    **_ordinary(
        "loom.namespaces",
        "an address notices go to; no access",
        "contact_email",
        "budget_alert_inbox",
        "reminder_inbox",
    ),
    **_ordinary("loom.legal_holds", _KEY, "org", "namespace", "hold_no"),
    **_ordinary("loom.legal_holds", _IDENTITY, "agent", "user_id", "session_id"),
    **_ordinary("loom.legal_holds", _LABEL, "reason"),
    **_ordinary(
        "loom.legal_holds",
        _BOOK,
        "placed_by",
        "placed_at",
        "updated_by",
        "updated_at",
        "released_by",
        "released_at",
        "erased_at",
        "version",
    ),
    **_ordinary("loom.revoked_tokens", _KEY, "jti"),
    **_ordinary("loom.revoked_tokens", _BOOK, "revoked_at", "revoked_by", "reason", "version"),
    **_ordinary(
        "loom.revoked_tokens",
        "when the revocation may be forgotten: the token has expired by then",
        "expires_at",
    ),
    **_ordinary("loom.revoked_tokens", _PG_LOOKUP, "kind", "key", "folded", "seq"),
    **_ordinary("loom.collections", _KEY, "org", "namespace"),
    **_ordinary("loom.collections", _BOOK, "created_at", "version"),
    **_ordinary("loom.knowledge_source_rules", _KEY, "org", "namespace", "source_name", "rule_id"),
    **_ordinary("loom.knowledge_source_rules", _IDENTITY, "agent", "user_id", "session_id"),
    **_ordinary("loom.knowledge_source_rules", _FIXED, "source_id", "kind"),
    **_ordinary(
        "loom.knowledge_source_rules",
        "the rule's match and note, blanked when it is removed; a changed match is a new rule",
        "value",
        "match_keys",
        "note",
    ),
    **_ordinary("loom.knowledge_source_rules", "follows removed_at: a removed rule's row", "state"),
    **_ordinary(
        "loom.knowledge_source_rules",
        "why a document rule removes for good and who asked; no access or limit",
        "reason",
        "requester",
    ),
    **_ordinary(
        "loom.knowledge_source_rules", _BOOK, "created_by", "created_at", "removed_by", "version"
    ),
    **_ordinary("loom.knowledge_sources", _KEY, "org", "namespace", "name"),
    **_ordinary("loom.knowledge_sources", _FIXED, "source_id", "kind", "source_kind"),
    **_ordinary(
        "loom.knowledge_sources",
        "source configuration; the pause flag inside it is governed on its own",
        "config_json",
    ),
    **_ordinary("loom.knowledge_sources", _SECRET, "credential_enc", "secret_enc", "approval_enc"),
    **_ordinary(
        "loom.knowledge_sources",
        "source options; the discovery switch, the reads_as mapping, a native source's "
        "pause, the org identity designation and the group evidence inside it are governed "
        "on their own",
        "options_json",
    ),
    **_ordinary(
        "loom.knowledge_sources",
        _CRAWL,
        "items_json",
        "crawl_generation",
        "crawl_customer_id",
        "crawl_credential_hash",
    ),
    **_ordinary(
        "loom.knowledge_sources",
        "who registered, owns or crawls the source and how it signs in; readers follow "
        "access, the rules and grants",
        "credential_mode",
        "owner_subject",
        "registrant_subject",
        "worker_subject",
        "connection_id",
    ),
    **_ordinary(
        "loom.knowledge_sources", _BOOK, "created_by", "created_at", "updated_at", "version"
    ),
    **_ordinary("loom.knowledge_sources", _PG_LOOKUP, "org_cursor"),
    **_ordinary("loom.principal_groups", _KEY, "org", "group_id"),
    **_ordinary("loom.principal_groups", _LABEL, "display_name", "external_id"),
    **_ordinary("loom.principal_groups", _BOOK, "created_at", "updated_at", "version"),
    **_ordinary("loom.knowledge_group_members", _KEY, "org", "namespace", "source_id", "group"),
    **_ordinary("loom.knowledge_group_members", _LABEL, "name"),
    **_ordinary("loom.knowledge_group_members", _BOOK, "read_at", "version"),
    **_ordinary("loom.scim_users", _KEY, "id"),
    **_ordinary(
        "loom.scim_users", _DIRECTORY, "user_name", "email", "emails", "addresses", "work_addresses"
    ),
    **_ordinary("loom.scim_users", _BOOK, "created_at", "updated_at", "version"),
    **_ordinary("loom.scim_users", _PG_LOOKUP, "org", "folded"),
    **_ordinary("loom.service_accounts", _KEY, "org", "name"),
    **_ordinary("loom.service_accounts", _FIXED, "sa_subject", "kind"),
    **_ordinary("loom.service_accounts", _LABEL, "client"),
    **_ordinary(
        "loom.service_accounts",
        _BEHAVIOUR,
        "ttl_days",
        "saves_to",
    ),
    **_ordinary(
        "loom.service_accounts", "the accounts this one was minted through, for audit", "lineage"
    ),
    **_ordinary(
        "loom.service_accounts", _BOOK, "created_by", "created_at", "revoked_by", "version"
    ),
    **_ordinary("loom.service_accounts", _PG_LOOKUP, "created_by_folded"),
    **_ordinary("loom.sso_links", _KEY, "email", "org", "namespace"),
    **_ordinary(
        "loom.sso_links",
        "the domain and issuer the link was made through",
        "hosted_domain",
        "issuer",
    ),
    **_ordinary("loom.sso_links", _BOOK, "linked_by", "linked_at", "version"),
    **_ordinary("loom.code_repos", _KEY, "org", "namespace"),
    **_ordinary(
        "loom.code_repos", _FIXED, "repo", "git_remote", "git_branch", "row_kind", "indexer"
    ),
    **_ordinary(
        "loom.code_repos",
        _INDEX,
        "path_prefixes",
        "exclude",
        "exclude_generated",
        "scip_producer",
        "git_proxy_identity",
        "base_namespace",
        "embed_exclude",
        "forge",
        "depends_on",
        "scip_extra_producers",
        "scip_ts_projects",
        "include_contrib",
        "include_contrib_paths",
        "ignore_file",
        "name_stem",
    ),
    **_ordinary("loom.code_repos", _SECRET, "github_token_enc"),
    **_ordinary("loom.code_repos", _BOOK, "created_by", "created_at", "updated_at", "version"),
    **_ordinary("loom.code_repo_audience", _KEY, "org", "namespace"),
    **_ordinary(
        "loom.code_repo_audience",
        "who and when, and the configuration ordering; the journal record carries the change",
        "source",
        "config_generation",
        "config_digest",
        "set_at",
        "version",
    ),
    **_ordinary("loom.code_repo_groups", _KEY, "org", "repo_group"),
    **_ordinary("loom.code_repo_groups", _LABEL, "description"),
    **_ordinary("loom.code_repo_groups", _BOOK, "created_at", "updated_at", "version"),
    **_ordinary("loom.org_admins", _KEY, "org", "subject"),
    **_ordinary("loom.org_admins", _BOOK, "granted_at", "version"),
    **_ordinary("loom.org_retention", _KEY, "org"),
    **_ordinary(
        "loom.org_retention",
        _BOOK,
        "retention_changed_at",
        "retention_lowered_at",
        "retention_lengthened_at",
        "updated_by",
        "updated_at",
        "version",
    ),
    **_ordinary("loom.namespace_invites", _KEY, "org", "namespace", "invite_id"),
    **_ordinary("loom.namespace_invites", _FIXED, "email"),
    **_ordinary(
        "loom.namespace_invites", _BOOK, "created_by", "created_at", "accepted_by", "version"
    ),
    **_ordinary("loom.machine_identities", _KEY, "name"),
    **_ordinary("loom.machine_identities", _FIXED, "org"),
    **_ordinary(
        "loom.machine_identities",
        _TOKEN_CHECK,
        "issuer",
        "audience",
        "claims",
        "agent_claim",
        "jwks_uri",
        "client_id_url",
    ),
    **_ordinary("loom.machine_identities", _BOOK, "updated_by", "updated_at", "version"),
    **_ordinary("loom.delegation_consents", _KEY, "org", "bot_id", "person_id", "consent_id"),
    **_ordinary("loom.delegation_consents", _FIXED, "group_name"),
    **_ordinary(
        "loom.delegation_consents",
        _BOOK,
        "granted_at",
        "granted_by",
        "revoked_by",
        "revoked_at",
        "version",
    ),
    **_ordinary("loom.blacklist", _KEY, "org", "namespace", "pattern_id"),
    **_ordinary("loom.blacklist", _FIXED, "pattern", "pattern_type", "scope"),
    **_ordinary("loom.blacklist", _LABEL, "reason"),
    **_ordinary("loom.blacklist", _BOOK, "created_by", "created_at"),
    **_ordinary("loom.blacklist", "match counters", "hit_count", "last_hit_at"),
    **_ordinary("loom.speaker_suppressions", _KEY, "org", "namespace", "entry_id"),
    **_ordinary("loom.speaker_suppressions", _IDENTITY, "agent", "user_id", "session_id"),
    **_ordinary(
        "loom.speaker_suppressions",
        WRITE_ONCE,
        "erasure_id",
        "reference",
        "email_sha256",
        "slack_id_sha256",
        "name_sha256",
        "title_token_sha256",
        "retitled_sha256",
        "selected",
        "kept_titles",
        "decision_reach",
        "include_naming_decisions",
        "retitle_later",
        "counts",
        "uid_sha256",
        "form_sha256",
        "unit_sha256",
        "limited",
    ),
    **_ordinary(
        "loom.speaker_suppressions", _BOOK, "created_at", "removed_by", "removed_at", "version"
    ),
    **_ordinary("loom.runtime_overrides", _KEY, "kind", "key"),
    **_ordinary(
        "loom.runtime_overrides",
        "a clear: the value then reads as the deployment default",
        "deleted",
    ),
    **_ordinary("loom.runtime_overrides", _BOOK, "version"),
}

GOVERNANCE_TABLES: Final[frozenset[str]] = frozenset(t for t, _ in GOVERNED_FIELDS)

# Governance tables a later change creates, and what it holds. Once such a table is in
# `schemas/schema.sql`, the change that creates it classifies every column and writes it
# through `governed_write` (tests/unit/test_governance_fields.py).
EXPECTED_GOVERNANCE_TABLES: Final[Mapping[str, str]] = {}

TABLE_KEYS: Final[Mapping[str, TableKey]] = {
    "loom.namespace_grants": TableKey(
        (("org", "String"), ("namespace", "String"), ("subject", "String")),
        in_postgres=True,
        defaults={"status": "active"},
    ),
    "loom.namespaces": TableKey(
        (("org", "String"), ("namespace", "String")),
        in_postgres=True,
        defaults={
            "active": True,
            "visibility": "private",
            "classification": "standard",
            "join_policy": "inherit",
        },
    ),
    "loom.legal_holds": TableKey(
        (("org", "String"), ("namespace", "String"), ("hold_no", "UInt32"))
    ),
    _LABELS: TableKey(
        (("org", "String"), ("namespace", "String")), defaults={"declassify_role": "admin"}
    ),
    "loom.revoked_tokens": TableKey((("jti", "String"),)),
    "loom.collections": TableKey((("org", "String"), ("namespace", "String")), in_postgres=True),
    "loom.knowledge_source_rules": TableKey(
        (
            ("org", "String"),
            ("namespace", "String"),
            ("source_name", "String"),
            ("rule_id", "String"),
        )
    ),
    "loom.knowledge_sources": TableKey(
        (("org", "String"), ("namespace", "String"), ("name", "String")),
        in_postgres=True,
        defaults={"active": True, "access": "namespace"},
    ),
    "loom.principal_groups": TableKey((("org", "String"), ("group_id", "String"))),
    "loom.knowledge_group_members": TableKey(
        (("org", "String"), ("namespace", "String"), ("source_id", "String"), ("group", "String"))
    ),
    "loom.scim_users": TableKey((("id", "String"),)),
    "loom.service_accounts": TableKey(
        (("org", "String"), ("name", "String")),
        in_postgres=True,
        defaults={"inherit_creator_grants": True, "ns_roles": "{}"},
    ),
    "loom.sso_links": TableKey(
        (("email", "String"), ("org", "String"), ("namespace", "String")), in_postgres=True
    ),
    "loom.code_repos": TableKey(
        (("org", "String"), ("namespace", "String")),
        in_postgres=True,
        defaults={
            "classification": "standard",
            "join_policy": "open",
            "active": True,
            "inherits_trunk_access": 2,
        },
    ),
    "loom.code_repo_audience": TableKey((("org", "String"), ("namespace", "String"))),
    "loom.code_repo_groups": TableKey((("org", "String"), ("repo_group", "String"))),
    "loom.org_admins": TableKey((("org", "String"), ("subject", "String")), in_postgres=True),
    "loom.org_retention": TableKey((("org", "String"),), in_postgres=True),
    "loom.namespace_invites": TableKey(
        (("org", "String"), ("namespace", "String"), ("invite_id", "String")),
        in_postgres=True,
        defaults={"state": "open"},
    ),
    "loom.delegation_consents": TableKey(
        (
            ("org", "String"),
            ("bot_id", "String"),
            ("person_id", "String"),
            ("consent_id", "String"),
        ),
        defaults={"kind": "person"},
    ),
    "loom.machine_identities": TableKey(
        (("name", "String"),),
        defaults={"max_token_s": 3600, "max_agents": 1000, "max_access_token_s": 3600},
    ),
    "loom.blacklist": TableKey(
        (("org", "String"), ("namespace", "String"), ("pattern_id", "UUID"))
    ),
    "loom.speaker_suppressions": TableKey(
        (("org", "String"), ("namespace", "String"), ("entry_id", "String")),
        defaults={"counts": "{}"},
    ),
    "loom.runtime_overrides": TableKey((("kind", "String"), ("key", "String")), in_postgres=True),
}

# Census tables whose row is a removal by a column it sets, for the guard: a document
# version stamped superseded is a deleted document (only a delete or a delete's undo
# writes the stamp; a re-ingest writes a new version with none). The other tables with a
# `tombstoned_at`, `deleted` or `is_deleted` stamp are left out, as memory version rows
# are: passes that remove nothing (a code re-index, a closed document mark) stamp rows too
# (docs/architecture/governance-journal.md, "The guard").
TOMBSTONES: Final[Mapping[str, Callable[[Mapping[str, Any]], bool]]] = {
    "loom.documents": lambda row: bool(row.get("superseded_at")),
}


@dataclass(frozen=True)
class Redo:
    """How a widening change a restore did not re-apply is made again, as the restore's
    audit event names it to the people who read it."""

    label: str  # the change in plain words, which the dashboard prints for it
    control: str  # the dashboard page, then its tab, that makes it; NO_CONTROL where none does
    how: str  # who makes it again, and how
    self_service: bool = False  # the person the change served makes it again


NO_CONTROL: Final = "—"
_REPROVISION = "the org admin runs a full re-provisioning from the identity provider"
_RATE = Redo(
    "rate limit raised", NO_CONTROL, "a platform admin raises it again (`/v1/admin/ratelimit.set`)"
)
_BUDGET = Redo(
    "latency budget raised", NO_CONTROL, "a platform admin raises it again (`/v1/admin/budget.set`)"
)

# A group consent (`person_id` ''), which an org admin sets, apart from a person's own.
GROUP_CONSENT: Final = "delegation_consents.admin_group"

# Each widening change by its record's kind, a runtime override's by the override's kind
# and a group consent's by `GROUP_CONSENT` (`redo_of`): tests/unit/test_journal_widening.py
# holds every kind that can widen to a row, and each control to a page and tab the
# dashboard shows.
REDO: Final[Mapping[str, Redo]] = {
    "namespace_grants": Redo(
        "access granted",
        NO_CONTROL,
        "a namespace admin grants it again from the namespace's members (`grants.create`)",
    ),
    "namespace_invites": Redo(
        "invitation opened", NO_CONTROL, "a namespace admin invites again (`grants.invite`)"
    ),
    "namespaces": Redo(
        "namespace opened, or a limit of it raised",
        NO_CONTROL,
        "a namespace admin sets it again in the namespace's settings (`namespace.register`)",
    ),
    "namespace_label_settings": Redo(
        "label settings widened",
        NO_CONTROL,
        "a namespace admin sets them again on the Governance tab of the namespace's settings "
        "(`namespace.register`), a collection admin on the Governance tab of the collection's "
        "settings (`collection.settings_set`); a change of `default_label` or `working_for` "
        "takes an org admin and answers a dry run first",
    ),
    "collections": Redo(
        "collection restored, or attached under a parent that widens its reach",
        "Documents",
        "a collection admin moves it again (`collection.move`) or restores it "
        "(`collection.create`)",
    ),
    "legal_holds": Redo(
        "legal hold released or narrowed",
        "Holds and erasures → Legal holds",
        "a namespace admin releases the hold again (`knowledge.legal_hold.release`), or takes "
        "its targets out again (`knowledge.legal_hold.update`)",
    ),
    "revoked_tokens": Redo(
        "token revocation lifted",
        NO_CONTROL,
        "none: no op lifts a revocation or lowers its cutoff, and one past its token's "
        "expiry needs nothing",
    ),
    "knowledge_source_rules": Redo(
        "exclusion rule removed",
        "Document sources",
        "a namespace admin removes the rule again (`knowledge.source.set_rules`)",
    ),
    "knowledge_sources": Redo(
        "source opened, resumed, kept or designated the org's identity source",
        "Document sources",
        "a namespace admin sets the source's access again, or resumes it "
        "(`knowledge.source.update`); a source whose removal the restore made again is added "
        "again (`knowledge.source.add`); an org admin designates the org's identity source "
        "again (`org.set_identity_source`)",
    ),
    "knowledge_group_members": Redo(
        "source group member added",
        "Document sources",
        "the source's next sync lists the members again; a namespace admin can sync now "
        "(`knowledge.source.sync_now`)",
    ),
    "principal_groups": Redo(
        "directory group member added",
        NO_CONTROL,
        f"{_REPROVISION} (`/scim/v2/Groups`)",
    ),
    "scim_users": Redo(
        "directory user added or reactivated",
        NO_CONTROL,
        f"{_REPROVISION} (`/scim/v2/Users`)",
    ),
    "service_accounts": Redo(
        "token or service account access widened",
        "Settings → Tokens",
        "its owner creates it again (`/v1/me/service_accounts.create`)",
        True,
    ),
    "sso_links": Redo(
        "sign-in linked", NO_CONTROL, "a platform admin links it again (`/v1/admin/sso.link`)"
    ),
    "code_repos": Redo(
        "repository opened",
        "Repositories → Access",
        "a repository admin sets its access again (`code.repo.set_access`), or adds it again "
        "(`code.repo.add`)",
    ),
    "code_repo_audience": Redo(
        "repository audience widened",
        NO_CONTROL,
        "a maintainer sets its audience grants again (`code.repo.set_access`), an org admin "
        "for `public`; an operator entry's grants are stored again at the next start while "
        "`LOOM_CONFIG_GENERATION` is above the restored row's",
    ),
    "code_repo_groups": Redo(
        "repository group widened",
        NO_CONTROL,
        "an org admin sets the group again (`code.repo_group.set`)",
    ),
    "org_admins": Redo(
        "org admin added", NO_CONTROL, "an org admin adds the admin again (`org.admin.add`)"
    ),
    "org_retention": Redo(
        "org retention lengthened",
        NO_CONTROL,
        "an org admin sets it again (`org.set_retention`)",
    ),
    "machine_identities": Redo(
        "bot widened",
        NO_CONTROL,
        "a platform admin runs `loom bot create --replace` with the bot's settings "
        "(`/v1/admin/bots.create`)",
    ),
    "delegation_consents": Redo(
        "consent to a bot given or widened",
        NO_CONTROL,
        "the person accepts the bot's next consent link (`delegation.grant`)",
        True,
    ),
    GROUP_CONSENT: Redo(
        "group consent to a bot given or widened",
        NO_CONTROL,
        "an org admin sets the group consent again (`delegation.admin_consent.set`)",
    ),
    "blacklist": Redo(
        "blacklist pattern lifted",
        "Settings → Memory",
        "a namespace admin lifts it again (`blacklist.remove`)",
    ),
    "speaker_suppressions": Redo(
        "words-kept-out entry removed, or a document let back in",
        "Holds and erasures → Erasures",
        "an admin of the namespace removes the entry again, or lets the document back in "
        "with its link (`erasure.suppressions_remove`, with `address` for one document)",
    ),
    "ratelimit.namespace": _RATE,
    "ratelimit.org": _RATE,
    "ratelimit.subject": _RATE,
    "budget.op": _BUDGET,
    "budget.consumer": _BUDGET,
    "tenant.quota": Redo(
        "org quota raised",
        "Orgs",
        "a platform admin raises the org's limit again from its row (`/v1/admin/tenant_quota.set`)",
    ),
    "tenant.inflight": Redo(
        "org in-flight limit raised",
        NO_CONTROL,
        "a platform admin raises it again (`/v1/admin/tenant_inflight.set`)",
    ),
    "setting": Redo(
        "deployment setting widened",
        "Deployment settings",
        "a platform admin sets it again (`/v1/admin/settings.set`)",
    ),
}


def redo_of(kind: str, key: Mapping[str, Any]) -> Redo:
    """How a widening record's row is made again: its kind's `REDO` entry, a runtime
    override's by the override's own kind, or a group consent's (`person_id` '').
    A kind `REDO` does not name (a newer build's override, or one recorded without its
    kind) takes an entry with no control that names the ops its table's field rules name."""
    if kind == "runtime_overrides":
        name = str(key.get("kind") or "")
    elif kind == "delegation_consents" and key.get("person_id") == "":
        name = GROUP_CONSENT
    else:
        name = kind
    return REDO.get(name) or _unnamed_redo(kind)


def _unnamed_redo(kind: str) -> Redo:
    table = f"loom.{kind}"
    ops = sorted({r.redo for (t, _), r in GOVERNED_FIELDS.items() if t == table and r.redo})
    how = "an admin makes it again" + (f" ({', '.join(f'`{op}`' for op in ops)})" if ops else "")
    return Redo(f"{kind.replace('_', ' ')} widened", NO_CONTROL, how)


# -- comparing ---------------------------------------------------------------------------


def canon(value: Any) -> Any:
    """One form of a value whichever side built it: a UUID or Decimal as text, a datetime
    as ISO UTC to the millisecond (naive read as UTC), a tuple as a list and a mapping as
    a dict with sorted keys, applied inside lists and dicts."""
    if isinstance(value, uuid.UUID | Decimal):
        return str(value)
    if isinstance(value, datetime):
        return iso_utc_ms(value)
    if isinstance(value, Mapping):
        return {str(k): canon(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, list | tuple):
        return [canon(v) for v in value]
    return value


def _column_default(table: str, name: str, stored: Any) -> Any:
    """What a version-row insert commits for a column the row omits: the DEFAULT the
    table's definition names (`TableKey.defaults`), else the empty value of the stored
    one's type."""
    defaults = TABLE_KEYS[table].defaults
    if name in defaults:
        return defaults[name]
    return type(stored)() if isinstance(stored, list | dict | str | int | bool) else None


def _committed(
    table: str, old: Mapping[str, Any] | None, new: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """`new` as its insert commits it, which a field and the columns its `live_when` names
    then read: a governed or write-once column it omits takes its column default. Over a
    stored row that is each such column `old` holds (`_column_default`); a new row takes
    each DEFAULT the table names, and any other field reads as its rule's default. Any
    other key of `old` is a column nothing compares, or a read alias."""
    if new is None:
        return None
    if old is None:
        omitted = {n: v for n, v in TABLE_KEYS[table].defaults.items() if n not in new}
    else:
        omitted = {
            name: _column_default(table, name, value)
            for name, value in old.items()
            if name not in new
            and (
                (table, name) in GOVERNED_FIELDS or ORDINARY_FIELDS.get((table, name)) == WRITE_ONCE
            )
        }
    return {**new, **omitted} if omitted else new


def decoded(value: Any) -> Any:
    """A JSON text's value, None for a text that does not parse; any other value as is."""
    if isinstance(value, str | bytes):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _read(rule: FieldRule, name: str, row: Mapping[str, Any] | None) -> Any:
    """The field's value in `row`: `rule.default` with no row, or while `live_when` does
    not hold (then None: absent)."""
    if row is None:
        return rule.default
    for column, wanted in rule.live_when.items():
        held = canon(row.get(column))
        if held not in (wanted if isinstance(wanted, tuple) else (wanted,)):
            return None
    if not rule.json_path:
        return row.get(name, rule.default)
    value: Any = row.get(rule.json_path[0])
    for key in rule.json_path[1:]:
        value = decoded(value)
        if not isinstance(value, Mapping) or key not in value:
            return rule.default
        value = value[key]
    return value


def members(rule: FieldRule, value: Any) -> set[str]:
    """A `set_diff` field's value as the members its records name."""
    if value in (None, ""):
        return set()
    if rule.items == "comma":
        return {v.strip() for v in str(value).split(",") if v.strip()}
    if rule.items == "json_pairs":
        # A list value is one pair per item: a source's reads_as maps a label to several.
        pairs = decoded(value)
        if not isinstance(pairs, Mapping):
            return set()
        return {
            f"{k}:{v}" for k, vs in pairs.items() for v in (vs if isinstance(vs, list) else [vs])
        }
    if rule.items == "jwks":
        keys = (decoded(value) or {}).get("keys") or []
        return {_digest(k) for k in keys} if isinstance(keys, list) else {_digest(value)}
    return {v if isinstance(v, str) else json.dumps(canon(v), sort_keys=True) for v in value}


def _digest(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(canon(value), sort_keys=True)
    # A lone surrogate (half a UTF-16 pair) has no strict UTF-8 form.
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _limit(rule: FieldRule, value: Any) -> float | None:
    """A limit as a number, no limit as the least restrictive end; None when it does not
    read as a number."""
    if value in rule.unlimited:
        return math.inf if rule.lower_restricts else -math.inf
    if isinstance(value, datetime):
        return as_aware_utc(value).timestamp()
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _truthy(value: Any) -> bool:
    return bool(value) and value not in ("0", "false")


Effects = tuple[set[Effect], dict[str, Any]]
_RANK_ABSENT: Final = -1


def effect_of(rule: FieldRule, old: Any, new: Any) -> Effects:
    """The effects of one changed field and its record fragment. A `presence` fragment
    never carries the value."""
    kind = rule.kind
    if kind == "per_value":
        value = canon(new)
        if new is None:
            effects: set[Effect] = {"restrictive"}
        elif (effect := rule.values.get(value)) == "both":
            effects = {"restrictive", "widening"}
        else:
            effects = {effect} if effect else set()
        return effects, {"old": canon(old), "new": value}
    if kind == "rank":

        def rank(v: Any) -> int:
            return rule.order.index(v) if v in rule.order else _RANK_ABSENT

        up, down = rank(new) > rank(old), rank(new) < rank(old)
        effects = {"widening"} if up else ({"restrictive"} if down else set())
        return effects, {"old": canon(old), "new": canon(new)}
    if kind == "set_diff":
        before, after = members(rule, old), members(rule, new)
        removed, added = sorted(before - after), sorted(after - before)
        out: set[Effect] = set()
        fragment: dict[str, Any] = {}
        if removed:
            out.add("widening" if rule.added_restricts else "restrictive")
            fragment["removed"] = removed
        if added:
            out.add("restrictive" if rule.added_restricts else "widening")
            fragment["added"] = added
        if rule.empty_widest and not (before and after):
            out = {"restrictive" if after else "widening"} if fragment else set()
        return out, fragment
    if kind == "limit":
        return _limit_effects(rule, old, new), {"old": canon(old), "new": canon(new)}
    if kind in ("flag_on_restrictive", "flag_off_restrictive"):
        on = _truthy(new)
        if on == _truthy(old):
            return set(), {"new": on}
        restricts = on if kind == "flag_on_restrictive" else not on
        return {"restrictive" if restricts else "widening"}, {"new": on}
    if kind == "presence":
        was, now = old not in (None, "", 0), new not in (None, "", 0)
        if was == now:
            return set(), {"set": now}
        return {"restrictive" if now == rule.set_restricts else "widening"}, {"set": now}
    if kind == "any_restrictive":
        return {"restrictive"}, {"old": canon(old), "new": canon(new)}
    return _parent_reach(old, new)


def _limit_effects(rule: FieldRule, old: Any, new: Any) -> set[Effect]:
    """A limit's effect; values that do not read as numbers are incomparable, so both. A
    limit of several parts (a rate limit's capacity and rate) has each part's effect, both
    when one rises as another falls."""
    if isinstance(old, Mapping) and isinstance(new, Mapping):
        effects: set[Effect] = set()
        for part in old.keys() | new.keys():
            effects |= _limit_effects(rule, old.get(part), new.get(part))
        return effects
    a, b = _limit(rule, old), _limit(rule, new)
    if a is None or b is None:
        return {"restrictive", "widening"}
    if a == b:
        return set()
    tighter = (b < a) if rule.lower_restricts else (b > a)
    return {"restrictive" if tighter else "widening"}


def _parent_reach(old: Any, new: Any) -> Effects:
    """`old` and `new` are each a parent's name, or (name, {subject: rank}) for a move: a
    reach every subject keeps or loses restricts, one every subject keeps or gains widens,
    and incomparable reaches (or names with no reach) are both."""

    def split(v: Any) -> tuple[Any, Mapping[str, int] | None]:
        return (v[0], v[1]) if isinstance(v, tuple | list) and len(v) == 2 else (v, None)

    (old_name, old_reach), (new_name, new_reach) = split(old), split(new)
    fragment = {"old_parent": old_name, "new_parent": new_name}
    if old_reach is None or new_reach is None:
        return {"restrictive", "widening"}, fragment
    subjects = set(old_reach) | set(new_reach)
    lower = any(new_reach.get(s, 0) < old_reach.get(s, 0) for s in subjects)
    higher = any(new_reach.get(s, 0) > old_reach.get(s, 0) for s in subjects)
    effects: set[Effect] = set()
    if lower:
        effects.add("restrictive")
    if higher:
        effects.add("widening")
    return effects, fragment


# -- classifying a write -----------------------------------------------------------------


@dataclass(frozen=True)
class Classified:
    """One write's governed fields by effect (field -> record fragment), where each
    effect's record is filed, the fields the inventory does not classify (in no list, or
    write-once and changed in place), and the `per_value` fields set to a value their rule
    does not list, with that value, which record nothing."""

    restrictive: Mapping[str, Any]
    widening: Mapping[str, Any]
    filed_on: Mapping[Effect, FiledOn]
    unclassified: tuple[str, ...] = ()
    unlisted: tuple[tuple[str, str], ...] = ()


# A cleared override's value when its writer named none: it compares with no value.
UNREAD: Final = object()


def _override_key(row: Mapping[str, Any]) -> list[Any]:
    try:
        key = json.loads(str(row.get("key") or "[]"))
    except ValueError:
        return []
    return key if isinstance(key, list) else []


def override_rule(row: Mapping[str, Any]) -> FieldRule | None:
    """The rule of a runtime override's value: its kind's limit (a quota's by its unit),
    the setting's own rule, or None for an ordinary setting."""
    kind = str(row.get("kind") or "")
    if kind == "setting":
        key = _override_key(row)
        return GOVERNED_SETTINGS.get(str(key[0])) if key else None
    if kind == "tenant.quota" and (unit := _override_key(row)[1:2]):
        return QUOTA_UNIT_RULES.get(str(unit[0]), OVERRIDE_LIMITS[kind][1])
    return OVERRIDE_LIMITS[kind][1] if kind in OVERRIDE_LIMITS else None


def override_value(
    row: Mapping[str, Any] | None, kind: str, rule: FieldRule, default: Any = UNREAD
) -> Any:
    """An override's effective value: the number its kind limits, or the setting's value.
    With no row, or a cleared one, `default`, the value in force with no override, which
    the writer passes; else a setting's own default, or UNREAD."""
    if row is not None and not _truthy(row.get("deleted")):
        value = decoded(row.get("value"))
    elif default is not UNREAD:
        value = default
    else:
        return rule.default if kind == "setting" else UNREAD
    parts = OVERRIDE_LIMITS[kind][0] if kind in OVERRIDE_LIMITS else ()
    if not parts or not isinstance(value, Mapping):
        return value
    return value.get(parts[0]) if len(parts) == 1 else {p: value.get(p) for p in parts}


def _live(rule: FieldRule, row: Mapping[str, Any]) -> bool:
    return all(
        canon(row.get(c)) in (v if isinstance(v, tuple) else (v,))
        for c, v in rule.live_when.items()
    )


def _settled(table: str, rule: FieldRule, row: Mapping[str, Any]) -> bool:
    """Whether `row` holds a value of one of the rule's `live_when` columns whose own
    `per_value` rule records nothing: then neither does a field that stops or starts
    counting with it (an accepted invitation's role, whose grant records the access)."""
    for column in rule.live_when:
        driver = GOVERNED_FIELDS.get((table, column))
        if driver is not None and driver.kind == "per_value":
            value = canon(row.get(column, driver.default))
            if value in driver.values and driver.values[value] is None:
                return True
    return False


def _rules(table: str, row: Mapping[str, Any]) -> list[tuple[str, FieldRule]]:
    if table == "loom.runtime_overrides":
        rule = override_rule(row)
        return [("value", rule)] if rule is not None else []
    for (kind_table, column, value), rules in ROW_KINDS.items():
        if kind_table == table and canon(row.get(column)) == value:
            return list(rules.items())
    return [(f, r) for (t, f), r in GOVERNED_FIELDS.items() if t == table]


def unclassified_fields(table: str, row: Mapping[str, Any] | None) -> list[str]:
    """The columns of a committed row in neither list."""
    return [
        name
        for name in row or ()
        if (table, name) not in GOVERNED_FIELDS and (table, name) not in ORDINARY_FIELDS
    ]


def _rewritten(
    table: str, old: Mapping[str, Any] | None, new: Mapping[str, Any] | None
) -> list[str]:
    """The write-once columns a stored row and its committed one (`_committed`, which
    holds each one the stored row does) differ in."""
    if old is None or new is None:
        return []
    return [
        name
        for name, value in old.items()
        if ORDINARY_FIELDS.get((table, name)) == WRITE_ONCE and canon(new.get(name)) != canon(value)
    ]


def _field_change(
    table: str,
    name: str,
    rule: FieldRule,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
    default: Any,
) -> Effects | None:
    """The effects of one field between the rows (`new` as committed, `_committed`), None
    when its value did not change."""
    if table == "loom.runtime_overrides":
        kind = str((new or old or {}).get("kind") or "")
        before = override_value(old, kind, rule, default)
        after = override_value(new, kind, rule, default)
        if before is UNREAD or after is UNREAD:
            if before is after:
                return None
            shown = [None if v is UNREAD else canon(v) for v in (before, after)]
            return {"restrictive", "widening"}, {"old": shown[0], "new": shown[1]}
    else:
        before, after = _read(rule, name, old), _read(rule, name, new)
        if old is not None and new is not None and _live(rule, old) != _live(rule, new):
            if _settled(table, rule, new):
                return None
            # Absent is no value of the field's kind (no limit, say): the access it gave
            # ends, or starts.
            effect: Effect = "widening" if _live(rule, new) else "restrictive"
            return {effect}, {"old": canon(before), "new": canon(after)}
    if canon(before) == canon(after):
        return None
    return effect_of(rule, before, after)


def _part(
    rule: FieldRule, effect: Effect, fragment: dict[str, Any], *, both: bool
) -> dict[str, Any]:
    """A field's fragment as one effect's record holds it: of a set difference, only the
    members whose change has that effect. A move that `both` restricts and widens restricts
    by its detach, which leaves the collection its own grants alone, so no subject reaches
    it more than before or after, and widens by its attach under the new parent. A change
    of one side has one effect, which that side holds."""
    if rule.kind == "parent_reach":
        return {**fragment, "new_parent": ""} if both and effect == "restrictive" else fragment
    if rule.kind != "set_diff" or len(fragment) == 1:
        return fragment
    restricting, widening = ("added", "removed") if rule.added_restricts else ("removed", "added")
    side = restricting if effect == "restrictive" else widening
    return {side: fragment[side]}


def classify(
    table: str,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
    *,
    default: Any = UNREAD,
) -> Classified:
    """Compare a key's stored row (`old`, None for a new row) with the committed one
    (`new`, None for a removal), field by field through `canon`; a column `new` omits is
    committed as its column default (`_committed`), and a key of `old` the inventory does
    not name is a read alias. A row whose rules (its table's, or its `ROW_KINDS` entry's)
    include a row rule records a created or removed row by that rule alone. Elsewhere a
    new row records only what it widens against the defaults, and a removed one only what
    it restricts: a new row restricts nothing that existed. A `per_value` field set to a
    value its rule does not list, on a new row too, records nothing and is returned in
    `unlisted`; one that says what kind of row it is (`row_kind`) records its value's
    effect on a new row, a restriction too. `default`: what a runtime override reads as
    with no row or a cleared one."""
    sides: dict[Effect, dict[str, Any]] = {"restrictive": {}, "widening": {}}
    filed: dict[Effect, FiledOn] = {}
    unlisted: list[tuple[str, str]] = []
    new = _committed(table, old, new)
    rules = _rules(table, new if new is not None else old or {})
    by_name = dict(rules)
    row_rule = by_name.get("")
    created, removed = old is None, new is None
    for name, rule in rules:
        if (created or removed) and table != "loom.runtime_overrides":
            if row_rule is not None and name != "":
                # The row rule alone records a new row; a value no field rule lists still
                # counts.
                if created and _unlisted(rule, value := canon(_read(rule, name, new))):
                    unlisted.append((name, str(value)))
                continue
            if rule.kind in ("any_restrictive", "parent_reach") and name != "":
                continue
        if name == "":
            side = new if created else old
            if created == removed or side is None or not _live(rule, side):
                continue
            effects, fragment = effect_of(rule, not created, not removed)
            if rule.carries_row:
                fragment = {**fragment, "row": _row_record(table, side, by_name)}
        else:
            change = _field_change(table, name, rule, old, new, default)
            if change is None:
                continue
            effects, fragment = change
            if _unlisted(rule, fragment.get("new")):
                unlisted.append((name, str(fragment["new"])))
                continue
            if created and row_rule is None and table != "loom.runtime_overrides":
                effects = effects if rule.row_kind else effects & {"widening"}
            elif removed and row_rule is None and table != "loom.runtime_overrides":
                effects = effects & {"restrictive"}
        for effect in effects:
            sides[effect][name or "row"] = _part(rule, effect, fragment, both=len(effects) > 1)
            filed[effect] = max(
                filed.get(effect, "namespace"), rule.filed_on, key=_FILED_ORDER.index
            )
    return Classified(
        sides["restrictive"],
        sides["widening"],
        filed,
        tuple(sorted({*unclassified_fields(table, new), *_rewritten(table, old, new)})),
        tuple(unlisted),
    )


def _unlisted(rule: FieldRule, value: Any) -> bool:
    """Whether `value`, committed to the field, is one its `per_value` rule does not list;
    None is no value, which restricts."""
    return rule.kind == "per_value" and value is not None and value not in rule.values


def _carried(table: str, name: str, rule: FieldRule | None) -> bool:
    """Whether a row record carries the column, `rule` its rule for the row: a write-once
    one, or a set whose added members restrict (the documents a keep-out entry holds
    back, the readers an over-cap row names)."""
    return ORDINARY_FIELDS.get((table, name)) == WRITE_ONCE or (
        rule is not None and rule.kind == "set_diff" and rule.added_restricts
    )


def _row_record(
    table: str, row: Mapping[str, Any] | None, rules: Mapping[str, FieldRule]
) -> dict[str, Any]:
    """The columns a row record carries (`_carried`), `rules` the row's rules by field. A
    value longer than _CARRIED_MAX as JSON is carried by its SHA-256 and length, and then
    the longest ones the same way until the whole fits _ROW_RECORD_MAX."""
    if row is None:
        return {}
    out = {
        name: canon(value) for name, value in row.items() if _carried(table, name, rules.get(name))
    }
    sizes = {name: len(_text(value)) for name, value in out.items()}
    total = sum(sizes.values())
    for name in sorted(sizes, key=sizes.__getitem__, reverse=True):
        if sizes[name] <= _CARRIED_MAX and total <= _ROW_RECORD_MAX:
            break
        value = out[name]
        length = len(value) if isinstance(value, str | list | dict) else 1
        out[name] = {"sha256": _digest(value), "length": length}
        total -= sizes[name] - len(_text(out[name]))
    return out


def _text(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# A carried value's longest JSON text. Under 2 x 500 bytes, so no carried list holds more
# than governance_journal.BODY_MAX_IDS items.
# not a setting: it keeps a record body under governance_journal's bounds
_CARRIED_MAX: Final = 999
# A row record's longest JSON text: half a record body, which leaves the key and the other
# fields of its entry room.
# not a setting: as _CARRIED_MAX
_ROW_RECORD_MAX: Final = 8192


def record_key(table: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """The key columns of `row`, as a record body names the changed row."""
    return {name: canon(row.get(name)) for name in TABLE_KEYS[table].names}


def record_place(table: str, row: Mapping[str, Any], filed_on: FiledOn) -> tuple[str, str]:
    """The org and namespace a record of `row` filed on `filed_on` names: the row's own,
    a runtime override's the org its key names first; '' above where it is filed."""
    if filed_on == "deployment":
        return "", ""
    if table == "loom.runtime_overrides":
        key = _override_key(row)
        return (str(key[0]) if key else ""), ""
    namespace = str(row.get("namespace") or "") if filed_on == "namespace" else ""
    return str(row.get("org") or ""), namespace


def rows_by_key(
    table: str, rows: Sequence[Mapping[str, Any]]
) -> dict[tuple[Any, ...], Mapping[str, Any]]:
    """`rows` by their key, the last row of a key winning, as a version-row insert's
    newest row does."""
    names = TABLE_KEYS[table].names
    return {tuple(canon(r.get(n)) for n in names): r for r in rows}


# -- holding a widening change -------------------------------------------------------------


def widened(rule: FieldRule, fragment: Mapping[str, Any]) -> Literal["added", "removed"]:
    """The side of a set difference's widening fragment whose members widen: the removed
    ones where an added member restricts, and those its emptying took out of a set an empty
    one bounds nothing of (`empty_widest`)."""
    if rule.added_restricts or (rule.empty_widest and "added" not in fragment):
        return "removed"
    return "added"


def holds(table: str, entry: Mapping[str, Any], row: Mapping[str, Any] | None) -> bool:
    """Whether `row`, the stored row of a widening record's entry (`{key, fields}`, each
    field's fragment as `classify` wrote it), holds every field of the change: the row
    there or gone as its row field says, a set difference's widening members in or out of
    the set (an emptied set empty), and any other field at its committed value (by its
    digest when the record holds it by that). A field the inventory does not name is not
    held."""
    fields: Mapping[str, Any] = entry.get("fields") or {}
    rules = dict(_rules(table, row if row is not None else entry.get("key") or {}))
    for name, fragment in fields.items():
        rule = rules.get("" if name == "row" else name)
        if rule is None or not isinstance(fragment, Mapping):
            return False
        if name == "row":
            if (row is not None and _live(rule, row)) != bool(fragment.get("set")):
                return False
        elif row is None or not _holds_field(table, name, rule, fragment, row):
            return False
    return True


def _holds_field(
    table: str, name: str, rule: FieldRule, fragment: Mapping[str, Any], row: Mapping[str, Any]
) -> bool:
    if table == "loom.runtime_overrides":
        value = override_value(row, str(row.get("kind") or ""), rule)
        value = None if value is UNREAD else value
    else:
        value = _read(rule, name, row)
    if rule.kind == "set_diff":
        side = widened(rule, fragment)
        named, held = set(fragment.get(side) or ()), members(rule, value)
        if side == "added":
            return named <= held
        # An emptied set bounds nothing: any member left bounds again.
        return not held if rule.empty_widest else not named & held
    if rule.kind == "presence":
        return (value not in (None, "", 0)) == bool(fragment.get("set"))
    if rule.kind in ("flag_on_restrictive", "flag_off_restrictive"):
        return _truthy(value) == bool(fragment.get("new"))
    if rule.kind == "parent_reach":
        return bool(canon(row.get(name) or "") == canon(fragment.get("new_parent") or ""))
    if "new" in fragment:
        return bool(canon(value) == canon(fragment["new"]))
    if "new_sha256" in fragment:  # recorded by its digest (`governance_journal._fitted`)
        digest = hashlib.sha256(_text(canon(value)).encode()).hexdigest()
        return bool(digest == fragment["new_sha256"])
    return False
