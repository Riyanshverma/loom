"""The content profile's fault cases. A case belongs to the change that adds its mechanism
and lands with that change's code: `PLAN` names every case and its one owner, and
`registry` refuses a case registered twice, one its owner's plan does not hold and one that
does not name what its fault acts on. The census (census.py) counts the content-shard
tables, lease kinds and workers a case lists as covered.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from scripts.gates.testsupport.fault_gate.schedule import Phase, Step

# What a case's fault may act on: Loom's processes, a fault proxy on Loom's side of a store
# connection, a ClickHouse or Postgres container, the bucket, the stub upstream and its
# permission feed, or the stub embedder.
TARGETS = frozenset(
    {"process", "proxy", "clickhouse", "postgres", "bucket", "upstream", "embedder"}
)

# Owner (the change that adds the mechanism) -> the names of its cases.
PLAN: Mapping[str, frozenset[str]] = {
    "content-writers": frozenset(
        {
            "writer-takeover-mid-batch",
            "lost-lease-take",
            "bucket-count-change",
            "batch-log-write-failure",
            "crash-before-sync-entries",
            "holder-lost-mid-forward",
            "stale-lease-address",
            "handover-during-forward",
            "erasure-forwarded-during-backfill",
            "cut-head-insert-then-erasure",
            "handover-holder-dies",
            "lease-with-no-wait",
            "upsert-after-erasure",
            "two-writes-one-head",
            "killed-before-head-insert",
        }
    ),
    "postings-per-namespace": frozenset({"recount-killed-midway"}),
    "content-directory": frozenset(
        {
            "stale-directory-after-flip",
            "directory-read-fails",
            "two-cells-one-shard",
            "rewound-sequence",
        }
    ),
    "resident-vector-search": frozenset(
        {
            "member-lost-mid-search",
            "every-member-restarted",
            "keyed-misses-at-peak",
            "warm-read-fails",
            "returned-before-warm",
            "restarted-after-registry-read",
            "replica-added-or-restarted",
            "parts-searched-before-warm",
            "warm-up-killed",
            "access-widened-during-search",
            "erased-during-search",
            "training-killed",
            "erased-during-relist",
            "lagging-principal-bitmap",
        }
    ),
    "access-groups": frozenset({"stale-principals-cache"}),
    "permission-feed-evidence": frozenset(
        {"feed-gap", "feed-cursor-reset", "lease-lost-during-revocation"}
    ),
    "content-backup-restore": frozenset(
        {
            "shard-restored",
            "org-restore-while-another-writes",
            "restore-then-erasure-and-narrowing",
            "backup-during-batches",
            "erasure-after-backup-start",
            "killed-before-head-insert-then-restore",
            "whole-shard-restore-while-writing",
            "postgres-restored-before-erasure",
            "masking-held-past-backup",
            "postgres-restored-before-finished-erasure",
            "postgres-restored-before-source-key",
            "restored-vectors-of-erased-document",
            "backup-during-training",
        }
    ),
    "ingest-pipeline-at-scale": frozenset(
        {"vector-after-erasure", "embedder-down-past-backpressure", "turn-slot-holder-killed"}
    ),
    "dedicated-shards-and-namespace-move": frozenset(
        {
            "erasure-during-move",
            "interrupted-move",
            "move-target-lost",
            "erasure-before-move-start",
            "erased-at-move-step-3",
            "org-move-interrupted",
            "cold-namespace-searched",
        }
    ),
    "content-erasure-scopes": frozenset(
        {
            "masking-killed",
            "compaction-killed",
            "masking-killed-after-staging",
            "group-deletion-race",
            "lone-list-erased",
            "killed-before-head-insert-after-passes",
        }
    ),
    "erasure-at-pb": frozenset({"org-deletion-killed"}),
    "content-tier-cutover": frozenset({"cutover-shard-lost"}),
    "legal-holds-on-content-shards": frozenset(
        {
            "key-deletion-races-hold",
            "lease-lost-writing-held-keys",
            "hold-survives-erasure-and-retirement",
            "hold-aged-past-log-window",
            "erased-under-document-hold",
            "hold-after-erasure",
            "hold-released-after-masking",
            "erased-then-hold",
        }
    ),
}


# The content mechanisms the plan gives to one owner, which need a case of that owner (or
# its row until the case lands): (kind, name) -> owner. A kind is a shard table, a lease
# kind (its name's text before the first ':') or a worker of server/workers/registry.py.
OWNED: Mapping[tuple[str, str], str] = {
    ("table", "hold_waits"): "legal-holds-on-content-shards",
    ("table", "pass_sets"): "content-erasure-scopes",
    ("table", "vector_codes"): "resident-vector-search",
    ("table", "vector_centres"): "resident-vector-search",
    ("table", "access_principal_groups"): "resident-vector-search",
    ("lease", "content-writer"): "content-writers",
    ("lease", "content-warm"): "resident-vector-search",
    ("worker", "content_warmth"): "resident-vector-search",
    ("worker", "content_recount"): "postings-per-namespace",
    ("worker", "content_masking"): "content-erasure-scopes",
    ("worker", "content_compaction"): "content-erasure-scopes",
}


@dataclass(frozen=True)
class Case:
    """One fault case: what it shows, what its fault acts on (TARGETS), its phase on the
    content profile's timeline, and the content-shard tables, lease kinds and workers it
    covers."""

    name: str
    owner: str
    shows: str
    targets: tuple[str, ...]
    phase: Phase
    tables: tuple[str, ...] = ()
    leases: tuple[str, ...] = ()
    workers: tuple[str, ...] = ()


class CaseRefused(ValueError):
    """A case the registry does not take."""


def registry(cases: Iterable[Case]) -> dict[str, Case]:
    """The cases by name, each checked against the plan."""
    taken: dict[str, Case] = {}
    for case in cases:
        if case.name in taken:
            raise CaseRefused(f"case {case.name} is registered twice")
        if case.name not in PLAN.get(case.owner, ()):
            raise CaseRefused(f"case {case.name} is not a case of {case.owner} in the plan")
        if not case.targets:
            raise CaseRefused(f"case {case.name} does not declare what its fault acts on")
        unknown = sorted(set(case.targets) - TARGETS)
        if unknown:
            raise CaseRefused(f"case {case.name} acts on unknown targets {unknown}")
        taken[case.name] = case
    return taken


def _directory(name: str, shows: str, targets: tuple[str, ...]) -> Case:
    """A content directory case: one step that runs it in a child (directory_cases.py)."""
    phase = Phase(name, 2, (Step("directory_case", args={"case": name}),))
    return Case(name, "content-directory", shows, targets, phase, tables=("placement",))


# The registered cases, which each owner adds with its mechanism.
CASES: Mapping[str, Case] = registry(
    (
        _directory(
            "stale-directory-after-flip",
            "a reader a generation behind the shard's placement row re-reads the directory;"
            " two generations behind, it refuses",
            ("postgres", "clickhouse"),
        ),
        _directory(
            "directory-read-fails",
            "a directory read cut mid-request refuses the read and answers nothing from a shard",
            ("proxy",),
        ),
        _directory(
            "two-cells-one-shard",
            "two orgs placed from two cells with the same sequence values on one pooled shard"
            " get distinct ids and read only their own",
            ("postgres",),
        ),
        _directory(
            "rewound-sequence",
            "place refuses the ids a rewound sequence issues again",
            ("postgres",),
        ),
    )
)
