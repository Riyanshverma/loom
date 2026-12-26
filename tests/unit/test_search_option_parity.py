"""`search.query` and `knowledge.search` take the same knowledge options: every option
only one of them takes is named, with why, on its input model (`parity_exceptions`),
every shared option they read differently is named with how (`parity_differences`),
and every other shared option has the same bounds and default on both. The op reference
lists both maps."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from scripts.codegen.common import prose
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.memory.api.models_loom_search import SearchInput

ROOT = Path(__file__).resolve().parents[2]
# The address every op takes from the transport.
ADDRESS = {"org", "namespace"}
# The schema keys that carry wording or the MCP listing, not what the option accepts: an
# example is printed in the listing and fills the SDKs' contract vectors.
WORDING = {"description", "examples", "title", "x-mcp-hidden"}
MODELS: tuple[type[BaseModel], type[BaseModel]] = (SearchInput, KnowledgeSearchInput)


def _exceptions(model: type[BaseModel]) -> dict[str, str]:
    return dict(getattr(model, "parity_exceptions", {}))


def _differences(model: type[BaseModel]) -> dict[str, str]:
    return dict(getattr(model, "parity_differences", {}))


def _accepts(schema: Any) -> Any:
    """`schema` without its wording, so two copies of one option compare equal."""
    if isinstance(schema, dict):
        return {k: _accepts(v) for k, v in schema.items() if k not in WORDING}
    if isinstance(schema, list):
        return [_accepts(v) for v in schema]
    return schema


def _shared() -> set[str]:
    return set(SearchInput.model_fields) & set(KnowledgeSearchInput.model_fields) - ADDRESS


@pytest.mark.parametrize(("model", "other"), [MODELS, MODELS[::-1]])
def test_every_option_only_one_op_takes_is_named_with_why(
    model: type[BaseModel], other: type[BaseModel]
) -> None:
    """Fails when an option is added to one op alone without its reason, or a reason
    outlives the option or names one both ops take."""
    one_sided = set(model.model_fields) - set(other.model_fields) - ADDRESS
    assert set(_exceptions(model)) == one_sided


def test_every_shared_option_reads_alike_unless_named_with_how() -> None:
    """Fails when a shared option's bounds, type or default drift between the two ops
    without a `parity_differences` entry that says how."""
    differences = _differences(SearchInput)
    assert set(differences) <= _shared(), "a difference names an option one op lacks"
    assert not _differences(KnowledgeSearchInput), "the differences are kept on one side"
    mine = SearchInput.model_json_schema()["properties"]
    theirs = KnowledgeSearchInput.model_json_schema()["properties"]
    drifted = [
        name
        for name in sorted(_shared() - set(differences))
        if _accepts(mine[name]) != _accepts(theirs[name])
    ]
    assert drifted == []


@pytest.mark.parametrize("model", MODELS)
def test_every_reason_is_one_short_sentence(model: type[BaseModel]) -> None:
    """Fails when a reason the op reference prints is empty, runs past one sentence or
    200 characters, or ends without a full stop."""
    for name, reason in {**_exceptions(model), **_differences(model)}.items():
        assert reason.endswith("."), name
        assert len(reason) <= 200, name
        assert ". " not in reason.rstrip("."), name


def test_the_op_reference_lists_every_exception_and_difference() -> None:
    """Fails when the generated op reference is not regenerated after a reason
    changes, so a reader would see a stale list."""
    pages = {
        SearchInput: (ROOT / "docs/reference/operations/search.md").read_text(),
        KnowledgeSearchInput: (ROOT / "docs/reference/operations/knowledge.md").read_text(),
    }
    for model, page in pages.items():
        for name, reason in {**_exceptions(model), **_differences(model)}.items():
            assert f"| `{name}` | {prose(reason)} |" in page, name
