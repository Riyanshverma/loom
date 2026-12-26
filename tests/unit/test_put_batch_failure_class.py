"""knowledge.source.worker.put_batch: the entry that stopped a batch answers the class of
its failure beside its code, `category` and `retryable`, as an error with that code is
classed (`server.core.errors.classified`), and a dependency's failure answers `dependency`
and retryable whatever its code reads alone. No store is read: each case builds the result
of one failure."""

from __future__ import annotations

import pytest

from server.core.errors import (
    AuthInsufficientError,
    ClaimLostError,
    DocumentLockedError,
    DraftLimitError,
    LegalHoldError,
    LoomServerError,
    ModelCallDeferred,
    ModelEndpointInsecure,
    OverloadedError,
    ProviderRefusedError,
    ProviderUnavailableError,
    SchemaPendingError,
    SecretRefusedError,
    SourceAddressTakenError,
    classified,
    unverified_class,
)
from server.embedding import EmbedderInputTooLarge
from server.embedding.embedder import EmbedderKeyMissing
from server.knowledge.app import extractors, ingest_lane
from server.knowledge.domain import failures

Answer = tuple[str, str, bool, int]


def _answer(failure: BaseException) -> Answer:
    result = ingest_lane._failed(failure)
    assert result.status == "failed"
    return result.error_code, result.category, result.retryable, result.retry_after_s


@pytest.mark.parametrize(
    ("failure", "answer"),
    [
        (
            ModelEndpointInsecure("the embedding endpoint is plain HTTP", hold_s=300.0),
            ("MODEL_ENDPOINT_INSECURE", "configuration", False, 0),
        ),
        (
            SchemaPendingError("a table is not migrated", table="t", migration="400_t.sql"),
            ("SCHEMA_PENDING", "configuration", False, 0),
        ),
        (
            ProviderRefusedError("the provider refused the key", provider="p", model="m"),
            ("PROVIDER_REFUSED", "configuration", False, 0),
        ),
    ],
    ids=["endpoint", "schema", "provider-refused"],
)
def test_an_error_only_an_operator_ends_answers_configuration(
    failure: LoomServerError, answer: Answer
) -> None:
    """Fails when an entry stopped by an error the server classes `configuration` answers
    no class, another category, or says a resend can pass."""
    assert _answer(failure) == answer


@pytest.mark.parametrize(
    ("failure", "code", "wait"),
    [
        (ProviderUnavailableError("the embedder did not answer"), "PROVIDER_UNAVAILABLE", 30),
        # Its code alone reads `configuration`; a pass holds on it as on an outage.
        (EmbedderKeyMissing("tide-embed", "compatible", "no key"), "PROVIDER_REFUSED", 30),
        (OverloadedError("every pooled connection is busy"), "OVERLOADED", 1),
    ],
    ids=["unavailable", "key-missing", "busy-pool"],
)
def test_a_dependencys_failure_answers_dependency_and_retryable_with_its_wait(
    failure: LoomServerError, code: str, wait: int
) -> None:
    """Fails when an entry stopped by a failure that names a dependency
    (`failures.dependency_of`) answers the class of its code alone, so that it carries a
    wait and says no resend can pass, or carries no wait."""
    assert failures.dependency_of(failure) is not None
    assert _answer(failure) == (code, "dependency", True, wait)


@pytest.mark.parametrize(
    ("failure", "answer"),
    [
        (ClaimLostError("the turn ended"), ("CLAIM_LOST", "input", False, 0)),
        (
            SourceAddressTakenError("another writer holds the address"),
            ("SOURCE_ADDRESS_TAKEN", "input", False, 0),
        ),
        (
            SecretRefusedError(kinds=["aws_key"]),
            ("VALIDATION_FAILED", "input", False, 0),
        ),
        (
            ModelCallDeferred("wait for the gateway", retry_after_s=3),
            ("MODEL_CALL_DEFERRED", "capacity", True, 3),
        ),
        # A contended claim is the item's to retry, and no dependency's outage.
        (
            OverloadedError("another write holds the source", reason="source_busy"),
            ("OVERLOADED", "capacity", True, 1),
        ),
    ],
    ids=["claim-lost", "address-taken", "secret", "deferred", "contended"],
)
def test_any_other_loom_error_answers_the_class_of_its_http_error(
    failure: LoomServerError, answer: Answer
) -> None:
    """Fails when an entry stopped by a Loom error that names no dependency answers
    another class than the body of that error carries over HTTP."""
    assert failures.dependency_of(failure) is None
    assert _answer(failure) == answer
    if not isinstance(failure, SecretRefusedError):  # answered as a validation refusal
        body = classified(failure.to_detail(), failure.status_code)
        assert (body["category"], body["retryable"]) == answer[1:3]


def test_an_error_that_names_its_own_class_answers_it() -> None:
    """Fails when an entry stopped by a refusal whose check could not run answers the
    class of its code, `auth`, where the error says the same request may pass later."""
    unread = AuthInsufficientError(
        "the grants could not be read", **unverified_class("AUTH_INSUFFICIENT", True)
    )
    assert _answer(unread) == ("AUTH_INSUFFICIENT", "dependency", True, 0)
    assert _answer(AuthInsufficientError("no grant"))[1:3] == ("auth", False)


def test_a_window_refused_as_too_long_answers_input() -> None:
    """Fails when the one entry whose window the embedder refused as too long answers a
    class that sends it again: no resend of the same text fits."""
    result = ingest_lane._failed(EmbedderInputTooLarge("a window is too long"))
    assert (result.error_code, result.reason) == ("VALIDATION_FAILED", "too_large")
    assert (result.category, result.retryable, result.retry_after_s) == ("input", False, 0)


@pytest.mark.parametrize(
    ("failure", "wait"),
    [
        (extractors.ExtractorBusy("every slot is taken", retry_after_s=12.5), 13),
        (extractors.ExtractorUnavailable("the extractor is unreachable"), 30),
    ],
    ids=["busy", "unreachable"],
)
def test_an_extractor_that_cannot_take_the_document_now_answers_dependency(
    failure: Exception, wait: int
) -> None:
    """Fails when an entry an extractor could not take now answers no class beside its
    wait, or one that does not send it again."""
    assert _answer(failure) == ("EXTRACTOR_UNAVAILABLE", "dependency", True, wait)


def test_an_unknown_exception_answers_internal() -> None:
    """Fails when an entry stopped by an exception that is no Loom error answers another
    class than the server's own fault, or says a resend can pass."""
    assert _answer(RuntimeError("value too large for the column")) == (
        "INTERNAL_ERROR",
        "internal",
        False,
        0,
    )


def test_a_split_answers_no_class() -> None:
    """Fails when BATCH_SPLIT, the worker's cue to send smaller batches, carries the class
    of an error."""
    split = ingest_lane._split()
    assert (split.status, split.error_code) == ("failed", "BATCH_SPLIT")
    assert (split.category, split.retryable) == ("", False)


@pytest.mark.parametrize(
    ("code", "category", "retryable"),
    [
        (LegalHoldError.code, "input", False),
        (DocumentLockedError.code, "input", False),
        (DraftLimitError.code, "input", False),
        (AuthInsufficientError.code, "auth", False),
        (OverloadedError.code, "capacity", True),
        (LoomServerError.code, "internal", False),
        # A code no error class declares is the server's own fault.
        ("NO_SUCH_CODE", "internal", False),
    ],
)
def test_an_entry_the_write_refused_alone_answers_the_class_of_its_code(
    code: str, category: str, retryable: bool
) -> None:
    """Fails when an entry the bulk write refused alone, which names its error's code and
    no status, answers another class than an error with that code carries over HTTP."""
    result = ingest_lane._refused(code, "why")
    assert (result.status, result.error_code, result.reason) == ("failed", code, "why")
    assert (result.category, result.retryable, result.retry_after_s) == (category, retryable, 0)
