"""decision.review_queue (`server.memory.app.review_queue`) and its page statements
(`server.memory.store.review_queue`). These tests fail when a page statement reads wide
columns, aliases `memory_id`, filters the window on another time, or lets an edge with a
privacy cause through; when a cursor replays under other filters, or a page reads
another position than its cursor names; when the keyed reads of a page are not one
round before the turns; when a decision the review records read confirmed, a head gone
or rejected, a page edge gone, or a key pending its privacy purge is listed; when
`older_total` costs a statement on any page but an empty first one with a window; when
the marked_wrong view takes a waiting filter or reads edges before it knows which marks
stand; or when a failed read of the records or heads is served as a list, or a failed
read of the facts or roles serves actions.

Row-level SQL behaviour is tests/integration/test_review_queue.py's: these fakes and the
analyzer do not evaluate it."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.core.errors import CursorFiltersChangedError, OverloadedError, ValidationError
from server.core.hashing import served_content_sha256
from server.knowledge.app import discussion_reads
from server.knowledge.app.discussion_reads import ItemFacts
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_decision import (
    DecisionReviewQueueInput,
    DecisionReviewQueueOutput,
)
from server.memory.app import decision_trust
from server.memory.app import review_queue as rq
from server.memory.domain.lineage import (
    DISCUSSION_ORIGINS,
    EXTRACTOR_AGENT,
    LineageEdge,
    MemoryKey,
    Quote,
)
from server.memory.domain.review_state import ReviewRecord
from server.memory.store import MemoryRow
from server.memory.store import decision_reviews as records_store
from server.memory.store import review_queue as store
from server.memory.store.records import DecisionRecord
from server.observability import degradations
from server.operations.base import Role
from tests.unit.test_memory_verify import _token

NS = "ns"
ANA = "ana@acme.com"
CY = "cy@acme.com"
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
TEXT = "Ben: We ship the export on Friday.\n\nAna Ruiz: The customer demo is on Monday.\n"


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _row(n: int, **over: Any) -> MemoryRow:
    value = f"Decided Ship item {n} on Friday."
    base: dict[str, Any] = {
        "memory_id": _id(n),
        "org": "o",
        "namespace": NS,
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": f"decision:{n}",
        "memory_type": "decision",
        "value": value,
        "confidence": 0.5,
        "version": 100 + n,
        "pinned": False,
        "created_at": NOW - timedelta(days=40),
        "expires_at": None,
        "actor": "process:cli:decisions",
        "content_sha256": served_content_sha256(value),
        "source_resource_id": f"knowledge:{NS}/zoom://m{n}#Weekly",
    }
    base.update(over)
    return MemoryRow(**base)


def _quote(text: str = "Ben: We ship the export on Friday.", **over: Any) -> Quote:
    base: dict[str, Any] = {
        "text": text,
        "turn_id": 1,
        "speaker": "Ben",
        "offset_start_ms": 754_000,
        "offset_end_ms": 758_000,
        "said_at": NOW - timedelta(days=1),
        "permalink": "",
        "recording_file": 1,
        "char_start": 0,
        "char_end": len(text),
    }
    base.update(over)
    return Quote(**base)


def _edge(row: MemoryRow, **over: Any) -> LineageEdge:
    n = int(row.memory_key.rsplit(":", 1)[1])
    base: dict[str, Any] = {
        "org": "o",
        "key": _key(row),
        "doc_namespace": NS,
        "source_uri": f"zoom://m{n}",
        "memory_id": str(row.memory_id),
        "section": "Weekly",
        "doc_revision": 2,
        "origin": "meeting",
        "item_type": "meeting_transcript",
        "item_time": NOW - timedelta(days=n),
        "quotes": (_quote(),),
        "outcome_quote_sha256": "",
        "check_flags": (),
        "state": "live",
        "cause": "",
        "kept_by": "",
        "pass_id": "p",
    }
    base.update(over)
    return LineageEdge(**base)


def _key(row: MemoryRow) -> MemoryKey:
    return (row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)


def _facts(uri: str, *emails: str, **over: Any) -> ItemFacts:
    base: dict[str, Any] = {
        "source_uri": uri,
        "revision": 2,
        "title": "Weekly planning",
        "topic": "Export launch",
        "item_time": None,
        "source_name": "zoom",
        "source_link": "",
        "recording_link": "https://zoom.us/rec/share/x",
        "participant_emails": frozenset(emails),
        "recording_files": 1,
    }
    base.update(over)
    return ItemFacts(**base)


def _record(mid: str, action: str, actor: str, sec: float, sha: str, **over: Any) -> ReviewRecord:
    return ReviewRecord(
        review_id=over.pop("review_id", f"r-{mid[-3:]}-{sec}"),
        memory_id=mid,
        action=action,
        via="decision.review",
        actor=actor,
        at=NOW - timedelta(hours=1) + timedelta(seconds=sec),
        participant=False,
        sha256_before=sha,
        sha256_after=sha,
        fields=(),
        **over,
    )


class _Queue:
    """The namespace's queue in memory: the page statements answer `keys` and `marks`;
    the keyed reads answer the heads, edges, records, decision records, item facts, turn
    maps and texts; each read's call is logged in `calls`, in order, and in `events` its
    start and, after a turn of the event loop, its end."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fleet = True
        self.keys: list[store.QueueKey] = []
        self.marks: list[store.MarkedKey] = []
        self.heads: dict[str, MemoryRow] = {}
        self.edges: dict[MemoryKey, list[LineageEdge]] = {}
        self.records: list[ReviewRecord] = []
        self.over_cap: set[str] = set()
        self.decisions: list[DecisionRecord] = []
        self.facts: dict[tuple[str, str], ItemFacts] = {}
        self.maps: dict[tuple[str, str, int], TurnMap] = {}
        self.texts: dict[tuple[str, str, int], str] = {}
        self.readable: set[str] = {NS}  # namespaces the caller reads
        self.writer: bool | None = False
        self.admin: bool | None = False
        self.aliases: list[str] = [ANA]
        self.fail: dict[str, Exception] = {}  # read name -> what it raises
        self.fail_facts: set[str] = set()  # namespaces whose item facts read raises
        self.calls: list[str] = []
        self.events: list[str] = []
        self.round: set[str] = set()  # reads that each wait for the others to start
        self.queue_calls: list[tuple[store.QueueFilters, Any, int]] = []
        q = self

        def raising(name: str) -> None:
            q.calls.append(name)
            q.events.append(f"start {name}")
            if name in q.fail:
                raise q.fail[name]

        async def done(name: str) -> None:
            # A read of `round` ends once every read of it started, waiting a bounded number
            # of loop turns: reads made one after another never all start.
            for _ in range(20):
                if q.round <= {e.removeprefix("start ") for e in q.events}:
                    break
                await asyncio.sleep(0)
            q.events.append(f"end {name}")

        async def fleet() -> bool:
            return q.fleet

        async def queue_keys(org: str, ns: str, f: Any, *, aliases: Any, after: Any, limit: int):
            raising("queue_keys")
            q.queue_calls.append((f, after, limit))
            rows = [
                k
                for k in q.keys
                if (f.since is None or k.item_time >= f.since)
                and (not f.participant_mine or k.caller_item)
            ]
            rows.sort(key=lambda k: (-k.item_time.timestamp(), k.memory_key))
            total, mine = len(rows), sum(k.caller_item for k in rows)
            if after is not None:
                rows = [
                    k
                    for k in rows
                    if k.item_time < after[0]
                    or (k.item_time == after[0] and k.memory_key > after[1])
                ]
            page = rows[: limit + 1]
            return store.KeyPage(page, total if page else 0, mine if page else 0)

        async def marked_keys(org: str, ns: str, *, memory_key: str, after: Any, limit: int):
            raising("marked_keys")
            rows = sorted(q.marks, key=lambda m: (-m.marked_at.timestamp(), m.memory_id))
            if after is not None:
                rows = [
                    m
                    for m in rows
                    if m.marked_at < after[0]
                    or (m.marked_at == after[0] and m.memory_id > after[1])
                ]
            page = rows[: limit + 1]
            return store.MarkedPage(page, len(q.marks) if page else 0)

        async def heads_by_ids(org: str, ns: str, ids: Sequence[str], **kw: Any):
            raising("heads")
            await done("heads")
            return {i: q.heads[i] for i in ids if i in q.heads}

        async def records_of(org: str, pairs: Any, **kw: Any) -> records_store.RecordsRead:
            raising("records")
            await done("records")
            ids = {m for _ns, m in pairs}
            by_id: dict[str, list[ReviewRecord]] = {}
            for r in q.records:
                if r.memory_id in ids and r.memory_id not in q.over_cap:
                    by_id.setdefault(r.memory_id, []).append(r)
            return records_store.RecordsRead(by_id, frozenset(q.over_cap & ids))

        async def edges_of_decisions(org: str, keys: Sequence[MemoryKey], **kw: Any):
            raising("edges")
            await done("edges")
            return {k: q.edges[k] for k in keys if k in q.edges}

        async def active_decision_records(org: str, ns: str, keys: list[str], **kw: Any):
            raising("decision_records")
            await done("decision_records")
            return [d for d in q.decisions if d.memory_key in keys]

        async def viewer_reach(org: str, ns: str, role: Any) -> bool | None:
            raising(f"reads {ns}")
            return ns in q.readable

        async def writer_reach(org: str, ns: str, role: Any) -> bool | None:
            raising("writer")
            await done("writer")
            return q.admin if role == Role.ADMIN else q.writer

        async def item_facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, ItemFacts]:
            raising(f"facts {ns}")
            if ns in q.fail_facts:
                raise RuntimeError("item facts unread")
            await done(f"facts {ns}")
            return {u: f for (n, u), f in q.facts.items() if n == ns and u in uris}

        async def turn_maps(org: str, ns: str, pairs: Sequence[tuple[str, int]]):
            raising(f"turn_maps {ns}")
            await done(f"turn_maps {ns}")
            return {(u, r): q.maps[(ns, u, r)] for u, r in pairs if (ns, u, r) in q.maps}

        async def turn_texts(org: str, ns: str, pairs: Sequence[tuple[str, int]]):
            raising(f"turn_texts {ns}")
            await done(f"turn_texts {ns}")
            return {(u, r): q.texts[(ns, u, r)] for u, r in pairs if (ns, u, r) in q.texts}

        async def caller_aliases(org: str, actor: str) -> list[str]:
            raising("aliases")
            return list(q.aliases)

        monkeypatch.setattr(rq, "review_fleet_ready", fleet)
        monkeypatch.setattr(rq.store, "queue_keys", queue_keys)
        monkeypatch.setattr(rq.store, "marked_keys", marked_keys)
        monkeypatch.setattr(rq, "heads_by_ids", heads_by_ids)
        monkeypatch.setattr(rq.decision_reviews, "records_of", records_of)
        monkeypatch.setattr(rq.decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(rq, "active_decision_records", active_decision_records)
        monkeypatch.setattr(decision_trust, "row_reach", viewer_reach)
        monkeypatch.setattr(rq, "row_reach", writer_reach)
        monkeypatch.setattr(discussion_reads, "item_facts", item_facts)
        monkeypatch.setattr(discussion_reads, "turn_maps", turn_maps)
        monkeypatch.setattr(discussion_reads, "turn_texts", turn_texts)
        monkeypatch.setattr(rq, "caller_aliases", caller_aliases)
        monkeypatch.setattr(rq, "utc_now", lambda: NOW)

        # The use-guidance reads of a page's rows: no code link, no tracked source, no
        # event.
        async def states(org: str, heads: Sequence[Any]) -> list[str]:
            raising("guidance")
            return ["not_applicable"] * len(heads)

        async def event_flags(org: str, heads: Sequence[Any], *, timeout_s: float) -> list[None]:
            return [None] * len(heads)

        monkeypatch.setattr(decision_trust, "guidance_code_states", states)
        monkeypatch.setattr(decision_trust, "guidance_source_states", states)
        monkeypatch.setattr(decision_trust, "guidance_event_flags", event_flags)

    def add(self, n: int, *, caller_item: bool = False, **edge: Any) -> MemoryRow:
        """A waiting meeting decision n days old: its head, live edge, page row and
        facts."""
        row = _row(n)
        e = _edge(row, **edge)
        self.heads[str(row.memory_id)] = row
        self.edges.setdefault(_key(row), []).append(e)
        assert e.item_time is not None
        self.keys.append(
            store.QueueKey(
                memory_key=row.memory_key,
                memory_id=str(row.memory_id),
                doc_namespace=e.doc_namespace,
                source_uri=e.source_uri,
                origin=e.origin,
                item_time=e.item_time,
                has_flags=bool(e.check_flags),
                caller_item=caller_item,
            )
        )
        emails = (ANA,) if caller_item else ()
        self.facts[(e.doc_namespace, e.source_uri)] = _facts(e.source_uri, *emails)
        return row


def queued(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    """A `_Queue` read by Ana, a person, with a note list of its own."""
    set_current_auth(_token(ANA))
    with degradations.scoped():
        yield _Queue(monkeypatch)
    set_current_auth(None)


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    yield from queued(monkeypatch)


async def _list(**kw: Any) -> DecisionReviewQueueOutput:
    return await rq.handle_decision_review_queue(
        DecisionReviewQueueInput(org="o", namespace=NS, **kw)
    )


def _ids(out: DecisionReviewQueueOutput) -> list[str]:
    return [r.memory_id for r in out.rows]


def _filters(**over: Any) -> store.QueueFilters:
    base: dict[str, Any] = {
        "origins": ("meeting", "chat"),
        "since": None,
        "source": "",
        "source_uri": "",
        "memory_key": "",
        "has_check_flags": None,
        "needs_evidence": False,
        "participant_mine": False,
    }
    base.update(over)
    return store.QueueFilters(**base)


# The namespace condition the page's caller takes from label_scope.
_NAMES = "(namespace = {ls_t0:String})"


def _cte(sql: str, name: str, following: str) -> str:
    return sql[sql.index(f"{name} AS (") : sql.index(f"{following} AS (")]


# ---- S-Q1 and S-Q2 ----


def test_the_page_statement_reads_decision_rows_under_the_label_condition() -> None:
    """The decision rows take the namespace condition after FINAL."""
    m = _cte(store.queue_keys_sql(_filters(), _NAMES, after=False), "m", "mine")
    assert "FROM loom.memory FINAL" in m and _NAMES in m


def test_the_page_statement_reads_narrow_rows_one_per_decision() -> None:
    sql = store.queue_keys_sql(_filters(), _NAMES, after=False)
    assert sql.count("LIMIT 1 BY memory_key") == 1
    assert len(re.findall(r"\bFROM e\b", sql)) == 1
    assert "FROM n" in _cte(sql, "m", "mine") and "FROM n" in _cte(sql, "mine", "k")
    mine = _cte(sql, "mine", "k")
    assert "source_uri IN (SELECT source_uri FROM n" in mine
    outer = sql[sql.rindex("SELECT memory_key, mid") :]
    for wide in ("value", "quotes", "check_flags"):
        assert wide not in outer, wide
    assert "ifNull(e.item_time, m.row_time) >= {since:DateTime64(3, 'UTC')}" in sql
    assert "changed_at" not in sql
    assert "AS memory_id" not in sql and "m.mid AS mid" in sql
    for name, following in (("n", "e"), ("e", "m")):
        assert "cause NOT IN {privacy:Array(String)}" in _cte(sql, name, following)
    assert "QUALIFY 1\n" in sql  # no cursor condition on a first page
    assert "count() OVER () AS total" in outer
    assert "countIf(caller_item) OVER () AS participant_items" in outer
    assert sql.endswith("\nSETTINGS ignore_data_skipping_indices = 'memory_key_ngram'")


def test_the_page_parameters_bind_the_privacy_causes_and_the_window() -> None:
    p = store.queue_keys_params("o", NS, _filters(), aliases=(), after=None, limit=20)
    assert p["privacy"] == list(PRIVACY_CAUSES)
    assert (p["all"], p["aliases"], p["limit_plus_one"]) == (1, [""], 21)
    since = NOW - timedelta(days=30)
    p = store.queue_keys_params("o", NS, _filters(since=since), aliases=(ANA,), after=None, limit=1)
    assert (p["all"], p["since"], p["aliases"]) == (0, since, [ANA])


@pytest.mark.parametrize(
    ("over", "fragment", "times"),
    [
        ({"source_uri": "zoom://m1"}, "source_uri = {source_uri:String}", 2),
        ({"memory_key": "decision:1"}, "memory_key = {memory_key:String}", 3),
        ({"has_check_flags": True}, "AND e.has_flags", 1),
        ({"has_check_flags": False}, "AND NOT e.has_flags", 1),
        ({"needs_evidence": True}, "action = 'needs_evidence'", 1),
        ({"participant_mine": True}, "AND caller_item", 1),
        ({"source": "zoom"}, "e.source_name = {source:String}", 1),
    ],
)
def test_each_filter_binds_its_condition(over: dict[str, Any], fragment: str, times: int) -> None:
    f = _filters(**over)
    sql = store.queue_keys_sql(f, _NAMES, after=False)
    assert sql.count(fragment) == times, sql
    assert fragment not in store.queue_keys_sql(_filters(), _NAMES, after=False)
    params = store.queue_keys_params("o", NS, f, aliases=(), after=None, limit=20)
    for name in ("source_uri", "memory_key", "source"):
        assert (name in params) == bool(over.get(name)), name


def test_a_later_page_reads_after_its_position() -> None:
    sql = store.queue_keys_sql(_filters(), _NAMES, after=True)
    assert "item_time < {ct:DateTime64(3, 'UTC')}" in sql and "memory_key > {ck:String}" in sql
    at = NOW - timedelta(days=2)
    params = store.queue_keys_params(
        "o", NS, _filters(), aliases=(), after=(at, "decision:2"), limit=20
    )
    assert (params["ct"], params["ck"]) == (at, "decision:2")


@pytest.mark.parametrize(("key", "after"), [(False, False), (True, False), (False, True)])
def test_the_marked_statement_lists_marks_newest_first(key: bool, after: bool) -> None:
    sql = store.marked_keys_sql(memory_key=key, after=after)
    for part in (
        "action = 'reject'",
        "GROUP BY memory_id",
        "max(at) AS marked_at",
        "QUALIFY",
        "ORDER BY marked_at DESC, mid ASC",
    ):
        assert part in sql, part
    assert "AS memory_id" not in sql
    assert ("memory_key = {memory_key:String}" in sql) == key
    assert ("marked_at < {ct:DateTime64(3, 'UTC')}" in sql) == after


# ---- the handler ----


async def test_a_page_lists_the_waiting_rows_newest_first_with_its_counts(queue: _Queue) -> None:
    first, second = queue.add(1, caller_item=True), queue.add(2)
    out = await _list()
    assert _ids(out) == [str(first.memory_id), str(second.memory_id)]
    assert (out.total, out.participant_items, out.older_total, out.next_cursor) == (2, 1, 0, "")
    (f, after, limit), *more = queue.queue_calls
    assert (after, limit, more) == (None, 20, [])
    assert f.since == NOW - timedelta(days=30) and f.origins == DISCUSSION_ORIGINS


@pytest.mark.parametrize("origin", ["email", "issue"])
async def test_the_list_filters_to_the_decisions_of_one_kind_of_thread(
    queue: _Queue, origin: str
) -> None:
    await _list(origin=origin)
    assert {f.origins for f, _after, _limit in queue.queue_calls} == {(origin,)}


async def test_each_row_says_to_validate_its_decision_as_a_lead(queue: _Queue) -> None:
    """AC-T9: fails when a waiting meeting decision's row carries no guidance, or one that
    reads it as a decision to follow."""
    queue.add(1)
    (row,) = (await _list()).rows
    g = row.use_guidance
    assert g is not None and (g.next_step, g.review) == ("validate_lead", "none")
    assert "discussion_unconfirmed" in g.reasons
    assert row.model_dump(mode="json")["use_guidance"]["next_step"] == "validate_lead"


async def test_the_cursor_names_the_next_position_and_its_filters(queue: _Queue) -> None:
    rows = [queue.add(n) for n in (1, 2, 3)]
    one = await _list(limit=1)
    assert _ids(one) == [str(rows[0].memory_id)] and one.next_cursor
    two = await _list(limit=1, cursor=one.next_cursor)
    assert _ids(two) == [str(rows[1].memory_id)]
    assert queue.queue_calls[-1][1] == (NOW - timedelta(days=1), rows[0].memory_key)
    three = await _list(limit=1, cursor=two.next_cursor)
    assert _ids(three) == [str(rows[2].memory_id)] and three.next_cursor == ""


@pytest.mark.parametrize(
    "changed",
    [
        {"source_uri": "zoom://m9"},
        {"memory_key": "decision:9"},
        {"marked_wrong": True},
        {"include_quotes": True},
        {"origin": "chat"},
        {"window_days": 0},
    ],
)
async def test_a_cursor_replayed_under_other_filters_is_refused(
    queue: _Queue, changed: dict[str, Any]
) -> None:
    queue.add(1)
    queue.add(2)
    one = await _list(limit=1)
    with pytest.raises(CursorFiltersChangedError):
        await _list(limit=1, cursor=one.next_cursor, **changed)


async def test_a_row_the_records_read_confirmed_is_dropped(queue: _Queue) -> None:
    confirmed, waiting = queue.add(1), queue.add(2)
    sha = served_content_sha256(confirmed.value)
    queue.records.append(_record(str(confirmed.memory_id), "confirm", f"human:{CY}", 1, sha))
    out = await _list()
    assert _ids(out) == [str(waiting.memory_id)]
    assert out.total == 2  # the statement's count: an upper bound


async def test_the_wide_reads_go_in_one_round_before_the_turns(queue: _Queue) -> None:
    """The budget rests on it: the six keyed reads of a page side by side, then the turns
    around its quotes."""
    wide = ("edges", "heads", "decision_records", "records", f"facts {NS}", "writer")
    queue.add(1)
    queue.round = set(wide)
    await _list()
    ev = queue.events
    first_end = next(i for i, e in enumerate(ev) if e.startswith("end "))
    assert {f"start {r}" for r in wide} <= set(ev[:first_end]), ev
    last_wide_end = max(i for i, e in enumerate(ev) if e in {f"end {r}" for r in wide})
    turns = [i for i, e in enumerate(ev) if e.startswith(("start turn_maps", "start turn_texts"))]
    assert turns and min(turns) > last_wide_end, ev


async def test_a_row_whose_page_edge_is_gone_since_is_dropped(queue: _Queue) -> None:
    retired, waiting = queue.add(1), queue.add(2)
    queue.edges[_key(retired)] = [replace(queue.edges[_key(retired)][0], state="retired")]
    out = await _list()
    assert _ids(out) == [str(waiting.memory_id)]


async def test_a_head_gone_or_rejected_since_the_page_is_dropped(queue: _Queue) -> None:
    gone, rejected, waiting = queue.add(1), queue.add(2), queue.add(3)
    del queue.heads[str(gone.memory_id)]
    queue.heads[str(rejected.memory_id)] = rejected.model_copy(update={"status": "rejected"})
    assert _ids(await _list()) == [str(waiting.memory_id)]


async def test_a_key_with_an_edge_pending_its_privacy_purge_is_dropped(queue: _Queue) -> None:
    pending, waiting = queue.add(1), queue.add(2)
    stamped = replace(
        queue.edges[_key(pending)][0], source_uri="zoom://copy", state="retired", cause="erasure"
    )
    queue.edges[_key(pending)].append(stamped)
    assert _ids(await _list()) == [str(waiting.memory_id)]


async def test_window_days_zero_lists_every_date(queue: _Queue) -> None:
    old = queue.add(90)
    out = await _list(window_days=0)
    assert _ids(out) == [str(old.memory_id)]
    assert [c[0].since for c in queue.queue_calls] == [None]


async def test_an_empty_first_page_with_a_window_counts_the_older_decisions(queue: _Queue) -> None:
    queue.add(90)
    queue.add(120)
    out = await _list()
    assert (out.rows, out.total, out.older_total) == ([], 0, 2)
    (first, _, _), (second, after, limit) = queue.queue_calls
    assert first.since is not None and (second.since, after, limit) == (None, None, 0)


async def test_older_total_costs_no_statement_on_any_other_page(queue: _Queue) -> None:
    for n in (1, 2, 3, 90):
        queue.add(n)
    assert (await _list()).older_total == 0 and len(queue.queue_calls) == 1
    one = await _list(limit=2)
    assert one.next_cursor
    queue.keys = [k for k in queue.keys if k.memory_key != "decision:3"]  # attested since
    queue.queue_calls.clear()
    later = await _list(limit=2, cursor=one.next_cursor)
    assert (later.rows, later.total, later.older_total) == ([], 2, 0)
    # The empty later page reads its counts again without the cursor, in the window.
    assert [(after, limit) for _, after, limit in queue.queue_calls] == [
        ((NOW - timedelta(days=2), "decision:2"), 2),
        (None, 0),
    ]
    assert all(f.since is not None for f, _, _ in queue.queue_calls)
    queue.queue_calls.clear()
    assert (await _list(window_days=0)).older_total == 0
    assert len(queue.queue_calls) == 1


async def test_needs_evidence_keeps_the_rows_the_records_read_so(queue: _Queue) -> None:
    asked, plain = queue.add(1), queue.add(2)
    sha = served_content_sha256(asked.value)
    queue.records.append(_record(str(asked.memory_id), "needs_evidence", f"human:{CY}", 1, sha))
    assert _ids(await _list(needs_evidence=True)) == [str(asked.memory_id)]
    assert queue.queue_calls[-1][0].needs_evidence is True
    assert _ids(await _list(needs_evidence=False)) == [str(plain.memory_id)]
    assert queue.queue_calls[-1][0].needs_evidence is False


async def test_the_fleet_gate_answers_503_before_any_read(queue: _Queue) -> None:
    queue.fleet = False
    with pytest.raises(OverloadedError):
        await _list()
    assert queue.calls == []


@pytest.mark.parametrize(
    "waiting_only",
    [
        {"source": "zoom"},
        {"has_check_flags": True},
        {"needs_evidence": False},
        {"participant_mine": True},
        {"source_uri": "zoom://m1"},
    ],
)
async def test_marked_wrong_refuses_a_waiting_filter(
    queue: _Queue, waiting_only: dict[str, Any]
) -> None:
    queue.fleet = False  # the filter check comes first
    with pytest.raises(ValidationError) as e:
        await _list(marked_wrong=True, **waiting_only)
    assert e.value.extra["reason"] == "filters"


async def test_marked_wrong_reads_heads_and_records_before_the_edges(queue: _Queue) -> None:
    row = queue.add(1)
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(update={"status": "rejected"})
    sha = served_content_sha256(row.value)
    queue.records.append(_record(mid, "reject", f"human:{CY}", 1, sha))
    queue.marks.append(store.MarkedKey(mid, NOW - timedelta(hours=1)))
    out = await _list(marked_wrong=True)
    assert _ids(out) == [mid]
    reads = [c for c in queue.calls if c in ("heads", "records", "edges")]
    assert reads[-1] == "edges" and set(reads[:2]) == {"heads", "records"}


@pytest.mark.parametrize("read", ["records", "heads"])
async def test_a_failed_records_or_heads_read_fails_the_request(queue: _Queue, read: str) -> None:
    queue.add(1)
    queue.fail[read] = RuntimeError(f"{read} unread")
    with pytest.raises(RuntimeError):
        await _list()


async def test_a_failed_facts_read_serves_its_rows_without_actions(queue: _Queue) -> None:
    queue.add(1, caller_item=True)
    queue.fail_facts.add(NS)
    with degradations.scoped():
        out = await _list()
    (row,) = out.rows
    assert (row.review_actions, row.review_refusals, row.caller_participant) == ([], {}, False)
    assert "decision_trust: item_facts_unread" in "\n".join(out.degraded)


async def test_a_failed_role_read_serves_every_row_without_actions(queue: _Queue) -> None:
    queue.add(1, caller_item=True)
    queue.add(2)
    queue.fail["writer"] = RuntimeError("grant unread")
    with degradations.scoped():
        out = await _list()
    assert [r.review_actions for r in out.rows] == [[], []]
    assert [r.review_refusals for r in out.rows] == [{}, {}]
    assert "decision_trust: roles_unread" in "\n".join(out.degraded)


async def test_unread_spellings_serve_every_row_without_actions(queue: _Queue) -> None:
    queue.add(1, caller_item=True)
    queue.fail["aliases"] = RuntimeError("directory unread")
    with degradations.scoped():
        out = await _list()
    assert out.rows[0].review_actions == [] and out.rows[0].caller_participant is False
    assert "decision_trust: roles_unread" in "\n".join(out.degraded)
