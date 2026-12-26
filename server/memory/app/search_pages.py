"""memory.search page handles — the rest of the ranked pool, parked once and
served by handle.

A search fuses a pool of `pool_top_k` candidates and cuts it to `top_k`.
Without a handle the caller sees the top of a list and cannot tell whether it
is the whole list (most searches return exactly `top_k` rows). A reader that
can page past the retriever's first cut is no longer capped by it.

Re-running the ANN legs with an offset would not give a second page: ANN
results are not stable across calls and a search is paid again. Instead the
ranked tail past `top_k` is serialized once into `loom.context_blobs` (the
store `context.offload` already uses: ZSTD, TTL, namespace-scoped) and the
response carries `candidates_total` and a `next_page` handle. A later
`memory.search(page=<handle>)` reads the parked list, serves the next slice
and hands back the handle for the slice after that. Pages are stable, cost
one keyed read, and stay inside the read scope the first call resolved.

Handle format: `page/<sha256 prefix>@<offset>`. The blob's JSON is
`{"v": 2, "query": ..., "top_k": ..., "candidates_total": ...,
"namespaces_searched": [...], "namespaces_skipped": [...], "hits": [...]}`
where `hits` is the tail in rank order, each a `_MemorySearchHit` dump, and
the namespace lists are the first call's, so every page says what it covers.
A hit is stored without its `unlinked` label, which is not a link state: the
page that serves it labels it again (`unparked`, and `attach_search_guidance`
after its own code read). A later page carries no `code_changed_since` or
`code_moved` for a fact hit. It shows a link state only when its own code read
found one, and otherwise the hit's guidance reads the code state `unknown` or
`not_applicable`.

A reply budget's cut of a `memory.search` answer parks the hits it dropped as a page of
the same version (`memory_search_parker`, `park_cut_hits`): the cut's `cut.next` reads it
as any page is read, with no retrieval, and each later cut of a page parks its own
dropped hits again. Such a page says so (`reply_cut`): the call that answered recorded
every hit of its answer as served, so a page of them records none again.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import nullcontext
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict

from server.core import pg
from server.core.ch import get_client, sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.read_envelope import NextCall
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import READ_SCOPE_KEY, stored_read_scope
from server.memory.domain.code_change import UNLINKED
from server.memory.domain.search_types import (
    PageFilters,
    ParkedLabelRow,
    RowKey,
    RowLabel,
    hit_row_key,
)
from server.memory.store.sql import read_your_writes_enabled
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from pydantic import BaseModel

    from server.auth.jwt import AuthInfo
    from server.memory.api.models_search import MemorySearchInput, TypeCheck, _MemorySearchHit

PAGE_PREFIX = "page/"
# The `memory.search` ranked tail. A search a reply budget cut parks its dropped hits as
# another version (`loom_search.parked`); a reader of one version answers another as an
# unknown handle.
PAGE_VERSION = 2
# A parked page as `read_page` reads it: (blob key, offset, page).
ParkedPage = tuple[str, int, dict[str, Any]]
# Why a page answers empty with `abstain_code` `page_expired`, and the reason of the
# `<op>: page_expired` note an op's empty page writes in `degraded` (`note_page_expired`).
PAGE_EXPIRED_REASON = (
    "page handle is unknown, not yet flushed, or has expired; run the search again"
)
# What an op's page notes in `degraded` for the parked hits it does not serve
# (`read_op_page`), and what an op's page that is unknown, not yet stored or expired notes
# or abstains with.
CHANGED_SINCE_PAGE = "changed_since_page"
PAGE_EXPIRED = "page_expired"


def split_tail(pool: list[Any], final: list[Any]) -> tuple[int, list[Any]]:
    """(distinct candidates in the pool, the ranked tail not served).

    The pool may hold the same row more than once (several legs found it);
    the count is by distinct row so "20 of 124" means 124 memories. The tail
    is every pool row absent from the served block, best rank first."""
    served = {hit_row_key(h) for h in final}
    seen: set[RowKey] = set()
    distinct: list[Any] = []
    for h in sorted(pool, key=lambda x: float(getattr(x, "rank_score", 0.0) or 0.0), reverse=True):
        k = hit_row_key(h)
        if k in seen:
            continue
        seen.add(k)
        distinct.append(h)
    tail = [h for h in distinct if hit_row_key(h) not in served]
    return len(seen | served), tail


# The hit fields a page derives on every read and never parks: the audience label is the
# reading request's (`hit_labels.label_memory_hits`, from the ops that serve the page).
_DERIVED = frozenset(
    {
        "audience_label",
        "use_guidance",
        "said_by",
        "stage",
        "fact_scope",
        "fact_branch",
        "fact_scope_label",
        "fact_scope_ended",
        "private",
        "private_to",
        "names_replaced",
        "names_replaced_more",
    }
)


def parked_row(hit: Any) -> dict[str, Any]:
    """A hit as a page stores it, with what a later page's checks read, off the wire: the
    row's identity, which tells a shared definition, and the namespace it is in where that
    is not the hit's, its tags, which shape its body and kind, the label columns of a row
    with no head of its own, and under the Postgres authority what its check reads
    (`row_chunk`, `row_version`, `chunk_typed`). `code_state` holds a link state or none: a
    build that serves the page may not know another value. What a later page derives again
    (the use guidance, `said_by`, `stage`, the scope, whether it is a private note, what it
    names of a replaced decision and the audience label) is not stored."""
    if not hasattr(hit, "model_dump"):
        return {key: value for key, value in dict(hit).items() if key not in _DERIVED}
    out: dict[str, Any] = hit.model_dump(exclude=set(_DERIVED))
    if out["code_state"] == UNLINKED:
        out["code_state"] = ""
    if getattr(hit, "_row_identity", None) is not None:
        out["row_identity"] = list(hit._row_identity)
    # Where a later page's head read finds the row: kept when it is not the hit's
    # namespace, as for a labelled row stored in its target's derived shadow.
    if (stored := getattr(hit, "_row_namespace", "")) and stored != out.get("namespace"):
        out["row_namespace"] = stored
    if getattr(hit, "_row_tags", None) is not None:
        out["row_tags"] = list(hit._row_tags)
    # What a later page tests the reading caller's label condition against, for a row
    # with no head of its own (`guidance._label_denied`).
    if (label := getattr(hit, "_row_label", None)) is not None:
        out["row_label"] = [label[0], list(label[1]), list(label[2])]
    if pg.enabled() and getattr(hit, "_row_chunk", None) is not None:
        out["row_chunk"] = list(hit._row_chunk)
    if getattr(hit, "_row_version", 0):
        out["row_version"] = int(hit._row_version)
    # The head read may have timed out, so the digest the search row served stands in: a
    # continuation tells a body replaced at the same revision from the one served. Under
    # the Postgres authority it is the hash `pg_validation.doc_sha256` sends for the first
    # page, so a later page's head read drops the document of a commit the authority lost.
    served = hit._guidance_content_sha256
    if not served and hit._row_chunk is None and not hit._chunk_typed:
        served = hit._row_content_sha256
    if served:
        out["guidance_content_sha256"] = served
    if getattr(hit, "_chunk_typed", False):
        out["chunk_typed"] = True
    return out


def unparked(row: dict[str, Any]) -> _MemorySearchHit | None:
    """A parked row back as a hit, with what `parked_row` kept off the wire and labelled
    `unlinked` as a search labels one (`code_link_reads.unlinked`); None for a row this
    build cannot read."""
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.code_link_reads import unlinked

    r = dict(row)
    r.pop("use_guidance", None)
    identity, chunk = r.pop("row_identity", None), r.pop("row_chunk", None)
    stored = str(r.pop("row_namespace", "") or "")
    row_tags = r.pop("row_tags", None)
    label = r.pop("row_label", None)
    row_version = int(r.pop("row_version", 0) or 0)
    chunk_typed = bool(r.pop("chunk_typed", False))
    digest = str(r.pop("guidance_content_sha256", "") or "")
    try:
        hit = _MemorySearchHit.model_validate(r)
    except Exception as exc:  # noqa: BLE001 — a row this build cannot read is skipped
        degradations.partial("memory.search", "parked_row_dropped", exc)
        return None
    if identity is not None:
        hit._row_identity = tuple(identity)
    hit._row_namespace = stored
    if chunk is not None:
        hit._row_chunk = tuple(chunk)
    if row_tags is not None:
        hit._row_tags = tuple(str(t) for t in row_tags)
    if label is not None:
        hit._row_label = _row_label(label)
    hit._row_version = row_version
    hit._chunk_typed = chunk_typed
    hit._guidance_content_sha256 = digest
    if unlinked(hit):
        hit.code_state = UNLINKED
    return hit


def first_page_row(hit: Any) -> dict[str, Any]:
    """What a page keeps of a hit of the first page, without its text, so a later page
    counts the rows its caller reads: the namespace, identity and source the namespace and
    read scope checks take, and the key, the namespace the row is in where that is not
    the hit's and the label columns of a row with no head of its own, which the label test
    takes (`guidance.label_withheld`)."""
    out: dict[str, Any] = {
        "namespace": hit.namespace,
        "row_identity": hit._row_identity,
        "source": hit.source,
        "memory_key": hit.memory_key,
    }
    if (stored := getattr(hit, "_row_namespace", "")) and stored != hit.namespace:
        out["row_namespace"] = stored
    if (label := getattr(hit, "_row_label", None)) is not None:
        out["row_label"] = [label[0], list(label[1]), list(label[2])]
    return out


def label_row(row: Mapping[str, Any]) -> ParkedLabelRow | None:
    """A row as `parked_row` or `first_page_row` stores it, as a later page's label test
    reads it (`guidance.label_withheld`); None for a row kept without its key. Read off the
    dict: a page tests every row it stores, and builds a hit only for the rows it serves."""
    if not (key := row.get("memory_key")):
        return None
    identity, label = row.get("row_identity"), row.get("row_label")
    return ParkedLabelRow(
        namespace=str(row.get("namespace") or ""),
        memory_key=str(key),
        source=str(row.get("source") or "fact"),  # a hit's default
        _row_identity=None if identity is None else tuple(map(str, identity)),
        _row_namespace=str(row.get("row_namespace") or ""),
        _row_label=None if label is None else _row_label(label),
    )


def _row_label(stored: Sequence[Any]) -> RowLabel:
    return int(stored[0]), tuple(map(str, stored[1])), tuple(map(str, stored[2]))


def encode_page(
    *,
    query: str,
    top_k: int,
    candidates_total: int,
    tail: list[Any],
    namespaces_searched: list[str],
    namespaces_skipped: list[str],
    first_page: Sequence[Any] = (),
    degraded: Sequence[str] = (),
    reviewed_only: bool = False,
    date_window: list[str | None] | None = None,
    tag_filter: list[Any] | None = None,
    entity_type: str | None = None,
    type_check: TypeCheck | None = None,
    reply_cut: bool = False,
    counted_notes: Sequence[str] = (),
    op: str = "",
    extra: Mapping[str, Any] | None = None,
) -> str:
    """`degraded`: the notes of the ranking and of the read that recorded the tail's
    heads, which each page names. `reviewed_only`: the search kept reviewed rows only, so
    every page of it checks its rows again; the key is written only then. `date_window`:
    the `since` and `until` the tail was kept inside (`parked_window`), written only when
    the search named one. `tag_filter`: the hard tag filter the tail was kept by, as
    `[tags, match, exclude]`, null without one; the key is on every page, so a page
    without it was parked by a build that stored no filter. `entity_type`: the type the
    tail was kept by, as the search spelled it, written only when it named one.
    `type_check`: how that type applied where the tail's rows were searched, which each
    page answers again; written only with a type. `reply_cut`: the tail is the hits a
    reply budget cut from an answer whose call recorded them as served
    (`served_reads.search_keys`); the key is written only then.
    `counted_notes`: the private notes `candidates_total` counts
    (`MemorySearchOutput._counted_notes`), written only when there are any. `op`: the op
    other than `memory.search` whose answer the hits were cut from, which alone serves the
    page (`read_op_page`); written only then.
    `extra`: what that op keeps beside the hits, each under its own key."""
    hits = [parked_row(h) for h in tail]
    page: dict[str, Any] = {
        "v": PAGE_VERSION,
        "query": query,
        "top_k": int(top_k),
        "candidates_total": int(candidates_total),
        "namespaces_searched": namespaces_searched,
        "namespaces_skipped": namespaces_skipped,
        "hits": hits,
        READ_SCOPE_KEY: stored_read_scope(request_scope()),
    }
    # Scope metadata lets later pages count the original hits without keeping their text; the
    # key is always present, so a page without it was parked before it existed.
    page["first_page_scope"] = [first_page_row(hit) for hit in first_page]
    if degraded:
        page["degraded"] = list(degraded)
    if reviewed_only:
        page["reviewed_only"] = True
    if date_window is not None:
        page["date_window"] = date_window
    page["tag_filter"] = tag_filter
    if entity_type is not None:
        page["entity_type"] = entity_type
    if type_check is not None:
        page["type_check"] = type_check.model_dump(mode="json")
    if reply_cut:
        page["reply_cut"] = True
    if counted_notes:
        page["counted_notes"] = list(counted_notes)
    if op:
        page["op"] = op
    for key, value in (extra or {}).items():
        page.setdefault(key, value)
    return json.dumps(
        page,
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def park_cut_hits(
    *,
    dropped: Sequence[Any],
    first_page: Sequence[Any],
    input: MemorySearchInput,
    candidates_total: int,
    namespaces_searched: list[str],
    namespaces_skipped: list[str],
    filters: PageFilters,
    degraded: Sequence[str],
    counted_notes: Sequence[str],
    type_check: TypeCheck | None,
) -> NextCall:
    """Park the hits a reply budget's cut dropped from a `memory.search` answer to `input`,
    after the `first_page` it kept, as a page of their own under the input's identity, with
    every key a searched tail's page holds; the call that reads it. A page that cannot be
    stored raises: the fit cuts the reply with no `next`, saying so in `degraded`
    (`reply_budget.CUT_NEXT_DROPPED`). The call is `input` as sent, a null included as
    `read_envelope.offset_next` keeps one, with the page's handle, so the page serves every
    parked hit (`top_k`) shaped as the first answer was (`bodies`). Each parked row keeps
    what a page's checks read: its identity, version and chunk (`parked_row`). The page
    says it holds a cut's hits (`reply_cut`), which the answer's call recorded as served."""
    content = encode_page(
        query=input.query,
        top_k=int(input.top_k),
        candidates_total=candidates_total,
        tail=list(dropped),
        first_page=first_page,
        namespaces_searched=namespaces_searched,
        namespaces_skipped=namespaces_skipped,
        degraded=degraded,
        reviewed_only=filters.reviewed_only,
        date_window=filters.date_window,
        tag_filter=filters.tag_filter,
        entity_type=filters.entity_type,
        type_check=type_check,
        reply_cut=True,
        counted_notes=counted_notes,
    )
    key = await store_page(
        get_client(),
        **page_owner(input),
        content=content,
        summary="memory.search reply budget cut",
    )
    sent = input.model_dump(mode="json", exclude_unset=True)
    arguments = {k: v for k, v in sent.items() if k != "page"}
    return NextCall(op="memory.search", arguments={**arguments, "page": make_handle(key, 0)})


def memory_search_parker(
    result: Any, auth: AuthInfo | None, input: BaseModel
) -> Callable[[list[Any], int], Awaitable[NextCall | None]]:
    """The transport's parker factory for `memory.search` (`reply_budget.PARKERS`), over the
    handler's answer, the caller and the input the handler ran on. Its parker parks the hits
    a cut drops, read from the answer's models by position (`park_cut_hits`), under the
    filters the answer's rows were kept by: a page's own (`_page_filters`), which its call
    need not send again, else the search's, with the type check of the pass that ranked
    them (`_pass_type_check`), as a page of the ranked tail holds it. It names no page with
    nothing dropped (the answer names the rest of its list in `next_page`), for an answer
    at another time, whose rows a page read today cannot serve, and for items that are not
    the answer cut."""

    async def park(dropped: list[Any], kept: int) -> NextCall | None:
        # The search modules import this one for their pages.
        from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
        from server.memory.app.search import date_window, output

        if not dropped or not isinstance(result, MemorySearchOutput):
            return None
        if not isinstance(input, MemorySearchInput) or input.as_of or input.known_as_of:
            return None
        if kept + len(dropped) != len(result.results):
            return None
        filters = result._page_filters or PageFilters(
            input.reviewed_only,
            date_window.parked_window(input),
            output.parked_tag_filter(input),
            input.entity_type,
        )
        return await park_cut_hits(
            dropped=result.results[kept:],
            first_page=result.results[:kept],
            input=input,
            candidates_total=result.candidates_total,
            namespaces_searched=result.namespaces_searched,
            namespaces_skipped=result.namespaces_skipped,
            filters=filters,
            degraded=degradations.current(),
            counted_notes=result._counted_notes,
            type_check=result._pass_type_check,
        )

    return park


# What an op that answers from a memory search keeps beside the hits a cut parks, read
# from the answer and the items it kept: (answer, kept) -> the page's extra keys.
ExtraOf = Callable[[Any, int], Mapping[str, Any]]
# (dropped items as sent, items kept) -> the call that reads the dropped ones
HitParker = Callable[[list[Any], int], Awaitable[NextCall | None]]


def hit_list_parker(
    op: str, items: str, query_field: str, extra_of: ExtraOf | None = None
) -> Callable[[Any, AuthInfo | None, BaseModel], HitParker]:
    """The transport's parker factory (`reply_budget.PARKERS`) for `op`, an op that builds
    each item of its answer's list `items` from a memory search hit, which the answer keeps
    in its private `_hits`, one per item and in the same order. Its parker parks the hits
    of the items a cut drops as a page of this version (`park_op_hits`), under the query
    `query_field` of the call's input names, with what `extra_of` reads from the answer
    beside them, and for an answer that is itself a page, the notes its page carried
    (the answer's `_page_notes`). It names no page with nothing dropped, or for items that
    are not the answer cut."""

    def factory(result: Any, auth: AuthInfo | None, input: BaseModel) -> HitParker:
        async def park(dropped: list[Any], kept: int) -> NextCall | None:
            listed = getattr(result, items, None)
            hits = list(getattr(result, "_hits", None) or [])
            if not dropped or listed is None or len(hits) != len(listed):
                return None
            if kept + len(dropped) != len(listed):
                return None
            return await park_op_hits(
                op=op,
                input=input,
                query=str(getattr(input, query_field, "") or ""),
                dropped=hits[kept:],
                first_page=hits[:kept],
                extra=extra_of(result, kept) if extra_of is not None else None,
                degraded=getattr(result, "_page_notes", None),
            )

        return park

    return factory


async def park_op_hits(
    *,
    op: str,
    input: BaseModel,
    query: str,
    dropped: Sequence[Any],
    first_page: Sequence[Any],
    extra: Mapping[str, Any] | None = None,
    degraded: Sequence[str] | None = None,
) -> NextCall:
    """Park the hits a reply budget's cut dropped from `op`'s answer to `input`, after the
    `first_page` it kept, as a page of this version under the input's identity, marked as
    `op`'s (`read_op_page`) and as a cut's (`reply_cut`), whose call recorded them as
    served; the call that reads it: `input` as sent, with the page's handle in its `page`.
    The page carries `degraded`, the notes of the answer the hits were ranked in: the
    request's own for a first answer (None), the ones its page carried for a page. A page
    that cannot be stored raises: the fit cuts the reply with no `next`, saying so in
    `degraded` (`reply_budget.CUT_NEXT_DROPPED`)."""
    named = sorted({str(getattr(hit, "namespace", "") or "") for hit in dropped} - {""})
    content = encode_page(
        query=query,
        top_k=len(dropped),
        candidates_total=len(first_page) + len(dropped),
        tail=list(dropped),
        first_page=first_page,
        namespaces_searched=named,
        namespaces_skipped=[],
        degraded=list(degraded) if degraded is not None else degradations.current(),
        reply_cut=True,
        op=op,
        extra=extra,
    )
    key = await store_page(
        get_client(), **page_owner(input), content=content, summary=f"{op} reply budget cut"
    )
    sent = input.model_dump(mode="json", exclude_unset=True)
    arguments = {k: v for k, v in sent.items() if k != "page"}
    return NextCall(op=op, arguments={**arguments, "page": make_handle(key, 0)})


class OpPage(NamedTuple):
    """The hits of a page an op's cut parked (`park_op_hits`) that the caller reads now,
    in parked order and shaped as a `memory.search` page shapes its rows, the page as
    stored (the op's extra keys among it), and the notes it carried from the answer its
    hits were ranked in, which a cut of the page parks again."""

    hits: list[_MemorySearchHit]
    page: dict[str, Any]
    notes: list[str]


async def read_op_page(
    op: str, org: str, namespace: str, handle: str, search: MemorySearchInput
) -> OpPage | None:
    """The page `handle` names, parked by a cut of `op`'s answer, served as `search` (the
    memory search the op ran, its query and filters) serves a parked page's rows: no
    retrieval runs, and each row passes the checks a `memory.search` page makes now
    (`output.serve_parked_rows`): a row of a namespace the caller no longer reads, outside
    the caller's read scope, or written again since it was parked is not served, and
    `degraded` counts them (`<op>: changed_since_page`). None when the handle is unknown,
    not yet flushed or expired, or names no page of `op`'s: the op answers no items and
    says so (`note_page_expired`)."""
    from server.memory.app.search.output import serve_parked_rows

    found = await read_page(get_client(), org, namespace, handle, version=PAGE_VERSION, op=op)
    if found is None:
        return None
    _, offset, payload = found
    if payload.get("op") != op or not payload.get("reply_cut"):
        return None
    notes = parked_notes(payload)
    degradations.restore(notes)
    rows = list(payload.get("hits") or [])[offset:]
    served, withheld = await serve_parked_rows(search, rows, read_scope=payload.get(READ_SCOPE_KEY))
    if withheld:
        said = f"{withheld} parked item{'s' if withheld > 1 else ''} not served"
        degradations.partial(
            op, CHANGED_SINCE_PAGE, f"{said}: written again since the cut, or no longer readable"
        )
    return OpPage([hit for _, hit in served], payload, notes)


def note_page_expired(op: str) -> None:
    """Say in `degraded` that `op`'s page answers no items because the page is unknown,
    not yet stored or expired (`<op>: page_expired`), so the caller runs the call again
    without it rather than reading an empty page as the end of the list."""
    degradations.partial(op, PAGE_EXPIRED, PAGE_EXPIRED_REASON)


def parked_notes(payload: Mapping[str, Any]) -> list[str]:
    """The `degraded` notes a page parked (`encode_page`): the ranking's, and the note of
    a failed head read for its hits."""
    stored = payload.get("degraded")
    return [str(note) for note in stored] if isinstance(stored, list) else []


def page_blob_key(content: str) -> str:
    return PAGE_PREFIX + hashlib.sha256(content.encode("utf-8")).hexdigest()[:20]


def make_handle(blob_key: str, offset: int) -> str:
    return f"{blob_key}@{int(offset)}"


def parse_handle(handle: str) -> tuple[str, int] | None:
    """`page/<sha>@<offset>` → (blob_key, offset); None for anything else."""
    h = (handle or "").strip()
    if not h.startswith(PAGE_PREFIX) or "@" not in h:
        return None
    key, _, off = h.rpartition("@")
    # `str.isdigit` passes digits `int` refuses.
    if not (off.isascii() and off.isdigit()) or len(key) <= len(PAGE_PREFIX):
        return None
    return key, int(off)


# The fire-and-forget idiom; the page is read seconds later by a caller that
# already holds the key.
PARK_INSERT_SETTINGS: dict[str, int] = {"async_insert": 1, "wait_for_async_insert": 0}


class PageOwner(TypedDict):
    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    run_id: str


def page_owner(input: BaseModel) -> PageOwner:
    """The org, namespace and identity a page parked for the call `input` is kept under
    (`store_page`), which the erasure of its namespace or its user covers: the call's own,
    '-' (an agent '*') for one it does not name."""

    def named(field: str, absent: str = "-") -> str:
        return str(getattr(input, field, "") or absent)

    return PageOwner(
        org=str(getattr(input, "org", "")),
        namespace=str(getattr(input, "namespace", "")),
        agent=named("agent", "*"),
        user_id=named("user_id"),
        session_id=named("session_id"),
        run_id=named("run_id"),
    )


async def store_page(
    ch: Any,
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    run_id: str,
    content: str,
    ttl_s: int | None = None,
    summary: str = "memory.search ranked tail",
) -> str:
    """Park the encoded page, kept `ttl_s` seconds (`search_page_ttl_s` by default) and
    described by `summary`; returns the blob key. Content-addressed, so an identical page
    (a repeated search) is one row under the ReplacingMergeTree.

    The insert is fire-and-forget (`async_insert=1`,
    `wait_for_async_insert=0`). The key is computed here, not by the write,
    so the handle is valid the moment this returns; the row lands within
    the async-insert flush window. A committed park would hold the search
    response for 2.1–6.6 s on ClickHouse Cloud. The async-insert buffer is
    ClickHouse's, not this replica's, so a Loom restart loses no page; a page
    lost with a ClickHouse node answers `page_expired` and the caller re-runs
    the search."""
    if ttl_s is None:
        ttl_s = settings.search_page_ttl_s
    key = page_blob_key(content)
    now = naive_utc_now()
    await ch.insert(
        "loom.context_blobs",
        [
            {
                "org": org,
                "namespace": namespace,
                "agent": agent or "*",
                "user_id": user_id or "-",
                "session_id": session_id or "-",
                "run_id": run_id or "-",
                "blob_key": key,
                "content": content,
                "content_bytes": len(content.encode("utf-8")),
                "content_type": "application/json",
                "summary": summary,
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "created_at": now,
                "expires_at": now + timedelta(seconds=int(ttl_s)),
                "tombstoned_at": None,
            }
        ],
        settings=PARK_INSERT_SETTINGS,
    )
    return key


async def read_parked(ch: Any, org: str, namespace: str, handle: str) -> ParkedPage | None:
    """The `memory.search` page `handle` names (`read_page` at `PAGE_VERSION`); None for
    a page another op's cut parked (`park_op_hits`), which that op alone serves."""
    found = await read_page(ch, org, namespace, handle, version=PAGE_VERSION, op="memory.search")
    return None if found is None or found[2].get("op") else found


async def read_page(
    ch: Any, org: str, namespace: str, handle: str, *, version: int | None, op: str
) -> ParkedPage | None:
    """The parked page `handle` names, read through `ch` for `op`, of `version` (None: of
    any version, for a reader that dispatches on it); None when the handle is unknown, not yet
    flushed or expired, of another version, or names a `memory.search` page no search
    serves: one parked before the first page's scope was kept, which cannot prove its
    writer scope or its first-page rows, or a `replay` page, which holds today's rows
    filtered by a date.

    The handle was minted milliseconds ago by an insert that may not have reached this
    replica yet: the page is read with sequential consistency, as the evidence readers
    do, or page three of a quick walk can read "expired"."""
    parsed = parse_handle(handle)
    if parsed is None:
        return None
    blob_key, offset = parsed
    with sequential_reads() if read_your_writes_enabled() else nullcontext():
        payload = await load_page(
            ch, org=org, namespace=namespace, blob_key=blob_key, version=version, op=op
        )
    if payload is None:
        return None
    if payload.get("v") == PAGE_VERSION and (
        "first_page_scope" not in payload or payload.get("replay")
    ):
        return None
    return blob_key, offset, payload


async def load_page(
    ch: Any, *, org: str, namespace: str, blob_key: str, version: int | None, op: str
) -> dict[str, Any] | None:
    """The page stored under `blob_key`, of `version` (None: of any version); None when
    there is none live, or it is unreadable (a degradation of `op`) or of another
    version."""
    row = await ch.query_one(
        """
        SELECT content
        FROM loom.context_blobs FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND blob_key = {key:String}
          AND tombstoned_at IS NULL AND expires_at > now()
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "key": blob_key},
    )
    if not row:
        return None
    try:
        payload = json.loads(str(row.get("content") or ""))
    except Exception as e:  # noqa: BLE001 — an unreadable page blob is a miss
        degradations.partial(op, "page_unread", e)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("v"), int):
        return None
    if version is not None and payload["v"] != version:
        return None
    return payload
