"""The generated regions of docs/reference/ match the code they are rendered from."""

from __future__ import annotations

import json
import re
import threading

import pytest

from scripts.codegen import docs_reference as gen
from server.operations.toolsets import CURATED_TOOLSETS, curated_roster

PAGES = sorted(p for p in gen.REFERENCE.glob("*.md") if gen.REGION.search(p.read_text()))


def test_every_renderer_has_a_page() -> None:
    names = {m.group("name") for p in PAGES for m in gen.REGION.finditer(p.read_text())}
    assert names == set(gen.RENDERERS), names ^ set(gen.RENDERERS)


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.name)
def test_generated_regions_are_current(page) -> None:
    text = page.read_text(encoding="utf-8")
    assert gen.render_page(text, {}) == text, (
        f"docs/reference/{page.name} is stale: run {gen.COMMAND}"
    )


def test_every_operation_has_a_row() -> None:
    from server.operations import registry

    text = (gen.REFERENCE / "operations.md").read_text(encoding="utf-8")
    missing = [op.name for op in registry.ALL_OPERATIONS if f"| [`{op.name}`](" not in text]
    assert not missing, missing


def test_every_group_field_page_is_current() -> None:
    pages = gen.render_group_pages()
    on_disk = {p.name for p in gen.GROUP_DIR.glob("*.md")}
    assert on_disk == set(pages), on_disk ^ set(pages)
    stale = [n for n, text in pages.items() if (gen.GROUP_DIR / n).read_text() != text]
    assert not stale, f"stale field pages {stale}: run {gen.COMMAND}"


def test_listed_under_all_column_matches_the_mcp_listing(monkeypatch) -> None:
    from server.operations import registry
    from server.operations.toolsets import _MCP_HIDDEN_OPS, SYNTHETIC_TOOL_OPS
    from server.settings import settings
    from server.transport.mcp_tools import listed_ops

    monkeypatch.setattr(settings, "mcp_code_tools", True)
    listed = {op.name for op in listed_ops("all")} | (SYNTHETIC_TOOL_OPS - _MCP_HIDDEN_OPS)
    wrong = [
        op.name
        for op in registry.ALL_OPERATIONS
        if gen._listed_under_all(op) != (op.name in listed)
    ]
    assert not wrong, wrong


def _tabled_ops(cell: str) -> set[str]:
    """The ops a reference cell names: `memory.set/update` is two ops of one family, and
    a bare `grep` after `code.search` is one more op of the family named before it."""
    ops: set[str] = set()
    family = ""
    for span in re.findall(r"`([^`]+)`", cell):
        head, *leaves = span.split("/")
        if "." in head:
            family = head.rsplit(".", 1)[0]
            ops.add(head)
        else:
            ops.add(f"{family}.{head}")
        ops.update(f"{family}.{leaf}" for leaf in leaves)
    return ops


@pytest.mark.parametrize("toolset", sorted(CURATED_TOOLSETS))
def test_the_mcp_reference_names_every_op_each_curated_roster_lists(toolset: str) -> None:
    page = (gen.REFERENCE / "mcp.md").read_text(encoding="utf-8")
    rows = dict(re.findall(r"^\| `(\w+)`\s*\|([^|]*)\|", page, re.MULTILINE))
    missing = curated_roster(toolset, code_tools=False) - _tabled_ops(rows[toolset])
    assert not missing, f"docs/reference/mcp.md: the `{toolset}` row leaves out {sorted(missing)}"


@pytest.fixture(scope="module")
def footprint() -> str:
    """The `mcp_footprint` region as this process renders it."""
    return gen.render_mcp_footprint()


def _footprint_rows(text: str) -> dict[str, tuple[int, int, int]]:
    """Each row of the footprint tables: its label to its tools, bytes and tokens."""
    found = re.findall(r"^\| (.+?) \| (\d+) \| ([\d,]+) \| [\d.]+ \| ([\d,]+) \|$", text, re.M)
    rows = {
        label: (int(tools), int(size.replace(",", "")), int(tokens.replace(",", "")))
        for label, tools, size, tokens in found
    }
    assert found and len(rows) == len(found), "two rows share a label"
    return rows


def test_every_toolset_a_url_can_name_has_a_footprint_row(footprint: str) -> None:
    """A toolset added to `MCP_TOOLSETS` is measured at the default profile. A `+` union
    is any two or more curated rosters, so the tables show three and none is required."""
    from server.operations.toolsets import MCP_TOOLSETS

    labels = {label.removeprefix("Default: ") for label in _footprint_rows(footprint)}
    missing = [name for name in MCP_TOOLSETS if f"`{name}`, `standard`" not in labels]
    assert not missing, f"no footprint row for {missing}: add it to FOOTPRINT_LISTINGS"


def test_a_selector_a_footprint_row_names_changes_its_listing(footprint: str) -> None:
    """A selector a row names and the renderer no longer applies (a header set another
    way, a mode's profile spelt another way) leaves the row the size of the row without
    it. Every selector is held by such a pair of rows."""
    sizes = {
        label.removeprefix("Default: "): size
        for label, (_, size, _) in _footprint_rows(footprint).items()
    }
    selectors = gen._Listing._fields[1:]
    plain = gen._Listing("core")
    compared = set()
    for listing in gen.FOOTPRINT_LISTINGS + gen.FOOTPRINT_VARIANTS:
        for selector in selectors:
            without = listing._replace(**{selector: getattr(plain, selector)})
            if without == listing or without.label not in sizes:
                continue
            compared.add(selector)
            assert sizes[listing.label] != sizes[without.label], (
                f"{listing.label} is the size of {without.label}"
            )
    assert compared == set(selectors), f"no pair of rows holds {set(selectors) - compared}"


def test_the_default_listing_is_counted_as_the_page_says(footprint: str) -> None:
    """The default row is the listing the budget test builds, counted as the page defines
    its columns: UTF-8 bytes, and a quarter of them. The budget test divides a longer
    text, the wrapped array with non-ASCII characters escaped, and the sentence above the
    table carries that count as the budget test's own function gives it, and the count
    `loom.mcp.listing_tokens` records."""
    from server.observability.token_estimate import estimate_value
    from tests.unit.mcp_listing import budget_tokens, listed_tools

    tools = list(listed_tools("core").values())
    size = len(json.dumps(tools, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    row = _footprint_rows(footprint)["Default: `core`, `standard`"]
    assert row == (len(tools), size, size // 4)
    # The sentence's numbers, in the order it gives them.
    assert re.findall(r"\d[\d,.]*\d|\d", footprint.splitlines()[0]) == [
        str(len(tools)),
        f"{size:,}",
        f"{size / 1000:.1f}",
        f"{size // 4:,}",
        f"{budget_tokens({'tools': tools}):,}",
        f"{estimate_value(tools, item_kind='tool_definition'):,}",
    ]


# Every setting a listing reads, each at a value other than its default.
OTHER_LISTING_SETTINGS = {
    "mcp_toolset": "all",
    "mcp_schema_profile": "compact",
    "mcp_code_tools": True,
    "mcp_code_upload_tools": True,
    "mcp_always_load_tools": "memory.set",
    "mcp_reply_max_chars": 9_000,
    "search_top_k_max": 7,
    "knowledge_fetch_max_items": 3,
    "knowledge_links_traverse_max_seeds": 2,
    "live_query_max_calls": 2,
    "live_result_max_bytes": 2 * 2**20,
    "live_handle_ttl_s": 61,
}


def test_the_footprint_does_not_follow_the_process_it_is_rendered_in(
    footprint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rendered again with every setting a listing reads at another value, and with a
    repository header and the on-demand loading header in the caller's context, the
    region is the same text, and the caller's settings and context are as it left them.
    A listing that reads a setting this test does not patch fails it: the page would
    follow that setting's value in the process that renders it."""
    from server.code.domain.scope import current_code_scope, reset_code_scope, set_code_scope
    from server.settings import Settings, settings
    from server.transport.mcp_schemas import loads_on_demand, set_tool_loading

    other = OTHER_LISTING_SETTINGS
    for name, value in other.items():
        assert value != Settings.model_fields[name].default, name
        monkeypatch.setattr(settings, name, value)
    read: set[str] = set()
    rendering = threading.get_ident()  # a thread another test left running reads its own

    def recording(self: object, name: str) -> object:
        here = self is settings and threading.get_ident() == rendering
        if here and name in Settings.model_fields:
            read.add(name)
        return object.__getattribute__(self, name)

    scope = set_code_scope("acme/code-repo")
    set_tool_loading("on-demand")
    try:
        with monkeypatch.context() as spy:
            spy.setattr(Settings, "__getattribute__", recording)
            rendered = gen.render_mcp_footprint()
        assert current_code_scope() == ("acme", "code-repo")
        assert loads_on_demand("plugin")
    finally:
        set_tool_loading(None)
        reset_code_scope(scope)
    assert rendered == footprint
    assert {name: getattr(settings, name) for name in other} == other
    assert read and read <= set(other), f"a listing reads {sorted(read - set(other))}"


def test_the_listing_tables_do_not_follow_the_process_they_are_rendered_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An op's table of the options each MCP listing leaves out reads every listing with
    the settings a listing reads at the values they load with, whatever the process set,
    and leaves the process's settings as it set them."""
    from server.operations.base import Operation
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import settings
    from server.transport import mcp_parity

    for name, value in OTHER_LISTING_SETTINGS.items():
        monkeypatch.setattr(settings, name, value)
    listed = mcp_parity.listed_tool
    seen: list[dict[str, object]] = []

    def recording(op: Operation, toolset: str) -> str | None:
        seen.append({name: getattr(settings, name) for name in gen.LISTING_SETTINGS})
        return listed(op, toolset)

    monkeypatch.setattr(mcp_parity, "listed_tool", recording)
    assert gen._listing_rows(OPERATIONS_BY_NAME["search.query"])
    defaults = {name: getattr(gen._loaded_defaults(), name) for name in gen.LISTING_SETTINGS}
    assert seen and all(values == defaults for values in seen)
    assert {name: getattr(settings, name) for name in OTHER_LISTING_SETTINGS} == (
        OTHER_LISTING_SETTINGS
    )


def test_status_switches_list_what_loads_false_not_what_is_declared_false(monkeypatch) -> None:
    """The conflict resolver is declared false and resolved on at load with a real
    provider; the env of the process that renders the page changes nothing."""
    from server.settings import Settings

    assert Settings.model_fields["memory_conflict_resolver_enabled"].default is False
    monkeypatch.setenv("LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED", "false")
    monkeypatch.setenv("LOOM_CODE_ORG_READABLE", "true")
    # Built under this env, not taken from a cache another test filled.
    gen._loaded_defaults.cache_clear()
    try:
        rendered = gen.render_status_switches()
    finally:
        gen._loaded_defaults.cache_clear()
    assert "`LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED`" not in rendered
    assert "| `LOOM_CODE_ORG_READABLE` |" in rendered


def test_status_ops_lists_each_experimental_op_once_and_counts_the_rest() -> None:
    from server.operations import registry

    groups = gen._op_groups()
    rendered = gen.render_status_ops().splitlines()
    total = len(registry.ALL_OPERATIONS)
    rows = {}
    for line in rendered:
        m = re.match(r"\| `([a-z_]+)` \| (\d+) \| (.*) \|$", line)
        if m:
            rows[m.group(1)] = (int(m.group(2)), re.findall(r"\[`([^`]+)`\]", m.group(3)))
    assert set(rows) == set(groups)
    for group, (stable, experimental) in rows.items():
        want = [op.name for op in groups[group] if op.maturity == "experimental"]
        assert experimental == want, group
        assert stable == len(groups[group]) - len(want), group
    listed = [name for _, names in rows.values() for name in names]
    assert sum(stable for stable, _ in rows.values()) + len(listed) == total
    assert rendered[0] == f"{total} operations, {len(listed)} of them experimental."


def _address_lines() -> dict[str, str]:
    """Each op's address line on its group page: the line that names its route and tool."""
    lines: dict[str, str] = {}
    for text in gen.render_group_pages().values():
        for m in re.finditer(r"^`POST /v1/(?P<op>[a-z0-9_.]+)` · .*$", text, re.MULTILINE):
            lines[m.group("op")] = m.group(0)
    return lines


def _ops_the_gate_reads_the_replay_cache_for(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The ops a call with an idempotency key is looked up in the replay cache for, asked
    of the gate both transports call, with the cache read replaced by a recorder."""
    import asyncio

    from pydantic import BaseModel

    import server.core.idempotency as idempotency
    from server.operations import registry
    from server.transport import gates

    class _Input(BaseModel):
        text: str = ""

    reads: list[str] = []

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        reads.append(key)
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(idempotency, "check", _check)
    target = gates.Target(org="acme", namespace="n", named_namespace="n", register_namespace="n")

    async def _every_op() -> set[str]:
        read: set[str] = set()
        for op in registry.ALL_OPERATIONS:
            before = len(reads)
            await gates.idempotency_check(op, None, target, "k", _Input(), transport="http")
            if len(reads) > before:
                read.add(op.name)
        return read

    return asyncio.run(_every_op())


def test_the_kind_says_which_ops_answer_a_repeated_key_from_a_stored_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`idempotent` or `write` on an op that keeps no replay reads as "a repeated key gets
    the stored answer" for a call the server runs again; the mark follows the declarations,
    and every page that explains a repeated key names it."""
    from server.operations import registry

    replaying = _ops_the_gate_reads_the_replay_cache_for(monkeypatch)
    index = gen.render_operations()
    lines = _address_lines()
    kinds: dict[str, str] = {}
    for op in registry.ALL_OPERATIONS:
        row = next(r for r in index.splitlines() if r.startswith(f"| [`{op.name}`]("))
        kinds[op.name] = row.split(" | ")[-3]
        # The kind ends at the next separator: the line goes on with the audit and listing.
        on_line = re.search(r" · role `[a-z_]+` · (.+?)(?: · |$)", lines[op.name])
        assert on_line and on_line.group(1) == kinds[op.name], lines[op.name]

    said_to_replay = {name for name, kind in kinds.items() if kind in ("idempotent", "write")}
    assert said_to_replay == replaying, sorted(said_to_replay ^ replaying)

    no_replay_kinds = (gen.NO_REPLAY_KIND, gen.WRITE_NO_REPLAY_KIND)
    no_replay = {name for name, kind in kinds.items() if kind in no_replay_kinds}
    declared = {op.name for op in registry.ALL_OPERATIONS if not op.replays}
    read_only = {op.name for op in registry.ALL_OPERATIONS if op.read_only}
    for kind in no_replay_kinds:
        assert kind in kinds.values(), f"the registry has ops of kind {kind!r}"
    assert no_replay == declared - read_only, sorted(no_replay ^ (declared - read_only))
    # A read-only op stores no answer whatever it declares, and the legend says so of `read`.
    assert all(kinds[name] == "read" for name in declared & read_only)

    columns = next(line for line in index.splitlines() if line.startswith("Columns: "))
    assert "](http-api.md#idempotency)" in columns
    page = (gen.REFERENCE / "operations.md").read_text(encoding="utf-8")
    legend = page.split("## Reading the table\n", 1)[1].split("\n## ", 1)[0]
    for kind in sorted(set(kinds.values())):
        assert f"`{kind}`" in columns, kind
        assert f"\n  - `{kind}`: " in legend, f"docs/reference/operations.md: no bullet for {kind}"

    for name in ("http-api.md", "python-sdk.md", "typescript-sdk.md"):
        text = (gen.REFERENCE / name).read_text(encoding="utf-8")
        assert f"`{gen.NO_REPLAY_KIND}`" in text, f"docs/reference/{name}"
    http_api = (gen.REFERENCE / "http-api.md").read_text(encoding="utf-8")
    assert f"`{gen.WRITE_NO_REPLAY_KIND}`" in http_api, "docs/reference/http-api.md"


def _mcp_serves_somewhere(op) -> bool:
    """Whether `tools/call` answers the op on some connection: any op MCP does not hide,
    a hidden one where the upload switch serves it, and a hidden read of the assistant
    toolset. Asked of the functions the transport calls, not of the generator."""
    from server.operations.toolsets import MCP_ASSISTANT_OPS, hidden_from_mcp

    if not hidden_from_mcp(op.name, code_upload_tools=True):
        return True
    return op.name in MCP_ASSISTANT_OPS and op.read_only


def test_no_mcp_tool_is_named_for_an_op_mcp_does_not_serve() -> None:
    """A line that carries `loom_<op>` for an op `tools/call` refuses on every connection
    sends a reader to a tool that does not exist; the index marks the same ops `hidden`."""
    from server.operations import registry
    from server.operations.toolsets import _MCP_HIDDEN_OPS

    lines = _address_lines()
    assert set(lines) == {op.name for op in registry.ALL_OPERATIONS}
    unserved = [op for op in registry.ALL_OPERATIONS if not _mcp_serves_somewhere(op)]
    assert unserved, "the registry has ops MCP hides everywhere"
    for op in registry.ALL_OPERATIONS:
        line = lines[op.name]
        if op in unserved:
            assert " · not served over MCP · " in line and "loom_" not in line, line
        else:
            assert f" · MCP `{op.mcp_tool_name}`" in line and "not served" not in line, line

    index = gen.render_operations()
    for op in registry.ALL_OPERATIONS:
        row = next(r for r in index.splitlines() if r.startswith(f"| [`{op.name}`]("))
        cell = row.split(" | ")[-2]
        assert (cell == "hidden") == (op.name in _MCP_HIDDEN_OPS), row
        assert cell in {"yes", "no", "hidden"}, row
    for intro in (index, gen.render_group("memory", gen._op_groups()["memory"])):
        assert "and, unless its line says otherwise, as the MCP tool `loom_<op>`" in intro


def test_an_op_served_in_one_place_names_the_place() -> None:
    """A hidden op one kind of connection serves names that connection: a bare tool name
    reads as a tool every connection calls, and no tool name as one none does."""
    from server.operations import registry
    from server.operations.toolsets import _MCP_HIDDEN_OPS
    from server.settings import Settings

    lines = _address_lines()
    assistant = " on the `assistant` toolset only · "
    upload = " where `LOOM_MCP_CODE_UPLOAD_TOOLS` is set · "
    assert "mcp_code_upload_tools" in Settings.model_fields  # the switch the line names
    assert f"MCP `loom_memory_search`{assistant}" in lines["memory.search"]
    # Callable by name on every listing: the plain address, as any op MCP serves.
    assert "MCP `loom_knowledge_search` · " in lines["knowledge.search"]
    assert f"MCP `loom_code_scip_ingest`{upload}" in lines["code.scip_ingest"]
    assert f"MCP `loom_code_scip_status`{upload}" in lines["code.scip_status"]
    assert f"MCP `loom_code_paths_ingest`{upload}" in lines["code.paths_ingest"]
    assert f"MCP `loom_code_paths_status`{upload}" in lines["code.paths_status"]
    for op in registry.ALL_OPERATIONS:
        line = lines[op.name]
        one_place = op.name in _MCP_HIDDEN_OPS and _mcp_serves_somewhere(op)
        assert one_place == (assistant in line or upload in line), line
        # The place says where the op is listed too: no second clause about `all`.
        assert not (op.name in _MCP_HIDDEN_OPS and "not listed under" in line), line


def _option(*spellings: str, action: str = "_StoreAction") -> dict:
    return {"option_strings": list(spellings), "dest": "x", "action": action, "metavar": None}


def _positional(dest: str, metavar: object = None) -> dict:
    return {"option_strings": [], "dest": dest, "action": "_StoreAction", "metavar": metavar}


def test_cli_flags_leave_out_every_help_option() -> None:
    """A parser with its own help action (`loom call`) lists no `--help` either."""
    node = {"arguments": [_option("-h", "--help", action="_CallHelp"), _option("--namespace")]}
    assert gen._flags(node) == "`--namespace`"


@pytest.mark.parametrize(
    ("argument", "cell"),
    [
        (_positional("key", "KEY"), "`<KEY>`"),
        # A pipe in a name would end the table cell.
        (_positional("ref", "EVENT_ID|MEMORY_KEY"), "`<EVENT_ID\\|MEMORY_KEY>`"),
        # argparse takes a tuple of names for `nargs=2`; the snapshot holds it as a list.
        (_positional("pair", ["A", "B"]), "`<pair>`"),
    ],
)
def test_cli_flags_name_a_positional(argument: dict, cell: str) -> None:
    assert gen._flags({"arguments": [argument]}) == cell


def test_cli_flags_end_with_the_fields_of_the_op_a_command_declares() -> None:
    arguments = [_option("--namespace"), _option("--json")]
    plain = gen._flags({"arguments": arguments})
    assert plain == "`--namespace`, `--json`"
    assert gen._flags({"arguments": arguments, "defaults": {"command": "list"}}) == plain
    declared = {"arguments": arguments, "defaults": {"tokens_op": "knowledge.reports.list"}}
    assert gen._flags(declared) == (
        f"{plain}, `name=value` [fields](#operation-fields) of `knowledge.reports.list`"
    )
    assert gen.CLI_FIELDS_ANCHOR == "#operation-fields"


@pytest.mark.parametrize(
    ("spellings", "shown"),
    [
        (("--yes", "-y"), "`--yes`"),
        (("-o", "--output"), "`--output`"),
        (("--server-url", "--server"), "`--server`"),
        (("-l",), "`-l`"),
    ],
)
def test_cli_flags_show_the_long_spelling(spellings: tuple[str, ...], shown: str) -> None:
    """An option is listed by its last long spelling, and by a short one only when it
    has no other."""
    assert gen._flags({"arguments": [_option(*spellings)]}) == shown


def test_a_pinned_op_line_names_its_contract_and_the_rows_are_listed() -> None:
    pages = gen.render_group_pages()
    assert (
        "`POST /v1/knowledge.get` · MCP `loom_fetch` · role `viewer` · read · contract 1 (stable)"
        in (pages["knowledge.md"].splitlines())
    )
    assert any(
        line.startswith("`POST /v1/search.query` · ") and line.endswith(" · contract 1 (stable)")
        for line in pages["search.md"].splitlines()
    )
    rows = gen.render_deprecations().splitlines()
    assert rows[:2] == [
        "| Op | Field | Side | Status | Contract | Instead |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    ops = [row.split(" | ")[0] for row in rows[2:]]
    assert ops == sorted(ops)
    assert [row.split(" | ")[:5] for row in rows[2:] if row.startswith("| `knowledge.get`")] == [
        ["| `knowledge.get`", "`coverage`", "output", "changed", "2"],
        ["| `knowledge.get`", "`items`", "output", "changed", "2"],
    ]
