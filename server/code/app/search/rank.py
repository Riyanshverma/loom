"""Fused rows to ranked units: provenance, then every relevance prior in order,
the personal tie-break and the rerank."""

from __future__ import annotations

import logging
from typing import Any

from server.code.app import fan_in as code_fan_in
from server.code.app.search.connectivity import rank_connected
from server.code.app.search.definitions import _held_definitions, _place_definitions
from server.code.app.search.fusion import _extra_via_labels, leg_provenance
from server.code.app.search.preview import preview_source_path
from server.code.app.search.priors import (
    _apply_fusion_signals,
    _apply_kind_prior,
    _apply_outcome_boost,
    _catalogue_penalty,
    _generated_penalty,
    _kind_prior_table,
    _noise_path,
    _prose_penalty,
    _user_tiebreak,
    preview_caller_boost_allowed,
)
from server.code.app.search.rerank import _rerank_plan, _rerank_stage
from server.code.app.search.state import _SearchState
from server.code.app.search.window import _diversify
from server.code.app.spans import code_span, span_attrs
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from server.memory.domain.rerank_names import BUILTIN_PICK
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)


def _preview_leaders(ranked: list[CodeUnit], top_k: int) -> list[CodeUnit]:
    """Only a file's best match can earn a caller boost for its opening."""
    seen: set[str] = set()
    leaders = []
    for unit in ranked:
        if unit.path in seen:
            continue
        seen.add(unit.path)
        if (
            unit.via == "both"
            and 0 < unit.lexical_rank <= top_k
            and 0 < unit.vector_rank <= top_k
            and not _noise_path(unit.path)
            and preview_source_path(unit.path)
        ):
            leaders.append(unit)
    # A boost to the first result alone cannot improve the order.
    if len(leaders) == 1 and leaders[0] is ranked[0]:
        return []
    return leaders


async def _preview_prior(
    repo: CodeRepo,
    org: str,
    ns: str,
    ranked: list[CodeUnit],
    symbol_ids_of: dict[str, list[str]],
    top_k: int,
    cap: float,
) -> str:
    leaders = _preview_leaders(ranked, top_k)
    if not leaders:
        return ""
    with code_span("search.fan_in") as sp:
        count = await code_fan_in.annotate_units(repo, org, ns, leaders, symbol_ids_of)
        span_attrs(sp, results=count)
    if count:
        most = max(u.fan_in for u in leaders)
        for u in leaders:
            if u.fan_in:
                u.score = round(u.score * code_fan_in.prior_factor(u.fan_in, most, cap), 6)
        ranked.sort(key=lambda u: -u.score)
    return f"fan_in={count}(preview_leaders={len(leaders)},prior_cap={cap:g})"


def _fused_units(st: _SearchState, fused: list[tuple[dict[str, Any], float]]) -> list[CodeUnit]:
    lexical_rows, vector_rows, history_rows = st.lexical_rows, st.vector_rows, st.history_rows
    card_rows, concept_rows, hyde_rows = st.card_rows, st.concept_rows, st.hyde_rows
    # Provenance BEFORE anchoring and the fusion priors reorder anything:
    # which leg found each chunk and where that leg ranked it.
    prov = leg_provenance(lexical_rows, vector_rows)
    only = _extra_via_labels(prov, history_rows, card_rows, concept_rows, hyde_rows)
    ranked = []
    for row, score in fused:
        u = unit_from_chunk(row, score=score)
        u.via, u.lexical_rank, u.vector_rank = prov.get(u.unit_id, (only.get(u.unit_id, ""), 0, 0))
        ranked.append(u)
    return ranked


async def _rank_units(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    fused: list[tuple[dict[str, Any], float]],
    *,
    query: str,
    rerank_query: str,
    top_k: int,
    min_fan_in: int,
    sort_by: str,
    kind_prior: str | None,
    connectivity: str,
    path_prefix: str,
    risk_prefetch: Any,
    rerank_endpoint: str,
    user_recent_dirs: list[str] | None,
    preview: bool,
) -> list[CodeUnit]:
    """Turn the fused rows into units and apply the relevance priors in
    order: provenance, fan-in, fusion signals, kind prior, outcome boost, the personal
    tie-break, rerank, and last the named definitions' place (before the rerank when it
    is the listwise pick). A plain preview applies fan-in to file leaders after
    the outcome boost. The priors read `query`, the text the legs searched with; a
    reranker reads `rerank_query`, the query as sent, pasted code included. Their
    explanation parts land on `st`."""
    work, constrained, shape = st.work, st.constrained, st.shape
    history_units = st.history_units
    prose = not constrained and shape != "symbol"
    ranked = _fused_units(st, fused)
    # the named definitions no other leg found: annotated with the pool, placed last
    held = _held_definitions(st.definition_rows, ranked)
    # chunk -> the symbols it defines (a function chunk carries one); the fan-in
    # annotation below maps through it
    symbol_ids_of = {
        str(row.get("chunk_id") or ""): [str(s) for s in (row.get("symbol_ids") or [])]
        for row in (*(row for row, _ in fused), *st.definition_rows)
    }

    # ---- symbol fan-in: the field on every unit, and the inputs to the optional capped
    # prior, the min_fan_in filter and sort_by='fan_in'. One point read on the stats
    # table's ORDER BY; fails open to zeros (dropped from the wire).
    prior_cap = max(float(settings.code_fan_in_prior_cap), 0.0)
    fan_in_explain = ""
    # Previews omit counts and cannot page. Choose a representative per file
    # before looking up callers so a popular helper cannot replace it.
    rerank_plan = _rerank_plan(rerank_endpoint, ranked, work, prose=prose, issue=shape == "issue")
    file_prior = preview and not rerank_plan[0] and connectivity == "off"
    if ranked and not file_prior:
        with code_span("search.fan_in") as sp:
            n_fan_in = await code_fan_in.annotate_units(repo, org, ns, ranked + held, symbol_ids_of)
            span_attrs(sp, results=n_fan_in)
        if n_fan_in:
            fan_in_explain = f"fan_in={n_fan_in}"
        if prior_cap > 0:
            fan_in_explain = (fan_in_explain or "fan_in=0") + f"(prior_cap={prior_cap:g})"

    # ---- fusion rank priors: path-noise penalty, query<->path stem affinity, file
    # coherence. Applied to RRF scores BEFORE the outcome boost so both stay
    # multiplicative-capped priors under relevance; calibration already ran on the raw
    # fusion, so abstention is unaffected.
    fusion_signals = False
    if settings.code_fusion_signals:
        ranked = _apply_fusion_signals(
            ranked,
            query,
            prior_cap=0.0 if file_prior else prior_cap,
            catalogue_penalty=_catalogue_penalty(work, prose=prose),
            prose_penalty=_prose_penalty(eligible=prose),
            generated_penalty=_generated_penalty(eligible=prose),
        )
        fusion_signals = True

    # ---- chunk-kind prior (default `flat`): the implementing
    # unit outranks the header that mentions it. Multiplicative, bounded to [0.6, 1.15],
    # skipped when the query names a file or asks about tests; structural phrasing ("the
    # class that ...") prefers the named kind. Under `functions_first` a long question is
    # ranked functions first, unless the rerank seam below has a reranker to call.
    kind_table = _kind_prior_table(kind_prior)
    kind_explain = ""
    if kind_table is not None:
        ranked, kind_explain = _apply_kind_prior(
            ranked, query, kind_table, reranked=bool(rerank_plan[0])
        )
    if risk_prefetch is not None:  # The path reads run beside what follows
        # with the definitions where they are served, whatever the stages below reorder
        head = _place_definitions(ranked, held, st.definition_rows)
        risk_prefetch.start(_diversify(head, top_k) + history_units)

    # ---- outcome-driven boost (automatic): units that
    # agents actually opened/used rank above units they grep past. Capped
    # multiplicatively so signal can never outrank relevance, decaying with
    # a 14-day half-life so stale popularity fades. Mirrors the memory
    # plane's reinforcement design.
    try:
        signals = await repo.unit_signals(org, ns, [u.unit_id for u in ranked[:100]])
        if signals:
            ranked = _apply_outcome_boost(ranked, signals)
    except Exception as e:  # noqa: BLE001 — ranking signal is best-effort
        degradations.partial("code_index", "outcome_boost_dropped", e)
        logger.debug("outcome boost skipped: %s", e)

    if (
        file_prior
        and fusion_signals
        and prior_cap
        and not st.definition_rows
        and preview_caller_boost_allowed(query, kind_table)
    ):
        fan_in_explain = await _preview_prior(
            repo, org, ns, ranked, symbol_ids_of, top_k, prior_cap
        )

    # ---- personalization tie-break: before the rerank, whose order says nothing
    # about the score gap the tie-break reads
    tiebreak_applied = False
    if user_recent_dirs:
        ranked, tiebreak_applied = _user_tiebreak(ranked, user_recent_dirs)

    # ---- rerank seam: optional cross-encoder pass over the fused head (the
    # request's endpoint: the top 50; the deployment's kind-gated default: its own top;
    # builtin:local scores at most the first 30 of what it is handed) via the rerank
    # service (builtin:openai / builtin:cohere / builtin:local / operator endpoint).
    # Fail-open: any error keeps the fused order. Under a request budget it is skipped or
    # cut at what is left (rerank.py). The named definitions take their place with it.
    ranked = await _rerank_and_place(rerank_plan, rerank_query, ranked, held, st, org=org)

    st.fan_in_explain, st.fusion_signals = fan_in_explain, fusion_signals
    st.kind_explain, st.tiebreak_applied = kind_explain, tiebreak_applied
    if connectivity != "off" and sort_by == "score" and not min_fan_in:
        return await rank_connected(
            repo,
            org,
            ns,
            st,
            ranked,
            symbol_ids_of,
            query=query,
            method=connectivity,
            path_prefix=path_prefix,
        )
    return ranked


async def _rerank_and_place(
    plan: tuple[str, int, int, Any],
    query: str,
    ranked: list[CodeUnit],
    held: list[CodeUnit],
    st: _SearchState,
    *,
    org: str,
) -> list[CodeUnit]:
    """The rerank stage and the named definitions' place. The definitions go in after
    every stage that orders the ranking: the priors and the tie-break decide on a score
    gap, and a definition level with the first unit has none; one a reranker read is
    served after the reranker's first unit too. The listwise pick is the one stage that
    reads them: they are placed before it, as candidates, and its picks are served ahead
    of them."""
    pick = plan[0] == BUILTIN_PICK
    if pick:
        ranked = _place_definitions(ranked, held, st.definition_rows)
    ranked, st.reranked = await _rerank_stage(plan, query, ranked, st.work, st.result, org=org)
    st.picker = plan[3]
    return ranked if pick else _place_definitions(ranked, held, st.definition_rows)
