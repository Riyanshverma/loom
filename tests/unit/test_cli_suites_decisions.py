"""`loom suites decisions` (the Python SDK's command): `sample` draws, reads and closes a
namespace's decision sample, `label` claims, reads, labels and gives back its sampled
items, and `report` prints its figures against the gate.

These tests fail when a body holds a field nobody gave or lacks one the operation needs,
when a write runs without `--apply`, when a command needs a task id, when `--list` stops
before the last page or `--claim` before it took what it was asked or read every set
left, when `--claim` answers that none is left beside the sets it took or drops them
when a later call fails, when a submit sends a version other than the one the file or
`--if-version` names or revisions other than the file's, when the file `--out` writes is
not the label and the set's revisions read or is readable by others, when a refusal
hides its lines or its words, when a server a release behind is not named as such, when
a usage error sends a request, when a hidden op's hint names a command that does not
read, and when the help or a dry run states a default or a bound other than the
operation's.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from annotated_types import Ge, Le, MaxLen
from loom import cli, cli_suites_decisions
from loom.cli_apply import APPLY_HINT
from pydantic import BaseModel

from server.core.decision_origins import STRATUM_ORIGINS
from server.knowledge.api.models_decision_strata import (
    DecisionLabelInput,
    DecisionLabelOutput,
    DecisionSampleInput,
    DecisionSampleOutput,
    GoldDecisionIn,
    LabelItemOut,
    OriginFigures,
    SampleRuleIn,
    SourceFigures,
)
from server.knowledge.domain import decision_strata
from server.transport import mcp_op
from tests.unit.cli_commands import parsed
from tests.unit.test_cli_curator import _wired

SAMPLE, LABEL = cli_suites_decisions.SAMPLE_OP, cli_suites_decisions.LABEL_OP
SCOPE = {"org": "acme", "namespace": "team"}
# What the session stamps on every call.
SESSION = {"agent": "loom-cli", "user_id": "-", "session_id": "-", "run_id": "-"}
TASK = "5e1f0a2b3c4d5e6f708192a3b4c5d6e7"
ITEM, LINKED, DECISION = "0d9b1e2a7c4f8a6b3e5d1c9f2a7b4e60", "1a2b" * 8, "9f8e" * 8
DRAWN_AT = "2027-01-15T12:00:00Z"
RULE_TEXT = (
    "Per origin (meeting, chat), the first 100 mined decisions and the first 30 documents "
    "of every source that is not rolling and either mines decisions or is mirrored, with "
    "item time from 2026-10-17 to 2027-01-15, in the order of a hash of seed 4821 and each "
    "decision's key or document's address; each sampled document's set adds up to 3 "
    "documents linked to it."
)
PROGRESS = {
    "meeting": {"precision_drawn": 100, "precision_reviewed": 40, "documents_drawn": 30}
    | {"linked_drawn": 12, "claimed": 20, "labelled_twice": 8, "adjudicated": 1},
    "chat": {"precision_drawn": 64, "documents_drawn": 30, "short": 36, "left": 2},
}
# Labels hold references only: spans of the item's turns, people as spans, a date and
# pointers to the other items of the set.
LABEL_BODY = [
    {
        "ref": "d1",
        "support": [{"turn": 3, "start": 10, "end": 42}, {"turn": 4}],
        "maker": {"turn": 3},
        "owner": {"turn": 5, "start": 0, "end": 12},
        "due": "2027-02-01",
        "same_as": [{"item_id": LINKED, "span": {"turn": 2, "start": 5, "end": 30}}],
    }
]
OTHER_LABEL = [{"ref": "d1", "support": [{"turn": 3, "start": 0, "end": 42}]}]
# The revision each item of the set is pinned at, as `get` and `list` answer it: what a
# label read from both names.
REVISIONS = {ITEM: 3, LINKED: 5}


def _served(label: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A label as the operation serves it back, every default filled in."""
    return [GoldDecisionIn.model_validate(d).model_dump(mode="json") for d in label]


REFUSED_LINES = [
    "decisions[0].support[0]: turn 9 is past the item's 6 turns",
    "decisions[0].same_as[0]: item 1a2b is not in the set",
]


def _sample(**more: Any) -> dict[str, Any]:
    """The open task as `decision_sample` `get` answers it, before any report."""
    rule = {"origins": ["meeting", "chat"], "since": "2026-10-17T12:00:00Z"}
    rule |= {"until": DRAWN_AT, "seed": 4821}
    fields = {
        "task_id": TASK,
        "state": "open",
        "rule": rule,
        "rule_text": RULE_TEXT,
        "drawn_at": DRAWN_AT,
        "origins": PROGRESS,
        **more,
    }
    return DecisionSampleOutput(**fields).model_dump(mode="json")


NONE = DecisionSampleOutput(state="none").model_dump(mode="json")


def _figure(hits: int, n: int, low: float, high: float, state: str) -> dict[str, Any]:
    interval = {"ci_low": low, "ci_high": high}
    return {"hits": hits, "n": n, "value": hits / n, **interval, "state": state}


def _report() -> dict[str, Any]:
    """A report with chat below the gate and meeting measured on too few labels."""
    meeting = {
        "decision_precision": _figure(38, 40, 0.84, 0.99, "pass"),
        "decision_recall": _figure(4, 5, 0.38, 0.96, "too_few"),
        "maker_precision": {"state": "not_measured"},
    }
    chat = {"decision_precision": _figure(30, 40, 0.6, 0.86, "fail")}
    by_source = {"wiki": {"decision_precision": _figure(30, 40, 0.6, 0.86, "fail")}}
    return _sample(
        figures={"meeting": meeting, "chat": chat},
        by_source=by_source,
        below_gate=["chat"],
        reported_at="2027-01-20T09:30:00Z",
        public_default_origins=["meeting"],
    )


def _item(item_id: str = ITEM, **more: Any) -> dict[str, Any]:
    """A document of a meeting the caller holds, as `decision_label` answers it."""
    fields = {
        "item_id": item_id,
        "item_kind": "labelling",
        "origin": "meeting",
        "namespace": "team",
        "access": "namespace",
        "source_uri": "meetings/2027-01-10-planning",
        "revision": 3,
        "set_id": ITEM,
        "state": "claimed",
        "turns": 6,
        **more,
    }
    return LabelItemOut(**fields).model_dump(mode="json")


PRECISION_ITEM = _item(
    DECISION,
    item_kind="precision",
    origin="chat",
    access="per_item",
    source_uri="chat/eng/2027-01-09",
    set_id=DECISION,
    memory_id="6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11",
    memory_key="decisions/chat/cache-size",
    turns=0,
)


class _Server:
    """A deployment's two decision sample operations. Each body is read through the
    operation's input model and kept without the session's own identity, and each answer
    is its output model's. `sample` is what `get`, `draw` and `close` answer (a close
    closes it) and `report` what `report` answers; `task_state` is the label task's,
    `held` the items `list` answers a page of sets at a time by set id and `claim`
    answers, or one by one the (items, `next_cursor`) answers `claims` holds, `none_left`
    when one took nothing and names no set to read on from; `item` what
    `get` answers for one item, with the caller's label and version. A label or
    adjudication replaces them when it names that version and the revision `held` pins
    of each item it is read from, else is refused as the operation refuses it.
    `refusals` refuses one operation with its detail, an object or a bare text, and
    `claim_refusal` each claim once `claims` is spent."""

    def __init__(self) -> None:
        self.sample = _sample()
        self.report = _report()
        self.task_state = "open"
        self.held = [
            _item(),
            _item(LINKED, origin="chat", state="labelled", revision=REVISIONS[LINKED]),
            PRECISION_ITEM,
        ]
        self.claims: list[tuple[list[dict[str, Any]], str]] = []
        self.item = _item()
        self.version = 0
        self.label: list[Any] = []
        self.refusals: dict[str, tuple[int, object]] = {}
        self.claim_refusal: tuple[int, object] | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]

    def _sampled(self, body: dict[str, Any]) -> dict[str, Any]:
        asked = DecisionSampleInput.model_validate(body)
        if asked.action == "report":
            return self.report
        if asked.action == "close" and self.sample["state"] == "open":
            self.sample = {**self.sample, "state": "closed"}
        return self.sample

    def _page(self, asked: DecisionLabelInput) -> tuple[list[dict[str, Any]], str]:
        """A page of `list`: the items of the first `limit` sets past `cursor`, by set id."""
        held = [item for item in self.held if item["item_kind"] == asked.item_kind]
        after = sorted({item["set_id"] for item in held if item["set_id"] > asked.cursor})
        page = after[: asked.limit]
        more = page[-1] if len(after) > asked.limit else ""
        return [item for item in held if item["set_id"] in page], more

    def _refused(self, asked: DecisionLabelInput) -> tuple[int, dict[str, Any]] | None:
        """The operation's refusal of a label or adjudication, if any."""
        if asked.if_version != self.version:
            stale = {"reason": "stale", "label_version": self.version}
            message = "the label changed since you read it"
            return 409, {"code": "PRECONDITION_FAILED", "message": message, **stale}
        pinned = {item["item_id"]: item["revision"] for item in self.held}
        named = {asked.item_id, *(p.item_id for d in asked.decisions for p in d.same_as)}
        if unsent := sorted(named - set(asked.revisions)):
            lines = [f"revisions: no revision of item {item}" for item in unsent]
            message = "name the revision each item the label is read from was read at"
            refused = {"reason": "invalid_labels", "lines": lines}
            return 422, {"code": "VALIDATION_FAILED", "message": message, **refused}
        if moved := {i: pinned[i] for i in sorted(named) if asked.revisions[i] != pinned[i]}:
            message = "an item the label is read from is pinned at another revision"
            refused = {"reason": "item_changed", "revisions": moved}
            return 409, {"code": "PRECONDITION_FAILED", "message": message, **refused}
        return None

    def _labelled(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        asked = DecisionLabelInput.model_validate(body)
        if self.task_state == "none":
            return 200, DecisionLabelOutput(task_state="none").model_dump(mode="json")
        items: list[dict[str, Any]] = []
        more = ""
        if asked.action == "list":
            items, more = self._page(asked)
        elif asked.action == "claim" and self.claims:
            items, more = self.claims.pop(0)
        elif asked.action == "claim":
            items = [item for item in self.held if item["item_kind"] == asked.item_kind]
        elif asked.action in ("label", "adjudicate"):
            if refused := self._refused(asked):
                return refused
            self.version, self.label = self.version + 1, body["decisions"]
            self.item["state"] = "labelled"
        if asked.action in ("get", "label", "adjudicate"):
            items = [{**self.item, "label": self.label, "label_version": self.version}]
        none_left = asked.action == "claim" and not items and not more
        answer = DecisionLabelOutput(
            task_id=TASK, task_state="open", items=items, none_left=none_left, next_cursor=more
        )
        return 200, answer.model_dump(mode="json")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        assert set(SESSION) <= set(body), body
        self.calls.append((op, {k: v for k, v in body.items() if (k, v) not in SESSION.items()}))
        if op in self.refusals:
            status, detail = self.refusals[op]
            return httpx.Response(status, json={"detail": detail})
        if body.get("action") == "claim" and self.claim_refusal and not self.claims:
            status, detail = self.claim_refusal
            return httpx.Response(status, json={"detail": detail})
        if op == SAMPLE:
            return httpx.Response(200, json=self._sampled(body))
        assert op == LABEL, op
        status, answer = self._labelled(body)
        return httpx.Response(status, json={"detail": answer} if status != 200 else answer)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Server:
    """A deployment with an open task in `team`."""
    return _wired(monkeypatch, tmp_path, _Server())


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """Run `loom suites decisions <args> --namespace team --org acme`."""
    code = cli.main(["suites", "decisions", *args, "--namespace", "team", "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _written(tmp_path: Path, held: object, name: str = "label.json") -> str:
    path = tmp_path / name
    path.write_text(json.dumps(held), encoding="utf-8")
    return str(path)


def _piped(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    """Standard input that holds `data`, read once."""
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data), encoding="latin-1"))


# --- sample -------------------------------------------------------------------------------


def test_a_draw_without_apply_prints_the_rule_with_the_servers_defaults(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "sample")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        "would draw a decision sample in team by this rule:",
        "  origins    every origin (default)",
        "  decisions  100 per origin (default)",
        "  documents  30 per origin (default)",
        "  linked     each document's set adds up to 3 documents linked to it (default)",
        "  since      90 days before the end (default)",
        "  until      now (default)",
        "  sources    every source that is not rolling and mines decisions or is mirrored "
        "(default)",
        "  seed       a fresh one (default)",
        APPLY_HINT,
        "",
    ]
    code, out, err = _run(capsys, "sample", "--json")
    assert (code, json.loads(out), err) == (0, {"action": "draw"}, APPLY_HINT + "\n")
    assert server.calls == []


def test_a_draw_sends_every_option_it_was_given_and_only_those(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    options = ["--origins", "meeting,chat,meeting", "--precision", "50", "--documents", "20"]
    options += ["--since", "2026-11-01", "--until", "2027-01-01T08:00:00+01:00", "--no-linked"]
    options += ["--source", "wiki", "--source", "eng-chat", "--seed", "4821"]
    rule = {
        "origins": ["meeting", "chat"],
        "precision_per_origin": 50,
        "documents_per_origin": 20,
        # A date is its first instant, in UTC; a time keeps its zone.
        "since": "2026-11-01T00:00:00+00:00",
        "until": "2027-01-01T08:00:00+01:00",
        "sources": ["wiki", "eng-chat"],
        "seed": 4821,
        "linked": False,
    }
    code, out, _ = _run(capsys, "sample", *options, "--json")
    assert (code, json.loads(out)) == (0, {"action": "draw", "rule": rule})
    DecisionSampleInput.model_validate({**SCOPE, **json.loads(out)})
    code, out, _ = _run(capsys, "sample", *options)
    assert code == 0 and out.split("\n")[1:9] == [
        "  origins    meeting, chat",
        "  decisions  50 per origin",
        "  documents  20 per origin",
        "  linked     no: each document alone",
        "  since      2026-11-01T00:00:00+00:00",
        "  until      2027-01-01T08:00:00+01:00",
        "  sources    wiki, eng-chat",
        "  seed       4821",
    ]
    # The widest window the rule takes is a plan too.
    widest = ["--since", "2026-01-01", "--until", "2027-01-02"]
    code, out, _ = _run(capsys, "sample", *widest, "--json")
    assert (code, json.loads(out)["rule"]["until"]) == (0, "2027-01-02T00:00:00+00:00")
    assert server.calls == []
    code, out, err = _run(capsys, "sample", *options, "--apply")
    assert (code, err) == (0, "")
    assert server.calls == [(SAMPLE, {**SCOPE, "action": "draw", "rule": rule})]
    # The task's id, then the rule in the server's words and each origin's progress.
    assert out.split("\n")[:3] == [
        f"drew task {TASK} in team",
        f"task {TASK}  open  drawn 2027-01-15 12:00 UTC",
        f"  rule    {RULE_TEXT}",
    ]
    code, out, err = _run(capsys, "sample", "--apply", "--json")
    assert (code, json.loads(out), err) == (0, server.sample, "")
    assert server.calls[-1] == (SAMPLE, {**SCOPE, "action": "draw"})


def test_status_prints_the_state_the_rule_and_each_origins_progress(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "sample", "--status")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"task {TASK}  open  drawn 2027-01-15 12:00 UTC",
        f"  rule    {RULE_TEXT}",
        "  origin   decisions  reviewed  documents  linked  claimed  labelled twice  "
        "adjudicated  left  short",
        "  meeting  100        40        30         12      20       8               "
        "1            0     0",
        "  chat     64         0         30         0       0        0               "
        "0            2     36",
        "  report  none yet",
        "",
    ]
    # No task id is needed: '' names the latest task.
    assert server.calls == [(SAMPLE, {**SCOPE, "action": "get", "task_id": ""})]
    server.sample = _report()
    code, out, _ = _run(capsys, "sample", "--status", "--task", TASK)
    assert out.split("\n")[-2] == "  report  2027-01-20 09:30 UTC, below the gate: chat"
    assert server.calls[-1] == (SAMPLE, {**SCOPE, "action": "get", "task_id": TASK})
    code, out, err = _run(capsys, "sample", "--status", "--json")
    assert (code, json.loads(out), err) == (0, _report(), "")
    server.sample = NONE
    code, out, err = _run(capsys, "sample", "--status")
    assert (code, out, err) == (0, "No sample is open in team.\n", "")


def test_close_without_apply_names_the_task_and_closes_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "sample", "--close")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"would close task {TASK} of team, drawn 2027-01-15 12:00 UTC: no labeller claims or "
        "labels its items after it, and its rule, items and report stay",
        APPLY_HINT,
        "",
    ]
    # The dry run reads the task it names, and writes nothing.
    assert server.calls == [(SAMPLE, {**SCOPE, "action": "get", "task_id": ""})]
    code, out, err = _run(capsys, "sample", "--close", "--json")
    assert (code, json.loads(out), err) == (
        0,
        {"action": "close", "task_id": ""},
        APPLY_HINT + "\n",
    )
    assert server.ops() == [SAMPLE] and server.sample["state"] == "open"
    code, out, err = _run(capsys, "sample", "--close", "--apply")
    assert (code, out, err) == (0, f"closed task {TASK}: its rule, items and report stay\n", "")
    assert server.calls[-1] == (SAMPLE, {**SCOPE, "action": "close", "task_id": ""})
    code, out, _ = _run(capsys, "sample", "--close")
    assert out == f"task {TASK} is closed already; --apply would change nothing\n"
    code, out, _ = _run(capsys, "sample", "--close", "--apply", "--json", "--task", TASK)
    assert json.loads(out)["state"] == "closed"
    assert server.calls[-1] == (SAMPLE, {**SCOPE, "action": "close", "task_id": TASK})
    server.sample = NONE
    for apply in ([], ["--apply"]):
        code, out, _ = _run(capsys, "sample", "--close", *apply)
        assert (code, out) == (0, "No sample is open in team.\n")


# --- label --------------------------------------------------------------------------------


def test_list_prints_the_items_you_hold_of_the_open_task(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "label", "--list")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"task {TASK} (open): 2 documents to label",
        f"  {ITEM}  meeting  claimed   set {ITEM}",
        f"  {LINKED}  chat     labelled  set {ITEM}",
        "",
    ]
    # `--task` left out sends '': the namespace's open task.
    listed = {"action": "list", "task_id": "", "item_kind": "labelling", "limit": 50}
    assert server.calls == [(LABEL, {**SCOPE, **listed})]
    code, out, _ = _run(capsys, "label", "--list", "--precision")
    assert out.split("\n")[:2] == [
        f"task {TASK} (open): 1 mined decision to review",
        f"  {DECISION}  chat  claimed  set {DECISION}",
    ]
    assert server.calls[-1][1]["item_kind"] == "precision"
    code, out, err = _run(capsys, "label", "--list", "--json")
    assert (code, len(json.loads(out)["items"]), err) == (0, 2, "")
    server.held = []
    code, out, _ = _run(capsys, "label", "--list")
    assert out == f"You hold no document to label in task {TASK} (open).\n"


def test_list_reads_every_page_of_the_sets_you_hold(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_suites_decisions, "LIST_PAGE", 1)
    other = "7c3d" * 8
    server.held = [*server.held, _item(other, set_id=other)]
    code, out, err = _run(capsys, "label", "--list")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"task {TASK} (open): 3 documents to label",
        f"  {ITEM}  meeting  claimed   set {ITEM}",
        f"  {LINKED}  chat     labelled  set {ITEM}",
        f"  {other}  meeting  claimed   set {other}",
        "",
    ]
    # A page a call, each past the set the one before ended at.
    listed = {"action": "list", "task_id": "", "item_kind": "labelling", "limit": 1}
    assert server.calls == [
        (LABEL, {**SCOPE, **listed}),
        (LABEL, {**SCOPE, **listed, "cursor": ITEM}),
    ]
    code, out, _ = _run(capsys, "label", "--list", "--json")
    answer = json.loads(out)
    assert [item["item_id"] for item in answer["items"]] == [ITEM, LINKED, other]
    assert answer["next_cursor"] == ""


def test_list_with_no_open_task_says_so(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.task_state = "none"
    code, out, err = _run(capsys, "label", "--list")
    assert (code, out, err) == (0, "No sample is open in team.\n", "")


def test_claim_without_apply_claims_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "label", "--claim", "2")
    want = "would claim up to 2 sets of documents to label in the open task of team"
    assert (code, out, err) == (0, f"{want}\n{APPLY_HINT}\n", "")
    code, out, _ = _run(capsys, "label", "--claim", "1", "--precision", "--task", TASK)
    want = f"would claim up to 1 mined decision to review in task {TASK} of team"
    assert out == f"{want}\n{APPLY_HINT}\n"
    code, out, err = _run(capsys, "label", "--claim", "2", "--json")
    body = {"action": "claim", "task_id": "", "item_kind": "labelling", "count": 2}
    assert (code, json.loads(out), err) == (0, body, APPLY_HINT + "\n")
    assert server.calls == []
    code, out, err = _run(capsys, "label", "--claim", "2", "--apply")
    assert (code, err) == (0, "")
    assert server.calls == [(LABEL, {**SCOPE, **body})]
    assert out.split("\n")[0] == f"task {TASK} (open): 2 documents to label"
    code, out, _ = _run(capsys, "label", "--claim", "2", "--apply", "--json")
    assert [item["item_id"] for item in json.loads(out)["items"]] == [ITEM, LINKED]
    server.held = []
    code, out, _ = _run(capsys, "label", "--claim", "2", "--apply")
    assert (code, out) == (0, f"Nothing in task {TASK} is left that you may claim now.\n")


def test_a_claim_reads_on_until_it_took_n_sets_or_none_is_left(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    other = "7c3d" * 8
    # The first claim reads a run of sets it may not take, the second takes one set of two
    # items and stops at another, and the third takes the last one.
    server.claims = [
        ([], "stop-1"),
        ([_item(), _item(LINKED, revision=5)], "stop-2"),
        ([_item(other, set_id=other)], "stop-3"),
    ]
    code, out, err = _run(capsys, "label", "--claim", "2", "--apply")
    assert (code, err) == (0, "")
    assert out.split("\n")[0] == f"task {TASK} (open): 3 documents to label"
    body = {"action": "claim", "task_id": "", "item_kind": "labelling"}
    assert server.calls == [
        (LABEL, {**SCOPE, **body, "count": 2}),
        (LABEL, {**SCOPE, **body, "count": 2, "cursor": "stop-1"}),
        (LABEL, {**SCOPE, **body, "count": 1, "cursor": "stop-2"}),
    ]
    # A claim that names no set to read on from read every set left.
    server.claims = [([_item()], "")]
    code, out, _ = _run(capsys, "label", "--claim", "3", "--apply", "--json")
    assert [item["item_id"] for item in json.loads(out)["items"]] == [ITEM]
    assert server.calls[-1] == (LABEL, {**SCOPE, **body, "count": 3})
    # The last claim took nothing and answers that none is left: the answer printed holds
    # the set an earlier claim took, so some was.
    server.claims = [([_item()], "stop-1"), ([], "")]
    code, out, _ = _run(capsys, "label", "--claim", "2", "--apply", "--json")
    answer = json.loads(out)
    assert ([item["item_id"] for item in answer["items"]], answer["none_left"]) == ([ITEM], False)
    server.claims = [([], "stop-1"), ([], "")]
    code, out, _ = _run(capsys, "label", "--claim", "2", "--apply", "--json")
    answer = json.loads(out)
    assert (answer["items"], answer["none_left"]) == ([], True)


def test_a_claim_that_fails_after_an_earlier_call_took_sets_prints_them_with_the_error(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a claim call that fails drops the sets earlier calls of the run took:
    their claims committed as each answered, so the labeller holds them."""
    closed = "the task was closed; nothing more is claimed in it"
    refused = {"code": "PRECONDITION_FAILED", "message": closed, "reason": "task_closed"}
    server.claims = [([_item()], "stop-1")]
    server.claim_refusal = (409, refused)
    code, out, err = _run(capsys, "label", "--claim", "2", "--apply")
    assert code == 1
    assert out.splitlines() == [
        f"task {TASK} (open): 1 document to label",
        f"  {ITEM}  meeting  claimed  set {ITEM}",
    ]
    assert err.splitlines() == [
        f"loom suites: [PRECONDITION_FAILED] {closed}",
        "  reason: task_closed",
        "  you hold the 1 document printed above, claimed before the failure; --list prints"
        " every item you hold",
    ]
    server.claims = [([], "stop-1"), ([_item(), _item(LINKED)], "stop-2")]
    code, out, err = _run(capsys, "label", "--claim", "2", "--apply", "--json")
    answer = json.loads(out)
    assert (code, answer["task_id"], answer["none_left"]) == (1, TASK, False)
    assert [item["item_id"] for item in answer["items"]] == [ITEM, LINKED]
    assert err.splitlines()[-1] == (
        "  you hold the 2 documents printed above, claimed before the failure; --list prints"
        " every item you hold"
    )
    # A run whose calls took nothing before the failure prints the error alone.
    server.claims = [([], "stop-1")]
    code, out, err = _run(capsys, "label", "--claim", "2", "--apply")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        f"loom suites: [PRECONDITION_FAILED] {closed}",
        "  reason: task_closed",
    ]


def test_item_prints_its_references_turns_and_your_label_with_its_version(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.version, server.label = 2, LABEL_BODY
    code, out, err = _run(capsys, "label", "--item", ITEM)
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"item {ITEM}  document to label  meeting  claimed",
        "  document          meetings/2027-01-10-planning at revision 3",
        f"  set               {ITEM}",
        "  turns             6",
        "  your label        version 2, 1 decision",
        "    d1",
        "      support  turn 3 [10, 42); turn 4",
        "      maker    turn 3",
        "      owner    turn 5 [0, 12)",
        "      due      2027-02-01",
        f"      same as  {LINKED} turn 2 [5, 30)",
        "",
    ]
    assert server.calls == [(LABEL, {**SCOPE, "action": "get", "task_id": "", "item_id": ITEM})]
    code, out, err = _run(capsys, "label", "--item", ITEM, "--json")
    assert (code, json.loads(out)["items"][0]["label_version"], err) == (0, 2, "")


def test_item_shows_both_labels_while_you_adjudicate_it(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.item = _item(state="needs_adjudication", other_labels=[LABEL_BODY, OTHER_LABEL])
    code, out, _ = _run(capsys, "label", "--item", ITEM)
    lines = out.split("\n")
    assert code == 0 and lines[4] == "  your adjudication none"
    assert lines[5:] == [
        "  label 1           1 decision",
        "    d1",
        "      support  turn 3 [10, 42); turn 4",
        "      maker    turn 3",
        "      owner    turn 5 [0, 12)",
        "      due      2027-02-01",
        f"      same as  {LINKED} turn 2 [5, 30)",
        "  label 2           1 decision",
        "    d1",
        "      support  turn 3 [0, 42)",
        "",
    ]


def test_item_of_a_mined_decision_names_the_decision_and_takes_no_label_file(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    server.item = PRECISION_ITEM
    code, out, _ = _run(capsys, "label", "--item", DECISION)
    assert (code, out.split("\n")) == (
        0,
        [
            f"item {DECISION}  mined decision to review  chat  claimed",
            "  document          chat/eng/2027-01-09 at revision 3 (read through its own "
            "access list)",
            "  decision          decisions/chat/cache-size (6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11)",
            f"  set               {DECISION}",
            "",
        ],
    )
    path = tmp_path / "label.json"
    code, out, err = _run(capsys, "label", "--item", DECISION, "--out", str(path))
    # Built on the program as run, as every printed command is.
    review = (
        "python -m loom review show 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace team "
        "--org acme"
    )
    assert (code, out) == (1, "") and not path.exists()
    assert err == (
        f"loom suites decisions label: a mined decision takes a review, not a label: {review}\n"
    )
    assert [sent["action"] for _, sent in server.calls] == ["get", "get"]


def test_out_writes_the_file_submit_takes_readable_by_its_owner_alone(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    server.version, server.label = 2, LABEL_BODY
    path = tmp_path / "label.json"
    code, out, err = _run(capsys, "label", "--item", ITEM, "--task", TASK, "--out", str(path))
    assert (code, err) == (0, "")
    # The label and its version, and the revision of each item of its set as read.
    held = {"if_version": 2, "revisions": REVISIONS, "decisions": _served(LABEL_BODY)}
    assert json.loads(path.read_text()) == held
    assert list(json.loads(path.read_text())) == ["if_version", "revisions", "decisions"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    read = {"task_id": TASK, "item_kind": "labelling"}
    assert server.calls == [
        (LABEL, {**SCOPE, "action": "get", "task_id": TASK, "item_id": ITEM}),
        (LABEL, {**SCOPE, **read, "action": "list", "limit": 50}),
    ]
    wrote, submit = out.splitlines()
    assert wrote == f"wrote version 2 of your label of {ITEM} (1 decision) to {path}"
    # The printed command submits that file on the same namespace, task and item.
    args = parsed(submit.removeprefix("submit it with: "))
    assert (args.namespace, args.org, args.task, args.item) == ("team", "acme", TASK, ITEM)
    assert (args.submit, args.adjudicate, args.dry_run) == (str(path), False, False)
    # The adjudicator's file is the adjudication, and its command sends it as one.
    server.item = _item(state="needs_adjudication", other_labels=[LABEL_BODY, OTHER_LABEL])
    server.version, server.label = 0, []
    code, out, _ = _run(capsys, "label", "--item", ITEM, "--out", str(path))
    assert json.loads(path.read_text()) == {
        "if_version": 0,
        "revisions": REVISIONS,
        "decisions": [],
    }
    wrote, submit = out.splitlines()
    assert wrote == f"wrote version 0 of your adjudication of {ITEM} (0 decisions) to {path}"
    args = parsed(submit.removeprefix("submit it with: "))
    assert (args.task, args.adjudicate) == ("", True)


def test_out_reads_the_sets_revisions_up_to_the_page_that_holds_it(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pages run by set id: the read stops at the page that reaches the item's set, and
    takes no revision of another set."""
    monkeypatch.setattr(cli_suites_decisions, "LIST_PAGE", 1)
    before, after = "0000" * 8, "ffff" * 8
    server.held = [_item(before, set_id=before), *server.held, _item(after, set_id=after)]
    path = tmp_path / "label.json"
    code, _, err = _run(capsys, "label", "--item", ITEM, "--out", str(path))
    assert (code, err) == (0, "")
    assert json.loads(path.read_text())["revisions"] == REVISIONS
    assert [sent.get("cursor") for _, sent in server.calls] == [None, None, before]


def test_submit_sends_the_files_version_and_a_resubmit_sends_the_saved_one(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = _written(tmp_path, {"if_version": 0, "revisions": REVISIONS, "decisions": LABEL_BODY})
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path)
    assert (code, err) == (0, "")
    assert out == f"would label {ITEM}: 1 decision, as the first label\n{APPLY_HINT}\n"
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--json")
    body = {"action": "label", "task_id": "", "item_id": ITEM, "decisions": LABEL_BODY}
    body |= {"revisions": REVISIONS, "if_version": 0}
    assert (code, json.loads(out), err) == (0, body, APPLY_HINT + "\n")
    assert server.calls == []
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"saved version 1 of your label of {ITEM}: labelled",
        f'Set "if_version" to 1 in {path} before its next change.',
    ]
    assert server.calls == [(LABEL, {**SCOPE, **body})]
    # The file still names version 0: sent again, it is stale, and the command reads the
    # saved label into another file, so the edits the server refused stay in this one.
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, out) == (1, "")
    said, read = err.removesuffix("\n").split(": ", 2)[1:]
    assert said == (
        "Your saved label changed since you read it. Read it into another file, move your "
        "edits to that file and submit it"
    )
    args = parsed(read)
    assert (args.namespace, args.org, args.task, args.item) == ("team", "acme", "", ITEM)
    assert args.out == str(tmp_path / "label.saved.json")
    # The version the first save answered is taken, from `--if-version` or the file.
    code, out, _ = _run(
        capsys, "label", "--item", ITEM, "--submit", path, "--if-version", "1", "--apply"
    )
    assert code == 0 and out.startswith(f"saved version 2 of your label of {ITEM}")
    assert server.calls[-1][1]["if_version"] == 1
    path = _written(tmp_path, {"if_version": 2, "revisions": {ITEM: 3}, "decisions": OTHER_LABEL})
    code, out, _ = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, server.label, server.version) == (0, OTHER_LABEL, 3)


def test_a_submit_read_before_an_item_was_pinned_again_reads_it_into_another_file(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The file's revision of an item its label is read from is not the one the item is
    pinned at now: the spans were read in other text, so the label is read again."""
    sent = {"if_version": 0, "revisions": {ITEM: 3, LINKED: 4}, "decisions": LABEL_BODY}
    path = _written(tmp_path, sent)
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, out, server.version) == (1, "", 0)
    said, read = err.removesuffix("\n").rsplit(": ", 1)
    assert said == (
        f"loom suites decisions label: Since you read your label, item {LINKED} is pinned at "
        "revision 5: check its spans against the text now pinned. Read it into another file, "
        "move your edits to that file and submit it"
    )
    assert parsed(read).out == str(tmp_path / "label.saved.json")
    # A file that names no revision of an item a pointer names is refused with its line.
    path = _written(tmp_path, {**sent, "revisions": {ITEM: 3}})
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, out) == (1, "")
    assert err.splitlines()[-1] == f"  revisions: no revision of item {LINKED}"


def test_adjudicate_sends_the_file_as_the_items_adjudication(
    server: _Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    held = json.dumps({"if_version": 0, "revisions": {ITEM: 3}, "decisions": OTHER_LABEL})
    held = held.encode()
    _piped(monkeypatch, held)
    code, out, _ = _run(capsys, "label", "--item", ITEM, "--submit", "-", "--adjudicate")
    would = f"would adjudicate {ITEM}: 1 decision, as the first adjudication"
    assert (code, out) == (0, f"{would}\n{APPLY_HINT}\n")
    _piped(monkeypatch, held)
    code, out, err = _run(
        capsys, "label", "--item", ITEM, "--submit", "-", "--adjudicate", "--apply"
    )
    # Standard input names no file to set the version in.
    assert (code, out, err) == (
        0,
        f"saved version 1 of your adjudication of {ITEM}: labelled\n",
        "",
    )
    sent = {"action": "adjudicate", "task_id": "", "item_id": ITEM, "decisions": OTHER_LABEL}
    sent |= {"revisions": {ITEM: 3}, "if_version": 0}
    assert server.calls == [(LABEL, {**SCOPE, **sent})]


def test_a_label_that_does_not_fit_its_item_prints_each_line_of_the_refusal(
    server: _Server, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    detail = {"code": "VALIDATION_FAILED", "message": "the label does not fit its item"}
    server.refusals[LABEL] = (422, {**detail, "reason": "invalid_labels", "lines": REFUSED_LINES})
    path = _written(tmp_path, {"if_version": 0, "revisions": REVISIONS, "decisions": LABEL_BODY})
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        "loom suites: [VALIDATION_FAILED] the label does not fit its item",
        "  reason: invalid_labels",
        *(f"  {line}" for line in REFUSED_LINES),
    ]
    # Any other refusal is the server's own words: a drifted item names no revision.
    changed = "the item's document changed after it was labelled"
    refused = {"code": "PRECONDITION_FAILED", "message": changed, "reason": "item_changed"}
    server.refusals[LABEL] = (409, refused)
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        f"loom suites: [PRECONDITION_FAILED] {changed}",
        "  reason: item_changed",
    ]
    # A pointer to a drifted item: each item the refusal names is printed under it.
    pointed = "an item a pointer names changed after it was labelled: point to another item"
    server.refusals[LABEL] = (409, {**refused, "message": pointed, "items": [LINKED]})
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        f"loom suites: [PRECONDITION_FAILED] {pointed}",
        "  reason: item_changed",
        f"  item {LINKED} changed after it was labelled",
    ]


def test_release_without_apply_names_the_set_and_releases_nothing(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.item = _item(LINKED)
    code, out, err = _run(capsys, "label", "--item", LINKED, "--release")
    assert (code, err) == (0, "")
    assert out.split("\n") == [
        f"would release set {ITEM}, which holds {LINKED}: every item of it, and your labels "
        "in it are void",
        APPLY_HINT,
        "",
    ]
    read = {"action": "get", "task_id": "", "item_id": LINKED}
    assert server.calls[-1] == (LABEL, {**SCOPE, **read})
    code, out, err = _run(capsys, "label", "--item", LINKED, "--release", "--json")
    body = {"action": "release", "task_id": "", "item_id": LINKED}
    assert (code, json.loads(out), err) == (0, body, APPLY_HINT + "\n")
    assert all(sent["action"] == "get" for _, sent in server.calls)
    code, out, err = _run(capsys, "label", "--item", LINKED, "--release", "--apply")
    assert (code, out, err) == (0, f"released the set that holds {LINKED}, every item of it\n", "")
    assert server.calls[-1] == (LABEL, {**SCOPE, **body})
    code, out, _ = _run(capsys, "label", "--item", LINKED, "--release", "--apply", "--json")
    assert json.loads(out)["task_state"] == "open"


# --- report -------------------------------------------------------------------------------


def test_report_prints_a_table_per_origin_and_the_gate_line(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "report")
    assert (code, err) == (0, "")
    head = "  figure                    counted   value  95% interval  state"
    assert out.split("\n") == [
        f"task {TASK}  open  reported 2027-01-20 09:30 UTC",
        "meeting",
        head,
        "  decision precision        38 of 40  0.95   0.84 to 0.99  pass",
        "  decision-maker precision  0 of 0    -      -             not_measured",
        "  owner precision           0 of 0    -      -             too_few",
        "  due precision             0 of 0    -      -             too_few",
        "  decision recall           4 of 5    0.80   0.38 to 0.96  too_few",
        "  owner recall              0 of 0    -      -             too_few",
        "  lineage precision         0 of 0    -      -             too_few",
        "  lineage recall            0 of 0    -      -             too_few",
        "chat",
        head,
        "  decision precision        30 of 40  0.75   0.60 to 0.86  fail",
        "  decision-maker precision  0 of 0    -      -             too_few",
        "  owner precision           0 of 0    -      -             too_few",
        "  due precision             0 of 0    -      -             too_few",
        "  decision recall           0 of 0    -      -             too_few",
        "  owner recall              0 of 0    -      -             too_few",
        "  lineage precision         0 of 0    -      -             too_few",
        "  lineage recall            0 of 0    -      -             too_few",
        "by source",
        "  source  figure              counted   value  95% interval  state",
        "  wiki    decision precision  30 of 40  0.75   0.60 to 0.86  fail",
        "  wiki    decision recall     0 of 0    -      -             too_few",
        "below the gate: chat",
        "Loom's public stratum passed: meeting",
        "",
    ]
    # No task id is needed, and a report takes no --apply: it changes no setting.
    assert server.calls == [(SAMPLE, {**SCOPE, "action": "report", "task_id": ""})]
    code, out, err = _run(capsys, "report", "--json", "--task", TASK)
    assert (code, json.loads(out), err) == (0, _report(), "")
    assert server.calls[-1] == (SAMPLE, {**SCOPE, "action": "report", "task_id": TASK})
    server.report = NONE
    code, out, _ = _run(capsys, "report")
    assert (code, out) == (0, "No sample is open in team.\n")


def test_a_report_with_no_origin_below_the_gate_says_so() -> None:
    passed = {**_report(), "below_gate": [], "public_default_origins": [], "by_source": {}}
    lines = cli_suites_decisions.render_report("team", passed)
    assert lines[-2:] == ["no origin is below the gate", "Loom's public stratum passed: no origin"]
    assert "by source" not in lines


# --- every action -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "op"),
    [
        (["sample", "--status"], SAMPLE),
        (["sample", "--apply"], SAMPLE),
        (["label", "--list"], LABEL),
        (["label", "--item", ITEM], LABEL),
        (["report"], SAMPLE),
    ],
)
@pytest.mark.parametrize(
    "detail",
    # A server that answers a route it lacks itself, and a build or proxy whose 404 names
    # no code.
    [{"code": "UNKNOWN_OP", "message": "unknown operation"}, "Not Found"],
)
def test_a_server_a_release_behind_is_named_in_one_sentence(
    server: _Server, capsys: pytest.CaptureFixture[str], args: list[str], op: str, detail: object
) -> None:
    server.refusals[op] = (404, detail)
    code, out, err = _run(capsys, *args)
    older = "This server does not have decision labelling yet."
    assert (code, out, err) == (1, "", f"loom suites decisions {args[0]}: {older}\n")
    assert server.ops() == [op]
    # A 404 of the operation itself, for a task it does not hold, is its own words.
    missing = "no decision sample task with this id in the namespace"
    server.refusals[op] = (404, {"code": "RESOURCE_NOT_FOUND", "message": missing})
    code, out, err = _run(capsys, *args)
    assert (code, err) == (1, f"loom suites: [RESOURCE_NOT_FOUND] {missing}\n")


@pytest.mark.parametrize(
    ("args", "why"),
    [
        (["sample", "--task", TASK], "--task goes with --status or --close"),
        (["sample", "--status", "--seed", "4"], "the rule's options go with a draw"),
        (["sample", "--close", "--no-linked"], "the rule's options go with a draw"),
        (["sample", "--status", "--apply"], "--status only reads: it takes no --apply"),
        # A window the rule cannot take: past its widest, empty, or from a start alone that
        # is more than its widest before now or after it.
        (["sample", "--since", "2026-01-01", "--until", "2027-01-02T00:00:01"], "at most 366"),
        (["sample", "--since", "2027-01-02", "--until", "2027-01-02"], "--since must be before"),
        (["sample", "--since", "2000-01-01"], "--since must be before --until (default: now)"),
        (["sample", "--since", "9999-01-01"], "--since must be before --until (default: now)"),
        (["sample", *["--source", "wiki"] * 33], "a draw takes at most 32 --source names"),
        (["label", "--item", ITEM, "--precision"], "--precision goes with --list or --claim"),
        (["label", "--list", "--release"], "--submit and --release name their item with --item"),
        (["label", "--item", ITEM, "--adjudicate"], "--adjudicate and --if-version go with"),
        (["label", "--item", ITEM, "--if-version", "1"], "--adjudicate and --if-version go with"),
        (["label", "--item", ITEM, "--release", "--out", "x.json"], "--out goes with --item alone"),
        (["label", "--list", "--apply"], "--apply goes with --claim, --submit or --release"),
        (["label", "--item", ITEM, "--apply"], "--apply goes with --claim, --submit or --release"),
        (["label", "--item", ITEM, "--submit", "missing.json"], "missing.json: cannot read"),
    ],
)
def test_a_usage_error_exits_2_before_any_request(
    server: _Server, capsys: pytest.CaptureFixture[str], args: list[str], why: str
) -> None:
    code, out, err = _run(capsys, *args)
    assert (code, out) == (2, "")
    assert err.startswith(f"loom suites decisions {args[0]}: ") and why in err
    assert server.calls == []


@pytest.mark.parametrize(
    ("held", "why"),
    [
        ({"revisions": {}, "decisions": []}, '"if_version" must be the label_version --item'),
        ({"if_version": -1, "revisions": {}, "decisions": []}, '"if_version" must be the'),
        ({"if_version": True, "revisions": {}, "decisions": []}, '"if_version" must be the'),
        ({"if_version": 0, "revisions": {}}, '"decisions" must be a list of decisions'),
        ({"if_version": 0, "decisions": []}, '"revisions" must map each item of the set'),
        ({"if_version": 0, "revisions": [], "decisions": []}, '"revisions" must map each'),
        ({"if_version": 0, "revisions": {}, "decisions": [], "item_id": ITEM}, 'names "item_id"'),
        (
            {"if_version": 0, "revisions": {}, "decisions": [], "namespace": "x"},
            'names "namespace"',
        ),
        ([], "must hold a JSON object"),
    ],
)
def test_a_label_file_the_command_cannot_send_is_a_usage_error(
    server: _Server,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    held: object,
    why: str,
) -> None:
    path = _written(tmp_path, held)
    code, out, err = _run(capsys, "label", "--item", ITEM, "--submit", path, "--apply")
    assert (code, out, server.calls) == (2, "", []) and why in err


@pytest.mark.parametrize(
    "args",
    [
        ["sample", "--origins", "meeting,video"],
        ["sample", "--since", "last week"],
        # A number out of the operation's bounds never reaches a dry run's plan.
        ["sample", "--precision", "-5"],
        ["label", "--claim", "0"],
        ["label", "--item", ITEM, "--submit", "x.json", "--if-version", "-1"],
        ["label"],
        ["label", "--list", "--item", ITEM],
        ["label", "--item", ITEM, "--out", "x.json", "--json"],
        ["report", "--apply"],
    ],
)
def test_the_parser_refuses_what_it_cannot_read_with_exit_2(
    server: _Server, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    with pytest.raises(SystemExit) as refused:
        _run(capsys, *args)
    assert refused.value.code == 2 and server.calls == []


def test_each_actions_help_names_the_operation_it_calls() -> None:
    parser = cli.build_parser()
    for word in ("suites", "decisions"):
        sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        parser = sub.choices[word]
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    said = {choice.dest: str(choice.help) for choice in sub._choices_actions}
    assert SAMPLE in said["sample"] and LABEL in said["label"] and SAMPLE in said["report"]
    for action in said:
        assert SAMPLE in sub.choices[action].format_help()
        assert LABEL in sub.choices[action].format_help()


def test_the_origins_and_figures_are_the_servers() -> None:
    assert cli_suites_decisions.ORIGINS == STRATUM_ORIGINS
    assert [f for f, _ in cli_suites_decisions._FIGURES] == list(OriginFigures.model_fields)
    by_source = [f for f, _ in cli_suites_decisions._SOURCE_FIGURES]
    assert by_source == list(SourceFigures.model_fields)


def _bounds(model: type[BaseModel], field: str) -> tuple[int, int | None]:
    """A whole-number field's least value and, when it has one, its greatest."""
    metadata = model.model_fields[field].metadata
    low = next(m.ge for m in metadata if isinstance(m, Ge))
    return low, next((m.le for m in metadata if isinstance(m, Le)), None)


def test_the_defaults_and_bounds_are_the_servers() -> None:
    """The help, a draw's dry run and the parser's range checks state the operations' own
    defaults and bounds."""
    stated, rule = cli_suites_decisions, SampleRuleIn()
    assert (rule.precision_per_origin, rule.documents_per_origin, rule.linked) == (
        stated.PRECISION_DEFAULT,
        stated.DOCUMENTS_DEFAULT,
        True,
    )
    assert (stated.LINKED_MAX, stated.WINDOW_DAYS_DEFAULT, stated.WINDOW_DAYS_MAX) == (
        decision_strata.LINKED_MAX,
        decision_strata.WINDOW_DAYS_DEFAULT,
        decision_strata.WINDOW_DAYS_MAX,
    )
    assert _bounds(SampleRuleIn, "precision_per_origin") == (0, stated.PRECISION_MAX)
    assert _bounds(SampleRuleIn, "documents_per_origin") == (0, stated.DOCUMENTS_MAX)
    assert _bounds(SampleRuleIn, "seed") == (0, stated.SEED_MAX)
    sources = SampleRuleIn.model_fields["sources"].metadata
    assert [m.max_length for m in sources if isinstance(m, MaxLen)] == [stated.SOURCES_MAX]
    assert _bounds(DecisionLabelInput, "count") == (1, stated.CLAIM_MAX)
    assert _bounds(DecisionLabelInput, "limit") == (1, stated.LIST_PAGE)
    assert _bounds(DecisionLabelInput, "if_version") == (0, None)
    # The parser takes each bound and refuses a number past it.
    for option, low, high in (
        ("sample --precision", 0, stated.PRECISION_MAX),
        ("sample --documents", 0, stated.DOCUMENTS_MAX),
        ("sample --seed", 0, stated.SEED_MAX),
        ("label --claim", 1, stated.CLAIM_MAX),
    ):
        line = f"loom suites decisions {option} {{}} --namespace team"
        for value in (low, high):
            assert getattr(parsed(line.format(value)), option.split("--")[1]) == value
        for value in (low - 1, high + 1):
            with pytest.raises(SystemExit):
                parsed(line.format(value))


def test_the_hidden_ops_hints_name_commands_that_run() -> None:
    """Each command a hint names parses as it is printed, its placeholder filled in, and
    reads: the sample's hint refuses an admin's read, so it names `--status`, not a draw's
    dry run or a report, which stores the figures."""
    named = set()
    for op in (SAMPLE, LABEL):
        for line in re.findall(r"`(loom suites decisions [^`]*)`", mcp_op._INSTEAD[op]):
            args = parsed(line.replace("<namespace>", "team"))
            assert (args.cmd, args.action, args.namespace) == ("suites", "decisions", "team")
            assert args.dry_run is not False
            named.add((op, args.decisions_action, getattr(args, "status", None)))
    assert named == {(SAMPLE, "sample", True), (LABEL, "label", None)}
