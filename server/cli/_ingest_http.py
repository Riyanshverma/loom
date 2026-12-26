"""The HTTP calls of `loom ingest-transcript`, over urllib.

Through none of `_client`'s senders: they may declare session protection, and this
command posts stored session text, which a deployment with mirrored sources must keep
refusing. Each request is opened by `_client.open_request`, which follows no redirect.
"""

from __future__ import annotations

import http.client
import io
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from email.message import Message
from typing import Any, Final

from server.cli import _client
from server.cli._client import (
    address_refusal,
    count_notes,
    error_line,
    refusal_detail,
    renewed,
    server_shown,
    shed_wait_s,
)
from server.cli._ingest_off_record import LedgerMark, LedgerRead, LedgerUnread

# not a setting: a 429 is refused before any work, so a resend is safe
LEDGER_BUSY_RETRIES: Final = 6
# not a setting: run.list answers at most 200 runs; a full page may hide a marked run
_LEDGER_RUNS: Final = 200
# not a setting: grants.list answers at most 500 people a page
_READERS_PAGE: Final = 500
# not a setting: conversation.get and conversation.list answer at most 1,000 turns a call
_THREAD_PAGE: Final = 1000
# not a setting: 10 million turns at 1,000 a page; a cursor that never ends stops here
_MAX_THREAD_PAGES: Final = 10_000


# What a call says of an address the standard library builds no request from. The
# exception's text quotes part of the address, so its class alone is named.
_NO_REQUEST: Final = f"no request can be sent to this address ({http.client.InvalidURL.__name__})"


def _error_body(e: urllib.error.HTTPError) -> bytes:
    try:
        return e.read() or b""
    except OSError:
        return b""


def http_error_line(e: urllib.error.HTTPError) -> str:
    """`error_line` of an urllib HTTPError."""
    return error_line(e.code, str(e.reason), _error_body(e))


def _detail_reason(raw: bytes) -> str:
    """The `detail.reason` of Loom's error envelope; "" for none."""
    return str(refusal_detail(raw).get("reason") or "")


@dataclass(frozen=True)
class OpReply:
    status: int  # HTTP status; 0 = no HTTP answer
    body: dict[str, Any]  # the JSON object answered on 2xx; {} otherwise
    error: str  # "" on 2xx; else the HTTP error line, or the network or no-answer text
    rc: int  # 0 on 2xx; 6 HTTP error or a non-object body; 7 network; 1 no answer
    retry_after_s: float = 2.0  # an HTTP error's Retry-After (absent or unparsable 2.0; at most 30)
    reason: str = ""  # an HTTP error's `detail.reason`; "" for none


def _retry_after(headers: Mapping[str, str] | Message[str, str] | None) -> float:
    try:
        s = float((headers or {}).get("Retry-After") or "")
    except ValueError:
        return 2.0
    return min(s, 30.0) if s > 0 else 2.0


def _open(req: urllib.request.Request, headers: dict[str, str], timeout: float) -> Any:
    """Open `req` (`_open_signed`). A call the server's request pool refused before it
    ran (`shed_wait_s`) is sent once more after the wait it names, and the second answer
    stands: `conversation.import` and `memory.set_from_messages` are batch and background
    ops, which the pool refuses before it is full."""
    try:
        return _open_signed(req, headers, timeout)
    except urllib.error.HTTPError as e:
        if e.code != 429:
            raise
        raw = _error_body(e)
        wait = shed_wait_s(e.code, raw)
        if wait is None:
            # Its body was read to tell; the caller reads it again from this copy.
            raise urllib.error.HTTPError(
                req.full_url, e.code, e.msg, e.hdrs, io.BytesIO(raw)
            ) from None
        e.close()
    time.sleep(wait)
    return _open_signed(req, headers, timeout)


def _open_signed(req: urllib.request.Request, headers: dict[str, str], timeout: float) -> Any:
    """Open `req`. A 401 to a `loom login` session's token is answered by one refresh
    and the same request once more, and the second answer stands; the renewed token is
    left in `headers`, the dict the run's later calls are built from."""
    try:
        return _client.open_request(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        scheme, _, sent = (req.get_header("Authorization") or "").partition(" ")
        token = renewed(sent, req.full_url) if e.code == 401 and scheme == "Bearer" else ""
        if not token:
            raise
        e.close()
    headers["Authorization"] = f"Bearer {token}"
    req.add_header("Authorization", headers["Authorization"])
    return _client.open_request(req, timeout=timeout)


def post_op(
    base: str, headers: dict[str, str], op: str, body: dict[str, Any], *, timeout: float
) -> OpReply:
    """POST one op and tell its outcomes apart: an HTTP status (a 404 from an older
    replica, a 503 to retry), a network failure, no answer, or a JSON object. Nothing
    is sent to a `base` that `address_refusal` refuses."""
    refusal = address_refusal(base)
    if refusal:
        return OpReply(0, {}, refusal, 7)
    req = urllib.request.Request(
        f"{base}/v1/{op}", data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with _open(req, headers, timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:  # before URLError: it is one
        raw = _error_body(e)
        line = error_line(e.code, str(e.reason), raw)
        return OpReply(e.code, {}, line, 6, _retry_after(e.headers), _detail_reason(raw))
    except http.client.InvalidURL:
        return OpReply(0, {}, _NO_REQUEST, 7)
    except urllib.error.URLError as e:  # before OSError: it is one
        return OpReply(0, {}, f"network error: {e.reason}", 7)
    except OSError as e:  # a read timeout, a dropped connection
        shown = server_shown(base)
        return OpReply(
            0, {}, f"no answer from {shown} within {timeout:.0f} s ({type(e).__name__})", 1
        )
    try:
        parsed = json.loads(raw or b"{}")
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        return OpReply(status, {}, f"{op} answered {status} with no JSON object", 6)
    count_notes(parsed)
    return OpReply(status, parsed, "", 0)


def capabilities(base: str, headers: dict[str, str]) -> tuple[dict[str, set[str]], OpReply]:
    """Each op `ops.capabilities` lists, with its request fields, and the last reply: a
    reply cut to its budget is followed by its `next_cursor`, which lists the rest."""
    fields: dict[str, set[str]] = {}
    body: dict[str, Any] = {}
    while True:
        r = post_op(base, headers, "ops.capabilities", body, timeout=15.0)
        ops = r.body.get("ops")
        listed = [o for o in ops if isinstance(o, dict)] if isinstance(ops, list) else []
        fields.update(
            {str(o.get("name")): {str(f) for f in o.get("request_fields") or []} for o in listed}
        )
        # A cursor that does not read past the last one ends the walk.
        after = r.body.get("next_cursor")
        if r.rc or not isinstance(after, str) or after <= body.get("cursor", ""):
            return fields, r
        body = {"cursor": after}


def checked_ops(
    base: str, headers: dict[str, str], op: str, purpose: str
) -> tuple[int, dict[str, set[str]]]:
    """`check_op`, with the request fields of every op the same read listed."""
    fields, r = capabilities(base, headers)
    if r.rc:
        print(f"ERROR: could not check server capabilities: {r.error}", file=sys.stderr)
        return r.rc, {}
    if op not in fields:
        shown = server_shown(base)
        print(
            f"ERROR: server at {shown} does not support {op}; upgrade the server before {purpose}",
            file=sys.stderr,
        )
        return 4, {}
    return 0, fields


def check_op(base: str, headers: dict[str, str], op: str, purpose: str) -> int:
    """0 when `ops.capabilities` lists `op`; else the error printed and its exit code
    (4: the server lacks it)."""
    return checked_ops(base, headers, op, purpose)[0]


def post_turn(
    base: str,
    headers: dict[str, str],
    body: dict[str, Any],
    *,
    use_import: bool,
    thread_id: str,
    index: int,
    written: int,
) -> tuple[int, dict[str, Any], bool]:
    """POST one `conversation.import` (with the turn's source time) or
    `conversation.append` payload; (exit code, the answer, whether a request was
    built). Nothing is sent to a `base` that `address_refusal` refuses, and no request
    is built from it or from an address the standard library refuses: the server
    cannot have stored the turn."""
    where = f"thread {thread_id} turn {index}"
    refusal = address_refusal(base)
    if refusal:
        print(f"ERROR: {where}: {refusal}", file=sys.stderr)
        return 7, {}, False
    data = json.dumps(body).encode("utf-8")
    req = (
        urllib.request.Request(
            f"{base}/v1/conversation.import", data=data, headers=headers, method="POST"
        )
        if use_import
        else urllib.request.Request(
            f"{base}/v1/conversation.append", data=data, headers=headers, method="POST"
        )
    )
    try:
        with _open(req, headers, 15) as resp:
            raw_resp = resp.read()
    except urllib.error.HTTPError as e:
        print(f"ERROR: {where} failed: {http_error_line(e)}", file=sys.stderr)
        return 6, {}, True
    except http.client.InvalidURL:
        print(f"ERROR: {where}: {_NO_REQUEST}", file=sys.stderr)
        return 7, {}, False
    except urllib.error.URLError as e:
        print(f"ERROR: {where} network error: {e}", file=sys.stderr)
        return 7, {}, True
    except OSError as e:  # a read timeout or a dropped connection after connect
        print(
            f"ERROR: {where}: no answer from {server_shown(base)} ({type(e).__name__}: {e}); "
            f"{written} turn(s) were written before it",
            file=sys.stderr,
        )
        return 1, {}, True
    try:
        parsed = json.loads(raw_resp or b"{}")
    except ValueError:
        return 0, {}, True
    count_notes(parsed)
    return 0, parsed if isinstance(parsed, dict) else {}, True


def post_json_op(
    base: str, op_name: str, body: dict[str, Any], headers: dict[str, str]
) -> dict[str, Any] | None:
    """Best-effort POST of a read; the decoded object, or None on any failure."""
    r = post_op(base, headers, op_name, body, timeout=15.0)
    return r.body if r.rc == 0 else None


@dataclass(frozen=True)
class ThreadTurns:
    count: int  # the live turns of the thread the reader reaches
    ids: frozenset[str]  # their msg ids, when they were read


def thread_turns(
    base: str, headers: dict[str, str], where: dict[str, str], thread_id: str, *, ids: bool
) -> tuple[ThreadTurns, OpReply]:
    """The live turns of one thread `where` (org, namespace, agent) names: how many, and
    with `ids` their msg ids, paged through conversation.list. The reply of the last
    call says whether every call answered."""
    body = {**where, "thread_id": thread_id}
    r = post_op(
        base,
        headers,
        "conversation.get",
        {**body, "include_messages": ids, "limit": _THREAD_PAGE},
        timeout=30.0,
    )
    count = int(r.body.get("msg_count") or 0)
    found: set[str] = set()
    rows, cursor = r.body.get("messages"), r.body.get("next_cursor")
    for _ in range(_MAX_THREAD_PAGES):
        found.update(str(m.get("msg_id") or "") for m in rows or [] if isinstance(m, dict))
        if r.rc or not ids or not cursor:
            break
        page = {**body, "limit": _THREAD_PAGE, "cursor": cursor}
        r = post_op(base, headers, "conversation.list", page, timeout=30.0)
        rows, cursor = r.body.get("rows"), r.body.get("next_cursor")
    return ThreadTurns(count, frozenset(found)), r


@dataclass(frozen=True)
class NamespacePolicy:
    recording: bool
    retention_days: int  # the namespace's effective conversation retention; 0 = none
    own: bool  # the caller's own namespace
    owner_email: str


def namespace_policy(
    base: str, org: str, namespace: str, headers: dict[str, str]
) -> NamespacePolicy | None:
    """The target's recording switch, retention and owner from namespace.get; None when
    it cannot be read, or the server is too old to answer its effective retention."""
    info = post_json_op(base, "namespace.get", {"org": org, "namespace": namespace}, headers)
    if info is None or info.get("effective_retention_conversations_days") is None:
        return None
    try:
        retention_days = max(0, int(info["effective_retention_conversations_days"]))
    except (TypeError, ValueError):
        return None
    return NamespacePolicy(
        recording=bool(info.get("conversation_logging_enabled")),
        retention_days=retention_days,
        own=info.get("own") is True,
        owner_email=str(info.get("owner_email") or ""),
    )


@dataclass(frozen=True)
class Readers:
    count: int  # people and agents with a live grant on the namespace
    truncated: bool  # more than one page: `count` is a floor
    admins: tuple[str, ...]


def readers(base: str, org: str, namespace: str, headers: dict[str, str]) -> Readers | None:
    """Who reads the target's sessions, from grants.list; None when it cannot be read."""
    body = {"org": org, "namespace": namespace, "limit": _READERS_PAGE}
    got = post_json_op(base, "grants.list", body, headers) or {}
    rows = got.get("rows")
    if not isinstance(rows, list):
        return None
    live = [r for r in rows if isinstance(r, dict) and r.get("status", "active") == "active"]
    admins = tuple(str(r.get("subject") or "") for r in live if r.get("role") == "admin")
    return Readers(len(live), got.get("truncated") is True, admins)


def ledger_mark(
    base: str,
    org: str,
    namespace: str,
    headers: dict[str, str],
    session_id: str,
    *,
    on_wait: Callable[[str], None] | None = None,
) -> LedgerMark | None:
    """Whether the run ledger of one namespace marks the session off the record. None
    when it cannot tell: an HTTP or network failure, a full page, a value of the wrong
    type, or a session id run.list reads as every session."""
    if session_id.strip() in ("", "*", "-"):
        return None
    body = {
        "org": org,
        "namespace": namespace,
        "session_id": session_id,
        "limit": _LEDGER_RUNS,
        "fields": ["metadata"],
    }
    r = post_op(base, headers, "run.list", body, timeout=15.0)
    for _ in range(LEDGER_BUSY_RETRIES):
        # run.list draws the namespace's default bucket (burst 50, 10 a second), which
        # an import of many sessions empties.
        if r.status != 429:
            break
        if on_wait is not None:  # "by default": an admin override changes it
            on_wait(
                f"waiting {r.retry_after_s:g} s: the server limits run.list to 10 a second "
                "by default"
            )
        time.sleep(r.retry_after_s)
        r = post_op(base, headers, "run.list", body, timeout=15.0)
    if r.rc != 0:
        return None
    runs = r.body.get("runs")
    if not isinstance(runs, list) or len(runs) >= _LEDGER_RUNS:
        return None
    off, spans = False, 0
    for run in runs:
        meta = run.get("metadata") if isinstance(run, dict) else None
        count = (meta.get("off_record_spans") or 0) if isinstance(meta, dict) else None
        if not isinstance(meta, dict) or not isinstance(count, int) or isinstance(count, bool):
            return None
        off = off or meta.get("off_record") is True
        spans = max(spans, count)
    return LedgerMark(off=off, spans=spans)


def ledger_reader(
    base: str,
    org: str,
    namespaces: Sequence[str] | None,
    headers: dict[str, str],
    *,
    on_wait: Callable[[str], None] | None = None,
) -> LedgerRead:
    """A session's off mark across `namespaces` (the import's target, then where the
    plugin records): off when any marks it, the most spans any counts. `LedgerUnread`
    naming the first ledger that cannot be read, or naming none when `namespaces` is None
    (the plugin's cannot be resolved)."""

    def read(session_id: str) -> LedgerMark | LedgerUnread:
        if namespaces is None:
            return LedgerUnread("")
        marks = []
        for ns in namespaces:
            mark = ledger_mark(base, org, ns, headers, session_id, on_wait=on_wait)
            if mark is None:
                return LedgerUnread(ns)
            marks.append(mark)
        return LedgerMark(off=any(m.off for m in marks), spans=max(m.spans for m in marks))

    return read
