"""The jobs `/v1/health`, `loom doctor` and the boot log name when their own model has no
key (`server.llm.job_models`), and the ways out each one offers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from server.insights.api.models_provider_setup import ProviderSetupInput
from server.insights.app import provider_runtime as runtime
from server.insights.domain.provider_setup import llm_setup_settings
from server.llm.client import provider_key_missing
from server.llm.job_models import JOBS, NOT_JOBS, JobProblem, job_problems
from server.settings import Settings
from server.settings.catalog import ModelSettings

RESOLVER = "job_model_key_missing:conflict_resolver_model"
VERIFIER = "job_model_key_missing:memory_extract_verify_models"
BISECT = "job_model_key_missing:code_bisect_llm_rerank_model"
DUPCHECK = "job_model_key_missing:tracker_dupcheck_rerank_model"
LEFT_OFF = "conflict_resolver_off"

RESOLVER_MESSAGE = (
    "The conflict resolver is not working: its model gpt-6.1-sol needs OPENAI_API_KEY, which "
    "is not set. A memory that a later one replaces stays in search beside it, and flagged "
    "conflicts wait for a person. Writes of the last 30 days are judged, and billed, once it "
    "has a model it can call. It can retire memories, and its confidence limits were set on "
    "gpt-6.1-sol, so check another model on your own memories first."
)
RESOLVER_SWITCH_OFF = "LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=false turns it off."
LEFT_OFF_MESSAGE = (
    "The conflict resolver is off: the server's environment names no real LLM, and one saved "
    "in Settings → Models & keys does not turn it on. A memory that a later one replaces "
    "stays in search beside it, and flagged conflicts wait for a person. Turned on, it judges "
    "new writes and the conflicts already flagged, in billed calls. It can retire memories"
)
LEFT_OFF_FIX = (
    "Set LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=true for every server and workers process and "
    "restart them (under Docker, recreate the container), or false to keep it off."
)
VERIFIER_MESSAGE = (
    "The durability check on coding sessions is not working: its model claude-opus-5-5 needs "
    "ANTHROPIC_API_KEY, which is not set. Status reports, plans and other facts that do not "
    "last are saved as memories. It drops facts for good, and its published results are for "
    "claude-opus-5-5"
)
CHECK_FIRST = ", so check another model on your own memories first."
NOT_A_LOCAL_JUDGE = ": a small local model is not a safe judge of that."

# The two environments that name no real LLM: the stock `fake`, and one that names none.
NO_REAL_LLM = pytest.mark.parametrize("environment", [{"llm_provider": "fake"}, {}])


def _environment(keys: tuple[str, ...] = (), **settings: Any) -> list[JobProblem]:
    """The problems of a server whose environment sets `settings` and the keys of `keys`."""
    return job_problems(
        Settings(_env_file=None, **settings),
        lambda provider: provider not in ("openai", "anthropic") or provider in keys,
    )


def _graded(settings: Settings) -> list[JobProblem]:
    """The problems of `settings` under the keys installed in this process."""
    return job_problems(settings, lambda provider: not provider_key_missing(provider))


def _named(found: list[JobProblem]) -> dict[str, str]:
    return {p.code: p.severity for p in found}


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Settings]:
    """Settings a server loads from `environment`, once it has applied a configuration saved
    in Models & keys: an LLM of `provider` with the keys of `keys`, or with no `provider` an
    embedder alone."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def _saved(provider: str = "", keys: tuple[str, ...] = (), **environment: Any) -> Settings:
        loaded = Settings(_env_file=None, **environment)
        monkeypatch.setattr(runtime, "settings", loaded)
        monkeypatch.setattr(runtime, "_environment_settings", None)
        setup: dict[str, Any] = {
            "embedding": {"provider": "local", "model": "local"},
            "keys": dict.fromkeys(keys, "saved-key"),
        }
        models = {"anthropic": "claude-haiku-4-5", "openai": "gpt-6-luna", "local": "small"}
        if provider:
            setup["llm"] = {"provider": provider, "model": models[provider]}
        if provider == "local":
            setup["llm"]["base_url"] = "http://127.0.0.1:8080/v1"
        runtime.apply_configuration(ProviderSetupInput.model_validate(setup))
        return loaded

    return _saved


def test_every_model_setting_is_a_job_or_says_why_it_is_none() -> None:
    """A new model setting fails here until it says what its user loses without its key."""
    named = [*(job.setting for job in JOBS), *NOT_JOBS]
    assert sorted(named) == sorted(ModelSettings.model_fields)
    assert {job.switch for job in JOBS if job.switch} <= Settings.model_fields.keys()


@pytest.mark.parametrize(
    ("settings", "keys", "named"),
    [
        (
            {"llm_provider": "anthropic"},
            ("anthropic",),
            {RESOLVER: "warn", BISECT: "info", DUPCHECK: "info"},
        ),
        ({"llm_provider": "openai"}, ("openai",), {VERIFIER: "warn"}),
        (
            {"llm_provider": "bedrock", "llm_model": "bedrock:model"},
            (),
            {RESOLVER: "warn", VERIFIER: "warn", BISECT: "info", DUPCHECK: "info"},
        ),
        (
            {"llm_provider": "local"},
            (),
            {RESOLVER: "warn", VERIFIER: "warn", BISECT: "info", DUPCHECK: "info"},
        ),
        ({"llm_provider": "openai"}, ("openai", "anthropic"), {}),
        ({"llm_provider": "fake"}, ("openai",), {}),
        ({"llm_provider": "none"}, (), {}),
        # The main model's own missing key comes first: `llm_key_missing`.
        ({"llm_provider": "openai"}, (), {}),
    ],
)
def test_each_install_names_the_jobs_its_keys_leave_out(
    settings: dict[str, Any], keys: tuple[str, ...], named: dict[str, str]
) -> None:
    assert _named(_environment(keys, **settings)) == named


def test_the_local_preset_leaves_no_job_without_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.cli import local_llm_preset

    for name, value in local_llm_preset.lite_preset().items():
        monkeypatch.setenv(name, value)
    assert _environment() == []


@pytest.mark.parametrize(
    ("settings", "code"),
    [
        ({"memory_conflict_resolver_enabled": False}, RESOLVER),
        ({"tracker_dupcheck_rerank_enabled": False}, DUPCHECK),
        ({"code_bisect_llm_rerank_model": ""}, BISECT),
    ],
)
def test_a_job_turned_off_or_left_to_the_main_model_is_not_listed(
    settings: dict[str, Any], code: str
) -> None:
    anthropic = {"llm_provider": "anthropic"}
    assert code in _named(_environment(("anthropic",), **anthropic))
    assert code not in _named(_environment(("anthropic",), **anthropic, **settings))


def test_a_job_is_listed_only_while_it_is_on_and_names_a_provider() -> None:
    def named(**settings: Any) -> dict[str, str]:
        return _named(_environment(("anthropic",), llm_provider="anthropic", **settings))

    judge = "job_model_key_missing:retrieval_judge_model"
    assert judge not in named(retrieval_judge_sample_rate=0)
    assert named(retrieval_judge_sample_rate=0.1)[judge] == "warn"
    # The nearest file cards expand the query: no model is named.
    expand = "job_model_key_missing:code_search_concept_expand_model"
    assert expand not in named(code_search_concept_expand_model="cards:3")
    assert named(code_search_concept_expand_model="gpt-6-luna")[expand] == "warn"


def test_a_job_of_several_models_is_listed_only_when_none_has_a_key() -> None:
    two = {"llm_provider": "openai", "memory_extract_verify_models": "claude-a, claude-b"}
    [found] = _environment(("openai",), **two)
    assert "its models claude-a and claude-b need ANTHROPIC_API_KEY, which is not set" in (
        found.message
    )
    one_runs = {**two, "memory_extract_verify_models": "claude-a, gpt-6-luna"}
    assert _environment(("openai",), **one_runs) == []


def test_a_model_that_answers_calls_says_what_its_callers_get_without_its_key() -> None:
    models = {
        "llm_fallback_model": "While the main model fails, its calls fail.",
        "memory_ask_synth_model": (
            "A memory.ask that reaches it and knowledge.synthesize answer PROVIDER_REFUSED."
        ),
        "memory_ask_synth_model_cheap": "The strong tier answers instead.",
        "memory_ask_mid_model": "The strong tier answers instead.",
        "code_ask_llm_model": "code.ask returns the sources it found and writes no answer.",
        # Named with the outbound screen off too: content.screen runs it either way.
        "outbound_screen_classifier_model": (
            "A content.screen call for an audience wider than its caller that no term or "
            "detector blocks answers screen_unavailable, and while outbound_screen_enabled is on "
            "every answer for a shared audience is withheld."
        ),
    }
    found = _environment(("anthropic",), llm_provider="anthropic", **dict.fromkeys(models, "gpt-5"))
    said = {p.code.partition(":")[2]: p.message for p in found}
    for setting, effect in models.items():
        assert said[setting].endswith(
            f"its model gpt-5 needs OPENAI_API_KEY, which is not set. {effect}"
        )


def test_the_environment_forms_name_the_key_the_variable_and_the_switch() -> None:
    resolver = _environment(("anthropic",), llm_provider="anthropic")[0]
    assert resolver.message == RESOLVER_MESSAGE
    assert resolver.fix == (
        "Set OPENAI_API_KEY for every server and workers process, or set "
        "LOOM_CONFLICT_RESOLVER_MODEL to a model this server can call, such as the main model "
        f"claude-sonnet-5-5. {RESOLVER_SWITCH_OFF}"
    )
    [verifier] = _environment(("openai",), llm_provider="openai")
    assert verifier.message == VERIFIER_MESSAGE + CHECK_FIRST
    assert verifier.fix == (
        "Set ANTHROPIC_API_KEY for every server and workers process, or set "
        "LOOM_MEMORY_EXTRACT_VERIFY_MODELS to a model this server can call, such as the main "
        "model gpt-6-luna. An empty value turns it off."
    )
    # A key saved there also replaces the environment's per-job models.
    for provider, model in (("anthropic", ""), ("openai", ""), ("bedrock", "bedrock:model")):
        for problem in _environment((provider,), llm_provider=provider, llm_model=model):
            assert "Models & keys" not in problem.fix


def test_under_a_local_llm_the_jobs_that_remove_memories_are_turned_off_not_moved() -> None:
    resolver, verifier, *_ = _environment(llm_provider="local", llm_model="small")
    assert resolver.message == RESOLVER_MESSAGE.replace(CHECK_FIRST, NOT_A_LOCAL_JUDGE)
    assert resolver.fix == (
        "Set LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=false, as the local preset does, or set "
        "OPENAI_API_KEY for every server and workers process."
    )
    assert verifier.message == VERIFIER_MESSAGE + NOT_A_LOCAL_JUDGE
    assert verifier.fix == (
        "Set LOOM_MEMORY_EXTRACT_VERIFY_MODELS to an empty value, as the local preset does, or "
        "set ANTHROPIC_API_KEY for every server and workers process."
    )
    assert "small" not in resolver.fix + verifier.fix


@NO_REAL_LLM
def test_an_llm_saved_over_no_real_one_names_the_resolver_it_leaves_off(
    saved: Callable[..., Settings], environment: dict[str, Any]
) -> None:
    for provider in ("openai", "anthropic"):
        both = _graded(saved(provider, ("openai", "anthropic"), **environment))
        assert _named(both) == {LEFT_OFF: "warn"}
        assert (both[0].message, both[0].fix) == (f"{LEFT_OFF_MESSAGE}.", LEFT_OFF_FIX)
    [openai] = _graded(saved("openai", ("openai",), **environment))
    assert openai == both[0]
    [anthropic] = _graded(saved("anthropic", ("anthropic",), **environment))
    assert anthropic.code == LEFT_OFF
    assert anthropic.message == (
        f"{LEFT_OFF_MESSAGE}, and its confidence limits were set on gpt-6.1-sol{CHECK_FIRST}"
    )
    assert anthropic.fix == (
        f"{LEFT_OFF_FIX} On, its model gpt-6.1-sol also needs OPENAI_API_KEY, which is not set: "
        "add the key in Settings → Models & keys, or set LOOM_CONFLICT_RESOLVER_MODEL to a "
        "model this server can call, such as the main model claude-haiku-4-5."
    )


@NO_REAL_LLM
def test_the_resolvers_switch_set_by_hand_is_never_named_left_off(
    saved: Callable[..., Settings], environment: dict[str, Any]
) -> None:
    off = {**environment, "memory_conflict_resolver_enabled": False}
    on = {**environment, "memory_conflict_resolver_enabled": True}
    assert _graded(saved("anthropic", ("anthropic",), **off)) == []
    assert _named(_graded(saved("anthropic", ("anthropic",), **on))) == {RESOLVER: "warn"}
    assert _graded(saved("openai", ("openai",), **on)) == []


@NO_REAL_LLM
def test_a_local_llm_an_embedder_alone_and_a_reset_name_nothing_over_no_real_llm(
    saved: Callable[..., Settings], environment: dict[str, Any]
) -> None:
    # A local LLM is no judge for the resolver, an OpenAI key saved for the embedder or not.
    assert _graded(saved("local", ("openai",), **environment)) == []
    assert _graded(saved(keys=("openai",), **environment)) == []
    reset = saved("anthropic", ("anthropic",), **environment)
    assert _named(_graded(reset)) == {LEFT_OFF: "warn"}
    runtime.apply_environment_configuration()
    assert _graded(reset) == []


def test_over_none_a_saved_llm_turns_the_resolver_on_and_names_its_missing_key(
    saved: Callable[..., Settings],
) -> None:
    [resolver] = _graded(saved("anthropic", ("anthropic",), llm_provider="none"))
    assert (resolver.code, resolver.severity) == (RESOLVER, "warn")
    assert resolver.message == RESOLVER_MESSAGE
    assert resolver.fix == (
        "Add the key in Settings → Models & keys, or set LOOM_CONFLICT_RESOLVER_MODEL to a "
        "model this server can call, such as the main model claude-haiku-4-5. "
        f"{RESOLVER_SWITCH_OFF}"
    )
    assert _graded(saved("openai", ("openai",), llm_provider="none")) == []


def test_a_saved_llm_sets_the_models_its_fixes_name_the_form_for(
    apply_saved_configuration: Callable[..., None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    settings = runtime.settings
    sets = llm_setup_settings("", "", {}, [])
    embedding = {"provider": "openai", "model": "text-embedding-3-large"}
    apply_saved_configuration(embedding, {"openai": "saved-key"})
    assert settings.memory_extract_verify_models == settings.llm_model
    assert VERIFIER not in _named(_graded(settings))
    assert all(settings.dashboard_sets(name) for name in sets)
    assert not settings.dashboard_sets("conflict_resolver_model")

    settings.memory_extract_verify_models = "claude-opus-5-5"
    settings.code_ask_llm_model = "claude-opus-5-5"
    fixes = {p.code: p.fix for p in _graded(settings)}
    form = (
        "Add the key in Settings → Models & keys, or name another model for it there, under "
        "Advanced models per job ({} has no effect while that configuration serves)."
    )
    assert fixes[VERIFIER] == form.format("LOOM_MEMORY_EXTRACT_VERIFY_MODELS")
    assert fixes["job_model_key_missing:code_ask_llm_model"] == form.format(
        "LOOM_CODE_ASK_LLM_MODEL"
    )

    runtime.apply_environment_configuration()
    assert not any(settings.dashboard_sets(name) for name in sets)


def test_a_local_llm_saved_there_offers_to_blank_the_durability_checks_models(
    saved: Callable[..., Settings],
) -> None:
    settings = saved("local", llm_provider="none", conflict_resolver_model="small")
    assert _graded(settings) == []  # the form leaves the check off
    settings.memory_extract_verify_models = "claude-opus-5-5"
    [verifier] = _graded(settings)
    assert verifier.fix == (
        "Blank its models in Settings → Models & keys, under Advanced models per job, which "
        "turns it off, or add ANTHROPIC_API_KEY there."
    )
