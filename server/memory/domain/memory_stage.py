"""Who said a memory and whether anyone decided it, from tags the row already carries.

An unpinned row is undecided when it holds `decision:proposed`, or when it is a coding
capture said by the assistant alone that would read as a rule (a preference, a decision
or a constraint) and no person attests its current text. A pin is a person standing
behind the row, so a pinned row is never undecided. `UNDECIDED_SQL` is the ClickHouse
twin of `stage_of(...) == "undecided"` (tests/unit/test_memory_stage.py checks both on
the same rows). An undecided row, an event distilled from a run and a row past its end
(`row_ended`) dispute nothing: `undisputed` clears the conflict verdict a write of one of
the first two would get, and the check of the third reads no peer (`reads_no_peer`).

`decisions.stage_of` is another function: it reads a decision record's own stage. Call
this module's as `memory_stage.stage_of`.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable, Mapping
from typing import Any, Final, Literal

from server.core.hashing import hash_text
from server.memory.domain import trust
from server.memory.domain.conflicts import ConflictResult
from server.memory.domain.decision_schema import CONSTRAINT_TAG, PROPOSED_TAG, SCHEMA_NAME
from server.memory.domain.memory_types import judged_alone
from server.memory.domain.search_types import is_shared_row
from server.memory.domain.temporal_sql import past_end
from server.memory.domain.transcript_rows import EVENT_SOURCE_TRACE, FROM_OBSERVATION_TAG

SaidBy = Literal["", "user", "assistant", "mixed"]
MemoryStage = Literal["", "decided", "undecided"]

# The plugins tag every capture with the client that ran the session; a tag matches by
# prefix in any case, so `source:codex-cli` is a coding capture too.
CODING_SOURCES: Final = ("source:claude-code", "source:codex", "source:cursor")
ROLE_PREFIX: Final = "source_role:"
# The memory types that read as a rule. A row tagged `constraint` does too.
RULE_TYPES: Final = ("preference", SCHEMA_NAME)


def is_coding_capture(tags: Iterable[str]) -> bool:
    """Whether a coding plugin's session capture wrote the row (or the request)."""
    return any(str(t).lower().startswith(CODING_SOURCES) for t in tags)


def is_coding_row(tags: Iterable[str]) -> bool:
    """Whether a stored row came from a coding session: a plugin's capture of it, or the
    facts distilled from its observed steps, which carry no `source:` tag."""
    tags = [str(t).lower() for t in tags]
    return FROM_OBSERVATION_TAG in tags or is_coding_capture(tags)


def said_by_of(tags: Iterable[str]) -> SaidBy:
    """Who said it, from the user and assistant roles only: a tool or system turn says
    nothing about who decided. A bare `source_role:mixed` (an older row with no role
    tags beside it) is mixed; a row with no role tag is ""."""
    roles = {str(t)[len(ROLE_PREFIX) :] for t in tags if str(t).startswith(ROLE_PREFIX)}
    if "user" in roles:
        return "mixed" if "assistant" in roles else "user"
    if "assistant" in roles:
        return "assistant"
    return "mixed" if roles == {"mixed"} else ""


def person_attested(
    verified_by: str | None, verified_sha256: str | bytes | None, content_sha256: str | bytes | None
) -> bool:
    """Whether a person's attestation binds the row's stored content hash. Hashes read
    back from ClickHouse may be bytes (`hash_text`)."""
    state = trust.verification_state(
        verified_by, hash_text(verified_sha256), hash_text(content_sha256)
    )
    return state == "human"


def stage_of(
    memory_type: str, tags: Iterable[str], *, person_attested: bool, pinned: bool = False
) -> MemoryStage:
    """`undecided` for a floated idea, `decided` for any other coding capture or decision,
    "" for a row that is neither."""
    tags = [str(t) for t in tags]
    coding = is_coding_capture(tags)
    if not pinned:
        if PROPOSED_TAG in tags:
            return "undecided"
        rule_like = memory_type in RULE_TYPES or CONSTRAINT_TAG in tags
        if coding and rule_like and said_by_of(tags) == "assistant" and not person_attested:
            return "undecided"
    return "decided" if coding or memory_type == SCHEMA_NAME else ""


def _field(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)


def row_stage(row: Any, *, unpinned: bool = False) -> MemoryStage:
    """`stage_of` for a selected row dict (a search head, a bulk row, a committed Postgres
    row), a served row that already carries its `verification` state (memory.for_file's
    hits, which hold no attestation columns) or a `MemoryRow`. The stored `content_sha256`
    decides the attestation, as the SQL twin reads it. `unpinned`: the stage the row would
    hold without its pin."""
    state = _field(row, "verification")
    if state is not None:
        attested = state == "human"
    else:
        attested = person_attested(
            _field(row, "verified_by"),
            _field(row, "verified_sha256"),
            _field(row, "content_sha256"),
        )
    return stage_of(
        str(_field(row, "memory_type") or ""),
        _field(row, "tags") or (),
        person_attested=attested,
        pinned=not unpinned and bool(_field(row, "pinned")),
    )


def unread_type(hit: Any) -> str:
    """The memory type a search hit's stage is judged on while its head is unread. A hit
    that shows a passage carries the passage's type (`_chunk_typed`), so its row's is taken
    to read as a rule."""
    return RULE_TYPES[0] if getattr(hit, "_chunk_typed", False) else str(hit.memory_type)


def may_be_undecided(hit: Any) -> bool:
    """Whether a search hit reads undecided on the tags its leg read, before the head read
    that may show a pin or an attestation. A promoted copy holds no tags, so it may be
    undecided until its source is read."""
    if is_shared_row(hit):
        return True
    tags = getattr(hit, "_row_tags", None) or ()
    return stage_of(unread_type(hit), tags, person_attested=False) == "undecided"


def is_distilled_event(source_trace: Any) -> bool:
    """An event `observe_extract` distilled from a run: a step record, not a claim. Only
    the distiller writes this trace; a writer that sets it opts its own row out of
    disputes, as `decision:proposed` does."""
    return str(source_trace or "").startswith(EVENT_SOURCE_TRACE)


def row_ended(row: Any) -> bool:
    """Whether a row (as `row_stage` takes it) is past its expiry or its validity now
    (`past_end`), so no search serves it."""
    return past_end(_field(row, "expires_at"), _field(row, "valid_to"))


def disputes_nothing(row: Any) -> bool:
    """Whether a row (as `row_stage` takes it) disputes nothing: an undecided row, a
    distilled event, or one past its end (`row_ended`), which no search serves. Its conflict
    lands clear (`undisputed`; the check reads no peer for one past its end), it retires no
    row, probes no restatement and owes the conflict resolver no judgement."""
    return (
        is_distilled_event(_field(row, "source_trace"))
        or row_stage(row) == "undecided"
        or row_ended(row)
    )


def reads_no_peer(row: Any) -> bool:
    """Whether the conflict check of a row about to be written is clear without reading a
    peer: the row is judged alone (a definition, requirement, hypothesis, experiment or
    proven query), or past its end (`row_ended`)."""
    return judged_alone(row) or row_ended(row)


# The hedge after an undecided option, to the end of the value: a separator (a spaced dash
# of any kind, an unspaced en or em dash or "--", an opening parenthesis, a comma or a
# semicolon), then "floated", "suggested" or "proposed" by the assistant or the user. The
# coding prompt asks for " — floated by …" and `canonical_hedge` rewrites the other forms
# to it. A hyphen inside a word is no separator, so "re-floated by" is no hedge; the
# speaker must be the assistant or the user, so a hand-written "…, proposed by the
# platform team" stays whole.
_HEDGE: Final = re.compile(
    r"(?P<sep>\s+[-–—]{1,2}|[–—]|--|\s*[(,;])\s*"
    r"(?:floated|suggested|proposed) by (?P<rest>(?:the )?(?:assistant|user)\b.*)\Z",
    re.IGNORECASE | re.DOTALL,
)


def decided_value(value: str) -> str:
    """`value` without the hedge it was stored with while undecided: the option alone,
    for a row a person has since decided. Any other text is unchanged, and a value that is
    all hedge is kept whole."""
    head = _HEDGE.sub("", value, count=1).rstrip()
    return head or value


def has_hedge(value: str) -> bool:
    """Whether `value` ends in a hedge, in any form `canonical_hedge` reads."""
    return _HEDGE.search(value) is not None


def is_hedge(text: str) -> bool:
    """Whether `text` is a hedge with nothing before it, not even a separator: "floated by
    the assistant; no user reply". The model sometimes writes one after the stage word
    "proposed" instead of on the fact's value."""
    return _HEDGE.match(f" — {text}") is not None


def canonical_hedge(value: str) -> str:
    """`value` with its hedge in the one form the coding prompt asks for, " — floated by
    …": a dash written without spaces, a parenthesis (its closing ")" dropped), a comma or
    a semicolon, and "suggested by" or "proposed by", become it. A value with no hedge, or
    one that is all hedge, is unchanged."""
    m = _HEDGE.search(value)
    if m is None or not value[: m.start()].strip():
        return value
    rest = m.group("rest").rstrip()
    if m.group("sep").strip() == "(" and rest.endswith(")"):
        rest = rest[:-1].rstrip()
    return f"{value[: m.start()].rstrip()} — floated by {rest}"


def role_tags(roles: Iterable[str]) -> list[str]:
    """`source_role:` tags for `roles` in first-seen order: one role is its tag, several
    are `source_role:mixed` then each, none is `source_role:unattributed`."""
    seen = list(dict.fromkeys(r for r in roles if r))
    if not seen:
        return [f"{ROLE_PREFIX}unattributed"]
    if len(seen) == 1:
        return [f"{ROLE_PREFIX}{seen[0]}"]
    return [f"{ROLE_PREFIX}mixed", *[f"{ROLE_PREFIX}{r}" for r in seen]]


def adopted_tags(tags: Iterable[str], roles: Iterable[str] = ("user",)) -> list[str]:
    """The tags of a memory a person decided (`MemoryGetOutput.kept_tags`):
    without `decision:proposed`, its roles the stored ones joined with the adopter's."""
    tags = [str(t) for t in tags]
    had = [t[len(ROLE_PREFIX) :] for t in tags if t.startswith(ROLE_PREFIX)]
    kept = [t for t in tags if t != PROPOSED_TAG and not t.startswith(ROLE_PREFIX)]
    roles_all = [r for r in [*had, *roles] if r not in ("mixed", "unattributed")]
    return [*kept, *role_tags(roles_all)]


def undisputed[Checked: (ConflictResult, None)](
    result: Checked,
    memory_type: str,
    tags: Iterable[str],
    *,
    pinned: bool = False,
    person_attested: bool = False,
    source_trace: str = "",
) -> Checked:
    """A conflict check's result (None when no check ran) for the row it judged. An
    undecided row, or an event distilled from a run (`source_trace` from
    `observe.extract:event`: a step record, not a claim), disputes nothing: a `conflict`
    or `refines` verdict lands `clear` with no peers, and no conflict resolver judgement
    is owed. `merge`, `duplicate` and `rejected` (a pinned peer) stand. Any other row:
    `result` unchanged.
    `person_attested`: a person's attestation binds the row's new text, as for a revision
    that keeps the attested value; a new row has none."""
    if result is None:
        return result
    if not is_distilled_event(source_trace) and (
        stage_of(memory_type, tags, person_attested=person_attested, pinned=pinned) != "undecided"
    ):
        return result
    if result.verdict in ("conflict", "refines"):
        return dataclasses.replace(
            result, verdict="clear", peers=[], refined_peers=[], review=False
        )
    return dataclasses.replace(result, review=False) if result.review else result


def undecided_sql(alias: str = "") -> str:
    """The ClickHouse twin of `stage_of(...) == "undecided"` over `loom.memory`'s columns,
    prefixed with `alias` when given. Cheapest terms first: ClickHouse's short-circuit
    `and`/`or` then evaluates the lowercasing lambda only on unpinned assistant-only
    rule-typed rows."""
    a = f"{alias}." if alias else ""
    rule_types = ", ".join(f"'{t}'" for t in RULE_TYPES)
    coding = " OR ".join(f"startsWith(lower(t), '{s}')" for s in CODING_SOURCES)
    return (
        f"({a}pinned = 0 AND (has({a}tags, '{PROPOSED_TAG}') OR ("
        f"has({a}tags, '{ROLE_PREFIX}assistant')"
        f" AND NOT has({a}tags, '{ROLE_PREFIX}user')"
        f" AND ({a}memory_type IN ({rule_types})"
        f" OR has({a}tags, '{CONSTRAINT_TAG}'))"
        f" AND arrayExists(t -> {coding}, {a}tags)"
        f" AND NOT (startsWith({a}verified_by, '{trust.HUMAN_PREFIX}')"
        f" AND {a}verified_sha256 NOT IN ('', '0')"
        f" AND {a}verified_sha256 = {a}content_sha256))))"
    )


# Holds no `{` or `}`: concatenate it into a statement or interpolate it into an f-string,
# never bind it as a parameter.
UNDECIDED_SQL: Final = undecided_sql()
