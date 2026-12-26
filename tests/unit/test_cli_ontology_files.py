"""`loom ontology apply`, `applied`, `starters`, `accept` and `retire` with a subtypes flag
against a fake server: the plan's rows, field lines, resolve flags and totals, the lines
after them, the apply of the plan's `expect`, the line an apply that recorded no version
prints, bare term names given their kind by a first plan, one retry after a 429, a refused
plan, the applied versions and what nothing recorded and nothing read print, a starter's
blocks, plan, sentences and usage errors, the in-memory applies' documents, `accept
--source`, and the exit codes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli
from loom.cli_apply import APPLY_HINT

from tests.unit.test_cli_curator import _wired

PLAN = "namespace.plan_ontology"
APPLY = "namespace.apply_ontology"
LIST = "namespace.list_ontology"
EXPORT = "namespace.export_ontology"
REGISTER = "namespace.register_ontology"
STARTERS = "namespace.list_ontology_starters"
ENGINEERING = "starter:engineering@1"
IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "run_id")
SHA = "a" * 64


def _row(kind: str, name: str, action: str, **fields: Any) -> dict[str, Any]:
    return {"kind": kind, "name": name, "action": action, "sha256": SHA, "fields": []} | fields


ADD = _row(
    "entity_type",
    "invoice",
    "add",
    consequence="Adds invoice; extraction offers it as an entity type.",
    type_delta=1,
)
CHANGE = _row(
    "entity_type",
    "customer",
    "change",
    consequence="Applies the file's usage notes; keeps Loom's alias client.",
    by="ann",
    at="2026-05-01T12:00:00Z",
    fields=[
        {"field": "usage_notes", "base": None, "loom": None, "file": "Excludes test accounts."}
    ],
)
SAME = _row("relation_verb", "owns", "same")
CONFLICT = _row(
    "entity_type",
    "deal",
    "conflict",
    cause="changed_in_loom",
    consequence="description changed in Loom and in the file.",
    fields=[{"field": "description", "base": "A", "loom": "B", "file": "C", "conflict": True}],
)
REFUSED = _row(
    "entity_type",
    "incident",
    "refused",
    refusal={
        "reason": "alias_taken",
        "field": "aliases",
        "text": "Not applied: its alias outage is already an alias of outage_report.",
    },
)


def _plan(*rows: dict[str, Any], **fields: Any) -> dict[str, Any]:
    expect = [
        {"kind": r["kind"], "name": r["name"], "sha256": r["sha256"]}
        for r in rows
        if r["action"] not in ("same", "kept", "untouched")
    ]
    return {
        "org": "acme",
        "namespace": "billing",
        "rows": list(rows),
        "totals": {},
        "plan_sha256": SHA,
        "expect": expect,
        "types_accepted": 3,
        "offered_per_input": 20,
    } | fields


class Server:
    """Plan answers `plans` in order, then `plan`; apply answers `applies` in order, then
    `applied` (or `refusal`); the list answers `listed`; export answers `exported`. Records
    each body sent."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.plan: dict[str, Any] = _plan(ADD, CHANGE, SAME)
        self.plans: list[httpx.Response] = []
        self.applies: list[httpx.Response] = []
        self.applied: dict[str, Any] = {}
        self.refusal: tuple[int, dict[str, Any]] | None = None
        self.listed: dict[str, Any] = {"entries": [], "files": []}
        self.exported: dict[str, Any] = {}
        self.terms: list[dict[str, Any]] = []
        self.starters: httpx.Response = httpx.Response(200, json={"starters": []})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        self.sent.append((op, {k: v for k, v in body.items() if k not in IDENTITY}))
        if op == PLAN:
            return self.plans.pop(0) if self.plans else httpx.Response(200, json=self.plan)
        if op == APPLY:
            if self.applies:
                return self.applies.pop(0)
            if self.refusal is not None:
                return httpx.Response(self.refusal[0], json=self.refusal[1])
            answer = self.applied or {**self.plan, "applied": {"written": 2, "skipped": []}}
            return httpx.Response(200, json=answer)
        if op == EXPORT:
            return httpx.Response(200, json=self.exported)
        if op == STARTERS:
            return self.starters
        if op == REGISTER:
            assert self.refusal is not None
            return httpx.Response(self.refusal[0], json=self.refusal[1])
        assert op == LIST
        if body.get("names"):
            wanted = set(body["names"])
            return httpx.Response(
                200, json={"entries": [t for t in self.terms if t["name"] in wanted]}
            )
        return httpx.Response(200, json=self.listed)

    def bodies(self, op: str) -> list[dict[str, Any]]:
        return [b for o, b in self.sent if o == op]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Server:
    return _wired(monkeypatch, tmp_path, Server())


@pytest.fixture
def ontology(tmp_path: Path) -> Path:
    path = tmp_path / "ontology.yaml"
    path.write_text("format: loom-ontology/1\nterms: []\n", encoding="utf-8")
    return path


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["ontology", *argv, "--org", "acme", "--namespace", "billing"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def test_a_dry_run_prints_the_rows_an_apply_changes_their_fields_and_the_totals(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, "apply", str(ontology))
    assert (code, err) == (0, "")
    lines = out.splitlines()
    assert lines[0].split() == ["ACTION", "KIND/NAME", "CONSEQUENCE"]
    assert lines[1].startswith("add     entity_type/invoice   Adds invoice;")
    assert lines[2].startswith("change  entity_type/customer  Applies the file's usage notes")
    assert lines[3].startswith("    usage_notes: loom - (ann, ") and lines[3].endswith(
        ' · file "Excludes test accounts."'
    )
    assert lines[4:] == ["Add 1 · Change 1 · Refused 0 · 1 same", APPLY_HINT]
    assert server.bodies(PLAN) == [
        {
            "document": ontology.read_text(encoding="utf-8"),
            "format": "yaml",
            "mode": "create_update",
            "prune": False,
            "retarget": False,
            "on_refusal": "stop",
            "status": "accepted",
        }
    ]
    assert server.bodies(APPLY) == []


def test_every_flag_reaches_the_plan_and_all_prints_the_unchanged_rows(
    server: Server, ontology: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base.yaml"
    base.write_text("format: loom-ontology/1\n", encoding="utf-8")
    argv = ["apply", str(ontology), "--base", str(base), "--prune", "--retarget", "--pending"]
    argv += ["--source", "acme/shop:ontology.yaml", "--commit", "3f2a1c9e4b7d", "--all"]
    argv += ["--skip-refused", "--only", "entity_type/customer"]
    code, out, _ = _run(capsys, *argv)
    assert code == 0 and "relation_verb/owns" in out
    sent = server.bodies(PLAN)[-1]
    assert sent["base"] == "format: loom-ontology/1\n"
    assert {k: sent[k] for k in ("prune", "retarget", "status", "on_refusal")} == {
        "prune": True,
        "retarget": True,
        "status": "pending",
        "on_refusal": "skip",
    }
    assert (sent["source"], sent["commit"]) == ("acme/shop:ontology.yaml", "3f2a1c9e4b7d")
    assert sent["only"] == [{"kind": "entity_type", "name": "customer"}]
    # with a base, each field line shows the base's value first
    assert "    usage_notes: base - · loom - (ann, " in out
    _run(capsys, "apply", str(ontology), "--create-only")
    assert server.bodies(PLAN)[-1]["mode"] == "create_only"


def test_a_json_file_and_json_on_standard_input_are_sent_as_json(
    server: Server,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "ontology.JSON"
    path.write_text("{}", encoding="utf-8")
    _run(capsys, "apply", str(path))
    assert server.bodies(PLAN)[-1]["format"] == "json"
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO('  {"format": "x"}'))
    _run(capsys, "apply", "-")
    assert (server.bodies(PLAN)[-1]["format"], server.bodies(PLAN)[-1]["document"]) == (
        "json",
        '  {"format": "x"}',
    )
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("format: loom-ontology/1\n"))
    _run(capsys, "apply", "-")
    assert server.bodies(PLAN)[-1]["format"] == "yaml"
    code, _, err = _run(capsys, "apply", str(tmp_path / "missing.yaml"))
    assert code == 2 and err.startswith("loom ontology apply: cannot read ")


def test_a_base_in_another_format_than_the_file_is_refused_before_any_call(
    server: Server, ontology: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base.json"
    base.write_text('{"format": "loom-ontology/1"}', encoding="utf-8")
    code, out, err = _run(capsys, "apply", str(ontology), "--base", str(base))
    assert (code, out) == (2, "")
    assert err == (
        f"loom ontology apply: --base {base} is json and {ontology} is yaml: "
        "give the base in the file's format\n"
    )
    assert server.bodies(PLAN) == []


@pytest.mark.parametrize(
    ("file", "base", "document", "fmt"),
    [
        ("ontology.json", "base.yaml", '{"format": "loom-ontology/1"}', "json"),
        ("ontology.yaml", "base.json", "format: loom-ontology/1\n", "yaml"),
    ],
)
def test_a_base_named_in_another_format_is_read_by_its_content(
    server: Server,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    file: str,
    base: str,
    document: str,
    fmt: str,
) -> None:
    """Fails when a base a job wrote under the other extension is refused although it holds
    the file's format, as `git show "$commit:ontology.json" > base.yaml` writes it."""
    (tmp_path / file).write_text(document, encoding="utf-8")
    (tmp_path / base).write_text(document, encoding="utf-8")
    code, _, err = _run(capsys, "apply", str(tmp_path / file), "--base", str(tmp_path / base))
    assert (code, err) == (0, "")
    sent = server.bodies(PLAN)[-1]
    assert (sent["format"], sent["base"]) == (fmt, document)


def test_the_lines_after_the_totals_say_what_bears_on_the_apply(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    applied = {"source": "s", "commit": "3f2a1c9e4b7d9a1b", "at": "2026-05-01T12:00:00Z"}
    server.plan = _plan(
        *[_row("entity_type", f"t{i}", "add", type_delta=1) for i in range(18)],
        scope_mismatch="This file was exported from acme/payments.",
        last_applied=applied | {"by": "ci-bot", "terms_written": 3},
        first_types="billing has no entity types yet: after this, extraction types entities.",
    )
    code, out, _ = _run(capsys, "apply", str(ontology), "--source", "s")
    lines = out.splitlines()
    assert code == 0
    assert lines[-6:-4] == [
        "Add 18 · Refused 0 · 0 same",
        "This file was exported from acme/payments.",
    ]
    assert lines[-4].startswith("Last applied 3f2a1c9e4b7d by ci-bot, ")
    assert lines[-3:] == [
        "billing has no entity types yet: after this, extraction types entities.",
        "After this, billing accepts 21 types; extraction offers 20 per input, those the "
        "input names first.",
        APPLY_HINT,
    ]
    server.plan = _plan(ADD, last_applied=None)
    _, out, _ = _run(capsys, "apply", str(ontology), "--source", "s")
    assert "No applied version of s in billing." in out.splitlines()
    assert not any(line.startswith("After this") for line in out.splitlines())
    server.plan = _plan(ADD, degraded=["namespace.plan_ontology: files_unread (TimeoutError)"])
    code, out, err = _run(capsys, "apply", str(ontology), "--source", "s")
    assert code == 0 and "No applied version" not in out
    assert err.splitlines()[0] == "Could not read the applied version of s."


def test_a_conflict_or_a_refusal_exits_1_and_names_the_flags_that_resolve_it(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.plan = _plan(CONFLICT, REFUSED, _row("relation_verb", "deal", "same"))
    code, out, _ = _run(capsys, "apply", str(ontology), "--apply")
    lines = out.splitlines()
    assert code == 1 and server.bodies(APPLY) == []
    assert lines[1].startswith("conflict  entity_type/deal      description changed")
    assert lines[2] == '    description: loom "B" · file "C"'
    # another row has the name, so the flags write KIND/NAME
    assert lines[3] == (
        "    resolve with --take-file entity_type/deal or --keep-loom entity_type/deal"
    )
    assert lines[4].startswith("refused   entity_type/incident  Not applied: its alias outage")
    assert lines[-1] == (
        "Not applied: resolve each conflict with --take-file or --keep-loom, and fix the "
        "refused terms or pass --skip-refused."
    )
    # --skip-refused leaves the refusal out of the exit, never the conflict
    server.plan = _plan(REFUSED, ADD)
    assert _run(capsys, "apply", str(ontology), "--skip-refused")[0] == 0
    server.plan = _plan(CONFLICT)
    assert _run(capsys, "apply", str(ontology), "--skip-refused")[0] == 1


def test_apply_sends_the_plans_expect_and_says_what_changed(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = {"field": "usage_notes", "result": "Excludes test accounts."}
    server.plan = _plan(ADD, CHANGE | {"fields": [notes]}, REFUSED)
    server.applied = {
        **server.plan,
        "applied": {"written": 2, "skipped": [{"kind": "entity_type", "name": "incident"}]},
    }
    code, out, err = _run(capsys, "apply", str(ontology), "--skip-refused", "--apply")
    assert (code, out) == (
        0,
        "Applied 2 changes. Extraction uses the new terms within a minute; 1 term with usage "
        "notes reaches agents in new sessions.\n",
    )
    assert err == "Skipped 1 refused: incident\n"
    plan, apply = server.bodies(PLAN)[-1], server.bodies(APPLY)[-1]
    assert apply == {**plan, "expect": server.plan["expect"]}
    code, out, err = _run(capsys, "apply", str(ontology), "--skip-refused", "--apply", "--json")
    assert (code, json.loads(out), err) == (0, server.applied, "Skipped 1 refused: incident\n")


def test_an_apply_with_a_source_says_when_it_recorded_no_version(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an apply that left terms out, and so recorded no version of --source, says
    nothing: the next run's --base is the version recorded before."""
    argv = ["apply", str(ontology), "--source", "acme/shop:ontology.yaml", "--apply"]
    server.applied = {**server.plan, "applied": {"written": 2, "skipped": [], "recorded": True}}
    assert _run(capsys, *argv)[::2] == (0, "")
    server.applied = {**server.plan, "applied": {"written": 1, "skipped": [], "recorded": False}}
    assert _run(capsys, *argv, "--only", "entity_type/invoice")[::2] == (
        0,
        "Not recorded as the applied version of acme/shop:ontology.yaml: this apply left "
        "terms out, so the version recorded before stays the base.\n",
    )


def test_an_apply_that_writes_nothing_and_one_without_adds_say_so(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.plan = _plan(SAME)
    server.applied = {**server.plan, "applied": {"written": 0, "skipped": []}}
    assert _run(capsys, "apply", str(ontology), "--apply")[1] == (
        "Nothing to change: every term in the file matches billing.\n"
    )
    server.plan = _plan(_row("entity_type", "deal", "retire"))
    server.applied = {**server.plan, "applied": {"written": 1, "skipped": []}}
    assert _run(capsys, "apply", str(ontology), "--apply")[1] == "Applied 1 change.\n"
    code, out, _ = _run(capsys, "apply", str(ontology), "--apply", "--json")
    assert (code, json.loads(out)["applied"]) == (0, {"written": 1, "skipped": []})


def test_a_bare_name_takes_its_kind_from_a_first_plan_and_the_later_flag_wins(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.plan = _plan(CONFLICT, ADD)
    argv = ["apply", str(ontology), "--take-file", "deal", "--keep-loom", "entity_type/invoice"]
    code, _, _ = _run(capsys, *argv, "--keep-loom", "deal", "--only", "invoice")
    first, second = server.bodies(PLAN)
    # the first plan sends the terms with a kind, and no bare name
    assert first["keep_loom"] == [{"kind": "entity_type", "name": "invoice"}]
    assert "take_file" not in first and "only" not in first
    assert "take_file" not in second
    assert second["keep_loom"] == [
        {"kind": "entity_type", "name": "deal"},
        {"kind": "entity_type", "name": "invoice"},
    ]
    assert second["only"] == [{"kind": "entity_type", "name": "invoice"}]
    assert code == 1  # the fake's conflict stays


def test_a_bare_name_with_two_kinds_or_no_row_is_a_usage_error(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.plan = _plan(CONFLICT, _row("relation_verb", "deal", "same"))
    assert _run(capsys, "apply", str(ontology), "--take-file", "deal") == (
        2,
        "",
        "loom ontology apply: deal names an entity type and a relation; write KIND/NAME\n",
    )
    assert _run(capsys, "apply", str(ontology), "--only", "nothing") == (
        2,
        "",
        "loom ontology apply: no term nothing in this plan; write KIND/NAME\n",
    )


def test_a_429_waits_and_retries_once_then_stops(
    server: Server,
    ontology: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    monkeypatch.setattr("loom.cli_ontology.asyncio.sleep", sleep)
    limited = httpx.Response(
        429,
        headers={"Retry-After": "3"},
        json={"detail": {"code": "RATE_LIMITED", "retry_after_s": 3}},
    )
    server.plans = [limited]
    assert _run(capsys, "apply", str(ontology))[0] == 0
    assert waits == [3.0]
    busy = {"detail": {"code": "OVERLOADED", "reason": "parse_busy", "retry_after_s": 2}}
    server.plans = [httpx.Response(503, headers={"Retry-After": "2"}, json=busy)] * 2
    assert _run(capsys, "apply", str(ontology)) == (
        1,
        "",
        "loom ontology apply: Too many file checks in billing right now; try again in 2 s\n",
    )


def test_an_apply_another_save_holds_off_retries_once_after_a_second_then_stops(
    server: Server,
    ontology: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    monkeypatch.setattr("loom.cli_ontology.asyncio.sleep", sleep)
    held = {"detail": {"code": "OVERLOADED", "retry_after_s": 1}}
    server.applies = [httpx.Response(503, headers={"Retry-After": "1"}, json=held)]
    assert _run(capsys, "apply", str(ontology), "--apply")[0] == 0
    assert waits == [1.0] and [op for op, _ in server.sent].count(APPLY) == 2
    server.applies = [httpx.Response(503, headers={"Retry-After": "1"}, json=held)] * 2
    assert _run(capsys, "apply", str(ontology), "--apply") == (
        1,
        "",
        "loom ontology apply: Another change to billing's vocabulary is being saved; try "
        "again shortly. Nothing was changed.\n",
    )
    # an unfinished rollout is no claim another save holds: it is not sent again
    rollout = {"detail": {"code": "OVERLOADED", "reason": "rollout_incomplete"}}
    server.applies = [httpx.Response(503, json=rollout)]
    sent = len(server.sent)
    assert _run(capsys, "apply", str(ontology), "--apply")[0] == 1
    assert [op for op, _ in server.sent[sent:]] == [PLAN, APPLY]


def test_a_refused_apply_prints_its_rows_in_the_cli_words(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    moved = CONFLICT | {"cause": "changed_since_preview"}
    text = (
        "Not applied: 1 conflict unresolved; nothing was written. Resolve each conflict with "
        'take_file or keep_loom, and fix the refused terms or send on_refusal: "skip".'
    )
    detail = {"code": "VALIDATION_FAILED", "reason": "plan_refused", "message": text}
    server.refusal = (422, {"detail": detail | {"rows": [moved, SAME]}})
    code, out, err = _run(capsys, "apply", str(ontology), "--apply")
    assert code == 1
    assert out.splitlines()[1].startswith("conflict  entity_type/deal")
    assert err == (
        "loom ontology apply: 1 conflict unresolved; nothing was written: resolve each "
        "conflict with --take-file or --keep-loom, and fix the refused terms or pass "
        "--skip-refused\n"
    )


def test_an_older_server_is_named(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server.plans = [httpx.Response(404, json={"detail": {"code": "UNKNOWN_OP"}})]
    assert _run(capsys, "apply", str(ontology)) == (
        1,
        "",
        "loom ontology apply: this server does not support ontology files yet; try again "
        "after the upgrade\n",
    )


FILE = {
    "source": "acme/shop:ontology.yaml",
    "commit": "3f2a1c9e4b7d9a1b2c3d",
    "at": "2026-05-01T12:00:00Z",
    "by": "ci-bot",
    "terms_written": 3,
}


def test_applied_prints_each_file_and_its_json(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.listed = {"entries": [], "files": [FILE], "files_truncated": True}
    code, out, err = _run(capsys, "applied")
    assert code == 0
    assert out.splitlines()[0].split() == ["SOURCE", "COMMIT", "AT", "BY"]
    assert out.splitlines()[1].split()[:2] == ["acme/shop:ontology.yaml", "3f2a1c9e4b7d"]
    assert out.splitlines()[1].split()[-1] == "ci-bot"
    assert err == "Showing the 100 latest; name one with --source.\n"
    assert server.bodies(LIST)[-1] == {}
    code, out, err = _run(capsys, "applied", "--source", FILE["source"], "--json")
    assert (code, json.loads(out), err) == (0, FILE, "")
    assert server.bodies(LIST)[-1] == {"files_source": FILE["source"]}


def test_applied_prints_the_answer_s_other_notes_after_it(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.listed = {"files": [FILE], "degraded": ["identity: repo_gate_unverified"]}
    code, out, err = _run(capsys, "applied", "--json")
    assert (code, json.loads(out), err) == (0, [FILE], "degraded: identity: repo_gate_unverified\n")


def test_applied_with_nothing_recorded_exits_0_and_json_prints_null(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(capsys, "applied", "--source", "s", "--json") == (0, "null\n", "")
    assert _run(capsys, "applied", "--source", "s") == (
        0,
        "No applied version of s in billing.\n",
        "",
    )
    assert _run(capsys, "applied") == (0, "No applied file in billing.\n", "")
    assert _run(capsys, "applied", "--json") == (0, "[]\n", "")


@pytest.mark.parametrize(
    "answer",
    [
        {"files": [], "degraded": ["namespace.list_ontology: files_unread (TimeoutError: x)"]},
        {"files": [], "ignored_args": ["files_source"]},
        {"entries": []},
    ],
)
@pytest.mark.parametrize("json_out", [False, True])
def test_applied_exits_1_when_nothing_was_read(
    server: Server, capsys: pytest.CaptureFixture[str], answer: dict[str, Any], json_out: bool
) -> None:
    server.listed = answer
    code, out, err = _run(capsys, "applied", "--source", "s", *(["--json"] if json_out else []))
    assert (code, out) == (1, "")
    if "degraded" in answer:
        assert err == (
            "loom ontology applied: could not read the applied versions in billing; nothing "
            "was decided, run it again\n"
        )
    else:
        # an older server's answer: the client's own line for an ignored field, or none
        assert err.endswith("try again after the upgrade\n")


def _type(name: str, status: str = "accepted", **fields: Any) -> dict[str, Any]:
    return {"kind": "entity_type", "name": name, "status": status, **fields}


def _exported(*terms: dict[str, Any]) -> dict[str, Any]:
    doc = {"format": "loom-ontology/1", "scope": {"org": "acme", "namespace": "billing"}}
    return {"document": json.dumps({**doc, "terms": list(terms)}), "format": "json", "terms": 1}


def _listed(*terms: dict[str, Any]) -> list[dict[str, Any]]:
    return [t | {"origin": "namespace", "sha256": SHA, "aliases": []} for t in terms]


def test_accept_applies_the_pending_terms_together_keeping_their_source(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    service = _type("service", "pending", description="A deployable unit.")
    micro = _type("microservice", "pending", parent_type="service")
    server.terms = _listed(service, micro)
    server.exported = _exported(service, micro, _type("customer"))
    server.plan = _plan(
        _row("entity_type", "service", "change"), _row("entity_type", "microservice", "change")
    )
    code, out, _ = _run(capsys, "accept", "service", "microservice")
    assert code == 0 and out.splitlines()[-1] == APPLY_HINT
    sent = server.bodies(PLAN)[-1]
    assert (sent["format"], sent["keep_source"]) == ("json", True)
    assert "source" not in sent and "commit" not in sent
    assert sent["only"] == [
        {"kind": "entity_type", "name": "service"},
        {"kind": "entity_type", "name": "microservice"},
    ]
    assert json.loads(sent["document"])["terms"] == [
        service | {"status": "accepted"},
        micro | {"status": "accepted"},
    ]
    code, out, _ = _run(capsys, "accept", "service", "microservice", "--apply")
    assert (code, out) == (0, "Accepted service and microservice.\n")
    assert server.bodies(APPLY)[-1]["keep_source"] is True


def test_accept_of_nothing_pending_or_an_unknown_name_sends_no_plan(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.terms = _listed(_type("customer"))
    server.exported = _exported(_type("customer"))
    assert _run(capsys, "accept", "customer") == (
        0,
        "",
        "loom ontology accept: customer: nothing pending to accept\n",
    )
    assert _run(capsys, "accept", "nobody")[0] == 1
    assert server.bodies(PLAN) == []


def test_retire_with_subtypes_retires_every_live_type_below_it(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    service, micro = _type("service"), _type("microservice", parent_type="service")
    edge = _type("edge_service", "pending", parent_type="microservice")
    gone = _type("old_service", "retired", parent_type="service")
    server.terms = _listed(service)
    server.exported = _exported(service, micro, edge, gone)
    server.plan = _plan(_row("entity_type", "service", "retire"))
    code, out, _ = _run(capsys, "retire", "service", "--with-subtypes")
    assert code == 0 and out.splitlines()[-1] == APPLY_HINT
    sent = server.bodies(PLAN)[-1]
    terms = json.loads(sent["document"])["terms"]
    assert sorted(t["name"] for t in terms) == ["edge_service", "microservice", "service"]
    assert {t["status"] for t in terms} == {"retired"}
    assert sent["keep_source"] is True and "source" not in sent
    code, out, _ = _run(capsys, "retire", "service", "--with-subtypes", "--apply")
    assert (code, out) == (0, "Retired service and its 2 subtypes.\n")


def test_retire_detach_subtypes_makes_them_top_level_then_retires(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    service = _type("service")
    micro = _type("microservice", parent_type="service", description="Small.")
    checkout = _type("checkout_service", parent_type="service")
    server.terms = _listed(service)
    server.exported = _exported(service, micro, checkout)
    server.plan = _plan(_row("entity_type", "service", "retire"))
    code, out, _ = _run(capsys, "retire", "service", "--detach-subtypes", "--apply")
    assert (code, out) == (
        0,
        "Retired service; checkout_service and microservice are top-level now.\n",
    )
    terms = json.loads(server.bodies(APPLY)[-1]["document"])["terms"]
    assert terms == [
        _type("checkout_service"),
        _type("microservice", description="Small."),
        service | {"status": "retired"},
    ]
    server.terms = _listed(_type("owns") | {"kind": "relation_verb"})
    assert _run(capsys, "retire", "owns", "--detach-subtypes")[0] == 2


def test_a_retire_refused_for_its_subtypes_names_both_commands(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.terms = _listed(_type("service"))
    text = "Not registered: service is the parent type of microservice; choose another ..."
    detail = {"code": "VALIDATION_FAILED", "reason": "type_has_children", "message": text}
    server.refusal = (422, {"detail": detail | {"children": ["microservice"]}})
    code, _, err = _run(capsys, "retire", "service", "--apply")
    assert code == 1
    assert (
        "retire them with it, `loom ontology retire service --with-subtypes --apply --org "
        "acme --namespace billing`, or make them top-level first, `loom ontology retire "
        "service --detach-subtypes --apply --org acme --namespace billing`"
    ) in err


def test_a_pending_parent_type_refusal_names_the_accept_of_both(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.terms = _listed(_type("microservice", "pending", parent_type="service"))
    text = "Not registered: microservice's parent type service is pending; accept service first."
    detail = {"code": "VALIDATION_FAILED", "reason": "parent_type_pending", "message": text}
    server.refusal = (422, {"detail": detail | {"parent": "service", "field": "parent_type"}})
    code, _, err = _run(capsys, "set", "microservice", "--status", "accepted", "--apply")
    assert code == 1
    assert (
        "accept both with `loom ontology accept service microservice --apply --org acme "
        "--namespace billing`"
    ) in err


def test_accept_refused_for_a_pending_parent_names_the_accept_of_both(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    micro = _type("microservice", "pending", parent_type="service")
    server.terms = _listed(micro)
    server.exported = _exported(_type("service", "pending"), micro)
    refusal = {
        "reason": "parent_type_pending",
        "field": "parent_type",
        "text": "Not applied: microservice's parent type service is pending; accept service first.",
    }
    server.plan = _plan(_row("entity_type", "microservice", "refused", refusal=refusal))
    code, out, _ = _run(capsys, "accept", "microservice", "--apply")
    assert code == 1 and server.bodies(APPLY) == []
    assert out.splitlines()[-2:] == [
        "    accept both with `loom ontology accept service microservice --apply --org acme "
        "--namespace billing`",
        "Nothing was changed.",
    ]


def test_a_type_with_no_live_subtypes_retires_alone_and_a_retired_one_is_left(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.terms = _listed(_type("service"))
    server.exported = _exported(_type("service"))
    server.plan = _plan(_row("entity_type", "service", "retire"))
    assert _run(capsys, "retire", "service", "--with-subtypes", "--apply")[1] == (
        "Retired service.\n"
    )
    assert json.loads(server.bodies(APPLY)[-1]["document"])["terms"] == [
        _type("service", "retired")
    ]
    server.terms = _listed(_type("service", "tombstoned"))
    server.exported = _exported(_type("service", "retired"))
    assert _run(capsys, "retire", "service", "--detach-subtypes")[0] == 0
    assert len(server.bodies(PLAN)) == 1


def _starter_term(name: str, kind: str = "entity_type") -> dict[str, Any]:
    return {"kind": kind, "name": name, "description": "", "aliases": [], "follow": ""}


def test_starters_prints_one_block_per_starter_its_names_wrapped(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    names = [f"term_number_{i:02d}" for i in range(8)]
    answer = {
        "starters": [
            {
                "name": "engineering",
                "version": 1,
                "latest": 1,
                "title": "Engineering",
                "summary": "Services and teams",
                "terms": [_starter_term(n) for n in names],
            },
            {
                "name": "customer",
                "version": 1,
                "latest": 1,
                "title": "Customer",
                "summary": "Accounts",
                "terms": [_starter_term("account")],
            },
        ]
    }
    server.starters = httpx.Response(200, json=answer)
    code, out, err = _run(capsys, "starters")
    assert (code, err) == (0, "")
    assert out == (
        "engineering@1  Engineering  8 terms\n"
        "Services and teams\n"
        + ", ".join(names[:6])
        + ",\n"
        + ", ".join(names[6:])
        + "\n\ncustomer@1  Customer  1 term\nAccounts\naccount\n"
    )
    assert max(len(line) for line in out.splitlines()) <= 100
    code, out, _ = _run(capsys, "starters", "--json")
    assert (code, json.loads(out)) == (0, answer)
    server.starters = httpx.Response(404, json={"detail": {"code": "UNKNOWN_OP"}})
    assert _run(capsys, "starters") == (
        1,
        "",
        "loom ontology starters: this server does not support starter vocabularies yet; try "
        "again after the upgrade\n",
    )


def _starter_plan(*rows: dict[str, Any]) -> dict[str, Any]:
    return _plan(*rows, version="engineering@1")


def test_apply_starter_plans_the_starter_and_names_its_version(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    kept = _row("entity_type", "team", "kept")
    # `only` leaves the refused term out of the second plan
    server.plans = [httpx.Response(200, json=_starter_plan(ADD, kept, REFUSED))]
    server.plan = _starter_plan(ADD, kept, _row("entity_type", "incident", "untouched"))
    code, out, _ = _run(capsys, "apply", "--starter", "engineering", "--only", "invoice")
    assert code == 0
    assert out.splitlines()[-2:] == ["Starter vocabulary engineering@1.", APPLY_HINT]
    first, second = server.bodies(PLAN)
    assert first == {"starter": "engineering", "on_refusal": "stop", "status": "accepted"}
    assert second["only"] == [{"kind": "entity_type", "name": "invoice"}]


def test_a_starter_s_apply_says_when_extraction_uses_its_terms_or_how_to_accept_them(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.plan = _starter_plan(ADD)
    server.applied = {**server.plan, "applied": {"written": 11, "skipped": []}}
    assert _run(capsys, "apply", "--starter", "engineering", "--apply")[:2] == (
        0,
        "Added 11 terms from engineering@1. Extraction uses them within a minute; agents are "
        "told nothing new until a term has usage notes.\n",
    )
    follow = [{"field": "layer", "result": "follow"}, {"field": "memory_facts", "result": True}]
    server.plan = _starter_plan(ADD, _row("relation_verb", "caused_by", "add", fields=follow))
    server.applied = {**server.plan, "applied": {"written": 2, "skipped": []}}
    code, out, _ = _run(capsys, "apply", "--starter", "engineering", "--pending", "--apply")
    accept = (
        "`loom ontology accept --source starter:engineering@1 --apply --org acme --namespace "
        "billing`.\n"
    )
    assert (code, out) == (
        0,
        f"Added 2 terms from engineering@1. 1 of them is pending; accept it with {accept}",
    )
    assert server.bodies(PLAN)[-1]["status"] == "pending"
    # the pronoun follows the count: one term written, or several pending
    server.plan = _starter_plan(ADD)
    server.applied = {**server.plan, "applied": {"written": 1, "skipped": []}}
    assert _run(capsys, "apply", "--starter", "engineering", "--pending", "--apply")[1] == (
        f"Added 1 term from engineering@1. It is pending; accept it with {accept}"
    )
    server.plan = _starter_plan(ADD, _row("entity_type", "team", "add"))
    server.applied = {**server.plan, "applied": {"written": 2, "skipped": []}}
    assert _run(capsys, "apply", "--starter", "engineering", "--pending", "--apply")[1] == (
        f"Added 2 terms from engineering@1. 2 of them are pending; accept them with {accept}"
    )
    server.applied = {**server.plan, "applied": {"written": 0, "skipped": []}}
    assert _run(capsys, "apply", "--starter", "engineering", "--apply")[1] == (
        "Nothing to add: billing holds every term of engineering@1.\n"
    )


def test_a_starter_s_apply_sends_the_version_its_plan_previewed(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the apply sends the bare name again, which a server of another build may
    resolve to another version than the plan's."""
    server.plan = _starter_plan(ADD)
    assert _run(capsys, "apply", "--starter", "engineering", "--apply")[0] == 0
    sent = [b["starter"] for b in (*server.bodies(PLAN), *server.bodies(APPLY))]
    assert sent == ["engineering", "engineering@1"]


def test_a_busy_starter_plan_is_said_as_vocabulary_checks(
    server: Server, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a starter's busy plan names a file, which a starter has none of."""

    async def sleep(s: float) -> None:
        pass

    monkeypatch.setattr("loom.cli_ontology.asyncio.sleep", sleep)
    limited = {"detail": {"code": "RATE_LIMITED", "retry_after_s": 3}}
    # more 429s than the client's pacing and the command's one retry send
    server.plans = [httpx.Response(429, headers={"Retry-After": "3"}, json=limited)] * 50
    assert _run(capsys, "apply", "--starter", "engineering") == (
        1,
        "",
        "loom ontology apply: Too many vocabulary checks in billing right now; try again in 3 s\n",
    )


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        ([], "give FILE or --starter"),
        (["FILE", "--starter", "engineering"], "give FILE or --starter, not both"),
        (
            ["--starter", "engineering", "--base", "b.yaml", "--prune"],
            "--starter only adds the terms billing does not hold; leave out --base and --prune",
        ),
        (
            ["--starter", "engineering", "--source", "x", "--commit", "3f2a1c9"],
            "--starter only adds the terms billing does not hold; leave out --source and --commit",
        ),
    ],
)
def test_apply_without_one_of_file_and_starter_or_with_a_file_s_flags_is_a_usage_error(
    server: Server, ontology: Path, capsys: pytest.CaptureFixture[str], argv: list[str], said: str
) -> None:
    argv = [str(ontology) if a == "FILE" else a for a in argv]
    assert _run(capsys, "apply", *argv) == (2, "", f"loom ontology apply: {said}\n")
    assert server.sent == []


def test_a_starter_written_otherwise_is_refused_by_the_parser(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        _run(capsys, "apply", "--starter", "Engineering")
    assert stopped.value.code == 2
    assert "is not NAME or NAME@VERSION" in capsys.readouterr().err
    assert server.sent == []


@pytest.mark.parametrize("op", [PLAN, APPLY])
def test_a_server_without_starters_is_named(
    server: Server, capsys: pytest.CaptureFixture[str], op: str
) -> None:
    """Fails when a server a release behind, which requires a document, is said to refuse
    the starter itself, also when only the apply reaches one."""
    missing = {"type": "missing", "loc": ["body", "document"], "msg": "Field required"}
    detail = {"code": "VALIDATION_FAILED", "message": "invalid", "errors": [missing]}
    refusal = [httpx.Response(422, json={"detail": detail})]
    if op == PLAN:
        server.plans = refusal
    else:
        server.plan = _starter_plan(ADD)
        server.applies = refusal
    assert _run(capsys, "apply", "--starter", "engineering", "--apply") == (
        1,
        "",
        "loom ontology apply: this server does not support starter vocabularies yet; try "
        "again after the upgrade\n",
    )
    assert server.sent[-1][0] == op


def test_accept_source_accepts_every_pending_term_from_that_source(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    team, incident = _type("team", "pending"), _type("incident", "pending")
    server.listed = {
        "entries": [
            *_listed(team | {"source": ENGINEERING}, incident | {"source": ENGINEERING}),
            *_listed(_type("deal", "pending", source="file:acme/shop:ontology.yaml")),
        ]
    }
    server.exported = _exported(team, incident, _type("deal", "pending"))
    server.plan = _plan(
        _row("entity_type", "team", "change"), _row("entity_type", "incident", "change")
    )
    code, out, _ = _run(capsys, "accept", "--source", ENGINEERING, "--apply")
    assert (code, out) == (0, "Accepted 2 terms from engineering@1.\n")
    assert server.bodies(LIST)[-1] == {"status": "pending"}
    sent = server.bodies(APPLY)[-1]
    assert sent["keep_source"] is True
    assert sent["only"] == [
        {"kind": "entity_type", "name": "team"},
        {"kind": "entity_type", "name": "incident"},
    ]
    assert json.loads(sent["document"])["terms"] == [
        team | {"status": "accepted"},
        incident | {"status": "accepted"},
    ]


def test_accept_source_with_nothing_pending_or_with_names_sends_no_plan(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    server.exported = _exported(_type("team"))
    assert _run(capsys, "accept", "--source", ENGINEERING) == (
        0,
        "",
        "loom ontology accept: no pending term from starter:engineering@1 in billing; nothing "
        "to accept\n",
    )
    assert _run(capsys, "accept", "team", "--source", ENGINEERING) == (
        2,
        "",
        "loom ontology accept: give pending terms or --source, not both\n",
    )
    assert _run(capsys, "accept")[::2] == (
        2,
        "loom ontology accept: give pending terms or --source\n",
    )
    # --kind narrows NAME: beside --source it would be ignored
    assert _run(capsys, "accept", "--source", ENGINEERING, "--kind", "entity_type") == (
        2,
        "",
        "loom ontology accept: --source accepts every pending term from starter:engineering@1; "
        "leave out --kind\n",
    )
    assert server.bodies(PLAN) == []


def test_accept_source_of_a_starter_without_its_version_is_a_usage_error(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    # Every term a starter adds records `starter:<name>@<version>`: a bare name matches none.
    assert _run(capsys, "accept", "--source", "starter:engineering", "--apply") == (
        2,
        "",
        "loom ontology accept: --source starter:engineering names no version; give the one "
        "its terms record, such as starter:engineering@1\n",
    )
    assert server.sent == []
