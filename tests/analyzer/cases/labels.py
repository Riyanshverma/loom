"""The reads of labelled tables under a label scope that leaves rows out.

With nothing to leave out a read's namespace condition is the plain namespace filter,
which every other case renders. A request that does not hold a lapsed removal ("unheld")
renders a removal test on `reach_removed`, and one whose removal summary could not be read
("unread") a test that the row carries none; each goes where the statement resolves
versions. These cases drive the cases that read memory rows again under each form, with
the loader answering `label_scope.scope` and a leg driven alone reading the same scope
(`_common.NARROWING`), so the analyzer resolves the label columns in every place a
statement puts them.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from server.core import label_scope
from server.core.label_scope import LabelScope
from tests.analyzer.cases import legs, planes, search
from tests.analyzer.cases._common import NARROWING, NS, ORG, label_for
from tests.analyzer.corpus import Case, Drive, RecordingCH

FORMS = ("unheld", "unread")

# The cases whose statements read memory rows through a converted read, each at most half
# the combination cap, so its product with `FORMS` stays under it. A case whose reads take
# the namespace names alone (key match's pre-check) renders one shape under every form.
_BASES = (
    "vector_search.bm25_hybrid_codes_first",
    "vector_search.tag_filters",
    "vector_search.served_flags",
    "vector_search.date_window",
    "vector_search.rank_terms.filters",
    "vector_search.fact_leg",
    "vector_search.fact_leg_codes_first",
    "vector_search.windows",
    "vector_search.planes",
    "search_trace",
    "pool.set_chunk_rows",
    "chunk_leg",
    "lexical_fallback",
    "key_match",
    "replaced_facts",
    "anchor_pool.tag_filters",
    "digest_descent",
    "memory_repo.reads",
    "memory_repo.related",
    "memory_repo.past_time",
    "memory_repo.live_revisions",
    "memory_repo.finders",
    "handlers.namespace_inventory",
    "handlers.namespace_worklist",
    "handlers.memory_curation",
    "handlers.memory_query",
    "handlers.memory_ops",
    "handlers.memory_for_file",
    "handlers.memory_proposals",
    "memory_proposals",
    "memory_inspect",
    "memory_list_score",
    "memory_list_instruction_filters",
    "curator_status",
    "scope_decisions.reads",
    "served_excerpts",
    "review_queue",
    "undecided_pr_decisions",
    "deep_evidence",
    "source_bodies",
)


async def _load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
    return label_for(targets)


@contextmanager
def _narrowed(form: str) -> Iterator[None]:
    """The loader and the scope of a leg driven alone, both under `form`."""
    token, previous = NARROWING.set(form), label_scope._loader
    label_scope.install(_load)
    try:
        yield
    finally:
        label_scope._loader = previous
        NARROWING.reset(token)


def _under_forms(drive: Drive) -> Drive:
    async def narrowed(ch: RecordingCH, c: dict[str, Any]) -> None:
        with _narrowed(c["label"]):
            await drive(ch, c)

    return narrowed


async def _health_and_profile(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.health's scan of the live rows and the profile render: no handler case
    drives either."""
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.api.models_profile import ProfileRenderInput
    from server.memory.app import health
    from server.memory.app.profile import handle_profile_render

    await health._live_rows(
        MemoryHealthInput(org=ORG, namespace=NS), datetime(2026, 1, 1, tzinfo=UTC).date()
    )
    await handle_profile_render(ProfileRenderInput(org=ORG, namespace=NS, agent="bot"))


async def _keys_and_decision_tally(ch: RecordingCH, c: dict[str, Any]) -> None:
    """memory.keys' one read of the namespace and the decision tally per document: the
    cases that drive them under the plain filter drive many reads besides."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory import store as M
    from server.memory.store.document_decisions import decisions_by_document

    await M.live_keys(ORG, NS, scope=WHOLE_NAMESPACE, limit=10, ch=ch)
    await decisions_by_document(ORG, NS, ["docs/a.md"], scope=WHOLE_NAMESPACE, ch=ch)


async def _by_id(ch: RecordingCH, c: dict[str, Any]) -> None:
    """The reads by id that resolve versions with argMax, which select the newest version's
    label columns and test them in the HAVING, and the id resolution of one namespace and
    of every namespace, which selects them to judge each head."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import conflicts, reads

    ids = ["00000000-0000-0000-0000-000000000001"]
    await reads.statuses_by_ids(ORG, NS, ids, scope=WHOLE_NAMESPACE, ch=ch)
    await reads.versions_by_ids(ORG, NS, ids, scope=WHOLE_NAMESPACE, ch=ch)
    await conflicts.ids_in_scope(ch, ORG, NS, ids, WHOLE_NAMESPACE)
    await reads.live_heads(ORG, ids, [NS], strong=True, ch=ch)
    await reads.live_heads(ORG, ids, strong=True, ch=ch)


def cases() -> list[Case]:
    by_name = {c.name: c for c in [*search.cases(), *legs.cases(), *planes.cases()]}
    out = []
    for name in _BASES:
        base = by_name[name]
        out.append(
            Case(
                f"label.{name}",
                base.module,
                _under_forms(base.drive),
                {**base.axes, "label": FORMS},
                base.rows,
            )
        )
    out.append(
        Case(
            "label.health_and_profile",
            "server.memory.app.health",
            _under_forms(_health_and_profile),
            {"label": ("", *FORMS)},
        )
    )
    out.append(
        Case(
            "label.keys_and_decision_tally",
            "server.memory.store.reads",
            _under_forms(_keys_and_decision_tally),
            {"label": FORMS},
        )
    )
    out.append(
        Case("label.by_id", "server.memory.store.reads", _under_forms(_by_id), {"label": FORMS})
    )
    return out
