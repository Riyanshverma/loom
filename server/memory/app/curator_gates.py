"""What the curator needs before it runs: one read a prerequisite.

A scheduled pass needs the deployment's switch, a fleet on the mode's migration, a mode
on the namespace and a classification the deployment's workers may read. The model step
of an `assist` pass needs a model provider, the org's model calls, an unspent share of
the namespace's daily cost cap and a guide. A repeated question of such a pass is
counted as `draftable` only where knowledge gaps are on, the namespace keeps query text
and holds a document written for no one user, and an answer
to one is drafted only while fewer drafted answers than the cap wait for review. The
worker's tick and pass, the model step, the question walk, the draft step and
`curator.status` read each through the function here, so the `setup` list of the answer
says what the worker reads. `curator.opinions_request` refuses on the first of a pass's
and its opinions' that is not met (`first_unmet`). Each
takes the namespace it is asked about, and one that reads the deployment alone ignores
it. A prerequisite that cannot be read is not met (docs/architecture/curator.md).

`mirrored_source` is no prerequisite: it says which misses the question walk counts,
and the walk and `curator.status` read it through the function here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from server.auth.directory import ClassificationUnavailable
from server.auth.machines import fleet_at
from server.core.ch import get_client
from server.identity.api.models_namespace_guide import NamespaceGuideGetOutput
from server.identity.app import namespace_classification
from server.identity.app.namespace_guide import current_guide
from server.knowledge.app import document_reads, source_access
from server.llm import customer
from server.memory.api.models_curator import CuratorSetup
from server.memory.app.decision_extract import no_model_error
from server.memory.domain import curator as codes
from server.memory.domain.definitions import CURATOR_DRAFT_KIND
from server.memory.store import curator as store
from server.memory.store import learnings
from server.observability import capture_consent, degradations
from server.observability.budget import budget_snapshot, namespace_over_cap
from server.settings import settings
from server.workers.registry import enabled_worker_names

log = logging.getLogger(__name__)

# What the model step's calls are recorded under: the spend the cap share is read against.
OPERATION = "worker.curator"

# How a pass may read a namespace (`served`).
OPEN = "open"
RESTRICTED = "restricted"


async def deployment_on(org: str = "", namespace: str = "") -> bool:
    """The worker supervisor starts the curator: its row of the worker registry is
    enabled, which the operator's switch decides."""
    return "curator" in enabled_worker_names()


async def fleet_ready(org: str = "", namespace: str = "") -> bool:
    """Every live replica has the migration that adds the mode. A fleet that cannot be
    read is not ready (`fleet_at`)."""
    return await fleet_at(get_client(), codes.CURATOR_MODE_MIGRATION)


async def counts_ready() -> bool:
    """Every live replica has the migration that adds the finding counts' table. A pass
    stores its counts only then; it is no prerequisite of the pass, so it is in neither
    `GATES` nor `codes.SETUP`. A fleet that cannot be read is not ready (`fleet_at`)."""
    return await fleet_at(get_client(), codes.FINDING_COUNTS_MIGRATION)


async def mode_on(org: str, namespace: str) -> bool:
    """The namespace's registry row holds a mode other than `off`."""
    return await store.pass_mode(org, namespace) != codes.MODE_OFF


async def served(org: str, namespace: str) -> str:
    """How a pass may read the namespace: `restricted` for a restricted namespace on a
    deployment that serves them, `open` for any other, '' when no pass may read it: its
    classification cannot be read, or it is restricted while restricted namespaces are
    not served."""
    try:
        restricted = await namespace_classification.is_restricted(org, namespace)
    except ClassificationUnavailable:
        return ""
    if not restricted:
        return OPEN
    return RESTRICTED if settings.restricted_serve else ""


async def provider(org: str = "", namespace: str = "") -> bool:
    """The deployment has a model provider: a call would not fall back to the fake."""
    return not no_model_error()


async def model_on(org: str, namespace: str) -> bool:
    """The org's model calls are switched on; a switch that cannot be read is off."""
    try:
        return not await customer.switched_off(org)
    except customer.SwitchUnread:
        return False


async def under_cap(org: str, namespace: str) -> bool:
    """The curator's own spend in the namespace is under its share of the daily cost
    cap, and the whole cap is unspent; a spend that cannot be read counts as spent."""
    return not await namespace_over_cap(
        org,
        namespace,
        operation=OPERATION,
        share=float(settings.curator_cap_share),
        fail_open=False,
    )


async def cap_left(org: str, namespace: str) -> float | None:
    """What the curator may still spend in the namespace in USD: its share of the daily
    cost cap less its own spend, and never more than the whole cap leaves; 0 when
    nothing is left. None for a namespace with no cap. No entry of `GATES`: it sizes
    the limit of a prepared correction and stops nothing by itself. A cap or a spend
    that cannot be read raises, and its caller prepares nothing. Read uncached, as
    `under_cap` is: the curator's own spend counts at once."""
    snapshot = await budget_snapshot(org, namespace, operation=OPERATION, serve="uncached")
    if snapshot.cap <= 0:
        return None
    share = codes.curator_cap(snapshot.cap, float(settings.curator_cap_share))
    return max(0.0, min(share - snapshot.own, snapshot.cap - snapshot.spent))


async def guide(org: str, namespace: str) -> NamespaceGuideGetOutput | None:
    """The namespace's guide, which the model reads each proposal against; None for a
    namespace without one."""
    found = await current_guide(org, namespace)
    return found if found.found else None


async def gaps_on(org: str = "", namespace: str = "") -> bool:
    """The deployment records the questions its searches could not answer."""
    return bool(settings.knowledge_gaps_enabled)


async def capture_on(org: str, namespace: str) -> bool:
    """The namespace's capture level is not `off`, read past the cache as the gap
    draft reads it. A consent that cannot be read raises."""
    return await capture_consent.level_uncached(org, namespace) != "off"


async def shared_documents(org: str, namespace: str) -> bool:
    """The namespace holds a current document written for no one user."""
    return await document_reads.has_shared_document(org, namespace)


async def mirrored_source(org: str, namespace: str) -> bool:
    """An active document source of the namespace is mirrored: the question walk then
    counts a person only through a miss recorded under the mirror rule. No entry of
    `GATES`: it stops nothing. A registration that cannot be read raises, and its
    callers count the namespace as mirrored."""
    return await source_access.has_active_mirrored_sources(org, [namespace])


async def under_draft_cap(org: str, namespace: str) -> bool:
    """Fewer than `DRAFT_OPEN_MAX` of the curator's drafted answers wait for review in
    the namespace. A decided draft is not counted."""
    limit = codes.DRAFT_OPEN_MAX + 1
    waiting = await learnings.open_drafts(org, namespace, CURATOR_DRAFT_KIND, limit=limit)
    return waiting < codes.DRAFT_OPEN_MAX


# The read of each prerequisite `codes.SETUP` lists: what it answers is true for one that
# is met.
GATES: dict[str, Callable[[str, str], Awaitable[object]]] = {
    "deployment_on": deployment_on,
    "fleet_ready": fleet_ready,
    "mode": mode_on,
    "restricted_serve": served,
    "provider": provider,
    "model_on": model_on,
    "under_cap": under_cap,
    "guide": guide,
    "gaps_on": gaps_on,
    "capture_on": capture_on,
    "shared_documents": shared_documents,
    "under_draft_cap": under_draft_cap,
}


async def assist_on(org: str, namespace: str) -> bool:
    """The namespace's registry row holds the mode `assist`: the one a model is asked
    in."""
    return await store.pass_mode(org, namespace) == codes.MODE_ASSIST


async def _met(
    code: str,
    org: str,
    namespace: str,
    read: Callable[[str, str], Awaitable[object]] | None = None,
) -> bool:
    """Whether the prerequisite holds, by `read` or by its entry of `GATES`. A read that
    raises is not met, and the answer's `degraded` names the prerequisite, which tells
    it from one read as unmet."""
    try:
        return bool(await (read or GATES[code])(org, namespace))
    except Exception as e:  # noqa: BLE001 — a prerequisite that cannot be read is not met
        log.warning("curator: prerequisite %s could not be read: %s", code, type(e).__name__)
        degradations.partial("curator.status", "prerequisite_unread", code)
        return False


async def setup(org: str, namespace: str) -> list[CuratorSetup]:
    """Every prerequisite of `codes.SETUP` with whether it is met now, read side by
    side."""
    met = await asyncio.gather(*(_met(p.code, org, namespace) for p in codes.SETUP))
    return [
        CuratorSetup(
            code=p.code, title=p.title, needed_for=p.needed_for, met=ok, changed_by=p.changed_by
        )
        for p, ok in zip(codes.SETUP, met, strict=True)
    ]


async def first_unmet(org: str, namespace: str) -> codes.Prerequisite | None:
    """The first prerequisite of a request for opinions that is not met now, in the
    order of `codes.SETUP`; None when all hold. They are those of a pass and of its
    opinions, read side by side as `setup` reads them, with one difference: `mode` is
    met only by `assist`, the mode a model is asked in."""
    needed = [p for p in codes.SETUP if p.needed_for in (codes.NEEDED_PASS, codes.NEEDED_OPINIONS)]
    met = await asyncio.gather(
        *(_met(p.code, org, namespace, assist_on if p.code == "mode" else None) for p in needed)
    )
    return next((p for p, ok in zip(needed, met, strict=True) if not ok), None)
