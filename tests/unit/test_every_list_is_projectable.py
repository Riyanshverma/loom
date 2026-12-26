"""Every list is projectable.

The lists named in `PROJECTED` take `fields`, resolved once and stamped on
rows that extend `ProjectedRow`; unset, a page is byte-identical.
The ratchet: every list-shaped input the census finds (`_list_inputs`) that
takes `limit` either takes `fields` or is named below with a reason."""

from __future__ import annotations

import collections.abc
import importlib
import re
from pathlib import Path
from typing import get_args, get_origin

import pytest
from pydantic import BaseModel

from server.code.api import models_repos as code
from server.core.errors import ValidationError
from server.identity.api import models_grants
from server.insights.api import models_audit, models_session
from server.knowledge.api import models_conversations as conversations
from server.knowledge.api import models_knowledge as knowledge
from server.knowledge.api import models_query_history as query_history
from server.live.api import models_sources as live_sources
from server.memory.api import models_conflicts as conflicts
from server.memory.api import models_crud as crud
from server.memory.api import models_stewardship as stewardship
from server.operations import read_projection
from server.operations.registry import ALL_OPERATIONS
from server.tasks.api import models_run as run
from tests.unit.served_routes import route_bodies

_SERVER = Path(__file__).resolve().parents[2] / "server"


def _wire_model_files() -> list[Path]:
    """The registry core's modules and every domain package's api modules."""
    return sorted({*(_SERVER / "operations").rglob("*.py"), *_SERVER.glob("*/api/**/*.py")})


def _module_name(path: Path) -> str:
    parts = path.relative_to(_SERVER.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


# List-shaped inputs that take `limit` but not yet `fields`. A new list
# operation ships with `fields`; an entry here needs a reason. Remove a line
# when its operation gains the projection; never add one without a reason.
UNPROJECTED: dict[str, str] = {
    "HelpSearchInput": "at most ten short hits of the shipped docs, read whole",
    "CollectionListInput": "four short fields per collection; a page is read whole",
    "BlacklistListInput": "a short admin list; no page reads it in part",
    "EntityHistoryInput": (
        "several lists of short decision and join entries in one answer, read whole; "
        "`only` narrows it to one list"
    ),
    "KnowledgeGapsListInput": "a short admin list of at most 200 gaps; the tile reads it whole",
    "KnowledgeLegalHoldListInput": (
        "an admin list of at most 200 holds a page, which the Holds and erasures page and"
        " `loom holds list` read whole"
    ),
    "KnowledgeReportsListInput": "a queue of at most 200 short rows that carry no text",
    "TransferListInput": "a platform admin's at most 200 short rows, without maps or results",
    "OrgListInput": (
        "a platform admin's page of at most 500 orgs of nine short fields,"
        " the longest a display name of at most 200 bytes"
    ),
    "KnowledgeCorrectionsListInput": "a page of at most 100 short records that carry no text",
    "AdminConsentListInput": (
        "at most 500 group consents a page, seven fields each, none of them text: ids, names,"
        " two times and the namespaces the bot may read, cut to the reader's view"
    ),
    "AssistantFeedbackListInput": (
        "an admin list kept off MCP of at most 200 answers a page, each of short label fields"
        " and at most 64 cited items; a note is read only when `include_notes` asks for it"
    ),
    "CellBlacklistGlobalListInput": (
        "a cell operator's at most 50 global patterns, `truncated` when more exist, each of"
        " at most 4096 characters, its reason cut at 512 characters and its author at 256"
    ),
    "CellSettingsHistoryInput": (
        "a cell operator's at most 50 changes of one setting, each value cut at 2048 characters"
    ),
    "CodeHistoryInput": "a per-file history read whole",
    "CodeSymbolHistoryInput": "a per-symbol history read whole",
    "ConflictsAllowlistListInput": "a short admin list",
    "ConsolidationsListInput": (
        "at most the 500 newest runs, sixteen fields each (ids, keys, model, counts), never a"
        " memory's text; the merged ids and keys are the cluster's members, at most 1000, each"
        " key of any length"
    ),
    "ContentScreenTermsListInput": (
        "an org admin's list kept off MCP, five short fields per term (an id, the term of at"
        " most 256 characters, its action, its author and a time), which the Guardrails page"
        " and `loom guardrails screen-terms list` read whole"
    ),
    "ConversationListInput": "messages carry content; a caller reads them whole",
    "CredentialsListInput": (
        "an operator read kept off MCP (the dashboard and `loom call`); the dashboard's"
        " credential rows show nearly every field of each entry"
    ),
    "DelegationListInput": (
        "at most 200 consents a page, thirteen short fields each, none of them text"
    ),
    "ErasureListInput": "an admin history list read whole",
    "ErasureSuppressionsListInput": (
        "an admin list of short count entries, one per erased person, read whole"
    ),
    "FactsListInput": "graph rows read whole by the explorer",
    "GrantsListInvitesInput": "seven short fields per open invitation, none of them text",
    "GovernanceLabelledListInput": (
        "a person's review page of short rows (ids, a title cut at the answer's bound, counts"
        " and namespace names), which the Labelled outputs tab reads whole; not on MCP"
    ),
    "InboxListInput": (
        "at most 500 inboxes, each with its settings: a description of at most 2000 characters,"
        " a webhook URL of at most 2048 and at most 200 posters, each of any length"
    ),
    "KnowledgeDedupListInput": "an admin list read whole",
    "LearningsListInput": "SDK-only",
    "MemoryDedupListInput": "an admin list read whole",
    "MemoryHistoryInput": (
        "at most 500 revisions of one key a page, each with the value the history panel"
        " compares with the current one"
    ),
    "MemoryRecordHistoryInput": "a history read whole",
    "MemorySchemaListInput": "a short schema list",
    "NamespaceGuideHistoryInput": "six short fields per revision, never the guide's text",
    "NamespaceListInput": "the directory; every column is shown",
    "ProcedureListInput": "SDK-only",
    "ProjectionFailureListInput": "an ops list read whole",
    "SearchTraceLogInput": "a diagnostic list read whole",
    "SessionBriefListInput": (
        "at most the 50 most recently saved brief summaries, a goal of at most 160 characters"
        " and a status line of at most 200 each, never the brief's text, which `brief_chars`"
        " counts"
    ),
    "SettingsHistoryInput": (
        "a platform admin's at most 1000 setting changes, seven fields each, every one of which"
        " the dashboard's Recent changes renders; the value and the one before are never cut"
    ),
    "SkillListInput": "four short fields per skill; a page is read whole",
    "TaskHistoryInput": (
        "at most 1000 events of one task a page in seq order, read on by `since_seq`, each"
        " note of at most 8000 characters and a reason of about 2000; an accepted event's"
        " patch carries its constraints, which `task.accept` takes up to 8000 characters,"
        " and an edit or finish the keys of its brief or outcome, never their values"
    ),
    "UserCorrectionsListInput": (
        "at most 200 events of short fields, the longest an excerpt of at most 400 characters"
    ),
}

# The lists that take `fields` and page rows that extend `ProjectedRow`, by input, each
# with its row (`test_every_list_of_projected_rows_is_named`). `task.list` takes `fields`
# too, over tasks it serves as plain objects.
PROJECTED: dict[str, type[BaseModel]] = {
    "AuditListInput": models_audit.AuditListRow,
    "RunListInput": run.RunRow,
    "ConversationThreadsInput": conversations.ConversationThreadSummary,
    "ConversationListSavedMessagesInput": conversations._SavedMessageHit,
    "ConflictsListInput": conflicts._ConflictRow,
    "GrantsListInput": models_grants._GrantEntry,
    "CodeReposInput": code.CodeRepoSummary,
    "KnowledgeListInput": knowledge._KnowledgeListEntry,
    "LiveSourceListInput": live_sources.LiveSourceRow,
    "MemoryListInput": crud._MemoryListEntry,
    "QueryHistoryListInput": query_history.QueryHistorySource,
    "SessionListInput": models_session.SessionListRow,
    "StewardshipListInput": stewardship.StewardshipItem,
}


def _list_inputs() -> dict[str, type[BaseModel]]:
    """{class name: model} for each list-shaped input model a wire model module defines,
    whatever its bases, and for each body a route outside the registry declares: the
    `/v1/admin/*` routes keep their models in `app/`, which the module scan does not read."""
    pat = re.compile(r"\w*(?:List|Threads|Repos|History|Search)\w*Input")
    out: dict[str, type[BaseModel]] = {}
    for path in _wire_model_files():
        module = importlib.import_module(_module_name(path))
        for name, value in vars(module).items():
            if (
                pat.fullmatch(name)
                and isinstance(value, type)
                and issubclass(value, BaseModel)
                and value.__module__ == module.__name__
            ):
                # A name is the census's key: two models of one name would share a reason.
                assert name not in out, f"two list inputs named {name}"
                out[name] = value
    for body in route_bodies().values():
        model = body.annotation
        if (
            isinstance(model, type)
            and issubclass(model, BaseModel)
            and pat.fullmatch(model.__name__)
        ):
            # A body from a wire model module was found above, as this same model.
            name = model.__name__
            assert out.get(name, model) is model, f"two list inputs named {name}"
            out[name] = model
    return out


def _projected_rows(output: type[BaseModel]) -> set[type]:
    """The `ProjectedRow` subclasses an op's output holds in a list or sequence field,
    optional or not."""
    rows: set[type] = set()
    for field in output.model_fields.values():
        for shape in (field.annotation, *get_args(field.annotation)):
            if get_origin(shape) in (list, collections.abc.Sequence):
                (row,) = get_args(shape)
                if isinstance(row, type) and issubclass(row, read_projection.ProjectedRow):
                    rows.add(row)
    return rows


def _op_inputs() -> dict[str, type[BaseModel]]:
    """{class name: model} for each op's input model: PROJECTED names the inputs of ops,
    found by the registry whatever their names."""
    out: dict[str, type[BaseModel]] = {}
    for op in ALL_OPERATIONS:
        name = op.input_model.__name__
        assert out.get(name, op.input_model) is op.input_model, f"two op inputs named {name}"
        out[name] = op.input_model
    return out


def test_every_list_with_a_limit_takes_fields_or_is_named() -> None:
    inputs = _list_inputs()
    # Read from `model_fields`: an inherited field counts, and `fields` of any type does.
    with_limit = {n for n, model in inputs.items() if "limit" in model.model_fields}
    unprojected = {n for n in with_limit if "fields" not in inputs[n].model_fields}
    unnamed = sorted(unprojected - set(UNPROJECTED))
    assert not unnamed, (
        f"{unnamed} take limit but not fields: give each the projection "
        "(ProjectedRow + project_rows) or name it in UNPROJECTED with a reason"
    )
    stale = set(UNPROJECTED) - unprojected
    assert not stale, f"remove from UNPROJECTED (projected, no limit, or gone): {sorted(stale)}"


def test_each_projected_list_pages_rows_of_the_projected_base() -> None:
    inputs = _op_inputs()
    for name, row in PROJECTED.items():
        assert issubclass(row, read_projection.ProjectedRow), row.__name__
        assert name in inputs, f"no op takes {name}"
        # The row is one the list's op answers with, not a row of another list.
        ops = [op for op in ALL_OPERATIONS if op.input_model is inputs[name]]
        assert all(row in _projected_rows(op.output_model) for op in ops), (
            f"{name}'s op lists no {row.__name__}"
        )


def test_every_list_of_projected_rows_is_named() -> None:
    """Fails when an op that takes `fields` and pages rows that extend `ProjectedRow` is
    left out of PROJECTED, so that no test reads its row, whatever its input is named."""
    paged = {
        op.input_model.__name__
        for op in ALL_OPERATIONS
        if "fields" in op.input_model.model_fields and _projected_rows(op.output_model)
    }
    unnamed = sorted(paged - set(PROJECTED))
    assert not unnamed, (
        f"{unnamed} take fields and page ProjectedRow rows: name each in PROJECTED with its row"
    )


def test_projected_rows_reads_optional_and_sequence_fields() -> None:
    """Fails when an output that holds its rows in an optional list or a sequence hides
    them from `_projected_rows`, so an op that pages them escapes
    `test_every_list_of_projected_rows_is_named`."""

    class Row(read_projection.ProjectedRow):
        key: str

    class Plain(BaseModel):
        name: str

    class Output(BaseModel):
        rows: list[Row] | None = None
        more: collections.abc.Sequence[Row] = ()
        names: list[Plain] = []

    class Bare(BaseModel):
        rows: list[Row]

    assert _projected_rows(Output) == {Row}
    assert _projected_rows(Bare) == {Row}


def test_each_projected_input_takes_fields() -> None:
    inputs = _op_inputs()
    for name in PROJECTED:
        # With or without `limit`: the ratchet above reads only the inputs that take one.
        assert "fields" in inputs[name].model_fields, name


def test_project_rows_stamps_the_page_and_leaves_it_alone_when_unset() -> None:
    rows = [
        models_grants._GrantEntry(
            subject="u", role="viewer", granted_at="2026-09-20T00:00:00Z", granted_by="a"
        )
        for _ in range(3)
    ]
    read_projection.project_rows(
        rows, models_grants._GrantEntry, None, always=frozenset({"subject"})
    )
    assert "granted_by" in rows[0].model_dump()
    read_projection.project_rows(
        rows, models_grants._GrantEntry, ["role"], always=frozenset({"subject"})
    )
    assert all(r.model_dump() == {"subject": "u", "role": "viewer"} for r in rows)
    with pytest.raises(ValidationError):
        read_projection.project_rows(
            rows, models_grants._GrantEntry, ["nope"], always=frozenset({"subject"})
        )
