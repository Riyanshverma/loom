"""`erasure.export` of a person from a preview (`server.erasure.app.person_export`): who
the export is for, what each section reads from the preview record, and a page's
position. The record, the document store and the directory are fakes."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from server.auth.jwt import AuthInfo
from server.core.errors import AuthInsufficientError, PreconditionFailedError, ValidationError
from server.erasure.app import person_export as pe
from server.erasure.app import speaker_added
from server.erasure.domain import added_rows as ar
from server.erasure.domain import keep_out
from server.erasure.domain.scope_sentences import (
    EXPORT_OUTSIDE_SENTENCE,
    SCOPE_SENTENCES,
    USER_ERASURE_SENTENCE,
)
from server.erasure.domain.speaker_match import ClearPerson, HashedPerson, turn_sha256
from server.erasure.store import derived_rows, speaker_items
from server.knowledge.domain.discussion import Turn
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

ORG = "acme"
PREVIEW = "6f1c0f8e-2b4a-4c1e-9a57-0d3e5b7c9a10"
SAID = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)


def _scope(**extra: Any) -> str:
    return json.dumps(
        {
            "preview_id": PREVIEW,
            "namespaces": ["sales", "support"],
            "identifiers": {"emails": ["Ana@example.com"], "slack_user_ids": ["U01ANA"]},
            **extra,
        }
    )


def _auth(*roles: Role, namespaces: tuple[str, ...] = ("*",)) -> AuthInfo:
    return AuthInfo(
        subject="ops@example.com",
        org=ORG,
        namespaces=namespaces,
        roles=roles,
        is_service_account=False,
    )


class Record:
    """A preview record: (kind, namespace) -> {key: value}, marked namespaces apart."""

    def __init__(self, marked: set[str]) -> None:
        self.marked = marked
        self.rows: dict[tuple[str, str], dict[str, str]] = {}
        self.marker_reads = 0
        self.reads = 0  # statements that read record rows
        self.limits: list[int] = []  # the rows each of them asked for
        self.bound: list[tuple[str, ...] | None] = []  # the namespaces each was bound to
        # The person row: the identifiers the preview was asked for, hashed.
        self.person: speaker_added.PersonRecord | None = speaker_added.PersonRecord(
            at=SAID,
            digest="",
            person=HashedPerson.of_clear(
                ORG, ClearPerson.of(["Ana@example.com"], ["U01ANA"], ["Ana"])
            ),
            forms={},
            parts={},
        )

    async def person_record(self, org, preview_id, *, younger_than):
        assert younger_than == speaker_items.PREVIEW_COPYABLE
        return self.person

    def put(self, kind: str, ns: str, key: str, value: dict[str, Any]) -> None:
        self.rows.setdefault((kind, ns), {})[key] = json.dumps(value)

    async def items(self, org, preview_id, kind, after, limit, *, namespaces=None, **_k):
        """The rows of `kind` of every namespace (None), or of those of `namespaces`, in
        (namespace, key) order after `after`."""
        assert (org, preview_id) == (ORG, PREVIEW)
        self.reads += 1
        self.limits.append(limit)
        self.bound.append(None if namespaces is None else tuple(namespaces))
        rows = sorted(
            (ns, key, value)
            for (k, ns), held in self.rows.items()
            if k == kind and (namespaces is None or ns in namespaces)
            for key, value in held.items()
        )
        return [(kind, *r) for r in rows if after is None or r[:2] > after][:limit]

    async def markers(self, org, preview_id, namespaces, *, younger_than, **_k):
        assert younger_than == speaker_items.PREVIEW_COPYABLE
        self.marker_reads += 1
        return set(namespaces) & self.marked

    async def holders(self, org, preview_id, kind, keys, **_k):
        out: dict[str, set[str]] = {}
        for (k, ns), rows in self.rows.items():
            for key in rows:
                if k == kind and key in keys:
                    out.setdefault(key, set()).add(ns)
        return out


@pytest.fixture
def record(monkeypatch: pytest.MonkeyPatch) -> Record:
    rec = Record({"sales", "support"})
    monkeypatch.setattr(speaker_items, "items_page", rec.items)
    monkeypatch.setattr(speaker_items, "preview_markers", rec.markers)
    monkeypatch.setattr(speaker_items, "preview_holders", rec.holders)

    async def _authorized(org, namespaces, caller):
        return None

    async def _loom(org, email):
        return email == "Ana@example.com"

    async def _canonical(org, email):
        return "ana"  # the login handle a verified email ties the address to

    async def _spellings(org, user):
        return [user, "Ana@example.com", "U-ANA"]

    monkeypatch.setattr(pe.speaker_preview, "authorized_namespaces", _authorized)
    monkeypatch.setattr(pe.speaker_added, "person_record", rec.person_record)
    monkeypatch.setattr(pe.aliases, "held_by_loom_principal", _loom)
    monkeypatch.setattr(pe.aliases, "canonical_subject", _canonical)
    monkeypatch.setattr(pe.aliases, "spellings", _spellings)
    return rec


async def _person(scope: str, caller: AuthInfo | None) -> pe.Person:
    """The export's person as a first page reads it, its Loom user ids resolved."""
    p = await pe.person(ORG, scope, caller)
    return replace(p, loom_users=await pe.loom_users(ORG, p.scope))


async def test_a_record_holding_none_of_the_namespaces_refuses_the_export_as_stale(
    record: Record,
) -> None:
    record.marked = set()
    with pytest.raises(PreconditionFailedError) as refused:
        await pe.person(ORG, _scope(), None)
    assert refused.value.to_detail()["reason"] == "preview_stale"


async def test_a_record_with_no_person_row_refuses_the_export_as_stale(record: Record) -> None:
    record.person = None
    with pytest.raises(PreconditionFailedError) as refused:
        await pe.person(ORG, _scope(), None)
    assert refused.value.to_detail()["reason"] == "preview_stale"


@pytest.mark.parametrize(
    "identifiers",
    [
        {"emails": ["bo@example.com"]},
        {"emails": ["Ana@example.com"], "slack_user_ids": ["U02BO"]},
        {"emails": ["Ana@example.com"], "speaker_names": ["Bo"]},
    ],
)
async def test_a_request_naming_someone_the_preview_was_not_asked_for_is_refused(
    record: Record, identifiers: dict[str, list[str]]
) -> None:
    """A saved preview file edited to another identifier exports nothing of them."""
    with pytest.raises(ValidationError) as refused:
        await pe.person(ORG, _scope(identifiers=identifiers), None)
    assert refused.value.to_detail()["reason"] == "preview_mismatch"


async def test_the_person_reads_by_the_namespaces_the_record_still_holds(record: Record) -> None:
    """A namespace the record no longer holds is unchecked, read in one statement; the
    per-user subjects are the person's Loom user ids, as their rows are filed, for an
    org-wide requester alone."""
    record.marked = {"support"}
    org_admin = await _person(_scope(), _auth(Role.ORG_ADMIN))
    assert (org_admin.namespaces, org_admin.unchecked) == (("support",), ("sales",))
    assert record.marker_reads == 1
    assert org_admin.view == "org_admin" and org_admin.user_ids == ("ana",)
    admin = await _person(
        _scope(namespaces=["support"]), _auth(Role.ADMIN, namespaces=("support",))
    )
    assert admin.view == "namespace_admin" and admin.user_ids == ()
    assert admin.loom_users == ("ana",)
    platform = await pe.person(ORG, _scope(), None)
    assert platform.view == "platform_admin" and platform.org_wide
    assert platform.loom_users == ()  # resolved by the first page alone


async def test_the_first_page_fields_name_the_view_and_what_the_export_leaves_out(
    record: Record,
) -> None:
    p = await pe.person(ORG, _scope(), _auth(Role.ADMIN, namespaces=("sales", "support")))
    fields = pe.fields(p, [])
    assert fields["scope_sentence"] == (
        f"{SCOPE_SENTENCES['namespace_admin']} {EXPORT_OUTSIDE_SENTENCE}"
    )
    assert fields["user_erasure_sentence"] == USER_ERASURE_SENTENCE
    assert fields["scope"].namespaces == ["sales", "support"] and fields["scope"].user_ids == []


async def test_receipts_name_the_person_by_every_identifier_lower_cased(record: Record) -> None:
    p = await _person(_scope(), None)
    assert await pe.receipt_people(p) == [
        "ana",
        "ana@example.com",
        "u-ana",
        "unmapped:ana@example.com",
        "unmapped:u01ana",
    ]


def _turn(n: int, speaker: str, start: int, end: int) -> Turn:
    return Turn(
        turn_id=n,
        speaker=speaker,
        speaker_ref=-1,
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=SAID,
        char_start=start,
        char_end=end,
        permalink="",
        asr_confidence=None,
    )


def _doc(uri: str, text: str, turns: list[Turn]) -> Any:
    return SimpleNamespace(
        source_uri=uri,
        row=SimpleNamespace(title=f"title {uri}", revision=3),
        text=text,
        turn_map=SimpleNamespace(turns=tuple(turns)),
        source_name="chat",
        item_type="thread",
        item_time=SAID,
    )


async def test_items_hold_only_the_passages_the_record_lists_as_the_request_narrows_them(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document's turns are served when their hash is the record's, from the current
    text, and only under a label the request keeps; a document narrowed to nothing is
    left out, and one the store no longer holds too."""
    text = "Ana: renew the plan\nBo: fine\nAna: call Friday\n"
    turns = [_turn(1, "Ana", 0, 19), _turn(2, "Bo", 20, 28), _turn(3, "Ana", 29, 45)]
    listed = [turn_sha256("Ana", "renew the plan"), turn_sha256("Ana", "call Friday")]
    for uri in ("doc-a", "doc-b", "doc-gone"):
        record.put(
            speaker_items.PREVIEW_DOC, "sales", uri, {"turns": [{"hash": h} for h in listed]}
        )
    loads: list[list[str]] = []

    async def _load(org, ns, uris):
        loads.append(list(uris))
        return {u: _doc(u, text, turns) for u in uris if u != "doc-gone"}

    async def _no_deleted(org, ns, uris):
        return {}

    monkeypatch.setattr(pe.docs, "load_current", _load)
    monkeypatch.setattr(pe.docs, "load_deleted", _no_deleted)
    p = await pe.person(ORG, _scope(selection={"sales": {"doc-b": []}}), None)
    rows, after = await pe.page(p, "items", None, 10)
    assert after is None and loads == [["doc-a", "doc-gone"]]
    [item] = rows
    assert item["source_uri"] == "doc-a" and item["revision"] == 3
    assert [x["text"] for x in item["passages"]] == ["renew the plan", "call Friday"]


async def test_a_section_pages_through_the_record_in_namespace_and_key_order(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page ends at `limit` record rows and names the last one; the next page starts
    after it, crossing into the next namespace. The record is read in one statement bound
    to the exported namespaces, the rows the page has room for and one past them: a
    namespace it no longer holds, and a mirror under which the preview records the
    person's copies, are not read."""
    record.marked = {"sales", "support"}
    for ns, uri in (
        ("legal", "x"),
        (MIRROR, "drive://acme/copy"),
        ("sales", "a"),
        ("sales", "b"),
        ("support", "c"),
    ):
        record.put(speaker_items.PREVIEW_DOC, ns, uri, {"turns": []})

    async def _load(org, ns, uris):
        return {u: _doc(u, "", []) for u in uris}

    monkeypatch.setattr(pe.docs, "load_current", _load)
    p = await pe.person(ORG, _scope(namespaces=["legal", "sales", "support"]), None)
    assert p.unchecked == ("legal",)
    first, after = await pe.page(p, "items", None, 2)
    assert [r["source_uri"] for r in first] == ["a", "b"] and after == {"ns": "sales", "key": "b"}
    assert record.limits == [3]
    second, after = await pe.page(p, "items", after, 2)
    assert [r["source_uri"] for r in second] == ["c"] and after is None
    assert record.limits == [3, 3]


@pytest.mark.parametrize("batch", [None, 1])
async def test_a_page_that_fills_before_rows_that_serve_nothing_is_the_last(
    monkeypatch: pytest.MonkeyPatch, batch: int | None
) -> None:
    """A full page that looks ahead, followed only by recorded rows that serve nothing
    (left out, gone since), names no next page, so the section reads the same as without
    them; a row that serves after them gives it a next page, also past the batch the page
    ended in, and the rows past a full page are read a batch at a time, not one at a time.
    A page that does not look ahead names one on any later recorded row."""
    if batch is not None:
        monkeypatch.setattr(pe, "_BATCH", batch)
    recorded: list[pe.Recorded] = [
        ("sales", "a", {}),
        ("sales", "b", {}),
        ("sales", "c", {"left_out": True}),
        ("support", "d", {"left_out": True}),
    ]

    wants: list[int] = []

    async def read(after: pe.Position, want: int) -> list[pe.Recorded]:
        wants.append(want)
        return [r for r in recorded if after is None or (r[0], r[1]) > after][:want]

    async def serve(rows: Any, room: int) -> pe.Served:
        for i, (_ns, key, v) in enumerate(rows):
            if not v.get("left_out"):
                yield i, {"key": key, "text": ""}

    rows, after = await pe._walk(read, serve, None, 2, look_ahead=True)
    assert [r["key"] for r in rows] == ["a", "b"] and after is None
    if batch is None:  # the look-ahead past the full page reads a batch, not a row
        assert wants == [3, pe._BATCH + 1]
    assert (await pe._walk(read, serve, None, 2))[1] == {"ns": "sales", "key": "b"}
    recorded.append(("support", "e", {}))
    rows, after = await pe._walk(read, serve, None, 2, look_ahead=True)
    assert [r["key"] for r in rows] == ["a", "b"] and after == {"ns": "sales", "key": "b"}
    rows, after = await pe._walk(read, serve, ("sales", "b"), 2, look_ahead=True)
    assert [r["key"] for r in rows] == ["e"] and after is None


@pytest.mark.parametrize("look_ahead", [False, True])
async def test_rows_that_serve_nothing_are_read_a_batch_at_a_time(look_ahead: bool) -> None:
    """A page with room for one row reads one, and once a read served nothing the rows
    after it are read a batch at a time: rows that serve nothing load no text, and one
    statement each would make a section with many of them cost a read per row. Fails when
    every read is sized by the room the page has left."""
    recorded: list[pe.Recorded] = [("sales", f"k{n:02d}", {"left_out": True}) for n in range(30)]
    recorded.append(("sales", "z", {}))
    asked: list[int] = []

    async def read(after: pe.Position, want: int) -> list[pe.Recorded]:
        asked.append(want)
        return [r for r in recorded if after is None or (r[0], r[1]) > after][:want]

    async def serve(rows: Any, room: int) -> pe.Served:
        for i, (_ns, key, v) in enumerate(rows):
            if not v.get("left_out"):
                yield i, {"key": key, "text": ""}

    rows, after = await pe._walk(read, serve, None, 1, look_ahead=look_ahead)
    assert [r["key"] for r in rows] == ["z"] and after is None
    assert asked == [2, pe._BATCH + 1]


@pytest.mark.parametrize("section", ["derived_rows", "decisions"])
async def test_a_page_loads_no_more_text_at_once_than_it_has_room_for(
    record: Record, monkeypatch: pytest.MonkeyPatch, section: str
) -> None:
    """After a read whose rows all served nothing, the next read takes a batch of record
    rows, but loads the text of no more rows at once than the page still takes: here its
    one row and the one past it that names the next page."""
    kind = "decision" if section == "decisions" else "memory"
    outside = {"kind": kind, "basis": "quotes", "namespace": "vault"}
    record.put(speaker_items.PREVIEW_DERIVED, "sales", "k00", outside)
    quoted = {"kind": kind, "basis": "quotes", "namespace": "sales"}
    for n in range(1, 30):
        record.put(speaker_items.PREVIEW_DERIVED, "sales", f"k{n:02d}", quoted)
    loaded: list[list[str]] = []

    async def _rows(p, reached, *_shadows):
        loaded.append([key for _i, key, _v in reached])
        return [(i, {"key": key, "text": ""}) for i, key, _v in reached]

    async def _admin(org, ns, role):
        return ns != "vault"

    monkeypatch.setattr(pe, "_derived_rows", _rows)
    monkeypatch.setattr(pe, "_decision_rows", _rows)
    monkeypatch.setattr(pe, "key_of", lambda key: ("vault" if key == "k00" else "sales",))
    monkeypatch.setattr(pe.authz, "row_in_scope", _admin)
    p = await pe.person(ORG, _scope(), _auth(Role.ORG_ADMIN))
    rows, after = await pe.page(p, section, None, 1)
    assert [r["key"] for r in rows] == ["k01"] and after == {"ns": "sales", "key": "k01"}
    assert record.limits == [2, pe._BATCH + 1]
    assert loaded == [["k01", "k02"]]


@pytest.mark.parametrize("section", ["derived_rows", "decisions"])
async def test_rows_that_drop_once_loaded_grow_the_next_load(
    record: Record, monkeypatch: pytest.MonkeyPatch, section: str
) -> None:
    """Past a full page the look-ahead has room for one row; rows that drop once loaded
    (heads gone or withheld) double each next load up to `speaker_added.PAGE`, so the
    page loads in a few calls, not one a row. Fails when the loads stay one row each, or
    when they grow past `speaker_added.PAGE`: 60 rows that drop reach a load of 20 where
    doubling alone would load 32."""
    kind = "decision" if section == "decisions" else "memory"
    quoted = {"kind": kind, "basis": "quotes", "namespace": "sales"}
    for n in range(1, 63):
        record.put(speaker_items.PREVIEW_DERIVED, "sales", f"k{n:02d}", quoted)
    loaded: list[int] = []

    async def _rows(p, reached, *_shadows):
        loaded.append(len(reached))
        return [(i, {"key": key, "text": ""}) for i, key, _v in reached if key in ("k01", "k62")]

    monkeypatch.setattr(pe, "_derived_rows", _rows)
    monkeypatch.setattr(pe, "_decision_rows", _rows)
    monkeypatch.setattr(pe, "key_of", lambda key: ("sales",))
    p = await pe.person(ORG, _scope(), _auth(Role.ORG_ADMIN))
    rows, after = await pe.page(p, section, None, 1)
    assert [r["key"] for r in rows] == ["k01"] and after == {"ns": "sales", "key": "k01"}
    assert speaker_added.PAGE == 20
    assert loaded == [1, 1, 2, 4, 8, 16, 20, 10]


async def test_the_matched_ids_are_read_from_the_exported_namespaces_alone(
    record: Record,
) -> None:
    """One id each, from the record rows of the namespaces exported: the read is bound to
    them, so a namespace the export leaves is never read."""
    ids = [{"kind": "slack", "id_sha256": "a1", "step": "directory"}]
    record.put(speaker_items.PREVIEW_IDS, "sales", "ids", {"ids": ids})
    record.put(speaker_items.PREVIEW_IDS, "support", "ids", {"ids": ids})
    other = [{"kind": "email", "id_sha256": "b2", "step": "search"}]
    record.put(speaker_items.PREVIEW_IDS, "legal", "ids", {"ids": other})
    p = await pe.person(ORG, _scope(), None)
    matched = await pe.matched_ids(p)
    assert [(m.kind, m.id_sha256, m.step) for m in matched] == [("slack", "a1", "directory")]
    assert record.bound[-1] == ("sales", "support")


async def test_a_derived_row_found_in_two_namespaces_is_served_once(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row recorded under both exported namespaces is served under the first; a
    decision goes to `decisions` alone, and a row whose namespace the requester does not
    administer is left out."""
    quoted = {"kind": "memory", "basis": "quotes", "namespace": "sales"}
    record.put(speaker_items.PREVIEW_DERIVED, "sales", "m|1", quoted)
    record.put(speaker_items.PREVIEW_DERIVED, "support", "m|1", quoted)
    outside = {"kind": "memory", "basis": "names", "namespace": "vault"}
    record.put(speaker_items.PREVIEW_DERIVED, "support", "m|2", outside)
    decision = {"kind": "decision", "basis": "quotes", "source_keys": ["k"]}
    record.put(speaker_items.PREVIEW_DERIVED, "support", "d|1", decision)
    served: list[list[str]] = []

    async def _rows(p, reached, *_shadows):
        served.append([key for _i, key, _v in reached])
        return [(i, {"key": key}) for i, key, _v in reached]

    async def _admin(org, ns, role):
        return ns != "vault"

    monkeypatch.setattr(pe, "_derived_rows", _rows)
    monkeypatch.setattr(pe, "_decision_rows", _rows)
    monkeypatch.setattr(pe, "key_of", lambda key: ("support",))
    monkeypatch.setattr(pe.authz, "row_in_scope", _admin)
    p = await pe.person(ORG, _scope(), _auth(Role.ORG_ADMIN))
    rows, after = await pe.page(p, "derived_rows", None, 10)
    assert after is None and served == [["m|1"]]
    rows, _ = await pe.page(p, "decisions", None, 10)
    assert served[-1] == ["d|1"]


async def test_added_rows_leave_out_what_the_request_left_out_and_what_the_selection_covers(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the request leaves out, or one the selection covers, takes no place on the
    page: the page fills from the rows past them, and its position is the last row it
    served."""
    recorded = [
        ("sales", "k1", {"label": ""}),
        ("sales", "k2", {"label": "covered_by_selection"}),
        ("support", "k3", {"label": ""}),
        ("support", "k4", {"label": ""}),
        ("support", "k5", {"label": ""}),
    ]

    async def _recorded(org, preview_id, after, limit):
        return [r for r in recorded if after is None or r[:2] > after][:limit]

    kept: list[list[tuple[str, str]]] = []

    async def _exported(org, rows, forms):
        kept.append([(ns, key) for ns, key, _v in rows])
        return [{"namespace": ns, "key": key, "added": True} for ns, key, _v in rows]

    monkeypatch.setattr(pe.speaker_added, "recorded_page", _recorded)
    monkeypatch.setattr(pe.speaker_added, "exported", _exported)
    p = await pe.person(ORG, _scope(added_left_out=["support/k3"]), None)
    rows, after = await pe.page(p, "added_rows", None, 2)
    assert [r["key"] for r in rows] == ["k1", "k4"] and after == {"ns": "support", "key": "k4"}
    rows, after = await pe.page(p, "added_rows", after, 2)
    assert [r["key"] for r in rows] == ["k5"] and after is None


# Added rows read through the real `speaker_added.exported`: what a read serves each now.
EMAIL = "ana@example.com"
FORMS = keep_out.form_kinds(ORG, keep_out.Identifiers(emails=[EMAIL]), [])
LINE = f"owner: {EMAIL}"
HIGH_KEY = f"contact {EMAIL}"  # a high-sensitivity memory is matched by its key alone
# Memory ids: those of sales sort after its documents' addresses, support's before.
HIGH = "eeeeeeee-0000-4000-8000-000000000001"
WITHHELD = "eeeeeeee-0000-4000-8000-000000000002"
GONE = "eeeeeeee-0000-4000-8000-000000000003"
LOW = "11111111-0000-4000-8000-000000000004"
TEXTS = {
    ("sales", "drive://sales/plan"): f"budget\n{LINE}",
    ("sales", "drive://sales/withheld"): LINE,
    ("support", "drive://support/brief"): LINE,
    ("support", "drive://support/hidden"): LINE,
}


def _added_row(kind: str, line: str = LINE) -> dict[str, Any]:
    return {"kind": kind, "label": "", "line_sha256": [ar.line_sha256(ORG, line)]}


# The record's added rows, in (namespace, key) order.
ADDED = [
    ("sales", "drive://sales/plan", _added_row("document")),
    ("sales", "drive://sales/withheld", _added_row("document")),
    ("sales", HIGH, _added_row("memory", HIGH_KEY)),
    ("sales", WITHHELD, _added_row("memory")),
    ("sales", GONE, _added_row("memory")),
    ("support", LOW, _added_row("memory")),
    ("support", "drive://support/brief", _added_row("document")),
    ("support", "drive://support/gone", _added_row("document")),
    ("support", "drive://support/hidden", _added_row("document")),
]


@pytest.fixture
def added(monkeypatch: pytest.MonkeyPatch) -> None:
    """The heads `speaker_added.exported` reads: a document a read withholds, a memory the
    caller's label scope leaves out, a document and a memory gone since, and a row the
    caller is not shown (`_shown`)."""

    async def _shown(org, rows):
        return [r for r in rows if r[1] != "drive://support/hidden"]

    async def _served_heads(org, ns, uris):
        return {
            u: SimpleNamespace(
                row=SimpleNamespace(content=TEXTS[(ns, u)]),
                withheld=u == "drive://sales/withheld",
                served=lambda text=TEXTS[(ns, u)]: text,
            )
            for u in uris
            if (ns, u) in TEXTS
        }

    def head(ns: str, mid: str, key: str, value: str, sensitivity: str = "") -> SimpleNamespace:
        return SimpleNamespace(
            namespace=ns, agent="bot", user_id="-", session_id="-", memory_id=mid,
            memory_key=key, version=4, value_text=value, value=value,
            sensitivity=sensitivity, redacted_at=None, status="active", reach_removed=[],
        )  # fmt: skip

    memories = {
        ("sales", HIGH): (head("sales", HIGH, HIGH_KEY, "+1 555 0100", "high"), True),
        ("sales", WITHHELD): (head("sales", WITHHELD, "plan", LINE), False),
        ("support", LOW): (head("support", LOW, "note", LINE), True),
    }

    async def _heads_with_admission(org, ns, ids):
        return {i: memories[(ns, i)] for i in ids if (ns, i) in memories}

    monkeypatch.setattr(speaker_added, "_shown", _shown)
    monkeypatch.setattr(speaker_added.docs, "served_heads", _served_heads)
    monkeypatch.setattr(speaker_added.id_namespace, "heads_with_admission", _heads_with_admission)


async def test_added_rows_serve_a_high_memorys_value_and_nothing_no_read_serves(
    added: None,
) -> None:
    """A high-sensitivity memory comes with its value and the key fields its audit row
    names; a row a read withholds, one gone since and one the caller is not shown are
    absent; documents and memories come back in the record's order."""
    rows = await speaker_added.exported(ORG, ADDED, FORMS)
    assert [(r["namespace"], r["key"]) for r in rows] == [
        ("sales", "drive://sales/plan"),
        ("sales", HIGH),
        ("support", LOW),
        ("support", "drive://support/brief"),
    ]
    plan, high, low, _brief = rows
    assert plan["added"] is True and plan["text"] == TEXTS[("sales", "drive://sales/plan")]
    assert plan["lines"] == [{"line": 2, "text": LINE}]
    assert high["text"] == "+1 555 0100" and high["lines"] == [{"line": 1, "text": HIGH_KEY}]
    assert {k: high[k] for k in ("sensitivity", "memory_key", "memory_id", "version")} == {
        "sensitivity": "high",
        "memory_key": HIGH_KEY,
        "memory_id": HIGH,
        "version": 4,
    }
    assert low["text"] == LINE and "sensitivity" not in low


async def test_a_person_exports_page_audits_its_high_added_row_as_a_read_by_key(
    record: Record, added: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page that serves a high-sensitivity memory's value writes one
    `memory.sensitive_read` row for it, naming its key, id and version."""
    from server.auth.context import set_current_auth
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h

    for ns, key, value in ADDED:
        record.put(speaker_items.PREVIEW_ADDED, ns, key, value)
    reads: list[tuple[str, dict[str, Any]]] = []

    async def _emit_many(event_type, **kw):
        reads.append((event_type, kw))

    async def _emit(**kw):
        return "h"

    async def _no_receipts(x, after):
        return [], None

    async def _no_ids(p):
        return []

    async def _no_user(org, email):
        return False

    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    monkeypatch.setattr(h.audit, "emit", _emit)
    monkeypatch.setattr(h, "_receipts_page", _no_receipts)
    monkeypatch.setattr(pe, "matched_ids", _no_ids)
    monkeypatch.setattr(pe.aliases, "held_by_loom_principal", _no_user)
    set_current_auth(None)
    out = await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG, scope_type="speaker", scope_value=_scope(), requester="ops@example.com"
        )
    )
    assert out.added_rows is not None
    assert [r["key"] for r in out.added_rows.rows] == [
        "drive://sales/plan",
        HIGH,
        LOW,
        "drive://support/brief",
    ]
    [(event, kw)] = reads
    assert (event, kw["namespace"]) == ("memory.sensitive_read", "sales")
    assert kw["subjects"] == [{"memory_key": HIGH_KEY, "memory_id": HIGH, "version": 4}]


# A derived memory and a quoting decision the record holds in `sales`, each a memory head.
DERIVED = ("sales", "bot", "-", "-", f"summary of {EMAIL}")
DECISION = ("sales", "loom-decisions", "-", "-", "decision-7")
MOVED = ("sales", "bot", "-", "-", "moved")
DERIVED_ID = "dddddddd-0000-4000-8000-000000000001"
DECISION_ID = "dddddddd-0000-4000-8000-000000000002"
MOVED_ID = "dddddddd-0000-4000-8000-000000000003"


def _record_derived(record: Record) -> None:
    value = {"kind": "memory", "basis": "quotes", "namespace": "sales", "path": "p"}
    for key in (DERIVED, MOVED):
        text = derived_rows.memory_key_text("memory", key)
        record.put(speaker_items.PREVIEW_DERIVED, "sales", text, value)
    decision = {"kind": "decision", "basis": "quotes", "source_keys": ["k"]}
    record.put(speaker_items.PREVIEW_DERIVED, "sales", speaker_items.key_text(DECISION), decision)


@pytest.fixture
def clickhouse_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    """ClickHouse's heads of the derived memory, the decision and a row whose id now heads
    another key in the authority, each high, at version 2."""
    ids = {DERIVED: DERIVED_ID, DECISION: DECISION_ID, MOVED: MOVED_ID}

    async def _heads_at(org, keys, **_k):
        return {
            k: derived_rows.MemoryHead(
                *k[:4],
                memory_key=k[4],
                memory_id=ids[k],
                version=2,
                value=f'"{k[4]} v2"',
                label_set_id=0,
                gone=False,
                sensitivity="high",
            )
            for k in keys
            if k in ids
        }

    monkeypatch.setattr(derived_rows, "memory_heads_at", _heads_at)


async def test_a_person_exports_page_audits_its_high_derived_rows_as_reads_by_key(
    record: Record, clickhouse_heads: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A high-sensitivity derived memory and a high quoting decision come with their value,
    key, id and version, and the page that serves each writes a `memory.sensitive_read`
    row for it."""
    from server.auth.context import set_current_auth
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h

    _record_derived(record)
    reads: list[tuple[str, str, list[dict[str, Any]]]] = []

    async def _emit_many(event_type, **kw):
        reads.append((event_type, kw["namespace"], kw["subjects"]))

    async def _emit(**kw):
        return "h"

    async def _no_receipts(x, after):
        return [], None

    async def _no_ids(p):
        return []

    async def _no_user(org, email):
        return False

    monkeypatch.setattr(pe.pg, "enabled", lambda: False)
    monkeypatch.setattr(h.audit, "emit_many", _emit_many)
    monkeypatch.setattr(h.audit, "emit", _emit)
    monkeypatch.setattr(h, "_receipts_page", _no_receipts)
    monkeypatch.setattr(pe, "matched_ids", _no_ids)
    monkeypatch.setattr(pe.aliases, "held_by_loom_principal", _no_user)
    set_current_auth(None)
    out = await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG, scope_type="speaker", scope_value=_scope(), requester="ops@example.com"
        )
    )
    assert out.derived_rows is not None and out.decisions is not None
    [decision] = out.decisions.rows
    assert decision["text"] == '"decision-7 v2"' and decision["sensitivity"] == "high"
    assert sorted(decision) == [
        "basis", "key", "memory_id", "namespace", "sensitivity", "sources", "text", "version"
    ]  # fmt: skip
    assert [r["key"] for r in out.derived_rows.rows] == ["moved", DERIVED[4]]
    derived = [
        {"memory_key": k[4], "memory_id": i, "version": 2}
        for k, i in ((MOVED, MOVED_ID), (DERIVED, DERIVED_ID))
    ]
    quoting = [{"memory_key": "decision-7", "memory_id": DECISION_ID, "version": 2}]
    assert reads == [
        ("memory.sensitive_read", "sales", derived),
        ("memory.sensitive_read", "sales", quoting),
    ]


async def test_under_postgres_a_derived_row_serves_the_authoritys_head(
    record: Record, clickhouse_heads: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse may trail the memory authority: a derived memory revised there is served
    as revised, with the authority's sensitivity, a decision deleted there and a row whose
    id now heads another key are left out."""
    _record_derived(record)

    def head(key: tuple[str, ...], value: str, sensitivity: str) -> SimpleNamespace:
        return SimpleNamespace(
            agent=key[1], user_id=key[2], session_id=key[3], memory_key=key[4], version=5,
            value_text=value, value=value, label_set_id=0, sensitivity=sensitivity,
            status="active", redacted_at=None,
        )  # fmt: skip

    # The decision, deleted there, has no live head for its id.
    authority = {
        DERIVED_ID: head(DERIVED, '"revised"', ""),
        MOVED_ID: head((*MOVED[:4], "elsewhere"), '"other"', ""),
    }
    asked: list[tuple[str, list[str]]] = []

    async def _current(org, ns, ids):
        asked.append((ns, sorted(ids)))
        return {i: authority[i] for i in ids if i in authority}

    monkeypatch.setattr(pe.pg, "enabled", lambda: True)
    monkeypatch.setattr(pe.id_namespace, "current_heads", _current)
    p = await pe.person(ORG, _scope(), None)
    rows, after = await pe.page(p, "derived_rows", None, 10)
    assert after is None
    assert [(r["key"], r["text"]) for r in rows] == [(DERIVED[4], '"revised"')]
    assert "sensitivity" not in rows[0]
    assert asked == [("sales", sorted([DERIVED_ID, MOVED_ID]))]
    rows, after = await pe.page(p, "decisions", None, 10)
    assert rows == [] and after is None


async def test_a_page_of_items_ends_at_the_byte_budget_holding_passages_alone(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documents are loaded a few at a time and only their passages kept; a page ends at
    the item whose passages pass the byte budget, the next page starting after it."""
    text = "Ana: twelve bytes\n"
    turns = [_turn(1, "Ana", 0, 17)]
    listed = [{"hash": turn_sha256("Ana", "twelve bytes")}]
    uris = [f"doc-{n:02d}" for n in range(30)]
    for uri in uris:
        record.put(speaker_items.PREVIEW_DOC, "sales", uri, {"turns": listed})
    loads: list[int] = []

    async def _load(org, ns, wanted):
        loads.append(len(wanted))
        return {u: _doc(u, text, turns) for u in wanted}

    monkeypatch.setattr(pe.docs, "load_current", _load)
    monkeypatch.setattr(pe.settings, "erasure_export_conversation_max_bytes", 30)
    p = await pe.person(ORG, _scope(), None)
    rows, after = await pe.page(p, "items", None, 100)
    # 12 bytes an item: the third crosses 30 and ends the page.
    assert [r["source_uri"] for r in rows] == uris[:3]
    assert after == {"ns": "sales", "key": "doc-02"}
    assert loads == [speaker_added.PAGE]
    monkeypatch.setattr(pe.settings, "erasure_export_conversation_max_bytes", 1 << 20)
    rows, after = await pe.page(p, "items", after, 100)
    assert [r["source_uri"] for r in rows] == uris[3:] and after is None
    # A page with room for two rows reads two record rows and one past them, and loads
    # the two documents alone.
    loads.clear()
    record.limits.clear()
    rows, after = await pe.page(p, "items", None, 2)
    assert [r["source_uri"] for r in rows] == uris[:2]
    assert after == {"ns": "sales", "key": "doc-01"}
    assert record.limits == [3] and loads == [2]


async def test_a_person_export_answers_the_person_sections_and_records_no_identifier(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first page holds the person's sections, the per-user sections for an org-wide
    requester alone, and the person's fields; its audit row keeps the identifiers as
    hashes. A namespace admin's export holds no per-user section."""
    from server.auth.context import set_current_auth
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h

    read: list[str] = []
    audited: list[dict[str, Any]] = []

    async def _section(x, section, after):
        read.append(section)
        return [], None

    async def _shown(input, auth, *, users):
        return h.erasure_exports.Shown()

    async def _emit(**kw):
        audited.append(kw)
        return "h"

    async def _no_ids(p):
        return []

    async def _no_user(org, email):
        return False

    monkeypatch.setattr(h, "_section_page", _section)
    monkeypatch.setattr(h, "_export_shown", _shown)
    monkeypatch.setattr(h.audit, "emit", _emit)
    monkeypatch.setattr(pe, "matched_ids", _no_ids)
    export = ErasureExportInput(
        org=ORG, scope_type="speaker", scope_value=_scope(), requester="ops@example.com"
    )
    try:
        set_current_auth(_auth(Role.ORG_ADMIN))
        out = await h.handle_erasure_export(export)
        assert read == list(h.export_pages.EXPORT_SECTIONS)
        assert out.scope is not None and out.scope.user_ids == ["ana"]
        assert out.scope_sentence and out.user_erasure_sentence == USER_ERASURE_SENTENCE
        [row] = audited
        assert "ana@example.com" not in json.dumps(row["subject"]).lower()
        assert json.loads(row["subject"]["scope_value"])["preview_id"] == PREVIEW
        read.clear()
        set_current_auth(_auth(Role.ADMIN, namespaces=("sales", "support")))
        out = await h.handle_erasure_export(export)
        assert read == [*h.export_pages.PERSON_SECTIONS, h.export_pages.RECEIPTS]
        assert out.memory is None and out.scope is not None and out.scope.user_ids == []
        # An org admin's export of a person who is no Loom user holds no per-user section.
        read.clear()
        monkeypatch.setattr(pe.aliases, "held_by_loom_principal", _no_user)
        set_current_auth(_auth(Role.ORG_ADMIN))
        out = await h.handle_erasure_export(export)
        assert read == [*h.export_pages.PERSON_SECTIONS, h.export_pages.RECEIPTS]
        assert out.memory is None and out.scope is not None and out.scope.user_ids == []
    finally:
        set_current_auth(None)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_person_exports_record_shows_to_a_reader_by_the_namespaces_it_names(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run on clickhouse-local: the record is filed under `-` with the request's
    namespaces, so an org-wide read shows it, as a speaker request's row, only to a reader
    from whom none of them is hidden and who reads the collection it names. Fails when the
    record is shown as a row that keeps its names as a hash: to a reader with nothing
    hidden whatever collections they read, and to no other."""
    from server.auth.context import set_current_auth
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h
    from server.observability.store.erasure_audit import erasure_rows_shown

    audited: list[dict[str, Any]] = []

    async def _section(x, section, after):
        return [], None

    async def _emit(**kw):
        audited.append(kw)
        return "h"

    async def _no_ids(p):
        return []

    monkeypatch.setattr(h, "_section_page", _section)
    monkeypatch.setattr(h.audit, "emit", _emit)
    monkeypatch.setattr(pe, "matched_ids", _no_ids)
    set_current_auth(None)
    await h.handle_erasure_export(
        ErasureExportInput(
            org=ORG,
            scope_type="speaker",
            scope_value=_scope(namespaces=["sales", "col-research"]),
            requester="ops@example.com",
        )
    )
    [kw] = audited
    insert = (
        "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id)"
        " VALUES ({event:String}, {org:String}, {ns:String}, 'ops', {subject:String}, 'x')"
    )
    row = {"event": kw["event_type"], "org": ORG, "ns": kw["namespace"]}
    row["subject"] = json.dumps(kw["subject"])

    def shown(hidden: list[str], collections: list[str] | None) -> int:
        term, params = erasure_rows_shown(ORG, hidden, collections)
        sql = f"SELECT count() AS n FROM loom.audit_log WHERE org = {{org:String}}{term}"
        return int(run([ddl("audit_log"), insert], sql, {**row, **params})[0]["n"])

    assert (row["event"], row["ns"]) == ("erasure.exported", "-")
    assert shown(["sales"], None) == 0
    assert shown([], []) == 0
    assert shown(["support"], ["col-research"]) == 1
    assert shown([], ["col-research"]) == 1


async def test_a_continuation_reads_the_loom_user_ids_its_cursor_carries(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who is a Loom user is read on the first page alone: a continuation reads the ids
    its cursor carries, and pages a per-user section by the user id it stopped in."""
    from server.auth.context import set_current_auth
    from server.erasure.api.erasure import ErasureExportInput
    from server.erasure.app import handlers as h

    asked: list[str] = []
    positions: list[Any] = []

    async def _loom(org, email):
        asked.append(email)
        return True

    async def _user_page(export, section, after):
        positions.append((export.subjects, after))
        return [{"k": 1}], {"u": export.subjects[0][1], "k": ["x"]}

    async def _section(export, section, after):
        if section == "memory":
            return await _user_page(export, section, after)
        return [], None

    async def _shown(input, auth, *, users):
        return h.erasure_exports.Shown()

    async def _emit(**kw):
        return "h"

    async def _no_ids(p):
        return []

    monkeypatch.setattr(pe.aliases, "held_by_loom_principal", _loom)
    monkeypatch.setattr(h, "_section_page", _section)
    monkeypatch.setattr(h, "_export_shown", _shown)
    monkeypatch.setattr(h.audit, "emit", _emit)
    monkeypatch.setattr(pe, "matched_ids", _no_ids)
    export = ErasureExportInput(
        org=ORG, scope_type="speaker", scope_value=_scope(), requester="ops@example.com"
    )
    try:
        set_current_auth(_auth(Role.ORG_ADMIN))
        first = await h.handle_erasure_export(export)
        assert first.memory is not None and first.memory.next is not None
        assert asked == ["Ana@example.com"]
        page = await h.handle_erasure_export(ErasureExportInput(**first.memory.next.arguments))
        assert asked == ["Ana@example.com"] and page.memory is not None
        assert positions[-1] == ((("user_id", "ana"),), {"u": "ana", "k": ["x"]})
        # A requester who lost the org-wide role is refused 403, not told the cursor of a
        # per-user section was never issued.
        set_current_auth(_auth(Role.ADMIN, namespaces=("sales", "support")))
        with pytest.raises(AuthInsufficientError, match="section 'memory' of a person"):
            await h.handle_erasure_export(ErasureExportInput(**first.memory.next.arguments))
    finally:
        set_current_auth(None)


def test_a_person_export_takes_the_request_form_with_its_preview() -> None:
    from pydantic import ValidationError

    from server.erasure.api.erasure import ErasureExportInput

    for scope_value in (json.dumps({"namespaces": ["sales"]}), "not json"):
        with pytest.raises(ValidationError, match="speaker scope_value"):
            ErasureExportInput(
                org=ORG, scope_type="speaker", scope_value=scope_value, requester="ops@x"
            )


# ============================================================
# Per-item rows: stored in a mirror, or with a label that carries items
# ============================================================

MIRROR = "acl-0123456789abcdef01234567"
PLAIN = ("sales", "bot", "-", "-", "plain")
IN_MIRROR = (MIRROR, "bot", "-", "-", "copied")
SHADOW_OPEN = ("sales~derived", "bot", "-", "-", "open")  # a label the scope admits
SHADOW_ITEMS = ("sales~derived", "bot", "-", "-", "withheld")  # one whose items it does not
SHADOW_COPY = ("sales~derived", "bot", "-", "-", "from-copy")  # an admitted label
SHADOW_PER_ITEM = ("sales~derived", "bot", "-", "-", "items-admitted")  # items it admits
MIRROR_DECISION = (MIRROR, "loom-decisions", "-", "-", "decision-9")
DECISION_OPEN = ("sales", "loom-decisions", "-", "-", "decision-open")
# a decision whose label carries items every list admits
DECISION_PER_ITEM = ("sales~derived", "loom-decisions", "-", "-", "decision-items")


async def _export_rows(
    record: Record, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, limit: int = 2
) -> tuple[pe.Page, pe.Page]:
    """The `derived_rows` and `decisions` pages a requester whose every namespace check
    passes (as a platform admin's does) is served, with the per-item rows recorded or not."""
    from server.core import label_scope
    from server.knowledge.store.documents import DocumentRow

    def put(key: str, kind: str, stored: str) -> None:
        value = {"kind": kind, "basis": "quotes", "namespace": stored, "path": "p"}
        record.put(speaker_items.PREVIEW_DERIVED, "sales", key, value)

    put(derived_rows.memory_key_text("memory", PLAIN), "memory", "sales")
    put(derived_rows.memory_key_text("shadow", SHADOW_OPEN), "shadow", "sales~derived")
    if hidden:
        put(derived_rows.memory_key_text("memory", IN_MIRROR), "memory", MIRROR)
        put(derived_rows.memory_key_text("shadow", SHADOW_ITEMS), "shadow", "sales~derived")
        put(derived_rows.document_key(MIRROR, "drive://acme/copy"), "document", MIRROR)
        decision = {"kind": "decision", "basis": "quotes", "source_keys": ["k"]}
        record.put(
            speaker_items.PREVIEW_DERIVED,
            "sales",
            speaker_items.key_text(MIRROR_DECISION),
            decision,
        )
    labels = {
        SHADOW_OPEN: 3,
        SHADOW_ITEMS: 9,
        SHADOW_COPY: 3,
        SHADOW_PER_ITEM: 7,
        DECISION_PER_ITEM: 7,
    }

    async def heads_at(org, keys, **_k):
        return {
            k: derived_rows.MemoryHead(
                *k[:4],
                memory_key=k[4],
                memory_id=f"id-{k[4]}",
                version=2,
                value=f'"{k[4]}"',
                label_set_id=labels.get(k, 0),
                gone=False,
            )
            for k in keys
        }

    async def doc_heads(org, ns, uris):
        return {
            u: DocumentRow(
                org=org,
                namespace=ns,
                source_uri=u,
                doc_id="d",
                title="t",
                content="c",
                version=1,
                revision=1,
                ingested_at=SAID,
            )  # fmt: skip
            for u in uris
        }

    async def scope(org, targets):
        # The label scope's per-item check admits label set 3 and leaves out 9. Set 7
        # carries items every list admits: let in only where a read lets in per-item rows.
        ids = (3, 7) if label_scope.lets_in_per_item() else (3,)
        return SimpleNamespace(shadows={"sales~derived": ids})

    async def admin(org, ns, role):
        return True

    monkeypatch.setattr(pe.pg, "enabled", lambda: False)
    monkeypatch.setattr(derived_rows, "memory_heads_at", heads_at)
    monkeypatch.setattr(pe.docs, "derived_heads", doc_heads)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(pe.authz, "row_in_scope", admin)
    p = await pe.person(ORG, _scope(), _auth(Role.PLATFORM_ADMIN))
    return (
        await pe.page(p, "derived_rows", None, limit),
        await pe.page(p, "decisions", None, limit),
    )


async def test_the_export_leaves_out_every_per_item_row_with_no_figure(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row stored in a mirror, a shadow row whose label's items the requester's lists do
    not admit, and a decision in a mirror are absent: the sections' rows and cursors read
    exactly as for a person with none of them, also on a page they fill."""
    derived, decisions = await _export_rows(record, monkeypatch, hidden=True)
    assert [(r["namespace"], r["key"]) for r in derived[0]] == [
        ("sales", "plain"),
        ("sales", "open"),
    ]
    assert derived[1] is None and decisions == ([], None)
    record.rows.clear()
    assert await _export_rows(record, monkeypatch, hidden=False) == (derived, decisions)


@pytest.mark.parametrize("check", ["refused", "admitted", "none_ceiling"])
async def test_a_row_built_from_a_mirrored_copy_is_exported_only_where_the_copy_admits(
    record: Record, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    """A document and a shadow row with a readable label, recorded with one of the
    person's copies behind a mirror line among their sources: absent, in no figure, unless
    the request's per-item check admits the copy, and served then. One check runs over the
    page's distinct copies, and none under a `none` ceiling, which leaves both out."""
    from contextlib import nullcontext

    from server.auth import namespace_labels
    from server.core import label_scope
    from server.core.label_scope import ItemRef

    copy = ItemRef(MIRROR, "drive://acme/standup-copy")
    checked: list[list[ItemRef]] = []
    admitted = check == "admitted"

    async def items_admitted(org: str, items: Any) -> frozenset[ItemRef]:
        checked.append(list(items))
        return frozenset(items) if check != "refused" else frozenset()

    monkeypatch.setattr(namespace_labels, "items_admitted", items_admitted)
    sources = [["sales", "zoom://acme/planning"], [copy.mirror, copy.source_uri]]
    for key, kind, stored in (
        (derived_rows.document_key("sales", "wiki://acme/notes"), "document", "sales"),
        (derived_rows.memory_key_text("shadow", SHADOW_COPY), "shadow", "sales~derived"),
    ):
        value = {"kind": kind, "basis": "quotes", "namespace": stored, "sources": sources}
        record.put(speaker_items.PREVIEW_DERIVED, "sales", key, value)
    ceiling = label_scope.per_item_ceiling("none") if check == "none_ceiling" else nullcontext()
    with ceiling:
        (rows, after), _decisions = await _export_rows(record, monkeypatch, hidden=False, limit=10)
    copied = {"wiki://acme/notes", "from-copy"}
    assert {r["key"] for r in rows} == {"plain", "open"} | (copied if admitted else set())
    assert after is None and checked == ([] if check == "none_ceiling" else [[copy]])


def _asked(sent: bool | str) -> Any:
    """The per-item scope of an export request that sends `include_per_item` as `sent`."""
    from server.core import per_item_scope as pis

    facts = pis.RequestFacts(op="erasure.export", transport="http", own_actor="human:ops")
    return pis.bound(pis.resolve(pis.CensusClass.READ, cast(Any, sent), facts))


@pytest.mark.parametrize("sent", [True, False, "own"])
async def test_an_export_that_asks_for_no_per_item_row_serves_none(
    record: Record, monkeypatch: pytest.MonkeyPatch, sent: bool | str
) -> None:
    """A row built from one of the person's copies, a shadow row and a decision whose
    label carries items, each admitted by every list: served when the request sends
    `include_per_item` true, and absent, with no check run, when it sends false or "own"
    (the export reads no row's writer, so the requester's own writes go too): the
    sections read as for a person with no per-item row."""
    from server.auth import namespace_labels

    checked: list[Any] = []

    async def items_admitted(org: str, items: Any) -> frozenset[Any]:
        checked.append(list(items))
        return frozenset(items)

    monkeypatch.setattr(namespace_labels, "items_admitted", items_admitted)
    sources = [["sales", "zoom://acme/planning"], [MIRROR, "drive://acme/standup-copy"]]
    for key, kind, stored, of in (
        (derived_rows.document_key("sales", "wiki://acme/notes"), "document", "sales", sources),
        (derived_rows.memory_key_text("shadow", SHADOW_PER_ITEM), "shadow", "sales~derived", []),
    ):
        value = {"kind": kind, "basis": "quotes", "namespace": stored, "sources": of}
        record.put(speaker_items.PREVIEW_DERIVED, "sales", key, value)
    for decision in (DECISION_OPEN, DECISION_PER_ITEM):
        value = {"kind": "decision", "basis": "quotes", "source_keys": ["k"]}
        record.put(speaker_items.PREVIEW_DERIVED, "sales", speaker_items.key_text(decision), value)
    with _asked(sent):
        (rows, after), (decisions, then) = await _export_rows(
            record, monkeypatch, hidden=False, limit=10
        )
    per_item = {"wiki://acme/notes", "items-admitted"} if sent is True else set()
    assert {r["key"] for r in rows} == {"plain", "open"} | per_item and after is None
    per_item_decision = {"decision-items"} if sent is True else set()
    assert {r["key"] for r in decisions} == {"decision-open"} | per_item_decision
    assert then is None
    assert bool(checked) is (sent is True)


@pytest.mark.parametrize("sent", [True, False])
async def test_an_export_that_asks_for_no_per_item_row_leaves_out_such_an_added_row(
    record: Record, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    """An added document and an added memory the preview recorded as per-item derived
    rows (built from one of the person's copies): served as added rows when the request
    sends `include_per_item` true, left out when it sends false; another added row is
    served either way."""
    memory = ("sales", "bot", "-", "-", "notes")
    for kind, key in (
        ("document", derived_rows.document_key("sales", "drive://sales/notes")),
        ("memory", derived_rows.memory_key_text("memory", memory)),
    ):
        value = {"kind": kind, "state": "per_item", "per_item": True, "line": MIRROR}
        record.put(speaker_items.PREVIEW_DERIVED, "sales", key, value)
    recorded = [
        ("sales", "drive://sales/notes", {"kind": "document", "label": ""}),
        ("sales", "drive://sales/plan", {"kind": "document", "label": ""}),
        (
            "sales",
            "m-1",
            {"kind": "memory", "label": "", "mkey": list(memory[1:]), "memory_id": "m-1"},
        ),
    ]

    async def _recorded(org, preview_id, after, limit):
        return [r for r in recorded if after is None or r[:2] > after][:limit]

    async def _exported(org, rows, forms):
        return [{"namespace": ns, "key": key, "added": True} for ns, key, _v in rows]

    async def preview_keys(org, preview_id, kind, keys, *, flag="", **_k):
        held = record.rows.get((kind, "sales"), {})
        return {k for k in keys if k in held and (not flag or json.loads(held[k]).get(flag))}

    monkeypatch.setattr(pe.speaker_added, "recorded_page", _recorded)
    monkeypatch.setattr(pe.speaker_added, "exported", _exported)
    monkeypatch.setattr(speaker_items, "preview_keys", preview_keys)
    p = await pe.person(ORG, _scope(), None)
    with _asked(sent):
        rows, after = await pe.page(p, "added_rows", None, 10)
    every = ["drive://sales/notes", "drive://sales/plan", "m-1"]
    assert [r["key"] for r in rows] == (every if sent else ["drive://sales/plan"])
    assert after is None


async def test_a_row_linked_past_the_search_bound_is_never_exported(
    record: Record, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document recorded with a mirror with no address among its sources (linked to a
    document of a mirror whose copies the preview read only up to its bound): no list
    admits that item, so the row is absent, in no figure, with no check run for it, even
    where the check admits every item."""
    from server.auth import namespace_labels

    checked: list[Any] = []

    async def items_admitted(org: str, items: Any) -> frozenset[Any]:
        checked.append(list(items))
        return frozenset(items)

    monkeypatch.setattr(namespace_labels, "items_admitted", items_admitted)
    value = {
        "kind": "document",
        "basis": "quotes",
        "namespace": "sales",
        "sources": [[MIRROR, ""], ["sales", "zoom://acme/planning"]],
    }
    key = derived_rows.document_key("sales", "wiki://acme/notes")
    record.put(speaker_items.PREVIEW_DERIVED, "sales", key, value)
    (rows, after), _decisions = await _export_rows(record, monkeypatch, hidden=False, limit=10)
    assert {r["key"] for r in rows} == {"plain", "open"}
    assert after is None and checked == []


async def test_added_rows_in_a_mirror_or_a_shadow_are_never_exported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recorded added row the identifier search could not have resolved, as a forged
    record would hold it, is served to no one."""

    async def reach(org, ns, role):
        return True

    monkeypatch.setattr(speaker_added.authz, "row_reach", reach)
    rows = [
        (MIRROR, "drive://acme/copy", {"kind": "document", "label": ""}),
        ("sales~derived", "dddddddd-0000-4000-8000-000000000009", {"kind": "memory"}),
    ]
    assert await speaker_added.exported(ORG, rows, {}) == []
