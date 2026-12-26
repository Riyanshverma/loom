"""The cursor of `entity.history`: where each of its lists continues, and a digest of the
request's filters. Pure: no I/O.

The cursor is `{"v": 1, "lists": {<list>: <position>}, "f": <SHA-256 of the filters>}`
in the envelope `server.core.cursor_envelope`. It names each list that has more, so a
call that answers two lists continues both, and a call with `only` pages one list
without moving another. A position is a JSON array:

| List | Position |
| --- | --- |
| `decisions`, by `entity` | `[decided_at in epoch milliseconds, decision_id]` |
| `decisions`, namespace-wide | `[name, decision_id]` |
| `automatic_joins` | `[end, confidence, mention]`; `end` is the window, `''` for none |
| `upgrade_separated` | `[name, decision_id]` |

The check accepts either `decisions` shape whatever the request asks, so a cursor made
with `entity` and sent without it reaches the digest and is refused as made for other
filters; the conversion then takes the shape of the request's mode.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from server.core.cursor_envelope import pack, unpack
from server.core.datetimes import as_aware_utc
from server.core.errors import CursorInvalidError

# not a setting: it bounds what is decoded; four 512-character names fit
MAX_CURSOR_CHARS: Final = 16384
LISTS: Final = ("decisions", "automatic_joins", "upgrade_separated")
_RESTART = "Start again without a cursor."

# A list's position as Python reads it: by entity, decisions continue after (epoch
# milliseconds, id); joins after (end, confidence, mention); every other list after
# (name, id).
Position = tuple[Any, ...]


def _uuid(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _shaped(name: str, value: object) -> bool:
    """Whether `value` is a position of the list `name`, in any of its shapes."""
    if not isinstance(value, list):
        return False
    if name == "automatic_joins":
        return (
            len(value) == 3
            and isinstance(value[0], str)
            and _number(value[1])
            and isinstance(value[2], str)
        )
    if len(value) != 2 or not _uuid(value[1]):
        return False
    first = value[0]
    return isinstance(first, str) or (name == "decisions" and _whole(first))


def _lists(value: object) -> bool:
    return (
        isinstance(value, dict)
        and bool(value)
        and all(name in LISTS and _shaped(name, pos) for name, pos in value.items())
    )


def decided_ms(at: datetime) -> int:
    """A decision's time in epoch milliseconds, as a `decisions` cursor position by
    entity stores it."""
    return round(as_aware_utc(at).timestamp() * 1000)


def encode(positions: Mapping[str, Position], digest: str) -> str | None:
    """The cursor that continues each list of `positions`; None when none has more."""
    if not positions:
        return None
    return pack({"lists": {name: list(pos) for name, pos in positions.items()}}, digest)


def decode(cursor: str, digest: str, *, by_entity: bool) -> dict[str, Position]:
    """The position of each list `cursor` continues, for a request whose filters digest
    to `digest`, refused as `cursor_envelope.unpack` refuses. A `decisions` position of
    the other mode's shape, which only a forged digest brings here, is refused too."""
    fields = unpack(
        cursor,
        {"lists": _lists},
        digest,
        MAX_CURSOR_CHARS,
        position="a position in decisions, automatic_joins or upgrade_separated",
    )
    lists: dict[str, list[Any]] = fields["lists"]
    decisions = lists.get("decisions")
    if decisions is not None and isinstance(decisions[0], str) == by_entity:
        raise CursorInvalidError(f"{_RESTART} The cursor's decisions position is of another list.")
    out: dict[str, Position] = {name: tuple(pos) for name, pos in lists.items()}
    if "automatic_joins" in out:
        end, confidence, mention = out["automatic_joins"]
        out["automatic_joins"] = (end, float(confidence), mention)
    return out


__all__ = ["LISTS", "MAX_CURSOR_CHARS", "Position", "decided_ms", "decode", "encode"]
