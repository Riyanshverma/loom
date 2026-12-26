"""An in-memory directory of declaration owners at one indexed commit."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from loom.file_links import Link, connected, read_links
from loom.file_selection import (
    _complete,
    _locations,
    _ordered_anchors,
    definition_reference,
    looks_named,
    repository_path,
)
from loom.file_sources import SourceCatalog, source_catalog, source_paths
from loom.file_topics import Topic, match, topic
from loom.pointers import implementation_path

_FILES = 500
_ROWS = 8192
_SHA = re.compile("(?!0{40})[0-9a-f]{40}")


@dataclass(frozen=True, slots=True)
class _Declaration:
    path: str
    kind: str
    qualified: str
    name: str


def _module(path: str, rows: list[_Declaration], file: Mapping[str, Any]) -> Topic:
    size = file.get("size_bytes")
    return topic(
        path,
        ((r.name, r.qualified, r.kind) for r in rows),
        size_bytes=size if type(size) is int else None,
        loc=file["loc"],
    )


@dataclass(frozen=True, slots=True)
class FileCatalog:
    """A caller-owned snapshot for implementation triage at one commit.

    Keep it with the reader and repository that requested it. Lookups are local.
    Discard it on a change of reader, scope, index contents or checkout.
    """

    org: str
    namespace: str
    commit: str
    trace_run_id: str
    path_prefix: str
    extension: str
    _owners: Mapping[str, tuple[_Declaration, ...]] = field(repr=False)
    _modules: tuple[Topic, ...] = field(repr=False)

    _links: tuple[Link, ...] = field(default=(), repr=False)

    def _matches(self, name: str) -> list[_Declaration]:
        leaf = name.rsplit(".", 1)[-1]
        return [
            row
            for row in self._owners.get(leaf, ())
            if ("." + row.qualified.replace("::", ".")).endswith("." + name)
        ]

    @property
    def source_paths(self) -> tuple[str, ...]:
        """All required implementation paths, or () if the listing cannot take sources."""
        return source_paths(self._modules) if len(self._modules) <= _FILES else ()

    def with_sources(
        self, sources: Mapping[str, str], *, expected_commit: str
    ) -> SourceCatalog | None:
        """Index the caller's authorized, unmodified checkout in memory, or return None.

        Check repository, revision and access before supplying the complete texts.
        The listing can confirm byte and line counts but cannot verify file contents.
        """
        return source_catalog(self, sources, expected_commit)

    def _linked(self, anchors: tuple[str, ...]) -> tuple[str, ...]:
        """Use a path for each distinct named endpoint, preserving mention order."""
        if not 2 <= len(anchors) <= 3:
            return ()
        owners: list[str] = []
        for name in anchors:
            paths = {r.path for r in self._matches(name)}
            if len(paths) != 1:
                return ()
            owners.append(next(iter(paths)))
        return tuple(owners) if len(set(owners)) == len(owners) else ()

    def shortlist(self, query: str, *, expected_commit: str) -> tuple[str, ...]:
        """Return candidate paths or () to ask the live index. No network or model calls."""
        query = query.strip()
        if self.commit != expected_commit or not query or len(query) > 256 or not query.isascii():
            return ()
        name, implementation = definition_reference(query)
        if looks_named(name):
            matches = self._matches(name.replace("::", "."))
            # A contract and the code implementing it can live in different files.
            if implementation and any(d.kind != "function" for d in matches):
                return ()
            paths = {d.path for d in matches}
            return tuple(paths) if len(paths) == 1 else ()
        if anchors := _ordered_anchors(query):
            named = self._linked(anchors)
            return _locations(query, named or connected(query, anchors, self._owners, self._links))
        if query.isidentifier():
            matches = self._matches(query)
            if matches:
                # For a bare verb, the module function can wrap same-named methods.
                top = [
                    d.path
                    for d in matches
                    if d.path.endswith(".py")
                    and d.kind == "function"
                    and d.qualified == d.path[:-3].replace("/", ".") + "::" + query
                ]
                return tuple(top) if len(top) == 1 and len(matches) > 1 else ()
        answer = _locations(query, match(self._modules, query))
        return answer or connected(query, (), self._owners, self._links)


def _declaration(path: str, loc: int, row: Any) -> _Declaration | None:
    if not isinstance(row, Mapping):
        return None
    name, qualified, kind = row.get("name"), row.get("qualified_name"), row.get("kind")
    start, end = row.get("start_line"), row.get("end_line")
    if (
        not isinstance(name, str)
        or not name.isprintable()
        or not 0 < len(name) <= 1024
        or not isinstance(qualified, str)
        or not qualified.isprintable()
        or not 0 < len(qualified) <= 2048
        or not isinstance(kind, str)
        or kind
        not in (
            "function",
            "method",
            "class",
            "struct",
            "interface",
            "enum",
            "type",
            "record",
            "fixture",
            "trait",
        )
        or row.get("tier") not in ("treesitter", "scip")
        or type(start) is not int
        or type(end) is not int
        or not 1 <= start <= end <= loc
    ):
        return None
    return _Declaration(path, kind, qualified, name)


def _file(row: Any) -> tuple[str, list[_Declaration]] | None:
    if not isinstance(row, Mapping):
        return None
    path, loc, revision = row.get("path"), row.get("loc"), row.get("indexed_commit")
    declarations = row.get("declarations")
    if (
        not isinstance(path, str)
        or len(path) > 1024
        or not repository_path(path)
        or type(loc) is not int
        or not 0 <= loc < 2**32
        or not isinstance(revision, str)
        or not _SHA.fullmatch(revision)
        or not isinstance(declarations, list)
        or len(declarations) > _ROWS
    ):
        return None
    records: list[_Declaration] = []
    for item in declarations:
        definition = _declaration(path, loc, item)
        if definition is None:
            return None
        records.append(definition)
    return path, records


def catalog_request(org: str, namespace: str, path_prefix: str, extension: str) -> dict[str, Any]:
    if not namespace or namespace == "-" or namespace != namespace.strip():
        raise ValueError("a file catalog needs a code namespace")
    if extension and not re.fullmatch(r"\.[a-zA-Z0-9][a-zA-Z0-9_+-]{0,24}", extension):
        raise ValueError("expected a file extension such as .go")
    if path_prefix and (
        not path_prefix.endswith("/")
        or len(path_prefix) > 500
        or not repository_path(path_prefix[:-1])
    ):
        raise ValueError("expected a relative directory prefix with a trailing slash")
    request: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "glob": "**/*" + extension if extension else "**",
        "limit": _FILES,
        "include_declarations": True,
    }
    if path_prefix:
        request["path_prefix"] = path_prefix
    return request


def from_files(
    org: str,
    namespace: str,
    reply: Mapping[str, Any],
    *,
    path_prefix: str = "",
    extension: str = "",
    include_links: bool = False,
) -> FileCatalog | None:
    """A missing or cut file could contain a conflicting declaration."""
    files, state = reply.get("files"), reply.get("as_of")
    trace = reply.get("trace_run_id", "")
    if (
        not _complete(reply)
        or reply.get("note")
        or reply.get("cut") is not None
        or reply.get("set_changed")
        or reply.get("ignored_args")
        or reply.get("namespaces_unread_count")
        or reply.get("degraded")
        or reply.get("not_covered")
        or reply.get("namespace", namespace) != namespace
        or reply.get("org", org) != org
        or not isinstance(files, list)
        or not 1 <= len(files) <= _FILES
        or type(reply.get("total")) is not int
        or reply["total"] != len(files)
        or reply.get("truncated") is not False
        or not isinstance(state, Mapping)
        or state.get("status") != "fresh"
        or not isinstance(commit := state.get("commit"), str)
        or not _SHA.fullmatch(commit)
        or not isinstance(trace, str)
    ):
        return None
    owners: dict[str, list[_Declaration]] = defaultdict(list)
    modules: list[Topic] = []
    by_file: list[list[_Declaration]] = []
    paths: set[str] = set()
    count = 0
    for row in files:
        checked = _file(row)
        if checked is None:
            return None
        path, records = checked
        count += len(records)
        if (
            path in paths
            or count > _ROWS
            or not path.startswith(path_prefix)
            or not path.endswith(extension)
            or row.get("namespace", namespace) != namespace
            or row.get("org", org) != org
        ):
            return None
        paths.add(path)
        by_file.append(records)
        if implementation_path(path):
            modules.append(_module(path, records, row))
            for record in records:
                owners[record.name].append(record)
    if not owners:
        return None
    by_name = MappingProxyType({k: tuple(v) for k, v in owners.items()})
    return FileCatalog(
        org,
        namespace,
        commit,
        trace,
        path_prefix,
        extension,
        by_name,
        tuple(modules),
        read_links(files, by_file) if include_links else (),
    )
