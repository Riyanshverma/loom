"""Read surface against per-system tools: the replay's pre-registered plan and its check.

The replay asks whether an agent answers as well, and for less, through Loom's read tools
as through the per-system tools it calls today. Its arms:

* `a0`: the per-system tools as deployed, served from recordings;
* `a5`: `a0` with the client's best techniques where the cohort records them: tool search
  over at most five main tools, a parallel-call instruction and a programmatic reduce path;
* `b`: the cohort's recorded Loom listing plus the per-system write and lookup tools it
  keeps, with the same techniques;
* `aa`: `b` again on a sample of the items, to measure the noise band;
* `b_rank`, `b_table`, `b_evidence`, `b_snippet`, `b_fanout`, `b_decision_fields`: `b`
  with one lever of the read surface off (`agent_arms.ABLATIONS`): lexical ranking only,
  table replies, the minimal answer fields, whole records instead of snippets, no
  server-side fan-out, and decision hits without their people fields.

`plan` pins the run before any spend: the items, their strata and the frozen hold-out,
the arms and trials, the margin (it has no default), the judge, the budget against the
high estimate, the goal cohorts the report gives verdicts whatever their spend, and per
cohort the hash of every input the run reads. `check` composes the plan again from its
own arguments and refuses one that was edited, or that this checkout and these inputs no
longer match, before any model call; with `--base-url` it also compares each cohort's
recorded listing with the one its client fetches. A plan is refused whole: every refusal
line prints, and the exit code is 2.

`run` replays the plan against a bench server. It refuses before any model request
unless the plan passes `check` against the server's listings, the server's ledger
records each call's prompt and tool-call ids, and the recordings load; without `--paid`
it stops there, with the estimate. A paid run serves the per-system tools from the
recordings (a request they lack fails, and its trial is a broken run), sends arm B's
Loom calls over MCP under the trial's prompt id, and then proves each arm's treatment
from its request heads, its calls and the server's ledger before any of its numbers
print. Only the proved arms' answers are judged; the run folder's files are the shapes
of `bench/goal_records.py`. An ablation arm's proof also reads each call's ledger row for
its lever (`bench/ablation_proofs.py`), and `prove` proves a finished run again from its
folder.

Items, cohort files, listings and recordings are private inputs kept outside the
repository; `fixtures/read_surface/` holds synthetic ones. A refusal names inputs by
name, hash and count, never by their content.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
import os
import random
import re
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from functools import cached_property
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, Literal

import httpx

from bench._gate import (
    GATE_REPEATS,
    MIN_LINKED_MULTI_HOP,
    GoldProvenance,
    GoldProvenanceError,
    judged_set_size,
    require_people_gold,
)
from bench.ablation_proofs import prove_lever
from bench.agent_arms import (
    ABLATIONS,
    EMPTY_INPUT_SCHEMA,
    Listing,
    McpDispatcher,
    McpError,
    McpSession,
    RecordedDispatcher,
    Recording,
    RecordingError,
    SearchedDispatcher,
    SystemTool,
    anthropic_tools,
    canonical_json,
    claude_code,
    definition_sha256,
    fanout_off_listing,
    listing_diff,
    load_recordings,
)
from bench.agent_loop import (
    CODE_EXECUTION,
    TOOL_SEARCH,
    Dispatcher,
    LoopLimits,
    LoopResult,
    SpendLedger,
    ToolCall,
    ToolOutcome,
    observed_cost_usd,
    run_loop,
    spend_cap,
)
from bench.goal_records import (
    JUDGE_FAILURE,
    PLAN_VERSION,
    RUN_FILES,
    CallTrace,
    CohortPlan,
    Failure,
    Hop,
    LedgerRow,
    Plan,
    Proof,
    Row,
    TrialRecord,
    ledger_count,
    load_plan,
    load_proofs,
    read_jsonl,
    row_lacks,
    write_jsonl,
    write_proofs,
)
from bench.judge_configs import fingerprint_of
from bench.judges import is_claude
from bench.raw_sessions import (
    canonical_bytes,
    plan_sha256,
    seeded_order,
    sha256_text,
    token_claims,
    write_plan,
)
from bench.trace_decompose import (
    COMPONENTS,
    COUNT_TIMEOUT_S,
    Call,
    CohortFile,
    DefinitionCounts,
    Message,
    ToolClass,
    _est,
    decompose_call,
)
from server.core.ch_names import SCHEMA, physical, qualify
from server.core.naming import DECLARED_ID
from server.knowledge.domain import addresses
from server.observability.cost_accumulator import is_priced, turn_cost_usd
from server.observability.judge_trust import TrustThresholds, parse_thresholds, thresholds_from

# The stratum whose questions walk links between items: each item records its link path.
LINKED_STRATUM: Final = "linked_multi_hop"
STRATA: Final = (
    "single_fact",
    "cross_source",
    "live_investigation",
    "precedent",
    "identifier",
    "no_answer",
    LINKED_STRATUM,
)
# A linked question walks 2 to this many links: the upper bound of the setting
# `knowledge_links_traverse_max_hops`, the most hops one links read walks.
MULTI_HOP_MAX: Final = 4
# The provider's dated code-execution tool type a reduce path names (the provider refuses
# any other); the cohort file records it, and nothing else in the code names one.
REDUCE_TOOL_TYPE: Final = re.compile(r"code_execution_[0-9]{8}")
JUDGE_HARNESS: Final = "longmemeval"  # the existing judge the label step grades with
ARMS: Final = ("a0", "a5", "b", "aa", *ABLATIONS)
DEFAULT_ARMS: Final = ("a0", "a5", "b")
# The arms that read through Loom's listing.
LOOM_ARMS: Final = frozenset({"b", "aa", *ABLATIONS})
PROMPT_ARMS: Final = ("a0", "a5", "b")  # one system prompt each; aa and the ablations send b's
FANOUT_ARM: Final = "b_fanout"  # the arm whose listing differs from B's
UNITS: Final = ("turn", "run", "question", "ask")
LISTINGS: Final = ("context", "core+context", "coding+context")
TOOL_KINDS: Final = ("read", "write", "lookup")
# The per-system kinds arm B keeps beside Loom's listing.
RESIDUAL_KINDS: Final = ("write", "lookup")
A5_MAIN_TOOLS_MAX: Final = 5
DEFAULT_HOLD_OUT: Final = 0.3
AA_SHARE: Final = 0.2  # the A/A sample: B again on this share of the items
ITEM_ID_MAX: Final = 64  # so `<run>:<item>:<arm>:<trial>` stays a declared id
# The stratum no label judge grades: its answers are scored by the identifiers they hit.
UNJUDGED_STRATUM: Final = "identifier"
# Planning bounds per request, not measurements: an agent request's prompt, a judge call's
# prompt, and the calibration probes the label step judges (known-correct and as many
# known-wrong).
PROMPT_TOKENS_HIGH: Final = 40_000
JUDGE_TOKENS_HIGH: Final = 4_000
JUDGE_OUTPUT_TOKENS: Final = 10
CALIBRATION_PROBES: Final = 100
# The text every arm's system prompt opens with; `arm_system` adds the arm's own parts.
SYSTEM_PROMPT: Final = (
    "You answer a colleague's question from the systems your tools reach. Find the "
    "evidence with the tools before you answer, and read the sources the answer rests on. "
    "Answer in a few sentences and name the sources you used. If the tools do not hold "
    "the answer, say that you do not know."
)


class PlanInputError(ValueError):
    """An input file the plan cannot read; the message names the file, the item or
    cohort, and the field."""


@dataclass(frozen=True, slots=True)
class LinkStep:
    """One link a linked question walks: from the item at `source`, under the relation
    `relation`, to the item at `target`."""

    source: str
    relation: str
    target: str


@dataclass(frozen=True, slots=True)
class Item:
    id: str  # a declared id of at most ITEM_ID_MAX characters
    cohort: str
    stratum: str  # one of STRATA
    question: str
    cluster: str = ""  # the bootstrap cluster (conversation or source item); "" reads as the id
    hops: int = 1  # links the question walks
    # The gold record: {answer?, nuggets?, evidence[], no_answer, provenance?, by?}, with
    # evidence[] = {namespace, source_uri, revision?, excerpt?, system?}, where `system`
    # names the system whose per-system tools reach it, and `provenance` says whether a
    # person wrote it or verified it. None: the item is not judged.
    gold: Mapping[str, Any] | None = None
    # The links a linked multi-hop question walks, `hops` of them, each starting where
    # the one before ended; empty for every other stratum.
    link_path: tuple[LinkStep, ...] = ()


@dataclass(frozen=True)
class RecordedListing:
    """A Loom listing as a cohort's client fetched it: the server's instructions and its
    MCP descriptors in listing order, before any client prefix."""

    instructions: str
    descriptors: tuple[dict[str, Any], ...]

    @cached_property
    def sha256(self) -> str:
        return definition_sha256(self.descriptors)

    @cached_property
    def tool_hashes(self) -> dict[str, str]:
        """Tool name -> the hash of its definition: what `listing_diff` compares."""
        return {str(d["name"]): definition_sha256([d]) for d in self.descriptors}


@dataclass(frozen=True, slots=True)
class Technique:
    value: Any  # the main tool names, the instruction text or the reduce tool type
    omitted: str = ""  # the reason, when the cohort's client cannot run it


@dataclass(frozen=True, slots=True)
class Cohort:
    name: str
    unit: str  # UNITS
    guarded: bool  # an agent cohort whose read tools B replaces; False for an answer app
    can_split_traffic: bool  # a held-back arm can run after cutover
    listing: str  # LISTINGS
    endpoint_query: str  # how the cohort's client mounts Loom, such as "toolset=context"
    headers: dict[str, str]  # the client's own headers
    tool_prefix: str  # how the client names Loom's tools to the model ("" for none)
    recorded: RecordedListing  # arm B's listing, as the cohort's client fetched it
    cutover_config: str  # the consumer configuration the cutover mounts (named in refusals)
    cutover: RecordedListing
    per_system: tuple[SystemTool, ...]
    residual: tuple[str, ...]  # the per-system write and lookup tools B keeps
    corpus_namespace: str
    surface_text: str  # the per-system tool-surface description of a0 and a5
    # arm (one of PROMPT_ARMS) -> a text that arm's system prompt ends with; aa and the
    # ablation arms read b's
    arm_text: Mapping[str, str]
    tool_search: Technique | None  # Technique(main tool names), or omitted; None: not recorded
    instruction: Technique | None  # Technique(parallel-call instruction text), or omitted
    reduce: Technique | None  # Technique(reduce tool type), or omitted
    recordings: Path

    def technique(self, name: str) -> Any:
        """A recorded technique's value; None when it is omitted or not recorded."""
        t: Technique | None = getattr(self, name)
        return None if t is None or t.omitted else t.value


@dataclass(frozen=True, slots=True)
class LiveListing:
    """One cohort's listing as its client fetched it from a server, or why it could not."""

    base_url: str
    endpoint_query: str
    listing: RecordedListing | None = None
    error: str = ""


# ---------------------------------------------------------------- inputs


def load_items(path: Path) -> list[Item]:
    """The items file: one JSON object a line, `{id, cohort, stratum, question, cluster?,
    hops?, gold?, link_path?}`. The gold record's shape is checked, a linked multi-hop
    item's path against its hops and its gold evidence, and a judged item's provenance
    (`judged_gold`)."""
    lines = _read_text(path, "items").splitlines()
    items: list[Item] = []
    seen: set[str] = set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError as e:
            raise PlanInputError(f"items: line {n}: not JSON") from e
        item = _item(raw, n)
        if item.id in seen:
            raise PlanInputError(f"items: {item.id}: listed twice")
        seen.add(item.id)
        items.append(item)
    judged_gold(items)
    return items


def judged_gold(items: Sequence[Item]) -> GoldProvenance | None:
    """The provenance of the judged items' gold (`require_people_gold`): every item with
    gold outside the stratum no label judge grades; None when no such item has gold.
    Raises PlanInputError for an item whose gold no person wrote or verified."""
    try:
        return require_people_gold(
            {"id": it.id, "gold": it.gold}
            for it in items
            if it.gold is not None and it.stratum != UNJUDGED_STRATUM
        )
    except GoldProvenanceError as e:
        raise PlanInputError(f"items: {str(e).removeprefix('item ')}") from e


def _item(raw: Any, n: int) -> Item:
    if not isinstance(raw, dict):
        raise PlanInputError(f"items: line {n}: not a JSON object")
    for key in ("id", "cohort", "stratum", "question"):
        if not isinstance(raw.get(key), str) or not raw[key]:
            raise PlanInputError(f"items: line {n}: no {key}")
    item_id = raw["id"]
    if raw["stratum"] not in STRATA:
        raise PlanInputError(
            f'items: {item_id}: stratum "{raw["stratum"]}" is not one of {", ".join(STRATA)}'
        )
    hops = raw.get("hops", 1)
    if isinstance(hops, bool) or not isinstance(hops, int) or hops < 1:
        raise PlanInputError(f"items: {item_id}: hops is not a whole number of at least 1")
    gold = raw.get("gold")
    if gold is not None:
        _check_gold(item_id, gold)
    link_path = _link_path(item_id, raw.get("link_path", []))
    if raw["stratum"] == LINKED_STRATUM:
        _check_linked(item_id, hops, link_path, gold)
    elif link_path:
        raise PlanInputError(f"items: {item_id}: only {LINKED_STRATUM} items have a link_path")
    cluster = raw.get("cluster") or ""
    return Item(
        item_id, raw["cohort"], raw["stratum"], raw["question"], str(cluster), hops, gold, link_path
    )


_STEP_KEYS: Final = ("source", "relation", "target")


def _link_path(item_id: str, raw: Any) -> tuple[LinkStep, ...]:
    if not isinstance(raw, list):
        raise PlanInputError(f"items: {item_id}: link_path is not a list of steps")
    steps = []
    for i, step in enumerate(raw):
        values = [step.get(k) for k in _STEP_KEYS] if isinstance(step, dict) else [None]
        if not all(isinstance(v, str) and v for v in values):
            raise PlanInputError(
                f"items: {item_id}: link_path step {i} is not an object with source, relation "
                "and target"
            )
        steps.append(LinkStep(*values))
    return tuple(steps)


def _check_linked(
    item_id: str, hops: int, link_path: Sequence[LinkStep], gold: Mapping[str, Any] | None
) -> None:
    """A linked multi-hop item walks 2 to MULTI_HOP_MAX links, as many as its hops, each
    starting where the one before ended, and it has a gold record whose evidence holds the
    item the last one reaches. Addresses compare in canonical form."""
    if not 2 <= hops <= MULTI_HOP_MAX or len(link_path) != hops:
        raise PlanInputError(
            f"items: {item_id}: stratum {LINKED_STRATUM} needs hops 2 to {MULTI_HOP_MAX} and "
            "a link_path of that many steps"
        )
    ends = [
        (
            _address(item_id, step.source, f"link_path step {i} source"),
            _address(item_id, step.target, f"link_path step {i} target"),
        )
        for i, step in enumerate(link_path)
    ]
    for i, ((_, end), (start, _)) in enumerate(pairwise(ends), 1):
        if start != end:
            raise PlanInputError(
                f"items: {item_id}: link_path step {i} does not start where step {i - 1} ended"
            )
    if gold is None:
        raise PlanInputError(f"items: {item_id}: stratum {LINKED_STRATUM} needs a gold record")
    evidence = {
        _address(item_id, e["source_uri"], f"gold evidence {i} source_uri")
        for i, e in enumerate(gold["evidence"])
    }
    if ends[-1][1] not in evidence:
        raise PlanInputError(
            f"items: {item_id}: gold.evidence does not hold the target of link_path step "
            f"{len(ends) - 1}"
        )


def _address(item_id: str, address: str, where: str) -> str:
    """`address` in canonical form; a refusal names where it sits, never the address."""
    try:
        return addresses.canonical(address)
    except ValueError as e:
        raise PlanInputError(f"items: {item_id}: {where} is not an item address") from e


def _check_gold(item_id: str, gold: Any) -> None:
    if not isinstance(gold, dict):
        raise PlanInputError(f"items: {item_id}: gold is not an object")
    if not (gold.get("answer") or gold.get("nuggets") or gold.get("no_answer") is True):
        raise PlanInputError(f"items: {item_id}: gold has neither answer, nuggets nor no_answer")
    evidence = gold.get("evidence")
    if not isinstance(evidence, list):
        raise PlanInputError(f"items: {item_id}: gold has no evidence list")
    for i, entry in enumerate(evidence):
        uri = entry.get("source_uri") if isinstance(entry, dict) else None
        if not isinstance(uri, str) or not uri:
            raise PlanInputError(f"items: {item_id}: gold evidence {i} has no source_uri")


def load_cohorts(path: Path) -> dict[str, Cohort]:
    """The cohort file, `{"cohorts": {"<name>": {...}}}`; the file paths inside it
    resolve relative to it."""
    raw = _read_json(path, "cohorts")
    cohorts = raw.get("cohorts") if isinstance(raw, dict) else None
    if not isinstance(cohorts, dict) or not cohorts:
        raise PlanInputError(f"cohorts: {path.name} holds no cohorts object")
    return {name: _cohort(name, spec, path.parent) for name, spec in cohorts.items()}


_KIND_WORDS: Final[Mapping[type, str]] = {
    str: "a string",
    bool: "true or false",
    dict: "an object",
    list: "a list",
}


def _field(spec: Mapping[str, Any], key: str, kind: type, where: str, default: Any = None) -> Any:
    value = spec.get(key, default)
    if value is None:
        raise PlanInputError(f"{where}: no {key}")
    if not isinstance(value, kind):
        raise PlanInputError(f"{where}: {key} is not {_KIND_WORDS[kind]}")
    return value


def _one_of(value: str, allowed: Sequence[str], what: str, where: str) -> str:
    if value not in allowed:
        raise PlanInputError(f'{where}: {what} "{value}" is not one of {", ".join(allowed)}')
    return value


def _cohort(name: str, spec: Any, base: Path) -> Cohort:
    where = f"cohorts: {name}"
    if not isinstance(spec, dict):
        raise PlanInputError(f"{where}: not an object")
    client = _field(spec, "client", dict, where)
    headers = _field(client, "headers", dict, f"{where}: client", {})
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
        raise PlanInputError(f"{where}: client headers are not all strings")
    per_system = _per_system(base / _field(spec, "per_system", str, where), where)
    residual = tuple(_field(spec, "residual", list, where, []))
    _check_residual(residual, per_system, where)
    recordings = base / _field(spec, "recordings", str, where)
    if not recordings.is_file():
        raise PlanInputError(f"{where}: recordings {recordings.name} is not a file")
    a5 = _field(spec, "a5", dict, where, {})
    return Cohort(
        name=name,
        unit=_one_of(_field(spec, "unit", str, where), UNITS, "unit", where),
        guarded=_field(spec, "guarded", bool, where),
        can_split_traffic=_field(spec, "can_split_traffic", bool, where),
        listing=_one_of(_field(spec, "listing", str, where), LISTINGS, "listing", where),
        endpoint_query=_field(client, "endpoint_query", str, f"{where}: client"),
        headers=dict(headers),
        tool_prefix=_field(client, "tool_prefix", str, f"{where}: client", ""),
        recorded=_listing(base / _field(spec, "recorded_listing", str, where), where),
        cutover_config=_field(spec, "cutover_config", str, where),
        cutover=_listing(base / _field(spec, "cutover_listing", str, where), where),
        per_system=per_system,
        residual=residual,
        corpus_namespace=_field(spec, "corpus_namespace", str, where),
        surface_text=_field(spec, "surface_text", str, where),
        arm_text=_arm_text(_field(spec, "arm_text", dict, where, {}), where),
        tool_search=_technique(a5, "tool_search", "main_tools", where, _main_tools),
        instruction=_technique(
            a5, "instruction", "path", where, lambda v, at: _read_text(base / _path(v, at), at)
        ),
        reduce=_technique(a5, "reduce", "tool_type", where, _tool_type),
        recordings=recordings,
    )


def _check_residual(residual: Sequence[Any], tools: Sequence[SystemTool], where: str) -> None:
    kinds = {t.name: t.kind for t in tools}
    for name in residual:
        if not isinstance(name, str) or name not in kinds:
            raise PlanInputError(f"{where}: residual tool {name} is not a per-system tool")
        if kinds[name] not in RESIDUAL_KINDS:
            raise PlanInputError(
                f"{where}: residual tool {name} is a read tool; B keeps only write and lookup tools"
            )


def _arm_text(texts: Mapping[str, Any], where: str) -> dict[str, str]:
    """The texts single arms add to their system prompt, keyed by an arm that has its own
    prompt (`PROMPT_ARMS`)."""
    for arm, text in texts.items():
        _one_of(arm, PROMPT_ARMS, "arm_text arm", where)
        if not isinstance(text, str) or not text.strip():
            raise PlanInputError(f"{where}: arm_text {arm} is not a text")
    return dict(texts)


def _technique(
    a5: Mapping[str, Any],
    key: str,
    value_key: str,
    where: str,
    read: Callable[[Any, str], Any],
) -> Technique | None:
    """One A5 technique: absent is None; present, it records its value or the reason
    the cohort's client cannot run it."""
    entry = a5.get(key)
    if entry is None:
        return None
    where = f"{where}: a5 {key}"
    if not isinstance(entry, dict):
        raise PlanInputError(f"{where}: not an object")
    if "omitted" in entry:
        reason = entry["omitted"]
        if not isinstance(reason, str) or not reason.strip():
            raise PlanInputError(f"{where}: omitted with no reason; give the reason")
        return Technique(None, reason.strip())
    if value_key not in entry:
        raise PlanInputError(f"{where}: records neither {value_key} nor the reason it is omitted")
    return Technique(read(entry[value_key], where))


def _main_tools(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PlanInputError(f"{where}: main_tools is not a list of tool names")
    return tuple(value)


def _tool_type(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise PlanInputError(f"{where}: tool_type is not a string")
    return value


def _path(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise PlanInputError(f"{where}: path is not a file name")
    return value


def _read_json(path: Path, where: str) -> Any:
    text = _read_text(path, where)
    try:
        return json.loads(text)
    except ValueError as e:
        raise PlanInputError(f"{where}: {path.name}: not JSON") from e


def _read_text(path: Path, where: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        raise PlanInputError(f"{where}: {path.name}: {e.strerror or e}") from e


def _listing(path: Path, where: str) -> RecordedListing:
    """A listing file: `{instructions, tools: [MCP descriptor, ...]}`."""
    raw = _read_json(path, where)
    tools = raw.get("tools") if isinstance(raw, dict) else None
    if not isinstance(tools, list) or not all(
        isinstance(t, dict) and isinstance(t.get("name"), str) for t in tools
    ):
        raise PlanInputError(f"{where}: {path.name} is not a listing of named tools")
    names = [t["name"] for t in tools]
    if len(set(names)) != len(names):
        raise PlanInputError(f"{where}: {path.name} lists a tool name twice")
    return RecordedListing(str(raw.get("instructions") or ""), tuple(tools))


def _per_system(path: Path, where: str) -> tuple[SystemTool, ...]:
    """The per-system tools file: `{tools: [{system, kind, name, description,
    input_schema}, ...]}`."""
    raw = _read_json(path, where)
    rows = raw.get("tools") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise PlanInputError(f"{where}: {path.name} holds no tools list")
    tools: list[SystemTool] = []
    for i, row in enumerate(rows):
        at = f"{where}: per-system tool {i}"
        if not isinstance(row, dict):
            raise PlanInputError(f"{at}: not an object")
        tool = {
            "name": _field(row, "name", str, at),
            "description": _field(row, "description", str, at, ""),
            "input_schema": _field(row, "input_schema", dict, at, EMPTY_INPUT_SCHEMA),
        }
        kind = _one_of(_field(row, "kind", str, at), TOOL_KINDS, "kind", at)
        tools.append(SystemTool(_field(row, "system", str, at), kind, tool))
    names = [t.name for t in tools]
    if len(set(names)) != len(names):
        raise PlanInputError(f"{where}: {path.name} lists a tool name twice")
    return tuple(tools)


# ---------------------------------------------------------------- the plan


def items_sha256(items: Sequence[Item]) -> str:
    """The hash of the planned items' records, gold records included, in id order."""
    records = [asdict(it) for it in sorted(items, key=lambda it: it.id)]
    return hashlib.sha256(canonical_bytes(records)).hexdigest()


def a5_entry(c: Cohort) -> dict[str, Any]:
    """The cohort's A5 record as the plan holds it: a technique the cohort file does not
    record is left out, an omitted one keeps its reason, and the instruction is held by
    its hash and length, never its text."""
    per_system = [t.name for t in c.per_system]
    forms: dict[str, tuple[Technique | None, Callable[[Any], dict[str, Any]]]] = {
        "tool_search": (
            c.tool_search,
            lambda main: {
                "main_tools": list(main),
                "deferred": [n for n in per_system if n not in main],
            },
        ),
        "instruction": (
            c.instruction,
            lambda text: {"sha256": sha256_text(text), "chars": len(text)},
        ),
        "reduce": (c.reduce, lambda tool_type: {"tool_type": tool_type}),
    }
    return {
        key: {"omitted": t.omitted} if t.omitted else form(t.value)
        for key, (t, form) in forms.items()
        if t is not None
    }


def arm_system(c: Cohort, arm: str) -> str:
    """The system prompt an arm sends: the shared prompt, the tool-surface text (the per-
    system description for a0 and a5, the listing's instructions for b, aa and the
    ablation arms), for every arm but a0 the parallel-call instruction where the cohort
    records it, and the cohort's `arm_text` for the arm, b's for aa and the ablation arms."""
    loom = arm in LOOM_ARMS
    surface = c.recorded.instructions if loom else c.surface_text
    instruction = None if arm == "a0" else c.technique("instruction")
    own = c.arm_text.get("b" if loom else arm)
    return "\n\n".join(part for part in (SYSTEM_PROMPT, surface, instruction, own) if part)


def cohort_entry(c: Cohort) -> dict[str, Any]:
    """A cohort's plan entry: how its client mounts Loom, arm B's tools, the hash of each
    arm's system prompt, and the hash of every input of the cohort the run reads."""
    by_name = {t.name: t for t in c.per_system}
    residual = [by_name[name] for name in c.residual]
    b_tools = [c.tool_prefix + str(d["name"]) for d in c.recorded.descriptors] + list(c.residual)
    # B keeps every A5 technique: behind tool search, only the listing tools the server
    # marks to load upfront are offered, and the rest are loaded on search.
    if c.tool_search is not None and not c.tool_search.omitted:
        tools = anthropic_tools(c.recorded.descriptors, c.tool_prefix)
        upfront = {t["name"] for t in tools if not t.get("defer_loading")}
    else:
        upfront = set(b_tools)
    arm_texts = {arm: sha256_text(text) for arm, text in c.arm_text.items()}
    return {
        "unit": c.unit,
        "listing": c.listing,
        "guarded": c.guarded,
        "can_split_traffic": c.can_split_traffic,
        "client": {
            "endpoint_query": c.endpoint_query,
            "headers": dict(c.headers),
            "tool_prefix": c.tool_prefix,
        },
        "recorded_listing_sha256": c.recorded.sha256,
        "recorded_listing_tools": c.recorded.tool_hashes,
        "instructions_sha256": sha256_text(c.recorded.instructions),
        "cutover_config": c.cutover_config,
        "cutover_listing_sha256": c.cutover.sha256,
        "cutover_listing_tools": c.cutover.tool_hashes,
        "per_system_sha256": hashlib.sha256(
            canonical_bytes([asdict(t) for t in c.per_system])
        ).hexdigest(),
        "per_system_tools": {t.name: {"system": t.system, "kind": t.kind} for t in c.per_system},
        "residual": {t.name: t.kind for t in residual},
        "b_tools": b_tools,
        "b_tools_sha256": definition_sha256([*c.recorded.descriptors, *(t.tool for t in residual)]),
        "b_offered": [n for n in b_tools if n in upfront],
        "b_deferred": [n for n in b_tools if n not in upfront],
        "surface_sha256": sha256_text(c.surface_text),
        # Left out when the cohort gives no arm_text: a plan written without one still checks.
        **({"arm_text_sha256": arm_texts} if arm_texts else {}),
        "recordings_sha256": _file_sha256(c.recordings),
        "corpus_namespace": c.corpus_namespace,
        "a5": a5_entry(c),
        "arm_system_sha256": {arm: sha256_text(arm_system(c, arm)) for arm in PROMPT_ARMS},
        "fanout_off": fanout_entry(c),
    }


def fanout_entry(c: Cohort) -> dict[str, str]:
    """The fan-out arm's listing and tools, hashed as B's are, or why the recorded listing
    cannot drop its server-side fan-out."""
    try:
        setup = arm_setup(c, FANOUT_ARM)
    except ValueError as e:
        return {"refused": str(e)}
    return {"listing_sha256": setup.listing_sha256, "tools_sha256": setup.tools_sha256}


def _file_sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def checkout_values(items: Sequence[Item], cohorts: Mapping[str, Cohort]) -> dict[str, Any]:
    """What this checkout and these input files compute for every hashed plan entry:
    the system prompt, the loop limits, the items, and per cohort its planned items, the
    recorded, cutover and per-system listings, the residual set, B's tools, each arm's
    system prompt, the surface text and each arm's own text, the recordings file and the
    A5 record."""
    limits = LoopLimits()
    units = Counter(it.cohort for it in items)
    return {
        "system_prompt_sha256": sha256_text(SYSTEM_PROMPT),
        "effort": limits.effort,
        "limits": limits.budgets(),
        "items_sha256": items_sha256(items),
        "cohorts": {name: {**cohort_entry(c), "units": units[name]} for name, c in cohorts.items()},
    }


def _share_of(share: float, n: int) -> int:
    """ceil(share · n), exact over the decimal share: 0.3 of 10 is 3, not 4."""
    return math.ceil(Fraction(str(share)) * n)


def estimate_usd(
    model: str,
    judge_model: str,
    *,
    runs: int,
    judged_runs: int,
    judged_items: int,
    limits: LoopLimits,
) -> tuple[float, float]:
    """Low and high USD of a run: each agent trial at the planning bounds, and one judge
    call per judged trial and per calibration probe. Prices come from the one price
    table (`turn_cost_usd`)."""
    low_trial = turn_cost_usd(
        model, input_tokens=PROMPT_TOKENS_HIGH // 4, output_tokens=limits.max_tokens // 4
    )
    high_trial = limits.model_turns * turn_cost_usd(
        model, input_tokens=PROMPT_TOKENS_HIGH, output_tokens=limits.max_tokens
    )
    judge_call = turn_cost_usd(
        judge_model, input_tokens=JUDGE_TOKENS_HIGH, output_tokens=JUDGE_OUTPUT_TOKENS
    )
    judging = (judged_runs + 2 * min(CALIBRATION_PROBES, judged_items)) * judge_call
    return runs * low_trial + judging, runs * high_trial + judging


def build_plan(
    items: Sequence[Item], cohorts: Mapping[str, Cohort], args: argparse.Namespace
) -> tuple[dict[str, Any], list[str]]:
    """The plan and its refusal lines, in a fixed order; a plan with any line is not
    written."""
    plan = _compose(items, cohorts, args)
    lines = []
    if args.margin_pp is None:
        lines.append(
            "plan: no margin; pass --margin-pp with the margin the claim is tested at, in "
            "points (7, or 5 for the tighter claim); a plan has no default"
        )
    if args.budget is None:
        lines.append("plan: no budget; pass --budget with the run's spend cap in USD")
    return plan, lines + plan_lines(plan, plan["cohorts"])


def _compose(
    items: Sequence[Item], cohorts: Mapping[str, Cohort], args: argparse.Namespace
) -> dict[str, Any]:
    """The plan these inputs and `plan` arguments give, before its refusals."""
    strata = [s for s in STRATA if s in args.strata]
    arms = [a for a in ARMS if a in args.arms]
    planned = [it for it in items if it.stratum in strata and it.cohort in cohorts]
    by_id = {it.id: it for it in planned}
    ids = seeded_order(by_id, args.seed)
    by_stratum = {s: [i for i in ids if by_id[i].stratum == s] for s in strata}
    hold_out = [
        i for s in strata for i in by_stratum[s][: _share_of(args.hold_out, len(by_stratum[s]))]
    ]
    aa_items = ids[: _share_of(AA_SHARE, len(ids))] if "aa" in arms else []
    judged = {i for i in ids if by_id[i].gold is not None}
    paired = len([a for a in arms if a != "aa"])
    low, high = estimate_usd(
        args.model,
        args.judge_model,
        runs=args.trials * (paired * len(ids) + len(aa_items)),
        judged_runs=args.trials * (paired * len(judged) + len(judged.intersection(aa_items))),
        judged_items=len(judged),
        limits=LoopLimits(),
    )
    return {
        "bench": "read_surface",
        "plan_version": PLAN_VERSION,
        "model": args.model,
        "seed": args.seed,
        "items": ids,
        "strata": by_stratum,
        "hold_out_share": args.hold_out,
        "hold_out": hold_out,
        "aa_items": aa_items,
        "arms": arms,
        "trials": args.trials,
        "arm_tags": {},
        "goal_cohorts": sorted(set(args.goal_cohorts or ())),
        "gate": {
            "margin_pp": args.margin_pp,
            "judge_j": args.judge_j,
            "judged_set_min": _judged_set(args.judge_j, args.margin_pp)[0],
            "repeats": args.trials,
            "time_sd_log_ratio": args.time_sd,
            "trust_thresholds": _thresholds_record(args.trust_thresholds),
        },
        "judge": {
            "harness": JUDGE_HARNESS,
            "model": args.judge_model,
            "fingerprint": fingerprint_of(JUDGE_HARNESS, models=(args.judge_model,))
            if args.judge_model
            else "",
            "gold": judged_gold(planned),
        },
        "budget_usd": args.budget,
        "estimate_usd": [round(low, 2), round(high, 2)],
        **checkout_values(planned, cohorts),
    }


def _thresholds_record(t: TrustThresholds | None) -> dict[str, Any] | None:
    """The thresholds as the plan's JSON holds them; None for a plan entry that is not
    one, which then differs from any plan."""
    return None if t is None else {**asdict(t), "cohorts": list(t.cohorts)}


def _planned_thresholds(plan: Mapping[str, Any]) -> TrustThresholds | None:
    entry = (plan.get("gate") or {}).get("trust_thresholds")
    try:
        return thresholds_from(entry) if isinstance(entry, dict) else None
    except ValueError:
        return None


def _judged_set(judge_j: float | None, margin_pp: float | None) -> tuple[int | None, str]:
    """The judged-set size a judge J and a margin need, or the line refusing them (a
    judge below the floor, or a J or margin out of range); (None, "") when the plan
    states no judge J or no margin."""
    if judge_j is None or margin_pp is None:
        return None, ""
    try:
        return judged_set_size(judge_j, margin_pp), ""
    except ValueError as e:
        return None, f"plan: {e}"


def plan_lines(plan: Mapping[str, Any], cutover: Mapping[str, Any]) -> list[str]:
    """The refusals of a plan's own entries, in a fixed order: priced models and a high
    estimate within the spend cap, the item ids, each cohort's arm B listing
    against the listing it mounts at cutover (`cutover`: the cohort entries these inputs
    give), its A5 record, the judge floor, and for a gated plan (one with a judge J) at
    least MIN_LINKED_MULTI_HOP planned linked multi-hop items."""
    gate = plan.get("gate") or {}
    lines = _budget_lines(
        plan["model"], plan["judge"]["model"], plan.get("budget_usd"), plan["estimate_usd"][-1]
    )
    ids = plan.get("items") or []
    lines += [
        f"plan: item {i}: not a declared id of at most {ITEM_ID_MAX} characters"
        for i in ids
        if len(i) > ITEM_ID_MAX or not DECLARED_ID.fullmatch(i)
    ]
    if not ids:
        lines.append("plan: no item of the planned strata names a cohort of the cohort file")
    cohorts: Mapping[str, Any] = plan.get("cohorts") or {}
    lines += [
        f"plan: goal cohort {name} is not a cohort of the cohort file"
        for name in plan.get("goal_cohorts") or ()
        if name not in cohorts
    ]
    for name, entry in cohorts.items():
        if name in cutover:
            lines += cutover_lines(name, entry, cutover[name])
    for name, entry in cohorts.items():
        lines += a5_lines(name, entry.get("a5") or {}, entry.get("per_system_tools") or {})
    if FANOUT_ARM in (plan.get("arms") or ()):
        lines += [
            f"plan: cohort {name}: {FANOUT_ARM} cannot run: {refused}"
            for name, entry in cohorts.items()
            if (refused := (entry.get("fanout_off") or {}).get("refused"))
        ]
    if floor := _judged_set(gate.get("judge_j"), gate.get("margin_pp"))[1]:
        lines.append(floor)
    linked = len((plan.get("strata") or {}).get(LINKED_STRATUM) or ())
    if gate.get("judge_j") is not None and linked < MIN_LINKED_MULTI_HOP:
        lines.append(
            f"plan: a gated plan needs the {LINKED_STRATUM} stratum with at least "
            f"{MIN_LINKED_MULTI_HOP} items; it has {linked}"
        )
    return lines


def _budget_lines(model: str, judge_model: str, budget: float | None, high: float) -> list[str]:
    """Priced models, and a high estimate within the spend cap."""
    unpriced = [
        f"plan: {flag} {name} has no price in server/observability/cost_accumulator.py, so "
        "the estimate cannot bound the spend; pick a priced model"
        for flag, name in (("--model", model), ("--judge-model", judge_model))
        if not is_priced(name)
    ]
    if budget is not None and not unpriced and high > budget:
        return [
            f"plan: the high estimate ${high:,.2f} is above the budget ${budget:,.2f}; "
            "raise --budget or plan fewer items, arms or trials"
        ]
    return unpriced


def cutover_lines(name: str, planned: Mapping[str, Any], now: Mapping[str, Any]) -> list[str]:
    """Arm B's listing (`planned`) against the listing the cohort mounts at cutover
    (`now`): one line naming the cohort and both listings when they differ."""
    recorded = planned.get("recorded_listing_sha256") or ""
    cutover = now.get("cutover_listing_sha256") or ""
    if recorded == cutover:
        return []
    diff = _diff(planned.get("recorded_listing_tools"), now.get("cutover_listing_tools"))
    return [
        f"plan: cohort {name}: arm B's listing {recorded[:12]} differs from the listing the "
        f"cohort mounts at cutover ({now.get('cutover_config')}, {cutover[:12]}): {diff}"
    ]


_A5_TECHNIQUES: Final = (
    # (key, the value it records, what the refusal calls it, what to record)
    (
        "tool_search",
        "main_tools",
        "tool-search configuration",
        f"its main tools (at most {A5_MAIN_TOOLS_MAX})",
    ),
    ("instruction", "sha256", "parallel-call instruction", "the path of its text file"),
    ("reduce", "tool_type", "reduce path", "its tool type"),
)


def a5_lines(name: str, a5: Mapping[str, Any], per_system: Collection[str]) -> list[str]:
    """Refusal lines for an incomplete A5 record: each technique records its value or the
    reason it is omitted, keeps at most A5_MAIN_TOOLS_MAX per-system main tools, and a
    reduce path names a dated code-execution tool type."""
    lines = []
    for key, value_key, what, record in _A5_TECHNIQUES:
        entry = a5.get(key) or {}
        if entry.get(value_key) is None and not str(entry.get("omitted") or "").strip():
            lines.append(
                f"plan: cohort {name}: A5 records no {what}; record {record} in the cohort "
                "file, or name it omitted with a reason"
            )
    main = (a5.get("tool_search") or {}).get("main_tools") or []
    if len(main) > A5_MAIN_TOOLS_MAX:
        lines.append(
            f"plan: cohort {name}: A5 keeps {len(main)} main tools; at most {A5_MAIN_TOOLS_MAX}"
        )
    lines += [
        f"plan: cohort {name}: A5 main tool {t} is not one of the cohort's per-system tools"
        for t in main
        if t not in per_system
    ]
    tool_type = (a5.get("reduce") or {}).get("tool_type")
    if tool_type is not None and not REDUCE_TOOL_TYPE.fullmatch(str(tool_type)):
        lines.append(
            f"plan: cohort {name}: A5 reduce path names tool type {tool_type}, not a dated "
            "code-execution tool type; record the provider's type or name the reduce path "
            "omitted with a reason"
        )
    return lines


def _diff(planned: Mapping[str, str] | None, live: Mapping[str, str] | None) -> str:
    """`listing_diff` of two per-tool hash maps; equal maps under different hashes are
    the same tools in another order."""
    return listing_diff(planned or {}, live or {}) or "the same tools in another order"


# ---------------------------------------------------------------- the check

# Flags a plan holds: the value each takes from the plan. `check` refuses a given one
# whose value differs from the plan's.
READ_SURFACE_FLAGS: Final[dict[str, Callable[[Mapping[str, Any]], Any]]] = {
    "--model": lambda p: p.get("model"),
    "--arms": lambda p: p.get("arms"),
    "--strata": lambda p: sorted(p.get("strata") or {}),
    "--trials": lambda p: p.get("trials"),
    "--margin-pp": lambda p: (p.get("gate") or {}).get("margin_pp"),
    "--hold-out": lambda p: p.get("hold_out_share"),
    "--budget": lambda p: p.get("budget_usd"),
    "--seed": lambda p: p.get("seed"),
    "--judge-model": lambda p: (p.get("judge") or {}).get("model"),
}
# The other `plan` flags: the value each takes from the plan.
_PLAN_ONLY_FLAGS: Final[dict[str, Callable[[Mapping[str, Any]], Any]]] = {
    "--judge-j": lambda p: (p.get("gate") or {}).get("judge_j"),
    "--time-sd": lambda p: (p.get("gate") or {}).get("time_sd_log_ratio"),
    "--goal-cohorts": lambda p: p.get("goal_cohorts"),
    "--trust-thresholds": _planned_thresholds,
}
# Per-tool maps a cohort entry carries beside the hash they detail: compared through
# that hash, and read for the moved tools a refusal names.
_TOOL_MAPS: Final = {
    "recorded_listing_sha256": "recorded_listing_tools",
    "cutover_listing_sha256": "cutover_listing_tools",
}
_DETAIL_ENTRIES: Final = frozenset({*_TOOL_MAPS.values(), "per_system_tools"})


def check(
    plan: Mapping[str, Any],
    given: Mapping[str, Any],
    items: Sequence[Item],
    cohorts: Mapping[str, Cohort],
    live: Mapping[str, LiveListing] | None = None,
) -> list[str]:
    """Refusal lines; [] is a plan this checkout may run. `given` holds the plan flags
    the command line set, `items` and `cohorts` the input files, and `live` each cohort's
    listing as its client fetched it. The plan is composed again from its own arguments
    over the items it lists, and every entry must come out the same; the refusals of
    `plan` then apply to the plan's own entries."""
    if plan.get("plan_version") != PLAN_VERSION:
        return [
            f"plan: the plan's version is {plan.get('plan_version')}, not {PLAN_VERSION}; "
            "write it again at this checkout"
        ]
    listed = set(plan.get("items") or [])
    rebuilt = _compose([it for it in items if it.id in listed], cohorts, _plan_arguments(plan))
    lines = []
    if (plan.get("gate") or {}).get("margin_pp") is None:
        lines.append("plan: the plan states no margin; write it again with --margin-pp")
    if plan.get("budget_usd") is None:
        lines.append("plan: the plan states no budget; write it again with --budget")
    lines += _flag_lines(plan, given)
    lines += _rebuilt_lines(plan, rebuilt)
    planned: Mapping[str, Any] = plan.get("cohorts") or {}
    for name, entry in planned.items():
        lines += _composition_lines(name, entry)
    lines += plan_lines(plan, rebuilt["cohorts"])
    if live is not None:
        lines += _live_lines(planned, live)
    return lines


def _plan_arguments(plan: Mapping[str, Any]) -> argparse.Namespace:
    """The `plan` arguments a plan was written with, read back from it."""
    flags = {**READ_SURFACE_FLAGS, **_PLAN_ONLY_FLAGS}
    return argparse.Namespace(**{_dest(flag): read(plan) for flag, read in flags.items()})


def _dest(flag: str) -> str:
    """The argument a flag sets: `--judge-model` sets `judge_model`."""
    return flag.removeprefix("--").replace("-", "_")


def _flag_lines(plan: Mapping[str, Any], given: Mapping[str, Any]) -> list[str]:
    lines = []
    for flag, value in given.items():
        planned = READ_SURFACE_FLAGS[flag](plan)
        if _flag_value(value) != _flag_value(planned):
            lines.append(
                f"plan: {flag} {_flag_text(value)} differs from the plan "
                f"({_flag_text(planned)}); drop the flag, the plan sets it"
            )
    return lines


def _flag_value(value: Any) -> Any:
    if isinstance(value, list | tuple):
        return sorted(map(str, value))
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return value


def _flag_text(value: Any) -> str:
    if isinstance(value, list | tuple):
        return ",".join(map(str, value))
    if isinstance(value, float):
        return f"{value:g}"
    return "none" if value is None else str(value)


def _moved(entry: str, diff: str = "") -> str:
    shown = f" ({diff})" if diff else ""
    return (
        f"plan: {entry} at this checkout differs from the plan's{shown}; the plan was "
        "edited, or the prompt, limits, prices, items, cohort file, listings, recordings or "
        "A5 record changed since it was written; write the plan again at this checkout"
    )


def _rebuilt_lines(plan: Mapping[str, Any], rebuilt: Mapping[str, Any]) -> list[str]:
    """A line for each entry the plan holds otherwise than `rebuilt`, the plan composed
    again at this checkout; a listing entry names the tools that moved."""
    lines = [
        _moved(key) for key, value in rebuilt.items() if key != "cohorts" and plan.get(key) != value
    ]
    planned: Mapping[str, Any] = plan.get("cohorts") or {}
    now: Mapping[str, Any] = rebuilt["cohorts"]
    for name in [*planned, *(n for n in now if n not in planned)]:
        p, c = planned.get(name), now.get(name)
        if p is None or c is None:
            lines.append(_moved(f"cohort {name}"))
            continue
        for key, value in c.items():
            if key in _DETAIL_ENTRIES or p.get(key) == value:
                continue
            tools = _TOOL_MAPS.get(key)
            lines.append(
                _moved(f"cohort {name} {key}", _diff(p.get(tools), c[tools]) if tools else "")
            )
    return lines


def _composition_lines(name: str, entry: Mapping[str, Any]) -> list[str]:
    """Arm B's tools recomputed from the plan's own entries: the recorded listing under
    the client's prefix, and the residual per-system write and lookup tools."""
    prefix = (entry.get("client") or {}).get("tool_prefix") or ""
    kinds = entry.get("per_system_tools") or {}
    allowed = {prefix + n for n in entry.get("recorded_listing_tools") or {}} | {
        n for n in entry.get("residual") or {} if (kinds.get(n) or {}).get("kind") in RESIDUAL_KINDS
    }
    b_tools = set(entry.get("b_tools") or [])
    listed = b_tools | set(entry.get("b_offered") or []) | set(entry.get("b_deferred") or [])
    lines = []
    if beyond := sorted(listed - allowed):
        lines.append(
            f"plan: cohort {name}: arm B lists {', '.join(beyond)} beyond the cohort's "
            "recorded listing and its residual writes"
        )
    if missing := sorted(allowed - b_tools):
        lines.append(
            f"plan: cohort {name}: arm B leaves out {', '.join(missing)} of the cohort's "
            "recorded listing and its residual writes"
        )
    return lines


def _live_lines(planned: Mapping[str, Any], live: Mapping[str, LiveListing]) -> list[str]:
    lines = []
    for name, entry in planned.items():
        fetched = live.get(name)
        if fetched is None or fetched.listing is None:
            error = fetched.error if fetched is not None else "not fetched"
            lines.append(f"plan: cohort {name}: listing fetch failed: {error}")
            continue
        recorded = entry.get("recorded_listing_sha256") or ""
        sha = fetched.listing.sha256
        if sha != recorded:
            diff = _diff(entry.get("recorded_listing_tools"), fetched.listing.tool_hashes)
            lines.append(
                f"plan: cohort {name}: the listing {fetched.base_url} serves on "
                f"{fetched.endpoint_query or '(no query)'} ({sha[:12]}) differs from the "
                f"plan's recorded listing ({recorded[:12]}): {diff}"
            )
    return lines


async def fetch_listings(
    plan: Mapping[str, Any], base_url: str, token: str, *, client: httpx.AsyncClient
) -> dict[str, LiveListing]:
    """Each planned cohort's listing as its client fetches it: the cohort's endpoint
    query and headers, `initialize`, then every page of `tools/list`. A fetch that fails
    keeps its error, so the check refuses: no proof runs without the listing."""
    fetched: dict[str, LiveListing] = {}
    for name, entry in (plan.get("cohorts") or {}).items():
        mount = entry.get("client") or {}
        query = str(mount.get("endpoint_query") or "")
        session = McpSession(
            client,
            base_url,
            token,
            name="read-surface",
            endpoint_query=query,
            headers=mount.get("headers") or {},
        )
        try:
            instructions = await session.open()
            listing = RecordedListing(instructions, tuple(await session.list_tools()))
        except (httpx.HTTPError, McpError, ValueError) as e:
            fetched[name] = LiveListing(base_url, query, error=_error_text(e))
            continue
        finally:
            await session.close()
        fetched[name] = LiveListing(base_url, query, listing)
    return fetched


def _error_text(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code} from {e.request.url.path}"
    first = str(e).splitlines()[0] if str(e) else ""
    return f"{type(e).__name__}: {first}" if first else type(e).__name__


# ---------------------------------------------------------------- the arms


@dataclass(frozen=True, slots=True)
class ArmSetup:
    """What one arm of one cohort sends: its system prompt, its first request's tools, the
    tools a tool search loads, and the reduce path's tool type ("" for none)."""

    system: str
    tools: list[dict[str, Any]]
    deferred: list[dict[str, Any]]
    reduce_tool_type: str
    listing_sha256: str  # definition_sha256 of the Loom listing offered; "" for a0 and a5
    tools_sha256: str  # definition_sha256 of every tool offered or loadable, unprefixed

    @property
    def definitions(self) -> dict[str, dict[str, Any]]:
        """Tool name -> the definition a request sends under it."""
        code = (
            [{"type": self.reduce_tool_type, "name": CODE_EXECUTION}]
            if self.reduce_tool_type
            else []
        )
        return {str(t["name"]): t for t in (*self.tools, *self.deferred, *code)}


def arm_setup(c: Cohort, arm: str) -> ArmSetup:
    """The arm as the plan pins it. `a0` offers every per-system tool. `a5` adds the
    client's techniques where the cohort records them: behind tool search only the main
    tools are offered and the rest load on search, the parallel-call instruction joins
    the system prompt, and with a reduce path the tools may be called from the model's
    code. `b`, `aa` and the ablation arms offer the recorded Loom listing plus the
    residual tools, with the same techniques: behind tool search only the tools the
    server loads upfront. `b_fanout` offers the listing without server-side fan-out
    (`fanout_off_listing`), which raises ValueError when the listing has none."""
    searched = arm != "a0" and c.technique("tool_search") is not None
    reduce = "" if arm == "a0" else c.technique("reduce") or ""
    if arm in LOOM_ARMS:
        descriptors = c.recorded.descriptors
        if arm == FANOUT_ARM:
            descriptors = tuple(fanout_off_listing(descriptors))
        listing = anthropic_tools(descriptors, c.tool_prefix)
        by_name = {t.name: t for t in c.per_system}
        tools = [*listing, *({**by_name[n].tool, "defer_loading": True} for n in c.residual)]
        listing_sha256 = definition_sha256(_unprefixed(listing, c.tool_prefix))
        tools_sha256 = definition_sha256(_unprefixed(tools, c.tool_prefix))
    else:
        main = c.technique("tool_search") if searched else None
        tools = [
            t.tool if main is None or t.name in main else {**t.tool, "defer_loading": True}
            for t in c.per_system
        ]
        listing_sha256, tools_sha256 = "", definition_sha256(tools)
    if reduce:
        tools = [{**t, "allowed_callers": ["direct", reduce]} for t in tools]
    if searched:
        found = Listing(tools)
        offered, deferred = found.offered(), found.deferred()
    else:
        offered = [{k: v for k, v in t.items() if k != "defer_loading"} for t in tools]
        deferred = []
    return ArmSetup(arm_system(c, arm), offered, deferred, reduce, listing_sha256, tools_sha256)


def _unprefixed(tools: Sequence[Mapping[str, Any]], prefix: str) -> list[dict[str, Any]]:
    return [{**t, "name": str(t["name"]).removeprefix(prefix)} for t in tools]


def client_tools() -> frozenset[str]:
    """The names a client adds beside an arm's tools: its tool search, the placeholder
    that keeps deferred loading on, and the code-execution tool of a reduce path."""
    return frozenset(
        {TOOL_SEARCH, claude_code()["request"]["placeholder_tool"]["name"], CODE_EXECUTION}
    )


def planned_first(cohort: CohortPlan, arm: str) -> frozenset[str]:
    """The tool names an arm's first request offers, read from the plan."""
    searched = arm != "a0" and cohort.a5.main_tools is not None
    if arm in LOOM_ARMS:
        names = set(cohort.b_offered)
    elif searched:
        names = set(cohort.a5.main_tools or ())
    else:
        names = set(cohort.per_system)
    if searched:
        names |= client_tools() - {CODE_EXECUTION}
    if arm != "a0" and cohort.a5.reduce_tool_type is not None:
        names.add(CODE_EXECUTION)
    return frozenset(names)


class RoutedDispatcher:
    """Arm B: the listing's tools go to Loom over MCP, the residual per-system tools to
    their recordings, and anything else is an unknown tool."""

    def __init__(
        self,
        loom: Dispatcher,
        recorded: Dispatcher,
        *,
        listing: Collection[str],
        residual: Collection[str],
        prefix: str,
    ) -> None:
        self.loom = loom
        self.recorded = recorded
        self.listing = frozenset(listing)  # the model's names, prefixed
        self.residual = frozenset(residual)
        self.prefix = prefix

    async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
        if name in self.listing:
            return await self.loom.call(name.removeprefix(self.prefix), args, call_id=call_id)
        if name in self.residual:
            return await self.recorded.call(name, args, call_id=call_id)
        return ToolOutcome(f"Unknown tool: {name}", is_error=True)


# ---------------------------------------------------------------- the run

# A paid run's ledger proofs read the bench server's own request ledger. Its rows land
# after an asynchronous flush, so the run waits for them: a planning bound, not a setting.
LEDGER_POLL_S: Final = 5.0
LEDGER_SETTLE_S: Final = 120.0
LEDGER_LOOKBACK_S: Final = 60  # the ledger read starts this long before the run did
# A live query row's count of the statements or requests its calls sent upstream.
UPSTREAM_CALLS: Final = "out_upstream_calls"
FAILURES_KEPT: Final = 20
FAILURES_PRINTED: Final = 5
# The label judge's prompt for an answer drawn from several sources, and the explanation
# its abstention prompt reads for a question the sources do not answer.
JUDGE_QUESTION_TYPE: Final = "multi-session"
NO_ANSWER_EXPLANATION: Final = "The sources this agent reads do not hold the answer."
LEDGER_COLUMNS_SQL: Final = (
    "SELECT count() FROM system.columns WHERE database = {db:String} AND table = 'agent_events' "
    "AND name IN ('prompt_id', 'tool_call_id')"
)
# Every namespace of the org: a row outside the corpus namespace fails its call's proof
# with its namespace, rather than reading as missing.
LEDGER_SQL: Final = """
SELECT toString(ts, 'UTC') AS ts_text, request_id, prompt_id, tool_call_id, operation, namespace,
       success, error_code, toFloat64(upstream_cost_usd) AS upstream_cost_usd, args
FROM loom.agent_events
WHERE org = {org:String}
  AND ts >= {since:DateTime64(3, 'UTC')}
  AND startsWith(prompt_id, {run_prefix:String})
  AND kind = 'request'
ORDER BY ts, request_id
LIMIT {cap:UInt32}
"""
# The ops whose `sources` argument names the systems a Loom search reads.
SEARCH_OPS: Final = frozenset({"search.query"})


def open_clickhouse() -> Any:
    """The bench server's ClickHouse, from the server settings (`LOOM_CH_*`,
    `LOOM_ENV_FILE`): the run's one ledger reader."""
    import clickhouse_connect

    from server.settings import settings

    return clickhouse_connect.get_client(
        host=settings.ch_host,
        port=settings.ch_port,
        username=settings.ch_user,
        password=settings.ch_password,
        database=settings.ch_database,
        secure=settings.ch_port == 8443 if settings.ch_secure is None else settings.ch_secure,
    )


def ledger_check(connect: Callable[[], Any]) -> tuple[Any, list[str]]:
    """(the ClickHouse client, []), or (None, refusal lines) with the client closed: the
    Loom proofs need a ledger that records each call's prompt and tool-call ids, so a run
    without one refuses before it spends."""
    ch = None
    try:
        ch = connect()
        found = ch.query(LEDGER_COLUMNS_SQL, parameters={"db": physical(SCHEMA)}).result_rows
        if found[0][0] == 2:
            return ch, []
        line = (
            "run: the bench server's ledger has no prompt_id and tool_call_id columns; run "
            "against a build that records them"
        )
    except Exception as e:  # noqa: BLE001 — any client or network failure refuses the run
        line = "run: ledger proofs read the bench server's ClickHouse; set LOOM_CH_* to it: "
        line += _error_text(e)
    if ch is not None:
        ch.close()
    return None, [line]


def ledger_rows(ch: Any, *, org: str, since: datetime, run_id: str, cap: int) -> list[LedgerRow]:
    """The run's ledger rows: every request row under the run's prompt ids, at most `cap`."""
    result = ch.query(
        qualify(LEDGER_SQL),
        parameters={
            "org": org,
            "since": since.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "run_prefix": f"{run_id}:",
            "cap": cap,
        },
    )
    return [
        LedgerRow(
            ts=str(r["ts_text"]).replace(" ", "T") + "Z",
            request_id=str(r["request_id"]),
            prompt_id=str(r["prompt_id"]),
            tool_call_id=str(r["tool_call_id"]),
            operation=str(r["operation"]),
            namespace=str(r["namespace"]),
            success=bool(r["success"]),
            error_code=str(r["error_code"]),
            upstream_cost_usd=float(r["upstream_cost_usd"]),
            args={str(k): str(v) for k, v in (r["args"] or {}).items()},
        )
        for r in result.named_results()
    ]


async def await_ledger(
    read: Callable[[], Sequence[LedgerRow]],
    expected: int,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[LedgerRow]:
    """`read` every LEDGER_POLL_S until it holds `expected` rows, or until LEDGER_SETTLE_S
    has passed: a call whose row never lands then fails its proof."""
    deadline = clock() + LEDGER_SETTLE_S
    while True:
        rows = list(read())
        if len(rows) >= expected or clock() >= deadline:
            return rows
        await sleep(LEDGER_POLL_S)


@dataclass
class Trial:
    """One trial in memory: its record, and what the run's files leave out of it (the
    answer, the call texts and arguments, the definitions sent)."""

    item: Item
    record: TrialRecord
    result: LoopResult
    setup: ArmSetup


@dataclass
class _Run:
    run_id: str
    model: str
    cohorts: Mapping[str, Cohort]
    recorded: Mapping[str, RecordedDispatcher]  # one per cohort: it holds nothing per trial
    sessions: Mapping[str, McpSession]  # one per cohort with a Loom arm
    plain: httpx.AsyncClient  # a0: the agent's requests with no client technique
    techniques: httpx.AsyncClient  # with the client's beta headers (tool search, code calls)
    model_sem: asyncio.Semaphore
    limits: LoopLimits
    transcripts: Path


async def run_trial(run: _Run, item: Item, arm: str, trial: int) -> Trial:
    """One loop of one arm on one item. A Loom call declares the trial's prompt id and its
    tool_use id; the transcript goes to the run folder."""
    c = run.cohorts[item.cohort]
    setup = arm_setup(c, arm)
    prompt_id = f"{run.run_id}:{item.id}:{arm}:{trial}"
    listing = {c.tool_prefix + str(d["name"]) for d in c.recorded.descriptors}
    dispatcher: Dispatcher = run.recorded[c.name]
    if arm in LOOM_ARMS:
        meta = {
            "prompt_id": prompt_id,
            "benchmark_run_id": run.run_id,
            "benchmark_case_id": item.id,
            "benchmark_variant": arm,
        }
        loom = McpDispatcher(
            run.sessions[c.name],
            namespace=c.corpus_namespace,
            meta=meta,
            ablation=ABLATIONS.get(arm),
        )
        dispatcher = RoutedDispatcher(
            loom, dispatcher, listing=listing, residual=c.residual, prefix=c.tool_prefix
        )
    if any(t["name"] == TOOL_SEARCH for t in setup.tools):
        dispatcher = SearchedDispatcher(dispatcher, setup.deferred)
    start = time.perf_counter()
    result = await run_loop(
        run.plain if arm == "a0" else run.techniques,
        model=run.model,
        system=setup.system,
        tools=setup.tools,
        first_user=[{"type": "text", "text": item.question}],
        dispatcher=dispatcher,
        limits=run.limits,
        model_sem=run.model_sem,
        reduce_tool_type=setup.reduce_tool_type,
    )
    answer_ms = round((time.perf_counter() - start) * 1000)
    transcript = {"system": setup.system, "messages": result.messages}
    (run.transcripts / f"{prompt_id}.json").write_text(json.dumps(transcript, default=str))
    loom_call = arm in LOOM_ARMS
    record = TrialRecord(
        case_id=item.id,
        cohort=c.name,
        arm=arm,
        trial=trial,
        prompt_id=prompt_id,
        answer_sha256=sha256_text(result.answer),
        error=result.error,
        broken=broken_reason(result),
        heads=tuple(result.heads),
        calls=tuple(
            trace
            for call in result.calls
            for trace in call_traces(prompt_id, call, loom_call and call.tool in listing)
        ),
        tool_search_calls=result.tool_search_calls,
        requests=tuple(result.requests),
        model_cost_usd=observed_cost_usd(run.model, result.requests),
        answer_ms=answer_ms,
        listing_sha256=setup.listing_sha256,
        tools_sha256=setup.tools_sha256,
    )
    return Trial(item, record, result, setup)


def call_traces(prompt_id: str, call: ToolCall, loom: bool) -> list[CallTrace]:
    """One call as the run records it, then the page reads the runner made for it
    (`caller` "runner"), which ended within its latency. `loom` marks a call routed to
    Loom, which reached the server unless it was a refused write, a call the fan-out
    guard answered, or failed in transport."""
    trace = call.trace
    first = CallTrace(
        prompt_id=prompt_id,
        tool_call_id=call.call_id,
        tool=call.tool,
        op=call.op,
        caller=call.caller,
        turn=call.turn,
        ended_ms=call.ended_ms,
        latency_ms=call.latency_ms,
        is_error=call.is_error,
        forwarded=loom
        and not trace.get("write_refused")
        and not trace.get("guard_refused")
        and trace.get("error_code") != "transport",
        system=str(trace.get("system") or ""),
        kind=str(trace.get("kind") or ""),
        recording_miss=bool(trace.get("recording_miss")),
        ignored_args=tuple(trace.get("ignored_args") or ()),
        loaded=tuple(trace.get("loaded") or ()),
        guard_refused=bool(trace.get("guard_refused")),
        switch_overrode=tuple(trace.get("switch_overrode") or ()),
        forced_field_refused=bool(trace.get("forced_field_refused")),
        expanded=tuple(trace.get("expanded") or ()),
        truncated=call.truncated,
        fields_removed=int(trace.get("fields_removed") or 0),
    )
    started = call.ended_ms - call.latency_ms
    return [first] + [
        CallTrace(
            prompt_id=prompt_id,
            tool_call_id=page["tool_call_id"],
            tool=page["tool"],
            op=page["op"],
            caller="runner",
            turn=call.turn,
            ended_ms=started + page["end_ms"],
            latency_ms=page["latency_ms"],
            is_error=page["is_error"],
            forwarded=page.get("error_code") != "transport",
            ignored_args=tuple(page.get("ignored_args") or ()),
            forced_field_refused=bool(page.get("forced_field_refused")),
        )
        for page in trace.get("sub_calls") or ()
    ]


# The broken-run reason of a call whose whole records the loop cut to the result cap.
EXPANSION_CUT: Final = "expansion cut by the result cap"


def broken_reason(result: LoopResult) -> str:
    """Why a trial is a broken run ("" for none): a request the recordings lack, a Loom
    call or page read that never reached the server, a whole record the runner could not
    read, whole records the loop cut to its result cap before the model read them, or a
    loop that ended without an answer."""
    miss = next((c.tool for c in result.calls if c.trace.get("recording_miss")), "")
    if miss:
        return f"recording_miss: {miss}"
    traces = [c.trace for c in result.calls]
    traces += [page for t in traces for page in t.get("sub_calls") or ()]
    if any(t.get("error_code") == "transport" for t in traces):
        return "loom_unreachable"
    if expansion := next((t["expansion_broken"] for t in traces if t.get("expansion_broken")), ""):
        return str(expansion)
    if any(c.truncated and c.trace.get("expanded") for c in result.calls):
        return EXPANSION_CUT
    return result.error


async def run_trials(
    run: _Run,
    units: Sequence[tuple[Item, str, int]],
    spend: SpendLedger,
    trial_high_usd: float,
    concurrency: int,
) -> tuple[list[Trial], int]:
    """(the trials that ran, how many the spend cap withheld). Each trial reserves its
    high estimate before it starts and settles its observed cost when it ends; the first
    reservation the cap refuses stops the scheduling."""
    cap = spend_cap(spend.cap, None, ())
    slots = asyncio.Semaphore(concurrency)
    trials: list[Trial] = []

    async def one(item: Item, arm: str, trial: int, key: str) -> None:
        try:
            done = await run_trial(run, item, arm, trial)
            spend.settle(key, done.record.model_cost_usd)
            trials.append(done)
        finally:
            slots.release()

    async with asyncio.TaskGroup() as group:
        for n, (item, arm, trial) in enumerate(units):
            await slots.acquire()
            key = f"{run.run_id}:{item.id}:{arm}:{trial}"
            if not spend.reserve(key, trial_high_usd):
                slots.release()
                print(cap.withheld_line(key, trial_high_usd, spend.left), file=sys.stderr)
                return trials, len(units) - n
            group.create_task(one(item, arm, trial, key))
    return trials, 0


# ---------------------------------------------------------------- the proofs


def prove_arm(
    cohort: CohortPlan,
    arm: str,
    trials: Sequence[TrialRecord],
    rows: Mapping[str, Sequence[LedgerRow]],
    *,
    capped: bool = False,
) -> Proof:
    """Whether every trial of one (cohort, arm) ran with the arm's planned treatment, read
    from its request heads, its calls and its ledger rows (`rows`, by prompt id), never
    from a reply. A broken trial is named in `broken` and left out of the checks, but for
    one only the label judge failed on, which ran as planned and is checked; with a
    reduce path, some trial's code must have called a tool. An ablation arm's lever is
    proved too (`prove_lever`). `capped`: the ledger read hit its cap, so a row may be
    missing from every check."""
    loom = arm in LOOM_ARMS
    failures = ["no trial ran"] if not trials else []
    if capped:
        failures.append("more ledger rows than calls")
    apart = dict.fromkeys(
        ("residual_write", "residual_lookup", "writes_refused", "tool_search_calls"), 0
    )
    broken: dict[str, str] = {}
    judged_out: dict[str, str] = {}
    checked_calls = 0
    for t in trials:
        if t.broken == JUDGE_FAILURE:
            judged_out[t.case_id] = JUDGE_FAILURE
        elif t.broken:
            broken.setdefault(t.case_id, t.broken)
            continue
        apart["tool_search_calls"] += t.tool_search_calls
        own = rows.get(t.prompt_id, ())
        found = _treatment_failures(t, cohort, arm)
        if loom:
            found += _b_failures(t, cohort, apart)
            sent = {c.tool_call_id for c in t.calls if c.forwarded}
            checked_calls += len(sent)
            found += _ledger_failures(sent, own, cohort.corpus_namespace)
        else:
            listing = set(cohort.b_tools) - set(cohort.per_system)
            found += [
                (c.tool_call_id, f"the Loom tool {c.tool} called in {arm}")
                for c in t.calls
                if c.tool in listing
            ]
            if own:
                found.append((None, f"{len(own)} ledger rows carry this trial's prompt id"))
        failures += [
            f"{t.prompt_id}{'' if call_id is None else '/' + (call_id or '-')}: {reason}"
            for call_id, reason in found
        ]
    programmatic = sum(any(c.caller not in ("direct", "runner") for c in t.calls) for t in trials)
    if arm != "a0" and cohort.a5.reduce_tool_type is not None and trials and not programmatic:
        failures.append("reduce path recorded but no programmatic call ran")
    lever = None
    if arm in ABLATIONS:
        lever = prove_lever(arm, cohort=cohort, trials=trials, ledger=rows)
        failures += lever.failures
    return Proof(
        cohort=cohort.cohort,
        arm=arm,
        proved=not failures,
        trials=len(trials),
        calls=checked_calls,
        failures=tuple(failures[:FAILURES_KEPT]),
        failures_total=len(failures),
        counted_apart=apart,
        # A reason found before the judge ran stands over its failure.
        broken={**judged_out, **broken},
        programmatic_trials=programmatic,
        interpretable=lever is None or lever.interpretable,
        guard_refused_share=None if lever is None else lever.guard_refused_share,
        notes=() if lever is None else lever.notes,
        listing_sha256=next((t.listing_sha256 for t in trials if t.listing_sha256), ""),
    )


def _treatment_failures(t: TrialRecord, cohort: CohortPlan, arm: str) -> list[Failure]:
    """Every arm: each request sends the arm's planned system prompt (the instruction
    included where the cohort records it) and every planned first tool, and a tool beyond
    those is offered or called only after a tool search loaded it."""
    first = planned_first(cohort, arm)
    found: list[Failure] = []
    if any(h.system_sha256 != cohort.systems["b" if arm in LOOM_ARMS else arm] for h in t.heads):
        found.append((None, "a request's system prompt is not the arm's planned one"))
    if t.heads and set(t.heads[0].offered) != first:
        offered = _name_list(t.heads[0].offered)
        found.append(
            (None, f"the first request offers {offered}, not the planned {_name_list(first)}")
        )
    if any(not first <= set(h.offered) for h in t.heads):
        found.append((None, "a later request leaves out a tool the first one offered"))
    loaded = {n for c in t.calls for n in c.loaded}
    if beyond := {n for h in t.heads for n in h.offered} - first - loaded:
        found.append((None, f"requests offer {_name_list(beyond)}, which no tool search loaded"))
    deferred = (set(cohort.b_tools) if arm in LOOM_ARMS else set(cohort.per_system)) - first
    found += [
        (c.tool_call_id, f"{c.tool} called before a tool search loaded it")
        for c in t.calls
        if c.caller != "runner"
        and c.tool in deferred
        and not any(s.turn < c.turn and c.tool in s.loaded for s in t.calls)
    ]
    return found


def _b_failures(t: TrialRecord, cohort: CohortPlan, apart: dict[str, int]) -> list[Failure]:
    """Arm B calls no per-system read tool, and the tool definitions the runner built for
    it hash to the plan's: a check that the arm's setup and the plan agree, beside the
    request heads that show which of them each request offered. Its residual write and
    lookup calls, and the writes Loom's dispatcher refused, are counted apart in `apart`.
    The fan-out arm's tools are its own listing's (`CohortPlan.fanout_tools_sha256`)."""
    found: list[Failure] = []
    planned = cohort.fanout_tools_sha256 if t.arm == FANOUT_ARM else cohort.b_tools_sha256
    if t.tools_sha256 != planned:
        built = t.tools_sha256[:12]
        found.append((None, f"its tool definitions hash {built}, not the plan's {planned[:12]}"))
    for c in t.calls:
        spec = cohort.per_system.get(c.tool)
        if spec is not None and spec["kind"] == "read":
            found.append((c.tool_call_id, f"the per-system read tool {c.tool} called in {t.arm}"))
        elif spec is not None:
            apart[f"residual_{spec['kind']}"] += 1
        elif c.op and not c.forwarded and not c.guard_refused:
            # In a trial that is not broken, a call stays off the server only as a refused
            # write or as a call the fan-out guard answered, which the guard's share counts.
            apart["writes_refused"] += 1
    return found


def _ledger_failures(
    sent: Collection[str], rows: Sequence[LedgerRow], corpus_namespace: str
) -> list[Failure]:
    """Each Loom call that reached the server (`sent`, by tool-call id) owns exactly one
    ledger row, in the corpus namespace, and each row has its call. A successful live
    query's row records what it sent upstream (`UPSTREAM_CALLS`), which the trial's
    upstream calls count."""
    by_call: dict[str, list[LedgerRow]] = {}
    for r in rows:
        by_call.setdefault(r.tool_call_id, []).append(r)
    found: list[Failure] = []
    for call_id in sorted(sent):
        matched = by_call.get(call_id, [])
        if not matched:
            found.append((call_id, "no ledger row"))
        elif len(matched) > 1:
            found.append((call_id, f"{len(matched)} ledger rows"))
        elif matched[0].namespace != corpus_namespace:
            found.append(
                (
                    call_id,
                    f"its ledger row is in namespace {matched[0].namespace}, not the corpus "
                    f"namespace {corpus_namespace}",
                )
            )
        elif (
            matched[0].operation == "live.query"
            and matched[0].success
            and UPSTREAM_CALLS not in matched[0].args
        ):
            found.append((call_id, row_lacks(UPSTREAM_CALLS)))
    found += [
        (call_id, "a Loom call the transcript does not hold")
        for call_id in sorted(by_call.keys() - set(sent))
    ]
    return found


def _name_list(names: Collection[str]) -> str:
    return ", ".join(sorted(names)) or "no tools"


def proof_lines(proof: Proof, trials: Sequence[TrialRecord]) -> list[str]:
    """The proof's line, then for a proved arm only its figures: calls, tool searches,
    the calls counted apart, tokens, cost and the broken share."""
    where = f"{proof.cohort}/{proof.arm}"
    if not proof.proved:
        reasons = "; ".join(proof.failures[:FAILURES_PRINTED])
        more = proof.failures_total - min(FAILURES_PRINTED, len(proof.failures))
        return [
            f"proof {where}: FAILED, no number for this arm: {reasons}"
            + (f" (and {more} more)" if more > 0 else "")
        ]
    n = len(trials)
    calls = sum(c.caller != "runner" for t in trials for c in t.calls)
    tokens = sum(r.total_input + r.output for t in trials for r in t.requests)
    cost = sum(t.model_cost_usd for t in trials)
    apart = proof.counted_apart
    lines = [
        f"proof {where}: passed ({n} trials, broken {len(proof.broken)})",
        f"  {where}: {calls} tool calls, {apart['tool_search_calls']} tool searches, "
        f"residual writes {apart['residual_write']}, lookups {apart['residual_lookup']}, "
        f"writes refused {apart['writes_refused']}; {tokens / n:,.0f} tokens and "
        f"${cost / n:,.4f} per trial; broken {sum(bool(t.broken) for t in trials)}/{n}",
    ]
    if (share := proof.guard_refused_share) is not None:
        readable = "" if proof.interpretable else "; not interpretable"
        lines.append(f"  {where}: the guard refused {share:.1%} of trials{readable}")
    return lines + [f"  {where}: {note}" for note in proof.notes]


# ---------------------------------------------------------------- labels and rows


def gold_text(gold: Mapping[str, Any]) -> str:
    """The reference the judge reads: the gold answer, else its nuggets, else (a question
    the sources do not answer) the abstention explanation."""
    return str(gold.get("answer") or "; ".join(gold.get("nuggets") or ()) or NO_ANSWER_EXPLANATION)


def calibration_probes(items: Sequence[Item], seed: int) -> list[dict[str, Any]]:
    """Answers of known truth for the label judge: up to CALIBRATION_PROBES items' own
    gold answers (known correct) and, for each, another item's gold answer of the same
    stratum, where neither normalised text contains the other (known wrong)."""
    from bench.judge_calibration import _unrelated

    golds = {
        it.id: gold_text(it.gold)
        for it in items
        if it.gold and (it.gold.get("answer") or it.gold.get("nuggets"))
    }
    order = seeded_order(golds, seed)
    by_id = {it.id: it for it in items}
    rng = random.Random(seed)
    probes = []
    for item_id in order[:CALIBRATION_PROBES]:
        item, gold = by_id[item_id], golds[item_id]
        base = {"question": item.question, "gold": gold, "category": item.stratum}
        probes.append({**base, "truth": "CORRECT", "generated": gold})
        pool = [
            o
            for o in order
            if o != item_id and by_id[o].stratum == item.stratum and _unrelated(golds[o], gold)
        ]
        if pool:
            probes.append({**base, "truth": "WRONG", "generated": golds[rng.choice(pool)]})
    return probes


@dataclass
class _Judge:
    """The label judge: the existing LongMemEval judge under the plan's judge model, each
    call reserved and settled on the run's spend ledger."""

    client: httpx.AsyncClient
    model: str
    api_key: str
    spend: SpendLedger
    sem: asyncio.Semaphore
    withheld: int = 0

    async def label(
        self, key: str, question: str, gold: str, answer: str, abstention: bool
    ) -> str | None:
        """CORRECT or WRONG; "" when the spend cap refused the call; None when the judge
        still failed after its retries."""
        from bench.longmemeval import _llm_judge

        high = turn_cost_usd(
            self.model, input_tokens=JUDGE_TOKENS_HIGH, output_tokens=JUDGE_OUTPUT_TOKENS
        )
        if not self.spend.reserve(key, high):
            self.withheld += 1
            return ""
        usage: dict[str, int] = {}
        try:
            async with self.sem:
                label, _ = await _llm_judge(
                    self.client,
                    question,
                    gold,
                    answer,
                    self.model,
                    self.api_key,
                    JUDGE_QUESTION_TYPE,
                    abstention,
                    usage,
                )
        finally:
            spent = turn_cost_usd(
                self.model, input_tokens=usage.get("tin", 0), output_tokens=usage.get("tout", 0)
            )
            self.spend.settle(key, spent)
        return label


async def label_trials(
    judge: _Judge, trials: Sequence[Trial], proved: Collection[tuple[str, str]]
) -> dict[str, str | None]:
    """prompt id -> label of each trial the judge grades: one of a proved arm that is not
    broken and whose item has a gold record. No other trial reaches the judge."""
    graded = [
        t
        for t in trials
        if (t.record.cohort, t.record.arm) in proved
        and not t.record.broken
        and t.item.gold is not None
    ]
    labels = await asyncio.gather(
        *(
            judge.label(
                f"judge:{t.record.prompt_id}",
                t.item.question,
                gold_text(t.item.gold or {}),
                t.result.answer,
                bool((t.item.gold or {}).get("no_answer")),
            )
            for t in graded
        )
    )
    return {t.record.prompt_id: label for t, label in zip(graded, labels, strict=True)}


async def calibrate(judge: _Judge, items: Sequence[Item], seed: int) -> dict[str, Any]:
    """The label judge's TPR and FPR on the calibration probes
    (`judge_calibration.summarize`)."""
    from bench.judge_calibration import summarize

    probes = calibration_probes(items, seed)
    labels = await asyncio.gather(
        *(
            judge.label(f"calibration:{i}", p["question"], p["gold"], p["generated"], False)
            for i, p in enumerate(probes)
        )
    )
    for probe, label in zip(probes, labels, strict=True):
        probe["label"] = label or "ERROR"
    return summarize(probes, judge.model)


def tool_figures(calls: Sequence[CallTrace]) -> tuple[int, int, int]:
    """(the model's tool calls, the turns they took, the time on the critical path: the
    slowest call of each turn). A call the runner made for the model is part of its parent
    call's latency, so it counts in none."""
    slowest: dict[int, int] = {}
    count = 0
    for c in calls:
        if c.caller == "runner":
            continue
        count += 1
        slowest[c.turn] = max(slowest.get(c.turn, 0), c.latency_ms)
    return count, len(slowest), sum(slowest.values())


def first_evidence(
    calls: Sequence[CallTrace], texts: Sequence[str], gold: Mapping[str, Any] | None
) -> tuple[int | None, Literal["gold", "proxy"]]:
    """When the first evidence arrived, in ms from the loop's start: the first call whose
    result holds a gold evidence source URI; with no gold evidence, the first call that is
    not an error, a proxy."""
    uris = [str(e["source_uri"]) for e in (gold or {}).get("evidence") or ()]
    if uris:
        ended = [
            c.ended_ms for c, text in zip(calls, texts, strict=True) if any(u in text for u in uris)
        ]
        return min(ended, default=None), "gold"
    return min((c.ended_ms for c in calls if not c.is_error), default=None), "proxy"


def in_reach(trial: Trial, cohort: CohortPlan) -> tuple[bool | None, bool | None]:
    """(whether the arm could reach every gold evidence entry, whether no call addressed
    any): None without gold evidence; the second is None unless the first is True. A0 and
    A5 reach an entry through a per-system tool of its system and address it by calling
    one. B reaches it when it sits in the corpus namespace, and addresses it by a Loom
    search whose `sources` (none: every source) admit its system, or by a call naming its
    source URI."""
    evidence = (trial.item.gold or {}).get("evidence") or []
    if not evidence:
        return None, None
    calls = trial.result.calls
    if trial.record.arm in LOOM_ARMS:
        reach = all(e.get("namespace") == cohort.corpus_namespace for e in evidence)
        listing = {n for n in cohort.b_tools if n not in cohort.per_system}
        addressed = any(_addresses(c, evidence) for c in calls if c.tool in listing)
    else:
        reachable = {spec["system"] for spec in cohort.per_system.values()}
        systems = {e.get("system") for e in evidence}
        reach = systems <= reachable
        addressed = any(
            (cohort.per_system.get(c.tool) or {}).get("system") in systems for c in calls
        )
    return reach, (not addressed if reach else None)


def _addresses(call: ToolCall, evidence: Sequence[Mapping[str, Any]]) -> bool:
    nested = call.args.get("arguments")
    target = nested if "op" in call.args and isinstance(nested, dict) else call.args
    if call.op in SEARCH_OPS:
        sources = target.get("sources")
        return not sources or any(e.get("system") in sources for e in evidence)
    named = canonical_json(target)
    return any(str(e["source_uri"]) in named for e in evidence)


def tool_classes(cohort: CohortPlan) -> tuple[tuple[str, ToolClass], ...]:
    """The decomposition's class of each tool an arm may offer: the Loom listing reads,
    the per-system write tools write, every other per-system tool reads."""
    listing = [n for n in cohort.b_tools if n not in cohort.per_system]
    return (
        *((n, "loom_read") for n in listing),
        *(
            (n, "consumer_write" if spec["kind"] == "write" else "consumer_read")
            for n, spec in cohort.per_system.items()
        ),
    )


def token_parts(
    trial: Trial, model: str, counts: DefinitionCounts, spec: CohortFile
) -> tuple[dict[str, int], bool]:
    """The trial's tokens by decomposition component, summed over its requests, and
    whether every request's definitions were counted exactly. Each request is rebuilt
    from what it sent (its tools, the system prompt, the messages so far) and split
    against its usage, whose input is the uncached share."""
    parts = dict.fromkeys(COMPONENTS, 0)
    definitions = trial.setup.definitions
    messages, ends = _messages(trial.result.messages)
    exact = bool(trial.result.heads)
    for head, usage in zip(trial.result.heads, trial.result.requests, strict=True):
        sent = [definitions.get(n) or {"name": n} for n in head.offered]
        text = canonical_json(sent)
        digest = sha256_text(text)
        counts.count("definitions", digest, model, text)
        counts.count("system", head.system_sha256, model, trial.setup.system)
        exact = exact and counts.exact("definitions", digest, model) is not None
        call = Call(
            question=trial.record.prompt_id,
            trace_id=trial.record.prompt_id,
            start_ns=0,
            end_ns=0,
            model=model,
            input_tokens=usage.input,
            output_tokens=usage.output,
            cache_read=usage.cache_read,
            cache_write=usage.cache_write_5m + usage.cache_write_1h,
            reasoning=0,
            usage_exact=True,
            definitions_hash=digest,
            definitions=tuple((str(d["name"]), _est(canonical_json(d))) for d in sent),
            system_tokens=_est(trial.setup.system),
            messages=tuple(messages[: ends[head.messages]]),
            system_hash=head.system_sha256,
        )
        for name, part in decompose_call(call, counts, spec).items():
            parts[name] += part.tokens
    return parts, exact


def _messages(messages: Sequence[Mapping[str, Any]]) -> tuple[list[Message], list[int]]:
    """The decomposition's messages, and how many of them the loop's first n messages
    make (`ends[n]`), so each request takes a prefix of one list: a tool result is a tool
    message of its own, and the rest of each message one message of its role."""
    names: dict[str, str] = {}
    out: list[Message] = []
    ends = [0]
    for m in messages:
        content = m["content"]
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        rest = []
        for b in blocks:
            if b.get("type") == "tool_use":
                names[str(b["id"])] = str(b["name"])
            if b.get("type") == "tool_result":
                text = canonical_json(b.get("content"))
                call_id = str(b["tool_use_id"])
                out.append(
                    Message("tool", _est(text), call_id, names.get(call_id, ""), sha256_text(text))
                )
            else:
                rest.append(b)
        if rest:
            text = canonical_json(rest)
            out.append(Message(str(m["role"]), _est(text), "", "", sha256_text(text)))
        ends.append(len(out))
    return out, ends


def hop_of(item: Item) -> Hop:
    """The row's hop class: `linked_multi` for the linked multi-hop stratum, else `multi`
    for a question that walks two links or more, else `single`."""
    if item.stratum == LINKED_STRATUM:
        return "linked_multi"
    return "multi" if item.hops >= 2 else "single"


def build_row(
    trial: Trial,
    cohort: CohortPlan,
    ledger: Sequence[LedgerRow],
    *,
    parts: Mapping[str, int],
    exact_definitions: bool,
    label: str,
) -> Row:
    """One trial's figures: tokens and cost as the provider measured them, tool calls and
    turns, time to first evidence and on the critical path, the upstream calls (those a
    per-system tool answered and those each live query sent upstream, its ledger row's
    `out_upstream_calls`), the Loom cost from its ledger rows, the label and whether the
    gold evidence was in reach and addressed."""
    r, item = trial.record, trial.item
    requests = r.requests
    calls, turns, critical_ms = tool_figures(r.calls)
    model_calls = [c for c in r.calls if c.caller != "runner"]
    evidence_ms, evidence_basis = first_evidence(
        model_calls, [c.text for c in trial.result.calls], item.gold
    )
    reach, selection_error = in_reach(trial, cohort)
    offered = [len(h.offered) for h in r.heads]
    live_calls = sum(
        ledger_count(row.args.get(UPSTREAM_CALLS)) or 0
        for row in ledger
        if row.operation == "live.query"
    )
    return Row(
        arm=r.arm,
        cohort=r.cohort,
        case_id=r.case_id,
        cluster=item.cluster or item.id,
        trial=r.trial,
        status="broken" if r.broken else "ok",
        broken_reason=r.broken,
        stratum=item.stratum,
        hop=hop_of(item),
        tokens_uncached=sum(q.input for q in requests),
        tokens_cache_write=sum(q.cache_write_5m + q.cache_write_1h for q in requests),
        tokens_cache_read=sum(q.cache_read for q in requests),
        tokens_output=sum(q.output for q in requests),
        tokens_basis="measured",
        tokens_by_part=dict(parts),
        definitions_count=round(sum(offered) / len(offered)) if offered else 0,
        definitions_basis="exact" if exact_definitions else "estimated",
        model_calls=len(requests),
        tool_calls=calls,
        tool_turns=turns,
        first_evidence_ms=evidence_ms,
        first_evidence_basis=evidence_basis,
        answer_ms=r.answer_ms,
        tool_time_critical_ms=critical_ms,
        upstream_calls=sum(bool(c.system) and not c.recording_miss for c in r.calls) + live_calls,
        model_cost_usd=r.model_cost_usd,
        model_cost_basis="measured",
        loom_cost_usd=sum(row.upstream_cost_usd for row in ledger),
        label=label,
        gold_in_reach=reach,
        selection_error=selection_error,
        guard_refused=any(c.guard_refused for c in r.calls),
        listing_sha256=r.listing_sha256,
    )


# ---------------------------------------------------------------- run


async def run_replay(
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    connect: Callable[[], Any] = open_clickhouse,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """The replay, refused before any model request unless the plan passes its check
    against the bench server's listings, the recordings load and the server's ledger
    records turn ids. Without `--paid` it prints the estimate and stops. Exit codes: 0
    every proof passed, 1 one failed, 2 refused, 3 the spend cap withheld work."""
    plan = _read_json(args.plan, "plan")
    if not isinstance(plan, dict):
        raise PlanInputError(f"plan: {args.plan.name} is not a plan object")
    items, cohorts = load_items(args.items), load_cohorts(args.cohorts)
    token = os.environ.get(args.token_env, "")
    if not token:
        return _refused(
            [f"run: the bench server's listings and calls need a token in ${args.token_env}"]
        )
    async with httpx.AsyncClient(transport=transport) as client:
        live = await fetch_listings(plan, args.base_url, token, client=client)
    lines = check(plan, {}, items, cohorts, live)
    org = str((token_claims(token) or {}).get("org") or "")
    if not org:
        lines.append(
            f"run: the token in ${args.token_env} names no org; mint one with loom mint-token"
        )
    if lines:
        return _refused(lines)
    tools = {name: {t.name: t for t in cohorts[name].per_system} for name in plan["cohorts"]}
    try:
        recordings = {
            name: load_recordings(cohorts[name].recordings, tools=tools[name]) for name in tools
        }
    except RecordingError as e:
        return _refused([str(e)])
    by_id = {it.id: it for it in items}
    aa_items = set(plan["aa_items"])
    units = [
        (item, arm, trial)
        for trial in range(1, plan["trials"] + 1)
        for item in (by_id[i] for i in plan["items"])
        for arm in plan["arms"]
        if arm != "aa" or item.id in aa_items
    ]
    ch, lines = ledger_check(connect)
    if lines:
        return _refused(lines)
    with contextlib.closing(ch):
        if not args.paid:
            low, high = plan["estimate_usd"]
            per_arm = Counter(arm for _, arm, _ in units)
            print(
                f"run: plan {plan_sha256(plan)[:12]} checked; estimate ${low:,.2f} to ${high:,.2f}"
            )
            print("run: trials per arm: " + ", ".join(f"{a} {per_arm[a]}" for a in plan["arms"]))
            print(
                f"run: dry; add --paid to spend up to ${plan['budget_usd']:,.2f} "
                "(the owner's approval)"
            )
            return 0
        if lines := _key_lines(plan["model"], plan["judge"]["model"]):
            return _refused(lines)
        out: Path = args.out
        # A run that stopped partway leaves its spend journal: a second run into the folder
        # would start its spend from zero and mix the two runs' records.
        if any((out / name).exists() for name in RUN_FILES.values()):
            return _refused([f"run: {out} holds a run already; pick another --out"])
        (out / RUN_FILES["transcripts"]).mkdir(parents=True, exist_ok=True)
        (out / RUN_FILES["plan"]).write_bytes(args.plan.read_bytes())
        started = datetime.now(UTC)
        with (out / RUN_FILES["spend"]).open("a", encoding="utf-8") as journal:
            paid = _Paid(
                args=args,
                raw_plan=plan,
                plan=load_plan(args.plan),
                cohorts=cohorts,
                recordings=recordings,
                units=units,
                spend=SpendLedger(plan["budget_usd"], journal=journal),
                run_id=f"rs-{plan_sha256(plan)[:12]}-{started:%Y%m%d%H%M%S}",
                started=started,
                org=org,
                token=token,
                ch=ch,
                sleep=sleep,
                clock=clock,
            )
            return await _paid(paid, transport)


def _refused(lines: Sequence[str]) -> int:
    print("\n".join(lines), file=sys.stderr)
    return 2


def _key_lines(model: str, judge_model: str) -> list[str]:
    lines = []
    if not os.environ.get("ANTHROPIC_API_KEY"):
        lines.append(f"run: --paid needs ANTHROPIC_API_KEY: {model} answers on the Anthropic API")
    if not is_claude(judge_model) and not _judge_key():
        lines.append(
            f"run: --paid needs OPENAI_API_KEY or BENCH_OPENAI_API_KEY for the judge {judge_model}"
        )
    return lines


def _judge_key() -> str:
    return os.environ.get("BENCH_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY", "")


@dataclass
class _Paid:
    """What the phases of a paid run share: its plan and inputs, its units of work, its
    spend ledger, its ids and the bench server's ClickHouse."""

    args: argparse.Namespace
    raw_plan: Mapping[str, Any]
    plan: Plan
    cohorts: Mapping[str, Cohort]
    recordings: Mapping[str, Mapping[str, Recording]]
    units: Sequence[tuple[Item, str, int]]
    spend: SpendLedger
    run_id: str
    started: datetime
    org: str
    token: str
    ch: Any
    sleep: Callable[[float], Awaitable[None]]
    clock: Callable[[], float]
    limits: LoopLimits = field(default_factory=LoopLimits)

    @property
    def out(self) -> Path:
        return Path(self.args.out)


async def _paid(p: _Paid, transport: httpx.AsyncBaseTransport | None) -> int:
    """The paid run: the trials, the ledger wait, every proof, the labels, then the rows."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    plain_headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    technique_headers = {**plain_headers, **claude_code()["request"]["headers"]}
    async with (
        httpx.AsyncClient(transport=transport, timeout=120.0) as loom,
        httpx.AsyncClient(transport=transport, timeout=300.0, headers=plain_headers) as plain,
        httpx.AsyncClient(
            transport=transport, timeout=300.0, headers=technique_headers
        ) as techniques,
        # The judge's own client: its request carries only its provider's key.
        httpx.AsyncClient(transport=transport, timeout=300.0) as judging,
    ):
        try:
            trials, withheld = await _trials(p, _run_state(p, loom, plain, techniques))
        except ExceptionGroup as group:
            return _refused([_model_refusal(group)])
        ledger, capped = await _ledger(p, trials)
        by_prompt = _by_prompt(ledger)
        scheduled = dict.fromkeys((item.cohort, arm) for item, arm, _ in p.units)
        proofs = prove_all(p.plan, scheduled, [t.record for t in trials], by_prompt, capped)
        judge = _Judge(
            judging,
            p.plan.judge_model,
            _judge_key(),
            p.spend,
            asyncio.Semaphore(p.args.concurrency),
        )
        labels = await _labels(p, judge, trials, proofs)
    if any(label is None for label in labels.values()):
        trials = _judge_failures(trials, proofs, labels)
        write_jsonl(p.out / RUN_FILES["trials"], (t.record for t in trials))
    write_proofs(p.out / RUN_FILES["proofs"], proofs.values())
    await asyncio.to_thread(_write_rows, p, trials, by_prompt, labels)
    print(f"run: {p.out} written; spent ${p.spend.spent:,.2f} of ${p.spend.cap:,.2f}")
    if withheld or judge.withheld:
        print(
            f"run: the spend cap withheld {withheld} trials and {judge.withheld} judge calls",
            file=sys.stderr,
        )
        return 3
    return 0 if all(proof.proved for proof in proofs.values()) else 1


def _run_state(
    p: _Paid, loom: httpx.AsyncClient, plain: httpx.AsyncClient, techniques: httpx.AsyncClient
) -> _Run:
    """What the trials share: a recorded dispatcher per cohort, an MCP session per cohort
    with a Loom arm, and the model clients."""
    sessions = {}
    for name in sorted({item.cohort for item, arm, _ in p.units if arm in LOOM_ARMS}):
        client = p.raw_plan["cohorts"][name]["client"]
        sessions[name] = McpSession(
            loom,
            p.args.base_url,
            p.token,
            name="read-surface",
            endpoint_query=client["endpoint_query"],
            headers=client["headers"],
        )
    return _Run(
        run_id=p.run_id,
        model=p.plan.model,
        cohorts=p.cohorts,
        recorded={
            name: RecordedDispatcher(
                recorded, tools={t.name: t for t in p.cohorts[name].per_system}, sleep=p.sleep
            )
            for name, recorded in p.recordings.items()
        },
        sessions=sessions,
        plain=plain,
        techniques=techniques,
        model_sem=asyncio.Semaphore(p.args.concurrency),
        limits=p.limits,
        transcripts=p.out / RUN_FILES["transcripts"],
    )


async def _trials(p: _Paid, run: _Run) -> tuple[list[Trial], int]:
    """Every trial the spend cap lets run, in plan order and written to the run folder,
    and how many the cap withheld."""
    trial_high = p.limits.model_turns * turn_cost_usd(
        p.plan.model, input_tokens=PROMPT_TOKENS_HIGH, output_tokens=p.limits.max_tokens
    )
    try:
        for session in run.sessions.values():
            await session.open()
        trials, withheld = await run_trials(run, p.units, p.spend, trial_high, p.args.concurrency)
    finally:
        for session in run.sessions.values():
            await session.close()
    trials.sort(key=lambda t: (t.record.trial, t.record.case_id, ARMS.index(t.record.arm)))
    write_jsonl(p.out / RUN_FILES["trials"], (t.record for t in trials))
    return trials, withheld


def _model_refusal(group: ExceptionGroup) -> str:
    """The line for a request the model API refused, which every trial would meet alike;
    any other failure raises again."""
    refused = group.subgroup(httpx.HTTPStatusError)
    if refused is None:
        raise group
    e = refused.exceptions[0]
    assert isinstance(e, httpx.HTTPStatusError)
    return (
        f"run: the model API refused a request ({e.response.status_code}): {e.response.text[:400]}"
    )


async def _ledger(p: _Paid, trials: Sequence[Trial]) -> tuple[list[LedgerRow], bool]:
    """The run's ledger rows once every forwarded call's row landed or the wait ended,
    written to the run folder, and whether the read hit its cap."""
    expected = sum(c.forwarded for t in trials for c in t.record.calls)
    cap = ledger_cap([t.record for t in trials], p.plan.tool_calls)
    since = p.started - timedelta(seconds=LEDGER_LOOKBACK_S)
    rows = await await_ledger(
        lambda: ledger_rows(p.ch, org=p.org, since=since, run_id=p.run_id, cap=cap),
        expected,
        sleep=p.sleep,
        clock=p.clock,
    )
    write_jsonl(p.out / RUN_FILES["ledger"], rows)
    return rows, len(rows) >= cap


def ledger_cap(trials: Sequence[TrialRecord], tool_calls: int) -> int:
    """The most ledger rows the trials' calls can own, plus one: the model's calls
    within the loop's bound on calls (`tool_calls`) and the runner's page reads."""
    pages = sum(c.caller == "runner" for t in trials for c in t.calls)
    return len(trials) * tool_calls + pages + 1


def _by_prompt(ledger: Sequence[LedgerRow]) -> dict[str, list[LedgerRow]]:
    by_prompt: dict[str, list[LedgerRow]] = {}
    for row in ledger:
        by_prompt.setdefault(row.prompt_id, []).append(row)
    return by_prompt


def prove_all(
    plan: Plan,
    pairs: Iterable[tuple[str, str]],
    trials: Sequence[TrialRecord],
    by_prompt: Mapping[str, Sequence[LedgerRow]],
    capped: bool,
) -> dict[tuple[str, str], Proof]:
    """One proof per (cohort, arm) of `pairs`, each printed, with a proved arm's figures,
    before any label or score."""
    by_arm: dict[tuple[str, str], list[TrialRecord]] = {}
    for t in trials:
        by_arm.setdefault((t.cohort, t.arm), []).append(t)
    proofs = {}
    for name, arm in pairs:
        records = by_arm.get((name, arm), [])
        proof = prove_arm(plan.cohort(name), arm, records, by_prompt, capped=capped)
        print("\n".join(proof_lines(proof, records)))
        proofs[name, arm] = proof
    return proofs


async def _labels(
    p: _Paid, judge: _Judge, trials: Sequence[Trial], proofs: Mapping[tuple[str, str], Proof]
) -> dict[str, str | None]:
    """The labels of the proved arms' trials and, when any was graded, the judge's
    calibration, written to the run folder."""
    labels = await label_trials(judge, trials, {k for k, proof in proofs.items() if proof.proved})
    if labels:
        planned = list({item.id: item for item, _, _ in p.units}.values())
        calibration = await calibrate(judge, planned, int(p.raw_plan["seed"]))
        (p.out / RUN_FILES["calibration"]).write_text(json.dumps(calibration, indent=2) + "\n")
    return labels


def _judge_failures(
    trials: Sequence[Trial],
    proofs: dict[tuple[str, str], Proof],
    labels: Mapping[str, str | None],
) -> list[Trial]:
    """The trials, with each one the judge could not grade a broken run in its record and
    in its arm's proof, where an earlier reason for its case stands."""
    marked = []
    for t in trials:
        r = t.record
        if labels.get(r.prompt_id, "") is not None:
            marked.append(t)
            continue
        marked.append(replace(t, record=replace(r, broken=JUDGE_FAILURE)))
        proof = proofs[r.cohort, r.arm]
        proofs[r.cohort, r.arm] = replace(proof, broken={r.case_id: JUDGE_FAILURE, **proof.broken})
    return marked


def _write_rows(
    p: _Paid,
    trials: Sequence[Trial],
    by_prompt: Mapping[str, Sequence[LedgerRow]],
    labels: Mapping[str, str | None],
) -> None:
    """rows.jsonl, and the A/A arm's aa_rows.jsonl: one row per trial. Counting the
    definitions asks `--count-endpoint` synchronously, so the run calls this in a thread."""
    specs = {
        c.cohort: CohortFile(
            version=1, cohorts=(), tool_classes=tool_classes(c), input_includes_cache="false"
        )
        for c in p.plan.cohorts
    }
    rows: list[Row] = []
    aa_rows: list[Row] = []
    with httpx.Client(timeout=COUNT_TIMEOUT_S) as count_client:
        counts = DefinitionCounts(p.args.count_endpoint, count_client)
        for t in trials:
            r = t.record
            parts, exact = token_parts(t, p.plan.model, counts, specs[r.cohort])
            row = build_row(
                t,
                p.plan.cohort(r.cohort),
                by_prompt.get(r.prompt_id, ()),
                parts=parts,
                exact_definitions=exact,
                label=labels.get(r.prompt_id) or "",
            )
            (aa_rows if r.arm == "aa" else rows).append(row)
    write_jsonl(p.out / RUN_FILES["rows"], rows)
    write_jsonl(p.out / RUN_FILES["aa_rows"], aa_rows)


def run_run(args: argparse.Namespace) -> int:
    return asyncio.run(run_replay(args))


def run_prove(args: argparse.Namespace) -> int:
    """The proofs of a finished run again, from its folder alone: its plan, trials and
    ledger rows, for each (cohort, arm) its proofs.json or its trials name, with the
    ledger read's cap from the loop limits the plan records. Writes
    proofs.json and spends nothing; the labels and rows stay the run's. Exit codes: 0
    every proof passed, 1 one failed, 2 the folder cannot be read or names a cohort its
    plan lacks."""
    folder: Path = args.folder
    path = folder / RUN_FILES["proofs"]
    try:
        plan = load_plan(folder / RUN_FILES["plan"])
        trials = read_jsonl(folder / RUN_FILES["trials"], TrialRecord)
        ledger = read_jsonl(folder / RUN_FILES["ledger"], LedgerRow)
        stored = load_proofs(path) if path.exists() else {}
    except ValueError as e:
        return _refused([f"prove: {folder}: {e}"])
    pairs = dict.fromkeys([*stored, *((t.cohort, t.arm) for t in trials)])
    planned = {c.cohort for c in plan.cohorts}
    if unknown := sorted({name for name, _ in pairs} - planned):
        return _refused([f"prove: {folder}: plan.json has no cohort {name}" for name in unknown])
    capped = len(ledger) >= ledger_cap(trials, plan.tool_calls)
    proofs = prove_all(plan, pairs, trials, _by_prompt(ledger), capped)
    write_proofs(path, proofs.values())
    return 0 if all(proof.proved for proof in proofs.values()) else 1


# ---------------------------------------------------------------- command line


def _names(allowed: Sequence[str]) -> Callable[[str], list[str]]:
    def parse(text: str) -> list[str]:
        names = [n.strip() for n in text.split(",") if n.strip()]
        unknown = [n for n in names if n not in allowed]
        if unknown or not names:
            raise argparse.ArgumentTypeError(
                f"{','.join(unknown) or 'nothing'}: pick from {','.join(allowed)}"
            )
        return names

    return parse


def _cohort_names(text: str) -> list[str]:
    """Comma-separated cohort names; `plan` refuses one the cohort file lacks."""
    names = [n.strip() for n in text.split(",") if n.strip()]
    if not names:
        raise argparse.ArgumentTypeError("name at least one cohort")
    return names


def _number(low: float, high: float, *, low_open: bool, high_open: bool) -> Callable[[str], float]:
    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text} is not a number") from None
        above = value > low if low_open else value >= low
        below = value < high if high_open else value <= high
        if not (above and below):
            span = f"{'(' if low_open else '['}{low:g}, {high:g}{')' if high_open else ']'}"
            raise argparse.ArgumentTypeError(f"{text} is outside {span}")
        return value

    return parse


_positive = _number(0, math.inf, low_open=True, high_open=True)


def _thresholds_file(text: str) -> TrustThresholds:
    try:
        return parse_thresholds(Path(text).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise argparse.ArgumentTypeError(f"{text}: {e}") from e


def _positive_int(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text} is not a whole number of at least 1")
    return int(text)


def _plan_flags(p: argparse.ArgumentParser, *, plan: bool) -> None:
    """The flags a plan holds. `plan` takes them with their defaults; `check` takes them
    unset, and refuses one whose value differs from the plan's."""

    def default(value: Any) -> Any:
        return value if plan else None

    p.add_argument("--model", required=plan, help="the agent model of every arm")
    p.add_argument(
        "--judge-model", required=plan, help=f"the model the {JUDGE_HARNESS} judge grades with"
    )
    p.add_argument(
        "--margin-pp",
        type=_positive,
        help="the non-inferiority margin in points (7, or 5 for the tighter claim); no default",
    )
    p.add_argument("--budget", type=_positive, help="the run's spend cap in USD")
    p.add_argument("--arms", type=_names(ARMS), default=default(list(DEFAULT_ARMS)))
    p.add_argument("--strata", type=_names(STRATA), default=default(list(STRATA)))
    p.add_argument("--trials", type=_positive_int, default=default(GATE_REPEATS))
    p.add_argument(
        "--hold-out",
        type=_number(0, 1, low_open=False, high_open=True),
        default=default(DEFAULT_HOLD_OUT),
        help="the share of each stratum frozen as the hold-out",
    )
    p.add_argument("--seed", type=int, default=default(0))


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="read_surface", description=__doc__.split("\n\n", 1)[0] if __doc__ else None
    )
    sub = ap.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="write the pre-registered plan (no server, no spend)")
    plan.add_argument("--items", type=Path, required=True)
    plan.add_argument("--cohorts", type=Path, required=True)
    _plan_flags(plan, plan=True)
    plan.add_argument(
        "--judge-j",
        type=_number(0, 1, low_open=True, high_open=False),
        help="the judge's measured Youden J: sets the judged-set size the gate needs",
    )
    plan.add_argument(
        "--time-sd",
        type=_positive,
        help="the log-ratio sd of time to answer the baseline decomposition measured",
    )
    plan.add_argument(
        "--goal-cohorts",
        type=_cohort_names,
        default=[],
        help="cohorts the report gives cost and time verdicts whatever their share of spend",
    )
    plan.add_argument(
        "--trust-thresholds",
        type=_thresholds_file,
        default=TrustThresholds(),
        help="a JSON file of the figures the judge's trust snapshot must reach for an "
        "answer-quality verdict to stand (default: the defaults of every gate)",
    )
    plan.add_argument("--out", type=Path, required=True)
    plan.set_defaults(run=run_plan)
    chk = sub.add_parser(
        "check", help="refuse a plan this checkout and these inputs no longer match"
    )
    chk.add_argument("--plan", type=Path, required=True)
    chk.add_argument("--items", type=Path, required=True)
    chk.add_argument("--cohorts", type=Path, required=True)
    _plan_flags(chk, plan=False)
    chk.add_argument("--base-url", help="also compare each cohort's listing with this server's")
    chk.add_argument(
        "--token-env", default="LOOM_API_KEY", help="the variable holding the server's token"
    )
    chk.set_defaults(run=run_check)
    run = sub.add_parser(
        "run",
        help="replay the plan, prove each arm's treatment and label the proved answers "
        "(checks and estimates only, without --paid)",
    )
    run.add_argument("--plan", type=Path, required=True)
    run.add_argument("--items", type=Path, required=True)
    run.add_argument("--cohorts", type=Path, required=True)
    run.add_argument(
        "--base-url", required=True, help="the bench server: its listings, MCP and ledger"
    )
    run.add_argument(
        "--token-env", default="LOOM_API_KEY", help="the variable holding the server's token"
    )
    run.add_argument("--count-endpoint", help="counts tool definitions and system prompts exactly")
    run.add_argument(
        "--paid", action="store_true", help="spend up to the plan's budget (the owner's approval)"
    )
    run.add_argument("--concurrency", type=_positive_int, default=4, help="trials at once")
    run.add_argument("--out", type=Path, required=True, help="the run folder")
    run.set_defaults(run=run_run)
    prove = sub.add_parser(
        "prove", help="prove a finished run's arms again from its folder (no server, no spend)"
    )
    prove.add_argument("--run", dest="folder", type=Path, required=True, help="the run folder")
    prove.set_defaults(run=run_prove)
    return ap


def run_plan(args: argparse.Namespace) -> int:
    items = load_items(args.items)
    plan, lines = build_plan(items, load_cohorts(args.cohorts), args)
    if lines:
        print("\n".join(lines), file=sys.stderr)
        return 2
    write_plan(plan, args.out)
    left_out = len(items) - len(plan["items"])
    print(f"plan: {args.out} sha256 {plan_sha256(plan)}")
    print(
        f"  {len(plan['items'])} items, {len(plan['hold_out'])} held out"
        + (
            f", {left_out} left out (stratum not planned or cohort not in the file)"
            if left_out
            else ""
        )
        + f"; arms {','.join(plan['arms'])} x {plan['trials']} trials"
    )
    for name, entry in plan["cohorts"].items():
        print(
            f"  cohort {name}: listing {entry['recorded_listing_sha256'][:12]}, "
            f"B tools {entry['b_tools_sha256'][:12]} ({len(entry['b_tools'])} tools)"
        )
    low, high = plan["estimate_usd"]
    print(f"  estimate ${low:,.2f} to ${high:,.2f}, budget ${plan['budget_usd']:,.2f}")
    return 0


def run_check(args: argparse.Namespace) -> int:
    plan = _read_json(args.plan, "plan")
    if not isinstance(plan, dict):
        raise PlanInputError(f"plan: {args.plan.name} is not a plan object")
    items, cohorts = load_items(args.items), load_cohorts(args.cohorts)
    given = {
        flag: value
        for flag in READ_SURFACE_FLAGS
        if (value := getattr(args, _dest(flag))) is not None
    }
    live = None
    token_lines = []
    if args.base_url:
        token = os.environ.get(args.token_env, "")
        if token:
            live = asyncio.run(_fetch(plan, args.base_url, token))
        else:
            token_lines.append(f"plan: --base-url needs a token in ${args.token_env}")
    lines = check(plan, given, items, cohorts, live) + token_lines
    if lines:
        print("\n".join(lines), file=sys.stderr)
        return 2
    print(f"plan: ok {plan_sha256(plan)}")
    return 0


async def _fetch(plan: Mapping[str, Any], base_url: str, token: str) -> dict[str, LiveListing]:
    async with httpx.AsyncClient() as client:
        return await fetch_listings(plan, base_url, token, client=client)


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        code: int = args.run(args)
    except PlanInputError as e:
        print(str(e), file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    raise SystemExit(main())
