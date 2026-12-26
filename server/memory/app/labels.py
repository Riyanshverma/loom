"""A write's label, computed on the server from what its writer read and declared
(docs/architecture/labels.md).

Every op marked `stores_content` or `ingest` computes it in its wire handler, before any
lock or retry (`label_for_write`), one entry at a time on a bulk op, where the request's
run evidence is read once for all entries (`one_call`). An ingest op declares an implicit
`labels: []`, used only when neither the request's run nor its token's run recorded a
read; a source that carries content built from Loom reads refuses an entry that declares
nothing (`source_entry_declaration`). The evidence is the request's run and the runs it
continues; for a bot, the run of its token for the write's delegator and audience, used
only when the run recorded nothing; the run the write cites (`derived_from_run`), once the
writer may cite it; the items `derived_from` names that the writer reads; and the
namespaces `labels` declares, with `@me` read as the writer's personal collection. The
pure rules (`server.memory.domain.labels.compute`) drop what every reader of the target
reaches anyway, and refuse a label that names an access mirror or more namespaces than
`write_label_max_namespaces`, and a bot's write that declares no derivation after reading
nothing, on every op.

A write whose label names a namespace is stored in its target's derived shadow
(`store_namespace`) with the label columns (`label_columns`), once every live build stores
and serves labelled rows; until then it is refused with the fleet gate's one refusal. Its
label set and removal entries are written first (`record_write`), so no row is stored
without them.

A key, a record key and a memory id have one current version across a target and its
shadow: `key_pair` and `record_pair` read the live versions under both names and split
them into the one the request is served and the rest (`server.memory.domain.labels.Pair`).
A keyed write compares against the served version alone, stores the union of its label
and the label of the version it replaces, and tombstones the rest.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from itertools import islice
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol

from server.auth import aliases, machines, namespace_labels, own_namespace, reach
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import audit_label, grant_cache, instances, label_scope, naming, pg, request_work
from server.core.background import bounded_gather, gather_or_cancel
from server.core.error_summary import error_summary
from server.core.errors import (
    BackendUnavailableError,
    DerivationPendingError,
    DerivationRequiredError,
    DerivationUnknownError,
    DerivedFromMirrorError,
    LabelTooWideError,
    LoomServerError,
    ValidationError,
)
from server.core.label_scope import (
    PERSON_ENTRY_PREFIX,
    LapseReason,
    Removal,
    RemovalRule,
    entry_namespace,
)
from server.core.logging_config import log_value
from server.core.principals import PUBLIC
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_scope
from server.memory.api.models_declassify import LabelView, LapsedEntry
from server.memory.api.models_labels import LABELS_MAX
from server.memory.app import run_reads
from server.memory.domain import labels as rules
from server.memory.domain.labels import (
    Evidence,
    LabelSet,
    Pair,
    Principal,
    Refusal,
    RowLabel,
    TargetFacts,
    WriterRule,
    is_person_entry,
)
from server.memory.domain.run_reads import READS_MAX, RunReads, ServedEntry, entry_text
from server.memory.store import label_item_sets, label_item_sets_pg, label_sets, label_sets_pg
from server.memory.store.label_sets import RemovalKey
from server.memory.store.reads import shadow_set_rows
from server.observability import metrics, run_context
from server.observability.invocation import call_transport
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from fastapi import HTTPException

    from server.auth.jwt import AuthInfo
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_labels import LabelFields
    from server.memory.store import Identity, MemoryRow
    from server.memory.store.records import ActiveRecord
    from server.operations.base import Operation

# `{fields}` in a refusal text: the fields the write's op takes besides `labels` to declare
# a derivation (`_derivation_fields`).
DERIVATION_REQUIRED_TEXT: Final = (
    "This bot write declares no derivation and its run recorded no read: send {fields} or "
    "labels ([] for content from outside Loom)."
)
# MCP lists `labels` and hides `derived_from` and `derived_from_run`.
DERIVATION_REQUIRED_MCP_TEXT: Final = (
    "This write declares no derivation and its run recorded no read: send labels naming the "
    "namespaces the content came from, or labels: [] for content from outside Loom."
)
DERIVATION_REQUIRED_READ_TEXT: Final = (
    "labels: [] declares content from outside Loom, but this writer's run read: {names}. "
    "Send {fields} or labels naming them."
)
DERIVATION_REQUIRED_READ_MCP_TEXT: Final = (
    "labels: [] declares content from outside Loom, but this writer's run read: {names}. "
    "Send labels naming them."
)
DERIVED_FROM_MIRROR_TEXT: Final = (
    "This write's label would name an access-mirrored namespace ({names}), whose items each "
    "have their own readers; a derived row cannot carry it. Write from content every reader "
    "of the target may read."
)
LABEL_TOO_WIDE_TEXT: Final = (
    "This write's label names {n} namespaces after removals, past "
    "write_label_max_namespaces ({limit}): {names}."
)
LABEL_PERSONS_TEXT: Final = (
    "This write's label names more than one person ({names}), from what its run read for "
    "them, its labels or the items it cites; write for one person at a time."
)
TOO_MANY_READS_TEXT: Final = (
    "This run's record holds more namespaces than one label can be computed from; begin a "
    "new run for this write."
)
DERIVATION_PENDING_TEXT: Final = (
    "The run reads, grants or items this write's label is computed from could not be read, "
    "so its label is unknown; nothing was stored. Retry."
)
LABEL_STATE_TEXT: Final = (
    "The label state this write needs could not be read or stored, so nothing was stored. Retry."
)
RUN_INCOMPLETE_TEXT: Final = (
    "This run, a run it continues or the run the write cites lost reads while their record "
    "could not be stored, so this write's label is unknown; nothing was stored. Write from "
    "a new run that neither continues nor cites a run that lost reads."
)
LABEL_SHADOW_TEXT: Final = (
    "labels and derived_from name namespaces, not derived shadows: name the namespace "
    "without its ~derived suffix."
)
LABEL_PERSON_TEXT: Final = (
    "A name that starts with 'user:' is a person's label entry, which only a bot's labels "
    "may declare: derived_from, and a person's labels, name namespaces. Name the namespace "
    "the content came from."
)
LABEL_ALIAS_TEXT: Final = (
    "@me in labels or derived_from names an end user's personal collection, and this "
    "writer has none: name the namespace the content came from."
)
DECLARES_DERIVATION_TEXT: Final = (
    "derived_from_complete is accepted only from a bot registered with --declares-derivation."
)
PERSONAL_AGENT_TEXT: Final = (
    "This namespace labels people's writes (label_person_writes), and this agent token sent "
    "no run and declared no derivation, so Loom cannot see what it read. Send "
    "X-Loom-Run-Id, {fields} or labels."
)
PERSONAL_AGENT_MCP_TEXT: Final = (
    "This namespace labels people's writes (label_person_writes), and this agent's session "
    "has no run and the write sent no labels, so Loom cannot see what it read. Send labels "
    "naming the namespaces the content came from, or labels: [] for content from outside Loom."
)
PERSON_ENTRY_USER_TEXT: Final = (
    "This write carries a person's entry, so its user_id is that person's."
)
DERIVED_SOURCE_TEXT: Final = (
    "This source carries content built from Loom reads: send labels or derived_from_run "
    "with each entry."
)
REACH_PLAN_UNREAD_TEXT: Final = (
    "A grant or label set that decides whether you may erase the rows another namespace "
    "holds labelled with a namespace this erasure names could not be read; no erasure was "
    "started. Send the same request again."
)
# The entries of one bulk call written alone for their label, at most; each past them is
# refused on its own. It is the most sets the Python SDK coalesces into one
# memory.bulk_set, so no coalesced flush meets it: an SDK of an earlier release reads an
# entry refused here as a set that changed nothing. Those writes cost what the same sets
# sent one by one would, and an import (at most `MAX_IMPORT_ENTRIES`) never meets it
# either.
# not a setting: the bulk ops' wire contract, held to the SDK's coalescing bound
ALONE_MAX: Final = 200
ALONE_MAX_TEXT: Final = (
    "This entry is stored as a single write for its label, past the first {limit} such "
    "entries of this call: send it again in another call."
)
# The keys of one bulk call whose entries are written alone at once; the entries of one
# key are written one after another.
# not a setting: one request's share of the write path, which the pool settings size
ALONE_AT_ONCE: Final = 4
# The namespaces of `derived_from` items read at once, each one's items in one read.
# not a setting: one request's share of the read path, which the pool settings size
_ITEM_READS: Final = 8
# A refusal names at most as many namespaces as one label may, and counts the rest.
_NAMES_LISTED: Final = LABELS_MAX
# A request with no run, or a person's into a target that does not label people's writes.
_NO_READS: Final = RunReads(
    run_key="",
    begin=None,
    entries=frozenset(),
    audiences=frozenset(),
    chain=(),
    recorded=False,
    incomplete=False,
    truncated=False,
)


@dataclass(frozen=True, slots=True)
class EvidenceRef:
    """An item a write names in `derived_from`: a memory key, or a document's
    `source_uri`, in a namespace."""

    kind: Literal["memory", "knowledge"]
    namespace: str
    key: str

    @property
    def text(self) -> str:
        """The reference as the write sends it and its audit row keeps it."""
        return f"{self.kind}:{self.namespace}/{self.key}"


def parse_ref(ref: str) -> EvidenceRef:
    """`memory:<namespace>/<key>` or `knowledge:<namespace>/<source_uri>`, as
    `models_labels.DerivedRef` admits it."""
    kind, _, rest = ref.partition(":")
    namespace, _, key = rest.partition("/")
    return EvidenceRef("memory" if kind == "memory" else "knowledge", namespace, key)


class Declares(Protocol):
    """An entry that declares what it came from: `LabelFields`, or the two fields of a
    source worker's upload."""

    @property
    def labels(self) -> list[str] | None: ...

    @property
    def derived_from_run(self) -> str: ...


@dataclass(frozen=True, slots=True)
class Declared:
    """What a write declares it came from: the items it names, the run it cites, the
    namespaces it names (None when `labels` was not sent; `()` for `labels: []`),
    `derived_from_complete`, and whether its `()` is an ingest op's own (`implicit`),
    which stands only when no run of the write recorded a read."""

    derived_from: tuple[EvidenceRef, ...] = ()
    derived_from_run: str = ""
    labels: tuple[str, ...] | None = None
    complete: bool = False
    implicit: bool = False

    @classmethod
    def of(cls, input: LabelFields, refs: Iterable[EvidenceRef]) -> Declared:
        """The declaration as sent, each item once."""
        labels = None if input.labels is None else tuple(input.labels)
        items = tuple(dict.fromkeys(refs))
        return cls(items, input.derived_from_run, labels, input.derived_from_complete)

    @property
    def sent(self) -> tuple[str, ...]:
        """The items as references, which the write's audit row keeps."""
        return tuple(r.text for r in self.derived_from)

    @classmethod
    def implicit_empty(cls) -> Declared:
        """An ingest op's declaration: `labels: []` while its runs recorded no read."""
        return cls(labels=(), implicit=True)


def declares(entry: Declares) -> bool:
    """Whether `entry` sends its own `labels` or `derived_from_run`: its source's
    `derived` flag then changes nothing (`source_entry_declaration`)."""
    return entry.labels is not None or bool(entry.derived_from_run)


def source_entry_declaration(entry: Declares, *, derived: bool) -> Declared:
    """The declaration an entry a source carries in is labelled from: its own `labels` and
    `derived_from_run` when it sends either. One that sends neither takes the implicit
    `labels: []`, unless the source carries content built from Loom reads (`derived`, its
    card's flag), which refuses it (422 `derivation_required`, cause `derived_source`)."""
    if declares(entry):
        sent = None if entry.labels is None else tuple(entry.labels)
        return Declared(labels=sent, derived_from_run=entry.derived_from_run)
    if derived:
        raise DerivationRequiredError(DERIVED_SOURCE_TEXT, cause="derived_source")
    return Declared.implicit_empty()


# The run evidence and `derived_from` items the call being served has read, by what was
# read (`one_call`).
_call_reads: contextvars.ContextVar[dict[tuple[str, ...], Any] | None] = contextvars.ContextVar(
    "labels_call_reads", default=None
)


@contextmanager
def one_call() -> Iterator[None]:
    """Label a call's entries from one read of its run evidence: inside, every
    `label_for_write` shares the request run's record, the token run's, a cited run's,
    each `derived_from` item and whether the target labels people's writes, each read
    once. A cited run's record is read once per call, refused or not; a failed read is not
    kept."""
    token = _call_reads.set({})
    try:
        yield
    finally:
        _call_reads.reset(token)


async def _once[T](key: tuple[str, ...], read: Callable[[], Awaitable[T]]) -> T:
    """`read()`, once per `key` inside `one_call`; on every call outside it. A refused
    citation (`DerivationUnknownError`) depends only on the key, so it is kept and raised
    again for each later read of the key."""
    held = _call_reads.get()
    if held is None:
        return await read()
    if key not in held:
        try:
            held[key] = await read()
        except DerivationUnknownError as e:
            held[key] = e
            raise
    found = held[key]
    if isinstance(found, DerivationUnknownError):
        # A new error each time, so no traceback grows across a call's entries.
        raise DerivationUnknownError(found.message)
    kept: T = found
    return kept


@dataclass(frozen=True, slots=True)
class WriteContext:
    """The write a label is computed for: its org, target namespace and op, the request's
    authorization, its writer (None with auth off), the audience it reads for ('' for
    the caller alone), and whether it is a dry run, which stores nothing and so counts
    no refusal."""

    org: str
    target: str
    op: Operation
    auth: AuthInfo | None
    principal: Principal | None
    audience: str
    dry_run: bool = False

    @classmethod
    def current(cls, org: str, target: str, op: str, *, dry_run: bool = False) -> WriteContext:
        """The context of the bound request's write of `op` into `target`."""
        from server.auth.context import current_auth
        from server.operations.registry import OPERATIONS_BY_NAME

        auth = current_auth() if settings.auth_actually_required() else None
        bound = reach.current()
        return cls(
            org=org,
            target=target,
            op=OPERATIONS_BY_NAME[op],
            auth=auth,
            principal=run_reads.principal(auth),
            audience=bound.audience.wire() if bound is not None else "",
            dry_run=dry_run,
        )


async def label_for_write(
    ctx: WriteContext, declared: Declared, *, replaced: RowLabel | None = None
) -> LabelSet:
    """The write's label, or its refusal: 422 `label_shadow`, `label_person` or
    `label_alias` for a declaration that names a derived shadow, a person's entry as an
    item's namespace or in a person's `labels`, or `@me` without a personal collection,
    `declares_derivation_required` for `derived_from_complete` from a writer not
    registered to declare, `derivation_unknown` for a run it may not cite,
    `derived_from_mirror`, `label_too_wide` and `derivation_required`, which a bot's write
    that declares nothing after reading nothing gets on every op, as does a personal
    agent's undeclared write into a namespace that labels people's writes; 503
    `derivation_pending` when a record, label state, grant or item it needs could not be
    read, or when a person's run, a run it continues or the run it cites lost reads there.
    Last, a label that names a namespace waits for every live build to store labelled rows,
    and one that drops a namespace for every reader of the target for every build to apply
    removals: 503 `rollout_incomplete` until then. `replaced`: the label of the version the
    write revises, when that version is served to the writer, which the answer keeps
    (`labels.union`), refused `label_too_wide` as a computed label is where the union
    widens past the limit (`held_to_width`). The writer rule and kind go on the call's
    ledger row."""
    label = await _computed(ctx, declared)
    if replaced is not None:
        label = revised(replaced, label)
    request_work.note_writer(label.writer_rule, label.writer_kind)
    return label


def revised(replaced: RowLabel, label: LabelSet) -> LabelSet:
    """The label a revision of a version labelled `replaced` stores: `label` with the
    replaced version's added (`rules.union`), held to the width limit (`held_to_width`)."""
    return held_to_width(rules.union(replaced, label), replaced)


def held_to_width(label: LabelSet, *over: RowLabel) -> LabelSet:
    """`label`, built over the stored labels `over` (a union's replaced version, a
    summary's merged rows), or the 422 `label_too_wide` a computed label of its width
    answers when it widens past `write_label_max_namespaces` (`labels.widened`)."""
    limit = int(settings.write_label_max_namespaces)
    if (wide := rules.widened(label.entries, over, limit)) is not None:
        raise _refused(wide, limit)
    return label


async def _computed(ctx: WriteContext, declared: Declared) -> LabelSet:
    """`label_for_write`'s label from the write's own evidence and declarations."""
    p = ctx.principal
    if p is None:
        # Auth off: the one user reads every namespace, so no write is labelled.
        return LabelSet((), (), "person", "person", derived_from=declared.sent)
    declared = _named(ctx, declared, p.rule)
    if declared.complete and not await declares_derivation(ctx, p):
        raise ValidationError(DECLARES_DERIVATION_TEXT, reason="declares_derivation_required")
    try:
        ev, facts = await _evidence(ctx, p, declared)
    except (run_reads.RunReadsUnavailable, LabelStateUnavailable) as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    limit = int(settings.write_label_max_namespaces)
    out = rules.compute(ev, facts, p.rule, p.kind, max_namespaces=limit, family=p.family)
    if isinstance(out, Refusal):
        if out.reason == "derivation_pending":
            raise DerivationPendingError(RUN_INCOMPLETE_TEXT, run_incomplete=True)
        if out.reason == "derivation_required":
            if not out.namespaces and p.rule == "bot" and not declared.complete:
                # A bot's write that declared nothing and whose runs read nothing: the
                # call's ledger row names the rule that refused it, and the refusal of a
                # write, not of a dry run, is counted.
                request_work.note_writer(p.rule, p.kind)
                if not ctx.dry_run:
                    metrics.count_write_derivation_missing(ctx.op.name)
            raise _derivation_refused(out, _derivation_fields(ctx.op))
        raise _refused(out, limit)
    if (out.entries and not await namespace_labels.label_writes_ready()) or (
        out.reach_removed and not await namespace_labels.removals_ready()
    ):
        raise machines.rollout_refusal()
    act = p.act if p.kind == "public_client" else ""
    return dataclasses.replace(
        out, derived_from_run=declared.derived_from_run, derived_from=declared.sent, act=act
    )


def _named(ctx: WriteContext, declared: Declared, rule: WriterRule) -> Declared:
    """The declaration with `@me` read as the writer's personal collection, as the write
    paths read it (`gateway.personal_namespace`), after the refusals that need no read: a
    derived shadow, a person's entry as an item's namespace or in the `labels` of a writer
    under the person rules, and `@me` from a writer with no personal collection. A person
    entry in a bot's `labels` is read as one (`_declared_persons`)."""
    from server.auth.gateway import personal_namespace
    from server.auth.sharing import PERSONAL_ALIAS

    named = (*(declared.labels or ()), *(r.namespace for r in declared.derived_from))
    if any(naming.is_shadow(n) for n in named):
        # Before any reach check: the gate answers no on a shadow, and an item read as
        # missing would leave its namespaces out of the label.
        raise ValidationError(LABEL_SHADOW_TEXT, reason="label_shadow")
    checked = named if rule == "person" else (r.namespace for r in declared.derived_from)
    if any(map(is_person_entry, checked)):
        # An item's entry ('user:...#0') would read as a person's, not a namespace's; a
        # person's label carries no person entry, so a declared one would be lost and the
        # row served wider than asked.
        raise ValidationError(LABEL_PERSON_TEXT, reason="label_person")
    if PERSONAL_ALIAS in named:
        # Read as a literal name, `@me` would be a namespace nobody reads, and its items
        # would add nothing to the label.
        def own(n: str) -> str:
            return personal_namespace(ctx.auth, ctx.org, n)

        try:
            labels = None if declared.labels is None else tuple(map(own, declared.labels))
            refs = [
                dataclasses.replace(r, namespace=own(r.namespace)) for r in declared.derived_from
            ]
        except ValueError:
            raise ValidationError(LABEL_ALIAS_TEXT, reason="label_alias") from None
        declared = dataclasses.replace(
            declared,
            derived_from=tuple(dict.fromkeys(refs)),
            labels=None if labels is None else tuple(dict.fromkeys(labels)),
        )
    return declared


async def declares_derivation(ctx: WriteContext, p: Principal) -> bool:
    """Whether the writer is a bot registered to declare what each write derives from."""
    return await _bot_flag(ctx, p, "declares_derivation")


async def isolates_contexts(ctx: WriteContext, p: Principal) -> bool:
    """Whether the writer is a bot registered to keep its delegating persons' and
    audiences' contexts apart."""
    return await _bot_flag(ctx, p, "isolates_contexts")


async def _bot_flag(
    ctx: WriteContext, p: Principal, flag: Literal["declares_derivation", "isolates_contexts"]
) -> bool:
    """A bot writer's registered flag: by its own token's flags, or for a delegated or
    acting-for token by its bot's row, read past every write that landed; False for a
    person."""
    if p.rule != "bot":
        return False
    if not (p.act or p.impersonated_by):
        return ctx.auth is not None and bool(getattr(ctx.auth.bot_flags, flag))
    if not p.bot_name:
        return False
    row = await machines.get(p.bot_name)
    return row is not None and row["org"] == ctx.org and bool(row.get(flag))


async def item_evidence(
    ctx: WriteContext, run: RunReads, token: RunReads = _NO_READS, cited: RunReads = _NO_READS
) -> rules.ItemEvidence:
    """The per-item reads that attribute the write, from the records its label computation
    loads: `run`, the request run's chain read, which also reads the MCP session's run
    and, for a writer without a token run, the writer identity key; `token`, a bot's token
    run read, which reads its writer identity key; and `cited`, the chain read of the run
    the write cites. Every item entry under a run attributes. One under the writer
    identity key, which the statements bound to `labels_token_run_window_s`, attributes
    too, but for a bot that keeps contexts apart only when it was read for the write's
    delegator and audience (the bot's flags are read only when such an entry is there).
    The mirrors without item entries are those `run`'s and `cited`'s runs read with no item
    entry under the same run. A token run's are left out: its namespace rows outlive the
    window that bounds its writer identity's item entries, so they cannot tell a mirror an
    older build served from one whose item entries aged out, and a bot's write in no run
    names none."""
    p = ctx.principal
    key = run_reads.writer_key(p, ctx.auth)
    records = (run, token, cited)
    items = tuple(e for r in records for e in r.items)
    context: tuple[str, str] | None = None
    if (
        p is not None
        and key
        and any(e.key == key for e in items)
        and await isolates_contexts(ctx, p)
    ):
        context = (p.delegator, ctx.audience)
    return rules.item_evidence(
        items,
        run.mirror_reads | cited.mirror_reads,
        incomplete=any(r.items_incomplete for r in records),
        truncated=any(r.items_truncated for r in records),
        writer_key=key,
        context=context,
    )


async def file_under_person(ctx: WriteContext, label: LabelSet, body: MemorySetInput) -> None:
    """Make the row `body` writes the person's whose entry `label` holds: its `user_id` that
    person's login handle (`person_user`), left as it is for a label that holds none.
    Raises as `person_user` does."""
    if person := await person_user(ctx, label, body.user_id):
        body.user_id = person


async def person_user(ctx: WriteContext, label: LabelSet, requested: str) -> str:
    """The user a write of `label` stores: the person of its person entry, by their login
    handle as the directory spells it, so a user erasure under that handle reaches the row;
    '' when it holds none. Raises 422 `person_entry_user` when the request named another
    concrete user, compared in any case; an address is read as the handle the directory
    ties it to."""
    person = label.person
    if not person:
        return ""
    handle = await _stored_handle(ctx, person)
    if requested in ("", "-", "*") or requested.lower() == handle.lower():
        return handle
    if "@" in requested and (await aliases.canonical_subject(ctx.org, requested)).lower() == (
        handle.lower()
    ):
        return handle
    raise ValidationError(PERSON_ENTRY_USER_TEXT, reason="person_entry_user")


async def _stored_handle(ctx: WriteContext, person: str) -> str:
    """The login handle, as the directory stores it, of `person` (lower-cased, as a person
    entry names it): the write's audience's when it names the person, which the request's
    reach resolved already; else the account whose handle it is in any case, verified or
    not, or for an address no handle is, the person it is tied to. `person` as named when
    no account is it."""
    if rules.is_person_entry(ctx.audience) and rules.person_of(ctx.audience) == person:
        return ctx.audience.removeprefix(PERSON_ENTRY_PREFIX)
    handle = await aliases.account_handle(ctx.org, person)
    if handle is None and "@" in person:
        handle = await aliases.canonical_subject(ctx.org, person)
    return handle or person


def _derivation_fields(op: Operation) -> str:
    """The fields besides `labels` that declare a write's derivation on `op`, as a refusal
    names them: the working-memory writes take no `derived_from`."""
    if "derived_from" in op.input_model.model_fields:
        return "derived_from, derived_from_run"
    return "derived_from_run"


def _refused(out: Refusal, limit: int) -> ValidationError:
    """The 422 a refusal of the label rules answers for a label that cannot be stored: a
    mirror among what it names, or more namespaces than `limit` or more than one person.
    A derivation refusal is a write's to answer (`_derivation_refused`, or pending)."""
    named, names = _listed(out.namespaces)
    if out.reason == "derived_from_mirror":
        return DerivedFromMirrorError(
            DERIVED_FROM_MIRROR_TEXT.format(names=names), namespaces=named
        )
    if out.reason != "label_too_wide":
        raise AssertionError(f"a {out.reason} refusal is no label that cannot be stored")
    if out.cause == "persons":
        return LabelTooWideError(
            LABEL_PERSONS_TEXT.format(names=names),
            namespaces=named,
            limit=1,
            cause=out.cause,
        )
    return LabelTooWideError(
        LABEL_TOO_WIDE_TEXT.format(n=len(out.namespaces), limit=limit, names=names),
        namespaces=named,
        limit=limit,
        cause=out.cause,
    )


def _derivation_refused(out: Refusal, fields: str) -> DerivationRequiredError:
    """The 422 `derivation_required` of a write that declares no derivation where it needs
    one, naming `fields` (`_derivation_fields`) beside `labels`."""
    named, names = _listed(out.namespaces)
    if out.setting:
        return DerivationRequiredError(
            PERSONAL_AGENT_TEXT.format(fields=fields),
            setting=out.setting,
            mcp_message=PERSONAL_AGENT_MCP_TEXT,
        )
    if out.namespaces:
        return DerivationRequiredError(
            DERIVATION_REQUIRED_READ_TEXT.format(names=names, fields=fields),
            namespaces=named,
            mcp_message=DERIVATION_REQUIRED_READ_MCP_TEXT.format(names=names),
        )
    return DerivationRequiredError(
        DERIVATION_REQUIRED_TEXT.format(fields=fields), mcp_message=DERIVATION_REQUIRED_MCP_TEXT
    )


def _listed(names: Sequence[str]) -> tuple[tuple[str, ...], str]:
    """The namespaces a refusal names, at most `_NAMES_LISTED`, and its text for them,
    which counts the rest."""
    named = tuple(names[:_NAMES_LISTED])
    rest = len(names) - len(named)
    return named, ", ".join(named) + (f" and {rest} more" if rest else "")


async def _evidence(
    ctx: WriteContext, p: Principal, declared: Declared
) -> tuple[Evidence, TargetFacts]:
    """The write's evidence, and what holds for its target over the namespaces it names.
    For a person's write, whether the target labels people's writes is read first, from
    the org's cached settings (`namespace_labels.label_person_writes`). The run records,
    the items, the writer's reach on the declared namespaces and the declared person
    entries are read at once, the first failure cancelling the rest; then the label state
    of the declared namespaces and of the items' targets in one read
    (`run_reads.label_state`), and the target's facts (`target_facts`). Inside `one_call`
    the setting and the run records are read once for every entry of the call. An ingest
    op's implicit `labels: []` stands only when neither the request's run nor its token's
    run recorded a read; otherwise those reads label the write."""
    person_reads = p.rule == "person" and await _once(
        ("person_writes", ctx.org, ctx.target),
        lambda: namespace_labels.label_person_writes(ctx.org, ctx.target),
    )
    rid, cites = run_reads.request_run(), declared.derived_from_run
    # Tasks awaited together, so each result keeps its own type.
    run = asyncio.ensure_future(
        _once(
            ("run", ctx.org, rid, p.family, str(person_reads)),
            lambda: _run_reads(ctx, p, person_reads=person_reads),
        )
    )
    token = asyncio.ensure_future(
        _once(("token", ctx.org, p.token_id, ctx.audience), lambda: _token_reads(ctx, p))
    )
    cited = asyncio.ensure_future(
        _once(
            ("cited", ctx.org, cites, p.family, str(person_reads)),
            lambda: _cited_reads(ctx, p, cites, person_reads=person_reads),
        )
    )
    items = asyncio.ensure_future(_item_rows(ctx, declared.derived_from))
    reached = asyncio.ensure_future(_declared_reach(ctx, declared.labels))
    persons = asyncio.ensure_future(_declared_persons(ctx, declared.labels))
    await gather_or_cancel(run, token, cited, items, reached, persons)
    (own, present), tok, cit = run.result(), token.result(), cited.result()
    if any(r.truncated for r in (own, tok, cit)):
        raise LabelTooWideError(TOO_MANY_READS_TEXT, namespaces=(), limit=READS_MAX, cause="reads")
    rows, (read, unread) = items.result(), reached.result()
    carried = {e for row in rows for e in evidence_of(row)}
    targets = sorted({naming.target_of(str(row["namespace"])) for row in rows})
    known = await run_reads.label_state(ctx.org, [*read, *targets], also=unread)
    # A declared namespace the writer does not read adds its own entry alone.
    kept = {entry_text(ServedEntry(n, int(known[n].incarnation))) for n in unread}
    declared_entries = {entry_text(e) for e in run_reads.served_entries(known, read)} | kept
    served = run_reads.served_entries(known, targets, bot=run_reads.working_bot(p))
    item_entries = carried | {entry_text(e) for e in served}
    implicit = declared.implicit and not (own.recorded or tok.recorded)
    # A cited run's audiences are the writer's own when the run is of its family; a
    # companion writer's citation names the person alone.
    own_cited = cit.begin is not None and cit.begin.family == p.family
    ev = Evidence(
        run=tuple(sorted(own.entries)),
        run_recorded=own.recorded,
        run_present=present,
        run_incomplete=own.incomplete or cit.incomplete,
        run_audiences=tuple(sorted({*own.audiences, *(cit.audiences if own_cited else ())})),
        token_run=tuple(sorted(tok.entries)),
        token_recorded=tok.recorded,
        cited_run=tuple(sorted(cit.entries)),
        cited=bool(declared.derived_from_run),
        cited_audiences=() if own_cited else tuple(sorted(cit.audiences)),
        derived_from=tuple(sorted(item_entries)),
        derived_from_given=bool(declared.derived_from),
        declared=tuple(sorted({*declared_entries, *persons.result()})),
        labels_given=declared.labels is not None and (implicit or not declared.implicit),
        unread=tuple(sorted(kept)),
        implicit=implicit,
        request_audience=ctx.audience,
        complete=declared.complete,
    )
    evidence = (*ev.run, *ev.token_run, *ev.cited_run, *ev.derived_from, *ev.declared)
    names = {entry_namespace(e) for e in evidence if not is_person_entry(e)}
    return ev, await target_facts(ctx, names, person_reads=person_reads)


async def _run_reads(
    ctx: WriteContext, p: Principal, *, person_reads: bool
) -> tuple[RunReads, bool]:
    """The record of the request's run and the runs it continues, under the rule the
    recorder writes it by, and whether the run is the writer's: it is when its begin row
    names the writer's family, or when it is the caller's own session run whose begin row
    was lost with its reads (its incomplete marker then says so). A person's run is looked
    up only for a target that labels people's writes (`person_reads`), with its markers,
    since a run that lost reads refuses the write."""
    rid = run_reads.request_run()
    if not rid or (p.rule != "bot" and not person_reads):
        return _NO_READS, False
    session = run_context.current_session_run()
    b = await run_reads.family_of_run(ctx.org, rid)
    own = b.family == p.family if b is not None else rid == session
    if not own:
        return _NO_READS, False
    # The MCP session's run holds the writer's item reads, and so does the writer identity
    # key, which rides the token run's statement for a bot that has one; their rows join
    # the run's first statement, and only the caller's own are recorded there.
    writer = "" if _reads_token_run(p) else run_reads.writer_key(p, ctx.auth)
    extra = (rules.run_key(session) if session else "", writer)
    read = run_reads.marked_reads if person_reads else run_reads.label_reads
    return await read(ctx.org, rules.run_key(rid), chain=True, extra_keys=extra), True


async def _token_reads(ctx: WriteContext, p: Principal) -> RunReads:
    """What a bot's token read for the write's delegator and audience, and the item reads
    under its writer identity key, which join the same statement whether or not the write
    names a run."""
    if not _reads_token_run(p):
        return _NO_READS
    key = rules.token_run_key(p, ctx.audience)
    writer = (run_reads.writer_key(p, ctx.auth),)
    return await run_reads.label_reads(ctx.org, key, chain=False, extra_keys=writer)


def _reads_token_run(p: Principal) -> bool:
    """Whether a write reads its writer's token run: a bot's, with a token."""
    return p.rule == "bot" and bool(p.token_id)


async def _cited_reads(
    ctx: WriteContext, p: Principal, run_id: str, *, person_reads: bool
) -> RunReads:
    """The reads of the run the write cites, once the writer may cite it; with its markers
    for a person's write that a run's lost reads refuse (`person_reads`)."""
    if not run_id:
        return _NO_READS
    return await run_reads.cited(ctx.org, run_id, p, marked=person_reads)


async def _declared_reach(
    ctx: WriteContext, names: Sequence[str] | None
) -> tuple[list[str], list[str]]:
    """The namespaces `labels` declares that the writer reads, and those it does not. One
    it reads adds its own entry with those its default label names, as a read of it
    records; one it does not read adds its own entry alone, which the removal rules keep
    (`Evidence.unread`), so neither a refusal nor the label's width says what that
    namespace's settings or grants hold. A person entry is read apart
    (`_declared_persons`)."""
    wanted = sorted({n for n in names or () if not is_person_entry(n)})
    if not wanted:
        return [], []
    reached = await gather_or_cancel(*(_reaches(ctx.org, n) for n in wanted))
    read = [n for n, ok in zip(wanted, reached, strict=True) if ok]
    unread = [n for n, ok in zip(wanted, reached, strict=True) if not ok]
    return read, unread


async def _declared_persons(ctx: WriteContext, names: Sequence[str] | None) -> list[str]:
    """The person entries `labels` declares, each naming its person as a reader is matched
    (`_reader_entry`)."""
    return await gather_or_cancel(
        *(_reader_entry(ctx, n) for n in names or () if is_person_entry(n))
    )


async def _reader_entry(ctx: WriteContext, entry: str) -> str:
    """A declared person entry with its person by login handle, lower-cased, as a request
    reads as them (`label_scope.AdmitContext`): an address is read as the handle the
    directory ties it to, so the row it labels is served to that person. The bot part is
    kept."""
    person = rules.person_of(entry)
    if "@" not in person:
        return entry
    _, slash, bot = entry.partition("/")
    handle = await aliases.canonical_subject(ctx.org, person)
    return f"{PERSON_ENTRY_PREFIX}{handle.lower()}{slash}{bot}"


async def _item_rows(ctx: WriteContext, refs: Sequence[EvidenceRef]) -> list[Mapping[str, Any]]:
    """The namespace and label columns of the `derived_from` items the writer reads. The
    items of one namespace are read together, `_ITEM_READS` namespaces at a time, and an
    item the writer may not read is left out, as a missing one is: it contributes nothing.
    A found item contributes its namespace and the namespaces its default label names, and
    the entries its own label carries and its removals name; an item of a working
    namespace of the writer's bot contributes that default label in place of the namespace
    (`run_reads.served_entries`). Inside `one_call` the items of a namespace are read once
    for every entry of the call that cites them."""
    keys: dict[tuple[str, str], list[str]] = {}
    for r in refs:
        keys.setdefault((r.kind, r.namespace), []).append(r.key)
    read = await bounded_gather(
        _ITEM_READS,
        (
            _once(("items", ctx.org, kind, ns, *wanted), partial(_items, ctx.org, kind, ns, wanted))
            for (kind, ns), wanted in keys.items()
        ),
    )
    return [row for rows in read for row in rows]


def evidence_of(row: Any) -> tuple[str, ...]:
    """What a stored row (a mapping or an object with the label columns) passes on to a
    write built from it, beside its namespace's own entries: every entry of its label and
    the holder (`<namespace>#<incarnation>`) of every removal it carries, lapsed or not."""
    entries, removed = rules.row_label(row)
    return tuple(sorted({*entries, *map(label_scope.removal_holder, removed)}))


async def _items(
    org: str, kind: str, namespace: str, keys: list[str]
) -> Sequence[Mapping[str, Any]]:
    """The items at `keys` of one namespace as the writer reads them, by their namespace
    and label columns; none when it may not read the namespace. Raises
    `LabelStateUnavailable` when its reach on the namespace could not be verified or the
    items could not be read: an item it may have read is never left out of the label."""
    if not await _reaches(org, namespace):
        return ()
    try:
        if kind == "memory":
            import server.memory.store as memory_repo

            # The keys under any agent, user and session the request's own scope reads.
            identity = memory_repo.Identity(
                org=org, namespace=namespace, agent="*", user_id="*", session_id="*"
            )
            return await memory_repo.label_heads_by_keys(identity, keys, scope=request_scope())
        from server.knowledge.app import document_reads

        return await document_reads.readable_heads(org, namespace, keys)
    except LabelStateUnavailable:
        raise
    except Exception as e:  # an unread item refuses the write (503), never drops from its label
        raise LabelStateUnavailable("An item the write names could not be read.") from e


async def _reaches(org: str, namespace: str) -> bool:
    """Whether the writer reads `namespace`, as the request's own reach decides it. Raises
    `LabelStateUnavailable` when a refusal could not be verified: a namespace the writer
    may read is never answered as one it does not."""
    from server.auth import authz

    allowed = await authz.row_reach(org, namespace, Role.VIEWER)
    if allowed is None:
        raise LabelStateUnavailable("The writer's reach on a namespace could not be verified.")
    return allowed


async def target_facts(
    ctx: WriteContext, names: Collection[str], *, person_reads: bool = False
) -> TargetFacts:
    """What holds now for the write's target over the namespaces its evidence names: what
    the grants and label settings hold (`namespace_labels.target_grants`), a person
    writer's own personal collection, and whether the target labels people's writes
    (`person_reads`, as the caller read it)."""
    return await _target_facts(
        ctx.org, ctx.target, names, _person_writer(ctx), person_reads=person_reads
    )


def _person_writer(ctx: WriteContext) -> str:
    """The person the write's credential acts as when its writer follows the person rules
    (`own_namespace.person_behind`); '' for any other writer."""
    p = ctx.principal
    return own_namespace.person_behind(ctx.auth) if p is not None and p.rule == "person" else ""


async def _target_facts(
    org: str, target: str, names: Collection[str], person: str, *, person_reads: bool
) -> TargetFacts:
    """`target_facts` for a write into `target` by `person` ('' for a writer who is no
    person)."""
    if not names:
        return TargetFacts(target, label_person_writes=person_reads)
    g = await namespace_labels.target_grants(org, target, names)
    everyone: dict[str, RemovalRule] = {n: "everyone" for n in g.granted_everyone}
    everyone.update(dict.fromkeys(g.org_readable, "org_readable"))
    return TargetFacts(
        namespace=target,
        default_label=g.default_label,
        public_reachable=g.public_reachable,
        granted_public=g.granted_public,
        granted_everyone=everyone,
        mirrors=frozenset(n for n in names if naming.is_mirror_name(n)),
        personal_collection=await _personal_collection(org, person, names),
        label_person_writes=person_reads,
    )


async def shadow_rows_withheld(org: str, namespace: str) -> int:
    """The rows of `namespace`'s derived shadow that stay withheld from the public once
    `namespace` is granted to it: those whose label set carries items, which a read for an
    audience never admits, or names a person or a namespace the public does not reach
    then. Only the label sets the request's label scope admits, the rows its removal
    entries do not leave out and the memory rows inside its read scope are counted, so no
    row the caller cannot read is; past the label sets one read loads
    (`namespace_labels.SETS_READ_MAX`), the rest are not, and the count is a lower bound.
    Raises `LabelStateUnavailable` when the scope could not read the shadow's sets whole
    (`shadows_unread`), rather than answer a count short of them."""
    shadow = naming.shadow_of(namespace)
    label = await label_scope.scope(org, [namespace])
    if label.shadows_unread:
        raise LabelStateUnavailable()
    admitted = set(label.shadows.get(shadow, ()))
    if not admitted:
        return 0
    held = (await namespace_labels.shadow_sets(org, [shadow])).get(shadow)
    sets = [
        (s.label_set_id, s.item_set_id, {label_scope.entry_namespace(e) for e in s.entries})
        for s in (held.sets if held else ())
        if s.label_set_id in admitted
    ]
    # A set that carries items is withheld whatever it names, so only the others' grants
    # are read.
    named = set().union(*(names for _, items, names in sets if not items))
    public = label_scope.public_reach(
        label_scope.with_change(
            await namespace_labels.primitives(org, named),
            label_scope.GrantChange("grant", namespace, subject=PUBLIC),
        )
    )
    withheld = {i for i, items, names in sets if items or not names <= public}
    if not withheld:
        return 0
    # One read of the shadow, counted by label set: it binds no id, and stops at the first
    # `SETS_READ_MAX` ids, as one read of the sets does.
    rows = await shadow_set_rows(
        org, shadow, scope=request_scope(), label=label, limit=namespace_labels.SETS_READ_MAX
    )
    return sum(n for i, n in rows.items() if i in withheld)


async def label_for_copy(org: str, src: Any, target: str, writer: WriteContext | str) -> LabelSet:
    """The label of a copy of the stored row `src` into `target`, under the removal rules
    that hold for `target` now: a removal `src` carries, lapsed or not, stays in the
    copy's label or in its removals.

    A copy is labelled as its writer's write into `target` citing `src` alone. A copy a
    caller asked for (`memory.copy_to`, `memory.cross_promote`) is the caller's, its
    `WriteContext`, under its writer rules. A copy rule's copy is its owner's, the person on
    whose standing the rule runs (their subject): it is labelled as that person's
    `memory.copy_to` would be. A writer with no principal behind it, a context with none
    bound or an empty subject, labels the copy as a bot's, which names the source. Either
    way the target's facts are read as the writer's `memory.set` reads them. A person's own
    reach stands in for what it reads where the target does not label people's writes, so
    the source namespace itself stays out of a person's copy there; every other copy passes
    it on as a read of it does (`run_reads.served_entries`). What a reader of the row needs
    beside it always travels: the source's default label and everything `src` carries
    (`evidence_of`). Raises 422 `label_too_wide` or `derived_from_mirror` for a label that
    cannot be stored, 503 `derivation_pending` when the label state cannot be read, and 503
    `rollout_incomplete` until every build stores what the label needs. The writer rule and
    kind go on the call's ledger row, as `label_for_write` puts them. With auth off the one
    user reads every namespace, so no copy is labelled, as no write is."""
    if not settings.auth_actually_required():
        return LabelSet((), (), "person", "person")
    p: Principal | None = None
    person = ""
    if isinstance(writer, WriteContext):
        p, person = writer.principal, _person_writer(writer)
    elif writer:
        p = Principal(
            subject=writer,
            act="",
            impersonated_by="",
            rule="person",
            kind="person",
            family="",
            token_id="",
            delegator="",
        )
        person = writer
    by_person = p is not None and p.rule == "person"
    source = naming.target_of(str(src.namespace))
    try:
        person_reads = by_person and await namespace_labels.label_person_writes(org, target)
        shares = by_person and not person_reads
        known = await run_reads.label_state(org, [source])
        served = run_reads.served_entries(known, [source], bot=run_reads.working_bot(p))
        passed = {entry_text(e) for e in served if not (shares and e.namespace == source)}
        items = tuple(sorted({*evidence_of(src), *passed}))
        names = {entry_namespace(e) for e in items if not is_person_entry(e)}
        facts = await _target_facts(org, target, names, person, person_reads=person_reads)
    except LabelStateUnavailable as e:
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    limit = int(settings.write_label_max_namespaces)
    out = rules.compute(
        Evidence(derived_from=items, derived_from_given=True),
        facts,
        "bot" if p is None else p.rule,
        "workload" if p is None else p.kind,
        max_namespaces=limit,
        family="" if p is None else p.family,
    )
    if isinstance(out, Refusal):
        raise _refused(out, limit)
    if (out.entries and not await namespace_labels.label_writes_ready()) or (
        out.reach_removed and not await namespace_labels.removals_ready()
    ):
        raise machines.rollout_refusal()
    request_work.note_writer(out.writer_rule, out.writer_kind)
    return out


async def _personal_collection(org: str, person: str, names: Collection[str]) -> str:
    """`person`'s own personal collection among `names`; '' for none, and for no person."""
    from server.auth import sharing
    from server.auth.personal_namespace import namespace_owner
    from server.core.ch import get_client

    person = person.lower()
    if not person:
        return ""
    for n in sorted(names):
        if not sharing.is_personal(n):
            continue
        try:
            owner = await namespace_owner(get_client(), org, n)
        except Exception as e:  # an unread owner refuses the write (503), never decides a removal
            raise LabelStateUnavailable("A personal collection's owner could not be read.") from e
        if owner and owner.lower() == person:
            return n
    return ""


# --- One current version per key --------------------------------------------------------


async def key_pair(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    strong: bool = True,
    own_actor: str = "",
) -> Pair[MemoryRow]:
    """The key's live versions under its target and the target's derived shadow, split by
    the request's label scope of the target: the version it is served, and the rest.
    `own_actor`, a write's writer (`memory.update_by_id`, `memory.delete`,
    `memory.unpin`), is served its own shadow versions too."""
    import server.memory.store as memory_repo

    rows = await memory_repo.live_heads_of_key(
        identity, memory_key, scope=scope, strong=strong, own_actor=own_actor
    )
    return await split_key(identity, rows, own_actor=own_actor)


async def split_key(
    identity: Identity, rows: Sequence[MemoryRow], *, own_actor: str = ""
) -> Pair[MemoryRow]:
    """`key_pair`'s split of a key's live versions `rows` (`memory_repo.live_heads_of_key`)
    by the request's label scope of the target. The version served, a writer's own too, is
    noted for the request's audit rows that name it (`audit_label.note`)."""
    current = await label_scope.scope(identity.org, [naming.target_of(identity.namespace)])
    pair = rules.pair_of(rows, current, own_actor=own_actor, table="loom.memory")
    if pair.served is not None:
        audit_label.note(pair.served)
    return pair


async def key_pairs(
    identity: Identity, memory_keys: Sequence[str]
) -> dict[str, Pair[dict[str, Any]]]:
    """`key_pair` for many keys of one identity at once, as a bulk write reads them: each
    key's live head under the target and under its derived shadow, with its version and
    label columns alone, in one sequentially consistent read, split by the request's label
    scope of the target. A key with no live head under either name is absent."""
    import server.memory.store as memory_repo

    target = naming.target_of(identity.namespace)
    held = await memory_repo.label_heads_by_identity_keys(
        [
            (identity.org, name, identity.agent, identity.user_id, identity.session_id, key)
            for name in (target, naming.shadow_of(target))
            for key in dict.fromkeys(memory_keys)
        ]
    )
    rows: dict[str, list[dict[str, Any]]] = {}
    for key, row in held.items():
        rows.setdefault(key[5], []).append(row)
    current = await label_scope.scope(identity.org, [target])
    return {k: rules.pair_of(r, current, table="loom.memory") for k, r in rows.items()}


async def record_pair(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    identity: tuple[str, str, str] | None = None,
    ch: Any = None,
) -> Pair[ActiveRecord]:
    """The key's active records under its target and the target's derived shadow (the
    writer `identity`'s alone when given), split by the request's label scope of the
    target as `key_pair` splits a memory key's versions."""
    from server.memory.store import records as records_store

    rows = await records_store.active_records_of_key(
        org, namespace, schema_name, memory_key, identity=identity, ch=ch
    )
    current = await label_scope.scope(org, [naming.target_of(namespace)])
    return rules.pair_of(rows, current)


# The source_trace of the tombstone a keyed write or a copy leaves on its key's version
# under the other name (`supersede_other_name`).
SUPERSEDED_TRACE: Final = "superseded:label"


async def supersede_other_name(rows: Sequence[MemoryRow], op: str) -> None:
    """Tombstone `rows`, a key's live versions under the other name than the row a keyed
    write or a copy by `op` stored, with their vectors and chunks
    (`handlers.tombstone_unannounced`, `SUPERSEDED_TRACE`): the key lives on in that row,
    so nothing else derived from it goes. A failure is logged and left: the row stands,
    and reads resolve the two names by the served version."""
    if not rows:
        return
    from server.memory.app.handlers import tombstone_unannounced

    try:
        await tombstone_unannounced(rows, trace=SUPERSEDED_TRACE, op=op, superseded=True)
    except Exception as e:  # noqa: BLE001 — the stored row stands; reads resolve the pair
        log.warning("%s: a version under the other name was left: %s", op, error_summary(e))


# The label sets and removal entries this process stored or found live, so a later write
# of the same label writes neither again. Put only once both inserts were acknowledged.
# Each is keyed by its target's incarnation, which an erasure of the target moves before it
# deletes the target's label state. A removal entry counts as known only while the org's
# removal summary, as this process holds it, holds the entry live: a count that clears an
# entry moves the summary's watermark, and this process reads the summary again.
_known_sets: TtlCache[tuple[str, str, int, int], bool] = TtlCache(
    3600, name="memory.label_sets_written", maxsize=100_000
)
_known_removals: TtlCache[tuple[str, str, int, RemovalKey], bool] = TtlCache(
    3600, name="memory.label_removals_written", maxsize=100_000
)


def store_namespace(target: str, label: LabelSet) -> str:
    """Where a write of `label` into `target` is stored: the target's derived shadow when
    the label names a namespace, the target itself otherwise."""
    return naming.shadow_of(target) if label.entries else target


def label_columns(label: LabelSet) -> dict[str, Any]:
    """The label columns of a head row the write stores. A dependent row (chunks,
    embeddings) takes `label_set_id` and `reach_removed` from its head."""
    return {
        "input_namespaces": list(label.entries),
        "label_set_id": label.label_set_id,
        "reach_removed": list(label.reach_removed),
        "derived_from_run": label.derived_from_run,
    }


async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
    """Store what a row of `label` written into `target` needs before the row: its label
    set under the target's shadow and each removal entry in the target's summary, by
    waited inserts (Postgres under its authority). A row is never stored without its
    entries; an entry whose row is not stored only adds a predicate. A label set the
    shadow holds live, or a removal entry the summary holds and no count cleared, is not
    written again, and an estimate is never lowered. A label set stored or made live again,
    or whose insert failed and so may have landed, moves the org's label set watermark,
    and a removal entry stored, or held live where this process's summary lacks it, moves
    its removal watermark, so every process reads them again. Raises
    `DerivationPendingError` when the target's label state cannot be read or a write
    fails: nothing of the write is stored, and the caller retries."""
    if not label.entries and not label.reach_removed:
        return
    shadow = naming.shadow_of(target)
    keys = [label_scope.removal_parts(e) for e in label.reach_removed]
    try:
        incarnation = (await namespace_labels.facts(org, [target]))[target].incarnation
        live = await namespace_labels.live_removals(org, target) if keys else None
    except LabelStateUnavailable as e:
        raise DerivationPendingError(LABEL_STATE_TEXT) from e
    set_key = (org, shadow, incarnation, label.label_set_id)
    new_set = bool(label.entries) and _known_sets.get(set_key) is None
    held = live or frozenset()
    new_keys = [
        k
        for k in keys
        if k not in held or _known_removals.get((org, target, incarnation, k)) is None
    ]
    if not new_set and not new_keys:
        return
    writes: list[Awaitable[Any]] = [_write_removals(org, target, new_keys, actor)]
    if new_set:
        writes.append(_write_set(org, shadow, label, actor))
    # Both inserts run to their end, and what either stored is announced when the other
    # failed: the retry finds a stored set live and stores nothing, so it never announces
    # it. Every process reads the summary again at its next poll, and the sets.
    done = await asyncio.gather(*writes, return_exceptions=True)
    stored = not isinstance(done[0], BaseException)
    try:
        lacked = live is not None and any(k not in live for k in new_keys)
        if done[0] is True or (stored and lacked):
            await grant_cache.changed(org, kind=namespace_labels.REMOVALS)
        # A set insert that failed may have landed, and its retry would find the set live.
        if new_set and done[1] is not False:
            await grant_cache.changed(org, kind=namespace_labels.SETS)
            namespace_labels.drop_shadow_sets(org, shadow)
        for result in done:
            if isinstance(result, BaseException):
                raise result
    except Exception as e:  # any failure: an entry not stored stores no row, the caller retries
        raise DerivationPendingError(LABEL_STATE_TEXT) from e
    if new_set:
        _known_sets.put(set_key, True)
    for k in new_keys:
        _known_removals.put((org, target, incarnation, k), True)


async def set_stored(org: str, target: str) -> None:
    """Announce a label set that a Postgres transaction stored, or made live again, under
    `target`'s shadow with the row that carries it, or may have stored when its commit's
    answer was lost: every process reads the shadow's sets again, as after `record_write`.
    The row is stored by then, so a watermark not moved is logged, not raised."""
    try:
        await grant_cache.changed(org, kind=namespace_labels.SETS)
    except Exception as e:  # noqa: BLE001 — the row landed; the TTL bounds the sets elsewhere
        log.warning("label sets: watermark for org %s not moved: %s", log_value(org), log_value(e))
    namespace_labels.drop_shadow_sets(org, naming.shadow_of(target))


async def record_item_set(org: str, items: Collection[label_scope.ItemRef]) -> int:
    """Store the item set of `items` and answer its id (0 for none), the one a label that
    carries them names, before that label set and before any row that carries it, by a
    waited insert (Postgres under its authority). A set a whole purge retired is never
    stored again: the items go under the first generation's id no purge retired
    (`label_scope.item_set_id`), so a label that carried the retired set stays unreadable.
    No process remembers a set as stored, since a purge in any process can retire it.
    Raises `DerivationPendingError` when a read or the write fails: the caller stores
    neither, and retries; ValueError, before any read, for an item `label_scope.item_key`
    refuses; and under the Postgres authority ValidationError (422) for an item it cannot
    store (`pg.refuse_unstorable`), which no retry stores."""
    set_id = label_scope.item_set_id(items)
    if not set_id:
        return 0
    store = label_item_sets_pg if pg.enabled() else label_item_sets
    try:
        generation = 0
        while await store.retired(org, set_id):
            generation += 1
            set_id = label_scope.item_set_id(items, generation)
        await store.insert_set(org, set_id, items)
    except ValidationError:
        raise  # refused for good: a retry would send the same item
    except Exception as e:  # a set not stored names no row: the caller retries
        raise DerivationPendingError(DERIVATION_PENDING_TEXT) from e
    return set_id


async def sets_carrying(
    org: str, items: Collection[label_scope.ItemRef]
) -> dict[tuple[str, int], frozenset[label_scope.ItemRef]]:
    """(shadow, label set id) -> those of `items` its item set holds, for each live label
    set whose item set holds one: the item sets that hold one (`items_held`, through their
    item indexes), then the label sets that carry those sets, from Postgres under its
    authority. What finds the rows whose label carries one of a person's items. Raises
    what a read raises."""
    on_pg = pg.enabled()
    held = await (label_item_sets_pg if on_pg else label_item_sets).items_held(org, items)
    if not held:
        return {}
    carried = await (label_sets_pg if on_pg else label_sets).carrying(org, held)
    return {(shadow, label_set_id): held[set_id] for shadow, label_set_id, set_id in carried}


async def _write_set(org: str, shadow: str, label: LabelSet, actor: str) -> bool:
    """Store the set of `label` under `shadow` unless the shadow holds it live; whether it
    was stored or made live again, keeping what the shadow held of it but `removed`."""
    set_id, entries = label.label_set_id, label.entries
    if pg.enabled():
        return await label_sets_pg.insert_set(org, shadow, set_id, entries, actor=actor)
    held = await label_sets.stored_set(org, shadow, set_id)
    if held is not None and not held["removed"]:
        return False
    await label_sets.insert_set(org, shadow, set_id, entries, actor=actor, held=held)
    return True


async def _write_removals(org: str, target: str, keys: list[RemovalKey], actor: str) -> bool:
    """Store the entries of `keys` the summary lacks or holds cleared; whether one was. An
    entry written again keeps what the summary held of it but `cleared`."""
    if not keys:
        return False
    if pg.enabled():
        return await label_sets_pg.insert_removals(org, target, keys, actor=actor)
    held = await label_sets.removal_entries(org, target, keys)
    stale = [(k, held.get(k)) for k in keys if k not in held or held[k].cleared]
    await label_sets.insert_removals(org, target, stale, actor=actor)
    return bool(stale)


def carries_label(label: LabelSet) -> bool:
    """Whether a write of `label` stores label columns: it names an entry or drops one."""
    return bool(label.entries or label.reach_removed)


async def entry_label(
    ctx: WriteContext, declared: Declared, *, replaced: RowLabel | None = None
) -> LabelSet | ValidationError:
    """`label_for_write` for one entry of a bulk write, over the version it replaces when
    that version is served to the writer (`replaced`): its label, or the 422 that refuses
    that entry alone. A 503 (a record or label state that could not be read, a fleet still
    upgrading) refuses the whole call."""
    try:
        return await label_for_write(ctx, declared, replaced=replaced)
    except ValidationError as e:
        return e


def past_alone_max() -> ValidationError:
    """The refusal of a bulk entry to write alone (a label that names or drops a namespace,
    over its own or the version it replaces) past the first `ALONE_MAX` of its call: each
    is a single write, with its own embedding, check and inserts. It refuses that entry
    alone, before any write; the call's other entries are stored."""
    return ValidationError(
        ALONE_MAX_TEXT.format(limit=ALONE_MAX),
        reason="labelled_entries_over_limit",
        limit=ALONE_MAX,
    )


def refusal_text(e: LoomServerError) -> str:
    """The message of the refusal `e` as the request's transport words it: over MCP its
    `mcp_message` when it has one, which names only the fields MCP lists."""
    said = getattr(e, "mcp_message", "")
    if said and call_transport() == "mcp":
        return str(said)
    return str(e.to_detail().get("message") or "")


def refused_detail(e: HTTPException | LoomServerError) -> dict[str, Any]:
    """The wire detail of the 4xx `e` that refused a bulk entry, for its label or its write
    alone, with a code and a message: a Loom error's message as the request's transport
    words it (`refusal_text`), a detail that is text as the message, and the status as the
    code of a detail that names none."""
    if isinstance(e, LoomServerError):
        detail = {**e.to_detail(), "message": refusal_text(e)}
    elif isinstance(e.detail, Mapping):
        detail = dict(e.detail)
    else:
        detail = {"message": str(e.detail or "")}
    return {**detail, "code": str(detail.get("code", "")) or str(e.status_code)}


def reply_fields(label: LabelSet, *, stored: bool) -> dict[str, Any]:
    """The answer fields that say whether the write's label was computed, and the
    namespaces the label of the row it `stored` names: none when it stored no row (a merge,
    a restatement or a dry run)."""
    return {
        "label_checked": label.checked,
        "input_namespaces": list(label.names) if stored else [],
    }


def count_stored(op: str, label: LabelSet) -> None:
    """Count a stored write that rests on what it declared: one declared as content from
    outside Loom, sent (`external`) or an ingest op's own (`implicit`), or one declared
    complete; and a bot's write whose label left out what only its token run read."""
    if label.declaration in ("external", "implicit"):
        metrics.count_write_label_declared_empty(op, label.declaration)
    elif label.declaration == "complete":
        metrics.count_write_derivation_declared_complete(op)
    if label.token_run_excluded:
        metrics.count_write_token_run_excluded(op)


def audit_fields(label: LabelSet | None) -> dict[str, Any]:
    """The label fields of a write's audit row, when its wire handler computed a label:
    the writer rule and kind, whether the label was computed, the declaration it rests on,
    the run it cites, and, when there are any, the `derived_from` references it sent, the
    namespaces only a bot's token run read (`token_run_excluded`), those a declared-complete
    label leaves out (`excluded_reads`) and a public client's bot (`act`)."""
    if label is None:
        return {}
    out: dict[str, Any] = {
        "writer_rule": label.writer_rule,
        "writer_kind": label.writer_kind,
        "label_checked": label.checked,
        "declaration": label.declaration,
        "derived_from_run": label.derived_from_run,
    }
    if label.derived_from:
        out["derived_from"] = list(label.derived_from)
    if label.token_run_excluded:
        out["token_run_excluded"] = list(label.token_run_excluded)
    if label.excluded_reads:
        out["excluded_reads"] = list(label.excluded_reads)
    if label.act:
        out["act"] = label.act
    return out


# What `audit_fields` says, past the writer rule and kind, of a label computed from the
# writer's reads alone.
_FROM_READS: Final[dict[str, Any]] = {
    "label_checked": True,
    "declaration": "",
    "derived_from_run": "",
}


# The label fields of a bulk write that are its call's, not an entry's: the writer rule and
# kind, and a public client's bot.
_CALL_FIELDS: Final = ("writer_rule", "writer_kind", "act")
# The stored entries one bulk write's audit row names, at most; its `count` counts them all.
AUDITED_ENTRIES: Final = 200


def bulk_audit_fields(
    entries: Sequence[tuple[str, LabelSet]], *, most: int | None = None
) -> dict[str, Any]:
    """The label fields of a bulk write's one audit row over its stored `entries` (key,
    label): those of the call (the writer rule and kind, a public client's bot),
    `token_run_excluded` once when every entry leaves out the same namespaces of the token
    run, and by key the other fields (`audit_fields`) of each entry whose label is not
    computed from the writer's reads alone: one it declared, one that cites a run or
    items, and each whose `token_run_excluded` is not every entry's. `most`: of the first
    that many such entries alone, for a row that names no entry besides them (a source
    worker's batch). A row that names its first `AUDITED_ENTRIES` entries
    (knowledge.bulk_add, memory.bulk_set) passes those entries and no bound, so each label
    it keeps is a named entry's."""
    rows = [(key, audit_fields(label)) for key, label in entries]
    out: dict[str, Any] = {}
    for _, fields in rows:
        out.update((name, fields.pop(name)) for name in _CALL_FIELDS if name in fields)
    # The token run is the call's, but each entry's label keeps what it names of it.
    excluded = {tuple(fields.get("token_run_excluded", ())) for _, fields in rows}
    if len(excluded) == 1:
        for _, fields in rows:
            fields.pop("token_run_excluded", None)
        if shared := excluded.pop():
            out["token_run_excluded"] = list(shared)
    declared = dict(islice(((k, f) for k, f in rows if f != _FROM_READS), most))
    if declared:
        out["labels"] = declared
    return out


# --- Derived rows ------------------------------------------------------------------------


async def derivation_gated() -> bool:
    """Whether every live build carries a derived row's removals
    (`label_scope.DERIVED_LABEL_MIGRATION`); an unread fleet answers False. Read once per
    pass: before it, a row that carries removals feeds no derivation."""
    return await derivation_fleet_state() is True


async def derivation_fleet_state() -> bool | None:
    """`derivation_gated`, None for a fleet that cannot be read: for a caller that undoes
    what a derivation wrote while the gate is shut, which an unread fleet must not."""
    return await instances.fleet_state_cached(label_scope.DERIVED_LABEL_MIGRATION)


def derive_from[R: Mapping[str, Any]](worker: str, rows: Sequence[R], *, gated: bool) -> list[R]:
    """The rows of `rows` `worker` may derive from (`rules.derivable`), the rest counted in
    `loom.labels.derivation_skipped`."""
    kept, skipped = rules.derivable(rows, gated=gated)
    if skipped:
        metrics.count_labels_derivation_skipped(worker, skipped)
        log.debug(
            "%s: %d labelled or removal-carrying row(s) left out of a derivation", worker, skipped
        )
    return kept


# --- Erasure of a label namespace -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reached:
    """What an erasure of a label namespace reaches in one other namespace: its rows of a
    label set naming it, and those carrying a removal entry naming it."""

    label_set_ids: tuple[int, ...] = ()
    entries: tuple[str, ...] = ()


async def label_reached_rows(org: str, names: Sequence[str], *, before: int) -> dict[str, Reached]:
    """What an erasure of the label namespaces `names` reaches outside them and their
    shadows, which the namespace steps erase: each shadow holding a label set with an entry
    naming one of them, and each target (and its shadow) whose summary holds a removal
    entry naming one, at every incarnation below `before`, so a later erasure of a name
    still reaches rows an earlier one left. A row of namespace `n` is reached when
    `label_set_id IN sets OR hasAny(reach_removed, entries)` holds for `n`'s `Reached`."""
    shadows = [naming.shadow_of(n) for n in names]
    store = label_sets_pg if pg.enabled() else label_sets
    sets: dict[str, set[int]] = {}
    entries: dict[str, set[str]] = {}
    for shadow, set_id in await store.sets_naming(org, names, shadows, before):
        sets.setdefault(shadow, set()).add(set_id)
    for target, entry in await store.entries_naming(org, names, before):
        for n in (target, naming.shadow_of(target)):
            entries.setdefault(n, set()).add(entry)
    return {
        n: Reached(tuple(sorted(sets.get(n, ()))), tuple(sorted(entries.get(n, ()))))
        for n in sorted({*sets, *entries} - {*names, *shadows})
    }


async def reach_plan(org: str, reached: Mapping[str, Reached]) -> dict[str, Any]:
    """Which of `reached` the current request may erase, taken at request time, since a
    saga step runs with no token: every row (`"org"`) with auth off or for an org-wide
    admin; else, for each reached namespace whose target the caller administers, the label
    set ids of its rows the caller's label scope admits (0 for a target's unlabelled rows,
    a shadow's readable sets, of which the label scope loads at most
    `namespace_labels.SETS_READ_MAX`, 50,000), at most `label_removals_max` of them. A row
    the plan leaves out stays, counted as outside the erasure's scope. A retryable 503
    `grants_unread` when a target's admin check could not be read, or when the label scope
    of a target's shadow is not whole (`shadows_unread`: its sets, or the grant of a
    namespace one names, could not be read; `label_reached_rows` reaches a target only with
    its shadow): the saga keeps the plan for every run and replay, so it never leaves out a
    target or a set because a read failed."""
    from server.auth import authz
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None or authz.org_wide_admin(auth, org):
        return {"label_reach": "org"}
    plan: dict[str, list[int]] = {}
    room = settings.label_removals_max
    for target in sorted({naming.target_of(n) for n in reached}):
        if room <= 0:
            break
        administers = await authz.row_reach(org, target, Role.ADMIN)
        if administers is None:
            raise BackendUnavailableError(
                REACH_PLAN_UNREAD_TEXT, reason="grants_unread", retryable=True
            )
        if not administers:
            continue
        scope = await label_scope.scope(org, [target])
        if scope.shadows_unread:
            raise BackendUnavailableError(
                REACH_PLAN_UNREAD_TEXT, reason="grants_unread", retryable=True
            )
        for n in (target, naming.shadow_of(target)):
            if (r := reached.get(n)) is None:
                continue
            readable = {0} if n == target else set(scope.shadows.get(n, ()))
            # A row reached by a removal entry may carry any set the caller reads.
            ids = readable if r.entries else readable & set(r.label_set_ids)
            plan[n] = sorted(ids)[:room]
            room -= len(plan[n])
    return {"label_reach": plan}


# Each target's lapsed removal entries as `view_of` read them, kept for the rows of one
# answer: an answer of many rows reads each of its targets' once.
Lapses = dict[str, Mapping[str, tuple[Removal, LapseReason]]]


async def view_of(org: str, row: Any, lapses: Lapses | None = None) -> LabelView | None:
    """The label a read serves with `row` (a mapping, or an object with the label columns
    as attributes), a row the reader is served: its label namespaces, whether its label
    holds a person's entry, and its removal entries that lapsed whose namespace the reader
    holds, each with why. None for a row with neither a label entry nor a lapsed entry: no
    reader learns of a label from a row it is not served. An answer of many rows passes
    one `lapses` for them all."""
    from server.auth import authz

    get = row.get if isinstance(row, Mapping) else lambda c, d=None: getattr(row, c, d)
    entries = [str(e) for e in get("input_namespaces", ()) or ()]
    removed = sorted({str(e) for e in get("reach_removed", ()) or ()})
    if not entries and not removed:
        return None
    lapsed: list[LapsedEntry] = []
    if removed:
        target = naming.target_of(str(get("namespace", "") or ""))
        held = None if lapses is None else lapses.get(target)
        if held is None:
            try:
                held = await namespace_labels.lapses(org, target)
            except LabelStateUnavailable:
                held = {}  # nothing is shown as lapsed while the summary cannot be read
            if lapses is not None:
                lapses[target] = held
        for e in removed:
            if e not in held:
                continue
            removal, reason = held[e]
            if await authz.row_reach(org, removal.namespace, Role.VIEWER) is True:
                lapsed.append(LapsedEntry(namespace=removal.namespace, reason=reason))
    names, person = label_scope.label_names(entries)
    if not names and not person and not lapsed:
        return None
    return LabelView(namespaces=names, person_only=person, lapsed=lapsed)
