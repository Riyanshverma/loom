"""The names a call of an operation may carry, at the top level and inside the objects its
fields read.

These readers need the same answer: the transports name a key the op's model has no field
for (`server.transport.arg_check`), `skill.check` reports an example call that passes one
(`server.identity.app.skills`), the ledger keeps a call's arguments under the names its
op declares (`server.observability.event_args`), and `knowledge.composite.set` refuses a
part's request that holds such a key at any depth (`unread_paths`,
`server.knowledge.app.composites`). The definition lives here, below them, because an
`app` module may not import the transport.
`PerItemInput` is the field every content read but a rendered block takes
(`server.operations.content.CENSUS`).
"""

from __future__ import annotations

import inspect
from collections.abc import Iterator, Mapping
from datetime import date, time, timedelta
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from types import UnionType
from typing import Annotated, Any, Final, Literal, Union, get_args, get_origin
from uuid import UUID

from pydantic import BaseModel, Field, GetJsonSchemaHandler, RootModel
from pydantic.fields import FieldInfo
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from server.core.credential_fields import alias_keys
from server.core.per_item_scope import FIELD
from server.operations.base import MCP_HIDDEN

# Keys the transports read off the raw arguments themselves (consumer,
# traffic class, explain for the MCP lean shape, and the idempotency key MCP
# pops before validation). Never "ignored".
TRANSPORT_KEYS: frozenset[str] = frozenset(
    {"consumer", "traffic_class", "explain", "_idempotency_key", "idempotency_key"}
)
# The identity tuple (and the run a call joins). The SDKs and the dashboard client
# send it on every call whatever the op takes, so naming them on each answer
# would be noise, not a lost write.
IDENTITY_KEYS: frozenset[str] = frozenset(
    {"org", "namespace", "agent", "user_id", "session_id", "run_id"}
)
# The keys every call may carry, which `unread_keys` never names.
CARRIED_KEYS: Final = TRANSPORT_KEYS | IDENTITY_KEYS


@lru_cache(maxsize=2048)
def known_fields(
    model: type[BaseModel], *, include_forbidden: bool = False
) -> frozenset[str] | None:
    """Every key `model` reads at the top level — field names and their
    aliases — or None when the model keeps extras itself (``extra='allow'``)
    or refuses them (``extra='forbid'``, unless ``include_forbidden`` is set),
    where nothing is silently lost."""
    extra = model.model_config.get("extra")
    if extra == "allow" or (extra == "forbid" and not include_forbidden):
        return None
    names: set[str] = set()
    for name, info in model.model_fields.items():
        names.add(name)
        names.update(alias_keys(info.alias))
        names.update(alias_keys(info.validation_alias))
    return frozenset(names)


def wire_fields(model: type[BaseModel]) -> dict[str, FieldInfo]:
    """`model`'s top-level fields by the name a call sends each under: its alias, else
    its own name."""
    return {info.alias or name: info for name, info in model.model_fields.items()}


def unread_keys(model: type[BaseModel], args: Any) -> Iterator[str]:
    """The top-level keys of `args` that `model` would silently drop, in the call's order:
    those it has no field or alias for, less the keys every call may carry (`CARRIED_KEYS`).
    No keys when the model keeps or refuses extras itself (`known_fields`)."""
    if not isinstance(args, dict) or not args:
        return
    known = known_fields(model)
    if known is None:
        return
    yield from (k for k in args if isinstance(k, str) and k not in known and k not in CARRIED_KEYS)


# Types whose value never validates from a mapping: beside a model in a union, a mapping
# can only be the model's.
_SCALARS: Final = (str, bytes, int, float, Decimal, date, time, timedelta, UUID, Enum)
_SEQUENCES: Final = (list, tuple, set, frozenset)


def _unwrapped(annotation: Any) -> Any:
    while get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    return annotation


def _takes_no_mapping(annotation: Any) -> bool:
    """Whether a union member never validates from a mapping: a scalar, a literal or a
    sequence. Any other (a mapping, `Any`, a typed dict, a dataclass) may."""
    annotation = _unwrapped(annotation)
    origin = get_origin(annotation)
    if origin is Literal or origin in _SEQUENCES:
        return True
    return origin is None and inspect.isclass(annotation) and issubclass(annotation, _SCALARS)


def _held_model(annotation: Any) -> tuple[type[BaseModel], bool] | None:
    """The model a field's value holds, and whether as a list of them: `Model` or
    `list[Model]`, optional or annotated. None for another type or a root model, and for a
    union of several such shapes, or of one beside a member that may take a mapping
    (`_takes_no_mapping`): which member holds the value is validation's choice, and a
    `dict[str, Any]` it picks keeps every key."""
    annotation = _unwrapped(annotation)
    origin = get_origin(annotation)
    if origin is None:
        held = inspect.isclass(annotation) and issubclass(annotation, BaseModel)
        return (annotation, False) if held and not issubclass(annotation, RootModel) else None
    if origin is list:
        inner = _held_model(get_args(annotation)[0]) if get_args(annotation) else None
        return (inner[0], True) if inner is not None and not inner[1] else None
    if origin in (Union, UnionType):
        members = [a for a in get_args(annotation) if a is not type(None)]
        shapes = {s for a in members if (s := _held_model(a)) is not None}
        others = [a for a in members if _held_model(a) is None]
        if len(shapes) != 1 or not all(_takes_no_mapping(a) for a in others):
            return None
        return shapes.pop()
    return None


@lru_cache(maxsize=2048)
def _nested_fields(model: type[BaseModel]) -> Mapping[str, tuple[type[BaseModel], bool]]:
    """Each key `model` reads, by field name or plain alias, whose field holds a model or a
    list of them (`_held_model`)."""
    out: dict[str, tuple[type[BaseModel], bool]] = {}
    for name, info in model.model_fields.items():
        if (held := _held_model(info.annotation)) is None:
            continue
        for key in (name, info.alias, info.validation_alias):
            if isinstance(key, str):
                out[key] = held
    return out


def unread_paths(model: type[BaseModel], args: Any) -> Iterator[tuple[str | int, ...]]:
    """The place of each key of `args`, at any depth, that `model` would silently drop, in
    the call's order: a top-level key it has no field or alias for, a key every call may
    carry included (`unread_keys` leaves those out), and under each key whose field holds a
    model or a list of them (`_nested_fields`), that model's own, after the key and the
    item's index: `("where", 0, "opp")`. A model that keeps or refuses extras drops none of
    its own keys (`known_fields`), and the fields it reads are walked all the same."""
    if not isinstance(args, dict):
        return
    known = known_fields(model)
    nested = _nested_fields(model)
    for key, value in args.items():
        if not isinstance(key, str):
            continue
        if known is not None and key not in known:
            yield (key,)
            continue
        if (held := nested.get(key)) is None:
            continue
        inner, listed = held
        if not listed:
            yield from ((key, *at) for at in unread_paths(inner, value))
        elif isinstance(value, list):
            for i, item in enumerate(value):
                yield from ((key, i, *at) for at in unread_paths(inner, item))


class PerItemInput(BaseModel):
    # Per-item content (a mirrored document, a row derived from one): false serves none,
    # "own" the rows you wrote, true all your access admits; unset, your own rows on a
    # bulk read, none on a recall read, all your access admits on any other. The document
    # searches of `knowledge.search`, `search.query` and `context.pack` count what they
    # leave out in `applied`.
    include_per_item: bool | Literal["own"] | None = Field(
        default=None, json_schema_extra=MCP_HIDDEN
    )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        """The input's schema with the field after the op's own, where the SDKs list it:
        pydantic puts a base class's fields first."""
        schema = handler(core_schema)
        properties = handler.resolve_ref_schema(schema).get("properties", {})
        if FIELD in properties:
            properties[FIELD] = properties.pop(FIELD)
        return schema
