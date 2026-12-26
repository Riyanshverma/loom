"""Which merged changes close an issue, read from links
(docs/features/code-index/history-and-prs.md#which-changes-close-an-issue).

Each change the ledger writes states the issues its description closes as `fixes` links
(`pr_links`): `record` writes them beside the ledger rows a sync inserts, from the full
descriptions it fetched, and `catch_up` derives every change whose derivation record is
not current, the rows an older build or a failed `record` wrote among them, from the stored
excerpt, or from the full description read again when the excerpt was cut. The readers,
`closing_changes` and `closed_issues`, read the code plane's own strong links at their
stored authority, and for a caller also the strong `fixes` links a `github` source states
in the namespaces the caller reads, under the one authority rule; a link whose owner the
caller cannot read is dropped and counted nowhere. A closure a source's link adds to is
that caller's, and no cache keeps what is built on it. `attach` sets each ledger row's
`linked_issues` from them, so every reader of that key renders closure from links.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import string
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from itertools import batched
from typing import Any, Final, Literal

from server.auth.context import current_auth
from server.code.domain import pr_links
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS
from server.code.store.index.pr_history import PrVersion
from server.core.ch import plain_reads, query_step_tag
from server.core.hashing import sha256_text
from server.core.instances import fleet_at_cached
from server.identity.app.namespace_ontology import load_relations
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.domain.item_links import LINK_STORE_MIGRATION, Authority, ItemRef
from server.knowledge.domain.source_profile import digest_text
from server.memory.domain.pr_block import strip_block
from server.observability import degradations
from server.settings import settings
from server.workers import pass_context

logger = logging.getLogger(__name__)
# What the PR history worker's own passes log under: `record` and `catch_up` run there.
_worker_log = logging.getLogger("loom.workers.code_pr_history")

# not a setting: the stale changes one pass derives per entry
CATCH_UP_ROWS: Final = 500
# not a setting: the full descriptions one pass reads again per entry
REFETCH_PER_PASS: Final = 50
# The rules digest, whether descriptions could be read again, and the ledger generation
# the last complete catch-up read.
STATE_KEY: Final = "pr_links:generation"
# not a setting: the links one read of an issue's or a change's closure gathers per end
_LINKS_READ: Final = 64
# What a word is made of where a reference rule's `\b` reads one.
_WORD: Final = string.ascii_letters + string.digits + "_"

# The full description of the change a ledger row (as `bodies_for` reads it) records, read
# again from where the sync read it; None when that source answers it holds no such merged
# change. Raises the source's error (`GitHubError`, `GitError`) when it does not answer.
Refetch = Callable[[Mapping[str, Any]], Awaitable[str | None]]


# ---- writing ------------------------------------------------------------------------


def _owned(cfg: Any, row: Mapping[str, Any], body: str) -> item_links_write.Asserted:
    """What change `row` of the ledger states: its closing links from `body`, none for a
    tombstoned row, owned at its owner address and the row's version."""
    change = pr_links.change_address(cfg.repo, int(row["pr_number"]))
    refs = () if row.get("tombstoned_at") else pr_links.closing_refs(body, repository=cfg.repo)
    item = ItemRef(
        cfg.org,
        cfg.namespace,
        pr_links.owner_of(change),
        int(row["version"]),
        pr_links.CODE_SOURCE_KEY,
    )
    links = pr_links.assertions(
        change, refs, repository=cfg.repo, author=str(row.get("author") or "")
    )
    return item_links_write.Asserted(item, links, content_sha256=sha256_text(body))


def _cut(row: Mapping[str, Any]) -> bool:
    """Whether a live ledger row's excerpt was cut at BODY_EXCERPT_CHARS, so its
    description may run past it."""
    return not row.get("tombstoned_at") and len(str(row["body_excerpt"])) >= BODY_EXCERPT_CHARS


def _excerpt(row: Mapping[str, Any]) -> str:
    """The text a ledger row's excerpt states: all of it, less the word a cut one (`_cut`)
    ends on, which may run on past the cut (`#12` of `#12345`)."""
    text = str(row["body_excerpt"])
    return text.rstrip(_WORD) if _cut(row) else text


async def _assert(cfg: Any, rows: Iterable[Mapping[str, Any]], full: Mapping[int, str]) -> int:
    """State the closing links of the ledger `rows`, each from its full description in
    `full` (by number), else from its excerpt (`_excerpt`); how many rows that was. The
    records of the rows whose cut excerpt was all the text read are marked so
    (`pr_links.TEXT_CLASS`), in a batch of their own: a pass that can read their
    descriptions again derives them once more."""
    whole: list[item_links_write.Asserted] = []
    cut: list[item_links_write.Asserted] = []
    for r in rows:
        n = int(r["pr_number"])
        owned = _owned(cfg, r, full.get(n, _excerpt(r)))
        (whole if n in full or not _cut(r) else cut).append(owned)
    for batch, excerpt in ((whole, False), (cut, True)):
        if batch:
            await item_links_write.assert_batch(
                batch,
                writer=pr_links.CLOSING_WRITER,
                asserters=pr_links.ASSERTER_CLASS,
                record_digests=pr_links.record_digests(excerpt=excerpt),
            )
    return len(whole) + len(cut)


async def record(cfg: Any, rows: Sequence[Mapping[str, Any]], bodies: Mapping[int, str]) -> None:
    """The closing links of the ledger `rows` a sync just inserted, from the full
    descriptions it fetched (`bodies`, by number), else from a row's excerpt. A row whose
    author an entry keeps out keeps no text (`KeepOut.blank`), and nothing is derived from
    its description. Never raises: the ledger write stands, and `catch_up` derives what
    this did not write."""
    if not rows or not pr_links.closable(cfg.repo) or not await item_links_write.links_open():
        return
    kept = (int(r["pr_number"]) for r in rows if r["body_excerpt"])
    try:
        await _assert(cfg, rows, {n: bodies[n] for n in kept if n in bodies})
    except Exception as e:  # noqa: BLE001 — the ledger write stands; the catch-up derives these
        _worker_log.warning(
            "code_pr_history: closing links for %s deferred: %s", cfg.label, type(e).__name__
        )


def _digests(*, rereadable: bool) -> tuple[str, ...]:
    """The record digests of a change derived under the current rules: from its whole
    text, and where descriptions cannot be read again (`rereadable`), from a cut excerpt
    alone, the most such a pass can read."""
    whole = digest_text(pr_links.record_digests())
    return (whole,) if rereadable else (whole, digest_text(pr_links.record_digests(excerpt=True)))


def _current(
    d: item_links_read.Derivation | None,
    v: PrVersion,
    digests: Collection[str],
    *,
    rereadable: bool,
) -> bool:
    """Whether a change's record holds the ledger row's version under one of `digests`
    (`_digests`), so a record of links read from a cut excerpt alone is behind once the
    description can be read again. A live change whose excerpt was cut (`PrVersion.cut`),
    when its description cannot be read again, keeps the links it was derived with at its
    version: deriving it from the excerpt would retract a link found past the cut."""
    if d is None or d.revision != v.version:
        return False
    return (v.cut and not rereadable) or d.digest in digests


def _take(stale: Iterable[PrVersion], *, cuts: int, rows: int) -> list[int]:
    """The numbers of the first `rows` changes of `stale`, in its order, `cuts` at most of
    them with an excerpt read as cut (`PrVersion.cut`)."""
    take: list[int] = []
    for v in stale:
        if len(take) == rows:
            break
        if v.cut:
            if not cuts:
                continue
            cuts -= 1
        take.append(v.pr_number)
    return take


async def _stored(
    repo: Any, org: str, ns: str, stale: Sequence[PrVersion], *, rereadable: bool
) -> dict[int, Mapping[str, Any]]:
    """The stored rows, by number, of the stale changes one pass derives, taken in
    `stale`'s order: CATCH_UP_ROWS at most, and where descriptions are read again,
    REFETCH_PER_PASS cut ones at most, so the cut changes left waiting for a read keep no
    room from the others. `PrVersion.cut` tells a cut excerpt by its size in bytes; one of
    many-byte characters shorter than BODY_EXCERPT_CHARS characters is whole (`_cut`) and
    gives its slot to the next cut change. Each read takes up to REFETCH_PER_PASS changes
    read as cut, however few slots are left, so a run of many-byte whole ones costs few
    reads; a cut one read past the last slot waits for the next pass."""
    if not rereadable:
        take = [v.pr_number for v in stale[:CATCH_UP_ROWS]]
        return await repo.bodies_for(org, ns, take) if take else {}
    slots = REFETCH_PER_PASS  # the cut changes the pass may still take
    seen: set[int] = set()
    stored: dict[int, Mapping[str, Any]] = {}
    while slots and (
        take := _take(
            (v for v in stale if v.pr_number not in seen),
            cuts=REFETCH_PER_PASS,
            rows=CATCH_UP_ROWS - len(stored),
        )
    ):
        seen.update(take)
        for n, row in (await repo.bodies_for(org, ns, take)).items():
            if _cut(row):
                if not slots:
                    continue  # read, and left for the next pass
                slots -= 1
            stored[n] = row
    return stored


async def catch_up(
    cfg: Any, repo: Any, refetch: Refetch | None = None, *, stop: Callable[[], bool] = lambda: False
) -> int:
    """Derive the closing links of the entry's changes whose derivation record is not
    current (`_current`), CATCH_UP_ROWS a pass, newest first: those an older build or a
    failed `record` wrote, a rewritten or tombstoned row, one derived from its cut excerpt
    alone once its description can be read, and after a rules change every change but a
    cut one whose description cannot be read again. An excerpt cut at BODY_EXCERPT_CHARS
    is read in full again through `refetch`, at most REFETCH_PER_PASS a pass and while
    `stop()` holds off, the rest waiting for the next; with no `refetch` the excerpt is all
    the text there is. Once nothing is left the ledger's generation is kept: an unchanged
    ledger costs one aggregate read a pass, and one whose every row `record` derived under
    this rules digest costs a second over the records. How many changes it derived."""
    if not pr_links.closable(cfg.repo):
        return 0
    with query_step_tag("closing_catch_up"):
        if not await item_links_write.links_open():
            return 0
        org, ns = cfg.org, cfg.namespace
        rereadable = refetch is not None
        digests = _digests(rereadable=rereadable)
        generation = await repo.pr_history_generation(org, ns)
        # A mark kept with no second read leaves cut changes a second read derives again:
        # those under an older digest or from their excerpt alone.
        mark = f"{pr_links.rules_digest()}:{int(rereadable)}:{generation[0]}:{generation[1]}"
        if await repo.get_state(org, ns, STATE_KEY) == mark:
            return 0
        prefix = pr_links.change_prefix(cfg.repo)
        # Every row holds a current record at its version: the count and the sum of
        # versions match. A cut change kept under an older digest fails it, and the rows
        # are read one by one.
        if await item_links_read.derivation_totals(org, ns, prefix, digests) == generation:
            await repo.set_state(org, ns, STATE_KEY, mark)
            return 0
        versions = await repo.pr_versions(org, ns)
        done = await item_links_read.derivations(org, ns, prefix)

        def owner(n: int) -> str:
            return pr_links.owner_of(pr_links.change_address(cfg.repo, n))

        # Newest first: the changes questions name most are derived first.
        stale = [
            v
            for v in reversed(versions)
            if not _current(done.get(owner(v.pr_number)), v, digests, rereadable=rereadable)
        ]
        stored = await _stored(repo, org, ns, stale, rereadable=rereadable)
        full, waiting = await _full_bodies(cfg, stored, refetch, stop)
        pass_context.check_stop()  # after the reads: a lost lease writes nothing
        derived = await _assert(cfg, (row for n, row in stored.items() if n not in waiting), full)
        if derived == len(stale):
            await repo.set_state(org, ns, STATE_KEY, mark)
        if derived or waiting:
            _worker_log.info(
                "code_pr_history: %s closing links: %d changes derived, %d waiting for a "
                "full description, %d stale left",
                cfg.label,
                derived,
                len(waiting),
                len(stale) - derived,
            )
        return derived


async def _full_bodies(
    cfg: Any,
    stored: Mapping[int, Mapping[str, Any]],
    refetch: Refetch | None,
    stop: Callable[[], bool],
) -> tuple[dict[int, str], set[int]]:
    """The full descriptions of the live changes of `stored` whose excerpt was cut, read
    again through `refetch` newest first, none once `stop()` (`_stored` bounds how many),
    and the cut ones left waiting. A source that does not answer stops the reads: the rest
    wait for the next pass."""
    from server.clients.github import GitHubError
    from server.code.app.index.gitrepo import GitError

    if refetch is None:
        return {}, set()
    cut = sorted((n for n, row in stored.items() if _cut(row)), reverse=True)
    full: dict[int, str] = {}
    for n in cut:
        if stop():
            break
        try:
            body = await refetch(stored[n])
        except (GitHubError, GitError) as e:
            _worker_log.info("code_pr_history: %s description #%d unread: %s", cfg.label, n, e)
            break
        full[n] = strip_block(body) if body is not None else _excerpt(stored[n])
    return full, set(cut) - set(full)


# ---- reading ------------------------------------------------------------------------


def _unread(e: Exception) -> None:
    degradations.partial("knowledge", "closing_links_dropped", e)
    logger.info("code closure: a source's links unread (%s)", type(e).__name__)


async def _scope(org: str, ns: str) -> item_links_read.LinkScope | None:
    """The scope of the caller's links read addressed to `ns`; None with no caller (a
    worker, or a request with auth off, reads the code plane's own links alone), before
    every replica reads the link tables, and when the read fails, which is noted."""
    if current_auth() is None or not await fleet_at_cached(LINK_STORE_MIGRATION):
        return None
    try:
        with plain_reads():
            return await item_links_read.scope_for(org, ns)
    except Exception as e:  # noqa: BLE001 — a source's links add to the code plane's own
        _unread(e)
        return None


class LinkScopes:
    """The scopes of a request's links reads of the sources it reads (`_readable`), one
    for each namespace addressed, read by the first closure read that needs it and reused
    by the request's later ones. The caller's: one a request, never kept past it."""

    __slots__ = ("_scopes",)

    def __init__(self) -> None:
        self._scopes: dict[tuple[str, str], item_links_read.LinkScope | None] = {}

    async def scope(self, org: str, ns: str) -> item_links_read.LinkScope | None:
        """The scope of the caller's links read addressed to `ns` (`_scope`)."""
        if (org, ns) not in self._scopes:
            self._scopes[org, ns] = await _scope(org, ns)
        return self._scopes[org, ns]


async def _readable(
    org: str,
    ns: str,
    addresses: Sequence[str],
    direction: Literal["out", "in"],
    scopes: LinkScopes,
) -> dict[str, list[str]]:
    """The other end, as stored, of each strong `fixes` link at each of `addresses` in
    `direction` that the caller reads: in the scope of a links read addressed to `ns`,
    under the one authority rule, whose owner the caller may read, the seeds
    `knowledge_links_traverse_max_seeds` a read. {} with no scope (`LinkScopes.scope`)
    and when the read fails, which is noted."""
    if not addresses or (scope := await scopes.scope(org, ns)) is None:
        return {}
    pairs = ((pr_links.CLOSING_RELATION, direction),)
    try:
        with plain_reads():
            terms = item_links_read.authority_terms(scope, "strong")
            skip = (await load_relations(org, ns)).derived_names
            refs = [item_links_read.SeedRef(ns, a, a, ns, ()) for a in addresses]
            # No item is stored at an end: the owner of every link is checked.
            seeds = [
                dataclasses.replace(s, namespace="", source_uri="")
                for s in await item_links_read.with_keys(org, refs)
                if s.keys
            ]
            got: dict[item_links_read.SeedRef, item_links_read.NodeLinks] = {}
            for part in batched(seeds, settings.knowledge_links_traverse_max_seeds):
                got |= await item_links_read.node_links(
                    scope,
                    part,
                    pairs,
                    terms,
                    _LINKS_READ,
                    hub_degree=settings.knowledge_links_hub_degree,
                    skip=skip,
                    ends="stored",
                )
    except Exception as e:  # noqa: BLE001 — a source's links add to the code plane's own
        _unread(e)
        return {}
    return {seed.address: [link.other_address for link in nl.links] for seed, nl in got.items()}


async def _closure(
    org: str,
    ns: str,
    numbers: Sequence[int],
    direction: Literal["out", "in"],
    scopes: LinkScopes | None,
) -> dict[int, list[int]]:
    """number -> the sorted numbers at the other end of the strong `fixes` links at the
    namespace repository's issue `number` (`in`: the changes that close it) or change
    `number` (`out`: the issues it closes): the code plane's own links, and for a caller
    a source's it reads, the two read together. Empty lists for a namespace with no
    repository. A source's link that adds a number keeps what the request builds out of
    every cache (`degradations.unkeepable`): the code plane's own links are the same for
    every reader of the namespace, a source's only for those who read it."""
    wanted = list(dict.fromkeys(int(n) for n in numbers if int(n) > 0))
    entry = repo_for_namespace(org, ns)
    if not wanted or entry is None or not pr_links.closable(entry.repo):
        return {n: [] for n in wanted}
    at_issue = direction == "in"
    address = pr_links.issue_address if at_issue else pr_links.change_address
    ends = {address(entry.repo, n): n for n in wanted}
    own, theirs = await asyncio.gather(
        item_links_read.owned_ends(
            org,
            ns,
            list(ends),
            relation=pr_links.CLOSING_RELATION,
            direction=direction,
            asserters=pr_links.ASSERTER_CLASS,
            authority=Authority.STRONG,
        ),
        _readable(org, ns, list(ends), direction, LinkScopes() if scopes is None else scopes),
    )
    out: dict[int, list[int]] = {}
    added = False
    for end, n in ends.items():
        mine = pr_links.numbers_in(
            (e.other_address for e in own.get(end, ())), entry.repo, changes=at_issue
        )
        every = mine | pr_links.numbers_in(theirs.get(end, ()), entry.repo, changes=at_issue)
        added = added or every != mine
        out[n] = sorted(every)
    if added:
        degradations.unkeepable()
    return out


async def closing_changes(
    org: str, ns: str, issues: Sequence[int], *, scopes: LinkScopes | None = None
) -> dict[int, list[int]]:
    """issue -> the numbers of the namespace repository's changes with a strong `fixes`
    link to it, sorted. `scopes` shares the caller's scopes with the request's other
    closure reads."""
    return await _closure(org, ns, issues, "in", scopes)


async def closed_issues(
    org: str, ns: str, changes: Sequence[int], *, scopes: LinkScopes | None = None
) -> dict[int, list[int]]:
    """change -> the numbers of the namespace repository's issues it closes by a strong
    `fixes` link, sorted. `scopes` as for `closing_changes`."""
    return await _closure(org, ns, changes, "out", scopes)


async def attach(
    org: str, ns: str, rows: Iterable[dict[str, Any]], *, scopes: LinkScopes | None = None
) -> None:
    """Set `linked_issues` on each ledger row of `rows` (by `pr_number`) to the issues it
    closes (`closed_issues`, under `scopes`), in one read for them all. A failed read
    leaves every list empty and is noted."""
    rows = list(rows)
    try:
        numbers = [int(r.get("pr_number") or 0) for r in rows]
        closed = await closed_issues(org, ns, numbers, scopes=scopes)
    except Exception as e:  # noqa: BLE001 — closure adds to a ledger row and never gates it
        degradations.partial("code_index", "closure_dropped", e)
        logger.info("code closure: unread (%s)", type(e).__name__)
        closed = {}
    for r in rows:
        r["linked_issues"] = closed.get(int(r.get("pr_number") or 0), [])
