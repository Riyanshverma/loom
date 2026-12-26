"""Reading a loom-ontology/1 document for a plan: the terms it states, and each fault at its
line (YAML) or term (JSON) (`ontology_plan_apply.parse`, `ontology_doc.from_mapping`)."""

from __future__ import annotations

import asyncio
import json
import math
import re
import threading
from pathlib import Path
from typing import Any

import pytest
from loom import cli_ontology

from server.core import yaml_shape
from server.core.errors import OverloadedError, ValidationError
from server.identity.app import ontology_plan_apply as opa
from server.identity.domain import ontology_doc

ROOT = Path(__file__).resolve().parents[2]
DOC = """format: loom-ontology/1
scope: {org: acme, namespace: billing}
terms:
  - kind: entity_type
    name: customer
    aliases: [client]
    description: A paying account.
  - kind: relation_verb
    name: member_of
    copy_of: seed
    memory_facts: true
  - kind: attribute
    name: tier
    status: rejected
"""
# A YAML document's head up to its one term's name, at line 4.
HEAD_A = "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: a\n"


async def test_a_document_reads_as_its_terms() -> None:
    doc = await opa.parse(DOC, "yaml")
    assert doc.scope == ("acme", "billing")
    customer = doc.terms[("entity_type", "customer")]
    assert (customer.layer, customer.status, customer.line) == ("own", "accepted", 4)
    assert customer.values == {"aliases": ["client"], "description": "A paying account."}
    assert customer.key_lines["description"] == 7
    member_of = doc.terms[("relation_verb", "member_of")]
    assert (member_of.layer, member_of.memory_facts) == ("copy_of", True)
    assert doc.terms[("attribute", "tier")].status == "retired"


async def test_yaml_and_json_read_alike() -> None:
    data = {
        "format": "loom-ontology/1",
        "terms": [{"kind": "entity_type", "name": "customer", "aliases": ["client"]}],
    }
    from_json = await opa.parse(json.dumps(data), "json")
    from_yaml = await opa.parse(DOC, "yaml")
    key = ("entity_type", "customer")
    assert from_json.scope is None
    assert from_json.terms[key].values["aliases"] == from_yaml.terms[key].values["aliases"]
    assert from_json.terms[key].place == "term 1"


async def _fault(text: str, fmt: ontology_doc.DocumentFormat = "yaml") -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        await opa.parse(text, fmt)
    assert caught.value.extra["reason"] == "document_invalid"
    return caught.value


@pytest.mark.parametrize(
    ("text", "message", "line"),
    [
        (
            "format: loom-ontology/2\nterms: []\n",
            'Not applied: format: format must be loom-ontology/1, got "loom-ontology/2"',
            None,
        ),
        (
            "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: a\n    colour: red\n",
            "Not applied: line 5: colour is not a key of a term",
            5,
        ),
        (
            "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: a\n"
            "  - kind: entity_type\n    name: a\n",
            "Not applied: line 6: entity_type/a is listed twice, first at line 3",
            6,
        ),
        (
            "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: a\n    follow: seed\n",
            "Not applied: line 5: follow: seed is set only on a seed relation, and a is none",
            5,
        ),
        (
            "format: loom-ontology/1\nterms:\n  - kind: relation_verb\n    name: member_of\n"
            "    follow: seed\n    status: retired\n",
            "Not applied: line 6: a seed relation is hidden, never retired: write hide: seed",
            6,
        ),
    ],
)
async def test_a_yaml_fault_names_its_line(text: str, message: str, line: int | None) -> None:
    fault = await _fault(text)
    assert (fault.message, fault.extra["line"]) == (message, line)


async def test_a_fault_names_the_document_it_is_in() -> None:
    """Fails when a base's fault reads as the file's: a client would mark its line in the
    file's text."""
    text = "format: loom-ontology/1\nterms:\n  - kind: entity_type\n    name: a\n    colour: red\n"
    assert (await _fault(text)).extra["document"] == "file"
    with pytest.raises(ValidationError) as caught:
        await opa.parse(text, "yaml", base=True)
    fault = caught.value
    assert (fault.message, fault.extra["line"], fault.extra["document"]) == (
        "Not applied: the base, line 5: colour is not a key of a term",
        5,
        "base",
    )


async def test_a_json_fault_names_its_term() -> None:
    doc = {
        "format": "loom-ontology/1",
        "terms": [{"kind": "entity_type", "name": "a"}, {"kind": "x", "name": "b"}],
    }
    fault = await _fault(json.dumps(doc), "json")
    assert fault.message.startswith("Not applied: term 2: kind must be entity_type")
    assert fault.extra["line"] is None


async def test_a_json_key_written_twice_is_refused() -> None:
    fault = await _fault('{"format": "loom-ontology/1", "terms": [], "terms": []}', "json")
    assert (
        fault.message == "Not applied: the document: the key terms is written twice in one mapping"
    )


# What each document past the bound is told to do: a file is split into parts, and a base
# holds only the earlier terms its file holds.
_SPLIT = "split it into parts of at most {limit} and apply each without prune, or each with its own base."
_CUT = "send as base only the earlier version's terms this file holds."


@pytest.mark.parametrize(("base", "what"), [(False, "file"), (True, "base")])
async def test_a_document_past_the_bound_is_refused_before_it_is_read(
    base: bool, what: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        await opa.parse("#" * (ontology_doc.MAX_BYTES + 1), "yaml", base=base)
    assert caught.value.extra["reason"] == "document_too_large"
    assert caught.value.extra["limit"] == ontology_doc.MAX_BYTES
    assert caught.value.extra["document"] == what
    said = "the base" if base else "the file"
    # rounded up: one byte past 2 MiB never reads as 2.0
    told = _CUT if base else _SPLIT.format(limit="2 MiB")
    assert caught.value.message == (
        f"Not applied: {said} is 2.1 MiB, past the 2 MiB a plan reads; {told}"
    )


@pytest.mark.parametrize("base", [False, True])
async def test_the_refusal_states_the_bound_it_reads(
    base: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ontology_doc, "MAX_BYTES", 2**20)
    with pytest.raises(ValidationError) as caught:
        await opa.parse("#" * (2**20 + 1), "yaml", base=base)
    said = "the base" if base else "the file"
    told = _CUT if base else _SPLIT.format(limit="1 MiB")
    assert caught.value.message == (
        f"Not applied: {said} is 1.1 MiB, past the 1 MiB a plan reads; {told}"
    )


def test_each_client_s_copy_of_the_bound_is_the_server_s() -> None:
    """Fails when the bound the CLI or the dashboard compares an export's size with, and
    the dashboard refuses a picked file past, drifts from `MAX_BYTES`."""
    assert cli_ontology.PLAN_MAX_BYTES == ontology_doc.MAX_BYTES
    source = (ROOT / "frontend/src/views/structure/planLimit.ts").read_text(encoding="utf-8")
    stated = re.search(r"^export const PLAN_MAX_BYTES = ([\d *]+);$", source, re.MULTILINE)
    assert stated is not None
    assert math.prod(int(n) for n in stated[1].split("*")) == ontology_doc.MAX_BYTES


async def test_a_yaml_parse_waits_for_the_slot_then_is_told_to_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(opa, "PARSE_WAIT_S", 0.01)
    await opa.PARSE_SLOT.acquire()
    try:
        with pytest.raises(OverloadedError) as caught:
            await opa.parse(DOC, "yaml")
        # JSON takes no slot
        await opa.parse('{"format": "loom-ontology/1"}', "json")
    finally:
        opa.PARSE_SLOT.release()
    assert (caught.value.extra["reason"], caught.value.extra["retry_after_s"]) == ("parse_busy", 2)


def _json_doc(*terms: dict[str, Any]) -> str:
    return json.dumps({"format": "loom-ontology/1", "terms": list(terms)})


@pytest.mark.parametrize(
    ("term", "message"),
    [
        (
            {"kind": ["entity_type"], "name": "a"},
            "Not applied: term 1: kind must be entity_type, relation_verb or attribute, got a list",
        ),
        (
            {"kind": "entity_type", "name": "a", "status": {"a": 1}},
            "Not applied: term 1: status must be accepted, pending or retired, got a mapping",
        ),
        (
            {"kind": "entity_type", "name": "a", "meta": {"sha256": []}},
            "Not applied: term 1: meta's sha256 must be 64 hex characters",
        ),
    ],
)
async def test_a_key_of_another_type_is_refused_at_its_term(
    term: dict[str, Any], message: str
) -> None:
    """Fails when a value of another type reaches a lookup or is read as text: a list or a
    mapping is unhashable, and the TypeError answers 500, on a viewer's plan too; an empty
    list as meta's sha256 read as the digest "[]"."""
    assert (await _fault(_json_doc(term), "json")).message == message


async def test_a_null_meta_sha256_reads_as_none_written() -> None:
    doc = await opa.parse(
        _json_doc({"kind": "entity_type", "name": "a", "meta": {"sha256": None}}), "json"
    )
    assert doc.terms[("entity_type", "a")].meta_sha256 == ""


@pytest.mark.parametrize(
    ("refs", "said"),
    [
        (5, "code_refs must be a list, got a number"),
        (True, "code_refs must be a list, got a boolean"),
        ("models/customer.py", "code_refs must be a list, got text"),
        ([1], "code_refs[0] must be text, got a number"),
    ],
)
async def test_code_refs_of_another_type_are_refused_at_their_line(refs: Any, said: str) -> None:
    """Fails when the refs are iterated before their type is checked: a number raises a
    TypeError (500), and text is read as one ref per character."""
    text = HEAD_A + f"    code_refs: {json.dumps(refs)}\n"
    term = (await opa.parse(text, "yaml")).terms[("entity_type", "a")]
    with pytest.raises(ontology_doc.DocumentInvalid) as caught:
        opa.file_entry("acme", "eng", term, {})
    assert (caught.value.place, caught.value.text) == ("line 5", said)


@pytest.mark.parametrize("depth", [ontology_doc.DEPTH_MAX, 100_000])
async def test_json_nested_past_the_bound_is_refused_as_yaml_is(depth: int) -> None:
    """Fails when JSON reads deeper than YAML does: a document YAML refuses would apply as
    JSON, and one deep enough raises RecursionError (500)."""
    nested = "[" * depth + "]" * depth
    fault = await _fault('{"format": "loom-ontology/1", "terms": ' + nested + "}", "json")
    assert (
        fault.message
        == "Not applied: the document: the document holds nesting deeper than 6 levels"
    )
    fault = await _fault(f"format: loom-ontology/1\nterms: {'[' * 6}{']' * 6}\n")
    assert fault.message == "Not applied: line 2: the document holds nesting deeper than 6 levels"


async def test_a_json_number_past_the_digit_limit_is_refused() -> None:
    """Fails when the loader's plain ValueError for an integer of more digits than Python
    converts escapes as a 500."""
    text = _json_doc({"kind": "entity_type", "name": "a", "cardinality": 0}).replace(
        "0", "1" * 5000
    )
    fault = await _fault(text, "json")
    assert fault.message == (
        "Not applied: the document: the document does not load: a number has too many digits"
    )


async def test_a_cancelled_yaml_parse_holds_the_slot_until_its_thread_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the slot is released as the request stops waiting: its thread keeps
    parsing, and a second parse beside it would hold the interpreter as two do."""
    entered, finish = threading.Event(), threading.Event()
    load = yaml_shape.load_mapping

    def slow(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        finish.wait(5)
        return load(*args, **kwargs)

    monkeypatch.setattr(yaml_shape, "load_mapping", slow)
    parsing = asyncio.create_task(opa.parse(DOC, "yaml"))
    await asyncio.to_thread(entered.wait, 5)
    parsing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await parsing
    assert opa.PARSE_SLOT.locked()
    finish.set()
    for _ in range(500):
        if not opa.PARSE_SLOT.locked():
            break
        await asyncio.sleep(0.01)
    assert not opa.PARSE_SLOT.locked()
