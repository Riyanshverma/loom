"""The generated applied-fields table holds every field of an op with a contract.

A server a release behind names a field of a pinned op it does not know in `ignored_args`,
so every SDK, which copies `scripts.codegen.common.applied_fields()`, raises its
not-applied error for it. The identity and transport keys, which `ignored_args` never
names, a deprecated field, which a server accepts and may name while it goes, and a field
of `UNCHECKED_CONTRACT_FIELDS`, whose loss changes only when the answer returns or which a
current server names for a reason the caller cannot see in its own request, are left out;
an explicit proof of `server/operations/applied_fields.py` wins.
"""

from __future__ import annotations

import dataclasses

import pytest
from pydantic import Field

from scripts.codegen.common import applied_fields, contract_fields
from server.memory.api.models_loom_search import SearchInput
from server.operations import applied_fields as server_table
from server.operations.applied_fields import APPLIED_FIELDS, UNCHECKED_CONTRACT_FIELDS
from server.operations.arguments import CARRIED_KEYS
from server.operations.content import returns_content
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.reply_shape import ReplyResume

PINNED = [op for op in ALL_OPERATIONS if op.contract]


def test_a_pinned_op_has_every_field_with_no_proof() -> None:
    row = applied_fields()["search.query"]
    assert row["snippet_chars"] == ""
    assert row["query"] == ""
    assert not {"org", "namespace", "agent", "explain"} & row.keys()


def test_every_pinned_field_is_in_the_table_and_an_explicit_proof_wins() -> None:
    table = applied_fields()
    assert PINNED
    for op in PINNED:
        row, explicit = table[op.name], APPLIED_FIELDS.get(op.name, {})
        unchecked = UNCHECKED_CONTRACT_FIELDS.get(op.name, {}).keys()
        assert set(contract_fields(op)) - unchecked <= row.keys(), op.name
        assert not unchecked & row.keys(), op.name
        # An explicit row may name a key its handler names itself (knowledge.get's `explain`).
        assert not CARRIED_KEYS & (row.keys() - explicit.keys()), op.name
        for field, proof in explicit.items():
            assert row[field] == proof, (op.name, field)
    assert table["knowledge.get"]["items"] == "items"
    assert table["search.query"]["audience"] == "audience"


def test_the_rows_keep_their_order_and_add_the_contract_fields_after() -> None:
    """An explicit row keeps its order, so a not-applied error names its fields as before;
    the contract fields follow, sorted."""
    row = list(applied_fields()["search.query"])
    explicit = list(APPLIED_FIELDS["search.query"])
    assert row[: len(explicit)] == explicit
    added = [f for f in row if f not in APPLIED_FIELDS["search.query"] and f != "audience"]
    assert added == sorted(added)


def test_an_unpinned_op_keeps_its_explicit_row() -> None:
    """An op with no contract gets its row and, after it, only the continuation field and
    the audience echo where they apply: `memory.list` has no row and gets both."""
    table = applied_fields()
    for op in ALL_OPERATIONS:
        if op.contract:
            continue
        expected = dict(APPLIED_FIELDS.get(op.name, {}))
        if issubclass(op.input_model, ReplyResume):
            expected["reply_offset"] = ""
        if returns_content(op):
            expected["audience"] = "audience"
        assert table.get(op.name, {}) == expected, op.name
    assert table["memory.list"] == {"reply_offset": "", "audience": "audience"}


def test_a_field_that_only_waits_is_left_unchecked() -> None:
    """The SDK tools send `wait_for_verdict` on every remember: a server that does not know
    it stores the memory and names it, and the call must not raise."""
    assert "wait_for_verdict" in contract_fields(OPERATIONS_BY_NAME["memory.set"])
    assert "wait_for_verdict" not in applied_fields()["memory.set"]


def test_a_field_a_current_server_names_for_role_is_left_unchecked() -> None:
    """`knowledge.catalog` names `lint` for a caller who is no admin of a namespace it read:
    the call must not raise, so `loom sources catalog --lint` can say why no finding shows."""
    assert "lint" in contract_fields(OPERATIONS_BY_NAME["knowledge.catalog"])
    assert "lint" not in applied_fields()["knowledge.catalog"]


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        ({"memory.list": {"prefix": "why"}}, "memory.list is no op with a contract"),
        ({"memory.set": {"agent": "why"}}, "memory.set has no contract field agent"),
        ({"memory.set": {"labels": "why"}}, "APPLIED_FIELDS checks memory.set labels"),
        ({"memory.set": {"wait_for_verdict": ""}}, "memory.set wait_for_verdict gives no reason"),
        (
            {"knowledge.catalog": {"cursor": "why"}},
            "APPLIED_FIELDS checks knowledge.catalog cursor",
        ),
    ],
)
def test_an_unchecked_field_is_a_contract_field_no_row_checks_with_a_reason(
    monkeypatch: pytest.MonkeyPatch, entry: dict[str, dict[str, str]], error: str
) -> None:
    monkeypatch.setattr(server_table, "UNCHECKED_CONTRACT_FIELDS", entry)
    with pytest.raises(ValueError, match=f"UNCHECKED_CONTRACT_FIELDS: {error}"):
        applied_fields()


def test_a_deprecated_field_is_left_out() -> None:
    class Going(SearchInput):
        old_option: int | None = Field(default=None, deprecated="use snippet_chars")

    op = dataclasses.replace(OPERATIONS_BY_NAME["search.query"], input_model=Going)
    fields = contract_fields(op)
    assert "old_option" not in fields
    assert "snippet_chars" in fields
    assert list(fields) == sorted(fields)


def test_a_field_is_classified_by_the_name_a_call_sends() -> None:
    """A field aliased to a carried key is left out, and one whose attribute name is a
    carried key is kept under its alias: the check and the row both use the wire name."""

    class Aliased(SearchInput):
        joined_run: str | None = Field(default=None, alias="run_id")
        traffic_class: str | None = Field(default=None, alias="lane")

    op = dataclasses.replace(OPERATIONS_BY_NAME["search.query"], input_model=Aliased)
    fields = contract_fields(op)
    assert "lane" in fields
    assert not {"run_id", "joined_run", "traffic_class"} & set(fields)
