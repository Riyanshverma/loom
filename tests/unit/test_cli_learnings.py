"""`loom learnings` (the Python SDK's command): `list` prints a namespace's review
candidates, `show` prints one whole with the command that accepts it, and `accept`,
`reject` and `rewrite` decide a pending one, a curator's draft by the hash of its text.

These tests fail when a flag is sent under another field or with a default nobody gave,
when a token overrides a flag or names another scope, when a write is sent without
`--apply`, sent twice, or sent for a candidate that does not wait, when the hash a write
sends comes from the read of the same run and not from `--sha256`, when an acceptance the
server did not compare the hash for is printed as accepted, when a missing id is told
apart from one the caller may not read, when a stored control character reaches the
terminal, when a refusal exits 0 or hides the server's code and reason, and when a note
of the answer reaches standard output.
"""

from __future__ import annotations

import io
import json
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import httpx
import pydantic
import pytest
from loom import cli, cli_learnings, cli_output, cli_proposals
from loom.cli_apply import APPLY_HINT

from server.cli.login import SDK_COMMANDS
from server.memory.api.models_learnings import (
    LearningsListInput,
    LearningsListOutput,
    LearningsReviewInput,
    LearningsReviewOutput,
    LearningStatus,
    PromotionDestination,
    _LearningEntry,
)
from tests.unit.clock_fake import ManualClock
from tests.unit.test_cli_curator import _wired

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp()
DRAFT_ID = "0190a8f2-0000-7000-8000-00000000000a"
SEED_ID = "0190a8f2-0000-7000-8000-00000000000b"
NULL_ID = "0190a8f2-0000-7000-8000-00000000000c"
GONE_ID = "0190a8f2-0000-7000-8000-0000000000ff"
REPORT_ID = "0190b111-0000-7000-8000-000000000001"
FACT_ID = "0190c222-0000-7000-8000-000000000002"
SHA, OTHER_SHA = "a" * 64, "b" * 64
KEY = "billing/refund-window"
TEXT = "Annual plans are refunded in full for thirty days."
BEARER = "private-admin-bearer"
SCOPE = {"org": "acme", "namespace": "team"}
# What the session stamps on every call; a body that names another value keeps it.
SESSION = {"agent": "loom-cli", "user_id": "-", "session_id": "-", "run_id": "-"}
LIST, REVIEW = cli_learnings.LIST_OP, cli_learnings.REVIEW_OP
PROGRAM = ["python", "-m", "loom"]
STALE = "`approved_sha256` is not the hash of this draft; list it again and approve what it holds"
MORE = (
    "a status holds more than 500: name the candidate's producer with --source-kind "
    "(curator_draft for a drafted answer)"
)
NO_HASH = (
    "none: the server serves a hash only for a curator's draft that holds its text and for "
    "a proposed operation with the golden parameters its approval adds"
)
DECIDED = {"promote": "promoted", "reject": "rejected", "rewrite": "rewritten"}


def _row(candidate_id: str = DRAFT_ID, **more: Any) -> dict[str, Any]:
    """A candidate as `learnings.list` serves it."""
    fields = {
        "memory_key": KEY,
        "memory_type": "semantic",
        "proposed_value": TEXT,
        "supporter_count": 0,
        "confidence_avg": 0.82,
        "supporters": [],
        "rationale": "",
        "status": "pending",
        "proposed_at": "2027-01-10T12:00:00",
        **more,
    }
    return _LearningEntry(candidate_id=candidate_id, **fields).model_dump(mode="json")


def _draft(candidate_id: str = DRAFT_ID, **more: Any) -> dict[str, Any]:
    """A curator's draft: the one candidate the server serves a hash for."""
    fields = {
        "source_kind": "curator_draft",
        "content_sha256": SHA,
        "agent": "loom-curator",
        "evidence": {"kind": "document", "key": "docs/refunds.md", "version": 7},
        **more,
    }
    return _row(candidate_id, **fields)


def _seed(candidate_id: str = SEED_ID, **more: Any) -> dict[str, Any]:
    """A fact seeded from conversations: no hash, no agent."""
    fields = {
        "memory_key": "deploy/window",
        "source_kind": "conversation_seeder",
        "supporter_count": 3,
        "proposed_at": "2027-01-15T10:00:00",
        **more,
    }
    return _row(candidate_id, **fields)


class _Server:
    """A deployment's `learnings.list` and `learnings.review`. Each body is read through
    the operation's input model and kept without the session's own identity, and each
    answer is its output model's. `refusals` answers one operation with a response of
    its own, `extra` lays keys over one operation's answer, and `outcome` holds what a
    review answers it wrote."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = list(rows or [])
        self.refusals: dict[str, httpx.Response] = {}
        self.extra: dict[str, dict[str, Any]] = {}
        self.outcome: dict[str, Any] = {"promoted_to_shared": True}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def reviews(self) -> list[dict[str, Any]]:
        return [body for op, body in self.calls if op == REVIEW]

    def _list(self, body: dict[str, Any]) -> LearningsListOutput:
        asked = LearningsListInput.model_validate(body)
        held = [
            _LearningEntry(**r)
            for r in self.rows
            if r["status"] == (asked.status or "pending")
            and asked.source_kind in (None, r["source_kind"])
        ]
        return LearningsListOutput(rows=held[: asked.limit])

    def _review(self, body: dict[str, Any]) -> LearningsReviewOutput | httpx.Response:
        # The server labels the decision itself; the command names no approver.
        assert "approver" not in body, body
        asked = LearningsReviewInput.model_validate(body)
        held = next(r for r in self.rows if r["candidate_id"] == asked.candidate_id)
        by_hash = held["content_sha256"] and asked.decision != "reject"
        if by_hash and asked.approved_sha256 != held["content_sha256"]:
            detail = {"code": "PRECONDITION_FAILED", "message": STALE}
            return httpx.Response(409, json={"detail": detail})
        return LearningsReviewOutput(
            candidate_id=asked.candidate_id,
            new_status="promoted" if asked.decision == "promote" else "rejected",
            decision=DECIDED[asked.decision],
            decided_at=datetime(2027, 1, 15, 12),
            **self.outcome,
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        assert set(SESSION) <= set(body), body
        served = {k: v for k, v in body.items() if SESSION.get(k) != v}
        self.calls.append((op, served))
        if op in self.refusals:
            return self.refusals[op]
        assert op in (LIST, REVIEW), op
        answer = self._list(served) if op == LIST else self._review(served)
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(
            200, json={**answer.model_dump(mode="json"), **self.extra.get(op, {})}
        )


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(NOW).time)


def _run(
    capsys: pytest.CaptureFixture[str], *args: str, tail: tuple[str, ...] = ()
) -> tuple[int, str, str]:
    """Run `loom learnings <args> --namespace team --org acme <tail>`."""
    code = cli.main(["learnings", *args, "--namespace", "team", "--org", "acme", *tail])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _usage(capsys: pytest.CaptureFixture[str], *args: str) -> str:
    """What argparse says on standard error when it refuses `args` with exit 2."""
    with pytest.raises(SystemExit) as refused:
        _run(capsys, *args)
    assert refused.value.code == 2
    return capsys.readouterr().err


def _cells(text: str) -> list[list[str]]:
    """The lines of a listing, each split at two spaces or more."""
    return [re.split(r" {2,}", line) for line in text.split("\n") if line]


def _lookup(*statuses: str, **more: Any) -> list[tuple[str, dict[str, Any]]]:
    """The reads a lookup sends: one page of 500 for each status, in order."""
    return [(LIST, {**SCOPE, "status": status, "limit": 500, **more}) for status in statuses]


def _show_hint(candidate_id: str = DRAFT_ID) -> str:
    return f"python -m loom learnings show {candidate_id} --namespace team --org acme"


def test_the_command_is_in_both_command_lists() -> None:
    assert "learnings" in cli.COMMANDS and "learnings" in SDK_COMMANDS
    assert ("learnings", cli_learnings) in cli.FAMILIES
    assert len(SDK_COMMANDS["learnings"]) <= 200
    # The limits and the choices are the op's own.
    assert cli_learnings.DEFAULT_LIMIT == LearningsListInput.model_fields["limit"].default
    assert LearningsListInput(**SCOPE, limit=cli_learnings.LOOKUP_LIMIT).limit == 500
    with pytest.raises(pydantic.ValidationError):
        LearningsListInput(**SCOPE, limit=cli_learnings.LOOKUP_LIMIT + 1)
    assert cli_learnings.STATUSES == get_args(LearningStatus)
    assert cli_learnings.DESTINATIONS == get_args(PromotionDestination)


def test_list_prints_one_line_a_candidate_and_sends_only_what_was_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    value = {
        "term": "deploy window",
        "text": "Tuesdays and Thursdays, 09:00 to 11:00 UTC, except in a release week.",
    }
    rows = [
        _draft(),
        _seed(proposed_value=value),
        _seed(NULL_ID, memory_key="ops/\x1b[2Jkey", proposed_value=None, supporter_count=1),
    ]
    server = _wired(monkeypatch, tmp_path, _Server(rows))
    code, out, err = _run(capsys, "list")
    assert (code, err) == (0, "")
    preview = json.dumps(value, sort_keys=True)[:77] + "..."
    assert len(preview) == cli_learnings.PREVIEW
    assert _cells(out) == [
        [DRAFT_ID, KEY, "curator_draft", "0 supporters", "5d", "pending", TEXT],
        [SEED_ID, "deploy/window", "conversation_seeder", "3 supporters", "2h", "pending", preview],
        [NULL_ID, "ops/\\x1b[2Jkey", "conversation_seeder", "1 supporter", "2h", "pending", "-"],
        ["3 pending"],
    ]
    # A stored control character never reaches the terminal.
    assert "\x1b" not in out
    # Each column starts where the widest cell above or below it lets it.
    kinds = ("curator_draft", "conversation_seeder", "conversation_seeder")
    starts = {line.index(f"  {kind}  ") for line, kind in zip(out.split("\n"), kinds, strict=False)}
    assert len(starts) == 1
    # No flag has a default: the op's own (pending, its page, every producer) decide.
    assert server.calls == [(LIST, SCOPE)]


def test_list_flags_and_tokens_build_the_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        _draft(status="rejected", decision="rejected"),
        _draft(NULL_ID, status="rejected", decision="rewritten", memory_id=FACT_ID),
    ]
    server = _wired(monkeypatch, tmp_path, _Server(rows))
    flags = ("--status", "rejected", "--limit", "5", "--source-kind", "curator_draft")
    code, out, err = _run(capsys, "list", *flags)
    assert (code, err) == (0, "")
    sent = {"status": "rejected", "limit": 5, "source_kind": "curator_draft"}
    assert server.calls == [(LIST, {**SCOPE, **sent})]
    # A rewritten draft is stored as rejected and listed as what was decided.
    assert [line[5] for line in _cells(out)[:2]] == ["rejected", "rewritten"]
    code, _, err = _run(capsys, "list", "source_kind=assistant_turn", tail=("limit=5",))
    assert (code, err) == (0, "")
    assert server.calls[-1] == (LIST, {**SCOPE, "source_kind": "assistant_turn", "limit": 5})
    sent_so_far = len(server.calls)
    for args, name in (
        (("--limit", "5", "limit=6"), "limit"),
        (("--status", "pending", "status=rejected"), "status"),
        (("namespace=other",), "namespace"),
        (("org=other",), "org"),
    ):
        code, out, err = _run(capsys, "list", *args)
        assert (code, out) == (2, ""), args
        assert err == f"loom learnings list: {name} is set by a flag and by a field; give it once\n"
    assert len(server.calls) == sent_so_far
    # Without `--org` a token names the org, as on `loom call`.
    assert cli.main(["learnings", "list", "--namespace", "team", "org=acme"]) == 0
    capsys.readouterr()
    assert server.calls[-1] == (LIST, SCOPE)
    assert "nope" in _usage(capsys, "list", "nope=1")
    # Only `list` takes tokens.
    assert "unrecognized arguments: status=pending" in _usage(
        capsys, "show", DRAFT_ID, "status=pending"
    )
    assert len(server.calls) == sent_so_far + 1


def test_list_says_when_the_page_is_full_and_when_nothing_waits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_seed(f"c-{n:03}") for n in range(50)]
    server = _wired(monkeypatch, tmp_path, _Server(rows))
    full = (
        "the newest {n} pending candidates; more may wait: raise --limit (at most 500) "
        "or name a producer with --source-kind"
    )
    code, out, _ = _run(capsys, "list")
    assert code == 0 and out.split("\n")[50:] == [full.format(n=50), ""]
    code, out, _ = _run(capsys, "list", "--limit", "5")
    assert code == 0 and out.split("\n")[5:] == [full.format(n=5), ""]
    # A page the limit did not cut is counted and nothing more.
    code, out, _ = _run(capsys, "list", "--limit", "51")
    assert code == 0 and out.split("\n")[50:] == ["50 pending", ""]
    server.rows = []
    code, out, err = _run(capsys, "list")
    assert (code, out, err) == (0, "No pending candidate in this namespace.\n", "")
    code, out, _ = _run(capsys, "list", "--status", "rejected", "--source-kind", "curator_draft")
    assert (code, out) == (0, "No rejected candidate from curator_draft in this namespace.\n")


def test_list_json_is_the_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_draft(), _seed()]
    _wired(monkeypatch, tmp_path, _Server(rows))
    code, out, err = _run(capsys, "list", "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == {"rows": rows}


def test_notes_go_to_standard_error_after_the_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    missing = {"ignored_args": ["source_kind"], "degraded": ["supporters: not read"]}
    server.extra[LIST] = missing
    code, out, err = _run(capsys, "list", "--source-kind", "curator_draft")
    assert code == 0 and out.split("\n")[1:] == ["1 pending", ""]
    assert err.split("\n") == [*cli_output.notes(missing), ""]
    assert len(cli_output.notes(missing)) == 2
    code, out, err = _run(capsys, "list", "--json")
    assert (code, err) == (0, "") and json.loads(out)["ignored_args"] == ["source_kind"]
    # A write prints the notes of its own answer, not of the read before it.
    server.extra = {REVIEW: {"degraded": ["audit: queued"]}}
    code, out, err = _run(capsys, "accept", DRAFT_ID, "--sha256", SHA, "--apply")
    assert code == 0 and out.startswith(f"accepted {DRAFT_ID}  {KEY}\n")
    assert err == "degraded: audit: queued\n"
    code, out, err = _run(capsys, "accept", DRAFT_ID, "--sha256", SHA, "--apply", "--json")
    assert (code, err) == (0, "") and json.loads(out)["degraded"] == ["audit: queued"]


def test_show_prints_a_draft_whole_with_its_hash_and_the_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _draft(
        proposed_value="Annual plans are refunded in full.\nMonthly plans are not refunded.",
        supporter_count=3,
        supporter_sessions=2,
        supporter_writers=1,
        source_resource_id=f"report:{REPORT_ID}",
        rationale="Drafted from a shared document.\nRequires admin review.",
    )
    server = _wired(monkeypatch, tmp_path, _Server([_seed(), draft]))
    code, out, err = _run(capsys, "show", DRAFT_ID)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"{DRAFT_ID}  pending",
        f"  key         {KEY}",
        "  type        semantic",
        "  producer    curator_draft",
        "  agent       loom-curator",
        "  proposed    2027-01-10T12:00:00 (5d ago)",
        "  supporters  3 (2 sessions, 1 writer)",
        "  confidence  0.82",
        f"  source      report:{REPORT_ID}",
        "  cites       document docs/refunds.md version 7",
        f"  sha256      {SHA}",
        "  rationale",
        "    Drafted from a shared document.",
        "    Requires admin review.",
        "",
        "Annual plans are refunded in full.",
        "Monthly plans are not refunded.",
        "",
        "To accept this text, run:",
        f"  python -m loom learnings accept {DRAFT_ID} --namespace team --org acme "
        f"--sha256 {SHA} --apply",
        "",
    ]
    command = ["learnings", "accept", DRAFT_ID, "--namespace", "team", "--org", "acme"]
    assert shlex.split(out.split("\n")[-2]) == [*PROGRAM, *command, "--sha256", SHA, "--apply"]
    # The candidate waits: one read finds it.
    assert server.calls == _lookup("pending")
    # An id is matched without regard to letter case and printed as the server holds it.
    code, out, _ = _run(capsys, "show", DRAFT_ID.upper())
    assert code == 0 and out.startswith(f"{DRAFT_ID}  pending\n")


def test_show_of_a_candidate_without_a_hash_prints_a_command_without_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    value = {"term": "deploy window", "text": "Tuesdays and Thursdays."}
    rows = [_seed(proposed_value=value), _seed(NULL_ID, proposed_value=None)]
    _wired(monkeypatch, tmp_path, _Server(rows))
    code, out, err = _run(capsys, "show", SEED_ID, "--source-kind", "conversation_seeder")
    assert (code, err) == (0, "")
    lines = out.split("\n")
    assert f"  sha256      {NO_HASH}" in lines
    # A producer that names no agent, source or document prints none of those lines.
    labels = [line.split()[0] for line in lines[1 : lines.index("")]]
    assert labels == ["key", "type", "producer", "proposed", "supporters", "confidence", "sha256"]
    assert "  supporters  3" in lines
    block = json.dumps(value, indent=2).split("\n")
    at = lines.index("{")
    assert lines[at - 1] == "" and lines[at : at + len(block)] == block
    assert lines[-4:] == [
        "",
        "To accept it, run:",
        f"  python -m loom learnings accept {SEED_ID} --namespace team --org acme "
        "--source-kind conversation_seeder --apply",
        "",
    ]
    assert "--sha256" not in lines[-2]
    code, out, _ = _run(capsys, "show", NULL_ID)
    assert code == 0 and "\n\nnone: the candidate's text is no longer held\n\n" in out


def test_show_finds_a_decided_candidate_and_prints_no_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    decided = {"decided_at": "2027-01-12T12:00:00", "decided_by": "human:bo"}
    promoted = _seed(status="promoted", decision="promoted", decision_reason="Checked.", **decided)
    rewritten = _draft(
        status="rejected",
        decision="rewritten",
        decision_reason=f"rewritten:{FACT_ID}",
        memory_id=FACT_ID,
        proposed_value=None,
        content_sha256="",
        **decided,
    )
    server = _wired(monkeypatch, tmp_path, _Server([promoted, rewritten]))
    code, out, err = _run(capsys, "show", SEED_ID)
    assert (code, err) == (0, "")
    # The statuses are read in order, and the read stops at the one that holds the id.
    assert server.calls == _lookup("pending", "promoted")
    lines = out.split("\n")
    assert lines[0] == f"{SEED_ID}  promoted"
    assert "  decided     promoted by human:bo at 2027-01-12T12:00:00 (3d ago)" in lines
    assert "  reason      Checked." in lines
    assert "run:" not in out
    server.calls.clear()
    code, out, _ = _run(capsys, "show", DRAFT_ID)
    assert code == 0 and server.calls == _lookup("pending", "promoted", "rejected")
    lines = out.split("\n")
    assert lines[0] == f"{DRAFT_ID}  rejected"
    assert "  decided     rewritten by human:bo at 2027-01-12T12:00:00 (3d ago)" in lines
    assert f"  fact        {FACT_ID}" in lines
    # A rewrite's stored reason is the fact's id, printed once, as the fact.
    assert not [line for line in lines if line.startswith("  reason")]
    assert "run:" not in out


def test_show_of_an_unknown_id_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    missing = (
        f"loom learnings show: no candidate you can read has the id {GONE_ID} among the "
        "newest 500 pending, promoted and rejected candidates of team"
    )
    for flags in ((), ("--json",)):
        server.calls.clear()
        code, out, err = _run(capsys, "show", GONE_ID, "--source-kind", "curator_draft", *flags)
        assert (code, out) == (1, "")
        assert err.split("\n") == [missing, ""]
        kinds = {"source_kind": "curator_draft"}
        assert server.calls == _lookup("pending", "promoted", "rejected", **kinds)
    # A full page can hide the candidate behind 500 newer ones: the command says so.
    server.rows = [_seed(f"c-{n:03}", status="promoted") for n in range(500)]
    code, out, err = _run(capsys, "show", GONE_ID)
    assert (code, out) == (1, "")
    assert err.split("\n") == [missing, MORE, ""]


def test_show_json_is_the_candidate_as_served(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _draft(supporters=["user:ann/session-1"])
    _wired(monkeypatch, tmp_path, _Server([_seed(), draft]))
    code, out, err = _run(capsys, "show", DRAFT_ID, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == draft
    # The supporter entries name users and sessions: only `--json` prints them.
    code, out, _ = _run(capsys, "show", DRAFT_ID)
    assert code == 0 and "user:ann" not in out


def test_accept_without_apply_prints_the_text_the_hash_and_the_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft(), _seed()]))
    given = ("--destination", "memory", "--reason", "Checked twice.")
    code, out, err = _run(capsys, "accept", DRAFT_ID, *given)
    assert (code, err) == (0, "")
    assert server.calls == _lookup("pending")
    lines = out.split("\n")
    assert lines[:2] == ["would accept:", f"{DRAFT_ID}  pending"]
    assert f"  sha256      {SHA}" in lines and TEXT in lines
    assert lines[-4:-2] == ["", "nothing was sent. To accept this text, run:"]
    command = ["learnings", "accept", DRAFT_ID, "--namespace", "team", "--org", "acme", *given]
    assert lines[-2].startswith("  ")
    assert shlex.split(lines[-2]) == [*PROGRAM, *command, "--sha256", SHA, "--apply"]
    assert APPLY_HINT not in out
    # A candidate with no hash is accepted by the same command with `--apply`.
    code, out, _ = _run(capsys, "accept", SEED_ID)
    assert code == 0 and out.split("\n")[-3:] == ["", APPLY_HINT, ""]
    assert not server.reviews()


def test_the_printed_command_accepts_the_draft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft(), _seed()]))
    _, out, _ = _run(capsys, "accept", DRAFT_ID)
    printed = shlex.split(out.split("\n")[-2])
    assert printed[:3] == PROGRAM
    assert cli.main(printed[3:]) == 0
    ran = capsys.readouterr()
    assert server.reviews() == [
        {**SCOPE, "candidate_id": DRAFT_ID, "decision": "promote", "approved_sha256": SHA}
    ]
    assert ran.out.split("\n") == [
        f"accepted {DRAFT_ID}  {KEY}",
        f"  memory      {KEY} under agent loom-curator",
        "",
    ]
    assert ran.err == ""
    server.outcome = {
        "promoted_to_shared": True,
        "promoted_to_knowledge": True,
        "knowledge_source_uri": f"learning://{SEED_ID}",
    }
    given = ("--destination", "both", "--reason", "Checked.", "--apply")
    code, out, _ = _run(capsys, "accept", SEED_ID, *given)
    sent = {"candidate_id": SEED_ID, "decision": "promote"}
    assert server.reviews()[-1] == {**SCOPE, **sent, "destination": "both", "reason": "Checked."}
    assert (code, out.split("\n")) == (
        0,
        [
            f"accepted {SEED_ID}  deploy/window",
            "  memory      deploy/window",
            f"  document    learning://{SEED_ID}",
            "",
        ],
    )
    # A repeat of a decision the candidate holds writes nothing, and the command says so.
    server.outcome = {}
    code, out, _ = _run(capsys, "accept", SEED_ID, "--apply")
    assert code == 0 and out.split("\n")[1:] == [
        "  nothing was written by this call: the candidate was already promoted",
        "",
    ]


def _operation(**more: Any) -> dict[str, Any]:
    """A proposed live operation as `learnings.list` serves it: with the golden parameters
    its approval adds, and their hash."""
    proposed = {
        "registration": "team/events",
        "operation": {"id": "proven_0a1b2c3d4e5f"},
        "golden_params": {"p1": "checkout"},
    }
    fields = {
        "memory_key": "live_operation/src-1/0a1b2c3d4e5f",
        "source_kind": "live_operation",
        "proposed_value": proposed,
        "content_sha256": SHA,
        **more,
    }
    return _row(SEED_ID, **fields)


def test_accepting_a_proposed_operation_names_its_live_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_operation()]))
    server.outcome = {}
    code, out, _ = _run(capsys, "accept", SEED_ID, "--sha256", SHA, "--apply")
    assert server.reviews() == [
        {**SCOPE, "candidate_id": SEED_ID, "decision": "promote", "approved_sha256": SHA}
    ]
    assert (code, out.split("\n")) == (
        0,
        [
            f"accepted {SEED_ID}  live_operation/src-1/0a1b2c3d4e5f",
            "  live source team/events",
            "  its approved spec holds the operation",
            "",
        ],
    )


def test_a_proposed_operation_is_accepted_by_the_hash_of_its_golden_parameters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a proposed operation is accepted without the hash it was served with
    the golden parameters it adds, when the printed command leaves the hash out, or when
    it can be rewritten like a curator's draft."""
    server = _wired(monkeypatch, tmp_path, _Server([_operation()]))
    code, out, _ = _run(capsys, "show", SEED_ID)
    lines = out.split("\n")
    assert code == 0 and f"  sha256      {SHA}" in lines
    assert lines[-3:-1] == [
        "To accept it with these golden parameters, run:",
        f"  {' '.join(PROGRAM)} learnings accept {SEED_ID} --namespace team --org acme "
        f"--sha256 {SHA} --apply",
    ]
    code, out, err = _run(capsys, "accept", SEED_ID, "--apply")
    assert (code, out) == (2, "") and "--apply needs --sha256" in err
    own = tmp_path / "op.txt"
    own.write_text("SELECT 1\n")
    code, _, err = _run(capsys, "rewrite", SEED_ID, "--from", str(own), "--sha256", SHA)
    assert code == 2 and "cannot be rewritten: only a curator's draft" in err
    assert server.reviews() == []


def test_accept_of_a_draft_with_apply_and_no_hash_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    code, out, err = _run(capsys, "accept", DRAFT_ID, "--apply")
    assert (code, out) == (2, "")
    assert err == (
        "loom learnings accept: --apply needs --sha256: the server serves a hash of this "
        "candidate and accepts it only by that hash; run the command without "
        "--apply to print it\n"
    )
    # The hash the read served is never sent in the run that read it.
    assert server.calls == _lookup("pending") and SHA not in err


def test_a_hash_given_for_a_candidate_that_serves_none_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_seed()]))
    for flags in ((), ("--apply",)):
        code, out, err = _run(capsys, "accept", SEED_ID, "--sha256", OTHER_SHA, *flags)
        assert (code, out) == (2, "")
        assert err == (
            "loom learnings accept: --sha256 does not apply: the server serves no hash for "
            "this candidate and would compare none; run the command without it\n"
        )
    assert not server.reviews()


def test_apply_sends_the_flags_hash_and_a_changed_draft_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    for flags in ((), ("--json",)):
        server.calls.clear()
        code, out, err = _run(capsys, "accept", DRAFT_ID, "--sha256", OTHER_SHA, "--apply", *flags)
        assert (code, out) == (1, "")
        assert err.split("\n") == [
            f"loom learnings accept: [PRECONDITION_FAILED] {STALE}",
            "nothing was recorded. If the candidate changed after you read it, read it again "
            "and decide on what it holds now:",
            f"  {_show_hint()}",
            "",
        ]
        # The flag's hash is what was sent, once; the hash of this run's read is nowhere.
        sent = {"candidate_id": DRAFT_ID, "decision": "promote", "approved_sha256": OTHER_SHA}
        assert server.reviews() == [{**SCOPE, **sent}]
        assert SHA not in out + err


def test_an_acceptance_whose_hash_the_server_did_not_compare_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    server.extra[REVIEW] = {"ignored_args": ["approved_sha256"]}
    said = [
        "loom learnings accept: the server did not compare the hash: a replica a release "
        "behind served the call and promoted the candidate as it held it. Read what it "
        "holds now:",
        f"  {_show_hint()}",
    ]
    code, out, err = _run(capsys, "accept", DRAFT_ID, "--sha256", SHA, "--apply")
    assert (code, out) == (1, "")
    assert err.split("\n") == [*said, "not applied by the server: approved_sha256", ""]
    code, out, err = _run(capsys, "accept", DRAFT_ID, "--sha256", SHA, "--apply", "--json")
    assert code == 1 and json.loads(out)["new_status"] == "promoted"
    assert err.split("\n") == [*said, ""]
    assert len(server.reviews()) == 2


def test_a_dry_run_names_a_hash_flag_that_is_not_the_hash_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    remark = "--sha256 is not the hash of this candidate as it reads now"
    code, out, _ = _run(capsys, "accept", DRAFT_ID, "--sha256", OTHER_SHA)
    lines = out.split("\n")
    assert code == 0 and lines[-4:-2] == [remark, "nothing was sent. To accept this text, run:"]
    # The command printed carries the hash of the text shown, not the flag's.
    assert SHA in lines[-2] and OTHER_SHA not in out
    code, out, _ = _run(capsys, "accept", DRAFT_ID, "--sha256", SHA)
    assert code == 0 and remark not in out
    assert not server.reviews()


def test_reject_is_a_dry_run_then_sends_the_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    code, out, err = _run(capsys, "reject", DRAFT_ID, "--reason", "Out of date.")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"would reject {DRAFT_ID}  {KEY}  (curator_draft): Out of date.",
        APPLY_HINT,
        "",
    ]
    assert server.calls == _lookup("pending")
    code, out, err = _run(capsys, "reject", DRAFT_ID, "--reason", "Out of date.", "--apply")
    assert (code, out, err) == (0, f"rejected {DRAFT_ID}  {KEY}\n", "")
    # A rejection takes no hash, for a draft too.
    sent = {"candidate_id": DRAFT_ID, "decision": "reject", "reason": "Out of date."}
    assert server.reviews() == [{**SCOPE, **sent}]
    assert "--reason" in _usage(capsys, "reject", DRAFT_ID, "--apply")
    assert len(server.reviews()) == 1


def test_rewrite_sends_the_files_text_and_the_hash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    server.outcome = {"memory_id": FACT_ID}
    own = tmp_path / "fact.txt"
    own.write_text("Annual plans are refunded for thirty days.\nMonthly plans are not.\n")
    text = "Annual plans are refunded for thirty days.\nMonthly plans are not."
    given = ("--from", str(own), "--sha256", SHA, "--apply")
    code, out, err = _run(capsys, "rewrite", DRAFT_ID, *given)
    assert (code, err) == (0, "")
    sent = {"candidate_id": DRAFT_ID, "decision": "rewrite", "value": text, "approved_sha256": SHA}
    assert server.reviews() == [{**SCOPE, **sent}]
    assert out.split("\n") == [
        f"rewritten {DRAFT_ID}  {KEY}",
        f"  memory      {KEY} under agent loom-curator, id {FACT_ID}",
        "  the draft is closed and its text is not served",
        "",
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO("Thirty days, annual plans only.\n"))
    code, _, _ = _run(capsys, "rewrite", DRAFT_ID, "--from", "-", "--sha256", SHA, "--apply")
    assert code == 0 and server.reviews()[-1]["value"] == "Thirty days, annual plans only."


def test_rewrite_without_apply_prints_both_texts_and_the_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    own = tmp_path / "fact.txt"
    own.write_text("Thirty days, annual plans only.\n")
    code, out, err = _run(capsys, "rewrite", DRAFT_ID, "--from", str(own))
    assert (code, err) == (0, "")
    lines = out.split("\n")
    assert lines[:2] == ["would rewrite:", f"{DRAFT_ID}  pending"]
    assert TEXT in lines
    assert lines[-7:-2] == [
        "",
        "your text:",
        "Thirty days, annual plans only.",
        "",
        "nothing was sent. To store your text in place of the draft's, run:",
    ]
    command = ["learnings", "rewrite", DRAFT_ID, "--namespace", "team", "--org", "acme"]
    assert shlex.split(lines[-2]) == [
        *PROGRAM,
        *command,
        "--from",
        str(own),
        "--sha256",
        SHA,
        "--apply",
    ]
    own.write_text(TEXT + "\n")
    code, out, _ = _run(capsys, "rewrite", DRAFT_ID, "--from", str(own), "--sha256", OTHER_SHA)
    assert code == 0 and out.split("\n")[-5:-2] == [
        "--sha256 is not the hash of this candidate as it reads now",
        "your text is the draft's own text, which the server refuses: accept the draft",
        "nothing was sent. To store your text in place of the draft's, run:",
    ]
    assert server.calls == [*_lookup("pending"), *_lookup("pending")]


def test_rewrite_without_a_hash_a_blank_file_or_a_missing_file_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    own, blank, absent = tmp_path / "fact.txt", tmp_path / "blank.txt", tmp_path / "absent.txt"
    own.write_text("Thirty days.\n")
    blank.write_text(" \n\n")
    for flags, why in (
        (
            ("--from", str(own), "--apply"),
            "--apply needs --sha256, the hash of the draft you read; run the command "
            "without --apply to print it",
        ),
        (("--from", str(blank), "--sha256", SHA, "--apply"), f"{blank} holds no text"),
        (("--from", str(absent)), f"value: cannot read {absent}: No such file or directory"),
    ):
        code, out, err = _run(capsys, "rewrite", DRAFT_ID, *flags)
        assert (code, out) == (2, ""), flags
        assert err.startswith(f"loom learnings rewrite: {why}"), err
    assert server.calls == []
    assert "--from" in _usage(capsys, "rewrite", DRAFT_ID, "--sha256", SHA)


def test_rewrite_of_a_candidate_that_is_no_draft_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_seed()]))
    own = tmp_path / "fact.txt"
    own.write_text("Thirty days.\n")
    for flags in ((), ("--sha256", SHA, "--apply")):
        server.calls.clear()
        code, out, err = _run(capsys, "rewrite", SEED_ID, "--from", str(own), *flags)
        assert (code, out) == (2, "")
        assert err == (
            f"loom learnings rewrite: {SEED_ID} cannot be rewritten: only a curator's draft "
            "that holds its text is, and this is a conversation_seeder candidate; accept "
            "or reject it\n"
        )
        assert server.calls == _lookup("pending")


def test_a_write_on_a_candidate_that_does_not_wait_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft(status="promoted")]))
    own = tmp_path / "fact.txt"
    own.write_text("Thirty days.\n")
    writes = {
        "accept": ("--sha256", SHA),
        "reject": ("--reason", "Out of date."),
        "rewrite": ("--from", str(own), "--sha256", SHA),
    }
    for candidate_id in (DRAFT_ID, GONE_ID):
        for action, flags in writes.items():
            server.calls.clear()
            code, out, err = _run(capsys, action, candidate_id, *flags, "--apply")
            assert (code, out) == (1, "")
            assert err.split("\n") == [
                f"loom learnings {action}: no pending candidate you can read has the id "
                f"{candidate_id} among the newest 500 of team; nothing was sent",
                f"`{_show_hint(candidate_id)}` says whether it was decided",
                "",
            ]
            # A decided candidate is not decided again: only the pending page is read.
            assert server.calls == _lookup("pending")
    server.rows = [_seed(f"c-{n:03}") for n in range(500)]
    code, _, err = _run(capsys, "reject", GONE_ID, "--reason", "Out of date.", "--apply")
    assert code == 1 and err.split("\n")[2:] == [MORE, ""]


def test_an_accepted_draft_that_answers_a_report_prints_the_resolve_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft = _draft(source_resource_id=f"report:{REPORT_ID}")
    server = _wired(monkeypatch, tmp_path, _Server([draft]))
    server.outcome = {"promoted_to_shared": True, "report_id": REPORT_ID}
    resolve = ["reports", "resolve", REPORT_ID, "--namespace", "team", "--org", "acme"]
    names = ["--resolution-kind", "memory", "--resolution-key", KEY]
    own = tmp_path / "fact.txt"
    own.write_text("Thirty days.\n")
    for action, flags in (("accept", ()), ("rewrite", ("--from", str(own)))):
        code, out, err = _run(capsys, action, DRAFT_ID, *flags, "--sha256", SHA, "--apply")
        assert (code, err) == (0, "")
        lines = out.split("\n")
        assert lines[-3] == (
            f"It answers report {REPORT_ID}, which stays open. To resolve it with this fact, run:"
        )
        assert lines[-2].startswith("  ")
        assert shlex.split(lines[-2]) == [
            *PROGRAM,
            *resolve,
            *names,
            "--resolution-agent",
            "loom-curator",
        ]
    # The command prints the resolve; it sends the review and nothing after it.
    assert [op for op, _ in server.calls] == [LIST, REVIEW, LIST, REVIEW]


@pytest.mark.parametrize("reason", ["", "   ", "Out of date.\nSee the handbook.", "a\x1b[2Jb"])
def test_a_reason_is_one_line_of_words(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    reason: str,
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    for action, flags in (("reject", ()), ("accept", ("--sha256", SHA))):
        said = _usage(capsys, action, DRAFT_ID, "--reason", reason, *flags, "--apply")
        assert "say why, on one line" in said and "\x1b" not in said
    assert server.calls == []


@pytest.mark.parametrize(
    ("status", "detail", "said"),
    [
        (
            403,
            {
                "code": "AUTH_INSUFFICIENT",
                "message": "this namespace requires independent review",
                "reason": "review_required",
            },
            [
                "loom learnings: [AUTH_INSUFFICIENT] this namespace requires independent review",
                "  reason: review_required",
            ],
        ),
        (
            422,
            {
                "code": "VALIDATION_FAILED",
                "message": "this is the draft's own text; accept the draft",
                "reason": "same_as_draft",
            },
            [
                "loom learnings: [VALIDATION_FAILED] this is the draft's own text; accept the "
                "draft",
                "  reason: same_as_draft",
            ],
        ),
        (
            404,
            {"code": "RESOURCE_NOT_FOUND", "message": "no such candidate"},
            ["loom learnings: [RESOURCE_NOT_FOUND] no such candidate"],
        ),
        (
            503,
            {
                "code": "OVERLOADED",
                "message": "not every replica keeps a draft private; retry after the rollout",
                "retry_after_s": 30,
            },
            [
                "loom learnings: [OVERLOADED] not every replica keeps a draft private; retry "
                "after the rollout"
            ],
        ),
    ],
)
def test_a_refusal_prints_the_servers_code_and_reason(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: int,
    detail: dict[str, Any],
    said: list[str],
) -> None:
    """Fails when a refused decision exits 0, prints an outcome, or loses the server's
    code or reason, and when the 503 of a rollout is sent again: the wait it names is 30
    seconds, and the person runs the printed command again once the rollout is done."""
    server = _wired(monkeypatch, tmp_path, _Server([_draft()]))
    server.refusals[REVIEW] = httpx.Response(
        status, headers={"Retry-After": "30"}, json={"detail": detail}
    )
    code, out, err = _run(capsys, "accept", DRAFT_ID, "--sha256", SHA, "--apply")
    assert (code, out) == (1, "")
    assert err.split("\n") == [*said, ""]
    assert BEARER not in out + err
    assert [op for op, _ in server.calls] == [LIST, REVIEW]


def test_json_prints_the_answer_or_the_candidate_as_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft, seed = _draft(), _seed()
    server = _wired(monkeypatch, tmp_path, _Server([draft, seed]))
    own = tmp_path / "fact.txt"
    own.write_text(TEXT + "\n")
    code, out, err = _run(capsys, "accept", DRAFT_ID, "--sha256", OTHER_SHA, "--json")
    assert code == 0 and json.loads(out) == draft
    said = err.split("\n")
    assert said[:2] == [
        "--sha256 is not the hash of this candidate as it reads now",
        "nothing was sent. To accept this text, run:",
    ]
    assert shlex.split(said[2])[-3:] == ["--sha256", SHA, "--apply"]
    for action, flags in (("accept", ()), ("reject", ("--reason", "Out of date."))):
        code, out, err = _run(capsys, action, SEED_ID, *flags, "--json")
        assert code == 0 and json.loads(out) == seed
        assert err == f"{APPLY_HINT}\n"
    code, out, err = _run(capsys, "rewrite", DRAFT_ID, "--from", str(own), "--json")
    assert code == 0 and json.loads(out) == draft
    assert err.split("\n")[:2] == [
        "your text is the draft's own text, which the server refuses: accept the draft",
        "nothing was sent. To store your text in place of the draft's, run:",
    ]
    assert not server.reviews()
    # With `--apply` standard output is the write's answer and no outcome line.
    code, out, err = _run(capsys, "accept", DRAFT_ID, "--sha256", SHA, "--apply", "--json")
    assert (code, err) == (0, "")
    answer = json.loads(out)
    assert (answer["candidate_id"], answer["decision"]) == (DRAFT_ID, "promoted")
    assert "accepted" not in out


def test_the_help_says_how_a_draft_is_accepted(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as shown:
        cli.main(["learnings", "accept", "--help"])
    assert shown.value.code == 0
    said = " ".join(capsys.readouterr().out.split())
    documented = " ".join((cli_learnings.__doc__ or "").split())
    for sentence in (
        "A curator's draft is accepted and rewritten by the hash the server serves for its "
        "text, and a proposed operation is accepted by the hash of the draft with its golden "
        "parameters; `show` prints either.",
        "a person who administers the namespace, signed in under their own name",
        "`--source-kind` narrows that read to one producer",
    ):
        assert sentence in documented and sentence in said, sentence
    for action in ("list", "show", "accept", "reject", "rewrite"):
        assert f"loom learnings {action} " in documented
