"""A composite read: a named, parameterised set of reads a namespace admin declares and a
person approves (docs/features/knowledge.md, Composite reads). Pure: no I/O.

A declaration holds parameters, parts and bindings. Each part is one read of an op Loom
serves (`PART_OPS`): a search, a fetch, a query or a live source's named operation. A
binding fills one field of a part's request at run, from a parameter or from an earlier
part's answer. The digest names one version: the description and the declaration, in
canonical JSON, without the name or the namespace, so the same body under two names has
one digest.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Final, Literal

from server.core.errors import ValidationError
from server.core.hashing import sha256_value
from server.core.listed_names import quoted_name, shown_name
from server.core.read_envelope import NARROWING_REASONS, Applied
from server.knowledge.domain import mark_notes
from server.knowledge.domain.catalog_card import DESCRIPTION_MAX
from server.live.domain.outcomes import JSON_VALUE_HINT
from server.settings.catalog import COMPOSITE_PARTS_CEILING

PartKind = Literal["search", "fetch", "query", "live"]
# The op each part kind runs, with its own input model and handler.
PART_OPS: Final[Mapping[PartKind, str]] = MappingProxyType(
    {
        "search": "search.query",
        "fetch": "knowledge.get",
        "query": "knowledge.query",
        "live": "live.query",
    }
)
ParamType = Literal["string", "integer", "number", "boolean", "strings"]

NAME_PATTERN: Final = r"^[a-z][a-z0-9_]{1,63}$"  # one path segment of a live.query op
PART_ID_PATTERN: Final = r"^[a-z][a-z0-9_]{0,31}$"
PARAM_PATTERN: Final = r"^[a-z][a-z0-9_]{0,31}$"
# A dotted field path of a part's request; a `[]` segment maps a list into objects.
PATH_PATTERN: Final = r"^[a-z_][a-z0-9_]*(\[\])?(\.[a-z_][a-z0-9_]*(\[\])?){0,7}$"
SELECT_PATTERN: Final = r"^(addresses|column:[A-Za-z_][A-Za-z0-9_]{0,63})$"
PARAMS_MAX: Final = 16  # not a setting: parameters fit one form and one card
PARAM_DESCRIPTION_MAX: Final = 300  # not a setting: one parameter's line on the card
BINDINGS_MAX: Final = 16  # not a setting: bindings of one part
REQUEST_CHARS_MAX: Final = 16_000  # not a setting: canonical JSON of one part's request
STRING_PARAM_MAX: Final = 1_000  # not a setting: one string parameter value
STRINGS_PARAM_MAX: Final = 100  # not a setting: items of a `strings` parameter
COMPOSITES_PER_NAMESPACE_MAX: Final = 200  # not a setting: names one namespace holds
# The address a declaration's check puts where a part's answer will bind addresses.
PLACEHOLDER_ADDRESS: Final = "doc://composite/placeholder"
# Supplied from the caller's call, never declared: identity, tenancy, budgets and the
# per-item scope the transport binds for the call (`server.core.per_item_scope`).
RESERVED_FIELDS: Final = frozenset(
    {
        "org",
        "agent",
        "user_id",
        "session_id",
        "read_scope",
        "audience",
        "run_id",
        "deadline_ms",
        "reply_chars",
        "include_per_item",
    }
)
# A live part is one named-operation call: no ad hoc statement, paging or estimate.
LIVE_PART_FIELDS: Final = frozenset({"op", "params", "fields", "max_rows"})
# The fields that pick the namespaces a part reads, at any depth (a fetch's
# `items[].namespace`): set in its request, never bound from a call, so the person who
# approves sees what each part reads.
SCOPE_FIELDS: Final = frozenset({"namespace", "namespace_scope", "namespaces"})
# The op path segment that names a composite read: a live part never calls one.
COMPOSITE_SEGMENT: Final = "composite"
_LIST = "[]"


@dataclass(frozen=True, slots=True)
class Param:
    name: str
    type: ParamType
    required: bool
    default: Any
    description: str


@dataclass(frozen=True, slots=True)
class Binding:
    path: str  # dotted field path inside the part's request
    param: str = ""  # a declared parameter, or
    part: str = ""  # an earlier part's id, with
    select: str = ""  # "addresses" or "column:<name>"


@dataclass(frozen=True, slots=True)
class Part:
    id: str
    kind: PartKind
    request: Mapping[str, Any]
    bindings: tuple[Binding, ...]


@dataclass(frozen=True, slots=True)
class Declaration:
    name: str
    description: str
    params: tuple[Param, ...]
    parts: tuple[Part, ...]


def _invalid(message: str, *, part: str = "", field: str) -> ValidationError:
    detail = {"part": part} if part else {}
    return ValidationError(message, reason="invalid_part", field=field, **detail)


def _refused(code: str, reason: str, **detail: Any) -> ValidationError:
    return ValidationError(mark_notes.refusal_text(code, **detail), reason=reason, **detail)


def segments(path: str) -> list[str]:
    """`path`'s field names and its `[]` marks, in order: `items[].uri` gives
    `["items", "[]", "uri"]`."""
    out: list[str] = []
    for name in path.split("."):
        if name.endswith(_LIST):
            out += [name.removesuffix(_LIST), _LIST]
        else:
            out.append(name)
    return out


def _sets(request: Mapping[str, Any], path: str) -> bool:
    """Whether `request` already holds a value where `path` binds one."""
    at: Any = request
    for name in segments(path):
        if name == _LIST:
            return True  # the binding fills the whole list the request holds
        if not isinstance(at, Mapping) or name not in at:
            return False
        at = at[name]
    return True


def _params(raw: Sequence[Mapping[str, Any]]) -> tuple[Param, ...]:
    seen: set[str] = set()
    out: list[Param] = []
    for i, p in enumerate(raw):
        name = str(p["name"])
        if name in seen:
            raise _invalid(
                f"Parameter {name} is declared twice; give each parameter a name of its own.",
                field=f"params.{i}.name",
            )
        seen.add(name)
        out.append(
            Param(
                name=name,
                type=p["type"],
                required=bool(p.get("required")),
                default=p.get("default"),
                description=str(p.get("description") or ""),
            )
        )
    return tuple(out)


def _check_request(part_id: str, kind: PartKind, request: Mapping[str, Any]) -> None:
    for key in sorted(request):
        if key in RESERVED_FIELDS:
            raise _invalid(
                f"Part {part_id} sets request.{key}, which each call supplies; remove it.",
                part=part_id,
                field=f"request.{key}",
            )
    # A search part reads one namespace: its request's `namespace`, else the composite's.
    if kind == "search" and (
        "namespaces" in request or request.get("namespace_scope") not in (None, "this")
    ):
        key = "namespaces" if "namespaces" in request else "namespace_scope"
        raise _invalid(
            f"Part {part_id} reads more than one namespace; a search part reads one, so "
            f"remove request.{key}.",
            part=part_id,
            field=f"request.{key}",
        )
    # A fetch part's items are read in its namespace: an item never names its own.
    items = request.get("items") if kind == "fetch" else None
    for i, item in enumerate(items if isinstance(items, list) else ()):
        if isinstance(item, Mapping) and "namespace" in item:
            raise _invalid(
                f"Part {part_id} sets request.items.{i}.namespace; a fetch part's items are "
                "read in its request's namespace, so set request.namespace instead.",
                part=part_id,
                field=f"request.items.{i}.namespace",
            )
    if kind != "live":
        return
    for key in sorted(request):
        if key not in LIVE_PART_FIELDS:
            # A caller's key: the sentence holds it escaped, and `field` only one it can show.
            raise _invalid(
                f"Part {part_id} sets {quoted_name(f'request.{key}')}; a live part takes only "
                f"{', '.join(sorted(LIVE_PART_FIELDS))}.",
                part=part_id,
                field=f"request.{key}" if shown_name(key) else "request",
            )
    op = request.get("op")
    names = op.split("/") if isinstance(op, str) else []
    if len(names) != 3 or not all(names):
        raise _invalid(
            f"Part {part_id} names no operation; a live part's request.op is "
            "<namespace>/<live source>/<operation>.",
            part=part_id,
            field="request.op",
        )
    if names[1] == COMPOSITE_SEGMENT:
        raise _refused("composite_nested", "nested_composite", part=part_id)


def _check_binding(
    part_id: str,
    i: int,
    b: Binding,
    *,
    params: Mapping[str, Param],
    kinds: Mapping[str, PartKind],
    earlier: set[str],
    request: Mapping[str, Any],
    paths: set[str],
) -> None:
    if bool(b.param) == bool(b.part):
        raise _invalid(
            f"Part {part_id}, bindings[{i}], names both or neither of param and part.",
            part=part_id,
            field=f"bindings.{i}",
        )
    if b.param and b.param not in params:
        raise _refused(
            "composite_undeclared_parameter",
            "undeclared_parameter",
            part=part_id,
            binding=i,
            param=b.param,
        )
    if b.part and b.part not in kinds:
        raise _refused(
            "composite_unknown_part", "unknown_part", part=part_id, binding=i, names=b.part
        )
    if b.part and b.part not in earlier:
        raise _refused(
            "composite_forward_reference",
            "forward_reference",
            part=part_id,
            binding=i,
            names=b.part,
        )
    if b.part:
        rows = kinds[b.part] in ("query", "live")
        if (b.select == "addresses") == rows:
            what = "rows, so select a column:<name>" if rows else "items, so select addresses"
            raise _invalid(
                f"Part {part_id}, bindings[{i}], reads part {b.part}, which answers {what}.",
                part=part_id,
                field=f"bindings.{i}.select",
            )
    names = segments(b.path)
    if names.count(_LIST) > 1 or names[0] in RESERVED_FIELDS:
        raise _invalid(
            f"Part {part_id}, bindings[{i}], binds {b.path}; a path maps at most one list "
            "and never sets a field each call supplies.",
            part=part_id,
            field=f"bindings.{i}.path",
        )
    if kinds[part_id] == "live" and names[0] not in LIVE_PART_FIELDS:
        raise _invalid(
            f"Part {part_id}, bindings[{i}], binds {b.path}; a live part takes only "
            f"{', '.join(sorted(LIVE_PART_FIELDS))}.",
            part=part_id,
            field=f"bindings.{i}.path",
        )
    if kinds[part_id] != "live" and not SCOPE_FIELDS.isdisjoint(names):
        raise _invalid(
            f"Part {part_id}, bindings[{i}], binds {b.path}; the namespace a part reads is "
            "set in its request, so the person who approves it sees it.",
            part=part_id,
            field=f"bindings.{i}.path",
        )
    if b.path in paths or _sets(request, b.path):
        raise _invalid(
            f"Part {part_id}, bindings[{i}], binds {b.path}, which another binding or the "
            "request already sets.",
            part=part_id,
            field=f"bindings.{i}.path",
        )
    paths.add(b.path)


def parse(raw: Mapping[str, Any], *, max_parts: int) -> Declaration:
    """The declaration `raw` (`CompositeSetInput.model_dump()`, or a stored one) holds, in
    the order of its parameters and parts as sent; 422 on the first refusal, in this order:
    more parts than `max_parts` (`too_many_parts`); a part id or a parameter name twice
    (`invalid_part`); per part, a request key each call supplies (`RESERVED_FIELDS`), a
    search over more than one namespace (`namespaces`, or a `namespace_scope` other than
    `this`), a fetch item's own `namespace`, a live part's key outside
    `LIVE_PART_FIELDS` or an op not of three segments (`invalid_part`), or one that names
    a composite read (`nested_composite`); per binding, an undeclared parameter
    (`undeclared_parameter`), an undeclared part (`unknown_part`), this part or a later
    one (`forward_reference`), `addresses` from a part that answers rows or a column from
    one that answers items, a path that maps two lists, starts at a reserved field or at
    a live part's field outside `LIVE_PART_FIELDS`, or names one of another part's
    `SCOPE_FIELDS` at any depth, or a path bound twice or the request sets
    (`invalid_part`)."""
    parts_raw: Sequence[Mapping[str, Any]] = raw.get("parts") or ()
    if len(parts_raw) > max_parts:
        bound = {"limit": max_parts, "sent": len(parts_raw)}
        raise ValidationError(
            mark_notes.refusal_text("composite_too_many_parts", **bound),
            reason="too_many_parts",
            setting="knowledge_composite_max_parts",
            **bound,
        )
    params = _params(raw.get("params") or ())
    kinds: dict[str, PartKind] = {}
    for p in parts_raw:
        part_id = str(p["id"])
        if part_id in kinds:
            raise _invalid(
                f"Part {part_id} is declared twice; give each part an id of its own.",
                part=part_id,
                field="id",
            )
        kinds[part_id] = p["kind"]
    by_name = {p.name: p for p in params}
    earlier: set[str] = set()
    parts: list[Part] = []
    for p in parts_raw:
        part_id, kind = str(p["id"]), kinds[str(p["id"])]
        request = dict(p.get("request") or {})
        _check_request(part_id, kind, request)
        bindings = tuple(
            Binding(
                path=str(b["path"]),
                param=str(b.get("param") or ""),
                part=str(b.get("part") or ""),
                select=str(b.get("select") or ""),
            )
            for b in p.get("bindings") or ()
        )
        paths: set[str] = set()
        for i, b in enumerate(bindings):
            _check_binding(
                part_id,
                i,
                b,
                params=by_name,
                kinds=kinds,
                earlier=earlier,
                request=request,
                paths=paths,
            )
        parts.append(Part(id=part_id, kind=kind, request=request, bindings=bindings))
        earlier.add(part_id)
    return Declaration(
        name=str(raw.get("name") or ""),
        description=str(raw.get("description") or ""),
        params=params,
        parts=tuple(parts),
    )


def canonical_declaration(decl: Declaration) -> dict[str, Any]:
    """The declaration as stored and hashed: its parameters and parts in order, each field
    present, an unset binding field as ''."""
    return {
        "params": [
            {
                "name": p.name,
                "type": p.type,
                "required": p.required,
                "default": p.default,
                "description": p.description,
            }
            for p in decl.params
        ],
        "parts": [
            {
                "id": part.id,
                "kind": part.kind,
                "request": dict(part.request),
                "bindings": [
                    {"path": b.path, "param": b.param, "part": b.part, "select": b.select}
                    for b in part.bindings
                ],
            }
            for part in decl.parts
        ],
    }


def declaration_json(decl: Declaration) -> str:
    """`canonical_declaration` as the text the table stores."""
    return json.dumps(
        canonical_declaration(decl), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def digest(decl: Declaration) -> str:
    """The version's name: the hash of its description and canonical declaration."""
    return sha256_value(
        {"description": decl.description, "declaration": canonical_declaration(decl)}
    )


def from_json(name: str, description: str, raw: str) -> Declaration | None:
    """A stored declaration; None when it does not parse, which the caller treats as
    absent."""
    try:
        body = json.loads(raw)
        return parse(
            {"name": name, "description": description, **body}, max_parts=COMPOSITE_PARTS_CEILING
        )
    except (ValidationError, ValueError, KeyError, TypeError, AttributeError):
        return None


def waves(decl: Declaration) -> list[list[str]]:
    """The part ids by dependency depth: 0 for a part bound to no part, else one more than
    the deepest part it reads; in declaration order inside a wave. `parse` refused every
    forward reference, so each part's sources come before it."""
    depth: dict[str, int] = {}
    for part in decl.parts:
        sources = [depth[b.part] for b in part.bindings if b.part]
        depth[part.id] = 1 + max(sources) if sources else 0
    out: list[list[str]] = [[] for _ in range(max(depth.values(), default=-1) + 1)]
    for part in decl.parts:
        out[depth[part.id]].append(part.id)
    return out


def _typed(kind: ParamType, name: str = "x") -> Any:
    return {
        "string": name,
        "integer": 1,
        "number": 1.5,
        "boolean": True,
        "strings": [name],
    }[kind]


def _placed(value: Any, names: Sequence[str]) -> Any:
    """`value` written at `names` below an empty object: a `[]` mark maps a list into
    objects, one per value."""
    if not names:
        return value
    head, rest = names[0], names[1:]
    if rest[:1] == [_LIST]:
        values = value if isinstance(value, list) else [value]
        return {head: [_placed(v, rest[1:]) for v in values]}
    return {head: _placed(value, rest)}


def _merged(into: dict[str, Any], add: Mapping[str, Any]) -> None:
    for key, value in add.items():
        held = into.get(key)
        if isinstance(held, dict) and isinstance(value, Mapping):
            _merged(held, value)
        elif isinstance(held, list) and isinstance(value, list) and len(held) == len(value):
            into[key] = [
                {**h, **v} if isinstance(h, dict) and isinstance(v, dict) else v
                for h, v in zip(held, value, strict=True)
            ]
        else:
            into[key] = copy.deepcopy(value)


def placeholder_request(decl: Declaration, part: Part) -> dict[str, Any]:
    """The part's request with every binding filled as a declaration check reads it: a
    parameter's default, else a typed placeholder; `addresses` as [PLACEHOLDER_ADDRESS]
    and a column as ["x"]. A `[]` segment maps the list into objects: `items[].source_uri`
    from [a, b] gives `items: [{"source_uri": a}, {"source_uri": b}]`."""
    params = {p.name: p for p in decl.params}
    out = copy.deepcopy(dict(part.request))
    for b in part.bindings:
        if b.param:
            p = params[b.param]
            value = p.default if p.default is not None else _typed(p.type)
        else:
            value = [PLACEHOLDER_ADDRESS] if b.select == "addresses" else ["x"]
        _merged(out, _placed(value, segments(b.path)))
    return out


def op_payload(
    kind: PartKind, org: str, namespace: str, part_id: str, request: Mapping[str, Any]
) -> dict[str, Any]:
    """The op input a part sends: a fetch or a query its request in `namespace`; a search
    the same, reading `namespace` alone whatever the op's default scope; a live part one
    call of `live.query`."""
    if kind == "live":
        return {"org": org, "calls": [{"id": part_id, **request}]}
    payload = {**request, "org": org, "namespace": namespace}
    if kind == "search":
        payload["namespace_scope"] = "this"
    return payload


def part_namespace(kind: PartKind, request: Mapping[str, Any], default: str) -> str:
    """The namespace a part reads: a live part's op's first segment; else the request's
    `namespace`, or the composite's."""
    if kind == "live":
        return str(request.get("op") or "").split("/", 1)[0] or default
    return str(request.get("namespace") or default)


def request_loc(kind: PartKind, loc: Sequence[str | int]) -> list[str | int]:
    """`loc`, a place in the op input a part sends (`op_payload`), from the part's request:
    a live part's request is the input's `calls[0]`."""
    at = list(loc)
    return at[2:] if kind == "live" and at[:2] == ["calls", 0] else at


def column_bound(part: Part, loc: Sequence[str | int]) -> bool:
    """Whether a validation error at `loc` of the op input lies under a path a column
    binding fills: the value exists only at run, where the op checks it."""
    at = request_loc(part.kind, loc)
    for b in part.bindings:
        if not b.select.startswith("column:"):
            continue
        names = segments(b.path)
        if len(at) >= len(names) and all(
            isinstance(got, int) if want == _LIST else got == want
            for want, got in zip(names, at, strict=False)
        ):
            return True
    return False


def card_texts(decl: Declaration) -> list[tuple[str, str, int]]:
    """(field, text, bound) of each admin-written text the card shows every reader: the
    description, each parameter's description at `params.<i>.description`, and its
    default's string at `params.<i>.default`, or each at `params.<i>.default.<j>`."""
    texts = [("description", decl.description, DESCRIPTION_MAX)]
    for i, p in enumerate(decl.params):
        at = f"params.{i}"
        if p.description:
            texts.append((f"{at}.description", p.description, PARAM_DESCRIPTION_MAX))
        if isinstance(p.default, str):
            texts.append((f"{at}.default", p.default, STRING_PARAM_MAX))
        elif isinstance(p.default, list):
            texts += [(f"{at}.default.{j}", v, STRING_PARAM_MAX) for j, v in enumerate(p.default)]
    return texts


def without_texts(decl: Declaration, fields: Collection[str]) -> Declaration:
    """`decl` without the texts at `fields`, as `card_texts` names them: a description
    as '', and a default that holds one as none."""

    def held(at: str) -> bool:
        return any(f == at or f.startswith(f"{at}.") for f in fields)

    params = tuple(
        replace(
            p,
            description="" if f"params.{i}.description" in fields else p.description,
            default=None if held(f"params.{i}.default") else p.default,
        )
        for i, p in enumerate(decl.params)
    )
    description = "" if "description" in fields else decl.description
    return replace(decl, description=description, params=params)


def example_params(decl: Declaration) -> dict[str, Any]:
    """Each parameter's default, else a typed example: `<name>` for a string, 1, 1.5,
    true, or [`<name>`]."""
    return {
        p.name: p.default if p.default is not None else _typed(p.type, f"<{p.name}>")
        for p in decl.params
    }


_SCHEMA_TYPES: Final[Mapping[ParamType, dict[str, Any]]] = MappingProxyType(
    {
        "string": {"type": "string", "maxLength": STRING_PARAM_MAX},
        "integer": {"type": "integer"},
        "number": {"type": "number"},
        "boolean": {"type": "boolean"},
        "strings": {
            "type": "array",
            "items": {"type": "string", "maxLength": STRING_PARAM_MAX},
            "maxItems": STRINGS_PARAM_MAX,
        },
    }
)


def params_schema(decl: Declaration) -> dict[str, Any]:
    """The JSON Schema of a call's `params`: each parameter's type, default and
    description, the required ones, and no other key."""
    properties: dict[str, Any] = {}
    for p in decl.params:
        prop = dict(_SCHEMA_TYPES[p.type])
        if p.description:
            prop["description"] = p.description
        if p.default is not None:
            prop["default"] = p.default
        properties[p.name] = prop
    return {
        "type": "object",
        "properties": properties,
        "required": [p.name for p in decl.params if p.required],
        "additionalProperties": False,
    }


def default_fits(kind: ParamType, value: Any) -> bool:
    """Whether `value` is a value of a parameter of type `kind`."""
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if kind == "boolean":
        return isinstance(value, bool)
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


# ---- running a call


# not a setting: the characters of a refused parameter's value a refusal repeats
_SHOWN_CHARS: Final = 200
# A parameter type in words, for a refusal's sentence.
_TYPE_WORDS: Final[Mapping[ParamType, str]] = MappingProxyType(
    {
        "string": f"a string of at most {STRING_PARAM_MAX} characters",
        "integer": "an integer",
        "number": "a number",
        "boolean": "true or false",
        "strings": f"a list of at most {STRINGS_PARAM_MAX} strings",
    }
)
# The kinds of part that answer rows, which a later part selects a column of.
ROW_KINDS: Final = frozenset({"query", "live"})
# A fetch's linked items a later part reads: those that still answer.
_ADDRESS_STATES: Final = frozenset({"live", "revised"})
# The part statuses that answered, in full or in part; a part that reads from another
# runs only when each one it reads from answered.
ANSWERED: Final = frozenset({"ok", "partial"})


def _shown(value: Any) -> Any:
    return value[:_SHOWN_CHARS] if isinstance(value, str) else value


def _param_refusal(
    decl: Declaration, param: str, schema: Mapping[str, Any] | None, value: Any
) -> ValidationError:
    """`param_invalid` as a live operation's call answers it: the parameter, its schema
    (None for a name the composite does not declare), the value sent and a sentence."""
    if schema is None:
        takes = ", ".join(p.name for p in decl.params) or "no parameters"
        text = f"{param[:64]} is not a parameter of this composite read; it takes {takes}."
    else:
        type_ = next(p.type for p in decl.params if p.name == param)
        if value is None:
            text = f"Parameter {param} is required; it takes {_TYPE_WORDS[type_]}."
        else:
            text = f"Parameter {param} takes {_TYPE_WORDS[type_]}; the value sent does not fit."
        if type_ in ("integer", "number", "boolean") and isinstance(value, str):
            text += JSON_VALUE_HINT
    return ValidationError(
        text, reason="param_invalid", param=param, schema=schema, value=_shown(value)
    )


def _fits(p: Param, value: Any) -> bool:
    if not default_fits(p.type, value):
        return False
    if p.type == "string":
        return len(value) <= STRING_PARAM_MAX
    if p.type == "strings":
        return len(value) <= STRINGS_PARAM_MAX and all(len(v) <= STRING_PARAM_MAX for v in value)
    return True


def bind_params(decl: Declaration, given: Mapping[str, Any]) -> dict[str, Any]:
    """The call's parameters bound to the declaration's: each one sent, then each default
    of one left out; an optional one with no default is left out. Raises ValidationError
    `param_invalid` with `param`, `schema` and `value`, as a live operation's call is
    refused: an undeclared name (schema None, the value sent), a required one left out
    (its schema, value None) or a value not of its type and bounds (its schema, the value
    sent). A string value is repeated to its first 200 characters."""
    declared = {p.name: p for p in decl.params}
    if unknown := sorted(set(given) - set(declared)):
        raise _param_refusal(decl, unknown[0], None, given[unknown[0]])
    schemas = params_schema(decl)["properties"]
    bound: dict[str, Any] = {}
    for p in decl.params:
        if p.name in given and given[p.name] is not None:
            if not _fits(p, given[p.name]):
                raise _param_refusal(decl, p.name, schemas[p.name], given[p.name])
            bound[p.name] = given[p.name]
        elif p.required:
            raise _param_refusal(decl, p.name, schemas[p.name], None)
        elif p.default is not None:
            bound[p.name] = p.default
    return bound


def unrun_reason(inputs: Sequence[tuple[str, str | None]]) -> str | None:
    """Why a part does not run, from the (status, reason) of each part it reads from:
    `input_unavailable` when one did not answer; `input_empty` when one was itself left
    out for finding nothing (`input_empty`) and every other answered, so a chain that
    found nothing narrows the call to its end; None when each one answered."""
    if all(status in ANSWERED for status, _ in inputs):
        return None
    if all(status in ANSWERED or reason == "input_empty" for status, reason in inputs):
        return "input_empty"
    return "input_unavailable"


def part_sources(part: Part) -> list[str]:
    """The ids of the earlier parts `part` reads from, each once, in binding order."""
    return list(dict.fromkeys(b.part for b in part.bindings if b.part))


def selects_of(decl: Declaration, part_id: str) -> list[str]:
    """What the later parts select from part `part_id`, each once."""
    return list(
        dict.fromkeys(b.select for p in decl.parts for b in p.bindings if b.part == part_id)
    )


def _resolved(schema: Mapping[str, Any], defs: Mapping[str, Any]) -> Mapping[str, Any]:
    """`schema` with a `$ref` resolved and, for an optional field, its first branch that
    is not null."""
    while "$ref" in schema:
        schema = defs[str(schema["$ref"]).rsplit("/", 1)[-1]]
    branch = next((b for b in schema.get("anyOf") or () if b.get("type") != "null"), None)
    return schema if branch is None else _resolved(branch, defs)


def list_bounds(input_schema: Mapping[str, Any], part: Part) -> dict[str, int]:
    """The most items the op input takes in each list a binding of `part` fills, by the
    binding's path, from the input model's JSON schema (`maxItems`): the list a `[]`
    segment maps, else the field the path names. A live part's parameters belong to its
    operation, which bounds them, so it has none."""
    if part.kind == "live":
        return {}
    defs = input_schema.get("$defs") or {}
    out: dict[str, int] = {}
    for b in part.bindings:
        names = segments(b.path)
        at: Mapping[str, Any] = input_schema
        for name in names[: names.index(_LIST)] if _LIST in names else names:
            found = (_resolved(at, defs).get("properties") or {}).get(name)
            if found is None:
                break
            at = found
        else:
            if (most := _resolved(at, defs).get("maxItems")) is not None:
                out[b.path] = int(most)
    return out


def bind(
    part: Part,
    args: Mapping[str, Any],
    outputs: Mapping[str, Mapping[str, Sequence[Any] | None]],
    bounds: Mapping[str, int],
) -> tuple[dict[str, Any], list[Applied]]:
    """`part`'s request with each binding's value written at its path, a `[]` segment
    mapping the list into objects as `placeholder_request` does: a parameter's bound value
    (one left out binds nothing), or what an earlier part answered (`outputs[part][select]`).
    A list longer than its path's bound (`list_bounds`) is cut to it, noted as an
    `Applied` entry at `<part>.<path>`."""
    out = copy.deepcopy(dict(part.request))
    applied: list[Applied] = []
    for b in part.bindings:
        if b.param and b.param not in args:
            continue
        value = args[b.param] if b.param else list(outputs[b.part][b.select] or ())
        most = bounds.get(b.path)
        if most is not None and isinstance(value, list) and len(value) > most:
            applied.append(Applied(field=f"{part.id}.{b.path}", requested=len(value), served=most))
            value = value[:most]
        _merged(out, _placed(value, segments(b.path)))
    return out, applied


def _key(value: Any) -> Any:
    """`value` as a set key: a list or an object by its canonical JSON."""
    if isinstance(value, list | dict):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return value


def _distinct(values: Sequence[Any]) -> list[Any]:
    seen: set[Any] = set()
    out: list[Any] = []
    for v in values:
        if v is not None and (k := _key(v)) not in seen:
            seen.add(k)
            out.append(v)
    return out


def _column_name(column: Any) -> Any:
    """A column's name: a `{name, type}` object's, a `[name, type]` pair's, or the text."""
    if isinstance(column, Mapping):
        return column.get("name")
    if isinstance(column, list | tuple):
        return column[0] if column else None
    return column


def _column(name: str, result: Mapping[str, Any]) -> list[Any] | None:
    """The values of column `name` in a part's rows, in row order: an object row's by
    name, an array row's by its place among the columns not lifted into `constants`, a
    lifted one's once. None when the answer has no such column or holds its rows as text."""
    names = [_column_name(c) for c in result.get("columns") or ()]
    rows = result.get("rows")
    if name not in names or not isinstance(rows, list):
        return None
    constants = result.get("constants") or {}
    if name in constants:
        return [constants[name]] if rows else []
    at = [n for n in names if n not in constants].index(name)
    return [
        row.get(name) if isinstance(row, Mapping) else row[at] if len(row) > at else None
        for row in rows
    ]


def selected(kind: PartKind, select: str, result: Mapping[str, Any]) -> list[Any] | None:
    """What a later part reads of a part's result, each value once in the result's order,
    nulls dropped. `addresses`: a search's document hits' `source_uri`, in rank order (a
    memory hit has none); the addresses of a fetch's linked items that still answer
    (`linked_nodes`). `column:<name>`: that column's values in a query's or a live call's
    rows; None when the result has no such column."""
    if select != "addresses":
        found = _column(select.removeprefix("column:"), result)
        return None if found is None else _distinct(found)
    if kind == "search":
        section = result.get("knowledge")
        hits = section.get("results") if isinstance(section, Mapping) else None
        return _distinct([h.get("source_uri") for h in hits or () if isinstance(h, Mapping)])
    return _distinct([n.get("address") for n in linked_nodes(result)])


def linked_nodes(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The nodes of a fetch's graph that its links reached (past hop 0, the items it read)
    and that still answer (`live` or `revised`), in the graph's order: the items a later
    part reads of it (`selected`)."""
    graph = result.get("graph")
    nodes = graph.get("nodes") if isinstance(graph, Mapping) else None
    return [
        n
        for n in nodes or ()
        if isinstance(n, dict) and (n.get("hop") or 0) >= 1 and n.get("state") in _ADDRESS_STATES
    ]


def result_count(kind: PartKind, result: Mapping[str, Any]) -> int:
    """The items a part's result holds: a search's hits in every section, a fetch's found
    documents, a query's rows, a live call's rows."""
    if kind == "search":
        return sum(
            len(s["results"])
            for s in result.values()
            if isinstance(s, Mapping) and isinstance(s.get("results"), list)
        )
    if kind == "fetch":
        items = result.get("items")
        if isinstance(items, list):
            return sum(1 for i in items if isinstance(i, Mapping) and i.get("found"))
        return 1 if result.get("found") else 0
    if kind == "query":
        rows = result.get("rows")
        return len(rows) if isinstance(rows, list) else 0
    return int(result.get("row_count") or 0)


def completeness(
    kind: PartKind, result: Mapping[str, Any], coverage: Mapping[str, Any] | None
) -> tuple[Literal["ok", "partial"], str | None]:
    """A search, fetch or query part's status and reason from its result: `partial` for
    a search whose coverage is not complete, with the reason of its first leg not
    searched; a fetch whose graph was cut, at the node cap (`hits`) or the reply budget
    (`bytes`); a query that may not cover its sources (`sources_unread`) or that more rows
    matched than its limit (`hits`); else `ok`."""
    if kind == "search" and coverage is not None and coverage.get("complete") is False:
        legs = [leg for leg in coverage.get("legs") or () if isinstance(leg, Mapping)]
        unsearched = (
            leg
            for leg in legs
            if leg.get("state") != "searched"
            and not (leg.get("state") == "skipped" and leg.get("reason") in NARROWING_REASONS)
        )
        return "partial", next((leg.get("reason") for leg in unsearched), None)
    if kind == "fetch" and isinstance(graph := result.get("graph"), Mapping):
        cut = graph.get("cut")
        if isinstance(cut, Mapping):
            return "partial", "hits" if cut.get("reason") == "nodes" else "bytes"
        if graph.get("truncated"):
            return "partial", "hits"
    if kind == "query":
        if result.get("complete") is False:
            return "partial", "sources_unread"
        if result.get("truncated"):
            return "partial", "hits"
    return "ok", None


def part_reason(code: str) -> str:
    """A part's reason from an error code, in the lower-case words of a call's reasons:
    VALIDATION_FAILED is `invalid_request`, any other code lower-cased
    (`internal_error`, `rate_limited`, `auth_insufficient`)."""
    return "invalid_request" if code == "VALIDATION_FAILED" else code.lower()


def call_status(parts: Sequence[tuple[str, str | None]]) -> Literal["ok", "partial", "unavailable"]:
    """A composite call's status from its parts' (status, reason): `ok` when every part
    the call asked for answered whole, `unavailable` when none of them answered, else
    `partial`. A part skipped because the one it reads from found nothing narrows the call
    and is not asked for."""
    asked = [s for s, r in parts if not (s == "skipped" and r in NARROWING_REASONS)]
    if all(s == "ok" for s in asked):
        return "ok"
    if not any(s in ANSWERED for s in asked):
        return "unavailable"
    return "partial"


def part_receipt(
    op: str, part_id: str, request: Mapping[str, Any], result: Mapping[str, Any]
) -> str:
    """What identifies a part's answer: the hash of its op, its id, its bound request and
    its whole result."""
    return sha256_value({"op": op, "part": part_id, "request": request, "result": result})


def call_receipt(
    namespace: str,
    name: str,
    digest_: str,
    params: Mapping[str, Any],
    part_receipts: Sequence[str | None],
) -> str:
    """What identifies a composite call's answer: the hash of the composite, the approved
    digest that ran, the bound parameters and each part's receipt in order (null for a
    part that answered nothing)."""
    return sha256_value(
        {
            "composite": f"{namespace}/{name}",
            "digest": digest_,
            "params": params,
            "parts": list(part_receipts),
        }
    )
