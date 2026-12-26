"""The command census: each dedicated command that calls an op of the surface census names
the ops it calls in its `--help`, takes `--json`, exits 2 on a flag it does not know, 0 on
an answer, and its row's `refusal_exit` on a refusal or a server out of reach.

`tests/unit/dedicated_commands.json` holds one row per command: `cli` (`sdk`, the SDK's
`loom`; `server`, the server package's), its `words`, the `ops` it calls (an op name, or a
`/v1/...` route), `json`, `refusal_exit` (1, or 2 for the `docs` family, whose commands
exit 2 when they could not run), an `example` run, `more_examples` for a command whose
ops depend on its flags (optional: between them, the examples call every op of `ops`), and
the `answers` the fake server gives them: one per op or route an example calls, each op's
validated against the op's output model, or the path of a JSON file holding them. In an
example, `{tmp}` is the test's temporary directory and a path under `tests/` resolves from
the repository root.

`CENSUS_COMMANDS` names each command with the flag that brings it into the census; a
command needs a row once that flag (or, with none, the command) is in its parser.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli as sdk_cli

from server.cli import app, dispatch
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.cli_notes import Answer, sdk_answers, server_answers

ROOT = Path(__file__).resolve().parents[2]
CENSUS = ROOT / "tests" / "unit" / "dedicated_commands.json"
ROWS: list[dict[str, Any]] = json.loads(CENSUS.read_text(encoding="utf-8"))
SERVER = "https://loom.example"

# Each command that calls an op of the surface census, with the flag that brings it into the
# census (None: the command itself).
CENSUS_COMMANDS: tuple[tuple[str, tuple[str, ...], str | None], ...] = (
    ("server", ("knowledge", "source", "add"), "--json"),
    ("server", ("knowledge", "source", "update"), "--json"),
    ("server", ("knowledge", "source", "list"), "--progress"),
    ("server", ("knowledge", "source", "locate"), None),
    ("server", ("knowledge", "source", "sync-now"), "--qualify"),
    ("server", ("knowledge", "source", "exclude"), "--mode"),
    ("server", ("knowledge", "source", "import-archive"), None),
    ("server", ("knowledge", "vector-search", "status"), "--class"),
    ("server", ("knowledge", "vector-search", "set"), "--class"),
    ("server", ("knowledge", "vector-search", "report"), None),
    ("server", ("doctor",), "--check"),
    # `loom bot create` writes the bot through the stores (`run_connected`) and calls no op
    # or route, so it has no row: `bots.create` is the admin route's.
    ("sdk", ("sources", "catalog"), None),
    ("sdk", ("sources", "held"), None),
    ("sdk", ("sources", "rules", "add"), "--author"),
    ("sdk", ("sources", "retention"), "--follow-store"),
    ("sdk", ("live", "source", "add"), None),
    ("sdk", ("live", "source", "set-spec"), None),
    ("sdk", ("live", "source", "approve"), None),
    ("sdk", ("live", "source", "check"), None),
    ("sdk", ("live", "source", "list"), None),
    ("sdk", ("live", "source", "rotate"), None),
    ("sdk", ("live", "source", "remove"), None),
    ("sdk", ("live", "catalogue", "confirm"), None),
    ("sdk", ("live", "query"), None),
    ("sdk", ("compliance", "export"), None),
    ("sdk", ("compliance", "declassify"), None),
    ("sdk", ("erasure", "speaker", "preview"), "--upstream-id"),
    ("sdk", ("erasure", "speaker", "export"), None),
    ("sdk", ("erasure", "export"), "--json"),
    ("sdk", ("parity", "run"), None),
    ("sdk", ("memory", "import"), None),
    ("sdk", ("namespace", "set"), None),
    ("sdk", ("suites", "decisions", "sample"), None),
    ("sdk", ("suites", "decisions", "label"), None),
    ("sdk", ("suites", "decisions", "report"), None),
    # `loom token create` calls `/v1/me/*` routes, not an op, and always prints JSON;
    # tests/unit/test_sdk_cli.py holds its exits.
    ("sdk", ("docs", "search"), "--whole"),
    ("sdk", ("docs", "cat"), "--chars"),
    ("sdk", ("whoami",), "--json"),
    ("sdk", ("worklist",), "--json"),
    ("sdk", ("guardrails", "screen-terms", "list"), None),
    ("sdk", ("guardrails", "screen-terms", "set"), None),
    ("sdk", ("guardrails", "screen-terms", "add"), None),
    ("sdk", ("guardrails", "screen-terms", "remove"), None),
    ("sdk", ("guardrails", "screen-terms", "detectors"), None),
)
# A refusal every command meets the same way.
REFUSED = (403, {"detail": {"code": "AUTH_INSUFFICIENT", "message": "refused"}})


def _server_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="loom")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for add in app._SUBCOMMAND_BUILDERS:
        add(sub)
    return parser


PARSERS = {"sdk": sdk_cli.build_parser(), "server": _server_parser()}


def command(cli: str, words: tuple[str, ...] | list[str]) -> argparse.ArgumentParser | None:
    """The parser of the command `words` name, None when the CLI has none."""
    parser = PARSERS[cli]
    for word in words:
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if not subs or word not in subs[0].choices:
            return None
        parser = subs[0].choices[word]
    return parser


def _options(parser: argparse.ArgumentParser) -> set[str]:
    return {option for action in parser._actions for option in action.option_strings}


def _key(row: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    return row["cli"], tuple(row["words"])


def _id(row: dict[str, Any]) -> str:
    return f"{row['cli']}: {' '.join(row['words'])}"


def _examples(row: dict[str, Any]) -> list[list[str]]:
    return [row["example"], *row.get("more_examples", ())]


def answers(row: dict[str, Any]) -> dict[str, Any]:
    """The row's answers, read from the file it names when it names one."""
    given = row["answers"]
    if isinstance(given, str):
        return dict(json.loads((ROOT / given).read_text(encoding="utf-8")))
    return dict(given)


def run(
    row: dict[str, Any], answer: Answer, monkeypatch: pytest.MonkeyPatch, tmp: Path
) -> tuple[int, list[tuple[str, dict]]]:
    """The exit status of the row's example against a server that answers with `answer`,
    and the calls it made."""
    argv = [word.replace("{tmp}", str(tmp)) for word in row["example"]]
    argv = [str(ROOT / word) if word.startswith("tests/") else word for word in argv]
    if row["cli"] == "sdk":
        monkeypatch.setenv("LOOM_API_KEY", "test-key")
        monkeypatch.setenv("LOOM_BASE_URL", SERVER)
        monkeypatch.delenv("LOOM_PROFILE", raising=False)
        monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp / "credentials")
        monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp / "token")
        seen = sdk_answers(monkeypatch, answer)
        return sdk_cli.main(argv), seen
    seen = server_answers(monkeypatch, answer)
    args = PARSERS["server"].parse_args([*argv, "--server-url", SERVER, "--token", "t"])
    return dispatch._dispatch(args), seen


def _answering(row: dict[str, Any]) -> Answer:
    given = answers(row)
    return lambda called, _: (200, given[called]) if called in given else (404, {})


def _unreachable(row: dict[str, Any]) -> Answer:
    def answer(called: str, sent: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if row["cli"] == "sdk":
            raise httpx.ConnectError("connection refused")
        return 0, {"detail": "ConnectionRefusedError: connection refused"}

    return answer


def test_each_row_has_the_census_fields() -> None:
    for row in ROWS:
        assert row["cli"] in PARSERS and row["words"] and row["ops"], row
        assert row["json"] is True and row["refusal_exit"] in (1, 2), row
        for example in _examples(row):
            assert example[: len(row["words"])] == row["words"], row
        assert isinstance(row["answers"], dict | str), row
    keys = [_key(row) for row in ROWS]
    assert keys == sorted(keys) and len(set(keys)) == len(keys), "one row a command, sorted"


@pytest.mark.parametrize(
    ("cli", "words", "marker"), CENSUS_COMMANDS, ids=[" ".join(c[1]) for c in CENSUS_COMMANDS]
)
def test_a_command_with_its_marker_has_a_row(cli: str, words: tuple[str, ...], marker) -> None:
    parser = command(cli, words)
    if parser is None or (marker is not None and marker not in _options(parser)):
        return
    assert (cli, words) in {_key(row) for row in ROWS}, f"add the row of {' '.join(words)}"


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_a_rows_command_exists(row: dict[str, Any]) -> None:
    assert command(row["cli"], row["words"]) is not None
    assert _key(row) in {(cli, words) for cli, words, _ in CENSUS_COMMANDS}, (
        "name the command in CENSUS_COMMANDS"
    )


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_help_names_each_op_it_calls(row: dict[str, Any]) -> None:
    parser = command(row["cli"], row["words"])
    assert parser is not None
    text = parser.format_help()
    assert not [op for op in row["ops"] if op not in text]


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_json_is_an_option(row: dict[str, Any]) -> None:
    parser = command(row["cli"], row["words"])
    assert parser is not None and "--json" in _options(parser)


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_each_answer_is_its_ops_answer(row: dict[str, Any]) -> None:
    given = answers(row)
    assert set(given) >= set(row["ops"]), "answer every op and route the command calls"
    for called, answer in given.items():
        if not called.startswith("/v1/"):
            OPERATIONS_BY_NAME[called].output_model.model_validate(answer)


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_a_bad_flag_exits_2(row: dict[str, Any], monkeypatch, tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as refused:
        run(
            {**row, "example": [*row["example"], "--zz-no-such-flag"]},
            _answering(row),
            monkeypatch,
            tmp_path,
        )
    assert refused.value.code == 2


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_success_exits_0(row: dict[str, Any], monkeypatch, tmp_path: Path) -> None:
    """The examples call exactly the ops their row names, between them."""
    called: set[str] = set()
    for example in _examples(row):
        with monkeypatch.context() as patched:
            status, seen = run({**row, "example": example}, _answering(row), patched, tmp_path)
        assert status == 0, example
        called |= {op for op, _ in seen}
    assert called == set(row["ops"])


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_a_refusal_exits_its_refusal_exit(row: dict[str, Any], monkeypatch, tmp_path: Path) -> None:
    status, seen = run(row, lambda *_: REFUSED, monkeypatch, tmp_path)
    assert seen and status == row["refusal_exit"]


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_an_unreachable_server_exits_its_refusal_exit(
    row: dict[str, Any], monkeypatch, tmp_path: Path
) -> None:
    status, seen = run(row, _unreachable(row), monkeypatch, tmp_path)
    assert seen and status == row["refusal_exit"]


@pytest.mark.parametrize("row", ROWS, ids=_id)
def test_refusal_exit_is_1_outside_docs(row: dict[str, Any]) -> None:
    assert row["refusal_exit"] == (2 if row["words"][0] == "docs" else 1)


def test_a_server_command_runs_against_its_fake(monkeypatch, tmp_path: Path) -> None:
    """The server package's leg of `run`: an answer exits 0 with the body the command
    sent, a refusal and a server out of reach exit 1."""
    row = {
        "cli": "server",
        "example": ["knowledge", "source", "list", "--org", "acme", "--namespace", "team"],
        "answers": {"knowledge.source.list": {"sources": []}},
    }
    assert run(row, _answering(row), monkeypatch, tmp_path) == (
        0,
        [("knowledge.source.list", {"org": "acme", "namespace": "team"})],
    )
    assert run(row, lambda *_: REFUSED, monkeypatch, tmp_path)[0] == 1
    assert run(row, _unreachable(row), monkeypatch, tmp_path)[0] == 1
