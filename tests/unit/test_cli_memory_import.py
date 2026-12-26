"""`loom memory import` (the Python SDK's command) against a fake `memory.import` that
stores each entry under its text key, answers a key it holds `skipped` (`unchanged`),
replays the answer of an Idempotency-Key sent again with the same body and answers 409
for another body. As a replica a release behind, it drops each entry's `valid_to` and
label fields and answers no `valid_to_written` or `labels_applied`.

These tests fail when a batch holds more than 200 rows or shares a key, a dry run writes
a row or a checkpoint, a resume sends a batch the checkpoint recorded, sends the batch in
flight under another key, gives up while the server still runs that batch's first send,
or continues batches cut another way, a stopped import counts or reports a batch its
checkpoint does not record, a checkpoint of another import (another server, identity or
cut of the file) is taken for this one, or blocks it once finished or with no batch
recorded, a row is stored twice or without its tags, sensitivity, valid_at, source trace
and labels, a valid_at is sent in a form the server reads as another time, a time the op
refuses is sent, a row with a valid_to or a label field is written by a server that
drops it, a repeat
the op reads as the same entry stops the file, a row holding a credential or a row's text
reaches a request, the checkpoint or the output, a refused file or checkpoint sends a
request, the command tells the person to delete a file it does not read as its
checkpoint, a batch is sent past the SDK's attempts for any failure but an answer in
progress or waits for one past the batch timeout, a batch whose answer ignored a sent
field is recorded, a batch stored without a field does not list its rows that sent one
and the way on, a new import says it replaced a checkpoint before its own stands, and a
refusal, an ignored field or a held row exits 0.
"""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import re
import stat
from collections import Counter
from collections.abc import Callable, Container, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli, cli_memory_import
from loom.cli_memory_import import (
    BATCH_MAX,
    BATCH_TIMEOUT_S,
    CATEGORY_MAX,
    DERIVED_FROM_MAX,
    LABEL_CHARS,
    LABELS_MAX,
    PROVED,
    REF_CHARS,
    ROW_DEFAULTS,
    ROW_KEYS,
    RUN_CHARS,
    SENSITIVITIES,
    TAG_CHARS,
    TAGS_MAX,
    TRACE_MAX,
    VALUE_MAX,
)
from loom.pointers import redact_secrets
from loom.retry import DEFAULT_RETRY_POLICY
from pydantic import ValidationError

from server.cli.login import SDK_COMMANDS
from server.core.naming import NAMESPACE_MAX_LEN
from server.memory.api import models_import, models_labels
from server.memory.api.models_import import MemoryImportInput, MemoryImportOutput
from server.memory.domain import delete_marks
from server.memory.domain.import_keys import import_key
from server.memory.domain.sensitivity import LEVELS
from tests.unit.test_cli_curator import _wired

ROOT = Path(__file__).resolve().parents[2]
OUTCOMES = ("written", "held", "skipped", "refused")
# Credential-shaped values from the shared cases, each joined from its parts at run time so
# no tracked file holds one whole.
_VECTORS = json.loads((ROOT / "sdk/testdata/secret_vectors.json").read_text(encoding="utf-8"))
SECRETS = [
    text
    for text in ("".join(case["parts"]) for case in _VECTORS["cases"])
    if redact_secrets(text) != text
][:5]
# The 0-based rows of the export that hold them, and the rows the fake already holds.
SECRET_ROWS = (3, 18, 211, 4002, 9001)
HELD_ROWS = range(500, 512)
KEY = re.compile(r"^import-batch:[0-9a-f]{64}$")


class _Killed(BaseException):
    """The process ends here, as a kill would end it."""


class _Server:
    """`memory.import` over rows kept by each entry's text key, with every request it was
    sent (the body and its Idempotency-Key) and how many times each key was stored."""

    def __init__(self, *, held: Iterable[str] = ()) -> None:
        self.rows: dict[str, dict[str, Any]] = {import_key(v): {"value": v} for v in held}
        self.stored: Counter[str] = Counter()
        self.answers: dict[str, tuple[str, dict[str, Any]]] = {}
        self.sent: list[tuple[dict[str, Any], str]] = []
        self.refused_values: set[str] = set()
        self.refusal: tuple[int, dict[str, Any]] | None = None
        # Each request fails to connect, after it is counted.
        self.down = False
        # How many requests to answer as the server answers a key whose first send it still
        # runs.
        self.busy = 0
        self.extra: dict[str, Any] = {}
        # The requests, by their order from 0, a replica a release behind answers, and the
        # fields of an entry it drops without naming them.
        self.older: Container[int] = ()
        self.drops: tuple[str, ...] = PROVED

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/memory.import"
        body = json.loads(request.content)
        MemoryImportInput.model_validate(body)
        key = request.headers.get("Idempotency-Key", "")
        self.sent.append((body, key))
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if self.refusal is not None:
            return httpx.Response(self.refusal[0], json=self.refusal[1])
        if self.busy:
            self.busy -= 1
            detail = {"code": "IDEMPOTENT_IN_PROGRESS", "message": "running", "in_progress": True}
            return httpx.Response(503, headers={"Retry-After": "1"}, json={"detail": detail})
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        if key in self.answers:
            first, answer = self.answers[key]
            if first != digest:
                return httpx.Response(409, json={"detail": {"code": "IDEMPOTENT_CONFLICT"}})
            return httpx.Response(200, json=answer)
        answer = {**self._import(body, older=len(self.sent) - 1 in self.older), **self.extra}
        MemoryImportOutput.model_validate(answer)
        self.answers[key] = (digest, answer)
        return httpx.Response(200, json=answer)

    def _import(self, body: dict[str, Any], *, older: bool) -> dict[str, Any]:
        dry_run = bool(body.get("dry_run"))
        totals: Counter[str] = Counter()
        results = []
        ended = labelled = 0
        for i, entry in enumerate(body["entries"]):
            if older:
                entry = {k: v for k, v in entry.items() if k not in self.drops}
            labelled += "labels" in entry
            key = import_key(entry["value"])
            outcome, reason = "written", ""
            if key in self.rows:
                outcome, reason = "skipped", "unchanged"
            elif entry["value"] in self.refused_values:
                outcome, reason = "refused", "blacklist"
            elif not dry_run:
                self.rows[key] = entry
                self.stored[key] += 1
            totals[outcome] += 1
            ended += outcome == "written" and "valid_to" in entry
            results.append({"index": i, "key": key, "outcome": outcome, "reason": reason})
        answer: dict[str, Any] = {
            "totals": {o: totals[o] for o in OUTCOMES},
            "results": results,
            "dry_run": dry_run,
        }
        if not older or "valid_to" not in self.drops:
            answer["valid_to_written"] = ended
        if not older or "labels" not in self.drops:
            answer["labels_applied"] = labelled
        return answer

    def writes(self) -> list[tuple[dict[str, Any], str]]:
        return [(body, key) for body, key in self.sent if not body.get("dry_run")]


def _export() -> list[dict[str, Any]]:
    """A 10,000-row store: 9,963 distinct rows, five of them holding a credential, then 37
    exact repeats of earlier rows. Each row has its own tags, sensitivity, valid_at and
    source trace."""
    rows: list[dict[str, Any]] = [
        {
            "value": f"The nightly export job {i} retries after {i % 60 + 1} minutes.",
            "tags": ["jobs", f"topic-{i % 7}"],
            "sensitivity": ("low", "medium")[i % 2],
            "valid_at": f"2025-{i % 12 + 1:02d}-{i % 28 + 1:02d}T08:00:00Z",
            "source_trace": f"notes:{i}",
        }
        for i in range(9_963)
    ]
    for at, secret in zip(SECRET_ROWS, SECRETS, strict=True):
        rows[at]["value"] = secret
    return rows + [dict(rows[i]) for i in range(100, 137)]


def _plain(n: int, start: int = 0) -> list[dict[str, Any]]:
    """`n` rows with tags."""
    return [
        {"value": f"Runbook step {i} is owned by the platform team.", "tags": ["ops"]}
        for i in range(start, start + n)
    ]


def _ending(n: int) -> list[dict[str, Any]]:
    """`n` rows with tags, each from the 301st on with a `valid_to`: the first batch that
    carries one is the second."""
    end = {"valid_to": "2030-01-01T00:00:00Z"}
    return [{**row, **end} if i >= 300 else row for i, row in enumerate(_plain(n))]


def _write(path: Path, rows: Iterable[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _import(
    capsys: pytest.CaptureFixture[str], path: Path, *args: str, agent: str = "bot"
) -> tuple[int, str, str]:
    """`loom memory import` of `path` into acme/team for `agent`: the exit code and what it
    printed."""
    argv = ["memory", "import", "--namespace", "team", "--agent", agent, "--org", "acme"]
    code = cli.main([*argv, "--file", str(path), *args])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _checkpoint(path: Path) -> dict[str, Any]:
    return dict(json.loads(Path(f"{path}.loom-import.json").read_text(encoding="utf-8")))


class _Clock:
    """The time the command reads, moved on by each sleep in place of a wait, with every
    wait the SDK and the command made, in order."""

    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.waits.append(delay)
        self.now += delay


def _clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    monkeypatch.setattr(cli_memory_import, "time", clock)
    return clock


def _kill_after(
    monkeypatch: pytest.MonkeyPatch,
    batch: int,
    error: type[BaseException] | BaseException = _Killed,
) -> None:
    """End the process at the checkpoint write after `batch`, once the server stored it, or
    fail that write with `error`; -1 is the write before the first batch."""
    real = cli_memory_import.write_atomic

    def write(path: Path, data: bytes, mode: int | None = None) -> None:
        if json.loads(data)["next_batch"] == batch + 1:
            monkeypatch.setattr(cli_memory_import, "write_atomic", real)
            raise error
        real(path, data, mode=mode)

    monkeypatch.setattr(cli_memory_import, "write_atomic", write)


def test_the_bounds_are_the_server_wire_bounds() -> None:
    assert (BATCH_MAX, VALUE_MAX, TAGS_MAX, TAG_CHARS, TRACE_MAX, CATEGORY_MAX) == (
        models_import.MAX_IMPORT_ENTRIES,
        models_import.MAX_IMPORT_VALUE_CHARS,
        models_import.MAX_IMPORT_TAGS,
        models_import.MAX_IMPORT_TAG_CHARS,
        models_import.MAX_IMPORT_TRACE_CHARS,
        models_import.MAX_IMPORT_CATEGORY_CHARS,
    )
    assert SENSITIVITIES == LEVELS
    assert (LABELS_MAX, LABEL_CHARS, DERIVED_FROM_MAX) == (
        models_labels.LABELS_MAX,
        NAMESPACE_MAX_LEN,
        models_labels.DERIVED_FROM_REFS_MAX,
    )
    # A reference and a run name at their bound are taken, and one past it refused.
    entry = models_import._MemoryImportEntry.model_validate
    ref = "memory:c/" + "k" * (REF_CHARS - len("memory:c/"))
    entry({"value": "a", "derived_from": [ref], "derived_from_run": "r" * RUN_CHARS})
    for past in ({"derived_from": [f"{ref}k"]}, {"derived_from_run": "r" * (RUN_CHARS + 1)}):
        with pytest.raises(ValidationError):
            entry({"value": "a", **past})
    fields = models_import._MemoryImportEntry.model_fields
    # An entry field the op gains is one a server a release behind drops without naming
    # it: the command takes it as a row key only with a dry run of the first batch that
    # sends it, before any write, checked against the field's applied-fields proof.
    assert set(ROW_KEYS) == set(fields)
    assert dict(ROW_DEFAULTS) == {
        name: f.get_default(call_default_factory=True)
        for name, f in fields.items()
        if not f.is_required()
    }


def _refuses(check: Callable[[str], object], trace: str) -> bool:
    try:
        check(trace)
    except ValueError:
        return True
    return False


def test_the_command_refuses_the_source_traces_the_op_refuses() -> None:
    marks = [v for n, v in vars(delete_marks).items() if n.endswith(("_TRACE", "_MARK"))]
    traces = [
        trace for mark in marks for trace in (mark, f"{mark}x", mark.lstrip("\n"), f"notes:1{mark}")
    ]
    assert marks
    for trace in [*traces, "notes:1", "moved", "amend"]:
        assert _refuses(cli_memory_import._check_trace, trace) == _refuses(
            delete_marks.caller_trace, trace
        ), trace


def test_the_command_refuses_the_times_the_op_refuses() -> None:
    times = [
        None,
        "1969-12-31T23:59:59Z",
        "1970-01-01T00:00:00Z",
        "1970-01-01T01:00:00+02:00",
        "2025-03-14T08:00:00Z",
        "2025-03-14T08:00:00.900",
        "2025-03-14T08:00:01+00:00",
        "2106-02-07T06:28:15Z",
        "2106-02-07T06:28:16Z",
    ]
    for start in times:
        for end in times:
            entry = {"value": "a", "valid_at": start, "valid_to": end}
            try:
                models_import._MemoryImportEntry.model_validate(entry)
            except ValidationError:
                op_refuses = True
            else:
                op_refuses = False
            assert _refuses(cli_memory_import._entry, json.dumps(entry)) == op_refuses, entry


def test_the_command_is_named_in_the_server_cli_help() -> None:
    assert "import a memory store" in SDK_COMMANDS["memory"]


def test_a_dry_run_counts_rows_duplicates_and_secret_holds_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _export()
    server = _wired(monkeypatch, tmp_path, _Server(held=[rows[i]["value"] for i in HELD_ROWS]))
    path = _write(tmp_path / "store.jsonl", rows)
    code, out, _ = _import(capsys, path, "--dry-run")
    assert code == 0
    lines = out.splitlines()
    assert lines[:3] == [
        "rows 10000",
        "duplicates 49",
        "secret holds 5 (lines 4, 19, 212, 4003, 9002; never sent)",
    ]
    assert lines[3:] == ["would write 9946", "would refuse 0"]
    assert len(server.sent) == 50 and all(body["dry_run"] for body, _ in server.sent)
    assert not server.stored
    assert not Path(f"{path}.loom-import.json").exists()


def test_batches_hold_at_most_200_and_each_has_its_own_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    code, _, err = _import(capsys, _write(tmp_path / "store.jsonl", _plain(450)))
    assert code == 0
    assert [len(body["entries"]) for body, _ in server.sent] == [200, 200, 50]
    keys = [key for _, key in server.sent]
    assert all(KEY.match(key) for key in keys) and len(set(keys)) == 3
    assert [line for line in err.splitlines() if line.startswith("batch ")] == [
        "batch 1/3: duplicates 0, written 200, left as stored 0, refused 0",
        "batch 2/3: duplicates 0, written 400, left as stored 0, refused 0",
        "batch 3/3: duplicates 0, written 450, left as stored 0, refused 0",
    ]


def _stored_once_with_their_fields(server: _Server, rows: list[dict[str, Any]]) -> None:
    sendable = {r["value"]: r for i, r in enumerate(rows[:9_963]) if i not in SECRET_ROWS}
    assert len(sendable) == 9_958
    assert set(server.stored) == {import_key(v) for v in sendable}
    assert set(server.stored.values()) == {1}
    for value, row in sendable.items():
        stored = server.rows[import_key(value)]
        assert [stored[k] for k in ("tags", "sensitivity", "source_trace")] == [
            row[k] for k in ("tags", "sensitivity", "source_trace")
        ]
        assert datetime.fromisoformat(stored["valid_at"]) == datetime.fromisoformat(row["valid_at"])


def test_a_kill_after_a_commit_resumes_with_no_row_stored_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _export()
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", rows)
    _kill_after(monkeypatch, 17)
    with pytest.raises(_Killed):
        _import(capsys, path)
    first = [key for _, key in server.writes()]
    assert len(first) == 18 and _checkpoint(path)["next_batch"] == 17
    del server.sent[:]
    code, out, _ = _import(capsys, path, "--resume")
    # The held rows exit 1; every other row is stored.
    assert code == 1 and "secret holds 5" in out
    again = [key for _, key in server.writes()]
    assert again[0] == first[17] and not set(again) & set(first[:17]) and len(again) == 33
    assert not any(body.get("dry_run") for body, _ in server.sent)
    _stored_once_with_their_fields(server, rows)
    assert _checkpoint(path)["complete"] is True


def test_a_resume_after_the_key_window_stores_nothing_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _export()
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", rows)
    _kill_after(monkeypatch, 17)
    with pytest.raises(_Killed):
        _import(capsys, path)
    server.answers.clear()
    code, _, _ = _import(capsys, path, "--resume", "--json")
    assert code == 1
    assert _checkpoint(path)["reasons"] == {"skipped:unchanged": 200}
    _stored_once_with_their_fields(server, rows)


def test_a_resume_refuses_the_file_cut_into_other_batches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(450))
    # An SDK whose patterns hold line 10: its batches are lines 1-201 without line 10, ...
    with monkeypatch.context() as patched:
        patched.setattr(
            cli_memory_import, "redact_secrets", lambda t: "held" if "step 9 " in t else t
        )
        _kill_after(patched, 1)
        with pytest.raises(_Killed):
            _import(capsys, path)
    # ... and the same count of batches once line 10 is sent, each from another row.
    del server.sent[:]
    checkpoint = f"{path}.loom-import.json"
    for args in ((), ("--resume",)):
        code, _, err = _import(capsys, path, *args)
        assert (code, server.sent) == (2, [])
        assert (
            f"the checkpoint {checkpoint} was written by a version of the command that cut "
            "this file into other batches"
        ) in err
        assert f"delete the checkpoint {checkpoint} to start over" in err
        assert "finish that import" not in err


def test_valid_at_is_sent_as_the_instant_the_server_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    given = {
        # Unix time to the server as written, and a reduced form it refuses.
        "20250314": datetime(2025, 3, 14, tzinfo=UTC),
        "2025-03-14T08": datetime(2025, 3, 14, 8, tzinfo=UTC),
        "2025-03-14T09:30:00+01:00": datetime(2025, 3, 14, 8, 30, tzinfo=UTC),
        "2025-03-14 08:45:00": datetime(2025, 3, 14, 8, 45, tzinfo=UTC),
        # To the second, as the server stores it.
        "2025-03-14T08:50:00.750Z": datetime(2025, 3, 14, 8, 50, tzinfo=UTC),
    }
    rows = [{**row, "valid_at": at} for row, at in zip(_plain(5), given, strict=True)]
    assert _import(capsys, _write(tmp_path / "store.jsonl", rows))[0] == 0
    [(body, _)] = server.sent
    sent = MemoryImportInput.model_validate(body).entries
    assert [e.valid_at for e in sent] == [t.replace(tzinfo=None) for t in given.values()]
    assert [e["valid_at"] for e in body["entries"]] == [t.isoformat() for t in given.values()]


def test_a_finished_file_run_again_writes_nothing_new(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(450))
    assert _import(capsys, path)[0] == 0
    first = {key for _, key in server.sent}
    Path(f"{path}.loom-import.json").unlink()
    del server.sent[:]
    code, out, _ = _import(capsys, path)
    assert code == 0 and "duplicates 450" in out and "written 0" in out
    assert not {key for _, key in server.sent} & first
    assert set(server.stored.values()) == {1} and len(server.stored) == 450


def test_a_complete_checkpoint_of_the_same_file_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(3))
    assert _import(capsys, path)[0] == 0
    del server.sent[:]
    for args in ((), ("--resume",)):
        code, out, _ = _import(capsys, path, *args)
        assert code == 0 and not server.sent
        lines = out.splitlines()
        assert lines[0].startswith("this file was imported on ") and "written 3" in lines


def test_a_complete_checkpoint_of_another_file_starts_a_fresh_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(3))
    assert _import(capsys, path)[0] == 0
    run_id = _checkpoint(path)["run_id"]
    _write(path, _plain(250, start=3))
    del server.sent[:]
    code, _, err = _import(capsys, path, "--resume")
    assert (code, server.sent) == (2, [])
    assert (
        f"the checkpoint {path}.loom-import.json holds a finished import of other content "
        "(file_sha256 differs): start this one without --resume"
    ) in err
    code, out, err = _import(capsys, path)
    assert code == 0 and "written 250" in out
    assert "starting a new import: the checkpoint" in err and "file_sha256 differs" in err
    assert _checkpoint(path)["run_id"] != run_id and len(server.stored) == 253
    # An unfinished import of other content that recorded a batch still blocks.
    _kill_after(monkeypatch, 1)
    with pytest.raises(_Killed):
        _import(capsys, _write(path, _plain(250, start=300)))
    _write(path, _plain(250, start=600))
    assert _import(capsys, path)[0] == 2


def test_a_checkpoint_of_another_server_neither_stops_nor_answers_for_an_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first, other = _Server(), _Server()
    servers = {"example.invalid": first, "other.example.invalid": other}
    _wired(monkeypatch, tmp_path, lambda request: servers[request.url.host](request))
    path = _write(tmp_path / "store.jsonl", _plain(450))
    to_other = ("--server", "http://other.example.invalid")
    checkpoint = f"{path}.loom-import.json"
    _kill_after(monkeypatch, 1)
    with pytest.raises(_Killed):
        _import(capsys, path)
    code, _, err = _import(capsys, path, *to_other, "--resume")
    assert (code, other.sent) == (2, [])
    assert f"the checkpoint {checkpoint} holds another unfinished import (server differs)" in err
    assert _import(capsys, path, "--resume")[0] == 0 and len(first.stored) == 450
    # A finished import into the first server is no import into the other.
    code, _, err = _import(capsys, path, *to_other, "--resume")
    assert (code, other.sent) == (2, [])
    assert (
        f"the checkpoint {checkpoint} holds another finished import (server differs): start "
        "this one without --resume"
    ) in err
    code, out, err = _import(capsys, path, *to_other)
    assert code == 0 and "written 450" in out.splitlines()
    assert f"starting a new import: the checkpoint {checkpoint} was of another finished" in err
    assert (
        len(other.stored) == 450 and _checkpoint(path)["server"] == "http://other.example.invalid"
    )


def test_an_import_that_recorded_no_batch_gives_way_to_one_with_other_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    server.refusal = (403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "writer required"}})
    path = _write(tmp_path / "store.jsonl", _plain(3))
    assert _import(capsys, path, agent="typo")[0] == 1
    server.refusal = None
    del server.sent[:]
    was = "another unfinished import (agent differs) that recorded no batch"
    code, _, err = _import(capsys, path, "--resume")
    assert (code, server.sent) == (2, [])
    assert f"holds {was}: start this one without --resume" in err
    code, out, err = _import(capsys, path)
    assert code == 0 and "written 3" in out.splitlines()
    assert (
        f"starting a new import: the checkpoint {path}.loom-import.json was of {was}, which "
        "this import replaces"
    ) in err.splitlines()
    assert _checkpoint(path)["agent"] == "bot" and len(server.stored) == 3


def test_a_new_import_stopped_before_its_first_write_leaves_the_checkpoint_it_would_replace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(3))
    assert _import(capsys, path)[0] == 0
    held = _checkpoint(path)
    # A later export under the same name, to a server that would drop its valid_to.
    server.older = range(1_000)
    code, _, err = _import(capsys, _write(path, _ending(450)))
    assert code == 1 and "not applied by this server: valid_to" in err
    assert "starting a new import" not in err and _checkpoint(path) == held


def test_a_finished_import_of_the_file_in_other_batches_is_imported_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(3))
    assert _import(capsys, path)[0] == 0
    # An SDK whose patterns hold line 2 sends lines 1 and 3 alone.
    monkeypatch.setattr(
        cli_memory_import, "redact_secrets", lambda t: "held" if "step 1 " in t else t
    )
    del server.sent[:]
    code, _, err = _import(capsys, path, "--resume")
    assert (code, server.sent) == (2, [])
    assert "holds a finished import of this file in other batches" in err
    code, out, err = _import(capsys, path)
    # Its counts are this run's: line 2 is held, and lines 1 and 3 were stored.
    assert code == 1 and "starting a new import" in err
    assert out.splitlines()[:4] == [
        "rows 3",
        "duplicates 2",
        "secret holds 1 (lines 2; never sent)",
        "written 0",
    ]
    assert len(server.stored) == 3 and set(server.stored.values()) == {1}


def test_a_dry_run_with_holds_exits_0_and_lists_their_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    rows = _plain(4)
    rows[1]["value"], rows[3]["source_trace"] = SECRETS[0], SECRETS[1]
    server.refused_values.add(rows[2]["value"])
    code, out, err = _import(capsys, _write(tmp_path / "store.jsonl", rows), "--dry-run")
    assert code == 0
    assert "secret holds 2 (lines 2, 4; never sent)" in out.splitlines()
    assert "would refuse 1: blacklist 1" in out.splitlines()
    assert "line 3: would be refused (blacklist)" in err.splitlines()


def test_a_run_that_held_or_refused_a_row_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    rows = _plain(3)
    server.refused_values.add(rows[2]["value"])
    code, out, err = _import(capsys, _write(tmp_path / "store.jsonl", rows))
    assert code == 1 and "refused 1: blacklist 1" in out.splitlines()
    assert "line 3: refused (blacklist)" in err.splitlines()
    rows = _plain(2, start=10)
    rows[0]["value"] = SECRETS[2]
    assert _import(capsys, _write(tmp_path / "other.jsonl", rows))[0] == 1


def test_json_is_one_document_for_the_dry_run_and_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server())
    rows = _plain(250)
    rows[7]["value"] = SECRETS[0]
    path = _write(tmp_path / "store.jsonl", rows)
    for args, dry_run in ((("--dry-run",), True), ((), False)):
        code, out, err = _import(capsys, path, "--json", *args)
        assert code == (0 if dry_run else 1)
        doc = json.loads(out)
        assert doc == {
            "dry_run": dry_run,
            "rows": 250,
            "duplicates": 0,
            "secret_holds": 1,
            "secret_lines": [8],
            "batches": 2,
            "complete": True,
            "totals": {"written": 249, "held": 0, "skipped": 0, "refused": 0},
            "reasons": {},
            "checkpoint": None if dry_run else f"{path}.loom-import.json",
        }
        progress = (
            "would write 249, would leave as stored 0, would refuse 0"
            if dry_run
            else "written 249, left as stored 0, refused 0"
        )
        assert f"batch 2/2: duplicates 0, {progress}" in err.splitlines()
        assert not any(row["value"] in out + err for row in rows)


def test_the_next_step_names_min_age_seconds_0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(2))
    code, out, _ = _import(capsys, path, "--user-id", "u1")
    assert code == 0
    assert out.splitlines()[-4:] == [
        "next, preview merges of near-duplicates:",
        "  loom memory consolidate --namespace team --agent bot --user-id u1 "
        "--min-age-seconds 0 --out clusters.json --org acme",
        "then merge the clusters you choose, each by the hash the preview printed:",
        "  loom memory consolidate --namespace team --agent bot --user-id u1 "
        "--apply clusters.json --org acme --only <hash>",
    ]


@pytest.mark.parametrize(
    ("lines", "refused"),
    [
        (
            ['{"value": "a"}', '{"text": "b"}'],
            "line 2: unknown key 'text'; a row takes value, tags,",
        ),
        (
            ['{"value": "a", "tags": ["x"]}', "", '{"value": "a", "tags": ["y"]}'],
            "line 3: the same value as line 1 with other fields",
        ),
        (['["a"]'], "line 1: not a JSON object"),
        (['{"value": " "}'], "line 1: value must be text"),
        (['{"value": "a", "valid_at": "yesterday"}'], "line 1: valid_at must be an ISO 8601 time"),
        (['{"value": "a", "valid_at": 20250314}'], "line 1: valid_at must be an ISO 8601 time"),
        (
            ['{"value": "a", "valid_at": "1969-12-31T23:59:59Z"}'],
            "line 1: valid_at must fall between 1970 and 2106",
        ),
        (
            ['{"value": "a", "valid_to": "2106-02-07T06:28:16Z"}'],
            "line 1: valid_to must fall between 1970 and 2106",
        ),
        (
            [
                '{"value": "a", "valid_at": "2025-03-14T08:00:00Z", '
                '"valid_to": "2025-03-14T08:00:00.9Z"}'
            ],
            "line 1: valid_to must be after valid_at",
        ),
        (['{"value": "a", "owner": "x"}'], "line 1: unknown key 'owner'; a row takes value,"),
        (
            ['{"value": "a", "labels": ["c"], "derived_from_complete": "yes"}'],
            "line 1: derived_from_complete must be true or false",
        ),
        (['{"value": "a", "labels": ["c", ""]}'], "line 1: each of labels names a namespace"),
        (
            ['{"value": "a", "derived_from": ["notes/k"]}'],
            "line 1: each of derived_from is memory:<namespace>/<key> or knowledge:",
        ),
        (
            ['{"value": "a", "derived_from": "memory:c/k"}'],
            "line 1: derived_from must be a list of texts",
        ),
        (
            ['{"value": "a", "source_trace": "correction:7:x"}'],
            "line 1: source_trace may not start with 'correction:'",
        ),
        (
            ['{"value": "a", "source_trace": "notes:1\\nmoved:{}"}'],
            "line 1: source_trace may not hold the move marker 'moved:'",
        ),
        (
            [json.dumps({"value": "a", "tags": ["t"] * 65})],
            "line 1: tags holds 65 items; the most is 64",
        ),
        (['{"value": "a", "sensitivity": "secret"}'], "line 1: sensitivity is one of"),
    ],
)
def test_conflicting_repeats_and_unknown_keys_stop_before_any_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    lines: list[str],
    refused: str,
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = tmp_path / "store.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    code, out, err = _import(capsys, path)
    assert (code, out, server.sent) == (2, "", [])
    assert err.startswith("loom memory import: the file is refused; nothing was sent:\n")
    assert f"  {refused}" in err


def test_a_repeat_that_gives_a_field_its_default_is_a_duplicate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    defaults: dict[str, Any] = {
        "tags": [],
        "valid_at": None,
        "valid_to": None,
        "source_trace": "",
        "category": "",
        "sensitivity": "",
    }
    rows = [{"value": "a"}, {"value": "a", **defaults}, {"value": "b", "tags": []}]
    code, out, _ = _import(capsys, _write(tmp_path / "store.jsonl", rows))
    assert code == 0 and "duplicates 1" in out.splitlines()
    [(body, _)] = server.writes()
    assert body["entries"] == [{"value": "a"}, {"value": "b"}]


def test_only_the_first_errors_are_printed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server())
    path = tmp_path / "store.jsonl"
    path.write_text("not json\n" * 25, encoding="utf-8")
    code, _, err = _import(capsys, path)
    assert code == 2 and err.count("not a JSON object") == 20 and "  and 5 more" in err


def test_a_file_that_cannot_be_read_as_utf8_lines_stops_before_any_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    missing = tmp_path / "missing.jsonl"
    code, _, err = _import(capsys, missing)
    assert code == 2
    assert f"the file {missing} cannot be read (No such file or directory)" in err
    code, _, err = _import(capsys, tmp_path)
    assert code == 2 and f"the file {tmp_path} cannot be read (Is a directory)" in err
    latin = tmp_path / "latin.jsonl"
    latin.write_bytes(b'{"value": "a"}\n{"value": "caf\xe9"}\n')
    code, _, err = _import(capsys, latin)
    assert code == 2 and "  line 2: not UTF-8 text" in err.splitlines()
    assert not server.sent


def test_a_byte_order_mark_is_no_part_of_the_first_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = tmp_path / "store.jsonl"
    path.write_bytes(codecs.BOM_UTF8 + b'{"value": "a"}\r\n{"value": "b"}\r\n')
    assert _import(capsys, path)[0] == 0
    [(body, _)] = server.writes()
    assert body["entries"] == [{"value": "a"}, {"value": "b"}]


def test_secret_rows_are_never_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    rows = _plain(5)
    rows[0]["value"], rows[2]["tags"], rows[4]["category"] = SECRETS[0], [SECRETS[1]], SECRETS[2]
    path = _write(tmp_path / "store.jsonl", rows)
    for args in (("--dry-run",), ()):
        code, out, err = _import(capsys, path, *args)
        assert "secret holds 3 (lines 1, 3, 5; never sent)" in out.splitlines()
    sent = json.dumps([body for body, _ in server.sent])
    assert not any(secret in sent for secret in SECRETS)
    assert not any(secret in out + err for secret in SECRETS)


def test_the_checkpoint_holds_no_row_text_and_is_private(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _wired(monkeypatch, tmp_path, _Server())
    rows = _plain(250)
    path = _write(tmp_path / "store.jsonl", rows)
    assert _import(capsys, path)[0] == 0
    checkpoint = Path(f"{path}.loom-import.json")
    text = checkpoint.read_text(encoding="utf-8")
    assert not any(row["value"] in text or import_key(row["value"]) in text for row in rows)
    assert stat.S_IMODE(checkpoint.stat().st_mode) == 0o600
    held = json.loads(text)
    assert (held["version"], held["batches"], held["next_batch"], held["complete"]) == (
        1,
        2,
        2,
        True,
    )
    assert (held["org"], held["namespace"], held["agent"], held["user_id"]) == (
        "acme",
        "team",
        "bot",
        "-",
    )
    assert held["file"] == str(path.resolve()) and held["server"] == "http://example.invalid"


@pytest.mark.parametrize(
    "corrupt",
    [
        {"version": True},
        {"next_batch": True},
        {"next_batch": -1},
        {"next_batch": 4},
        {"complete": 0},
        {"totals": {"written": "1"}},
        {"reasons": {"skipped:unchanged": False}},
        {"run_id": None},
        {"extra": 1},
    ],
)
def test_a_malformed_checkpoint_exits_2(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    corrupt: dict[str, Any],
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(450))
    _kill_after(monkeypatch, 0)
    with pytest.raises(_Killed):
        _import(capsys, path)
    checkpoint = Path(f"{path}.loom-import.json")
    checkpoint.write_text(json.dumps({**_checkpoint(path), **corrupt}), encoding="utf-8")
    del server.sent[:]
    code, _, err = _import(capsys, path, "--resume")
    assert (code, server.sent) == (2, [])
    assert (
        f"loom memory import: the file {checkpoint} is not a checkpoint this version of the "
        "command reads: name another with --checkpoint"
    ) in err.splitlines()


def test_a_checkpoint_that_is_not_one_is_never_to_be_deleted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(3))
    notes = _write(tmp_path / "notes.jsonl", _plain(1))
    link = tmp_path / "link.jsonl"
    link.symlink_to(path)
    kept = path.read_bytes(), notes.read_bytes()
    for checkpoint, why in (
        (link, f"the checkpoint {link} is the file to import"),
        (notes, f"the file {notes} is not a checkpoint this version of the command reads"),
        (tmp_path, f"the checkpoint {tmp_path} cannot be read (Is a directory)"),
    ):
        code, _, err = _import(capsys, path, "--checkpoint", str(checkpoint))
        assert (code, server.sent) == (2, [])
        assert f"loom memory import: {why}: name another" in err and "delete" not in err
    assert (path.read_bytes(), notes.read_bytes()) == kept


def test_resume_refuses_another_file_or_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(450))
    _kill_after(monkeypatch, 1)
    with pytest.raises(_Killed):
        _import(capsys, path)
    checkpoint = f"{path}.loom-import.json"
    del server.sent[:]
    for other, rows, agent in (
        ("an unfinished import of other content (file_sha256 differs)", _plain(451), "bot"),
        ("another unfinished import (agent differs)", _plain(450), "x"),
    ):
        _write(path, rows)
        for args in ((), ("--resume",)):
            code, _, err = _import(capsys, path, *args, agent=agent)
            assert code == 2, (other, args)
            assert f"holds {other}: finish that import" in err
            assert f"delete the checkpoint {checkpoint}" in err and "--checkpoint" in err
    code, _, err = _import(capsys, path, "--resume", "--checkpoint", str(tmp_path / "none.json"))
    assert code == 2 and f"there is no checkpoint {tmp_path / 'none.json'} to continue" in err
    assert not server.sent


def test_an_existing_checkpoint_needs_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(450))
    _kill_after(monkeypatch, 0)
    with pytest.raises(_Killed):
        _import(capsys, path)
    del server.sent[:]
    code, _, err = _import(capsys, path)
    assert (code, server.sent) == (2, [])
    assert "an unfinished import of this file has sent 0 of 3 batches" in err
    assert f"delete the checkpoint {path}.loom-import.json to start over" in err
    assert "delete the file" not in err


def test_a_checkpoint_write_that_fails_stops_at_the_counts_it_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    rows = _plain(450)
    server.refused_values.add(rows[250]["value"])
    path = _write(tmp_path / "store.jsonl", rows)
    _kill_after(monkeypatch, 1, OSError(28, "No space left on device"))
    code, out, err = _import(capsys, path, "--json")
    held = _checkpoint(path)
    assert code == 1 and (held["next_batch"], held["complete"]) == (1, False)
    doc = json.loads(out)
    assert (
        doc["totals"] == held["totals"] == {"written": 200, "held": 0, "skipped": 0, "refused": 0}
    )
    assert doc["complete"] is False and "No space left on device" in err
    assert "line 251: refused" not in err
    # The server stored batch 1, which the resume sends again under its key.
    code, out, err = _import(capsys, path, "--resume", "--json")
    assert code == 1 and json.loads(out)["totals"]["written"] == 449
    assert err.count("line 251: refused (blacklist)") == 1
    assert len(server.stored) == 449 and set(server.stored.values()) == {1}


def test_a_batch_sent_while_its_first_send_runs_waits_for_its_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    clock = _clock(monkeypatch)
    # More answers in progress than the SDK's three attempts outlast.
    server.busy = 5
    code, _, _ = _import(capsys, _write(tmp_path / "store.jsonl", _plain(3)))
    assert code == 0 and clock.waits == [1.0] * 5 and len(server.stored) == 3
    assert len(server.sent) == 6 and len({key for _, key in server.sent}) == 1


def test_a_batch_in_progress_past_the_batch_timeout_stops_the_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    clock = _clock(monkeypatch)
    server.busy = 1_000
    path = _write(tmp_path / "store.jsonl", _plain(3))
    code, _, err = _import(capsys, path)
    assert code == 1 and "[IDEMPOTENT_IN_PROGRESS]" in err and "continue with: " in err
    # The batch is sent again until the batch timeout; past it, only the SDK's own waits
    # of the last call, a second each as the server's Retry-After asks.
    assert BATCH_TIMEOUT_S <= clock.now <= BATCH_TIMEOUT_S + DEFAULT_RETRY_POLICY.max_attempts - 1
    assert _checkpoint(path)["next_batch"] == 0
    server.busy = 0
    assert _import(capsys, path, "--resume")[0] == 0 and len(server.stored) == 3


@pytest.mark.parametrize("mode", [(), ("--dry-run",)], ids=["run", "dry run"])
@pytest.mark.parametrize("down", [True, False], ids=["unreachable", "500"])
def test_an_unreachable_server_or_a_500_ends_after_the_sdk_attempts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mode: tuple[str, ...],
    down: bool,
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    clock = _clock(monkeypatch)
    server.down = down
    if not down:
        server.refusal = (500, {"detail": {"code": "INTERNAL_ERROR", "message": "failed"}})
    code, _, _ = _import(capsys, _write(tmp_path / "store.jsonl", _plain(3)), *mode)
    attempts = DEFAULT_RETRY_POLICY.max_attempts
    assert (code, len(server.sent), len(clock.waits)) == (1, attempts, attempts - 1)


def test_a_checkpoint_that_cannot_be_written_stops_before_any_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(3))
    _kill_after(monkeypatch, -1, OSError(13, "Permission denied"))
    code, out, err = _import(capsys, path)
    assert (code, out, server.sent) == (2, "", [])
    assert (
        f"loom memory import: the checkpoint {path}.loom-import.json cannot be written "
        "(Permission denied): name another with --checkpoint"
    ) in err.splitlines()


def test_ignored_args_exit_1_before_the_checkpoint_records_the_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    server.extra = {"ignored_args": ["entries"]}
    path = _write(tmp_path / "store.jsonl", _plain(450))
    stored = "not applied by this server: entries; the server stored the batch without it"
    code, _, err = _import(capsys, path)
    assert code == 1 and stored in err.splitlines()
    assert "not applied by the server" not in err and "continue with" not in err
    # Within the key window, a resume sends the unrecorded batch again under its key and
    # gets the same answer.
    assert _checkpoint(path)["next_batch"] == 0
    code, _, err = _import(capsys, path, "--resume")
    assert code == 1 and stored in err.splitlines()
    assert len(server.sent) == 2 and len({key for _, key in server.sent}) == 1
    code, _, err = _import(capsys, path, "--dry-run")
    assert code == 1
    assert "not applied by this server: entries; try again after the upgrade" in err


def test_a_valid_to_is_stored_after_a_dry_run_of_its_first_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    rows = _ending(450)
    assert _import(capsys, _write(tmp_path / "store.jsonl", rows))[0] == 0
    (probe, _), *writes = server.sent
    assert probe["dry_run"] is True and probe["entries"] == writes[1][0]["entries"]
    assert [body.get("dry_run") for body, _ in writes] == [None] * 3
    for row in rows:
        stored = server.rows[import_key(row["value"])]
        assert stored.get("valid_to") == (
            "2030-01-01T00:00:00+00:00" if "valid_to" in row else None
        )


def _labelled(n: int) -> list[dict[str, Any]]:
    """`n` rows with tags, each from the 301st on declaring `labels: []`: the first batch
    that carries one is the second."""
    return [{**row, "labels": []} if i >= 300 else row for i, row in enumerate(_plain(n))]


def test_a_label_field_is_stored_after_a_dry_run_of_its_first_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    assert _import(capsys, _write(tmp_path / "store.jsonl", _labelled(450)))[0] == 0
    (probe, _), *writes = server.sent
    assert probe["dry_run"] is True and probe["entries"] == writes[1][0]["entries"]
    assert [body.get("dry_run") for body, _ in writes] == [None] * 3


def test_a_server_that_drops_a_label_field_stores_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    server.older = range(1_000)
    code, _, err = _import(capsys, _write(tmp_path / "store.jsonl", _labelled(450)))
    assert code == 1 and "not applied by this server: labels" in err
    assert all(body["dry_run"] for body, _ in server.sent) and not server.stored


def _varied(n: int) -> list[dict[str, Any]]:
    """`n` rows with tags, each with labels of its own in turn: none, `[]`, one namespace,
    two namespaces."""
    kinds: tuple[dict[str, Any], ...] = (
        {},
        {"labels": []},
        {"labels": ["eng"]},
        {"labels": ["eng", "ops"]},
    )
    return [{**row, **kinds[i % len(kinds)]} for i, row in enumerate(_plain(n))]


def _stored_once_with_their_labels(server: _Server, rows: list[dict[str, Any]]) -> None:
    assert len(server.stored) == len(rows) and set(server.stored.values()) == {1}
    for row in rows:
        assert server.rows[import_key(row["value"])].get("labels") == row.get("labels")


def test_each_row_of_a_batch_keeps_its_own_labels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the rows of one batch are sent under one label list, or a row's labels
    are dropped or given to another row."""
    rows = _varied(450)
    server = _wired(monkeypatch, tmp_path, _Server())
    assert _import(capsys, _write(tmp_path / "store.jsonl", rows))[0] == 0
    _stored_once_with_their_labels(server, rows)


def test_a_kill_after_a_commit_resumes_with_each_rows_labels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a resumed import sends labelled rows again without their labels, or
    stores a row of the batch it sends again twice."""
    rows = _varied(450)
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", rows)
    _kill_after(monkeypatch, 1)
    with pytest.raises(_Killed):
        _import(capsys, path)
    assert _checkpoint(path)["next_batch"] == 1
    assert _import(capsys, path, "--resume")[0] == 0
    _stored_once_with_their_labels(server, rows)
    assert _checkpoint(path)["complete"] is True


@pytest.mark.parametrize("mode", [(), ("--dry-run",)], ids=["run", "dry run"])
def test_a_server_that_drops_valid_to_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mode: tuple[str, ...],
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    server.older = range(1_000)
    path = _write(tmp_path / "store.jsonl", _ending(450))
    code, _, err = _import(capsys, path, *mode)
    assert code == 1
    assert "not applied by this server: valid_to; try again after the upgrade" in err.splitlines()
    assert "continue with" not in err
    assert all(body["dry_run"] for body, _ in server.sent) and not server.stored
    assert not Path(f"{path}.loom-import.json").exists()


def test_a_replica_that_drops_valid_to_stops_the_import_unrecorded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    # The dry run and the first batch reach this build; the second batch one a release behind.
    server.older = {2}
    path = _write(tmp_path / "store.jsonl", _ending(450))
    code, _, err = _import(capsys, path)
    assert code == 1
    stored = "not applied by this server: valid_to; the server stored the batch without it"
    assert stored in err.splitlines() and "continue with" not in err
    assert len(server.sent) == 3 and _checkpoint(path)["next_batch"] == 1
    # The second batch's rows from the 301st on sent a valid_to the server dropped.
    lines = ", ".join(map(str, range(301, 401)))
    checkpoint = f"{path}.loom-import.json"
    assert err.splitlines()[-2:] == [
        f"stored without valid_to: lines {lines}; once every server applies it, set each "
        "again with memory.set",
        f"to import the rest once every server applies it, delete the checkpoint {checkpoint} "
        "and run the import again: the rows already stored answer skipped",
    ]
    # The way on: the rows already stored answer skipped, and the rest are written.
    server.older = ()
    Path(checkpoint).unlink()
    code, out, _ = _import(capsys, path)
    assert code == 0 and "written 50" in out.splitlines()
    assert set(server.stored.values()) == {1} and len(server.stored) == 450


def test_a_replica_that_applies_labels_lists_the_rows_that_sent_the_field_it_dropped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a batch stored without `valid_to` alone lists the rows that sent only a
    label, which the replica applied: those are not to be set again."""
    server = _wired(monkeypatch, tmp_path, _Server())
    server.older, server.drops = {2}, ("valid_to",)
    end = {"valid_to": "2030-01-01T00:00:00Z"}
    rows = [
        {**row, "labels": []} if 300 <= i < 350 else {**row, **end} if i >= 350 else row
        for i, row in enumerate(_plain(450))
    ]
    code, _, err = _import(capsys, _write(tmp_path / "store.jsonl", rows))
    assert code == 1
    lines = ", ".join(map(str, range(351, 401)))
    assert err.splitlines()[-2] == (
        f"stored without valid_to: lines {lines}; once every server applies it, set each "
        "again with memory.set"
    )


def test_a_viewer_is_refused_and_the_checkpoint_does_not_advance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    server.refusal = (403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "writer required"}})
    path = _write(tmp_path / "store.jsonl", _plain(3))
    code, out, err = _import(capsys, path, "--json")
    assert code == 1 and json.loads(out)["complete"] is False
    assert "loom memory import: [AUTH_INSUFFICIENT] writer required" in err
    assert (
        f"continue with: loom memory import --namespace team --agent bot --file {path} "
        "--resume --org acme"
    ) in err.splitlines()
    assert _checkpoint(path)["next_batch"] == 0 and not server.stored
    server.refusal = None
    assert _import(capsys, path, "--resume")[0] == 0 and len(server.stored) == 3


def test_agent_is_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    path = _write(tmp_path / "store.jsonl", _plain(1))
    with pytest.raises(SystemExit) as refused:
        cli.main(["memory", "import", "--namespace", "team", "--file", str(path)])
    assert refused.value.code == 2 and not server.sent
    assert "--agent" in capsys.readouterr().err
