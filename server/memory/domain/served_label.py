"""The label a printed memory line carries, the text it prints, and the legend that explains
the labels of a reply.

A line carries at most one parenthetical label, before the memory's text (after the line's
bracketed labels and code note), so a cut from the end never takes it. A section that
prints a label opens with one legend line naming each label it printed. Every legend part
is a sentence that holds no "; " (the prompt-recall hook splits the legend there), has no
final period and names its label word. A scope label (`scope_label`) explains itself and
has no legend part; an undecided row's label names its scope inside the same parenthetical.
A discussion decision no person confirmed carries `unconfirmed <origin>` (meeting, chat,
email or issue) in its parenthetical, and a decision whose document was removed the
bracket label ` source_gone=true`. The legend also explains the bracket labels of a line
cited from a meeting or chat (` speaker=`, ` at=`, ` offset=`), one part each, last.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.memory.domain import decision_statement, memory_stage, record_kinds
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.event_refs import EventFlag, phrase
from server.memory.domain.excerpt import readable_excerpt
from server.settings import settings

UNDECIDED_PART: Final = "undecided: put forward, never decided"
SAID_PART: Final = "said=assistant: said by the assistant, adopted by no user turn"
# Where a line names its writer (`by=…`, "by dana"), that name is whose session saved it.
WRITER_CLAUSE: Final = " (by names whose session saved it, not who said it)"
RULE_PART: Final = "lines marked undecided are not rules: ask the user before acting on one"
OUT_OF_DATE_PART: Final = (
    "out of date: names as unfinished a PR or issue that has since merged or closed, "
    "so don't rely on it and, once per session, ask the user about all such memories "
    "together whether to update, delete or keep each"
)
# Every viewer reads it, and only the authors of the corrections or an admin may dismiss.
CONTRADICTED_PART: Final = (
    "(contradicted by the user on <date>) means the user said in a session that saw this "
    "memory that it is wrong, so confirm it with them first, and if it still holds, the "
    "authors of the corrections or an admin of the namespace dismiss them with "
    "memory.user_corrections.dismiss {memory_key}"
)
# A refuted hypothesis and a row set aside (`kind_label`) stay findable; these say why
# each is not current.
REFUTED_PART: Final = (
    "refuted: an experiment showed this hypothesis wrong: don't build on it, and read "
    "memory.chain before reviving it"
)
SET_ASIDE_PART: Final = (
    "set aside: the team stopped pursuing this for the reason shown, though it may still be "
    "right: don't treat it as current, and ask the user before reviving it"
)
# How an upstream label starts (`upstream_label`); a line with it prints no code note.
UPSTREAM_MARK: Final = "(upstream changed:"
UPSTREAM_PART: Final = (
    "upstream changed: rests on a memory that changed after this one was written or last "
    "confirmed, so read that memory first and ask the user before keeping or changing this one"
)
UNCONFIRMED_PART: Final = (
    "unconfirmed meeting, chat, email or issue: mined from a discussion and confirmed by no "
    "person, so treat it as a lead and cite the speaker and time"
)
# The bracket label of a decision whose document was removed while a person kept it.
SOURCE_GONE_LABEL: Final = " source_gone=true"
SOURCE_GONE_PART: Final = (
    "source_gone=true: the document it was mined from was removed, so its quote can no "
    "longer be checked"
)
# What a line says of a memory that names something a replaced decision was about opens its
# text (`replaced_names.lead`); it is no label, but the same line explains it.
REPLACED_PART: Final = (
    "a decision about … was replaced: Loom's words, not the writer's, so read the key in the "
    "parentheses before you rely on the memory (they go when its text is corrected, or when the "
    "person says to keep it and you send memory.verify)"
)
# Only a server with sign-in tells one writer from another: without it every row is the
# one user's, though a line still prints `by=unknown` or a pipeline actor.
OTHERS_CLAUSE: Final = " (a line with by= is a teammate's: tell the user, never change it)"
# The labels of a line cited from a meeting or chat, each explained only when a line
# carries it: a line can name a time or an offset with no speaker.
SPEAKER_PART: Final = "speaker=: who speaks in the cited text, first speaker first, three at most"
AT_PART: Final = "at=: the UTC time on date= when the first cited turn starts"
# No part says link= opens at the offset: a recording link has no start time.
OFFSET_PART: Final = (
    "offset=: how far into the recording the first cited turn starts, as m:ss, or as N/m:ss "
    "when it is in recording file N of a meeting stopped and started, while link= opens "
    "the recording at its start"
)
# not a setting: the names one `speaker=` label lists, which SPEAKER_PART states
TURN_SPEAKERS_SHOWN: Final = 3


class LegendPart(NamedTuple):
    """One part of the legend: printed when a printed label carries `marker`, or any of
    the markers it names."""

    marker: str | tuple[str, ...]
    sentence: str
    # Appended when a labelled line names its writer (`legend`'s `writer_shown`).
    writer_clause: str = ""
    # The clause also needs a server with sign-in.
    sign_in_only: bool = False


# In print order.
LEGEND_PARTS: Final[tuple[LegendPart, ...]] = (
    LegendPart("(undecided", UNDECIDED_PART),
    LegendPart("said=assistant", SAID_PART, WRITER_CLAUSE),
    LegendPart("(undecided", RULE_PART),
    LegendPart(
        ("unconfirmed meeting", "unconfirmed chat", "unconfirmed email", "unconfirmed issue"),
        UNCONFIRMED_PART,
    ),
    LegendPart(SOURCE_GONE_LABEL.lstrip(), SOURCE_GONE_PART),
    LegendPart("(out of date:", OUT_OF_DATE_PART, OTHERS_CLAUSE, sign_in_only=True),
    LegendPart("(contradicted", CONTRADICTED_PART),
    # Keyed on the word its sentence opens with, as the contradicted part is: every
    # refuted label opens `(refuted by`.
    LegendPart("(refuted", REFUTED_PART),
    LegendPart("(set aside:", SET_ASIDE_PART),
    LegendPart(UPSTREAM_MARK, UPSTREAM_PART, OTHERS_CLAUSE, sign_in_only=True),
    LegendPart(" speaker=", SPEAKER_PART),
    LegendPart(" at=", AT_PART),
    LegendPart(" offset=", OFFSET_PART),
    # As every lead has it, so a label that quotes a note with these words prints no part.
    LegendPart("`; a decision about ", REPLACED_PART),
)


def label(
    stage: str,
    said_by: str,
    *,
    not_current: str,
    out_of_date: str = "",
    contradicted_on: str = "",
    upstream: str = "",
    scope: str = "",
    unconfirmed: str = "",
) -> str:
    """The one parenthetical a line carries, or "". An out-of-date phrase wins, then the
    day a user contradicted the row (`contradicted_on`), then the label of a refuted or
    set-aside row (`not_current`, from `kind_label`; required, so no line that serves a row
    leaves it out), then an upstream change (`upstream`, from `upstream_label`). Else the
    row's words, `undecided` (with `said=assistant`) for an undecided row, then
    `unconfirmed <kind>` for a meeting or chat decision no person confirmed (`unconfirmed`,
    from `unconfirmed_of`), carry the row's scope label (`scope_label`) after them,
    `(undecided, this session only)`, so the legend still tells the reader to ask or check
    before acting on it; a row with no words prints its scope label alone."""
    if out_of_date:
        return f"(out of date: {out_of_date})"
    if contradicted_on:
        return f"(contradicted by the user on {contradicted_on}; confirm first)"
    if not_current:
        return not_current
    if upstream:
        return upstream
    words = []
    if stage == "undecided":
        words.append("undecided, said=assistant" if said_by == "assistant" else "undecided")
    if unconfirmed:
        words.append(f"unconfirmed {unconfirmed}")
    if not words:
        return scope
    return f"({', '.join(words)}, {scope[1:]}" if scope else f"({', '.join(words)})"


def unconfirmed_of(hit: Mapping[str, Any] | Any) -> str:
    """The origin of a served decision (a model or its dump) mined from a discussion that
    no person confirmed (`review_state.unconfirmed_kind` of its `origin` and
    `confirmation`), else ""."""
    # Imported here: review_state imports the erasure scopes, which import this module.
    from server.memory.domain.review_state import unconfirmed_kind

    def get(obj: Any, name: str) -> Any:
        return obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)

    confirmation = get(hit, "confirmation")
    state = get(confirmation, "state") if confirmation is not None else ""
    return unconfirmed_kind(str(get(hit, "origin") or ""), str(state or ""))


def line_label(
    stage: str,
    said_by: str,
    event: EventFlag | Mapping[str, Any] | None,
    *,
    not_current: str,
    contradicted_on: str = "",
    upstream: Any = None,
    scope: str = "",
    unconfirmed: str = "",
) -> str:
    """The one parenthetical a line serving a memory prints: the out-of-date label when an
    event makes the memory out of date (`event`, a flag or its dump), else the label of the
    day a user contradicted it, of a refuted or set-aside row (`not_current`), of a changed
    upstream (`upstream`, a search hit's `upstream_change` or its dump), of its stage, of
    an unconfirmed discussion decision (`unconfirmed`) and of its scope (`label`)."""
    return label(
        stage,
        said_by,
        not_current=not_current,
        out_of_date=phrase(event) if event else "",
        contradicted_on=contradicted_on,
        upstream=upstream_label_of(upstream),
        scope=scope,
        unconfirmed=unconfirmed,
    )


def kind_label(state: Any) -> str:
    """The label of a row's kind state (a `record_kinds.State`, a `KindState` model or the
    dump of either), or "" when it is neither refuted nor set aside. Refuted wins:
    `(refuted by exp:latency-run, 14 Dec)`, or `(refuted by its writer, 14 Dec)` when no
    experiment set the status; a set-aside row's is `set_aside_words` in parentheses."""
    fields = record_kinds.fields_of(state)
    if record_kinds.pursuit(fields) == "refuted":
        by = str(fields.get("status_by") or "")
        # No experiment named: the status is the one its writer stated.
        who = "its writer" if by in ("", record_kinds.WRITER) else _shown_key(by)
        return f"({_joined('refuted by ' + who, _day(fields.get('status_on')))})"
    words = set_aside_words(fields)
    return f"({words})" if words else ""


def set_aside_words(state: Any) -> str:
    """The set-aside label without its parentheses, `set aside: a constraint, "infra budget
    cut", 15 Dec`: the reason's words (`record_kinds.REASON_WORDS`), the note's first words
    in quotes, then the day; reason `other` prints the note alone. "" when the row is not
    set aside, refuted or not."""
    aside = record_kinds.fields_of(state).get("set_aside")
    if not aside:
        return ""
    words = record_kinds.REASON_WORDS.get(str(aside.get("reason") or ""), "")
    raw = str(aside.get("note") or "")
    note = first_words(label_text(raw, len(raw)), NOTE_WORDS_CHARS)
    quoted = f'"{note}"' if note else ""
    return f"set aside: {_joined(words, quoted, _day(aside.get('on')))}".rstrip()


def not_current_of(hit: Any) -> str:
    """`kind_label` of the `kind_state` a hit or a served row carries (a model or its
    dump), or "" for one with none."""
    state = hit.get("kind_state") if isinstance(hit, Mapping) else getattr(hit, "kind_state", None)
    return kind_label(state)


# The note words a set-aside label quotes.
NOTE_WORDS_CHARS: Final = 40


def first_words(text: str, limit: int) -> str:
    """`text` on one line, cut at the last space within `limit` characters (at `limit` when
    it holds none), ending in `…` when cut."""
    line = " ".join(text.split())
    if len(line) <= limit:
        return line
    head = line[: limit + 1]
    space = head.rfind(" ")
    return (head[:space] if space > 0 else head[:limit]).rstrip() + "…"


def _joined(*parts: str) -> str:
    """The non-empty `parts`, joined with ", "."""
    return ", ".join(p for p in parts if p)


def _day(iso_day: Any) -> str:
    """`14 Dec` for a `YYYY-MM-DD` day, "" for none or one unreadable."""
    try:
        return written_day(datetime.strptime(str(iso_day or ""), "%Y-%m-%d"))
    except ValueError:
        return ""


# The longest upstream key a label prints; a longer one ends in `…`.
UPSTREAM_KEY_CHARS: Final = 60


def _shown_key(key: str) -> str:
    """`key` cleaned and cut to `UPSTREAM_KEY_CHARS`, ending in `…` when cut, so the reader
    takes the whole key from the field that serves it."""
    shown = label_text(key, UPSTREAM_KEY_CHARS)
    if len(label_text(key, UPSTREAM_KEY_CHARS + 1)) > UPSTREAM_KEY_CHARS:
        shown += "…"
    return shown


def upstream_label(key: str, change: str, at: datetime | None, more: int = 0) -> str:
    """`(upstream changed: <key> <change> <d Mon>[, +N more])`: the key as `_shown_key`
    cuts it (the whole key is in `upstream_changes`), the change in words (`set_aside` as
    `set aside`), and how many other upstreams changed."""
    words = " ".join(w for w in (_shown_key(key), change.replace("_", " "), written_day(at)) if w)
    return f"{UPSTREAM_MARK} {words}{f', +{more} more' if more > 0 else ''})"


def upstream_label_of(flag: Any) -> str:
    """The upstream label of a search hit's `upstream_change` (a model or its dump), or ""
    for none."""
    if not flag:
        return ""
    fields = flag if isinstance(flag, Mapping) else vars(flag)
    at = fields.get("changed_at")
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at)
        except ValueError:
            at = None
    return upstream_label(
        str(fields.get("key") or ""),
        str(fields.get("change") or ""),
        at if isinstance(at, datetime) else None,
        int(fields.get("more") or 0),
    )


# What `label_text` removes besides control characters: a label is one parenthetical,
# and the plugin's label lead matches up to the first closing parenthesis.
_LABEL_DROPS: Final = frozenset('()[]"')


def label_text(raw: str, limit: int) -> str:
    """`raw` as a label may print it: whitespace runs folded to one space, parentheses,
    brackets, double quotes and control characters removed, cut to `limit` characters."""
    kept = "".join(
        c
        for c in " ".join(raw.split())
        if c not in _LABEL_DROPS and not unicodedata.category(c).startswith("C")
    )
    return " ".join(kept.split())[:limit].rstrip()


def written_day(at: datetime | None) -> str:
    """`12 Dec` for a time, "" for none."""
    return f"{at.day} {at:%b}" if at else ""


def scope_label(
    scope: str,
    *,
    here: bool,
    branch: str = "",
    owner_is_caller: bool = False,
    owner: str = "",
    ended: bool = False,
    written: str = "",
    goal: str = "",
) -> str:
    """The parenthetical of a scoped row, "" for one that applies everywhere. `here`: the
    request's line is the row's (`fact_scope.in_line`); `branch` the row's branch, "" when
    no `branch:` tag is a branch name in a line's form (`fact_scope.wire_of`);
    `owner_is_caller`: a person row is the caller's own, else `owner` names its writer;
    `ended`: the row's session idled or its branch merged (`scope_ended`); `written` the
    day a session row of another session was written (`12 Dec`), `goal` that session's."""
    if scope == "session":
        if here:
            return "(this session only)"
        if ended:
            return "(session ended)"
        shown_goal = label_text(goal, 40)
        parts = [f"session of {written}" if written else "another session"]
        parts += [f'"{shown_goal}"'] if shown_goal else []
        return f"(applies to: {', '.join(parts)})"
    if scope == "branch":
        shown = label_text(branch, 200)
        if ended:
            return f"(branch {shown} merged)" if shown else "(branch merged)"
        return f"(branch {shown} only)" if shown else "(applies to one branch)"
    if scope == "person":
        if owner_is_caller:
            return "(applies to you)"
        shown = label_text(owner, 64)
        return f"(applies to {shown})" if shown else "(applies to one person)"
    return ""


def note_label(scope: str, *, private: bool) -> str:
    """The scope label `scope` of a row, ending in `private` when it is a private note."""
    if not private:
        return scope
    return f"{scope[:-1]}, private)" if scope else "(private)"


def lead(text: str) -> str:
    """A label as it opens a line's text: the label and one space, or ""."""
    return f"{text} " if text else ""


def text(
    value: str, stage: str, memory_type: str = "", *, json_text: bool, memory_key: str = ""
) -> str:
    """A memory's text as a printed line serves it. An undecided decision loses the
    "Proposed" verb a proposed decision record's statement opens with: its label already
    says so. A decided row loses the hedge it was stored with while nobody had decided it
    (`memory_stage.decided_value`). Every other text is unchanged. `json_text` says
    `value` is a stored value's JSON text or a search excerpt of it, ending with
    ` (#memory_key)`: it is read with its non-ASCII characters as themselves
    (`readable_excerpt`), and its encoded text is served (`served_json`). Otherwise `value`
    is the plain text, served as it is."""
    if json_text:
        value = readable_excerpt(value, memory_type=memory_type, memory_key=memory_key)
    serve: Callable[[str], str]
    if stage == "undecided" and memory_type == SCHEMA_NAME:
        serve = decision_statement.unproposed
    elif stage == "decided":
        serve = memory_stage.decided_value
    else:
        return value
    return served_json(value, serve) if json_text else serve(value)


_JSON: Final = json.JSONDecoder()


def served_json(stored: str, serve: Callable[[str], str]) -> str:
    """`serve` applied to the text a stored value holds. memory.set stores a string value as
    JSON text, and a search excerpt is that text with ` (#key)` after it (`build_excerpt`):
    the JSON string it opens with is decoded, served, and encoded again, its non-ASCII
    characters as themselves, only when `serve` changed it, the rest kept. An object or a
    list is unchanged, and any other text (one that is no JSON, or a JSON text an excerpt
    cut short) is served as it is. Only for a text that is a stored value or an excerpt of
    one: plain text opening with a quote would be read as JSON."""
    try:
        decoded, end = _JSON.raw_decode(stored) if stored[:1] in ('"', "{", "[") else ("", 0)
    except ValueError:
        decoded, end = "", 0
    if not end:
        return serve(stored)
    if not isinstance(decoded, str):
        return stored
    served = serve(decoded)
    return stored if served == decoded else json.dumps(served, ensure_ascii=False) + stored[end:]


def legend(labels: Iterable[str], *, writer_shown: bool = False) -> str:
    """One line explaining `labels`, what the lines print of Loom's own words before a text
    (labels and `replaced_names.lead`), or "". Parts are
    joined with "; " in `LEGEND_PARTS` order. When a labelled line names its writer
    (`writer_shown`), the first part that carries a writer clause adds it, once per line:
    the said part says whose session saved a line, and the out-of-date or upstream part,
    on a server with sign-in, that a line with `by=` is a teammate's."""
    shown = [x for x in labels if x]
    signed_in = settings.auth_actually_required()
    parts: list[str] = []
    said: set[str] = set()
    for p in LEGEND_PARTS:
        markers = (p.marker,) if isinstance(p.marker, str) else p.marker
        if not any(m in x for x in shown for m in markers):
            continue
        clause = p.writer_clause if writer_shown and (signed_in or not p.sign_in_only) else ""
        parts.append(p.sentence + ("" if clause in said else clause))
        said.add(clause)
    return f"{'; '.join(parts)}." if parts else ""


# Every part a legend line can hold: each sentence, alone and with its writer clause.
_PARTS: Final = frozenset(p.sentence for p in LEGEND_PARTS) | {
    p.sentence + p.writer_clause for p in LEGEND_PARTS if p.writer_clause
}


def legend_once(bodies: Sequence[str]) -> list[str]:
    """`bodies`, the sections of one reply in print order, with each legend part printed
    once: a later section's legend line keeps only the parts no earlier one printed, and a
    legend left with none is dropped. A line is a legend only when every one of its parts
    is a legend sentence, so no memory line is taken for one. Every other line is
    unchanged."""
    said: set[str] = set()
    out: list[str] = []
    for body in bodies:
        lines: list[str] = []
        for line in body.split("\n"):
            parts = line[:-1].split("; ") if line.endswith(".") else []
            if not parts or not all(p in _PARTS for p in parts):
                lines.append(line)
                continue
            fresh = [p for p in parts if p not in said]
            said.update(fresh)
            if fresh:
                lines.append(f"{'; '.join(fresh)}.")
        out.append("\n".join(lines))
    return out
