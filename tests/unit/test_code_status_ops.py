"""code.index_status freshness fields, code.repos per-entry authz, and the
code-namespace directory registration — the backend of the dashboard's Repositories page."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.code.app import context as ctx_mod
from server.code.app import index_status, repos
from server.code.app import ingest as refresh_mod
from server.code.app.index import registry as reg_mod
from server.code.domain.index.repos import RepoConfig
from server.code.store import index as cr
from server.operations.base import Role
from server.settings import settings


@pytest.fixture(autouse=True)
def _enable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "clickhouse")
    monkeypatch.setattr(settings, "code_namespace", "code-clickhouse")
    monkeypatch.setattr(settings, "code_repo", "ClickHouse/ClickHouse")
    monkeypatch.setattr(settings, "code_git_dir", "var/code_repos/clickhouse.git")
    monkeypatch.setattr(settings, "code_git_branch", "master")
    monkeypatch.setattr(settings, "code_path_prefixes", "src/,base/")
    monkeypatch.setattr(settings, "code_github_token", "")
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"},'
        ' {"namespace": "code-clickhouse-25-8", "git_branch": "25.8"}]',
    )


_STATE = {
    "git_head": {"value": "a" * 40, "detail": "base 1234", "updated_at": "2026-09-08 10:00:00"},
    "scip_commit": {"value": "b" * 40, "detail": "", "updated_at": "2026-09-08 09:00:00"},
    "last_refresh_at": {
        "value": "2026-09-08T09:30:00+00:00",
        "detail": "agent=ci",
        "updated_at": "x",
    },
}


class _FakeRepo:
    async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
        return dict(_STATE)

    async def table_counts(self, org: str, ns: str, **_: Any) -> dict[str, int]:
        return {"code_files": 3, "code_chunks": 10}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "a" * 40 if key == "git_head" else ""

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        pass

    # the real method, bound to this fake
    refresh_coverage = cr.CodeRepo.refresh_coverage

    async def coverage_gaps(self, org: str, ns: str) -> dict[str, int]:
        return {
            "functions_scanned": 122579,
            "functions_uncalled": 66788,
            "source_files": 8900,
            "source_files_untested": 4859,
            "code_files": 12636,
            "code_files_no_symbols": 1624,
        }

    async def coverage(self, org: str, ns: str) -> dict[str, Any]:
        return {
            "files": [
                {
                    "lang": "cpp",
                    "files": 9983,
                    "errored": 0,
                    "first_at": "2026-09-08 05:36:38",
                    "last_at": "2026-09-08 22:52:48",
                },
                {
                    "lang": "python",
                    "files": 2620,
                    "errored": 1,
                    "first_at": "2026-09-08 05:37:33",
                    "last_at": "2026-09-08 22:52:55",
                },
            ],
            "text_exts": [],
            "chunks": [
                {
                    "lang": "cpp",
                    "chunks": 155919,
                    "embedded": 155913,
                    "described": 6587,
                    "last_at": "2026-09-08 22:52:43",
                },
                {
                    "lang": "",
                    "chunks": 66,
                    "embedded": 66,
                    "described": 0,
                    "last_at": "2026-08-23 08:49:15",
                },
            ],
            "symbols": [
                {
                    "lang": "cpp",
                    "tier": "treesitter",
                    "symbols": 103718,
                    "last_at": "2026-09-08 21:17:10",
                },
                {
                    "lang": "cpp",
                    "tier": "scip",
                    "symbols": 207238,
                    "last_at": "2026-09-08 21:31:14",
                },
                {
                    "lang": "python",
                    "tier": "scip",
                    "symbols": 19127,
                    "last_at": "2026-09-08 23:03:12",
                },
            ],
            "edges": [
                {"tier": "treesitter", "edges": 206365, "last_at": "2026-09-08 22:52:54"},
                {"tier": "scip", "edges": 1226159, "last_at": "2026-09-08 23:03:12"},
            ],
            "misc": {
                "pr_from": "2026-05-14 00:15:11",
                "pr_to": "2026-08-24 06:37:26",
                "pr_last_at": "2026-08-24 10:50:06",
                "pack_last_at": "2026-09-08 22:52:55",
                "summary_last_at": "1970-01-01 00:00:00",
            },
        }

    async def list_context_packs(self, org, ns, *, limit, offset, pr_number=0):
        rows = [
            {
                "pr_number": 7,
                "merge_commit_sha": b"c" * 40,
                "pack_tokens": 900,
                "created_at": "2026-09-08 08:00:00",
                "title": "Fix",
                "author": "u",
                "merged_at": "2026-09-08 07:00:00",
            },
        ]
        return rows[offset : offset + limit], 1


class _FakeGit:
    tip = "c" * 40

    @staticmethod
    async def head_sha(git_dir: str, branch: str) -> str:
        return _FakeGit.tip

    @staticmethod
    async def commit_count_between(git_dir: str, since: str, until: str) -> int:
        if since == "a" * 40:
            return 2
        if since == "b" * 40:
            raise RuntimeError("not an ancestor")
        return 0


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch):
    index_status.reset_repo_status_cache()  # statuses are cached per (org, ns)
    monkeypatch.setattr(index_status, "CodeRepo", _FakeRepo)
    monkeypatch.setattr(ctx_mod, "CodeRepo", _FakeRepo)
    monkeypatch.setattr(repos, "CodeRepo", _FakeRepo)
    import server.code.app.index.gitrepo as gitrepo

    monkeypatch.setattr(gitrepo, "head_sha", _FakeGit.head_sha)
    monkeypatch.setattr(gitrepo, "commit_count_between", _FakeGit.commit_count_between)
    from server.code.app.index import mirrors

    monkeypatch.setattr(mirrors, "_present", lambda cfg: True)  # the fake git's


@pytest.mark.asyncio
async def test_index_status_reports_lag_and_refresh_breadcrumb() -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert out.namespace == "code-clickhouse" and out.branch == "master"
    assert out.clone_head == "c" * 40
    assert out.fast_tier_lag == 2  # two merges behind the fetched tip
    assert out.scip_lag == -1  # unknown: watermark not an ancestor
    assert out.scip_py_lag == -1  # unset watermark
    assert out.last_refresh_at.startswith("2026-09-08T09:30")
    assert out.last_refresh_detail == "agent=ci"
    assert out.state["git_head"]["detail"] == "base 1234"
    # An entry that names no prefixes covers its whole tree
    assert out.path_prefixes == [""]


@pytest.mark.asyncio
async def test_index_status_reads_the_namespace_state_once_a_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call reads the namespace's state for its own fields and hands that read to the
    status computation: with no kept status it sends one state statement, not two, and
    with one kept its own read alone."""
    from server.code.api.models_status import CodeIndexStatusInput

    reads: list[str] = []

    class Counted(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            reads.append(ns)
            return await super().all_state(org, ns)

    monkeypatch.setattr(index_status, "CodeRepo", Counted)
    cold = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert cold.git_head == "a" * 40 and reads == ["code-clickhouse"]
    await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert reads == ["code-clickhouse"] * 2


@pytest.mark.asyncio
async def test_index_status_dates_its_status_before_its_state_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call takes its status's date before it reads the state the status is built on.
    After a state read that took 10 s of a 30 s TTL the status answers for the 20 s left,
    and the call after that computes: a date taken after the read would serve that head
    at 40 s of age."""
    from types import SimpleNamespace

    from server.code.api.models_status import CodeIndexStatusInput
    from server.core import ttl_cache
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(index_status, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    latency = [10.0]  # of the first state read
    computed: list[str] = []

    class Slow(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            if latency:
                clock.advance(latency.pop())
            return await super().all_state(org, ns)

    compute = index_status._repo_status

    async def counted(cfg: Any, **read: Any) -> Any:
        computed.append(cfg.namespace)
        return await compute(cfg, **read)

    monkeypatch.setattr(index_status, "CodeRepo", Slow)
    monkeypatch.setattr(index_status, "_repo_status", counted)
    ask = CodeIndexStatusInput()
    await index_status.handle_code_index_status(ask)
    clock.advance(19)
    await index_status.handle_code_index_status(ask)
    assert len(computed) == 1
    clock.advance(1)
    await index_status.handle_code_index_status(ask)
    assert len(computed) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary", "extra", "go_warning"),
    [
        (
            "typescript",
            [],
            "scip-go is detected for this tree but not selected; adding go to "
            "scip_extra_producers selects it.",
        ),
        (
            "typescript",
            ["go"],
            "scip-go is available for this tree but has not run (code_scip_go_delta).",
        ),
        ("", [], "scip-go is available for this tree but has not run (code_scip_go_delta)."),
    ],
    ids=["unselected", "extra-producer", "inferred"],
)
async def test_index_status_reports_whether_a_detected_tier_is_selected(
    monkeypatch: pytest.MonkeyPatch, primary: str, extra: list[str], go_warning: str
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    class MixedTree(_FakeRepo):
        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            return {"package.json"}

        async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
            return ["tools/go.mod"]

    monkeypatch.setattr(index_status, "CodeRepo", MixedTree)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {
                    "namespace": "code-clickhouse",
                    "scip_producer": primary,
                    "scip_extra_producers": extra,
                }
            ]
        ),
    )

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == ["go", "typescript"]
    assert [warning for warning in out.quality_warnings if warning.startswith("scip-go")] == [
        go_warning
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("storage", "watermark", "apply", "go_warnings"),
    [
        (
            "chdb",
            False,
            False,
            [
                "scip-go is switched off here (LOOM_CODE_SCIP_GO_DELTA_ENABLED); "
                "set it to true where scip-go is installed."
            ],
        ),
        (
            "chdb",
            True,
            False,
            [
                "scip-go is switched off here (LOOM_CODE_SCIP_GO_DELTA_ENABLED); "
                "set it to true where scip-go is installed."
            ],
        ),
        # An upload code_scip_apply applies moves the tier's watermark: it is current.
        ("chdb", True, True, []),
        # With no watermark, no upload has been applied: the note names the upload path.
        (
            "chdb",
            False,
            True,
            [
                "scip-go is switched off here (LOOM_CODE_SCIP_GO_DELTA_ENABLED) and no "
                "scip-go index uploaded through code.scip_ingest has been applied yet; "
                "upload one (code.scip_status shows a batch already sent) or set the switch "
                "to true where scip-go is installed."
            ],
        ),
        # A web pod with the tier off cannot tell whether a workers pod runs it.
        (
            "clickhouse",
            False,
            False,
            ["scip-go is available for this tree but has not run (code_scip_go_delta)."],
        ),
        (
            "clickhouse",
            False,
            True,
            ["scip-go is available for this tree but has not run (code_scip_go_delta)."],
        ),
    ],
    ids=[
        "lite",
        "lite-upgraded",
        "lite-uploads",
        "lite-uploads-pending",
        "server",
        "server-uploads",
    ],
)
async def test_lite_names_the_switch_of_a_go_tier_it_does_not_run(
    monkeypatch: pytest.MonkeyPatch,
    storage: str,
    watermark: bool,
    apply: bool,
    go_warnings: list[str],
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    class GoTree(_FakeRepo):
        async def all_state(self, org: str, ns: str) -> dict[str, dict[str, Any]]:
            go = {"scip_commit_go": {"value": "d" * 40, "detail": "", "updated_at": "x"}}
            return {**_STATE, **(go if watermark else {})}

        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            return set()

        async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
            return ["go.mod"]

    monkeypatch.setattr(index_status, "CodeRepo", GoTree)
    monkeypatch.setattr(settings, "storage", storage)
    monkeypatch.setattr(settings, "code_scip_go_delta_enabled", False)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", apply)
    monkeypatch.setattr(settings, "code_repos_json", '[{"namespace": "code-clickhouse"}]')

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == ["go"]
    assert [w for w in out.quality_warnings if w.startswith("scip-go")] == go_warnings


class _MavenTree(_FakeRepo):
    """A tree with a root pom.xml, which calls for the jvm tier."""

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return {"pom.xml"}

    async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
        return []


_JVM_NOT_RUN = (
    "scip-java is available for this tree but has not run (code_scip_jvm_delta, code_scip_apply)."
)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True], ids=["off", "on"])
async def test_the_jvm_card_names_both_workers_that_move_its_watermark(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """An entry naming jvm gets the jvm card: the worker's per-merge delta and the
    uploads code_scip_apply applies both move scip_commit_jvm. A web pod cannot tell
    whether a workers pod runs the tier, so with no watermark the warning says it has
    not run, whatever this pod's switch says."""
    from server.code.api.models_status import CodeIndexStatusInput

    monkeypatch.setattr(index_status, "CodeRepo", _MavenTree)
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", enabled)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", True)
    monkeypatch.setattr(
        settings, "code_repos_json", '[{"namespace": "code-clickhouse", "scip_producer": "jvm"}]'
    )

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    [card] = [t for t in out.compiler_tiers if t.producer == "jvm"]
    assert card.primary and card.watermark_key == "scip_commit_jvm"
    assert card.workers == ["code_scip_jvm_delta", "code_scip_apply"]
    assert card.label == "Java / Kotlin / Scala"
    assert card.note == (
        "Per-merge delta in the tier's working tree, one build per Maven, Gradle or sbt root "
        "the window touches; a first run indexes the tree. Uploads through code.scip_ingest "
        "move it too."
    )
    assert [w for w in out.quality_warnings if w.startswith("scip-java")] == [_JVM_NOT_RUN]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("apply", "note"),
    [
        (
            False,
            "scip-java is switched off here (LOOM_CODE_SCIP_JVM_DELTA_ENABLED); "
            "set it to true where scip-java is installed.",
        ),
        (
            True,
            "scip-java is switched off here (LOOM_CODE_SCIP_JVM_DELTA_ENABLED) and no "
            "scip-java index uploaded through code.scip_ingest has been applied yet; "
            "upload one (code.scip_status shows a batch already sent) or set the switch "
            "to true where scip-java is installed.",
        ),
    ],
    ids=["lite", "lite-uploads"],
)
async def test_lite_names_the_switch_of_a_jvm_tier_it_does_not_run(
    monkeypatch: pytest.MonkeyPatch, apply: bool, note: str
) -> None:
    """A root pom.xml calls for the jvm tier, whose worker Lite keeps off: the note
    names its switch as every other tier's does, and the upload path where
    code_scip_apply runs."""
    from server.code.api.models_status import CodeIndexStatusInput

    monkeypatch.setattr(index_status, "CodeRepo", _MavenTree)
    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(settings, "code_scip_jvm_delta_enabled", False)
    monkeypatch.setattr(settings, "code_scip_apply_enabled", apply)
    monkeypatch.setattr(settings, "code_repos_json", '[{"namespace": "code-clickhouse"}]')

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert out.compiler_candidates == ["jvm"]
    assert [w for w in out.quality_warnings if w.startswith("scip-java")] == [note]


@pytest.mark.asyncio
async def test_jvm_status_during_a_rebuild(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker cleared the watermark to rebuild every root after the root rules rose:
    until that pass ends the entry reads as before its first pass, the watermark's
    detail says why, and the note it rebuilds for still stands."""
    from datetime import UTC, datetime

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.domain.index import tier_health

    note = tier_health.unavailable(
        None,
        "jvm",
        "g (gradle: not built by this Loom version)",
        datetime(2026, 9, 8, 9, tzinfo=UTC),
        kind="jvm_not_built",
    )
    monkeypatch.setitem(
        _STATE, "tier_health:jvm", {"value": note.to_json(), "detail": "", "updated_at": "x"}
    )
    monkeypatch.setitem(
        _STATE,
        "scip_commit_jvm",
        {"value": "", "detail": "note inputs changed", "updated_at": "2026-09-08 09:00:00"},
    )
    monkeypatch.setattr(index_status, "CodeRepo", _MavenTree)
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(settings, "code_scip_apply_enabled", True)
    monkeypatch.setattr(
        settings, "code_repos_json", '[{"namespace": "code-clickhouse", "scip_producer": "jvm"}]'
    )

    out = await index_status.handle_code_index_status(CodeIndexStatusInput())

    assert _JVM_NOT_RUN in out.quality_warnings
    assert out.state["scip_commit_jvm"]["detail"] == "note inputs changed"
    [held] = [t for t in out.tier_health if t.tier == "jvm"]
    assert (held.state, held.kind) == ("unavailable", "jvm_not_built")


def test_lite_names_both_switches_of_the_cpp_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage", "chdb")
    monkeypatch.setattr(settings, "code_scip_delta_enabled", False)
    monkeypatch.setattr(settings, "code_scip_full_enabled", False)
    assert index_status._switched_off_notes(applies_uploads=False)["clang"] == (
        "scip-clang is switched off here (LOOM_CODE_SCIP_DELTA_ENABLED and "
        "LOOM_CODE_SCIP_FULL_ENABLED); set them to true where scip-clang is installed."
    )
    assert index_status._switched_off_notes(applies_uploads=True)["clang"] == (
        "scip-clang is switched off here (LOOM_CODE_SCIP_DELTA_ENABLED and "
        "LOOM_CODE_SCIP_FULL_ENABLED) and no scip-clang index uploaded through "
        "code.scip_ingest has been applied yet; upload one (code.scip_status shows a batch "
        "already sent) or set the switches to true where scip-clang is installed."
    )


def test_an_unselected_tier_of_a_dashboard_repository_names_its_producer() -> None:
    # A repository added from the dashboard has no scip_extra_producers to set.
    from tests.unit.code_fixtures import repo_config

    cfg = repo_config(scip_producer="typescript", source="registry")
    assert index_status._unselected_tier_note("scip-go", "go", cfg) == (
        "scip-go is detected for this tree but not selected; a repository added from the "
        "dashboard keeps the compiler producer it was added with (typescript). Selecting "
        "the tree's tiers means removing the repository, which purges its index, and "
        "adding it again with no producer."
    )


@pytest.mark.asyncio
async def test_index_status_uses_repo_entry_branch_not_scalar() -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    out = await index_status.handle_code_index_status(
        CodeIndexStatusInput(org="clickhouse", namespace="code-clickhouse-25-8")
    )
    assert out.branch == "25.8"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("org", "ns"),
    [("other-org", "code-clickhouse"), ("clickhouse", "code-unlisted")],
    ids=["other_org", "same_org"],
)
async def test_index_status_of_a_namespace_no_entry_indexes_names_no_repository(
    org: str, ns: str
) -> None:
    """The scalar entry's repository and branch (`LOOM_CODE_*`) belong to its own
    namespace, not to one no entry indexes, and a commit check of one names why it reads
    no mirror."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index.mirrors import NO_ENTRY_MIRROR

    out = await index_status.handle_code_index_status(CodeIndexStatusInput(org=org, namespace=ns))
    assert (out.org, out.namespace, out.repo, out.branch) == (org, ns, "", "")
    out = await index_status.handle_code_index_status(
        CodeIndexStatusInput(org=org, namespace=ns, commit="b" * 40)
    )
    assert out.commit_coverage is not None
    assert out.commit_coverage.waiting_on == [f"commit not checked: {NO_ENTRY_MIRROR}"]


@pytest.mark.asyncio
async def test_index_status_survives_missing_clone(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.code.app.index.gitrepo as gitrepo
    from server.code.api.models_status import CodeIndexStatusInput

    async def _boom(git_dir: str, branch: str) -> str:
        raise RuntimeError("no such dir")

    monkeypatch.setattr(gitrepo, "head_sha", _boom)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert out.clone_head == "" and out.fast_tier_lag == -1
    assert out.git_head == "a" * 40  # watermarks still render


class _Auth:
    """Minimal AuthInfo stand-in: readable set drives check_authorized."""

    def __init__(self, readable: set[str], admin: bool = False, org: str = "clickhouse"):
        self.readable = readable
        self.admin = admin
        self.org = org

    def has_role(self, required: Role) -> bool:
        return self.admin and required.value <= Role.ADMIN.value


async def _directory_state(auth: Any) -> Any:
    """The listing's one directory read, giving each entry its rule; one with none read
    is not listed to a caller who may not read it."""
    rules = {("clickhouse", ns): "approval" for ns in ("code-clickhouse", "code-clickhouse-25-8")}
    return repos._DirectoryState(rules, dict.fromkeys(rules, "code"), {}, {}, None)


@pytest.mark.asyncio
async def test_code_repos_filters_to_readable_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.auth.authz as authz
    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput

    async def _check(auth, required_role, org=None, namespace=None, **_kw):
        if namespace not in auth.readable:
            raise PermissionError("nope")

    monkeypatch.setattr(authz, "check_authorized", _check)
    monkeypatch.setattr(repos, "_repo_directory_state", _directory_state)
    monkeypatch.setattr(actx, "current_auth", lambda: _Auth({"code-clickhouse-25-8"}))
    out = await repos.handle_code_repos(CodeReposInput())
    # The entry this caller may read carries its index data;
    # the one it may still ask to join is listed request-only — name and
    # branch, nothing from the index.
    by_ns = {r.namespace: r for r in out.repos}
    assert set(by_ns) == {"code-clickhouse", "code-clickhouse-25-8"}
    ok = by_ns["code-clickhouse-25-8"]
    assert ok.readable and ok.branch == "25.8" and ok.fast_tier_lag == 2
    assert ok.indexed_at == "2026-09-08 10:00:00"
    ask = by_ns["code-clickhouse"]
    assert ask.readable is False and ask.git_head == "" and ask.counts == {}


@pytest.mark.asyncio
async def test_code_repos_refuses_the_whole_listing_before_it_builds_a_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing with a status that is refused its slot answers 503 OVERLOADED (`reason`
    `status_busy`) once its warm-ups have ended, before it builds a row: the entry listed
    before the refused one has a kept status, and gets no row either. With the slots free
    again the same call builds a row for each entry."""
    import asyncio
    from types import SimpleNamespace

    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusInput
    from server.core import ttl_cache
    from server.core.errors import OverloadedError
    from tests.unit.clock_fake import ManualClock, idle_time

    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(index_status, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    rows: list[str] = []

    class Counted(repos.CodeRepoSummary):
        def __init__(self, **fields: Any) -> None:
            rows.append(fields["namespace"])
            super().__init__(**fields)

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(repos, "CodeRepoSummary", Counted)
    monkeypatch.setattr(repos, "_default_branches", _no_branches)
    monkeypatch.setattr(actx, "current_auth", lambda: None)
    # the first entry's status is kept, so only the second one's is computed
    await index_status.handle_code_index_status(CodeIndexStatusInput())
    monkeypatch.setattr(index_status, "_status_sem", asyncio.Semaphore(0))  # no free slot
    ask = CodeReposInput(org="clickhouse")
    with idle_time(asyncio.get_running_loop(), clock):
        with pytest.raises(OverloadedError) as refused:
            await repos.handle_code_repos(ask)
    assert refused.value.status_code == 503
    assert refused.value.extra == {"retry_after_s": 1, "reason": "status_busy"}
    assert rows == []
    monkeypatch.setattr(index_status, "_status_sem", asyncio.Semaphore(2))
    await repos.handle_code_repos(ask)
    assert rows == ["code-clickhouse", "code-clickhouse-25-8"]
    index_status.reset_repo_status_cache()  # statuses dated on this test's clock


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("fatal: unable to access 'https://other-org.example/x.git/'", "git clone failed"),
        ("clone failed: PermissionError: [Errno 13] /srv/loom/x.git", "git clone failed"),
        ("bwrap: Can't mount proc on /srv/loom/sandbox/newroot/proc", "git clone failed"),
        ("git clone failed (exit 128)", "git clone failed (exit 128)"),
        ("clone failed: PermissionError", "clone failed: PermissionError"),
        ("clone timed out; retrying next pass", "clone timed out; retrying next pass"),
        ("RuntimeError", "git clone failed"),  # a raised job's kind is never a stage reason
        ("cancelled", "git clone failed"),
        ("ERROR: Repository not found.", "git clone failed"),
        ("FATAL: remote rejected ssh://git@10.0.0.7/acme.git", "git clone failed"),
        (
            "repository job refused: LOOM_CODE_SANDBOX_REQUIRED is set and the sandbox "
            "cannot run here (the 'sandbox probe failed' warning says why)",
            "repository job refused: LOOM_CODE_SANDBOX_REQUIRED is set and the sandbox "
            "cannot run here (the 'sandbox probe failed' warning says why)",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_stored_clone_reason_is_shown_only_in_a_shape_this_build_writes(
    monkeypatch: pytest.MonkeyPatch, stored: str, shown: str
) -> None:
    """`code.repos` and `code.index_status` return the bootstrap stage's JSON detail;
    a reason an older build wrote (git's stderr, a path) reads as the fixed reason."""
    import json

    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusInput

    detail = json.dumps({"reason": stored})
    monkeypatch.setitem(
        _STATE, "bootstrap_stage", {"value": "error", "detail": detail, "updated_at": "x"}
    )
    monkeypatch.setattr(actx, "current_auth", lambda: None)
    listed = await repos.handle_code_repos(CodeReposInput(org="clickhouse"))
    assert json.loads(listed.repos[0].stage_detail) == {"reason": shown}
    index_status.reset_repo_status_cache()
    status = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert json.loads(status.state["bootstrap_stage"]["detail"]) == {"reason": shown}


# A value no service issued, standing where a token would.
_FAKE_TOKEN = "EXAMPLE-NOT-A-SECRET"


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            f"https://ci-login:{_FAKE_TOKEN}@git.example/acme/x.git",
            "https://git.example/acme/x.git",
        ),
        (f"https://{_FAKE_TOKEN}@git.example/acme/x.git", "https://git.example/acme/x.git"),
        (f"ssh://ci-login:{_FAKE_TOKEN}@git.example/acme/x.git", "ssh://git.example/acme/x.git"),
        ("ssh://ci-login@git.example/acme/x.git", "ssh://git.example/acme/x.git"),
        ("https://git.example/acme/x.git", "https://git.example/acme/x.git"),
        ("git@github.com:acme/x.git", "git@github.com:acme/x.git"),
        ("/srv/mirrors/x.git", "/srv/mirrors/x.git"),
        ("local/0123456789/x", "local/0123456789/x"),  # the name of an entry added by path
    ],
)
@pytest.mark.asyncio
async def test_a_stored_remote_is_shown_without_the_user_info_of_its_url(
    monkeypatch: pytest.MonkeyPatch, stored: str, shown: str
) -> None:
    """`code.index_status` returns the `repo_remote` state, and it and `code.repos` the
    detail of the `cloning` stage. A URL an older build stored with user info, which can
    be a credential, reads without it in both; any other remote reads as stored."""
    import json

    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusInput

    detail = json.dumps({"remote": stored})
    monkeypatch.setitem(_STATE, "repo_remote", {"value": stored, "detail": "", "updated_at": "x"})
    monkeypatch.setitem(
        _STATE, "bootstrap_stage", {"value": "cloning", "detail": detail, "updated_at": "x"}
    )
    monkeypatch.setattr(actx, "current_auth", lambda: None)
    listed = await repos.handle_code_repos(CodeReposInput(org="clickhouse"))
    assert json.loads(listed.repos[0].stage_detail) == {"remote": shown}
    index_status.reset_repo_status_cache()
    status = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert status.state["repo_remote"]["value"] == shown
    assert json.loads(status.state["bootstrap_stage"]["detail"]) == {"remote": shown}
    answered = listed.model_dump_json() + status.model_dump_json()
    assert _FAKE_TOKEN not in answered and "ci-login" not in answered


@pytest.mark.asyncio
async def test_loom_code_stats_prints_a_stored_remote_without_the_user_info_of_its_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom code stats` prints the stored `repo_remote` with the user info of
    its URL, or another state value in another text than the stored one: the command
    reads the rows `code.index_status` returns, and its output is copied from a
    terminal."""
    import argparse

    import server.core.ch as ch_mod
    from server.cli import code_maintenance

    async def _connected(*_args: Any, **_kw: Any) -> None:
        return None

    stored = f"https://ci-login:{_FAKE_TOKEN}@git.example/acme/x.git"
    monkeypatch.setitem(_STATE, "repo_remote", {"value": stored, "detail": "", "updated_at": "x"})
    monkeypatch.setattr(code_maintenance, "connect_declared", _connected)
    monkeypatch.setattr(code_maintenance, "_identity", lambda args: ("clickhouse", "code-x"))
    monkeypatch.setattr(ch_mod, "get_client", lambda: None)
    monkeypatch.setattr(cr, "CodeRepo", _FakeRepo)
    assert await code_maintenance._stats(argparse.Namespace()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"  {'repo_remote':24} https://git.example/acme/x.git  (x)" in lines
    assert f"  {'git_head':24} {'a' * 40}  (2026-09-08 10:00:00)" in lines
    assert not [line for line in lines if _FAKE_TOKEN in line or "ci-login" in line]


@pytest.mark.asyncio
async def test_a_failing_tier_carries_its_error_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """`code.index_status` and `code.repos` give a failing record the line of its error
    that says why; an ok record and a note give none."""
    from datetime import UTC, datetime

    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.domain.index import tier_health

    at = datetime(2026, 9, 8, 10, tzinfo=UTC)
    out = (
        "harness exit 1: [ERROR] BUILD FAILURE\n"
        ">> jvm build failed: app: [ERROR] app/src/main/java/App.java:[3,1] cannot find symbol\n"
        "jvm harness: a build failed — nothing written, the window retries\n"
    )
    records = {
        "jvm": tier_health.failed(None, "jvm", out, at),
        "go": tier_health.unavailable(None, "go", "m: go mod download failed", at),
        "fetch": tier_health.recovered("fetch", at),
    }
    for tier, record in records.items():
        monkeypatch.setitem(
            _STATE, f"tier_health:{tier}", {"value": record.to_json(), "updated_at": "x"}
        )
    monkeypatch.setattr(actx, "current_auth", lambda: None)
    expected = {
        "jvm": "app: [ERROR] app/src/main/java/App.java:[3,1] cannot find symbol",
        "go": "",
        "fetch": "",
    }
    assert tier_health.error_line("jvm_build", records["jvm"].error) == expected["jvm"]
    status = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert {t.tier: t.error_line for t in status.tier_health} == expected
    listed = await repos.handle_code_repos(CodeReposInput(org="clickhouse"))
    assert {t.tier: t.error_line for t in listed.repos[0].tier_health} == expected


@pytest.mark.asyncio
async def test_code_repos_shows_unreadable_entries_to_flat_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.auth.authz as authz
    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput

    async def _check(auth, required_role, org=None, namespace=None, **_kw):
        if namespace not in auth.readable:
            raise PermissionError("nope")

    monkeypatch.setattr(authz, "check_authorized", _check)
    monkeypatch.setattr(repos, "_repo_directory_state", _directory_state)
    monkeypatch.setattr(actx, "current_auth", lambda: _Auth({"code-clickhouse-25-8"}, admin=True))
    out = await repos.handle_code_repos(CodeReposInput())
    by_ns = {r.namespace: r for r in out.repos}
    assert (
        by_ns["code-clickhouse-25-8"].readable and by_ns["code-clickhouse-25-8"].fast_tier_lag == 2
    )
    # visible but flagged, with no index data leaked (bootstrap-only shape)
    ur = by_ns["code-clickhouse"]
    assert ur.readable is False and ur.repo == "ClickHouse/ClickHouse" and ur.branch == "master"
    assert ur.git_head == "" and ur.counts == {}


@pytest.mark.asyncio
async def test_code_repos_lists_all_when_auth_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.auth.context as actx
    from server.code.api.models_repos import CodeReposInput

    monkeypatch.setattr(actx, "current_auth", lambda: None)
    out = await repos.handle_code_repos(CodeReposInput(org="clickhouse"))
    assert [r.namespace for r in out.repos] == ["code-clickhouse", "code-clickhouse-25-8"]
    # The caller's own org is authz identity, not a filter: dev mode's "dev"
    # user (or a federated login) still sees the entries it may read.
    out = await repos.handle_code_repos(CodeReposInput(org="dev"))
    assert len(out.repos) == 2 and out.repos[0].org == "clickhouse"


@pytest.mark.asyncio
async def test_code_repos_is_org_level_viewer_op() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["code.repos"]
    # The listing is authorized per entry by the handler; a transport gate on the
    # default code namespace would refuse the whole page to anyone who has not
    # joined that one entry.
    assert op.required_role == Role.VIEWER and op.idempotent and op.skip_namespace_authz
    assert OPERATIONS_BY_NAME["code.context_packs"].required_role == Role.VIEWER


@pytest.mark.asyncio
async def test_context_packs_decorates_with_pr_history() -> None:
    from server.code.api.models_context import CodeContextPacksInput

    out = await ctx_mod.handle_code_context_packs(CodeContextPacksInput(limit=10))
    assert out.total == 1
    row = out.rows[0]
    assert row.pr_number == 7 and row.title == "Fix" and row.merge_commit_sha == "c" * 40
    assert row.merged_at.startswith("2026-09-08")


@pytest.mark.asyncio
async def test_coverage_groups_by_language_and_tier_with_timestamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_status import CodeCoverageInput

    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    out = await index_status.handle_code_coverage(CodeCoverageInput())
    assert out.as_of_commit == "a" * 40
    by = {row.lang: row for row in out.languages}
    assert [row.lang for row in out.languages] == ["cpp", "python", ""]  # most files first
    cpp = by["cpp"]
    assert cpp.files == 9983 and cpp.files_last_at == "2026-09-08 22:52:48"
    assert cpp.chunks_embedded == 155913 and cpp.chunks_described == 6587
    assert cpp.symbols_treesitter == 103718 and cpp.symbols_scip == 207238
    assert cpp.symbols_scip_last_at == "2026-09-08 21:31:14"
    py = by["python"]
    assert py.files_errored == 1 and py.symbols_scip == 19127 and py.symbols_treesitter == 0
    assert by[""].chunks == 66  # rows whose file is outside code_files
    assert [row.tier for row in out.languages] == ["compiler", "compiler", ""]
    assert out.text_languages == []
    assert {t.tier: t.edges for t in out.tiers} == {"treesitter": 206365, "scip": 1226159}
    assert out.pr_history_to == "2026-08-24 06:37:26" and out.pr_history_enabled is False
    assert out.summaries_last_at == ""  # epoch == unknown
    # the honesty column: what the index does not know, as shares
    assert out.gaps is not None
    assert out.gaps.functions_uncalled == 66788 and out.gaps.uncalled_share == 0.5449
    assert out.gaps.untested_share == 0.546 and out.gaps.no_symbols_share == 0.1285


async def _coverage_with(monkeypatch: pytest.MonkeyPatch, **cov: Any) -> Any:
    """`code.coverage` of the fake namespace whose published lists `cov` replaces."""
    from server.code.api.models_status import CodeCoverageInput

    class _Tree(_FakeRepo):
        async def coverage(self, org: str, ns: str) -> dict[str, Any]:
            return {**await _FakeRepo.coverage(self, org, ns), **cov}

    monkeypatch.setattr(index_status, "CodeRepo", _Tree)
    index_status.reset_repo_status_cache()
    return await index_status.handle_code_coverage(CodeCoverageInput())


def _files(*langs: str) -> list[dict[str, Any]]:
    return [
        {"lang": lang, "files": 10 - i, "errored": 0, "first_at": "", "last_at": ""}
        for i, lang in enumerate(langs)
    ]


@pytest.mark.asyncio
async def test_coverage_names_each_language_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    lists = {
        "files": _files("cpp", "python", "sql", "config", "text"),
        "chunks": [{"lang": "", "chunks": 66, "embedded": 0, "described": 0, "last_at": ""}],
        "symbols": [
            {"lang": "cpp", "tier": "scip", "symbols": 9, "last_at": ""},
            {"lang": "python", "tier": "treesitter", "symbols": 5, "last_at": ""},
            # compiler-tier symbols of a generated header outside the prefixes
            {"lang": "", "tier": "scip", "symbols": 3, "last_at": ""},
        ],
    }
    monkeypatch.setattr(settings, "code_sql_statement_records", False)
    out = await _coverage_with(monkeypatch, **lists)
    assert {row.lang: row.tier for row in out.languages} == {
        "cpp": "compiler",  # compiler-tier symbols present
        "python": "fast",  # a parser reads it, no compiler tier
        "sql": "text_search_only",  # line windows while statement records are off
        "config": "text_search_only",  # chunked for search and grep only
        "text": "text_search_only",
        "": "",  # chunks and symbols outside code_files
    }
    # statement records on: `parse_sql` reads every SQL file. Host islands on: they read
    # only the host files among the config files, so config stays text search only
    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    monkeypatch.setattr(settings, "code_host_islands", True)
    host_jobs = {"lang": "config", "tier": "treesitter", "symbols": 4, "last_at": ""}
    out = await _coverage_with(monkeypatch, **{**lists, "symbols": [*lists["symbols"], host_jobs]})
    tiers = {row.lang: row.tier for row in out.languages}
    assert (tiers["sql"], tiers["config"]) == ("fast", "text_search_only")


@pytest.mark.asyncio
async def test_coverage_lists_text_languages_by_display_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _coverage_with(
        monkeypatch,
        text_exts=[
            {"ext": ".txt", "files": 9},  # no language: not listed
            {"ext": ".dart", "files": 4},
            {"ext": ".ex", "files": 3},
            {"ext": ".exs", "files": 2},
        ],
    )
    assert [t.model_dump() for t in out.text_languages] == [
        {
            "name": "Elixir",
            "extensions": [".ex", ".exs"],
            "files": 5,
            "tier": "text_search_only",
            "next_step": "",
        },
        {
            "name": "Dart",
            "extensions": [".dart"],
            "files": 4,
            "tier": "text_search_only",
            "next_step": "",
        },
    ]


@pytest.mark.asyncio
async def test_a_text_language_a_jvm_upload_read_is_at_tier_compiler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Scala files indexed before the Scala lane are text rows in code_files; a JVM-tier
    # upload gives them compiler symbols, which join to the text row. Scala is then read by
    # a compiler tier, the text row itself is not, and the fast tier has not re-read it yet;
    # a language no upload read stays text search only
    out = await _coverage_with(
        monkeypatch,
        files=_files("java", "text"),
        symbols=[
            {"lang": "java", "tier": "scip", "symbols": 40, "last_at": "", "exts": []},
            {"lang": "text", "tier": "scip", "symbols": 12, "last_at": "", "exts": [".scala"]},
            # parser-tier symbols in a text file are no compiler tier
            {"lang": "text", "tier": "treesitter", "symbols": 2, "last_at": "", "exts": [".dart"]},
        ],
        text_exts=[{"ext": ".scala", "files": 5}, {"ext": ".dart", "files": 3}],
    )
    tiers = {row.lang: row.tier for row in out.languages}
    assert (tiers["java"], tiers["text"]) == ("compiler", "text_search_only")
    assert [(t.name, t.tier) for t in out.text_languages] == [
        ("Scala (not re-read yet)", "compiler"),
        ("Dart", "text_search_only"),
    ]


@pytest.mark.asyncio
async def test_a_lane_language_s_text_rows_are_named_not_re_read_yet_once_it_parses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text_exts = [
        {"ext": ".cs", "files": 7},
        {"ext": ".kt", "files": 3},
        {"ext": ".kts", "files": 1},
        {"ext": ".swift", "files": 3},
        {"ext": ".scala", "files": 1},
        {"ext": ".sc", "files": 1},
        {"ext": ".dart", "files": 2},
    ]
    # this build reads C#, Kotlin, Swift and Scala: their text rows predate the lanes, and
    # the step re-reads them; it has no Dart lane, so the Dart files are a text-only
    # language like any other
    out = await _coverage_with(monkeypatch, text_exts=text_exts)
    csharp, kotlin, swift, dart, scala = out.text_languages
    assert (csharp.name, csharp.extensions, csharp.files) == ("C# (not re-read yet)", [".cs"], 7)
    assert csharp.next_step == (
        "loom code backfill --org clickhouse --namespace code-clickhouse --languages csharp --embed"
    )
    assert (kotlin.name, kotlin.extensions, kotlin.files) == (
        "Kotlin (not re-read yet)",
        [".kt", ".kts"],
        4,
    )
    assert kotlin.next_step.endswith("--languages kotlin --embed")
    assert (swift.name, swift.files) == ("Swift (not re-read yet)", 3)
    assert swift.next_step.endswith("--languages swift --embed")
    assert (scala.name, scala.extensions, scala.files) == (
        "Scala (not re-read yet)",
        [".scala", ".sc"],
        2,
    )
    assert scala.next_step.endswith("--languages scala --embed")
    assert (dart.name, dart.files, dart.next_step) == ("Dart", 2, "")


@pytest.mark.asyncio
async def test_published_row_without_text_exts_is_recomputed() -> None:
    """A row an older build published lacks `text_exts`: it is stale, so the reader computes
    once and publishes a row that carries them."""
    published: list[str] = []

    class _Repo(_FakeRepo):
        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            published.append(value)

    repo = _Repo()
    state = dict(_STATE)
    fp = cr.counts_fingerprint(state)
    cov = await repo.coverage("o", "n")
    row = {"value": json.dumps({"cov": cov, "gaps": {}}), "detail": fp}
    assert cr.parse_shared_coverage(row, fp) is not None
    del cov["text_exts"]
    old = {"value": json.dumps({"cov": cov, "gaps": {}}), "detail": fp}
    assert cr.parse_shared_coverage(old, fp) is None
    state["coverage"] = old
    got, _ = await index_status._coverage_cached(repo, "o", "n", state)
    assert got["text_exts"] == [] and len(published) == 1
    assert cr.parse_shared_coverage({"value": published[0], "detail": fp}, fp) is not None


def test_gaps_from_counts_handles_empty_namespace() -> None:
    from server.code.api.models_status import CodeCoverageGaps

    g = index_status.gaps_from_counts(CodeCoverageGaps, {})
    assert g.functions_scanned == 0 and g.uncalled_share == 0.0 and g.no_symbols_share == 0.0


@pytest.mark.asyncio
async def test_refresh_writes_last_refresh_breadcrumb(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.api.models_ingest import CodeRefreshInput
    from server.code.app.index import ingest_pass as worker_mod
    from server.code.app.index.pass_budget import CodeIngestResult

    written: list[tuple[str, str, str]] = []

    class _R:
        async def get_state(self, org, ns, key):
            return "h"

        async def set_state(self, org, ns, key, value, detail=""):
            written.append((ns, key, detail))

    async def _pass(org: str = "", namespace: str = "") -> CodeIngestResult:
        return CodeIngestResult()

    async def _no_lease(org: str, ns: str) -> None:
        return None

    async def _no_links(org: str, ns: str, by: float) -> None:
        return None

    monkeypatch.setattr(refresh_mod, "CodeRepo", _R)
    monkeypatch.setattr(refresh_mod, "_settle_links", _no_links)
    monkeypatch.setattr(refresh_mod, "_take_lease", _no_lease)
    monkeypatch.setattr(worker_mod, "run_pass", _pass)
    out = await refresh_mod.handle_code_refresh(
        CodeRefreshInput(agent="ci-bot", expected_head="d" * 40, wait=True)
    )
    assert out.triggered
    assert written == [
        ("code-clickhouse", "last_refresh_at", f"agent=ci-bot expected_head={'d' * 12}")
    ]


class _FakeCH:
    def __init__(self, existing: bool):
        self.existing = existing
        self.inserted: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        return {"namespace": params["ns"]} if self.existing else None

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserted.extend(rows)


@pytest.mark.asyncio
async def test_registry_inserts_code_kind_row_once() -> None:
    reg_mod.reset_for_tests()
    cfg = RepoConfig(
        org="clickhouse",
        namespace="code-clickhouse",
        repo="ClickHouse/ClickHouse",
        git_dir="x",
        git_remote="r",
        git_branch="master",
        path_prefixes=("src/",),
        github_token="",
    )
    ch = _FakeCH(existing=False)
    assert await reg_mod.ensure_registered(cfg, ch=ch) is True
    row = ch.inserted[0]
    assert row["kind"] == "code" and row["visibility"] == "private"
    assert row["active"] is True and "ClickHouse/ClickHouse @ master" in row["description"]
    # second call is a no-op without touching CH
    assert await reg_mod.ensure_registered(cfg, ch=_FakeCH(existing=False)) is False


@pytest.mark.asyncio
async def test_registry_registers_public_when_org_readable() -> None:
    reg_mod.reset_for_tests()
    cfg = RepoConfig(
        org="clickhouse",
        namespace="code-clickhouse",
        repo="r",
        git_dir="x",
        git_remote="r",
        git_branch="master",
        path_prefixes=(),
        github_token="",
        org_readable=True,
    )
    ch = _FakeCH(existing=False)
    assert await reg_mod.ensure_registered(cfg, ch=ch) is True
    # The directory row never widens reads; org_readable is a
    # config rule authz applies on its own, and the row stays private.
    assert ch.inserted[0]["visibility"] == "private"


def test_repos_json_org_readable_override(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.domain.index.repos import configured_repos

    monkeypatch.setattr(settings, "code_org_readable", True)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        '[{"namespace": "code-clickhouse"}, {"namespace": "code-secret", "org_readable": false}]',
    )
    by_ns = {c.namespace: c for c in configured_repos()}
    assert by_ns["code-clickhouse"].org_readable is True  # inherits the setting
    assert by_ns["code-secret"].org_readable is False  # explicit per-entry opt-out


@pytest.mark.asyncio
async def test_registry_never_rewrites_existing_row() -> None:
    reg_mod.reset_for_tests()
    cfg = RepoConfig(
        org="clickhouse",
        namespace="code-clickhouse",
        repo="r",
        git_dir="x",
        git_remote="r",
        git_branch="master",
        path_prefixes=(),
        github_token="",
    )
    ch = _FakeCH(existing=True)
    assert await reg_mod.ensure_registered(cfg, ch=ch) is False
    assert ch.inserted == []


def test_namespace_register_input_kind_defaults_to_preserve() -> None:
    from server.identity.api.models import NamespaceRegisterInput

    inp = NamespaceRegisterInput(org="o", namespace="n", owner_email="e")
    assert inp.kind is None  # handler keeps existing kind / 'memory' for fresh rows
    assert (
        NamespaceRegisterInput(org="o", namespace="n", owner_email="e", kind="code").kind == "code"
    )


@pytest.mark.asyncio
async def test_index_status_reads_worker_passes_from_the_ledger_not_this_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The web container never runs a worker, so its process-local registry
    says "never" for every code_* worker; the ledger (`loom.worker_status`)
    is what the workers container writes and is what the status reports."""
    from server.code.api.models_status import CodeIndexStatusInput

    async def _ledger(days: int = 14):
        return {
            "code_pr_history": {
                "last_run_at": "2026-09-18T06:27:52+00:00",
                "last_duration_ms": 4120,
                "consecutive_failures": 0,
                "total_runs": 99,
                "last_error_kind": "",
            }
        }

    monkeypatch.setattr(index_status, "_worker_passes_from_ledger", _ledger)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    w = out.workers.get("code_pr_history")
    assert w is not None and w.last_run_at.startswith("2026-09-18T06:27") and w.total_runs == 99
    assert (
        w.last_duration_ms == 4120 and w.interval_seconds > 0
    )  # interval still from the registry meta


@pytest.mark.asyncio
async def test_a_failed_worker_pass_shows_a_viewer_its_kind_not_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code workers run for every org, so a viewer's status reads the ledger's error
    class (or this replica's `caller_text`), never the error's text."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.workers.status import get_registry, record_pass

    text = "Code: 210. Connection refused (ch-internal-7:9440) SELECT * FROM loom.memory"

    class _Ledger:
        """Answers the pass summary with what its columns select, the error's text too."""

        sql = ""

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            _Ledger.sql = sql
            row = {
                "worker": "code_pr_history",
                "last_error": f"RuntimeError: {text}",
                "last_error_class": "RuntimeError",
                "last_status": "failed",
                "consecutive_failures": 1,
                "total_runs": 2,
            }
            selected = {"worker", "last_status", "consecutive_failures", "total_runs"}
            selected |= {c for c in ("last_error", "last_error_class") if f"AS {c}," in sql}
            return [{k: v for k, v in row.items() if k in selected}]

    import server.core.ch as ch_mod

    index_status._ledger_passes_cache.clear()
    monkeypatch.setattr(ch_mod, "get_client", lambda: _Ledger())
    try:
        out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    finally:
        index_status._ledger_passes_cache.clear()
    assert out.workers["code_pr_history"].last_error == "RuntimeError"
    assert "AS last_error_class," in _Ledger.sql and "AS last_error," not in _Ledger.sql
    assert "Index workers reporting errors: code_pr_history." not in out.quality_warnings

    async def _none(days: int = 14):
        return {}

    monkeypatch.setattr(index_status, "_worker_passes_from_ledger", _none)
    with pytest.raises(RuntimeError), record_pass("code_pr_history"):
        raise RuntimeError(text)
    try:
        out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    finally:
        get_registry().reset()
    assert out.workers["code_pr_history"].last_error == "RuntimeError"


@pytest.mark.asyncio
async def test_index_status_falls_back_to_the_registry_when_the_ledger_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    async def _ledger(days: int = 14):
        return {}

    monkeypatch.setattr(index_status, "_worker_passes_from_ledger", _ledger)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert (
        "code_pr_history" in out.workers
    )  # rendered from the registry meta, last_run_at empty here


@pytest.mark.asyncio
async def test_a_worker_that_waits_for_an_llm_reads_off_under_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every pass of code_summary is LLM work: under none the supervisor runs none, and the
    # status says so as workers.status does.
    from server.code.api.models_status import CodeIndexStatusInput
    from server.settings import settings

    async def _ledger(days: int = 14):
        return {}

    monkeypatch.setattr(index_status, "_worker_passes_from_ledger", _ledger)
    monkeypatch.setattr(settings, "code_summary_enabled", True)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    with_llm = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert with_llm.workers["code_summary"].enabled is True
    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(settings, "llm_model", "")
    index_status.reset_repo_status_cache()  # a status is cached for its TTL
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert out.workers["code_summary"].enabled is False
    # The code workers with no LLM work read as they do with one.
    others = {n: w.enabled for n, w in out.workers.items() if n != "code_summary"}
    assert others == {n: w.enabled for n, w in with_llm.workers.items() if n != "code_summary"}


@pytest.mark.asyncio
async def test_a_commit_question_gets_the_compact_answer_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A poller asking about one commit gets identity,
    watermarks, lags, tiers and commit_coverage — not the 99 KB `state` dump
    or the op catalogue. `brief=False` restores them; no `commit` = unchanged."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index import commit_coverage as cc

    async def _cov(
        git_dir, commit, head, tiers, paths=None, gap="", unfinished=False, unread=False
    ):
        assert not (unfinished or unread)  # an entry this deployment indexes ships nothing
        return {
            "commit": commit,
            "in_mirror": True,
            "fast": True,
            "tiers": [],
            "ready": True,
            "waiting_on": [],
        }

    monkeypatch.setattr(cc, "commit_coverage", _cov)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput(commit="a" * 40))
    assert out.commit_coverage is not None and out.commit_coverage.ready
    assert out.state == {} and out.ops == [] and out.request_fields == {} and out.workers == {}
    assert out.namespace == "code-clickhouse" and out.fast_tier_lag == 2  # the watermark facts stay
    full = await index_status.handle_code_index_status(
        CodeIndexStatusInput(commit="a" * 40, brief=False)
    )
    assert full.state and full.ops
    plain = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert plain.commit_coverage is None and plain.state and plain.ops


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["dependents_owed", "dependents_pending", "dependents_scans"])
async def test_status_warns_until_dependent_repairs_finish(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    from server.code.api.models_status import CodeIndexStatusInput

    detail = json.dumps({"since": 12, "scans": [["imports", ["target"], "last.ts"]]})
    monkeypatch.setitem(_STATE, key, {"value": "1", "detail": detail})
    pending = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert any("Dependent files" in warning for warning in pending.quality_warnings)
    if key == "dependents_scans":
        assert json.loads(pending.state[key]["detail"]) == {"since": 12}
    index_status.reset_repo_status_cache()
    monkeypatch.setitem(_STATE, key, {"value": "0", "detail": ""})
    settled = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert not any("Dependent files" in warning for warning in settled.quality_warnings)


@pytest.mark.asyncio
async def test_status_names_a_full_repair_queue_the_commits_wait_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index.dependents import ScanQueueFull
    from server.code.domain.index import tier_health
    from server.core.errors import caller_text

    at = datetime(2026, 9, 8, 10, tzinfo=UTC)
    full = tier_health.failed(
        None, "ingest", f"commit {'c' * 12}: {caller_text(ScanQueueFull(19, 57))}", at
    )
    key = tier_health.state_key("ingest")
    monkeypatch.setitem(_STATE, key, {"value": full.to_json(), "detail": full.kind})
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    (row,) = [t for t in out.tier_health if t.tier == "ingest"]
    assert row.kind == "dependents_backlog"
    assert row.error_line == f"commit {'c' * 12}: ScanQueueFull"
    assert "LOOM_CODE_INGEST_DEPENDENTS_DRAIN_PER_PASS" in row.fix
    assert any(w.startswith("The dependents repair queue is full") for w in out.quality_warnings)

    index_status.reset_repo_status_cache()
    other = tier_health.failed(None, "ingest", f"commit {'c' * 12}: ValueError", at)
    monkeypatch.setitem(_STATE, key, {"value": other.to_json(), "detail": other.kind})
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert not any("repair queue is full" in w for w in out.quality_warnings)


@pytest.mark.asyncio
async def test_status_says_the_rechunk_waits_behind_an_owed_dependents_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the entry's rows are at a moved extractor stamp and a dependents step is owed,
    the status says the re-chunk is paused behind the step, with the lookups its checkpoint
    saved of those it listed. The step runs at the record's revision, or at the indexed head
    for a record without one. Another step's checkpoint, or one an earlier build wrote,
    counts neither. Once the step is done, or with the rows at this build's stamps, the
    status says nothing."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app.index.dependents import DEPENDENTS_SCANS_KEY, OWED_KEY, _step_name
    from server.code.domain.extract.extractor_stamp import language_stamps, stage_stamps
    from server.code.domain.index.state import language_stamp_key, stage_stamp_key

    async def paused() -> list[str]:
        index_status.reset_repo_status_cache()
        out = await index_status.handle_code_index_status(CodeIndexStatusInput())
        return [w for w in out.quality_warnings if "re-chunk is paused" in w]

    def scans(resume: list[Any]) -> None:
        detail = json.dumps({"since": 12, "scans": [], "resume": resume})
        monkeypatch.setitem(_STATE, DEPENDENTS_SCANS_KEY, {"value": "1", "detail": detail})

    monkeypatch.setattr(settings, "code_extractor_rechunk_enabled", True)
    paths = {"src/a.cpp": [["f", "id"]]}
    owed = {"value": "1", "detail": json.dumps({"paths": paths})}
    monkeypatch.setitem(_STATE, OWED_KEY, owed)
    scans([_step_name("a" * 40, paths), ["0" * 32] * 12, 47])  # at the indexed head
    assert await paused() == [
        "The extractor re-chunk is paused behind the owed dependents step (12 of 47 lookups "
        "saved): files keep the previous extractor's rows until the step completes, and the "
        "re-chunk then goes on from where it stopped."
    ]
    revised = {"value": "1", "detail": json.dumps({"paths": paths, "sha": "b" * 40})}
    monkeypatch.setitem(_STATE, OWED_KEY, revised)
    scans([_step_name("b" * 40, paths), ["0" * 32] * 3, 5])
    (note,) = await paused()
    assert "(3 of 5 lookups saved)" in note
    for other in (["s" * 64, ["0" * 32] * 12, 47], ["f" * 64, 3]):  # another step, N-1
        scans(other)
        (note,) = await paused()
        assert note.startswith("The extractor re-chunk is paused behind the owed dependents step:")
    monkeypatch.delitem(_STATE, OWED_KEY)
    assert await paused() == []
    monkeypatch.setitem(_STATE, OWED_KEY, owed)
    for stage, stamp in stage_stamps().items():
        monkeypatch.setitem(_STATE, stage_stamp_key(stage), {"value": stamp, "detail": ""})
    for family, stamp in language_stamps().items():
        monkeypatch.setitem(_STATE, language_stamp_key(family), {"value": stamp, "detail": ""})
    assert await paused() == []
