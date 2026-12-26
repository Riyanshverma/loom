"""Knowledge client. Surface: add / search / upsert / get / get_pages / list / grep /
delete + bulk_add / bulk_delete (batch ops) + dedup_list / dedup_resolve (admin) +
upload / ingest / ingest_status / ingest_cancel / wait_for_ingest / ingest_file
(a file's bytes, extracted by the server's extractor service)."""

from __future__ import annotations

import asyncio
import builtins
import hashlib
import time
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from loom._not_applied import DOWNLOAD_ROUTE
from loom.errors import LoomError
from loom.ops import (
    CodeLink,
    DecisionChangeOut,
    DerivedFromOut,
    PartOut,
    TextOwner,
    UseGuidance,
)

if TYPE_CHECKING:
    from loom.agent import Agent


@dataclass(frozen=True)
class SearchHit:
    source_uri: str
    chunk_idx: int
    content: str
    tags: list[str]
    distance: float
    similarity: float
    # The namespace the chunk came from (a namespace_scope="all_mine" fan-out, or a
    # collection's search with the collections inside it, reads many) and its heading
    # breadcrumb; empty for unstructured text.
    namespace: str = ""
    section_path: tuple[str, ...] = ()
    section: str = ""
    # The section is noise: unanswered questions alone, or dated notes with no decision.
    noise: bool = False
    # The document's title ('' for none), the https link to it at its source and when
    # that source last changed, ISO 8601 in UTC; None when the document has none.
    title: str = ""
    source_link: str | None = None
    source_modified_at: str | None = None
    # The worst state of the code the hit's section describes, as on memory hits: `fresh`,
    # `moved`, `changed`, `unresolved`, `missing`, or `unknown` when Loom could not check
    # its repository or read its marks; '' when the section tracks no code.
    code_state: str = ""
    # The newest commit that changed or removed the code when `code_state` is `changed`,
    # `unresolved` or `missing` (for code that changes again while marked, the newest that
    # changed its file), and the commit its worst anchor was anchored at; '' otherwise.
    code_changed_since: str = ""
    code_rev: str = ""
    # The section's anchors whose code is now at another path or name.
    code_moved: list[CodeLink] = field(default_factory=list)
    # Every anchor of the section that left fresh: state, change kind, commits, new place.
    stale_anchors: list[PartOut] = field(default_factory=list)
    # What changed, where to fix the text and what to check; '' when nothing does.
    stale_note: str = ""
    # Where the document's text is changed; None when the server named no place.
    text_owner: TextOwner | None = None
    # What to do before relying on the hit; None when the server sent no guidance.
    use_guidance: UseGuidance | None = None
    # Why the original file hid the chunk's text: `hidden_slide` or `hidden_sheet` on any
    # hit, any other reason only with include_hidden; '' for none.
    hidden: str = ""
    # The documents this page was built from that changed since (`revised`, `deleted`,
    # `gone`, or `returned` to the text used), each as its reader may know of it.
    derived_from_changes: list[DerivedFromOut] = field(default_factory=list)
    # The live document that replaces this one, as you may know of it ({"readable",
    # "namespace", "source_uri", "title"}): read that one instead. None when none does.
    replaced_by: dict[str, Any] | None = None
    # The decisions this document rests on that changed since it was written or confirmed
    # ({"key", "kind", "successor", "readable"}); key, kind and successor '' for a
    # decision you cannot read.
    decision_changes: list[DecisionChangeOut] = field(default_factory=list)
    # Who said the cited text and when, for a chunk of a meeting or chat: its kind,
    # title, item time, time precision, the cited turns (speaker, offset, UTC time, link,
    # char range in `content`), `speakers` and `offset_text`. None for any other document.
    discussion: dict[str, Any] | None = None
    # The document revision the chunk was written as; 0 when the server names none.
    revision: int = 0
    # True when `snippet_chars` cut `content` to a part of the passage.
    snippet_truncated: bool = False
    # Where `content` sits in the text `get` serves of the document (`char_start`,
    # `char_end`, `line_start`, `line_end`); None when the chunk records no place.
    text_range: dict[str, Any] | None = None
    # The read that opens more of the hit (`op`, `arguments`): on a cut hit, the
    # `knowledge.get` of the whole passage; None when the server sent none.
    next: dict[str, Any] | None = None
    # Who the namespace that stores the chunk declares may read it: `public`, `internal`,
    # `members`, `personal`, `restricted:<namespace>`, `item_access` or `labelled`, and
    # under an audience the audience it was served for; `unknown` when the server could
    # not read it or does not label hits. `loom.audience.within` says whether an audience
    # may see the hit.
    audience_label: str = "unknown"
    # True when a program wrote a passage the hit cites; False when none did, or none is
    # known.
    machine_authored: bool = False
    # How the writer came by the text: `asserted`, `derived`, `external` or `imported`,
    # which a document that stores no class also names.
    source_class: str = ""


@dataclass(frozen=True)
class SearchPage:
    """One answer of `knowledge.search`: its hits, and for a search ordered by date the
    cursor that reads the next page (None when no document follows).

    - `live`: what the request's `live_sources` returned (`results`, `sources`,
      `reason`); None when it named none.
    - `coverage`: what the answer covers, on every search: the documents leg and its
      state, each source read with its sync state, the copies left out for their state
      or a stale access list (`withheld`), `complete`, and a `summary` sentence to read
      before saying nothing exists. The `summary` view (the default) stays within 1,000
      characters; `coverage="full"` lists every source and namespace. An answer to
      `known_as_of` carries the past-time block instead; send `known_as_of` with
      `order="relevance"`: the server refuses it with an order by date.
    - `vector_methods`, `lexical_methods`: what ranked each leg.
    - `code_note`: what the hits' code states compare; '' when no hit names code.
    - `degraded`: what the read fell back on or left out.
    - `raw`: the answer as the server sent it, for every other field (`reranked_by`,
      `embedding_model`, `namespaces_skipped`, `stale_dropped`, `vector_index_skipped`,
      `tie_shortlisted_legs`, `ignored_args`). `raw["results"][i]` is the wire hit that
      `hits[i]` was built from, with its `score` and `synced_from`. Not compared and
      not printed."""

    hits: list[SearchHit]
    next_cursor: str | None = None
    live: dict[str, Any] | None = None
    coverage: dict[str, Any] | None = None
    vector_methods: tuple[str, ...] = ()
    lexical_methods: tuple[str, ...] = ()
    degraded: tuple[str, ...] = ()
    code_note: str = ""
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


def _hit(payload: dict[str, Any]) -> SearchHit:
    return SearchHit(
        source_uri=payload["source_uri"],
        chunk_idx=int(payload["chunk_idx"]),
        content=payload["content"],
        tags=list(payload["tags"]),
        distance=float(payload["distance"]),
        similarity=float(payload["similarity"]),
        namespace=str(payload.get("namespace") or ""),
        section_path=tuple(str(x) for x in (payload.get("section_path") or ())),
        section=str(payload.get("section") or ""),
        noise=bool(payload.get("noise")),
        title=str(payload.get("title") or ""),
        source_link=payload.get("source_link") or None,
        source_modified_at=payload.get("source_modified_at") or None,
        code_state=str(payload.get("code_state") or ""),
        code_changed_since=str(payload.get("code_changed_since") or ""),
        code_rev=str(payload.get("code_rev") or ""),
        code_moved=list(payload.get("code_moved") or ()),
        stale_anchors=list(payload.get("stale_anchors") or ()),
        stale_note=str(payload.get("stale_note") or ""),
        text_owner=payload.get("text_owner") or None,
        use_guidance=payload.get("use_guidance") or None,
        hidden=str(payload.get("hidden") or ""),
        derived_from_changes=list(payload.get("derived_from_changes") or []),
        replaced_by=payload.get("replaced_by") or None,
        decision_changes=list(payload.get("decision_changes") or []),
        discussion=payload.get("discussion") or None,
        revision=int(payload.get("revision") or 0),
        snippet_truncated=bool(payload.get("snippet_truncated")),
        text_range=payload.get("text_range") or None,
        next=payload.get("next") or None,
        audience_label=str(payload.get("audience_label") or "unknown"),
        machine_authored=bool(payload.get("machine_authored")),
        source_class=str(payload.get("source_class") or ""),
    )


def _typed_hits_only(extra: Mapping[str, Any]) -> None:
    """Raise ValueError, before anything is sent, when `extra` asks the server to shape
    the hits into a form `SearchHit` cannot hold: a projection (`fields`), which leaves out
    the fields it requires, or a table (a `format` other than `objects`), which sends no
    `results`."""
    shaping = {
        "fields": bool(extra.get("fields")),
        "format": extra.get("format") not in (None, "objects"),
    }
    asked = [name for name, shapes in shaping.items() if shapes]
    if asked:
        raise ValueError(
            f"{' and '.join(asked)} shape the hits into a form SearchHit cannot hold; "
            'send them with agent.call("knowledge.search", ...)'
        )


# The states a knowledge.ingest job ends in; any other is still running.
INGEST_DONE = frozenset({"ready", "partial", "failed", "cancelled"})

# The formats the server transcribes rather than extracts.
MEDIA_FORMATS = ("audio", "video")
# The default wait of `wait_for_ingest`, and of `ingest_file` for a document.
DOCUMENT_WAIT_S = 600.0
# The media length a wait is sized for when knowledge.formats names none.
MEDIA_WAIT_FALLBACK_S = 7_200.0


# The name of a transcript upload in Loom's JSON form, whose file carries its own title.
_TRANSCRIPT_JSON = ".transcript.json"


def _default_title(name: str) -> str:
    """The title `ingest_file` gives a file when its caller gives none: its name less the
    extension; '' for a `.transcript.json` file, which the server titles by the file's
    own `title`, else by its name."""
    return "" if name.casefold().endswith(_TRANSCRIPT_JSON) else Path(name).stem


def _source_fields(source_link: str | None, source_modified_at: str | None) -> dict[str, str]:
    """The source link and source date of a write, each sent only when given."""
    given = {"source_link": source_link, "source_modified_at": source_modified_at}
    return {name: value for name, value in given.items() if value}


def _description(description: str | None) -> dict[str, str]:
    """The `description` of a write, sent only when given; a document written without
    one has none."""
    return {} if description is None else {"description": description}


def _guard(expected_revision: int | None) -> dict[str, int]:
    """The `expected_revision` of a write, sent only when given, so an unguarded write
    carries no field a server a release behind would name in `ignored_args`."""
    return {} if expected_revision is None else {"expected_revision": expected_revision}


def _links(derived_from: list[dict[str, Any]] | None, replaces: list[str] | None) -> dict[str, Any]:
    """The `derived_from` and `replaces` of a write, each sent only when given: omitted
    keeps the stored list, `[]` ends every link it declared."""
    given = {"derived_from": derived_from, "replaces": replaces}
    return {name: list(value) for name, value in given.items() if value is not None}


def _label_fields(labels: list[str] | None, derived_from_run: str) -> dict[str, Any]:
    """The `labels` and `derived_from_run` of a write, each sent only when given: `[]`
    declares content from outside Loom."""
    out: dict[str, Any] = {} if labels is None else {"labels": list(labels)}
    return out | ({"derived_from_run": derived_from_run} if derived_from_run else {})


def _draft_fields(change_note: str | None, expected_draft_sha256: str | None) -> dict[str, str]:
    """The `change_note` and `expected_draft_sha256` of a text write, each sent only when
    given, so a write without them carries no field a server a release behind would name
    in `ignored_args`."""
    given = {"change_note": change_note, "expected_draft_sha256": expected_draft_sha256}
    return {name: value for name, value in given.items() if value is not None}


# What the server answers `chars` sent with `lines`; the client refuses the pair first.
CHARS_WITH_LINES = "send chars or lines, not both"
# A span of characters: (start, end) or {"start": ..., "end": ...}, end exclusive, None to
# the end of the text. A mapping is sent as given, so the server refuses a key it does not
# know by name rather than read to the end.
CharSpan = tuple[int, int | None] | Mapping[str, int | None]
# How a read places the text bots or agents wrote: after the rest, where it ranks, or not.
MachineAuthored = Literal["demote", "include", "exclude"]


def _span(
    chars: CharSpan | None, lines: tuple[int, int] | None, reply_chars: int | None
) -> dict[str, Any]:
    """The `chars`, `lines` and `reply_chars` fields of a `knowledge.get` body, each sent
    only when set. Raises ValueError for `chars` with `lines`."""
    body: dict[str, Any] = {}
    if chars is not None and lines is not None:
        raise ValueError(CHARS_WITH_LINES)
    if chars is not None:
        body["chars"] = (
            dict(chars) if isinstance(chars, Mapping) else {"start": chars[0], "end": chars[1]}
        )
    if lines is not None:
        body["lines"] = {"start": lines[0], "end": lines[1]}
    if reply_chars is not None:
        body["reply_chars"] = reply_chars
    return body


# What the last page of a read says of the pages as a whole, how the read ended, and the
# span it ends at.
_LAST_PAGE_FIELDS = ("complete", "evidence", "truncated", "cut", "set_changed", "range")
# What an answer says of how it was served, which a caller reads on standard error.
_NOTE_FIELDS = ("degraded", "ignored_args")


def _join_pages(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """One answer of a document read a page at a time (`pages`, in order): the first
    page's, as an item of a read of several is served, its `content` every page's joined
    with nothing between, its `range` from the first page's start to the last page's end
    (none when the last page names none: its text was cut), and the passages and controls
    of every page, each passage at its offset in the joined `content`. As a read of the
    whole document serves them, `hidden_passages` is left out when the pages leave it out
    (`fields`), and `bidi_controls` when it is 0. The last page says whether the pages
    cover the whole text (`complete`) and how the read ended (`truncated`, `cut`);
    `set_changed` is true when any page read another version of the text than the
    first, and `machine_authored`, in the answer and its `_meta` label, when a program
    wrote text any page serves. The first page's `fresh` or `fresh_unavailable` stands: a
    later page does not read the source again."""
    if len(pages) == 1:
        return pages[0]
    contents = [str(page.get("content") or "") for page in pages]
    passages: list[dict[str, Any]] = []
    at = 0
    for page, content in zip(pages, contents, strict=True):
        for p in page.get("hidden_passages") or []:
            passages.append({**p, "start": p["start"] + at, "end": p["end"] + at})
        at += len(content)
    first, last = pages[0], pages[-1]
    joined = {
        **first,
        **{key: last.get(key) for key in _LAST_PAGE_FIELDS if key in first or key in last},
        "content": "".join(contents),
    }
    if "hidden_passages" in first:
        joined["hidden_passages"] = passages
    controls = sum(int(page.get("bidi_controls") or 0) for page in pages)
    if controls:
        joined["bidi_controls"] = controls
    if any(page.get("set_changed") for page in pages):
        joined["set_changed"] = True
    if any(page.get("machine_authored") for page in pages):
        joined["machine_authored"] = True
        if meta := first.get("_meta"):
            joined["_meta"] = {**meta, "ifc": {**meta["ifc"], "machine_authored": True}}
    start, end = first.get("range"), last.get("range")
    if start and end:
        joined["range"] = {
            **end,
            **{k: start[k] for k in ("char_start", "line_start") if k in start},
        }
    return joined


def _notes_of(answers: list[dict[str, Any]]) -> dict[str, Any]:
    """The notes of every one of `answers`, as one answer holds them: each `degraded`
    entry and `ignored_args` name once, in the order met, with each name's guess
    (`did_you_mean`)."""
    notes: dict[str, Any] = {}
    for key in _NOTE_FIELDS:
        entries = dict.fromkeys(entry for answer in answers for entry in answer.get(key) or ())
        if entries:
            notes[key] = list(entries)
    guesses = {k: v for answer in answers for k, v in (answer.get("did_you_mean") or {}).items()}
    if guesses:
        notes["did_you_mean"] = guesses
    return notes


def _decisions(decisions: list[str] | None) -> dict[str, list[str]]:
    """The `decisions` of a text write, sent only when it names a key, so a write without
    them carries no field a server a release behind would name in `ignored_args`: `[]`
    adds nothing."""
    return {"decisions": list(decisions)} if decisions else {}


def _date_range(since: datetime | str | None, until: datetime | str | None) -> dict[str, str]:
    """The `since` and `until` of a search or a list, each sent only when given: a
    datetime as its ISO 8601 text, a text as it is."""
    given = {"since": since, "until": until}
    return {
        name: at.isoformat() if isinstance(at, datetime) else at
        for name, at in given.items()
        if at is not None
    }


class KnowledgeClient:
    def __init__(self, agent: Agent) -> None:
        self._agent = agent

    def _scope(self) -> dict[str, Any]:
        return {"org": self._agent.org, "namespace": self._agent.namespace}

    def _file_scope(self) -> dict[str, Any]:
        """The scope of an upload or a download, which run outside the op routes
        and so get no identity filled in by the server: both must be named."""
        if not self._agent.org or not self._agent.namespace:
            raise ValueError(
                "knowledge.upload and knowledge.download need the Agent's org and "
                "namespace: build it with Agent(org=..., namespace=..., agent=...)"
            )
        return self._scope()

    async def add(
        self,
        content: str,
        *,
        source_uri: str,
        title: str = "",
        description: str | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        source_link: str | None = None,
        source_modified_at: str | None = None,
        expected_revision: int | None = None,
        derived_from: list[dict[str, Any]] | None = None,
        replaces: list[str] | None = None,
        change_note: str | None = None,
        expected_draft_sha256: str | None = None,
        decisions: list[str] | None = None,
    ) -> dict[str, Any]:
        """Add a document. `description` is stored with the title in each chunk's
        context; `source_link` is an https link to where it came from;
        `source_modified_at` is when its source last changed, ISO 8601 with an offset.
        `expected_revision=0` stores only when no document is live at `source_uri`.
        `derived_from` names the documents it was built from, each
        `{"source_uri", "revision"}` (and `"namespace"` for another namespace's), and
        `replaces` the documents it replaces, and `decisions` the decisions it rests
        on, as `upsert` takes them.
        `change_note` says what the write changes and why (up to 500 characters), kept
        on the revision or the draft.

        The answer's `outcome` says what the call did: `published`, or with
        `expected_revision`, `unchanged` (the live document already holds this write)
        or `conflict` (another revision is live; nothing was stored, `current` names
        it). Under Agent drafts an agent's write over a live document answers `draft`:
        held for a person, with its `draft_id` and `content_sha256`, which the
        author's next write sends as `expected_draft_sha256`. Raises
        `OlderReplicaError` when the server that answered did not check
        `expected_revision`, and stored the write anyway."""
        payload: dict[str, Any] = self._scope()
        payload.update(
            {
                "content": content,
                "source_uri": source_uri,
                "title": title,
                "tags": tags or [],
                "metadata": metadata or {},
            }
        )
        payload.update(_description(description))
        payload.update(_source_fields(source_link, source_modified_at))
        payload.update(_guard(expected_revision))
        payload.update(_links(derived_from, replaces))
        payload.update(_draft_fields(change_note, expected_draft_sha256))
        payload.update(_decisions(decisions))
        return await self._agent.transport.post("/v1/knowledge.add", payload)

    async def dedup_list(
        self,
        *,
        limit: int = 50,
        include_chunk_clusters: bool = False,
    ) -> dict[str, Any]:
        """List cross-URI doc duplicate clusters in this namespace
        (ADMIN). Set include_chunk_clusters=True
        for the higher-cardinality chunk-overlap surface."""
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "limit": limit,
            "include_chunk_clusters": include_chunk_clusters,
        }
        return await self._agent.transport.post("/v1/knowledge.dedup_list", payload)

    async def dedup_resolve(
        self,
        canonical_uri: str,
        duplicate_uri: str,
        *,
        decision: str,
        confirm_duplicate_uri: str,
    ) -> dict[str, Any]:
        """Soft-supersede one side of a doc duplicate pair (ADMIN).
        `keep_canonical` supersedes the duplicate URI; `swap`
        supersedes the canonical. `confirm_duplicate_uri` defense."""
        payload: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "canonical_uri": canonical_uri,
            "duplicate_uri": duplicate_uri,
            "decision": decision,
            "confirm_duplicate_uri": confirm_duplicate_uri,
        }
        return await self._agent.transport.post("/v1/knowledge.dedup_resolve", payload)

    async def upsert(
        self,
        content: str,
        *,
        source_uri: str,
        title: str = "",
        description: str | None = None,
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        source_link: str | None = None,
        source_modified_at: str | None = None,
        expected_revision: int | None = None,
        derived_from: list[dict[str, Any]] | None = None,
        replaces: list[str] | None = None,
        change_note: str | None = None,
        expected_draft_sha256: str | None = None,
        decisions: list[str] | None = None,
        labels: list[str] | None = None,
        derived_from_run: str = "",
    ) -> dict[str, Any]:
        """Insert (or replace) content for a source_uri. Prior chunks are
        soft-superseded; search returns the latest content by default. The title,
        description, tags, metadata, `source_link` and `source_modified_at` are replaced
        whole: an upsert that omits the description, the link or the date stores a
        document with none.

        `derived_from` names up to `knowledge_derived_from_max` documents (50 by
        default) this text was built from, each `{"source_uri", "revision"}` (and
        `"namespace"` for another namespace's): the page is marked when one of them
        changes or is deleted. Omitted keeps the stored list; `[]` ends every link. Sent
        with the text the document already holds, it still applies: naming a source's
        live revision clears its mark. Without `expected_revision`, such a rebuild that
        another write overtook fails with 409; send it again.

        `replaces` names up to `knowledge_replaces_max` documents (10 by default) this
        one replaces: a source_uri in this namespace, or
        `knowledge:<namespace>/<source_uri>` in another you can write. Their open marks
        close, and search and `get` point their readers here. Omitted keeps the stored
        list; `[]` ends every link it declared. To rename a document, write it at the
        new address with `replaces=[old]`, then delete the old one.

        `decisions` names up to 20 decisions this document rests on
        (`decision:<16 hex>` in this namespace, `<namespace>/decision:<16 hex>` or
        `memory:<namespace>/decision:<16 hex>`, each optionally followed by a `#`
        comment), merged into the `decisions:` list of its frontmatter: each key once,
        comments kept. It only adds keys; remove one by editing the text. A key that
        cannot be linked is stored and named in the answer's `decision_warnings`.

        `expected_revision` stores only over that live revision: the `revision` your
        `get` returned (0 creates only), sent with the `title`, `description`, `tags`
        and `metadata` it answered to keep them. `outcome` is as `add` answers it: on
        `conflict` nothing was stored, so read the document again and redo the edit
        on it; on `draft` the edit waits for a person, and the next one sends the
        answer's `content_sha256` as `expected_draft_sha256`. `change_note` is as `add`
        takes it. Raises `OlderReplicaError` when the server that answered did not
        check `expected_revision`.

        `labels` names the namespaces the text came from beyond what the run read,
        `[]` for content from outside Loom; `derived_from_run` names a run whose reads
        it derives from. A bot's upsert that read nothing and sends neither, nor
        `derived_from`, is refused 422 `derivation_required`. A server a release
        behind ignores them and the SDK raises `NotAppliedError`."""
        payload: dict[str, Any] = self._scope()
        payload.update(
            {
                "content": content,
                "source_uri": source_uri,
                "title": title,
                "tags": tags or [],
                "metadata": metadata or {},
            }
        )
        payload.update(_description(description))
        payload.update(_source_fields(source_link, source_modified_at))
        payload.update(_guard(expected_revision))
        payload.update(_links(derived_from, replaces))
        payload.update(_draft_fields(change_note, expected_draft_sha256))
        payload.update(_decisions(decisions))
        payload.update(_label_fields(labels, derived_from_run))
        return await self._agent.transport.post("/v1/knowledge.upsert", payload)

    async def bulk_delete(
        self,
        source_uris: list[str],
    ) -> dict[str, Any]:
        """Soft-delete many documents in one call.

        Returns {"deleted": [{source_uri, chunks_tombstoned}, ...],
                 "total_chunks_tombstoned": N}.
        Idempotent — re-running on already-deleted source_uris returns 0s."""
        payload = self._scope()
        payload["source_uris"] = list(source_uris)
        return await self._agent.transport.post(
            "/v1/knowledge.bulk_delete",
            payload,
        )

    async def bulk_add(
        self,
        entries: list[dict[str, Any]],
        *,
        replace: bool = False,
        source_class: str | None = None,
    ) -> dict[str, Any]:
        """Batched ingestion. Each entry is a dict with at least
        `content` and `source_uri`. Optional: `title`, `tags`, `metadata`,
        `source_link`, `source_modified_at`, `expected_revision`, and `derived_from` and
        `replaces` as `upsert` takes them.
        `replace=True` reloads a corpus: each entry replaces the document at its
        `source_uri`, and one its live document already matches is skipped.
        `source_class` declares content that is not the writer's own (`derived`,
        `external` or `imported`). An entry's `expected_revision` stores it only over
        that live revision, and its `derived_from` names the documents it was built
        from, as `upsert` takes each.
        Returns {"written": [{source_uri, doc_id, chunks_created}, ...],
        "unchanged": [source_uri, ...], "outcomes": [...], "sources_linked": N}: one
        outcome per entry, in input order (`published`, `unchanged`, `conflict` or
        `refused`), and how many documents the `derived_from` lists of the entries
        written or rebuilt name. A result whose `ignored_args` names `replace` came from
        a server that added the entries without replacing. Raises `OlderReplicaError`
        when an entry sent `expected_revision` and the answer has no `outcomes`: the
        server dropped the guard. Raises `NotAppliedError` when an entry sent
        `derived_from` and the answer has no `sources_linked`: the server stored the
        entries without their sources."""
        payload = self._scope()
        payload["entries"] = entries
        if replace:
            payload["replace"] = True
        if source_class is not None:
            payload["source_class"] = source_class
        return await self._agent.transport.post(
            "/v1/knowledge.bulk_add",
            payload,
        )

    async def get(
        self,
        source_uri: str,
        *,
        include_superseded: bool = False,
        lines: tuple[int, int] | None = None,
        chars: CharSpan | None = None,
        reply_chars: int | None = None,
        known_as_of: datetime | str | None = None,
        revision: int | None = None,
        include_hidden: bool = False,
        include_turns: bool = False,
        turns_cursor: str | None = None,
        draft: Literal["mine"] | None = None,
        draft_id: str | None = None,
        machine_authored: MachineAuthored = "demote",
        fields: list[str] | None = None,
        fresh: bool = False,
        links: Mapping[str, Any] | None = None,
        explain: Literal["facets"] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch a single document by source_uri. Returns None when missing, unless a
        live document replaces the address (a rename) or you hold an open draft there (a
        new document held for review): then the answer, with `found: False` and
        `replaced_by` naming that document as you may know of it, or `your_draft`.

        `lines=(start, end)` returns only those lines of the text (from 1, both
        included) in `content`; `chars=(start, end)` (or `{"start", "end"}`) only those
        characters (from 0, `end` exclusive, `None` to the end), and not with `lines`
        (ValueError). Every found answer says how many characters and lines the text
        holds (`body_total`, `line_count`), the span `content` holds (`range`) and
        whether the read covers the whole text (`complete`); `revision` and
        `content_sha256` stay the whole document's. Raises `NotAppliedError` when the
        server that answered does not know `lines` or `chars`.

        `reply_chars` bounds the answer in characters: a text past it is served one
        page at a time, the answer's `cut.next` naming the call that reads on, which
        `get_pages` follows. Without it an answer over HTTP holds the whole span.

        `known_as_of` (a datetime with a zone, or ISO 8601 text with an offset) reads
        the document as it was recorded at that instant, and `revision` at that
        published revision. With either one an answer is returned, never None:
        `as_recorded` says whether it is the text as recorded (`exact`) or an earlier
        ingestion's `passages` (`identified`), and `history_coverage` what the read
        covers. `lines` and `chars` serve that span of an exact answer; the server
        refuses them on passages (`PAST_TIME_UNSUPPORTED`). Under `reply_chars` either
        answer is served a page at a time, the answer's `cut.next` naming the call that
        reads on at the same time. The server refuses the two together, and either one
        with `include_superseded`.

        `include_hidden` also returns the passages the original file hid (a person's
        token over HTTP only; anyone else gets a 403).

        A meeting or chat document answers `discussion`: its kind, item time, time
        precision and participants. `include_turns=True` adds a page of at most 200 turns to
        `discussion.turns` with `discussion.next_turns_cursor`; pass it back as
        `turns_cursor`. The server refuses `include_turns` or `turns_cursor` with
        `known_as_of` or `revision` (`PAST_TIME_UNSUPPORTED`: turns are read as the
        document is now) and with `lines` (turn ranges count the whole text), and
        `turns_cursor` without `include_turns`. Raises `NotAppliedError` when the server
        that answered does not know `include_turns`.

        `draft="mine"` also returns your open draft of the document with its text, in the
        answer's `draft`. `draft_id` (36 characters, from the answer's `your_draft` or
        `drafts`, or from `list`) returns that draft with its text to a writer of the
        namespace or its author; an id that names no draft you may read answers
        `draft: None`. A draft of a deleted or a new document comes in an answer with
        `found: False`. A read with `known_as_of` or `revision` serves no draft. Raises
        `NotAppliedError` when the server that answered knows neither field.

        `machine_authored="exclude"` leaves out the text bots or agents wrote: a meeting's
        or chat's turns they wrote, or the whole text of a document one of them wrote,
        counted in `machine_omitted`; `demote` (the default) and `include` serve the whole
        text. Raises `NotAppliedError` when the server that answered does not know
        `machine_authored`.

        `fields` keeps only those answer fields, beside `found`, `source_uri`,
        `namespace`, `source_class`, the fields that say which answer it is
        (`replaced_by`, `your_draft`, `draft`, and with `known_as_of` or `revision`
        `as_recorded`, `since` and `history_coverage`), so a rename or a draft is still
        told from a miss, and the fields that say which span the answer holds and how it
        continues (`range`, `complete`, `evidence`, `body_total`, `truncated`, `cut`,
        `set_changed`), and with `links` its `graph`. An unknown name is refused
        (`ValidationError`, reason `unknown_field`); without `content` the answer covers
        the whole span. A server a release behind names `fields` in `ignored_args` and
        answers every field.

        `fresh=True` also reads the document from its source now, through the source's
        own credential: the answer's `fresh` holds what the source holds now (`read_at`,
        `changed`, `state`, `revision`, `title`, `permalink`; never its text), or
        `fresh_unavailable` says why it was not read (`no_binding` for a document no
        source sync wrote, `rate_limited`, ...); the stored copy is served either way, and
        nothing the source returns is stored. A page's `cut.next` does not read the
        source again. A mirrored copy you can no longer open at its source answers as a
        missing document. On an `entity:<kind>/<key>` address, `fresh=True` runs the
        live operation the entity's kind binds, under your own access, and `fresh.rows`
        holds the rows it read (`rows_cut` when some were left out); `no_binding` there
        means the kind binds none, or its source or operation is gone or refuses the key.
        The server refuses `fresh` with `known_as_of` or `revision`. Raises
        `NotAppliedError` when the server that answered does not know `fresh`.

        `links` also returns the document's links in the answer's `graph`: the linked
        items as `nodes` and each link once as an `edge`, strong links unless
        `{"authority": "all"}`. It takes `relations` (1 to 16 names), `direction`
        (`out`, `in` or `both`), `depth` (hops to walk; past the server's
        `knowledge_links_traverse_max_hops` it walks that many and names it in
        `applied`), `limit` (links per node at most; unset serves every link up to the
        node cap), `as_of` (the links as they stood then) and the `cursor` of a cut's
        `next`. A node with more links than the server walks through is listed with
        `hub: True` and a `cut.next` that walks on from it; a graph cut at the node cap
        or the reply budget names the `next` that serves the rest. A read with
        `known_as_of` or `revision`, a catalogue card's, or a server that does not know
        `links` raises `NotAppliedError`.

        `facets` holds the typed values the document's source profile reads, by field.
        `explain="facets"` also answers where each value came from, in `facet_explain`:
        its rule, input, and, for a value read from the revision served, its span and an
        excerpt of the text there. A read with `known_as_of` or `revision`, or a server
        that does not know `explain`, raises `NotAppliedError`."""
        payload = self._scope()
        payload["source_uri"] = source_uri
        payload["include_superseded"] = include_superseded
        payload.update(_span(chars, lines, reply_chars))
        if fields is not None:
            payload["fields"] = list(fields)
        if fresh:
            payload["fresh"] = True
        if links is not None:
            payload["links"] = dict(links)
        if explain is not None:
            payload["explain"] = explain
        if known_as_of is not None:
            payload["known_as_of"] = (
                known_as_of.isoformat() if isinstance(known_as_of, datetime) else known_as_of
            )
        if revision is not None:
            payload["revision"] = revision
        if include_hidden:
            payload["include_hidden"] = True
        if include_turns:
            payload["include_turns"] = True
        if turns_cursor is not None:
            payload["turns_cursor"] = turns_cursor
        if draft is not None:
            payload["draft"] = draft
        if draft_id is not None:
            payload["draft_id"] = draft_id
        if machine_authored != "demote":
            payload["machine_authored"] = machine_authored
        result = await self._agent.transport.post("/v1/knowledge.get", payload)
        at_a_time = known_as_of is not None or revision is not None
        drafting = (result.get("your_draft") or {}).get("state") == "open"
        answers = at_a_time or result.get("replaced_by") or result.get("draft") or drafting
        if not result.get("found") and not answers:
            return None
        return result

    async def get_pages(
        self,
        source_uri: str,
        *,
        chars: CharSpan | None = None,
        lines: tuple[int, int] | None = None,
        reply_chars: int | None = None,
        include_hidden: bool = False,
        include_superseded: bool = False,
        fields: list[str] | None = None,
        fresh: bool = False,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Every page of a read of the document, in order: the first answer as `get`
        answers it with these fields (one with `found: False` too), then the answer of
        each page's `cut.next`, posted as given, until a page names none. The pages'
        `content` joins, with nothing between, to the `content` of one read with no
        budget, and the last page says whether the read covered the whole text
        (`complete`).

        `reply_chars` is the size of each page; without it the server serves the span in
        one answer. A page with `truncated: True`, no `cut.next` and no `range` ends the
        read short (a server a release behind cuts its answer so, and so does the
        transport's guard when it cuts the text of an answer that still does not fit; a
        guard's cut of one of the answer's lists keeps the text, its `range` and its
        `cut.next`), and a page with `set_changed: True` read another version of the text
        than the pages before it: neither joins to the whole span. Raises
        `NotAppliedError` when the server that answered does not know a field a page
        sent, as a server a release behind answers a continuation, so a read never serves
        its first page again. `fields` projects every page as `get` does, and each
        `cut.next` carries it on. `fresh=True` reads the document from its source with the
        first page, as `get` does; a later page does not read it again."""
        payload = self._scope()
        payload["source_uri"] = source_uri
        payload["include_superseded"] = include_superseded
        payload.update(_span(chars, lines, reply_chars))
        if fields is not None:
            payload["fields"] = list(fields)
        if include_hidden:
            payload["include_hidden"] = True
        if fresh:
            payload["fresh"] = True
        answer = await self._agent.transport.post("/v1/knowledge.get", payload)
        yield answer
        async for page in self._follow(answer):
            yield page

    async def get_many(
        self,
        items: list[Mapping[str, Any]],
        *,
        fields: list[str] | None = None,
        reply_chars: int | None = None,
        include_hidden: bool = False,
        include_superseded: bool = False,
        fresh: bool = False,
        links: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch several documents in one answer. Each of `items` names one:
        `{"source_uri": ...}`, with its `namespace` (the agent's by default) and `lines`
        or `chars` as `get` takes them, as a mapping. The answer's `items` hold every
        document in the order named, each with `found` and the `namespace` it was read
        in: an address that holds no document and one in a namespace you cannot read both
        answer `found: False`, so a missing item says nothing of who may read it.

        Every item is read whole, or to the end of its range: while the server defers
        items past the reply budget, the answer's `cut.next` is posted as given, and an
        item served a page at a time is read on by its own `cut.next` and returned as one
        answer, its pages' `content` joined and its `range` spanning them; one whose last
        page is not `complete` says so, and one whose pages read two versions of the text
        says `set_changed`. An item the server deferred with no `cut.next` that reads it
        stays `deferred: True`, after every item read, and the answer says
        `truncated: True` with that answer's `cut`. The answer's `degraded` and
        `ignored_args` gather those of every answer the server sent. `reply_chars` bounds
        each answer the server sends; without it an answer over HTTP holds every item
        whole. `fields` keeps only those fields of each item, as `get` does, and
        `include_hidden` and `include_superseded` apply to every item.

        `links` (as `get` takes it) also returns one `graph` walked from every item you
        may read. A server that does not walk from several items names `links` in
        `ignored_args`, and `NotAppliedError` names it.

        The server bounds how many documents one call names: `knowledge_fetch_max_items`
        (20 unless an admin changed it), or with `links` `knowledge_links_traverse_max_seeds`
        (50), every item a seed and the documents past `knowledge_fetch_max_items` deferred;
        more is refused (`ValidationError`, reason `limit_exceeded`). A server a release
        behind refuses the call (`ValidationError`), as it needs `source_uri`.

        `fresh=True` reads each document served from its source too, as `get` does: each
        item holds `fresh` or `fresh_unavailable`, read with its first page. The server
        reads at most `knowledge_fetch_fresh_max_items` documents (10 unless an admin
        changed it) from their sources in one call: more is refused (`ValidationError`,
        reason `limit_exceeded`)."""
        payload = self._scope()
        payload["items"] = [dict(item) for item in items]
        if fields is not None:
            payload["fields"] = list(fields)
        if links is not None:
            payload["links"] = dict(links)
        if reply_chars is not None:
            payload["reply_chars"] = reply_chars
        if include_hidden:
            payload["include_hidden"] = True
        if include_superseded:
            payload["include_superseded"] = True
        if fresh:
            payload["fresh"] = True
        first = await self._agent.transport.post("/v1/knowledge.get", payload)
        # The deferred items first, then the pages of each item served in part.
        answers = [first, *[answer async for answer in self._follow(first)]]
        posted = list(answers)
        whole: list[dict[str, Any]] = []
        for answer in answers:
            for item in answer.get("items") or []:
                if not item.get("deferred"):
                    pages = [page async for page in self._follow(item)]
                    posted += pages
                    whole.append(_join_pages([item, *pages]))
        # The last answer names no `cut.next`: the items it deferred stay unread.
        last = answers[-1]
        left = [item for item in last.get("items") or [] if item.get("deferred")]
        return {
            **first,
            **_notes_of(posted),
            "found": any(item.get("found") for item in whole),
            "items": [*whole, *left],
            "truncated": bool(left),
            "cut": last.get("cut") if left else None,
        }

    async def _follow(self, answer: dict[str, Any]) -> AsyncGenerator[dict[str, Any], None]:
        """The answers that read on from `answer`: each answer's `cut.next` posted to its op
        with the call's org, its arguments unchanged, until an answer names none."""
        while (call := (answer.get("cut") or {}).get("next")) is not None:
            body = {**self._scope(), **call["arguments"]}
            answer = await self._agent.transport.post(f"/v1/{call['op']}", body)
            yield answer

    async def synthesize(
        self,
        source_uris: list[str] | None,
        task: str,
        *,
        datasets: list[dict[str, Any]] | None = None,
        window_chars: int = 24000,
        max_answer_chars: int = 8000,
        max_windows: int = 64,
        user_id: str | None = None,
        include_turns: bool = False,
    ) -> dict[str, Any]:
        """Complete `task` over whole documents by map-reduce and, with `datasets`
        (each `{"source_uri", "dataset_id", "alias"}`, as knowledge.query takes them),
        a calculation over every row of them; `source_uris` may be None when datasets
        are named. Returns `{"answer", "windows", "chunks_read", "documents",
        "reduce_rounds", "citations", "cited_chunks", "unsupported_citations",
        "truncated", "abstain", "abstain_reason", "clarification", "calculations",
        "model"}`. A cited chunk of a meeting or chat names its first and last turns in
        `cited_chunks[i].discussion`, their char ranges in the document's text;
        `include_turns=True` lists every cited turn of a meeting or chat chunk in
        `cited_chunks[i].discussion`, up to 20. Raises `NotAppliedError` when the server
        that answered does not know `include_turns`."""
        body: dict[str, Any] = {
            "org": self._agent.org,
            "namespace": self._agent.namespace,
            "user_id": user_id or self._agent.SENTINEL,
            "source_uris": list(source_uris or []),
            "task": task,
            "window_chars": window_chars,
            "max_answer_chars": max_answer_chars,
            "max_windows": max_windows,
        }
        if datasets:  # only when named, so an older server names nothing as ignored
            body["datasets"] = list(datasets)
        if include_turns:
            body["include_turns"] = True
        return await self._agent.transport.post("/v1/knowledge.synthesize", body)

    async def outline(
        self,
        source_uri: str,
        *,
        section_path: list[str] | None = None,
        include_children: bool = True,
    ) -> dict[str, Any]:
        """A document's table of contents from its chunks' section metadata,
        and, when `section_path` is given, that section's assembled text."""
        payload: dict[str, Any] = {
            **self._scope(),
            "source_uri": source_uri,
            "section_path": list(section_path or []),
            "include_children": include_children,
        }
        return await self._agent.transport.post("/v1/knowledge.outline", payload)

    async def upload(self, data: bytes, filename: str, *, content_type: str = "") -> dict[str, Any]:
        """Store a file's bytes for `ingest`, checked against their sha256 on the
        server. The format comes from `filename` (else `content_type`). Returns
        `{"upload_id", "namespace", "sha256", "size", "filename", "format",
        "expires_at"}`."""
        params = {
            **self._file_scope(),
            "filename": filename,
            "content_type": content_type,
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        return await self._agent.transport.request_json(
            "POST", "/v1/knowledge.upload", params=params, content=data
        )

    async def ingest(
        self,
        upload_id: str,
        *,
        source_uri: str,
        title: str = "",
        description: str = "",
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        expected_revision: int | None = None,
        allow_partial: bool = False,
        options: dict[str, str] | None = None,
        source_link: str | None = None,
        source_modified_at: str | None = None,
        source_class: str | None = None,
        transcription: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extract an uploaded file and publish it as the next revision of
        `source_uri`, as a job: returns `{"ingestion_id", "state", "source_uri",
        "namespace"}`; `ingest_status` or `wait_for_ingest` follow it. `options`
        holds `format`, `encoding` or `sql_dialect` when the file cannot say.
        `source_link` is an https link to where the file came from and
        `source_modified_at` when its source last changed, ISO 8601 with an offset;
        `source_class` declares content that is not the writer's own (`derived`,
        `external` or `imported`). `transcription` holds the speech-to-text options of
        an audio or video upload (`language`, `diarize`, `vocabulary`, `participants`,
        `recording_link`, `started_at`). Sent with any other file, or to a server that
        does not transcribe, it is not applied: the job is queued without it and then
        `NotAppliedError` is raised (`stored` True), so a retry queues a second job."""
        payload: dict[str, Any] = self._scope()
        payload.update(
            {
                "upload_id": upload_id,
                "source_uri": source_uri,
                "title": title,
                "description": description,
                "tags": tags or [],
                "metadata": metadata or {},
                "expected_revision": expected_revision,
                "allow_partial": allow_partial,
                "options": options or {},
            }
        )
        payload.update(_source_fields(source_link, source_modified_at))
        if source_class is not None:
            payload["source_class"] = source_class
        if transcription is not None:
            payload["transcription"] = transcription
        return await self._agent.transport.post("/v1/knowledge.ingest", payload)

    async def ingest_status(self, ingestion_id: str) -> dict[str, Any]:
        """A job's state, stage, coverage, failure and published revision."""
        payload = {**self._scope(), "ingestion_id": ingestion_id}
        return await self._agent.transport.post("/v1/knowledge.ingest_status", payload)

    async def ingest_cancel(self, ingestion_id: str) -> dict[str, Any]:
        """Stop a job before it publishes; a published revision stays published."""
        payload = {**self._scope(), "ingestion_id": ingestion_id}
        return await self._agent.transport.post("/v1/knowledge.ingest_cancel", payload)

    async def wait_for_ingest(
        self,
        ingestion_id: str,
        *,
        timeout_s: float = DOCUMENT_WAIT_S,
        poll_s: float = 1.0,
        max_poll_s: float = 30.0,
    ) -> dict[str, Any]:
        """`ingest_status` once the job ends (ready, partial, failed or cancelled),
        read every `poll_s`. While the job is in its transcribe stage the pause doubles
        from `poll_s` up to `max_poll_s`: one call can take hours. Raises TimeoutError,
        the job still running on the server, after `timeout_s`."""
        deadline = time.monotonic() + timeout_s
        pause = poll_s
        while True:
            status = await self.ingest_status(ingestion_id)
            if not status.get("found") or status.get("state") in INGEST_DONE:
                return status
            left = deadline - time.monotonic()
            if left <= 0:
                # Only a job no run has taken yet reports no stage.
                stage = f" ({status['stage']})" if status.get("stage") else ""
                raise TimeoutError(
                    f"ingestion {ingestion_id} is still {status.get('state')}{stage} after "
                    f"{timeout_s:g}s; it continues on the server, and knowledge.ingest_status "
                    "follows it"
                )
            transcribing = status.get("stage") == "transcribe"
            if not transcribing:
                pause = poll_s
            await asyncio.sleep(min(pause, left))  # the last read lands on the deadline
            if transcribing:
                pause = min(pause * 2, max(max_poll_s, poll_s))

    async def ingest_file(
        self,
        path: str | Path,
        *,
        source_uri: str = "",
        wait: bool = True,
        timeout_s: float | None = None,
        language: str | None = None,
        diarize: bool | None = None,
        vocabulary: builtins.list[str] | None = None,
        participants: builtins.list[dict[str, str]] | None = None,
        **ingest_args: Any,
    ) -> dict[str, Any]:
        """Upload a local file and ingest it, named as the ingest CLI names it:
        `source_uri` defaults to its `file://` path and `title` to its name less
        the extension, or for a `.transcript.json` file to the file's own `title`,
        else its name. With `wait`, returns the job's final `ingest_status`;
        without, the `ingest` answer. `ingest_args` are `ingest`'s keywords,
        `source_link`, `source_modified_at` and `source_class` among them.

        `language`, `diarize`, `vocabulary` and `participants` set how an audio or
        video file is transcribed (`ingest`'s `transcription`, merged over one given
        in `ingest_args`); for any other format they have no effect and are not sent. A
        server that does not apply them to an audio or video file raises
        NotAppliedError. `timeout_s` unset waits 600 s for a document and, for audio
        or video, twice the deployment's `max_media_seconds` (knowledge.formats, 7,200
        when it names none) plus 600 s."""
        file = Path(path)
        # Read off the event loop: a large file must not stall the agent's other calls.
        data = await asyncio.to_thread(file.read_bytes)
        source_uri = source_uri or f"file://{await asyncio.to_thread(file.resolve)}"
        ingest_args.setdefault("title", _default_title(file.name))
        options = {
            k: v
            for k, v in (
                ("language", language),
                ("diarize", diarize),
                ("vocabulary", vocabulary),
                ("participants", participants),
            )
            if v is not None
        }
        up = await self.upload(data, file.name)
        media = up.get("format") in MEDIA_FORMATS
        # Sent only where it applies: the server names it ignored on any other format.
        if options and media:
            ingest_args["transcription"] = {**(ingest_args.get("transcription") or {}), **options}
        if not wait:
            return await self.ingest(up["upload_id"], source_uri=source_uri, **ingest_args)
        # Sized before the job is queued: a formats read that fails queues nothing.
        if timeout_s is None:
            timeout_s = await self._media_wait(up["format"]) if media else DOCUMENT_WAIT_S
        job = await self.ingest(up["upload_id"], source_uri=source_uri, **ingest_args)
        return await self.wait_for_ingest(job["ingestion_id"], timeout_s=timeout_s)

    async def _media_wait(self, fmt: str) -> float:
        """How long `ingest_file` waits for an audio or video job: twice the longest
        media the deployment takes, plus a document's wait."""
        listing = await self._agent.transport.post("/v1/knowledge.formats", self._scope())
        formats: builtins.list[dict[str, Any]] = listing.get("formats") or []
        entry = next((f for f in formats if f.get("format") == fmt), {})
        longest = entry.get("max_media_seconds") or MEDIA_WAIT_FALLBACK_S
        return 2 * float(longest) + DOCUMENT_WAIT_S

    async def download(self, source_uri: str) -> bytes:
        """The document as uploaded, or its stored text as Markdown when no
        original file was kept. With the Agent's `audience`, a server that does not
        echo it served the file for the caller alone, and this raises
        NotAppliedError."""
        resp = await self._agent.transport.request(
            "GET", DOWNLOAD_ROUTE, params={**self._file_scope(), "source_uri": source_uri}
        )
        return resp.content

    async def list(
        self,
        *,
        tags: list[str] | None = None,
        tags_every: bool = False,
        include_superseded: bool = False,
        limit: int = 50,
        cursor: str | None = None,
        namespaces: list[str] | None = None,
        uri_prefix: list[str] | None = None,
        uri_contains: str = "",
        fields: list[str] | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        order: Literal["ingested", "recent", "stale_since"] = "ingested",
        delimiter: Literal["/"] | None = None,
        tags_none: list[str] | None = None,
        stale: bool = False,
        repo: str = "",
        cause: Literal["code", "source", "decision"] | None = None,
        rests_on: str = "",
        mine: bool = False,
        holds_hidden_text: bool = False,
        hidden_not_checked: bool = False,
        exclude_replaced: bool = False,
        has_open_draft: bool = False,
        my_drafts: bool = False,
        protected: bool = False,
        deleted_only: bool = False,
    ) -> dict[str, Any]:
        """Paginated listing of this namespace's documents, or several namespaces' as one.

        Returns {"rows": [...], "next_cursor": str | None, "checked": [...],
        "mine_note": str}; each row names its namespace. Walk pages by threading
        next_cursor back in, with the same `order`: the default lists newest first by
        write time, and `order="recent"` by the document's date (the one `since`
        compares). A server that does not know `order` names it in the answer's
        `ignored_args` and lists by write time. `namespaces`
        lists those too (each must be readable). `tags` matches any one of them,
        in any case; `tags_every=True` needs every one. `uri_prefix` keeps the
        documents whose `source_uri` starts with one of them (up to 8).
        `uri_contains` matches part of the address in any case, except on a
        folder or deleted list. Empty matches every address.
        `fields` names the row fields to return. `since` and `until` keep the
        documents dated inside them, both inclusive (a datetime with a zone, or ISO
        8601 text with an offset): a document's date is its `source_modified_at`,
        or its write time when it has none. `tags_none` leaves out a document
        carrying any one of them, as written (up to 8); a server that does not
        know it names it in the answer's `ignored_args` and leaves none out.

        `delimiter="/"` lists one folder, the one `uri_prefix` (none lists the top), in
        path order: `rows` holds the documents directly under it and `prefixes` each
        next segment as {"namespace", "prefix", "documents"}, `limit` counting both. It
        does not combine with `order`, `stale`, `mine` or the hidden-text filters.

        `stale=True` keeps the documents with a section that may be stale (its code
        changed, moved or went, a document it was built from changed, or a decision it
        rests on changed); with it, `cause` (`code`, `source` or `decision`) keeps only
        those whose open mark has that cause, and `order="stale_since"` lists the oldest
        open mark first, and a page can then hold fewer rows than `limit` while a cursor
        follows. `repo` (a repository's id, owner/name or code namespace; only with
        `stale`) lists that repository's stale sections in every namespace you can read,
        in place of `namespaces`. `rests_on` keeps the documents that rest on one
        decision: `decision:<16 hex>` in the list's one namespace, or
        `<namespace>/decision:<16 hex>`. `mine=True` keeps the documents you are
        responsible for under stewardship; when none is,
        `mine_note` says why. Every row carries its `text_owner` (where its text is
        changed) and open `marks`, and with `stale` or `mine` its `steward` and
        `responsible`. `checked` holds the check state of each repository the rows name
        and, with `stale`, of each one the namespaces' documents describe that you can
        read, or of `repo`: answered with no rows too, so an empty list never reads as
        nothing stale.

        `holds_hidden_text=True` keeps the documents holding text their original hid
        (white text, hidden runs, invisible PDF text); `hidden_not_checked=True` the DOCX,
        HTML and PDF documents whose latest extraction did not check for it.
        `exclude_replaced=True` leaves out the documents a live document replaces (a
        row of one carries `replaced_by` otherwise). `has_open_draft=True` keeps the
        documents with an open draft (in the namespaces you write) and `my_drafts=True`
        those you hold a draft of from the last 30 days; either answers the drafts in
        `drafts`, and neither combines with `delimiter`. `protected=True` keeps the
        protected documents: those a person protected one by one and those under a
        protected prefix; it does not combine with `delimiter`.

        `deleted_only=True` lists this namespace's deleted documents a restore can still
        bring back, newest deletion first; with `uri_prefix`, `limit`, `cursor` and
        `fields` only. Each row adds `deleted_at`, `deleted_reason` (`person`, `moved`,
        `excluded`, `source_retired`, `store_retired`, `copy_expired`, or ''),
        `deleted_source`, `deleted_by`, `moved_to` (for `moved`, the namespace it went to
        when the caller reads it) and the decisions a restore brings back
        (`decisions_retired`, `decisions_restorable`, `decisions_restorable_until`,
        `decisions_restorable_ids`). An `excluded` document is let back in through
        `knowledge.source.exclude` `remove`; a `moved` one is not restored here: restore
        it, or move it back, from where it went.

        Raises `NotAppliedError` when the server that answered does not know `delimiter`,
        `stale`, `repo`, `cause`, `rests_on`, `mine`, `holds_hidden_text`,
        `hidden_not_checked`, `exclude_replaced`, `has_open_draft`, `my_drafts`,
        `protected` or `deleted_only`."""
        payload = self._scope()
        payload.update(
            {
                "tags": tags or [],
                "include_superseded": include_superseded,
                "limit": limit,
            }
        )
        if tags_every:
            payload["tags_every"] = True
        if cursor is not None:
            payload["cursor"] = cursor
        if namespaces:
            payload["namespaces"] = namespaces
        if uri_prefix:
            payload["uri_prefix"] = list(uri_prefix)
        if uri_contains:
            payload["uri_contains"] = uri_contains
        if fields:
            payload["fields"] = list(fields)
        if order != "ingested":
            payload["order"] = order
        if delimiter is not None:
            payload["delimiter"] = delimiter
        if tags_none:
            payload["tags_none"] = list(tags_none)
        if stale:
            payload["stale"] = True
        if repo:
            payload["repo"] = repo
        if cause is not None:
            payload["cause"] = cause
        if rests_on:
            payload["rests_on"] = rests_on
        if mine:
            payload["mine"] = True
        if holds_hidden_text:
            payload["holds_hidden_text"] = True
        if hidden_not_checked:
            payload["hidden_not_checked"] = True
        if exclude_replaced:
            payload["exclude_replaced"] = True
        if has_open_draft:
            payload["has_open_draft"] = True
        if my_drafts:
            payload["my_drafts"] = True
        if protected:
            payload["protected"] = True
        if deleted_only:
            payload["deleted_only"] = True
        payload.update(_date_range(since, until))
        return await self._agent.transport.post("/v1/knowledge.list", payload)

    async def grep(
        self,
        pattern: str,
        *,
        mode: Literal["literal", "regex"] = "literal",
        uri_prefix: builtins.list[str] | None = None,
        namespaces: builtins.list[str] | None = None,
        ignore_case: bool = False,
        context: int = 0,
        limit: int = 100,
        cursor: str | None = None,
        include_hidden: bool = False,
    ) -> dict[str, Any]:
        """One page of the lines of this namespace's documents that hold `pattern`, a
        literal string, or an RE2 regular expression with `mode="regex"`.

        Returns {"lines": [...], "truncated": bool, "scanned_documents": int,
        "next_cursor": str | None}; each line is {"namespace", "source_uri", "line",
        "text", "context_before", "context_after", "hidden"}, in path order, then line
        order; `hidden` names why the original hid the passage the line lies in.
        `uri_prefix` keeps the documents whose `source_uri` starts with one of them (up
        to 8), `namespaces` greps those too (each must be readable), `ignore_case`
        matches regardless of case and `context` adds up to 3 lines around each match.
        While `truncated` is true, send `next_cursor` back as `cursor` with the same
        pattern, mode, ignore_case, uri_prefix, namespaces and include_hidden: an empty
        page can still be truncated. `include_hidden` also greps the passages the
        original file hid (a person's token over HTTP only; anyone else gets a 403). A
        server without the op answers `NotFound`."""
        payload = self._scope()
        payload["pattern"] = pattern
        if mode != "literal":
            payload["mode"] = mode
        if uri_prefix:
            payload["uri_prefix"] = list(uri_prefix)
        if namespaces:
            payload["namespaces"] = list(namespaces)
        if ignore_case:
            payload["ignore_case"] = True
        if context:
            payload["context"] = context
        if limit != 100:
            payload["limit"] = limit
        if cursor is not None:
            payload["cursor"] = cursor
        if include_hidden:
            payload["include_hidden"] = True
        return await self._agent.transport.post("/v1/knowledge.grep", payload)

    async def delete(
        self,
        source_uri: str,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Soft-delete a document by source_uri.

        Tombstones live chunks; searches stop returning them immediately.
        Idempotent — calling on an already-deleted document is a no-op
        and returns `deleted=False, chunks_tombstoned=0`. `expected_revision`
        deletes only that live revision; another one answers `outcome: conflict`
        and is kept. Raises `OlderReplicaError` when the server that answered did
        not check `expected_revision`."""
        payload = self._scope()
        payload["source_uri"] = source_uri
        payload.update(_guard(expected_revision))
        return await self._agent.transport.post("/v1/knowledge.delete", payload)

    async def restore(
        self,
        source_uri: str,
        *,
        if_revision: int | None = None,
    ) -> dict[str, Any]:
        """Undo a `delete` or `bulk_delete`: the deleted revision and its chunks are
        live again.

        Answers `restored`, or why not in `reason`: `not_found`, `live` (nothing
        to restore), `revision_mismatch`, `not_restorable` (no delete retired it,
        or an erasure reached it), `expired` (the delete is past the 89-day
        window), `purged` (deleted for good for privacy; `purge_cause` says why and
        `purged_at` when), `moved` (a move took it to another namespace, which
        `moved_to` names when the caller reads it; restore it, or move it back, from
        there).
        `original` says whether the stored original downloads again. `if_revision`
        restores only that deleted revision."""
        payload = self._scope()
        payload["source_uri"] = source_uri
        if if_revision is not None:
            payload["if_revision"] = if_revision
        return await self._agent.transport.post("/v1/knowledge.restore", payload)

    async def search(
        self,
        query: str,
        *,
        tags: builtins.list[str] | None = None,
        since_seconds: int | None = None,
        top_k: int = 5,
        uri_prefix: builtins.list[str] | None = None,
        tags_every: bool = False,
        exclude_tags: builtins.list[str] | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        order: Literal["relevance", "recent"] = "relevance",
        cursor: str | None = None,
        match: Literal["any", "all"] = "any",
        contains: str | None = None,
        contains_whole: bool = False,
        include_hidden: bool = False,
        include_turns: bool = False,
        coverage: Literal["summary", "full"] | None = None,
        machine_authored: MachineAuthored = "demote",
        recheck_permissions: int = 0,
        **extra: Any,
    ) -> builtins.list[SearchHit]:
        """`uri_prefix` scopes the search to documents whose
        source_uri starts with one of the prefixes (a
        primary-key range, not a post-filter). `tags` keeps the chunks carrying
        any one of them, exact case; `tags_every=True` needs every one.
        `exclude_tags` leaves out the chunks carrying any one of them, exact case,
        and raises `NotAppliedError` when the server that answered does not know it.
        `since_seconds` reads the time a chunk's text was written; `since` and `until`
        keep the documents dated inside them, both inclusive (a datetime with a
        zone, or ISO 8601 text with an offset): a document's date is its
        `source_modified_at`, or its write time when it has none.
        `order="recent"` returns the documents that hold a word of the query,
        newest first by that date, one hit per document; it is sent with
        `search_mode="lexical"`, the one mode it is served in, unless the call
        names another, and its hits carry no score. `cursor` reads
        the page after the one that answered it (`search_page` returns each
        page with its cursor). `match="all"` keeps the chunks that hold every
        word of the query, and `contains` those whose text holds that exact
        string in any case (an error code, an id, a quoted line);
        `contains_whole=True` matches it only as a whole identifier, and raises
        `NotAppliedError` when the server that answered does not know it. With
        `order="recent"` and `contains` the query may be empty. `include_hidden`
        also searches the text the original file hid, each such hit naming why in
        `hidden` (a person's token over HTTP only; anyone else gets a 403). A hit of a
        meeting or chat carries `discussion`, its first and last cited turns;
        `include_turns=True` lists every cited turn, up to 20, and raises
        `NotAppliedError` when the server that answered does not know it.
        `machine_authored` places the passages bots or agents wrote: `demote` (the
        default) ranks them after the rest, `include` where they rank, `exclude` leaves
        them out; each hit carries its `author_kind`. Another value than `demote` raises
        `NotAppliedError` when the server that answered does not know it. `**extra`
        rides the body as-is: any field the server accepts is reachable without an
        SDK release; `loom.ops.KnowledgeSearchInput` names them. `snippet_chars=N` cuts
        each hit's `content` around the match (`SearchHit.snippet_truncated`, and its
        `next` reads the whole passage). `fields` and a `format` other than `objects`
        raise ValueError, and nothing is sent: they shape the hits into a form
        `SearchHit` cannot hold, which `agent.call("knowledge.search", ...)` returns.

        `recheck_permissions=N` asks the source, now, whether the caller may still read
        each of the top N hits whose access is checked per item: a hit the caller can no
        longer read is left out, and one whose recheck got no answer is served as last
        synced; `search_page(...).coverage["recheck_unavailable"]` names those by `ref`.
        It raises `NotAppliedError` when the server that answered does not know it.

        Returns the stored hits only: `search_page(..., order="relevance")` with
        the same arguments returns the rest of the answer, its `coverage` among it
        (`coverage="full"` asks for the full view)."""
        page = await self.search_page(
            query,
            tags=tags,
            since_seconds=since_seconds,
            top_k=top_k,
            uri_prefix=uri_prefix,
            tags_every=tags_every,
            exclude_tags=exclude_tags,
            since=since,
            until=until,
            order=order,
            cursor=cursor,
            match=match,
            contains=contains,
            contains_whole=contains_whole,
            include_hidden=include_hidden,
            include_turns=include_turns,
            coverage=coverage,
            machine_authored=machine_authored,
            recheck_permissions=recheck_permissions,
            **extra,
        )
        return page.hits

    async def search_page(
        self,
        query: str,
        *,
        tags: builtins.list[str] | None = None,
        since_seconds: int | None = None,
        top_k: int = 5,
        uri_prefix: builtins.list[str] | None = None,
        tags_every: bool = False,
        exclude_tags: builtins.list[str] | None = None,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        order: Literal["relevance", "recent"] = "recent",
        cursor: str | None = None,
        match: Literal["any", "all"] = "any",
        contains: str | None = None,
        contains_whole: bool = False,
        include_hidden: bool = False,
        include_turns: bool = False,
        coverage: Literal["summary", "full"] | None = None,
        machine_authored: MachineAuthored = "demote",
        recheck_permissions: int = 0,
        **extra: Any,
    ) -> SearchPage:
        """One page of `search` with the cursor of the next: pass `next_cursor` back as
        `cursor`, with the same query and filters, until it is None. Only a search with
        `order="recent"` (the default here) is paged, and it is sent with
        `search_mode="lexical"`, the one mode that order is served in, unless the call
        names another; a page can hold fewer than `top_k` hits and still have a
        `next_cursor`.

        Raise `LoomError` when the server does not know `cursor`: it answered the
        first page again, so reading on would repeat it. Also when it does not know
        `match` or `contains`: its answer is not filtered by them. Raise
        `NotAppliedError` when it does not know `contains_whole`. `coverage` is the
        view of the answer's coverage block (`SearchPage.coverage`), the server's
        `summary` when unset. `recheck_permissions` above 0 is sent, as `search` says;
        the hits served as last synced are in `coverage["recheck_unavailable"]`. Raise
        ValueError, before anything is sent, for `fields` or a `format` other than
        `objects` in `**extra`, as `search` does."""
        _typed_hits_only(extra)
        payload: dict[str, Any] = self._scope()
        payload.update({"query": query, "tags": tags or [], "top_k": top_k})
        if since_seconds is not None:
            payload["since_seconds"] = since_seconds
        if uri_prefix:
            payload["uri_prefix"] = list(uri_prefix)
        if tags_every:
            payload["tags_every"] = True
        if exclude_tags:
            payload["exclude_tags"] = list(exclude_tags)
        payload.update(_date_range(since, until))
        if order != "relevance":
            payload["order"] = order
        if cursor is not None:
            payload["cursor"] = cursor
        if match != "any":
            payload["match"] = match
        if contains is not None:
            payload["contains"] = contains
        if contains_whole:
            payload["contains_whole"] = True
        if include_hidden:
            payload["include_hidden"] = True
        if include_turns:
            payload["include_turns"] = True
        if coverage is not None:
            payload["coverage"] = coverage
        if machine_authored != "demote":
            payload["machine_authored"] = machine_authored
        if recheck_permissions > 0:
            payload["recheck_permissions"] = recheck_permissions
        payload.update(extra)
        if order == "recent":
            # The one mode an order by date is served in; the server's default is hybrid.
            payload.setdefault("search_mode", "lexical")
        result = await self._agent.transport.post("/v1/knowledge.search", payload)
        if "cursor" in payload and "cursor" in (result.get("ignored_args") or ()):
            raise LoomError(
                "this server does not page knowledge.search: it answered the first page again"
            )
        unfiltered = [
            name
            for name in ("match", "contains")
            if name in payload and name in (result.get("ignored_args") or ())
        ]
        if unfiltered:
            raise LoomError(
                f"this server does not filter knowledge.search by {' or '.join(unfiltered)}: "
                "its answer holds chunks the request left out"
            )
        return SearchPage(
            hits=[_hit(r) for r in result.get("results", [])],
            next_cursor=result.get("next_cursor"),
            live=result.get("live"),
            coverage=result.get("coverage"),
            vector_methods=tuple(str(x) for x in (result.get("vector_methods") or ())),
            lexical_methods=tuple(str(x) for x in (result.get("lexical_methods") or ())),
            degraded=tuple(str(x) for x in (result.get("degraded") or ())),
            code_note=str(result.get("code_note") or ""),
            raw=result,
        )
