"""How a read op's reply is cut to its reply budget, and the input fields that set one
and continue a cut reply.

`ReplyChars` is the `reply_chars` field every read op takes. The transport binds the
lowest of it, the connection's `?reply_chars=` and, over MCP, `mcp_reply_max_chars`
(`server.transport.reply_budget.reply_budget`), and fits the reply to it by the op's
`ReplyShape` (`Operation.reply_shape`, or the default the transport derives).

`ReplyResume` holds the fields by which a cut reply's `cut.next` reads on from where it
stopped. Only a `cut.next` sends them, so they are hidden from MCP listings and no SDK
method takes them. A shape that resumes by `"offset"` replays the call with them: the
handler answers as before, and the transport serves the answer from the position they
name (`server.transport.reply_budget.fit_reply`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal, Self

from pydantic import BaseModel, Field, model_validator

from server.core.read_envelope import NextCall, value_at
from server.operations.base import MCP_HIDDEN

# The most `reply_chars` a request may send: `mcp_reply_max_chars`'s maximum, so every
# build accepts the same requests.
# not a setting: a wire bound the request schema and the SDKs publish
REPLY_CHARS_WIRE_MAX: Final = 1_000_000
# not a setting: the wire bound of a continuation's position
REPLY_OFFSET_MAX: Final = 2**31 - 1

# items: lists dropped from the end, at most one item clipped. rows: trailing rows dropped,
# with no continuation. ranges: a text field cut. self: the handler fits itself, and an
# answer that still does not fit is cut as one of an op that declares no shape. whole:
# never cut, refused when it does not fit.
ShapeKind = Literal["items", "rows", "ranges", "self", "whole"]
# (the call's arguments, the handler's answer, items or characters kept) -> the call that
# reads the rest, or None when there is none.
ResumeHook = Callable[[Mapping[str, Any], Any, int], NextCall | None]
# The call replayed with the `ReplyResume` fields: the transport serves the answer from
# the position they name and names the next position in `cut.next`.
OFFSET: Final = "offset"
# (the call's arguments, an item as sent, a continuation rendered for the connection or
# None when it cannot reach it) -> the item with less of what it carries beside its own
# fields, or None when it carries none: called again on what it returned, it sheds more.
ShedHook = Callable[
    [Mapping[str, Any], Any, Callable[[NextCall], dict[str, Any] | None]], Any | None
]
# The fields of an item a cut may clip: its text, never an address, a key or a reference,
# which a clipped item must still carry whole.
TEXT_FIELDS: Final = ("content", "content_excerpt", "value", "text", "body", "description")


@dataclass(frozen=True)
class ReplyShape:
    """How the transport cuts an op's reply to its budget."""

    kind: ShapeKind
    # items: dotted list paths in serve order, the last dropped from first, or none for the
    # reply's largest top-level list or longest top-level text, found on the reply as a
    # read op that declares no shape is cut; rows: the row list; ranges: the dotted path of
    # the text field; self: the text field the handler pages, where its own `cut.next`
    # reads on from.
    paths: tuple[str, ...] = ()
    # self: the answer field that names the span of that text an answer holds, set only on
    # an answer the handler paged (a `FetchEvidence` page's `range`). A refusal offers
    # `narrow`, which narrows that span, only to such an answer, and a cut of its text says
    # it no longer covers the whole text (`server.core.evidence.as_partial`).
    span: str | None = None
    # The input fields a refusal offers to make the reply smaller, each a field of the
    # op's input model.
    narrow: tuple[str, ...] = ()
    # (a field of `narrow`, the dotted path of the one list whose items it shortens): the
    # field is offered only for an answer that holds an item there (`narrow_for`).
    narrow_items: tuple[tuple[str, str], ...] = ()
    # How a cut continues: the op's own hook, or `OFFSET`, a replay of the call that the
    # op's input takes `ReplyResume` for.
    resume: ResumeHook | Literal["offset"] | None = None
    # items: the top-level text fields that may lead, served by characters before the
    # items. An answer holds its text in one of them at most (a skill's `SKILL.md` is
    # `content` or `unserved_content`): the first that holds text leads (`lead_of`).
    lead: tuple[str, ...] = ()
    # items: the fields of an item a cut may clip, the longest the item holds; an item that
    # holds none is not clipped.
    clip: tuple[str, ...] = TEXT_FIELDS
    # (answer field, argument): the answer's own continuation field, which a cut reply
    # sets to the argument of the cut's continuation, or to null when it has none, so a
    # client paging by the field reads the items the cut left out.
    resume_field: tuple[str, str] | None = None
    # (path, the dotted paths of fields rendered from it): a reply that leaves out or clips
    # an item of a list there, or cuts a text there, leaves those fields out, since they
    # would still show what the cut left out.
    derived: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # The dotted paths of the answer's own continuations that a cut's `next` reads past too
    # (a page of a listing by date parks the listing's cursor with the hits a cut drops): a
    # cut reply that names a `next` leaves them out, and one that names none keeps them, so
    # the reply still names where the answer goes on.
    replaced_by_next: tuple[str, ...] = ()
    # items: the item fields each call counts anew (an age in seconds), which the digest
    # of an answer continued by `OFFSET` leaves out, so a replay says `set_changed` only
    # when what it serves changed.
    per_call: tuple[str, ...] = ()
    # items: (path, the dotted path of a list holding one entry per item there, in order):
    # every page holds the second list's entries for the items it holds of the first, so
    # each entry stays beside its item (a query's rows and each row's ids).
    paired: tuple[tuple[str, str], ...] = ()
    # items: the paths among `paths` of live results, which Loom read from their source for
    # this call and has no address of: a cut drops such an item whole, never clips it, and
    # stores the ones it left out as a short-lived live handle, whose read it names in
    # `cut.next_live`, never in `cut.next`. Last in `paths`, so a cut that leaves out a
    # stored item has left out every live one.
    live_paths: tuple[str, ...] = ()
    # items: what an item carries beside its own fields (a search hit's linked items),
    # which a reply over its budget leaves out a step at a time, each step from the last
    # item first, before it drops or clips any item; a reply that then fits is not cut,
    # unless its parker names the rest of the answer, as for any reply that fits.
    shed: ShedHook | None = None
    # The dotted paths of what the answer holds beside the op's own rows for this caller
    # alone (their private notes, a code answer's lessons): a list, then the fields about
    # it. The answer is fitted without them, then given what its budget has room for, so
    # they never cost it a row, a character or the reply.
    spare: tuple[str, ...] = ()
    # The field of `spare` that counts the list's rows the answer left out: a reply with no
    # room for some adds them to it. A shape with none names `private_notes_unread` in
    # `degraded` instead.
    spare_left_out: str = ""

    def lead_of(self, payload: Mapping[str, Any]) -> str | None:
        """The field of `payload` that leads: the first of `lead` that holds text there;
        None when none does."""
        return next((f for f in self.lead if isinstance(v := payload.get(f), str) and v), None)

    def narrow_for(self, payload: Mapping[str, Any]) -> tuple[str, ...]:
        """The fields of `narrow` that make `payload` smaller: all but one that shortens the
        items of a list `payload` holds none of (`narrow_items`)."""
        idle = {field for field, path in self.narrow_items if not value_at(payload, path)}
        return tuple(field for field in self.narrow if field not in idle)


# The shape of a read op that declares none: an `items` shape with no paths, which a fit
# resolves on the reply (`reply_budget._measured_shape`) to the reply's largest top-level
# list, or its longest top-level text when that is larger, continued by replaying the call.
DEFAULT_SHAPE: Final = ReplyShape(kind="items", resume=OFFSET)

# How a refusal names an input field whose name does not say how to narrow by it.
NARROW_HINTS: Final[Mapping[str, str]] = {
    "sql": "sql (select fewer columns, or aggregate)",
    "text": "text (screen it in parts, split between paragraphs)",
}


class ReplyChars(BaseModel):
    # At most this many characters in the reply. The lower of this, the connection's
    # `?reply_chars=` and, over MCP, `mcp_reply_max_chars` binds; unset over HTTP and the
    # SDKs, no budget.
    reply_chars: int | None = Field(
        default=None, ge=1, le=REPLY_CHARS_WIRE_MAX, json_schema_extra=MCP_HIDDEN
    )


class ReplyResume(ReplyChars):
    # Sent by a `cut.next`, never set by a caller: the positions of the answer earlier
    # pages served, the characters of its lead or text field, then its items. Unset reads
    # from the start.
    reply_offset: int | None = Field(
        default=None, ge=0, le=REPLY_OFFSET_MAX, json_schema_extra=MCP_HIDDEN
    )
    # Sent by a `cut.next`, never set by a caller: the characters of a cut item earlier
    # pages served.
    reply_item_offset: int | None = Field(
        default=None, ge=0, le=REPLY_OFFSET_MAX, json_schema_extra=MCP_HIDDEN
    )
    # Sent by a `cut.next`, never set by a caller: the digest of what the first page read,
    # 32 hex characters, so a later page that reads something else says so in `set_changed`.
    reply_set: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{32}$",
        examples=["0123456789abcdef0123456789abcdef"],
        json_schema_extra=MCP_HIDDEN,
    )

    @model_validator(mode="after")
    def _resume_fields(self) -> Self:
        # The other two continue a page, which only a `reply_offset` names.
        if self.reply_offset is None and (self.reply_item_offset or self.reply_set):
            raise ValueError(
                "reply_item_offset and reply_set continue a page: send them with "
                "reply_offset, as cut.next gives them"
            )
        return self
