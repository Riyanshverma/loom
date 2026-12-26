"""A decision's people fields: how a read serves them from a stored record, the record keys
they are stored as, and the people tags of the decision's memory row."""

from __future__ import annotations

import json
from datetime import date

import pytest

from server.memory.domain import decision_people as dp
from server.memory.domain.decision_people import People, PersonRef
from server.memory.domain.decision_schema import SCHEMA_FIELDS, SCHEMA_NAME

WRITER = "planner"


def test_each_people_field_and_its_basis_is_a_record_key() -> None:
    names = {f["name"] for f in SCHEMA_FIELDS}
    assert {n for f in dp.PEOPLE_FIELDS for n in (f, f"{f}_basis")} <= names


def test_the_extractor_as_decision_maker_reads_as_no_one() -> None:
    record = {"decision_maker": dp.MINING_PROCESS, "decision_maker_basis": "stated"}
    people = dp.read_people(record, writer_agent=dp.MINING_PROCESS)
    assert (people.decision_maker, people.decision_maker_basis) == (None, None)


def test_only_the_extractor_as_maker_is_emptied_with_its_basis_and_ref() -> None:
    held = {
        "outcome": "Weekly releases",
        "decision_maker": dp.MINING_PROCESS,
        "decision_maker_basis": "self",
        "decision_maker_ref": '{"name":"loom-decisions"}',
    }
    assert dp.without_extractor(held) == {
        "outcome": "Weekly releases",
        "decision_maker": "",
        "decision_maker_basis": None,
        "decision_maker_ref": None,
    }
    # A record an older build wrote holds no basis or ref key, and gains none.
    older = {"outcome": "Weekly releases", "decision_maker": f" {dp.MINING_PROCESS} "}
    assert dp.without_extractor(older) == {"outcome": "Weekly releases", "decision_maker": ""}
    for maker in ("planner", "", "Dana Reyes", None):
        assert dp.without_extractor({"decision_maker": maker}) is None
    assert dp.without_extractor({"outcome": "Weekly releases"}) is None


@pytest.mark.parametrize(
    ("text", "ref", "emptied"),
    [
        (dp.MINING_PROCESS, '{"name":"Dana Reyes"}', False),
        ("Dana Reyes", json.dumps({"name": dp.MINING_PROCESS}), True),
        (dp.MINING_PROCESS, "not json", True),
    ],
    ids=["ref-names-a-person", "ref-names-the-extractor", "unreadable-ref"],
)
def test_the_maker_is_emptied_by_the_name_read_people_serves(
    text: str, ref: str, emptied: bool
) -> None:
    """Fails when the record reads and the decision reads disagree on a maker whose stored
    name and ref differ: the ref's name wins in both, else the stored name."""
    record = {"decision_maker": text, "decision_maker_ref": ref}
    served = dp.read_people(record, writer_agent=WRITER).decision_maker
    assert (served is None) is emptied
    assert (dp.without_extractor(record) is not None) is emptied


def test_a_record_read_serves_the_extractor_as_maker_empty_as_the_backfill_stores_it() -> None:
    """Fails when a record read serves a decision that names the extractor as its maker
    otherwise than the maker backfill stores it, or touches any other record."""
    record = {"outcome": "Weekly releases", "decision_maker": dp.MINING_PROCESS}
    states = {"outcome": "value", "decision_maker": "value", "decision_maker_basis": "unknown"}
    served, held = dp.served_record(SCHEMA_NAME, record, states)
    assert served == dp.without_extractor(record)
    assert held == {
        "outcome": "value",
        "decision_maker": "absent",
        "decision_maker_basis": "unknown",
    }
    assert record["decision_maker"] == dp.MINING_PROCESS  # the stored record is not changed
    assert dp.served_record("incident", record, states) == (record, states)
    named = {"decision_maker": "Dana Reyes"}
    assert dp.served_record(SCHEMA_NAME, named, {"decision_maker": "value"}) == (
        named,
        {"decision_maker": "value"},
    )


def test_the_writing_agent_with_no_stored_basis_reads_self() -> None:
    people = dp.read_people({"decision_maker": WRITER}, writer_agent=WRITER)
    assert people.decision_maker == PersonRef(WRITER)
    assert people.decision_maker_basis == "self"
    # Another writer's name with no basis stays without one.
    other = dp.read_people({"decision_maker": "Ana"}, writer_agent=WRITER)
    assert (other.decision_maker, other.decision_maker_basis) == (PersonRef("Ana"), None)


def test_a_stored_basis_is_served_as_stored() -> None:
    record = {
        "decision_maker": WRITER,
        "decision_maker_basis": "reviewed",
        "owner": "Ana",
        "owner_basis": "asserted",
        "due": "2031-04-02",
        "due_basis": "stated",
        "due_text": "early April",
    }
    people = dp.read_people(record, writer_agent=WRITER)
    assert people == People(
        decision_maker=PersonRef(WRITER),
        decision_maker_basis="reviewed",
        owner=PersonRef("Ana"),
        owner_basis="asserted",
        due=date(2031, 4, 2),
        due_basis="stated",
        due_text="early April",
    )


@pytest.mark.parametrize("basis", ["", "guessed", "Stated", None, 3])
def test_a_basis_outside_the_set_reads_as_none(basis: object) -> None:
    people = dp.read_people({"owner": "Ana", "owner_basis": basis}, writer_agent=WRITER)
    assert people.owner_basis is None


@pytest.mark.parametrize(
    "ref",
    ["{not json", "[]", '"Ana"', '{"keys": ["k1"]}', '{"name": "  "}', "null", ""],
)
def test_an_unreadable_ref_reads_as_the_name_with_no_keys(ref: str) -> None:
    people = dp.read_people({"owner": "Ana", "owner_ref": ref}, writer_agent=WRITER)
    assert people.owner == PersonRef("Ana")


def test_a_ref_is_read_from_its_json_string() -> None:
    ref = json.dumps({"name": "Platform team", "keys": ["k1", "", 7], "group": "group:platform"})
    people = dp.read_people({"owner": "Platform team", "owner_ref": ref}, writer_agent=WRITER)
    assert people.owner == PersonRef("Platform team", ("k1",), "group:platform")


def test_an_unreadable_due_date_reads_as_none_with_its_basis_and_words() -> None:
    record = {"due": "next week", "due_basis": "stated", "due_text": "next week"}
    people = dp.read_people(record, writer_agent=WRITER)
    assert (people.due, people.due_basis, people.due_text) == (None, None, "")


def test_to_record_round_trips_through_json_strings() -> None:
    people = People(
        decision_maker=PersonRef("Ana", ("k1", "k2")),
        decision_maker_basis="reviewed",
        owner=PersonRef("Platform team", (), "group:platform"),
        owner_basis="field",
        due=date(2031, 4, 2),
        due_basis="stated",
        due_text="by April 2",
    )
    record = dp.to_record(people)
    assert record["owner_ref"] == '{"group":"group:platform","keys":[],"name":"Platform team"}'
    assert all(isinstance(v, str) for v in record.values())
    stored = json.loads(json.dumps(record))
    assert dp.read_people(stored, writer_agent=WRITER) == people


def test_to_record_writes_none_for_every_unset_field() -> None:
    record = dp.to_record(People())
    assert set(record) == {
        "decision_maker",
        "decision_maker_ref",
        "decision_maker_basis",
        "owner",
        "owner_ref",
        "owner_basis",
        "due",
        "due_basis",
        "due_text",
    }
    assert set(record.values()) == {None}


def test_people_tags_name_each_key_once_owner_first() -> None:
    people = People(
        decision_maker=PersonRef("Ana", ("k1", "k2")),
        owner=PersonRef("Ana", ("k2", "k1", "k2")),
    )
    assert dp.people_tags(people) == [
        "decision:owner:k2",
        "decision:owner:k1",
        "decision:maker:k1",
        "decision:maker:k2",
    ]
    assert dp.people_tags(People(owner=PersonRef("Ana"))) == []


def test_key_tags_name_each_key_once_in_each_field_asked() -> None:
    assert dp.key_tags(["k1", "k2", "k1"]) == [
        "decision:owner:k1",
        "decision:owner:k2",
        "decision:maker:k1",
        "decision:maker:k2",
    ]
    assert dp.key_tags(["k1"], ("decision:maker:",)) == ["decision:maker:k1"]


@pytest.mark.parametrize(
    ("field", "sent", "person", "supported", "writer", "basis"),
    [
        # A decision maker left out, or equal to the writer, is the writer itself.
        ("decision_maker", False, False, False, False, "self"),
        ("decision_maker", False, True, True, False, "self"),
        ("decision_maker", True, True, True, True, "self"),
        ("decision_maker", True, True, False, False, "reviewed"),
        ("decision_maker", True, False, True, False, "stated"),
        ("decision_maker", True, False, False, False, "asserted"),
        # An owner is never self, and one not sent has no basis.
        ("owner", True, False, False, True, "asserted"),
        ("owner", True, True, False, False, "reviewed"),
        ("owner", True, False, True, False, "stated"),
        ("owner", False, True, True, True, None),
        ("due", True, False, True, False, "stated"),
        ("due", False, False, False, False, None),
    ],
)
def test_record_basis(
    field: str, sent: bool, person: bool, supported: bool, writer: bool, basis: str | None
) -> None:
    got = dp.record_basis(
        field=field,
        sent=sent,
        person_session=person,
        supported=supported,
        maker_is_writer=writer,
    )
    assert got == basis


@pytest.mark.parametrize(
    ("text", "value", "names"),
    [
        ("Ana Ruiz: I'll own the rollout", "Ana Ruiz", True),
        ("ana ruiz will own the rollout", "Ana Ruiz", True),
        ("Ana will own the rollout", "Ana Ruiz", False),
        ("Ruiz, Ana owns it", "ana.ruiz@example.com", True),
        ("Bob owns it", "ana@example.com", False),
        ("Anabel owns it", "Ana", False),
        ("anything", "", False),
    ],
)
def test_names_person_needs_every_word_of_the_name(text: str, value: str, names: bool) -> None:
    assert dp.names_person(text, value) is names


@pytest.mark.parametrize(
    ("text", "states"),
    [
        ("We ship on 2031-04-02.", True),
        ("Done by April 2", True),
        ("Done by Apr 2nd, 2031", True),
        ("Done by 2 April 2031", True),
        ("by the 2nd of April", True),
        ("Done by April 2, 2030", False),
        ("Done by April 3", False),
        ("Done by March 2", False),
        ("Done next Friday", False),
    ],
)
def test_states_date_reads_iso_and_month_name_forms(text: str, states: bool) -> None:
    assert dp.states_date(text, date(2031, 4, 2)) is states


@pytest.mark.parametrize(
    ("text", "value", "labels", "more"),
    [
        ("Ana Ruiz owns the rollout", "Ana Ruiz", (), True),
        ("Ana Ruiz", "Ana Ruiz", (), False),
        ("Ana Ruiz: Ana Ruiz", "Ana Ruiz", ("Ana Ruiz",), False),
        ("Bob Lee: Ana Ruiz", "Ana Ruiz", ("Bob Lee", "Ana Ruiz"), False),
        ("Bob Lee: Ana Ruiz will", "Ana Ruiz", ("Bob Lee",), True),
        ("ana@example.com", "ana@example.com", (), False),
        ("the 2nd of April, 2031", date(2031, 4, 2), (), False),
        ("2031-04-02", date(2031, 4, 2), (), False),
        ("Bob Lee: April 2nd", date(2031, 4, 2), ("Bob Lee",), False),
        ("it is done by April 2", date(2031, 4, 2), (), True),
    ],
)
def test_says_more_needs_a_word_beyond_the_value_and_the_speakers(
    text: str, value: str | date, labels: tuple[str, ...], more: bool
) -> None:
    """Fails when a quote of the bare name or date, with a speaker's label or without,
    counts as words that state it."""
    assert dp.says_more(text, value, labels) is more
