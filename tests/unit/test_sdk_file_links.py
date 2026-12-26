"""A catalog can use a witnessed link to corroborate the other requested endpoint."""

from __future__ import annotations

from typing import Any

import pytest
from loom.file_catalog import FileCatalog, from_files

_HEAD = "f" * 40
_QUESTION = "Where does send_batch use the packet encoder and where is it implemented?"


def _entry(path: str, name: str, *links: list[Any], kind: str = "function") -> dict[str, Any]:
    return {
        "path": path,
        "loc": 6,
        "indexed_commit": _HEAD,
        "declarations": [
            {
                "name": name,
                "qualified_name": path.rsplit(".", 1)[0].replace("/", ".") + "::" + name,
                "kind": kind,
                "start_line": 2,
                "end_line": 4,
                "tier": "treesitter",
            }
        ],
        "links": list(links),
    }


def _catalog(*files: dict[str, Any]) -> FileCatalog:
    result = from_files(
        "org",
        "code-lib",
        {
            "files": list(files),
            "total": len(files),
            "truncated": False,
            "as_of": {"commit": _HEAD, "status": "fresh", "stale": False},
        },
        include_links=True,
    )
    assert result is not None
    return result


def _entries() -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        _entry("lib/send.py", "send_batch", [0, 1, 0, "calls"]),
        _entry("lib/frame.py", "packet_encoder"),
    )


def test_one_named_endpoint_and_a_second_topic_can_identify_a_pair():
    first, second = _entries()
    catalog = _catalog(first, second)
    first["links"][0][1] = -1
    second["declarations"][0]["name"] = "mutated"
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")
    assert not catalog.shortlist(_QUESTION, expected_commit="a" * 40)
    assert catalog.shortlist("send_batch", expected_commit=_HEAD) == ("lib/send.py",)


@pytest.mark.parametrize(
    ("query", "target"),
    [
        ("Trace packet.encoder.send_batch", "packet_encoder"),
        ("Trace packet::encoder::send_batch", "packet_encoder"),
        ("Trace send_batch to packet.encoder.send_batch", "packet_encoder"),
        ("Trace packet.encoder.send_batch to send_batch", "packet_encoder"),
        ("Trace send_batch to packet::encoder::send_batch", "packet_encoder"),
        ("Trace packet::encoder::send_batch to send_batch", "packet_encoder"),
        ("Trace send_batch(packet, encoder)", "packet_encoder"),
        ("Trace send_batch(packet, encoder(load()))", "packet_encoder"),
        ("Trace send_batch(packet, encoder(load())", "packet_encoder"),
        ("Trace send_batch(')', packet, encoder)", "packet_encoder"),
        ("Trace send_batch to the packet encoder it might have called", "packet_encoder"),
        ("Trace send_batch to a packet", "trace_packet"),
        ("Find both send_batch and a packet", "find_packet"),
        ("Which files implement send_batch and a packet?", "packet_files"),
    ],
)
def test_a_qualifier_or_command_word_cannot_confirm_the_other_endpoint(query, target):
    catalog = _catalog(
        _entry("packet/encoder.py", "send_batch", [0, 1, 0, "calls"]),
        _entry("lib/frame.py", target),
    )
    assert not catalog.shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize("mutual", [False, True])
def test_file_pair_order_follows_the_questions_even_for_mutual_calls(mutual):
    first, second = _entries()
    if mutual:
        second["links"].append([0, 0, 0, "calls"])
    catalog = _catalog(first, second)
    query = "Where is the packet encoder defined and where does send_batch invoke it?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("lib/frame.py", "lib/send.py")
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")


def test_a_verb_can_describe_the_named_callers_action():
    caller, _ = _entries()
    catalog = _catalog(caller, _entry("lib/reader.py", "find_packet"))
    query = "How does send_batch find the next packet? Show both files."
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("lib/send.py", "lib/reader.py")
    assert not catalog.shortlist("Trace send_batch and find a packet", expected_commit=_HEAD)


def test_repeated_words_outside_a_qualifier_can_identify_the_other_endpoint():
    catalog = _catalog(
        _entry("packet/encoder.py", "send_batch", [0, 1, 0, "calls"]),
        _entry("lib/frame.py", "packet_encoder"),
    )
    query = "Trace packet.encoder.send_batch to the packet encoder"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("packet/encoder.py", "lib/frame.py")


def test_two_questions_can_identify_a_named_caller_and_callee_without_underscores():
    catalog = _catalog(
        _entry("src/batch.ts", "persist", [0, 1, 0, "calls"]),
        _entry("src/queue.ts", "releaseLocks"),
    )
    query = "Where does persist handle an exception and where are the locks released?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("src/batch.ts", "src/queue.ts")
    assert not catalog.shortlist(
        "Where does persist run and where are locks?", expected_commit=_HEAD
    )
    assert not catalog.shortlist(
        "Where does persist release locks and where are logs?", expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "query",
    [
        "Why does send_batch need a packet encoder?",
        "Trace send_batch to an encoder",
        "Trace unknown_task to a packet encoder",
        "Trace send_batch to a packet encoder via missing_step",
        "Find tests for both send_batch and the packet encoder",
        _QUESTION + " Where do errors go?",
    ],
)
def test_weak_unrelated_or_incomplete_support_abstains(query: str):
    assert not _catalog(*_entries()).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "link",
    [
        None,
        "0:1:0",
        [0, 1, 0],
        [0, 1, 0, "reads"],
        [0, 1, 0, "calls", 1],
        [-1, 1, 0, "calls"],
        [0, -1, 0, "calls"],
        [0, 1, -1, "calls"],
        [0, 0, 0, "calls"],
        [1, 1, 0, "calls"],
        [0, 2, 0, "calls"],
        [False, 1, 0, "calls"],
        [0, True, 0, "calls"],
        [0, 1, 0.0, "calls"],
        [0, 1, 1, "calls"],
        [0, 1, 0, ["calls"]],
        [0, 1, 0, "inherits"],
    ],
)
def test_a_malformed_or_duplicate_link_discards_only_link_suggestions(link: Any):
    first, second = _entries()
    first["links"].append(link)
    catalog = _catalog(first, second)
    assert not catalog.shortlist(_QUESTION, expected_commit=_HEAD)
    assert catalog.shortlist("send_batch", expected_commit=_HEAD) == ("lib/send.py",)


@pytest.mark.parametrize("issue", ["one", "both", "tier", "kind", "duplicate", "many"])
def test_optional_evidence_needs_a_complete_bounded_graph(issue: str):
    first, second = _entries()
    if issue == "one":
        del second["links"]
    elif issue == "both":
        del first["links"]
        del second["links"]
    elif issue == "tier":
        second["declarations"][0]["tier"] = "scip"
    elif issue == "kind":
        first["declarations"][0]["kind"] = "class"
    elif issue == "many":
        first["links"] *= 4097
    else:
        first["links"] *= 2
    catalog = _catalog(first, second)
    assert not catalog.shortlist(_QUESTION, expected_commit=_HEAD)
    assert catalog.shortlist("send_batch", expected_commit=_HEAD) == ("lib/send.py",)


def test_ambiguous_named_owner_or_other_endpoint_needs_a_live_lookup():
    first, second = _entries()
    for name in ("send_batch", "packet_encoder"):
        other = _entry("lib/other.py", name)
        assert not _catalog(first, second, other).shortlist(_QUESTION, expected_commit=_HEAD)
    other = _entry("lib/other.py", "PacketEncoder", kind="class")
    first["links"].append([0, 2, 0, "calls"])
    assert not _catalog(first, second, other).shortlist(_QUESTION, expected_commit=_HEAD)


def test_a_test_file_cannot_supply_the_other_endpoint():
    first, _ = _entries()
    other = _entry("tests/test_send.py", "packet_encoder")
    assert not _catalog(first, other).shortlist(_QUESTION, expected_commit=_HEAD)


def test_a_link_uses_original_positions_across_ignored_files_and_test_rows():
    first, second = _entries()
    first["links"][0][1] = 2
    catalog = _catalog(first, _entry("tests/test_send.py", "test_send"), second)
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")


@pytest.mark.parametrize(
    "query",
    [
        "Where does send_batch use the packet encoder and where do logs go?",
        "Where is the queue and where does send_batch use the packet encoder?",
        "Trace both send_batch and the packet encoder in the tutorials",
    ],
)
def test_clues_on_only_one_side_do_not_settle_an_unrelated_request(query: str):
    assert not _catalog(*_entries()).shortlist(query, expected_commit=_HEAD)


def test_conflicting_declaration_identity_cannot_supply_a_second_endpoint():
    first, second = _entries()
    second["declarations"][0]["name"] = "plain"
    assert not _catalog(first, second).shortlist(_QUESTION, expected_commit=_HEAD)


def test_a_type_relationship_needs_an_inheritance_question():
    first = _entry("pkg/export.py", "CsvExport", [0, 1, 0, "inherits"], kind="class")
    second = _entry("pkg/base.py", "RecordWriter", kind="class")
    catalog = _catalog(first, second)
    query = "Trace CsvExport to its record writer base class"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("pkg/export.py", "pkg/base.py")
    assert not catalog.shortlist(
        "Trace CsvExport to the record writer it calls", expected_commit=_HEAD
    )


def test_global_type_names_are_valid_alongside_qualified_names():
    first, second = _entries()
    derived = _entry("src/export.h", "CsvExport", [0, 3, 0, "inherits"], kind="class")
    base = _entry("src/base.h", "RecordWriter", kind="class")
    for row in (derived, base):
        declaration = row["declarations"][0]
        declaration["qualified_name"] = declaration["name"]
    catalog = _catalog(first, second, derived, base)
    assert catalog.shortlist(_QUESTION, expected_commit=_HEAD) == ("lib/send.py", "lib/frame.py")
    query = "Trace CsvExport to its record writer base class"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("src/export.h", "src/base.h")


def test_an_inheritance_target_cannot_be_a_function():
    catalog = _catalog(
        _entry("lib/export.py", "CsvExport", [0, 1, 0, "inherits"], kind="class"),
        _entry("lib/base.py", "RecordWriter"),
    )
    query = "Trace CsvExport to its record writer base class"
    assert not catalog.shortlist(query, expected_commit=_HEAD)


def test_a_call_does_not_establish_inheritance():
    assert not _catalog(*_entries()).shortlist(
        "Trace send_batch to its packet encoder base class", expected_commit=_HEAD
    )


def test_one_inflected_word_cannot_prove_both_parts_of_an_identifier():
    first, _ = _entries()
    second = _entry("lib/clean.py", "released_release")
    query = "Where does send_batch run and where are records released?"
    assert not _catalog(first, second).shortlist(query, expected_commit=_HEAD)


@pytest.mark.asyncio
async def test_only_an_explicit_request_uses_links():
    from unittest.mock import AsyncMock, Mock, call

    from loom.code import CodeClient

    agent = Mock(org="org")
    agent.transport.post = AsyncMock(
        return_value={
            "files": list(_entries()),
            "total": 2,
            "truncated": False,
            "as_of": {"commit": _HEAD, "status": "fresh", "stale": False},
        }
    )
    client = CodeClient(agent)
    plain = await client.file_catalog(namespace="code-lib")
    assert plain and not plain.shortlist(_QUESTION, expected_commit=_HEAD)
    linked = await client.file_catalog(namespace="code-lib", include_links=True)
    assert linked and linked.shortlist(_QUESTION, expected_commit=_HEAD) == (
        "lib/send.py",
        "lib/frame.py",
    )
    request = dict(org="org", namespace="code-lib", glob="**", limit=500, include_declarations=True)
    assert agent.transport.post.await_args_list == [
        call("/v1/code.files", request),
        call("/v1/code.files", {**request, "include_links": True}),
    ]


@pytest.mark.parametrize(
    ("query", "reverse"),
    [
        ("Where does send_batch call the packet encoder and where is it implemented?", False),
        ("Where is the packet encoder and where does send_batch invoke it?", False),
        ("Trace send_batch to the packet encoder it calls", False),
        ("Trace the packet encoder called by send_batch", False),
        ("Trace the call from send_batch to the packet encoder", False),
        ("Trace the call to the packet encoder from send_batch", False),
        ("Trace the call to send_batch from the packet encoder", True),
        ("Trace the call from the packet encoder to send_batch", True),
        ("Where is send_batch defined and where does the packet encoder call it?", True),
        ("Where is send_batch defined and where does it call the packet encoder?", False),
        ("Where is send_batch defined and where is it invoked by the packet encoder?", True),
        ("Where is send_batch defined and where is the packet encoder invoked by it?", False),
        ("Trace send_batch and its caller, the packet encoder", True),
        ("Where is send_batch called by the packet encoder and where is it defined?", True),
    ],
)
@pytest.mark.parametrize(
    "spelling", ["send_batch", "`send_batch`", "send_batch()", "`send_batch()`", "send_batch(rows)"]
)
def test_explicit_call_direction_must_agree_with_the_edge(query, reverse, spelling):
    query = query.replace("send_batch", spelling)
    first, second = _entries()
    forward = _catalog(first, second)
    first["links"] = []
    second["links"] = [[0, 0, 0, "calls"]]
    backward = _catalog(first, second)
    valid, invalid = (backward, forward) if reverse else (forward, backward)
    assert valid.shortlist(query, expected_commit=_HEAD)
    assert not invalid.shortlist(query, expected_commit=_HEAD)


def test_a_subclass_cannot_answer_a_base_class_question():
    base = _entry("lib/a.py", "CsvExport", kind="class")
    child = _entry("lib/b.py", "RecordWriter", [0, 0, 0, "inherits"], kind="class")
    catalog = _catalog(base, child)
    assert not catalog.shortlist(
        "Trace CsvExport to its record writer base class", expected_commit=_HEAD
    )
    assert catalog.shortlist(
        "Trace CsvExport to its record writer subclass", expected_commit=_HEAD
    ) == ("lib/a.py", "lib/b.py")


def test_two_explicit_owners_in_one_file_cannot_be_split_across_clauses():
    first, second = _entries()
    first["declarations"].append(_entry(first["path"], "write_entry")["declarations"][0])
    catalog = _catalog(first, second)
    query = "Where is send_batch defined and where does write_entry handle the packet encoder?"
    assert not catalog.shortlist(query, expected_commit=_HEAD)
