"""Python excerpts keep original checkout locations and never run the supplied code."""

from __future__ import annotations

from collections import Counter
from dataclasses import FrozenInstanceError
from typing import Any

import pytest
from loom.python_excerpt import ExcerptLine, PythonExcerpt, python_edit_excerpt


def test_qualified_method_keeps_owner_signature_and_original_locations() -> None:
    source = '''from collections import deque
import uninstalled_module
raise AssertionError("source was executed")

class Writer:
    def read(self):
        return None

class Reader:
    @staticmethod
    async def read(
        key,
    ):
        """Read a record."""
        # A comment with a line separator\u2028inside it.
        return deque([key])
'''.replace("\n", "\r\n")
    path = "pkg/reader.py"
    excerpt = python_edit_excerpt("Fix pkg.Reader.read()", [(path, 6)], {path: source})
    assert (
        excerpt.context
        == """# pkg/reader.py
from collections import deque
# Reader.read
    async def read(
        key,
    ):
    # ...
        return deque([key])"""
    )
    assert excerpt.lines == (
        ExcerptLine(path, 1, "from collections import deque", None, False),
        ExcerptLine(path, 11, "    async def read(", "Reader.read", False),
        ExcerptLine(path, 12, "        key,", "Reader.read", False),
        ExcerptLine(path, 13, "    ):", "Reader.read", False),
        ExcerptLine(path, 16, "        return deque([key])", "Reader.read", True),
    )
    with pytest.raises(FrozenInstanceError):
        excerpt.lines[0].text = "changed"
    with pytest.raises(FrozenInstanceError):
        excerpt.context = "changed"


@pytest.mark.parametrize(
    "decorator", ["@cache\n", "@(\n    cache\n)\n", "@cache\n@option(\n    key,\n)\n"]
)
def test_preview_start_at_a_decorator_selects_its_owner(decorator: str) -> None:
    source = "def first():\n    return 0\ndef second():\n    return 1\n"
    source += decorator + "def target():\n    return 2\n"
    result = python_edit_excerpt("where", [("a.py", 5)], {"a.py": source})
    target = [line for line in result.lines if line.method == "target"]
    start = 5 + decorator.count("\n")
    assert target == [
        ExcerptLine("a.py", start, "def target():", "target", False),
        ExcerptLine("a.py", start + 1, "    return 2", "target", True),
    ]
    assert "@" not in result.context


@pytest.mark.parametrize(
    ("hit", "compress"), [(1, True), (2, False), (4, True), (5, False), (7, True), (8, False)]
)
def test_only_helper_declaration_starts_allow_compression(hit: int, compress: bool) -> None:
    sources = {
        "reader.py": """class Reader:
    async def read(self, data):
        value = await decode(data)
        return value.strip()
""",
        "codec.py": """@(
    cache
)
@option(
    key,
)
async def decode(data):
    return data.decode()
""",
    }
    result = python_edit_excerpt("Reader.read", [("reader.py", 2), ("codec.py", hit)], sources)
    assert [line.number for line in result.lines if line.method == "decode"] == [7, 8]
    assert ("return value.strip()" not in result.context) is compress


def test_a_decorator_spelling_in_a_string_has_no_owner() -> None:
    source = '''def first():
    return 0
def second():
    return 1
label = """
@cache
"""
def target():
    return 2
'''
    result = python_edit_excerpt("where", [("a.py", 6)], {"a.py": source})
    assert {line.method for line in result.lines} == {"first", "second"}


def test_a_unique_call_frees_space_for_the_helper_in_the_same_file() -> None:
    caller = """class Reader:
    def read(self, value):
        if not value:
            return None
        result = decode(value)
        self.last = result
        return result
"""
    helper = "def decode(value):\n" + "    value = value.strip()\n" * 50
    hits = [("read.py", 2), ("read.py", 8)]
    sources = {"read.py": caller + helper}
    compact = python_edit_excerpt("Reader.read", hits, sources)
    full = python_edit_excerpt("Reader.read", hits, sources, compress_callers=False)
    assert len(compact.lines) == len(full.lines) == 32
    assert [line.number for line in compact.lines if line.method == "Reader.read"] == [2, 5]
    assert [line.number for line in full.lines if line.method == "Reader.read"] == list(range(2, 8))
    assert compact.lines[-1].number == full.lines[-1].number + 4
    assert "    # ...\n        result = decode(value)\n    # ...\n# decode" in compact.context
    assert compact.context.endswith("    # ...")


@pytest.mark.parametrize(
    ("code", "line"),
    [
        ("decode(value) + decode(value)", 1),
        ("decode(value)", 2),
        ("decode(\n            value\n        )", 1),
    ],
)
def test_multiple_calls_body_hits_and_split_calls_keep_the_caller(code: str, line: int) -> None:
    sources = {
        "read.py": f"class Reader:\n    def read(self, value):\n        value = value.strip()\n        return {code}\n",
        "helper.py": "def decode(value):\n    return value\n",
    }
    excerpt = python_edit_excerpt("Reader.read", [("read.py", 2), ("helper.py", line)], sources)
    assert "value = value.strip()" in excerpt.context
    assert "# decode" in excerpt.context


def test_a_named_sibling_beats_call_text_and_nested_scopes() -> None:
    source = """class Reader:
    def read(self):
        label = "other()"
        def nested():
            return other()
        return self._read(label)
    def _read(self, label):
        return label
def other():
    return 1
"""
    excerpt = python_edit_excerpt("Reader.read", [("read.py", 9)], {"read.py": source})
    assert {line.method for line in excerpt.lines} == {"Reader.read", "Reader._read"}
    assert [line.number for line in excerpt.lines if not line.editable] == [2, 4, 7]


def test_a_type_question_keeps_its_short_data_model_methods() -> None:
    methods = ["__len__", "__bool__", "__repr__", "__hash__"]
    source = "class Buffer:\n" + "".join(
        f"    def {name}(self):\n        return 1\n" for name in methods
    )
    excerpt = python_edit_excerpt("Buffer length", [("buffer.py", 1)], {"buffer.py": source})
    assert {line.method for line in excerpt.lines} == {f"Buffer.{name}" for name in methods}


def test_crowded_type_keeps_the_branch_after_an_early_return() -> None:
    names = "str bytes bool len hash int float abs pos neg iter reversed".split()
    accessors = "".join(f"    def __{name}__(self):\n        return self.value\n" for name in names)
    source = (
        "class Packet:\n"
        + accessors
        + """    def __init__(self, value):
        self.value = value
        self.size = len(value)
        self.first = value[0]
        self.last = value[-1]
    def __eq__(self, other):
        if other is None:
            return False
        return self.value == other.value
    def __ne__(self, other):
        same = self == other
        return not same
"""
    )
    result = python_edit_excerpt("Packet", [("packet.py", 1)], {"packet.py": source})
    assert len(result.lines) == 32
    assert [line.number for line in result.lines if line.method == "Packet.__eq__"] == [
        31,
        32,
        33,
        34,
    ]
    assert "# ..." not in result.context


def test_three_files_share_a_limit_including_imports_and_a_called_helper() -> None:
    def long(name: str, last: str) -> str:
        return f"import os\ndef {name}():\n" + "    step()\n" * 60 + f"    return {last}\n"

    sources = {
        "b.py": long("parse", "value"),
        "a.py": long("dispatch", "payload()"),
        "c.py": long("payload", "value"),
    }
    hits = (("a.py", 2), ("b.py", 2), ("c.py", 2))
    excerpt = python_edit_excerpt("dispatch() and parse()", hits, sources, compress_callers=False)
    assert len(excerpt.lines) == 42
    counts = Counter(line.path for line in excerpt.lines)
    assert list(counts) == ["a.py", "b.py", "c.py"]
    assert all(3 <= n <= 32 for n in counts.values())
    assert sum(line.method is None for line in excerpt.lines) == 3
    assert len({(line.path, line.number) for line in excerpt.lines}) == len(excerpt.lines)
    for line in excerpt.lines:
        assert line.text == sources[line.path].split("\n")[line.number - 1]


def _wide(name: str, count: int, body: str = "    return arg0\n") -> str:
    args = "".join(f"    arg{i},\n" for i in range(count))
    return f"import os\ndef {name}(\n{args}):\n{body}"


def test_import_yields_to_a_signature_and_body_that_fill_the_file_limit() -> None:
    result = python_edit_excerpt("read()", [("a.py", 2)], {"a.py": _wide("read", 29)})
    assert [line.number for line in result.lines] == list(range(2, 34))
    assert result.lines[-1] == ExcerptLine("a.py", 33, "    return arg0", "read", True)
    assert "import os" not in result.context


@pytest.mark.parametrize(("args", "keep_import"), [(1, True), (28, True), (29, False)])
def test_long_body_keeps_the_import_when_there_is_room(args: int, keep_import: bool) -> None:
    source = _wide("read", args, "    step()\n" * 50 + "    return decode(arg0)\n")
    result = python_edit_excerpt("read() decode", [("a.py", 2)], {"a.py": source})
    assert len(result.lines) == 32
    assert (result.lines[0].text == "import os") is keep_import
    assert result.lines[-1].text == "    return decode(arg0)"
    assert "# ..." in result.context


@pytest.mark.parametrize(
    ("args", "helper", "imports"), [(18, False, []), (17, False, ["a.py"]), (16, True, [])]
)
def test_methods_share_the_total_limit_before_imports(
    args: int, helper: bool, imports: list[str]
) -> None:
    sources = {
        "a.py": _wide("dispatch", 18, "    return payload(arg0)\n"),
        "b.py": _wide("parse", args),
    }
    if helper:
        sources["c.py"] = "import os\ndef payload(value):\n    return value\n"
    hits = [(path, 2) for path in sources]
    result = python_edit_excerpt("dispatch() and parse()", hits, sources)
    assert len(result.lines) == 42
    assert [line.path for line in result.lines if line.method is None] == imports
    for path, source in sources.items():
        numbers = [line.number for line in result.lines if line.path == path and line.method]
        assert numbers == list(range(2, len(source.splitlines()) + 1))


def test_signature_that_leaves_no_room_for_a_body_does_not_consume_the_import() -> None:
    source = _wide("read", 30)
    hits = [("a.py", 2)]
    assert python_edit_excerpt("read()", hits, {"a.py": source}) == PythonExcerpt((), "")
    source += "def fallback():\n    return 1\n"
    result = python_edit_excerpt("read()", hits, {"a.py": source})
    assert [line.method for line in result.lines] == [None, "fallback", "fallback"]


def test_window_follows_query_terms_then_the_nearest_hit() -> None:
    source = "def dispatch():\n" + "    step()\n" * 80 + "    return check_boxes()\n"
    hits = [("form.py", 40)]
    sources = {"form.py": source}
    topic = python_edit_excerpt("checking boxes", hits, sources)
    anchor = python_edit_excerpt("where", hits, sources)
    assert [line.number for line in topic.lines] == [1, *range(52, 83)]
    assert [line.number for line in anchor.lines] == [1, *range(25, 56)]


@pytest.mark.parametrize(
    ("query", "target"),
    [
        ("When is the region cached for Game-Region data?", 'return fields["game-region"]'),
        ("When is the region cached for hex-encoded data?", "return hexencode(value)"),
        (
            "When is the region cached for local games with alternate codes?",
            '"""Read local games."""\n    return self.alternate_code',
        ),
    ],
)
def test_a_phrase_in_the_implementation_can_outweigh_the_hit(query: str, target: str) -> None:
    source = f"""def region():
    return default
def cached_region():
    return cache
def load():
    {target}
"""
    result = python_edit_excerpt(query, [("a.py", 1)], {"a.py": source})
    assert "load" in {line.method for line in result.lines}
    assert "local games" not in result.context


@pytest.mark.parametrize(
    "body",
    [
        '"""Read local games."""\n    # alternate_code\n    return default',
        '"""Read local games."""\n    return "alternate_code"',
        '"""Read local games."""\n    def nested():\n        return alternate_code\n    return default',
        '"""Read local games."""\n    return default',
        "return alternate_code",
    ],
)
def test_a_phrase_needs_support_from_code_and_docs(body: str) -> None:
    source = f"""def region():
    return default
def cached_region():
    return cache
def load():
    {body}
"""
    question = "When is the region cached for local games with alternate codes?"
    result = python_edit_excerpt(question, [("a.py", 1)], {"a.py": source})
    assert "load" not in {line.method for line in result.lines}


def test_an_explicit_name_keeps_priority_over_an_unrelated_literal() -> None:
    source = """def first():
    return data
def second():
    return "game-region"
def third():
    return "game-region"
"""
    result = python_edit_excerpt("Check first() for Game-Region", [("a.py", 3)], {"a.py": source})
    assert "first" in {line.method for line in result.lines}


@pytest.mark.parametrize(
    ("target", "methods"),
    [
        ("GET", {"Handler.GET", "metadata"}),
        ("GET()", {"Handler.GET", "metadata"}),
        ("Handler", {"Handler.GET", "Handler.POST"}),
        ("API", {"metadata"}),
    ],
)
def test_a_literal_preserves_a_named_declaration_or_owner(target: str, methods: set[str]) -> None:
    source = """class Handler:
    def GET(self):
        return self.region
    def POST(self):
        return self.region
def metadata():
    return headers["game-region"]
"""
    query = f"How does {target} process the Game-Region?"
    result = python_edit_excerpt(query, [("a.py", 2)], {"a.py": source})
    assert {line.method for line in result.lines} == methods


@pytest.mark.parametrize(
    ("phrase", "partner"),
    [
        ("How does Handler process Game-Region?", "Handler.region"),
        ("How does GET in Handler process Game-Region?", "Handler.GET"),
    ],
)
def test_a_label_selects_a_method_within_a_named_owner(phrase: str, partner: str) -> None:
    source = """class Handler:
    def region(self):
        return self.value
    def game(self):
        return self.value
    def metadata(self):
        return headers["game-region"]
    def GET(self):
        return self.value
class Client:
    def game_region(self):
        return headers["game-region"]
"""
    result = python_edit_excerpt(phrase, [("a.py", 2)], {"a.py": source})
    assert {line.method for line in result.lines} == {"Handler.metadata", partner}


@pytest.mark.parametrize(
    "query",
    [
        "Check the parse method in Handler for Game-Region",
        "Fix `parse` in Handler for Game-Region",
        "Use parse in Handler for Game-Region",
        "Fix parse for Game-Region",
        "Check `parse` with Game-Region",
        'Check "parse" for Game-Region',
    ],
)
def test_a_lowercase_method_keeps_priority_over_labels(query: str) -> None:
    source = """class Handler:
    def region(self):
        return self.value
    def parse(self):
        return self.value
    def metadata(self):
        return headers["game-region"]
    def other(self):
        return headers["game-region"]
"""
    result = python_edit_excerpt(query, [("a.py", 2)], {"a.py": source})
    assert {line.method for line in result.lines} == {"Handler.parse", "Handler.metadata"}


@pytest.mark.parametrize("label", ["Game-Region", "Remote-Game-Region", "Region-Game"])
def test_a_label_component_is_an_owner_only_when_named_separately(label: str) -> None:
    source = f"""class Handler:
    def region(self):
        return self.value
    def game(self):
        return self.value
class Game:
    def send(self):
        return headers["{label.lower()}"]
    def decode(self):
        return headers["{label.lower()}"]
"""
    for target, expected in (
        ("Handler", {"Handler.region", "Handler.game"}),
        ("Game", {"Game.send", "Game.decode"}),
    ):
        query = f"How does {target} process {label}?"
        result = python_edit_excerpt(query, [("a.py", 2)], {"a.py": source})
        assert {line.method for line in result.lines} == expected


@pytest.mark.parametrize(
    ("expression", "method"),
    [
        ("1-discount()", "discount"),
        ("base-discount()", "discount"),
        ("value - discount()", "discount"),
        ("1-Savings.rate()", "Savings.rate"),
        ("price-Savings.rate()", "Savings.rate"),
        ("1-Savings.rate", "Savings.rate"),
    ],
)
def test_subtraction_preserves_an_explicit_reference(expression: str, method: str) -> None:
    source = """def discount():
    return 0.3
def read():
    return fields["unit-price"]
def save():
    return fields["unit-price"]
class Savings:
    def rate(self):
        return self.value
class Bill:
    def rate(self):
        return fields["unit-price"]
"""
    query = f"Why does {expression} give the wrong Unit-Price?"
    result = python_edit_excerpt(query, [("a.py", 1)], {"a.py": source})
    assert method in {line.method for line in result.lines}
    if method == "Savings.rate":
        assert {line.method for line in result.lines} == {method}


@pytest.mark.parametrize(
    "expression",
    ["1-discount()", "discount()-Savings.rate()", "`discount` and Savings.rate()"],
)
def test_an_explicit_function_survives_competing_names_and_calls(expression: str) -> None:
    source = """def discount():
    return 0.3
def calculate_wrong_unit_price():
    return fields["unit-price"]
def wrong_unit_price():
    return fields["unit-price"]
class Savings:
    def rate(self):
        return self.value
"""
    query = f"Why does {expression} calculate the wrong Unit-Price?"
    result = python_edit_excerpt(query, [("a.py", 5)], {"a.py": source})
    methods = {line.method for line in result.lines}
    assert "discount" in methods
    if "Savings" in expression:
        assert methods == {"discount", "Savings.rate"}


@pytest.mark.parametrize("name", ["`parse`", "'parse'", '"parse"'])
def test_quoted_function_stays_with_the_label_on_its_result(name: str) -> None:
    source = """def parse(data):
    return Handler(data).metadata()
class Handler:
    def __init__(self, data):
        self.data = data
    def metadata(self):
        return self.data["game-region"]
"""
    query = f"Why does {name} miss Game-Region on a Handler?"
    result = python_edit_excerpt(query, [("a.py", 1)], {"a.py": source})
    assert {line.method for line in result.lines} == {
        "parse",
        "Handler.metadata",
        "Handler.__init__",
    }


def test_a_quoted_homonym_on_the_named_type_keeps_priority() -> None:
    source = """def parse(data):
    return data
class Handler:
    def parse(self):
        return self.data
    def metadata(self):
        return self.data["game-region"]
"""
    query = "Why does `parse` miss Game-Region on a Handler?"
    result = python_edit_excerpt(query, [("a.py", 1)], {"a.py": source})
    assert {line.method for line in result.lines} == {"Handler.parse", "Handler.metadata"}


def test_a_literal_on_a_homonym_cannot_replace_a_qualified_method() -> None:
    source = """class Client:
    def GET(self):
        return self.headers["game-region"]
class Handler:
    def GET(self):
        return self.region
"""
    query = "How does Handler.GET process the Game-Region?"
    result = python_edit_excerpt(query, [("a.py", 2)], {"a.py": source})
    assert {line.method for line in result.lines} == {"Handler.GET"}


def test_repeated_method_name_needs_the_owner() -> None:
    source = """class Window:
    def save(self):
        return self.parent
    def open(self):
        return self.parent
class Dialog:
    def open(self):
        return self.window.open()
class Panel:
    def open(self):
        return self.window.open()
"""
    question = "After saving a panel window, open it twice. Does open reuse the parent?"
    result = python_edit_excerpt(question, [("a.py", 2)], {"a.py": source})
    assert "Panel.open" in {line.method for line in result.lines}
    assert "Window.open" not in {line.method for line in result.lines}
    assert "Dialog.open" not in {line.method for line in result.lines}


def test_a_window_keeps_evidence_before_the_strongest_line() -> None:
    source = (
        "def parse():\n    left = width[0]\n    right = width[1]\n"
        + "    step()\n" * 22
        + "    check_range_bounds()\n"
        + "    step()\n" * 50
    )
    question = "Check range bounds after reading width"
    result = python_edit_excerpt(question, [("a.py", 1)], {"a.py": source})
    assert len(result.lines) == 32
    assert "left = width[0]" in result.context
    assert "right = width[1]" in result.context
    assert "check_range_bounds()" in result.context


def test_long_and_control_lines_are_omitted_without_splitting_or_rewriting_source() -> None:
    source = "def label():\n    a = 'a\x1bb'\n    b = '" + ("b" * 221) + "'\n    return a + b  "
    excerpt = python_edit_excerpt("label", [("a.py", 1)], {"a.py": source})
    assert [line.number for line in excerpt.lines] == [1, 4]
    assert excerpt.context.endswith("    # ...\n    return a + b  ")


def test_no_eligible_function_gives_no_source() -> None:
    source = 'import sys\nclass Example:\n    def explain(self):\n        """Only a docstring."""\n'
    assert python_edit_excerpt("Example", [("a.py", 2)], {"a.py": source}) == PythonExcerpt((), "")


@pytest.mark.parametrize("prefix", ["\n", "# note\n"])
def test_blank_and_comment_lines_do_not_widen_a_function(prefix: str) -> None:
    source = prefix * 1025 + "def read():\n    return 1\n"
    result = python_edit_excerpt("read", [("a.py", 1026)], {"a.py": source})
    assert [line.number for line in result.lines] == [1026, 1027]


def test_comments_and_nonterminating_newlines_count_toward_the_file_limit() -> None:
    source = "#\n" * 33_000 + "def read():\n    return 1\n"
    with pytest.raises(ValueError, match="token limit"):
        python_edit_excerpt("read", [("a.py", 33_001)], {"a.py": source})


def test_continuation_lines_share_a_single_expression_limit() -> None:
    # Four tokens in the assignment and brackets, two per element.
    def source(size: int) -> str:
        return "items = [\n" + "    1,  # item\n" * size + "]\ndef read():\n    return items\n"

    result = python_edit_excerpt("read", [("a.py", 1)], {"a.py": source(510)})
    assert result.lines[-1].text == "    return items"
    with pytest.raises(ValueError, match="token limit"):
        python_edit_excerpt("read", [("a.py", 1)], {"a.py": source(511)})


@pytest.mark.parametrize(
    "path",
    [
        "../a.py",
        "/a.py",
        "a//b.py",
        "a\\b.py",
        "-a.py",
        "a\nb.py",
        "x.txt",
        ".py",
        "x" * 1022 + ".py",
    ],
)
def test_bad_paths_are_rejected_even_if_the_key_matches(path: str) -> None:
    with pytest.raises(ValueError):
        python_edit_excerpt("read", [(path, 1)], {path: "pass"})


@pytest.mark.parametrize(
    "hits",
    [
        None,
        [],
        {("a.py", 1)},
        [["a.py"]],
        [("a.py", 1, 2)],
        [("a.py", 1)] * 2,
        [("a.py", n) for n in range(1, 5)],
        [(None, 1)],
        [("a.py", True)],
        [("a.py", 0)],
        [("a.py", 5)],
        [("a.py", 1.0)],
    ],
)
def test_only_bounded_ordered_physical_locations_are_accepted(hits: Any) -> None:
    with pytest.raises(ValueError):
        python_edit_excerpt("read", hits, {"a.py": "pass\n" * 4})


@pytest.mark.parametrize(
    "source",
    [
        None,
        b"pass",
        "",
        "a\rb",
        "a\0b",
        "broken(",
        "def broken():\npass\n",
        "x" * (256 * 1024 + 1),
        "é" * (128 * 1024 + 1),
        "pass\n" * 33_000,
        "value =" + "+" * 1100 + "1",
    ],
)
def test_malformed_or_excessive_input_rejects_the_whole_selection(source: Any) -> None:
    with pytest.raises(ValueError):
        python_edit_excerpt(
            "read",
            [("a.py", 1), ("b.py", 1)],
            {"a.py": "def read():\n    return 1", "b.py": source},
        )


@pytest.mark.parametrize(
    "sources", [None, {}, {"extra.py": "pass"}, {"a.py": "pass", "extra.py": "pass"}]
)
def test_sources_cover_exactly_the_ranked_paths(sources: Any) -> None:
    with pytest.raises(ValueError):
        python_edit_excerpt("read", [("a.py", 1)], sources)


@pytest.mark.parametrize("query", [None, "  ", "x" * 4097])
def test_invalid_query(query: Any) -> None:
    with pytest.raises(ValueError):
        python_edit_excerpt(query, [("a.py", 1)], {"a.py": "pass"})


@pytest.mark.parametrize("invalid", [None, 0, 1, "false"])
def test_compact_requires_a_boolean(invalid: Any) -> None:
    with pytest.raises(ValueError, match="compact"):
        python_edit_excerpt("read", [("a.py", 1)], {"a.py": "pass"}, compact=invalid)


def test_compact_omits_a_weak_alternative_only_when_the_pair_is_long() -> None:
    path = "reader.py"
    first = "def read():\n    return fetch()\n"
    second = "def nearby():\n    return 1\n"
    hits = [(path, 1)]
    short = {path: first + second}
    assert python_edit_excerpt("read()", hits, short, compact=True) == python_edit_excerpt(
        "read()", hits, short
    )
    long = {path: first + "def nearby():\n" + "    step()\n" * 40 + "    return 1\n"}
    default = python_edit_excerpt("read()", hits, long)
    assert len(default.lines) == 32
    assert default == python_edit_excerpt("read()", hits, long, compact=False)
    result = python_edit_excerpt("read()", hits, long, compact=True)
    assert result.lines == default.lines[:2]
    assert result.context == "# reader.py\n# read\n" + first.rstrip()


def test_compact_keeps_two_named_methods_even_if_they_do_not_fit_together() -> None:
    source = (
        "class Reader:\n    def load(self):\n"
        + "        step()\n" * 40
        + "    def save(self):\n        return self.value\n"
    )
    result = python_edit_excerpt(
        "Compare Reader.load and Reader.save", [("a.py", 2)], {"a.py": source}, compact=True
    )
    assert {line.method for line in result.lines} == {"Reader.load", "Reader.save"}
    assert result.lines[-1].text == "        return self.value"


def test_compact_keeps_a_helper_that_explains_the_error_in_a_short_caller() -> None:
    source = """class Reader:
    def run(self, text):
        data = text.strip()
        return self.decode(data)
    def decode(self, data):
        if not data:
            raise ValueError("empty input")
        if data == "null":
            return None
        if data == "0":
            return 0
        return int(data)
"""
    result = python_edit_excerpt(
        "Reader.run fails on empty input. Return zero for empty input.",
        [("reader.py", 2)],
        {"reader.py": source},
        compact=True,
    )
    assert {line.method for line in result.lines} == {"Reader.run", "Reader.decode"}
    assert 'raise ValueError("empty input")' in result.context


_DISPATCH = '''def dispatch(kind, data):
    if kind in valid_groups:
        return []
    elif kind == "users":
        return _read_users(data)
    elif kind == "labels" and len(data) == 1:
        return _read_labels(data[0])
    return []

def _read_users(data):
    entries = data.split(",")
    return [entry.strip() for entry in entries if valid_user(entry)]

def _read_labels(text):
    """Decode a list of labels."""
    return text.split(",")
'''
_TRIM = (
    "Trim labels, splitting the labels list and skipping empty entries. Preserve valid user order."
)


def _dispatch_excerpt(
    source: str = _DISPATCH, query: str = _TRIM, hit: int = 2, *, compress: bool = True
) -> PythonExcerpt:
    return python_edit_excerpt(
        query, [("forms.py", hit)], {"forms.py": source}, compact=True, compress_callers=compress
    )


@pytest.mark.parametrize("hit", [1, 2])
def test_compact_follows_a_branch_to_the_small_helper_for_its_label(hit: int) -> None:
    ordinary = python_edit_excerpt(_TRIM, [("forms.py", hit)], {"forms.py": _DISPATCH})
    assert {line.method for line in ordinary.lines} == {"dispatch", "_read_users"}
    result = _dispatch_excerpt(hit=hit)
    assert result.lines == (
        ExcerptLine("forms.py", 14, "def _read_labels(text):", "_read_labels", False),
        ExcerptLine("forms.py", 16, '    return text.split(",")', "_read_labels", True),
    )
    full = _dispatch_excerpt(hit=hit, compress=False)
    assert {line.method for line in full.lines} == {"dispatch", "_read_labels"}
    assert "return _read_labels(data[0])" in full.context


@pytest.mark.parametrize("hit", [3, 4, 5, 7, 11])
def test_compact_does_not_drop_a_branch_body_hit(hit: int) -> None:
    assert any(line.number == hit for line in _dispatch_excerpt(hit=hit).lines)


@pytest.mark.parametrize(
    "query",
    [
        "Do not modify the labels. " + _TRIM,
        "Fix user order. Don't touch labels. Labels should remain unchanged.",
        "Trim users but don’t change labels. Labels should stay.",
        "Trim users, preserve labels. Keep labels untouched.",
        "Change the elif for labels to accept labels when there are multiple entries. Preserve valid user order.",
        "Relax the len test for labels. Let labels contain multiple entries. Preserve valid user order.",
        "Change how we select labels from data with multiple labels. Preserve valid user order.",
        "Trim user entries while preserving labels. Labels contain meaningful whitespace.",
        "Skip empty user entries while leaving labels alone. Labels need their current ordering.",
        "Fix user order. Labels should be preserved. Labels may contain whitespace.",
        "Fix user order. The labels must be kept. Labels may contain whitespace.",
        "Fix the order of users. Preserve labels and retain the labels list.",
        "Change the labels guard to accept labels even for multiple entries. Preserve valid user order.",
        "Change the condition to handle labels with multiple labels. Preserve valid user order.",
        "Change dispatch. " + _TRIM,
        "Change Dispatch. " + _TRIM,
        "Change dispatch(). " + _TRIM,
        "Check _read_users. " + _TRIM,
        "Check the users and valid users before processing. " + _TRIM,
        _TRIM.replace("labels list", "list"),
    ],
)
def test_compact_keeps_a_named_or_ambiguous_branch(query: str) -> None:
    assert "dispatch" in {line.method for line in _dispatch_excerpt(query=query).lines}


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("kind in valid_groups", "kind in ('labels', 'groups')"),
        ('kind == "labels"', 'kind != "labels"'),
        ('kind == "labels"', 'kind in "labels"'),
        ('kind == "labels" and', 'kind == "labels" or'),
        ('kind == "labels"', 'other == "labels"'),
        ('kind == "labels"', 'kind == "labels" == other'),
        ('kind == "labels"', 'kind == "labels"  ' + " " * 220),
        ("return _read_labels(data[0])", "return _read_labels(\n            data[0]\n        )"),
        ("return _read_labels(data[0])", "return _read_labels(data[0])  #" + "f" * 220),
        ("return _read_labels(data[0])", "return obj._read_labels(data[0])"),
        ("return _read_labels(data[0])", "return filter(_read_labels(data[0]))"),
        ("def _read_labels", "@wrap\ndef _read_labels"),
        ("def _read_labels", "def _read_labels(text): return text\ndef _read_labels"),
        ("def dispatch(kind, data)", "def dispatch(kind, data, _read_labels)"),
        ("def dispatch", "from alternate import _read_labels\ndef dispatch"),
        ("def dispatch", "from alternate import *\ndef dispatch"),
        ("def dispatch", "_read_labels = convert\ndef dispatch"),
        ("Decode a list of labels.", "Decode a list of entries."),
        ("return text.split", "blank()  #" + "x" * 220 + "\n    return text.split"),
        ("return text.split", "run()\n    " * 12 + "return text.split"),
    ],
)
def test_compact_requires_one_visible_unambiguous_branch(before: str, after: str) -> None:
    source = _DISPATCH.replace(before, after)
    hit = next(
        i for i, line in enumerate(source.splitlines(), 1) if line.startswith("    if kind in ")
    )
    assert "dispatch" in {line.method for line in _dispatch_excerpt(source, hit=hit).lines}


def test_compact_follows_a_branch_assignment_from_a_dispatch_docstring() -> None:
    source = _DISPATCH.replace("    if kind", '    """Decode a record."""\n    if kind')
    source = source.replace("return _read_labels", "out[kind] = _read_labels")
    source = source.replace('"""Decode a list of labels."""', "labels = text.split()")
    result = _dispatch_excerpt(source)
    assert {line.method for line in result.lines} == {"_read_labels"}
    assert any(line.text.strip() == "labels = text.split()" for line in result.lines)


@pytest.mark.parametrize(
    "extra",
    [
        "    if kind == 'labels':\n        return other(data)\n",
        "    if extra:\n        return _read_labels(data)\n",
        "    def _read_labels(x):\n        return x\n",
        "    _read_labels = other\n",
        "    for _read_labels in actions:\n        break\n",
    ],
)
def test_compact_keeps_a_branch_with_a_conflicting_binding_or_call(extra: str) -> None:
    source = _DISPATCH.replace("    if kind", extra + "    if kind")
    hit = source.splitlines().index("    if kind in valid_groups:") + 1
    assert "dispatch" in {line.method for line in _dispatch_excerpt(source, hit=hit).lines}


def test_compact_branch_does_not_use_a_nested_dispatcher() -> None:
    source = _DISPATCH.replace(
        '    elif kind == "labels" and len(data) == 1:\n        return _read_labels(data[0])',
        '    def nested():\n        if kind == "labels":\n            return _read_labels(data[0])',
    )
    assert "dispatch" in {line.method for line in _dispatch_excerpt(source, hit=1).lines}


def test_compact_detects_reversed_equality_on_the_same_field() -> None:
    source = _DISPATCH.replace(
        "    if kind", "    if 'labels' == kind: return _read_users(data)\n    if kind"
    )
    assert "dispatch" in {line.method for line in _dispatch_excerpt(source, hit=1).lines}


def test_compact_does_not_replace_a_helper_with_one_that_cannot_fit() -> None:
    source = _DISPATCH.replace(
        "kind, data", "kind, data,\n" + "".join(f"    opt{i},\n" for i in range(26)), 1
    )
    source = source.replace("def _read_labels(text):", "def _read_labels(\n    text,\n):")
    methods = {line.method for line in _dispatch_excerpt(source, hit=1, compress=False).lines}
    assert {"dispatch", "_read_users"} <= methods


def test_compact_branch_respects_other_hits_in_the_dispatcher() -> None:
    result = python_edit_excerpt(
        _TRIM, [("forms.py", 1), ("forms.py", 5)], {"forms.py": _DISPATCH}, compact=True
    )
    assert any(line.number == 5 for line in result.lines)


def test_compact_keeps_guarded_helper_calls_and_the_stronger_match() -> None:
    body = (
        """    values = []
    if arg0:
        values.append(encode(
            arg0,
        ))
    if arg1:
        values.append(encode(arg1))
"""
        + "    step()\n" * 25
        + """    if audit_trail:
        record(audit_trail)
    return values
"""
    )
    source = _wide("deliver", 16, body) + "def encode(item):\n    return str(item)\n"
    args = ("Keep the audit trail in deliver()", [("a.py", 2)], {"a.py": source})
    default = python_edit_excerpt(*args)
    assert "values.append" not in default.context
    result = python_edit_excerpt(*args, compact=True)
    assert len(result.lines) <= 32
    assert body.split("    step()")[0] in result.context
    assert "    if audit_trail:\n        record(audit_trail)\n    return values" in result.context
    assert "def encode(item):\n    return str(item)" in result.context
    assert all(line.text == source.splitlines()[line.number - 1] for line in result.lines)


def test_hidden_helper_is_considered_even_when_a_second_helper_is_visible() -> None:
    source = (
        "class Send:\n    def deliver(self, item):\n        data = encode(item)\n"
        + "        step()\n" * 35
        + """        self.audit_trail(data)
        return data
    def audit_trail(self, data):
        record(data)
def encode(item):
    return str(item)
"""
    )
    result = python_edit_excerpt(
        "Keep the audit trail in Send.deliver() after encode()",
        [("a.py", 41)],
        {"a.py": source},
        compact=True,
    )
    assert "data = encode(item)" in result.context
    assert "self.audit_trail(data)" in result.context
    assert "def encode(item)" in result.context and "def audit_trail(self, data)" in result.context
    assert len(result.lines) <= 32


@pytest.mark.parametrize("steps", [3, 26])
def test_restoring_a_call_preserves_the_focus_on_repeated_names(steps: int) -> None:
    source = (
        "def deliver(items):\n    encode(items)\n"
        + "    step()\n" * (3 if steps == 26 else 35)
        + '    if headers["x-id"]:\n        left = width[0]\n        right = width[1]\n'
        + "        step()\n" * steps
        + "        return audit_trail\ndef encode(items):\n    return str(items)\n"
    )
    result = python_edit_excerpt(
        "Keep left width and right width and the audit trail in deliver() for X-Id",
        [("a.py", 6)],
        {"a.py": source},
        compact=True,
    )
    assert (
        '    if headers["x-id"]:\n        left = width[0]\n        right = width[1]'
        in result.context
    )
    assert "return audit_trail" in result.context
    assert ("    encode(items)" in result.context) is (steps == 3)
    assert len(result.lines) <= 32


@pytest.mark.parametrize("gap", ["", "            # a comment\n\n", "            .normalize()\n"])
def test_linked_call_requires_visible_code_in_the_whole_statement(gap: str) -> None:
    source = (
        "class Send:\n    def deliver(self, item):\n        data = (self\n"
        + gap
        + "            .encode(item)  # "
        + "-" * (220 if not gap else 1)
        + "\n        )\n"
        + "        step()\n" * 35
        + "        return audit_trail\n    def encode(self, item):\n        return str(item)\n"
    )
    result = python_edit_excerpt(
        "Keep the audit trail in Send.deliver()", [("a.py", 2)], {"a.py": source}, compact=True
    )
    assert "return audit_trail" in result.context
    assert ("data = (self" in result.context) is gap.lstrip().startswith("#")
    if gap.lstrip().startswith("#"):
        assert ".encode(item)" in result.context


def test_linked_statements_on_one_physical_line_are_shown_once() -> None:
    call = "    saved = item; encode(item)"
    source = (
        "def deliver(item):\n"
        + call
        + "\n"
        + "    step()\n" * 35
        + "    return audit_trail\ndef encode(item):\n    return str(item)\n"
    )
    result = python_edit_excerpt(
        "Keep the audit trail in deliver()", [("a.py", 1)], {"a.py": source}, compact=True
    )
    assert [line.text for line in result.lines].count(call) == 1


@pytest.mark.parametrize("args", [23, 24])
@pytest.mark.parametrize(
    ("clue", "line", "hit"),
    [
        ("", "    snapshot()", True),
        ("and X-Id", '    read("x-id")', False),
        ("and data.id", "    read(data.id)", False),
        ("and `ID`", "    read(ID)", False),
    ],
)
def test_a_linked_call_cannot_displace_exact_evidence(
    args: int, clue: str, line: str, hit: bool
) -> None:
    body = "    if arg0:\n        encode(arg0)\n" + "    step()\n" * 30
    source = _wide("deliver", args, body + line + "\n    return audit_trail\n")
    source += "def encode(item):\n    return str(item)\n"
    anchor = source.splitlines().index(line) + 1 if hit else 2
    result = python_edit_excerpt(
        f"Keep the audit trail in deliver() {clue}",
        [("a.py", anchor)],
        {"a.py": source},
        compact=True,
    )
    assert line in result.context and "    return audit_trail" in result.context
    assert ("    if arg0:\n        encode(arg0)" in result.context) is (args == 23)
    assert len(result.lines) <= 32


def test_compact_keeps_the_guard_and_finishes_a_multiline_statement() -> None:
    source = (
        "def transfer(balance, amount):\n"
        + "    prepare()\n" * 20
        + """    if amount:
        return max(
            balance - amount,
            0,
        )
"""
        + "    cleanup()\n" * 40
    )
    query = "Subtract the amount from the balance when the amount is positive"
    hits = [("account.py", 1)]
    sources = {"account.py": source}
    assert len(python_edit_excerpt(query, hits, sources).lines) == 32
    result = python_edit_excerpt(query, hits, sources, compact=True)
    assert [line.number for line in result.lines] == [1, 22, 23, 24, 25, 26]
    assert [line.text for line in result.lines] == [
        source.splitlines()[line.number - 1] for line in result.lines
    ]
    assert result.context.count("# ...") == 2


@pytest.mark.parametrize(
    "query",
    [
        "Check range bounds after reading width. Preserve width.",
        "Check range bounds after reading left width and right width.",
    ],
)
def test_compact_repetition_cannot_displace_a_stronger_match(query: str) -> None:
    source = (
        "def parse():\n    left = width[0]\n    right = width[1]\n"
        + "    step()\n" * 22
        + "    check_range_bounds()\n"
        + "    step()\n" * 50
    )
    result = python_edit_excerpt(
        query,
        [("a.py", 1)],
        {"a.py": source},
        compact=True,
    )
    assert {2, 3, 26} <= {line.number for line in result.lines if line.editable}


def test_compact_preserves_a_distant_check_with_its_arguments() -> None:
    source = (
        "def parse():\n    left = width[0]\n    right = width[1]\n"
        + "    step()\n" * 18
        + "    check_range_bounds(\n        left,\n        right,\n    )\n"
        + "    step()\n" * 40
    )
    result = python_edit_excerpt(
        "Check range bounds after reading left width and right width.",
        [("a.py", 1)],
        {"a.py": source},
        compact=True,
    )
    assert [line.number for line in result.lines] == [1, 2, 3, 22, 23, 24, 25]
    assert result.context.count("# ...") == 2


def test_a_keyword_does_not_make_a_second_branch_stronger() -> None:
    source = (
        "def parse():\n    left = width[0]\n    right = width[1]\n"
        + "    step()\n" * 18
        + "    if offline:\n        raise NetworkError()\n"
        + "    step()\n" * 40
    )
    result = python_edit_excerpt(
        "Read left width and right width. Raise a network error if invalid.",
        [("a.py", 1)],
        {"a.py": source},
        compact=True,
    )
    assert [line.number for line in result.lines] == [1, 2, 3]


@pytest.mark.parametrize(
    ("question", "line", "hit"),
    [
        ("Read width twice then check width", "    verify()", 12),
        ("Read width twice then check width for Game-Region", '    read("game-region")', 1),
        ("Read width twice then check width for X-Id", '    field = headers["x-id"]', 1),
        (
            "Read left width and right width in parse() for Game-Region",
            '    field = headers["game-region"]',
            1,
        ),
        ("Read width twice then check width with verify()", "    verify()", 1),
        (
            "Read left width and right width in parse() for row.limit",
            "    sorted(rows, key=lambda row: row.limit)",
            1,
        ),
        (
            "Read left width and right width in parse() for X-Id",
            '    sorted(rows, key=lambda row: row["x-id"])',
            1,
        ),
    ],
)
def test_compact_retains_hits_labels_and_named_calls(question: str, line: str, hit: int) -> None:
    source = (
        "def parse():\n    left = width[0]\n    right = width[1]\n"
        + "    step()\n" * 8
        + line
        + "\n"
        + "    step()\n" * 50
    )
    result = python_edit_excerpt(question, [("a.py", hit)], {"a.py": source}, compact=True)
    assert ExcerptLine("a.py", 12, line, "parse", True) in result.lines


def test_compact_keeps_short_protocols_on_a_named_type() -> None:
    source = """class Token:
    def __str__(self):
        return self.name
    def __eq__(self, other):
        return self.name == other.name
    def __hash__(self):
        return hash(self.name)
    def __repr__(self):
        return str(self)
"""
    result = python_edit_excerpt("Token equality", [("a.py", 1)], {"a.py": source}, compact=True)
    assert {line.method for line in result.lines} == {
        "Token.__str__",
        "Token.__eq__",
        "Token.__hash__",
        "Token.__repr__",
    }


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("USER_NAME", "USER_NAME"),
        ("config.limit", "config.limit"),
        ("X-Id", 'headers["x-id"]'),
        ("row.limit", "sorted(rows, key=lambda row: row.limit)"),
        ("X-Id", 'sorted(rows, key=lambda row: row["x-id"])'),
        ("verify()", "verify(value)"),
    ],
)
def test_compact_keeps_the_only_mention_of_a_named_field(name: str, field: str) -> None:
    source = (
        "def read():\n    return settings\n"
        + f"def validate():\n    if not {field}:\n        raise ValueError()\n"
        + "    step()\n" * 40
    )
    result = python_edit_excerpt(
        f"Why does read() lose {name}?", [("a.py", 1)], {"a.py": source}, compact=True
    )
    assert "def read():" in result.context
    assert f"if not {field}:" in result.context


def test_compact_keeps_the_call_to_a_displayed_helper_without_compressing_the_caller() -> None:
    source = (
        "def parse():\n    left = width[0]\n    right = width[1]\n"
        + "    step()\n" * 8
        + "    verify()\n"
        + "    step()\n" * 40
    )
    result = python_edit_excerpt(
        "Read width twice then check width in parse()",
        [("a.py", 1), ("b.py", 1)],
        {"a.py": source, "b.py": "def verify():\n    return ready\n"},
        compact=True,
        compress_callers=False,
    )
    assert {line.method for line in result.lines} == {"parse", "verify"}
    assert {2, 3, 12} <= {line.number for line in result.lines if line.method == "parse"}


@pytest.mark.parametrize("field", ["config.limit", "self.limit", "self.config.limit"])
def test_compact_keeps_a_qualified_field_outside_the_repeated_terms(field: str) -> None:
    source = (
        "class Parser:\n    def parse(self, width, config):\n"
        "        left = width[0]\n        right = width[1]\n"
        + "        step()\n" * 8
        + f"        if left > {field}:\n            raise ValueError()\n"
        + "        step()\n" * 50
    )
    query = f"Check left width and right width against {field} in Parser.parse"
    result = python_edit_excerpt(query, [("a.py", 2)], {"a.py": source}, compact=True)
    assert (
        ExcerptLine("a.py", 13, f"        if left > {field}:", "Parser.parse", True) in result.lines
    )


@pytest.mark.parametrize(
    ("clue", "check"),
    [
        ("self.limit", "value <= self.limit"),
        ("verify()", "verify(value)"),
        ("`verify`", "verify(value)"),
        ("verify()", "any(map(lambda x: verify(x), value))"),
    ],
)
def test_compact_keeps_a_helper_with_named_evidence(clue: str, check: str) -> None:
    source = (
        "class Parser:\n    def parse(self, value):\n"
        + "        step()\n" * 6
        + "        return self.validate(value)\n"
        "    def validate(self, value):\n" + "        step()\n" * 6 + f"        return {check}\n"
    )
    result = python_edit_excerpt(
        f"Check Parser.parse against {clue}", [("a.py", 2)], {"a.py": source}, compact=True
    )
    assert f"return {check}" in result.context


def _compact_report(query: str, source: str, *, compact: bool = True) -> PythonExcerpt:
    text = "def scan():\n    return 1\ndef probe():\n    return 2\n" + source
    return python_edit_excerpt(
        query,
        [("service.py", 1), ("service.py", 3)],
        {"service.py": text},
        compact=compact,
        compress_callers=True,
    )


_DISPLAY = "Keep the title and offset in the displayed string."
_LABEL = """class Label:
    def __str__(self):
        return f"{self.title}: {self.offset}"
"""


def test_rendering_question_follows_a_unique_string_method_only_in_compact_mode() -> None:
    assert "__str__" not in _compact_report(_DISPLAY, _LABEL, compact=False).context
    result = _compact_report(_DISPLAY, _LABEL)
    assert [line.number for line in result.lines] == [6, 7]
    assert result.lines[1] == ExcerptLine(
        "service.py", 7, '        return f"{self.title}: {self.offset}"', "Label.__str__", True
    )


def test_rendering_question_keeps_the_string_method_and_its_direct_helper() -> None:
    source = """class Label:
    def parts(self):
        yield self.title
        yield str(self.offset)
    def __str__(self):
        return " ".join(self.parts())
"""
    result = _compact_report("Render the title and offset in that order", source)
    assert [line.number for line in result.lines] == [6, 7, 8, 9, 10]
    assert {line.method for line in result.lines} == {"Label.parts", "Label.__str__"}


def _display_import(imports: str, action: str, *, compact: bool = True) -> PythonExcerpt:
    source = (
        "from typing import Any\n"
        + imports
        + "\ndef scan():\n    return 1\ndef probe():\n    return 2\n"
        + _LABEL
    )
    start = source.splitlines().index("def scan():") + 1
    return python_edit_excerpt(
        f"{_DISPLAY} {action}",
        [("a.py", start), ("a.py", start + 2)],
        {"a.py": source},
        compact=compact,
    )


@pytest.mark.parametrize(
    ("statement", "action"),
    [
        ("from .tools import normalize_title", "Use normalized titles."),
        ("from tools import tidy as clean_offset", "Use cleaned offsets."),
        ("from tools import normalize_title", "Normalize titles."),
    ],
)
def test_display_uses_the_bound_action_as_its_only_import(statement: str, action: str) -> None:
    result = _display_import(statement, action)
    assert [line for line in result.lines if not line.method] == [
        ExcerptLine("a.py", 2, statement, None, False)
    ]
    assert _display_import(statement, action, compact=False).lines[0].number == 1


@pytest.mark.parametrize(
    "statement",
    [
        "from tools import normalize_title as tidy",
        "from normalize_title import tidy",
        "from tools import normalize_title_case",
        "from tools import title_normalize",
        "from tools import normalize_title; setup()",
        "from tools import (\n    normalize_title,\n)",
        "if enabled:\n    from tools import normalize_title",
        "from tools import normalize_title\nfrom alternate import normalize_title",
        "from tools import normalize_title\nfrom alternate import (\n    normalize_title,\n)",
        "from tools import normalize_title\nimport later as normalize_title; display()",
        "from tools import normalize_title, clean_offset",
        "from tools import normalize_title  # " + "x" * 220,
    ],
)
def test_unclear_display_import_keeps_the_usual_choice(statement: str) -> None:
    result = _display_import(statement, "Keep normalized titles and cleaned offsets.")
    assert result.lines[0] == ExcerptLine("a.py", 1, "from typing import Any", None, False)


@pytest.mark.parametrize(
    ("first", "hit", "expected"),
    [
        ("from typing import Any", 4, 2),
        ("from typing import Any", 1, 1),
        ("from builtins import format", 4, 1),
    ],
)
def test_the_only_renderer_keeps_imports_it_uses_and_import_hits(
    first: str, hit: int, expected: int
) -> None:
    body = _LABEL.replace("self.title", "format(self.title)")
    source = f"{first}\nfrom helper import normalize_title\n{body}"
    result = python_edit_excerpt(
        _DISPLAY + " Use normalized titles.", [("a.py", hit)], {"a.py": source}, compact=True
    )
    assert [line.number for line in result.lines if line.method is None] == [expected]


@pytest.mark.parametrize(
    "query",
    [
        "Collect the title and offset.",
        _DISPLAY + " Check len() first.",
        _DISPLAY + " Keep scan.",
        _DISPLAY + " Check 'probe'.",
        _DISPLAY + " Check document.title.",
        "Do not display the title and offset.",
        "Change parsing without rendering the title or offset.",
        "Fix lookup but don't change how we display the title and offset.",
        "Reject invalid values, leaving the display of title and offset alone.",
    ],
)
def test_rendering_cannot_override_a_named_operation_or_field(query: str) -> None:
    assert "__str__" not in _compact_report(query, _LABEL).context


@pytest.mark.parametrize(
    "source",
    [
        _LABEL + _LABEL.replace("Label", "Ticket"),
        _LABEL.replace("self.offset", "self.title"),
        _LABEL.replace("self.offset", "other.offset"),
        _LABEL.replace("self.offset", "self.offset()"),
        _LABEL.replace("__str__(self)", "__str__(other)"),
        _LABEL.replace("__str__(self)", "__str__(self, required)"),
        _LABEL.replace("__str__(self)", "__str__(self, *, required)"),
        _LABEL.replace("def __str__", "@classmethod\n    def __str__"),
        _LABEL.replace("def __str__", "@staticmethod\n    def __str__"),
        _LABEL.replace("def __str__", "@property\n    def __str__"),
        _LABEL.replace("return ", "pass  # "),
        _LABEL.replace("return ", "value = "),
        _LABEL + "    def __str__(self):\n        return 'unrelated'\n",
        _LABEL.replace("return f", "check()\n        " * 31 + "return f"),
        _LABEL.replace("return f", "return lambda: f"),
        _LABEL.replace('return f"', 'return f"' + "x" * 220),
        _LABEL.replace('return f"{self.title}: {self.offset}"', "self.title = self.offset"),
        _LABEL.replace(
            'return f"{self.title}: {self.offset}"', 'return "self.title and self.offset"'
        ),
    ],
)
def test_rendering_needs_visible_field_reads_on_one_unambiguous_path(source: str) -> None:
    assert {line.method for line in _compact_report(_DISPLAY, source).lines} == {"scan", "probe"}


@pytest.mark.parametrize(
    "call", ["other.parts()", "self.parts()\n    def parts(self):\n        return ''"]
)
def test_rendering_avoids_unrelated_and_ambiguous_helpers(call: str) -> None:
    source = f"""class Label:
    def parts(self):
        return self.title + str(self.offset)
    def __str__(self):
        return {call}
"""
    assert {line.method for line in _compact_report(_DISPLAY, source).lines} == {"scan", "probe"}


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("render", "Render title and offset with a colon."),
        ("check", "Reject negative offsets. The displayed title and offset should stay unchanged."),
        ("check", "Validate that offset is positive. Preserve the display of title and offset."),
        ("check", "Retain the displayed title and offset."),
    ],
)
def test_rendering_preserves_the_addressed_operation(name: str, query: str) -> None:
    source = (
        f"def {name}(title, offset):\n    return offset > 0 and bool(title)\n"
        "def probe():\n    return 2\n" + _LABEL
    )
    args = (query, [("a.py", 1), ("a.py", 3)], {"a.py": source})
    assert name in {line.method for line in python_edit_excerpt(*args, compact=True).lines}


@pytest.mark.parametrize("expr", ["self.title + self.offset", "self.parts()"])
def test_rendering_does_not_follow_a_shadowed_receiver(expr: str) -> None:
    source = f"""class Label:
    def parts(self):
        return self.title + self.offset
    def __str__(self):
        return ", ".join({expr} for self in self.items)
"""
    assert {line.method for line in _compact_report(_DISPLAY, source).lines} == {"scan", "probe"}


def test_rendering_in_a_first_person_question() -> None:
    assert _compact_report("How do I display the title and offset?", _LABEL) == _compact_report(
        _DISPLAY, _LABEL
    )


def test_rendering_ignores_a_helper_on_the_same_line_before_return() -> None:
    source = """class Label:
    def audit(self):
        log(self.title, self.offset)
    def __str__(self):
        self.audit(); return self.name
"""
    assert {line.method for line in _compact_report(_DISPLAY, source).lines} == {"scan", "probe"}


def test_rendering_does_not_displace_a_body_hit() -> None:
    source = "def first():\n    return title + offset\ndef second():\n    return 2\n" + _LABEL
    args = (_DISPLAY, [("a.py", 2), ("a.py", 3)], {"a.py": source})
    result = python_edit_excerpt(*args, compact=True)
    assert result == python_edit_excerpt(*args)
    assert any(line.number == 2 for line in result.lines)


def test_rendering_keeps_a_ranked_caller_of_the_same_helper() -> None:
    source = """class Label:
    def inspect(self):
        return self.parts()
    def __str__(self):
        return self.parts()
    def parts(self):
        return self.title + str(self.offset)
"""
    result = python_edit_excerpt(_DISPLAY, [("a.py", 2)], {"a.py": source}, compact=True)
    assert {"Label.inspect", "Label.parts"} <= {line.method for line in result.lines}


def test_compact_recognizes_a_repeated_term_in_a_documented_member() -> None:
    source = '''class WorkScheduler:
    def reserve_slot(self, jobs):
        """The scheduler reserves one slot per job."""
        return allocate(self.slots, jobs)
'''
    query = "A scheduler skips the first slot and reuses the second slot."
    assert "reserve_slot" not in _compact_report(query, source, compact=False).context
    result = _compact_report(query, source)
    assert result.lines[-1] == ExcerptLine(
        "service.py",
        8,
        "        return allocate(self.slots, jobs)",
        "WorkScheduler.reserve_slot",
        True,
    )
    assert "per job" not in result.context


def test_compact_recognizes_a_documented_diagnostic_on_a_class_named_in_prose() -> None:
    source = '''class BatchWriter:
    def emit(self, row):
        """Write a quoted field."""
        if not row:
            raise ValueError("missing quoted field")
        return row
'''
    query = "A batch writer should accept a quoted field without a value."
    assert "emit" not in _compact_report(query, source, compact=False).context
    result = _compact_report(query, source)
    assert (
        ExcerptLine(
            "service.py",
            9,
            '            raise ValueError("missing quoted field")',
            "BatchWriter.emit",
            True,
        )
        in result.lines
    )


@pytest.mark.parametrize(
    "body",
    [
        '"""Find a slot."""\n        return self.slots',
        '"""The scheduler reserves a slot."""\n        return "slots"',
        '"""The scheduler reserves a slot."""\n        self.slots = []',
        '"""The scheduler reserves a slot."""\n        return lambda: self.slots',
        '"""The scheduler reserves a slot."""\n        return self.slots_remaining',
        '"""The scheduler reserves a slot."""\n        return self.reserve_slot',
        '"""The scheduler reserves a slot."""\n        return (self\n' + " " * 220 + ".slots)",
    ],
)
def test_compact_needs_a_visible_read_of_the_documented_term(body: str) -> None:
    source = f"class WorkScheduler:\n    def reserve_slot(self):\n        {body}\n"
    result = _compact_report("A scheduler skips one slot and reuses another slot.", source)
    assert {line.method for line in result.lines} == {"scan", "probe"}


@pytest.mark.parametrize(
    ("owner", "doc", "action"),
    [
        ("BatchReader", "Parse a quoted field.", 'raise ValueError("missing quoted field")'),
        ("BatchWriter", "Write a blank cell.", 'raise ValueError("missing quoted field")'),
        ("BatchWriter", "Use the batch writer.", 'raise ValueError("batch writer")'),
        ("BatchWriter", "Write a quoted field.", 'raise ValueError("missing value")'),
        ("BatchWriter", "Write a quoted field.", 'return "missing quoted field"'),
    ],
)
def test_compact_requires_the_class_and_a_matching_diagnostic(
    owner: str, doc: str, action: str
) -> None:
    source = f'class {owner}:\n    def emit(self):\n        """{doc}"""\n        {action}\n'
    result = _compact_report("A batch writer should accept a quoted field without a value.", source)
    assert {line.method for line in result.lines} == {"scan", "probe"}


def test_compact_ambiguous_member_clues_and_direct_names_keep_the_ranked_hits() -> None:
    source = '''class WorkScheduler:
    def reserve_slot(self):
        """The scheduler reserves a slot."""
        return self.slots
'''
    query = "A scheduler skips one slot and reuses another slot."
    ambiguous = source + source.replace("WorkScheduler", "JobScheduler")
    assert _compact_report(query, ambiguous) == _compact_report(query, ambiguous, compact=False)
    assert "scan" in _compact_report(query + " Check scan.", source).context


def test_compact_needs_an_operation_term_beyond_the_class_name() -> None:
    source = '''class Queue:
    def select_queue(self):
        """Choose a queue."""
        return self.queues
'''
    result = _compact_report("A queue sometimes chooses the wrong queue.", source)
    assert {line.method for line in result.lines} == {"scan", "probe"}


def test_documented_member_keeps_its_high_ranking_caller() -> None:
    source = '''class WorkScheduler:
    def allocate(self, jobs):
        return self.reserve_slot(jobs)

    def reserve_slot(self, jobs):
        """The scheduler reserves one slot per job."""
        return self.slots.pop()
'''
    result = python_edit_excerpt(
        "A scheduler skips the first slot and reuses the second slot.",
        [("service.py", 2)],
        {"service.py": source},
        compact=True,
        compress_callers=True,
    )
    assert "return self.reserve_slot(jobs)" in result.context
    assert "return self.slots.pop()" in result.context


@pytest.mark.parametrize(("label", "value"), [("LIMIT", "LIMIT"), ("X-Id", 'headers["x-id"]')])
def test_compact_documented_member_cannot_displace_named_values(label: str, value: str) -> None:
    source = f'''def scan():
    return {value}
def probe():
    return 2
class WorkScheduler:
    def reserve_slot(self):
        """The scheduler reserves a slot."""
        return self.slots
'''
    result = python_edit_excerpt(
        f"A scheduler ignores {label} after skipping one slot and reusing another slot.",
        [("service.py", 1), ("service.py", 3)],
        {"service.py": source},
        compact=True,
    )
    assert f"return {value}" in result.context
