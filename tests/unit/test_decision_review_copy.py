"""The sentences of review refusals (`server.memory.domain.review_copy`): looked up by action
and reason, written for where the decision came from, naming only the caller's own
emails, and never an email in decision.review's error message."""

from __future__ import annotations

import pytest

from server.memory.domain.lineage import DISCUSSION_ORIGINS
from server.memory.domain.review_copy import (
    ERROR_COPY,
    PARTICIPANT_COPY,
    REFUSAL_COPY,
    refusal_text,
)
from server.memory.domain.review_state import (
    ADMIN_REQUIRED,
    NO_PARTICIPANT_EMAILS,
    NOT_PARTICIPANT,
    PERSON_REQUIRED,
    WRITER_REQUIRED,
)

ASK = "Ask someone with write access to this namespace to confirm it."
EDIT_NEEDS_WRITE = "Editing or marking a decision wrong needs write access to this namespace."
SENTENCES = {
    "meeting": {
        ("confirm", NOT_PARTICIPANT): (
            f"You aren't on this meeting's attendee list as ana@acme.com (+1 more). {ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            "This meeting has no attendee emails, so only people with write access to this "
            "namespace can confirm it."
        ),
    },
    "chat": {
        ("confirm", NOT_PARTICIPANT): (
            "You aren't among the people of this Slack conversation as ana@acme.com (+1 more). "
            f"{ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            "Loom has no emails for the people of this Slack conversation, so only people "
            "with write access to this namespace can confirm it."
        ),
    },
    "email": {
        ("confirm", NOT_PARTICIPANT): (
            f"You aren't among the people of this email thread as ana@acme.com (+1 more). {ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            "Loom has no emails for the people of this email thread, so only people with "
            "write access to this namespace can confirm it."
        ),
    },
    "issue": {
        ("confirm", NOT_PARTICIPANT): (
            f"You aren't among the people of this issue thread as ana@acme.com (+1 more). {ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            "Loom has no emails for the people of this issue thread, so only people with "
            "write access to this namespace can confirm it."
        ),
    },
}
# The words that name where a discussion took place: a sentence for one origin names no
# other origin's.
PLACE_WORDS = {
    "meeting": ("meeting", "attended", "transcript"),
    "chat": ("Slack",),
    "email": ("email thread",),
    "issue": ("issue thread",),
}
EVERY_ORIGIN = {
    ("confirm", WRITER_REQUIRED): "Confirming needs write access to this namespace.",
    ("confirm", PERSON_REQUIRED): "Confirming needs a signed-in person or a service account.",
    ("withdraw", PERSON_REQUIRED): (
        "Only a person withdraws a confirmation or a mark; a service account's confirm is "
        "recorded as checked by a process."
    ),
    ("correct", WRITER_REQUIRED): EDIT_NEEDS_WRITE,
    ("reject", WRITER_REQUIRED): EDIT_NEEDS_WRITE,
    ("correct", PERSON_REQUIRED): (
        "Only a person edits a decision; a service account's confirm is recorded as checked "
        "by a process."
    ),
    ("reject", PERSON_REQUIRED): "Only a person marks a decision wrong.",
    ("reject", ADMIN_REQUIRED): (
        "Another person confirmed, edited or pinned this decision, so marking it wrong needs "
        "a namespace admin."
    ),
}
EMAILS = ["ana", "ana@acme.com", "ana.ruiz@acme.com"]


@pytest.mark.parametrize("origin", DISCUSSION_ORIGINS)
def test_each_sentence_is_written_for_the_decisions_origin(origin: str) -> None:
    expected = {**SENTENCES[origin], **EVERY_ORIGIN}
    assert set(expected) == set(REFUSAL_COPY)
    for (action, reason), sentence in expected.items():
        assert refusal_text(action, reason, origin=origin, emails=EMAILS) == sentence
        for other, words in PLACE_WORDS.items():
            if other != origin:
                assert not any(word in sentence for word in words), (other, sentence)


def test_only_the_person_required_sentences_name_a_service_account() -> None:
    for (action, reason), sentence in REFUSAL_COPY.items():
        if "service account" in sentence:
            assert reason == PERSON_REQUIRED, (action, reason)


@pytest.mark.parametrize(
    ("origin", "took_part"),
    [
        ("meeting", "attended this meeting"),
        ("chat", "took part in this Slack conversation"),
        ("issue", "took part in this issue thread"),
    ],
)
def test_a_participant_refused_an_edit_is_told_to_send_the_link(
    origin: str, took_part: str
) -> None:
    assert set(PARTICIPANT_COPY) <= set(REFUSAL_COPY)
    for action in ("correct", "reject"):
        said = refusal_text(action, WRITER_REQUIRED, origin=origin, participant=True)
        assert said == (
            f"You {took_part}, but fixing this decision needs write access to this namespace. "
            "Send its link to someone who can edit there."
        )
        # A participant flag outside a discussion changes nothing.
        assert refusal_text(action, WRITER_REQUIRED, origin="recorded", participant=True) == (
            EDIT_NEEDS_WRITE
        )


def test_a_document_or_recorded_decisions_refusal_needs_no_origin_words() -> None:
    for origin in ("document", "recorded"):
        assert (
            refusal_text("confirm", WRITER_REQUIRED, origin=origin)
            == (EVERY_ORIGIN[("confirm", WRITER_REQUIRED)])
        )


def test_the_not_participant_sentence_names_only_the_callers_own_emails() -> None:
    one = refusal_text("confirm", NOT_PARTICIPANT, origin="meeting", emails=["ana@acme.com"])
    assert one == f"You aren't on this meeting's attendee list as ana@acme.com. {ASK}"
    # A handle with no "@" is no email to look for.
    assert refusal_text("confirm", NOT_PARTICIPANT, origin="meeting", emails=["ana"]) == (
        "You have no verified email in Loom, so Loom can't find you on this meeting's "
        f"attendee list. {ASK}"
    )
    # The op's error message, which the request's event row stores, names none.
    op = refusal_text("confirm", NOT_PARTICIPANT, origin="chat")
    assert op == (
        "You aren't among the people of this Slack conversation under any of your verified "
        f"emails. {ASK}"
    )
    assert "@" not in op


def test_a_pair_without_a_sentence_fails_loudly() -> None:
    with pytest.raises(KeyError):
        refusal_text("confirm", ADMIN_REQUIRED, origin="meeting")
    with pytest.raises(KeyError):
        refusal_text("confirm", NOT_PARTICIPANT, origin="document")


def test_no_error_message_names_an_email() -> None:
    for message in ERROR_COPY.values():
        assert "@" not in message
