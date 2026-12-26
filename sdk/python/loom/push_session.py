"""`PushSession` — one turn of a push source, run from the owner's own service.

A push source is a document source assigned with reader `push` to the service account
the owner's service runs as (`knowledge.source.worker_assign` with `PUSH_PROFILE_DIGEST`,
selection `listed` and the one item `*`). The service sends its documents on the worker
turn protocol, and a session runs one turn of it: `knowledge.source.sync_now` asks for
the turn, a claim opens it, `stored` skips each document already stored at its revision,
`put_batch` sends the rest, and commits record the progress::

    async with PushSession(agent, namespace="handbook", source="pages", full=True) as push:
        for page in pages:
            await push.put(
                {"id": page.id, "title": page.title, "text": page.text, "revision": page.etag}
            )
        result = await push.finish()

A full session replaces the source's set: `finish()` retires every copy the session did
not name, unless the deployment's share guard holds the loss (`result.status == "held"`;
`knowledge.source.sync_now` with `accept_absent` lets the next full session retire it).
An incremental session (`full=False`, the default) adds and changes documents and
retires nothing. On a source assigned `mirrored`, a copy whose access list is older than
half the source's `permission_lag_bound_s` is sent again with the document's list.

A turn lasts `turn_ends_in_s` seconds, the server's
`knowledge_source_sync_max_pass_seconds`, and a full session must fit one turn: load a
large set with incremental sessions, then run one full session that names the unchanged
documents with `keep()` instead of sending them. The session never waits inside a turn:
a dependency the server reports down raises `PushError` with its `retry_after_s`, and
the owner runs the session again after it. Mirrors the TypeScript SDK's `PushSession`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import gzip
import hashlib
import time
from collections import Counter, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Required, TypedDict, cast, get_args

from loom.errors import (
    _NEVER_RETRIED,
    ErrorCategory,
    LoomError,
    NotAppliedError,
    _set_sdk_class,
)

if TYPE_CHECKING:
    from loom.agent import Agent

#: The profile digest a push source is assigned with: SHA-256 of `loom push contract 1`.
PUSH_PROFILE_DIGEST = "496002fa3640d826b415861a8df681f4efbd74b85c29cbcf9c63dcceae4e8ed6"
#: The reader a push source is assigned with.
PUSH_READER = "push"
#: The word a claim answer's `server_features` lists when the server serves the contract.
PUSH_CONTRACT = "push_contract"
#: Entries, and characters of payload, one `put_batch` carries at most.
BATCH_ENTRIES = 500
BATCH_PAYLOAD_CHARS = 8_000_000
#: Ids one `stored` call asks about at most.
STORED_PAGE = 500
#: `absent` observations one commit carries: the server's default retirements per pass.
OBSERVATIONS_PER_COMMIT = 40
#: Seconds of the turn a call needs left; with less, the session raises `PushTurnExpired`.
DEADLINE_MARGIN_S = 30
#: Claims a session sends while the source is not due, the first one included.
CLAIM_TRIES = 4
#: Seconds a session waits in all, by default, for a turn the source is not due for.
MAX_WAIT_S = 60
#: Bytes of text above which an entry's payload is sent as base64 of gzip.
GZIP_ABOVE_BYTES = 64 * 1024
# The longest document id, in bytes, and the longest title the wire takes, in characters.
_ID_BYTES = 2048
_TITLE_CHARS = 4096
_TAGS, _TAG_CHARS = 32, 64
# Codes of a put_batch entry that refused that entry alone: the entries after it are sent
# again whole.
_ONE_ENTRY = frozenset(
    {"SECRET_REFUSED", "VALIDATION_FAILED", "SOURCE_ADDRESS_TAKEN", "CHECKS_REQUIRED"}
)
# Entry statuses the commit's counts name; any other refusal counts `failed`.
_COUNTED = frozenset({"too_large", "over_cap", "over_budget", "access_missing"})
# The wait between claims, replaced in tests.
_sleep = asyncio.sleep


class AccessListDict(TypedDict, total=False):
    """Who may read a document, as the owner's system lists it when `checked_at` says."""

    emails: list[str]
    groups: list[str]
    domains: list[str]
    anyone: bool
    checked_at: Required[str]


class PushDocument(TypedDict, total=False):
    """One document of the owner's set. `revision` changes whenever the text, the access
    list or any other field changes: a document stored at its revision is not sent again.
    `access` is required on a source assigned `mirrored`; `labels` or `derived_from_run`
    on a source assigned `derived`."""

    id: Required[str]
    title: Required[str]
    text: Required[str]
    revision: Required[str]
    link: NotRequired[str]
    mime_type: NotRequired[Literal["text/plain", "text/markdown"]]
    modified_at: NotRequired[str]
    created_at: NotRequired[str]
    author: NotRequired[str]
    tags: NotRequired[list[str]]
    access: NotRequired[AccessListDict]
    labels: NotRequired[list[str]]
    derived_from_run: NotRequired[str]


@dataclass
class PushResult:
    """What a session did. `status`: `ok`; `held` when the share guard held the
    retirement of the copies a full session did not name (`absent_held` of them); `partial`
    for a session finished with `complete=False`. `refused` counts the refused entries by
    status or reason, such as `access_missing`, `too_large`, `derivation_required` or
    `validation_failed`, which also counts a document `put()` refused itself."""

    status: Literal["ok", "held", "partial"]
    written: int = 0
    unchanged: int = 0
    retired: int = 0
    absent_held: int = 0
    refused: dict[str, int] = field(default_factory=dict)


# The SDK's own class, `(category, retryable)`, of a push error with no wait, by its code.
# A wait above 0 is a dependency to wait out, and a code not listed has the category of a
# code the SDK never resends, else `internal`, and is not retryable (`_push_class`). The
# class the server gave a failed entry wins over all of it, but for a lost claim
# (`PushSession._failed`).
_OWN_CLASS: Mapping[str, tuple[ErrorCategory, bool]] = {
    "EMPTY_LISTING": ("input", False),  # the caller named no document
    "PUSH_TURN_EXPIRED": ("input", False),  # the session has to be split
    "PUSH_NOT_DUE": ("configuration", False),  # the source waits for a person
    # Their messages say to run the session again, which finds the answered documents
    # stored.
    "CLAIM_LOST": ("dependency", True),
    "PUSH_FAILED": ("dependency", True),
}


def _push_class(code: str, retry_after_s: float) -> tuple[ErrorCategory, bool]:
    """The SDK's own class of a push error: by the wait, then the code (`_OWN_CLASS`)."""
    if retry_after_s > 0:
        return "dependency", True
    return _OWN_CLASS.get(code) or (_NEVER_RETRIED.get(code, "internal"), False)


class PushError(LoomError):
    """A push turn that cannot go on. `code` names why (the server's code, such as
    `CLAIM_LOST` or `PROVIDER_UNAVAILABLE`); `retry_after_s` is the wait before running the
    session again, 0 for none; `documents` counts the documents the server answered before
    it, which a session run again finds stored. Its class, `category` and `retryable`, is
    the one the server gave the entry that failed. `CLAIM_LOST` keeps the SDK's class
    however it arrives, and a server that sends no class leaves it to the SDK: an error
    with a wait above 0 is a `dependency` one and retryable. With no wait, `EMPTY_LISTING`
    and `PUSH_TURN_EXPIRED` are `input`, `PUSH_NOT_DUE` is `configuration`, `CLAIM_LOST`
    and `PUSH_FAILED` are `dependency` and retryable, and any other code is not retryable
    and has the category of a code the SDK never resends, such as `configuration` for
    `MODEL_ENDPOINT_INSECURE`, else `internal`."""

    code = "PUSH_FAILED"

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        retry_after_s: float = 0.0,
        documents: int = 0,
        request_id: str = "",
    ) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.retry_after_s = retry_after_s
        self.documents = documents
        self.request_id = request_id
        _set_sdk_class(self, *_push_class(self.code, retry_after_s))


class PushNotDue(PushError):
    """The source took no turn: another turn of it runs, it waits for a person, or it is
    not a push source assigned to the caller."""

    code = "PUSH_NOT_DUE"


class PushTurnExpired(PushError):
    """Less than `DEADLINE_MARGIN_S` of the turn is left."""

    code = "PUSH_TURN_EXPIRED"


class PushSession:
    """One turn of one push source. `full=True` replaces the source's set: `finish()`
    retires every copy the session did not name, under the deployment's share guard, and
    refuses a session that named none. `org` defaults to the Agent's. `max_wait_s` bounds
    the waits, in all, for a turn the source is not due for: a claim answer that asks for
    more raises `PushNotDue` at once, as one whose source waits for a person does."""

    def __init__(
        self,
        agent: Agent,
        *,
        namespace: str,
        source: str,
        full: bool = False,
        org: str | None = None,
        max_wait_s: float = MAX_WAIT_S,
    ) -> None:
        self.agent = agent
        self.namespace = namespace
        self.source = source
        self.full = full
        self.org = org or agent.org
        self.max_wait_s = max_wait_s
        # The source the claim names: another one only from an older server.
        self._turn = (namespace, source)
        # Whether the claimed turn is full: one a waiting full request made full is, for an
        # incremental session too.
        self._turn_full = False
        # Seconds after which a stored copy's access list is sent again: half the bound
        # the server trusts a list for, on a mirrored source; 0 elsewhere.
        self._refresh_after_s = 0
        self._claim = ""
        self._key_prefix = ""
        self._turn_ends_in_s = 0
        self._ends_at = 0.0
        self._seq = 0
        self._batches = 0
        self._buffer: list[dict[str, Any]] = []
        self._buffer_chars = 0
        self._named: set[str] = set()
        # Ids keep() named whose stored access list is due: each may still be put once.
        self._stale_kept: set[str] = set()
        self._counts: Counter[str] = Counter()
        self._refused: Counter[str] = Counter()
        self._written = self._unchanged = self._retired = self._absent_held = 0
        self._result: PushResult | None = None

    # ---- the turn -------------------------------------------------------------

    async def __aenter__(self) -> PushSession:
        await self.agent.call(
            "knowledge.source.sync_now",
            {"org": self.org, "namespace": self.namespace, "name": self.source, "full": self.full},
        )
        waited = 0.0
        for attempt in range(CLAIM_TRIES):
            answer = await self.agent.call(
                "knowledge.source.worker.claim",
                {
                    "org": self.org,
                    "readers": [PUSH_READER],
                    "profile_digests": [PUSH_PROFILE_DIGEST],
                    "namespace": self.namespace,
                    "name": self.source,
                },
            )
            claimed = answer.get("status") == "claimed"
            if claimed:
                self._open(answer)
            if PUSH_CONTRACT not in (answer.get("server_features") or ()):
                # An older server: it may have handed out another source's turn.
                if claimed:
                    await self._close("partial")
                raise NotAppliedError(
                    "the server does not serve the push contract; run the session once every "
                    "Loom server is upgraded",
                    fields=(PUSH_CONTRACT,),
                )
            if claimed:
                break
            # The claim names the source, so the attention it answers is that source's, and
            # each status in it waits for a person.
            if attention := answer.get("attention"):
                waiting = attention[0]
                raise PushNotDue(
                    f"source {self.source!r} waits for a person: {waiting.get('status')}"
                    + (f" ({waiting['reason']})" if waiting.get("reason") else "")
                    + "; knowledge.source.inspect names what to do"
                )
            wait = float(answer.get("retry_after_s") or 0)
            if attempt == CLAIM_TRIES - 1 or waited + wait > self.max_wait_s:
                raise PushNotDue(
                    f"source {self.source!r} took no turn: another turn of it runs, or it is "
                    f"not a push source assigned to this caller; run the session again after "
                    f"{wait:g} s",
                    retry_after_s=wait,
                )
            waited += wait
            await _sleep(wait)
        if self.full and not self._turn_full:
            # The turn started with a plain request the full one could not replace, as one
            # a running turn held when the session asked: its empty listing answers that
            # request, and the full request waits for the next turn.
            await self._close("complete")
            raise PushError(
                "the claimed turn is not full: a plain request of the source was waiting; "
                "run the session again"
            )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._result is not None or not self._claim:
            return
        if exc is not None:
            await self._end_with_error()
            return
        try:
            await self.finish(complete=False)
        except BaseException:
            await self._end_with_error()
            raise

    def _open(self, answer: dict[str, Any]) -> None:
        self._claim = str(answer["claim"])
        self._key_prefix = hashlib.sha256(self._claim.encode()).hexdigest()[:32]
        self._turn_ends_in_s = int(answer.get("turn_ends_in_s") or 0)
        self._ends_at = time.monotonic() + self._turn_ends_in_s
        turn = answer.get("source") or {}
        self._turn = (str(turn.get("namespace") or ""), str(turn.get("name") or ""))
        self._turn_full = bool(turn.get("full"))
        if turn.get("access") == "mirrored":
            self._refresh_after_s = int(turn.get("permission_lag_bound_s") or 0) // 2

    async def _close(self, listing: Literal["complete", "partial"]) -> None:
        await self._commit(done=True, listing=listing)
        self._result = PushResult(status="partial")

    async def _end_with_error(self) -> None:
        """End the turn failed; one that already ended answers CLAIM_LOST."""
        self._result = PushResult(status="partial")
        with contextlib.suppress(LoomError):
            await self._commit(done=True, error="internal")

    # ---- documents --------------------------------------------------------------

    async def put(self, doc: PushDocument) -> None:
        """Send `doc` with this session; the session sends documents in batches. Raises
        ValueError for a document without an id, title, text or revision, with an unknown
        media type or with tags past their bounds. One with a valid id is named first and
        counted `refused["validation_failed"]`, so a full session keeps its copy, as it
        keeps that of a document the server refuses. A field the server refuses that put()
        does not check, such as an author past its length, counts the same once the server
        answers, and the session goes on."""
        self._require_open()
        document_id = _document_id(doc)
        if document_id in self._stale_kept:
            self._stale_kept.discard(document_id)  # keep() named it
        elif document_id in self._named:
            raise ValueError(f"document {document_id!r} is put once a session")
        else:
            self._named.add(document_id)
            self._counts["listed"] += 1
        try:
            entry = _entry(doc)
        except ValueError:
            self._refuse("validation_failed")
            raise
        chars = len(entry["payload"])
        if chars > BATCH_PAYLOAD_CHARS:
            # The server would refuse the whole call: the document alone is refused.
            self._refuse("too_large")
            return
        if self._buffer and self._buffer_chars + chars > BATCH_PAYLOAD_CHARS:
            await self._flush()
        self._buffer.append(entry)
        self._buffer_chars += chars
        if len(self._buffer) >= BATCH_ENTRIES:
            await self._flush()

    async def keep(self, ids: Iterable[str]) -> list[str]:
        """Name documents of a full session that are stored and unchanged, without sending
        them: `finish()` retires none of them. On a mirrored source, a copy whose access
        list is older than half the source's `permission_lag_bound_s` needs a fresh one:
        keep() answers those ids, which stay named, and `put()` sends each with its list.
        One left unsent keeps its copy, which search stops serving once the list is past
        the bound."""
        self._require_open()
        if not self.full:
            raise ValueError("keep() names documents of a full session; this one is incremental")
        new = [i for i in dict.fromkeys(ids) if i not in self._named]
        if not new:
            return []
        held = await self._held(new) if self._refresh_after_s else {}
        due = [i for i in new if i in held and self._list_due(held[i])]
        self._named.update(new)
        self._stale_kept.update(due)
        self._counts["listed"] += len(new)
        self._counts["unchanged"] += len(new) - len(due)
        self._unchanged += len(new) - len(due)
        return due

    async def finish(self, *, complete: bool = True) -> PushResult:
        """Send what is buffered and end the turn. A full session finished complete
        retires each copy it did not name, `OBSERVATIONS_PER_COMMIT` a commit, and stops
        once the share guard holds them; one that named no document retires nothing, ends
        its turn partial and raises `PushError` (`EMPTY_LISTING`), as an empty set is more
        likely a failed export than a source to empty. An incremental session retires
        nothing, and ends a turn that a waiting full request made full partial, since it
        named only what it sent. With `complete=False` the turn ends partial and retires
        nothing."""
        self._require_open()
        await self._flush()
        checked = False
        if complete and self.full:
            if not self._named:
                await self._close("partial")
                raise PushError(
                    "a full session that names no document retires nothing; put() or keep() "
                    "the source's documents, or remove the source to retire every copy",
                    code="EMPTY_LISTING",
                )
            absent = sorted(await self._stored_ids() - self._named)
            self._counts["absent"] = len(absent)
            for start in range(0, len(absent), OBSERVATIONS_PER_COMMIT):
                if self._absent_held:
                    break  # nothing more retires until a person accepts the loss
                await self._commit(
                    listing="complete",
                    observations=absent[start : start + OBSERVATIONS_PER_COMMIT],
                    guarded=True,
                )
            checked = True
        whole = complete and (self.full or not self._turn_full)
        await self._commit(
            done=True, listing="complete" if whole else "partial", absence_checked=checked
        )
        status: Literal["ok", "held", "partial"] = "partial"
        if complete:
            status = "held" if self._absent_held else "ok"
        self._result = PushResult(
            status=status,
            written=self._written,
            unchanged=self._unchanged,
            retired=self._retired,
            absent_held=self._absent_held,
            refused=dict(self._refused),
        )
        return self._result

    def _require_open(self) -> None:
        if not self._claim or self._result is not None:
            raise RuntimeError("the push session is not open: use it inside `async with`")

    # ---- the wire ---------------------------------------------------------------

    def _turn_body(self, **fields: Any) -> dict[str, Any]:
        namespace, name = self._turn
        return {
            "org": self.org,
            "namespace": namespace,
            "name": name,
            "claim": self._claim,
            **fields,
        }

    async def _call(
        self, op: str, body: dict[str, Any], *, key: str | None = None, guarded: bool = True
    ) -> dict[str, Any]:
        """`op` on the turn. A guarded call, one that starts new work, raises
        `PushTurnExpired` instead when less than `DEADLINE_MARGIN_S` of the turn is left."""
        if guarded and self._ends_at - time.monotonic() < DEADLINE_MARGIN_S:
            raise PushTurnExpired(
                f"the push turn ends in under {DEADLINE_MARGIN_S} s after "
                f"{self._counts['listed']} documents; a turn lasts {self._turn_ends_in_s} s "
                "(the server's knowledge_source_sync_max_pass_seconds). Load a large set with "
                "incremental sessions (full=False), then run one full session that names the "
                "unchanged documents with keep() instead of sending them",
                documents=self._answered(),
            )
        try:
            return await self.agent.call(op, body, idempotency_key=key)
        except LoomError as e:
            if e.code != "CLAIM_LOST":
                raise
            raise PushError(
                f"the push turn ended before {op} (request {e.request_id}); run the session again",
                code="CLAIM_LOST",
                documents=self._answered(),
                request_id=e.request_id,
            ) from e

    def _answered(self) -> int:
        return self._written + self._unchanged + sum(self._refused.values())

    def _refuse(self, why: str) -> None:
        self._refused[why] += 1
        self._counts[why if why in _COUNTED else "failed"] += 1

    async def _commit(
        self,
        *,
        done: bool = False,
        listing: Literal["complete", "partial"] = "partial",
        error: str = "",
        observations: Sequence[str] = (),
        absence_checked: bool = False,
        guarded: bool = False,
    ) -> dict[str, Any]:
        """A commit records what was sent, so it is not guarded unless it carries
        observations that retire copies."""
        self._seq += 1
        body = self._turn_body(
            seq=self._seq,
            counts=dict(self._counts),
            done=done,
            listing=listing,
            error=error,
            observations=[{"document_id": i, "kind": "absent"} for i in observations],
        )
        if absence_checked:
            body["absence_checked"] = True
        answer = await self._call("knowledge.source.worker.commit", body, guarded=guarded)
        self._retired += int(answer.get("retired") or 0)
        self._absent_held = max(self._absent_held, int(answer.get("absent_held") or 0))
        return answer

    async def _stored(self, **fields: Any) -> list[dict[str, Any]]:
        """Every page `stored` answers for `fields`, paged by `after`."""
        items: list[dict[str, Any]] = []
        after = ""
        while True:
            page = await self._call(
                "knowledge.source.worker.stored", self._turn_body(after=after, **fields)
            )
            items += page.get("items") or []
            following = str(page.get("next") or "")
            if not following:
                return items
            if following == after:  # the same page again would never end
                raise PushError("the stored answer is unreadable", code="UNREADABLE")
            after = following

    async def _stored_ids(self) -> set[str]:
        return {str(item["document_id"]) for item in await self._stored()}

    async def _held(self, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """The stored copies of `ids` by document id, `STORED_PAGE` ids a call."""
        held: dict[str, dict[str, Any]] = {}
        for start in range(0, len(ids), STORED_PAGE):
            for item in await self._stored(document_ids=list(ids[start : start + STORED_PAGE])):
                held[str(item["document_id"])] = item
        return held

    def _list_due(self, copy: Mapping[str, Any]) -> bool:
        """Whether the access list of the stored `copy` is sent again: on a mirrored
        source, once it is older than half the bound the server trusts it for, or has no
        time it was read."""
        if not self._refresh_after_s:
            return False
        at = _epoch(str(copy.get("access_checked_at") or ""))
        return at is None or time.time() - at >= self._refresh_after_s

    async def _unstored(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """`entries` less those whose copy is searchable at the entry's revision, with an
        access list that is not due, which count unchanged."""
        held = await self._held([e["document_id"] for e in entries])
        fresh = []
        for entry in entries:
            copy = held.get(entry["document_id"])
            if (
                copy is not None
                and copy.get("searchable")
                and copy.get("revision") == entry["revision"]
                and not self._list_due(copy)
            ):
                self._answer("unchanged")
            else:
                fresh.append(entry)
        return fresh

    def _answer(self, status: str) -> None:
        if status == "stored":
            self._written += 1
            self._counts["uploaded"] += 1
        elif status == "unchanged":
            self._unchanged += 1
            self._counts["unchanged"] += 1
        else:
            self._refuse(status)

    async def _flush(self) -> None:
        """Send the buffered entries and commit. A call refused whole, for its size or a
        field of one entry, goes again in halves until the entry at fault goes alone and
        is counted. Each put_batch call answers at least one entry, sends smaller parts
        again, or raises, so the flush ends."""
        entries, self._buffer, self._buffer_chars = self._buffer, [], 0
        if not entries:
            return
        queue = deque([fresh] if (fresh := await self._unstored(entries)) else [])
        while queue:
            chunk = queue.popleft()
            self._batches += 1
            try:
                answer = await self._call(
                    "knowledge.source.worker.put_batch",
                    self._turn_body(entries=chunk),
                    key=f"{self._key_prefix}:{self._batches}",
                )
            except LoomError as e:
                if not (why := _batch_refusal(e)):
                    raise
                if len(chunk) > 1:
                    _halve(chunk, queue)
                else:
                    self._refuse(why)
                continue
            results = answer.get("results") or []
            if len(results) != len(chunk):
                raise PushError("the put_batch answer is unreadable", code="UNREADABLE")
            for i, result in enumerate(results):
                status = str(result.get("status") or "")
                if status == "failed":
                    self._failed(result, chunk, i, queue)
                    break
                if status == "not_attempted":
                    if i == 0:
                        raise PushError("the put_batch answer is unreadable", code="UNREADABLE")
                    queue.appendleft(chunk[i:])
                    break
                self._answer(status)
        await self._commit()

    def _failed(
        self,
        result: dict[str, Any],
        chunk: list[dict[str, Any]],
        i: int,
        queue: deque[list[dict[str, Any]]],
    ) -> None:
        """Entry `i` of `chunk` stopped the batch: what is left goes back on `queue`."""
        code = str(result.get("error_code") or "")
        left = chunk[i:]
        if code == "BATCH_SPLIT":
            if len(chunk) < 2:  # a one-entry write never answers it
                raise PushError("the put_batch answer is unreadable", code="UNREADABLE")
            # The entries before it are answered; it and the rest go again in halves, or
            # alone when it is the last.
            _halve(left, queue)
        elif code in _ONE_ENTRY:
            # A validation refusal says which rule in `reason`, such as derivation_required.
            reason = str(result.get("reason") or "") if code == "VALIDATION_FAILED" else ""
            self._refuse(reason or code.lower())
            if len(left) > 1:
                queue.appendleft(left[1:])
        else:
            wait = float(result.get("retry_after_s") or 0)
            err = PushError(
                f"the server could not store document {left[0]['document_id']!r}: {code}; "
                f"{self._answered()} documents were answered, run the session again"
                + (f" after {wait:g} s" if wait > 0 else ""),
                code=code or "INTERNAL_ERROR",
                retry_after_s=wait,
                documents=self._answered(),
            )
            # The class the server gave the entry wins over the SDK's own. A lost claim
            # keeps the SDK's: the server classes the call, which cannot pass again, and
            # the session run again takes a new turn, as after a call refused for it.
            category = result.get("category")
            if category in get_args(ErrorCategory) and code != "CLAIM_LOST":
                retryable = result.get("retryable") is True
                _set_sdk_class(err, cast(ErrorCategory, category), retryable)
            raise err


def _halve(entries: list[dict[str, Any]], queue: deque[list[dict[str, Any]]]) -> None:
    """Put `entries` first on `queue` in two halves, sent in turn; one entry goes alone."""
    half = max(len(entries) // 2, 1)
    queue.extendleft(part for part in (entries[half:], entries[:half]) if part)


def _batch_refusal(e: LoomError) -> str:
    """What the entry at fault counts once it goes alone, when `e` refused a put_batch
    call whole: the request is over a size cap, or the op's input refuses a field of an
    entry, such as an author past its length. '' for an error no entry causes."""
    if e.status == 413:
        return "too_large"
    return "validation_failed" if e.code == "VALIDATION_FAILED" else ""


def _epoch(text: str) -> float | None:
    """`text`, an ISO 8601 time with an offset, in seconds since the epoch; None for any
    other text."""
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at.timestamp() if at.tzinfo is not None else None


def _document_id(doc: PushDocument) -> str:
    """The id of `doc`. Raises ValueError for none, or one over 2,048 bytes."""
    document_id = doc.get("id")
    if not isinstance(document_id, str) or not document_id:
        raise ValueError("a push document names its id as text")
    if len(document_id.encode()) > _ID_BYTES:
        raise ValueError(f"a document id is at most {_ID_BYTES} bytes")
    return document_id


def _entry(doc: PushDocument) -> dict[str, Any]:
    """The put_batch entry of `doc`, whose id is valid. Raises ValueError for a document
    without a title, text or revision, with an unknown media type or more than 32 tags of
    64 characters."""
    missing = [f for f in ("title", "text", "revision") if not isinstance(doc.get(f), str)]
    if missing:
        raise ValueError(f"a push document names title, text and revision as text: {missing}")
    mime_type = doc.get("mime_type", "text/plain")
    if mime_type not in ("text/plain", "text/markdown"):
        raise ValueError("mime_type is text/plain or text/markdown")
    tags = list(doc.get("tags") or ())
    if len(tags) > _TAGS or any(not t or len(t) > _TAG_CHARS for t in tags):
        raise ValueError(f"tags: at most {_TAGS}, each 1-{_TAG_CHARS} characters")
    raw = doc["text"].encode()
    payload, encoding = doc["text"], "identity"
    if len(raw) > GZIP_ABOVE_BYTES:
        payload = base64.b64encode(gzip.compress(raw, mtime=0)).decode("ascii")
        encoding = "gzip"
    entry: dict[str, Any] = {
        "document_id": doc["id"],
        "revision": doc["revision"],
        "text_sha256": hashlib.sha256(raw).hexdigest(),
        "title": doc["title"][:_TITLE_CHARS],
        "mime_type": mime_type,
        "tags": tags,
        "payload": payload,
        "payload_encoding": encoding,
    }
    for name, wire in (
        ("link", "source_link"),
        ("modified_at", "modified_at"),
        ("created_at", "created_at"),
        ("author", "source_author"),
        ("access", "access"),
        ("labels", "labels"),
        ("derived_from_run", "derived_from_run"),
    ):
        if (value := doc.get(name)) is not None:
            entry[wire] = value
    return entry


__all__ = [
    "BATCH_ENTRIES",
    "OBSERVATIONS_PER_COMMIT",
    "PUSH_CONTRACT",
    "PUSH_PROFILE_DIGEST",
    "PUSH_READER",
    "AccessListDict",
    "PushDocument",
    "PushError",
    "PushNotDue",
    "PushResult",
    "PushSession",
    "PushTurnExpired",
]
