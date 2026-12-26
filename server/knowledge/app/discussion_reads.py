"""What another plane reads of a meeting or chat document: its turn maps and the text of
the revision they index, the facts a decision mined from it shows, and where its words
were said.

The one app-layer wrapper of the turn-map store (`server.memory.app` and
`server.erasure.app` never import a knowledge store). No role is checked here: a caller
passes a namespace it has authorized.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from server.core import label_scope
from server.knowledge.app import copy_freshness, discussion_hits, document_state
from server.knowledge.domain import hidden_text, source_fields
from server.knowledge.domain.discussion import TurnMap, link_source_of
from server.knowledge.domain.sources import json_object
from server.knowledge.store import discussion_turns
from server.knowledge.store import documents as documents_repo
from server.memory.domain.lineage import item_time_of, item_type_of, origin_of, source_name_of


async def turn_maps(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> dict[tuple[str, int], TurnMap]:
    """The map of each `(source_uri, revision)` pair that has one, turns included, as the
    store answers it."""
    return await discussion_turns.turn_maps(org, namespace, pairs)


@dataclass(frozen=True, slots=True)
class ItemFacts:
    """A live meeting, chat or document as a decision mined from it shows it."""

    source_uri: str
    revision: int  # the live head's
    title: str
    topic: str  # the newest turn map's; '' without one
    item_time: datetime | None
    source_name: str  # the first `source:<name>` tag; '' without one
    source_link: str  # the document's own link, as knowledge.get serves it
    # The newest turn map's, while its source lets it be served
    # (`discussion_hits.links_allowed`); '' when off or absent.
    recording_link: str
    participant_emails: frozenset[str]  # lower-cased; for matching a caller, never served
    # The newest turn map's recording files: more than 1 for a meeting stopped and
    # started, 1 for one recording, 0 for chat, a Meet export or no map.
    recording_files: int


def _metadata(head: dict[str, Any]) -> dict[str, Any]:
    raw = head.get("metadata")
    return raw if isinstance(raw, dict) else json_object(str(raw or ""))


def _facts(uri: str, head: dict[str, Any], turn: dict[str, Any] | None) -> ItemFacts:
    metadata = _metadata(head)
    link, _date = source_fields.served(metadata.get(source_fields.LINK_KEY), None)
    turn = turn or {}
    return ItemFacts(
        source_uri=uri,
        revision=int(head.get("revision") or 0),
        title=str(head.get("title") or ""),
        topic=str(turn.get("topic") or ""),
        item_time=item_time_of(metadata),
        source_name=source_name_of(list(head.get("tags") or ())),
        source_link=link or "",
        recording_link=str(turn.get("recording_link") or ""),
        participant_emails=frozenset(str(e).lower() for e in turn.get("participant_emails") or ()),
        recording_files=int(turn.get("recording_files") or 0),
    )


async def item_facts(org: str, namespace: str, uris: Sequence[str]) -> dict[str, ItemFacts]:
    """The facts of each live document among `uris` (at most 1,000 a call); a uri with no
    live head, a copy the namespace's reads withhold, or a head the label condition leaves
    out, is absent. Two statements side by side: the newest turn maps' headers and the
    heads' labels; then, when a recording source's map holds a link, the reads of
    `discussion_hits.links_allowed`."""
    wanted = await copy_freshness.served(org, namespace, sorted(set(uris)))
    if not wanted:
        return {}
    turns, heads = await asyncio.gather(
        discussion_turns.item_rows(org, namespace, wanted),
        documents_repo.admitted_heads(org, namespace, wanted),
    )
    facts = {uri: _facts(uri, head, turns.get(uri)) for uri, head in heads.items()}
    gated = {
        uri: source
        for uri, f in facts.items()
        if f.recording_link
        and (source := link_source_of(namespace, _metadata(heads[uri]))) is not None
    }
    allowed = await discussion_hits.links_allowed(org, gated.values()) if gated else frozenset()
    for uri, source in gated.items():
        if source not in allowed:
            facts[uri] = replace(facts[uri], recording_link="")
    return facts


async def turn_texts(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> dict[tuple[str, int], str]:
    """The text of each live document whose head is at the given revision, keyed
    `(source_uri, revision)`: one `documents.get_many_by_uris` read. A document revised
    since, or gone, is absent: the char ranges of a turn map belong to the text of its own
    revision. So is a copy the namespace's reads withhold, a head the label condition leaves
    out, and a text a read serves with a hidden passage left out, whose ranges the map's no
    longer index."""
    # served: hidden_text.served
    wanted = set(pairs)
    uris = await copy_freshness.served(org, namespace, sorted({u for u, _ in wanted}))
    if not uris:
        return {}
    heads = await documents_repo.get_many_by_uris(org, namespace, uris)
    return {
        (h.source_uri, h.revision): h.content
        for h in await label_scope.kept_rows(org, namespace, heads)
        if (h.source_uri, h.revision) in wanted
        and hidden_text.served(h.content, h.hidden_json, h.hidden_visible).text == h.content
    }


async def document_origins(
    org: str, namespace: str, uris: Sequence[str], *, widened: bool
) -> dict[str, tuple[str, str, datetime | None]]:
    """uri -> (origin, item type, item time) of every head among `uris`, a deleted one
    included: the read the lineage worker's edge backfill makes, so a decision reads the
    same origin before and after its edge is written (`origin_of`, with `widened` as the
    edge writers read it)."""
    heads = await document_state.head_facts(org, namespace, uris)
    return {
        uri: (
            origin_of(h.metadata, widened=widened),
            item_type_of(h.metadata),
            item_time_of(h.metadata),
        )
        for uri, h in heads.items()
    }


__all__ = ["ItemFacts", "document_origins", "item_facts", "turn_maps", "turn_texts"]
