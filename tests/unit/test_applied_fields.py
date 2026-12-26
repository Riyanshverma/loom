"""`APPLIED_FIELDS` names the request fields a client checks the server applied, each
with the answer field that proves it. The table must name real fields, a field of each
bulk entry must name a proof (a server that does not know it drops it unnamed), every
op that takes the document guard must be in it, and every generated SDK carries it."""

from __future__ import annotations

import json
import re
import typing
from collections.abc import Iterator
from pathlib import Path

import pytest
from loom.ops import APPLIED_FIELDS as SDK_APPLIED_FIELDS
from pydantic import BaseModel

from scripts.codegen.common import applied_fields, contract_fields
from server.operations import applied_fields as table
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME

ROOT = Path(__file__).resolve().parents[2]
GUARD = "expected_revision"
# Ops whose `expected_revision` every serving build reads: their guards predate the
# document write guards, so an answer never shows them unapplied.
GUARDED_BY_EVERY_BUILD = frozenset(
    {
        "knowledge.ingest",
        "knowledge.suites.publish",
        "namespace.guide_set",
        "skill.fork",
        "skill.save",
    }
)


def _entry_models(model: type[BaseModel]) -> dict[str, type[BaseModel]]:
    """Each list-of-models request field of `model`, with its item model."""
    return {
        name: arg
        for name, field in model.model_fields.items()
        if typing.get_origin(field.annotation) is list
        for arg in typing.get_args(field.annotation)
        if isinstance(arg, type) and issubclass(arg, BaseModel)
    }


def _guards(model: type[BaseModel]) -> Iterator[tuple[str, str]]:
    """Each guard field of `model`, with the proof field an answer that applied it carries."""
    if GUARD in model.model_fields:
        yield GUARD, "outcome"
    for name, item in _entry_models(model).items():
        if GUARD in item.model_fields:
            yield f"{name}[].{GUARD}", "outcomes"


def test_every_entry_names_real_fields() -> None:
    """Fails when the table names an op the registry does not serve, a request field the
    op's input (or each of its entries) does not have, or a proof its output does not
    answer: the SDKs would then check a field nobody sends, or raise on every answer.
    The generators' table is the server's with the continuation field of every op that
    takes `ReplyResume`, the audience echo of every content read, and the fields of every
    op with a contract (`contract_fields`), after it."""
    generated = applied_fields()
    added = {
        name: fields
        for name, fields in generated.items()
        if fields != table.APPLIED_FIELDS.get(name)
    }

    def appended(name: str) -> set[str]:
        op = OPERATIONS_BY_NAME[name]
        return {"reply_offset", "audience", *(contract_fields(op) if op.contract else ())}

    assert {name: dict(table.APPLIED_FIELDS.get(name, {})) for name in added} == {
        name: {
            k: v
            for k, v in fields.items()
            if k in table.APPLIED_FIELDS.get(name, {}) or k not in appended(name)
        }
        for name, fields in added.items()
    }
    assert all(fields.get("reply_offset", "") == "" for fields in added.values())
    assert list(generated)[: len(table.APPLIED_FIELDS)] == list(table.APPLIED_FIELDS)


def test_every_content_read_checks_its_audience_echo() -> None:
    """Fails when a content read's row lacks the audience, or another op's holds it: a
    client that names an audience to a server a release behind would read an answer kept
    to no audience as one kept to it, or raise on every answer of an op that takes none."""
    from server.operations.content import returns_content

    rows = applied_fields()
    content = {op.name for op in ALL_OPERATIONS if returns_content(op)}
    assert {name for name, fields in rows.items() if "audience" in fields} == content
    assert all(rows[name]["audience"] == "audience" for name in content)
    assert {name for name, fields in SDK_APPLIED_FIELDS.items() if "audience" in fields} == content


@pytest.mark.parametrize(
    ("entry", "names"),
    [
        ({"knowledge.nope": {GUARD: "outcome"}}, "knowledge.nope"),
        ({"knowledge.add": {"expected_revisions": "outcome"}}, "expected_revisions"),
        ({"knowledge.add": {GUARD: "outcomes"}}, "outcomes"),
        ({"knowledge.upsert": {"entries[].expected_revision": "outcome"}}, "entries"),
        ({"knowledge.bulk_add": {"entries[].nope": "outcomes"}}, "entries[].nope"),
    ],
)
def test_a_bad_entry_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch, entry: dict[str, dict[str, str]], names: str
) -> None:
    monkeypatch.setattr(table, "APPLIED_FIELDS", entry)
    with pytest.raises(ValueError, match=re.escape(names)):
        applied_fields()


def test_nested_fields_name_a_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a field of each bulk entry may go without a proof: a server that does
    not know it drops it without naming it in `ignored_args`, so only a missing answer
    field shows it was not applied."""
    monkeypatch.setattr(
        table, "APPLIED_FIELDS", {"knowledge.bulk_add": {"entries[].expected_revision": ""}}
    )
    with pytest.raises(ValueError, match="entries"):
        applied_fields()


def test_every_guarded_op_is_listed() -> None:
    """Fails when an op that takes `expected_revision`, at the top level or on each entry,
    is missing from the table with the proof its answer carries (`outcome`, `outcomes`
    for the entries), unless every serving build reads its guard: a write an older
    replica stored unguarded would then reach the caller as if it were checked. Rows for
    other fields are checked by `test_every_entry_names_real_fields`."""
    guarded = [
        (op.name, field, proof)
        for op in ALL_OPERATIONS
        if op.name not in GUARDED_BY_EVERY_BUILD
        for field, proof in _guards(op.input_model)
    ]
    assert guarded, f"no op takes {GUARD}"
    unlisted = [
        (name, field, proof)
        for name, field, proof in guarded
        if table.APPLIED_FIELDS.get(name, {}).get(field) != proof
    ]
    assert not unlisted, f"list with their proofs in APPLIED_FIELDS: {unlisted}"
    unguarded = [
        op.name
        for op in ALL_OPERATIONS
        if op.name in GUARDED_BY_EVERY_BUILD and GUARD not in op.input_model.model_fields
    ]
    assert not unguarded, f"no longer take {GUARD}: {unguarded}"


def _rows(text: str, row: str, pair: str) -> dict[str, list[tuple[str, str]]]:
    """Each op's row of a generated table, in order: `row` matches an op name and its
    pairs' text, and `pair` matches one field and its proof in that text."""
    return {name: re.findall(pair, pairs) for name, pairs in re.findall(row, text, re.DOTALL)}


def _block(path: str, start: str, end: str) -> str:
    text = (ROOT / path).read_text(encoding="utf-8")
    return text.split(start, 1)[1].split(end, 1)[0]


def test_every_generated_sdk_carries_the_table() -> None:
    """Fails when a generated SDK table drifts from the generators', its rows' order
    included, which is the order of an error's fields (run the generators)."""
    want = {name: list(fields.items()) for name, fields in applied_fields().items()}
    assert {name: list(fields.items()) for name, fields in SDK_APPLIED_FIELDS.items()} == want
    ops_ts = (ROOT / "sdk/typescript/src/generated/ops.ts").read_text(encoding="utf-8")
    in_ts = {
        name: list(json.loads(fields).items())
        for name, fields in re.findall(r'name: "([^"]+)".*?appliedFields: (\{[^}]*\})', ops_ts)
    }
    assert in_ts == want
    pair = r'"([^"]*)"\s*(?:=>|,)\s*"([^"]*)"'
    ruby = _block(
        "sdk/ruby/lib/clickhouse/loom/generated/ops.rb", "APPLIED_FIELDS = {\n", "\n      }.freeze"
    )
    assert _rows(ruby, r'"([^"]+)" => \{(.*?)\}\.freeze', pair) == want
    rust = _block(
        "sdk/rust/src/wire_models.rs",
        "pub(crate) const APPLIED_FIELDS: &[(&str, &[(&str, &str)])] = &[",
        "\n];",
    )
    assert _rows(rust, r'\(\s*"([^"]+)",\s*&\[(.*?)\],?\s*\)', pair) == want
    go = _block(
        "sdk/go/client.gen.go", "var appliedFieldOperations = map[string][]appliedField{", "\n}"
    )
    assert _rows(go, r'"([^"]+)":\s*\{(\{.*?\})\},', pair) == want


def test_a_slack_source_s_attestation_and_window_are_checked() -> None:
    """An older server answers a Slack add or update without the attestation applied:
    both SDKs must raise rather than report a channel added with its members untold."""
    assert {"members_notified", "backfill_days"} <= set(
        table.APPLIED_FIELDS["knowledge.source.add"]
    )
    assert {"members_notified", "read_again", "optout_reaction"} <= set(
        table.APPLIED_FIELDS["knowledge.source.update"]
    )
    for op in ("knowledge.source.add", "knowledge.source.update"):
        assert SDK_APPLIED_FIELDS[op] == applied_fields()[op]


def test_a_recording_source_s_new_config_is_checked() -> None:
    """An older server stores a source update without `config`: the people it reads would
    stay as they were while the caller reads the change as applied."""
    assert "config" in table.APPLIED_FIELDS["knowledge.source.update"]
    assert "config" in SDK_APPLIED_FIELDS["knowledge.source.update"]


def test_a_dry_run_of_an_assignment_is_checked() -> None:
    """A server without `dry_run` on `stewardship.assign` stores the assignment a dry run
    asks it to judge: every SDK must raise rather than report it as one that was not
    stored. `dry_run` in the answer is the proof, which only a server that read the
    field sends."""
    assert table.APPLIED_FIELDS["stewardship.assign"] == {"dry_run": "dry_run"}
    assert SDK_APPLIED_FIELDS["stewardship.assign"]["dry_run"] == "dry_run"
