"""How deep a JSON value nests, a copy of one cut at a level, and whether its keys, read as
paths, give one path two values.

An array or an object is one level, what it holds is one level deeper, and a scalar is
level 0. Each dot in an object's key is one more level for what the key holds: the JSON
column holds a dotted key as a path, one object per part. Each walk keeps its own stack, so
it reads a value of any depth without recursion. `nests_past` and `cut_copy` descend a
`dict`, a `list` and a wire model (its instance dict): nothing else holds a parsed value.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

# The most arrays and objects an argument, or a restored value, nests inside one another.
# not a setting: the cut level of an answer and the restore check are derived from it
MAX_NESTING = 100
# The arrays an answer is dumped inside: the levels its route's encode adds to it, and
# the frame of an MCP batch.
ANSWER_WRAP = 16
# The level an answer the encoder cannot write is cut at, the answer object being level
# 1: what a cut keeps of a value nests deeper than a write accepts.
ANSWER_CUT = MAX_NESTING + ANSWER_WRAP

# Tested first, so a string or a number is passed over in one check.
_SCALARS = (str, int, float, type(None))
_CONTAINERS = (dict, list, BaseModel)


def _nests(value: Any) -> bool:
    return not isinstance(value, _SCALARS) and isinstance(value, _CONTAINERS)


def _slots(node: Any) -> Any:
    """The `dict` or `list` that holds a container's members."""
    return node.__dict__ if isinstance(node, BaseModel) else node


def nests_past(value: Any, limit: int) -> bool:
    """Whether `value` nests arrays and objects more than `limit` deep, each dot in an
    object's key counted as a level."""
    if not _nests(value):
        return False
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, level = stack.pop()
        if level > limit:
            return True
        slots = _slots(node)
        if isinstance(slots, list):
            stack.extend((member, level + 1) for member in slots if _nests(member))
            continue
        for key, member in slots.items():
            # The object that holds the member once the key is read as a path.
            holder = level + key.count(".") if isinstance(key, str) else level
            if _nests(member):
                stack.append((member, holder + 1))
            elif holder > limit:
                return True
    return False


def repeats_a_path(value: dict[str, Any]) -> bool:
    """Whether an object in `value` gives one path two values, or a value and members, each
    key read as the path its dots spell: `{"a.b": 1, "a": {"b": 2}}`, `{"a": 1, "a.b": 2}`.
    The JSON column refuses the first, and with it the whole insert, and the text it
    renders of the second loses the value. A null member and an empty object take no path
    there, an array is a value, and each object in an array has paths of its own. An object
    that holds only such members still counts as members: kept out, it is served whole."""
    at_one_path: list[list[dict[str, Any]]] = [[value]]
    while at_one_path:
        named: dict[str, list[Any]] = {}
        for node in at_one_path.pop():
            for key, member in node.items():
                if member is None or member == {}:
                    continue
                part, dot, rest = key.partition(".")
                named.setdefault(part, []).append({rest: member} if dot else member)
        for members in named.values():
            if all(isinstance(member, dict) for member in members):
                at_one_path.append(members)
                continue
            if len(members) > 1:
                return True
            arrays = [members[0]] if isinstance(members[0], list) else []
            while arrays:
                for item in arrays.pop():
                    if isinstance(item, dict):
                        at_one_path.append([item])
                    elif isinstance(item, list):
                        arrays.append(item)
    return False


def _shallow(node: Any) -> Any:
    if isinstance(node, BaseModel):
        return node.model_copy()  # keeps `model_fields_set` and the private attributes
    return list(node) if isinstance(node, list) else dict(node)


def cut_copy(value: Any, limit: int) -> tuple[Any, int]:
    """A copy of `value` in which every array and object below level `limit` is None, and
    how many became None. Each container the copy keeps is its own, so `value` and what it
    holds are not changed."""
    if not _nests(value):
        return value, 0
    root = _shallow(value)
    cut = 0
    stack: list[tuple[Any, int]] = [(root, 1)]
    while stack:
        node, level = stack.pop()
        slots = _slots(node)
        members = enumerate(slots) if isinstance(slots, list) else slots.items()
        for at, member in list(members):
            if not _nests(member):
                continue
            if level >= limit:
                slots[at] = None
                cut += 1
            else:
                slots[at] = kept = _shallow(member)
                stack.append((kept, level + 1))
    return root, cut
