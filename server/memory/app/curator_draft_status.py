"""The `drafts` section of `curator.status`: the curator's drafted answers that wait
for review, each beside the question it answers and the passage it quotes.

A draft's text is a model's sentence until a person accepts its hash. The section
gives the reviewer what to check it against: the question, while `knowledge.gaps.list`
still shows it, or the id of the missing-knowledge report the draft answers, whose
words the section does not read; the document revision the draft cites; and the quote
check's verdict on the draft's stored tokens, made on this call under the caller's
token (`citation_passage.passages`), with the text around the quotes when every one of
them stands. Nothing of the evidence is stored: it reflects the document as it is now
and what the caller may read, so a document the caller cannot read gives a verdict and
no text. One check is made per draft, each inside the quote check's own limits, one
after the other (docs/architecture/curator.md).

The section also counts the drafts decided in the last 30 days: accepted, rejected
and rewritten by their reviewer. One statement counts them, and no id, key, text or
reason of a decided draft is read into the server.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from server.core.datetimes import to_naive_utc
from server.knowledge.app import citation_passage, gap_drafts
from server.knowledge.domain import citation_pointer
from server.knowledge.domain.citations import joined_passages
from server.memory.api.models_curator import CuratorDraft, CuratorDraftEvidence, CuratorDrafts
from server.memory.app import curator_draft_review
from server.memory.domain import curator as codes
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.store import learnings
from server.observability import degradations

# What a stored pointer holds of the reference the quote check takes; the rest of it
# (the pass, an earlier draft) is not the check's.
_REFERENCE = ("kind", "key", "version", "sha256", "recheck")
# A draft with no token to check: nothing it rests on can be shown.
_NOTHING_TO_CHECK = CuratorDraftEvidence(verdict="unchecked", reason="missing")


async def drafts(org: str, namespace: str, candidate_ids: Sequence[str]) -> CuratorDrafts:
    """The section: the namespace's open drafts counted against the cap, and each of
    them, or each of `candidate_ids` among them, with the drafts decided in the last
    30 days in counts. A read that fails is said, in the section and in `degraded`,
    and lists nothing: an empty list would read as no draft waiting. The decided
    drafts are counted first, in every curator mode, and are served whether or not
    the open drafts could be read."""
    try:
        decided = await learnings.curator_draft_decisions(org, namespace)
    except Exception as e:  # noqa: BLE001 — an unread section is said, and the others are served
        degradations.partial("curator.status", "drafts_unread", e)
        return CuratorDrafts(unavailable=codes.UNREADABLE)
    try:
        listed = await _drafts(org, namespace, candidate_ids)
    except Exception as e:  # noqa: BLE001 — an unread list is said, and the counts are served
        degradations.partial("curator.status", "drafts_unread", e)
        listed = CuratorDrafts(unavailable=codes.UNREADABLE)
    return listed.model_copy(update=decided)


def _named(candidate_ids: Sequence[str]) -> list[str] | None:
    """The candidate ids a call names, as the queue stores them; None for a call that
    names none. An id that is no UUID names no candidate."""
    if not candidate_ids:
        return None
    named = []
    for candidate_id in candidate_ids:
        try:
            named.append(str(uuid.UUID(candidate_id)))
        except ValueError:
            continue
    return named


async def _drafts(org: str, namespace: str, candidate_ids: Sequence[str]) -> CuratorDrafts:
    cap = codes.DRAFT_OPEN_MAX
    named = _named(candidate_ids)
    rows = await learnings.pending_curator_drafts(org, namespace, limit=cap, candidate_ids=named)
    # The listing of every open draft is also their count; a narrowed one is not.
    waiting = (
        len(rows)
        if named is None
        else await learnings.open_drafts(org, namespace, CURATOR_DRAFT_KIND, limit=cap)
    )
    # A report's draft names no gap: its question is the report, which is not read here.
    asked = [str(row["source_resource_id"]) for row in rows]
    questions = await gap_drafts.kept_questions(
        org, namespace, [source for source in asked if not codes.report_of(source)]
    )
    # One check at a time: a call holds one connection for the section, whatever the
    # number of drafts.
    items = [await _draft(org, namespace, row, questions) for row in rows]
    return CuratorDrafts(open=waiting, cap=cap, items=items)


async def _draft(
    org: str, namespace: str, row: dict[str, Any], questions: Mapping[str, str]
) -> CuratorDraft:
    """One draft as the section lists it. The question is served only while it is
    kept, and a report's draft names its report in its place; the document's writer
    only when the check compared the text of the revision the draft cites. The
    pointer's hash names the text, so the check also compares a later revision that
    holds the same text: that revision's writer is not the cited one's, and is not
    served."""
    pointer = curator_draft_review.pointer(row) or {}
    checks = await _checked(org, namespace, pointer)
    question = questions.get(str(row["source_resource_id"]))
    report_id = codes.report_of(str(row["source_resource_id"]))
    version = pointer.get("version")
    compared = next(
        (
            c.answer
            for c in checks
            if c.answer.verdict != "unchecked" and c.answer._doc_revision == version
        ),
        None,
    )
    written_at = compared._doc_ingested_at if compared is not None else None
    return CuratorDraft(
        candidate_id=str(row["candidate_id"]),
        memory_key=str(row["memory_key"]),
        content_sha256=curator_draft_review.content_sha256(row),
        question=question,
        question_state=(
            codes.DRAFT_QUESTION_EXPIRED
            if question is None and not report_id
            else codes.DRAFT_QUESTION_CURRENT
        ),
        report_id=report_id,
        source_uri=str(pointer.get("key") or ""),
        revision=version if type(version) is int else 0,
        source_actor=compared._doc_actor if compared is not None else "",
        source_class=compared._doc_source_class if compared is not None else "",
        source_ingested_at=(
            None
            if written_at is None
            else to_naive_utc(written_at).isoformat(timespec="milliseconds") + "Z"
        ),
        run_id=str(pointer.get("run_id") or ""),
        evidence=evidence(pointer, checks),
    )


async def _checked(
    org: str, namespace: str, pointer: Mapping[str, Any]
) -> list[citation_passage.Passage]:
    """The quote check's answer for each token the pointer stores, under the caller's
    token; none, and no check, for a pointer that is no reference the check takes or
    that stores no token."""
    stored = {part: pointer[part] for part in _REFERENCE if part in pointer}
    references = citation_pointer.listed([stored], namespace)
    if not any(reference["recheck"] for reference in references):
        return []
    return await citation_passage.passages(org, namespace, references)


def evidence(
    pointer: Mapping[str, Any], checks: Sequence[citation_passage.Passage]
) -> CuratorDraftEvidence:
    """What a reviewer is told of a draft's quotes from `checks`, the quote check's
    answer for each token of `pointer`: the verdict and reason of the worst of them,
    and the passage around the quotes only when every one reads `found`. A draft with
    no token reads `unchecked`, as one whose document is gone."""
    if not checks:
        return _NOTHING_TO_CHECK
    worst = citation_pointer.worst([check.answer for check in checks])
    if worst.verdict != "found":
        return CuratorDraftEvidence(verdict=worst.verdict, reason=worst.reason)
    passage, spans = joined_passages(
        (token, check.passage, check.quote_spans)
        for token, check in zip(pointer["recheck"], checks, strict=True)
    )
    return CuratorDraftEvidence(verdict="found", passage=passage, quote_spans=spans)
