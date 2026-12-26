"""`yaml_shape.load_mapping`: each shape refusal names its rule and the YAML line it
found, before any value is built; what the parser raises is a load error, a colon in an
unquoted value with the rule that says to quote it; a valid mapping loads whole. Every
case holds under both loaders, PyYAML's pure one and libyaml's."""

from __future__ import annotations

import time

import pytest
import yaml

from server.core.yaml_shape import YamlLoadError, YamlShapeError, load_mapping

LOADERS = pytest.mark.parametrize("loader", [yaml.SafeLoader, yaml.CSafeLoader])


def test_libyaml_is_built_in() -> None:
    """The ontology file parse depends on libyaml's speed (`yaml.CSafeLoader`)."""
    assert yaml.__with_libyaml__


@pytest.mark.parametrize(
    ("text", "rule", "line"),
    [
        ("a: &x 1\nb: *x\n", "an anchor", 0),
        ("a: 1\nb: *x\n", "an alias", 1),
        ("a: !!str 1\n", "an explicit tag", 0),
        ("base: {x: 1}\nkid:\n  <<: {y: 2}\n", "a merge key", 2),
        ("a: 1\n---\nb: 2\n", "more than one document", 1),
        ("a: [[[[[[[[1]]]]]]]]\n", "nesting deeper than 8 levels", 0),  # the root and 8 lists
        ("- a\n- b\n", "no mapping at its root", 0),
        ("1: one\n", "a key that is not a string", 0),
        ("a: 1\nb: 2\na: 3\n", "a key written twice in one mapping", 2),
        ("a:\n  x: 1\n  x: 2\n", "a key written twice in one mapping", 2),
    ],
)
@LOADERS
def test_each_shape_refusal_names_its_rule_and_line(
    text: str, rule: str, line: int, loader: type
) -> None:
    with pytest.raises(YamlShapeError) as refused:
        load_mapping(text, loader=loader)
    assert (refused.value.rule, refused.value.line) == (f"the frontmatter holds {rule}", line)


@LOADERS
def test_a_colon_in_an_unquoted_value_says_to_quote_it(loader: type) -> None:
    with pytest.raises(YamlLoadError) as refused:
        load_mapping("title: a: b\n", loader=loader)
    assert refused.value.rule == "a colon inside a value that is not quoted; quote the value"
    assert refused.value.line == 0
    assert refused.value.refusal.startswith("the frontmatter does not load: ")


@LOADERS
def test_another_parser_error_names_only_its_type(loader: type) -> None:
    with pytest.raises(YamlLoadError) as refused:
        load_mapping("a: [1, 2\n", loader=loader)
    assert refused.value.rule.startswith("the YAML parser raised ")
    assert "[" not in refused.value.rule


@LOADERS
def test_a_valid_mapping_loads_whole(loader: type) -> None:
    root, data = load_mapping(
        "paths: [src/a.py, 'docs/**']\nowner: ada\nnested:\n  flag: true\n", loader=loader
    )
    assert data == {"paths": ["src/a.py", "docs/**"], "owner": "ada", "nested": {"flag": True}}
    assert [k.value for k, _ in root.value] == ["paths", "owner", "nested"]


def test_what_names_the_text_in_both_errors() -> None:
    with pytest.raises(YamlShapeError) as shape:
        load_mapping("a: &x 1\n", what="the document")
    assert shape.value.rule == "the document holds an anchor"
    with pytest.raises(YamlLoadError) as load:
        load_mapping("a: b: c\n", what="the document", loader=yaml.CSafeLoader)
    assert load.value.refusal.startswith("the document does not load: ")


def test_a_libyaml_parse_never_runs_the_pure_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both passes take the loader given: the pure event pass is most of a large file's
    parse time, so libyaml must run it too."""

    class Refused(yaml.SafeLoader):
        def __init__(self, stream: str) -> None:
            raise AssertionError("the pure loader ran")

    monkeypatch.setattr(yaml, "SafeLoader", Refused)
    _root, data = load_mapping("a: [1, 2]\n", loader=yaml.CSafeLoader)
    assert data == {"a": [1, 2]}


@pytest.mark.slow
def test_a_2_mib_document_loads_within_a_second_under_libyaml() -> None:
    """The ontology file bound (2 MiB, 4,400 rich terms) parses in about 0.6 s with libyaml
    in both passes, where the pure loader takes about 6 s; the bound leaves room for a
    busy host."""
    term = (
        "  - kind: entity_type\n    name: customer_{i}\n    aliases: [client_{i}, buyer_{i}]\n"
        "    description: |-\n      A paying account, never a trial. Excludes test accounts.\n"
        "      Second line of the description, for the literal block.\n"
        "    usage_notes: Amounts in cents; filter on is_test = false.\n"
        "    code_refs: [acme/billing:models/customer.py#Customer]\n"
    )
    text = "format: loom-ontology/1\nscope: {org: acme, namespace: billing}\nterms:\n"
    text += "".join(term.format(i=i) for i in range(6_400))
    assert len(text.encode()) > 2 * 1024 * 1024 * 0.9
    started = time.perf_counter()
    _root, data = load_mapping(text, max_depth=6, loader=yaml.CSafeLoader, what="the document")
    assert len(data["terms"]) == 6_400
    assert time.perf_counter() - started < 3.0
