"""Lineage backfill, decision cascade and review reconcile: gives each standing mined
decision with no lineage edge of its own the edge its citation names, retires, deletes or
keeps the decisions whose document left every read and brings back those whose document
is back, and repairs each decision whose attestation disagrees with its review records.
A delete for a provider's terms first purges, one hop, the rows any writer derived from
the decision, at most 50 groups of up to 500 keys of one writer a pass. A pass backfills
a namespace after a write there, after a pass that stopped at its row bound, or every
six hours, and sweeps it with the cascade after a write, a change to the documents its
edges cite or a sweep that left work, or every six hours; `decision_cascade_enabled` off
stops the cascade. Its review leg reads the decisions with a review record written since
its last pass, and stores the record of each attestation no record explains
(`review_records_backfilled`). Once no live server stores the extractor as a mined
decision's maker, it empties the extractor from the decision maker of each record an
older build mined (`makers_emptied`) (`server.memory.app.decision_cascade`;
docs/architecture/decision-lineage.md, docs/architecture/memory-architecture.md
"Decision reviews")."""

from __future__ import annotations

from typing import Any

WORKER = "decision_cascade"


async def run_pass() -> dict[str, Any]:
    from server.memory.app import decision_cascade

    return await decision_cascade.run(WORKER)
