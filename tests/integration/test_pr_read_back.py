"""Read-back end to end against a live ClickHouse, in this process: a repository whose
maintainers turned read-back on queues a merged PR's description, and a pass of the
read-back worker (`server.code.workers.pr_decisions.run_pass`) writes the decision it
states as an undecided decision on the trunk, citing the PR. `memory.for_file` and the
review brief's rationale leave it out until a person decides it, and the listing counts it
for review. The same description queued again is not read again; an edit drops or flags the
decision, also one that cuts the description below the minimum, or leaves it deleted when a
person deleted it; a description that is only the Loom block is skipped unread; read-back
off queues nothing. The model is scripted (`test_pr_decision_extract._Model`).

Skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any

import pytest

from tests.integration._resources import as_person, unique_org
from tests.integration.test_pr_decision_extract import (
    BODY,
    DEAD_BODY,
    WITHOUT,
    _candidate,
    _dead_letters,
    _key,
    _Model,
)

pytestmark = pytest.mark.asyncio

ORG = unique_org("prreadback")
REMOTE = "https://github.com/acme/shop.git"
PATH = "services/upload/retry.py"
EXTRACTOR = "loom-decisions"
# Plain text that states no decision, so an edited description stays over
# `code_pr_decisions_min_chars` and is read, not skipped `too_short`.
NOTES = "\n\n## Notes\n\n" + (
    "The change touches the upload client and its tests only; no setting or schema moves. " * 2
)


class _Counted(_Model):
    """The scripted model, counting every call."""

    def __init__(self, fake: Any) -> None:
        super().__init__(fake)
        self.calls = 0

    async def complete(self, system: str, user: str, **kw: Any) -> Any:
        self.calls += 1
        return await super().complete(system, user, **kw)


@dataclass
class World:
    cfg: Any
    model: _Counted
    reports: list[Any] = field(default_factory=list)

    @property
    def trunk(self) -> str:
        return str(self.cfg.namespace)


@pytest.fixture
async def world(ch_client, monkeypatch) -> Any:
    """`acme/shop` registered at a fresh trunk with read-back turned on an hour ago, the
    fake model chosen on purpose and answered by the script, and each report the worker's
    reads return kept."""
    from server.code.app import pr_decisions_state
    from server.code.app.index import repo_registry
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.code.domain.pr_decisions import PrDecisionsState
    from server.code.workers import pr_decisions as worker
    from server.core.ch import get_client
    from server.core.datetimes import naive_utc_now
    from server.llm import client as llm_client
    from server.settings import Settings, settings

    await get_client().connect()
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-shop-{os.urandom(3).hex()}",
        repo="acme/shop",
        git_dir="",
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    for name, value in (
        ("code_self_service_enabled", True),
        ("code_intel_enabled", True),
        ("code_pr_history_enabled", True),
        ("auth_required", False),
        ("llm_provider", "fake"),
    ):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(worker, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    model = _Counted(llm_client.get_llm_client())
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: model)
    w = World(cfg, model)
    real = worker.extract_pr

    async def kept(*args: Any, **kw: Any) -> Any:
        report = await real(*args, **kw)
        w.reports.append(report)
        return report

    monkeypatch.setattr(worker, "extract_pr", kept)
    since = naive_utc_now().replace(microsecond=0) - timedelta(hours=1)
    await pr_decisions_state.write_state(
        ORG, cfg.namespace, PrDecisionsState(read_back=True, read_back_since=since, set_at=since)
    )
    yield w
    set_registry_repos([], frozenset())


def _pr(number: int = 41, body: str = BODY, **over: Any) -> Any:
    from server.clients.github import MergedPR
    from server.core.datetimes import naive_utc_now

    at = naive_utc_now().replace(microsecond=0)
    pr = MergedPR(
        number=number,
        title="Retry with backoff",
        author="ana",
        labels=[],
        merge_commit_sha="f" * 40,
        merged_at=at,
        updated_at=at,
        files=[PATH],
        body=body,
        author_association="MEMBER",
    )
    return replace(pr, **over)


async def _queue_and_read(w: World, *prs: Any) -> Any:
    from server.code.app import pr_decision_queue
    from server.code.workers import pr_decisions as worker

    await pr_decision_queue.enqueue_reads(w.cfg, list(prs))
    return await worker.run_pass()


async def _row(w: World, key: str) -> Any:
    """The extractor's live row at `key` in the trunk, or None."""
    import server.memory.store as memory_store
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    ident = memory_store.Identity(
        org=ORG, namespace=w.trunk, agent=EXTRACTOR, user_id="-", session_id="-"
    )
    return await memory_store.get_by_key(ident, key, scope=WHOLE_NAMESPACE, strong=True)


async def _queued(w: World) -> list[dict[str, Any]]:
    from server.code.store.index import pr_decision_reads
    from server.core.ch import get_client

    return await get_client().query_all(
        f"SELECT pr_number, state, reason, attempts, body, decisions_written "
        f"FROM {pr_decision_reads.TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY queued_at, requeue",
        {"org": ORG, "ns": w.trunk},
    )


async def _pin(w: World, key: str) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.handlers import handle_memory_pin

    row = await _row(w, key)
    assert row is not None
    await handle_memory_pin(
        MemorySetInput(
            org=ORG,
            namespace=w.trunk,
            agent=EXTRACTOR,
            memory_key=key,
            value=row.value,
            memory_type="decision",
            tags=list(row.tags),
        )
    )


async def _person_deletes(w: World, key: str) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    with as_person("ana@example.com", ORG, w.trunk):
        out = await handle_memory_delete(
            MemoryDeleteInput(org=ORG, namespace=w.trunk, agent=EXTRACTOR, memory_key=key)
        )
    assert out.tombstoned


async def test_enabled_repository_yields_one_undecided_trunk_decision(world: World) -> None:
    """Fails when a PR merged after read-back was turned on is not read into one undecided
    trunk decision citing it, or the queue keeps its text once read."""
    from server.memory.domain.decision_schema import PR_SOURCE_TAG, PROPOSED_TAG

    result = await _queue_and_read(world, _pr())
    assert (result.prs_read, result.decisions_written, result.errors) == (1, 1, [])
    row = await _row(world, _key(_candidate()))
    assert row is not None and not row.pinned
    assert PROPOSED_TAG in row.tags and PR_SOURCE_TAG in row.tags
    assert (row.source_resource_id, row.source_class) == ("pr:github.com/acme/shop#41", "derived")
    assert list(row.files) == [PATH]
    assert [(q["state"], q["body"], q["decisions_written"]) for q in await _queued(world)] == [
        ("read", "", 1)
    ]


async def test_for_file_and_the_brief_leave_it_out_until_pinned(world: World) -> None:
    """Fails when `memory.for_file` or the review brief's rationale read
    (`decisions_for_paths`) serves the row before a person decides it, or leaves it out
    after."""
    from server.memory.app.code_plane_reads import decisions_for_paths

    key = _key(_candidate())
    await _queue_and_read(world, _pr())
    assert await _for_file(world) == ""
    before = await decisions_for_paths(ORG, world.trunk, [PATH], limit=10)
    assert [r["memory_key"] for r in before.served] == []
    await _pin(world, key)
    assert f"\n- {key} [decision] (pinned): " in await _for_file(world)
    after = await decisions_for_paths(ORG, world.trunk, [PATH], limit=10)
    assert [r["memory_key"] for r in after.served] == [key]


async def _for_file(w: World) -> str:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app.for_file import handle_memory_for_file
    from server.operations.base import Role

    set_current_auth(
        AuthInfo(
            subject="reader@example.com",
            org=ORG,
            namespaces=(w.trunk,),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        out = await handle_memory_for_file(
            MemoryForFileInput(org=ORG, namespace=w.trunk, path=PATH, token_budget=600)
        )
    finally:
        set_current_auth(None)
    return out.rendered


async def test_an_edge_write_failing_once_is_repaired_on_the_retry(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read that left its lineage edge unwritten is marked read, is retried
    before its backoff, is not repaired by the retry, or the edited description that stops
    stating the decision leaves the row."""
    from server.code.store.index import pr_decision_reads
    from server.memory.app import decision_lineage
    from server.memory.store import decision_sources

    key = _key(_candidate())
    real = decision_lineage.record_mined
    calls: list[int] = []

    async def fail_once(org: str, mined: Any, **kw: Any) -> Any:
        calls.append(len(mined))
        if len(calls) == 1:
            raise TimeoutError("edge write timed out")
        return await real(org, mined, **kw)

    async def edges() -> list[Any]:
        found = await decision_sources.edges_of_decisions(
            ORG, [(world.trunk, EXTRACTOR, "-", "-", key)]
        )
        return [e for es in found.values() for e in es]

    monkeypatch.setattr(decision_lineage, "record_mined", fail_once)
    first = await _queue_and_read(world, _pr())
    assert (first.prs_read, first.errors) == (0, [])
    assert [(q["state"], q["attempts"]) for q in await _queued(world)] == [("queued", 1)]
    assert await _row(world, key) is not None and await edges() == []
    # inside the five-minute backoff the PR is not due
    calls_before = world.model.calls
    assert (await _queue_and_read(world)).prs_read == 0
    assert world.model.calls == calls_before

    real_due = pr_decision_reads.due

    async def five_minutes_on(ch: Any, org: str, ns: str, *, now_ns: int, limit: int) -> Any:
        return await real_due(ch, org, ns, now_ns=now_ns + 301 * 10**9, limit=limit)

    monkeypatch.setattr(pr_decision_reads, "due", five_minutes_on)
    retry = await _queue_and_read(world)
    assert retry.prs_read == 1
    assert [r.action for r in world.reports[-1].records] == ["unchanged"]
    (edge,) = await edges()
    assert edge.state == "live"
    assert [(q["state"], q["attempts"]) for q in await _queued(world)] == [("read", 2)]

    world.model.reply, world.model.gone = [], {key}
    edited = await _queue_and_read(world, _pr(body=WITHOUT + NOTES))
    assert edited.decisions_retired == 1
    assert await _row(world, key) is None


async def test_review_count_matches(world: World) -> None:
    """Fails when the listing's count for the maintainer differs from the undecided
    decisions read back."""
    from server.code.api.models_repos import CodeReposInput
    from server.code.app import index_status
    from server.code.app.repos import handle_code_repos

    await _queue_and_read(world, _pr())
    index_status.reset_repo_status_cache()
    out = await handle_code_repos(CodeReposInput(org=ORG, namespace=world.trunk, repo="acme/shop"))
    (row,) = [r for r in out.repos if r.namespace == world.trunk]
    assert row.pr_decisions is not None
    assert (row.pr_decisions.read_back, row.pr_decisions.undecided) == (True, 1)


async def test_reindex_adds_nothing_and_calls_no_model(world: World) -> None:
    """Fails when the same description seen again by the next history pass is queued or
    read again."""
    from server.code.app import pr_decision_queue
    from server.code.workers import pr_decisions as worker

    await _queue_and_read(world, _pr())
    calls = world.model.calls
    again = await pr_decision_queue.enqueue_reads(world.cfg, [_pr()])
    assert again == pr_decision_queue.Queued(0, 1)
    result = await worker.run_pass()
    assert (result.prs_read, world.model.calls) == (0, calls)


async def test_edit_drops_or_flags(world: World) -> None:
    """Fails when an edit that stops stating a decision leaves its undecided row, or drops
    one a person pinned in place of flagging it."""
    from server.memory.domain.decision_schema import SOURCE_CHANGED_TAG

    key = _key(_candidate())
    await _queue_and_read(world, _pr())
    world.model.reply, world.model.gone = [], {key}
    await _queue_and_read(world, _pr(body=WITHOUT + NOTES))
    assert await _row(world, key) is None

    dead = _key(_dead_letters())
    world.model.reply, world.model.gone = [_dead_letters()], set()
    await _queue_and_read(world, _pr(42, DEAD_BODY + NOTES))
    await _pin(world, dead)
    world.model.reply, world.model.gone = [], {dead}
    result = await _queue_and_read(world, _pr(42, WITHOUT + NOTES))
    assert result.prs_read == 1
    row = await _row(world, dead)
    assert row is not None and row.pinned and SOURCE_CHANGED_TAG in row.tags


async def test_an_edit_below_the_minimum_after_a_read_drops_the_decision(world: World) -> None:
    """Fails when a description cut to its title after read-back read it is skipped
    `too_short`, which would leave the decision the PR no longer states on the trunk."""
    key = _key(_candidate())
    await _queue_and_read(world, _pr())
    assert await _row(world, key) is not None
    world.model.reply, world.model.gone = [], {key}
    result = await _queue_and_read(world, _pr(body=""))
    assert (result.prs_skipped_too_short, result.prs_read, result.decisions_retired) == (0, 1, 1)
    assert await _row(world, key) is None
    assert [(q["state"], q["reason"]) for q in await _queued(world)] == [("read", ""), ("read", "")]


async def test_person_delete_holds(world: World) -> None:
    """Fails when a decision a person deleted is written again after a title edit."""
    key = _key(_candidate())
    await _queue_and_read(world, _pr())
    await _person_deletes(world, key)
    result = await _queue_and_read(world, _pr(title="Retry writes with backoff"))
    assert (result.prs_read, result.decisions_written) == (1, 0)
    assert await _row(world, key) is None


async def test_only_a_block_writes_nothing(world: World) -> None:
    """Fails when a description that is only the Loom decisions block reaches the model."""
    from server.memory.domain import pr_block

    block = pr_block.render(
        [
            pr_block.BlockEntry(
                key="decision:" + "a" * 16,
                stage="decided",
                outcome="Retry with backoff",
                scenario="Writes to the store fail under load",
                reasoning="A fixed delay overloaded the store when every client retried. " * 3,
                alternatives=("A fixed delay",),
            )
        ],
        [],
        more=0,
        private=0,
        run_ids=["r1"],
    ).text
    result = await _queue_and_read(world, _pr(body=block))
    assert (result.prs_skipped_too_short, result.prs_read, world.model.calls) == (1, 0, 0)
    assert await _row(world, _key(_candidate())) is None
    assert [(q["state"], q["reason"], q["body"]) for q in await _queued(world)] == [
        ("skipped", "too_short", "")
    ]


async def test_read_back_off_writes_nothing(world: World) -> None:
    """Fails when a trunk whose read-back is off queues or reads a merged PR."""
    from server.code.app import pr_decisions_state
    from server.code.domain.pr_decisions import PrDecisionsState

    await pr_decisions_state.write_state(ORG, world.trunk, PrDecisionsState())
    result = await _queue_and_read(world, _pr())
    assert (result.prs_read, world.model.calls) == (0, 0)
    assert await _queued(world) == []
    assert await _row(world, _key(_candidate())) is None


async def test_a_deleted_row_read_otherwise_is_not_rewritten(world: World) -> None:
    """Fails when a decision a person deleted comes back under a new key because the next
    read worded its scenario otherwise and quoted another span of the paragraph."""
    key = _key(_candidate())
    await _queue_and_read(world, _pr())
    await _person_deletes(world, key)
    reworded = _candidate(
        scenario="the wait between two write retries",
        outcome="double the wait before each retry",
        evidence=["Each retry waits twice as long as the one before."],
    )
    world.model.reply, world.model.same_as = [reworded], {"deleted:0": 0}
    result = await _queue_and_read(world, _pr(title="Retry writes with backoff"))
    assert result.prs_read == 1
    assert [(r.memory_key, r.action) for r in world.reports[-1].records] == [
        (_key(reworded), "deleted_by_person")
    ]
    assert ["deleted:0"] in world.model.stored
    assert await _row(world, key) is None and await _row(world, _key(reworded)) is None


async def test_contributor_is_external(world: World) -> None:
    """Fails when a decision read from a PR whose author the forge shows as an outside
    contributor is served as the team's own."""
    await _queue_and_read(world, _pr(author_association="CONTRIBUTOR"))
    row = await _row(world, _key(_candidate()))
    assert row is not None and row.source_class == "external"
