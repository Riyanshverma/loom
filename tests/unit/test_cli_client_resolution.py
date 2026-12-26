"""Where a `loom` command finds its server and its token.

`init`, `install`, `doctor` and `demo` resolve both in the plugin hooks' order: flag,
environment (the token file it names included), `~/.loom/config.json`, then
`~/.loom/token` or the default URL. The commands a person runs against a server
resolve through `connect`, which puts the `loom login` session into both orders, takes
`--profile`, sends a session's token only to the server it signed in to, and refreshes
it once on a 401."""

from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import io
import json
import re
import sys
import threading
import time
import traceback
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.cli import _client
from tests.unit.cli_notes import DEGRADED_NOTE, IGNORED_NOTE, NOTED, NOTES, UNAPPLIED, in_calls
from tests.unit.login_session import (
    TOKEN_SOURCES,
    bearer_server,
    empty_home,
    refreshes,
    sign_in,
    token_at,
)
from tests.unit.sdk_signin_header import NOT_HEADER_TEXT, no_part


def _home(tmp_path: Path, *, config: dict[str, str] | None = None, token: str = "") -> Path:
    (tmp_path / ".loom").mkdir()
    if config is not None:
        (tmp_path / ".loom" / "config.json").write_text(json.dumps(config))
    if token:
        (tmp_path / ".loom" / "token").write_text(token + "\n")
    return tmp_path


@pytest.mark.parametrize(
    ("explicit", "env", "config", "file_token", "want"),
    [
        ("flag", {"LOOM_API_KEY": "env"}, {"token": "cfg"}, "file", ("flag", "--token")),
        (None, {"LOOM_API_KEY": "env"}, {"token": "cfg"}, "file", ("env", "LOOM_API_KEY")),
        (None, {}, {"token": "cfg"}, "file", ("cfg", _client.CONFIG_SOURCE)),
        (None, {}, {"url": "u"}, "file", ("file", "<file>")),
        (None, {"LOOM_API_KEY": "  "}, None, "", ("", "none")),
        ("  ", {}, None, "file", ("file", "<file>")),
    ],
)
def test_token_order(
    tmp_path: Path,
    explicit: str | None,
    env: dict[str, str],
    config: dict[str, str] | None,
    file_token: str,
    want: tuple[str, str],
) -> None:
    home = _home(tmp_path, config=config, token=file_token)
    token_file = str(home / ".loom" / "token")
    expected = (want[0], token_file if want[1] == "<file>" else want[1])
    assert _client.resolve_token(explicit, home, env) == expected


def test_token_file_and_config_file_overrides(tmp_path: Path) -> None:
    home = _home(tmp_path, token="home")
    (tmp_path / "alt.tok").write_text("alt\n")
    (tmp_path / "alt.json").write_text(json.dumps({"token": "alt-cfg", "url": "https://alt/"}))
    env = {"LOOM_API_KEY_FILE": str(tmp_path / "alt.tok")}
    assert _client.resolve_token(None, home, env) == ("alt", str(tmp_path / "alt.tok"))
    env["LOOM_CONFIG_FILE"] = str(tmp_path / "alt.json")
    assert _client.resolve_token(None, home, env) == ("alt", str(tmp_path / "alt.tok"))
    assert _client.resolve_server_url(None, home, env) == (
        "https://alt",
        str(tmp_path / "alt.json"),
    )
    (tmp_path / "alt.tok").write_text("\n")
    assert _client.resolve_token(None, home, env) == ("alt-cfg", str(tmp_path / "alt.json"))


def test_a_value_read_from_the_file_loom_config_file_names_is_said_to_come_from_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a line names `~/.loom/config.json` as the source of a token or an
    address read from the file `LOOM_CONFIG_FILE` names: the person is sent to a file
    the run did not read."""
    from server.cli import workers_cmd

    home = empty_home(monkeypatch, tmp_path)
    work = tmp_path / "work.json"
    work.write_text(json.dumps({"token": "sk-made\tup-key", "url": "https://alt.example/"}))
    env = {"LOOM_CONFIG_FILE": str(work)}
    assert _client.resolve_server_url(None, home, env) == ("https://alt.example", str(work))
    assert _client.found_token(None, home, env) == ("sk-made\tup-key", str(work))
    monkeypatch.setenv("LOOM_CONFIG_FILE", str(work))
    args = argparse.Namespace(server_url=None, token=None, profile=None, worker=None)
    with pytest.raises(SystemExit) as refused:
        workers_cmd._cmd_status(args)
    assert refused.value.code == 1
    err = capsys.readouterr().err
    assert err.startswith(f"the token from {work} must be printable ASCII")
    assert _client.CONFIG_SOURCE not in err


def test_a_value_read_from_the_home_config_file_keeps_its_label(tmp_path: Path) -> None:
    """Fails when the config file of the home is named by anything but `CONFIG_SOURCE`
    while `LOOM_CONFIG_FILE` is unset or empty."""
    home = _home(tmp_path, config={"token": "cfg", "url": "https://cfg/"})
    for env in ({}, {"LOOM_CONFIG_FILE": ""}):
        assert _client.resolve_server_url(None, home, env)[1] == _client.CONFIG_SOURCE
        assert _client.found_token(None, home, env) == ("cfg", _client.CONFIG_SOURCE)


def test_server_url_order(tmp_path: Path) -> None:
    home = _home(tmp_path, config={"url": "https://cfg/"})
    env = {"LOOM_BASE_URL": "https://env/"}
    assert _client.resolve_server_url("https://flag/", home, env) == (
        "https://flag",
        "--server-url",
    )
    assert _client.resolve_server_url(None, home, env) == ("https://env", "LOOM_BASE_URL")
    assert _client.resolve_server_url(None, home, {}) == ("https://cfg", _client.CONFIG_SOURCE)
    (home / ".loom" / "config.json").write_text("[]")
    assert _client.resolve_server_url(None, home, {}) == (_client.DEFAULT_BASE_URL, "default")


def test_the_default_base_url_reads_the_home_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOOM_BASE_URL", raising=False)
    monkeypatch.delenv("LOOM_CONFIG_FILE", raising=False)
    monkeypatch.setenv("HOME", str(_home(tmp_path, config={"url": "https://cfg/"})))
    assert _client.default_base_url() == "https://cfg"


_AGENT = {
    "LOOM_CLIENT_ID": "ci",
    "LOOM_WORKLOAD_TOKEN": "proof",
    "LOOM_BASE_URL": "https://loom.example",
}


def test_an_agent_resolves_no_saved_token_only_an_explicit_one(tmp_path: Path) -> None:
    home = _home(tmp_path, config={"token": "personal", "namespace": "theirs"}, token="file")
    # The plugin's own exchanged copy is not borrowed either: it lives minutes
    # and is bound to the server it was exchanged at.
    (home / ".loom" / "agent-token-0123456789abcdef.json").write_text('{"token": "agent.tok"}')
    assert _client.resolve_token(None, home, _AGENT) == ("", _client.AGENT_SOURCE)
    assert _client.resolve_token("flag", home, _AGENT)[0] == "flag"
    assert _client.resolve_token(None, home, {**_AGENT, "LOOM_API_KEY": "env"})[0] == "env"


def test_doctor_never_reads_the_persons_namespace_or_tokens_for_an_agent(tmp_path: Path) -> None:
    from server.cli.doctor_client import intended_namespace, token_shadow_check

    home = _home(tmp_path, config={"token": "personal", "namespace": "theirs"})
    assert intended_namespace(home, dict(_AGENT), {"namespaces": ["ci-review"]}) == "ci-review"
    assert intended_namespace(home, {}, {}) == "theirs"
    assert token_shadow_check("", _client.AGENT_SOURCE, home, dict(_AGENT)) == []


@pytest.mark.parametrize("token", [None, "a-persons-token"])
def test_install_refuses_in_agent_mode_whatever_the_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    token: str | None,
) -> None:
    import argparse

    from server.cli import install

    for k, v in _AGENT.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert install._cmd_install(argparse.Namespace(token=token)) == 2
    assert "not installing in agent mode" in capsys.readouterr().err
    assert not (tmp_path / ".loom" / "config.json").exists()
    assert not (tmp_path / ".claude" / "settings.json").exists()


@pytest.mark.parametrize("no_files", [False, True])
def test_init_refuses_in_agent_mode_before_it_signs_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_files: bool,
) -> None:
    import argparse

    from server.cli import init

    for k, v in _AGENT.items():
        monkeypatch.setenv(k, v)
    sent: list[str] = []

    def _signup(
        url: str, body: dict[str, Any], timeout: float = 15.0
    ) -> tuple[int, dict[str, Any]]:
        sent.append(url)
        return 200, {
            "token": "t",
            "namespace": "agent-nightly",
            "org": "o",
            "subject": "s",
            "claim_code": "c",
        }

    monkeypatch.setattr(init, "_post_json", _signup)
    token, config = tmp_path / "token", tmp_path / "config.json"
    args = argparse.Namespace(
        agent="nightly",
        server_url="https://loom.example",
        org=None,
        purpose="",
        ttl_days=None,
        token_path=str(token),
        config_path=str(config),
        no_files=no_files,
        json=False,
    )
    assert init._cmd_init(args) == 2
    out = capsys.readouterr()
    assert "not signing up in agent mode" in out.err and out.out == ""
    assert sent == []
    assert not token.exists() and not config.exists()


def test_every_command_that_needs_a_token_refuses_an_agent_without_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    from server.cli import demo, okf, shell

    for k, v in _AGENT.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("LOOM_API_KEY", raising=False)

    def _sent(*_a: object, **_k: object) -> None:
        raise AssertionError("nothing is sent for an agent without a token")

    monkeypatch.setattr(demo, "_get_json", _sent)
    ns = argparse.Namespace(
        token=None, server_url="https://loom.example", base_url="https://loom.example"
    )
    # ingest-transcript needs a token only to write (--apply): its default dry run reads
    # this machine's session records alone (test_cli_ingest_sessions).
    apply = argparse.Namespace(**vars(ns), dry_run=False)
    for run, args in (
        (shell._cmd_memory_search, ns),
        (shell._cmd_ingest_transcript, apply),
        (demo._cmd_demo, ns),
    ):
        assert run(args) == 2
        assert "agent mode" in capsys.readouterr().err
    with pytest.raises(SystemExit) as err:
        okf._resolve_token(ns)
    assert err.value.code == 2 and "Pass --token or set LOOM_API_KEY" in capsys.readouterr().err
    # reextract refuses before it reads any evidence, unless it only dry-runs.
    from server.cli import maintenance

    def _no_clickhouse() -> None:
        raise AssertionError("no evidence is read for an agent without a token")

    monkeypatch.setattr("server.core.ch.get_client", _no_clickhouse)
    re_args = argparse.Namespace(
        token=None, into="b", namespace="a", org="o", dry_run=False, base_url="https://x"
    )
    assert maintenance._cmd_reextract(re_args) == 2
    assert "agent mode" in capsys.readouterr().err
    with pytest.raises(AssertionError, match="no evidence is read"):
        maintenance._cmd_reextract(argparse.Namespace(**{**vars(re_args), "dry_run": True}))
    # The importers' HTTP writer refuses before any write.
    from server.cli import import_recall

    with pytest.raises(SystemExit) as err:
        asyncio.run(import_recall._make_writer(ns, dict, timeout_s=1))
    assert err.value.code == 2 and "agent mode" in capsys.readouterr().err


# ---- `connect`: the `loom login` session in both orders ------------------------------

SESSION = "https://session.example"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return empty_home(monkeypatch, tmp_path)


def _saved(home: Path, *, config: dict[str, str] | None = None, token: str = "") -> None:
    if config is not None:
        (home / ".loom" / "config.json").write_text(json.dumps(config))
    if token:
        (home / ".loom" / "token").write_text(token + "\n")


def _ns(**flags: str | None) -> argparse.Namespace:
    return argparse.Namespace(**{"server_url": None, "token": None, "profile": None} | flags)


@pytest.mark.parametrize(
    ("have", "want"),
    [
        ({"flag", "env", "session", "config"}, "https://flag.example"),
        ({"env", "session", "config"}, "https://env.example"),
        ({"session", "config"}, SESSION),
        ({"profile", "session", "config"}, "https://work.example"),
        ({"config"}, "https://cfg.example"),
        (set(), _client.DEFAULT_BASE_URL),
    ],
    ids=["flag", "LOOM_BASE_URL", "default profile", "LOOM_PROFILE", "config url", "default"],
)
def test_connect_resolves_the_server_in_order(
    home: Path, monkeypatch: pytest.MonkeyPatch, have: set[str], want: str
) -> None:
    if "env" in have:
        monkeypatch.setenv("LOOM_BASE_URL", "https://env.example/")
    if "session" in have:
        sign_in(home, default=(SESSION, "T1"), work=("https://work.example", "W1"))
    if "profile" in have:
        monkeypatch.setenv("LOOM_PROFILE", "work")
    if "config" in have:
        _saved(home, config={"url": "https://cfg.example/"})
    args = _ns(server_url="https://flag.example/" if "flag" in have else None)
    _client.connect(args)
    assert args.server_url == want


@pytest.mark.parametrize(
    ("have", "want"),
    [
        ({"flag", "env", "named", "session", "config", "file"}, ("flag.tok", "--token")),
        ({"env", "named", "session", "config", "file"}, ("env.tok", "LOOM_API_KEY")),
        ({"named", "session", "config", "file"}, ("named.tok", "<named>")),
        ({"session", "config", "file"}, ("T1", _client.SESSION_SOURCE)),
        ({"config", "file"}, ("cfg.tok", _client.CONFIG_SOURCE)),
        ({"file"}, ("file.tok", "<file>")),
        (set(), ("", "none")),
    ],
    ids=["flag", "LOOM_API_KEY", "LOOM_API_KEY_FILE", "session", "config", "token file", "none"],
)
def test_connect_resolves_the_token_in_order(
    home: Path, monkeypatch: pytest.MonkeyPatch, have: set[str], want: tuple[str, str]
) -> None:
    named = home / "named.tok"
    if "env" in have:
        monkeypatch.setenv("LOOM_API_KEY", "env.tok")
    if "named" in have:
        named.write_text("named.tok\n")
        monkeypatch.setenv("LOOM_API_KEY_FILE", str(named))
    if "session" in have:
        sign_in(home, default=(SESSION, "T1"))
    _saved(
        home,
        config={"token": "cfg.tok"} if "config" in have else None,
        token="file.tok" if "file" in have else "",
    )
    source = {"<named>": str(named), "<file>": str(home / ".loom" / "token")}.get(want[1], want[1])
    assert _client.connect(_ns(token="flag.tok" if "flag" in have else None)) == (want[0], source)


def test_connect_sets_the_resolved_server_on_args(home: Path) -> None:
    args = _ns(server_url="https://flag.example//")
    _client.connect(args)
    assert args.server_url == "https://flag.example"
    # A namespace that carries none of the three flags resolves too.
    bare = argparse.Namespace()
    assert _client.connect(bare) == ("", "none")
    assert bare.server_url == _client.DEFAULT_BASE_URL


@pytest.mark.parametrize("case", ["session", "profile", "saved"])
def test_a_second_connect_on_one_namespace_answers_the_same(
    home: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when the server the first call set on the namespace, read back as the flag,
    resolves another server or another token."""
    sign_in(home, default=(SESSION, "T1"), staging=("https://staging.example", "S1"))
    args = _ns(profile="staging") if case == "profile" else _ns()
    if case == "saved":
        monkeypatch.setenv("LOOM_BASE_URL", "https://env.example/")
        _saved(home, token="file.tok")
    first, server = _client.connect(args), args.server_url
    assert first[0] == {"session": "T1", "profile": "S1", "saved": "file.tok"}[case]
    assert (_client.connect(args), args.server_url) == (first, server)


def test_a_session_for_another_server_is_not_sent(home: Path) -> None:
    sign_in(home, default=(SESSION, "T1"))
    _saved(home, config={"token": "cfg.tok"})
    args = _ns(server_url="https://other.example")
    assert _client.connect(args) == ("cfg.tok", _client.CONFIG_SOURCE)
    assert args.server_url == "https://other.example" and _client._session is None


def test_a_server_spelled_another_way_is_the_same_server(home: Path) -> None:
    sign_in(home, default=(SESSION, "T1"))
    args = _ns(server_url="HTTPS://Session.Example:443/")
    assert _client.connect(args) == ("T1", _client.SESSION_SOURCE)
    assert args.server_url == "HTTPS://Session.Example:443"


def test_a_server_that_cannot_be_parsed_matches_no_session(home: Path) -> None:
    sign_in(home, default=(SESSION, "T1"), staging=(SESSION, "S1"))
    _saved(home, token="file.tok")
    args = _ns(server_url="http://[::1")
    assert _client.connect(args)[0] == "file.tok" and _client._session is None
    with pytest.raises(SystemExit) as refused:
        _client.connect(_ns(server_url="http://[::1", profile="staging"))
    assert refused.value.code == 2


@pytest.mark.parametrize("raised", [httpx.InvalidURL, ValueError])
def test_a_server_the_sdk_raises_for_matches_no_session(
    home: Path, monkeypatch: pytest.MonkeyPatch, raised: type[Exception]
) -> None:
    """Fails when an installed SDK whose `same_server` raises for a server address ends
    the command with that error: such a server is no session's, so the saved token is
    taken, and `--profile` beside it is refused with exit 2."""
    from loom import credentials

    def same_server(a: str, b: str) -> bool:
        raise raised("not an address")

    # `stored_login` reads the same name, so both guards of the client module are met.
    monkeypatch.setattr(credentials, "same_server", same_server)
    sign_in(home, default=(SESSION, "T1"), staging=(SESSION, "S1"))
    _saved(home, token="file.tok")
    args = _ns(server_url="http://[::1")
    assert _client.connect(args)[0] == "file.tok" and _client._session is None
    with pytest.raises(SystemExit) as refused:
        _client.connect(_ns(server_url="http://[::1", profile="staging"))
    assert refused.value.code == 2


def test_an_agent_takes_no_session(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sign_in(home, default=(SESSION, "T1"))
    _saved(home, config={"url": "https://cfg.example", "token": "cfg.tok"})
    monkeypatch.setenv("LOOM_CLIENT_ID", "ci")
    monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "proof")
    args = _ns()
    assert _client.connect(args) == ("", _client.AGENT_SOURCE)
    assert args.server_url == "https://cfg.example"
    monkeypatch.setenv("LOOM_API_KEY", "env.tok")
    keyed = _ns()
    assert _client.connect(keyed) == ("env.tok", "LOOM_API_KEY")
    assert keyed.server_url == "https://cfg.example" and _client._session is None


@pytest.mark.parametrize("given", ["LOOM_API_KEY", "--token"])
def test_the_session_names_the_server_for_a_key_given_without_one(
    home: Path, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    """A key with no server flag and no `LOOM_BASE_URL` goes where the SDK's commands
    send it: to the server the session signed in to, signed by the key."""
    sign_in(home, default=(SESSION, "T1"))
    _saved(home, config={"url": "https://cfg.example"})
    if given == "LOOM_API_KEY":
        monkeypatch.setenv("LOOM_API_KEY", "key.tok")
    args = _ns(token="key.tok" if given == "--token" else None)
    assert _client.connect(args) == ("key.tok", given)
    assert args.server_url == SESSION and _client._session is None


def test_profile_flag_takes_that_session_and_its_server(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in(home, default=(SESSION, "T1"), staging=("https://staging.example", "S1"))
    _saved(home, config={"url": "https://cfg.example", "token": "cfg.tok"}, token="file.tok")
    monkeypatch.setenv("LOOM_BASE_URL", "https://env.example")
    monkeypatch.setenv("LOOM_API_KEY", "env.tok")
    args = _ns(profile="staging")
    assert _client.connect(args) == ("S1", _client.SESSION_SOURCE)
    assert args.server_url == "https://staging.example"


# The `--server-url` a refused run was given, by case.
_REFUSED_AT = {
    "other_server": "https://user:secret@other.example",
    "other_server_than_one_stored_with_a_credential": "https://other.example",
    "not_signed_in_at_a_server": "https://staging.example",
    "not_signed_in_at_a_server_with_a_credential": "https://user:secret@staging.example?k=secret",
    "not_signed_in_at_no_address": "user:secret@staging.example",
}
_SIGN_IN_AT = (
    "not signed in (profile 'staging'); "
    "run `loom login --server https://staging.example --profile staging`"
)
# What the SDK raises for the default profile's session at `SESSION` once it ended.
_ENDED = (
    "the session for profile 'default' ended (expired); "
    f"run `loom login --server {SESSION} --profile default`"
)


@pytest.mark.parametrize(
    ("case", "line"),
    [
        ("no_sdk", "--profile needs the Python SDK: pip install clickhouse-loom"),
        ("with_token", "pass --profile or --token, not both"),
        ("agent", f"ERROR: {_client.AGENT_NO_TOKEN}"),
        ("not_signed_in", "not signed in (profile 'staging'); run `loom login --profile staging`"),
        # The sign-in it names is at the server the run was given, without a credential.
        ("not_signed_in_at_a_server", _SIGN_IN_AT),
        ("not_signed_in_at_a_server_with_a_credential", _SIGN_IN_AT),
        (
            "not_signed_in_at_no_address",
            "not signed in (profile 'staging'); "
            "run `loom login --server '<server-url>' --profile staging`",
        ),
        (
            "other_server",
            "profile 'staging' is a session for https://staging.example; "
            "pass --profile or --server-url, not both",
        ),
        # The session's address is named as a line shows it, whatever the file holds.
        (
            "other_server_than_one_stored_with_a_credential",
            "profile 'staging' is a session for https://staging.example; "
            "pass --profile or --server-url, not both",
        ),
    ],
)
def test_profile_flag_refusals(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    line: str,
) -> None:
    if case.endswith("stored_with_a_credential"):
        sign_in(home, staging=("https://robot:s3cret@staging.example?k=s3cret", "S1"))
    elif not case.startswith("not_signed_in"):
        sign_in(home, staging=("https://staging.example", "S1"))
    args = _ns(profile="staging", server_url=_REFUSED_AT.get(case))
    if case == "no_sdk":
        monkeypatch.setitem(sys.modules, "loom", None)
        monkeypatch.setitem(sys.modules, "loom.credentials", None)
    if case == "with_token":
        args.token = "flag.tok"
    if case == "agent":
        monkeypatch.setenv("LOOM_CLIENT_ID", "ci")
        monkeypatch.setenv("LOOM_WORKLOAD_TOKEN", "proof")
    with pytest.raises(SystemExit) as refused:
        _client.connect(args)
    assert refused.value.code == 2
    out = capsys.readouterr()
    assert out.err == line + "\n" and out.out == "" and "secret" not in out.err
    assert "s3cret" not in out.err and "robot" not in out.err
    assert _client._session is None


@pytest.mark.parametrize(
    ("given", "left"),
    [
        (
            {"server_url": "<server-url>"},
            "--server-url is the placeholder <server-url>: write the server's address in its place",
        ),
        (
            {"token": "<token>", "profile": "staging"},
            "--token is the placeholder <token>: write your Loom token in its place",
        ),
    ],
)
def test_a_placeholder_is_refused_before_a_session_is_read(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    given: dict[str, str],
    left: str,
) -> None:
    """Fails when `connect`, given the placeholder a printed command holds in place of
    its address or its token, reads a stored session or resolves a server before it
    refuses."""
    sign_in(home, default=(SESSION, "T1"), staging=(SESSION, "S1"))

    def no_session() -> Any:
        raise AssertionError("a stored session was read")

    monkeypatch.setattr(_client, "_sessions", no_session)
    args = _ns(**given)
    with pytest.raises(SystemExit) as refused:
        _client.connect(args)
    assert refused.value.code == 2
    assert capsys.readouterr().err == f"ERROR: {left}. Nothing was written.\n"
    assert not hasattr(args, "server_url_given") and _client._session is None


@pytest.mark.parametrize("error", ["AuthInvalid", "BackendUnavailable"])
def test_a_session_that_cannot_give_a_token_exits_one_and_takes_no_other_token(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], error: str
) -> None:
    """Fails when a session that ended, or whose server cannot be reached for a refresh,
    lets the command go on with a saved token."""
    from loom import credentials, errors

    sign_in(home, default=(SESSION, "T1"))
    _saved(home, config={"token": "cfg.tok"}, token="file.tok")
    why = {
        "AuthInvalid": _ENDED,
        "BackendUnavailable": f"cannot reach {SESSION}: ConnectError",
    }[error]

    def access_token(profile: str | None = None, **_how: Any) -> str:
        raise getattr(errors, error)(why)

    monkeypatch.setattr(credentials, "access_token", access_token)
    with pytest.raises(SystemExit) as ended:
        _client.connect(_ns())
    assert ended.value.code == 1
    assert capsys.readouterr().err == why + "\n"
    assert _client._session is None


@pytest.mark.parametrize("flags", [{}, {"profile": "default"}], ids=["no flag", "--profile"])
def test_a_session_stored_under_an_address_no_request_goes_to_ends_the_command(
    home: Path, capsys: pytest.CaptureFixture[str], flags: dict[str, str]
) -> None:
    """Fails when a command whose session is stored under an address that holds a
    `user:password@` goes on with that session's token or with a saved one, or ends
    other than with exit 1 and the line that names the sign-in to run."""
    sign_in(home, default=("https://ci:made-up@session.example", "T1"))
    _saved(home, config={"token": "cfg.tok"}, token="file.tok")
    with pytest.raises(SystemExit) as ended:
        _client.connect(_ns(**flags))
    assert ended.value.code == 1
    assert capsys.readouterr().err == (
        "the session for profile 'default' is stored under an address the client does not "
        f"send to; run `loom login --server {SESSION} --profile default`\n"
    )
    assert _client._session is None


def test_without_the_sdk_the_order_is_todays(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sign_in(home, default=(SESSION, "T1"))
    _saved(home, config={"url": "https://cfg.example", "token": "cfg.tok"})
    # Both names: with only `loom` gone the import still finds the loaded submodule.
    monkeypatch.setitem(sys.modules, "loom", None)
    monkeypatch.setitem(sys.modules, "loom.credentials", None)
    args = _ns()
    assert (
        _client.connect(args) == _client.resolve_token(None) == ("cfg.tok", "~/.loom/config.json")
    )
    assert args.server_url == _client.default_base_url() == "https://cfg.example"
    with pytest.raises(SystemExit) as refused:
        _client.connect(_ns(profile="default"))
    assert refused.value.code == 2 and "needs the Python SDK" in capsys.readouterr().err


# ---- one refresh and one resend on a 401 ----------------------------------------------


def _connected(home: Path) -> tuple[argparse.Namespace, str]:
    sign_in(home, default=(SESSION, "T1"))
    args = _ns()
    token, source = _client.connect(args)
    assert (token, source, args.server_url) == ("T1", _client.SESSION_SOURCE, SESSION)
    return args, token


def test_a_401_refreshes_once_and_resends_once(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args, token = _connected(home)
    asked, seen = refreshes(monkeypatch), bearer_server(monkeypatch, {"T2"})
    assert _client.post_op(args.server_url, "memory.get", {}, token) == (200, {"ok": True})
    assert seen == [(f"{SESSION}/v1/memory.get", "T1"), (f"{SESSION}/v1/memory.get", "T2")]
    assert asked == [{"profile": "default", "refused": "T1", "server": SESSION}]


def test_a_second_401_stands(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    args, token = _connected(home)
    asked, seen = refreshes(monkeypatch), bearer_server(monkeypatch, set())
    status, _out = _client.post_op(args.server_url, "memory.get", {}, token)
    assert status == 401
    assert [bearer for _url, bearer in seen] == ["T1", "T2"] and len(asked) == 1


def test_a_401_for_a_token_that_is_no_session_is_not_resent(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args, _token = _connected(home)
    asked, seen = refreshes(monkeypatch), bearer_server(monkeypatch, {"T2"})
    assert _client.post_op(args.server_url, "memory.get", {}, "minted.tok")[0] == 401
    assert _client.get_json(f"{args.server_url}/v1/health", "")[0] == 401
    assert [bearer for _url, bearer in seen] == ["minted.tok", ""] and asked == []


def test_a_failed_refresh_fails_closed_and_says_why_once(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a session that cannot refresh is asked again on a later 401, or the
    call goes on with another credential."""
    from loom.errors import AuthInvalid

    args, token = _connected(home)
    _saved(home, config={"token": "cfg.tok"}, token="file.tok")
    why = _ENDED
    asked = refreshes(monkeypatch, AuthInvalid(why))
    seen = bearer_server(monkeypatch, {"T2", "cfg.tok", "file.tok"})
    assert _client.post_op(args.server_url, "memory.get", {}, token)[0] == 401
    assert _client.post_op(args.server_url, "memory.get", {}, token)[0] == 401
    assert [bearer for _url, bearer in seen] == ["T1", "T1"] and len(asked) == 1
    assert capsys.readouterr().err == why + "\n"
    assert _client._session is None


def test_a_refused_refresh_prints_the_sign_in_at_the_session_s_server(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a client command whose session the server ended prints another line
    than the SDK raises, or a sign-in that leaves out the server or the profile of the
    session: the SDK drops the stored entry before it raises, so the line alone says
    where to sign in again."""
    from loom import credentials

    args, token = _connected(home)

    def sign_in_server(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            # Marked as this build's answer: one without the mark is a previous build's.
            mark = {"Loom-Sessions": "1"}
            return httpx.Response(400, json={"error": "invalid_grant"}, headers=mark)
        return httpx.Response(
            200,
            json={
                name: f"{SESSION}/oauth/{route}"
                for name, route in (
                    ("device_authorization_endpoint", "device_authorization"),
                    ("token_endpoint", "token"),
                    ("revocation_endpoint", "revoke"),
                )
            },
        )

    real = httpx.Client

    def client(*given: Any, **kw: Any) -> httpx.Client:
        return real(*given, transport=httpx.MockTransport(sign_in_server), **kw)

    monkeypatch.setattr(credentials.httpx, "Client", client)
    seen = bearer_server(monkeypatch, set())
    assert _client.post_op(args.server_url, "memory.get", {}, token)[0] == 401
    assert [bearer for _url, bearer in seen] == ["T1"]
    assert capsys.readouterr().err == _ENDED + "\n"
    assert _client._session is None and credentials.signed_in_server() is None


def test_a_refresh_is_not_asked_for_another_server(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _args, token = _connected(home)
    asked = refreshes(monkeypatch)
    for url in (
        "https://other.example/v1/memory.get",
        f"{SESSION}.evil.example/v1/memory.get",
        f"{SESSION}:8443/v1/memory.get",
        SESSION,
    ):
        assert _client.renewed(token, url) == ""
    assert asked == []


def test_an_earlier_token_is_sent_at_its_current_value(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command that keeps the token `connect` gave it pays no 401 per call after a
    refresh, and the newer token still goes nowhere but the session's server."""
    args, token = _connected(home)
    asked, seen = refreshes(monkeypatch), bearer_server(monkeypatch, {"T2"})
    assert _client.renewed(token, f"{SESSION}/v1/memory.get") == "T2"
    assert _client.post_op(args.server_url, "memory.get", {}, token)[0] == 200
    assert _client.post_op("https://other.example", "memory.get", {}, token)[0] == 401
    assert [bearer for _url, bearer in seen] == ["T2", "T1"] and len(asked) == 1


def test_a_later_connect_keeps_the_tokens_given_out(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    args, first = _connected(home)
    sign_in(home, default=(SESSION, "T2"))  # another process refreshed the session
    assert _client.connect(args) == ("T2", _client.SESSION_SOURCE)
    asked = refreshes(monkeypatch, "T3")
    # The first call's token is still known: its 401 gets the current one, with no refresh.
    assert _client.renewed(first, f"{SESSION}/v1/memory.get") == "T2" and asked == []


def test_two_threads_refused_with_one_token_refresh_once(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when two calls refused with one token each refresh: the second refresh
    would present a token the first already spent."""
    from loom import credentials

    _args, token = _connected(home)
    refreshing, second_asked, calls = threading.Event(), threading.Event(), []

    def access_token(profile: str | None = None, *, refused: str = "", server: str | None = None):
        calls.append(refused)
        refreshing.set()
        # Held until the other thread is asking too, so both are in `renewed` at once.
        assert second_asked.wait(timeout=30)
        return "T2"

    monkeypatch.setattr(credentials, "access_token", access_token)
    url, got = f"{SESSION}/v1/memory.set", []

    def refused(announce: bool) -> None:
        if announce:
            second_asked.set()
        got.append(_client.renewed(token, url))

    first = threading.Thread(target=refused, args=(False,))
    first.start()
    assert refreshing.wait(timeout=30)  # the first thread holds the refresh
    second = threading.Thread(target=refused, args=(True,))
    second.start()
    first.join(timeout=30)
    second.join(timeout=30)
    assert got == ["T2", "T2"] and calls == ["T1"]


# ---- a session's token as a header carries it -----------------------------------------

_PADDED = pytest.mark.parametrize(
    "stored",
    [" sk-madeup-key\n", "  sk-madeup-key  "],
    ids=["a line feed after it", "spaces around it"],
)
_MEMORY_GET = f"{SESSION}/v1/memory.get"


@_PADDED
@pytest.mark.parametrize("profile", [None, "staging"], ids=["default profile", "--profile"])
def test_a_session_token_is_sent_without_the_white_space_at_its_ends(
    home: Path, monkeypatch: pytest.MonkeyPatch, stored: str, profile: str | None
) -> None:
    """Fails when `connect` answers a session's token with the white space the
    credentials file holds at its ends, or a request carries it."""
    sign_in(home, **{profile or "default": (SESSION, stored)})
    args = _ns(profile=profile)
    token, source = _client.connect(args)
    assert (token, source) == ("sk-madeup-key", _client.SESSION_SOURCE)
    seen = bearer_server(monkeypatch, {"sk-madeup-key"})
    assert _client.post_op(args.server_url, "memory.get", {}, token) == (200, {"ok": True})
    assert seen == [(_MEMORY_GET, "sk-madeup-key")]


@_PADDED
def test_a_401_to_a_stripped_token_asks_the_refresh_with_the_token_as_stored(
    home: Path, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when the header carries the white space, or when the refresh names the
    header's text as the refused token: the SDK compares it with the stored text, so it
    would answer the refused token again."""
    sign_in(home, default=(SESSION, stored))
    args = _ns()
    token, _source = _client.connect(args)
    asked, seen = refreshes(monkeypatch), bearer_server(monkeypatch, {"T2"})
    assert _client.post_op(args.server_url, "memory.get", {}, token) == (200, {"ok": True})
    assert [bearer for _url, bearer in seen] == ["sk-madeup-key", "T2"]
    assert asked == [{"profile": "default", "refused": stored, "server": SESSION}]


def test_a_refreshed_token_a_header_cannot_carry_is_not_sent(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refreshed token that holds a character outside printable ASCII goes
    on a request, when the session is asked again on a later 401, when the call goes on
    with another credential, or when a line holds a part of the token."""
    args, token = _connected(home)
    _saved(home, config={"token": "cfg.tok"}, token="file.tok")
    refreshed = "sk-made\nup-key"
    asked = refreshes(monkeypatch, refreshed)
    seen = bearer_server(monkeypatch, {"T2", "cfg.tok", "file.tok"})
    assert _client.post_op(args.server_url, "memory.get", {}, token)[0] == 401
    assert _client.post_op(args.server_url, "memory.get", {}, token)[0] == 401
    assert [bearer for _url, bearer in seen] == ["T1", "T1"] and len(asked) == 1
    out = capsys.readouterr()
    assert out.err == f"the token from login:default {NOT_HEADER_TEXT}\n" and out.out == ""
    assert no_part(out.err)
    assert _client._session is None


def test_a_session_token_of_white_space_only_is_no_token(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a session token that is only white space goes on a header, when a
    saved token stands in for it, or when the empty text counts as one of the session's
    tokens: a 401 to a call sent without a token would then be refreshed and resent."""
    sign_in(home, default=(SESSION, " \n "))
    _saved(home, config={"token": "cfg.tok"}, token="file.tok")
    args = _ns()
    assert _client.connect(args) == ("", _client.SESSION_SOURCE)
    asked, sent = refreshes(monkeypatch), []
    monkeypatch.setattr(_client, "_send_once", lambda req, _timeout: sent.append(req) or (401, {}))
    assert _client.get_json(f"{args.server_url}/v1/health", "")[0] == 401
    assert [req.has_header("Authorization") for req in sent] == [False]
    assert _client.renewed("", _MEMORY_GET) == "" and asked == []


def test_a_refresh_that_answers_white_space_only_leaves_the_401_standing(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refreshed token that is only white space is answered as the token to
    send again, or when the empty text then counts as one of the session's tokens and is
    refreshed in its turn."""
    _args, token = _connected(home)
    asked = refreshes(monkeypatch, "  ")
    assert _client.renewed(token, _MEMORY_GET) == ""
    assert _client.renewed("", _MEMORY_GET) == "" and len(asked) == 1


@pytest.mark.parametrize("left_by", ["a refresh", "a later connect"])
def test_an_earlier_token_is_never_replaced_by_an_empty_bearer(
    home: Path, monkeypatch: pytest.MonkeyPatch, left_by: str
) -> None:
    """Fails when a call that carries a token `connect` gave goes out with an empty
    bearer in its place once the session's current token is only white space, whether a
    refresh answered it or a later `connect` read it, or when that call's 401 asks a
    refresh."""
    args, token = _connected(home)
    asked = refreshes(monkeypatch, "  ")
    if left_by == "a refresh":
        assert _client.renewed(token, _MEMORY_GET) == ""
    else:
        sign_in(home, default=(SESSION, " \n "))  # as another process left the file
        assert _client.connect(args) == ("", _client.SESSION_SOURCE)
    before, seen = len(asked), bearer_server(monkeypatch, set())
    assert _client.post_op(args.server_url, "memory.get", {}, token)[0] == 401
    assert seen == [(_MEMORY_GET, "T1")] and len(asked) == before


def _refreshing_server(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The session's server under the SDK's HTTP client: it names its sign-in endpoints
    and answers a refresh with new tokens; the path of every request is returned."""
    asked: list[str] = []
    endpoints = {
        f"{name}_endpoint": f"{SESSION}/oauth/{name}"
        for name in ("device_authorization", "token", "revocation")
    }

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path != "/oauth/token":
            return httpx.Response(200, json=endpoints)
        tokens = {"access_token": "T2", "refresh_token": "refresh-2", "expires_in": 3600}
        return httpx.Response(200, json=tokens, headers={"Loom-Sessions": "1"})

    real = httpx.Client

    def client(*args: Any, **kwargs: Any) -> httpx.Client:
        return real(*args, **kwargs, transport=httpx.MockTransport(answer))

    monkeypatch.setattr(httpx, "Client", client)
    return asked


def test_an_sdk_without_the_header_rule_ends_the_command_before_a_token_is_read(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a command that reads a session, given an SDK that has no
    `header_token`, asks a refresh or rewrites the credentials file before it ends, goes
    on with the token as read or with a saved token, or ends in a text that holds a part
    of the token. The stored session is inside the SDK's refresh margin, so reading its
    token asks a refresh."""
    from loom import credentials

    sign_in(home, default=(SESSION, "sk-madeup-key"))
    stored = home / ".loom" / "credentials"
    held = json.loads(stored.read_text())
    held["profiles"]["default"]["expires_at"] = int(time.time()) + 30
    stored.write_text(json.dumps(held))
    as_stored = stored.read_bytes()
    _saved(home, config={"token": "cfg.tok"}, token="file.tok")
    asked = _refreshing_server(monkeypatch)
    monkeypatch.delattr(credentials, "header_token")
    with pytest.raises(AttributeError) as ended:
        _client.connect(_ns())
    assert no_part("".join(traceback.format_exception(ended.value)))
    assert asked == [] and stored.read_bytes() == as_stored
    assert _client._session is None


# ---- a token that is no session, as a header carries it -------------------------------

_BY_SOURCE = pytest.mark.parametrize("source", TOKEN_SOURCES)


@_BY_SOURCE
def test_a_token_a_header_cannot_carry_is_refused_where_it_is_resolved(
    home: Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    """Fails when `resolve_token` answers, from any of its sources, a token that holds a
    character outside printable ASCII, or ends other than with exit 1 and the one line
    that names the source; or when `found_token`, whose callers compare the token or
    judge it themselves, refuses it or prints."""
    token = "sk-made\nup-key"
    explicit, env, named = token_at(source, token, home)
    assert _client.found_token(explicit, home, env) == (token, named)
    quiet = capsys.readouterr()
    assert quiet.out == quiet.err == ""
    with pytest.raises(SystemExit) as refused:
        _client.resolve_token(explicit, home, env)
    assert refused.value.code == 1
    out = capsys.readouterr()
    assert out.err == f"the token from {named} {NOT_HEADER_TEXT}\n" and out.out == ""
    assert no_part(out.err)


def test_a_refused_flag_token_reads_no_session_token_and_no_saved_token(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `connect`, given a `--token` a header cannot carry, reads the stored
    session's token or goes on with it or with a saved one."""
    from loom import credentials

    sign_in(home, default=(SESSION, "T1"))
    _saved(home, config={"token": "cfg.tok"}, token="file.tok")

    def access_token(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("the session's token was read")

    monkeypatch.setattr(credentials, "access_token", access_token)
    token = "sk-made\nup-key"
    with pytest.raises(SystemExit) as refused:
        _client.connect(_ns(token=token))
    assert refused.value.code == 1
    out = capsys.readouterr()
    assert out.err == f"the token from --token {NOT_HEADER_TEXT}\n" and out.out == ""
    assert _client._session is None


def test_without_the_sdk_the_refusal_is_the_same(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the refusal reads the SDK's rule: an install without the SDK, whose
    only credential is a token that is no session, would send what the SDK refuses."""
    monkeypatch.setitem(sys.modules, "loom", None)
    monkeypatch.setitem(sys.modules, "loom.credentials", None)
    token = "sk-made\nup-key"
    monkeypatch.setenv("LOOM_API_KEY", token)
    with pytest.raises(SystemExit) as refused:
        _client.connect(_ns())
    assert refused.value.code == 1
    out = capsys.readouterr()
    assert out.err == f"the token from LOOM_API_KEY {NOT_HEADER_TEXT}\n" and out.out == ""


def test_the_rule_and_the_words_of_the_refusal_are_the_sdks() -> None:
    """Fails when this package, which installs without the SDK and so holds the rule
    itself, refuses a token the SDK sends, sends one the SDK refuses, or words the
    refusal other than the SDK does."""
    from loom import credentials
    from loom.errors import AuthInvalid

    for point in (*range(0x250), 0x2028, 0x20AC, 0xFEFF, 0x1F600):
        for value in (chr(point), f"sk-made{chr(point)}up-key"):
            carried = _client.token_refusal(value, "LOOM_API_KEY") == ""
            assert carried == credentials._header_text(value), hex(point)
    stored = "word-a\nword-b"
    with pytest.raises(AuthInvalid) as refused:
        credentials.header_token("work", stored)
    assert _client.token_refusal(stored, "login:work") == str(refused.value)


def test_only_the_callers_that_compare_or_judge_a_token_read_one_unjudged() -> None:
    """Fails when a module of `server/cli` other than the one that defines it and the
    two whose callers compare a token or judge it themselves reads one through
    `found_token`, which refuses nothing: that module could put on a header a token
    nothing judged."""
    root = Path(_client.__file__).parent
    named = set()
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            name = getattr(node, "id", None) or getattr(node, "attr", None)
            if isinstance(node, (ast.alias, ast.FunctionDef)):
                name = node.name
            if name == "found_token":
                named.add(str(path.relative_to(root)))
    assert named == {"_client.py", "install.py", "doctor_client.py"}


def test_a_saved_token_a_header_cannot_carry_is_never_the_runs(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the end of a printed `loom install` line, which only compares the
    run's token with the saved one, ends the command on a saved token a header cannot
    carry, prints, or leaves the option out."""
    from server.cli import install

    token = "sk-made\nup-key"
    _saved(home, token=token)
    assert install.printed_token("clean") == ["--token", "<token>"]
    out = capsys.readouterr()
    assert out.out == out.err == ""


def test_a_token_of_printable_ascii_is_answered_without_its_ends(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the refusal judges a token before its ends are stripped, or refuses a
    space inside one."""
    assert _client.resolve_token("  sk-madeup-key\n", home, {}) == ("sk-madeup-key", "--token")
    assert _client.resolve_token("sk-made up-key", home, {}) == ("sk-made up-key", "--token")
    assert capsys.readouterr().err == ""


@_BY_SOURCE
def test_a_padded_token_is_sent_without_the_white_space_at_its_ends(
    home: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Fails when `connect` refuses, from any of its sources, a token that is printable
    ASCII once its ends are stripped, or a request carries the white space."""
    flag, env, named = token_at(source, "  sk-madeup-key\n", home)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    args = _ns(server_url=SESSION, token=flag)
    token, found_in = _client.connect(args)
    assert (token, found_in) == ("sk-madeup-key", named)
    seen = bearer_server(monkeypatch, {"sk-madeup-key"})
    assert _client.post_op(args.server_url, "memory.get", {}, token) == (200, {"ok": True})
    assert seen == [(_MEMORY_GET, "sk-madeup-key")]


# ---- the three flags, on every client command -----------------------------------------


def test_server_and_server_url_are_one_flag_and_default_to_none() -> None:
    parser = argparse.ArgumentParser()
    _client.add_client_options(parser)
    assert vars(parser.parse_args([])) == {"server_url": None, "token": None, "profile": None}
    by_dest = {a.dest: a.option_strings for a in parser._actions}
    assert by_dest["server_url"] == ["--server-url", "--server"]
    for spelling in ("--server", "--server-url"):
        assert parser.parse_args([spelling, "https://a.example"]).server_url == "https://a.example"
    assert parser.parse_args(["--profile", "staging"]).profile == "staging"


def _parsers(node: dict[str, Any]) -> Any:
    yield node
    for argument in node["arguments"]:
        for child in (argument.get("subcommands") or {}).values():
            yield from _parsers(child)


def test_every_client_command_declares_the_three_flags() -> None:
    """Fails when a command of the server package that calls a server declares its own
    `--server-url` or `--token` rather than `add_client_options`."""
    tree = json.loads(
        (Path(__file__).parent / "snapshots" / "cli_tree.json").read_text(encoding="utf-8")
    )
    token_only = {"install", "doctor", "demo", "reextract", "import-recall", "import-brain"}
    url_only = {"init", "install", "doctor"}
    declared = 0
    for parser in _parsers(tree):
        command = parser["prog"].removeprefix("loom ")
        options = {o: a for a in parser["arguments"] for o in a["option_strings"]}
        if "--token" in options and "--profile" not in options:
            assert command in token_only, f"{command} takes --token and no --profile"
        if "--server-url" in options and "--server" not in options:
            assert command in url_only, f"{command} takes --server-url and no --server"
        if command in token_only | url_only or not {"--token", "--server-url"} & set(options):
            continue
        for spelling in ("--server-url", "--server", "--token", "--profile"):
            assert spelling in options, f"{command} lacks {spelling}"
            assert options[spelling]["default"] is None, f"{command} computes {spelling}"
        declared += 1
    assert declared, "the snapshot holds no client command"


_CLIENT_COMMAND_MODULES = (
    "knowledge_source.py",
    "knowledge_source_inspect.py",
    "knowledge_source_locate.py",
    "knowledge_source_push.py",
    "knowledge_schema_checks.py",
    "knowledge_query_history.py",
    "knowledge_vector_search.py",
    "workers_cmd.py",
    "shell.py",
    "okf.py",
    "import_native_memory.py",
    "_ingest_sessions.py",
)


@pytest.mark.parametrize("module", _CLIENT_COMMAND_MODULES)
def test_no_client_command_module_resolves_on_its_own(module: str) -> None:
    """Fails when a client command finds its server or its token past `connect`."""
    source = (Path(_client.__file__).parent / module).read_text(encoding="utf-8")
    names = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name)
    assert not names & {"resolve_token", "resolve_server_url", "default_base_url"}


# A module of `server/cli` that sends an op and neither prints the notes of its answers
# nor counts them into a run's tally, with why.
_NO_NOTES = {
    "_ingest_sessions.py": "sends only through `_ingest_http`, whose senders count the run's notes",
    "demo.py": "a walkthrough of one document that prints each step as it is answered: a "
    "fixed set of ops, not a transfer",
    "doctor.py": "hands the call to the client checks, which grade each probe: a fixed set "
    "of probes, not a transfer",
    "instance_merge.py": "a transfer from a source that runs this build's release, checked "
    "before the first op (`_same_release`): no field it is sent goes unapplied, and the "
    "bundle it answers is checked against its plan",
    "up.py": "prints an example and sends nothing",
}
# In a module that prints the notes, the one function that puts an op on the wire.
_SENDERS = {
    "_client.py": {"post_op"},
    "knowledge_source.py": {"_call"},
    "knowledge_source_archive.py": {"_Run.send"},
    "knowledge_schema_checks.py": {"_Calls._post"},
    "shell.py": {"_search_post"},
}
# The functions whose own body counts an answer's notes into the run's tally
# (`count_notes`): the senders of the commands that send many calls and print counts.
_COUNTING = {
    "_ingest_http.py": {"post_op", "post_turn"},
    "import_native_memory.py": {"OpCaller.send"},
    "okf.py": {"_Client.post"},
    "import_recall.py": {"_make_http_writer._http_writer"},
    "code_ship.py": {"HttpServing.call"},
    "evaluate.py": {"Run.call"},
}
# The commands that end with the run's tally: each entry function under `@run_notes()`.
_RUNS = {
    "shell.py": {"_cmd_ingest_transcript"},
    "import_native_memory.py": {"cmd_import_native_memory"},
    "okf.py": {"_cmd_export_okf", "_cmd_import_okf"},
    "import_recall.py": {"_cmd_import_recall"},
    "import_brain.py": {"_cmd_import_brain"},
    "maintenance.py": {"_cmd_reextract"},
    "code_ship.py": {"_cmd_ship"},
    "evaluate.py": {"_cmd_evaluate_memory"},
}
# `/v1/<group>.<op>` with nothing of a path after it: `/v1/health`, `/v1/admin/...`,
# `/v1/auth/...` and `/cells/v1/...` are routes, not ops.
_OP_PATH = re.compile(r"(?<!/cells)/v1/\w+(?:\.\w+)+(?!\w|\.\w|/)")
_Scope = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def _docstrings(tree: ast.Module) -> set[int]:
    """The ids of the string nodes that are a module's, a class's or a function's docstring."""
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | _Scope) or not node.body:
            continue
        first = node.body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
            found.add(id(first.value))
    return found


def _names_an_op(node: ast.AST, docstrings: set[int]) -> bool:
    """Whether a string node puts an op on the wire: `/v1/<group>.<op>`, or `/v1/` at the
    end of an f-string part with a formatted value after it."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return id(node) not in docstrings and bool(_OP_PATH.search(node.value))
    if not isinstance(node, ast.JoinedStr):
        return False
    return any(
        isinstance(part, ast.Constant)
        and str(part.value).endswith("/v1/")
        and isinstance(after, ast.FormattedValue)
        for part, after in pairwise(node.values)
    )


def _own(scope: ast.AST) -> Iterator[ast.AST]:
    """The nodes of a scope's own body, down to each function or class nested in it,
    whose body is its own."""
    for child in ast.iter_child_nodes(scope):
        yield child
        if not isinstance(child, _Scope):
            yield from _own(child)


def _scopes(scope: ast.AST, prefix: str = "") -> Iterator[tuple[str, ast.AST]]:
    """A module as "", and each function and class of it under its qualified name."""
    yield prefix.removesuffix("."), scope
    for node in _own(scope):
        if isinstance(node, _Scope):
            yield from _scopes(node, f"{prefix}{node.name}.")


def _named(node: ast.AST, name: str) -> bool:
    """Whether an expression is `name` or an attribute called `name`."""
    return (isinstance(node, ast.Name) and node.id == name) or (
        isinstance(node, ast.Attribute) and node.attr == name
    )


def _sends(tree: ast.Module) -> tuple[bool, bool, bool, set[str]]:
    """Whether a module sends an op (it names or defines `post_op`, or holds a string
    that names an op), whether it names or defines `print_notes`, whether it names or
    defines `count_notes`, and the functions whose own body calls `post_op` or holds such
    a string."""
    docstrings = _docstrings(tree)
    names: set[str] = set()
    sends = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names.add(node.name)
        sends = sends or _names_an_op(node, docstrings)
    senders = set()
    for name, scope in _scopes(tree):
        for node in _own(scope):
            calls = isinstance(node, ast.Call) and _named(node.func, "post_op")
            if calls or _names_an_op(node, docstrings):
                senders.add(name)
    return sends or "post_op" in names, "print_notes" in names, "count_notes" in names, senders


def _run_notes_sites(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The functions whose own body calls `count_notes`, and the functions decorated with
    a call of `run_notes`."""
    counting, runs = set(), set()
    for name, scope in _scopes(tree):
        if any(isinstance(n, ast.Call) and _named(n.func, "count_notes") for n in _own(scope)):
            counting.add(name)
        decorators = getattr(scope, "decorator_list", [])
        if any(isinstance(d, ast.Call) and _named(d.func, "run_notes") for d in decorators):
            runs.add(name)
    return counting, runs


def test_a_module_that_sends_an_op_prints_the_notes_or_says_why() -> None:
    """Fails when a module of `server/cli` sends an op and neither prints the notes of
    its answers (`print_notes`), nor counts them into the run's tally (`count_notes`), nor
    is named in `_NO_NOTES` with its reason; when a module named there no longer sends or
    now reports them; when a module that prints them sends from a second function, whose
    answers then reach no printer; when a sender of a command that sends many calls stops
    counting, or another function starts; and when one of those commands no longer ends
    with the run's tally (`@run_notes()`), or another function does."""
    trees = {
        path.name: ast.parse(path.read_text(encoding="utf-8"))
        for path in Path(_client.__file__).parent.glob("*.py")
    }
    scanned = {name: _sends(tree) for name, tree in trees.items()}
    silent = {
        name
        for name, (sends, prints, counts, _) in scanned.items()
        if sends and not (prints or counts)
    }
    unexplained, stale = sorted(silent - set(_NO_NOTES)), sorted(set(_NO_NOTES) - silent)
    assert not unexplained, f"send an op and print no note of its answers: {unexplained}"
    assert not stale, f"named in _NO_NOTES, and send no op or print the notes: {stale}"
    senders = {name: sent for name, (sends, prints, _, sent) in scanned.items() if sends and prints}
    assert senders == _SENDERS
    sites = {name: _run_notes_sites(tree) for name, tree in trees.items()}
    assert {name: counting for name, (counting, _) in sites.items() if counting} == _COUNTING
    assert {name: runs for name, (_, runs) in sites.items() if runs} == _RUNS


# Answers whose notes the two packages must word alike.
_NOTED_ANSWERS: list[object] = [
    {
        "ignored_args": ["nam", "zz_field"],
        "did_you_mean": {"nam": "name"},
        "degraded": ["zz_part", "knowledge: live_results_dropped"],
    },
    {"ignored_args": ["a\x1bb", "c\nd"], "did_you_mean": {"c\nd": "e\u2028f"}},
    {"degraded": ["rerank:\x1b[2J kept", "titles:\ncut", "line\u2028break", 7, None, {"a": 1}]},
    {"ignored_args": [7, "seven"], "did_you_mean": {"seven": 7}},
    {"results": []},
    {"ignored_args": [], "degraded": []},
    {"ignored_args": "zz_field", "degraded": "zz_part"},
    {"ignored_args": ["zz_field"], "did_you_mean": ["zz_field"], "degraded": {"zz_part": 1}},
    None,
    ["ignored_args"],
    "degraded",
]


def test_notes_are_the_sdk_packages_lines() -> None:
    """Fails when the server package words a note otherwise than the SDK's commands do:
    another sentence, a guess left out, an entry that is not text skipped, or a character
    that is not printable shown as it is or as a space."""
    from loom import cli_output

    for answer in _NOTED_ANSWERS:
        assert _client.notes(answer) == cli_output.notes(answer), answer
    assert _client.notes(_NOTED_ANSWERS[0]) == [
        "not applied by the server: nam (did you mean name?), zz_field",
        "degraded: zz_part",
        "degraded: knowledge: live_results_dropped",
    ]
    assert _client.notes(_NOTED_ANSWERS[2])[:3] == [
        "degraded: rerank:\\x1b[2J kept",
        "degraded: titles:\\ncut",
        "degraded: line\\u2028break",
    ]
    assert _client.notes(NOTED) == NOTES.splitlines()


def test_the_not_applied_line_is_the_sdk_packages(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when the server package words a field it sent and the server did not apply
    otherwise than the SDK's commands do, reports a field it did not send, exits other than
    1, or tells the person to resend a write the server stored."""
    from loom import cli_output

    assert _client.NOT_APPLIED_LINE == cli_output.NOT_APPLIED_LINE
    assert _client.THEN_RETRY == cli_output.THEN_RETRY
    for fields in ([], ["retention"], ["retention", "recording_links"]):
        assert _client.not_applied_line(fields) == cli_output.not_applied_line(fields)
        assert _client.stored_without(fields) == cli_output.stored_without(fields)
        assert _client.stored_without(fields, "the source") == cli_output.stored_without(
            fields, "the source"
        )
    for answer in [*_NOTED_ANSWERS, UNAPPLIED]:
        sent = ["retention", "zz_field", "nam", "seven"]
        assert _client.unapplied(answer, sent) == cli_output.unapplied(answer, sent), answer
    assert _client.unapplied({"ignored_args": ["b", "a"]}, ["a", "b", "c"]) == ["a", "b"]

    stored = _client.stored_without(["retention"], "the source")
    for refuse in (_client.refuse_unapplied, cli_output.refuse_unapplied):
        assert refuse(UNAPPLIED, ["retention"]) == 1
        assert capsys.readouterr() == (
            "",
            "not applied by this server: retention; try again after the upgrade\n",
        )
        assert refuse(UNAPPLIED, ["retention"], then=stored) == 1
        assert capsys.readouterr().err == (
            "not applied by this server: retention; the server stored the source without it\n"
        )
        assert refuse(UNAPPLIED, ["members_notified"]) is None
        assert refuse(None, ["retention"]) is None
        assert capsys.readouterr() == ("", "")


# ---- a refusal's line -------------------------------------------------------------------
# An op answers a refused body with an object: its code, a fixed message, the errors it
# lists and the count of those it left out. A route that is not an op answers the list.

_INVALID = {"code": "VALIDATION_FAILED", "message": "Input validation failed"}
_WRONG = "Input should be a valid string"


def _wrong_tags(n: int) -> list[dict[str, Any]]:
    return [{"type": "string_type", "loc": ["tags", i], "msg": _WRONG} for i in range(n)]


@pytest.mark.parametrize(
    ("detail", "line"),
    [
        (
            {**_INVALID, "errors": _wrong_tags(20), "errors_more": 5},
            f"HTTP 422 VALIDATION_FAILED: tags.0: {_WRONG}; and 24 more not listed",
        ),
        (
            {
                **_INVALID,
                "errors": [{"loc": ["limit"], "msg": "Input should be less than or equal to 100"}],
            },
            "HTTP 422 VALIDATION_FAILED: limit: Input should be less than or equal to 100",
        ),
        # A server one release behind lists every error and sends no count.
        (
            {**_INVALID, "errors": _wrong_tags(3)},
            f"HTTP 422 VALIDATION_FAILED: tags.0: {_WRONG}; and 2 more not listed",
        ),
        # An error that names no field is its message alone.
        (
            {**_INVALID, "errors": [{"loc": [], "msg": "Value error, pick one"}], "errors_more": 1},
            "HTTP 422 VALIDATION_FAILED: Value error, pick one; and 1 more not listed",
        ),
        (
            [{"loc": ["body", c], "msg": "Field required"} for c in "abc"],
            "HTTP 422 validation_error: body.a: Field required; and 2 more not listed",
        ),
    ],
)
def test_a_refusal_that_lists_its_errors_names_the_first_and_counts_the_others(
    detail: Any, line: str
) -> None:
    """Fails when the line of an op's validation refusal is the fixed message and names no
    field, or when a line that names one error says nothing of the others."""
    assert _client.detail_line(422, "Unprocessable Entity", detail) == line
    raw = json.dumps({"detail": detail}).encode()
    assert _client.error_line(422, "Unprocessable Entity", raw) == line


@pytest.mark.parametrize(
    ("status", "detail", "line"),
    [
        (
            422,
            [{"loc": ["body", "a"], "msg": "Field required"}],
            "HTTP 422 validation_error: body.a: Field required",
        ),
        # A count that is no whole number of 1 or more counts nothing.
        *(
            (
                422,
                {**_INVALID, "errors": _wrong_tags(1), "errors_more": n},
                f"HTTP 422 VALIDATION_FAILED: tags.0: {_WRONG}",
            )
            for n in (0, -1, True, "5", 2.5, None)
        ),
        # A policy refusal whose check could not run lists texts.
        (
            403,
            {
                "code": "POLICY_FORBIDDEN",
                "message": "the history policy could not be checked",
                "errors": ["policy gate: x"],
            },
            "HTTP 403 POLICY_FORBIDDEN: the history policy could not be checked",
        ),
        (
            422,
            {
                "code": "BAD_LINK",
                "message": "unreadable links: x",
                "errors": [{"loc": ["links", 0], "msg": "not a link"}],
                "errors_more": 3,
            },
            "HTTP 422 BAD_LINK: unreadable links: x",
        ),
        # An entry that says nothing never takes the message's place.
        (
            422,
            {**_INVALID, "errors": [{}, *_wrong_tags(2)], "errors_more": 5},
            "HTTP 422 VALIDATION_FAILED: Input validation failed",
        ),
        (
            422,
            {**_INVALID, "errors": ["a text", *_wrong_tags(2)]},
            "HTTP 422 VALIDATION_FAILED: Input validation failed",
        ),
        (422, {**_INVALID, "errors": []}, "HTTP 422 VALIDATION_FAILED: Input validation failed"),
        (422, {**_INVALID, "errors": "x"}, "HTTP 422 VALIDATION_FAILED: Input validation failed"),
        (422, [{}, {"loc": ["a"], "msg": "b"}], "HTTP 422 validation_error"),
        (422, ["a text"], "HTTP 422 Unprocessable Entity"),
        (422, [], "HTTP 422 Unprocessable Entity"),
        (502, "upstream said no", "HTTP 502 Bad Gateway: upstream said no"),
        (502, None, "HTTP 502 Bad Gateway"),
    ],
)
def test_any_other_detail_reads_as_its_own_line(status: int, detail: Any, line: str) -> None:
    """Fails when a detail that lists no error an object names loses its message, gains a
    count, or raises."""
    reason = {422: "Unprocessable Entity", 403: "Forbidden", 502: "Bad Gateway"}[status]
    assert _client.detail_line(status, reason, detail) == line


@pytest.mark.parametrize(
    ("raw", "detail"),
    [
        (b'{"detail": {"code": "X", "reason": "y"}}', {"code": "X", "reason": "y"}),
        (b"", {}),
        (b"<html>bad gateway</html>", {}),
        (b"\xff", {}),
        (b"null", {}),
        (b"[]", {}),
        (b'{"detail": "upstream said no"}', {}),
        (b'{"detail": [{"loc": ["body"], "msg": "Field required"}]}', {}),
    ],
)
def test_a_refusals_detail_is_its_error_object_or_empty(raw: bytes, detail: Any) -> None:
    """Fails when a body that is not Loom's error envelope (a proxy's page, a body that is
    not JSON, a plain or listed `detail`) raises or reads as an error object."""
    assert _client.refusal_detail(raw) == detail


def test_a_refusals_words_are_cut_and_escaped_and_its_count_is_kept() -> None:
    """Fails when the count is lost to the 200-character cut, or when a character of the
    server's text that is not printable reaches the terminal as it is."""
    long = {**_INVALID, "errors": [{"loc": ["value"], "msg": "x" * 300}], "errors_more": 2}
    assert _client.detail_line(422, "", long) == (
        f"HTTP 422 VALIDATION_FAILED: value: {'x' * 193}; and 2 more not listed"
    )
    listed = [{"loc": ["value"], "msg": "x" * 300}, {"loc": ["b"], "msg": "y"}]
    assert _client.detail_line(422, "", listed) == (
        f"HTTP 422 validation_error: value: {'x' * 193}; and 1 more not listed"
    )
    hostile = [{"loc": ["ta\x1b[2Jgs", 0], "msg": "red \x1b[31m\nsecond line"}]
    shown = "ta\\x1b[2Jgs.0: red \\x1b[31m\\nsecond line"
    assert _client.detail_line(422, "", {**_INVALID, "errors": hostile}) == (
        f"HTTP 422 VALIDATION_FAILED: {shown}"
    )
    assert _client.detail_line(422, "", hostile) == f"HTTP 422 validation_error: {shown}"


_KEY_NOTE = " (at a key whose name is not shown)"
_NAME_NOTE = " (at a name that is not shown)"


@pytest.mark.parametrize(
    ("loc", "msg", "said"),
    [
        # A key the refusal lists whole, past the field's 100 characters of the line.
        (["filter", "k" * 2044], _WRONG, f"filter{_NAME_NOTE}: {_WRONG}"),
        (["filter", "k" * 93], _WRONG, f"filter.{'k' * 93}: {_WRONG}"),
        (["filter", "k" * 94], _WRONG, f"filter{_NAME_NOTE}: {_WRONG}"),
        # The share bounds the field up to its last name: an index after it can pass it.
        (["filter", "k" * 93, 0], _WRONG, f"filter.{'k' * 93}.0: {_WRONG}"),
        # Counted as the line writes it: each escape takes four characters.
        (["filter", "\x1b" * 23], _WRONG, f"filter.{'\\x1b' * 23}: {_WRONG}"),
        (["filter", "\x1b" * 24], _WRONG, f"filter{_NAME_NOTE}: {_WRONG}"),
        # A server that ended the field itself: its note follows the field.
        (["filter"], _WRONG + _KEY_NOTE, f"filter{_KEY_NOTE}: {_WRONG}"),
        # A long message is cut after the note, never through it.
        (["filter"], "x" * 300 + _KEY_NOTE, f"filter{_KEY_NOTE}: {'x' * 300}"[:200]),
        (["filter", "k" * 2044], "x" * 300, f"filter{_NAME_NOTE}: {'x' * 300}"[:200]),
        # White space in a key is the caller's text: kept, and escaped where it is not printable.
        (["filter", "tag "], _WRONG, f"filter.tag : {_WRONG}"),
        (["filter", "tag\n"], _WRONG, f"filter.tag\\n: {_WRONG}"),
    ],
    ids=[
        "listed",
        "at-the-share",
        "past-the-share",
        "index-past-the-share",
        "escaped-at",
        "escaped-past",
        "noted",
        "noted-long",
        "past-the-share-long",
        "trailing-space",
        "line-break",
    ],
)
def test_a_refusals_line_names_a_key_whole_or_not_at_all_and_keeps_the_reason(
    loc: list[Any], msg: str, said: str
) -> None:
    """Fails when the line of a refusal cuts a segment of its field, loses the reason to
    a long key, or loses the note to a long reason: a name that would take the field past
    its 100 characters ends it at its parent, while an index after the last name may take
    it past, and the note follows the field."""
    detail = {**_INVALID, "errors": [{"loc": loc, "msg": msg}], "errors_more": 2}
    assert _client.detail_line(422, "", detail) == (
        f"HTTP 422 VALIDATION_FAILED: {said}; and 2 more not listed"
    )


def test_every_surface_counts_the_errors_left_out_in_the_same_words() -> None:
    """Fails when the `loom` command line, a client command of this package and the
    dashboard count the errors a refusal leaves out in different words."""
    from loom.cli_docs import CLI_TEXT

    assert _client.MORE_ERRORS == CLI_TEXT["cli.refused_more"].strip() == "and {n} more not listed"
    dashboard = Path(__file__).resolve().parents[2] / "frontend/src/lib/errorWords.ts"
    assert f'const MORE_ERRORS = "{_client.MORE_ERRORS}";' in dashboard.read_text(encoding="utf-8")


def test_print_notes_prints_each_line_once_after_the_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a line two answers share is printed twice, when an answer that is not an
    object prints a line, when a note goes to standard output or ahead of what standard
    output holds, or when the lines differ from the SDK package's for the same answers."""
    from loom import cli_output

    shared = {"degraded": ["zz_part"]}
    answers = (NOTED, None, shared, {"ignored_args": ["zz_field", "other"], **shared})
    print("the command's output")
    _client.print_notes(*answers)
    printed = capsys.readouterr()
    assert printed.out == "the command's output\n"
    assert printed.err == NOTES + "not applied by the server: zz_field, other\n"
    cli_output.print_notes(*answers)
    assert capsys.readouterr().err == printed.err
    _client.print_notes()
    _client.print_notes(None, {}, {"results": []})
    assert capsys.readouterr() == ("", "")

    # Standard output is flushed first, so a pipe that holds both streams reads the
    # command's output ahead of its notes.
    events: list[str] = []
    out, err = _Recording(events, "out"), _Recording(events, "err")
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        _client.print_notes(NOTED)
    assert events[0] == "out flushed" and "out written" not in events
    assert err.getvalue() == NOTES


class _Recording(io.StringIO):
    """A stream that records each write and each flush under its name."""

    def __init__(self, events: list[str], name: str) -> None:
        super().__init__()
        self.events, self.name = events, name

    def flush(self) -> None:
        self.events.append(f"{self.name} flushed")

    def write(self, text: str) -> int:
        self.events.append(f"{self.name} written")
        return super().write(text)


def test_run_notes_prints_each_distinct_line_with_its_calls(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a run of many calls prints a note once a call, or without the number of
    calls that carried it, words one call as "1 calls", prints a line before the block
    ends or on standard output, or writes it ahead of what standard output holds."""
    other = {"degraded": ["zz_other: skipped (timeout)"]}
    with _client.run_notes():
        print("the command's counts")
        for answer in (NOTED, other, NOTED):
            _client.count_notes(answer)
        assert capsys.readouterr() == ("the command's counts\n", "")
    assert capsys.readouterr() == (
        "",
        in_calls(DEGRADED_NOTE, 2)
        + in_calls(IGNORED_NOTE, 2)
        + "degraded: zz_other: skipped (timeout) (in 1 call)\n",
    )

    events: list[str] = []
    out, err = _Recording(events, "out"), _Recording(events, "err")
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), _client.run_notes():
        print("the command's counts")
        _client.count_notes(NOTED)
    first = events.index("err written")
    assert events[first - 1] == "out flushed" and "out written" not in events[first:]
    assert out.getvalue() == "the command's counts\n"
    assert err.getvalue() == in_calls(DEGRADED_NOTE, 1) + in_calls(IGNORED_NOTE, 1)


def test_run_notes_orders_by_calls_then_text(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when the lines follow the order the answers arrived in, so a run that sends
    from threads prints them otherwise each time: the highest number of calls comes
    first, and lines with the same number are ordered by their text."""
    answers: list[object] = [
        {"degraded": ["b"]},
        {"degraded": ["a", "c"]},
        {"degraded": ["c"]},
        {"ignored_args": ["z"]},
        {"degraded": ["c"], "ignored_args": ["z"]},
    ]
    printed = []
    for order in (answers, answers[::-1]):
        with _client.run_notes():
            for answer in order:
                _client.count_notes(answer)
        printed.append(capsys.readouterr().err)
    assert (
        printed[0]
        == printed[1]
        == (
            "degraded: c (in 3 calls)\n"
            "not applied by the server: z (in 2 calls)\n"
            "degraded: a (in 1 call)\n"
            "degraded: b (in 1 call)\n"
        )
    )


def test_a_line_counts_once_an_answer(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when an answer that holds one entry twice counts as two calls."""
    with _client.run_notes():
        _client.count_notes({"degraded": ["zz_part", "zz_part"]})
        _client.count_notes({"degraded": ["zz_part"]})
    assert capsys.readouterr().err == in_calls(DEGRADED_NOTE, 2)


def test_run_notes_shows_twenty_lines_and_counts_the_rest(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when a run whose every answer carries another reason fills the terminal,
    when the closing line miscounts the distinct notes it left out or words one as
    "1 more distinct notes", or when a run of exactly twenty gets a closing line."""
    assert _client.NOTE_LINES_SHOWN == 20

    def run(distinct: int) -> list[str]:
        with _client.run_notes():
            for i in range(distinct):
                _client.count_notes({"degraded": [f"part {i:02d}"]})
            _client.count_notes({"degraded": ["part 00"]})
        return capsys.readouterr().err.splitlines()

    shown = ["degraded: part 00 (in 2 calls)"]
    shown += [f"degraded: part {i:02d} (in 1 call)" for i in range(1, 20)]
    assert run(20) == shown
    assert run(21) == [*shown, "and 1 more distinct note not shown"]
    assert run(23) == [*shown, "and 3 more distinct notes not shown"]


@pytest.mark.parametrize(
    "leave",
    [None, SystemExit(4), KeyboardInterrupt(), RuntimeError("boom"), asyncio.CancelledError()],
    ids=["return", "exit", "interrupt", "error", "cancelled"],
)
def test_run_notes_prints_on_every_way_out(
    leave: BaseException | None, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a command that returns, exits, is interrupted or raises ends without
    the notes of the calls answered before it, when the block changes what the command
    returns or raises, or when a second run of the command starts from the first one's
    tally. The decorated function keeps its name, which the command-line snapshot reads."""

    @_client.run_notes()
    def command() -> int:
        """A command's entry."""
        _client.count_notes(NOTED)
        if leave is not None:
            raise leave
        return 3

    assert (command.__name__, command.__doc__) == ("command", "A command's entry.")
    assert command.__qualname__.endswith("<locals>.command")
    for _ in range(2):
        if leave is None:
            assert command() == 3
        else:
            with pytest.raises(type(leave)) as raised:
                command()
            assert raised.value is leave
        assert capsys.readouterr() == (
            "",
            in_calls(DEGRADED_NOTE, 1) + in_calls(IGNORED_NOTE, 1),
        )


def test_run_notes_counts_from_a_thread_pool(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when the run's tally is kept where the threads of a pool do not see it (a
    context variable is not inherited by them), so an import that sends from four threads
    would lose every note: 4 threads that each feed 250 answers give 1,000 calls."""
    together = threading.Barrier(4)

    def feed(_: int) -> None:
        together.wait(timeout=30)
        for _ in range(250):
            _client.count_notes(NOTED)

    with _client.run_notes(), ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(feed, range(4)))
    assert capsys.readouterr().err == (in_calls(DEGRADED_NOTE, 1000) + in_calls(IGNORED_NOTE, 1000))


def test_no_note_and_no_block_print_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a run whose answers hold neither key, or are no object, prints a line
    or flushes a stream the command did not, or when a call counted while no run is open
    is kept for the next one."""
    with _client.run_notes():
        for answer in ({"results": []}, {"ignored_args": [], "degraded": []}, None, ["degraded"]):
            _client.count_notes(answer)
    _client.count_notes(NOTED)
    with _client.run_notes():
        print("counts")
    assert capsys.readouterr() == ("counts\n", "")

    events: list[str] = []
    out, err = _Recording(events, "out"), _Recording(events, "err")
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), _client.run_notes():
        _client.count_notes({"results": []})
    assert events == []


def test_an_inner_block_gives_the_outer_one_back(capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a block opened inside another counts into the outer one, prints the
    outer one's lines, or leaves no collector behind it, so the outer run loses the
    notes of its later calls."""
    with _client.run_notes():
        _client.count_notes({"degraded": ["outer"]})
        with _client.run_notes():
            _client.count_notes({"degraded": ["inner"]})
        assert capsys.readouterr().err == "degraded: inner (in 1 call)\n"
        _client.count_notes({"degraded": ["outer"]})
    assert capsys.readouterr().err == "degraded: outer (in 2 calls)\n"
    _client.count_notes(NOTED)
    assert capsys.readouterr() == ("", "")


def test_no_refusal_prints_a_token(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from loom.errors import AuthInvalid

    secrets = ("ACCESS.S1", "refresh-staging", "FLAG.TOK", "ENV.TOK", "CFG.TOK", "FILE.TOK")
    sign_in(home, staging=("https://staging.example", "ACCESS.S1"))
    _saved(home, config={"token": "CFG.TOK"}, token="FILE.TOK")
    monkeypatch.setenv("LOOM_API_KEY", "ENV.TOK")
    for args in (
        _ns(profile="staging", token="FLAG.TOK"),
        _ns(profile="staging", server_url="https://other.example"),
        _ns(profile="work"),
    ):
        with pytest.raises(SystemExit):
            _client.connect(args)
    # A refresh that fails says why, and nothing of what it held.
    args = _ns(profile="staging")
    token, _source = _client.connect(args)
    refreshes(monkeypatch, AuthInvalid("the session for profile 'staging' ended (expired)"))
    bearer_server(monkeypatch, set())
    assert _client.post_op(args.server_url, "memory.get", {}, token)[0] == 401
    out = capsys.readouterr()
    assert out.err.count("\n") == 4
    assert not [secret for secret in secrets if secret in out.err + out.out]
