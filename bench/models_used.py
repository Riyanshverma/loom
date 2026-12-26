"""Every model a benchmark server ran with, as one JSON record beside the results, and the
one-model check a single-model study runs before it starts.

A benchmark number is only true with its instrument: the embedder, the
extraction model, each memory.ask tier and every other per-job model the read
and write paths call. This reads them the way the server does — the settings
loaded from the env file it was started with, plus overrides in the process
environment — and writes the `server/settings/catalog.py` model fields with their
resolved values (an empty one reads "(off)" or "(llm_model: …)" by what the field
means), so the record cannot
drift from what ran.

    LOOM_ENV_FILE=/path/to/.env python -m bench.models_used --out bench/results/models.json

`--check-model M` also exits 2 unless every LLM role of the server runs M (the embedder
and the roles under `--exempt` are recorded, not checked), printing one line per role
that does not, with the env variable to set in the env file and the restart. `--pin-model
M` prints only the `LOOM_<FIELD>=<value>` lines that fix them all, for
`>> "$LOOM_ENV_FILE"`. Both read the env file LOOM_ENV_FILE names and refuse without one.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Fields whose empty value turns the job off rather than handing it to llm_model
# (see their comments in server/settings/catalog.py).
OFF_WHEN_EMPTY = frozenset(
    {
        "llm_fallback_model",
        "memory_ask_synth_model_cheap",
        "memory_ask_mid_model",
        "memory_extract_verify_models",
        "code_search_hyde_model",
        "code_search_concept_expand_model",
        "code_search_pick_model",
        "answer_judge_model",
        "outbound_screen_classifier_model",
    }
)

# Planes the QA bench never calls: their models are recorded, not checked.
EXEMPT_PREFIXES = ("code_", "tracker_", "assistant_")
# Model fields that name no LLM: the embedder (recorded, never checked), its local
# directory, and the price-table name of the assistant's model.
NOT_A_ROLE = frozenset({"embedding_model", "local_embedding_model_dir", "assistant_price_model"})


def snapshot() -> dict[str, str]:
    from server.settings import settings
    from server.settings.catalog import ModelSettings

    out: dict[str, str] = {
        "llm_provider": str(settings.llm_provider),
        "embedding_dim": str(settings.embedding_dim),
        # A default reranker is a model on knowledge.search's read path.
        "knowledge_search_rerank_default": settings.knowledge_search_rerank_default or "(off)",
    }
    for name in ModelSettings.model_fields:
        value = str(getattr(settings, name) or "")
        if not value:
            value = "(off)" if name in OFF_WHEN_EMPTY else f"(llm_model: {settings.llm_model})"
        out[name] = value
    return out


def llm_roles(exempt: tuple[str, ...] = EXEMPT_PREFIXES) -> list[str]:
    """Every ModelSettings field that names an LLM, outside the exempt prefixes. A field
    is a role when `_model` is in its name, so a new model setting is checked by default
    (`memory_ask_synth_model_cheap` too). A study whose agent reaches the code and tracker
    planes passes exempt=("assistant_",)."""
    from server.settings.catalog import ModelSettings

    return [
        name
        for name in ModelSettings.model_fields
        if "_model" in name and name not in NOT_A_ROLE and not name.startswith(exempt)
    ]


def pinned_settings(model: str, *, exempt: tuple[str, ...] = EXEMPT_PREFIXES) -> dict[str, str]:
    """Settings that move every role whose ModelSettings default names another model onto
    `model`. A role whose default is empty stays empty: it is off, or it follows llm_model,
    so pinning it would switch on a feature the product leaves off."""
    from server.settings.catalog import ModelSettings

    fields = ModelSettings.model_fields
    return {
        name: model
        for name in llm_roles(exempt)
        if fields[name].default and fields[name].default != model
    }


def policy_violations(
    snap: dict[str, str], model: str, *, exempt: tuple[str, ...] = EXEMPT_PREFIXES
) -> list[tuple[str, str, str]]:
    """(field, current value, wanted value) for every setting that breaks the one-model
    rule: an LLM role on another model, a Claude model behind another provider, or a
    default reranker."""
    allowed = {model, "(off)", f"(llm_model: {model})"}
    out = []
    if model.startswith("claude") and snap["llm_provider"] != "anthropic":
        out.append(("llm_provider", snap["llm_provider"], "anthropic"))
    for role in llm_roles(exempt):
        value = snap[role]
        values = [v.strip() for v in value.split(",")] if role.endswith("_models") else [value]
        if any(v not in allowed for v in values):
            out.append((role, value, model))
    rerank = snap["knowledge_search_rerank_default"]
    if rerank not in ("(off)", "none"):
        out.append(("knowledge_search_rerank_default", rerank, "none"))
    return out


def env_var(field: str) -> str:
    """The variable that sets `field` (the settings' env_prefix is LOOM_)."""
    return "LOOM_" + field.upper()


def fix_lines(
    violations: list[tuple[str, str, str]],
    model: str,
    env_file: str,
    exempt: tuple[str, ...] = EXEMPT_PREFIXES,
) -> list[str]:
    """One line per violation saying what to set where, then one that fixes them all."""
    out = [
        f"model policy: {field}={current} — every LLM role must be {model}; set "
        f"{env_var(field)}={wanted} in {env_file} and restart the server"
        for field, current, wanted in violations
    ]
    if violations:
        flags = f"--pin-model {model}"
        if exempt != EXEMPT_PREFIXES:
            flags += f" --exempt '{','.join(exempt)}'"
        out.append(
            f"model policy: to fix every role at once: python -m bench.models_used {flags} "
            f">> {env_file}, then restart the server"
        )
    return out


def pin_lines(
    snap: dict[str, str], model: str, *, exempt: tuple[str, ...] = EXEMPT_PREFIXES
) -> list[str]:
    """`LOOM_<FIELD>=<value>` for every violation and every pinned_settings entry, once
    each. Appended to the env file, a later line wins over an earlier one for the key."""
    wanted = {field: value for field, _, value in policy_violations(snap, model, exempt=exempt)}
    for field, value in pinned_settings(model, exempt=exempt).items():
        wanted.setdefault(field, value)
    return [f"{env_var(field)}={value}" for field, value in wanted.items()]


def policy_refusal(model: str) -> str:
    """Why the check cannot run, or "": it needs the server's env file and a priced model."""
    from server.observability.cost_accumulator import is_priced_for

    env_file = os.environ.get("LOOM_ENV_FILE", "")
    if not env_file:
        return (
            "model policy: LOOM_ENV_FILE is not set; point it at the env file the server "
            "was started with"
        )
    if not Path(env_file).is_file():
        return (
            f"model policy: LOOM_ENV_FILE names {env_file}, which is not a file; point it at "
            "the env file the server was started with"
        )
    if not is_priced_for(model, embedding=False):
        return (
            f"model policy: {model} has no price in server/observability/cost_accumulator.py; "
            "pick a priced model"
        )
    return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--out", default="", help="write the record here (default: stdout only)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument(
        "--check-model",
        default="",
        metavar="M",
        help="exit 2, printing how to fix each, unless every LLM role runs M",
    )
    mode.add_argument(
        "--pin-model",
        default="",
        metavar="M",
        help="print only the LOOM_<FIELD>=M lines that move every LLM role onto M",
    )
    ap.add_argument(
        "--exempt",
        default=",".join(EXEMPT_PREFIXES),
        metavar="PREFIXES",
        help="comma list of setting prefixes the check records but does not check "
        f"(default {','.join(EXEMPT_PREFIXES)})",
    )
    args = ap.parse_args(argv)
    exempt = tuple(p.strip() for p in args.exempt.split(",") if p.strip())
    model = args.check_model or args.pin_model
    refusal = policy_refusal(model) if model else ""
    if refusal:
        # --pin-model keeps stdout for env lines only, so `>> env file` appends nothing wrong.
        print(refusal, file=sys.stderr if args.pin_model else sys.stdout)
        return 2
    record = snapshot()
    text = json.dumps(record, indent=1, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    if args.pin_model:
        lines = pin_lines(record, model, exempt=exempt)
        for line in lines:
            print(line)
        print(
            f"model policy: {len(lines)} settings; append them to {os.environ['LOOM_ENV_FILE']} "
            "and restart the server",
            file=sys.stderr,
        )
        return 0
    print(text)
    if not args.check_model:
        return 0
    lines = fix_lines(
        policy_violations(record, model, exempt=exempt), model, os.environ["LOOM_ENV_FILE"], exempt
    )
    for line in lines:
        print(line)
    return 2 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
