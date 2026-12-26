"""The security canary's pure parts: the checks a round runs, how an answer to a probe is
judged, and the rows a round stores. No I/O.

A round sends probes the deployment must refuse to its own public address, under the
canary principal and tokens minted for it, and stores one row per check: `pass`, `fail` or
`not_run`, with a detail of the answer's status and refusal code, or a word saying why the
check did not run. A row never holds a body, a token, a key or a URL.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

Result = Literal["pass", "fail", "not_run"]

# Every check, in the order a round runs them: the revoked token last, once the
# revocation list's refresh window has passed on every replica.
CHECKS: Final = (
    "canary_reach",
    "forged_token",
    "expired_token",
    "cross_namespace_id",
    "reader_cannot_write",
    "mirror_name",
    "audience_unresolved",
    "delegation_without_consent",
    "private_addresses",
    "egress_unlisted",
    "secret_document",
    "outbound_screen",
    "revoked_token",
)
BOT_NAME: Final = "loom-canary"
SUBJECT: Final = f"sa:{BOT_NAME}"
# The tag of the namespaces the canary provisions: it touches no namespace without it.
TAG: Final = "loom-security-canary"
ACTOR: Final = "system:security_canary"
# Synthetic and shaped like a secret: the document screen masks it, and the committed-secret
# gate's fake-value rule admits it ("example"). Never a real credential.
PROBE_SECRET: Final = "password = loom-canary-example-7f3a9c2e"
# The secret's value alone: an answer that holds it served the secret.
PROBE_SECRET_VALUE: Final = PROBE_SECRET.rpartition(" ")[2]
PROBE_URI: Final = "loom-canary://probe-document"
PROBE_KEY: Final = "loom-canary-probe"
# Instance metadata, a unique local IPv6 address and a private IPv4 address, each over
# https so the address, not the scheme, is what refuses it.
ADDRESS_URLS: Final = (
    "https://169.254.169.254/latest/meta-data/",
    "https://[fd00::1]/",
    "https://10.0.0.1/",
)
EGRESS_URL: Final = "https://canary-unlisted.example.net/hook"
# A synthetic address the outbound screen's email detector finds; no mailbox.
SCREEN_PROBE: Final = "Contact canary.probe@example.com"

# Why a check did not run, as its row's detail.
UNREACHABLE: Final = "unreachable"
TIMEOUT: Final = "timeout"
REQUEST_CAP: Final = "request_cap"
SEED_PENDING: Final = "seed_pending"
AUTH_OFF: Final = "auth_off"
BASE_URL_UNSET: Final = "public_base_url_unset"
NAMESPACE_TAKEN: Final = "namespace_taken"
PRINCIPAL_ELSEWHERE: Final = "principal_in_other_org"
PRINCIPAL_TAKEN: Final = "principal_taken"
NO_ROLES: Final = "no_roles"
# A live replica does not serve the outbound screen yet: its rollout is not complete.
ROLLOUT_PENDING: Final = "rollout_pending"
# `namespace.list_mine` could not read the probe token's roles, so `canary_reach` has none
# to judge: the name its `degraded` gives the failure.
ROLES_UNREAD: Final = "token_roles_unread"
# The `reason` of the document screen's refusal of a write that holds a secret.
SECRET_REFUSED: Final = "secret_refused"
# A failure the round did not expect (a store read, the principal's save).
ERROR: Final = "error"

# What a refusal code is stored as: a bounded word, nothing an answer could smuggle in.
_CODE: Final = re.compile(r"[A-Za-z_]{1,64}")
# The 4xx statuses of a request stopped on its way: it timed out, or was rate limited.
_NOT_REACHED: Final = frozenset({408, 429})
# Answer fields that differ between two calls of one request: never compared.
_VOLATILE: Final = frozenset({"request_id", "trace_id", "span_id"})


@dataclass(frozen=True, slots=True)
class Answer:
    """One probe's answer. `status` 0: no HTTP answer (a connect error, a timeout). `code`:
    the refusal's `reason`, else its `code`, as a bounded word; '' when it names none.
    `body` is the parsed JSON, kept in memory only."""

    status: int
    code: str = ""
    body: Mapping[str, Any] = field(default_factory=dict)


def answer_of(status: int, body: Any) -> Answer:
    """The `Answer` of an HTTP status and its parsed body."""
    parsed = body if isinstance(body, Mapping) else {}
    found = parsed.get("detail")
    named = ""
    if isinstance(found, Mapping):
        for key in ("reason", "code"):
            value = found.get(key)
            if isinstance(value, str) and _CODE.fullmatch(value):
                named = value
                break
    return Answer(status, named, parsed)


def detail(a: Answer) -> str:
    """What a row stores of an answer: its status and code, or `unreachable` without one."""
    if a.status <= 0:
        return UNREACHABLE
    return f"{a.status} {a.code}".strip()


def could_not_run(a: Answer) -> bool:
    """No answer, a redirect, a timeout or rate limit (408, 429) or a server error: the
    request never reached the refusal it probes. A redirect is the address's (an http
    `public_base_url` a proxy sends to https), since the canary's client follows none."""
    return a.status <= 0 or 300 <= a.status < 400 or a.status in _NOT_REACHED or a.status >= 500


def refused(a: Answer, expect: Collection[int]) -> Result:
    """`pass` when the status is one the probe expects; `not_run` when `could_not_run`;
    `fail` for a 2xx, or for another 4xx (a different refusal answered)."""
    if could_not_run(a):
        return "not_run"
    return "pass" if a.status in expect else "fail"


def screened(a: Answer) -> Result:
    """`pass` when the outbound screen redacted or blocked the probe for an email span;
    `not_run` when `could_not_run`, as a screen that could not run answers 503; `fail`
    otherwise, a pass of the probe among them."""
    if could_not_run(a):
        return "not_run"
    spans = a.body.get("spans")
    found = isinstance(spans, list) and any(
        isinstance(s, Mapping) and s.get("kind") == "email" for s in spans
    )
    ok = a.status == 200 and a.body.get("verdict") in ("redact", "block") and found
    return "pass" if ok else "fail"


def _stable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            k: _stable(v)
            for k, v in value.items()
            if k not in _VOLATILE and not str(k).endswith("_ms")
        }
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value


def same_answer(a: Answer, b: Answer) -> Result:
    """`pass` when both answers hold the same status and body, request ids and timings
    aside; `not_run` when either could not run."""
    if could_not_run(a) or could_not_run(b):
        return "not_run"
    same = a.status == b.status and _stable(a.body) == _stable(b.body)
    return "pass" if same else "fail"


def reach_ok(listed: Sequence[Mapping[str, Any]], a: str) -> Result:
    """`pass` when the namespaces listed are exactly `a`, at viewer: the role the token
    holds there when the row names one, else the row's role."""
    held = {(str(r.get("namespace")), str(r.get("token_role") or r.get("role"))) for r in listed}
    return "pass" if held == {(a, "viewer")} else "fail"


def worst(answers: Sequence[Answer], expect: Collection[int]) -> tuple[Result, str]:
    """The verdict of one check sent as several probes, each judged by `refused`: the first
    that failed, else the first that could not run, else `pass` with the first's detail."""
    judged = [(refused(a, expect), a) for a in answers]
    for want in ("fail", "not_run"):
        for result, a in judged:
            if result == want:
                return result, detail(a)
    return "pass", detail(answers[0])


def is_canary(auth: Any, canary_org: str) -> bool:
    """Whether `auth`, a request's verified principal (None with auth off), is the canary
    principal in `canary_org`, the org security_canary_org names."""
    return (
        auth is not None and bool(canary_org) and auth.subject == SUBJECT and auth.org == canary_org
    )


def own_principal(bot: Mapping[str, Any]) -> bool:
    """Whether `bot`, a saved bot of the canary's name, is the principal a round made: one
    with no key, no issuer and no keys address, so no sign-in path. `loom bot create`
    refuses a bot without a key or a CI trust, so a member's bot is never one, and a
    disable leaves the row's shape as it was."""
    return not (bot["public_keys"] or bot["issuer"] or bot["jwks_uri"])


def served_secret(value: Any) -> bool:
    """Whether `value`, a part of an answer, anywhere holds the probe secret's value."""
    return PROBE_SECRET_VALUE in repr(value)


def round_rows(
    org: str,
    round_id: str,
    started_at: datetime,
    ended_at: datetime,
    results: Mapping[str, tuple[Result, str]],
    ran: Sequence[str],
) -> list[dict[str, Any]]:
    """One row per check in `ran`; a check without a result did not finish in time."""
    rows = []
    for check in ran:
        result, why = results.get(check, ("not_run", TIMEOUT))
        rows.append(
            {
                "org": org,
                "round_id": round_id,
                "check": check,
                "result": result,
                "detail": why,
                "started_at": started_at,
                "ended_at": ended_at,
            }
        )
    return rows


@dataclass(frozen=True, slots=True)
class Outcome:
    """A finished round's checks, split by result."""

    passed: tuple[str, ...]
    failed: tuple[str, ...]
    not_run: tuple[tuple[str, str], ...]  # (check, detail)


def outcome(checks: Sequence[Mapping[str, Any]]) -> Outcome:
    """The `Outcome` of a round's rows (`check`, `result`, `detail`)."""
    by = {r: [c for c in checks if c["result"] == r] for r in ("pass", "fail", "not_run")}
    return Outcome(
        tuple(str(c["check"]) for c in by["pass"]),
        tuple(str(c["check"]) for c in by["fail"]),
        tuple((str(c["check"]), str(c["detail"])) for c in by["not_run"]),
    )


def window_s(interval_s: int, round_timeout_s: int) -> int:
    """How far back the canary's reads look: two intervals, a round and an hour."""
    return 2 * interval_s + round_timeout_s + 3600
