"""`namespace.register` keeps every setting a re-register omits: the stored value carries
forward, a fresh row takes the defaults, and an explicit value always wins. A `tags` list
sent replaces the stored one whole; `conflict_threshold` tells an omitted value (keep) from
an explicit null (inherit the server's threshold)."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.app import namespace as h
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.storage import retention_overrides

STORED: dict[str, Any] = {
    "description": "the team's facts",
    "released_aliases": ["mal", "victim@corp"],
    "active": False,
    "visibility": "public",
    "consolidation_enabled": True,
    "daily_cost_cap_usd": 5.0,
    "daily_user_cost_cap_usd": 2.0,
    "budget_alert_inbox": "warnings",
    "reminder_inbox": "reviews",
    "requires_approval": True,
    "retention_days": 30,
    "warm_days": 7,
    "conflict_threshold": 0.9,
    "rerank_endpoint": "https://rerank.example/v1",
    "rerank_prompt_template": "rank {query}",
    "classify_endpoint": "https://classify.example/v1",
    "classify_prompt_template": "classify {text}",
    "default_conflict_policy": "manual_review",
    "captured_conflict_policy": "resolver_update",
    "captured_conflict_confidence": 0.99,
    "user_corrections": False,
    "facet_person_grouping": "deny",
    "decision_categories": ["billing", "data platform"],
}
FRESH: dict[str, Any] = {
    "description": "",
    "active": True,
    "visibility": "private",
    "consolidation_enabled": False,
    "daily_cost_cap_usd": 0.0,
    "daily_user_cost_cap_usd": 0.0,
    "budget_alert_inbox": "",
    "reminder_inbox": "",
    "requires_approval": False,
    "retention_days": 0,
    "warm_days": 0,
    "conflict_threshold": None,
    "rerank_endpoint": "",
    "rerank_prompt_template": "",
    "classify_endpoint": "",
    "classify_prompt_template": "",
    "default_conflict_policy": "auto_reinforce",
    "captured_conflict_policy": "manual_review",
    "captured_conflict_confidence": 0.98,
    "facet_person_grouping": "allow",
    "decision_categories": [],
}
NOW = datetime(2026, 9, 28, 12, 0, 0)


def _existing(**over: Any) -> dict[str, Any]:
    return {**STORED, "tags": ["qa"], "conversation_logging_enabled": False, **over}


def _row(existing: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
    inp = NamespaceRegisterInput(org="o", namespace="n", owner_email="o@x", **kw)
    return h.registry_row(inp, existing, NOW)


@pytest.mark.parametrize("field", sorted(STORED))
def test_an_omitted_setting_keeps_the_stored_value(field: str) -> None:
    assert _row(_existing())[field] == STORED[field]


@pytest.mark.parametrize("field", sorted(FRESH))
def test_a_fresh_row_takes_the_default(field: str) -> None:
    assert _row(None)[field] == FRESH[field]


@pytest.mark.parametrize("field", ["captured_conflict_policy", "captured_conflict_confidence"])
def test_explicit_null_is_rejected_for_non_nullable_captured_settings(field: str) -> None:
    with pytest.raises(ValueError, match="cannot be null"):
        NamespaceRegisterInput(org="o", namespace="n", owner_email="o@x", **{field: None})


@pytest.mark.parametrize("field", sorted(FRESH))
def test_an_explicit_value_wins_over_the_stored_one(field: str) -> None:
    assert _row(_existing(), **{field: FRESH[field]})[field] == FRESH[field]


@pytest.mark.parametrize(
    ("field", "stored"),
    [("conflict_threshold", 0.9), ("capture_generation_io", False), ("coverage_sweep", True)],
)
def test_an_explicit_null_inherits_and_an_omitted_one_keeps(field: str, stored: Any) -> None:
    assert _row(_existing(**{field: stored}), **{field: None})[field] is None
    assert _row(_existing(**{field: stored}))[field] == stored
    assert _row(None)[field] is None


def test_omitted_tags_keep_the_stored_ones_and_a_list_sent_replaces_them_whole() -> None:
    assert _row(_existing())["tags"] == ["qa"]
    assert _row(_existing(), tags=["x"])["tags"] == ["x"]
    assert _row(_existing(), tags=[])["tags"] == []
    assert _row(None)["tags"] == []


def test_a_completion_that_omits_tags_keeps_the_auto_registered_marker() -> None:
    """The owner a first write named edits the row while its marker stands
    (`namespace._is_auto_registered_owner`): a call without tags must not drop it."""
    row = _row(_existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG]), join_policy="approval")
    assert row["tags"] == [AUTO_REGISTER_TAG] and row["join_policy"] == "approval"


def test_a_tag_list_the_owner_sends_keeps_the_auto_registered_marker() -> None:
    """The marker is the row's, as a machine mark is: a form, the CLI or an older SDK that
    sends its own list (the dashboard's, `tags=team`, `[]`) does not drop it, and a list
    that names it does not add it to a row without it."""
    marked = _existing(owner_email="o@x", tags=["qa", AUTO_REGISTER_TAG])
    assert _row(marked, tags=["team"])["tags"] == ["team", AUTO_REGISTER_TAG]
    assert _row(marked, tags=[])["tags"] == [AUTO_REGISTER_TAG]
    assert _row(_existing(owner_email="o@x"), tags=[AUTO_REGISTER_TAG])["tags"] == []


def test_a_changed_owner_drops_the_auto_registered_marker() -> None:
    """A corrected owner does not inherit the edit right of the owner a first write named."""
    marked = _existing(owner_email="first@x", tags=["qa", AUTO_REGISTER_TAG])
    assert _row(marked)["tags"] == ["qa"]
    assert _row(marked, tags=["team", AUTO_REGISTER_TAG])["tags"] == ["team"]


def test_description_save_keeps_a_policy_changed_by_another_admin() -> None:
    original = _existing(
        captured_conflict_policy="resolver_update", captured_conflict_confidence=0.99
    )
    changed_by_admin_b = h.registry_row(
        NamespaceRegisterInput(
            org="o",
            namespace="n",
            owner_email="o@x",
            captured_conflict_policy="manual_review",
            captured_conflict_confidence=0.82,
        ),
        original,
        NOW,
    )
    saved_by_admin_a = h.registry_row(
        NamespaceRegisterInput(
            org="o", namespace="n", owner_email="o@x", description="updated description"
        ),
        changed_by_admin_b,
        NOW,
    )

    assert saved_by_admin_a["description"] == "updated description"
    assert saved_by_admin_a["captured_conflict_policy"] == "manual_review"
    assert saved_by_admin_a["captured_conflict_confidence"] == 0.82


def test_register_carries_logging_set_at() -> None:
    """A settings save that leaves the recording switch alone keeps its change time, and so
    does one that sends the value it already holds once a change time is stored."""
    stored = _existing(conversation_logging_set_at=1_800_000_000_000)
    assert _row(stored)["conversation_logging_set_at"] == 1_800_000_000_000
    held = _row(stored, conversation_logging_enabled=False)
    assert held["conversation_logging_set_at"] == 1_800_000_000_000
    assert _row(None)["conversation_logging_set_at"] == 0


def test_register_flag_change_stamps_set_at() -> None:
    before = int(time.time() * 1000)
    stored = _existing(conversation_logging_set_at=1_800_000_000_000)
    turned_on = _row(stored, conversation_logging_enabled=True)
    assert turned_on["conversation_logging_enabled"] is True
    assert turned_on["conversation_logging_set_at"] >= before
    # A new namespace registered with the switch sent, either way, is a choice made now.
    assert _row(None, conversation_logging_enabled=False)["conversation_logging_set_at"] >= before


def test_register_stamps_an_off_sent_where_no_change_time_was_stored() -> None:
    """Without the stamp, `namespace.get` answers `logging_never_set` from the audit row of
    this call, which lands after the answer: a plugin could turn recording on meanwhile."""
    before = int(time.time() * 1000)
    unstamped = _existing(conversation_logging_set_at=0)
    off = _row(unstamped, conversation_logging_enabled=False)
    assert off["conversation_logging_enabled"] is False
    assert off["conversation_logging_set_at"] >= before
    assert _row(unstamped)["conversation_logging_set_at"] == 0
    # An on sent again keeps its stamp of 0, so no member is told about recording again.
    on = _existing(conversation_logging_enabled=True, conversation_logging_set_at=0)
    assert _row(on, conversation_logging_enabled=True)["conversation_logging_set_at"] == 0


def test_a_restricted_row_stays_private() -> None:
    row = _row(_existing(classification="restricted"), visibility="public")
    assert row["visibility"] == "private"


class _CH:
    def __init__(self, stored: dict[str, Any]) -> None:
        self.stored = stored
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        return dict(self.stored) if "FROM loom.namespaces" in sql else None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        return []  # no account ties another spelling to the caller

    async def insert(self, table: str, rows: list[dict[str, Any]], settings: Any = None) -> None:
        self.inserts.append((table, [dict(r) for r in rows]))


@pytest.mark.asyncio
async def test_the_handler_writes_the_whole_stored_row_forward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-register naming one setting writes every other stored column back, including
    the columns the form never carries."""
    stored = _existing(
        owner_email="o@x",
        tags=[AUTO_REGISTER_TAG],  # the owner may complete an auto-registered row
        classification="standard",
        join_policy="closed",
        retrieval_defaults='{"k": 3}',
        duplicate_threshold=0.93,
        contact_email="o@x",
        password_hash="hash",
        created_at=datetime(2025, 1, 2),
    )
    ch = _CH(stored)
    monkeypatch.setattr(h, "get_client", lambda: ch)
    monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: "o@x")
    monkeypatch.setattr(retention_overrides, "warm_volume_tables", _warm_on_memory)
    out = await h.handle_namespace_register(
        NamespaceRegisterInput(
            org="o", namespace="n", owner_email="o@x", tags=[AUTO_REGISTER_TAG], warm_days=3
        )
    )
    [(table, [row])] = ch.inserts
    assert table == "loom.namespaces"
    assert row["warm_days"] == 3
    carried = {k: v for k, v in stored.items() if k != "warm_days"}
    assert {k: row[k] for k in carried} == carried
    assert out.visibility == "public", "the answer names the stored visibility"


async def _warm_on_memory(ch: Any, settings_obj: Any) -> frozenset[str]:
    return frozenset({"loom.memory"})


@pytest.mark.parametrize(
    ("policies", "refused"),
    [(frozenset(), ValidationError), (ConnectionError("down"), BackendUnavailableError)],
)
async def test_warm_days_without_a_warm_volume_is_refused_and_not_written(
    monkeypatch: pytest.MonkeyPatch, policies: Any, refused: type[Exception]
) -> None:
    """A `warm_days` answers 422 when no managed table's storage policy has the warm
    volume and 503 when the policies cannot be read, and nothing is written."""

    async def warm_tables(ch: Any, settings_obj: Any) -> frozenset[str]:
        if isinstance(policies, Exception):
            raise policies
        return policies

    ch = _CH(_existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG]))
    monkeypatch.setattr(h, "get_client", lambda: ch)
    monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: "o@x")
    monkeypatch.setattr(retention_overrides, "warm_volume_tables", warm_tables)
    with pytest.raises(refused):
        await h.handle_namespace_register(
            NamespaceRegisterInput(
                org="o", namespace="n", owner_email="o@x", tags=[AUTO_REGISTER_TAG], warm_days=3
            )
        )
    assert ch.inserts == []


async def test_a_new_namespace_may_not_take_an_sso_account_name(monkeypatch) -> None:
    """With JIT on, `u-…` names are the ones single sign-on creates from an
    email: made first by someone else, the person's first sign-in would land
    in it. (Without JIT the prefix is an ordinary name.)"""
    from server.core.errors import ValidationError

    async def no_row(*a: Any, **kw: Any) -> None:
        return None

    from server.settings import settings

    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(h, "get_client", lambda: object())
    monkeypatch.setattr(h, "resolve_subject", lambda: "mallory")
    monkeypatch.setattr(h.namespaces_repo, "fetch_row", no_row)
    with pytest.raises(ValidationError, match="reserved"):
        await h.handle_namespace_register(
            NamespaceRegisterInput(org="o", namespace="u-bob-1234abcd", owner_email="m@x")
        )


def test_the_same_owner_keeps_the_login() -> None:
    existing = _existing(owner_email="o@x", contact_email="o@x.io", password_hash="h")
    row = _row(existing)
    assert (row["contact_email"], row["password_hash"]) == ("o@x.io", "h")


@pytest.mark.parametrize(
    ("login", "owner"),
    [
        ({"contact_email": "bob@x.io", "password_hash": "h"}, "eve"),
        ({"contact_email": "bob@x.io", "password_hash": "h"}, "bob@x.io"),  # its own email
        ({"contact_email": "", "password_hash": "claim"}, "eve"),  # an agent's claim code
        # case too: the owner is the token subject, and revocations match it exactly
        ({"contact_email": "bob@x.io", "password_hash": "h"}, "BOB"),
    ],
)
def test_an_account_with_a_login_does_not_change_owner(
    monkeypatch: pytest.MonkeyPatch, login: dict[str, str], owner: str
) -> None:
    import asyncio

    from server.core.errors import PreconditionFailedError

    existing = _existing(owner_email="bob", **login)
    written: list[Any] = []

    async def _fetch(*_a: Any, **_k: Any) -> dict[str, Any]:
        return existing

    async def _admin(*_a: Any, **_k: Any) -> None:
        return None

    class _CH:
        async def insert(self, table: str, rows: list[Any], **_k: Any) -> None:
            written.append(rows)

    monkeypatch.setattr(h.namespaces_repo, "fetch_row", _fetch)
    monkeypatch.setattr(h, "require_admin_of_existing", _admin)
    monkeypatch.setattr(h, "get_client", lambda: _CH())
    monkeypatch.setattr(h, "resolve_subject", lambda: "bob")
    inp = NamespaceRegisterInput(org="o", namespace="n", owner_email=owner)
    with pytest.raises(PreconditionFailedError, match="owned by 'bob': send that owner_email"):
        asyncio.run(h.handle_namespace_register(inp))
    assert written == []


def test_registration_cannot_turn_typed_contact_into_verified_email() -> None:
    inp = NamespaceRegisterInput.model_validate(
        {
            "org": "o",
            "namespace": "n",
            "owner_email": "caller",
            "contact_email": "victim@example.com",
            "password_hash": "",
        }
    )
    row = h.registry_row(inp, None, NOW)
    assert row["contact_email"] == row["password_hash"] == ""
    stored = _existing(contact_email="unverified@example.com", password_hash="hash")
    carried = h.registry_row(inp, stored, NOW)
    assert carried["contact_email"] == stored["contact_email"]
    assert carried["password_hash"] == "hash"


def test_a_register_that_sends_no_opt_out_change_carries_the_stored_list() -> None:
    """Only a confirmed opt-out change writes the list: every other register, the
    dashboard's settings form and `loom namespace set` among them, carries it whole."""
    stored = (
        '[{"added_at":"2026-11-03T14:00:00.000+00:00","added_by":"","hint":"a•••@example.com"}]'
    )
    assert _row(_existing(attribution_opt_out=stored))["attribution_opt_out"] == stored
    assert _row(_existing(attribution_opt_out=stored), tags=["x"])["attribution_opt_out"] == stored
    assert _row(None)["attribution_opt_out"] == "[]"
