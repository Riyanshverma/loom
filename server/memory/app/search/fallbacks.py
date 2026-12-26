"""The recursive fallback on a weak first pass: the iterative judge, bounded by the
shared SearchBudget.

It re-enters through the package's `handle_memory_search`, imported at call
time: the handler imports this module."""

from __future__ import annotations

import logging
from typing import Any

from server.core import cut_deadline
from server.core.errors import VectorInputTooLargeError
from server.llm import endpoint_posture
from server.memory.app.search.context import SearchContext
from server.memory.app.search.evidence import keep_one_hint
from server.memory.app.search.scoring import drop_rerank_trail
from server.memory.app.search.verdict import gate_order
from server.memory.domain.provenance import copied_of
from server.memory.domain.search_types import hit_row_key, hit_sort_key
from server.observability import degradations

log = logging.getLogger(__package__)


def _stored_row(h: Any, namespace: str) -> tuple[Any, str]:
    """The stored row a hit is a copy of. A record hit carries its parent's key and session,
    so its record id keeps two records of one parent apart."""
    return (hit_row_key(h, namespace), str(getattr(h, "source_resource_id", "") or ""))


def merge_retry_rows(hits: list[Any], retry_hits: list[Any], namespace: str) -> list[Any]:
    """`hits`, then each row of the retry pass that is not one of them. Rows are matched by
    stored row (`_stored_row`), not by text: the retry pass served its rows shaped (bodies,
    dates in the text), so the same row reads differently from this pass's copy."""
    seen = {_stored_row(h, namespace) for h in hits}
    out = list(hits)
    for rh in retry_hits:
        if (key := _stored_row(rh, namespace)) not in seen:
            seen.add(key)
            drop_rerank_trail(rh)  # a retry row's rerank trail is on the retry pool's scale
            out.append(rh)
    return out


def _one_hint_on_every_page(
    window: list[Any], tail: list[Any], namespace: str, actual_work: dict[str, Any]
) -> tuple[list[Any], list[Any]]:
    """The window and the parked tail with one vector-leg hint between them, counted by
    stored row: a hint in both is one hint, and every copy of a hint the cap drops goes."""
    seen: set[tuple[Any, str]] = set()
    distinct: list[Any] = []
    for h in window + tail:
        if (row := _stored_row(h, namespace)) not in seen:
            seen.add(row)
            distinct.append(h)
    kept = {id(h) for h in keep_one_hint(distinct, actual_work)}
    gone = {_stored_row(h, namespace) for h in distinct if id(h) not in kept}
    return (
        [h for h in window if _stored_row(h, namespace) not in gone],
        [h for h in tail if _stored_row(h, namespace) not in gone],
    )


async def _maybe_iterative_retry(ctx: SearchContext) -> None:
    """Iterative retrieval gate. Ask the LLM "did we get it?"; if not, run ONE
    follow-up search with its suggested query and merge. Quality-recipe only
    (the default path's abstain / retrieval_confidence already carry the
    signal). Gated on a mid-range top_similarity — strong and weak
    retrievals skip."""
    input = ctx.input
    final_hits = ctx.final_hits
    _iter_top_sim = (1.0 - gate_order(final_hits)[0].distance) if final_hits else 0.0
    if not (
        getattr(input, "recipe", "") == "quality"
        and 0.35 <= _iter_top_sim <= 0.65
        # Chronological intent: the date sort breaks the window's rank ties by date, and
        # this leg re-sorts the merged rows by `hit_sort_key`, which breaks them by distance.
        and not ctx.chronological_intent
        # One level of re-entry: a re-entered pass never retries again.
        and getattr(input, "_pass_depth", 0) == 0
        # An LLM-free read (`_is_llm_free`) buys no LLM-judge latency.
        and not ctx.llm_free
        # The judge's call is paid only when the round it could lead to is affordable: a
        # judge whose "retry" the budget would refuse is an LLM call for nothing.
        and ctx.search_budget.fallback_affordable(
            rounds=1, llm_calls=1, vector_queries=len(ctx.namespaces)
        )
        # Split spend: the judge reserves only its own LLM unit here; the
        # fallback round + vector work is reserved below only on rejection.
        and ctx.search_budget.try_spend_llm(1)
    ):
        return
    from server.memory.app.search import handle_memory_search
    from server.memory.app.search_llm import judge_results_iteratively

    ctx.actual_work["llm_iterative_judge_calls"] = 1
    ctx.search_budget.note_llm_call(1)
    shown = final_hits[:6]
    # Judged by every namespace the excerpts come from, in the searched org, not the
    # request's alone: a hit names its namespace only on a search across namespaces.
    with endpoint_posture.carrying((input.org, h.namespace or input.namespace) for h in shown):
        answered, suggested = await judge_results_iteratively(
            input.query,
            [h.content_excerpt for h in shown],
        )
    if (
        not answered
        and suggested
        and suggested != input.query
        # Round + vector work spent only on rejection (see above).
        and ctx.search_budget.try_spend_fallback(
            rounds=1,
            vector_queries=len(ctx.namespaces),
        )
    ):
        # The log names the composed query's length, not its text: its excerpts may hold
        # a rolling copy's words, which no trace row stores either.
        log.info(
            "memory.search: iterative judge said retrieval didn't answer; retrying with a "
            "query of %d characters",
            len(suggested),
        )
        try:
            # The model wrote the query from the excerpts it was shown and the parent's
            # query: a composed query of their class, copied when any of them is, whose
            # text no trace row or query node stores, since no read tells whether a memory
            # holds a rolling copy's words (`telemetry._query_kept`).
            drawn = [str(getattr(h, "source_class", "") or "") for h in shown]
            if input._query_class:
                drawn.append(input._query_class)
            retry_input = input.model_copy(
                update={
                    "query": suggested,
                    "_pass_depth": 1,
                    "_merged_into_parent": True,
                    "_query_class": copied_of(*drawn) or "derived",
                    "_query_storable": False,
                },
            )
            # Recursion bounded by the budget's remaining wall time so an in-flight retry
            # can't blow past the cascade cap, the cut declared to its reranker's wait.
            retry_out = await cut_deadline.wait_for(
                handle_memory_search(retry_input), ctx.search_budget.remaining_wall_s()
            )
            final_hits = merge_retry_rows(final_hits, retry_out.results, input.namespace)
            if ctx.type_scope is not None and retry_out.type_check is not None:
                ctx.type_scope.add_pass(retry_out.type_check)
            if getattr(input, "quality_filter", False):
                # Each pass kept its own hint, and the first pass's may be parked for the
                # next page: one stored hint is left across the window and the tail.
                final_hits, ctx.page_tail = _one_hint_on_every_page(
                    final_hits, ctx.page_tail, input.namespace, ctx.actual_work
                )
            final_hits.sort(key=hit_sort_key)
            ctx.final_hits = final_hits[: input.top_k]
        except VectorInputTooLargeError:
            raise
        except Exception as e:  # noqa: BLE001 — the first pass's hits answer without the retry's
            degradations.partial("memory.search", "retry_dropped", e)
            log.warning("iterative retrieve retry failed: %s", e)
