"""Okapi BM25, stated once for every lexical plane.

The memory, knowledge and code planes score their lexical legs in ClickHouse
SQL built here; the tracker's title-weighted BM25F shares the constants and the
IDF. Corpus statistics stay with each plane (their tables differ); what they
feed in is the same: per-token document frequency, the corpus size and the
average document length, in the unit the plane's tf counts.

    idf(t)   = ln(1 + (N - df + 0.5) / (df + 0.5))
    score(d) = sum_t idf(t) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))

The memory and knowledge planes split text into words one way on both sides: the
term-frequency views and the ranked statements with `words_sql`, the query with
`query_tokens`. A word is a run `splitByNonAlpha` keeps, except in a run that holds a
character of a script written without spaces (Chinese, Japanese, Thai, Lao, Khmer,
Myanmar): ICU's word break iterator splits that run into the words its dictionaries
find, ClickHouse's `icu` tokenizer on the write side and icu4py on the query side. The
session plane keeps whole runs on both sides (`run_tokens`).
"""

from __future__ import annotations

import logging
import math
import re
import string
import unicodedata
from collections.abc import Iterable, Iterator
from typing import Any

from icu4py.breakers import WordBreaker

log = logging.getLogger(__name__)

K1 = 1.2
B = 0.75

# The shortest term, in bytes as ClickHouse's `length` counts them, that the
# memory and knowledge term-frequency views index. A shorter query token has
# no document frequency there, so it would take the maximum IDF while its
# substring tf matches nearly every row: the query side drops it too. The
# views' SQL is built from this constant (`terms_sql`); the schema's CREATE
# statements spell the same literal, and a unit test pins the two together.
MIN_TERM_LEN = 3

# What ClickHouse's splitByNonAlpha splits on: ASCII whitespace and ASCII
# punctuation except `~`. Everything else, digits and non-ASCII bytes
# included, stays inside a token.
SEPARATORS = frozenset(string.whitespace + string.punctuation.replace("~", ""))
# A run of the characters `splitByNonAlpha` keeps inside a token.
_RUN = re.compile(f"[^{re.escape(''.join(sorted(SEPARATORS)))}]+")

# The blocks of the scripts written without spaces between words: Thai, Lao, Myanmar,
# Khmer, and Chinese and Japanese with the CJK punctuation and fullwidth forms they are
# written with. A run that holds one of their characters is split into words by ICU's
# word break iterator, whose dictionaries cover these scripts: here by icu4py, in
# ClickHouse by the `icu` tokenizer (`words_sql`), which agree word for word on them.
# Korean is written with spaces and is split as Latin text is.
UNSPACED_BLOCKS = (
    (0x0E00, 0x0EFF),  # Thai, Lao
    (0x1000, 0x109F),  # Myanmar
    (0x1780, 0x17FF),  # Khmer
    (0x19E0, 0x19FF),  # Khmer symbols
    (0x2E80, 0x30FF),  # CJK radicals, CJK symbols and punctuation, Hiragana, Katakana
    (0x31F0, 0x31FF),  # Katakana phonetic extensions
    (0x3400, 0x4DBF),  # CJK extension A
    (0x4E00, 0x9FFF),  # CJK unified ideographs
    (0xA9E0, 0xA9FF),  # Myanmar extended-B
    (0xAA60, 0xAA7F),  # Myanmar extended-A
    (0xF900, 0xFAFF),  # CJK compatibility ideographs
    (0xFF00, 0xFFEF),  # halfwidth and fullwidth forms
    (0x1AFF0, 0x1B16F),  # kana extensions and supplement
    (0x20000, 0x3FFFF),  # CJK extensions B on
)
_UNSPACED = re.compile("[" + "".join(f"{chr(lo)}-{chr(hi)}" for lo, hi in UNSPACED_BLOCKS) + "]")
# The same class as an RE2 pattern inside a ClickHouse string literal.
UNSPACED_SQL = (
    "[" + "".join(f"\\\\x{{{lo:04X}}}-\\\\x{{{hi:04X}}}" for lo, hi in UNSPACED_BLOCKS) + "]"
)
# The locale both iterators open: the dictionaries are chosen by script, not locale.
ICU_LOCALE = "en"
# The categories of the characters that make an ICU segment a word: a letter, a digit or
# a letter number. A segment of punctuation, spaces or symbols is no word, as ClickHouse
# keeps only segments whose rule status is a word's.
_WORD_CATEGORIES = frozenset({"Lu", "Ll", "Lt", "Lm", "Lo", "Nd", "Nl"})


def is_separator(ch: str) -> bool:
    """Whether `splitByNonAlpha` ends a token at the character `ch`."""
    return ch in SEPARATORS


def has_unspaced(text: str) -> bool:
    """Whether `text` holds a character of a script written without spaces. A text index
    splits by `splitByNonAlpha` and holds such a word only when it is a whole run, so the
    statements test it as a substring (`holds_any_sql`)."""
    return _UNSPACED.search(text) is not None


def unspaced(tokens: Iterable[str]) -> list[str]:
    """The tokens of `tokens` that hold a character of a script written without spaces
    (`has_unspaced`), in order."""
    return [t for t in tokens if has_unspaced(t)]


def holds_any_sql(column: str, param: str) -> str:
    """SQL for: the String expression `column` holds one of the strings bound as the
    `Array(String)` parameter `param` as a substring. `multiSearchAny` would refuse more
    than 255 needles, and a long query holds more words than that."""
    return f"arrayExists(w -> position({column}, w) > 0, {{{param}:Array(String)}})"


def word_spans(text: str) -> Iterator[tuple[int, int]]:
    """Where each word of `text` lies, as `words_sql` splits it in ClickHouse: each run
    `splitByNonAlpha` keeps, and inside a run that holds a character of a script written
    without spaces, the words ICU's dictionaries find there in its place."""
    for run in _RUN.finditer(text):
        piece = run.group()
        if not _UNSPACED.search(piece):
            yield run.span()
            continue
        # The segments cover the run end to end; their offsets are counted here in
        # characters, since the iterator's own are UTF-16 units.
        at = run.start()
        for segment in WordBreaker(piece, ICU_LOCALE):
            end = at + len(segment)
            if any(unicodedata.category(ch) in _WORD_CATEGORIES for ch in segment):
                yield at, end
            at = end


def words(text: str) -> list[str]:
    """The words of `text` in order, as `words_sql` splits it (`word_spans`)."""
    return [text[start:end] for start, end in word_spans(text)]


def joined_words(text: str, *, min_len: int) -> list[str]:
    """The words of `query_tokens` that lie in a run holding a character of a script
    written without spaces, a Latin word written against such text (`使用ClickHouse`)
    included. A text index holds the whole run, so none of them is an index token, and a
    pattern that needs a word boundary finds none between `用` and `C`."""
    runs = _RUN.findall((text or "").lower())
    return _kept((word for run in runs if _UNSPACED.search(run) for word in words(run)), min_len)


def unspaced_sql(text: str) -> str:
    """SQL for: the String expression `text` holds a character of a script written without
    spaces. `isASCII` answers an ASCII row before the pattern is read. An `AND`, to be
    parenthesised inside an `OR`."""
    return f"NOT isASCII({text}) AND match({text}, '{UNSPACED_SQL}')"


def words_sql(text: str) -> str:
    """SQL for the words of the String expression `text`, as `words` splits it: the runs
    of `splitByNonAlpha`, and in place of a run that holds a character of
    `UNSPACED_BLOCKS` the words of ClickHouse's `icu` tokenizer. A row of ASCII text, or
    one with no such character, is split by `splitByNonAlpha` alone."""
    split = f"splitByNonAlpha({text})"
    return (
        f"if({unspaced_sql(text)}, "
        f"arrayFlatten(arrayMap(piece -> if(match(piece, '{UNSPACED_SQL}'), "
        f"tokens(piece, 'icu', '{ICU_LOCALE}'), [piece]), {split})), {split})"
    )


def idf(df: int, n: int) -> float:
    """+0.5-smoothed IDF; positive for every term, an unseen one included. A frequency
    above `n` counts as `n`: a plane reads the two at different moments, or from a
    roll-up that still counts rows no longer live, and a match never counts against a row."""
    n = max(n, 0)
    df = min(df, n)
    return math.log(1.0 + (n - df + 0.5) / (df + 0.5))


def term(
    tf: float, idf_t: float, *, dl: float, avgdl: float, k1: float = K1, b: float = B
) -> float:
    """One term's weight, as `bm25_sum_sql` computes it; the denominator is
    floored at 1 so an unmatched term is 0, never 0/0."""
    return idf_t * tf * (k1 + 1.0) / max(tf + k1 * (1.0 - b + b * dl / avgdl), 1.0)


def query_tokens(text: str, *, min_len: int) -> list[str]:
    """The query's terms as the memory and knowledge term-frequency views write them:
    `words` over the lower-cased text, kept when `length(t) >= min_len` (bytes, as
    ClickHouse counts), de-duplicated in order (IDFs are aligned by position). Digits
    stay in the token: `s3bucket`, `k8s`, `ipv6`."""
    return _kept(words((text or "").lower()), min_len)


def run_tokens(text: str, *, min_len: int) -> list[str]:
    """The query's terms as the session plane's views and statements write them:
    `splitByNonAlpha` over the lower-cased text, which keeps a run of a script written
    without spaces whole; kept and de-duplicated as `query_tokens` keeps them."""
    return _kept(_RUN.findall((text or "").lower()), min_len)


def _kept(tokens: Iterable[str], min_len: int) -> list[str]:
    """`tokens` of at least `min_len` bytes, each once, in order."""
    return list(dict.fromkeys(t for t in tokens if len(t.encode()) >= min_len))


def floor_tokens(tokens: list[str]) -> list[str]:
    """The tokens the term-frequency views can know: those of at least
    `MIN_TERM_LEN` bytes, in order."""
    return [t for t in tokens if len(t.encode()) >= MIN_TERM_LEN]


def terms_sql(column: str) -> str:
    """The distinct terms of `column` as the term-frequency views write them: its words
    (`words_sql`) lower-cased, at least `MIN_TERM_LEN` bytes."""
    return (
        f"arrayDistinct(arrayFilter(t -> length(t) >= {MIN_TERM_LEN}, "
        f"arrayMap(t -> lowerUTF8(t), {words_sql(column)})))"
    )


def tf_array_sql(tf: str, tokens: str) -> str:
    """Each query token's term frequency in the row, computed once per token:
    `tf` is an expression over the lambda variable `tok`."""
    return f"arrayMap(tok -> {tf}, {tokens})"


def bm25_term_sql(
    tf: str,
    idf: str,
    *,
    dl: str,
    avgdl: str,
    k1: str | float = K1,
    b: str | float = B,
) -> str:
    """One term's weight, as `term` computes it: `tf` and `idf` are SQL for the term's
    count in the row and its idf, `dl` and `avgdl` SQL in the unit of the count."""
    return (
        f"{idf} * {tf} * ({k1} + 1) / greatest({tf} + {k1} * (1 - {b} + {b} * {dl} / {avgdl}), 1.0)"
    )


def bm25_sum_sql(
    tfs: str,
    idfs: str,
    *,
    dl: str,
    avgdl: str,
    k1: str | float = K1,
    b: str | float = B,
) -> str:
    """The BM25 sum over aligned `tfs` / `idfs` arrays, each element's weight
    `bm25_term_sql`'s. `dl` and `avgdl` are SQL in the same unit; `k1` / `b` are
    literals or bound parameters. The lambda names `tf` and `idf` must not be
    columns of the scanned table."""
    weight = bm25_term_sql("tf", "idf", dl=dl, avgdl=avgdl, k1=k1, b=b)
    return f"arraySum(arrayMap((tf, idf) -> {weight}, {tfs}, {idfs}))"


_STATS_FAILURES: Any = None


def record_stats_failure(plane: str, exc: BaseException) -> None:
    """A corpus-statistics read failed and the plane scores without BM25:
    one warning and one `loom.search.bm25_stats_failures` count, by plane and
    exception class. Never raises."""
    global _STATS_FAILURES
    log.warning(
        "%s BM25 corpus stats read failed, lexical leg unweighted: %s", plane, type(exc).__name__
    )
    try:
        from opentelemetry import metrics as _metrics

        if _STATS_FAILURES is None:
            _STATS_FAILURES = _metrics.get_meter("loom.search").create_counter(
                name="loom.search.bm25_stats_failures",
                description="BM25 corpus-statistics reads that failed open, by plane and error",
                unit="1",
            )
        _STATS_FAILURES.add(1, attributes={"plane": plane[:32], "error": type(exc).__name__[:64]})
    except Exception:  # noqa: BLE001 — telemetry must never fail the search
        pass


__all__ = [
    "B",
    "ICU_LOCALE",
    "K1",
    "MIN_TERM_LEN",
    "UNSPACED_BLOCKS",
    "UNSPACED_SQL",
    "bm25_sum_sql",
    "bm25_term_sql",
    "floor_tokens",
    "has_unspaced",
    "holds_any_sql",
    "idf",
    "joined_words",
    "query_tokens",
    "record_stats_failure",
    "run_tokens",
    "term",
    "terms_sql",
    "tf_array_sql",
    "unspaced",
    "unspaced_sql",
    "word_spans",
    "words",
    "words_sql",
]
