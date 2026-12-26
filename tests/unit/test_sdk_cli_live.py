"""`loom live` over a scripted server: the op and body each `loom live source` subcommand
sends, the lines it prints for an answer and the commands it prints, which the parser
reads back; `loom live query`'s one request, its estimate, rows, refusals and cut; the
mixed-version answers; and the wire names the commands read, held to the generated ops."""

from __future__ import annotations

import io
import json
import re
import sys
import typing
from pathlib import Path
from typing import Any

import pytest
from loom import cli, cli_live, ops
from loom.cli_output import NOT_APPLIED_LINE, THEN_RETRY, stored_without

from server.cli.login import SDK_COMMANDS
from server.live.api.models_sources import LiveSourceAddInput, LiveSourceRotateInput
from server.operations.base import CREDENTIAL
from server.transport import mcp_op
from tests.unit.cli_commands import parsed
from tests.unit.cli_notes import NOTED, NOTES
from tests.unit.docs_cli import ScriptedServer, Wire, wiring

ADDRESS = "analytics/events/errors_by_service"
DIGEST = "d" * 64
FAILED = {
    "item": 7,
    "code": "grants",
    "ok": False,
    "sentence": "The user holds a grant beyond SELECT.",
    "statement": "REVOKE INSERT ON *.* FROM loom_reader",
    "subject": "INSERT ON *.*",
}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    return wiring(monkeypatch, tmp_path)


def _row(**over: Any) -> dict[str, Any]:
    return {
        "name": "events",
        "source_id": "src_1",
        "engine": "clickhouse",
        "credential_mode": "service",
        "generation": 1,
        "check_state": "ready",
        "serving": "ready",
        **over,
    }


def _live(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """Run `loom live <args>` in org acme; its exit code, output and error."""
    try:
        code = cli.main(["live", *args, "--org", "acme"])
    except SystemExit as e:
        code = int(e.code or 0)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _source(capsys: pytest.CaptureFixture[str], verb: str, *args: str) -> tuple[int, str, str]:
    named = () if verb == "list" else ("--name", "events")
    return _live(capsys, "source", verb, "--namespace", "analytics", *named, *args)


def _sent(server: ScriptedServer, op: str) -> list[dict[str, Any]]:
    """The bodies sent to `op`, less the identity every call carries."""
    identity = {"org", "namespace", "agent", "user_id", "session_id", "run_id"}
    return [{k: v for k, v in b.items() if k not in identity} for b in server.sent(op)]


def _call(**over: Any) -> dict[str, Any]:
    return {
        "id": "c0",
        "op": ADDRESS,
        "status": "ok",
        "columns": [["service", "String"], ["n", "UInt64"]],
        "rows": [{"service": "checkout", "n": 12}, {"service": "search\nv2", "n": 3}],
        "row_count": 2,
        "estimate": {"rows": 8192, "marks": 1, "parts": 1, "ceiling": 1000000, "estimable": True},
        **over,
    }


def _answer(*calls: dict[str, Any], **over: Any) -> dict[str, Any]:
    return {"request_id": "req_1", "calls": list(calls), **over}


# ---- loom live source ----


def test_each_source_subcommand_sends_its_op_and_body(
    wired: Wire, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"operations": []}), encoding="utf-8")
    server = wired(
        ScriptedServer(
            live_source_add=[_row(), _row()],
            live_source_set_spec=[{"name": "events", "digest": DIGEST, "state": "unchanged"}],
            live_source_approve=[_row()],
            live_source_check=[_row()],
            live_source_list=[{"sources": []}],
            live_source_remove=[
                {"removed": False, "dry_run": True, "name": "events", "summary": ""}
            ],
        )
    )
    assert (
        _source(capsys, "add", "--engine", "clickhouse", "host=db.example.com", "port:=9440")[0]
        == 0
    )
    assert _source(capsys, "add", "limits:={}")[0] == 0
    assert _source(capsys, "set-spec", "--spec-file", str(spec))[0] == 0
    assert _source(capsys, "approve", "--digest", DIGEST)[0] == 0
    assert _source(capsys, "check")[0] == 0
    assert _source(capsys, "list", "limit:=5")[0] == 0
    assert _source(capsys, "remove")[0] == 1
    assert _sent(server, "live.source.add") == [
        {"name": "events", "engine": "clickhouse", "host": "db.example.com", "port": 9440},
        {"name": "events", "limits": {}},
    ]
    assert _sent(server, "live.source.set_spec") == [{"name": "events", "spec": {"operations": []}}]
    assert _sent(server, "live.source.approve") == [{"name": "events", "digest": DIGEST}]
    assert _sent(server, "live.source.check") == [{"name": "events"}]
    assert _sent(server, "live.source.list") == [{"limit": 5}]
    assert _sent(server, "live.source.remove") == [{"name": "events"}]


def test_a_flag_and_a_field_for_one_name_or_a_bad_spec_file_exit_2(
    wired: Wire, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = wired(ScriptedServer())
    listed = tmp_path / "list.json"
    listed.write_text("[]", encoding="utf-8")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert _source(capsys, "add", "--engine", "clickhouse", "engine=clickhouse")[0] == 2
    code, _, err = _source(capsys, "set-spec", "--spec-file", str(listed))
    assert code == 2 and "not a JSON object" in err
    code, _, err = _source(capsys, "set-spec", "--spec-file", str(broken))
    assert code == 2 and "not JSON" in err
    assert _source(capsys, "set-spec", "--spec-file", str(tmp_path / "missing"))[0] == 2
    assert _source(capsys, "approve", "--digest", DIGEST, "name=x")[0] == 2
    # --spec-file - reads standard input, so a token is refused before it reads it.
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    code, _, err = _source(capsys, "set-spec", "--spec-file", "-", "spec:=@-")
    assert code == 2 and "standard input can be read once" in err
    assert sys.stdin.read() == "{}"
    assert server.bodies == {}


def test_mapped_add_reads_no_credential(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mapped add sends a credential, or reads the variable or standard input a
    credential option names before refusing it."""
    server = wired(ScriptedServer(live_source_add=[_row(engine="mapped")]))
    worker = "83d061b4-2542-4db7-adc0-4b81b3280c08"
    fields = (f"worker_id={worker}", f"profile_digest={DIGEST}")
    assert _source(capsys, "add", "--engine", "mapped", *fields)[0] == 0
    assert _sent(server, "live.source.add") == [
        {"name": "events", "engine": "mapped", "worker_id": worker, "profile_digest": DIGEST}
    ]

    def unread(*_: Any, **__: Any) -> str:
        raise AssertionError("the credential was read")

    monkeypatch.setattr(cli_live, "read_secret", unread)
    monkeypatch.setenv("LIVE_SECRET", "s3cret-value")
    monkeypatch.setattr("sys.stdin", io.StringIO("s3cret-value"))
    for named in (
        ("--engine", "mapped", "--credential-env", "LIVE_SECRET", *fields),
        ("--engine", "mapped", "--credential-file", "-", *fields),
        ("--credential-env", "LIVE_SECRET", "engine=mapped", *fields),
    ):
        code, _, err = _source(capsys, "add", *named)
        assert code == 2
        assert err == (
            "loom live source add: mapped sources hold no credential in Loom; nothing was sent\n"
        )
    assert sys.stdin.read() == "s3cret-value"
    assert len(server.sent("live.source.add")) == 1


def test_set_spec_sends_the_posts_the_admin_attests(
    wired: Wire, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"live_ops": []}), encoding="utf-8")
    server = wired(
        ScriptedServer(
            live_source_set_spec=[{"name": "events", "digest": DIGEST, "state": "unchanged"}]
        )
    )
    assert (
        _source(capsys, "set-spec", "--spec-file", str(spec), 'attest_read_posts:=["op_a"]')[0] == 0
    )
    assert _sent(server, "live.source.set_spec") == [
        {"name": "events", "spec": {"live_ops": []}, "attest_read_posts": ["op_a"]}
    ]


def test_check_prints_each_failed_check_and_exits_1_while_one_fails(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    passed = {**FAILED, "item": 1, "code": "host", "ok": True, "sentence": "The host answers."}
    wired(
        ScriptedServer(
            live_source_check=[
                _row(check_state="refused", serving="refused", checks=[passed, FAILED]),
                _row(checks=[passed]),
                _row(checks=None),
                _row(serving="stale", check_expires_at="2026-12-01T10:00:00Z"),
            ]
        )
    )
    code, out, _ = _source(capsys, "check")
    assert code == 1
    assert out.splitlines() == [
        "events: refused",
        "  failed: 7: The user holds a grant beyond SELECT.",
        "    INSERT ON *.*",
        "    run: REVOKE INSERT ON *.* FROM loom_reader",
    ]
    assert _source(capsys, "check")[:2] == (0, "events: ready\n")
    assert _source(capsys, "check")[:2] == (0, "events: ready\n")
    # A stale source whose checks passed reads stale, as the broker treats it, and exits 0.
    assert _source(capsys, "check")[:2] == (
        0,
        "events: stale; check expired at 2026-12-01 10:00 UTC\n",
    )


def test_an_approval_whose_check_failed_prints_the_failed_check_and_exits_1(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    sentence = (
        "Operation errors_by_service did not return its declared columns with its golden "
        "parameters (columns_mismatch)."
    )
    golden = {
        "item": 12,
        "code": "golden",
        "ok": False,
        "sentence": sentence,
        "statement": "Run the operation's statement with its golden parameters.",
        "operation": "errors_by_service",
        "subject": "column n",
    }
    detail = {
        "code": "VALIDATION_ERROR",
        "message": sentence,
        "reason": "check_failed",
        "checks": [golden],
    }
    wired(ScriptedServer(live_source_approve=[(422, {"detail": detail})]))
    code, out, err = _source(capsys, "approve", "--digest", DIGEST)
    assert code == 1
    assert out.splitlines() == [
        f"  failed: 12: {sentence}",
        "    column n",
        "    run: Run the operation's statement with its golden parameters.",
    ]
    assert err == f"loom live source approve: VALIDATION_ERROR: {sentence}\n"


def test_set_spec_prints_the_digest_the_changes_the_hosts_and_the_approve_command(
    wired: Wire, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    spec = tmp_path / "spec.json"
    spec.write_text("{}", encoding="utf-8")
    answered = {"name": "events", "digest": DIGEST, "state": "pending"}
    latency = {
        "id": "latency",
        "change": "changed",
        "fields": ["sql", "audience"],
        "before": {"sql": "SELECT 1", "audience": ["role:admin"]},
        "after": {"sql": "SELECT n\nFROM logs.events", "audience": []},
        "widens_audience": True,
    }
    errors = {
        "id": "errors",
        "change": "added",
        "fields": ["id", "audience"],
        "after": {"id": "errors", "audience": ["role:writer", "subject:ana"]},
    }
    old = {"id": "old", "change": "removed", "fields": [], "before": {"id": "old"}}
    header = {
        "fields": ["description"],
        "before": {"description": "a"},
        "after": {"description": "b"},
    }
    changes = {
        "added": ["errors"],
        "changed": ["latency"],
        "removed": ["old"],
        "changes": [errors, latency, old],
        "header": header,
        "hosts_added": ["a.example", "b.example"],
    }
    wired(
        ScriptedServer(
            live_source_set_spec=[
                {**answered, **changes},
                {**answered, "state": "unchanged", "hosts_added": ["a.example"]},
                {**answered, "hosts_added": []},
                answered,
            ]
        )
    )
    code, out, _ = _source(capsys, "set-spec", "--spec-file", str(spec))
    assert code == 0
    lines = out.splitlines()
    assert lines[:-1] == [
        f"spec stored for events, waiting for approval; digest {DIGEST}",
        "  errors: new operation",
        "    audience: Writers and admins; Subject ana",
        "  latency: changed, widens audience",
        "    audience: Admins -> Every reader of this namespace",
        "    sql before:",
        "      SELECT 1",
        "    sql after:",
        "      SELECT n",
        "      FROM logs.events",
        "  old: removed",
        "  header: description",
        "    description: a -> b",
        "Approving lets this live source reach these hosts: a.example, b.example",
    ]
    approve = lines[-1].removeprefix("approve it with `").removesuffix("`")
    args = parsed(approve)
    assert (args.cmd, args.live_cmd, args.source_cmd) == ("live", "source", "approve")
    assert (args.namespace, args.name, args.digest, args.org) == (
        "analytics",
        "events",
        DIGEST,
        "acme",
    )
    code, out, _ = _source(capsys, "set-spec", "--spec-file", str(spec))
    assert out.splitlines() == [
        f"events: this spec is already active; digest {DIGEST}",
        "Approving lets this live source reach these hosts: a.example",
    ]
    for _ in range(2):
        out = _source(capsys, "set-spec", "--spec-file", str(spec))[1]
        assert "reach" not in out and "approve it with" in out


def test_cli_audience_words_match_the_tab() -> None:
    """The CLI names an audience in the Live tab's words, so the two read the same."""
    tab = (Path(__file__).parents[2] / "frontend/src/lib/liveSources.ts").read_text("utf-8")
    for words in (cli_live.EVERY_READER, *cli_live.AUDIENCE_LABELS.values()):
        assert f'"{words}"' in tab, words
    for entry in cli_live.AUDIENCE_LABELS:
        assert f'"{entry}"' in tab, entry
    assert cli_live.HOSTS_LINE.removesuffix(": {hosts}") + "." in tab
    for words in (cli_live.CATALOGUE_ADDED, cli_live.CATALOGUE_CHANGED, cli_live.CATALOGUE_REMOVED):
        assert f"`{words}: " in tab, words


_DECLARATION = {
    "operation": "accounts",
    "entity_kind": "instance",
    "columns": {
        "key": "id",
        "names": ["name"],
        "aliases": [],
        "match_keys": {},
        "attributes": {"region": "region"},
    },
    "partition_column": None,
    "identity_attributes": ["region"],
}


def test_a_spec_that_only_changes_catalogues_prints_each_one() -> None:
    """An approval that adds, changes or removes an entity catalogue prints it after the
    operation lines, so no catalogue change reaches an approval unseen."""
    diff = {
        "changes": [],
        "header": None,
        "catalogue_changes": [
            {
                "operation": "accounts",
                "change": "added",
                "fields": list(_DECLARATION),
                "before": None,
                "after": _DECLARATION,
            },
            {
                "operation": "hosts",
                "change": "changed",
                "fields": ["partition_column", "columns"],
                "before": {"partition_column": "region", "columns": {"key": "id"}},
                "after": {"partition_column": "zone", "columns": {"key": "host_id"}},
            },
            {
                "operation": "teams",
                "change": "removed",
                "fields": list(_DECLARATION),
                "before": {**_DECLARATION, "entity_kind": "team"},
                "after": None,
            },
        ],
    }
    assert cli_live.diff_lines(diff) == [
        "  New catalogue: accounts -> instance · key id · names name · attributes region=region"
        " · one partition",
        "  Changed catalogue: hosts",
        "    partition_column: region -> zone",
        '    columns: {"key":"id"} -> {"key":"host_id"}',
        "  Removed catalogue: teams -> team",
    ]


def test_a_catalogue_without_names_or_attributes_says_so() -> None:
    bare = {**_DECLARATION, "columns": {"key": "id"}, "partition_column": "region"}
    change = {"operation": "a", "change": "added", "fields": [], "before": None, "after": bare}
    assert cli_live.catalogue_lines([change]) == [
        "  New catalogue: a -> instance · key id · no names · no attributes"
        " · partition column region"
    ]


def test_a_key_on_one_side_of_a_change_prints_a_dash() -> None:
    """A changed operation's key that one side lacks prints `-`, where the tab shows a
    dash, never `null`."""
    change = {
        "id": "latency",
        "change": "changed",
        "fields": ["params", "endpoint"],
        "before": {"params": [{"name": "service", "type": "string"}]},
        "after": {"endpoint": "/api/v1/query"},
        "widens_audience": False,
    }
    assert cli_live.diff_lines({"changes": [change]}) == [
        "  latency: changed",
        "    endpoint: - -> /api/v1/query",
        '    params: [{"name":"service","type":"string"}] -> -',
    ]


def test_remove_is_a_dry_run_until_confirmed_by_the_name(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    would = {"removed": True, "dry_run": True, "name": "events", "operations": 2}
    server = wired(
        ScriptedServer(
            live_source_remove=[
                {**would, "summary": "Removes events, its stored credential and its 2 operations."},
                {**would, "dry_run": False, "summary": "Removed events and its 2 operations."},
                {**would, "removed": False, "summary": "No live source named events in analytics."},
                would,
            ]
        )
    )
    code, out, _ = _source(capsys, "remove")
    assert code == 0
    summary, confirm = out.splitlines()
    assert summary == "Removes events, its stored credential and its 2 operations."
    args = parsed(confirm.removeprefix("confirm with `").removesuffix("`"))
    assert (args.source_cmd, args.namespace, args.name, args.confirm) == (
        "remove",
        "analytics",
        "events",
        "events",
    )
    assert _source(capsys, "remove", "--confirm", "events")[:2] == (
        0,
        "Removed events and its 2 operations.\n",
    )
    assert _source(capsys, "remove", "--confirm", "events")[:2] == (
        1,
        "No live source named events in analytics.\n",
    )
    # The summary is the server's sentence, printed as it is; none prints a dash.
    code, out, _ = _source(capsys, "remove")
    assert code == 0
    assert out.splitlines()[0] == "-"
    assert _sent(server, "live.source.remove") == [
        {"name": "events"},
        {"name": "events", "apply": True},
        {"name": "events", "apply": True},
        {"name": "events"},
    ]
    code, _, err = _source(capsys, "remove", "--confirm", "other")
    assert code == 2 and "--confirm events" in err
    assert len(server.sent("live.source.remove")) == 4


def test_remove_of_a_name_no_source_holds_retires_the_cards_left_under_it(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = "No live source named events in analytics"
    gone = {"removed": False, "name": "events", "operations": 0}
    wired(
        ScriptedServer(
            live_source_remove=[
                {
                    **gone,
                    "dry_run": True,
                    "cards_retired": 2,
                    "summary": f"{missing}; the schema cards left under its name would be "
                    "retired from search.",
                },
                {
                    **gone,
                    "dry_run": False,
                    "cards_retired": 2,
                    "summary": f"{missing}; the schema cards left under its name were "
                    "retired from search.",
                },
                {
                    **gone,
                    "dry_run": True,
                    "cards_kept": 1,
                    "summary": f"{missing}; no schema card left under its name would be "
                    "retired from search: 1 kept while the legal holds could not be read.",
                },
                {
                    **gone,
                    "dry_run": False,
                    "cards_kept": 1,
                    "summary": f"{missing}; no schema card left under its name was retired "
                    "from search: 1 kept while the legal holds could not be read.",
                },
            ]
        )
    )
    # The dry run offers the remove that retires them, which exits 0 once it did.
    code, out, _ = _source(capsys, "remove")
    summary, confirm = out.splitlines()
    assert code == 0 and summary.endswith("would be retired from search.")
    assert parsed(confirm.removeprefix("confirm with `").removesuffix("`")).confirm == "events"
    code, out, _ = _source(capsys, "remove", "--confirm", "events")
    assert (code, out) == (
        0,
        f"{missing}; the schema cards left under its name were retired from search.\n",
    )
    # Cards a remove would keep offer no remove, which would retire none, and one sent
    # anyway that retired none exits 1.
    code, out, _ = _source(capsys, "remove")
    assert code == 1 and out.endswith("could not be read.\n") and "confirm" not in out
    code, out, _ = _source(capsys, "remove", "--confirm", "events")
    assert code == 1 and out.endswith("could not be read.\n")


def test_list_prints_each_source_its_connection_its_operations_and_its_pending_spec(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loom.cli_live._age", lambda at: "3h")
    ops_ = [{"address": ADDRESS, "probe_state": "failing"}]
    change = {"id": "errors", "change": "added", "fields": ["sql"], "after": {"sql": "SELECT 1"}}
    pending = {
        "digest": DIGEST,
        "diff": {"added": ["errors"], "changes": [change]},
        "hosts_added": ["a.example"],
        "set_by": "ana",
        "set_at": "2026-12-01T10:00:00Z",
    }
    moved = {"digest": "e" * 64, "diff": {}, "set_by": "", "set_at": None}
    rows = [
        _row(
            check_ok_at="2026-12-01T10:00:00Z",
            host="db.example.com",
            login="r",
            operations=ops_,
            pending=pending,
        ),
        _row(name="other", serving="pending", engine=None),
        _row(name="old", serving="stale", check_expires_at="2026-12-01T10:00:00Z"),
        _row(name="moved", active_spec="e" * 64, pending=moved),
    ]
    wired(ScriptedServer(live_source_list=[{"sources": rows}, {"sources": []}]))
    code, out, _ = _source(capsys, "list")
    assert code == 0
    lines = out.splitlines()
    approvals = [i for i, line in enumerate(lines) if "approve it with" in line]
    assert [line for i, line in enumerate(lines) if i not in approvals] == [
        "events  clickhouse  ready  last passing check 3h ago",
        "  db.example.com  r",
        f"  {ADDRESS}  probe failing",
        f"  pending spec {DIGEST[:12]}, set by ana at 2026-12-01 10:00 UTC:",
        "    errors: new operation",
        "      sql after:",
        "        SELECT 1",
        "    Approving lets this live source reach these hosts: a.example",
        "other  -  pending  last passing check -",
        "old  clickhouse  stale  check expired at 2026-12-01 10:00 UTC",
        "moved  clickhouse  ready  last passing check -",
        f"  pending spec {'e' * 12}, set by - at -:",
        f"    {cli_live.REAPPROVE_LINE.format(digest='e' * 12)}",
    ]
    for at, name, digest in zip(approvals, ("events", "moved"), (DIGEST, "e" * 64), strict=True):
        command = lines[at].strip().removeprefix("approve it with `").removesuffix("`")
        args = parsed(command)
        assert (args.source_cmd, args.namespace, args.name, args.digest) == (
            "approve",
            "analytics",
            name,
            digest,
        )
    assert _source(capsys, "list")[1] == "No live sources.\n"


def test_add_sends_the_tier_and_the_reason_and_inherit_as_an_empty_tier(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `inherit` is sent as a tier name, or an answer that shows the tier check
    reads as one a server a release behind gave."""
    checked = _row(tier_check={"state": "unchecked", "tier": "", "deployment_tier": ""})
    server = wired(ScriptedServer(live_source_add=[checked, checked, _row()]))
    assert _source(capsys, "add", "--tier", "inherit")[0] == 0
    reason = ("--tier-override-reason", "a read-only replica")
    assert _source(capsys, "add", "--tier", "production", *reason)[0] == 0
    # A server a release behind answers no tier check: the tier was not stored.
    code, _, err = _source(capsys, "add", "--tier", "staging")
    assert code == 1 and "tier" in err
    assert _sent(server, "live.source.add") == [
        {"name": "events", "tier": ""},
        {"name": "events", "tier": "production", "tier_override_reason": "a read-only replica"},
        {"name": "events", "tier": "staging"},
    ]


def test_an_add_refused_for_its_tier_says_how_to_add_it_anyway(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    detail = {
        "code": "VALIDATION_FAILED",
        "message": "live source 'events' has tier 'production' and this deployment's tier is "
        "'staging'.",
        "reason": "tier_mismatch",
        "tier": "production",
        "deployment_tier": "staging",
    }
    wired(ScriptedServer(live_source_add=[(422, {"detail": detail})]))
    code, out, err = _source(capsys, "add", "--tier", "production")
    assert (code, out) == (1, "")
    assert err.splitlines()[-1] == f"loom live source add: {cli_live.TIER_OVERRIDE_HINT}"


def test_list_prints_each_tier_and_a_tier_line_with_the_commands_that_set_it(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source held for its tier lists as serving, one that takes the
    deployment's tier reads as one stored with it, or the `TIER` line's commands do not
    parse back to an add that sets the tier."""
    monkeypatch.setattr("loom.cli_live._age", lambda at: "3h")

    def check(state: str, tier: str = "production") -> dict[str, str]:
        return {"state": state, "tier": tier, "deployment_tier": "staging"}

    rows = [
        _row(check_ok_at="2026-12-01T10:00:00Z", tier="production", tier_check=check("mismatch")),
        _row(name="other", tier="production", tier_check=check("override")),
        _row(name="own", tier="staging", tier_check=check("match", "staging")),
        _row(name="taken", tier_check=check("inherited", "staging")),
        _row(
            name="loose",
            tier="production",
            tier_check={**check("unchecked"), "deployment_tier": ""},
        ),
        _row(name="plain"),
    ]
    wired(ScriptedServer(live_source_list=[{"sources": rows}]))
    code, out, _ = _source(capsys, "list")
    assert code == 0
    lines = out.splitlines()
    assert lines[:6] == [
        "events  clickhouse  not serving  last passing check 3h ago  tier production (mismatch)",
        "other  clickhouse  ready  last passing check -  tier production (override)",
        "own  clickhouse  ready  last passing check -  tier staging",
        "taken  clickhouse  ready  last passing check -  tier staging (inherited)",
        "loose  clickhouse  ready  last passing check -  tier production (unchecked)",
        "plain  clickhouse  ready  last passing check -",
    ]
    [line] = lines[6:]
    assert line.startswith(
        "TIER events: tier production does not match this staging deployment; not serving."
    )
    inherit, override = re.findall(r"`([^`]+)`", line)
    for command, tier in ((inherit, "inherit"), (override, "production")):
        args = parsed(command)
        assert (args.source_cmd, args.namespace, args.name, args.tier) == (
            "add",
            "analytics",
            "events",
            tier,
        )
    assert parsed(override).tier_override_reason == "<why>"


# ---- loom live catalogue confirm ----

HASH = "a" * 64


def _preview(**over: Any) -> dict[str, Any]:
    return {
        "source_name": "directory",
        "operation": "accounts",
        "partition": "eu",
        "accepted_rows": 100,
        "proposed_rows": 30,
        "would_retire": 70,
        "preview_sha256": HASH,
        "confirmed": False,
        "refresh_requested": False,
        **over,
    }


def _confirm(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    words = ("--namespace", "team", "--name", "directory", "--operation", "accounts")
    return _live(capsys, "catalogue", "confirm", *words, *args)


def _refusal(reason: str, **detail: Any) -> tuple[int, dict[str, Any]]:
    body = {"code": "PRECONDITION_FAILED", "message": f"refused: {reason}", "reason": reason}
    return 409, {"detail": {**body, **detail}}


def _command_in(line: str) -> str:
    return line.split("`")[1]


def test_confirm_previews_then_confirms_with_the_printed_hash(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    done = _preview(confirmed=True, refresh_requested=True)
    server = wired(ScriptedServer(live_catalogue_confirm=[_preview(), done]))
    code, out, _ = _confirm(capsys, "--partition", "eu")
    assert code == 0
    head, confirm = out.splitlines()
    assert head == (
        "partition eu of accounts: 100 accepted, 30 proposed; the next refresh retires "
        "about 70 records"
    )
    args = parsed(_command_in(confirm))
    assert (args.live_cmd, args.catalogue_cmd, args.namespace, args.name) == (
        "catalogue",
        "confirm",
        "team",
        "directory",
    )
    assert (args.operation, args.partition, args.preview_sha256) == ("accounts", "eu", HASH)
    code, out, _ = _confirm(capsys, "--partition", "eu", "--preview-sha256", HASH)
    assert code == 0
    assert out.startswith("partition eu of accounts confirmed: 30 rows accepted")
    assert _sent(server, "live.catalogue.confirm") == [
        {"source_name": "directory", "operation": "accounts", "partition": "eu"},
        {
            "source_name": "directory",
            "operation": "accounts",
            "partition": "eu",
            "preview_sha256": HASH,
        },
    ]


def test_a_catalogue_of_one_partition_sends_an_empty_one_and_prints_no_partition_flag(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(live_catalogue_confirm=[_preview(partition="")]))
    code, out, _ = _confirm(capsys)
    assert code == 0
    head, confirm = out.splitlines()
    assert head.startswith(f"partition {cli_live.ONE_PARTITION} of accounts:")
    assert "--partition" not in confirm
    assert parsed(_command_in(confirm)).partition == ""
    assert _sent(server, "live.catalogue.confirm") == [
        {"source_name": "directory", "operation": "accounts", "partition": ""}
    ]


def test_a_changed_preview_prints_the_new_one_and_exits_1(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    fresh = {"accepted_rows": 100, "proposed_rows": 20, "would_retire": 80}
    preview = {**fresh, "preview_sha256": "b" * 64}
    wired(ScriptedServer(live_catalogue_confirm=[_refusal("preview_changed", preview=preview)] * 2))
    code, out, err = _confirm(capsys, "--partition", "eu", "--preview-sha256", HASH)
    assert code == 1
    head, confirm = out.splitlines()
    assert "20 proposed" in head and "about 80 records" in head
    assert parsed(_command_in(confirm)).preview_sha256 == "b" * 64
    assert "refused: preview_changed" in err
    code, out, _ = _confirm(capsys, "--partition", "eu", "--preview-sha256", HASH, "--json")
    assert code == 1 and json.loads(out)["preview"] == preview


def test_a_partition_no_longer_held_exits_0_saying_so(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(ScriptedServer(live_catalogue_confirm=[_refusal("not_held")] * 2))
    code, out, err = _confirm(capsys, "--partition", "eu", "--preview-sha256", HASH)
    assert (code, err) == (0, "")
    assert out == "partition eu is not held (already confirmed, or its count recovered)\n"
    code, out, _ = _confirm(capsys, "--partition", "eu", "--json")
    assert code == 0 and json.loads(out)["reason"] == "not_held"


def test_another_confirm_refusal_exits_1_with_the_servers_words(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    detail = {"code": "NOT_FOUND", "message": "live source 'directory' declares no catalogue"}
    wired(ScriptedServer(live_catalogue_confirm=[(404, {"detail": detail})]))
    code, out, err = _confirm(capsys)
    assert (code, out) == (1, "")
    assert err.startswith("loom live catalogue confirm: NOT_FOUND: live source")


def test_confirm_with_json_prints_the_answer(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(ScriptedServer(live_catalogue_confirm=[_preview()]))
    code, out, _ = _confirm(capsys, "--partition", "eu", "--json")
    assert code == 0 and json.loads(out) == _preview()


def test_list_prints_each_catalogue_its_error_and_its_held_partitions(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("loom.cli_live._age", lambda at: "3h")
    held = {
        "accepted": 100,
        "proposed": 30,
        "first_held_at": "2026-12-01T10:00:00Z",
        "agreeing_runs": 1,
    }
    admin_card = {
        "operation": "accounts",
        "entity_kind": "account",
        "state": "held",
        "rows": 250,
        "last_accepted_at": "2026-12-01T09:00:00Z",
        "last_error_text": "The run did not finish in time; make the operation faster.",
        "partitions": [
            # The records stored, fewer than the count the partition is held against.
            {"name": "eu", "rows": 97, "accepted_at": "2026-12-01T09:00:00Z", "held": held},
            {"name": "us", "rows": 150, "accepted_at": "2026-12-01T09:00:00Z"},
        ],
    }
    whole = {
        "operation": "teams",
        "entity_kind": "team",
        "state": "held",
        "rows": 40,
        "partitions": [
            {"name": "", "rows": 40, "accepted_at": "", "held": {**held, "accepted": 40}}
        ],
    }
    viewer_card = {"operation": "accounts", "entity_kind": "account", "state": "fresh", "rows": 9}
    rows = [
        _row(name="directory", catalogues=[admin_card, whole]),
        _row(name="mirror", catalogues=[viewer_card]),
    ]
    wired(ScriptedServer(live_source_list=[{"sources": rows}]))
    code, out, _ = _source(capsys, "list")
    assert code == 0
    lines = out.splitlines()
    assert lines[1:4] == [
        "  catalogue accounts -> account  held  250 rows  accepted 3h ago",
        "    error: The run did not finish in time; make the operation faster.",
        lines[3],
    ]
    assert lines[3].startswith(
        "    held eu: 100 accepted, 30 proposed, since 2026-12-01 10:00 UTC; review with `"
    )
    review = parsed(_command_in(lines[3]))
    assert (review.namespace, review.name, review.operation, review.partition) == (
        "analytics",
        "directory",
        "accounts",
        "eu",
    )
    assert review.preview_sha256 == ""
    assert lines[4] == "  catalogue teams -> team  held  40 rows  accepted -"
    assert lines[5].startswith(f"    held {cli_live.ONE_PARTITION}: 40 accepted, 30 proposed")
    assert "--partition" not in lines[5]
    assert lines[7:] == ["  catalogue accounts -> account  fresh  9 rows  accepted -"]


# ---- loom live query ----


def test_query_sends_one_request_and_prints_the_estimate_before_the_rows(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(live_query=[_answer(_call())]))
    code, out, err = _live(capsys, "query", ADDRESS, "service=checkout", "limit:=10")
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "estimate: 8192 rows, 1 marks, 1 parts; refused above 1000000 estimated rows",
        "service     n",
        "checkout    12",
        "search\\nv2  3",
    ]
    assert _sent(server, "live.query") == [
        {"calls": [{"op": ADDRESS, "params": {"service": "checkout", "limit": 10}}]}
    ]
    assert server.sent("live.query")[0]["namespace"] == "analytics"


def test_estimate_only_sends_it_in_the_one_request_and_prints_no_rows(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    unestimated = {"ceiling": 500, "estimable": False}
    server = wired(
        ScriptedServer(
            live_query=[
                _answer(_call(columns=None, rows=None, row_count=0, estimate=unestimated)),
                _answer(_call(estimate={**unestimated, "counts_withheld": True})),
                _answer(_call(estimate=unestimated)),
            ]
        )
    )
    code, out, _ = _live(capsys, "query", ADDRESS, "--estimate-only", "--max-age-s", "0")
    assert (code, out) == (
        0,
        "estimate: no estimate for this source; refused above 500 estimated rows\n",
    )
    assert _sent(server, "live.query")[0] == {
        "calls": [{"op": ADDRESS, "params": {}, "estimate_only": True}],
        "max_age_s": 0.0,
    }
    out = _live(capsys, "query", ADDRESS)[1]
    assert out.startswith("estimate: counts withheld (table not attested); refused above 500")
    # A run whose source gave no estimate prints its rows alone.
    assert _live(capsys, "query", ADDRESS)[1].startswith("service")
    assert len(server.sent("live.query")) == 3


def test_estimate_only_prints_the_estimate_alone_whatever_the_answer_holds(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an estimate-only run prints rows an answer carries, or a full run prints
    the line of a source that gives no estimate, as on a refusal with no rows."""
    unestimated = {"ceiling": 500, "estimable": False}
    refused = _call(
        status="refused",
        reason="estimate_over_budget",
        columns=None,
        rows=None,
        row_count=0,
        estimate=unestimated,
        rewrite={"text": "Narrow the window.", "params": {}},
    )
    wired(ScriptedServer(live_query=[_answer(_call()), _answer(refused)]))
    code, out, _ = _live(capsys, "query", ADDRESS, "--estimate-only")
    assert (code, out) == (
        0,
        "estimate: 8192 rows, 1 marks, 1 parts; refused above 1000000 estimated rows\n",
    )
    code, out, err = _live(capsys, "query", ADDRESS)
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        "loom live query: refused (estimate_over_budget)",
        "Narrow the window.",
    ]
    assert "bytes" not in out + err and "at most" not in out + err


def test_a_promql_estimate_prints_its_points_per_series(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a PromQL call's estimate reads as rows, or a full run leaves it out."""
    points = {"ceiling": 11000, "estimable": True, "points": 61}
    wired(
        ScriptedServer(
            live_query=[
                _answer(_call(columns=None, rows=None, row_count=0, estimate=points)),
                _answer(_call(estimate=points)),
            ]
        )
    )
    line = "estimate: 61 points per series; refused above 11000 points per series"
    assert _live(capsys, "query", ADDRESS, "--estimate-only")[:2] == (0, line + "\n")
    code, out, _ = _live(capsys, "query", ADDRESS, "start=now-1h", "end=now", "step=60s")
    assert code == 0 and out.splitlines()[0] == line
    assert "rows" not in out.splitlines()[0]


def test_a_refused_call_prints_the_servers_fix_and_exits_1(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    rewrite = {"param": "limit", "schema": {"type": "integer", "maximum": 1000}, "value": 5000}
    refused = {"status": "refused", "reason": "param_invalid", "rewrite": rewrite}
    limited = {"status": "rate_limited", "retry_after_s": 2.5, "rewrite": {"text": "Wait."}}
    blank = {"columns": None, "rows": None, "row_count": 0, "estimate": None}
    server = wired(
        ScriptedServer(
            live_query=[_answer(_call(**blank, **refused)), _answer(_call(**blank, **limited))]
        )
    )
    code, out, err = _live(capsys, "query", ADDRESS, "limit:=5000")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        "loom live query: refused (param_invalid)",
        json.dumps(rewrite, separators=(",", ":")),
    ]
    code, _, err = _live(capsys, "query", ADDRESS, "--json")
    assert code == 1
    assert err.splitlines() == ["loom live query: rate_limited", "Wait.", "retry after 2.5 s"]
    assert len(server.sent("live.query")) == 2


def test_a_param_refusal_prints_its_text_and_with_json_the_answer_first(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refused parameter prints the rewrite's JSON instead of its sentence,
    or `--json` leaves the answer off standard output or exits 0."""
    text = "Parameter since is required: a time such as 2026-01-01T00:00:00Z."
    rewrite = {"param": "since", "schema": {"type": "datetime"}, "value": None, "text": text}
    refused = _call(
        status="refused",
        reason="param_invalid",
        columns=None,
        rows=None,
        row_count=0,
        estimate=None,
        rewrite=rewrite,
    )
    server = wired(ScriptedServer(live_query=[_answer(refused), _answer(refused)]))
    code, out, err = _live(capsys, "query", ADDRESS, "service=api")
    assert (code, out) == (1, "")
    assert err.splitlines() == ["loom live query: refused (param_invalid)", text]
    code, out, err = _live(capsys, "query", ADDRESS, "service=api", "--json")
    assert code == 1
    assert json.loads(out)["calls"][0]["rewrite"] == rewrite
    assert err.splitlines() == ["loom live query: refused (param_invalid)", text]
    assert len(server.sent("live.query")) == 2


def test_an_unknown_operation_prints_each_suggestion_as_a_command_that_runs(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a suggested operation is not printed as a `loom live query` that parses
    back to its address and its example's parameters, a typed value as `name:=json`."""
    near = "analytics/events/errors_by_services"
    # A text a terminal would show escaped, or that `name=@file` would read as a file,
    # goes as JSON, so the command sends the example's text as printed.
    params = {"service": "check out", "limit": 10, "tags": ["a"], "note": "a\tb", "path": "@x"}
    example = {"op": near, "params": params}
    suggestion = {"op": near, "title": "Errors by service", "params": [], "example": example}
    text = f"No operation {ADDRESS} that you can read. Close matches: {near}."
    unknown = _call(
        status="not_found",
        reason="unknown_operation",
        columns=None,
        rows=None,
        row_count=0,
        estimate=None,
        rewrite={"operations": [suggestion], "text": text},
    )
    wired(ScriptedServer(live_query=[_answer(unknown)]))
    code, out, err = _live(capsys, "query", ADDRESS)
    assert (code, out) == (1, "")
    lines = err.splitlines()
    assert lines[:2] == ["loom live query: not_found (unknown_operation)", text]
    assert len(lines) == 3 and lines[2].startswith("  try: loom live query ")
    args = parsed(lines[2].removeprefix("  try: "))
    assert (args.live_cmd, args.address, args.org) == ("query", near, "acme")
    assert cli_live.parse_params(args.params) == example["params"]


def test_a_refused_statement_prints_each_proven_query_and_its_example(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal's proven queries are not printed after its text, in order, each
    statement a line at a time and its example's values on one line."""
    text = "The statement reads a table outside the source."
    proven = [
        {
            "statement": "SELECT count()\nFROM shop.orders\nWHERE status = {p1:String}",
            "params": [{"name": "p1", "type": "String"}],
            "example": {"p1": "paid"},
            "tables": ["shop.orders"],
            "as_of": "2026-11-02T10:00:00Z",
            "memory_key": "proven_query:shop:0a1b2c3d4e5f:6a7b8c9d0e1f",
        },
        {
            "statement": "SELECT sku FROM shop.orders WHERE qty > {p1:Int64} LIMIT 10",
            "params": [{"name": "p1", "type": "Int64"}],
            "example": {"p1": 3},
            "tables": ["shop.orders"],
            "as_of": None,
            "memory_key": "proven_query:shop:1a1b2c3d4e5f:6a7b8c9d0e1f",
        },
    ]
    refused = _call(
        status="refused",
        reason="sql_refused",
        columns=None,
        rows=None,
        row_count=0,
        estimate=None,
        rewrite={"text": text, "proven_queries": proven},
    )
    wired(ScriptedServer(live_query=[_answer(refused)]))
    code, out, err = _live(capsys, "query", ADDRESS)
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        "loom live query: refused (sql_refused)",
        text,
        "  proven query (as of 2026-11-02T10:00:00Z):",
        "    SELECT count()",
        "    FROM shop.orders",
        "    WHERE status = {p1:String}",
        "    example: p1=paid",
        "  proven query:",
        "    SELECT sku FROM shop.orders WHERE qty > {p1:Int64} LIMIT 10",
        "    example: p1=3",
    ]


def test_suggested_command_needs_an_operation() -> None:
    for entry in (None, {"op": "a/b/c"}, {"example": {"params": {"a": 1}}}):
        assert cli_live.suggested_command(entry) is None
    assert cli_live.suggested_command({"example": {"op": "a/b/c"}}) == "loom live query a/b/c"
    entry = {"example": {"op": "a/b/c", "params": {"n": 2}}}
    assert cli_live.suggested_command(entry, ["--org", "x"]) == (
        "loom live query a/b/c n:=2 --org x"
    )


@pytest.mark.parametrize(
    "args",
    [
        ["analytics/events"],
        [ADDRESS, "limit:=x"],
        [ADDRESS, "limit"],
        [ADDRESS, "a=1", "a=2"],
        [ADDRESS, "--calls-json", "-"],
        ["--calls-json", "-", "--estimate-only"],
        ["--calls-json", "-", "--max-rows", "5"],
        [],
    ],
    ids=lambda args: " ".join(args) or "nothing",
)
def test_a_request_that_cannot_be_sent_exits_2(
    wired: Wire, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    server = wired(ScriptedServer())
    code, _, err = _live(capsys, "query", *args)
    assert code == 2 and err.startswith("loom live query: ")
    assert server.bodies == {}


def test_a_cut_call_prints_its_rows_then_how_many_it_read_and_why(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    cut = _call(status="cut_off", reason="bytes", truncated=True, rows_total_at_least=500)
    limited = _call(truncated=True, rows_total_at_least=3, cut={"reason": "limit"})
    server = wired(
        ScriptedServer(live_query=[_answer(cut), _answer(limited), _answer(_call(truncated=True))])
    )
    code, out, err = _live(capsys, "query", ADDRESS)
    assert code == 0 and "checkout    12" in out
    assert err == "cut: 2 rows read, at least 500 in all (cut_off: bytes)\n"
    code, _, err = _live(capsys, "query", ADDRESS, "--max-rows", "2")
    assert (code, err) == (0, "cut: 2 rows read, at least 3 in all (limit)\n")
    assert _sent(server, "live.query")[1] == {
        "calls": [{"op": ADDRESS, "params": {}, "max_rows": 2}]
    }
    assert _live(capsys, "query", ADDRESS)[2] == "cut: 2 rows read\n"
    # Not a count of rows: refused by the parser, nothing sent.
    assert _live(capsys, "query", ADDRESS, "--max-rows", "0")[0] == 2
    assert len(server.sent("live.query")) == 3


def test_calls_json_sends_the_calls_as_written_in_one_request(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = [
        {"id": "a", "op": ADDRESS, "params": {"service": "checkout"}, "fields": ["service"]},
        {"id": "b", "op": ADDRESS, "params": {}, "estimate_only": True},
    ]
    estimated = _call(id="b", columns=None, rows=None, row_count=0)
    refused = _call(id="b", status="not_found", reason="unknown_operation", columns=None)
    server = wired(
        ScriptedServer(
            live_query=[_answer(_call(id="a"), estimated), _answer(_call(id="a"), refused)]
        )
    )
    for _ in range(2):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(calls)))
        code, out, err = _live(capsys, "query", "--calls-json", "-")
    assert code == 1
    assert out.splitlines()[0] == "a:" and "b:" in out.splitlines()
    assert err.startswith("loom live query: b: not_found (unknown_operation)")
    assert [body["calls"] for body in server.sent("live.query")] == [calls, calls]
    assert server.sent("live.query")[0]["namespace"] == "analytics"


def test_calls_json_prints_a_table_with_its_constants_and_a_csv_text(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    columns = [["region", "String"], ["service", "String"], ["n", "UInt64"]]
    table = _call(id="t", columns=columns, rows=[["checkout", 12], ["search", 3]])
    table["constants"] = {"region": "eu"}
    csv = _call(id="c", rows="service,n\r\ncheckout,12\r\n")
    wired(ScriptedServer(live_query=[_answer(table, csv)]))
    calls = [{"op": ADDRESS, "params": {}, "format": f} for f in ("table", "csv")]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(calls)))
    code, out, _ = _live(capsys, "query", "--calls-json", "-")
    assert code == 0
    assert [line for line in out.splitlines() if not line.startswith("estimate")] == [
        "t:",
        "region  service   n",
        "eu      checkout  12",
        "eu      search    3",
        "c:",
        "service,n",
        "checkout,12",
    ]


@pytest.mark.parametrize("held", ["{}", "[]", "[1]", "nope"])
def test_calls_json_that_is_no_array_of_calls_exits_2(
    wired: Wire, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    server = wired(ScriptedServer())
    monkeypatch.setattr("sys.stdin", io.StringIO(held))
    assert _live(capsys, "query", "--calls-json", "-")[0] == 2
    assert server.bodies == {}


# ---- loom live query of a composite read ----

COMPOSITE = "eng/composite/blocker_fixes"


def _composite(**over: Any) -> dict[str, Any]:
    """A composite call's entry: a search, a fetch, a query and a part left out of the
    reply."""
    hit = {"namespace": "eng", "source_uri": "doc://acme/issues/1", "title": "Crash on start"}
    graph = {
        "nodes": [
            {"address": "doc://acme/issues/1", "hop": 0, "state": "live", "title": "Crash"},
            {"address": "doc://acme/changes/10", "hop": 1, "state": "live", "title": "Fix"},
        ],
        "edges": [],
    }
    fetched = {"source_uri": "doc://acme/issues/1", "found": True, "title": "Crash on start"}
    parts = [
        {"id": "blockers", "kind": "search", "status": "ok", "elapsed_ms": 12,
         "result": {"knowledge": {"results": [hit]}}},
        {"id": "fixes", "kind": "fetch", "status": "ok", "elapsed_ms": 30,
         "result": {"items": [fetched], "graph": graph}},
        {"id": "branches", "kind": "query", "status": "cut_off", "reason": "deadline",
         "elapsed_ms": 1500},
        {"id": "counts", "kind": "query", "status": "ok", "elapsed_ms": 4,
         "result": {"columns": [{"name": "branch", "type": "String"}], "rows": [["main"]]}},
        {"id": "lines", "kind": "fetch", "status": "ok", "elapsed_ms": 9, "truncated": True},
    ]  # fmt: skip
    return {
        "id": "c0",
        "op": COMPOSITE,
        "status": "partial",
        "composite": {"name": "blocker_fixes", "digest": DIGEST, "receipt": "e" * 64},
        "params": {"topic": "crash", "n": 5},
        "parts": parts,
        **over,
    }


def test_a_composite_read_prints_its_parts_then_each_parts_result(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    server = wired(ScriptedServer(live_query=[_answer(_composite())]))
    code, out, err = _live(capsys, "query", COMPOSITE, "topic=crash", "n:=5")
    assert (code, err) == (0, "")
    assert _sent(server, "live.query") == [
        {"calls": [{"op": COMPOSITE, "params": {"topic": "crash", "n": 5}}]}
    ]
    assert set(server.bodies) == {"live.query"}
    assert out.splitlines() == [
        "PART      KIND    STATUS   REASON    MS",
        "blockers  search  ok       -         12",
        "fixes     fetch   ok       -         30",
        "branches  query   cut_off  deadline  1500",
        "counts    query   ok       -         4",
        "lines     fetch   ok       -         9",
        "",
        "== blockers (search) ok",
        "doc://acme/issues/1\t\tCrash on start",
        "",
        "== fixes (fetch) ok",
        "doc://acme/issues/1\tCrash on start",
        "  -> doc://acme/changes/10\tFix\tlive",
        "",
        "== branches (query) cut_off",
        "deadline",
        "",
        "== counts (query) ok",
        "branch",
        "main",
        "",
        "== lines (fetch) ok",
        cli_live.PART_CUT,
    ]


def test_a_composite_read_with_json_prints_the_entry_as_answered(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    answer = _answer(_composite())
    wired(ScriptedServer(live_query=[answer]))
    code, out, _ = _live(capsys, "query", COMPOSITE, "topic=crash", "--json")
    assert code == 0 and json.loads(out) == answer


def test_a_refused_composite_read_prints_the_parameter_to_fix_and_exits_1(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "Parameter n takes an integer; the value sent does not fit."
    rewrite = {"param": "n", "schema": {"type": "integer"}, "value": "5", "text": text}
    refused = _composite(status="refused", reason="param_invalid", rewrite=rewrite, parts=None)
    server = wired(ScriptedServer(live_query=[_answer(refused)]))
    code, out, err = _live(capsys, "query", COMPOSITE, "topic=crash", "n=5")
    assert (code, out) == (1, "")
    assert err.splitlines() == ["loom live query: refused (param_invalid)", text]
    assert _sent(server, "live.query")[0]["calls"][0]["params"] == {"topic": "crash", "n": "5"}


def test_the_query_help_names_a_composite_reads_parameters() -> None:
    words = " ".join(cli_live._QUERY_HELP.split())
    assert (
        "A composite read's parameters take the same forms: name:=5 sends a number, name=5 the text 5."
        in words
    )


# ---- mixed versions and notes ----


def test_a_field_an_older_server_ignored_exits_1_with_the_not_applied_line(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(
        ScriptedServer(
            live_query=[_answer(_call(), ignored_args=["max_age_s"])],
            live_source_add=[_row(ignored_args=["port"])],
        )
    )
    code, out, err = _live(capsys, "query", ADDRESS, "--max-age-s", "0")
    assert code == 1 and "checkout" in out
    assert err == NOT_APPLIED_LINE.format(fields="max_age_s", then=THEN_RETRY) + "\n"
    code, _, err = _source(capsys, "add", "port:=9440")
    assert code == 1
    assert err == NOT_APPLIED_LINE.format(fields="port", then=stored_without(["port"])) + "\n"


def test_notes_of_fields_not_sent_print_after_the_output(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    wired(ScriptedServer(live_source_check=[_row(**NOTED)]))
    assert _source(capsys, "check") == (0, "events: ready\n", NOTES)


# A server that predates the op: the route miss of a framework, with no code, and one the
# server answers itself, with `UNKNOWN_OP`.
_UNKNOWN_OP = {
    "code": "UNKNOWN_OP",
    "message": "no operation {op}; GET /v1/operations lists them",
    "did_you_mean": [],
}


@pytest.mark.parametrize("unknown_op", [False, True], ids=["no-code", "unknown-op"])
@pytest.mark.parametrize(
    ("args", "op"),
    [(["query", ADDRESS], "live.query"), (["source", "list"], "live.source.list")],
)
def test_a_server_without_the_op_exits_1_saying_so(
    wired: Wire, capsys: pytest.CaptureFixture[str], args: list[str], op: str, unknown_op: bool
) -> None:
    """Fails when either 404 of a server without the op is printed as a refusal of the
    call instead of the line that says the server does not serve it."""
    detail = {**_UNKNOWN_OP, "message": _UNKNOWN_OP["message"].format(op=op)}
    replies = [(404, {"detail": detail})] if unknown_op else []
    wired(ScriptedServer(**{op.replace(".", "_"): replies}))
    code, out, err = _live(capsys, *args)
    assert (code, out) == (1, "")
    assert err.endswith(f": this server does not support {op}; nothing was read\n"), err
    assert "UNKNOWN_OP" not in err and len(err.splitlines()) == 1


def test_a_refusal_prints_the_servers_words_and_with_json_its_detail(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    detail = {"code": "AUTH_INSUFFICIENT", "message": "needs a namespace admin"}
    wired(ScriptedServer(live_source_check=[(403, {"detail": detail})] * 2))
    code, out, err = _source(capsys, "check")
    assert (code, out) == (1, "")
    assert err == "loom live source check: AUTH_INSUFFICIENT: needs a namespace admin\n"
    code, out, _ = _source(capsys, "check", "--json")
    assert code == 1 and json.loads(out)["code"] == "AUTH_INSUFFICIENT"


def test_a_validation_refusal_names_each_field_it_lists(
    wired: Wire, capsys: pytest.CaptureFixture[str]
) -> None:
    errors = [{"loc": ["port"], "msg": "Input should be less than or equal to 65535"}]
    detail = {"code": "VALIDATION_FAILED", "message": "Input validation failed", "errors": errors}
    wired(ScriptedServer(live_source_add=[(422, {"detail": detail})]))
    code, out, err = _source(capsys, "add", "port:=99999")
    assert (code, out) == (1, "")
    assert err.splitlines() == [
        "loom live source add: VALIDATION_FAILED: Input validation failed",
        "  port: Input should be less than or equal to 65535",
    ]


# ---- the wire names and the surfaces ----


def _keys(name: str) -> set[str]:
    return set(typing.get_type_hints(getattr(ops, name)))


def _body(op: str) -> set[str]:
    return _keys(ops.OPS[op].body)


def _output(op: str) -> set[str]:
    return _keys(ops.OPS[op].output)


def test_field_names_match_the_generated_ops() -> None:
    live = cli_live
    add, rotate = _body("live.source.add"), _body("live.source.rotate")
    assert {live.NAME_FIELD, live.ENGINE_FIELD, live.CREDENTIAL_FIELD, live.LOGIN_FIELD} <= add
    assert live.CREDENTIAL_FIELD in rotate
    assert live.SPEC_FIELD in _body("live.source.set_spec")
    assert live.ENGINE_FIELD not in _body("live.source.set_spec")
    assert live.DIGEST_FIELD in _body("live.source.approve")
    spec = _output("live.source.set_spec")
    assert {live.DIGEST_FIELD, live.HOSTS_FIELD, "state", "added", "changed", "changes"} <= spec
    assert "widens_audience" in _keys("LiveOpChange")
    assert live.APPLY_FIELD in _body("live.source.remove")
    removed = {live.REMOVED_FIELD, live.DRY_RUN_FIELD, live.SUMMARY_FIELD, live.CARDS_RETIRED_FIELD}
    assert removed <= _output("live.source.remove")
    row = {live.STATE_FIELD, live.SERVING_FIELD, live.CHECKS_FIELD, live.LOGIN_FIELD}
    row |= {live.HOST_FIELD, live.EXPIRES_FIELD, live.CHECK_OK_FIELD, "checked_at"}
    for op in ("add", "rotate", "check", "approve"):
        assert row <= _output(cli_live.OPS[op])
    assert {live.PENDING_FIELD, "active_spec", "operations"} <= _keys("LiveSourceRow")
    assert {live.DIGEST_FIELD, live.HOSTS_FIELD, "diff", "set_by", "set_at"} <= _keys(
        "LivePendingSpec"
    )
    assert {"changes", "header"} <= _keys("LiveSpecDiff")
    assert {"id", "change", "fields", "before", "after"} <= _keys("LiveOpChange")
    item = {live.SENTENCE_FIELD, "item", "ok", "subject", "statement"}
    assert item <= _keys("LiveCheckItem")
    assert {"address", "probe_state"} <= _keys("LiveOperationCard")
    assert live.CALLS_FIELD in _body("live.query") and live.MAX_AGE_FIELD in _body("live.query")
    assert live.CALLS_FIELD in _output("live.query")
    assert {"op", "params", "estimate_only", "max_rows", "format"} <= _keys("LiveCallIn")
    result = {"id", "status", "reason", "rewrite", "retry_after_s", "columns", "rows", "hint"}
    read = {"estimate", "row_count", "rows_total_at_least", "truncated", "constants", "cut"}
    assert result | read <= _keys("LiveCallResult")
    assert "reason" in _keys("Cut")
    estimate = {"rows", "marks", "parts", "ceiling", "estimable", "counts_withheld"}
    assert estimate <= _keys("LiveCallEstimate")
    assert live.ROWS_FIELD in _output("live.source.list")
    assert live.CATALOGUES_FIELD in _keys("LiveSourceRow")
    card = {live.OPERATION_FIELD, live.PARTITIONS_FIELD, "entity_kind", "state", "rows"}
    assert card | {"last_accepted_at", "last_error_text"} <= _keys("LiveCatalogueState")
    assert {"name", "rows", live.HELD_FIELD} <= _keys("LiveCataloguePartition")
    assert {"accepted", "proposed", "first_held_at", "agreeing_runs"} <= _keys("HeldView")
    sent = {live.SOURCE_NAME_FIELD, live.OPERATION_FIELD, live.PARTITION_FIELD, live.PREVIEW_FIELD}
    assert sent <= _body(live.CONFIRM_OP)
    answered = {"accepted_rows", "proposed_rows", "would_retire", "confirmed"}
    assert answered | {live.PREVIEW_FIELD} <= _output(live.CONFIRM_OP)
    for model in (LiveSourceAddInput, LiveSourceRotateInput):
        extra = model.model_fields[live.CREDENTIAL_FIELD].json_schema_extra
        assert isinstance(extra, dict) and CREDENTIAL.items() <= extra.items()


def test_mcp_refusals_name_real_subcommands() -> None:
    """Each `loom live source` command an MCP refusal names parses, placeholders filled."""
    named = []
    for op, text in mcp_op._INSTEAD.items():
        if op.startswith("live.source."):
            for span in re.findall(r"`(loom live source [^`]+)`", text):
                named.append(parsed(re.sub(r"<(\w+)>", r"\1", span)).source_cmd)
    assert sorted(named) == ["add", "approve", "remove", "rotate"]


def test_the_command_is_in_both_command_lists() -> None:
    assert "live" in cli.COMMANDS and "live" in SDK_COMMANDS
    assert len(SDK_COMMANDS["live"]) <= 200


def test_a_promql_change_prints_its_template_then_its_query_kind() -> None:
    """The order the Live tab and the server share: the statement, then its query kind."""
    change = {
        "id": "rate",
        "change": "changed",
        "fields": ["params", "query", "promql"],
        "before": {"promql": "up", "query": "range", "params": "a"},
        "after": {"promql": 'up{a="b"}', "query": "instant", "params": "b"},
    }
    assert cli_live.diff_lines({"changes": [change]}) == [
        "  rate: changed",
        "    promql before:",
        "      up",
        "    promql after:",
        '      up{a="b"}',
        "    query: range -> instant",
        "    params: a -> b",
    ]
