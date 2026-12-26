"""The claim on one scope's vocabulary: a register reads the scope's rows, checks the term
against them and inserts its row under it, so two writes of one scope never build their
rows from the same read and one never drops what the other stored.

One ontology claim per (org, namespace), never two scopes' claims in one request: a write
of one scope holds nothing of another, and the code-ref rows a register owes are written
after the release. The one other claim a register takes: one that sets or changes an
entity kind's live binding takes the namespace's live sources claim inside this one, for
the binding's check and the insert; no live source write takes this claim, so the two are
always taken in that order.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Final

from server.core import leases, request_work
from server.core.errors import OverloadedError
from server.observability import metrics

LEASE_PREFIX: Final = "namespace-ontology:"
# not a setting: a register is two reads, the code-ref resolution and one insert, a live
# binding's check three reads and a claim more, and the TTL is margin for a slow statement
# of them
REGISTER_TTL_S: Final = 30.0
# not a setting: long enough for a register of usual speed to end; one that meets a slower
# register retries
REGISTER_WAIT_S: Final = 5.0
# not a setting: an apply reads the scope's rows, checks every term it writes and inserts
# them in one block, in time linear in the terms: 5,000 terms take under 2 s and 20,000
# about 6 s, so a namespace at the 100,000-term ceiling ends well under the TTL
APPLY_TTL_S: Final = 120.0
# not a setting: an apply queues behind a register or another apply rather than refuse
APPLY_WAIT_S: Final = 10.0


def lease_name(org: str, namespace: str) -> str:
    """The claim's name: JSON, so no org or namespace text can make two scopes' names
    equal."""
    return LEASE_PREFIX + json.dumps([org, namespace])


@asynccontextmanager
async def scope_lease(org: str, namespace: str, *, apply: bool = False) -> AsyncIterator[None]:
    """Hold the scope's claim for the block, an apply's (`apply`) for longer.
    OverloadedError when another write of the scope keeps it past the wait;
    LeaseUnavailable when the lease store cannot answer. ClaimExpired when the block runs
    past its share of the TTL: a cut before the insert writes nothing, and one at the
    insert answers `outcome_unknown`, as does the LeaseUnavailable of an insert still
    unanswered when the block ends: the row may have landed, so read the term before
    sending the save again. `settle_writes`: an insert the server has not answered keeps
    the claim until it can no longer land, so the next holder's read never misses a row an
    earlier holder sent. The wait is recorded either way (`loom.ontology.lease_wait`). The
    take, its wait included, is a gate's wait (`request_work.gate_wait`): it depends on the
    other saves of the namespace, not on the op, so the op's budget does not price it; the
    block and the release are the op's."""
    started = time.monotonic()
    async with AsyncExitStack() as stack:
        with request_work.gate_wait():
            held = await stack.enter_async_context(
                leases.holding(
                    lease_name(org, namespace),
                    ttl_s=APPLY_TTL_S if apply else REGISTER_TTL_S,
                    wait_s=APPLY_WAIT_S if apply else REGISTER_WAIT_S,
                    settle_writes=True,
                )
            )
        metrics.record_ontology_lease_wait(time.monotonic() - started, held=held)
        if not held:
            raise OverloadedError(
                "another change to this vocabulary is being saved; retry shortly",
                retry_after_s=1,
            )
        yield
