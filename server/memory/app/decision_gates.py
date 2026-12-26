"""The fleet marks a decision writer reads before it stores a record key an older build
would drop or write differently (docs/architecture/rolling-upgrades.md).

An older build's record write keeps only the keys its own decision schema names, so its
`decision.outcome` or correction of a record would drop a key this build stored. Every
key the lineage migration adds is written only once every live server runs it
(`lineage_ready`); the people fields also wait for every live server to judge them in a
person erasure (`people_ready`); a mined decision's placement among the extractor's
decisions, the lineage columns of its edges and the `email` and `issue` origins also wait
for every live server to keep one record per mined decision (`versions_ready`), since an
older build revises such a row in place from any one source, deletes it when one source
stops stating it, and does not list those origins on its reads. An older build writes a
record with no `revision`, or with the one of the record it replaces, so the revision is
stamped only once every live server stamps it (`revision_ready`). The decision maker
backfill starts once no live server stores the decision extractor as a mined decision's
maker (`maker_backfill_ready`). Each answer is the cached fleet read
(`instances.fleet_at_cached`): an unread fleet answers no.
"""

from __future__ import annotations

from server.core import instances
from server.erasure.domain.scopes import PERSON_DECISION_MIGRATION
from server.memory.domain.decision_categories import DECISION_CATEGORIES_MIGRATION
from server.memory.domain.decision_schema import (
    DECISION_LINEAGE_MIGRATION,
    DECISION_REVISION_MIGRATION,
)
from server.memory.domain.decision_versions import DECISION_VERSIONS_MIGRATION


async def lineage_ready() -> bool:
    """Whether every live server keeps the decision record keys of the lineage migration
    through its own record writes."""
    return await instances.fleet_at_cached(DECISION_LINEAGE_MIGRATION)


async def people_ready() -> bool:
    """Whether every live server keeps a decision's people fields and judges them in a
    person erasure: the lineage mark and the person erasure's decision mark."""
    return await lineage_ready() and await instances.fleet_at_cached(PERSON_DECISION_MIGRATION)


async def revision_ready() -> bool:
    """Whether every live server stamps each decision record it writes with the key's
    revision, so every record raises it by one."""
    return await instances.fleet_at_cached(DECISION_REVISION_MIGRATION)


async def maker_backfill_ready() -> bool:
    """Whether every live server runs the build that never stores the decision extractor
    as a mined decision's maker, so none writes it again behind the backfill."""
    return await instances.fleet_at_cached(DECISION_CATEGORIES_MIGRATION)


async def versions_ready() -> bool:
    """Whether every live server keeps one record per mined decision, with the people
    fields: the people marks and the versions mark."""
    return await people_ready() and await instances.fleet_at_cached(DECISION_VERSIONS_MIGRATION)
