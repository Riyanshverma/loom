"""code.repos: the repositories a caller can see, each with its index status, bound
trackers and directory access state."""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any, NamedTuple

from server.code.api.models_repos import (
    CodeRepoDocuments,
    CodeRepoPrDecisions,
    CodeReposInput,
    CodeReposOutput,
    CodeRepoSummary,
)
from server.code.api.models_status import CodeIndexStatusOutput
from server.code.app import groups, pr_decisions_state
from server.code.app.common import require_code_intel
from server.code.app.index_status import (
    _kept_status,
    _repo_status_cached,
    _s,
    _status_clock,
    slot_refused,
)
from server.code.app.spans import set_code_span_attributes
from server.code.domain.index import repo_documents
from server.code.domain.index.remote import (
    PUBLIC_HOST,
    remote_parts,
    repo_key,
    stated_repo_key,
    without_user_info,
)
from server.code.domain.index.repos import externally_indexed
from server.code.domain.index.state import SHIPMENT_UNFINISHED_KEY, STAGE_KEY, shown_detail
from server.code.store.index import CodeRepo
from server.core import pg, pg_registry
from server.core.errors import IdentityIncompleteError
from server.core.grant_sql import LIVE_GRANT, UNENDED_GRANT
from server.identity.domain.join_policy import effective_join_policy, listed_when_restricted
from server.knowledge.domain import mark_notes
from server.memory.app import code_plane_reads
from server.observability import degradations
from server.operations.base import Role, grant_rank, rank_role
from server.operations.read_projection import project_rows
from server.settings import settings

logger = logging.getLogger(__name__)

# The keys of a `code.repos` row a `fields` list never drops. `tier_health`, `groups`,
# `default_branch`, `documents`, `pr_decisions`, the branch inheritance keys,
# `trunk_namespace` and the audience grant keys always: a caller asking for one by name
# would get a 422 from a replica of the build before it during a rolling upgrade.
CODE_REPOS_ALWAYS: frozenset[str] = frozenset(
    {
        "namespace",
        "tier_health",
        "groups",
        "default_branch",
        "documents",
        "pr_decisions",
        "inherits_trunk_access",
        "inheritance",
        "inheritance_blocked_by",
        "may_turn_on_inheritance",
        "trunk_namespace",
        "audience_grants",
        "audience_grants_source",
    }
)


def repo_slug(value: str) -> str:
    """The key `code.repos` matches a candidate and a configured entry by: the last two
    parts of `remote_parts` of a repository name or URL. A value with no `:` before its
    first `/` is a path, as git reads it, and never a remote: nothing in it is a login,
    so an `@` in the owner of an owner/name stays. For any other reference with a
    repository identity (`identity_parts`), and for a path with no `@` in its first
    part, the key holds no `@` and is the owner/name the Python client names a checkout
    by (`owner_name` in loom/_checkout.py); a value with no identity, which a registry
    entry can hold, is keyed by the same two parts. A key whose owner holds no `:`
    outside a host in brackets, that does not end in `.git`, written with an `i` or with
    a dotless one (U+0131), and that has no white space at either end is its own key, so
    it names the entry it is the key of: a `:` in the name stays there, and one in the
    owner of a key has no host before it, so that key reads as a host and a path. ''
    when the value has fewer than two parts: a bare name, or a URL with a host alone,
    one that ends with its port included."""
    read = without_user_info(value or "")
    # The reduction reads a login only where a value starts, and a path starts with `/`.
    is_path = ":" not in read.partition("/")[0]
    parts = remote_parts(f"/{read}" if is_path else value)
    return "/".join(parts[-2:]) if len(parts) >= 2 else ""


async def handle_code_repos(input: CodeReposInput) -> CodeReposOutput:
    """Every configured repo entry in the org the caller can read, and the request-only and
    adoption rows `_listing_gate` permits for those it may not; never a 403. The transport
    only role-gated this call (skip_namespace_authz); each entry is checked here against
    the caller's own claims/grants.
    `repos` candidates resolve to the first one the caller
    reads, else to the upstream of a candidate fork the request names on the public
    code host (`_resolve_candidates`)."""
    from server.code.domain.index.repos import derived_once

    require_code_intel()
    slugs = _candidate_slugs(input)
    with derived_once():  # the gate and the classification are asked of every entry
        out = await _code_repo_rows(input, set(slugs) if slugs else None)
        if slugs and input.repos:
            out = await _resolve_candidates(input, slugs, out)
    await _stamp_groups(out)
    set_code_span_attributes(results=len(out), consumer=input.consumer)
    project_rows(out, CodeRepoSummary, input.fields, always=CODE_REPOS_ALWAYS)
    return CodeReposOutput(repos=out, self_service=settings.code_self_service_enabled)


async def _stamp_groups(rows: list[Any]) -> None:
    """Each readable row's `groups`, from its org's cached group list; a request-only row
    keeps none. A group read that fails leaves the org's rows without them."""
    for org in {r.org for r in rows if r.readable}:
        try:
            held = await groups.holding_map(org)
        except Exception as e:  # noqa: BLE001 — a group read must not fail the listing
            degradations.partial("code_index", "groups_unread", e)
            continue
        for r in rows:
            if r.readable and r.org == org:
                r.groups = held.get(r.namespace, [])


def _candidate_slugs(input: CodeReposInput) -> list[str]:
    """`repo` then each `repos` entry, reduced to owner/name, de-duplicated, order kept; [] =
    the full listing (an empty `repo`)."""
    raw = [input.repo, *input.repos]
    return [s for s in dict.fromkeys(repo_slug(r) for r in raw) if s]


def _public_host_slugs(input: CodeReposInput) -> list[str]:
    """The candidates the request names on the public code host, as owner/name: a URL,
    a `user@host:path` remote or `host/owner/name` whose host is that one and whose
    path is the owner and the name. A bare owner/name states no host; a repository of
    that name on another forge is not the public host's to be asked about."""
    out: list[str] = []
    for r in (input.repo, *input.repos):
        slug = repo_slug(r)
        if slug and slug not in out and stated_repo_key(r) == f"{PUBLIC_HOST}/{slug}":
            out.append(slug)
    return out


def _rows_for(rows: list[Any], slug: str) -> list[Any]:
    return [r for r in rows if repo_slug(r.repo) == slug]


def _first_readable(rows: list[Any], pairs: list[tuple[str, str]], via: str) -> list[Any]:
    """The rows of the first `(checkout_slug, slug)` pair with a readable
    row, stamped with how they matched; [] when none has one."""
    for checkout, slug in pairs:
        mine = _rows_for(rows, slug)
        if any(r.readable for r in mine):
            for r in mine:
                r.matched_via, r.checkout_slug = via, checkout
            return mine
    return []


async def _resolve_candidates(
    input: CodeReposInput, slugs: list[str], rows: list[Any]
) -> list[Any]:
    """The first candidate the caller reads wins. None → ask GitHub whether the first
    candidates the request names on its host (`_public_host_slugs`) are forks and list the
    parent / source through the same per-entry gate (no new access path): only a readable
    upstream answers. Nothing readable → the first candidate that has request-only rows,
    else []."""
    from server.code.app.index.fork_upstream import fork_upstreams

    hit = _first_readable(rows, [(s, s) for s in slugs], "candidate")
    if hit:
        return hit
    asked = await fork_upstreams(_public_host_slugs(input))
    pairs = [(c, u) for c, u in asked if u not in slugs]
    if pairs:
        up_rows = await _code_repo_rows(input, {u for _, u in pairs})
        hit = _first_readable(up_rows, pairs, "fork_of")
        if hit:
            return hit
    return next((m for m in (_rows_for(rows, s) for s in slugs) if m), [])


async def _code_repo_rows(input: CodeReposInput, wanted: set[str] | None) -> list[Any]:
    """The listing's rows, gated per entry; `wanted` (owner/name slugs)
    restricts it to those repositories, None = every configured entry."""
    from server.auth.context import current_auth
    from server.code.app.index.bootstrap import is_searchable

    # Repositories added from the page appear here as soon as
    # the snapshot refreshes (TTL-bounded; forced by the add itself).
    from server.code.app.index.repo_registry import refresh_db_repos
    from server.code.app.repo_admin import may_turn_on_inheritance
    from server.code.app.repo_audience import served_grants
    from server.code.domain.index.repos import configured_repos, repo_members
    from server.identity.app.directory import access_trunk, branch_inheritance

    await refresh_db_repos()
    auth = current_auth()
    out: list[CodeRepoSummary] = []
    switched: list[_Switched] = []  # the rows that carry their trunk's PR decision switches
    # input.org is the transport's authz identity, not a filter: a code plane
    # is a deployment-level asset, and a caller whose own org differs (dev
    # mode's "dev", a federated login) may still hold a grant on it. Every
    # row carries its org; the per-entry check below is the real gate.
    # The directory's join policy and the caller's standing
    # ride every row so the Code view can offer Join / Request / Cancel.
    state = await _repo_directory_state(auth)
    entries = list(configured_repos())
    # A caller that names its repository gets that one's
    # entries; filter before the status prefetch so nothing else is warmed.
    if wanted is not None:
        entries = [c for c in entries if repo_slug(getattr(c, "repo", "")) in wanted]
    # Gate first: an entry the caller may not read is either hidden or listed
    # request-only, and neither needs its status, so the git calls, counts
    # reads and snapshot writes below run only for the readable entries.
    gated: list[tuple[Any, bool]] = []
    for cfg in entries:
        readable = await _listing_gate(auth, cfg, state)
        if readable is not None:
            gated.append((cfg, readable))
    readable_entries = [c for c, readable in gated if readable]
    status_of, branches = await _warm_statuses(readable_entries)
    every = list(configured_repos())  # every entry, not only the listed ones
    readable_keys = {(c.org, c.namespace) for c in readable_entries}
    bound = await _bound_trackers()
    can_enable = _enable_checks(auth, state)
    reads_collection = _collection_checks()
    for cfg, readable in gated:
        key = (cfg.org, cfg.namespace)
        # the class rides every row (readable or not): the view's pill and
        # request copy read it, never the viewer's own standing
        restricted = _is_restricted(state.restricted_rows, cfg.org, cfg.namespace)
        # Fail-open — a failed directory read (maintained is
        # None) says "maintained" so the page never offers adopt on a guess.
        has_maintainer = state.maintained is None or key in state.maintained
        if readable:
            st = await status_of(cfg)
            stage = st.state.get(STAGE_KEY) or {}
            members = repo_members(cfg.org, cfg.repo, every)
            trunk_ns = members[0].namespace if members else ""
            # The trunk's rows hold the option; a branch row shows them only to a
            # caller who reads the trunk.
            trunk_state = (
                st.state
                if trunk_ns == cfg.namespace
                else (await status_of(members[0])).state
                if (cfg.org, trunk_ns) in readable_keys
                else None
            )
            my_role = _my_role(auth, state, key, readable=True)
            maintains = trunk_state is not None and await can_enable((cfg.org, trunk_ns))
            inherits = await branch_inheritance(cfg.org, cfg.namespace)
            # Only where a grant lifts the block: the grant reads stay bounded by those rows.
            may_turn_on = (
                restricted
                and (inherits.state, inherits.blocked_by) == ("off", "field")
                and await may_turn_on_inheritance(auth, cfg.org, cfg.namespace)
            )
            audience_grants, audience_source = await served_grants(cfg.org, cfg.namespace)
            row = CodeRepoSummary(
                org=st.org,
                namespace=st.namespace,
                repo=st.repo,
                repo_key=repo_key(cfg.repo, cfg.git_remote),
                branch=st.branch,
                default_branch=branches.get(key, ""),
                git_head=st.git_head,
                clone_head=st.clone_head,
                clone_fetched_at=str(getattr(st, "clone_fetched_at", "") or ""),
                fetch_overdue=bool(getattr(st, "fetch_overdue", False)),
                fast_tier_lag=st.fast_tier_lag,
                scip_lag=st.scip_lag,
                scip_py_lag=st.scip_py_lag,
                scip_producer=str(getattr(st, "scip_producer", "") or ""),
                tier_health=list(st.tier_health),
                indexed_at=(st.state.get("git_head") or {}).get("updated_at", ""),
                last_refresh_at=st.last_refresh_at,
                counts=st.counts,
                join_policy=state.policies.get(key, "approval"),
                classification="restricted" if restricted else "standard",
                my_status=_my_status(auth, state, key),
                my_role=my_role,
                source=cfg.source,
                indexer=cfg.indexer,
                stage=_s(stage.get("value")),
                stage_detail=shown_detail(STAGE_KEY, _s(stage.get("detail"))),
                chunks_total=st.chunks_total,
                chunks_embedded=st.chunks_embedded,
                embedding_coverage=st.embedding_coverage,
                # an entry another Loom instance indexes is searchable once a shipment
                # has published its head, and not while the next one is half applied
                searchable=is_searchable(st.embedding_coverage)
                and (
                    not externally_indexed(cfg) or (bool(st.git_head) and not _shipment_named(st))
                ),
                has_maintainer=has_maintainer,
                inherits_trunk_access=inherits.field,
                inheritance=inherits.state,
                inheritance_blocked_by=inherits.blocked_by,
                may_turn_on_inheritance=may_turn_on,
                audience_grants=list(audience_grants),
                audience_grants_source=audience_source,
                trunk_namespace=access_trunk(cfg.org, cfg.namespace),
                docs_namespace=trunk_ns,
                primary_namespace=trunk_ns,
                documents=await _documents(
                    (cfg.org, trunk_ns),
                    trunk_state,
                    repo_id=repo_documents.repo_id(cfg.git_remote, cfg.repo),
                    can_enable=maintains,
                    reads=reads_collection,
                ),
                # The links as they are, said only to the maintainer
                bound_trackers=bound(cfg.org, cfg.namespace) if my_role == "admin" else None,
            )
            # The trunk's switches, only to whoever may set them
            if maintains and trunk_state is not None:
                switched.append((row, members[0], trunk_ns, trunk_state))
            out.append(row)
        else:
            out.append(
                CodeRepoSummary(
                    org=cfg.org,
                    namespace=cfg.namespace,
                    repo=cfg.repo,
                    branch=cfg.git_branch,
                    readable=False,
                    # The gate lists a refused entry only once its rule is read.
                    join_policy=state.policies[key],
                    classification="restricted" if restricted else "standard",
                    my_status=_my_status(auth, state, key),
                    my_role=_my_role(auth, state, key, readable=False),
                    source=cfg.source,
                    indexer=cfg.indexer,
                    has_maintainer=has_maintainer,
                    # No reason where a grant read failed: the listing may not know the caller's
                    unreadable_reason=""
                    if state.maintained is None
                    else _unreadable_reason(auth, cfg, restricted, state.roles.get(key, "")),
                )
            )
    await _fill_pr_decisions(switched)
    await _count_undecided(out)
    return out


_StatusOf = Callable[[Any], Awaitable[CodeIndexStatusOutput]]


def _shipment_named(st: CodeIndexStatusOutput) -> bool:
    """Whether the status's state names a shipment that is half applied."""
    return bool((st.state.get(SHIPMENT_UNFINISHED_KEY) or {}).get("value"))


async def _warm_statuses(entries: list[Any]) -> tuple[_StatusOf, dict[tuple[str, str], str]]:
    """Every entry's status warmed concurrently (cache misses only), and beside them its
    mirror's default branch, so the listing's rows read both without a round trip each:
    (the reader of an entry's status, the default branches by (org, namespace)). Every
    cold namespace's state, the shared counts row included, is read in one statement,
    handed to each status computation, so a cold listing issues one read for the table
    instead of two per namespace (74 statements → a handful); the statuses are dated
    before that read. An entry another Loom instance indexes is never kept
    (`_repo_status_cached`), so it is in that read on every call, which is then
    sequentially consistent: another process applies its shipments.

    A warm-up refused for its key's turn or a status slot (`slot_refused`) is the
    listing's answer, raised here before any row is built: `code.repos` answers 503
    OVERLOADED for the whole listing. Every warm-up built on the listing's read shares
    the listing's date, so their waits end together, one TTL after it; asking again for
    each refused row could wait a TTL per row. A warm-up handed no state (the read
    failed, or the entry was kept when the listing chose what to read) reads its own and
    is dated when it starts. A warm-up that failed any other way leaves its row to ask
    once more."""
    from server.code.app import watches

    cold = [
        c for c in entries if externally_indexed(c) or _kept_status((c.org, c.namespace)) is None
    ]
    began = _status_clock()
    states: dict[tuple[str, str], dict[str, Any]] = {}
    if cold:
        try:
            states = await watches.read_states(
                CodeRepo(), [(c.org, c.namespace) for c in cold], cold
            )
        except Exception as e:  # noqa: BLE001 — each status then reads its own state
            logger.debug("code.repos: batched state read failed, per-namespace reads follow: %s", e)
    warm_ups, branches = await asyncio.gather(
        asyncio.gather(
            *(
                _repo_status_cached(
                    c, state=states.get((c.org, c.namespace)), began=began, listing=True
                )
                for c in entries
            ),
            return_exceptions=True,
        ),
        _default_branches(entries),
    )
    for got in warm_ups:
        if isinstance(got, BaseException) and slot_refused(got):
            raise got
    # The rows read the warmed statuses from here, not the cache: a listing of more entries
    # than the cache holds would otherwise miss every one of them again, in order.
    warmed = {(c.org, c.namespace): got for c, got in zip(entries, warm_ups, strict=True)}

    async def status_of(c: Any) -> CodeIndexStatusOutput:
        got = warmed.get((c.org, c.namespace))
        if isinstance(got, BaseException):
            got = None
        return got if got is not None else await _repo_status_cached(c)

    return status_of, branches


_Switched = tuple[CodeRepoSummary, Any, str, Mapping[str, Any]]


async def _fill_pr_decisions(rows: list[_Switched]) -> None:
    """The PR decision switches of each maintained trunk, as the listing read its state
    rows, on the trunk's row and its branches' rows: one view per trunk, whose cost cap
    read runs a few trunks at a time."""
    trunks = {(row.org, ns): (cfg, ns, state) for row, cfg, ns, state in rows}
    views = dict(
        zip(trunks, await _a_few_at_a_time(_pr_decisions, list(trunks.values())), strict=True)
    )
    for row, _cfg, ns, _state in rows:
        row.pr_decisions = views[(row.org, ns)]


async def _pr_decisions(trunk: tuple[Any, str, Mapping[str, Any]]) -> CodeRepoPrDecisions:
    """The trunk's switches (`trunk`: its entry, namespace and state rows); `undecided`
    stays None until `_count_undecided` reads it."""
    cfg, ns, state = trunk
    switch = pr_decisions_state.switches_of(state.get(pr_decisions_state.STATE_KEY))
    return await pr_decisions_state.view(
        cfg, ns, switch, has_head=pr_decisions_state.has_head(state), undecided=None
    )


async def _count_undecided(rows: list[CodeRepoSummary]) -> None:
    """The undecided decisions read back from merged PRs, counted once for every trunk
    whose switches the rows carry: one read per org, under the request's label scope of
    that org's trunks (a statement per piece of them a form field carries), a few orgs at
    a time. A count that cannot be read stays None, noted: the switches still show."""
    shown = [(r.org, r.pr_decisions) for r in rows if r.pr_decisions is not None]
    if not shown:
        return
    trunks: dict[str, set[str]] = {}
    for org, switches in shown:
        trunks.setdefault(org, set()).add(switches.namespace)
    orgs = sorted(trunks)
    try:
        counted = await _a_few_at_a_time(
            lambda org: code_plane_reads.undecided_pr_decisions(org, sorted(trunks[org])), orgs
        )
    except Exception as e:  # noqa: BLE001 — the Review count is unread; the switches still show
        degradations.partial("code", "pr_decisions_undecided_unread", e)
        return
    counts = dict(zip(orgs, counted, strict=True))
    for org, switches in shown:
        switches.undecided = counts[org].get(switches.namespace, 0)


async def _default_branches(entries: list[Any]) -> dict[tuple[str, str], str]:
    """Each entry's `default_branch` by (org, namespace), asked once per mirror (the
    branch entries of a repository share it), a few mirrors at a time. An entry another
    Loom instance indexes is left out: it has no mirror here, even on a `git_dir` a local
    entry shares."""
    from server.code.app.index.mirrors import default_branch
    from server.code.domain.index.repos import externally_indexed

    by_mirror: dict[str, list[Any]] = {}
    for cfg in entries:
        if not externally_indexed(cfg):
            by_mirror.setdefault(cfg.git_dir, []).append(cfg)
    asked = await _a_few_at_a_time(default_branch, [cfgs[0] for cfgs in by_mirror.values()])
    return {
        (cfg.org, cfg.namespace): branch
        for cfgs, branch in zip(by_mirror.values(), asked, strict=True)
        for cfg in cfgs
    }


async def _documents(
    trunk: tuple[str, str],
    state: Any,
    *,
    repo_id: str,
    can_enable: bool,
    reads: Callable[[tuple[str, str]], Awaitable[bool]],
) -> CodeRepoDocuments | None:
    """The repository's file documents block from its trunk's state rows (None: the
    caller does not read the trunk): the option, where the documents are and what the
    last pass that brought the tree over left, whether the caller can turn it on, and the
    person's text on turning it on, which names the trunk, the name `loom docs enable
    --repo` takes. No notice offers it for a repository whose files would have no
    address (`repo_id` ''), which `code.repo.set_documents` refuses to turn on. A reader
    who cannot read the collection the option names, or the one that holds the
    documents, is told neither name nor count (`reads`); a maintainer is (`can_enable`):
    `code.repo.set_documents`, which they may call, answers the option's collection
    anyway. What turning them on does names the readers the documents reach: the
    trunk's, or the collection's, named as the block names it."""
    if state is None:
        return None
    namespace = trunk[1]
    options, was = repo_documents.option_and_head(state)
    options = options or repo_documents.Options()
    target = options.collection if options.enabled else ""
    hidden = False
    for collection in sorted({options.collection, was.namespace} - {""}):
        hidden = hidden or not (can_enable or await reads((trunk[0], collection)))
    rules = options.link_rules
    return CodeRepoDocuments(
        enabled=options.enabled,
        paths=list(options.paths),
        link_template=options.link_template,
        namespace="" if hidden else was.namespace or namespace,
        collection="" if hidden else options.collection,
        link_strip_prefix=rules.strip_prefix,
        link_extension=rules.extension,
        link_index_names=list(rules.index_names),
        path_tag_segments=options.path_tag_segments,
        unavailable=was.unavailable,
        leaving=bool(was.leaving) or bool(was.namespace and was.namespace != target),
        count=0 if hidden else was.count,
        head=was.head,
        left_out=was.left_out,
        auto_anchors=options.auto_anchors,
        auto_anchor_exclude=list(options.auto_anchor_exclude),
        body_marks=options.body_marks,
        repo_id=repo_id,
        can_enable=can_enable,
        notice=""
        if options.enabled or not repo_id
        else mark_notes.documents_off_notice(
            namespace, can_enable=can_enable, collection=options.collection, named=not hidden
        ),
        enable_effects=mark_notes.documents_enable_effects(
            namespace, collection=options.collection, named=not hidden
        ),
    )


def _collection_checks() -> Callable[[tuple[str, str]], Awaitable[bool]]:
    """Whether the caller reads a collection, asked once per listing: every repository
    whose documents are in one asks the same check. A check that could not be verified
    says no."""
    from server.auth.authz import row_reach

    known: dict[tuple[str, str], bool] = {}

    async def reads(collection: tuple[str, str]) -> bool:
        if collection not in known:
            known[collection] = bool(await row_reach(*collection, Role.VIEWER))
        return known[collection]

    return reads


def _enable_checks(
    auth: Any, state: _DirectoryState
) -> Callable[[tuple[str, str]], Awaitable[bool]]:
    """`_can_set_documents` for one listing, asked once per trunk: every branch row of a
    repository asks the same check of the same trunk."""
    known: dict[tuple[str, str], bool] = {}

    async def can_enable(trunk: tuple[str, str]) -> bool:
        if trunk not in known:
            known[trunk] = await _can_set_documents(auth, state, trunk)
        return known[trunk]

    return can_enable


async def _can_set_documents(auth: Any, state: _DirectoryState, trunk: tuple[str, str]) -> bool:
    """Whether `code.repo.set_documents`' own gate, admin on the trunk, admits the caller:
    by a grant, a role its token claims, or with auth off. The grant is the one the
    listing read, so the check reads none of its own."""
    from server.auth.authz import check_authorized

    try:
        await check_authorized(
            auth,
            Role.ADMIN,
            org=trunk[0],
            namespace=trunk[1],
            **_known_grant_kw(state.roles, trunk, grants_read=state.maintained is not None),
        )
    except Exception as exc:  # noqa: BLE001 — the enable hint must not fail the listing
        if not isinstance(exc, (PermissionError, IdentityIncompleteError)):
            # a refusal is the answer; a check that could not run says no without knowing
            degradations.partial("identity", "documents_enable_unchecked", exc)
        return False
    return True


async def _bound_trackers() -> Any:
    """The trackers each (org, code namespace) links, primary
    first — the maintainer's links, else the deployment's map ([] = none) —
    from the snapshot `code.repo.set_source` refreshes; a failed refresh
    keeps the last one. The page shows the binding as it is, not a guess
    from which record names the repository. The operator's repositories are read
    once for the whole listing."""
    from server.tracker.app import binding

    await binding.refresh_overrides()  # never raises: a failed one keeps the last snapshot
    return functools.partial(
        binding.tracker_namespaces_for, operator=binding.operator_repositories()
    )


def _my_status(auth: Any, state: _DirectoryState, key: tuple[str, str]) -> str:
    """`my_status`: the caller's own grant or request on the entry, which Leave or Withdraw
    ends; a delegated token's own, not its creator's."""
    delegated = getattr(auth, "creator", "")
    return ((state.own_standing or {}) if delegated else state.standing).get(key, "none")


def _my_role(auth: Any, state: _DirectoryState, key: tuple[str, str], *, readable: bool) -> str:
    """`my_role`: the caller's role on the entry as the listing read it (`state.roles`); a
    delegated token's, as its gate admits it: none where the gate refused the read, which
    it may do before reading the classification, and elsewhere `authz.delegated_role` under
    the classification the gate read (`is_restricted_cached`), not the directory row this
    listing read, which may restrict the entry before that snapshot does."""
    from server.auth.authz import delegated_role, grant_role
    from server.identity.app.namespace_classification import is_restricted_cached

    role = state.roles.get(key, "")
    if not getattr(auth, "creator", ""):
        return role
    if not readable:
        return ""
    held = delegated_role(
        auth,
        key[0],
        key[1],
        creator=grant_role(role),
        own=grant_role((state.own_roles or {}).get(key)),
        restricted=is_restricted_cached(*key),
    )
    return "" if held is None else held.name.lower()


def _unreadable_reason(auth: Any, cfg: Any, restricted: bool, role: str) -> str:
    """Why the gate refused this row, in the vocabulary the row's own Join / Request
    buttons already speak — never more. `role` is the caller's role on the entry as the
    listing read it: its own ACTIVE grant, a delegated token's creator's, or an inheriting
    account's creator's (empty = none). A restricted entry (rule 2) is refused to its own
    grant holder when the token does not name it and is no sign-in of theirs, which reaches
    it by the grant (`own_sign_in`): that is `token_scope`, the one case the caller can fix
    alone (a sign-in, or a token naming the namespace)."""
    from server.auth.authz import names_namespace

    if not role:
        return "not_member"
    if restricted and not (auth.own_sign_in or names_namespace(auth, cfg.org, cfg.namespace)):
        return "token_scope"
    return "closed"


_Keyed = dict[tuple[str, str], str]
_KeySet = set[tuple[str, str]]


class _DirectoryState(NamedTuple):
    """The listing's one directory read, per configured (org, namespace): the resolved join
    policy, the directory row's kind, the caller's standing from its own rows (a delegated
    token's creator's; `member` or `pending`; absent, none), the caller's role as the
    listing read it (`_known_grant_kw`), the entries that HAVE an active admin (None when
    any directory read but the account row's failed, which the caller renders as
    "maintained"), and the entries whose directory row says `restricted` (`_is_restricted`
    reads the entry too)."""

    policies: _Keyed
    kinds: _Keyed
    standing: _Keyed
    roles: _Keyed
    maintained: _KeySet | None
    restricted_rows: frozenset[tuple[str, str]] = frozenset()
    # A delegated token's own standing and active roles, read apart: its `standing`, which
    # lists an entry to it, and its `roles`, which its gate reads, are its creator's.
    own_standing: _Keyed | None = None
    own_roles: _Keyed | None = None


def _is_restricted(restricted_rows: Collection[tuple[str, str]], org: str, ns: str) -> bool:
    """Restricted by its entry or the classification snapshot (`is_restricted_cached`), or by
    the directory row this listing read, which the snapshot may lag or not hold yet."""
    from server.identity.app.namespace_classification import is_restricted_cached

    return (org, ns) in restricted_rows or is_restricted_cached(org, ns)


async def _listing_gate(auth: Any, cfg: Any, state: _DirectoryState) -> bool | None:
    """How `code.repos` lists one entry to this caller: True readable, False
    request-only (name, branch, rule, own standing; no counts, no freshness), None
    hidden. The grants were read once for the whole listing (`_repo_directory_state`);
    the gate takes that answer instead of one grants read per repository. A failed
    directory read (`maintained` None) leaves the gate to its own."""
    from server.auth.authz import check_authorized, lists_as_flat_admin

    if auth is None:
        return True
    key = (cfg.org, cfg.namespace)
    try:
        await check_authorized(
            auth,
            Role.VIEWER,
            org=cfg.org,
            namespace=cfg.namespace,
            **_known_grant_kw(state.roles, key, grants_read=state.maintained is not None),
        )
        return True
    except Exception as exc:  # noqa: BLE001 — PermissionError / IdentityIncomplete
        if not isinstance(exc, (PermissionError, IdentityIncompleteError)):
            # a refusal is the answer; a check that could not run (a failed grant or
            # SCIM read) lists the entry request-only without knowing
            degradations.partial("identity", "listing_gate_unchecked", exc)
        elif getattr(exc, "unverified", False):
            # A refusal made without a read the check needed (`fail_closed`). Its text
            # names the entry, which this listing may hide, so the note gives no reason.
            degradations.partial("identity", "listing_gate_unchecked")
        # A caller of another org sees nothing, nor does anyone where the rule is unread:
        # with no directory row the join takes nothing there, and after a failed read the
        # rule is unknown.
        policy = state.policies.get(key)
        if policy is None or getattr(auth, "org", None) not in ("*", cfg.org):
            return None
        # Its members and requesters see their own row whatever the rule; a delegated
        # token, its creator's and its own, so a leave or a withdraw reaches its own.
        if key in state.standing or key in (state.own_standing or {}):
            return False
        # A restricted entry, only where its row is a repository's and its rule is
        # approval: namespace.browse lists it and the join takes a stranger's request
        # there, both deciding from the row's kind.
        if _is_restricted(state.restricted_rows, cfg.org, cfg.namespace):
            return False if listed_when_restricted(state.kinds[key], policy) else None
        # A closed one only to a flat admin, flagged unreadable (the adopt path); a
        # delegated token only where its creator would pass (`lists_as_flat_admin`).
        if policy == "closed" and not await lists_as_flat_admin(auth, cfg.org):
            return None
        return False


async def listing_gates(
    auth: Any, org: str, namespaces: Collection[str] | None = None
) -> dict[str, bool | None]:
    """How `code.repos` lists each configured code namespace of `org` (those in
    `namespaces`, or all) to this caller, decided by the listing's own gate
    (`_listing_gate`) on one directory read made for those entries alone: another
    entry is in no statement. True readable, False request-only, None hidden; a name with
    no configured entry is absent. A gate that cannot decide lists its entry request-only
    or hides it, as `code.repos` does, and notes `identity/listing_gate_unchecked`."""
    from server.code.app.index.repo_registry import refresh_db_repos
    from server.code.domain.index.repos import configured_repos, derived_once

    await refresh_db_repos()
    wanted = None if namespaces is None else set(namespaces)
    with derived_once():  # the gate is asked of every entry
        entries = [
            c
            for c in configured_repos()
            if c.org == org and (wanted is None or c.namespace in wanted)
        ]
        if not entries:
            return {}
        state = await _repo_directory_state(auth, entries)
        return {c.namespace: await _listing_gate(auth, c, state) for c in entries}


async def listed(auth: Any, org: str, namespaces: Collection[str]) -> frozenset[str]:
    """Those of `namespaces` that `code.repos` lists to this caller, readable or
    request-only (`listing_gates`): one it hides, or one with no configured entry, is not.
    No namespace, no read."""
    if not namespaces:
        return frozenset()
    gates = await listing_gates(auth, org, namespaces)
    return frozenset(ns for ns, gate in gates.items() if gate is not None)


async def readable_namespaces(auth: Any, org: str) -> list[str]:
    """The code namespaces of `org` this caller reads, sorted: the entries `code.repos`
    lists to it as readable (`listing_gates`). An entry it lists request-only, or hides,
    is not one. For a refusal that tells a caller which namespace to name."""
    return sorted(ns for ns, gate in (await listing_gates(auth, org)).items() if gate)


async def known_readable_namespaces(auth: Any, org: str) -> list[str] | None:
    """`readable_namespaces`, for an answer that says how many there are: None when it rests
    on a read that failed, which the listing's gate noted or marked (`fail_closed`), so an
    entry may be missing. The note and the mark stay off the caller's request."""
    from server.auth import fail_closed
    from server.auth.aliases import aliases_of
    from server.auth.service_accounts import read_sa_creator

    marked = fail_closed.unreadable()
    fail_closed.reset()
    try:
        with degradations.scoped() as noted:
            if auth is not None:
                # The listing reads the token's spellings (its creator's and its own) and,
                # with no creator claim, its account's row in tasks of their own, whose
                # mark does not reach this one. Read here first: a failure raises, and an
                # answer found is kept for the listing.
                for subject in dict.fromkeys((auth.creator or auth.subject, auth.subject)):
                    await aliases_of(org, subject)
                if not auth.creator:
                    await read_sa_creator(org, auth.subject)
            readable = await readable_namespaces(auth, org)
        unread = bool(noted) or fail_closed.unreadable()
    finally:
        fail_closed.reset()
        if marked:
            fail_closed.note_unreadable()
    return None if unread else readable


def _known_grant_kw(
    roles: dict[tuple[str, str], str], key: tuple[str, str], *, grants_read: bool
) -> dict[str, Any]:
    """The `known_grant` argument for the gate: the principal's role on `key` as the
    listing read it (its own active grant, a delegated token's creator's, or an inheriting
    account's creator's), or None where it found none; nothing (the gate reads for itself)
    when any directory read but the account row's failed (`maintained` None)."""
    from server.auth.authz import grant_role

    if not grants_read:
        return {}
    return {"known_grant": grant_role(roles.get(key))}


async def _repo_directory_state(
    auth: Any, entries: Collection[Any] | None = None
) -> _DirectoryState:
    """The `_DirectoryState` of every configured code namespace, or of `entries` alone
    (every statement then names those and no other), from the directory rows
    still active (a deleted namespace's row reads as none). First, together: the policies,
    the maintainers and, on a cache miss, the caller's aliases in each org the token
    reaches (a few orgs at a time), since the directory ties a person's spellings per org
    and the gate reads them in the entry's org; then the caller's grants under those
    spellings: a delegated token's creator's and its own, in one statement, told apart by
    spelling, and a delegation token's only on the entries its role map names. For an
    `sa:` subject of a token with no creator claim, up to two more in each org the token
    reaches, read the same way: its account row (cached once found), and where that
    account inherits, its creator's cached grant map. A failed policies or
    maintainers read lists only what the caller reads; a failed grants or grant-map read
    leaves the gate its own read, and a failed grants read leaves the caller's standing
    unread too, so an entry listed to its members and requesters only (a closed one, a
    restricted one off approval) is left out, as for a stranger, rather than confirmed on
    a guess; a failed account-row read reads as no inheritance, as the gate's own does.
    The listing fails on none of them; a failed policies, maintainers, grants or
    grant-map read is noted as `directory_state_unread`, a failed account-row read as
    `account_row_unread`."""
    from server.auth.default_namespace import auth_off_subject
    from server.code.domain.index.repos import configured_repos
    from server.core.ch import get_client

    keys = [(c.org, c.namespace) for c in (configured_repos() if entries is None else entries)]
    if not keys:
        return _DirectoryState({}, {}, {}, {}, set())
    policies: _Keyed = {}
    kinds: _Keyed = {}
    standing: _Keyed = {}
    roles: _Keyed = {}
    own_standing: _Keyed = {}
    own_roles: _Keyed = {}
    maintained: _KeySet | None = None
    restricted_rows: _KeySet = set()
    try:
        ch = get_client()
        # A delegated token's gate reads its creator's grants (`roles`). Its creator's
        # standing and its own each list an entry to it (`standing`, `own_standing`); its own
        # rows are what a leave or a withdraw ends, and one factor of its gate on a
        # restricted entry (`own_roles`).
        creator = str(getattr(auth, "creator", "") or "") if auth is not None else ""
        subject = (
            creator or str(getattr(auth, "subject", "") or "")
            if auth is not None
            else auth_off_subject()
        )
        own_subject = str(getattr(auth, "subject", "") or "") if creator else ""
        # A token minted for its creator's own subject reads one set of spellings.
        same = own_subject == subject
        org = str(getattr(auth, "org", "") or "") if auth is not None else ""

        async def _spellings(subject: str) -> list[tuple[str, str]]:
            """(org, spelling) for each org the token may act in (`authz.may_act_in_org`:
            its own, every org for `*` or a platform admin), as the gate reads a grant in
            the entry's org: the login handle and the verified email are one person there,
            so a grant under either is the caller's. Lowered, as the gate's own grant read
            matches any case. With auth off, the subject alone in every org."""
            if not subject:
                return []
            from server.auth.aliases import lowered, subject_aliases
            from server.auth.authz import may_act_in_org

            orgs = sorted({k[0] for k in keys if auth is None or may_act_in_org(auth, k[0])})
            if auth is None:
                return [(o, subject.lower()) for o in orgs]
            spelled = await _a_few_at_a_time(lambda o: subject_aliases(o, subject, ch=ch), orgs)
            return [(o, s) for o, each in zip(orgs, spelled, strict=True) for s in lowered(each)]

        # The three independent reads leave together (policies, maintainers, the
        # caller's aliases); a delegated token's own aliases follow, and the grants
        # read waits on both.
        rows, maintained_now, subs = await asyncio.gather(
            _policy_rows(ch, keys), _maintained_entries(ch, keys), _spellings(subject)
        )
        # After the creator's, so the alias reads stay a few at a time.
        own_subs = subs if same else await _spellings(own_subject)
        for r in rows:
            key = (str(r["org"]), str(r["namespace"]))
            policies[key] = effective_join_policy(r)
            kinds[key] = str(r["kind"])
            if str(r["classification"]) == "restricted":
                restricted_rows.add(key)
        if subs or own_subs:
            grants = await _keyed_grants(ch, list(dict.fromkeys(subs + own_subs)), keys)
            if getattr(auth, "act", ""):
                # A delegation token learns of the person's grants and requests only on the
                # entries its role map names, as `namespace.list_mine` lists them; its gate
                # refuses every other entry whatever the person holds there.
                grants = [
                    g
                    for g in grants
                    if auth.effective_role(str(g["org"]), str(g["namespace"])) is not None
                ]
            # A delegated token's gate reads its creator's rows; a row under both spellings
            # counts for both (a token minted for its creator's own subject).
            theirs, mine = set(subs), set(own_subs)
            _fold_grants(
                [g for g in grants if _spelled(g, theirs)] if creator else grants, roles, standing
            )
            _fold_grants([g for g in grants if _spelled(g, mine)], own_roles, own_standing)
            # A delegated token reads as its creator already, whose gate reads no further
            # inheritance (`authz._check_delegated`).
            if org and not creator:
                roles.update(await _inherited_roles(org, subject, keys, roles, restricted_rows))
        # Set only once the grants are read: a non-None `maintained` tells the
        # gate the listing read them, so a failed read must leave it None and
        # the gate reads each grant for itself.
        maintained = maintained_now
    except Exception as err:  # noqa: BLE001 — the listing must not fail on the directory read
        degradations.partial("identity", "directory_state_unread", err)
    return _DirectoryState(
        policies,
        kinds,
        standing,
        roles,
        maintained,
        frozenset(restricted_rows),
        own_standing,
        own_roles,
    )


def _spelled(grant: dict[str, Any], spellings: set[tuple[str, str]]) -> bool:
    """Whether a grant row is held under one of `spellings` (org, lowered subject)."""
    return (str(grant["org"]), str(grant.get("spelling") or "")) in spellings


def _fold_grants(grants: list[dict[str, Any]], roles: _Keyed, standing: _Keyed) -> None:
    """Fold one subject's grant rows into its role and standing per entry. One person may
    hold rows under several spellings. As the gate's own read (`authz.grant_role_for`), the
    active row whose role ranks highest by its exact name counts, read as
    `authz.grant_role` reads it; any grant outranks a request. Of the unrevoked rows, only
    `active` grants and `pending` requests count."""
    ranks: dict[tuple[str, str], int] = {}
    for g in grants:
        key = (str(g["org"]), str(g["namespace"]))
        status = str(g.get("status") or "")
        role = str(g.get("role") or "")
        rank = grant_rank(role)
        if status == "active" and (key not in ranks or rank > ranks[key]):
            ranks[key] = rank
            roles[key] = role.strip().lower()
        if status == "pending":
            standing.setdefault(key, "pending")
        elif status == "active":
            standing[key] = "member"


async def _inherited_roles(
    org: str,
    subject: str,
    keys: list[tuple[str, str]],
    own: Collection[tuple[str, str]],
    restricted_rows: _KeySet,
) -> _Keyed:
    """The role a service account that inherits its creator's grants
    (`service_accounts.read_inheriting_creator`) holds through its creator's live grant on
    each entry the token's `org` reaches (every configured org for an org-wide `*` token)
    and not in `own`, the entries where it holds an active grant of its own. As the gate
    (`authz._lookup_grant`), it reads the account row in the entry's org, and an org whose
    row cannot be read inherits nothing, noted once as `account_row_unread`; as the other
    listings' gate (`CachedGate`), it reads the creator's cached grant map, where the
    gate's own read (`grant_role_for`) reads the creator's grant row fresh. Not on a
    restricted entry (`_is_restricted`), whose check reads no inheritance
    (`authz._check_restricted`). The caller's standing is left to its own rows: the
    dashboard reads a `member` or `pending` status as a row of the subject's, which caps
    a token naming the namespace, as `authz.claim_cap` does."""
    from server.auth.service_accounts import RegistryUnreadable, read_inheriting_creator
    from server.core import grant_cache

    unread: list[RegistryUnreadable] = []

    async def _creator(o: str) -> str | None:
        # Caught per org: an unread row costs that org's inheritance and leaves the
        # grants this listing read standing.
        try:
            return await read_inheriting_creator(o, subject)
        except RegistryUnreadable as err:
            unread.append(err)
            return None

    # For an org-wide token every org but the account's is an uncached miss, so the
    # account rows are read side by side, a few at a time.
    orgs = sorted({k[0] for k in keys if org in ("*", k[0])})
    creators = await _a_few_at_a_time(_creator, orgs)
    if unread:
        degradations.partial("identity", "account_row_unread", unread[0])
    found = [(o, c) for o, c in zip(orgs, creators, strict=True) if c is not None]
    creator_maps = await _a_few_at_a_time(lambda oc: grant_cache.grant_map(*oc), found)
    maps = {o: m for (o, _), m in zip(found, creator_maps, strict=True)}
    inherited: _Keyed = {}
    for key in keys:
        creator_grants = maps.get(key[0])
        if creator_grants is None or key in own or _is_restricted(restricted_rows, *key):
            continue
        role = rank_role(creator_grants.rank(key[1]) or 0)
        if role is not None:
            inherited[key] = role.name.lower()
    return inherited


# Reads one listing runs side by side: per org, beside its policies and maintainers
# statements, each holding a ClickHouse connection (a `*` token or a platform admin reads
# once per org), and its review count's statement; per mirror, its default branch, each
# starting git on a cold cache.
# not a setting: one request's fan-out; the ClickHouse pool bounds the total
_READS_AT_ONCE = 8


async def _a_few_at_a_time[A, T](read: Callable[[A], Awaitable[T]], args: list[A]) -> list[T]:
    """`read` over `args` in order, `_READS_AT_ONCE` side by side."""
    out: list[T] = []
    for i in range(0, len(args), _READS_AT_ONCE):
        out.extend(await asyncio.gather(*(read(a) for a in args[i : i + _READS_AT_ONCE])))
    return out


# The directory columns the gate reads of an entry.
_POLICY_COLUMNS = (
    "org",
    "namespace",
    "visibility",
    "requires_approval",
    "kind",
    "join_policy",
    "classification",
)


async def _policy_rows(ch: Any, keys: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """The directory's active rows of `keys`, with what the gate reads of each: from the
    registry's head under the Postgres authority."""
    if pg.enabled():
        return await pg_registry.keyed(_POLICY_COLUMNS, keys, "active")
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT org, namespace, toString(visibility) AS visibility, requires_approval,
               ifNull(kind, 'memory') AS kind, toString(join_policy) AS join_policy,
               toString(classification) AS classification
        FROM loom.namespaces FINAL
        WHERE (org, namespace) IN {keys:Array(Tuple(String, String))} AND active
        """,
        params={"keys": keys},
    )
    return rows


async def _keyed_grants(
    ch: Any, subs: list[tuple[str, str]], keys: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    """The rows not ended on `keys` under any of `subs`, (org, lowered spelling) pairs: an
    expired grant's role must not reach the gate as a known grant."""
    if pg.enabled():
        return await pg.fetch_rows(
            f"""
            SELECT org, namespace, status, role, lower(subject) AS spelling
            FROM loom.namespace_grants
            WHERE (org, lower(subject)) IN (SELECT * FROM unnest($1::text[], $2::text[]))
              AND {UNENDED_GRANT}
              AND (org, namespace) IN (SELECT * FROM unnest($3::text[], $4::text[]))
            """,
            [o for o, _ in subs],
            [s for _, s in subs],
            [o for o, _ in keys],
            [n for _, n in keys],
        )
    return list(
        await ch.query_all(
            """
                SELECT org, namespace, status, toString(role) AS role,
                       lower(subject) AS spelling
                FROM loom.namespace_grants FINAL
                WHERE (org, lower(subject)) IN {subs:Array(Tuple(String, String))}
                  AND {unended}
                  AND (org, namespace) IN {keys:Array(Tuple(String, String))}
                """.replace("{unended}", UNENDED_GRANT),
            params={"subs": subs, "keys": keys},
        )
    )


async def _maintained_entries(ch: Any, keys: list[tuple[str, str]]) -> _KeySet:
    """The configured entries on which ANY subject holds an
    active admin grant — one grouped statement over the grants table for all
    keys, the same predicate `grant_role_for` applies to one subject. Not
    the caller's grants: the question is "does anyone maintain it", so the
    page offers adopt only on a truly ownerless entry."""
    if pg.enabled():
        found = await pg.fetch_rows(
            "SELECT DISTINCT org, namespace FROM loom.namespace_grants"
            f" WHERE role = 'admin' AND {LIVE_GRANT}"
            " AND (org, namespace) IN (SELECT * FROM unnest($1::text[], $2::text[]))",
            [o for o, _ in keys],
            [n for _, n in keys],
        )
        return {(str(r["org"]), str(r["namespace"])) for r in found}
    rows = await ch.query_all(
        """
        SELECT org, namespace
        FROM loom.namespace_grants FINAL
        WHERE role = 'admin' AND {live}
          AND (org, namespace) IN {keys:Array(Tuple(String, String))}
        GROUP BY org, namespace
        """.replace("{live}", LIVE_GRANT),
        params={"keys": keys},
    )
    return {(str(r["org"]), str(r["namespace"])) for r in rows}
