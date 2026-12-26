"""The mixed-version gate skips cleanly where it cannot run."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest

from scripts.gates import mixed_version
from tests.unit.clock_fake import ManualClock


def test_without_docker_the_gate_skips_with_exit_0(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.main([]) == 0
    assert "skipped" in capsys.readouterr().out


def test_with_require_the_gate_fails_where_it_cannot_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.main(["--require"]) == 1
    assert "cannot run" in capsys.readouterr().out


def test_without_npm_no_bundle_is_built(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text("{}")
    monkeypatch.setattr(mixed_version.shutil, "which", lambda _name: None)
    assert mixed_version.build_frontend(tmp_path) is False


def test_the_next_tree_carries_one_migration_more(tmp_path) -> None:
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "029_instances.sql").write_text("SELECT 1;\n")
    (migrations / "030_shared_replica_state.sql").write_text("SELECT 1;\n")
    assert mixed_version.add_noop_migration(tmp_path) == "031_mixed_version_gate.sql"
    assert (migrations / "031_mixed_version_gate.sql").read_text().endswith("SELECT 1;\n")


@pytest.mark.parametrize("conflict", [False, True])
def test_an_isolated_container_name_is_removed_only_after_a_successful_start(
    monkeypatch: pytest.MonkeyPatch, conflict: bool
) -> None:
    import subprocess
    from types import SimpleNamespace

    calls = []
    monkeypatch.setenv("LOOM_CH_CONTAINER", "test-mixed-isolated")
    monkeypatch.setattr(mixed_version, "_free_port", lambda: 18123)
    monkeypatch.setattr(
        mixed_version.httpx, "get", lambda *a, **k: SimpleNamespace(status_code=200)
    )

    def run(cmd, **kwargs):
        calls.append(cmd)
        if conflict and cmd[:2] == ["docker", "run"]:
            raise subprocess.CalledProcessError(125, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(mixed_version.subprocess, "run", run)
    if conflict:
        with pytest.raises(subprocess.CalledProcessError):
            with mixed_version.clickhouse(False):
                pytest.fail("a failed container start must not yield a store")
        assert len(calls) == 1
    else:
        with mixed_version.clickhouse(False) as port:
            assert port == 18123
        # `-v`: the image keeps its data in an anonymous volume the removal must take.
        assert calls[-1] == ["docker", "rm", "-f", "-v", "test-mixed-isolated"]
    assert calls[0][calls[0].index("--name") + 1] == "test-mixed-isolated"


class _Build:
    """A replica that answers every call with one body and keeps what it was sent."""

    def __init__(self, reply: dict) -> None:
        self.reply = reply
        self.calls: list[tuple[str, dict]] = []

    def call(self, _token: str, op: str, body: dict) -> dict:
        self.calls.append((op, body))
        return self.reply


@pytest.mark.parametrize(
    ("old_reply", "failures"),
    [
        # A base build with no `known_as_of`: today's row, the field named, no coverage.
        ({"found": True, "value": "by N", "ignored_args": ["known_as_of"]}, 0),
        # A base build that reads the history answers as N does.
        ({"found": True, "verdict": "value", "coverage": {"complete": True}}, 0),
        # Today's row with nothing that says the time was not applied.
        ({"found": True, "value": "by N"}, 1),
        # A verdict without the coverage block.
        ({"found": True, "value": "by N", "verdict": "value", "ignored_args": ["known_as_of"]}, 1),
    ],
)
def test_past_time_get_across_checks_what_each_build_answers(
    monkeypatch: pytest.MonkeyPatch, old_reply: dict, failures: int
) -> None:
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    old = _Build(old_reply)
    new = _Build({"found": True, "verdict": "value", "coverage": {"complete": True}})
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    scenario.past_time_get_across()
    assert len(scenario.failures) == failures, scenario.failures
    for build in (old, new):
        ((op, body),) = build.calls
        assert op == "memory.get" and body["memory_key"] == "facts/N" and body["known_as_of"]
    blind = _Build({"found": True, "value": "by N"})
    scenario = mixed_version.Scenario(old, blind, blind, 0)  # type: ignore[arg-type]
    scenario.past_time_get_across()
    assert scenario.failures[0].startswith("N answers a read at another time")


class _Refusing(_Build):
    """A replica that refuses every call, as `Scenario.call` reports a refusal."""

    status = 422

    def call(self, _token: str, op: str, body: dict) -> dict:
        self.calls.append((op, body))
        raise AssertionError(f"{op}: {self.status} {self.reply}")


class _Absent(_Refusing):
    """A replica that has no such op."""

    status = 404


@pytest.mark.parametrize(
    ("old", "failures"),
    [
        # A base build with no `known_as_of` on these ops refuses the field by its code.
        (_Refusing({"code": "PAST_TIME_UNSUPPORTED"}), 0),
        # One that drops the field names it, and answers no coverage.
        (_Build({"found": True, "ignored_args": ["known_as_of"]}), 0),
        # A base build that reads at a time answers as N does.
        (_Build({"found": False, "coverage": {"complete": True}}), 0),
        # Today's answer with nothing that says the time was not applied, for each op.
        (_Build({"found": True}), 2),
        # A refusal for another reason is not the base build declining a time field.
        (_Refusing({"code": "FORBIDDEN"}), 2),
        # A base build with neither op answers 404, which a caller reads as no answer.
        (_Absent({"detail": "Not Found"}), 0),
        # A refusal whose text only mentions 404 is not that answer.
        (_Refusing({"code": "FORBIDDEN", "message": "skill.get: 404 ms"}), 2),
    ],
)
def test_past_time_skills_across_checks_what_each_build_answers(
    monkeypatch: pytest.MonkeyPatch, old: _Build, failures: int
) -> None:
    """Fails when the gate passes a base build that serves today's skill or guide for a
    read at a time with no sign that it did, or when N answers either op with no block."""
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    old.calls.clear()
    new = _Build({"found": False, "coverage": {"complete": True}})
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    scenario.past_time_skills_across()
    assert len(scenario.failures) == failures, scenario.failures
    for build in (old, new):
        assert [op for op, _ in build.calls] == ["skill.get", "namespace.guide_get"]
        assert all(body["known_as_of"] for _, body in build.calls)
    blind = _Build({"found": True})
    scenario = mixed_version.Scenario(old, blind, blind, 0)  # type: ignore[arg-type]
    scenario.past_time_skills_across()
    assert scenario.failures[0] == "N answers skill.get with known_as_of with a coverage block"


@pytest.mark.parametrize(
    ("old", "failures"),
    [
        # A base build with no `known_as_of` on these ops refuses the field by its code.
        (_Refusing({"code": "PAST_TIME_UNSUPPORTED"}), 0),
        # One that drops the field names it, and answers no block.
        (_Build({"found": True, "ignored_args": ["known_as_of"]}), 0),
        # A base build that reads at a time answers as N does.
        (_Build({"history_coverage": {"complete": True}, "coverage": {"complete": True}}), 0),
        # Today's document: its `coverage` says how much text came back, not what time.
        (_Build({"found": True, "coverage": {"complete": True}}), 1),
        # Today's answer with nothing that says the time was not applied, for each op.
        (_Build({"found": True}), 2),
        # A refusal for another reason is not the base build declining a time field.
        (_Refusing({"code": "FORBIDDEN"}), 2),
    ],
)
def test_past_time_documents_across_checks_what_each_build_answers(
    monkeypatch: pytest.MonkeyPatch, old: _Build, failures: int
) -> None:
    """Fails when the gate passes a base build that serves today's document or today's
    hits for a read at a time with no sign that it did, or when N answers either op
    with no block."""
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    old.calls.clear()
    new = _Build({"history_coverage": {"complete": True}, "coverage": {"complete": True}})
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    scenario.past_time_documents_across()
    assert len(scenario.failures) == failures, scenario.failures
    for build in (old, new):
        assert [op for op, _ in build.calls] == ["knowledge.get", "knowledge.search"]
        assert all(body["known_as_of"] for _, body in build.calls)
    blind = _Build({"found": True, "coverage": {"complete": True}})
    scenario = mixed_version.Scenario(old, blind, blind, 0)  # type: ignore[arg-type]
    scenario.past_time_documents_across()
    assert scenario.failures[0] == (
        "N answers knowledge.get with known_as_of with a history_coverage block"
    )


_RESTORED_SINCE = {
    "found": True,
    "restored_since": True,
    "history_coverage": {"gaps": [{"kind": "documents", "reason": "not_recorded", "count": 1}]},
}


@pytest.mark.parametrize(
    ("old", "read", "failures"),
    [
        # A base build whose record keeps no delete time: N marks the document.
        (_Build({"restored": True}), _RESTORED_SINCE, 0),
        # A base build whose record keeps it: N reads the document as deleted then.
        (_Build({"restored": True}), {"found": False, "history_coverage": {"gaps": []}}, 0),
        # The document served as live then, with nothing that says it may not have been.
        (_Build({"restored": True}), {"found": True, "history_coverage": {"gaps": []}}, 1),
        # The mark without the gap, and the gap without the mark.
        (_Build({"restored": True}), {**_RESTORED_SINCE, "history_coverage": {"gaps": []}}, 1),
        (_Build({"restored": True}), {**_RESTORED_SINCE, "restored_since": False}, 1),
        # A base build that restores nothing leaves nothing to read.
        (_Build({"restored": False, "reason": "not_restorable"}), _RESTORED_SINCE, 1),
        (_Refusing({"code": "BACKEND_UNAVAILABLE"}), _RESTORED_SINCE, 1),
        # A base build with no such op answers 404: no restore, no record.
        (_Absent({"detail": "Not Found"}), _RESTORED_SINCE, 0),
    ],
)
def test_a_restore_by_the_base_build_is_read_on_n_at_a_time_before_it(
    monkeypatch: pytest.MonkeyPatch, old: _Build, read: dict, failures: int
) -> None:
    """Fails when the gate passes N serving, at a time between a delete and the base
    build's restore, the document as live with no mark and no gap, or passes a base
    build that did not restore it."""
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    monkeypatch.setattr(mixed_version.time, "sleep", lambda _s: None)
    monkeypatch.setattr(mixed_version, "LINK_WAIT_S", 0.0)
    old.calls.clear()
    new = _Build(read)
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    scenario.base_restore_read_at_a_time()
    assert len(scenario.failures) == failures, scenario.failures
    assert [op for op, _ in old.calls] == ["knowledge.restore"]
    written, reads = new.calls[:2], new.calls[2:]
    assert [op for op, _ in written] == ["knowledge.add", "knowledge.delete"]
    restored = isinstance(old.reply.get("restored"), bool) and old.reply["restored"]
    assert bool(reads) is restored
    for op, body in reads:
        assert op == "knowledge.get" and body["source_uri"] == old.calls[0][1]["source_uri"]
        # The time asked lies between the delete and the restore.
        assert body["known_as_of"] and "known_as_of" not in old.calls[0][1]


def _time_field(body: dict) -> str:
    return "known_as_of" if "known_as_of" in body else "as_of"


def _date_filter(op: str, body: dict) -> bool:
    """Whether a build with no search at another time reads the field as a date filter."""
    return _time_field(body) == "as_of" and op != "search.query"


def _names_the_field(op: str, body: dict) -> dict:
    """A build with no time-field refusal: it names a field it has no argument for."""
    return {"results": []} if _date_filter(op, body) else {"ignored_args": [_time_field(body)]}


def _refuses_the_field(op: str, body: dict) -> dict:
    if _date_filter(op, body):
        return {"results": []}
    raise AssertionError(f"{op}: 422 PAST_TIME_UNSUPPORTED")


# A search at another time, and one of today that carries a present-time block.
_PAST = {"results": [], "coverage": {"clock": "record", "complete": True}}
_PRESENT = {"results": [], "coverage": {"complete": True}}


def _drops_the_field(_op: str, _body: dict) -> dict:
    return {"results": []}


def _refuses_for_another_reason(op: str, _body: dict) -> dict:
    raise AssertionError(f"{op}: 422 BAD_CONFIG")


@pytest.mark.parametrize(
    ("old_answer", "failures"),
    [
        pytest.param(_names_the_field, 0, id="named-in-ignored-args"),
        pytest.param(_refuses_the_field, 0, id="refused-as-a-time-field"),
        pytest.param(lambda _op, _body: _PAST, 0, id="answers-as-N"),
        # Today's rows for `known_as_of` on the three ops and for `as_of` on
        # search.query, with nothing that says the time was not applied: the
        # present-time block `search.query` answers on every request says no time.
        pytest.param(_drops_the_field, 4, id="dropped-silently"),
        pytest.param(lambda _op, _body: _PRESENT, 4, id="present-time-block"),
        pytest.param(_refuses_for_another_reason, 6, id="refused-for-another-reason"),
    ],
)
def test_past_time_search_across_checks_what_each_build_answers(
    monkeypatch: pytest.MonkeyPatch, old_answer, failures: int
) -> None:
    """Fails when a base build that serves today's rows for a time field it has no
    argument for passes without naming the field, or when one that names it fails, or
    when N passes with a block that has no `clock`."""
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")

    class _Old:
        def call(self, _token: str, op: str, body: dict) -> dict:
            return dict(old_answer(op, body))

    new = _Build(_PAST)
    scenario = mixed_version.Scenario(_Old(), new, new, 0)  # type: ignore[arg-type]
    scenario.past_time_search_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert [(op, _time_field(body)) for op, body in new.calls] == [
        (op, field)
        for op in ("memory.search", "memory.ask", "search.query")
        for field in ("known_as_of", "as_of")
    ]
    present = _Build(_PRESENT)
    scenario = mixed_version.Scenario(_Old(), present, present, 0)  # type: ignore[arg-type]
    scenario.past_time_search_across()
    assert scenario.failures[0] == (
        "N answers memory.search with known_as_of with a past-time coverage block"
    )


@pytest.mark.parametrize(
    ("answers", "failures"),
    [
        pytest.param(
            {"N-1": {"results": [], "ignored_args": ["live_sources"]}, "N": "live"}, 0, id="older"
        ),
        pytest.param({"N-1": "live", "N": "live"}, 0, id="both-know-the-field"),
        pytest.param({"N-1": {"results": []}, "N": "live"}, 1, id="silent"),
        pytest.param({"N-1": None, "N": "live"}, 1, id="refused"),
        pytest.param({"N-1": "live", "N": {"live": {"sources": []}}}, 1, id="no-outcome"),
    ],
)
def test_each_build_answers_a_live_selection_or_names_it_in_ignored_args(
    answers: dict[str, object], failures: int
) -> None:
    """Fails when a build that drops the field silently, refuses the request or answers
    no outcome for the named source passes the gate."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(answers)  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    bodies = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        bodies.append((op, body))
        answer = answers[build]
        if answer is None:
            raise AssertionError(f"{build} {op}: 422")
        if answer == "live":
            outcome = {**body["live_sources"][0], "status": "unavailable", "hits": 0}  # type: ignore[index]
            return {"results": [], "live": {"results": [], "sources": [outcome]}}
        return dict(answer)  # type: ignore[call-overload]

    scenario.call = call  # type: ignore[method-assign]
    scenario.live_selection_across()
    assert len(scenario.failures) == failures
    assert {op for op, _ in bodies} == {"knowledge.search"}
    assert all(
        body["live_sources"] == [{"namespace": "mixed", "name": "absent"}] for _, body in bodies
    )


_SCORED = {"source_uri": "gate://order-recent", "source": "knowledge", "score": 0.4}
_UNSCORED = {"source_uri": "gate://order-recent", "source": "knowledge_recent", "score": 0}


@pytest.mark.parametrize(
    ("answers", "failures"),
    [
        pytest.param(
            {"N-1": {"results": [_SCORED], "ignored_args": ["order"]}, "N": "recent"},
            0,
            id="older",
        ),
        pytest.param({"N-1": "recent", "N": "recent"}, 0, id="both-know-the-field"),
        pytest.param({"N-1": {"results": [_SCORED]}, "N": "recent"}, 1, id="silent"),
        pytest.param({"N-1": None, "N": "recent"}, 1, id="refused"),
        pytest.param({"N-1": "recent", "N": {"results": []}}, 1, id="no-hit"),
        pytest.param(
            {"N-1": "recent", "N": {"results": [_UNSCORED, _UNSCORED]}}, 1, id="one-document-twice"
        ),
    ],
)
def test_each_build_orders_a_search_by_date_or_names_order_in_ignored_args(
    answers: dict[str, object], failures: int
) -> None:
    """Fails when a build that drops `order` silently, refuses the request, answers no
    unscored hit for the written document or answers it twice passes the gate."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(answers)  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    calls = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        calls.append((build, op, body))
        if op == "knowledge.add":
            return {"source_uri": body["source_uri"]}
        answer = answers[build]
        if answer is None:
            raise AssertionError(f"{build} {op}: 422")
        return {"results": [_UNSCORED]} if answer == "recent" else dict(answer)  # type: ignore[call-overload]

    scenario.call = call  # type: ignore[method-assign]
    scenario.search_by_date_across()
    assert len(scenario.failures) == failures
    assert [(build, op) for build, op, _ in calls] == [
        ("N", "knowledge.add"),
        ("N-1", "knowledge.search"),
        ("N", "knowledge.search"),
    ]
    assert calls[0][2]["source_uri"] == "gate://order-recent"
    assert all(
        (body["search_mode"], body["order"]) == ("lexical", "recent") for _, _, body in calls[1:]
    )


def test_a_document_n_does_not_answer_for_fails_the_gate_though_it_landed() -> None:
    """N does not answer `knowledge.add` in time and the document lands: fails when
    both builds serving it lets the gate pass."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(("N-1", "N"))  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        if op == "knowledge.add":
            raise AssertionError(f"{build} {op}: no answer in 60 s")
        return {"results": [_UNSCORED]}

    scenario.call = call  # type: ignore[method-assign]
    scenario.search_by_date_across()
    assert scenario.failures == ["N answers knowledge.add"]


_NEWER = {"source_uri": "gate://cursor-newer", "source": "knowledge_recent"}
_OLDER = {"source_uri": "gate://cursor-older", "source": "knowledge_recent"}


@pytest.mark.parametrize(
    ("answers", "failures"),
    [
        pytest.param(
            {"N-1": {"results": [_NEWER], "ignored_args": ["cursor"]}, "N": "next"}, 0, id="older"
        ),
        pytest.param({"N-1": "next", "N": "next"}, 0, id="both-know-the-field"),
        pytest.param({"N-1": {"results": [_NEWER]}, "N": "next"}, 1, id="first-page-again"),
        pytest.param({"N-1": None, "N": "next"}, 1, id="refused"),
        pytest.param({"N-1": "next", "N": {"results": [_OLDER, _NEWER]}}, 1, id="repeats"),
        pytest.param({"N-1": "next", "N": {"results": []}}, 1, id="skips"),
    ],
)
def test_each_build_continues_after_a_cursor_or_names_cursor_in_ignored_args(
    answers: dict[str, object], failures: int
) -> None:
    """Fails when a build that answers the first page again in silence, refuses the
    cursor, repeats the newer document or skips the older one passes the gate."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(answers)  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    calls = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        calls.append((build, op, body))
        if op == "knowledge.add":
            return {"source_uri": body["source_uri"]}
        if "cursor" not in body:
            return {"results": [_NEWER], "next_cursor": "position"}
        answer = answers[build]
        if answer is None:
            raise AssertionError(f"{build} {op}: 422")
        return {"results": [_OLDER]} if answer == "next" else dict(answer)  # type: ignore[call-overload]

    scenario.call = call  # type: ignore[method-assign]
    scenario.search_cursor_across()
    assert len(scenario.failures) == failures
    assert [(build, op) for build, op, _ in calls] == [
        ("N", "knowledge.add"),
        ("N", "knowledge.add"),
        ("N", "knowledge.search"),
        ("N-1", "knowledge.search"),
        ("N", "knowledge.search"),
    ]
    assert all(body["cursor"] == "position" for _, _, body in calls[3:])
    assert all((body["order"], body["top_k"]) == ("recent", 1) for _, _, body in calls[2:])


def test_a_build_that_answers_no_next_cursor_fails_the_gate() -> None:
    """N answers a page of one of two documents without a `next_cursor`: the gate fails
    there and sends no second page with a cursor nobody issued."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(("N-1", "N"))  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    calls = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        calls.append(op)
        return {"results": [_NEWER], "next_cursor": None}

    scenario.call = call  # type: ignore[method-assign]
    scenario.search_cursor_across()
    assert len(scenario.failures) == 1
    assert calls == ["knowledge.add", "knowledge.add", "knowledge.search"]


_LISTED_URI = "gate://listing-filters"
_LISTED = {
    "knowledge": {"results": [{"source_uri": _LISTED_URI, "matched_by": ["filter"]}]},
    "applied": [{"field": "order", "served": "recent", "reason": "no_query"}],
}
_NEEDS_A_WORD = (422, {"code": "ORDER_RECENT_NEEDS_A_WORD"})


@pytest.mark.parametrize(
    ("answers", "failures"),
    [
        pytest.param({"N-1": _NEEDS_A_WORD, "N": _LISTED}, 0, id="older"),
        pytest.param({"N-1": _LISTED, "N": _LISTED}, 0, id="both-list"),
        pytest.param(
            {"N-1": (422, {"code": "VALIDATION_FAILED"}), "N": _LISTED}, 1, id="refused-otherwise"
        ),
        pytest.param(
            {"N-1": {**_LISTED, "ignored_args": ["not_linked"]}, "N": _LISTED},
            1,
            id="filter-ignored",
        ),
        pytest.param({"N-1": _NEEDS_A_WORD, "N": _NEEDS_A_WORD}, 1, id="n-refuses"),
        pytest.param({"N-1": _NEEDS_A_WORD, "N": {**_LISTED, "applied": []}}, 1, id="no-order"),
        pytest.param(
            {
                "N-1": _NEEDS_A_WORD,
                "N": {
                    **_LISTED,
                    "knowledge": {
                        "results": [{"source_uri": _LISTED_URI, "matched_by": ["words"]}]
                    },
                },
            },
            1,
            id="ranked",
        ),
        pytest.param({"N-1": _NEEDS_A_WORD, "N": {**_LISTED, "knowledge": {}}}, 1, id="no-hit"),
    ],
)
def test_each_build_lists_an_empty_query_by_a_link_filter_or_refuses_it(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, object], failures: int
) -> None:
    """Fails when a build that refuses for another reason, lists with the filter named
    in `ignored_args`, ranks the document or names no order passes the gate, or when N
    passes without listing the document it wrote."""
    monkeypatch.setattr(mixed_version, "LINK_WAIT_S", 0.0)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(answers)  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    calls = []

    def answer(build: str, op: str, body: dict[str, object], **_: object) -> object:
        reply = answers[build]
        return reply if isinstance(reply, tuple) else (200, {})

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        calls.append((build, op, body))
        if op == "knowledge.add":
            return {"source_uri": body["source_uri"]}
        return dict(answers[build])  # type: ignore[call-overload]

    scenario.answer = answer  # type: ignore[method-assign]
    scenario.call = call  # type: ignore[method-assign]
    scenario.listing_filters_across()
    assert len(scenario.failures) == failures, scenario.failures
    (build, op, written), *searches = calls
    assert (build, op, written["source_uri"]) == ("N", "knowledge.add", _LISTED_URI)
    for _, op, body in searches:
        assert op == "search.query" and body["query"] == ""
        assert set(body) - {"org", "namespace", "sections", "top_k"} == {"query", "not_linked"}


@pytest.mark.parametrize(
    ("reads_refs", "answer", "failures"),
    [
        (True, "same", 0),
        (True, "reversed", 2),
        (True, "expired", 2),
        (True, "ignored", 2),
        (True, "empty", 2),
        (False, "expired", 0),
        (False, "same", 2),
        (False, "empty", 2),
        (False, "expired_with_hits", 2),
        (False, "ignored", 0),
    ],
)
def test_parked_document_pages_require_the_answer_for_the_base_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reads_refs: bool, answer: str, failures: int
) -> None:
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    if reads_refs:
        reader = tmp_path / "server/memory/app/loom_search/parked.py"
        reader.parent.mkdir(parents=True)
        reader.touch()
    chunks = [{"source_uri": "report", "chunk_idx": i} for i in range(8)]

    class Replica:
        tree = tmp_path

        def __init__(self, base: bool) -> None:
            self.base = base
            self.pages: list[str] = []

        def call(self, _token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
            if op == "knowledge.add":
                return {}
            if "reply_chars" in body:
                return {"cut": {"next": {"arguments": {"page": "handle"}}}}
            hits = chunks
            result: dict[str, Any] = {}
            if "page" in body:
                assert body["page"] == "handle"
                self.pages.append(op)
                hits = chunks[6:]
                if self.base:
                    if answer == "ignored":
                        result["ignored_args"] = ["page"]
                    if answer.startswith("expired"):
                        expired = {"abstain_code": "page_expired"}
                        result = expired if op == "knowledge.search" else {"memory": expired}
                    if answer in {"expired", "empty"}:
                        hits = []
                    if answer == "reversed":
                        hits = hits[::-1]
            if op == "knowledge.search":
                return {**result, "results": hits}
            return {**result, "knowledge": {"results": hits}}

    old, new = Replica(True), Replica(False)
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    memory_pages: list[str] = []
    monkeypatch.setattr(
        scenario, "memory_page_across", lambda _scope, token: memory_pages.append(token)
    )
    scenario.parked_pages_across()
    assert len(scenario.failures) == failures
    assert new.pages == ["knowledge.search", "search.query"]
    budgetless = not reads_refs and answer == "ignored"
    assert old.pages == (["knowledge.search"] if budgetless else new.pages)
    assert memory_pages == ([] if budgetless else ["token"])


class _Catalog:
    """A replica of N serving a catalogue of three pushed sets, one a page under any
    budget, each page's cursor the index of the next set; `knows_cursor` False answers
    the first page whatever the cursor. It keeps the cursors it was sent."""

    TAGS = ("gate:shelf-b", "gate:shelf-a", "gate:shelf-c")

    def __init__(self, *, knows_cursor: bool = True) -> None:
        self.knows_cursor = knows_cursor
        self.cursors: list[object] = []

    def call(self, _token: str, op: str, body: dict) -> dict:
        if op == "knowledge.add":
            return {}
        if "reply_chars" not in body:
            sets = [{"tag": t} for t in self.TAGS]
            return {"pushed_sets": sets, "coverage": {"legs": [{"state": "searched"}]}}
        self.cursors.append(body.get("cursor"))
        at = int(body.get("cursor") or 0) if self.knows_cursor else 0
        args = {"namespace": body["namespace"], "reply_chars": body["reply_chars"]}
        nxt = {"op": "knowledge.catalog", "arguments": {**args, "cursor": str(at + 1)}}
        return {
            "pushed_sets": [{"tag": self.TAGS[at]}],
            "next": nxt if at + 1 < len(self.TAGS) else None,
        }


@pytest.mark.parametrize(
    ("old_reply", "replica", "failures"),
    [
        pytest.param({"ignored_args": ["cursor"]}, _Catalog(), 0, id="cursor-ignored"),
        pytest.param({"pushed_sets": [{"tag": "gate:shelf-a"}]}, _Catalog(), 0, id="read-on"),
        pytest.param({"pushed_sets": []}, _Catalog(), 1, id="first-page-in-silence"),
        pytest.param(
            {"ignored_args": ["cursor"]}, _Catalog(knows_cursor=False), 1, id="replica-state"
        ),
    ],
)
def test_a_catalogue_chain_reads_on_across_replicas_of_n(
    old_reply: dict, replica: _Catalog, failures: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a replica of N that does not read the other's cursor, or a base build
    that answers the first page again in silence, passes the gate; the chain alternates
    N and N+1 and sends N-1 the first page's cursor."""
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    scenario = object.__new__(mixed_version.Scenario)
    old = _Build(old_reply)
    new = _Catalog()
    scenario.builds = {"N-1": old, "N": new}  # type: ignore[dict-item]
    scenario.new, scenario.next = new, replica  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    probes: list[tuple[str, dict, str | None]] = []

    def answer(build: str, op: str, body: dict, token: str | None = None) -> tuple[int, dict]:
        probes.append((build, body, token))
        return 422, {"min_reply_chars": 900}

    scenario.answer = answer  # type: ignore[method-assign]
    scenario.catalog_cursor_across()
    # The least budget is asked of N with the gate namespace's token, under one character.
    assert probes == [("N", {"org": "org", "namespace": "catalog-gate", "reply_chars": 1}, "token")]
    assert len(scenario.failures) == failures
    # N reads the first page, N+1 the second from N's cursor, N the third from N+1's.
    assert new.cursors[0] is None and replica.cursors[0] == "1" and len(new.cursors) == 2
    assert [op for op, _ in old.calls] == ["knowledge.catalog", "knowledge.catalog"]
    assert old.calls[1][1]["cursor"] == "1" and old.calls[1][1]["reply_chars"] == 916


def test_no_catalogue_chain_is_read_beside_a_base_build_without_the_catalogue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    scenario = object.__new__(mixed_version.Scenario)
    new = _Catalog()

    def missing(_token: str, op: str, body: dict) -> dict:
        raise AssertionError(f"N-1 {op}: 404 {{}}")

    scenario.builds = {"N-1": SimpleNamespace(call=missing), "N": new}  # type: ignore[dict-item]
    scenario.new, scenario.next = new, _Catalog()  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.catalog_cursor_across()
    assert scenario.failures == [] and new.cursors == []


_STORED = {"source_uri": "gate://stored-length", "source": "knowledge", "score": 0.4}


@pytest.mark.parametrize(
    ("answer", "failures"),
    [
        pytest.param({"results": [_STORED]}, 0, id="hit"),
        pytest.param({"results": []}, 1, id="no-hit"),
        pytest.param({"results": [_STORED, _SCORED]}, 1, id="another-document"),
        pytest.param(None, 1, id="refused"),
    ],
)
def test_n_ranks_a_lexical_search_over_a_document_the_older_build_added(
    answer: dict[str, object] | None, failures: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when N answering no lexical hit for the one document N-1 added, or refusing
    the search, passes the gate, or when the document is added by N or to the namespace
    the other checks write to."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(("N-1", "N"))  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    monkeypatch.setattr(mixed_version, "mint", lambda org, ns: f"token:{org}:{ns}")
    calls = []

    def call(build: str, op: str, body: dict[str, object], token: str) -> dict[str, object]:
        calls.append((build, op, body, token))
        if op == "knowledge.add":
            return {"source_uri": body["source_uri"]}
        if answer is None:
            raise AssertionError(f"{build} {op}: 422")
        return dict(answer)

    scenario.call = call  # type: ignore[method-assign]
    scenario.stored_length_across()
    assert len(scenario.failures) == failures
    assert [(build, op) for build, op, _, _ in calls] == [
        ("N-1", "knowledge.add"),
        ("N", "knowledge.search"),
    ]
    assert calls[0][2]["source_uri"] == "gate://stored-length"
    search = calls[1][2]
    assert (search["search_mode"], search["namespace_scope"]) == ("lexical", "this")
    assert "order" not in search  # ranked by BM25, which reads the corpus statistics
    assert {body["namespace"] for _, _, body, _ in calls} == {"mixed-stats"}
    assert {token for _, _, _, token in calls} == {"token:org:mixed-stats"}


# A request's records as a build writes them: each on one line that starts with the id,
# a handler's traceback escaped into its record, and uvicorn's own traceback under it.
_LOG = """\
[req=aaa] 2026-01-01 00:00:00,000 INFO    server.transport.http — op.ok memory.get ns=mixed
[req=bbb] 2026-01-01 00:00:01,000 WARNING server.memory.app.write — a write of bbb is slow
[req=ccc] 2026-01-01 00:00:01,500 INFO    server.transport.http — op.ok memory.get ns=mixed
[req=bbb] 2026-01-01 00:00:02,000 ERROR   server.transport.http — op.internal_error memory.set\
 ns=mixed request_id=bbb: the cause\\nTraceback (most recent call last):\\nValueError: the cause
ERROR:    Exception in ASGI application
Traceback (most recent call last):
  File "server/transport/http.py", line 1, in serve
RuntimeError: raised again
[req=ddd] 2026-01-01 00:00:03,000 INFO    server.transport.http — op.ok memory.get ns=mixed
2026-01-01 00:00:04,000 WARNING server.core.ch — ch query_all: reconnecting
"""


def _build(tmp_path) -> mixed_version.Server:
    (tmp_path / "base.log").write_text(_LOG)
    return mixed_version.Server("base", tmp_path, 0, tmp_path)


def test_a_request_s_log_runs_from_its_first_record_through_the_traceback_under_its_last(
    tmp_path,
) -> None:
    """Fails when the records before the request's first or after its last are printed
    with it, when it stops at the first record that names it, or when uvicorn's
    traceback under its last record, which carries no request id, is cut off."""
    said = _build(tmp_path).logged("bbb")
    assert said.startswith("[req=bbb]") and "a write of bbb is slow" in said
    assert "ValueError: the cause" in said and said.endswith("RuntimeError: raised again\n")
    assert "aaa" not in said and "ddd" not in said and "reconnecting" not in said


def test_a_request_s_log_is_cut_to_its_end(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mixed_version, "LOGGED_MAX", 27)
    assert _build(tmp_path).logged("bbb") == "RuntimeError: raised again\n"


def test_a_last_record_still_being_written_is_printed(tmp_path) -> None:
    """Fails when a record with no line break after it yet makes the log read empty."""
    build = _build(tmp_path)
    build.log.write_text(_LOG.split("ERROR:")[0].rstrip("\n"))
    said = build.logged("bbb")
    assert said.startswith("[req=bbb]") and said.endswith("ValueError: the cause")


def test_a_request_the_build_logged_nothing_for_gets_the_end_of_the_log(tmp_path) -> None:
    assert _build(tmp_path).logged("zzz").endswith("ch query_all: reconnecting\n")


@pytest.mark.parametrize(
    ("status", "logs"),
    [
        pytest.param(500, True, id="internal-error"),
        pytest.param(503, True, id="unavailable"),
        pytest.param(409, False, id="refusal"),
        pytest.param(None, True, id="no-answer"),
    ],
)
def test_a_call_that_fails_in_the_build_carries_what_the_build_logged(
    tmp_path, monkeypatch: pytest.MonkeyPatch, status: int | None, logs: bool
) -> None:
    """Fails when a 5xx answer or a timeout fails the call without the build's log for
    the request, when the request goes out with an id the server would replace, or
    when an ordinary refusal prints the log."""
    from types import SimpleNamespace

    from server.core.request_ids import request_id_from

    build = _build(tmp_path)
    sent: dict[str, str] = {}

    def post(_url: str, **kwargs: object) -> SimpleNamespace:
        sent.update(kwargs["headers"])  # type: ignore[call-overload]
        monkeypatch.setattr(build, "logged", lambda request_id: f"logged for {request_id}")
        if status is None:
            raise mixed_version.httpx.ReadTimeout("timed out")
        return SimpleNamespace(status_code=status, text="refused")

    monkeypatch.setattr(mixed_version.httpx, "post", post)
    with pytest.raises(AssertionError) as failure:
        build.call("token", "memory.set", {})
    assert request_id_from(sent["X-Request-Id"]) == sent["X-Request-Id"]
    assert (f"logged for {sent['X-Request-Id']}" in str(failure.value)) is logs
    assert str(failure.value).startswith("base memory.set: ")


def test_a_write_the_build_does_not_answer_fails_the_gate_though_it_landed() -> None:
    """N-1 answers neither `memory.set` in time and both writes land: fails when the
    links showing as expected lets the gate pass."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        raise AssertionError(f"{build} {op}: no answer in 60 s")

    scenario.call = call  # type: ignore[method-assign]
    scenario.links_in_projection = lambda pair, want: True  # type: ignore[method-assign]
    scenario.links_by_fact_maintained()
    assert scenario.failures == ["N-1 answers memory.set"] * 2


def test_the_gate_waits_for_every_build_to_stop_naming_the_column_it_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build keeps the probe column in its lists until its next schema poll, and sees
    a drop only in a later second than the add: fails when the gate drops the column at
    once, or goes on to the next write without waiting for the acknowledgements."""
    steps: list[str] = []

    def sql(_port: int, statement: str, *_a: object, **_k: object) -> str:
        steps.append(statement)
        return "kept"

    monkeypatch.setattr(mixed_version, "sql", sql)
    monkeypatch.setattr(mixed_version.time, "sleep", lambda s: steps.append(f"sleep {s:g}"))
    scenario = object.__new__(mixed_version.Scenario)
    scenario.org, scenario.ch_port, scenario.failures = "org", 0, []
    scenario.builds = {"N": None}  # type: ignore[dict-item]
    scenario.call = lambda *_a: {}  # type: ignore[method-assign]
    scenario.await_carry_acks = lambda: steps.append("acks")  # type: ignore[method-assign]
    scenario.unknown_column_survives({"N": "id"})
    assert scenario.failures == []
    drop = "ALTER TABLE loom.memory DROP COLUMN gate_probe"
    assert steps[-3:] == ["sleep 1", drop, "acks"], steps


_TABLE = "157_knowledge_schema_checks.sql"
_COLUMN = "158_query_history_sources_query_log.sql"
_REFUSED = {
    ("N", "knowledge.schema_checks.list"): (200, None),
    ("N", "knowledge.schema_checks.get"): (200, None),
    ("N-1", "knowledge.schema_checks.list"): (200, None),
    ("N", "knowledge.schema_checks.set"): (503, 30),
    ("N", "knowledge.schema_checks.run"): (503, 30),
    ("N-1", "knowledge.schema_checks.set"): (404, None),
    ("N", "knowledge.query_history.add"): (503, 30),
}


@pytest.mark.parametrize(
    ("carried", "answers", "asked", "failures"),
    [
        pytest.param((), {}, 6, 0, id="older"),
        pytest.param((_TABLE, _COLUMN), {}, 3, 0, id="base-carries-both"),
        pytest.param((_TABLE,), {}, 4, 0, id="base-carries-the-table"),
        pytest.param((), {("N", "knowledge.schema_checks.set"): (200, None)}, 6, 1, id="written"),
        pytest.param((), {("N", "knowledge.schema_checks.set"): (503, 1)}, 6, 1, id="busy"),
        pytest.param((), {("N", "knowledge.schema_checks.run"): (200, None)}, 6, 1, id="ran"),
        pytest.param((), {("N", "knowledge.schema_checks.run"): (422, None)}, 6, 1, id="run-read"),
        pytest.param(
            (_TABLE, _COLUMN),
            {("N", "knowledge.schema_checks.list"): (503, 30)},
            3,
            1,
            id="list-gated",
        ),
        pytest.param((), {("N", "knowledge.schema_checks.get"): (503, 30)}, 6, 1, id="get-gated"),
        pytest.param(
            (_TABLE, _COLUMN),
            {("N-1", "knowledge.schema_checks.list"): (404, None)},
            3,
            1,
            id="base-list-unserved",
        ),
        pytest.param(
            (), {("N-1", "knowledge.schema_checks.set"): (503, 30)}, 6, 1, id="base-knows-the-op"
        ),
        pytest.param(
            (), {("N", "knowledge.query_history.add"): (422, None)}, 6, 1, id="source-probed"
        ),
    ],
)
def test_n_refuses_schema_checks_while_a_base_build_without_the_migration_serves(
    tmp_path,
    carried: tuple[str, ...],
    answers: dict[tuple[str, str], tuple[int, int | None]],
    asked: int,
    failures: int,
) -> None:
    """Fails when N writes a check, runs one or registers a source for checks only
    beside a replica of N-1, when a refusal is not the 30-second one, when N does not
    serve the list or one check, when a base build that carries the table does not
    serve the list, or when a refusal is asked of a base build that carries the
    migration N waits for."""
    from types import SimpleNamespace

    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in ("156_instance_transfers.sql", *carried):
        (migrations / name).write_text("SELECT 1;\n")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    bodies: list[tuple[str, str, dict[str, object]]] = []

    def refusal(build: str, op: str, body: dict[str, object]) -> tuple[int, int | None]:
        bodies.append((build, op, body))
        return {**_REFUSED, **answers}[build, op]

    scenario.refusal = refusal  # type: ignore[method-assign]
    scenario.schema_checks_wait_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    assert len(bodies) == asked
    for _, op, body in bodies:
        assert body["org"] == "org" and body["namespace"] == "mixed"
        if op == "knowledge.query_history.add":
            assert body["query_log"] is False
        elif op == "knowledge.schema_checks.set":
            assert body["objects"] == []
        elif op in ("knowledge.schema_checks.run", "knowledge.schema_checks.get"):
            assert (body["target_kind"], body["target_key"]) == ("memory", "facts/N")
            assert "objects" not in body


_ARCHIVE_TABLE = "280_knowledge_source_archive_imports.sql"
_ROLLOUT = (503, {"code": "OVERLOADED", "retry_after_s": 30, "reason": "rollout_incomplete"})
_LIMITS = (422, {"code": "MODE_REQUIRED", "max_bytes": 2**30, "max_parts": 4})
_UNKNOWN: tuple[int, dict[str, object]] = (404, {})


@pytest.mark.parametrize(
    ("carried", "answers", "base", "failures"),
    [
        # Refused beside N-1, and once more until the fleet read drops N-1.
        pytest.param((), [_ROLLOUT, _ROLLOUT, _LIMITS], _UNKNOWN, 0, id="waits-for-the-fleet"),
        # A fleet N cannot read refuses on, so N never reopens after N-1 stops.
        pytest.param((), [_ROLLOUT], _UNKNOWN, 1, id="unread-fleet"),
        pytest.param((), [_LIMITS], _UNKNOWN, 1, id="served-beside-n-1"),
        pytest.param(
            (), [(503, {**_ROLLOUT[1], "retry_after_s": 60}), _LIMITS], _UNKNOWN, 1, id="retry"
        ),
        pytest.param(
            (), [(503, {**_ROLLOUT[1], "reason": "busy"}), _LIMITS], _UNKNOWN, 1, id="busy"
        ),
        pytest.param(
            (), [(503, {**_ROLLOUT[1], "code": "UNAVAILABLE"}), _LIMITS], _UNKNOWN, 1, id="code"
        ),
        pytest.param((), [_ROLLOUT, _LIMITS], _LIMITS, 1, id="base-serves-the-op"),
        pytest.param(
            (), [_ROLLOUT, (422, {"code": "VALIDATION_ERROR"})], _UNKNOWN, 1, id="another-code"
        ),
        pytest.param(
            (),
            [_ROLLOUT, (422, {"code": "MODE_REQUIRED", "max_bytes": 2**30})],
            _UNKNOWN,
            1,
            id="a-limit-missing",
        ),
        pytest.param(
            (), [_ROLLOUT, (422, {**_LIMITS[1], "max_parts": 0})], _UNKNOWN, 1, id="no-parts"
        ),
        pytest.param(
            (), [_ROLLOUT, (422, {**_LIMITS[1], "max_parts": "4"})], _UNKNOWN, 1, id="a-string"
        ),
        pytest.param(
            (), [_ROLLOUT, (422, {**_LIMITS[1], "max_parts": True})], _UNKNOWN, 1, id="a-bool"
        ),
        pytest.param((_ARCHIVE_TABLE,), [_LIMITS], _LIMITS, 0, id="base-carries-the-table"),
        pytest.param((_ARCHIVE_TABLE,), [_ROLLOUT], _LIMITS, 1, id="refused-beside-the-table"),
    ],
)
def test_n_writes_no_archive_import_job_until_every_process_runs_the_migration(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    answers: list[tuple[int, dict[str, object]]],
    base: tuple[int, dict[str, object]],
    failures: int,
) -> None:
    """Fails when N answers an archive import beside a replica of a base build without
    the job table, when its refusal is not 503 `OVERLOADED` `rollout_incomplete` with a
    30-second retry, when the base build serves the op, or when N's answer once every
    process runs the migration is not 422 `MODE_REQUIRED` with a positive integer for each
    limit: at once beside a base build that carries the table, otherwise within
    REOPEN_WAIT_S of the base build's stop. The base build starts again after, and the
    last answer of `answers` repeats."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    queued, steps = list(answers), []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        assert op == "knowledge.source.import_archive"
        assert body == {"org": "org", "namespace": "mixed", "name": "gate-chat", "dry_run": True}
        steps.append(build)
        if build == "N-1":
            return base
        return queued.pop(0) if len(queued) > 1 else queued[0]

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[dict-item]
        "N-1": SimpleNamespace(
            tree=tmp_path, stop=lambda: steps.append("stop"), start=lambda: steps.append("start")
        )
    }
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.archive_import_waits_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert steps == ["N"]
        return
    assert steps[:3] == ["N", "N-1", "stop"] and steps[-1] == "start"
    assert clock.t <= mixed_version.REOPEN_WAIT_S + 2


_SCOPE_GATE = "334_recording_scope_gate.sql"
_KEY_REFUSED = (422, {"code": "CREDENTIAL_REFUSED"})


@pytest.mark.parametrize(
    ("carried", "answers", "failures"),
    [
        # Refused beside N-1, and once more until the fleet read drops N-1.
        pytest.param((), [_ROLLOUT, _ROLLOUT, _KEY_REFUSED], 0, id="waits-for-the-fleet"),
        pytest.param((), [_ROLLOUT], 1, id="refused-once-n-1-stops"),
        pytest.param((), [_KEY_REFUSED], 1, id="taken-beside-n-1"),
        pytest.param(
            (), [(503, {**_ROLLOUT[1], "reason": "busy"}), _KEY_REFUSED], 1, id="another-reason"
        ),
        pytest.param((), [_ROLLOUT, (422, {"code": "BAD_CONFIG"})], 1, id="refused-before-probe"),
        pytest.param((_SCOPE_GATE,), [_ROLLOUT], 0, id="base-carries-the-migration"),
    ],
)
def test_n_adds_no_recording_source_by_scope_until_every_process_runs_the_migration(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    answers: list[tuple[int, dict[str, object]]],
    failures: int,
) -> None:
    """Fails when N takes a recording add that reads people beside a replica of a base
    build without the scope's marker migration, when its refusal is not 503 `OVERLOADED`
    `rollout_incomplete` with a 30-second retry, or when the add does not reach the probe,
    which refuses its placeholder credential, within REOPEN_WAIT_S of the base build's
    stop. The base build starts again after, nothing is asked beside a base build that
    carries the migration, and the last answer of `answers` repeats."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    queued, steps = list(answers), []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        assert (build, op) == ("N", "knowledge.source.add")
        config = body["config"]
        assert isinstance(config, dict) and config["scope"] == "users"
        assert config["participants_notified"] is True and body["credential"] == "{}"
        steps.append(build)
        return queued.pop(0) if len(queued) > 1 else queued[0]

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[dict-item]
        "N-1": SimpleNamespace(
            tree=tmp_path, stop=lambda: steps.append("stop"), start=lambda: steps.append("start")
        )
    }
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.recording_scope_waits_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert steps == []
        return
    assert steps[:2] == ["N", "stop"] and steps[-1] == "start"
    assert clock.t <= mixed_version.REOPEN_WAIT_S + 2


# A base build's archive import models: a job that answers a preview hash, and an input
# that takes a confirm.
_ARCHIVE_JOB = 'class Job(BaseModel):\n    preview_sha256: str = Field("")\n'
_ARCHIVE_CONFIRMS = _ARCHIVE_JOB + 'class Input(BaseModel):\n    confirm: str = Field("")\n'
_CONFIRM_REFUSED = (
    422,
    {"code": "UNKNOWN_ARGUMENT", "ignored_args": ["confirm", "preview_sha256"]},
)


@pytest.mark.parametrize(
    ("models", "base", "asked", "failures"),
    [
        pytest.param(_ARCHIVE_JOB, _CONFIRM_REFUSED, True, 0, id="refused-by-a-build-without-it"),
        pytest.param(_ARCHIVE_JOB, (409, {"code": "PRECONDITION_FAILED"}), True, 1, id="served"),
        pytest.param(
            _ARCHIVE_JOB,
            (422, {"code": "UNKNOWN_ARGUMENT", "ignored_args": []}),
            True,
            1,
            id="unnamed",
        ),
        pytest.param(_ARCHIVE_CONFIRMS, _CONFIRM_REFUSED, False, 0, id="base-confirms"),
        pytest.param(None, _CONFIRM_REFUSED, False, 0, id="base-without-the-op"),
    ],
)
def test_a_confirm_reaching_a_base_build_without_it_starts_nothing(
    tmp_path,
    models: str | None,
    base: tuple[int, dict[str, object]],
    asked: bool,
    failures: int,
) -> None:
    """Fails when the check is skipped beside a base build whose job answers a preview hash
    but whose input takes no confirm, when it runs beside one that takes a confirm, or
    when such a base build's answer to a confirm is anything but 422 `UNKNOWN_ARGUMENT`
    naming preview_sha256."""
    if models is not None:
        path = tmp_path / "server" / "knowledge" / "api" / "models_archive_import.py"
        path.parent.mkdir(parents=True)
        path.write_text(models)
    sent: list[dict[str, object]] = []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        assert (build, op) == ("N-1", "knowledge.source.import_archive")
        sent.append(body)
        return base

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path)}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.archive_confirm_waits_for_its_fields()

    assert len(scenario.failures) == failures, scenario.failures
    assert bool(sent) == asked
    if sent:
        assert sent[0]["confirm"] == "gate-chat" and sent[0]["preview_sha256"] == "0" * 64


_FEEDBACK_TABLE = "442_answer_feedback.sql"
_MISSING = (404, {"code": "RESOURCE_NOT_FOUND"})
# What a base build without the op answers it with.
_NOT_SERVED: tuple[int, dict[str, object]] = (404, {})
# How N refuses an ask whose asker holds no grant on the home namespace: the answer's
# token is delegated from the asker's and carries the namespace on the asker's grant.
_NO_READ = '403 {"detail":{"code":"AUTH_INSUFFICIENT","reason":"no_read"}}'


def _fake_mint(
    _org: str,
    _ns: str,
    role: str = "admin",
    subject: str = "sa:mixed-version",
    person: bool = False,
    **_kw: object,
) -> str:
    """A token that names its subject, role and kind, in place of a signed one."""
    return f"{subject}|{role}|{'person' if person else 'service'}"


@pytest.mark.parametrize(
    ("carried", "fault", "failures"),
    [
        pytest.param((), "", 0, id="waits-for-the-fleet"),
        # The unrecorded answer is recorded, and so takes a label once N-1 stops.
        pytest.param((), "records-beside-n-1", 2, id="records-beside-n-1"),
        pytest.param((), "serves-the-label", 1, id="serves-a-label-beside-n-1"),
        pytest.param((), "never-records", 1, id="never-records"),
        pytest.param((), "refuses-the-label", 1, id="refuses-the-askers-label"),
        pytest.param((), "refuses-the-grant", 1, id="refuses-the-askers-grant"),
        pytest.param((_FEEDBACK_TABLE,), "", 0, id="base-carries-the-table"),
        pytest.param((_FEEDBACK_TABLE,), "never-records", 1, id="unrecorded-beside-the-table"),
    ],
)
def test_n_records_no_answer_and_takes_no_label_until_every_process_runs_the_migration(
    tmp_path, monkeypatch: pytest.MonkeyPatch, carried: tuple[str, ...], fault: str, failures: int
) -> None:
    """Fails when N records an answer or serves a label beside a replica of a base build
    without the table, or when, within REOPEN_WAIT_S of the base build's stop, N records no
    answer, refuses its asker's label or takes a label on the run it left unrecorded.
    Beside a base build that carries the table, N records at once and the base build is
    never stopped. N's record gate counts the base build, restarted when it began serving,
    only from N's next beat, so an answer asked before then would be recorded. N refuses
    an ask, 403 `no_read`, from an asker who holds no grant on the gate's namespace, such
    as the gate's own token: the case asks and labels as a person it granted viewer there,
    and a refused grant is a failure with nothing asked."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", _fake_mint)
    beat = 10.0
    steps: list[str] = []
    recorded: set[str] = set()
    # Each subject's grant on the gate's namespace, and the tokens that asked and labelled.
    granted: dict[str, str] = {}
    askers: set[str] = set()
    labellers: set[str] = set()
    fleet = SimpleNamespace(stopped_at=None)
    scenario = object.__new__(mixed_version.Scenario)

    def below() -> bool:
        """Whether N's fleet in memory holds the base build without the table."""
        if carried:
            return False
        if fleet.stopped_at is None:
            return clock.t >= beat
        return clock.t < fleet.stopped_at + beat

    def call(
        build: str, op: str, body: dict[str, object], token: str | None = None
    ) -> dict[str, object]:
        assert build == "N"
        assert (body["org"], body["namespace"]) == ("org", "mixed")
        caller = token or scenario.token
        if op == "grants.create":
            # N writes a grant for an admin of the namespace only.
            if fault == "refuses-the-grant" or caller.split("|")[1] != "admin":
                raise AssertionError(f"N {op}: 403 {{}}")
            steps.append("grant")
            granted[str(body["subject"])] = str(body["role"])
            return dict(body)
        assert op == "assistant.ask"
        subject = caller.split("|")[0]
        if subject not in granted:
            raise AssertionError(f"N {op}: {_NO_READ}")
        steps.append("ask")
        run_id = f"assistant-{len(steps):032x}"
        askers.add(caller)
        kept = fault != "never-records" and (fault == "records-beside-n-1" or not below())
        if kept:
            recorded.add(run_id)
        return {
            "run_id": run_id,
            "completion": {"feedback_recorded": kept, "feedback_note_chars": 2000 * kept},
        }

    def answer(
        build: str, op: str, body: dict[str, object], token: str | None = None
    ) -> tuple[int, dict[str, object]]:
        assert op == "assistant.feedback.submit"
        assert (body["org"], body["label"]) == ("org", "wrong")
        steps.append(f"label {build}")
        labellers.add(token or scenario.token)
        if build == "N-1":
            return _NOT_SERVED
        # The label's gate reads the fleet from the store, which drops a stopped process.
        if not carried and fleet.stopped_at is None and fault != "serves-the-label":
            return _ROLLOUT
        if body["run_id"] not in recorded:
            return _MISSING
        return (403, {"code": "AUTH_INSUFFICIENT"}) if fault == "refuses-the-label" else (200, {})

    def stop() -> None:
        steps.append("stop")
        fleet.stopped_at = clock.t

    base = SimpleNamespace(
        tree=tmp_path, serving_since=0.0, stop=stop, start=lambda: steps.append("start")
    )
    scenario.builds = {"N-1": base}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.token = mixed_version.mint("org", "mixed")
    scenario.call = call  # type: ignore[method-assign,assignment]
    scenario.answer = answer  # type: ignore[method-assign,assignment]
    scenario.answer_feedback_waits_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if fault == "refuses-the-grant":
        assert steps == []
        assert scenario.failures == [
            "N grants gate-labeller@example.com a read of the gate's namespace"
        ]
        return
    # Every ask and every label comes from the one granted viewer.
    (asker,) = askers
    assert granted == {asker.split("|")[0]: "viewer"} and asker.endswith("|viewer|person")
    assert labellers == {asker}
    if carried:
        assert "stop" not in steps
        return
    assert steps[:5] == ["grant", "label N", "label N-1", "ask", "stop"] and steps[-1] == "start"
    assert clock.t <= mixed_version.BEAT_READ_S + mixed_version.REOPEN_WAIT_S + 2


_PEOPLE_GATE = "445_person_decision_versions_gate.sql"
_OWNED = {"owner": "Ana Ruiz", "owner_basis": "asserted"}
_IGNORED = {"memory_key": "k0", "ignored_args": ["owner"]}
_KEPT = {"seed_decision": {"realized_outcome": "shipped", **_OWNED}}


@pytest.mark.parametrize(
    ("carried", "known", "old", "refused", "stored", "seed", "failures"),
    [
        pytest.param(False, False, _IGNORED, _ROLLOUT, {}, {}, 0, id="refused-beside-n-1"),
        pytest.param(False, False, _IGNORED, (200, {}), {}, {}, 1, id="served-beside-n-1"),
        pytest.param(
            False, False, _IGNORED, (503, {**_ROLLOUT[1], "reason": "busy"}), {}, {}, 1, id="busy"
        ),
        pytest.param(
            False,
            False,
            {"memory_key": "k0", "people": {"owner": "Ana Ruiz"}},
            _ROLLOUT,
            {},
            {},
            1,
            id="n-1-stores-the-owner",
        ),
        pytest.param(
            False,
            False,
            AssertionError("decision.record: 422"),
            _ROLLOUT,
            {},
            {},
            1,
            id="n-1-refuses-the-owner",
        ),
        pytest.param(True, False, _IGNORED, _ROLLOUT, _OWNED, _KEPT, 0, id="base-carries-the-gate"),
        pytest.param(True, True, {}, _ROLLOUT, _OWNED, _KEPT, 0, id="base-knows-the-fields"),
        pytest.param(
            True,
            False,
            _IGNORED,
            _ROLLOUT,
            {**_OWNED, "owner_basis": "reviewed"},
            _KEPT,
            1,
            id="another-basis",
        ),
        pytest.param(
            True,
            False,
            _IGNORED,
            _ROLLOUT,
            _OWNED,
            {"seed_decision": {"realized_outcome": "shipped"}},
            1,
            id="outcome-drops-the-owner",
        ),
    ],
)
def test_n_stores_an_owner_only_beside_a_base_build_that_judges_it_in_an_erasure(
    tmp_path,
    carried: bool,
    known: bool,
    old: dict[str, object] | AssertionError,
    refused: tuple[int, dict[str, object]],
    stored: dict[str, object],
    seed: dict[str, object],
    failures: int,
) -> None:
    """Fails when a base build without the people fields stores an owner or does not name
    it in `ignored_args`, when N answers an owner beside a base build without the person
    erasure's decision migration other than 503 `OVERLOADED` `rollout_incomplete` with a
    30-second retry, or, beside one that carries it, when N does not store the owner
    `asserted` or the base build's outcome of N's record drops it. A base build that has
    the people fields is not asked to ignore an owner."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "298_decision_lineage.sql").write_text("SELECT 1;\n")
    if carried:
        (migrations / _PEOPLE_GATE).write_text("SELECT 1;\n")
    if known:
        models = tmp_path / "server" / "memory" / "api" / "models_decision.py"
        models.parent.mkdir(parents=True)
        models.write_text("class EvidenceRef:\n    pass\n")
    sent: list[tuple[str, str, dict[str, object]]] = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        sent.append((build, op, body))
        assert (body["org"], body["namespace"]) == ("org", "mixed")
        if (build, op) == ("N-1", "decision.record"):
            if isinstance(old, AssertionError):
                raise old
            return old
        if op == "decision.record":
            return {"memory_key": "k1", "people": stored if "owner" in body else {}}
        if op == "memory.chain":
            assert (body["memory_key"], body["direction"]) == ("k1", "why")
            return seed
        assert (build, op, body["memory_key"]) == ("N-1", "decision.outcome", "k1")
        return {"updated": True}

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        assert (build, op, body["owner"]) == ("N", "decision.record", "Ana Ruiz")
        return refused

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.call = call  # type: ignore[method-assign]
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.decision_people_across()
    assert len(scenario.failures) == failures, scenario.failures
    asked = [(build, op) for build, op, _ in sent]
    assert (("N-1", "decision.record") in asked) is not known
    if carried:
        assert asked[-3:] == [
            ("N", "decision.record"),
            ("N-1", "decision.outcome"),
            ("N", "memory.chain"),
        ]
    else:
        assert asked[-1] == ("N", "decision.record") and "owner" not in sent[-1][2]


@pytest.mark.parametrize(
    ("known", "old_serves", "old_status", "failures"),
    [
        pytest.param(False, False, 422, 0, id="older-build"),
        pytest.param(False, True, 422, 1, id="older-build-serves-the-reference"),
        pytest.param(False, False, 200, 1, id="older-build-takes-evidence"),
        pytest.param(True, True, 200, 0, id="base-knows-the-kind"),
        pytest.param(True, False, 200, 1, id="base-knows-the-kind-and-drops-it"),
    ],
)
def test_a_report_citing_a_check_result_is_read_as_each_build_knows_the_kind(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    known: bool,
    old_serves: bool,
    old_status: int,
    failures: int,
) -> None:
    """Fails when a base build without the reference kind serves the reference or takes
    more evidence on the report, when a base build with the kind does not serve it, when
    N does not serve what it stored, or when the result row is written for another
    target than the report's."""
    from types import SimpleNamespace

    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "137_knowledge_reports.sql").write_text("SELECT 1;\n")
    rules = tmp_path / "server" / "knowledge" / "domain" / "reports.py"
    rules.parent.mkdir(parents=True)
    kinds = '("gap", "reflection", "run", "schema_check")' if known else '("gap", "run")'
    rules.write_text(f"EVIDENCE_PREFIXES = {kinds}\n")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    stored: list[str] = []
    written: list[dict[str, str]] = []
    sent: dict[str, dict[str, object]] = {}

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        sent[op] = body
        if op == "knowledge.reports.submit":
            stored.extend(body["evidence"])  # type: ignore[arg-type]
            return {"report_id": "rep"}
        if op == "knowledge.reports.get":
            kept = stored if build == "N" or old_serves else stored[1:]
            return {"found": True, "report": {"evidence": list(kept)}}
        return {"run_id": "r1"}

    def refusal(build: str, op: str, body: dict[str, object]) -> tuple[int, None]:
        assert (op, body["report_id"]) == ("knowledge.reports.evidence", "rep")
        if build == "N":
            stored.extend(body["evidence"])  # type: ignore[arg-type]
        return (200 if build == "N" else old_status), None

    scenario.call = call  # type: ignore[method-assign]
    scenario.refusal = refusal  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", lambda _port, _query, params: written.append(params))
    scenario.check_evidence_across()
    assert len(scenario.failures) == failures, scenario.failures
    [row] = written
    report = sent["knowledge.reports.submit"]
    assert report["evidence"] == [f"schema_check:{row['id']}"]
    assert (row["org"], row["ns"], row["agent"], row["key"]) == (
        "org",
        "mixed",
        report["agent"],
        report["target_key"],
    )
    assert sent["memory.set"]["memory_key"] == row["key"]
    assert stored == report["evidence"] if known else stored[1:] == ["run:r1"]


def test_no_report_is_filed_beside_a_base_build_without_the_report_table(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N files no report while a replica without the table serves: fails when the case
    calls a build or writes the result row."""
    from types import SimpleNamespace

    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "135_knowledge_suite_drafts.sql").write_text("SELECT 1;\n")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    written: list[dict[str, str]] = []
    sent: dict[str, dict[str, object]] = {}

    def call(_build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        sent[op] = body
        return {}

    scenario.call = call  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", lambda _port, _query, params: written.append(params))
    scenario.check_evidence_across()
    assert sent == {}
    assert written == []
    assert scenario.failures == []


@pytest.mark.parametrize(
    ("status", "answer", "detail", "read"),
    [
        pytest.param(503, {"detail": _ROLLOUT[1]}, _ROLLOUT[1], (503, 30), id="refused"),
        pytest.param(200, {"changed": False, "item": None}, {}, (200, None), id="written"),
        pytest.param(404, {"detail": "unknown operation"}, {}, (404, None), id="unknown-op"),
        # A body that is not JSON, such as a proxy's error page.
        pytest.param(502, None, {}, (502, None), id="not-json"),
    ],
)
def test_a_refusal_reads_the_status_and_the_retry_of_any_answer(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    answer: dict[str, object] | None,
    detail: dict[str, object],
    read: tuple[int, int | None],
) -> None:
    """Fails when an answer that is no refusal, such as the output of a write N served,
    raises out of the gate where the check would record its failure, or when `answer`
    returns other than the refusal's whole detail, and an empty one for any other body."""
    sent: dict[str, object] = {}

    def body() -> dict[str, object]:
        if answer is None:
            raise ValueError("not JSON")
        return answer

    def post(url: str, **kwargs: object) -> SimpleNamespace:
        sent.update(kwargs, url=url)
        return SimpleNamespace(status_code=status, json=body)

    monkeypatch.setattr(mixed_version.httpx, "post", post)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N": SimpleNamespace(url="http://n")}  # type: ignore[dict-item]
    scenario.token = "token"
    assert scenario.answer("N", "knowledge.schema_checks.set", {"objects": []}) == (status, detail)
    assert scenario.refusal("N", "knowledge.schema_checks.set", {"objects": []}) == read
    assert sent["url"] == "http://n/v1/knowledge.schema_checks.set"
    assert sent["json"] == {"objects": []}
    assert sent["headers"] == {"Authorization": "Bearer token"}


@pytest.mark.parametrize(
    ("case", "gate", "default"),
    [
        pytest.param(
            "document_bound_waits_for_the_fleet",
            "281_source_max_documents_gate.sql",
            500_000,
            id="document-bound",
        ),
        pytest.param(
            "required_receipts_wait_for_the_fleet",
            "340_receipt_commit_gate.sql",
            "off",
            id="required-receipts",
        ),
    ],
)
@pytest.mark.parametrize(
    ("carried", "saves", "failures"),
    [
        # Refused beside N-1, and once more until N-1's stop row lands.
        pytest.param(False, [409, 409, 200], 0, id="waits-for-the-fleet"),
        pytest.param(False, [200], 2, id="stored-beside-n-1"),
        pytest.param(False, [409], 1, id="refused-once-n-1-stops"),
        pytest.param(True, [409], 0, id="base-carries-the-gate"),
    ],
)
def test_n_stores_a_fleet_gated_setting_once_n_1_stops(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    gate: str,
    default: object,
    carried: bool,
    saves: list[int],
    failures: int,
) -> None:
    """Fails when N stores a document bound above 200,000, or required read receipts,
    beside a replica of N-1, or stores none within REOPEN_WAIT_S of N-1's stop. The
    override is cleared before N-1 starts again, and nothing is asked beside a base build
    that carries the gate migration. The last answer of `saves` repeats."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    if carried:
        (migrations / gate).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "operator")
    answers, steps = list(saves), []
    row: dict[str, object] = {"source": "default", "value": default}

    def setting_saved(_operator: str, _name: str, value: object) -> tuple[int, str]:
        status = answers.pop(0) if len(answers) > 1 else answers[0]
        if status == 200:
            row.update(source="override", value=value)
        steps.append(f"save {status}")
        return status, "fleet_not_ready" if status == 409 else ""

    def call(_build: str, op: str, body: dict[str, object], _token: str) -> dict[str, object]:
        if op == "admin/settings.set":
            steps.append("clear" if body.get("clear") else "set")
            return {"ok": True}
        return {"settings": [{"name": body["prefix"], **row}]}

    base = SimpleNamespace(
        tree=tmp_path, stop=lambda: steps.append("stop"), start=lambda: steps.append("start")
    )
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": base}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.setting_saved = setting_saved  # type: ignore[method-assign]
    scenario.call = call  # type: ignore[method-assign]
    getattr(scenario, case)()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert steps == []
        return
    assert steps[:2] == [f"save {saves[0]}", "stop"]
    assert steps[-2:] == ["clear", "start"]
    assert clock.t <= mixed_version.REOPEN_WAIT_S + 2


class _ProvenanceBuilds:
    """N and N-1 over one document and one memory: N stores its writer's kind and the
    declared class once `open_after` of its writes past N-1's stop have run (all of them
    when `early`), N-1 stores neither. `steps` lists the stops, starts and writes."""

    def __init__(self, *, open_after: int, early: bool = False) -> None:
        self.open_after, self.early = open_after, early
        self.stopped = False
        self.past_stop: list[str] = []  # the texts N wrote after N-1's stop
        self.doc: dict[str, str] = {}
        self.memory: dict[str, str] = {}
        self.steps: list[str] = []

    def stop(self) -> None:
        self.stopped = True
        self.steps.append("stop")

    def start(self) -> None:
        self.stopped = False
        self.steps.append("start")

    def call(self, build: str, op: str, body: dict[str, object], _token: str) -> dict[str, object]:
        if op in ("knowledge.upsert", "memory.set"):
            self.steps.append(f"{build} {op}")
            if build == "N" and self.stopped and op == "knowledge.upsert":
                self.past_stop.append(str(body["content"]))
            past = self.early or (self.stopped and len(self.past_stop) >= self.open_after)
            stamped = build == "N" and past
            row = {
                "text": str(body.get("content") or body.get("value")),
                "kind": "agent" if stamped else "",
                "class": str(body["evidence_class"]) if stamped else "",
            }
            (self.doc if op == "knowledge.upsert" else self.memory).update(row)
            return {}
        if op == "knowledge.get":
            got = {"content": self.doc["text"]}
            if build == "N":
                got.update(author_kind=self.doc["kind"], evidence_class=self.doc["class"])
            return got
        memory = {"value": self.memory["text"]}
        if build == "N":
            memory["evidence_class"] = self.memory["class"]
        return {"memory": memory}


@pytest.mark.parametrize(
    ("carried", "open_after", "early", "failures"),
    [
        # The first write after N-1's stop is still refused a kind; the third stores it.
        pytest.param((), 3, False, 0, id="waits-for-the-fleet"),
        pytest.param((), 1, True, 1, id="stored-beside-n-1"),
        pytest.param((), 10_000, False, 1, id="never-stored-once-n-1-stops"),
        pytest.param(("331_provenance_columns.sql",), 1, False, 0, id="base-carries-it"),
    ],
)
def test_n_stores_provenance_only_once_n_1_stops(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    open_after: int,
    early: bool,
    failures: int,
) -> None:
    """Fails when N stores an author kind or an evidence class beside N-1, or stores
    neither within the wait after N-1's stop. Every write past the stop carries new
    text, N-1 starts again before the last read, and nothing is asked beside a base build
    that carries the migration."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "token")
    builds = _ProvenanceBuilds(open_after=open_after, early=early)
    base = SimpleNamespace(tree=tmp_path, stop=builds.stop, start=builds.start)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": base}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.call = builds.call  # type: ignore[method-assign]
    scenario.provenance_waits_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert builds.steps == []
        return
    assert builds.steps[:5] == [
        "N knowledge.upsert",
        "N memory.set",
        "N-1 knowledge.upsert",
        "N-1 memory.set",
        "stop",
    ]
    assert builds.steps[-1] == "start"
    assert len(set(builds.past_stop)) == len(builds.past_stop)
    if not failures:
        assert len(builds.past_stop) == open_after
    assert clock.t <= mixed_version.REOPEN_WAIT_S + mixed_version.FLEET_CACHE_S + 2


class _SeedLayerBuilds:
    """N and N-1 over one namespace's vocabulary: N refuses a seed relation's first row
    503 `rollout_incomplete` until its `open_after`-th call past N-1's stop (from the first
    call when `early`), then stores `follows` for a register and `unused` for Stop using,
    or `accepted` for both when `accepts`; N-1 lists the rows N stored beside an own term.
    `steps` lists the stops, starts and N's calls."""

    def __init__(self, *, open_after: int, early: bool = False, accepts: bool = False) -> None:
        self.open_after, self.early, self.accepts = open_after, early, accepts
        self.stopped = False
        self.past_stop = 0
        self.rows: dict[str, str] = {}
        self.steps: list[str] = []

    def stop(self) -> None:
        self.stopped = True
        self.steps.append("stop")

    def start(self) -> None:
        self.stopped = False
        self.steps.append("start")

    def answer(self, build: str, op: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        assert build == "N"
        self.steps.append(op)
        self.past_stop += self.stopped
        if not (self.early or (self.stopped and self.past_stop >= self.open_after)):
            return _ROLLOUT
        stored = "follows" if op == "namespace.register_ontology" else "unused"
        self.rows[str(body["name"])] = "accepted" if self.accepts else stored
        return 200, {}

    def call(self, build: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        assert (build, op) == ("N-1", "namespace.list_ontology")
        assert (body["origin"], body["status"]) == ("namespace", None)
        rows = [{"name": name, "status": status} for name, status in self.rows.items()]
        return {"entries": [*rows, {"name": "closes", "status": "accepted"}]}


@pytest.mark.parametrize(
    ("carried", "world", "failures"),
    [
        # Refused beside N-1, and twice more until the fleet read drops N-1.
        pytest.param(False, {"open_after": 3}, 0, id="waits-for-the-fleet"),
        # Two refusals missing, and rows stored beside N-1.
        pytest.param(False, {"open_after": 1, "early": True}, 3, id="beside-n-1"),
        # Neither call served within the wait, and no row for N-1 to serve.
        pytest.param(False, {"open_after": 10_000}, 3, id="never-reopens"),
        pytest.param(False, {"open_after": 1, "accepts": True}, 1, id="accepted"),
        pytest.param(True, {"open_after": 1}, 0, id="base-carries-it"),
    ],
)
def test_n_stores_a_seed_relations_row_only_once_n_1_stops(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: bool,
    world: dict[str, Any],
    failures: int,
) -> None:
    """Fails when N stores a seed relation's row beside a replica of N-1, stores none
    within REOPEN_WAIT_S of N-1's stop, or stores a status N-1 reads as accepted. N-1
    starts again before its read, and nothing is asked beside a base build that carries
    the layer gate migration."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    if carried:
        (migrations / "398_ontology_layer_gate.sql").write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    builds = _SeedLayerBuilds(**world)
    scenario = object.__new__(mixed_version.Scenario)
    base = SimpleNamespace(tree=tmp_path, stop=builds.stop, start=builds.start)
    scenario.builds = {"N-1": base}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.answer = builds.answer  # type: ignore[method-assign,assignment]
    scenario.call = builds.call  # type: ignore[method-assign,assignment]
    scenario.seed_layers_wait_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert builds.steps == []
        return
    refused = ["namespace.register_ontology", "namespace.set_inherited_ontology", "stop"]
    assert (builds.steps[:3], builds.steps[-1]) == (refused, "start")
    assert clock.t <= mixed_version.REOPEN_WAIT_S + 2


class _WithdrawalBuilds:
    """N and N-1 as the withdrawal case meets them, over one key's head and the texts
    refused. N-1 answers a `memory.delete_version` that carries `withdraw_version` with
    `base`: 422, or 200 as a build that serves the key as a refusing delete. N refuses it
    while N-1 serves unless `early`, and serves it from its `open_after`-th call past
    N-1's stop, recording a refusal when `refusing`, as a build that drops the choice
    would."""

    def __init__(
        self, *, base: int = 422, open_after: int = 3, early: bool = False, refusing: bool = False
    ) -> None:
        self.base, self.open_after, self.early, self.refusing = base, open_after, early, refusing
        self.head: dict[str, Any] | None = None
        self.refused: set[str] = set()
        self.version, self.past_stop, self.serving = 0, 0, True
        self.steps: list[str] = []

    def stop(self) -> None:
        self.steps.append("stop")
        self.serving = False

    def start(self) -> None:
        self.steps.append("start")
        self.serving = True

    def _remove(self, body: dict[str, Any], *, refuse: bool) -> tuple[int, dict[str, Any]]:
        if self.head is not None and self.head["version"] == body["version"]:
            if refuse:
                self.refused.add(self.head["value"])
            self.head = None
        return 200, {}

    def _delete(self, build: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        assert body["withdraw_version"] is True and body["agent"] == "gate"
        if build == "N-1":
            if self.base == 422:
                return 422, {"code": "UNKNOWN_ARGUMENT"}
            return self._remove(body, refuse=True)
        if self.serving and not self.early:
            return _ROLLOUT
        if not self.serving:
            self.past_stop += 1
            if self.past_stop < self.open_after:
                return _ROLLOUT
        return self._remove(body, refuse=self.refusing)

    def answer(self, build: str, op: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.steps.append(f"{build} {op}")
        if op == "memory.delete_version":
            return self._delete(build, body)
        assert (build, op) == ("N", "memory.set")
        if body["value"] in self.refused:
            return 422, {"code": "VALIDATION_FAILED", "reason": "forgotten"}
        self.version += 1
        self.head = {"value": body["value"], "version": self.version}
        return 200, {}

    def call(self, build: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        status, detail = self.answer(build, op, body)
        assert status == 200, detail
        return {}

    def get(self, build: str, key: str) -> dict[str, Any]:
        assert build == "N"
        return {"found": True, **self.head} if self.head else {"found": False}


@pytest.mark.parametrize(
    ("carried", "given", "failed"),
    [
        # The first two calls past N-1's stop are still refused; the third withdraws.
        pytest.param((), {}, [], id="waits-for-the-fleet"),
        pytest.param(
            (),
            {"base": 200},
            ["N-1 refuses", "stays live", "writes the withdrawn text again"],
            id="n-1-serves-it-as-a-refusing-delete",
        ),
        pytest.param(
            (), {"early": True}, ["while N-1 serves", "stays live"], id="withdrawn-beside-n-1"
        ),
        pytest.param(
            (), {"open_after": 10_000}, ["N withdraws"], id="never-withdrawn-once-n-1-stops"
        ),
        pytest.param(
            (),
            {"refusing": True},
            ["writes the withdrawn text again"],
            id="the-withdrawal-refuses-its-text",
        ),
        pytest.param(("368_delete_check_refuse_value.sql",), {}, [], id="base-carries-it"),
    ],
)
def test_a_withdrawal_is_refused_by_both_builds_until_n_1_stops(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    given: dict[str, Any],
    failed: list[str],
) -> None:
    """Fails when the withdrawal case passes a base build that serves `withdraw_version`
    as a refusing delete, an N that withdraws beside N-1 or never within the wait after
    N-1's stop, or a withdrawal after which the same text is refused. N-1 starts again
    after, and nothing is asked beside a base build that carries the migration."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    builds = _WithdrawalBuilds(**given)
    base = SimpleNamespace(tree=tmp_path, stop=builds.stop, start=builds.start)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": base}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.call = builds.call  # type: ignore[method-assign]
    scenario.answer = builds.answer  # type: ignore[method-assign]
    scenario.get = builds.get  # type: ignore[method-assign]
    scenario.delete_version_withdrawal_across()
    assert len(scenario.failures) == len(failed), scenario.failures
    for what, failure in zip(failed, scenario.failures, strict=True):
        assert what in failure
    if carried:
        assert builds.steps == []
        return
    assert builds.steps[:4] == [
        "N memory.set",
        "N-1 memory.delete_version",
        "N memory.delete_version",
        "stop",
    ]
    assert builds.steps[-2:] == ["N memory.set", "start"]
    if not failed:
        assert builds.past_stop == 3 and builds.refused == set()
    assert clock.t <= mixed_version.REOPEN_WAIT_S + mixed_version.FLEET_CACHE_S + 2


class _LabelledBlockBuilds:
    """N and N-1 over one working-memory key. N-1 stores a block under the target, naming
    `labels` in `ignored_args` unless `applies`. N reports `write_labels` pending while N-1
    serves (unless `early`) and refuses a labelled block 503 `rollout_incomplete` until its
    `open_after`-th call past N-1's stop (from the first call when `early`), then stores it
    in the shadow and tombstones the target's row at the same version, the target's row
    left live unless `retires`. A get on N serves the newest live row of both names, on
    N-1 the target's; a render on N-1 lists every live row. `steps` lists the stops, starts
    and calls."""

    def __init__(
        self,
        *,
        open_after: int = 3,
        early: bool = False,
        applies: bool = False,
        retires: bool = True,
    ) -> None:
        self.open_after, self.early = open_after, early
        self.applies, self.retires = applies, retires
        self.serving = True
        self.past_stop = 0
        self.version = 0
        # namespace -> (live, version, content)
        self.rows: dict[str, tuple[bool, int, str]] = {}
        self.steps: list[str] = []

    def stop(self) -> None:
        self.serving = False
        self.steps.append("stop")

    def start(self) -> None:
        self.serving = True
        self.steps.append("start")

    def _store(self, namespace: str, content: str) -> None:
        self.version += 1
        self.rows[namespace] = (True, self.version, content)

    def answer(
        self, build: str, op: str, body: dict[str, Any], token: str | None = None
    ) -> tuple[int, dict[str, Any]]:
        assert (build, op, token) == ("N", "working_memory.set", "token")
        assert body["labels"][0].startswith("blocks-r1-")
        self.steps.append(f"{build} {op}")
        if self.serving and not self.early:
            return _ROLLOUT
        if not self.serving:
            self.past_stop += 1
            if self.past_stop < self.open_after:
                return _ROLLOUT
        target = str(body["namespace"])
        self._store(f"{target}~derived", str(body["content"]))
        if self.retires and target in self.rows:
            self.rows[target] = (False, self.version, self.rows[target][2])
        return 200, {}

    def call(
        self, build: str, op: str, body: dict[str, Any], token: str | None = None
    ) -> dict[str, Any]:
        self.steps.append(f"{build} {op}")
        if op == "ops.capabilities":
            return {"write_labels": "pending" if self.serving and not self.early else "enforced"}
        assert token == "token"
        target = str(body["namespace"])
        if op == "working_memory.set":
            assert build == "N-1" and body["labels"]
            self._store(target, str(body["content"]))
            return {"version": self.version, "ignored_args": [] if self.applies else ["labels"]}
        live = {ns: row for ns, row in self.rows.items() if row[0]}
        if op == "working_memory.render":
            assert build == "N-1" and "block_key" not in body
            return {"blocks": [{"block_key": "notes", "content": row[2]} for row in live.values()]}
        assert op == "working_memory.get" and body["block_key"] == "notes"
        names = [target] if build == "N-1" else [target, f"{target}~derived"]
        rows = sorted((row[1], row[2]) for ns, row in live.items() if ns in names)
        return {"found": True, "content": rows[-1][1]} if rows else {"found": False}

    def block_heads(self, namespace: str) -> list[tuple[str, bool, int]]:
        names = (namespace, f"{namespace}~derived")
        return [(ns, row[0], row[1]) for ns, row in sorted(self.rows.items()) if ns in names]


@pytest.mark.parametrize(
    ("carried", "given", "failed"),
    [
        # Refused beside N-1, and twice more until the fleet read drops N-1.
        pytest.param((), {}, [], id="waits-for-the-fleet"),
        pytest.param(
            (), {"applies": True}, ["N-1 stores a block sent with labels"], id="n-1-applies-them"
        ),
        pytest.param(
            (),
            {"early": True},
            ["N reports write labels pending", "while N-1 serves", "N stores nothing"],
            id="stored-beside-n-1",
        ),
        pytest.param(
            (),
            {"open_after": 10_000},
            ["N stores the block in the shadow", "N serves the labelled block", "N-1 reads"],
            id="never-stored-once-n-1-stops",
        ),
        pytest.param(
            (),
            {"retires": False},
            ["N stores the block in the shadow", "N-1 reads"],
            id="the-target-row-stays-live",
        ),
        pytest.param(("408_working_memory_labels_gate.sql",), {}, [], id="base-carries-it"),
    ],
)
def test_a_labelled_block_waits_for_every_build_to_read_the_shadow(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    given: dict[str, Any],
    failed: list[str],
) -> None:
    """Fails when the block case passes a base build that applies `labels` to a block, an N
    that reports labels enforced or stores a labelled block beside N-1, or stores none in
    the shadow within the wait after N-1's stop, or a block whose target row stays live
    beside its shadow row, so N-1 reads its own earlier text. N-1 starts again before its
    reads, and nothing is asked beside a base build that carries the gate."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "token")
    builds = _LabelledBlockBuilds(**given)
    base = SimpleNamespace(tree=tmp_path, stop=builds.stop, start=builds.start)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": base}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.call = builds.call  # type: ignore[method-assign]
    scenario.answer = builds.answer  # type: ignore[method-assign]
    scenario.block_heads = builds.block_heads  # type: ignore[method-assign]
    scenario.labelled_blocks_wait_for_the_fleet()
    assert len(scenario.failures) == len(failed), scenario.failures
    for what, failure in zip(failed, scenario.failures, strict=True):
        assert what in failure
    if carried:
        assert builds.steps == []
        return
    assert builds.steps[:4] == [
        "N-1 working_memory.set",
        "N ops.capabilities",
        "N working_memory.set",
        "stop",
    ]
    assert builds.steps[-3:] == ["start", "N-1 working_memory.get", "N-1 working_memory.render"]
    if not failed:
        assert builds.past_stop == 3
    assert clock.t <= mixed_version.REOPEN_WAIT_S + mixed_version.FLEET_CACHE_S + 2


_LISTING, _MODE = "outbound_hosts_implicit", "outbound_hosts_mode"
_ALLOWLIST = "outbound_hosts_allowlist"
_LISTING_OFF_PENDING = {
    "code": "egress_pending",
    "message": "outbound_hosts_mode is enforce and outbound_hosts_implicit is false, but a "
    "live process runs a release that runs no outbound host check or still lists endpoint "
    "hosts.",
}


class _ListingCase:
    """N and N-1 as the implicit listing case meets them. `saves` is what N answers each
    save of the listing in turn (the last repeats), `enforce` what it answers the mode and
    `emptied` what it answers the allowlist saved empty; a 200 stores the row. N-1, once
    started again, appends `logs` to its log, answers ready or not and reports
    `base_egress`; N's Health holds `health` and its capabilities `egress`; N+1 reports
    each of `next_egress` in turn (the last repeats). Every step is recorded in order."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **given: Any) -> None:
        self.saves: list[int] = [409, 409, 200]
        self.enforce = 200
        self.emptied = 409
        self.logs = [f"setting override {n} ignored: no such rule" for n in (_LISTING, _MODE)]
        self.ready: tuple[bool, list[str]] = (True, [])
        self.base_egress: dict[str, str] = {"egress": "off"}
        self.health: list[dict[str, str]] = [_LISTING_OFF_PENDING]
        self.egress = "pending"
        self.next_egress = ["enforced", "off"]
        self.crashes = 0
        self.carried: tuple[str, ...] = ()
        self.__dict__.update(given)
        self.steps: list[str] = []
        self.stored: dict[str, object] = {}
        migrations = tmp_path / "schemas" / "migrations"
        migrations.mkdir(parents=True)
        for name in self.carried:
            (migrations / name).write_text("-- no statement\n")
        self.log = tmp_path / "base.log"
        self.log.write_text(f"setting override {_LISTING} ignored: an earlier boot\n")
        self.clock = ManualClock()
        monkeypatch.setattr(mixed_version, "time", self.clock)
        monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "operator")
        monkeypatch.setattr(mixed_version.httpx, "get", self._health)
        self.scenario = object.__new__(mixed_version.Scenario)
        self.scenario.builds = {  # type: ignore[assignment]
            "N-1": SimpleNamespace(
                tree=tmp_path,
                log=self.log,
                stop=lambda: self.steps.append("stop"),
                start=self._start,
                ready=lambda: self.ready,
            )
        }
        self.scenario.new = SimpleNamespace(url="http://n")  # type: ignore[assignment]
        self.scenario.next = SimpleNamespace(call=self._next)  # type: ignore[assignment]
        self.scenario.org, self.scenario.failures, self.scenario.token = "org", [], "token"
        self.scenario.setting_saved = self._saved  # type: ignore[method-assign]
        self.scenario.call = self._call  # type: ignore[method-assign]

    def _saved(self, _operator: str, name: str, value: object) -> tuple[int, str]:
        if name in (_MODE, _ALLOWLIST):
            status = self.enforce if name == _MODE else self.emptied
        else:
            status = self.saves.pop(0) if len(self.saves) > 1 else self.saves[0]
        if status == 200:
            self.stored[name] = value
        self.steps.append(f"save {name}={value} {status}")
        return status, "fleet_not_ready" if status == 409 else ""

    def _start(self) -> None:
        self.steps.append("start")
        if self.crashes:
            self.crashes -= 1
            raise RuntimeError("base exited at boot")
        with self.log.open("a") as log:
            log.write("\n".join(self.logs) + "\n")

    def _next(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        assert (token, op, body) == ("token", "ops.capabilities", {})
        said = self.next_egress
        self.steps.append(f"next {said[0]}")
        return {"egress": said.pop(0) if len(said) > 1 else said[0]}

    def _health(self, url: str, **_kw: object) -> SimpleNamespace:
        assert url == "http://n/v1/health"
        return SimpleNamespace(json=lambda: {"problems": self.health})

    def _call(
        self, build: str, op: str, body: dict[str, Any], _token: str | None = None
    ) -> dict[str, Any]:
        if op == "ops.capabilities":
            return self.base_egress if build == "N-1" else {"egress": self.egress}
        assert build == "N"
        if op == "admin/settings.set":
            assert body["clear"] is True
            del self.stored[body["name"]]
            self.steps.append(f"clear {body['name']}")
            return {"ok": True}
        assert (op, body) == ("admin/settings.list", {"prefix": _LISTING})
        row = {"name": _LISTING, "value": self.stored.get(_LISTING, True)}
        return {"settings": [{**row, "source": "override" if _LISTING in self.stored else "env"}]}

    def run(self) -> list[str]:
        self.scenario.egress_implicit_off_waits_for_the_fleet()
        return list(self.scenario.failures)


def test_n_stores_the_listing_off_once_n_1_stops_and_n_1_rolled_back_beside_it_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole case on builds that behave: refused beside N-1, stored with `enforce`
    once N-1 has stopped, N+1 asked that it enforces, N-1 started beside both rows, the
    allowlist saved empty refused beside it, and both overrides cleared, the mode first,
    with N-1 serving."""
    case = _ListingCase(tmp_path, monkeypatch)
    assert case.run() == []
    assert case.steps == [
        f"save {_LISTING}=False 409",
        "stop",
        f"save {_LISTING}=False 409",
        f"save {_LISTING}=False 200",
        f"save {_MODE}=enforce 200",
        "next enforced",
        "start",
        f"save {_ALLOWLIST}= 409",
        f"clear {_MODE}",
        f"clear {_LISTING}",
        "next off",
    ]
    assert case.stored == {} and case.clock.t <= mixed_version.REOPEN_WAIT_S


@pytest.mark.parametrize(
    ("given", "failed", "ends"),
    [
        # N stores the listing off beside N-1: the refusal and the row are both wrong.
        pytest.param({"saves": [200]}, ["N refuses", "N stores no"], "clear", id="stored-beside"),
        # No listing stored: `enforce` with no allowlist is not asked for.
        pytest.param({"saves": [409]}, ["once N-1 has stopped"], "start", id="never-stored"),
        pytest.param({"enforce": 422}, ["N stores outbound_hosts_mode"], "start", id="no-enforce"),
        pytest.param(
            {"ready": (False, ["clickhouse"])}, ["N-1 answers ready"], "clear", id="unready"
        ),
        pytest.param(
            {"logs": [f"setting override {_LISTING} ignored: unknown"]},
            ["N-1 logs that it ignores each stored row (['outbound_hosts_mode'])"],
            "clear",
            id="mode-not-ignored",
        ),
        # The line of an earlier boot is not this boot's.
        pytest.param(
            {"logs": [f"setting override {_MODE} ignored: needs a list"]},
            ["N-1 logs that it ignores each stored row (['outbound_hosts_implicit'])"],
            "clear",
            id="listing-not-ignored",
        ),
        pytest.param(
            {"base_egress": {"egress": "enforced"}},
            ["N-1 enforces nothing"],
            "clear",
            id="base-enforces",
        ),
        pytest.param({"health": []}, ["N says egress_pending"], "clear", id="no-problem"),
        pytest.param(
            {"health": [{"code": "egress_pending", "message": "a release without the check"}]},
            ["N says egress_pending"],
            "clear",
            id="problem-of-the-check",
        ),
        pytest.param({"egress": "enforced"}, ["N says egress_pending"], "clear", id="enforced"),
        # N stores the allowlist empty beside N-1, which leaves the stored `enforce` out.
        pytest.param(
            {"emptied": 200}, ["N refuses outbound_hosts_allowlist"], "clear", id="emptied-stored"
        ),
        # N+1 still enforces after the clear: the cases after this one would be refused.
        pytest.param(
            {"next_egress": ["enforced"]}, ["N+1 enforces nothing"], "clear", id="next-enforces"
        ),
        # N+1 never adopted the rows: it says off after the clear too, which proves nothing.
        pytest.param(
            {"next_egress": ["off"]}, ["N+1 enforces beside"], "clear", id="next-never-adopted"
        ),
    ],
)
def test_the_listing_case_fails_on_a_build_that_does_not_do_what_the_rule_says(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    given: dict[str, Any],
    failed: list[str],
    ends: str,
) -> None:
    case = _ListingCase(tmp_path, monkeypatch, **given)
    failures = case.run()
    assert len(failures) == len(failed), failures
    for failure, said in zip(failures, failed, strict=True):
        assert said in failure
    # Whatever failed, no override is left and N-1 serves for the cases after this one.
    assert case.stored == {}
    steps = [step for step in case.steps if not step.startswith("next ")]
    assert steps.count("start") == 1 and steps[-1].startswith(ends)


def test_enforce_is_not_asked_for_while_n_stores_no_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`enforce` with no allowlist holds only beside the listing off: where N never stores
    the listing, the case asks for no `enforce` and leaves N-1 serving."""
    case = _ListingCase(tmp_path, monkeypatch, saves=[409])
    assert len(case.run()) == 1
    assert not [step for step in case.steps if _MODE in step]
    assert case.steps[-3:] == ["start", "next enforced", "next off"]


def test_an_older_base_build_that_reports_no_egress_state_enforces_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A base build from before the outbound host check has no `egress` in its
    capabilities and knows neither setting: it ignores both rows."""
    case = _ListingCase(tmp_path, monkeypatch, base_egress={}, carried=("100_other.sql",))
    assert case.run() == []


def test_n_1_that_exits_beside_the_stored_rows_fails_the_gate_and_is_started_without_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _ListingCase(tmp_path, monkeypatch, crashes=1)
    with pytest.raises(RuntimeError, match="exited at boot"):
        case.run()
    assert case.stored == {}
    assert case.steps[-4:] == ["start", f"clear {_MODE}", f"clear {_LISTING}", "start"]


@pytest.mark.parametrize(
    ("carried", "asked"),
    [
        pytest.param(("322_egress_implicit_gate.sql",), False, id="base-carries-the-gate"),
        # The check's own gate migration is another file: N-1 at it still lists endpoint hosts.
        pytest.param(("274_egress_gate.sql",), True, id="base-carries-the-check-only"),
    ],
)
def test_the_listing_case_runs_unless_the_base_build_reads_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, carried: tuple[str, ...], asked: bool
) -> None:
    case = _ListingCase(tmp_path, monkeypatch, carried=carried)
    assert case.run() == []
    assert bool(case.steps) is asked


def test_n_waits_for_health_to_name_the_rolled_back_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N keeps its fleet read a minute: the case polls until Health and the capabilities
    both say pending, within SETTLE_S, and through a read that is not answered."""
    case = _ListingCase(tmp_path, monkeypatch, health=[])
    reads: list[float] = []

    def health(url: str, **_kw: object) -> SimpleNamespace:
        reads.append(case.clock.t)
        if len(reads) == 2:
            raise mixed_version.httpx.ConnectError("refused")
        problems = [_LISTING_OFF_PENDING] if len(reads) > 3 else []
        return SimpleNamespace(json=lambda: {"problems": problems})

    monkeypatch.setattr(mixed_version.httpx, "get", health)
    assert case.run() == []
    assert len(reads) >= 4 and reads[-1] - reads[0] <= mixed_version.SETTLE_S


_PERSON_ROLLOUT = (503, {"code": "OVERLOADED", "retry_after_s": 30, "reason": "rollout_incomplete"})
_ACCEPTED: tuple[int, dict[str, object]] = (200, {})
_KEEP_OUT_UIDS = "296_keep_out_upstream_ids.sql"


@pytest.mark.parametrize(
    ("carried", "answers", "read", "failures"),
    [
        # Refused beside N-1, and once more until N-1's stop row lands.
        pytest.param(
            (_KEEP_OUT_UIDS,), [_PERSON_ROLLOUT] * 2 + [_ACCEPTED], {}, 0, id="waits-for-the-fleet"
        ),
        pytest.param((_KEEP_OUT_UIDS,), [_ACCEPTED], {}, 1, id="accepted-beside-n-1"),
        pytest.param(
            (_KEEP_OUT_UIDS,),
            [(503, {**_PERSON_ROLLOUT[1], "reason": "busy"}), _ACCEPTED],
            {},
            1,
            id="another-reason",
        ),
        pytest.param(
            (_KEEP_OUT_UIDS,), [_PERSON_ROLLOUT, _ACCEPTED], {"entries": "1"}, 1, id="entry-refused"
        ),
        pytest.param((_KEEP_OUT_UIDS,), [_PERSON_ROLLOUT], {}, 1, id="refused-once-n-1-stops"),
        pytest.param(
            (_KEEP_OUT_UIDS,), [_PERSON_ROLLOUT, _ACCEPTED], {"uids": [0]}, 1, id="no-uid-hash"
        ),
        pytest.param(
            (_KEEP_OUT_UIDS,), [_PERSON_ROLLOUT, _ACCEPTED], {"listed": []}, 1, id="base-lists-none"
        ),
        pytest.param(
            (_KEEP_OUT_UIDS,), [_PERSON_ROLLOUT, _ACCEPTED], {"rollback": "0"}, 1, id="check-misses"
        ),
        pytest.param((), [_PERSON_ROLLOUT, _ACCEPTED], {}, 0, id="base-before-uid-keep-out"),
        pytest.param(("327_person_erasure_sources_gate.sql",), [_ACCEPTED], {}, 0, id="base-gated"),
    ],
)
def test_n_accepts_a_person_erasure_by_upstream_id_once_n_1_stops_and_n_1_serves_its_entry(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    answers: list[tuple[int, dict[str, object]]],
    read: dict[str, Any],
    failures: int,
) -> None:
    """Fails when N accepts a person erasure whose scope names an upstream id beside a
    replica of a base build without the gate migration, refuses it otherwise than 503
    `OVERLOADED` `rollout_incomplete` with a 30-second retry, or writes a keep-out entry;
    when N does not accept it within REOPEN_WAIT_S of N-1's stop, or its saga writes no
    entry holding the upstream id's hash within ENTRY_WAIT_S; and, N-1 started again,
    when the runbook's rollback check counts no such entry or a base build that runs the
    keep-out of upstream ids does not list it with its one id. The request is built from
    N's preview of the scenario's own namespace, the upstream id added; nothing is asked
    beside a base build that carries the gate. The last of `answers` and of the hash
    counts read repeats."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", lambda _org, ns, *_a, **_kw: f"admin of {ns}")
    queued, uids, steps = list(answers), list(read.get("uids", [1])), []
    token = "admin of mixed-person"
    preview = {"preview_id": "8f2c3a1e-0000-4000-8000-000000000001", "preview_sha256": "ab" * 32}

    def call(build: str, op: str, body: dict[str, object], sent: str) -> dict[str, object]:
        assert sent == token
        if op == "erasure.speaker_preview":
            assert build == "N" and body["namespaces"] == ["mixed-person"]
            steps.append("preview")
            return preview
        assert (build, op) == ("N-1", "erasure.suppressions_list")
        assert body == {"org": "org", "namespace": "mixed-person"}
        steps.append("list")
        listed = read.get("listed", [1])
        return {"entries": [{"identifiers": {"upstream_ids": n}} for n in listed]}

    def answer(
        build: str, op: str, body: dict[str, object], sent: str
    ) -> tuple[int, dict[str, object]]:
        assert (build, op, sent) == ("N", "erasure.request", token)
        scope = json.loads(str(body["scope_value"]))
        assert scope["preview_id"] == preview["preview_id"]
        assert scope["identifiers"]["upstream_ids"] == ["github:gate-person"]
        assert body["preview_sha256"] == preview["preview_sha256"]
        steps.append("request")
        return queued.pop(0) if len(queued) > 1 else queued[0]

    def sql(_port: int, query: str, params: dict[str, str] | None = None) -> str:
        if query == mixed_version.UID_ROLLBACK_CHECK:
            assert params is None
            steps.append("rollback")
            return str(read.get("rollback", "1"))
        assert "loom.speaker_suppressions" in query and params == {"org": "org"}
        if "uid_sha256" in query:
            steps.append("uids")
            return str(uids.pop(0) if len(uids) > 1 else uids[0])
        steps.append("entries")
        return str(read.get("entries", "0"))

    monkeypatch.setattr(mixed_version, "sql", sql)
    base = SimpleNamespace(
        tree=tmp_path, stop=lambda: steps.append("stop"), start=lambda: steps.append("start")
    )
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": base}  # type: ignore[dict-item]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 0
    scenario.call = call  # type: ignore[method-assign]
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.person_sources_wait_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if "327_person_erasure_sources_gate.sql" in carried:
        assert steps == []
        return
    assert steps[:4] == ["preview", "request", "entries", "stop"]
    assert steps.count("start") == 1
    assert clock.t <= mixed_version.REOPEN_WAIT_S + mixed_version.ENTRY_WAIT_S + 3
    held = answers[-1] == _ACCEPTED and read.get("uids", [1])[-1] > 0
    tail = ["start", "rollback", *(["list"] if _KEEP_OUT_UIDS in carried else [])]
    assert steps[steps.index("start") :] == (tail if held else ["start"])


def test_the_gate_runs_the_runbooks_rollback_check() -> None:
    """Fails when the gate's rollback check is not the query the upgrade runbook gives
    operators before a rollback below the keep-out of upstream ids."""
    page = (mixed_version.ROOT / "docs" / "operations" / "upgrades.md").read_text()
    assert f"```sql\n{mixed_version.UID_ROLLBACK_CHECK}\n```" in page


@pytest.mark.parametrize(
    ("base_root", "failures"),
    [
        (mixed_version.SEALING_SECRET, 0),
        # N-1 seals under a root N does not hold: neither build opens the other's value.
        ("mixed-version-gate-other-root-" + "2" * 32, 2),
    ],
)
def test_values_open_across_the_builds_and_a_root_s_first_roll(
    monkeypatch: pytest.MonkeyPatch, base_root: str, failures: int
) -> None:
    """Fails when a value one build seals does not open on the other. Each step runs here
    on this build's sealing code, each build holding the sealing root its environment
    gives, then the roots the step names."""
    from server.core import secrets_at_rest
    from server.settings import settings

    monkeypatch.setattr(settings, "jwt_secret", mixed_version.JWT_SECRET)
    monkeypatch.setattr(settings, "sealing_kms_key", "")

    def sealing(build: str, roots: dict[str, str], step: str, value: str) -> str:
        own = mixed_version.SEALING_SECRET if build == "N" else base_root
        env = {"LOOM_SEALING_SECRET": own, "LOOM_SEALING_SECRET_PREVIOUS": "", **roots}
        monkeypatch.setattr(settings, "sealing_secret", env["LOOM_SEALING_SECRET"])
        monkeypatch.setattr(
            settings, "sealing_secret_previous", env["LOOM_SEALING_SECRET_PREVIOUS"]
        )
        purpose = "qa_sources.password"
        if step == "seal":
            return secrets_at_rest.seal(purpose, value)
        if step == "open":
            return secrets_at_rest.unseal(purpose, value, warn=False)
        return secrets_at_rest.sealed_root(purpose, value)

    scenario = object.__new__(mixed_version.Scenario)
    scenario.failures = []
    scenario.sealing = sealing  # type: ignore[method-assign]
    try:
        scenario.sealed_values_across()
    finally:
        secrets_at_rest._reset_for_tests()
    assert len(scenario.failures) == failures, scenario.failures


def test_a_sealing_step_runs_as_a_process_of_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """The steps run in a process of the build's tree, with its environment and the roots
    given: a value this build sealed under the sealing root opens there to its text, and
    names the previous root where the roots hold it only as that."""
    import os

    from server.core import secrets_at_rest
    from server.settings import settings

    monkeypatch.setattr(settings, "jwt_secret", mixed_version.JWT_SECRET)
    monkeypatch.setattr(settings, "sealing_secret", mixed_version.SEALING_SECRET)
    monkeypatch.setattr(settings, "sealing_kms_key", "")
    secrets_at_rest._reset_for_tests()
    sealed = secrets_at_rest.seal("qa_sources.password", "the text")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    env.update(
        PYTHONPATH=str(mixed_version.ROOT),
        LOOM_JWT_SECRET=mixed_version.JWT_SECRET,
        LOOM_SEALING_SECRET=mixed_version.SEALING_SECRET,
    )
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N": SimpleNamespace(tree=mixed_version.ROOT, env=lambda: env)}  # type: ignore[dict-item]
    assert scenario.sealing("N", {}, "open", sealed) == "the text"
    previous = {
        "LOOM_SEALING_SECRET": "",
        "LOOM_SEALING_SECRET_PREVIOUS": mixed_version.SEALING_SECRET,
    }
    assert scenario.sealing("N", previous, "root", sealed) == "sealing_previous"


_SERVES = ("336_delegation_gate.sql", "347_audience_gate.sql")


@pytest.mark.parametrize(
    ("carried", "links", "answers", "failures"),
    [
        # Served without audiences, refused with them beside N-1 and once more after its
        # stop; the approval through N-1 stores none, and N-1 refuses N's bound token.
        pytest.param(_SERVES, [200, 503, 503, 200], {}, 0, id="waits"),
        pytest.param(_SERVES, [200, 200], {}, 1, id="served-beside-n-1"),
        pytest.param(_SERVES, [200, 503], {}, 1, id="refused-after-stop"),
        pytest.param(_SERVES, [200, 503, 200], {"stored": ["everyone"]}, 1, id="n-1-stores"),
        pytest.param(_SERVES, [200, 503, 200], {"bound": ""}, 1, id="n-binds-nothing"),
        pytest.param(_SERVES, [200, 503, 200], {"refused": 200}, 1, id="n-1-serves-bound"),
        pytest.param(_SERVES[:1], [200, 503, 200], {"refused": 200}, 0, id="n-1-reads-none"),
        pytest.param(("357_consent_audiences.sql",), [200], {}, 0, id="base-has-the-migration"),
        pytest.param((), [200], {}, 0, id="base-serves-no-delegation"),
    ],
)
def test_n_asks_a_consent_for_audiences_once_n_1_stops(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    links: list[int],
    answers: dict[str, object],
    failures: int,
) -> None:
    """Fails when N serves a consent link that asks for audiences beside a replica of N-1,
    refuses one that asks for none, or serves none within REOPEN_WAIT_S of N-1's stop;
    when N-1's approval of a link without audiences stores any; or when N binds no token
    of a consent of one audience, or N-1, started again, serves another audience on it
    where it reads audiences. Delegation is turned off and the bot disabled before the
    case ends, and nothing is asked beside a base build that carries the migration or
    serves no delegation. The last answer of `links` repeats."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("-- gate\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "token")
    stored, bound = answers.get("stored", []), answers.get("bound", "everyone")
    statuses, steps = list(links), []

    def post(url: str, *, json: object = None, data: object = None, **_: object) -> SimpleNamespace:
        path = url.split("//", 1)[1].partition("/")[2]
        status, body, headers = 200, {}, {}
        if path == "v1/delegation.consent_link":
            status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
            asked = isinstance(json, dict) and "audiences" in json
            steps.append(f"link {'audiences ' if asked else ''}{status}")
            if status == 503:
                body, headers = {"detail": {"reason": "rollout_incomplete"}}, {"Retry-After": "30"}
            else:
                body = {"url": f"http://n/oauth/delegate?state=s{len(steps)}"}
        elif path == "v1/delegation.grant":
            steps.append(f"approve {url.split('//', 1)[1].partition('/')[0]}")
            back = "https://bot.example.com/loom/return?code=c1"
            body = {"consent_id": "c1", "redirect_url": back}
        elif path == "v1/delegation.list":
            body = {"delegations": [{"consent_id": "c1", "audiences": stored}]}
        elif path == "oauth/token":
            steps.append(f"redeem {data['code'] if isinstance(data, dict) else ''}")
            body = {"access_token": "bound-token", "aud_principal": bound}
        else:
            steps.append(path)
            status = int(str(answers.get("refused", 403)))
            body = {"detail": {"reason": "audience_bound"}} if status == 403 else {}
        return SimpleNamespace(status_code=status, json=lambda: body, headers=headers)

    def call(_build: str, op: str, body: dict[str, object], _token: str) -> dict[str, object]:
        steps.append(f"{op} clear" if body.get("clear") else op)
        return {"private_key_pem": "pem"}

    monkeypatch.setattr(mixed_version.httpx, "post", post)
    base = SimpleNamespace(
        tree=tmp_path,
        url="http://n-1",
        stop=lambda: steps.append("stop"),
        start=lambda: steps.append("start"),
    )
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": base, "N": SimpleNamespace(url="http://n")}  # type: ignore[dict-item]
    scenario.new = scenario.builds["N"]  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"namespace": "ns"}
    scenario.call = call  # type: ignore[method-assign]
    scenario.client_assertion = lambda *_a: "assertion"  # type: ignore[method-assign]
    scenario.consent_audiences_wait_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if "336_delegation_gate.sql" not in carried:
        assert steps == []
        return
    assert steps[:6] == [
        "admin/bots.create",
        "admin/settings.set",
        "link 200",
        "approve n-1",
        f"link audiences {links[1]}",
        "stop",
    ]
    served = links[-1] == 200  # once N-1 stops
    tail = [
        *(["approve n", "redeem c1"] if served else []),
        "start",
        *(["v1/knowledge.search"] if served and "347_audience_gate.sql" in carried else []),
        "admin/settings.set clear",
        "admin/bots.disable",
    ]
    assert steps[-len(tail) :] == tail, steps
    assert clock.t <= mixed_version.OVERRIDE_WAIT_S + mixed_version.REOPEN_WAIT_S + 2


def test_a_build_reads_no_dotenv_file(tmp_path, monkeypatch) -> None:
    """The head build runs in the checkout, whose `.env` sets another embedder width than
    the gate's: fails when a build's environment leaves the server to read that file."""
    from server.core.env_file import env_file_path

    env = mixed_version.Server("head", tmp_path, 0, tmp_path).env()
    monkeypatch.delenv("LOOM_ENV_FILE", raising=False)
    if "LOOM_ENV_FILE" in env:
        monkeypatch.setenv("LOOM_ENV_FILE", env["LOOM_ENV_FILE"])
    assert env_file_path() is None


def test_each_build_promotes_a_fact_the_other_s_shared_copy_does_not_refuse(tmp_path) -> None:
    """A promote refuses a text that the builds' conflict threshold judges close to a
    shared copy under another key, as it judges the two facts of `memories_read_across`:
    fails when a build promotes a fact close to the copy the other build promoted."""
    import json

    from server.embedding.fake import FakeNGramEmbedder
    from server.memory.domain.excerpt import build_excerpt

    env = mixed_version.Server("base", tmp_path, 0, tmp_path).env()
    embedder = FakeNGramEmbedder(dim=int(env["LOOM_EMBEDDING_MODEL"].rpartition("-")[2]))
    assert embedder.model_name == env["LOOM_EMBEDDING_MODEL"]
    reach = 1.0 - float(env["LOOM_CONFLICT_THRESHOLD"])
    stored = {"facts/N-1": "by N-1", "facts/N": "by N"}
    shared: dict[str, list[float]] = {}
    writes: list[tuple[str, str]] = []

    def call(build: str, op: str, body: dict[str, str]) -> dict[str, object]:
        key = body.get("memory_key", "")
        if op == "memory.set":
            stored[key] = body["value"]
        elif op == "memory.promote":
            vector = embedder._embed_raw(build_excerpt(json.dumps(stored[key]), memory_key=key))
            close = [
                peer
                for peer, held in shared.items()
                if peer != key
                and 1.0 - sum(a * b for a, b in zip(held, vector, strict=True)) <= reach
            ]
            assert not close, f"{build} memory.promote: 409 SHARED_CONFLICT {close}"
            shared[key] = vector
            writes.append((build, op))
        elif op == "memory.demote":
            writes.append((build, op))
            return {"demoted": shared.pop(key, None) is not None}
        return {"coverage": {"kinds": [{"kind": "shared", "retained_from": "2024-03-10"}]}}

    scenario = object.__new__(mixed_version.Scenario)
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.builds = {"N-1": None, "N": None}  # type: ignore[dict-item]
    scenario.call = call  # type: ignore[method-assign]
    scenario.shared_history_across()
    assert scenario.failures == []
    assert writes == [
        ("N-1", "memory.promote"),
        ("N", "memory.promote"),
        ("N-1", "memory.demote"),
    ]
    call("N-1", "memory.promote", {"memory_key": "facts/N-1"})
    with pytest.raises(AssertionError, match="SHARED_CONFLICT"):
        call("N", "memory.promote", {"memory_key": "facts/N"})


@pytest.mark.parametrize(
    ("flags", "order"),
    [
        ([], ["base start", "head start", "base stop", "base start", "next start"]),
        (["--schema-from-head"], ["head start", "base start", "next start"]),
    ],
)
def test_the_base_build_boots_first_unless_head_is_to_create_the_schema(
    tmp_path, monkeypatch: pytest.MonkeyPatch, flags: list[str], order: list[str]
) -> None:
    """Fails when `--schema-from-head` still starts the base build on the empty
    ClickHouse, or when the gate without the flag stops booting the base build first
    and restarting it on head's schema."""
    import contextlib
    import subprocess

    events: list[str] = []

    class Build:
        def __init__(self, name: str, tree, _ch_port: int, _logs) -> None:
            self.name, self.tree = name, tree

        def start(self) -> None:
            events.append(f"{self.name} start")

        def stop(self) -> None:
            events.append(f"{self.name} stop")

        def restart(self) -> None:
            self.stop()
            self.start()

    class Passing:
        def __init__(self, *_builds: object) -> None:
            self.booted = list(events)

        def run_all(self) -> list[str]:
            assert self.booted == order
            return []

    @contextlib.contextmanager
    def store(_keep: bool):
        yield 8123

    monkeypatch.setattr(mixed_version.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        mixed_version.subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0)
    )
    monkeypatch.setattr(mixed_version, "clickhouse", store)
    monkeypatch.setattr(mixed_version, "base_tree", lambda _rev, into: into)
    monkeypatch.setattr(mixed_version, "worktree_copy", lambda into: into)
    monkeypatch.setattr(mixed_version, "add_noop_migration", lambda _tree: "001_gate.sql")
    monkeypatch.setattr(mixed_version, "build_frontend", lambda *_a, **_kw: False)
    monkeypatch.setattr(mixed_version, "Server", Build)
    monkeypatch.setattr(mixed_version, "Scenario", Passing)
    monkeypatch.setattr(mixed_version.tempfile, "mkdtemp", lambda prefix: str(tmp_path))
    assert mixed_version.main(["--base", "abc123", *flags]) == 0
    assert events[: len(order)] == order


class _Reader:
    """A build that serves the passage check's reads; `receipts` is whether the fleet
    has the receipt table, without which no build writes a receipt and the base build
    has no `run.reliance`."""

    URI, KEY = "doc://mixed-version-gaskets", "facts/gaskets"

    def __init__(self, label: str, tree, *, receipts: bool) -> None:
        self.label, self.tree, self.receipts = label, tree, receipts
        self.ops: list[str] = []

    def call(self, _token: str, op: str, body: dict, _headers: dict | None = None) -> dict:
        self.ops.append(op)
        if op == "run.begin":
            return {"run_id": f"{self.label}:{len(self.ops)}"}
        if op == "context.pack":
            return {"rendered": f"knowledge:mixed/{self.URI}"}
        if op == "memory.ask":
            return {"knowledge_hits": 1}
        if op == "run.reliance":
            assert self.receipts or self.label == "N", f"{self.label} run.reliance: 404"
            if not self.receipts:
                return {"items": []}
            if body["run_id"].startswith("N-1:"):
                return {"items": [{"kind": "memory", "key": self.KEY}]}
            return {"items": [{"kind": "document", "key": self.URI}]}
        return {}


@pytest.mark.parametrize("base", ["none", "table", "private"])
def test_no_receipt_is_looked_for_beside_a_base_build_without_the_receipt_table(
    tmp_path, monkeypatch: pytest.MonkeyPatch, base: str
) -> None:
    """Fails when the passage check reads the receipt module of a base tree that has
    none, asks such a build for `run.reliance`, or waits for a receipt N does not write
    beside it (N writes none beside a base build without the private receipt store);
    and when a base build that has the table is no longer asked."""
    monkeypatch.setattr(mixed_version, "LINK_WAIT_S", 0.0)
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    if base != "none":
        (migrations / "122_read_receipts.sql").write_text("SELECT 1;\n")
        module = tmp_path / "server" / "memory" / "app" / "read_receipts.py"
        module.parent.mkdir(parents=True)
        module.write_text("def pack_items() -> None: ...\n")
    if base == "private":
        (migrations / "276_read_receipts_private.sql").write_text("SELECT 1;\n")
    old = _Reader("N-1", tmp_path, receipts=base != "none")
    new = _Reader("N", tmp_path, receipts=base != "none")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": old, "N": new}  # type: ignore[dict-item]
    scenario.org, scenario.token, scenario.failures = "org", "token", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.passage_receipts_across()
    assert scenario.failures == []
    assert old.ops.count("run.reliance") == (1 if base == "private" else 0)
    assert [op for op in old.ops if op != "run.reliance"] == [
        "run.begin",
        "context.pack",
        "run.begin",
        "memory.ask",
    ]
    assert new.ops.count("run.reliance") == {"none": 0, "table": 4, "private": 6}[base]


_REVIEWED = {"reviewed_by": "human:gate@example.com", "result": "confirmed"}
# The document's item as a build without the column serves it, as N serves a review
# that stored no revision, and as a build that read the absent revision as 0 would.
_NO_FIELD = {"state": "current", "last_review": _REVIEWED}
_NO_REVISION = {
    "state": "current",
    "last_review": {**_REVIEWED, "target_revision": None},
    "rewritten_since_review": False,
}
_FLAGGED = {
    "state": "current",
    "last_review": {**_REVIEWED, "target_revision": 0},
    "rewritten_since_review": True,
}
_UNREVIEWED = {"state": "never_reviewed", "rewritten_since_review": False}


@pytest.mark.parametrize(
    ("new", "old", "base_knows", "revisions", "failures"),
    [
        pytest.param(_NO_REVISION, _NO_FIELD, False, (1, 2), 0, id="older-build"),
        pytest.param(_NO_REVISION, _NO_REVISION, True, (1, 2), 0, id="base-knows-the-column"),
        pytest.param(_FLAGGED, _NO_FIELD, False, (1, 2), 1, id="n-reads-a-revision"),
        pytest.param(_UNREVIEWED, _NO_FIELD, False, (1, 2), 1, id="n-reads-no-review"),
        pytest.param(_NO_REVISION, _NO_FIELD, False, (1, 1), 1, id="no-later-revision"),
        pytest.param(_NO_REVISION, _NO_REVISION, False, (1, 2), 1, id="older-build-has-fields"),
        pytest.param(_NO_REVISION, _FLAGGED, True, (1, 2), 1, id="base-reads-a-revision"),
        pytest.param(_NO_REVISION, None, False, (), 0, id="base-without-the-ops"),
    ],
)
def test_a_review_stored_without_a_revision_is_read_as_each_build_knows_the_column(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    new: dict[str, object],
    old: dict[str, object] | None,
    base_knows: bool,
    revisions: tuple[int, ...],
    failures: int,
) -> None:
    """Fails when N flags a review stored without a revision or serves a revision for
    it, when the gate passes without a review of the live text or a later revision,
    when a base build without the column serves either field or one with it answers
    otherwise than N, when the row inserted names the column, or when the text stored
    again does not share the reviewed hash."""
    from types import SimpleNamespace

    from server.core.hashing import sha256_document_text

    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    if base_knows:
        (migrations / "190_stewardship_target_revision.sql").write_text("SELECT 1;\n")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.ch_port, scenario.failures = "org", 0, []
    monkeypatch.setattr(mixed_version, "mint", lambda org, ns: f"token:{org}:{ns}")
    calls: list[tuple[str, str, dict[str, object], str]] = []
    statements: list[str] = []
    numbered = iter(revisions)

    def call(build: str, op: str, body: dict[str, object], token: str) -> dict[str, object]:
        calls.append((build, op, body, token))
        if op == "stewardship.assign" and old is None:
            raise AssertionError(f'{build} {op}: 404 {{"detail":"Not Found"}}')
        return {"item": new if build == "N" else old} if op == "stewardship.get" else {}

    def sql(_port: int, statement: str, *_a: object, **_k: object) -> str:
        statements.append(statement)
        return str(next(numbered)) if statement.startswith("SELECT revision") else ""

    scenario.call = call  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", sql)
    scenario.review_without_revision_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert {body["namespace"] for _, _, body, _ in calls} == {"mixed-stewardship"}
    assert {token for _, _, _, token in calls} == {"token:org:mixed-stewardship"}
    asked = [(build, op) for build, op, _, _ in calls]
    if old is None:
        # A base build with no stewardship ops: nothing is inserted and nothing is read.
        assert asked == [("N-1", "knowledge.add"), ("N-1", "stewardship.assign")]
        assert statements == []
        return
    assert asked == [
        ("N-1", "knowledge.add"),
        ("N-1", "stewardship.assign"),
        ("N-1", "knowledge.upsert"),
        ("N", "stewardship.get"),
        ("N-1", "stewardship.get"),
    ]
    first, again = str(calls[0][2]["content"]), str(calls[2][2]["content"])
    assert first != again
    assert sha256_document_text(first) == sha256_document_text(again) != ""
    # The review row is written as a build without the column writes it, on the head
    # read before the text is stored again.
    assert [s.split(" ", 1)[0] for s in statements] == ["INSERT", "SELECT", "SELECT"]
    assert statements[0].startswith("INSERT INTO loom.stewardship_events")
    assert "target_revision" not in statements[0] and "'review'" in statements[0]


_CAPTURED = {"written": [{"memory_key": "gate_deploys_on_tuesdays", "version": 1}]}


def _capture_scenario(
    tmp_path, models_line: str, old: dict | None, listed: bool
) -> tuple[mixed_version.Scenario, list[tuple[str, str, dict]]]:
    """A scenario whose N-1 tree's `models_bulk.py` holds `models_line`, whose N-1 answers a
    capture with `old` and whose N lists the captured key when `listed`; and its calls."""
    models = tmp_path / "server" / "memory" / "api" / "models_bulk.py"
    models.parent.mkdir(parents=True)
    models.write_text(models_line)
    calls: list[tuple[str, str, dict]] = []
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}

    def call(build: str, op: str, body: dict) -> dict:
        calls.append((build, op, body))
        if op == "memory.set_from_messages":
            return dict(old or {})
        return {"entries": [{"memory_key": "gate_deploys_on_tuesdays"}] if listed else []}

    scenario.call = call  # type: ignore[method-assign]
    return scenario, calls


@pytest.mark.parametrize(
    ("old", "listed", "base_knows", "failures"),
    [
        pytest.param({**_CAPTURED, "ignored_args": ["proposed"]}, True, False, 0, id="older"),
        pytest.param(_CAPTURED, True, False, 1, id="silent"),
        pytest.param(
            {**_CAPTURED, "ignored_args": ["proposed"], "proposed": ["gate_deploys_on_tuesdays"]},
            False,
            False,
            2,
            id="held",
        ),
        pytest.param({"written": [], "ignored_args": ["proposed"]}, False, False, 1, id="nothing"),
        pytest.param(None, False, True, 0, id="base-knows-the-field"),
    ],
)
def test_a_held_capture_is_served_by_a_base_build_without_the_field(
    tmp_path, old: dict | None, listed: bool, base_knows: bool, failures: int
) -> None:
    """Fails when a base build that drops `proposed` silently, holds the capture or writes
    nothing passes the gate, or when a base build that knows the field is asked."""
    line = "    proposed: bool = False\n" if base_knows else "    proposed: list[str]\n"
    scenario, calls = _capture_scenario(tmp_path, line, old, listed)
    scenario.held_capture_across()
    assert len(scenario.failures) == failures
    if base_knows:
        assert calls == []
        return
    assert [(build, op) for build, op, _ in calls] == [
        ("N-1", "memory.set_from_messages"),
        ("N", "memory.list"),
    ]
    sent, read = calls[0][2], calls[1][2]
    assert sent["proposed"] is True and sent["session_id"] == read["session_id"] != "-"


_OFFER_IGNORED = {"ignored_args": ["expire_offered_before"]}


@pytest.mark.parametrize(
    ("old", "listed", "base_knows", "failures"),
    [
        pytest.param({**_CAPTURED, **_OFFER_IGNORED}, True, False, 0, id="older"),
        pytest.param(_CAPTURED, True, False, 1, id="silent"),
        pytest.param({"written": [], **_OFFER_IGNORED}, False, False, 1, id="nothing"),
        pytest.param({**_CAPTURED, **_OFFER_IGNORED}, False, False, 1, id="not-served"),
        pytest.param(None, False, True, 0, id="base-knows-the-field"),
    ],
)
def test_an_offer_time_is_ignored_by_a_base_build_without_the_field(
    tmp_path, old: dict | None, listed: bool, base_knows: bool, failures: int
) -> None:
    """Fails when a base build that drops `expire_offered_before` silently, writes nothing
    or leaves its facts unserved passes the gate, or when a base build that knows the field
    is asked."""
    line = "    expire_offered_before: datetime | None = None\n" if base_knows else "    x: int\n"
    scenario, calls = _capture_scenario(tmp_path, line, old, listed)
    scenario.capture_offer_across()
    assert len(scenario.failures) == failures
    if base_knows:
        assert calls == []
        return
    assert [(build, op) for build, op, _ in calls] == [
        ("N-1", "memory.set_from_messages"),
        ("N", "memory.list"),
    ]
    sent, read = calls[0][2], calls[1][2]
    assert sent["expire_offered_before"] and "proposed" not in sent
    assert sent["session_id"] == read["session_id"] != "-"


_CONFLICT = {"outcome": "conflict", "current": {"revision": 1}}
_GUARDED = (_CONFLICT, {"outcomes": [_CONFLICT]})


def _guarded_writes(
    answers: dict[str, tuple[dict[str, object], dict[str, object]]],
) -> tuple[list[str], list[tuple[str, str]]]:
    """The failures and the calls of `guarded_writes_across` when each build answers its
    guarded upsert and bulk_add with `answers[build]`."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(("N-1", "N"))  # type: ignore[assignment]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    calls = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        calls.append((build, op))
        if "expected_revision" not in body and op == "knowledge.upsert":
            return {"outcome": "published", "revision": 1}
        upsert, bulk = answers[build]
        return upsert if op == "knowledge.upsert" else bulk

    scenario.call = call  # type: ignore[method-assign]
    scenario.guarded_writes_across()
    return scenario.failures, calls


@pytest.mark.parametrize(
    ("upsert", "bulk", "failures"),
    [
        pytest.param({"ignored_args": ["expected_revision"]}, {"written": []}, 0, id="older"),
        pytest.param(
            {"outcome": "published", "ignored_args": ["expected_revision"]},
            {"outcomes": [{"outcome": "published"}]},
            0,
            id="outcome-without-the-guard",
        ),
        pytest.param(_CONFLICT, {"outcomes": [{"outcome": "conflict"}]}, 0, id="guarded"),
        pytest.param({}, {"written": []}, 1, id="silent"),
        pytest.param(
            {"ignored_args": ["expected_revision"]},
            {"outcomes": [{"outcome": "published"}]},
            1,
            id="outcomes-without-the-guard",
        ),
        pytest.param(_CONFLICT, {"outcomes": [{"outcome": "published"}]}, 1, id="entry-stored"),
    ],
)
def test_each_build_applies_expected_revision_or_shows_it_did_not(
    upsert: dict[str, object], bulk: dict[str, object], failures: int
) -> None:
    """Fails when a base build that stores a guarded write over another revision passes
    the gate without a sign a client reads: `expected_revision` in `ignored_args` and,
    for a bulk entry, no `outcomes`."""
    failed, calls = _guarded_writes({"N-1": (upsert, bulk), "N": _GUARDED})
    assert len(failed) == failures
    assert calls == [
        ("N", "knowledge.upsert"),
        ("N-1", "knowledge.upsert"),
        ("N-1", "knowledge.bulk_add"),
        ("N", "knowledge.upsert"),
        ("N", "knowledge.upsert"),
        ("N", "knowledge.bulk_add"),
    ]


@pytest.mark.parametrize(
    "upsert",
    [
        pytest.param({"outcome": "published"}, id="outcome-without-the-guard"),
        pytest.param({"ignored_args": ["expected_revision"]}, id="older"),
    ],
)
def test_n_that_stores_a_guarded_write_fails_as_such(
    upsert: dict[str, object], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when N storing a write over a revision it was not named is reported as a
    missing `ignored_args` name, or skipped as a base build would be."""
    failed, _ = _guarded_writes({"N-1": _GUARDED, "N": (upsert, {"outcomes": [upsert]})})
    assert failed == ["N stores no write that names a revision that is not live"]
    assert "skip" not in capsys.readouterr().out


_RELATION_FIELDS = "    inverse: str | None = None\n    aliases: list[str] | None = None\n"
_VOCABULARY_FIELDS = _RELATION_FIELDS + "    usage_notes: str | None = None\n"
_ALIASES_REFUSED = (422, {"code": "VALIDATION_ERROR", "reason": "relation_fields_on_kind"})


@pytest.mark.parametrize(
    ("declared", "refused", "stored", "route", "failures"),
    [
        # A base build with the relation fields refuses aliases on another kind.
        pytest.param(_RELATION_FIELDS, _ALIASES_REFUSED, {}, "answer", 0, id="relation-fields"),
        pytest.param(_RELATION_FIELDS, (200, {}), {}, "answer", 1, id="relation-fields-stores"),
        # One with neither has no field for it: it stores the entry and names the key.
        pytest.param("", (200, {}), {"ignored_args": ["aliases"]}, "call", 0, id="neither"),
        pytest.param("", (200, {}), {"registered": True}, "call", 1, id="neither-silent"),
        pytest.param(None, (200, {}), {"ignored_args": ["aliases"]}, "call", 0, id="no-models"),
        pytest.param(_VOCABULARY_FIELDS, _ALIASES_REFUSED, {}, "", 0, id="base-declares-them"),
    ],
)
def test_an_entity_type_s_aliases_are_checked_as_the_base_build_declares_them(
    tmp_path,
    declared: str | None,
    refused: tuple[int, dict[str, object]],
    stored: dict[str, object],
    route: str,
    failures: int,
) -> None:
    """Fails when a base build that declares the relation fields stores an entity type's
    `aliases`, when one that declares none serves them without naming the key, when the
    refusal is asked of a base build that has no such field, or when anything is sent
    beside a base build that declares the vocabulary fields."""
    models = tmp_path / "server" / "identity" / "api" / "models_namespace_catalog.py"
    if declared is not None:
        models.parent.mkdir(parents=True)
        models.write_text(declared)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    aliases: list[tuple[str, str]] = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        if "aliases" in body:
            aliases.append(("call", build))
            return stored
        if build == "N":
            return {"entries": [{"name": "depends_on", "usage_notes": "", "transitive": False}]}
        named = {"usage_notes", "code_refs", "transitive", "names"} & set(body)
        return {"ignored_args": sorted(named)}

    def answer(build: str, _op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        if build == "N":
            return _ROLLOUT
        assert "aliases" in body
        aliases.append(("answer", build))
        return refused

    scenario.call = call  # type: ignore[method-assign]
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.vocabulary_fields_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert aliases == ([(route, "N-1")] if route else [])


_SET_ACCESS = "class CodeRepoSetAccessInput(BaseModel):\n    org: str\n"
_INHERITS = "    inherits_trunk_access: bool | None = None\n"
_NAMED = {"ignored_args": ["inherits_trunk_access"]}


@pytest.mark.parametrize(
    ("declared", "alone", "wrote", "applied", "failures"),
    [
        # A base build without the field refuses it alone and names it beside the access.
        pytest.param(_SET_ACCESS, 422, _NAMED, False, 0, id="base-without-the-field"),
        pytest.param(None, 422, _NAMED, False, 0, id="no-models"),
        # The field is declared by another model of the base build, not by set_access.
        pytest.param(
            _SET_ACCESS + "\n\nclass CodeRepoAddBranchInput(BaseModel):\n" + _INHERITS,
            422,
            _NAMED,
            False,
            0,
            id="another-model-declares-it",
        ),
        pytest.param(_SET_ACCESS, 200, _NAMED, False, 1, id="base-serves-it-alone"),
        pytest.param(_SET_ACCESS, 422, {}, False, 1, id="base-silent"),
        pytest.param(_SET_ACCESS, 422, _NAMED, True, 1, id="base-writes-the-value"),
        pytest.param(_SET_ACCESS + _INHERITS, 0, {}, False, 0, id="base-declares-it"),
    ],
)
def test_a_branch_s_trunk_readers_are_checked_as_the_base_build_declares_them(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    declared: str | None,
    alone: int,
    wrote: dict[str, object],
    applied: bool,
    failures: int,
) -> None:
    """Fails when a base build without the field serves it alone, names it nowhere or
    writes it beside an access change, or when anything is sent or written beside a base
    build whose set_access declares it."""
    models = tmp_path / "server" / "code" / "api" / "models_repos.py"
    if declared is not None:
        models.parent.mkdir(parents=True)
        models.write_text(declared)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.failures, scenario.ch_port = [], 1
    held = {"value": "0"}
    sent: list[tuple[str, str, frozenset[str]]] = []
    inserted: list[str] = []

    def answer(
        build: str, op: str, body: dict[str, object], token: str | None = None
    ) -> tuple[int, dict[str, object]]:
        assert (build, op, token is not None) == ("N-1", "code.repo.set_access", True)
        sent.append(("answer", build, frozenset(body) - {"org", "namespace"}))
        return alone, {}

    def call(
        build: str, op: str, body: dict[str, object], token: str | None = None
    ) -> dict[str, object]:
        assert (op, token is not None) == ("code.repo.set_access", True)
        sent.append(("call", build, frozenset(body) - {"org", "namespace"}))
        if build == "N" or applied:
            held["value"] = "1"
        return {"inherits_trunk_access": True} if build == "N" else wrote

    def sql(_port: int, query: str, params: dict[str, str] | None = None) -> str:
        if query.startswith("INSERT"):
            inserted.append(query)
            return ""
        assert params is not None and params["ns"].endswith("-1-0")
        return held["value"]

    scenario.answer = answer  # type: ignore[method-assign]
    scenario.call = call  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", sql)
    monkeypatch.setattr(mixed_version, "mint", lambda _org, namespace: f"token:{namespace}")
    scenario.branch_access_across()
    assert len(scenario.failures) == failures, scenario.failures
    if declared is not None and _INHERITS in declared.partition("\nclass CodeRepoAdd")[0]:
        assert (sent, inserted) == ([], [])
        return
    field, access = {"inherits_trunk_access"}, {"classification", "join_policy"}
    assert sent == [
        ("answer", "N-1", frozenset(field)),
        ("call", "N-1", frozenset(field | access)),
        ("call", "N", frozenset(field)),
    ]
    # A directory row and a registry row for each of the trunk and the branch.
    assert [q.split()[2] for q in inserted] == ["loom.namespaces", "loom.code_repos"] * 2


_CARD_TABLE = "284_knowledge_source_cards.sql"
_ARCHIVE_NAMED = {"ignored_args": ["archived_on", "preferred_sources"]}
_NOTHING_TO_CHANGE = (422, {"code": "BAD_CONFIG"})


@pytest.mark.parametrize(
    ("carried", "wrote", "refused", "route", "failures"),
    [
        # A base build with the card table stores the description and names the rest.
        pytest.param((_CARD_TABLE,), _ARCHIVE_NAMED, (200, {}), "call", 0, id="card-table"),
        pytest.param((_CARD_TABLE,), {}, (200, {}), "call", 1, id="card-table-silent"),
        # One without it knows no card field, so the write names nothing to change.
        pytest.param((), {}, _NOTHING_TO_CHANGE, "answer", 0, id="no-card-table"),
        pytest.param((), {}, (200, {}), "answer", 1, id="no-card-table-serves"),
        pytest.param(
            (), {}, (422, {"code": "VALIDATION_ERROR"}), "answer", 1, id="no-card-table-other"
        ),
        pytest.param(
            (_CARD_TABLE, "304_source_lifecycle.sql"), {}, (200, {}), "", 0, id="base-at-lifecycle"
        ),
    ],
)
def test_a_card_write_is_checked_as_the_base_build_holds_the_card_table(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    wrote: dict[str, object],
    refused: tuple[int, dict[str, object]],
    route: str,
    failures: int,
) -> None:
    """Fails when a base build with the card table stores a card write without naming
    the archive fields, when one without the table is asked for `ignored_args`, which
    its refusal does not carry, or answers the write with anything but 422 `BAD_CONFIG`,
    or when anything is sent beside a base build that carries the lifecycle migration."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    cards: list[tuple[str, dict[str, object]]] = []
    inserted: list[str] = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        if op == "knowledge.source.update":
            assert build == "N-1"
            cards.append(("call", body))
            return wrote
        return {"ignored_args": ["lifecycle"]} if build == "N-1" else {"archived_on": None}

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        if build == "N":
            assert op == "namespace.register"
            return _ROLLOUT
        assert op == "knowledge.source.update"
        cards.append(("answer", body))
        return refused

    scenario.call = call  # type: ignore[method-assign]
    scenario.answer = answer  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", lambda _port, query: inserted.append(query) or "")
    scenario.lifecycle_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert [how for how, _ in cards] == ([route] if route else [])
    for _, card in cards:
        # The write names card fields alone: the source row is stored before it.
        assert set(card) == {
            "org",
            "namespace",
            "name",
            "description",
            "archived_on",
            "preferred_sources",
        }
        assert len(inserted) == 1 and card["name"] in inserted[0]
    if not route:
        assert inserted == []


_TIER_FIELDS = ["tier", "tier_override_reason"]


@pytest.mark.parametrize(
    ("carried", "ignored", "answers", "shown", "failures"),
    [
        # Refused beside N-1, and once more until the fleet read drops N-1.
        pytest.param(
            (), _TIER_FIELDS, [_ROLLOUT, _ROLLOUT, (200, {})], "production", 0, id="waits"
        ),
        pytest.param((), ["tier"], [_ROLLOUT, (200, {})], "production", 1, id="n-1-names-one"),
        pytest.param((), _TIER_FIELDS, [(200, {})], "production", 1, id="stored-beside-n-1"),
        pytest.param(
            (), _TIER_FIELDS, [_ROLLOUT, (200, {})], "", 1, id="not-stored-once-n-1-stops"
        ),
        pytest.param(("424_knowledge_source_tier.sql",), [], [], "", 0, id="base-stores-one"),
    ],
)
def test_n_stores_no_source_tier_until_every_process_runs_the_migration(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    ignored: list[str],
    answers: list[tuple[int, dict[str, object]]],
    shown: str,
    failures: int,
) -> None:
    """Fails when N-1 stores a card write that sends `tier` and `tier_override_reason`
    without naming both in `ignored_args`, when N stores a source's tier beside a replica
    of a base build whose rewrite of the row drops it, when its refusal is not 503
    `OVERLOADED` `rollout_incomplete` with a 30-second retry, when it stores none once
    that replica stops, or when the source the check wrote is left active."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    queued, steps, inserted = list(answers), [], []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        assert (build, op, body["tier"]) == ("N", "knowledge.source.update", "production")
        return queued.pop(0) if len(queued) > 1 else queued[0]

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        if op == "knowledge.source.update":
            assert build == "N-1" and body["description"] and body["tier_override_reason"]
            assert body["tier"] == "production"
            steps.append("N-1")
            return {"ignored_args": ignored}
        assert (build, op) == ("N", "knowledge.source.inspect")
        return {"tier": shown} if "stop" in steps and shown else {}

    def sql(_port: int, query: str) -> str:
        inserted.append(json.loads(query.splitlines()[1]))
        return ""

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[dict-item]
        "N-1": SimpleNamespace(
            tree=tmp_path, stop=lambda: steps.append("stop"), start=lambda: steps.append("start")
        )
    }
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.call = call  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", sql)
    scenario.source_tier_across()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert steps == [] and inserted == []
        return
    assert steps == ["N-1", "stop", "start"]
    assert [row["active"] for row in inserted] == [True, False]
    assert clock.t <= mixed_version.REOPEN_WAIT_S + 2


_CHECKLIST = (422, {"code": "VALIDATION_FAILED", "reason": "checklist"})
_UNKNOWN_FIELD = (422, {"code": "VALIDATION_FAILED"})


@pytest.mark.parametrize(
    ("carried", "old", "failures"),
    [
        pytest.param((), _CHECKLIST, 0, id="n-1-ignores-the-fields"),
        pytest.param((), _UNKNOWN_FIELD, 1, id="n-1-refuses-the-fields"),
        pytest.param(("404_live_source_tier.sql",), _CHECKLIST, 0, id="base-stores-one"),
    ],
)
def test_n_stores_no_live_source_tier_until_every_process_runs_the_migration(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    old: tuple[int, dict[str, object]],
    failures: int,
) -> None:
    """Fails when N-1 answers a live source add that sends `tier` and
    `tier_override_reason` otherwise than the same add without them, or when N's tiered
    add is not refused with a 503 `OVERLOADED` `rollout_incomplete` beside N-1 and does
    not reach the checklist once N-1 stops."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in ("290_live_sources.sql", *carried):
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    steps: list[str] = []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        assert op == "live.source.add"
        steps.append(build)
        if build == "N-1":
            return old if "tier_override_reason" in body else _CHECKLIST
        if "tier" not in body or "stop" in steps:
            return _CHECKLIST
        return _ROLLOUT

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        assert (build, op) == ("N", "live.source.list")
        return {"sources": []}

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[dict-item]
        "N-1": SimpleNamespace(
            tree=tmp_path, stop=lambda: steps.append("stop"), start=lambda: steps.append("start")
        )
    }
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.call = call  # type: ignore[method-assign]
    scenario.live_tier_across()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert steps == []
        return
    assert steps == ["N-1", "N-1", "N", "N", "stop", "N", "start"]


_UNFURL = {"hosts": ["docs.example.com"]}
_BUSY = (503, {"code": "OVERLOADED", "retry_after_s": 30, "reason": "overloaded"})


@pytest.mark.parametrize(
    ("carried", "ignored", "answers", "shown", "failures"),
    [
        # Refused beside N-1, and once more until the fleet read drops N-1.
        pytest.param((), ["unfurl"], [_ROLLOUT, _ROLLOUT, (200, {})], True, 0, id="waits"),
        pytest.param((), [], [_ROLLOUT, (200, {})], True, 1, id="n-1-names-nothing"),
        pytest.param((), ["unfurl"], [(200, {})], True, 1, id="stored-beside-n-1"),
        pytest.param((), ["unfurl"], [_BUSY, (200, {})], True, 1, id="refused-otherwise"),
        pytest.param((), ["unfurl"], [_ROLLOUT, (200, {})], False, 1, id="not-stored-after"),
        pytest.param(("432_unfurl.sql",), [], [], False, 0, id="base-stores-one"),
    ],
)
def test_n_stores_no_unfurl_option_until_every_process_runs_the_migration(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    ignored: list[str],
    answers: list[tuple[int, dict[str, object]]],
    shown: bool,
    failures: int,
) -> None:
    """Fails when N-1 stores a card write that sends `unfurl` without naming it in
    `ignored_args`, when N stores an option beside N-1 or refuses it with anything but 503
    `OVERLOADED` `rollout_incomplete` with a 30-second retry, when it stores none once N-1
    stops, when the source the check wrote is left active, or when anything is sent beside
    a base build that carries the migration."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    queued, steps, inserted = list(answers), [], []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        assert (build, op, body["unfurl"]) == ("N", "knowledge.source.update", _UNFURL)
        return queued.pop(0) if len(queued) > 1 else queued[0]

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        if op == "knowledge.source.update":
            assert build == "N-1" and body["unfurl"] == _UNFURL and body["description"]
            steps.append("N-1")
            return {"ignored_args": ignored}
        assert (build, op) == ("N", "knowledge.source.inspect")
        return {"unfurl": _UNFURL} if "stop" in steps and shown else {}

    def sql(_port: int, query: str) -> str:
        inserted.append(json.loads(query.splitlines()[1]))
        return ""

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[dict-item]
        "N-1": SimpleNamespace(
            tree=tmp_path, stop=lambda: steps.append("stop"), start=lambda: steps.append("start")
        )
    }
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.call = call  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", sql)
    scenario.unfurl_option_across()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert steps == [] and inserted == []
        return
    assert steps == ["N-1", "stop", "start"]
    assert [row["active"] for row in inserted] == [True, False]
    assert clock.t <= mixed_version.REOPEN_WAIT_S + 2


@pytest.mark.parametrize(
    ("carried", "kept", "ignores", "failures"),
    [
        pytest.param((), True, True, [], id="carried"),
        pytest.param(
            (),
            False,
            True,
            [
                "N-1's metadata edit of a document keeps its quoted pages",
                "N reads the quoted page after N-1's metadata edit",
                "N-1's text write carries the quoted pages over text they are not bound to",
            ],
            id="metadata-edit-drops",
        ),
        pytest.param(
            (), True, False, ["N reads no quoted page over N-1's other text"], id="n-reads-them"
        ),
        pytest.param(("432_unfurl.sql",), True, True, [], id="base-stores-them"),
    ],
)
def test_n_1_carries_a_documents_quoted_pages_through_its_writes(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    kept: bool,
    ignores: bool,
    failures: list[str],
) -> None:
    """Fails when N-1's metadata edit drops a document's `unfurl_json` and the gate passes,
    when N reads sections N-1's text write carried over other text and the gate passes,
    or when anything is sent beside a base build that carries the migration. The store
    keeps each version's text, `unfurl_json` and hash; N reads the sections over the
    newest text (`Sections.from_json`), or, where it `ignores` none, every section the
    newest row holds."""
    from server.core.hashing import sha256_text
    from server.knowledge.domain.unfurl import Sections

    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    rows: list[dict[str, Any]] = []  # the document's versions, the newest last

    def stored(content: str, unfurl_json: str) -> dict[str, object]:
        rows.append(
            {
                "version": len(rows) + 1,
                "content": content,
                "unfurl_json": unfurl_json,
                "content_sha256": sha256_text(content),
            }
        )
        return {}

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        newest = rows[-1] if rows else {"content": "", "unfurl_json": ""}
        if op == "knowledge.get":
            assert build == "N"
            raw = str(newest["unfurl_json"])
            if not raw:
                return {}
            if ignores:
                sections = Sections.from_json(raw, str(newest["content"]))
                urls = [s.url for s in sections.sections] if sections is not None else []
            else:
                urls = [s["url"] for s in json.loads(raw)["sections"]]
            return {"unfurled": {"sections": [{"url": u} for u in urls]}}
        if op == "knowledge.add":  # a text write carries the column it does not know
            return stored(str(body["content"]), str(newest["unfurl_json"]))
        assert (build, op) == ("N-1", "knowledge.update_metadata")
        return stored(str(newest["content"]), str(newest["unfurl_json"]) if kept else "")

    def sql(_port: int, query: str, params: dict[str, str] | None = None) -> str:
        assert params is not None
        if query.startswith("INSERT"):  # the sections over the row N stored
            stored(str(rows[-1]["content"]), params["raw"])
            return ""
        newest = rows[-1]
        return json.dumps(
            {
                "version": str(newest["version"]),
                "unfurl_json": newest["unfurl_json"],
                "content_sha256": newest["content_sha256"],
            }
        )

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path)}  # type: ignore[dict-item]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.call = call  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", sql)
    scenario.unfurl_sections_across()
    assert scenario.failures == failures
    assert len(rows) == (0 if carried else 4)


_CLAIM = "knowledge.source.worker.claim"
_ASSIGN = "knowledge.source.worker_assign"


@pytest.mark.parametrize(
    "case",
    ["qualification_across", "put_dates_across", "put_batch_across", "api_version_hold_across"],
)
@pytest.mark.parametrize(
    ("claimed", "failures", "skipped", "turn"),
    [
        # A base build with no claim op serves no worker turn.
        pytest.param(404, 0, "N-1 serves no worker turn", [], id="no-claim-op"),
        # A claim it refuses another way is a failure, not a build without the op.
        pytest.param(403, 1, "", [], id="claim-refused"),
        pytest.param(
            {"server_features": ["contract_v2", "put_dates", "put_batch", "api_version_hold"]},
            0,
            "N-1 lists",
            [],
            id="base-knows",
        ),
        # One that serves the claim and lists none of the words is checked: the turn starts
        # with N's assignment, which this stub refuses.
        pytest.param({"server_features": []}, 1, "", [("N", _ASSIGN)], id="base-lists-neither"),
    ],
)
def test_a_worker_turn_is_not_checked_beside_a_base_build_that_serves_none(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    claimed: int | dict[str, object],
    failures: int,
    skipped: str,
    turn: list[tuple[str, str]],
) -> None:
    """Fails when a base build with no claim op fails the case, when N is asked to assign
    a source beside it, when a claim the base build refuses with another status is read
    as a build without the op, or when a base build that serves the claim and lists
    neither word is skipped."""
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "token")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(("N-1", "N"))  # type: ignore[assignment]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    asked: list[tuple[str, str]] = []

    def call(build: str, op: str, body: dict[str, object], _token: str) -> dict[str, object]:
        asked.append((build, op))
        if op == "knowledge.source.remove":
            raise AssertionError(f'head {op}: 404 {{"detail":{{"code":"NOT_FOUND"}}}}')
        if (build, op) == ("N", _ASSIGN):
            raise AssertionError(f'head {op}: 503 {{"detail":{{"code":"OVERLOADED"}}}}')
        assert (build, op) == ("N-1", _CLAIM)
        # A digest no source holds, so the base build's answer is `none`.
        assert body["profile_digests"] == ["0" * 64] and body["readers"] == ["pages"]
        if isinstance(claimed, int):
            raise AssertionError(f'base {op}: {claimed} {{"detail":"refused"}}')
        return claimed

    scenario.call = call  # type: ignore[method-assign]
    getattr(scenario, case)()
    assert len(scenario.failures) == failures, scenario.failures
    # N is asked for the turn's calls alone, then for the source's removal, which finds none.
    assert asked == [("N-1", _CLAIM), *turn, ("N", "knowledge.source.remove")]
    out = capsys.readouterr().out
    assert (skipped in out) if skipped else ("skip" not in out)


_COMMIT = "knowledge.source.worker.commit"
_INSPECT = "knowledge.source.inspect"
_FEATURES = ["contract_v2", "contract_declared"]
_REVISION = hashlib.sha256(b"mixed-version revision").hexdigest()


def _worker_scenario(
    monkeypatch: pytest.MonkeyPatch, answer: Any
) -> tuple[Any, list[tuple[str, str, dict[str, Any]]]]:
    """A scenario whose calls `answer(build, op, body)` answers, and the calls it made."""
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "token")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = dict.fromkeys(("N-1", "N"))  # type: ignore[assignment]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def call(build: str, op: str, body: dict[str, Any], _token: str) -> Any:
        calls.append((build, op, body))
        return answer(build, op, body)

    scenario.call = call  # type: ignore[method-assign]
    return scenario, calls


def _links(features: list[str] | None, wrong: str) -> Any:
    """The answers of a base build listing `features` (None: no claim op) and of N to
    `link_pattern_across`, but for the one named `wrong`."""
    stored: dict[str, Any] = {}

    def answer(build: str, op: str, body: dict[str, Any]) -> Any:
        if op == _CLAIM and build == "N-1":
            if features is None:
                raise AssertionError(f'base {op}: 404 {{"detail":"Not Found"}}')
            return {"status": "none", "server_features": features}
        if op == _CLAIM:
            return {
                "status": "claimed",
                "claim": "c",
                "server_features": [*_FEATURES, "link_patterns"],
            }
        if op == _COMMIT and build == "N-1":
            ignored = [] if wrong == "base_stores" else ["link_pattern", "link_pattern_check"]
            return {"status": "ok", "ignored_args": ignored, "qualification": "stored"}
        if op == _COMMIT:
            stored["pattern"] = body["link_pattern"]
            return {"status": "ok", "qualification": "stored"}
        if op == _INSPECT:
            shown = {"pattern": stored["pattern"], "proven": True} if stored else None
            if wrong == "shown_early":
                shown = {"pattern": body["name"], "proven": False}
            return {"contract": {"link_pattern": shown}}
        return {}

    return answer


@pytest.mark.parametrize(
    ("features", "wrong", "failures", "skipped"),
    [
        pytest.param(_FEATURES, "", 0, "", id="checked"),
        pytest.param(_FEATURES, "base_stores", 1, "", id="base-names-neither-field"),
        pytest.param(_FEATURES, "shown_early", 2, "", id="n-shows-a-dropped-pattern"),
        pytest.param(None, "", 0, "serves no worker turn", id="no-claim-op"),
        pytest.param(["contract_declared"], "", 0, "stores no report", id="base-stores-none"),
        pytest.param([*_FEATURES, "link_patterns"], "", 0, "N-1 lists", id="base-knows"),
    ],
)
def test_link_pattern_across_checks_what_each_build_answers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    features: list[str] | None,
    wrong: str,
    failures: int,
    skipped: str,
) -> None:
    """Fails when a base build that stores the link fields it does not know, or an N that
    shows a pattern the base build dropped, passes the case, or when a base build that
    cannot answer it is checked."""
    scenario, calls = _worker_scenario(monkeypatch, _links(features, wrong))
    scenario.link_pattern_across()
    assert len(scenario.failures) == failures, scenario.failures
    out = capsys.readouterr().out
    assert (skipped in out) if skipped else ("skip" not in out)
    if not skipped:
        commits = [(build, body) for build, op, body in calls if op == _COMMIT]
        assert [build for build, _ in commits] == ["N-1", "N"]
        assert all(body["link_pattern_check"]["outcome"] == "passed" for _, body in commits)


def _revisions(features: list[str] | None, wrong: str) -> Any:
    """The answers of a base build listing `features` (None: no claim op) and of N to
    `revision_turn_across`, but for the one named `wrong`."""
    recorded: list[str] = []

    def answer(build: str, op: str, body: dict[str, Any]) -> Any:
        if op == _CLAIM and body["profile_digests"] == ["0" * 64]:
            if features is None:
                raise AssertionError(f'base {op}: 404 {{"detail":"Not Found"}}')
            return {"status": "none", "server_features": features}
        if op == _CLAIM:
            held = body["profile_digests"][0]
            binds = build == "N" or wrong == "base_binds"
            qualify = {"stage": "live", "reason": "request", "revision": True} if binds else {}
            digest = _REVISION if binds else held
            return {
                "status": "claimed",
                "claim": f"{build}-claim",
                "source": {"profile_digest": digest, "qualify": qualify},
            }
        if op == _COMMIT and build == "N-1" and "revision_contract" in body:
            if wrong == "base_ignores":
                return {"status": "ok", "ignored_args": ["revision_contract"]}
            reply = {"code": "UNKNOWN_ARGUMENT", "did_you_mean": {"revision_contract": "contract"}}
            raise AssertionError(f"base {op}: 422 {json.dumps({'detail': reply})}")
        if op == _COMMIT and build == "N-1":
            return {
                "status": "ok",
                "qualification": "other_digest" if body.get("qualification") else "",
            }
        if op == _COMMIT:
            recorded.append(body["revision_contract"]["data_sets"][0]["name"])
            return {"status": "ok", "qualification": "stored_revision"}
        if op == _INSPECT:
            qualification = {"stage": "live"} if recorded or wrong == "base_ignores" else None
            return {
                "contract": {"revision": {"spec_digest": _REVISION, "qualification": qualification}}
            }
        return {}

    return answer


@pytest.mark.parametrize(
    ("features", "wrong", "failures", "skipped"),
    [
        pytest.param(_FEATURES, "", 0, "", id="checked"),
        pytest.param(_FEATURES, "base_ignores", 2, "", id="base-serves-revision-contract"),
        pytest.param(_FEATURES, "base_binds", 1, "", id="base-binds-the-revision"),
        pytest.param(None, "", 0, "serves no worker turn", id="no-claim-op"),
        pytest.param(["contract_v2"], "", 0, "no contract_declared", id="base-declares-none"),
        pytest.param([*_FEATURES, "link_patterns"], "", 0, "link_patterns", id="base-knows"),
    ],
)
def test_revision_turn_across_checks_what_each_build_answers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    features: list[str] | None,
    wrong: str,
    failures: int,
    skipped: str,
) -> None:
    """Fails when a base build that serves `revision_contract`, or binds a turn to a
    revision it does not know, passes the case, when the case does not end with N
    recording the revision's report on the turn it binds again, or when a base build that
    cannot answer it is checked."""
    scenario, calls = _worker_scenario(monkeypatch, _revisions(features, wrong))
    scenario.revision_turn_across()
    assert len(scenario.failures) == failures, scenario.failures
    out = capsys.readouterr().out
    assert (skipped in out) if skipped else ("skip" not in out)
    if not skipped:
        claims = [
            build for build, op, body in calls if op == _CLAIM and len(body["profile_digests"]) == 2
        ]
        assert claims == ["N-1", "N", "N"]
        assert calls[-2][:2] == ("N", _COMMIT) and calls[-2][2]["claim"] == "N-claim"
    assert calls[-1][:2] == ("N", "knowledge.source.remove")


_SEARCH_WITH_PHRASE = "    phrase: str | None = None\n"
_SEARCH_WITH_FILTERS = "    contains: LiteralText = None\n"
_FILTERS_SKIP = {
    "coverage": {"legs": [{"leg": "memory", "state": "skipped", "reason": "filtered_out"}]}
}
_FILTERS_IGNORED = {"ignored_args": ["contains", "match", "uri_prefix"]}
_PHRASE_OFFERED = {"ignored_args": ["phrase"], "did_you_mean": {"phrase": "contains"}}
_PHRASE_IGNORED = {"ignored_args": ["phrase"]}


@pytest.mark.parametrize(
    ("declared", "filters_answer", "phrase_answer", "failures"),
    [
        # A base build with `phrase` and no literal filter reads it.
        pytest.param(_SEARCH_WITH_PHRASE, _FILTERS_IGNORED, {}, 0, id="reads-phrase"),
        pytest.param(_SEARCH_WITH_PHRASE, _FILTERS_IGNORED, _PHRASE_IGNORED, 1, id="drops-phrase"),
        # One with neither has no field for it, and names the key.
        pytest.param("", _FILTERS_IGNORED, _PHRASE_IGNORED, 0, id="no-phrase-field"),
        pytest.param("", _FILTERS_IGNORED, {}, 1, id="no-phrase-field-silent"),
        pytest.param(
            _SEARCH_WITH_FILTERS, _FILTERS_SKIP, _PHRASE_OFFERED, 0, id="base-knows-the-filters"
        ),
    ],
)
def test_phrase_is_checked_as_the_base_build_declares_it(
    tmp_path,
    declared: str,
    filters_answer: dict[str, object],
    phrase_answer: dict[str, object],
    failures: int,
) -> None:
    """Fails when a base build that declares `phrase` does not read it, or when one that
    declares neither `phrase` nor the literal filters serves it without naming it."""
    models = tmp_path / "server" / "memory" / "api" / "models_loom_search.py"
    models.parent.mkdir(parents=True)
    models.write_text(declared)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        assert op == "search.query"
        if "phrase" in body:
            return _PHRASE_OFFERED if build == "N" else phrase_answer
        return _FILTERS_SKIP if build == "N" else filters_answer

    async def not_applied(field: str, _send: object) -> bool:
        return field == "contains"

    scenario.call = call  # type: ignore[method-assign]
    scenario.not_applied = not_applied  # type: ignore[method-assign]
    scenario.literal_filters_across()
    assert len(scenario.failures) == failures, scenario.failures


_NEWEST = {"knowledge": {"results": [{"source_uri": f"gate://filters/{d}"} for d in (12, 11, 10)]}}
_ON_QUERY = (422, {"errors": [{"loc": ["query"]}]})
_UNKNOWN_SOURCE = (422, {"reason": "unknown_source"})
_LEXICAL = {"applied": [{"field": "search_mode", "served": "lexical"}]}
# What a build answers to each call of `search_filters_across`, by `_asked`: an answer, or
# a (status, detail) refusal. N's, and a base build's without the fields.
_HEAD = {
    "sources": _UNKNOWN_SOURCE,
    "hybrid": _LEXICAL,
    "wordless": _NEWEST,
    "page:ferrule": _NEWEST,
    "page:": _NEWEST,
}
_BASE = {
    "sources": {"ignored_args": ["sources"]},
    "hybrid": (422, {"code": "ORDER_RECENT_NEEDS_LEXICAL"}),
    "wordless": _ON_QUERY,
    "page:ferrule": {"abstain_code": "page_expired", "knowledge": {"results": []}},
    "page:": _ON_QUERY,
}


def _asked(body: dict[str, object]) -> str:
    """Which call of `search_filters_across` `body` is: a page (by its query), a search
    naming a source, a hybrid search by date or a listing with no word."""
    if "page" in body:
        return f"page:{body['query']}"
    if "sources" in body:
        return "sources"
    return "hybrid" if "search_mode" in body else "wordless"


@pytest.mark.parametrize(
    ("declared", "base", "failures"),
    [
        pytest.param("", _BASE, 0, id="base-without-the-fields"),
        pytest.param(
            "class SearchInput:\n    sources: list[SourceName]\n",
            _HEAD,
            0,
            id="base-knows-the-fields",
        ),
        pytest.param("", {**_BASE, "sources": {}}, 1, id="base-drops-sources-silently"),
        pytest.param("", {**_BASE, "page:": _NEWEST}, 1, id="base-serves-a-wordless-page"),
        pytest.param("", {**_BASE, "page:ferrule": _NEWEST}, 1, id="base-serves-a-date-page"),
    ],
)
def test_the_search_filters_are_checked_as_the_base_build_declares_them(
    tmp_path, declared: str, base: dict[str, object], failures: int
) -> None:
    """Fails when a base build that declares the search filters is held to a build
    without them, or one without them is not checked for naming `sources` in
    `ignored_args`, refusing an empty query, and answering N's page of a search by date
    `page_expired` and of a listing with no word on `query`."""
    models = tmp_path / "server" / "memory" / "api" / "models_loom_search.py"
    models.parent.mkdir(parents=True)
    models.write_text(declared)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}

    def answered(build: str, op: str, body: dict[str, object]) -> object:
        if op == "knowledge.add":
            return {}
        if build == "N" and body.get("top_k") == 1:
            # The first page of a listing names its next page, sent with its query.
            arguments = {"page": "page/x@0", "query": body["query"]}
            return {
                **_NEWEST,
                "knowledge": {**_NEWEST["knowledge"], "cut": {"next": {"arguments": arguments}}},
            }
        return (_HEAD if build == "N" else base)[_asked(body)]

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        out = answered(build, op, body)
        if isinstance(out, tuple):
            raise AssertionError(f"{build} {op}: {out[0]}")
        assert isinstance(out, dict)
        return out

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        out = answered(build, op, body)
        return out if isinstance(out, tuple) else (200, {})

    async def not_applied(field: str, _send: object) -> bool:
        return field == "sources"

    scenario.call = call  # type: ignore[method-assign]
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.not_applied = not_applied  # type: ignore[method-assign]
    scenario.search_filters_across()
    assert len(scenario.failures) == failures, scenario.failures


_SEARCH_WITH_NAMESPACES = "    namespaces: NamedNamespaces = Field(default_factory=list)\n"
_NAMED_READ = {"namespaces_unread_count": 1}
_NAMED_IGNORED = {
    "ignored_args": ["namespaces", "session_ids", "source_classes", "formats", "block_types"]
}


@pytest.mark.parametrize(
    ("declared", "base_answer", "failures"),
    [
        pytest.param("", _NAMED_IGNORED, 0, id="base-ignores-them"),
        # A base build without the fields that answers a count, or filters silently.
        pytest.param("", {**_NAMED_IGNORED, **_NAMED_READ}, 1, id="base-counts"),
        pytest.param("", {"ignored_args": ["namespaces"]}, 1, id="base-filters-silently"),
        pytest.param(_SEARCH_WITH_NAMESPACES, _NAMED_READ, 0, id="base-knows-them"),
        pytest.param(_SEARCH_WITH_NAMESPACES, _NAMED_IGNORED, 1, id="base-knows-but-ignores"),
    ],
)
def test_a_named_set_is_checked_as_the_base_build_declares_it(
    tmp_path, declared: str, base_answer: dict[str, object], failures: int
) -> None:
    """Fails when a base build that declares `namespaces` is not held to N's answer, or
    one that does not is let through without naming the named set and every document
    filter in `ignored_args`, or with a count it cannot have made."""
    models = tmp_path / "server" / "memory" / "api" / "models_loom_search.py"
    models.parent.mkdir(parents=True)
    models.write_text(declared)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        assert op == "search.query" and body["namespaces"][0] == "mixed"  # type: ignore[index]
        return _NAMED_READ if build == "N" else base_answer

    async def not_applied(field: str, _send: object) -> bool:
        return field == "namespaces"

    scenario.call = call  # type: ignore[method-assign]
    scenario.not_applied = not_applied  # type: ignore[method-assign]
    scenario.named_namespaces_across()
    assert len(scenario.failures) == failures, scenario.failures


_RECHECK_IGNORED = {"ignored_args": ["recheck_permissions"]}


@pytest.mark.parametrize(
    ("declared", "old", "sdk_raises", "failures"),
    [
        pytest.param("", _RECHECK_IGNORED, True, 0, id="older"),
        # Silent on both ops, over HTTP and loom_op.
        pytest.param("", {}, True, 4, id="silent"),
        pytest.param("", _RECHECK_IGNORED, False, 1, id="sdk-takes-the-answer"),
        pytest.param("    recheck_permissions: int = 0\n", {}, False, 0, id="base-knows-the-field"),
    ],
)
def test_each_build_applies_a_recheck_or_names_it_in_ignored_args(
    tmp_path, declared: str, old: dict[str, object], sdk_raises: bool, failures: int
) -> None:
    """Fails when a base build that serves `recheck_permissions` unread on either search
    op, over HTTP or MCP's `loom_op`, without naming it passes the gate, or when the
    Python SDK takes such an answer as a recheck."""
    models = tmp_path / "server" / "memory" / "api" / "models_loom_search.py"
    models.parent.mkdir(parents=True)
    models.write_text(declared)
    sent: list[tuple[str, str, dict[str, object]]] = []

    def answer(build: str) -> dict[str, object]:
        return {"results": [], **(old if build == "N-1" else {})}

    def replica(build: str) -> SimpleNamespace:
        def mcp(_token: str, method: str, params: dict) -> dict[str, object]:
            assert (method, params["name"]) == ("tools/call", "loom_op")
            sent.append((build, params["arguments"]["op"], params["arguments"]["arguments"]))
            return {"isError": False, "structuredContent": answer(build)}

        return SimpleNamespace(tree=tmp_path, mcp=mcp)

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        sent.append((build, op, body))
        return answer(build)

    # Each op the Python SDK is asked for, with the recheck it sends.
    sdk: list[tuple[str, object]] = []

    async def record(op: str, recheck: object) -> None:
        sdk.append((op, recheck))

    agent = SimpleNamespace(
        client=SimpleNamespace(
            search=SimpleNamespace(
                query=lambda body: record("search.query", body["recheck_permissions"])
            )
        ),
        knowledge=SimpleNamespace(
            search=lambda _query, **kw: record("knowledge.search", kw["recheck_permissions"])
        ),
    )

    async def not_applied(field: str, send: Callable[[Any], Awaitable[object]]) -> bool:
        assert field == "recheck_permissions"
        await send(agent)
        return sdk_raises

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": replica("N-1"), "N": replica("N")}  # type: ignore[dict-item]
    scenario.org, scenario.token, scenario.failures = "org", "token", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.call = call  # type: ignore[method-assign]
    scenario.not_applied = not_applied  # type: ignore[method-assign]
    scenario.recheck_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert sorted({op for _, op, _ in sent}) == ["knowledge.search", "search.query"]
    assert len(sent) == 8 and all(body["recheck_permissions"] == 3 for *_, body in sent)
    # The SDK is asked for both ops, the second only once the first raised.
    asked = [] if declared else ["search.query", "knowledge.search"][: 2 if sdk_raises else 1]
    assert sdk == [(op, 3) for op in asked]


_CHECKED = {"label_checked": True}


@pytest.mark.parametrize(
    ("base_knows", "base_answer", "stored", "failures"),
    [
        pytest.param(False, {"ignored_args": ["labels"]}, True, 0, id="names-labels"),
        pytest.param(False, {}, True, 1, id="drops-labels-silently"),
        pytest.param(False, {"ignored_args": ["labels"]}, False, 1, id="write-lost"),
        pytest.param(True, _CHECKED, True, 0, id="base-labels-writes"),
        pytest.param(True, {"ignored_args": ["labels"]}, True, 1, id="base-ignores-its-field"),
    ],
)
def test_a_labelled_write_is_checked_as_the_base_build_declares_it(
    tmp_path,
    base_knows: bool,
    base_answer: dict[str, object],
    stored: bool,
    failures: int,
) -> None:
    """Fails when N does not compute the label of a write that declares `labels`, when a
    base build that does not label writes drops the field without naming it or loses the
    write, or when one that labels writes does not answer as N does."""
    if base_knows:
        models = tmp_path / "server" / "memory" / "api" / "models_labels.py"
        models.parent.mkdir(parents=True)
        models.write_text("")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    values: dict[object, object] = {}

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        if op == "memory.get":
            return {"value": values.get(body["memory_key"])}
        assert op == "memory.set" and body["labels"] == []
        if build == "N" or stored:
            values[body["memory_key"]] = body["value"]
        return _CHECKED if build == "N" else base_answer

    async def not_applied() -> bool:
        return True

    scenario.call = call  # type: ignore[method-assign]
    scenario.labels_not_applied = not_applied  # type: ignore[method-assign]
    scenario.write_labels_across()
    assert len(scenario.failures) == failures, scenario.failures


_ADD_WITH_OUTCOME = "    outcome: Outcome | None = None\n"
_WHOLE = (True, True, True)


@pytest.mark.parametrize(
    ("declared", "unstored", "published", "failures"),
    [
        # A base build that answers `outcome` writes a whole publication, as N does.
        pytest.param(_ADD_WITH_OUTCOME, None, _WHOLE, 0, id="answers-outcome"),
        pytest.param(_ADD_WITH_OUTCOME, None, (True, False, True), 2, id="answers-outcome-torn"),
        # One that does not gives the helper no revision: its part is refused, on N alone.
        pytest.param("", ("unknown", True), _WHOLE, 0, id="no-outcome"),
        pytest.param(None, ("unknown", True), _WHOLE, 0, id="no-models"),
        pytest.param("", ("stored", True), _WHOLE, 1, id="no-outcome-part-taken"),
        pytest.param("", ("unknown", False), _WHOLE, 1, id="no-outcome-set-read"),
        pytest.param("", ("unknown", True), (False, True, True), 1, id="no-outcome-n-torn"),
    ],
)
def test_a_publication_is_checked_as_the_base_build_answers_a_document_write(
    tmp_path,
    declared: str | None,
    unstored: tuple[str, bool] | None,
    published: tuple[bool, bool, bool],
    failures: int,
) -> None:
    """Fails when a base build that answers `outcome` leaves a set torn, or when the
    helper takes a part from one that answers none, or N reads that set."""
    if declared is not None:
        models = tmp_path / "server" / "knowledge" / "api" / "models_knowledge.py"
        models.parent.mkdir(parents=True)
        models.write_text(declared)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.failures = []
    asked: list[tuple[str, ...]] = []

    async def published_across(writer: str, reader: str) -> tuple[bool, bool, bool]:
        asked.append((writer, reader))
        return published

    async def unstored_across() -> tuple[str, bool]:
        asked.append(("unstored",))
        assert unstored is not None
        return unstored

    scenario.published_across = published_across  # type: ignore[method-assign]
    scenario.unstored_across = unstored_across  # type: ignore[method-assign]
    scenario.publication_across()
    assert len(scenario.failures) == failures, scenario.failures
    first = ("unstored",) if unstored else ("N-1", "N")
    assert asked == [first, ("N", "N-1")]


@pytest.mark.parametrize(
    ("refused", "marker", "expected"),
    [
        pytest.param("unknown", None, ("unknown", True), id="refused-and-absent"),
        pytest.param("conflict", None, ("conflict", True), id="refused-otherwise"),
        pytest.param("", None, ("stored", True), id="part-taken"),
        pytest.param("unknown", object(), ("unknown", False), id="set-read"),
    ],
)
def test_a_part_the_base_build_answers_is_read_by_the_outcome_the_helper_names(
    monkeypatch: pytest.MonkeyPatch, refused: str, marker: object, expected: tuple[str, bool]
) -> None:
    """Fails when the gate reads a part the helper took as refused, or a refusal as any
    other than the one the helper names, or a set N reads as absent."""
    monkeypatch.syspath_prepend(str(mixed_version.ROOT / "sdk" / "python"))
    import loom

    urls = {"N-1": "http://base", "N": "http://head"}
    sent: list[tuple[str, str, str]] = []

    class Publication:
        def __init__(self, url: str, publication_id: str) -> None:
            self.url, self.id = url, publication_id

        async def add(self, uri: str, text: str) -> None:
            sent.append((self.url, self.id, uri))
            assert self.url == urls["N-1"] and text
            if refused:
                raise loom.PublicationError(uri, refused)

        async def read(self) -> object:
            sent.append((self.url, self.id, "read"))
            assert self.url == urls["N"]
            return marker

    class Agent:
        def __init__(self, *, base_url: str, api_key: str, **ident: str) -> None:
            assert (api_key, ident) == ("token", {"org": "org", "namespace": "mixed"})
            self.url = base_url

        async def __aenter__(self) -> Agent:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        def publication(self, publication_id: str) -> Publication:
            return Publication(self.url, publication_id)

    monkeypatch.setattr(loom, "Agent", Agent)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {label: SimpleNamespace(url=url) for label, url in urls.items()}  # type: ignore[misc]
    scenario.ident, scenario.token = {"org": "org", "namespace": "mixed"}, "token"
    assert mixed_version.asyncio.run(scenario.unstored_across()) == expected
    assert sent == [
        ("http://base", "gate-n-1", "gate://gate-n-1/a"),
        ("http://head", "gate-n-1", "read"),
    ]


def test_the_head_build_serves_the_outline_from_a_position() -> None:
    """Fails when the gate misses the head tree's outline input taking the resume fields,
    so a later base build that ships them is checked as one that ignores them."""
    assert mixed_version.outline_resumes(mixed_version.ROOT)


@pytest.mark.parametrize(
    ("models_line", "resumes"),
    [
        ("class KnowledgeOutlineInput(PerItemInput, ReplyResume):\n", True),
        ("class KnowledgeOutlineInput(PerItemInput):\n", False),
        (None, False),
    ],
    ids=["resume-among-bases", "no-resume", "no-models-file"],
)
def test_a_base_build_serves_the_outline_from_a_position_once_its_input_resumes(
    tmp_path, models_line: str | None, resumes: bool
) -> None:
    """Fails when the gate reads the order of the outline input's bases, or a tree without
    the knowledge models, as anything but whether the input takes the resume fields."""
    if models_line is not None:
        models = tmp_path / "server" / "knowledge" / "api" / "models_knowledge.py"
        models.parent.mkdir(parents=True)
        models.write_text(models_line)
    assert mixed_version.outline_resumes(tmp_path) is resumes


@pytest.mark.parametrize(
    ("statuses", "base_knows", "failures"),
    [
        pytest.param({"N": [200, 429], "N-1": [200, 200, 200]}, False, 0, id="base-ignores"),
        pytest.param({"N": [200, 200], "N-1": [200, 200, 200]}, False, 1, id="n-admits"),
        pytest.param({"N": [404, 429], "N-1": [404, 404, 404]}, False, 0, id="absent-key"),
        pytest.param({"N": [200, 429], "N-1": [200, 429, 429]}, False, 1, id="base-refuses"),
        pytest.param({"N": [401, 429], "N-1": [200, 403, 200]}, False, 2, id="not-served"),
        pytest.param({}, True, 0, id="base-knows-the-quota"),
    ],
)
def test_a_bot_quota_n_stores_binds_on_n_and_no_base_build_reads_it(
    tmp_path, monkeypatch: pytest.MonkeyPatch, statuses: dict, base_knows: bool, failures: int
) -> None:
    """Fails when N serves a bot past its daily requests or a base build that does not
    know the quota refuses it; a base build that carries the quota is not asked."""
    import httpx

    if base_knows:
        module = tmp_path / "server" / "core" / "bot_quota.py"
        module.parent.mkdir(parents=True)
        module.write_text("")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[assignment]
        "N-1": SimpleNamespace(tree=tmp_path, url="http://base"),
        "N": SimpleNamespace(url="http://head"),
    }
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    admin: list[tuple[str, str, dict]] = []

    def call(build: str, op: str, body: dict, _token: str | None = None) -> dict:
        admin.append((build, op, body))
        return {}

    left = {
        "http://head": list(statuses.get("N", [])),
        "http://base": list(statuses.get("N-1", [])),
    }

    def post(url: str, **_k: object) -> httpx.Response:
        status = left[url.removesuffix("/v1/memory.get")].pop(0)
        return httpx.Response(status, json={"detail": {"reason": "bot_daily_requests"}})

    scenario.call = call  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version.httpx, "post", post)
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_k: "token")
    scenario.bot_quota_across()
    assert len(scenario.failures) == failures
    if base_knows:
        assert admin == []
        return
    assert [op for _, op, _ in admin] == [
        "admin/bots.create",
        "admin/ratelimit.set",
        "admin/ratelimit.set",
        "admin/bots.disable",
    ]
    assert admin[1][2]["daily_requests"] == 1 and admin[2][2]["clear"] is True
    assert left == {"http://head": [], "http://base": []}


@pytest.mark.parametrize(
    ("taken", "revoke", "failures"),
    [
        # Taken until N-1's revocation list reads N's revocation.
        pytest.param([True, True, False], 200, 0, id="refused-within-the-refresh"),
        pytest.param([True], 200, 1, id="still-taken-past-the-refresh"),
        pytest.param([False], 200, 1, id="refused-before-the-revoke"),
        pytest.param([True], 404, 1, id="not-revoked"),
    ],
)
def test_a_consent_revoked_on_n_ends_its_tokens_on_n_1_within_the_refresh(
    monkeypatch: pytest.MonkeyPatch, taken: list[bool], revoke: int, failures: int
) -> None:
    """Fails when N-1 does not take the token whose parents name the seeded consent, N
    does not revoke the consent for the person's session, or N-1 still takes the token
    `effective_within_s` and REVOCATION_WAIT_S after the revoke. The last of `taken`
    repeats."""
    import json

    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    minted: dict[str, dict[str, object]] = {}

    def mint(*_a: object, **kw: object) -> str:
        name = "session" if kw.get("session_id") else "held"
        minted[name] = kw
        return name

    inserted: list[str] = []
    monkeypatch.setattr(mixed_version, "mint", mint)
    monkeypatch.setattr(mixed_version, "sql", lambda _port, query: inserted.append(query) or "")
    answers, sent = list(taken), {}

    def get(url: str, **kw: object) -> SimpleNamespace:
        assert (url, kw["headers"]) == ("http://n-1/v1/whoami", {"Authorization": "Bearer held"})
        value = answers.pop(0) if len(answers) > 1 else answers[0]
        return SimpleNamespace(status_code=200, json=lambda: {"authenticated": value})

    def post(url: str, **kw: object) -> SimpleNamespace:
        sent.update(kw, url=url)
        body = {"revoked": True, "effective_within_s": 30} if revoke == 200 else {}
        return SimpleNamespace(status_code=revoke, json=lambda: body)

    monkeypatch.setattr(mixed_version.httpx, "get", get)
    monkeypatch.setattr(mixed_version.httpx, "post", post)
    scenario = object.__new__(mixed_version.Scenario)
    n = SimpleNamespace(url="http://n")
    scenario.builds = {"N-1": SimpleNamespace(url="http://n-1"), "N": n}  # type: ignore[dict-item]
    scenario.new = n  # type: ignore[assignment]
    scenario.org, scenario.ch_port, scenario.failures = "org", 0, []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.consent_revoke_across()
    assert len(scenario.failures) == failures, scenario.failures
    row = json.loads(inserted[0].split("\n", 1)[1])
    assert (row["org"], row["person_id"], row["ns_roles"]) == (
        "org",
        "consent@example.com",
        [["mixed", "viewer"]],
    )
    assert minted["held"]["parents"] == [row["consent_id"]]
    assert sent["url"] == "http://n/v1/delegation.revoke"
    assert sent["json"] == {"org": "org", "consent_id": row["consent_id"]}
    assert sent["headers"] == {"Authorization": "Bearer session"}
    assert clock.t <= 30 + mixed_version.REVOCATION_WAIT_S + 2


class _GroupConsentWorld:
    """N and N-1 as `group_consent_across` reaches them: N's set and exchange while N-1
    serves and once it stops, and the revoke after. `served` makes N set the consent while
    N-1 still serves."""

    def __init__(self, *, issued: dict[str, object], served: bool = False) -> None:
        self.issued, self.served = issued, served
        self.base_live, self.adopted, self.steps = True, False, []
        self.exchanges: list[dict[str, str]] = []
        self.rows: list[str] = []

    def post(self, url: str, **kw: object) -> SimpleNamespace:
        import jwt

        headers: dict[str, str] = {}
        status: int
        body: dict[str, object]
        if url == "http://n/v1/delegation.admin_consent.set":
            self.steps.append("set")
            if not self.adopted:
                self.adopted = True  # the override lands after the first answer
                status, body = 403, {"detail": {"reason": "delegation_disabled"}}
            elif self.base_live and not self.served:
                refusal = {"reason": "rollout_incomplete", "retry_after_s": 30}
                status, body = 503, {"detail": refusal}
            else:
                status, body = 200, {"consent": {"consent_id": "c" * 32}, "created": True}
        elif url == "http://n/oauth/token":
            self.exchanges.append(kw["data"])  # type: ignore[arg-type]
            if self.base_live:
                status, body = 503, {"error": "temporarily_unavailable"}
                headers["Retry-After"] = "30"
            else:
                token = jwt.encode(self.issued, "k" * 32, algorithm="HS256")
                status, body = 200, {"access_token": token}
        elif url.endswith("/admin/bots.create"):
            status, body = 200, {"private_key_pem": "pem"}
        elif url == "http://n/v1/delegation.admin_consent.revoke":
            self.steps.append("revoke")
            status, body = 200, {"revoked": True}
        else:
            raise AssertionError(url)
        return SimpleNamespace(status_code=status, json=lambda: body, headers=headers)


@pytest.mark.parametrize(
    ("carried", "issued", "served", "failures"),
    [
        pytest.param((), {"delegation_group": "gate-team"}, False, 0, id="across"),
        pytest.param((), {"delegation_group": "gate-team"}, True, 1, id="set-beside-n-1"),
        pytest.param((), {"sub": "bea@example.com"}, False, 1, id="no-group-claim"),
        pytest.param(("351_group_consents.sql",), {}, False, 0, id="base-carries-it"),
    ],
)
def test_a_group_consent_and_its_exchange_wait_for_the_fleet(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    issued: dict[str, object],
    served: bool,
    failures: int,
) -> None:
    """Fails when N sets a group consent or serves a person-assertion exchange beside N-1,
    which reads a group consent's row as a person's own, or when N issues no token naming
    the group once N-1 stops. Delegation is turned on only for the check, the consent is
    revoked and N-1 starts again before the override is cleared, and nothing is asked
    beside a base build that carries the group consents migration."""
    import sys

    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    world = _GroupConsentWorld(issued=issued, served=served)
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", lambda *a, **kw: f"{a[3] if len(a) > 3 else ''}")
    monkeypatch.setattr(mixed_version, "sql", lambda _port, query: world.rows.append(query) or "")
    monkeypatch.setattr(mixed_version.httpx, "post", world.post)

    class Login:
        def __init__(self, *_a: object, **_kw: object) -> None:
            pass

        def client_assertion(self) -> str:
            return "client"

        def person_assertion(self, email: str) -> str:
            return f"person:{email}"

    monkeypatch.setitem(sys.modules, "loom.machine", SimpleNamespace(MachineLogin=Login))

    def stop() -> None:
        world.base_live = False
        world.steps.append("stop")

    def call(_build: str, op: str, body: dict[str, object], _token: str) -> dict[str, object]:
        assert op == "admin/settings.set" and body["name"] == "auth_delegation_enabled"
        world.steps.append("clear" if body.get("clear") else "override")
        return {}

    n = SimpleNamespace(url="http://n")
    base = SimpleNamespace(
        url="http://n-1", tree=tmp_path, stop=stop, start=lambda: world.steps.append("start")
    )
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": base, "N": n}  # type: ignore[dict-item]
    scenario.new = n  # type: ignore[assignment]
    scenario.ch_port, scenario.failures = 0, []
    scenario.call = call  # type: ignore[method-assign]
    scenario.group_consent_across()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert world.steps == [] and world.rows == []
        return
    assert world.steps[0] == "override" and world.steps[-3:] == ["revoke", "start", "clear"]
    assert world.steps.index("stop") < world.steps.index("revoke")
    assert [form["subject_token"] for form in world.exchanges] == ["person:bea@example.com"] * 2
    assert {form["subject_token_type"] for form in world.exchanges} == {
        "urn:ietf:params:oauth:token-type:jwt"
    }
    tables = [row.split(" FORMAT")[0] for row in world.rows]
    assert tables == ["INSERT INTO loom.namespaces", "INSERT INTO loom.principal_groups"]


def test_no_links_are_read_beside_a_base_build_that_reads_none(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    old, new = _Build({}), _Build({})
    old.tree = tmp_path  # type: ignore[attr-defined]
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    scenario.links_across()
    assert scenario.failures == [] and old.calls == new.calls == []


class _LinkPages(_Build):
    """A replica that serves an item's links 50 a page, each page's `next` naming the
    page after it on the item's node."""

    def __init__(self, links: list[tuple[str, str]]) -> None:
        super().__init__({})
        self.links = links

    def call(self, _token: str, op: str, body: dict) -> dict:
        self.calls.append((op, body))
        page = body.get("page", 0)
        hub = mixed_version.LinkGateWorld.hub
        edges = [
            {"from": other, "to": hub, "authority": a}
            if other.startswith("kb://changes/")
            else {"from": hub, "to": other, "authority": a}
            for other, a in self.links[page * 50 : (page + 1) * 50]
        ]
        node: dict = {"address": hub, "hop": 0}
        if (page + 1) * 50 < len(self.links):
            node["cut"] = {"reason": "limit", "next": {"arguments": {"page": page + 1}}}
        return {"graph": {"nodes": [node], "edges": edges}}


def test_an_item_s_links_are_followed_page_by_page_on_the_builds_in_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    world = mixed_version.LinkGateWorld("org")
    expected = world.hub_order()
    old, new = _LinkPages(expected), _LinkPages(expected)
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]

    assert scenario.links_pages(world, ["N", "N-1"]) == expected
    assert [len(old.calls), len(new.calls)] == [3, 4]
    assert expected[0] == ("kb://tasks/299.md", "strong") and expected[-1][1] == "lead"
    assert ("kb://changes/7.md", "strong") in expected and len(expected) == 301


_PROFILE_WITHOUT_EXTRACTORS = "class SourceProfile(ClosedModel):\n    links: list = []\n"
_PREVIEWED = {"preview": {"sampled": 0, "rules": {"extractors": {"added": ["url_references"]}}}}


@pytest.mark.parametrize(
    ("model", "refused", "previewed", "failures"),
    [
        pytest.param(_PROFILE_WITHOUT_EXTRACTORS, 422, _PREVIEWED, 0, id="base-refuses"),
        pytest.param(_PROFILE_WITHOUT_EXTRACTORS, 200, _PREVIEWED, 1, id="base-serves"),
        pytest.param(_PROFILE_WITHOUT_EXTRACTORS, 422, {}, 1, id="n-answers-no-preview"),
        pytest.param(
            _PROFILE_WITHOUT_EXTRACTORS + "    extractors: list = []\n",
            200,
            {},
            0,
            id="base-takes-extractors",
        ),
        pytest.param("", 200, {}, 0, id="base-has-no-profile"),
    ],
)
def test_a_profile_with_extractors_is_checked_as_the_base_build_reads_profiles(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    refused: int,
    previewed: dict[str, object],
    failures: int,
) -> None:
    """Fails when a base build whose profile takes no extractors serves a change that
    sends them, or when N does not preview it; nothing is sent beside a base build with
    no profile or one that takes extractors."""
    if model:
        path = tmp_path / "server" / "knowledge" / "domain" / "source_profile.py"
        path.parent.mkdir(parents=True)
        path.write_text(model)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    sent: list[tuple[str, dict[str, object]]] = []
    inserted: list[str] = []

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        assert (build, op) == ("N", "knowledge.source.update")
        sent.append((build, body))
        return previewed

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        assert (build, op) == ("N-1", "knowledge.source.update")
        sent.append((build, body))
        return refused, {"code": "VALIDATION_ERROR"} if refused == 422 else {}

    scenario.call = call  # type: ignore[method-assign]
    scenario.answer = answer  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", lambda _port, query: inserted.append(query) or "")
    scenario.profile_extractors_across()
    assert len(scenario.failures) == failures, scenario.failures
    runs = "extractors" not in model and bool(model)
    assert [build for build, _ in sent] == (["N-1", "N"] if runs else [])
    for _, body in sent:
        assert body["dry_run"] is True
        assert body["profile"] == {"extractors": [{"default": "url_references"}]}
    assert len(inserted) == (1 if runs else 0)


@pytest.mark.parametrize(
    ("synced", "linked", "state", "failures"),
    [
        # A base build that derives the mention and skips the key output.
        ({"wrote": True, "deferred": 0}, "1", "current", 0),
        # One that raises on the key output: its wave is deferred and the record pending.
        ({"wrote": True, "deferred": 1}, "0", "pending", 3),
        # One that writes the item but derives no link of the extractor.
        ({"wrote": True, "deferred": 0}, "0", "current", 1),
    ],
)
def test_the_base_build_derives_the_mention_of_a_profile_with_a_key_output(
    tmp_path, monkeypatch: pytest.MonkeyPatch, synced: dict, linked: str, state: str, failures: int
) -> None:
    """Fails when the gate passes a base build whose derive under N's profile with a key
    output writes no mention, defers the wave or leaves the record pending, when N is not
    the build that applies the profile, or when the source is left active."""
    from server.knowledge.store import sources as sources_store

    (tmp_path / "server/knowledge/domain").mkdir(parents=True)
    (tmp_path / "server/knowledge/domain/extraction.py").write_text("")
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "token")
    stored: list[bool] = []

    async def insert_source(src: object, *, ch: object) -> None:
        stored.append(src.active)  # type: ignore[attr-defined]

    monkeypatch.setattr(sources_store, "insert_source", insert_source)
    read: list[str] = []

    def sql(_port: int, query: str, params: dict[str, str]) -> str:
        read.append(params["uri"])
        return linked if "item_links" in query else state

    monkeypatch.setattr(mixed_version, "sql", sql)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    asked: list[tuple[str, str, dict]] = []

    def call(build: str, op: str, body: dict, _token: str) -> dict:
        asked.append((build, op, body))
        return {}

    def sync_write(build: str, source: object, uri: str, text: str) -> dict:
        asked.append((build, "sync", {"uri": uri, "text": text}))
        return synced

    scenario.call = call  # type: ignore[method-assign]
    scenario.sync_write = sync_write  # type: ignore[method-assign]
    scenario.key_outputs_across()
    assert len(scenario.failures) == failures, scenario.failures
    (apply, sync) = asked
    assert apply[:2] == ("N", "knowledge.source.update")
    assert apply[2]["profile"] == {"extractors": [mixed_version.KEY_EXTRACTOR]}
    assert sync[:2] == ("N-1", "sync") and "error 62" in sync[2]["text"]
    assert stored == [True, False] and read == [sync[2]["uri"]] * 2


def test_no_key_output_is_checked_beside_a_base_build_without_extractors(
    tmp_path, capsys: pytest.CaptureFixture[str]
) -> None:
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.failures = []
    scenario.key_outputs_across()
    assert scenario.failures == [] and "skip  key outputs" in capsys.readouterr().out


def test_the_sync_write_runs_in_the_builds_tree_and_reads_its_last_line(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[dict] = []

    def run(cmd: list[str], **kw: object) -> SimpleNamespace:
        ran.append({"cmd": cmd, **kw})
        return SimpleNamespace(returncode=0, stdout='log line\n{"wrote": true, "deferred": 0}\n')

    monkeypatch.setattr(mixed_version.subprocess, "run", run)
    scenario = object.__new__(mixed_version.Scenario)
    build = SimpleNamespace(tree=tmp_path, env=lambda: {"PYTHONPATH": str(tmp_path)})
    scenario.builds = {"N-1": build}  # type: ignore[dict-item]
    source = SimpleNamespace(org="org", namespace="ns", name="gate-keys")
    uri = "https://tracker.example.com/acme/62"
    got = scenario.sync_write("N-1", source, uri, "error 62")
    assert got == {"wrote": True, "deferred": 0}
    (sent,) = ran
    assert sent["cwd"] == tmp_path and sent["env"] == {"PYTHONPATH": str(tmp_path)}
    assert sent["cmd"][1:3] == ["-c", mixed_version.SYNC_WRITE]
    assert sent["cmd"][3:] == ["org", "ns", "gate-keys", uri, "error 62"]
    compile(mixed_version.SYNC_WRITE, "sync_write", "exec")


def test_the_sync_write_is_set_up_as_a_server_before_it_writes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A sync write stamps its rows through the seams `server.wiring.wire` fills, and lists
    the repository registry (`catalog_tags.trunk_repo_tag`), which refuses until the
    process has read it. A server does both before it serves, so the gate's process of
    its own does both before the write."""
    import sys
    from contextlib import asynccontextmanager

    from server import wiring
    from server.code.app.index import repo_registry
    from server.code.domain.index import repos
    from server.knowledge.app import item_links_write, source_sync
    from server.knowledge.store import sources
    from server.settings import settings
    from tests.integration import _in_process

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    # The script sets this hook; the original comes back after the test.
    monkeypatch.setattr(
        item_links_write, "record_links_deferred", item_links_write.record_links_deferred
    )

    async def read_registry(*_args: object, **_kw: object) -> bool:
        monkeypatch.setattr(repos, "_registry_loaded", True)
        return True

    @asynccontextmanager
    async def stores() -> Any:
        yield None

    async def get_source(org: str, namespace: str, name: str) -> object:
        return SimpleNamespace(org=org, namespace=namespace, name=name)

    wired: list[bool] = []

    async def write_document(*_args: object, **_kw: object) -> bool:
        assert wired == [True], "the process is not wired"
        repos.configured_repos()  # refuses while the registry is unread
        return True

    monkeypatch.setattr(wiring, "wire", lambda: wired.append(True))
    monkeypatch.setattr(repo_registry, "read_registry", read_registry)
    monkeypatch.setattr(_in_process, "stores", stores)
    monkeypatch.setattr(sources, "get_source", get_source)
    monkeypatch.setattr(source_sync, "write_document", write_document)
    uri = "https://tracker.example.com/acme/62"
    monkeypatch.setattr(sys, "argv", ["-c", "org", "ns", "gate-keys", uri, "error 62"])
    exec(compile(mixed_version.SYNC_WRITE, "sync_write", "exec"), {"__name__": "__main__"})
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"wrote": True, "deferred": 0}


@pytest.mark.parametrize(
    ("carried", "rows", "base_answer", "failures"),
    [
        pytest.param((), "0", {"run_id": "r2", "ignored_args": ["parent_run"]}, 0, id="waits"),
        pytest.param((), "2", {"run_id": "r2", "ignored_args": ["parent_run"]}, 1, id="recorded"),
        pytest.param((), "0", {"run_id": "r2", "ignored_args": []}, 1, id="parent-applied"),
        pytest.param(
            (),
            "0",
            {"run_id": "r2", "ignored_args": ["parent_run"], "parent_run": "r1"},
            1,
            id="parent-linked",
        ),
        pytest.param(("373_run_reads.sql",), "5", {}, 0, id="base-carries-the-table"),
    ],
)
def test_n_records_no_run_read_while_a_base_build_without_the_table_serves(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    rows: str,
    base_answer: dict[str, object],
    failures: int,
) -> None:
    """Fails when N records a run's read or refuses a writing bot's read beside a base
    build without the table, or when the base build applies `parent_run` or does not name
    it in `ignored_args`; asks nothing of a base build that carries the table."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    calls: list[tuple[str, str, dict[str, object], dict[str, str] | None]] = []

    def n_call(
        token: str, op: str, body: dict[str, object], headers: dict[str, str] | None = None
    ) -> dict[str, object]:
        calls.append(("N", op, body, headers))
        return {"memory": {"memory_key": body.get("memory_key")}}

    def call(build: str, op: str, body: dict[str, object], token: str | None = None) -> object:
        calls.append((build, op, body, None))
        return {"run_id": "r1"} if build == "N" else base_answer

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[dict-item]
        "N-1": SimpleNamespace(tree=tmp_path),
        "N": SimpleNamespace(call=n_call),
    }
    scenario.org, scenario.failures, scenario.token, scenario.ch_port = "org", [], "t", 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.call = call  # type: ignore[method-assign]
    monkeypatch.setattr(mixed_version, "sql", lambda port, query, params=None: rows)
    scenario.run_reads_wait_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert calls == []
        return
    assert ("N", "memory.get") in {(b, op) for b, op, _, _ in calls}
    read = next(c for c in calls if c[1] == "memory.get")
    assert read[3] == {"X-Loom-Run-Id": "r1"}
    begun = next(c for c in calls if c[0] == "N-1")
    assert begun[1] == "run.begin" and begun[2]["parent_run"] == "r1"


_FACET_FIELDS = ["facets", "facet_counts", "facet_values"]


@pytest.mark.parametrize(
    ("base_knows", "older", "applied_raised", "failures"),
    [
        pytest.param(False, {"results": [], "ignored_args": _FACET_FIELDS}, True, 0, id="older"),
        pytest.param(True, None, True, 0, id="both-know-the-fields"),
        pytest.param(False, {"results": []}, True, 1, id="silent"),
        pytest.param(
            False,
            {"results": [], "facet_counts": {}, "ignored_args": _FACET_FIELDS},
            True,
            1,
            id="counts-beside-ignored",
        ),
        pytest.param(
            False, {"results": [], "ignored_args": _FACET_FIELDS}, False, 1, id="sdk-silent"
        ),
    ],
)
def test_n_refuses_an_undeclared_facet_and_a_base_build_names_the_facet_fields(
    tmp_path,
    base_knows: bool,
    older: dict[str, object] | None,
    applied_raised: bool,
    failures: int,
) -> None:
    """Fails when N serves a facet no source declares, when a base build that does not
    know the fields drops one silently or answers counts, or when the Python SDK does not
    raise for the counts it did not apply."""
    models = tmp_path / "server" / "knowledge" / "api"
    models.mkdir(parents=True)
    known = "    facet_counts: list[str] | None = None\n" if base_knows else "\n"
    (models / "models_knowledge.py").write_text(known)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    refused: list[str] = []
    served: list[dict[str, object]] = []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        refused.append(build)
        return 422, {"code": "VALIDATION_FAILED", "reason": "unknown_facet"}

    def call(build: str, op: str, body: dict[str, object]) -> dict[str, object]:
        served.append(body)
        return dict(older or {})

    async def not_applied(field: str, _send: object) -> bool:
        return applied_raised and field == "facet_counts"

    scenario.answer = answer  # type: ignore[method-assign]
    scenario.call = call  # type: ignore[method-assign]
    scenario.not_applied = not_applied  # type: ignore[method-assign]
    scenario.facets_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert refused == (["N-1", "N"] if base_knows else ["N"])
    for body in served:
        assert body["facets"] == {"component": "A"} and body["facet_counts"] == ["component"]


_ROLLING_OUT = (503, {"retry_after_s": 30, "reason": "rollout_incomplete"})
_UNSUPPORTED = (422, {"reason": "entity_address_unsupported", "field": "entity"})


@pytest.mark.parametrize(
    ("old", "new", "pairs_table", "failures", "asked_n"),
    [
        pytest.param(_UNSUPPORTED, _ROLLING_OUT, False, 0, 2, id="refused-until-the-fleet"),
        pytest.param((404, {}), _ROLLING_OUT, False, 0, 2, id="older-base-printed"),
        pytest.param(
            _UNSUPPORTED, (422, {"reason": "kind_unknown"}), False, 2, 2, id="n-reads-first"
        ),
        pytest.param(
            (422, {"reason": "entity_address_unsupported", "retry_after_s": 30}),
            _ROLLING_OUT,
            False,
            1,
            2,
            id="base-asks-a-retry",
        ),
        pytest.param(_UNSUPPORTED, (200, {}), True, 0, 1, id="base-carries-the-table"),
        pytest.param(
            _UNSUPPORTED, (422, {"reason": "kind_unknown"}), True, 0, 1, id="n-reads-its-kinds"
        ),
        pytest.param(_UNSUPPORTED, _ROLLING_OUT, True, 1, 1, id="n-waits-beside-the-table"),
    ],
)
def test_n_refuses_decisions_on_entity_addresses_while_a_base_without_the_pairs_table_serves(
    tmp_path,
    old: tuple[int, dict[str, object]],
    new: tuple[int, dict[str, object]],
    pairs_table: bool,
    failures: int,
    asked_n: int,
) -> None:
    """Fails when N reads before its fleet gate or an N-1 that refuses entity addresses
    asks for a retry, and when N still refuses a dry run beside an N-1 that carries the
    entity pairs migration."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    if pairs_table:
        (migrations / "379_entity_pairs.sql").write_text("")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": SimpleNamespace()}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    asked: list[tuple[str, str, dict[str, object]]] = []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        asked.append((build, op, body))
        return old if build == "N-1" else new

    scenario.answer = answer  # type: ignore[method-assign,assignment]
    scenario.entity_address_decisions_wait_for_the_fleet()
    assert len(scenario.failures) == failures
    assert {op for _, op, _ in asked} == {"entity.decide"}
    assert [b["dry_run"] for build, _, b in asked if build == "N"] == [True, False][:asked_n]
    assert all(b["entity"].startswith("entity:service/") for _, _, b in asked)  # type: ignore[union-attr]


_SWITCH_UNSUPPORTED = (422, {"reason": "store_switch_unsupported", "field": "store"})


@pytest.mark.parametrize(
    ("old", "new", "failures"),
    [
        pytest.param(_SWITCH_UNSUPPORTED, (404, {}), 0, id="base-refuses"),
        pytest.param((200, {}), (404, {}), 0, id="base-switches-printed"),
        pytest.param(
            (422, {"reason": "store_switch_unsupported", "retry_after_s": 30}),
            (404, {}),
            1,
            id="base-asks-a-retry",
        ),
        pytest.param(_SWITCH_UNSUPPORTED, _SWITCH_UNSUPPORTED, 1, id="n-refuses-too"),
    ],
)
def test_a_base_without_tracker_store_switching_refuses_the_switch_without_a_retry(
    old: tuple[int, dict[str, object]], new: tuple[int, dict[str, object]], failures: int
) -> None:
    """Fails when an N-1 that refuses the switch asks for a retry, or when N refuses it as
    such an N-1 does."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.org, scenario.failures = "org", []
    asked: list[tuple[str, str, dict[str, object]]] = []

    def answer(build: str, op: str, body: dict[str, object]) -> tuple[int, dict[str, object]]:
        asked.append((build, op, body))
        return old if build == "N-1" else new

    scenario.answer = answer  # type: ignore[method-assign,assignment]
    scenario.tracker_store_switch_across()
    assert len(scenario.failures) == failures
    assert [(build, op) for build, op, _ in asked] == [
        ("N-1", "tracker.source.set_mapping"),
        ("N", "tracker.source.set_mapping"),
    ]
    assert all(body["store"] == "loom" for _, _, body in asked)


_REPOSITORY_FIELDS = (
    '    "github": {"repository": frozenset({"id", "owner", "name", *IGNORE_LISTS})},\n'
)


@pytest.mark.parametrize(
    ("status", "detail", "failures"),
    [
        pytest.param(
            422,
            {"code": "BAD_CONFIG", "message": "add_items[0]: unknown key 'pulls'"},
            0,
            id="older-build",
        ),
        pytest.param(200, {}, 1, id="older-build-takes-pulls"),
        pytest.param(
            422,
            {"code": "BAD_CONFIG", "message": "add_items[0]: the installation lists no acme/api"},
            1,
            id="older-build-refuses-for-another-reason",
        ),
    ],
)
def test_a_pulls_item_is_refused_by_a_base_build_whose_repository_item_lacks_it(
    tmp_path, monkeypatch: pytest.MonkeyPatch, status: int, detail: dict, failures: int
) -> None:
    """Fails when the gate passes a base build that takes a repository item with `pulls`,
    or refuses it for a reason that does not name the field."""
    from server.knowledge.store import sources as sources_store

    (tmp_path / "server/knowledge/domain").mkdir(parents=True)
    (tmp_path / "server/knowledge/domain/sources.py").write_text(_REPOSITORY_FIELDS)
    stored: list[tuple[str, list[dict]]] = []

    async def insert_source(src: object, *, ch: object) -> None:
        stored.append((src.kind, src.items))  # type: ignore[attr-defined]

    monkeypatch.setattr(sources_store, "insert_source", insert_source)
    asked: list[tuple[str, str, dict]] = []

    def answer(build: str, op: str, body: dict) -> tuple[int, dict]:
        asked.append((build, op, body))
        return status, detail

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 1
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.github_pulls_across()
    assert len(scenario.failures) == failures, scenario.failures
    [(kind, items)] = stored
    [(build, op, body)] = asked
    assert (kind, build, op) == ("github", "N-1", "knowledge.source.update")
    assert body["add_items"] == [{**items[0], "pulls": True}]


@pytest.mark.parametrize(
    ("held", "why"),
    [
        ("", "N-1 has no github kind"),
        (_REPOSITORY_FIELDS.replace('"name",', '"name", "pulls",'), "takes pulls"),
    ],
    ids=["no-github-kind", "takes-pulls"],
)
def test_no_pulls_item_is_sent_to_a_base_build_without_the_kind_or_that_takes_it(
    tmp_path, capsys: pytest.CaptureFixture[str], held: str, why: str
) -> None:
    (tmp_path / "server/knowledge/domain").mkdir(parents=True)
    (tmp_path / "server/knowledge/domain/sources.py").write_text(held)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.failures = []
    scenario.github_pulls_across()
    assert scenario.failures == [] and why in capsys.readouterr().out


class _Costs:
    """A build answering the cost check: one priced-at-nothing op of each poll's
    `operation`, the inserted row of four models as N splits it or as N-1 reads it whole,
    and a budget status whose `partial` it answers only when `says_partial`. It keeps
    every `cost.summary` body it was sent."""

    def __init__(self, tree: Path, *, base: bool, says_partial: bool) -> None:
        self.tree, self.base, self.says_partial = tree, base, says_partial
        self.polls: list[dict[str, Any]] = []

    def call(self, _token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "memory.set":
            return {}
        if op == "cost.budget_status":
            status: dict[str, Any] = {"over_cap": False}
            if self.says_partial:
                status |= {"partial": True, "unpriced_ops": 1}
            return status
        assert op == "cost.summary"
        self.polls.append(body)
        if body.get("operation") != "memory.ask":
            return {"rows": [{"model": "", "ops": 1}], "total_ops": 1}
        if self.base:
            return {"rows": [{"model": "model-large"}], "total_ops": 1, "total_cost_usd": 0.03}
        costs = {"model-large": 0.024, "embed-small": 0.004, "model-small": 0.002}
        rows = [{"model": m, "cost_usd": c, "unpriced_ops": 0} for m, c in costs.items()]
        rows.append({"model": "model-unlisted", "cost_usd": 0, "unpriced_ops": 1})
        return {"rows": rows, "total_ops": 1, "total_unpriced_ops": 1}


# What a base tree's models_cost.py holds: BudgetStatusOutput with or without
# `partial`, no such class, or no file.
_STATUS_MODELS = {
    "declared": "class BudgetStatusOutput(BaseModel):\n    over_cap: bool = False\n"
    "    partial: bool = False\n",
    "undeclared": "class BudgetStatusOutput(BaseModel):\n    over_cap: bool = False\n",
    "no-class": "class BudgetStatusInput(ReplyResume):\n    namespace: str\n",
    "no-file": None,
}


@pytest.mark.parametrize(
    ("models", "says", "failures"),
    [
        pytest.param("declared", True, 0, id="declared-and-partial"),
        pytest.param("undeclared", False, 0, id="undeclared-and-absent"),
        pytest.param("declared", False, 1, id="declared-but-absent"),
        pytest.param("undeclared", True, 1, id="undeclared-but-partial"),
        pytest.param("no-class", False, 0, id="no-status-class-and-absent"),
        pytest.param("no-file", False, 0, id="moved-models-and-absent"),
    ],
)
def test_the_cost_check_polls_its_operation_and_reads_partial_as_the_base_declares_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    models: str,
    says: bool,
    failures: int,
) -> None:
    """Fails when a poll leaves out `operation`: the fake answers it with the one row it
    gives any other operation, which has no `cost_usd`, so the gate's read raises
    KeyError. Fails too when a base build's budget status is not judged by whether its
    `BudgetStatusOutput` declares `partial`; a base whose models file holds no such
    class, or is elsewhere, is read as one that does not."""
    monkeypatch.setattr(mixed_version, "mint", lambda _org, _ns: "token")
    monkeypatch.setattr(mixed_version, "sql", lambda *_args, **_kwargs: "")
    path = tmp_path / "server" / "insights" / "api" / "models_cost.py"
    path.parent.mkdir(parents=True)
    if (text := _STATUS_MODELS[models]) is not None:
        path.write_text(text)
    old = _Costs(tmp_path, base=True, says_partial=says)
    new = _Costs(tmp_path, base=False, says_partial=True)
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    scenario.cost_by_model_across()
    assert len(scenario.failures) == failures, scenario.failures
    polls = new.polls + old.polls
    assert [p["operation"] for p in new.polls] == ["memory.set", "memory.set", "memory.ask"]
    assert [p["operation"] for p in old.polls] == ["memory.ask"]
    assert all(p["agent"].startswith("cost_") for p in polls)


_DRY_RUN: Final = (200, {"revoked": False, "dry_run": True})
_UNKNOWN: Final = (422, {"detail": {"code": "UNKNOWN_ARGUMENT"}})


@pytest.mark.parametrize(
    ("base", "head", "failures"),
    [
        pytest.param(_UNKNOWN, _DRY_RUN, 0, id="refused-by-n-1"),
        pytest.param(_DRY_RUN, _DRY_RUN, 0, id="served-by-n-1"),
        pytest.param(
            (422, {"detail": {"code": "VALIDATION_ERROR"}}), _DRY_RUN, 1, id="refused-otherwise"
        ),
        # A build that ignores the key revokes the grant: the answer and both lists fail.
        pytest.param((200, {"revoked": True}), _DRY_RUN, 3, id="revoked-by-n-1"),
        # N has the key: a refusal of it is a regression, whatever its code.
        pytest.param(_DRY_RUN, _UNKNOWN, 1, id="refused-by-n"),
    ],
)
def test_a_revoke_dry_run_is_refused_or_answered_as_one_and_revokes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    base: tuple[int, dict[str, object]],
    head: tuple[int, dict[str, object]],
    failures: int,
) -> None:
    """Fails when N answers a revoke dry run with other than a dry run's answer, when N-1
    answers it with other than 422 UNKNOWN_ARGUMENT or a dry run's answer, or when the
    grant is not listed active on both builds after."""
    revoked: list[bool] = []
    subject = "gate-reader@example.com"

    def post(url: str, **kwargs: object) -> SimpleNamespace:
        assert url.endswith("/v1/grants.revoke") and kwargs["json"]["dry_run"] is True  # type: ignore[index]
        status, body = base if url.startswith("http://base") else head
        if body.get("revoked"):
            revoked.append(True)
        return SimpleNamespace(status_code=status, json=lambda: body, text=str(body))

    class Build:
        def __init__(self, url: str) -> None:
            self.url = url

        def call(self, _token: str, op: str, _body: dict) -> dict:
            if op == "grants.list":
                return {"rows": [] if revoked else [{"subject": subject, "status": "active"}]}
            return {}

    monkeypatch.setattr(mixed_version.httpx, "post", post)
    monkeypatch.setattr(mixed_version, "mint", lambda *_args, **_kwargs: "token")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": Build("http://base"), "N": Build("http://head")}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.revoke_dry_run_across()
    assert len(scenario.failures) == failures, scenario.failures


@pytest.mark.parametrize(
    ("base", "stored", "failures"),
    [
        pytest.param("withholds", "removal", 0, id="both-withhold"),
        pytest.param("serves", "removal", 1, id="n-1-keeps-serving"),
        pytest.param("hides-all", "removal", 1, id="n-1-hides-the-holder-too"),
        pytest.param("withholds", "none", 1, id="no-removal-stored"),
    ],
)
def test_a_removal_lapses_on_both_builds_after_a_revoke(
    monkeypatch: pytest.MonkeyPatch, base: str, stored: str, failures: int
) -> None:
    """Fails when a build serves the row to a reader of the place alone after N revoked
    `everyone` on the collection it was written from, withholds it from a reader of the
    collection, or N stored the row without a removal of the collection."""
    revoked: list[bool] = []

    def mint(org: str, ns: object, role: object = "admin", subject: str = "", **_: object) -> str:
        return subject

    class Build:
        def __init__(self, behaviour: str) -> None:
            self.behaviour = behaviour

        def call(self, token: str, op: str, body: dict) -> dict:
            if op == "grants.revoke":
                revoked.append(True)
            if op != "memory.list":
                return {}
            reader = token.startswith("gate-reader-")
            shown = not revoked or (
                self.behaviour == "serves" or (not reader and self.behaviour != "hides-all")
            )
            return {"entries": [{"memory_key": "lapse_plan"}] if shown else []}

    def sql(port: int, query: str, params: dict[str, str] | None = None, **_: object) -> str:
        assert params is not None
        return f"col-{params['ns']}#0:everyone" if stored == "removal" else ""

    monkeypatch.setattr(mixed_version, "mint", mint)
    monkeypatch.setattr(mixed_version, "sql", sql)
    monkeypatch.setattr(mixed_version, "GRANT_WAIT_S", 0.0)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": Build(base), "N": Build("withholds")}  # type: ignore[dict-item]
    scenario.org, scenario.ch_port, scenario.failures = "org", 0, []
    scenario.removal_lapse_across()
    assert revoked == [True]
    assert len(scenario.failures) == failures, scenario.failures


_AUDIENCE_GATE = "325_audience_gate.sql"
_RESERVED = (422, {"detail": {"code": "VALIDATION_FAILED", "reason": "public_reserved"}})
_UNKNOWN_ARGUMENT = (422, {"detail": {"code": "UNKNOWN_ARGUMENT"}})
_GATED = (
    503,
    {"detail": {"code": "OVERLOADED", "reason": "rollout_incomplete", "retry_after_s": 30}},
)
_PREVIEW = (200, {"granted": False, "preview": {"preview_sha256": "a" * 64}})
# A dry run's record as N stores it, one that tells a reader the caller's places, one that
# tells it the rows counted inside the caller's read scope, one that tells it the
# documents counted under the caller's removal entries, and one that holds the hash N
# answered unkeyed.
_OPENED = '{"counts": {"items_without_removals": 3, "feeding_sources": []}, "preview_hmac": "b"}'
_PLACES = '{"counts": {"items_without_removals": 3, "lapsed_withheld": [{"namespace": "col-w"}]}}'
_ROWS = '{"counts": {"items_without_removals": 3, "rows_readable": 4}, "preview_hmac": "b"}'
_ITEMS = '{"counts": {"items_without_removals": 3, "items_readable": 4}, "preview_hmac": "b"}'
_HASHED = '{"counts": {"items_without_removals": 3}, "preview_sha256": "' + "a" * 64 + '"}'


@pytest.mark.parametrize(
    ("carried", "base", "head", "child_served", "record", "failures", "confirmed"),
    [
        pytest.param(
            (_AUDIENCE_GATE,),
            (_RESERVED, _UNKNOWN_ARGUMENT),
            None,
            False,
            _OPENED,
            0,
            True,
            id="gated",
        ),
        pytest.param(
            (_AUDIENCE_GATE,),
            (_RESERVED, _RESERVED),
            None,
            True,
            _OPENED,
            1,
            True,
            id="child-served",
        ),
        pytest.param(
            (_AUDIENCE_GATE,),
            (_RESERVED, _UNKNOWN_ARGUMENT),
            None,
            False,
            _PLACES,
            1,
            True,
            id="record-tells-places",
        ),
        pytest.param(
            (_AUDIENCE_GATE,),
            (_RESERVED, _UNKNOWN_ARGUMENT),
            None,
            False,
            _ROWS,
            1,
            True,
            id="record-counts-in-the-read-scope",
        ),
        pytest.param(
            (_AUDIENCE_GATE,),
            (_RESERVED, _UNKNOWN_ARGUMENT),
            None,
            False,
            _ITEMS,
            1,
            True,
            id="record-counts-under-the-removal-entries",
        ),
        pytest.param(
            (_AUDIENCE_GATE,),
            (_RESERVED, _UNKNOWN_ARGUMENT),
            None,
            False,
            _HASHED,
            1,
            True,
            id="record-holds-the-hash",
        ),
        pytest.param(
            (_AUDIENCE_GATE,),
            (_RESERVED, _UNKNOWN_ARGUMENT),
            None,
            False,
            None,
            1,
            True,
            id="no-record",
        ),
        pytest.param((), (_RESERVED, _UNKNOWN_ARGUMENT), _GATED, False, None, 0, False, id="waits"),
        pytest.param(
            (), (_RESERVED, _UNKNOWN_ARGUMENT), _PREVIEW, False, None, 1, False, id="no-wait"
        ),
        pytest.param(
            (),
            (_RESERVED, _UNKNOWN_ARGUMENT),
            (503, {"detail": {**_GATED[1]["detail"], "retry_after_s": 1}}),  # type: ignore[dict-item]
            False,
            None,
            1,
            False,
            id="retry",
        ),
        pytest.param(
            (),
            ((200, {"granted_at": "now"}), (200, {})),
            _GATED,
            False,
            None,
            2,
            False,
            id="granted",
        ),
        pytest.param((), (_PREVIEW, _PREVIEW), None, False, None, 0, False, id="base-has-the-path"),
    ],
)
def test_a_grant_to_public_is_refused_by_the_base_build_and_opens_no_child_there(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    base: tuple[tuple[int, dict[str, object]], tuple[int, dict[str, object]]],
    head: tuple[int, dict[str, object]] | None,
    child_served: bool,
    record: str | None,
    failures: int,
    confirmed: bool,
) -> None:
    """Fails when the base build answers a grant to public, or its dry run, with anything
    but a refusal, when N answers the dry run beside a base build without the audience
    gate with anything but the 30-second `rollout_incomplete` refusal, when the base
    build serves the child of a collection N granted to public to that audience, or when
    its `audit.list` answers no dry run record, or one that tells the caller's places, the
    rows counted inside its read scope or the documents counted under its removal entries,
    or holds the hash N answered."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    confirms: list[dict[str, object]] = []

    def post(url: str, *, json: dict, **_: object) -> SimpleNamespace:
        op = url.rsplit("/", 1)[1]
        if op == "knowledge.search":
            assert url.startswith("http://base") and json["audience"] == "public"
            namespace = str(json["namespace"])
            child = namespace.endswith("-child")
            tag = namespace.removeprefix("col-mixed-public-").removesuffix("-child")
            if child and not child_served:
                status, body = 403, {"detail": {"code": "AUTH_INSUFFICIENT"}}
            else:
                hit = {"source_uri": f"gate://public-{tag}/{'c' if child else 'p'}"}
                status, body = 200, {"results": [hit]}
        elif op == "audit.list":
            assert url.startswith("http://base") and json["event_type"] == "grants.public_preview"
            status, body = 200, {"rows": [{"subject": record}] if record else []}
        else:
            assert op == "grants.create" and json["subject"] == "public"
            if url.startswith("http://base"):
                status, body = base[1] if json.get("dry_run") else base[0]
            else:
                assert head is not None and json.get("dry_run") is True
                status, body = head
        return SimpleNamespace(status_code=status, json=lambda: body)

    class Build:
        def __init__(self, url: str) -> None:
            self.url, self.tree = url, tmp_path

        def call(self, _token: str, op: str, body: dict) -> dict:
            assert self.url == "http://head"
            if op == "grants.create":
                if body.get("dry_run"):
                    return dict(_PREVIEW[1])
                confirms.append(body)
            return {}

    monkeypatch.setattr(mixed_version.httpx, "post", post)
    monkeypatch.setattr(mixed_version, "mint", lambda *_args, **_kwargs: "token")
    monkeypatch.setattr(mixed_version, "GRANT_WAIT_S", 0.0)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": Build("http://base"), "N": Build("http://head")}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.public_grant_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert [c.get("preview_sha256") for c in confirms] == (["a" * 64] if confirmed else [])


@pytest.mark.parametrize(
    ("answers", "failures"),
    [
        pytest.param({}, 0, id="each-answers-missing"),
        pytest.param({"N-1": {"found": True, "source_uri": "entity:gate_kind/absent"}}, 1),
        pytest.param({"N": {"found": False, "entity_record": {"key": "absent"}}}, 1),
        pytest.param({"N": AssertionError("knowledge.get -> 500")}, 1, id="refused"),
    ],
)
def test_entity_address_across_checks_each_build_answers_found_false(
    answers: dict[str, Any], failures: int
) -> None:
    """Fails when a build that answers an entity address no record answers otherwise than
    `found: false` with no record, or that refuses the read, passes the check."""
    asked: list[tuple[str, str, str]] = []

    def call(build: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        asked.append((build, op, body["source_uri"]))
        got = answers.get(build, {"found": False, "source_uri": body["source_uri"]})
        if isinstance(got, Exception):
            raise got
        return got

    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(), "N": SimpleNamespace()}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.call = call  # type: ignore[method-assign]
    scenario.entity_address_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert asked == [
        ("N-1", "knowledge.get", "entity:gate_kind/absent"),
        ("N", "knowledge.get", "entity:gate_kind/absent"),
    ]


_ECHOED = {"namespaces_read": ["mixed"], "namespaces_unread_count": 1}
_AUDIENCE_REFUSED = "assistant_audience_unsupported"


def _answer_sets_scenario(
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: dict[str, dict[str, object]],
    outcomes: dict[str, str],
    *,
    base_refuses_audience: bool = True,
) -> tuple[Any, list[tuple[str, object]]]:
    """A scenario whose builds answer each chat request with `replies[url]` and whose
    Python SDK, asked of the base build, ends as `outcomes` says for what it named; and
    the chat requests sent."""
    api, app = tree / "server" / "assistant" / "api", tree / "server" / "assistant" / "app"
    api.mkdir(parents=True)
    app.mkdir(parents=True)
    (api / "models.py").write_text("class AskOptions: ...\n")
    (app / "runtime.py").write_text(
        f"reason={_AUDIENCE_REFUSED!r}\n" if base_refuses_audience else ""
    )
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_kw: "token")
    asked: list[tuple[str, object]] = []

    def post(url: str, **kwargs: object) -> SimpleNamespace:
        asked.append((url, kwargs["json"]))
        return SimpleNamespace(status_code=200, json=lambda: replies[url.split("/v1/")[0]])

    async def asked_of_base(_token: str, **named: object) -> str:
        (field,) = named
        return outcomes[field]

    monkeypatch.setattr(mixed_version.httpx, "post", post)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[dict-item]
        "N-1": SimpleNamespace(tree=tree, url="http://old"),
        "N": SimpleNamespace(tree=tree, url="http://n"),
    }
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.call = lambda *_a, **_kw: {}  # type: ignore[method-assign]
    scenario.asked_of_base = asked_of_base  # type: ignore[method-assign]
    return scenario, asked


_APPLIED_NOWHERE = {"namespaces": "not_applied:namespaces", "audience": _AUDIENCE_REFUSED}


@pytest.mark.parametrize(
    ("base_reply", "n_reply", "outcomes", "failures"),
    [
        pytest.param(
            {"choices": []}, _ECHOED, _APPLIED_NOWHERE, 0, id="base-ignores-the-loom-object"
        ),
        pytest.param(_ECHOED, _ECHOED, _APPLIED_NOWHERE, 1, id="base-echoes-a-set"),
        pytest.param({"choices": []}, {"choices": []}, _APPLIED_NOWHERE, 1, id="n-echoes-no-set"),
        pytest.param(
            {"choices": []},
            _ECHOED,
            {**_APPLIED_NOWHERE, "namespaces": ""},
            1,
            id="sdk-takes-the-answer",
        ),
    ],
)
def test_answer_sets_across_checks_what_each_build_answers(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    base_reply: dict[str, object],
    n_reply: dict[str, object],
    outcomes: dict[str, str],
    failures: int,
) -> None:
    """Fails when N's chat answer does not echo the home namespace read and the name it
    left out, when a base build that does not read the `loom` object echoes a set, or
    when the Python SDK takes the base build's answer as applied."""
    replies = {"http://n": n_reply, "http://old": base_reply}
    scenario, asked = _answer_sets_scenario(tmp_path, monkeypatch, replies, outcomes)
    scenario.answer_sets_across()
    assert len(scenario.failures) == failures, scenario.failures
    assert [url for url, _ in asked] == [
        "http://n/v1/assistant/chat/completions",
        "http://old/v1/assistant/chat/completions",
    ]
    assert all(body["loom"]["namespaces"][0].startswith("absent-") for _, body in asked)  # type: ignore[index]


@pytest.mark.parametrize(
    ("base_refuses_audience", "audience", "failures"),
    [
        pytest.param(True, _AUDIENCE_REFUSED, 0, id="base-refuses-the-header"),
        pytest.param(True, "not_applied:audience", 1, id="base-answers-the-audience"),
        pytest.param(False, "not_applied:audience", 0, id="older-base-answers-without-the-echo"),
        pytest.param(False, "", 1, id="sdk-takes-an-older-base-answer"),
    ],
)
def test_answer_sets_across_checks_that_the_base_build_answers_no_text_for_an_audience(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    base_refuses_audience: bool,
    audience: str,
    failures: int,
) -> None:
    """The SDK sends an audience in the header too: a base build that refuses an audience
    must refuse it before the answer starts, and one older than that refusal must leave
    the SDK raising `NotAppliedError`."""
    replies: dict[str, dict[str, object]] = {"http://n": _ECHOED, "http://old": {"choices": []}}
    outcomes = {**_APPLIED_NOWHERE, "audience": audience}
    scenario, _ = _answer_sets_scenario(
        tmp_path, monkeypatch, replies, outcomes, base_refuses_audience=base_refuses_audience
    )
    scenario.answer_sets_across()
    assert len(scenario.failures) == failures, scenario.failures


def test_answer_sets_across_asks_nothing_of_a_base_build_that_reads_the_loom_object(
    tmp_path,
) -> None:
    models = tmp_path / "server" / "assistant" / "api" / "models.py"
    models.parent.mkdir(parents=True)
    models.write_text("namespaces_read: list[str] | None = None\n")
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path)}  # type: ignore[dict-item]
    scenario.failures = []
    scenario.answer_sets_across()
    assert scenario.failures == []


_LOCATED = {"entries": [{"entry": "gdrive:mixed-version-check", "matches": []}]}
# How a build call reports a refusal: the build, the op and the status first.
_ABSENT = AssertionError("N-1 knowledge.source.locate: 404 {}")
_FAILED = AssertionError("N-1 knowledge.source.locate: 500 {}")


@pytest.mark.parametrize(
    ("new", "old", "failures"),
    [
        pytest.param(_LOCATED, _ABSENT, 0, id="absent"),
        pytest.param(_LOCATED, _LOCATED, 0, id="served"),
        pytest.param(_LOCATED, _FAILED, 1, id="failed"),
        pytest.param(_LOCATED, {"entries": []}, 1, id="served-empty"),
        pytest.param({"entries": []}, _ABSENT, 1, id="n-empty"),
    ],
)
def test_a_link_check_answers_on_n_and_404_or_the_same_on_the_base_build(
    new: dict, old: dict | AssertionError, failures: int
) -> None:
    """Fails when N does not answer each entry, or when a base build refuses the op with
    anything but 404 or serves it with other entries."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.org, scenario.failures = "org", []
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}

    def call(build: str, op: str, body: dict) -> dict:
        assert op == "knowledge.source.locate" and body["entries"] == ["gdrive:mixed-version-check"]
        answer = new if build == "N" else old
        if isinstance(answer, AssertionError):
            raise answer
        return answer

    scenario.call = call  # type: ignore[method-assign]
    scenario.link_check_across()
    assert len(scenario.failures) == failures


_VECTORS_IN_COPY = "441_chunk_vectors_in_copy.sql"


@pytest.mark.parametrize(
    ("carried", "counts", "failures"),
    [
        # Both tables beside N-1, then in both once more until the fleet read drops N-1.
        pytest.param((), ["3 3 3", "3 3 3", "3 3 0"], 0, id="waits-for-the-fleet"),
        pytest.param((), ["3 3 0", "3 3 0"], 1, id="dropped-beside-n-1"),
        pytest.param((), ["3 3 3", "3 3 3"], 1, id="kept-once-n-1-stops"),
        pytest.param((), ["3 3 3", "2 3 0"], 1, id="a-copy-row-missing"),
        pytest.param((_VECTORS_IN_COPY,), ["3 3 3"], 0, id="base-carries-the-migration"),
    ],
)
def test_n_stores_chunk_vectors_in_the_copy_alone_once_every_process_runs_the_migration(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    carried: tuple[str, ...],
    counts: list[str],
    failures: int,
) -> None:
    """Fails when a document N adds beside a replica of a base build without the
    migration stores a chunk's vector in its copy row alone, when one it adds within
    REOPEN_WAIT_S of the base build's stop still stores it in loom.chunks too, or when a
    chunk with a vector has no copy row. The base build starts again after, and the last
    count repeats."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    for name in carried:
        (migrations / name).write_text("SELECT 1;\n")
    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", lambda org, ns, **_: f"token:{ns}")
    queued, steps, uris = list(counts), [], []

    def counted(port: int, query: str, params: dict[str, object]) -> str:
        assert "FROM loom.chunk_ivf" in query and "arrayExists(x -> x != 0, embedding)" in query
        assert params["uri"] == uris[-1]
        return queued.pop(0) if len(queued) > 1 else queued[0]

    def call(build: str, op: str, body: dict[str, object], token: str | None = None) -> dict:
        assert (op, token, body["namespace"]) == (
            "knowledge.add",
            "token:mixed-vectors",
            "mixed-vectors",
        )
        steps.append(build)
        uris.append(str(body["source_uri"]))
        return {}

    monkeypatch.setattr(mixed_version, "sql", counted)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[dict-item]
        "N-1": SimpleNamespace(
            tree=tmp_path, stop=lambda: steps.append("stop"), start=lambda: steps.append("start")
        )
    }
    scenario.org, scenario.failures, scenario.ch_port = "org", [], 0
    scenario.call = call  # type: ignore[method-assign]
    scenario.chunk_vectors_wait_for_the_fleet()
    assert len(scenario.failures) == failures, scenario.failures
    if carried:
        assert steps == []
        return
    assert steps[:2] == ["N", "stop"] and steps[-1] == "start"
    assert len(set(uris)) == len(uris)
    assert clock.t <= mixed_version.REOPEN_WAIT_S + 2


@pytest.mark.parametrize(
    ("ignored", "refused", "served", "failures"),
    [
        pytest.param(["assistant_default_namespaces"], _ROLLOUT, [], 0, id="older"),
        pytest.param([], _ROLLOUT, [], 1, id="silent"),
        pytest.param(["assistant_default_namespaces"], (200, {}), ["mixed"], 2, id="written"),
    ],
)
def test_a_default_answer_set_waits_for_the_fleet(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    ignored: list[str],
    refused: tuple[int, dict[str, object]],
    served: list[str],
    failures: int,
) -> None:
    """Fails when N-1 drops the field silently, when N writes it beside N-1, or when N
    serves a set N-1's write did not store; every call carries the scenario's own
    namespace and token."""
    migrations = tmp_path / "schemas" / "migrations"
    migrations.mkdir(parents=True)
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path), "N": None}  # type: ignore[dict-item]
    scenario.org, scenario.failures = "org", []
    monkeypatch.setattr(mixed_version, "mint", lambda org, ns: f"token:{org}:{ns}")
    sent: list[tuple[str, str, str | None]] = []

    def call(build: str, op: str, body: dict[str, object], token: str | None = None):
        sent.append((build, op, token))
        assert body["namespace"] == "mixed-answers"
        if op == "namespace.register":
            return {"ignored_args": ignored}
        return {"found": True, "assistant_default_namespaces": served}

    def answer(build: str, op: str, body: dict[str, object], **kwargs: object):
        sent.append((build, op, kwargs.get("token")))  # type: ignore[arg-type]
        assert body["assistant_default_namespaces"] == ["mixed"]
        return refused

    scenario.call = call  # type: ignore[method-assign]
    scenario.answer = answer  # type: ignore[method-assign]
    scenario.answer_defaults_across()
    assert len(scenario.failures) == failures, scenario.failures
    token = "token:org:mixed-answers"
    assert sent == [
        ("N-1", "namespace.register", token),
        ("N", "namespace.register", token),
        ("N", "namespace.get", token),
    ]
    # A base build that carries the migration is at it: nothing is asked.
    (migrations / "443_namespace_answer_defaults.sql").write_text("SELECT 1;\n")
    sent.clear()
    scenario.answer_defaults_across()
    assert sent == []


_VECTORS = "sdk/testdata/stable_op_vectors.json"


@pytest.mark.parametrize(
    ("ignored", "raised", "checked", "failures"),
    [
        pytest.param("snippet_chars", True, ["snippet_chars"], 0, id="raised"),
        pytest.param("snippet_chars", False, ["snippet_chars"], 1, id="not-raised"),
        pytest.param(None, False, [], 0, id="base-knows-every-field"),
    ],
)
def test_a_search_field_the_base_build_ignores_makes_the_sdk_raise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ignored: str | None,
    raised: bool,
    checked: list[str],
    failures: int,
) -> None:
    """Fails when the case passes an SDK that does not raise for a field N-1 named, or
    checks one N-1 applied."""
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {  # type: ignore[assignment]
        "N-1": SimpleNamespace(tree=tmp_path, url="http://base.invalid"),
        "N": SimpleNamespace(tree=mixed_version.ROOT, url="http://head.invalid"),
    }
    scenario.ident = {"org": "org", "namespace": "mixed", "agent": "gate"}
    scenario.token, scenario.failures = "token", []
    posted: list[dict[str, Any]] = []

    def post(url: str, json: dict[str, Any], **_: Any) -> SimpleNamespace:
        assert url == "http://base.invalid/v1/search.query"
        posted.append(json)
        named = [ignored] if ignored in json else []
        return SimpleNamespace(status_code=200, json=lambda: {"ignored_args": named})

    sent: list[str] = []

    async def not_applied(field: str, _send: Callable[[Any], Awaitable[object]]) -> bool:
        sent.append(field)
        return raised

    monkeypatch.setattr(mixed_version.httpx, "post", post)
    scenario.not_applied = not_applied  # type: ignore[method-assign]
    scenario.pinned_fields_across()
    assert (sent, len(scenario.failures)) == (checked, failures)
    assert posted and all(body["org"] == "org" for body in posted)


def test_no_search_field_is_sent_to_a_base_build_whose_vectors_hold_them_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / _VECTORS).parent.mkdir(parents=True)
    (tmp_path / _VECTORS).write_bytes((mixed_version.ROOT / _VECTORS).read_bytes())
    scenario = object.__new__(mixed_version.Scenario)
    scenario.builds = {"N-1": SimpleNamespace(tree=tmp_path, url="http://base.invalid")}  # type: ignore[assignment]
    scenario.failures = []
    monkeypatch.setattr(mixed_version.httpx, "post", lambda *a, **k: pytest.fail("sent"))
    scenario.pinned_fields_across()
    assert scenario.failures == []


_METHOD_HITS: Final = [{"source_uri": "gate://methods/3", "distance": 0.56}]
_STRAY_HITS: Final = [{"source_uri": "gate://methods/1", "distance": 0.61}]


class _MethodBuild:
    """A build of the vector methods case. Its tree carries the migration that stores
    chunk vectors in the copy alone when `carries`; it reads the stored `ivf` row through
    the clusters when `clusters`, else by the scan, and by the scan `lag` seconds after
    N's `brute_force` set, as its cached method state ages out (never when `lag` is
    None). Its clustered read returns a row brute force does not when `stray`. Its status
    holds a block per vector class when `blocks`, else a base build's flat method."""

    def __init__(
        self,
        tree: Path,
        clock: ManualClock,
        sets: list[float],
        *,
        carries: bool,
        clusters: bool,
        lag: float | None = 0.0,
        blocks: bool = True,
        stray: bool = False,
    ) -> None:
        (tree / "schemas" / "migrations").mkdir(parents=True)
        if carries:
            (tree / "schemas" / "migrations" / _VECTORS_IN_COPY).write_text("SELECT 1;\n")
        self.tree, self.clock, self.sets = tree, clock, sets
        self.clusters, self.lag, self.blocks, self.stray = clusters, lag, blocks, stray
        self.searched_at: list[float] = []

    def _status(self) -> dict[str, Any]:
        from server.core.vectors.index.classes import VECTOR_CLASSES

        if not self.blocks:
            return {"method": "brute_force"}
        whole = {"scope": "", "configured": "ivf", "source": "override", "phase": "queued"}
        return {
            "classes": [
                {"vector_class": c, "scopes": [whole] if c == "documents" else []}
                for c in VECTOR_CLASSES
            ]
        }

    def _method(self) -> str:
        if self.sets and self.lag is not None and self.clock.t >= self.sets[0] + self.lag:
            return "brute_force"
        return "ivf" if self.clusters else "brute_force"

    def call(self, _token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        assert body["namespace"] == "mixed-methods"
        if op == "knowledge.bulk_add":
            return {"written": [e["source_uri"] for e in body["entries"]]}
        if op == "knowledge.vector_search_status":
            return self._status()
        if op == "knowledge.vector_search_set":
            self.sets.append(self.clock.t)
            return {"changed": True}
        assert op == "knowledge.search"
        self.searched_at.append(self.clock.t)
        method = "brute_force" if body.get("brute_force") else self._method()
        hits = _STRAY_HITS if self.stray and method == "ivf" else _METHOD_HITS
        return {"results": hits, "vector_methods": [method]}


_N_1_CLUSTERS: Final = "N-1 searches a namespace whose stored method is ivf through its clusters"
_N_1_SCAN: Final = "N-1 searches a namespace whose stored method is ivf by the scan"
_N_CLUSTERS: Final = "N searches a namespace whose stored method is ivf through its clusters"
_N_1_AFTER: Final = "N-1 searches by the scan after N's brute_force set"


@pytest.mark.parametrize(
    ("base", "head", "failures"),
    [
        # Both builds serve `ivf`: clusters before the set, the scan once N-1's cache ages.
        pytest.param({"carries": True, "clusters": True, "lag": 30.0}, {}, [], id="both-ivf"),
        pytest.param(
            {"carries": False, "clusters": False, "blocks": False}, {}, [], id="base-scans"
        ),
        pytest.param({"carries": False, "clusters": False}, {}, [], id="base-blocks-scans"),
        pytest.param(
            {"carries": True, "clusters": False}, {}, [_N_1_CLUSTERS], id="base-scans-ivf"
        ),
        pytest.param({"carries": False, "clusters": True}, {}, [_N_1_SCAN], id="base-ivf-unserved"),
        pytest.param(
            {"carries": True, "clusters": True}, {"clusters": False}, [_N_CLUSTERS], id="n-scans"
        ),
        pytest.param(
            {"carries": True, "clusters": True}, {"stray": True}, [_N_CLUSTERS], id="n-other-rows"
        ),
        pytest.param(
            {"carries": True, "clusters": True, "lag": None}, {}, [_N_1_AFTER], id="base-stays"
        ),
    ],
)
def test_each_build_searches_a_stored_ivf_method_as_its_tree_serves_it(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    base: dict[str, Any],
    head: dict[str, Any],
    failures: list[str],
) -> None:
    """Fails when a build whose tree carries the migration that stores chunk vectors in
    the copy alone searches a stored `ivf` namespace other than through its clusters,
    when an earlier build does not scan it, when either ranks other rows than a brute
    force search, or when N-1 still reads the clusters one state cache period after N's
    `brute_force` set. N-1 is searched again until its cache ages out."""
    from server.core.vectors.index.domain import STATE_CACHE_SECONDS

    clock = ManualClock()
    monkeypatch.setattr(mixed_version, "time", clock)
    monkeypatch.setattr(mixed_version, "mint", lambda *_a, **_k: "token")
    monkeypatch.setattr(
        mixed_version,
        "sql",
        lambda _port, query, _params: "codes_first" if "argMax" in query else "",
    )
    sets: list[float] = []
    old = _MethodBuild(tmp_path / "base", clock, sets, **base)
    new = _MethodBuild(
        tmp_path / "head", clock, sets, **{"carries": True, "clusters": True, **head}
    )
    scenario = mixed_version.Scenario(old, new, new, 0)  # type: ignore[arg-type]
    scenario.vector_methods_across()
    assert scenario.failures == failures
    # The poll sleeps 2 s after a deadline check that passed.
    assert clock.t <= STATE_CACHE_SECONDS + 5 + 2
    if base.get("lag"):
        # N-1 is searched again until it names the scan, and no more.
        assert old.searched_at[-1] == sets[0] + base["lag"]
