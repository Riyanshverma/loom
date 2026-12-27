"""The catalogue an answer reads before it plans: the cards of the sources, registrations,
repository document sets and approved composite reads its namespaces hold, as
`knowledge.catalog` serves them to the answer's token. The cards decide whether the answer
runs in corpus mode (`corpus_of`), and a corpus answer's system block lists those of a
corpus type (`corpus.CORPUS_CARDS`) beside the namespace's guide (`guide`) and the facet
fields its sources declare (`facet_fields`), which also decide whether it may count by
facet. Its registration cards list the live operations the answer offers
(`context.live_offer`), and its composite cards the approved composite reads it offers
(`composite_parts.offered`). The reads are the answer's own and leave no receipt; a
catalogue read that fails leaves the answer outside corpus mode, and a facet read that
fails leaves it without facet counts, never in a wider one.

Each process keeps what it read for `_CONTEXT_TTL_S`, so answers asked together read the
catalogue, the guide and the facet fields once and send the same prompt prefix, and an
edit of any of them shows in answers within that time. A catalogue is kept per reader
(`read`), since the cards are what the answer's token may see, and the kept ones weigh
`_KEPT_BYTES` at most; a failed read, or one that left a part unread for a cause that
passes, is never kept."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.assistant.app.tools import Tools
from server.assistant.domain import corpus
from server.core.ch import query_tag
from server.core.error_summary import error_summary
from server.core.ttl_cache import TtlCache
from server.identity.app import namespace_guide
from server.knowledge.api.models_catalog import CATALOG_NAMESPACES_MAX
from server.knowledge.app import facet_reads

log = logging.getLogger(__name__)

# The optional card part an answer reads beside the base fields, with its items listed:
# the least request whose reply lists repository document sets beside the sources and
# each source's items, whose names, descriptions and newest dates a corpus answer's
# catalogue shows (`corpus_context.render_catalogue`). The request asks for no other
# part (`clocks`, `data_sets`); a reader of those adds them here.
_FIELDS: Final = ("items",)
# not a setting: a guard on a malformed reply, larger than any catalogue the op serves
_MAX_BYTES: Final = 2_000_000
# The coverage reason of a reply that left a part of a namespace unread and will again
# while the namespace stays as it is: a stats read cut at its bound. Every other reason
# passes (a part whose read failed, reach not verified, document sets not counted yet),
# so a read that names one serves its answer and is not kept.
_STEADY_REASONS: Final = frozenset({"hits"})
# How long a process keeps a catalogue, a guide or the facet fields it read.
# not a setting: an edit of any of them shows in answers within it
_CONTEXT_TTL_S: Final = 60.0
# The bytes of the replies the kept catalogues were read from, at most. Each reader keeps
# a copy of its own, so this bound, not the entry count, holds a large catalogue to a few
# copies; parsed, a reply takes a few times its bytes.
# not a setting: a guard on process memory, far above a typical catalogue
_KEPT_BYTES: Final = 16 << 20


@dataclass(frozen=True)
class CatalogueRead:
    """What the catalogue read returned: every card as served, of every type (`source`,
    `registration`, `repository_set`, `composite`), whether a reply was cut short
    (`more`), whether the read failed, in which case it holds no card, whether a reply
    left a part unread for a cause that passes (`partial`, `_partial`), and the bytes of
    the replies it was read from (`size`), which weigh it while it is kept."""

    cards: tuple[Mapping[str, Any], ...]
    more: bool
    failed: bool
    partial: bool
    size: int


# The catalogues read, by (org, namespaces, reader digest, mirrored); the guides read, by
# (org, namespace); the facet fields declared, by (org, namespaces).
_cards: TtlCache[tuple[str, tuple[str, ...], str, bool], CatalogueRead] = TtlCache(
    _CONTEXT_TTL_S,
    name="assistant.catalogue",
    maxsize=256,
    weigh=lambda read: read.size,
    maxweight=_KEPT_BYTES,
)
_guides: TtlCache[tuple[str, str], str] = TtlCache(
    _CONTEXT_TTL_S, name="assistant.guide", maxsize=256
)
_facets: TtlCache[tuple[str, tuple[str, ...]], tuple[str, ...]] = TtlCache(
    _CONTEXT_TTL_S, name="assistant.facets", maxsize=256
)


async def read(
    tools: Tools, namespaces: Sequence[str], *, reader_digest: str, mirrored: bool
) -> CatalogueRead:
    """The catalogue of `namespaces` as `_read` reads it, kept for `_CONTEXT_TTL_S` by the
    org, the namespaces, `reader_digest` (who the answer reads as) and `mirrored` (whether
    its token reads mirrored documents), so two readers, or one reader whose answers read
    other namespaces or another mirror admission, never share one. A failed or partial
    read is not kept, so an outage, or a count the catalogue has only started, hides
    cards no longer than it lasts."""
    key = (tools.org, tuple(namespaces), reader_digest, mirrored)
    if (kept := _cards.get(key)) is not None:
        return kept
    started = time.monotonic()
    got = await _read(tools, namespaces)
    if not (got.failed or got.partial):
        _cards.put(key, got, started=started)
    return got


async def _read(tools: Tools, namespaces: Sequence[str]) -> CatalogueRead:
    """The catalogue of `namespaces`, in set order, one `knowledge.catalog` request per
    1 + CATALOG_NAMESPACES_MAX names: the chunk's first name as `namespace` and the rest
    as `namespaces`. A failed request fails the whole read, so a catalogue missing a
    chunk never decides corpus mode."""
    step = 1 + CATALOG_NAMESPACES_MAX
    replies: list[dict[str, Any]] = []
    size = 0
    try:
        for start in range(0, len(namespaces), step):
            chunk = namespaces[start : start + step]
            body = {
                "org": tools.org,
                "namespace": chunk[0],
                "namespaces": list(chunk[1:]),
                "include_items": True,
                "fields": list(_FIELDS),
            }
            reply, n = await tools.read_op("knowledge.catalog", body, max_bytes=_MAX_BYTES)
            replies.append(reply)
            size += n
    except Exception as e:  # noqa: BLE001 — an unread catalogue runs the plan outside corpus mode, never a wider one
        log.info("assistant catalogue unread: %s", error_summary(e))
        return CatalogueRead((), more=False, failed=True, partial=False, size=0)
    cards = tuple(
        card
        for reply in replies
        for key in ("sources", "repository_sets")
        if isinstance(listed := reply.get(key), list)
        for card in listed
        if isinstance(card, dict)
    )
    more = any(r.get("truncated") is True for r in replies)
    partial = any(map(_partial, replies))
    return CatalogueRead(cards, more, failed=False, partial=partial, size=size)


def _partial(reply: Mapping[str, Any]) -> bool:
    """Whether `reply`'s coverage names a leg left partly or wholly unread for a reason
    that passes: any but `_STEADY_REASONS`."""
    coverage = reply.get("coverage")
    legs = coverage.get("legs") if isinstance(coverage, dict) else None
    return isinstance(legs, list) and any(
        isinstance(leg, dict)
        and leg.get("state") != "searched"
        and leg.get("reason") not in _STEADY_REASONS
        for leg in legs
    )


async def guide(org: str, namespace: str) -> str | None:
    """The namespace's guide as its readers read it ('' when it has none), kept for
    `_CONTEXT_TTL_S`; None when it could not be read, which is not kept."""
    if (kept := _guides.get((org, namespace))) is not None:
        return kept
    started = time.monotonic()
    with query_tag("assistant.guide.read"):
        try:
            text = (await namespace_guide.current_guide(org, namespace)).content
        except Exception as e:  # noqa: BLE001 — an unread guide leaves a line in the answer, never fails it
            log.info("assistant guide unread: %s", error_summary(e))
            return None
    _guides.put((org, namespace), text, started=started)
    return text


async def facet_fields(org: str, namespaces: Sequence[str]) -> tuple[str, ...] | None:
    """The facet fields the active sources of `namespaces` declare, by name, kept for
    `_CONTEXT_TTL_S`: rules an admin wrote, the same for every reader of the namespaces.
    None when they could not be read, which is not kept and leaves facet counting out of
    the answer."""
    key = (org, tuple(namespaces))
    if (kept := _facets.get(key)) is not None:
        return kept
    started = time.monotonic()
    with query_tag("assistant.facets.read"):
        try:
            fields = tuple(sorted(await facet_reads.declared(org, namespaces)))
        except Exception as e:  # noqa: BLE001 — unread facet fields leave the answer without facet counts, never fail it
            log.warning("assistant facet fields unread: %s", error_summary(e))
            return None
    _facets.put(key, fields, started=started)
    return fields


def corpus_of(catalogue: CatalogueRead) -> bool:
    """Whether the answer runs in corpus mode: its catalogue was read and holds a source
    card or a repository document set's (`corpus.CORPUS_CARDS`)."""
    return not catalogue.failed and any(
        card.get("type") in corpus.CORPUS_CARDS for card in catalogue.cards
    )


__all__ = ["CatalogueRead", "corpus_of", "facet_fields", "guide", "read"]
