"""The statements of the lineage edge store (`server.memory.store.decision_sources`),
against a recording client: scope before FINAL, bound values, a rewrite that lands only
over the version read, read-backs that compare what was written, and lists sliced to one
form field."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import Any

import pytest

from server.core import ch_params
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import decision_sources as store
from tests.unit import schema_ddl
from tests.unit.ch_fake import RecordingCH

AGENT = "loom-decisions"


def _edge(key: str = "decision:k", uri: str = "doc.md", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=("ns", AGENT, "-", "-", key),
        doc_namespace="docs",
        source_uri=uri,
        memory_id="00000000-0000-0000-0000-000000000001",
        section="Intro",
        doc_revision=2,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(Quote("ship it", None, "", None, None, None, ""),),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        version=10,
    )
    base.update(over)
    return LineageEdge(**base)


def _bound_fits(ch: RecordingCH) -> None:
    for s in ch.calls:
        for name, value in s.params.items():
            width = len(ch_params.format_bind_value(value).encode())
            assert width <= ch_params.FIELD_BYTES, (name, width)


def _outer_list(sql: str) -> str:
    return sql.split("SELECT", 1)[1].split("FROM (", 1)[0]


def test_the_column_list_is_the_tables() -> None:
    assert list(store._TABLE_COLUMNS) == schema_ddl.column_names("decision_sources")


async def test_reads_scope_before_final_and_bind_every_value() -> None:
    ch = RecordingCH().on("FROM loom.decision_sources", [])
    await store.edges_of_decisions("o", [("ns", AGENT, "-", "-", "k")], ch=ch)
    await store.edges_of_documents("o", "docs", ["a.md"], namespace="ns", ch=ch)
    await store.edges_of_documents("o", "docs", ["a.md"], ch=ch)
    by_keys, in_ns, org_wide = ch.statements()
    assert "PREWHERE (org, namespace, agent, user_id, session_id, memory_key)" in by_keys.sql
    assert by_keys.params["keys"] == [("o", "ns", AGENT, "-", "-", "k")]
    assert "namespace = {ns:String}" in in_ns.sql and in_ns.params["ns"] == "ns"
    assert "namespace = {ns:String}" not in org_wide.sql.replace("doc_namespace", "")
    for s in (in_ns, org_wide):
        assert s.params["uris"] == ["a.md"] and "LIMIT {lim:UInt32}" in s.sql


async def test_a_document_read_past_its_bound_is_a_defect() -> None:
    row = {c: "" for c in store._TABLE_COLUMNS}
    ch = RecordingCH().on("FROM loom.decision_sources", [row] * (store._DOCUMENT_EDGES_MAX + 1))
    with pytest.raises(RuntimeError):
        await store.edges_of_documents("o", "docs", ["a.md"], ch=ch)


def _plain_answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The heads after a plain rewrite that landed for every key."""
    return [
        dict(
            zip(store._KEY_COLUMNS.split(", "), key, strict=True),
            version=ver + 1,
            state=params["state"],
            cause=params["cause"],
            kept_by=params["kept_by"],
            pass_id=params["pass_id"],
            judged_version=jv,
            quotes="[]",
        )
        for key, ver, jv in zip(params["keys"], params["vers"], params["jvs"], strict=True)
    ]


async def test_set_edge_state_rewrites_from_the_stored_row_at_the_version_read() -> None:
    ch = RecordingCH().on("SELECT namespace, agent", _plain_answer)
    edge = _edge()
    n = await store.set_edge_state([edge], state="retired", cause="deleted", pass_id="p", ch=ch)
    assert n == 1
    insert, back = ch.statements()
    assert insert.kind == "execute" and insert.sql.startswith("INSERT INTO loom.decision_sources")
    assert "FROM loom.decision_sources FINAL" in insert.sql
    outer = _outer_list(insert.sql)
    assert " AS " not in outer
    for column in store._TABLE_COLUMNS:
        assert re.search(rf"\b{column}\b", outer) or column in store._STATE_COLUMNS, column
    assert "version = arrayElement({vers:Array(UInt64)}, i)" in insert.sql
    assert "version + 1" in outer
    assert "if(state != {state:String}, now64(3), changed_at)" in outer
    assert not {"quotes", "check_flags", "section", "memory_id"} & set(insert.params)
    assert insert.params["keys"] == [store.edge_key(edge)] and insert.params["vers"] == [10]
    assert "FINAL" in back.sql
    for column in ("version", "state", "cause", "kept_by", "pass_id", "judged_version", "quotes"):
        assert re.search(rf"\b{column}\b", back.sql.split("FROM")[0]), column


async def test_a_read_back_another_writer_won_counts_nothing() -> None:
    def other(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [r | {"state": "refused", "pass_id": ""} for r in _plain_answer(sql, params)]

    ch = RecordingCH().on("SELECT namespace, agent", other)
    assert await store.set_edge_state([_edge()], state="retired", cause="deleted", ch=ch) == 0


async def test_scrub_text_empties_the_quotes_and_flags_only() -> None:
    ch = RecordingCH().on("SELECT namespace, agent", _plain_answer)
    await store.set_edge_state(
        [_edge(state="kept")], state="kept", cause="retention", scrub_text=True, ch=ch
    )
    outer = _outer_list(ch.statements()[0].sql)
    assert "'[]'" in outer and outer.count("'[]'") == 2
    # The speaker and its person keys go with the quotes.
    assert outer.count("''") == 1 and ", [], " in outer
    for column in ("section", "source_uri", "doc_user_id", "outcome_quote_sha256"):
        assert re.search(rf"(^|, ){column}(,|$)", outer.strip()), column
    ch = RecordingCH().on("SELECT namespace, agent", _plain_answer)
    await store.set_edge_state([_edge(state="kept")], state="kept", cause="retention", ch=ch)
    assert "'[]'" not in _outer_list(ch.statements()[0].sql)


async def test_the_deleted_form_writes_the_address_less_row_then_deletes_the_read() -> None:
    def blank(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        columns = store._KEY_COLUMNS.split(", ")
        return [
            dict(zip(columns, key, strict=True), state="deleted", cause="retention", pass_id="p")
            for key in params["blank"]
        ]

    ch = RecordingCH().on("SELECT namespace, agent", blank)
    edge = _edge()
    n = await store.set_edge_state([edge], state="deleted", cause="retention", pass_id="p", ch=ch)
    assert n == 1
    insert, delete, back = ch.statements()
    outer = _outer_list(insert.sql)
    # quotes, check flags; section, address, uploader and speaker; speaker keys
    assert outer.count("'[]'") == 2 and outer.count("''") == 4 and ", [], " in outer
    assert delete.sql.lstrip().startswith("DELETE FROM loom.decision_sources")
    assert "version <= arrayElement({vers:Array(UInt64)}" in delete.sql
    assert back.params["keys"] == [store.edge_key(edge)]
    assert back.params["blank"] == [(*store.edge_key(edge)[:6], "")]
    assert all(re.search(rf"\b{c}\b", back.sql) for c in ("state", "cause", "pass_id"))


async def test_the_erasure_form_deletes_the_keys_then_reads_what_is_left() -> None:
    ch = RecordingCH().on("SELECT DISTINCT memory_key", [])
    n = await store.set_edge_state(
        [_edge(), _edge(uri="b.md")], state="deleted", cause="erasure", ch=ch
    )
    assert n == 2 and ch.inserted("decision_sources") == []
    delete, read = ch.statements()
    assert delete.sql.lstrip().startswith("DELETE FROM loom.decision_sources")
    assert "version <= {now:UInt64}" in delete.sql and delete.params["keys"] == ["decision:k"]
    assert "FINAL" not in read.sql


def _said(text: str, record_id: str = "") -> Quote:
    return Quote(text, None, "", None, None, None, "", record_id=record_id)


def _stamped(edge: LineageEdge, ids: list[str], active: str | None = None) -> Any:
    """The quotes' texts and the speaker a version stamp leaves, None when untouched."""
    values = store._unstamped(edge, ids, active, "redact")
    if values is None:
        return None
    quotes, _flags, speaker, keys, _cause = values
    return [q["text"] for q in json.loads(quotes)], speaker, keys


def test_a_version_stamp_takes_each_quote_whose_versions_it_names_all_of() -> None:
    """Fails when a stamp keeps a quote that supports only stamped versions (an untagged
    one included), takes one another version still holds, keeps the speaker once no
    quote is left or no other version is supported, or rewrites an edge it changes
    nothing on."""
    tagged = _edge(
        quotes=(_said("two", "v1"), _said("one", "v2")),
        record_ids=("v1", "v2"),
        speaker="Ben",
        speaker_keys=("k-ben",),
    )
    assert _stamped(tagged, ["v1"]) == (["one"], "Ben", ["k-ben"])
    once = replace(tagged, quotes=(_said("one", "v2"),))
    # One version at a time: once no quote is left, the speaker goes too.
    assert _stamped(once, ["v2"]) == ([], "", [])
    assert _stamped(tagged, ["v3"]) is None

    # An untagged quote supports the edge's versions: it goes with the last of them.
    shared = replace(tagged, quotes=(_said("both"),))
    assert _stamped(shared, ["v1"]) is None
    assert _stamped(shared, ["v1", "v2"]) == ([], "", [])
    # Every quote another version holds and the speaker kept: nothing to rewrite.
    other = replace(tagged, quotes=(_said("one", "v2"), _said("two", "v2")))
    assert _stamped(other, ["v1"]) is None
    # A speaker no quote is left to label goes; an edge with neither is left alone.
    bare = replace(tagged, quotes=())
    assert _stamped(bare, ["v1"]) == ([], "", [])
    assert _stamped(replace(bare, speaker="", speaker_keys=()), ["v1"]) is None
    alone = replace(tagged, quotes=(_said("only"),), record_ids=("v1",))
    assert _stamped(alone, ["v1"]) == ([], "", [])

    # An edge naming no version supports the key's active one.
    early = _edge(quotes=(_said("ship it"),), speaker="Ana", speaker_keys=("k-ana",))
    assert _stamped(early, ["v9"], active="v9") == ([], "", [])
    assert _stamped(early, ["v9"], active="v8") is None
    assert _stamped(early, ["v9"]) is None

    # A mined change stored as a proposal leaves an edge naming it, emptied by its id.
    proposed = replace(tagged, quotes=(_said("later", "prop-1"),), record_ids=("prop-1",))
    assert _stamped(proposed, ["prop-1"]) == ([], "", [])


async def test_rewrite_edges_is_one_statement_and_one_read_back_a_slice() -> None:
    """Fails when the rewrites of a run go one statement per edge, bind a value from
    anywhere but the edge, or count an edge whose head moved as landed."""
    edges = [
        _edge(f"decision:k{i}", memory_id=f"00000000-0000-0000-0000-00000000000{i}")
        for i in range(3)
    ]
    back = [
        {
            "namespace": "ns",
            "agent": AGENT,
            "user_id": "-",
            "session_id": "-",
            "memory_key": e.key[4],
            "doc_namespace": "docs",
            "source_uri": "doc.md",
            "version": 11 if e.key[4] != "decision:k2" else 12,
            "memory_id": e.memory_id,
            "state": "live",
            "cause": "",
            "doc_revision": 2,
            "pass_id": "",
        }
        for e in edges
    ]
    ch = RecordingCH().on("SELECT namespace, agent", back)
    missed = await store.rewrite_edges([(e, 10) for e in edges], ch=ch)
    assert [e.key[4] for e in missed] == ["decision:k2"]
    insert, read = ch.statements()
    assert "WHERE version = arrayElement({vers:Array(UInt64)}, i)" in insert.sql
    assert insert.params["vers"] == [10, 10, 10]
    assert [v[0] for v in insert.params["vals"]] == [e.memory_id for e in edges]
    assert " AS " not in _outer_list(insert.sql) and "version + 1" in _outer_list(insert.sql)
    assert read.sql.split("FROM")[0].split()[-6:] == [
        "version,",
        "memory_id,",
        "state,",
        "cause,",
        "doc_revision,",
        "pass_id",
    ]
    assert await store.rewrite_edges([], ch=ch) == []
    with pytest.raises(ValueError):
        await store.rewrite_edges([(edges[0], 0)], ch=ch)


async def test_rewrite_edges_slices_long_quotes_to_one_field() -> None:
    long = Quote("x" * 600, None, "", None, None, None, "")
    edges = [_edge(f"decision:k{i}", quotes=(long,) * 6) for i in range(40)]
    ch = RecordingCH(strict=False)
    await store.rewrite_edges([(e, 10) for e in edges], ch=ch)
    inserts = [s for s in ch.statements() if s.sql.lstrip().startswith("INSERT")]
    assert len(inserts) > 1 and sum(len(s.params["keys"]) for s in inserts) == 40
    _bound_fits(ch)


async def test_an_unread_copy_is_refused_before_any_statement() -> None:
    ch = RecordingCH()
    with pytest.raises(ValueError):
        await store.set_edge_state([_edge(version=0)], state="retired", ch=ch)
    with pytest.raises(ValueError):
        await store.drop_edges("o", [_edge(version=0)], ch=ch)
    assert ch.calls == []


async def test_drop_edges_deletes_only_live_edges_by_key_and_version() -> None:
    ch = RecordingCH()
    edges = [
        _edge(uri=f"{state}.md", state=state, version=v)
        for v, state in enumerate(("live", "refused", "kept", "retired"), start=5)
    ]
    assert await store.drop_edges("o", edges, ch=ch) == edges[:1]
    (delete,) = ch.statements()
    assert delete.params["keys"] == [store.edge_key(edges[0])] and delete.params["vers"] == [5]
    assert "state" not in delete.sql.split("WHERE", 1)[1]
    ch = RecordingCH()
    assert await store.drop_edges("o", edges[1:], ch=ch) == []
    assert ch.calls == []


@pytest.mark.parametrize(("wait", "sync"), [(False, 0), (True, 2)])
async def test_a_drop_that_waits_returns_once_its_delete_applied(wait: bool, sync: int) -> None:
    """Fails when a drop asked to wait returns before ClickHouse applied its delete: the
    next run on the decision would still read the edge as one of its live sources."""
    ch = RecordingCH()
    await store.drop_edges("o", [_edge()], wait=wait, ch=ch)
    (delete,) = ch.statements()
    assert delete.sql.rstrip().endswith(f"SETTINGS lightweight_deletes_sync = {sync}")


async def test_a_live_edge_read_with_its_erasure_stamp_is_not_dropped() -> None:
    """Fails when a row's delete drops a live edge an erasure stamped: the stamp is the
    mark the cascade purges the key's versions by."""
    ch = RecordingCH()
    assert await store.drop_edges("o", [_edge(cause="erasure", quotes=())], ch=ch) == []
    assert ch.calls == []


async def test_unbacked_keys_anti_joins_on_the_rows_own_id() -> None:
    ch = RecordingCH().on("FROM loom.memory FINAL", [{"memory_key": "k"}])
    assert await store.unbacked_keys("o", "ns", 10, after="a", ch=ch) == ["k"]
    (read,) = ch.statements()
    assert "(memory_key, memory_id) NOT IN" in read.sql
    assert "tombstoned_at IS NULL" in read.sql and "status" not in read.sql
    assert "startsWith(source_resource_id, {cited:String})" in read.sql
    assert read.params["cited"] == "knowledge:" and "source_uri" not in read.sql


async def test_unbacked_keys_of_one_document_anti_join_its_address_alone() -> None:
    """Fails when the backfill of one document reads every edge of the namespace."""
    ch = RecordingCH().on("FROM loom.memory FINAL", [])
    await store.unbacked_keys("o", "ns", 1, doc=("docs", "a.md"), ch=ch)
    (read,) = ch.statements()
    edges = read.sql.split("FROM loom.decision_sources", 1)[1]
    assert "doc_namespace = {dns:String} AND source_uri = {uri:String}" in edges
    assert read.params["cited"] == "knowledge:docs/a.md#"
    assert (read.params["dns"], read.params["uri"]) == ("docs", "a.md")


async def test_unbacked_keys_of_a_pr_match_its_citation_exactly() -> None:
    """Fails when the PR backfill reads rows by prefix: `pr:a/b#7` would also name the rows
    of `pr:a/b#70`."""
    uri = "pr:github.com/a/b#7"
    ch = RecordingCH().on("FROM loom.memory FINAL", [{"memory_key": "k"}])
    assert await store.unbacked_keys("o", "trunk", 100, doc=("trunk", uri), exact=True, ch=ch) == [
        "k"
    ]
    (read,) = ch.statements()
    assert "source_resource_id = {cited:String}" in read.sql and "startsWith" not in read.sql
    assert read.params["cited"] == uri
    assert (read.params["dns"], read.params["uri"]) == ("trunk", uri)


async def test_last_versions_reads_each_keys_newest_row_tombstone_and_trace() -> None:
    ch = RecordingCH().on(
        "FROM loom.memory_versions",
        [{"memory_key": "k", "memory_id": "m1", "gone": 1, "trace": "decision_cascade:moved"}],
    )
    assert await store.last_versions("o", "ns", ["k", "k"], ch=ch) == {
        "k": store.LastVersion("m1", True, "decision_cascade:moved")
    }
    (read,) = ch.statements()
    assert "argMax(memory_id, version)" in read.sql and "FINAL" not in read.sql
    assert "argMax(source_trace, version)" in read.sql
    assert "agent = 'loom-decisions'" in read.sql and read.params["keys"] == ["k"]
    many = [f"{LONG}{i}" for i in range(1000)]
    ch = RecordingCH().on("FROM loom.memory_versions", [])
    assert await store.last_versions("o", "ns", many, ch=ch) == {}
    _bound_fits(ch)
    assert len(ch.statements()) > 1
    ch = RecordingCH()
    assert await store.last_versions("o", "ns", [], ch=ch) == {} and ch.calls == []


async def test_write_edges_lands_at_the_version_given() -> None:
    ch = RecordingCH()
    await store.write_edges([_edge()], version=123, ch=ch)
    await store.write_edges([_edge()], ch=ch)
    await store.write_edges([_edge(version=7), _edge(uri="b.md", version=9)], at_read=True, ch=ch)
    (given,), (now,), read = (call.rows for call in ch.calls)
    assert given["version"] == 123 and now["version"] > 123
    # A write-back: each edge at the version it was read at, in one insert.
    assert [r["version"] for r in read] == [7, 9]


async def test_kept_edges_names_served_rows_by_key_and_id() -> None:
    ch = RecordingCH().on("FROM loom.decision_sources FINAL", [])
    await store.kept_edges("o", "ns", 5, ch=ch)
    (read,) = ch.statements()
    assert "(memory_key, memory_id) IN (" in read.sql and "loom.memory FINAL" in read.sql


async def test_kept_ids_skip_an_id_that_is_no_uuid() -> None:
    ch = RecordingCH().on("FROM loom.decision_sources FINAL", [{"id": "x"}])
    assert await store.kept_ids("o", ["m1"], ch=ch) == set()
    assert ch.calls == []


LONG = "u" * 200


def _slices(ch: RecordingCH, needle: str) -> list[Any]:
    return [s for s in ch.statements() if needle in s.sql]


async def test_every_list_is_sliced_to_one_field() -> None:
    edges = [_edge(uri=f"{LONG}{i}", state="kept") for i in range(1000)]
    judged = {e.key: 7 for e in edges}
    ch = RecordingCH().on("SELECT namespace, agent", _plain_answer)
    n = await store.set_edge_state(
        edges, state="kept", cause="pinned", judged_version=judged, ch=ch
    )
    assert n == 1000
    _bound_fits(ch)
    inserts = _slices(ch, "INSERT INTO")
    assert len(inserts) > 1
    kinds = ["insert" if "INSERT" in s.sql else "read" for s in ch.statements()]
    assert kinds == ["insert", "read"] * len(inserts)
    for s in inserts:
        assert len(s.params["keys"]) == len(s.params["vers"]) == len(s.params["jvs"])

    def blank(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        columns = store._KEY_COLUMNS.split(", ")
        return [
            dict(zip(columns, key, strict=True), state="deleted", cause="retention", pass_id="")
            for key in params["blank"]
        ]

    ch = RecordingCH().on("SELECT namespace, agent", blank)
    live = [replace(e, state="live") for e in edges]
    assert await store.set_edge_state(live, state="deleted", cause="retention", ch=ch) == 1000
    _bound_fits(ch)
    kinds = [s.sql.split()[0] for s in ch.statements()]
    assert len(kinds) > 3 and kinds == ["INSERT", "DELETE", "SELECT"] * (len(kinds) // 3)

    many = [_edge(key=f"decision:{LONG}{i}") for i in range(1000)]
    ch = RecordingCH().on("SELECT DISTINCT memory_key", [])
    assert await store.set_edge_state(many, state="deleted", cause="erasure", ch=ch) == 1000
    _bound_fits(ch)
    kinds = [s.sql.split()[0] for s in ch.statements()]
    assert len(kinds) > 2 and kinds == ["DELETE", "SELECT"] * (len(kinds) // 2)

    ch = RecordingCH()
    await store.drop_edges("o", live, ch=ch)
    _bound_fits(ch)
    assert len(ch.statements()) > 1


async def test_content_authors_slices_its_pairs() -> None:
    ch = RecordingCH().on("FROM loom.memory_versions", [{"memory_key": "k", "author": "a"}])
    pairs = [(f"{LONG}{i}", "sha") for i in range(1000)]
    got = await store.content_authors("o", "ns", pairs, ch=ch)
    assert got == {"k": "a"}
    _bound_fits(ch)
    assert len(ch.statements()) > 1


def _heads(**values: Any):
    """The heads read back after a rewrite that landed at version + 1 for every key."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            dict(zip(store._KEY_COLUMNS.split(", "), key, strict=True), version=ver + 1, **values)
            for key, ver in zip(params["keys"], params["vers"], strict=True)
        ]

    return answer


async def test_a_fold_empties_the_edge_in_place_and_keeps_its_state_and_address() -> None:
    ch = RecordingCH()
    ch.on("SELECT namespace, agent", _heads_of(ch, stance="folded", quotes="[]"))
    edge = _edge(stance="restates", speaker="Ana", speaker_keys=("email:ana@example.com",))
    assert await store.fold_edges("o", [edge], ch=ch) == [edge]
    insert, back = ch.statements()
    outer = _outer_list(insert.sql)
    assert "'folded'" in outer and outer.count("'[]'") == 2 and ", [], " in outer
    for column in ("state", "source_uri", "section", "record_ids", "doc_user_id"):
        assert re.search(rf"(^|, ){column}(,|$)", outer.strip()), column
    assert "version = arrayElement({vers:Array(UInt64)}, i)" in insert.sql
    assert insert.params["vers"] == [10] and "stance" in back.sql.split("FROM")[0]


async def test_a_fold_another_writer_moved_is_left() -> None:
    ch = RecordingCH()
    ch.on("SELECT namespace, agent", _heads_of(ch, stance="restates", quotes="[]"))
    assert await store.fold_edges("o", [_edge(stance="restates")], ch=ch) == []


async def test_a_pin_names_the_version_on_edges_that_name_none() -> None:
    ch = RecordingCH()
    ch.on("SELECT namespace, agent", _heads_of(ch, record_ids=["r1"]))
    named = _edge(uri="b.md", record_ids=("r0",))
    assert await store.pin_edges("o", [_edge(), named], "r1", ch=ch) == 1
    insert, _back = ch.statements()
    assert insert.params["keys"] == [store.edge_key(_edge())]
    assert insert.params["rids"] == ["r1"] and "{rids:Array(String)}" in _outer_list(insert.sql)
    assert await store.pin_edges("o", [named], "r1", ch=RecordingCH()) == 0


def _heads_of(ch: RecordingCH, **values: Any):
    """Heads at version + 1 for the keys and versions of the last rewrite `ch` ran."""

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        rewrite = [s for s in ch.calls if s.kind == "execute"][-1]
        return _heads(**values)(sql, rewrite.params)

    return answer


async def _rewrite_insert(**kw: Any) -> Any:
    """The INSERT of one edge's rewrite made with `kw`."""
    edge = _edge(record_ids=("v2",), stance="changes", speaker="Ana", speaker_keys=("k-ana",))
    ch = RecordingCH(strict=False)
    await store.rewrite_edges([(edge, 10)], ch=ch, **kw)
    (insert,) = [s for s in ch.statements() if "INSERT" in s.sql]
    return insert


def _outer_values(sql: str) -> dict[str, str]:
    """Each table column's expression in a rewrite's INSERT ... SELECT list."""
    parts, depth, part = [], 0, ""
    for c in _outer_list(sql):
        depth += {"(": 1, ")": -1}.get(c, 0)
        if c == "," and depth == 0:
            parts.append(part.strip())
            part = ""
        else:
            part += c
    return dict(zip(store._TABLE_COLUMNS, [*parts, part.strip()], strict=True))


def _bound(insert: Any, form: store.RewriteForm) -> dict[str, tuple[int, Any]]:
    """Each column of the one edge's tuple in {vals}: its place in the tuple and value."""
    (values,) = insert.params["vals"]
    columns = [column for column, _type in store._REWRITE_COLUMNS[form]]
    return {c: (n, v) for n, (c, v) in enumerate(zip(columns, values, strict=True), 1)}


async def test_a_rewrite_before_the_versions_gate_keeps_the_stored_lineage_columns() -> None:
    """Fails when a rewrite made while the versions gate is closed writes the said time,
    speaker, person keys or scope of the caller's edge, which holds none then: a placed
    edge's would be lost, where an older build's rewrite keeps the stored ones."""
    kept, wrote = await _rewrite_insert(), await _rewrite_insert(form="lineage")
    lineage = [column for column, _type in store._LINEAGE]
    assert lineage == ["said_at", "speaker", "speaker_keys", "scope"]
    assert not set(lineage) & set(_bound(kept, "plain"))
    assert all(_outer_values(kept.sql)[column] == column for column in lineage)
    bound = _bound(wrote, "lineage")
    assert (bound["speaker"][1], bound["speaker_keys"][1]) == ("Ana", ["k-ana"])
    outer = _outer_values(wrote.sql)
    assert all(outer[c] == f"tupleElement(v, {bound[c][0]})" for c in lineage)


@pytest.mark.parametrize("form", ["plain", "lineage"])
async def test_a_re_mine_keeps_what_the_rows_own_edge_supports(form: store.RewriteForm) -> None:
    """Fails when a rewrite other than a placement's replaces the versions and stance of
    the row's own edge, which only a placement or a pin sets; or keeps those of an earlier
    incarnation's edge, so a decision written again over a deleted one reads its document
    as one of several sources, supporting a version of the gone row."""
    insert = await _rewrite_insert(form=form)
    bound, outer = _bound(insert, form), _outer_values(insert.sql)
    assert bound["memory_id"][0] == 1
    for column in ("record_ids", "stance"):
        fresh = f"tupleElement(v, {bound[column][0]})"
        assert outer[column] == f"if(memory_id = tupleElement(v, 1), {column}, {fresh})"
    assert (bound["record_ids"][1], bound["stance"][1]) == (["v2"], "changes")


async def test_a_placements_rewrite_writes_the_versions_and_stance_it_names() -> None:
    """Fails when a placement's rewrite of this document's stored edge keeps the versions
    and stance it stored: the edge would go on naming the version the document no longer
    states, so the retire step keeps that version and the next mining places the change
    again."""
    wrote = await _rewrite_insert(form="placed")
    bound, outer = _bound(wrote, "placed"), _outer_values(wrote.sql)
    for column in ("record_ids", "stance"):
        assert outer[column] == f"tupleElement(v, {bound[column][0]})"
    assert (bound["record_ids"][1], bound["stance"][1]) == (["v2"], "changes")
