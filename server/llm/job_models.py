"""Which background jobs do not run because their own model's provider has no key, or, for
the conflict resolver, because its switch stayed off when an LLM was saved in Models & keys.

`collect_problems` (`/v1/health`, `loom doctor`, the dashboard) and the boot log read this
one table, so they name the same jobs in the same words.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Literal

from server.core.llm_provider import KEY_ENV_BY_PROVIDER

_UNSETTLED = (
    "A memory that a later one replaces stays in search beside it, and flagged conflicts "
    "wait for a person."
)


@dataclass(frozen=True)
class Job:
    """One job with a model setting of its own. `effect` says what its user loses while the
    model has no key, and `off` is the assignment that turns the job off."""

    setting: str
    name: str
    effect: str = "It gives no usable result."
    off: str = ""
    # What an empty model setting does: the main model runs the job, or the job is off.
    empty: Literal["main", "off"] = "main"
    # What to know before another model runs a job that retires or drops memories; such a
    # job never gets a small local model as the suggested replacement.
    removes: str = ""
    # False where the main model would be the wrong replacement, so the fix does not name it.
    main_fits: bool = True
    severity: Literal["warn", "info"] = "warn"

    @property
    def switch(self) -> str:
        """The setting `off` assigns, '' for a job its model setting alone turns off."""
        return self.off.partition("=")[0].removeprefix("LOOM_").lower()


@dataclass(frozen=True)
class JobProblem:
    code: str
    severity: Literal["warn", "info"]
    message: str
    fix: str


_RESOLVER: Final = Job(
    "conflict_resolver_model",
    "The conflict resolver",
    f"{_UNSETTLED} Writes of the last {{days}} days are judged, and billed, once it has a "
    "model it can call.",
    off="LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=false",
    removes="It can retire memories, and its confidence limits were set on {default}",
)

JOBS: Final = (
    _RESOLVER,
    Job(
        "memory_extract_verify_models",
        "The durability check on coding sessions",
        "Status reports, plans and other facts that do not last are saved as memories.",
        empty="off",
        removes="It drops facts for good, and its published results are for {default}",
    ),
    Job(
        "memory_link_suggestions_model",
        "The link and kind suggestions job",
        "No suggestion is made.",
        off="LOOM_MEMORY_LINK_SUGGESTIONS_ENABLED=false",
    ),
    Job(
        "retrieval_judge_model",
        "The sampled retrieval judge",
        "No sampled search is scored.",
        off="LOOM_RETRIEVAL_JUDGE_SAMPLE_RATE=0",
        main_fits=False,  # a model that grades its own answers
    ),
    Job(
        "llm_fallback_model",
        "The fallback model",
        "While the main model fails, its calls fail.",
        empty="off",
        main_fits=False,
    ),
    Job(
        "code_bisect_llm_rerank_model",
        "The model ranking in code.bisect_candidates",
        "Candidates keep the order the search gave them.",
        severity="info",
    ),
    Job(
        "tracker_dupcheck_rerank_model",
        "The model ranking in tracker.duplicate_check",
        "The nearest issues keep the order the search gave them.",
        off="LOOM_TRACKER_DUPCHECK_RERANK_ENABLED=false",
        severity="info",
    ),
    Job(
        "code_search_pick_model",
        "The model pick in code.search",
        "Results keep the order the search gave them.",
        empty="off",
        severity="info",
    ),
    Job(
        "code_draft_doc_model",
        "The purpose line of drafted documents",
        "A purpose no docstring or README states is left out.",
    ),
    Job(
        "memory_ask_synth_model",
        "The strong tier of memory.ask",
        "A memory.ask that reaches it and knowledge.synthesize answer PROVIDER_REFUSED.",
    ),
    Job(
        "memory_ask_synth_model_cheap",
        "The cheap tier of memory.ask",
        "The strong tier answers instead.",
        empty="off",
    ),
    Job(
        "memory_ask_mid_model",
        "The mid tier of memory.ask",
        "The strong tier answers instead.",
        empty="off",
    ),
    Job(
        "profile_consolidation_model",
        "The profile fold",
        off="LOOM_PROFILE_CONSOLIDATION_ENABLED=false",
    ),
    Job(
        "structured_profile_model",
        "The structured profile job",
        off="LOOM_STRUCTURED_PROFILE_ENABLED=false",
    ),
    Job(
        "reflection_distill_model",
        "The reflection distiller",
        off="LOOM_REFLECTION_DISTILL_ENABLED=false",
    ),
    Job("code_link_revise_model", "The check of claims whose code changed"),
    Job(
        "code_ask_llm_model",
        "The answer writer of code.ask",
        "code.ask returns the sources it found and writes no answer.",
    ),
    Job("code_search_hyde_model", "The HyDE passage of code.search", empty="off"),
    Job("code_search_concept_expand_model", "The concept expansion of code.search", empty="off"),
    Job(
        "code_summary_model",
        "The writer of code summary cards",
        off="LOOM_CODE_SUMMARY_ENABLED=false",
    ),
    Job(
        "tracker_dupcheck_judge_model",
        "The judge of tracker.duplicate_check",
        off="LOOM_TRACKER_DUPCHECK_JUDGE_ENABLED=false",
    ),
    Job(
        "outbound_screen_classifier_model",
        "The outbound screen's classifier",
        # content.screen runs the screen whatever outbound_screen_enabled says.
        "A content.screen call for an audience wider than its caller that no term or detector "
        "blocks answers screen_unavailable, and while outbound_screen_enabled is on every answer "
        "for a shared audience is withheld.",
        empty="off",
    ),
)

# The other model settings, each with why no entry names it.
NOT_JOBS: Final = {
    "llm_model": "the main model: `llm_key_missing`",
    "session_brief_llm_model": "falls back to the main model, then to a builder with no model",
    "answer_judge_model": "names a judge's fingerprint; no call is made with it",
    "assistant_model": "Ask AI has its own readiness check and problems",
    "assistant_price_model": "a price, not a call",
    "assistant_provider": "as assistant_model",
    "embedding_model": "`embedder_key_missing`",
    "local_embedding_model_dir": "a directory",
    "local_embedding_batch_size": "a size",
    "local_rerankers": "runs on this server with no key",
}


def job_problems(settings: Any, has_key: Callable[[str], bool]) -> list[JobProblem]:
    """The jobs that are on and name only models whose provider has no key, in `JOBS`
    order, after the conflict resolver where its switch was left off. Empty while the main
    model is a fake, `none` or without its own key: that problem comes first, and clearing
    it changes this list."""
    if settings.llm_provider in ("fake", "none") or not has_key(settings.llm_provider):
        return []
    found: list[JobProblem] = []
    # Under a local LLM off is right: the local preset sets it, and a small model is no judge.
    if settings.conflict_resolver_left_off() and settings.llm_provider != "local":
        found.append(_left_off(settings, has_key))
    for job in JOBS:
        models = [
            m for m in (p.strip() for p in str(getattr(settings, job.setting)).split(",")) if m
        ]
        if not models or (job.switch and not getattr(settings, job.switch)):
            continue
        providers = {settings.provider_of(m) for m in models}
        if any(has_key(p) for p in providers):
            continue  # a job that names several models runs on those with a key
        keys = " or ".join(sorted(KEY_ENV_BY_PROVIDER[p] for p in providers))
        one = len(models) == 1
        effect = job.effect.format(days=settings.memory_conflict_resolver_max_owed_age_days)
        message = (
            f"{job.name} is not working: its model{'' if one else 's'} {' and '.join(models)} "
            f"need{'s' if one else ''} {keys}, which is not set. {effect}"
        )
        if job.removes:
            message += f" {_caution(settings, job)}"
        code = f"job_model_key_missing:{job.setting}"
        found.append(JobProblem(code, job.severity, message, _fix(settings, job, keys)))
    return found


def _left_off(settings: Any, has_key: Callable[[str], bool]) -> JobProblem:
    """The conflict resolver off by `Settings.conflict_resolver_left_off`. No write is marked
    while it is, so once on it judges the flagged conflicts and what is written from then."""
    message = (
        "The conflict resolver is off: the server's environment names no real LLM, and one "
        f"saved in Settings → Models & keys does not turn it on. {_UNSETTLED} Turned on, it "
        "judges new writes and the conflicts already flagged, in billed calls."
    )
    fix = (
        "Set LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=true for every server and workers process "
        "and restart them (under Docker, recreate the container), or false to keep it off."
    )
    provider = settings.conflict_resolver_provider()
    if has_key(provider):
        message += " It can retire memories."
    else:
        keys = KEY_ENV_BY_PROVIDER[provider]
        message += f" {_caution(settings, _RESOLVER)}"
        fix += (
            f" On, its model {settings.conflict_resolver_model} also needs {keys}, which is not "
            f"set: {_ways_out(settings, _RESOLVER, keys)}."
        )
    return JobProblem("conflict_resolver_off", "warn", message, fix)


def _caution(settings: Any, job: Job) -> str:
    """What to know before another model runs a job that retires or drops memories."""
    removes = job.removes.format(default=type(settings).model_fields[job.setting].default)
    if settings.llm_provider == "local":
        return f"{removes}: a small local model is not a safe judge of that."
    return f"{removes}, so check another model on your own memories first."


def _fix(settings: Any, job: Job, keys: str) -> str:
    """The ways out that work under the configuration in force, then the switch."""
    set_there = settings.dashboard_sets(job.setting)
    if job.removes and settings.llm_provider == "local":
        if set_there:
            return (
                "Blank its models in Settings → Models & keys, under Advanced models per job, "
                f"which turns it off, or add {keys} there."
            )
        off = f"set {job.off}" if job.off else f"set LOOM_{job.setting.upper()} to an empty value"
        return _sentence(f"{off}, as the local preset does, or {_add_key(settings, keys)}.")
    fix = f"{_ways_out(settings, job, keys)}."
    if job.off:
        fix += f" {job.off} turns it off."
    elif job.empty == "off" and not set_there:
        fix += " An empty value turns it off."
    return _sentence(fix)


def _add_key(settings: Any, keys: str) -> str:
    if settings.llm_provider_source() == "dashboard":
        return "add the key in Settings → Models & keys"
    return f"set {keys} for every server and workers process"


def _ways_out(settings: Any, job: Job, keys: str) -> str:
    """Add the key, or name another model. A configuration saved in Models & keys with an LLM
    serves its own keys and sets most job models, whose variables then have no effect; under
    the environment's, a save there would move every such job to the main model, so the
    variables alone are named."""
    variable = f"LOOM_{job.setting.upper()}"
    if settings.dashboard_sets(job.setting):
        model = (
            "name another model for it there, under Advanced models per job "
            f"({variable} has no effect while that configuration serves)"
        )
    else:
        model = f"set {variable} to a model this server can call"
        if job.main_fits:
            model += f", such as the main model {settings.llm_model}"
    return f"{_add_key(settings, keys)}, or {model}"


def _sentence(text: str) -> str:
    return text[0].upper() + text[1:]
