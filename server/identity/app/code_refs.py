"""Code refs of vocabulary entries resolved against the code index: each in the index of a
repository the caller can read, refused with a message that names the ref, says why and
what to do (docs/features/team-vocabulary.md#code-refs).

A repository the caller cannot read is answered as an unknown one, and is never named or
counted in a refusal, so no answer confirms that it exists.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, TypedDict

from server.auth import machines
from server.code.app import memory_links
from server.code.app.repo_scope import (
    Repository,
    namespace_repo_tag,
    readable_repository,
    repositories_by_id,
    stored_repository,
)
from server.code.app.repos import repo_slug
from server.code.domain.anchor import Definition, bare_name, names_symbol
from server.code.domain.declaration import CONTAINER_KINDS
from server.code.domain.index.remote import (
    entry_host_owner_name,
    entry_tag,
    repo_id_of,
    written_ref,
)
from server.code.domain.index.repos import RegistryUnread, configured_repos
from server.core import instances
from server.core.errors import OverloadedError, ValidationError
from server.core.listed_names import quoted_name, quoted_names
from server.identity.domain.code_refs import (
    ParsedRef,
    RefSyntax,
    parse_ref,
    shown_ref,
    split_stored,
    stored_ref,
)
from server.identity.domain.vocabulary import CODE_REFS_MIGRATION, VOCABULARY_MIGRATION
from server.identity.store import ontology as store

# not settings: how many names a refusal lists, out of how many a file's read holds
_LISTED: Final = 5
_FILE_NAMES_READ: Final = 50

_TEXT: Final = {
    "ref_syntax.empty": (
        "Not registered: code ref {index} is empty; write <repo>:<path>#<Symbol>, or remove it."
    ),
    "ref_syntax.no_path": (
        "Not registered: code ref {index} {text} names no file; write <repo>:<path>#<Symbol>."
    ),
    "ref_syntax.colon_in_path": (
        "Not registered: code ref {index} {text}: a path cannot hold ':'; write "
        "<repo>:<path>#<Symbol>, with ':' only after the repository."
    ),
    "ref_syntax.hash_in_symbol": (
        "Not registered: code ref {index} {text}: a symbol cannot hold '#'; write one '#', "
        "before the symbol."
    ),
    "ref_syntax.path_escape": (
        "Not registered: code ref {index} {text}: the path leaves the repository; write it "
        "from the repository root, without '..' or a leading '/'."
    ),
    "ref_repository_required": (
        "Not registered: code ref {index} {text} names no repository; write it as "
        "{example}{readable}."
    ),
    "ref_repository_unknown": (
        "Not registered: code ref {index} {text}: no repository {repo} that you can read; "
        "add it with code.repo.add (Add repository on the Repositories page), or ask an "
        "admin of its code namespace for viewer."
    ),
    "ref_repository_ambiguous": (
        "Not registered: code ref {index} {text}: {repo} names {n} repositories you can "
        "read; write one by id: {candidates}."
    ),
    "ref_not_indexed": (
        "Not registered: code ref {index} {text}: {repo} is configured but not indexed "
        "yet; it can be referenced once its first index finishes (`loom code backfill` "
        "starts one)."
    ),
    "ref_path_missing": (
        "Not registered: code ref {index} {text}: {path} is not in {repo} at {head}; write "
        "the path from the repository root."
    ),
    "ref_symbol_missing": (
        "Not registered: code ref {index} {text}: no {symbol} in {path}; {then}."
    ),
    "ref_symbol_ambiguous": (
        "Not registered: code ref {index} {text}: {symbol} names {n} symbols in {path} "
        "({names}); write the qualified name."
    ),
}


@dataclass(frozen=True, slots=True)
class ResolvedRef:
    stored: str  # id form
    shown: str  # display form
    repo_id: str
    repo_name: str  # owner/name (Repository.name)
    code_namespace: str  # trunk
    path: str
    qualified_name: str  # '' for a file ref
    symbol_kind: str  # Definition.kind; '' for a file ref or a kept ref
    def_kind: str  # 'leaf' | 'container' | 'file'; '' for a kept ref
    head: str  # the indexed head at resolution; '' for a kept ref
    signature: str  # at most 500 characters; '' for a file ref or a kept ref
    kept: bool  # equal to a stored ref that is not Missing: not resolved again


async def code_refs_writable() -> bool:
    """Whether a code ref may be stored: every live replica runs the vocabulary columns'
    migration and the refs table's (`CODE_REFS_MIGRATION`), so no build writes an entry's
    refs without the rows that follow them; read at most once per `instances.FLEET_CACHE_S`
    per process. Every writer of refs asks this gate, so the migrations refs need are
    listed in one place."""
    return await instances.fleet_at_cached(max(VOCABULARY_MIGRATION, CODE_REFS_MIGRATION))


async def require_code_refs_writable() -> None:
    """503 `rollout_incomplete` until `code_refs_writable`."""
    if not await code_refs_writable():
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )


async def readable_repo_ids(org: str, repo_ids: Iterable[str]) -> frozenset[str]:
    """The ids among `repo_ids` the caller may read. Fails closed: an unread registry or a
    grant that could not be read leaves the id out (`readable_repository`)."""
    ids = list(dict.fromkeys(repo_ids))
    found = await asyncio.gather(
        *(readable_repository(org, repo=f"repo:{rid}", namespace="") for rid in ids)
    )
    return frozenset(
        rid for rid, f in zip(ids, found, strict=True) if f and f.repository.repo_id == rid
    )


async def readable_kept_repository(org: str, repo: str) -> Repository | None:
    """The repository of the id `repo` names whose index the stored refs of that id are
    checked in (`stored_repository`), when the caller may read it and the one named: of two
    names over one remote, which share its id, the first configured."""
    named = await readable_repository(org, repo=repo, namespace="")
    if named is None or stored_repository(org, named.repository.repo_id) == named.repository:
        return named.repository if named else None
    kept = await readable_repository(org, repo=f"repo:{named.repository.repo_id}", namespace="")
    return kept.repository if kept else None


async def namespace_repositories(org: str, namespace: str) -> list[Repository]:
    """The configured repositories a namespace's vocabulary is about, each once, in this
    order: the namespace's own, the document repository of its anchor rules, then those
    the stored refs of its entries that are not retired point at. No access check.
    RegistryUnread propagates."""
    from server.knowledge.app.document_rules import anchor_rules_of

    rules, refs = await asyncio.gather(
        anchor_rules_of(org, namespace), store.read_live_code_refs(org, namespace)
    )
    ids = [
        namespace_repo_tag(org, namespace).removeprefix("repo:"),
        rules.document_repo,
        *(split_stored(ref)[0] for ref in refs),
    ]
    by_id = repositories_by_id(org)
    return [by_id[rid] for rid in dict.fromkeys(ids) if rid in by_id]


async def resolve_refs(
    org: str, namespace: str, texts: Sequence[str], *, stored: Mapping[str, str]
) -> list[ResolvedRef]:
    """Each text resolved in the index of a repository the caller can read, in order and
    each stored form once; the first refusal by position raises 422 with `reason`,
    `index` (1-based) and the `text`. `stored` maps the entry's stored refs to the state
    of their live row ('' none): one whose row is live and not `missing` is kept as
    stored once its repository is readable, with no index read, so an entry stays
    editable after its code moved."""
    defaults = await ref_defaults(org, namespace, texts)
    answers = await asyncio.gather(
        *(_resolve(org, i, text, stored, defaults) for i, text in enumerate(texts, start=1)),
        return_exceptions=True,
    )
    resolved: dict[str, ResolvedRef] = {}
    for answer in answers:
        if isinstance(answer, BaseException):
            raise answer
        resolved.setdefault(answer.stored, answer)
    return list(resolved.values())


async def ref_defaults(org: str, namespace: str, texts: Sequence[str]) -> list[Repository]:
    """The repositories a ref of `texts` that names none resolves in
    (`namespace_repositories`), read only when one names none; none when the registry is
    unread, as for a namespace with none."""
    if not any(_names_no_repository(text) for text in texts):
        return []
    try:
        return await namespace_repositories(org, namespace)
    except RegistryUnread:  # unread: closed, as a namespace with none
        return []


async def resolve_ref(org: str, text: str, defaults: Sequence[Repository]) -> ResolvedRef:
    """One ref resolved as `resolve_refs` resolves the first ref of a list no entry stores,
    with `defaults` read once (`ref_defaults`) for a caller that resolves many refs one at
    a time, so that each is refused on its own."""
    return await _resolve(org, 1, text, {}, defaults)


async def stored_forms(
    org: str, texts: Iterable[str], defaults: Sequence[Repository]
) -> dict[str, str]:
    """The id form of each text in a repository the caller reads, with no index read and
    each repository written looked up once: for a ref only compared with stored refs and
    never written, which may name a place the code no longer holds. '' for a text that
    does not parse, or whose repository `resolve_ref` refuses."""
    parsed: dict[str, ParsedRef | None] = {}
    for text in dict.fromkeys(texts):
        try:
            parsed[text] = parse_ref(text)
        except RefSyntax:
            parsed[text] = None
    repos: dict[str, Repository] = {}
    for written in dict.fromkeys(p.repo for p in parsed.values() if p is not None):
        try:
            repos[written] = await repository_of(org, written, _unworded, defaults)
        except ValidationError:
            continue
    return {
        text: stored_ref(repos[p.repo].repo_id, p.path, p.symbol)
        if p is not None and p.repo in repos
        else ""
        for text, p in parsed.items()
    }


def _unworded(reason: str, **_: Any) -> ValidationError:
    """A repository refusal `stored_forms` drops unread, so it builds no message."""
    return ValidationError(reason, reason=reason)


def _names_no_repository(text: str) -> bool:
    try:
        return not parse_ref(text).repo
    except RefSyntax:
        return False


async def _resolve(
    org: str, index: int, text: str, stored: Mapping[str, str], defaults: Sequence[Repository]
) -> ResolvedRef:
    try:
        parsed = parse_ref(text)
    except RefSyntax as e:
        message = _TEXT[f"ref_syntax.{e.reason}"].format(index=index, text=quoted_name(text))
        raise ValidationError(
            message, reason="ref_syntax", index=index, text=text, detail=e.reason
        ) from None
    refused = _Refusal(index, text, parsed)
    repo = await repository_of(org, parsed.repo, refused, defaults)
    ref = _Place(repo, parsed)
    if stored.get(ref.stored) not in (None, "", "missing"):
        return ref.resolved(parsed.symbol, kept=True)
    head = await memory_links.indexed_head(org, repo.code_namespace)
    if not head:
        raise refused("ref_not_indexed", repo=repo.name)
    if parsed.path not in await memory_links.present_paths(org, repo.code_namespace, [parsed.path]):
        raise refused("ref_path_missing", repo=repo.name, head=head[:12])
    if not parsed.symbol:
        return ref.resolved("", def_kind="file", head=head)
    named = await _named(org, repo.code_namespace, parsed.path, parsed.symbol)
    if len(named) > 1:
        names = [d.qualified_name for d, _ in named]
        raise refused("ref_symbol_ambiguous", n=len(names), names=names[:_LISTED])
    if not named:
        defined = await memory_links.names_in_file(
            org, repo.code_namespace, parsed.path, limit=_FILE_NAMES_READ
        )
        written = bare_name(parsed.symbol)
        closest = sorted(defined, key=lambda n: (_edits(written, n), n))[:_LISTED]
        raise refused("ref_symbol_missing", repo=repo.name, names=closest)
    [(definition, signature)] = named
    return ref.resolved(definition.qualified_name, head=head, **_found(definition, signature))


async def resolve_stored(org: str, stored: str) -> ResolvedRef | None:
    """A stored ref resolved in the index with no caller: the system path of the reconcile
    and of a register's refs that were not resolved in its request (kept, hidden, or
    another register's). Its repository comes from `stored_repository`, whose answer is
    written into a row and returned to no one. None when the repository is no longer
    configured or has no indexed head: no row is written, and the reconcile tries again.
    A place the index no longer holds still answers, with no symbol kind, so its pending
    row's baseline settles it unresolved, or missing for a file. RegistryUnread
    propagates."""
    repo_id, path, symbol = split_stored(stored)
    repo = stored_repository(org, repo_id)
    if repo is None:
        return None
    head = await memory_links.indexed_head(org, repo.code_namespace)
    if not head:
        return None
    ref = _Place(repo, ParsedRef(repo=f"repo:{repo_id}", path=path, symbol=symbol))
    if not symbol:
        return ref.resolved("", def_kind="file", head=head)
    present = path in await memory_links.present_paths(org, repo.code_namespace, [path])
    named = await _named(org, repo.code_namespace, path, symbol) if present else []
    if len(named) != 1:
        return ref.resolved(symbol, def_kind="leaf", head=head)
    [(definition, signature)] = named
    return ref.resolved(definition.qualified_name, head=head, **_found(definition, signature))


async def _named(org: str, cns: str, path: str, symbol: str) -> list[tuple[Definition, str]]:
    """The indexed definitions `symbol` names in `path`, each with its signature: the
    exact qualified name first, else every definition the symbol is a suffix of."""
    found = await memory_links.indexed_file_definitions(
        org, cns, path, names=[bare_name(symbol)], qualified_names=[symbol]
    )
    return [(d, s) for d, s in found if d.qualified_name == symbol] or [
        (d, s) for d, s in found if names_symbol(symbol, d.qualified_name, d.path)
    ]


class _Found(TypedDict):
    symbol_kind: str
    def_kind: str
    signature: str


def _found(d: Definition, signature: str) -> _Found:
    return {
        "symbol_kind": d.kind,
        "def_kind": "container" if d.kind in CONTAINER_KINDS else "leaf",
        "signature": signature,
    }


@dataclass(frozen=True, slots=True)
class _Place:
    """A parsed ref in the repository it names, in both of its forms."""

    repo: Repository
    parsed: ParsedRef

    @property
    def stored(self) -> str:
        return stored_ref(self.repo.repo_id, self.parsed.path, self.parsed.symbol)

    def resolved(self, qualified_name: str, *, kept: bool = False, **found: str) -> ResolvedRef:
        return ResolvedRef(
            stored=self.stored,
            shown=shown_ref(self.repo.name, self.parsed.path, self.parsed.symbol),
            repo_id=self.repo.repo_id,
            repo_name=self.repo.name,
            code_namespace=self.repo.code_namespace,
            path=self.parsed.path,
            qualified_name=qualified_name,
            symbol_kind=found.get("symbol_kind", ""),
            def_kind=found.get("def_kind", ""),
            head=found.get("head", ""),
            signature=found.get("signature", ""),
            kept=kept,
        )


@dataclass(frozen=True, slots=True)
class _Refusal:
    """Builds the 422 of one ref: its message from `_TEXT`, and a detail that carries its
    parts (the path, the symbol, and what each reason adds), so a surface that words the
    error itself never parses the message."""

    index: int
    text: str
    parsed: ParsedRef

    def __call__(self, reason: str, **added: Any) -> ValidationError:
        detail = {"path": self.parsed.path} | (
            {"symbol": self.parsed.symbol} if self.parsed.symbol else {}
        )
        detail |= added
        # What the ref sent stands quoted: the call ledger keeps the message with quoted
        # text removed (`bounded_error`), and a quote escapes what a reader cannot see.
        words = {"index": self.index, "text": self.text} | detail
        words |= {
            k: quoted_name(words[k]) for k in ("text", "path", "symbol", "repo") if k in words
        }
        if reason == "ref_repository_required":
            words["example"] = quoted_name(f"<owner/name>:{self.parsed.path}")
            listed = quoted_names(added["readable"])
            words["readable"] = f"; repositories you can read here: {listed}" if listed else ""
        elif reason == "ref_repository_ambiguous":
            words["candidates"] = ", ".join(
                f"{c['id']} ({c['remote']})" for c in added["candidates"]
            )
        elif reason == "ref_symbol_missing":
            names = ", ".join(added["names"])
            words["then"] = (
                f"it defines {names}"
                if names
                else "the index holds no symbol in it; refer to the file alone as "
                + quoted_name(f"{added['repo']}:{self.parsed.path}")
            )
        elif reason == "ref_symbol_ambiguous":
            words["names"] = ", ".join(added["names"])
        return ValidationError(
            _TEXT[reason].format(**words), reason=reason, index=self.index, text=self.text, **detail
        )


async def repository_of(
    org: str, repo: str, refused: Callable[..., ValidationError], defaults: Sequence[Repository]
) -> Repository:
    """The readable repository `repo` names (any form `--repo` takes), or the one of
    `defaults` the caller reads when it is '' and there is exactly one. A bare
    `owner/name` that several configured repositories share (another host, a fork) takes
    the one the caller reads and refuses several; a repository the caller cannot read is
    never named or counted. `refused(reason, **detail)` builds each refusal:
    ref_repository_required (`readable`), ref_repository_unknown (`repo`) and
    ref_repository_ambiguous (`repo`, `n`, `candidates`)."""
    if not repo:
        readable = await readable_repo_ids(org, [r.repo_id for r in defaults])
        if len(defaults) == 1 and defaults[0].repo_id in readable:
            return defaults[0]
        names = [r.name for r in defaults if r.repo_id in readable]
        raise refused("ref_repository_required", readable=names[:_LISTED])
    written = written_ref(repo) or repo
    if slug := "" if repo_id_of(repo) else repo_slug(repo):
        try:
            same = [r for r in repositories_by_id(org).values() if r.name == slug]
        except RegistryUnread:  # unread: `readable_repository` below notes it and refuses
            same = []
        if len(same) > 1:
            readable = await readable_repo_ids(org, [r.repo_id for r in same])
            mine = [r for r in same if r.repo_id in readable]
            if len(mine) == 1:
                return mine[0]
            if mine:
                remotes = _remotes(org)
                candidates = [
                    {"id": f"repo:{r.repo_id}", "remote": remotes[r.repo_id]} for r in mine
                ]
                raise refused(
                    "ref_repository_ambiguous", repo=written, n=len(mine), candidates=candidates
                )
            raise refused("ref_repository_unknown", repo=written)
    found = await readable_kept_repository(org, repo)
    if found is None:
        raise refused("ref_repository_unknown", repo=written)
    return found


def _remotes(org: str) -> dict[str, str]:
    """repo id -> `host/owner/name` of each configured repository of `org`, the first
    entry of an id deciding."""
    remotes: dict[str, str] = {}
    for c in configured_repos():
        if c.org == org and (tag := entry_tag(c.git_remote, c.repo)):
            remote = entry_host_owner_name(c.git_remote, c.repo)
            remotes.setdefault(tag.removeprefix("repo:"), remote)
    return remotes


def _edits(a: str, b: str) -> int:
    """The Levenshtein distance of two names: how a refusal ranks the names a file
    defines against the one written."""
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        diagonal, row[0] = row[0], i
        for j, cb in enumerate(b, start=1):
            diagonal, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, diagonal + (ca != cb))
    return row[-1]
