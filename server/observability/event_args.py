"""Project a request's arguments onto the `agent_events.args` map.

`agent_events` records WHO called WHAT and WHEN — `(org, namespace, agent,
session_id, operation, ts)` — and, of the call's arguments, only `memory_key`
in a column of its own. That is enough for cost and latency, not enough for a
history-aware question
("the same document", "the same memory", "a delete after a get of it") or
for replaying a run.

This module is the single place that decides which argument fields an event
keeps. Three classes, by field NAME, independent of operation:

* **identifiers** — copied verbatim, capped at `_MAX_IDENT_CHARS`. Keys,
  ids, types, paths, symbol ids, small numeric knobs. These are the fields a
  later predicate correlates on (`args['memory_key'] = ...`).
* **free text** — never stored; replaced by `sha256:<16 hex>/<length>` so
  "the same query" or "the same value" is answerable (and exact repeats
  countable) without persisting the text. `value`, `query`, `content`, …
* **counted** — a list stored as how many entries it holds, never what they
  are: the source names and kinds a search filters by.
* everything else — dropped. Identity fields are already columns; nested
  structures are neither identifiers nor text we can digest meaningfully.

Every event also carries `_sha256`: a digest of the whole argument object
with the identity fields removed, so an exact repeat of a call is one
equality on the map. The fields the op marks as carrying a credential are
left out first, and so are the fields it marks `LEDGER_HIDDEN`, whose value
the row keeps nothing of, and an argument that could be either under another
name (`read_args`): the digest and the entries are the same whatever such an
argument holds. A field the op marks `LedgerWithheld` is left out the same way
when its mark withholds the text sent there, text a secret's screen or the
`high` tier keeps from a reader the row has; the row keeps its length under
`_withheld`. An argument named for a SHA-256 (`if_match_sha256`) is left out
of any call, and of an answer only `skill.get`'s `content_sha256` is kept
(`project_result`): such a hash of a stored text confirms a guess of the text.

Pure: no I/O, never raises on odd input (a projection failure must not drop
the event). Bounded: at most `_MAX_ENTRIES` keys, each value bounded.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final

from pydantic import BaseModel
from pydantic.fields import FieldInfo

from server.auth.directory import DirectoryNotWired, directory
from server.core.credential_fields import alias_keys, without_credentials
from server.core.fresh import outcome as fresh_outcome
from server.core.listed_names import LINE_PLACE_CHARS, line_place
from server.core.operation_privacy import PRIVATE_STATUSES
from server.core.request_work import IDEMPOTENT_ANSWERS
from server.observability.audit import is_vocabulary, marks_credential, names_a_hash
from server.operations.arguments import CARRIED_KEYS, IDENTITY_KEYS, known_fields
from server.operations.base import LEDGER_HIDDEN, WITHHELD_READ_CHARS, LedgerWithheld
from server.operations.toolsets import ASSISTANT_FOUND_FIELD, named_toolset
from server.settings.catalog import DOC_SETS_CEILING

# Copied verbatim (bounded). Names, not values — `pattern` is an
# operator-authored regex, `path` a repo-relative file path, `name` a
# schema or procedure name; none is conversation text.
IDENTIFIER_KEYS: frozenset[str] = frozenset(
    {
        "memory_key",
        # The dashboard's paint telemetry (ui.vitals) — a route
        # id, milliseconds, counts and a build hash; never text.
        "route",
        "lcp_ms",
        "long_task_ms",
        "inp_ms",
        "dom_nodes",
        # insights.query: how many rows the statement returned, and the
        # statement's digest, which a restricted namespace keeps when it drops
        # the `sql` text key; the assistant's citation check reads it.
        "row_count",
        "sql_digest",
        "api_calls",
        "api_ms",
        "build",
        "cold",
        # The mentor's hint code on a response (`out_hint_code`)
        # so adoption — a hinted op called later in the session — is a query.
        "hint_code",
        "memory_id",
        "memory_type",
        "target_key",
        "block_key",
        "thread_id",
        "message_id",
        "symbol_id",
        "symbol",
        "name",
        "path",
        "prefix",
        "pattern",
        "include_body",
        "definitions_partial",
        "source_uri",
        "source",
        # The registered source a request proved or a sync turn ran for: an id.
        "source_id",
        "subject",
        "entity",
        "category",
        "label",
        "status",
        "decision",
        # memory.set_from_messages: whether the capture asked to wait for its writer's
        # review, so the share of held captures is one GROUP BY away.
        "proposed",
        # A fixed word only where the op declares one (`_VOCABULARY_KEYS`).
        "outcome",
        "kind",
        "scope",
        # search.query: the corpora a call selected and how much of its coverage block it
        # asked for, so the share of narrowed searches is one GROUP BY away.
        "sections",
        "coverage",
        "search_mode",
        # A search's order and the date its window compares, each one of a fixed set of
        # words.
        "order",
        "date",
        # A search's enum and numeric knobs, never text: whether a literal matched as a
        # whole identifier, whether every query word must match, whether the literal
        # passes ran, the similarity floor asked for, whether copies fold and one hit
        # per document is kept, the ranking preferences and whether the rewrite leg was
        # asked for.
        "contains_whole",
        "match",
        "literal",
        "min_similarity",
        "dedupe",
        "collapse_documents",
        "prefer",
        "rewrite",
        # Whether a knowledge.get read its documents from their sources too.
        "fresh",
        # A search's hit text window, a bounded number, and any op's `format`: the name
        # of a reply's or a rendering's form (`table`, `csv`, `patch`, `markdown`) or of
        # the format a file was extracted as. Most ops take one of a closed set;
        # `profile.render` takes a plain string and refuses any but its two, so its row
        # may hold other text a caller sent there, clipped as every identifier is.
        "snippet_chars",
        "format",
        # The answer fields a read keeps (`fields`), by name: words of the op's own
        # schema, so the row shows which projection the read was asked for. Only a list
        # is kept (`NAME_LIST_KEYS`).
        "fields",
        # How many top per-item hits a search asked to recheck live, as sent; a bounded number.
        # A request that rechecked a hit read mirrored copies, so its marked row drops it.
        "recheck_permissions",
        # The facet fields a search counted: field names a source profile declares, never
        # values (`facets`, whose values may name people, is not one).
        "facet_counts",
        "as_of",
        "as_of_basis",
        "from_org",
        "from_namespace",
        "consumer",
        "traffic_class",
        "role",
        "relation",
        "top_k",
        "limit",
        "token_budget",
        "depth",
        # memory.ask per-request pins of two deployment defaults: the
        # answer-length default and the routing prior's
        # threshold a call asked for, so an A/B's arms separate in the ledger
        # (`consistency`, the judge-mode pin, is already projected).
        "default_answer_chars",
        "route_prior_max_cheap",
        # memory.ask mid-tier pins: which model and routes a
        # call asked for, so the arms of an A/B separate in the ledger.
        "mid_model",
        "mid_routes",
        "offset",
        # The position a call that continues a cut reply reads from, and how far into
        # the item there, which only a `cut.next` sends: a count of a read's calls counts
        # the first page alone.
        "reply_offset",
        "reply_item_offset",
        "char_limit",
        "ttl_seconds",
        "weight",
        "confidence",
        "pinned",
        "rerank",
        "classify",
        "observation_date",
        "valid_at",
        "tags",
        "memory_ids",
        "locations",
        # result-side identifiers (project_result): what a call returned
        "version",
        # The repair CLI's ledger row carries its counts
        # (`scanned` is already listed with the expiry sweep's)
        "written",
        "repaired",
        "raw_string",
        "double_encoded",
        "unclassified",
        # A knowledge write's guard and whether the live revision was another, so the
        # share of guarded writes and of their conflicts is one GROUP BY away.
        "expected_revision",
        "conflict",
        "duplicate_of",
        # What the write-time check decided and whether the
        # call wrote anything — `out_conflict_verdict='merge'` +
        # `out_noop='true'` is the noop row; dry_run is the argument.
        "conflict_verdict",
        "noop",
        # Whether an outcome label landed on a row (`memory.outcome` answers false for a
        # row it did not find), so a label counts only when it did.
        "recorded",
        # The write's advice to the agent about its VALUE
        # (today "value is base64-encoded (…)"), so the share of agents that
        # encode is one GROUP BY on the prefix.
        "advisories",
        "tombstoned",
        "removed",
        "run_id_created",
        "trace_run_id",
        # memory.ask routing outcome: which tier and
        # reading depth answered, so the fire rates are one GROUP BY away.
        "route_tier",
        "route_reason",
        "escalated",
        "deep_fired",
        "deep_reason",
        "deep_first",
        # The exact-prompt response cache's hit and
        # miss counts for the call (memory.ask's synthesis family; the
        # extractor's calls on set_from_messages), and the sha256 keys of the
        # rendered extractor prompts (no text) — the repeat share offline.
        "llm_cache_hits",
        "llm_cache_misses",
        "extract_prompt_keys",
        # memory.ask prompt: the synthesis-call count and the answering
        # model's prompt-cache counters and dollars, so the cached share on asks
        # with two or more synthesis calls and the strong-tier $/ask are one
        # GROUP BY away.
        "synth_calls",
        "synth_input_tokens",
        "synth_cached_input_tokens",
        "synth_cache_write_tokens",
        "synth_cost_usd",
        # memory.ask exact-prompt response cache: the
        # request pin (`llm_cache`, args side) and, on the result, whether the
        # cache wrapped the ask at all (`out_llm_cache` — the pin, the class
        # policy or the deployment default, whichever applied) and the dollars
        # a hit did not spend. The hit / miss counts (`llm_cache_hits`,
        # `llm_cache_misses`) are projected beside `deep_first` above, so
        # hits and misses are readable per ask.
        "llm_cache",
        "llm_cache_saved_usd",
        # memory.ask facet completion: rows the key-facet
        # sweep added, so the step's fire rate on list questions is measurable.
        "facet_memories_added",
        # memory.outline: size of the user's profile block.
        "profile_chars",
        # Identifier chase hops and rows on memory.ask.
        "identifier_chase_hops",
        "identifier_chase_added",
        # memory.link stored `related_to` for an empty relation.
        "relation_defaulted",
        # The trajectory planes report their outcomes: what an
        # observation holds, whether procedure.match hit, whether an ask
        # rejected its premise — each one GROUP BY away.
        "tool_name",
        "has_error",
        "narrative_chars",
        # Why observe.record stored a row content-less.
        "skipped_reason",
        "matched",
        "procedure_key",
        "premise_conflict",
        # memory.ask premise line: the synthesizer's verdict.
        "premise_verdict",
        # memory.ask attribution note: fired or not.
        "attribution_note",
        # memory.ask answer-vs-citation verdict: the label
        # and D-SMART score are identifiers of the answer's standing, not text.
        "consistency",
        "consistency_score",
        "deep_chars",
        "code_hits",
        # memory.ask synthesis-pool composition.
        "pool_facts",
        "pool_chunks",
        # memory.ask prompt block accounting: one map,
        # rendered `block=tokens,…` largest first (`extractKeyValuePairs`
        # reads it back), so the per-block share of the strong prompt is one
        # GROUP BY away without a key per block.
        "prompt_blocks",
        "context_tokens_est",
        "context_trimmed",
        # memory.search / memory.ask retrieval outcome: the
        # wild abstain rate, its code, the fallback legs that fired and the
        # calibrated risk, so one GROUP BY on agent_events answers "how often
        # does search abstain here".
        "abstain",
        "abstain_code",
        "fallback_rounds_used",
        "retrieval_risk",
        "retrieval_confidence",
        "route_agreement",
        "summary_hits",
        "top_k_ceiling",
        # Whether the read's recall credit was written
        # (`credited` | `not_credited (<reason>)`); absent on evaluation reads.
        "reinforcement",
        # What the caller could have paged to, and whether it did.
        "candidates_total",
        # Share of the returned window that is verbatim chunks
        "chunk_share",
        "page_offset",
        # scope and mode knobs: how wide a read was. Without
        # them a row says WHAT was asked but not how wide the read was, so
        # "which agent reads namespace-wide with top_k 30" is unanswerable.
        "read_scope",
        "read_user_id",
        "namespace_scope",
        "personalization",
        "decompose",
        "world_knowledge",
        "allow_synthesis",
        # memory.apply / memory.lock / memory.set lifecycle knobs
        "action",
        "mode",
        "on_expire",
        "dry_run",
        "revive",
        "include_expired",
        # result-side: how the answer was produced (abstain / abstain_code are
        # codes; abstain_reason is free text and stays off the row)
        "grounding",
        "decomposed_parts",
        "pending_evidence",
        "pending_extraction",
        # What the fail-open legs swallowed / the pool width
        "decompose_failed",
        "pool_k",
        # Whether the write's valid_at came from the caller or
        # the request time, so undated rows have a per-agent cause
        "observation_date_source",
        # Facts written as time-bounded foresight per extraction
        "foresight",
        # Memories retired on the user's request to forget
        "forgotten",
        # Requests to forget read from the user's sentences
        "forget_requests",
        # Rows written as another person's, from the sentence's subject
        "about_other",
        # The user's facts read from the assistant's premises
        "premise_facts",
        # How set_from_messages cut the session and into how
        # many extraction calls — the segmentation fire rate on the ledger
        "segments",
        "segmenter",
        # expiry sweep counts (worker rows, kind='worker')
        "scanned",
        "demoted",
        "anonymized",
        "locked_skipped",
        "moved_skipped",
        "failed",
        "timeline_rows",
        "count_recomputed",
        # Which procedures a context.pack put in front of the
        # agent — the shown side of a ledger-derived utility.
        "procedure_keys",
        "procedure_keys_withheld",
        # knowledge.citations.check: how many citations got each verdict and each
        # reason, as `name=count` pairs, so the verdict mix of a deployment is a query.
        "verdict_counts",
        "reason_counts",
        # memory.instructions_plan: whether the call only counted rules (the session-start
        # offer's refresh) and when the plugin last printed that offer, so offer → plan
        # conversion is one query.
        "count_only",
        "offer_shown_at",
        # memory.for_file: the document tokens the calling plugin printed in the session
        # so far, the hook budget metric.
        "session_document_tokens",
    }
)

# The identifier keys that name nothing a namespace holds: a measurement, a count, a flag,
# a mode, or one of a fixed set of words. The row of a call that no check placed in a
# namespace keeps these of its arguments and no other (`ledger_arguments` of the
# transports). Every other identifier key is a key, an id, a path, a prefix, a pattern, a
# symbol, a name, a subject, an entity, a source, a source org or namespace, a date a
# stored row states, a digest of stored content, or a word its writer chose, and is left
# out there with every text key. A test lists the keys left out, so a new identifier key
# is classified when it is added.
UNPLACED_ROW_KEYS: frozenset[str] = frozenset(
    {
        # The dashboard's paint telemetry.
        "route",
        "lcp_ms",
        "long_task_ms",
        "inp_ms",
        "dom_nodes",
        "api_calls",
        "api_ms",
        "build",
        "cold",
        # Who called, in the client's own tag, and the class the call ran in.
        "consumer",
        "traffic_class",
        # How much was asked for.
        "recheck_permissions",
        "limit",
        "offset",
        "page_offset",
        "reply_offset",
        "reply_item_offset",
        "top_k",
        "top_k_ceiling",
        "token_budget",
        "char_limit",
        "snippet_chars",
        "depth",
        "ttl_seconds",
        "weight",
        "confidence",
        "default_answer_chars",
        "route_prior_max_cheap",
        "expected_revision",
        "session_document_tokens",
        "offer_shown_at",
        # Flags and modes of the call.
        "action",
        "mode",
        "kind",
        "role",
        "scope",
        "status",
        "decision",
        "outcome",
        "sections",
        "coverage",
        "search_mode",
        "format",
        "order",
        "date",
        "contains_whole",
        "match",
        "literal",
        "min_similarity",
        "dedupe",
        "collapse_documents",
        "prefer",
        "rewrite",
        "fresh",
        "read_scope",
        "namespace_scope",
        "as_of",
        "as_of_basis",
        "personalization",
        "decompose",
        "world_knowledge",
        "allow_synthesis",
        "consistency",
        "rerank",
        "classify",
        "pinned",
        "proposed",
        "revive",
        "dry_run",
        "count_only",
        "include_body",
        "include_expired",
        "on_expire",
        "llm_cache",
        "deep_first",
        "mid_model",
        "mid_routes",
        # What the call did, as counts, flags and codes.
        "row_count",
        "hint_code",
        "definitions_partial",
        "conflict",
        "conflict_verdict",
        "noop",
        "recorded",
        "tombstoned",
        "removed",
        "written",
        "repaired",
        "raw_string",
        "double_encoded",
        "unclassified",
        "route_tier",
        "route_reason",
        "escalated",
        "deep_fired",
        "deep_reason",
        "deep_chars",
        "llm_cache_hits",
        "llm_cache_misses",
        "llm_cache_saved_usd",
        "synth_calls",
        "synth_input_tokens",
        "synth_cached_input_tokens",
        "synth_cache_write_tokens",
        "synth_cost_usd",
        "facet_memories_added",
        "profile_chars",
        "identifier_chase_hops",
        "identifier_chase_added",
        "relation_defaulted",
        "has_error",
        "narrative_chars",
        "skipped_reason",
        "matched",
        "premise_conflict",
        "premise_verdict",
        "attribution_note",
        "consistency_score",
        "code_hits",
        "pool_facts",
        "pool_chunks",
        "pool_k",
        "prompt_blocks",
        "context_tokens_est",
        "context_trimmed",
        "abstain",
        "abstain_code",
        "fallback_rounds_used",
        "retrieval_risk",
        "retrieval_confidence",
        "route_agreement",
        "summary_hits",
        "reinforcement",
        "candidates_total",
        "chunk_share",
        "grounding",
        "decomposed_parts",
        "decompose_failed",
        "pending_evidence",
        "pending_extraction",
        "observation_date_source",
        "foresight",
        "forgotten",
        "forget_requests",
        "about_other",
        "premise_facts",
        "segments",
        "segmenter",
        "scanned",
        "demoted",
        "anonymized",
        "locked_skipped",
        "moved_skipped",
        "failed",
        "timeline_rows",
        "count_recomputed",
        "verdict_counts",
        "reason_counts",
    }
)

# Digested, never stored. Conversation content, questions, rationale.
TEXT_KEYS: frozenset[str] = frozenset(
    {
        "value",
        "content",
        "text",
        "query",
        # insights.query's statement: its digest and length, never the text.
        "sql",
        "question",
        "description",
        "reason",
        "rationale",
        "reasoning",
        "title",
        "situation",
        "messages",
        "goal",
        "user_request",
        "final_response",
        "summary",
        "notes",
        "instructions",
        "body",
        "diff",
        "code",
        # knowledge.citations.check: each citation carries the quoted words.
        "citations",
        # The literal text a search's hits must hold.
        "contains",
    }
)

# Stored as their count: the names a search filters by may name a customer or a team,
# the refs it excludes name memory keys, and the namespaces a search names may be ones the
# caller cannot read, which no row names. `items`, the entries a call of any op sends as
# one list (the documents a `knowledge.get` reads, the rows of a bulk write or a push), is
# how many it sends, and `live_sources`, the connected sources a `knowledge.search` asks,
# how many it searched beside the documents.
COUNTED_KEYS: frozenset[str] = frozenset(
    {"sources", "kinds", "exclude", "namespaces", "items", "live_sources"}
)

# Identifier keys kept only as a list of names: `memory.record.write` takes `fields` as
# a map of record values, which no row holds.
NAME_LIST_KEYS: frozenset[str] = frozenset({"fields"})

_MAX_IDENT_CHARS = 200
_MAX_LIST_ITEMS = 20
# A numeric map (`prompt_blocks`: up to 17 named blocks with
# four- or five-digit values) renders as `name=value` pairs, largest first,
# under its own bound: at 200 the smallest blocks fell off the row.
_MAX_MAP_CHARS = 400
_MAX_ENTRIES = 32
# The result side has its own, larger budget: memory.ask's output carries 35
# identifier keys, and a shared cap of 32 would silently drop the
# alphabetically-late `source`, `summary_hits` and `timeline_rows` — `source`
# being the key every ask analysis filters on. tests/unit/test_event_args.py
# pins that every identifier key of MemoryAskOutput fits.
_MAX_RESULT_ENTRIES = 64


def _digest(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _canonical(value: Any) -> str:
    """Deterministic text for a value of any shape (dicts key-sorted)."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:  # noqa: BLE001 — never let a weird value drop the event
        return repr(value)


def _clip(text: str, limit: int = _MAX_IDENT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _identifier(value: Any) -> str | None:
    """Render an identifier-class value. Scalars verbatim, short lists joined,
    anything else is not an identifier and is skipped."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, str)):
        return _clip(str(value))
    if isinstance(value, (list, tuple)):
        items = [
            str(v) for v in list(value)[:_MAX_LIST_ITEMS] if isinstance(v, (str, int, float, bool))
        ]
        if not items:
            return None
        more = len(value) - len(items)
        joined = ",".join(items) + (f",+{more}" if more > 0 else "")
        return _clip(joined)
    if isinstance(value, dict):
        return _numeric_map(value)
    # dates and other objects with a stable str
    if hasattr(value, "isoformat"):
        try:
            return _clip(value.isoformat())
        except Exception:  # noqa: BLE001 — a projection failure never drops the event
            return None
    return None


def _identifier_of(key: str, value: Any) -> str | None:
    """`value` rendered as the identifier `key` names, None for a key of
    `NAME_LIST_KEYS` whose value is not a list."""
    if key in NAME_LIST_KEYS and not isinstance(value, (list, tuple)):
        return None
    return _identifier(value)


def _numeric_map(value: dict[Any, Any]) -> str | None:
    """A map of numbers as `k=v,k=v`, largest value first
    then by name — the `out_stage_ms` shape, which ClickHouse reads back
    with `extractKeyValuePairs(x, '=', ',')`. A map with any non-numeric
    value, or an empty one, is not an identifier and is skipped."""
    items: list[tuple[str, int | float]] = []
    for k, v in value.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        items.append((str(k), v))
    if not items:
        return None
    items.sort(key=lambda kv: (-kv[1], kv[0]))
    text = ",".join(f"{k}={v:g}" if isinstance(v, float) else f"{k}={v}" for k, v in items)
    if len(text) <= _MAX_MAP_CHARS:
        return text
    return text[: _MAX_MAP_CHARS - 1] + "…"


def _text(value: Any) -> str | None:
    if value is None:
        return None
    payload = _canonical(value)
    if payload == "":
        return None
    return f"sha256:{_digest(payload)}/{len(payload)}"


def text_digest(value: Any) -> str:
    """The ledger's `sha256:<hex>/<length>` for a text-class argument, '' for none."""
    return _text(value) or ""


# The mark `redact_args` adds to the arguments of a call addressed at a restricted
# namespace.
_RESTRICTED = "_restricted"
# The entry that names each field a row withholds by its mark, with its length
# (`project_args`).
WITHHELD_KEY = "_withheld"


def namespace_is_restricted(org: str, namespace: str) -> bool:
    """Whether a ledger row of (`org`, `namespace`) keeps no text: the directory's cached
    check (no I/O). A process with no directory wired cannot tell, and says True."""
    try:
        return directory().is_restricted_cached(org, namespace)
    except DirectoryNotWired:
        return True


def redact_args(raw_args: dict[str, Any] | None, org: str, namespace: str) -> dict[str, Any] | None:
    """The request arguments with every text-class value removed when the
    addressed namespace is restricted; unchanged otherwise. Identifiers
    (memory_key, path, pattern, …) stay: they are names, not content, and
    the ledger needs them to attribute the read. The check is
    `namespace_is_restricted`."""
    if not raw_args or not org or not namespace:
        return raw_args
    if not namespace_is_restricted(str(org), str(namespace)):
        return raw_args
    out = {k: v for k, v in raw_args.items() if k not in TEXT_KEYS}
    out[_RESTRICTED] = 1
    return out


# The keys a call carries whatever its op declares: its identity, the keys the transports
# read, and the mark `redact_args` adds.
_ANY_OP_KEYS = CARRIED_KEYS | {_RESTRICTED}


def _read_of_any_op(key: Any, value: Any) -> bool:
    """Whether `value` under `key`, one of `_ANY_OP_KEYS`, is one the server reads there
    whatever the op declares: under the key of the mark, the mark as `redact_args` writes
    it; under an identity key or a key the transports read, text, a number, a switch or
    nothing. Nothing reads an object or a list there, which can be a whole call,
    credential and all: every input model that declares such a key refuses one."""
    if key == _RESTRICTED:
        return type(value) is int and value == 1
    return value is None or isinstance(value, (str, int, float))


def _declared(model: type[BaseModel]) -> frozenset[str]:
    """The names `model` reads an argument under. A model that keeps undeclared arguments
    declares none here: nothing says which of them is a credential."""
    return known_fields(model, include_forbidden=True) or frozenset()


# Identifier keys an argument is kept verbatim under only where the op's model declares
# the field a fixed set of words (`memory.outcome`'s `outcome`). Under another op the same
# name holds the caller's text (`decision.record`'s `outcome`), kept as a text is, or an
# object (`task.complete`'s), which is not rendered.
_VOCABULARY_KEYS: Final = frozenset({"outcome", "connectivity"})


@functools.cache  # by the model class: its fields are fixed once it is defined
def _vocabulary_fields(model: type[BaseModel] | None) -> frozenset[str]:
    """The keys of `_VOCABULARY_KEYS` that `model` declares as a Literal or an Enum."""
    if model is None:
        return frozenset()
    return frozenset(
        key
        for name, info in model.model_fields.items()
        if is_vocabulary(info.annotation)
        for key in _field_keys(info, name)
        if key in _VOCABULARY_KEYS
    )


def _field_keys(info: FieldInfo, name: str) -> tuple[str, ...]:
    """The keys a field of an input model is read under: its name and each alias."""
    return (name, *alias_keys(info.alias), *alias_keys(info.validation_alias))


@functools.cache  # by the model class: its fields are fixed once it is defined
def _ledger_hidden(model: type[BaseModel]) -> frozenset[str]:
    """The keys of the fields of `model` marked `LEDGER_HIDDEN`: each under its name and
    each key an alias of it reads."""
    return frozenset(
        key
        for name, info in model.model_fields.items()
        if any(m is LEDGER_HIDDEN for m in info.metadata)
        for key in _field_keys(info, name)
    )


@functools.cache  # by the model class: its fields are fixed once it is defined
def _ledger_withheld(model: type[BaseModel]) -> tuple[tuple[str, LedgerWithheld], ...]:
    """Each key of a field of `model` marked `LedgerWithheld`, with its mark."""
    return tuple(
        (key, mark)
        for name, info in model.model_fields.items()
        for mark in info.metadata
        if isinstance(mark, LedgerWithheld)
        for key in _field_keys(info, name)
    )


def _withholds(mark: LedgerWithheld, value: Any, text: str) -> bool:
    """Whether `mark` withholds `value`, `text` being its canonical form: unread past
    `WITHHELD_READ_CHARS`, and whenever its check fails, so an odd value never keeps a
    digest the check would have withheld."""
    if len(text) > WITHHELD_READ_CHARS:
        return True
    try:
        return bool(mark.when(value))
    except Exception:  # noqa: BLE001 — a check that cannot read the value withholds it
        return True


def _withheld(sent: dict[Any, Any], model: type[BaseModel]) -> dict[Any, int]:
    """The keys of `sent` whose field `model` marks `LedgerWithheld` and whose mark
    withholds the value sent there, each with the length of that value's canonical form.
    A null holds no text and stays."""
    out: dict[Any, int] = {}
    for key, mark in _ledger_withheld(model):
        if sent.get(key) is None or key in out:
            continue
        text = _canonical(sent[key])
        if _withholds(mark, sent[key], text):
            out[key] = len(text)
    return out


def _without_hashes(value: Any) -> Any:
    """`value` without each key named for a SHA-256 (`audit.names_a_hash`), at any depth of
    its objects and lists: an entry's hash (`conflicts.bulk_accept`'s
    `items[].memory_sha256`) would stay inside the digest of the list that holds it."""
    if isinstance(value, dict):
        return {k: _without_hashes(v) for k, v in value.items() if not names_a_hash(k)}
    if isinstance(value, list):
        return [_without_hashes(v) for v in value]
    return value


def _read(
    raw: dict[Any, Any], model: type[BaseModel] | None
) -> tuple[dict[Any, Any], dict[Any, int]]:
    """`read_args(raw, model)`, and the keys it withheld by their mark (`_withheld`).
    An argument named for a SHA-256 (`if_match_sha256`, `approved_sha256`, a suite
    result's `content_sha256`), at any depth, is left out under any op, declared or not:
    it holds a hash the server answered of a stored text."""
    unhashed = without_credentials(model, raw, keep=_ANY_OP_KEYS)
    sent: dict[Any, Any] = _without_hashes(unhashed)
    if model is None:
        return sent, {}
    known = _declared(model)
    hidden = _ledger_hidden(model)
    # A model that marks a field `LEDGER_HIDDEN` drops every argument it does not declare.
    drops_undeclared = bool(hidden)
    # Measured as sent: a withheld value keeps its own length, a hash inside it included.
    withheld = _withheld(unhashed, model)
    kept = {
        key: value
        for key, value in sent.items()
        if key not in hidden
        and key not in withheld
        and (
            _read_of_any_op(key, value)
            if key in _ANY_OP_KEYS
            else key in known
            or not (drops_undeclared or (isinstance(key, str) and marks_credential(key)))
        )
    }
    return kept, withheld


def withholds_text(raw: dict[Any, Any], model: type[BaseModel]) -> bool:
    """Whether the row of a call of an op whose input model is `model`, sent `raw`,
    withholds a field by its `LedgerWithheld` mark."""
    try:
        return bool(_read(raw, model)[1])
    except Exception:  # noqa: BLE001 — a call that cannot be read is taken to withhold one
        return True


def read_args(raw: dict[Any, Any], model: type[BaseModel] | None) -> dict[Any, Any]:
    """The arguments `raw` of a call that the map of its row is built from, `model` being
    the input model of the op called. Left out:

    - the fields `model` marks as carrying a credential, at any depth;
    - the fields it marks `LEDGER_HIDDEN`;
    - each field it marks `LedgerWithheld` whose mark withholds the text sent there
      (`_withheld`): a secret's screen or tier would keep that text from a reader the row
      has, so the row keeps only its length (`project_args`);
    - every argument named for a SHA-256 (`audit.names_a_hash`), at any depth, whatever
      `model` carries;
    - every argument `model` does not declare, when it carries a credential or marks a
      field `LEDGER_HIDDEN`, since a value sent under another name than its field's lands
      there; and, whatever `model` carries, an undeclared argument whose name marks a
      credential (`audit.marks_credential`).

    A key of `_ANY_OP_KEYS` stays, whether `model` declares it or not, with a value the
    server reads there (`_read_of_any_op`), and is left out with any other. With no
    `model`, `raw` without its arguments named for a SHA-256."""
    return _read(raw, model)[0]


def declared_args(raw: dict[Any, Any], model: type[BaseModel]) -> dict[Any, Any]:
    """`raw` without every argument `model` does not declare but the keys of
    `_ANY_OP_KEYS`, which `read_args` keeps or leaves out by their value. For a call that
    holds another call (`policy.check`): what it sends under a name its model does not
    declare can be that call, credential and all, and no model reads it."""
    known = _declared(model)
    return {key: value for key, value in raw.items() if key in known or key in _ANY_OP_KEYS}


def held_args(raw: dict[Any, Any], model: type[BaseModel]) -> dict[Any, Any]:
    """`read_args` of a call that another call holds (the `args` of a `policy.check`),
    without the keys of `_ANY_OP_KEYS` that `model` does not declare: the server reads
    those of the call it serves, never of a call that one holds. One `model` declares
    stays as `read_args` keeps it, with a value the server reads there."""
    known = _declared(model)
    return read_args(
        {key: value for key, value in raw.items() if key in known or key not in _ANY_OP_KEYS},
        model,
    )


# The fields of a links read (`knowledge.get` with `links`, a search's `expand.links`) its
# row keeps: knobs, and how many relations it named; never a relation name, an address or
# the cursor. A knob is kept only with a value `LinksRequest` takes, one of its choices or
# a whole number, so a refused request's text never reaches the row.
_LINKS_CHOICES: dict[str, tuple[str, ...]] = {
    "authority": ("strong", "all"),
    "direction": ("out", "in", "both"),
}
_LINKS_KNOBS = ("authority", "depth", "direction", "limit")


def _links_knob(name: str, value: Any) -> bool:
    """Whether `value` is one the `name` knob of a links request takes."""
    if name in _LINKS_CHOICES:
        return value in _LINKS_CHOICES[name]
    return isinstance(value, int) and not isinstance(value, bool)


def _links_arg(value: Any) -> str | None:
    """A links request as `authority=..,depth=..,direction=..,limit=..,relations=<n>`,
    each knob it sent with a value the request takes."""
    if not isinstance(value, dict):
        return None
    parts = [
        f"{k}={_clip(str(value[k]))}"
        for k in _LINKS_KNOBS
        if k in value and _links_knob(k, value[k])
    ]
    if isinstance(value.get("relations"), list):
        parts.append(f"relations={len(value['relations'])}")
    return ",".join(parts) or "default"


def project_args(raw: Any, model: type[BaseModel] | None) -> dict[str, str]:
    """Return the bounded `args` map for one request's arguments.

    Accepts anything (a dict body, a pydantic model already dumped, or
    garbage) and always returns a plain `dict[str, str]`. `model` is the input
    model of the op called, None for a name no op has: what `read_args` leaves
    out of its arguments is left out before anything is digested or rendered.
    A field it withholds by its mark is named under `WITHHELD_KEY` with its
    length (`name=<chars>`), and nothing else of it is kept.
    """
    if not isinstance(raw, dict) or not raw:
        return {}
    out: dict[str, str] = {}
    try:
        sent, withheld = _read(raw, model)
        # The identity keys are columns of the row, never part of the map.
        stripped = {k: v for k, v in sent.items() if k not in IDENTITY_KEYS}
        if stripped:
            out["_sha256"] = _digest(_canonical(stripped))
        if lengths := _numeric_map({str(k): n for k, n in withheld.items()}):
            out[WITHHELD_KEY] = lengths
        for key in sorted(stripped):
            if len(out) >= _MAX_ENTRIES:
                break
            value = stripped[key]
            rendered: str | None
            if key == "connectivity":
                # A refused request can still have an arbitrary string under this name.
                rendered = (
                    value
                    if key in _vocabulary_fields(model)
                    and isinstance(value, str)
                    and value in ("off", "support", "pagerank", "weighted")
                    else None
                )
            elif key == "links":
                rendered = _links_arg(value)
            elif key == "expand":  # a search's links request, under `links`
                rendered = _links_arg(value.get("links")) if isinstance(value, dict) else None
            elif key in IDENTIFIER_KEYS and (
                key not in _VOCABULARY_KEYS or key in _vocabulary_fields(model)
            ):
                rendered = _identifier_of(key, value)
            elif key in TEXT_KEYS or (key in _VOCABULARY_KEYS and isinstance(value, str)):
                rendered = _text(value)
            elif key in COUNTED_KEYS:
                rendered = str(len(value)) if isinstance(value, (list, tuple)) else None
            else:
                continue
            if rendered is not None:
                out[str(key)] = rendered
    except Exception:  # noqa: BLE001 — projection must never drop the event
        return out
    return out


RESULT_PREFIX = "out_"

_MAX_ERROR_CHARS = 200
_QUOTED_RE = re.compile(r"'[^']*'|\"[^\"]*\"")
# Exceptions whose quoted span is a Python identifier or dotted module path,
# never caller text: NameError("name 'x' is not defined"),
# UnboundLocalError("cannot access local variable 'x' …"),
# ImportError("cannot import name 'f' from 'pkg.mod'"). Redacting those makes
# the row unreadable, so a quoted span is kept when it is identifier-shaped;
# anything else in the same message is still redacted.
_IDENTIFIER_ERRORS = frozenset(
    {"NameError", "UnboundLocalError", "ImportError", "ModuleNotFoundError", "AttributeError"}
)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def bounded_error(error: BaseException | str) -> tuple[str, str]:
    """`(error_class, message)` for a failed request's ledger row.

    The class is the exception type's name (`str` for a plain
    message). The message is the FIRST line only, quoted spans replaced by
    `'…'` so a value the caller sent never lands on the row through an
    exception that echoed it, whitespace collapsed, cut at 200 characters.
    Never raises.
    """
    try:
        cls = type(error).__name__ if isinstance(error, BaseException) else "str"
        text = str(error) if isinstance(error, BaseException) else error
        first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
        if cls in _IDENTIFIER_ERRORS:
            first = _QUOTED_RE.sub(
                lambda m: m.group(0) if _IDENT_RE.match(m.group(0)[1:-1] or "-") else "'…'",
                first,
            )
        else:
            first = _QUOTED_RE.sub("'…'", first)
        first = " ".join(first.split())
        if len(first) > _MAX_ERROR_CHARS:
            first = first[: _MAX_ERROR_CHARS - 1] + "…"
        return cls, first
    except Exception:  # noqa: BLE001 — never drop the event over its error text
        return "unknown", ""


# What `validation_error_text` ends with when it leaves out an error that does not fit.
_MORE_ERRORS = "; …"


def _row_keeps(place: list[Any]) -> bool:
    """Whether an error text `bounded_error` bounds holds `place` as it is: written with
    `.` between its segments, within `LINE_PLACE_CHARS`, and holding nothing the bound
    changes (white space other than single spaces between words, a quote mark)."""
    text = ".".join(str(x) for x in place)
    return (
        len(text) <= LINE_PLACE_CHARS
        and " ".join(text.split()) == text
        and not ("'" in text or '"' in text)
    )


def validation_error_text(errors: Sequence[Mapping[str, Any]]) -> str:
    """`field: message` per pydantic error, '; '-joined, the failing field
    first so it survives `bounded_error`'s first-line, 200-character bound
    (a VALIDATION_FAILED row says which field). A field names each segment whole or not
    at all: a key, field name or label the bound would cut or change (`_row_keeps`) ends
    the field at its parent, and an index never ends it. A note after the field says so,
    as does the note a listed message ends with (`line_place`); the bound then cuts only
    the message. The errors after the first follow in order while each fits the bound
    whole: the text ends at the first that does not, and `; …` ends a text that leaves
    errors out. Takes the JSON-safe list `validation_errors()` builds for the 422 body, so
    the response and the two ledgers describe the failure in the same words, or a
    pydantic error's own `errors()`."""
    parts: list[str] = []
    for err in errors or []:
        if not isinstance(err, Mapping):
            continue
        said = str(err.get("msg") or err.get("type") or "invalid")
        at, note, msg = line_place(err.get("loc") or (), said, fits=_row_keeps)
        loc = ".".join(str(x) for x in at) or "body"
        parts.append(f"{loc}{note}: {msg}")
    text = parts[0] if parts else ""
    for count, part in enumerate(parts[1:], start=2):
        # Room for the mark the text ends with when a later error does not fit.
        mark = _MORE_ERRORS if count < len(parts) else ""
        if len(text) + len("; ") + len(part) + len(mark) > _MAX_ERROR_CHARS:
            return text + _MORE_ERRORS
        text += "; " + part
    return text


_CODE_RANK_COUNTS = (
    "connectivity_support",
    "connectivity_pagerank",
    "connectivity_weighted",
    "connectivity_seeds",
    "connectivity_reads",
    "connectivity_nodes",
    "connectivity_edges",
    "connectivity_compiler",
    "connectivity_candidates",
    "connectivity_ms",
    "connectivity_sampled",
    "connectivity_partial",
)
_SESSION_RANK_COUNTS = (
    "focus_paths",
    "focus_swaps",
    "delivered_ranges",
    "overlap_units",
    "overlap_swaps",
    "overlap_unavailable",
)


def _code_rank_columns(work: Any) -> dict[str, str]:
    """Preserve a skipped ranking separately from an answer with no instrumentation."""
    if not isinstance(work, dict):
        return {}
    graph = {key: work[key] for key in _CODE_RANK_COUNTS if key in work}
    session = {key: work[key] for key in _SESSION_RANK_COUNTS if key in work}
    if any(
        type(n) is not int or not 0 <= n <= 2**32 - 1 for n in (*graph.values(), *session.values())
    ):
        return {}
    out = {}
    for label, counters in (("code_rank", {"observed": 1, **graph}), ("session_rank", session)):
        if counters:
            packed = _numeric_map(counters)
            if not packed or packed.endswith("…"):
                return {}
            out[RESULT_PREFIX + label] = packed
    return out


def _retrieval_work_columns(work: Any) -> dict[str, str]:
    """The search response's own latency attribution (
    `retrieval_work.stage_ms` per handler stage, `loop_lag_ms` one event-loop
    scheduling sample), flattened onto the event so the ledger can say where a
    slow search spent its time — the shared process or the database — without
    a trace. Five bounded columns: the total, the largest stage by name and
    milliseconds, the loop lag, and the whole partition as
    `out_stage_ms` — `name=ms` pairs, largest first, whole milliseconds, cut
    at the identifier bound so the stages that matter survive the cut. Pure;
    anything odd yields nothing."""
    if not isinstance(work, dict) or not work:
        return {}
    out: dict[str, str] = {}
    try:
        lag = work.get("loop_lag_ms")
        if isinstance(lag, (int, float)) and not isinstance(lag, bool):
            out[RESULT_PREFIX + "loop_lag_ms"] = f"{float(lag):.2f}"
        stages = work.get("stage_ms")
        if isinstance(stages, dict) and stages:
            total = stages.get("total")
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                out[RESULT_PREFIX + "stage_total_ms"] = f"{float(total):.1f}"
            named = [
                (str(k), float(v))
                for k, v in stages.items()
                if k != "total" and isinstance(v, (int, float)) and not isinstance(v, bool)
            ]
            if named:
                top_name, top_ms = max(named, key=lambda kv: kv[1])
                out[RESULT_PREFIX + "stage_top"] = top_name[:_MAX_IDENT_CHARS]
                out[RESULT_PREFIX + "stage_top_ms"] = f"{top_ms:.1f}"
                named.sort(key=lambda kv: (-kv[1], kv[0]))
                packed = ",".join(f"{k}={int(round(v))}" for k, v in named)
                out[RESULT_PREFIX + "stage_ms"] = packed[:_MAX_IDENT_CHARS]
    except Exception:  # noqa: BLE001 — telemetry never drops the event
        return {}
    return out


def _doc_set_columns(result: Mapping[str, Any], *, names: bool) -> dict[str, str]:
    """`out_doc_sets` of an `insights.query` answer: its document sets, at most
    `DOC_SETS_CEILING`, as many as one request may name, as compact JSON `[{name,
    documents, from_mirrors, form, truncated, cut, resolve_ms}]`, `cut` the reason it was
    cut or null. Set names, counts and flags only; `names` False leaves the names out."""
    sets = result.get("doc_sets")
    entries: list[dict[str, Any]] = []
    for report in sets[:DOC_SETS_CEILING] if isinstance(sets, list) else ():
        if not isinstance(report, Mapping):
            continue
        cut = report.get("cut")
        entry = {"name": report.get("name")} if names else {}
        entry |= {
            "documents": report.get("documents"),
            "from_mirrors": report.get("from_mirrors"),
            "form": report.get("form"),
            "truncated": report.get("truncated"),
            "cut": cut.get("reason") if isinstance(cut, Mapping) else None,
            "resolve_ms": report.get("resolve_ms"),
        }
        entries.append(entry)
    if not entries:
        return {}
    return {RESULT_PREFIX + "doc_sets": json.dumps(entries, separators=(",", ":"))}


def _json_list(entries: list[Any]) -> str:
    return json.dumps([str(e) for e in entries], ensure_ascii=False, separators=(",", ":"))


def request_work_columns(work: Any) -> dict[str, str]:
    """The request's own work bag (`core.request_work`) flattened onto the row:
    `out_ch_statements`, `out_ch_read_rows`, `out_ch_read_bytes`, `out_ch_elapsed_ms` from
    the response summaries of every statement the request issued; `out_ch_refused`, its
    statements refused OVERLOADED, best-effort ones included (stream and heartbeat gates
    aside); `out_ch_share_wait_ms` and `out_ch_share_peak`, the longest wait for a slot of
    the pool's share and the most share slots held at once; `out_pg_statements`,
    `out_pg_elapsed_ms`, `out_pg_wait_ms` from the bag's pooled Postgres statements and wait;
    `out_provider_wait_ms`, its waits on model providers and live sources, which its Loom
    time leaves out;
    `out_injected_facts` / `out_injected_chunks` from identifier injection; `schema_skipped`
    — the tables a pending migration creates that a leg tried to read and continued without;
    `out_vector_fallback`, why a vector leg read a scan in place of a graph (`cold`),
    comma-joined;
    `out_marked_sections`, the knowledge hits it served ranked lower for an open mark on
    their section, a JSON array of `namespace|source_uri#section_key`;
    `out_document_sections`, the covering sections a memory.for_file answer printed, a
    JSON array of the same form; the five `out_*` figures of an assistant answer's quality
    trail, on its row however the request ends once its checks ran; `out_idempotent_replay`,
    how the call's idempotency key answered it (`replayed`, `committed` or `refused`);
    `writer_rule` and `writer_kind`, the writer rule and kind of the label a write computed;
    `out_screen_verdict`, `out_screen_spans` and `out_screen_revision`, the outbound screen
    it ran (never its text or a term); `reply_chars` and `cut`, the reply budget and its cut
    (`_reply_columns`); each of an assistant answer's facts as `out_<key>`
    (`_answer_fact_columns`); and, when the handler marked stages of its own and the result
    carries no `retrieval_work` partition (memory.ask), the `out_stage_ms` stage columns
    from the bag's partition. Pure; anything odd yields nothing; a bag that recorded
    nothing yields nothing."""
    if work is None:
        return {}
    out: dict[str, str] = {}
    try:
        n = int(getattr(work, "ch_statements", 0) or 0)
        if n > 0:
            out[RESULT_PREFIX + "ch_statements"] = str(n)
            out[RESULT_PREFIX + "ch_read_rows"] = str(int(getattr(work, "ch_read_rows", 0) or 0))
            out[RESULT_PREFIX + "ch_read_bytes"] = str(int(getattr(work, "ch_read_bytes", 0) or 0))
            elapsed = float(getattr(work, "ch_elapsed_ms", 0.0) or 0.0)
            out[RESULT_PREFIX + "ch_elapsed_ms"] = f"{elapsed:.1f}"
        refused = int(getattr(work, "ch_refused", 0) or 0)
        if refused > 0:
            out[RESULT_PREFIX + "ch_refused"] = str(refused)
        share_wait = float(getattr(work, "ch_share_wait_ms", 0.0) or 0.0)
        if share_wait > 0:
            out[RESULT_PREFIX + "ch_share_wait_ms"] = f"{share_wait:.1f}"
        share_peak = int(getattr(work, "ch_share_peak", 0) or 0)
        if share_peak > 0:
            out[RESULT_PREFIX + "ch_share_peak"] = str(share_peak)
        pg_statements = int(getattr(work, "pg_statements", 0) or 0)
        pg_wait_ms = float(getattr(work, "pg_wait_ms", 0.0) or 0.0)
        if pg_statements > 0 or pg_wait_ms > 0:
            out[RESULT_PREFIX + "pg_statements"] = str(pg_statements)
            pg_elapsed_ms = float(getattr(work, "pg_elapsed_ms", 0.0) or 0.0)
            out[RESULT_PREFIX + "pg_elapsed_ms"] = f"{pg_elapsed_ms:.1f}"
            out[RESULT_PREFIX + "pg_wait_ms"] = f"{pg_wait_ms:.1f}"
        provider_wait_ms = float(getattr(work, "provider_wait_ms", 0.0) or 0.0)
        if provider_wait_ms > 0:
            out[RESULT_PREFIX + "provider_wait_ms"] = f"{provider_wait_ms:.1f}"
        facts = int(getattr(work, "injected_facts", 0) or 0)
        chunks = int(getattr(work, "injected_chunks", 0) or 0)
        if facts or chunks:
            out[RESULT_PREFIX + "injected_facts"] = str(facts)
            out[RESULT_PREFIX + "injected_chunks"] = str(chunks)
        out.update(_list_columns(work) | _trail_columns(work))
        replay = getattr(work, "idempotent_replay", "")
        if isinstance(replay, str) and replay:
            out[RESULT_PREFIX + "idempotent_replay"] = replay
        out.update(
            _writer_columns(work)
            | _screen_columns(work)
            | _reply_columns(work)
            | _answer_fact_columns(work)
        )
    except Exception:  # noqa: BLE001 — telemetry never drops the event
        return {}
    return out


def _answer_fact_columns(work: Any) -> dict[str, str]:
    """An assistant answer's facts (`RequestWork.answer_facts`), each `out_<key>`: a key
    that is an identifier with a string value that is not empty, cut at `_MAX_MAP_CHARS`,
    not at the identifier bound, so a coverage legs entry keeps its 400-character form and
    its `,+N` tail."""
    facts = getattr(work, "answer_facts", None)
    if not isinstance(facts, dict):
        return {}
    return {
        RESULT_PREFIX + key: _clip(value, _MAX_MAP_CHARS)
        for key, value in facts.items()
        if isinstance(key, str) and key.isidentifier() and isinstance(value, str) and value
    }


def _list_columns(work: Any) -> dict[str, str]:
    """The bag's lists that are not empty, each as its column holds it."""
    out: dict[str, str] = {}
    skipped = getattr(work, "schema_skipped", None)
    if isinstance(skipped, list) and skipped:
        out["schema_skipped"] = _clip(",".join(str(t) for t in skipped[:_MAX_LIST_ITEMS]))
    fallback = getattr(work, "vector_fallback", None)
    if isinstance(fallback, list) and fallback:
        # bounded where it is noted: four reasons
        out[RESULT_PREFIX + "vector_fallback"] = ",".join(str(r) for r in fallback)
    marked = getattr(work, "marked_sections", None)
    if isinstance(marked, list) and marked:
        # JSON, as a source URI may hold a comma; bounded where it is noted (ten
        # entries, each URI cut at 160 characters)
        out[RESULT_PREFIX + "marked_sections"] = _json_list(marked)
    sections = getattr(work, "document_sections", None)
    if isinstance(sections, list) and sections:
        # bounded where it is noted: three entries, each URI cut at 160 characters
        out[RESULT_PREFIX + "document_sections"] = _json_list(sections)
    return out


def _writer_columns(work: Any) -> dict[str, str]:
    """The writer rule and kind a write's label noted (`request_work.note_writer`)."""
    names = ("writer_rule", "writer_kind")
    return {n: v for n in names if isinstance(v := getattr(work, n, ""), str) and v}


def _trail_columns(work: Any) -> dict[str, str]:
    """An assistant answer's quality trail (`request_work.note_answer_trail`), bounded where
    it is noted: eight `out_*` keys, each value 32 characters."""
    trail = getattr(work, "answer_trail", None)
    if not isinstance(trail, dict):
        return {}
    return {str(k): str(v) for k, v in trail.items()}


def _screen_columns(work: Any) -> dict[str, str]:
    """`out_screen_verdict`, `out_screen_spans` and `out_screen_revision`, the outbound
    screen the request ran (`request_work.note_screen`); none when it ran none."""
    names = ("screen_verdict", "screen_spans", "screen_revision")
    return {RESULT_PREFIX + n: v for n in names if isinstance(v := getattr(work, n, ""), str) and v}


def _reply_columns(work: Any) -> dict[str, str]:
    """`reply_chars`, the reply budget the request ran under, and `cut`, how its reply was
    cut (`<reason>:<dropped>:<clipped>`, followed by `:<live>:<true|false>` when it left
    out live hits, `reply_budget.ledger_cut`); each absent when there is none."""
    out: dict[str, str] = {}
    chars = getattr(work, "reply_chars", None)
    if isinstance(chars, int):
        out["reply_chars"] = str(chars)
    cut = getattr(work, "reply_cut", "")
    if isinstance(cut, str) and cut:
        out["cut"] = cut
    return out


def request_work_stage_columns(work: Any) -> dict[str, str]:
    """Use the ask partition or observed code stages when the result has no partition."""
    try:
        part = (work.partition() or work.code_stage_ms) if work is not None else {}
    except Exception:  # noqa: BLE001 — a projection failure never drops the event
        return {}
    if not part:
        return {}
    return _retrieval_work_columns({"stage_ms": part})


# The plane sections of a sectioned search's answer (`search.query`) whose hits say it
# answered a recall. `profile` is left out: it falls back to matching by meaning, so it
# answers nearly any query; so is `tracker`, the duplicate-check verdict on a defect
# report, which answers whether the defect is filed, not what is remembered.
_SEARCH_SECTIONS = ("memory", "knowledge", "conversations")


def _read_outcome_columns(result: dict[str, Any]) -> dict[str, str]:
    """Whether a read ANSWERED, not just whether it ran. A `memory.get`
    that misses and a `bulk_get` whose keys are not there both return 200 and
    land as `success = 1`, so the ledger alone cannot show misses. `out_found` (true/false) rides a
    single-row read; `out_found_n` / `out_missing_n` ride a bulk read, so a
    found rate per operation per agent is one aggregate over the ledger;
    `out_section_hits` rides a sectioned search, `out_hits` an assistant op's found list
    (`_hits_column`), and `out_served_n` how many items the reply carried, abstained or
    not (`_served_column`). Counts only — the keys themselves stay in the response."""
    out: dict[str, str] = {}
    found = result.get("found")
    if isinstance(found, bool):
        out[RESULT_PREFIX + "found"] = "true" if found else "false"
    missing = result.get("missing")
    results = result.get("results")
    if isinstance(missing, list) and isinstance(results, dict):
        out[RESULT_PREFIX + "found_n"] = str(len(results))
        out[RESULT_PREFIX + "missing_n"] = str(len(missing))
    # A sectioned search (`search.query`) answers with a hit list per plane and no top-level
    # `abstain`: the hits across its sections say whether it answered. A section that
    # abstained keeps its below-threshold hits as evidence; they are not an answer.
    sections = [sec for sec in (result.get(k) for k in _SEARCH_SECTIONS) if isinstance(sec, dict)]
    if any("results" in sec for sec in sections):
        hits = sum(
            len(sec["results"])
            for sec in sections
            if isinstance(sec.get("results"), list) and sec.get("abstain") is not True
        )
        out[RESULT_PREFIX + "section_hits"] = str(hits)
    return out


# The ops whose answer always carries a coverage block (`coverage_columns`).
COVERAGE_OPS: frozenset[str] = frozenset(
    {"search.query", "knowledge.search", "memory.search", "context.pack"}
)


def coverage_columns(result: Mapping[str, Any]) -> dict[str, str]:
    """An answer's coverage block on the ledger: `out_coverage_complete` (`true` or
    `false`) and `out_coverage_legs`, each leg as `leg=state` or `leg=state:reason`
    joined by `,` (`memory=searched,knowledge=partial:fanout_limit`), cut within
    `_MAX_MAP_CHARS` with `,+N` counting the legs left out. {} without a block. States,
    reasons and leg names only: a named live source's leg (`live:<name>`) is `live`."""
    coverage = result.get("coverage")
    if not isinstance(coverage, Mapping):
        return {}
    out: dict[str, str] = {}
    if isinstance(complete := coverage.get("complete"), bool):
        out[RESULT_PREFIX + "coverage_complete"] = "true" if complete else "false"
    entries: list[str] = []
    for leg in coverage.get("legs") or ():
        if not isinstance(leg, Mapping) or not leg.get("leg") or not leg.get("state"):
            continue
        name = str(leg["leg"]).split(":", 1)[0]
        reason = leg.get("reason")
        entries.append(f"{name}={leg['state']}" + (f":{reason}" if reason else ""))
    if entries:
        out[RESULT_PREFIX + "coverage_legs"] = _joined_within(entries, _MAX_MAP_CHARS)
    return out


# The ops whose knowledge leg names its reranker (`coverage.legs[].rerank`).
_RERANK_OPS: frozenset[str] = frozenset({"search.query", "knowledge.search"})


def _rerank_columns(result: Mapping[str, Any]) -> dict[str, str]:
    """The knowledge leg's reranker on the ledger: `out_rerank_endpoint` (its configured
    name or a builtin, never a URL), `out_rerank_state` (`applied` or `skipped`) and, for a
    skip, `out_rerank_reason`. {} when the leg names none."""
    coverage = result.get("coverage")
    legs = coverage.get("legs") if isinstance(coverage, Mapping) else None
    for leg in legs or ():
        if not isinstance(leg, Mapping) or leg.get("leg") != "knowledge":
            continue
        rerank = leg.get("rerank")
        if not isinstance(rerank, Mapping) or not rerank.get("state"):
            return {}
        out = {
            RESULT_PREFIX + "rerank_endpoint": str(rerank.get("endpoint") or "")[:_MAX_MAP_CHARS],
            RESULT_PREFIX + "rerank_state": str(rerank["state"]),
        }
        if rerank.get("reason"):
            out[RESULT_PREFIX + "rerank_reason"] = str(rerank["reason"])
        return out
    return {}


# The ops whose document hits fold copies (`dedupe`), and where their answer counts them.
_FOLDING_OPS: Mapping[str, str] = MappingProxyType(
    {"knowledge.search": "dedupe_collapsed", "search.query": "knowledge.dedupe_collapsed"}
)


def _folded_column(op_name: str, result: dict[str, Any]) -> dict[str, str]:
    """`out_dedupe_collapsed`: how many document hits folded into another hit's
    `alternates`, summed over the reasons; nothing when none did."""
    counts = _at(result, _FOLDING_OPS[op_name])
    if not isinstance(counts, dict):
        return {}
    folded = sum(n for n in counts.values() if isinstance(n, int) and not isinstance(n, bool))
    return {RESULT_PREFIX + "dedupe_collapsed": str(folded)} if folded else {}


def _catalog_column(result: dict[str, Any]) -> dict[str, str]:
    """`out_catalog_hits`: how many catalogue card hits a `search.query` answer served;
    nothing for an answer without a catalogue section."""
    hits = _at(result, "catalog.results")
    return {RESULT_PREFIX + "catalog_hits": str(len(hits))} if isinstance(hits, list) else {}


def _deferred_column(result: dict[str, Any]) -> dict[str, str]:
    """`out_deferred`: how many items of a `knowledge.get` of several documents the reply
    budget deferred; nothing for a read of one document."""
    items = result.get("items")
    if not isinstance(items, list):
        return {}
    deferred = sum(1 for item in items if isinstance(item, dict) and item.get("deferred"))
    return {RESULT_PREFIX + "deferred": str(deferred)}


# The scheme of an entity address, whose fresh reads `out_fresh` counts apart.
_ENTITY_SCHEME: Final = "entity:"


def _fresh_column(result: dict[str, Any]) -> dict[str, str]:
    """`out_fresh`: how many documents a `knowledge.get` with `fresh` served each outcome
    of a source's read now counts, as `unchanged=2,changed=1,no_binding=1`: labelled as
    `loom.fetch.fresh_total` labels them (`server.core.fresh.outcome`), or by why the
    source was not read; an entity address's as `entity:ok` when its live call answered,
    rows or none, else `entity:` and why it did not. Counts only, never a value the source
    sent; nothing for a read without `fresh`."""
    items = result.get("items")
    answers = items if isinstance(items, list) else [result]
    counts: dict[str, int] = {}
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        live, reason = answer.get("fresh"), answer.get("fresh_unavailable")
        entity = str(answer.get("source_uri") or "").lower().startswith(_ENTITY_SCHEME)
        if isinstance(live, dict):
            state, changed = str(live.get("state") or ""), bool(live.get("changed"))
            outcome = "ok" if entity else fresh_outcome(state, changed)
        elif isinstance(reason, str):
            outcome = reason
        else:
            continue
        if entity:
            outcome = _ENTITY_SCHEME + outcome
        counts[outcome] = counts.get(outcome, 0) + 1
    rendered = _numeric_map(counts)
    return {RESULT_PREFIX + "fresh": rendered} if rendered else {}


def _fetch_range_columns(result: dict[str, Any]) -> dict[str, str]:
    """The span a `knowledge.get` of one document served: `out_body_total`, the
    characters of the whole text, `out_char_start` and `out_char_end`, the span its
    `content` holds, and `out_complete`, whether the pages read cover the whole text.
    Numbers and a flag only; nothing for an answer without `body_total`, such as a read of
    several documents."""
    total = result.get("body_total")
    if not is_count(total):
        return {}
    out = {RESULT_PREFIX + "body_total": str(total)}
    span = result.get("range")
    if isinstance(span, dict):
        for key in ("char_start", "char_end"):
            if is_count(span.get(key)):
                out[RESULT_PREFIX + key] = str(span[key])
    if isinstance(complete := result.get("complete"), bool):
        out[RESULT_PREFIX + "complete"] = "true" if complete else "false"
    return out


def is_count(value: Any) -> bool:
    """Whether `value` is a count a row may hold: an int of 0 or more, never a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _joined_within(entries: list[str], limit: int) -> str:
    """`entries` joined by `,`, as many as fit in `limit` characters with `,+N` counting
    the rest."""
    for kept in range(len(entries), -1, -1):
        rest = len(entries) - kept
        text = ",".join([*entries[:kept], *([f"+{rest}"] if rest else [])])
        if len(text) <= limit:
            return text
    return f"+{len(entries)}"


def _pack_size_columns(result: dict[str, Any]) -> dict[str, str]:
    """The size of a `context.pack` answer, in tokens: `out_pack_tokens`, the pack as
    returned (the sections served on top of the budget included), and
    `out_pack_sections`, each section's own estimate as `name=tokens`. A section's figure
    is taken before the whole pack is cut to its budget, so on a truncated pack the
    sections can sum to more than the pack. Numbers and section names only."""
    out: dict[str, str] = {}
    tokens = result.get("tokens_estimate")
    if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
        out[RESULT_PREFIX + "pack_tokens"] = str(tokens)
    blocks = result.get("blocks")
    sections = _numeric_map(
        {
            block["section"]: block["tokens_estimate"]
            for block in (blocks if isinstance(blocks, list) else [])
            if isinstance(block, dict)
            and isinstance(block.get("section"), str)
            and isinstance(size := block.get("tokens_estimate"), int)
            and not isinstance(size, bool)
        }
    )
    if sections is not None:
        out[RESULT_PREFIX + "pack_sections"] = sections
    return out


def _list_count(
    op_name: str,
    fields: tuple[str, ...] | None,
    result: dict[str, Any],
    carried: Mapping[str, tuple[int, int, int]] | None = None,
    finds: Mapping[tuple[str, str], Callable[[dict[str, Any]], bool]] | None = None,
) -> int | None:
    """The finds of `op_name`'s lists of `result` at `fields`, summed (`_found_rows` under
    `finds`, else `HIT_FINDS`), of each list the items `carried` names for it (`_held`);
    None for no fields, or an answer that holds none of those lists."""
    if not fields:
        return None
    lists = [_held(result, f, carried or {}) for f in fields]
    if not any(found is not None for found in lists):
        return None
    return sum(
        _found_rows(op_name, f, found, HIT_FINDS if finds is None else finds)
        for f, found in zip(fields, lists, strict=True)
        if found is not None
    )


def _held(
    result: dict[str, Any], path: str, carried: Mapping[str, tuple[int, int, int]]
) -> list[Any] | None:
    """The list at the dotted `path` of `result` as the reply carried it: the answer's items
    from `first` to `end` where `carried` names (first, end, held) for `path`, the reply of
    a cut, of a continued page, of an MCP `code.search`'s places or of an assistant
    connection's `namespace.worklist` rows carrying less of it
    (`request_work.reply_carried`), else all of it; None where `result` holds no list."""
    rows = _at(result, path)
    if not isinstance(rows, list):
        return None
    span = carried.get(path)
    return rows if span is None else rows[span[0] : span[1]]


def _locate_columns(result: dict[str, Any]) -> dict[str, str]:
    """What a `knowledge.source.locate` answer found: `out_entries`, how many entries it
    answered, and `out_states`, its matches by state as `state=count`, a match in an item
    the caller is not admitted to as `listing` and an entry that names nothing as
    `unrecognised`. Counts and state codes only: never a link, an address or an entry id."""
    entries = result.get("entries")
    if not isinstance(entries, list):
        return {}
    states: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        found = [
            m.get("state") or "listing" for m in entry.get("matches") or [] if isinstance(m, dict)
        ]
        for state in found or (["unrecognised"] if entry.get("unrecognised") else []):
            states[str(state)] = states.get(str(state), 0) + 1
    out = {RESULT_PREFIX + "entries": str(len(entries))}
    if (packed := _numeric_map(states)) is not None:
        out[RESULT_PREFIX + "states"] = packed
    return out


def _hits_column(op_name: str, result: dict[str, Any]) -> dict[str, str]:
    """`out_hits`: how many rows an assistant op's call found, the summed length of the
    output lists `ASSISTANT_FOUND_FIELD` names for it ("0" on an abstention). The
    assistant's support label uses it; other ops' rows carry none."""
    hits = _list_count(op_name, ASSISTANT_FOUND_FIELD.get(op_name), result)
    if hits is None:
        return {}
    return {RESULT_PREFIX + "hits": "0" if result.get("abstain") is True else str(hits)}


# The lists of each read's answer whose items `out_served_n` counts (`_list_count`).
SERVED_LISTS: dict[str, tuple[str, ...]] = {
    **ASSISTANT_FOUND_FIELD,
    "memory.search": ("results", "taken_up_results"),
    "knowledge.search": ("results", "live.results"),
    "knowledge.get": ("items",),
    "namespace.worklist": ("items", "entries"),
    "namespace.taxonomy": ("tags", "entities"),
    # A summary answers counts: its row records none.
    "namespace.summary": (),
    "search.query": (
        "memory.results",
        "memory.taken_up_results",
        "knowledge.results",
        "conversations.results",
        "profile.results",
        "tracker.results",
        "tracker.closest",
        "tracker.nearest",
        "catalog.results",
        "live.results",
        "live.op_results",
    ),
}

_TABLE_FORM = "the table form the transport renders in place of `results`, from the same hits"
_APPLIED = "the request options served otherwise than sent"
_IGNORED = "the request fields the answer did not apply"
_SKIPPED = "the parts of the read that did not run, each with why"
_COUNTS = "counts by a property, not the rows they count"
_IDENTITY = "the names the namespace's identity widened or hides"
_NAMED = "named by the one document a single read serves, not served"
_OF_THE_HITS = "of the hits in `results`, not hits"
_DEGRADED = "what the answer fell back on or left out"
_PRIVATE = "the caller's private notes, which a row the team reads never counts"
# The lists of a memory search's and of a knowledge search's answer beside their hits,
# which a sectioned search's memory and knowledge sections hold too.
_MEMORY_SEARCH_NOTES = {
    "namespaces_searched": "the namespaces the search read",
    "namespaces_skipped": "the namespaces the search left unread",
    "degraded": _DEGRADED,
    "identity": _IDENTITY,
    "private_results": _PRIVATE,
}
_KNOWLEDGE_SEARCH_NOTES = {
    "columns": _TABLE_FORM,
    "rows": _TABLE_FORM,
    "applied": _APPLIED,
    "namespaces_skipped": "the namespaces the search left unread",
    "vector_methods": "the methods that ranked the vector leg",
    "lexical_methods": "the methods that ranked the lexical leg",
    "vector_index_skipped": "the namespaces whose vector index the search did not use",
    "tie_shortlisted_legs": "the legs whose ties the vector read broke",
}

# The lists of those answers that hold no item `out_served_n` counts, each with why. Every
# list of a counted op's answer, and of each section a counted list is in, is in
# `SERVED_LISTS` or here (tests/unit/test_ledger_served_items.py).
UNSERVED_LISTS: dict[str, dict[str, str]] = {
    "memory.search": _MEMORY_SEARCH_NOTES,
    "memory.list": {"degraded": _DEGRADED, "private_entries": _PRIVATE},
    "memory.ask": {
        "memory_keys": "the keys " + _OF_THE_HITS,
        "memory_key_versions": "the versions of `memory_keys`",
        "upstream_changed_keys": "the keys of `memory_keys` whose upstream changed",
        "cited_sessions": "the sessions " + _OF_THE_HITS,
        "facets": "the facets that widened the synthesis window",
        "decomposed": "the sub-questions the read retrieved apart",
        "entity_followed": "the entities the second hop followed",
        "deep_keys": "the keys whose source turns the read opened",
    },
    "memory.inspect": {
        "skipped": _SKIPPED,
        **{
            f"{side}.{breakdown}": _COUNTS
            for side in ("own", "others")
            for breakdown in ("by_type", "by_status", "by_source_class", "top_tags", "categories")
        },
        "own.refs": "the identity column and scope the view's definition names",
        "others.refs": "the identity column and scope the view's definition names",
    },
    "facts.traverse": {
        "hubs": "the entities the walk reported but did not expand",
        "identity": _IDENTITY,
    },
    "knowledge.search": {
        **_KNOWLEDGE_SEARCH_NOTES,
        "live.sources": "each live source's outcome, not a hit",
        "live.columns": _TABLE_FORM,
        "live.rows": _TABLE_FORM,
    },
    "knowledge.list": {
        "drafts": "the drafts of the listed namespaces and prefix, asked beside the rows",
        "checked": "the check state of each repository, answered with no rows too",
    },
    "knowledge.inspect": {
        "findings": "the document checks' results, a clean check among them",
        "ingest_findings": "the ingestion checks' results, a clean check among them",
        "memory_findings": "the memory rows an audit flags, beside the documents",
        "repositories": "the repositories the documents describe",
        "check_results": "one per text the call asked checked",
        "removal_effects": "one per address the call named",
        "skipped": _SKIPPED,
    },
    "knowledge.get": {
        "tags": "the document's tags",
        "stale_sections": "the document's open marks",
        "derived_from": "the documents it was built from, " + _NAMED,
        "replaces": "the documents it replaces, " + _NAMED,
        "rests_on": "the decisions it rests on, " + _NAMED,
        "drafts": "the document's drafts, without their text",
        "passages": "the one document's text, by passage",
        "hidden_passages": "where the document's hidden passages are",
        "hold_ids": "the holds that preserve the document",
        "facet_explain": "the rule and source of each of the document's facet values",
        "applied": _APPLIED,
        "ignored_args": _IGNORED,
    },
    "search.query": {
        "applied": _APPLIED,
        "ignored_args": _IGNORED,
        **{f"memory.{path}": reason for path, reason in _MEMORY_SEARCH_NOTES.items()},
        **{f"knowledge.{path}": reason for path, reason in _KNOWLEDGE_SEARCH_NOTES.items()},
        **{
            f"{section}.{form}": _TABLE_FORM
            for section in ("memory", "catalog", "live")
            for form in ("columns", "rows")
        },
        "tracker.signals": "the defect report's signals the query showed, not records",
        "tracker.namespaces": "the trackers a duplicate check or a tracker search read",
    },
    "code.search": {
        "lessons": "the memories about the top hits' files, beside the hits",
        "legs_timed_out": _SKIPPED,
    },
    "code.symbol": {
        "lead": "the first definition's callers and tests",
        "candidates": "source pointers when nothing resolved, which are no find",
        "uses": "the lines that mention the definitions' name",
        "documented_in": "the document sections that cite the definition",
        "neighbours": "the graph around the definitions",
        "edit_targets": "each name an edit context resolved, over the same definitions",
        "names_not_read": "the names the call did not answer",
        "read_sources": "the source an edit context read beside the definitions",
        "overlay_unused": "the sent changed files the answer did not use, each with why",
        "overlay_changes": "what the sent edits changed among the rows the answer read",
        "registrations": "where the first definition is put in a table, an event emitter or a list",
    },
    "insights.query": {
        "columns": "the columns of `rows`",
        "doc_sets": "the document sets the statement read",
        "applied": _APPLIED,
        "ignored_args": _IGNORED,
    },
    "live.query": {"applied": _APPLIED, "ignored_args": _IGNORED},
    "knowledge.query": {
        "columns": "the columns of `rows`",
        "row_ids": "the dataset row ids of each of `rows`",
        "incomplete": "why the result may not cover the source, one reason per dataset",
        "applied": _APPLIED,
        "ignored_args": _IGNORED,
    },
    "grants.list": {
        "defined_field_classes": "the field classes the deployment defines, built in and "
        "named in `field_classes_custom`, which a grant may list; not the grants of `rows`",
    },
    "namespace.audit": {"skipped": _SKIPPED},
    "namespace.validate": {"skipped": _SKIPPED},
    "namespace.tune": {
        "skipped": _SKIPPED,
        "code_skipped": "why the code source drafted less, beside `skipped`",
    },
    "namespace.taxonomy": {
        "memory_types": _COUNTS,
        "communities": "the clusters of the entity graph",
    },
    "namespace.summary": {
        "type_counts": _COUNTS,
        "top_entities": "each entity with its degree, which a summary ranks, not rows it read",
    },
    "namespace.worklist": {
        "kinds": _COUNTS,
        "not_listed": "the kinds not read, each with why",
        "unknown_kinds": "the kind names the server does not know",
    },
}


def _served_column(
    op_name: str, result: dict[str, Any], carried: Mapping[str, tuple[int, int, int]]
) -> dict[str, str]:
    """`out_served_n`: how many items the reply to a read carried, whatever the answer
    abstained on, where `out_hits` and `out_section_hits` read an abstention as no answer
    and count the whole answer: the finds of the lists `SERVED_LISTS` names for the op, of
    a list the reply carries less of only the items `carried` names (`_held`, from
    `request_work.reply_carried`: a cut reply's, a continued page's, an MCP
    `code.search`'s places, an assistant connection's `namespace.worklist` rows). A count
    only; nothing for an answer that holds no such list, or of an op it names none for."""
    count = _list_count(op_name, SERVED_LISTS.get(op_name), result, carried, SERVED_FINDS)
    return {} if count is None else {RESULT_PREFIX + "served_n": str(count)}


def _graph_columns(graph: Any) -> dict[str, str]:
    """The deepest hop a links read's graph reached and its nodes: `out_links_depth`
    and `out_links_nodes`; none for an answer with no graph."""
    if not isinstance(graph, dict) or not isinstance(nodes := graph.get("nodes"), list):
        return {}
    hops = [n["hop"] for n in nodes if isinstance(n, dict) and isinstance(n.get("hop"), int)]
    return {
        RESULT_PREFIX + "links_depth": str(max(hops, default=0)),
        RESULT_PREFIX + "links_nodes": str(len(nodes)),
    }


def _documents_columns(result: dict[str, Any]) -> dict[str, str]:
    """What a memory.for_file answer's documents part printed: `out_documents_shown`
    (covering rows), `out_document_tokens` and `out_document_marks`; nothing for an answer
    with no documents part."""
    rows, marks = result.get("documents"), result.get("document_marks")
    if not isinstance(rows, list) and not isinstance(marks, list):
        return {}
    return {
        RESULT_PREFIX + "documents_shown": str(len(rows) if isinstance(rows, list) else 0),
        RESULT_PREFIX + "document_tokens": str(int(result.get("documents_tokens_estimate") or 0)),
        RESULT_PREFIX + "document_marks": str(len(marks) if isinstance(marks, list) else 0),
    }


def _at(result: dict[str, Any], path: str) -> Any:
    """The value at a dotted `path` of `result` (`own.newest`), None past a missing step."""
    value: Any = result
    for step in path.split("."):
        value = value.get(step) if isinstance(value, dict) else None
    return value


def _positive(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _composite_found(call: Mapping[str, Any]) -> bool:
    """Whether a part of a composite call answered an item: a leg of its coverage counts
    hits."""
    coverage = call.get("coverage")
    legs = coverage.get("legs") if isinstance(coverage, Mapping) else None
    return any(isinstance(leg, Mapping) and _positive(leg.get("hits")) for leg in legs or ())


# The rules both maps below share.
_PRESENT: dict[tuple[str, str], Callable[[dict[str, Any]], bool]] = {
    # A presence verdict other than `present` is no find.
    ("code.symbol", "presence"): lambda row: row.get("verdict") == "present",
    # A live call is a find when it answered rows, a composite call when a part answered
    # an item; a refused or empty one is not.
    ("live.query", "calls"): lambda row: (
        row.get("status") in ("ok", "partial")
        and (_positive(row.get("row_count")) or _composite_found(row))
    ),
}
# `out_hits` reads these: the rows of an op's list that are a find only when they say so,
# by (op, path); every other row of a counted list is one.
HIT_FINDS: dict[tuple[str, str], Callable[[dict[str, Any]], bool]] = {
    **_PRESENT,
    # A kind is a find when something of it waits.
    ("namespace.worklist", "kinds"): lambda row: _positive(row.get("total")),
}
# `out_served_n` reads these: a document of several only when the read found it, and a
# report's finding only when it flagged a row, never a clean check.
SERVED_FINDS: dict[tuple[str, str], Callable[[dict[str, Any]], bool]] = {
    **_PRESENT,
    ("knowledge.get", "items"): lambda row: row.get("found") is True,
    ("namespace.validate", "findings"): lambda row: _positive(row.get("count")),
    ("namespace.audit", "findings"): lambda row: _positive(row.get("count")),
}


def _found_rows(
    op_name: str,
    path: str,
    rows: list[Any],
    finds: Mapping[tuple[str, str], Callable[[dict[str, Any]], bool]],
) -> int:
    """How many of `rows`, `op_name`'s list at `path`, are a find: the rows the rule `finds`
    holds for (op, path) passes, else every row."""
    find = finds.get((op_name, path))
    if find is None:
        return len(rows)
    return sum(1 for row in rows if isinstance(row, dict) and find(row))


def _fetched_hash_column(result: dict[str, Any]) -> dict[str, str]:
    """`skill.get`'s `out_content_sha256`, the hash of the revision it served, which its
    fetch census reads (`identity/store/skill_fetches.py`). No other row keeps an answer's
    `content_sha256`: on the row of a `memory.get` or a write it would hand a viewer the
    hash of a value they may not read, which `policy.check` compares with a guess
    (`args_equal`)."""
    sha = result.get("content_sha256")
    return {RESULT_PREFIX + "content_sha256": _clip(sha)} if isinstance(sha, str) and sha else {}


# The ops with columns of their own read from their answer alone, and what reads them.
_ANSWER_COLUMNS: Mapping[str, Callable[[dict[str, Any]], dict[str, str]]] = MappingProxyType(
    {
        "context.pack": _pack_size_columns,
        "knowledge.source.locate": _locate_columns,
        "memory.for_file": _documents_columns,
        "search.query": _catalog_column,
    }
)


def project_result(
    result: Any,
    *,
    op_name: str = "",
    names: bool = True,
    carried: Mapping[str, tuple[int, int, int]] | None = None,
) -> dict[str, str]:
    """Identifier-class fields of a handler's RESULT, prefixed `out_`.

    Temporal policies correlate on what a prior call RETURNED
    (`::response{eventResource: resource}`); a rule like "permit the delete
    only if a prior get returned this memory" needs the get's `memory_id` on
    the event, not just its arguments. Only identifiers are kept (no text
    digests: outputs are read back through the memory plane, not the trace),
    and `content_sha256` only for `skill.get` (`_fetched_hash_column`);
    a pydantic model is dumped first. Never raises, always bounded.

    `names` False keeps, of the identifier fields, the keys of `UNPLACED_ROW_KEYS`
    alone: the row of a call no check placed in a namespace holds no key, id, path or
    other name its answer states. The counts, flags and measurements derived from the
    answer are kept either way.

    `carried` names each list of the answer that the reply carried less of, as (first, end,
    held) (`request_work.reply_carried`): `out_served_n` counts the items the reply carried.
    """
    try:
        if hasattr(result, "model_dump"):
            result = result.model_dump()
        if not isinstance(result, dict) or not result:
            return {}
        out: dict[str, str] = {}
        out.update(_retrieval_work_columns(result.get("retrieval_work")))
        if op_name == "code.search":
            out.update(_code_rank_columns(result.get("retrieval_work")))
        out.update(_read_outcome_columns(result))
        out.update(_hits_column(op_name, result))
        out.update(_served_column(op_name, result, carried or {}))
        if (columns := _ANSWER_COLUMNS.get(op_name)) is not None:
            out.update(columns(result))
        # Before the identifier loop, so the map's entry cap never drops these keys.
        if op_name in COVERAGE_OPS:
            out.update(coverage_columns(result))
        if op_name in _RERANK_OPS:
            out.update(_rerank_columns(result))
        if op_name in _FOLDING_OPS:
            out.update(_folded_column(op_name, result))
        if op_name == "skill.get" and names:
            out.update(_fetched_hash_column(result))
        if op_name == "knowledge.get":
            out.update(_deferred_column(result))
            out.update(_fresh_column(result))
            out.update(_fetch_range_columns(result))
            out.update(_graph_columns(result.get("graph")))
        if op_name == "insights.query":
            out.update(_doc_set_columns(result, names=names))
        # A conditional poll returns the same id and version as a read of that revision.
        if op_name == "memory.get" and isinstance(unchanged := result.get("unchanged"), bool):
            out[RESULT_PREFIX + "unchanged"] = "true" if unchanged else "false"
        # The brief's own `complete`; other ops' `complete` means something else.
        if op_name == "code.review_brief" and isinstance(complete := result.get("complete"), bool):
            out[RESULT_PREFIX + "complete"] = "true" if complete else "false"
        if op_name.startswith("code."):
            from server.observability.code_response import code_response_counts

            out.update(
                {
                    RESULT_PREFIX + key: str(value)
                    for key, value in code_response_counts(result, op_name=op_name).items()
                }
            )
        for key in sorted(result):
            if key in IDENTITY_KEYS or key not in IDENTIFIER_KEYS:
                continue
            if not names and key not in UNPLACED_ROW_KEYS:
                continue
            rendered = _identifier_of(key, result[key])
            if rendered is not None:
                out[RESULT_PREFIX + str(key)] = rendered
            # The full entry budget, not half of it: memory.ask's result
            # already carries 23 identifier keys, and a cap of 16 would drop the
            # alphabetically-late ones (`pool_k`, `route_*`, `summary_hits`,
            # `timeline_rows`) in silence — a ledger column that exists on the
            # model but never on the row. Arguments keep their
            # own budget; the map stays bounded at _MAX_ENTRIES + _MAX_RESULT_ENTRIES.
            if len(out) >= _MAX_RESULT_ENTRIES:
                break
        return out
    except Exception:  # noqa: BLE001 — never drop the event over its outputs
        return {}


# A writer rule or kind (`request_work.note_writer`): a closed word of the label's writer,
# which names no row; `doctor rollback` finds a bot's writes by it.
_WRITER_WORD: Final = re.compile(r"[a-z_]{1,32}")


def private_work_columns(columns: dict[str, str]) -> dict[str, str]:
    """What a row whose arguments are withheld keeps of its request's work columns
    (`request_work_columns`): the numeric counters and waits a marked row keeps
    (`marked_request_args`), how its idempotency key answered it, and the writer rule and
    kind of the label its write computed, each a closed word. Never a section, a table, a
    cut or an answer fact: a marked or covering section names a document's address, a
    shadow's among them, before the answer renames it."""
    kept = marked_request_args(columns)
    replay = columns.get(RESULT_PREFIX + "idempotent_replay")
    if replay in IDEMPOTENT_ANSWERS:
        kept[RESULT_PREFIX + "idempotent_replay"] = replay
    for key in ("writer_rule", "writer_kind"):
        if _WRITER_WORD.fullmatch(word := columns.get(key) or ""):
            kept[key] = word
    return kept


def marked_request_args(args: dict[str, str]) -> dict[str, str]:
    """A marked row keeps numeric work, a closed outcome status and the MCP listing the
    request came from (a closed label), never result identifiers or error prose."""
    integer_fields = (
        "out_ch_statements",
        "out_ch_read_rows",
        "out_ch_read_bytes",
        "out_ch_refused",
        "out_ch_share_peak",
        "out_pg_statements",
        "out_injected_facts",
        "out_injected_chunks",
    )
    kept = {
        key: value
        for key in integer_fields
        if isinstance(value := args.get(key), str)
        and len(value) <= 32
        and value.isascii()
        and value.isdigit()
    }
    for key in (
        "out_ch_elapsed_ms",
        "out_ch_share_wait_ms",
        "out_pg_elapsed_ms",
        "out_pg_wait_ms",
        "out_provider_wait_ms",
    ):
        ms = args.get(key)
        if isinstance(ms, str) and re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,6})?", ms):
            kept[key] = ms
    if args.get("out_status") in PRIVATE_STATUSES:
        kept["out_status"] = args["out_status"]
    if toolset := named_toolset(args.get("toolset")):
        kept["toolset"] = toolset
    return kept


__all__ = [
    "COUNTED_KEYS",
    "COVERAGE_OPS",
    "IDENTIFIER_KEYS",
    "IDENTITY_KEYS",
    "NAME_LIST_KEYS",
    "RESULT_PREFIX",
    "TEXT_KEYS",
    "UNPLACED_ROW_KEYS",
    "WITHHELD_KEY",
    "bounded_error",
    "coverage_columns",
    "declared_args",
    "held_args",
    "is_count",
    "marked_request_args",
    "private_work_columns",
    "project_args",
    "project_result",
    "read_args",
    "request_work_columns",
    "request_work_stage_columns",
    "withholds_text",
]
