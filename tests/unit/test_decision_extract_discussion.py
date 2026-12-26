"""Mining a conversation: the profile an item type is read under, the namespace's
categories in the prompt and the reply, and the people a decision is recorded with, each
only where a located quote states it."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Any, Literal

import pytest
from pydantic import BaseModel

from server.identity.app import decision_categories as categories_app
from server.knowledge.domain.discussion import ITEM_TYPES, AuthorKind, Participant, Turn, TurnMap
from server.knowledge.domain.source_fields import ITEM_TYPE_KEY
from server.knowledge.domain.transcripts import speaker_ref
from server.memory.app import decision_extract as de
from server.memory.domain import decision_extract as dx
from server.memory.domain.decision_categories import (
    DEFAULT_CATEGORIES,
    OTHER,
    categories_of,
    category_in,
    is_category,
)
from server.memory.domain.decision_people import People, PersonRef, to_record


@pytest.mark.parametrize(
    ("item_type", "profile"),
    [
        ("meeting_transcript", "discussion"),
        ("slack_thread", "discussion"),
        ("slack_channel_day", "discussion"),
        ("issue_thread", "discussion"),
        ("email_thread", "discussion"),
        # Only the pull request run builds a description's source.
        ("pr_description", "design_doc"),
        ("other_document", "design_doc"),
        ("a_kind_not_known", "design_doc"),
    ],
)
def test_the_profile_of_each_item_type(item_type: str, profile: str) -> None:
    assert dx.profile_for(item_type) == profile


def test_every_discussion_item_type_is_decided_on() -> None:
    """Fails when a discussion item type is added without deciding whether its documents
    are mined as conversations: list it in `DISCUSSION_ITEM_TYPES`, or here as one that
    is not."""
    assert dx.DISCUSSION_ITEM_TYPES == set(ITEM_TYPES) - {"other_document"}


@pytest.mark.parametrize(
    ("meta", "item_type"),
    [
        ({ITEM_TYPE_KEY: "issue_thread"}, "issue_thread"),
        ({ITEM_TYPE_KEY: "email_thread"}, "email_thread"),
        ({"ingested_format": "transcript"}, "meeting_transcript"),
        ({ITEM_TYPE_KEY: "not_a_discussion"}, "other_document"),
        ({}, "other_document"),
        # Free-form metadata: a list or a map is no item type.
        ({ITEM_TYPE_KEY: ["issue_thread"]}, "other_document"),
        ({ITEM_TYPE_KEY: {"type": "email_thread"}}, "other_document"),
    ],
)
def test_a_stated_discussion_item_type_is_read_as_stated(
    meta: dict[str, Any], item_type: str
) -> None:
    assert de._item_type(meta) == item_type


def test_the_prompt_lists_the_namespace_categories() -> None:
    listed = ("billing", "data platform", "hiring")
    prompt = dx.system_prompt(3, profile="discussion", categories=listed)
    assert json.dumps(list(listed)) in prompt
    assert "{categories}" not in prompt and "{max_per_section}" not in prompt
    assert dx.system_prompt(3, profile="design_doc", categories=listed) == dx.SYSTEM.replace(
        "{max_per_section}", "3"
    )


def test_a_conversation_s_read_asks_for_the_names_its_quotes_write() -> None:
    """Fails when a conversation's read prompt leaves out the entities key: its decisions
    would be written with no names, and the entity extractor would spend a call on each."""
    prompt = dx.system_prompt(3, profile="discussion", categories=("billing",))
    assert "mentions, entities, decision_maker" in prompt and dx._ENTITIES_KEY in prompt
    (cand,) = _parsed(_reply(entities=["Refunds", "Dana"]), ("billing",))
    assert cand.entities == ["Refunds", "Dana"]


def test_the_read_prompt_names_a_conversation_s_recorded_decisions() -> None:
    known = [("billing", "how refunds are approved")]
    prompt = dx.system_prompt(3, known, profile="discussion", categories=("billing",))
    assert "Decisions already recorded from this conversation" in prompt
    assert "this document" not in prompt
    document = dx.system_prompt(3, known)
    assert "Decisions already recorded from this document" in document


def _item(**over: Any) -> dict[str, Any]:
    item = {
        "category": "Billing",
        "scenario": "how refunds are approved",
        "outcome": "refunds over the limit need a second approver",
        "evidence": ["refunds over the limit need a second approver"],
        "reasons": [],
        "rejected": [],
        "is_constraint": True,
        "stage": "decided",
        "mentions": [],
        "decision_maker": {"name": "Dana", "evidence": "Dana decided on a second approver"},
        "owner": {"name": "Quinn", "evidence": "I will update the refund form"},
        "due": {"text": "by Friday", "evidence": "I will update the refund form by Friday"},
    }
    item.update(over)
    return item


def _reply(**over: Any) -> str:
    return json.dumps({"decisions": [_item(**over)]})


def _parsed(reply: str, categories: tuple[str, ...], **kw: Any) -> list[dx.Candidate]:
    """A conversation's reply as parsed with `categories`."""
    return dx.parse_candidates(reply, profile="discussion", categories=categories, **kw) or []


def test_a_listed_category_is_kept_and_an_unlisted_one_reads_other() -> None:
    (kept,) = _parsed(_reply(), ("billing", "hiring"))
    assert kept.category == "billing"
    (unlisted,) = _parsed(_reply(category="design:spilling"), ("billing",))
    assert unlisted.category == OTHER
    # Plain data: a conversation's reply with no listed category reads every one `other`.
    (none_listed,) = _parsed(_reply(), ())
    assert none_listed.category == OTHER


def test_only_a_restated_decision_keeps_its_recorded_category() -> None:
    """Fails when a new decision takes the category of one recorded earlier from the same
    conversation, or when one that restates it loses its key."""
    recorded = [("infra:caching", "how long cached pages live")]
    reply = json.dumps(
        {
            "decisions": [
                _item(category="Infra:Caching", scenario="How long cached pages live"),
                _item(category="infra:caching", scenario="who reviews refunds"),
            ]
        }
    )
    restated, new = _parsed(reply, ("billing",), recorded=recorded)
    # As it was recorded, so the key is the recorded decision's.
    assert restated.category == "infra:caching"
    assert new.category == OTHER


def test_a_conversation_reply_carries_its_people_and_a_document_reply_none() -> None:
    (cand,) = _parsed(_reply(), ("billing",))
    assert (cand.decision_maker, cand.maker_evidence) == (
        "Dana",
        "Dana decided on a second approver",
    )
    assert (cand.owner, cand.due_text) == ("Quinn", "by Friday")
    (plain,) = dx.parse_candidates(_reply(), categories=("billing",)) or []
    assert (plain.category, plain.decision_maker, plain.owner, plain.due_text) == (
        "Billing",
        "",
        "",
        "",
    )
    # A person with no quote is no person.
    (bare,) = _parsed(_reply(owner={"name": "Quinn"}), ("billing",))
    assert bare.owner == ""


def test_categories_default_and_match_letter_case_aside() -> None:
    assert categories_of(None) == categories_of([]) == DEFAULT_CATEGORIES
    assert categories_of(["billing", "billing", "Bad Case"]) == ("billing",)
    assert category_in("  Data   Platform ", ("data platform",)) == "data platform"
    assert category_in("data", ("data platform",)) == OTHER
    # A listed category is answered as it is listed.
    assert category_in("deploy", ("billing", "Deploy")) == "Deploy"
    assert is_category("data platform") and not is_category("x" * 41)
    assert not is_category(" ") and not is_category("Billing")


class _Sent(BaseModel):
    decision_categories: list[str] | None = None


def test_a_sent_list_is_stored_collapsed_each_once_and_null_keeps() -> None:
    sent = _Sent(decision_categories=["data  platform", "billing", "data platform"])
    assert categories_app.patch_of(sent) == {"decision_categories": ["data platform", "billing"]}
    assert categories_app.patch_of(_Sent(decision_categories=[])) == {"decision_categories": []}
    assert categories_app.patch_of(_Sent(decision_categories=None)) == {}
    assert categories_app.patch_of(_Sent()) == {}


@pytest.mark.asyncio
async def test_a_write_of_the_list_waits_for_the_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import machines

    asked: list[int] = []

    async def require_fleet(ch: Any, migration: int) -> None:
        asked.append(migration)

    monkeypatch.setattr(machines, "require_fleet", require_fleet)
    await categories_app.admit({}, None)
    assert asked == []
    await categories_app.admit({"decision_categories": []}, None)
    assert asked == [categories_app.DECISION_CATEGORIES_MIGRATION]


class _Reached(Exception):
    """The call passed the caller check and reached the list's fleet gate."""


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
async def test_only_an_admin_sets_the_list_on_namespace_register(
    monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    """Fails when the owner completing a namespace's registration, who holds no admin, may
    set its decision categories: the settings dialog locks the row for anyone but an
    admin."""
    from server.auth import machines
    from server.core.errors import AuthInsufficientError
    from server.identity.api.models import NamespaceRegisterInput
    from server.identity.app import namespace as register
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG

    owner = "owner@example.com"
    stored = {
        "owner_email": owner,
        "tags": [AUTO_REGISTER_TAG],
        "description": "plans",
        "visibility": "private",
        "active": True,
        "conversation_logging_enabled": False,
        "attribution_opt_out": "[]",
        "created_at": datetime(2026, 1, 1),
        "updated_at": datetime(2026, 1, 2),
    }

    class _CH:
        async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
            return dict(stored) if "FROM loom.namespaces" in sql else None

        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
            return []

    async def is_admin(*_a: Any, **_k: Any) -> bool:
        return admin

    async def require_fleet(ch: Any, migration: int) -> None:
        raise _Reached

    monkeypatch.setattr(register, "get_client", lambda: _CH())
    monkeypatch.setattr(register, "resolve_subject", lambda *_a, **_k: owner)
    monkeypatch.setattr(register, "_is_admin", is_admin)
    monkeypatch.setattr(machines, "require_fleet", require_fleet)
    sent = NamespaceRegisterInput(
        org="acme",
        namespace="plans",
        owner_email=owner,
        tags=[AUTO_REGISTER_TAG],
        decision_categories=["billing"],
    )
    with pytest.raises(_Reached if admin else AuthInsufficientError):
        await register.handle_namespace_register(sent)


@pytest.mark.asyncio
async def test_mining_reads_the_stored_list_else_the_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.store import namespaces as namespaces_repo

    read: list[tuple[str, ...]] = []

    async def directory_columns(
        org: str, namespaces: list[str], columns: tuple[str, ...]
    ) -> dict[str, dict[str, Any]]:
        read.append(columns)
        stored = {"plans": {"namespace": "plans", "decision_categories": ["billing"]}}
        return {ns: stored[ns] for ns in namespaces if ns in stored}

    monkeypatch.setattr(namespaces_repo, "directory_columns", directory_columns)
    assert await categories_app.of("acme", "plans") == ("billing",)
    assert await categories_app.of("acme", "unregistered") == DEFAULT_CATEGORIES
    # The registry read names the list's column, not the whole row.
    assert read == [("namespace", "decision_categories")] * 2


# ------------------------------------------------------------------ people


@dataclass(frozen=True)
class _Line:
    speaker: str
    text: str
    said_at: datetime | None
    author_kind: AuthorKind | Literal[""] = ""


_LINES = (
    _Line(
        "Ben Okafor",
        "Dana decided on a second approver for large refunds.",
        datetime(2026, 11, 4, 9, 0, tzinfo=UTC),
    ),
    _Line(
        "Quinn Ito",
        "I will update the refund form by Friday.",
        datetime(2026, 11, 4, 9, 1, tzinfo=UTC),
    ),
    _Line(
        "Dana Smith",
        "Dana announced the new limit at the all-hands.",
        datetime(2026, 11, 4, 9, 2, tzinfo=UTC),
    ),
    _Line(
        "Ben Okafor",
        "Maybe Priya will look at the old refunds.",
        datetime(2026, 11, 4, 9, 3, tzinfo=UTC),
    ),
    _Line(
        "Quinn Ito",
        "If the load test passes, I'll ship the refund form Friday.",
        datetime(2026, 11, 4, 9, 4, tzinfo=UTC),
    ),
    _Line(
        "Ben Okafor",
        "Can we have the refund form by Friday?",
        datetime(2026, 11, 4, 9, 5, tzinfo=UTC),
    ),
    _Line(
        "Priya Rao",
        "I will not ship the refund form by Friday.",
        datetime(2026, 11, 4, 9, 6, tzinfo=UTC),
    ),
    _Line(
        "Ben Okafor",
        "If the load test passes, Dana decided to ship the refund form.",
        datetime(2026, 11, 4, 9, 7, tzinfo=UTC),
    ),
    _Line(
        "Ben Okafor",
        "So Priya will take the cutover?",
        datetime(2026, 11, 4, 9, 8, tzinfo=UTC),
    ),
)
_CONDITIONAL = "If the load test passes, I'll ship the refund form Friday"


def _located(
    head: str = "",
    lines: tuple[_Line, ...] = _LINES,
    *,
    label: str = ": ",
    people: tuple[Participant, ...] = (),
) -> de.Located:
    """A chat whose paragraphs are `lines`, each a turn of its speaker whose name opens it
    before `label`, after `head`, and placed on the one of `people` of that name."""
    text, turns = head, []
    for n, line in enumerate(lines, start=1):
        start = len(text)
        text += f"{line.speaker}{label}{line.text}\n\n"
        turns.append(
            Turn(
                turn_id=n,
                speaker=line.speaker,
                speaker_ref=speaker_ref(line.speaker, people),
                offset_start_ms=None,
                offset_end_ms=None,
                said_at=line.said_at,
                char_start=start,
                char_end=len(text) - 2,
                permalink="",
                asr_confidence=None,
                author_kind=line.author_kind,
            )
        )
    item_time = lines[0].said_at
    tm = TurnMap(
        "chat", "slack_thread", item_time, "turn", None, "", "", people, tuple(turns), (), False
    )
    return de.Located(doc_text=text, turn_map=tm, origin="chat", item_time=item_time)


def _cand(**people: str) -> dx.Candidate:
    return dx.Candidate(
        category="billing",
        scenario="how refunds are approved",
        outcome="a second approver for large refunds",
        evidence=["a second approver for large refunds"],
        stage="decided",
        **people,
    )


def test_quoted_people_are_stated() -> None:
    cand = _cand(
        decision_maker="Dana",
        maker_evidence="Dana decided on a second approver",
        owner="Quinn Ito",
        owner_evidence="I will update the refund form by Friday",
        due_text="by Friday",
        due_evidence="I will update the refund form by Friday",
    )
    people = de._stated_people(cand, _located())
    assert people == People(
        decision_maker=PersonRef("Dana"),
        decision_maker_basis="stated",
        owner=PersonRef("Quinn Ito"),
        owner_basis="stated",
        # Said on a Wednesday: the Friday after it.
        due=date(2026, 11, 6),
        due_basis="stated",
        due_text="by Friday",
    )


@pytest.mark.parametrize(
    "people",
    [
        # A quote the text does not hold.
        {"decision_maker": "Dana", "maker_evidence": "Dana decided to drop refunds entirely"},
        # Announced is not decided.
        {"decision_maker": "Dana", "maker_evidence": "Dana announced the new limit"},
        # The quote names someone other than the proposed person.
        {"decision_maker": "Priya", "maker_evidence": "Dana decided on a second approver"},
        # A hedge is no commitment.
        {"owner": "Priya", "owner_evidence": "Maybe Priya will look at the old refunds"},
        # A due date in no located quote.
        {"due_text": "by Friday", "due_evidence": "we ship it by Friday"},
        # A conditional commitment commits no one, and so sets no due date.
        {
            "owner": "Quinn Ito",
            "owner_evidence": _CONDITIONAL,
            "due_text": "Friday",
            "due_evidence": _CONDITIONAL,
        },
        # A condition or a question the quote leaves out of its sentence still counts.
        {
            "owner": "Quinn Ito",
            "owner_evidence": "I'll ship the refund form Friday",
            "due_text": "Friday",
            "due_evidence": "I'll ship the refund form Friday",
        },
        {"decision_maker": "Dana", "maker_evidence": "Dana decided to ship the refund form"},
        {"owner": "Priya", "owner_evidence": "So Priya will take the cutover"},
        # A due date is the date an owner committed to: none with no stated owner.
        {"due_text": "by Friday", "due_evidence": "I will update the refund form by Friday"},
    ],
)
def test_an_unlocated_or_unstated_person_is_dropped(people: dict[str, str]) -> None:
    assert de._stated_people(_cand(**people), _located()) == People()


_COMMITTED = "I will update the refund form"
_OWNED = People(owner=PersonRef("Quinn Ito"), owner_basis="stated")


@pytest.mark.parametrize(
    ("said", "due_evidence"),
    [
        (f"{_COMMITTED}. If the load test passes, I'll ship it Friday.", "I'll ship it Friday"),
        (f"{_COMMITTED}. I'll ship it by Friday?", "I'll ship it by Friday"),
        (f"{_COMMITTED}. I will not ship it by Friday.", "ship it by Friday"),
    ],
)
def test_a_due_date_said_in_no_plain_statement_is_dropped(said: str, due_evidence: str) -> None:
    """Fails when a conditional, questioned or negated commitment of the owner's turn sets
    a stated due date, its condition, question mark or negation left out of the quote."""
    loc = _located(lines=(_Line("Quinn Ito", said, _LINES[1].said_at),))
    cand = _cand(
        owner="Quinn Ito", owner_evidence=_COMMITTED, due_text="Friday", due_evidence=due_evidence
    )
    assert de._stated_people(cand, loc) == _OWNED


@pytest.mark.parametrize(
    ("said", "due_text"),
    [
        (f"{_COMMITTED} Friday after next.", "Friday"),
        (f"{_COMMITTED} by the end of next week.", "next week"),
        (f"{_COMMITTED} next Friday.", "Friday"),
        (f"{_COMMITTED}s on Fridays.", "Friday"),
    ],
)
def test_a_due_date_cut_from_a_longer_wording_is_dropped(said: str, due_text: str) -> None:
    """Fails when the model's cut of a longer date wording in the owner's turn is stored
    as a date of its own: "Friday" of "Friday after next" is no Friday this week."""
    loc = _located(lines=(_Line("Quinn Ito", said, _LINES[1].said_at),))
    quote = said.removesuffix(".")
    cand = _cand(owner="Quinn Ito", owner_evidence=quote, due_text=due_text, due_evidence=quote)
    assert de._stated_people(cand, loc) == _OWNED


def test_a_due_date_is_stored_as_the_turn_words_it() -> None:
    said = f"{_COMMITTED} by Friday so QA can test it."
    loc = _located(lines=(_Line("Quinn Ito", said, _LINES[1].said_at),))
    quote = said.removesuffix(".")
    cand = _cand(owner="Quinn Ito", owner_evidence=quote, due_text="Friday", due_evidence=quote)
    people = de._stated_people(cand, loc)
    assert (people.due, people.due_text) == (date(2026, 11, 6), "Friday")


def test_a_due_date_is_said_in_the_owner_s_turn() -> None:
    """Fails when a date another speaker asks for, one the owner states in another turn,
    or one the owner's turn ties to no commitment or to another person's, is stored as the
    date the owner committed to."""
    lines = (
        _Line("Quinn Ito", f"{_COMMITTED}.", _LINES[0].said_at),
        _Line("Ben Okafor", "We need the refund form by Friday.", _LINES[1].said_at),
        _Line("Quinn Ito", "The refund form ships by Friday.", _LINES[2].said_at),
    )
    loc = _located(lines=lines)
    for due_evidence in ("We need the refund form by Friday", "The refund form ships by Friday"):
        cand = _cand(
            owner="Quinn Ito",
            owner_evidence=_COMMITTED,
            due_text="by Friday",
            due_evidence=due_evidence,
        )
        assert de._stated_people(cand, loc) == _OWNED, due_evidence
    # Said by the owner, a date outside the sentence of their commitment, or tied to
    # another person's commitment in it, is not the date they committed to.
    both = "Sam will review it and I'll ship the refund form by Friday"
    for said, owner, owner_evidence, due_evidence in (
        (f"{_COMMITTED}. It ships by Friday.", "Quinn Ito", _COMMITTED, "It ships by Friday"),
        (f"{_COMMITTED}. Legal needs it by Friday.", "Quinn Ito", _COMMITTED, "needs it by Friday"),
        (f"{both}.", "Sam", both, both),
    ):
        loc = _located(lines=(_Line("Quinn Ito", said, _LINES[1].said_at),))
        cand = _cand(
            owner=owner,
            owner_evidence=owner_evidence,
            due_text="by Friday",
            due_evidence=due_evidence,
        )
        assert de._stated_people(cand, loc) == People(
            owner=PersonRef(owner), owner_basis="stated"
        ), said


def test_the_quote_s_own_verb_and_due_date_are_read_in_their_sentence() -> None:
    """Fails when the owner check takes another clause's commitment for the quote's, so
    the speaker's own commitment is dropped."""
    said = "Sam will review it and I'll ship the refund form by Friday."
    loc = _located(lines=(_Line("Quinn Ito", said, _LINES[1].said_at),))
    quote = "I'll ship the refund form by Friday"
    cand = _cand(owner="Quinn Ito", owner_evidence=quote, due_text="by Friday", due_evidence=quote)
    people = de._stated_people(cand, loc)
    assert (people.owner, people.due) == (PersonRef("Quinn Ito"), date(2026, 11, 6))


def test_a_quote_s_later_verb_names_the_proposed_person() -> None:
    """Fails when a quote holding two commitments or two attributions is read only at its
    first, so the person the model proposed, whom a later verb names, is dropped."""
    said = "Sam will review it and I'll ship the refund form by Friday."
    loc = _located(lines=(_Line("Quinn Ito", said, _LINES[1].said_at),))
    quote = said.removesuffix(".")
    cand = _cand(owner="Quinn Ito", owner_evidence=quote, due_text="by Friday", due_evidence=quote)
    people = de._stated_people(cand, loc)
    assert (people.owner, people.due) == (PersonRef("Quinn Ito"), date(2026, 11, 6))
    said = "Dana approved the rollout after Sam decided the budget."
    loc = _located(lines=(_Line("Ben Okafor", said, _LINES[0].said_at),))
    for proposed in ("Dana", "Sam"):
        cand = _cand(decision_maker=proposed, maker_evidence=said.removesuffix("."))
        assert de._stated_people(cand, loc).decision_maker == PersonRef(proposed), proposed


def test_a_due_date_is_read_in_the_deployment_s_time_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    quote = "I will update the refund form tomorrow"
    # 23:30 on a Wednesday in UTC: already Thursday in Tokyo.
    said = _Line("Quinn Ito", f"{quote}.", datetime(2026, 11, 4, 23, 30, tzinfo=UTC))
    loc = _located(lines=(said,))
    cand = _cand(owner="Quinn", owner_evidence=quote, due_text="tomorrow", due_evidence=quote)
    assert de._stated_people(cand, loc).due == date(2026, 11, 5)
    monkeypatch.setattr(settings, "deployment_time_zone", "Asia/Tokyo")
    assert de._stated_people(cand, loc).due == date(2026, 11, 6)


def test_a_deployment_time_zone_that_names_none_fails_at_load() -> None:
    from pydantic import ValidationError

    from server.settings import Settings

    assert Settings(_env_file=None, deployment_time_zone="Asia/Tokyo")  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="deployment_time_zone"):
        Settings(_env_file=None, deployment_time_zone="Mars/Olympus")  # type: ignore[call-arg]


def test_a_quote_that_runs_into_the_next_turn_states_no_one() -> None:
    """Fails when a quote read across a speaker's label into the next turn is taken as the
    first speaker's, so its `I'll` names the one who asked."""
    lines = (
        _Line("Ben Okafor", "we still need an owner for the old refunds", _LINES[0].said_at),
        _Line("Priya Rao", "I'll take the old refunds.", _LINES[1].said_at),
    )
    # Each turn opens with its speaker's name on a line of its own.
    loc = _located(lines=lines, label="\n")
    across = "an owner for the old refunds I'll take the old refunds"
    assert dx.quote_range(across, loc.doc_text) is not None
    assert de._stated_people(_cand(owner="Ben Okafor", owner_evidence=across), loc) == People()
    within = "I'll take the old refunds"
    owner = de._stated_people(_cand(owner="Priya Rao", owner_evidence=within), loc).owner
    assert owner == PersonRef("Priya Rao")


def test_a_capitalised_opener_is_no_part_of_the_name() -> None:
    """Fails when a capitalised word before the proposed name in the quote is stored with
    it or keeps the quote from matching a fuller proposal, or when the quote's fuller
    name, or the speaker's label, is cut to the proposal."""
    lines = (
        ("Ben Okafor", "Ultimately Dana decided on a second approver", "Dana", "Dana"),
        ("Ben Okafor", "Ultimately Dana decided on a second approver", "Dana Smith", "Dana"),
        ("Ben Okafor", "Dana Smith decided on a second approver", "Dana", "Dana Smith"),
        ("Quinn Ito", "I decided on a second approver", "Quinn", "Quinn Ito"),
    )
    for speaker, text, proposed, stored in lines:
        said = _Line(speaker, f"{text}.", _LINES[0].said_at)
        loc = _located(lines=(said,))
        cand = _cand(decision_maker=proposed, maker_evidence=text)
        assert de._stated_people(cand, loc).decision_maker == PersonRef(stored), text


def test_no_turn_map_states_no_one() -> None:
    cand = _cand(decision_maker="Dana", maker_evidence="Dana decided on a second approver")
    loc = _located()
    assert de._stated_people(cand, de.Located(loc.doc_text, None, "", None)) == People()


def test_a_quoted_person_is_keyed_as_the_participant_the_quote_names() -> None:
    """Fails when a mined person is stored without the person keys of the conversation's
    participant the quote names (the speaker for `I`, else the one participant of that
    name or whose name holds it), or with keys a name gives no single person."""
    ben = Participant("Ben Okafor", "", "U1", person_keys=("k-ben",))
    quinn = Participant("Quinn Ito", "", "U2", person_keys=("k-quinn",))
    dana = Participant("Dana Smith", "", "U3", person_keys=("k-dana",))
    loc = _located(people=(ben, quinn, dana))
    cand = _cand(
        decision_maker="Dana",
        maker_evidence="Dana decided on a second approver",
        owner="Quinn Ito",
        owner_evidence="I will update the refund form by Friday",
    )
    people = de._stated_people(cand, loc)
    assert people.decision_maker == PersonRef("Dana", ("k-dana",))
    assert people.owner == PersonRef("Quinn Ito", ("k-quinn",))
    maker = _cand(decision_maker="Dana", maker_evidence="Dana decided on a second approver")
    for named, keys in (
        # The one participant of that very name, over one whose name only holds it.
        ((ben, Participant("Dana", "", "U4", person_keys=("k-d",)), dana), ("k-d",)),
        # Two whose names hold it, one that names someone else, a bot of that name.
        ((ben, dana, Participant("Dana Lee", "", "U5", person_keys=("k-lee",))), ()),
        ((ben, Participant("Dan Smith", "", "U6", person_keys=("k-dan",))), ()),
        ((ben, Participant("Dana", "", "B1", non_human=True, person_keys=("k-bot",))), ()),
    ):
        got = de._stated_people(maker, _located(people=named)).decision_maker
        assert got == PersonRef("Dana", keys), named


@pytest.mark.parametrize(
    ("line", "people"),
    [
        (_Line("Deploy Bot", "I'll retry the refund job Friday.", _LINES[1].said_at, "bot"), ()),
        (_Line("Helper", "I'll retry the refund job Friday.", _LINES[1].said_at, "agent"), ()),
        (
            _Line("Deploy Bot", "I'll retry the refund job Friday.", _LINES[1].said_at),
            (Participant("Deploy Bot", "", "B1", non_human=True),),
        ),
    ],
)
def test_a_turn_no_person_wrote_states_no_one(line: _Line, people: tuple[Participant, ...]) -> None:
    """Fails when a bot's, an integration's or an agent's turn is stored as a person's
    commitment or attribution."""
    quote = line.text.removesuffix(".")
    loc = _located(lines=(line,), people=people)
    cand = _cand(owner=line.speaker, owner_evidence=quote, due_text="Friday", due_evidence=quote)
    assert de._stated_people(cand, loc) == People()
    said = replace(line, text="I decided on a second approver.")
    maker = _cand(decision_maker=line.speaker, maker_evidence="I decided on a second approver")
    assert de._stated_people(maker, _located(lines=(said,), people=people)) == People()


def test_a_turn_with_no_said_time_reads_a_relative_date_on_the_day_it_was_held() -> None:
    """Fails when a meeting page's turn, which keeps no time, has its relative due date
    read from the day the document was last edited, or a relative date with no day to
    read it on is stored."""
    quote = "I will update the refund form by Friday"
    loc = _located(lines=(_Line("Quinn Ito", f"{quote}.", None),))
    assert loc.turn_map is not None
    # Held on a Wednesday, edited the next Monday.
    held = replace(loc.turn_map, item_time=_LINES[0].said_at)
    edited = replace(loc, turn_map=held, item_time=datetime(2026, 11, 9, 12, 0, tzinfo=UTC))
    cand = _cand(owner="Quinn Ito", owner_evidence=quote, due_text="by Friday", due_evidence=quote)
    assert de._stated_people(cand, edited).due == date(2026, 11, 6)
    unheld = replace(edited, turn_map=replace(held, item_time=None))
    assert de._stated_people(cand, unheld) == _OWNED
    # An ISO date needs no day to be read on.
    iso = "I will update the refund form by 2026-11-20"
    loc = _located(lines=(_Line("Quinn Ito", f"{iso}.", None),))
    cand = _cand(owner="Quinn Ito", owner_evidence=iso, due_text="2026-11-20", due_evidence=iso)
    assert de._stated_people(cand, loc).due == date(2026, 11, 20)


def _source(assignee: str = "") -> Any:
    return type("S", (), {"assignee": PersonRef(assignee) if assignee else None})()


@pytest.mark.parametrize(
    ("item_type", "head", "assignee"),
    [
        ("issue_thread", "Issue: Refunds\nAssignee: Priya Rao\n\n", "Priya Rao"),
        ("issue_thread", "Issue: Refunds\nAssignee: Priya\nAssignee: Ben\n\n", ""),
        ("issue_thread", "Issue: Refunds\nAssignee: Priya, Ben\n\n", ""),
        ("issue_thread", "Issue: Refunds\nAssignee: Unassigned\n\n", ""),
        ("issue_thread", "Issue: Refunds\n\n", ""),
        ("slack_thread", "Issue: Refunds\nAssignee: Priya Rao\n\n", ""),
    ],
)
def test_an_issue_assignee_is_an_owner_lead(item_type: str, head: str, assignee: str) -> None:
    lead = de._assignee(item_type, _located(head))
    assert lead == (PersonRef(assignee) if assignee else None)
    people = de._people_of(_source(assignee), de._Kept(max_per_section=3), "k", {})
    assert people.owner == lead
    assert people.owner_basis == ("field" if assignee else None)


def test_an_assignee_who_wrote_in_the_thread_is_keyed_as_that_participant() -> None:
    """Fails when the assignee lead is stored without the keys of the thread's participant
    of that display name, or with the keys of a participant by another name, a bot of the
    same name, or one of two people who share it."""
    head = "Issue: Refunds\nAssignee: Priya Rao\n\n"
    priya = Participant("Priya Rao", "", "U1", person_keys=("k-priya",))
    lines = (_Line("Priya Rao", "I looked at the old refunds.", _LINES[0].said_at),)
    assert de._assignee("issue_thread", _located(head, lines, people=(priya,))) == PersonRef(
        "Priya Rao", ("k-priya",)
    )
    others = (
        (Participant("Priya", "", "U2", person_keys=("k-other",)),),
        (Participant("Priya Rao", "", "B1", non_human=True, person_keys=("k-bot",)),),
        (priya, Participant("priya rao", "", "U3", person_keys=("k-other",))),
    )
    for people in others:
        loc = _located(head, lines, people=people)
        assert de._assignee("issue_thread", loc) == PersonRef("Priya Rao"), people


def test_a_stated_owner_wins_over_the_assignee() -> None:
    stated = People(owner=PersonRef("Quinn Ito"), owner_basis="stated")
    state = de._Kept(max_per_section=3)
    state.people["k"] = stated
    assert de._people_of(_source("Priya Rao"), state, "k", {}) == stated
    # So does one a quote stated in an earlier run.
    earlier = to_record(stated)
    assert de._people_of(_source("Priya Rao"), de._Kept(max_per_section=3), "k", earlier) == stated


_STORED = People(
    decision_maker=PersonRef("Dana"),
    decision_maker_basis="stated",
    owner=PersonRef("Quinn Ito"),
    owner_basis="stated",
    due=date(2026, 11, 6),
    due_basis="stated",
    due_text="by Friday",
)


def test_stated_people_a_reply_leaves_out_are_kept() -> None:
    """Fails when a run whose reply names no one drops the people a quote stated for the
    row before, or gives a new owner the due date another owner committed to."""
    stored = to_record(_STORED)
    state = de._Kept(max_per_section=3)
    assert de._people_of(_source(), state, "k", stored) == _STORED
    state.people["k"] = People(owner=PersonRef("Priya Rao"), owner_basis="stated")
    new_owner = replace(_STORED, owner=PersonRef("Priya Rao"), due=None, due_basis=None)
    assert de._people_of(_source(), state, "k", stored) == replace(new_owner, due_text="")
    # The same owner again keeps the date it committed to, identified since or not.
    state.people["k"] = People(owner=PersonRef("Quinn Ito"), owner_basis="stated")
    assert de._people_of(_source(), state, "k", stored) == _STORED
    keyed = PersonRef("Quinn Ito", ("k-quinn",))
    state.people["k"] = People(owner=keyed, owner_basis="stated")
    assert de._people_of(_source(), state, "k", stored) == replace(_STORED, owner=keyed)
    # A lead is read from the issue as it is now: none is kept.
    lead = to_record(People(owner=PersonRef("Priya Rao"), owner_basis="field"))
    assert de._people_of(_source(), de._Kept(max_per_section=3), "k", lead) == People()


@pytest.mark.asyncio
async def test_changed_people_rewrite_a_row_only_once_every_server_keeps_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row whose people a run would change is left as it is once every live
    server keeps people, or is rewritten before then (each run would write it again and
    store none) or when its outcome is recorded (a re-record would lose it)."""
    from server.memory.app import decision_gates

    ready = False

    async def people_ready() -> bool:
        return ready

    monkeypatch.setattr(decision_gates, "people_ready", people_ready)
    owned = People(owner=PersonRef("Quinn Ito"), owner_basis="stated")
    assert not await de._people_changed(owned, {})
    ready = True
    assert await de._people_changed(owned, {})
    assert not await de._people_changed(owned, to_record(owned))
    assert not await de._people_changed(owned, {"realized_outcome": "shipped"})


def test_the_conversation_prompts_name_the_conversation() -> None:
    """Fails when the support check of a conversation with stored decisions still calls
    it a document anywhere."""
    prompt = dx.support_system(True, profile="discussion", deleted=True)
    assert prompt.startswith(dx.DISCUSSION_SUPPORT_SYSTEM)
    assert "the document" not in prompt.removesuffix(dx.DELETED_NOTE)
    assert "earlier reading of the conversation" in prompt


@pytest.mark.asyncio
async def test_the_fake_model_reads_a_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the fake model, which local runs and the integration tests mine with,
    answers a conversation's read or support prompt with no decision or verdict."""
    from server.llm import customer
    from server.llm.fake import FakeLLMClient

    async def named() -> None:
        return None

    monkeypatch.setattr(customer, "require", named)
    user = "[section: Refunds]\n\nBen: Refunds need a second approver.\nAna: Fraud doubled."
    read = await FakeLLMClient().complete(
        dx.system_prompt(3, profile="discussion", categories=("billing", "hiring")), user
    )
    (cand,) = _parsed(read.text, ("billing", "hiring"))
    assert (cand.category, cand.scenario) == ("billing", "Refunds")
    claims = '[{"id": "1.o", "claim": "The conversation says: refunds need two approvers"}]'
    support = await FakeLLMClient().complete(dx.support_system(False, profile="discussion"), claims)
    assert json.loads(support.text)["claims"][0]["supported"] is True
