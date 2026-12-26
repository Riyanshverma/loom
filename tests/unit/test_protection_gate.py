"""Whose writes a namespace's memory protection judges, and the read of the rule
(`server.memory.store.protection_gate`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Sequence
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core.errors import OverloadedError
from server.memory.app import conflicts, proposals
from server.memory.domain import protection, review_policy
from server.memory.domain.protection import MemoryProtectedError
from server.memory.domain.review_policy import INDEPENDENT, NamespaceRules
from server.memory.store import (
    MemoryRow,
    build_memory_version_row,
    protection_gate,
    review_gate,
)
from server.memory.store.pg_memory import AdmissionContendedError, SourceDeletedError
from server.memory.store.rows import identity_key
from server.settings import settings
from tests.unit.test_memory_verify import _row

pytestmark = pytest.mark.review_gate  # these run the read of the rules
BOT = "process:bot"


class _Namespaces:
    """A ClickHouse client that answers the rules read from `rules`."""

    def __init__(self, rules: dict[str, NamespaceRules]) -> None:
        self.rules, self.down = rules, False
        self.asked: list[list[str]] = []

    async def query_all(self, _sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.asked.append(params["namespaces"])
        if self.down:
            raise ConnectionError("the namespace table is unreachable")
        return [
            {
                "namespace": n,
                "review_policy": r.review,
                "memory_protection": r.protection,
                "writer_proposals": r.writer_proposals,
            }
            for n, r in self.rules.items()
            if n in params["namespaces"]
        ]


@pytest.fixture(autouse=True)
def _agents_call(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A server with sign-in, whose request is no person's own call."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    before = protection_gate._own_call
    protection_gate.use_own_call(lambda: False)
    yield
    protection_gate.use_own_call(before)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _Namespaces:
    client = _Namespaces(
        {
            "guarded": NamespaceRules("", protection.PEOPLE),
            "both": NamespaceRules(INDEPENDENT, protection.PEOPLE),
            "unknown": NamespaceRules("", "strict"),
            "ns": NamespaceRules("", protection.PEOPLE),
        }
    )
    monkeypatch.setattr(protection_gate, "_default_client", lambda: client)
    return client


def _new(namespace: str, **over: Any) -> dict[str, Any]:
    return build_memory_version_row(_row(namespace=namespace, **over))


async def _rules(ch: Any, *rows: dict[str, Any], writer: str = BOT) -> review_gate.CommitRules:
    return await review_gate.rules_for(rows, writer=writer, ch=ch)


async def test_one_statement_for_both_rules(ch: _Namespaces) -> None:
    rows = [_new(ns) for ns in ("both", "guarded", "off", "unknown")]
    rules = await _rules(ch, *rows, _new("guarded", user_id="u1"))
    assert ch.asked == [["both", "guarded", "off", "unknown"]]
    assert rules.review == {
        ("o", "both"): INDEPENDENT,
        ("o", "guarded"): "",
        ("o", "off"): "",
        ("o", "unknown"): "",
    }
    # A stored value this build does not know turns the rule on.
    assert rules.protection == {("o", "both"), ("o", "guarded"), ("o", "unknown")}
    # A person's writes through an agent earn no review; the protection judges them.
    persons = await _rules(ch, _new("both"), writer="human:ann")
    assert (persons.review, persons.protection) == ({("o", "both"): ""}, {("o", "both")})
    assert review_gate.orgs_asked([_new("both")]) == ["o"]


async def test_a_derived_shadow_answers_to_its_targets_rules(ch: _Namespaces) -> None:
    """Under either name, with one read, and with none past it in a pass that asked."""
    rows = [_new("both"), _new("both~derived")]
    rules = await _rules(ch, *rows)
    assert (rules.review, rules.protection) == (
        {("o", "both"): INDEPENDENT},
        {("o", "both")},
    )
    assert ch.asked == [["both"]]
    with review_policy.known():
        assert await protection_gate.of("o", "both~derived") == {("o", "both")}
        assert await _rules(ch, _new("both~derived")) == rules
    assert ch.asked == [["both"]] * 2


async def test_a_labelled_row_is_refused_before_its_commit(ch: _Namespaces) -> None:
    """As the commit would refuse it, whichever name holds the memory."""
    for held, stored in (("guarded", "guarded~derived"), ("guarded~derived", "guarded")):
        row = _new(stored, value="new content")
        ch.asked.clear()
        await protection_gate.refuse_row(row, [_row(namespace=held)])
        assert ch.asked == []  # nobody stands behind the memory
        with pytest.raises(MemoryProtectedError) as refused:
            await protection_gate.refuse_row(row, [_row(namespace=held, pinned=True)])
        assert refused.value.extra["refused_action"] == "text"
        assert ch.asked == [["guarded"]]


async def test_a_batch_leaves_the_rows_held_apart_after_one_refused_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With one round: the first refusal, which has the other names read, spends none. A key
    whose own head is served and newer than the protected memory beside it is written."""
    monkeypatch.setattr(settings, "pg_admission_rounds", 1)
    held, newer, free = (_row(memory_key=k, version=v) for k, v in (("a", 1), ("b", 9), ("c", 1)))
    beside = {
        identity_key(r): r
        for r in (_row(memory_key=k, namespace="ns~derived", pinned=True, version=5) for k in "ab")
    }
    asked: list[list[Any]] = []
    passes: list[list[str]] = []

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        asked.append(sorted(keys))
        return {k: beside[k] for k in keys if k in beside}

    async def write(apart: Any) -> int:
        passes.append([r.memory_key for r in (held, newer, free) if not apart(r)])
        if "a" in passes[-1]:
            raise protection.refusal(next(iter(beside.values())), "pin", "text")
        return len(passes[-1])

    monkeypatch.setattr(protection_gate, "memory_rows_by_identity_keys", heads)
    assert await protection_gate.rejudged_apart(write) == 2
    assert passes == [["a", "b", "c"], ["b", "c"]]
    assert [[(k[1], k[5]) for k in keys] for keys in asked] == [[("ns~derived", k) for k in "abc"]]


class _Store:
    """The rows of `ns` by id, and those their keys hold in its shadow. A write of versions
    is judged as its commit judges it."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *rows: MemoryRow, beside: Sequence[MemoryRow] = ()
    ) -> None:
        self.rows = {str(r.memory_id): r for r in rows}
        self.beside = {identity_key(r): r for r in beside}
        self.written: dict[str, str] = {}  # memory key -> the status of its new version
        # Rows a person changes, and ids deleted, between the read of a write and its commit.
        self.meanwhile: list[MemoryRow] = []
        self.deleted: set[str] = set()
        monkeypatch.setattr(memory_repo, "heads_by_ids", self.heads_by_ids)
        monkeypatch.setattr(memory_repo, "write_versions_by_ids", self.write)
        monkeypatch.setattr(protection_gate, "memory_rows_by_identity_keys", self.by_keys)

    async def heads_by_ids(self, _org: str, _ns: str, ids: list[str], **_: Any) -> dict[str, Any]:
        return {mid: self.rows[mid] for mid in ids if mid in self.rows}

    async def by_keys(self, keys: Any, **_: Any) -> dict[Any, Any]:
        return {k: self.beside[k] for k in keys if k in self.beside}

    async def write(
        self, _org: str, ids: list[str], update: Any, *, skip: Any, strong: bool, **_: Any
    ) -> int:
        assert strong  # a lagging replica would hand the next pass the row a commit refused
        heads = [h for mid in ids if (h := self.rows.get(mid)) is not None and not skip(h)]
        rows = [
            build_memory_version_row(h, **{"version": h.version + 1} | update(h)) for h in heads
        ]
        self.rows |= {str(r.memory_id): r for r in self.meanwhile}
        if self.deleted & {str(h.memory_id) for h in heads}:
            self.rows = {mid: r for mid, r in self.rows.items() if mid not in self.deleted}
            raise SourceDeletedError("deleted since the read")
        current = {identity_key(r): r for r in self.rows.values()} | self.beside
        protection.enforce_protection(rows, current, protection=frozenset({("o", "ns")}))
        self.written |= {r["memory_key"]: r["status"] for r in rows}
        return len(rows)


async def _flag_peers(new: MemoryRow, peers: list[str]) -> None:
    await conflicts.mark_peers_conflicted(
        org="o", namespace="ns", new_memory_id=str(new.memory_id), peer_ids=peers
    )


async def _surface(new: MemoryRow, peers: list[str]) -> None:
    await proposals._surface_conflicts("o", [(new, peers)])


@pytest.mark.parametrize("mark", [_flag_peers, _surface])
async def test_a_conflict_mark_leaves_the_peer_held_apart_and_marks_a_proposal(
    monkeypatch: pytest.MonkeyPatch, mark: Callable[[MemoryRow, list[str]], Awaitable[None]]
) -> None:
    """Both of their keys hold a protected memory in the shadow. A proposal serves nothing,
    so it takes no memory's place, whatever else the batch holds."""
    new, held, trial, free = (
        _row(memory_key=key, memory_id=f"id-{key}", status=status)
        for key, status in (
            ("new", "active"),
            ("held", "active"),
            ("trial", "proposed"),
            ("free", "active"),
        )
    )
    beside = [
        _row(memory_key=key, namespace="ns~derived", pinned=True, version=900)
        for key in ("held", "trial")
    ]
    store = _Store(monkeypatch, new, held, trial, free, beside=beside)
    await mark(new, [str(r.memory_id) for r in (held, trial, free)])
    store.written.pop("new", None)
    assert store.written == {"trial": "proposed", "free": "conflicted"}


@pytest.mark.parametrize("mark", [_flag_peers, _surface])
async def test_a_conflict_mark_leaves_the_peer_deleted_since_its_read(
    monkeypatch: pytest.MonkeyPatch, mark: Callable[[MemoryRow, list[str]], Awaitable[None]]
) -> None:
    """Fails when one deleted peer has the write refused for the peers beside it, or fails the
    `memory.set` whose verdict it is."""
    new, gone, stays = (_row(memory_key=k, memory_id=f"id-{k}") for k in ("new", "gone", "stays"))
    store = _Store(monkeypatch, new, gone, stays)
    store.deleted = {"id-gone"}
    await mark(new, ["id-gone", "id-stays"])
    store.written.pop("new", None)
    assert store.written == {"stays": "conflicted"}


async def test_a_batch_refused_at_every_pass_answers_contended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "pg_admission_rounds", 2)
    passes = 0

    async def write() -> None:
        nonlocal passes
        passes += 1
        raise SourceDeletedError("deleted since the read")

    with pytest.raises(AdmissionContendedError) as refused:
        await protection_gate.rejudged(write)
    assert passes == 3 and type(refused.value) is AdmissionContendedError


async def test_a_deletion_alone_has_no_key_left_for_its_other_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pass after a deletion leaves a key for the pinned memory under its other
    name, as after a refusal of the rule: no pass has read whether the rule is on."""
    gone, stays = (_row(memory_key=k, memory_id=f"id-{k}") for k in ("gone", "stays"))
    beside = _row(memory_key="stays", memory_id="id-beside", namespace="ns~derived", pinned=True)
    _Store(monkeypatch, gone, stays, beside=[beside])
    rows, refusal = [gone, stays], [SourceDeletedError("deleted since the read")]

    async def write(held: Callable[[Any], bool]) -> list[str]:
        kept = [row.memory_key for row in rows if not held(row)]
        if refusal:
            rows.remove(gone)
            raise refusal.pop()
        return kept

    assert await protection_gate.rejudged_apart(write) == ["stays"]


@pytest.mark.parametrize("pinned", ["before", "since", "under the other name", "nowhere"])
@pytest.mark.parametrize("status", ["duplicate", "conflicted"])
async def test_a_late_verdict_leaves_what_only_a_person_may_change(
    monkeypatch: pytest.MonkeyPatch, ch: _Namespaces, status: str, pinned: str
) -> None:
    """A person pinned the stored row before its verdict read it or since, or the memory its
    key holds in the shadow. The write stands, and a flag on a pinned row is no change of
    it. A verdict no commit refuses asks for no rule of its own."""
    row, held = (_row(content_sha256="judged", pinned=pin) for pin in (False, True))
    beside = [_row(namespace="ns~derived", version=900, pinned=True)]
    store = _Store(
        monkeypatch,
        held if pinned == "before" else row,
        beside=beside if pinned == "under the other name" else (),
    )
    store.meanwhile = [held] if pinned == "since" else []
    landed = await conflicts.mark_judged_write(
        org="o",
        namespace="ns",
        memory_id=str(row.memory_id),
        expected_sha256="judged",
        update=lambda _row: {"status": status},
    )
    flags_it = status == "conflicted" and pinned != "under the other name"
    lands = pinned == "nowhere" or flags_it
    assert (landed, store.written) == (lands, {row.memory_key: status} if lands else {})
    refused = pinned != "nowhere" and (pinned, status) != ("before", "conflicted")
    assert ch.asked == ([["ns"]] if refused else [])


async def test_a_pass_judges_its_write_by_one_read(ch: _Namespaces) -> None:
    """What a guard asked is what the review rule and the commit take."""
    judged = {("o", "both")}
    for passes in (1, 2):  # the next pass asks again
        with review_policy.known():
            assert await protection_gate.of("o", "both") == judged
            read = await review_gate.rule_of(ch, "o", "both")  # type: ignore[arg-type]
            with review_policy.known(read):
                rules = await _rules(ch, _new("both"))
        assert (rules.review, rules.protection) == ({("o", "both"): INDEPENDENT}, judged)
        assert ch.asked == [["both"]] * passes


async def test_an_unread_rule_refuses(ch: _Namespaces) -> None:
    ch.down = True
    for refused in (_rules(ch, _new("guarded"), writer="human:ann"), protection_gate.of("o", "x")):
        with pytest.raises(OverloadedError) as unread:
            await refused
        assert unread.value.message == review_policy.RULE_UNREAD


async def test_an_own_call_and_sign_in_off_read_only_the_review_rules(
    ch: _Namespaces, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def only_review() -> None:
        assert await protection_gate.of("o", "guarded") == protection.NONE
        rules = await _rules(ch, _new("guarded"), writer="human:ann")
        assert rules == review_gate.CommitRules({("o", "guarded"): ""}, protection.NONE)
        assert review_gate.orgs_asked([_new("guarded")]) == ["o"]

    with protection.exempt("review_record"):
        await only_review()
    protection_gate.use_own_call(lambda: True)
    await only_review()
    protection_gate.use_own_call(None)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: False)
    await only_review()
    assert ch.asked == [["guarded"]] * 3


async def test_an_early_refusal_reads_the_rule_for_a_protected_head_alone(ch: _Namespaces) -> None:
    pinned = {"pinned": True}
    await protection_gate.refuse_early([None, _row(namespace="guarded")], "delete")
    assert ch.asked == []
    await protection_gate.refuse_early([_row(namespace="off", **pinned)], "delete")
    with pytest.raises(MemoryProtectedError) as refused:
        await protection_gate.refuse_early([_row(namespace="guarded", **pinned)], "delete")
    assert refused.value.extra["refused_action"] == "delete"
    assert ch.asked == [["off"], ["guarded"]]
    # A rule the operation already read is not read again.
    with review_policy.known({("o", "off"): NamespaceRules("", protection.PEOPLE)}):
        assert await protection_gate.of("o", "off") == {("o", "off")}
    assert len(ch.asked) == 2
