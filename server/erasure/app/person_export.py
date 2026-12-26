"""`erasure.export` of one person, from a preview (scope `speaker`;
docs/architecture/speaker-erasure.md#exporting-a-person).

The scope value is the request a preview's answer builds, whose `preview_id` names the
record the preview wrote. Who may preview its namespaces may export it
(`speaker_preview.authorized_namespaces`), and every page asks again; a request naming an
identifier the record's person row does not hold is refused. The record decides what is
exported, as the requester reads it now:

- `items`: each document the preview listed and the request keeps, with only the person's
  passages, the turns the record lists read from the current text, as the request
  narrows them;
- `derived_rows` and `decisions`: the derived documents, memories and shadow rows that
  quote or name the person, and the decisions that quote them, in a namespace the
  requester administers (a shadow row only where it reads every namespace of its label
  and, for a label that carries items, every item's list admits it; a row built from the
  person's copies behind a mirror line only where every such copy's list admits it; never
  a row stored in a mirror), with their current text, each once however many namespaces'
  items it was found from. A row left out is in no figure of the export. A
  memory's text is its head in the memory authority (`_memory_heads`), and a
  high-sensitivity one comes with its version beside its key and id, so the page audits
  it as a read by key;
- `added_rows`: the rows the requester added from the identifier search and kept, as
  `speaker_added.exported` reads them; a row the preview's selection covers is an item
  already.

A request's `include_per_item` (`per_item_scope`, as any read takes it) decides the
per-item rows of the last three sections: true, or none sent, serves those the checks
above admit; false or "own" serves none, the requester's own writes included (the export
reads no row's writer), as if the record held none: the sections read under a `none`
ceiling (`label_scope.per_item_ceiling`), and an added row the preview recorded as a
per-item derived row is left out too.

Each section walks the record in (namespace, key) order (`_walk`). A page holds
`section_limit` served rows, or ends at the row whose text passes the export's byte
budget (`erasure_export_conversation_max_bytes`); a recorded row that serves nothing (left
out, unreadable, gone since) takes no place on it, so only a walk's last page is short,
and it can be empty. A page of `derived_rows` or `decisions` names a next one only when a
later recorded row serves, so those sections read the same with or without the rows the
requester may not see. A read of the record takes no more rows than the page has room
for (`_BATCH` when it looks past a full page or follows a read none of whose rows
served); the reads of `items`, `derived_rows`, `decisions` and the matched ids take rows
of the exported namespaces alone. The rows' text is loaded at most `speaker_added.PAGE`
rows at a time, and no more than the page has room for until a chunk serves nothing: the
next then doubles, up to `speaker_added.PAGE`, past that room. Of a document only the
passages are kept. A namespace of the request the record no longer holds is
`unchecked`. The person's Loom user ids are resolved on the first page (`loom_users`)
and carried by its cursors. The person's upstream ids are answered as hashes with their
steps, never in clear, and the fixed words of the requester's view close the export, the
same bytes whatever the person holds.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from itertools import groupby
from typing import Any, Final, cast

from server.auth import aliases, authz, namespace_labels
from server.auth.jwt import AuthInfo
from server.core import label_scope, per_item_scope, pg
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.label_scope import ItemRef
from server.core.naming import is_mirror_name, is_shadow, shadow_of, target_of
from server.core.per_item_scope import Rows
from server.erasure.api.erasure import ExportMatchedId, ExportPersonScope
from server.erasure.app import speaker_added, speaker_preview
from server.erasure.domain import per_item_rows
from server.erasure.domain.keep_out import FormKind
from server.erasure.domain.scope_sentences import (
    EXPORT_OUTSIDE_SENTENCE,
    SCOPE_SENTENCES,
    USER_ERASURE_SENTENCE,
    View,
)
from server.erasure.domain.scopes import SpeakerScope, hashed_identifiers, parse_speaker_scope
from server.erasure.domain.speaker_match import (
    DERIVED_KINDS,
    HashedPerson,
    turn_body,
    turn_sha256,
)
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store.speaker_items import key_of
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.discussion import normalize_name
from server.memory.app import id_namespace
from server.memory.domain.lineage import MemoryKey
from server.operations.base import Role
from server.settings import settings

# not a setting: recorded rows one read of the record carries at most, one past them
# saying more follow
_BATCH: Final = speaker_items.WRITE_PAGE - 1
_GONE: Final = (
    "This preview's record holds none of these namespaces: a preview is kept 90 days. "
    "Preview the person again and export from that preview."
)
_MISMATCH: Final = (
    "The request names an identifier this preview was not asked for; build the request "
    "from the preview answer."
)
# What an added row's label says when the preview's selection covers it: an item already.
_COVERED: Final = "covered_by_selection"


@dataclass(frozen=True, slots=True)
class Person:
    """What every page of one person's export reads by."""

    org: str
    scope: SpeakerScope  # the request form: clear identifiers
    namespaces: tuple[str, ...]  # the request's namespaces the record holds, sorted
    unchecked: tuple[str, ...]  # those it no longer holds
    view: View
    org_wide: bool
    forms: Mapping[str, FormKind]  # how each form the identifier search reads writes the person
    # The person's Loom user ids (`loom_users`), which the first page resolves and its
    # cursors carry.
    loom_users: tuple[str, ...] = ()

    @property
    def preview_id(self) -> str:
        return self.scope.preview_id

    @property
    def user_ids(self) -> tuple[str, ...]:
        """The Loom user ids whose per-user sections the export holds: an org-wide
        export's alone."""
        return self.loom_users if self.org_wide else ()


def _view(org: str, caller: AuthInfo | None) -> View:
    if caller is None or caller.has_role(Role.PLATFORM_ADMIN):
        return "platform_admin"
    return "org_admin" if authz.org_wide_admin(caller, org) else "namespace_admin"


def _recorded_person(org: str, scope: SpeakerScope, person: HashedPerson) -> bool:
    """Whether the record's person row holds every identifier the request names: a request
    edited to name someone else exports nothing of them."""
    ids = hashed_identifiers(org, scope)
    return (
        set(ids["emails"]) <= person.emails
        and set(ids["slack_user_ids"]) <= person.slack_ids
        and set(ids["speaker_names"]) <= person.names
    )


async def person(org: str, scope_value: str, caller: AuthInfo | None) -> Person:
    """The export's person, its Loom user ids not read (`loom_users`): the caller
    authorized on every namespace of the request as a preview of them is, then the record
    read for the namespaces it still holds, in one statement, and its person row, each
    while a saga could still copy the record. A record that holds none of them, or no
    person row, refuses `preview_stale`; a request naming an identifier the person row
    does not hold refuses `preview_mismatch`."""
    scope = parse_speaker_scope(scope_value)
    await speaker_preview.authorized_namespaces(org, scope.namespaces, caller)
    held = await speaker_items.preview_markers(
        org, scope.preview_id, scope.namespaces, younger_than=speaker_items.PREVIEW_COPYABLE
    )
    record = None
    if held:
        record = await speaker_added.person_record(
            org, scope.preview_id, younger_than=speaker_items.PREVIEW_COPYABLE
        )
    if record is None:
        raise PreconditionFailedError(_GONE, reason="preview_stale")
    if not _recorded_person(org, scope, record.person):
        raise ValidationError(_MISMATCH, reason="preview_mismatch")
    return Person(
        org=org,
        scope=scope,
        namespaces=tuple(sorted(held)),
        unchecked=tuple(sorted(set(scope.namespaces) - held)),
        view=_view(org, caller),
        org_wide=caller is None or authz.org_wide_admin(caller, org),
        forms=record.forms,
    )


async def loom_users(org: str, scope: SpeakerScope) -> tuple[str, ...]:
    """The person's Loom user ids: each email a Loom principal holds
    (`aliases.held_by_loom_principal`), as the user id its rows are written under
    (`aliases.canonical_subject`: an account's login handle where a verified email ties
    one). A false answer reads the org's whole ledger, so an export reads them on its
    first page alone. A directory or principal check that cannot be read raises: the
    export never guesses who is a Loom user."""
    users: list[str] = []
    for email in dict.fromkeys(scope.emails):
        if await aliases.held_by_loom_principal(org, email):
            users.append(await aliases.canonical_subject(org, email))
    return tuple(dict.fromkeys(users))


async def receipt_people(p: Person) -> list[str]:
    """The values read receipts name the person by, lower-cased as `audit.reads` matches
    them: each email, each chat member id and email as an unmapped id, and every spelling
    the directory ties to a Loom user id of theirs, the id among them."""
    out = {e.lower() for e in p.scope.emails}
    out |= {f"unmapped:{v}".lower() for v in (*p.scope.emails, *p.scope.slack_user_ids)}
    for user in p.loom_users:
        out |= {s.lower() for s in await aliases.spellings(p.org, user)}
    return sorted(out)


def fields(p: Person, matched: list[ExportMatchedId]) -> dict[str, Any]:
    """The first page's fields beside its sections."""
    return {
        "matched_ids": matched,
        "unchecked": list(p.unchecked),
        "scope": ExportPersonScope(namespaces=list(p.namespaces), user_ids=list(p.user_ids)),
        "scope_sentence": f"{SCOPE_SENTENCES[p.view]} {EXPORT_OUTSIDE_SENTENCE}",
        "user_erasure_sentence": USER_ERASURE_SENTENCE,
    }


async def matched_ids(p: Person) -> list[ExportMatchedId]:
    """The upstream ids the preview matched in the namespaces exported, as hashes with
    the step that found each, once each: one record row a namespace, read a page at a
    time across them, bound to them."""
    seen: dict[tuple[str, str], ExportMatchedId] = {}
    after: speaker_items.After = None
    page = speaker_items.WRITE_PAGE
    while rows := await speaker_items.items_page(
        p.org, p.preview_id, speaker_items.PREVIEW_IDS, after, page, namespaces=p.namespaces
    ):
        for _kind, _ns, _key, value in rows:
            for i in json.loads(value or "{}").get("ids") or ():
                m = ExportMatchedId(
                    kind=str(i["kind"]), id_sha256=str(i["id_sha256"]), step=str(i["step"])
                )
                seen.setdefault((m.kind, m.id_sha256), m)
        if len(rows) < page:
            break
        after = (rows[-1][1], rows[-1][2])
    return [seen[k] for k in sorted(seen)]


# ============================================================
# The sections
# ============================================================

Page = tuple[list[dict[str, Any]], dict[str, Any] | None]
# A recorded row as a section walks it: its namespace, key and value.
Recorded = tuple[str, str, Mapping[str, Any]]
Position = tuple[str, str] | None
# A served row with its index in the batch.
_Row = tuple[int, dict[str, Any]]
# The rows a section serves of a batch of recorded rows, in batch order.
Served = AsyncGenerator[_Row, None]


async def page(p: Person, section: str, after: Mapping[str, Any] | None, limit: int) -> Page:
    """One page of a person section from `after` (None: its first): its rows, and the
    position of the next page (None on the last)."""
    position = None if after is None else (str(after["ns"]), str(after["key"]))
    if section == "items":
        read = partial(_record_rows, p, speaker_items.PREVIEW_DOC)
        return await _walk(read, partial(_items, p), position, limit)
    # A request whose `include_per_item` admits no per-item row (false, or "own": the
    # export reads no row's writer) reads every other section under a `none` ceiling.
    per_item = per_item_scope.current().rows is Rows.ADMITTED
    with nullcontext() if per_item else label_scope.per_item_ceiling(Rows.NONE):
        if section == "added_rows":
            read = partial(speaker_added.recorded_page, p.org, p.preview_id)
            return await _walk(read, partial(_added, p), position, limit)
        read = partial(_record_rows, p, speaker_items.PREVIEW_DERIVED)
        serve = partial(_derived, p, section, _admin_check(p), _Shadows(p.org))
        return await _walk(read, serve, position, limit, look_ahead=True)


async def _walk(
    read: Callable[[Position, int], Awaitable[Sequence[Recorded]]],
    serve: Callable[[Sequence[Recorded], int], Served],
    after: Position,
    limit: int,
    *,
    look_ahead: bool = False,
) -> Page:
    """A page of a section: the rows `serve` makes of the recorded rows `read` answers
    past `after`, until the page holds `limit` rows or its text reaches the byte budget
    with the row that crosses it, and the position at the recorded row of the last row
    served when a later recorded row follows (None otherwise). With `look_ahead`, only
    when a later recorded row serves one: a full page followed only by rows that serve
    nothing is the last, as if they were not recorded. A read takes at most the rows the
    page has room for, so a page that needs one more row reads one; a full page that
    looks ahead, and a read after one none of whose rows served, take `_BATCH`, as a
    record row costs no text until it is loaded. `serve` is told the rows the page still
    takes, and loads no more text at once than that until a chunk serves nothing, after
    which it loads more (`_in_chunks`)."""
    budget = settings.erasure_export_conversation_max_bytes
    out: list[dict[str, Any]] = []
    size = 0
    end: dict[str, Any] | None = None  # the full page's position, once it is full
    want = min(_BATCH, limit)
    while True:
        batch = list(await read(after, want + 1))
        more = len(batch) > want
        del batch[want:]
        served = False
        # The rows the page still takes: those it has room for and, looking ahead, the
        # one past them that names a next page; past a full page, that one alone.
        room = 1 if end is not None else limit - len(out) + int(look_ahead)
        async with aclosing(serve(batch, room)) as rows:
            async for i, row in rows:
                if end is not None:
                    return out, end
                served = True
                out.append(row)
                size += _text_bytes(row)
                if len(out) >= limit or size >= budget:
                    end = {"ns": batch[i][0], "key": batch[i][1]}
                    if not look_ahead:
                        return out, end if more or i + 1 < len(batch) else None
        if not more:
            return out, None
        after = (batch[-1][0], batch[-1][1])
        want = _BATCH if end is not None or not served else min(_BATCH, limit - len(out))


def _text_bytes(row: Mapping[str, Any]) -> int:
    """The bytes of text a served row carries: its passages' or its own."""
    texts = [str(x["text"]) for x in row.get("passages") or ()] or [str(row.get("text") or "")]
    return sum(len(t.encode()) for t in texts)


async def _in_chunks[T](
    rows: Sequence[T], room: int, load: Callable[[Sequence[T]], Awaitable[Sequence[_Row]]]
) -> Served:
    """The rows `load` serves of `rows`, loaded a chunk at a time: at most
    `speaker_added.PAGE` rows, and no more than the page still takes (`room`, less the
    rows served so far), so a page with room for one more row loads one row's text. A
    chunk none of whose rows served doubles the next one, up to `speaker_added.PAGE`,
    past that room: rows that drop once loaded (a head gone or withheld, a copy its list
    refuses) cost a page a few loads, not one each."""
    start, size = 0, max(1, min(speaker_added.PAGE, room))
    while start < len(rows):
        chunk = rows[start : start + size]
        start += len(chunk)
        served = await load(chunk)
        for row in served:
            room -= 1
            yield row
        size = max(1, min(speaker_added.PAGE, room if served else 2 * size))


async def _record_rows(p: Person, kind: str, after: Position, want: int) -> list[Recorded]:
    """Up to `want` record rows of `kind` in the exported namespaces, in (namespace, key)
    order after `after`: one read bound to them, so no row of a namespace the export leaves
    is read (one the record no longer holds, or a mirror, under which the preview records
    the person's copies it matched)."""
    rows = await speaker_items.items_page(
        p.org, p.preview_id, kind, after, want, namespaces=p.namespaces
    )
    return [(ns, key, json.loads(value or "{}")) for _k, ns, key, value in rows]


def _selected(p: Person, ns: str, uri: str) -> frozenset[str] | None:
    """The labels the request narrows a document to, normalized (empty: left out); None
    when it keeps every turn the preview listed."""
    chosen = p.scope.selection.get(ns, {}).get(uri)
    return None if chosen is None else frozenset(normalize_name(c) for c in chosen)


async def _items(p: Person, batch: Sequence[Recorded], room: int) -> Served:
    """The batch's documents the request keeps, each with the person's passages in its
    current text, loaded in chunks (`_in_chunks`) and only their passages kept; a
    document the store no longer holds is left out."""
    # person-only: an admin's export of a person serves the person's turns in the text
    kept = [(i, r) for i, r in enumerate(batch) if _selected(p, r[0], r[1]) != frozenset()]

    async def load(chunk: Sequence[tuple[int, Recorded]]) -> list[_Row]:
        loaded = await _loaded(p, [r for _i, r in chunk])
        return [
            (i, _item(p, ns, uri, v, d))
            for i, (ns, uri, v) in chunk
            if (d := loaded.get((ns, uri))) is not None
        ]

    async for row in _in_chunks(kept, room, load):
        yield row


async def _loaded(p: Person, rows: Sequence[Recorded]) -> dict[tuple[str, str], docs.LoadedDoc]:
    """(namespace, address) -> each recorded document's head: the live one, or the
    tombstone of one the record lists as deleted."""
    out: dict[tuple[str, str], docs.LoadedDoc] = {}
    group = sorted(rows, key=lambda r: (r[0], bool(r[2].get("deleted"))))
    for (ns, deleted), same in groupby(group, key=lambda r: (r[0], bool(r[2].get("deleted")))):
        load = docs.load_deleted if deleted else docs.load_current
        found = await load(p.org, ns, [uri for _ns, uri, _v in same])
        out.update(((ns, uri), d) for uri, d in found.items())
    return out


def _item(p: Person, ns: str, uri: str, v: Mapping[str, Any], d: docs.LoadedDoc) -> dict[str, Any]:
    hashes = {str(t.get("hash")) for t in v.get("turns") or ()}
    labels = _selected(p, ns, uri)
    passages = []
    for t in d.turn_map.turns:
        body = turn_body(d.text, t)
        if turn_sha256(t.speaker, body) not in hashes:
            continue
        if labels is not None and normalize_name(t.speaker) not in labels:
            continue
        passages.append({"speaker": t.speaker, "said_at": t.said_at, "text": body})
    return {
        "namespace": ns,
        "source_uri": uri,
        "title": d.row.title,
        "source_name": d.source_name,
        "item_type": d.item_type,
        "item_time": d.item_time,
        "revision": d.row.revision,
        "deleted": bool(v.get("deleted")),
        "passages": passages,
    }


def _admin_check(p: Person) -> Callable[[str], Awaitable[bool]]:
    """Whether the requester administers a namespace: those exported, else the gate's
    answer, asked once a namespace. A check that could not be read leaves the namespace's
    rows out and marks the request the server's: the export is narrower than its reach."""
    known: dict[str, bool] = dict.fromkeys(p.namespaces, True)

    async def may(ns: str) -> bool:
        if ns not in known:
            known[ns] = await authz.row_in_scope(p.org, ns, Role.ADMIN)
        return known[ns]

    return may


# A recorded derived row the requester reaches: its index in the batch, key and value.
_Reached = tuple[int, str, Mapping[str, Any]]


async def _derived(
    p: Person,
    section: str,
    may: Callable[[str], Awaitable[bool]],
    shadows: _Shadows,
    batch: Sequence[Recorded],
    room: int,
) -> Served:
    """The derived rows (`derived_rows`) or the quoting decisions (`decisions`) of the
    batch, each under the first exported namespace whose items it was found from, so a
    row is served once, its text read in chunks (`_in_chunks`)."""
    holders = await speaker_items.preview_holders(
        p.org, p.preview_id, speaker_items.PREVIEW_DERIVED, [key for _n, key, _v in batch]
    )
    exported = set(p.namespaces)
    reached: list[_Reached] = []
    for i, (ns, key, v) in enumerate(batch):
        if min(exported.intersection(holders.get(key, ())), default=ns) != ns:
            continue
        kind, basis = str(v.get("kind") or ""), str(v.get("basis") or "")
        if section == "decisions":
            wanted = kind == "decision" and basis == "quotes"
        else:
            wanted = kind in DERIVED_KINDS and basis in ("quotes", "names")
        if wanted and await may(_target(key, v)):
            reached.append((i, key, v))

    async def load(chunk: Sequence[_Reached]) -> list[_Row]:
        if section == "decisions":
            return await _decision_rows(p, chunk, shadows)
        return await _derived_rows(p, chunk, shadows)

    async for row in _in_chunks(reached, room, load):
        yield row


def _target(key: str, v: Mapping[str, Any]) -> str:
    """The namespace a recorded row is served from: a shadow row's target."""
    if v.get("kind") == "decision":
        return key_of(key)[0]
    return target_of(str(v.get("namespace") or ""))


async def _decision_rows(
    p: Person, reached: Sequence[_Reached], shadows: _Shadows
) -> list[tuple[int, dict[str, Any]]]:
    # person-only: an admin's export of a person serves the decisions that quote them
    keys = [key_of(key) for _i, key, _v in reached]
    heads = await _memory_heads(p.org, keys)
    out: list[tuple[int, dict[str, Any]]] = []
    for (i, _key, v), k in zip(reached, keys, strict=True):
        h = heads.get(k)
        if h is None or not await shadows.serves(h.namespace, h.label_set_id):
            continue
        row = {
            "namespace": k[0],
            "key": k[4],
            "memory_id": h.memory_id,
            "basis": "quotes",
            "sources": list(v.get("source_keys") or ()),
            "text": h.value,
            **_high(h),
        }
        out.append((i, row))
    return out


async def _derived_rows(
    p: Person, reached: Sequence[_Reached], shadows: _Shadows
) -> list[tuple[int, dict[str, Any]]]:
    """Each reached derived row with its current text, as `_Shadows.serves` and
    `_copies_admitted` admit it; one gone since never."""
    # person-only: an admin's export of a person serves the derived rows that quote them
    reached = await _copies_admitted(p.org, reached)
    parsed = [(i, derived_rows.parse_key(key)[1], v) for i, key, v in reached]
    memories = [cast(MemoryKey, parts) for _i, parts, v in parsed if v.get("kind") != "document"]
    heads = await _memory_heads(p.org, memories)
    pages: dict[str, list[str]] = {}
    for _i, parts, v in parsed:
        if v.get("kind") == "document":
            pages.setdefault(parts[0], []).append(parts[1])
    documents = {ns: await docs.derived_heads(p.org, ns, uris) for ns, uris in pages.items()}
    out: list[tuple[int, dict[str, Any]]] = []
    for i, parts, v in parsed:
        common = {
            "kind": v.get("kind"),
            "basis": v.get("basis"),
            "path": v.get("path") or "",
        }
        if v.get("kind") == "document":
            row = documents.get(parts[0], {}).get(parts[1])
            if row is None or not await shadows.serves(parts[0], int(row.label_set_id or 0)):
                continue
            served = {"namespace": parts[0], "key": parts[1], "title": row.title}
            out.append((i, {**common, **served, "text": row.content}))
            continue
        h = heads.get(cast(MemoryKey, parts))
        if h is None or not await shadows.serves(h.namespace, h.label_set_id):
            continue
        served = {"namespace": target_of(h.namespace), "key": h.memory_key}
        out.append((i, {**common, **served, "memory_id": h.memory_id, "text": h.value, **_high(h)}))
    return out


async def _copies_admitted(org: str, reached: Sequence[_Reached]) -> list[_Reached]:
    """The rows of `reached` whose copies behind a mirror line the request's per-item
    check all admits, as the preview lists such a row: one check over the page's distinct
    copies, and none under a `none` ceiling, which leaves out every row with a copy."""
    copies = [(r, per_item_rows.copies(r[2].get("sources") or ())) for r in reached]
    wanted = per_item_rows.distinct_items(c for _r, c in copies)
    admitted: frozenset[ItemRef] = frozenset()
    if wanted and label_scope.lets_in_per_item():
        admitted = await namespace_labels.items_admitted(org, wanted)
    return [r for r, c in copies if not c or per_item_rows.admitted(c, admitted)]


async def _memory_heads(
    org: str, keys: Sequence[MemoryKey]
) -> dict[MemoryKey, derived_rows.MemoryHead]:
    """The live head of the memory at each of `keys`, as the export serves it: found in
    ClickHouse (`derived_rows.memory_heads_at`) and, under the Postgres memory authority,
    read again there by its id, since ClickHouse may trail it. A key whose head is
    deleted or redacted, in either, is absent."""
    found = await derived_rows.memory_heads_at(org, keys)
    live = {k: h for k, h in found.items() if not h.gone}
    if not pg.enabled():
        return live
    by_ns: dict[str, list[derived_rows.MemoryHead]] = {}
    for h in live.values():
        by_ns.setdefault(h.namespace, []).append(h)
    out: dict[MemoryKey, derived_rows.MemoryHead] = {}
    for ns, heads in sorted(by_ns.items()):
        current = await id_namespace.current_heads(org, ns, [h.memory_id for h in heads])
        for h in heads:
            row = current.get(h.memory_id)
            if row is None or row.status == "tombstoned" or row.redacted_at is not None:
                continue
            if (row.agent, row.user_id, row.session_id, row.memory_key) != h.key[1:]:
                continue  # the id now heads another key: not the row the preview found
            out[h.key] = replace(
                h,
                version=row.version,
                value=row.value_text or json.dumps(row.value),
                label_set_id=row.label_set_id,
                sensitivity=row.sensitivity,
            )
    return out


def _high(h: derived_rows.MemoryHead) -> dict[str, Any]:
    """A high-sensitivity memory's fields beside its key, id and value: its version, so
    the page audits it as a read by key does (`memory.sensitive_read`)."""
    if h.sensitivity != "high":
        return {}
    return {"sensitivity": "high", "version": h.version}


class _Shadows:
    """Whether the requester reads every namespace of a shadow row's label: its label set
    is one the request may read in the target's shadow, read once a target. A label that
    carries items is one only when every item's list admits the request (the label
    scope's per-item check)."""

    def __init__(self, org: str) -> None:
        self._org = org
        self._ids: dict[str, frozenset[int]] = {}

    async def serves(self, namespace: str, label_set_id: int) -> bool:
        """Whether the export serves a row stored in `namespace` with `label_set_id`: never
        one stored in a mirror, whose lists the export does not check, a shadow row only
        where `reads` admits its label, and any other row."""
        if is_mirror_name(target_of(namespace)):
            return False
        return not is_shadow(namespace) or await self.reads(namespace, label_set_id)

    async def reads(self, shadow: str, label_set_id: int) -> bool:
        target = target_of(shadow)
        if target not in self._ids:
            scope = await label_scope.scope(self._org, [target])
            self._ids[target] = frozenset(scope.shadows.get(shadow_of(target), ()))
        return label_set_id in self._ids[target]


async def _added(p: Person, batch: Sequence[Recorded], room: int) -> Served:
    """The batch's added rows the request keeps, as `speaker_added.exported` reads them
    in chunks (`_in_chunks`). Under a `none` ceiling, also none the preview recorded as a
    per-item derived row (`speaker_added.recorded_per_item`)."""
    left = set(p.scope.added_left_out)
    kept = [
        (i, r)
        for i, r in enumerate(batch)
        if f"{r[0]}/{r[1]}" not in left and r[2].get("label") != _COVERED
    ]
    if kept and not label_scope.lets_in_per_item():
        per_item = await speaker_added.recorded_per_item(p.org, p.preview_id, [r for _i, r in kept])
        kept = [(i, r) for i, r in kept if (r[0], r[1]) not in per_item]

    async def load(chunk: Sequence[tuple[int, Recorded]]) -> list[_Row]:
        at = {(ns, key): i for i, (ns, key, _v) in chunk}
        rows = await speaker_added.exported(p.org, [r for _i, r in chunk], p.forms)
        return [(at[(row["namespace"], row["key"])], row) for row in rows]

    async for row in _in_chunks(kept, room, load):
        yield row


__all__ = [
    "Person",
    "fields",
    "loom_users",
    "matched_ids",
    "page",
    "person",
    "receipt_people",
]
