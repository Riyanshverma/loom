"""Blacklist sweep: a pattern reaches the rows written before it."""

from __future__ import annotations

import contextlib
import hashlib
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.ch import sequential_reads_active
from server.core.lease_writes import FenceUnavailableError
from server.memory.app import blacklist_sweep as bs
from server.memory.store import pg_memory
from server.memory.store.lifecycle import CONTENDED_TRIES
from server.memory.store.pg_memory import AdmissionContendedError


def test_sweep_where_mirrors_the_in_process_matcher() -> None:
    where, params = bs.sweep_where("substring", "namespace", "personal")
    assert "positionCaseInsensitiveUTF8(value, {pat:String}) > 0" in where
    assert params == {"names": ["personal", "personal~derived"]}
    assert "namespace IN {names:Array(String)}" in where and "tombstoned_at IS NULL" in where
    where_re, params_re = bs.sweep_where("regex", "org", "personal")
    assert "match(value, {pat:String})" in where_re and "namespace" not in where_re
    assert params_re == {}


class _CH:
    def __init__(self, rows: list[dict[str, Any]], fail: bool = False) -> None:
        self.rows, self.fail = rows, fail
        self.queries: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.queries.append((" ".join(sql.split()), dict(params or {})))
        if self.fail:
            raise RuntimeError("Regexp (?<=x) — lookbehind not supported")
        return list(self.rows)


async def test_sweep_tombstones_matches_through_the_cascade_and_records_drops(monkeypatch) -> None:
    calls: dict[str, Any] = {}

    row = SimpleNamespace(
        org="o",
        namespace="a",
        agent="ag",
        user_id="-",
        session_id="-",
        memory_key="k1",
        memory_id="m1",
    )

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        # One call per namespace: a restored namespace keeps the memory ids.
        calls.setdefault("ids", []).extend((namespace, mid) for mid in ids)
        calls["override"] = update(row) if update else {}
        return [{"memory_id": mid, "version": 7} for mid in ids]

    announced: list[tuple[str, dict[str, Any]]] = []

    async def fake_announce(changes):
        announced.extend(changes)

    drops: list[tuple[str, str, str, str, int]] = []
    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr(
        "server.memory.app.drops.record_drop",
        lambda org, ns, stage, reason, *, item="", n=1: drops.append((org, ns, stage, reason, n)),
    )
    ch = _CH(
        [
            {"memory_id": "m1", "namespace": "a", "served": 1},
            {"memory_id": "m2", "namespace": "a", "served": 1},
            {"memory_id": "m3", "namespace": "b", "served": 1},
        ]
    )
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern="secret",
        pattern_type="substring",
        scope="org",
        ch=ch,
    )
    assert (res.matched, res.tombstoned, res.truncated) == (3, 3, False)
    assert calls["ids"] == [("a", "m1"), ("a", "m2"), ("b", "m3")]
    assert calls["override"] == {"expire_reason": "blacklist.sweep:p1"}
    # One event per row the cascade tombstoned, at the version it wrote.
    assert [(event, change["memory_id"], change["version"]) for event, change in announced] == [
        ("memory.tombstoned", "m1", 7),
        ("memory.tombstoned", "m2", 7),
        ("memory.tombstoned", "m3", 7),
    ]
    assert sorted(drops) == [
        ("o", "a", "blacklist.sweep", "pattern:p1", 2),
        ("o", "b", "blacklist.sweep", "pattern:p1", 1),
    ]
    sql, params = ch.queries[0]
    assert "FROM loom.memory FINAL" in sql and params["pat"] == "secret" and params["org"] == "o"
    assert "namespace IN {names:Array(String)}" not in sql  # org scope: the whole org


async def test_a_match_the_caller_cannot_read_goes_unannounced(monkeypatch) -> None:
    """A namespace pattern matches the namespace and its derived shadow; a match the
    caller's label scope does not admit is tombstoned, but never counted, announced or
    recorded."""
    tombstoned: list[tuple[str, str]] = []

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        tombstoned.extend((namespace, mid) for mid in ids)
        return [{"memory_id": mid, "version": 7} for mid in ids]

    announced: list[Any] = []

    async def fake_announce(changes):
        announced.extend(changes)

    drops: list[str] = []
    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr(
        "server.memory.app.drops.record_drop", lambda org, ns, *a, **k: drops.append(ns)
    )
    ch = _CH(
        [
            {"memory_id": "m1", "namespace": "a", "served": 1},
            {"memory_id": "m2", "namespace": "a~derived", "served": 0},
        ]
    )
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern="secret",
        pattern_type="substring",
        scope="namespace",
        ch=ch,
    )
    assert (res.matched, res.tombstoned) == (1, 1)
    assert sorted(tombstoned) == [("a", "m1"), ("a~derived", "m2")]
    assert [change["memory_id"] for _, change in announced] == ["m1"]
    assert drops == ["a"]
    sql, params = ch.queries[0]
    assert params["names"] == ["a", "a~derived"] and "AS served" in sql


async def test_matches_the_caller_cannot_read_neither_truncate_nor_crowd_out_its_own(
    monkeypatch,
) -> None:
    """The matches are paged by whether the caller reads them: hidden ones past the limit
    leave `truncated` false and take no read match's place."""
    tombstoned: list[str] = []

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        tombstoned.extend(ids)
        return [{"memory_id": mid, "version": 7} for mid in ids]

    async def fake_announce(changes):
        return None

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    hidden = [{"memory_id": f"h{i}", "namespace": "a~derived", "served": 0} for i in range(4)]
    read = [{"memory_id": f"m{i}", "namespace": "a", "served": 1} for i in range(2)]
    ch = _CH([*hidden, *read])
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p",
        pattern="x",
        pattern_type="substring",
        scope="namespace",
        limit=3,
        ch=ch,
    )
    assert (res.matched, res.tombstoned, res.truncated) == (2, 2, False)
    assert sorted(tombstoned) == ["h0", "h1", "h2", "m0", "m1"]
    sql, params = ch.queries[0]
    assert "LIMIT {lim:UInt32} BY served" in sql and params["lim"] == 4


def _sweep(rows: list[dict[str, Any]]) -> Any:
    return bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p",
        pattern="secret",
        pattern_type="substring",
        scope="namespace",
        ch=_CH(rows),
    )


_SERVED = {"memory_id": "m1", "namespace": "a", "served": 1}
_HIDDEN = {"memory_id": "m2", "namespace": "a~derived", "served": 0}


async def test_a_failure_over_matches_the_caller_cannot_read_answers_as_no_match(
    monkeypatch,
) -> None:
    """Fails when a sweep whose only matches are rows the caller cannot read answers an
    unwritten removal record with an error, or one that tombstoned the caller's matches
    names a failed tombstone of the others: a sweep without them answers neither, so the
    difference would say they exist. The record of a sweep with a match the caller reads
    still fails the call."""
    from server.core import governance_journal
    from server.core.errors import GovernanceOutboxUnavailable

    async def no_record(*_a: Any, **_kw: Any) -> list[str]:
        raise GovernanceOutboxUnavailable()

    async def cascade(org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None):
        if namespace == "a~derived":
            raise RuntimeError("the store is down")
        return [{"memory_id": mid, "version": 7} for mid in ids]

    async def announce(changes):
        return None

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    assert await _sweep([_SERVED, _HIDDEN]) == bs.SweepResult("p", 1, 1, False)
    monkeypatch.setattr(governance_journal, "record", no_record)
    assert await _sweep([_HIDDEN]) == await _sweep([]) == bs.SweepResult("p", 0, 0, False)
    with pytest.raises(GovernanceOutboxUnavailable):
        await _sweep([_SERVED])


@pytest.mark.parametrize("pattern_type", ["substring", "regex"])
async def test_a_row_rewritten_since_the_match_stays(monkeypatch, pattern_type: str) -> None:
    """Fails when, on ClickHouse alone, a sweep tombstones a row for a text replaced or
    redacted since the match, or matches with a read a lagging replica may answer."""
    texts = {"m1": '"the secret"', "m2": '"nothing to hide"', "m3": '"[REDACTED]"'}
    sequential: list[bool] = []

    class _Matched(_CH):
        async def query_all(self, sql: str, params: dict[str, Any] | None = None):
            sequential.append(sequential_reads_active())
            return await super().query_all(sql, params)

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        heads = [SimpleNamespace(memory_id=mid, value_text=texts[mid]) for mid in ids]
        return [{"memory_id": h.memory_id, "version": 7} for h in heads if not skip(h)]

    async def fake_announce(_changes):
        return None

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", fake_announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *_a, **_k: None)
    ch = _Matched([{"memory_id": mid, "namespace": "a", "served": 1} for mid in texts])
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern="secret",
        pattern_type=pattern_type,
        scope="namespace",
        ch=ch,
    )
    assert (res.matched, res.tombstoned, res.error) == (3, 1, "")
    assert sequential == [True]


async def test_sweep_reports_truncation_and_a_failed_regex(monkeypatch) -> None:
    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        return [{"memory_id": mid} for mid in ids]

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    rows = [{"memory_id": f"m{i}", "namespace": "a", "served": 1} for i in range(4)]
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p",
        pattern="x",
        pattern_type="substring",
        scope="namespace",
        limit=3,
        ch=_CH(rows),
    )
    assert res.matched == 3 and res.tombstoned == 3 and res.truncated is True
    # a regex the write path cannot run (not RE2's, or over its size) is the caller's to
    # fix: the reason names it, and no query runs
    unrunnable = _CH([])
    for pattern, why in (("(?<=x)y", "not a valid RE2"), ("[a-z]{900}é{900}", "RE2 instructions")):
        bad = await bs.sweep_pattern(
            org="o",
            namespace="a",
            pattern_id="p",
            pattern=pattern,
            pattern_type="regex",
            scope="namespace",
            ch=unrunnable,
        )
        assert bad.matched == 0 and why in bad.error and unrunnable.queries == []
    # any other failure: the driver's text (the statement, the server's address) stays
    # in the log
    down = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p",
        pattern="x+y",
        pattern_type="regex",
        scope="namespace",
        ch=_CH([], fail=True),
    )
    assert down.matched == 0 and down.error == "the match query failed (RuntimeError)"


@pytest.mark.parametrize(
    ("pattern", "recorded"),
    [
        ("secret", {"pattern": "secret"}),
        # 4096 characters of four bytes each: named by its hash, which keeps the record
        # under the body bound
        (
            "\U0001f600" * 4096,
            {
                "pattern_sha256": hashlib.sha256(("\U0001f600" * 4096).encode()).hexdigest(),
                "pattern_length": 4096,
            },
        ),
    ],
)
async def test_the_sweep_records_its_pattern_within_the_body_bound(
    monkeypatch, pattern: str, recorded: dict[str, Any]
) -> None:
    from server.core.store import governance_outbox
    from server.settings import settings

    async def fake_cascade(
        org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        return [{"memory_id": mid, "version": 7} for mid in ids]

    written: list[dict[str, Any]] = []

    async def insert_ch(rows, *, ch=None):
        written.extend(rows)

    async def announce(changes):
        return None

    monkeypatch.setattr(settings, "document_object_store", "s3")  # a journal store
    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", fake_cascade)
    monkeypatch.setattr("server.memory.app.webhooks.announce", announce)
    monkeypatch.setattr("server.memory.app.drops.record_drop", lambda *a, **k: None)
    res = await bs.sweep_pattern(
        org="o",
        namespace="a",
        pattern_id="p1",
        pattern=pattern,
        pattern_type="substring",
        scope="namespace",
        ch=_CH([{"memory_id": "m1", "namespace": "a", "served": 1}]),
    )
    assert res.tombstoned == 1 and res.error == ""
    (row,) = written
    assert row["kind"] == "blacklist.sweep"
    assert json.loads(row["body"]) == {
        "pattern_id": "p1",
        **recorded,
        "pattern_type": "substring",
        "scope": "namespace",
    }


async def test_add_with_sweep_reports_the_swept_count(monkeypatch) -> None:
    import server.memory.app.blacklist as h
    from server.memory.api.models_blacklist import BlacklistAddInput

    inserted: list[dict[str, Any]] = []

    async def fake_insert(row):
        inserted.append(row)

    async def fake_bump(**kw):
        return None

    async def fake_sweep(**kw):
        return bs.SweepResult(kw["pattern_id"], 5, 5, False)

    monkeypatch.setattr(h.blacklist_repo, "insert_row", fake_insert)
    monkeypatch.setattr(h, "_bump_version", fake_bump)
    monkeypatch.setattr(h, "invalidate_cache", lambda org: None)
    monkeypatch.setattr("server.memory.app.blacklist_sweep.sweep_pattern", fake_sweep)
    out = await h.handle_blacklist_add(
        BlacklistAddInput(org="o", namespace="a", pattern="secret", sweep=True)
    )
    assert out.swept == 5 and out.swept_truncated is False and inserted[0]["pattern"] == "secret"
    plain = await h.handle_blacklist_add(BlacklistAddInput(org="o", namespace="a", pattern="s2"))
    assert plain.swept == 0


async def test_sweep_op_404s_on_an_unknown_pattern(monkeypatch) -> None:
    from fastapi import HTTPException

    import server.memory.app.blacklist as h
    from server.memory.api.models_blacklist import BlacklistSweepInput

    async def none(*a, **k):
        return None

    monkeypatch.setattr(h.blacklist_repo, "find_active_pattern", none)
    with pytest.raises(HTTPException) as ei:
        await h.handle_blacklist_sweep(BlacklistSweepInput(org="o", namespace="a", pattern_id="zz"))
    assert ei.value.status_code == 404


def test_sweep_is_hidden_from_the_mcp_chat_surface() -> None:
    from server.operations.toolsets import _MCP_HIDDEN_OPS

    assert "blacklist.sweep" in _MCP_HIDDEN_OPS and "blacklist.add" not in _MCP_HIDDEN_OPS


class _Tombstones:
    """The parked heads a sweep tombstones, each call with whether it was announced."""

    org = "o"

    def __init__(self) -> None:
        self.calls: list[tuple[set[tuple[str, str]], bool]] = []

    async def tombstone(self, ids, *, announced: bool = True) -> None:
        self.calls.append((ids, announced))


async def test_parked_heads_are_read_under_the_namespace_and_its_shadow(monkeypatch) -> None:
    """Fails when, under Postgres, a namespace pattern reads parked heads under the
    namespace alone: a match parked under its derived shadow, which ClickHouse keeps
    refusing and so never matches, would stay live. One the caller cannot read goes
    unannounced."""
    from server.core import label_scope
    from server.memory.store import pg_memory

    asked: list[Any] = []

    async def parked(org, names, *, after, limit):
        asked.append(names)
        return [
            pg_memory.ParkedHead("a", 1, "m-target", "a secret"),
            pg_memory.ParkedHead("a~derived", 2, "m-shadow", "the secret again"),
            pg_memory.ParkedHead("a~derived", 3, "m-other", "nothing to see"),
        ]

    monkeypatch.setattr(pg_memory, "parked_heads", parked)
    tombstones = _Tombstones()
    await bs._tombstone_parked(
        tombstones,  # type: ignore[arg-type]
        lambda text: "secret" in text,
        scoped="a",
        reader=label_scope.LabelScope(targets=("a",)),
        seen=set(),
        limit=10,
    )
    assert asked == [["a", "a~derived"]]
    assert tombstones.calls == [
        ({("a", "m-target")}, True),
        ({("a~derived", "m-shadow")}, False),
    ]


async def test_a_parked_head_is_answered_for_only_when_its_labels_admit_it(monkeypatch) -> None:
    """Fails when a parked head is judged by its name alone: a target head carrying a
    removal entry the caller does not hold, or a shadow head of a label set it reads,
    would be counted and announced, or not, by the name it is stored under."""
    from server.core import label_scope
    from server.memory.store import pg_memory

    async def parked(org, names, *, after, limit):
        return [
            pg_memory.ParkedHead("a", 1, "m-removed", "a secret", 0, ("m#0:everyone",)),
            pg_memory.ParkedHead("a~derived", 2, "m-read", "a secret", 7),
            pg_memory.ParkedHead("a", 3, "m-seen", "a secret"),
        ]

    monkeypatch.setattr(pg_memory, "parked_heads", parked)
    tombstones = _Tombstones()
    reader = label_scope.LabelScope(
        targets=("a",), shadows={"a~derived": (7,)}, unheld={"a": ("m#0:everyone",)}
    )
    await bs._tombstone_parked(
        tombstones,  # type: ignore[arg-type]
        lambda text: "secret" in text,
        scoped="a",
        reader=reader,
        seen={("a", "m-seen")},
        limit=10,
    )
    assert tombstones.calls == [
        ({("a~derived", "m-read")}, True),
        ({("a", "m-removed")}, False),
    ]


async def test_a_parked_head_in_a_capped_shadow_is_judged_by_its_entries(monkeypatch) -> None:
    """Fails when a parked head is read without the entries it carries: in a shadow whose
    label sets the loader could not read whole, a head is judged by the entries the
    request holds, so one its caller reads would go unannounced and be left out of
    `swept`, where ClickHouse's leg judges the same row read. One that carries an entry
    the caller does not hold goes unannounced."""
    from server.core import label_scope
    from server.memory.store import pg_memory

    held = "a#1"

    def label(entries: list[str]) -> int:
        return label_scope.label_identity(entries, 0)

    async def parked(org, names, *, after, limit):
        return [
            pg_memory.ParkedHead("a~derived", 1, "m-read", "a secret", label([held]), (), (held,)),
            pg_memory.ParkedHead(
                "a~derived", 2, "m-unread", "a secret", label([held, "x#1"]), (), (held, "x#1")
            ),
        ]

    monkeypatch.setattr(pg_memory, "parked_heads", parked)
    tombstones = _Tombstones()
    reader = label_scope.LabelScope(
        targets=("a",),
        capped=frozenset({"a~derived"}),
        admit=label_scope.AdmitContext(allowed=frozenset({held})),
    )
    await bs._tombstone_parked(
        tombstones,  # type: ignore[arg-type]
        lambda text: "secret" in text,
        scoped="a",
        reader=reader,
        seen=set(),
        limit=10,
    )
    assert tombstones.calls == [
        ({("a~derived", "m-read")}, True),
        ({("a~derived", "m-unread")}, False),
    ]


class _Heads:
    """The rows of a store and the cascade over them: each call reads its rows' heads and
    judges them, and lands on all it kept or, when one moved since, on none. `moves` names
    how often a row's head moves under a call; `then` changes the row as it moves. Holds
    what the sweep announced and recorded, and the ids of every call."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, texts: dict[str, str]) -> None:
        self.heads = {mid: SimpleNamespace(memory_id=mid, value_text=t) for mid, t in texts.items()}
        self.moves: dict[str, int] = {}
        self.then: dict[str, dict[str, Any]] = {}
        self.busy: set[str] = set()
        self.calls: list[list[str]] = []
        self.announced: list[str] = []
        self.drops: list[tuple[str, int]] = []
        monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", self.cascade)
        monkeypatch.setattr("server.memory.app.webhooks.announce", self.announce)
        monkeypatch.setattr(
            "server.memory.app.drops.record_drop",
            lambda _org, ns, *_a, n=1, **_k: self.drops.append((ns, n)),
        )

    async def cascade(
        self, org, ids, *, when, namespace, update=None, ch=None, skip=None, skip_on=None
    ):
        self.calls.append(list(ids))
        if self.busy & set(ids):
            raise FenceUnavailableError("the key's fence is held")
        kept = [mid for mid in ids if mid in self.heads and not skip(self.heads[mid])]
        moved = [mid for mid in kept if self.moves.get(mid, 0) > 0]
        for mid in moved:
            self.moves[mid] -= 1
            vars(self.heads[mid]).update(self.then.get(mid, {}))
        if moved:
            raise AdmissionContendedError("the memory changed while it was read")
        for mid in kept:
            del self.heads[mid]
        return [{"memory_id": mid, "version": 7} for mid in kept]

    async def announce(self, changes: Any) -> None:
        self.announced += [change["memory_id"] for _, change in changes]


def _matched(*ids: str, ns: str = "a", served: int = 1) -> list[dict[str, Any]]:
    return [{"memory_id": mid, "namespace": ns, "served": served} for mid in ids]


async def test_a_moved_row_is_judged_again_and_the_rest_of_its_part_lands(monkeypatch) -> None:
    """Fails when one head that moved between the read and the insert refuses the rows read
    beside it, or when a row rewritten clean meanwhile is deleted, counted, announced or
    recorded."""
    store = _Heads(monkeypatch, {f"m{i}": "a secret" for i in range(7)})
    store.moves = {"m2": 1, "m5": 1}
    store.then = {"m2": {"value_text": "nothing to hide"}}
    res = await _sweep(_matched(*store.heads))
    assert res == bs.SweepResult("p", 7, 6, False)
    assert set(store.heads) == {"m2"}
    assert sorted(store.announced) == ["m0", "m1", "m3", "m4", "m5", "m6"]
    assert store.drops == [("a", 6)]


async def test_a_sweep_deletes_a_namespaces_rows_in_parts_recorded_together(monkeypatch) -> None:
    """Fails when one insert holds the fences of every key of a large sweep, or when each
    part of a namespace writes a drop row of its own."""
    monkeypatch.setattr(bs, "PART_ROWS", 2)
    store = _Heads(monkeypatch, {f"m{i}": "a secret" for i in range(5)})
    res = await _sweep(_matched(*store.heads))
    assert store.calls == [["m0", "m1"], ["m2", "m3"], ["m4"]]
    assert (res.tombstoned, res.error) == (5, "") and store.drops == [("a", 5)]


@pytest.mark.parametrize("authority", [False, True], ids=["clickhouse", "postgres"])
async def test_a_row_that_keeps_moving_is_answered_in_error_after_the_others_landed(
    monkeypatch, authority: bool
) -> None:
    """Fails when a sweep tries one contended row without a bound, or stops at it: the parts
    after it, the matches the caller cannot read and, under Postgres, the parked heads would
    stay."""
    monkeypatch.setattr(bs, "PART_ROWS", 2)
    store = _Heads(monkeypatch, dict.fromkeys(("m0", "m1", "m2", "h1", "p1"), "a secret"))
    store.moves = {"m0": 10**6}
    if authority:
        _parked_page(monkeypatch, pg_memory.ParkedHead("a", 1, "p1", "a secret"))
    res = await _sweep([*_matched("m0", "m1", "m2"), *_matched("h1", ns="a~derived", served=0)])
    assert set(store.heads) == ({"m0"} if authority else {"m0", "p1"})
    assert store.calls.count(["m0"]) == CONTENDED_TRIES
    landed = ["m1", "m2", "p1"] if authority else ["m1", "m2"]
    assert store.announced == landed and sum(n for _, n in store.drops) == len(landed)
    assert (res.matched, res.tombstoned) == (3 + authority, len(landed))
    assert res.error.startswith("ADMISSION_CONTENDED")


def _parked_page(monkeypatch: pytest.MonkeyPatch, *parked: Any) -> None:
    """The Postgres authority, with ClickHouse level with it and `parked` its parked heads."""
    from server.core import pg
    from server.memory.app.search import pg_validation

    async def level(*_a: Any, **_k: Any) -> bool:
        return False

    async def page(*_a: Any, **_k: Any) -> list[Any]:
        return list(parked)

    async def reads_all(*_a: Any, **_k: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("a",))

    async def deletes_all(*_a: Any, **_k: Any) -> Any:
        return lambda _head: False

    @contextlib.asynccontextmanager
    async def recorded(*_a: Any, **_k: Any) -> Any:
        yield

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit", level)
    monkeypatch.setattr(pg_memory, "parked_heads", page)
    monkeypatch.setattr(bs.label_scope, "scope", reads_all)
    monkeypatch.setattr(bs.protection_gate, "skipper", deletes_all)
    monkeypatch.setattr(bs.governance_journal, "removal", recorded)


async def test_a_sweep_whose_every_row_keeps_moving_answers_503(monkeypatch) -> None:
    store = _Heads(monkeypatch, {"m1": "a secret"})
    store.moves = {"m1": 10**6}
    with pytest.raises(AdmissionContendedError):
        await _sweep(_matched("m1"))
    assert store.announced == store.drops == [] and set(store.heads) == {"m1"}


async def test_a_contended_match_the_caller_cannot_read_is_not_answered(monkeypatch) -> None:
    """Fails when the refusal of a match the caller cannot read reaches its answer, or when
    one that was deleted changes a refusal the caller is owed: either says that such matches
    exist."""
    hidden = _matched("h1", "h2", ns="a~derived", served=0)
    store = _Heads(monkeypatch, dict.fromkeys(("m1", "h1", "h2"), "a secret"))
    store.moves = {"h1": 10**6}
    assert await _sweep([*_matched("m1"), *hidden]) == bs.SweepResult("p", 1, 1, False)
    assert set(store.heads) == {"h1"}
    assert store.announced == ["m1"] and store.drops == [("a", 1)]
    # None the caller reads landed: 503 with a hidden match deleted as without one.
    store = _Heads(monkeypatch, dict.fromkeys(("m1", "h2"), "a secret"))
    store.moves = {"m1": 10**6}
    with pytest.raises(AdmissionContendedError):
        await _sweep([*_matched("m1"), *_matched("h2", ns="a~derived", served=0)])
    assert set(store.heads) == {"m1"}


async def test_a_row_unprotected_between_two_tries_is_not_counted_as_protected(monkeypatch) -> None:
    """Fails when a row a refused try found protected, and the next one deleted, is answered
    as both, or counted once for each try."""

    counted: list[int] = []

    async def skipper(*_a: Any, counted: bool = True, **_k: Any) -> Any:
        def leaves(head: Any) -> bool:
            held = bool(getattr(head, "pinned", False))
            if held and counted:
                bs.protection_gate.count_skipped("delete")
            return held

        return leaves

    monkeypatch.setattr(bs.protection_gate, "skipper", skipper)
    monkeypatch.setattr(bs.protection_gate, "count_skipped", lambda _action, n=1: counted.append(n))
    store = _Heads(monkeypatch, {"m1": "a secret", "m2": "a secret", "m3": "a secret"})
    store.heads["m1"].pinned = store.heads["m3"].pinned = True
    unpin = store.heads["m1"]
    store.moves = {"m2": 1}
    # What moved m2 was a write of its own; m1 was unpinned in the same moment.
    store.then = {"m2": {"value_text": "a secret still"}}
    cascade = store.cascade

    async def unpinned_after(*args: Any, **kw: Any) -> Any:
        try:
            return await cascade(*args, **kw)
        except AdmissionContendedError:
            unpin.pinned = False
            raise

    monkeypatch.setattr("server.memory.store.tombstone_cascade_by_ids", unpinned_after)
    res = await _sweep(_matched("m1", "m2", "m3"))
    assert (res.matched, res.tombstoned, res.protected) == (3, 2, 1)
    assert sum(counted) == 1  # the metric too: a try that landed nothing counts nothing


async def test_a_busy_fence_stops_the_sweep_without_a_split(monkeypatch) -> None:
    """Fails when a fence that stays held is tried again for each half of the part: every try
    waits up to the write limit. What landed before it is answered and recorded."""
    monkeypatch.setattr(bs, "PART_ROWS", 2)
    store = _Heads(monkeypatch, {f"m{i}": "a secret" for i in range(6)})
    store.busy = {"m3"}
    res = await _sweep(_matched(*store.heads))
    assert store.calls == [["m0", "m1"], ["m2", "m3"]]
    assert (res.matched, res.tombstoned) == (6, 2) and res.error
    assert store.announced == ["m0", "m1"] and store.drops == [("a", 2)]
