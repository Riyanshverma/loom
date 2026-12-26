"""An item's information-flow label names `unknown` for a source class that was not kept;
a tool result's label keeps reply order and names each distinct value once; and every
audience label is listed wherever the vocabulary is written out by hand."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from scripts.codegen.docs_reference import _class_comments
from server.core import ifc
from server.knowledge.api.models_knowledge import DocumentAnswer, _SearchHit

ROOT = Path(__file__).resolve().parents[2]


def test_a_row_stored_before_its_class_was_kept_reads_unknown() -> None:
    assert ifc.ifc_of("", "members", False).ifc.source_class == "unknown"
    assert ifc.ifc_of("derived", "members", False).ifc.source_class == "derived"


def _item(ref: str, cls: str, label: str, machine: bool = False) -> ifc.ResultItemLabel:
    return ifc.ResultItemLabel(
        ref=ref, namespace="team", source_class=cls, audience_label=label, machine_authored=machine
    )


def test_a_result_label_dedupes_and_keeps_reply_order() -> None:
    items = [
        _item("doc:b", "imported", "public"),
        _item("doc:a", "asserted", "members", machine=True),
        _item("doc:c", "imported", "public"),
    ]
    label = ifc.result_label(items, unlabelled=2)
    assert label == {
        "source_classes": ["asserted", "imported"],
        "audience_labels": ["members", "public"],
        "machine_authored": True,
        "items": items,
        "unlabelled": 2,
    }
    assert ifc.result_label([], 3)["machine_authored"] is False


def _served() -> set[str]:
    """Each audience label `audience_label.py` serves: the `server.core.ifc` constants it
    imports, the restricted one as the lists write it."""
    tree = ast.parse((ROOT / "server/auth/audience_label.py").read_text(encoding="utf-8"))
    values = {
        getattr(ifc, alias.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "server.core.ifc"
        for alias in node.names
    }
    return {f"{v}<namespace>" if v == ifc.RESTRICTED_PREFIX else v for v in values}


LABELS = _served()

# Each list in a page or an SDK: its file, and a pattern whose group holds the list.
LISTS = {
    "read envelope": (
        "docs/reference/read-envelope.md",
        r"\| `audience_label` +\| string +\|(.*)\n",
    ),
    "security": (
        "docs/architecture/security.md",
        r"derives `audience_label` from the reach settings(.*?)\|\n\n",
    ),
    "python sdk rule": ("sdk/python/loom/audience.py", r"(`public` may reach.*?)within no"),
    "typescript sdk rule": ("sdk/typescript/src/audience.ts", r"(`public` may reach.*?)within no"),
    "python sdk hit": (
        "sdk/python/loom/knowledge.py",
        r"# Who the namespace that stores the chunk declares may read it:(.*?)audience_label:",
    ),
}


def test_the_served_labels_are_read_from_the_module_s_imports() -> None:
    """Fails when `_served` finds no import to read, and the lists' checks check nothing."""
    assert {ifc.PUBLIC, ifc.DEFAULT_LABEL, ifc.UNKNOWN, "restricted:<namespace>"} <= LABELS


def _quoted(text: str) -> set[str]:
    return set(re.findall(r"`([^`]+)`", text))


@pytest.mark.parametrize("copy", sorted(LISTS))
def test_every_audience_label_is_in_each_list_written_by_hand(copy: str) -> None:
    path, pattern = LISTS[copy]
    found = re.search(pattern, (ROOT / path).read_text(encoding="utf-8"), re.DOTALL)
    assert found is not None, f"{path}: no list where {pattern!r} reads it"
    assert LABELS - _quoted(found.group(1)) == set(), path


@pytest.mark.parametrize("model", [_SearchHit, DocumentAnswer])
def test_every_audience_label_is_in_the_field_s_description(model: type) -> None:
    assert LABELS - _quoted(_class_comments(model)["audience_label"]) == set()
