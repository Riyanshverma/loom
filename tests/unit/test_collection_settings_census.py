"""Every namespace setting added since the archive is settable on a collection too, and
both read it back, unless `NAMESPACE_ONLY` says why not.

`EARLIER_FIELDS` is the frozen list of `namespace.register` fields that came before the
archive; every other input field is classified here: set on both subjects
(`SHARED_FIELDS`, with the path `namespace.get` and the `collection.list` item read it back
by), a request option of the call itself (`REQUEST_OPTIONS`), or a namespace's own
(`NAMESPACE_ONLY`, with why). A field set on both carries the same type and bounds on
`collection.settings_set`, and the dashboard's settings dialogs show a row for it
(`SETTING_FIELDS` in `frontend/src/flows/namespaceSettings/fields.ts`), unless `NO_ROW`
says why not. The dialogs' opt-out and replacement limits are the server's.

`tests/integration/test_collection_settings_census.py` sets each field both ways on both
subjects and reads it back.
"""

from __future__ import annotations

import re
import types
from pathlib import Path
from typing import Any, Union, get_args, get_origin

import pytest
from pydantic import BaseModel

from server.identity.api.models import NamespaceGetOutput, NamespaceRegisterInput
from server.identity.api.models_collections import CollectionSettingsSetInput, _CollectionEntry
from server.identity.api.models_labels import LABEL_FIELDS
from server.knowledge.domain.attribution_optout import MAX_CHANGES
from server.knowledge.domain.lifecycle import PREFERRED_MAX
from server.memory.domain.decision_categories import CATEGORIES_MAX, DEFAULT_CATEGORIES

# input field -> the path `namespace.get` and the `collection.list` item read it back by
SHARED_FIELDS: dict[str, str] = {
    "archived_on": "archived_on",
    "preferred_namespaces": "preferred_namespaces",
    "archived_down_rank_factor": "archived_down_rank_factor",
    "attribution_opt_out_add": "attribution_opt_out",
    "attribution_opt_out_remove": "attribution_opt_out",
    "facet_person_grouping": "facet_person_grouping",
    "assistant_default_namespaces": "assistant_default_namespaces",
    "decision_categories": "decision_categories",
    # read back at the top level too, and set by its own row
    "label_person_writes": "label_person_writes",
    **{f: f"label_settings.{f}" for f in LABEL_FIELDS if f != "label_person_writes"},
}
# On both inputs, with no read-back: how the call itself runs.
REQUEST_OPTIONS = frozenset({"dry_run", "preview_sha256"})
# A namespace's own setting, which a collection does not take, with why.
NAMESPACE_ONLY: dict[str, str] = {
    "classification": "restricts a registered namespace to a token that names it and a direct "
    "grant of the caller's own; a collection is admitted by its grants alone, before the "
    "restricted gate (authz.check_authorized), and namespace.register refuses its name",
    "expected_owner_email": "only namespace.register can transfer a namespace to a new owner",
    "writer_proposals": "only a memory namespace accepts proposals to its shared memory "
    "under namespace.register's rule for writers and agents",
    "memory_protection": "memories in a collection, a personal one's chat memories included, "
    "are not protected: protection is a memory namespace's person rule beside the review rule "
    "(namespace.PERSON_RULES), which a collection does not take, set only by "
    "namespace.register on a person's own call (namespace.admit_person_rule)",
    "clean_up_auto": "the daily clean-up reads only namespaces of kind `memory` "
    "(clean_up.clean_up_namespaces), so on a collection it would expire nothing",
}
# A field set on both that the settings dialogs show no row for, with why.
NO_ROW: dict[str, str] = {
    "archived_down_rank_factor": "a search tuning factor set with `loom call`; the dialogs "
    "show the archive date and the replacements, as a source's archive does",
}
# The `namespace.register` fields before the archive; never extended.
EARLIER_FIELDS = frozenset(
    {
        "active",
        "budget_alert_inbox",
        "capture_generation_io",
        "captured_conflict_confidence",
        "captured_conflict_policy",
        "classify_endpoint",
        "classify_prompt_template",
        "code_change_policy",
        "conflict_threshold",
        "consolidation_enabled",
        "conversation_logging_enabled",
        "coverage_sweep",
        "curator_mode",
        "daily_cost_cap_usd",
        "daily_user_cost_cap_usd",
        "default_conflict_policy",
        "description",
        "document_auto_anchors",
        "document_repo",
        "document_review",
        "join_policy",
        "kind",
        "link_suggestions",
        "namespace",
        "org",
        "owner_email",
        "proposal_policy",
        "protected_prefixes",
        "reminder_inbox",
        "requires_approval",
        "rerank_endpoint",
        "rerank_prompt_template",
        "retention_days",
        "retrieval_defaults",
        "review_policy",
        "tag_registry",
        "tags",
        "traffic_class",
        "user_corrections",
        "visibility",
        "warm_days",
    }
)
FIELDS_TS = Path(__file__).parents[2] / "frontend/src/flows/namespaceSettings/fields.ts"

NAMESPACE_FIELDS = NamespaceRegisterInput.model_fields
COLLECTION_FIELDS = CollectionSettingsSetInput.model_fields


def _row(field: str) -> str:
    """The dashboard row a field is set by: the opt-out list's two changes share the row
    named for the list they read back as, and the label settings read back under
    `label_settings` one row, the panel named for them."""
    if SHARED_FIELDS[field].startswith("label_settings."):
        return "label_settings"
    return SHARED_FIELDS[field] if field.startswith("attribution_opt_out_") else field


def _resolve(model: type[BaseModel], path: str) -> Any:
    """The annotation at the dotted `path` through `model`'s fields, unwrapping `X | None`
    at each step; a KeyError names a missing step."""
    annotation: Any = model
    for step in path.split("."):
        if get_origin(annotation) in (Union, types.UnionType):
            [annotation] = [a for a in get_args(annotation) if a is not type(None)]
        annotation = annotation.model_fields[step].annotation
    return annotation


def _shape(model: type[BaseModel], field: str) -> tuple[Any, ...]:
    """What a field accepts: its type, its bounds and its default."""
    info = model.model_fields[field]
    return info.annotation, info.metadata, info.default


def test_every_new_field_is_classified() -> None:
    known = EARLIER_FIELDS | SHARED_FIELDS.keys() | REQUEST_OPTIONS | NAMESPACE_ONLY.keys()
    for name in NAMESPACE_FIELDS:
        assert name in known, (
            f"classify {name}: add it to collection.settings_set and SHARED_FIELDS, or to "
            "NAMESPACE_ONLY with a reason"
        )


def test_the_classes_do_not_overlap() -> None:
    classes = [EARLIER_FIELDS, SHARED_FIELDS.keys(), REQUEST_OPTIONS, NAMESPACE_ONLY.keys()]
    named = [name for c in classes for name in c]
    assert len(named) == len(set(named))
    assert NO_ROW.keys() <= SHARED_FIELDS.keys()


@pytest.mark.parametrize("field", [*SHARED_FIELDS, *sorted(REQUEST_OPTIONS)])
def test_shared_fields_on_collection_settings_set(field: str) -> None:
    assert field in COLLECTION_FIELDS, f"{field} is settable on a namespace but not a collection"
    assert _shape(CollectionSettingsSetInput, field) == _shape(NamespaceRegisterInput, field)


@pytest.mark.parametrize("field", list(SHARED_FIELDS))
@pytest.mark.parametrize("model", [NamespaceGetOutput, _CollectionEntry])
def test_shared_fields_read_back(field: str, model: type[BaseModel]) -> None:
    _resolve(model, SHARED_FIELDS[field])


def test_namespace_only_not_on_collection() -> None:
    assert not NAMESPACE_ONLY.keys() & COLLECTION_FIELDS.keys()


def test_setting_fields_match() -> None:
    """Each row of the dialogs sets a field of the census, and each field the server
    serves has its row."""
    [rows] = re.findall(r"SETTING_FIELDS: [^=]*= \[(.*?)\n\];", FIELDS_TS.read_text(), re.S)
    shown = set(re.findall(r'\bname: "(\w+)"', rows))
    assert shown
    assert shown <= {_row(f) for f in SHARED_FIELDS}
    missing = {_row(f) for f in SHARED_FIELDS if f not in NO_ROW} - shown
    assert not missing, f"no SETTING_FIELDS row for {sorted(missing)}: add one, or a NO_ROW reason"


def test_the_opt_out_limit_matches_the_server() -> None:
    """The dialog refuses a list the server would: its per-call limit is the server's."""
    [limit] = re.findall(r"\bMAX_OPT_OUT_CHANGES = (\d+);", FIELDS_TS.read_text())
    assert int(limit) == MAX_CHANGES


def test_the_replacement_limit_matches_the_server() -> None:
    """The dialog's hint names the most replacements the server takes."""
    [limit] = re.findall(r"\bMAX_PREFERRED_NAMESPACES = (\d+);", FIELDS_TS.read_text())
    assert int(limit) == PREFERRED_MAX


def test_the_category_limit_and_defaults_match_the_server() -> None:
    """The dialog names the defaults an empty list reads as, and refuses no list the server
    takes: both are the server's."""
    text = FIELDS_TS.read_text()
    [limit] = re.findall(r"\bMAX_DECISION_CATEGORIES = (\d+);", text)
    assert int(limit) == CATEGORIES_MAX
    [listed] = re.findall(r"\bDEFAULT_DECISION_CATEGORIES: [^=]*= \[(.*?)\];", text, re.S)
    assert tuple(re.findall(r'"([^"]+)"', listed)) == DEFAULT_CATEGORIES
