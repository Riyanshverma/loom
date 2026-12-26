"""Which writes keep no replay of their answer.

A keyed call of any op that is not read-only stores its answer for a resend under the
same key, so an op whose answer must not be stored declares `replays=False`: a resend
runs it again. These are the writes whose answer carries an invite link, a consent's
code, a token, a pending challenge, a source worker's work or budget share, a read under
the caller's access now, the role an invitation's accepter holds now, other orgs' rows,
or a status that asks the caller to retry, and the admin reads and the audited viewer
read that are idempotent but keep no replay for the same reasons. An op whose answer is
such a read only when it is sent with `dry_run` declares `dry_run_replays=False`: its dry
run runs again and its other calls keep their replay.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal, get_args, get_origin

import pytest

from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME

# The answer statuses that ask the caller to send the call again.
_RETRY_STATUSES = frozenset({"overloaded", "timeout"})


def _statuses(model: Any) -> set[str]:
    """The values a `status` Literal of an output model can take."""
    field = getattr(model, "model_fields", {}).get("status")
    return set(_literals(field.annotation)) if field is not None else set()


def _literals(annotation: Any) -> Iterator[str]:
    if get_origin(annotation) is Literal:
        yield from (a for a in get_args(annotation) if isinstance(a, str))
    else:
        for arg in get_args(annotation):
            yield from _literals(arg)


# Each write that runs again on a resend, idempotent or not, and what its answer holds.
NO_REPLAY_WRITES = {
    "entity.decide": "a read under the caller's access now",
    "knowledge.source.push_configure": "a pending challenge",
    "knowledge.source.push_confirm": "a pending challenge",
    "knowledge.source.worker.claim": "work a source worker holds, kept out of every store",
    "knowledge.source.worker.put": "work a source worker holds, kept out of every store",
    "knowledge.source.worker.put_identities": (
        "work a source worker holds, kept out of every store"
    ),
    "knowledge.source.worker.renew": "a share of an upstream budget that ends within seconds",
    "grants.invite": "an invite link",
    "grants.accept_invite": "the role its caller holds now",
    "delegation.grant": "a consent's code",
    "delegation.revoke": "a read under the caller's access now",
    "org.scim.issue": "a token, kept out of every store",
    "assistant.ask": "a read under the caller's access now",
    "assistant.feedback.submit": "a read under the caller's access now",
    "instance.export": "other orgs' rows",
    "instance.import": "other orgs' rows",
    "instance.absorb": "other orgs' rows",
    "knowledge.source.worker_enroll": "a status that asks for a retry",
    "knowledge.source.worker_link": "a status that asks for a retry",
    "knowledge.source.worker_preview": "a status that asks for a retry",
    "knowledge.source.worker_register": "a status that asks for a retry",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_WRITES))
def test_a_write_whose_answer_must_not_be_stored_runs_again(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert not op.read_only
    assert not op.replays, f"{name} answers {NO_REPLAY_WRITES[name]}"


# Admin reads that are idempotent and keep no replay, and what each answer holds. Other
# idempotent ops keep none either (`knowledge.source.worker_resources`, `usage.month`,
# ...); this set does not list them.
NO_REPLAY_READS = {
    "compliance.export": "a read under the caller's access now",
    "credentials.list": "a read under the caller's access now",
    "entity.suggestions": "a read under the caller's access now",
    "knowledge.source.push_status": "a pending challenge",
    "knowledge.source.worker_assign_preview": "a read under the caller's access now",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_READS))
def test_a_read_whose_answer_must_not_be_stored_is_safe_to_resend(name: str) -> None:
    """It only reads, so it is idempotent: its 5xx answers stay retryable and SDKs retry it.
    A keyed call stores no answer. The admin role keeps it from being read-only: its MCP
    `readOnlyHint` stays false and the `readonly` toolset leaves it out."""
    op = OPERATIONS_BY_NAME[name]
    assert op.idempotent and not op.read_only and not op.audit
    assert not op.replays, f"{name} answers {NO_REPLAY_READS[name]}"


# Viewer reads that leave an audit row, so are not read-only, and keep no replay, and what
# each answer holds.
NO_REPLAY_AUDITED_READS = {
    "knowledge.synthesize": "a read under the caller's access now",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_AUDITED_READS))
def test_an_audited_read_whose_answer_must_not_be_stored_is_safe_to_resend(name: str) -> None:
    """It only reads, so it is idempotent: its 5xx answers stay retryable and SDKs retry it.
    A keyed call stores no answer. The audit row keeps it from being read-only."""
    op = OPERATIONS_BY_NAME[name]
    assert op.idempotent and op.audit and op.required_role is Role.VIEWER
    assert not op.read_only
    assert not op.replays, f"{name} answers {NO_REPLAY_AUDITED_READS[name]}"


# Each op whose dry run keeps no replay while its other calls keep one, and what the dry
# run answers.
NO_REPLAY_DRY_RUNS = {
    "knowledge.source.update": "a read under the caller's access now",
}


@pytest.mark.parametrize("name", sorted(NO_REPLAY_DRY_RUNS))
def test_a_dry_run_whose_answer_must_not_be_stored_runs_again(name: str) -> None:
    """The switch names a boolean field the op takes, which the gate reads, on an op whose
    other calls keep a replay: one that keeps none, or is read-only, needs no switch."""
    op = OPERATIONS_BY_NAME[name]
    assert op.input_model.model_fields["dry_run"].annotation is bool
    assert op.replays and not op.read_only
    assert not op.dry_run_replays, f"a dry run of {name} answers {NO_REPLAY_DRY_RUNS[name]}"


def test_every_other_dry_run_replays() -> None:
    assert {op.name for op in ALL_OPERATIONS if not op.dry_run_replays} == set(NO_REPLAY_DRY_RUNS)


def test_every_other_write_that_is_not_idempotent_replays() -> None:
    writes = {op.name for op in ALL_OPERATIONS if not op.idempotent and not op.replays}
    assert writes == {n for n in NO_REPLAY_WRITES if not OPERATIONS_BY_NAME[n].idempotent}


def test_a_write_that_answers_a_retry_status_keeps_no_replay() -> None:
    """A 200 answer that asks for a retry (`overloaded`, `timeout`) stored for a day would
    answer every resend under the key with the same refusal, so such an op that is not
    idempotent runs again instead."""
    asks_retry = [
        op.name
        for op in ALL_OPERATIONS
        if not op.idempotent
        and not op.read_only
        and op.replays
        and _RETRY_STATUSES & _statuses(op.output_model)
    ]
    assert asks_retry == []


# Each write that keeps no payload in any diagnostic and still replays a keyed resend, and
# what its stored answer holds: no argument, and nothing its diagnostics leave out.
PRIVATE_REPLAYS = {
    "knowledge.source.worker.put_batch": (
        "each document's status and copy address, never its text: a batch sent again "
        "answers as the first did and writes nothing"
    ),
}


def test_a_write_that_keeps_no_payload_keeps_no_replay() -> None:
    kept = {
        op.name
        for op in ALL_OPERATIONS
        if op.retains_no_payload and not op.read_only and op.replays
    }
    assert kept == set(PRIVATE_REPLAYS)


def test_the_catalogue_names_the_ops_whose_resend_runs_again() -> None:
    """`GET /v1/operations` and `ops.capabilities` say which ops replay a keyed resend, so a
    client can tell that a resend of a read or of one of these writes runs again."""
    from server.operations.capabilities import capability_snapshot, operation_rows

    runs_again = {op.name for op in ALL_OPERATIONS if op.read_only or not op.replays}
    assert set(NO_REPLAY_WRITES) <= runs_again
    assert {row["name"] for row in operation_rows() if not row["replays"]} == runs_again
    ops = capability_snapshot()["ops"]
    assert {name for name, spec in ops.items() if not spec["replays"]} == runs_again
