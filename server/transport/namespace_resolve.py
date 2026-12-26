"""A code/tracker tool's `namespace` that names no namespace.

A model may pass a repository-ish name (`namespace: "clickhouse"`) to a code
or tracker tool. Answering that with the access refusal ("No access: … claim
the namespace in the dashboard") reads as a grant problem and sends the model looking
elsewhere, so:

- A name that is a repository ("ClickHouse/ClickHouse"), its name
  ("clickhouse") or a code namespace without its prefix resolves to that
  repository's code namespace. The call runs there, and the result says so
  (`namespace_resolved`).
- `<repository or namespace>@<branch>` names the namespace that indexes that branch of
  the repository (`resolve_branch`), on HTTP as on MCP, for a code op and for the ops
  of `BRANCH_NAMED_OPS`. A branch the repository does not index answers UNKNOWN_BRANCH
  with the branches the caller reads.
- A code namespace named with a longer or shorter commit hash than the
  indexed one resolves the same way, when the caller reads exactly one such
  namespace (`revision_matches`).
- Any other unknown name gets "no namespace 'X'" and the nearest namespaces
  the caller can read, never the claim text; a code read gets those near it, if any, in
  a plain answer (`code_answers.unknown_namespace`).
- The claim text stays for a real refusal on a namespace that exists, except a
  restricted or closed one the listings and the join keep from the caller
  (`namespace_membership.kept_from`): it is answered as a name that does not exist, and
  no near name resolves to it.

The resolvers read the process's configured repositories and tracker namespaces (no
ClickHouse read); `kept_from` reads the directory row of a refused namespace that is
restricted or that the classification snapshot lists as closed, and the caller's live
rows there (grants and pending requests) under each of their spellings.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final

from server.core.listed_names import quoted_name, shown_name

if TYPE_CHECKING:  # the registry reads are lazy: no import cycle at runtime
    from server.code.domain.index.repos import RepoConfig
    from server.tracker.domain.namespaces import TrackerNamespace

UNKNOWN_NAMESPACE = "UNKNOWN_NAMESPACE"

# The ops besides `code.*` whose `namespace` may name a repository's branch: the vector
# search method of a code branch is set and read on the namespace that indexes it, which
# the status labels `<repository>@<branch>`.
BRANCH_NAMED_OPS: Final = frozenset(
    {"knowledge.vector_search_set", "knowledge.vector_search_status"}
)


def names_branch(op_name: str) -> bool:
    """Whether a call of `op_name` may spell its `namespace` `<repository>@<branch>`
    (`resolve_branch`): a code op, or one of `BRANCH_NAMED_OPS`."""
    return op_name.startswith("code.") or op_name in BRANCH_NAMED_OPS


# the {from, to} of this request's resolution, attached to its result
RESOLVED: ContextVar[dict[str, str] | None] = ContextVar("loom_namespace_resolved", default=None)


def _norm(text: str) -> str:
    return str(text or "").strip().strip("/").lower()


def _listed() -> list[Any]:
    """The configured repositories; none until the code registry's first read, when an
    entry it will skip would map a member's namespace to the operator's repository."""
    from server.code.domain.index.repos import RegistryUnread, configured_repos

    try:
        return configured_repos()
    except RegistryUnread:
        return []


def _tracker_namespaces(org: str) -> Iterable[TrackerNamespace]:
    """`org`'s tracker namespaces; every org's when `org` is empty."""
    from server.tracker.domain.namespaces import configured_namespaces, org_namespaces

    return org_namespaces(org).values() if org else configured_namespaces()


def known_namespaces(org: str) -> dict[str, str]:
    """namespace → its repository (owner/name), for every configured code
    repository and tracker namespace of `org`."""
    out: dict[str, str] = {}
    for r in _listed():
        if not org or r.org == org:
            out[r.namespace] = r.repo
    for t in _tracker_namespaces(org):
        out.setdefault(t.namespace, (t.repos or [""])[0])
    return out


def match(name: str, known: dict[str, str], *, default_branch: set[str] | None = None) -> str:
    """The namespace `name` means, or "": an exact namespace, then a
    repository (`owner/name`), then a repository's name or a code
    namespace without its prefix. Several namespaces for one repository
    (release branches): the default branch's, else the shortest name."""
    n = _norm(name)
    if not n:
        return ""
    for ns in known:
        if _norm(ns) == n:
            return ns
    cands: list[str] = []
    for ns, repo in known.items():
        r = _norm(repo)
        short = r.rsplit("/", 1)[-1]
        if n in (r, short) or _norm(ns) in (f"code-{n}", f"qa-{n}", f"tracker-{n}"):
            cands.append(ns)
    if not cands:
        return ""
    code = [c for c in cands if c.startswith("code-")] or cands
    main = [c for c in code if c in (default_branch or set())]
    return sorted(main or code, key=lambda c: (len(c), c))[0]


def _members(org: str, repo: str) -> list[RepoConfig]:
    """The entries of `repo` and of every other spelling of it that `match` takes for
    the same repository (case, surrounding slashes), `repo`'s own spelling first."""
    from server.code.domain.index.repos import configured_repos, repo_members

    spellings = {
        c.repo for c in configured_repos() if c.org == org and _norm(c.repo) == _norm(repo)
    }
    spellings.add(repo)
    return [
        m for s in sorted(spellings, key=lambda s: (s != repo, s)) for m in repo_members(org, s)
    ]


# A code namespace that ends in a commit hash: (the name up to it, the hash).
_REVISION = re.compile(r"^(code-.+)-([0-9a-f]{7,40})$")


async def resolve_branch(
    org: str,
    name: str,
    may_read: Callable[[str], Awaitable[tuple[bool, bool]]],
    hidden: Callable[[str], Awaitable[tuple[bool, bool]]],
) -> str | None:
    """The namespace `<repository or namespace>@<branch>` names, for a call that may name
    a branch (`names_branch`) on any transport. None when `name` is not that form, names
    no configured repository, or the caller reads none of the repository's branches: the
    gate then refuses it as the namespace it literally is. `@` is not a namespace
    character (`server.core.naming`), so the form never collides with a name; a
    configured namespace that does hold one (an operator entry is not checked against the
    rule) is the name it spells, never a branch.

    `may_read(namespace)` is the gate's read check, `(allowed, unverified)`. A branch
    the repository does not index, or that the caller may not read, raises
    UnknownBranchError naming the branches the caller reads: one answer for both, so
    it confirms no branch the caller cannot read. A check that could not run leaves
    the branch unknown, so it is never answered as one that is not there: the gate's
    PermissionError, marked `unverified`, and the request is the server's failure
    (`server.auth.fail_closed`). The gate still authorizes the namespace this
    returns.

    `hidden(namespace)` is `kept_from` for the caller, `(hidden, unverified)`: a
    repository the caller reads no branch of and is kept from on every entry takes no
    part, and the name is matched again without it, as if it were not configured.
    `hidden` is read only where another repository would take the name; with none, the
    answer is None either way. Only on reads that all ran: where one failed, the name is
    refused as unverified, never resolved to another repository."""
    from server.code.domain.index.repos import RegistryUnread, repo_for_namespace
    from server.core.errors import UnknownBranchError

    repository, sep, branch = name.partition("@")
    repository, branch = repository.strip(), branch.strip()
    if not (sep and repository and branch):
        return None
    try:
        known = known_namespaces(org)
        if name in known:  # an operator entry is not checked against the name rule
            return None
        branches = default_branches(org)
        while True:
            via = match(repository, known, default_branch=branches)
            cfg = repo_for_namespace(org, via) if via else None
            if cfg is None:
                return None
            members = _members(org, cfg.repo)
            checks = [(m, await may_read(m.namespace)) for m in members if m.git_branch]
            readable = [m for m, (allowed, _) in checks if allowed]
            unverified = any(u for _, (_, u) in checks)
            if readable or unverified:
                break
            drop = {via, *(m.namespace for m in members)}  # `via`: the loop ends whatever
            rest = {k: v for k, v in known.items() if k not in drop}
            after = match(repository, rest, default_branch=branches)
            if not (after and repo_for_namespace(org, after)):
                return None  # kept from it or told of it, the answer is this: nothing to read
            kept = await _kept_from_every(members, hidden)
            if not kept:
                unverified = kept is None
                break
            known = rest
    except RegistryUnread:
        return None
    hit = next((m for m in readable if m.git_branch == branch), None)
    if hit is None and unverified:
        from server.auth.fail_closed import note_answered_unverified

        note_answered_unverified()
        refused = PermissionError(f"the branches {quoted_name(name)} names could not be checked")
        setattr(refused, "unverified", True)  # noqa: B010 — PermissionError declares no field
        raise refused
    if not readable:
        return None
    if hit is None:
        names = [m.git_branch for m in readable]
        raise UnknownBranchError(
            f"{cfg.repo!r} indexes no branch {quoted_name(branch)} that you can read. "
            f"Readable branches: {', '.join(names)}.",
            repository=cfg.repo,
            branch=shown_name(branch) or "",
            branches=names,
        )
    RESOLVED.set({"from": name, "to": hit.namespace})
    return hit.namespace


async def _kept_from_every(
    members: list[RepoConfig], hidden: Callable[[str], Awaitable[tuple[bool, bool]]]
) -> bool | None:
    """Whether the caller is kept from every entry of a repository, read up to the first
    it is not; None when a read that decides it failed."""
    for m in members:
        kept, unverified = await hidden(m.namespace)
        if unverified:
            return None
        if not kept:
            return False
    return True


def revision_matches(name: str, known: Iterable[str]) -> list[str]:
    """The code namespaces `name` differs from only in the length of its commit
    hash: the same name up to a trailing hash of 7 to 40 hex characters, and
    one hash a prefix of the other (`code-app-c559a84…` in full for an index
    named by its first 12 characters, or the reverse). The caller resolves
    to one only when it can read exactly one of them."""
    given = _REVISION.match(_norm(name))
    if not given:
        return []
    out: list[str] = []
    for ns in known:
        m = _REVISION.match(_norm(ns))
        if m and m[1] == given[1] and (m[2].startswith(given[2]) or given[2].startswith(m[2])):
            out.append(ns)
    return out


_CODE_PREFIX = "code-"


def _stem(name: str) -> str:
    """`name` without what says nothing of the repository it means: the prefix every code
    namespace has, and the commit hash one may end in."""
    n = _norm(name)
    at_commit = _REVISION.match(n)
    return (at_commit[1] if at_commit else n).removeprefix(_CODE_PREFIX)


def suggest(name: str, readable: list[str], *, limit: int = 3, fill: bool = True) -> list[str]:
    """The readable namespaces nearest `name`: a substring match first (none for a part of
    the prefix, which every code namespace holds), then difflib's close matches of what
    sets the names apart (`_stem`), then, to `fill` the list, the first readable ones (the
    checkout's code scope leads `readable`)."""
    n = _norm(name)
    sub = [ns for ns in readable if n not in _CODE_PREFIX and n in _norm(ns)]
    stems: dict[str, list[str]] = {}
    for ns in readable:
        stems.setdefault(_stem(ns), []).append(ns)
    near = difflib.get_close_matches(_stem(name), stems, n=limit, cutoff=0.5)
    close = [ns for stem in near for ns in stems[stem]]
    return list(dict.fromkeys([*sub, *close, *(readable if fill else ())]))[:limit]


def suggestable(org: str, names: Callable[[str, str], bool], *, trackers: bool = True) -> list[str]:
    """The namespaces a refusal may name to this caller: the configured code and, with
    `trackers`, tracker namespaces, a restricted one, or one that may be closed
    (`may_be_closed`), only where `names(org, namespace)` counts it named
    (`authz.naming_predicate`: the token's claim names it literally, and a `*` claim names
    none, as the restricted gate reads it; or a person's own sign-in holds a live grant
    there), and the checkout's own code scope first when it is one of them. The scope is the
    client's header, so it counts only as any other name does."""
    from server.code.domain.index.repos import derived_once
    from server.code.domain.scope import current_code_scope
    from server.identity.app.namespace_classification import is_restricted_cached, may_be_closed

    out: list[str] = []
    # Each classification asks every code entry for its own, so they derive once here.
    with derived_once():
        for r in _listed():
            if org and r.org != org:
                continue
            # The directory row may say restricted where the configuration does not yet. A
            # closed namespace is left out as a restricted one is, for a member `names` does
            # not count too, who finds it in `code.repos`.
            restricted = r.classification == "restricted" or is_restricted_cached(
                r.org, r.namespace
            )
            if names(org, r.namespace) or not (restricted or may_be_closed(r.org, r.namespace)):
                out.append(r.namespace)
        for t in _tracker_namespaces(org) if trackers else ():
            ns = t.namespace
            # `restricted` is the source's credential flag; the row's classification
            # outlives it.
            restricted = t.restricted or is_restricted_cached(t.org, ns)
            if names(org, ns) or not (restricted or may_be_closed(t.org, ns)):
                out.append(ns)
    scope = current_code_scope()
    if scope and (not org or scope[0] == org) and scope[1] in out:
        out.insert(0, scope[1])
    return list(dict.fromkeys(out))


def default_branches(org: str) -> set[str]:
    """The code namespaces that index their repository's default branch."""
    return {
        r.namespace
        for r in _listed()
        if (not org or r.org == org) and str(r.git_branch or "") in ("", "main", "master")
    }


def unknown_result(name: str, suggestions: list[str], org: str) -> dict[str, Any]:
    """The tool result for a namespace no repository or tracker has. A code read gets
    `code_answers.unknown_namespace` instead. `org`: the org the call acts in, whose
    default a code tool that names no namespace reads."""
    from server.code.app.source import served_default
    from server.code.domain.scope import current_code_scope

    said = [f"no namespace {name!r}: no indexed repository or tracker record has that name."]
    if suggestions:
        named = " / ".join(repr(s) for s in suggestions)
        said.append(f"Did you mean {named}? Pass one of those.")
    # What a code tool reads without the name; with neither, nothing.
    if current_code_scope():
        said.append("On a code tool, omit `namespace` to use this checkout's repository.")
    elif served_default(org):
        said.append("On a code tool, omit `namespace` to use this server's default repository.")
    msg = " ".join(said)
    body = {"error": msg, "code": UNKNOWN_NAMESPACE, "namespace": name, "did_you_mean": suggestions}
    return {"content": [{"type": "text", "text": msg}], "isError": True, "structuredContent": body}
