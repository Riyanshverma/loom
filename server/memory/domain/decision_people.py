"""A decision's people fields as a read serves them, and the record keys and tags they are
stored as (docs/architecture/decision-lineage.md, Versions and their sources).

A person is a name with its person keys (keyed hashes, never an address) and, for a team,
its group's entity address. A record stores each person as its name in the plain field
(`decision_maker`, `owner`) and as a compact JSON string in its `*_ref` field, since the
record schema's field types are scalars. A decision's memory row carries one people tag per
person key (`people_tags`), which the people read finds decisions by. Pure: no I/O."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final, NamedTuple

from server.memory.domain.decision_schema import (
    BASES,
    MAKER_TAG,
    OWNER_TAG,
    PEOPLE_FAMILY,
    SCHEMA_NAME,
)
from server.memory.domain.decision_schema import Basis as Basis  # re-exported: a people type
from server.memory.domain.lineage import EXTRACTOR_AGENT

# The people fields of a decision, each with a `<field>_basis` record key.
PEOPLE_FIELDS: Final = ("decision_maker", "owner", "due")
# The decision extractor: a decision maker it stored is no person, and reads as none.
MINING_PROCESS: Final = EXTRACTOR_AGENT
# The record keys beside a decision maker's name, which an emptied maker holds no value of.
_MAKER_EXTRAS: Final = ("decision_maker_basis", "decision_maker_ref")
# not a setting: the longest name a ref keeps, as quoted or sent
NAME_CHARS: Final = 200


@dataclass(frozen=True, slots=True)
class PersonRef:
    name: str
    # Person keys when the person was identified by a verified key, else ().
    keys: tuple[str, ...] = ()
    # A group's entity address when the value names a team; '' otherwise.
    group: str = ""


@dataclass(frozen=True, slots=True)
class People:
    decision_maker: PersonRef | None = None
    decision_maker_basis: Basis | None = None
    owner: PersonRef | None = None
    owner_basis: Basis | None = None
    due: date | None = None
    due_basis: Basis | None = None
    due_text: str = ""


class PeopleAddresses(NamedTuple):
    """The person address one reader resolves for each person of a decision, None for a
    person with no keys or none the reader's reach resolves."""

    decision_maker: str | None = None
    owner: str | None = None


def unlinked(people: People) -> list[str]:
    """The person fields of `people` stored as a name alone: no person keys and no group."""
    return [
        name
        for name, ref in (("decision_maker", people.decision_maker), ("owner", people.owner))
        if ref is not None and not ref.keys and not ref.group
    ]


def _text(record: Mapping[str, Any], name: str) -> str:
    value = record.get(name)
    return value.strip() if isinstance(value, str) else ""


def _basis(record: Mapping[str, Any], name: str) -> Basis | None:
    value = _text(record, name)
    return next((b for b in BASES if b == value), None)


def _ref(record: Mapping[str, Any], field: str) -> PersonRef | None:
    """The person stored under `field`: its ref when readable, else its name alone."""
    name = _text(record, field)
    try:
        raw = json.loads(_text(record, f"{field}_ref") or "null")
    except ValueError:
        raw = None
    if isinstance(raw, dict) and isinstance(raw.get("name"), str) and raw["name"].strip():
        keys = raw.get("keys")
        group = raw.get("group")
        return PersonRef(
            name=raw["name"].strip()[:NAME_CHARS],
            keys=tuple(k for k in keys if isinstance(k, str) and k)
            if isinstance(keys, list)
            else (),
            group=group if isinstance(group, str) else "",
        )
    return PersonRef(name=name[:NAME_CHARS]) if name else None


def _due(record: Mapping[str, Any]) -> date | None:
    try:
        return date.fromisoformat(_text(record, "due"))
    except ValueError:
        return None


def read_people(record: Mapping[str, Any], *, writer_agent: str) -> People:
    """The people fields a read serves of a stored record. A decision maker equal to the
    extractor reads as none, with no basis; one equal to `writer_agent` with no stored basis
    reads `self`; a stored basis is served as stored. A `*_ref` is parsed from its JSON
    string; an unreadable one reads as the name with no keys."""
    maker = _ref(record, "decision_maker")
    maker_basis = _basis(record, "decision_maker_basis")
    if maker is not None and maker.name == MINING_PROCESS:
        maker, maker_basis = None, None
    elif maker is not None and maker_basis is None and maker.name == writer_agent:
        maker_basis = "self"
    owner = _ref(record, "owner")
    due = _due(record)
    return People(
        decision_maker=maker,
        decision_maker_basis=maker_basis if maker is not None else None,
        owner=owner,
        owner_basis=_basis(record, "owner_basis") if owner is not None else None,
        due=due,
        due_basis=_basis(record, "due_basis") if due is not None else None,
        due_text=_text(record, "due_text") if due is not None else "",
    )


def without_extractor(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """`record` with an empty decision maker and no maker basis or ref, when its maker is
    the extractor as `read_people` reads it (the ref's name, else the stored name); None
    when it is not. The record's other keys stay as stored."""
    maker = _ref(record, "decision_maker")
    if maker is None or maker.name != MINING_PROCESS:
        return None
    return {**record, "decision_maker": ""} | {k: None for k in _MAKER_EXTRAS if k in record}


def served_record(
    schema_name: str, record: dict[str, Any], states: Mapping[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """A stored record and its field states as a record read serves them. A decision whose
    maker is the extractor serves `without_extractor`'s record, each of those fields that
    held a value `absent`: what `read_people` serves, and what the maker backfill stores.
    Any other record is served as stored."""
    cleared = without_extractor(record) if schema_name == SCHEMA_NAME else None
    if cleared is None:
        return record, dict(states)
    fields = ("decision_maker", *_MAKER_EXTRAS)
    return cleared, dict(states) | {f: "absent" for f in fields if states.get(f) == "value"}


def _ref_json(ref: PersonRef) -> str:
    return json.dumps(
        {"group": ref.group, "keys": list(ref.keys), "name": ref.name[:NAME_CHARS]},
        separators=(",", ":"),
        sort_keys=True,
    )


def to_record(people: People) -> dict[str, Any]:
    """The record keys of `people`: a person as its name and its ref's JSON string, a
    basis as stored, the due date in ISO form; an unset field is None, which a record write
    stores as absent."""
    out: dict[str, Any] = {}
    for field, ref, basis in (
        ("decision_maker", people.decision_maker, people.decision_maker_basis),
        ("owner", people.owner, people.owner_basis),
    ):
        out[field] = ref.name[:NAME_CHARS] if ref is not None else None
        out[f"{field}_ref"] = _ref_json(ref) if ref is not None else None
        out[f"{field}_basis"] = basis if ref is not None else None
    out["due"] = people.due.isoformat() if people.due is not None else None
    out["due_basis"] = people.due_basis if people.due is not None else None
    out["due_text"] = people.due_text if people.due is not None and people.due_text else None
    return out


def key_tags(person_keys: Sequence[str], prefixes: Sequence[str] = PEOPLE_FAMILY) -> list[str]:
    """The people tags that name `person_keys` in the fields of `prefixes` (`OWNER_TAG`,
    `MAKER_TAG`): prefix by prefix, the keys in their order, each tag once."""
    return list(dict.fromkeys(f"{prefix}{k}" for prefix in prefixes for k in person_keys))


def people_tags(people: People) -> list[str]:
    """The people tags of a decision's memory row: `decision:owner:<key>` per person key of
    its owner, then `decision:maker:<key>` per person key of its decision maker, each once."""
    owner = people.owner.keys if people.owner else ()
    maker = people.decision_maker.keys if people.decision_maker else ()
    return key_tags(owner, (OWNER_TAG,)) + key_tags(maker, (MAKER_TAG,))


def record_basis(
    *, field: str, sent: bool, person_session: bool, supported: bool, maker_is_writer: bool
) -> Basis | None:
    """The basis `decision.record` stores for a people field. A decision maker not sent
    (the writing agent stands in) or equal to the writing principal is `self`; any other
    sent field is `reviewed` from a person's own sign-in session, `stated` when the call's
    evidence states it, else `asserted`. An owner or due date not sent has none, and an
    owner is never `self`."""
    if field == "decision_maker" and (not sent or maker_is_writer):
        return "self"
    if not sent:
        return None
    if person_session:
        return "reviewed"
    return "stated" if supported else "asserted"


_WORD: Final = re.compile(r"[^\W_]+")
# The months' names in calendar order, lower case.
MONTHS: Final = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_DAY: Final = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?")
_YEAR: Final = re.compile(r"\d{4}")


def _words(text: str) -> list[str]:
    return [w.casefold() for w in _WORD.findall(text)]


def names_person(text: str, value: str) -> bool:
    """Whether `text` names the person `value` names: every word of the name, or of an
    email's part before the `@`, is a word of `text`, letter case ignored."""
    wanted = _words(value.partition("@")[0])
    return bool(wanted) and set(wanted) <= set(_words(text))


def _month(word: str) -> int:
    """The month `word` names in full or by its first three letters (`sept` too); 0 for
    none."""
    for i, name in enumerate(MONTHS, start=1):
        if word in (name, name[:3]) or (word == "sept" and i == 9):
            return i
    return 0


def _day(word: str) -> int:
    m = _DAY.fullmatch(word)
    return int(m.group(1)) if m else 0


def says_more(text: str, value: str | date, labels: Collection[str] = ()) -> bool:
    """Whether `text` holds a word beyond those that name `value` (a name's words, or a
    date's month, day, year and the "the" and "of" around them) and the speaker `labels`:
    a quote of the bare name or date, with its speaker's label or without, says nothing
    of it."""
    known = {w for label in labels for w in _words(label)}
    if isinstance(value, date):
        known |= {"the", "of"}
        return any(
            w not in known and not (_month(w) or _day(w) or _YEAR.fullmatch(w))
            for w in _words(text)
        )
    known |= set(_words(value))
    return any(w not in known for w in _words(text))


def states_date(text: str, due: date) -> bool:
    """Whether `text` states the date `due`: in ISO form, or as its month's name beside
    its day ("March 3", "3rd March", "the 3rd of March"), with a year that matches when a
    year follows. A relative date ("next Friday") states none."""
    if due.isoformat() in text:
        return True
    words = _words(text)
    for i, word in enumerate(words):
        if _month(word) != due.month:
            continue
        before = i - 2 if i >= 2 and words[i - 1] == "of" else i - 1
        for j in (before, i + 1):
            if 0 <= j < len(words) and _day(words[j]) == due.day:
                after = max(i, j) + 1
                year = words[after] if after < len(words) else ""
                if not _YEAR.fullmatch(year) or int(year) == due.year:
                    return True
    return False
