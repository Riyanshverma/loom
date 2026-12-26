"""namespace.validate — the integrity report an agent calls after writing.

Each check is one query; `count() OVER ()` rides every sample row so a
check costs one round-trip. A failing check lands in `skipped`, the others
still return. Severity totals drive `healthy`; `strict` folds warnings in.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import errors, label_scope
from server.identity.api.models_namespace_catalog import NamespaceValidateInput
from server.identity.app import namespace_ontology
from server.identity.app import namespace_validate as nv
from server.identity.domain import ontology_layers
from server.memory.app import code_link_reads, event_ref_reads
from server.operations import toolsets
from server.transport import mcp_descriptions
from tests.unit.event_ref_fakes import marked, repo_entry

_STALE_LINKS = code_link_reads.stale_links  # the real read, before `_no_code_links`
_SKIP_CAUSE = event_ref_reads.event_stale_skip_cause  # the real one, before `_no_event_refs`
# the checks read from the code links or the event refs rather than with SQL of their own
_CODE_LINK_CHECKS = ("code_links_stale", "code_rename_edits", "event_stale")
# the checks read from the namespace's vocabulary, which a report scoped to keys leaves out
_VOCABULARY_CHECKS = ("ontology_warnings", "types_over_offer")
_KEYS_SCOPED = [f"{check}: keys_scoped" for check in _VOCABULARY_CHECKS]


class _CH:
    """Answers each check by the substring that identifies its SQL."""

    def __init__(self, by_marker: dict[str, Any], code_rows: int = 3):
        self.by_marker = by_marker
        self.code_rows = code_rows
        self.sqls: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.sqls.append(sql)
        self.params.append(params or {})
        for marker, rows in self.by_marker.items():
            if marker in sql:
                if isinstance(rows, Exception):
                    raise rows
                return rows
        return []

    def scoped_keys(self) -> list[Any]:
        """The `keys` bound to each statement that filters on them."""
        return [p.get("keys") for s, p in zip(self.sqls, self.params, strict=True) if "{keys:" in s]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        self.sqls.append(sql)
        return {"n": self.code_rows}


@pytest.fixture(autouse=True)
def _no_code_links(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stale_links(org: str, namespace: str, keys: Any = None, **kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr("server.memory.app.code_link_reads.stale_links", stale_links)


@pytest.fixture(autouse=True)
def _no_vocabulary(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace holds no term of its own: `ontology_warnings` runs and finds nothing."""

    async def load_snapshot(org: str, namespace: str) -> Any:
        return ontology_layers.derive(namespace_ontology._BASE, [])

    monkeypatch.setattr(namespace_ontology, "load_snapshot", load_snapshot)


@pytest.fixture(autouse=True)
def _no_event_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    """`event_stale` runs and finds nothing, whatever repositories are configured."""

    async def skip_cause(org: str, ns: str) -> str:
        return ""

    async def marked_memories(org: str, ns: str, **kw: Any) -> tuple[list[Any], bool]:
        return [], False

    monkeypatch.setattr(event_ref_reads, "event_stale_skip_cause", skip_cause)
    monkeypatch.setattr(event_ref_reads, "marked_memories", marked_memories)


def _inp(**kw: Any) -> NamespaceValidateInput:
    base = {"org": "o", "namespace": "ns"}
    base.update(kw)
    return NamespaceValidateInput(**base)


@pytest.mark.asyncio
async def test_clean_namespace_is_healthy_and_lists_every_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH({})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp())
    assert out.healthy is True
    assert (out.errors, out.warnings, out.infos) == (0, 0, 0)
    names = [f.check for f in out.findings]
    assert set(names) == {*nv._CHECKS, *_CODE_LINK_CHECKS, *nv._CODE_UNLINKED, *_VOCABULARY_CHECKS}
    assert "unresolved_evidence" in names
    assert all(f.count == 0 and f.samples == [] for f in out.findings)
    assert out.skipped == []
    # the identity join is on the FULL tenancy tuple, never the coarse key
    divergent_sql = next(s for s in ch.sqls if "a.ents != b.ents" in s)
    assert "a.session_id = b.session_id" in divergent_sql
    assert "a.memory_key = b.memory_key" in divergent_sql
    # every label place is filled before a statement is sent
    assert not any(label_scope._PLACE.search(s) for s in ch.sqls)


@pytest.mark.asyncio
async def test_total_rides_the_sample_rows_and_samples_are_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [{"total": 42, "memory_key": f"k{i}", "age_days": 30 - i, "peers": 1} for i in range(5)]
    ch = _CH({"status = 'conflicted'": rows})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp(sample_limit=3))
    f = next(x for x in out.findings if x.check == "conflicted_aging")
    assert f.count == 42
    assert len(f.samples) == 3
    assert "total" not in f.samples[0]
    assert f.samples[0]["memory_key"] == "k0"
    assert f.severity == "warning"
    # warnings are advisory by default…
    assert out.warnings == 42 and out.errors == 0 and out.healthy is True
    # …and the sample limit was passed to ClickHouse, not applied only client-side
    assert all(p.get("lim") == 3 for p in ch.params if "lim" in p)


@pytest.mark.asyncio
async def test_error_severity_makes_namespace_unhealthy(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH(
        {
            "a.ents != b.ents": [
                {
                    "total": 2,
                    "memory_key": "x",
                    "memory_entities": ["a"],
                    "embedding_entities": ["b"],
                }
            ]
        }
    )
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp())
    assert out.errors == 2 and out.healthy is False
    f = next(x for x in out.findings if x.check == "divergent_entities")
    assert f.severity == "error" and "memory.update_by_id" in f.detail


@pytest.mark.asyncio
async def test_strict_folds_warnings_into_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH(
        {"valid_to < now()": [{"total": 1, "memory_key": "k", "valid_to": None, "days_past": 3}]}
    )
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    assert (await nv.handle_namespace_validate(_inp())).healthy is True
    assert (await nv.handle_namespace_validate(_inp(strict=True))).healthy is False


@pytest.mark.asyncio
async def test_one_failing_check_is_skipped_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH({"a.created_at AS created_at": RuntimeError("boom")})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp())
    assert out.skipped == ["orphan_vectors: RuntimeError"]
    assert "orphan_vectors" not in [f.check for f in out.findings]
    # every other check, the two read from the code links and the unlinked memories by cause
    others = len(nv._CHECKS) - 1 + len(_VOCABULARY_CHECKS)
    assert len(out.findings) == others + len(_CODE_LINK_CHECKS) + len(nv._CODE_UNLINKED)
    assert out.healthy is True


@pytest.mark.asyncio
async def test_tunables_reach_clickhouse_as_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH({})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    await nv.handle_namespace_validate(
        _inp(conflict_age_seconds=3600, confidence_floor=0.25, embed_grace_seconds=30)
    )
    p = ch.params[0]
    assert (p["age"], p["floor"], p["grace"]) == (3600, 0.25, 30)
    # no interpolation of caller values into SQL text
    assert all("3600" not in s and "0.25" not in s for s in ch.sqls)


def test_registered_on_the_all_listing_with_a_description() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["namespace.validate"]
    assert op.idempotent is True and op.audit is False
    assert op.required_role.name == "VIEWER"
    assert "all" in toolsets.op_toolsets("namespace.validate")
    assert "healthy" in mcp_descriptions.TOOL_DESCRIPTIONS["namespace.validate"]


def test_every_check_names_its_remedy() -> None:
    remedies = (
        "memory.",
        "conflicts.",
        "dashboard",
        "Re-anchor",
        "expire",
        "retention",
        "tombstone",
    )
    for name, (severity, detail, sql) in nv._CHECKS.items():
        assert severity in {"error", "warning", "info"}, name
        assert any(r in detail for r in remedies), name
        # The namespace condition is the request's label condition, filled per run.
        assert "{org:String}" in sql and "/*label*/" in sql and "{lim:UInt32}" in sql, name
        assert "{ns:String}" not in sql, name
        assert "count() OVER ()" in sql, name


@pytest.mark.asyncio
async def test_stale_verification_is_a_warning_naming_memory_verify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH(
        {
            "verified_sha256 != content_sha256": [
                {
                    "total": 2,
                    "memory_key": "deploy_window",
                    "verified_by": "human:alice",
                    "verified_at": None,
                    "attested_days_ago": 4,
                },
            ]
        }
    )
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp())
    f = next(x for x in out.findings if x.check == "stale_verification")
    assert f.severity == "warning" and f.count == 2 and "memory.verify" in f.detail
    sql = next(s for s in ch.sqls if "verified_sha256 != content_sha256" in s)
    # an attestation whose hash cannot be matched is stale, never trusted
    assert "verified_sha256 = ''" in sql and "content_sha256 IN ('', '0')" in sql
    assert out.warnings == 2 and out.healthy is True


def test_unanchored_time_cue_is_an_info_finding_that_names_the_reanchor_op() -> None:
    """A fact whose text says 'last week' or 'in 2019' but carries no
    temporal_anchor is dated by the session it was said in; the report names
    it and the op that re-anchors it."""
    severity, detail, sql = nv._CHECKS["unanchored_time_cue"]
    assert severity == "info"
    assert "memory.update_by_id" in detail and "temporal_anchor" in detail
    assert "temporal_anchor IS NULL" in sql and "{cue:String}" in sql
    assert "status = 'active'" in sql
    import re

    cue = re.compile(nv._TIME_CUE_RE)
    assert cue.search("nate watched little women recently")
    assert cue.search("joanna moved in 2019")
    assert cue.search("they met last friday") and cue.search("adopted 3 weeks ago")
    assert not cue.search("caroline loves painting and long walks")


def test_divergent_status_joins_on_the_full_identity_and_names_the_reconcile() -> None:
    """A status compared per key across
    identities would retire live rows; the check joins on the full tuple."""
    severity, detail, sql = nv._CHECKS["divergent_status"]
    assert severity == "error"
    assert "reconcile-status" in detail and "memory.reindex" in detail
    assert "argMax(status, version)" in sql and "m.ms != e.es" in sql
    assert f"USING ({nv._IDENT})" in sql and "session_id" in nv._IDENT


# ---------------------------------------------------------------------------
# A report scoped to the keys one session wrote.
# ---------------------------------------------------------------------------


def test_every_check_carries_the_keys_predicate() -> None:
    """One predicate, bound once, on every check that reads memory rows or
    embedding rows — so `keys` scopes the whole report."""
    for name, (_sev, _detail, sql) in nv._CHECKS.items():
        assert "{keys:Array(String)}" in sql, f"{name} is not scoped by keys"
        assert "empty({keys:Array(String)}) OR memory_key IN {keys:Array(String)}" in sql, name


@pytest.mark.asyncio
async def test_keys_reach_clickhouse_and_are_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _CH({})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp(keys=["deploy_window", "db_engine"]))
    assert out.keys_scoped == 2
    assert ch.scoped_keys() == [["deploy_window", "db_engine"]] * len(nv._CHECKS)
    # the unscoped report binds an empty array (ClickHouse folds `empty([])`)
    ch2 = _CH({})
    monkeypatch.setattr(nv, "get_client", lambda: ch2)
    out2 = await nv.handle_namespace_validate(_inp())
    assert out2.keys_scoped == 0
    assert ch2.scoped_keys() == [[]] * len(nv._CHECKS)


def test_keys_are_bounded_to_two_hundred() -> None:
    from pydantic import ValidationError

    _inp(keys=[f"k{i}" for i in range(200)])
    with pytest.raises(ValidationError):
        _inp(keys=[f"k{i}" for i in range(201)])


def _two_hundred_keys(tail: str) -> list[str]:
    """200 distinct keys: three digits, then `tail`."""
    return [f"{i:03d}{tail}" for i in range(200)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keys", "refusal"),
    [
        # 324 bytes a key: the list renders 65,600 bytes, 64 past the bound.
        pytest.param(_two_hundred_keys("k" * 321), "keys is too long for one read", id="ascii"),
        # The same bytes in 110 characters: the measure is bytes, not characters.
        pytest.param(
            _two_hundred_keys("€" * 107),
            "keys is too long for one read",
            id="three-byte characters",
        ),
        # Half of a UTF-16 pair, which JSON can carry and no parameter can.
        pytest.param(
            ["deploy_window", "db\ud800engine"],
            "`keys` holds a lone surrogate",
            id="a key UTF-8 cannot encode",
        ),
    ],
)
async def test_a_keys_list_one_parameter_cannot_carry_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch, keys: list[str], refusal: str
) -> None:
    """Every check but `event_stale` binds the keys whole, as one parameter. A list longer
    than one parameter carries, or one UTF-8 cannot encode, is refused with 422, before
    the wait on the projection and before any statement: a report whose checks refused the
    parameter would list them as skipped and still read `healthy`. The message names the
    field and holds no key."""
    waits: list[Any] = []

    async def admit(*args: Any) -> bool:
        waits.append(args)
        return False

    monkeypatch.setattr(nv.pg_validation, "admit", admit)
    ch = _CH({})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    with pytest.raises(errors.ValidationError, match=refusal) as refused:
        await nv.handle_namespace_validate(_inp(keys=keys))
    assert (waits, ch.sqls) == ([], [])
    assert not any(key in refused.value.message for key in keys)
    assert refused.value.extra == {"field": "keys"}


@pytest.mark.asyncio
async def test_a_keys_list_whose_characters_pass_the_bound_is_refused_unrendered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list renders to no fewer bytes than it has characters, so one whose characters
    alone pass the bound is refused before it is rendered: rendering is what a list as
    long as a request may be spends its time in."""
    rendered: list[int] = []
    fits = nv.ch_params.fits

    def recorded(values: list[str], **kw: Any) -> bool:
        rendered.append(len(values))
        return fits(values, **kw)

    monkeypatch.setattr(nv.ch_params, "fits", recorded)
    with pytest.raises(errors.ValidationError, match="keys is too long for one read") as refused:
        await nv.handle_namespace_validate(_inp(keys=["a" * 40_000, "b" * 40_000]))
    assert rendered == [] and refused.value.extra == {"field": "keys"}
    # A list whose characters fit is measured as it renders.
    with pytest.raises(errors.ValidationError, match="keys is too long for one read"):
        await nv.handle_namespace_validate(_inp(keys=_two_hundred_keys("k" * 321)))
    assert rendered == [200]


@pytest.mark.asyncio
async def test_two_hundred_keys_that_fit_one_read_reach_every_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """200 keys of 323 bytes render 65,400 bytes, inside the bound: the report is the
    scoped one, with the list bound whole in every check."""
    keys = _two_hundred_keys("k" * 320)
    ch = _CH({})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp(keys=keys))
    assert out.keys_scoped == 200 and out.skipped == _KEYS_SCOPED
    assert {f.check for f in out.findings} == {
        *nv._CHECKS,
        *_CODE_LINK_CHECKS,
        *nv._CODE_UNLINKED,
    }
    assert ch.scoped_keys() == [keys] * len(nv._CHECKS)


@pytest.mark.asyncio
async def test_the_orphan_check_is_sent_the_duplicates_that_name_one_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    links = [{"mid": "a", "duplicate_of": "b"}, {"mid": "b", "duplicate_of": "a"}]
    ch = _CH({"SELECT toString(memory_id) AS mid, duplicate_of": links})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp())
    assert out.skipped == []
    sent = [p["rings"] for sql, p in zip(ch.sqls, ch.params, strict=True) if "{rings:" in sql]
    assert sent == [["a", "b"]]


@pytest.mark.asyncio
async def test_stale_code_links_count_memories_and_sample_the_links_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def link(key: str) -> dict[str, Any]:
        return {
            "memory_key": key,
            "memory_id": f"00000000-0000-0000-0000-0000000000{len(key):02d}",
            "qualified_name": f"m::{key}",
            "path": "src/m.py",
            "state": "missing",
            "changed_since": "c2",
            "total": 2,
        }

    asked: list[Any] = []

    async def stale_links(
        org: str, namespace: str, keys: Any = None, *, limit: int, states: Any = ()
    ) -> Any:
        if "moved" in states:
            return []  # the rename check's read
        asked.append((keys, limit))
        return [link("new")]

    monkeypatch.setattr("server.memory.app.code_link_reads.stale_links", stale_links)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp(keys=["old", "new"], sample_limit=1))
    stale = next(f for f in out.findings if f.check == "code_links_stale")
    assert stale.count == 2 and [s["memory_key"] for s in stale.samples] == ["new"]
    await nv.handle_namespace_validate(_inp())
    assert asked == [(["old", "new"], 1), (None, 5)]


def test_every_check_declares_its_kind_version_and_uncertainty() -> None:
    assert set(nv._CONTRACT) == {
        *nv._CHECKS,
        *_CODE_LINK_CHECKS,
        *nv._CODE_UNLINKED,
        *_VOCABULARY_CHECKS,
    }
    assert {r.kind for r in nv._CONTRACT.values()} == {
        "contract_violation",
        "usage_heuristic",
        "system_state",  # a memory waiting for the link pass or the index
    }
    assert all(r.version >= 1 for r in nv._CONTRACT.values())
    # Every heuristic says why a hit may still be a legitimate design.
    assert all(r.uncertainty for r in nv._CONTRACT.values() if r.kind == "usage_heuristic")
    # Every error-severity check is a broken stored invariant, never a heuristic.
    for name, (severity, _detail, _sql) in nv._CHECKS.items():
        if severity == "error":
            assert nv._CONTRACT[name].kind == "contract_violation", name


@pytest.mark.asyncio
async def test_findings_carry_the_contract_and_cite_the_live_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    revision = {
        "namespace": "ns",
        "memory_key": "k1",
        "id": "00000000-0000-0000-0000-000000000001",
        "version": 7,
        "sensitivity": "",
        "value_len": 10,
        "redacted": False,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_type": "semantic",
        "source_class": "tool",
        "updated_at": datetime(2026, 1, 1),
    }
    ch = _CH(
        {
            "verified_sha256 != content_sha256": [
                {"total": 2, "memory_key": "k1", "memory_id": revision["id"]},
                {
                    "total": 2,
                    "memory_key": "gone",
                    "memory_id": "00000000-0000-0000-0000-0000000000ff",
                },
            ],
            "toString(memory_id) AS id, version, sensitivity": [revision],
        }
    )
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp(sample_limit=5))
    f = next(f for f in out.findings if f.check == "stale_verification")
    assert (f.kind, f.rule_version, f.source_op) == ("contract_violation", 1, "namespace.validate")
    assert f.samples_complete is True and f.sample_limit == 5 and f.window_seconds is None
    # A sampled row no longer live is not cited.
    assert [(e.memory_key, e.version) for e in f.evidence] == [("k1", 7)]
    assert out.coverage.complete and "stale_verification" in out.coverage.rules_run


@pytest.mark.asyncio
async def test_no_samples_asked_still_counts_and_is_not_a_complete_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH({"verified_sha256 != content_sha256": [{"total": 4, "memory_key": "k1"}]})
    monkeypatch.setattr(nv, "get_client", lambda: ch)
    out = await nv.handle_namespace_validate(_inp(sample_limit=0))
    stale = next(f for f in out.findings if f.check == "stale_verification")
    assert stale.count == 4 and stale.samples == [] and stale.samples_complete is False
    assert all(p["lim"] == 1 for p in ch.params if "lim" in p)


def test_the_time_cue_pattern_is_pinned_to_its_rule_version() -> None:
    # Editing the pattern without raising the check's version fails here.
    assert nv._CONTRACT["unanchored_time_cue"].version == 1
    assert nv._TIME_CUE_RE == (
        r"\b(yesterday|tomorrow|tonight|recently|last (week|month|year|weekend|night|"
        r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)|next (week|month|year)|"
        r"\d+ (days?|weeks?|months?|years?) ago|(in|since|by|on) (january|february|march|"
        r"april|may|june|july|august|september|october|november|december)\b|"
        r"\b(19|20)\d\d)\b"
    )


def test_the_event_cue_classes_are_pinned_to_their_rule_version() -> None:
    # Adding or dropping a cue class without raising the check's version fails here.
    from server.memory.domain.event_refs import CUE_CLASSES

    assert nv._CONTRACT["event_stale"].version == 3
    assert CUE_CLASSES == {"until", "in_progress", "not_merged", "draft"}


@pytest.mark.asyncio
async def test_an_unpublished_projection_reads_on_and_marks_the_report_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres, a wait for ClickHouse to publish the namespace's commits that runs
    out does not fail the report: it runs every check and names the projection in
    `skipped` and `coverage`."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    async def behind(*_: object) -> bool:
        raise ProjectionBehindError()

    monkeypatch.setattr(pg_validation, "admit", behind)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp())
    assert {*nv._CHECKS} <= set(out.coverage.rules_run)
    assert out.coverage.rules_skipped == ["projection"] and not out.coverage.complete
    assert [s.split(": ")[:2] for s in out.skipped] == [["projection", "PROJECTION_BEHIND"]]


@pytest.mark.asyncio
async def test_stale_code_links_are_named_skipped_while_the_code_registry_is_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain.index import repos
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    monkeypatch.setattr(code_link_reads, "stale_links", _STALE_LINKS)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp())
    # every check that reads which repositories are configured, `event_stale` apart
    # (`test_event_stale_skipped_while_registry_unread`)
    assert out.skipped == [
        f"{check}: RegistryUnread"
        for check in (*_CODE_LINK_CHECKS, *nv._CODE_UNLINKED)
        if check != "event_stale"
    ]
    assert out.coverage.complete is False


@pytest.mark.asyncio
async def test_unlinked_code_memories_are_counted_by_cause_from_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory that names code and holds no link reads exactly as one whose code is
    current; the report counts them by why, as information: `info` never blocks a stop
    nor makes a namespace unhealthy, even under `strict`."""
    from server.memory.app import code_unlinked

    asked: list[Any] = []

    def memory(n: int, **more: str) -> dict[str, str]:
        return {"memory_key": f"k{n}", "memory_id": f"00000000-0000-0000-0000-{n:012d}", **more}

    async def unlinked(org: str, namespace: str, keys: Any = None) -> dict[str, list[Any]]:
        asked.append((org, namespace, keys))
        return {
            code_unlinked.NO_REPOSITORY: [memory(1), memory(2), memory(3)],
            code_unlinked.FILE_NOT_INDEXED: [memory(4)],
            code_unlinked.NAME_UNRESOLVED: [],
            code_unlinked.PENDING: [memory(5, waits_for="link_pass")],
        }

    monkeypatch.setattr(code_unlinked, "unlinked", unlinked)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp(keys=["k1"], sample_limit=2, strict=True))
    by_check = {f.check: f for f in out.findings}
    assert {name: by_check[name].count for name in nv._CODE_UNLINKED} == {
        "code_unlinked_no_repository": 3,
        "code_unlinked_file_not_indexed": 1,
        "code_unlinked_name_unresolved": 0,
        "code_unlinked_pending": 1,
    }
    no_repository = by_check["code_unlinked_no_repository"]
    assert [s["memory_key"] for s in no_repository.samples] == ["k1", "k2"]
    assert no_repository.samples_complete is False and "total" not in no_repository.samples[0]
    assert by_check["code_unlinked_pending"].samples == [memory(5, waits_for="link_pass")]
    assert by_check["code_unlinked_pending"].kind == "system_state"
    assert all(by_check[name].severity == "info" for name in nv._CODE_UNLINKED)
    assert (out.infos, out.warnings, out.errors, out.healthy) == (5, 0, 0, True)
    # one read answers the four causes, scoped to the keys asked for
    assert asked == [("o", "ns", ["k1"])]
    await nv.handle_namespace_validate(_inp())
    assert asked[-1] == ("o", "ns", None)


@pytest.mark.asyncio
async def test_a_failed_unlinked_read_skips_its_four_checks_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import code_unlinked

    reads = 0

    async def unlinked(org: str, namespace: str, keys: Any = None) -> dict[str, list[Any]]:
        nonlocal reads
        reads += 1
        raise TimeoutError("read timed out")

    monkeypatch.setattr(code_unlinked, "unlinked", unlinked)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp())
    assert out.skipped == [f"{check}: TimeoutError" for check in nv._CODE_UNLINKED]
    assert reads == 1 and {f.check for f in out.findings} == {
        *nv._CHECKS,
        *_CODE_LINK_CHECKS,
        *_VOCABULARY_CHECKS,
    }


@pytest.mark.asyncio
async def test_rename_edits_are_listed_with_their_totals_by_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A memory whose link followed a rename is listed with the edits its text allows,
    or the reason it gets none; the totals count every memory listed, not only the
    samples. Information: it never makes a namespace unhealthy, even under `strict`."""
    from server.memory.app import code_renames

    asked: list[Any] = []
    edit = {"start": 1, "end": 10, "old": "read_rows", "new": "fetch_rows"}

    def memory(n: int, **more: Any) -> dict[str, Any]:
        return {"memory_key": f"k{n}", "memory_id": f"00000000-0000-0000-0000-{n:012d}", **more}

    found = [
        memory(1, edits=[edit], content_sha256="a" * 64),
        memory(2, reason="prose_occurrence"),
        memory(3, reason="old_name_still_defined"),
        memory(4, reason="prose_occurrence"),
    ]

    async def planned(org: str, namespace: str, keys: Any = None) -> list[dict[str, Any]]:
        asked.append((org, namespace, keys))
        return found

    monkeypatch.setattr(code_renames, "planned", planned)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp(keys=["k1"], sample_limit=2, strict=True))
    renames = next(f for f in out.findings if f.check == "code_rename_edits")
    assert renames.count == 4 and renames.samples == found[:2]
    assert renames.samples_complete is False and renames.severity == "info"
    assert renames.totals == {"edits": 1, "old_name_still_defined": 1, "prose_occurrence": 2}
    assert (out.infos, out.warnings, out.errors, out.healthy) == (4, 0, 0, True)
    assert "memory.update" in renames.detail and "if_match_sha256" in renames.detail
    assert asked == [("o", "ns", ["k1"])]
    # no sample asked for: every memory is still counted, by outcome
    out = await nv.handle_namespace_validate(_inp(sample_limit=0))
    renames = next(f for f in out.findings if f.check == "code_rename_edits")
    assert (renames.count, renames.samples) == (4, []) and sum(renames.totals.values()) == 4
    assert asked[-1] == ("o", "ns", None)
    # a check with no classes of its own carries no totals
    assert all(f.totals == {} for f in out.findings if f.check != "code_rename_edits")


@pytest.mark.asyncio
async def test_a_failed_rename_read_skips_its_check_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import code_renames

    async def planned(org: str, namespace: str, keys: Any = None) -> list[dict[str, Any]]:
        raise TimeoutError("read timed out")

    monkeypatch.setattr(code_renames, "planned", planned)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp())
    assert out.skipped == ["code_rename_edits: TimeoutError"]
    assert "code_rename_edits" not in {f.check for f in out.findings}


@pytest.mark.asyncio
async def test_rename_edits_list_nothing_of_a_repository_the_caller_may_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The listing starts from the links into repositories the caller may read: with
    none readable, no memory, link or index row is read and nothing is listed."""
    from server.memory.app import code_renames

    async def none_readable(org: str, namespaces: set[str]) -> set[str]:
        return set()

    async def unread(*args: Any, **kw: Any) -> Any:
        raise AssertionError("nothing is read of an unreadable repository")

    monkeypatch.setattr(code_link_reads, "stale_links", _STALE_LINKS)
    monkeypatch.setattr(code_link_reads.code, "trunk_namespace", lambda org, ns: "secret-code")
    monkeypatch.setattr(code_link_reads, "readable_namespaces", none_readable)
    for name in ("stale_of_served", "memory_heads", "for_memories"):
        monkeypatch.setattr(code_renames.store, name, unread)
    monkeypatch.setattr(code_renames.code, "candidates", unread)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp())
    renames = next(f for f in out.findings if f.check == "code_rename_edits")
    assert (renames.count, renames.samples, renames.totals) == (0, [], {})


# --- event_stale --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_stale_counts_out_of_date_memories_and_samples_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def marked_memories(org: str, ns: str, **kw: Any) -> tuple[list[Any], bool]:
        asked.append(kw)
        return [marked(1), marked(2), marked(3)], False

    monkeypatch.setattr(event_ref_reads, "marked_memories", marked_memories)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp(keys=["project/status/1"], sample_limit=2))

    stale = next(f for f in out.findings if f.check == "event_stale")
    assert (stale.count, stale.severity, stale.detail) == (3, "warning", nv.meaning("event_stale"))
    assert stale.samples[0] == {
        "memory_key": "project/status/1",
        "memory_id": "00000000-0000-0000-0000-000000000001",
        "ref": "#1",
        "kind": "pr",
        "state": "merged",
        "state_reason": "",
        "event_at": datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
        "cue": "in_progress",
        "by": "human:ana",
    }
    assert len(stale.samples) == 2
    assert asked == [{"keys": ["project/status/1"], "limit": nv._EVENT_STALE_COUNTED}]
    assert out.warnings == 3 and "event_stale" in out.coverage.rules_run


@pytest.fixture
def _skip_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real skip cause, over a namespace whose memories name no repository."""
    from server.memory.store import event_refs

    async def code_namespaces_of(org: str, ns: str, *, limit: int) -> list[str]:
        return []

    monkeypatch.setattr(event_ref_reads, "event_stale_skip_cause", _SKIP_CAUSE)
    monkeypatch.setattr(event_refs, "code_namespaces_of", code_namespaces_of)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_skip_cause")
async def test_event_stale_skipped_while_registry_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.domain.index import repos
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    out = await nv.handle_namespace_validate(_inp())
    assert "event_stale: RegistryUnread" in out.skipped
    assert "event_stale" not in {f.check for f in out.findings}
    assert out.coverage.complete is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("_skip_cause")
@pytest.mark.parametrize("pr_history", [False, True])
async def test_event_stale_skipped_repo_not_indexed_without_any_repository(
    monkeypatch: pytest.MonkeyPatch, pr_history: bool
) -> None:
    """No repository is configured: turning PR history on would cure nothing."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_pr_history_enabled", pr_history)
    out = await nv.handle_namespace_validate(_inp())
    assert out.skipped == ["event_stale: repo_not_indexed"]
    # the rule does not apply here: named, and the report is still complete
    assert out.coverage.rules_skipped == [] and out.coverage.complete
    assert "event_stale" not in out.coverage.rules_run


@pytest.mark.asyncio
@pytest.mark.usefixtures("_skip_cause")
async def test_event_stale_skipped_link_worker_off_without_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With PR history or the link worker off no ref can mark or none is written, so a
    run would report zero findings for a check that read nothing. The rule does not
    apply there, which leaves the report complete."""
    from server.code.domain.index.repos import set_registry_repos
    from server.settings import settings

    def event_stale_skips(out: Any) -> list[str]:
        return [s for s in out.skipped if s.startswith("event_stale")]

    set_registry_repos(
        [repo_entry("https://github.com/acme/widgets.git", "code-widgets", "acme/widgets")],
        frozenset(),
    )
    try:
        monkeypatch.setattr(settings, "code_pr_history_enabled", False)  # the default
        out = await nv.handle_namespace_validate(_inp())
        assert event_stale_skips(out) == ["event_stale: pr_history_off"]
        assert "event_stale" not in out.coverage.rules_skipped

        monkeypatch.setattr(settings, "code_pr_history_enabled", True)
        monkeypatch.setattr(settings, "memory_code_links_enabled", False)
        out = await nv.handle_namespace_validate(_inp())
        assert event_stale_skips(out) == ["event_stale: link_worker_off"]

        monkeypatch.setattr(settings, "memory_code_links_enabled", True)
        out = await nv.handle_namespace_validate(_inp())
        assert event_stale_skips(out) == [] and "event_stale" in out.coverage.rules_run
    finally:
        set_registry_repos([], frozenset())


@pytest.mark.asyncio
async def test_vocabulary_warnings_are_reported_from_the_cached_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The warnings namespace.list_ontology serves on its terms, from the snapshot the
    namespace's readers share: an info finding, so it never makes a namespace unhealthy,
    and none in a report scoped to a session's keys."""
    rows = [
        {"kind": "entity_type", "name": "microservice", "status": "accepted", "parent_type": "svc"},
        {"kind": "entity_type", "name": "svc", "status": "pending"},
    ]
    read: list[tuple[str, str]] = []

    async def load_snapshot(org: str, namespace: str) -> Any:
        read.append((org, namespace))
        return ontology_layers.derive(namespace_ontology._BASE, rows)

    monkeypatch.setattr(namespace_ontology, "load_snapshot", load_snapshot)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp(strict=True))
    found = next(f for f in out.findings if f.check == "ontology_warnings")
    assert (found.count, found.severity, found.kind) == (1, "info", "contract_violation")
    [sample] = found.samples
    assert (sample["kind"], sample["name"], sample["code"]) == (
        "entity_type",
        "microservice",
        "parent_type_chain_broken",
    )
    assert "Accept or restore svc" in sample["text"]
    # each vocabulary check reads the snapshot, a cache hit after the first
    assert out.healthy is True and read == [("o", "ns")] * 2
    out = await nv.handle_namespace_validate(_inp(keys=["k"]))
    assert "ontology_warnings" not in {f.check for f in out.findings}
    # The keyed report names the check it left out, and stays complete.
    assert out.skipped == _KEYS_SCOPED and out.coverage.complete
    assert "ontology_warnings" not in out.coverage.rules_run
    assert read == [("o", "ns")] * 2


@pytest.mark.parametrize(("accepted", "count"), [(21, 1), (20, 0)])
@pytest.mark.asyncio
async def test_more_types_than_extraction_offers_warn_once(
    monkeypatch: pytest.MonkeyPatch, accepted: int, count: int
) -> None:
    """`types_over_offer` warns while the namespace accepts more entity types than an input
    is offered, with the text namespace.list_ontology serves, and only then."""
    rows = [
        {"kind": "entity_type", "name": f"type{i:02}", "status": "accepted"}
        for i in range(accepted)
    ]

    async def load_snapshot(org: str, namespace: str) -> Any:
        return ontology_layers.derive(namespace_ontology._BASE, rows)

    monkeypatch.setattr(namespace_ontology, "load_snapshot", load_snapshot)
    monkeypatch.setattr(nv, "get_client", lambda: _CH({}))
    out = await nv.handle_namespace_validate(_inp(strict=True))
    found = next(f for f in out.findings if f.check == "types_over_offer")
    assert (found.count, found.severity, found.kind) == (count, "warning", "usage_heuristic")
    assert out.healthy is (count == 0)
    if count:
        [sample] = found.samples
        assert (sample["types_accepted"], sample["offered_per_input"]) == (21, 20)
        assert sample["text"].startswith("Extraction offers up to 20 types per input")
