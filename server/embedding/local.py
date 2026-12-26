"""Local CPU embedder via `fastembed` (ONNX), no API key: `local` or
`local:<alias>`.

The released stack's embedder. The models are lower-dim and weaker on
paraphrase-heavy retrieval than the hosted ones; the trade is no vendor and no
network: their files are pinned and checked (`local_models`), and the image carries
the default one. Each emits its own dim and cosine distribution, which
`LOOM_ADAPTIVE_THRESHOLDS` calibrates the search gates to, and switching to or from
one needs a full re-embed.

Each model counts an input with its own tokenizer and refuses one past its pinned limit
(`PinnedModel.max_input_tokens`): the runtime would otherwise keep its head silently.

A model whose card prescribes an instruction before a query gets it here
(`PinnedModel.query_prefix`): `embed` is the query path, and `embed_many` sends a document
as it is. fastembed's own `query_embed` and `passage_embed` add no prefix, and a release
that started adding one would shift a pinned space, so the prefix is Loom's and fastembed
is only ever asked to `embed`. A query is cut to the limit with its prefix counted.

A model with a token budget per inference (`PinnedModel.max_batch_tokens`) has its batches
split to fit it and runs one inference at a time in the process, on a thread of its own
(`_inference_executor`), since its activations grow with the square of the input. A query
within its query lane runs on a second thread beside it (`PinnedModel.query_lane_tokens`),
where the callers of one org, or of one request under private work, that send the same query
share one inference (`_on_query_lane`).

Outside the backfill's one-thread streams (`share_cpus`), which embed each text alone, a
model pinned with `PinnedModel.serial_batches` embeds its document batches one at a time in
the process, on such a thread too, each on every thread the process has: a batch of long
texts holds their activations beside a large model. Its queries, one text each, run beside
a batch, on the loop's default executor.

A session loads once per embedder, on a thread of `_LOADS`, however many callers wait for
it and whichever of them is cancelled meanwhile (`_ensure_loaded`).

`fastembed` and `tokenizers` are the optional `local-embedder` extra, imported lazily.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import platform
import threading
import time
from collections.abc import Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from typing import ClassVar, Literal, Protocol

from server.core import request_work
from server.embedding import local_models
from server.embedding._cache import cached_embed, consume_exception
from server.embedding._provider import check_size, fit_query
from server.embedding.normalize import query_text
from server.observability.genai import admitted_org, cache_org
from server.settings.catalog import DEFAULT_LOCAL_EMBEDDING_MODEL, LOCAL_EMBEDDING_MODELS

log = logging.getLogger(__name__)


class _Vector(Protocol):
    """One model output row (a numpy array in fastembed)."""

    def tolist(self) -> list[float]: ...


class _TextEmbedding(Protocol):
    """The part of `fastembed.TextEmbedding` this module calls."""

    def embed(self, documents: list[str], *, batch_size: int) -> Iterable[_Vector]: ...


class _Encoding(Protocol):
    @property
    def ids(self) -> list[int]: ...


class _Tokenizer(Protocol):
    """The part of `tokenizers.Tokenizer` this module calls."""

    def encode(self, sequence: str) -> _Encoding: ...


def _alias(spec: str) -> str:
    """`local` or `local:<alias>` -> the alias; ValueError on an unknown one."""
    if spec == "local":
        alias = DEFAULT_LOCAL_EMBEDDING_MODEL
    elif spec.startswith("local:"):
        alias = spec.split(":", 1)[1].strip() or DEFAULT_LOCAL_EMBEDDING_MODEL
    else:
        raise ValueError(f"not a local model spec: {spec!r}")
    if alias not in LOCAL_EMBEDDING_MODELS:
        raise ValueError(
            f"unknown local embedding model alias {alias!r}; supported: "
            f"{sorted(LOCAL_EMBEDDING_MODELS)}"
        )
    return alias


def pinned(spec: str) -> local_models.PinnedModel:
    """The pin of the model `spec` names (`local` or `local:<alias>`); ValueError on an
    unknown alias."""
    return local_models.PINNED[_alias(spec)]


def onnx_threads() -> int:
    """This process's share of the CPUs: every web worker runs its own session."""
    from server.core.web_workers import cpu_limit
    from server.settings import settings

    return max(1, cpu_limit() // max(1, int(settings.web_workers)))


def within_budget(tokens: Mapping[int, int], budget: int, size: int) -> list[list[int]]:
    """The keys of `tokens` (a text's position -> its token count) in batches, shortest
    texts first, each of at most `size` texts whose count times its longest text's count
    is within `budget`: a batch pads every text to its longest. A text past the budget
    alone is a batch of its own."""
    batches: list[list[int]] = []
    batch: list[int] = []
    for i in sorted(tokens, key=lambda i: (tokens[i], i)):
        if batch and (len(batch) == size or (len(batch) + 1) * tokens[i] > budget):
            batches.append(batch)
            batch = []
        batch.append(i)
    if batch:
        batches.append(batch)
    return batches


# Where an inference of a model with a token budget or serial batches runs: "batches" for
# a document's, and for a budgeted model's query past the pin's `query_lane_tokens`;
# "queries" for its query within them. A serial-batches model's queries use neither lane.
Lane = Literal["batches", "queries"]

# A single-thread executor per alias and lane: that lane's inferences run there, one at a
# time in this process, whichever embedder, request, event loop or rebuild sends them, and
# a call waiting its turn holds no thread of the event loop's default executor.
_INFERENCE_EXECUTORS: dict[tuple[str, Lane], ThreadPoolExecutor] = {}
_EXECUTORS_LOCK = threading.Lock()


def _inference_executor(alias: str, lane: Lane = "batches") -> ThreadPoolExecutor:
    with _EXECUTORS_LOCK:
        if (alias, lane) not in _INFERENCE_EXECUTORS:
            _INFERENCE_EXECUTORS[alias, lane] = ThreadPoolExecutor(
                1, thread_name_prefix=f"loom-embed-inference-{lane}-{alias}"
            )
        return _INFERENCE_EXECUTORS[alias, lane]


# Each embedder's session loads on a thread of its own here, not on an event loop's
# default executor: a load is not bound to the loop of the caller that started it, and
# runs on when that caller is cancelled.
_LOADS = ThreadPoolExecutor(thread_name_prefix="loom-embed-load")


class _QueryTokens:
    """The count a query is cut by: its whitespace-normalised text after the model's query
    prefix, as the model sees it, within `limit`, as a `TokenCounter`. Made per cut: kept
    on the embedder, the two would hold each other, and an embedder's streams would outlive
    it."""

    def __init__(self, embedder: LocalEmbedder, limit: int) -> None:
        self._embedder = embedder
        self.model_name = embedder.model_name
        self.max_input_tokens = limit

    def count_tokens(self, text: str) -> int:
        return self._embedder.count_tokens(self._embedder.query_prefix + query_text(text))


# The query lane's clock (`_on_query_lane`), a seam the tests replace: the event loop's
# timers keep reading `time.monotonic`.
_monotonic = time.monotonic


class _LaneFlight:
    """A query-lane inference its callers share (`_on_query_lane`): its future, how many of
    them await it, when one that joined it in flight last left (`_monotonic`) and whether
    one left without its vector, under the embedder's `_lane_guard`."""

    def __init__(self, future: Future[list[float]]) -> None:
        self.future = future
        self.waiters = 0
        self.left = 0.0
        self.missed = False


def _failed(future: Future[list[float]]) -> bool:
    """Whether a query-lane inference ended with no vector: cancelled or raised."""
    return future.done() and (future.cancelled() or future.exception() is not None)


class _Unwanted(Exception):
    """A query-lane inference that does not run (`_on_query_lane`). No caller awaits this;
    the future each caller left reads it as it lands (`consume_exception`)."""


# What the query lane shares an inference under (`_lane_key`): (org, text) or, under private
# work, ("request", the request's key, text). Their lengths differ, so they never collide.
type _LaneKey = tuple[str, str] | tuple[Literal["request"], object, str]


# The shortest wait between two sweeps of a query lane's kept vectors (`_sweep_kept`).
# not a setting: a floor under a search bound set near zero, which would otherwise wake
# the event loop at every turn while an inference whose caller left still runs
_SWEEP_FLOOR_S = 0.1


def _drop_kept(flights: dict[_LaneKey, _LaneFlight], rejoin: float) -> None:
    """Drops the query-lane vectors kept for callers that left once the last of them has
    been gone longer than `rejoin` (`LocalEmbedder._on_query_lane`), under the embedder's
    `_lane_guard`."""
    now = _monotonic()
    for key, flight in list(flights.items()):
        if flight.future.done() and not flight.waiters and now - flight.left > rejoin:
            del flights[key]


def _sweep_later(
    flights: dict[_LaneKey, _LaneFlight],
    guard: threading.Lock,
    key: _LaneKey,
    flight: _LaneFlight,
) -> None:
    """Has the running event loop sweep the query lane's kept vectors a search bound from
    now (`_sweep_kept`), for `flight`, which a caller first left without its vector. Called
    on the loop's thread. The timer runs in an empty context, so it keeps no request's
    state (its `RequestWork` bag, its identity) reachable once the request has answered."""
    from server.settings import settings

    asyncio.get_running_loop().call_later(
        max(float(settings.memory_search_embed_bound_s), _SWEEP_FLOOR_S),
        _sweep_kept,
        flights,
        guard,
        key,
        flight,
        context=contextvars.Context(),
    )


def _sweep_kept(
    flights: dict[_LaneKey, _LaneFlight],
    guard: threading.Lock,
    key: _LaneKey,
    flight: _LaneFlight,
) -> None:
    """Drops what `_drop_kept` drops at the search bound set now, and sweeps again a bound
    later while `flight` is still the key's (in flight, or kept for callers that can still
    take it). A vector kept for a caller that left without it leaves memory within a bound
    of one search bound after the inference's last caller left, or of the inference's end
    where that is later, with no later call on the lane. Holds the map and its guard, not
    the embedder, as `_on_query_lane`'s callbacks do."""
    from server.settings import settings

    with guard:
        _drop_kept(flights, float(settings.memory_search_embed_bound_s))
        if flights.get(key) is not flight:
            return
    _sweep_later(flights, guard, key, flight)


def _leave_lane(
    flights: dict[_LaneKey, _LaneFlight],
    guard: threading.Lock,
    key: _LaneKey,
    flight: _LaneFlight,
    *,
    kept: bool,
    received: bool,
) -> None:
    """Counts one caller of `flight` out (`LocalEmbedder._on_query_lane`), on the loop's
    thread. A caller that left without the vector keeps it, even once the flight's done
    callback has removed it; a newer flight under the key stays. The first such caller
    starts the flight's sweeps (`_sweep_kept`), which run while it is the key's: once it
    is not, no caller puts it back."""
    with guard:
        flight.waiters -= 1
        if not kept:  # a kept vector stays only as long as its own callers count
            flight.left = _monotonic()
        first_miss = not received and not flight.missed
        if not received:
            flight.missed = True
            if flight.future.done() and not _failed(flight.future):
                flights.setdefault(key, flight)
    if first_miss:
        _sweep_later(flights, guard, key, flight)


def _lane_key(text: str) -> _LaneKey | None:
    """The key the callers that share a query-lane inference of `text` hold
    (`_on_query_lane`): the org the query cache keys by (`genai.cache_org`), or, under
    private work, whose vectors that cache keeps none of, the request's own key
    (`request_work.share_key`). None outside a request (a worker, a rebuild, the CLI)."""
    if org := cache_org():
        return (org, text)
    # An admitted org the cache does not key by: private work.
    if admitted_org() and (own := request_work.share_key()) is not None:
        return ("request", own, text)
    return None


class LocalEmbedder:
    """Synchronous ONNX inference off the event loop, within the process's CPU share
    (`onnx_threads`): one inference call per embed (fastembed batches within it), or one
    per part within a model's token budget, or per document batch of a model with serial
    batches, each part or batch in its turn. A process that embeds in bulk runs on its
    share of the CPUs (`share_cpus`): one text per inference on one-thread streams, or,
    for a model with a token budget, its parts one at a time on one session with the share
    as its threads."""

    # The module that reports this client's usage (usage meter); "": it runs in this
    # process, and no provider bills it.
    usage_reporter: ClassVar[str] = ""

    def __init__(self, spec: str) -> None:
        try:
            from fastembed import TextEmbedding  # noqa: F401
        except ImportError as e:
            from server.core.errors import caller_text
            from server.embedding.embedder import LOCAL_EXTRA_FIX

            # Its text names what failed to import; the log keeps it, a caller gets its kind.
            log.warning("fastembed does not import: %s", e)
            raise ImportError(
                f"The local embedder ({spec}) runs on the fastembed package, which does not "
                f"import here ({caller_text(e)}). {LOCAL_EXTRA_FIX}"
            ) from e

        self.alias = _alias(spec)
        self.model_name = spec
        self.fastembed_name, self.dim = LOCAL_EMBEDDING_MODELS[self.alias]
        pin = local_models.PINNED[self.alias]
        # Pinned, so knowing the limit reads no file; only a count loads the tokenizer.
        self.max_input_tokens = pin.max_input_tokens
        self.query_prefix = pin.query_prefix
        # The model's token budget per inference, and the executor its inferences run on:
        # those of a budgeted model, and the document batches of one with serial batches.
        self.max_batch_tokens = pin.max_batch_tokens
        one_at_a_time = pin.max_batch_tokens is not None or pin.serial_batches
        self._inferences = _inference_executor(self.alias) if one_at_a_time else None
        # The query lane (`PinnedModel.query_lane_tokens`; None: none) and its thread.
        self.query_lane_tokens = pin.query_lane_tokens
        self._queries = (
            _inference_executor(self.alias, "queries")
            if self.query_lane_tokens is not None
            else None
        )
        # The query lane's shared inferences, in flight or kept (`_on_query_lane`), by
        # `_lane_key`, under `_lane_guard`.
        self._lane_flights: dict[_LaneKey, _LaneFlight] = {}
        self._lane_guard = threading.Lock()
        self._tok: _Tokenizer | None = None
        self._tok_lock = threading.Lock()
        # The query cache's model names the weights, not the spec: `local` and
        # `local:<default alias>` share entries, and none outlives a change of the default.
        # A pin's query prefix never changes, so the key need not name it.
        self._cache_model = f"local:{self.alias}@{pin.revision}"
        self._embedder: _TextEmbedding | None = None  # lazy; loaded on first embed
        # The load in flight (`_ensure_loaded`), under `_load_guard`.
        self._loading: Future[None] | None = None
        self._load_guard = threading.Lock()
        # The one-thread streams `share_cpus` sets for a model with no token budget.
        self._streams: ThreadPoolExecutor | None = None
        # The session's threads `share_cpus` sets: one beside the streams, the share for a
        # model with a token budget. None lets the loader size the session.
        self._threads: int | None = None

    @staticmethod
    def _unit_vectors(
        embedder: _TextEmbedding, texts: list[str], batch_size: int
    ) -> list[list[float]]:
        """A unit-norm vector per text, from one inference: reading the vectors runs it."""
        out = []
        for v in embedder.embed(texts, batch_size=batch_size):
            vec = v.tolist()
            # fastembed models are mostly unit-norm already; make it certain.
            n = math.sqrt(sum(x * x for x in vec)) or 1.0
            out.append([x / n for x in vec])
        return out

    def serves(self, spec: str) -> bool:
        """Whether `spec` (`local` or `local:<alias>`) names this embedder's model;
        ValueError on an unknown alias."""
        return _alias(spec) == self.alias

    def share_cpus(self, processes: int) -> None:
        """Embed on this process's share of the CPUs when `processes` like it run
        together (at least one CPU), logged as it is set. For a process that embeds in
        bulk, such as `loom code backfill`.

        A model with no token budget embeds as one-thread streams, one per CPU of the
        share, each text its own inference: the texts of every call in flight share the
        streams, so a large file is not one serial call. A batch pads each text to its
        longest, which on one thread embeds half as many texts a second as one at a
        time, and holds the whole batch's activations where a stream holds one text's.

        A model with a token budget (qwen3-0.6b) gets one session with the share as its
        threads, still one inference at a time: each stream would hold a text's
        activations, and its texts are long."""
        from server.core.web_workers import cpu_limit

        share = max(1, cpu_limit() // max(1, processes))
        self._embedder = None  # reload with the bulk process's thread count
        if self.max_batch_tokens is not None:
            self._threads = share
            log.info(
                "local embedder %s keeps one inference at a time (threads=%d, processes=%d): "
                "its activations hold up to %d tokens, and a stream would hold that many",
                self.model_name,
                share,
                processes,
                self.max_batch_tokens,
            )
            return
        self._threads = 1
        self._streams = ThreadPoolExecutor(share, thread_name_prefix="loom-embed")
        log.info(
            "local embedder %s embeds on one-thread streams (streams=%d, processes=%d)",
            self.model_name,
            share,
            processes,
        )

    def _tokenizer(self) -> _Tokenizer:
        """The model's tokenizer, loaded once with no truncation and no padding, so a
        count is the whole text's: its files may state a truncation at the limit, which
        would cap every count there."""
        if self._tok is not None:
            return self._tok
        with self._tok_lock:
            if self._tok is None:
                from tokenizers import Tokenizer

                tok = Tokenizer.from_file(
                    str(local_models.tokenizer_dir(self.alias) / "tokenizer.json")
                )
                tok.no_truncation()
                tok.no_padding()
                self._tok = tok
            return self._tok

    def count_tokens(self, text: str) -> int:
        """The tokens the model sees for `text`, its special tokens included: a document's
        count, since a document is sent as it is."""
        return len(self._tokenizer().encode(text).ids)

    async def _ensure_loaded(self) -> _TextEmbedding:
        """The session, loaded once however many callers wait for it. Each awaits the one
        load (`_load`) through `asyncio.shield`, so a caller cancelled while it waits, as a
        search's bound cancels one, leaves the load running for the next instead of having
        it start a second copy of the model. A failed load raises in every caller waiting
        on it, and the next call loads again."""
        if self._embedder is None:
            with self._load_guard:
                if self._embedder is None and self._loading is None:
                    self._loading = _LOADS.submit(self._load)
                loading = self._loading
            if loading is not None:
                waiting = asyncio.wrap_future(loading)
                waiting.add_done_callback(consume_exception)  # read once its waiter is cancelled
                await asyncio.shield(waiting)
        embedder = self._embedder
        assert embedder is not None  # _load set it, or the wait raised
        return embedder

    def _load(self) -> None:
        """Loads the session into `_embedder`, on a thread of `_LOADS`; the load is no
        longer in flight once it returns or raises."""
        try:
            from fastembed import TextEmbedding

            local_models.register(self.alias)
            path = local_models.model_dir(self.alias)
            self._tokenizer()
            threads = self._threads
            if threads is None:
                threads = onnx_threads()
                # Larger pools can slow bge-small queries and document batches on arm64 macOS.
                if (
                    self.alias == "bge-small"
                    and platform.system() == "Darwin"
                    and platform.machine() == "arm64"
                ):
                    threads = min(threads, 4)
            log.info(
                "loading local embedder %s from %s (dim=%d, threads=%d)",
                self.model_name,
                path,
                self.dim,
                threads,
            )
            # fastembed makes a cache directory even for a model it only reads, under the
            # temporary directory (`fastembed_cache`) unless one is named: the model's own is.
            self._embedder = TextEmbedding(
                model_name=self.fastembed_name,
                specific_model_path=str(path),
                cache_dir=str(path),
                threads=threads,
            )
        finally:
            with self._load_guard:
                self._loading = None

    async def embed(self, text: str) -> list[float]:
        """Unit-norm vector of the whitespace-normalised query after the model's query
        prefix; empty -> zeros.

        Through the query cache, as a hosted embedder's: the sections of one
        context.pack (memories, procedures) and the legs of one search that embed the
        same text at the same moment share a single inference on the session's threads.
        The query must fit the model's limit with its prefix. A search already cut its
        query to the query lane (`fit_search`), so the key names the text embedded. The
        prefix goes on after the cache normalises the text, so a newline in it stays."""
        text = await self._fit(text, self.max_input_tokens)
        vec, _ = await cached_embed(
            self._cache_model, text, self._query_vector, dim=self.dim, remote=False
        )
        return vec

    async def fit_search(self, text: str) -> str:
        """A search's query cut to the query lane (`PinnedModel.query_lane_tokens`), its
        prefix counted; unchanged for a model with no lane."""
        if self.query_lane_tokens is None:
            return text
        return await self._fit(text, self.query_lane_tokens)

    async def _fit(self, text: str, limit: int) -> str:
        """`text` cut to `limit` tokens as a query, its prefix counted (path "query"). It
        counts on the event loop once the tokenizer is loaded, so a query the cache holds
        answers without a pass of the loop (`bounded_embed` starts it eagerly)."""
        if self._tok is None:
            await asyncio.to_thread(self._tokenizer)
        return fit_query(_QueryTokens(self, limit), text)

    async def _query_vector(self, text: str) -> list[float]:
        """The vector of a query `_fit` cut on the event loop. A model with a query lane
        counts it there for the lane too, so a search reaches the lane without waiting for
        a free thread of the default executor, where another model's query runs
        (`asyncio.to_thread`) unless the process embeds on streams (`share_cpus`)."""
        return (await self._embed([text], query=True, count_on_loop=True))[0]

    async def _embed_query_raw(self, text: str) -> list[float]:
        """A query's vector as `embed` makes it, never through the query cache, cut and
        counted off the event loop: a rebuild re-embeds a stored query vector with it, and
        a connection check embeds with it."""
        cut = await asyncio.to_thread(fit_query, _QueryTokens(self, self.max_input_tokens), text)
        return (await self._embed([query_text(cut)], query=True))[0]

    async def _embed_search_raw(self, text: str) -> list[float]:
        """A query's vector, cut as a search cuts its query (`fit_search`, then `embed`),
        never through the query cache, its cut counted off the event loop: a rebuild
        embeds the query text a search stored (`query_nodes`) with it."""
        if (limit := self.query_lane_tokens) is not None:
            text = await asyncio.to_thread(fit_query, _QueryTokens(self, limit), text)
        return await self._embed_query_raw(text)

    async def _embed_document_raw(self, text: str) -> list[float]:
        """One document's vector (`embed_many`, which no cache serves): a rebuild embeds
        with it."""
        return (await self.embed_many([text]))[0]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        """One vector per raw text, in input order, off the event loop: from one
        inference call (fastembed batches internally), from one per batch of a model with
        serial batches or per part of a model with a token budget, each in its turn, or across
        the streams. A text past the model's limit refuses the call before any inference; a
        model with a token budget splits by the counts that check took."""
        live = [i for i, t in enumerate(texts) if t and t.strip()]
        counted = await asyncio.to_thread(self._sized, texts, live) if live else {}
        return await self._embed(texts, counted=counted)

    def _sized(self, texts: list[str], live: list[int]) -> dict[int, int]:
        """The token count of each text at a `live` index, refusing the first past the
        model's limit (EmbedderInputTooLarge)."""
        counted = {i: self.count_tokens(texts[i]) for i in live}
        by_text = {texts[i]: n for i, n in counted.items()}
        for i in live:
            check_size(texts[i], self.max_input_tokens, self.model_name, count=by_text.__getitem__)
        return counted

    async def _embed(
        self,
        texts: list[str],
        *,
        query: bool = False,
        count_on_loop: bool = False,
        counted: dict[int, int] | None = None,
    ) -> list[list[float]]:
        """A vector per text, each a query's (`query`: after the model's query prefix, and
        on the query lane when it fits one, `_on_query_lane`) or a document's; a blank text
        is zeros, sent nowhere. A model with a token budget counts the texts off the event
        loop, or on it with `count_on_loop`, for texts already counted there with the
        tokenizer loaded; documents' size check passes its counts as `counted`."""
        from server.llm import customer
        from server.settings import settings

        # In-process, nothing is sent; checked as a provider is, so a switched-off
        # org gets no vector here either, and a path naming no customer shows.
        await customer.require()
        out = [[0.0] * self.dim for _ in texts]
        live = [i for i, t in enumerate(texts) if t and t.strip()]
        if not live:
            return out
        embedder = await self._ensure_loaded()
        prefix = self.query_prefix if query else ""
        sent = {i: prefix + texts[i] for i in live}

        def _run(part: list[int], batch_size: int) -> None:
            vectors = self._unit_vectors(embedder, [sent[i] for i in part], batch_size)
            for i, vec in zip(part, vectors, strict=True):
                out[i] = vec

        loop = asyncio.get_running_loop()
        streams, inferences, budget = self._streams, self._inferences, self.max_batch_tokens
        size = settings.local_embedding_batch_size
        if inferences is not None and budget is not None:
            # Counted for the budget's split and for the lane: a query that is not a
            # search's (`fit_search`) can be past the lane.
            def _counts() -> dict[int, int]:
                return {i: self.count_tokens(sent[i]) for i in live}

            if counted is not None:
                counts = counted
            elif count_on_loop:
                counts = _counts()
            else:
                counts = await asyncio.to_thread(_counts)
            if (
                query
                and self._queries is not None
                and self.query_lane_tokens is not None
                and max(counts.values()) <= self.query_lane_tokens
            ):
                for i in live:  # beside a document's inference, not behind it
                    out[i] = await self._on_query_lane(self._queries, embedder, sent[i])
                return out
            for batch in within_budget(counts, budget, size):
                # Reading the vectors runs the inference: both on the lane's own thread.
                await loop.run_in_executor(inferences, _run, batch, len(batch))
        elif streams is not None:
            await asyncio.gather(*(loop.run_in_executor(streams, _run, [i], 1) for i in live))
        elif inferences is not None and not query:
            # A large model's document batches one at a time in the process, each its own
            # turn, so another call's batch can run between two of a long call's. A query
            # runs below, beside them: it holds one text's activations, and a search's would
            # otherwise wait out a batch of long texts.
            for start in range(0, len(live), size):
                await loop.run_in_executor(inferences, _run, live[start : start + size], size)
        else:
            await asyncio.to_thread(_run, live, size)
        return out

    async def _on_query_lane(
        self, lane: ThreadPoolExecutor, embedder: _TextEmbedding, text: str
    ) -> list[float]:
        """The vector of one query, as sent (its prefix on), from an inference on the query
        `lane`, shared by the callers that send the same text while it waits its turn or
        runs: those of the org the query cache keys by (`genai.cache_org`), so a search's
        time never tells one org of another's query, or, under private work, those of the
        one request (`RequestWork.share_key`). A call outside a request (a worker, a
        rebuild, the CLI) shares none, and its cancel drops its inference while it waits
        its turn (`_lane_key`). Each caller awaits it through `asyncio.shield`, so a
        search's bound that cancels a try leaves it in place for the try's retry.

        A caller that left counts for one search bound (`memory_search_embed_bound_s`), and
        an inference whose callers have all been gone that long at its turn does not run.
        When one of its callers left without the vector (before its end, or before the loop
        delivered it), the vector stays for callers with its key until one bound after the
        inference's last caller left (`_drop_kept`); one that takes it once kept does not
        extend that. It leaves memory within a bound of that, or of the inference's end where
        that is later, with no later call on the lane (`_sweep_kept`). A failure raises in
        every caller waiting on it and is not kept.
        docs/architecture/llm-architecture.md says why the lane shares."""
        from server.settings import settings

        def infer() -> list[float]:
            (vector,) = self._unit_vectors(embedder, [text], 1)
            return vector

        if (key := _lane_key(text)) is None:
            return await asyncio.get_running_loop().run_in_executor(lane, infer)
        rejoin = float(settings.memory_search_embed_bound_s)
        # The closures hold the map and its guard, not the embedder: a future never drops
        # its done callbacks, so a kept vector's `landed` would otherwise keep a replaced
        # embedder, and its session, alive until a collection of cycles.
        flights, guard = self._lane_flights, self._lane_guard

        def turn(own: list[_LaneFlight]) -> list[float]:
            with guard:  # taken once the submit below has put this flight in `own`
                (mine,) = own
                if not mine.waiters and _monotonic() - mine.left > rejoin:
                    # Unfinished, so still the key's: only a finished flight is replaced
                    # or dropped.
                    del flights[key]
                    raise _Unwanted
            return infer()

        def landed(done: Future[list[float]]) -> None:
            # A vector a caller left without stays for that caller's retry.
            with guard:
                current = flights.get(key)
                if current is None or current.future is not done:
                    return
                if not current.missed or _failed(done):
                    del flights[key]

        with guard:
            _drop_kept(flights, rejoin)
            flight = flights.get(key)
            if flight is not None and _failed(flight.future):
                flight = None  # done before its `landed` removes it: a failure is not joined
            started = flight is None
            if flight is None:
                own: list[_LaneFlight] = []
                flight = flights[key] = _LaneFlight(lane.submit(turn, own))
                own.append(flight)
            kept = flight.future.done()
            flight.waiters += 1
        if started:  # outside the guard: a finished flight runs `landed` here and now
            flight.future.add_done_callback(landed)
        waiting = asyncio.wrap_future(flight.future)
        waiting.add_done_callback(consume_exception)  # read once its caller is cancelled
        received = False
        try:
            vector = await asyncio.shield(waiting)
            received = True
            return vector
        finally:
            _leave_lane(flights, guard, key, flight, kept=kept, received=received)
