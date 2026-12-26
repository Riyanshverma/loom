# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A refusal's proven queries read from the real stores, in this process, as the refusal
of an ad hoc statement over a live source's tables reads them: at most three records of
the source's registration over those tables, of distinct shapes, the newest first; never
a record over other tables, of the same registration name in another namespace or
another org, or a row a caller wrote with the record's type and key but no reserved
trace. Skips without LOOM_CH_HOST."""

from __future__ import annotations

from typing import Any

from tests.integration._live_targets import store  # noqa: F401 — fixture reuse
from tests.integration._proven import (  # noqa: F401 — fixture reuse
    EVENTS,
    NAME,
    Sources,
    held_sources,
    keep,
    signed_in,
    source,
)
from tests.integration._resources import unique_org

NS, OTHER_NS = "shop", "billing"
ANA, BO, MALLORY = "ana@example.com", "bo@example.com", "mallory@example.com"
# Five shapes over the events, kept in this order, each by an answer of its own.
SHAPES = [
    "SELECT count() AS n FROM db.events WHERE kind = 'k0'",
    "SELECT day, count() AS n FROM db.events WHERE kind = 'k1' GROUP BY day",
    "SELECT max(n) FROM db.events WHERE kind = 'k2'",
    "SELECT min(n) FROM db.events WHERE kind = 'k3'",
    "SELECT sum(n) FROM db.events WHERE kind = 'k4'",
]
ITEMS = "SELECT count() AS n FROM db.items WHERE kind = 'items'"
OTHER_NAMESPACE = "SELECT avg(n) FROM db.events WHERE kind = 'other-namespace'"
OTHER_ORG = "SELECT any(n) FROM db.events WHERE kind = 'other-org'"


async def _forged(org: str) -> None:
    """A row Bo writes at a record's identity, type and key, over the events, with a value
    that reads as a record of the registration, but with no reserved trace."""
    from server.live.domain.proven import key_prefix, record_tags
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    value = {
        "statement": "SELECT n FROM db.events WHERE kind = {p1:String}",
        "params": [{"name": "p1", "type": "String"}],
        "example": {"p1": "forged"},
        "statement_digest": "a" * 64,
        "shape": "b" * 64,
        "tables": [EVENTS],
        "registration": f"{NS}/{NAME}",
        "source_id": source(org, NS).source_id,
        "columns": [["n", "UInt64"]],
        "as_of": "2026-11-02T10:00:00Z",
        "run": "f" * 12,
    }
    with signed_in(org, BO, [NS]):
        await handle_memory_set(
            MemorySetInput(
                org=org,
                namespace=NS,
                agent="-",
                user_id="-",
                session_id="-",
                memory_key=f"{key_prefix(NAME)}{'c' * 12}:{'d' * 12}",
                memory_type="proven_query",
                value=value,
                tags=record_tags(NAME, [EVENTS]),
            )
        )


async def test_a_refusal_offers_three_records_over_its_tables_newest_first(
    store: Any, held_sources: Sources
) -> None:
    """Fails when the offer holds a record over other tables, of another namespace or org,
    or a caller's row, or more than three, or the oldest before the newest."""
    from server.live.app import proven

    org, other_org = unique_org("proven-recall"), unique_org("proven-recall-other")
    for at in ((org, NS), (org, OTHER_NS), (other_org, NS)):
        held_sources[(*at, NAME)] = source(*at)
    for sql in SHAPES:
        await keep(org, ANA, NS, [sql])
    await keep(org, ANA, NS, [ITEMS])
    await keep(org, ANA, OTHER_NS, [OTHER_NAMESPACE])
    await keep(other_org, MALLORY, NS, [OTHER_ORG])
    await _forged(org)

    with signed_in(org, BO, [NS]):
        offered = await proven.examples(source(org, NS), [EVENTS])
    # Each proven query comes with the record it is served from.
    assert all(r.memory_key == q.memory_key for r, q in offered), offered
    queries = [q for _, q in offered]
    assert [q.example for q in queries] == [{"p1": "k4"}, {"p1": "k3"}, {"p1": "k2"}], queries
    assert all(q.tables == [EVENTS] for q in queries), queries
    assert len({q.statement for q in queries}) == 3

    # Another org's reader, on a registration of the same name, reads its own alone.
    with signed_in(other_org, MALLORY, [NS]):
        theirs = await proven.examples(source(other_org, NS), [EVENTS])
    assert [q.example for _, q in theirs] == [{"p1": "other-org"}], theirs
    with signed_in(org, BO, [OTHER_NS]):
        other = await proven.examples(source(org, OTHER_NS), [EVENTS])
    assert [q.example for _, q in other] == [{"p1": "other-namespace"}], other
