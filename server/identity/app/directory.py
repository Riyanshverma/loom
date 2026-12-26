"""The identity domain's answers to the authorization gate's namespace
questions (`server.auth.directory.NamespaceDirectory`): the classification
cache, the code-plane repo config and the kind directory, read at call time;
which repository branches take their trunk's readers; and whether a name a path
would register as new already holds data or grants."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Literal

from server.auth.directory import ClassificationUnavailable, repositories_read
from server.code.app.index import inheritance_state
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.core.ch import sequential_reads
from server.core.errors import BackendUnavailableError
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient
from server.erasure.app import ledger_reads
from server.identity.app import namespace_classification, namespace_kinds, namespace_visibility
from server.identity.store import namespace_census
from server.settings import settings
from server.tracker.domain.namespaces import tracker_namespace

log = logging.getLogger(__name__)


def _registry_unread(org: str, namespace: str, e: Exception) -> ClassificationUnavailable:
    log.warning(
        "repository registry read failed for %s/%s: %s",
        log_value(org),
        log_value(namespace),
        log_value(e),
    )
    return ClassificationUnavailable("the repository registry could not be read")


@dataclass(frozen=True)
class BranchInheritance:
    """A branch's inheritance as `code.repos` states it (`branch_inheritance`)."""

    field: bool | None = None
    state: Literal["", "inherits", "from_upgrade", "off"] = ""
    blocked_by: inheritance.Blocked = ""


async def inheriting_trunk(org: str, namespace: str) -> str:
    """The trunk whose readers read the branch `namespace`, '' when it does not take them,
    whether or not the fleet applies inheritance yet. A lookup in the entry index
    (`repos.entry_index`), and the org's classification snapshot, read when it lapsed:
    `ClassificationUnavailable` when it cannot be read."""
    cfg, trunk = repos.entry_index().entries.get((org, namespace), (None, None))
    if cfg is None or trunk is None:
        return ""
    await namespace_classification.restricted_set(org)
    branch = namespace_classification.branch_access(cfg)
    if inheritance.inherits(branch, namespace_classification.branch_access(trunk)):
        return trunk.namespace
    return ""


def branch_trunk(org: str, namespace: str) -> RepoConfig | None:
    """The trunk entry of the repository branch `namespace`; None for a trunk, for an
    entry whose repository has none, for a branch registered before its trunk, for another
    entry on `master` or `main`, and for a name no entry holds. Grouped by repository
    (`repos.entry_index`), as the gate groups entries, where `repos.trunk_entry` groups
    them by mirror. No I/O."""
    return repos.entry_index().entries.get((org, namespace), (None, None))[1]


def access_trunk(org: str, namespace: str) -> str:
    """The namespace of the repository entry `namespace`'s trunk (`branch_trunk`), whose
    access change reaches every branch that takes its readers: its own on a trunk, '' for
    an entry `branch_trunk` gives none that is not its repository's trunk, and for a name
    no entry holds. Unlike `memory_links.trunk_namespace`, it honours an operator entry's
    `trunk` key. No I/O."""
    index = repos.entry_index()
    if (trunk := index.entries.get((org, namespace), (None, None))[1]) is not None:
        return trunk.namespace
    return namespace if (org, namespace) in index.trunks else ""


async def trunk_branches(org: str, trunk: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The branches of `trunk` that take its readers, and those that keep their own,
    whether or not the fleet applies inheritance yet: what `code.repo.set_access` on the
    trunk changes and leaves. The org's classification snapshot is read when it lapsed:
    `ClassificationUnavailable` when it cannot be read."""
    if not repos.entry_index().branches.get((org, trunk)):
        return (), ()  # no branch: nothing to read
    await namespace_classification.restricted_set(org)
    return _split_branches(repos.entry_index(), org, trunk)


def branches_of(org: str, trunk: str) -> frozenset[str]:
    """The namespaces of `trunk`'s branches as this process lists them
    (`repos.entry_index`), those that take its readers and those that keep their own. No
    I/O."""
    return frozenset(cfg.namespace for cfg in repos.entry_index().branches.get((org, trunk), ()))


def _split_branches(
    index: repos.EntryIndex, org: str, trunk: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`trunk_branches` from `index` and the org's cached snapshot: none without one. No
    I/O."""
    branches = index.branches.get((org, trunk))
    if not branches:
        return (), ()
    given = namespace_classification.branch_access(index.entries[(org, trunk)][0])
    taking: list[str] = []
    keeping: list[str] = []
    for cfg in branches:
        inherits = inheritance.inherits(namespace_classification.branch_access(cfg), given)
        (taking if inherits else keeping).append(cfg.namespace)
    return tuple(taking), tuple(keeping)


async def branch_inheritance(org: str, namespace: str) -> BranchInheritance:
    """How `code.repos` states the branch's inheritance: its stored or configured value,
    whether it takes its trunk's readers (`inherits`), or will once every live process
    runs migration 339 (`from_upgrade`), or keeps its own (`off`, with the reason, the
    entry index's where its repository's trunk entries give it no trunk); all empty for a
    trunk and for an entry whose repository has none."""
    index = repos.entry_index()
    cfg, trunk = index.entries.get((org, namespace), (None, None))
    if cfg is None:
        return BranchInheritance()
    if trunk is None:
        if kept_own := index.kept_own.get((org, namespace)):
            return BranchInheritance(cfg.inherits_trunk_access, "off", kept_own)
        return BranchInheritance()
    try:
        await namespace_classification.restricted_set(org)
    except ClassificationUnavailable:
        return BranchInheritance(cfg.inherits_trunk_access, "off", "unknown")
    blocked = inheritance.blocked_by(
        namespace_classification.branch_access(cfg),
        namespace_classification.branch_access(trunk),
    )
    if blocked:
        return BranchInheritance(cfg.inherits_trunk_access, "off", blocked)
    if inheritance_state.applied():
        return BranchInheritance(cfg.inherits_trunk_access, "inherits")
    return BranchInheritance(cfg.inherits_trunk_access, "from_upgrade")


def configured_restricted_pairs() -> set[tuple[str, str]]:
    return {
        (cfg.org, cfg.namespace)
        for cfg in repos.config_entries()
        if cfg.classification == "restricted"
    }


class IdentityDirectory:
    async def is_restricted(self, org: str, namespace: str) -> bool:
        return await namespace_classification.is_restricted(org, namespace)

    async def restricted_set(self, org: str) -> frozenset[str]:
        return await namespace_classification.restricted_set(org)

    async def restricted_sets(self, orgs: Sequence[str]) -> dict[str, frozenset[str]]:
        return await namespace_classification.restricted_sets(orgs)

    def is_restricted_cached(self, org: str, namespace: str) -> bool:
        return namespace_classification.is_restricted_cached(org, namespace)

    def may_be_closed(self, org: str, namespace: str) -> bool:
        return namespace_classification.may_be_closed(org, namespace)

    def config_classification(self, org: str, namespace: str) -> str:
        return namespace_classification.config_classification(org, namespace)

    def code_entry(self, org: str, namespace: str) -> RepoConfig | None:
        return repos.config_entry(org, namespace)

    def code_entries_once(self) -> AbstractContextManager[None]:
        return repos.derived_once()

    async def is_repository(
        self, org: str, namespace: str, *, self_service_off_too: bool = False
    ) -> bool:
        if self.code_entry(org, namespace) is not None:
            return True
        from server.code.app.index import repo_registry

        repositories = repositories_read()
        reads = settings.code_self_service_enabled or self_service_off_too
        try:
            if repositories is None or not reads:
                return await repo_registry.registered(
                    org, namespace, self_service_off_too=self_service_off_too
                )
            if org not in repositories:  # a failed read is not kept: the next call reads again
                repositories[org] = await repo_registry.registered_namespaces(
                    org, self_service_off_too=True
                )
            return namespace in repositories[org]
        except Exception as e:  # an unread registry is an outage: a 503 unless a grant admits
            raise _registry_unread(org, namespace, e) from e

    async def repositories(self, org: str) -> frozenset[str]:
        from server.code.app.index import repo_registry

        configured = {cfg.namespace for cfg in repos.config_entries() if cfg.org == org}
        read = repositories_read()
        try:
            if read is not None and org in read:
                registered = read[org]
            else:
                registered = await repo_registry.registered_namespaces(
                    org, self_service_off_too=True
                )
        except Exception as e:  # an unread registry hides the org's rollups, never widens them
            raise _registry_unread(org, "*", e) from e
        if read is not None:
            read[org] = registered
        return frozenset(configured) | registered

    def restricted_code_namespaces(self, org: str) -> set[str]:
        return {
            namespace for entry_org, namespace in configured_restricted_pairs() if entry_org == org
        }

    async def org_readable_code_namespaces(self, org: str) -> set[str]:
        restricted = await namespace_classification.restricted_set(org)
        return {
            cfg.namespace
            for cfg in repos.config_entries()
            if cfg.org == org
            and cfg.classification != "restricted"
            and cfg.org_readable
            and cfg.namespace not in restricted
        }

    async def trunk_of(self, org: str, namespace: str) -> str:
        if not inheritance_state.applied():
            return ""
        return await inheriting_trunk(org, namespace)

    def inheriting_branches(self, org: str, trunks: Iterable[str]) -> dict[str, tuple[str, ...]]:
        if not inheritance_state.applied():
            return {}
        index = repos.entry_index()
        found: dict[str, tuple[str, ...]] = {}
        for trunk in trunks:
            if taking := _split_branches(index, org, trunk)[0]:
                found[trunk] = taking
        return found

    async def audience_granted(self, org: str, grants: Collection[str]) -> frozenset[str]:
        from server.code.app import repo_audience

        try:
            return await repo_audience.granted_namespaces(org, grants)
        except BackendUnavailableError as e:  # unread grants open nothing
            raise ClassificationUnavailable(
                "the repositories' audience grants could not be read"
            ) from e

    async def fanout_namespaces(
        self, org: str, namespaces: list[str], kinds: str | None = None
    ) -> list[str]:
        """Unknown kinds stay: the kind directory can only narrow, never widen."""
        if not namespaces:
            return namespaces
        gone = await namespace_kinds.deleted(org)
        live = [ns for ns in namespaces if ns not in gone]
        keep = namespace_kinds.fanout_kinds(kinds)
        if not keep:
            return live
        return namespace_kinds.keep_kinds(live, await namespace_kinds.kind_map(org), keep)

    async def is_deleted(self, org: str, namespace: str) -> bool:
        try:
            return namespace in await namespace_kinds.deleted(org, fail_closed=True)
        except BackendUnavailableError as e:
            raise ClassificationUnavailable("the namespace directory could not be read") from e

    async def public_namespaces(self, org: str, namespaces: list[str]) -> set[str]:
        visibility = await namespace_visibility.visibility_map(org, namespaces)
        return {ns for ns, vis in visibility.items() if vis == "public"}

    async def in_use(
        self,
        org: str,
        namespace: str,
        *,
        ch: _CHClient | None = None,
        skip: frozenset[str] = frozenset(),
        skip_request_traces: bool = False,
    ) -> bool:
        """A configured code-plane entry or tracker namespace is in use before its
        registry row or first row lands; any other name when Postgres holds a row of it (in
        place of the ClickHouse legs `ledger_reads.pg_answered_tables` names) or
        `namespace_census.in_use` finds a row (in the census and state tables not in `skip`
        nor, with `skip_request_traces`, in `namespace_census.REQUEST_TRACES`), read
        sequentially: one another replica wrote a moment ago counts."""
        if self.code_entry(org, namespace) is not None:
            return True
        if tracker_namespace(org, namespace) is not None:
            return True
        if await ledger_reads.pg_holds_namespace(org, namespace):
            return True
        if skip_request_traces:
            skip = skip | namespace_census.REQUEST_TRACES
        tables = [t for t in ledger_reads.namespace_tables() if t not in skip]
        pg_answered = ledger_reads.pg_answered_tables()
        with sequential_reads():
            return await namespace_census.in_use(
                org, namespace, tables, ch=ch, pg_answered=pg_answered, skip_state=skip
            )

    async def org_in_use(self, org: str) -> bool:
        """Whether `org` holds any row of a table with an `org` column but the log tables,
        read sequentially (`namespace_census.org_in_use`), or Postgres holds one not yet
        delivered (`ledger_reads.pg_holds_org`)."""
        if await ledger_reads.pg_holds_org(org):
            return True
        with sequential_reads():
            return await namespace_census.org_in_use(org)
