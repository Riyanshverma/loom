"""`loom worklist` (the Python SDK's command): each kind's total, reason and settling
role with the command that reads or settles one of its rows, the kinds that were not
listed with their cause, and one kind's rows.

These tests fail when the command lists rows nobody asked for, sends a limit or a window
of its own or one outside the operation's bounds, prints a number for a kind that was not
read, prints a value or an id of a memory row, hides a scan cap, and when an unknown kind
or a refusal exits 0. They also fail when a kind's header names no command or one the
parser refuses, when a row leaves out its reference, its steward, its verifier or its
runs, when a run number the server did not read is printed, when a note about a
partial answer is lost or printed on standard output, when an upstream change is not
printed under its upstream, and when a printed command does not send the row's link
where the row is. They fail too when the join requests that wait for the caller are not
counted last with the command that lists them, are counted when none waits, or when a
refusal of their read hides the worklist.
"""

from __future__ import annotations

import argparse
import base64
import json
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_output, cli_proposals, cli_worklist
from pydantic import ValidationError

from server.cli.login import SDK_COMMANDS
from server.identity.api.models_grants import (
    GrantsPendingForMeInput,
    GrantsPendingForMeOutput,
    _PendingForMeEntry,
)
from server.identity.api.models_worklist import (
    NamespaceWorklistInput,
    NamespaceWorklistOutput,
    WorklistEntry,
    WorklistItem,
    WorklistKind,
    WorklistNotListed,
)
from server.memory.api.models_replaced import NamesReplaced
from server.memory.api.models_upstream import (
    KeepCall,
    KeepCallArguments,
    SuccessorRef,
    UpstreamChange,
)
from server.memory.domain.definitions import CURATOR_DRAFT_KIND, LIVE_OPERATION_DRAFT_KIND
from server.memory.domain.worklist import GRADED_COVERS, KINDS, SERVED_COVERS, Kind
from tests.unit import cli_commands
from tests.unit.clock_fake import ManualClock
from tests.unit.test_cli_curator import _wired

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC).timestamp()
AT = "2027-01-12T12:00:00"
SESSION = {"agent": "loom-cli", "user_id": "-", "session_id": "-", "run_id": "-"}
TOTALS = {"conflict": 12, "evidence_changed": 2, "stale_verification": 0, "proposal": 3}
# The open conflicts the fake deployment's conflicted rows make.
CONFLICTS = 7
# The fake deployment's own kinds are the memory-row kinds; a kind of entries is one a
# test hands it.
ROW_KINDS = tuple(k for k in KINDS if k.row)
BY_NAME = {k.kind: k for k in KINDS}
MEMORY_ID = "00000000-0000-0000-0000-000000000001"
# What a header says after the command that settles a row of a kind no command reads.
SETTLE_HINT = "(add `--help` for its fields; this command's `--json` prints each row's ids)"
# The kinds a named command reads one row of: the command's words after the program, and
# what the header adds about its placeholders besides REF.
READS = {
    "definition_dispute": ("definitions disputes --term REF --namespace team", ""),
    "report": ("reports show REF --namespace team", ""),
    "review": (
        "stewardship show --kind KIND REF --namespace team",
        "; KIND: its target's kind, memory or document; a memory also takes `--agent AGENT`,"
        " the agent in its brackets",
    ),
    "discussion_decision": ("review show REF --namespace team", ""),
    "duplicate": (
        "call memory.dedup_list --namespace team",
        "it lists each duplicate under its canonical, with the ids and the canonical key"
        " `memory.dedup_resolve` takes",
    ),
    "proposal": ("proposals show REF --namespace team", ""),
    "link_suggestion": (
        "call memory.suggestions limit:=100 --namespace team",
        "it lists each suggestion by its id, a row's first cell listed with"
        " `--kind link_suggestion`, with the content_sha256 `memory.suggestion_decide`"
        " takes as approved_sha256 to accept it",
    ),
    "change_request": (
        "call memory.change_requests limit:=100 --namespace team",
        "it lists each memory with its current text, what is asked and the fingerprint"
        " `memory.change_request_decide` takes",
    ),
    "misleading_memory": (
        "memory prune --group misleading --namespace team",
        "it lists each memory with how often agents reported and used it; `--apply` expires them",
    ),
    "learning": (
        "learnings show REF --source-kind SEEDER --namespace team",
        "; SEEDER: its producer, the cell after REF",
    ),
    CURATOR_DRAFT_KIND: (
        f"learnings show REF --source-kind {CURATOR_DRAFT_KIND} --namespace team",
        "",
    ),
    LIVE_OPERATION_DRAFT_KIND: (
        f"learnings show REF --source-kind {LIVE_OPERATION_DRAFT_KIND} --namespace team",
        "",
    ),
    "skill_draft": ("skill show team/REF --revision N", "; N: its revision"),
    "suite_draft": ("suites show REF --namespace team", ""),
    "correction": ("corrections show REF --namespace team", ""),
    # An entity kind's pairs, each with its evidence, before `entity.decide`.
    "entity_suggestion": ("call entity.suggestions kind=REF --namespace team", ""),
    # `loom ontology confirm` is named in the line, so no `loom call` line follows.
    "stale_term": (
        "ontology show REF --namespace team",
        "; it prints what changed and the `loom ontology confirm` command with the commit to"
        " pass as --seen; `loom ontology stale` with the same --namespace lists them all",
    ),
    # The settling op's own read, `status`: a person labels in the dashboard.
    "extractor_audit_due": (
        "call knowledge.links.audit action=status source=SOURCE extractor=ID version=V"
        " --namespace team",
        "SOURCE/ID@V: a row's first cell, listed with `--kind extractor_audit_due`; label its"
        " samples on Review queue → Link audits in the dashboard",
    ),
    "names_replaced": (
        "call memory.get_by_id memory_id=REF",
        "; its names_replaced says what was replaced",
    ),
    # The close takes the run and the labeler; the list reads the run's labels and notes.
    "answer_report": (
        "call assistant.feedback.list run_id=RUN include_notes:=true --namespace team",
        "RUN: a row's target key, listed with `--kind answer_report`; it lists the run's"
        " labels with their notes, and `assistant.feedback.close` takes the run and the"
        " labeler, the row's first cell",
    ),
}
# The kinds whose header names the server CLI's command that settles one row, in place of
# `loom call` on the settling op: the command's words, and what the header adds about its
# placeholders besides REF.
SETTLES = {
    "channel_pending_notice": (
        "knowledge source update --namespace team --name SOURCE --confirm-channel REF",
        "; SOURCE: its target key, the Slack source. It prints the notice to post in the"
        " channel and the command that confirms it. It is the server CLI's command (the"
        " server package or image); without it, confirm in the dashboard: Document sources"
        " → the source → Channels waiting for their notice. Not to be read? Remove the app"
        " from the channel (it leaves this list after two syncs, nothing read), or add an"
        " exclude pattern; a channel waiting for the mining notice also leaves it when the"
        " source's mining is turned off",
    ),
    "channel_proposed": (
        "knowledge source update --namespace team --name SOURCE --confirm-channel REF",
        "; SOURCE: its target key, the Slack source. It prints the notice to post in the"
        " channel and the command that confirms it; after confirming, add the app to the"
        " channel: Loom never joins. It is the server CLI's command (the server package or"
        " image); without it, confirm in the dashboard: Document sources → the source →"
        " Channels waiting for their notice. Not to be read? Add an exclude pattern to the"
        " propose item",
    ),
}
# Two kinds `KINDS` lacks, as a later server could list them.
LATER = Kind("later_kind", "Why a later kind waits.", "later.settle", "admin", row=False)
UNSETTLED = Kind("unsettled_kind", "Why an unsettled kind waits.", "", "", row=False)
GRADES = {"pass": 1, "fail": 1, "ungraded": 1}
ROW = "  deploy/window  by sre-agent  served 9 times to 2 agents  written 3d ago"


def _item(key: str, **more: Any) -> WorklistItem:
    fields = {
        "kind": "conflict",
        "memory_key": key,
        "memory_id": MEMORY_ID,
        "version": 424242,
        "agent": "sre-agent",
        "user_id": "-",
        "session_id": "-",
        "source_class": "agent",
        "sensitivity": "normal",
        "updated_at": AT,
        "served_count": 9,
        "served_agents": 2,
        "last_served_at": AT,
        "used_count": 0,
        "harm_count": 0,
        **more,
    }
    return WorklistItem(**fields)


def _entry(kind: str, **more: Any) -> WorklistEntry:
    fields = {
        "kind": kind,
        "target_kind": "memory",
        "target_key": "glossary/sla",
        "agent": "-",
        "ref": "",
        "revision": None,
        "state": "open",
        "label": "",
        "waiting_since": AT,
        **more,
    }
    return WorklistEntry(**fields)


class _Server:
    """A deployment's `namespace.worklist`: each body is kept and read through the
    operation's input model, and the answer is its output model's. A kind is listed only
    when the call names it. It reads the kinds it is given, then the kind of each entry
    as `KINDS` declares it. `extra` is merged into the answer and `dropped` names the
    keys the answer and its rows omit. Its `grants.pending_for_me` answers `requests`,
    or `requests_refusal`, and keeps its bodies in `request_calls`. `paused` is the
    `link_suggestion` kind's `paused_reason`."""

    def __init__(
        self,
        items: list[WorklistItem] | None = None,
        entries: list[WorklistEntry] | None = None,
        not_listed: list[WorklistNotListed] | None = None,
        capped: str = "",
        served_recorded: bool = True,
        refusal: tuple[int, dict[str, Any]] | None = None,
        kinds: tuple[Kind, ...] = ROW_KINDS,
        extra: dict[str, Any] | None = None,
        dropped: tuple[str, ...] = (),
        requests: list[_PendingForMeEntry] | None = None,
        requests_refusal: tuple[int, dict[str, Any]] | None = None,
        paused: str | None = None,
        **answered: Any,
    ) -> None:
        self.requests, self.requests_refusal = requests or [], requests_refusal
        self.request_calls: list[dict[str, Any]] = []
        self.items, self.entries = items or [], entries or []
        self.not_listed = not_listed or []
        self.capped, self.served_recorded, self.refusal = capped, served_recorded, refusal
        self.kinds, self.extra, self.dropped = kinds, extra or {}, dropped
        self.paused = paused
        # `runs_evidence`, `graded_covers`, `fallback_steward` and `fallback_problem`.
        self.answered = answered
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/grants.pending_for_me":
            return self._requests(request)
        assert request.url.path == "/v1/namespace.worklist"
        body = json.loads(request.content)
        # The session's own identity rides every call; the rest is what the command sent.
        session = {name: body.pop(name) for name in SESSION}
        assert session == SESSION, session
        self.calls.append(body)
        if self.refusal:
            return httpx.Response(self.refusal[0], json={"detail": self.refusal[1]})
        asked = NamespaceWorklistInput.model_validate(body)
        named = set(asked.kinds or [])
        given = {k.kind for k in self.kinds}
        of_entries = dict.fromkeys(e.kind for e in self.entries if e.kind not in given)
        kinds = (*self.kinds, *(BY_NAME[name] for name in of_entries))
        known = {k.kind for k in kinds} | {n.kind for n in self.not_listed}
        totals = {
            k.kind: TOTALS.get(k.kind, len([e for e in self.entries if e.kind == k.kind]))
            for k in kinds
        }
        answer = NamespaceWorklistOutput(
            org=asked.org,
            namespace=asked.namespace,
            computed_at=AT,
            window_days=asked.window_days,
            kinds=[
                WorklistKind(
                    kind=k.kind,
                    total=totals[k.kind],
                    truncated=totals[k.kind] > asked.limit,
                    reason=k.reason,
                    settle_op=k.settle_op,
                    settle_role=k.settle_role,
                    listing_role=k.listing_role,
                    capped=k.kind == self.capped,
                    groups_total=self._groups(k.kind),
                    open_conflicts=CONFLICTS if k.kind == "conflict" else None,
                    paused_reason=self.paused if k.kind == "link_suggestion" else None,
                    open_total=sum(e.open_count or 0 for e in self.entries if e.kind == k.kind)
                    if k.kind == "entity_suggestion"
                    else None,
                )
                for k in kinds
            ],
            items=[i for i in self.items if i.kind in named][: asked.limit],
            entries=[e for e in self.entries if e.kind in named][: asked.limit],
            not_listed=self.not_listed,
            unknown_kinds=sorted(named - known),
            served_recorded=self.served_recorded,
            served_covers=SERVED_COVERS,
            **self.answered,
        )
        served = {**answer.model_dump(mode="json"), **self.extra}
        for row in (served, *served["items"], *served["entries"]):
            for name in self.dropped:
                row.pop(name, None)
        return httpx.Response(200, json=served)

    def _groups(self, kind: str) -> int | None:
        """What the entries of a kind that is listed in groups are listed under."""
        if kind == "upstream_changed":
            return len({e.upstream.key for e in self.entries if e.upstream})
        if kind == "names_replaced":
            return len({e.replaced.memory_id for e in self.entries if e.replaced})
        return None

    def _requests(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        session = {name: body.pop(name) for name in SESSION}
        assert session == SESSION, session
        self.request_calls.append(body)
        if self.requests_refusal:
            status, detail = self.requests_refusal
            return httpx.Response(status, json={"detail": detail})
        listed = GrantsPendingForMeInput.model_validate(body)
        answer = GrantsPendingForMeOutput(rows=self.requests[: listed.limit])
        return httpx.Response(200, json=answer.model_dump(mode="json"))


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_proposals.time, "time", ManualClock(NOW).time)


def _run(capsys: pytest.CaptureFixture[str], *args: str, prog: str = "") -> tuple[int, str, str]:
    argv = ["worklist", *args, "--namespace", "team", "--org", "acme"]
    code = cli.main(argv, prog=prog) if prog else cli.main(argv)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _settle(op: str) -> str:
    """The header line of a kind no command reads: `loom call` on its settling op."""
    return f"  settle one with `python -m loom call {op} --namespace team --org acme` {SETTLE_HINT}"


def _settled_by(words: str, kind: str, more: str) -> str:
    """The header line of a kind the server CLI's own command settles."""
    said = f"REF: a row's first cell, listed with `--kind {kind}`{more}"
    return f"  settle one with `loom {words} --org acme` ({said})"


def _server_parser() -> argparse.ArgumentParser:
    """The server package's `loom`, which holds the SDK's commands and its own."""
    from server.cli import app

    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for add in app._SUBCOMMAND_BUILDERS:
        add(sub)
    return parser


def _read(words: str, kind: str, more: str = "") -> str:
    """The header line of a kind a command reads one row of; a command that takes no REF
    says only what it lists."""
    said = f"REF: a row's first cell, listed with `--kind {kind}`{more}" if "REF" in words else more
    return f"  read one with `python -m loom {words} --org acme` ({said})"


def _headers(out: str) -> dict[str, list[str]]:
    """Each kind's header lines by its name, from an output that lists no kind: a header
    starts at a line with no indent."""
    headers: dict[str, list[str]] = {}
    for line in filter(None, out.split("\n")):
        if not line.startswith("  "):
            headers[line.partition(":")[0]] = []
        headers[next(reversed(headers))].append(line)
    return headers


def _commands(out: str) -> list[str]:
    """The command of each header that names one: the text in its first pair of backticks.
    The later pairs hold flags."""
    return [lines[2].split("`")[1] for lines in _headers(out).values() if len(lines) > 2]


def _listed(out: str, kind: str) -> list[str]:
    """The lines of the listed block under its first line, which names `kind`."""
    lines = out.split("\n")
    first = next(
        i for i, line in enumerate(lines) if line.startswith(f"{kind}: ") and line[-7:] == " listed"
    )
    assert lines[-1] == ""
    return lines[first + 1 : -1]


def test_the_command_is_in_both_command_lists() -> None:
    assert "worklist" in cli.COMMANDS and "worklist" in SDK_COMMANDS


def test_without_a_kind_it_prints_each_kind_and_lists_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(items=[_item("deploy/window")]))
    code, out, err = _run(capsys, "-v")
    assert (code, err) == (0, "")
    # The call counts every kind and lists none, and sends no limit of its own.
    assert server.calls == [{"org": "acme", "namespace": "team", "kinds": []}]
    by_name = {k.kind: k for k in ROW_KINDS}
    assert out.split("\n") == [
        "conflict: 12 waiting in 7 conflicts, settled by admin (conflicts.resolve)",
        f"  {by_name['conflict'].reason}",
        _settle("conflicts.resolve"),
        "evidence_changed: 2 waiting, settled by writer (memory.update_by_id)",
        f"  {by_name['evidence_changed'].reason}",
        _settle("memory.update_by_id"),
        "stale_verification: 0 waiting, settled by writer (memory.verify)",
        f"  {by_name['stale_verification'].reason}",
        _settle("memory.verify"),
        "proposal: 3 waiting, settled by admin (memory.proposal_decide)",
        f"  {by_name['proposal'].reason}",
        _read("proposals show REF --namespace team", "proposal"),
        "duplicate: 0 waiting, settled by admin (memory.dedup_resolve)",
        f"  {by_name['duplicate'].reason}",
        _read("call memory.dedup_list --namespace team", "duplicate", READS["duplicate"][1]),
        "",
    ]
    assert "deploy/window" not in out


def test_by_default_the_kinds_with_nothing_waiting_are_counted_on_one_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a kind with nothing waiting prints its three lines without `-v`, or is
    not counted, when the count names each kind (a line of internal names), and when a
    kind `--kind` names is left out for waiting nothing."""
    _wired(monkeypatch, tmp_path, _Server())
    code, out, err = _run(capsys)
    assert (code, err) == (0, "")
    assert list(_headers(out)) == [
        "conflict",
        "evidence_changed",
        "proposal",
        "nothing waiting in the other 2 kinds (-v prints each)",
    ]
    _, out, _ = _run(capsys, "--kind", "stale_verification")
    assert out.startswith("conflict: ") and "\nstale_verification: 0 waiting, " in out
    # The kind it names is no longer idle; the other idle kind still is.
    assert "nothing waiting in the other kind (-v prints it)" in out.split("\n")


def test_with_nothing_waiting_one_line_names_the_namespace_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an empty worklist does not say which namespace it read."""
    idle = (BY_NAME["stale_verification"], BY_NAME["duplicate"])
    _wired(monkeypatch, tmp_path, _Server(kinds=idle))
    code, out, err = _run(capsys)
    assert (code, out, err) == (
        0,
        "nothing waiting in the 2 kinds read in team (-v prints each)\n",
        "",
    )


def test_a_waiting_kind_prints_its_whole_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a kind with something waiting prints less than its reason: a waiting
    review would read as one the header's role settles, and an agent's token cannot."""
    monkeypatch.setitem(TOTALS, "review", 1)
    _wired(monkeypatch, tmp_path, _Server(kinds=(BY_NAME["review"],)))
    code, out, err = _run(capsys)
    assert (code, err) == (0, "")
    header, reason = out.split("\n")[:2]
    assert header == "review: 1 waiting, settled by writer (stewardship.review)"
    assert "A signed-in person who can write the namespace records a review; an agent's" in reason
    assert "token cannot." in reason


def test_without_a_namespace_it_reads_the_tokens_default_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--namespace` is required, or its default is the token's first claim and
    not the namespace the server names for the token (its `saves_to` here), in the call and
    in the printed commands, or when the command does not say which namespace it read."""
    worklist = _Server()

    def server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/me/default-namespace":
            return httpx.Response(200, json={"org": "acme", "namespace": "b", "readable": []})
        return worklist(request)

    _wired(monkeypatch, tmp_path, server)
    claims = {"namespaces": ["team-a", "b"], "saves_to": "b", "org": "acme"}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    monkeypatch.setenv("LOOM_API_KEY", f"e30.{payload}.sig")
    assert cli.main(["worklist"]) == 0
    assert worklist.calls == [{"org": "acme", "namespace": "b", "kinds": []}]
    printed = capsys.readouterr()
    assert "proposals show REF --namespace b" in printed.out
    assert printed.err.splitlines()[0] == (
        "loom worklist: namespace b, this token's default (--namespace names another)"
    )


def test_a_kind_that_was_not_read_is_named_with_its_cause_and_no_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    not_listed = [
        WorklistNotListed(kind="review", cause="role", listing_role="admin", code=""),
        WorklistNotListed(
            kind="report", cause="unavailable", listing_role="writer", code="BACKEND_UNAVAILABLE"
        ),
    ]
    _wired(monkeypatch, tmp_path, _Server(not_listed=not_listed))
    code, out, err = _run(capsys)
    assert (code, err) == (0, "")
    assert out.split("\n")[-4:] == [
        "not listed",
        "  review: not shown to your role (listed for admin)",
        "  report: could not be read (BACKEND_UNAVAILABLE)",
        "",
    ]
    # Naming a kind that was not read prints no row and no count for it.
    code, out, err = _run(capsys, "--kind", "review")
    assert (code, err) == (0, "")
    assert out.split("\n")[-2] == "  report: could not be read (BACKEND_UNAVAILABLE)"
    # A kind that was not read has no header, so no command is named for it.
    assert "stewardship show" not in out and "reports show" not in out
    assert "stewardship.review" not in out and "knowledge.reports.update" not in out


def test_a_named_kind_lists_its_memory_rows_without_a_value_or_an_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    items = [
        _item("deploy/window"),
        _item("oncall/rota", user_id="ada", session_id="s1", served_count=0, served_agents=0),
        _item("proposal/one", kind="proposal"),
    ]
    server = _wired(monkeypatch, tmp_path, _Server(items=items, capped="conflict"))
    code, out, err = _run(capsys, "--kind", "conflict", "--limit", "20")
    assert (code, err) == (0, "")
    assert server.calls == [
        {"org": "acme", "namespace": "team", "kinds": ["conflict"], "limit": 20}
    ]
    lines = out.split("\n")
    # A read that stopped at a scan cap says its total is a floor.
    assert lines[0] == (
        "conflict: at least 12 waiting in 7 conflicts, settled by admin (conflicts.resolve)"
    )
    assert lines[-4:] == [
        "conflict: 2 of 12 listed",
        "  deploy/window  by sre-agent  served 9 times to 2 agents  written 3d ago",
        "  oncall/rota  by sre-agent, user ada, session s1  served 0 times to 0 agents"
        "  written 3d ago",
        "",
    ]
    assert "proposal/one" not in out
    assert MEMORY_ID not in out and "424242" not in out


def test_a_changed_evidence_row_prints_the_state_of_its_cited_document(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a row of changed evidence does not say whether its document changed or
    is gone, or when a row of another kind prints a state."""
    items = [
        _item("refunds/annual", kind="evidence_changed", state="source_changed"),
        _item("refunds/monthly", kind="evidence_changed", state="source_gone"),
    ]
    _wired(monkeypatch, tmp_path, _Server(items=items))
    code, out, err = _run(capsys, "--kind", "evidence_changed")
    assert (code, err) == (0, "")
    assert out.split("\n")[-4:] == [
        "evidence_changed: 2 of 2 listed",
        "  refunds/annual  source_changed  by sre-agent  served 9 times to 2 agents"
        "  written 3d ago",
        "  refunds/monthly  source_gone  by sre-agent  served 9 times to 2 agents  written 3d ago",
        "",
    ]


def test_a_namespace_with_no_served_read_prints_no_served_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _Server(items=[_item("deploy/window", served_count=0)], served_recorded=False)
    _wired(monkeypatch, tmp_path, server)
    code, out, _ = _run(capsys, "--kind", "conflict")
    assert code == 0
    assert out.split("\n")[-4:] == [
        "conflict: 1 of 12 listed",
        "  no served read is recorded in the last 30 days; the order is by last write",
        "  deploy/window  by sre-agent  written 3d ago",
        "",
    ]


def test_a_named_kind_that_is_not_a_memory_row_lists_its_entries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [
        WorklistEntry(
            kind="report",
            target_kind="document",
            target_key="handbook/oncall.md",
            agent="-",
            ref="rep-1",
            revision=4,
            state="open",
            label="On-call\nhandbook",
            waiting_since=AT,
        ),
        WorklistEntry(
            kind="report",
            target_kind="memory",
            target_key="deploy/window",
            agent="sre-agent",
            ref="",
            revision=None,
            state="triaged",
            label="Deploy window",
            waiting_since=AT,
        ),
    ]
    _wired(monkeypatch, tmp_path, _Server(entries=entries))
    code, out, err = _run(capsys, "--kind", "report")
    assert (code, err) == (0, "")
    assert out.split("\n")[-4:] == [
        "report: 2 of 2 listed",
        # The reference comes first: the report's id, or the target's key when the
        # server sends none. A line break in a label a writer chose is shown escaped.
        "  rep-1  On-call\\nhandbook  open  document handbook/oncall.md revision 4  waiting 3d",
        "  deploy/window  Deploy window  triaged  memory deploy/window (agent sre-agent)"
        "  waiting 3d",
        "",
    ]


def test_json_prints_the_operations_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server(items=[_item("deploy/window")]))
    code, out, err = _run(capsys, "--kind", "conflict", "--json")
    assert (code, err) == (0, "")
    answer = NamespaceWorklistOutput.model_validate(json.loads(out))
    assert [i.memory_key for i in answer.items] == ["deploy/window"]
    assert [k.kind for k in answer.kinds] == [k.kind for k in ROW_KINDS]


def _request(namespace: str, subject: str) -> _PendingForMeEntry:
    return _PendingForMeEntry(
        namespace=namespace,
        subject=subject,
        current_role="viewer",
        requested_role="writer",
        pending_since=AT,
    )


def test_the_join_requests_that_wait_for_you_are_counted_last(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the requests the caller may decide are not counted on the last line with
    the command that lists them, in this run's session, or are read for another org."""
    requests = [_request("team", "bob@example.com"), _request("ops", "sa:coder")]
    server = _wired(monkeypatch, tmp_path, _Server(requests=requests))
    code, out, err = _run(capsys)
    assert (code, err) == (0, "")
    listing = "python -m loom namespace requests --org acme"
    assert out.split("\n")[-2:] == [f"2 join requests wait for you: {listing}", ""]
    listed = cli_commands.parsed(listing)
    assert (listed.cmd, listed.action, listed.org) == ("namespace", "requests", "acme")
    assert server.request_calls == [{"org": "acme", "namespace": "team", "limit": 500}]
    server.requests = requests[:1]
    _, out, _ = _run(capsys)
    assert out.split("\n")[-2] == f"1 join request waits for you: {listing}"


def test_no_line_counts_join_requests_when_none_waits_or_with_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    _, out, _ = _run(capsys)
    assert "join request" not in out
    server.requests = [_request("team", "bob@example.com")]
    calls = len(server.request_calls)
    code, out, err = _run(capsys, "--json")
    assert (code, err) == (0, "") and "join request" not in out
    assert len(server.request_calls) == calls


def test_a_refused_read_of_the_join_requests_prints_the_worklist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal of the requests' read fails the command, hides the worklist or
    is printed as no request waiting."""
    refusal = (503, {"code": "BACKEND_UNAVAILABLE", "message": "grants could not be read"})
    _wired(monkeypatch, tmp_path, _Server(requests_refusal=refusal))
    code, out, err = _run(capsys)
    assert code == 0 and out.startswith("conflict: 12 waiting") and "join request" not in out
    assert err.splitlines()[-1] == (
        "loom worklist: the join requests that wait for you could not be read "
        "([BACKEND_UNAVAILABLE] grants could not be read)"
    )


def test_a_kind_the_server_does_not_know_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server())
    code, out, err = _run(capsys, "--kind", "later_kind")
    assert code == 1
    assert err == "loom worklist: the server does not know the kind 'later_kind'\n"
    # The kinds the server does know are still printed.
    assert out.startswith("conflict: 12 waiting")


def test_a_refusal_exits_1_with_the_servers_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    refusal = (
        403,
        {"code": "AUTH_INSUFFICIENT", "message": "the token is narrowed to one user"},
    )
    _wired(monkeypatch, tmp_path, _Server(refusal=refusal))
    code, out, err = _run(capsys)
    assert (code, out) == (1, "")
    assert err.startswith("loom worklist: ") and "narrowed to one user" in err


def test_each_kind_names_the_command_that_reads_or_settles_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a kind's header names no command, a command other than the one that
    reads its rows, a command for a kind nothing settles, or a session other than this
    run's."""
    kinds = (*KINDS, LATER, UNSETTLED)
    _wired(monkeypatch, tmp_path, _Server(kinds=kinds))
    code, out, err = _run(capsys, "-v")
    assert (code, err) == (0, "")
    headers = _headers(out)
    assert list(headers) == [k.kind for k in kinds]
    for k in KINDS:
        if k.kind in READS:
            words, more = READS[k.kind]
            assert headers[k.kind][2:] == [_read(words, k.kind, more)]
        elif k.kind in SETTLES:
            words, more = SETTLES[k.kind]
            assert headers[k.kind][2:] == [_settled_by(words, k.kind, more)]
        else:
            assert headers[k.kind][2:] == [_settle(k.settle_op)]
    assert headers["conflict"][2] == (
        "  settle one with `python -m loom call conflicts.resolve --namespace team --org acme`"
        " (add `--help` for its fields; this command's `--json` prints each row's ids)"
    )
    assert headers["review"][2] == (
        "  read one with `python -m loom stewardship show --kind KIND REF --namespace team"
        " --org acme` (REF: a row's first cell, listed with `--kind review`; KIND: its"
        " target's kind, memory or document; a memory also takes `--agent AGENT`, the agent"
        " in its brackets)"
    )
    # The duplicates are read in the pairs list, which holds what their settle takes.
    assert headers["duplicate"][2] == (
        "  read one with `python -m loom call memory.dedup_list --namespace team --org acme`"
        " (it lists each duplicate under its canonical, with the ids and the canonical key"
        " `memory.dedup_resolve` takes)"
    )
    # A possibly stale term is read by its name, and the line names the confirm command.
    assert headers["stale_term"][2] == (
        "  read one with `python -m loom ontology show REF --namespace team --org acme`"
        " (REF: a row's first cell, listed with `--kind stale_term`; it prints what changed"
        " and the `loom ontology confirm` command with the commit to pass as --seen; `loom"
        " ontology stale` with the same --namespace lists them all)"
    )
    assert not any("call namespace.confirm_ontology" in line for line in headers["stale_term"])
    assert headers["suite_draft"][2] == (
        "  read one with `python -m loom suites show REF --namespace team --org acme`"
        " (REF: a row's first cell, listed with `--kind suite_draft`)"
    )
    # An extractor's audit is read, not settled: `status` labels nothing, and the line
    # names the version as the row's reference spells it, never the bare settle call.
    assert headers["extractor_audit_due"][2] == (
        "  read one with `python -m loom call knowledge.links.audit action=status"
        " source=SOURCE extractor=ID version=V --namespace team --org acme` (SOURCE/ID@V: a"
        " row's first cell, listed with `--kind extractor_audit_due`; label its samples on"
        " Review queue → Link audits in the dashboard)"
    )
    # Twenty kinds have a command that reads one row, each a kind the server declares.
    assert len(READS) == 20
    assert set(cli_worklist.READ_COMMANDS) == set(READS) <= set(BY_NAME)
    # A settle command is the server CLI's, for a kind no command reads.
    assert set(cli_worklist.SETTLE_COMMANDS) == set(SETTLES) <= set(BY_NAME) - set(READS)
    # A read command still reads: not the server CLI's command, not an update, and no
    # `loom call` of an op that settles a kind but with the op's read action.
    settle_ops = {k.settle_op for k in KINDS if k.settle_op}
    for words, _ in cli_worklist.READ_COMMANDS.values():
        first, *rest = words.split()
        assert first != "knowledge" and "update" not in rest, words
        assert first != "call" or rest[0] not in settle_ops or "action=status" in rest, words
    # The drafts are read among their own producer's, not among every producer's candidates.
    for kind in (CURATOR_DRAFT_KIND, LIVE_OPERATION_DRAFT_KIND):
        drafts = cli_worklist.READ_COMMANDS[kind][0].split()
        assert drafts[drafts.index("--source-kind") + 1] == kind
    # A kind this build has no command for names `loom call` on the op the server gave,
    # and a kind with no settling op names nothing.
    assert headers["later_kind"][2:] == [_settle("later.settle")]
    assert len(headers["unsettled_kind"]) == 2

    # A command is printed as this one was run: the same program, the same session.
    _, out, _ = _run(capsys, "-v", prog="loom")
    assert all(command.startswith("loom ") for command in _commands(out))
    _, out, _ = _run(capsys, "-v", "--server", "http://example.invalid")
    assert len(_commands(out)) == len(KINDS) + 1
    for command in _commands(out):
        assert command.endswith(" --org acme --server http://example.invalid")
    given = argparse.Namespace(profile="my profile", server="http://example.invalid", org="acme")
    words = ["reports", "show", "REF", "--namespace", "{ns}"]
    session = cli_output.session_words(given)
    assert cli_worklist._command_line(["loom"], "my team", session, words) == (
        "loom reports show REF --namespace 'my team'"
        " --org acme --server http://example.invalid --profile 'my profile'"
    )


# The kinds no dedicated command reads or settles: the header names `loom call` on the op
# that settles one of their rows.
SETTLED_BY_CALL = frozenset(
    {
        "conflict",
        "user_contradicted",
        "evidence_changed",
        "upstream_changed",
        "stale_section",
        "stale_verification",
        "document_draft",
        "question",
        "labelled_output",
    }
)


def test_every_server_kind_has_a_reader_or_settles_by_call() -> None:
    """Fails when the server declares a kind that no command reads or settles and that is
    not listed as settled by `loom call`, when a kind is listed both ways, or when a kind
    listed as settled by a call has no op to call."""
    readers = set(cli_worklist.READ_COMMANDS) | set(cli_worklist.SETTLE_COMMANDS)
    assert set(BY_NAME) <= readers | SETTLED_BY_CALL
    assert not SETTLED_BY_CALL & readers
    assert SETTLED_BY_CALL <= set(BY_NAME)
    assert all(BY_NAME[kind].settle_op for kind in SETTLED_BY_CALL)


def test_link_suggestion_names_the_read_with_its_hash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the suggestions' header names no read that holds the hash an accept
    takes, or sends the reader to the settling op, whose accept no worklist row can fill."""
    _wired(monkeypatch, tmp_path, _Server(kinds=KINDS))
    code, out, err = _run(capsys, "-v")
    assert (code, err) == (0, "")
    (_, _, read) = _headers(out)["link_suggestion"]
    assert read.startswith(
        "  read one with `python -m loom call memory.suggestions limit:=100 --namespace team"
        " --org acme` ("
    )
    assert "content_sha256" in read and "approved_sha256" in read
    assert "settle one" not in read


@pytest.mark.parametrize(
    ("paused", "line"),
    [
        (
            "cost_cap",
            "  Suggestions are paused: this namespace's spend over the last 24 hours, by"
            " suggestions or other work, has reached the limit for suggestions. They resume as"
            " that spend ages out; a namespace admin can raise daily_cost_cap_usd.",
        ),
        ("off", "  Suggestions are off here, for this namespace or for this deployment."),
        # A reason a later server answers.
        ("later_reason", "  Suggestions are paused."),
    ],
)
def test_paused_reason_prints_its_sentence(
    paused: str,
    line: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a paused kind does not say why under its command, says it in other
    words, or when another kind says it. A kind that is not paused says nothing more
    (`test_link_suggestion_names_the_read_with_its_hash`)."""
    _wired(monkeypatch, tmp_path, _Server(kinds=KINDS, paused=paused))
    code, out, err = _run(capsys, "-v")
    assert (code, err) == (0, "")
    headers = _headers(out)
    assert headers["link_suggestion"][3:] == [line]
    assert [k for k, lines in headers.items() if line in lines] == ["link_suggestion"]


def test_the_commands_it_prints_parse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a header names a command, a subcommand or a flag the parser of this
    build refuses: the SDK's for a command it prints as it was run, the server CLI's for
    a settle command of that CLI's own."""
    _wired(monkeypatch, tmp_path, _Server(kinds=KINDS))
    code, out, err = _run(capsys, "-v")
    assert (code, err) == (0, "")
    parser = cli.build_parser("loom")
    stand_ins = {"KIND": "memory", "N": "1", "SOURCE": "chat"}
    parsed = {}
    for kind, command in zip(_headers(out), _commands(out), strict=True):
        words = shlex.split(command)
        given = [stand_ins.get(w, w.replace("REF", "x")) for w in words]
        if kind in SETTLES:
            assert words[0] == "loom"
            args = _server_parser().parse_args(given[1:])
            assert (args.org, args.namespace, args.name) == ("acme", "team", "chat")
            # No attestation: the server CLI answers with the notice and the command that
            # confirms it, pinned to that notice's SHA-256.
            assert not args.members_notified and args.confirm_channel == ["x"]
            parsed[kind] = (args.cmd, args.subcommand, args.source_command)
            continue
        assert words[:3] == ["python", "-m", "loom"]
        # A refused command line raises SystemExit here.
        args = parser.parse_args(given[3:])
        assert args.org == "acme"
        parsed[kind] = (args.cmd, getattr(args, "action", None))
    named = {
        "definition_dispute": ("definitions", "disputes"),
        "misleading_memory": ("memory", None),
        "report": ("reports", "show"),
        "review": ("stewardship", "show"),
        "discussion_decision": ("review", "show"),
        "proposal": ("proposals", "show"),
        "learning": ("learnings", "show"),
        CURATOR_DRAFT_KIND: ("learnings", "show"),
        LIVE_OPERATION_DRAFT_KIND: ("learnings", "show"),
        "skill_draft": ("skill", "show"),
        "suite_draft": ("suites", "show"),
        "correction": ("corrections", "show"),
        "stale_term": ("ontology", "show"),
        "channel_pending_notice": ("knowledge", "source", "update"),
        "channel_proposed": ("knowledge", "source", "update"),
    }
    assert parsed == {k.kind: named.get(k.kind, ("call", None)) for k in KINDS}


def test_an_entry_starts_with_its_reference_and_names_who_acts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an entry's row leaves out what the kind's command takes, repeats it as
    a label, hides the agent of a memory target, or names the wrong account to act."""
    ana = {"steward": "ana@example.com", "responsible": "ana@example.com"}
    document = {"target_kind": "document", "target_key": "handbook/oncall.md"}
    correction = {"target_kind": "correction", "state": "partly_applied"}
    entries = [
        _entry("report", **document, ref="0d6f6c1e-rep-1", label="incorrect", **ana),
        _entry(
            "review",
            agent="support-bot",
            state="overdue",
            label="glossary/sla",
            steward="group:eng",
            responsible="bo@example.com",
        ),
        _entry(
            "definition_dispute",
            target_kind="definition",
            target_key="SLA",
            state="suspected",
            label="SLA, service level",
        ),
        _entry(
            CURATOR_DRAFT_KIND,
            target_key="curator/gap/3f9a",
            agent="loom-curator",
            ref="0b7c6a1e-cand-1",
            state="pending",
            label="curator/gap/3f9a",
        ),
        _entry(
            "skill_draft",
            target_kind="skill",
            target_key="deploy-runbook",
            ref="deploy-runbook",
            revision=3,
            state="draft",
            label="deploy-runbook",
            waiting_since="2027-01-13T12:00:00",
        ),
        _entry(
            "suite_draft",
            target_kind="suite",
            target_key="billing",
            ref="billing",
            state="pending",
            label="3 draft cases",
            waiting_since="2027-01-13T12:00:00",
        ),
        _entry(
            "correction",
            **correction,
            target_key="cor-1",
            ref="cor-1",
            label="2 of 5 plan items applied",
        ),
        _entry("correction", **correction, target_key="cor-2", ref="cor-2"),
    ]
    rows = {
        "report": [
            "  0d6f6c1e-rep-1  incorrect  open  document handbook/oncall.md  waiting 3d"
            "  steward ana@example.com"
        ],
        "review": [
            "  glossary/sla  overdue  memory glossary/sla (agent support-bot)  waiting 3d"
            "  steward group:eng, falls to bo@example.com"
        ],
        "definition_dispute": ["  SLA  SLA, service level  suspected  definition SLA  waiting 3d"],
        CURATOR_DRAFT_KIND: [
            "  0b7c6a1e-cand-1  pending  memory curator/gap/3f9a (agent loom-curator)  waiting 3d"
        ],
        "skill_draft": ["  deploy-runbook  draft  skill deploy-runbook revision 3  waiting 2d"],
        # A suite's entry names no steward: stewardship addresses no suite.
        "suite_draft": ["  billing  3 draft cases  pending  suite billing  waiting 2d"],
        "correction": [
            "  cor-1  2 of 5 plan items applied  partly_applied  correction cor-1  waiting 3d",
            "  cor-2  partly_applied  correction cor-2  waiting 3d",
        ],
    }
    server = _wired(monkeypatch, tmp_path, _Server(entries=entries))
    for kind, expected in rows.items():
        code, out, err = _run(capsys, "--kind", kind)
        assert (code, err) == (0, "")
        assert _listed(out, kind) == expected

    server.entries = [
        _entry(
            "review",
            **document,
            steward="ana@example.com",
            steward_problem="steward_revoked",
            responsible="",
        ),
        _entry(
            "review",
            **document,
            steward="",
            steward_problem="unassigned",
            responsible="bo@example.com",
        ),
        _entry("review", **document, steward=None, responsible=None, steward_problem=None),
        _entry("review", **document),
        _entry("review", target_kind="document", target_key=""),
        _entry("review", **document, ref="mark\n1"),
    ]
    _, out, _ = _run(capsys, "--kind", "review")
    start = "  handbook/oncall.md  open  document handbook/oncall.md  waiting 3d"
    assert _listed(out, "review") == [
        f"{start}  steward ana@example.com, steward_revoked, nobody can act",
        f"{start}  steward nobody, unassigned, falls to bo@example.com",
        # The stewards could not be read.
        f"{start}  steward unknown",
        # Nobody is named and nothing is wrong: no cell.
        start,
        "  -  open  document -  waiting 3d",
        # A line break in a reference is shown escaped.
        "  mark\\n1  open  document handbook/oncall.md  waiting 3d",
    ]


def test_a_memory_row_prints_its_verifier_its_runs_and_its_steward(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a memory row leaves out who verified it, the runs its key was served
    to with their grades, or who acts on it, and when it prints its id or its version."""
    counted = {"runs_examined": 3, "runs_readable": 3, "grades": GRADES, "runs_sampled": False}
    none = {"runs": 0, "runs_examined": 0, "runs_readable": 0, "runs_sampled": False}
    items = [
        _item(
            "deploy/window",
            verified_by="human:ana",
            verified_at="2027-01-03T12:00:00",
            runs=3,
            **counted,
            steward="ana@example.com",
            steward_problem="steward_no_grant",
            responsible="bo@example.com",
        ),
        _item("oncall/rota", verified_by="human:ana", **none, grades=dict.fromkeys(GRADES, 0)),
        _item(
            "release/freeze",
            runs=75,
            runs_examined=50,
            runs_readable=40,
            grades={"pass": 30, "fail": 4, "ungraded": 6},
            runs_sampled=True,
        ),
    ]
    server = _Server(
        items=items,
        runs_evidence="recorded",
        graded_covers=GRADED_COVERS,
        fallback_steward="bo@example.com",
    )
    _wired(monkeypatch, tmp_path, server)
    code, out, err = _run(capsys, "--kind", "conflict")
    assert (code, err) == (0, "")
    assert _listed(out, "conflict") == [
        f"{ROW}  verified by human:ana 12d ago"
        "  3 runs: 1 passed, 1 failed, 1 ungraded of 3 stored here"
        "  steward ana@example.com, steward_no_grant, falls to bo@example.com",
        # A verification with no time, and a key the server read no run of.
        "  oncall/rota  by sre-agent  served 9 times to 2 agents  written 3d ago"
        "  verified by human:ana  no run",
        # The grades cover the newest runs of a key served to more than were examined.
        "  release/freeze  by sre-agent  served 9 times to 2 agents  written 3d ago"
        "  75 runs: 30 passed, 4 failed, 6 ungraded of 40 stored here (newest 50 examined)",
        f"  grades: {GRADED_COVERS}",
        "  fallback steward: bo@example.com",
    ]
    assert MEMORY_ID not in out and "424242" not in out

    # What a grade covers is said only under a row that prints one.
    server.items, server.answered["fallback_problem"] = items[1:2], "steward_revoked"
    _, out, _ = _run(capsys, "--kind", "conflict")
    assert _listed(out, "conflict")[1:] == ["  fallback steward: bo@example.com (steward_revoked)"]

    # An entry starts with the id its settling op takes, here a memory's.
    contradicted = "00000000-0000-0000-0000-00000000000c"
    server.entries = [_entry("user_contradicted", agent="sre-agent", ref=contradicted)]
    _, out, _ = _run(capsys, "--kind", "user_contradicted")
    assert _listed(out, "user_contradicted")[0].startswith(f"  {contradicted}  open  memory ")


def test_runs_that_were_not_read_are_said_once_and_never_as_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a run number the server did not read is printed, when the reason is
    not said or said on every row, and when an answer that omits the fields gains a
    line."""
    whole = {
        "runs_evidence": "recorded",
        "graded_covers": GRADED_COVERS,
        "fallback_steward": "bo@example.com",
    }
    read = {"runs": 3, "runs_examined": 3, "runs_readable": 3, "grades": GRADES}
    # The fake sends the numbers a server that read no run never sends.
    items = [_item("deploy/window", **read), _item("oncall/rota", runs=0)]
    other = "  oncall/rota  by sre-agent  served 9 times to 2 agents  written 3d ago"
    server = _Server(items=items, **{**whole, "runs_evidence": "not_recorded"})
    _wired(monkeypatch, tmp_path, server)
    code, out, err = _run(capsys, "--kind", "conflict")
    assert (code, err) == (0, "")
    assert _listed(out, "conflict") == [
        "  runs are not recorded: this deployment keeps no read receipts",
        ROW,
        other,
        "  fallback steward: bo@example.com",
    ]

    server.answered["runs_evidence"], server.served_recorded = "unavailable", False
    _, out, _ = _run(capsys, "--kind", "conflict")
    assert _listed(out, "conflict") == [
        "  no served read is recorded in the last 30 days; the order is by last write",
        "  the runs could not be read",
        "  deploy/window  by sre-agent  written 3d ago",
        "  oncall/rota  by sre-agent  written 3d ago",
        "  fallback steward: bo@example.com",
    ]

    # An answer that omits the fields prints the row with nothing after its age.
    server.answered, server.served_recorded = dict(whole), True
    server.items = [_item("deploy/window", **read, steward="ana@example.com")]
    server.dropped = ("runs_evidence", "steward", "fallback_steward", "graded_covers")
    _, out, _ = _run(capsys, "--kind", "conflict")
    assert _listed(out, "conflict") == [ROW]

    # The fallback steward acts on memories and documents: a skill's draft names none.
    server.dropped = ()
    server.entries = [
        _entry("skill_draft", target_kind="skill", target_key="deploy-runbook", revision=3)
    ]
    _, out, _ = _run(capsys, "--kind", "skill_draft")
    assert _listed(out, "skill_draft") == [
        "  deploy-runbook  open  skill deploy-runbook revision 3  waiting 3d"
    ]


def test_window_days_and_limit_are_sent_as_given(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    code, _, err = _run(capsys, "--kind", "conflict", "--window-days", "7", "--limit", "100")
    assert (code, err) == (0, "")
    # Without the flags neither field is sent: the defaults are the operation's.
    code, _, err = _run(capsys, "--kind", "conflict")
    assert (code, err) == (0, "")
    scope = {"org": "acme", "namespace": "team", "kinds": ["conflict"]}
    assert server.calls == [{**scope, "limit": 100, "window_days": 7}, scope]


@pytest.mark.parametrize(
    ("flag", "value", "bounds"),
    [
        ("--limit", "0", "1 to 100"),
        ("--limit", "101", "1 to 100"),
        ("--window-days", "0", "1 to 90"),
        ("--window-days", "91", "1 to 90"),
        ("--window-days", "x", "1 to 90"),
    ],
)
def test_a_limit_or_a_window_outside_the_operations_bounds_is_refused(
    flag: str,
    value: str,
    bounds: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    with pytest.raises(SystemExit) as stop:
        _run(capsys, flag, value)
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert f"worklist: error: argument {flag}: takes a whole number from {bounds}" in err
    assert server.calls == []
    # The bounds are the operation's: the highest value the command takes is served, and
    # the next one is refused by the server too.
    scope = {"org": "acme", "namespace": "team"}
    NamespaceWorklistInput(**scope, limit=100, window_days=90)
    for beyond in ({"limit": 101}, {"window_days": 91}, {"limit": 0}, {"window_days": 0}):
        with pytest.raises(ValidationError):
            NamespaceWorklistInput(**scope, **beyond)


def test_notes_are_printed_on_standard_error_after_the_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a partial answer or a field the server did not apply is told only by
    `--json`, changes standard output, or changes the exit code."""
    degraded = [
        "namespace.worklist: kind_unavailable (report)",
        "namespace.worklist: runs_unavailable",
    ]
    notes = ["not applied by the server: window_days", *(f"degraded: {d}" for d in degraded)]
    server = _wired(monkeypatch, tmp_path, _Server(items=[_item("deploy/window")]))
    _, whole, _ = _run(capsys, "--kind", "conflict")
    server.extra = {"degraded": degraded, "ignored_args": ["window_days"]}
    code, out, err = _run(capsys, "--kind", "conflict")
    assert (code, out) == (0, whole)
    assert err.split("\n") == [*notes, ""]
    # With `--json` the answer holds them and nothing else says them.
    code, out, err = _run(capsys, "--kind", "conflict", "--json")
    assert (code, err) == (0, "")
    assert json.loads(out)["degraded"] == degraded
    # They come before the line that says why the exit code is 1.
    code, _, err = _run(capsys, "--kind", "later_kind")
    assert code == 1
    unknown = "loom worklist: the server does not know the kind 'later_kind'"
    assert err.split("\n") == [*notes, unknown, ""]


def test_the_help_names_the_window_the_limit_and_the_placeholders(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.main(["worklist", "--help"])
    assert stop.value.code == 0
    out = capsys.readouterr().out
    for said in ("--window-days", "1 to 90", "1 to 100", "REF", "loom call"):
        assert said in out


def _upstream_entry(
    key: str, upstream_key: str, change: str = "revised", **more: Any
) -> WorklistEntry:
    """An `upstream_changed` entry: the row at `key` rests on `upstream_key`, with the
    call that keeps it resting there as the server builds it."""
    relation = more.pop("relation", "depends_on")
    successor = more.pop("successor", None)
    keep = KeepCallArguments(
        namespace="team",
        from_key=key,
        to_key=upstream_key,
        relation=relation,
        successor_key=successor.key if successor else None,
    )
    return WorklistEntry(
        kind="upstream_changed",
        target_kind="memory",
        target_key=key,
        agent=more.pop("agent", "sre-agent"),
        ref=MEMORY_ID,
        revision=None,
        state=change,
        label=key,
        waiting_since=AT,
        user_id=more.pop("user_id", "-"),
        session_id=more.pop("session_id", "-"),
        upstream=UpstreamChange(
            key=upstream_key,
            memory_id="up-1",
            agent="docs",
            user_id="-",
            session_id="-",
            relation=relation,
            change=change,
            changed_at=AT,
            changed_by=None if change in ("retired", "expired") else "human:ana",
            successor=successor,
            since=AT,
            also_settles_other_writers=more.pop("others", 0),
            keep_call=KeepCall(arguments=keep),
        ),
        upstream_changed_rows=1,
        upstream_dependents_flagged=more.pop("flagged"),
    )


UPSTREAM_ENTRIES = [
    _upstream_entry("decisions/db", "runbooks/deploy", flagged=2),
    _upstream_entry("decisions/cache", "runbooks/deploy", flagged=2, user_id="ada", others=1),
    _upstream_entry(
        "ops/{ns}\t$env",
        "policy/old",
        "retired",
        relation="derived_from",
        flagged=2,
        successor=SuccessorRef(
            key="policy/new", memory_id="up-2", agent="docs", user_id="-", session_id="-"
        ),
    ),
    _upstream_entry("@inbox/triage", "policy/old", "retired", flagged=2),
]


def test_upstream_changes_print_under_their_upstream_with_the_commands_that_settle_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(
        monkeypatch, tmp_path, _Server(entries=UPSTREAM_ENTRIES, capped="upstream_changed")
    )
    code, out, err = _run(
        capsys, "--kind", "upstream_changed", "--server", "http://example.invalid"
    )
    assert (code, err) == (0, "")
    assert server.calls == [{"org": "acme", "namespace": "team", "kinds": ["upstream_changed"]}]
    lines = out.split("\n")
    session = "--org acme --server http://example.invalid"
    # The header names the changed upstreams, a floor when the walk was capped, and the
    # op that settles a row by writing its link again.
    first = lines.index(
        "upstream_changed: at least 4 waiting on at least 2 changed upstreams,"
        " settled by writer (memory.link)"
    )
    assert lines[first + 1 : first + 3] == [
        f"  {BY_NAME['upstream_changed'].reason}",
        f"  settle one with `python -m loom call memory.link --namespace team {session}`"
        f" {SETTLE_HINT}",
    ]

    def link(*fields: str) -> str:
        return f"python -m loom call memory.link --namespace team {session} {' '.join(fields)}"

    # A key that holds a control character is sent as JSON, which `loom call` decodes.
    ops, inbox = "'from_key:=\"ops/{ns}\\t$env\"'", "'from_key:=\"@inbox/triage\"'"
    keep, old = "reaffirm:=true", "to_key=policy/old"
    assert lines[-14:] == [
        "upstream_changed: 2 of at least 2 changed upstreams",
        # The walk was capped, so each upstream's count is a floor too.
        "  runbooks/deploy revised 2027-01-12 by human:ana: at least 2 memories rest on it",
        "    decisions/db  depends_on  by sre-agent",
        "      settle: "
        + link("from_key=decisions/db", "to_key=runbooks/deploy", "relation=depends_on", keep),
        "    decisions/cache  depends_on  by sre-agent, user ada"
        "  (+1 rows of other writers at this key)",
        "      settle: "
        + link("from_key=decisions/cache", "to_key=runbooks/deploy", "relation=depends_on", keep),
        # A retired upstream names no writer, and names what replaced it, where its
        # settle moves the link.
        "  policy/old retired 2027-01-12: at least 2 memories rest on it; replaced by policy/new",
        "    ops/{ns}\\t$env  derived_from  by sre-agent",
        "      settle: "
        + link(ops, old, "relation=derived_from", keep, "successor_key=policy/new"),
        "      remove: " + link(ops, old, "relation=derived_from", "tombstone:=true"),
        "    @inbox/triage  depends_on  by sre-agent",
        # A key that starts with `@` is sent as JSON, which `loom call` reads as no file.
        "      settle: " + link(inbox, old, "relation=depends_on", keep),
        "      remove: " + link(inbox, old, "relation=depends_on", "tombstone:=true"),
        "",
    ]
    # Each command, as a shell splits it and this build parses it, sends the row's link
    # to its namespace with this run's session, each key as it is.
    parser = cli.build_parser("loom")
    sent = []
    for line in lines:
        if line.startswith(("      settle: ", "      remove: ")):
            words = shlex.split(line.split(": ", 1)[1])
            assert words[:3] == ["python", "-m", "loom"]
            args, extra = parser.parse_known_args(words[3:])
            cli._take_tokens(parser, args, extra)
            assert (args.target, args.namespace) == ("memory.link", "team")
            assert (args.org, args.server) == ("acme", "http://example.invalid")
            sent.append(args.body)
    kept = [e.upstream.keep_call.arguments.model_dump(exclude_none=True) for e in UPSTREAM_ENTRIES]
    for call in kept:
        del call["namespace"]
    removed = {"to_key": "policy/old", "tombstone": True}
    assert sent == [
        *kept[:3],
        {"from_key": "ops/{ns}\t$env", **removed, "relation": "derived_from"},
        kept[3],
        {"from_key": "@inbox/triage", **removed, "relation": "depends_on"},
    ]


def test_a_memory_that_names_a_replaced_decision_prints_its_key_and_the_mark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a row leaves out the note's reference, its writer or what it names, or the
    header counts the memories a decision is behind as decisions."""
    said = "names `REDIS_URL`; a decision about Redis was replaced on 12 January (team/store)"
    entries = [
        WorklistEntry(
            kind="names_replaced",
            target_kind="memory",
            target_key=key,
            agent="sre-agent",
            ref=MEMORY_ID,
            revision=None,
            state="replaced",
            label=key,
            waiting_since=AT,
            user_id="ada",
            session_id="-",
            replaced=NamesReplaced(
                name="REDIS_URL",
                about="Redis",
                change="replaced",
                changed_at=AT,
                namespace="team",
                memory_key="store",
                memory_id="up-1",
                agent="docs",
                user_id="-",
                session_id="-",
                text=said,
            ),
        )
        for key in ("setup/tests", "setup/ci")
    ]
    _wired(monkeypatch, tmp_path, _Server(entries=entries, kinds=KINDS))
    code, out, err = _run(capsys, "--kind", "names_replaced")
    assert (code, err) == (0, "")
    rows = [line for line in out.split("\n") if MEMORY_ID in line]
    assert rows == [
        f"  {MEMORY_ID}  {key} [sre-agent, user ada]  {said}" for key in ("setup/tests", "setup/ci")
    ]
    assert "names_replaced: 2 waiting on 1 decision" in out


def test_a_keep_call_prints_each_value_as_the_token_that_sends_it() -> None:
    """Fails when a number or `false` of a keep call prints as `name=text`, which sends
    the text, or a text that starts with `@` does, which `loom call` reads as a file: the
    settle command, run as printed, would send other arguments than the call holds."""
    keep = {
        "namespace": "team",
        "from_key": "@inbox/triage",
        "to_key": "runbooks/deploy",
        "relation": "depends_on",
        "reaffirm": True,
        # Fields of `memory.link` a keep call may hold, which the server leaves out of one.
        "weight": 2,
        "tombstone": False,
    }
    entry = {
        "target_key": "@inbox/triage",
        "agent": "sre-agent",
        "upstream": {
            "key": "runbooks/deploy",
            "relation": "depends_on",
            "change": "revised",
            "keep_call": {"arguments": keep},
        },
    }
    session = ["--org", "acme"]
    [_, settle] = cli_worklist._member_lines(entry, ["loom"], "team", session)
    printed = settle.removeprefix("      settle: ")
    assert "'from_key:=\"@inbox/triage\"'" in printed
    assert " weight:=2 " in printed and printed.endswith(" tombstone:=false")
    parser = cli.build_parser("loom")
    args, extra = parser.parse_known_args(shlex.split(printed)[1:])
    cli._take_tokens(parser, args, extra)
    assert (args.target, args.namespace, args.org) == ("memory.link", "team", "acme")
    assert args.body == {k: v for k, v in keep.items() if k != "namespace"}


def test_session_copies_at_one_key_print_as_different_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [
        _upstream_entry(
            "decisions/db", "runbooks/deploy", flagged=2, user_id="ada", session_id="s1"
        ),
        _upstream_entry(
            "decisions/db", "runbooks/deploy", flagged=2, user_id="ada", session_id="s2"
        ),
    ]
    _wired(monkeypatch, tmp_path, _Server(entries=entries))
    code, out, err = _run(
        capsys, "--kind", "upstream_changed", "--server", "http://example.invalid"
    )
    assert (code, err) == (0, "")
    rows = [line for line in out.split("\n") if line.startswith("    decisions/db")]
    assert rows == [
        # The writer reads as every other memory row's: agent, user, session.
        "    decisions/db  depends_on  by sre-agent, user ada, session s1",
        "    decisions/db  depends_on  by sre-agent, user ada, session s2",
    ]


def test_an_upstream_set_aside_prints_as_words_with_its_keep_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A change kind a newer server sends, which this build's models do not list.
    entry = _upstream_entry("decisions/ledger", "hyp/ledger-latency", flagged=1)
    upstream = entry.upstream.model_copy(update={"change": "set_aside"})
    entry = entry.model_copy(update={"state": "set_aside", "upstream": upstream})
    _wired(monkeypatch, tmp_path, _Server(entries=[entry]))
    code, out, err = _run(
        capsys, "--kind", "upstream_changed", "--server", "http://example.invalid"
    )
    assert (code, err) == (0, "")
    link = "python -m loom call memory.link --namespace team --org acme --server http://example.invalid"
    # The upstream is still there, so the memory only keeps resting on it: no remove line.
    assert out.split("\n")[-5:] == [
        "upstream_changed: 1 of 1 changed upstream",
        "  hyp/ledger-latency set aside 2027-01-12 by human:ana: 1 memory rests on it",
        "    decisions/ledger  depends_on  by sre-agent",
        f"      settle: {link} from_key=decisions/ledger to_key=hyp/ledger-latency"
        " relation=depends_on reaffirm:=true",
        "",
    ]


def test_a_reinstated_upstream_prints_a_restore_beside_its_settle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [
        _upstream_entry("decisions/ledger", "hyp/ledger-latency", "reinstated", flagged=2),
        _upstream_entry(
            "decisions/cache", "hyp/ledger-latency", "reinstated", flagged=2, user_id="ada"
        ),
    ]
    _wired(monkeypatch, tmp_path, _Server(entries=entries))
    code, out, err = _run(
        capsys, "--kind", "upstream_changed", "--server", "http://example.invalid"
    )
    assert (code, err) == (0, "")
    session = "--org acme --server http://example.invalid"
    link = f"python -m loom call memory.link --namespace team {session}"
    aside = f"python -m loom call memory.set_aside --namespace team {session}"
    keep = "to_key=hyp/ledger-latency relation=depends_on reaffirm:=true"
    # The settle keeps each memory set aside; the restore brings it back.
    assert out.split("\n")[-9:] == [
        "upstream_changed: 1 of 1 changed upstream",
        "  hyp/ledger-latency reinstated 2027-01-12 by human:ana: 2 memories rest on it",
        "    decisions/ledger  depends_on  by sre-agent",
        f"      settle: {link} from_key=decisions/ledger {keep}",
        f"      restore: {aside} memory_key=decisions/ledger restore:=true",
        "    decisions/cache  depends_on  by sre-agent, user ada",
        f"      settle: {link} from_key=decisions/cache {keep}",
        # A user's row is restored by a call that acts as that user.
        f"      restore: {aside} memory_key=decisions/cache user_id=ada restore:=true",
        "",
    ]
    parser = cli.build_parser("loom")
    sent = []
    for line in out.split("\n"):
        if line.startswith("      restore: "):
            args, extra = parser.parse_known_args(shlex.split(line.split(": ", 1)[1])[3:])
            cli._take_tokens(parser, args, extra)
            assert (args.target, args.namespace) == ("memory.set_aside", "team")
            sent.append(args.body)
    assert sent == [
        {"memory_key": "decisions/ledger", "restore": True},
        {"memory_key": "decisions/cache", "user_id": "ada", "restore": True},
    ]


def test_an_upstream_key_lists_its_kind_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(entries=UPSTREAM_ENTRIES[:2]))
    code, out, err = _run(capsys, "--upstream", "runbooks/deploy", "--limit", "5")
    assert (code, err) == (0, "")
    assert server.calls == [
        {
            "org": "acme",
            "namespace": "team",
            "kinds": ["upstream_changed"],
            "upstream_key": "runbooks/deploy",
            "limit": 5,
        }
    ]
    # The settle lines are as the test above prints them.
    assert [line for line in out.split("\n") if "settle: " not in line][-5:] == [
        "upstream_changed: 1 of 1 changed upstream",
        "  runbooks/deploy revised 2027-01-12 by human:ana: 2 memories rest on it",
        "    decisions/db  depends_on  by sre-agent",
        "    decisions/cache  depends_on  by sre-agent, user ada"
        "  (+1 rows of other writers at this key)",
        "",
    ]


def test_entity_suggestions_print_their_open_count_in_how_many_kinds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    entries = [
        WorklistEntry(
            kind="entity_suggestion",
            target_kind="entity_kind",
            target_key=kind,
            agent="-",
            ref="",
            revision=None,
            state="open",
            label=kind,
            waiting_since=AT,
            open_count=n,
        )
        for kind, n in (("person", 4), ("service", 1))
    ]
    _wired(monkeypatch, tmp_path, _Server(entries=entries))
    code, out, err = _run(capsys, "--kind", "entity_suggestion")
    assert (code, err) == (0, "")
    lines = out.split("\n")
    assert "entity_suggestion: 5 open in 2 kinds, settled by admin (entity.decide)" in lines
    assert "  person  4 open  entity_kind person  waiting 3d" in lines
    assert "  service  1 open  entity_kind service  waiting 3d" in lines
