"""The quote checks a mined decision's people pass before they are stored: who a
statement says decided, who it commits, the date it is due, and an issue's assignee."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from server.memory.domain.decision_attribution import (
    commitments,
    due_committer,
    due_wording,
    explicit_makers,
    issue_assignee,
    resolve_due,
)


@pytest.mark.parametrize(
    ("quote", "speaker", "maker"),
    [
        ("Dana decided we ship the cache behind a flag", "Ben", "Dana"),
        ("So Dana Smith made the call to drop the old exporter", "Ben", "Dana Smith"),
        ("Dana made the final call on the retry budget", "Ben", "Dana"),
        ("Priya signed off on moving the queue to the new cluster", "Ben", "Priya"),
        ("Priya has already approved the rollout plan", "Ben", "Priya"),
        ("we agreed with Dana's call on the schema", "Ben", "Dana"),
        ("we went with Dana Smith's final call", "Ben", "Dana Smith"),
        ("we'll go with Priya's call on the retries", "Ben", "Priya"),
        # A decision not to do something is still that person's decision.
        ("Dana decided not to ship the exporter this quarter", "Ben", "Dana"),
        # What was decided may itself be hedged or negated.
        ("Dana decided we should keep the old endpoint", "Ben", "Dana"),
        ("Dana decided we shouldn't ship the exporter", "Ben", "Dana"),
        ("Dana decided that we would migrate in May", "Ben", "Dana"),
        ("Dana approved it so we could ship", "Ben", "Dana"),
        # Two clauses joined, not two people.
        ("We reviewed it and Dana decided to ship", "Ben", "Dana"),
        # Initials are one word: their dots end no sentence.
        ("J.R. Smith decided to drop the old exporter", "Ben", "J.R. Smith"),
        ("Dana J. Smith decided to drop the old exporter", "Ben", "Dana J. Smith"),
        # A blank line, a list item's line or a lettered option's dot ends a sentence.
        ("Maybe we wait\n\nDana decided to ship", "Ben", "Dana"),
        ("Notes:\n- maybe later\n- Dana decided to ship", "Ben", "Dana"),
        ("Maybe we try plan B. Dana decided to ship", "Ben", "Dana"),
        # A no-one word in another clause says nothing of who took up the call.
        ("Nobody objected, so we went with Dana's call", "Ben", "Dana"),
        ("Since none of the options were clean, we went with Dana's call", "Ben", "Dana"),
    ],
)
def test_an_attribution_names_its_subject(quote: str, speaker: str, maker: str) -> None:
    assert explicit_makers(quote, speaker) == (maker,)


@pytest.mark.parametrize(
    "quote",
    [
        "I decided we keep the old endpoint for now",
        "I have decided to keep the old endpoint",
        "I've approved the migration plan",
    ],
)
def test_i_is_the_speaker(quote: str) -> None:
    assert explicit_makers(quote, "Ben Okafor") == ("Ben Okafor",)


@pytest.mark.parametrize(
    "quote",
    [
        # Announced, summarised or proposed: no one is said to have decided.
        "Dana announced that we ship on Monday",
        "Dana summarised the plan: ship on Monday",
        "Dana proposed shipping on Monday",
        # Hedged, conditional or questioned.
        "If Dana approved it we can ship",
        "If the load test passes, Dana decided to ship it.",
        "Maybe Dana decided already",
        "Dana probably made the call",
        "Did Dana sign off? Dana approved it?",
        "Dana decided we should keep it?",
        # "I'd" reads "I would" as often as "I had".
        "I'd have approved it",
        # Negated before the verb, or a call nobody agreed with.
        "I don't think Dana approved it",
        "we did not agree with Dana's call",
        "we disagreed with Dana's call",
        "it was not about Dana's call",
        "Nobody agreed with Dana's call, so we kept the old plan.",
        "No one went with Dana's call",
        "Neither of us agreed with Dana's call",
        "None of us went with Dana's final call",
        "No one on the team went with Dana's call",
        "Neither Sam nor I agreed with Dana's call",
        "None of us, in the end, went with Dana's call",
        # A group or a pronoun is no one person.
        "We decided to ship on Monday",
        "The team decided to ship on Monday",
        "They made the call yesterday",
        "Someone signed off on it",
        # People joined as a group are no one person.
        "Dana and Sam decided to ship on Monday",
        "Both Dana and Sam signed off",
        "Dana and I decided to ship on Monday",
        "Dana, Sam & Lee approved the plan",
        # A belief or a guess about who decided says no one did.
        "I think Dana approved it",
        "I guess Dana made the call",
        "I believe Priya signed off on it",
        "I suppose Dana decided already",
        "I thought Dana approved the rollout",
        "We assumed Dana decided",
        # An initial's dot ends no sentence, so the hedge before it still counts; nor does
        # one line break, which a wrapped line continues across.
        "I think J. Smith approved it",
        "If the load test passes on\nstaging, Dana decided to ship",
        # A list item is read with the sentence that introduces its list.
        "If staging is green on Thursday:\n- Dana decided to run the migration",
        "If staging is green on Thursday:\n- the runbook is ready\n- Dana decided to ship",
        "If staging is green on Thursday:\n\n- the runbook is ready\n\n- Dana approved it",
    ],
)
def test_no_attribution(quote: str) -> None:
    assert explicit_makers(quote, "Ben") == ()


@pytest.mark.parametrize(
    ("quote", "speaker", "owner"),
    [
        ("I will ship the migration by Friday", "Quinn", "Quinn"),
        ("I'll write the runbook", "Quinn", "Quinn"),
        ("I own the rollout from here", "Quinn", "Quinn"),
        ("Dana will update the dashboards", "Quinn", "Dana"),
        ("Dana Smith owns the cutover", "Quinn", "Dana Smith"),
        ("the cleanup is assigned to Priya", "Quinn", "Priya"),
        ("ok, assigned to me then", "Quinn", "Quinn"),
        # A hedge in another sentence of the quote leaves this one's commitment.
        ("Maybe it slips. I'll take the cutover.", "Quinn", "Quinn"),
        ("We reviewed it and Dana will update the dashboards", "Quinn", "Dana"),
        ("the cleanup is assigned to Priya and due Friday", "Quinn", "Priya"),
        ("the cleanup is assigned to Priya, due Friday", "Quinn", "Priya"),
        ("the cleanup is assigned to J. Smith", "Quinn", "J. Smith"),
        # A blank line, a list item's line or a lettered option's dot ends a sentence.
        ("I'll take the cutover by Friday\n\nany objections?", "Quinn", "Quinn"),
        ("Plan:\n- I'll take the cutover\n- maybe later", "Quinn", "Quinn"),
        ("Plan:\n1. maybe later\n2. I'll take the cutover", "Quinn", "Quinn"),
        ("Maybe we try plan B. Dana will own the rollout.", "Quinn", "Dana"),
        # A list's question is no part of its items' statements.
        ("Who takes the cutover?\n- I'll take it", "Quinn", "Quinn"),
        ("Here is the plan.\n- I'll take the cutover", "Quinn", "Quinn"),
        # A unit's lower-case "ms." ends its sentence, as an honorific's "Ms." does not.
        ("p99 could drop to 40 ms. I'll ship it Friday.", "Quinn", "Quinn"),
    ],
)
def test_a_commitment_names_its_owner(quote: str, speaker: str, owner: str) -> None:
    assert commitments(quote, speaker) == (owner,)


@pytest.mark.parametrize(
    "quote",
    [
        "Maybe Dana will look at it",
        "Someone should ship the migration",
        "Dana should update the dashboards",
        "I could try to write the runbook",
        "If I have time I will look",
        # A condition or a negation in another clause of the sentence.
        "If the load test passes, I'll ship it Friday.",
        "Unless Lee objects, Dana owns the rollout.",
        "I'll, if needed, take the cutover.",
        "Assuming the load test passes, I'll ship it Friday.",
        "Provided the soak is clean, Dana owns the rollout.",
        "I'll take the cutover as long as staging is green",
        "I'll take the cutover in case Sam is out",
        "Dana will, however, not take it.",
        "Will Dana take the cutover?",
        "I will not take the cutover",
        "Dana will never get to it",
        "the cleanup is not assigned to Priya",
        "Dana will no longer own the rollout",
        "I'd own it",
        "We will ship it in May",
        "They will sort it out",
        "it will be done by Friday",
        # People joined as a group commit no one person.
        "Dana and Sam will take the cutover",
        "Dana and I will take the cutover",
        "the cleanup is assigned to Priya and Lee",
        "the cleanup is assigned to me and Priya",
        "the cleanup is assigned to Dana, Sam and Lee",
        "the cleanup is assigned to me, Sam and Lee",
        "Dana and I'll take the cutover",
        # A belief or a guess about who will carry it out commits no one.
        "I think I'll take the cutover",
        "I guess Dana will own it",
        "I suppose Dana owns the rollout",
        "I believe I will ship it Friday",
        "I assume Dana will take it",
        "I expect Dana will take the cutover",
        # An abbreviation's dot ends no sentence, so the condition before it still counts.
        "If it holds, e.g. after the soak, Dana will ship it",
        "If the dashboards, alerts etc. are green, I'll take the cutover.",
        "If Dr. Lee agrees, I'll take the cutover",
        "If Ms. Lee agrees, I'll take the cutover",
        # One line break continues the sentence, as a wrapped line does.
        "If the load test passes on\nstaging, I'll take the cutover",
        # A list item is read with the sentence that introduces its list, each of its
        # sentences.
        "If staging is green on Thursday:\n- I'll run the migration Friday",
        "If staging is green on Thursday:\n- the runbook is ready\n- I'll run the migration",
        "If staging is green on Thursday:\n1. run the checks\n2. I'll run the migration",
        "If staging is green:\n- run the checks. I'll run the migration",
        "Unless legal objects, the plan:\n\n- I'll run the migration Friday",
        "If staging is green on Thursday, here is the plan.\n- I'll run the migration Friday",
    ],
)
def test_no_commitment(quote: str) -> None:
    assert commitments(quote, "Quinn") == ()


def _within(text: str, quote: str) -> tuple[int, int]:
    """The character range of `quote` in `text`."""
    start = text.index(quote)
    return start, start + len(quote)


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("If the load test passes, Dana decided to ship it.", "Dana decided to ship it"),
        ("So Dana made the call on the retries?", "Dana made the call on the retries"),
        ("I think we went with Dana's call on the schema.", "we went with Dana's call"),
    ],
)
def test_an_attribution_is_read_in_the_whole_sentence_of_its_quote(text: str, quote: str) -> None:
    """Fails when a condition, a question or a hedge the quote leaves out of its sentence
    goes unread."""
    assert explicit_makers(quote, "Ben") == ("Dana",)
    assert explicit_makers(text, "Ben", _within(text, quote)) == ()


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("If the load test passes, I'll ship the refund form Friday.", "I'll ship the refund form"),
        ("So Dana will take the cutover?", "So Dana will take the cutover"),
        ("Dana will take the cutover, I guess.", "Dana will take the cutover"),
        ("Dana will take the cutover, unless Lee objects.", "Dana will take the cutover"),
    ],
)
def test_a_commitment_is_read_in_the_whole_sentence_of_its_quote(text: str, quote: str) -> None:
    assert commitments(quote, "Quinn") != ()
    assert commitments(text, "Quinn", _within(text, quote)) == ()


def test_only_the_quote_s_own_verbs_count() -> None:
    """Fails when a check takes another clause's verb of the sentence for the quote's."""
    text = "Sam will review it and I'll ship the form Friday."
    assert commitments(text, "Quinn", _within(text, "I'll ship the form Friday")) == ("Quinn",)
    text = "Sam decided on the budget and Dana approved the rollout."
    assert explicit_makers(text, "Ben", _within(text, "Dana approved the rollout")) == ("Dana",)
    text = "Maybe it slips. I'll take the cutover."
    assert commitments(text, "Quinn", _within(text, "Maybe it slips")) == ()


def test_every_verb_of_the_quote_names_its_person() -> None:
    """Fails when a quote holding two attributions or two commitments answers only its
    first, so the person the model proposed for the second is lost."""
    text = "Sam will review it and I'll ship the form Friday."
    assert commitments(text, "Quinn") == ("Sam", "Quinn")
    text = "Dana approved the rollout after Sam decided the budget."
    assert explicit_makers(text, "Ben") == ("Dana", "Sam")
    assert explicit_makers("Dana decided it, and Dana approved it.", "Ben") == ("Dana",)


# Statements that commit no one: suggestions, questions, hopes, plans of a group, negations,
# conditions and past ownership.
_NO_COMMITMENT = Path(__file__).parents[1] / "fixtures" / "decision_commitments.json"


def test_fifty_statements_with_no_commitment_name_no_owner() -> None:
    statements = json.loads(_NO_COMMITMENT.read_text())["statements"]
    assert len(statements) == 50
    owned = [s["text"] for s in statements if commitments(s["text"], s["speaker"])]
    assert owned == []


# A Wednesday, 23:30 in UTC: already Thursday in Tokyo.
_LATE: datetime = datetime(2026, 11, 4, 23, 30, tzinfo=UTC)
_TOKYO = ZoneInfo("Asia/Tokyo")


@pytest.mark.parametrize(
    ("text", "tz", "due"),
    [
        ("by Friday", UTC, date(2026, 11, 6)),
        ("by Friday", _TOKYO, date(2026, 11, 6)),
        # The day it was said is never its own next such day.
        ("on Wednesday", UTC, date(2026, 11, 11)),
        ("on Thursday", UTC, date(2026, 11, 5)),
        ("on Thursday", _TOKYO, date(2026, 11, 12)),
        ("tomorrow", UTC, date(2026, 11, 5)),
        ("tomorrow", _TOKYO, date(2026, 11, 6)),
        ("today", _TOKYO, date(2026, 11, 5)),
        ("by end of week", UTC, date(2026, 11, 6)),
        ("by the end of the week", UTC, date(2026, 11, 6)),
        ("next week", UTC, date(2026, 11, 9)),
        ("by end of month", UTC, date(2026, 11, 30)),
        ("by 2026-12-01", _TOKYO, date(2026, 12, 1)),
        ("by this Friday.", UTC, date(2026, 11, 6)),
    ],
)
def test_a_due_date_is_read_on_the_day_it_was_said(text: str, tz: ZoneInfo, due: date) -> None:
    assert resolve_due(text, _LATE, tz) == due


def test_a_said_time_with_no_zone_is_utc() -> None:
    assert resolve_due("tomorrow", _LATE.replace(tzinfo=None), _TOKYO) == date(2026, 11, 6)


@pytest.mark.parametrize(
    "text",
    [
        "soon",
        "in May",
        "after the launch",
        "2026-02-30",
        # A listed phrase inside a longer one names another day, so none.
        "by the end of next week",
        "Friday after next",
        "Friday next week",
        "next Friday",
        "ship it by Friday",
    ],
)
def test_other_wording_names_no_date(text: str) -> None:
    assert resolve_due(text, _LATE, UTC) is None


@pytest.mark.parametrize(
    ("text", "cut", "wording"),
    [
        # A cut of a longer wording reads as that wording.
        ("I'll ship the form Friday after next.", "Friday", "Friday after next"),
        ("I'll ship it by the end of next week", "next week", "end of next week"),
        ("I'll ship it next Friday", "Friday", "next Friday"),
        ("I'll ship the forms on Fridays", "Friday", "Fridays"),
        ("I'll ship it Friday or Monday", "Friday", "Friday or Monday"),
        ("I'll ship it Friday of the following week", "Friday", "Friday of the following week"),
        ("I'll ship it Friday the 13th", "Friday", "Friday the 13th"),
        ("I'll ship it Friday March 13", "Friday", "Friday March 13"),
        # A comma or a bracket between two date words joins them.
        ("I'll ship it Friday, March 20", "Friday", "Friday, March 20"),
        ("I'll ship it Friday (March 20) at noon", "Friday", "Friday (March 20"),
        # The words beside the date that are no date's leave it as it is.
        ("I'll ship it by Friday so QA can test it", "Friday", "Friday"),
        ("I'll ship it by Friday, so QA can test it", "Friday", "Friday"),
        ("I'll ship it by Friday so QA can test it", "by Friday", "by Friday"),
        ("I'll merge it Friday on the main branch", "Friday", "Friday"),
        ("I'll ship it Friday at noon", "Friday", "Friday"),
        ("I'll ship it Friday and Sam will test it", "Friday", "Friday"),
        ("I'll ship it by the end of this month.", "end of this month", "end of this month"),
        # A word that places a day joins the wording ahead of the date only on the way to
        # another day, a mark only to a day, and "may" is the verb, never the month.
        ("I'll ship it by Friday, before the freeze", "Friday", "Friday"),
        ("I'll ship it by Friday, after QA signs off", "Friday", "Friday"),
        ("I'll ship it by Friday, 3 days before the freeze", "Friday", "Friday"),
        ("I'll ship it Friday and may need help", "Friday", "Friday"),
        ("I'll ship it early, by Friday", "Friday", "Friday"),
        ("I'll ship it Friday before last", "Friday", "Friday before last"),
        ("I'll ship it Friday, 20 March", "Friday", "Friday, 20 March"),
        ("I'll ship it early next week", "next week", "early next week"),
    ],
)
def test_a_due_date_is_its_whole_wording(text: str, cut: str, wording: str) -> None:
    """Fails when a model's cut of a longer date wording is read as a date of its own."""
    start, end = due_wording(text, _within(text, cut))
    assert text[start:end] == wording


def test_no_wording_leaves_the_range_as_it_is() -> None:
    assert due_wording("  ", (1, 2)) == (1, 2)


@pytest.mark.parametrize(
    ("text", "committer"),
    [
        ("I will ship the form by Friday", "Quinn"),
        ("Maybe it slips. I will ship the form by Friday.", "Quinn"),
        ("By Friday, I'll ship the form", "Quinn"),
        ("the cleanup is assigned to Priya, due Friday", "Priya"),
        # The commitment nearest before the date in its sentence, else the first after it.
        ("Sam will review it and I'll ship the form by Friday", "Quinn"),
        ("I'll ship the form by Friday and Sam will review it", "Quinn"),
        ("Sam will review it by Friday and I'll ship the form", "Sam"),
        # A commitment of no one person, or none in the date's sentence, ties it to no one.
        ("I'll draft it and Dana and Sam will review it by Friday", ""),
        ("I'll update the form. Legal needs it by Friday.", ""),
        ("I'll own it. Maybe Friday.", ""),
        ("Can we have the form by Friday?", ""),
        ("", ""),
        # A commitment hedged, conditional, negated or questioned ties it to no one.
        ("If the load test passes, I'll ship it Friday", ""),
        ("I will not ship the form by Friday", ""),
        ("I won't have it by Friday", ""),
        ("We should have it by Friday", ""),
        ("I will ship the form by Friday?", ""),
        ("If staging is green:\n- I'll ship the form Friday", ""),
        ("If staging is green, here is the plan.\n- I'll ship the form Friday", ""),
        ("Assuming the load test passes, I'll ship it Friday", ""),
    ],
)
def test_a_due_date_is_tied_to_the_commitment_of_its_sentence(text: str, committer: str) -> None:
    """Fails when a date is read as the commitment of a person whose verb the sentence
    does not tie it to, or of a statement that commits no one."""
    assert due_committer(text, max(text.find("Friday"), 0), "Quinn") == committer


def test_a_relative_date_needs_a_said_time() -> None:
    assert resolve_due("by Friday", None, UTC) is None
    assert resolve_due("by 2026-12-01", None, UTC) == date(2026, 12, 1)


@pytest.mark.parametrize(
    ("text", "assignee"),
    [
        ("Issue: Cache misses\nAssignee: Dana Smith\nState: open\n\nDana: on it", "Dana Smith"),
        ("Issue: Cache misses\nState: open\n\nAssignee: Dana Smith", None),
        ("Issue: Cache misses\nAssignee: Dana\nAssignee: Priya\n\nbody", None),
        ("Issue: Cache misses\nAssignee: Dana\nAssignee: Dana\n\nbody", "Dana"),
        ("Issue: Cache misses\nAssignee: \n\nbody", None),
        ("Issue: Cache misses\nAssignee: J. Smith\n\nbody", "J. Smith"),
        # A line that lists people, or holds a placeholder for no one, names no one person.
        ("Issue: Cache misses\nAssignee: Dana, Sam\n\nbody", None),
        ("Issue: Cache misses\nAssignee: Dana and Sam\n\nbody", None),
        ("Issue: Cache misses\nAssignee: Dana & Sam\n\nbody", None),
        ("Issue: Cache misses\nAssignee: Dana / Sam\n\nbody", None),
        ("Issue: Cache misses\nAssignee: Unassigned\n\nbody", None),
        ("Issue: Cache misses\nAssignee: none\n\nbody", None),
    ],
)
def test_an_issue_names_one_assignee_in_its_head(text: str, assignee: str | None) -> None:
    assert issue_assignee(text) == assignee
