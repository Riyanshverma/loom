"""An argument the op does not know is named, never dropped.

Every op's input model ignores keys it has no field for, over HTTP and over
MCP alike, so a misnamed argument would vanish with a 200: `task.complete`
with ``result: {...}`` (the field is ``outcome``) would answer ``done`` and
store an empty outcome. This module names such keys so the transports can say so:

- ``ignored_args``: the top-level keys the op's model has no field (or alias)
  for, minus the keys the transport itself reads (consumer, traffic class,
  explain, the idempotency key), plus the fields the op itself reports it did
  not apply (its result's ``ignored_args``), listed first;
- ``did_you_mean``: for each, the closest field name when one is close.

An op that changes state (any op that is not ``Operation.read_only``: WRITER
or above, audited, or marked ``writes``) refuses a key that is a close match
for one of its fields (`refusal`): the caller meant that field, and the write
it would have made is not the one it asked for. Its message writes the key as a
quoted name (`quoted_name`), or as `(name not shown)` when the quoted form is past
the bound on a listed name. It also refuses ``dry_run`` and ``preview_sha256`` when it
has no field for them (`DRY_RUN_KEYS`): the caller asked for nothing to change, which
an op that does not know the key would ignore. A memory update with ``pinned``
also stops before it rewrites a row without changing the pin. Every other unknown key is
served and reported — a client a release behind the server keeps working.

The names a call may carry (`known_fields`, `TRANSPORT_KEYS`, `IDENTITY_KEYS`) and the
keys a model would drop (`unread_keys`) are defined in `server.operations.arguments`,
which `skill.check`, the ledger (`server.observability.event_args`) and
`knowledge.composite.set` read too.

MCP's `loom_search` answer names one more: the `namespace` the screen dropped from the
call (`search_ignored_block`).

An identity field UTF-8 cannot encode, and an org or a namespace name past its bound, is
refused by its field's name (`unservable_name`).

A call whose unread argument names cannot all be listed is refused
(`unlisted_names_refusal`), so `ignored_args` always names every key the op did not read.

An argument nested deeper than `MAX_NESTING` is refused by name, written as a quoted name
or left out when that name is not shown (`nesting_refusal`), and an answer nested deeper
than the encoder writes is served cut and noted (`served`).
"""

from __future__ import annotations

import difflib
import re
from contextvars import ContextVar
from typing import Any, Final

from pydantic import BaseModel, TypeAdapter

from server.core.errors import ValidationError
from server.core.hashing import valid_unicode
from server.core.listed_names import NAME_NOT_SHOWN, header_names, names_fit, quoted_name
from server.core.naming import sent_name_refusal
from server.core.nesting import ANSWER_CUT, ANSWER_WRAP, MAX_NESTING, cut_copy, nests_past
from server.operations.arguments import IDENTITY_KEYS, known_fields, unread_keys
from server.transport._common import NAMESPACE_FIELDS


def asks_namespace(op_name: str) -> bool:
    """Whether MCP asks a call of `op_name` for its `namespace` instead of filling it: a
    tracker op's names a tracker index, which no default fills (a code op's comes from the
    connection's code scope or the code plane). The listed schema, `loom_op` help, the
    validation feedback and the defaults fill read it."""
    return op_name.startswith("tracker.")


def fills_namespace(op_name: str) -> bool:
    """Whether MCP may fill a call of `op_name` that names no `namespace` with the caller's
    default memory namespace: not a code op, whose namespace comes from the connection's
    code scope or the code plane, nor a tracker op (`asks_namespace`). MCP's default fill
    and the SDKs' generated `NO_DEFAULT_NAMESPACE_OPS` both read it."""
    return not (asks_namespace(op_name) or op_name.startswith("code."))


# The input fields in which a call names one org.
ORG_FIELDS: tuple[str, ...] = ("org", "from_org")


def unservable_name(args: Any) -> ValidationError | None:
    """The 422 for a call no gate may read a name of, else None: an identity field that
    holds a lone surrogate (half of a UTF-16 pair, which JSON can carry and UTF-8 cannot
    encode), named first in alphabetical order, then an org (`ORG_FIELDS`) or a namespace
    (`NAMESPACE_FIELDS`) past the bound a call may send (`sent_name_refusal`). It names the
    field and never the value: no stored row holds a lone surrogate, and no limiter key,
    cache entry, statement or ledger row is to hold a name past its bound. The bound is the
    length alone, of a new name and of one in use: which names may start a namespace is
    judged after it, where the name is registered (`namespace_autoregister.refuse_new_name`).
    A value that is not a string is the model's to refuse."""
    if not isinstance(args, dict):
        return None
    for name in sorted(IDENTITY_KEYS):
        value = args.get(name)
        if isinstance(value, str) and not valid_unicode(value):
            return ValidationError(
                f"`{name}` holds a lone surrogate (half of a UTF-16 pair), which UTF-8 "
                "cannot encode",
                field=name,
            )
    for name in ORG_FIELDS:
        value = args.get(name)
        if isinstance(value, str) and (reason := sent_name_refusal("org", value)):
            return ValidationError(f"`{name}`: {reason}", field=name)
    for name in NAMESPACE_FIELDS:
        value = args.get(name)
        if isinstance(value, str) and (reason := sent_name_refusal("namespace", value)):
            return ValidationError(f"`{name}`: {reason}", field=name)
    return None


# difflib ratio at or above which an unknown key is read as a misspelling of
# a field ("namepsace" → "namespace", "tag" → "tags", "memory_keys" →
# "memory_key"). Below it the key is reported without a suggestion.
CLOSE_MATCH_CUTOFF = 0.8


def unknown_args(model: type[BaseModel], args: Any) -> list[str]:
    """The top-level keys of `args` that `model` would silently drop, sorted."""
    return sorted(unread_keys(model, args))


UNLISTED_NAMES_ERROR = (
    "The call holds argument names the operation does not read that are empty, not valid "
    "UTF-8 or too long to list; nothing ran"
)


def unlisted_names_refusal(op: Any, args: Any) -> dict[str, Any] | None:
    """The 422 detail for a call whose unread argument names cannot all be listed
    (`names_fit`), else None. Every op, read or write. It names no key: `ignored_args`
    and `X-Loom-Ignored-Args` list every unread name of a call that is served."""
    if names_fit(unread_keys(op.input_model, args)):
        return None
    return ValidationError(UNLISTED_NAMES_ERROR).to_detail()


# Synonyms models send for a field the op has (seen in session transcripts
# and the `ignored_args` log). A synonym only counts where the op has the
# target field.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "query": ("text",),  # tracker.similar
    "text": ("addition",),  # working_memory.append
    "limit": ("top_k",),  # tracker.similar
    "key_prefix": ("prefix",),  # memory.list
    "phrase": ("contains",),  # search.query, whose `contains` replaced it
}
# Prefixes a model adds to a field's name that the field itself leaves off
# ("memory_keys" for ApplyTarget.keys, "key_prefix" for prefix).
_STEM_PREFIXES: tuple[str, ...] = ("memory_", "block_", "key_")


def _stem(name: str) -> str:
    for p in _STEM_PREFIXES:
        if name.startswith(p) and len(name) > len(p):
            name = name[len(p) :]
            break
    return name[:-1] if name.endswith("s") and len(name) > 3 else name


def _tokens(name: str) -> frozenset[str]:
    return frozenset(t for t in name.split("_") if t)


def _unique(cands: list[str]) -> str | None:
    return cands[0] if len(cands) == 1 else None


def closest_field(key: str, fields: list[str]) -> str | None:
    """The field `key` most likely meant, or None. In order: a close spelling
    (difflib), a known synonym, the same stem once a model prefix
    and a plural are dropped (memory_keys → keys), and one field whose name
    words contain the key's or are contained in them (block → block_key,
    key_prefix → prefix). The last two count only when one field matches."""
    match = difflib.get_close_matches(key, fields, n=1, cutoff=CLOSE_MATCH_CUTOFF)
    if match:
        return match[0]
    for target in SYNONYMS.get(key, ()):
        if target in fields:
            return target
    stem = _stem(key)
    hit = _unique([f for f in fields if _stem(f) == stem])
    if hit:
        return hit
    kt = _tokens(key)
    return _unique([f for f in fields if (kt < _tokens(f) or _tokens(f) < kt)])


def did_you_mean(model: type[BaseModel], keys: list[str]) -> dict[str, str]:
    """Closest field name for each key that has one (`closest_field`)."""
    fields = sorted(model.model_fields)
    out: dict[str, str] = {}
    for k in keys:
        match = closest_field(k, fields)
        if match:
            out[k] = match
    return out


# A key's words: split at every character that is not a letter or digit and where a
# lowercase letter or digit meets an uppercase one (`orgId`, `target-org-name`).
_KEY_WORDS = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])")


def names_an_org(model: type[BaseModel], args: dict[str, Any]) -> bool:
    """Whether a key of `args` that `model` does not read names an org: one of its words
    starts with "org" in any case (`Org`, `orgId`, `organization`, `tenant_org`). The call
    meant that org, so no transport fills a missing `org` for it and validation names the
    field. `forget_after` and `georgia` hold no such word."""
    fields = model.model_fields
    return any(
        k not in fields and any(w.lower().startswith("org") for w in _KEY_WORDS.split(k))
        for k in args
    )


def ignored_block(op: Any, args: Any) -> dict[str, Any]:
    """``{ignored_args, did_you_mean?}`` for a response, or ``{}``. A key the op discards
    (`Operation.discarded_args`) is named in `ignored_args` and guessed at no field."""
    keys = unknown_args(op.input_model, args)
    if not keys:
        return {}
    block: dict[str, Any] = {"ignored_args": keys}
    guesses = did_you_mean(op.input_model, [k for k in keys if k not in op.discarded_args])
    if guesses:
        block["did_you_mean"] = guesses
    return block


# Whether the MCP screen dropped this call's `namespace`: `loom_search` reads the
# caller's home and own memory namespaces, never one it names
# (`server.transport.mcp_auth._screen_tool_call`, which sets it for every call).
SEARCH_NAMESPACE_DROPPED: ContextVar[bool] = ContextVar(
    "loom_search_namespace_dropped", default=False
)


def search_ignored_block(op: Any, args: Any) -> dict[str, Any]:
    """`ignored_block` for a `loom_search` call over MCP, with the `namespace` the screen
    dropped named first. `namespace` is an identity key, which `unknown_args` never names,
    so it cannot be there twice."""
    block = ignored_block(op, args)
    if not SEARCH_NAMESPACE_DROPPED.get():
        return block
    return {**block, "ignored_args": ["namespace", *block.get("ignored_args", [])]}


# Keys that ask a state-changing op to change nothing (a preview, or a check of one). An op
# with no field for one cannot honour it, so it refuses the call rather than serve it for
# real: a client of a newer release may send one to a replica of this one.
DRY_RUN_KEYS: Final = frozenset({"dry_run", "preview_sha256"})


def refusal(op: Any, block: dict[str, Any]) -> dict[str, Any] | None:
    """The 422 detail for a write sent a key of `DRY_RUN_KEYS` it has no field for, or
    a memory update sent `pinned`, or a near miss for a field, else None (the call is served
    and the block reported). The message writes each such key as a quoted name
    (`quoted_name`); `ignored_args` and `did_you_mean` hold the keys as sent."""
    if op.read_only:
        return None
    if unread := sorted(DRY_RUN_KEYS & set(block.get("ignored_args") or ())):
        return {
            "code": "UNKNOWN_ARGUMENT",
            "message": (
                f"{op.name} does not take {', '.join(quoted_name(k) for k in unread)} on "
                f"this server; nothing was changed. Send the call without "
                f"{'them' if len(unread) > 1 else 'it'} to make the change, or retry once "
                "every replica runs a release that previews this op."
            ),
            "ignored_args": block["ignored_args"],
        }
    pin = "pinned" in (block.get("ignored_args") or ()) and op.name in (
        "memory.update",
        "memory.update_by_id",
    )
    guesses = block.get("did_you_mean") or {}
    if not guesses and not pin:
        return None
    names = sorted(set(guesses) | ({"pinned"} if pin else set()))
    message = f"{op.name} has no argument {', '.join(quoted_name(k) for k in names)}"
    if guesses:
        pairs = ", ".join(f"{quoted_name(k)} → {v!r}" for k, v in sorted(guesses.items()))
        message += f"; did you mean {pairs}?"
    else:
        message += "."
    message += " Nothing was written."
    if pin:
        message += (
            " Use memory.pin with the row identity, value, fields to keep and "
            "content_sha256 as if_match_sha256. An admin can remove the pin with memory.unpin."
        )
    return {
        "code": "UNKNOWN_ARGUMENT",
        "message": message,
        "ignored_args": block["ignored_args"],
        **({"did_you_mean": guesses} if guesses else {}),
    }


def attach(result: Any, block: dict[str, Any]) -> Any:
    """`result` (a dumped dict) with the block merged in; a non-dict result
    is returned as is."""
    if not block or not isinstance(result, dict):
        return result
    merged = _merged(result.get("ignored_args") or [], block["ignored_args"])
    return {**result, **block, "ignored_args": merged}


def _merged(own: list[Any], unknown: list[str]) -> list[str]:
    """The fields an op did not apply itself, then the unknown keys it has no field
    for, each named once."""
    names = [str(k) for k in own]
    return [*names, *(k for k in unknown if k not in names)]


class ArgumentRefused:
    """A refusal made before validation (an argument nested too deep, unread argument
    names that cannot all be listed, a time field the op cannot honour, a write's
    close-match unknown key), raised by the transports as a 422."""

    def __init__(self, detail: dict[str, Any], *, bodiless: bool = False) -> None:
        self._detail = detail
        self._bodiless = bodiless

    def error_detail(self) -> dict[str, Any]:
        return dict(self._detail)

    def ledger_body(self, body: dict[str, Any]) -> dict[str, Any]:
        """The body the refusal's row is filed with: `body`, or none when an op that
        retains no payload refuses names that cannot be listed. That row holds no identity
        field and no argument of the body: it names the token's org, and keeps the
        `consumer` tag the transport read, as every row does."""
        return {} if self._bodiless else body


# The fields that ask for an answer at another time. An op without one of them would
# serve today's state and only name the field in `ignored_args`.
PAST_TIME_FIELDS: tuple[str, ...] = ("known_as_of", "as_of", "as_of_basis")


def past_time_refusal(op: Any, args: Any) -> dict[str, Any] | None:
    """The 422 detail for a call that carries a non-null time field the op's input has no
    field for, else None. Read and write ops alike: a time the op cannot honour is
    refused, never dropped."""
    if not isinstance(args, dict):
        return None
    known = known_fields(op.input_model, include_forbidden=True)
    if known is None:
        return None
    named = [k for k in PAST_TIME_FIELDS if args.get(k) is not None and k not in known]
    if not named:
        return None
    return {
        "code": "PAST_TIME_UNSUPPORTED",
        "message": (
            f"{op.name} cannot answer for another time: it has no argument "
            f"{', '.join(repr(k) for k in named)}. Send the call without "
            f"{'it' if len(named) == 1 else 'them'} to read today's state."
        ),
        "unsupported_args": named,
    }


def nesting_refusal(op: Any, args: Any) -> dict[str, Any] | None:
    """The 422 detail for a call with an argument that nests arrays and objects more than
    `MAX_NESTING` deep, each dot in an object's key counted as a level (`nests_past`),
    else None. Every op, read or write, and an argument the op has no field for alike. It
    names the first such argument in sorted order, as a quoted name (`quoted_name`), and
    never its value; `field` holds the name as sent. A name that cannot be listed, or
    whose quoted form is past the bound on a listed name, is not named."""
    if not isinstance(args, dict):
        return None
    for name in sorted(args):
        if not nests_past(args[name], MAX_NESTING):
            continue
        told = f"nests arrays and objects more than {MAX_NESTING} deep"
        written = quoted_name(name)
        if written == NAME_NOT_SHOWN:
            return ValidationError(f"{op.name}: an argument {told}").to_detail()
        return ValidationError(f"{op.name}: argument {written} {told}", field=name).to_detail()
    return None


def named_argument_error(op: Any, args: Any) -> ArgumentRefused | None:
    """The 422 a call must answer before validation, or None: an argument nested too
    deep, unread argument names that cannot all be listed, a time field the op cannot
    honour, or a write's misspelled argument. Every builder after the second reads names
    that can be listed. The second is filed with no body by an op that retains no
    payload (`ArgumentRefused.ledger_body`)."""
    refused = nesting_refusal(op, args)
    if refused is None and (refused := unlisted_names_refusal(op, args)) is not None:
        return ArgumentRefused(refused, bodiless=op.retains_no_payload)
    refused = refused or past_time_refusal(op, args) or refusal(op, ignored_block(op, args))
    return ArgumentRefused(refused) if refused is not None else None


_NOTED: set[tuple[str, str]] = set()


def _note(op: Any, keys: list[str]) -> None:
    """One INFO line per (op, key) per process: the operator sees which
    clients lose which fields without a line per call."""
    import logging

    if op.retains_no_payload:
        return
    op_name = op.name
    fresh = [k for k in keys if (op_name, k) not in _NOTED]
    if not fresh:
        return
    if len(_NOTED) < 4096:
        _NOTED.update((op_name, k) for k in fresh)
    logging.getLogger("server.transport.arg_check").info(
        "ignored_args %s %s", op_name, ",".join(fresh)
    )


_ANY = TypeAdapter[Any](Any)
# The note of an answer served cut, as `degraded` lists it.
_NESTING_CUT = "answer: nesting_cut"


def _json_dump(result: Any) -> Any:
    """`result` in JSON mode, by the encoder the route itself uses, dumped inside
    `ANSWER_WRAP` arrays: an answer the route's own encode would refuse for its depth
    is refused here."""
    wrapped = result
    for _ in range(ANSWER_WRAP):
        wrapped = [wrapped]
    body = _ANY.dump_python(wrapped, mode="json")
    for _ in range(ANSWER_WRAP):
        body = body[0]
    return body


def served(result: Any) -> tuple[Any, Any]:
    """The result an answer is built from and its JSON-mode dump. An answer nested deeper
    than the encoder writes is served from a copy in which every array and object below
    level `ANSWER_CUT` is null (the answer object is level 1), noted
    `answer: nesting_cut`: an argument nests at most `MAX_NESTING`, so only a value stored
    without that bound is cut, and what is left of it is deeper than a write accepts. The
    handler's result is not changed. Any other encode error is raised as it is. A result
    that is no model is returned as it is."""
    from server.observability import degradations

    if not hasattr(result, "model_dump"):
        return result, result
    try:
        return result, _json_dump(result)
    except ValueError:
        kept, cut = cut_copy(result, ANSWER_CUT)
        if not cut:
            raise
        degradations.partial("answer", "nesting_cut")
        return kept, _json_dump(kept)


def served_cut(body: Any) -> bool:
    """Whether `body` is the dump of an answer `served` cut, by its note: a replay knows
    the answer by its stored body alone."""
    return isinstance(body, dict) and _NESTING_CUT in (body.get("degraded") or ())


def _ignored_headers(body: Any) -> Any:
    """`body` with the request headers the call sent and Loom did not honour named first
    in `ignored_args` (an `X-Loom-Unmapped-Person` from a caller that may not send it)."""
    from server.auth import unmapped_person

    headers = unmapped_person.ignored()
    if not headers or not isinstance(body, dict):
        return body
    rest = [name for name in body.get("ignored_args") or [] if name not in headers]
    return {**body, "ignored_args": [*headers, *rest]}


def response_body(op: Any, args: Any, result: Any) -> Any:
    """The dumped result a transport returns, with `ignored_args` /
    `did_you_mean` when the call carried keys the op does not read or a header it did
    not honour, and `degraded` when the request served a fallback or a partial read."""
    from server.transport.epoch_nulls import scrub

    _, body = served(result)
    body = scrub(op.output_model, body)  # a zero date is "never"
    block = ignored_block(op, args)
    if block:
        _note(op, block["ignored_args"])
    return response_notes(body, block) if isinstance(body, dict) else body


def response_notes(body: dict[str, Any], block: dict[str, Any]) -> dict[str, Any]:
    """The HTTP request notes, shared by the response and its budget measurement."""
    from server.core.request_work import flag_response
    from server.observability.degradations import on_response

    return flag_response(on_response(_ignored_headers(attach(body, block))))


def header_value(op: Any, args: Any, result: Any) -> str:
    """`X-Loom-Ignored-Args` for an HTTP answer ("" when none): the headers the call sent
    and Loom did not honour, the fields the op itself did not apply (its result's
    `ignored_args`), then the unknown keys."""
    from server.auth import unmapped_person

    own = (
        result.get("ignored_args")
        if isinstance(result, dict)
        else getattr(result, "ignored_args", None)
    )
    names = _merged([*unmapped_person.ignored(), *(own or [])], unknown_args(op.input_model, args))
    return header_names(names)
