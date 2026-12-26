"""The refusal reasons a client acts on, one row each: the code and status the error
class that raises it answers, whether resending can pass, the one sentence that says what
to do next, and the SDK class it raises where it has one of its own. A reason the token
route answers in its OAuth error body names that OAuth `error` too (`Refusal.oauth`):
only the token route answers `delegation_required`, and its coded row is how the SDKs
that map reasons read it from any error body.

A reason is matched with its code (`next_step_for`): a reason raised under another code is
another refusal. Every coded error body passes through `errors.classified`, which fills
`next_step` from the row when the body sets none, so a raise site whose step depends on
the call keeps its own. The SDKs map each row through generated tables
(`scripts/codegen/sdk_*_gen.py`), and `docs/reference/errors.md` lists them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

# The SDK class a row raises; '' maps through the code to the class the SDK already has.
SdkClass = Literal["", "DelegationRequired", "LabelRefused"]
# The code each SDK class extends, so a reason raises a subclass of its code's class.
SDK_CLASS_CODES: Final[Mapping[str, str]] = {
    "DelegationRequired": "AUTH_INVALID",
    "LabelRefused": "VALIDATION_FAILED",
}
# The step of a retryable row: `{n}` is the body's `retry_after_s`.
RETRY_AFTER: Final = "Retry after {n} seconds."
RETRY_SHORTLY: Final = "Retry shortly."
# What the reference says of a row with no step.
NO_STEP: Final = "None: the deployment's configuration refuses it, and no call repairs it."


@dataclass(frozen=True)
class Refusal:
    reason: str
    status: int
    code: str
    # Whether resending the call unchanged can pass. A raise site that knows a resend
    # cannot says so in its body (`retryable` false) and names its own step.
    retryable: bool
    # What the caller does next, one sentence; '' when the deployment's configuration
    # refuses it and no call of the caller's repairs it (`NO_STEP`).
    next_step: str
    sdk_class: SdkClass = ""
    # The detail keys every body of this reason holds.
    carries: tuple[str, ...] = ()
    # The OAuth `error` the token route answers this reason under, in its OAuth error body
    # (`server.auth.route_models.OAuthErrorBody`); '' for a reason only a coded body names.
    oauth: str = ""


def _rows(
    *reasons: str,
    status: int,
    code: str,
    next_step: str,
    retryable: bool = False,
    sdk_class: SdkClass = "",
    carries: tuple[str, ...] = (),
    oauth: str = "",
) -> tuple[Refusal, ...]:
    """A row for each of `reasons`, every one with the same fields."""
    return tuple(
        Refusal(r, status, code, retryable, next_step, sdk_class, carries, oauth) for r in reasons
    )


REFUSALS: Final[tuple[Refusal, ...]] = (
    *_rows(
        "delegation_required",
        status=401,
        code="AUTH_INVALID",
        next_step="Show `consent_link` to the person the call acts for, and only to that "
        "person, then retry after they consent.",
        sdk_class="DelegationRequired",
        carries=("consent_link",),
        oauth="invalid_grant",
    ),
    *_rows(
        "delegation_inactive",
        status=401,
        code="AUTH_INVALID",
        next_step="The delegation ended; the person grants it again.",
    ),
    *_rows(
        "authorized_party",
        status=401,
        code="AUTH_INVALID",
        next_step="Use a token minted for this client.",
    ),
    *_rows(
        "group_not_registered", "grants_only", status=403, code="AUTH_INSUFFICIENT", next_step=""
    ),
    *_rows(
        "audience_required",
        "audience_conflict",
        status=400,
        code="VALIDATION_FAILED",
        next_step="Send one `audience` as a field, header or token claim.",
    ),
    *_rows(
        "audience_unresolved",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Post nothing under this audience.",
    ),
    *_rows(
        "derivation_required",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Send `derived_from`, `derived_from_run` or `labels`.",
        sdk_class="LabelRefused",
        carries=("namespaces",),
    ),
    *_rows(
        "derivation_unknown",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Cite a run that exists, holds a read, is within its retention and belongs "
        "to the writer or its registered bot.",
        sdk_class="LabelRefused",
        carries=("namespaces",),
    ),
    *_rows(
        "derived_from_mirror",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Do not store text derived from a mirror copy.",
        sdk_class="LabelRefused",
        carries=("namespaces",),
    ),
    *_rows(
        "label_too_wide",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Narrow the inputs, or ask a holder of the declassify role.",
        sdk_class="LabelRefused",
        carries=("namespaces",),
    ),
    *_rows(
        "preview_required",
        status=409,
        code="PRECONDITION_FAILED",
        next_step="Run the dry run and confirm with its `preview_sha256`.",
    ),
    *_rows(
        "preview_changed",
        status=409,
        code="PRECONDITION_FAILED",
        next_step="Repeat the dry run and confirm the new hash.",
    ),
    *_rows(
        "preview_mismatch",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Build the request from the preview, or preview again.",
    ),
    *_rows(
        "preview_stale",
        status=409,
        code="PRECONDITION_FAILED",
        next_step="Preview again and confirm the new preview.",
    ),
    *_rows(
        "suppressions_full",
        status=409,
        code="PRECONDITION_FAILED",
        next_step="A namespace admin removes entries, or a platform admin raises the setting.",
    ),
    *_rows(
        "preview_org_too_large",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Name the namespaces, at most 500 a preview, or a platform admin raises the "
        "setting.",
    ),
    *_rows(
        "description_lint",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Remove the named text or link, then save again.",
        carries=("finding",),
    ),
    *_rows(
        "audience_grants_entry_owned",
        status=409,
        code="PRECONDITION_FAILED",
        next_step="Change the value in the operator entry.",
    ),
    *_rows(
        "public_grant_restricted",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Grant `public` only on content cleared for readers outside the org.",
    ),
    *_rows(
        "run_label_unavailable",
        "derivation_pending",
        "rate_limiter_unavailable",
        "evidence_unavailable",
        status=503,
        code="BACKEND_UNAVAILABLE",
        next_step=RETRY_AFTER,
        retryable=True,
    ),
    *_rows(
        "screen_unavailable",
        status=503,
        code="BACKEND_UNAVAILABLE",
        next_step=RETRY_AFTER,
        retryable=True,
    ),
    *_rows(
        "screen_text_too_long",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Screen the text in parts, or post nothing.",
    ),
    *_rows(
        "rollout_incomplete",
        status=503,
        code="OVERLOADED",
        next_step=RETRY_AFTER,
        retryable=True,
    ),
    *_rows(
        "fleet_not_ready",
        status=409,
        code="PRECONDITION_FAILED",
        next_step="Set the value once every replica runs this version.",
        carries=("setting",),
    ),
    *_rows(
        "bot_flags_pending",
        status=503,
        code="AUTH_UNAVAILABLE",
        next_step=RETRY_AFTER,
        retryable=True,
    ),
    *_rows(
        "unknown_source",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Send one of the names the message lists, or leave `sources` out.",
        carries=("field", "index", "nearest"),
    ),
    *_rows(
        "sources_without_section",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Add `knowledge`, `catalog` or `live` to `sections`, or leave `sources` and "
        "`kinds` out.",
        carries=("field",),
    ),
    *_rows(
        "person_grouping_denied",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Drop the person grouping.",
    ),
    *_rows(
        "window_too_wide",
        "pack_too_large",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Narrow the window or the sections.",
    ),
    # The running export streams for as long as its pack takes: a resend does not wait.
    *_rows(
        "export_running",
        status=409,
        code="PRECONDITION_FAILED",
        next_step="Wait for the running export.",
    ),
    *_rows(
        "reply_budget_too_small",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Narrow the call with the fields in `narrow`.",
        carries=("min_reply_chars", "bound_by", "narrow", "next_step"),
    ),
    *_rows(
        "order_recent_needs_a_word",
        status=422,
        code="ORDER_RECENT_NEEDS_A_WORD",
        next_step="Add a word, `contains` or a filter, or list documents by date with "
        "`knowledge.list`.",
    ),
    *_rows(
        "chars_with_lines",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Send one of the two fields.",
    ),
    *_rows(
        "items_with_source_uri",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Drop the single-document options from an items call, or read that "
        "document alone with `source_uri`.",
        carries=("fields",),
    ),
    *_rows(
        "bad_chars",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Send `chars.end` at least `chars.start`, or leave `end` out to read to the end.",
    ),
    *_rows(
        "include_turns_with_chars",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Read turns without `chars`, or send `chars` without `include_turns`.",
    ),
    *_rows(
        "bad_resume",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Send the `cut.next` the last page returned, unchanged.",
    ),
    *_rows(
        "source_uri_required",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Send `source_uri` for one document, or `items` for several.",
    ),
    *_rows(
        "doc_set_unreferenced",
        "doc_set_unsupplied",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Reference every set in the statement, and supply every set it names.",
        carries=("name",),
    ),
    *_rows(
        "unknown_field",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Drop or correct the named field.",
        carries=("field",),
    ),
    *_rows(
        "limit_exceeded",
        status=422,
        code="VALIDATION_FAILED",
        next_step="Send fewer, up to the named setting.",
        carries=("setting",),
    ),
)

REFUSALS_BY_REASON: Final[Mapping[str, Refusal]] = {r.reason: r for r in REFUSALS}


def next_step_for(detail: Mapping[str, Any]) -> str | None:
    """The step of the row for an error body's `reason` under its `code`; None when the
    pair has no row, the row names none, or the row's step is a retry and the body says a
    resend cannot pass (`retryable` false). A retry step reads the body's `retry_after_s`,
    and says `RETRY_SHORTLY` without one."""
    row = REFUSALS_BY_REASON.get(str(detail.get("reason") or ""))
    if row is None or row.code != detail.get("code") or not row.next_step:
        return None
    if row.next_step != RETRY_AFTER:
        return row.next_step
    if detail.get("retryable") is False:
        return None
    wait = detail.get("retry_after_s")
    if isinstance(wait, bool) or not isinstance(wait, int | float) or wait <= 0:
        return RETRY_SHORTLY
    return RETRY_AFTER.format(n=int(wait) if float(wait).is_integer() else wait)


__all__ = [
    "NO_STEP",
    "REFUSALS",
    "REFUSALS_BY_REASON",
    "RETRY_AFTER",
    "RETRY_SHORTLY",
    "SDK_CLASS_CODES",
    "Refusal",
    "SdkClass",
    "next_step_for",
]
