"""The hardened YAML mapping loader for frontmatter, or another document, a caller does
not trust.

`load_mapping` refuses what makes a small text expensive or ambiguous to load (an
alias, an anchor, an explicit tag, a merge key, a second document, deep nesting, a key
written twice) on the parser's events and nodes, before any value is built. Line
numbers are 0-based YAML lines: each caller adds the offset of its own file. Both passes
run on one loader class: PyYAML's pure `yaml.SafeLoader` by default, or libyaml's
`yaml.CSafeLoader`, which raises the same errors with the same marks about ten times
faster (an ontology file of up to 2 MiB).
"""

from __future__ import annotations

from typing import Any

import yaml

# not a setting: checked before any parse, so it bounds what the YAML parser is given
FRONTMATTER_BYTES_MAX = 8_192
# No allowed key nests deeper than two, and the parser's cost grows with the square of
# the depth.
# not a setting: a deeper frontmatter is refused either way; the bound only stops the parse
FRONTMATTER_DEPTH_MAX = 8

_STR_TAG = "tag:yaml.org,2002:str"


class YamlShapeError(ValueError):
    """A YAML text the shape rule refuses: `rule` is the refusal's sentence ("the
    frontmatter holds an alias", the text named by `what`), `line` the 0-based YAML line.
    Only this module raises it, so `rule` holds no parser text."""

    def __init__(self, holds: str, line: int, what: str = "the frontmatter") -> None:
        self.rule = f"{what} holds {holds}"
        super().__init__(self.rule)
        self.line = line


class YamlLoadError(ValueError):
    """A YAML text the safe parser could not load: `rule` is "a colon inside a value that
    is not quoted; quote the value" or "the YAML parser raised <Type>", `line` the
    0-based YAML line, None when the parser named none."""

    def __init__(self, rule: str, line: int | None, what: str = "the frontmatter") -> None:
        self.rule = rule
        super().__init__(rule)
        self.line = line
        self.what = what

    @property
    def refusal(self) -> str:
        """The rule as a refusal's sentence."""
        return f"{self.what} does not load: {self.rule}"


# The problem text each loader gives for a colon inside an unquoted value: PyYAML's pure
# scanner, then libyaml's.
_COLON_PROBLEMS = frozenset(
    {"mapping values are not allowed here", "mapping values are not allowed in this context"}
)


def _check_events(text: str, max_depth: int, loader: type, what: str) -> None:
    """Refuse an anchor, an alias, a merge key, an explicit tag, a second document and deep
    nesting on the parser's events, before a node or a value is built from them."""
    documents = depth = 0
    # A generator: it reads the stream as the loop asks, and a refusal stops the read.
    for event in yaml.parse(text, Loader=loader):
        line = event.start_mark.line if event.start_mark is not None else 0
        if isinstance(event, yaml.AliasEvent):
            raise YamlShapeError("an alias", line, what)
        if getattr(event, "anchor", None) is not None:
            raise YamlShapeError("an anchor", line, what)
        if getattr(event, "tag", None) is not None:
            raise YamlShapeError("an explicit tag", line, what)
        if isinstance(event, yaml.ScalarEvent) and event.value == "<<" and event.implicit[0]:
            raise YamlShapeError("a merge key", line, what)
        if isinstance(event, yaml.DocumentStartEvent):
            documents += 1
            if documents > 1:
                raise YamlShapeError("more than one document", line, what)
        elif isinstance(event, yaml.CollectionStartEvent):
            depth += 1
            if depth > max_depth:
                raise YamlShapeError(f"nesting deeper than {max_depth} levels", line, what)
        elif isinstance(event, yaml.CollectionEndEvent):
            depth -= 1


def _check_nodes(root: yaml.Node | None, what: str) -> yaml.MappingNode:
    """Refuse a root that is no mapping, a key that is no string and a repeated key at any
    depth, on the composed nodes: the built mapping has already merged such keys."""
    if not isinstance(root, yaml.MappingNode):
        raise YamlShapeError("no mapping at its root", 0, what)
    faults: list[tuple[int, str]] = []
    stack: list[yaml.Node] = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
        if not isinstance(node, yaml.MappingNode):
            continue
        seen: set[str] = set()
        for key, value in node.value:
            if not (isinstance(key, yaml.ScalarNode) and key.tag == _STR_TAG):
                faults.append((key.start_mark.line, "a key that is not a string"))
            elif key.value in seen:
                faults.append((key.start_mark.line, "a key written twice in one mapping"))
            else:
                seen.add(key.value)
            stack.append(value)
    if faults:
        line, rule = min(faults)
        raise YamlShapeError(rule, line, what)
    return root


def load_mapping(
    text: str,
    *,
    max_depth: int = FRONTMATTER_DEPTH_MAX,
    loader: type = yaml.SafeLoader,
    what: str = "the frontmatter",
) -> tuple[yaml.MappingNode, dict[str, Any]]:
    """The root mapping node of `text` and the mapping built from it with the safe
    `loader` (`yaml.SafeLoader` or `yaml.CSafeLoader`), which both the event pass and the
    compose use, after the event and node checks. YamlShapeError for an alias, an anchor,
    an explicit tag, a merge key, a second document, nesting deeper than `max_depth`,
    a root that is no mapping, a key that is no string or a key written twice;
    YamlLoadError for anything the parser raises. `what` names the text in both errors'
    rules ("the frontmatter holds an alias")."""
    try:
        _check_events(text, max_depth, loader, what)
        composer = loader(text)
        try:
            root = _check_nodes(composer.get_single_node(), what)
            data = composer.construct_document(root)
        finally:
            composer.dispose()
    except YamlShapeError:
        raise
    except Exception as e:  # whatever the parser raises, the text does not load
        mark = getattr(e, "problem_mark", None)
        if getattr(e, "problem", "") in _COLON_PROBLEMS:
            rule = "a colon inside a value that is not quoted; quote the value"
        else:
            rule = f"the YAML parser raised {type(e).__name__}"
        raise YamlLoadError(rule, mark.line if mark is not None else None, what) from e
    return root, data
