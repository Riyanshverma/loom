"""The statements a decision sample draws and answers by, run on clickhouse-local against
the real `loom.decision_sources`, `loom.documents` and `loom.decision_strata`: each
origin's first mined decisions and documents in the seed's hash order, a decision by its
first live edge and a document by its item time, the documents at every spelling of a
linked address, read in one statement however many addresses it binds, the reader's
label condition on every link read and, with the withhold term, on every document read
and on the first document of every decision drawn, and a user's and a namespace's erasure
of the rows a draw writes."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import ch_params, label_scope, naming
from server.core.label_scope import LabelScope
from server.erasure.store import steps_ledgers
from server.erasure.store.predicates import STRATA_PERSON_UP_TO
from server.knowledge.app import decision_strata as app
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain import addresses, hidden_text
from server.knowledge.domain.decision_strata import SampleRule
from server.knowledge.store import decision_strata as store
from server.knowledge.store import documents
from server.memory.domain.lineage import EXTRACTOR_AGENT, item_time_of
from server.memory.store.decision_sample import mined_candidates
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "policies"


def _quoted(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


# --- the precision sample ---------------------------------------------------------------


def _edge(
    key: str,
    origin: str,
    uri: str,
    said: str,
    *,
    source: str = "calls",
    state: str = "live",
    memory_id: int = 1,
    version: int = 1,
) -> str:
    return (
        "INSERT INTO loom.decision_sources (org, namespace, agent, memory_key, doc_namespace,"
        " source_uri, memory_id, source_name, doc_revision, origin, item_type, item_time,"
        f" state, version) VALUES ('{ORG}', '{NS}', '{EXTRACTOR_AGENT}', '{key}', '{NS}',"
        f" {_quoted(uri)}, '00000000-0000-0000-0000-{memory_id:012d}', '{source}', 7,"
        f" '{origin}', 'other_document', '{said}', '{state}', {version})"
    )


EDGES = (
    *(_edge(f"m{n}", "meeting", f"rec://m{n}", f"2027-01-0{n} 10:00:00") for n in range(1, 5)),
    _edge("c1", "chat", "chat://c1", "2027-01-05 10:00:00", source="chat"),
    # First said in a chat, then in a meeting; an earlier edge that is no longer live is
    # not where it was first said. The newest edge names its current memory id.
    _edge("x", "meeting", "rec://x-old", "2026-12-01 10:00:00", state="retired"),
    _edge("x", "chat", "chat://x", "2027-01-02 10:00:00", source="chat"),
    _edge("x", "meeting", "rec://x", "2027-02-01 10:00:00", memory_id=2, version=2),
    # A source the draw does not take, and a decision first said before the window.
    _edge("n1", "chat", "chat://n1", "2027-01-03 10:00:00", source="notes"),
    _edge("old", "meeting", "rec://old", "2026-06-01 10:00:00"),
)
# Every address `EDGES` names.
EDGE_ADDRESSES = (
    *(f"rec://m{n}" for n in range(1, 5)),
    *("chat://c1", "rec://x-old", "chat://x", "rec://x", "chat://n1", "rec://old"),
)


async def _mined(
    per_origin: int,
    *edges: str,
    documents: Sequence[str] | None = None,
    seed: int = 4821,
    exclude: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    """`mined_candidates` over `edges` (`EDGES`) and `documents`, by default one stored
    document at every address `EDGES` names."""
    edges = edges or EDGES
    documents = [_doc(u) for u in EDGE_ADDRESSES] if documents is None else documents
    return await mined_candidates(
        ORG,
        [NS],
        origins=("meeting", "chat"),
        per_origin=per_origin,
        seed=seed,
        since=datetime(2027, 1, 1),
        until=datetime(2027, 3, 31),
        sources=("calls", "chat"),
        exclude=exclude,
        ch=LocalCH(  # type: ignore[arg-type]
            ddl("decision_sources"), ddl("documents"), *edges, *documents
        ),
    )


async def test_each_origin_draws_its_own_first_decisions_by_their_first_live_edge() -> None:
    every = await _mined(4)
    assert {r["memory_key"] for r in every if r["origin"] == "meeting"} == {"m1", "m2", "m3", "m4"}
    assert {r["memory_key"] for r in every if r["origin"] == "chat"} == {"c1", "x"}
    (x,) = [r for r in every if r["memory_key"] == "x"]
    assert (x["source_uri"], x["doc_namespace"], int(x["doc_revision"])) == ("chat://x", NS, 7)
    assert (x["source_name"], x["memory_id"]) == ("chat", "00000000-0000-0000-0000-000000000002")

    capped = await _mined(3)
    meetings = [r["memory_key"] for r in every if r["origin"] == "meeting"]
    # each origin's own first rows in the hash order, whatever the other origin holds
    assert [r["memory_key"] for r in capped if r["origin"] == "meeting"] == meetings[:3]
    assert {r["memory_key"] for r in capped if r["origin"] == "chat"} == {"c1", "x"}


async def test_a_decision_said_twice_at_one_time_is_filed_under_one_edge() -> None:
    """Fails when which of two live edges said at the same time counts as first depends on
    the order the edges are read in: the same seed would file the decision under another
    origin or document."""
    said = "2027-01-04 10:00:00"
    for edges in (
        (_edge("t", "meeting", "rec://t", said), _edge("t", "chat", "chat://t", said)),
        (_edge("t", "chat", "chat://t", said), _edge("t", "meeting", "rec://t", said)),
    ):
        (row,) = await _mined(4, *edges, documents=[_doc("rec://t"), _doc("chat://t")])
        assert (row["origin"], row["source_uri"]) == ("chat", "chat://t")


# --- the linked documents ---------------------------------------------------------------

LINK = "https://wiki.example.com/page/a"
# Every spelling of the link's canonical address a document may be stored at.
SPELLINGS = (
    LINK,
    "https://WIKI.Example.COM/page/a",
    "https://wiki.example.com/page/a#intro",
    " https://wiki.example.com/page/a",
    "https://wiki.example.com/page/a#0f8e3c1a-1111-4222-8333-944455556666",
)
# Cuts as the link does, at another address: the caller's key check drops it.
CUT_ALIKE = "https://wiki.example.com/Page/a"


def _doc(
    uri: str,
    *,
    ns: str = NS,
    source: str = "wiki",
    superseded: bool = False,
    removed: Sequence[str] = (),
    label_set: int = 0,
    **fields: str,
) -> str:
    metadata = json.dumps({"source_name": source, "ingested_format": "markdown", **fields})
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata,"
        f" version, superseded_at, reach_removed, label_set_id) VALUES ('{ORG}', '{ns}',"
        f" {_quoted(uri)}, 'text', [], {_quoted(metadata)}, 1,"
        f" {'now()' if superseded else 'NULL'}, [{', '.join(map(_quoted, removed))}],"
        f" {label_set})"
    )


DOCS = (
    *(_doc(uri) for uri in SPELLINGS),
    _doc(CUT_ALIKE),
    _doc("https://wiki.example.com/page/b"),
    _doc(LINK, ns="other"),
    _doc("https://wiki.example.com/page/a#outline", source="drive"),
    _doc("https://wiki.example.com/page/a#draft", superseded=True),
)


class _Counted(LocalCH):
    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.statements = 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.statements += 1
        return await super().query_all(sql, params)


async def test_the_documents_at_a_linked_address_are_found_at_every_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = _Counted(ddl("documents"), *DOCS)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    # more addresses than one form field carries, the link's last
    others = [f"https://wiki.example.com/{'x' * 80}/{n}" for n in range(3000)]
    assert not ch_params.fits([*others, LINK])
    rows = await store.documents_at(ORG, NS, ["wiki"], [*others, LINK])
    assert local.statements == 1
    found = {r["source_uri"] for r in rows}
    assert found == {*SPELLINGS, CUT_ALIKE}
    key = addresses.key(ORG, LINK)
    assert {u for u in found if addresses.key(ORG, u) == key} == set(SPELLINGS)
    assert {(r["source_name"], r["ingested_format"]) for r in rows} == {("wiki", "markdown")}


async def test_no_document_is_read_for_no_address(monkeypatch: pytest.MonkeyPatch) -> None:
    local = _Counted(ddl("documents"), *DOCS)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    assert await store.documents_at(ORG, NS, ["wiki"], []) == []
    assert local.statements == 0


# --- the labelling candidates ------------------------------------------------------------

# A window every document written now is dated in.
EVER = (datetime(2000, 1, 1), datetime(2099, 12, 31))


def _docs_of(count: int, prefix: str, **fields: str) -> str:
    """One statement inserting `count` live documents of the source `wiki`, at `<prefix>0`
    to `<prefix><count - 1>`, with `fields` in their metadata."""
    metadata = json.dumps({"source_name": "wiki", **fields})
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata,"
        f" version) SELECT '{ORG}', '{NS}', concat({_quoted(prefix)}, toString(number)),"
        f" 'text', [], {_quoted(metadata)}, 1 FROM numbers({count})"
    )


async def test_a_small_origin_takes_its_own_first_documents_beside_a_large_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the documents of an origin with a few are cut by the rows of one with
    hundreds: each origin's share is its own first documents in the seed's hash order."""
    local = LocalCH(
        ddl("documents"),
        _docs_of(400, "chat://c", source_kind="slack"),
        _docs_of(5, "rec://m", ingested_format="transcript"),
    )
    monkeypatch.setattr(store.ch, "get_client", lambda: local)

    async def by_origin(per: int) -> dict[str, list[str]]:
        found = await store.document_candidates(
            ORG, [NS], ["wiki"], seed=4821, per=per, since=EVER[0], until=EVER[1]
        )
        out: dict[str, list[str]] = defaultdict(list)
        for r in app._in_hash_order(found):
            out[app._origin(r)].append(r["source_uri"])
        return out

    every = await by_origin(1000)
    assert (len(every["chat"]), len(every["meeting"])) == (400, 5)
    assert await by_origin(3) == {"chat": every["chat"][:3], "meeting": every["meeting"][:3]}


# Each document's metadata: a meeting by its start, any other by its source date.
DATED = {
    "rec://in": {
        "source_kind": "recording",
        "source_created_at": "2027-03-30T10:00:00Z",
        "source_modified_at": "2027-04-02T10:00:00Z",
    },
    "rec://before": {
        "source_kind": "recording",
        "source_created_at": "2026-12-30T10:00:00Z",
        "source_modified_at": "2027-01-02T10:00:00Z",
    },
    "rec://no-start": {"source_kind": "recording", "source_modified_at": "2027-02-01T10:00:00Z"},
    "chat://in": {
        "source_kind": "slack",
        "source_created_at": "2026-12-01T10:00:00Z",
        "source_modified_at": "2027-02-01T10:00:00Z",
    },
    "chat://after": {
        "source_kind": "slack",
        "source_created_at": "2027-02-01T10:00:00Z",
        "source_modified_at": "2027-04-02T10:00:00Z",
    },
}


async def test_a_document_is_drawn_by_the_item_time_its_decisions_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the documents are drawn by another time than the item time a decision
    said in them is dated by: a meeting that started in the window and changed after it
    would be in the precision sample and never a labelling candidate."""
    since, until = datetime(2027, 1, 1), datetime(2027, 3, 31)
    local = LocalCH(ddl("documents"), *(_doc(u, **md) for u, md in DATED.items()))
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    found = await store.document_candidates(
        ORG, [NS], ["wiki"], seed=1, per=10, since=since, until=until
    )
    in_window = {
        u
        for u, md in DATED.items()
        if (at := item_time_of(md)) is not None and since <= at.replace(tzinfo=None) <= until
    }
    assert (
        {r["source_uri"] for r in found}
        == in_window
        == {
            "rec://in",
            "rec://no-start",
            "chat://in",
        }
    )


# --- the reader's label condition -------------------------------------------------------

ENTRY = "finance#0:default_label"
SHADOW = naming.shadow_of(NS)
LABELLED = (
    _doc("doc://open"),
    _doc("doc://held", removed=(ENTRY,)),
    _doc("doc://gone", superseded=True),
    _doc("doc://held-gone", superseded=True, removed=(ENTRY,)),
    # A shadow row the reader may read: a list shows it, a draw takes the namespace's own.
    _doc("doc://derived", ns=SHADOW, label_set=7),
)


@pytest.fixture
def hiding(monkeypatch: pytest.MonkeyPatch) -> LocalCH:
    """A reader whose scope leaves out the rows carrying `ENTRY` and reads label set 7 of
    the namespace's shadow, over `LABELLED`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {t: (ENTRY,) for t in targets or ()}
        return LabelScope(targets=targets, unheld=unheld, shadows={SHADOW: (7,)})

    local = LocalCH(ddl("documents"), *LABELLED)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    return local


async def test_a_draw_takes_no_document_the_readers_label_condition_leaves_out(
    hiding: LocalCH,
) -> None:
    """Fails when a draw's candidates or linked documents hold a row whose removal lapsed
    for the caller, or a shadow's row: the task would name a document the caller's list
    leaves out, or one stored outside the namespace."""
    found = await store.document_candidates(
        ORG, [NS], ["wiki"], seed=1, per=10, since=EVER[0], until=EVER[1]
    )
    assert [r["source_uri"] for r in found] == ["doc://open"]
    linked = ["doc://open", "doc://held", "doc://derived"]
    at = await store.documents_at(ORG, NS, ["wiki"], linked)
    assert [r["source_uri"] for r in at] == ["doc://open"]


def _marked(uri: str, reason: str) -> str:
    """A live document of the source `wiki` at `uri` whose text holds one passage hidden
    for `reason`."""
    text, passage = "Ship it <!-- x --> now.", "<!-- x -->"
    start = text.index(passage)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(passage), reason, "", start, start + len(passage)
    )
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata,"
        f" version, hidden_checked, hidden_json) VALUES ('{ORG}', '{NS}', {_quoted(uri)},"
        f" {_quoted(text)}, [], {_quoted(json.dumps({'source_name': 'wiki'}))}, 1, 1,"
        f" {_quoted(hidden_text.spans_json([span], checked=True))})"
    )


async def test_a_draw_takes_no_document_holding_a_detected_hidden_passage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a draw samples, or joins to a set, a document a report never scores: one
    holding a passage reads leave out (an HTML comment, a held secret). A hidden slide is
    served, so its document is drawn."""
    local = LocalCH(
        ddl("documents"),
        _docs_of(2, "doc://plain"),
        _marked("doc://comment", hidden_text.COMMENT),
        _marked("doc://held", hidden_text.HELD),
        _marked("doc://slide", "hidden_slide"),
    )
    monkeypatch.setattr(store.ch, "get_client", lambda: local)
    found = await store.document_candidates(
        ORG, [NS], ["wiki"], seed=1, per=10, since=EVER[0], until=EVER[1]
    )
    drawn = ["doc://plain0", "doc://plain1", "doc://slide"]
    assert sorted(r["source_uri"] for r in found) == drawn
    at = await store.documents_at(ORG, NS, ["wiki"], ["doc://comment", "doc://held", *drawn])
    assert sorted(r["source_uri"] for r in at) == drawn


def _end(
    other: str, *, ns: str = NS, removed: int = 0, entries: Sequence[str] = (), label_set: int = 0
) -> str:
    """A live link end at `LINK`'s key, stated by an item of `ns`, naming `other`."""
    return (
        "INSERT INTO loom.item_link_ends (org, end_key, relation, direction, namespace,"
        " owner_uri, other_key, other_address, removed, version, reach_removed,"
        f" label_set_id) VALUES ('{ORG}', {addresses.key(ORG, LINK)}, 'mentions', 'out',"
        f" '{ns}', {_quoted(LINK)}, {addresses.key(ORG, other)}, {_quoted(other)},"
        f" {removed}, 1, [{', '.join(map(_quoted, entries))}], {label_set})"
    )


async def test_a_draw_follows_no_link_the_readers_label_condition_leaves_out(
    hiding: LocalCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a draw follows a link that carries a removal lapsed for the caller, or a
    shadow's link: a link copies the label of the item that states it, so its set would
    take a document through a statement the caller's list leaves out."""
    ends = LocalCH(
        ddl("item_link_ends"),
        _end("doc://open"),
        _end("doc://held", entries=(ENTRY,)),
        _end("doc://derived", ns=SHADOW, label_set=7),
        _end("doc://retracted", removed=1),
        _end("entity:person/ada"),
    )
    monkeypatch.setattr(store.ch, "get_client", lambda: ends)
    rows = await store.linked_addresses(ORG, NS, [addresses.key(ORG, LINK)], seed=1, per=10)
    assert [r["other_address"] for r in rows] == ["doc://open"]


async def test_an_item_is_admitted_when_the_readers_label_condition_keeps_its_document(
    hiding: LocalCH,
) -> None:
    """Fails when the item check admits a document whose removal lapsed for the reader,
    live or deleted, or leaves out a deleted one it keeps."""
    asked = [(NS, u) for u in ("doc://open", "doc://held", "doc://gone", "doc://held-gone")]
    admitted = await documents.admitted_at(ORG, [*asked, (NS, "doc://none")], ch=hiding)
    assert admitted == {(NS, "doc://open"), (NS, "doc://gone")}
    assert await documents.admitted_at(ORG, [], ch=hiding) == set()


# A copy address of an assigned source whose connection nobody verified within the bound.
SOURCE_ID = "0f8e3c1a-1111-4222-8333-944455556666"


async def test_a_decision_is_drawn_only_when_the_readers_read_serves_its_first_document(
    hiding: LocalCH,
) -> None:
    """Fails when the precision sample takes a decision first said in a document whose
    removal lapsed for the caller or in a copy a read withholds, or takes each origin's
    share before leaving those out: the two samples of one rule would be drawn over
    different documents, and an origin would read short beside decisions it holds."""
    copy = f"source-doc:{SOURCE_ID}/notes/standup"
    said = {
        "open": "doc://open",
        "held": "doc://held",
        "gone": "doc://gone",
        "held-gone": "doc://held-gone",
        "copy": copy,
    }
    edges = [_edge(k, "meeting", uri, "2027-01-02 10:00:00") for k, uri in said.items()]
    withheld = Withheld(pairs=frozenset({(NS, SOURCE_ID)}))
    for seed in range(6):  # some seed ranks a left-out decision among the first two
        drawn = await _mined(
            2, *edges, documents=[*LABELLED, _doc(copy)], seed=seed, exclude=withheld.sql
        )
        assert sorted(r["memory_key"] for r in drawn) == ["gone", "open"], seed


# --- a user erasure of a draw's rows ------------------------------------------------------


@pytest.fixture
def as_principal() -> Iterator[Callable[..., None]]:
    """Binds the request's principal: a person, or a process acting for an end user."""

    def bind(subject: str, *, read_user_id: str = "", process: bool = False) -> None:
        set_current_auth(
            AuthInfo(
                subject=subject,
                org=ORG,
                namespaces=(NS, "other"),
                roles=(),
                is_service_account=process,
                read_user_id=read_user_id,
            )
        )

    yield bind
    set_current_auth(None)


RULE = SampleRule(
    origins=("meeting",),
    precision_per_origin=0,
    documents_per_origin=1,
    linked=False,
    since=datetime(2027, 1, 1, tzinfo=UTC),
    until=datetime(2027, 3, 31, tzinfo=UTC),
    sources=(),
    seed=7,
)


def _drawn_rows(namespace: str, *stored_in: str) -> list[dict[str, Any]]:
    """The rows of a draw in `namespace` by the bound principal: one document stored in
    each of `stored_in`, by default one in `namespace`."""
    out = app._Draw(ORG, namespace, RULE, Withheld().sql)
    for item_namespace in stored_in or (namespace,):
        out.item(
            "labelling",
            item_namespace,
            "doc://a",
            origin="meeting",
            item_namespace=item_namespace,
            source_uri="doc://a",
            revision=1,
            source_name="wiki",
            per_item=int(item_namespace != namespace),
        )
    return out.rows


async def test_a_user_erasure_deletes_the_rows_of_the_draws_made_by_or_for_the_user(
    tmp_path: Path, as_principal: Callable[..., None]
) -> None:
    """Fails when a user erasure misses a row of a draw the user made (its `actor`) or one
    a process made for them as end user (its `user_id`), whatever case the token spells
    them in, or deletes another person's draw."""
    as_principal("Ada@Example.com")
    rows = _drawn_rows(NS)
    as_principal("sync-bot", read_user_id="ADA@example.com", process=True)
    rows += _drawn_rows("other")
    as_principal("bob@example.com")
    kept = _drawn_rows(NS)
    assert {(r["actor"], r["user_id"]) for r in rows} == {
        ("human:Ada@Example.com", "-"),
        ("process:sync-bot", "ADA@example.com"),
    }
    ch = KeptCH(tmp_path, ddl("decision_strata"))
    await ch.insert(store.TABLE, [*rows, *kept])

    census = (
        f"SELECT count() AS n FROM {store.TABLE}"
        f" WHERE org = {{org:String}} AND {STRATA_PERSON_UP_TO}"
    )
    ada = {
        "org": ORG,
        "spellings": ["ada@example.com"],
        "recorded_at": datetime.now(UTC).replace(tzinfo=None) + timedelta(minutes=1),
    }
    assert (await ch.query_one(census, ada))["n"] == len(rows) == 4
    deleted = await steps_ledgers.delete_decision_strata_by_user(  # type: ignore[arg-type]
        ORG, ada["spellings"], ch=ch
    )
    assert deleted == len(rows)
    assert (await ch.query_one(census, ada))["n"] == 0
    left = await ch.query_all(f"SELECT actor FROM {store.TABLE}")
    assert [r["actor"] for r in left] == ["human:bob@example.com"] * len(kept)


async def test_a_mirrors_erasure_deletes_its_items_and_the_namespaces_every_row(
    tmp_path: Path, as_principal: Callable[..., None]
) -> None:
    """Fails when an erasure of a mirror, by its name or in a list, keeps an item stored in
    it or deletes a row of the namespace's own, or when the namespace's erasure keeps a
    row of its tasks."""
    as_principal("ada@example.com")
    mirror = naming.new_mirror_name()
    ch = KeptCH(tmp_path, ddl("decision_strata"))
    await ch.insert(store.TABLE, _drawn_rows(NS, NS, mirror))
    rows = f"SELECT row_kind, item_namespace FROM {store.TABLE} ORDER BY row_kind, item_namespace"
    assert (
        await steps_ledgers.delete_decision_strata_by_namespace(  # type: ignore[arg-type]
            ORG, [mirror], ch=ch
        )
        == 1
    )
    assert [(r["row_kind"], r["item_namespace"]) for r in await ch.query_all(rows)] == [
        ("item", NS),
        ("task", ""),
    ]
    await ch.insert(store.TABLE, _drawn_rows(NS, mirror))
    assert (
        await steps_ledgers.delete_decision_strata_by_namespace(  # type: ignore[arg-type]
            ORG, mirror, ch=ch
        )
        == 1
    )
    assert (
        await steps_ledgers.delete_decision_strata_by_namespace(  # type: ignore[arg-type]
            ORG, NS, ch=ch
        )
        == 3
    )
    assert await ch.query_all(rows) == []
