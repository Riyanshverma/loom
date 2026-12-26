"""The namespace facts the authorization gate reads, the ones an all_mine
fan-out narrows by (kind, visibility), and whether a name a path would register
as new is already in use.

The gate is platform code; what it decides on belongs to the domains: which
namespaces of an org are restricted (the directory rows and the code-plane
repo config), which are configured code-plane entries, and what kind each
one is. The identity domain answers through a `NamespaceDirectory`; the
composition root (`server/wiring.py`) hands it in with `use_directory`
before the process serves.

A process nobody wired has no directory: every lookup raises
`DirectoryNotWired`, a `ClassificationUnavailable`, so each gate that denies
on an unreadable directory denies on it too.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from typing import Protocol

from server.core.repo_base import _CHClient


class ClassificationUnavailable(RuntimeError):
    """The restricted set for an org could not be read and no snapshot may stand in."""


class DirectoryNotWired(ClassificationUnavailable):
    """No `NamespaceDirectory` was handed in: this process cannot tell a
    restricted namespace from any other."""


class CodeEntry(Protocol):
    """A configured code-plane entry, as far as authorization reads it."""

    @property
    def classification(self) -> str: ...

    @property
    def org_readable(self) -> bool: ...


class NamespaceDirectory(Protocol):
    async def is_restricted(self, org: str, namespace: str) -> bool:
        """Raises `ClassificationUnavailable` when the directory cannot be
        read and no snapshot may stand in."""
        ...

    async def restricted_set(self, org: str) -> frozenset[str]:
        """Namespaces the directory rows restrict; raises like `is_restricted`."""
        ...

    async def restricted_sets(self, orgs: Sequence[str]) -> dict[str, frozenset[str]]:
        """`restricted_set` of each of `orgs`, read together; raises like `is_restricted`
        when the set of one of them cannot be answered."""
        ...

    def is_restricted_cached(self, org: str, namespace: str) -> bool:
        """The repo config plus the org's cached snapshot, stale or not; no
        I/O, False with no snapshot. For writers that run after the gate."""
        ...

    def may_be_closed(self, org: str, namespace: str) -> bool:
        """Whether the directory row's rule may be `closed`: the org's cached snapshot says
        so, or it holds none. No I/O."""
        ...

    def config_classification(self, org: str, namespace: str) -> str:
        """The repo config's classification, `standard` off the code plane. No I/O."""
        ...

    def code_entry(self, org: str, namespace: str) -> CodeEntry | None:
        """The configured code-plane entry for (org, namespace). No I/O."""
        ...

    def code_entries_once(self) -> AbstractContextManager[None]:
        """A block inside which the reads of the configured code-plane entries
        (`config_classification`, `code_entry` and the rest) derive them once. They read no
        store, but outside it each call derives every entry again: a parse of the
        configuration and a `realpath` and a `stat` of each clone directory."""
        ...

    async def is_repository(
        self, org: str, namespace: str, *, self_service_off_too: bool = False
    ) -> bool:
        """Whether (org, namespace) is a repository: a configured code-plane entry, or an
        active registry row that is not a maintainer's access row, read at the call (one
        this process's snapshot may not hold yet), or inside `repositories_read_once` at
        the org's first call. The registry counts only with code self-service on, unless
        `self_service_off_too`. Raises `ClassificationUnavailable` when the registry cannot
        be read."""
        ...

    async def repositories(self, org: str) -> frozenset[str]:
        """Every repository of `org`: its configured code-plane entries and its registry
        rows that are not a maintainer's access row, whether or not self-service is on, in
        one registry read (once per org inside `repositories_read_once`). Raises
        `ClassificationUnavailable` when the registry cannot be read."""
        ...

    def restricted_code_namespaces(self, org: str) -> set[str]:
        """The configured code-plane entries of `org` classified restricted. No I/O."""
        ...

    async def org_readable_code_namespaces(self, org: str) -> set[str]:
        """The configured code-plane entries of `org` that anyone in the org reads:
        org-readable (`authz.is_org_readable_code_namespace`) and restricted by neither the
        entry nor its directory row (`is_restricted`, which the gate asks first). Raises
        `ClassificationUnavailable` like `is_restricted`."""
        ...

    async def trunk_of(self, org: str, namespace: str) -> str:
        """The trunk whose readers read the repository branch `namespace`; '' when it
        does not take them, and while some live process runs a build that applies no
        branch inheritance. Raises `ClassificationUnavailable` like `is_restricted`."""
        ...

    def inheriting_branches(self, org: str, trunks: Iterable[str]) -> dict[str, tuple[str, ...]]:
        """Each of `trunks` whose branches take its readers, with those branches, as
        `trunk_of` would answer from the org's cached snapshot: none without one. One read
        of the repository entries for all of them, and no store read."""
        ...

    async def audience_granted(self, org: str, grants: Collection[str]) -> frozenset[str]:
        """The repository namespaces of `org` whose own audience grants (`group:<id>`,
        `public`) name one of `grants`, each trunk without the branches that take its
        readers. Kept per org until a change in it; raises `ClassificationUnavailable` like
        `is_restricted`, also when the grants cannot be read."""
        ...

    async def fanout_namespaces(
        self, org: str, namespaces: list[str], kinds: str | None = None
    ) -> list[str]:
        """`namespaces` in order, without the soft-deleted ones, narrowed to `kinds` (a
        comma list; the memory fan-out's by default)."""
        ...

    async def is_deleted(self, org: str, namespace: str) -> bool:
        """Whether `namespace.delete` soft-deleted (org, namespace). Raises
        `ClassificationUnavailable` when the directory cannot be read."""
        ...

    async def public_namespaces(self, org: str, namespaces: list[str]) -> set[str]:
        """Those of `namespaces` whose visibility is public; one of unknown
        visibility is not."""
        ...

    async def in_use(
        self,
        org: str,
        namespace: str,
        *,
        ch: _CHClient | None = None,
        skip_request_traces: bool = False,
    ) -> bool:
        """Whether (org, namespace) holds state a later owner would inherit, registered or
        not: data (a memory only Postgres holds included), a live row of
        `namespace_census.STATE_TABLES`, or a configured code-plane repository or tracker
        namespace. With `skip_request_traces`, the rows a request writes about itself under
        the name it names (`namespace_census.REQUEST_TRACES`) do not count. Raises when
        it cannot be read."""
        ...

    async def org_in_use(self, org: str) -> bool:
        """Whether `org` holds any row, live or not, in a table with an `org` column but
        the log tables the first cell attach leaves out. Raises when it cannot be read."""
        ...


_directory: NamespaceDirectory | None = None


def use_directory(directory: NamespaceDirectory | None) -> None:
    """Hand in the process's directory (None takes it away again)."""
    global _directory
    _directory = directory


def directory() -> NamespaceDirectory:
    if _directory is None:
        raise DirectoryNotWired("no namespace directory is wired into this process")
    return _directory


_repositories: ContextVar[dict[str, frozenset[str]] | None] = ContextVar(
    "loom_repositories_read_once", default=None
)


@contextmanager
def repositories_read_once(namespaces: Sequence[str] | None = None) -> Iterator[None]:
    """For a caller about to ask the gate at writer or above about `namespaces` of an org
    (`learnings.quality` with no namespace, `skills.reach`). With two or more,
    `is_repository` inside it reads an org's repositories in one statement at the org's
    first call and answers the org's later calls from that read, instead of one read per
    check. With fewer than two it does nothing: each check keeps its `LIMIT 1` key read,
    where the org read reads every registry row of the org. With None, for a request whose
    org-wide reads each ask for an org's repositories (`repositories`, which reads the org
    whole anyway), they share one read. Inside an open one it keeps that one's reads.
    Wrap reads only: a repository registered inside it is not seen."""
    if (namespaces is not None and len(namespaces) < 2) or _repositories.get() is not None:
        yield
        return
    token = _repositories.set({})
    try:
        yield
    finally:
        _repositories.reset(token)


def repositories_read() -> dict[str, frozenset[str]] | None:
    """The repositories read inside `repositories_read_once`, by org, for the directory
    to fill and answer from; None outside it."""
    return _repositories.get()


def code_entries_once() -> AbstractContextManager[None]:
    """`NamespaceDirectory.code_entries_once` of the wired directory, for a caller about to
    ask the gate about many namespaces; an empty block without one."""
    return nullcontext() if _directory is None else _directory.code_entries_once()


__all__ = [
    "ClassificationUnavailable",
    "CodeEntry",
    "DirectoryNotWired",
    "NamespaceDirectory",
    "code_entries_once",
    "directory",
    "repositories_read",
    "repositories_read_once",
    "use_directory",
]
