"""`loom suites` (the Python SDK's command): `list` and `show` read a namespace's
regression suites, `show --out` writes the file `publish` takes, `publish` prints what a
file would change and with `--apply` sends it, `retire` publishes a suite's cases with
nothing covered, `drafts dismiss` dismisses waiting drafts, `results` prints how the
cases went for one content and `submit` records a result set.

These tests fail when a body holds a field nobody gave or lacks one the operation
needs, when a dry run sends a write, when a file or a `name=value` argument names
another scope than the flags, when `drafts dismiss` takes an id for which the operation
refuses the whole list, when the file `show --out` writes is not the revision
read or is readable by others, when a publish or a retire that lost to a newer revision
exits 0, when a retire that left the documents covered says the suite is retired, when
a stored control character reaches the terminal, when a refusal hides the server's code
and when a note of the answer reaches standard output.
"""

from __future__ import annotations

import io
import json
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_proposals, cli_suites
from loom.cli_apply import APPLY_HINT
from pydantic import ValidationError

from server.cli.login import SDK_COMMANDS
from server.knowledge.api.models_suites import (
    KnowledgeSuitesDismissDraftsInput,
    KnowledgeSuitesDismissDraftsOutput,
    KnowledgeSuitesGetInput,
    KnowledgeSuitesGetOutput,
    KnowledgeSuitesListInput,
    KnowledgeSuitesListOutput,
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesPublishOutput,
    KnowledgeSuitesResultsInput,
    KnowledgeSuitesResultsOutput,
    KnowledgeSuitesSubmitResultsInput,
    KnowledgeSuitesSubmitResultsOutput,
    SuiteCase,
    SuiteDraft,
)
from server.knowledge.domain import suites
from tests.unit.cli_commands import parsed
from tests.unit.clock_fake import ManualClock
from tests.unit.test_cli_curator import _wired

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp()
AT = "2027-01-15 09:00:00.000"
EARLIER = "2027-01-13 12:00:00.000"
REPORT = "0123456789abcdef0123456789abcdef"
HASH = "ab" * 32
DRAFT, NO_DRAFT = "draft-3f9a1c0b7e42", "draft-000000000000"
BEARER = "private-admin-bearer"
SCOPE = {"org": "acme", "namespace": "team"}
# What the session stamps on every call.
SESSION = {"agent": "loom-cli", "user_id": "-", "session_id": "-", "run_id": "-"}
LIST, GET, PUBLISH = cli_suites.LIST_OP, cli_suites.GET_OP, cli_suites.PUBLISH_OP
DISMISS, RESULTS, SUBMIT = cli_suites.DISMISS_OP, cli_suites.RESULTS_OP, cli_suites.SUBMIT_OP
READ = (GET, {**SCOPE, "suite": "finance"})
KEPT = "kept (the file does not name them)"


def _case(case_id: str, kind: str = "expect", **more: Any) -> dict[str, Any]:
    """A case as `knowledge.suites.get` serves it."""
    return SuiteCase(case_id=case_id, kind=kind, **more).model_dump(mode="json")


REFUND = _case(
    "refund-window",
    prompt="How long does a customer have to ask for a refund?",
    expectation="Thirty days from delivery.",
    origin=[{"namespace": "team", "run_id": "run-1"}, {"namespace": "team", "report_id": REPORT}],
)
OLD = _case(
    "old-refund-window",
    "must_not_state",
    prompt="Is the refund window fourteen days?",
    withdrawn="The refund window is fourteen days.",
)
GIFT = {"prompt": "What is the refund window for a gift?", "expectation": "Thirty days."}
CASES = [REFUND, OLD]
# What `retire` publishes for the suite `_suite()` holds.
RETIRED = {"suite": "finance", "expected_revision": 5, "memory_keys": [], "memory_key_prefixes": []}
RETIRED |= {"cases": CASES}
NO_DOCUMENTS = {"source_uris": [], "source_uri_prefixes": []}


def _draft(prompt: str = GIFT["prompt"]) -> dict[str, Any]:
    case = _case(DRAFT, **{**GIFT, "prompt": prompt})
    fields = {"case_id": DRAFT, "case": case, "drafted_by": "process:agent-7"}
    return SuiteDraft(**fields, drafted_at=EARLIER).model_dump(mode="json")


def _suite(**more: Any) -> dict[str, Any]:
    """A suite's current revision with one waiting draft, as `knowledge.suites.get`
    serves it."""
    fields = {
        "revision": 5,
        "memory_keys": ["billing/refund-window"],
        "memory_key_prefixes": ["billing/plans/"],
        "cases": CASES,
        "written_by": "human:ann",
        "written_at": AT,
        "drafts": [_draft()],
        "required": True,
        **more,
    }
    return KnowledgeSuitesGetOutput(found=True, **fields).model_dump(mode="json")


def _file(**more: Any) -> dict[str, Any]:
    """A suite file that holds what `_suite()` holds, without its document lists."""
    fields = {
        "suite": "finance",
        "expected_revision": 5,
        "memory_keys": ["billing/refund-window"],
        "memory_key_prefixes": ["billing/plans/"],
        "cases": CASES,
    }
    return {**fields, **more}


RESULT_FILE = {
    "suite": "finance",
    "revision": 5,
    "memory_key": "billing/refund-window",
    "content_sha256": HASH,
    "outcomes": [
        {"case_id": "refund-window", "candidate": "fail", "baseline": "pass"},
        {"case_id": "old-refund-window", "candidate": "pass"},
    ],
    "config": {"model": "example-model", "trials": "3 of 3"},
}
RECORDED = {
    "covered": True,
    "suite": "finance",
    "revision": 5,
    "required": True,
    "state": "failed",
    "passed": 1,
    "failed": 1,
    "runner": "process:ci-runner",
    "config": {"model": "example-model", "grader": "rubric", "trials": "3 of 3"},
    "recorded_at": AT,
    "earlier": 2,
    "earlier_failed": 1,
    "cases": [
        {"case_id": "refund-window", "kind": "expect", "baseline": "pass", "candidate": "fail"},
        {"case_id": "old-refund-window", "kind": "must_not_state", "baseline": ""},
    ],
}
RECORDED["cases"][0]["change"] = "regressed"
RECORDED["cases"][1] |= {"candidate": "pass", "change": "no_baseline"}


class _Server:
    """A deployment's six suite operations. Each body is read through the operation's
    input model and kept without the session's own identity, and each answer is its
    output model's. `suites` holds what `get` serves by name, `heads` what `list`
    serves, `results` what `results` serves and `published` what a publish answers
    (by default it writes the next revision). `refusals` refuses one operation while
    the others are served, `lacks` names fields this deployment serves a call without
    and reports as ignored, and `extra` lays keys over one operation's answer."""

    def __init__(self, suites: dict[str, dict[str, Any]] | None = None) -> None:
        self.suites = suites or {}
        self.heads: list[dict[str, Any]] = []
        self.results: dict[str, Any] = {"covered": False}
        self.published: dict[str, Any] | None = None
        self.refusals: dict[str, tuple[int, dict[str, Any]]] = {}
        self.lacks: set[str] = set()
        self.extra: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]

    def _get(self, body: dict[str, Any]) -> KnowledgeSuitesGetOutput:
        asked = KnowledgeSuitesGetInput.model_validate(body)
        held = self.suites.get(asked.suite)
        if held is None or asked.revision > held["revision"]:
            return KnowledgeSuitesGetOutput(found=False)
        if asked.revision:
            # A read that names a revision serves no draft.
            held = {**held, "revision": asked.revision, "drafts": []}
        return KnowledgeSuitesGetOutput(**held)

    def _submitted(self, body: dict[str, Any]) -> KnowledgeSuitesSubmitResultsOutput:
        sent = KnowledgeSuitesSubmitResultsInput.model_validate(body)
        went = [outcome.candidate for outcome in sent.outcomes]
        counts = {name: went.count(name) for name in ("pass", "fail", "unavailable")}
        state = "failed" if counts["fail"] else "missing" if counts["unavailable"] else "satisfied"
        return KnowledgeSuitesSubmitResultsOutput(
            state=state,
            passed=counts["pass"],
            failed=counts["fail"],
            unavailable=counts["unavailable"],
        )

    def _answer(self, op: str, body: dict[str, Any]) -> Any:
        if op == LIST:
            KnowledgeSuitesListInput.model_validate(body)
            return KnowledgeSuitesListOutput(suites=self.heads)
        if op == GET:
            return self._get(body)
        if op == PUBLISH:
            sent = KnowledgeSuitesPublishInput.model_validate(body)
            wrote = {"written": True, "revision": sent.expected_revision + 1}
            wrote["required"] = bool(sent.required)
            return KnowledgeSuitesPublishOutput(**(self.published or wrote))
        if op == DISMISS:
            named = KnowledgeSuitesDismissDraftsInput.model_validate(body)
            waiting = {draft["case_id"] for draft in self.suites[named.suite]["drafts"]}
            return KnowledgeSuitesDismissDraftsOutput(dismissed=len(waiting & set(named.case_ids)))
        if op == RESULTS:
            KnowledgeSuitesResultsInput.model_validate(body)
            return KnowledgeSuitesResultsOutput(**self.results)
        assert op == SUBMIT, op
        return self._submitted(body)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        assert set(SESSION) <= set(body), body
        # A null the file holds is kept: only the session's own values are left out.
        self.calls.append((op, {k: v for k, v in body.items() if (k, v) not in SESSION.items()}))
        if op in self.refusals:
            status, detail = self.refusals[op]
            return httpx.Response(status, json={"detail": detail})
        ignored = sorted(self.lacks & set(body))
        served = {name: value for name, value in body.items() if name not in ignored}
        answer = self._answer(op, served).model_dump(mode="json")
        notes = {"ignored_args": ignored} if ignored else {}
        return httpx.Response(200, json={**answer, **notes, **self.extra.get(op, {})})


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(NOW).time)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    """A deployment that holds the suite `finance`."""
    return _wired(monkeypatch, tmp_path, _Server({"finance": _suite()}))


def _run(capsys: pytest.CaptureFixture[str], *args: str, org: bool = True) -> tuple[int, str, str]:
    """Run `loom suites <args> --namespace team`, with `--org acme` unless `org` is off."""
    scope = ("--namespace", "team", *(("--org", "acme") if org else ()))
    code = cli.main(["suites", *args, *scope])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _usage(capsys: pytest.CaptureFixture[str], *args: str) -> str:
    """What argparse says on standard error when it refuses `args` with exit 2."""
    with pytest.raises(SystemExit) as refused:
        _run(capsys, *args)
    assert refused.value.code == 2
    return capsys.readouterr().err


def _written(tmp_path: Path, held: object, name: str = "suite.json") -> str:
    """The path of a file under `tmp_path` that holds `held` as JSON."""
    path = tmp_path / name
    path.write_text(json.dumps(held), encoding="utf-8")
    return str(path)


def _piped(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    """Standard input that holds `data`. Its text layer decodes as Latin-1, which takes
    every byte: a command that reads the text and not the bytes gets no UTF-8."""
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data), encoding="latin-1"))


def _cells(text: str) -> list[list[str]]:
    """The lines of a listing, each split at two spaces or more."""
    return [re.split(r" {2,}", line.strip()) for line in text.split("\n") if line]


def test_the_command_is_in_both_command_lists() -> None:
    assert "suites" in cli.COMMANDS and "suites" in SDK_COMMANDS
    assert ("suites", cli_suites) in cli.FAMILIES
    assert len(SDK_COMMANDS["suites"]) <= 200


def test_list_prints_one_line_per_suite(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    head = {"written_by": "human:ann", "written_at": AT, "memory_key_prefixes": []}
    covers = {**head, "memory_keys": ["billing/refund-window"]}
    server.heads = [
        {**covers, "suite": "finance", "revision": 5, "required": True, "pending_drafts": 2}
        | {"case_counts": {"expect": 2, "must_not_state": 1}},
        {**covers, "suite": "support", "revision": 1, "case_counts": {"expect": 1}},
        {
            **head,
            "suite": "legacy",
            "revision": 9,
            "memory_keys": [],
            "case_counts": {"decline": 2},
        },
    ]
    code, out, err = _run(capsys, "list")
    assert (code, err) == (0, "")
    assert _cells(out) == [
        ["finance", "revision 5", "required", "3 cases", "2 drafts waiting"],
        ["support", "revision 1", "not required", "1 case", "0 drafts waiting"],
        ["legacy", "revision 9", "not required", "2 cases", "0 drafts waiting", "retired"],
    ]
    # Each column starts where the widest cell above or below it lets it.
    assert len({line.index("revision") for line in out.split("\n") if line}) == 1
    assert server.calls == [(LIST, SCOPE)]
    code, out, err = _run(capsys, "list", "--json")
    assert (code, err) == (0, "")
    assert [row["suite"] for row in json.loads(out)["suites"]] == ["finance", "support", "legacy"]
    # A suite that covers only documents is not retired, and a row without the draft
    # count, from a server that holds no drafts, has none waiting.
    documents = {"suite": "docs", "revision": 2, "source_uri_prefixes": ["docs/"]}
    assert _cells(cli_suites.render_list({"suites": [documents]})) == [
        ["docs", "revision 2", "not required", "0 cases", "0 drafts waiting"]
    ]
    server.heads = []
    code, out, _ = _run(capsys, "list")
    assert (code, out) == (0, "This namespace has no regression suite.\n")


def test_show_prints_selections_cases_and_waiting_drafts(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "show", "finance")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "finance  revision 5  required",
        "  published by       human:ann  2027-01-15T09:00:00 (3h ago)",
        "  memory keys        1",
        "    billing/refund-window",
        "  key prefixes       1",
        "    billing/plans/",
        "  documents          0",
        "  document prefixes  0",
        "  cases              2",
        "    refund-window  expect",
        "      prompt       How long does a customer have to ask for a refund?",
        "      expectation  Thirty days from delivery.",
        f"      origin       run team/run-1; report team/{REPORT}",
        "    old-refund-window  must_not_state",
        "      prompt       Is the refund window fourteen days?",
        "      withdrawn    The refund window is fourteen days.",
        "  drafts             1 waiting",
        "    draft-3f9a1c0b7e42  expect  by process:agent-7, 2d ago",
        "      prompt       What is the refund window for a gift?",
        "      expectation  Thirty days.",
        "",
    ]
    # The current revision is read: the body names none.
    assert server.calls == [READ]
    code, out, err = _run(capsys, "show", "finance", "--json")
    assert (code, err) == (0, "") and json.loads(out) == _suite()
    # A draft is an agent's text: a line break or a control character in it is shown,
    # never sent to the terminal.
    documents = {"source_uris": ["docs/refunds.md"], "source_uri_prefixes": ["docs/billing/"]}
    hostile = _draft("Line one\x1b[31m\nline two")
    server.suites["finance"] = _suite(drafts=[hostile], required=False, **documents)
    code, out, _ = _run(capsys, "show", "finance")
    lines = out.split("\n")
    assert code == 0 and lines[0] == "finance  revision 5  not required"
    assert lines[6:10] == [
        "  documents          1",
        "    docs/refunds.md",
        "  document prefixes  1",
        "    docs/billing/",
    ]
    assert lines[-4:-2] == [
        "    draft-3f9a1c0b7e42  expect  by process:agent-7, 2d ago",
        "      prompt       Line one\\x1b[31m\\nline two",
    ]


def test_show_of_a_revision_sends_it_and_prints_no_drafts(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "show", "finance", "--revision", "3")
    assert (code, err) == (0, "")
    assert server.calls == [(GET, {**SCOPE, "suite": "finance", "revision": 3})]
    lines = out.split("\n")
    assert lines[0] == "finance  revision 3  required"
    # The operation serves drafts with the current revision only: the block is left out.
    assert lines[-3:] == [
        "      prompt       Is the refund window fourteen days?",
        "      withdrawn    The refund window is fourteen days.",
        "",
    ]
    assert not any("drafts" in line for line in lines)


# The evidence `refund-window` pins: a document, at the revision and digest stored.
PIN = {
    "kind": "document_revision",
    "namespace": "",
    "key": "docs/refunds.md",
    "path": "",
    "revision": "4",
    "digest": "c" * 64,
}
FILE_PIN = {**PIN, "kind": "commit", "key": "", "path": "src/refunds.py", "revision": "d" * 40}
PINNED = {**REFUND, "pins": [PIN]}


def test_show_marks_a_drifted_case_and_prints_each_pin(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    pinned = {**REFUND, "pins": [PIN, FILE_PIN]}
    server.suites["finance"] = _suite(cases=[pinned, OLD], drifted=["refund-window"])
    code, out, err = _run(capsys, "show", "finance")
    assert (code, err) == (0, "")
    lines = out.split("\n")
    assert lines[8:15] == [
        "  cases              2, 1 drifted",
        "    refund-window  expect  drifted",
        "      prompt       How long does a customer have to ask for a refund?",
        "      expectation  Thirty days from delivery.",
        f"      origin       run team/run-1; report team/{REPORT}",
        "      pin          document_revision docs/refunds.md @ 4 cccccccccccc",
        f"      pin          commit src/refunds.py @ {'d' * 40} cccccccccccc",
    ]
    assert lines[15] == "    old-refund-window  must_not_state"


def test_show_of_a_missing_suite_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv, said in (
        (("show", "ghost"), "team has no suite ghost"),
        (("show", "ghost", "--revision", "3"), "team has no suite ghost, or the suite has"),
        (("show", "finance", "--revision", "9"), "team has no suite finance, or the suite has"),
    ):
        revision = f" no revision {argv[-1]}" if "--revision" in argv else ""
        for flags in ((), ("--json",)):
            code, out, err = _run(capsys, *argv, *flags)
            assert (code, out) == (1, "")
            assert err == f"loom suites show: {said}{revision}\n"


def test_the_publish_command_of_show_out_carries_the_session_options(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the publish command `show --out` prints leaves out the `--server` the
    suite was read from: copied, it publishes the file on the default session's server.
    Fails too when a file path that holds a space reaches the next run as two words."""
    folder = tmp_path / "my suites"
    folder.mkdir()
    path = folder / "suite.json"
    flags = ("show", "finance", "--out", str(path), "--server", "https://loom.example")
    code, out, err = _run(capsys, *flags)
    assert (code, err) == (0, "")
    command = out.split("\n")[1].removeprefix("publish it with: ")
    again = parsed(command)
    assert (again.action, again.file, again.namespace) == ("publish", str(path), "team")
    assert (again.org, again.server, again.profile) == ("acme", "https://loom.example", None)
    assert command.endswith(" --namespace team --org acme --server https://loom.example")
    # A run given no session option prints none.
    plain = tmp_path / "suite.json"
    _, out, _ = _run(capsys, "show", "finance", "--out", str(plain), org=False)
    assert out.split("\n")[1] == (
        f"publish it with: python -m loom suites publish {plain} --namespace team"
    )


def test_show_out_writes_the_file_publish_takes(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "suite.json"
    path.write_text("an earlier file", encoding="utf-8")
    path.chmod(0o644)
    code, out, err = _run(capsys, "show", "finance", "--out", str(path))
    assert (code, err) == (0, "")
    publish = f"publish it with: python -m loom suites publish {path} --namespace team"
    assert out.split("\n") == [
        f"wrote finance revision 5 (2 cases) to {path}",
        f"{publish} --org acme",
        "",
    ]
    assert server.calls == [READ]
    text = path.read_text(encoding="utf-8")
    held = json.loads(text)
    # The file holds the expectations an agent under test is graded against.
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert text == json.dumps(held, indent=2, ensure_ascii=False) + "\n"
    assert list(held) == [
        "suite",
        "expected_revision",
        "memory_keys",
        "memory_key_prefixes",
        "source_uris",
        "source_uri_prefixes",
        "cases",
        "required",
    ]
    assert held == {**_file(), **NO_DOCUMENTS, "required": True}
    # The file is the revision read: a publish of it changes nothing.
    code, out, err = _run(capsys, "publish", str(path))
    already = "finance: the file is revision 5 already; --apply would publish nothing\n"
    assert (code, out, err) == (0, already, "")
    assert server.ops() == [GET, GET]
    # A file made from a past revision names that revision.
    code, out, _ = _run(capsys, "show", "finance", "--revision", "3", "--out", str(path), org=False)
    assert code == 0 and out.split("\n")[1] == publish
    assert json.loads(path.read_text(encoding="utf-8"))["expected_revision"] == 3
    # A server that serves no document list and no requirement: the file names neither,
    # so a publish of it keeps what the suite has.
    behind = cli_suites.publish_body("finance", {"revision": 2, "cases": [OLD]})
    assert list(behind) == ["suite", "expected_revision", "memory_keys", "memory_key_prefixes"] + [
        "cases"
    ]
    assert (behind["memory_keys"], behind["memory_key_prefixes"]) == ([], [])


def test_show_out_checks_the_path_before_the_request(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    absent = tmp_path / "absent" / "suite.json"
    for out_path, why in (
        ("-", "takes a file name"),
        (str(absent), f"the folder of {absent} does not exist"),
        (str(tmp_path), f"{tmp_path} cannot be written"),
    ):
        code, out, err = _run(capsys, "show", "finance", "--out", out_path)
        assert (code, out) == (2, "")
        assert err == f"loom suites show: --out: {why}\n"
    assert "not allowed with argument" in _usage(capsys, "show", "finance", "--out", "f", "--json")
    assert server.calls == []
    # A suite that does not exist writes no file.
    path = tmp_path / "ghost.json"
    code, out, err = _run(capsys, "show", "ghost", "--out", str(path))
    assert (code, out, err) == (1, "", "loom suites show: team has no suite ghost\n")
    assert not path.exists()


def test_the_file_show_writes_is_the_current_document() -> None:
    """Fails when a publish of the file `show --out` writes would change the stored
    cases, or be refused: `retire` sends the cases as they were read."""
    origin = [{"namespace": "team", "run_id": "run-1"}, {"namespace": "team", "report_id": REPORT}]
    stored = [
        {**REFUND, "origin": suites.stored_origin(origin, "case 'refund-window'")},
        {**OLD, "origin": []},
    ]
    served = [
        {
            **case,
            "origin": [suites.served_entry((o["namespace"], o["run_id"])) for o in case["origin"]],
        }
        for case in stored
    ]
    # Both kinds of entry are served, each under its own field.
    assert sorted(o["run_id"] or o["report_id"] for o in served[0]["origin"]) == [REPORT, "run-1"]
    answer = _suite(cases=served)
    body = cli_suites.publish_body("finance", answer)
    sent = KnowledgeSuitesPublishInput.model_validate({**SCOPE, **body})
    again = suites.with_stored_origins([case.model_dump() for case in sent.cases], stored)
    assert suites.canonical(again) == suites.canonical(stored)
    assert (sent.expected_revision, sent.required) == (5, True)


def test_publish_is_a_dry_run_that_prints_the_diff(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.suites["finance"] = _suite(required=False, source_uris=["docs/refunds.md"])
    added = _case("gift-refund", **GIFT)
    changed = {**REFUND, "expectation": "Sixty days from delivery.", "origin": []}
    path = _written(
        tmp_path,
        _file(
            memory_keys=["billing/refunds"],
            source_uri_prefixes=None,
            cases=[added, changed],
            required=True,
        ),
    )
    code, out, err = _run(capsys, "publish", path)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would publish finance: revision 5 -> 6",
        "  memory keys        1 added, 1 removed",
        "    - billing/refund-window",
        "    + billing/refunds",
        "  key prefixes       no change",
        f"  documents          {KEPT}",
        f"  document prefixes  {KEPT}",
        "  cases              2 -> 2: 1 added, 1 removed, 1 changed",
        "    + gift-refund",
        "    - old-refund-window",
        "    ~ refund-window",
        "  required           no -> yes",
        APPLY_HINT,
        "",
    ]
    # The read alone: a dry run sends no write.
    assert server.calls == [READ]
    # A document list the file names is compared as a set, and an origin is not
    # compared: the server keeps the stored one.
    path = _written(
        tmp_path,
        _file(
            memory_keys=["billing/refund-window", "billing/refund-window"],
            source_uris=[],
            cases=[OLD, {**REFUND, "origin": []}],
            required=False,
        ),
    )
    code, out, _ = _run(capsys, "publish", path)
    assert code == 0 and out.split("\n") == [
        "would publish finance: revision 5 -> 6",
        "  memory keys        no change",
        "  key prefixes       no change",
        "  documents          0 added, 1 removed",
        "    - docs/refunds.md",
        f"  document prefixes  {KEPT}",
        "  cases              2, no change",
        "  required           no change (no)",
        APPLY_HINT,
        "",
    ]


def test_publish_dry_run_marks_a_waiting_draft_the_file_takes(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    taken = _case(DRAFT, **GIFT)
    path = _written(tmp_path, _file(cases=[*CASES, taken, _case("draft-ffffffffffff", **GIFT)]))
    code, out, _ = _run(capsys, "publish", path)
    assert code == 0 and out.split("\n")[5:] == [
        "  cases              2 -> 4: 2 added, 0 removed, 0 changed",
        f"    + {DRAFT} (a waiting draft)",
        "    + draft-ffffffffffff",
        "  required           kept (the file does not name it)",
        APPLY_HINT,
        "",
    ]


def test_publish_dry_run_compares_pins_and_repin_empties_them(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run calls a file that keeps every pin a change, misses a pin
    added or a case re-pinned, or when `--repin` leaves a revision or a digest in the
    body."""
    server.suites["finance"] = _suite(cases=[PINNED, OLD], drifted=["refund-window"])
    # what `show --out` wrote: every pin as stored
    path = _written(tmp_path, _file(cases=[PINNED, OLD]))
    code, out, _ = _run(capsys, "publish", path)
    assert (
        code == 0
        and out == "finance: the file is revision 5 already; --apply would publish nothing\n"
    )
    code, out, _ = _run(capsys, "publish", path, "--repin")
    assert code == 0 and out.split("\n")[5:8] == [
        "  cases              2 -> 2: 0 added, 0 removed, 1 changed",
        "    ~ refund-window (drifted, re-pinned)",
        "  required           kept (the file does not name it)",
    ]
    # a pin added to a case that holds none is a change
    added = _written(tmp_path, _file(cases=[PINNED, {**OLD, "pins": [FILE_PIN]}]), "added.json")
    code, out, _ = _run(capsys, "publish", added)
    assert code == 0 and "    ~ old-refund-window" in out.split("\n")
    server.calls.clear()
    code, _, err = _run(capsys, "publish", path, "--repin", "--apply")
    assert (code, err) == (0, "")
    ((op, sent),) = server.calls
    emptied = {**PIN, "revision": "", "digest": ""}
    assert op == PUBLISH and sent["cases"] == [{**PINNED, "pins": [emptied]}, OLD]
    # A case that did not drift is a change too: its item may be at a new revision with
    # the same digest, which the publish stores and the dry run does not read.
    server.suites["finance"] = _suite(cases=[PINNED, OLD])
    code, out, _ = _run(capsys, "publish", path, "--repin")
    assert code == 0 and out.split("\n")[:7] == [
        "would publish finance: revision 5 -> 6",
        "  memory keys        no change",
        "  key prefixes       no change",
        "  documents          kept (the file does not name them)",
        "  document prefixes  kept (the file does not name them)",
        "  cases              2 -> 2: 0 added, 0 removed, 1 changed",
        "    ~ refund-window (re-pinned)",
    ]


def test_publish_dry_run_of_a_new_suite(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _written(tmp_path, _file(suite="billing", expected_revision=0, cases=[OLD]))
    code, out, err = _run(capsys, "publish", path)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would create billing in team",
        "  memory keys        1 added, 0 removed",
        "    + billing/refund-window",
        "  key prefixes       1 added, 0 removed",
        "    + billing/plans/",
        f"  documents          {KEPT}",
        f"  document prefixes  {KEPT}",
        "  cases              0 -> 1: 1 added, 0 removed, 0 changed",
        "    + old-refund-window",
        "  required           kept (the file does not name it)",
        APPLY_HINT,
        "",
    ]
    assert server.calls == [(GET, {**SCOPE, "suite": "billing"})]


def test_publish_dry_run_says_when_the_file_was_made_from_another_revision(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stale = _written(tmp_path, _file(expected_revision=3, cases=[OLD]))
    code, out, err = _run(capsys, "publish", stale)
    lines = out.split("\n")
    assert (code, err) == (0, "") and lines[0] == "would publish finance: revision 5 -> 6"
    assert lines[-2] == (
        "finance is at revision 5 and this file was made from revision 3: --apply would be"
        ' refused. Read revision 5, merge, and set "expected_revision" to 5.'
    )
    assert APPLY_HINT not in out
    ghost = _written(tmp_path, _file(suite="ghost", expected_revision=2))
    code, out, err = _run(capsys, "publish", ghost)
    lines = out.split("\n")
    assert (code, err) == (0, "") and lines[0] == "would publish ghost: revision 0 -> 1"
    assert lines[-2] == (
        "team has no suite ghost and this file was made from revision 2: --apply would be"
        ' refused. Set "expected_revision" to 0 to create it.'
    )
    assert APPLY_HINT not in out
    # The server compares the document before the revision: a file that holds the
    # current document publishes nothing, whatever revision it names.
    same = _written(tmp_path, _file(expected_revision=3))
    code, out, _ = _run(capsys, "publish", same)
    assert (code, out) == (
        0,
        "finance: the file is revision 5 already; --apply would publish nothing\n",
    )
    assert server.ops() == [GET] * 3


def test_publish_dry_run_with_json_prints_the_body_and_sends_nothing(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = _file(required=True, source_uris=["docs/refunds.md"])
    code, out, err = _run(capsys, "publish", _written(tmp_path, body), "--json")
    assert (code, err) == (0, f"{APPLY_HINT}\n")
    assert json.loads(out) == body
    assert server.calls == []


def test_publish_apply_sends_the_file_as_the_body(
    server: _Server,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _file(required=True, source_uri_prefixes=None)
    path = _written(tmp_path, body)
    code, out, err = _run(capsys, "publish", path, "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "published finance revision 6: 2 cases, required",
        f'Set "expected_revision" to 6 in {path} before its next change.',
        "",
    ]
    # One call and no read: the file's object, nothing added and nothing removed.
    assert server.calls == [(PUBLISH, {**SCOPE, **body})]
    _piped(monkeypatch, json.dumps(_file(cases=[OLD])).encode())
    code, out, err = _run(capsys, "publish", "-", "--apply")
    assert (code, out, err) == (0, "published finance revision 6: 1 case\n", "")
    assert server.calls[-1] == (PUBLISH, {**SCOPE, **_file(cases=[OLD])})
    # Standard input is UTF-8 as a file is, whatever the locale's encoding.
    asked = {**OLD, "prompt": "Is the refund window fourteen days for a €5 order?"}
    _piped(monkeypatch, json.dumps(_file(cases=[asked]), ensure_ascii=False).encode())
    code, out, err = _run(capsys, "publish", "-", "--apply")
    assert (code, out, err) == (0, "published finance revision 6: 1 case\n", "")
    assert server.calls[-1][1]["cases"][0]["prompt"] == asked["prompt"]
    code, out, _ = _run(capsys, "publish", path, "--apply", "--json")
    assert code == 0 and json.loads(out) == {
        "written": True,
        "conflict": False,
        "revision": 6,
        "required": True,
    }


def test_a_publish_that_lost_to_a_newer_revision_exits_1(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _written(tmp_path, _file())
    server.published = {"written": False, "conflict": True, "revision": 7}
    moved = (
        "loom suites publish: finance is at revision 7; this file was made from revision 5."
        " Nothing was published.\n"
    )
    code, out, err = _run(capsys, "publish", path, "--apply")
    assert (code, out, err) == (1, "", moved)
    code, out, err = _run(capsys, "publish", path, "--apply", "--json")
    assert (code, err) == (1, moved)
    assert json.loads(out) == {"written": False, "conflict": True, "revision": 7, "required": False}
    # A conflict at revision 0: the suite does not exist.
    server.published = {"written": False, "conflict": True, "revision": 0}
    code, out, err = _run(capsys, "publish", path, "--apply")
    assert (code, out) == (1, "")
    assert err == (
        "loom suites publish: team has no suite finance; this file was made from revision 5."
        ' Set "expected_revision" to 0 to create it. Nothing was published.\n'
    )
    assert server.ops() == [PUBLISH] * 3


def test_a_publish_of_the_current_document_exits_0(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.published = {"written": False, "revision": 5, "required": True}
    code, out, err = _run(capsys, "publish", _written(tmp_path, _file()), "--apply")
    held = "finance: revision 5 already holds this file; nothing was published\n"
    assert (code, out, err) == (0, held, "")


def test_a_refusal_prints_the_servers_code_and_exits_1(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _written(tmp_path, _file())
    overlap = "key 'billing/refund-window' is covered by suite 'billing'"
    server.refusals[PUBLISH] = (409, {"code": "PRECONDITION_FAILED", "message": overlap})
    code, out, err = _run(capsys, "publish", path, "--apply")
    assert (code, out) == (1, "")
    assert err == f"loom suites: [PRECONDITION_FAILED] {overlap}\n"
    rule = "case 'refund-window': kind 'expect' needs `expectation`"
    invalid = {"code": "VALIDATION_FAILED", "message": "the request is not valid"}
    server.refusals[PUBLISH] = (422, {**invalid, "errors": [{"loc": ["cases", 0], "msg": rule}]})
    code, out, err = _run(capsys, "publish", path, "--apply")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        "loom suites: [VALIDATION_FAILED] the request is not valid",
        f"  cases.0: {rule}",
    ]
    server.refusals[LIST] = (403, {"code": "AUTH_INSUFFICIENT", "message": "admin only"})
    code, out, err = _run(capsys, "list")
    assert (code, out) == (1, "") and "[AUTH_INSUFFICIENT] admin only" in err
    assert BEARER not in err and BEARER not in out
    assert server.ops() == [PUBLISH, PUBLISH, LIST]


def test_a_file_that_cannot_be_published_is_a_usage_error(
    server: _Server,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def without(name: str) -> dict[str, Any]:
        return {key: value for key, value in _file().items() if key != name}

    whole = '"expected_revision" must be a whole number; 0 creates the suite'
    cases = '"cases" must be a list of cases, each with a "case_id"'
    refused: list[tuple[object, str]] = [
        ([_file()], "must hold a JSON object"),
        (_file(org="other"), 'names "org": --org and --namespace name them'),
        (_file(namespace="other"), 'names "namespace": --org and --namespace name them'),
        (without("suite"), 'holds no "suite"'),
        (_file(suite=5), 'holds no "suite"'),
        (without("expected_revision"), whole),
        (_file(expected_revision=True), whole),
        (_file(expected_revision="5"), whole),
        (without("memory_keys"), '"memory_keys" must be a list of text'),
        (_file(memory_key_prefixes=[1]), '"memory_key_prefixes" must be a list of text'),
        (_file(memory_keys=None), '"memory_keys" must be a list of text'),
        (_file(source_uris="docs/"), '"source_uris" must be a list of text'),
        (_file(source_uri_prefixes=[None]), '"source_uri_prefixes" must be a list of text'),
        (without("cases"), cases),
        (_file(cases=[{"kind": "expect"}]), cases),
        (_file(cases=["refund-window"]), cases),
    ]
    for at, (held, why) in enumerate(refused):
        path = _written(tmp_path, held)
        # With and without `--apply`: the file is checked before any request.
        code, out, err = _run(capsys, "publish", path, *(("--apply",) if at % 2 else ()))
        assert (code, out) == (2, ""), why
        assert err == f"loom suites publish: {path}: {why}\n"
    path = tmp_path / "suite.json"
    for text in (b"\xff\xfe{}", b'{"suite": '):
        path.write_bytes(text)
        code, out, err = _run(capsys, "publish", str(path), "--apply")
        assert (code, out) == (2, "")
        assert err == f"loom suites publish: {path}: is not UTF-8 JSON\n"
    path.unlink()
    code, out, err = _run(capsys, "publish", str(path))
    assert (code, out) == (2, "")
    assert err == f"loom suites publish: {path}: cannot read: No such file or directory\n"
    _piped(monkeypatch, json.dumps(_file(org="other")).encode())
    code, out, err = _run(capsys, "publish", "-", "--apply")
    assert (code, out) == (2, "")
    assert err == (
        'loom suites publish: standard input: names "org": --org and --namespace name them\n'
    )
    _piped(monkeypatch, b"\xff\xfe{}")
    code, out, err = _run(capsys, "publish", "-", "--apply")
    assert (code, out) == (2, "")
    assert err == "loom suites publish: standard input: is not UTF-8 JSON\n"
    assert server.calls == []


def test_a_results_file_that_cannot_be_sent_is_a_usage_error(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "results.json"
    for apply in ((), ("--apply",)):
        code, out, err = _run(capsys, "submit", str(path), *apply)
        assert (code, out) == (2, "")
        assert err == f"loom suites submit: {path}: cannot read: No such file or directory\n"
        for text, why in (
            ("{not json", "is not UTF-8 JSON"),
            (json.dumps([RESULT_FILE]), "must hold a JSON object"),
            (json.dumps({**RESULT_FILE, "org": "other"}), 'names "org"'),
            (json.dumps({**RESULT_FILE, "namespace": "other"}), 'names "namespace"'),
        ):
            path.write_text(text, encoding="utf-8")
            code, out, err = _run(capsys, "submit", str(path), *apply)
            assert (code, out) == (2, "")
            assert err.startswith(f"loom suites submit: {path}: {why}")
        path.unlink()
    assert server.calls == []


def test_a_name_value_argument_is_a_usage_error(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a token names the scope of a call: only `--namespace` and `--org` do."""
    assert "unrecognized arguments: namespace=other" in _usage(capsys, "list", "namespace=other")
    assert "unrecognized arguments: org=other" in _usage(capsys, "show", "finance", "org=other")
    assert "unrecognized arguments: required=true" in _usage(
        capsys, "retire", "finance", "required=true"
    )
    assert server.calls == []


def test_retire_is_a_dry_run_that_reads_the_suite(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "retire", "finance")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would retire finance at revision 5: it stops covering 1 memory key, 1 key prefix, "
        "0 documents and 0 document prefixes, and keeps its 2 cases",
        "finance is required: once it is retired, a change to what it covered needs no checks.",
        APPLY_HINT,
        "",
    ]
    assert server.calls == [READ]
    code, out, err = _run(capsys, "retire", "finance", "--json")
    assert (code, err) == (0, f"{APPLY_HINT}\n")
    assert json.loads(out) == RETIRED
    assert server.ops() == [GET, GET]
    server.suites["finance"] = _suite(required=False, memory_keys=["a", "b"], cases=[OLD])
    code, out, _ = _run(capsys, "retire", "finance")
    assert code == 0 and out.split("\n") == [
        "would retire finance at revision 5: it stops covering 2 memory keys, 1 key prefix, "
        "0 documents and 0 document prefixes, and keeps its 1 case",
        APPLY_HINT,
        "",
    ]


def test_retire_apply_publishes_the_read_cases_with_nothing_covered(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "retire", "finance", "--apply")
    assert (code, err) == (0, "")
    assert out == "retired finance: revision 6 covers nothing and keeps 2 cases\n"
    # The revision read, no requirement and no document list: the suite keeps its
    # requirement, and a suite without documents is retired by the request a server a
    # release behind expects.
    assert server.calls == [READ, (PUBLISH, {**SCOPE, **RETIRED})]
    code, out, _ = _run(capsys, "retire", "finance", "--apply", "--json")
    assert code == 0 and json.loads(out)["revision"] == 6


def test_retire_of_a_suite_with_documents_sends_both_document_lists_empty(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.suites["finance"] = _suite(source_uris=["docs/refunds.md"])
    code, out, _ = _run(capsys, "retire", "finance")
    assert code == 0 and out.split("\n")[0].endswith(
        "it stops covering 1 memory key, 1 key prefix, 1 document and 0 document prefixes, "
        "and keeps its 2 cases"
    )
    code, out, err = _run(capsys, "retire", "finance", "--apply")
    assert (code, err) == (0, "")
    assert server.calls[-1] == (PUBLISH, {**SCOPE, **RETIRED, **NO_DOCUMENTS})
    # A suite that covers documents alone is not retired yet.
    only = {"memory_keys": [], "memory_key_prefixes": [], "source_uri_prefixes": ["docs/"]}
    server.suites["finance"] = _suite(**only)
    code, out, _ = _run(capsys, "retire", "finance", "--apply")
    assert code == 0 and server.calls[-1] == (PUBLISH, {**SCOPE, **RETIRED, **NO_DOCUMENTS})


def test_retire_of_a_retired_suite_publishes_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.suites["legacy"] = _suite(revision=9, memory_keys=[], memory_key_prefixes=[])
    for flags in ((), ("--apply",)):
        code, out, err = _run(capsys, "retire", "legacy", *flags)
        assert (code, out, err) == (0, "legacy is already retired (revision 9)\n", "")
        # No answer of a write to print: the line leaves standard output to the JSON.
        code, out, err = _run(capsys, "retire", "legacy", *flags, "--json")
        assert (code, out, err) == (0, "", "legacy is already retired (revision 9)\n")
    assert server.ops() == [GET] * 4
    # Another retire landed between the read and the publish.
    server.published = {"written": False, "revision": 6}
    code, out, err = _run(capsys, "retire", "finance", "--apply")
    assert (code, out, err) == (0, "finance is already retired (revision 6)\n", "")
    assert server.ops()[-2:] == [GET, PUBLISH]


def test_a_retire_that_raced_a_publish_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.published = {"written": False, "conflict": True, "revision": 6}
    moved = (
        "loom suites retire: finance moved to revision 6 while it was read. Nothing was "
        "published; run the command again.\n"
    )
    code, out, err = _run(capsys, "retire", "finance", "--apply")
    assert (code, out, err) == (1, "", moved)
    code, out, err = _run(capsys, "retire", "finance", "--apply", "--json")
    assert (code, err) == (1, moved) and json.loads(out)["conflict"] is True
    # The publish is not sent again.
    assert server.ops() == [GET, PUBLISH] * 2


def test_a_retire_whose_document_lists_were_ignored_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a server that wrote the revision without the empty document lists
    is reported as a retired suite: it still covers its documents."""
    server.suites["finance"] = _suite(source_uris=["docs/refunds.md"])
    server.lacks = {"source_uris", "source_uri_prefixes"}
    kept = (
        "loom suites retire: this server is a release behind and kept the suite's document "
        "selection. Run the command again after the upgrade."
    )
    code, out, err = _run(capsys, "retire", "finance", "--apply")
    assert (code, out) == (1, "")
    ignored = "not applied by the server: source_uri_prefixes, source_uris"
    assert err.splitlines() == [ignored, kept]
    code, out, err = _run(capsys, "retire", "finance", "--apply", "--json")
    assert (code, err) == (1, f"{kept}\n")
    assert json.loads(out)["ignored_args"] == ["source_uri_prefixes", "source_uris"]


def test_retire_of_a_missing_suite_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    for flags in ((), ("--apply",), ("--apply", "--json")):
        code, out, err = _run(capsys, "retire", "ghost", *flags)
        assert (code, out, err) == (1, "", "loom suites retire: team has no suite ghost\n")
    assert server.ops() == [GET] * 3


def test_dismiss_is_a_dry_run_that_names_each_draft(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    # An id given twice is counted once.
    named = ("drafts", "dismiss", "finance", DRAFT, NO_DRAFT, DRAFT)
    code, out, err = _run(capsys, *named)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would dismiss 1 of 2 named drafts of finance",
        f"  {DRAFT}  expect  What is the refund window for a gift?",
        f"  {NO_DRAFT}  not a waiting draft of finance: skipped",
        "A dismissed draft cannot be brought back.",
        APPLY_HINT,
        "",
    ]
    assert server.calls == [READ]
    code, out, err = _run(capsys, "drafts", "dismiss", "ghost", DRAFT)
    assert (code, out) == (1, "")
    assert err == "loom suites drafts dismiss: team has no suite ghost\n"
    server.calls.clear()
    code, out, err = _run(capsys, *named, "--json")
    assert (code, err) == (0, f"{APPLY_HINT}\n")
    assert json.loads(out) == {"suite": "finance", "case_ids": [DRAFT, NO_DRAFT]}
    assert server.calls == []


def test_dismiss_apply_sends_the_ids_once_and_prints_the_count(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "drafts", "dismiss", "finance", NO_DRAFT, DRAFT, DRAFT, "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "dismissed 1 of 2 drafts of finance",
        "1 named no waiting draft of finance and were skipped",
        "",
    ]
    # One call and no read, the ids each once in the order given.
    sent = {"suite": "finance", "case_ids": [NO_DRAFT, DRAFT]}
    assert server.calls == [(DISMISS, {**SCOPE, **sent})]
    code, out, _ = _run(capsys, "drafts", "dismiss", "finance", DRAFT, "--apply")
    assert (code, out) == (0, "dismissed 1 of 1 drafts of finance\n")
    code, out, _ = _run(capsys, "drafts", "dismiss", "finance", DRAFT, "--apply", "--json")
    assert code == 0 and json.loads(out) == {"dismissed": 1}


def test_dismiss_refuses_more_than_200_ids(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = [f"draft-{n:012x}" for n in range(201)]
    for flags in ((), ("--apply",), ("--json",)):
        code, out, err = _run(capsys, "drafts", "dismiss", "finance", *ids, *flags)
        assert (code, out) == (2, "")
        assert err == "loom suites drafts dismiss: name at most 200 drafts in one command\n"
    assert server.calls == []
    # 200 distinct ids are sent, a repeat among them counted once.
    code, _, _ = _run(capsys, "drafts", "dismiss", "finance", *ids[:200], ids[0], "--apply")
    assert code == 0 and server.calls[0][1]["case_ids"] == ids[:200]
    assert "the following arguments are required: ID" in _usage(capsys, "drafts", "dismiss", "x")
    assert "drafts_action" in _usage(capsys, "drafts")


def test_dismiss_refuses_an_id_the_operation_would_refuse(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run calls skipped an id for which the operation refuses the whole
    list, so that `--apply` dismisses none of the drafts named beside it."""
    why = "is not a draft id: draft- and 12 lowercase hex characters"
    shown = {f"{DRAFT}\n": f"{DRAFT}\\n"}
    for named in ("namespace=other", "refund-window", DRAFT.upper(), DRAFT[:-1], f"{DRAFT}\n", ""):
        with pytest.raises(ValidationError):
            KnowledgeSuitesDismissDraftsInput(**SCOPE, suite="finance", case_ids=[DRAFT, named])
        for flags in ((), ("--apply",), ("--json",)):
            code, out, err = _run(capsys, "drafts", "dismiss", "finance", DRAFT, named, *flags)
            assert (code, out) == (2, "")
            assert err == f'loom suites drafts dismiss: "{shown.get(named, named)}" {why}\n'
    assert server.calls == []
    # The shape the command checks is the one the operation's input holds.
    served = KnowledgeSuitesDismissDraftsInput.model_json_schema()["properties"]["case_ids"]
    assert served["items"]["pattern"] == f"^{cli_suites._DRAFT_ID.pattern}$"


def test_results_of_a_memory_key_print_one_line_per_case(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.results = RECORDED
    asked = ("results", "--key", "billing/refund-window", "--sha256", HASH)
    code, out, err = _run(capsys, *asked)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "finance revision 5: failed; 1 passed, 1 failed, 0 unavailable; required",
        "  fail  refund-window      expect          baseline pass  regressed",
        "  pass  old-refund-window  must_not_state  baseline -     no_baseline",
        "  config    grader=rubric  model=example-model  trials=3 of 3",
        "  recorded  process:ci-runner  2027-01-15T09:00:00 (3h ago)",
        "  earlier   2 sets for this content and revision, 1 with a failed case",
        "",
    ]
    sent = {"memory_key": "billing/refund-window", "content_sha256": HASH}
    assert server.calls == [(RESULTS, {**SCOPE, **sent})]
    code, out, err = _run(capsys, *asked, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == KnowledgeSuitesResultsOutput(**RECORDED).model_dump(mode="json")


def test_results_mark_a_drifted_case_and_count_it_apart(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = [{**RECORDED["cases"][0], "drifted": True}, RECORDED["cases"][1]]
    server.results = {
        **RECORDED,
        "state": "missing",
        "failed": 0,
        "drifted": 1,
        "cases": cases,
    }
    code, out, err = _run(capsys, "results", "--key", "billing/refund-window", "--sha256", HASH)
    assert (code, err) == (0, "")
    assert out.split("\n")[:3] == [
        "finance revision 5: missing; 1 passed, 0 failed, 0 unavailable, 1 drifted; required",
        "  fail  refund-window      expect          baseline pass  regressed    drifted",
        "  pass  old-refund-window  must_not_state  baseline -     no_baseline",
    ]


def test_results_of_a_document_send_its_address(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.results = {**RECORDED, "required": False, "state": "satisfied", "earlier": 0}
    code, out, err = _run(capsys, "results", "--source-uri", "docs/refunds.md", "--sha256", HASH)
    assert (code, err) == (0, "")
    assert server.calls == [
        (RESULTS, {**SCOPE, "source_uri": "docs/refunds.md", "content_sha256": HASH})
    ]
    lines = out.split("\n")
    # Not required and no earlier set: neither is said.
    assert lines[0] == "finance revision 5: satisfied; 1 passed, 1 failed, 0 unavailable"
    assert lines[-2].startswith("  recorded  process:ci-runner")


def test_results_without_a_set_and_for_a_target_no_suite_covers(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.results = {"covered": True, "suite": "finance", "revision": 5, "state": "missing"}
    code, out, err = _run(capsys, "results", "--key", "billing/refund-window", "--sha256", HASH)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "finance revision 5: missing; 0 passed, 0 failed, 0 unavailable",
        "  no result set is recorded for this content at revision 5",
        "",
    ]
    server.results = {"covered": False}
    code, out, _ = _run(capsys, "results", "--key", "billing/x", "--sha256", HASH)
    assert (code, out) == (0, "no suite of team covers memory key billing/x\n")
    code, out, _ = _run(capsys, "results", "--source-uri", "docs/x.md", "--sha256", HASH)
    assert (code, out) == (0, "no suite of team covers document docs/x.md\n")


def test_results_need_one_target_and_a_hash(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "one of the arguments --key --source-uri is required" in _usage(
        capsys, "results", "--sha256", HASH
    )
    both = ("results", "--key", "k", "--source-uri", "docs/x.md", "--sha256", HASH)
    assert "not allowed with argument" in _usage(capsys, *both)
    assert "--sha256" in _usage(capsys, "results", "--key", "k")
    assert server.calls == []


def test_submit_is_a_dry_run_that_sends_nothing(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _written(tmp_path, RESULT_FILE)
    code, out, err = _run(capsys, "submit", path)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"would record for finance revision 5: memory key billing/refund-window, content {HASH}",
        "  1 pass, 1 fail, 0 unavailable of 2 outcomes",
        "  config    model=example-model  trials=3 of 3",
        APPLY_HINT,
        "",
    ]
    code, out, err = _run(capsys, "submit", path, "--json")
    assert (code, err) == (0, f"{APPLY_HINT}\n") and json.loads(out) == RESULT_FILE
    about_a_document = {"suite": "finance", "source_uri": "docs/refunds.md"}
    code, out, _ = _run(capsys, "submit", _written(tmp_path, about_a_document))
    # A field the file lacks prints as `-`: the server's 422 names it with `--apply`.
    assert code == 0 and out.split("\n") == [
        "would record for finance revision -: document docs/refunds.md, content -",
        "  0 pass, 0 fail, 0 unavailable of 0 outcomes",
        "  config    -",
        APPLY_HINT,
        "",
    ]
    assert server.calls == []


def test_submit_apply_sends_the_file_and_prints_the_state(
    server: _Server,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code, out, err = _run(capsys, "submit", _written(tmp_path, RESULT_FILE), "--apply")
    # A failed set was stored: the command did what was asked.
    assert (code, err) == (0, "")
    assert out == "recorded for finance revision 5: failed; 1 passed, 1 failed, 0 unavailable\n"
    assert server.calls == [(SUBMIT, {**SCOPE, **RESULT_FILE})]
    _piped(monkeypatch, json.dumps(RESULT_FILE).encode())
    code, out, err = _run(capsys, "submit", "-", "--apply", "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "state": "failed",
        "passed": 1,
        "failed": 1,
        "unavailable": 0,
        "drifted": 0,
    }
    # A drifted case is counted apart, as `results` counts it.
    server.extra[SUBMIT] = {"state": "missing", "passed": 1, "failed": 0, "drifted": 1}
    code, out, _ = _run(capsys, "submit", _written(tmp_path, RESULT_FILE), "--apply")
    assert code == 0
    assert out == (
        "recorded for finance revision 5: missing; 1 passed, 0 failed, 0 unavailable, 1 drifted\n"
    )


def test_a_submit_for_another_revision_exits_1(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moved = "revision 4 is not the current revision of suite 'finance'"
    server.refusals[SUBMIT] = (409, {"code": "PRECONDITION_FAILED", "message": moved})
    path = _written(tmp_path, {**RESULT_FILE, "revision": 4})
    code, out, err = _run(capsys, "submit", path, "--apply")
    assert (code, out) == (1, "")
    assert err == f"loom suites: [PRECONDITION_FAILED] {moved}\n"


def test_text_output_ends_with_the_servers_notes(
    server: _Server, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _written(tmp_path, _file(source_uris=["docs/refunds.md"]))
    server.lacks = {"source_uris"}
    # A publish whose field the server did not take wrote a revision: exit 0, and the
    # field is named on standard error.
    code, out, err = _run(capsys, "publish", path, "--apply")
    assert (code, err) == (0, "not applied by the server: source_uris\n")
    assert out.startswith("published finance revision 6: 2 cases\n")
    code, out, err = _run(capsys, "publish", path, "--apply", "--json")
    assert (code, err) == (0, "") and json.loads(out)["ignored_args"] == ["source_uris"]
    # Without `--apply` the notes are the read's.
    server.extra[GET] = {"degraded": ["suites: partial \x1b[31m"]}
    said = "degraded: suites: partial \\x1b[31m\n"
    dismiss = ("drafts", "dismiss", "finance", DRAFT)
    for argv in (("publish", path), ("retire", "finance"), dismiss, ("show", "finance")):
        code, out, err = _run(capsys, *argv)
        assert (code, err) == (0, said) and out
    server.extra[LIST] = server.extra[RESULTS] = server.extra[GET]
    for argv in (("list",), ("results", "--key", "k", "--sha256", HASH)):
        code, out, err = _run(capsys, *argv)
        assert (code, err) == (0, said) and out
        code, out, err = _run(capsys, *argv, "--json")
        assert (code, err) == (0, "") and json.loads(out)["degraded"]


def test_the_help_says_how_retire_works_and_who_may_run_it(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as done:
        cli.main(["suites", "retire", "--help"])
    assert done.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    roles = "`decisions label` needs the writer role on the namespace, and every other action "
    assert roles + "the admin role." in said
    assert (
        "`retire` has no operation of its own: it reads the suite and publishes its cases "
        "with nothing covered."
    ) in said
    assert "A dismissed draft cannot be brought back." in said
    # One example line an action.
    for action in ("list", "show", "publish", "retire", "drafts dismiss", "results", "submit"):
        assert f"loom suites {action} " in said
