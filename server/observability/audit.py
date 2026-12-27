"""Audit log writer with per-row SHA-256 tamper hashes.

Each row carries `row_hash = SHA-256(canonical(row))`; recomputing it at
read time detects content tampering. This is per-row tamper detection, NOT
a hash chain — chaining to a predecessor forks under concurrent writers
without a single-leader writer, which a stateless Control Plane isn't.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Iterable
from datetime import UTC, date, datetime
from enum import Enum
from types import UnionType
from typing import Any, Literal, Union, get_args, get_origin
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from server.core import audit_label
from server.core.background import TaskSet
from server.core.ch import get_client
from server.core.ch_writes import batched_insert_settings, unawaited_insert_settings
from server.core.hashing import sha256_value
from server.core.logging_config import request_id_var
from server.core.repo_base import _CHClient
from server.observability import pg_pipeline
from server.observability.instance import stamp_row
from server.operations.base import LedgerWithheld, Operation
from server.settings import settings

log = logging.getLogger(__name__)

# Rows of the `emit`, `emit_unawaited` and `emit_many` writes that raised since this process
# started, of the `memory.set` receipts that were not acknowledged
# (`set_commit._audit_set_receipt`), and of the `memory.set.verdict` rows whose peers could
# not be read (`set_after_answer._audit_verdict`), by event type. The server names every
# event type (an op name or one of its own events), so the map is bounded and names no
# tenant.
_dropped: dict[str, int] = {}


def count_dropped(event_type: str, rows: int) -> None:
    """Count `rows` audit rows of `event_type` this process could not write. `event_type`
    is a name the server chose, never a request's value: `/v1/health` prints the counted
    types to a caller with no token. `emit_strict` counts nothing, since it raises to a
    caller that answers for the row. The writer of a `memory.set` receipt under the
    ClickHouse authority, whose memory row is stored by then, counts the receipt here, and
    the verdict step a `memory.set.verdict` row whose peers it could not read."""
    _dropped[event_type] = _dropped.get(event_type, 0) + rows


def stats() -> dict[str, Any]:
    """Rows of this process's fail-open audit writes that raised, of its `memory.set`
    receipts that were not acknowledged after their row was stored, and of its
    `memory.set.verdict` rows whose peers could not be read, in total and by event type, for
    `/v1/health` (the `audit_writes_dropped` problem and `?include=events`) and
    `loom.audit.dropped`. An upper bound on the rows missing (an insert that raised may have
    landed, and a failed `memory.auto_supersede` record is owed to the projection repair,
    which writes it), except an op's row a ClickHouse server queued and then failed to
    flush, which only `system.asynchronous_insert_log` records, a `memory.set` receipt that
    was never sent (its row's own insert raised after the row landed, or its write failed or
    was cancelled before the receipt), a `memory.set.verdict` row whose step failed or was
    cancelled after its verdict landed, which its `set.verdict` drop counts, and the record
    of a `namespace.restore` that raised after its rows were restored, which a retry
    writes."""
    by_event_type = dict(_dropped)
    return {"dropped": sum(by_event_type.values()), "by_event_type": by_event_type}


def _canonical(row: dict[str, Any]) -> bytes:
    """Deterministic byte serialization. Sorted keys, ASCII-safe JSON."""
    return json.dumps(row, sort_keys=True, default=str, ensure_ascii=True).encode("utf-8")


def _to_str(v: Any) -> str:
    """ClickHouse FixedString(N) round-trips as `bytes` via clickhouse-connect.
    Normalize to str so hash comparisons work."""
    if isinstance(v, bytes):
        return v.decode("utf-8")
    return str(v)


def _row_hash(row: dict[str, Any]) -> str:
    h = hashlib.sha256()
    h.update(_canonical(row))
    return h.hexdigest()


def _normalize_ts(ts: datetime) -> datetime:
    """Return tz-aware UTC ts with millisecond precision.

    clickhouse-connect interprets *naive* datetimes as the client's local
    tz on insert, which would silently shift the stored value if the
    client is not in UTC. We insert tz-aware UTC, and use
    `_ts_canonical_form()` to derive the deterministic string for hashing.
    """
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    else:
        ts = ts.astimezone(UTC)
    ms = (ts.microsecond // 1000) * 1000
    return ts.replace(microsecond=ms)


def _ts_canonical_form(ts: datetime) -> str:
    """The string used inside the canonical-JSON hash payload.

    `DateTime64(3)` round-trips as a naive Python datetime in some
    clickhouse-connect versions and tz-aware in others. Strip to naive
    UTC at ms precision on both write and read so the hash agrees.
    """
    if ts.tzinfo is not None:
        ts = ts.astimezone(UTC).replace(tzinfo=None)
    ms = (ts.microsecond // 1000) * 1000
    return ts.replace(microsecond=ms).isoformat()


async def emit(
    event_type: str,
    *,
    org: str,
    namespace: str,
    actor: str,
    subject: dict[str, Any] | list[Any] | str | None = None,
    request_id: str | None = None,
    ts: datetime | None = None,
    consumer: str | None = None,
) -> str:
    """Write one audit row. Returns the row_hash. Never raises (errors logged).

    `request_id`: None reads the id of the request the row is written in
    (`audit_row`).

    `consumer`: the client the request spoke for; None reads
    the request-scoped value the transport published, so every audit row a
    request produces carries it without per-call plumbing. Outside the hash
    payload, like the build/instance stamps."""
    try:
        return await emit_strict(
            event_type,
            org=org,
            namespace=namespace,
            actor=actor,
            subject=subject,
            request_id=request_id,
            ts=ts,
            consumer=consumer,
        )
    except Exception as e:  # fail open: an audit write never fails the op it records
        count_dropped(event_type, 1)
        log.exception("audit.emit failed for event_type=%s: %s", event_type, e)
        return ""


async def emit_strict(
    event_type: str,
    *,
    org: str,
    namespace: str,
    actor: str,
    subject: dict[str, Any] | list[Any] | str | None = None,
    request_id: str | None = None,
    ts: datetime | None = None,
    consumer: str | None = None,
    ch: _CHClient | None = None,
) -> str:
    """`emit` that raises when the row is not written: for a record an op depends on (an
    Undo's, which the conflict resolver reads; a restore's, which marks it done).
    A point receipt uses its writer's selected client to reach the same store."""
    row = audit_row(
        event_type,
        org,
        namespace,
        actor,
        subject,
        request_id=request_id,
        ts=ts,
        consumer=consumer,
    )
    await (ch or get_client()).insert("loom.audit_log", [row], settings=batched_insert_settings())
    pg_pipeline.record_insert("audit_log", 1)
    return str(row["row_hash"])


async def emit_strict_each(
    event_type: str,
    *,
    org: str,
    namespaces: Iterable[str],
    actor: str,
    subject: dict[str, Any] | list[Any] | str | None = None,
    request_id: str | None = None,
) -> None:
    """`emit_strict` of one event in each of `namespaces`, at one time and in one insert, so
    its rows land together or none does: for a change that holds in all of them at once."""
    ts = datetime.now(UTC)
    rows = [
        audit_row(event_type, org, ns, actor, subject, request_id=request_id, ts=ts)
        for ns in namespaces
    ]
    if not rows:
        return
    await get_client().insert("loom.audit_log", rows, settings=batched_insert_settings())
    pg_pipeline.record_insert("audit_log", len(rows))


# The op audit rows chDB is writing in tasks of this process (`emit_unawaited`).
_unawaited = TaskSet()
# not a setting: a backstop for a stalled store, past which a call waits for its row
_UNAWAITED_TASKS_MAX = 256


async def emit_unawaited(
    event_type: str,
    *,
    org: str,
    namespace: str,
    actor: str,
    subject: dict[str, Any] | list[Any] | str | None = None,
    request_id: str | None = None,
) -> None:
    """`emit` for an op's audit row, which the call does not wait to land. A ClickHouse
    server answers once the row is in its async insert queue and writes it with the next
    flush. chDB has no such queue and writes a row before it answers, so there the row is
    inserted in a task; with `_UNAWAITED_TASKS_MAX` tasks in flight the call waits for its
    row, so a stalled store grows no backlog. Never raises."""
    try:
        # Built here, in the request, whose context gives the token and consumer stamps
        # and, when none is passed, the request's id.
        row = audit_row(event_type, org, namespace, actor, subject, request_id=request_id)
    except Exception as e:  # fail open: an audit write never fails the op it records
        count_dropped(event_type, 1)
        log.exception("audit.emit_unawaited failed for event_type=%s: %s", event_type, e)
        return
    if settings.storage == "chdb" and len(_unawaited) < _UNAWAITED_TASKS_MAX:
        _unawaited.spawn(_insert_unawaited(row), name=f"audit {event_type}")
    else:
        await _insert_unawaited(row)


async def _insert_unawaited(row: dict[str, Any]) -> None:
    try:
        await get_client().insert("loom.audit_log", [row], settings=unawaited_insert_settings())
        pg_pipeline.record_insert("audit_log", 1)
    except Exception as e:  # fail open: an audit write never fails the op it records
        count_dropped(row["event_type"], 1)
        log.exception("audit.emit_unawaited failed for event_type=%s: %s", row["event_type"], e)


async def drain(timeout_s: float = 5.0) -> int:
    """Wait for the rows chDB is still writing in tasks (at most `timeout_s`); returns
    how many were in flight. Shutdown calls it before the client disconnects."""
    live = [t for t in _unawaited if not t.done()]
    if live:
        await asyncio.wait(live, timeout=timeout_s)
    return len(live)


async def emit_many(
    event_type: str,
    *,
    org: str,
    namespace: str,
    actor: str,
    subjects: list[dict[str, Any]],
    request_id: str | None = None,
    wait: bool = True,
) -> None:
    """`emit` for several subjects of one event, in one insert. Never raises. `wait=False`
    answers once a ClickHouse server holds the rows in its async insert queue, as
    `emit_unawaited` does; chDB writes them before it answers either way."""
    if not subjects:
        return
    try:
        rows = [
            audit_row(event_type, org, namespace, actor, s, request_id=request_id) for s in subjects
        ]
        if wait:
            await get_client().insert("loom.audit_log", rows, settings=batched_insert_settings())
        else:
            await get_client().insert("loom.audit_log", rows, settings=unawaited_insert_settings())
        pg_pipeline.record_insert("audit_log", len(rows))
    except Exception as e:  # fail open: an audit write never fails the op it records
        count_dropped(event_type, len(subjects))
        log.exception("audit.emit_many failed for event_type=%s: %s", event_type, e)


# Fields that name what a call acted on and who acted, kept as sent; `version` is here
# because `memory.delete_version`'s is `int | str`, which the number rule misses.
_NAMING_FIELDS = frozenset(
    {
        "org",
        "namespace",
        "agent",
        "subject",
        "actor",
        "grantee",
        "owner_email",
        "requester",
        "approver",
        "decision_maker",
        "key",
        "keys",
        "name",
        "version",
    }
)
_NAMING_SUFFIXES = (
    "_id",
    "_ids",
    "_key",
    "_keys",
    "_uri",
    "_uris",
    "_namespace",
    "_org",
    "_agent",
    "_name",
    "_by",
)
# Parts of a field name that mark a credential, which can end in a naming suffix
# (`refresh_token_id`, `db_password_id`): such a field keeps its length alone whatever its
# suffix. A bare `key` is not one (memory ops address rows by `key`), nor `tokens` (`*_tokens`
# count model tokens); `_CREDENTIAL_KEYS` names the `*_key` compounds that are.
_CREDENTIAL_WORDS = frozenset(
    {
        "password",
        "passwords",
        "passwd",
        "secret",
        "secrets",
        "apikey",
        "token",
        "credential",
        "credentials",
        "authorization",
        "bearer",
        "cookie",
    }
)
_CREDENTIAL_KEYS = ("api_key", "private_key", "signing_key", "encryption_key")


def is_credential(name: str) -> bool:
    """True for a field name that marks a credential. `*_ref` names the environment
    variable that holds one, and `token_budget` a size in model tokens."""
    parts = set(name.split("_"))
    if name.endswith("_ref") or parts & {"budget", "budgets"}:
        return False
    return bool(_CREDENTIAL_WORDS & parts) or any(key in name for key in _CREDENTIAL_KEYS)


# `is_credential` reads a field name in lower snake case; a key a caller wrote holds the
# caller's own spelling. Each pattern is one reading of where the words of a name break.
# All three break at a character that is no ASCII letter or digit (`client-secret`,
# `X-Api-Key`). The first also breaks at a capital after a lower-case letter or a digit
# and at the last capital of a run before a lower-case letter (`apiKey`, `DBPassword`);
# the second keeps a run of capitals whole before a lower-case word (`APIkey`,
# `DBpassword`); the third breaks at no capital (`passWord`, `PASSword`).
_WORD_BREAKS = (
    re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|[^A-Za-z0-9]+"),
    re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z][A-Z])(?=[a-z])|[^A-Za-z0-9]+"),
    re.compile(r"[^A-Za-z0-9]+"),
)


def marks_credential(key: str) -> bool:
    """True for a key, as a caller spelled it, that marks a credential on any reading of
    where its words break."""
    return any(is_credential(breaks.sub("_", key).lower()) for breaks in _WORD_BREAKS)


def is_vocabulary(annotation: Any) -> bool:
    """True for a Literal or Enum annotation, alone, in a list or inside Optional/Union."""
    origin = get_origin(annotation)
    if origin is Literal:
        return True
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return True
    if origin in (Union, UnionType):
        return all(a is type(None) or is_vocabulary(a) for a in get_args(annotation))
    if origin in (list, tuple, set, frozenset):
        args = [a for a in get_args(annotation) if a is not Ellipsis]
        return bool(args) and all(is_vocabulary(a) for a in args)
    return False


def _is_number_or_time(annotation: Any) -> bool:
    """True for an int, float, bool, datetime or date annotation, alone or inside
    Optional/Union (a lock's `until`, a `valid_at`). A number in a field typed `Any` (a
    memory value) is content, and keeps its length alone."""
    if annotation in (int, float, bool, datetime, date):
        return True
    if get_origin(annotation) in (Union, UnionType):
        return all(a is type(None) or _is_number_or_time(a) for a in get_args(annotation))
    return False


def _nested_model(annotation: Any) -> type[BaseModel] | None:
    """The model a field holds, alone or inside Optional."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    if get_origin(annotation) in (Union, UnionType):
        models = [m for m in map(_nested_model, get_args(annotation)) if m is not None]
        return models[0] if len(models) == 1 else None
    return None


def _chars(value: Any) -> int:
    """A string's characters, else its compact JSON's."""
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def digest(value: Any) -> dict[str, Any]:
    """A value's `sha256_value` (so a memory value's matches its `content_sha256`) and
    length: a string's characters, else its compact JSON's."""
    return {"sha256": sha256_value(value), "chars": _chars(value)}


def keyed(label: bytes, value: str) -> str:
    """The hex HMAC-SHA-256 of `value` (UTF-8) under a key that is the HMAC-SHA-256 of
    `label` under the root secret (`jwt_secret`): a reader of the row without the secret can
    neither reverse it nor confirm a guess of it, as a list of addresses would an unkeyed
    hash, provided they cannot make the server hash a value they choose under the same
    label and scope and read the result back; a caller who can confirms their guesses.
    So each use has its own label, and a use that hashes a value its caller chooses binds
    into `value` the scope its rows are read in (`grants.resolve`: the org and the
    namespace), so a guess hashed in one scope matches no row of another. SCIM hashes the
    subjects the server resolves, which no reader of its rows chooses, so it binds none. A
    rotated secret gives every value another digest, so rows written before and after the
    rotation no longer match."""
    key = hmac.new(settings.jwt_secret.encode(), label, hashlib.sha256).digest()
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()


# The most characters a subject keeps of one identifier it names in clear, so a row stays
# small whatever a stored value holds.
# not a setting: it bounds one audit row, and no deployment gains from another value
NAMED_CHARS = 256


def _kept(text: str) -> dict[str, Any]:
    """`text` cut to `NAMED_CHARS` characters, with its digest: two values with one
    beginning read apart."""
    cut = text if len(text) <= NAMED_CHARS else text[: NAMED_CHARS - 1] + "…"
    return {"text": cut, **digest(text)}


def named(value: Any) -> Any:
    """An identifier a subject names in clear because it is configuration and no secret (a
    token issuer, an audience, a client id, a mail domain): text as given up to
    `NAMED_CHARS` characters. A longer one is `{"text", "sha256", "chars"}`: its first
    characters ending in `…`, and the digest of the whole. Any other value as given."""
    if not isinstance(value, str) or len(value) <= NAMED_CHARS:
        return value
    return _kept(value)


def named_if(value: Any, matched: bool) -> Any:
    """`named(value)` for a name a call sent that `matched` something stored, else None,
    with no hash and no length: text that named nothing can be a pasted secret, and an
    unkeyed hash of a short secret confirms a guess of it."""
    return named(value) if matched else None


def named_url(value: Any) -> Any:
    """A URL a subject names in clear (a key URL, an identity provider's issuer): as
    `named` keeps it when it holds no userinfo, query or fragment. Those can carry a
    credential, which the row leaves out and does not hash: a hash beside the rest of the
    URL confirms a guess of it. A URL with one is `{"text", "sha256", "chars"}` of its
    scheme, host, port and path alone, so two URLs that differ only in the parts left out
    read alike. Text that is no URL with a scheme and a host is None, with no hash and no
    length: any part of it can be the credential. Any other value as given."""
    if not isinstance(value, str):
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    _userinfo, at, host_port = parts.netloc.rpartition("@")
    if not parts.scheme or not host_port:
        return None
    if not (at or parts.query or parts.fragment):
        return named(value)
    # The scheme as the value spells it, as a URL kept whole has it: `urlsplit` lower-cases
    # its own.
    spelled = value.partition(":")[0]
    scheme = spelled if spelled.lower() == parts.scheme else parts.scheme
    return _kept(urlunsplit((scheme, host_port, parts.path, "", "")))


def _shape(model: type[BaseModel], dumped: dict[str, Any]) -> dict[str, Any]:
    """`dumped`, a dump of `model`, as `input_subject` keeps it."""
    fields = model.model_fields
    subject: dict[str, Any] = {}
    for name, value in dumped.items():
        field = fields.get(name)
        annotation = field.annotation if field is not None else None
        # A field named for a SHA-256 (`if_match_sha256`, `approved_sha256`) holds a hash
        # of a stored text, which a reader who guesses the text computes too.
        withheld = names_a_hash(name) or (field is not None and _withholds(field))
        # A nested model is shaped field by field; a free-form dict (a record's fields) has
        # no model and keeps its length below.
        nested = _nested_model(annotation)
        if nested is not None and isinstance(value, dict):
            subject[name] = _shape(nested, value)
            continue
        keep = value in (None, "", [], {}) or (
            not withheld
            and (
                (annotation is not None and _is_number_or_time(annotation))
                or (
                    (name in _NAMING_FIELDS or name.endswith(_NAMING_SUFFIXES))
                    and not is_credential(name)
                )
                or (annotation is not None and is_vocabulary(annotation))
            )
        )
        subject[name] = value if keep else {"chars": _chars(value)}
    return subject


def names_a_hash(name: Any) -> bool:
    """Whether a field's or a key's name says it holds a SHA-256 (`if_match_sha256`,
    `preview_sha256`): the hash the server answered of a stored text, which a reader who
    guesses the text computes too. An audit subject keeps such a value as its length alone
    (`hashes_as_lengths`), and a ledger row leaves it out (`event_args.read_args`)."""
    return isinstance(name, str) and name.endswith("sha256")


def hashes_as_lengths(value: Any) -> Any:
    """`value` with what each key that `names_a_hash` holds, at any depth of its objects
    and lists, as its length alone when not empty: for a subject an op builds from its
    input itself."""
    if isinstance(value, dict):
        return {
            key: {"chars": _chars(item)}
            if names_a_hash(key) and item not in (None, "", [], {})
            else hashes_as_lengths(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [hashes_as_lengths(item) for item in value]
    return value


def _withholds(field: FieldInfo) -> bool:
    """Whether the op marks the field `LedgerWithheld`: text a secret's screen or the `high`
    tier can keep from a reader of the audit log, which any viewer of the namespace has."""
    return any(isinstance(mark, LedgerWithheld) for mark in field.metadata)


def input_subject(input_obj: BaseModel) -> dict[str, Any]:
    """The audit subject of a validated op input that declares no `audit_subject`. Kept as
    sent: empty values, numbers, booleans, dates and times, Literal or Enum values, and
    naming fields not named as a credential, except in a field marked `LedgerWithheld`
    that holds no model. A nested model, in a marked field too, is shaped field by field
    by the same rule. Every other value (a text, a list, a free-form dict, a credential)
    keeps its length alone, never a hash: any viewer of the namespace reads the row
    (`audit.list`), and an unkeyed hash of a short text confirms a guess of it, such as a
    `high` memory's text a writer searched for. A field named for a SHA-256
    (`names_a_hash`), which holds such a hash already, keeps its length alone too."""
    return _shape(type(input_obj), input_obj.model_dump(mode="json"))


def op_subject(op: Operation, input_obj: Any, response_body: Any) -> dict[str, Any]:
    """The subject of the audit row `op` writes once it answers: the op's `audit_subject`,
    else the validated input with its text values as their length (`input_subject`); {}
    when either fails (the row is still written)."""
    try:
        if op.audit_subject:
            return op.audit_subject(input_obj, response_body)
        subject = input_subject(input_obj)
    except Exception:  # noqa: BLE001 — a subject that cannot be built still gets an audit row
        return {}
    return subject if isinstance(subject, dict) else {}


def audit_row(
    event_type: str,
    org: str,
    namespace: str,
    actor: str,
    subject: dict[str, Any] | list[Any] | str | None,
    *,
    request_id: str | None = None,
    ts: datetime | None = None,
    consumer: str | None = None,
) -> dict[str, Any]:
    """One audit row, hashed over its time, event, scope, actor, subject and request; the
    build, consumer and token stamps sit outside the hash. The subject carries the labels of
    the rows it names (`audit_label.stored_subject`). A subject whose keys `sort_keys`
    cannot order (mixed str and int) raises TypeError to the caller.

    `request_id`: None reads the id the transport bound for the request this row is
    written in (`request_ids.bind_request`: an op call and the routes that bind one),
    which a follow-up task of the request keeps, and '' where none is bound, as in a
    worker's loop or a sign-in route. A value passed is kept as it is, '' included: a
    caller that names another id, or none, says so."""
    if request_id is None:
        # Read before the canonical payload: the hash covers it.
        request_id = request_id_var.get() or ""
    ts_norm = _normalize_ts(ts or datetime.now(UTC))
    subject = audit_label.stored_subject(org, namespace, subject)
    subject_json = json.dumps(subject if subject is not None else {}, sort_keys=True, default=str)
    canonical = {
        "ts": _ts_canonical_form(ts_norm),
        "event_type": event_type,
        "org": org,
        "namespace": namespace,
        "actor": actor,
        "subject": subject_json,
        "request_id": request_id,
    }
    row = {
        "ts": ts_norm,
        "event_type": event_type,
        "org": org,
        "namespace": namespace,
        "actor": actor,
        "subject": subject_json,
        "request_id": request_id,
        "row_hash": _row_hash(canonical),
    }
    # Which build, process and launcher wrote the row.
    stamp_row(row)
    from server.observability.consumer import current_consumer

    row["consumer"] = consumer if consumer is not None else current_consumer()
    # The credential that made the request (jti, else the token's sha256 prefix —
    # server/auth/jwt.py::token_id_of); '' outside a request.
    row["token_id"] = _current_token_id()
    return row


def _current_token_id() -> str:
    try:
        from server.auth.context import current_auth

        auth = current_auth()
    except Exception:  # noqa: BLE001 — a ledger stamp never fails the write
        return ""
    return str(getattr(auth, "token_id", "") or "") if auth is not None else ""


def row_matches_hash(row: dict[str, Any]) -> bool:
    """True if `row`'s stored `row_hash` matches a recompute over its
    canonical content. Single source of truth for tamper detection —
    `verify_audit_hashes()`, the audit_verifier worker, and `loom compliance verify-chain` all
    call this. `ts` may be a datetime or an already-canonical string.
    """
    ts_str = _ts_canonical_form(row["ts"]) if isinstance(row["ts"], datetime) else str(row["ts"])
    stored = _to_str(row["row_hash"]).rstrip("\x00")
    canonical = {
        "ts": ts_str,
        "event_type": row["event_type"],
        "org": row["org"],
        "namespace": row["namespace"],
        "actor": row["actor"],
        "subject": row["subject"],
        "request_id": row["request_id"],
    }
    return _row_hash(canonical) == stored


async def verify_audit_hashes(
    *,
    org: str | None = None,
    namespace: str | None = None,
    partition_yyyymm: int | None = None,
) -> tuple[int, int]:
    """Walk rows in the filtered window and count (rows, tampered)."""
    ch = get_client()
    where: list[str] = []
    params: dict[str, Any] = {}
    if org is not None:
        where.append("org = {org:String}")
        params["org"] = org
    if namespace is not None:
        where.append("namespace = {namespace:String}")
        params["namespace"] = namespace
    if partition_yyyymm is not None:
        where.append("toYYYYMM(ts) = {p:UInt32}")
        params["p"] = partition_yyyymm
    where_sql = "WHERE " + " AND ".join(where) if where else ""

    rows = await ch.query_all(
        f"""
        SELECT ts, event_type, org, namespace, actor, subject,
               request_id, row_hash
        FROM loom.audit_log
        {where_sql}
        ORDER BY ts ASC
        """,
        params=params,
    )

    tampered = sum(1 for row in rows if not row_matches_hash(row))
    return (len(rows), tampered)
