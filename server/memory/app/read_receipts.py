"""Read receipts: the revision of each item an agent read's answer carried.

`loom.read_receipts` holds one row per memory row or document chunk an answer carried:
the item, the revision the read held, and who read it in which request and run. It
answers "which revision of this did that run see" after the item has changed, which the
exposure ledger (keys only) cannot. It holds identifiers and a hash, never content or
query text.

Two halves meet in the op's wrapper (`records_receipts`), applied where the op is
declared:

- The code that holds a row while the op runs notes its revision (`note_memory`,
  `note_document` and the helpers over them). A note is kept only while a receipted op
  is running.
- When the handler returns, the wrapper asks the answer which items it carried
  (`items_of`) and writes a row for each, with a row for each live leg the answer served
  from and each hit it served (`_live_legs` on the answer). An item the op trimmed has no
  row. A revision comes from the answer or from a note made while the op ran, never from
  a later read.
- Under a reply budget the transport may cut the reply after the handler returns, so the
  wrapper holds the answer (`deferring`) and the transport commits it once the reply is
  fitted (`flush_deferred`), before the reply is sent: an item the cut left out has no
  row, and a refused reply records nothing. So does a call that continues a cut answer
  (it names a position earlier pages served, `read_envelope.continues`), whose reply
  leaves out the items those pages served and recorded. The answer's items are read from
  it with each list cut as the reply cut it, its live legs' hits cut with its live hits
  (`_kept_view`); an item only a dropped entry names is left out too. A direct answer
  and a held one commit through the same step (`_commit_answer`), a held one under the
  private work it was made in.
- A content read's reply leaves only once its run's record of the namespaces it served is
  stored, so the transport holds its answers until then (`holding`), budget or not, and
  the waited writes the read leaves behind (`once_served`): a read the record refuses
  records no receipt and moves no catch-up position.
- A part of a composite read runs its op's handler inside `live.query`'s and records the
  items of its own answer, held apart (`apart`) until the composite's entry is fitted; only
  a part whose result the entry keeps passes its answer on (`keep_part`).

The write is gated: `read_receipts_enabled`, and every live replica on the migration that
added the private table and the reader columns or later (an older one's erasure knows
neither). An answer that read a mirror, ran or noted under private work or carried an
item under a reserved name writes all its rows to `loom.read_receipts_private` instead
(`is_private_answer`). The rows join the process's read batch (`read_batch`), which sends
them one insert an interval, so receipts hold a fixed insert rate whatever the read rate,
and a slow store drops receipts instead of refusing reads. A missing receipt reads as "not
recorded". A read `audit_reads_required` covers is the exception: it commits its rows
before the reply and is refused when it cannot, whatever `read_receipts_enabled` says
(`receipt_commit`). A write's answer, and an op an older live process serves with no
receipt, queue theirs (`_required_at_start`).
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, Protocol

from pydantic import BaseModel

from server.auth import context as auth_context
from server.core import instances, request_work
from server.core.ch import own_write_reads
from server.core.diagnostics import codes_only, private_work, public_diagnostics
from server.core.hashing import as_valid_unicode, hash_text
from server.core.naming import is_mirror_name, is_reserved_name, named, target_of
from server.core.past_time import record_bound_ns
from server.core.read_envelope import SERVED_STATES, Coverage, continues, current_budget
from server.insights.domain.audit_chain import MarkRemoved
from server.knowledge.app import live_search
from server.knowledge.domain.addresses import parse_entity
from server.memory.app import read_batch, recall_credit, receipt_commit
from server.memory.app.served_reads import printed_rows, reader, served_hits, stack_keys
from server.memory.domain.read_receipts import (
    CATALOG_CARD,
    CODE_CATCH_UP,
    DOCUMENT,
    LIST_ENTRY,
    MEMORY,
    RECEIPT_COVERAGE_MIGRATION,
    SKILL,
    SOURCE_COPY,
    Item,
    Noted,
    Notes,
    ReceiptedDocument,
    add_note,
    card_receipt_key,
    every_noted,
    live_receipt_items,
    receipts,
)
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.search_types import hit_row, named_row
from server.memory.domain.trust import row_content_sha256
from server.memory.store import read_receipts as store
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.auth.reach import Reach

log = logging.getLogger(__name__)


@dataclasses.dataclass
class _Bag:
    """What a receipted op noted while it ran, under private work (`private_notes`) and
    outside it. An answer with a note made under private work depends on what that work
    read, so its rows all go to the private store."""

    notes: Notes = dataclasses.field(default_factory=dict)
    private_notes: Notes = dataclasses.field(default_factory=dict)

    @property
    def private(self) -> bool:
        return bool(self.private_notes)

    def copy(self) -> _Bag:
        """The notes held now: a background task of the request keeps the bag and can note
        more after the answer it belongs to was made."""
        return _Bag(
            {key: dict(held) for key, held in self.notes.items()},
            {key: dict(held) for key, held in self.private_notes.items()},
        )

    def paired(self) -> Notes:
        """The notes an answer's items take: each made outside private work, and each made
        under it of a revision no other note names. A render under private work that the
        op then dropped (a source's copy lost before it was served) can note the address
        the answer serves at the copy's stored version."""
        if not self.private_notes:
            return self.notes
        notes = {key: dict(held) for key, held in self.private_notes.items()}
        for key, held in self.notes.items():
            notes.setdefault(key, {}).update(held)
        return notes


# The running receipted op's notes; None outside one. A note mutates the bag and never
# sets the variable, so every task the handler starts shares it.
_notes: ContextVar[_Bag | None] = ContextVar("loom_read_receipt_notes", default=None)

# Each table's rows in the process's read batch, which counts and logs those it loses.
RECEIPTS = read_batch.register(store.TABLE, store.insert)
PRIVATE = read_batch.register(
    store.PRIVATE_TABLE, functools.partial(store.insert, table=store.PRIVATE_TABLE)
)
# The migration of the private store and the person and audience columns: every receipt
# write waits for it on every live replica, and so does a person erasure's confirmation.
MIGRATION_V2 = store.MIGRATION_V2
# What the process did not record since it started, before the rows reached the batch.
# Only its log lines report these, so each line carries its total and two lines subtract
# to the loss between them. Each kind is logged at most once a minute, through the table.
_unrecorded = 0  # answers, while the replica gate was closed
_raised = 0  # served answers, whose rows could not be built or queued

# What an answer's items are, from the op's input and output; None for every noted row.
ItemsOf = Callable[[Any, Any], Iterable[Item] | None]


@dataclasses.dataclass(frozen=True)
class _Answer:
    """A receipted answer whose receipts wait for the reply to be fitted."""

    name: str
    input: Any
    out: Any
    items_of: ItemsOf | None
    bag: _Bag
    # Made under private work: committed under it too, so it goes to the private store as
    # a receipt committed as the answer is made does.
    private: bool
    # Whether its caller and the fleet call for its receipts before the reply
    # (`_required_at_start`), asked as the call starts, before its write test (`wrote`).
    required: bool
    # The test of an answer whose call writes only sometimes (`writes` on
    # `records_receipts`), asked when the answer is committed: a write the call leaves
    # until it may be served (`once_served`) may have run by then.
    wrote: Callable[[Any], bool] | None = None

    def commits_first(self) -> bool:
        """Whether the answer's receipts are committed before the reply (`_first_at_commit`)."""
        return _first_at_commit(self.required, self.wrote, self.out)


def _first_at_commit(required: bool, wrote: Callable[[Any], bool] | None, out: Any) -> bool:
    """Whether an answer's receipts are committed before the reply, asked as they are
    committed: its caller and the fleet call for it (`required`), and its call has not
    written by then (`wrote`, the test of `writes` on `records_receipts`)."""
    return required and not (wrote is not None and wrote(out))


@dataclasses.dataclass
class _Deferred:
    """The receipted answers a request made under a reply budget, held until the transport
    knows what its fitted reply carries; with `always`, made under any budget, with the
    writes the request's read leaves behind (`once_served`)."""

    answers: list[_Answer] = dataclasses.field(default_factory=list)
    # The milliseconds `flush_deferred` spent committing them.
    commit_ms: int = 0
    always: bool = False
    writes: list[Callable[[], Awaitable[None]]] = dataclasses.field(default_factory=list)


_deferred: ContextVar[_Deferred | None] = ContextVar("loom_deferred_receipts", default=None)


@contextmanager
def deferring() -> Iterator[None]:
    """Hold the receipts of the answers made in the block under a reply budget until
    `flush_deferred`. An answer still held when the block ends, as under a refused reply or
    an error, records nothing."""
    scope = _Deferred()
    token = _deferred.set(scope)
    try:
        yield
    finally:
        _deferred.reset(token)
        scope.answers.clear()


@contextmanager
def holding() -> Iterator[Callable[[], Awaitable[None]]]:
    """Hold the receipts of the answers made in the block, under a reply budget or not,
    and the writes its read leaves behind (`once_served`), until the `release` it yields
    is awaited: a read's run record decides first whether the reply may leave. `release`
    hands each receipted answer to the enclosing `deferring` block where that block holds
    it (under a reply budget, or for a call that continues a cut answer), which commits it
    once the reply is fitted, and commits it otherwise; then it runs the writes. An answer
    not released records nothing and leaves nothing."""
    outer = _deferred.get()
    scope = _Deferred(always=True)
    token = _deferred.set(scope)

    async def release() -> None:
        answers, scope.answers = scope.answers, []
        writes, scope.writes = scope.writes, []
        budget = current_budget().chars is not None
        for answer in answers:
            if outer is not None and (budget or continues(answer.input)):
                outer.answers.append(answer)
                continue
            with private_work() if answer.private else nullcontext():
                await _commit_answer(
                    answer.name,
                    answer.input,
                    answer.out,
                    answer.items_of,
                    answer.bag,
                    required=answer.commits_first(),
                )
        for write in writes:
            await write()

    try:
        yield release
    finally:
        _deferred.reset(token)
        scope.answers.clear()
        scope.writes.clear()


async def once_served(write: Callable[[], Awaitable[None]]) -> None:
    """Run `write`, a waited write a read leaves behind (a kept catch-up position), once
    the read may be served: now, or, while the transport holds the read's receipts for its
    run record (`holding`), once it releases them, so a read the record refuses leaves
    nothing behind."""
    scope = _deferred.get()
    if scope is not None and scope.always:
        scope.writes.append(write)
    else:
        await write()


@dataclasses.dataclass
class PartScope(_Deferred):
    """What one op's handler, run as a part of another op's answer, holds back: its
    receipted answer, whatever the budget, and the writes its read leaves behind, until
    the caller knows whether its reply keeps the part (`apart`, `keep_part`)."""

    always: bool = True


@contextmanager
def apart() -> Iterator[PartScope]:
    """Run a nested op handler as an answer of its own: its receipted wrapper records its
    answer, not the op it runs inside, and holds it in the scope this yields, never in a
    sibling's or the request's. Each part runs in a task of its own, which copies the
    context. The caller passes the scope on with `keep_part` once the reply keeps the
    part's result; a scope never passed on records nothing."""
    scope = PartScope()
    notes, deferred = _notes.set(None), _deferred.set(scope)
    try:
        yield scope
    finally:
        _deferred.reset(deferred)
        _notes.reset(notes)


async def keep_part(scope: PartScope) -> None:
    """Record what a part `apart` held, now that the reply keeps its result: each answer
    goes where the same op's answer called directly in this request goes, to the
    request's scope while it holds answers (until the run's record is stored, or until a
    reply budget's reply is fitted), committed now otherwise, refused (ReceiptsUnavailable)
    when a read that must commit cannot; each write it left runs once the read may be
    served (`once_served`)."""
    answers, scope.answers = scope.answers, []
    writes, scope.writes = scope.writes, []
    held = _deferred.get()
    budget = current_budget().chars is not None
    for answer in answers:
        if held is not None and (held.always or budget or continues(answer.input)):
            held.answers.append(answer)
            continue
        with private_work() if answer.private else nullcontext():
            await _commit_answer(
                answer.name,
                answer.input,
                answer.out,
                answer.items_of,
                answer.bag,
                required=answer.commits_first(),
            )
    for write in writes:
        await once_served(write)


async def flush_deferred(
    kept_payload: Mapping[str, Any] | None,
    *,
    dropped: Sequence[Any] = (),
    kept: Mapping[str, tuple[int, int, int]] | None = None,
) -> None:
    """Commit the receipts of the request's held answers, less the items a cut left out;
    awaited before the reply is sent, since a read that must commit its receipts first is
    refused (ReceiptsUnavailable) when they cannot be. `kept` names each list the reply
    holds less of by its path in the reply, with the items it holds, as (first, end), of
    those the answer held: an answer's items are read with its own list at each path cut
    as the reply's was (`_kept_view`), so a receipt follows the reply's items by position,
    whatever fields a row carries. `dropped` (the items the reply left out, as sent)
    covers items an answer reads from elsewhere: one a dropped entry names and
    `kept_payload`, the reply as sent, does not has no receipt."""
    scope = _deferred.get()
    if scope is None:
        return
    answers, scope.answers = scope.answers, []
    keep = _not_left_out(dropped, kept_payload) if dropped else None
    started = time.perf_counter()
    try:
        for answer in answers:
            with private_work() if answer.private else nullcontext():
                await _commit_answer(
                    answer.name,
                    answer.input,
                    answer.out,
                    answer.items_of,
                    answer.bag,
                    required=answer.commits_first(),
                    keep=keep,
                    kept=kept,
                )
    finally:
        scope.commit_ms += request_work.ms_since(started)


def held_commit_ms() -> int:
    """The milliseconds `flush_deferred` spent on the request's held answers, refused or
    not. The ledger row counts them, as a direct read's handler time counts the commit it
    waited on."""
    scope = _deferred.get()
    return 0 if scope is None else scope.commit_ms


# The list of an answer's live hits (`search.query`'s and `knowledge.search`'s): the hits
# its served live legs (`_live_legs`) name, in their order.
_LIVE_HITS: Final = "live.results"


def _kept_view(out: Any, kept: Mapping[str, tuple[int, int, int]]) -> Any:
    """`out` with the list at each path of `kept` cut to the items the reply kept, where
    `out` holds a list there of the `held` items the transport names: HTTP's reply is
    `out`'s dump, MCP's lean shape keeps most lists' items one for one, and where it
    shortens one before the fit (code.search's places and lessons) the transport names the
    answer's length with the items of what is left that the reply kept. A list of another
    length, one the reply reshaped, is left whole. A cut of the live hits cuts the hits its
    live legs name with them (`_cut_legs`). Copies are shallow, so private attributes
    stay."""
    for path, (first, end, held) in kept.items():
        out = _cut_at(out, path.split("."), slice(first, end), held)
    if (live := kept.get(_LIVE_HITS)) is not None:
        # A live list is cut to a prefix, never served from an offset (`live_paths`).
        _, end, held = live
        out = _cut_legs(out, end, held)
    return out


def _cut_legs(out: Any, k: int, held: int) -> Any:
    """`out` with its live legs (`_live_legs`) serving only the first `k` of the `held` live
    hits, where its served legs name that many: the hits those legs name (`locators`), in
    order, are the answer's live list (`live_search._fill`). A leg the cut reached serves
    its first hits as a leg the hit budget displaced does (`live_search.served_prefix`),
    and keeps its own row; a hit the reply left out has none."""
    legs = getattr(out, "_live_legs", ())
    if sum(len(leg.locators) for leg in legs if leg.state in SERVED_STATES) != held:
        return out
    cut = []
    for leg in legs:
        if leg.state in SERVED_STATES:
            n = min(k, len(leg.locators))
            if n < len(leg.locators):
                leg = live_search.served_prefix(leg, n)
            k -= n
        cut.append(leg)
    copied = copy.copy(out)
    copied._live_legs = tuple(cut)
    return copied


def _cut_at(node: Any, keys: Sequence[str], kept: slice, held: int) -> Any:
    """`node` with the list under `keys` cut to its `kept` items, copying the nodes on the
    way; `node` itself when there is no list of `held` items there."""
    key = keys[0]
    child = node.get(key) if isinstance(node, Mapping) else getattr(node, key, None)
    if len(keys) > 1:
        new = _cut_at(child, keys[1:], kept, held)
    elif isinstance(child, list | tuple) and len(child) == held:
        new = list(child[kept])
    else:
        return node
    if new is child:
        return node
    if isinstance(node, Mapping):
        return {**node, key: new}
    copied = copy.copy(node)
    setattr(copied, key, new)
    return copied


def _not_left_out(
    dropped: Sequence[Any], kept_payload: Mapping[str, Any] | None
) -> Callable[[Item], bool]:
    """Whether an item is not one a cut left out: no dropped entry names it, or a kept one
    does too. An entry as sent names a passage's chunk only when the reply carries
    `chunk_idx`, which the MCP lean shape drops: one without it names every chunk of its
    address, so a passage is matched by its address alone there."""
    gone, kept = _addresses(dropped), _addresses([kept_payload])

    def named(item: Item, addresses: set[tuple[str, int | None]]) -> bool:
        return (item.key, item.chunk_idx) in addresses or (item.key, None) in addresses

    return lambda item: not named(item, gone) or named(item, kept)


def _addresses(values: Iterable[Any]) -> set[tuple[str, int | None]]:
    """The (key, chunk) of every item `values` hold at any depth: a document passage by its
    address and chunk (None when the entry names no chunk), a memory row by its key with
    chunk -1 (a passage of a row by the row's)."""
    found: set[tuple[str, int | None]] = set()
    stack = list(values)
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            uri = value.get("source_uri")
            key = uri or value.get("parent_memory_key") or value.get("memory_key")
            if isinstance(key, str) and key:
                chunk = value.get("chunk_idx") if uri else -1
                found.add((key, chunk if isinstance(chunk, int) else None))
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return found


# ------------------------------------------------------------------------- noting


def _open_notes() -> Notes | None:
    """The running op's notes, those of private work under it; None outside a receipted
    op."""
    bag = _notes.get()
    if bag is None:
        return None
    return bag.notes if public_diagnostics() else bag.private_notes


def _never_fails[**P](note: Callable[P, None]) -> Callable[P, None]:
    """A note runs inside the read it describes and must not fail it."""

    @functools.wraps(note)
    def safe(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            note(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 — a note must not fail the read
            log.warning("read-receipt note failed (non-fatal): %s", e)

    return safe


@_never_fails
def note_memory(
    namespace: str,
    key: str,
    *,
    version: int,
    sha256: str = "",
    high: bool = False,
    redacted: bool = False,
    label_set_id: int | None = None,
    reach_removed: Iterable[str] | None = None,
    by_version: bool = False,
) -> None:
    """Note the revision of a memory row the running op holds. `sha256` is the hash the
    read holds; it is left out for a high-sensitivity row (a short secret's hash names it
    as well as the value does) and a redacted one (its stored hash is the removed
    text's). `label_set_id` and `reach_removed`: the row's label columns, None when the
    read did not select them (`request_work.note_served_row`). `by_version`: the answer
    carries the revision as an item with its version (`Noted.by_version`)."""
    request_work.note_served_row(namespace, label_set_id=label_set_id, reach_removed=reach_removed)
    notes = _open_notes()
    if notes is not None and namespace and key:
        noted = Noted(
            int(version or 0),
            sha256 if is_content_hash(sha256) else "",
            withheld=high or redacted,
            by_version=by_version,
        )
        add_note(notes, MEMORY, namespace, key, noted)


@_never_fails
def note_row(row: Any, *, high: bool = False, by_version: bool = False) -> None:
    """Note a `loom.memory` row a read holds, with its content hash as stored: the hash
    an attestation binds to (`row_content_sha256`), the same from every op and table.
    `memory.get` serves a hash of the decoded value, which differs for some objects.
    `high` says the row's key is `high` in another version: a read at another time
    serves a version labelled lower that can hold the same text, and its hash is left
    out as a `high` row's is. The row's label columns go to the run's record, as its read
    selected them (`row_label`). `by_version`: the answer carries the row as an item with
    its version, as the other definitions of a dispute are (`Noted.by_version`)."""
    label = row_label(row)
    request_work.note_served_row(str(row.namespace), **label)
    if _open_notes() is None:
        return
    note_memory(
        str(row.namespace),
        str(row.memory_key),
        version=int(row.version or 0),
        sha256=row_content_sha256(row),
        high=high or str(getattr(row, "sensitivity", "") or "") == "high",
        redacted=getattr(row, "redacted_at", None) is not None,
        by_version=by_version,
        **label,
    )


def row_label(row: Any) -> dict[str, Any]:
    """`label_set_id` and `reach_removed` of a fetched row as its read selected them, each
    None when its statement did not select it: a model row holds a default for a column
    it was not given, which would record a row as unlabelled."""
    given = row.model_fields_set if isinstance(row, BaseModel) else None
    return {
        column: getattr(row, column, None) if given is None or column in given else None
        for column in ("label_set_id", "reach_removed")
    }


@_never_fails
def note_selected(namespace: str, rows: Iterable[Mapping[str, Any]]) -> None:
    """Note rows as a statement selected them from `loom.memory` or its search documents:
    each row's `memory_key` and `version`, with `content_sha256` when it was selected.
    The hash of a redacted row is left out, and of a high-sensitivity one when the
    statement selected `sensitivity`; a statement that does not must exclude those rows.
    Each row's `label_set_id` and `reach_removed`, when selected, go to the run's record
    (`request_work.note_served_row`)."""
    rows = list(rows)
    for row in rows:
        request_work.note_served_row(
            str(row.get("namespace") or namespace),
            label_set_id=row.get("label_set_id"),
            reach_removed=row.get("reach_removed"),
        )
    notes = _open_notes()
    if notes is None:
        return
    for row in rows:
        key = str(row.get("memory_key") or "")
        if not key:
            continue
        text = hash_text(row.get("content_sha256"))
        noted = Noted(
            int(row.get("version") or 0),
            text if is_content_hash(text) else "",
            withheld=row.get("redacted_at") is not None
            or str(row.get("sensitivity") or "") == "high",
        )
        add_note(notes, MEMORY, str(row.get("namespace") or namespace), key, noted)


@_never_fails
def note_document(
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    doc_version: int = 0,
    label_set_id: int | None = None,
    reach_removed: Iterable[str] | None = None,
) -> None:
    """Note the revision of a document the running op holds, with its label columns when
    the read selected them (`request_work.note_served_row`), and a mirrored document as a
    served item (`request_work.note_served_item`)."""
    request_work.note_served_row(namespace, label_set_id=label_set_id, reach_removed=reach_removed)
    if is_mirror_name(namespace):
        request_work.note_served_item(namespace, source_uri)
    notes = _open_notes()
    if notes is not None and namespace and source_uri:
        noted = Noted(int(revision or 0), "", int(doc_version or 0))
        add_note(notes, DOCUMENT, namespace, source_uri, noted)


@_never_fails
def note_skill(namespace: str, name: str, *, revision: int, sha256: str) -> None:
    """Note the revision of a namespace's skill the running op serves, with the hash of
    its files."""
    request_work.note_served(namespace)
    notes = _open_notes()
    if notes is not None and namespace and name:
        noted = Noted(int(revision or 0), sha256 if is_content_hash(sha256) else "")
        add_note(notes, SKILL, namespace, name, noted)


@_never_fails
def note_card(namespace: str, card_type: str, name: str) -> None:
    """Note a catalogue card the running op reads from its start, at its `catalog://`
    address, for a request whose receipts tell it from another caller's
    (`_principal_recorded`): the usage prior counts the receipt as its principal set's own
    read, so a read another party makes under the subject leaves none."""
    notes = _open_notes()
    if (
        notes is not None
        and namespace
        and name
        and _principal_recorded(auth_context.current_auth())
    ):
        add_note(notes, CATALOG_CARD, namespace, card_receipt_key(card_type, name), Noted())


def card_item(namespace: str, card_type: str, name: str) -> Item:
    """A catalogue card as an answer's item, as `note_card` notes it."""
    return Item(CATALOG_CARD, namespace, card_receipt_key(card_type, name))


# ------------------------------------------------------------------------ the wrapper


class _KeepsSignature(Protocol):
    """A decorator that returns a handler of the same input and output."""

    def __call__[I, O](
        self, handler: Callable[[I], Awaitable[O]], /
    ) -> Callable[[I], Awaitable[O]]: ...


def records_receipts(
    items_of: ItemsOf | None = None,
    *,
    required_from: int | None = None,
    writes: bool | Callable[[Any], bool] = False,
) -> _KeepsSignature:
    """Wrap an op's handler so each item of its answer (`items_of`) gets a receipt, and so
    does each live leg it served from. With no `items_of`, or one that answers None, the
    answer is every row the handler noted: a key lookup notes exactly the rows it
    serves.

    `required_from` is the gate migration of the first release that receipts the op:
    `audit_reads_required` waits on its receipts only once every live process is at it,
    since an older one serves the op with none (None: every release that honours the
    setting receipts it). A call that `writes` (True, or a test of its answer for an op
    whose call changes state only sometimes) queues its receipts after the answer
    whatever `audit_reads_required` says, since refusing the reply would not undo the
    change; a dry run (`dry_run`) writes nothing and is a read like any other
    (`_required_at_start`). The test is asked when the receipts are committed: a write the
    call leaves until its reply may leave (`once_served`) runs after the receipts a held
    call commits on release, and before those a reply budget holds to the flush."""

    def wrap[I, O](handler: Callable[[I], Awaitable[O]]) -> Callable[[I], Awaitable[O]]:
        @functools.wraps(handler)
        async def handle(input: I) -> O:
            required = _required_at_start(input, required_from, writes=writes is True)
            # Through `__wrapped__` (the handler, set by functools.wraps), so a test can
            # stand in the answer of a registered op and check what the op records.
            if _notes.get() is not None or not (settings.read_receipts_enabled or required):
                # Inside a receipted op, that op writes what its own answer carries.
                # While the setting is off, nothing is noted either, unless the read
                # must commit its receipts. The run's record of the namespaces served is
                # kept either way.
                out = await handle.__wrapped__(input)
                _note_items(items_of, input, out)
                return out
            bag = _Bag()
            token = _notes.set(bag)
            try:
                out = await handle.__wrapped__(input)
            finally:
                _notes.reset(token)
            _note_items(items_of, input, out)
            wrote = writes if callable(writes) else None
            # No await from here to the built rows or the copy of the notes: a note a
            # background task of the request makes later is not this answer's.
            scope = _deferred.get()
            # A continued call's reply leaves out what earlier pages served, so it waits
            # for the fitted reply as a call under a budget does.
            if scope is not None and (
                scope.always or current_budget().chars is not None or continues(input)
            ):
                held = _Answer(
                    handler.__name__,
                    input,
                    out,
                    items_of,
                    bag.copy(),
                    private=codes_only(),
                    required=required,
                    wrote=wrote,
                )
                scope.answers.append(held)
            else:
                first = _first_at_commit(required, wrote, out)
                await _commit_answer(handler.__name__, input, out, items_of, bag, required=first)
            return out

        # The census of content ops finds the receipted handlers by this mark.
        handle.__loom_receipted__ = True  # type: ignore[attr-defined]
        return handle

    return wrap


def _required_at_start(input: Any, required_from: int | None, *, writes: bool) -> bool:
    """Whether a call's receipts are required before its reply (`receipt_commit`), as
    known when it starts: its caller is one `audit_reads_required` covers, the call reads
    (a write's answer queues its receipts, a dry run's commits them), and no live process
    is known to run a release older than `required_from`, which would serve the op with
    no receipt. With no read of the live processes the call commits, and `_commit_answer`
    refuses it as it refuses any covered read then. An op whose answer says whether it
    wrote is asked again when its receipts are committed (`_first_at_commit`)."""
    if not receipt_commit.receipt_required(auth_context.current_auth()):
        return False
    if writes and not getattr(input, "dry_run", False):
        return False
    if required_from is None or not (live := instances.live_rows()):
        return True
    return instances.every_live_replica_at(required_from, live)


def recording() -> bool:
    """Whether answers write their receipts now: the setting on and every live replica
    able to erase them, the gate `_replicas_can_erase` applies without its count and log.
    Only then is a source no receipt names one no answer read."""
    return settings.read_receipts_enabled and instances.every_live_replica_at(MIGRATION_V2)


def _note_items(items_of: ItemsOf | None, input: Any, out: Any) -> None:
    """Count each item's namespace as one the reply serves from. An answer whose items
    cannot be read counts as unknown: the run's record then refuses a bot that can write,
    rather than recording less than it read."""
    if items_of is None:
        return
    try:
        for item in items_of(input, out) or ():
            request_work.note_served(item.namespace)
    except Exception as e:  # noqa: BLE001 — the receipt path must not fail the read; the run record fails closed instead
        request_work.note_served_unknown()
        log.warning("served namespaces of an answer not read: %s", e)


def note_window(namespace: str, hits: Iterable[Any]) -> None:
    """Note for the run's record the stored row of each of `hits`: memory.ask passes every
    row of its settled window and every ranked row the window leaves out. Each goes in the
    namespace its row is in (`hit_row`, `namespace` for a hit that names none), with the
    label columns its leg read (`_row_label`), else without them, which records its
    namespace's fallback (`request_work.note_served_row`). Hits that cannot be read count
    as unknown, as in `_note_items`."""
    try:
        for hit in hits:
            label = getattr(hit, "_row_label", None)
            request_work.note_served_row(
                hit_row(hit, namespace)[0],
                label_set_id=None if label is None else label[0],
                reach_removed=None if label is None else label[1],
            )
    except Exception as e:  # noqa: BLE001 — the window note must not fail the read; the run record fails closed instead
        request_work.note_served_unknown()
        log.warning("served rows of a model's window not read: %s", e)


def _replicas_can_erase(*, refused: bool = False) -> bool:
    """Whether every live replica can erase a receipt, so an answer's rows may be written:
    each is at the migration that added the private table and the person and audience
    columns, which an older replica's erasure does not reach. Asked for an answer that has
    rows, and logged with its cause when the gate is closed. A served answer is counted;
    a read the closed gate refuses (`refused`) served nothing, and
    `loom.read_receipts.commit_refused` counts it."""
    global _unrecorded
    if instances.every_live_replica_at(MIGRATION_V2):
        return True
    if refused:
        detail = "the read was refused"
    else:
        _unrecorded += 1
        detail = f"answers not recorded since the process started: {_unrecorded}"
    if not RECEIPTS.log_due("gate"):
        return False
    if instances.live_rows():
        log.warning(
            "read receipts not written: a live replica is older than migration %d (%s)",
            MIGRATION_V2,
            detail,
        )
    else:
        # The process's own heartbeat reads the list, on a connection slot of its own:
        # the gate closes here when no beat read it inside the live window.
        log.warning("read receipts not written: no recent read of the replica list (%s)", detail)
    return False


def is_private_answer(served: Sequence[tuple[Item, Noted]], *, noted_private: bool) -> bool:
    """Whether an answer's receipts go to the private store: its request read a mirror,
    it ran as private work or noted a revision under it (`noted_private`), or it carried
    an item under a reserved name (a mirror's, a code store's or a derived shadow's), which
    the ordinary table refuses with every row of its insert. Such an answer is routed
    whole, so one request's rows are never split between the two."""
    return (
        noted_private
        or request_work.mirror_marked()
        or not public_diagnostics()
        or any(is_reserved_name(item.namespace) for item, _ in served)
    )


async def _commit_answer(
    name: str,
    input: Any,
    out: Any,
    items_of: ItemsOf | None,
    bag: _Bag,
    *,
    required: bool,
    keep: Callable[[Item], bool] | None = None,
    kept: Mapping[str, tuple[int, int, int]] | None = None,
) -> None:
    """The one step after a receipted answer, held or not, for the items `keep` accepts,
    read from `out` cut as `kept` names (`_kept_view`). A `required` read (one
    `audit_reads_required` covers, `_first_at_commit`) waits until its receipts are
    committed, and is refused (ReceiptsUnavailable) when they cannot be built, not every
    live replica is known to be able to erase them, or the store does not take them; any
    other answer queues them (`_record`). The rows are built before the first await, so a
    note a background task of the request makes later is not this answer's."""
    if not required:
        _record(name, input, out, items_of, bag, keep=keep, kept=kept)
        return
    view, served, private = _built_or_refused(
        name, RECEIPTS, lambda: _served(input, out, items_of, bag, keep=keep, kept=kept)
    )
    if not served:
        return
    queue = PRIVATE if private else RECEIPTS
    if not _replicas_can_erase(refused=True):
        raise receipt_commit.refused(queue, receipt_commit.BEHIND)
    rows = _built_or_refused(name, queue, lambda: _rows(input, view, served, private))
    await receipt_commit.commit_receipts(queue, rows)


def _built_or_refused[T](name: str, queue: read_batch.Table, build: Callable[[], T]) -> T:
    """What `build` answers for a read that must commit its receipts; the read's refusal,
    counted on `queue`'s table, when it raises."""
    try:
        return build()
    except Exception as e:  # any build failure refuses the read before its reply
        _lost(name, e, refused=True)
        raise receipt_commit.refused(queue, receipt_commit.UNBUILT) from e


def _record(
    name: str,
    input: Any,
    out: Any,
    items_of: ItemsOf | None,
    bag: _Bag,
    *,
    keep: Callable[[Item], bool] | None = None,
    kept: Mapping[str, tuple[int, int, int]] | None = None,
) -> None:
    """Queue an answer's receipts on the read batch. The replica gate is asked before the
    reader is built. Never raises: a receipt must not fail a read."""
    try:
        view, served, private = _served(input, out, items_of, bag, keep=keep, kept=kept)
        if not served or not _replicas_can_erase():
            return
        (PRIVATE if private else RECEIPTS).enqueue(_rows(input, view, served, private))
    except Exception as e:  # noqa: BLE001 — a receipt must not fail the read
        _lost(name, e)


def _served(
    input: Any,
    out: Any,
    items_of: ItemsOf | None,
    bag: _Bag,
    *,
    keep: Callable[[Item], bool] | None,
    kept: Mapping[str, tuple[int, int, int]] | None,
) -> tuple[Any, list[tuple[Item, Noted]], bool]:
    """An answer read with each list cut as `kept` names (`_kept_view`), the items of it
    `keep` accepts with their revisions, and whether they go to the private store
    (`is_private_answer`). No items for an answer that carried none."""
    if kept:
        out = _kept_view(out, kept)
    notes = bag.paired()
    items = None if items_of is None else items_of(input, out)
    served = every_noted(notes) if items is None else receipts(items, notes)
    served += receipts(live_receipt_items(getattr(out, "_live_legs", ())), notes)
    if keep is not None:
        served = [(item, noted) for item, noted in served if keep(item)]
    return out, served, bool(served) and is_private_answer(served, noted_private=bag.private)


def _rows(
    input: Any, out: Any, served: list[tuple[Item, Noted]], private: bool
) -> list[dict[str, Any]]:
    """The rows of `served`, filed under the request's reader at the answer's time."""
    reader = dataclasses.replace(receipt_reader(input), as_of_ns=as_of_ns(out))
    return store.build_rows(reader, served, private=private)


def _lost(name: str, e: Exception, *, refused: bool = False) -> None:
    """Log an answer whose receipts could not be built or queued, and count it when it was
    served (`loom.read_receipts.commit_refused` counts a refused read). Every handler
    shares the minute: an incident is one line, not one for each op."""
    global _raised
    if refused:
        detail = "the read was refused"
    else:
        _raised += 1
        detail = f"non-fatal; answers lost this way since the process started: {_raised}"
    if RECEIPTS.log_due("record"):
        log.warning("read receipts of %s not recorded (%s): %s", name, detail, e)


def as_of_ns(out: Any) -> int:
    """The record time an answer was read at, in epoch nanoseconds: that of its coverage
    block, which only a read that carried a time field has; 0 otherwise. The block is
    the answer's field typed as `Coverage`: `coverage`, or `history_coverage` on an
    answer whose `coverage` is another report (a document's extraction). A block that
    names no record instant covers a read of the present."""
    for name in ("history_coverage", "coverage"):
        block = getattr(out, name, None)
        if isinstance(block, Coverage) and block.known_as_of is not None:
            return record_bound_ns(block.known_as_of)
    return 0


def _reset_for_tests() -> None:
    """Forget the counters (test seam); `read_batch` forgets when each loss was logged."""
    global _unrecorded, _raised
    _unrecorded, _raised = 0, 0


def _caller_subject(auth: AuthInfo | None) -> str:
    """The subject of the request's token `auth`, '' with authentication off: the `actor`
    a receipt names, and the caller a request match (`recorded`) is made for."""
    return str(getattr(auth, "subject", "") or "")


async def recorded(
    org: str, namespace: str, request_id: str, items: Sequence[tuple[str, str]]
) -> set[tuple[str, str]]:
    """The `(kind, key)` pairs among `items` that the read record holds now in the
    namespace, written within the last day under `request_id` for the caller's own
    subject: another caller's request id matches nothing. With read receipts off it
    reads nothing and matches nothing. A failed read raises."""
    if not settings.read_receipts_enabled or not items:
        return set()
    caller = _caller_subject(auth_context.current_auth())
    return await store.request_items(org, namespace, request_id, caller, items)


def _principal_recorded(auth: AuthInfo | None) -> bool:
    """Whether the receipts a request writes record its principal: they name its subject,
    the bot behind it, the person it reads for and its audience (`_principal`) and no
    other party, so they tell its reads from another caller's only when no other party
    stands behind it (the cases below)."""
    from server.auth import agents, answer_tokens, unmapped_person
    from server.observability.genai import admitted_identity

    # A trusted caller naming an unmapped person reads for them, whichever user it names:
    # its receipts name that person (`_person`).
    if unmapped_person.person():
        return False
    # The transports record a request that names no user as the token's subject; one that
    # names another user files its receipts under that user (`_read_as`).
    named_user = named(admitted_identity().get("user_id"))
    if auth is None:
        return named_user is None
    # A delegation token (`act`) and a strict acting-for call (the bot is the bearer)
    # name the person as their creator and the bot that reads for them. Any other creator
    # is a party the receipts do not name.
    reads_for_creator = auth.creator == auth.subject and (auth.act or agents.bot_is_bearer(auth))
    unnamed_creator = auth.creator and not reads_for_creator
    # A bearer acting for another subject is a party they do not name, unless it is the
    # bot that reads for that subject.
    unnamed_bearer = auth.impersonated_by and not agents.bot_is_bearer(auth)
    # The assistant's per-answer token keeps its caller's subject, bot and person, even
    # when minted from a delegation token: its receipts would file the assistant's reads
    # as the caller's own. An end user's agent and a token that reads as an end user or
    # under a read scope read for that end user.
    return named_user in (None, auth.subject) and not (
        answer_tokens.is_answer_token(auth)
        or unnamed_creator
        or unnamed_bearer
        or auth.agent_principal
        or auth.read_user_id
        or auth.read_scope
    )


def card_reads_readable() -> bool:
    """Whether this request may read its principal set's card reads (`card_reads`): read
    receipts are on and its receipts tell it from another caller's (`_principal_recorded`),
    as each counted read's do."""
    return settings.read_receipts_enabled and _principal_recorded(auth_context.current_auth())


async def card_reads(
    org: str, cards: Sequence[tuple[str, str]], *, days: int
) -> dict[tuple[str, str], int]:
    """How often the caller's own principal set read each of `cards`, `(namespace,
    receipt key)`, from its start in `org` in the last `days` days: its receipts of kind
    `catalog_card`, filed for no end user, that name the subject, bot, person and
    audience this request's own receipts name (`_principal`), so a bot's reads for one
    person or audience never move the order it serves another, nor the person's own.
    When `card_reads_readable` is false nothing is read and every count is 0 ({}). A
    failed read raises."""
    from server.auth import reach

    if not cards or not card_reads_readable():
        return {}
    principal = _principal(auth_context.current_auth(), reach.current())
    return await store.card_reads(
        org,
        cards,
        kind=CATALOG_CARD,
        actor=principal.actor,
        bot=principal.bot,
        person=principal.person,
        audience=principal.audience,
        days=days,
    )


# ------------------------------------------------------------- catch-up positions


async def catch_up_watermark(org: str, namespace: str, item_key: str) -> int:
    """The caller's newest catch-up position for the scope `item_key` in the code
    namespace, 0 for none, for one older than the receipt retention
    (`retention_read_receipts_days`), and with read receipts off. Read with sequential
    consistency: a "mark as caught up, then reload" lands on any replica and must see the
    position it just kept. A failed read raises."""
    if not settings.read_receipts_enabled:
        return 0
    with own_write_reads():
        return await store.cursor_watermark(
            org, namespace, CODE_CATCH_UP, item_key, _caller_subject(auth_context.current_auth())
        )


# Why the answer did not confirm a catch-up position.
NotConfirmed = Literal["", "receipts_off", "replicas_behind", "already_past", "write_failed"]


async def note_catch_up(
    input: Any, org: str, namespace: str, item_key: str, watermark: int, *, past_kept: bool
) -> tuple[bool, NotConfirmed]:
    """Keep `watermark` as the caller's catch-up position for the scope `item_key` in the
    code namespace: one receipt row, its `actor` the token's subject (the column user
    erasure matches) and its run `-`, so no run's reads list it. The insert is waited on,
    never queued with the read batch, which can drop rows under load: a caller told the
    position is kept reads it back next. A position not past the kept one is not written
    (`already_past`), since the read takes the highest; `past_kept` says the caller listed
    from the kept position, so its newest is past it without a read. (confirmed, why not):
    `receipts_off`, `replicas_behind`, `already_past` or `write_failed`."""
    if not settings.read_receipts_enabled:
        return False, "receipts_off"
    if not _replicas_can_erase():
        return False, "replicas_behind"
    try:
        if not past_kept and await catch_up_watermark(org, namespace, item_key) >= watermark:
            return False, "already_past"
        reader = dataclasses.replace(receipt_reader(input), org=org, run_id="", as_of_ns=0)
        item = Item(CODE_CATCH_UP, namespace, item_key)
        await store.insert_cursor(store.build_rows(reader, [(item, Noted(version=watermark))]))
    except Exception as e:  # noqa: BLE001 — the list is served; an insert whose acknowledgement was lost may still have kept the position
        degradations.partial("code_catch_up", "cursor_write_failed", e)
        log.warning(
            "catch-up position of %s not confirmed; a write that was sent may have kept it "
            "(non-fatal): %s",
            namespace,
            e,
        )
        return False, "write_failed"
    return True, ""


def receipt_reader(input: Any) -> store.Reader:
    """Who read and for whom, from the request: its principal set (`_principal`: the
    token's subject, the bot behind the call, the person it read for and the audience its
    answer was served for), the token's id, the agent the read counts as, the user and
    session it read as (`_read_as`), the run, the op the caller invoked and the consumer
    the request named. Called on the request's own context, where its reach is bound."""
    from server.auth import reach
    from server.auth.context import current_auth
    from server.core.logging_config import request_id_var
    from server.observability.genai import admitted_identity, current_operation
    from server.observability.run_context import RUN_ID_NAMES_RUN_READ, ledger_run_for

    auth = current_auth()
    operation = current_operation()
    principal = _principal(auth, reach.current())
    # The request's own reader, under private work too: private work keeps a read out of
    # logs, spans and metrics, not out of its receipt, which goes to the private store.
    named_to_transport = admitted_identity()
    user_id, session_id = _read_as(input, principal.actor, named_to_transport)
    # A token's claim can hold a lone surrogate (a request that names its run, agent,
    # user or session with one is refused by the transports): an insert cannot encode
    # one, and fails with every row it carries.
    return store.Reader(
        org=str(input.org),
        operation=operation,
        request_id=request_id_var.get() or "",
        # The run the op ledger and the exposure ledger file this request under, so
        # the three join on it: the request's own `run_id`, else the run bound to it. An
        # op whose `run_id` names the run it reads (`RUN_ID_NAMES_RUN_READ`) is the
        # exception: its receipts take the run bound to the request, and its op ledger
        # row names the run read.
        run_id=as_valid_unicode(
            ledger_run_for(
                None if operation in RUN_ID_NAMES_RUN_READ else getattr(input, "run_id", None)
            )
        ),
        actor=principal.actor,
        token_id=str(getattr(auth, "token_id", "") or ""),
        agent=as_valid_unicode(reader(input) or named(named_to_transport.get("agent")) or ""),
        user_id=as_valid_unicode(user_id),
        session_id=as_valid_unicode(session_id),
        # The client's name, never the subject-class fallback, so "named none" is one
        # value. A token's claim binds it; otherwise it is the request's own word.
        consumer=as_valid_unicode(recall_credit.current_named_consumer()),
        bot=principal.bot,
        person=principal.person,
        audience=principal.audience,
    )


class _Principal(NamedTuple):
    """The parties a receipt names (`receipt_reader`), which the usage prior matches
    whole (`card_reads`): one value for both, so a query reads what a receipt of the same
    call writes."""

    actor: str
    bot: str
    person: str
    audience: tuple[str, ...]


def _principal(auth: AuthInfo | None, bound: Reach | None) -> _Principal:
    """The principal set a request reads as: its token's subject ('' with authentication
    off), the bot behind the call (`agents.bot_of`, the bot its ledger row and its quota
    name), the person it reads for (`_person`) and the audience its answer is served for
    (`_audience`)."""
    from server.auth import agents

    return _Principal(
        actor=_caller_subject(auth),
        bot=as_valid_unicode(agents.bot_of(auth)),
        person=as_valid_unicode(_person(auth, bound)),
        audience=_audience(bound),
    )


def _person(auth: AuthInfo | None, bound: Reach | None) -> str:
    """The person a read was made for: the unmapped person a trusted caller named; else
    the bound reach's, which is the token's own person, a delegation's or the one a
    trusted caller acts for, and '' for a service account reading as itself; else, where
    no reach is bound, the same person read from the token (`reach.person_of`); '' with
    no token."""
    from server.auth import reach, unmapped_person

    if unmapped := unmapped_person.person():
        return unmapped
    if bound is not None:
        return bound.person
    return reach.person_of(auth) if auth is not None else ""


def _audience(bound: Reach | None) -> tuple[str, ...]:
    """The audience the answer was addressed to, as the one principal the ledger records
    (`Audience.wire`): a group or `everyone` as named, never its members; none for the
    caller alone or where no reach is bound."""
    wire = bound.audience.wire() if bound is not None else ""
    return (wire,) if wire else ()


def _read_as(input: Any, subject: str, named_to_transport: Mapping[str, Any]) -> tuple[str, str]:
    """The user and session a read ran as ('' is none): the input's, else the token's
    read scope, else what the request named to the transport (not every op's input has
    them: a document op's has neither).

    A read served under a narrowed token whose scope did not resolve ran as neither:
    nothing validated the user and session its request names, so they are not read, and
    the receipt names the token's subject alone. Any other failure to read the scope
    raises, and the answer has no receipt."""
    from server.core.errors import AuthInsufficientError, IdentityIncompleteError
    from server.identity.app.request_scope import request_scope

    try:
        scope = request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return "", ""
    # A transport traces a request that names no user under the token's subject. That is
    # `actor` on the receipt: a read made as no end user says so. A request that names
    # the token's own subject as its user, on an op whose input has no `user_id`, is
    # filed under `-` too: the two are one string when the receipt is built.
    traced_user = named(named_to_transport.get("user_id"))
    user_id = (
        named(getattr(input, "user_id", None))
        or scope.user_id
        or (traced_user if traced_user != subject else None)
    )
    session_id = (
        named(getattr(input, "session_id", None))
        or scope.session_id
        or named(named_to_transport.get("session_id"))
    )
    return user_id or "", session_id or ""


# ------------------------------------------------- what each op's answer carried

# The search planes whose hit is a stored memory row; a chunk is a passage of one.
_ROW_SOURCES = frozenset({"fact", "anchor"})
_PASSAGE_SOURCE = "chunk"


def _field(hit: Any) -> Callable[[str], Any]:
    """A reader of a hit's fields, for a hit object and a wire hit dict alike."""
    return hit.get if isinstance(hit, dict) else lambda name: getattr(hit, name, None)


def hit_item(hit: Any, namespace: str) -> Item | None:
    """The stored row a search hit is, at the version the hit carries (none when the hit
    carries none); a chunk hit is its parent row at version 0 (the read held the passage,
    not the row). None for a hit of another plane (a summary, a record, a computed row):
    it is no stored memory row. `hit` is the search's own model: a dumped hit has lost
    its private field `_row_version`."""
    get = _field(hit)
    source = str(get("source") or "fact")
    if source == _PASSAGE_SOURCE:
        if not get("parent_memory_key"):
            return None
        return Item(MEMORY, *hit_row(hit, namespace), 0)
    if source not in _ROW_SOURCES or not get("memory_key"):
        return None
    # `_row_version` is the stored row the answer's text came from, when that is
    # not the hit's own: a tier row, a governed definition's shared copy, a whole body
    # read after the search.
    version = int(get("_row_version") or get("version") or 0)
    return Item(MEMORY, *hit_row(hit, namespace), version or None)


def cited_versions(keys: Sequence[str], hits: Iterable[Any], namespace: str) -> list[str]:
    """For each of `keys`, the memory keys an answer cites, the version the answer's
    receipt records for that row, as decimal text: that of the first hit `hit_item`
    reads as a row of `namespace` (or of its derived shadow, which the answer names
    `namespace`) under the key with a version. "0" for a key with no such hit: one cited
    from a passage of its row, or from a hit of another namespace. `hits` are the
    search's own models, as for `hit_item`."""
    versions: dict[str, int] = {}
    for hit in hits:
        item = hit_item(hit, namespace)
        if item is not None and target_of(item.namespace) == namespace and item.version:
            versions.setdefault(item.key, item.version)
    return [str(versions.get(key, 0)) for key in keys]


def other_claims(guidance: Any, namespace: str) -> list[Item]:
    """The other definitions the dispute mark in a hit's or a listed row's `guidance`
    carries, as rows of that row's `namespace`, each at the version the mark names: an
    answer that serves the guidance serves their text."""
    detail = _field(guidance)("definition_dispute") if guidance else None
    if not detail:
        return []
    others = [_field(other) for other in _field(detail)("others") or []]
    return [
        Item(MEMORY, namespace, str(get("memory_key")), int(get("version") or 0)) for get in others
    ]


def _hit_items(hits: Iterable[Any], namespace: str) -> list[Item]:
    items: list[Item] = []
    for hit in hits:
        if (item := hit_item(hit, namespace)) is not None:
            items.append(item)
        items.extend(other_claims(_field(hit)("use_guidance"), named_row(hit, namespace)[0]))
    return items


def document_item(hit: Any, namespace: str) -> Item | None:
    """The document chunk a knowledge hit is, at the revision the hit carries, under the
    namespace that holds the document (`namespace` for a hit that names none). None for
    a hit with no address."""
    get = _field(hit)
    uri, idx = get("source_uri"), get("chunk_idx")
    holder = str(get("namespace") or namespace)
    if not uri or not holder:
        return None
    return Item(
        DOCUMENT, holder, str(uri), int(get("revision") or 0), -1 if idx is None else int(idx)
    )


def _document_items(hits: Iterable[Any], namespace: str) -> list[Item]:
    return [item for hit in hits if (item := document_item(hit, namespace)) is not None]


def _documents_and_copies(hits: Iterable[Any], namespace: str) -> list[Item]:
    """The document chunks `hits` are, each followed by the copies it lists in its
    `alternates`, at the chunk and revision each names: the answer names a copy's
    passage and serves its text, the same or its replacement, and `exclude` takes the
    copy as read."""
    return _document_items(
        (each for hit in hits for each in (hit, *(_field(hit)("alternates") or ()))), namespace
    )


def search_items(input: Any, out: Any) -> list[Item]:
    """memory.search: the hits the answer returns, its taken-up hits and the caller's
    private notes with them, each under the namespace that holds it."""
    return _hit_items(served_hits(out), input.namespace)


def ask_items(input: Any, out: Any) -> list[Item]:
    """memory.ask: the hits the answer returns, and the document passages of the block
    the model was given (`_knowledge_passages`): none for an answer no model made."""
    return search_items(input, out) + _document_items(out._knowledge_passages, input.namespace)


def brief_items(input: Any, out: Any) -> list[Item]:
    """memory.brief: the hits its evidence was made from, and the document passages its
    ask gave the model. Its evidence carries no dispute mark, so the other claims of one
    are no item of it."""
    hits = out._evidence_hits
    return [
        item for hit in hits if (item := hit_item(hit, input.namespace)) is not None
    ] + _document_items(out._knowledge_passages, input.namespace)


def search_query_items(input: Any, out: Any) -> list[Item]:
    """search.query: the hits its memory and knowledge sections kept, the caller's private
    notes beside the memory hits, and the copies the document hits list. The memory hits
    are the search's models (`_memory_hits`, one per row of the section in its order), not
    the section's dumped rows, as many as the section holds: a reply cut to its budget
    holds fewer (`_kept_view`). So are the notes (`_private_hits`)."""
    memory = out.memory or {}
    rows, notes = memory.get("results") or [], memory.get("private_results") or []
    knowledge = [h for h in (out.knowledge or {}).get("results") or [] if isinstance(h, dict)]
    hits = [*out._memory_hits[: len(rows)], *out._private_hits[: len(notes)]]
    return _hit_items(hits, input.namespace) + _documents_and_copies(knowledge, input.namespace)


def pack_items(input: Any, out: Any) -> list[Item]:
    """context.pack: the rows its `rendered` answer prints (`_served_items`): one a search
    hit was printed from at that hit's version, any other by its key. With them, the
    other definitions carried by the guidance the pack lists for those rows, and the
    document passages its knowledge and stack sections print."""
    return list(out._served_items)


def knowledge_items(input: Any, out: Any) -> list[Item]:
    """knowledge.search: the chunks the answer returns, and the copies they list."""
    return _documents_and_copies(out.results, input.namespace)


def _stored_item(kind: str, doc: ReceiptedDocument) -> Item:
    return Item(kind, doc.namespace, doc.source_uri, doc.revision, source_id=doc.source_id)


def source_copy_item(copy: ReceiptedDocument) -> Item:
    """A source's copy a fetch served, where its mirror stores it."""
    return _stored_item(SOURCE_COPY, copy)


def knowledge_get_items(input: Any, out: Any) -> list[Item] | None:
    """knowledge.get: the source's copy the answer serves (`_source_copy`); None for a
    namespace's own document or a card, which the handler notes. A read of several
    documents (`items`): each item it serves, as such a read names it, its own document at
    its revision; never a deferred item, which the call may have read and noted, nor an
    entity record, which is no document."""
    if input.items is None:
        copy = out._source_copy
        return None if copy is None else [source_copy_item(copy)]
    return [
        _fetched_item(item)
        for item in out.items or ()
        if item.found and not item.deferred and parse_entity(item.source_uri) is None
    ]


def _fetched_item(item: Any) -> Item:
    """The stored item a served `knowledge.get` item names: a source's copy, a card or the
    namespace's own document."""
    if item._source_copy is not None:
        return source_copy_item(item._source_copy)
    card: Item | None = item._card
    if card is not None:
        return card
    return Item(DOCUMENT, item.namespace, item.source_uri, int(item.revision or 0))


def knowledge_list_items(input: Any, out: Any) -> list[Item]:
    """knowledge.list: each document listed, where it is stored, at its revision, with its
    source's id (`_receipt`); a row that names none, at its listed address."""
    return [
        _stored_item(
            LIST_ENTRY, row._receipt or ReceiptedDocument(row.namespace, row.source_uri, 0)
        )
        for row in out.rows
    ]


def memory_list_items(input: Any, out: Any) -> list[Item]:
    """memory.list: each entry listed, at its version, a private note under the namespace
    that holds it. A count or an unchanged poll lists none of the namespace's own."""
    listed = [(input.namespace, e) for e in out.entries]
    listed += [(out.private_namespace, e) for e in out.private_entries]
    return [Item(LIST_ENTRY, ns, e.memory_key, e.version) for ns, e in listed]


def memory_rows(keys_of: Callable[[Any, Any], Iterable[tuple[str, str]]]) -> ItemsOf:
    """The stored rows an answer names without a version, from the extractor that names
    them for the served-reads log (`served_reads`)."""

    def items(input: Any, out: Any) -> list[Item]:
        return [Item(MEMORY, namespace, key) for namespace, key in keys_of(input, out)]

    return items


def for_file_items(input: Any, out: Any) -> list[Item]:
    """memory.for_file: the rows its block prints, by key (`printed_rows`), then the
    other definitions the guidance of each hit carries: `hits` serves the guidance of
    every row, whether the block prints the row or not."""
    rows = [Item(MEMORY, namespace, key) for namespace, key in printed_rows(input, out)]
    return rows + [
        claim for hit in out.hits for claim in other_claims(hit.use_guidance, hit.namespace)
    ]


def stack_items(input: Any, out: Any) -> list[Item]:
    """memory.stack: the stored rows of its entries, by key, the other definitions the
    guidance of each entry carries, then the document passage of each knowledge entry
    (`_document`)."""
    rows = [Item(MEMORY, namespace, key) for namespace, key in stack_keys(input, out)]
    claims = [
        claim
        for e in out.entries
        for claim in other_claims(e.use_guidance, e.namespace or input.namespace)
    ]
    return rows + claims + [e._document for e in out.entries if e._document is not None]


def history_items(input: Any, out: Any) -> list[Item]:
    """memory.history: each version of the key its page lists, at that version, a
    tombstone or a withheld text included: the read held that revision. No note adds a
    hash: the history read holds no stored hash of a version."""
    return [Item(MEMORY, input.namespace, input.memory_key, row.version) for row in out.rows]


def grep_items(input: Any, out: Any) -> list[Item]:
    """knowledge.grep: each document a listed line was read from, under the namespace that
    holds it, at the revision the scan noted when it read the document's text."""
    return [Item(DOCUMENT, line.namespace, line.source_uri) for line in out.lines]


def live_query_items(input: Any, out: Any) -> list[Item]:
    """live.query: the proven-query records a refused call's rewrite offers
    (`rewrite.proven_queries`), each by key in its live source's namespace, at the
    revision the offer's read noted (`keyed_items`). Each live leg its calls ran has its
    rows (`_live_legs` on the answer), which the wrapper adds; a page read of a stored
    result ran none."""
    return keyed_items(
        (call.source.namespace, str(offered.get("memory_key") or ""))
        for call in out.calls
        if call.source is not None and isinstance(call.rewrite, Mapping)
        for offered in call.rewrite.get("proven_queries") or ()
        if isinstance(offered, Mapping)
    )


def keyed_items(pairs: Iterable[tuple[str, str]]) -> list[Item]:
    """The stored rows an answer names by (namespace, key): each at the revision a read
    of the request noted, and where none did (a row served from a stored brief, from a
    decision's record or from a write's conflict check, none of which reads a version),
    at version 0, not recorded, so the row still has its receipt (`receipts` leaves the
    unrecorded one out beside a recorded one)."""
    return [
        item
        for namespace, key in pairs
        if namespace and key
        for item in (Item(MEMORY, namespace, key), Item(MEMORY, namespace, key, 0))
    ]


def run_decision_items(runs: Iterable[Any]) -> list[Item]:
    """The decisions linked runs list (`LinkedRun.decisions`, `decision_items`)."""
    return [item for run in runs for item in decision_items(run.namespace, run.decisions)]


def decision_items(namespace: str, decisions: Iterable[Any] | None) -> list[Item]:
    """The decisions a run lists, each the row under its key in its own namespace or the
    run's (`namespace`), at the version of the head its record was read with, not recorded
    where it has none."""
    return [
        Item(MEMORY, d.namespace or namespace, d.memory_key, d.version or 0)
        for d in decisions or ()
        if d.memory_key and (d.namespace or namespace)
    ]


def timeline_items(input: Any, out: Any) -> list[Item]:
    """memory.timeline: each event's row, at the version its read noted."""
    return keyed_items((e.namespace or input.namespace, e.memory_key) for e in out.events)


def related_items(input: Any, out: Any) -> list[Item]:
    """memory.related: each related row, in the namespace read, at the version its read
    noted."""
    return keyed_items((input.namespace, hit.memory_key) for hit in out.results)


def inspect_items(input: Any, out: Any) -> list[Item]:
    """memory.inspect: the newest rows of each view, at the version each lists. The hash
    a row lists is the one memory.get serves, not the stored one a receipt holds."""
    return [
        Item(MEMORY, input.namespace, row.memory_key, row.version)
        for view in (out.own, out.others)
        for row in view.newest
        if row.memory_key
    ]


def peer_items(input: Any, out: Any) -> list[Item]:
    """memory.set, memory.pin, memory.bulk_set and memory.set_from_messages: the close rows
    each write's conflict check served as its `peers`, a dry run's included. The check reads
    no version, so none is recorded. For memory.set also the earlier notes it lists as
    `older`, at the version their read noted."""
    namespace = str(getattr(out, "namespace", "") or input.namespace)
    peers = [*getattr(out, "peers", ()), *getattr(out, "older", ())]
    peers += [p for written in getattr(out, "written", ()) for p in written.peers]
    return keyed_items((namespace, p.memory_key) for p in peers)


# The wrapper of a write that runs the conflict check: its receipts are its `peers`.
records_write_check: Final = records_receipts(
    peer_items, required_from=RECEIPT_COVERAGE_MIGRATION, writes=True
)


def resting_items(input: Any, out: Any) -> list[Item]:
    """decision.record: each document its answer names as resting on a decision the call
    changed (`resting_documents`, by title), under the namespace that holds it, at the
    revision of the row its title was read from (`note_document` in the listing)."""
    return [Item(DOCUMENT, d.namespace, d.source_uri) for d in out.resting_documents]


def pr_block_items(input: Any, out: Any) -> list[Item]:
    """decision.pr_block: each decision its block prints. A decision is read from its
    record, which holds no version of the row, so none is recorded."""
    return keyed_items((d.namespace, d.key) for d in (*out.decisions, *out.added))


async def delete_for_source(org: str, namespace: str, source_id: str, *, mark: MarkRemoved) -> None:
    """Delete the receipts of both stores that name one source's items in `namespace`,
    inside the caller's delete path: the items are copies the source derived. `mark`
    writes the audit chain's markers of each store's receipts before its delete."""
    await store.delete_for_source(org, namespace, source_id, mark=mark)


async def delete_for_addresses(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    mark: MarkRemoved,
    recalled_only: bool = False,
) -> None:
    """Delete the receipts of both stores that name a document at one of `uris` in
    `namespace`, inside the caller's delete path: a recalled document's receipt names its
    address and no source (`store.delete_for_addresses`). `mark` writes the audit chain's
    markers of each store's receipts before its delete."""
    await store.delete_for_addresses(org, namespace, uris, mark=mark, recalled_only=recalled_only)
