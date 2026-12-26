"""A local file suggestion stays with one complete listing and one commit."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from loom.code import CodeClient
from loom.file_catalog import FileCatalog, from_files

_HEAD = "a" * 40


def _symbol(name: str, qualified: str = "", **changes: Any) -> dict[str, Any]:
    return {
        "name": name,
        "qualified_name": qualified or "pkg.reader::" + name,
        "kind": "function",
        "start_line": 2,
        "end_line": 6,
        "tier": "treesitter",
        **changes,
    }


def _file(path: str, *rows: Any) -> dict[str, Any]:
    return {"path": path, "loc": 7, "indexed_commit": "b" * 40, "declarations": list(rows)}


def _reply(*rows: Any) -> dict[str, Any]:
    return {
        "files": list(rows),
        "total": len(rows),
        "truncated": False,
        "as_of": {"commit": _HEAD, "status": "fresh", "stale": False},
        "trace_run_id": "trace",
    }


def _catalog(*rows: Any) -> FileCatalog:
    result = from_files("org", "code-a", _reply(*rows))
    assert result is not None
    return result


@pytest.mark.asyncio
async def test_one_scoped_read_for_many_local_questions():
    answer = _reply(
        _file("pkg/reader.py", _symbol("read_frame")),
        _file("lib/writer.ts", _symbol("writeFrame", "lib.writer::writeFrame", tier="scip")),
        _file("tests/test_reader.py", _symbol("read_frame")),
        _file("lib/writer.d.ts", _symbol("writeFrame")),
        _file("assets/icon.png"),
    )
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(return_value=answer)
    catalog = await CodeClient(agent).file_catalog(namespace="code-a")
    assert catalog is not None
    assert (catalog.org, catalog.namespace, catalog.commit, catalog.trace_run_id) == (
        "org",
        "code-a",
        _HEAD,
        "trace",
    )
    answer["files"][0]["declarations"][0]["name"] = "replaced"
    for query in ("read_frame", "reader.read_frame", "pkg.reader::read_frame"):
        assert catalog.shortlist(query, expected_commit=_HEAD) == ("pkg/reader.py",)
        assert not catalog.shortlist(query, expected_commit="b" * 40)
    assert catalog.shortlist("writeFrame", expected_commit=_HEAD) == ("lib/writer.ts",)
    assert catalog.shortlist("Where do writeFrame and read_frame meet?", expected_commit=_HEAD) == (
        "lib/writer.ts",
        "pkg/reader.py",
    )
    assert "reader.py" not in repr(catalog)
    agent.transport.post.assert_awaited_once_with(
        "/v1/code.files",
        {
            "org": "org",
            "namespace": "code-a",
            "glob": "**",
            "limit": 500,
            "include_declarations": True,
        },
    )


@pytest.mark.asyncio
async def test_lack_of_a_namespace_never_reads_the_default():
    agent = Mock(org="org")
    agent.transport.post = AsyncMock()
    for ns in ("", " ", "-", " code-a", "code-a "):
        with pytest.raises(ValueError, match="namespace"):
            await CodeClient(agent).file_catalog(namespace=ns)
    agent.transport.post.assert_not_awaited()


def test_overloads_on_one_file_and_conflicting_owners():
    left = _file(
        "reader.ts",
        _symbol("readFrame", "reader::readFrame"),
        _symbol("readFrame", "reader::readFrame", start_line=4),
    )
    assert _catalog(left).shortlist("readFrame", expected_commit=_HEAD) == ("reader.ts",)
    index = _catalog(left, _file("other.ts", _symbol("readFrame", "other::readFrame")))
    assert not index.shortlist("readFrame", expected_commit=_HEAD)
    assert not index.shortlist("ghost::readFrame", expected_commit=_HEAD)
    assert index.shortlist("other.readFrame", expected_commit=_HEAD) == ("other.ts",)
    assert not index.shortlist(
        "Where do readFrame and other.readFrame meet?", expected_commit=_HEAD
    )


@pytest.mark.parametrize(
    "question",
    [
        "Where is read_frame defined?",
        "Where is read_frame() declared?",
        "Which file defines read_frame?",
        "What file implements ReadFrame?",
        "Show the definition of `read_frame`",
        "Locate the implementation of pkg.reader.read_frame.",
        "WHERE IS pkg.reader::read_frame IMPLEMENTED?",
    ],
)
def test_exact_definition_question_uses_the_unique_declaration_owner(question):
    reader = _file("pkg/reader.py", _symbol("read_frame"), _symbol("ReadFrame", tier="scip"))
    catalog = _catalog(reader, _file("lib/decode.py", _symbol("decode", "lib.decode::decode")))
    assert catalog.shortlist(question, expected_commit=_HEAD) == ("pkg/reader.py",)
    assert not catalog.shortlist(question, expected_commit="b" * 40)


def test_definition_questions_keep_the_qualified_name_and_case():
    reader = _file("pkg/reader.py", _symbol("read_frame"))
    other = _file("pkg/other.py", _symbol("read_frame", "pkg.other::read_frame"))
    catalog = _catalog(reader, other)
    assert not catalog.shortlist("Where is read_frame defined?", expected_commit=_HEAD)
    assert not catalog.shortlist("Where is pkg.reader.Read_frame defined?", expected_commit=_HEAD)
    question = "Which file declares pkg.reader::read_frame?"
    assert catalog.shortlist(question, expected_commit=_HEAD) == ("pkg/reader.py",)


@pytest.mark.parametrize(
    "question",
    [
        "Where is read_frame defined for retries?",
        "Where is read_frame defined and how does it work?",
        "Where is read_frame(buffer) defined?",
        "Which file defines `read_frame?",
        "Which file defines read_frame for client requests?",
        "Which file defines read?",
        "Where is the request defined?",
        "Who calls read_frame?",
        "Where is read_frame called?",
    ],
)
def test_a_reference_or_an_extra_condition_is_not_a_definition_lookup(question):
    reader = _file("pkg/reader.py", _symbol("read_frame"), _symbol("read"), _symbol("request"))
    assert not _catalog(reader).shortlist(question, expected_commit=_HEAD)


def test_a_module_function_and_a_member_with_a_common_verb():
    module = _file("pkg/reader.py", _symbol("read"))
    owner = _file("pkg/stream.py", _symbol("read", "pkg.stream::Stream::read"))
    assert _catalog(module, owner).shortlist("read", expected_commit=_HEAD) == ("pkg/reader.py",)
    assert not _catalog(owner).shortlist("read", expected_commit=_HEAD)
    other = _file("lib/compat.py", _symbol("read", "lib.compat::read"))
    assert not _catalog(module, owner, other).shortlist("read", expected_commit=_HEAD)


def test_a_module_and_its_declarations_must_agree_on_a_topic():
    file = _file("lib/streams.go", _symbol("OpenStream", "lib.io::OpenStream"))
    assert _catalog(file).shortlist("stream handling", expected_commit=_HEAD) == ("lib/streams.go",)
    weak = _file("lib/streams.go", _symbol("OpenFile"))
    assert not _catalog(weak).shortlist("stream handling", expected_commit=_HEAD)
    for competitor in ("other/streams.ts", "pkg/stream/events.go", "pkg/handlers.ts"):
        assert not _catalog(file, _file(competitor)).shortlist(
            "stream handling", expected_commit=_HEAD
        )


@pytest.mark.parametrize(
    "question",
    [
        "Which module validates a batch and stores its digest in the current ledger?",
        "What decodes a record and scans its header for ledger entries?",
        "Find the processor that normalizes records then sends them to the ledger.",
        "Which component prepares the output or appends it into an existing ledger?",
    ],
)
def test_a_destination_alone_cannot_establish_the_module(question: str) -> None:
    ledger = _file("pkg/ledger.py", _symbol("Ledger", "pkg.ledger::Ledger", kind="class"))
    catalog = _catalog(ledger, _file("pkg/events.py", _symbol("process")))
    assert catalog.shortlist(question, expected_commit=_HEAD) == ()


@pytest.mark.parametrize(
    "question",
    [
        "How does the ledger validate records and store them in the ledger?",
        "Which module validates a batch and updates the ledger in place?",
        "How do I write records to the ledger?",
        "Ledger and event handling",
        "Which file declares Ledger?",
    ],
)
def test_a_direct_mention_can_still_identify_the_module(question: str) -> None:
    ledger = _file("pkg/ledger.py", _symbol("Ledger", "pkg.ledger::Ledger", kind="class"))
    catalog = _catalog(ledger, _file("pkg/writer.py", _symbol("process")))
    assert catalog.shortlist(question, expected_commit=_HEAD) == ("pkg/ledger.py",)


def test_another_filename_or_directory_can_be_the_more_specific_topic():
    parse = _file("lib/_paths.py", _symbol("Path"))
    for name in ("lib/pathparse.py", "lib/paths/util.py"):
        catalog = _catalog(parse, _file(name))
        assert not catalog.shortlist("path parsing", expected_commit=_HEAD)


@pytest.mark.parametrize(
    "query",
    [
        "",
        "a" * 257,
        "OpenStream\u0301",
        "unknown_name",
        "how streams work with UnknownMethod",
        "where does OpenStream call BuildIndex",
    ],
)
def test_missing_anchors_and_unbounded_questions_ask_the_live_index(query):
    file = _file("lib/streams.go", _symbol("OpenStream", "lib.io::OpenStream"))
    assert not _catalog(file).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    "change",
    [
        {"org": "other"},
        {"namespace": "other"},
        {"as_of": {}},
        {"as_of": {"commit": _HEAD, "status": "behind"}},
        {"as_of": {"commit": "123", "status": "fresh"}},
        {"as_of": {"commit": "0" * 40, "status": "fresh"}},
        {"as_of": {"commit": _HEAD, "status": "fresh", "stale": True}},
        {"as_of": {"commit": _HEAD, "status": "fresh", "failing_tiers": ["scip"]}},
        {"not_covered": True},
        {"cut": {"next": "more"}},
        {"set_changed": True},
        {"ignored_args": ["path_prefix"]},
        {"namespaces_unread_count": 1},
        {"coverage": {"complete": False}},
        {"total": True},
        {"partial": True},
        {"truncated": True},
        {"truncated": None},
        {"total": 2},
        {"degraded": True},
        {"note": "uncertain"},
        {"epistemic": "partial"},
        {"fanout": True},
    ],
)
def test_incomplete_listing_has_no_directory(change):
    reply = _reply(_file("pkg/reader.py", _symbol("read_frame")))
    assert from_files("org", "code-a", {**reply, **change}) is None


@pytest.mark.parametrize(
    "change",
    [
        {"path": "../other.py"},
        {"path": "/outside.py"},
        {"indexed_commit": "unknown"},
        {"indexed_commit": "0" * 40},
        {"loc": False},
        {"declarations": None},
        {"declarations": [None]},
        {"declarations": [_symbol("a", start_line=True)]},
        {"declarations": [_symbol("a", end_line=10)]},
        {"declarations": [_symbol("a", tier="unknown")]},
        {"declarations": [_symbol("bad\nname")]},
        {"declarations": [_symbol("ok", qualified_name="")]},
    ],
)
def test_an_invalid_sibling_could_hide_another_owner(change):
    file = _file("lib/other.py", _symbol("read_frame"))
    first = _file("pkg/reader.py", _symbol("read_frame"))
    assert from_files("org", "code-a", _reply(first, {**file, **change})) is None


def test_missing_declarations_and_duplicate_paths_are_not_a_complete_catalog():
    file = _file("pkg/reader.py", _symbol("read_frame"))
    assert from_files("org", "code-a", _reply(file, file)) is None
    old = _file("sibling.py")
    del old["declarations"]
    assert from_files("org", "code-a", _reply(file, old)) is None
    assert from_files("org", "code-a", _reply(_file("empty.py"))) is None
    assert (
        from_files("org", "code-a", _reply(file, _file("large.py", *[_symbol("f")] * 8192))) is None
    )
    many = [_file(f"file{i}.py") for i in range(500)]
    assert from_files("org", "code-a", _reply(file, *many)) is None


@pytest.mark.asyncio
async def test_scoped_listing_does_not_accept_a_sibling_or_a_different_extension():
    matches = _file("lib/reader.go", _symbol("ReadFrame", "lib.io::ReadFrame"))
    agent = Mock(org="org")
    agent.transport.post = AsyncMock(
        side_effect=[
            _reply(matches),
            _reply(matches, _file("other/reader.go")),
            _reply(matches, _file("lib/reader.py")),
            _reply(matches, dict(_file("lib/other.go"), namespace="code-b")),
        ]
    )
    client = CodeClient(agent)

    async def load():
        return await client.file_catalog(namespace="code-a", path_prefix="lib/", extension=".go")

    index = await load()
    assert index is not None and index.path_prefix == "lib/" and index.extension == ".go"
    assert index.shortlist("ReadFrame", expected_commit=_HEAD) == ("lib/reader.go",)
    agent.transport.post.assert_awaited_once_with(
        "/v1/code.files",
        {
            "org": "org",
            "namespace": "code-a",
            "glob": "**/*.go",
            "limit": 500,
            "path_prefix": "lib/",
            "include_declarations": True,
        },
    )
    for _ in range(3):
        assert await load() is None


@pytest.mark.asyncio
async def test_invalid_extension_or_directory_cannot_broaden_the_scope():
    agent = Mock(org="org")
    agent.transport.post = AsyncMock()
    for ext, prefix in [
        ("go", ""),
        (".*", ""),
        (".{cpp,go}", ""),
        ("", "lib"),
        ("", "../"),
        ("", "/"),
    ]:
        with pytest.raises(ValueError):
            await CodeClient(agent).file_catalog(
                namespace="code-a", extension=ext, path_prefix=prefix
            )
    agent.transport.post.assert_not_awaited()


def test_two_actions_have_to_share_the_same_owner():
    start = _symbol("start", "app.jobs::Queue::start")
    stop = _symbol("stop", "app.jobs::Queue::stop")
    query = "how does a queue start and stop"
    owner = _file("app/jobs.py", start, stop)
    assert _catalog(owner).shortlist(query, expected_commit=_HEAD) == ("app/jobs.py",)
    split = _file("app/jobs.py", start, _symbol("stop", "app.jobs::Timer::stop"))
    assert not _catalog(split).shortlist(query, expected_commit=_HEAD)
    assert not _catalog(owner).shortlist("how do jobs start and stop", expected_commit=_HEAD)
    assert not _catalog(owner, _file("lib/alternate.py", start, stop)).shortlist(
        query, expected_commit=_HEAD
    )


def test_a_pair_preserves_word_order_and_modifiers():
    file = _file("lib/codec.ts", _symbol("readHeader", "lib.codec::readHeader"))
    assert _catalog(file).shortlist("how to read headers", expected_commit=_HEAD) == (
        "lib/codec.ts",
    )
    for query in ("header read", "read a header", "reader and header"):
        assert not _catalog(file).shortlist(query, expected_commit=_HEAD)
    longer = _file("lib/codec.ts", _symbol("readIDHeader", "lib.codec::readIDHeader"))
    assert not _catalog(longer).shortlist("read header", expected_commit=_HEAD)


def test_competing_modules_block_an_abbreviation():
    file = _file("lib/transport.py", _symbol("cert_verify"))
    query = "certificate verification"
    assert _catalog(file).shortlist(query, expected_commit=_HEAD) == ("lib/transport.py",)
    assert not _catalog(file, _file("lib/certificates.py")).shortlist(query, expected_commit=_HEAD)


def test_a_pair_of_topic_matches_needs_a_third_distinct_word():
    a = _symbol("build_frame_table")
    b = _symbol("verify_frame_length")
    query = "frame format with table and length"
    assert _catalog(_file("lib/codec.py", a, b)).shortlist(query, expected_commit=_HEAD) == (
        "lib/codec.py",
    )
    assert not _catalog(_file("lib/codec.py", a, a)).shortlist(query, expected_commit=_HEAD)
    assert not _catalog(_file("lib/codec.py", a), _file("lib/input.py", b)).shortlist(
        query, expected_commit=_HEAD
    )


def test_a_longer_name_elsewhere_can_own_the_same_phrase():
    owner = _file("lib/codec.py", _symbol("read_packet"))
    alternative = _file("lib/network.py", _symbol("can_read_packet"))
    assert not _catalog(owner, alternative).shortlist("read packet", expected_commit=_HEAD)


def test_a_type_name_can_be_more_specific_than_the_directory():
    item = _file(
        "src/errors.py", _symbol("ProtocolError", "src.errors::ProtocolError", kind="class")
    )
    base = _file("pkg/protocol/core.py", _symbol("connect"))
    q = "how are protocol errors handled"
    assert _catalog(item, base).shortlist(q, expected_commit=_HEAD) == ("src/errors.py",)
    other = _file("pkg/protocol.py", _symbol("connect"))
    assert not _catalog(item, other).shortlist(q, expected_commit=_HEAD)
    other = _file("pkg/extra.py", _symbol("make_protocol_error"))
    assert not _catalog(item, other).shortlist(q, expected_commit=_HEAD)


def test_a_repeated_method_must_have_a_single_owner():
    register = _symbol("register", "src.worker::Job::register")
    topic = "how are workers registered"
    start = _symbol("worker", "src.worker::Job::worker")
    named = _symbol("_run_worker", "src.worker::Job::_run_worker")
    item = _file("src/jobs.py", start, named)
    assert _catalog(item).shortlist(topic, expected_commit=_HEAD) == ("src/jobs.py",)
    assert not _catalog(_file("src/jobs.py", start, register)).shortlist(
        topic, expected_commit=_HEAD
    )
    other = _file("src/jobs.py", start, _symbol("_run_worker", "src.worker::Event::_run_worker"))
    assert not _catalog(other).shortlist(topic, expected_commit=_HEAD)
    assert not _catalog(item, _file("src/base.py", start)).shortlist(topic, expected_commit=_HEAD)


def test_overlapping_names_keep_the_order_of_whole_identifiers():
    parse = _file("pkg/parser.py", _symbol("read_frame_header", "pkg.parser::read_frame_header"))
    read = _file("pkg/reader.py", _symbol("read_frame"))
    cat = _catalog(parse, read)
    check = cat.shortlist
    assert check("Does read_frame_header call read_frame?", expected_commit=_HEAD) == (
        "pkg/parser.py",
        "pkg/reader.py",
    )
    assert check("Does read_frame call read_frame_header?", expected_commit=_HEAD) == (
        "pkg/reader.py",
        "pkg/parser.py",
    )
    assert check(
        "Can pkg.parser::read_frame_header use read_frame twice, then read_frame?",
        expected_commit=_HEAD,
    ) == ("pkg/parser.py", "pkg/reader.py")


def test_both_words_of_a_short_topic_must_have_evidence():
    owner = _file("src/billing.py", _symbol("TaxReceipt", "src.billing::TaxReceipt", kind="class"))
    catalog = _catalog(owner)
    for q in ("billing receipts", "receipt billing"):
        assert catalog.shortlist(q, expected_commit=_HEAD) == ("src/billing.py",)
    for q in ("billing", "billing event", "how billing uses receipts", "billing with"):
        assert not catalog.shortlist(q, expected_commit=_HEAD)
    for name in ("billing_receipts", "list_billing_receipts", "ReceiptForBilling"):
        alternative = _file("lib/tax.py", _symbol(name))
        assert not _catalog(owner, alternative).shortlist("billing receipts", expected_commit=_HEAD)
        assert not _catalog(owner, alternative).shortlist("receipt billing", expected_commit=_HEAD)
    for competitor in (
        "pkg/receipt.py",
        "pkg/receipt/core.ts",
        "pkg/billing.go",
        "pkg/list_billing_receipts.py",
    ):
        assert not _catalog(owner, _file(competitor)).shortlist(
            "billing receipts", expected_commit=_HEAD
        )


def _packet_methods(path: str, *methods: str, include_type: bool = True, owner: str = "Packet"):
    scope = path.rsplit(".", 1)[0].replace("/", ".") + "::" + owner
    rows = [_symbol(m, scope + "::" + m, kind="method") for m in methods]
    if include_type:
        rows.append(_symbol(owner, scope, kind="class"))
    return _file(path, *rows)


def test_variants_of_an_action_need_one_declared_type():
    query = "How does packet validation work?"
    methods = ("validHeader", "validLength", "validChecksum")
    parser = _packet_methods("lib/decode.py", *methods)
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    for item in (
        _packet_methods("lib/decode.py", *methods, include_type=False),
        _packet_methods("lib/decode.py", *methods[:2], methods[1]),
        _packet_methods("lib/decode.py", *methods[:2], "_valid_secret"),
        _packet_methods("lib/decode.py", *methods[:2], "validate_other"),
    ):
        assert not _catalog(item).shortlist(query, expected_commit=_HEAD)
    for competitor in (
        _packet_methods("lib/open.py", "valid_header", "valid_length", "valid_value"),
        _packet_methods("lib/other.py", "valid_name"),
        _file("lib/protect.py", _symbol("packet_validation")),
        _file("lib/protect.py", _symbol("run_packet_validation")),
        _file("lib/packet_validation.py"),
        _file("lib/packetValidation.ts"),
        _file("lib/packet_valid.py"),
        _file("lib/check.py", _symbol("is_packet_valid")),
        _file("lib/packet-validation.go"),
        _file("lib/validation.py"),
        _file("pkg/packet/process.py"),
    ):
        assert not _catalog(parser, competitor).shortlist(query, expected_commit=_HEAD)
    assert not _catalog(parser).shortlist("how a packet invalidates work", expected_commit=_HEAD)


def test_a_longer_name_must_cover_the_action_as_well_as_the_type():
    query = "How does packet validation work over streams?"
    parser = _packet_methods("lib/decode.py", "validHeader", "validLength", "validChecksum")
    other = _file("lib/remote.py", _symbol("read_packet_stream"))
    assert _catalog(parser, other).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    rival = _file("lib/remote.py", _symbol("check_packet_stream_validation"))
    assert not _catalog(parser, rival).shortlist(query, expected_commit=_HEAD)


def test_a_short_module_name_also_counts_in_a_rival_declaration():
    api = _file("src/api.py", _symbol("fetchToken"))
    assert _catalog(api).shortlist("api token", expected_commit=_HEAD) == ("src/api.py",)
    for rival in (
        _file("lib/get_api_token.py"),
        _file("lib/fetch.py", _symbol("get_api_token")),
        _file("lib/fetch.py", _symbol("apiToken")),
    ):
        assert not _catalog(api, rival).shortlist("api token", expected_commit=_HEAD)


@pytest.mark.parametrize(
    "kind", ["class", "struct", "interface", "type", "trait", "record", "enum"]
)
@pytest.mark.parametrize("owner", ["Packet", "WorkPacket"])
def test_other_type_kinds_can_own_the_same_name(kind, owner):
    parser = _packet_methods(
        "lib/decode.py", "validHeader", "validLength", "validChecksum", owner=owner
    )
    duplicate = _file("lib/remote.ts", _symbol(owner, "pkg.remote::" + owner, kind=kind))
    query = f"How does {owner.lower()} validation work?"
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    assert not _catalog(parser, duplicate).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize("owner", ["Packet", "WorkPacket"])
@pytest.mark.parametrize("query", ["Is the {} valid?", "How does {} validation work?"])
def test_short_action_can_have_a_longer_rival(owner, query):
    parser = _packet_methods(
        "lib/decode.py", "validHeader", "validLength", "validChecksum", owner=owner
    )
    query = query.format(owner.lower())
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    for rival in (
        _file("lib/run_work_packet_validation.py"),
        _file("lib/service.py", _symbol("run_work_packet_validation")),
        _file("lib/service.go", _symbol("RunWorkPacketValidation")),
        _file("lib/service.py", _symbol("run_" + owner.lower() + "_validation")),
    ):
        assert not _catalog(parser, rival).shortlist(query, expected_commit=_HEAD)


@pytest.mark.parametrize(
    ("query", "path", "name"),
    [
        ("packet validation", "lib/validation.py", "send_packet"),
        ("packet valid", "lib/packet.py", "is_valid"),
    ],
)
def test_a_type_and_its_actions_can_compete_with_a_filename(query, path, name):
    parser = _packet_methods("lib/decode.py", "validHeader", "validLength", "validChecksum")
    module = _file(path, _symbol(name))
    assert _catalog(module).shortlist(query, expected_commit=_HEAD) == (path,)
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    for rows in ((parser, module), (module, parser)):
        assert not _catalog(*rows).shortlist(query, expected_commit=_HEAD)


def test_a_method_on_a_different_type_is_not_a_compound_name():
    parser = _packet_methods("lib/decode.py", "validHeader", "validLength", "validChecksum")
    other = _packet_methods("lib/imports.py", "valid", owner="PacketReader")
    query = "How does packet validation work?"
    assert _catalog(parser, other).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    rival = _file("lib/imports.py", _symbol("PacketReaderValid"))
    assert not _catalog(parser, rival).shortlist(query, expected_commit=_HEAD)


def test_a_group_of_methods_does_not_hide_a_full_match_in_two_declarations():
    query = "How does packet validation work over streams?"
    parser = _packet_methods("lib/decode.py", "validHeader", "validLength", "validChecksum")
    rival = _file("lib/rpc.py", _symbol("read_packet_stream"), _symbol("write_validation_stream"))
    assert _catalog(rival).shortlist(query, expected_commit=_HEAD) == ("lib/rpc.py",)
    assert _catalog(parser).shortlist(query, expected_commit=_HEAD) == ("lib/decode.py",)
    for rows in ((parser, rival), (rival, parser)):
        assert not _catalog(*rows).shortlist(query, expected_commit=_HEAD)


def test_each_location_question_needs_its_own_candidate():
    catalog = _catalog(
        _file("lib/stream.py", _symbol("Stream", "lib.stream::Stream", kind="class")),
        _file("lib/send.py", _symbol("send_frame", "lib.send::send_frame")),
        _file("lib/parse.py", _symbol("read_frame", "lib.parse::read_frame")),
    )
    assert catalog.shortlist("Where does the stream end?", expected_commit=_HEAD) == (
        "lib/stream.py",
    )
    question = "Where does the stream end and WHERE does cleanup run?"
    assert not catalog.shortlist(question, expected_commit=_HEAD)
    linked = "Where does read_frame run and where does send_frame enqueue it?"
    assert catalog.shortlist(linked, expected_commit=_HEAD) == ("lib/parse.py", "lib/send.py")
    assert not catalog.shortlist(linked + "\nWhere does the queue drain?", expected_commit=_HEAD)


@pytest.mark.parametrize(
    "question",
    [
        "How can a writer submit another message while pending updates stay ordered?",
        "How does the writer work when the queue is blocked?",
        "How does the writer work if the queue is blocked?",
        "How does the writer work whenever the queue is blocked?",
        "How can a writer submit a message without losing the previous one?",
        "Where is a writer invoked but recursion prevented?",
        "Where is a writer invoked and how do pending updates stay ordered?",
        "While pending updates stay ordered, how can a writer submit another message?",
        "Which module preserves pending updates instead of the writer?",
        "Which module preserves pending updates instead  of the writer?",
        "Which module preserves pending updates rather   than the writer?",
        "Where are the tests for the writer?",
        "Where is the writer documented?",
    ],
)
def test_a_filename_cannot_resolve_a_separate_condition(question):
    catalog = _catalog(
        _file("lib/writer.py", _symbol("Writer", "lib.writer::Writer", kind="class")),
        _file("lib/schedule.py", _symbol("enqueue", "lib.schedule::enqueue")),
    )
    assert not catalog.shortlist(question, expected_commit=_HEAD)
    assert catalog.shortlist("How does the writer work?", expected_commit=_HEAD) == (
        "lib/writer.py",
    )


def test_a_sql_keyword_is_not_an_extra_location_question():
    catalog = _catalog(
        _file("lib/filters.py", _symbol("Filters", "lib.filters::Filters", kind="class"))
    )
    query = "Where do filters build the SQL WHERE clause?"
    assert catalog.shortlist(query, expected_commit=_HEAD) == ("lib/filters.py",)


@pytest.mark.parametrize("kind", ["interface", "trait", "type", "class", "method"])
def test_a_declaration_cannot_settle_which_file_implements_a_contract(kind):
    api = _file("src/types.ts", _symbol("FrameReader", "types::FrameReader", kind=kind))
    concrete = _file("src/bytes.ts", _symbol("ByteReader", "bytes::ByteReader", kind="class"))
    catalog = _catalog(api, concrete)
    for query in (
        "FrameReader",
        "Where is FrameReader defined?",
        "Which file declares FrameReader?",
    ):
        assert catalog.shortlist(query, expected_commit=_HEAD) == ("src/types.ts",)
    for query in (
        "Which file implements FrameReader?",
        "Where is FrameReader implemented?",
        "Show the implementation of FrameReader",
    ):
        assert catalog.shortlist(query, expected_commit=_HEAD) == ()


def test_implementation_in_a_qualified_name_does_not_change_a_definition_request():
    api = _file("src/api.ts", _symbol("Reader", "implementation::Reader", kind="interface"))
    query = "Which file declares implementation.Reader?"
    assert _catalog(api).shortlist(query, expected_commit=_HEAD) == ("src/api.ts",)
