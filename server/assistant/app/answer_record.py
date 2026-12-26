"""The record a finished assistant answer leaves, so its run can take a label: its text's
hash, the namespaces it read, the memories and documents it cited that its reads verified
and it delivered, its audience and its asker (docs/architecture/assistant.md, "Answer
feedback"). No text of the question or the answer is stored."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from server.assistant.app import evidence
from server.assistant.domain.feedback import FinishedAnswer, answer_digest
from server.assistant.store import feedback as feedback_store
from server.core import instances
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover
from server.settings import settings

if TYPE_CHECKING:
    from server.assistant.app.feedback import Labeler
    from server.assistant.app.runtime import Answer, Ticket


def finished_answer(ticket: Ticket, answer: Answer) -> FinishedAnswer:
    """What `answer`, run under `ticket`, leaves to record: its set's namespaces, home
    first, its audience, and the citations its final text's check verified that it still
    carries (`answer.citations`), read from the items that verified them
    (`evidence.cited_items`), so it is built after that check and the outbound screen: a
    withheld answer carries none, and a citation the screen left out or masked is not
    recorded."""
    text = "".join(answer.text)
    checked = answer.state.checked if answer.state else None
    delivered = {c.text for c in answer.citations}
    return FinishedAnswer(
        org=ticket.org,
        home=ticket.namespace,
        run_id=answer.run_id,
        answer_sha256=answer_digest(text),
        namespaces_read=ticket.members,
        citations=evidence.cited_items(checked, home=ticket.namespace, delivered=delivered)
        if checked
        else (),
        audience=ticket.answer_set.audience,
    )


async def _erasure_may_have_passed(answer: FinishedAnswer, asked_s: int) -> bool:
    """Whether an erasure that may reach a namespace the answer read, or a user's, had not
    finished when the answer was asked (`asked_s`, wall-clock seconds), or finished since
    (`ledger_reads.unfinished_since`): its step for the table may already have passed, so
    a row written now would keep the names and item keys it erased. Raises when the ledger
    cannot be read, and the caller writes nothing."""
    rows = await ledger_reads.unfinished_since(
        answer.org, asked_s, ledger_reads.LEDGER_CLOCK_MARGIN_S
    )
    return any(
        may_cover(str(row["scope_type"]), str(row["scope_value"]), namespace)
        for row in rows
        for namespace in answer.namespaces_read
    )


async def record_answer(
    answer: FinishedAnswer, *, asker: Labeler, answered_at: datetime, asked_s: int
) -> bool:
    """Write the answer row; False, writing nothing, while a live replica lacks the
    table's migration, read from the heartbeat rows in memory, or while an erasure may
    have passed the answer (`_erasure_may_have_passed`). Raises on a failed insert or an
    unread erasure ledger, and ValueError, with nothing written, on a citation outside the
    namespaces the answer read."""
    if not instances.every_live_replica_at(feedback_store.ANSWER_FEEDBACK_MIGRATION):
        return False
    row = feedback_store.answer_row(
        answer,
        user_id=asker.user_id,
        actor=asker.actor,
        answered_at=answered_at,
        retention_days=settings.answer_feedback_retention_days,
    )
    if await _erasure_may_have_passed(answer, asked_s):
        return False
    await feedback_store.insert_rows([row])
    return True
