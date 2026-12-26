"""`loom review show|confirm|correct|reject|withdraw`, against a server answering
memory.get_by_id, memory.chain and decision.review as the wire models serve them. These tests fail when `show` prints other
lines than the decision, its origin and confirmation, why a review is closed to the
caller in the server's words, the quote as served (its offset text, never one made from
milliseconds), its check flags and its full hash; when `--history` prints a record
other than as stored (the actor's prefix, a correction's texts, a withdrawn reject);
when it prints review records the server did not read as a decision nobody reviewed;
when it asks for the review records without `--history`; when a review is sent without
--apply or a yes at a terminal, or with another hash than the one given or shown; when
a correction sends other fields than its flags give, or a mark's output names no way to
withdraw it."""

from __future__ import annotations

import json
import shlex
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_review
from loom.decision import DecisionClient

from server.memory.api.models_crud import MemoryGetByIdOutput
from server.memory.api.models_decision import (
    DecisionReviewOutput,
    DecisionReviewQueueOutput,
    QueueItem,
    QueueQuote,
    QueueRow,
)
from server.memory.api.models_trust import (
    CheckFlagOut,
    Confirmation,
    ConfirmedBy,
    MarkedWrong,
    QuoteOut,
    ReviewEntry,
)
from tests.unit.cli_commands import parsed, session_of

MID = "6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11"
SHA = "c97ace4c8fef2cee8fa0f3c9f52aab18dbd4f42438afe362ffb8f75ce4c04b84"
SAID = datetime(2026, 11, 3, 14, 12, tzinfo=UTC)
QUOTE = QuoteOut(
    text="so let's drop the Redis session cache and keep the in-process one at 18 MB",
    turn_id=4,
    speaker="Ben",
    offset_start_ms=754_000,
    offset_end_ms=760_000,
    said_at=SAID,
    recording_file=1,
    recording_files=1,
    offset_text="12:34 into the recording",
)
FLAG = CheckFlagOut(
    category="number",
    text="18",
    field="quote",
    quote_index=0,
    char_start=67,
    char_end=69,
    offset_ms=754_000,
    said_at=SAID,
    recording_file=1,
    offset_text="12:34 into the recording",
)


def _decision(**over: Any) -> dict[str, Any]:
    out = MemoryGetByIdOutput(
        found=True,
        memory_id=MID,
        namespace="eng",
        memory_key="decision:redis",
        memory_type="decision",
        value="Decided Drop the Redis session cache.",
        content_sha256=SHA,
        origin="meeting",
        confirmation=Confirmation(),
        check_flags=[FLAG],
        quote=QUOTE,
    )
    for name, value in over.items():
        setattr(out, name, value)
    return json.loads(out.model_dump_json())


def _review(at: str, action: str, actor: str, **over: Any) -> ReviewEntry:
    return ReviewEntry(
        review_id=over.pop("review_id", f"r-{at}"),
        action=action,
        via="decision.review",
        actor=actor,
        at=datetime.fromisoformat(f"2026-03-{at}:00+00:00"),
        participant=over.pop("participant", False),
        **over,
    )


def _reviewed(**over: Any) -> dict[str, Any]:
    out = DecisionReviewOutput(
        changed=True,
        memory_id=MID,
        namespace="eng",
        version=7,
        content_sha256=SHA,
        status="active",
        confirmation=Confirmation(
            state="confirmed",
            by=[ConfirmedBy(actor="human:ana@acme.com", at=SAID, participant=True)],
        ),
        review_id="r1",
        actor="human:ana@acme.com",
        check_flags_reviewed=1,
        sha256_before=SHA,
        participant=True,
    )
    for name, value in over.items():
        setattr(out, name, value)
    return json.loads(out.model_dump_json())


class _Server:
    def __init__(self) -> None:
        self.answer: dict[str, Any] = _decision()
        self.reviewed: dict[str, Any] = _reviewed()
        self.refusal: dict[str, Any] | None = None  # decision.review's
        self.read_refusal: dict[str, Any] | None = None  # memory.get_by_id's
        self.calls: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.chains: list[dict[str, Any]] = []
        self.requests: list[str] = []
        self.queue: list[dict[str, Any]] = []  # decision.review_queue's answers, in turn
        self.queued: list[dict[str, Any]] = []  # its bodies

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.requests.append(op)
        if op == "ops.capabilities":
            ops = [
                {"name": "memory.get_by_id", "required_role": "VIEWER"},
                {"name": "decision.review", "required_role": "VIEWER"},
                {"name": "decision.review_queue", "required_role": "VIEWER"},
            ]
            return httpx.Response(
                200, json={"build_commit": "abc1234", "schema_version": "1", "ops": ops}
            )
        if op == "memory.chain":
            self.chains.append(json.loads(request.content))
            seed = {"memory_key": "decision:redis", "outcome": "Drop the Redis session cache"}
            answer = {"seed": seed["memory_key"], "seed_decision": seed, "nodes": [], "edges": []}
            return httpx.Response(200, json=answer)
        if op == "decision.review_queue":
            self.queued.append(json.loads(request.content))
            return httpx.Response(200, json=self.queue.pop(0))
        if op == "decision.review":
            self.reviews.append(json.loads(request.content))
            if self.refusal is not None:
                return httpx.Response(403, json={"detail": self.refusal})
            return httpx.Response(200, json=self.reviewed)
        assert op == "memory.get_by_id", op
        self.calls.append(json.loads(request.content))
        if self.read_refusal is not None:
            return httpx.Response(403, json={"detail": self.read_refusal})
        return httpx.Response(200, json=self.answer)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    wire = _Server()
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", "http://example.invalid")
    monkeypatch.setenv("LOOM_API_KEY", "private-pipeline-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(wire)
        kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    return wire


def _run(*argv: str) -> int:
    return cli.main(["review", "show", MID, "--namespace", "eng", "--org", "acme", *argv])


def test_show_prints_the_decision_its_quote_flags_and_hash(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    saved = tmp_path / "d.json"
    assert _run("--save", str(saved)) == 0
    assert capsys.readouterr().out == (
        "Decided Drop the Redis session cache.\n"
        "From a meeting transcript · unconfirmed\n"
        "Quote, Ben · 12:34 into the recording · 2026-11-03 14:12 UTC:\n"
        "  so let's drop the Redis session cache and keep the in-process one at 18 MB\n"
        "Check the number 18 at 12:34 into the recording\n"
        f"content_sha256 {SHA}\n"
        f"Saved {saved}. Confirm with: loom review confirm {MID} --namespace eng --from "
        f"{saved} --apply --org acme\n"
    )
    assert json.loads(saved.read_text()) == {
        "memory_id": MID,
        "namespace": "eng",
        "content_sha256": SHA,
    }
    # The review records are asked for with --history only.
    assert [c.get("include_reviews") for c in server.calls] == [None]


def test_the_confirm_command_show_prints_names_the_session_of_its_run(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Fails when the command `show --save` prints leaves out the `--org`, `--server` or
    `--profile` its run was given (run as printed, it confirms at the default session's
    server and org), or prints a file name a shell would split."""
    at = "http://example.invalid"
    login = {"server": at, "access_token": "t", "expires_at": int(time.time()) + 3600}
    (tmp_path / "credentials").write_text(json.dumps({"profiles": {"work": login}}))
    saved = tmp_path / "my decision.json"
    assert _run("--save", str(saved), "--server", at, "--profile", "work") == 0
    command = capsys.readouterr().out.splitlines()[-1].partition("Confirm with: ")[2]
    again = parsed(command)
    assert session_of(command) == ("acme", at, "work")
    assert (again.action, again.memory_id, again.namespace) == ("confirm", MID, "eng")
    assert (again.from_file, again.dry_run) == (str(saved), False)


def test_show_prints_the_check_lines_agent_text_prints(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `show` words a flag otherwise than context.pack does, prints a name and
    its near-term flag as two lines, or prints a flag a person already checked."""
    from server.memory.domain.check_flags import check_lines as server_lines

    later = FLAG.model_copy(
        update={
            "offset_ms": 5_000,
            "recording_file": 2,
            "offset_text": "0:05 into recording 2 of 2",
        }
    )
    russia = later.model_copy(update={"category": "name", "text": "Russia"})
    flags = [
        later,
        russia,
        russia.model_copy(update={"category": "term_near", "suggestion": "Rusk"}),
        FLAG.model_copy(update={"category": "term", "text": "HPA", "reviewed": True}),
        FLAG.model_copy(update={"category": "term", "text": "edge", "offset_text": ""}),
    ]
    server.answer = _decision(check_flags=flags)
    assert _run() == 0
    printed = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("Check ")]
    assert printed == [
        "Check the number 18 at 0:05 into recording 2 of 2",
        "Check the name Russia at 0:05 into recording 2 of 2, it may be Rusk",
        "Check the term edge",
    ]
    assert printed == server_lines(flags)


def test_the_quote_offset_is_the_served_text(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    later = QUOTE.model_copy(
        update={
            "offset_start_ms": 5_000,
            "recording_file": 2,
            "recording_files": 2,
            "offset_text": "0:05 into recording 2 of 2",
            "said_at": datetime(2026, 11, 3, 14, 20, tzinfo=UTC),
            "link": "https://zoom.example/rec/2",
            "link_kind": "recording",
        }
    )
    server.answer = _decision(quote=later, check_flags=[])
    assert _run() == 0
    out = capsys.readouterr().out
    assert "Quote, Ben · 0:05 into recording 2 of 2 · 2026-11-03 14:20 UTC:\n" in out
    assert "Open: https://zoom.example/rec/2 (opens at the start)\n" in out
    # A quote with offset milliseconds and no offset text prints no offset.
    bare = later.model_copy(
        update={"offset_text": "", "link": "https://zoom.example/t", "link_kind": "transcript"}
    )
    server.answer = _decision(quote=bare, check_flags=[])
    assert _run() == 0
    out = capsys.readouterr().out
    assert "Quote, Ben · 2026-11-03 14:20 UTC:\n" in out
    assert "0:05" not in out
    assert "Open: https://zoom.example/t\n" in out


def test_the_confirmation_names_people_without_their_prefix(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    confirmed = Confirmation(
        state="confirmed",
        by=[
            ConfirmedBy(actor="human:ana@acme.com", at=SAID, participant=True),
            ConfirmedBy(actor="human:<erased>", at=SAID, participant=False),
        ],
        process_checked=True,
    )
    server.answer = _decision(confirmation=confirmed, check_flags=[])
    assert _run() == 0
    assert (
        "From a meeting transcript · confirmed by ana@acme.com (participant) and <erased>"
        " · checked by a process\n"
    ) in capsys.readouterr().out


def test_history_prints_each_record_as_stored(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    reviews = [
        _review("04T14:02", "confirm", "human:ana@acme.com", participant=True),
        _review(
            "05T09:40",
            "correct",
            "human:ben@acme.com",
            fields=["outcome", "alternatives"],
            before="Keep the in-process cache at 64 MB",
            after=None,
        ),
        _review("05T10:12", "withdraw", "human:ben@acme.com", withdraws="r-05T09:40"),
        _review(
            "06T08:00",
            "reject",
            "human:cy@acme.com",
            review_id="rej",
            reason="Not decided in this meeting",
        ),
        _review("06T08:05", "withdraw", "human:dee@acme.com", withdraws="rej", fields=["as_admin"]),
        _review("07T11:30", "process_checked", "process:ci-bot"),
        _review("08T12:00", "confirm", "<erased>", note="Checked with the team."),
    ]
    server.answer = _decision(check_flags=[], reviews=reviews)
    assert _run("--history") == 0
    out = capsys.readouterr().out.split(f"content_sha256 {SHA}\n")[1]
    assert out == (
        "2026-03-04 14:02 UTC  confirmed       ana@acme.com (participant)\n"
        "2026-03-05 09:40 UTC  corrected       ben@acme.com  changed: outcome, alternatives\n"
        "    before: Keep the in-process cache at 64 MB\n"
        "    after:  (text no longer kept)\n"
        "2026-03-05 10:12 UTC  withdrew        ben@acme.com\n"
        "2026-03-06 08:00 UTC  marked wrong    cy@acme.com  reason: Not decided in this meeting\n"
        "2026-03-06 08:05 UTC  reopened        dee@acme.com (namespace admin)\n"
        "2026-03-07 11:30 UTC  checked         ci-bot (process)\n"
        "2026-03-08 12:00 UTC  confirmed       <erased>\n"
        "    note: Checked with the team.\n"
    )
    assert [c.get("include_reviews") for c in server.calls] == [True]


@pytest.mark.parametrize(
    ("extra", "dropped"),
    [
        ({"degraded": ["decision_trust: review_records_unread (TimeoutError)"]}, ()),
        ({"degraded": ["decision_trust: review_records_over_cap"]}, ()),
        # A server a release behind: no confirmation, and include_reviews ignored.
        ({"ignored_args": ["include_reviews"]}, ("confirmation",)),
    ],
)
def test_reviews_the_server_did_not_read_never_print_as_none(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    extra: dict[str, Any],
    dropped: tuple[str, ...],
) -> None:
    answer = {**_decision(check_flags=[]), **extra}
    for name in dropped:
        del answer[name]
    server.answer = answer
    assert _run("--history") == 0
    out = capsys.readouterr().out
    assert "From a meeting transcript · reviews could not be read\n" in out
    assert "unconfirmed" not in out
    assert out.endswith(f"content_sha256 {SHA}\nThe review history could not be read.\n")
    # A read with no records at all still says no one reviewed it: an empty history.
    server.answer = _decision(check_flags=[], reviews=[])
    assert _run("--history") == 0
    out = capsys.readouterr().out
    assert "· unconfirmed\n" in out and out.endswith(f"content_sha256 {SHA}\n")


def test_a_missing_or_other_row_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.answer = {"found": False}
    assert _run() == 1
    assert "no decision" in capsys.readouterr().err
    server.answer = _decision(memory_type="semantic")
    assert _run() == 1


def test_the_command_keeps_no_actor_formatter_of_its_own() -> None:
    assert not hasattr(cli_review, "_actor_text")
    assert cli_review.actor_text.__module__ == "loom.cli_text"


def test_show_says_why_a_review_is_closed_in_the_servers_words(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    sentence = (
        "You aren't on this meeting's attendee list as ana@acme.com. Ask someone with "
        "write access to this namespace to confirm it."
    )
    server.answer = _decision(
        check_flags=[],
        review_actions=[],
        review_refusals={"confirm": "not_participant", "withdraw": "not_participant"},
        review_refusal_text={"confirm": sentence, "withdraw": sentence},
    )
    assert _run() == 0
    out = capsys.readouterr().out
    assert out.startswith(
        f"Decided Drop the Redis session cache.\nFrom a meeting transcript · unconfirmed\n"
        f"{sentence}\nQuote"
    )


# loom review confirm|withdraw


class _Stdin:
    """A terminal whose person answers `answer` ('' reads as end of input)."""

    def __init__(self, answer: str, *, tty: bool = True) -> None:
        self.answer, self.tty = answer, tty

    def isatty(self) -> bool:
        return self.tty

    def readline(self) -> str:
        return self.answer


def _act(*argv: str) -> int:
    return cli.main(["review", *argv[:1], MID, "--namespace", "eng", "--org", "acme", *argv[1:]])


def test_nothing_is_sent_without_apply(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=False))
    assert _act("confirm", "--sha256", SHA, "--note", "matches the notes") == 0
    out = capsys.readouterr().out
    assert server.requests == []
    assert '"action": "confirm"' in out and SHA in out and "--apply" in out
    assert _act("withdraw") == 0
    assert server.requests == []


def test_the_saved_hash_is_sent_and_the_confirm_is_said_in_words(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=False))
    saved = tmp_path / "d.json"
    other = "a" * 64
    saved.write_text(json.dumps({"memory_id": MID, "namespace": "eng", "content_sha256": other}))
    assert _act("confirm", "--from", str(saved), "--apply") == 0
    ((sent,),) = [server.reviews]
    assert (sent["action"], sent["if_match_sha256"], sent["namespace"]) == (
        "confirm",
        other,
        "eng",
    )
    out = capsys.readouterr().out
    assert out == "Confirmed by ana@acme.com (participant). 1 check flag marked as checked.\n"
    assert "human:" not in out
    server.reviewed = _reviewed(actor="process:ci-bot", participant=False, check_flags_reviewed=0)
    assert _act("confirm", "--sha256", SHA, "--apply") == 0
    assert capsys.readouterr().out == "Checked by ci-bot (process).\n"
    assert _act("withdraw", "--apply") == 0
    assert capsys.readouterr().out == (
        "Confirmation withdrawn. The decision's text stays as it is.\n"
    )
    withdraw = server.reviews[-1]
    assert (withdraw["namespace"], withdraw["memory_id"], withdraw["action"]) == (
        "eng",
        MID,
        "withdraw",
    )
    assert "if_match_sha256" not in withdraw and "note" not in withdraw
    assert server.calls == []  # no read: the hash was given


def test_a_refusal_prints_the_servers_message_and_reason(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.refusal = {
        "code": "AUTH_INSUFFICIENT",
        "message": "Confirming needs write access to this namespace.",
        "reason": "writer_required",
    }
    assert _act("confirm", "--sha256", SHA, "--apply") == 1
    err = capsys.readouterr().err
    assert "Confirming needs write access to this namespace. (writer_required)" in err


@pytest.mark.parametrize("answer", ["y\n", "Yes\n"])
def test_at_a_terminal_the_shown_hash_is_sent_after_a_yes(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin(answer))
    assert _act("confirm") == 0
    captured = capsys.readouterr()
    assert f"content_sha256 {SHA}\n" in captured.out
    assert "Send confirm for this text? [y/N] " in captured.err
    ((read,),) = [server.calls]
    assert read["memory_id"] == MID and "include_reviews" not in read
    ((sent,),) = [server.reviews]
    assert (sent["action"], sent["if_match_sha256"]) == ("confirm", SHA)


@pytest.mark.parametrize("answer", ["n\n", "\n", ""])
def test_at_a_terminal_anything_but_yes_sends_nothing(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin(answer))
    assert _act("confirm", "--apply") == 1
    assert "Nothing was sent." in capsys.readouterr().err
    assert server.reviews == [] and len(server.calls) == 1


def test_at_a_terminal_a_refused_read_exits_2_and_sends_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read before the question fails as `show`'s does: exit 2, not the 1 of a review
    the server refused."""
    monkeypatch.setattr("sys.stdin", _Stdin("y\n"))
    server.read_refusal = {
        "code": "AUTH_INSUFFICIENT",
        "message": "Needs viewer on eng.",
        "reason": "role",
    }
    assert _act("confirm") == 2
    assert "Needs viewer on eng. (role)" in capsys.readouterr().err
    assert server.reviews == []


def test_a_given_hash_at_a_terminal_reads_nothing_and_asks_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("n\n"))
    given = "b" * 64
    assert _act("confirm", "--sha256", given) == 0
    assert server.requests == [] and "[y/N]" not in capsys.readouterr().err
    assert _act("confirm", "--sha256", given, "--apply") == 0
    assert server.calls == [] and server.reviews[0]["if_match_sha256"] == given


def test_off_a_terminal_a_confirm_needs_a_hash(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("y\n", tty=False))
    assert _act("confirm", "--apply") == 2
    assert "needs --sha256 or --from FILE off a terminal" in capsys.readouterr().err
    assert server.requests == []


async def test_the_sdk_takes_the_four_review_actions() -> None:
    client = DecisionClient(agent=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await client.review(MID, "verify")  # type: ignore[arg-type]


def test_correct_and_reject_send_their_flags_only_with_apply(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("", tty=False))
    fix = ("--outcome", "Keep it at 80 MB", "--alternative", "Drop it", "--alternative", "Both")
    assert _act("correct", "--sha256", SHA, *fix) == 0
    assert server.requests == [] and "--apply" in capsys.readouterr().out
    assert _act("correct", "--sha256", SHA, *fix, "--apply") == 0
    sent = server.reviews[-1]
    assert (sent["action"], sent["if_match_sha256"]) == ("correct", SHA)
    assert sent["fields"] == {"outcome": "Keep it at 80 MB", "alternatives": ["Drop it", "Both"]}
    capsys.readouterr()
    server.reviewed = _reviewed(content_sha256="d" * 64)
    assert _act("correct", "--sha256", SHA, "--reasoning", "Measured", "--apply") == 0
    assert capsys.readouterr().out == (
        f"Edited and confirmed by ana@acme.com (participant). content_sha256 {'d' * 64}\n"
    )
    server.reviewed = _reviewed(status="rejected")
    assert _act("reject", "--sha256", SHA, "--reason", "Not decided here", "--apply") == 0
    sent = server.reviews[-1]
    assert (sent["action"], sent["reason"], sent["if_match_sha256"]) == (
        "reject",
        "Not decided here",
        SHA,
    )
    # The command to withdraw carries the --org the run was given.
    assert capsys.readouterr().out == (
        f"Marked as wrong. Withdraw the mark with: loom review withdraw {MID} --namespace eng"
        " --apply --org acme\n"
    )
    assert _act("correct", "--sha256", SHA, "--apply") == 2  # nothing to correct


def test_a_withdraw_that_reopened_says_so(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.reviewed = _reviewed(reopened=True)
    assert _act("withdraw", "--apply") == 0
    assert capsys.readouterr().out == "Decision reopened.\n"
    server.reviewed = _reviewed(reopened=True, as_admin=True)
    assert _act("withdraw", "--apply") == 0
    assert capsys.readouterr().out == "Decision reopened as namespace admin.\n"


@pytest.mark.parametrize(
    ("argv", "body"),
    [
        (("correct", "--outcome", "Keep it at 80 MB"), {"fields": {"outcome": "Keep it at 80 MB"}}),
        (("reject", "--reason", "Not decided here"), {"reason": "Not decided here"}),
    ],
)
def test_at_a_terminal_correct_and_reject_send_the_shown_hash_after_a_yes(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    argv: tuple[str, ...],
    body: dict[str, Any],
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("y\n"))
    assert _act(*argv) == 0
    captured = capsys.readouterr()
    assert f"content_sha256 {SHA}\n" in captured.out
    assert f"Send {argv[0]} for this text? [y/N] " in captured.err
    if argv[0] == "correct":
        assert "outcome: Drop the Redis session cache -> Keep it at 80 MB" in captured.out
        ((chain,),) = [server.chains]
        assert {k: chain.get(k) for k in ("direction", "depth", "max_hops")} == {
            "direction": "why",
            "depth": 1,
            "max_hops": None,
        }
    ((sent,),) = [server.reviews]
    assert sent["action"] == argv[0] and sent["if_match_sha256"] == SHA
    assert {k: sent[k] for k in body} == body


@pytest.mark.parametrize("answer", ["n\n", "\n", ""])
@pytest.mark.parametrize("argv", [("correct", "--outcome", "X"), ("reject", "--reason", "R")])
def test_at_a_terminal_anything_but_yes_sends_no_correction_or_mark(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    argv: tuple[str, ...],
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin(answer))
    assert _act(*argv) == 1
    assert "Nothing was sent." in capsys.readouterr().err
    assert server.reviews == []


@pytest.mark.parametrize("argv", [("correct", "--outcome", "X"), ("reject", "--reason", "R")])
def test_off_a_terminal_correct_and_reject_need_a_hash(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    argv: tuple[str, ...],
) -> None:
    monkeypatch.setattr("sys.stdin", _Stdin("y\n", tty=False))
    assert _act(*argv, "--apply") == 2
    assert server.requests == []


# ---- loom review list ----

LATER_MID = "7c58d0c8-2a1f-4d62-8e3b-1e4d3a7f9b22"


def _queue_row(**over: Any) -> QueueRow:
    row = QueueRow(
        memory_id=MID,
        namespace="eng",
        memory_key="decision:redis",
        content_sha256=SHA,
        version=7,
        outcome="Drop the Redis session cache",
        category="architecture",
        scenario="session cache",
        origin="meeting",
        confirmation=Confirmation(),
        check_flags=[FLAG],
        item=QueueItem(
            title="Weekly planning",
            item_time=datetime(2026, 11, 3, 14, 0, tzinfo=UTC),
            source_uri="zoom://weekly",
        ),
        quote=QueueQuote(**QUOTE.model_dump()),
    )
    for name, value in over.items():
        setattr(row, name, value)
    return row


def _page(*rows: QueueRow, **over: Any) -> dict[str, Any]:
    out = DecisionReviewQueueOutput(rows=list(rows), total=len(rows), participant_items=0, **over)
    return json.loads(out.model_dump_json())


def _list_cmd(*argv: str) -> int:
    return cli.main(["review", "list", "--namespace", "eng", "--org", "acme", *argv])


def test_list_prints_a_two_line_block_per_row_and_the_next_page(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    later = QUOTE.model_copy(
        update={"offset_start_ms": 5_000, "recording_file": 2, "recording_files": 2}
    )
    later = later.model_copy(update={"offset_text": "0:05 into recording 2 of 2"})
    chat = _queue_row(
        memory_id=LATER_MID,
        origin="chat",
        check_flags=[],
        outcome="Ship the new\n  onboarding on Friday",
        item=QueueItem(
            title="#design  weekly\nsync",
            item_time=datetime(2026, 11, 4, 9, 0, tzinfo=UTC),
            source_uri="slack://c/1",
        ),
        quote=QueueQuote(text="ship it", speaker=""),
    )
    flagged = _queue_row(quote=QueueQuote(**later.model_dump()))
    russia = FLAG.model_copy(update={"category": "name", "text": "Russia"})
    flagged.check_flags = [
        FLAG,
        russia,
        russia.model_copy(update={"category": "term_near", "suggestion": "Rusk"}),
        FLAG.model_copy(update={"category": "term", "text": "HPA", "reviewed": True}),
    ]
    server.queue.append(_page(flagged, chat, next_cursor="eyJ0Ijo"))
    assert _list_cmd("--origin", "meeting", "--mine") == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines == [
        f"{MID}  unconfirmed  meeting  Weekly planning 2026-11-03  Ben 0:05 into recording 2 of"
        " 2  check flags: 18(number) Russia(name, may be Rusk)",
        "    Drop the Redis session cache",
        f"{LATER_MID}  unconfirmed  chat  #design weekly sync 2026-11-04  -  check flags: none",
        "    Ship the new onboarding on Friday",
        "Next page: loom review list --namespace eng --origin meeting --mine --cursor eyJ0Ijo"
        " --org acme",
    ]
    for first in lines[0:4:2]:
        assert len(first.split("  ")) == 6, first
    assert SHA not in out  # the hash is in show and --json only
    (body,) = server.queued
    assert body["origin"] == "meeting" and body["participant_mine"] is True
    assert body["window_days"] == 30 and "cursor" not in body


def test_list_sends_a_sensitive_decisions_reader_to_show(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    high = _queue_row(sensitivity="high", outcome="", scenario="", content_sha256="")
    server.queue.append(_page(high))
    assert _list_cmd() == 0
    lines = capsys.readouterr().out.splitlines()
    # Its check flags, which the list leaves out, print as an empty field.
    assert lines[0].endswith("  Ben 12:34 into the recording  -"), lines[0]
    assert (
        lines[1] == f"    (sensitive: loom review show {MID} --namespace eng --org acme reads it)"
    )


def test_list_sends_its_filters(server: _Server, capsys: pytest.CaptureFixture[str]) -> None:
    server.queue.append(_page())
    assert (
        _list_cmd(
            "--all-dates",
            "--key",
            "decision:redis",
            "--source-uri",
            "zoom://weekly",
            "--with-check-flags",
            "--needs-evidence",
            "--quotes",
            "--limit",
            "5",
            "--cursor",
            "c1",
        )
        == 0
    )
    (body,) = server.queued
    identity = ("org", "namespace", "agent", "user_id", "session_id", "run_id")
    assert {k: v for k, v in body.items() if k not in identity} == {
        "window_days": 0,
        "memory_key": "decision:redis",
        "source_uri": "zoom://weekly",
        "has_check_flags": True,
        "needs_evidence": True,
        "include_quotes": True,
        "limit": 5,
        "cursor": "c1",
    }
    with pytest.raises(SystemExit):
        _list_cmd("--older")
    server.queue.append(_page())
    assert _list_cmd("--marked-wrong") == 0
    assert server.queued[-1]["marked_wrong"] is True


def test_list_marked_wrong_names_the_marker_and_the_item(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    at = datetime(2026, 11, 5, 10, 0, tzinfo=UTC)
    marked = Confirmation(marked_wrong=MarkedWrong(actor="human:cy@acme.com", at=at))
    recorded = _queue_row(
        memory_id=LATER_MID,
        origin="recorded",
        confirmation=marked,
        item=QueueItem(title="", source_uri=""),
        quote=None,
        check_flags=[],
        outcome="Keep the nightly build",
    )
    server.queue.append(_page(_queue_row(confirmation=marked), recorded))
    assert _list_cmd("--marked-wrong") == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{MID}  marked wrong by cy@acme.com 2026-11-05  meeting  Weekly planning",
        "    Drop the Redis session cache",
        f"{LATER_MID}  marked wrong by cy@acme.com 2026-11-05  recorded  -",
        "    Keep the nightly build",
    ]


@pytest.mark.parametrize(
    "window", [("--window-days", "7"), ("--all-dates",), ()], ids=["days", "all", "none"]
)
def test_list_marked_wrong_next_page_replays_the_first_pages_filters(
    server: _Server, capsys: pytest.CaptureFixture[str], window: tuple[str, ...]
) -> None:
    # The view lists at every date: a window sent with the first page and left out of the
    # printed next page would be refused as CURSOR_FILTERS_CHANGED.
    server.queue.append(_page(_queue_row(), next_cursor="eyJ0Ijo"))
    assert _list_cmd("--marked-wrong", *window) == 0
    line = capsys.readouterr().out.splitlines()[-1]
    assert line.startswith("Next page: ")
    server.queue.append(_page())
    assert cli.main(shlex.split(line.removeprefix("Next page: "))[1:]) == 0
    first, after = server.queued
    assert "window_days" not in first
    assert after == {**first, "cursor": "eyJ0Ijo"}


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        ((), "No decisions of meetings or threads wait for review."),
        (("--origin", "meeting"), "No meeting decisions wait for review."),
        (("--origin", "chat"), "No Slack decisions wait for review."),
        (("--origin", "issue"), "No issue decisions wait for review."),
        (("--marked-wrong",), "No decision is marked wrong."),
    ],
)
def test_list_says_why_a_page_is_empty(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...], said: str
) -> None:
    server.queue.append(_page())
    assert _list_cmd(*argv) == 0
    assert capsys.readouterr().out == said + "\n"


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        ((), "Nothing from conversations you were in."),
        (("--origin", "meeting"), "Nothing from meetings you attended."),
        (("--origin", "chat"), "Nothing from Slack conversations you were in."),
        (("--origin", "email"), "Nothing from email threads you were in."),
    ],
)
def test_list_mine_counts_the_others_that_wait(
    server: _Server, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...], said: str
) -> None:
    server.queue.append(_page())
    whole = _page(_queue_row())
    whole.update(total=14, participant_items=2)
    server.queue.append(whole)
    assert _list_cmd("--mine", *argv) == 0
    rest = " ".join(("loom review list --namespace eng", *argv, "--org acme"))
    assert capsys.readouterr().out == f"{said} 12 others wait: {rest}\n"
    mine, every = server.queued
    assert mine["participant_mine"] is True and "participant_mine" not in every
    assert every["limit"] == 1


def test_list_points_to_the_older_decisions(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.queue.append(_page(older_total=214))
    assert _list_cmd() == 0
    assert capsys.readouterr().out == (
        "None from the last 30 days. 214 older decisions wait:"
        " loom review list --namespace eng --all-dates --org acme\n"
    )


def test_list_says_when_the_actions_went_unread(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.queue.append(_page(_queue_row(), degraded=["decision_trust: roles_unread"]))
    assert _list_cmd() == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == cli_review.ACTIONS_UNREAD
    assert "degraded: decision_trust: roles_unread" in captured.err


def test_list_json_prints_the_answer_with_the_hash(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.queue.append(_page(_queue_row()))
    assert _list_cmd("--json") == 0
    assert json.loads(capsys.readouterr().out)["rows"][0]["content_sha256"] == SHA


async def test_the_sdk_sends_the_queue_filters(server: _Server) -> None:
    from loom import Agent

    server.queue.append(_page())
    async with Agent(org="acme", namespace="eng", agent="a") as agent:
        await agent.decision.review_queue(origin="chat", has_check_flags=False, window_days=0)
    (body,) = server.queued
    assert body == {
        "org": "acme",
        "namespace": "eng",
        "window_days": 0,
        "limit": 20,
        "has_check_flags": False,
        "origin": "chat",
    }
