"""`search`: the routes, the legs, fusion, calibration, ranking, the window, the
page and the cause sentence, in that order."""

from __future__ import annotations

from typing import Any

from server.code.api.models_search import CodeDeliveredRange
from server.code.app.read import PreviewReader
from server.code.app.search import delivery, preview_index
from server.code.app.search.calibrate import _calibrate
from server.code.app.search.fusion import _fuse
from server.code.app.search.gather import _gather_legs
from server.code.app.search.preview import _MAX_FILES, set_preview_intent
from server.code.app.search.priors import _is_long, asks_for_docs, asks_for_tests
from server.code.app.search.rank import _rank_units
from server.code.app.search.rerank import _cause_stage
from server.code.app.search.routes import _route_before_legs
from server.code.app.search.serve import _explain_score, _serve_page, _serve_unfused
from server.code.app.search.state import CodeSearchResult, _model_name, _SearchState
from server.code.app.search.vector import _resolve_vector_arm
from server.code.app.search.window import _order_window
from server.code.app.search_legs import resolve_deadline_ms
from server.code.domain import deadline as code_deadline
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.index import query_trim
from server.code.domain.search_scope import SearchScope
from server.code.store.index import CodeRepo
from server.llm import endpoint_posture
from server.settings import settings


def _search_text(query: str, report: str, work: dict[str, int]) -> str:
    """The text the routes, the legs and the priors read for `query`: the query, or
    under `code_search_report_prose` the prose of a long report
    (`query_trim.search_text`). The prose is read only when it asks for tests and for
    documentation as the query does: a caller reads what a search asked for from the
    query it sent, and keeps the tests and the documents of the answer by it. `work`
    receives the query's lexeme count when the prose is read."""
    if not settings.code_search_report_prose:
        return query
    lead = query_trim.search_text(query, report, settings.code_search_query_max_tokens)
    if lead is query or _asks(lead) != _asks(query):
        return query
    work["query_as_sent_tokens_in"] = len(code_tokens(query))
    return lead


def _asks(text: str) -> tuple[bool, bool]:
    """Whether `text` asks for tests, and for documentation."""
    return asks_for_tests(text), asks_for_docs(text)


def _uses_preview_index(st: _SearchState, bodies: str, vector_model: str) -> bool:
    return (
        settings.storage == "chdb"
        and bodies == "preview"
        and st.run_lexical
        and not st.constrained
        and st.result.budget is None
        and not st.result.path_prefix
        and not vector_model
        and st.model == settings.embedding_model
    )


async def search(
    repo: CodeRepo,
    org: str,
    ns: str,
    *,
    query: str,
    # The source report for the definition leg, prose and cause. Defaults to the query.
    report: str = "",
    top_k: int = 5,
    token_budget: int = 0,
    path_prefix: str = "",
    # Drop seen units between fusion and diversification.
    exclude_unit_ids: list[str] | None = None,
    user_recent_dirs: list[str] | None = None,
    focus_paths: list[str] | None = None,
    delivered_ranges: list[CodeDeliveredRange] | None = None,
    rerank_endpoint: str = "",
    embedder: Any = None,
    abstain_threshold: float = 0.30,
    noise_floor: float = 0.22,
    # The upper end of the embedder's cosine scale for retrieval confidence.
    confident_similarity: float = 0.62,
    extra_terms: list[str] | None = None,
    bodies: str = "auto",
    min_fan_in: int = 0,
    sort_by: str = "score",
    scope: SearchScope | None = None,
    pattern_max_files: int | None = None,
    kind_prior: str | None = None,
    connectivity: str = "off",
    legs: str | None = None,
    track_path: str = "",
    pr_leg_before: Any = None,
    embedding_model: str = "",
    vector_model: str = "",
    vector_shortlist: int | None = None,
    llm_legs: str | None = None,
    deadline_ms: int | None = None,
    # The risk annotation's path reads, started on the ranked head
    risk_prefetch: Any = None,
    # The request's budget, started by the handler; else one from `deadline_ms`
    budget: code_deadline.Budget | None = None,
    preview_reader: PreviewReader | None = None,
) -> CodeSearchResult:
    # A model override selects its own ORDER BY range within the namespace.
    model = embedding_model or _model_name(embedder)
    result = CodeSearchResult(
        preview_reader=preview_reader,
        path_prefix=path_prefix,
        budget=budget or code_deadline.start(resolve_deadline_ms(deadline_ms)),
    )
    # Only the vector leg can use a second model from the deployment's allowlist.
    vec_embedder, shortlist_n, default_vm = _resolve_vector_arm(
        vector_model,
        vector_shortlist,
        embedder,
        scope,
    )
    work = {"lexical_queries": 0, "vector_queries": 0, "symbol_queries": 0, "embedding_calls": 0}
    result.retrieval_work = work
    # Definitions and the cause read the full report. Reranking and preview
    # delegation need the original question even when the legs search its prose.
    as_sent, asked = report or query, query
    query = _search_text(query, report, work)
    st = await _route_before_legs(
        repo,
        org,
        ns,
        query=query,
        model=model,
        scope=scope,
        result=result,
        work=work,
        legs=legs,
        extra_terms=extra_terms,
        path_prefix=path_prefix,
        pattern_max_files=pattern_max_files,
        abstain_threshold=abstain_threshold,
        exclude_unit_ids=exclude_unit_ids,
        top_k=top_k,
        token_budget=token_budget,
        bodies=bodies,
    )
    if st is None:
        return result
    # ---- route 2: hybrid ----------------------------------------------------
    if _uses_preview_index(st, bodies, vector_model):
        repo = await preview_index.prepare(repo, org, ns, model)
    plain = not (focus_paths or delivered_ranges or user_recent_dirs or exclude_unit_ids)
    preview = bodies == "preview" and sort_by == "score" and not min_fan_in and plain
    await _gather_legs(
        repo,
        org,
        ns,
        st,
        query=query,
        report=as_sent,
        long_report=query_trim.pastes_block(report) and _is_long(code_tokens(query)),
        embedder=embedder,
        vec_embedder=vec_embedder,
        shortlist_n=shortlist_n,
        run_lexical=st.run_lexical,
        run_vector=st.run_vector,
        path_prefix=path_prefix,
        extra_terms=extra_terms,
        pr_leg_before=pr_leg_before,
        llm_legs=llm_legs,
        location_mode=bodies if rerank_endpoint == "none" and not track_path else "",
        preview_request=(asked, report) if preview and top_k > _MAX_FILES else None,
    )
    fused, fusion_kind = _fuse(st)
    if not fused:
        await _serve_unfused(
            repo,
            org,
            ns,
            st,
            top_k=top_k,
            bodies=bodies,
            abstain_threshold=abstain_threshold,
            token_budget=token_budget,
            track_path=track_path,
            embedder=embedder,
        )
        return result

    legs_agree = _calibrate(
        st,
        fused,
        run_vector=st.run_vector,
        noise_floor=noise_floor,
        abstain_threshold=abstain_threshold,
        confident_similarity=confident_similarity,
    )
    # Judge each namespace's code under its own endpoint policy, even in a fan-out.
    with endpoint_posture.carrying([(org, ns)]):
        ranked = await _rank_units(
            repo,
            org,
            ns,
            st,
            fused,
            query=query,
            rerank_query=asked,
            top_k=top_k,
            min_fan_in=min_fan_in,
            sort_by=sort_by,
            kind_prior=kind_prior,
            connectivity=connectivity,
            path_prefix=path_prefix,
            risk_prefetch=risk_prefetch,
            rerank_endpoint=rerank_endpoint,
            user_recent_dirs=user_recent_dirs,
            preview=preview and not track_path,
        )
        ranked = await _order_window(
            repo,
            org,
            ns,
            st,
            ranked,
            query=query,
            top_k=top_k,
            path_prefix=path_prefix,
            sort_by=sort_by,
            min_fan_in=min_fan_in,
            exclude_unit_ids=exclude_unit_ids,
            focus_paths=focus_paths,
            delivered_ranges=(
                delivered_ranges if delivered_ranges and delivery.eligible(asked, report) else None
            ),
        )
        if preview:
            set_preview_intent(st, asked, report, extra_terms, kind_prior, connectivity)
        section_tokens = await _serve_page(
            repo,
            org,
            ns,
            st,
            ranked,
            top_k=top_k,
            token_budget=token_budget,
            bodies=bodies,
            track_path=track_path,
            embedder=embedder,
        )
        # Explain only the picks the page kept.
        await _cause_stage(as_sent, ranked, st)
    _explain_score(
        st,
        fusion_kind=fusion_kind,
        legs_mode=st.legs_mode,
        legs_agree=legs_agree,
        section_tokens=section_tokens,
        vector_model=vector_model,
        default_vm=default_vm,
        vec_embedder=vec_embedder,
        shortlist_n=shortlist_n,
    )
    return result
