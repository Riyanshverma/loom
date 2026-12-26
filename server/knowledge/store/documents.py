"""Repository for the loom.documents table (chunk-level rows live in knowledge_repo).

ReplacingMergeTree(version) keyed on (org, namespace, source_uri); FINAL
collapses to the latest version of each doc.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence, Set
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict, cast

from pydantic import BaseModel, ConfigDict, Field

from server.core import audit_label, ch_params, label_scope
from server.core.ch import (
    decision_reads,
    decision_settings,
    own_write_reads,
    plain_reads,
    query_step_tag,
    sequential_reads,
)
from server.core.errors import (
    BackendUnavailableError,
    HoldsUnreadableError,
    LegalHoldError,
    ValidationError,
)
from server.core.final_reads import keyed_by_index
from server.core.hashing import hash_text, sha256_document_text, sha256_text
from server.core.key_range import after_key_params, after_key_sql
from server.core.naming import is_mirror_name, key_names, target_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.rmt_carry import register
from server.core.tag_sql import TagFilter, tag_where
from server.erasure.domain.scopes import ERASED, PERSON_COLUMNS
from server.knowledge.domain import hidden_text, list_order
from server.knowledge.domain.addresses import MIRROR_SUFFIX
from server.knowledge.domain.assigned_source import outside_copies_sql
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.document_heads import TEXT_FIELDS
from server.knowledge.domain.legal_holds import source_names_of, unreadable_message
from server.knowledge.domain.list_order import PathBound, Position
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.domain.source_fields import CREATED_KEY
from server.knowledge.domain.sources import SOURCE_TAG_PREFIX
from server.knowledge.store import document_parses, document_removals
from server.knowledge.store import legal_holds as holds_store
from server.observability.store.event_reads import MASKED_EVENTS

log = logging.getLogger(__name__)


class DocumentRow(BaseModel):
    """Read shape. `metadata` stays the JSON-encoded string the column stores."""

    model_config = ConfigDict(frozen=True)

    org: str
    namespace: str
    source_uri: str
    doc_id: str
    title: str = ""
    description: str = ""
    content: str
    tags: list[str] = []
    metadata: str = "{}"
    version: int
    superseded_at: datetime | None = None
    ingested_at: datetime
    content_sha256: str = ""
    blob_path: str = ""
    blob_size: int = 0
    blob_content_type: str = ""
    original_filename: str = ""
    blob_erased_at: datetime | None = None
    # Who wrote it and what it is (provenance, erasure by user); access never reads these.
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    actor: str = ""
    source_class: str = ""
    # Who wrote the text (`provenance`: '' unknown, person, bot or agent) and how its
    # writer knows it ('' unknown, firsthand, reported or inferred).
    author_kind: str = ""
    evidence_class: str = ""
    # The source's revision (1, 2, ... per source_uri; 0 on a row no write numbered)
    # and, for a file Loom parsed, its format, extraction artifact (a sha256 in
    # loom.document_blobs), parser, coverage JSON and the ingestion that published it.
    revision: int = 0
    format: str = ""
    artifact_sha256: str = ""
    parser: str = ""
    coverage: str = ""
    ingestion_id: str = ""
    # A mirrored document's permission list (`domain.access_list`); "" elsewhere. No read
    # op returns it.
    access_json: str = ""
    auto_anchors_off: int = 0  # 1: automatic anchors are off for this document
    # Hidden text: 1 when this revision's extraction checked for it; the spans of the
    # passages the original hid, over `content` (`hidden_text.spans_json`: '' not checked).
    hidden_checked: int = 0
    hidden_json: str = ""
    # A person's review of the hidden passages (sticky): the passage hashes served to
    # every reader, who set them and when, and the detected hashes the text held then.
    hidden_visible: list[str] = Field(default_factory=list)
    hidden_visible_by: str = ""
    hidden_visible_at: datetime | None = None
    hidden_reviewed: list[str] = Field(default_factory=list)
    check_off: int = 0  # 1: the content checks leave this document out
    # The person who protected the document against agents' writes ('' when it is not
    # protected), when, and through which client.
    protected_by: str = ""
    protected_at: datetime | None = None
    protected_channel: str = ""
    # What the revision's write changes and why, as sent; and the person who published it
    # from an agent's draft ('' for a direct write). Neither passes to the next revision.
    change_note: str = ""
    published_by: str = ""
    # The row's label (docs/architecture/labels.md, `label_scope.HEAD_COLUMNS`), sticky:
    # the one knowledge.upsert computed, else taken from the row a write replaces.
    input_namespaces: list[str] = Field(default_factory=list)
    label_set_id: int = 0
    reach_removed: list[str] = Field(default_factory=list)
    derived_from_run: str = ""
    # The quoted sections the write appended after the item's text from links to its
    # source's listed hosts (`server.knowledge.domain.unfurl.Sections`); '' for none. Of
    # this revision's text alone.
    unfurl_json: str = ""


def _hydrate(row: dict[str, Any]) -> DocumentRow:
    return DocumentRow(
        org=row["org"],
        namespace=row["namespace"],
        source_uri=row["source_uri"],
        doc_id=str(row["doc_id"]),
        title=row.get("title", "") or "",
        description=row.get("description", "") or "",
        content=row["content"],
        tags=list(row.get("tags") or []),
        metadata=row.get("metadata") or "{}",
        version=int(row["version"]),
        superseded_at=row.get("superseded_at"),
        ingested_at=row["ingested_at"],
        content_sha256=hash_text(row.get("content_sha256")),
        blob_path=row.get("blob_path") or "",
        blob_size=int(row.get("blob_size") or 0),
        blob_content_type=row.get("blob_content_type") or "",
        original_filename=row.get("original_filename") or "",
        blob_erased_at=row.get("blob_erased_at"),
        agent=row.get("agent") or "-",
        user_id=row.get("user_id") or "-",
        session_id=row.get("session_id") or "-",
        actor=row.get("actor") or "",
        source_class=row.get("source_class") or "",
        author_kind=row.get("author_kind") or "",
        evidence_class=row.get("evidence_class") or "",
        revision=int(row.get("revision") or 0),
        format=row.get("format") or "",
        artifact_sha256=row.get("artifact_sha256") or "",
        parser=row.get("parser") or "",
        coverage=row.get("coverage") or "",
        ingestion_id=row.get("ingestion_id") or "",
        access_json=row.get("access_json") or "",
        auto_anchors_off=int(row.get("auto_anchors_off") or 0),
        hidden_checked=int(row.get("hidden_checked") or 0),
        hidden_json=row.get("hidden_json") or "",
        hidden_visible=list(row.get("hidden_visible") or []),
        hidden_visible_by=row.get("hidden_visible_by") or "",
        hidden_visible_at=row.get("hidden_visible_at"),
        hidden_reviewed=list(row.get("hidden_reviewed") or []),
        check_off=int(row.get("check_off") or 0),
        protected_by=row.get("protected_by") or "",
        protected_at=row.get("protected_at"),
        protected_channel=row.get("protected_channel") or "",
        change_note=row.get("change_note") or "",
        published_by=row.get("published_by") or "",
        unfurl_json=row.get("unfurl_json") or "",
        **label_scope.carried(row),
    )


async def get_one(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    include_superseded: bool = False,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> DocumentRow | None:
    """Fetch one document by (org, namespace, source_uri).

    include_superseded=False returns only the live row; True returns the
    latest row regardless of supersede state (audit/replay). Under the Postgres
    authority the newer of the source's head and ClickHouse's row answers
    (`get_many_by_uris`, which says what `own_write` does).
    """
    found = await get_many_by_uris(
        org,
        namespace,
        [source_uri],
        include_superseded=include_superseded,
        own_write=own_write,
        ch=ch,
    )
    return found[0] if found else None


async def revision_by_ingestion(
    org: str, namespace: str, source_uri: str, ingestion_id: str, *, ch: _CHClient | None = None
) -> int | None:
    """The revision an ingestion job published for the source, from any version
    row of it that names the job, the latest or not: a later write of the
    source (a text write, which names no job) does not hide it. Read without
    FINAL; None when no row names the job (it did not publish, or merges have
    folded its row into a later write's). Under the Postgres authority a commit not yet
    published counts (`pg_documents.committed_revision`)."""
    from server.core import pg

    if pg.enabled():
        from server.knowledge.store import pg_documents

        committed = await pg_documents.committed_revision(org, namespace, source_uri, ingestion_id)
        if committed is not None:
            return committed
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT revision FROM loom.documents"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        " AND ingestion_id = {id:String} ORDER BY version DESC LIMIT 1",
        params={"org": org, "ns": namespace, "uri": source_uri, "id": ingestion_id},
    )
    return int(row["revision"]) if row else None


# A document that still serves its original: a write without fresh bytes carries
# such a row's original forward, and the sweep keeps every original one names.
LIVE_ORIGINAL_SQL = "blob_path != '' AND superseded_at IS NULL AND blob_erased_at IS NULL"

# The columns of a row whose original the sweep took: a restore or a move writes them.
NO_ORIGINAL: dict[str, Any] = {
    "blob_path": "",
    "blob_size": 0,
    "blob_content_type": "",
    "original_filename": "",
}


def serves_original(row: DocumentRow | None) -> bool:
    """`LIVE_ORIGINAL_SQL` for a row already read."""
    return (
        row is not None
        and bool(row.blob_path)
        and row.superseded_at is None
        and row.blob_erased_at is None
    )


async def _current_where(org: str, namespace: str, params: dict[str, Any]) -> str:
    """The condition of the documents `current_document_tally` counts, under the request's
    label scope, its values bound into `params`."""
    params["org"] = org
    names = await label_scope.where(params, org=org, targets=[namespace])
    return f"org = {{org:String}} AND {names} AND superseded_at IS NULL"


async def current_document_tally(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[int, datetime | None]:
    """Current documents of the namespace (superseded versions left out), and the
    newest ingest among them (None when there is none)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {}
    where = await _current_where(org, namespace, params)
    row = await ch.query_one(
        "SELECT count() AS n, if(n = 0, NULL, max(ingested_at)) AS latest "
        f"FROM loom.documents FINAL WHERE {where}",
        params=params,
    )
    return (int(row["n"]), row["latest"]) if row else (0, None)


async def current_document_counts_by_writer(
    org: str, namespace: str, *, not_by: Sequence[str], ch: _CHClient | None = None
) -> tuple[int, int]:
    """How many current documents of the namespace `current_document_tally` counts, and how
    many of them no actor in `not_by` wrote, in one statement."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"not_by": list(not_by)}
    where = await _current_where(org, namespace, params)
    row = await ch.query_one(
        "SELECT count() AS n, countIf(actor NOT IN {not_by:Array(String)}) AS others "
        f"FROM loom.documents FINAL WHERE {where}",
        params=params,
    )
    return (int(row["n"]), int(row["others"])) if row else (0, 0)


async def own_document_counts(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[int, int]:
    """Current documents of the namespace itself, without its shadow's, that the request
    reads, and how many of them carry no removal entry. A document that carries none
    passes every term of any request's condition, so the second count is the same for
    every reader of the namespace."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    names = label_scope.namespaces_sql(label, params)
    row = await ch.query_one(
        "SELECT count() AS n, countIf(empty(reach_removed)) AS bare "
        "FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} AND superseded_at IS NULL",
        params=params,
    )
    return (int(row["n"]), int(row["bare"])) if row else (0, 0)


async def shared_document_exists(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the namespace holds a current document written for no one user
    (`user_id` is '-')."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    names = await label_scope.where(params, org=org, targets=[namespace])
    row = await ch.query_one(
        "SELECT 1 AS found FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} "
        "AND superseded_at IS NULL AND user_id = '-' LIMIT 1",
        params=params,
    )
    return row is not None


async def shared_document_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """How many current documents the namespace holds written for no one user (`user_id`
    is '-')."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    names = await label_scope.where(params, org=org, targets=[namespace])
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} "
        "AND superseded_at IS NULL AND user_id = '-'",
        params=params,
    )
    return int((row or {}).get("n") or 0)


async def current_document_counts(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """Live documents directly in each requested namespace, including empty ones."""
    if not namespaces:
        return {}
    ch = ch or _default_client()
    # One group per target and one per its shadow.
    params: dict[str, Any] = {"org": org, "lim": 2 * len(namespaces)}
    names = await label_scope.where(params, org=org, targets=namespaces)
    rows = await ch.query_all(
        "SELECT namespace, count() AS n FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} "
        "AND superseded_at IS NULL GROUP BY namespace LIMIT {lim:UInt32}",
        params=params,
    )
    counts = dict.fromkeys(namespaces, 0)
    for r in rows:
        shown = label_scope.present(str(r["namespace"]))
        counts[shown] = counts.get(shown, 0) + int(r["n"])
    return counts


async def get_many_by_uris(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    include_superseded: bool = False,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> list[DocumentRow]:
    """Bulk read across N URIs in one round-trip. Empty list → no CH call.

    Under the Postgres authority each source's head and its latest ClickHouse row are
    read, and the newer version answers: the head serves a commit ClickHouse does not
    have yet, and ClickHouse a write of a build that commits no heads (one serving
    beside this one in a rolling upgrade, or after a rollback), which the source's next
    commit adopts (`pg_documents.commit`). At one version ClickHouse's copy answers,
    with ERASED for a person's name the head holds so (`_erased_names`). A head that owes
    nothing while ClickHouse holds no row at its version, read with sequential
    consistency, is not served and stays: the reconcile after a ClickHouse restore
    publishes it unless its privacy removal is purged, a user or namespace erasure
    deletes it, and a speaker erasure waits for it.

    Before a head still owed answers above ClickHouse's row, the `purged` privacy removal
    records at its address are read. A head that carries the document id such a record
    names, or was committed before the record entered that state and is not above a
    version the record holds, is confirmed with sequential consistency: while ClickHouse
    holds no row of its address it is not served and stays, until the reconcile of a
    Postgres restore deletes it, and over a row there the newer of the two answers. A
    read that cannot read the records raises.

    With `own_write` the read sees the caller's own acknowledged write on any replica
    (`_first_read`), and under the Postgres authority reads again, with sequential
    consistency, every source with no head and every row newer than its head
    (`_unanswered`)."""
    newest = await _newest(org, namespace, source_uris, include_superseded, ch, own_write=own_write)
    return [
        _hydrate(r) for r in newest.values() if include_superseded or r.get("superseded_at") is None
    ]


# Each mirror suffix at an address's end, with the blanks before it, as
# `addresses.canonical` strips them, in RE2.
_MIRROR_SUFFIXES_RE = rf"(?:\s*{MIRROR_SUFFIX})+$"


async def highest_number(
    org: str,
    namespace: str,
    prefix: str,
    pattern: str,
    group: int,
    *,
    ch: _CHClient | None = None,
) -> int | None:
    """The highest number group `group` (1-based) of the RE2 `pattern` reads from the
    address of any document stored under `prefix` in the namespace, a mirrored copy's
    with its `#<source id>` suffixes stripped first; None when no document is stored under
    it. A key-prefix range read of each address as stored: in canonical form it would
    lose the range. It reads every stored version with no FINAL: numbers only grow, so
    the maximum over every version is the answer. `pattern` is one
    `reference_rules.compile_pattern` accepted, and ClickHouse reads it with the same RE2."""
    row = await (ch or _default_client()).query_one(
        "SELECT max(toUInt64OrZero(extractGroups(replaceRegexpOne(source_uri, "
        "{suffix:String}, ''), {pattern:String})[{group:UInt8}])) AS n, count() AS seen "
        "FROM loom.documents WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(source_uri, {prefix:String}) SETTINGS max_execution_time = 5",
        params={
            "org": org,
            "ns": namespace,
            "prefix": prefix,
            "suffix": _MIRROR_SUFFIXES_RE,
            "pattern": pattern,
            "group": group,
        },
    )
    if row is None or not int(row["seen"]):
        return None
    return int(row["n"])


# What a read that only asks whether a source has a document selects; with the label
# columns, for a namespace the label condition narrows; and for an address judged under a
# target and its shadow (`label_scope.judged_rows`), the entries a capped shadow's row is
# judged by and each row's deletion too.
_SOURCE_VERSION = ("source_uri", "version")
_SOURCE_LABELS = (*_SOURCE_VERSION, *label_scope.DEPENDENT_COLUMNS)
_SOURCE_JUDGED = (*_SOURCE_LABELS, "input_namespaces", "superseded_at")


async def known_uris(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The sources among `source_uris` that have a document, deleted ones included, as
    `get_many_by_uris` finds them but without reading any text: the version of each row
    and head is all it reads, and the label columns too while the label condition leaves
    rows of the namespace out, so a head it leaves out is unknown."""
    if not source_uris:
        return set()
    scope = await label_scope.scope(org, [namespace])
    return set((await _by_label(org, namespace, source_uris, scope, ch))[0])


async def uris_at_address_sha256(
    org: str, namespace: str, address_sha256s: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """The addresses of the namespace's documents, deleted ones included, whose sha256
    (`removal_audit.address_sha256`) is among `address_sha256s`, in one statement: no table
    keys a document by its address hash, so it hashes every row of the namespace. It reads
    every row whatever the label condition hides: its caller (`document_state.stored_at`)
    answers hashes alone, each judged by its address's head under the condition."""
    at = sorted(set(address_sha256s))
    if not at:
        return []
    # `hex` answers upper case: the hashes are upper-cased once, not each row lowered.
    among, params = ch_params.one_of("hex(SHA256(source_uri))", [h.upper() for h in at], "at")
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT source_uri FROM loom.documents"
        f" WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {among}"
        " LIMIT {n:UInt32}",
        {"org": org, "ns": namespace, "n": len(at), **params},
    )
    return [str(r["source_uri"]) for r in rows]


# What a reader that compares a stored reference with a document's head selects: no
# title and no text.
_HEAD_FACTS = (
    "source_uri",
    "version",
    "superseded_at",
    "user_id",
    "doc_id",
    "revision",
    "metadata",
    "tags",
    "blob_path",
    "artifact_sha256",
)


async def head_facts(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it, deleted and user-owned ones
    included, `_HEAD_FACTS` only. Under the Postgres authority the newer of the head and
    the ClickHouse row (`_newest`)."""
    return await _newest(org, namespace, source_uris, True, ch, _HEAD_FACTS)


# What a reader that labels a document it cites selects: its title and metadata, no text,
# and the label columns a serving reader applies `label_scope.admits` to.
_HEAD_LABELS = (
    "source_uri",
    "version",
    "superseded_at",
    "revision",
    "title",
    "tags",
    "metadata",
    *label_scope.DEPENDENT_COLUMNS,
)


async def head_labels(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    include_superseded: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it, `_HEAD_LABELS` only; a
    deleted head is left out unless `include_superseded` (`head_columns`)."""
    return await head_columns(
        org, namespace, source_uris, _HEAD_LABELS, deleted=include_superseded, ch=ch
    )


async def head_columns(
    org: str,
    namespace: str,
    source_uris: list[str],
    columns: Sequence[str],
    *,
    deleted: bool,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it: its address, version and
    `superseded_at`, then `columns`; a deleted head is left out unless `deleted`. Under the
    Postgres authority the newer of the head and the ClickHouse row (`_newest`).
    `own_write` is as in `get_many_by_uris`."""
    selected = tuple(dict.fromkeys(("source_uri", "version", "superseded_at", *columns)))
    newest = await _newest(org, namespace, source_uris, deleted, ch, selected, own_write)
    if deleted:
        return newest
    return {u: r for u, r in newest.items() if r.get("superseded_at") is None}


async def tags_of(
    org: str, namespace: str, source_uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """{address: tags} of `source_uris`: every tag any stored row of the address carries,
    of any version, a deleted one included, as `held_addresses_sql` reads them, so a read
    that holds addresses alone leaves out what a statement leaves out. An address with no
    row is absent. One statement for each list of addresses a parameter carries."""
    client = ch or _default_client()
    out: dict[str, list[str]] = {}
    for part in ch_params.chunks(sorted(set(source_uris))):
        rows = await client.query_all(
            "SELECT source_uri, groupUniqArrayArray(tags) AS tags FROM loom.documents "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_uri IN {uris:Array(String)} GROUP BY source_uri LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "uris": part, "limit": len(part)},
        )
        out.update((str(r["source_uri"]), list(r["tags"] or ())) for r in rows)
    return out


def held_addresses_sql(
    params: dict[str, Any],
    org: str,
    tagged: Collection[tuple[str, str]],
    unread_native: Collection[str],
) -> str:
    """A term over `namespace` and `source_uri` that holds for each address a native
    withhold leaves out, its values set in `params`: an address of a namespace of
    `tagged` that is no copy address and that a stored row of `org` carries the tag of
    that namespace's pair on, or any `source:` tag in a namespace of `unread_native`;
    '' when both are empty. Right over any table that names a document's address: the
    held addresses are those `loom.documents` stores, read as one range of its key per
    namespace and built once a statement. No FINAL: an address that any version row
    tags with a withheld source stays held, which only leaves more out."""
    if not tagged and not unread_native:
        return ""
    params.update(
        wh_org=org,
        wh_native_ns=sorted({namespace for namespace, _ in tagged} | set(unread_native)),
        wh_tagged=sorted(tagged),
        wh_unread_native=sorted(unread_native),
        wh_source=SOURCE_TAG_PREFIX,
    )
    return (
        "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents"
        " WHERE org = {wh_org:String} AND namespace IN {wh_native_ns:Array(String)}"
        f" AND {outside_copies_sql(params)} AND ("
        "arrayExists(t -> has({wh_tagged:Array(Tuple(String, String))}, (namespace, t)), tags)"
        " OR (namespace IN {wh_unread_native:Array(String)}"
        " AND arrayExists(t -> startsWith(t, {wh_source:String}), tags))))"
    )


async def admitted_heads(
    org: str, namespace: str, source_uris: list[str]
) -> dict[str, dict[str, Any]]:
    """`head_labels` less the heads the label condition leaves out: what a read that
    serves a head's existence, revision or labels without its text answers from."""
    if not source_uris:
        return {}
    heads = await head_labels(org, namespace, source_uris)
    return _admitted(heads, namespace, await label_scope.scope(org, [namespace]))


def _admitted(
    rows: dict[str, dict[str, Any]], namespace: str, scope: label_scope.LabelScope
) -> dict[str, dict[str, Any]]:
    """Those of `rows`, read in `namespace` by source, that `scope` keeps; a row without
    the label columns reads as one that carries no removal."""
    return {
        uri: row
        for uri, row in rows.items()
        if label_scope.admits({**row, "namespace": namespace}, scope)
    }


async def label_hidden(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> set[str]:
    """The sources among `source_uris` whose newest row, a deleted one included, the label
    condition leaves out: each answers as missing, at every time. Empty, with no read,
    while the condition leaves no row of the namespace out. `own_write` is as in
    `get_many_by_uris`."""
    if not source_uris:
        return set()
    scope = await label_scope.scope(org, [namespace])
    if not scope.leaves_out(namespace):
        return set()
    return (await _by_label(org, namespace, source_uris, scope, ch, own_write))[1]


async def label_split(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """Each source judged by its address under `namespace`'s target and the target's derived
    shadow, as a keyed memory read judges a key: the newest row under each name, a deleted
    one included, with its version, deletion and label columns alone (its entries among
    them, which a capped shadow's row is judged by), read whatever the label condition
    leaves out; of those, the live rows, else the newest deleted one
    (`label_scope.judged_rows`). The rows the condition keeps of those, by address, and
    apart from them the sources it keeps none of, which answer as missing. A document a
    labelled write stored in the shadow is judged by its row there, not by the tombstone it
    left under the target, which carries that row's own label. For a read that notes the
    rows it keeps (`audit_label.note`): a row the condition keeps for this reader may carry
    a label another reader of the namespace does not read. `own_write` is as in
    `get_many_by_uris`."""
    if not source_uris:
        return {}, set()
    target = target_of(namespace)
    scope = await label_scope.scope(org, [target])
    return await _by_label(org, target, source_uris, scope, ch, own_write, both_names=True)


async def _by_label(
    org: str,
    namespace: str,
    source_uris: list[str],
    scope: label_scope.LabelScope,
    ch: _CHClient | None,
    own_write: bool = False,
    *,
    both_names: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """The sources among `source_uris` that have a document, deleted ones included, split
    into the rows `scope` keeps of those each is judged by, by address, and the sources
    whose judged rows it keeps none of. Under `namespace` alone a source is judged by its
    newest row, whose label columns are read only while `scope` leaves rows of the
    namespace out; with `both_names`, by its newest rows under `namespace`, a target, and
    under its derived shadow (`label_scope.judged_rows`). Each name is read apart, the
    reads sent at once (`_newest`): one statement of `loom.documents`, and under the
    Postgres authority a read of the name's committed heads too, for a head still owed
    above ClickHouse's row a read of the `purged` privacy removal records at its address
    (`_of_purged_documents`), and a second statement of `loom.documents` at sequential
    consistency for a published head newer than the row ClickHouse showed, for a head at
    such a record's address that is matched, gone or at another version, or, with
    `own_write`, for a row no head answers for."""
    names = key_names(namespace) if both_names else [namespace]
    if both_names:
        columns = _SOURCE_JUDGED
    else:
        columns = _SOURCE_LABELS if scope.leaves_out(namespace) else _SOURCE_VERSION
    found = await asyncio.gather(
        *(_newest(org, name, source_uris, True, ch, columns, own_write) for name in names)
    )
    kept: dict[str, list[dict[str, Any]]] = {}
    hidden: set[str] = set()
    for uri in dict.fromkeys(source_uris):
        judged = label_scope.judged_rows(
            [
                {**rows[uri], "namespace": name}
                for name, rows in zip(names, found, strict=True)
                if uri in rows
            ],
            deleted_column="superseded_at",
        )
        admitted = [row for row in judged if label_scope.admits(row, scope)]
        if admitted:
            kept[uri] = admitted
        elif judged:
            hidden.add(uri)
    return kept, hidden


# What a write's label reads of a document it cites, and a read of the document a request
# is served reads of its head: the head's namespace, revision and label columns.
_HEAD_REACH = ("namespace", "revision", "label_set_id", "input_namespaces", "reach_removed")


async def head_reach(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """Each live source's newest row as `get_many_by_uris` finds it with `own_write`,
    `_HEAD_REACH` only, no text (`head_columns`). A write's label reads the documents it
    cites, so each statement is a decision statement."""
    with query_step_tag("label_heads"), decision_reads():
        return await head_columns(
            org, namespace, source_uris, _HEAD_REACH, deleted=False, own_write=True, ch=ch
        )


_SOURCE_METADATA = (
    "source_uri",
    "version",
    "superseded_at",
    "access_json",
    "tags",
    "blob_erased_at",
)


async def ordinary_live_source_uris(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> set[str]:
    """Live sources that need only the caller's namespace grant."""
    newest = await _newest(org, namespace, source_uris, False, ch, _SOURCE_METADATA)
    return {
        uri
        for uri, row in newest.items()
        if row.get("superseded_at") is None
        and not row.get("access_json")
        and not any(tag.startswith("source-id:") for tag in row.get("tags") or [])
        and row.get("blob_erased_at") is None
    }


async def _of_purged_documents(
    org: str, namespace: str, owed: Mapping[str, int], ch: _CHClient | None
) -> list[str]:
    """Of `owed`, source to version of the heads still owed above ClickHouse's row, the
    sources a document read confirms before it answers one. Those a privacy removal
    record in state `purged` matches as the reconcile of a Postgres restore matches a
    head (`pg_documents.purged_heads`, answered `named` or `timed`); a head answered as
    neither was written above the version its record holds. And those at the address of
    such a record that are gone, or at another version, when read again: the first read
    no longer answers for them. One ClickHouse read of the records at these addresses of
    the caller's org and namespace (`document_removals.purges`), and Postgres only at an
    address a record names. A read that fails raises."""
    from server.knowledge.store import pg_documents

    if not owed:
        return []
    at = {sha256_text(uri): uri for uri in owed}
    records = [
        (at[address], doc_id, below, entered)
        for _, _, address, doc_id, below, entered in await document_removals.purges(
            [(org, namespace, address) for address in at], ch=ch
        )
    ]
    if not records:
        return []
    answered = await pg_documents.purged_heads(org, namespace, records)
    matched = {u for u, (_, named, timed) in answered.items() if named or timed}
    rest = sorted({u for u, _, _, _ in records} - matched)
    still = await pg_documents.heads(org, namespace, rest, columns=_SOURCE_VERSION) if rest else {}
    moved = {u for u in rest if u not in still or int(still[u].row["version"]) != owed[u]}
    return sorted(matched | moved)


async def _newest(
    org: str,
    namespace: str,
    source_uris: list[str],
    include_superseded: bool,
    ch: _CHClient | None,
    columns: tuple[str, ...] = (),
    own_write: bool = False,
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it. With `columns` a row holds
    those columns alone (`source_uri` and `version` among them). A head still owed above
    ClickHouse's row (the first statement's, or the one read with sequential consistency
    where an own-write read reads its source again, `_unanswered`) that a `purged`
    privacy removal record matches (`_of_purged_documents`) is confirmed with sequential
    consistency and, while ClickHouse holds no row of its address, is not served. No read
    deletes a head."""
    from server.core import pg

    if not source_uris:
        return {}
    if not pg.enabled():
        with _first_read(own_write, postgres=False):
            rows = await _read(org, namespace, source_uris, include_superseded, ch, columns)
        return {str(r["source_uri"]): r for r in rows}
    from server.knowledge.store import document_text, pg_documents

    texts = [c for c in columns or TEXT_FIELDS if c in document_text.TEXT_COLUMNS]
    at_head = tuple(c for c in columns if c not in document_text.TEXT_COLUMNS)
    heads = await pg_documents.heads(org, namespace, source_uris, columns=at_head)
    with _first_read(own_write, postgres=True):
        rows = await _read(org, namespace, source_uris, True, ch, columns)
    newest = {r["source_uri"]: r for r in rows}
    # A head that owes nothing is published: a replica showing nothing at its version is
    # behind, or ClickHouse holds no row of that version (one restored to an earlier
    # point, or erased by a build that keeps no heads, which leaves older writers' rows).
    # Confirmed with sequential consistency, then left out of the answer: the head stays
    # for the reconcile after a ClickHouse restore to publish, unless its privacy removal
    # is purged, or a user or namespace erasure to delete; a speaker erasure waits for it.
    unbacked = [
        u
        for u, h in heads.items()
        if not h.owed and int(newest.get(u, {}).get("version", 0)) < int(h.row["version"])
    ]
    again = _unanswered(own_write, newest, heads)
    owed = {
        u: int(h.row["version"])
        for u, h in heads.items()
        if h.owed and int(newest.get(u, {}).get("version", 0)) < int(h.row["version"])
    }
    purged = await _of_purged_documents(org, namespace, owed, ch)
    if unbacked or again or purged:
        with sequential_reads():
            confirmed = {
                r["source_uri"]: r
                for r in await _read(org, namespace, unbacked + again + purged, True, ch, columns)
            }
        _adopt(newest, again, confirmed)
        # A source of an own-write read whose first statement showed a row above its head:
        # the row read with sequential consistency decides whether the head is owed above it.
        late = {
            u: int(heads[u].row["version"])
            for u in again
            if u in heads
            and heads[u].owed
            and int(confirmed.get(u, {}).get("version", 0)) < int(heads[u].row["version"])
        }
        purged += await _of_purged_documents(org, namespace, late, ch)
        for uri in unbacked:
            got = confirmed.get(uri)
            if got is not None and int(got["version"]) >= int(heads[uri].row["version"]):
                newest[uri] = got
                continue
            heads.pop(uri)
            if got is not None:
                newest[uri] = got
            else:
                newest.pop(uri, None)
        # A purged document's head is left out only while ClickHouse holds no row of its
        # address: the purge leaves none, so a row there is a later document's, and the
        # head above it, which may be its delete, answers as any head does.
        for uri in purged:
            if uri in confirmed:
                newest[uri] = confirmed[uri]
            else:
                heads.pop(uri)
                newest.pop(uri, None)
    if texts:
        await _head_texts(org, namespace, heads, newest, texts, ch, columns)
    for uri, head in heads.items():
        # At one version ClickHouse's copy answers: it differs only by a stamp made in
        # place (an older build's erasure tombstone, an erased original), and by a name
        # a user erasure replaced, which the head answers (`_erased_names`).
        if uri not in newest or int(newest[uri]["version"]) < int(head.row["version"]):
            newest[uri] = head.row
        elif int(newest[uri]["version"]) == int(head.row["version"]):
            newest[uri] = _erased_names(newest[uri], head.row)
    return newest


async def _head_texts(
    org: str,
    namespace: str,
    heads: dict[str, Any],
    newest: dict[str, dict[str, Any]],
    texts: list[str],
    ch: _CHClient | None,
    columns: tuple[str, ...],
) -> None:
    """The text `texts` of each head newer than ClickHouse's row, which serves its source:
    such a head owes ClickHouse its commit, so its delivery holds the text
    (`document_text.text_at`). A head whose text the read left out was published and
    moved on, or taken back, since its read: its source is answered as one with no head,
    from ClickHouse's newest row read with sequential consistency, or not at all."""
    from server.knowledge.store import document_text, pg_documents

    serving = {
        u: (int(h.row["version"]), h.owed)
        for u, h in heads.items()
        if u not in newest or int(newest[u]["version"]) < int(h.row["version"])
    }
    if not serving:
        return
    got = await document_text.text_at(org, namespace, serving, columns=tuple(texts), ch=ch)
    gone = [u for u in serving if u not in got]
    for uri, text in got.items():
        heads[uri] = pg_documents.Head({**heads[uri].row, **text}, heads[uri].owed)
    if not gone:
        return
    with sequential_reads():
        again = {r["source_uri"]: r for r in await _read(org, namespace, gone, True, ch, columns)}
    for uri in gone:
        heads.pop(uri)
        if uri in again:
            newest[uri] = again[uri]
        else:
            newest.pop(uri, None)


async def follow_newest(
    org: str, namespace: str, read: Mapping[str, int], ch: _CHClient | None
) -> tuple[set[str], set[str]]:
    """Point each head of `read` (source -> the version its caller read) at ClickHouse's
    newest row of its source, read whole with sequential consistency
    (`pg_documents.follow_clickhouse`); a head whose source ClickHouse holds no row of is
    dropped (`pg_documents.drop_unbacked`). The reconcile's steps call it under their
    journal path. The sources moved, and the sources whose head it dropped."""
    from server.knowledge.store import pg_documents

    with sequential_reads():
        rows = {r["source_uri"]: r for r in await _read(org, namespace, sorted(read), True, ch)}
    dropped: set[str] = set()
    for uri in sorted(set(read) - set(rows)):
        if await pg_documents.drop_unbacked(org, namespace, uri, read[uri]):
            dropped.add(uri)
    moved = await pg_documents.follow_clickhouse(
        org, namespace, {u: (read[u], rows[u]) for u in rows}
    )
    return moved, dropped


def _erased_names(row: dict[str, Any], head: Mapping[str, Any]) -> dict[str, Any]:
    """`row`, ClickHouse's copy at the head's version, with ERASED in each person column
    (`PERSON_COLUMNS`) the head holds it in. A user erasure rewrites the head before
    ClickHouse, and a replica read without sequential consistency may not hold that
    rewrite yet: a write would store the name again."""
    erased = {c: ERASED for c in PERSON_COLUMNS if c in row and head.get(c) == ERASED}
    return {**row, **erased} if erased else row


def _first_read(own_write: bool, *, postgres: bool) -> AbstractContextManager[None]:
    """The scope of a document read's first ClickHouse statement. An `own_write` read
    sees the caller's own acknowledged write on any replica: under the ClickHouse
    authority it reads with sequential consistency; under the Postgres authority the
    source's head answers for the write, so it reads without, inside a caller's
    sequential scope too, and a source no head answers for is read again: by a read of
    rows every source with no head and every row newer than its head (`_unanswered`),
    by a read of heads alone the live sources with no head (`_headless`)."""
    if not own_write:
        return nullcontext()
    return plain_reads() if postgres else own_write_reads()


def _unanswered(
    own_write: bool, newest: Mapping[str, Mapping[str, Any]], heads: Mapping[str, Any]
) -> list[str]:
    """The sources of a read's first statement that no head answers for, which an
    own-write read of rows under the Postgres authority reads again with sequential
    consistency: a source with no head, live or deleted, and one whose ClickHouse row
    is newer than its head. A lagging replica may still show such a row erased, taken
    back, or with a name a user erasure replaced in place, and a write under the
    source's claim stores what it reads. A source the first statement did not find
    stays missing. Empty for a read that is no own write."""
    if not own_write:
        return []
    return [
        uri
        for uri, row in newest.items()
        if uri not in heads or int(row["version"]) > int(heads[uri].row["version"])
    ]


def _headless(own_write: bool, live: Iterable[str], heads: Collection[str]) -> list[str]:
    """The live sources no head backs, which an own-write read of heads alone
    (`revision_heads`, `document_heads`) under the Postgres authority reads again with
    sequential consistency: a lagging replica may still show one erased or taken back.
    Without a head a source only moves toward deleted, absent or an earlier row, so a
    stale deleted or absent answer is left as missing there; the read of rows reads a
    deleted one again too (`_unanswered`)."""
    if not own_write:
        return []
    return [uri for uri in live if uri not in heads]


def _adopt(newest: dict[str, Any], uris: list[str], confirmed: Mapping[str, Any]) -> None:
    """Each of `uris` as the read with sequential consistency found it, or dropped."""
    for uri in uris:
        if uri in confirmed:
            newest[uri] = confirmed[uri]
        else:
            newest.pop(uri)


async def _read(
    org: str,
    namespace: str,
    source_uris: list[str],
    include_superseded: bool,
    ch: _CHClient | None,
    columns: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """The sources' latest loom.documents rows in ClickHouse (only live ones unless
    `include_superseded`); with `columns`, those columns alone."""
    ch = ch or _default_client()
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "source_uri IN {uris:Array(String)}",
    ]
    if not include_superseded:
        where.append("superseded_at IS NULL")
    projection = (
        ", ".join(columns)
        if columns
        else """org, namespace, source_uri, doc_id, title, description, content,
               tags, metadata, version, superseded_at, ingested_at, blob_path, blob_size,
               toString(blob_content_type) AS blob_content_type,
               original_filename, content_sha256, blob_erased_at,
               agent, user_id, session_id, actor, toString(source_class) AS source_class,
               toString(author_kind) AS author_kind,
               toString(evidence_class) AS evidence_class,
               revision, toString(format) AS format, artifact_sha256, parser, coverage,
               ingestion_id, access_json, auto_anchors_off, hidden_checked, hidden_json,
               hidden_visible, hidden_visible_by, hidden_visible_at, hidden_reviewed,
               check_off, protected_by, protected_at, protected_channel, change_note,
               published_by, input_namespaces, label_set_id, reach_removed,
               derived_from_run, unfurl_json"""
    )
    return await ch.query_all(
        f"""
        SELECT {projection}
        FROM loom.documents FINAL
        WHERE {" AND ".join(where)}
        """,
        params={"org": org, "ns": namespace, "uris": source_uris},
    )


async def live_versions(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    every_reader: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Each source's live document version, in one read of each source's version
    only, not its content; a source with no live document is absent. With
    `every_reader`, so is one whose live document carries a removal entry: what is
    taken from a document once and served to every reader of the namespace is taken
    only from one each of them reads."""
    if not source_uris:
        return {}
    ch = ch or _default_client()
    removed = " AND empty(reach_removed)" if every_reader else ""
    rows = await ch.query_all(
        "SELECT source_uri, version FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        f" AND source_uri IN {{uris:Array(String)}} AND superseded_at IS NULL{removed}"
        " LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "uris": source_uris, "n": len(source_uris)},
    )
    return {str(r["source_uri"]): int(r["version"]) for r in rows}


class PageDocument(TypedDict):
    """What a page of search hits reads of one live document: its address and title,
    the text its `metadata` holds under `source_link` and `source_modified_at` ('' for
    none, unchecked: a hit serves them through `source_fields.served`), who wrote it,
    its `metadata`, its version and content hash (which decide whether its parse record
    is current), its tags, format and source class (where its text is changed and how
    far to trust it, for a read that has no hit to carry them), who protected it, and its
    text's revision, hidden spans and the passages a person shows to agents (where a
    hit's text, when cut from that revision, sits in the text a read serves)."""

    namespace: str
    source_uri: str
    title: str
    source_link: str
    source_modified_at: str
    actor: str
    metadata: str
    version: int
    content_sha256: str
    tags: list[str]
    format: str
    source_class: str
    protected_by: str  # who protected it; '' for none
    revision: int
    hidden_json: str
    hidden_visible: tuple[str, ...]


async def page_documents(
    org: str, addresses: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[PageDocument]:
    """The live documents at these `(namespace, source_uri)` addresses, in keyed reads
    of a form field's worth of addresses each (one for a page of search hits): each
    address is one point of the sort key, and no document text is read. No address, no
    read."""
    wanted = sorted(set(addresses))
    if not wanted:
        return []
    params: dict[str, Any] = {"org": org, "addresses": wanted}
    names = await label_scope.where(params, org=org, targets={ns for ns, _ in wanted})
    # No LIMIT: the addresses bound the answer at one live row each, and with a LIMIT
    # ClickHouse reads the wide columns in a second pass over the same granules.
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT namespace, source_uri, title, source_link, "
        "JSONExtractString(metadata, 'source_modified_at') AS source_modified_at, "
        "actor, metadata, version, content_sha256, tags, format, source_class, protected_by, "
        "revision, hidden_json, hidden_visible "
        "FROM loom.documents FINAL "
        "WHERE org = {org:String} "
        "AND (namespace, source_uri) IN {addresses:Array(Tuple(String, String))} "
        f"AND {names} AND superseded_at IS NULL",
        params,
        "addresses",
    )
    return [
        PageDocument(
            namespace=str(r["namespace"]),
            source_uri=str(r["source_uri"]),
            title=str(r.get("title") or ""),
            source_link=str(r.get("source_link") or ""),
            source_modified_at=str(r.get("source_modified_at") or ""),
            actor=str(r.get("actor") or ""),
            metadata=str(r.get("metadata") or ""),
            version=int(r.get("version") or 0),
            content_sha256=hash_text(r.get("content_sha256")),
            tags=[str(t) for t in r.get("tags") or ()],
            format=str(r.get("format") or ""),
            source_class=str(r.get("source_class") or ""),
            protected_by=str(r.get("protected_by") or ""),
            revision=int(r.get("revision") or 0),
            hidden_json=str(r.get("hidden_json") or ""),
            hidden_visible=tuple(str(p) for p in r.get("hidden_visible") or ()),
        )
        for r in rows
    ]


async def set_members(
    org: str, addresses: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """What a document set holds of the live documents at these `(namespace,
    source_uri)` addresses: `title`, `tags`, `source_link` and the creation time its
    metadata records (`created`, '' for none), in keyed reads as `page_documents` makes
    them. No text and no other metadata is read."""
    wanted = sorted(set(addresses))
    if not wanted:
        return []
    params: dict[str, Any] = {"org": org, "addresses": wanted}
    names = await label_scope.where(params, org=org, targets={ns for ns, _ in wanted})
    # No LIMIT: the addresses bound the answer at one live row each.
    return await query_all_sliced(
        ch or _default_client(),
        "SELECT namespace, source_uri, title, tags, source_link, "
        f"JSONExtractString(metadata, '{CREATED_KEY}') AS created "
        "FROM loom.documents FINAL "
        "WHERE org = {org:String} "
        "AND (namespace, source_uri) IN {addresses:Array(Tuple(String, String))} "
        f"AND {names} AND superseded_at IS NULL",
        params,
        "addresses",
    )


class SectionSlice(NamedTuple):
    """A section's stored text, its document's hidden spans (`hidden_json`, offsets into
    the whole text) and the passages a person shows to agents (`hidden_visible`)."""

    body: str
    hidden_json: str
    hidden_visible: tuple[str, ...]


async def section_slice(
    org: str, namespace: str, source_uri: str, start: int, end: int, *, ch: _CHClient | None = None
) -> SectionSlice | None:
    """The live document's text from code point `start` to `end` (a section's parse
    offsets), without the rest of its text, and its hidden marks; None when no document
    is live. Under the Postgres authority the text of the head's version is sliced
    (`_head_slice`), and a source with no head reads as not live."""
    from server.core import pg

    if pg.enabled():
        return await _head_slice(org, namespace, source_uri, start, end, ch)
    params: dict[str, Any] = {
        "org": org,
        "uri": source_uri,
        "start": start,
        "n": max(end - start, 0),
    }
    names = await label_scope.where(params, org=org, targets=[namespace])
    # No LIMIT: the key bounds the answer at one live row, as in `page_documents`.
    rows = await (ch or _default_client()).query_all(
        "SELECT substringUTF8(content, {start:UInt32} + 1, {n:UInt32}) AS body, hidden_json, "
        "hidden_visible "
        "FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} AND source_uri = {{uri:String}} "
        "AND superseded_at IS NULL",
        params=params,
    )
    if not rows:
        return None
    row = rows[0]
    return SectionSlice(str(row["body"]), str(row["hidden_json"]), tuple(row["hidden_visible"]))


async def _head_slice(
    org: str, namespace: str, source_uri: str, start: int, end: int, ch: _CHClient | None
) -> SectionSlice | None:
    """`section_slice` under the Postgres authority: the live head, then the text of its
    version (`document_text.text_at`). A head whose text the read left out was published
    and moved on, or taken back, when it was owed, and is read once more; one that owed
    nothing is one ClickHouse holds no row of at its version, which the read leaves out
    and in place, as `_newest` does."""
    from server.knowledge.store import document_text, pg_documents

    for _ in range(2):
        heads = await pg_documents.heads(
            org,
            namespace,
            [source_uri],
            columns=("source_uri", "version", "superseded_at", *label_scope.DEPENDENT_COLUMNS),
        )
        head = heads.get(source_uri)
        if head is None or head.row.get("superseded_at") is not None:
            return None
        if not await label_scope.admits_row(org, namespace, {**head.row, "namespace": namespace}):
            return None
        version = int(head.row["version"])
        got = await document_text.text_at(
            org,
            namespace,
            {source_uri: (version, head.owed)},
            columns=("content", "hidden_json", "hidden_visible"),
            ch=ch,
        )
        text = got.get(source_uri)
        if text is not None:
            body = str(text.get("content") or "")[start:end]
            return SectionSlice(
                body, str(text.get("hidden_json") or ""), tuple(text.get("hidden_visible") or ())
            )
        if not head.owed:
            return None
    return None


class ProtectedDoc(NamedTuple):
    """A live document a person protected."""

    namespace: str
    source_uri: str
    protected_by: str
    protected_at: datetime | None


async def protected_in(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> ProtectedDoc | None:
    """The first live protected document of `namespaces`, in address order; None when none
    is. The candidates come from the namespaces' key ranges of one narrow column, then
    FINAL reads only their keys and keeps a document whose newest version is live and
    still protected."""
    if not namespaces:
        return None
    where = "org = {org:String} AND namespace IN {nss:Array(String)} AND protected_by != ''"
    row = await (ch or _default_client()).query_one(
        "SELECT namespace, source_uri, protected_by, protected_at FROM loom.documents FINAL"
        " WHERE superseded_at IS NULL"
        f"{keyed_by_index('loom.documents', 'namespace, source_uri', where)}"
        " ORDER BY namespace, source_uri LIMIT 1",
        {"org": org, "nss": sorted(set(namespaces))},
    )
    if row is None:
        return None
    return ProtectedDoc(
        str(row["namespace"]), str(row["source_uri"]), str(row["protected_by"]), row["protected_at"]
    )


async def holds_protected(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether a version of a document of the namespace was protected: one narrow column of
    its key range, without FINAL (a protection removed since reads as held, which only a
    note answers)."""
    row = await (ch or _default_client()).query_one(
        "SELECT 1 FROM loom.documents WHERE org = {org:String} AND namespace = {ns:String}"
        " AND protected_by != '' LIMIT 1",
        {"org": org, "ns": namespace},
    )
    return row is not None


class Protection(NamedTuple):
    """Who protected a document and when; '' and None when no one did."""

    protected_by: str
    protected_at: datetime | None


_PROTECTION = ("source_uri", "version", "protected_by", "protected_at")


async def protections(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, Protection]:
    """The protection of each source's newest document, deleted ones included, as
    `get_many_by_uris` finds it with `own_write` (the latest write any replica
    acknowledged, as a write's review reads it), reading no text. A source with no
    document is absent."""
    newest = await _newest(org, namespace, source_uris, True, ch, _PROTECTION, own_write=True)
    return {
        uri: Protection(str(r.get("protected_by") or ""), r.get("protected_at"))
        for uri, r in newest.items()
    }


class StoredCopy(NamedTuple):
    """What a comparison reads of one live document under an address prefix: its
    address, who wrote it, and the revision, link, commit, creation date and path facet
    levels its `metadata` names (`source_revision`, `source_link`, `repo_commit`,
    `source_created_at`, `repo_path_segments`; '' for none)."""

    source_uri: str
    actor: str
    revision: str
    link: str
    commit: str
    created: str = ""
    path_segments: str = ""


# One page of the live documents of a namespace whose address starts with a prefix,
# whoever wrote them, in address order past a bound: one range of the sort key.
_UNDER = (
    "FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND startsWith(source_uri, {prefix:String}) AND source_uri > {after:String} "
    "AND superseded_at IS NULL "
    "ORDER BY source_uri LIMIT {limit:UInt32}"
)


async def copies_under(
    org: str,
    namespace: str,
    prefix: str,
    after: str,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[StoredCopy]:
    """One page of the live documents of `namespace` whose address starts with
    `prefix`, whoever wrote them, in address order past `after`, at most `limit`: one
    range of the sort key, and no document text is read."""
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, actor, "
        "JSONExtractString(metadata, 'source_revision') AS source_revision, "
        "source_link AS link, "
        "JSONExtractString(metadata, 'repo_commit') AS commit, "
        "JSONExtractString(metadata, 'source_created_at') AS created, "
        "JSONExtractString(metadata, 'repo_path_segments') AS path_segments " + _UNDER,
        params={"org": org, "ns": namespace, "prefix": prefix, "after": after, "limit": limit},
    )
    return [
        StoredCopy(
            source_uri=str(r["source_uri"]),
            actor=str(r.get("actor") or ""),
            revision=str(r.get("source_revision") or ""),
            link=str(r.get("link") or ""),
            commit=str(r.get("commit") or ""),
            created=str(r.get("created") or ""),
            path_segments=str(r.get("path_segments") or ""),
        )
        for r in rows
    ]


class StoredFields(NamedTuple):
    """What a writer that rebuilds whole documents compares of one live document under
    an address prefix, besides its text: its address, who wrote it, the title,
    description, tags and `metadata` a write sets, and its live revision, which a
    retirement names so that it deletes nothing another write stored since the read."""

    source_uri: str
    actor: str
    title: str
    description: str
    tags: tuple[str, ...]
    metadata: str
    revision: int = 0


async def fields_under(
    org: str,
    namespace: str,
    prefix: str,
    after: str,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[StoredFields]:
    """One page of the live documents under `prefix`, as `copies_under` pages them, each
    with the fields a write sets beside its text rather than the keys of its `metadata`:
    no document text is read. A decision statement: the page decides which documents a
    writer that rebuilds them retires."""
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, actor, title, description, tags, metadata, revision " + _UNDER,
        params={"org": org, "ns": namespace, "prefix": prefix, "after": after, "limit": limit},
        settings=decision_settings(),
    )
    return [
        StoredFields(
            source_uri=str(r["source_uri"]),
            actor=str(r.get("actor") or ""),
            title=str(r.get("title") or ""),
            description=str(r.get("description") or ""),
            tags=tuple(str(t) for t in r.get("tags") or ()),
            metadata=str(r.get("metadata") or ""),
            revision=int(r.get("revision") or 0),
        )
        for r in rows
    ]


async def written_outside(
    org: str,
    namespace: str,
    prefix: str,
    keep: str,
    actor: str,
    after: str,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[str]:
    """One page of the addresses of the live documents of `namespace` that `actor` wrote
    under `prefix` and not under `keep` ('' keeps nothing), in address order past
    `after`, at most `limit`. The range of the sort key under `prefix` is read without
    the range under `keep`, and no document text is read. `actor` and `superseded_at`
    are read from each address's newest version, so a retired document and one another
    writer took over are not returned."""
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(source_uri, {prefix:String}) "
        "AND ({keep:String} = '' OR NOT startsWith(source_uri, {keep:String})) "
        "AND source_uri > {after:String} "
        "AND superseded_at IS NULL AND actor = {actor:String} "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "prefix": prefix,
            "keep": keep,
            "actor": actor,
            "after": after,
            "limit": limit,
        },
    )
    return [str(r["source_uri"]) for r in rows]


class RevisionHead(NamedTuple):
    """A live document's identifiers: its revision, its row version and the UTF-8 bytes
    of its stored text."""

    revision: int
    version: int
    text_bytes: int


async def revision_heads(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    own_write: bool = False,
    hidden: Collection[str] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, RevisionHead]:
    """Each source's live document as a `RevisionHead`, read without its text; a source
    with no live document, or whose newest row the label condition leaves out
    (`label_hidden`), is absent. `hidden` is that set when the caller already read it
    over `source_uris`, so it is not read again.

    Under the Postgres authority the newer of the source's head and its latest
    ClickHouse row answers, as in `get_many_by_uris`, so a commit ClickHouse does not
    have yet counts. A head whose text Postgres keeps in base64 is measured larger than
    it is. A head is not confirmed against ClickHouse here: one that owes nothing
    answers though ClickHouse holds no row at its version. `own_write` is as in
    `get_many_by_uris`."""
    from server.core import pg

    if not source_uris:
        return {}
    ch = ch or _default_client()
    authority = pg.enabled()
    with _first_read(own_write, postgres=authority):
        newest = await _revision_rows(ch, org, namespace, source_uris, authority)
    if authority:
        from server.knowledge.store import pg_documents

        heads = await pg_documents.head_revisions(
            org, namespace, {u: newest[u][0].version if u in newest else 0 for u in source_uris}
        )
        for uri, head in heads.items():
            # At one version ClickHouse's copy answers, as in `get_many_by_uris`.
            if uri not in newest or newest[uri][0].version < head.version:
                newest[uri] = (
                    RevisionHead(head.revision, head.version, head.text_bytes),
                    head.deleted,
                )
        live = (u for u, (_, deleted) in newest.items() if not deleted)
        headless = _headless(own_write, live, heads)
        if headless:
            with sequential_reads():
                confirmed = await _revision_rows(ch, org, namespace, headless, authority)
            _adopt(newest, headless, confirmed)
    found = {uri: head for uri, (head, deleted) in newest.items() if not deleted}
    if hidden is None:
        hidden = await label_hidden(org, namespace, list(found), own_write=own_write, ch=ch)
    return {uri: head for uri, head in found.items() if uri not in hidden}


async def _revision_rows(
    ch: _CHClient, org: str, namespace: str, uris: list[str], authority: bool
) -> dict[str, tuple[RevisionHead, bool]]:
    """Each source's latest loom.documents row as a `RevisionHead` and whether it is
    deleted; under the ClickHouse authority live rows alone."""
    # `content.size` is length(content) read from the size stream; FINAL skips that
    # rewrite of length() and would read every document's text.
    rows = await ch.query_all(
        "SELECT source_uri, version, revision, content.size AS text_bytes,"
        " superseded_at IS NOT NULL AS deleted FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri IN {uris:Array(String)}"
        + ("" if authority else " AND superseded_at IS NULL")
        + " LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "uris": uris, "n": len(uris)},
    )
    return {
        str(r["source_uri"]): (
            RevisionHead(int(r["revision"]), int(r["version"]), int(r["text_bytes"])),
            bool(r["deleted"]),
        )
        for r in rows
    }


class DocumentHead(NamedTuple):
    """A document's row version, its stored `content_sha256` ('' on a row stored
    without one), the user it belongs to ('-' for the namespace's own), the revision
    its text was last written as and whether the head is a deleted one, which only a
    read that asks for deleted heads returns."""

    version: int
    content_sha256: str
    user_id: str
    revision: int
    deleted: bool = False


async def document_heads(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    deleted: bool = False,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, DocumentHead]:
    """Each source's live document as a `DocumentHead`, read without its title or text;
    a source with no live document is absent. With `deleted`, a source whose head is
    deleted is returned too, marked, and only a source with no row is absent.

    Under the Postgres authority the newer of the source's head and its latest
    ClickHouse row answers, as in `revision_heads`, so a commit ClickHouse does not
    have yet counts, and Postgres reads the row of such a head alone. A head is not
    confirmed against ClickHouse here: one that owes nothing answers though ClickHouse
    holds no row at its version. `own_write` is as in `get_many_by_uris`."""
    from server.core import pg

    if not source_uris:
        return {}
    ch = ch or _default_client()
    authority = pg.enabled()
    with _first_read(own_write, postgres=authority):
        newest = await _head_rows(ch, org, namespace, source_uris, authority or deleted)
    if authority:
        from server.knowledge.store import pg_documents

        heads = await pg_documents.head_hashes(
            org, namespace, {u: newest[u].version if u in newest else 0 for u in source_uris}
        )
        for uri, head in heads.items():
            # At one version ClickHouse's copy answers, as in `get_many_by_uris`.
            if uri not in newest or newest[uri].version < head.version:
                newest[uri] = DocumentHead(
                    head.version, head.content_sha256, head.user_id, head.revision, head.deleted
                )
        live = (u for u, head in newest.items() if not head.deleted)
        headless = _headless(own_write, live, heads)
        if headless:
            with sequential_reads():
                confirmed = await _head_rows(ch, org, namespace, headless, True)
            _adopt(newest, headless, confirmed)
    return {uri: head for uri, head in newest.items() if deleted or not head.deleted}


async def _head_rows(
    ch: _CHClient, org: str, namespace: str, uris: list[str], deleted: bool
) -> dict[str, DocumentHead]:
    """Each source's latest loom.documents row as a `DocumentHead`; live rows alone
    unless `deleted`."""
    rows = await ch.query_all(
        "SELECT source_uri, version, content_sha256, user_id, revision,"
        " superseded_at IS NOT NULL AS deleted FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri IN {uris:Array(String)}"
        + ("" if deleted else " AND superseded_at IS NULL")
        + " LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "uris": uris, "n": len(uris)},
    )
    return {
        str(r["source_uri"]): DocumentHead(
            int(r["version"]),
            hash_text(r["content_sha256"]),
            str(r["user_id"]),
            int(r["revision"]),
            bool(r["deleted"]),
        )
        for r in rows
    }


async def committed_lists(org: str, namespace: str, source_uris: list[str]) -> dict[str, str]:
    """Each source's permission list as its committed head holds it under the Postgres
    authority, a commit ClickHouse has not published yet included; empty under the
    ClickHouse authority, where a sequential read of the rows is already current."""
    from server.core import pg

    if not pg.enabled():
        return {}
    from server.knowledge.store import pg_documents

    return await pg_documents.head_lists(org, namespace, source_uris)


async def publications_owed(
    org: str, namespace: str, uri_suffix: str
) -> Literal["parked", "owed", ""]:
    """Whether a commit of the namespace's documents whose address ends in `uri_suffix`
    still waits on its publication to ClickHouse, under the Postgres authority:
    `parked`, `owed` or "" (`pg_documents.owed_ending`); "" under the ClickHouse
    authority."""
    from server.core import pg

    if not pg.enabled():
        return ""
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_ending(org, namespace, uri_suffix)


async def copies_owed(
    org: str,
    namespace: str,
    prefix: str,
    actor: str,
    after: str,
    limit: int,
    *,
    tombstones: bool = False,
) -> list[str]:
    """The addresses under `prefix` whose newest commit, written by `actor`, still waits
    on its publication to ClickHouse under the Postgres authority, live ones only unless
    `tombstones` (`pg_documents.owed_heads`); none under the ClickHouse authority, where
    a write lands before it answers."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_heads(
        org, namespace, prefix, actor, after, limit, tombstones=tombstones
    )


async def prefixes_owed(org: str, namespace: str, prefixes: list[str], actor: str) -> set[str]:
    """Which of `prefixes` hold an address whose live newest commit, written by `actor`,
    still waits on its publication to ClickHouse under the Postgres authority, in one
    statement (`pg_documents.owed_prefixes`); none under the ClickHouse authority."""
    from server.core import pg

    if not pg.enabled() or not prefixes:
        return set()
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_prefixes(org, namespace, prefixes, actor)


async def heads_owed_in(org: str, namespace: str, *, limit: int) -> list[tuple[str, int, bool]]:
    """(address, revision, deleted) of the namespace's heads, any writer, whose newest
    commit still waits on its publication to ClickHouse under the Postgres authority
    (`pg_documents.owed_heads_in`); none under the ClickHouse authority, where a write
    lands before it answers."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_heads_in(org, namespace, limit=limit)


async def copies_owed_at(org: str, namespace: str, uris: list[str], actor: str) -> list[str]:
    """Which of `uris`, in address order, have a live newest commit written by `actor`
    that still waits on its publication to ClickHouse under the Postgres authority
    (`pg_documents.owed_heads_at`); none under the ClickHouse authority."""
    from server.core import pg

    if not pg.enabled() or not uris:
        return []
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_heads_at(org, namespace, uris, actor)


async def heads_owed_at(org: str, namespace: str, uris: Collection[str]) -> set[str]:
    """Which of `uris` have a head, any writer's, whose own delivery to ClickHouse is owed
    or parked under the Postgres authority (`pg_documents.heads`): ClickHouse still
    serves an older version there. None under the ClickHouse authority, where a write
    lands before it answers."""
    from server.core import pg

    if not pg.enabled() or not uris:
        return set()
    from server.knowledge.store import pg_documents

    heads = await pg_documents.heads(org, namespace, list(uris), columns=_SOURCE_VERSION)
    return {uri for uri, head in heads.items() if head.owed}


async def head_versions(org: str, namespace: str, uris: Collection[str]) -> dict[str, int]:
    """The version of the head of each of `uris` under the Postgres authority
    (`pg_documents.heads`), live or deleted, owed to ClickHouse or not, read without a
    title or text; a source with no head is absent. None under the ClickHouse authority,
    where a source has no head."""
    from server.core import pg

    if not pg.enabled() or not uris:
        return {}
    from server.knowledge.store import pg_documents

    heads = await pg_documents.heads(org, namespace, list(uris), columns=_SOURCE_VERSION)
    return {uri: int(head.row["version"]) for uri, head in heads.items()}


class DocumentOwnerRow(TypedDict):
    """A document's address, whether it is retired, what decides where its text is
    changed (`text_owner`), and who protected it, which decides whether an agent may."""

    namespace: str
    source_uri: str
    superseded_at: datetime | None
    tags: list[str]
    # `imported` or `external` for text copied from outside Loom or read live.
    source_class: str
    # What the document's `metadata` holds under `source_link` and `source_modified_at`,
    # '' for none: unchecked, so a read serves them through `source_fields.served`.
    source_link: str
    source_modified_at: str
    # Who wrote it and how: `metadata`'s `source_name` and `repo_path` ('' for none), and
    # its `loom_code_doc` object as JSON ('' for none), stand for its metadata; with the
    # hash of its text they say whether its live text is the text Loom drafted from code.
    actor: str
    format: str
    ingestion_id: str
    source_name: str
    repo_path: str
    code_doc_meta: str
    content_sha256: str
    # Who protected the document; '' for no one.
    protected_by: str
    # A source's copy listed at the address it is served at: the address it is stored at,
    # which its marks are kept under, and its source's id. Never on a namespace's own row;
    # never served.
    stored_at: NotRequired[tuple[str, str]]
    source_id: NotRequired[str]


class DocumentListRow(DocumentOwnerRow):
    """One `knowledge.list` row: the document's listing columns and its live
    chunk count."""

    title: str
    description: str
    ingested_at: datetime
    # The document's date: its source's date, or its write time when it has none.
    dated_at: datetime
    blob_path: str
    blob_size: int
    blob_content_type: str
    original_filename: str
    content_preview: str
    hidden_json: str  # the text's hidden spans: a reader cuts the preview at the first one
    # The extraction's check and a person's review of the hidden passages; `metadata`'s
    # `ingested_format` ('' for none) says what a synced file was extracted from.
    hidden_checked: int
    hidden_visible: list[str]
    hidden_visible_by: str
    hidden_reviewed: list[str]
    ingested_format: str
    # When the document was protected; None for never.
    protected_at: datetime | None
    chunk_count: int
    # Internal, never served: what the row's parse record must match to be current, with
    # `content_sha256`.
    version: int
    # Internal, never served: the revision whose turn map names a transcript's topic.
    revision: NotRequired[int]
    # Internal, never served: a source's copy's `ingested_format` where it is stored; its
    # `ingested_format` is '', as text no extraction checks.
    stored_format: NotRequired[str]


# What `DocumentOwnerRow` reads of loom.documents.
_OWNER_COLUMNS = """namespace, source_uri, superseded_at, tags,
               toString(source_class) AS source_class, source_link,
               JSONExtractString(metadata, 'source_modified_at') AS source_modified_at,
               actor, toString(format) AS format, ingestion_id,
               JSONExtractString(metadata, 'source_name') AS source_name,
               JSONExtractString(metadata, 'repo_path') AS repo_path,
               JSONExtractRaw(metadata, 'loom_code_doc') AS code_doc_meta, content_sha256,
               protected_by"""
# What a knowledge.list row reads of loom.documents (DocumentListRow without chunk_count).
# The preview is the stored `content_preview`, never a substring of `content`: ClickHouse
# reads a column to take a substring of it, so one page would read every document's text
# (12 MB for 37 kB).
_LIST_COLUMNS = f"""{_OWNER_COLUMNS},
               title, description, ingested_at, dated_at, blob_path, blob_size,
               toString(blob_content_type) AS blob_content_type, original_filename,
               content_preview, hidden_json,
               hidden_checked, hidden_visible, hidden_visible_by, hidden_reviewed,
               JSONExtractString(metadata, 'ingested_format') AS ingested_format,
               version, protected_at, revision"""

# A hidden-text filter of a list: `holds` keeps the documents holding a detected hidden
# passage, `not_checked` those of a checked format whose latest extraction did not check.
HiddenFilter = Literal["holds", "not_checked"]


def list_filters_sql(
    params: dict[str, Any],
    *,
    include_superseded: bool,
    tag_filter: TagFilter | None,
    tags_none: Sequence[str],
    dated: DateRange | None,
) -> str:
    """' AND …' terms of a list statement for its deleted documents, tags, left-out tags
    and date range, their values set in `params`; '' when none applies."""
    where = ""
    if not include_superseded:
        where += " AND superseded_at IS NULL"
    if tag_filter is not None:
        where += f" AND {tag_where(tag_filter, params)}"
    left_out = [t for t in tags_none if t]
    if left_out:
        where += " AND NOT hasAny(tags, {tags_none:Array(String)})"
        params["tags_none"] = left_out
    if dated is not None and dated.since is not None:
        where += " AND dated_at >= {dated_since:DateTime}"
        params["dated_since"] = dated.since
    if dated is not None and dated.until is not None:
        where += " AND dated_at <= {dated_until:DateTime}"
        params["dated_until"] = dated.until
    return where


def holds_hidden_sql(params: dict[str, Any]) -> str:
    """The term that holds for a document whose hidden spans list a detected passage
    (`hidden_text.DETECTED`), which reads leave out while no person shows it, its value
    set in `params`. Non-key columns: after `FINAL`, never in PREWHERE. `hidden_json !=
    ''` is false for nearly every row, so the JSON is read only for those that hold
    marks."""
    params["hidden_detected"] = sorted(hidden_text.DETECTED)
    return (
        "hidden_json != '' AND arrayExists(x -> JSONExtractString(x, 'reason')"
        " IN {hidden_detected:Array(String)}, JSONExtractArrayRaw(hidden_json))"
    )


def hidden_sql(params: dict[str, Any], hidden: Collection[HiddenFilter]) -> str:
    """' AND …' keeping the documents every filter of `hidden` keeps, its values set in
    `params`; '' for none. Non-key columns: the caller puts it after `FINAL`, never in
    PREWHERE. `hidden_json != ''` is false for nearly every row, so the JSON is read only
    for the documents that hold marks."""
    where = ""
    if "holds" in hidden:
        where += f" AND {holds_hidden_sql(params)}"
    if "not_checked" in hidden:
        params["hidden_formats"] = list(hidden_text.CHECKED_FORMATS)
        where += (
            " AND hidden_checked = 0 AND (toString(format) IN {hidden_formats:Array(String)}"
            " OR (format = '' AND JSONExtractString(metadata, 'ingested_format')"
            " IN {hidden_formats:Array(String)}))"
        )
    return where


def prefix_term(params: dict[str, Any], prefixes: Sequence[str]) -> str:
    """'(startsWith(source_uri, …) OR …)' over the non-empty `prefixes`, a range of the
    sort key each, bound as `pfx<i>`; '' when none."""
    live = [p for p in prefixes if p]
    params |= {f"pfx{i}": p for i, p in enumerate(live)}
    arms = " OR ".join(f"startsWith(source_uri, {{pfx{i}:String}})" for i in range(len(live)))
    return f"({arms})" if live else ""


def source_homes_term(params: dict[str, Any], homes: Sequence[tuple[str, str]]) -> str:
    """The term that keeps the documents of a source filter's `homes`, each `(namespace,
    tag)` where a selected source's documents live; '' when none. It names the tags alone
    first, which the tags bloom index skips granules by, then binds each to its
    namespace: a source name is unique only there. Each list binds in as many parameters
    as one form field each carries (`ch_params.has_one_of`)."""
    if not homes:
        return ""
    tags = sorted({tag for _, tag in homes})
    any_tag, by_tag = ch_params.has_one_of("tags", tags, "src_tags")
    any_home, by_home = ch_params.has_one_of(
        "arrayMap(t -> (namespace, t), tags)", list(homes), "src_homes", of="Tuple(String, String)"
    )
    params |= by_tag | by_home
    return f"{any_tag} AND {any_home}"


def prefixes_sql(params: dict[str, Any], prefixes: Sequence[str], *, contains: str = "") -> str:
    """Exact directory prefixes and a literal path fragment, before pagination."""
    term = prefix_term(params, prefixes)
    where = f" AND {term}" if term else ""
    if contains:
        params["uri_contains"] = contains
        where += " AND position(caseFoldUTF8(source_uri), caseFoldUTF8({uri_contains:String})) > 0"
    return where


def path_after_sql(params: dict[str, Any], after: PathBound | None) -> str:
    """' AND …' keeping the `(namespace, source_uri)` past `after`, as terms on the two
    key columns the primary key prunes on; '' for None."""
    if after is None:
        return ""
    params["an"], params["au"] = after[0], after[1]
    op = ">=" if after[2] else ">"
    return (
        " AND (namespace > {an:String} OR (namespace = {an:String} AND "
        f"source_uri {op} {{au:String}}))"
    )


def not_replaced_sql(
    params: dict[str, Any], org: str, namespaces: Sequence[str], exclude_replaced: bool
) -> str:
    """' AND …' leaving out the documents a live replaces edge names when
    `exclude_replaced` (S5, `document_links.replaced_targets_sql`), else ''."""
    if not exclude_replaced:
        return ""
    # Imported here: the links store imports this module.
    from server.knowledge.store.document_links import replaced_targets_sql

    return replaced_targets_sql(params, org, namespaces)


def excluded_sql(params: dict[str, Any], exclude: Callable[[dict[str, Any]], str] | None) -> str:
    """' AND <term>' for the term `exclude` returns over `namespace` and `source_uri`,
    which sets its values in `params`; '' for no `exclude` or an empty term."""
    term = exclude(params) if exclude is not None else ""
    return f" AND {term}" if term else ""


def property_equals_sql(
    params: dict[str, Any],
    org: str,
    namespaces: Sequence[str],
    pairs: Mapping[str, str] | None,
) -> str:
    """' AND …' keeping the documents whose current parse record holds every pair of
    `pairs` (`property_equals`), read from the records alone; '' for none."""
    if not pairs:
        return ""
    held = document_parses.property_terms(pairs, params)
    return " AND " + document_parses.current_semi_join(
        params, org=org, namespaces=namespaces, where=held
    )


def addresses_term(
    name: str, addresses: Collection[tuple[str, str]]
) -> Callable[[dict[str, Any]], str]:
    """A term over `namespace` and `source_uri` (a list's `exclude`) that keeps the
    documents at `addresses`, bound in parameters `<name>0`, `<name>1`, ... that each fit
    one form field; one that keeps nothing for no address."""

    def term(params: dict[str, Any]) -> str:
        held = []
        for n, some in enumerate(ch_params.chunks(sorted(addresses))):
            params[f"{name}{n}"] = some
            held.append(f"(namespace, source_uri) IN {{{name}{n}:Array(Tuple(String, String))}}")
        return f"({' OR '.join(held)})" if held else "0"

    return term


async def documents_term(
    org: str,
    namespaces: Sequence[str],
    *,
    include_superseded: bool,
    tag_filter: TagFilter | None,
    tags_none: Sequence[str],
    dated: DateRange | None,
    property_equals: Mapping[str, str] | None,
    exclude_replaced: bool,
    exclude: Callable[[dict[str, Any]], str] | None,
    hidden: Collection[HiddenFilter] = (),
) -> Callable[[dict[str, Any]], str]:
    """A term over `namespace` and `source_uri` that keeps the documents of `namespaces`
    a list with these filters keeps (`list_filters_sql`, `property_equals_sql`,
    `not_replaced_sql`, `hidden_sql`, `exclude`): the stale list's document filter, so a
    filter means one thing in every list."""
    scope = await label_scope.scope(org, namespaces)

    def term(params: dict[str, Any]) -> str:
        params["dt_org"] = org
        names = label_scope.namespaces_sql(scope, params, prefix="dt")
        where = list_filters_sql(
            params,
            include_superseded=include_superseded,
            tag_filter=tag_filter,
            tags_none=tags_none,
            dated=dated,
        )
        where += property_equals_sql(params, org, namespaces, property_equals)
        where += not_replaced_sql(params, org, namespaces, exclude_replaced)
        where += hidden_sql(params, hidden) + excluded_sql(params, exclude)
        return (
            "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents FINAL"
            f" WHERE org = {{dt_org:String}} AND {names}{where})"
        )

    return term


def protected_term(params: dict[str, Any], prefixes: Sequence[tuple[str, str]]) -> str:
    """A list term keeping the protected documents: those a person protected one by one,
    and those under one of `prefixes`, (namespace, prefix) pairs ('' covers a whole
    namespace); sets its parameters in `params`."""
    params["protected_prefixes"] = sorted(set(prefixes))
    return (
        "(protected_by != '' OR arrayExists(p -> namespace = p.1 AND startsWith(source_uri,"
        " p.2), {protected_prefixes:Array(Tuple(String, String))}))"
    )


async def list_with_chunk_counts(
    org: str,
    namespaces: list[str],
    *,
    include_superseded: bool = False,
    tag_filter: TagFilter | None = None,
    tags_none: Sequence[str] = (),
    dated: DateRange | None = None,
    uri_prefixes: list[str] | None = None,
    uri_contains: str = "",
    order: str = "ingested",
    cursor: Position | None = None,
    limit: int = 50,
    exclude_replaced: bool = False,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    property_equals: Mapping[str, str] | None = None,
    hidden: Collection[HiddenFilter] = (),
    ch: _CHClient | None = None,
) -> list[DocumentListRow]:
    """Paginated listing of the documents of one or more namespaces, newest first,
    with per-doc live-chunk counts. `tags_none` leaves out a document carrying any one
    of its tags, as written. `dated` keeps the documents whose `dated_at` (the
    source's date, or the write time of a document without one) is inside the range.
    `exclude_replaced` leaves out the documents a live replaces edge names. `hidden` keeps
    the hidden-text documents it names (`hidden_sql`).
    `exclude` sets its values in the statement's parameters and returns a term over
    `namespace` and `source_uri` that the documents read must also hold; '' adds none.
    `property_equals` keeps the documents whose current parse record holds every pair,
    read from the records alone: no document text is read.

    `order` names the time that is newest first: the write time (`ingested`) or
    `dated_at` (`recent`). The sort and the keyset are the order's three keys
    (`list_order.keys`), each descending: pass the last row's `list_order.position` as
    `cursor` to skip past it. `FINAL` keeps one row per `(namespace, source_uri)`, so
    the three name one row and no two rows share a position.
    """
    ch = ch or _default_client()
    sort_keys = list_order.keys(order)
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    names = await label_scope.where(params, org=org, targets=namespaces)
    extra_where = list_filters_sql(
        params,
        include_superseded=include_superseded,
        tag_filter=tag_filter,
        tags_none=tags_none,
        dated=dated,
    )
    extra_where += prefixes_sql(params, uri_prefixes or (), contains=uri_contains)
    extra_where += hidden_sql(params, hidden)
    extra_where += _past_sql(params, sort_keys, cursor)
    extra_where += property_equals_sql(params, org, namespaces, property_equals)
    extra_where += not_replaced_sql(params, org, namespaces, exclude_replaced)
    extra_where += excluded_sql(params, exclude)
    page = await ch.query_all(
        f"""
        SELECT {_LIST_COLUMNS}
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND {names}
              {extra_where}
        ORDER BY {" DESC, ".join(sort_keys)} DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return await _with_chunk_counts(org, page, ch)


def _past_sql(params: dict[str, Any], sort_keys: Sequence[str], cursor: Position | None) -> str:
    """' AND …' keeping the rows a list sorted by `sort_keys`, each descending, holds past
    `cursor`, its values set in `params`; '' for None."""
    if cursor is None:
        return ""
    cur_ts, cur_ns, cur_uri = cursor
    if cur_ts.tzinfo is not None:
        cur_ts = cur_ts.astimezone(UTC).replace(tzinfo=None)
    params.update(cur_ts=cur_ts.strftime("%Y-%m-%d %H:%M:%S"), cur_ns=cur_ns, cur_uri=cur_uri)
    return (
        f" AND ({', '.join(sort_keys)}) < "
        "(toDateTime({cur_ts:String}, 'UTC'), {cur_ns:String}, {cur_uri:String})"
    )


async def live_addresses(
    org: str,
    namespace: str,
    *,
    limit: int,
    tag_filter: TagFilter | None = None,
    uri_prefixes: Sequence[str] = (),
    cursor: Position | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """One page of the namespace's live documents in a list's `ingested` order, newest
    first, each its `source_uri` and `ingested_at` alone: no text, no other column and no
    chunk count, for a pass that reads the rows it handles apart. Pass the last one's
    `list_order.position` as `cursor` to continue past it."""
    sort_keys = list_order.keys("ingested")
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    where = list_filters_sql(
        params, include_superseded=False, tag_filter=tag_filter, tags_none=(), dated=None
    )
    where += prefixes_sql(params, uri_prefixes)
    where += _past_sql(params, sort_keys, cursor)
    return await (ch or _default_client()).query_all(
        "SELECT source_uri, ingested_at FROM loom.documents FINAL"
        f" WHERE org = {{org:String}} AND namespace = {{ns:String}}{where}"
        f" ORDER BY {' DESC, '.join(sort_keys)} DESC LIMIT {{lim:UInt32}}",
        params=params,
    )


async def list_deleted(
    org: str,
    namespace: str,
    *,
    window_start: datetime,
    before: tuple[datetime, str] | None,
    uri_prefixes: Sequence[str] = (),
    exclude: Callable[[dict[str, Any]], str] | None = None,
    limit: int = 50,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's deleted documents deleted since `window_start`, newest deletion
    first (then address, descending), from past `before` (deleted_at, source_uri); a
    mirrored copy is left out. `exclude` as `list_with_chunk_counts` takes it. No text and
    no preview is read."""
    params: dict[str, Any] = {"org": org, "window_start": window_start, "lim": int(limit)}
    names = await label_scope.where(params, org=org, targets=[namespace])
    where = prefixes_sql(params, uri_prefixes)
    if before is not None:
        params["c_at"], params["c_uri"] = before
        where += " AND (superseded_at, source_uri) < ({c_at:DateTime}, {c_uri:String})"
    where += excluded_sql(params, exclude)
    return await (ch or _default_client()).query_all(
        f"""SELECT namespace, source_uri, title, toString(source_class) AS source_class,
               description, tags, ingested_at,
               superseded_at AS deleted_at, toString(doc_id) AS doc_id,
               blob_path != '' AS has_blob, blob_size,
               toString(blob_content_type) AS blob_content_type, original_filename,
               source_link, JSONExtractString(metadata, 'source_modified_at') AS source_modified_at,
               JSONExtractString(metadata, 'source_item_type') AS source_item_type,
               JSONExtractString(metadata, 'ingested_format') AS ingested_format,
               JSONExtractString(metadata, 'source_kind') AS source_kind,
               JSONExtractString(metadata, 'source_created_at') AS source_created_at
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND {names}
          AND superseded_at IS NOT NULL AND superseded_at >= {{window_start:DateTime}}
          AND NOT arrayExists(t -> startsWith(t, 'source-id:'), tags){where}
        ORDER BY superseded_at DESC, source_uri DESC
        LIMIT {{lim:UInt32}}""",
        params=params,
    )


class DirectoryEntry(NamedTuple):
    """One entry of a folder listing."""

    namespace: str
    # A document's source_uri, or a prefix ending in '/'.
    entry: str
    is_prefix: bool
    # 1 for a document entry; the documents under a prefix entry, at any depth.
    documents: int


async def directory_entries(
    org: str,
    namespaces: list[str],
    *,
    prefix: str,
    limit: int,
    after: PathBound | None = None,
    include_superseded: bool = False,
    tag_filter: TagFilter | None = None,
    tags_none: Sequence[str] = (),
    dated: DateRange | None = None,
    exclude_replaced: bool = False,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[DirectoryEntry]:
    """The folder `prefix` of `namespaces` ('' = the top): each entry in path order,
    at most `limit`, after `after`. A document whose address holds no '/' after `prefix`
    is a document entry; the others are counted under the prefix entry that ends at their
    next '/'. The '/' is looked for after the address's scheme and the slashes that
    follow it (`list_order.SCHEME_START`) when `prefix` ends before them, so
    `doc://kb/a.md` is under `doc://kb/` from the top. Its filter terms are
    `list_with_chunk_counts`'s, so both keep the same documents. Reads the key columns
    and the filtered ones, never a document's text or listing columns.

    `substring`, `position` and `length` count bytes: `plen` is the prefix's UTF-8
    length, a scheme and its slashes are ASCII, and a cut at '/' (ASCII, never inside a
    multi-byte sequence) is on a character boundary."""
    params: dict[str, Any] = {
        "org": org,
        "plen": len(prefix.encode()),
        "scheme": list_order.SCHEME_START,
        "lim": int(limit),
    }
    names = await label_scope.where(params, org=org, targets=namespaces)
    where = prefixes_sql(params, [prefix])
    where += path_after_sql(params, after)
    where += list_filters_sql(
        params,
        include_superseded=include_superseded,
        tag_filter=tag_filter,
        tags_none=tags_none,
        dated=dated,
    )
    where += not_replaced_sql(params, org, namespaces, exclude_replaced)
    where += excluded_sql(params, exclude)
    # The group key is computed, so every document after `after` is aggregated before
    # the LIMIT: key columns only, about 90 bytes a document.
    rows = await (ch or _default_client()).query_all(
        f"""
        WITH greatest({{plen:UInt64}}, length(extract(source_uri, {{scheme:String}}))) AS skip,
             position(substring(source_uri, skip + 1), '/') AS cut
        SELECT namespace,
               if(cut = 0, source_uri, substring(source_uri, 1, skip + cut)) AS entry,
               cut > 0 AS is_prefix,
               count() AS documents
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND {names}{where}
        GROUP BY namespace, entry, is_prefix
        ORDER BY namespace, entry
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [
        DirectoryEntry(
            str(r["namespace"]), str(r["entry"]), bool(r["is_prefix"]), int(r["documents"])
        )
        for r in rows
    ]


async def list_rows_at(
    org: str,
    addresses: Sequence[tuple[str, str]],
    *,
    include_superseded: bool = False,
    ch: _CHClient | None = None,
) -> list[DocumentListRow]:
    """The list rows, with chunk counts, of the documents at these `(namespace,
    source_uri)` addresses in keyed reads (`_rows_at`); an address with no row (no live
    row unless `include_superseded`) is absent. No address, no read."""
    ch = ch or _default_client()
    page = await _rows_at(ch, _LIST_COLUMNS, org, addresses, live=not include_superseded)
    return await _with_chunk_counts(org, page, ch)


async def owner_rows_at(
    org: str, addresses: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[DocumentOwnerRow]:
    """What decides where the text of each live document at these `(namespace,
    source_uri)` addresses is changed, in keyed reads of the owner columns alone
    (`_rows_at`): no preview, no chunk count. No address, no read."""
    rows = await _rows_at(ch or _default_client(), _OWNER_COLUMNS, org, addresses, live=True)
    return cast(list[DocumentOwnerRow], rows)


async def admitted_at(
    org: str, addresses: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """The `(namespace, source_uri)` addresses among `addresses` whose newest document,
    live or deleted, the request's label condition admits: keyed reads of the key columns
    alone (`_rows_at`). No address, no read."""
    rows = await _rows_at(
        ch or _default_client(), "namespace, source_uri", org, addresses, live=False
    )
    return {(str(r["namespace"]), str(r["source_uri"])) for r in rows}


async def _rows_at(
    ch: _CHClient, columns: str, org: str, addresses: Sequence[tuple[str, str]], *, live: bool
) -> list[dict[str, Any]]:
    """`columns` of the rows at `addresses` (the live ones when `live`), keyed reads of a
    form field's worth of addresses each."""
    wanted = sorted(set(addresses))
    if not wanted:
        return []
    current = " AND superseded_at IS NULL" if live else ""
    params: dict[str, Any] = {"org": org, "addresses": wanted}
    names = await label_scope.where(params, org=org, targets={ns for ns, _ in wanted})
    # No LIMIT: the addresses bound the answer at one row each, and with a LIMIT
    # ClickHouse reads the wide columns in a second pass over the same granules.
    return await query_all_sliced(
        ch,
        f"""
        SELECT {columns}
        FROM loom.documents FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{addresses:Array(Tuple(String, String))}}
          AND {names}{current}
        """,
        params,
        "addresses",
    )


async def _with_chunk_counts(
    org: str, page: list[dict[str, Any]], ch: _CHClient
) -> list[DocumentListRow]:
    """`page`'s rows, each with its live chunk count."""
    counts = await _live_chunk_counts(org, [(r["namespace"], r["source_uri"]) for r in page], ch)
    return cast(
        list[DocumentListRow],
        [{**r, "chunk_count": counts.get((r["namespace"], r["source_uri"]), 0)} for r in page],
    )


async def _live_chunk_counts(
    org: str, keys: list[tuple[str, str]], ch: _CHClient
) -> dict[tuple[str, str], int]:
    """Live chunk count per (namespace, source_uri) of the page, reading only those sources."""
    if not keys:
        return {}
    nss = sorted({namespace for namespace, _ in keys})
    params: dict[str, Any] = {"org": org, "keys": keys, "nss": nss, "n": len(keys)}
    names = await label_scope.where(params, org=org, targets=nss)
    rows = await ch.query_all(
        f"""
        SELECT namespace, source_uri, count() AS chunk_count
        FROM loom.chunks
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
          AND {names}
          AND {live_chunk_sql(namespaces="nss")}
        GROUP BY namespace, source_uri
        LIMIT {{n:UInt32}}
        """,
        params=params,
    )
    return {(r["namespace"], r["source_uri"]): int(r["chunk_count"]) for r in rows}


# Every column a writer carries, in schema.sql order (`content_preview` is
# MATERIALIZED, so no writer sends it). A unit test pins this to schema.sql.
DOCUMENT_COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "source_uri",
    "doc_id",
    "title",
    "content",
    "tags",
    "metadata",
    "version",
    "superseded_at",
    "ingested_at",
    "content_sha256",
    "blob_path",
    "blob_size",
    "blob_content_type",
    "original_filename",
    "description",
    "blob_erased_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "revision",
    "format",
    "artifact_sha256",
    "parser",
    "coverage",
    "ingestion_id",
    "access_json",
    "auto_anchors_off",
    "hidden_checked",
    "hidden_json",
    "hidden_visible",
    "hidden_visible_by",
    "hidden_visible_at",
    "hidden_reviewed",
    "check_off",
    "protected_by",
    "protected_at",
    "protected_channel",
    "change_note",
    "published_by",
    "author_kind",
    "evidence_class",
    *label_scope.HEAD_COLUMNS,
    "unfurl_json",
)

_REQUIRED_DOCUMENT_COLUMNS = ("org", "namespace", "source_uri", "content", "version")
# What a rewrite takes from the row it read: not the hash, which is recomputed, nor the
# permission list, which only the owning source's turn writes.
_CARRIED = tuple(c for c in DOCUMENT_COLUMNS if c not in ("content_sha256", "access_json"))
# Columns a person or an agent set on purpose, which no text write, mirror pass or sync
# resets: every write takes them from the row it replaces.
STICKY_COLUMNS: tuple[str, ...] = (
    "auto_anchors_off",
    "hidden_visible",
    "hidden_visible_by",
    "hidden_visible_at",
    "hidden_reviewed",
    "check_off",
    "protected_by",
    "protected_at",
    "protected_channel",
    # The row's label: `knowledge.upsert` sets the one it computed, and every other write
    # (a sync, a mirror pass, a metadata edit, a delete) computes none, so it keeps the
    # one of the row it replaces.
    *label_scope.HEAD_COLUMNS,
)
# Columns of one revision's text write: a rewrite of the same text (a metadata edit, a
# delete, a move) keeps them, a write of new text that sets none stores ''.
PER_REVISION_COLUMNS: tuple[str, ...] = ("change_note", "published_by", "unfurl_json")

# A version row carries any column of the live table this build does not write
# (server/core/rmt_carry.py): a later build's columns survive this build's
# metadata edits and deletes. The key is the table's ORDER BY.
register("loom.documents", key=("org", "namespace", "source_uri"), columns=DOCUMENT_COLUMNS)


class DocumentInsertRow(TypedDict):
    """A full loom.documents row, every column of DOCUMENT_COLUMNS."""

    org: str
    namespace: str
    source_uri: str
    doc_id: str
    title: str
    content: str
    tags: list[str]
    metadata: str
    version: int
    superseded_at: datetime | None
    ingested_at: datetime
    content_sha256: str
    blob_path: str
    blob_size: int
    blob_content_type: str
    original_filename: str
    description: str
    blob_erased_at: datetime | None
    agent: str
    user_id: str
    session_id: str
    actor: str
    source_class: str
    revision: int
    format: str
    artifact_sha256: str
    parser: str
    coverage: str
    ingestion_id: str
    access_json: str
    auto_anchors_off: int
    hidden_checked: int
    hidden_json: str
    hidden_visible: list[str]
    hidden_visible_by: str
    hidden_visible_at: datetime | None
    hidden_reviewed: list[str]
    check_off: int
    protected_by: str
    protected_at: datetime | None
    protected_channel: str
    change_note: str
    published_by: str
    author_kind: str
    evidence_class: str
    input_namespaces: list[str]
    label_set_id: int
    reach_removed: list[str]
    derived_from_run: str
    unfurl_json: str


def row_of(row: DocumentInsertRow) -> DocumentRow:
    """The document row an insert stores, as a read returns it."""
    return _hydrate(dict(row))


def new_source(prior: DocumentRow | None) -> int:
    """1 when a live version written over `prior`, the source's newest row a writer read
    (superseded ones included), adds a live source to its org: none, or a deleted one."""
    return 1 if prior is None or prior.superseded_at is not None else 0


def version_of(doc: DocumentRow | None) -> int:
    """The version a writer read: the document's, or 0 for none."""
    return doc.version if doc is not None else 0


def version_past(version: int = 0) -> int:
    """A new document version: the clock's, and past `version` (the one its writer read),
    so it wins under ReplacingMergeTree and a head commit even when the writer of
    `version` runs a clock ahead of this host."""
    return max(time.time_ns(), version + 1)


class _Unset:
    """`build_document_row`'s `prior` when the caller named none."""


_UNSET = _Unset()


def carry_sticky(prior: DocumentRow | None, row: dict[str, Any]) -> dict[str, Any]:
    """`row` with every sticky column taken from `prior`, the row it replaces (the
    defaults for a new address)."""
    if prior is not None:
        row.update({c: getattr(prior, c) for c in STICKY_COLUMNS})
    return row


def build_document_row(
    existing: DocumentRow | None = None,
    /,
    *,
    prior: DocumentRow | None | _Unset = _UNSET,
    **fields: Any,
) -> DocumentInsertRow:
    """The one way to build a loom.documents row for insert.

    loom.documents is ReplacingMergeTree(version): a version row that omits a
    column resets it for every FINAL reader. The row starts from the schema
    defaults, then takes the columns of `existing` in `_CARRIED` (carry-forward; new text
    leaves the PER_REVISION_COLUMNS unset), then `fields`. A row built without `existing`
    is a text write over `prior`, the row it replaces (None for a new address), whose
    sticky columns it keeps. A row built from `existing` with other text and no spans of
    its own stores none (`hidden_json`, `hidden_checked`): they describe `existing`'s text.
    `content_sha256` is not settable: it is recomputed from the row's final title +
    content, the hash knowledge.add / upsert dedup on. A tombstone takes no permission
    list: one passed `access_json` is refused. A permission list is stored only in a
    mirror, where each reader's own access decides: a row that holds one in any other
    namespace, whose every reader would read it, is refused (422
    `access_list_not_in_mirror`) before either authority's store is written.
    """
    unknown = set(fields) - (set(DOCUMENT_COLUMNS) - {"content_sha256"})
    if unknown:
        raise ValueError(f"build_document_row: not settable: {sorted(unknown)}")
    row: dict[str, Any] = {
        "doc_id": str(uuid.uuid4()),
        "title": "",
        "tags": [],
        "metadata": "{}",
        "superseded_at": None,
        "ingested_at": datetime.now(UTC).replace(tzinfo=None),
        "blob_path": "",
        "blob_size": 0,
        "blob_content_type": "",
        "original_filename": "",
        "description": "",
        "blob_erased_at": None,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "",
        "source_class": "",
        "revision": 0,
        "format": "",
        "artifact_sha256": "",
        "parser": "",
        "coverage": "",
        "ingestion_id": "",
        "access_json": "",
        "auto_anchors_off": 0,
        "hidden_checked": 0,
        "hidden_json": "",
        "hidden_visible": [],
        "hidden_visible_by": "",
        "hidden_visible_at": None,
        "hidden_reviewed": [],
        "check_off": 0,
        "protected_by": "",
        "protected_at": None,
        "protected_channel": "",
        "change_note": "",
        "published_by": "",
        "author_kind": "",
        "evidence_class": "",
        **label_scope.head_defaults(),
        "unfurl_json": "",
    }
    if existing is not None:
        row.update({c: getattr(existing, c) for c in _CARRIED})
        if fields.get("content", existing.content) != existing.content:
            row.update({c: "" for c in PER_REVISION_COLUMNS})
    elif isinstance(prior, _Unset):
        raise TypeError("a text write names the row it replaces; prior=None for a new address")
    else:
        carry_sticky(prior, row)
    row.update(fields)
    # Hidden-text spans belong to the text they were cut over: other text drops them.
    if existing is not None and row["content"] != existing.content and "hidden_json" not in fields:
        row["hidden_json"], row["hidden_checked"] = "", 0
    if row["superseded_at"] is not None and row["access_json"]:
        raise ValueError("build_document_row: a tombstone carries no permission list")
    missing = [c for c in _REQUIRED_DOCUMENT_COLUMNS if c not in row]
    if missing:
        raise ValueError(f"build_document_row: missing {missing}")
    if row["access_json"] and not is_mirror_name(row["namespace"]):
        raise ValidationError(
            f"a document with an access list is stored only in a mirror; {row['namespace']!r} "
            "is an ordinary namespace, whose every reader would read it",
            reason="access_list_not_in_mirror",
        )
    row["content_sha256"] = sha256_document_text(f"{row['title']}\n{row['content']}")
    # The request's audit rows name a labelled document it writes only to its readers.
    audit_label.note(row)
    return cast(DocumentInsertRow, {c: row[c] for c in DOCUMENT_COLUMNS})


async def insert_one(
    row: DocumentInsertRow,
    *,
    admission: DocumentAdmission,
    over: int,
    retire_older: bool = False,
    built_from: str = "",
    chunked: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """Insert one document row, written over the source's version `over` (0: none),
    the one its writer read. `admission`: the read of the required regression suites
    that names the row's text (`insert_many`). `built_from`: the `doc_id` of the live
    document the row carries columns from (its original, its author), refused once an
    erasure removed it.
    `chunked`: the write inserted the source's chunks at the row's version, which its
    head serves from now on under the Postgres authority (`pg_serving`).

    async_insert=0 so the row is visible to the next FINAL read — callers
    depend on the search-visibility contract. Under the Postgres authority the row
    is first committed as the source's head (`pg_documents.HeadMoved` when the head
    is no longer `over`), then published here. `retire_older`: the source's chunk
    versions older than this row's are retired too, after a new version's row and
    before a tombstone's (`publish`).
    """
    await insert_many(
        [row],
        admission=admission,
        over={row["source_uri"]: over},
        retire_older={row["source_uri"]} if retire_older else frozenset(),
        built_from=[built_from] if built_from else [],
        chunked=chunked,
        ch=ch,
    )


async def insert_many(
    rows: list[DocumentInsertRow],
    *,
    admission: DocumentAdmission,
    over: Mapping[str, int],
    retire_older: Set[str] = frozenset(),
    built_from: Sequence[str] = (),
    chunked: bool = False,
    ch: _CHClient | None = None,
) -> int:
    """Bulk insert of one namespace's rows, each written over the version
    `over[source_uri]` its writer read — returns the number written. Empty → 0, no
    CH call. For the sources in `retire_older`, the chunk versions older than the
    row's are retired: after a new version's row, so the old text stops serving only
    when the new one is published, and before a tombstone's (`publish`). Under the
    Postgres authority the rows are committed as heads first, and a publication cut off
    here (the row or the retirement) is finished by the delivery worker. `built_from` and
    `chunked`: as `insert_one`'s, for every row.

    `admission`: what the required regression suites said of the texts the writer
    stores (`server.knowledge.app.document_gate`). A live row it does not name is
    refused (503) before anything is written, under either authority; a tombstone and
    a retired row store no text and need no name. The argument has no default, so no
    writer reaches the store unchecked. Rows a Postgres commit admitted are published
    by the delivery worker without a second admission."""
    from server.core import pg

    if not rows:
        return 0
    if tombstones := [r for r in rows if r["superseded_at"] is not None]:
        await _refuse_held(tombstones)
    if any(r["superseded_at"] is None and not admission.admits(r) for r in rows):
        raise BackendUnavailableError("the document was not checked against the regression suites")
    if not pg.enabled():
        try:
            await publish(rows, ch=ch, retire_older=retire_older)
        except asyncio.CancelledError as e:  # its row may land: the writer keeps its chunks
            pg.mark_commit_in_flight(e)
            raise
        return len(rows)
    from server.knowledge.store import pg_documents

    targets = {
        r["source_uri"]: pg_documents.DOCUMENT_ROW
        | (pg_documents.RETIRE_OLDER if r["source_uri"] in retire_older else 0)
        for r in rows
    }
    deadline = await pg_documents.commit(
        rows,
        over=over,
        targets=targets,
        built_from=built_from,
        chunked={str(r["source_uri"]) for r in rows} if chunked else frozenset(),
    )
    try:
        return await _publish_committed(rows, deadline, retire_older, ch)
    except asyncio.CancelledError as e:  # committed: the worker publishes it
        pg.mark_commit_in_flight(e)
        raise


async def _refuse_held(rows: Sequence[DocumentInsertRow]) -> None:
    """No tombstone of a held document is written, by any path (fail closed): every
    deleting caller checks first and words its own refusal, and this answers one that a
    hold placed since, or a caller that never checked, would write. Each namespace of
    `rows` is checked against its own holds before anything is written."""
    by_ns: dict[tuple[str, str], list[DocumentInsertRow]] = {}
    for r in rows:
        by_ns.setdefault((str(r["org"]), str(r["namespace"])), []).append(r)
    for (org, ns), ns_rows in by_ns.items():
        await _refuse_held_in(org, ns, ns_rows)


async def _refuse_held_in(org: str, ns: str, rows: Sequence[DocumentInsertRow]) -> None:
    """`_refuse_held` over the tombstones of one namespace, under the holds of its target:
    a derived shadow has none of its own, and its target's cover it. A row is covered by
    the source names of its own tags or of the address's head in ClickHouse (under the
    Postgres authority the row's head may not be there yet), by its address, or by the
    repository its address names; in a mirror, by the source targets of its namespace's
    holds alone. It runs below authorization, so the refusal names no hold; it names the
    target, the namespace a caller addresses."""
    target = target_of(ns)
    uris = list(dict.fromkeys(str(r["source_uri"]) for r in rows))
    try:
        with sequential_reads():
            held = await holds_store.active_held_set(org, target)
            stored = await holds_store.source_tags_of(org, ns, uris) if held.has_sources() else {}
    except Exception as e:  # an unread hold state means every document is held
        raise HoldsUnreadableError(unreadable_message("delete")) from e
    hit = [
        uri
        for uri, r in {str(r["source_uri"]): r for r in rows}.items()
        if held.covers(source_names_of(r["tags"]) | stored.get(uri, (frozenset(), ""))[0], uri)
    ]
    if hit:
        raise LegalHoldError(
            "A namespace admin has preserved this document, so it can't be deleted or moved now.",
            namespace=target,
            source_uri=hit[0],
            held=hit,
            held_count=len(hit),
        )


async def _publish_committed(
    rows: list[DocumentInsertRow],
    deadline: float,
    retire_older: Set[str],
    ch: _CHClient | None,
) -> int:
    """A commit's own publication under its lease, then its deliveries cleared; any
    failure answers PUBLICATION_PENDING (the worker publishes the rows)."""
    from server.core import pg_lease
    from server.knowledge.store import pg_documents

    try:
        # Under the commit's lease: past it the delivery worker publishes the rows, and an
        # erasure that removed the delivery waits out the lease, not this request.
        with pg_lease.leased(deadline):
            await publish(rows, ch=ch, retire_older=retire_older)
    except Exception as e:  # any failure: the write is committed, and the worker publishes it
        raise pg_lease.PublicationPending.after(OlderNotRetired.unwrap(e)) from e
    try:
        await pg_documents.complete_own(rows)
    except Exception as e:  # published: the delivery stays, and the worker finishes it
        raise pg_lease.PublicationPending.after(e) from e
    return len(rows)


async def drop_committed(org: str, namespace: str, source_uri: str, version: int) -> None:
    """Under the Postgres authority, take back a commit at `version`: its head, while it
    is still that version, and its delivery (a restore's purge undo), then wait out
    that delivery's lease, so no publisher of it lands the row after the caller deletes
    it from ClickHouse."""
    from server.core import pg

    if pg.enabled():
        from server.knowledge.store import pg_documents

        await pg.wait_out(await pg_documents.drop_version(org, namespace, source_uri, version))


async def publication_may_land(org: str, namespace: str, source_uri: str) -> bool:
    """Under the Postgres authority, whether a publication of the source may still land
    in ClickHouse (its row, and its retirement of older chunks): one owed, or one the
    worker finished whose replaced request may still be sending
    (`pg_documents.publication_may_land`)."""
    from server.core import pg

    if not pg.enabled():
        return False
    from server.knowledge.store import pg_documents

    return await pg_documents.publication_may_land(org, namespace, source_uri)


def check_storable(rows: Sequence[Mapping[str, Any]]) -> None:
    """Under the Postgres authority, refuse (422 VALIDATION_FAILED) a row whose key
    columns (its source URI, its user id) hold text Postgres cannot store, before its
    writer writes anything for it; the commit would refuse it after its chunks. Other
    text is kept exactly (`pg_documents.encode_row`)."""
    from server.core import pg

    if pg.enabled():
        from server.knowledge.store import pg_documents

        for r in rows:
            pg_documents.refuse_unstorable_keys(r)


def _versions(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Each row's version by its source: a batch holds one row per source."""
    return {str(r["source_uri"]): int(r["version"]) for r in rows}


class OlderNotRetired(BackendUnavailableError):
    """503 — the document rows are in loom.documents, and a retirement of chunks at
    their sources did not finish. Of the sources' older versions: the new version is
    published, and the old one serves beside it until the retirement runs again (a
    repeat of the write, or the delivery worker under the Postgres authority). Or of
    the write's own, which it retires where it finds a newer tombstone once its row is
    in. `cause` is the error."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(
            "the document is written; a retirement of chunks at its source did not finish"
        )
        self.cause = cause

    @staticmethod
    def unwrap(e: Exception) -> Exception:
        """`e`, or for a retirement that failed with the row in, the retirement's own
        error (its cause chain kept)."""
        return e.cause if isinstance(e, OlderNotRetired) else e


async def publish(
    rows: Sequence[Mapping[str, Any]],
    *,
    retire_older: Set[str] = frozenset(),
    ch: _CHClient | None = None,
) -> None:
    """The rows into loom.documents, visible to the next FINAL read, and for the sources
    in `retire_older` their chunk versions older than the row's retired: a writer's own
    rows, or a committed delivery the Postgres authority's worker publishes again
    (ReplacingMergeTree(version): a second copy of a version collapses into the first,
    and a retirement repeated retires nothing more).

    A new version's older chunks are retired once its row is in, so the old text serves
    until the new one does. A tombstone's are retired before its row: once a delete is
    visible, a restore (which reads it under the source's claim) finds its chunks
    already retired and brings them back, and no retirement lands after it."""
    from server.knowledge.store import chunks as chunks_repo

    ch = ch or _default_client()
    retiring = [r for r in rows if r["source_uri"] in retire_older]
    deletes = [r for r in retiring if r.get("superseded_at") is not None]
    versions = [r for r in retiring if r.get("superseded_at") is None]
    if deletes:
        await chunks_repo.mark_docs_superseded(
            str(deletes[0]["org"]),
            str(deletes[0]["namespace"]),
            _versions(deletes),
            # A batch's rows come from one write: a tombstone retires them as of its delete.
            when=deletes[0]["superseded_at"],
            ch=ch,
        )
    await ch.insert(
        "loom.documents",
        [dict(r) for r in rows],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
    if not versions:
        return
    try:
        await chunks_repo.mark_docs_superseded(
            str(versions[0]["org"]),
            str(versions[0]["namespace"]),
            _versions(versions),
            ch=ch,
        )
    except Exception as e:  # any failure: the rows are in, and the caller must know
        raise OlderNotRetired(e) from e


async def agent_opens(
    org: str,
    namespace: str,
    *,
    days: int,
    skip_consumers: Sequence[str],
    source_uris: list[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per document, the successful `knowledge.get` calls in the last `days`
    (the `agent_events` rows whose `args['source_uri']` names it): count,
    distinct agents, last read. Rows from `skip_consumers` and bench traffic are
    left out, and so is a call that continues a cut reply (its `reply_offset`
    recorded past 0: `knowledge.get` continues by no other position), a later page
    of a read already counted, and a read whose address an erasure rewrote, so a document
    stored at the marker itself is not counted; `source_uris` (when not empty) narrows to
    those documents. A primary-key range on (org, namespace) and the window."""
    ch = ch or _default_client()
    return await ch.query_all(
        """
        SELECT args['source_uri'] AS source_uri, count() AS reads,
               uniqExact(agent) AS agents, max(ts) AS last_read_at
        FROM {masked_events}
        WHERE org = {org:String} AND namespace = {ns:String}
          AND ts >= now64(3) - toIntervalDay({days:UInt8})
          AND operation = 'knowledge.get' AND success
          AND args['source_uri'] NOT IN ('', {erased:String}) AND args['reply_offset'] IN ('', '0')
          AND consumer NOT IN {skip:Array(String)} AND traffic_class != 'bench'
          AND (empty({uris:Array(String)}) OR has({uris:Array(String)}, args['source_uri']))
        GROUP BY source_uri
        ORDER BY reads DESC
        LIMIT 200
        """.replace("{masked_events}", MASKED_EVENTS),
        params={
            "org": org,
            "ns": namespace,
            "days": days,
            "skip": list(skip_consumers),
            "uris": source_uris,
            "erased": ERASED,
        },
    )


async def document_orgs(*, ch: _CHClient | None = None) -> list[str]:
    """Every org with a row in loom.documents, tombstones included: the LowCardinality
    org column only, no FINAL."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT org FROM loom.documents ORDER BY org LIMIT 100000", {}
    )
    return [str(r["org"]) for r in rows]


class ReconcileRow(TypedDict):
    """A document as the anchor reconcile pages it: no text, the text's size."""

    namespace: str
    source_uri: str
    version: int
    revision: int
    content_sha256: str
    tags: list[str]
    actor: str
    superseded_at: datetime | None
    auto_anchors_off: int
    hidden_json: str  # a parse input (`anchor_grammar.row_inputs`)
    content_bytes: int


_RECONCILE_COLUMNS = (
    "namespace, source_uri, version, revision, content_sha256, tags, actor, superseded_at,"
    " auto_anchors_off, hidden_json, content.size AS content_bytes"
)


async def reconcile_page(
    org: str,
    after: tuple[str, str] | None,
    *,
    batch: int,
    namespaces: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[ReconcileRow]:
    """Up to `batch` of the org's documents (of `namespaces` only, when given),
    tombstones included, in (namespace, source_uri) order after `after`. `content.size`
    reads the text's size stream, never the text: under FINAL `length(content)` would
    read every document's text."""
    since = (
        f" AND {after_key_sql(('namespace', 'source_uri'), ('String', 'String'))}" if after else ""
    )
    if namespaces is not None:
        since += " AND namespace IN {nss:Array(String)}"
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_RECONCILE_COLUMNS} FROM loom.documents FINAL WHERE org = {{org:String}}{since}"
        " ORDER BY namespace, source_uri LIMIT {batch:UInt32}",
        {
            "org": org,
            "batch": int(batch),
            "nss": list(namespaces or ()),
            **after_key_params(after or ()),
        },
    )
    return [cast(ReconcileRow, r) for r in rows]


async def reconcile_rows(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[ReconcileRow]:
    """`reconcile_page`'s rows of the documents `keys`, tombstones included, in key order:
    the keys are bound a slice at a time (a probe's are wider than one form field)."""
    wanted = sorted(set(keys))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT {_RECONCILE_COLUMNS} FROM loom.documents FINAL WHERE org = {{org:String}}"
        " AND (namespace, source_uri) IN {keys:Array(Tuple(String, String))}"
        " ORDER BY namespace, source_uri LIMIT {n:UInt32}",
        {"org": org, "keys": wanted, "n": len(wanted)},
        "keys",
    )
    return [cast(ReconcileRow, r) for r in rows]


async def written_since(
    org: str, version: int, *, limit: int, ch: _CHClient | None = None
) -> list[tuple[str, str, int]]:
    """(namespace, source_uri, version) of the org's rows written past `version`, oldest
    first, at most `limit`: candidate keys (no FINAL)."""
    rows = await (ch or _default_client()).query_all(
        "SELECT namespace, source_uri, version FROM loom.documents"
        " WHERE org = {org:String} AND version > {v:UInt64} ORDER BY version LIMIT {lim:UInt32}",
        {"org": org, "v": int(version), "lim": int(limit)},
    )
    return [(str(r["namespace"]), str(r["source_uri"]), int(r["version"])) for r in rows]
