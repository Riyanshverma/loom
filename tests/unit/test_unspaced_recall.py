"""Keyword search finds a word inside a sentence of Chinese, Japanese or Thai, which put
no spaces between words, as it finds a word of Korean, which does. Each sentence of a
committed fixture is a chunk, and each word written inside it is a query of
knowledge.search's lexical leg alone, ranked from the chunks' text and from the postings
the view wrote, on clickhouse-local over the production table definitions. Every
query's sentence must be among its first ten hits: recall@10 of 1 in each language."""

from __future__ import annotations

import json
import random
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from server.core import bm25
from server.core.vectors.index import state as index_state
from server.knowledge.app import bm25 as knowledge_bm25
from server.knowledge.app import lexical_leg
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.test_lexical_postings_rank import _chunk, _db, _q, _vector

pytestmark = pytest.mark.skipif(
    not clickhouse_local.CLICKHOUSE, reason="clickhouse binary not installed"
)

FIXTURE = Path(__file__).parent / "fixtures" / "unspaced_sentences.json"
SENTENCES: dict[str, list[dict[str, object]]] = json.loads(FIXTURE.read_text())
UNSPACED = ("zh", "ja", "th")
_RUN_SPLIT = re.compile("[" + re.escape("".join(sorted(bm25.SEPARATORS))) + "]+")


def _cases() -> Iterator[tuple[str, str, str, str]]:
    """(language, chunk address, sentence, word) for each word of each sentence."""
    for lang, rows in SENTENCES.items():
        for i, row in enumerate(rows):
            text = str(row["text"])
            for word in row["words"]:  # type: ignore[attr-defined]
                yield lang, f"{lang}/{i}", text, str(word)


@pytest.fixture(autouse=True)
def _a_process_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    index_state.reset_cache()
    knowledge_bm25.reset_cache()
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)


def test_each_word_is_inside_a_run_of_its_sentence() -> None:
    """Fails when a fixture word is not written in its sentence, or when a Chinese,
    Japanese or Thai word is a whole `splitByNonAlpha` run of it, which search found
    before the word split: the recall below would then not measure a word inside a run.
    A Korean word is a whole run, since Korean puts spaces between words."""
    assert set(SENTENCES) == {"zh", "ja", "th", "ko"}
    for lang, _uri, text, word in _cases():
        runs = [run.lower() for run in _RUN_SPLIT.split(text) if run]
        assert word in text, (lang, word)
        assert (word in runs) is (lang not in UNSPACED), (lang, word)


async def test_the_keyword_leg_alone_finds_each_word_inside_its_sentence(tmp_path: Path) -> None:
    """Fails when knowledge.search's lexical leg misses a sentence for a word written
    inside it, ranked from the chunks' text or from their postings, or when the two
    rankings differ. Each word's weight is its document frequency over the sentences, as
    the views count it."""
    rng = random.Random(7)
    uris = {
        f"{lang}/{i}": str(row["text"])
        for lang, rows in SENTENCES.items()
        for i, row in enumerate(rows)
    }
    ch = _db(tmp_path, after=[_chunk(uri, text, vector=_vector(rng)) for uri, text in uris.items()])
    terms = {
        uri: set(bm25.query_tokens(text, min_len=bm25.MIN_TERM_LEN)) for uri, text in uris.items()
    }
    found: dict[str, list[bool]] = {lang: [] for lang in SENTENCES}
    for lang, uri, _text, word in _cases():
        tokens = knowledge_bm25.tokenize(word)
        idfs = [bm25.idf(sum(t in held for held in terms.values()), len(uris)) for t in tokens]
        q = _q(tokens, top_k=10, idfs=idfs)
        text_page = await lexical_leg._text_page(q, ch)
        posted = await lexical_leg._postings_page(q, ch)
        assert posted.hits == text_page.hits, (lang, word)
        found[lang].append(uri in {h.source_uri for h in text_page.hits})
    recall = {lang: sum(hits) / len(hits) for lang, hits in found.items()}
    assert recall == {"zh": 1.0, "ja": 1.0, "th": 1.0, "ko": 1.0}
