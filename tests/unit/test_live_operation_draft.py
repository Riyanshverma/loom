"""A proposed live operation is a private review candidate, written without a model call:
its row names the live source and the people who ran the shape, its value holds the
parameterised statement and never a literal of a record, and its operation is one a spec
takes, with a title and description the card lint passes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.core import leases
from server.knowledge.app import catalog_admin
from server.knowledge.domain import catalog_card as card
from server.live.app import proven
from server.live.domain.proven import ProvenParam, draft_rationale, proposed_operation
from server.live.domain.spec import LiveOperationIn
from server.live.store.proven import ShapeCount
from server.memory.app import definition_drafts
from server.memory.domain.definitions import LIVE_OPERATION_DRAFT_KIND, PRIVATE_CANDIDATE_KINDS
from tests.unit.test_live_promotion_pass import SHAPE, _row, example

LITERALS = ("checkout-eu", 4242, 0.75)


def _example() -> Any:
    return example(
        statement="SELECT service, count() AS n FROM db.events WHERE service = {p1:String} "
        "AND shard = {p2:UInt64} AND ratio > {p3:Float64} AND delta < {p4:Int64} "
        "GROUP BY service",
        params=[
            ProvenParam(name="p1", type="String"),
            ProvenParam(name="p2", type="UInt64"),
            ProvenParam(name="p3", type="Float64"),
            ProvenParam(name="p4", type="Int64"),
        ],
        example={"p1": LITERALS[0], "p2": LITERALS[1], "p3": LITERALS[2], "p4": -3},
    )


def _value() -> dict[str, Any]:
    return proven.draft_value(
        _row(), ShapeCount(SHAPE, runs=12, principals=4), _example(), window_days=14
    )


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, dict[str, Any]]]:
    rows: dict[str, dict[str, Any]] = {}

    async def find(org: str, ns: str, cid: str) -> dict[str, Any] | None:
        return rows.get(cid)

    async def persist(row: dict[str, Any], **_: Any) -> None:
        rows[row["candidate_id"]] = row

    @asynccontextmanager
    async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
        assert name.startswith("definition.review/acme/team/")
        yield True

    monkeypatch.setattr(definition_drafts.pg, "enabled", lambda: False)
    monkeypatch.setattr(definition_drafts.learnings, "find_candidate", find)
    monkeypatch.setattr(definition_drafts.definition_queue, "persist", persist)
    monkeypatch.setattr(leases, "holding", holding)
    yield rows


def test_a_proposed_live_operation_is_a_private_candidate() -> None:
    assert LIVE_OPERATION_DRAFT_KIND in PRIVATE_CANDIDATE_KINDS


async def test_the_draft_row_names_the_live_source_and_its_people(
    queue: dict[str, dict[str, Any]],
) -> None:
    resource = f"src-events/{SHAPE}"
    written = await definition_drafts.propose_operation(
        "acme",
        "team",
        resource_id=resource,
        value=_value(),
        supporters=4,
        rationale=draft_rationale(12, 4, 14),
    )
    cid = definition_drafts.candidate_id("acme", "team", LIVE_OPERATION_DRAFT_KIND, resource)
    row = queue[cid]
    assert written is True
    assert (row["source_kind"], row["memory_type"]) == (LIVE_OPERATION_DRAFT_KIND,) * 2
    assert row["memory_key"] == f"live_operation/{resource}"
    assert row["source_resource_id"] == resource
    assert (row["supporter_count"], row["supporters"], row["agent"]) == (4, [], "")
    assert (row["status"], row["decided_by"], row["decided_at"]) == ("pending", "", None)
    assert row["rationale"] == "Run 12 times by 4 people in 14 days."
    assert json.loads(row["proposed_value"]) == _value()
    # A repeat finds the claimed id and writes nothing.
    again = await definition_drafts.propose_operation(
        "acme", "team", resource_id=resource, value={}, supporters=9, rationale=""
    )
    assert again is False and queue[cid] is row


def test_a_namespace_holding_a_slash_names_its_live_source_by_the_last_part() -> None:
    """Fails when a draft of a live source in a namespace whose name holds `/` is read as
    naming another source: no draft of it could be approved."""
    value = {**_value(), "registration": "team/a/events"}
    row = {"proposed_value": json.dumps(value)}
    assert proven._proposed(row)[1:] == ("events", value["operation"]["id"])


def test_the_candidate_id_is_the_live_source_and_shape_alone() -> None:
    def cid(resource: str) -> str:
        return definition_drafts.candidate_id("acme", "team", LIVE_OPERATION_DRAFT_KIND, resource)

    assert cid(f"src-events/{SHAPE}") == cid(f"src-events/{SHAPE}")
    assert cid(f"src-events/{SHAPE}") != cid(f"src-other/{SHAPE}")


def _scalars(value: Any) -> Iterator[Any]:
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _scalars(v)
    elif isinstance(value, list):
        for v in value:
            yield from _scalars(v)
    else:
        yield value


def test_the_draft_holds_no_literal_of_a_record() -> None:
    value = _value()
    found = list(_scalars(value))
    assert not set(LITERALS) & set(found)
    assert not any(isinstance(s, str) and LITERALS[0] in s for s in found)
    assert "golden_params" not in value["operation"]


def test_each_parameter_takes_the_type_its_placeholder_binds() -> None:
    op = _value()["operation"]
    assert op["params"] == [
        {"name": "p1", "type": "string", "required": True},
        {"name": "p2", "type": "int", "required": True},
        {"name": "p3", "type": "float", "required": True},
        {"name": "p4", "type": "int", "required": True},
    ]
    assert op["columns"] == [{"name": "service", "type": "String"}, {"name": "n", "type": "UInt64"}]
    assert op["sql"] == _example().statement and op["kind"] == "query"


def test_the_operation_is_one_a_spec_takes_with_a_cut_title() -> None:
    tables = [f"warehouse.table_{i:02}" for i in range(30)]
    op = proposed_operation(example(tables=tables), SHAPE, runs=3, principals=1)
    parsed = LiveOperationIn.model_validate({**op, "golden_params": {"p1": "x"}})
    assert parsed.id == f"proven_{SHAPE}"
    assert len(parsed.title) == 120 and parsed.title.endswith("…")
    assert parsed.title.startswith("Proven query over warehouse.table_00, warehouse.table_01")
    assert parsed.description == (
        "A statement shape kept from cited answers, run 3 times by 1 person."
    )


def test_a_shape_no_spec_takes_has_no_draft_value() -> None:
    shape = ShapeCount(SHAPE, runs=12, principals=4)
    with pytest.raises(PydanticValidationError):
        proven.draft_value(_row(), shape, example(columns=[]), window_days=14)


async def test_a_shape_no_spec_takes_is_recorded_decided_and_holding_nothing(
    queue: dict[str, dict[str, Any]],
) -> None:
    """Fails when the record of an unproposable shape is pending, holds a value a review
    could approve, or is written again by a later pass."""
    resource = f"src-events/{SHAPE}"
    written = await definition_drafts.record_unproposable(
        "acme",
        "team",
        resource_id=resource,
        supporters=4,
        rationale=draft_rationale(12, 4, 14),
        reason="no spec takes the operation of this statement shape (too_short)",
    )
    cid = definition_drafts.candidate_id("acme", "team", LIVE_OPERATION_DRAFT_KIND, resource)
    row = queue[cid]
    assert written is True
    assert (row["source_kind"], row["source_resource_id"]) == (LIVE_OPERATION_DRAFT_KIND, resource)
    assert (row["status"], row["proposed_value"], row["decided_by"]) == ("rejected", "", "")
    assert row["decided_at"] == row["proposed_at"] is not None
    assert row["decision_reason"].endswith("(too_short)")
    # Neither a repeat nor a proposal of the same shape writes again.
    for again in (
        definition_drafts.record_unproposable(
            "acme", "team", resource_id=resource, supporters=4, rationale="", reason="again"
        ),
        definition_drafts.propose_operation(
            "acme", "team", resource_id=resource, value=_value(), supporters=4, rationale=""
        ),
    ):
        assert await again is False and queue[cid] is row


def test_the_title_description_and_tags_pass_the_card_lint() -> None:
    op = _value()["operation"]
    names, phrases = catalog_admin.registry_names(), catalog_admin.phrases()
    found = [
        *card.lint(
            op["title"],
            field="title",
            max_chars=card.DESCRIPTION_MAX,
            origins=(),
            registry_names=names,
            phrases=phrases,
        ),
        *card.lint(
            op["description"],
            field="description",
            max_chars=card.DESCRIPTION_MAX,
            origins=(),
            registry_names=names,
            phrases=phrases,
        ),
        *card.check_tags(op["tags"], field="tags"),
    ]
    assert card.refusing(found) == []
