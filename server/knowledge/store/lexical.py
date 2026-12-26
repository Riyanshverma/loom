"""The statements of knowledge.search's ranked lexical leg over `loom.chunks`: the
ranking, which reads the two lower-case text columns and no vector, and the read that
orders one tie group by distance, from the chunks' coded copy where a read takes it. The
exact-key leg's two statements of the same kind: its ranking reads the chunks' keys and
no vector. The rows of a page are read at their keys (`source_candidates.chunks_at`).
Also the ranking of copy rows that a tie group and the vector leg's scan of a complete
copy share (`ranked_sql`), and the terms of the exact match on every word of the query,
which every leg filters by; a literal string's are the document-set filter's
(`server.knowledge.domain.docset`)."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from typing import Any, Protocol

from server.core import bm25, naming
from server.core.background import gather_or_cancel
from server.core.vectors.search_settings import vector_search_settings
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS, nearest_unretired

# The words a chunk is scored in: its context's then its text's, as `bm25.words_sql`
# splits them. ICU's split costs a read of Chinese text about what it costs the insert,
# so a chunk whose context or text holds a character of a script written without spaces
# stores its words in `unspaced_words` (`UNSPACED_WORDS`, migration 460) and the read
# takes them from there. Every other chunk stores [] and its words are its runs, and so
# are those of a chunk of such text with no word in it, which no query word equals.
UNSPACED_WORDS = (
    f"if(({bm25.unspaced_sql('context_lc')}) OR ({bm25.unspaced_sql('content_lc')}), "
    f"arrayConcat({bm25.words_sql('context_lc')}, {bm25.words_sql('content_lc')}), [])"
)
WORDS = (
    "if(notEmpty(unspaced_words), unspaced_words, "
    "arrayConcat(splitByNonAlpha(context_lc), splitByNonAlpha(content_lc)))"
)
# A chunk is a lexical candidate when a query token has a positive count in the words
# the score counts, so no candidate scores 0 and no chunk that scores is left out.
CANDIDATE = "hasAny(words, {toks:Array(String)})"
# A chunk with no text is left out of the corpus statistics and the document
# frequencies, so it is no lexical candidate either, whatever its context.
HAS_TEXT = "content_lc != ''"
# The text indexes' tokenizer splits at every ASCII byte that is not a letter or a digit.
# The score's `splitByNonAlpha` keeps `~`, DEL and the control bytes other than whitespace
# inside a word, so a query token can hold them.
_INDEX_SPLIT = re.compile(r"[\x00-/:-@\[-`{-\x7f]+")
# A candidate holds one of the query's index tokens (`index_tokens`) in its text or its
# context, so a part or granule the text indexes say holds none is skipped. It keeps
# every row `CANDIDATE` keeps but one: a Latin word written against a run of a script
# written without spaces (`使用ClickHouse`) is a word, and the indexes hold the whole run
# (docs/architecture/clickhouse.md, "The word split"). `CANDIDATE` still decides.
_INDEXED = (
    "hasAnyTokens(content_lc, {itoks:Array(String)}) "
    "OR hasAnyTokens(context_lc, {itoks:Array(String)})"
)
TOKEN_GUARD = f"({_INDEXED})"


def _held(param: str) -> str:
    """The chunk's text or its context holds one of the strings bound as `param` as a
    substring. A word ICU found inside a run of a script written without spaces is no
    index token, since the indexes hold the whole run, and a chunk whose words hold it
    holds it as a substring: the test drops no candidate, though it prunes no granule."""
    return f"{bm25.holds_any_sql('content_lc', param)} OR {bm25.holds_any_sql('context_lc', param)}"


def held_word(param: str) -> str:
    """The chunk's words (`WORDS`) hold one of the words bound as `param`, read only for a
    chunk that holds one as a substring (`_held`)."""
    return f"({_held(param)}) AND hasAny({WORDS}, {{{param}:Array(String)}})"


# A chunk version's key, the same columns in `loom.chunks` and in its coded copy.
KEY = "namespace, source_uri, chunk_idx, doc_version"
# The exact-key leg. A chunk is a candidate when its `keys` hold one of the query's
# keys, and it is scored by how many of them it holds. The query's keys are not bound
# as `keys`: the row read binds a page's chunk keys under that name
# (`source_candidates.chunks_at`).
KEY_CANDIDATE = "hasAny(keys, {query_keys:Array(String)})"
KEYS_MATCHED = "arrayIntersect(keys, {query_keys:Array(String)})"
KEYS_MATCHED_N = f"length({KEYS_MATCHED})"
# The rows the compact-code read rescores to order the leg's tie group, for each row
# of the leg's page. Measured on 5,000 chunks that hold one key, with distinct vectors
# of 3,072 dimensions around five centres, against the exact order: of the nearest 20,
# a multiplier of 3 kept 0.84, 6 kept 0.95 and 10 kept every one, as it did for pages
# of 30 to 300 (`tests/integration/test_keys_leg_ch.py`).
KEYS_GROUP_SHORTLIST = 10.0  # not a setting: the value that holds the leg's recall bar
# A statement that names a text-index function reads the index as a skip index only:
# its direct read can drop rows under ORDER BY ... LIMIT.
_DIRECT_READ_OFF = {"query_plan_direct_read_from_text_index": 0}


class Reader(Protocol):
    """A client that reads, each statement with its own settings: the search's own, or the
    process's."""

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
        *,
        settings: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...


def every_token(
    tokens: list[str], joined: Collection[str] = ()
) -> tuple[list[str], dict[str, Any]]:
    """One term for each of `tokens`, with its parameter: the chunk's text or its
    context holds the token. Each is a text-index function over one token, so a part
    that has the index is pruned by every term. A word of a script written without
    spaces, or one of `joined`, which the query wrote in a run of such a script, is no
    index token, since the indexes hold the whole run: its term finds it among the
    chunk's words (`held_word`)."""
    return [_every_term(i, token, joined) for i, token in enumerate(tokens)], {
        f"every{i}": [token] for i, token in enumerate(tokens)
    }


def _every_term(i: int, token: str, joined: Collection[str]) -> str:
    """The term of `every_token` for its `i`th token, `token`."""
    if token in joined or bm25.has_unspaced(token):
        return held_word(f"every{i}")
    return (
        f"(hasAnyTokens(content_lc, {{every{i}:Array(String)}}) "
        f"OR hasAnyTokens(context_lc, {{every{i}:Array(String)}}))"
    )


def index_tokens(tokens: Sequence[str]) -> list[str]:
    """Each of `tokens` as the text indexes split it, each once, in order. A chunk whose
    words hold a token holds each of its pieces as an index token, so a guard on them
    drops no candidate, but for a Latin word written against a run of a script written
    without spaces (`TOKEN_GUARD`). [] when a token is all separators: no index token
    stands for it, and a guard without it would drop the chunks that hold it."""
    pieces: list[str] = []
    for token in tokens:
        parts = [part for part in _INDEX_SPLIT.split(token) if part]
        if not parts:
            return []
        pieces += parts
    return list(dict.fromkeys(pieces))


def guarded(where: list[str], params: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """`where` and `params` with a guard on the tokens `params["toks"]`: `TOKEN_GUARD` on
    their index tokens, or on those of the tokens that are no word of a script written
    without spaces, ORed with a substring test of those words. No guard when no index
    token stands for one of the others."""
    joined = bm25.unspaced(params["toks"])
    plain = [t for t in params["toks"] if not bm25.has_unspaced(t)]
    itoks = index_tokens(plain)
    if plain and not itoks:
        return where, params
    if not joined:
        return [*where, TOKEN_GUARD], {**params, "itoks": itoks}
    if not itoks:
        return [*where, f"({_held('utoks')})"], {**params, "utoks": joined}
    guard = f"({_INDEXED} OR {_held('utoks')})"
    return [*where, guard], {**params, "itoks": itoks, "utoks": joined}


def text_index_settings(where: list[str]) -> dict[str, Any]:
    """The `query_all` arguments of a statement filtered by `where`: direct read from
    the text index off when a term names a text-index function, and nothing otherwise."""
    if any("hasAnyTokens(" in term or "hasAllTokens(" in term for term in where):
        return {"settings": dict(_DIRECT_READ_OFF)}
    return {}


def score_sql() -> str:
    """Okapi BM25 of a chunk over `{toks}` and `{idfs}`, tf and the length both counted
    in `words`: the array is split for tf already, so its length costs no second read."""
    return bm25.bm25_sum_sql(
        bm25.tf_array_sql("countEqual(words, tok)", "{toks:Array(String)}"),
        "{idfs:Array(Float32)}",
        dl="length(words)",
        avgdl="{avgdl:Float32}",
    )


async def ranked(
    ch: Reader,
    where: list[str],
    params: dict[str, Any],
    *,
    window: int,
    counted: tuple[str, str] = ("", ""),
) -> list[dict[str, Any]]:
    """The first `window` candidate keys under `where` by score, then by key: each
    one's key, its score and the score's bits, which say whether two keys tie. The
    table is a plain MergeTree, so one key can hold several rows; the statement keeps
    the best-scored row of each, so a key takes one place of the window. It names
    neither the vector nor `content`; the token guard lets the text indexes skip the
    parts and granules that hold no query token. `counted` is what a statement that
    counts withheld copies adds: its columns and its LIMIT's factor
    (`assigned_source.counted_columns`, or `stale_column` for one whose `where` keeps
    the withheld copies only)."""
    where, params = guarded(where, params)
    columns, rows = counted
    return await ch.query_all(
        f"""
        WITH {WORDS} AS words
        SELECT {KEY}, {score_sql()} AS lexical,
            reinterpretAsUInt64(lexical) AS lexical_bits{columns}
        FROM loom.chunks
        WHERE {" AND ".join([*where, CANDIDATE, HAS_TEXT])}
        ORDER BY lexical DESC, {KEY}
        LIMIT 1 BY {KEY}
        LIMIT {{window:UInt32}}{rows}
        """,
        # The ranking names no vector: the query's is not sent with it.
        params={**_without(params, "q", "top_k"), "window": int(window)},
        **text_index_settings(where),
    )


def ranked_sql(
    where: str,
    *,
    keyed: bool,
    limit: str,
    settings: str,
    words: str = "",
    columns: str = "",
) -> str:
    """A statement that ranks copy rows by their distance from the query `{q}`, nearest
    first, `limit` (a placeholder) of them at most: each one's key, distance and
    `columns`, which read the copy row. It reads the org, the names the rows are read in
    and the model bound as `org`, `nss` and `model`, as a search's scope binds them.

    `where` is a scope over the copy rows themselves, which carry the label columns, the
    hidden flag, the user, the session and the address: the statement streams them as a
    scan of `loom.chunks` does. With `keyed`, `where` is a scope over `loom.chunks`
    instead, for a condition on a column the copy does not carry (a tag, a date, the
    text), and the copy rows ranked are those of the chunk keys it selects. A ready copy
    holds every version of a namespace's chunks that carries a vector, a retired one's
    too, so the keys alone decide what is ranked, and a read at a past time ranks what it
    read then. ClickHouse holds every selected key in memory, and the set of keys alone
    prunes the copy's granules, through its sort key and its bloom index on `source_uri`,
    as a separate set of their addresses would: the scope's chunks are read once. `words`
    is a WITH clause the chunks' condition reads, and `settings` the statement's vector
    search settings, whose bare `ORDER BY distance ASC LIMIT` it keeps."""
    scope = (
        "org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND embedding_model = {model:String}"
    )
    if keyed:
        scope += f" AND ({KEY}) IN ({words}SELECT {KEY} FROM loom.chunks WHERE {where})"
    elif where:
        scope += f" AND {where}"
    return (
        f"SELECT {KEY}, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance{columns} "
        f"FROM loom.chunk_ivf WHERE {scope} ORDER BY distance ASC LIMIT {limit} {settings}"
    ).rstrip()


def nearest_sql(
    chunks_where: str,
    *,
    places: int,
    copy: bool,
    words: str = "",
    fetch_multiplier: float | None = None,
) -> str:
    """A statement that orders the chunks `chunks_where` selects by their distance from
    the query alone, the `{places}` nearest of them, each one's key and distance: the
    one order the compact-code read serves, with the shortlist `fetch_multiplier` asks
    for (the deployment's for None). With `copy` it ranks their copy rows among the keys
    of the group the condition bounds, one exact score's candidates (`ranked_sql`), codes
    first where the copy's column carries the codec; else their own, which only a
    readable shadow keeps. `words` is a WITH clause the condition
    reads. It returns rows, not keys: a `LIMIT 1 BY` the key between the order and the
    limit is a shape that read does not serve."""
    if copy:
        coded = vector_search_settings(
            limit=places, fetch_multiplier=fetch_multiplier, table="loom.chunk_ivf"
        )
        return ranked_sql(
            chunks_where, keyed=True, limit="{places:UInt32}", settings=coded, words=words
        )
    settings = vector_search_settings(
        limit=places, fetch_multiplier=fetch_multiplier, table="loom.chunks"
    )
    return (
        f"{words}SELECT {KEY}, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance "
        f"FROM loom.chunks WHERE {chunks_where} "
        f"ORDER BY distance ASC LIMIT {{places:UInt32}} {settings}"
    ).rstrip()


# The rows of the readable shadows bound as `shadows` alone, which hold no copy rows: a
# read of the copy reads theirs from the chunks beside it.
IN_SHADOWS = "has({shadows:Array(String)}, namespace)"


async def nearest(
    ch: Reader,
    where: list[str],
    terms: list[str],
    params: dict[str, Any],
    *,
    places: int,
    words: str = "",
    shortlist: float | None = None,
) -> list[dict[str, Any]]:
    """The rows of `nearest_sql` over the chunks the scope `where` and the group's own
    `terms` select, bound to `params`, the `places` nearest, nearest first, ranked from
    their copy rows. A key whose copy row was written again before the delete of the
    first applied holds two rows: the copy is ranked `CANDIDATE_SPARE_KEYS` rows past
    `places`, and each key keeps its nearest row. `shortlist`: the rows the compact-code
    read rescores, the spare rows among them (the deployment's multiplier for None). The
    readable shadows among the names the scope binds as `nss` have no copy rows: their
    chunks are ranked on their own vectors in a statement sent beside, and the two lists
    merge by distance. A scope of shadows alone sends that statement only."""
    condition = " AND ".join([*where, *terms])
    sent = text_index_settings(where)
    depth = int(places) + CANDIDATE_SPARE_KEYS
    sql = nearest_sql(
        condition,
        places=depth,
        copy=True,
        words=words,
        fetch_multiplier=_multiplier(shortlist, depth),
    )
    bound = {**params, "places": depth}
    names = params.get("nss", ())
    shadows = [name for name in names if naming.is_shadow(name)]
    if not shadows:
        return _first_of_each_key(await ch.query_all(sql, params=bound, **sent), places)
    beside = nearest_sql(
        f"{condition} AND {IN_SHADOWS}",
        places=places,
        copy=False,
        words=words,
        fetch_multiplier=_multiplier(shortlist, places),
    )
    in_shadows = {**params, "places": int(places), "shadows": shadows}
    if len(shadows) == len(names):
        return await ch.query_all(beside, params=in_shadows, **sent)
    copied, shadowed = await gather_or_cancel(
        ch.query_all(sql, params=bound, **sent),
        ch.query_all(beside, params=in_shadows, **sent),
    )
    merged = sorted([*copied, *shadowed], key=lambda r: float(r["distance"]))
    return _first_of_each_key(merged, places)


def _multiplier(shortlist: float | None, limit: int) -> float | None:
    """The fetch multiplier under which a read of `limit` rows rescores `shortlist` rows;
    None for None. Half a row over survives ClickHouse's Float32 rounding of the
    multiplier, ClickHouse refuses one above 1000, and one below 1 would fetch fewer rows
    than the read's `LIMIT`."""
    return None if shortlist is None else min(max((shortlist + 0.5) / limit, 1.0), 1000.0)


def _first_of_each_key(rows: list[dict[str, Any]], places: int) -> list[dict[str, Any]]:
    """The first row of each of the first `places` chunk keys among `rows`, in their
    order (`nearest_unretired`: a copy row carries no retired flag)."""
    return list(nearest_unretired(rows, places)[0].values())


async def tie_group(
    ch: Reader,
    where: list[str],
    params: dict[str, Any],
    *,
    bits: int,
    places: int,
) -> list[dict[str, Any]]:
    """The `places` nearest candidates under `where` whose score has exactly `bits`:
    the tie group at a page's cut, ordered by distance alone (`nearest`, from their copy
    rows). The order is exact when the group is no larger than the
    compact-code read's short list, and the vector leg's order otherwise. A key that holds
    several chunk rows among the nearest is returned once a row and its caller keeps the
    first; a ranking of the copy returns one row a key (`nearest`). It carries the
    ranking's token guard."""
    where, params = guarded(where, params)
    tied = f"reinterpretAsUInt64({score_sql()}) = {{bits:UInt64}}"
    return await nearest(
        ch,
        where,
        [CANDIDATE, HAS_TEXT, tied],
        {**_without(params, "top_k"), "bits": int(bits)},
        places=places,
        words=f"WITH {WORDS} AS words ",
    )


async def keys_ranked(
    ch: Reader, where: list[str], params: dict[str, Any], *, window: int
) -> list[dict[str, Any]]:
    """The exact-key leg's ranking: the first `window` chunk keys under `where` whose
    `keys` hold one of `{query_keys}`, by how many of them they hold, then by key. Each
    row is a key and that count, `matched_n`, which says whether two keys tie. One row
    a key, as in `ranked`. It reads `keys` and what `where` filters on: no vector and no
    text. The `keys` bloom index skips the granules that hold none of the query's."""
    return await ch.query_all(
        f"""
        SELECT {KEY}, {KEYS_MATCHED_N} AS matched_n
        FROM loom.chunks
        WHERE {" AND ".join([*where, KEY_CANDIDATE])}
        ORDER BY matched_n DESC, {KEY}
        LIMIT 1 BY {KEY}
        LIMIT {{window:UInt32}}
        """,
        # The ranking names no vector: the query's is not sent with it.
        params={**_without(params, "q", "top_k"), "window": int(window)},
        **text_index_settings(where),
    )


async def keys_tie_group(
    ch: Reader,
    where: list[str],
    params: dict[str, Any],
    *,
    matched_n: int,
    places: int,
    page_rows: int,
) -> list[dict[str, Any]]:
    """The `places` nearest chunks under `where` that hold exactly `matched_n` of
    `{query_keys}`: the exact-key leg's tie group at a page's cut, ordered by distance
    alone, as `tie_group` orders the lexical leg's, from their copy rows. It
    returns rows, not keys, for the same reason.

    The compact-code read's short list is `KEYS_GROUP_SHORTLIST` rows for each row of
    `page_rows`, the leg's page, whatever part of that page the group fills: a group
    that fills three places of twenty is cut from the short list a group that fills all
    twenty is. It holds at most 1,000 rows a place, a cap of Loom's own set at
    ClickHouse's largest multiplier. The statement's `LIMIT` is `places` and the
    `CANDIDATE_SPARE_KEYS` spare rows a ranking of the copy reads past them (`nearest`),
    which come from the same short list. The order is exact when the group is no larger
    than the short list."""
    tied = f"{KEYS_MATCHED_N} = {{matched_n:UInt32}}"
    return await nearest(
        ch,
        where,
        [KEY_CANDIDATE, tied],
        {**_without(params, "top_k"), "matched_n": int(matched_n)},
        places=places,
        shortlist=min(KEYS_GROUP_SHORTLIST * page_rows, 1000.0 * places),
    )


def _without(params: dict[str, Any], *names: str) -> dict[str, Any]:
    return {name: value for name, value in params.items() if name not in names}
