import os
import unittest
from http.client import IncompleteRead
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from tooling_failure_issues import (
    BOT,
    REPO,
    collect_failures,
    main,
    report,
    select_workflows,
    shared_results,
)


def run(
    number: int,
    *,
    conclusion: str | None = "failure",
    status: str = "completed",
    event: str = "push",
    repository: str = REPO,
    branch: str = "main",
) -> dict:
    return {
        "id": number,
        "created_at": f"2026-01-{number:02d}T00:00:00Z",
        "head_repository": {"full_name": repository},
        "head_branch": branch,
        "event": event,
        "conclusion": conclusion,
        "status": status,
        "raw_error": "information from the check output",
    }


def fake_api(
    runs: list[dict],
    issues: list[dict] | None = None,
    jobs: list[dict] | dict[int, list[dict]] | None = None,
) -> Mock:
    def request(path: str, *, payload: dict | None = None) -> dict | list:
        if payload is not None:
            assert path == "issues"
            assert issues is not None
            issues.append({**payload, "state": "open", "user": {"login": BOT}})
            return {"number": 1}
        if "/jobs?" in path:
            if isinstance(jobs, dict):
                return {"jobs": jobs.get(int(path.split("/")[2]), [])}
            return {"jobs": jobs or []}
        if path.startswith("issues?"):
            return issues or []
        if "missing.yml" in path:
            raise HTTPError(path, 404, "Not found", None, None)
        assert path.startswith("actions/workflows/") and "/runs?" in path
        params = parse_qs(urlsplit(path).query)
        assert params["branch"] == ["main"] and params["status"] == ["completed"]
        # Newest first, with one-based pages.
        rows = [
            row
            for row in runs
            if row["event"] == params["event"][0] and row["status"] == params["status"][0]
        ]
        rows.sort(key=lambda row: row["created_at"], reverse=True)
        size = int(params["per_page"][0])
        offset = (int(params.get("page", ["1"])[0]) - 1) * size
        return {"workflow_runs": rows[offset : offset + size]}

    return Mock(side_effect=request)


MAIN_ENV = {"GITHUB_REPOSITORY": REPO, "GITHUB_REF": "refs/heads/main"}


def report_failures(api: Mock, workflows: list[str]) -> int:
    created, failed = report(api, collect_failures(api, workflows))
    assert not failed
    return created


class ToolingIssuesTests(unittest.TestCase):
    def test_scheduled_sweep_uses_only_workflow_metadata_and_issue_history(self) -> None:
        issues: list[dict] = []
        api = fake_api([run(2)], issues)
        with (
            patch.dict(os.environ, MAIN_ENV),
            patch("tooling_failure_issues.github_api", api),
        ):
            main()
        self.assertTrue(issues)
        for call in api.call_args_list:
            endpoint = urlsplit(call.args[0]).path
            self.assertTrue(
                endpoint == "issues"
                or endpoint.startswith("actions/workflows/")
                and endpoint.endswith("/runs")
                or endpoint.startswith("actions/runs/")
                and endpoint.endswith("/jobs"),
                endpoint,
            )
        self.assertFalse(any("raw_error" in issue["body"] for issue in issues))

    def test_main_refuses_other_repositories_and_refs_before_any_api_access(self) -> None:
        for repository, ref in (("fork/loom", "refs/heads/main"), (REPO, "refs/pull/1/merge")):
            with (
                self.subTest(repository=repository, ref=ref),
                patch.dict(os.environ, {"GITHUB_REPOSITORY": repository, "GITHUB_REF": ref}),
                patch("tooling_failure_issues.github_api") as api,
                self.assertRaisesRegex(SystemExit, "default branch of the owning repository"),
            ):
                main()
            api.assert_not_called()

    def test_does_not_create_an_issue_for_an_old_failure(self) -> None:
        api = fake_api([run(2), run(3, event="schedule", conclusion="success")])
        self.assertEqual(report_failures(api, ["external-links.yml"]), 0)
        self.assertFalse(any("payload" in call.kwargs for call in api.call_args_list))

    def test_running_workflow_does_not_hide_a_completed_failure(self) -> None:
        issues: list[dict] = []
        api = fake_api([run(2), run(3, status="in_progress", conclusion=None)], issues)
        self.assertEqual(report_failures(api, ["external-links.yml"]), 1)
        self.assertIn("/actions/runs/2", issues[0]["body"])

    def test_sweep_reports_other_findings_after_a_workflow_lookup_failure(self) -> None:
        issues: list[dict] = []
        api = fake_api([run(2)], issues)

        def request(path: str, *, payload: dict | None = None) -> dict | list:
            if "/jobs?" in path:
                raise HTTPError(path, 503, "Service unavailable", None, None)
            return api(path, payload=payload)

        with (
            patch.dict(os.environ, MAIN_ENV),
            patch("tooling_failure_issues.github_api", request),
            patch(
                "tooling_failure_issues.select_workflows",
                return_value=["external-links.yml", "http-contract.yml", "go-api.yml"],
            ),
            self.assertRaisesRegex(SystemExit, r"http-contract[.]yml"),
        ):
            main()

        self.assertEqual(len(issues), 2)
        self.assertTrue(any("external-links" in issue["title"] for issue in issues))
        self.assertTrue(any("go-api" in issue["title"] for issue in issues))

    def test_one_failed_issue_create_does_not_skip_other_findings(self) -> None:
        issues: list[dict] = []
        api = fake_api([run(2)], issues)
        findings = collect_failures(api, ["external-links.yml", "go-api.yml"])

        def request(path: str, *, payload: dict | None = None) -> dict | list:
            if payload is not None and payload["title"].startswith("[tooling-ci:external-links]"):
                raise IncompleteRead(b"")
            return api(path, payload=payload)

        self.assertEqual(
            report(request, findings), (1, ["external-links issue creation (IncompleteRead)"])
        )
        self.assertEqual(len(issues), 1)
        self.assertTrue(issues[0]["title"].startswith("[tooling-ci:go-api]"))

    def test_lookup_budget_leaves_time_to_report_collected_findings(self) -> None:
        issues: list[dict] = []
        api = fake_api([run(2)], issues)
        with (
            patch.dict(os.environ, MAIN_ENV),
            patch("tooling_failure_issues.github_api", api),
            patch(
                "tooling_failure_issues.select_workflows",
                return_value=["external-links.yml", "http-contract.yml"],
            ),
            patch("tooling_failure_issues.time.time", return_value=0),
            patch("tooling_failure_issues.time.monotonic", side_effect=[0, 1, 2, 3, 120, 121]),
            self.assertRaisesRegex(SystemExit, r"http-contract[.]yml [(]TimeoutError[)]"),
        ):
            main()
        self.assertEqual(len(issues), 1)
        self.assertTrue(issues[0]["title"].startswith("[tooling-ci:external-links]"))
        self.assertFalse(any("http-contract.yml" in call.args[0] for call in api.call_args_list))

    def test_report_creates_one_issue_and_never_copies_run_content(self) -> None:
        issues: list[dict] = []
        api = fake_api([run(2), run(3, repository="fork/loom")], issues)
        self.assertEqual(report_failures(api, ["external-links.yml"]), 1)
        self.assertEqual(report_failures(api, ["external-links.yml"]), 0)
        self.assertEqual(len(issues), 1)
        body = issues[0]["body"]
        self.assertIn("https://github.com/ClickHouse/loom/actions/runs/2", body)
        self.assertNotIn("information from the check output", body)

    def test_same_run_does_not_recreate_a_closed_decision(self) -> None:
        issues = [
            {
                "body": "<!-- loom-tooling-failure:v1 external-links 2 -->",
                "state": "closed",
                "user": {"login": BOT},
            }
        ]
        api = fake_api([run(2)], issues)
        self.assertEqual(report_failures(api, ["external-links.yml"]), 0)
        self.assertEqual(report_failures(fake_api([run(3)], issues), ["external-links.yml"]), 1)

    def test_the_default_branch_can_be_missing_an_unmerged_workflow(self) -> None:
        api = fake_api([])
        self.assertEqual(report_failures(api, ["missing.yml"]), 0)

    def test_contributor_and_contract_workflows_can_report_failures(self) -> None:
        workflows = select_workflows()
        for path in ("contributor-lab", "http-contract", "identity-testing", "zizmor"):
            with self.subTest(path=path):
                self.assertIn(f"{path}.yml", workflows)

    def test_dedicated_publisher_owns_the_issue_when_it_succeeds(self) -> None:
        issues: list[dict] = []
        publisher = {"name": "Record trusted HTTP contract failures", "conclusion": "success"}
        api = fake_api([run(2)], issues, jobs=[publisher])
        self.assertEqual(report_failures(api, ["http-contract.yml"]), 0)
        self.assertEqual(issues, [])
        publisher["conclusion"] = "skipped"
        self.assertEqual(report_failures(api, ["http-contract.yml"]), 1)
        self.assertEqual(
            issues[0]["title"], "[tooling-ci:http-contract] HTTP schema contract failed on main"
        )

    def test_a_skipped_shared_job_does_not_hide_its_last_result(self) -> None:
        runs = [run(2), run(3, conclusion="success")]
        name = "typescript sdk (generated types in sync, lint, tsc, vitest, dist)"
        outcomes = {
            2: [{"name": name, "conclusion": "failure"}],
            3: [{"name": name, "conclusion": "skipped"}],
        }
        findings = collect_failures(fake_api(runs, jobs=outcomes), ["ci.yml"])
        self.assertEqual(findings["typescript-sdk"].source_id, 2)
        outcomes[3][0]["conclusion"] = "success"
        self.assertNotIn(
            "typescript-sdk", collect_failures(fake_api(runs, jobs=outcomes), ["ci.yml"])
        )

    def test_cancelled_runs_ahead_of_a_failure_do_not_hide_it(self) -> None:
        # A main push waiting behind a running ci.yml run is cancelled by the next one.
        runs = [run(1), *(run(n, conclusion="cancelled") for n in range(2, 12))]
        outcomes = {1: [{"name": "pytest unit part 1", "conclusion": "failure"}]}
        api = fake_api(runs, jobs=outcomes)
        findings = collect_failures(api, ["ci.yml"])
        self.assertEqual(findings["python-unit"].source_id, 1)
        jobs_read = [c.args[0] for c in api.call_args_list if "/jobs?" in c.args[0]]
        self.assertEqual(jobs_read, ["actions/runs/1/jobs?filter=latest&per_page=100&page=1"])

    def test_a_cancelled_newest_run_does_not_hide_a_dedicated_workflow_failure(self) -> None:
        runs = [run(2), run(3, conclusion="cancelled")]
        findings = collect_failures(fake_api(runs), ["external-links.yml"])
        self.assertEqual(findings["external-links"].source_id, 2)

    def test_sweep_reads_past_full_pages_of_cancelled_pushes(self) -> None:
        runs = [run(1), *(run(2, conclusion="cancelled") for _ in range(250))]
        api = fake_api(runs, jobs={1: [{"name": "pytest unit part 1", "conclusion": "failure"}]})
        findings = collect_failures(api, ["ci.yml"])
        self.assertEqual(findings["python-unit"].source_id, 1)
        self.assertEqual(sum("/jobs?" in c.args[0] for c in api.call_args_list), 1)

    def test_newer_schedule_supersedes_failure_behind_cancelled_pushes(self) -> None:
        runs = [run(1), *(run(2, conclusion="cancelled") for _ in range(50))]
        runs.append(run(3, event="schedule", conclusion="success"))
        self.assertFalse(collect_failures(fake_api(runs), ["scorecard.yml"]))

    def test_a_full_page_with_no_finished_run_fails_the_sweep(self) -> None:
        runs = [run(n, conclusion="cancelled") for n in range(1, 51)]
        with self.assertRaises(ValueError):
            collect_failures(fake_api(runs), ["ci.yml"])

    def test_shared_ci_only_reports_current_job_groups(self) -> None:
        jobs = [
            {"name": "pytest integration part 3 of 20", "conclusion": "failure"},
            {"name": "pytest unit part 1", "conclusion": "failure"},
            {"name": "pytest unit part 2", "conclusion": "failure"},
            {
                "name": "typescript sdk (generated types in sync, lint, tsc, vitest, dist)",
                "conclusion": "timed_out",
            },
            {
                "name": "python sdk wheel (py 3.12)",
                "conclusion": "failure",
            },
        ]
        self.assertEqual(
            {key for (key, _), failed in shared_results("ci.yml", iter(jobs)).items() if failed},
            {"python-unit", "typescript-sdk", "python-sdk-wheel"},
        )
