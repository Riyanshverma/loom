"""`content.screen`, `content.screen_terms.set` and `content.screen_terms.list`: their
handlers on a fake store, their refusals with each reason's next step, what their ledger
rows keep of a term, and where each op is served."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import (
    BackendUnavailableError,
    LLMDisabledError,
    OverloadedError,
    ValidationError,
    classified,
)
from server.knowledge.api.models_content_screen import (
    ContentScreenInput,
    ContentScreenTermsListInput,
    ContentScreenTermsSetInput,
    ScreenTermIn,
)
from server.knowledge.app import content_screen, outbound_screen
from server.knowledge.domain.screen import (
    DETECTOR_ID_PREFIX,
    SCREEN_TERMS_MIGRATION,
    build_terms,
    term_id,
)
from server.knowledge.store import screen_terms as store
from server.memory.app.provenance import writer_actor
from server.observability import event_args
from server.operations.dashboard import NOT_IN_DASHBOARD
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.settings import settings
from server.transport.mcp_op import _INSTEAD, operator_read, person_decision
from tests.unit.principals import ORG, acting_as, principal

FALCON = "Project Falcon"


class _Store:
    """The org's rows, as `outbound_screen.current_terms` and `store.page` read them, and
    every row written."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = {r["term_id"]: r for r in rows or []}
        self.written: list[dict[str, Any]] = []

    async def current_terms(self, org: str) -> Any:
        return build_terms(list(self.rows.values()))

    async def page(self, org: str, *, after: str, limit: int, contains: str = "") -> list[Any]:
        live = sorted(
            (r for i, r in self.rows.items() if not i.startswith(DETECTOR_ID_PREFIX)),
            key=lambda r: r["term_id"],
        )
        hit = [r for r in live if r["term_id"] > after and contains.lower() in r["term"].lower()]
        return [
            {**r, "author": "admin@example.com", "created_at": datetime(2026, 1, 2, tzinfo=UTC)}
            for r in hit[:limit]
        ]

    async def write(self, rows: list[dict[str, Any]]) -> None:
        self.written += rows
        for r in rows:
            if r["removed"]:
                self.rows.pop(r["term_id"], None)
            else:
                self.rows[r["term_id"]] = r


def _row(term: str, action: str = "redact") -> dict[str, Any]:
    return {"term_id": term_id(term), "term": term, "action": action}


@pytest.fixture
def terms(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Store]:
    fake = _Store([_row(FALCON, "block")])
    monkeypatch.setattr(outbound_screen, "current_terms", fake.current_terms)
    monkeypatch.setattr(store, "page", fake.page)
    monkeypatch.setattr(store, "write", fake.write)
    monkeypatch.setattr(content_screen, "get_client", lambda: None)

    async def fleet_at(ch: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    outbound_screen.reset_for_tests()
    admin = principal(
        "org_admin", namespaces=("*",), subject="admin@example.com", service_account=False
    )
    with acting_as(admin):
        yield fake
    outbound_screen.reset_for_tests()


def _set(**body: Any) -> ContentScreenTermsSetInput:
    return ContentScreenTermsSetInput(org=ORG, **body)


# ---- content.screen ----


async def test_a_text_for_a_group_is_screened_and_for_the_caller_alone_is_not(
    terms: _Store,
) -> None:
    text = f"The plan for {FALCON} is ready."
    with acting_as(principal("viewer", subject="viewer@example.com", service_account=False)):
        shared = await content_screen.handle_content_screen(
            ContentScreenInput(org=ORG, namespace="shop", text=text, destination="group:readers")
        )
        alone = await content_screen.handle_content_screen(
            ContentScreenInput(org=ORG, namespace="shop", text=text)
        )
    assert (shared.verdict, shared.screened, shared.redacted) == ("block", True, "")
    assert [(s.kind, text[s.start : s.end]) for s in shared.spans] == [("term", FALCON)]
    assert FALCON not in shared.model_dump_json()
    assert (alone.verdict, alone.screened, alone.redacted) == ("pass", False, text)


async def test_a_text_past_the_limit_is_refused_with_its_next_step(terms: _Store) -> None:
    with pytest.raises(ValidationError) as e:
        await content_screen.handle_content_screen(
            ContentScreenInput(
                org=ORG,
                namespace="shop",
                text="x" * (settings.outbound_screen_max_chars + 1),
                destination="everyone",
            )
        )
    detail = classified(e.value.to_detail(), e.value.status_code)
    assert detail["reason"] == "screen_text_too_long"
    assert detail["next_step"] == "Screen the text in parts, or post nothing."
    assert "outbound_screen_max_chars" in detail["message"]


async def test_a_screen_that_cannot_run_answers_503(
    terms: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def screen(org: str, parts: list[str]) -> Any:
        return outbound_screen.ScreenOutcome("unavailable", (), (), "", "load")

    monkeypatch.setattr(outbound_screen, "screen", screen)
    with pytest.raises(BackendUnavailableError) as e:
        await content_screen.handle_content_screen(
            ContentScreenInput(org=ORG, namespace="shop", text="hi", destination="everyone")
        )
    assert e.value.extra["reason"] == "screen_unavailable" and e.value.extra["retry_after_s"] > 0


async def test_a_classifier_set_with_no_server_llm_is_refused_with_no_retry(
    terms: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "outbound_screen_classifier_model", "judge-1")
    monkeypatch.setattr(settings, "llm_provider", "none")
    with pytest.raises(LLMDisabledError) as e:
        await content_screen.handle_content_screen(
            ContentScreenInput(org=ORG, namespace="shop", text="hi", destination="everyone")
        )
    assert e.value.status_code == 409 and "retry_after_s" not in e.value.extra
    assert "outbound_screen_classifier_model" in e.value.message


async def test_a_destination_that_names_no_audience_is_refused_naming_destination(
    terms: _Store,
) -> None:
    with pytest.raises(ValidationError) as e:
        await content_screen.handle_content_screen(
            ContentScreenInput(org=ORG, namespace="shop", text="hi", destination="team:x")
        )
    detail = classified(e.value.to_detail(), e.value.status_code)
    assert (detail["reason"], detail["field"]) == ("audience_unresolved", "destination")
    assert detail["message"].startswith("destination must be ")


# ---- content.screen_terms.set ----


async def test_a_set_removes_adds_and_sets_a_detector_in_one_write(terms: _Store) -> None:
    out = await content_screen.handle_content_screen_terms_set(
        _set(
            add=[ScreenTermIn(term=" acme roadmap ", action="block"), ScreenTermIn(term="pricing")],
            remove=[term_id(FALCON), "0" * 24],
            detectors={"phone": "block"},
        )
    )
    assert (out.added, out.removed, out.count) == (2, 1, 2)
    assert [(r["term"], r["action"], r["removed"]) for r in terms.written] == [
        (FALCON, "block", 1),
        ("acme roadmap", "block", 0),
        ("pricing", "redact", 0),
        ("", "block", 0),
    ]
    assert {r["author"] for r in terms.written} == {writer_actor()}
    assert "admin@example.com" in writer_actor()
    assert out.revision == build_terms(list(terms.rows.values())).revision


async def test_a_set_that_changes_nothing_writes_nothing(terms: _Store) -> None:
    out = await content_screen.handle_content_screen_terms_set(
        _set(add=[ScreenTermIn(term=FALCON.upper(), action="block")], detectors={"email": "redact"})
    )
    assert (out.added, out.removed, out.count) == (0, 0, 1)
    assert terms.written == []


async def test_an_invalid_term_is_refused_by_its_index_and_writes_nothing(terms: _Store) -> None:
    with pytest.raises(ValidationError) as e:
        await content_screen.handle_content_screen_terms_set(
            _set(add=[ScreenTermIn(term="fine"), ScreenTermIn(term="#tag")])
        )
    assert e.value.extra["reason"] == "term_invalid"
    assert e.value.message.startswith("add[1]: ") and "#tag" not in e.value.message
    assert terms.written == []


async def test_a_list_past_the_limit_is_refused_naming_the_setting(
    terms: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "outbound_screen_terms_max", 2)
    with pytest.raises(ValidationError) as e:
        await content_screen.handle_content_screen_terms_set(
            _set(add=[ScreenTermIn(term="a"), ScreenTermIn(term="b")])
        )
    assert e.value.extra["reason"] == "screen_terms_over_limit"
    assert "outbound_screen_terms_max" in e.value.message
    # Removing one first makes room.
    out = await content_screen.handle_content_screen_terms_set(
        _set(add=[ScreenTermIn(term="a"), ScreenTermIn(term="b")], remove=[term_id(FALCON)])
    )
    assert out.count == 2


async def test_a_list_over_a_lowered_limit_shrinks_in_steps(
    terms: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    await content_screen.handle_content_screen_terms_set(
        _set(add=[ScreenTermIn(term=t) for t in ("a", "b", "c")])
    )
    monkeypatch.setattr(settings, "outbound_screen_terms_max", 1)
    terms.written.clear()
    out = await content_screen.handle_content_screen_terms_set(
        _set(remove=[term_id("a")], detectors={"card": "block"})
    )
    assert (out.removed, out.count) == (1, 3)
    assert [(r["term"], r["removed"]) for r in terms.written] == [("a", 1), ("", 0)]
    with pytest.raises(ValidationError) as e:
        await content_screen.handle_content_screen_terms_set(_set(add=[ScreenTermIn(term="d")]))
    assert e.value.extra["reason"] == "screen_terms_over_limit"


async def test_a_set_waits_for_every_replica_to_run_the_migration(
    terms: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == SCREEN_TERMS_MIGRATION
        return False

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    with pytest.raises(OverloadedError) as e:
        await content_screen.handle_content_screen_terms_set(_set(add=[ScreenTermIn(term="a")]))
    assert e.value.status_code == 503
    assert e.value.extra["reason"] == "rollout_incomplete" and e.value.extra["retry_after_s"] == 30
    assert terms.written == []


@pytest.mark.parametrize("org", ["-", "*", f" {ORG} "])
async def test_the_term_ops_refuse_an_org_that_names_no_one_org(terms: _Store, org: str) -> None:
    with pytest.raises(ValidationError) as set_refused:
        await content_screen.handle_content_screen_terms_set(
            ContentScreenTermsSetInput(org=org, add=[ScreenTermIn(term="a")])
        )
    with pytest.raises(ValidationError) as list_refused:
        await content_screen.handle_content_screen_terms_list(ContentScreenTermsListInput(org=org))
    assert set_refused.value.status_code == list_refused.value.status_code == 422
    assert terms.written == []


# ---- content.screen_terms.list ----


async def test_the_list_pages_by_id_with_the_count_and_detectors(terms: _Store) -> None:
    await content_screen.handle_content_screen_terms_set(
        _set(add=[ScreenTermIn(term=t) for t in ("alpha", "beta", "gamma")])
    )
    first = await content_screen.handle_content_screen_terms_list(
        ContentScreenTermsListInput(org=ORG, limit=2)
    )
    assert first.count == 4 and len(first.terms) == 2 and first.next_after
    assert first.detectors == {"email": "redact", "phone": "redact", "card": "redact"}
    rest = await content_screen.handle_content_screen_terms_list(
        ContentScreenTermsListInput(org=ORG, limit=2, after=first.next_after)
    )
    assert len(rest.terms) == 2 and rest.next_after == ""
    assert {t.term for t in first.terms + rest.terms} == {FALCON, "alpha", "beta", "gamma"}
    found = await content_screen.handle_content_screen_terms_list(
        ContentScreenTermsListInput(org=ORG, contains="FALC")
    )
    assert [(t.term, t.action, t.author) for t in found.terms] == [
        (FALCON, "block", "admin@example.com")
    ]


async def test_an_action_this_build_does_not_know_lists_as_block(terms: _Store) -> None:
    terms.rows["x" * 24] = {"term_id": "x" * 24, "term": "later", "action": "quarantine"}
    out = await content_screen.handle_content_screen_terms_list(
        ContentScreenTermsListInput(org=ORG, contains="later")
    )
    assert [t.action for t in out.terms] == ["block"]


def test_the_term_ops_ledger_rows_keep_no_term_or_term_id() -> None:
    """A term id is an unkeyed hash of its term: a row that kept one, or its digest, would
    let a reader test guesses of the term."""
    listed = event_args.project_args(
        {"org": ORG, "after": term_id(FALCON), "limit": 2, "contains": "falc"},
        ContentScreenTermsListInput,
    )
    assert listed == event_args.project_args({"org": ORG, "limit": 2}, ContentScreenTermsListInput)
    changed = event_args.project_args(
        {"org": ORG, "add": [{"term": FALCON}], "remove": [term_id(FALCON)]},
        ContentScreenTermsSetInput,
    )
    assert changed == event_args.project_args({"org": ORG}, ContentScreenTermsSetInput)
    assert term_id(FALCON) not in str([listed, changed]) and FALCON not in str(changed)


# ---- where each op is served ----


def test_each_op_is_declared_and_placed() -> None:
    screen = OPERATIONS_BY_NAME["content.screen"]
    assert (screen.required_role.name, screen.maturity, screen.audit) == (
        "VIEWER",
        "experimental",
        False,
    )
    for name in ("content.screen_terms.set", "content.screen_terms.list"):
        op = OPERATIONS_BY_NAME[name]
        assert op.required_role.name == "ORG_ADMIN" and op.skip_namespace_authz
        assert name in _MCP_HIDDEN_OPS
    assert OPERATIONS_BY_NAME["content.screen_terms.set"].audit
    assert "content.screen" not in _MCP_HIDDEN_OPS
    assert "content.screen" in NOT_IN_DASHBOARD
    place = "on the dashboard's Guardrails page, under Outbound screen terms"
    assert _INSTEAD["content.screen_terms.set"] == person_decision(
        place, "`loom guardrails screen-terms set --file` (the SDK CLI)"
    )
    assert _INSTEAD["content.screen_terms.list"] == operator_read(
        place, "`loom guardrails screen-terms list` (the SDK CLI)"
    )
