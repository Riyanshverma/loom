"""`loom guardrails screen-terms` (the Python SDK's command) against a fake of the two term
ops that keeps a list as the server does.

These tests fail when the CLI's term id or term rules drift from the server's, when `set`
sends anything for a file with a problem or before its dry run ends, sends an add before a
remove or more than a batch in one call, when `list` stops before the last page or its
file form is not what `set` reads, when `add --file` names a term a later call refuses
by anything but its line or does not say what the calls before it sent, when `remove` of
a term nobody holds exits 0, and when a role refusal does not name the role.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_screen_terms

from server.knowledge.api.models_content_screen import (
    ContentScreenTermsListInput,
    ContentScreenTermsListOutput,
    ContentScreenTermsSetInput,
    ContentScreenTermsSetOutput,
    ScreenTermOut,
)
from server.knowledge.domain import screen
from tests.unit.test_cli_curator import _wired

LIST, SET = cli_screen_terms.LIST_OP, cli_screen_terms.SET_OP
CREATED = "2027-01-05T08:00:00Z"
# What the session stamps on a call: the org, and what an op that takes no namespace reads
# as ignored.
_STAMPED = ("org", "agent", "user_id", "session_id", "run_id", "namespace")


class _Terms:
    """The two term ops over one org's list, each body read through the op's input model.
    `refused` answers every call with that status and detail instead."""

    def __init__(self, live: dict[str, str] | None = None) -> None:
        self.live = {screen.term_id(t): (t, a) for t, a in (live or {}).items()}
        self.detectors = dict.fromkeys(screen.DETECTOR_KINDS, "redact")
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.refused: tuple[int, dict[str, Any]] | None = None

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]

    def _list(self, body: dict[str, Any]) -> ContentScreenTermsListOutput:
        asked = ContentScreenTermsListInput.model_validate(body)
        wanted = asked.contains.casefold()
        ids = sorted(
            i for i, (t, _) in self.live.items() if i > asked.after and wanted in t.casefold()
        )
        page = ids[: asked.limit]
        terms = [
            ScreenTermOut(
                term_id=i,
                term=self.live[i][0],
                action=self.live[i][1],  # type: ignore[arg-type]
                author="human:ann@example.com",
                created_at=CREATED,  # type: ignore[arg-type]
            )
            for i in page
        ]
        return ContentScreenTermsListOutput(
            terms=terms,
            detectors=self.detectors,  # type: ignore[arg-type]
            count=len(self.live),
            revision="a1b2c3d4e5f6",
            next_after=page[-1] if len(ids) > asked.limit else "",
        )

    def _set(self, body: dict[str, Any]) -> ContentScreenTermsSetOutput:
        asked = ContentScreenTermsSetInput.model_validate(body)
        removed = sum(1 for i in asked.remove if self.live.pop(i, None) is not None)
        added = 0
        for t in asked.add:
            i = screen.term_id(t.term)
            added += self.live.get(i, ("", ""))[1] != t.action
            self.live[i] = (t.term.strip(), t.action)
        self.detectors.update(asked.detectors)
        return ContentScreenTermsSetOutput(
            added=added, removed=removed, count=len(self.live), revision="0f1e2d3c4b5a"
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        assert body.get("org") == "acme", body
        for name in _STAMPED:
            body.pop(name, None)
        self.calls.append((op, body))
        if self.refused is not None:
            status, detail = self.refused
            return httpx.Response(status, json={"detail": detail})
        asked = {**body, "org": "acme"}
        answer = self._list(asked) if op == LIST else self._set(asked)
        assert op in (LIST, SET), op
        return httpx.Response(200, json=answer.model_dump(mode="json"))


def _server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **live: str) -> _Terms:
    return _wired(monkeypatch, tmp_path, _Terms(live))


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["guardrails", "screen-terms", *args, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _file(tmp_path: Path, text: str) -> str:
    path = tmp_path / "terms.txt"
    path.write_text(text, encoding="utf-8")
    return str(path)


@pytest.mark.parametrize(
    "term",
    [
        "Project Falcon",
        "  falcon  ",
        "ACME_internal",
        "straße",
        "",
        "   ",
        "-leading",
        "trailing.",
        "tab\tinside",
        "x" * 256,
        "x" * 257,
        "ünïcödé wörd",
    ],
)
def test_the_term_id_and_rules_are_the_servers(term: str) -> None:
    assert cli_screen_terms.screen_term_id(term) == screen.term_id(term)
    assert cli_screen_terms.screen_term_problem(term) == screen.term_problem(term)
    assert cli_screen_terms.TERM_MAX_CHARS == screen.TERM_MAX_CHARS
    assert cli_screen_terms.DETECTORS == screen.DETECTOR_KINDS
    assert cli_screen_terms.ACTIONS == screen.ACTIONS


def test_a_term_file_takes_an_action_per_line_and_names_each_problem_by_its_line() -> None:
    text = (
        "# reviewed terms\n"
        "\n"
        "Project Falcon\n"
        "block\tacme-internal-roadmap\n"
        "erase\tsomething\n"
        "-dash\n"
        "PROJECT FALCON\n"
    )
    entries, problems = cli_screen_terms.term_file(text, "redact")
    assert [v for v in entries.values()] == [
        (3, "Project Falcon", "redact"),
        (4, "acme-internal-roadmap", "block"),
    ]
    assert problems == [
        "line 5: unknown action 'erase'; use redact or block",
        "line 6: the term must start and end with a letter, a digit or an underscore",
        "line 7: the same term as line 3",
    ]


def test_set_removes_first_then_adds_what_the_file_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path, **{"Project Falcon": "redact", "old term": "block"})
    path = _file(tmp_path, "block\tProject Falcon\nnew term\n")
    code, out, _ = _run(capsys, "set", "--file", path)
    assert code == 0
    assert server.ops() == [LIST, SET, SET]
    assert server.calls[1][1] == {"remove": [screen.term_id("old term")]}
    assert server.calls[2][1] == {
        "add": [
            {"term": "Project Falcon", "action": "block"},
            {"term": "new term", "action": "redact"},
        ]
    }
    assert out.splitlines() == [
        "adds 2, removes 1",
        "- block  old term",
        "+ block  Project Falcon",
        "+ redact  new term",
    ]
    assert sorted(t for t, _ in server.live.values()) == ["Project Falcon", "new term"]
    # The file now equals the list: a second run sends nothing.
    code, out, _ = _run(capsys, "set", "--file", path)
    assert (code, out.strip()) == (0, "the list already equals the file")
    assert server.ops()[3:] == [LIST]


def test_a_dry_run_reads_the_list_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path, **{"old term": "redact"})
    code, out, _ = _run(capsys, "set", "--file", _file(tmp_path, "new term\n"), "--dry-run")
    assert code == 0 and server.ops() == [LIST]
    assert out.splitlines()[-1] == "dry run: nothing was sent"


def test_a_file_with_a_problem_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path)
    path = _file(tmp_path, "good term\nbad\tterm\n")
    code, _, err = _run(capsys, "set", "--file", path)
    assert code == 1 and server.calls == []
    assert "line 2: unknown action 'bad'; use redact or block" in err
    code, _, err = _run(capsys, "set", "--file", str(tmp_path / "missing.txt"))
    assert code == 2 and server.calls == [] and "cannot read" in err


def test_set_sends_at_most_a_batch_a_call_and_says_what_landed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path)
    path = _file(tmp_path, "".join(f"term {n}\n" for n in range(2500)))
    code, _, _ = _run(capsys, "set", "--file", path)
    assert code == 0
    sizes = [len(body["add"]) for op, body in server.calls if op == SET]
    assert sizes == [1000, 1000, 500] and len(server.live) == 2500


def test_a_refusal_on_the_way_stops_set_and_counts_what_landed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path)
    path = _file(tmp_path, "".join(f"term {n}\n" for n in range(2500)))
    landed: list[int] = []
    real = server._set

    def refuse_the_third(body: dict[str, Any]) -> ContentScreenTermsSetOutput:
        landed.append(1)
        if len(landed) == 2:
            server.refused = (422, {"code": "VALIDATION_FAILED", "message": "refused"})
        return real(body)

    monkeypatch.setattr(server, "_set", refuse_the_third)
    code, _, err = _run(capsys, "set", "--file", path)
    assert code == 1 and len(server.live) == 2000
    assert "sent 2000 of 2500 changes; run set again to send the rest" in err


def test_list_reads_every_page_and_its_file_form_is_what_set_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli_screen_terms, "PAGE", 2)
    live = {f"term {n}": ("block" if n % 2 else "redact") for n in range(5)}
    server = _server(monkeypatch, tmp_path, **live)
    code, out, _ = _run(capsys, "list", "--file-format")
    assert code == 0 and server.ops() == [LIST, LIST, LIST]
    entries, problems = cli_screen_terms.term_file(out, "redact")
    assert not problems and {t: a for _, t, a in entries.values()} == live
    code, out, _ = _run(capsys, "list")
    assert out.splitlines()[-2:] == [
        "detectors: email redact, phone redact, card redact",
        "5 terms, revision a1b2c3d4e5f6",
    ]
    assert len(out.splitlines()) == 7


def test_the_file_form_takes_no_filter_and_no_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path)
    for extra in (("--json",), ("--contains", "x")):
        code, _, err = _run(capsys, "list", "--file-format", *extra)
        assert code == 2 and "--file-format prints the whole list" in err
    assert server.calls == []


def test_add_counts_what_was_already_present(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path, **{"Project Falcon": "redact"})
    code, out, _ = _run(capsys, "add", "--file", _file(tmp_path, "project falcon\nnew one\n"))
    assert (code, out.strip()) == (0, "added 1, already present 1")
    code, out, _ = _run(capsys, "add", "Project Falcon", "--action", "block")
    assert (code, out.strip()) == (0, "added 1, already present 0")
    assert server.calls[-1][1] == {"add": [{"term": "Project Falcon", "action": "block"}]}
    code, _, err = _run(capsys, "add", "x.")
    assert code == 2 and "must start and end" in err


_ADD = "loom guardrails screen-terms add: "
_LANDED = "sent 1000 of 2500 terms, 999 of them new; run add again to send the rest"
_OVER = "The list would hold 2001 terms; outbound_screen_terms_max is 2000"


@pytest.mark.parametrize(
    ("message", "said"),
    [
        # The fourth term of the second call is the file's line 1005: line 1 is a comment.
        ("add[3]: the term is refused", [f"{_ADD}line 1005: the term is refused", _ADD + _LANDED]),
        # A refusal of the call, not of one term, is the server's own line.
        (_OVER, [_ADD + _LANDED, f"loom guardrails: [VALIDATION_FAILED] {_OVER}"]),
    ],
)
def test_add_file_names_the_line_a_later_call_refuses_and_counts_what_landed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    message: str,
    said: list[str],
) -> None:
    server = _server(monkeypatch, tmp_path, **{"term 0": "redact"})
    path = _file(tmp_path, "# reviewed\n" + "".join(f"term {n}\n" for n in range(2500)))
    real = server._set

    def refuse_the_second(body: dict[str, Any]) -> ContentScreenTermsSetOutput:
        server.refused = (422, {"code": "VALIDATION_FAILED", "message": message})
        return real(body)

    monkeypatch.setattr(server, "_set", refuse_the_second)
    code, out, err = _run(capsys, "add", "--file", path)
    assert (code, out) == (1, "") and server.ops() == [SET, SET]
    assert err.splitlines() == said and len(server.live) == 1000


def test_remove_takes_a_term_or_its_id_and_exits_1_for_no_such_term(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path, **{"Project Falcon": "redact", "other": "block"})
    code, _, _ = _run(capsys, "remove", "PROJECT FALCON")
    assert code == 0 and server.calls[-1][1] == {"remove": [screen.term_id("Project Falcon")]}
    code, _, _ = _run(capsys, "remove", screen.term_id("other"))
    assert code == 0 and not server.live
    code, _, err = _run(capsys, "remove", "Project Falcon")
    assert code == 1 and "no such term" in err


def test_detectors_print_with_no_flag_and_set_each_one_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path)
    code, out, _ = _run(capsys, "detectors", "--phone", "block")
    assert code == 0 and server.calls[-1] == (SET, {"detectors": {"phone": "block"}})
    code, out, _ = _run(capsys, "detectors")
    assert out.strip() == "detectors: email redact, phone block, card redact"


def test_a_403_names_the_role_needed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(monkeypatch, tmp_path)
    server.refused = (403, {"code": "AUTH_INSUFFICIENT", "message": "refused"})
    code, _, err = _run(capsys, "list")
    assert code == 1 and cli_screen_terms.NEEDS in err
