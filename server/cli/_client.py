"""How the CLI's HTTP clients of a running server find it and authenticate
(the base URL, the token, the token's unverified claims), how they report a failed call
and when they send a refused one once more (`shed_wait_s`), and the lines a command that
words an answer prints on standard error for what the server did not apply and what the
answer is missing (`print_notes`), or for a field the command sent that the server did not
apply (`refuse_unapplied`);
a command that sends many calls and prints counts ends with each distinct line and the
number of calls that carried it (`run_notes`, `count_notes`); and a command line printed
for the person to run next (`printed_command`, `session_words`, `sdk_words`,
`login_words`), a server address as a line shows it (`server_shown`, `server_stored`),
the refusal of a placeholder left as a value (`placeholder_left`) and of a value that is
no address a request goes to (`address_refusal`, `require_address`), and the one opener of
their requests, which follows no redirect (`open_request`)."""

from __future__ import annotations

import argparse
import base64
import contextlib
import email.message
import functools
import http.client
import json
import os
import re
import shlex
import sys
import threading
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import IO, Any, Final, NoReturn, TextIO

from server.core.http_redirects import REDIRECTS
from server.core.listed_names import LINE_PLACE_CHARS, line_place

DEFAULT_BASE_URL = "http://localhost:7777"
# Where the local token lives, as help text prints it.
TOKEN_FILE = "~/.loom/token"
# The source label for values read from the config file of the home (`config_source`).
CONFIG_SOURCE = "~/.loom/config.json"
# The source label of an agent's (no) token: see `resolve_token`.
AGENT_SOURCE = "agent mode"
# The source label of a token `connect` took from a `loom login` session.
SESSION_SOURCE = "loom login"
# What a command that needs a token tells an agent instead of "save one".
AGENT_NO_TOKEN = (
    "agent mode (LOOM_CLIENT_ID with a workload token): this command uses no saved token. "
    "Pass --token or set LOOM_API_KEY, or use `loom call`, which exchanges the workload "
    "token itself; to act as a person, unset LOOM_CLIENT_ID first."
)


def refused_for_agent(source: str) -> bool:
    """Print `AGENT_NO_TOKEN` and answer True when `resolve_token` found no
    token because this is an agent; a command that needs a token then exits 2."""
    if source != AGENT_SOURCE:
        return False
    print(f"ERROR: {AGENT_NO_TOKEN}", file=sys.stderr)
    return True


# `init`, `install`, `doctor` and `demo` resolve the server URL and the token in the
# base-URL order of Codex's and hand-wired hooks (`resolveServerUrl` / `resolveToken` in
# the plugin's loom-client.mjs), so those commands and the hooks on one machine reach the
# same server as the same principal. Claude Code's plugin hooks follow their installed MCP
# endpoint instead. The commands a person runs against a server (`connect`'s callers) put
# the `loom login` session into both orders. `home` and `env` default to the process's.


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def config_file(home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    """`LOOM_CONFIG_FILE`, else `~/.loom/config.json` (what `loom init` writes)."""
    override = _env(env).get("LOOM_CONFIG_FILE")
    return Path(override) if override else (home or Path.home()) / ".loom" / "config.json"


def config_source(env: Mapping[str, str] | None = None) -> str:
    """What a line names as the source of a value read from the client config file: the
    path `LOOM_CONFIG_FILE` holds, else `CONFIG_SOURCE`."""
    override = _env(env).get("LOOM_CONFIG_FILE")
    return str(Path(override)) if override else CONFIG_SOURCE


def loom_config(home: Path | None = None, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The client config file's JSON object; {} when it is missing or not an object."""
    try:
        loaded = json.loads(config_file(home, env).read_text())
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def resolve_server_url(
    explicit: str | None, home: Path | None = None, env: Mapping[str, str] | None = None
) -> tuple[str, str]:
    """(url, source): the flag, `LOOM_BASE_URL`, the config file's `url`, the default."""
    if explicit:
        return explicit.rstrip("/"), "--server-url"
    from_env = _env(env).get("LOOM_BASE_URL", "").strip()
    if from_env:
        return from_env.rstrip("/"), "LOOM_BASE_URL"
    cfg = str(loom_config(home, env).get("url") or "").strip()
    if cfg:
        return cfg.rstrip("/"), config_source(env)
    return DEFAULT_BASE_URL, "default"


def default_base_url() -> str:
    """The server URL a command uses when no flag names one."""
    return resolve_server_url(None)[0]


def token_path() -> Path:
    """`~/.loom/token`: the file `loom mint-token --save` and `loom init` write."""
    return Path.home() / ".loom" / "token"


def agent_mode(env: Mapping[str, str] | None = None) -> bool:
    """An agent with a workload trust (`LOOM_CLIENT_ID`) and its workload
    token: it signs in as itself or not at all (the plugin's `agentMode`)."""
    environ = _env(env)
    return bool(
        environ.get("LOOM_CLIENT_ID")
        and (environ.get("LOOM_WORKLOAD_TOKEN") or environ.get("LOOM_WORKLOAD_TOKEN_FILE"))
    )


# What a call that declared no session protection says after an answer of `denied` or
# `unavailable`, or a refusal with `SESSION_PROTECTION_REQUIRED`.
UNDECLARED_HINT = (
    "This call declared no session protection (its output is not a terminal, it runs as a "
    "workload agent, or LOOM_SESSION_PROTECTION holds another value). A host that enforces "
    "session protection sets LOOM_SESSION_PROTECTION=v1."
)


def declares(env: Mapping[str, str] | None = None, stdout: TextIO | None = None) -> bool:
    """Whether this call declares session protection: the promise that text of a private
    source reaches nothing the client sends later on its own.

    A non-empty `LOOM_SESSION_PROTECTION` is the calling host's decision and decides
    alone: exactly `v1` declares and any other value does not. Without it, standard
    output at a terminal declares, since a person reads it and the process ends with
    nothing left to send; a workload agent and a piped or redirected standard output do
    not. Standard error and standard input do not count, and an output that cannot be
    asked does not declare."""
    chosen = _env(env).get("LOOM_SESSION_PROTECTION", "")
    if chosen:
        return chosen == "v1"
    out = sys.stdout if stdout is None else stdout
    try:
        terminal = out.isatty()
    except (AttributeError, OSError, ValueError):
        return False
    return terminal is True and not agent_mode(env)


def resolve_token(
    explicit: str | None, home: Path | None = None, env: Mapping[str, str] | None = None
) -> tuple[str, str]:
    """(token, source): the flag, `LOOM_API_KEY`; for an agent nothing
    (`AGENT_SOURCE`); otherwise the file `LOOM_API_KEY_FILE` names, the config
    file's `token`, with that variable unset `~/.loom/token`, else ('', 'none')
    for the tokenless single-user stack.

    An agent's Loom token lives minutes and is bound to the server it was
    exchanged at, so these commands neither borrow the plugin's copy nor take
    a person's saved one; `loom call` (the SDK's `Agent`) exchanges the
    workload token itself.

    Exits 1, with the line `token_refusal` words on standard error, when the first
    source that holds a token holds one that is not printable ASCII: no later source
    stands in for it."""
    return _sendable(found_token(explicit, home, env))


def _given_token(explicit: str | None, env: Mapping[str, str] | None) -> tuple[str, str] | None:
    """The flag, `LOOM_API_KEY`, or for an agent nothing; None when a saved token is next."""
    if explicit and explicit.strip():
        return explicit.strip(), "--token"
    from_env = _env(env).get("LOOM_API_KEY", "").strip()
    if from_env:
        return from_env, "LOOM_API_KEY"
    if agent_mode(env):
        return "", AGENT_SOURCE
    return None


def _file_token(p: Path) -> str:
    """The token a file holds; "" for one that cannot be read or is not UTF-8 text."""
    try:
        return p.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def _named_file_token(env: Mapping[str, str] | None) -> tuple[str, str] | None:
    """The token in the file `LOOM_API_KEY_FILE` names, when it holds one: a file named
    by environment outranks a saved token, like `LOOM_API_KEY`."""
    override = _env(env).get("LOOM_API_KEY_FILE")
    saved = _file_token(Path(override)) if override else ""
    return (saved, str(Path(override))) if override and saved else None


def _saved_token(home: Path | None, env: Mapping[str, str] | None) -> tuple[str, str]:
    """The config file's `token`, with `LOOM_API_KEY_FILE` unset `~/.loom/token`, else
    ('', 'none')."""
    cfg = str(loom_config(home, env).get("token") or "").strip()
    if cfg:
        return cfg, config_source(env)
    if _env(env).get("LOOM_API_KEY_FILE"):
        return "", "none"
    p = (home or Path.home()) / ".loom" / "token"
    saved = _file_token(p)
    return (saved, str(p)) if saved else ("", "none")


# Why a token goes on no `Authorization` header, as the refusal says it after the
# token's source. The rule and the words are `loom.credentials`'s (`_header_text`,
# `_bearer`), written here because this package installs without the SDK; a test holds
# the two equal.
_NOT_HEADER_TEXT: Final = (
    "must be printable ASCII: it holds a line break or another character outside printable ASCII"
)


def token_refusal(token: str, source: str) -> str:
    """The line that refuses `token`, found at `source`, as a header value: it names the
    source and holds no part of the token. '' for a token that is printable ASCII, and
    for no token. Nothing is stripped here: the finders answer a token without the white
    space at its ends."""
    if token.isascii() and token.isprintable():
        return ""
    return f"the token from {_shown(source)} {_NOT_HEADER_TEXT}"


def found_token(
    explicit: str | None, home: Path | None = None, env: Mapping[str, str] | None = None
) -> tuple[str, str]:
    """(token, source) in the order of `resolve_token`, with no token refused: for a
    caller that only compares the token or judges it itself with `token_refusal`.
    `install.printed_token` compares it with the run's. The client checks of
    `loom doctor` report one `token_refusal` refuses as a failed check, put it on no
    request of their own and start no code hook check script while a run without
    `--token` finds it."""
    return _given_token(explicit, env) or _named_file_token(env) or _saved_token(home, env)


def _sendable(found: tuple[str, str]) -> tuple[str, str]:
    """`found`, a (token, source) pair, or exit 1 with the line of `token_refusal`."""
    refusal = token_refusal(*found)
    if refusal:
        print(refusal, file=sys.stderr)
        raise SystemExit(1)
    return found


def require_address(address: str) -> None:
    """Exit 1 with the line of `address_refusal` for an address it refuses. A command
    that sends through an HTTP client of its own asks it of the server it resolved,
    before it builds the client: itself, or through `connect(args, own_client=True)`
    when a stored session can sign its call."""
    refusal = address_refusal(address)
    if refusal:
        print(refusal, file=sys.stderr)
        raise SystemExit(1)


# ---- the `loom login` session ---------------------------------------------------
# `connect` is how a client command of the server package finds its server and its
# token: the hooks' two orders with the session `loom login` stored put in, so these
# commands and the SDK's (`loom call`, `loom docs`) reach one server as one principal.
# A session's token goes only to the server it signed in to, on the header as the SDK's
# stored login sends it (`loom.credentials.header_token`: its ends stripped, refused when
# it is not printable ASCII), and an agent takes nothing from a person's sign-in.


def add_client_options(parser: argparse.ArgumentParser) -> None:
    """`--server-url` (also `--server`), `--token` and `--profile`, which `connect` reads."""
    parser.add_argument(
        "--server-url",
        "--server",
        dest="server_url",
        default=None,
        metavar="URL",
        help="Server URL (default: $LOOM_BASE_URL, the server `loom login` signed in to, "
        f"~/.loom/config.json url, {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="JWT (default: $LOOM_API_KEY, the file $LOOM_API_KEY_FILE names, the `loom login` "
        "session, ~/.loom/config.json token, ~/.loom/token; an agent, LOOM_CLIENT_ID with a "
        "workload token, takes only this flag or $LOOM_API_KEY)",
    )
    parser.add_argument(
        "--profile",
        default=None,
        metavar="NAME",
        help="The `loom login` profile whose session signs the call, on the server it signed "
        "in to (default: $LOOM_PROFILE, else default)",
    )


@dataclass
class _Session:
    """The `loom login` session this process took a token from. A token is kept in two
    texts: as the credentials file holds it, which is what the SDK compares a refused
    token with, and as a header carries it, which is what a command is given and sends."""

    profile: str
    server: str  # as the credentials file holds it
    base: str  # the URL `connect` resolved: the session's tokens go nowhere else
    read: str  # the current token as the credentials file holds it
    current: str  # the current token as a header carries it; '' when it is only white space
    given: set[str]  # every header text a `connect` or a refresh handed out, never ''


# One command runs with one session, so one slot: `connect` sets it and `renewed` reads
# it, each holding the lock.
_session: _Session | None = None
_session_lock = threading.Lock()


def _sessions() -> ModuleType | None:
    """The SDK's `loom.credentials`, which owns the stored sessions; None without the SDK."""
    try:
        import loom.credentials as credentials
    except ImportError:
        return None
    return credentials


def _session_errors() -> tuple[type[BaseException], ...]:
    """What a session that cannot give a token raises: the SDK's own errors (a refresh
    that did not reach the server is its `BackendUnavailable`), an HTTP failure, and a
    credentials file or lock that cannot be used."""
    import httpx
    from loom.errors import LoomError

    return (LoomError, httpx.HTTPError, OSError)


def _refuse(line: str) -> NoReturn:
    print(line, file=sys.stderr)
    raise SystemExit(2)


def connect(args: argparse.Namespace, *, own_client: bool = False) -> tuple[str, str]:
    """(token, source) as `resolve_token` answers them, and `args.server_url` set to the
    server the call goes to, without a trailing slash. A second call on one namespace
    answers what the first did.

    `own_client` is for a command that sends through an HTTP client of its own: a server
    `address_refusal` refuses ends it (`require_address`) once the server is resolved,
    before a token is read, so no session is renewed for a call that is not sent.

    With `--profile`, that session and its server, ahead of the environment and of saved
    tokens. Otherwise the server is, first found: the flag, `LOOM_BASE_URL`, the server
    the profile `LOOM_PROFILE` (else `default`) signed in to, the config file's `url`,
    the default. The token: the flag, `LOOM_API_KEY`, for an agent nothing, the file
    `LOOM_API_KEY_FILE` names, that profile's session when it signed in to the resolved
    server (`SESSION_SOURCE`), the config file's `token`, `~/.loom/token`. A session's
    token is answered as a header carries it: without the white space at its ends, and
    '' when it is nothing else.

    Exits 2 when `--server-url` or `--token` is the placeholder a printed command holds
    in its place (`placeholder_left`), before a session is read, and on a `--profile`
    that cannot be used; exits 1 when a stored session cannot give a token, or gives one
    that is not printable ASCII: no saved token stands in for a session that ended or
    for a token a header cannot carry. A token from any other source that is not
    printable ASCII exits 1 as in `resolve_token`, and one from the flag, `LOOM_API_KEY`
    or the named file does so before a session's token is read. An agent and an install
    without the SDK read no session."""
    url, token = getattr(args, "server_url", None), getattr(args, "token", None)
    if not hasattr(args, "server_url_given"):
        # The first call alone holds the flag's value: a second one reads the resolved
        # server in `server_url`, which the environment can have supplied.
        if placeholder_left(args):
            raise SystemExit(2)
        # What a printed command repeats (`session_words`).
        args.server_url_given = url
    profile = getattr(args, "profile", None)
    if profile:
        args.server_url, session_token = _profile_session(str(profile), url, token, own_client)
        return session_token, SESSION_SOURCE
    sessions = None if agent_mode() else _sessions()
    args.server_url = server = _server(url, sessions)
    if own_client:
        require_address(server)
    found = _given_token(token, None) or _named_file_token(None)
    signed = None
    if found is None and sessions is not None:
        found = signed = _session_token(sessions, server)
    # What a printed command of the SDK names (`sdk_words`): the profile this run read
    # from `LOOM_PROFILE`, when its session signs the call.
    args.profile_signed = os.environ.get("LOOM_PROFILE", "").strip() if signed else ""
    # A session's token is as `_take` gave it: header text already.
    return signed or _sendable(found or _saved_token(None, None))


def _server(explicit: str | None, sessions: ModuleType | None) -> str:
    """`resolve_server_url` with the session's server ahead of the config file's."""
    url, source = resolve_server_url(explicit)
    if sessions is None or source in ("--server-url", "LOOM_BASE_URL"):
        return url
    signed_in = sessions.signed_in_server()
    return str(signed_in).rstrip("/") if signed_in else url


def _same_server(sessions: ModuleType, a: str, b: str) -> bool:
    """The SDK's `same_server`; a URL it cannot parse is no session's server."""
    import httpx

    try:
        return bool(sessions.same_server(a, b))
    except (httpx.InvalidURL, ValueError):
        return False


def _session_token(sessions: ModuleType, server: str) -> tuple[str, str] | None:
    """The token of the session `LOOM_PROFILE` (else `default`) holds for `server`; None
    when it holds none there, so a session for another server is never sent."""
    import httpx

    try:
        login = sessions.stored_login(server)
    except (httpx.InvalidURL, ValueError):
        return None
    if login is None:
        return None
    return _take(sessions, login.profile, login.server, server), SESSION_SOURCE


def _profile_session(
    profile: str, url: str | None, token: str | None, own_client: bool
) -> tuple[str, str]:
    """(server, token) of the session `--profile` names, or exit 2 with the reason. For
    `own_client`, a server `address_refusal` refuses exits 1 with its line before the
    session's token is read."""
    sessions = _sessions()
    if sessions is None:
        _refuse("--profile needs the Python SDK: pip install clickhouse-loom")
    if token and token.strip():
        _refuse("pass --profile or --token, not both")
    if agent_mode():
        refused_for_agent(AGENT_SOURCE)
        raise SystemExit(2)
    stored = sessions.signed_in_server(profile)
    if stored is None:
        given = option("--server", server_shown(url)) if url else []
        login = printed_command(["loom", "login"], [*given, *option("--profile", profile)])
        _refuse(f"not signed in (profile {profile!r}); run `{login}`")
    if url and not _same_server(sessions, url, stored):
        # The flag's value is not echoed: it can be a URL that carries a credential.
        _refuse(
            f"profile {profile!r} is a session for {server_shown(str(stored))}; "
            "pass --profile or --server-url, not both"
        )
    server = str(url or stored).rstrip("/")
    if own_client:
        require_address(server)
    return server, _take(sessions, profile, str(stored), server)


def _take(sessions: ModuleType, profile: str, stored: str, base: str) -> str:
    """The session's access token as a header carries it, remembered for `renewed`. A
    session that cannot give one, or gives one that is not printable ASCII, ends the
    command with the SDK's reason and exit 1, before a request is built."""
    global _session
    # Looked up before the token is read: an SDK that lacks it ends the command with no
    # token read, no refresh asked and nothing sent.
    header_token = sessions.header_token
    try:
        read = str(sessions.access_token(profile, server=stored))
        token = str(header_token(profile, read))
    except _session_errors() as e:
        print(e, file=sys.stderr)
        raise SystemExit(1) from e
    with _session_lock:
        held = _session
        if held is not None and (held.profile, held.server, held.base) == (profile, stored, base):
            # A token an earlier call handed out stays known: its 401 gets the current one.
            held.read, held.current = read, token
        else:
            _session = held = _Session(profile, stored, base, read, token, set())
        if token:
            # '' is what a call sent without a token carries: never one of the session's.
            held.given.add(token)
    return token


def _held(sent: str, url: str) -> _Session | None:
    """The remembered session when `sent` is one of its tokens and `url` is on the
    server `connect` resolved for it. Called with the lock held."""
    held = _session
    if held is None or sent not in held.given or not url.startswith(held.base + "/"):
        return None
    return held


def _current(sent: str, url: str) -> str:
    """The session's current token for an earlier one of it bound for its server; any
    other token as it is, and an earlier one too while the session's current token is
    only white space: an empty bearer never goes out in a token's place."""
    with _session_lock:
        held = _held(sent, url)
        return held.current if held is not None and held.current else sent


def renewed(sent: str, url: str) -> str:
    """The token to send a request to `url` once more with after a 401 to `sent`; ''
    when the 401 stands: `sent` is no token of the remembered session, `url` is not on
    its server, the session's current token is only white space, or the refresh failed
    or answered a token that is not printable ASCII or is only white space. A refresh
    that failed or answered a token that is not printable ASCII prints its reason once
    and forgets the session, so no later call is resent and no other credential is
    tried. Two threads refused with one token refresh once."""
    global _session
    with _session_lock:
        held = _held(sent, url)
        if held is None:
            return ""
        if sent != held.current:
            return held.current
        import loom.credentials as sessions  # the module the session was taken through

        try:
            # The SDK compares the refused token with the text the credentials file holds.
            read = str(sessions.access_token(held.profile, refused=held.read, server=held.server))
            token = str(sessions.header_token(held.profile, read))
        except _session_errors() as e:
            print(e, file=sys.stderr)
            _session = None
            return ""
        held.read, held.current = read, token
        if token:
            held.given.add(token)
        return token


def jwt_claims(token: str) -> dict[str, Any]:
    """Unverified payload of a JWT (org / namespaces for the defaults); {}
    for anything that is not three dot-separated base64url parts."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        out = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, UnicodeError):
        return {}
    return out if isinstance(out, dict) else {}


def error_line(status: int, reason: str, raw: bytes) -> str:
    """`HTTP <status> <code>: <message>` from Loom's error envelope, the message
    capped at 200 characters. The raw body is never printed: it can echo the
    request (a validation error quotes its input), and this line lands in
    terminals and CI logs."""
    try:
        detail = json.loads(raw or b"{}").get("detail")
    except (ValueError, AttributeError):
        detail = None
    return detail_line(status, reason, detail)


def refusal_detail(raw: bytes) -> dict[str, Any]:
    """The `detail` object of Loom's error envelope; {} for any other body."""
    try:
        detail = json.loads(raw or b"{}").get("detail")
    except (ValueError, AttributeError):
        return {}
    return detail if isinstance(detail, dict) else {}


def refusal_code(raw: bytes) -> str:
    """The `code` of Loom's error envelope; '' for any other body."""
    return str(refusal_detail(raw).get("code") or "")


def undeclared_hint(code: str) -> str:
    """`UNDECLARED_HINT` for a refusal with `code` of a call that declared no session
    protection and needed it; '' for any other code, and for a call that declared."""
    return UNDECLARED_HINT if code == "SESSION_PROTECTION_REQUIRED" and not declares() else ""


def shed_wait_s(status: int, raw: bytes) -> float | None:
    """The seconds to wait before sending once more a call the server's request pool
    refused before it ran: a 429 `SERVER_BUSY` that names the call's `criticality`, which
    a batch or background op meets before the pool is full
    (docs/architecture/failure-and-recovery.md#criticality). Its `retry_after_s` within
    [1, 30], else 2; None for any other answer."""
    if status != 429:
        return None
    detail = refusal_detail(raw)
    if detail.get("code") != "SERVER_BUSY" or not isinstance(detail.get("criticality"), str):
        return None
    s = detail.get("retry_after_s")
    if isinstance(s, bool) or not isinstance(s, int | float) or s <= 0:
        return 2.0
    return float(min(max(s, 1), 30))


# How a line that names one error of a refusal counts the others. The wording is
# `loom.cli_docs`'s (`cli.refused_more`), written here because this package installs
# without the SDK; a test holds the two equal.
MORE_ERRORS = "and {n} more not listed"


def _place_fits(place: list[Any]) -> bool:
    return len(_shown(".".join(str(p) for p in place))) <= LINE_PLACE_CHARS


def detail_line(status: int, reason: str, detail: Any) -> str:
    """`error_line` from an envelope's parsed `detail`: Loom's error object, a request
    validation list, or a plain message. A validation refusal that lists its errors (an
    op's `VALIDATION_FAILED` object, or the list a route that is not an op answers)
    reads `<first field>: <why>`, escaped, then `; and <n> more not listed` for the
    list's other entries and the errors the server counted without listing
    (`errors_more`); the count follows the cut. The field names each segment whole or
    not at all: a key, field name or label that would take it past `LINE_PLACE_CHARS`
    escaped ends it at its parent, and an index never ends it. A note after the field
    says so, as does the note a listed message ends with (`line_place`), so the cut falls
    in `why`. A first entry that says nothing leaves the detail's own message."""
    code, message, more = "", "", ""
    listed: Any = None
    left_out: Any = None
    if isinstance(detail, dict):
        code, message = str(detail.get("code") or ""), str(detail.get("message") or "")
        if code == "VALIDATION_FAILED":
            listed, left_out = detail.get("errors"), detail.get("errors_more")
    elif isinstance(detail, list):
        listed = detail
    elif isinstance(detail, str):
        message = detail
    if isinstance(listed, list) and listed and isinstance(listed[0], dict):
        code = code or "validation_error"
        said = str(listed[0].get("msg") or "")
        at, note, why = line_place(listed[0].get("loc") or [], said, fits=_place_fits)
        # The place is the caller's text: white space in a key is shown, never stripped.
        place = ".".join(str(p) for p in at)
        where = place + note if place else note.lstrip()
        counted = isinstance(left_out, int) and not isinstance(left_out, bool) and left_out >= 1
        others = len(listed) - 1 + (left_out if counted else 0)
        if where or why:
            message = _shown(f"{where}: {why}" if where else why)
            more = f"; {MORE_ERRORS.format(n=others)}" if others else ""
    line = f"HTTP {status} {code or reason}".rstrip()
    return f"{line}: {message[:200]}{more}" if message else line


# ---- an answer's notes ------------------------------------------------------------
# Any op answer served over HTTP can name the fields the server did not apply
# (`ignored_args`, with its guess for each in `did_you_mean`) and what the request could
# not read (`degraded`). The wording is `loom.cli_output`'s, written here because this
# package installs without the SDK; a test holds the two equal.


def _shown(text: object) -> str:
    """`text` with every character that is not printable in its `repr` form, so text a
    server stored neither breaks its line nor drives the terminal."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def notes(answer: object, reported: Sequence[str] = ()) -> list[str]:
    """What a command that words an answer prints on standard error after its output:
    `not applied by the server: <name>, <name>` when the answer's `ignored_args` names a
    field other than those of `reported`, which the command reports itself
    (`refuse_unapplied`), each name with the field the server guessed for it, then
    `degraded: <entry>` for each entry of its `degraded`, in the answer's order. No line
    for an answer that is not an object or holds neither list."""
    held = answer if isinstance(answer, Mapping) else {}
    ignored, degraded, guesses = (held.get(k) for k in ("ignored_args", "degraded", "did_you_mean"))
    guesses = guesses if isinstance(guesses, Mapping) else {}
    lines = []
    if isinstance(ignored, list) and (others := [name for name in ignored if name not in reported]):
        shown = []
        for name in others:
            guess = guesses.get(name) if isinstance(name, str) else None
            shown.append(_shown(name) + (f" (did you mean {_shown(guess)}?)" if guess else ""))
        lines.append(f"not applied by the server: {', '.join(shown)}")
    if isinstance(degraded, list):
        lines += [f"degraded: {_shown(entry)}" for entry in degraded]
    return lines


def print_notes(*answers: object, reported: Sequence[str] = ()) -> None:
    """After a command's output, on standard error: the lines `notes` makes of each of
    `answers` with `reported`, in order, each line once. A command calls it for the
    answers whose content it printed in words, and not when standard output is the
    answer itself as JSON, which holds both keys."""
    # A script reads standard output alone, and reads it whole before these lines.
    sys.stdout.flush()
    for note in dict.fromkeys(line for answer in answers for line in notes(answer, reported)):
        print(note, file=sys.stderr)


# ---- a field the command sent and the server did not apply ------------------------
# A server a release behind serves a call without the fields it does not know and names
# them in `ignored_args`. A command that sent such a field reports it as not applied and
# exits 1, never as a success; `print_notes` stays for the fields it did not send.

NOT_APPLIED_LINE: Final = "not applied by this server: {fields}; {then}"
THEN_RETRY: Final = "try again after the upgrade"


def stored_without(fields: Sequence[str], what: str = "the call") -> str:
    """The end of the line for a write the server stored without `fields`, which a retry
    would not change: 'the server stored the call without it' (one field) or '... without
    them'."""
    return f"the server stored {what} without {'them' if len(fields) > 1 else 'it'}"


def not_applied_line(fields: Sequence[str], then: str = THEN_RETRY) -> str:
    """`NOT_APPLIED_LINE` for `fields`, or for 'a field' when none is named."""
    return NOT_APPLIED_LINE.format(fields=", ".join(fields) or "a field", then=then)


def unapplied(answer: object, sent: Iterable[str]) -> list[str]:
    """The fields of `sent` that the answer's `ignored_args` names, in the order sent."""
    ignored = answer.get("ignored_args") if isinstance(answer, Mapping) else None
    named = (
        {name for name in ignored if isinstance(name, str)} if isinstance(ignored, list) else set()
    )
    return [field for field in sent if field in named]


def refuse_unapplied(answer: object, sent: Iterable[str], *, then: str = THEN_RETRY) -> int | None:
    """On standard error, `NOT_APPLIED_LINE` for the fields of `sent` the answer ignored,
    and 1; None when every sent field was applied. A command whose write stands passes its
    `then` (`stored_without(...)`), so it never tells the person to resend that write."""
    missed = unapplied(answer, sent)
    if not missed:
        return None
    # A script reads standard output alone, and reads it whole before this line.
    sys.stdout.flush()
    print(not_applied_line(missed, then), file=sys.stderr)
    return 1


# ---- a printed command ------------------------------------------------------------
# A command line printed for the person to run next is one line a POSIX shell splits
# into the words of a command the parser takes, and it carries the options the printing
# run was given that select where the printed command acts: run as printed, it acts
# where that run acted. What the run read from the environment, a stored session or the
# config file is not printed where the printed command reads it again: run next in the
# same shell, a command of this package that calls `connect` reads all three, and
# `loom install`, `loom init` and `loom doctor` read the environment and the config
# file. A command of the SDK (`loom call`, `loom proposals`) reads the environment of
# its shell and the stored session, and `loom login` that environment alone: neither
# reads the config file, or the `.env` file `loom` loads into the environment of a
# command of this package, and the shell it is run in need not hold a variable its run
# was given. So a printed one is left without a server only where it resolves, from the
# stored sessions and the default alone, the server its run reached; any other run's
# line names the server, or the profile it read from `LOOM_PROFILE` when that profile's
# session signed the run (`sdk_words`, `login_words`). A token is never printed, and a
# printed command resolves its token as any run does: none carries `--token` but a
# `loom install` line, which holds `TOKEN_PLACEHOLDER` for it. A run given `--token` and
# no `--org` called the org that token signs for, which the token of the next shell need
# not: its printed command names that org as `--org` (`given_token_org`). The rules are
# `loom.cli_output`'s, and the address rule `loom._address`'s, written here because
# this package installs without the SDK; a test holds the two equal.

# The options a printed command of this package repeats, with the name each has on the
# parsed arguments.
OWN_OPTIONS: Final = (("--server-url", "server_url"), ("--profile", "profile"), ("--org", "org"))
# The same three as a command of the SDK takes them (`loom call`, `loom proposals`),
# printed through `sdk_words`.
SDK_OPTIONS: Final = (("--org", "org"), ("--server", "server_url"), ("--profile", "profile"))
# For a printed command that takes no `--org` as the org of a call: `loom login`
# (`login_words`), where it selects a cell, a `loom call` whose fields name the org, and
# `loom erasure status`, addressed by an id.
SDK_SERVER_OPTIONS: Final = SDK_OPTIONS[1:]
# The rows that carry a server address, by either side of the row: the option's
# spellings, and the names a command's parsed arguments hold a server under.
_SERVER_FLAGS = ("--server-url", "--server", "--base-url")
_SERVER_NAMES = ("server_url", "base_url")

# What a printed command holds in place of a server address that cannot be shown. No
# client takes it as an address, so the command sends no request until the reader
# writes the server's address, without `user:password@`, in its place.
SERVER_PLACEHOLDER: Final = "<server-url>"
# What a printed `loom install` holds where the reader supplies the token: `loom install`
# refuses both words, so a line run as printed writes nothing.
TOKEN_PLACEHOLDER: Final = "<token>"
# Where a credential can ride in a server address: before an `@`, in a query, in a
# fragment.
_CREDENTIAL_MARKS = "@?#"
# An `@` as its escape. The standard library decodes the host of an address before it
# connects, so in the host part the escape counts as an `@`.
_ESCAPED_AT = "%40"
# The options a printed command holds a placeholder for, with the name each has on the
# parsed arguments, the placeholder and what the person writes in its place. `loom init`
# takes no `--token`: its parser reads one as `--token-path`, the only option of this
# package under that name.
_PLACEHOLDERS = (
    ("--server-url", "server_url", SERVER_PLACEHOLDER, "the server's address"),
    ("--token", "token", TOKEN_PLACEHOLDER, "your Loom token"),
    ("--token-path", "token_path", TOKEN_PLACEHOLDER, "the file the token is saved to"),
)


def _as_used(args: object, name: str) -> str:
    """The value of an option as the command uses it: without the white space around
    it and, for the address, without its trailing slashes."""
    value = str(getattr(args, name, None) or "").strip()
    return value.rstrip("/") if name == "server_url" else value


def placeholder_left(args: object) -> bool:
    """Whether `--server-url`, `--token` or `--token-path` is the placeholder a printed
    command holds in its place, with the line that says so on standard error. A value is
    compared as the command uses it (`_as_used`); no other value is judged here."""
    left = [
        f"{flag} is the placeholder {word}: write {what} in its place"
        for flag, name, word, what in _PLACEHOLDERS
        if _as_used(args, name) == word
    ]
    if left:
        print(f"ERROR: {'; '.join(left)}. Nothing was written.", file=sys.stderr)
    return bool(left)


def option(flag: str, value: str) -> list[str]:
    """An option and its value as a printed command carries them: one word when the
    value begins with `-`, which as a word of its own a parser reads as an option."""
    return [f"{flag}={value}"] if value.startswith("-") else [flag, value]


def _parses(url: str) -> bool:
    """Whether `url` parses as an http(s) URL with a host."""
    import httpx

    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.host)


def _at_in_host_part(url: str) -> bool:
    """Whether `url` holds `%40` between its `//` and the first `/`, `?` or `#` after
    it, where an address holds its `user:password@`, host and port."""
    return _ESCAPED_AT in re.split("[/?#]", url.partition("//")[2], maxsplit=1)[0]


def http_address(url: str) -> bool:
    """Whether a request goes to `url`: it parses as an http(s) URL with a host and
    holds no `@` anywhere, and no `%40` in its host part. Both are looked for in the
    text, so the answer is the same whatever a sender's library reads as the
    `user:password@` of an address. A `%40` after the host part is an `@` of a path as
    the refusal says to write it."""
    return "@" not in url and not _at_in_host_part(url) and _parses(url)


def server_shown(server: str) -> str:
    """A server address as a printed command repeats it: without `user:password@`, query
    or fragment, its path as given. An address that holds none of `@`, `?` and `#`, and
    no `%40` in its host part, is repeated as given.

    `SERVER_PLACEHOLDER` for an address that still holds `@` once its `user:password@`
    is cut, where what stands before the `@` cannot be told from a path, for a value
    whose host part holds `%40`, and for a value that is no `http` or `https` address
    with a host and holds `@`, `?` or `#`."""
    escaped = _at_in_host_part(server)
    if not escaped and not any(mark in server for mark in _CREDENTIAL_MARKS):
        return server
    if escaped or not _parses(server):
        return SERVER_PLACEHOLDER
    import httpx

    shown = str(httpx.URL(server).copy_with(userinfo=b"")) if "@" in server else server
    return SERVER_PLACEHOLDER if "@" in shown else re.split("[?#]", shown, maxsplit=1)[0]


def address_refusal(address: str) -> str:
    """The line that refuses `address` as where a request goes: it names the address as
    `server_shown` shows it, on one line. '' for an `http` or `https` address with a
    host that holds no `@`, and no `%40` in its host part (`http_address`). An `http` or
    `https` address with a host that holds one is refused with how to write it: without
    `user:password@`, and an `@` of its path as `%40` when the address cannot be shown.
    A sender asks it before it builds a request, and for an address it refuses builds
    and sends none: the standard library also opens an `ftp:` or `file:` address, and
    its error for a value it cannot open quotes part of the value."""
    if http_address(address):
        return ""
    shown = server_shown(address)
    if not _parses(address):
        return f"{_shown(shown)} is not an http or https address with a host"
    escaped = "; an @ in its path is written %40" if shown == SERVER_PLACEHOLDER else ""
    return f"{_shown(shown)}: give the server's address alone, without user:password@{escaped}"


# What a line says in place of a transport's reason for no answer, beside an address
# it does not show as given: the reason can quote the address the transport was given.
REASON_NOT_SHOWN: Final = (
    "the address holds a credential, a query or a fragment, which is not shown"
)


def server_stored(server: str) -> str:
    """A server address as a line that hands it to another program to store names it:
    whole, or `SERVER_PLACEHOLDER` for one that cannot be shown whole."""
    return server if server_shown(server) == server else SERVER_PLACEHOLDER


def given_token_org(args: object) -> str:
    """The org the `--token` a run was given signs for: its `org` claim. '' for a run
    given no `--token`, and for a token that names no org."""
    given = str(getattr(args, "token", None) or "").strip()
    return str(jwt_claims(given).get("org") or "")


def _words(
    args: object,
    options: Sequence[tuple[str, str]],
    reached: str | None = None,
    profile: str | None = None,
) -> list[str]:
    """`session_words`, with `reached` as the server and `profile` as the profile of a
    run that was given none, and the org of the `--token` a run given no `--org` was
    given (`given_token_org`)."""
    words: list[str] = []
    for flag, name in options:
        value = getattr(args, name, None)
        if name == "server_url":
            value = getattr(args, "server_url_given", value) or reached
        elif name == "profile":
            value = value or profile
        elif name == "org":
            value = value or given_token_org(args)
        if value:
            server = flag in _SERVER_FLAGS or name in _SERVER_NAMES
            words += option(flag, server_shown(str(value)) if server else str(value))
    return words


def session_words(args: object, options: Sequence[tuple[str, str]] = OWN_OPTIONS) -> list[str]:
    """Each option of `options` the run was given, as a printed command repeats it, in
    the table's order. The server is the one the run was given, which `connect` keeps
    when it resolves another into `server_url`, shown as `server_shown` shows it. A run
    given `--token` and no `--org` names the org that token signs for (`given_token_org`)."""
    return _words(args, options)


def _stored_server() -> str | None:
    """The server the default profile's stored session signed in to; None without the
    SDK and without a session. '' for an entry that names no server, which is no session
    and nothing a command of the SDK resolves a server from: a line is printed whatever
    the credentials file holds."""
    sessions = _sessions()
    try:
        signed_in = sessions.signed_in_server("default") if sessions is not None else None
    except (KeyError, TypeError):
        return ""
    return str(signed_in).rstrip("/") if signed_in else None


def _sdk_server(*, session: bool) -> str | None:
    """The server a command of the SDK given no server option resolves from what is
    stored alone: with `session` the server the default profile signed in to, for an
    agent too, else the default. The client config file's `url`, which such a command
    reads after a session, is left out, so a line of a run that reached it names it.
    `loom login` reads no stored session and no config file. None where this
    run's environment holds a variable that command resolves its server from
    (`LOOM_BASE_URL` with any value, with `session` `LOOM_PROFILE`): the shell a printed
    command is run in need not hold it."""
    if os.environ.get("LOOM_BASE_URL") or (session and os.environ.get("LOOM_PROFILE", "").strip()):
        return None
    stored = _stored_server() if session else None
    return DEFAULT_BASE_URL if stored is None else stored or None


def _reached(args: object, *, session: bool) -> str | None:
    """The server `connect` resolved for a run given no `--server-url`, unless a command
    of the SDK given no server option resolves the same one from what is stored alone
    (`_sdk_server`). None then, and for arguments `connect` never resolved."""
    if not hasattr(args, "server_url_given") or getattr(args, "server_url_given", None):
        return None
    reached = str(getattr(args, "server_url", None) or "").rstrip("/")
    return reached if reached and reached != _sdk_server(session=session) else None


def _profile_read(args: object) -> str:
    """The profile a run given no `--profile` read from `LOOM_PROFILE`. '' for none, for
    an agent, which reads no stored session, and for arguments `connect` never
    resolved."""
    if not hasattr(args, "server_url_given") or getattr(args, "profile", None) or agent_mode():
        return ""
    return os.environ.get("LOOM_PROFILE", "").strip()


def sdk_words(args: object, options: Sequence[tuple[str, str]] = SDK_OPTIONS) -> list[str]:
    """`session_words` for a printed command of the SDK (`loom call`, `loom proposals`,
    `loom erasure status`). A run given `--profile` names the profile, whose session
    names its server, and so does a run signed by the session of the profile it read
    from `LOOM_PROFILE` (`connect` keeps the name), beside the `--server-url` it was
    given. Any other run given no `--server-url` names the server `connect` resolved,
    unless that command, given no `--server`, resolves the same one from the default
    profile's stored session or the default. A server from the config file or the `.env`
    file is named: the shell the line runs in need not read the same files, nor hold the
    `LOOM_BASE_URL` or `LOOM_PROFILE` of this run."""
    if getattr(args, "profile", None):
        return session_words(args, options)
    profile = str(getattr(args, "profile_signed", None) or "")
    return _words(args, options, None if profile else _reached(args, session=True), profile)


def login_words(args: object) -> list[str]:
    """`session_words` for a printed `loom login`: `--server` and `--profile`, never
    `--org`. A run given no `--server-url` also names the server `connect` resolved,
    unless it is the default and the run read no `LOOM_BASE_URL`: `loom login` given no
    `--server` reads that variable of its shell and the default, and no stored session,
    config file or `.env` file. A run given no `--profile` that read its profile from
    `LOOM_PROFILE` names it, so the session is stored where the run reads one."""
    return _words(args, SDK_SERVER_OPTIONS, _reached(args, session=False), _profile_read(args))


def printed_command(
    words: Sequence[str], session: Sequence[str] = (), after: Sequence[str] = ()
) -> str:
    """`words`, the session options, then `after`, as one terminal line a POSIX shell
    splits back into the same words: every character that is not printable is written as
    its escape, whatever a stored name or id holds."""
    return _shown(shlex.join([*words, *session, *after]))


def session_tail(session: Sequence[str]) -> str:
    """Words as the end of a command printed as text: a space, then the word quoted for
    a shell and escaped, for each."""
    return "".join(f" {_shown(shlex.quote(word))}" for word in session)


def typed_command(words: Sequence[str], answered: Sequence[str] = ()) -> str:
    """The command a run was given, printed for the person to run again with words of an
    answer after it. `words` are the exact text a shell splits back, since an escape
    would reach the next run as other text than the person typed. `answered` is the
    server's text: quoted and escaped, word by word."""
    return shlex.join(words) + session_tail(answered)


def not_signed_in(args: object) -> str:
    """What a command says when it found no token, or after a 401 to a call it sent
    without one: the `loom login` that signs in to the server the run reached
    (`login_words`)."""
    login = printed_command(["loom", "login"], login_words(args))
    return f"not signed in; run `{login}`"


# ---- a run's notes ----------------------------------------------------------------
# A command that sends many calls and prints counts words no single answer: it ends with
# each distinct line of `notes` its answers carried and the number of calls that did.

# An answer holds at most nine lines (eight `degraded` entries and the line of fields),
# so twenty show the two answer shapes the builds of a rolling upgrade give and fit a
# screen. A `degraded` entry carries a reason in free text, which can differ in each call.
NOTE_LINES_SHOWN: Final = 20

# One command runs in one process, so one slot: `run_notes` sets it and `count_notes`
# adds to its tally, each holding the lock. A pool's threads do not inherit a context
# variable of the thread that opened the run.
_run: Counter[str] | None = None
_run_lock = threading.Lock()


def _counted(n: int, one: str) -> str:
    return f"{n} {one}" if n == 1 else f"{n} {one}s"


def _print_run(lines: list[tuple[str, int]]) -> None:
    """A run's notes on standard error, each with the number of calls that carried it."""
    # A script reads standard output alone, and reads it whole before these lines.
    sys.stdout.flush()
    for note, calls in lines[:NOTE_LINES_SHOWN]:
        print(f"{note} (in {_counted(calls, 'call')})", file=sys.stderr)
    if len(lines) > NOTE_LINES_SHOWN:
        rest = _counted(len(lines) - NOTE_LINES_SHOWN, "more distinct note")
        print(f"and {rest} not shown", file=sys.stderr)


@contextlib.contextmanager
def run_notes() -> Iterator[None]:
    """A run of many calls, as a block or as `@run_notes()` on a command's entry
    function. On every way out (a return, an exit, an interrupt, an exception) it prints
    on standard error, after everything the command printed, `<note> (in <n> calls)` for
    each distinct line `count_notes` was given inside it: the highest number of calls
    first, then by text, so the order does not follow the order of the answers. At most
    `NOTE_LINES_SHOWN` lines, then `and <n> more distinct notes not shown`. A run whose
    answers hold no note prints nothing and touches no stream. It changes no exit code
    and no exception."""
    global _run
    tally: Counter[str] = Counter()
    with _run_lock:
        outer, _run = _run, tally
    try:
        yield
    finally:
        # The tally is read after the slot is given back: a thread that outlives the run
        # counts into the outer one or nowhere, never into lines already printed.
        with _run_lock:
            _run = outer
            lines = sorted(tally.items(), key=lambda held: (-held[1], held[0]))
        if lines:
            _print_run(lines)


def count_notes(answer: object) -> None:
    """Count one answered call into the open run: each distinct line of `notes(answer)`
    once, however often the answer holds it. A sender calls it with the answer of a call
    that succeeded. Nothing is counted while no run is open."""
    lines = set(notes(answer))
    with _run_lock:
        if _run is not None:
            _run.update(lines)


# ---- JSON over HTTP ------------------------------------------------------------
# Every client command's GET / POST to a Loom server: (status, JSON object).
# Status 0 with a `detail` string means no Loom answer came: nothing answered,
# or something that is not a Loom server did (a proxy's login page), which must
# never read as a successful op.


def json_headers(token: str) -> dict[str, str]:
    """The headers of a client command's JSON request: the token's, and the session
    protection when the call declares it. A command with an HTTP client of its own that may
    declare starts from these; the ones that send no declaration are listed in
    docs/architecture/document-sources.md."""
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if declares():
        h["X-Loom-Session-Protection"] = "v1"
    return h


def _read_error(e: urllib.error.HTTPError) -> dict[str, Any]:
    try:
        raw = e.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — an unreadable error body is an empty one
        raw = ""
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = {"detail": raw[:400]}
    return parsed if isinstance(parsed, dict) else {"detail": str(parsed)[:400]}


def _bearer(req: urllib.request.Request) -> str:
    scheme, _, token = (req.get_header("Authorization") or "").partition(" ")
    return token if scheme == "Bearer" else ""


def _send(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, Any]]:
    """Send `req`. A request signed by the `loom login` session goes out with the
    session's current token, and a 401 to it is answered by one refresh and one resend;
    the second answer stands. Any other request is sent once, as it is."""
    sent = _bearer(req)
    if sent and (current := _current(sent, req.full_url)) != sent:
        sent = current
        req.add_header("Authorization", f"Bearer {sent}")
    status, out = _send_once(req, timeout)
    if status == 401 and sent and (token := renewed(sent, req.full_url)):
        req.add_header("Authorization", f"Bearer {token}")
        status, out = _send_once(req, timeout)
    return status, out


# What a sender answers a status of `REDIRECTS` with, as its detail or its reason: the
# answering party's own reason phrase can name another address.
REDIRECT_NOT_FOLLOWED: Final = (
    "the address answers a redirect, which loom commands do not follow: "
    "give the address it redirects to"
)


def answered_detail(out: Mapping[str, Any]) -> Any:
    """The `detail` of a sender's answer to print beside a status that is not 200:
    Loom's error object or list, and `REDIRECT_NOT_FOLLOWED`. Any other text is another
    server's page (a proxy's), never printed."""
    detail = out.get("detail")
    return None if isinstance(detail, str) and detail != REDIRECT_NOT_FOLLOWED else detail


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an answer with its status and `REDIRECT_NOT_FOLLOWED`. No request
    goes to the address it names, and its reason phrase, its `Location`, its other
    headers and its body, which can name that address, are dropped. The statuses are the
    five the standard library follows: a 300 or a 305, which it does not, is answered as
    any other status is."""

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
    ) -> NoReturn:
        # A response left open holds its connection until it is collected.
        fp.close()
        raise urllib.error.HTTPError(
            req.full_url, code, REDIRECT_NOT_FOLLOWED, email.message.Message(), None
        )

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


@functools.cache
def _opener() -> urllib.request.OpenerDirector:
    """The standard library's handlers, the proxy handler included, with `_NoRedirect`
    in place of the one that follows a redirect. Built at the first request, after
    `loom` loaded the `.env` file that can hold a proxy variable."""
    return urllib.request.build_opener(_NoRedirect)


def open_request(req: urllib.request.Request, timeout: float) -> Any:
    """Open `req`: one request, to its own address. Every request a client command of
    this package sends through the standard library is opened here, so a token goes
    nowhere but the address the command resolved. A request whose address
    `address_refusal` refuses is not opened: the opener's other handlers read a `file:`,
    `ftp:` or `data:` address, and no name is looked up for an address that holds an
    `@`, or `%40` in its host part."""
    if refusal := address_refusal(req.full_url):
        raise urllib.error.URLError(refusal)
    return _opener().open(req, timeout=timeout)


def _send_once(req: urllib.request.Request, timeout: float) -> tuple[int, dict[str, Any]]:
    try:
        with open_request(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        if e.code in REDIRECTS:
            return e.code, {"detail": REDIRECT_NOT_FOLLOWED}
        return e.code, _read_error(e)
    except http.client.InvalidURL:
        # No request can be built from the address, and none was sent. The exception's
        # text quotes part of the address, so its class alone is the reason.
        return 0, {"detail": http.client.InvalidURL.__name__}
    # `HTTPException` is an answer cut mid-body or one that is not HTTP.
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as e:
        return 0, {"detail": f"{type(e).__name__}: {e}"}
    try:
        out = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return 0, {"detail": f"HTTP {status}, not a JSON answer: {raw[:120]!r}"}
    return status, out if isinstance(out, dict) else {}


def _ask(
    url: str, headers: dict[str, str], data: bytes | None, timeout: float
) -> tuple[int, dict[str, Any]]:
    """Send one request to `url`, a POST when `data` is given. For an address
    `address_refusal` refuses no request is built: status 0 with its line."""
    refusal = address_refusal(url)
    if refusal:
        return 0, {"detail": refusal}
    method = "GET" if data is None else "POST"
    return _send(urllib.request.Request(url, data=data, method=method, headers=headers), timeout)


def get_json(url: str, token: str, timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
    """GET `url`. An error status still carries its JSON body."""
    return _ask(url, json_headers(token), None, timeout)


def post_json(
    url: str, body: dict[str, Any], token: str, timeout: float = 90.0
) -> tuple[int, dict[str, Any]]:
    """POST `body` as JSON to `url`."""
    return _ask(url, json_headers(token), json.dumps(body).encode("utf-8"), timeout)


def post_bytes(
    url: str, data: bytes, token: str, timeout: float = 90.0
) -> tuple[int, dict[str, Any]]:
    """POST `data` as the raw body (`knowledge.upload`, which takes a file's bytes)."""
    headers = {**json_headers(token), "Content-Type": "application/octet-stream"}
    return _ask(url, headers, data, timeout)


def post_op(
    base_url: str, op: str, body: dict[str, Any], token: str, timeout: float = 90.0
) -> tuple[int, dict[str, Any]]:
    """POST `body` to the op endpoint `<base_url>/v1/<op>`."""
    return post_json(f"{base_url.rstrip('/')}/v1/{op}", body, token, timeout)
