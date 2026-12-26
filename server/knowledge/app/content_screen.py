"""content.screen / content.screen_terms.set / content.screen_terms.list handlers.

`content.screen` runs the outbound screen (`outbound_screen.screen`) over a host's text
for a destination wider than the caller, under the caller's org's terms; for the caller
alone it screens nothing. A screen that could not run is refused 503 `screen_unavailable`
with a retry hint, except one whose classifier is set under `LOOM_LLM_PROVIDER=none`,
refused 409 `LLM_DISABLED`, which no retry ends. An org admin keeps the terms with the two
term ops, which refuse an org argument that names no one org (`org_admin.one_org`): a set
is refused until every live replica runs the terms table's migration, and refused whole
when a term is invalid or it grows the list past `outbound_screen_terms_max`; one that
shrinks a list the limit was lowered under passes. No answer, refusal or log line quotes a
term: a refused term is named by its index.
"""

from __future__ import annotations

from dataclasses import replace

from server.auth import machines, reach
from server.auth.context import current_auth
from server.core.ch import get_client
from server.core.errors import BackendUnavailableError, LLMDisabledError, ValidationError
from server.identity.app.org_admin import one_org
from server.knowledge.api.models_content_screen import (
    ContentScreenInput,
    ContentScreenOutput,
    ContentScreenTermsListInput,
    ContentScreenTermsListOutput,
    ContentScreenTermsSetInput,
    ContentScreenTermsSetOutput,
    ScreenSpan,
    ScreenTermOut,
)
from server.knowledge.app import outbound_screen
from server.knowledge.domain.screen import (
    DETECTOR_ID_PREFIX,
    SCREEN_TERMS_MIGRATION,
    Action,
    term_id,
    term_problem,
    term_revision,
)
from server.knowledge.store import screen_terms as store
from server.memory.app.provenance import writer_actor
from server.settings import settings

# Seconds a caller waits before it sends a screen that could not run again.
_SCREEN_RETRY_S = 5  # not a setting: a hint; the screen's own bound is the timeout setting


def beyond_caller(org: str, destination: reach.Audience) -> bool:
    """Whether `destination` reaches past the caller: any audience but the caller alone
    or the person the token reads as, spelled as the token names that person. Another
    spelling of the same person counts as another person, so it is screened."""
    return replace(reach.for_token(current_auth(), org), audience=destination).narrowed


async def handle_content_screen(inp: ContentScreenInput) -> ContentScreenOutput:
    most = settings.outbound_screen_max_chars
    if (n := len(inp.text)) > most:
        raise ValidationError(
            f"The text holds {n} characters; outbound_screen_max_chars is {most}",
            reason="screen_text_too_long",
            field="text",
        )
    destination = reach.parse_audience(inp.destination, field="destination")
    enabled = bool(settings.outbound_screen_enabled)
    if not beyond_caller(inp.org, destination):
        return ContentScreenOutput(
            verdict="pass", screened=False, redacted=inp.text, enabled=enabled
        )
    out = await outbound_screen.screen(inp.org, [inp.text])
    if out.reason == "llm_disabled":
        raise LLMDisabledError(
            "The outbound screen's classifier (outbound_screen_classifier_model) needs the "
            "server's LLM, and LOOM_LLM_PROVIDER=none runs no server-side LLM job"
        )
    if out.verdict == "unavailable":
        raise BackendUnavailableError(
            "The outbound screen could not run; retry, or ask an org admin to check it",
            retry_after_s=_SCREEN_RETRY_S,
            reason="screen_unavailable",
        )
    return ContentScreenOutput(
        verdict=out.verdict,
        screened=True,
        spans=[ScreenSpan(start=s, end=e, kind=k) for _, s, e, k in out.spans],
        redacted=out.parts[0] if out.parts else "",
        revision=out.revision,
        enabled=enabled,
    )


async def handle_content_screen_terms_set(
    inp: ContentScreenTermsSetInput,
) -> ContentScreenTermsSetOutput:
    one_org(inp.org)
    await machines.require_fleet(get_client(), SCREEN_TERMS_MIGRATION)
    for i, t in enumerate(inp.add):
        if problem := term_problem(t.term):
            raise ValidationError(f"add[{i}]: {problem}", reason="term_invalid", field="add")
    live = await outbound_screen.current_terms(inp.org)
    current: dict[str, tuple[str, Action]] = {t.term_id: (t.term, t.action) for t in live.terms}
    wanted = {term_id(t.term): (t.term.strip(), t.action) for t in inp.add}
    removed = {i for i in inp.remove if i in current and i not in wanted}
    added = {i: v for i, v in wanted.items() if i not in current or current[i][1] != v[1]}
    after = {i: v for i, v in current.items() if i not in removed} | wanted
    # Only growth is refused: a list over a lowered limit can be brought under it in steps.
    if len(after) > (most := settings.outbound_screen_terms_max) and len(after) > len(current):
        raise ValidationError(
            f"The list would hold {len(after)} terms; outbound_screen_terms_max is {most}",
            reason="screen_terms_over_limit",
            field="add",
        )
    detectors = {k: a for k, a in inp.detectors.items() if live.detectors[k] != a}
    author = writer_actor()
    rows = [store.term_row(inp.org, i, *current[i], author, removed=True) for i in sorted(removed)]
    rows += [store.term_row(inp.org, i, term, a, author) for i, (term, a) in added.items()]
    rows += [
        store.term_row(inp.org, DETECTOR_ID_PREFIX + k, "", a, author) for k, a in detectors.items()
    ]
    await store.write(rows)
    return ContentScreenTermsSetOutput(
        added=len(added),
        removed=len(removed),
        count=len(after),
        revision=term_revision(
            ((i, a) for i, (_, a) in after.items()), {**live.detectors, **inp.detectors}
        ),
    )


async def handle_content_screen_terms_list(
    inp: ContentScreenTermsListInput,
) -> ContentScreenTermsListOutput:
    one_org(inp.org)
    live = await outbound_screen.current_terms(inp.org)
    rows = await store.page(inp.org, after=inp.after, limit=inp.limit + 1, contains=inp.contains)
    more = len(rows) > inp.limit
    rows = rows[: inp.limit]
    return ContentScreenTermsListOutput(
        terms=[
            ScreenTermOut(
                term_id=r["term_id"],
                term=r["term"],
                # An action this build does not know reads as block, as the screen reads it.
                action="redact" if r["action"] == "redact" else "block",
                author=r["author"],
                created_at=r["created_at"],
            )
            for r in rows
        ],
        detectors=dict(live.detectors.items()),
        count=len(live.terms),
        revision=live.revision,
        next_after=str(rows[-1]["term_id"]) if more else "",
    )


__all__ = [
    "beyond_caller",
    "handle_content_screen",
    "handle_content_screen_terms_list",
    "handle_content_screen_terms_set",
]
