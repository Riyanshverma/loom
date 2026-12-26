"""BM25 corpus statistics for knowledge.search.

The knowledge plane's lexical leg mirrors memory's: per-token inverse document
frequency from the term-frequency materialized views (`loom.chunk_term_freq`,
uniqExact over the chunk key, fed from each chunk's text and its context),
corpus size and average chunk length in words (context and text) from the
stored length of `loom.chunks` (`doc_len`), Okapi BM25 (`server.core.bm25`)
scored in SQL over the query tokens, fused with the vector leg by reciprocal
rank. Each namespace's corpus size and average length, and each of its terms'
document frequency, is cached in this process for `knowledge_bm25_corpus_ttl_s`
and summed over the namespaces a search reads; a search with more (namespace,
term) pairs than the cache keeps sums them in ClickHouse and stores none.
Tokenisation here must match the views: the lower-cased words of `bm25.words`,
digits included, of at least `bm25.MIN_TERM_LEN` bytes.

The same read says which namespaces the lexical leg ranks from postings
(`postings_namespaces`): beside each namespace's corpus size it counts the live chunks
that carry a vector and the chunk rows of `loom.chunk_terms`, and keeps both as long.
Its corpus size also says which of them are large enough to rank by pruned scoring
(`pruned_namespaces`), which reads each term's frequency per namespace (`dfs`).

Session search reads its own statistics, `loom.session_term_freq` (`session_stats`): per
namespace, corpus (recorded conversations, kept evidence) and month, a term's document
frequency and the corpus size and summed length, keyed by the term's hash. Each
(namespace, corpora, first month, term) answer is cached the same way.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, NamedTuple, Protocol

from server.core import bm25
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _Reads
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import state as index_state
from server.knowledge.domain import chunk_terms as postings
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import chunk_terms
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)


class _StatsClient(Protocol):
    async def query_one(
        self, sql: str, params: dict[str, Any] | None = ...
    ) -> dict[str, Any] | None: ...

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = ...
    ) -> list[dict[str, Any]]: ...


MIN_TOKEN_LEN = bm25.MIN_TERM_LEN


class _Corpus(NamedTuple):
    """What one read found of a namespace's live chunks with text under one model."""

    read_at: float
    n: int
    avgdl: float
    # Those of them that carry a vector: the chunks a search can return.
    rankable: int
    # The namespace's chunk rows in `loom.chunk_terms` of versions that are not retired.
    chunk_rows: int


# Each entry is kept the TTL read at its put; the setting is live, so a reader checks the
# age too, on the wall clock the entry was read at.
# (org, namespace, embedding model) -> what one read found
_CORPUS_CACHE: TtlCache[tuple[str, str, str], _Corpus] = TtlCache(
    lambda: settings.knowledge_bm25_corpus_ttl_s, name="knowledge.bm25_corpus", maxsize=50_000
)
# (org, namespace, term) -> (read at, document frequency)
_DF_CACHE: TtlCache[tuple[str, str, str], tuple[float, int]] = TtlCache(
    lambda: settings.knowledge_bm25_corpus_ttl_s, name="knowledge.bm25_df", maxsize=50_000
)
# (org, namespace, corpora, first month, term) -> (read at, df, rows, dl_sum); the term ''
# is the corpus row, whose df is the number of turns
_SESSION_CACHE: TtlCache[tuple[str, ...], tuple[float, int, int, int]] = TtlCache(
    lambda: settings.knowledge_bm25_corpus_ttl_s, name="knowledge.bm25_sessions", maxsize=50_000
)
# Characters of a term a frequency key holds, at most; a longer term is read on each search.
_CACHED_TERM_CHARS = 64  # not a setting: bounds the bytes one cache key holds


def tokenize(text: str) -> list[str]:
    """Query-side tokens as `loom.chunk_term_freq` writes them: the shared
    BM25 tokenizer at this plane's minimum length."""
    return bm25.query_tokens(text, min_len=MIN_TOKEN_LEN)


async def corpus_stats(
    ch: _StatsClient, *, org: str, namespaces: list[str], embedding_model: str
) -> tuple[int, float]:
    """(N, avgdl) over the live chunks of `namespaces`, each namespace's pair
    cached for `knowledge_bm25_corpus_ttl_s` and the ones missing read in one statement.
    avgdl is the mean of the stored `doc_len`, the words of the split the lexical leg
    counts tf and dl in. A namespace with no chunk is not cached, so the search after
    its first upload reads it again."""
    stats = await _corpus(ch, org=org, namespaces=namespaces, embedding_model=embedding_model)
    n = sum(found.n for found in stats.values())
    words = sum(found.n * found.avgdl for found in stats.values())
    return n, (words / n if n else 0.0)


# One row per namespace that holds a live chunk with text under the model: the corpus
# size, the mean stored length, the chunks among them that carry a vector, and the
# namespace's chunk rows in the postings. One statement, so the two counts a search
# compares are of one moment: read apart, a document written between them would make
# the postings look short until the entry expires. The two counts are stated once, in
# the postings' modules, and a report of the postings reads the same two
# (`store.chunk_terms.postings`).
_CORPUS_SQL = (
    """
    SELECT namespace, n, avgdl, rankable, chunk_rows
    FROM (
        SELECT namespace, count() AS n, toFloat32(avg(doc_len)) AS avgdl,
            countIf("""
    + postings.WITH_VECTOR_SQL
    + """) AS rankable
        FROM loom.chunks
        WHERE org = {org:String} AND namespace IN {nss:Array(String)}
          AND embedding_model = {model:String}
          AND """
    + live_chunk_sql(namespaces="nss", model="model")
    + " AND "
    + postings.WITH_TEXT_SQL
    + """
        GROUP BY namespace
    ) AS held
    LEFT JOIN ("""
    + chunk_terms.CHUNK_ROWS_HELD
    + """) AS posted USING (namespace)
    """
)


async def _corpus(
    ch: _Reads, *, org: str, namespaces: list[str], embedding_model: str
) -> dict[str, _Corpus]:
    """What `corpus_stats` sums, by namespace: the kept entries, and one read of the
    namespaces that have none."""
    now = time.time()
    stats: dict[str, _Corpus] = {}
    missing: list[str] = []
    for ns in namespaces:
        cached = _CORPUS_CACHE.get((org, ns, embedding_model))
        if cached and now - cached.read_at < settings.knowledge_bm25_corpus_ttl_s:
            stats[ns] = cached
        else:
            missing.append(ns)
    if missing:
        rows = await ch.query_all(
            _CORPUS_SQL, params={"org": org, "nss": missing, "model": embedding_model}
        )
        for r in rows:
            ns = str(r["namespace"])
            stats[ns] = _Corpus(
                now,
                int(r["n"] or 0),
                float(r["avgdl"] or 0.0),
                int(r.get("rankable") or 0),
                int(r.get("chunk_rows") or 0),
            )
            _CORPUS_CACHE.put((org, ns, embedding_model), stats[ns])
    return stats


async def postings_namespaces(
    ch: _Reads, *, org: str, namespaces: list[str], embedding_model: str
) -> frozenset[str]:
    """The namespaces of `namespaces` the lexical leg ranks from postings: those whose
    `terms` row says `complete` in the org's kept state (`index_state.slot_values`) and
    whose chunk rows of versions that are not retired are not fewer than their live
    chunks that carry a vector, both as the corpus read counted them. The rule is the
    postings domain's (`text_ranking_reason`), which a report of the postings applies
    too; the counts are read only of the namespaces the state does not rule out.
    Fail closed: a state or a count that cannot be read names no namespace, and a
    namespace this does not name ranks from its text."""
    values = await index_state.slot_values(DOCUMENT_INDEX, org)
    if values is None:
        return frozenset()
    states = {ns: values.get((ns, postings.TERMS), "") for ns in namespaces}
    asked = [ns for ns, state in states.items() if postings.text_ranking_reason(state) is None]
    if not asked:
        return frozenset()
    try:
        stats = await _corpus(ch, org=org, namespaces=asked, embedding_model=embedding_model)
    except Exception as e:  # noqa: BLE001 — unread counts rank from text, they must not fail the search
        log.warning(
            "chunks of org %s not counted; its lexical leg ranks from text: %s",
            log_value(org),
            error_summary(e),
        )
        return frozenset()
    return frozenset(
        ns
        for ns, found in stats.items()
        if postings.text_ranking_reason(
            states[ns], rankable=found.rankable, chunk_rows=found.chunk_rows
        )
        is None
    )


async def pruned_namespaces(
    ch: _Reads, *, org: str, namespaces: list[str], embedding_model: str
) -> frozenset[str]:
    """The namespaces of `namespaces` whose live chunks with text, as the corpus read
    counted them, are at least `knowledge_bm25_prune_min_chunks`: a postings ranking
    over them reads only the postings that can reach its window (`domain.bm25_prune`).
    A read that fails names none, and the ranking scores every posting, which returns
    the same rows."""
    least = settings.knowledge_bm25_prune_min_chunks
    try:
        stats = await _corpus(ch, org=org, namespaces=namespaces, embedding_model=embedding_model)
    except Exception as e:  # noqa: BLE001 — unread sizes score every posting, which returns the same rows
        log.warning(
            "chunks of org %s not counted; its lexical leg scores every posting: %s",
            log_value(org),
            error_summary(e),
        )
        return frozenset()
    return frozenset(ns for ns, found in stats.items() if found.n >= least)


async def idfs_for(
    ch: _StatsClient, *, org: str, namespaces: list[str], tokens: list[str], n_docs: int
) -> list[float]:
    """Per-token IDF aligned with `tokens`, its document frequency summed over
    `namespaces`; a token absent from the view has df 0 and gets the maximum
    IDF (rare term, if it matches at all). The frequencies are `dfs`'s. A search with
    more (namespace, term) pairs than the cache keeps would evict its own entries: its
    frequencies are summed in ClickHouse, one row a term, and none is stored."""
    terms = list(dict.fromkeys(tokens))
    if len(namespaces) * len(terms) > _DF_CACHE.maxsize:
        rows = await ch.query_all(
            """
            SELECT term, sum(df) AS df
            FROM (
                SELECT term, namespace, uniqExactMerge(df_state) AS df
                FROM loom.chunk_term_freq
                WHERE org = {org:String} AND namespace IN {nss:Array(String)}
                  AND term IN {terms:Array(String)}
                GROUP BY term, namespace
            )
            GROUP BY term
            """,
            params={"org": org, "nss": namespaces, "terms": terms},
        )
        summed = {str(r["term"]): int(r["df"] or 0) for r in rows}
        return [bm25.idf(summed.get(t, 0), n_docs) for t in tokens]
    found = await dfs(ch, org=org, namespaces=namespaces, tokens=terms)
    return [bm25.idf(sum(found[ns, t] for ns in namespaces), n_docs) for t in tokens]


async def dfs(
    ch: _Reads, *, org: str, namespaces: list[str], tokens: list[str]
) -> dict[tuple[str, str], int]:
    """Each token's document frequency in each of `namespaces`, by (namespace, term).
    Each is cached for `knowledge_bm25_corpus_ttl_s`, 0 included, and the ones missing
    are read in one statement. A term over `_CACHED_TERM_CHARS`, and every pair of a
    read with more pairs than the cache keeps, is read each time and not stored."""
    terms = list(dict.fromkeys(tokens))
    keep = len(namespaces) * len(terms) <= _DF_CACHE.maxsize
    now = time.time()
    found: dict[tuple[str, str], int] = {}
    for ns in namespaces if keep else ():
        for term in terms:
            cached = _DF_CACHE.get((org, ns, term))
            if cached and now - cached[0] < settings.knowledge_bm25_corpus_ttl_s:
                found[ns, term] = cached[1]
    missing_nss = [ns for ns in namespaces if any((ns, t) not in found for t in terms)]
    missing_terms = [t for t in terms if any((ns, t) not in found for ns in namespaces)]
    if missing_nss:
        rows = await ch.query_all(
            """
            SELECT namespace, term, uniqExactMerge(df_state) AS df
            FROM loom.chunk_term_freq
            WHERE org = {org:String} AND namespace IN {nss:Array(String)}
              AND term IN {terms:Array(String)}
            GROUP BY namespace, term
            """,
            params={"org": org, "nss": missing_nss, "terms": missing_terms},
        )
        read = {(str(r["namespace"]), str(r["term"])): int(r["df"] or 0) for r in rows}
        for ns in missing_nss:
            for term in missing_terms:
                found[ns, term] = read.get((ns, term), 0)
                if keep and len(term) <= _CACHED_TERM_CHARS:
                    _DF_CACHE.put((org, ns, term), (now, found[ns, term]))
    return found


async def lexical_stats(
    ch: _StatsClient,
    *,
    org: str,
    namespaces: list[str],
    embedding_model: str,
    tokens: list[str],
) -> tuple[float, list[float]]:
    """(avgdl, idfs aligned with `tokens`) for the lexical leg over
    `namespaces`; (0.0, []) on a cold corpus or a failed read, which leaves the
    vector leg (and, in hybrid mode, the exact-key leg)."""
    try:
        n_docs, avgdl = await corpus_stats(
            ch, org=org, namespaces=namespaces, embedding_model=embedding_model
        )
        if n_docs <= 0:
            return avgdl, []
        return avgdl, await idfs_for(
            ch, org=org, namespaces=namespaces, tokens=tokens, n_docs=n_docs
        )
    except Exception as e:  # noqa: BLE001 — stats are an optimisation of ranking
        degradations.partial("knowledge", "lexical_leg_dropped", e)
        bm25.record_stats_failure("knowledge", e)
        return 0.0, []


# Query tokens whose document frequency a session search reads, at most; a long prompt's
# later words are left out.
MAX_STAT_TOKENS = 48  # not a setting: bounds the statistics read
# The rarest of them that narrow and score the words ranking, at most.
MAX_LEXICAL_TOKENS = 16  # not a setting: bounds the ranking's per-turn work


@dataclass(frozen=True, slots=True)
class SessionStats:
    # Distinct turns over the namespaces, corpora and months read.
    n: int
    avgdl: float
    # Per query token, summed over the namespaces.
    df: dict[str, int]


_SESSION_STATS_SQL = """
WITH {terms:Array(String)} AS ts, arrayMap(t -> cityHash64(t), ts) AS hs
SELECT namespace,
       if(term_hash = 0, '', ts[indexOf(hs, term_hash)]) AS term,
       uniqCombined64Merge(12)(df_state) AS df,
       sum(rows) AS turns, sum(dl_sum) AS length_sum
FROM loom.session_term_freq
WHERE org = {org:String} AND namespace IN {nss:Array(String)}
  AND corpus IN {corpora:Array(String)}
  AND term_hash IN (SELECT arrayJoin(arrayPushFront(
          arrayMap(t -> cityHash64(t), {terms:Array(String)}), toUInt64(0))))
"""
# Only the months inside each namespace's retention window; a namespace without one reads
# from month 0.
_FLOOR_SQL = """
  AND month >= transform(toString(namespace), {floor_ns:Array(String)},
                         {floor_m:Array(UInt32)}, toUInt32(0))
"""


async def session_stats(
    ch: _StatsClient,
    *,
    org: str,
    namespaces: list[str],
    corpora: tuple[str, ...],
    floor_months: dict[str, int],
    tokens: list[str],
) -> SessionStats | None:
    """The word statistics of `corpora` in `namespaces` for `tokens`: the number of turns,
    their average length and each token's document frequency, summed over the namespaces.
    `floor_months` holds, for each namespace with a retention window, the first month
    (YYYYMM) inside it. Each (namespace, term) answer is cached for
    `knowledge_bm25_corpus_ttl_s`, a zero frequency included; a term longer than
    `_CACHED_TERM_CHARS` is read every time, and a read of more pairs than the cache keeps
    stores none. None when the read fails: the words leg then runs without scores."""
    try:
        return await _session_stats(
            ch,
            org=org,
            namespaces=namespaces,
            corpora=corpora,
            floor_months=floor_months,
            tokens=tokens,
        )
    except Exception as e:  # noqa: BLE001 — statistics only order the words leg, which runs without them
        degradations.partial("sessions", "bm25_stats_dropped", e)
        bm25.record_stats_failure("sessions", e)
        return None


async def _session_stats(
    ch: _StatsClient,
    *,
    org: str,
    namespaces: list[str],
    corpora: tuple[str, ...],
    floor_months: dict[str, int],
    tokens: list[str],
) -> SessionStats:
    now = time.time()
    terms = ["", *dict.fromkeys(tokens)]  # '' is the corpus row
    sources = ",".join(corpora)

    def key(ns: str, term: str) -> tuple[str, ...]:
        return (org, ns, sources, str(floor_months.get(ns, 0)), term)

    # (namespace, term) -> (df, rows, dl_sum)
    found: dict[tuple[str, str], tuple[int, int, int]] = {}
    for ns in namespaces:
        for term in terms:
            cached = _SESSION_CACHE.get(key(ns, term))
            if cached and now - cached[0] < settings.knowledge_bm25_corpus_ttl_s:
                found[ns, term] = cached[1:]
    missing_nss = [ns for ns in namespaces if any((ns, t) not in found for t in terms)]
    missing_terms = [t for t in terms if any((ns, t) not in found for ns in namespaces)]
    if missing_nss:
        params: dict[str, Any] = {
            "org": org,
            "nss": missing_nss,
            "corpora": list(corpora),
            "terms": [t for t in missing_terms if t],
        }
        sql = _SESSION_STATS_SQL
        floors = {ns: floor_months[ns] for ns in missing_nss if ns in floor_months}
        if floors:
            sql += _FLOOR_SQL
            params.update(floor_ns=list(floors), floor_m=list(floors.values()))
        rows = await ch.query_all(sql + "GROUP BY namespace, term_hash", params=params)
        read = {
            (str(r["namespace"]), str(r["term"])): (
                int(r["df"] or 0),
                int(r["turns"] or 0),
                int(r["length_sum"] or 0),
            )
            for r in rows
        }
        keep = len(missing_nss) * len(missing_terms) <= _SESSION_CACHE.maxsize
        for ns in missing_nss:
            for term in missing_terms:
                found[ns, term] = read.get((ns, term), (0, 0, 0))
                if keep and len(term) <= _CACHED_TERM_CHARS:
                    _SESSION_CACHE.put(key(ns, term), (now, *found[ns, term]))
    turns = sum(found[ns, ""][1] for ns in namespaces)
    length = sum(found[ns, ""][2] for ns in namespaces)
    return SessionStats(
        n=sum(found[ns, ""][0] for ns in namespaces),
        avgdl=length / turns if turns else 0.0,
        df={t: sum(found[ns, t][0] for ns in namespaces) for t in terms[1:]},
    )


def rarest(tokens: list[str], stats: SessionStats | None) -> list[str]:
    """The `MAX_LEXICAL_TOKENS` tokens with the lowest document frequency, ties in query
    order; without statistics, the first ones in query order."""
    if stats is None:
        return tokens[:MAX_LEXICAL_TOKENS]
    by_rarity = sorted(range(len(tokens)), key=lambda i: (stats.df.get(tokens[i], 0), i))
    return [tokens[i] for i in by_rarity[:MAX_LEXICAL_TOKENS]]


def reset_cache() -> None:
    _CORPUS_CACHE.clear()
    _DF_CACHE.clear()
    _SESSION_CACHE.clear()


__all__: list[str] = [
    "MAX_LEXICAL_TOKENS",
    "MAX_STAT_TOKENS",
    "MIN_TOKEN_LEN",
    "SessionStats",
    "corpus_stats",
    "dfs",
    "idfs_for",
    "lexical_stats",
    "postings_namespaces",
    "pruned_namespaces",
    "rarest",
    "reset_cache",
    "session_stats",
    "tokenize",
]
