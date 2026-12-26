"""A namespace's team vocabulary as agents get it: compiled once per process and
namespace, kept for `namespace_ontology_cardinality_ttl_s` within `vocabulary_cache_bytes`,
and planned into a context.pack section or a plugin manifest
(docs/architecture/team-vocabulary.md#the-vocabulary-cache).

A cheap presence read comes first, so a namespace without vocabulary reads nothing more.
A register or confirm in this process moves the namespace's generation (`forget`), so the
next read rebuilds and a build that raced the write is not kept; another replica's write,
and a ref state the follow changed, reach this one within the TTL.

`extraction_offer` reads what memory extraction offers an input of a snapshot's types and
verbs, within the same limits on the matching done on the event loop.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.auth import authz
from server.code.app.repo_scope import repositories_by_id
from server.core import ch
from server.core.errors import BackendUnavailableError
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.identity.api.models_vocabulary import (
    VocabularyKey,
    VocabularyManifest,
    VocabularyManifestEntry,
)
from server.identity.app.code_refs import readable_repo_ids
from server.identity.domain import ontology_offer, type_tree
from server.identity.domain import vocabulary_render as render
from server.identity.domain.ontology_layers import OntologySnapshot
from server.identity.domain.vocabulary_compile import (
    DESCRIPTION_READ,
    CompiledVocabulary,
    compile_vocabulary,
)
from server.identity.domain.vocabulary_match import Match, match_text
from server.identity.store import ontology as store
from server.identity.store import ontology_refs as refs_store
from server.memory.domain.context_layout import SECTION_TOKENS_MIN
from server.observability import metrics
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: how long a failed read or build serves none; a client is told to retry
# after it (`retry_after_s`)
_VOCABULARY_FAILED_S: Final = 10.0
# The rows past which a compile runs in a thread, the bytes of rendered manifests kept
# (about 32 at the byte caps), and the prompt length matched on the loop (what the
# plugins send, well under a millisecond).
_OFF_LOOP_ENTRIES: Final = 500
_MANIFEST_BYTES: Final = 16 << 20
_MATCH_INLINE_CHARS: Final = 2_000


def _ttl() -> float:
    return settings.namespace_ontology_cardinality_ttl_s


# (org, namespace) -> this cache's count when the key was first read since it was last
# popped. `forget` pops the key, which moves the count, so every later read of the key
# takes a value no earlier read took. A key the bound dropped is read again at the
# current count: one more build at most, never a stale one kept.
_generations: TtlCache[tuple[str, str], int] = TtlCache(
    math.inf, name="identity.vocabulary_generations", maxsize=50_000
)
# (org, namespace) -> (generation, loaded_at, compiled or None), weighed in bytes; the
# bound is vocabulary_cache_bytes, set at first use.
_vocabulary_cache: TtlCache[tuple[str, str], tuple[int, float, CompiledVocabulary | None]] = (
    TtlCache(
        _ttl,
        name="identity.vocabulary",
        maxsize=5_000,
        weigh=lambda v: v[2].weight if v[2] is not None else 64,
    )
)
# (org, namespace) -> (generation, whether it may hold vocabulary; None: unread)
_present: TtlCache[tuple[str, str], tuple[int, bool | None]] = TtlCache(
    _ttl, name="identity.vocabulary_present", maxsize=50_000
)
# (org, namespace) -> the generation whose build failed
_vocabulary_failed: TtlCache[tuple[str, str], int] = TtlCache(
    _VOCABULARY_FAILED_S, name="identity.vocabulary_failed", maxsize=5_000
)
# (org, namespace, compiled stamp, readable repo ids) -> (estimated bytes, manifest)
_manifests: TtlCache[tuple[str, str, int, frozenset[str]], tuple[int, VocabularyManifest]] = (
    TtlCache(
        _ttl,
        name="identity.vocabulary_manifest",
        maxsize=1_024,
        weigh=lambda m: m[0],
        maxweight=_MANIFEST_BYTES,
    )
)


@dataclass(frozen=True, slots=True)
class _Built:
    compiled: CompiledVocabulary | None
    error: Exception | None = None


# one build per (org, namespace, generation), whoever waits for it
_builds: SingleFlight[tuple[str, str, int], _Built] = SingleFlight()


class VocabularyUnread(BackendUnavailableError):
    """Whether the namespace has vocabulary, or what it is, could not be read: the presence
    read failed, or the build failed now or within the last 10 s. Distinct from None,
    which says the namespace delivers nothing."""

    def __init__(self, cause: str) -> None:
        super().__init__(
            "This namespace's team vocabulary could not be read just now; try again in a "
            "few seconds.",
            reason="vocabulary_unread",
            retry_after_s=int(_VOCABULARY_FAILED_S),
        )
        self.cause = cause


def generation(org: str, namespace: str) -> int:
    """This process's generation of the namespace's vocabulary: a register or confirm of
    the namespace in this process moves it, and a write in another namespace does not.
    No I/O."""
    key = (org, namespace)
    gen = _generations.get(key)
    if gen is None:
        gen = _generations.generation
        _generations.put(key, gen)
    return gen


def forget(org: str, namespace: str) -> None:
    """Void the namespace's vocabulary, its presence answer and its builds under way, and
    no other namespace's. Called after a register or confirm wrote, in this process."""
    _generations.pop((org, namespace))


def _cache() -> TtlCache[tuple[str, str], tuple[int, float, CompiledVocabulary | None]]:
    """The vocabulary cache, its byte bound read from the setting at first use."""
    if not _vocabulary_cache.maxweight:
        _vocabulary_cache.maxweight = settings.vocabulary_cache_bytes
    return _vocabulary_cache


async def has_vocabulary(org: str, namespace: str) -> bool | None:
    """Whether the namespace may hold a deliverable entry; None when it could not be read.
    One read per namespace per TTL per process, under sequential reads so a read right
    after this process's register sees it. The answer is kept with the generation taken
    before the read and used only while that is current, so a read that raced a register
    of the namespace is never trusted. A failure is logged and counted, never noted on
    the answer, and kept for 10 s."""
    key = (org, namespace)
    gen = generation(org, namespace)
    hit = _present.get(key)
    if hit is not None and hit[0] == gen:
        metrics.record_vocabulary_read("presence", "hit")
        return hit[1]
    try:
        with ch.query_tag("identity.vocabulary.presence"), ch.sequential_reads():
            found = await store.any_vocabulary(org, namespace)
    except Exception as e:  # noqa: BLE001 — vocabulary is additive: an unread presence serves none
        log.warning("vocabulary %s/%s: presence read failed: %s", org, namespace, e)
        metrics.record_vocabulary_read("presence", "failed")
        _present.put(key, (gen, None), ttl_s=_VOCABULARY_FAILED_S)
        return None
    metrics.record_vocabulary_read("presence", "miss")
    _present.put(key, (gen, found))
    return found


async def load_vocabulary(org: str, namespace: str) -> CompiledVocabulary | None:
    """The compiled vocabulary; None when the namespace holds no deliverable entry (the
    presence read answered no, or the build compiled nothing); VocabularyUnread when that
    could not be decided."""
    present = await has_vocabulary(org, namespace)
    if present is None:
        raise VocabularyUnread("the presence read failed")
    return await compiled_vocabulary(org, namespace) if present else None


async def compiled_vocabulary(org: str, namespace: str) -> CompiledVocabulary | None:
    """The compiled vocabulary of a namespace whose presence read answered yes, from the
    cache or one build; None when the build compiled nothing; VocabularyUnread when it
    failed now or within the last 10 s."""
    key, gen, t0 = (org, namespace), generation(org, namespace), time.monotonic()
    hit = _cache().get(key)
    if hit is not None and hit[0] == gen and t0 - hit[1] < _ttl():
        metrics.record_vocabulary_read("build", "hit")
        return hit[2]
    if _vocabulary_failed.get(key) == gen:
        raise VocabularyUnread("the build failed in the last 10 s")
    built = await _builds.run(
        (org, namespace, gen), lambda: _build_and_keep(org, namespace, gen, t0)
    )
    if built.error is not None:
        raise VocabularyUnread("the build failed") from built.error
    return built.compiled


async def _build_and_keep(org: str, namespace: str, gen: int, t0: float) -> _Built:
    key = (org, namespace)
    try:
        with ch.query_tag("identity.vocabulary.build"), ch.sequential_reads():
            compiled = await _build(org, namespace)
    except Exception as e:  # noqa: BLE001 — vocabulary is additive: a failed build serves none
        log.warning("vocabulary %s/%s: build failed: %s", org, namespace, e)
        metrics.record_vocabulary_read("build", "failed")
        _vocabulary_failed.put(key, gen)
        return _Built(None, e)
    if generation(org, namespace) == gen:  # no register or confirm of the namespace meanwhile
        metrics.record_vocabulary_read("build", "miss")
        _cache().put(key, (gen, t0, compiled), started=t0)
    else:
        metrics.record_vocabulary_read("build", "stale")
    return _Built(compiled)


async def _build(org: str, namespace: str) -> CompiledVocabulary | None:
    """The namespace's deliverable entries compiled, each ref at the place and state its
    live row holds (`pending` while it has none), and each entity type with the parent type
    the type tree links it to. An unread repository registry fails the build
    (RegistryUnread), so no compile without repository names is kept for the TTL."""
    cap = settings.vocabulary_entries_max
    rows = await store.read_vocabulary(org, namespace, chars=DESCRIPTION_READ, cap=cap)
    if not rows:
        return None
    names: dict[str, str] = {}
    states: list[dict[str, Any]] = []
    if any(r["code_refs"] for r in rows):
        names = {rid: r.name for rid, r in repositories_by_id(org).items()}
        states = await refs_store.delivery_states(org, namespace)
    # The tree takes every accepted entity type, delivered or not, so it is read only when
    # a delivered type names a parent type.
    parents: Mapping[str, str] = {}
    if any(r.get("parent_type") for r in rows):
        types = await store.read_type_parents(org, namespace)
        accepted = (type_tree.TypeEntry(n, "accepted", parent=p) for n, p in types)
        parents = type_tree.build(accepted).parent
    total = int(rows[0]["total"])
    if len(rows) > _OFF_LOOP_ENTRIES:
        return await asyncio.to_thread(
            compile_vocabulary,
            rows,
            states,
            repo_names=names,
            entries_max=cap,
            total=total,
            parents=parents,
        )
    return compile_vocabulary(
        rows, states, repo_names=names, entries_max=cap, total=total, parents=parents
    )


def cached(org: str, namespace: str) -> CompiledVocabulary | None:
    """The compiled vocabulary this process holds for the namespace at its current
    generation, without a read; None when it holds none."""
    hit = _cache().get((org, namespace))
    if hit is None or hit[0] != generation(org, namespace):
        return None
    return hit[2]


async def reader_view(org: str, namespace: str, v: CompiledVocabulary) -> render.ReaderView:
    """What the caller may see of the vocabulary's refs: the repositories it may read,
    and whether it is an admin of the namespace. `admin` only decides whether a stale
    count is reported, which hides nothing, so an admin check that could not be verified
    reads as not an admin and leaves the answer verified; it is asked only when an entry
    is possibly stale."""
    readable = await readable_repo_ids(org, v.repo_ids) if v.repo_ids else frozenset()
    admin = bool(v.stale_count) and await authz.row_in_scope(
        org, namespace, Role.ADMIN, hides_answer=False
    )
    return render.ReaderView(readable, admin)


def section_tokens(mode: str) -> int:
    """The tokens a vocabulary section of `mode` may use, from the setting, as a pack
    sizes the section: 0 when delivery is off, else never under a section's floor, and at
    most the index's 100 at startup."""
    tokens = settings.vocabulary_section_tokens
    if not tokens:
        return 0
    tokens = max(SECTION_TOKENS_MIN, tokens)
    return min(render.INDEX_TOKENS, tokens) if mode == "startup" else tokens


async def manifest_for(
    org: str, namespace: str, v: CompiledVocabulary, view: render.ReaderView
) -> VocabularyManifest:
    """The plugin manifest of `v` for this reader, rendered once per compiled vocabulary
    and readable repositories: a session start does not render every line again, and a
    new build never answers an older one's manifest."""
    key = (org, namespace, v.stamp, view.readable)
    if (hit := _manifests.get(key)) is not None:
        return hit[1]
    if len(v.entries) > _OFF_LOOP_ENTRIES:
        data = await asyncio.to_thread(render.manifest, v, view)
    else:
        data = render.manifest(v, view)
    wire = manifest_wire(data)
    _manifests.put(key, (data.bytes, wire))
    return wire


def manifest_wire(data: render.ManifestData) -> VocabularyManifest:
    """The rendered manifest as the wire carries it, built without validation: every
    value comes from the compile."""
    return VocabularyManifest.model_construct(
        version=1,
        label=render.LABEL,
        lead=render.LEAD,
        entries=[
            VocabularyManifestEntry.model_construct(
                id=e.id,
                has_refs=e.has_refs,
                line=e.line,
                file_line=e.file_line,
                tokens=e.tokens,
                file_tokens=e.file_tokens,
            )
            for e in data.entries
        ],
        first={
            token: [
                VocabularyKey.model_construct(
                    rest=list(k.rest), code_only=k.code_only, entry=k.entry, alias=k.alias
                )
                for k in keys
            ]
            for token, keys in data.first.items()
        },
        paths={path: list(entries) for path, entries in data.paths.items()},
        complete=data.complete,
        lines_complete=data.lines_complete,
        paths_complete=data.paths_complete,
        prompt_tokens=section_tokens("task"),
    )


async def find_matches(v: CompiledVocabulary, text: str) -> list[Match]:
    """Every entry `text` names, read up to `MATCH_TEXT_CHARS`; a text longer than the
    plugins send is matched in a thread, so a pasted log costs the loop nothing. No
    limit: the section's meta counts the terms past the five a block serves, and a
    scan folds the whole text before its first lookup whatever its limit."""
    cut = match_text(text)
    if len(cut) > _MATCH_INLINE_CHARS:
        scan = await asyncio.to_thread(v.matcher.scan, cut)
    else:
        scan = v.matcher.scan(cut)
    return list(scan.found)


async def extraction_offer(
    snap: OntologySnapshot, *texts: str, verbs: bool = True
) -> ontology_offer.Offer:
    """What memory extraction offers an input of `texts` (`ontology_offer.offer`), types
    alone when `verbs` is false. An offer that reads the texts does so in a thread when
    they are longer together than the plugins send, as `find_matches` does, or when the
    terms it matches are as many as a compile builds in a thread, since a snapshot's first
    such offer folds every spelling into its matchers."""
    able = snap.offerable
    matched = len(able.types) + (len(able.verbs) if verbs else 0)
    if able.per_input(verbs=verbs) and (
        sum(map(len, texts)) > _MATCH_INLINE_CHARS or matched > _OFF_LOOP_ENTRIES
    ):
        return await asyncio.to_thread(ontology_offer.offer, snap, *texts, verbs=verbs)
    return ontology_offer.offer(snap, *texts, verbs=verbs)


@dataclass(frozen=True, slots=True)
class VocabularyPlan:
    """What a pack's vocabulary section serves, decided before the sections render."""

    compiled: CompiledVocabulary
    view: render.ReaderView
    mode: str
    matches: tuple[Match, ...]  # every entry the text names (task modes)
    # The prompt's block with nothing shadowed (task modes), which the section prints
    # less the entries a governed definition replaced.
    block: render.Block | None
    # key_text of the entries the block serves or the session holds whose line shows
    # this reader code refs: a governed definition of one of them is left out of the
    # memories (R3.8)
    shadow: frozenset[str]
    tokens: int  # the section budget
    stale_count: int  # admins only, else 0
    manifest: VocabularyManifest | None


async def plan(
    org: str,
    namespace: str,
    v: CompiledVocabulary,
    *,
    mode: str,
    text: str,
    seen: Iterable[str],
    tokens: int,
    manifest: bool,
) -> VocabularyPlan:
    """The section a pack of `mode` serves from `v` within `tokens`: at startup the index
    (and the manifest when asked), else the entries `text` names."""
    view = await reader_view(org, namespace, v)
    held = frozenset(seen)
    matches: list[Match] = []
    block = None
    wire = None
    if mode == "startup":
        if manifest:
            wire = await manifest_for(org, namespace, v, view)
    else:
        matches = await find_matches(v, text)
        block = render.prompt_block(v, matches, view, tokens=tokens, seen=held)
    with_refs = [
        e
        for i in (*(block.served if block else ()), *held)
        if (e := v.by_id.get(i)) and render.readable_refs(e, view)
    ]
    return VocabularyPlan(
        compiled=v,
        view=view,
        mode=mode,
        matches=tuple(matches),
        block=block,
        shadow=frozenset(k for e in with_refs for k in e.keys_text),
        tokens=tokens,
        stale_count=v.stale_count if view.admin else 0,
        manifest=wire,
    )
