"""The GitHub Actions template integrations/ontology-ci/loom-ontology.yml and its render.py.

Three parts. The static tests read the template: pinned actions, permissions, the one job
that names the environment, where each token reaches, the concurrency groups, event values
through `env`, `--prune` only beside `--base`. The render tests call render.py with a fixed
clock: the comment template, escaping, the row cap, the resolution lines. The scenario
tests run each job's bash steps as GitHub would after its checkouts: against a bare origin,
in a fresh clone per run, with the real `python -m loom` CLI from sdk/python, a stub `gh`
(tests/unit/_gh_stub.py) and a stub Loom server that plans each term's description three
ways, as namespace.plan_ontology does a field. The step's environment is the template's
own, `${{ }}` expressions filled with test values.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CI = ROOT / "integrations" / "ontology-ci"
TEMPLATE = CI / "loom-ontology.yml"
FETCH = CI / "fetch.sh"
GH_STUB = Path(__file__).with_name("_gh_stub.py")

TEXT = TEMPLATE.read_text()
WORKFLOW: dict[Any, Any] = yaml.safe_load(TEXT)
ON = WORKFLOW[True]  # YAML 1.1 reads the key `on` as true
JOBS = WORKFLOW["jobs"]

_spec = importlib.util.spec_from_file_location("ontology_ci_render", CI / "render.py")
assert _spec and _spec.loader
render = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = render  # dataclasses read the module of a class
_spec.loader.exec_module(render)

REPO = "acme/shop"
NAMESPACE = "billing"
SOURCE = f"{REPO}:ontology.yaml"
VIEWER = "loom-viewer-token"
ADMIN = "loom-admin-token"
ACTIONS_BOT = "github-actions[bot]"
PERSON = {"name": "Dev", "email": "dev@example.com"}
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
RUN_URL = f"https://github.com/{REPO}/actions/runs/7"
# What a person sets in the copied template before the first run.
CONFIGURED = {"LOOM_REF": "ab" * 20, "LOOM_VERSION": "1.5.0", "LOOM_NAMESPACE": NAMESPACE}


def steps_of(job: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = JOBS[job]["steps"]
    return steps


def step_named(job: str, name: str) -> dict[str, Any]:
    return next(step for step in steps_of(job) if step.get("name") == name)


def scripts() -> list[str]:
    return [step["run"] for job in JOBS for step in steps_of(job) if "run" in step]


def bash(script: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """`script` as GitHub runs a `shell: bash` step."""
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=300,
    )


# --- the static template -----------------------------------------------------------------


def test_actions_pinned_to_sha() -> None:
    uses = re.findall(r"^\s*(?:- )?uses: (\S+)(.*)$", TEXT, re.MULTILINE)
    assert {ref.split("@")[0] for ref, _ in uses} == {"actions/checkout"}
    for ref, comment in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
        assert re.fullmatch(r" # v\d+\.\d+\.\d+", comment), (ref, comment)


def test_triggers() -> None:
    """Every pull request event plans, a title-only edit too, with no paths or branches
    filter: branch protection reads a skipped latest run as passing, and a required check
    that never runs waits forever. A merge queue's merge group runs the workflow, so the
    required check reports on its commit, and both jobs skip there. A closed or merged pull
    request's `edited` event plans nothing."""
    assert "pull_request_target" not in TEXT
    assert set(ON) == {"pull_request", "merge_group", "push", "workflow_dispatch"}
    assert ON["pull_request"] == {"types": ["opened", "synchronize", "reopened", "edited"]}
    assert ON["merge_group"] is None  # every merge group event: checks_requested
    assert ON["push"] == {"branches": ["main"]}
    assert set(ON["workflow_dispatch"]["inputs"]) == {"take_file", "keep_loom"}
    assert JOBS["plan"]["if"] == (
        "github.event_name == 'pull_request' && github.event.pull_request.state == 'open'"
    )


def test_job_level_permissions_only() -> None:
    assert WORKFLOW["permissions"] == {}
    assert {job: spec["permissions"] for job, spec in JOBS.items()} == {
        "plan": {"contents": "read", "pull-requests": "write"},
        "apply": {"contents": "read", "pull-requests": "write"},
    }


def test_only_apply_names_the_environment(tmp_path: Path) -> None:
    """The admin token lives in the loom-ontology environment, which only the default
    branch's apply job enters."""
    assert [job for job, spec in JOBS.items() if "environment" in spec] == ["apply"]
    assert JOBS["apply"]["environment"] == "loom-ontology"
    assert " ".join(JOBS["apply"]["if"].split()) == (
        "(github.event_name == 'push' || github.event_name == 'workflow_dispatch') && "
        "github.ref_name == github.event.repository.default_branch"
    )
    first = steps_of("apply")[0]
    assert first["name"] == "require-default-branch"
    for ref, code in (("refs/heads/main", 0), ("refs/heads/feature", 1), ("refs/pull/3/merge", 1)):
        result = bash(first["run"], {"GITHUB_REF": ref, "DEFAULT_BRANCH": "main"}, tmp_path)
        assert result.returncode == code, (ref, result.stdout)


def test_tokens_reach_one_step_each() -> None:
    """The admin token reaches the apply step alone; the viewer token the plan step alone,
    which runs only when the gate says so."""
    assert "LOOM_ADMIN_TOKEN" not in yaml.safe_dump(JOBS["plan"])
    assert "LOOM_VIEWER_TOKEN" not in yaml.safe_dump(JOBS["apply"])
    for scope in (WORKFLOW, *JOBS.values()):
        assert "LOOM_API_KEY" not in scope.get("env", {})
    holders = {
        (job, step["name"]): step["env"]["LOOM_API_KEY"]
        for job in JOBS
        for step in steps_of(job)
        if "LOOM_API_KEY" in step.get("env", {})
    }
    assert holders == {
        ("plan", "plan"): "${{ secrets.LOOM_VIEWER_TOKEN }}",
        ("apply", "apply"): "${{ secrets.LOOM_ADMIN_TOKEN }}",
    }
    assert step_named("plan", "plan")["if"] == "steps.gate.outputs.plan == 'true'"


def test_concurrency_groups() -> None:
    """A pull request's newest event cancels its older plan; a run with no pull request,
    such as a merge group's, has a group of its own, so no other run cancels its skipped
    required check. Applies wait one at a time in one group: a group spans one repository,
    which holds one copy of the template. A run whose apply skips, by the same condition as
    its `if:`, has a group of its own, so it never cancels a waiting apply."""
    assert JOBS["plan"]["concurrency"] == {
        "group": "ontology-pr-${{ github.event.number || github.run_id }}",
        "cancel-in-progress": True,
    }
    applies = " ".join(JOBS["apply"]["if"].split())
    own = "format('ontology-apply-{0}', github.run_id)"
    group = " ".join(JOBS["apply"]["concurrency"]["group"].split())
    assert group == f"${{{{ {applies} && 'ontology-apply' || {own} }}}}"
    assert JOBS["apply"]["concurrency"]["cancel-in-progress"] is False


def test_event_values_through_env() -> None:
    """The pull request body and the dispatch inputs reach a script only as variables; no
    step reads which fields an edit changed, so a title-only edit plans as any event."""
    for script in scripts():
        assert "${{" not in script, script[:80]
    assert "github.event.changes" not in TEXT


def test_every_python_call_keeps_the_checkout_off_sys_path() -> None:
    """The working directory is the repository's checkout: `python -m` and `python script`
    without -P would import a `json.py` or a `loom/` merged there, beside a token."""
    shell = [*scripts(), FETCH.read_text()]
    calls = [call for script in shell for call in re.findall(r"\bpython3? +\S+", script)]
    assert len(calls) == 12
    assert [call for call in calls if not call.endswith(" -P")] == []


def test_the_required_check_s_name_is_unique() -> None:
    """Branch protection matches a required check by its name alone; the instructions
    template has a job `plan` too, which a pull request runs and skips."""
    names = [
        spec.get("name", job)
        for template in (ROOT / "integrations").glob("*/*.yml")
        if "jobs" in (workflow := yaml.safe_load(template.read_text()) or {})
        for job, spec in workflow["jobs"].items()
    ]
    assert names.count(JOBS["plan"]["name"]) == 1
    assert JOBS["plan"]["name"] == "loom-ontology plan"
    assert "add the `loom-ontology plan` check" in (CI / "README.md").read_text()


def test_prune_only_with_base() -> None:
    for script in scripts():
        lines = [line.strip() for line in script.splitlines()]
        for i, line in enumerate(lines):
            if "--prune" in line:
                assert line == 'if [ "$ONTOLOGY_PRUNE" = true ]; then base+=(--prune); fi'
                assert lines[i - 1] == 'base=(--base "$out/base.yaml")'


def test_plan_reads_as_apply_reads() -> None:
    """Both jobs make their git and GitHub reads through fetch.sh, so the plan resolves
    what the apply after the merge will. The commits end at the merge commit's first parent,
    the default branch, for the plan and at the pushed commit for the apply."""
    steps = {job: step_named(job, job)["run"] for job in ("plan", "apply")}
    calls = {
        job: [line.strip() for line in script.splitlines() if "$FETCH" in line]
        for job, script in steps.items()
    }
    assert calls == {
        "plan": ['bash "$FETCH" "$out" "$since" HEAD^1'],
        "apply": ['bash "$FETCH" "$out" "$since" "$GITHUB_SHA"'],
    }
    assert [job for job, script in steps.items() if "git log" in script] == []


def test_checkouts() -> None:
    for job in JOBS:
        assert step_named(job, "checkout")["with"] == {
            "fetch-depth": 0,
            "persist-credentials": False,
        }
        assert step_named(job, "checkout-loom")["with"] == {
            "repository": "${{ env.LOOM_REPO }}",
            "ref": "${{ env.LOOM_REF }}",
            "path": ".loom",
            "sparse-checkout": "integrations/ontology-ci",
            "persist-credentials": False,
        }
    assert WORKFLOW["env"]["RENDER"] == ".loom/integrations/ontology-ci/render.py"
    assert WORKFLOW["env"]["FETCH"] == ".loom/integrations/ontology-ci/fetch.sh"


def test_markers_are_render_py_s() -> None:
    assert JOBS["plan"]["env"]["MARKER"] == render.PLAN_MARKER
    assert step_named("apply", "apply")["env"]["MARKER"] == render.APPLY_MARKER


def test_require_config(tmp_path: Path) -> None:
    script = step_named("plan", "require-config")["run"]
    assert step_named("apply", "require-config")["run"] == script
    cases = [
        ({}, 0),
        ({"LOOM_REF": "v1.5.0"}, 2),
        ({"LOOM_VERSION": "1.*"}, 2),
        ({"LOOM_VERSION": ""}, 2),
        ({"LOOM_NAMESPACE": ""}, 2),
        ({"LOOM_BASE_URL": ""}, 2),  # the repository variable is unset
    ]
    for change, code in cases:
        env = {**CONFIGURED, "LOOM_BASE_URL": "https://loom.example.com", **change}
        result = bash(script, env, tmp_path)
        assert result.returncode == code, (change, result.stdout)


# --- render.py ---------------------------------------------------------------------------


def plan_row(name: str, action: str, **fields: Any) -> dict[str, Any]:
    return {"kind": "entity_type", "name": name, "action": action, "sha256": "absent", **fields}


def applied_file(days: int = 2) -> dict[str, Any]:
    at = (NOW - timedelta(days=days)).isoformat()
    return {"source": SOURCE, "commit": "3f2a1c9e4b7d" + "0" * 28, "at": at, "by": "ci-bot"}


@pytest.fixture
def scope(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (
        ("ONTOLOGY_PATH", "ontology.yaml"),
        ("LOOM_NAMESPACE", NAMESPACE),
        ("ONTOLOGY_PRUNE", "false"),
        ("GITHUB_SHA", "0123456789abcdef" * 2 + "01234567"),
    ):
        monkeypatch.setenv(name, value)


TEMPLATE_PLAN = {
    "org": "acme",
    "namespace": NAMESPACE,
    "rows": [
        plan_row(
            "incident",
            "add",
            fields=[
                {
                    "field": "description",
                    "base": None,
                    "loom": None,
                    "file": "An outage customers saw.",
                    "result": "An outage customers saw.",
                    "conflict": False,
                }
            ],
            consequence="Extraction offers it within a minute.",
        ),
        plan_row(
            "customer",
            "conflict",
            cause="changed_in_loom",
            by="ann",
            at=(NOW - timedelta(days=2)).isoformat(),
            fields=[
                {
                    "field": "description",
                    "base": "A paying account.",
                    "loom": "A paying account; billed monthly.",
                    "file": "An account that pays.",
                    "conflict": True,
                }
            ],
            consequence="Choose Loom's or the file's description.",
        ),
        plan_row(
            "deal",
            "change",
            fields=[{"field": "usage_notes", "base": "Amounts in cents.", "file": "In USD."}],
            consequence="Agents read the new notes in new sessions.",
        ),
        plan_row(
            "outage_report_v2",
            "refused",
            fields=[{"field": "aliases", "file": ["outage"]}],
            refusal={
                "reason": "alias_taken",
                "field": "aliases",
                "text": "Not applied: alias outage is already an alias of entity type "
                "outage_report.",
            },
        ),
        *(plan_row(f"same_{n}", "same") for n in range(40)),
    ],
    "expect": [],
}


def test_comment_template(scope: None) -> None:
    done = render.report("plan", TEMPLATE_PLAN, applied_file(), "", NOW)
    assert done.comment(render.PLAN_MARKER, RUN_URL) == (
        "<!-- loom-ontology -->\n"
        "**Loom ontology plan for `billing`: 1 conflict, 1 refused** "
        "(base `3f2a1c9e4b7d`, applied 2 days ago by `ci-bot`)\n\n"
        "| Action | Term | Change | Consequence |\n"
        "|---|---|---|---|\n"
        "| Conflict | `customer` (entity type) | description: base `A paying account.` · "
        "Loom `A paying account; billed monthly.` (`ann`, 2 days ago) · "
        "file `An account that pays.` | Choose Loom\\'s or the file\\'s description\\. |\n"
        "| Refused | `outage_report_v2` (entity type) | aliases: `outage` | Not applied\\: "
        "alias outage is already an alias of entity type outage\\_report\\. |\n"
        "| Add | `incident` (entity type) | — | Extraction offers it within a minute\\. |\n"
        "| Change | `deal` (entity type) | usage notes: base `Amounts in cents.` · "
        "file `In USD.` | Agents read the new notes in new sessions\\. |\n\n"
        "Add 1 · Change 1 · Conflict 1 · Refused 1 · 40 same\n\n"
        "To resolve `customer`, add one line to the pull request body:\n\n"
        "    Loom-Ontology: take-file entity_type/customer\n"
        "    Loom-Ontology: keep-loom entity_type/customer\n"
    )


def test_no_base_rows(scope: None) -> None:
    """With no base, a change shows Loom's value and who set it, and the line that keeps it."""
    answer = {
        "namespace": NAMESPACE,
        "rows": [
            plan_row(
                "deal",
                "change",
                by="ann",
                at=(NOW - timedelta(hours=3)).isoformat(),
                fields=[{"field": "usage_notes", "loom": "In cents.", "file": "In USD."}],
                consequence="Agents read the new notes in new sessions.",
            )
        ],
        "first_types": "This is billing's first entity type: extraction starts typing entities.",
    }
    body = render.report("plan", answer, None, "none", NOW).comment(render.PLAN_MARKER, RUN_URL)
    assert body == (
        "<!-- loom-ontology -->\n"
        "**Loom ontology plan for `billing`: 1 change** "
        "(no earlier applied version: every term is compared with Loom as it is)\n\n"
        "This is billing\\'s first entity type\\: extraction starts typing entities\\.\n\n"
        "| Action | Term | Change | Consequence |\n"
        "|---|---|---|---|\n"
        "| Change | `deal` (entity type) | usage notes: file `In USD.` · Loom `In cents.` "
        "(`ann`, 3 hours ago) | Agents read the new notes in new sessions\\. |\n\n"
        "Change 1 · Refused 0 · 0 same\n\n"
        "To keep Loom's value of `deal`, add this line to the pull request body:\n\n"
        "    Loom-Ontology: keep-loom entity_type/deal\n"
    )


def test_a_file_from_another_namespace_plans_with_no_base(
    scope: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loom ignores the base of a file exported from another namespace, so the headline
    says so, and a change shows Loom's value, who set it and the line that keeps it. Loom
    refuses such a file's prune term by term, so no "Prune skipped" line is added."""
    monkeypatch.setenv("ONTOLOGY_PRUNE", "true")
    answer = {
        "namespace": NAMESPACE,
        "scope_mismatch": "This file was exported from acme/sales.",
        "rows": [
            plan_row(
                "deal",
                "change",
                by="ann",
                at=(NOW - timedelta(hours=3)).isoformat(),
                fields=[
                    {"field": "usage_notes", "base": None, "loom": "In cents.", "file": "In USD."}
                ],
                consequence="Agents read the new notes in new sessions.",
            )
        ],
    }
    done = render.report("plan", answer, applied_file(), "", NOW)
    assert done.comment(render.PLAN_MARKER, RUN_URL) == (
        "<!-- loom-ontology -->\n"
        "**Loom ontology plan for `billing`: 1 change** (Loom ignores base `3f2a1c9e4b7d`: "
        "the file was exported from another namespace, so every term is compared with Loom "
        "as it is)\n\n"
        "This file was exported from acme\\/sales\\.\n\n"
        "| Action | Term | Change | Consequence |\n"
        "|---|---|---|---|\n"
        "| Change | `deal` (entity type) | usage notes: file `In USD.` · Loom `In cents.` "
        "(`ann`, 3 hours ago) | Agents read the new notes in new sessions\\. |\n\n"
        "Change 1 · Refused 0 · 0 same\n\n"
        "To keep Loom's value of `deal`, add this line to the pull request body:\n\n"
        "    Loom-Ontology: keep-loom entity_type/deal\n"
    )
    assert done.tail == []


def test_resolution_lines_print_whole_and_paste_back() -> None:
    """A name past a code span's 80 characters, one holding `@` and one with a space each
    get their whole line, which `resolution_lines` reads back as the term. A name no line
    can carry gets none, so its line break never ends the code block."""
    long = "customer_support_ticket_escalation_policy_" + "x" * 18
    for name, ref in (
        (long, f"entity_type/{long}"),
        ("deal@billing", "entity_type/deal@billing"),
        ("Sales Order", 'entity_type/"Sales Order"'),
    ):
        change = render.plan_notes(plan_row(name, "change"), False)
        conflict = render.plan_notes(plan_row(name, "conflict"), True)
        assert change[1] == f"    Loom-Ontology: keep-loom {ref}"
        assert conflict[1].endswith(f"\n    Loom-Ontology: keep-loom {ref}")
        # The code block shows the line without its indent, and that is what is pasted.
        ignored: list[str] = []
        read = list(render.resolution_lines(change[1].lstrip(), "the comment", ignored))
        assert (read, ignored) == ([("--keep-loom", f"entity_type/{name}")], [])
    for name in ("deal\n@team", 'say "hi"', "deal\u2028x"):
        assert render.plan_notes(plan_row(name, "change"), False) == []
        [said] = render.plan_notes(plan_row(name, "conflict"), True)
        assert said.startswith(f"No `Loom-Ontology:` line can name {render.code(name)}, ")
        assert "\n" not in said


def test_headline_forms(scope: None, monkeypatch: pytest.MonkeyPatch) -> None:
    same = {"namespace": NAMESPACE, "rows": [plan_row("customer", "same")]}
    assert render.report("plan", same, applied_file(1), "", NOW).head == [
        "**Nothing to change: every term in `ontology.yaml` matches `billing`.** "
        "(base `3f2a1c9e4b7d`, applied 1 day ago by `ci-bot`)"
    ]
    # A kept term differs in Loom, so the headline never says every term matches.
    rows = [plan_row("customer", "kept"), plan_row("x", "same")]
    kept = {"namespace": NAMESPACE, "rows": rows}
    said = render.headline("plan", kept, "(base)")
    assert said == "**Nothing to change: 1 term keeps Loom's values.** (base)"
    rows.append(plan_row("deal", "kept"))
    said = render.headline("apply", kept, "(base)")
    assert said == "**Nothing to change: 2 terms keep Loom's values.** (base)"
    missing = render.report("plan", same, applied_file(), "missing", NOW).head[0]
    assert missing.endswith(
        "(Recorded commit `3f2a1c9e4b7d` is not in this repository's history: every term is "
        "compared with Loom as it is)"
    )
    # An apply sent with --source and no --commit: a version was applied, with no base.
    uncommitted = {**applied_file(), "commit": ""}
    [said] = render.report("plan", same, uncommitted, "none", NOW).head
    assert said.endswith(
        "(the applied version records no commit: every term is compared with Loom as it is)"
    )
    monkeypatch.setenv("ONTOLOGY_PRUNE", "true")
    assert render.report("plan", same, None, "none", NOW).tail == [
        "Prune skipped: no earlier applied version."
    ]
    assert render.report("plan", same, uncommitted, "none", NOW).tail == [
        "Prune skipped: the applied version records no commit."
    ]
    assert render.report("plan", same, applied_file(), "missing", NOW).tail == [
        "Prune skipped: the recorded commit is not in this repository's history."
    ]
    assert render.report("plan", same, applied_file(), "", NOW).tail == []


def test_follow_row_names_the_inherited_fields(scope: None) -> None:
    row = plan_row(
        "caused_by",
        "follow",
        fields=[{"field": "layer", "base": "copy", "loom": "copy", "file": "follow"}],
        inherited={"description": "Happened because of", "inverse": "causes"},
    )
    cell = render.change_cell(row, True, NOW)
    assert cell == (
        "layer: base `copy` · file `follow`<br>"
        "inherited now: description `Happened because of` · inverse `causes`"
    )


def test_values_reach_the_comment_as_text(scope: None) -> None:
    """`@team` notifies no one, `|` splits no cell, backticks close no span and `<b>` is
    no HTML, in a value and in a sentence alike."""
    hostile = "@team | ``x`` <b>bold</b>\nnext"
    assert render.code(hostile) == "```@\u2060team \\| ``x`` <b>bold</b>⏎next```"
    assert render.code("`x`") == "`` `x` ``"
    assert render.code("a" * 100) == "`" + "a" * 79 + "…`"
    # A list holding one empty string, such as a file's `aliases: [""]`, is empty too.
    assert [render.code(empty) for empty in (None, "", [], [""])] == ["—"] * 4
    assert render.text(hostile) == ("@\u2060team \\| \\`\\`x\\`\\` \\<b\\>bold\\<\\/b\\>⏎next")
    row = plan_row(
        "x",
        "change",
        by="@team",
        fields=[{"field": "description", "base": "a", "file": hostile}],
        consequence=hostile,
    )
    # Inside a code span `<b>` is text; outside one every punctuation mark is escaped.
    assert render.table_row(row, True, NOW) == (
        "| Change | `x` (entity type) | description: base `a` · file "
        "```@\u2060team \\| ``x`` <b>bold</b>⏎next``` | "
        "@\u2060team \\| \\`\\`x\\`\\` \\<b\\>bold\\<\\/b\\>⏎next |"
    )


def test_comment_caps_rows_and_summary_holds_them(scope: None) -> None:
    rows = [
        plan_row(f"type_{n:03}", "add", consequence="Extraction offers it.") for n in range(300)
    ]
    done = render.report("plan", {"namespace": NAMESPACE, "rows": rows}, None, "none", NOW)
    comment = done.comment(render.PLAN_MARKER, RUN_URL)
    assert comment.count("| Add |") == 100
    assert f"And 200 more in the [job summary]({RUN_URL})." in comment
    assert done.summary().count("| Add |") == 300


def test_comment_lists_blocking_rows_first(scope: None) -> None:
    """A conflict after 150 added terms is among the comment's 100 rows, with both lines
    that resolve it."""
    rows = [plan_row(f"type_{n:03}", "add") for n in range(150)]
    rows.append(plan_row("customer", "conflict"))
    answer = {"namespace": NAMESPACE, "rows": rows}
    comment = render.report("plan", answer, applied_file(), "", NOW).comment(
        render.PLAN_MARKER, RUN_URL
    )
    assert "|---|---|---|---|\n| Conflict | `customer` (entity type) |" in comment
    assert comment.count("\n| Add | `") == 99
    assert (
        "    Loom-Ontology: take-file entity_type/customer\n"
        "    Loom-Ontology: keep-loom entity_type/customer\n"
    ) in comment


def test_comment_stays_under_github_s_limit(scope: None) -> None:
    long = "x" * 500
    fields = [{"field": f"f{n}", "base": long, "file": long} for n in range(20)]
    rows = [plan_row(f"t{n}", "change", fields=fields, consequence=long) for n in range(100)]
    done = render.report("plan", {"namespace": NAMESPACE, "rows": rows}, None, "none", NOW)
    comment = done.comment(render.PLAN_MARKER, RUN_URL)
    assert len(comment) <= render.COMMENT_CHARS
    shown = comment.count("\n| Change | `")
    assert 0 < shown < 100
    assert f"And {100 - shown} more in the [job summary]({RUN_URL})." in comment


def test_comment_cuts_a_long_tail_in_the_comment_alone(scope: None) -> None:
    """Dispatch commands too long for a comment are left out of it, which still lists 100
    rows; the summary, rendered after it, keeps them."""
    rows = [plan_row(f"conflict_{n:04}_" + "x" * 150, "conflict") for n in range(400)]
    answer = {"namespace": NAMESPACE, "rows": rows}
    done = render.report("apply", answer, applied_file(), "", NOW)
    done.tail += render.apply_tail(answer)
    tail = list(done.tail)
    comment = done.comment(render.APPLY_MARKER, RUN_URL)
    assert len(comment) <= render.COMMENT_CHARS
    assert comment.count("\n| Conflict | `") == 100
    assert comment.endswith(f"\n\nThe rest is in the [job summary]({RUN_URL}).\n")
    assert done.tail == tail
    assert done.summary().endswith("\n\n".join(tail) + "\n")


def test_resolutions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lines of the body, CRLF ones too; a quoted name with a space; the last line of a term
    wins, in the place it stands; a line that is not one, a bare NAME, one starting with
    `-`, and one indented or after a list or quote marker among them, is reported by number
    only. A line naming the workflow's file is no resolution line and is not reported."""
    body = (
        "Fixes the deal notes.\r\n"
        "Loom-Ontology: take-file entity_type/customer\r\n"
        'Loom-Ontology: keep-loom entity_type/"Sales Order"  \r\n'
        "loom-ontology: take-file entity_type/deal\r\n"
        "Loom-Ontology: take-file relation_verb/$(touch${IFS}pwned)\n"
        "Loom-Ontology: take-file `touch pwned`\n"
        "Loom-Ontology: keep-loom entity_type/customer\n"
        "Loom-Ontology: take-file entity_type/a\x1b--apply\n"
        "Loom-Ontology: take-file customer\n"
        "Loom-Ontology: take-file -x\n"
        "    Loom-Ontology: take-file entity_type/customer\n"  # copied from the code block
        "- Loom-Ontology: keep-loom entity_type/deal\n"
        "> loom-ontology: take-file entity_type/deal\n"
        "See the Loom-Ontology: lines above.\n"
        "loom-ontology.yml: pin LOOM_REF\n"
    )
    monkeypatch.setenv("PR_BODY", body)
    flags, ignored = render.resolutions(tmp_path / "commits")  # none fetched
    assert flags == [
        "--keep-loom",
        "entity_type/Sales Order",
        "--take-file",
        "relation_verb/$(touch${IFS}pwned)",
        "--keep-loom",
        "entity_type/customer",
    ]
    assert [said.split(":")[0] for said in ignored] == [
        "Ignored line 4 of the pull request body",
        "Ignored line 6 of the pull request body",
        "Ignored line 8 of the pull request body",
        "Ignored line 9 of the pull request body",
        "Ignored line 10 of the pull request body",
        "Ignored line 11 of the pull request body",
        "Ignored line 12 of the pull request body",
        "Ignored line 13 of the pull request body",
    ]
    assert ignored[0] == (
        "Ignored line 4 of the pull request body: write 'Loom-Ontology: take-file|keep-loom "
        "KIND/NAME' at the start of a line, such as 'Loom-Ontology: take-file "
        "entity_type/customer'."
    )


def test_resolutions_command_writes_the_flags_and_the_ignored_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The flags NUL-separated for bash's `mapfile -d ''`; each ignored line in DIR/ignored
    for the comment and as a warning in the job log."""
    monkeypatch.setenv("PR_BODY", "Loom-Ontology: take-file customer\n")
    monkeypatch.setenv("TAKE_FILE", 'entity_type/"Sales Order"')
    assert render.main(["resolutions", str(tmp_path)]) == 0
    assert (tmp_path / "flags").read_bytes() == b"--take-file\0entity_type/Sales Order\0"
    said = f"Ignored line 1 of the pull request body: write {render.LINE_FORM}."
    assert (tmp_path / "ignored").read_text() == said + "\n"
    assert capsys.readouterr().err == f"::warning::{said}\n"


def pull(
    number: int, body: str = "", base: str = "main", merged: str | None = "x"
) -> dict[str, Any]:
    """A pull request as the pulls query's answer gives it."""
    return {"number": number, "body": body, "mergedAt": merged, "baseRefName": base}


def pulls_answer(pulls: Mapping[str, list[dict[str, Any]]]) -> str:
    """An answer to render.pulls_query: each commit's pull requests, under its alias."""
    commits = {f"c{sha}": {"associatedPullRequests": {"nodes": prs}} for sha, prs in pulls.items()}
    return json.dumps({"data": {"repository": commits}})


def test_pulls_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """One query reads the pull requests of every commit it names, each under its alias."""
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    first, second = "1a" * 20, "2b" * 20
    pulls = (
        "{...on Commit{associatedPullRequests(first:5){nodes{number body mergedAt baseRefName}}}}"
    )
    assert render.pulls_query([first, second]) == (
        '{repository(owner:"acme",name:"shop"){'
        + f'c{first}:object(oid:"{first}")'
        + pulls
        + f'c{second}:object(oid:"{second}")'
        + pulls
        + "}}"
    )


def test_dispatch_inputs_follow_the_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each commit's merged pull request body, else its message, oldest first, then the
    dispatch inputs; keep_loom after take_file. An ignored line names a commit by its sha,
    and a message that is not UTF-8 is still read."""
    first, second, third = "1a" * 20, "2b" * 20, "3c" * 20
    body = "Loom-Ontology: take-file entity_type/customer"
    (tmp_path / "0.pulls.json").write_text(pulls_answer({first: [pull(4, body)], second: []}))
    (tmp_path / "100.pulls.json").write_text(pulls_answer({third: []}))
    (tmp_path / f"0.{first}.message").write_text("Loom-Ontology: keep-loom entity_type/deal")
    # A NUL would split the flags file into one more argument.
    (tmp_path / f"1.{second}.message").write_text(
        "Fix\n\nLoom-Ontology: take-file entity_type/deal\n"
        "Loom-Ontology: take-file entity_type/a\x00--apply\n"
    )
    # git prints a message that has no encoding header byte for byte.
    latin_1 = "Caf\xe9\n\nLoom-Ontology: keep-loom entity_type/order\n".encode("latin-1")
    (tmp_path / f"2.{third}.message").write_bytes(latin_1)
    monkeypatch.setenv("DEFAULT_BRANCH", "main")
    monkeypatch.setenv("TAKE_FILE", "entity_type/invoice\n\n  entity_type/customer  ")
    monkeypatch.setenv("KEEP_LOOM", "entity_type/invoice\nbad name\ninvoice")
    flags, ignored = render.resolutions(tmp_path)
    assert flags == [
        "--take-file",
        "entity_type/deal",
        "--keep-loom",
        "entity_type/order",
        "--take-file",
        "entity_type/customer",
        "--keep-loom",
        "entity_type/invoice",
    ]
    assert [said.split(":")[0] for said in ignored] == [
        f"Ignored line 4 of commit {second[:12]}",
        "Ignored line 2 of the keep_loom input",
        "Ignored line 3 of the keep_loom input",
    ]
    assert ignored[-1].endswith(": write one KIND/NAME per line, such as entity_type/customer.")


def test_applied_pulls_names_each_merged_pull_request_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebase merge puts several commits of one pull request on the default branch. A
    pull request into another branch, or one not merged, did not bring its commit. A
    blocked apply comments on the head's pull request, read from the same answers: none
    for a direct push."""
    monkeypatch.setenv("DEFAULT_BRANCH", "main")
    fetched = [[pull(4)], [pull(4)], [], [pull(6, base="release"), pull(5)], [pull(7, merged=None)]]
    shas = [f"{n:040x}" for n in range(len(fetched))]
    for n, sha in enumerate(shas):
        (tmp_path / f"{n}.{sha}.message").write_text("")
    (tmp_path / "0.pulls.json").write_text(pulls_answer(dict(zip(shas, fetched, strict=True))))
    assert render.applied_pulls(tmp_path) == [4, 5]
    heads: list[str] = []
    for sha in shas:
        monkeypatch.setenv("GITHUB_SHA", sha)
        heads.append(render.head_pull(tmp_path))
    assert heads == ["4\n", "4\n", "", "5\n", ""]


def test_dispatch_commands_quote_every_conflict(scope: None) -> None:
    """Every conflict a line can name is in both commands; one it cannot gets a sentence."""
    rows = [
        plan_row("customer", "conflict"),
        plan_row("it's", "conflict"),
        plan_row("bad\rname", "conflict"),
        {**plan_row("Sales Order", "conflict"), "kind": "relation_verb"},
    ]
    tail = render.apply_tail({"rows": rows})
    terms = "$'entity_type/customer\\nentity_type/it\\'s\\nrelation_verb/\"Sales Order\"'"
    assert f"    gh workflow run loom-ontology.yml -f take_file={terms}" in tail
    assert f"    gh workflow run loom-ontology.yml -f keep_loom={terms}" in tail
    assert tail[-1] == render.UNNAMED.format(name="`bad⏎name`")
    decoded = subprocess.run(
        ["bash", "-c", f"printf %s {terms}"], capture_output=True, text=True, check=True
    ).stdout
    assert decoded == 'entity_type/customer\nentity_type/it\'s\nrelation_verb/"Sales Order"'


def test_recorded() -> None:
    assert render.recorded(None) == ""
    assert render.recorded({"commit": "3f2a1c9"}) == "3f2a1c9"
    assert render.recorded({"commit": ""}) == ""  # applied with no --commit: no base
    bad_answers: list[Any] = [[], {"commit": None}, {"commit": "HEAD"}, {"commit": "3f2a1c9; rm"}]
    for bad in bad_answers:
        with pytest.raises(ValueError):
            render.recorded(bad)


# --- the stub Loom server ------------------------------------------------------------------


def ontology(terms: dict[str, str]) -> str:
    """A loom-ontology/1 file of entity types, name → description."""
    listed = [
        {"kind": "entity_type", "name": name, "description": description}
        for name, description in sorted(terms.items())
    ]
    scope = {"org": "acme", "namespace": NAMESPACE}
    return yaml.safe_dump({"format": "loom-ontology/1", "scope": scope, "terms": listed})


def described(document: str) -> dict[tuple[str, str], str]:
    return {
        (term["kind"], term["name"]): term.get("description", "")
        for term in yaml.safe_load(document)["terms"]
    }


def digest(value: str | None) -> str:
    return "absent" if value is None else hashlib.sha256(value.encode()).hexdigest()


class StubLoom:
    """The namespace: each term's description, who set it, the applied files. A plan
    compares the description three ways when a base is sent, as namespace.plan_ontology
    compares a field; `refuse` names terms it refuses. Every call is kept with its token."""

    def __init__(self) -> None:
        self.url = ""
        self.terms: dict[tuple[str, str], dict[str, str]] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.refuse: set[str] = set()
        self.fail: dict[str, int] = {}  # op → the status it answers
        self.files_unread = False
        self.calls: list[tuple[str, dict[str, Any], str]] = []

    def set(self, name: str, description: str, by: str = "ann") -> None:
        """A change made in Loom, such as in the dashboard."""
        at = datetime.now(UTC).isoformat()
        self.terms[("entity_type", name)] = {"description": description, "by": by, "at": at}

    def described(self) -> dict[str, str]:
        return {name: term["description"] for (_, name), term in sorted(self.terms.items())}

    def ops(self) -> list[str]:
        return [op for op, _, _ in self.calls]

    def bodies(self, op: str) -> list[dict[str, Any]]:
        return [body for called, body, _ in self.calls if called == op]

    def answer(self, op: str, body: dict[str, Any], token: str) -> tuple[int, Any]:
        self.calls.append((op, body, token))
        if op in self.fail:
            return self.fail[op], {"detail": {"message": "refused for the test"}}
        if token not in (VIEWER, ADMIN):
            return 401, {"detail": {"message": "unknown token"}}
        if op == "namespace.list_ontology":
            return 200, self.listing(body)
        if op == "namespace.plan_ontology":
            return 200, self.plan(body)
        if op == "namespace.apply_ontology" and token == ADMIN:
            return self.apply(body)
        return 403, {"detail": {"message": f"{op} needs another role"}}

    def listing(self, body: dict[str, Any]) -> dict[str, Any]:
        answer: dict[str, Any] = {"org": "acme", "namespace": NAMESPACE, "terms": []}
        if self.files_unread:
            return {
                **answer,
                "files": [],
                "degraded": ["namespace.list_ontology: files_unread (TimeoutError: )"],
            }
        held = self.files.get(body.get("files_source", ""))
        return {**answer, "files": [held] if held else []}

    def plan(self, body: dict[str, Any]) -> dict[str, Any]:
        mine = described(body["document"])
        base = described(body["base"]) if body.get("base") else None
        chosen = {
            (t["kind"], t["name"]): flag
            for flag in ("take_file", "keep_loom")
            for t in body.get(flag, [])
        }
        rows = [
            self.row(key, mine.get(key), base, chosen.get(key), bool(body.get("prune")))
            for key in sorted(set(mine) | set(self.terms))
        ]
        totals: dict[str, int] = {}
        for row in rows:
            totals[row["action"]] = totals.get(row["action"], 0) + 1
        expect = [
            {"kind": r["kind"], "name": r["name"], "sha256": r["sha256"]}
            for r in rows
            if r["action"] not in ("same", "kept", "untouched")
        ]
        return {
            "org": "acme",
            "namespace": NAMESPACE,
            "rows": rows,
            "totals": totals,
            "plan_sha256": "",
            "expect": expect,
        }

    def row(
        self,
        key: tuple[str, str],
        mine: str | None,
        base: dict[tuple[str, str], str] | None,
        chosen: str | None,
        prune: bool,
    ) -> dict[str, Any]:
        held = self.terms.get(key, {})
        loom, was = held.get("description"), (base or {}).get(key)
        row: dict[str, Any] = {
            "kind": key[0],
            "name": key[1],
            "sha256": digest(loom),
            "by": held.get("by", ""),
            "at": held.get("at"),
        }
        field = {"field": "description", "base": was, "loom": loom, "file": mine}
        if mine is None:  # in Loom only: a prune retires it when the base listed it
            listed = base is None or key in base
            return {**row, "action": "retire" if prune and listed else "untouched"}
        if key[1] in self.refuse:
            text = f"Not applied: {key[1]} is refused for the test."
            return {
                **row,
                "action": "refused",
                "fields": [field],
                "refusal": {"reason": "name_taken", "field": "description", "text": text},
            }
        if loom is None:  # each value of the new term is a field, as the server sends it
            return {
                **row,
                "action": "add",
                "fields": [{**field, "result": mine}],
                "consequence": "Extraction offers it within a minute.",
            }
        if mine == loom:
            return {**row, "action": "same"}
        if chosen == "keep_loom" or (base is not None and was == mine):
            return {**row, "action": "kept", "fields": [field]}
        if base is None or was == loom or chosen == "take_file":
            return {
                **row,
                "action": "change",
                "fields": [{**field, "result": mine}],
                "consequence": "Agents read the new description in new sessions.",
            }
        return {
            **row,
            "action": "conflict",
            "cause": "changed_in_loom",
            "fields": [{**field, "conflict": True}],
            "consequence": "Choose Loom's or the file's description.",
        }

    def apply(self, body: dict[str, Any]) -> tuple[int, Any]:
        plan = self.plan(body)
        if any(r["action"] in ("conflict", "refused") for r in plan["rows"]):
            return 422, {
                "detail": {"reason": "plan_refused", "message": "Not applied", "rows": plan["rows"]}
            }
        mine = described(body["document"])
        written = 0
        for row in plan["rows"]:
            key = (row["kind"], row["name"])
            if row["action"] in ("add", "change"):
                self.set(key[1], mine[key], by="ci-admin")
                written += 1
            elif row["action"] == "retire":
                del self.terms[key]
                written += 1
        if source := body.get("source"):
            at = datetime.now(UTC).isoformat()
            self.files[source] = {
                "source": source,
                "commit": body.get("commit", ""),
                "at": at,
                "by": "ci-admin",
                "terms_written": written,
            }
        return 200, {
            **plan,
            "applied": {"written": written, "skipped": [], "recorded": bool(body.get("source"))},
        }


@pytest.fixture
def loom() -> Iterator[StubLoom]:
    stub = StubLoom()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("content-length") or 0))
            token = self.headers.get("authorization", "").removeprefix("Bearer ")
            status, out = stub.answer(self.path.rsplit("/", 1)[-1], json.loads(raw or b"{}"), token)
            data = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: object) -> None:  # quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    stub.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield stub
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# --- GitHub ----------------------------------------------------------------------------------


@dataclass
class Run:
    code: int
    output: str
    summary: str


def git(cwd: Path, *args: str, check: bool = True) -> str:
    """git's output, run as the person; fails the test with git's message unless `check`
    is false."""
    env = {
        "PATH": os.environ["PATH"],
        **GIT_ENV,
        "GIT_AUTHOR_NAME": PERSON["name"],
        "GIT_AUTHOR_EMAIL": PERSON["email"],
        "GIT_COMMITTER_NAME": PERSON["name"],
        "GIT_COMMITTER_EMAIL": PERSON["email"],
    }
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert result.returncode == 0 or not check, f"git {' '.join(args)}: {result.stderr}"
    return result.stdout.strip()


EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
CONDITION = re.compile(r"steps\.([\w-]+)\.outputs\.(\w+) == '([^']*)'")


def fill(value: str, values: dict[str, str]) -> str:
    """`value` with each `${{ expression }}` replaced by its test value; a KeyError names
    an expression the test gives no value."""
    return EXPRESSION.sub(lambda match: values[match.group(1)], value)


def holds(condition: str, outputs: dict[str, dict[str, str]]) -> bool:
    """A step's `if:`, as the template writes them: one step's output equal to a literal."""
    match = CONDITION.fullmatch(condition)
    assert match, f"the test reads no condition {condition!r}"
    step, output, literal = match.groups()
    return outputs.get(step, {}).get(output, "") == literal


class Lab:
    """GitHub for acme/shop: a bare origin, a person's clone (`dev`), the stub gh's pull
    requests, and a fresh runner checkout and RUNNER_TEMP for every job run."""

    def __init__(self, root: Path, loom: StubLoom) -> None:
        self.root = root
        self.loom = loom
        self.origin = root / "origin.git"
        self.dev = root / "dev"
        self.bin = root / "bin"
        self.gh_state = root / "gh.json"
        self.runs = 0
        self.env = dict(CONFIGURED)  # the template's env as the person set it
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I -S "{GH_STUB}" "$@"\n')
        python = self.bin / "python"
        python.write_text(
            f'#!/bin/sh\nPYTHONPATH="{ROOT / "sdk" / "python"}" exec "{sys.executable}" "$@"\n'
        )
        for tool in (gh, python):
            tool.chmod(0o755)
        self.write_gh(
            {"origin": str(self.origin), "viewer": ACTIONS_BOT, "fail": [], "prs": [], "calls": []}
        )
        git(root, "init", "--quiet", "--bare", "--initial-branch=main", str(self.origin))
        git(root, "init", "--quiet", "--initial-branch=main", str(self.dev))
        git(self.dev, "remote", "add", "origin", str(self.origin))
        self.commit({"README.md": "# Shop\n"})

    # --- the stub gh's state

    def read_gh(self) -> dict[str, Any]:
        state: dict[str, Any] = json.loads(self.gh_state.read_text())
        return state

    def write_gh(self, state: dict[str, Any]) -> None:
        self.gh_state.write_text(json.dumps(state, indent=1))

    def pr(self, number: int) -> dict[str, Any]:
        return next(pr for pr in self.read_gh()["prs"] if pr["number"] == number)

    def comments(self, number: int) -> list[str]:
        return [comment["body"] for comment in self.pr(number)["comments"]]

    def edit_pr(self, number: int, **fields: Any) -> None:
        state = self.read_gh()
        next(pr for pr in state["prs"] if pr["number"] == number).update(fields)
        self.write_gh(state)

    # --- git

    def tip(self, branch: str = "main") -> str:
        return git(self.origin, "rev-parse", f"refs/heads/{branch}")

    def commit(
        self, files: Mapping[str, str | None], *, branch: str = "main", message: str = "change"
    ) -> str:
        """Commit `files` on `branch` (started at main when new), a None one deleted, and
        push it."""
        git(self.dev, "fetch", "--quiet", "origin")
        exists = git(
            self.origin, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False
        )
        if git(self.dev, "rev-parse", "--verify", "--quiet", "HEAD", check=False):
            git(
                self.dev,
                "checkout",
                "--quiet",
                "-B",
                branch,
                f"origin/{branch if exists else 'main'}",
            )
        for rel, content in files.items():
            if content is None:
                (self.dev / rel).unlink()
                continue
            (self.dev / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.dev / rel).write_text(content)
        git(self.dev, "add", "-A")
        git(self.dev, "commit", "--quiet", "--allow-empty", "-m", message)
        git(self.dev, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
        return git(self.dev, "rev-parse", "HEAD")

    def open_pr(self, files: Mapping[str, str | None], body: str = "") -> int:
        """A pull request from a new branch holding `files`; its number."""
        state = self.read_gh()
        number = len(state["prs"]) + 1
        head = self.commit(files, branch=f"pr-{number}")
        state["prs"].append(
            {
                "number": number,
                "headRefName": f"pr-{number}",
                "isCrossRepository": False,
                "state": "OPEN",
                "headRefOid": head,
                "mergedAt": None,
                "title": f"Change {number}",
                "body": body,
                "closer": None,
                "comments": [],
            }
        )
        self.write_gh(state)
        return number

    def push_pr(self, number: int, files: dict[str, str]) -> str:
        head = self.commit(files, branch=f"pr-{number}")
        self.edit_pr(number, headRefOid=head)
        return head

    def merge(self, number: int) -> str:
        """Squash-merge pull request `number` into main, as GitHub does; the commit."""
        git(self.dev, "fetch", "--quiet", "origin")
        git(self.dev, "checkout", "--quiet", "-B", "main", "origin/main")
        git(self.dev, "merge", "--quiet", "--squash", f"origin/pr-{number}")
        git(self.dev, "commit", "--quiet", "-m", f"Change {number} (#{number})")
        git(self.dev, "push", "--quiet", "origin", "HEAD:refs/heads/main")
        sha = git(self.dev, "rev-parse", "HEAD")
        self.edit_pr(number, state="MERGED", mergedAt="2026-12-01T00:00:00Z", mergeCommit=sha)
        return sha

    # --- a job run

    def runner(self, ref: str) -> Path:
        """What the job's two checkouts leave: the repository at `ref` with every branch
        fetched, and Loom's ontology-ci in .loom."""
        self.runs += 1
        runner = self.root / f"runner-{self.runs}"
        git(self.root, "clone", "--quiet", str(self.origin), str(runner))
        git(runner, "checkout", "--quiet", "--detach", ref)
        (runner / ".loom" / "integrations").mkdir(parents=True)
        (runner / ".loom" / "integrations" / "ontology-ci").symlink_to(CI)
        return runner

    def run(
        self,
        job: str,
        runner: Path,
        github: dict[str, str],
        values: dict[str, str],
    ) -> Run:
        """Each `run:` step of `job` whose `if:` holds, in order, until one fails; the
        `install` step is the python shim on PATH."""
        temp = self.root / f"temp-{self.runs}"
        temp.mkdir()
        summary = temp / "summary.md"
        values = {
            "vars.LOOM_BASE_URL": self.loom.url,
            "github.token": "gh-test-token",
            "github.event.repository.default_branch": "main",
            **values,
        }
        base = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(temp),
            "TMPDIR": str(temp),
            "RUNNER_TEMP": str(temp),
            "GH_STUB_STATE": str(self.gh_state),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_RUN_ID": "7",
            "GITHUB_STEP_SUMMARY": str(summary),
            **GIT_ENV,
            **github,
        }
        outputs: dict[str, dict[str, str]] = {}
        output = ""
        for step in JOBS[job]["steps"]:
            scopes = (WORKFLOW["env"], self.env, JOBS[job].get("env", {}), step.get("env", {}))
            step_env = dict(base)
            for scope in scopes:
                step_env.update({name: fill(str(value), values) for name, value in scope.items()})
            if "run" not in step or step["name"] == "install":
                continue
            if "if" in step and not holds(step["if"], outputs):
                continue
            out = temp / f"output-{step['name']}"
            out.touch()
            step_env["GITHUB_OUTPUT"] = str(out)
            result = bash(step["run"], step_env, runner)
            output += result.stdout + result.stderr
            if "id" in step:
                outputs[step["id"]] = dict(
                    line.split("=", 1) for line in out.read_text().splitlines()
                )
            if result.returncode:
                return Run(
                    result.returncode, output, summary.read_text() if summary.exists() else ""
                )
        return Run(0, output, summary.read_text() if summary.exists() else "")

    def plan(
        self,
        number: int,
        *,
        head: str = "",
        body: str | None = None,
        fork: bool = False,
        base_ref: str = "main",
        main: str = "",
    ) -> Run:
        """The plan job of a pull request event; `head`, `body` and the base branch as its
        payload names them (by default the pull request's), and `main`, the default
        branch's commit its merge commit is built on (by default the tip), which a re-run
        keeps."""
        pr = self.pr(number)
        head = head or pr["headRefOid"]
        main = main or self.tip()
        runner = self.runner(main)
        git(runner, "merge", "--quiet", "--no-ff", "-m", "Merge", head)  # refs/pull/N/merge
        merge = git(runner, "rev-parse", "HEAD")
        github = {
            "GITHUB_SHA": merge,
            "GITHUB_REF": f"refs/pull/{number}/merge",
            "GITHUB_EVENT_NAME": "pull_request",
        }
        values = {
            "github.event.number": str(number),
            "github.event.pull_request.base.ref": base_ref,
            "github.event.pull_request.base.sha": main,
            "github.event.pull_request.head.sha": head,
            "github.event.pull_request.head.repo.full_name != github.repository": "true"
            if fork
            else "false",
            "secrets.LOOM_VIEWER_TOKEN": VIEWER,
            "github.event.pull_request.body": pr["body"] if body is None else body,
        }
        return self.run("plan", runner, github, values)

    def apply(self, sha: str = "", *, take_file: str = "", keep_loom: str = "") -> Run:
        """The apply job of a push of `sha` (main's tip by default), or of a dispatch."""
        sha = sha or self.tip()
        github = {"GITHUB_SHA": sha, "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "push"}
        values = {
            "secrets.LOOM_ADMIN_TOKEN": ADMIN,
            "inputs.take_file": take_file,
            "inputs.keep_loom": keep_loom,
        }
        return self.run("apply", self.runner(sha), github, values)


@pytest.fixture
def lab(tmp_path: Path, loom: StubLoom) -> Lab:
    for tool in ("git", "jq", "bash"):
        assert shutil.which(tool), f"{tool} is not on PATH; the workflow's steps run it"
    # The steps read the flags with `mapfile -d ''`; macOS's /bin/bash 3.2 has no mapfile.
    mapfile = subprocess.run(["bash", "-c", "mapfile -d '' x < /dev/null"], capture_output=True)
    assert mapfile.returncode == 0, "the bash on PATH predates 4.4, which the steps need"
    return Lab(tmp_path, loom)


def assert_ok(run: Run) -> None:
    assert run.code == 0, run.output


FILE = "ontology.yaml"
HEADLINE = render.PLAN_MARKER + "\n**Loom ontology plan for `billing`: "
NO_FILE = (
    "No plan: `ontology.yaml` is not a file at this commit. Commit it, or set ONTOLOGY_PATH "
    "to its path.\n"
)


def applied_comment(sha: str) -> str:
    """What a written apply edits a blocked run's comment to."""
    return (
        f"{render.APPLY_MARKER}\nApplied and recorded `{sha[:12]}`; the "
        f"[job summary]({RUN_URL}) lists what it wrote.\n"
    )


def applied_once(lab: Lab, terms: dict[str, str]) -> str:
    """main holds `terms` as the file, applied by the push job; the commit."""
    sha = lab.commit({FILE: ontology(terms)})
    assert_ok(lab.apply())
    assert lab.loom.files[SOURCE]["commit"] == sha
    lab.loom.calls.clear()
    return sha


# --- the pull request job ------------------------------------------------------------------


def test_first_pull_request_plans_with_no_base(lab: Lab) -> None:
    """No applied version: every term is compared with Loom as it is, with the viewer token
    alone, and a change over Loom's value says how to keep it."""
    lab.loom.set("customer", "A paying account.")
    pr = lab.open_pr({FILE: ontology({"customer": "An account that pays.", "invoice": "A bill."})})
    run = lab.plan(pr)
    assert_ok(run)
    [comment] = lab.comments(pr)
    assert comment.startswith(
        HEADLINE + "2 changes** (no earlier applied version: every term is compared"
    )
    assert "| Add | `invoice` (entity type) | — |" in comment
    assert "Loom-Ontology: keep-loom entity_type/customer" in comment
    assert run.summary == comment.removeprefix(render.PLAN_MARKER + "\n")
    assert lab.loom.ops() == ["namespace.list_ontology", "namespace.plan_ontology"]
    [listing] = lab.loom.bodies("namespace.list_ontology")
    assert (listing["namespace"], listing["files_source"]) == (NAMESPACE, SOURCE)
    [plan] = lab.loom.bodies("namespace.plan_ontology")
    assert "base" not in plan and plan["prune"] is False
    assert {token for _, _, token in lab.loom.calls} == {VIEWER}


def test_unchanged_file_plans_nothing(lab: Lab) -> None:
    lab.commit({FILE: ontology({"customer": "A paying account."})})
    pr = lab.open_pr({"README.md": "# Shop, edited\n"})
    run = lab.plan(pr)
    assert_ok(run)
    assert run.summary == "ontology.yaml is unchanged in this pull request.\n"
    assert lab.loom.calls == [] and lab.comments(pr) == []


def test_main_changing_the_file_after_the_merge_base_plans_nothing(lab: Lab) -> None:
    """The check compares the pull request with its merge base, so a change on main after
    it does not make the pull request's check plan."""
    lab.commit({FILE: ontology({"customer": "A paying account."})})
    pr = lab.open_pr({"README.md": "# Shop, edited\n"})
    lab.commit({FILE: ontology({"customer": "An account that pays."})})
    run = lab.plan(pr)
    assert_ok(run)
    assert "unchanged in this pull request" in run.summary
    assert lab.loom.calls == []


def test_a_pull_request_deleting_the_file_fails_with_no_loom_call(lab: Lab) -> None:
    lab.commit({FILE: ontology({"customer": "A paying account."})})
    pr = lab.open_pr({FILE: None})
    run = lab.plan(pr)
    assert run.code == 1, run.output
    assert run.summary == NO_FILE
    assert lab.comments(pr) == [f"{render.PLAN_MARKER}\n{NO_FILE}"]
    assert lab.loom.calls == []


def test_fork_gets_no_plan(lab: Lab) -> None:
    pr = lab.open_pr({FILE: ontology({"customer": "A paying account."})})
    run = lab.plan(pr, fork=True)
    assert_ok(run)
    assert run.summary == "Pull requests from forks get no secrets, so no plan.\n"
    assert lab.loom.calls == [] and lab.comments(pr) == []


def test_a_pull_request_into_another_branch_gets_no_plan(lab: Lab) -> None:
    """Only a push to the default branch applies, so a pull request retargeted at another
    branch passes with no Loom call, and its earlier plan comment says why."""
    pr = lab.open_pr({FILE: ontology({"customer": "A paying account."})})
    assert_ok(lab.plan(pr))
    lab.loom.calls.clear()
    run = lab.plan(pr, base_ref="release")
    assert_ok(run)
    said = (
        "This pull request does not merge into main, so no plan: only a push to main applies "
        "the file.\n"
    )
    assert run.summary == said
    assert lab.comments(pr) == [f"{render.PLAN_MARKER}\n{said}"]
    assert lab.loom.calls == []


def test_a_revert_replaces_the_conflict_comment(lab: Lab) -> None:
    """A push that takes the file back to its merge base's leaves no conflict standing in
    the comment."""
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    pr = lab.open_pr({FILE: ontology({"customer": "An account that pays."})})
    assert lab.plan(pr).code == 1
    lab.push_pr(pr, {FILE: ontology({"customer": "A paying account."})})
    assert_ok(lab.plan(pr))
    assert lab.comments(pr) == [
        f"{render.PLAN_MARKER}\nontology.yaml is unchanged in this pull request.\n"
    ]


def test_conflict_fails_the_check_and_is_commented(lab: Lab) -> None:
    """Under `bash -e`, as GitHub runs the step: the failed apply call still gets its
    comment, which names the base and the lines that resolve the conflict."""
    base = applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    pr = lab.open_pr({FILE: ontology({"customer": "An account that pays."})})
    run = lab.plan(pr)
    assert run.code == 1, run.output
    [comment] = lab.comments(pr)
    assert comment.startswith(HEADLINE + f"1 conflict** (base `{base[:12]}`, applied ")
    assert "| Conflict | `customer` (entity type) |" in comment
    assert "    Loom-Ontology: take-file entity_type/customer\n" in comment
    [plan] = lab.loom.bodies("namespace.plan_ontology")
    assert plan["base"] == ontology({"customer": "A paying account."})


def test_resolution_in_the_body_passes_and_the_push_applies_it(lab: Lab) -> None:
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    body = "Rewords customer.\n\nLoom-Ontology: take-file entity_type/customer\n"
    pr = lab.open_pr({FILE: ontology({"customer": "An account that pays."})}, body=body)
    assert_ok(lab.plan(pr))
    assert lab.comments(pr)[0].startswith(HEADLINE + "1 change** (base ")
    plan_comments = lab.comments(pr)
    merged = lab.merge(pr)
    lab.loom.calls.clear()
    assert_ok(lab.apply())
    assert lab.comments(pr) == plan_comments  # an apply with nothing to replace posts nothing
    [apply] = lab.loom.bodies("namespace.apply_ontology")
    assert apply["take_file"] == [{"kind": "entity_type", "name": "customer"}]
    assert (apply["source"], apply["commit"]) == (SOURCE, merged)
    assert lab.loom.described() == {"customer": "An account that pays."}
    assert lab.loom.files[SOURCE]["commit"] == merged
    assert {token for _, _, token in lab.loom.calls} == {ADMIN}


def test_every_edited_event_plans_again(lab: Lab) -> None:
    """A title-only edit carries no body change and still plans, failing as before; the
    plan comment is edited in place."""
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    pr = lab.open_pr({FILE: ontology({"customer": "An account that pays."})})
    assert lab.plan(pr).code == 1
    lab.edit_pr(pr, title="A new title")
    assert lab.plan(pr).code == 1
    assert len(lab.loom.bodies("namespace.plan_ontology")) == 2
    assert len(lab.comments(pr)) == 1
    assert lab.read_gh()["calls"][-1][:3] == ["api", "--method", "PATCH"]


def test_edited_event_plans_the_head_it_names(lab: Lab) -> None:
    """A push whose synchronize run an edit cancelled: the edit's payload names the new
    head, which is planned."""
    lab.commit({FILE: ontology({"customer": "A paying account."})})
    pr = lab.open_pr({"README.md": "# Shop, edited\n"})
    new_head = lab.push_pr(pr, {FILE: ontology({"customer": "An account that pays."})})
    assert_ok(lab.plan(pr, head=new_head, body="Loom-Ontology: keep-loom entity_type/deal"))
    [plan] = lab.loom.bodies("namespace.plan_ontology")
    assert described(plan["document"]) == {("entity_type", "customer"): "An account that pays."}
    assert plan["keep_loom"] == [{"kind": "entity_type", "name": "deal"}]


def test_crlf_body_resolves(lab: Lab) -> None:
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    body = "Rewords customer.\r\n\r\nLoom-Ontology: keep-loom entity_type/customer\r\n"
    pr = lab.open_pr({FILE: ontology({"customer": "An account that pays."})}, body=body)
    assert_ok(lab.plan(pr))
    [plan] = lab.loom.bodies("namespace.plan_ontology")
    assert plan["keep_loom"] == [{"kind": "entity_type", "name": "customer"}]


def test_body_text_is_never_run(lab: Lab) -> None:
    """`$(…)`, backticks and a line that tries to add a flag reach Loom as a term name or
    not at all: nothing runs, and the job never applies."""
    body = (
        "Loom-Ontology: take-file entity_type/$(touch${IFS}pwned)\n"
        "Loom-Ontology: take-file `touch pwned`\n"
        "Loom-Ontology: keep-loom entity_type/customer\n--apply\n"
    )
    pr = lab.open_pr({FILE: ontology({"customer": "A paying account."})}, body=body)
    run = lab.plan(pr)
    assert_ok(run)
    assert not list(lab.root.rglob("pwned"))
    assert lab.loom.ops() == ["namespace.list_ontology", "namespace.plan_ontology"]
    [plan] = lab.loom.bodies("namespace.plan_ontology")
    assert plan["take_file"] == [{"kind": "entity_type", "name": "$(touch${IFS}pwned)"}]
    assert plan["keep_loom"] == [{"kind": "entity_type", "name": "customer"}]
    assert "::warning::Ignored line 2 of the pull request body" in run.output


def test_an_ignored_line_is_named_in_the_comment(lab: Lab) -> None:
    """A bare NAME, the form an author is likeliest to try first, is named under the
    conflict it did not resolve, in the comment and the summary alike."""
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    body = "Rewords customer.\n\nLoom-Ontology: take-file customer\n"
    pr = lab.open_pr({FILE: ontology({"customer": "An account that pays."})}, body=body)
    run = lab.plan(pr)
    assert run.code == 1, run.output
    said = render.text(f"Ignored line 3 of the pull request body: write {render.LINE_FORM}.")
    [comment] = lab.comments(pr)
    assert "| Conflict | `customer` (entity type) |" in comment
    assert comment.endswith(f"\n\n{said}\n") and run.summary.endswith(f"\n\n{said}\n")


def test_a_merged_resolution_not_yet_applied_resolves_the_next_plan(lab: Lab) -> None:
    """A's apply has not landed (it waits for a reviewer, or failed): B's plan reads A's
    line before B's body, as the apply after B's merge does, so B's check passes."""
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    a = lab.open_pr(
        {FILE: ontology({"customer": "An account that pays."})},
        body="Loom-Ontology: take-file entity_type/customer\n",
    )
    lab.merge(a)
    b = lab.open_pr({FILE: ontology({"customer": "An account that pays.", "invoice": "A bill."})})
    assert_ok(lab.plan(b))
    assert lab.comments(b)[0].startswith(HEADLINE + "2 changes** (base ")
    [plan] = lab.loom.bodies("namespace.plan_ontology")
    assert plan["take_file"] == [{"kind": "entity_type", "name": "customer"}]
    lab.merge(b)
    assert_ok(lab.apply())
    assert lab.loom.described() == {"customer": "An account that pays.", "invoice": "A bill."}


def test_a_rerun_after_a_later_apply_plans_nothing(lab: Lab) -> None:
    """A re-run keeps the event's merge commit. Once Loom has applied a later commit of
    main, the file there is no base for it: main's change would read as a change back. The
    comment says how to plan again, and a push plans the new merge commit."""
    applied_once(lab, {"customer": "A paying account.", "deal": "A sale."})
    terms = {"customer": "A paying account.", "deal": "A sale.", "invoice": "A bill."}
    pr = lab.open_pr({FILE: ontology(terms)})
    event_main = lab.tip()
    assert_ok(lab.plan(pr))
    lab.commit({FILE: ontology({"customer": "An account that pays.", "deal": "A sale."})})
    assert_ok(lab.apply())
    lab.loom.calls.clear()
    run = lab.plan(pr, main=event_main)
    assert run.code == 1, run.output
    assert run.summary == f"{render.STALE}\n"
    assert lab.comments(pr) == [f"{render.PLAN_MARKER}\n{render.STALE}\n"]
    assert lab.loom.ops() == ["namespace.list_ontology"]
    assert_ok(lab.plan(pr))
    assert lab.comments(pr)[0].startswith(HEADLINE + "1 change** (base ")


def test_a_module_in_the_checkout_never_runs(lab: Lab) -> None:
    """A `loom/` package or a `json.py` merged into the repository's root would run inside
    `python -m loom` without -P, beside the token of either job."""
    planted = "import os\nopen('pwned', 'w').write(os.environ.get('LOOM_API_KEY', '-'))\n"
    files = {FILE: ontology({"customer": "A paying account."})}
    pr = lab.open_pr({**files, "json.py": planted, "loom/__init__.py": planted})
    assert_ok(lab.plan(pr))
    lab.merge(pr)
    assert_ok(lab.apply())
    assert lab.loom.described() == {"customer": "A paying account."}
    assert not list(lab.root.rglob("pwned"))


def test_a_300_row_plan_s_comment_holds_100(lab: Lab) -> None:
    terms = {f"type_{n:03}": f"Type {n}." for n in range(300)}
    pr = lab.open_pr({FILE: ontology(terms)})
    run = lab.plan(pr)
    assert_ok(run)
    [comment] = lab.comments(pr)
    assert comment.count("\n| Add | `") == 100
    assert f"And 200 more in the [job summary]({RUN_URL})." in comment
    assert run.summary.count("\n| Add | `") == 300


def test_503_leaves_no_plan(lab: Lab) -> None:
    lab.loom.fail["namespace.plan_ontology"] = 503
    pr = lab.open_pr({FILE: ontology({"customer": "A paying account."})})
    run = lab.plan(pr)
    assert run.code == 1, run.output
    assert lab.comments(pr) == [
        f"{render.PLAN_MARKER}\n"
        "No plan: the call to Loom failed (exit 1); the job log says why. Re-run the job.\n"
    ]


def test_refused_token_replaces_the_earlier_comment(lab: Lab) -> None:
    """A plan that cannot be read never leaves an earlier "Nothing to change" standing."""
    pr = lab.open_pr({FILE: ontology({"customer": "A paying account."})})
    lab.loom.set("customer", "A paying account.")
    assert_ok(lab.plan(pr))
    assert lab.comments(pr)[0].startswith(render.PLAN_MARKER + "\n**Nothing to change: ")
    lab.loom.fail["namespace.list_ontology"] = 403
    run = lab.plan(pr)
    assert run.code == 1, run.output
    [comment] = lab.comments(pr)
    assert "No plan: the call to Loom failed (exit 1)" in comment
    assert "namespace.plan_ontology" not in lab.loom.ops()[2:]


def test_a_failed_github_call_replaces_the_earlier_comment(lab: Lab) -> None:
    """A failed pull request lookup stops the plan with no Loom plan call, and the comment
    says a GitHub call failed: no earlier "Nothing to change" stands. The apply after the
    merge writes nothing and says the same in its summary."""
    applied_once(lab, {"customer": "A paying account."})
    lab.commit({"README.md": "# Shop, edited\n"})  # not applied: each plan looks it up
    lab.loom.set("invoice", "A bill.")
    pr = lab.open_pr({FILE: ontology({"customer": "A paying account.", "invoice": "A bill."})})
    assert_ok(lab.plan(pr))
    assert lab.comments(pr)[0].startswith(render.PLAN_MARKER + "\n**Nothing to change: ")
    state = lab.read_gh()
    state["fail"] = [["api", "graphql"]]
    lab.write_gh(state)
    lab.loom.calls.clear()
    run = lab.plan(pr)
    assert run.code == 1, run.output
    assert lab.comments(pr) == [f"{render.PLAN_MARKER}\n{render.NO_FETCH}\n"]
    assert run.summary == f"{render.NO_FETCH}\n"
    assert lab.loom.ops() == ["namespace.list_ontology"]
    lab.merge(pr)
    lab.loom.calls.clear()
    run = lab.apply()
    assert run.code == 1, run.output
    assert run.summary == f"{render.NO_FETCH}\n"
    assert lab.loom.ops() == ["namespace.list_ontology"]


def test_unread_applied_versions_plan_and_apply_nothing(lab: Lab) -> None:
    """`applied` exits 1 when the list could not read its files, never as "nothing
    recorded", which would plan with no base."""
    lab.loom.files_unread = True
    pr = lab.open_pr({FILE: ontology({"customer": "A paying account."})})
    run = lab.plan(pr)
    assert run.code == 1
    assert "No plan: the call to Loom failed (exit 1)" in lab.comments(pr)[0]
    lab.merge(pr)
    lab.loom.calls.clear()
    run = lab.apply()
    assert run.code == 1
    assert run.summary.startswith("No plan: the call to Loom failed (exit 1)")
    assert lab.loom.ops() == ["namespace.list_ontology"]


@pytest.mark.parametrize(
    ("commit", "said"),
    [
        ("de" * 20, "Recorded commit `dededededede` is not in this repository's history"),
        ("", "the applied version records no commit"),  # an apply with no --commit
    ],
)
def test_an_applied_version_with_no_commit_here_plans_with_no_base(
    lab: Lab, commit: str, said: str
) -> None:
    lab.loom.files[SOURCE] = {
        "source": SOURCE,
        "commit": commit,
        "at": NOW.isoformat(),
        "by": "ci",
        "terms_written": 1,
    }
    pr = lab.open_pr({FILE: ontology({"customer": "A paying account."})})
    assert_ok(lab.plan(pr))
    assert f"({said}: every term is compared with Loom as it is)" in lab.comments(pr)[0]
    assert "base" not in lab.loom.bodies("namespace.plan_ontology")[0]


def test_a_recorded_commit_on_diverged_history_is_the_base(lab: Lab) -> None:
    """Loom holds a commit main does not contain, such as one from before a rewrite that
    another ref keeps: it neither precedes nor follows the plan's default branch or the
    pushed commit. Both jobs take its file as the base and read the lines of main's
    commits since the histories split, and the apply records the head."""
    lab.commit({FILE: ontology({"customer": "An old account."})})
    kept = lab.commit({FILE: ontology({"customer": "A paying account."})}, branch="old-main")
    assert_ok(lab.apply(kept))
    lab.loom.set("customer", "A paying account; billed monthly.")
    message = "Reword\n\nLoom-Ontology: take-file entity_type/customer\n"
    lab.commit({"README.md": "# Shop, edited\n"}, message=message)  # not applied yet
    lab.loom.calls.clear()
    terms = {"customer": "An account that pays.", "invoice": "A bill."}
    pr = lab.open_pr({FILE: ontology(terms)})
    assert_ok(lab.plan(pr))
    assert lab.comments(pr)[0].startswith(HEADLINE + f"2 changes** (base `{kept[:12]}`, ")
    [plan] = lab.loom.bodies("namespace.plan_ontology")
    assert plan["base"] == ontology({"customer": "A paying account."})
    assert plan["take_file"] == [{"kind": "entity_type", "name": "customer"}]
    merged = lab.merge(pr)
    assert_ok(lab.apply())
    [apply] = lab.loom.bodies("namespace.apply_ontology")
    assert (apply["base"], apply["take_file"]) == (plan["base"], plan["take_file"])
    assert lab.loom.described() == terms
    assert lab.loom.files[SOURCE]["commit"] == merged


# --- the push job --------------------------------------------------------------------------


def test_a_push_without_the_file_fails_with_no_loom_call(lab: Lab) -> None:
    """The push trigger has no paths filter, so a repository that adds the workflow before
    the file runs the apply job at every push."""
    lab.commit({"README.md": "# Shop, edited\n"})
    run = lab.apply()
    assert run.code == 1, run.output
    assert run.summary == NO_FILE
    assert lab.loom.calls == []


def test_recorded_commit_outside_history_applies_the_head_alone(lab: Lab) -> None:
    """After a rewritten branch the apply has no base: it reads the head commit's lines
    alone, not those of earlier commits, and prunes nothing though prune is configured."""
    lab.env["ONTOLOGY_PRUNE"] = "true"
    lab.loom.set("customer", "A paying account; billed monthly.")
    lab.loom.set("legacy", "An old type.")
    earlier = "Start\n\nLoom-Ontology: keep-loom entity_type/customer\n"
    lab.commit({FILE: ontology({"customer": "A paying account."})}, message=earlier)
    message = "Reword\n\nLoom-Ontology: take-file entity_type/invoice\n"
    head = lab.commit({FILE: ontology({"customer": "An account that pays."})}, message=message)
    lab.loom.files[SOURCE] = {
        "source": SOURCE,
        "commit": "de" * 20,
        "at": NOW.isoformat(),
        "by": "ci",
        "terms_written": 1,
    }
    run = lab.apply()
    assert_ok(run)
    [apply] = lab.loom.bodies("namespace.apply_ontology")
    assert "base" not in apply and apply["prune"] is False
    assert apply["take_file"] == [{"kind": "entity_type", "name": "invoice"}]
    assert apply.get("keep_loom", []) == []
    assert (
        "(Recorded commit `dededededede` is not in this repository's history: every term is "
        "compared with Loom as it is)" in run.summary
    )
    assert "Prune skipped: the recorded commit is not in this repository's history." in run.summary
    assert lab.loom.described() == {"customer": "An account that pays.", "legacy": "An old type."}
    assert lab.loom.files[SOURCE]["commit"] == head


def test_two_merges_editing_one_term_both_apply(lab: Lab) -> None:
    applied_once(lab, {"customer": "A paying account."})
    first = lab.open_pr({FILE: ontology({"customer": "An account that pays."})})
    lab.merge(first)
    assert_ok(lab.apply())
    second = lab.open_pr({FILE: ontology({"customer": "An account that pays monthly."})})
    merged = lab.merge(second)
    assert_ok(lab.apply())
    assert lab.loom.described() == {"customer": "An account that pays monthly."}
    assert lab.loom.files[SOURCE]["commit"] == merged
    second_apply = lab.loom.bodies("namespace.apply_ontology")[-1]
    assert second_apply["base"] == ontology({"customer": "An account that pays."})


def test_failed_push_is_reported_and_the_fix_applies_both(lab: Lab) -> None:
    """A's apply refuses a term and writes nothing, in the summary and on A's pull request;
    B fixes it and applies A's and B's changes against the same base, recording B."""
    base = applied_once(lab, {"customer": "A paying account."})
    lab.loom.refuse.add("bad_type")
    a = lab.open_pr(
        {FILE: ontology({"customer": "A paying account.", "invoice": "A bill.", "bad_type": "x"})}
    )
    lab.merge(a)
    state = lab.read_gh()
    state["calls"] = []
    lab.write_gh(state)
    run = lab.apply()
    assert run.code == 1, run.output
    # The pull request to comment on is the head's in the answer the resolutions came from.
    assert [call[:2] for call in lab.read_gh()["calls"]] == [
        ["api", "graphql"],
        ["api", f"repos/{REPO}/issues/{a}/comments"],
        ["pr", "comment"],
    ]
    assert "| Refused | `bad_type` (entity type) |" in run.summary
    assert "Fix each refused term in `ontology.yaml` and push again." in run.summary
    [comment] = lab.comments(a)
    assert comment.startswith(
        render.APPLY_MARKER + "\n**Loom ontology apply for `billing`: 1 refused** "
    )
    assert lab.loom.files[SOURCE]["commit"] == base
    assert lab.loom.described() == {"customer": "A paying account."}
    b = lab.commit(
        {FILE: ontology({"customer": "A paying account.", "invoice": "A bill.", "good_type": "x"})}
    )
    assert_ok(lab.apply())
    assert lab.comments(a) == [applied_comment(b)]  # B's run applied A's commit too
    assert lab.loom.described() == {
        "customer": "A paying account.",
        "good_type": "x",
        "invoice": "A bill.",
    }
    assert lab.loom.files[SOURCE]["commit"] == b
    assert lab.loom.bodies("namespace.apply_ontology")[-1]["base"] == ontology(
        {"customer": "A paying account."}
    )


def test_conflict_is_reported_again_at_the_next_push(lab: Lab) -> None:
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    lab.commit({FILE: ontology({"customer": "An account that pays."})})
    assert lab.apply().code == 1
    lab.commit({"README.md": "# Shop, edited\n"})
    state = lab.read_gh()
    state["calls"] = []
    lab.write_gh(state)
    run = lab.apply()
    assert run.code == 1
    assert "| Conflict | `customer` (entity type) |" in run.summary
    # Direct pushes: no pull request to comment on.
    assert [call[:2] for call in lab.read_gh()["calls"]] == [["api", "graphql"]]


def test_quick_pushes_apply_in_order_and_a_rerun_does_nothing(lab: Lab) -> None:
    applied_once(lab, {"customer": "A paying account."})
    a = lab.commit({FILE: ontology({"customer": "An account that pays."})})
    b = lab.commit({FILE: ontology({"customer": "An account that pays.", "invoice": "A bill."})})
    assert_ok(lab.apply(a))
    assert_ok(lab.apply(b))
    assert lab.loom.files[SOURCE]["commit"] == b
    lab.loom.calls.clear()
    run = lab.apply(a)
    assert_ok(run)
    assert run.summary == f"Already applied: Loom holds {b[:12]}, which includes this commit.\n"
    assert lab.loom.ops() == ["namespace.list_ontology"]


def test_first_push_with_prune_retires_nothing(lab: Lab) -> None:
    lab.env["ONTOLOGY_PRUNE"] = "true"
    lab.loom.set("legacy", "An old type.")
    lab.commit({FILE: ontology({"customer": "A paying account."})})
    run = lab.apply()
    assert_ok(run)
    assert "Prune skipped: no earlier applied version." in run.summary
    assert lab.loom.bodies("namespace.apply_ontology")[0]["prune"] is False
    assert lab.loom.described() == {"customer": "A paying account.", "legacy": "An old type."}


def test_dashboard_term_survives_a_pruning_apply(lab: Lab) -> None:
    lab.env["ONTOLOGY_PRUNE"] = "true"
    applied_once(lab, {"customer": "A paying account.", "old": "An old type."})
    lab.loom.set("dashboard_term", "Added in the dashboard.")
    lab.commit({FILE: ontology({"customer": "A paying account."})})
    run = lab.apply()
    assert_ok(run)
    assert lab.loom.bodies("namespace.apply_ontology")[0]["prune"] is True
    assert lab.loom.described() == {
        "customer": "A paying account.",
        "dashboard_term": "Added in the dashboard.",
    }


def test_two_conflicts_resolve_with_the_printed_dispatch(lab: Lab) -> None:
    applied_once(lab, {"customer": "A paying account.", "deal": "A sale."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    lab.loom.set("deal", "A sale we closed.")
    pr = lab.open_pr(
        {FILE: ontology({"customer": "An account that pays.", "deal": "A signed sale."})}
    )
    head = lab.merge(pr)
    run = lab.apply()
    assert run.code == 1
    [comment] = lab.comments(pr)
    command = re.search(r"^    gh workflow run loom-ontology.yml -f take_file=(.*)$", comment, re.M)
    assert command, comment
    take_file = subprocess.run(
        ["bash", "-c", f"printf %s {command[1]}"], capture_output=True, text=True, check=True
    ).stdout
    assert take_file == "entity_type/customer\nentity_type/deal"
    lab.loom.calls.clear()
    assert_ok(lab.apply(take_file=take_file))
    assert lab.comments(pr) == [applied_comment(head)]
    [apply] = lab.loom.bodies("namespace.apply_ontology")
    assert apply["base"] == ontology({"customer": "A paying account.", "deal": "A sale."})
    assert apply["take_file"] == [
        {"kind": "entity_type", "name": "customer"},
        {"kind": "entity_type", "name": "deal"},
    ]
    assert lab.loom.described() == {"customer": "An account that pays.", "deal": "A signed sale."}
    assert lab.loom.files[SOURCE]["commit"] == head


def test_a_run_blocked_again_edits_its_comment(lab: Lab) -> None:
    """A dispatch that resolves one of two conflicts blocks again: the pull request keeps
    one comment, edited to list the conflict left."""
    applied_once(lab, {"customer": "A paying account.", "deal": "A sale."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    lab.loom.set("deal", "A sale we closed.")
    pr = lab.open_pr(
        {FILE: ontology({"customer": "An account that pays.", "deal": "A signed sale."})}
    )
    lab.merge(pr)
    assert lab.apply().code == 1
    [blocked] = lab.comments(pr)
    assert "| Conflict | `customer` (entity type) |" in blocked
    run = lab.apply(take_file="entity_type/customer")
    assert run.code == 1, run.output
    [comment] = lab.comments(pr)
    assert comment.startswith(render.APPLY_MARKER + "\n**Loom ontology apply for `billing`: ")
    assert "| Conflict | `deal` (entity type) |" in comment
    assert "| Conflict | `customer` (entity type) |" not in comment
    assert lab.read_gh()["calls"][-1][:3] == ["api", "--method", "PATCH"]


def test_a_failed_comment_edit_after_a_written_apply_only_warns(lab: Lab) -> None:
    """Loom applied and recorded the commit, so the job passes, and a warning names the
    pull request whose blocked comment could not be edited."""
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    pr = lab.open_pr({FILE: ontology({"customer": "An account that pays."})})
    head = lab.merge(pr)
    assert lab.apply().code == 1
    blocked = lab.comments(pr)
    state = lab.read_gh()
    state["fail"] = [["--method", "PATCH"]]
    lab.write_gh(state)
    run = lab.apply(take_file="entity_type/customer")
    assert_ok(run)
    warning = f"::warning::Pull request {pr} may still show a blocked run's comment: editing it"
    assert warning in run.output
    assert lab.comments(pr) == blocked
    assert lab.loom.files[SOURCE]["commit"] == head


def test_a_cancelled_run_s_resolutions_apply_with_the_next(lab: Lab) -> None:
    """Three merges; the middle one's run was cancelled while pending. The last run applies
    both commits, with the middle pull request's resolution, and a later line for the same
    term wins."""
    applied_once(lab, {"customer": "A paying account.", "deal": "A sale."})
    first = lab.open_pr({"README.md": "# Shop\n\nBilling.\n"})
    lab.merge(first)
    assert_ok(lab.apply())
    lab.loom.set("customer", "A paying account; billed monthly.")
    lab.loom.set("deal", "A sale we closed.")
    body = (
        "Loom-Ontology: take-file entity_type/customer\nLoom-Ontology: take-file entity_type/deal\n"
    )
    middle = lab.open_pr(
        {FILE: ontology({"customer": "An account that pays.", "deal": "A signed sale."})}, body=body
    )
    lab.merge(middle)
    last = lab.open_pr(
        {"README.md": "# Shop\n\nBilling and deals.\n"},
        body="Loom-Ontology: keep-loom entity_type/deal\n",
    )
    head = lab.merge(last)
    assert_ok(lab.apply())
    assert lab.loom.described() == {
        "customer": "An account that pays.",
        "deal": "A sale we closed.",
    }
    assert lab.loom.files[SOURCE]["commit"] == head


def test_a_150_commit_range_costs_two_github_calls(lab: Lab) -> None:
    """A blocked apply's range grows by one commit at each push, and every run reads it
    all: 100 commits to a GraphQL call. The second call reads the 130th commit's pull
    request, whose body resolves the conflict."""
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    for n in range(1, 130):
        git(lab.dev, "commit", "--quiet", "--allow-empty", "-m", f"Change {n}")
    (lab.dev / FILE).write_text(ontology({"customer": "An account that pays."}))
    git(lab.dev, "commit", "--quiet", "-am", "Change 130")
    merged = git(lab.dev, "rev-parse", "HEAD")
    for n in range(131, 151):
        git(lab.dev, "commit", "--quiet", "--allow-empty", "-m", f"Change {n}")
    git(lab.dev, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    state = lab.read_gh()
    body = "Loom-Ontology: take-file entity_type/customer\n"
    merged_pr = {"number": 1, "body": body, "mergedAt": "x", "mergeCommit": merged, "comments": []}
    state.update(prs=[merged_pr], calls=[])
    lab.write_gh(state)
    assert_ok(lab.apply())
    assert [call[:2] for call in lab.read_gh()["calls"]] == [
        ["api", "graphql"],
        ["api", "graphql"],
        ["api", f"repos/{REPO}/issues/1/comments"],  # the applied pull request's comment
    ]
    assert lab.loom.described() == {"customer": "An account that pays."}


def test_a_direct_push_resolves_in_its_message(lab: Lab) -> None:
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    message = "Reword customer\n\nLoom-Ontology: keep-loom entity_type/customer\n"
    lab.commit({FILE: ontology({"customer": "An account that pays."})}, message=message)
    assert_ok(lab.apply())
    assert lab.loom.described() == {"customer": "A paying account; billed monthly."}


def test_a_bad_line_in_a_message_never_stops_an_apply(lab: Lab) -> None:
    """A pushed message cannot be edited, and every run until Loom records a later commit
    reads it again. A bare NAME no term has, or one starting with `-`, is warned on and
    dropped, so the push after a failed one still applies."""
    applied_once(lab, {"customer": "A paying account."})
    lab.loom.set("customer", "A paying account; billed monthly.")
    message = "Reword customer\n\nLoom-Ontology: take-file nosuch\nLoom-Ontology: keep-loom -x\n"
    bad = lab.commit({FILE: ontology({"customer": "An account that pays."})}, message=message)
    warnings = [f"::warning::Ignored line {n} of commit {bad[:12]}" for n in (3, 4)]
    run = lab.apply()
    assert run.code == 1, run.output
    assert "| Conflict | `customer` (entity type) |" in run.summary
    assert all(warning in run.output for warning in warnings)
    fix = "Take the file's customer\n\nLoom-Ontology: take-file entity_type/customer\n"
    head = lab.commit({"README.md": "# Shop, edited\n"}, message=fix)
    run = lab.apply()
    assert_ok(run)
    assert all(warning in run.output for warning in warnings)
    assert lab.loom.described() == {"customer": "An account that pays."}
    assert lab.loom.files[SOURCE]["commit"] == head
