"""bench/models_used.py: the one-model policy a single-model bench study checks first.

Most cases check `policy_violations` on a hand-built snapshot. The command-line cases run
`python -m bench.models_used` in a child process, because the settings it checks are read
from LOOM_ENV_FILE when `server.settings` is first imported.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from bench import models_used
from bench.models_used import (
    fix_lines,
    llm_roles,
    pinned_settings,
    policy_violations,
)
from server.llm.job_models import JOBS
from server.settings import catalog

M = "claude-sonnet-5-5"
REPO = Path(__file__).resolve().parents[2]


def _snap(**values: str) -> dict[str, str]:
    """A snapshot where every role follows llm_model, which is M, with `values` on top."""
    snap = {name: f"(llm_model: {M})" for name in catalog.ModelSettings.model_fields}
    snap |= {
        "llm_provider": "anthropic",
        "llm_model": M,
        "embedding_model": "text-embedding-3-large",
        "embedding_dim": "3072",
        "knowledge_search_rerank_default": "(off)",
    }
    return snap | values


def _cli(*args: str, env_file: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
    env["PYTHONPATH"] = str(REPO)
    env["LOOM_ENV_FILE"] = str(env_file)
    return subprocess.run(
        [sys.executable, "-m", "bench.models_used", *args],
        cwd=env_file.parent,
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )


def test_policy_lists_each_violating_role() -> None:
    snap = _snap(
        memory_extract_verify_models="claude-opus-5-5",
        conflict_resolver_model="gpt-6.1-sol",
        session_brief_llm_model="gpt-6-luna",
        retrieval_judge_model="gpt-6.1-sol",
    )
    assert policy_violations(snap, M) == [
        ("memory_extract_verify_models", "claude-opus-5-5", M),
        ("conflict_resolver_model", "gpt-6.1-sol", M),
        ("session_brief_llm_model", "gpt-6-luna", M),
        ("retrieval_judge_model", "gpt-6.1-sol", M),
    ]
    assert policy_violations(_snap(), M) == []


def test_pinned_settings_moves_only_named_defaults() -> None:
    pinned = pinned_settings(M)
    fields = catalog.ModelSettings.model_fields
    assert {
        "memory_extract_verify_models",
        "conflict_resolver_model",
        "retrieval_judge_model",
        "session_brief_llm_model",
    } <= set(pinned)
    assert set(pinned.values()) == {M}
    # A role with an empty default is off or follows llm_model: pinning it would switch it on.
    assert all(fields[name].default not in ("", M) for name in pinned)
    assert "llm_model" not in pinned and "memory_ask_synth_model" not in pinned
    assert not any(name.startswith(models_used.EXEMPT_PREFIXES) for name in pinned)


def test_exempt_prefixes_override() -> None:
    harbor = pinned_settings(M, exempt=("assistant_",))
    assert set(harbor) == set(pinned_settings(M)) | {
        "code_bisect_llm_rerank_model",
        "tracker_dupcheck_rerank_model",
    }
    snap = _snap(code_bisect_llm_rerank_model="gpt-6-luna")
    assert policy_violations(snap, M, exempt=("assistant_",)) == [
        ("code_bisect_llm_rerank_model", "gpt-6-luna", M)
    ]


def test_an_empty_answer_judge_model_is_off_and_never_pinned() -> None:
    """No online answer judge is a judge switched off, never one that runs on llm_model."""
    assert "answer_judge_model" in models_used.OFF_WHEN_EMPTY
    assert "answer_judge_model" in llm_roles()
    assert "answer_judge_model" not in pinned_settings(M)
    assert policy_violations(_snap(answer_judge_model="(off)"), M) == []
    assert policy_violations(_snap(answer_judge_model="gpt-6.1-sol"), M) == [
        ("answer_judge_model", "gpt-6.1-sol", M)
    ]


def test_every_job_an_empty_model_turns_off_records_as_off() -> None:
    """A job whose empty model setting is off (`server.llm.job_models`) is never recorded
    as running on llm_model."""
    assert {job.setting for job in JOBS if job.empty == "off"} <= models_used.OFF_WHEN_EMPTY


def test_llm_model_inherit_is_allowed() -> None:
    assert policy_violations(_snap(memory_ask_synth_model=f"(llm_model: {M})"), M) == []
    assert policy_violations(_snap(memory_ask_synth_model="(llm_model: gpt-6-luna)"), M) == [
        ("memory_ask_synth_model", "(llm_model: gpt-6-luna)", M)
    ]


def test_off_role_is_allowed() -> None:
    assert (
        policy_violations(_snap(llm_fallback_model="(off)", memory_ask_mid_model="(off)"), M) == []
    )


def test_plural_models_field_checks_each_entry() -> None:
    assert policy_violations(_snap(memory_extract_verify_models=f"{M}, {M}"), M) == []
    mixed = f"{M},claude-opus-5-5"
    assert policy_violations(_snap(memory_extract_verify_models=mixed), M) == [
        ("memory_extract_verify_models", mixed, M)
    ]


def test_exempt_prefixes_not_checked() -> None:
    snap = _snap(
        code_bisect_llm_rerank_model="gpt-6-luna",
        tracker_dupcheck_rerank_model="gpt-6-luna",
        assistant_model="gpt-6.1-sol",
    )
    assert policy_violations(snap, M) == []
    assert {field for field, _, _ in policy_violations(snap, M, exempt=())} == {
        "code_bisect_llm_rerank_model",
        "tracker_dupcheck_rerank_model",
        "assistant_model",
    }


def test_embedder_exempt_and_recorded() -> None:
    assert "embedding_model" not in llm_roles(exempt=())
    recorded = models_used.snapshot()
    assert recorded["embedding_model"] and recorded["embedding_dim"]
    assert policy_violations(_snap(embedding_model="gemini-embedding-001"), M) == []


def test_new_model_field_is_checked_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    class WithNewRole(catalog.ModelSettings):
        memory_new_job_model: str = "gpt-6.1-sol"

    monkeypatch.setattr(catalog, "ModelSettings", WithNewRole)
    assert "memory_new_job_model" in llm_roles()
    assert pinned_settings(M)["memory_new_job_model"] == M
    snap = _snap(memory_new_job_model="gpt-6.1-sol")
    assert ("memory_new_job_model", "gpt-6.1-sol", M) in policy_violations(snap, M)


def test_provider_must_be_anthropic_for_claude() -> None:
    assert policy_violations(_snap(llm_provider="openai"), M) == [
        ("llm_provider", "openai", "anthropic")
    ]
    gpt = "gpt-6.1-sol"
    snap = {k: v.replace(M, gpt) for k, v in _snap().items()}
    assert policy_violations(snap | {"llm_provider": "openai"}, gpt) == []


def test_rerank_default_must_be_off() -> None:
    assert policy_violations(_snap(knowledge_search_rerank_default="builtin:cohere"), M) == [
        ("knowledge_search_rerank_default", "builtin:cohere", "none")
    ]
    assert policy_violations(_snap(knowledge_search_rerank_default="none"), M) == []


def test_policy_needs_env_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.delenv("LOOM_ENV_FILE", raising=False)
    assert models_used.main(["--check-model", M]) == 2
    assert capsys.readouterr().out == (
        "model policy: LOOM_ENV_FILE is not set; point it at the env file the server was "
        "started with\n"
    )
    missing = tmp_path / "missing.env"
    monkeypatch.setenv("LOOM_ENV_FILE", str(missing))
    assert models_used.main(["--pin-model", M]) == 2
    out = capsys.readouterr()
    assert out.out == "" and f"LOOM_ENV_FILE names {missing}, which is not a file" in out.err
    (tmp_path / "server.env").write_text("")
    monkeypatch.setenv("LOOM_ENV_FILE", str(tmp_path / "server.env"))
    assert models_used.main(["--check-model", "claude-unpriced-1"]) == 2
    assert "claude-unpriced-1 has no price" in capsys.readouterr().out


def test_check_model_cli_exits_2(tmp_path: Path) -> None:
    env_file = tmp_path / "server.env"
    env_file.write_text("LOOM_LLM_PROVIDER=anthropic\nLOOM_LLM_MODEL=claude-sonnet-5-5\n")
    run = _cli("--check-model", M, env_file=env_file)
    assert run.returncode == 2, run.stderr
    lines = [line for line in run.stdout.splitlines() if line.startswith("model policy:")]
    roles = [line.removeprefix("model policy: ").split("=", 1)[0] for line in lines[:-1]]
    assert set(roles) == set(pinned_settings(M))  # the roles whose default names another model
    assert (
        f"model policy: memory_extract_verify_models=claude-opus-5-5 — every LLM role must be "
        f"{M}; set LOOM_MEMORY_EXTRACT_VERIFY_MODELS={M} in {env_file} and restart the server"
    ) in lines
    assert lines[-1] == (
        f"model policy: to fix every role at once: python -m bench.models_used --pin-model {M} "
        f">> {env_file}, then restart the server"
    )


def test_policy_lines_name_env_var_and_restart() -> None:
    violations = [
        ("conflict_resolver_model", "gpt-6.1-sol", M),
        ("llm_provider", "openai", "anthropic"),
    ]
    assert fix_lines(violations, M, "/srv/loom/.env", ("assistant_",)) == [
        f"model policy: conflict_resolver_model=gpt-6.1-sol — every LLM role must be {M}; "
        f"set LOOM_CONFLICT_RESOLVER_MODEL={M} in /srv/loom/.env and restart the server",
        f"model policy: llm_provider=openai — every LLM role must be {M}; "
        "set LOOM_LLM_PROVIDER=anthropic in /srv/loom/.env and restart the server",
        f"model policy: to fix every role at once: python -m bench.models_used --pin-model {M} "
        "--exempt 'assistant_' >> /srv/loom/.env, then restart the server",
    ]
    assert fix_lines([], M, "/srv/loom/.env") == []


def test_pin_model_prints_env_lines(tmp_path: Path) -> None:
    env_file = tmp_path / "server.env"
    env_file.write_text("LOOM_LLM_PROVIDER=openai\nLOOM_CONFLICT_RESOLVER_MODEL=gpt-6.1-sol\n")
    pinned = _cli("--pin-model", M, env_file=env_file)
    assert pinned.returncode == 0, pinned.stderr
    lines = pinned.stdout.splitlines()
    assert lines and all(re.fullmatch(r"LOOM_[A-Z0-9_]+=\S+", line) for line in lines)
    assert len(lines) == len(set(lines))
    assert {"LOOM_LLM_PROVIDER=anthropic", f"LOOM_CONFLICT_RESOLVER_MODEL={M}"} <= set(lines)
    assert pinned.stderr.startswith("model policy:")
    with env_file.open("a") as f:
        f.write(pinned.stdout)
    checked = _cli("--check-model", M, env_file=env_file)
    assert checked.returncode == 0, checked.stdout
    assert "model policy:" not in checked.stdout
