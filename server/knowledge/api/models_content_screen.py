"""content.screen / content.screen_terms.set / content.screen_terms.list — wire models.

`content.screen` checks a host's text for a destination before the host posts it there:
the email, phone and card detectors and the org's terms each find spans to redact or to
block. An org admin keeps the terms and the detectors' actions with the two term ops. A
span names its place and kind, never the term that matched, and the ledger keeps nothing
of the text or of a term.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field

from server.knowledge.domain.screen import TERM_MAX_CHARS, Action, DetectorKind, SpanKind, Verdict
from server.operations.base import LEDGER_HIDDEN, LEDGER_WITHHELD
from server.operations.reply_shape import ReplyChars


class ContentScreenInput(ReplyChars):
    """Check text a host is about to post where more people than the caller read it: what to
    redact, or whether to post nothing.

    The email, phone and payment card detectors and the org's outbound screen terms each
    find spans. A span names its place and kind, never the term that matched, and the text
    is never stored or logged."""

    org: str
    # The namespace the caller reads (the viewer role), which the call is filed under.
    namespace: str
    # The text to screen, at most `outbound_screen_max_chars` (the wire bound is the
    # setting's highest value). The ledger row keeps only its length.
    text: Annotated[str, LEDGER_WITHHELD] = Field(max_length=2_000_000)
    destination: str = Field(
        default="",
        max_length=300,
        description=(
            "Who the text goes to, as an audience: `group:<id>`, `user:<handle>`, "
            "`everyone` or `public`; empty for the caller alone, which nothing is "
            "screened for."
        ),
    )


class ScreenSpan(BaseModel):
    start: int = Field(ge=0, description="Where the span starts in the text, in characters.")
    end: int = Field(ge=0, description="Where it ends, exclusive.")
    kind: SpanKind = Field(
        description="What found it: a detector, one of the org's terms, or the classifier."
    )


class ContentScreenOutput(BaseModel):
    verdict: Verdict = Field(
        description=(
            "block: post nothing; redact: post `redacted`; pass: the text may go as it is."
        )
    )
    screened: bool = Field(
        description="False when the destination is the caller alone: nothing was screened."
    )
    spans: list[ScreenSpan] = Field(
        default_factory=list, description="Each span found, in text order."
    )
    redacted: str = Field(
        default="",
        description="The text with each span masked; empty under block.",
    )
    revision: str = Field(default="", description="The term list the screen ran under.")
    enabled: bool = Field(
        description="Whether assistant answers for a wider audience are screened automatically."
    )


class ScreenTermIn(BaseModel):
    term: str = Field(min_length=1, max_length=TERM_MAX_CHARS)
    action: Action = "redact"


class ContentScreenTermsSetInput(BaseModel):
    """Change the org's outbound screen terms and each detector's action: add a term, give
    one another action, or remove one.

    A term matches whole words in any case. The change is refused whole when a term is
    invalid or it grows the list past `outbound_screen_terms_max`."""

    org: str
    # The terms to add, or to give another action. A term matches whole words, in any case.
    add: Annotated[list[ScreenTermIn], LEDGER_HIDDEN] = Field(
        default_factory=list, max_length=100_000, fail_fast=True
    )
    # The ids of the terms to remove (`term_id`, as content.screen_terms.list answers it).
    remove: Annotated[list[str], LEDGER_HIDDEN] = Field(
        default_factory=list, max_length=100_000, fail_fast=True
    )
    detectors: dict[DetectorKind, Action] = Field(
        default_factory=dict,
        fail_fast=True,
        description="Each detector's action to set; a detector left out keeps its action.",
    )


class ContentScreenTermsSetOutput(BaseModel):
    added: int = Field(ge=0, description="Terms added or given another action.")
    removed: int = Field(ge=0, description="Live terms removed.")
    count: int = Field(ge=0, description="The terms the list holds now.")
    revision: str = Field(description="The list's revision now.")


class ContentScreenTermsListInput(BaseModel):
    """List the org's outbound screen terms by id, a page at a time, with each detector's
    action, the count and the list's revision."""

    org: str
    # A term's id, an unkeyed hash of the term, so the ledger keeps nothing of it.
    after: Annotated[str, LEDGER_HIDDEN] = Field(
        default="", max_length=24, description="The `next_after` of the previous page."
    )
    limit: int = Field(default=1000, ge=1, le=100_000, description="The most terms one page holds.")
    contains: Annotated[str, LEDGER_HIDDEN] = Field(
        default="",
        max_length=TERM_MAX_CHARS,
        description="Only terms holding this text, compared without case; empty lists every term.",
    )


class ScreenTermOut(BaseModel):
    term_id: str
    term: str
    action: Action
    author: str
    created_at: datetime


class ContentScreenTermsListOutput(BaseModel):
    terms: list[ScreenTermOut] = Field(default_factory=list)
    detectors: dict[str, Action] = Field(
        default_factory=dict, description="Each detector's action."
    )
    count: int = Field(ge=0, description="The terms the whole list holds.")
    revision: str = Field(description="The list's revision.")
    next_after: str = Field(
        default="", description="The `after` of the next page; empty when the list is complete."
    )


__all__ = [
    "ContentScreenInput",
    "ContentScreenOutput",
    "ContentScreenTermsListInput",
    "ContentScreenTermsListOutput",
    "ContentScreenTermsSetInput",
    "ContentScreenTermsSetOutput",
    "ScreenSpan",
    "ScreenTermIn",
    "ScreenTermOut",
]
