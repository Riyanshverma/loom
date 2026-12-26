"""The input fields of a stable op that hand-written TypeScript SDK code cannot send,
held to a baseline.

The generated `client.<group>.<method>` takes the op's body type and sends every field.
Hand-written code that posts a stable op (an op with a contract) by its name
(`agent.call("knowledge.get", {...})`) or its route (`"/v1/knowledge.get"`, or in
backticks) builds the body itself, so a field added to the op reaches it only when someone
writes it there. This census lists, per file of `sdk/typescript/src` and stable op the file
names, the input fields the file's text never names, and fails when the list differs from
`sdk_ts_field_census.json` beside this file. A call whose body is a name, or an object
literal that spreads one at its top level (`{ ...input }`, `{ key, ...rest }`), passes a
body its caller built and sends every field. A name followed by `:` is the next key of an
object literal that holds the op name (`{ op: "knowledge.get", limit: 3 }`), which sends
only the fields the file names.

What the census cannot see:

- The comparison is by name over the whole file: a field named anywhere in it counts as
  sendable, even in a comment or another call.
- An op reached through a name bound elsewhere (a constant holding the op name, a table)
  or a template literal that builds the route (`/v1/${op}`) is not found.
- A body that is a name counts as one its caller built, even when the name is bound to an
  object literal in the same file, such as a callback's parameter: the fields that literal
  leaves out are not found.
- Generated modules (`src/generated/`) and tests (`*.test.ts`) are left out.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection
from pathlib import Path

from scripts.codegen.common import contract_fields
from scripts.gates import ratchet
from server.core.paths import REPO_ROOT
from server.operations.registry import ALL_OPERATIONS

BASELINE = REPO_ROOT / "tests/unit/sdk_ts_field_census.json"
SRC = REPO_ROOT / "sdk/typescript/src"

_STABLE = {op.name: op for op in ALL_OPERATIONS if op.contract}


def _fields(op: str) -> set[str]:
    """The input fields of stable op `op` a call sends: every one but the identity and
    transport keys the client adds."""
    return set(contract_fields(_STABLE[op]))


def _sources(src: Path) -> list[Path]:
    return sorted(
        path
        for path in src.rglob("*.ts")
        if "generated" not in path.relative_to(src).parts and not path.name.endswith(".test.ts")
    )


def _reference(ops: Collection[str]) -> re.Pattern[str]:
    """A string literal naming one of `ops` or its route, and the start of the argument
    after it: `{` for an object literal, or a whole name not followed by `:` for a body the
    caller built."""
    names = "|".join(re.escape(op) for op in sorted(ops))
    # A backtick quotes only a route: a bare op name in backticks is a comment's code span.
    literal = rf"""(["']|`(?=/v1/))(?:/v1/)?({names})\1"""
    body = r"\{|[A-Za-z_$][\w$]*(?![\w$]|\s*:)"
    return re.compile(rf"{literal}\s*(?:,\s*({body}))?")


# A comment, a string, a spread or a bracket: what `_spreads` reads of an object literal.
_TOKENS = re.compile(
    r"""//[^\n]*|/\*.*?\*/|(["'`])(?:\\.|(?!\1).)*\1|\.\.\.|[{}()\[\]]""", re.DOTALL
)


def _spreads(text: str, start: int) -> bool:
    """Whether the object literal that opens at `text[start]` spreads a value at its top
    level, wherever in it, so it sends every field its caller set. A spread inside a nested
    call, array or object, or inside a string, does not count."""
    depth = 0
    for token in _TOKENS.finditer(text, start):
        match token.group():
            case "{" | "(" | "[":
                depth += 1
            case "}" | ")" | "]":
                depth -= 1
                if depth == 0:
                    return False
            case "..." if depth == 1:
                return True
    return False


def missing_rows(
    src: Path,
    ops: Collection[str] = tuple(_STABLE),
    fields: Callable[[str], set[str]] = _fields,
) -> set[str]:
    """One `<file>::<op>::<field>` for every input field of a stable op a file names
    whose text never names the field; none for an op the file posts a built body to."""
    pattern = _reference(ops)
    rows: set[str] = set()
    for path in _sources(src):
        text = path.read_text(encoding="utf-8")
        named: dict[str, bool] = {}
        for match in pattern.finditer(text):
            op, body = match.group(2), match.group(3)
            built = body is not None and (body != "{" or _spreads(text, match.start(3)))
            named[op] = named.get(op, False) or built
        file = path.relative_to(src).as_posix()
        for op, built in named.items():
            if built:
                continue
            rows |= {
                f"{file}::{op}::{field}"
                for field in fields(op)
                if not re.search(rf"\b{re.escape(field)}\b", text)
            }
    return rows


def difference(found: set[str], baseline: set[str]) -> str:
    """Why `found` is not `baseline`, with the edit that settles it; empty when equal."""
    add, gone = sorted(found - baseline), sorted(baseline - found)
    if not add and not gone:
        return ""
    lines = [
        "A row of tests/unit/sdk_ts_field_census.json is `<file>::<op>::<field>`: an input "
        "field of a stable op that the hand-written file posting it never names.",
    ]
    if add:
        lines += [
            "",
            "Found and not in the baseline. For each row, send the field from that call when "
            "its caller sets it, or add the row when the call leaves the field to the "
            "generated `client.<group>.<method>`:",
            *(f'  "{row}": 1,' for row in add),
        ]
    if gone:
        lines += [
            "",
            "In the baseline and not found: the file names the field now, or no longer "
            "posts the op. Delete each row:",
            *(f"  {row}" for row in gone),
        ]
    return "\n".join(lines)


def test_the_baseline_lists_every_field_hand_written_code_cannot_send() -> None:
    """Fails when a stable op gains a field a hand-written call never names, or when a row
    outlives the field or the call it records."""
    found = missing_rows(SRC)
    # A scan that finds nothing would pass against an emptied baseline.
    assert any(row.startswith("publication.ts::knowledge.get::") for row in found)
    message = difference(found, set(ratchet.load_baseline(BASELINE)))
    assert not message, message


def test_the_baseline_is_in_the_form_write_baseline_writes(tmp_path: Path) -> None:
    rows = ratchet.load_baseline(BASELINE)
    assert set(rows.values()) == {1}
    canonical = tmp_path / BASELINE.name
    ratchet.write_baseline(canonical, rows)
    assert BASELINE.read_text(encoding="utf-8") == canonical.read_text(encoding="utf-8")


def _tree(root: Path, files: dict[str, str]) -> Path:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return root


def test_a_literal_body_misses_the_fields_the_file_never_names(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "read.ts": 'await agent.call("thing.get", { name, limit: 3 });\n',
            "route.ts": 'await transport.post("/v1/thing.get", { name: "a" });\n',
            "template.ts": "await transport.post(`/v1/thing.get`, { limit: 3 });\n",
            "entry.ts": 'await agent.batch([{ op: "thing.get", name: "a" }]);\n',
        },
    )
    rows = missing_rows(src, ["thing.get"], lambda _op: {"name", "limit", "cursor"})
    assert rows == {
        "read.ts::thing.get::cursor",
        "route.ts::thing.get::cursor",
        "route.ts::thing.get::limit",
        "template.ts::thing.get::cursor",
        "template.ts::thing.get::name",
        "entry.ts::thing.get::cursor",
        "entry.ts::thing.get::limit",
    }


def test_a_body_the_caller_built_sends_every_field(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "named.ts": 'await agent.call("thing.get", body);\n',
            "spread.ts": 'await agent.call("thing.get", { ...input, name });\n',
            "trailing.ts": 'await agent.call("thing.get", { name: f({ a }), ...rest } as T);\n',
        },
    )
    assert missing_rows(src, ["thing.get"], lambda _op: {"name", "cursor"}) == set()


def test_a_spread_below_the_literal_s_top_level_sends_only_named_fields(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "call.ts": 'await agent.call("thing.get", { name: f(...args) });\n',
            "array.ts": 'await agent.call("thing.get", { name: [...names] });\n',
            "text.ts": 'await agent.call("thing.get", { name: "...rest}" });\n',
            "comment.ts": "agent.call(\"thing.get\", {\n  name, // the caller's\n});\nlog('...');\n",
        },
    )
    assert missing_rows(src, ["thing.get"], lambda _op: {"name", "cursor"}) == {
        "call.ts::thing.get::cursor",
        "array.ts::thing.get::cursor",
        "text.ts::thing.get::cursor",
        "comment.ts::thing.get::cursor",
    }


def test_generated_modules_tests_and_other_ops_are_left_out(tmp_path: Path) -> None:
    src = _tree(
        tmp_path,
        {
            "generated/ops.ts": 'export const A = "thing.get";\n',
            "read.test.ts": 'await agent.call("thing.get", { name });\n',
            "other.ts": 'await agent.call("thing.list", { name });\n',
            "doc.ts": "// `thing.get`, as the server answers it\n",
            "span.ts": "/** A whole `thing.get`, so it reads every part. */\n",
        },
    )
    assert missing_rows(src, ["thing.get"], lambda _op: {"name", "cursor"}) == set()


def test_a_difference_prints_the_rows_to_add_and_the_rows_to_delete() -> None:
    both = difference({"a.ts::t.get::x", "a.ts::t.get::y"}, {"a.ts::t.get::y", "a.ts::t.get::z"})
    assert '  "a.ts::t.get::x": 1,' in both.splitlines()
    assert both.index("Found and not in the baseline") < both.index("In the baseline and not found")
    assert "  a.ts::t.get::z" in both.splitlines()
    assert "a.ts::t.get::y" not in both
    assert difference({"a.ts::t.get::x"}, {"a.ts::t.get::x"}) == ""
