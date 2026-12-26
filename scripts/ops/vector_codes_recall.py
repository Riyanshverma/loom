"""Measure, on a cell's own data, how many of each codes-first read's exact top hits the
quantized codes keep.

Each read in CODED_READS is run twice over the cell's largest namespaces: once exact
(`vector_search_use_quantized_codes = 0`) and once codes-first with the shortlist the
server sends (its fetch multiplier, raised to rescore at least
`vector_search_quantized_min_shortlist` rows), with the LIMIT the read binds by default.
By default the query vectors are cached query embeddings of the namespace's own org
(`loom.embedding_cache`): a stored row as the query would find itself through the codes.
The two reads that serve with a stored row's own vector as the query, its row left out,
are probed with sampled stored rows and the same exclusion. A read passes when each of
at least PROBES counting probes keeps MIN_RECALL of the exact top hits and their mean is
at least MEAN_RECALL.

    uv run python -P -m scripts.ops.vector_codes_recall --cache-model <label>
    …  --cache-model <label> --org <org> --namespace <ns>     # one namespace
    …  --cache-model <label> --read fact_leg --read-sets 5

The tool is not in the image: run it from a clone at the deployed version after
`uv sync --locked`, with the deployment's `LOOM_*` environment. It sends SELECTs only,
writes nothing and calls no provider. It reads under the model the cell serves: the
committed dashboard configuration (`provider_runtime.served_settings`) over the
environment, then the stored setting overrides, as every server process does.
Without `--cache-model` it lists the cache's labels: the cache keys a local,
compatible or Bedrock embedder by its own label, not the rows' `embedding_model`.

Every statement goes through a raw client with its codes setting stated, so each read
is measured exactly as it is named, whatever the deployment's codes switch says.

Exit codes: 0 every read with a read set passed, 1 a read failed, 2 the run could not
measure: not enough probes, a refused precondition, an error, or no read with a read
set in the run's scope.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import statistics
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

if (_ROOT := str(Path(__file__).resolve().parents[2])) not in sys.path:  # run as a file
    sys.path.insert(0, _ROOT)

from server.core import naming, settings_overrides
from server.core.ch_names import database
from server.core.schema.vector_codec_ddl import codec_width
from server.core.vectors import code_tables
from server.core.vectors.codes_state import CODED_COLUMNS_SQL
from server.core.vectors.search_settings import shortlist_multiplier
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.settings import settings

# not a setting: the gate's bar. A read set at or under a shortlist reads the same rows
# codes-first as exact; 25,000 is 139x the fact leg's 180-row shortlist.
COUNTING_ROWS = 25_000
# not a setting: counting probes a read needs, and a read set needs to pass alone
PROBES = 20
# not a setting: query vectors drawn per read set, room for the probes that do not count
SAMPLE = 2 * PROBES
# not a setting: the least share of the exact top hits one probe may keep
MIN_RECALL = 0.95
# not a setting: the least mean share over a read's probes
MEAN_RECALL = 0.99
# not a setting: how far above the exact last distance a coded hit may read and still count
DISTANCE_TOLERANCE = 1e-6
# not a setting: the highest namespace_scan_ceiling_rows the run reports
CEILING_CAP = 1_000_000

EXACT_SETTINGS: dict[str, Any] = {"vector_search_use_quantized_codes": 0}

# How the census finds a site's table: a string literal, a module string constant, or the
# rows label's chunk table (`code_vector_table`).
Resolution = Literal["literal", "module constant", "code_vector_table"]


def coded_settings(multiplier: float) -> dict[str, Any]:
    """The settings of a codes-first read at `multiplier`, as the served reads send them."""
    return {
        "vector_search_use_quantized_codes": 1,
        "vector_search_index_fetch_multiplier": float(multiplier),
    }


def distance_recall(exact: list[float], coded: list[float]) -> float:
    """The share of the exact rows the coded read matched: a coded hit counts when its
    distance is at most the exact last distance plus DISTANCE_TOLERANCE, so ties at the
    boundary are not misses. Both are rounded distances, nearest first; no exact row
    scores 0, so an empty read never passes."""
    if not exact:
        return 0.0
    last = exact[-1] + DISTANCE_TOLERANCE
    return sum(1 for d in coded if d <= last) / len(exact)


def meets_bar(recalls: list[float]) -> bool:
    """Whether every probe keeps MIN_RECALL and their mean is MEAN_RECALL."""
    return min(recalls) >= MIN_RECALL and statistics.mean(recalls) >= MEAN_RECALL


@dataclass(frozen=True, kw_only=True)
class Site:
    """A call of `vector_search_settings(` under server/: its file, its enclosing
    function, and the table and column it names."""

    name: str
    file: str
    function: str
    table: str
    column: str = "embedding"
    resolved: Resolution = "literal"


@dataclass(frozen=True, kw_only=True)
class Read(Site):
    """A codes-first read: `read_filter` is the site's live-row predicates with only
    {org}, {ns}, {model} and {dim} bound, so a read set is every row the read could
    reach in a namespace. `filter_from` names (`path:function`) the helpers the site
    takes predicates from. A read that serves with a stored row's vector as its query
    names the site's predicate that leaves that row out in `self_excluded`. `model` is
    the label the read is probed under, the rows label when empty. `served_in` is a term
    over the namespace column that a read set's namespace meets: the read serves only
    those namespaces, every other one's rows holding no vector it ranks."""

    final: bool
    limit: int
    multiplier: str
    read_filter: str
    alias: str = ""
    filter_from: tuple[str, ...] = ()
    self_excluded: str = ""
    model: str = ""
    served_in: str = ""

    def table_for(self, rows_label: str) -> str:
        if self.resolved == "code_vector_table":
            return code_tables.code_vector_table(self.model or rows_label)
        return self.table

    def vector(self) -> str:
        return f"{self.alias}.{self.column}" if self.alias else self.column

    def where(self) -> str:
        if self.self_excluded:
            return f"{self.read_filter} AND {self.self_excluded}"
        return self.read_filter


@dataclass(frozen=True, kw_only=True)
class Unprobed(Site):
    reason: str


_FACT_FILTER = (
    "e.org = {org:String} AND e.namespace = {ns:String}"
    " AND e.embedding_model = {model:String} AND e.embedding_dim > 0"
    " AND e.tombstoned_at IS NULL"
    " AND (e.expires_at IS NULL OR e.expires_at > now())"
    " AND (e.valid_to IS NULL OR e.valid_to > now())"
)
_FACT_WHERE = "server/memory/domain/search_sql.py:_build_where"
_KNOWLEDGE_FILTER = (
    "org = {org:String} AND namespace = {ns:String}"
    " AND embedding_model = {model:String} AND embedding_dim > 0"
    " AND doc_superseded_at IS NULL"
)
_MODEL_ROWS = (
    "org = {org:String} AND namespace = {ns:String}"
    " AND embedding_model = {model:String} AND embedding_dim > 0 AND tombstoned_at IS NULL"
)
# The shortlist multiplier each read's vector class takes (`classes.codes_first_multiplier`).
_MEMORY = "vector_codes_first_multiplier_memory"
_DOCUMENTS = "vector_codes_first_multiplier_documents"
_CONVERSATIONS = "vector_codes_first_multiplier_conversations"
_CODE = "vector_codes_first_multiplier_code"

CODED_READS: tuple[Read, ...] = (
    Read(
        name="fact_leg",
        file="server/memory/app/retrieval/fact_sql.py",
        function="_fact_leg_sql",
        table="loom.memory_embeddings",
        # The leg keeps each row's head by a set of highest versions (`head_test_sql`), not
        # FINAL; FINAL keeps the same rows.
        final=True,
        limit=60,
        multiplier=_MEMORY,
        alias="e",
        read_filter=_FACT_FILTER,
        filter_from=(_FACT_WHERE,),
    ),
    Read(
        name="past_time_vector_leg",
        file="server/memory/store/past_time_search.py",
        function="codes_settings",
        table="loom.memory_embeddings",
        final=True,
        # at a record time; about a world time the leg reads three times as many
        limit=60,
        multiplier=_MEMORY,
        alias="e",
        read_filter=(
            "e.org = {org:String} AND e.namespace = {ns:String}"
            " AND e.embedding_model = {model:String} AND e.embedding_dim > 0"
        ),
        filter_from=("server/memory/store/past_time_search.py:vector_leg", _FACT_WHERE),
    ),
    Read(
        name="anchor_pool",
        file="server/memory/app/search/sql.py",
        function="anchor_pool_sql",
        table="loom.memory_embeddings",
        final=True,
        # a default search's pool; the request's entities and dates only narrow the rows
        # it ranks, so the namespace is the most it reads
        limit=30,
        multiplier=_MEMORY,
        alias="e",
        read_filter=_FACT_FILTER,
        filter_from=("server/memory/app/search/sql.py:_anchor_pool_where", _FACT_WHERE),
    ),
    Read(
        name="memory_set_peer_scan",
        file="server/memory/store/conflict_candidates.py",
        function="_peer_candidates_sql",
        table="loom.memory_embeddings",
        final=True,
        limit=50,
        multiplier=_MEMORY,
        read_filter=(
            "org = {org:String} AND namespace = {ns:String} AND scope = 'private'"
            " AND tombstoned_at IS NULL"
            " AND embedding_dim = {dim:UInt16} AND embedding.size0 = {dim:UInt16}"
        ),
        self_excluded="memory_key != {self_key:String}",
    ),
    Read(
        name="conflict_resolver_nearest",
        file="server/memory/store/conflict_resolver.py",
        function="_nearest_sql",
        table="loom.memory_embeddings",
        final=True,
        limit=32,
        multiplier=_MEMORY,
        read_filter=(
            "org = {org:String} AND namespace = {ns:String}"
            " AND scope = 'private' AND tombstoned_at IS NULL"
            " AND status IN ('active', 'conflicted')"
            " AND (expires_at IS NULL OR expires_at > now())"
            " AND (valid_to IS NULL OR valid_to > now())"
            " AND embedding_model = {model:String}"
            " AND embedding_dim = {dim:UInt16} AND embedding.size0 = {dim:UInt16}"
        ),
        self_excluded=(
            "NOT (agent = {a:String} AND user_id = {u:String} AND session_id = {s:String}"
            " AND memory_key = {k:String})"
        ),
    ),
    Read(
        name="derived_date_seed",
        file="server/memory/app/retrieval/derived.py",
        function="_resolve_operand_event_date",
        table="loom.memory_embeddings",
        final=True,
        limit=3,
        multiplier=_MEMORY,
        read_filter=(
            _MODEL_ROWS + " AND status IN ('active', 'superseded', 'conflicted')"
            " AND (expires_at IS NULL OR expires_at > now())"
            " AND (valid_to IS NULL OR valid_to > now())"
            " AND coalesce(temporal_anchor, valid_at) IS NOT NULL"
        ),
    ),
    Read(
        name="memory_chunk_leg",
        file="server/memory/app/retrieval/chunks.py",
        function="_chunk_candidates_sql",
        table="loom.memory_chunks",
        final=False,
        # min(200, 3 x top_k), doubled for the versions stage 2 collapses
        limit=30,
        multiplier=_MEMORY,
        alias="c",
        read_filter=(
            "c.org = {org:String} AND c.namespace = {ns:String}"
            " AND c.embedding_model = {model:String} AND c.embedding_dim > 0"
            " AND c.tombstoned_at IS NULL"
        ),
    ),
    Read(
        name="session_summary_leg",
        file="server/memory/app/retrieval/summaries.py",
        function="session_rows",
        table="loom.session_summaries",
        column="summary_embedding",
        final=True,
        limit=20,
        multiplier=_CONVERSATIONS,
        read_filter=_MODEL_ROWS,
        # the closure runs the statement its enclosing function builds
        filter_from=("server/memory/app/retrieval/summaries.py:fetch_session_summaries",),
    ),
    Read(
        name="knowledge_scan",
        file="server/knowledge/app/search.py",
        function="nearest_rows",
        table="loom.chunks",
        final=False,
        # a hybrid page of 5 with sections collapsed; a default reranker widens it
        # (`knowledge_limit`)
        limit=45,
        multiplier=_DOCUMENTS,
        read_filter=_KNOWLEDGE_FILTER,
        filter_from=("server/knowledge/domain/live_chunks.py:live_chunk_sql",),
        # a derived shadow's chunks keep their vectors; every other namespace's are in
        # the copy, which knowledge_copy probes
        served_in=naming.shadow_name_sql(),
    ),
    Read(
        name="knowledge_copy",
        file="server/knowledge/store/vector_copy.py",
        function="candidates",
        table="loom.chunk_ivf",
        resolved="module constant",
        final=False,
        # the knowledge scan's rows and the keyed read's spare keys, over every namespace
        # but a derived shadow; through clusters the same statement runs at the
        # multiplier the `ivf` build checked on the namespace's own vectors
        limit=55,
        multiplier=_DOCUMENTS,
        read_filter=(
            "org = {org:String} AND namespace = {ns:String}"
            " AND embedding_model = {model:String} AND set_id = 0 AND hidden = 0"
        ),
    ),
    Read(
        name="conversation_search",
        file="server/knowledge/app/conversation_search.py",
        function="conversation_rows",
        table="loom.conversation_embeddings",
        final=True,
        # the meaning leg of a default page of 20 (`session_search.leg_window`)
        limit=82,
        multiplier=_CONVERSATIONS,
        read_filter=_MODEL_ROWS,
        # the closure runs the statement its enclosing function builds
        filter_from=("server/knowledge/app/conversation_search.py:vector_search",),
    ),
    Read(
        name="code_cards",
        file="server/code/store/index/search.py",
        function="card_rows",
        table="loom.code_summaries",
        final=True,
        limit=15,
        multiplier="code_search_cards_fetch_multiplier",
        read_filter=_MODEL_ROWS + " AND scope_type = 'file' AND summary != ''",
    ),
    Read(
        name="code_chunks",
        file="server/code/store/index/search.py",
        function="chunk_rows",
        table="",
        resolved="code_vector_table",
        final=True,
        limit=200,
        multiplier=_CODE,
        read_filter=_MODEL_ROWS,
    ),
    Read(
        name="code_answer_cache",
        file="server/code/store/index/answers.py",
        function="_candidate_sql",
        table="loom.code_answers",
        column="question_embedding",
        final=True,
        limit=5,
        multiplier=_CODE,
        read_filter=(
            "org = {org:String} AND namespace = {ns:String}"
            " AND embedding_model = {model:String} AND tombstoned_at IS NULL"
            " AND answer != '' AND entry_kind = 'answer'"
        ),
    ),
    Read(
        name="tracker_embed",
        file="server/tracker/store/embed.py",
        function="item_rows",
        table="loom.qa_item_embeddings",
        resolved="module constant",
        final=True,
        limit=50,
        multiplier="tracker_embed_fetch_multiplier",
        read_filter=(
            "org = {org:String} AND namespace = {ns:String}"
            " AND tombstoned_at IS NULL AND embedding_dim = {dim:UInt16}"
        ),
        # the closure runs the statement its enclosing function builds
        filter_from=("server/tracker/store/embed.py:nearest",),
    ),
)

SECOND_LABEL_READS: tuple[Unprobed, ...] = (
    Unprobed(
        name="code_shortlist",
        file="server/code/store/index/search.py",
        function="vector_shortlist_ids",
        table="",
        resolved="code_vector_table",
        reason=(
            "runs only under a second code label (code_search_vector_shortlist > 0); under an "
            "alias of the served model it is code_chunks' statement at that LIMIT and is "
            "probed so, and under another model's label the cache holds no query vector "
            "this tool can name; the lines above say where each served second label reads"
        ),
    ),
)

SKIPPED_SHAPES: tuple[Unprobed, ...] = (
    Unprobed(
        name="derived_current_state",
        file="server/memory/app/retrieval/derived.py",
        function="fetch_current_state_observation",
        table="loom.memory_embeddings",
        reason="ranks over a window function under a subquery (`OVER (`): always exact",
    ),
    Unprobed(
        name="entity_summaries",
        file="server/memory/app/retrieval/summaries.py",
        function="fetch_entity_summaries",
        table="loom.entity_summaries",
        column="summary_embedding",
        reason="a second sort key and `LIMIT 1 BY` entity: always exact",
    ),
)

# The tie group of a lexical page: each caller of `lexical.nearest`, which sends
# `lexical.nearest_sql`, binds the cut.
_TIE_GROUP = (
    "ranks only the chunks whose lexical score (`lexical.tie_group`, `{bits:UInt64}`), score "
    "from the postings (`chunk_terms.group_nearest`, `{bits:UInt64}`) or count of the "
    "query's keys (`lexical.keys_tie_group`, `{matched_n:UInt32}`) is the page cut's"
)

# Reads whose ranked rows a predicate built from the request bounds, a set often within
# the shortlist, where codes-first reads what exact reads: a whole namespace would
# measure a statement the server never runs.
BOUNDED_READS: tuple[Unprobed, ...] = (
    Unprobed(
        name="entity_boost_edges",
        file="server/memory/app/search/ann_entity_boosts.py",
        function="edge_rows",
        table="loom.entity_vectors",
        column="entity_embedding",
        reason="ranks only the edges of the request's top entities (`entity_text IN top_ents`)",
    ),
    Unprobed(
        name="knowledge_tie_group",
        file="server/knowledge/store/lexical.py",
        function="nearest_sql",
        table="loom.chunks",
        reason=_TIE_GROUP,
    ),
    Unprobed(
        name="knowledge_copy_tie_group",
        file="server/knowledge/store/lexical.py",
        function="nearest_sql",
        table="loom.chunk_ivf",
        reason=f"{_TIE_GROUP}, from their copy rows",
    ),
    Unprobed(
        name="memory_lexical_cut",
        file="server/memory/store/lexical_pool.py",
        function="level_nearest",
        table="loom.memory_embeddings",
        reason="ranks only the rows whose lexical score is the page cut's (`{level:Float64}`)",
    ),
)

# Reads that send a CODED_READS entry's statement at its LIMIT over other namespaces of
# its table: that entry's probe of the cell's largest namespaces measures them.
SAME_STATEMENT_READS: tuple[Unprobed, ...] = (
    Unprobed(
        name="knowledge_audience_count",
        file="server/knowledge/app/search.py",
        function="_cut_scan",
        table="loom.chunks",
        reason="knowledge_scan's statement over the readable shadows of the namespaces a "
        "request's audience cut; it ranks their chunks to count them and serves none",
    ),
    Unprobed(
        name="knowledge_scan_copy",
        file="server/knowledge/store/vector_copy.py",
        function="ranked",
        table="loom.chunk_ivf",
        resolved="module constant",
        reason="knowledge_scan's statement, and the audience count's, over every namespace "
        "but a derived shadow, ranked from the copy rows under the same scope: the values "
        "knowledge_copy probes, under the same codec and multiplier",
    ),
)

# coded columns no CODED_READS entry ranks, with why
UNRANKED: dict[str, str] = {
    "memory_embeddings.memory_key_embedding": (
        "the fact leg ranks the key axis only inside least(...), which the codes cannot shortlist"
    ),
    "entity_summaries.summary_embedding": "ranked only by a statement shape that is always exact",
    "entity_vectors.entity_embedding": "ranked only among one request's top entities",
    "categories.embedding": "no read ranks it",
}


class Refused(Exception):
    """A precondition the run cannot measure past; exit 2."""


@dataclass
class ReadSet:
    org: str
    namespace: str
    rows: int
    recalls: list[float] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)

    def passed(self) -> bool:
        return len(self.recalls) >= PROBES and meets_bar(self.recalls)

    def report(self) -> dict[str, Any]:
        return {
            "org": self.org,
            "namespace": self.namespace,
            "rows": self.rows,
            **summary(self.recalls),
            "not_counted": dict(self.skipped),
        }


def summary(recalls: list[float]) -> dict[str, Any]:
    return {
        "probes": len(recalls),
        "min": round(min(recalls), 4) if recalls else None,
        "mean": round(statistics.mean(recalls), 4) if recalls else None,
    }


def verdict(read_sets: list[ReadSet]) -> str:
    """FAIL, PASS, NOT ENOUGH or NO READ SET over the counting probes of every read set."""
    if not read_sets:
        return "NO READ SET"
    recalls = [r for read_set in read_sets for r in read_set.recalls]
    if recalls and min(recalls) < MIN_RECALL:
        return "FAIL"
    if len(recalls) >= PROBES:
        return "PASS" if statistics.mean(recalls) >= MEAN_RECALL else "FAIL"
    return "NOT ENOUGH"


def ceiling(results: dict[Read, list[ReadSet]]) -> int:
    """The smallest, over the reads of memory_embeddings.embedding (the rows
    namespace_scan_ceiling_rows counts) that have a read set, of each one's largest
    read set that passed alone; COUNTING_ROWS for a read none of whose sets did."""
    largest = [
        max((s.rows for s in sets if s.passed()), default=COUNTING_ROWS)
        for read, sets in results.items()
        if read.table == "loom.memory_embeddings" and read.column == "embedding" and sets
    ]
    return min(min(largest), CEILING_CAP) if largest else COUNTING_ROWS


def conjuncts(read_filter: str) -> list[str]:
    """`read_filter` split on its top-level ANDs."""
    parts, depth, start, i = [], 0, 0, 0
    while i < len(read_filter):
        ch = read_filter[i]
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0 and read_filter.startswith(" AND ", i):
            parts.append(read_filter[start:i].strip())
            i += 5
            start = i
            continue
        i += 1
    parts.append(read_filter[start:].strip())
    return parts


def _without(read_filter: str, *dropped: str) -> str:
    return " AND ".join(c for c in conjuncts(read_filter) if not c.endswith(dropped))


def _model_filtered(read: Read) -> bool:
    return any(c.endswith("embedding_model = {model:String}") for c in conjuncts(read.read_filter))


class _Reader:
    """The async `query_all` the server's own readers take, over the raw client, so
    the settings reads go through the same connection as the probes."""

    def __init__(self, ch: Any) -> None:
        self.ch = ch

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        result = self.ch.query(sql, parameters=params or {})
        return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]


def parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="vector_codes_recall", description="Measure codes-first recall on a cell's own data."
    )
    p.add_argument("--cache-model", default="", help="the loom.embedding_cache label to probe with")
    p.add_argument("--org", default="", help="probe this org only")
    p.add_argument("--namespace", default="", help="with --org: probe this namespace only")
    p.add_argument("--read", default="", help="probe this CODED_READS entry only")
    # not a setting: bounds the run's time only
    p.add_argument("--read-sets", type=int, default=3, help="namespaces probed per read")
    args = p.parse_args(argv)
    if args.namespace and not args.org:
        p.error("--namespace needs --org")
    if args.read and args.read not in {r.name for r in CODED_READS}:
        p.error(f"no read is named {args.read!r}")
    return args


class Probe:
    def __init__(self, ch: Any, args: argparse.Namespace) -> None:
        self.ch, self.args = ch, args
        self.rows_label = ""
        self.dim = 0
        self.coded: dict[tuple[str, str], str] = {}  # (table, column) -> codec
        self.alias_labels: list[str] = []  # served second labels over the rows' model
        self.cached: dict[str, list[list[float]]] = {}  # org -> cached query vectors

    def say(self, line: str) -> None:
        print(line, flush=True)

    def select(
        self, sql: str, params: dict[str, Any] | None = None, settings: dict[str, Any] | None = None
    ) -> list[Any]:
        return list(self.ch.query(sql, parameters=params or {}, settings=settings).result_rows)

    # -- the settings in force -------------------------------------------------------
    def adopt_served_settings(self) -> None:
        """Adopt live settings and the served model configuration, then print each
        served field with its source."""
        from server.insights.app import provider_runtime
        from server.insights.store.provider_configuration import configurations

        reader = _Reader(self.ch)

        async def load() -> dict[str, Any]:
            rows = await configurations(ch=reader)  # type: ignore[arg-type]
            # The saved model's host may be allowed by a live override.
            await settings_overrides.refresh(ch=reader)  # type: ignore[arg-type]
            try:
                served = provider_runtime.served_settings(rows)
            # each is why the server holds model work or refuses to start
            except (provider_runtime.ServedSettingsRefused, RuntimeError, ValueError) as e:
                raise Refused(f"served model configuration: {e}") from None
            for name, value in served.items():
                setattr(settings, name, value)
            code_tables.reset()
            return served

        for name in asyncio.run(load()):
            # the listing's value: a URL's credentials are masked
            row = settings_overrides.row(name)
            self.say(f"served {name} = {row['value']!r} ({row['source']})")

    # -- preconditions ---------------------------------------------------------------
    def check_labels(self) -> None:
        from server.embedding.embedder import served_model_label

        self.rows_label = served_model_label(settings.embedding_model)
        self.dim = int(settings.embedding_dim)
        self.say(f"rows label {self.rows_label!r}, width {self.dim}")
        org = "WHERE org = {org:String}" if self.args.org else ""
        labels = self.select(
            f"SELECT model, dim, count() AS n FROM loom.embedding_cache {org} "
            "GROUP BY model, dim ORDER BY n DESC",
            {"org": self.args.org},
        )
        if not self.args.cache_model:
            for model, dim, rows in labels:
                self.say(f"cache label {model!r} dim {dim} rows {rows}")
            raise Refused("name the cache label of the served embedder with --cache-model")
        widths = {int(dim) for model, dim, _ in labels if model == self.args.cache_model}
        if self.dim not in widths:
            raise Refused(
                f"cache label {self.args.cache_model!r} holds no vectors at the served width "
                f"{self.dim} (widths {sorted(widths)})"
            )

    def read_codecs(self) -> None:
        for table, column, codec, _ in self.select(CODED_COLUMNS_SQL, {"db": database()}):
            self.coded[(f"loom.{table}", str(column))] = str(codec)

    def codec_of(self, table: str, column: str) -> str:
        return self.coded.get((table, column), "")

    def check_second_labels(self) -> None:
        """Each served second code label: an alias of the rows' model is probed under
        its own label; another model's, coded and holding a counting namespace, stops
        the run, since the cache holds no query vector of that model."""
        from server.embedding.alias import parse_alias_label

        labels = [m.strip() for m in settings.code_search_vector_models.split(",") if m.strip()]
        for label in labels:
            if label == self.rows_label:
                continue
            table = code_tables.code_vector_table(label)
            if parse_alias_label(label) == self.rows_label:
                self.say(f"second label {label!r}: {table}, an alias of the rows' model, probed")
                self.alias_labels.append(label)
                continue
            coded = bool(self.codec_of(table, "embedding"))
            largest = self.select(
                f"SELECT count() AS n FROM {table} FINAL WHERE embedding_model = {{model:String}} "
                "AND embedding_dim > 0 AND tombstoned_at IS NULL "
                "GROUP BY org, namespace ORDER BY n DESC LIMIT 1",
                {"model": label},
            )
            rows = int(largest[0][0]) if largest else 0
            state = "coded" if coded else "plain, read exact"
            self.say(f"second label {label!r}: {table} {state}, largest namespace {rows} rows")
            if coded and rows >= COUNTING_ROWS:
                raise Refused(
                    f"second label {label!r} reads codes-first on {table}, unmeasured: the "
                    "cache holds no query vector of its model"
                )

    def served_reads(self) -> list[Read]:
        """The reads in the run's scope as the server sends them under the settings in
        force. A renamed entry raises a KeyError here instead of losing its step."""
        reads = {r.name: [r] for r in CODED_READS}
        reads["knowledge_scan"] = [self.knowledge_limit(reads["knowledge_scan"][0])]
        reads["knowledge_copy"] = [
            self.knowledge_limit(reads["knowledge_copy"][0], spare=CANDIDATE_SPARE_KEYS)
        ]
        reads["memory_set_peer_scan"] = [
            dataclasses.replace(
                reads["memory_set_peer_scan"][0],
                limit=int(settings.memory_conflict_candidates_max),
            )
        ]
        reads["code_chunks"] += self.alias_reads(reads["code_chunks"][0])
        return [r for name, rs in reads.items() if self.args.read in ("", name) for r in rs]

    def alias_reads(self, code_chunks: Read) -> list[Read]:
        """code_chunks under each served alias label, at the LIMIT that label's served
        read binds: the shortlist's when it is on, else the chunk scan's."""
        limit = int(settings.code_search_vector_shortlist) or code_chunks.limit
        return [
            dataclasses.replace(code_chunks, name=f"code_chunks {label}", model=label, limit=limit)
            for label in self.alias_labels
        ]

    def knowledge_limit(self, read: Read, *, spare: int = 0) -> Read:
        """A knowledge read at the LIMIT a default search binds under the settings in
        force, the vector leg's rows and the `spare` keys it asks for past them: a default
        reranker's head is a LIVE setting."""
        from server.knowledge.app.knowledge_search import default_vector_leg_rows

        return dataclasses.replace(read, limit=default_vector_leg_rows("-", "-") + spare)

    def check_label_mismatch(self, read: Read, table: str) -> None:
        """A counting namespace whose rows are all under other labels: no read under the
        rows label reaches it, so its NO READ SET would be a false pass."""
        rest = _without(self.scope_filter(read), "{model:String}")
        model = f"{read.alias}.embedding_model" if read.alias else "embedding_model"
        rows = self.select(
            f"SELECT org, namespace, countIf({model} = {{model:String}}) AS served, count() AS n, "
            f"groupUniqArray(5)({model}) AS labels FROM {self._from(read, table)} WHERE {rest} "
            "GROUP BY org, namespace HAVING n >= {counting:UInt64} AND served = 0 "
            "ORDER BY n DESC LIMIT 5",
            {**self._bound(read, self.args.org, self.args.namespace), "counting": COUNTING_ROWS},
        )
        if rows:
            org, ns, _, count, labels = rows[0]
            raise Refused(
                f"LABEL MISMATCH on {read.name}: {org}/{ns} holds {count} rows under "
                f"{sorted(labels)} and none under {self.rows_label!r}"
            )

    # -- probes ----------------------------------------------------------------------
    def _from(self, read: Read, table: str) -> str:
        alias = f" AS {read.alias}" if read.alias else ""
        return f"{table}{alias}{' FINAL' if read.final else ''}"

    def _bound(self, read: Read, org: str, ns: str) -> dict[str, Any]:
        return {"org": org, "ns": ns, "model": read.model or self.rows_label, "dim": self.dim}

    def scope_filter(self, read: Read) -> str:
        """The read filter over the run's scope: the cell, an org or one namespace."""
        if self.args.namespace:
            return read.read_filter
        if self.args.org:
            return _without(read.read_filter, "{ns:String}")
        return _without(read.read_filter, "{org:String}", "{ns:String}")

    def read_sets(self, read: Read, table: str) -> list[ReadSet]:
        where = self.scope_filter(read)
        if read.served_in:
            where = f"{where} AND {read.served_in}"
        rows = self.select(
            f"SELECT {self._col(read, 'org')} AS o, {self._col(read, 'namespace')} AS ns, "
            f"count() AS n FROM {self._from(read, table)} WHERE {where} "
            "GROUP BY o, ns HAVING n >= {counting:UInt64} ORDER BY n DESC LIMIT {sets:UInt32}",
            {
                **self._bound(read, self.args.org, self.args.namespace),
                "counting": COUNTING_ROWS,
                "sets": self.args.read_sets,
            },
        )
        return [ReadSet(str(o), str(ns), int(count)) for o, ns, count in rows]

    def _col(self, read: Read, name: str) -> str:
        return f"{read.alias}.{name}" if read.alias else name

    def state(self, read: Read, table: str, params: dict[str, Any]) -> tuple[int, int]:
        """The read set's row count and its table's active patch parts."""
        count = self.select(
            f"SELECT count() FROM {self._from(read, table)} WHERE {read.read_filter}", params
        )
        patches = sum(
            int(p or 0)
            for t, _, _, p in self.select(CODED_COLUMNS_SQL, {"db": database()})
            if f"loom.{t}" == table
        )
        return int(count[0][0]), patches

    def statement(self, read: Read, table: str) -> str:
        dist = f"cosineDistance({read.vector()}, {{q:Array(Float32)}})"
        return (
            f"SELECT round({dist}, 6) AS d FROM {self._from(read, table)} "
            f"WHERE {read.where()} ORDER BY {dist} ASC LIMIT {read.limit}"
        )

    def cached_queries(self, org: str) -> list[list[float]]:
        """SAMPLE of `org`'s cached query vectors, drawn once and shared by every read:
        keys first, so only the drawn rows' vectors are read."""
        if org not in self.cached:
            params = {"org": org, "cm": self.args.cache_model, "dim": self.dim}
            keys = self.select(
                "SELECT key FROM loom.embedding_cache FINAL WHERE org = {org:String} "
                "AND model = {cm:String} AND dim = {dim:UInt16} "
                "ORDER BY rand() LIMIT {n:UInt32}",
                {**params, "n": SAMPLE},
            )
            rows = self.select(
                "SELECT embedding FROM loom.embedding_cache FINAL WHERE model = {cm:String} "
                "AND key IN {keys:Array(String)}",
                {**params, "keys": [str(key) for (key,) in keys]},
            )
            self.cached[org] = [[float(x) for x in vector] for (vector,) in rows]
        return self.cached[org]

    def stored_queries(self, read: Read, table: str, read_set: ReadSet) -> list[dict[str, Any]]:
        """SAMPLE of the read set's own rows as queries, each with the identity its
        read leaves out: identities first, so only the drawn rows' vectors are read."""
        params = self._bound(read, read_set.org, read_set.namespace)
        identity = "agent, user_id, session_id, memory_key"
        source = f"{self._from(read, table)} WHERE {read.read_filter}"
        ids = self.select(
            f"SELECT {identity} FROM {source} ORDER BY rand() LIMIT {{n:UInt32}}",
            {**params, "n": SAMPLE},
        )
        rows = self.select(
            f"SELECT {identity}, {read.column} FROM {source} "
            f"AND ({identity}) IN {{ids:Array(Tuple(String, String, String, String))}}",
            {**params, "ids": [tuple(str(x) for x in row) for row in ids]},
        )
        return [
            {"q": [float(x) for x in vector], "a": a, "u": u, "s": s, "k": k, "self_key": k}
            for a, u, s, k, vector in rows
        ]

    def probe(self, read: Read, table: str, read_set: ReadSet, multiplier: float) -> None:
        if read.self_excluded:
            queries = self.stored_queries(read, table, read_set)
        else:
            queries = [{"q": q} for q in self.cached_queries(read_set.org)]
        sql = self.statement(read, table)
        for query in queries:
            if len(read_set.recalls) >= PROBES:
                return
            params = {**self._bound(read, read_set.org, read_set.namespace), **query}
            before = self.state(read, table, params)
            exact = [float(r[0]) for r in self.select(sql, params, EXACT_SETTINGS)]
            # a stored row as the query finds itself through the codes, unless left out
            if not read.self_excluded and exact and exact[0] <= DISTANCE_TOLERANCE:
                read_set.skipped["a stored row's own vector"] += 1
                continue
            try:
                coded = [float(r[0]) for r in self.select(sql, params, coded_settings(multiplier))]
            except Exception as e:  # noqa: BLE001 — a rejected codes flag stops the run, no exact retry
                raise Refused(f"the codes-first read of {read.name} failed: {e}") from None
            after = self.state(read, table, params)
            if before[0] != after[0]:
                read_set.skipped["rows changed during the probe"] += 1
            elif before[1] or after[1]:
                read_set.skipped["patch parts, where the served reads are exact"] += 1
            else:
                read_set.recalls.append(distance_recall(exact, coded))

    def measure(self, read: Read) -> tuple[dict[str, Any], list[ReadSet] | None]:
        table = read.table_for(self.rows_label)
        multiplier = float(getattr(settings, read.multiplier))
        sent = shortlist_multiplier(read.limit, multiplier)
        line: dict[str, Any] = {
            "read": read.name,
            "table": table,
            "column": read.column,
            "limit": read.limit,
            "multiplier": multiplier,
            "multiplier_name": read.multiplier,
            "multiplier_source": settings_overrides.row(read.multiplier)["source"],
            "sent_multiplier": sent,
        }
        codec = self.codec_of(table, read.column)
        if not codec:
            return {**line, "verdict": "PLAIN"}, None
        if codec_width(codec) != self.dim:
            raise Refused(
                f"{table}.{read.column} is coded at width {codec_width(codec)}, "
                f"not the served {self.dim}"
            )
        # under an alias label, a namespace with no rows of it reads nothing codes-first,
        # or falls back to the base scan that the code_chunks read probes
        if _model_filtered(read) and not read.model:
            self.check_label_mismatch(read, table)
        sets = self.read_sets(read, table)
        for read_set in sets:
            self.probe(read, table, read_set, sent)
        recalls = [r for read_set in sets for r in read_set.recalls]
        return {
            **line,
            "read_sets": [read_set.report() for read_set in sets],
            **summary(recalls),
            "verdict": verdict(sets),
        }, sets

    def run(self) -> int:
        self.adopt_served_settings()
        self.check_labels()
        self.read_codecs()
        self.check_second_labels()
        reads = self.served_reads()
        results: dict[Read, list[ReadSet]] = {}
        verdicts = []
        for read in reads:
            line, sets = self.measure(read)
            self.say(json.dumps(line, sort_keys=True))
            if sets is not None:
                results[read] = sets
                verdicts.append(line["verdict"])
        for site in (*SECOND_LABEL_READS, *SKIPPED_SHAPES, *BOUNDED_READS, *SAME_STATEMENT_READS):
            self.say(f"not probed {site.name}: {site.reason}")
        for column, reason in UNRANKED.items():
            self.say(f"not ranked {column}: {reason}")
        if "FAIL" in verdicts:
            self.say("verdict FAIL")
            return 1
        if "NOT ENOUGH" in verdicts:
            self.say("verdict NOT ENOUGH")
            return 2
        if "PASS" not in verdicts:
            self.say("verdict NO READ SET")
            return 2
        self.say(f"verdict PASS; ceiling {ceiling(results)} rows")
        return 0


def main(argv: list[str] | None = None, ch: Any = None) -> int:
    args = parse(argv)
    try:
        if ch is None:  # building the client connects: a refused connection exits 2
            from server.core.schema import migrate

            ch = migrate.client()
        return Probe(ch, args).run()
    except Refused as e:
        print(f"REFUSED: {e}", flush=True)
        return 2
    except Exception as e:  # noqa: BLE001 — a crash is "could not measure", never a FAIL
        print(f"ERROR: {type(e).__name__}: {e}", flush=True)
        return 2


if __name__ == "__main__":
    sys.exit(main())
