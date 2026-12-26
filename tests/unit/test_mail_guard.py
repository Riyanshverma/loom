"""A mail source's personal-mailbox guard: the order of its rules, the texts each verdict
shows, how a call's mail fields merge over the stored ones, the person stores it reads and
how a failed read refuses, and what `knowledge.source.worker_assign`, its preview and
`knowledge.source.update` refuse, write and journal."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.auth import alias_rows, machines, scim
from server.core import governance_journal
from server.core import governance_journal_store as journal_store
from server.core.errors import (
    AuthInsufficientError,
    BadConfigError,
    LoomServerError,
    OverloadedError,
    ValidationError,
    classified,
    handler_failure_detail,
)
from server.erasure.app import speaker_entries
from server.knowledge.api import ops_sources
from server.knowledge.api.models_sources import (
    KnowledgeSourceMailboxAttestation,
    KnowledgeSourceWorkerAssignInput,
    KnowledgeSourceWorkerAssignPreviewInput,
)
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app import catalog_admin, document_rules, mail_guard, org_identity
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import mail_guard as rules
from server.knowledge.domain.mail_guard import (
    UNREADABLE,
    Attestation,
    Facts,
    MailboxEvidence,
    MailConfig,
)
from server.knowledge.domain.org_identity import address_hash
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import person_addresses
from server.operations.base import Operation
from server.settings import settings
from tests.unit.card_world import NS, ORG, CardWorld, update
from tests.unit.card_world import world as world  # the fixture
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import HOME, HOST, _body, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture

ROOT = Path(__file__).resolve().parents[2]
SHARED = "help@example.com"
PERSON = "kim@example.com"
ADMIN = "dana@example.com"
AT = "2026-01-02T03:04:05+00:00"


def _evidence(type: str = "shared", scope: str = "mailboxes", **over: str) -> MailboxEvidence:
    return MailboxEvidence(type=type, credential_scope=scope, **over)  # type: ignore[arg-type]


def _attested(purpose: str = "support queue") -> Attestation:
    return Attestation(purpose=purpose, owner="support team", at=AT)


def _facts(*addresses: str) -> Facts:
    return Facts(frozenset(addresses))


NO_PERSON = Facts()
# The detail of the mail fleet gate: every caller asks before it writes, so it says so.
_FLEET_BEHIND = {"retry_after_s": 30, "reason": "rollout_incomplete", "retryable": True}


def _answer(e: LoomServerError, op: Operation) -> dict[str, Any]:
    """The body HTTP answers when `op`'s handler raises `e`."""
    status = e.status_code
    return classified(handler_failure_detail(e.to_detail(), status, op.idempotent), status)


def _decide(
    evidence: MailboxEvidence | None = None,
    attestation: Attestation | None = None,
    facts: Facts = NO_PERSON,
    *,
    address: str = SHARED,
    ack: bool = False,
    unmapped: bool = False,
) -> rules.Verdict:
    return rules.decide(address, evidence, attestation, facts, wide_ack=ack, unmapped=unmapped)


# ---- the texts ----


def test_every_text_is_the_one_the_clients_read() -> None:
    held = json.loads((ROOT / "sdk/testdata/refusals/mail_guard.json").read_text())
    assert held == {
        "card_text": dict(rules.CARD_TEXT),
        "reasons": dict(rules.REASONS),
        "refusal_text": dict(rules.REFUSAL_TEXT),
    }
    # Every rule that refuses has a reason, a refusal and a card line; every pending one a
    # card line alone.
    refusing = set(rules.RULES) - rules.PENDING_RULES
    assert set(rules.REASONS) == refusing
    assert refusing | {rules.CREDENTIAL_UNSCOPED} == set(rules.REFUSAL_TEXT)
    assert set(rules.RULES) | {rules.CREDENTIAL_UNSCOPED} <= set(rules.CARD_TEXT)


# ---- the order of the rules ----


@pytest.mark.parametrize("address", [PERSON, "Kim+Desk@Example.com"])
def test_a_persons_address_in_any_form_is_refused_whatever_else_holds(address: str) -> None:
    verdict = _decide(_evidence(), _attested(), _facts(PERSON), address=address, ack=True)
    assert (verdict.state, verdict.rule, verdict.reason) == (
        "refused",
        "person_address",
        "personal_mailbox",
    )
    assert PERSON not in rules.refusal_text(verdict, SHARED)


def test_facts_that_could_not_be_read_refuse_every_mailbox_as_not_checked() -> None:
    """Fails when a mailbox is admitted on a partial read, or refused by a rule whose text
    sends an admin to attest it, which cannot help."""
    verdict = _decide(_evidence(), _attested(), UNREADABLE, ack=True)
    assert (verdict.state, verdict.rule, verdict.reason) == (
        "refused",
        "person_stores_unread",
        "person_stores_unread",
    )
    assert rules.card_lines(verdict, _evidence(), _attested()) == [
        rules.CARD_TEXT["person_stores_unread"]
    ]
    assert "attest" not in rules.refusal_text(verdict, SHARED)


@pytest.mark.parametrize(
    ("evidence", "attestation", "ack", "unmapped", "expected"),
    [
        # Until the worker reports, a mailbox is stored and withheld, attested or not.
        (None, None, False, False, ("pending", "mailbox_pending", True, "mailbox_pending")),
        (None, _attested(), True, False, ("pending", "mailbox_pending", True, "mailbox_pending")),
        (_evidence(), None, False, True, ("pending", "mailbox_unmapped", True, "mailbox_unmapped")),
        # An attestation answers a missing type alone.
        (
            _evidence("user"),
            _attested(),
            True,
            False,
            ("refused", "user_mailbox", True, "user_mailbox"),
        ),
        (
            _evidence("shared", converted_from="user"),
            _attested(),
            True,
            False,
            ("refused", "converted_mailbox", True, "converted_mailbox"),
        ),
        (
            _evidence("shared", "wider"),
            None,
            True,
            False,
            ("refused", "credential_too_wide", True, "credential_too_wide"),
        ),
        (
            _evidence("shared", "unscoped"),
            None,
            False,
            False,
            ("refused", "credential_too_wide", True, "credential_unscoped"),
        ),
        (
            _evidence("shared", ""),
            None,
            False,
            False,
            ("refused", "credential_too_wide", True, "credential_unscoped"),
        ),
        (_evidence("shared", "unscoped"), None, True, False, ("ok", "", False, "")),
        (
            _evidence(""),
            None,
            False,
            False,
            ("refused", "mailbox_evidence_missing", True, "mailbox_evidence_missing"),
        ),
        (_evidence(""), _attested(), False, False, ("ok", "", True, "")),
        (_evidence("shared"), None, False, False, ("ok", "", True, "")),
        (_evidence("group"), None, False, False, ("ok", "", True, "")),
    ],
)
def test_the_first_rule_that_holds_decides(
    evidence: MailboxEvidence | None,
    attestation: Attestation | None,
    ack: bool,
    unmapped: bool,
    expected: tuple[str, str, bool, str],
) -> None:
    verdict = _decide(evidence, attestation, ack=ack, unmapped=unmapped)
    assert (verdict.state, verdict.rule, verdict.scope_verified, verdict.text) == expected


def test_the_card_names_how_a_mailbox_is_read() -> None:
    ok = _decide(_evidence("group"))
    assert rules.card_lines(ok, _evidence("group"), None) == [
        "Reading: group mailbox, from the directory"
    ]
    attested = _decide(_evidence("", "unscoped"), _attested(), ack=True)
    assert rules.card_lines(attested, _evidence("", "unscoped"), _attested()) == [
        "Reading: attested (support queue)",
        "Credential scope unverified",
    ]
    pending = _decide()
    assert rules.card_lines(pending, None, None) == ["Waiting for the worker's evidence"]


def test_an_address_form_drops_a_sub_address_and_case() -> None:
    assert rules.address_forms(" Help+Desk@Example.com ") == (
        "help+desk@example.com",
        "help@example.com",
    )
    assert rules.address_forms("help@example.com") == ("help@example.com",)
    assert rules.address_forms("+x@example.com") == ("+x@example.com",)


# ---- a call's mail fields over the stored ones ----


def _config(*boxes: str, **attested: Attestation) -> MailConfig:
    return MailConfig(shape=rules.SHAPE, mailboxes=boxes, attestations=attested)


def _after(stored: MailConfig | None, **sent: Any) -> MailConfig:
    fields: dict[str, Any] = {
        "shape": None,
        "mailboxes": None,
        "attestations": None,
        "credential_ack": None,
    }
    return rules.config_after(stored, **(fields | sent), at=AT, most=3)


def _attest(address: str) -> dict[str, Any]:
    return {"address": address, "purpose": "queue", "owner": "support team"}


A, B = "a@example.com", "b@example.com"


def test_a_source_that_is_no_mail_source_takes_no_mail_field() -> None:
    with pytest.raises(BadConfigError) as e:
        _after(None, mailboxes=[A])
    assert e.value.extra["reason"] == "mail_shape"
    with pytest.raises(ValidationError) as v:
        _after(None, shape=rules.SHAPE)
    assert v.value.extra["reason"] == "mailboxes"


def test_an_attestation_sent_for_one_address_keeps_the_others() -> None:
    stored = _after(None, shape=rules.SHAPE, mailboxes=[A, B], attestations=[_attest(A)])
    after = _after(stored, attestations=[_attest(B)])
    assert set(after.attestations) == {A, B} and after.attestations[A] == stored.attestations[A]
    changes = rules.attestation_changes(stored, after)
    assert (changes.added, changes.withdrawn, changes.ack) == ((B,), (), None)


def test_a_withdrawal_removes_its_address_alone_and_none_left_removes_all() -> None:
    stored = _after(
        None, shape=rules.SHAPE, mailboxes=[A, B], attestations=[_attest(A), _attest(B)]
    )
    one = _after(stored, attestations=[{"address": A, "withdraw": True}])
    assert set(one.attestations) == {B}
    assert rules.attestation_changes(stored, one).withdrawn == (A,)
    assert _after(stored, attestations=[]).attestations == {}


def test_an_attestation_sent_again_unchanged_keeps_the_stored_one() -> None:
    """Fails when a retried call that sends an attestation again, with the same purpose and
    owner, stamps it anew: the card would take another version and the journal another
    `widening` record."""
    stored = _after(None, shape=rules.SHAPE, mailboxes=[A], attestations=[_attest(A)])

    def again(attestation: dict[str, Any]) -> MailConfig:
        return rules.config_after(
            stored,
            shape=None,
            mailboxes=[A],
            attestations=[attestation],
            credential_ack=False,
            at="2026-02-03T04:05:06+00:00",
            most=3,
        )

    same = again(_attest(A))
    assert same.as_json() == stored.as_json()
    assert rules.attestation_changes(stored, same) == rules.AttestationChanges()
    replaced = again(_attest(A) | {"owner": "billing team"})
    assert replaced.attestations[A].at == "2026-02-03T04:05:06+00:00"
    assert rules.attestation_changes(stored, replaced).added == (A,)


def test_a_new_list_drops_the_attestation_of_an_address_it_leaves_out() -> None:
    stored = _after(None, shape=rules.SHAPE, mailboxes=[A, B], attestations=[_attest(A)])
    after = _after(stored, mailboxes=[B])
    assert after.mailboxes == (B,) and after.attestations == {}
    assert rules.attestation_changes(stored, after).withdrawn == (A,)


@pytest.mark.parametrize(
    ("sent", "reason"),
    [
        ({"mailboxes": []}, "mailboxes"),
        ({"mailboxes": ["not an address"]}, "mailboxes"),
        (
            {"mailboxes": ["a@example.com", "b@example.com", "c@example.com", "d@example.com"]},
            "too_many_mailboxes",
        ),
        ({"mailboxes": [A], "attestations": [_attest(B)]}, "mailboxes"),
    ],
)
def test_a_list_out_of_bounds_or_a_stray_attestation_is_refused(
    sent: dict[str, Any], reason: str
) -> None:
    with pytest.raises(ValidationError) as e:
        _after(None, shape=rules.SHAPE, **sent)
    assert e.value.extra["reason"] == reason


def test_the_list_is_lower_cased_once_each_and_the_acknowledgement_kept() -> None:
    stored = _after(None, shape=rules.SHAPE, mailboxes=["A@Example.com", A], credential_ack=True)
    assert stored.mailboxes == (A,) and stored.credential_ack
    assert _after(stored, mailboxes=[B]).credential_ack
    assert rules.mail_config(stored.as_json()) == stored
    assert rules.mail_config("") is None
    for later in (json.dumps({"shape": "later_shape"}), "not json"):
        with pytest.raises(rules.MailUnreadable):
            rules.mail_config(later)


@pytest.mark.parametrize(
    "fields",
    [
        {"attestations": [{"address": A, "purpose": "p", "owner": "o"}]},
        {"attestations": {A: "support queue"}},
        {"mailboxes": A},
        {"mailboxes": [{"address": A}]},
    ],
)
def test_mail_fields_of_another_form_are_unreadable(fields: dict[str, Any]) -> None:
    """Fails when a mail column of the email-thread shape whose fields a later build wrote
    in another form raises anything but MailUnreadable, which the claim and the source
    list catch to block that source alone."""
    with pytest.raises(rules.MailUnreadable):
        rules.mail_config(json.dumps({"shape": rules.SHAPE, "mailboxes": [A], **fields}))


def test_a_mail_column_a_later_build_wrote_answers_a_retry() -> None:
    """Fails when a call reads a mail column it cannot parse as no mail source, or answers
    a refusal a client does not retry while the later build rolls out: the update, which
    is not idempotent, as a call that may have written (`retryable: false`)."""
    with pytest.raises(OverloadedError) as e:
        mail_guard.stored_config(json.dumps({"shape": "later_shape"}))
    assert e.value.extra == {
        "retry_after_s": 30,
        "reason": "rollout_incomplete",
        "retryable": True,
    }
    body = _answer(e.value, ops_sources.knowledge_source_update)
    assert (body["code"], body["reason"]) == ("OVERLOADED", "rollout_incomplete")
    assert (body["retryable"], body["retry_after_s"]) == (True, 30)
    assert body["next_step"] == "Retry after 30 seconds."


# ---- the person stores ----


class _Stores:
    """Every store the facts read: the forms each holds, each call, and one that fails."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.held: dict[str, set[str]] = {}
        self.calls: dict[str, list[Any]] = {}
        self.fail = ""

        def reader(name: str) -> Any:
            async def read(*args: Any) -> Any:
                self.calls.setdefault(name, []).append(args)
                if self.fail == name:
                    raise ConnectionError("down")
                return self.held.get(name, set())

            return read

        async def history(wanted: Any) -> set[tuple[str, str]]:
            self.calls.setdefault("history", []).append(list(wanted))
            if self.fail == "history":
                raise ConnectionError("down")
            return {p for p in wanted if p[1] in self.held.get("history", set())}

        monkeypatch.setattr(scim, "addresses_held", reader("provisioning"))
        monkeypatch.setattr(alias_rows, "held_by_accounts", reader("accounts"))
        monkeypatch.setattr(alias_rows, "released_by_accounts", reader("released"))
        monkeypatch.setattr(alias_rows, "addresses_named", reader("aliases"))
        monkeypatch.setattr(org_identity, "known_address", reader("directory"))
        monkeypatch.setattr(person_addresses, "held", history)
        monkeypatch.setattr(speaker_entries, "emails_held", reader("kept_out"))


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> _Stores:
    return _Stores(monkeypatch)


async def test_each_store_is_read_once_over_every_form(stores: _Stores) -> None:
    boxes = ["p@example.com", "a+desk@example.com", "d@example.com", "h@example.com"]
    boxes += ["v@example.com", "r@example.com"]
    stores.held = {
        "provisioning": {"p@example.com"},
        "accounts": {"v@example.com"},
        "released": {"r@example.com"},
        "aliases": {"a@example.com"},
        "directory": {address_hash(ORG, "d@example.com")},
        "history": {address_hash("", "h@example.com")},
    }
    facts = await mail_guard.facts_for(ORG, [*boxes, "free@example.com"])
    for box in boxes:
        assert _decide(facts=facts, address=box).rule == "person_address", box
    assert _decide(facts=facts, address="free@example.com").rule == "mailbox_pending"
    assert {name: len(c) for name, c in stores.calls.items()} == dict.fromkeys(
        ("provisioning", "accounts", "released", "aliases", "directory", "history", "kept_out"), 1
    )
    # The sub-address's base form is read too, and the cell's history by the cell's hash.
    ((org, forms),) = stores.calls["provisioning"]
    assert org == ORG and "a@example.com" in forms
    (pairs,) = stores.calls["history"]
    assert ("", address_hash("", "h@example.com")) in pairs


async def test_a_blank_address_reads_no_store(stores: _Stores) -> None:
    """Fails when a blank address is hashed, which raises, or sent to any store."""
    assert await mail_guard.facts_for(ORG, ["", "  "]) == Facts()
    assert stores.calls == {}


async def test_an_erased_persons_kept_out_address_is_refused(stores: _Stores) -> None:
    stores.held = {"kept_out": {address_hash(ORG, PERSON)}}
    facts = await mail_guard.facts_for(ORG, [PERSON])
    assert _decide(facts=facts, address=PERSON).rule == "person_address"


@pytest.mark.parametrize(
    "failing",
    ["provisioning", "accounts", "released", "aliases", "directory", "history", "kept_out"],
)
async def test_a_store_that_cannot_be_read_refuses_every_mailbox(
    stores: _Stores, failing: str, caplog: pytest.LogCaptureFixture
) -> None:
    stores.fail = failing
    with caplog.at_level(logging.WARNING):
        facts = await mail_guard.facts_for(ORG, [SHARED])
    assert facts == UNREADABLE
    # The log names what each failed read raised.
    assert "mail guard facts unavailable: ConnectionError" in caplog.text
    assert _decide(_evidence(), facts=facts).rule == "person_stores_unread"


# ---- knowledge.source.worker_assign and its preview ----


class _Writes:
    """The card rows and the journal records a call writes, in order."""

    def __init__(self) -> None:
        self.order: list[str] = []
        self.cards: list[dict[str, Any]] = []
        self.journal: list[governance_journal.Change] = []


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch, registry: _Registry) -> _Writes:
    w = _Writes()

    async def write_changes(src: Any, stored: Any, changes: Any) -> Any:
        if not changes:
            return None
        w.order.append("card")
        w.cards.append(dict(changes))
        return dict(changes)

    async def record(changes: Any, **_: Any) -> list[str]:
        batch = [changes] if isinstance(changes, governance_journal.Change) else list(changes)
        w.order.extend(f"journal:{c.effect}" for c in batch)
        w.journal.extend(batch)
        return []

    monkeypatch.setattr(catalog_admin, "write_changes", write_changes)
    monkeypatch.setattr(governance_journal, "record", record)
    return w


def _person_facts(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> list[Any]:
    asked: list[Any] = []

    async def facts_for(org: str, boxes: Any) -> Facts:
        asked.append(sorted(boxes))
        return _facts(*addresses)

    monkeypatch.setattr(mail_guard, "facts_for", facts_for)
    return asked


@contextmanager
def _caller(*, person: bool, transport: str = "http") -> Iterator[None]:
    subject = ADMIN if person else HOST
    with pytest.MonkeyPatch.context() as m:
        m.setattr(document_rules.invocation, "call_transport", lambda: transport)
        caller = principal("admin", subject=subject, namespaces=(HOME,), service_account=not person)
        with acting_as(caller):
            yield


def _mail_body(**over: Any) -> KnowledgeSourceWorkerAssignInput:
    return _body(**({"shape": "email_thread", "mailboxes": [SHARED, PERSON]} | over))


async def test_assign_refuses_a_persons_mailbox_and_writes_nothing(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person_facts(monkeypatch, PERSON)
    with _caller(person=False), pytest.raises(ValidationError) as e:
        await assigned.handle_knowledge_source_worker_assign(_mail_body())
    assert e.value.extra["reason"] == "personal_mailbox"
    assert e.value.extra["mailboxes"] == [
        {
            "address": PERSON,
            "rule": "person_address",
            "text": rules.REFUSAL_TEXT["person_address"].format(address=PERSON),
        }
    ]
    assert registry.written == [] and writes.order == []


async def test_assign_stores_a_mailbox_pending_until_the_worker_reports(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person_facts(monkeypatch)
    with _caller(person=False):
        out = await assigned.handle_knowledge_source_worker_assign(_mail_body(mailboxes=[SHARED]))
    assert [(m.address, m.verdict, m.rule) for m in out.mailboxes or []] == [
        (SHARED, "pending", "mailbox_pending")
    ]
    (card,) = writes.cards
    assert rules.mail_config(card["mail"]) == _config(SHARED)
    assert registry.written and out.changed
    subject = assigned.worker_assign_audit_subject(_mail_body(mailboxes=[SHARED]), out.model_dump())
    assert subject["shape"] == "email_thread" and subject["mailboxes"] == 1
    assert SHARED not in json.dumps(subject)


@pytest.mark.parametrize(
    ("acts", "counted"),
    [
        ([_attest(SHARED), {"address": PERSON, "withdraw": True}], (1, 1, False)),
        ([], (0, 0, True)),
    ],
)
def test_the_audit_subject_counts_the_acts_and_says_when_all_are_withdrawn(
    acts: list[dict[str, Any]], counted: tuple[int, int, bool]
) -> None:
    body = _mail_body(mailbox_attestations=acts)
    out = {"name": "notes", "source_id": "s_1", "created": False, "changed": True}
    subject = assigned.worker_assign_audit_subject(body, out)
    assert (subject["attested"], subject["withdrawn"], subject["withdrew_all"]) == counted


@pytest.mark.parametrize("field", ["purpose", "owner"])
def test_an_attestation_names_no_email_address(field: str) -> None:
    # Both are kept in clear on the card and in the journal, which no erasure reaches.
    with pytest.raises(pydantic.ValidationError, match="name no email address"):
        KnowledgeSourceMailboxAttestation(**(_attest(SHARED) | {field: f"ask <{PERSON}>"}))


@pytest.mark.parametrize(
    "sent",
    [
        {"mailbox_attestations": [_attest(SHARED)]},
        {"mailbox_attestations": [{"address": SHARED, "withdraw": True}]},
        {"mailbox_credential_ack": True},
    ],
)
@pytest.mark.parametrize(("person", "transport"), [(False, "http"), (True, "mcp")])
async def test_only_a_person_over_http_attests(
    registry: _Registry,
    writes: _Writes,
    monkeypatch: pytest.MonkeyPatch,
    sent: dict[str, Any],
    person: bool,
    transport: str,
) -> None:
    asked = _person_facts(monkeypatch)
    with _caller(person=person, transport=transport), pytest.raises(AuthInsufficientError) as e:
        await assigned.handle_knowledge_source_worker_assign(_mail_body(mailboxes=[SHARED], **sent))
    assert e.value.extra["reason"] == "person_only"
    assert e.value.extra["refused_action"] == "mailbox_attestation"
    assert "--attest-mailbox" in str(e.value)
    assert registry.written == [] and writes.order == [] and asked == []
    assert registry.fleet_asked == []


async def test_a_persons_attestation_is_journaled_after_the_card_row(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person_facts(monkeypatch)
    with _caller(person=True):
        out = await assigned.handle_knowledge_source_worker_assign(
            _mail_body(mailboxes=[SHARED], mailbox_attestations=[_attest(SHARED)])
        )
    assert writes.order == ["card", "journal:widening"]
    (record,) = writes.journal
    assert record.kind == "mailbox_attestations" and record.body["attested"] is True
    assert record.body["address_sha256"] == address_hash(registry.written[-1].org, SHARED)
    assert SHARED not in json.dumps(record.body)
    # Who attested is the record's actor alone, which the journal seals.
    assert ADMIN in record.actor and ADMIN not in json.dumps(record.body)
    assert [m.purpose for m in out.mailboxes or []] == ["queue"]


def _sealed(change: governance_journal.Change) -> dict[str, Any]:
    """`change` as the journal appends it: its outbox row's record, sealed."""
    row = {**governance_journal._row(change), "committed_at": datetime(2026, 1, 2, tzinfo=UTC)}
    record = journal_store.Pending.from_row(row).record
    return journal_store.seal_record(record, key=bytes(range(32)), period="2026-01")


def test_no_journal_record_of_a_mail_act_keeps_an_admins_subject_in_clear() -> None:
    """Fails when a record of an attestation, a withdrawal or the acknowledgement names the
    admin under a body key the journal does not seal: the signed journal keeps that copy
    after the month key that seals the record's actor is destroyed."""
    src = KnowledgeSource(org=ORG, namespace=NS, name="help", kind="mcp", source_id="s_1")
    before = _after(None, shape=rules.SHAPE, mailboxes=[A, B], attestations=[_attest(A)])
    after = _after(
        before,
        attestations=[{"address": A, "withdraw": True}, _attest(B)],
        credential_ack=True,
    )
    with _caller(person=True):
        restrictive, widening = mail_guard.journal_changes(src, before, after)
    assert [c.effect for c in restrictive] == ["restrictive"]
    assert [c.effect for c in widening] == ["widening", "widening"]
    for change in (*restrictive, *widening):
        assert ADMIN in change.actor
        sealed = _sealed(change)
        assert sealed["actor"].startswith("s1:2026-01:")
        assert ADMIN not in json.dumps(sealed)


async def test_assign_waits_for_every_process_to_read_mail_sources(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the assignment, which is not idempotent, answers the mail fleet gate as a
    call that may have written (`retryable: false`), or when the refused call reads a
    person store, takes the sources lease or writes anything. The body is built as HTTP
    builds it."""
    asked = _person_facts(monkeypatch)
    registry.fleet_behind = {rules.MAIL_SOURCES_MIGRATION}
    for call, sent, op in (
        (
            assigned.handle_knowledge_source_worker_assign,
            _mail_body(),
            ops_sources.knowledge_source_worker_assign,
        ),
        (
            assigned.handle_knowledge_source_worker_assign_preview,
            KnowledgeSourceWorkerAssignPreviewInput(**_mail_body().model_dump(exclude_unset=True)),
            ops_sources.knowledge_source_worker_assign_preview,
        ),
    ):
        with _caller(person=False), pytest.raises(OverloadedError) as e:
            await call(sent)  # type: ignore[operator]
        assert e.value.extra == _FLEET_BEHIND
        assert e.value.message == machines.ROLLOUT_INCOMPLETE
        body = _answer(e.value, op)
        assert (body["code"], body["reason"]) == ("OVERLOADED", "rollout_incomplete")
        assert (body["retryable"], body["retry_after_s"]) == (True, 30)
        assert body["next_step"] == "Retry after 30 seconds."
    assert not ops_sources.knowledge_source_worker_assign.idempotent
    assert registry.written == [] and writes.order == [] and asked == []
    assert registry.leases == []


def _unread(monkeypatch: pytest.MonkeyPatch) -> None:
    async def facts_for(org: str, boxes: Any) -> Facts:
        return UNREADABLE

    monkeypatch.setattr(mail_guard, "facts_for", facts_for)


def _store_unread(e: pytest.ExceptionInfo[OverloadedError]) -> None:
    """A retryable 503 that sends nobody to an attestation, which could not help. Fails
    when the assignment or the update, neither idempotent, answers it as a call that may
    have written (`retryable: false`)."""
    assert e.value.extra == {
        "retry_after_s": 5,
        "reason": "person_stores_unread",
        "retryable": True,
    }
    assert "attest" not in str(e.value)
    for op in (ops_sources.knowledge_source_worker_assign, ops_sources.knowledge_source_update):
        body = _answer(e.value, op)
        assert not op.idempotent
        assert (body["code"], body["reason"]) == ("OVERLOADED", "person_stores_unread")
        assert (body["retryable"], body["retry_after_s"]) == (True, 5)


async def test_assign_and_its_preview_answer_a_retry_when_a_person_store_is_unread(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person store that cannot be read refuses the call as missing evidence,
    a 422 a client does not retry, or when anything is written."""
    _unread(monkeypatch)
    for call, body in (
        (assigned.handle_knowledge_source_worker_assign, _mail_body()),
        (
            assigned.handle_knowledge_source_worker_assign_preview,
            KnowledgeSourceWorkerAssignPreviewInput(**_mail_body().model_dump(exclude_unset=True)),
        ),
    ):
        with _caller(person=False), pytest.raises(OverloadedError) as e:
            await call(body)  # type: ignore[operator]
        _store_unread(e)
    assert registry.written == [] and writes.order == []


async def test_the_preview_answers_every_verdict_and_writes_nothing(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person_facts(monkeypatch, PERSON)

    def journaled(*_: Any) -> Any:
        raise AssertionError("a preview builds no journal record")

    monkeypatch.setattr(mail_guard, "journal_changes", journaled)
    body = _mail_body(mailbox_attestations=[_attest(SHARED)])
    with _caller(person=False):
        out = await assigned.handle_knowledge_source_worker_assign_preview(
            KnowledgeSourceWorkerAssignPreviewInput(**body.model_dump(exclude_unset=True))
        )
    shown = {m.address: (m.verdict, m.rule, m.refusal) for m in out.mailboxes or []}
    assert shown[SHARED] == ("pending", "mailbox_pending", "")
    assert shown[PERSON][:2] == ("refused", "person_address")
    assert shown[PERSON][2] == rules.REFUSAL_TEXT["person_address"].format(address=PERSON)
    assert registry.written == [] and writes.order == []


# ---- knowledge.source.update ----


@pytest.fixture
def mail_world(world: CardWorld, monkeypatch: pytest.MonkeyPatch) -> CardWorld:
    """The card world with every process reading mail sources, no person found, and the
    journal recorded in order with the card rows."""
    behind: set[int] = set()
    w: Any = world
    w.behind = behind
    w.entries = {}
    w.facts = Facts()
    w.order = []
    w.journal = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return world.fleet_ready and migration not in behind

    async def sync_detail(src: Any) -> dict[str, Any]:
        return {mail_guard.STATE_KEY: w.entries}

    async def facts_for(org: str, boxes: Any) -> Facts:
        return w.facts

    async def record(changes: Any, **_: Any) -> list[str]:
        batch = [changes] if isinstance(changes, governance_journal.Change) else list(changes)
        w.order.extend(f"journal:{c.effect}" for c in batch)
        w.journal.extend(batch)
        return []

    real_insert = world.ch.insert

    async def insert(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        w.order.append("card")
        await real_insert(table, rows, **kw)

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(source_ops, "sync_detail", sync_detail)
    monkeypatch.setattr(mail_guard, "facts_for", facts_for)
    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(world.ch, "insert", insert)
    monkeypatch.setattr(document_rules.invocation, "call_transport", lambda: "http")
    return world


def _store_mail(w: CardWorld, config: MailConfig, **reported: MailboxEvidence) -> None:
    w.store(NS, "team-chat", "s_1", mail=config.as_json())
    w.entries = {  # type: ignore[attr-defined]
        a: {"evidence": e.as_json(), "mapped": True} for a, e in reported.items()
    }


def _person_admin() -> Any:
    return acting_as(principal("admin", org=ORG, subject=ADMIN, service_account=False))


@pytest.mark.source_controls
async def test_update_of_a_source_that_is_no_mail_source_is_refused(mail_world: CardWorld) -> None:
    with pytest.raises(BadConfigError) as e:
        await catalog_admin.update_card(mail_world.sources["team-chat"], update(mailboxes=[A]))
    assert e.value.extra["reason"] == "mail_shape"
    assert mail_world.written() == []


@pytest.mark.source_controls
async def test_update_refuses_a_user_mailbox_the_worker_reported(mail_world: CardWorld) -> None:
    _store_mail(mail_world, _config(A), **{A: _evidence("user")})
    with pytest.raises(ValidationError) as e:
        await catalog_admin.update_card(mail_world.sources["team-chat"], update(mailboxes=[A]))
    assert e.value.extra["reason"] == "personal_mailbox"
    assert e.value.extra["mailboxes"][0]["rule"] == "user_mailbox"
    assert mail_world.written() == []


@pytest.mark.source_controls
async def test_an_attestation_admits_a_mailbox_with_no_type_and_its_withdrawal_goes_first(
    mail_world: CardWorld,
) -> None:
    w: Any = mail_world
    _store_mail(mail_world, _config(A, B), **{A: _evidence(""), B: _evidence("shared")})
    with pytest.raises(ValidationError) as e:
        await catalog_admin.update_card(mail_world.sources["team-chat"], update(mailboxes=[A, B]))
    assert e.value.extra["reason"] == "mailbox_evidence_missing"
    with _person_admin():
        out = await catalog_admin.update_card(
            mail_world.sources["team-chat"], update(mailbox_attestations=[_attest(A)])
        )
    assert {m.address: m.verdict for m in out.mailboxes or []} == {A: "ok", B: "ok"}
    assert w.order == ["card", "journal:widening"]
    (row,) = mail_world.written()
    assert set(rules.mail_config(row["mail"]).attestations) == {A}  # type: ignore[union-attr]
    # Attesting B keeps A's attestation, and journals B alone.
    with _person_admin():
        await catalog_admin.update_card(
            mail_world.sources["team-chat"], update(mailbox_attestations=[_attest(B)])
        )
    assert [c.body["address_sha256"] for c in w.journal] == [
        address_hash(ORG, A),
        address_hash(ORG, B),
    ]
    w.order.clear()
    with _person_admin(), pytest.raises(ValidationError):
        # A withdrawn leaves A with no type and no attestation: refused, nothing written.
        await catalog_admin.update_card(
            mail_world.sources["team-chat"],
            update(mailbox_attestations=[{"address": A, "withdraw": True}]),
        )
    assert w.order == []
    with _person_admin():
        await catalog_admin.update_card(
            mail_world.sources["team-chat"],
            update(mailboxes=[B], mailbox_attestations=[{"address": B, "withdraw": True}]),
        )
    # Both withdrawn, each recorded before the row stops naming it.
    assert w.order == ["journal:restrictive", "journal:restrictive", "card"]


@pytest.mark.source_controls
@pytest.mark.parametrize(
    ("mailboxes", "reason"),
    [
        ([""], "mailboxes"),
        (["  "], "mailboxes"),
        (
            [
                f"m{i}@example.com"
                for i in range(settings.knowledge_mail_mailboxes_per_source_max + 1)
            ],
            "too_many_mailboxes",
        ),
    ],
)
async def test_update_checks_the_sent_list_before_any_person_store_is_read(
    mail_world: CardWorld, monkeypatch: pytest.MonkeyPatch, mailboxes: list[str], reason: str
) -> None:
    """Fails when an update reads the person stores for a list it then refuses: a blank
    address raised from its hash as a 500, and a list over the cap was read in full first."""
    _store_mail(mail_world, _config(A), **{A: _evidence("shared")})

    async def unread(org: str, boxes: Any) -> Facts:
        raise AssertionError("the person stores read for a refused list")

    monkeypatch.setattr(mail_guard, "facts_for", unread)
    with pytest.raises(ValidationError) as e:
        await catalog_admin.update_card(
            mail_world.sources["team-chat"], update(mailboxes=mailboxes)
        )
    assert e.value.extra["reason"] == reason
    assert mail_world.written() == []


@pytest.mark.source_controls
async def test_an_attestation_sent_again_writes_and_records_nothing(
    mail_world: CardWorld,
) -> None:
    w: Any = mail_world
    _store_mail(mail_world, _config(A), **{A: _evidence("")})
    sent = update(mailbox_attestations=[_attest(A)], mailbox_credential_ack=True)
    with _person_admin():
        await catalog_admin.update_card(mail_world.sources["team-chat"], sent)
        w.order.clear()
        out = await catalog_admin.update_card(mail_world.sources["team-chat"], sent)
    assert w.order == []
    assert [m.verdict for m in out.mailboxes or []] == ["ok"]


@pytest.mark.source_controls
async def test_mail_fields_and_a_description_are_one_card_row(mail_world: CardWorld) -> None:
    _store_mail(mail_world, _config(A), **{A: _evidence("shared")})
    await catalog_admin.update_card(
        mail_world.sources["team-chat"], update(mailboxes=[A, B], description="The help queue")
    )
    (row,) = mail_world.written()
    assert row["description"] == "The help queue"
    assert rules.mail_config(row["mail"]).mailboxes == (A, B)  # type: ignore[union-attr]
    with pytest.raises(BadConfigError) as e:
        catalog_admin.require_card_alone(update(mailboxes=[A], paused=True))
    assert e.value.extra["reason"] == "card_alone"


@pytest.mark.source_controls
@pytest.mark.parametrize("sent", [{"mailboxes": [A]}, {"mailbox_attestations": [_attest(A)]}])
@pytest.mark.parametrize(
    "cards_behind", [False, True], ids=["behind the mail migration", "behind every migration"]
)
async def test_update_waits_for_every_process_to_read_mail_sources(
    mail_world: CardWorld, sent: dict[str, Any], cards_behind: bool
) -> None:
    """Fails when the update, which is not idempotent, answers the mail fleet gate as a call
    that may have written (`retryable: false`), when a fleet behind the card table's
    migration too, or unread, gets the card gate's refusal, which names no `retryable`, or
    when the refused call takes the sources lease, or writes a card row or a journal record.
    The body is built as HTTP builds it."""
    w: Any = mail_world
    _store_mail(mail_world, _config(A))
    if cards_behind:
        mail_world.fleet_ready = False
    else:
        w.behind.add(rules.MAIL_SOURCES_MIGRATION)
    with _person_admin(), pytest.raises(OverloadedError) as e:
        await catalog_admin.update_card(mail_world.sources["team-chat"], update(**sent))
    assert e.value.extra == _FLEET_BEHIND
    assert e.value.message == machines.ROLLOUT_INCOMPLETE
    op = ops_sources.knowledge_source_update
    body = _answer(e.value, op)
    assert (op.idempotent, body["code"]) == (False, "OVERLOADED")
    assert (body["reason"], body["next_step"]) == ("rollout_incomplete", "Retry after 30 seconds.")
    assert (body["retryable"], body["retry_after_s"]) == (True, 30)
    assert mail_world.written() == [] and w.order == [] and mail_world.leases == []


@pytest.mark.source_controls
async def test_update_takes_an_attestation_only_from_a_person(mail_world: CardWorld) -> None:
    _store_mail(mail_world, _config(A))
    with pytest.raises(AuthInsufficientError) as e:
        await catalog_admin.update_card(
            mail_world.sources["team-chat"], update(mailbox_credential_ack=True)
        )
    assert e.value.extra["refused_action"] == "mailbox_attestation"
    assert mail_world.written() == [] and mail_world.order == []  # type: ignore[attr-defined]


@pytest.mark.source_controls
async def test_update_of_a_card_a_later_build_wrote_answers_a_retry_and_writes_nothing(
    mail_world: CardWorld,
) -> None:
    """Fails when the update writes a card row or a journal record before it reads the
    stored mail column: its refusal says the call stored nothing (`retryable`)."""
    w: Any = mail_world
    mail_world.store(NS, "team-chat", "s_1", mail=json.dumps({"shape": "later_shape"}))
    with pytest.raises(OverloadedError) as e:
        await catalog_admin.update_card(mail_world.sources["team-chat"], update(mailboxes=[A]))
    body = _answer(e.value, ops_sources.knowledge_source_update)
    assert (body["reason"], body["retryable"]) == ("rollout_incomplete", True)
    assert (body["retry_after_s"], body["next_step"]) == (30, "Retry after 30 seconds.")
    assert mail_world.written() == [] and w.order == []


@pytest.mark.source_controls
async def test_update_answers_a_retry_when_a_person_store_is_unread(
    mail_world: CardWorld,
) -> None:
    w: Any = mail_world
    _store_mail(mail_world, _config(A), **{A: _evidence("shared")})
    w.facts = UNREADABLE
    with pytest.raises(OverloadedError) as e:
        await catalog_admin.update_card(mail_world.sources["team-chat"], update(mailboxes=[A]))
    _store_unread(e)
    assert mail_world.written() == [] and w.order == []
