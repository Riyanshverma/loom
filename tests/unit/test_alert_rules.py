"""The chart's alert rules (deploy/helm/loom/rules/*.rules.yaml), their promtool tests and
their runbooks, read as files; no helm runs here (scripts/gates/helm_alerts.py checks the
render, `make check-alerts` runs promtool).

Each rule carries a severity, the release's job and a runbook link; each vector selector
selects the release's job; no expression names a tenant label; each series it reads is a
name an OTLP-to-Prometheus export gives a registered instrument; and each alert has a
runbook section and a firing and a quiet promtool case."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from scripts.gates.alerts_promtool import FAST_BURN, RENDERED, at_critical
from scripts.gates.server_fault_promtool import PAGE, expression

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "loom"
RULES = CHART / "rules"
ALERTS_PAGE = ROOT / "docs" / "operations" / "alerts.md"

SEVERITIES = {"critical", "high", "warning", "info"}
# The labels a rule may select by, group by or let through to its alert: each takes a
# closed set of values, `instance` one per process, `replica` one per ClickHouse server,
# `heir` one per workers pod, `unit` one per org limit.
CLOSED = {
    "job",
    "tier",
    "owner",
    "severity",
    "worker",
    "outcome",
    "table",
    "kind",
    "method_class",
    "source",
    "state",
    "holder",
    "loom_status_class",
    "loom_slo_class",
    "loom_over_budget",
    "loom_error_code",
    "loom_surface",
    "loom_transport",
    "reason",
    "instance",
    "pod",
    "index",
    "replica",
    "heir",
    "scope",
    "unit",
    # The Slack follow gauge's check: walk, recent_replies or notice_overdue.
    "check",
    # The transcriber queue-age gauge's format and route: audio or video, up or down.
    "format",
    "route",
    # The erasure saga gauges' scope type: one of the five erasure scopes.
    "scope_type",
    # The rerank metrics' endpoint: a configured endpoint's name or a builtin's kind.
    "endpoint",
    # A backup's table group: governance, memory or content.
    "table_group",
    # The search leg CPU gauges' leg (`leg_work.SEARCH_LEGS`) and exported quantile.
    "leg",
    "quantile",
    # An answer's support grade and whether a citation or a name failed its check.
    "grade",
    "check_failed",
    # The decision stratum gauge's origin: meeting, chat, email, issue or document.
    "origin",
    # An `after_write.schedule` step's name: a fixed one, or an op's name with a fixed
    # suffix, such as `<op>.follow` or `<op>.drop-undeclared`.
    "step",
}
JOB = 'job="__JOB__"'
# The job `make check-alerts` renders (release loom in namespace loom), and another
# release beside it.
TEST_JOB = "loom/loom.loom"
OTHER_JOB = "loom/other"
PLACEHOLDER = re.compile(r"__[A-Z0-9_]+__")
KEYWORDS = {"and", "or", "unless", "bool", "offset", "group_left", "group_right"}
LABEL_LISTS = re.compile(r"\b(?:by|without|on|ignoring|group_left|group_right)\s*\(([^)]*)\)")
TOKENS = re.compile(
    r"(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)?\s*(?P<selector>\{[^}]*\})"
    r"|(?P<ident>[A-Za-z_:][A-Za-z0-9_:]*)"
)
MATCHER = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:=~|!~|!=|=)")
# A selector, or a string argument (label_replace's) outside one.
SELECTOR_OR_STRING = re.compile(r'\{[^}]*\}|"[^"]*"')

# The OTLP receiver's unit suffixes (prometheus/otlptranslator); an annotation unit
# ({entry}) adds none, and unit 1 none but `_ratio` on a gauge.
UNIT_SUFFIXES = {"s": "seconds", "ms": "milliseconds", "By": "bytes", "1": ""}


def prometheus_names(name: str, kind: str, unit: str) -> set[str]:
    """The series Prometheus's OTLP receiver stores an instrument under, by its default
    translation (UnderscoreEscapingWithSuffixes)."""
    tokens = [t for t in re.split(r"[^A-Za-z0-9:]+", name) if t]
    suffix = "" if not unit or "{" in unit else UNIT_SUFFIXES.get(unit, unit)
    if suffix and suffix not in tokens:
        tokens.append(suffix)
    if kind in ("counter", "observable_counter"):
        tokens = [t for t in tokens if t != "total"] + ["total"]
    if unit == "1" and kind in ("gauge", "observable_gauge"):
        tokens = [t for t in tokens if t != "ratio"] + ["ratio"]
    base = "_".join(tokens)
    if kind == "histogram":
        return {f"{base}_bucket", f"{base}_count", f"{base}_sum"}
    return {base}


class _Meter:
    """Records every instrument made on it: name, kind and unit."""

    def __init__(self) -> None:
        self.made: dict[str, tuple[str, str]] = {}

    def __getattr__(self, attr: str) -> Any:
        if not attr.startswith("create_"):
            raise AttributeError(attr)

        def make(name: str, *_: Any, unit: str = "", **__: Any) -> _Meter:
            self.made[name] = (attr.removeprefix("create_"), unit)
            return self

        return make

    def add(self, *_: Any, **__: Any) -> None:
        """Instruments made on the meter are the meter."""

    def record(self, *_: Any, **__: Any) -> None:
        """Instruments made on the meter are the meter."""


@pytest.fixture
def instruments(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, tuple[str, str]]]:
    """Every instrument a server process makes at startup, Postgres ones included. The
    registrations keep their instruments in module globals, restored afterwards."""
    from server.observability import metrics, metrics_gauges, otel, pg_pipeline, roots
    from server.settings import settings

    monkeypatch.setattr(settings, "pg_dsn", "postgres://loom@pg/loom")
    modules: list[ModuleType] = [otel, metrics, metrics_gauges, pg_pipeline, roots]
    saved = [(m, dict(vars(m))) for m in modules]
    try:
        meter = _Meter()
        metrics._initialized = False
        otel.init_request_instruments(meter)
        metrics.init_domain_metrics(meter)
        metrics_gauges.register_state_gauges(
            meter,
            ch_probe=dict,
            code_probe=dict,
            storage_probe=dict,
            agent_trusts_probe=dict,
            index_cache_probe=dict,
            slack_follow_probe=dict,
            unshare_probe=dict,
            requalify_probe=dict,
            recording_stall_probe=dict,
            permission_recheck_probe=dict,
            backup_probe=dict,
            restore_drill_probe=dict,
            replicas_probe=dict,
            search_leg_probe=dict,
            decision_strata_probe=dict,
        )
        yield meter.made
    finally:
        for module, before in saved:
            vars(module).update(before)


def _groups() -> dict[str, list[dict[str, Any]]]:
    out = {}
    for path in sorted(RULES.glob("*.rules.yaml")):
        (group,) = yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]
        out[path.name] = group["rules"]
    return out


def _rules() -> list[dict[str, Any]]:
    return [r for rules in _groups().values() for r in rules]


def _tests() -> dict[str, dict[str, Any]]:
    return {
        p.name: yaml.safe_load(p.read_text(encoding="utf-8"))
        for p in sorted((RULES / "tests").glob("*.test.yaml"))
    }


def rule_problems(rule: dict[str, Any]) -> list[str]:
    alert = rule.get("alert", "?")
    labels = rule.get("labels", {})
    notes = rule.get("annotations", {})
    problems = []
    if labels.get("severity") not in SEVERITIES:
        problems.append(f"{alert}: severity {labels.get('severity')!r}")
    if labels.get("job") != "__JOB__":
        problems.append(f"{alert}: no job label")
    missing = {"summary", "description", "runbook_url"} - set(notes)
    if missing:
        problems.append(f"{alert}: no {sorted(missing)}")
    if notes.get("runbook_url") != f"__RUNBOOK_URL__#{alert.lower()}":
        problems.append(f"{alert}: runbook_url {notes.get('runbook_url')!r}")
    return problems


def selectors(expr: str) -> tuple[list[tuple[str, str]], set[str]]:
    """The (series name, matchers) of each vector selector, and every label the
    expression names in a matcher or a label list."""
    labels = {label.strip() for found in LABEL_LISTS.findall(expr) for label in found.split(",")}
    text = LABEL_LISTS.sub(" ", expr)
    text = SELECTOR_OR_STRING.sub(lambda m: m[0] if m[0].startswith("{") else " ", text)
    text = re.sub(r"\[[^\]]*\]", " ", text)
    text = re.sub(r"\boffset\s+\w+", " ", text)
    found = []
    for m in TOKENS.finditer(text):
        if m["selector"] is not None:
            found.append((m["name"] or "", m["selector"]))
            labels |= set(MATCHER.findall(m["selector"]))
            continue
        ident = m["ident"]
        called = text[m.end() :].lstrip().startswith("(")
        if called or ident in KEYWORDS or PLACEHOLDER.fullmatch(ident):
            continue
        found.append((ident, ""))
    return found, labels - {""}


def expr_problems(expr: str, series: set[str]) -> list[str]:
    found, labels = selectors(expr)
    problems = [f"{name or '{...}'}: no {JOB}" for name, sel in found if JOB not in sel]
    problems += [f"{name}: not a registered series" for name, _ in found if name not in series]
    problems += [f"label {label} is not closed" for label in sorted(labels - CLOSED)]
    return problems


def case_problems(alerts: list[str], tests: dict[str, dict[str, Any]]) -> list[str]:
    firing, quiet = set(), set()
    problems = []
    for file, doc in tests.items():
        for case in doc["tests"]:
            for check in case.get("alert_rule_test", []):
                expected = check.get("exp_alerts") or []
                (firing if expected else quiet).add(check["alertname"])
                for alert in expected:
                    keys = set(alert.get("exp_labels", {}))
                    extra = keys - CLOSED - {"alertname"}
                    if extra:
                        problems.append(f"{file}: {check['alertname']} expects {sorted(extra)}")
    for alert in alerts:
        if alert not in firing:
            problems.append(f"{alert}: no firing case")
        if alert not in quiet:
            problems.append(f"{alert}: no quiet case")
    return problems


def _flat(text: str) -> str:
    return re.sub(r"\s+", "", text.replace(f"{JOB},", "").replace(JOB, ""))


def ratio_matches(expr: str, block: str) -> bool:
    """Whether the rule's expression starts with the page's ratio, job matchers aside."""
    return _flat(expr).startswith(_flat(block))


def test_the_name_helper_follows_the_otlp_translation() -> None:
    assert prometheus_names("loom.process.open_fds", "observable_gauge", "1") == {
        "loom_process_open_fds_ratio"
    }
    assert prometheus_names("loom.worker.passes", "counter", "1") == {"loom_worker_passes_total"}
    assert prometheus_names("loom.pg.oldest_pending_age_s", "observable_gauge", "s") == {
        "loom_pg_oldest_pending_age_s_seconds"
    }
    assert prometheus_names("loom.code.tier_entries", "observable_gauge", "{entry}") == {
        "loom_code_tier_entries"
    }
    assert prometheus_names("loom.pg.search_wait_ms", "histogram", "ms") == {
        "loom_pg_search_wait_ms_milliseconds_bucket",
        "loom_pg_search_wait_ms_milliseconds_count",
        "loom_pg_search_wait_ms_milliseconds_sum",
    }
    # A unit already in the name, `ratio` on a unit-1 gauge and `total` on a counter
    # are not repeated; a cumulative gauge keeps its `total` and gains `ratio`.
    assert prometheus_names("loom.audit.verify_lag_seconds", "observable_gauge", "s") == {
        "loom_audit_verify_lag_seconds"
    }
    assert prometheus_names("loom.pg.table.dead_tuple_ratio", "observable_gauge", "1") == {
        "loom_pg_table_dead_tuple_ratio"
    }
    assert prometheus_names("loom.meter.lost_total", "counter", "1") == {"loom_meter_lost_total"}
    assert prometheus_names("loom.ch.pool.overloaded_total", "observable_gauge", "1") == {
        "loom_ch_pool_overloaded_total_ratio"
    }


def test_every_rule_has_a_severity_its_job_and_a_runbook() -> None:
    rules = _rules()
    names = [r["alert"] for r in rules]
    assert len(names) == len(set(names))
    assert [p for r in rules for p in rule_problems(r)] == []
    good = {
        "alert": "LoomX",
        "labels": {"severity": "warning", "job": "__JOB__"},
        "annotations": {"summary": "s", "description": "d", "runbook_url": "__RUNBOOK_URL__#loomx"},
    }
    assert rule_problems(good) == []
    for broken in (
        {**good, "labels": {"job": "__JOB__", "severity": "page"}},
        {**good, "labels": {"severity": "warning"}},
        {**good, "annotations": {"summary": "s", "runbook_url": "__RUNBOOK_URL__#loomx"}},
        {**good, "annotations": {**good["annotations"], "runbook_url": "__RUNBOOK_URL__#other"}},
    ):
        assert rule_problems(broken), broken


def test_every_selector_selects_the_release_and_reads_a_registered_series(
    instruments: dict[str, tuple[str, str]],
) -> None:
    series = {
        n for name, (kind, unit) in instruments.items() for n in prometheus_names(name, kind, unit)
    }
    problems = {r["alert"]: expr_problems(r["expr"], series) for r in _rules()}
    assert {alert: p for alert, p in problems.items() if p} == {}
    assert expr_problems("absent_over_time(loom_process_open_fds_ratio[10m])", series) == [
        f"loom_process_open_fds_ratio: no {JOB}"
    ]
    for name in ("kube_deployment_status_replicas_available", "loom_process_open_fds"):
        assert expr_problems(f"max({name}{{{JOB}}}) > 0", series) == [
            f"{name}: not a registered series"
        ]


def test_no_expression_names_a_tenant_label(instruments: dict[str, tuple[str, str]]) -> None:
    series = {
        n for name, (kind, unit) in instruments.items() for n in prometheus_names(name, kind, unit)
    }
    for expr in (
        f"max by (loom_namespace) (loom_process_open_fds_ratio{{{JOB}}})",
        f'max(loom_process_open_fds_ratio{{{JOB},loom_org="acme"}})',
        f"loom_process_open_fds_ratio{{{JOB}}} / on (loom_pid) loom_process_fd_limit_ratio{{{JOB}}}",
    ):
        assert any("is not closed" in p for p in expr_problems(expr, series)), expr


def test_the_rules_take_only_the_chart_values_as_placeholders() -> None:
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    keys = set(values["alerts"]["prometheusRule"]) - {"enabled", "labels"}
    allowed = {"__JOB__", "__STARTUP_SECONDS__"} | {
        "__" + re.sub(r"(?<!^)(?=[A-Z])", "_", key).upper() + "__" for key in keys
    }
    used = {p for path in RULES.glob("*.rules.yaml") for p in PLACEHOLDER.findall(path.read_text())}
    assert used <= allowed, used - allowed
    assert "__RUNBOOK_URL__" in used


def test_every_alert_has_a_runbook_section_and_a_firing_and_a_quiet_case() -> None:
    alerts = [r["alert"] for r in _rules()]
    headings = set(re.findall(r"^## (\w+)$", ALERTS_PAGE.read_text(encoding="utf-8"), re.M))
    assert [a for a in alerts if a not in headings] == []
    tests = _tests()
    assert case_problems(alerts, tests) == []
    firing_only = {
        "x.test.yaml": {
            "tests": [
                {
                    "alert_rule_test": [
                        {"alertname": "LoomX", "exp_alerts": [{"exp_labels": {"severity": "high"}}]}
                    ]
                }
            ]
        }
    }
    assert case_problems(["LoomX"], firing_only) == ["LoomX: no quiet case"]
    leaky = {
        "x.test.yaml": {
            "tests": [
                {
                    "alert_rule_test": [
                        {"alertname": "LoomX", "exp_alerts": []},
                        {
                            "alertname": "LoomX",
                            "exp_alerts": [{"exp_labels": {"loom_operation": "memory.search"}}],
                        },
                    ]
                }
            ]
        }
    }
    assert case_problems(["LoomX"], leaky) == ["x.test.yaml: LoomX expects ['loom_operation']"]


def test_every_test_series_and_expected_job_is_the_rendered_release() -> None:
    for file, doc in _tests().items():
        assert doc["rule_files"] == [RENDERED], file
        for case in doc["tests"]:
            for series in case["input_series"]:
                jobs = re.findall(r'\bjob="([^"]*)"', series["series"])
                assert jobs in ([TEST_JOB], [OTHER_JOB]), (file, series["series"])
            for check in case.get("alert_rule_test", []):
                for alert in check.get("exp_alerts") or []:
                    assert alert["exp_labels"]["job"] == TEST_JOB, (file, check["alertname"])


@pytest.mark.parametrize(
    ("alert", "long", "short"),
    [("LoomServerFaultFastBurn", "1h", "5m"), ("LoomServerFaultSlowBurn", "6h", "30m")],
)
def test_the_server_fault_burns_read_the_ratio_monitoring_states(
    alert: str, long: str, short: str
) -> None:
    """Each burn compares the page's ratio over its long window, then over its short one."""
    (rule,) = [r for r in _rules() if r["alert"] == alert]
    block = expression(PAGE).replace("[10m]", f"[{long}]")
    assert ratio_matches(rule["expr"], block)
    assert _flat(block.replace(f"[{long}]", f"[{short}]")) in _flat(rule["expr"])
    assert not ratio_matches(rule["expr"], expression(PAGE))
    no_process = block.split("+ (sum(rate(loom_process_refusals_total")[0]
    assert not ratio_matches(rule["expr"], no_process + block[block.index("/\n") :])


def test_the_objectives_cases_move_only_the_latency_fast_burn_to_critical() -> None:
    groups = {"groups": [{"rules": _groups()["objectives.rules.yaml"]}]}
    cases = _tests()["objectives.test.yaml"]
    expected = [
        a["exp_labels"]["severity"]
        for case in cases["tests"]
        for check in case["alert_rule_test"]
        if check["alertname"] == FAST_BURN
        for a in check["exp_alerts"]
    ]
    assert expected and set(expected) == {"warning"}
    at_critical(groups, cases)
    severities = {r["alert"]: r["labels"]["severity"] for r in groups["groups"][0]["rules"]}
    assert severities == {
        FAST_BURN: "critical",
        "LoomLatencyBudgetSlowBurn": "warning",
        "LoomServerFaultFastBurn": "critical",
        "LoomServerFaultSlowBurn": "warning",
    }
    raised = {
        (check["alertname"], a["exp_labels"]["severity"])
        for case in cases["tests"]
        for check in case["alert_rule_test"]
        for a in check["exp_alerts"]
    }
    assert (FAST_BURN, "critical") in raised and (FAST_BURN, "warning") not in raised
    assert ("LoomLatencyBudgetSlowBurn", "warning") in raised
