"""A mail source's pass: the claim names each mailbox with why it is withheld, decided
again on fresh facts, and the last commit's evidence becomes the sync state's entries,
decided as it lands."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances
from server.core.errors import LoomServerError
from server.core.upstream_budget import BudgetKey
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerMailboxEvidence
from server.knowledge.app import mail_guard, source_draw
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import mail_guard as rules
from server.knowledge.domain.mail_guard import UNREADABLE, Facts, MailboxEvidence, MailConfig
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from tests.unit.test_source_worker_ops import _claim, _done, _Library, _World
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

ORG = "acme"
A, B, C = "a@example.com", "b@example.com", "c@example.com"
SRC = KnowledgeSource(org=ORG, namespace="support", name="help", kind="mcp", source_id="s_1")


class _Pass:
    """The card's mail column, the facts each pass reads and the refusals counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.mail = ""
        self.persons: set[str] = set()
        self.refused: list[str] = []
        self.fleet = True  # every live process reads mail sources
        self.readable = True  # every person store answers
        self.reads = 0

        async def read_mail(org: str, namespace: str, keys: Any) -> dict[Any, str]:
            assert list(keys) == [(SRC.name, SRC.source_id)]
            self.reads += 1
            return {keys[0]: self.mail} if self.mail else {}

        async def fleet_at_cached(migration: int) -> bool:
            assert migration == rules.MAIL_SOURCES_MIGRATION
            return self.fleet

        async def facts_for(org: str, boxes: Any) -> Facts:
            if not self.readable:
                return UNREADABLE
            return Facts(frozenset(self.persons))

        monkeypatch.setattr(catalog_store, "read_mail", read_mail)
        monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
        monkeypatch.setattr(mail_guard, "facts_for", facts_for)
        monkeypatch.setattr(
            mail_guard, "record_mail_mailbox_refused", lambda *, rule: self.refused.append(rule)
        )

    def card(self, *boxes: str, ack: bool = False) -> None:
        self.mail = MailConfig(rules.SHAPE, boxes, credential_ack=ack).as_json()


@pytest.fixture
def mail_pass(monkeypatch: pytest.MonkeyPatch) -> _Pass:
    return _Pass(monkeypatch)


def _entry(evidence: MailboxEvidence) -> dict[str, Any]:
    return {"evidence": evidence.as_json(), "mapped": True}


async def test_a_source_that_is_no_mail_source_names_no_mailbox(mail_pass: _Pass) -> None:
    assert await mail_guard.claim_mailboxes(SRC, {}) is None
    report = [KnowledgeSourceWorkerMailboxEvidence(address=A, type="shared")]
    assert await mail_guard.reported(SRC, {}, report) is None


async def test_before_every_process_reads_mail_sources_a_claim_reads_no_card(
    mail_pass: _Pass,
) -> None:
    """Fails when a claim reads the card, and so can fail on it, while no source can be a
    mail source."""
    mail_pass.card(A)
    mail_pass.fleet = False
    assert await mail_guard.claim_mailboxes(SRC, {}) is None
    assert mail_pass.reads == 0


async def test_the_claim_withholds_each_mailbox_not_admitted_and_counts_each_refusal(
    mail_pass: _Pass,
) -> None:
    mail_pass.card(A, B, C)
    mail_pass.persons = {C}
    detail = {
        mail_guard.STATE_KEY: {
            A: _entry(MailboxEvidence(type="shared", credential_scope="mailboxes")),
            C: _entry(MailboxEvidence(type="shared", credential_scope="mailboxes")),
        }
    }
    named = await mail_guard.claim_mailboxes(SRC, detail)
    assert [(m.address, m.withheld) for m in named or []] == [
        (A, ""),
        (B, "mailbox_pending"),
        # A person found since the last pass withholds their mailbox from this one.
        (C, "mailbox_refused:person_address"),
    ]
    assert mail_pass.refused == ["person_address"]


async def test_a_card_this_build_cannot_read_raises_mail_unreadable(mail_pass: _Pass) -> None:
    mail_pass.mail = '{"shape": "later_shape"}'
    with pytest.raises(rules.MailUnreadable):
        await mail_guard.claim_mailboxes(SRC, {})


async def test_the_last_commit_stores_each_mailboxs_evidence_and_verdict(
    mail_pass: _Pass,
) -> None:
    mail_pass.card(A, B, C, ack=True)
    first = MailboxEvidence(type="group", credential_scope="mailboxes", reported_at="earlier")
    detail = {mail_guard.STATE_KEY: {A: _entry(first), B: _entry(MailboxEvidence(type="shared"))}}
    report = [
        KnowledgeSourceWorkerMailboxEvidence(address=A, type="group", credential_scope="mailboxes"),
        KnowledgeSourceWorkerMailboxEvidence(address="B@Example.com", failed=True),
    ]
    entries = await mail_guard.reported(SRC, detail, report)
    assert entries is not None and list(entries) == [A, B, C]
    # The same evidence keeps when it was first reported.
    assert entries[A]["evidence"]["reported_at"] == "earlier"
    assert (entries[A]["verdict"], entries[A]["rule"]) == ("ok", "")
    # A failed read keeps what the server held.
    assert entries[B]["evidence"]["type"] == "shared" and entries[B]["mapped"] is True
    assert (entries[B]["verdict"], entries[B]["scope_verified"]) == ("ok", False)
    # A mailbox the report leaves out is one the worker's mapping does not name.
    assert (entries[C]["mapped"], entries[C]["verdict"], entries[C]["rule"]) == (
        False,
        "pending",
        "mailbox_unmapped",
    )
    assert all("checked_at" in e for e in entries.values())


async def test_new_evidence_is_decided_as_it_lands(mail_pass: _Pass) -> None:
    mail_pass.card(A)
    report = [KnowledgeSourceWorkerMailboxEvidence(address=A, type="user")]
    entries = await mail_guard.reported(SRC, {}, report)
    assert entries is not None
    assert (entries[A]["verdict"], entries[A]["rule"]) == ("refused", "user_mailbox")
    assert entries[A]["evidence_sha256"] == MailboxEvidence(type="user").sha256()
    # A card between passes shows the verdict of the last check with today's card.
    shown = mail_guard.shown(
        rules.mail_config(mail_pass.mail),  # type: ignore[arg-type]
        entries,
        mail_guard.decide_all(
            rules.mail_config(mail_pass.mail),  # type: ignore[arg-type]
            entries,
            mail_guard.last_facts(entries),
        ),
    )
    assert [(m.verdict, m.rule, m.text) for m in shown] == [
        ("refused", "user_mailbox", rules.CARD_TEXT["user_mailbox"])
    ]


async def test_a_claim_that_cannot_read_every_person_store_withholds_each_mailbox(
    mail_pass: _Pass,
) -> None:
    """Fails when a mailbox is read on a partial read, or named and counted as refused by
    another rule."""
    mail_pass.card(A, B)
    mail_pass.readable = False
    detail = {mail_guard.STATE_KEY: {A: _entry(MailboxEvidence(type="shared"))}}
    named = await mail_guard.claim_mailboxes(SRC, detail)
    assert [(m.address, m.withheld) for m in named or []] == [
        (A, "mailbox_refused:person_stores_unread"),
        (B, "mailbox_refused:person_stores_unread"),
    ]
    assert mail_pass.refused == ["person_stores_unread", "person_stores_unread"]


async def test_a_commit_that_could_not_read_every_person_store_shows_its_verdict(
    mail_pass: _Pass,
) -> None:
    """Fails when a card between passes decides again on no facts after a commit that could
    not read the person stores, so a person's mailbox that commit refused would show as
    read, or when it shows the mailbox refused for a reason an attestation answers."""
    mail_pass.card(A)
    mail_pass.readable = False
    report = [
        KnowledgeSourceWorkerMailboxEvidence(address=A, type="shared", credential_scope="mailboxes")
    ]
    entries = await mail_guard.reported(SRC, {}, report)
    assert entries is not None and entries[A]["facts_read"] is False
    assert entries[A]["rule"] == "person_stores_unread"
    config = rules.mail_config(mail_pass.mail)
    assert config is not None
    verdicts = mail_guard.decide_all(config, entries, mail_guard.last_facts(entries))
    [shown] = mail_guard.shown(config, entries, verdicts)
    assert (shown.verdict, shown.rule, shown.text) == (
        "refused",
        "person_stores_unread",
        rules.CARD_TEXT["person_stores_unread"],
    )
    assert "attest" not in shown.refusal
    # A commit that reads every store decides on what it read.
    mail_pass.readable = True
    entries = await mail_guard.reported(SRC, {mail_guard.STATE_KEY: entries}, report)
    assert entries is not None and entries[A]["facts_read"] is True
    verdicts = mail_guard.decide_all(config, entries, mail_guard.last_facts(entries))
    assert verdicts[A].state == "ok"


# ---- through the claim and the commit ----


class _MailSource:
    """A source assigned to the worker whose mail column every read answers: `mail`, which
    names the mailboxes given until a case replaces it, with each read's keys in `reads`."""

    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch, *boxes: str) -> None:
        self.src = world.assign()
        self.mail = MailConfig(rules.SHAPE, boxes).as_json()
        self.reads: list[Any] = []

        async def read_mail(org: str, namespace: str, keys: Any) -> dict[Any, str]:
            self.reads.append(keys)
            return {(self.src.name, self.src.source_id): self.mail}

        monkeypatch.setattr(catalog_store, "read_mail", read_mail)


def _no_person_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every person store answers, with no person."""

    async def facts_for(org: str, addresses: Any) -> Facts:
        return Facts()

    monkeypatch.setattr(mail_guard, "facts_for", facts_for)


def _every_process_reads_mail(world: _World) -> None:
    """Every live process runs the mail sources migration from now, the cached answer of an
    earlier claim dropped."""
    world.fleet.add(rules.MAIL_SOURCES_MIGRATION)
    instances._fleet.clear()


def test_a_claim_whose_mailboxes_cannot_be_decided_holds_no_budget_share(
    world: _World, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the claim reserves the turn's share of the upstream budget before it
    decides the mailboxes: a read that fails there would hold the share until its lease
    ends, and shrink every other turn's on that upstream."""
    world.assign()

    async def unreadable(src: Any, detail: Any) -> None:
        raise ConnectionError("the card could not be read")

    monkeypatch.setattr(mail_guard, "claim_mailboxes", unreadable)
    with pytest.raises(ConnectionError):
        _claim(budget_want_rps=1.0)
    credential, upstream = source_draw.key_parts(world.rows["notes"])
    assert not upstream_budgets.holds(BudgetKey(ORG, credential, upstream))


def test_a_card_a_later_build_wrote_blocks_its_source_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mail column this build cannot read fails the whole claim, which stops
    every other source of the worker too, or starts a turn of its source, which would
    withhold no mailbox its card names."""
    later = world.assign()
    world.assign(name="board")

    async def read_mail(org: str, namespace: str, keys: Any) -> dict[Any, str]:
        return {k: '{"shape": "later_shape"}' for k in keys if k[0] == later.name}

    monkeypatch.setattr(catalog_store, "read_mail", read_mail)
    _every_process_reads_mail(world)
    answer = _claim()
    assert answer.status == "claimed" and answer.source.name == "board"
    waiting = _claim()
    assert waiting.status == "none"
    assert [(a.name, a.status, a.reason) for a in waiting.attention] == [
        (later.name, "blocked", rules.MAIL_UNREADABLE)
    ]


def test_a_turn_names_its_mailboxes_and_its_last_commit_stores_their_evidence(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the claim answers `mail_sources` before every process reads mail
    sources, names no mailbox of a mail source, or when the last commit's evidence is not
    stored as the source's entries."""
    source = _MailSource(world, monkeypatch, A, B)
    _no_person_found(monkeypatch)
    answer = _claim()
    assert mail_guard.FEATURE not in answer.server_features
    assert answer.source.mailboxes is None and source.reads == []
    _done(answer.claim)
    _every_process_reads_mail(world)
    world.now += timedelta(days=1)
    answer = _claim()
    assert mail_guard.FEATURE in answer.server_features
    assert [(m.address, m.withheld) for m in answer.source.mailboxes] == [
        (A, "mailbox_pending"),
        (B, "mailbox_pending"),
    ]
    evidence = [{"address": A, "type": "shared", "credential_scope": "mailboxes"}]
    _done(answer.claim, mailbox_evidence=evidence)
    entries = world.detail()[mail_guard.STATE_KEY]
    assert (entries[A]["verdict"], entries[B]["rule"]) == ("ok", "mailbox_unmapped")


def test_a_last_commit_whose_card_a_later_build_wrote_is_refused_before_any_write(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn's last commit for a mail source whose card a later build wrote
    (a rollback while the turn ran) answers anything but 503 `rollout_incomplete`, or
    writes anything first: the sync state, a retirement of a copy it reports gone, or
    the turn's end, which gives up its lease. The refusal names `retryable`, since nothing
    was stored and the commit, which is not idempotent, otherwise answers `retryable: false`.
    Once the card reads again the same commit lands."""
    source = _MailSource(world, monkeypatch, A)
    _no_person_found(monkeypatch)
    _every_process_reads_mail(world)
    answer = _claim()
    assert [m.address for m in answer.source.mailboxes] == [A]
    uri = library.seed(source.src.source_id, "page-1")
    source.mail = json.dumps({"shape": "later_shape"})
    before = (world.state_writes, dict(world.states), dict(world.leases), list(world.queued))
    commit = {
        "mailbox_evidence": [{"address": A, "type": "shared", "credential_scope": "mailboxes"}],
        "observations": [{"document_id": "page-1", "kind": "gone"}],
    }
    with pytest.raises(LoomServerError) as refused:
        _done(answer.claim, **commit)
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["code"]) == (503, "OVERLOADED")
    assert refused.value.extra == {
        "retry_after_s": mail_guard.ROLLOUT_RETRY_S,
        "reason": "rollout_incomplete",
        "retryable": True,
    }
    assert (world.state_writes, world.states, world.leases, world.queued) == before
    assert uri in library.docs and library.deletes == []
    source.mail = MailConfig(rules.SHAPE, (A,)).as_json()
    assert _done(answer.claim, **commit).status == "ok"
    assert library.deletes == [[uri]]
    assert world.detail()[mail_guard.STATE_KEY][A]["verdict"] == "ok"


def test_a_revoked_last_commit_on_a_card_a_later_build_wrote_retires_its_copies(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a last commit that reports revoked access is refused for a card a later
    build wrote, which the worker does not retry and whose source no claim starts again,
    so its copies stay served, or when it stores the evidence it sent: the entries the
    last readable pass stored stay."""
    source = _MailSource(world, monkeypatch, A)
    src = source.src
    _no_person_found(monkeypatch)
    _every_process_reads_mail(world)
    _done(_claim().claim, mailbox_evidence=[{"address": A, "type": "shared"}])
    stored = world.detail()[mail_guard.STATE_KEY]
    world.now += timedelta(days=1)
    claim = _claim().claim
    library.seed(src.source_id, "page-1")
    source.mail = json.dumps({"shape": "later_shape"})
    answer = _done(
        claim,
        error="access_revoked",
        listing="partial",
        mailbox_evidence=[{"address": A, "type": "user"}],
    )
    assert answer.status == "ok" and answer.retired == 1
    assert library.copies(src.source_id) == []
    assert world.purges == [(src.source_id, "access_revoked")]
    assert world.detail()[mail_guard.STATE_KEY] == stored


def test_a_revoked_last_commit_stores_no_evidence_on_a_readable_card(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a last commit that reports revoked access stores the evidence it sent
    while the card reads: its credential just lost access, so the entries the last pass
    stored stay until a turn after the source is written again reports evidence."""
    src = _MailSource(world, monkeypatch, A).src
    _no_person_found(monkeypatch)
    _every_process_reads_mail(world)
    shared = {"address": A, "type": "shared", "credential_scope": "mailboxes"}
    _done(_claim().claim, mailbox_evidence=[shared])
    stored = world.detail()[mail_guard.STATE_KEY]
    assert stored[A]["verdict"] == "ok"
    world.now += timedelta(days=1)
    answer = _done(
        _claim().claim,
        error="access_revoked",
        listing="partial",
        mailbox_evidence=[{"address": A, "type": "user"}],
    )
    assert answer.status == "ok"
    assert world.purges == [(src.source_id, "access_revoked")]
    assert world.detail()[mail_guard.STATE_KEY] == stored


class _Viewer:
    def __init__(self, admin: bool) -> None:
        self.is_admin = admin

    async def admin(self, src: KnowledgeSource) -> bool:
        return self.is_admin


@pytest.mark.parametrize("admin", [True, False])
async def test_list_and_inspect_show_the_mailboxes_to_an_admin_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    """Fails when a reader who is no namespace admin is shown a mail source's mailboxes,
    or when an admin is shown verdicts other than the last check's."""
    src = _MailSource(world, monkeypatch, A, B).src
    checked = {A: {**_entry(MailboxEvidence(type="user")), "rule": "user_mailbox"}}
    states = {src.name: {"detail": json.dumps({mail_guard.STATE_KEY: checked})}}
    entry = SimpleNamespace(mailboxes=None)
    await source_ops._fill_mailboxes(
        [src],
        [entry],
        states,
        _Viewer(admin),
        op="knowledge.source.list",  # type: ignore[list-item, arg-type]
    )
    if not admin:
        assert entry.mailboxes is None
        return
    assert [(m.address, m.verdict, m.rule) for m in entry.mailboxes or []] == [
        (A, "refused", "user_mailbox"),
        (B, "pending", "mailbox_pending"),
    ]
