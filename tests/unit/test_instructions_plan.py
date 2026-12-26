"""memory.instructions_plan: the edit that brings an instruction file up to date with the
rules Loom holds for the repository.

`World` (`tests.unit.instructions_world`) replaces the store, the head reads and the
namespace checks.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pydantic
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from loom import instruction_sync as sync

from server.auth import authz
from server.code.app import memory_links
from server.code.domain.index import repos
from server.code.domain.index.repos import RegistryUnread
from server.core import ch_params, label_scope, pg
from server.core.errors import BackendUnavailableError, ValidationError
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_instructions import InstructionsPlanInput
from server.memory.app import event_ref_reads, instructions_plan
from server.memory.app.code_link_reads import memory_inputs
from server.memory.app.embedder_calibration import CalibrationResult, derive_thresholds
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.instruction_lines import id12
from server.memory.store import code_links as link_store
from server.memory.store import event_refs as ref_store
from server.memory.store import reads
from server.memory.store.rows import ZERO_UUID
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.event_ref_fakes import WIDGETS, WIDGETS_TAG, marked_head, repo_entry
from tests.unit.instructions_world import (
    ASSISTANT,
    ORG,
    RULE,
    TAG,
    USER,
    World,
    added_ids,
    line,
    mark,
    mid,
    plan,
    sha,
)
from tests.unit.instructions_world import world as world  # the fixture

# A removal entry a memory's version carries; a request that does not hold it reads no
# such version.
ENTRY = "finance#0:default_label"
# The derived shadow of the namespace the plans name.
SHADOW = "P~derived"


def _label_scope(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> None:
    """The request's label scope: the plain filter of the plan's namespaces, with `fields`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, **fields)

    monkeypatch.setattr(label_scope, "_loader", load)


# ---- namespaces


async def test_no_namespace_reason(world: World) -> None:
    out = await plan(namespaces=[])
    assert (out.reason, out.target_path, out.base_sha256) == ("no_namespace", "AGENTS.md", "")
    assert world.outcomes == ["no_namespace"]


async def test_not_readable_reason_names_namespace(world: World) -> None:
    out = await plan(namespaces=["P", "Q"])
    assert (out.reason, out.refused_namespace) == ("not_readable", "Q")


async def test_count_only_refused_records_its_reason(world: World) -> None:
    await plan(namespaces=[], count_only=True)
    await plan(namespaces=["Q"], count_only=True)
    assert world.outcomes == ["no_namespace", "not_readable"]


async def test_unverified_reach_fails_closed(world: World) -> None:
    world.readable.add("Q")
    world.unverified.add("Q")
    out = await plan(namespaces=["Q"])
    assert (out.reason, out.refused_namespace) == ("not_readable", "Q")


async def test_taken_up_namespaces_added(world: World) -> None:
    world.readable |= {"T", "U"}
    world.taken_up = ["T", "X", "U"]
    world.memory(1, ns="T")
    out = await plan()
    assert out.scanned.namespaces == ["P", "T", "U"]
    assert added_ids(out) == [mid(1)]
    assert out.added[0].own_namespace is False


async def test_taken_up_skipped_for_narrowed(world: World) -> None:
    world.readable.add("T")
    world.taken_up = ["T"]
    world.scope = ReadFilters(scope="own", user_id="u", session_id=None)
    out = await plan()
    assert out.scanned.namespaces == ["P"]


async def test_optional_namespace_refused_is_skipped(world: World) -> None:
    world.memory(1)
    out = await plan(optional_namespaces=["Q"])
    assert (out.reason, out.scanned.namespaces) == ("", ["P"])
    out = await plan(namespaces=["Q"], optional_namespaces=["P"])
    assert out.reason == "not_readable"


async def test_narrowed_refs_filtered(world: World) -> None:
    """Under a token narrowed to user u, bob's deleted memory never shapes the plan: its
    line stays."""
    world.memory(1, user_id="bob")
    world.ref(1)
    world.revise(1, tombstoned_at=datetime(2026, 12, 9), status="tombstoned")
    world.scope = ReadFilters(scope="own", user_id="u", session_id=None)
    out = await plan({"AGENTS.md": line(1, RULE) + "\n"}, user_id="u")
    assert (out.removed, out.edits, out.reason) == ([], [], "no_repo_tagged_memories")


# ---- reasons and counts


async def test_no_repo_tagged_reason(world: World) -> None:
    out = await plan({"AGENTS.md": "# App\n"})
    assert (out.reason, out.new_text, out.diff, out.edits) == (
        "no_repo_tagged_memories",
        None,
        "",
        [],
    )


async def test_none_eligible_counts(world: World) -> None:
    world.memory(1, tags=ASSISTANT)
    world.memory(2, status="proposed")
    world.memory(3, status="conflicted")
    world.memory(4, tags=(TAG, "source:claude-code", "decision:proposed", "source_role:user"))
    out = await plan()
    s = out.scanned
    assert out.reason == "none_eligible"
    assert (s.repo_tagged, s.said_by_assistant, s.waiting_review, s.other, s.undecided) == (
        4,
        1,
        1,
        1,
        1,
    )


async def test_other_reasons_counted(world: World) -> None:
    world.memory(1, status="conflicted")
    world.memory(2, expires_at=datetime(2026, 1, 1, tzinfo=UTC))
    world.memory(3, sensitivity="high")
    world.memory(4, memory_type="procedural")
    world.memory(5, "Email ops at jane.doe@example.com")
    world.memory(6)
    out = await plan()
    s = out.scanned
    assert (s.other, s.eligible, s.repo_tagged) == (5, 1, 6)
    counted = s.eligible + s.said_by_assistant + s.undecided + s.declined + s.other
    assert counted + s.waiting_review == s.repo_tagged


async def test_unnamed_empty_said_by_counts_as_assistant(world: World) -> None:
    world.memory(1, tags=(TAG,))
    out = await plan()
    assert (out.scanned.said_by_assistant, out.added) == (1, [])


async def test_all_stated_reason_and_second_plan_counts_marked(world: World) -> None:
    world.memory(1)
    world.memory(2, "Keep migrations additive.")
    first = await plan({"AGENTS.md": "# App\n"})
    assert added_ids(first) == [mid(1), mid(2)]
    assert first.new_text is not None
    second = await plan({"AGENTS.md": first.new_text})
    assert (second.reason, second.diff, second.new_text) == ("all_stated", "", None)
    assert (second.scanned.marked, second.scanned.already_stated) == (2, 0)
    assert second.already_stated == []


async def test_new_text_none_when_unchanged(world: World) -> None:
    world.memory(1, tags=ASSISTANT)
    out = await plan({"AGENTS.md": "# App\n"}, memory_ids=[mid(1)])
    assert (out.new_text, out.diff, out.edits) == (None, "", [])
    assert [r.reason for r in out.refused] == ["said_by_assistant"]


async def test_new_file_created(world: World) -> None:
    world.memory(1)
    out = await plan()
    assert (out.target_path, out.base_sha256) == ("AGENTS.md", "")
    assert out.new_text == (
        f"<!-- loom:learned -->\n## Rules learned in Loom sessions\n\n{line(1, RULE)}\n"
    )
    assert "new file mode 100644" in out.diff
    assert [e.op for e in out.edits] == ["insert"]
    assert world.outcomes == ["added"]


async def test_base_sha256_is_the_received_text(world: World) -> None:
    text = "# App\r\n"
    out = await plan({"AGENTS.md": text})
    assert out.base_sha256 == sha(text)


# ---- named memories


async def test_named_assistant_refused(world: World) -> None:
    world.memory(1, tags=ASSISTANT)
    out = await plan(memory_ids=[id12(mid(1))])
    assert [(r.memory_id, r.reason) for r in out.refused] == [(id12(mid(1)), "said_by_assistant")]
    assert out.scanned.said_by_assistant == 1


async def test_named_direct_write_allowed(world: World) -> None:
    world.memory(1, tags=(TAG,))
    out = await plan(memory_ids=[mid(1).upper()])
    assert added_ids(out) == [mid(1)]


async def test_named_proposed_refused_waiting_for_review(world: World) -> None:
    world.memory(1, status="proposed")
    out = await plan(memory_ids=[mid(1)])
    refusal = out.refused[0]
    assert (refusal.reason, refusal.detail) == ("not_active", "waiting for review")
    assert (out.scanned.waiting_review, out.scanned.repo_tagged) == (1, 1)


async def test_procedural_refused_with_pointer(world: World) -> None:
    world.readable.add("app-team")
    world.memory(1, ns="app-team", key="deploy/rollback", memory_type="procedural")
    world.memory(2, ns="app-team", key="deploy/roll back", memory_type="procedural")
    out = await plan(namespaces=["app-team"], memory_ids=[mid(1), mid(2)])
    assert [r.detail for r in out.refused] == [
        "loom skill save --from-memory app-team/deploy/rollback --namespace app-team "
        "--name <name> --description '<when to use it>'",
        "loom skill save --from-memory 'app-team/deploy/roll back' --namespace app-team "
        "--name <name> --description '<when to use it>'",
    ]


async def test_named_not_found_ambiguous_and_malformed(world: World) -> None:
    world.memory(2, memory_id="01234567-89ab-4000-8000-000000000001")
    world.memory(3, memory_id="01234567-89ab-4000-8000-000000000002")
    out = await plan(memory_ids=["0123456789ab", "ffffffffffff"])
    assert [r.reason for r in out.refused] == ["ambiguous_prefix", "not_found"]
    with pytest.raises(ValidationError):
        await plan(memory_ids=["not-an-id"])


async def test_prefix_collision_refused(world: World) -> None:
    world.memory(1, memory_id="01234567-89ab-4000-8000-000000000001")
    world.memory(2, memory_id="01234567-89ab-4000-8000-000000000002", value="Other rule here.")
    out = await plan(memory_ids=["01234567-89ab-4000-8000-000000000001"])
    assert [r.reason for r in out.refused] == ["id_prefix_collision"]
    assert out.added == []


async def test_named_skips_close_tier(world: World) -> None:
    world.fake_embedder = False
    world.memory(1, "Always run make check before pushing.")
    world.memory(2, "Run the checks before you push code.")
    world.same = {
        "Always run make check before pushing.",
        "Run the checks before you push code.",
        RULE,
    }
    out = await plan({"AGENTS.md": f"- {RULE}\n"}, memory_ids=[mid(1)])
    assert added_ids(out) == [mid(1)]
    assert [c.memory_id for c in out.close] == [mid(2)]
    assert world.embedded == [["Run the checks before you push code.", RULE]]


async def test_locate_ceiling_named_uuid_handled(world: World) -> None:
    world.memory(1)
    world.too_broad = True
    out = await plan(memory_ids=[mid(1), id12(mid(1))])
    assert added_ids(out) == [mid(1)]
    assert out.scanned.truncated
    assert out.unavailable[0].startswith("partial: rules from Loom — P holds too many memories")
    refusal = out.refused[0]
    assert (refusal.reason, refusal.detail) == (
        "not_found",
        "P holds too many memories for this repository to look up a 12-character id; "
        "copy the full id from the Memories page (Copy id)",
    )


async def test_locate_ceiling_is_not_no_repo_tagged(world: World) -> None:
    """A scan cut at the locate's ceiling found memories it could not read, never none."""
    world.too_broad = True
    out = await plan()
    assert out.reason == "none_eligible"
    assert out.unavailable[0].startswith("partial: rules from Loom — P holds too many memories")


async def test_named_uuid_outside_read_scope_is_not_found(world: World) -> None:
    world.memory(1, user_id="bob", located=False)
    world.scope = ReadFilters(scope="own", user_id="u", session_id=None)
    out = await plan(memory_ids=[mid(1)], user_id="u")
    assert [r.reason for r in out.refused] == ["not_found"]


async def test_named_untagged_refused(world: World) -> None:
    world.memory(1, tags=("source_role:user",), located=False)
    out = await plan(memory_ids=[mid(1)])
    assert [r.reason for r in out.refused] == ["not_tagged_for_repo"]
    assert out.reason == "no_repo_tagged_memories"


async def test_located_memory_whose_head_the_label_scope_leaves_out_is_no_rule(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locate judges a key's newest tagged version, and its head can be a later one.
    Fails when the plan serves a head the request's label scope leaves out (its text is
    added), reads one as a deleted memory (the named one is refused `not_active`, where
    an id the plan did not find is `not_found`), or counts its key as scanned."""
    world.memory(1)
    world.memory(2, "Keep migrations additive.")
    world.memory(3, "Ship small changes.")
    world.revise(1, reach_removed=[ENTRY])
    world.revise(2, reach_removed=[ENTRY])
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    out = await plan(memory_ids=[mid(1)])
    assert [(r.memory_id, r.reason, r.detail) for r in out.refused] == [(mid(1), "not_found", "")]
    assert added_ids(out) == [mid(3)]
    s = out.scanned
    assert (s.repo_tagged, s.eligible, s.other) == (1, 1, 0)
    # No later read names a memory the plan left out.
    assert [keys for _, keys, _, _ in world.ood_reads] == [("rules/k3",)]


async def test_named_memory_the_scan_skips_and_the_label_scope_leaves_out_counts_nowhere(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scan counts no located memory of a status it skips. Fails when a named one
    whose head the label scope leaves out is counted as refused all the same."""
    world.memory(1, status="rejected")
    world.revise(1, reach_removed=[ENTRY])
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    out = await plan(memory_ids=[mid(1)])
    assert [(r.memory_id, r.reason, r.detail) for r in out.refused] == [(mid(1), "not_found", "")]
    assert (out.scanned.repo_tagged, out.scanned.other) == (0, 0)


# A label scope that leaves out a row of each kind of `_LEFT_OUT`.
_NARROW: dict[str, Any] = {
    "unheld": {"P": (ENTRY,)},
    "shadows": {SHADOW: (1, 2)},
    "per_item": {SHADOW: frozenset({2})},
}
# The namespace and label columns of a head that scope leaves out.
_LEFT_OUT: dict[str, tuple[str, dict[str, Any]]] = {
    "a removal the request does not hold": ("P", {"reach_removed": [ENTRY]}),
    "a label set the request does not read": (SHADOW, {"label_set_id": 3}),
    # The plan's reads run under the `none` ceiling.
    "a label set that carries items": (SHADOW, {"label_set_id": 2}),
}


@pytest.mark.parametrize("count_only", [False, True])
@pytest.mark.parametrize("left_out", list(_LEFT_OUT))
@pytest.mark.parametrize(
    "named",
    [
        [],  # a candidate
        [mid(1)],
        [id12(mid(1))],
        [mid(1), mid(1)],
        [mid(1), mid(9)],  # beside an id no memory has
        [mid(9), mid(1)],
        [mid(1), mid(2)],  # beside a memory that becomes a rule
        [mid(2), mid(1)],
    ],
)
async def test_memory_whose_head_the_label_scope_leaves_out_answers_as_one_not_located(
    world: World, monkeypatch: pytest.MonkeyPatch, named: list[str], left_out: str, count_only: bool
) -> None:
    """The whole answer, and the counts of a `count_only` call, are the ones a plan gives
    when memory 1 does not exist, whether the locate returned its key or not, in the
    namespace or in its derived shadow. Fails when a located key whose head the label
    scope leaves out counts in `scanned`, is refused once where it is named twice, or is
    refused after the ids the plan did not find."""
    namespace, label = _LEFT_OUT[left_out]
    _label_scope(monkeypatch, **_NARROW)
    world.memory(2, "Keep migrations additive.")
    world.memory(3, "Ship small changes.", tags=ASSISTANT)
    files = {"AGENTS.md": f"# App\n{line(1, RULE)}\n"}
    asked: dict[str, Any] = {"memory_ids": named, "count_only": count_only}
    absent = (await plan(files, **asked)).model_dump()
    for located in (False, True):
        world.memory(1, ns=namespace, located=located, **label)
        world.ref(1, ns=namespace)
        assert (await plan(files, **asked)).model_dump() == absent, located
    # Under a scope that reads every label the memory is read.
    _label_scope(monkeypatch, shadows={SHADOW: (1, 2, 3)})
    assert (await plan(files, **asked)).model_dump() != absent


def _memory_keys(reads: list[list[tuple[str, ...]]]) -> list[list[str]]:
    return [[key[5] for key in keys] for keys in reads]


async def test_heads_a_plan_reads(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A plan reads in full the heads of its named, best ranked and cited memories, in one
    read by key. Under a label scope that reads a label column it first reads the label
    columns alone of each located key and of each memory a marker names, once: never the
    value of a memory it does not serve, and never more keys than the locate returned and
    the markers name."""
    monkeypatch.setattr(instructions_plan, "HEAD_POOL", 2)
    for i in range(1, 5):
        world.memory(i, f"Rule number {i} holds.", reinforcement=i)
    world.memory(5, "Use pnpm.", located=False)  # cited
    world.ref(5, "Use pnpm.")
    world.memory(6, "Ship on Fridays.", located=False)  # a ref no marker names
    world.ref(6, "Ship on Fridays.")
    files = {"AGENTS.md": f"{line(5, 'Use pnpm.')}\n"}
    served = [["rules/k4", "rules/k3", "rules/k5"]]
    plain = await plan(files)
    assert (_memory_keys(world.head_reads), world.label_reads) == (served, [])
    world.head_reads.clear()
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    assert await plan(files) == plain
    assert _memory_keys(world.label_reads) == [
        ["rules/k1", "rules/k2", "rules/k3", "rules/k4", "rules/k5"]
    ]
    assert _memory_keys(world.head_reads) == served


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_label_read_of_a_plan_binds_one_field_of_keys_a_statement(
    world: World, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Under a label scope that reads a label column a plan judges every key the locate
    returned by its label columns, in statements that each bind one form field of keys
    under either store, and reads in full the ranked ones alone. Fails when a statement
    binds every key, a slice drops or repeats one, or the plan reads the value of a
    memory it does not rank."""
    for i in range(1, 1_001):
        world.memory(i, f"Rule number {i} holds.", key=f"conventions/reviews/how-we-work/{i:04d}")
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    names = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    bound: list[list[tuple[str, ...]]] = []

    def answer(keys: list[tuple[str, ...]]) -> list[dict[str, Any]]:
        bound.append(keys)
        return [
            dict(zip(names, key, strict=True))
            | {"version": 1, "input_namespaces": [], "label_set_id": 0, "reach_removed": []}
            for key in keys
        ]

    async def fetch(sql: str, *columns: list[str]) -> list[dict[str, Any]]:
        return answer(list(zip(*columns, strict=True)))

    if authority == "postgres":
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "fetch", fetch)
    else:
        statements = RecordingCH().on(
            "FROM loom.memory FINAL", lambda sql, params: answer([tuple(k) for k in params["keys"]])
        )
        statements.install(monkeypatch)
    monkeypatch.setattr(
        instructions_plan, "label_heads_by_identity_keys", reads.label_heads_by_identity_keys
    )
    out = await plan()
    assert len(bound) > 1 and all(ch_params.fits(part) for part in bound)
    assert sorted(key for part in bound for key in part) == sorted(world.heads)
    assert [len(keys) for keys in world.head_reads] == [instructions_plan.HEAD_POOL]
    assert len(out.added) == 5


@pytest.mark.parametrize("named", [[], [mid(1)], [id12(mid(1))], [mid(1), mid(2)]])
async def test_head_that_turns_left_out_while_the_plan_reads_answers_as_one_not_located(
    world: World, monkeypatch: pytest.MonkeyPatch, named: list[str]
) -> None:
    """A head can change between the plan's read of its label columns and its read of the
    row. Fails when a head the label scope leaves out by then is served, read as a deleted
    memory (the named one refused `not_active`, its line removed) or counted: the plan
    takes a second pass, whose answer is the one it gives without the memory."""
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    world.memory(2, "Keep migrations additive.")
    files = {"AGENTS.md": f"# App\n{line(1, RULE)}\n"}
    absent = (await plan(files, memory_ids=named)).model_dump()
    world.memory(1)
    world.ref(1)
    world.label_reads.clear()
    world.after_label_read = [lambda: world.revise(1, reach_removed=[ENTRY])]
    assert (await plan(files, memory_ids=named)).model_dump() == absent
    assert len(world.label_reads) == 2


async def test_plan_whose_second_pass_reads_another_changed_head_is_sent_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a plan answers from a pass that read a head the label scope leaves out,
    or takes a third pass: the call is refused as one to send again."""
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    world.memory(1)
    world.memory(2, "Keep migrations additive.")
    world.after_label_read = [
        lambda: world.revise(1, reach_removed=[ENTRY]),
        lambda: world.revise(2, reach_removed=[ENTRY]),
    ]
    with pytest.raises(BackendUnavailableError) as refused:
        await plan()
    assert (refused.value.status_code, refused.value.extra["retry_after_s"]) == (503, 1)
    assert (len(world.label_reads), world.outcomes) == (2, [])


async def test_memory_the_label_scope_leaves_out_takes_no_place_among_the_ranked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a key whose head the label scope leaves out is ranked before it is
    dropped: it takes the place of a memory the plan would read, and cuts the scan."""
    monkeypatch.setattr(instructions_plan, "HEAD_POOL", 1)
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    world.memory(1, reinforcement=9)
    world.revise(1, reach_removed=[ENTRY])
    world.memory(2, "Keep migrations additive.")
    out = await plan()
    s = out.scanned
    assert (added_ids(out), s.looked_at, s.truncated) == ([mid(2)], 1, False)


async def test_key_with_no_row_is_a_deleted_memory_under_a_label_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key with no row is not one the label scope leaves out. Fails when the plan
    forgets it: its named id answers `not_found` and its line stays, where a memory that
    went away is refused `not_active` and its line is removed."""
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    world.memory(1)
    world.memory(2, "Keep migrations additive.", located=False)
    world.ref(2, "Keep migrations additive.")
    world.heads.clear()
    files = {"AGENTS.md": f"{line(2, 'Keep migrations additive.')}\n"}
    out = await plan(files, memory_ids=[mid(1)])
    assert [(r.memory_id, r.reason) for r in out.refused] == [(mid(1), "not_active")]
    assert [(r.memory_id, r.reason) for r in out.removed] == [(mid(2), "deleted in Loom")]


@pytest.mark.parametrize(("label_set", "added"), [(1, True), (2, False)])
async def test_named_id_of_a_derived_shadow_row(
    world: World, monkeypatch: pytest.MonkeyPatch, label_set: int, added: bool
) -> None:
    """The locate returns the rows of a namespace's readable derived shadow too. Fails
    when a named full id is ordered by such a row's own namespace, which the plan does not
    name (the lookup raises), or when the plan, whose reads run under the `none` ceiling,
    serves a head whose label set carries items."""
    _label_scope(monkeypatch, shadows={SHADOW: (1, 2)}, per_item={SHADOW: frozenset({2})})
    world.memory(1, ns=SHADOW, label_set_id=label_set)
    out = await plan(memory_ids=[mid(1)])
    assert added_ids(out) == ([mid(1)] if added else [])
    assert [r.reason for r in out.refused] == ([] if added else ["not_found"])


async def test_rule_of_a_derived_shadow_row_is_own_as_its_target_is(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A derived shadow has no directory row: its target is the namespace a caller owns.
    Fails when the plan asks whether the shadow is the caller's own, which is never so,
    and the client drops its warning that a private namespace's rule is published."""
    _label_scope(monkeypatch, shadows={SHADOW: (1,)})
    world.memory(1, ns=SHADOW, label_set_id=1)
    out = await plan()
    assert [(a.memory_id, a.own_namespace) for a in out.added] == [(mid(1), True)]


async def test_declined_rule_of_a_derived_shadow_row_is_not_proposed_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review's decline of a derived shadow's row is stored under the shadow's name.
    Fails when the plan keeps only the refs stored under the names it was given."""
    _label_scope(monkeypatch, shadows={SHADOW: (1,)})
    world.memory(1, ns=SHADOW, label_set_id=1)
    world.ref(1, ns=SHADOW, state="declined")
    out = await plan(memory_ids=[mid(1)])
    assert ([r.reason for r in out.refused], out.added) == (["declined"], [])


@pytest.mark.parametrize("readable_sets", [{}, {SHADOW: (1,)}])
async def test_cited_line_of_a_derived_shadow_row_the_request_may_not_read_stays(
    world: World, monkeypatch: pytest.MonkeyPatch, readable_sets: dict[str, tuple[int, ...]]
) -> None:
    """A ref stored under a shadow's name is the plan's only while the request reads the
    shadow, and its memory only under a label set the request reads. Fails when the plan
    reads the head it may not read as a deleted memory, and removes the line."""
    _label_scope(monkeypatch, shadows=readable_sets)
    world.memory(1, ns=SHADOW, label_set_id=2, located=False)
    world.ref(1, ns=SHADOW)
    out = await plan({"AGENTS.md": f"# App\n{line(1, RULE)}\n"})
    assert (out.removed, out.updated, out.edits, out.new_text) == ([], [], [], None)


# ---- eligibility


async def test_kept_hedged_idea_exports_without_hedge(world: World) -> None:
    stored = "Use uv for installs — floated by the assistant; the user said maybe later"
    world.memory(1, stored)
    out = await plan()
    assert out.added[0].text == "Use uv for installs"
    assert out.added[0].marker == mark(1, stored)
    assert "floated by" not in (out.new_text or "")
    world.ref(1, stored)
    cited = f"- Use uv for installs <!-- {mark(1, stored)} -->\n"
    out = await plan({"AGENTS.md": cited})
    assert (out.updated, out.edits, out.reason) == ([], [], "all_stated")


async def test_pinned_idea_reads_decided(world: World) -> None:
    idea = (TAG, "source:claude-code", "decision:proposed", "source_role:user")
    world.memory(1, tags=idea, pinned=True)
    world.memory(2, "Keep migrations additive.", tags=idea)
    out = await plan(memory_ids=[mid(1), mid(2)])
    assert added_ids(out) == [mid(1)]
    assert [r.reason for r in out.refused] == ["undecided"]


async def test_sensitive_refused_and_detector_runs_on_line(world: World) -> None:
    world.memory(1, sensitivity="high")
    world.memory(2, "Email ops at jane.doe@example.com")
    out = await plan(memory_ids=[mid(1), mid(2)])
    assert [r.reason for r in out.refused] == ["sensitive", "sensitive"]


async def test_another_user_refused(world: World) -> None:
    world.memory(1, user_id="bob")
    world.memory(2, "Keep migrations additive.", user_id="u")
    out = await plan(memory_ids=[mid(1), mid(2)], user_id="u")
    assert [r.reason for r in out.refused] == ["another_user"]
    assert added_ids(out) == [mid(2)]


async def test_expired_refused(world: World) -> None:
    world.memory(1, valid_to=datetime(2026, 1, 1, tzinfo=UTC))
    out = await plan(memory_ids=[mid(1)])
    assert [r.reason for r in out.refused] == ["expired"]


async def test_rule_text_refusals(world: World) -> None:
    world.memory(1, "one\ntwo")
    world.memory(2, "x" * 401)
    world.memory(3, {"a": 1})
    out = await plan(memory_ids=[mid(1), mid(2), mid(3)])
    assert [r.reason for r in out.refused] == ["multi_line", "too_long", "not_text"]


async def test_declined_at_current_hash_refused(world: World) -> None:
    world.memory(1)
    world.ref(1, state="declined")
    out = await plan(memory_ids=[mid(1)])
    assert [r.reason for r in out.refused] == ["declined"]
    assert out.scanned.declined == 1


async def test_declined_at_old_hash_allowed(world: World) -> None:
    world.memory(1)
    world.ref(1, "An older wording.", state="declined")
    out = await plan()
    assert added_ids(out) == [mid(1)]


# ---- ranking and limits


async def test_rank_order(world: World) -> None:
    world.memory(1, "Rule one is here.", reinforcement=9)
    world.memory(2, "Rule two is here.", reinforcement=1, updated_days_ago=1)
    world.memory(3, "Rule three is here.", reinforcement=1, updated_days_ago=5)
    world.memory(4, "Rule four is here.")
    world.folded = {"rules/k4": (10, mid(4))}
    out = await plan()
    assert added_ids(out) == [mid(4), mid(1), mid(2), mid(3)]


async def test_days_served_label_a_rule_and_rank_none(world: World) -> None:
    world.memory(1, "Rule one is here.", updated_days_ago=5)
    world.memory(2, "Rule two is here.", updated_days_ago=1)
    world.served = {mid(1): 14}
    out = await plan(limit=2)
    assert [(e.memory_id, e.served_days) for e in out.added] == [(mid(2), 0), (mid(1), 14)]


async def test_a_pinned_rule_ranks_by_its_writes_count(world: World) -> None:
    """Its folded score moves it neither up nor down, and is not read."""
    world.memory(1, "Rule one is here.", pinned=True, reinforcement=3)
    world.memory(2, "Rule two is here.", reinforcement=1)
    world.memory(3, "Rule three is here.", reinforcement=1)
    world.folded = {f"rules/k{i}": (score, mid(i)) for i, score in ((1, 50), (2, 4), (3, 2))}
    out = await plan()
    assert added_ids(out) == [mid(2), mid(1), mid(3)]
    assert world.folded_reads == [["rules/k2", "rules/k3"]]


async def test_a_folded_score_ranks_only_the_memory_it_was_folded_for(world: World) -> None:
    """A key written in two sessions is two memories and one folded row, and a row of an
    older release names none."""
    world.memory(1, "Rule one is here.", key="rules/k", session_id="s1", updated_days_ago=5)
    world.memory(2, "Rule two is here.", key="rules/k", session_id="s2", updated_days_ago=1)
    world.memory(3, "Rule three is here.", updated_days_ago=3)
    world.memory(4, "Rule four is here.", updated_days_ago=4)
    world.folded = {"rules/k": (50, mid(1)), "rules/k4": (60, ZERO_UUID)}
    out = await plan()
    assert added_ids(out) == [mid(1), mid(2), mid(3), mid(4)]


async def test_pre_rank_bounds_the_folded_scores_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(instructions_plan, "PRE_RANK", 2)
    for i in range(1, 6):
        world.memory(i, f"Rule number {i} holds.", reinforcement=i)
    await plan()
    assert world.folded_reads == [["rules/k5", "rules/k4"]]


async def test_limit_default_and_cap(world: World) -> None:
    for i in range(1, 8):
        world.memory(i, f"Rule number {i} holds.")
    out = await plan()
    assert (len(out.added), out.scanned.more_ready) == (5, 2)
    with pytest.raises(pydantic.ValidationError):
        await plan(limit=21)


async def test_named_added_past_limit(world: World) -> None:
    """Every named memory is added whatever `limit`, more of them than the selection's
    lookahead included; `limit` bounds the automatic ones."""
    for i in range(1, 15):
        world.memory(i, f"Rule number {i} holds.")
    named = [mid(i) for i in range(1, 13)]
    out = await plan(memory_ids=named, limit=1)
    assert (added_ids(out), out.refused, out.scanned.more_ready) == (named, [], 2)


async def test_more_ready_and_looked_at(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instructions_plan, "HEAD_POOL", 4)
    for i in range(1, 7):
        world.memory(i, f"Rule number {i} holds.")
    out = await plan(limit=2)
    s = out.scanned
    assert (len(out.added), s.more_ready, s.looked_at, s.truncated) == (2, 2, 4, True)


async def test_two_memories_one_rule(world: World) -> None:
    world.memory(1)
    world.memory(2, "run make check before a push")
    out = await plan()
    assert added_ids(out) == [mid(1)]


# ---- already stated


async def test_restatement_marks_in_place(world: World) -> None:
    world.memory(1)
    out = await plan({"AGENTS.md": f"# App\n\n- {RULE}\n"})
    assert out.added == []
    entry = out.already_stated[0]
    assert (entry.path, entry.line, entry.applied) == ("AGENTS.md", 3, True)
    assert out.new_text == f"# App\n\n- {RULE} <!-- {mark(1, RULE)} -->\n"
    assert [(e.op, e.line, e.marker) for e in out.edits] == [("mark", 3, mark(1, RULE))]
    assert (out.reason, out.scanned.already_stated) == ("all_stated", 1)
    assert world.outcomes == ["changed"]


async def test_restatement_only_in_startup_files(world: World) -> None:
    world.memory(1)
    out = await plan({"AGENTS.md": "# App\n", "GEMINI.md": f"- {RULE}\n"})
    assert added_ids(out) == [mid(1)]
    assert out.added[0].also_in == "GEMINI.md:1"


async def test_comment_block_states_nothing(world: World) -> None:
    """Claude Code strips a comment block: a line inside one that says the rule is neither
    marked nor stated, so the rule is added."""
    world.memory(1)
    text = f"# App\n\n<!--\n- {RULE}\n- Run the e2e suite before a push\n-->\n"
    out = await plan({"AGENTS.md": text})
    assert (out.already_stated, out.scanned.already_stated) == ([], 0)
    assert added_ids(out) == [mid(1)]
    assert [e.op for e in out.edits] == ["insert"]
    assert (out.new_text or "").startswith(text)


async def test_rule_line_cap_reads_startup_files_first(world: World) -> None:
    """A standalone CLAUDE.md is compared before the AGENTS.md it does not load, however
    many lines that AGENTS.md holds."""
    world.memory(1)
    agents = "".join(f"- Rule number {i} holds.\n" for i in range(401))
    out = await plan({"AGENTS.md": agents, "CLAUDE.md": f"# App\n- {RULE}\n"})
    assert out.target_path == "CLAUDE.md"
    assert [(e.path, e.line, e.applied) for e in out.already_stated] == [("CLAUDE.md", 2, True)]
    assert out.added == []


async def test_redacted_line_not_marked(world: World) -> None:
    text = "Ping [redacted:email] before a deploy."
    world.memory(1, text)
    out = await plan({"AGENTS.md": f"- {text}\n"})
    entry = out.already_stated[0]
    assert (entry.line, entry.applied, out.edits, out.added) == (1, False, [], [])


async def test_marker_in_rules_dir_not_added_again(world: World) -> None:
    world.memory(1)
    world.ref(1, path=".claude/rules/x.md", loaded_by=("claude-code",))
    out = await plan({"AGENTS.md": "# App\n"})
    entry = out.already_stated[0]
    assert (out.added, entry.path, entry.line, entry.applied) == (
        [],
        ".claude/rules/x.md",
        0,
        False,
    )


async def test_marker_in_nested_agents_md_not_added_again(world: World) -> None:
    world.memory(1)
    world.ref(1, path="pkg/AGENTS.md", loaded_by=("claude-code",))
    out = await plan({"AGENTS.md": "# App\n"})
    entry = out.already_stated[0]
    assert (out.added, entry.path, entry.line, entry.applied) == ([], "pkg/AGENTS.md", 0, False)
    world.ref(1, "An older wording.", path="pkg/AGENTS.md", loaded_by=("claude-code",))
    out = await plan({"AGENTS.md": "# App\n"})
    assert [(u.path, u.line, u.applied) for u in out.updated] == [("pkg/AGENTS.md", 0, False)]
    assert out.edits == []
    out = await plan({"AGENTS.md": "# App\n"}, client="codex")
    assert added_ids(out) == [mid(1)]


# ---- close matches


async def test_close_listed_not_added_and_only_close_reason(world: World) -> None:
    world.fake_embedder = False
    world.memory(1, "Never push without running the checks.")
    world.same = {"Never push without running the checks.", RULE}
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    close = out.close[0]
    assert (close.line, close.line_text, close.applied) == (1, f"- {RULE}", False)
    assert (out.added, out.reason, out.unavailable) == ([], "only_close", [])


@pytest.mark.parametrize(
    ("close_cut", "listed_close"),
    [
        (0.6, True),  # the calibration's cut, derived from rule lines
        (0.0, False),  # a calibration published before the cut: the conflict gate
        (None, False),  # calibration off: the conflict gate
    ],
)
async def test_close_cut_comes_from_the_calibration_before_the_conflict_gate(
    world: World, monkeypatch: pytest.MonkeyPatch, close_cut: float | None, listed_close: bool
) -> None:
    async def conflict_gate(org: str, ns: str, memory_type: str | None = None) -> float:
        return 0.82

    monkeypatch.setattr(instructions_plan, "_resolve_threshold", conflict_gate)
    if close_cut is not None:
        world.calibration = replace(
            derive_thresholds([0.8], [0.5], [0.1], embedder_model="m"),
            instruction_close_threshold=close_cut,
        )
    world.fake_embedder = False
    reworded = "Checks have to pass before anything is pushed."
    world.memory(1, reworded)
    world.same = {RULE}
    world.near = {reworded: 0.65}
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    assert [c.memory_id for c in out.close] == ([mid(1)] if listed_close else [])
    assert added_ids(out) == ([] if listed_close else [mid(1)])


@pytest.mark.parametrize("set_by", ["calibration", "conflict gate"])
async def test_close_cut_of_a_derived_shadow_row_is_its_targets(
    world: World, monkeypatch: pytest.MonkeyPatch, set_by: str
) -> None:
    """A derived shadow has no calibration, type or namespace row: its target holds the
    cut for the rules read from it, in its calibration or else its conflict gate. Fails
    when the plan resolves the cut by the shadow's name, which reads the cluster's
    calibration and the default conflict gate whatever the target sets: the reworded
    rule is added, where the target's cut lists it as close."""
    close_at = replace(
        derive_thresholds([0.8], [0.5], [0.1], embedder_model="m"),
        instruction_close_threshold=0.6,
    )

    async def calibration(org: str, ns: str) -> CalibrationResult | None:
        return close_at if (set_by, ns) == ("calibration", "P") else None

    async def conflict_gate(org: str, ns: str, memory_type: str | None = None) -> float:
        return 0.6 if (set_by, ns) == ("conflict gate", "P") else 0.9

    monkeypatch.setattr(instructions_plan, "resolve_calibration", calibration)
    monkeypatch.setattr(instructions_plan, "_resolve_threshold", conflict_gate)
    _label_scope(monkeypatch, shadows={SHADOW: (1,)})
    world.fake_embedder = False
    reworded = "Checks have to pass before anything is pushed."
    world.memory(1, reworded, ns=SHADOW, label_set_id=1)
    world.same = {RULE}
    world.near = {reworded: 0.65}
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    assert ([c.memory_id for c in out.close], out.added) == ([mid(1)], [])


async def test_embedder_down_line(world: World) -> None:
    world.fake_embedder = False
    world.embed_error = TimeoutError()
    world.memory(1, "Keep migrations additive.")
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    assert added_ids(out) == [mid(1)]
    assert out.unavailable == [
        "unavailable: close-match check — embedder unreachable; run the plan again later to "
        "catch reworded rules"
    ]


async def test_fake_embedder_skips_close_tier(world: World) -> None:
    world.memory(1, "Keep migrations additive.")
    out = await plan({"AGENTS.md": f"- {RULE}\n"})
    assert added_ids(out) == [mid(1)]
    assert out.unavailable == [
        "unavailable: close-match check — the server has no embedder that embeds by meaning; "
        "the Loom operator fixes the embedder problem `loom doctor` names, to catch reworded "
        "rules"
    ]
    assert world.embedded == []


async def test_no_startup_lines_skip_close_tier_silently(world: World) -> None:
    world.memory(1)
    out = await plan({"AGENTS.md": "# App\n"})
    assert (out.unavailable, world.embedded) == ([], [])


async def test_rule_line_cap_partial(world: World) -> None:
    world.memory(1, "Keep migrations additive.")
    text = "".join(f"- Rule number {i} holds.\n" for i in range(401))
    out = await plan({"AGENTS.md": text})
    assert out.unavailable[0] == (
        "partial: close-match check — over 400 rule lines; only the first 400 were compared, "
        "so check the added rules against the rest of the file by hand"
    )


# ---- lines Loom wrote earlier


async def test_revised_memory_replaces_line(world: World) -> None:
    world.memory(1)
    world.ref(1)
    world.revise(1, value="Run make check and make lint before a push.")
    out = await plan({"AGENTS.md": f"# App\n{line(1, RULE)}\n"})
    new_line = line(1, "Run make check and make lint before a push.")
    assert out.new_text == f"# App\n{new_line}\n"
    entry = out.updated[0]
    assert (entry.line, entry.line_text, entry.reason) == (
        2,
        line(1, RULE),
        "that memory changed since it was added",
    )
    assert out.scanned.marked == 0


async def test_declined_rewrite_not_proposed(world: World) -> None:
    world.memory(1)
    revised = "Run make check and make lint before a push."
    world.revise(1, value=revised)
    world.ref(1, declined_sha8=sha(revised)[:8])
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"})
    assert (out.updated, out.edits) == ([], [])


@pytest.mark.parametrize("status", ["proposed", "conflicted"])
async def test_unreviewed_version_not_written(world: World, status: str) -> None:
    world.memory(1)
    world.revise(1, value="Run make check and make lint before a push.", status=status)
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"})
    assert (out.updated, out.removed, out.edits) == ([], [], [])


async def test_reworded_line_untouched(world: World) -> None:
    world.memory(1)
    world.ref(1)
    out = await plan({"AGENTS.md": f"- Run the checks first <!-- {mark(1, RULE)} -->\n"})
    assert (out.edits, out.reason) == ([], "all_stated")


async def test_redacted_line_not_replaced(world: World) -> None:
    world.memory(1)
    world.revise(1, value="Run make check and make lint before a push.")
    out = await plan({"AGENTS.md": f"- Ping [redacted:email] first <!-- {mark(1, RULE)} -->\n"})
    assert (out.updated, out.edits) == ([], [])


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"tombstoned_at": datetime(2026, 12, 9), "status": "tombstoned"}, "deleted in Loom"),
        ({"memory_id": mid(99)}, "deleted in Loom"),
        ({"status": "rejected"}, "rejected in Loom"),
        ({"status": "superseded"}, "replaced by a newer memory"),
        ({"invalid_at": datetime(2026, 1, 1)}, "expired in Loom"),
        ({"sensitivity": "medium"}, "holds contact or secret details"),
        ({"value": "Email jane.doe@example.com"}, "holds contact or secret details"),
        ({"memory_type": "procedural"}, "is a procedure now; save it as a skill"),
        ({"tags": list(ASSISTANT)}, "no longer a rule a person stated"),
        ({"tags": [*USER, "decision:proposed"]}, "no longer a decided rule"),
        ({"value": "one\ntwo"}, "no longer one line of text"),
    ],
)
async def test_removal_reasons(world: World, changes: dict[str, Any], reason: str) -> None:
    world.memory(1)
    world.ref(1)
    world.revise(1, **changes)
    out = await plan({"AGENTS.md": f"# App\n{line(1, RULE)}\n"})
    entry = out.removed[0]
    assert (entry.reason, entry.line, entry.text, entry.applied) == (reason, 2, line(1, RULE), True)
    assert out.new_text == "# App\n"
    assert [(e.op, e.line) for e in out.edits] == [("remove", 2)]


async def test_replaced_line_does_not_state_its_replacement(world: World) -> None:
    """The line of a memory marked a duplicate goes, and the memory in the same words is
    added: the line that goes states nothing."""
    world.memory(1)
    world.ref(1)
    world.revise(1, status="duplicate")
    world.memory(2)
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"})
    assert [r.reason for r in out.removed] == ["replaced by a newer memory"]
    assert (added_ids(out), out.already_stated) == ([mid(2)], [])
    assert [(e.op, e.line) for e in out.edits] == [("insert", 2), ("remove", 1)]


async def test_replaced_line_is_not_close_to_its_replacement(world: World) -> None:
    world.fake_embedder = False
    newer = "Run make check and make lint before a push."
    world.memory(1)
    world.ref(1)
    world.revise(1, status="superseded")
    world.memory(2, newer)
    world.same = {RULE, newer}
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"})
    assert (added_ids(out), out.close, world.embedded) == ([mid(2)], [], [])


async def test_cited_line_known_only_to_refs(world: World) -> None:
    world.memory(1, located=False)
    world.ref(1)
    world.revise(1, status="rejected")
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"})
    assert [r.reason for r in out.removed] == ["rejected in Loom"]


async def test_cited_line_stays_when_the_label_scope_leaves_out_its_head(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A line cites a memory a ref knows and the locate left out. Fails when the plan
    serves the head it read by key without judging it by the request's label scope (the
    line is rewritten), or reads a head it left out as a deleted memory (the line is
    removed). The line stays as a foreign marker's does."""
    revised = "Run make check and make lint before a push."
    world.memory(1, located=False)
    world.ref(1)
    world.revise(1, value=revised, reach_removed=[ENTRY])
    text = f"# App\n{line(1, RULE)}\n"
    _label_scope(monkeypatch, unheld={"P": (ENTRY,)})
    out = await plan({"AGENTS.md": text})
    assert (out.updated, out.removed, out.edits, out.new_text) == ([], [], [], None)
    assert (out.diff, out.reason) == ("", "no_repo_tagged_memories")
    assert revised not in out.model_dump_json()
    assert (world.ood_reads, world.served_reads) == ([], [])
    # The same head under a scope that holds the entry: the line follows the memory.
    _label_scope(monkeypatch)
    out = await plan({"AGENTS.md": text})
    assert out.new_text == f"# App\n{line(1, revised)}\n"
    assert [u.text for u in out.updated] == [revised]


async def test_kept_line_not_removed(world: World) -> None:
    world.memory(1)
    world.ref(1, state="kept")
    world.revise(1, status="rejected")
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"})
    assert (out.removed, out.edits) == ([], [])


async def test_other_users_cited_line_untouched(world: World) -> None:
    world.memory(1, user_id="bob")
    world.ref(1)
    world.revise(1, status="rejected")
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"}, user_id="u")
    assert (out.removed, out.edits) == ([], [])


async def test_other_users_cited_line_untouched_ci_token(world: World) -> None:
    """A namespace token (user_id "-") reads bob's memory, yet the line stays his."""
    world.memory(1, user_id="bob")
    world.ref(1)
    world.revise(1, status="rejected")
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"})
    assert (out.removed, out.updated, out.edits) == ([], [], [])


async def test_foreign_marker_untouched(world: World) -> None:
    out = await plan({"AGENTS.md": f"{line(7, RULE)}\n"})
    assert (out.removed, out.edits, out.reason) == ([], [], "no_repo_tagged_memories")


async def test_other_file_marked_not_applied(world: World) -> None:
    world.memory(1)
    world.ref(1)
    world.revise(1, status="rejected")
    files = {"CLAUDE.md": "@AGENTS.md\n", "AGENTS.md": f"{line(1, RULE)}\n"}
    out = await plan(files, target_path="CLAUDE.md")
    entry = out.removed[0]
    assert (entry.path, entry.applied, out.edits) == ("AGENTS.md", False, [])


async def test_a_generated_block_is_read_and_never_edited(world: World) -> None:
    """A copy `loom instructions sync` wrote below the learned section states its rules, but
    the plan edits none of its lines and adds above its header, so the copy's check finds
    no hand edit and no lesson line below it."""
    world.memory(1)  # stated in the copy
    world.memory(2, "Use 2 spaces.")  # its line in the copy carries an older version
    world.memory(3, "Keep the changelog current.")  # added
    world.memory(4, "Ship small changes.")  # marked in the learned section
    body = f"# Repository rules\n\n- {RULE}\n{line(2, 'Use 4 spaces.')}"
    learned = line(4, "Ship small changes.")
    text = (
        f"# Mine\n\n<!-- loom:learned -->\n## Rules learned in Loom sessions\n\n{learned}\n\n"
        f"{sync.block_text('AGENTS.md', body)}\n"
    )
    out = await plan({"CLAUDE.md": text})
    assert out.target_path == "CLAUDE.md"
    added = line(3, "Keep the changelog current.")
    assert [(e.op, e.line, e.lines) for e in out.edits] == [("insert", 7, [added])]
    assert out.new_text == text.replace(f"{learned}\n", f"{learned}\n{added}\n")
    assert [(a.memory_id, a.line, a.applied) for a in out.already_stated] == [(mid(1), 12, False)]
    assert [(u.memory_id, u.line, u.applied) for u in out.updated] == [(mid(2), 13, False)]
    assert _copy_drift(out.new_text, body) == []


async def test_a_new_learned_section_goes_above_a_generated_block_with_text_below(
    world: World,
) -> None:
    """With text of the file's own below the copy, a new section still goes above it, so
    the copy's check finds no lesson line below it."""
    world.memory(3, "Keep the changelog current.")
    body = f"# Repository rules\n\n- {RULE}"
    copy = sync.block_text("AGENTS.md", body)
    text = f"# Mine\n\n{copy}\n\n## Local notes\n\nMine.\n"
    out = await plan({"CLAUDE.md": text})
    added = line(3, "Keep the changelog current.")
    learned = f"<!-- loom:learned -->\n## Rules learned in Loom sessions\n\n{added}\n\n"
    assert out.new_text == text.replace(copy, f"{learned}{copy}")
    assert _copy_drift(out.new_text, body) == []


def _copy_drift(text: str, body: str) -> list[sync.Drift]:
    """The drift `loom instructions sync --check` reports on CLAUDE.md copying `body`."""
    return sync.target_drift(
        "claude-code",
        text,
        sync.parse_sync(text),
        source="AGENTS.md",
        body=body,
        skip_reason="",
        clients=("claude-code",),
    )


# ---- size notes and the Codex cut


async def test_notes_200_lines_32_kib(world: World) -> None:
    world.memory(1)
    text = "".join(f"Plain prose line {i} {'x' * 150}\n" for i in range(250))
    out = await plan({"AGENTS.md": text})
    assert out.notes == ["over_200_lines", "over_32_kib"]
    assert (
        out.lines_after == 255
    )  # a blank line, the section marker and heading, a blank line, the rule


async def test_codex_additions_cut_at_32_kib_and_no_room(world: World) -> None:
    world.memory(1)
    world.memory(2, "Keep migrations additive.")
    text = "x" * (32_768 - 10) + "\n"
    out = await plan({"AGENTS.md": text}, client="codex", memory_ids=[mid(2)])
    assert out.added == []
    assert [r.reason for r in out.refused] == ["past_32_kib"]
    assert (out.notes, out.reason) == (["cut_at_32_kib"], "no_room")


async def test_codex_takes_what_fits(world: World) -> None:
    world.memory(1, "Rule one is here.", reinforcement=2)
    world.memory(2, "Rule two is here.", reinforcement=1)
    base = "x\n"
    one = await plan({"AGENTS.md": base}, limit=1)
    grow = len((one.new_text or "").encode()) - len(base)
    text = "x" * (32_768 - grow - 1) + "\n"
    out = await plan({"AGENTS.md": text}, client="codex")
    assert added_ids(out) == [mid(1)]
    assert len((out.new_text or "").encode()) == 32_768
    assert (out.notes, out.reason) == (["cut_at_32_kib"], "")


# ---- count_only, logging, validation


async def test_count_only_skips_embed(world: World) -> None:
    world.fake_embedder = False
    world.memory(1)
    world.memory(2, "Keep migrations additive.")
    out = await plan({"AGENTS.md": "- Something else entirely here.\n"}, count_only=True)
    assert (out.scanned.addable, out.added, out.edits, out.new_text) == (2, [], [], None)
    assert (world.embedded, world.served_reads, world.folded_reads) == ([], [], [])
    assert out.reason == ""
    assert world.outcomes == ["counted"]


async def test_file_text_not_logged(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.fake_embedder = False
    world.embed_error = RuntimeError("down")
    world.memory(1, "Keep migrations additive.")
    caplog.set_level(logging.DEBUG)
    await plan({"AGENTS.md": "- Deploy with the SENTINELWORD script.\n"})
    assert "SENTINELWORD" not in caplog.text


@pytest.mark.parametrize(
    "kw",
    [
        {"files": {"README.md": "x"}},
        {"files": {"AGENTS.md": "é" * 140_000}},
        {"files": {}, "target_path": "docs/notes.md"},
        {"files": {}, "memory_ids": ["12345"]},
        {"files": {}, "repo": "not a repository"},
    ],
)
async def test_path_validation_422(world: World, kw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await plan(kw.pop("files"), **kw)


async def test_duplicate_path_422(world: World) -> None:
    body = {
        "org": ORG,
        "repo": TAG,
        "namespaces": ["P"],
        "files": [{"path": "AGENTS.md", "text": ""}, {"path": "AGENTS.md", "text": "x"}],
    }
    with pytest.raises(ValidationError):
        await instructions_plan.handle_instructions_plan(InstructionsPlanInput(**body))


async def test_crlf_file_rewritten_and_marked(world: World) -> None:
    """A CRLF file without a final line end: the rewritten and marked lines keep their own
    ends (tests/unit/test_instruction_lines.py runs `git apply` on such diffs)."""
    world.memory(1)
    world.memory(2, "Keep migrations additive.")
    world.ref(2, "An older wording.")
    old = f"# App\r\n\r\n{line(2, 'An older wording.')}\r\n- {RULE}"
    out = await plan({"AGENTS.md": old})
    assert out.new_text == (
        f"# App\r\n\r\n{line(2, 'Keep migrations additive.')}\r\n- {RULE} <!-- {mark(1, RULE)} -->"
    )
    assert [e.op for e in out.edits] == ["mark", "replace"]
    assert out.diff.startswith("diff --git a/AGENTS.md b/AGENTS.md\n")


# ---- out of date

OUT_OF_DATE = "out of date: PR #812 merged 2026-12-09"
OUT_OF_DATE_UNREAD = "out-of-date check unavailable; run the plan again"


def flag() -> EventFlag:
    """PR #812 merged on 9 December, after the memory's text was written."""
    return EventFlag(
        ref="#812",
        kind="pr",
        state="merged",
        at=datetime(2026, 12, 9, 10, 0, tzinfo=UTC),
        title="Auth refactor",
        cue="in_progress",
    )


async def test_out_of_date_refused(world: World) -> None:
    world.memory(1)
    world.memory(2, "Keep migrations additive.")
    world.flags = {mid(1): flag(), mid(2): flag()}
    out = await plan({"AGENTS.md": "# App\n"}, memory_ids=[mid(1)])
    assert [(r.memory_id, r.reason, r.detail) for r in out.refused] == [
        (mid(1), "out_of_date", OUT_OF_DATE)
    ]
    assert (out.added, out.edits, out.reason) == ([], [], "none_eligible")
    assert (out.scanned.repo_tagged, out.scanned.other, out.scanned.eligible) == (2, 2, 0)
    assert "out_of_date_unread" not in out.notes


async def test_out_of_date_line_removed_with_label(world: World) -> None:
    world.memory(1)
    world.ref(1)
    world.flags = {mid(1): flag()}
    out = await plan({"AGENTS.md": f"# App\n{line(1, RULE)}\n"})
    entry = out.removed[0]
    assert (entry.reason, entry.line, entry.text, entry.applied) == (
        OUT_OF_DATE,
        2,
        line(1, RULE),
        True,
    )
    assert out.new_text == "# App\n"
    assert (out.added, out.already_stated, out.scanned.marked) == ([], [], 0)


async def test_out_of_date_kept_line_stays(world: World) -> None:
    world.memory(1)
    world.ref(1, state="kept")
    world.flags = {mid(1): flag()}
    out = await plan({"AGENTS.md": f"{line(1, RULE)}\n"})
    assert (out.removed, out.edits) == ([], [])


async def test_out_of_date_one_call_per_namespace(world: World) -> None:
    """One read per namespace, with its candidates' and cited lines' keys together.
    `where` keeps only the plan's memories: another identity's memory under the same key
    is never taken for one of them."""
    world.readable = {"P", "T"}
    world.memory(1)
    world.memory(2, "Keep migrations additive.", located=False)
    world.ref(2, "Keep migrations additive.")
    world.memory(3, "Use pnpm.", ns="T")
    world.memory(9, key="rules/k1", user_id="bob", located=False)
    world.flags = {mid(9): flag()}
    out = await plan(
        {"AGENTS.md": f"{line(2, 'Keep migrations additive.')}\n"}, namespaces=["P", "T"]
    )
    reads = [(ns, keys, limit) for ns, keys, limit, _ in world.ood_reads]
    assert reads == [("P", ("rules/k1", "rules/k2"), 3), ("T", ("rules/k3",), 2)]
    where = world.ood_reads[0][3]
    assert [where(marked_head(mid=m)) for m in (mid(1), mid(2), mid(9))] == [True, True, False]
    assert (sorted(added_ids(out)), out.refused, out.removed) == ([mid(1), mid(3)], [], [])


@pytest.mark.parametrize(
    ("failure", "cause"),
    [
        (
            RegistryUnread("the registry is not read yet"),
            "the server has not read its repository list since it started",
        ),
        (
            DatabaseError("Code: 241. DB::Exception: Memory limit exceeded"),
            "the check could not be read",
        ),
        ("full", "too many event references to check"),
    ],
)
async def test_out_of_date_read_failure_adds_nothing(
    world: World, failure: Exception | str, cause: str
) -> None:
    """A namespace whose out-of-date read failed adds, marks and rewrites nothing and
    removes nothing as out of date; its other removals and the other namespace go on."""
    world.readable = {"P", "T"}
    world.ood_failure = {"P": failure}
    world.memory(1)  # a candidate the plan would add
    world.memory(2, "Keep migrations additive.")  # a candidate a file line states
    world.memory(3, "Use pnpm.", located=False)  # a cited line whose memory changed
    world.ref(3, "Use npm.")
    world.memory(4, "Ship on Fridays.", located=False)  # a cited line, flagged out of date
    world.ref(4, "Ship on Fridays.")
    world.memory(5, "An old rule.", located=False)  # a cited line whose memory was deleted
    world.ref(5, "An old rule.")
    world.revise(5, tombstoned_at=datetime(2026, 12, 9), status="tombstoned")
    world.memory(6, "Use the Makefile.")  # named
    world.memory(7, "Write the test first.", ns="T")
    world.flags = {mid(4): flag()}
    files = {
        "AGENTS.md": "\n".join(
            [
                "# App",
                "- Keep migrations additive.",
                f"- Use npm. <!-- {mark(3, 'Use npm.')} -->",
                line(4, "Ship on Fridays."),
                line(5, "An old rule."),
                "",
            ]
        )
    }

    out = await plan(files, namespaces=["P", "T"], memory_ids=[mid(6)])

    assert added_ids(out) == [mid(7)]
    assert [(r.memory_id, r.reason, r.detail) for r in out.refused] == [
        (mid(6), "out_of_date", OUT_OF_DATE_UNREAD)
    ]
    assert [r.reason for r in out.removed] == ["deleted in Loom"]
    assert (out.updated, out.already_stated) == ([], [])
    assert sorted(e.op for e in out.edits) == ["insert", "remove"]
    gap = (
        f"unavailable: out-of-date check — {cause}; run the plan again in a minute "
        "(rules from P were left out)"
    )
    assert [u for u in out.unavailable if "out-of-date" in u] == [gap]
    assert out.notes == ["out_of_date_unread"]
    assert (out.scanned.other, out.scanned.eligible) == (3, 1)
    assert [ns for ns, *_ in world.ood_reads] == ["P", "T"]
    assert any("out_of_date_unread" in note for note in degradations.current())

    counted = await plan(files, namespaces=["P", "T"], count_only=True)
    assert (counted.scanned.addable, counted.scanned.other) == (1, 3)


@pytest.mark.parametrize(("unread", "added"), [("P", 2), (SHADOW, 1)])
async def test_out_of_date_unread_is_noted_when_any_read_failed(
    world: World, monkeypatch: pytest.MonkeyPatch, unread: str, added: int
) -> None:
    """A namespace's rows and its derived shadow's are checked in two reads. Fails when
    the note counts the names read against the names the plan was given: the read that
    succeeded stands in for the one that failed, and a CI plan writes."""
    _label_scope(monkeypatch, shadows={SHADOW: (1,)})
    world.memory(1)
    world.memory(2, "Keep migrations additive.", ns=SHADOW, label_set_id=1)
    world.ood_failure = {unread: RegistryUnread("the registry is not read yet")}
    out = await plan()
    assert out.notes == ["out_of_date_unread"]
    assert added_ids(out) == [mid(added)]
    assert [u for u in out.unavailable if "out-of-date" in u] == [
        "unavailable: out-of-date check — the server has not read its repository list since "
        f"it started; run the plan again in a minute (rules from {unread} were left out)"
    ]


def _pr_812_merged(
    monkeypatch: pytest.MonkeyPatch, world: World, *, code_readable: bool = True
) -> None:
    """Memory 1, tagged for acme/widgets (indexed into code-widgets), is in progress in
    PR #812, which merged after the memory was written. The real `marked_memories` reads
    it, with only its store reads stubbed; `code_readable` is whether the caller may read
    code-widgets."""
    tags = (WIDGETS_TAG, "source:claude-code", "source_role:user")
    world.tag = WIDGETS_TAG
    world.memory(1, tags=tags)
    head = marked_head(
        RULE, org=ORG, namespace="P", agent="a", memory_key="rules/k1", mid=mid(1), tags=[*tags]
    )
    ref = ref_store.ref_row(
        org=ORG,
        namespace="P",
        memory_id=mid(1),
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="rules/k1",
        code_namespace="code-widgets",
        ref="812",
        cue="in_progress",
        cue_version=1,
        inputs_hash=memory_inputs(head, "code-widgets"),
        written_at=datetime(2026, 12, 1, 9, 0),
    )
    merged = {
        "src": "gh",
        "is_pr": True,
        "state": "closed",
        "state_reason": "",
        "title": "Auth refactor",
        "opened_at": datetime(2026, 11, 20, 9, 0),
        "closed_at": datetime(2026, 12, 9, 10, 0),
        "merged_at": datetime(2026, 12, 9, 10, 0),
    }

    async def cued(org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        return [dict(ref)] if ns == "P" and "rules/k1" in kw["keys"] else []

    async def heads(
        org: str, memories: list[tuple[str, ...]], *, scope: Any
    ) -> list[dict[str, Any]]:
        return [head] if any(m[5] == mid(1) for m in memories) else []

    async def items(org: str, cns: str, numbers: list[int]) -> dict[int, list[dict[str, Any]]]:
        return {812: [merged]} if cns == "code-widgets" and 812 in numbers else {}

    async def reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool:
        return code_readable or ns != "code-widgets"

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    for name in ("_registry_repos", "_registry_namespaces", "_page_namespaces", "_registry_loaded"):
        monkeypatch.setattr(repos, name, getattr(repos, name))  # restored after the test
    entry = replace(repo_entry(WIDGETS, "code-widgets", "acme/widgets"), org=ORG)
    repos.set_registry_repos([entry], frozenset())
    monkeypatch.setattr(ref_store, "cued_in_namespace", cued)
    monkeypatch.setattr(link_store, "heads_by_identity", heads)
    monkeypatch.setattr(memory_links, "item_states", items)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(instructions_plan, "marked_memories", event_ref_reads.marked_memories)


async def test_out_of_date_read_end_to_end(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _pr_812_merged(monkeypatch, world)
    out = await plan({"AGENTS.md": "# App\n"}, repo=WIDGETS_TAG, memory_ids=[mid(1)])
    assert [(r.memory_id, r.reason, r.detail) for r in out.refused] == [
        (mid(1), "out_of_date", OUT_OF_DATE)
    ]
    assert (out.added, out.notes) == ([], [])


async def test_out_of_date_hidden_for_caller_without_code_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller who may not read the repository's code namespace gets no flag: the memory
    is added, and nothing names the PR."""
    _pr_812_merged(monkeypatch, world, code_readable=False)
    out = await plan({"AGENTS.md": "# App\n"}, repo=WIDGETS_TAG, memory_ids=[mid(1)])
    assert (added_ids(out), out.refused, out.notes) == ([mid(1)], [], [])
    assert "#812" not in out.model_dump_json()
