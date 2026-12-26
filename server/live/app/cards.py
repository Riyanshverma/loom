"""A live source's cards: the schema-card documents of its allowed tables, and the
catalogue cards of the source and its approved operations.

Schema cards (`server.live.domain.cards`) are knowledge documents in the source's
namespace, written as `LIVE_CARDS_ACTOR`, which no token writes as, and the knowledge
plane refuses every other writer at their prefix (`LIVE_CARD_LOCKED`). A cards run builds
them in steps, each in one of the process's CARDS_STEPS_AT_ONCE slots and under the
registration's own `live.cards` claim: a step reads the head again under its claim, so it
sees the latest approval or schema, and writes or retires at most CARDS_PER_STEP cards that
differ from the stored ones, by their writer, the digest of their text or a field beside
it, so a repeated or resumed run writes nothing that did not change. A run starts right
after an add, a rotate and an approval, and after a re-check whose checklist stored a
description of the tables the cards show otherwise (`schedule_refresh`), never inside the
check worker's pass. It runs in a task of its own, with an empty context: it carries
neither the caller's token nor a worker's pass. A run retires only the cards writer's
documents, each at the revision it read, so a later write of the address by any writer
stays; an applied remove retires every document under the source's prefix.

The value index of a card lists the values of the columns an admin chose, on a table whose
figures the admin attested: an Enum column's from its type, with no statement sent; any
other column's read from a bounded prefix of the table, so the list is a sample and a
value missing from it may still exist. A read that fails, runs past VALUES_S, finds more
values than `live_value_index_max_values` or a value longer than VALUE_MAX_CHARS leaves
its column out, with the reason on the card.

`LiveCards` is the catalogue's provider of live sources (`catalog.register_provider`): one
card per registration with the operations the caller's role and subject admit (`_admitted`;
under an audience that narrows the read, only those the audience may call), read in
three statements whatever the number of registrations, and an index line of each
registration and operation, which holds no probe state, once every live replica runs
`schema_cards.CATALOG_LINES_MIGRATION`. A serving registration's card reads `failed` while
one of its operations, shown to the reader or not, failed its scheduled probe
`probes.PROBE_FAILURES_FAILED` times in a row.

`write_probe` stores what a golden-parameter probe found on its operation's row, which the
card shows: the check worker's probe phase calls it, under the namespace's registration
claim.

The live plane loads no knowledge module at import time: each is imported in the
function that uses it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, Final, NamedTuple, cast

from server.auth import reach as auth_reach
from server.auth.context import current_auth
from server.core import instances, leases
from server.core.background import (
    bounded_gather,
    detached_task,
    gather_or_cancel,
    register_deferred_task,
)
from server.core.ch import set_query_tag
from server.core.ch_errors import error_code
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import (
    BackendUnavailableError,
    ChecksRequiredError,
    OverloadedError,
    QuotaExceededError,
    ValidationError,
)
from server.core.read_envelope import NextCall
from server.core.ttl_cache import MISS, TtlCache
from server.live.app import broker, checklist, column_types, registration_tiers, registrations
from server.live.app.reach import LiveReach
from server.live.domain import cards as schema_cards
from server.live.domain import checks, outcomes, probes, schema_text
from server.live.domain.cards import ColumnValues
from server.live.domain.leg_identity import PERSON_MODES
from server.live.domain.model import SYSTEM_ACTOR, Operation, SourceRow, op_mode
from server.live.store import remote_clickhouse, specs
from server.live.store.specs import ActiveOp, DueOp
from server.llm import customer
from server.memory.app.provenance import acting_as, writer_actor
from server.observability import audit
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.api.models_catalog import CatalogCard, LiveOperationView
    from server.knowledge.app.address_copies import StoredFields
    from server.knowledge.app.catalog import IndexLine
    from server.knowledge.domain.catalog_card import CardState, CardType

log = logging.getLogger(__name__)

# not a setting: the work of one cards step under its claim
CARDS_STEP_S: Final = 60.0
# not a setting: card writes and retirements in one step; the next step makes the rest
CARDS_PER_STEP: Final = 8
# not a setting: steps in one run, enough for OBJECTS_MAX cards; a longer run resumes at
# the next change
CARDS_RUN_STEPS: Final = 33
# not a setting: the value reads of one run, at most `limits.max_in_flight` at once
VALUES_S: Final = 20.0
# not a setting: the rows a value read scans at most, far below a pinned max_rows_to_read
VALUE_SCAN_ROWS: Final = 100_000
# not a setting: tries to take the live.cards claim after a change; a change missed by
# the run that holds it waits for the next change
CARDS_LEASE_TRIES: Final = 3
# not a setting: the wait between those tries, and the `retry_after_s` of a remove refused
# while the claim is held
CARDS_LEASE_WAIT_S: Final = 10.0
# not a setting: a run's waits in a row for a card owed to ClickHouse; how long a card
# takes to publish follows the delivery worker's settings, not a second knob here
OWED_WAITS: Final = 3
# not a setting: each of those waits, as long as the knowledge delivery worker's default
# idle interval (`pg_delivery_idle_interval_seconds`) without reading it, and the
# `retry_after_s` of a remove refused while a card waits to be published
OWED_WAIT_S: Final = 10.0
# not a setting: cards steps, a run's value reads among them, one process makes at once; a
# burst of schema changes queues
CARDS_STEPS_AT_ONCE: Final = 2
# not a setting: an applied remove's inline retirement of every schema card, which with
# RETIRE_WAIT_S stays under the op's client timeout
RETIRE_S: Final = 150.0
# not a setting: an applied remove's wait for the claim; the `_removing` mark's lease is
# derived from it and RETIRE_S, which together stay under `live.source.remove`'s
# `client_timeout_s`
RETIRE_WAIT_S: Final = 20.0
# not a setting: schema cards one retirement deletes at once
RETIRE_AT_ONCE: Final = 4
# not a setting: a page of the stored cards under a source's prefix; _PAGES_MAX is sized
# from it
_PAGE: Final = 500
# not a setting: its pages of _PAGE hold the cards of OBJECTS_MAX tables, with room for
# cards still waiting to be retired
_PAGES_MAX: Final = 4
# not a setting: the catalogue's spec reads are kept as long as a registration head
_OPS_TTL_S: Final = 5.0
# Each value is cut on the target one character past VALUE_MAX_CHARS, which still marks
# its column too long, so a long text column's read stays small. NULL is no value: it is
# left out after the scan's bound, so it neither joins the list nor counts towards it.
VALUES_SQL: Final = (
    "SELECT DISTINCT substringUTF8(toString(c), 1, {cut:UInt32}) AS v FROM ("
    "SELECT {col:Identifier} AS c FROM {db:Identifier}.{tbl:Identifier} "
    "LIMIT {scan:UInt32}) WHERE c IS NOT NULL LIMIT {n:UInt32}"
)

# A value read's tag on the target: the item that described the tables it reads, and its
# part, so `loom_check` holds the item's number on every check statement.
_VALUES_COMMENT: Final = {"loom_check": checks.CHECK_ITEMS["objects"].number, "part": "values"}

_STEPS = asyncio.Semaphore(CARDS_STEPS_AT_ONCE)
_Ops = dict[tuple[str, str], tuple[ActiveOp, ...]]
_Headers = dict[tuple[str, str], Mapping[str, Any]]
_OPS: TtlCache[tuple[str, frozenset[tuple[str, str, str]]], tuple[_Ops, _Headers]] = TtlCache(
    _OPS_TTL_S, name="live.card_operations", maxsize=1_000
)


class _Registration(NamedTuple):
    """A registration, the operations of its approved spec and the description the spec
    gives."""

    row: SourceRow
    operations: tuple[ActiveOp, ...]
    description: str | None


def _claim(org: str, ns: str, name: str) -> str:
    return f"live.cards/{org}/{ns}/{name}"


def _removing(org: str, ns: str, name: str) -> str:
    """The mark of an applied remove waiting for the cards claim, which a cards run yields
    to before its next step."""
    return f"live.cards.removing/{org}/{ns}/{name}"


# ---- value reads


def enum_values(column_type: str) -> tuple[str, ...] | None:
    """The values of an Enum8 or Enum16 type, also inside Nullable or LowCardinality;
    None for any other type, and for one the driver cannot parse. The labels are a table's
    data, so the parse leaves no name behind (`column_types.parse`)."""
    try:
        parsed = column_types.parse(column_type)
    except Exception:  # noqa: BLE001 — a type the driver cannot parse is read from the table
        return None
    if parsed.base_type not in ("Enum8", "Enum16"):
        return None
    return tuple(str(k) for k in parsed.type_def.keys)


def _judged(values: Sequence[str], most: int, *, sampled: bool) -> ColumnValues:
    if len(values) > most:
        return ColumnValues(reason=schema_cards.too_many(most))
    if any(len(v) > schema_cards.VALUE_MAX_CHARS for v in values):
        return ColumnValues(reason=schema_cards.TOO_LONG)
    return ColumnValues(tuple(values), sampled=sampled)


async def _read_column(client: Any, obj: str, column: str, most: int) -> ColumnValues:
    db, table = obj.split(".", 1)
    rows = await remote_clickhouse.query(
        client,
        VALUES_SQL,
        {
            "col": column,
            "db": db,
            "tbl": table,
            "cut": schema_cards.VALUE_MAX_CHARS + 1,
            "scan": VALUE_SCAN_ROWS,
            "n": most + 1,
        },
        # Counted under the principal set of the registration's own checks, as a re-check.
        settings=checklist.check_settings("values", _VALUES_COMMENT, checklist.SERVICE_PRINCIPAL),
    )
    return _judged([str(r["v"]) for r in rows], most, sampled=True)


async def read_values(row: SourceRow) -> dict[str, dict[str, ColumnValues]]:
    """{table: {column: values}} of the registration's value columns on its attested
    tables: an Enum column's from its type, any other's read from the table, at most
    `limits.max_in_flight` at once and all within VALUES_S. A column whose read had not
    ended by then reads "the read did not finish". Nothing is read with
    `live_value_index_max_values` at zero."""
    most = int(settings.live_value_index_max_values)
    if most <= 0:
        return {}
    attested = set(row.attested_objects)
    types = {
        o.object: {c.name: c.type for c in o.columns}
        for o in schema_text.objects_from_json(row.objects_json)
    }
    out: dict[str, dict[str, ColumnValues]] = {}
    reads: list[tuple[str, str]] = []
    for value_column in row.value_columns:
        obj, _, column = value_column.rpartition(".")
        column_type = types.get(obj, {}).get(column)
        if obj not in attested or column_type is None:
            continue
        if (listed := enum_values(column_type)) is not None:
            out.setdefault(obj, {})[column] = _judged(listed, most, sampled=False)
        else:
            out.setdefault(obj, {})[column] = ColumnValues(reason=schema_cards.NOT_FINISHED)
            reads.append((obj, column))
    if not reads:
        return out
    # Imported here: the engine loads the broker's runners, which a cards run needs only
    # for its value reads.
    from server.live.app.engines.clickhouse import client_for

    async def one(client: Any, obj: str, column: str) -> None:
        try:
            out[obj][column] = await _read_column(client, obj, column, most)
        except Exception as e:  # noqa: BLE001 — a failed read leaves its column out of the index
            log.info(
                "live cards %s: a value read failed: %s",
                row.source_name,
                outcomes.upstream_class(error_code(e)),
            )

    try:
        async with asyncio.timeout(VALUES_S), client_for(row, row.host) as client:
            await bounded_gather(row.limits.max_in_flight, (one(client, o, c) for o, c in reads))
    except TimeoutError:
        log.info("live cards %s: value reads cut at %.0f s", row.source_name, VALUES_S)
    except Exception as e:  # noqa: BLE001 — an unreachable target leaves every read column out
        log.info("live cards %s: no value read: %s", row.source_name, type(e).__name__)
    return out


# ---- writing and retiring schema cards


@dataclass(frozen=True, slots=True)
class CardsRefresh:
    written: int
    retired: int
    # The addresses whose write the knowledge plane refused, such as a card in which the
    # deployment's secret policy (`knowledge_secret_policy_default`, when set to `refuse`)
    # finds a credential: the stored card, if any, stays as it is.
    refused: tuple[str, ...]
    # Changes left past the step's limit: the next step makes them.
    more: bool


async def _stored(org: str, ns: str, prefix: str) -> dict[str, StoredFields]:
    """The live documents under `prefix`, by address, whoever wrote them, each with the
    fields a write sets beside its text: at most _PAGES_MAX pages; a prefix holding more
    is retired over later runs. Read from ClickHouse: `_owed` says whether a card is
    missing from them."""
    from server.knowledge.app import address_copies

    found: dict[str, StoredFields] = {}
    after = ""
    for _ in range(_PAGES_MAX):
        page = await address_copies.fields_page(org, ns, prefix, after, _PAGE)
        found |= {c.source_uri: c for c in page}
        if len(page) < _PAGE:
            break
        after = page[-1].source_uri
    return found


async def _owed(org: str, ns: str, name: str) -> bool:
    """Whether a card write or retirement of the source still waits on its publication to
    ClickHouse under the Postgres authority (`address_copies.owed`): a page of the stored
    cards read now misses it."""
    from server.knowledge.app import address_copies
    from server.knowledge.domain.sources import LIVE_CARDS_ACTOR

    return await address_copies.owed(org, ns, schema_cards.card_prefix(name), LIVE_CARDS_ACTOR)


class Retirement(NamedTuple):
    """What retiring schema cards did, or for a dry run of a remove would do: the cards
    retired, those a legal hold kept, and those kept while the holds could not be read,
    as a delete then refuses."""

    retired: int = 0
    held: int = 0
    unread: int = 0

    @property
    def kept(self) -> int:
        return self.held + self.unread


async def _retire(
    org: str, ns: str, uri: str, requester: str = "", *, revision: int = 0
) -> Retirement:
    """Deleting the card at `uri` as the cards writer, which the lock requires, with the
    audit row the transport writes for `knowledge.delete`. The row names `requester`, who
    asked for the delete: the caller of an applied remove, which may delete a card another
    writer stored; '' in a run, which carries no caller, names the cards writer. A legal
    hold keeps the card, as do holds that cannot be read. A run names the `revision` it
    read, and a document at another one is kept, counted nowhere: a build that takes no
    cards claim, such as one an upgrade still runs, wrote the address since that read."""
    from server.core.errors import HoldsUnreadableError, LegalHoldError
    from server.core.pg_lease import PublicationPending
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app import writes
    from server.knowledge.domain.sources import LIVE_CARDS_ACTOR, LIVE_CARDS_REVIEW_ROUTE
    from server.observability import audit

    try:
        with acting_as(LIVE_CARDS_ACTOR):
            out = await writes.handle_knowledge_delete(
                KnowledgeDeleteInput(
                    org=org,
                    namespace=ns,
                    source_uri=uri,
                    # No value names a live document at revision 0, which no write numbered.
                    expected_revision=revision or None,
                ),
                review_route=LIVE_CARDS_REVIEW_ROUTE,
            )
        if out.conflict:
            log.info("live card %s kept: at another revision than the one read", uri)
            return Retirement()
        deleted = out.deleted
    except PublicationPending:  # committed; the delivery worker publishes it
        deleted = True
    except LegalHoldError:  # a hold wins; the card stays
        log.info("live card %s kept: legal hold", uri)
        return Retirement(held=1)
    except HoldsUnreadableError:
        log.info("live card %s kept: the legal holds could not be read", uri)
        return Retirement(unread=1)
    if deleted:
        await audit.emit(
            "knowledge.delete",
            org=org,
            namespace=ns,
            actor=requester or LIVE_CARDS_ACTOR,
            subject={"source_uri": uri},
        )
    return Retirement(retired=int(deleted))


async def _screen(texts: Sequence[str], screened: dict[str, str]) -> None:
    """Add to `screened` each of `texts` it lacks, as a write stores it: the screen drops
    tag characters and masks a credential (`screening.masked`), with no allow pattern, as a
    cards write takes the deployment's default policy."""
    from server.knowledge.app import screening

    if new := list(set(texts) - screened.keys()):
        screened.update(zip(new, await screening.masked_all(new), strict=True))


def _as_built(
    stored: StoredFields | None, card: schema_cards.TableCard, screened: Mapping[str, str]
) -> bool:
    """Whether the stored document is `card` as the cards writer wrote it: its writer, its
    title and description as stored (`screened`, which holds both for a stored card), its
    tags, and its metadata, whose `source_revision` is the digest of its text. An earlier
    build lets any writer change a card's fields but its text, and the card then keeps the
    cards writer as its author: that edit is written over too."""
    from server.knowledge.domain.sources import LIVE_CARDS_ACTOR, json_object

    return (
        stored is not None
        and stored.actor == LIVE_CARDS_ACTOR
        and stored.title == screened[card.title]
        and stored.description == screened[card.description]
        and stored.tags == card.tags
        and json_object(stored.metadata) == card.metadata
    )


def _wanted(
    row: SourceRow, header: Mapping[str, Any], values: Mapping[str, Mapping[str, ColumnValues]]
) -> dict[str, schema_cards.TableCard]:
    """The card of each allowed table the stored description holds, by address."""
    described = {o.object: o for o in schema_text.objects_from_json(row.objects_json)}
    overrides = schema_cards.overrides_of(header)
    attested = set(row.attested_objects)
    built = (
        schema_cards.table_card(
            namespace=row.namespace,
            source_name=row.source_name,
            source_id=row.source_id,
            obj=described[o],
            overrides=overrides.get(o),
            attested=o in attested,
            values=values.get(o, {}),
        )
        for o in row.objects
        if o in described
    )
    return {c.address: c for c in built}


async def refresh_schema_cards(
    row: SourceRow,
    header: Mapping[str, Any],
    values: Mapping[str, Mapping[str, ColumnValues]],
    *,
    limit: int,
    skip: AbstractSet[str],
    screened: dict[str, str],
) -> CardsRefresh:
    """At most `limit` card writes and retirements; the next step makes the rest. The
    cards in `skip`, refused earlier in the run, are left out, and a write the knowledge
    plane refuses now is returned in the answer's `refused`. `screened` keeps the run's
    texts as the screen stores them, so each is screened once per run. Only the cards
    writer's documents are retired, each at the revision the step read, and a retirement
    a hold or a later write refuses does not count against `limit`. No
    `pass_context.check_stop()`: a cards run belongs to no pass, and its claim's block
    ends a step whose claim is lost."""
    from server.core.pg_lease import PublicationPending
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app import writes
    from server.knowledge.domain.sources import LIVE_CARDS_ACTOR, LIVE_CARDS_REVIEW_ROUTE

    want = _wanted(row, header, values)
    have = await _stored(row.org, row.namespace, schema_cards.card_prefix(row.source_name))
    # A card with no stored document is written whatever its text: none to screen.
    compared = [c for a, c in want.items() if a in have and a not in skip]
    await _screen([t for c in compared for t in (c.title, c.description)], screened)
    changes = [
        address
        for address, card in want.items()
        if address not in skip and not _as_built(have.get(address), card, screened)
    ]
    gone = sorted(a for a, c in have.items() if a not in want and c.actor == LIVE_CARDS_ACTOR)
    step = changes[:limit]
    refused: list[str] = []
    retired = tried = 0
    for address in step:
        card = want[address]
        try:
            with acting_as(LIVE_CARDS_ACTOR), contextlib.suppress(PublicationPending):
                # No caller reads the answer, so the write runs no duplicate read.
                await writes.handle_knowledge_upsert(
                    KnowledgeUpsertInput(
                        org=row.org,
                        namespace=row.namespace,
                        source_uri=address,
                        content=card.content,
                        title=card.title,
                        description=card.description,
                        tags=list(card.tags),
                        metadata=dict(card.metadata),
                        source_class="derived",
                    ),
                    duplicate_hints=False,
                    review_route=LIVE_CARDS_REVIEW_ROUTE,
                )
        # Its text is refused, a required regression suite holds it until an admin records
        # passing results, or it is new and its org holds all the documents it may: the
        # cards after it go on, revisions of stored cards among them.
        except (ValidationError, ChecksRequiredError, QuotaExceededError) as e:
            log.warning("live card %s not written: %s", address, type(e).__name__)
            refused.append(address)
    for address in gone:
        if len(step) + retired >= limit:
            break
        one = await _retire(row.org, row.namespace, address, revision=have[address].revision)
        retired, tried = retired + one.retired, tried + 1
    return CardsRefresh(
        len(step) - len(refused),
        retired,
        tuple(refused),
        more=len(changes) > len(step) or tried < len(gone),
    )


async def retire_registration(org: str, ns: str, name: str, *, requester: str) -> Retirement:
    """Retiring every document under the source's card prefix, whoever wrote it,
    RETIRE_AT_ONCE at a time, each audited as `requester`, the admin who sent the remove.
    The prefix is the source's own, which no other writer may change: an admin's applied
    remove calls it under `retiring`, before it writes the tombstone, and for a name no
    source holds, so a card a released hold kept, or one an earlier build's remove left,
    goes with a remove sent again. An error fails the remove, which the admin sends
    again."""
    have = await _stored(org, ns, schema_cards.card_prefix(name))
    done = await bounded_gather(
        RETIRE_AT_ONCE, (_retire(org, ns, uri, requester) for uri in sorted(have))
    )
    return Retirement(
        sum(r.retired for r in done), sum(r.held for r in done), sum(r.unread for r in done)
    )


async def left_under(org: str, ns: str, name: str) -> Retirement:
    """What an applied remove would do with the documents under the source's card prefix,
    for a dry run: those it would retire, those a legal hold would keep, or all of them
    kept when the holds cannot be read, as the delete then refuses."""
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HoldsUnreadable

    have = await _stored(org, ns, schema_cards.card_prefix(name))
    if not have:
        return Retirement()
    try:
        held = len(await legal_holds.held_documents(org, ns, list(have)))
    except HoldsUnreadable:
        return Retirement(unread=len(have))
    return Retirement(retired=len(have) - held, held=held)


@contextlib.asynccontextmanager
async def retiring(org: str, ns: str, name: str) -> AsyncIterator[None]:
    """Hold the registration's cards claim for an applied remove: no cards step runs
    beside its retirement, and one that starts after it reads the tombstone. The remove
    marks itself first (`_removing`), and a cards run ends at its next step when it finds
    the mark, so the remove waits for the running step alone, never for the whole run. A
    step that keeps the claim past RETIRE_WAIT_S refuses the remove, which may be sent
    again, as does a card write or retirement still owed to ClickHouse (`_owed`): the
    retirement's page of the stored cards would miss that card, which would outlive the
    tombstone. The remove enters before it retires or writes anything, so both refusals
    are resendable on an op that is not idempotent too (`retryable`)."""
    async with (
        # A second remove of the name finds the mark held, which marks it all the same.
        leases.holding(
            _removing(org, ns, name), ttl_s=leases.claim_ttl_s(RETIRE_WAIT_S + RETIRE_S)
        ),
        leases.holding(
            _claim(org, ns, name), ttl_s=leases.claim_ttl_s(RETIRE_S), wait_s=RETIRE_WAIT_S
        ) as held,
    ):
        if not held:
            raise OverloadedError(
                "the live source's cards are being written; remove it again shortly",
                retry_after_s=int(CARDS_LEASE_WAIT_S),
                retryable=True,
            )
        if await _owed(org, ns, name):
            raise OverloadedError(
                f"a schema card of {name} is still being published; remove it again shortly",
                retry_after_s=int(OWED_WAIT_S),
                retryable=True,
            )
        yield


def publish(org: str, ns: str) -> None:
    """The namespace's catalogue index refreshed beside the caller, which does not wait: a
    failed refresh keeps the old lines, and the next change or governance pass refreshes
    again."""
    from server.knowledge.app import catalog_section

    catalog_section.start_refresh(org, ns)


# ---- the cards run


def _head_key(row: SourceRow) -> tuple[Any, ...]:
    """Fields of a registration head whose change invalidates a cards run's value sample
    and per-run refusal cache."""
    return (
        row.source_id,
        row.version,
        row.generation,
        row.active_spec,
        row.objects_json,
        row.attested_objects,
        row.value_columns,
    )


async def run_cards(org: str, ns: str, name: str) -> bool:
    """Cards steps until none is left to write, each in one of the process's
    CARDS_STEPS_AT_ONCE slots and then under its own claim: False when another process
    holds the claim, whose run builds the cards, or when an applied remove waits for it
    (`retiring`), which goes first; the run is tried again after either. The values are
    read once per registration head, so every step compares against the same sample while
    the head is unchanged and re-reads if the head changes mid-run; a card's text is
    screened once per run, and a card refused once is not tried again until the head
    changes. A step that finds a card still waiting on its publication (`_owed`) writes
    nothing: the run lets go of its slot and the claim and steps again OWED_WAIT_S later,
    up to OWED_WAITS times in a row. A run ends at a step with nothing left, at one that
    did nothing (only cards a hold keeps are left), when a card's publication outlasts
    those waits, or after CARDS_RUN_STEPS steps; the next change resumes it. A refused or
    removed registration, or one held for its environment tier, is left as it is."""
    values: dict[str, dict[str, ColumnValues]] | None = None
    last_head: tuple[Any, ...] | None = None
    refused: set[str] = set()
    screened: dict[str, str] = {}
    steps = waits = restarts = 0
    while steps < CARDS_RUN_STEPS:
        out: CardsRefresh | None = None
        async with (
            _STEPS,
            leases.holding(_claim(org, ns, name), ttl_s=leases.claim_ttl_s(CARDS_STEP_S)) as held,
        ):
            # A remove waiting for the claim takes it before this run's next step.
            if not held or await leases.any_live([_removing(org, ns, name)]):
                return False
            # Read under the claim: a step never writes from a stale head.
            row = await registrations.row(org, ns, name, fresh=True)
            if (
                row is None
                or row.deleted
                or row.check_state not in ("pending", "ready")
                or registration_tiers.held(row)
            ):
                return True
            head = _head_key(row)
            if last_head is not None and head != last_head:
                # A change committed while this run was stepping: invalidate the cached
                # value sample and refusal set so new value_columns and updated card texts
                # are picked up instead of being dropped, and give the new head its own
                # bounded step budget instead of inheriting the old head's spent steps.
                values = None
                refused.clear()
                if steps > 0:
                    if restarts < CARDS_LEASE_TRIES:
                        restarts += 1
                        steps = 0
                    else:
                        schedule_refresh(org, ns, name)
                        return True
            last_head = head
            # A page of the stored cards misses a card owed to ClickHouse, which the step
            # would write again.
            if not await _owed(org, ns, name):
                header = await specs.header(org, ns, name, row.active_spec)
                with customer.for_org(org, namespace=ns):
                    if values is None:
                        # Engine code never holds an `obo` row's signing key.
                        values = await read_values(registrations.engine_row(row))
                    out = await refresh_schema_cards(
                        row,
                        header,
                        values,
                        limit=CARDS_PER_STEP,
                        skip=refused,
                        screened=screened,
                    )
        if out is None:
            if waits == OWED_WAITS:
                log.info("live cards %s/%s: a card still waits on its publication", ns, name)
                return True
            waits += 1
            await asyncio.sleep(OWED_WAIT_S)  # the delivery worker publishes it
            continue
        refused.update(out.refused)
        steps, waits = steps + 1, 0
        finishing = (
            not out.more
            or not (out.written or out.retired or out.refused)
            or steps == CARDS_RUN_STEPS
        )
        if finishing:
            # Check the fresh head after releasing the claim: a re-add committed during
            # the last step whose refresh exhausted its lease retries while we held the
            # claim must still get a run.
            latest = await registrations.row(org, ns, name, fresh=True)
            if (
                latest is not None
                and not latest.deleted
                and latest.check_state in ("pending", "ready")
                and _head_key(latest) != last_head
            ):
                if restarts < CARDS_LEASE_TRIES:
                    restarts += 1
                    steps = 0
                    continue
                schedule_refresh(org, ns, name)
            break
    return True


async def _refresh_soon(org: str, ns: str, name: str, *, catalogue: bool) -> None:
    set_query_tag("live.cards")
    if catalogue:
        # The source's and its operations' catalogue lines come from its head and approved
        # spec, never from its schema cards: refreshed first, whatever the run then does.
        publish(org, ns)
    for tried in range(CARDS_LEASE_TRIES):
        if tried:
            await asyncio.sleep(CARDS_LEASE_WAIT_S)  # another run holds the claim and builds them
        try:
            # The try holds every claim the run takes: a step cut at its block's end raises
            # ClaimExpired there, which is logged here, never left as a task error.
            if await run_cards(org, ns, name):
                return
        except Exception as e:  # noqa: BLE001 — a failed or cut run leaves the rest to the next change
            log.warning("live cards %s/%s: the run failed: %s", ns, name, type(e).__name__)
            return


def schedule_refresh(org: str, ns: str, name: str, *, catalogue: bool = False) -> None:
    """A cards run for the registration, beside the caller, which does not wait. It runs
    with an empty context: no caller's token, request or worker pass reaches it, so a run
    a worker's re-check scheduled outlives the pass that stopped. With `catalogue`, for a
    change of the registration's id or approved spec (an add, an approval), the run first
    refreshes the namespace's catalogue index, whose lines hold nothing else of it."""
    register_deferred_task(
        detached_task(_refresh_soon(org, ns, name, catalogue=catalogue), name="live-cards")
    )


# ---- the probe write


def probe_spacing_s() -> int:
    """The least whole seconds between two probes of one operation, which the due read and
    the write both take: a pass that starts a little early still probes, and a second
    write within it finds the first."""
    return math.ceil(0.9 * settings.source_probe_interval_seconds)


async def write_probe(
    row: SourceRow, op: DueOp, outcome: probes.ProbeOutcome, *, at: datetime
) -> bool | None:
    """Store what a probe of `op` on the registration `row` found at `at`: whether its
    state or reason changed, which is audited as `live.probe`, or None when nothing was
    written. Written under the namespace's registration claim, waited for up to
    `registrations.WRITE_WAIT_S`, through the one write path; nothing is written when,
    under the claim, the registration is removed, re-added, rotated or serves another
    spec, the operation's row is not active, or another write probed it within
    `probe_spacing_s`. Raises ErasureRunningError while an erasure of the namespace runs
    or has run since the call."""
    started = int(time.time())
    org, ns, name = row.key
    op_id = op.operation.id
    async with registrations.writing(org, ns, wait_s=registrations.WRITE_WAIT_S):
        head = await registrations.row(org, ns, name, fresh=True)
        # A rotation or a re-add keeps the id and the spec, and may name another login
        # or target: the probe ran under the generation `row` holds.
        if (
            head is None
            or head.deleted
            or head.source_id != row.source_id
            or head.generation != row.generation
            or head.active_spec != op.spec_digest
        ):
            return None
        stored = await specs.op_row(org, ns, name, op.spec_digest, op_id)
        if (
            stored is None
            or stored["state"] != "active"
            or stored["deleted"]
            or (as_aware_utc(at) - as_aware_utc(stored["probed_at"])).total_seconds()
            < probe_spacing_s()
        ):
            return None
        written = specs.probe_row(stored, outcome, actor=writer_actor(SYSTEM_ACTOR), now=at)
        await registrations.write(org, ns, started, specs=[written])
    if (stored["probe_state"], stored["probe_reason"]) == (outcome.state, outcome.reason):
        return False
    log.info("live probe %s/%s/%s: %s %s", org, row.source_id, op_id, outcome.state, outcome.reason)
    await audit.emit(
        "live.probe",
        org=org,
        namespace=ns,
        actor=SYSTEM_ACTOR,
        subject={
            "source_id": row.source_id,
            "source_name": name,
            "operation": op_id,
            "spec_digest": op.spec_digest,
            "state": outcome.state,
            "reason": outcome.reason,
            "consecutive_failures": written["consecutive_failures"],
        },
    )
    return True


# ---- the catalogue cards


async def _ops_and_headers(org: str, keys: Sequence[tuple[str, str, str]]) -> tuple[_Ops, _Headers]:
    """Every key's operations and spec header, in two statements run together, kept
    _OPS_TTL_S by the keys."""
    cache_key = (org, frozenset(keys))
    if (hit := _OPS.get(cache_key, MISS)) is not MISS:
        return hit
    started = time.monotonic()
    ops, headers = await gather_or_cancel(
        specs.active_operations(org, keys), specs.headers(org, keys)
    )
    found = (cast(_Ops, ops), cast(_Headers, headers))
    _OPS.put(cache_key, found, started=started)
    return found


async def _with_specs(org: str, rows: Sequence[SourceRow]) -> list[_Registration]:
    """Each of `rows` with the operations of its approved spec and the description the
    spec gives: the two spec reads together over those rows alone, whatever their
    number."""
    if not rows:
        return []
    keys = sorted({(r.namespace, r.source_name, r.active_spec) for r in rows if r.active_spec})
    ops_by, headers = await _ops_and_headers(org, keys)
    out: list[_Registration] = []
    for row in rows:
        where = (row.namespace, row.source_name)
        description = headers.get(where, {}).get("description")
        out.append(
            _Registration(
                row,
                ops_by.get(where, ()),
                description if isinstance(description, str) else None,
            )
        )
    return out


def _example(address: str, op: Operation) -> NextCall:
    """The `live.query` call of `op` with its golden parameters, for the audience the
    request named (`reach.sent_argument`): an agent that follows it reads for that
    audience, as the card was read."""
    return NextCall(
        op="live.query",
        arguments={
            "calls": [{"op": address, "params": dict(op.golden_params)}],
            **auth_reach.sent_argument(),
        },
    )


def _op_view(row: SourceRow, active: ActiveOp) -> LiveOperationView:
    from server.knowledge.api.models_catalog import LiveOperationView, LiveParamView

    op = active.operation
    address = f"{row.namespace}/{row.source_name}/{op.id}"
    return LiveOperationView(
        id=op.id,
        address=address,
        kind=op.kind,
        title=op.title,
        description=op.description,
        params=[
            LiveParamView(
                name=p.name,
                type=p.type,
                required=p.required,
                values=list(p.values),
                max_range_s=p.max_range_s,
                pair=p.pair,
                description=p.description,
            )
            for p in op.params
        ],
        columns=[(n, t) for n, t in op.columns],
        probe_state=active.shown_state,
        probed_at=active.probed_at,
        probe_reason=active.probe_reason,
        credential_mode=op_mode(op, row),
        example=_example(address, op),
    )


def _state(row: SourceRow, ops: Sequence[ActiveOp]) -> CardState:
    """A registration's state as a catalogue card names it: a ready one serving is
    current, or failed while one of its active operations `ops`, whether or not the reader
    is shown it, failed its scheduled probe `probes.PROBE_FAILURES_FAILED` times in a row; a
    pending one unknown, and a refused or stale one, or one held for its environment tier,
    not syncing."""
    if registration_tiers.held(row):
        return "not_syncing"
    serving, _ = registrations.serving_state(row, utc_now())
    if serving != "ready":
        return "unknown" if serving == "pending" else "not_syncing"
    failed = probes.registration_failed(a.consecutive_failures for a in ops)
    return "failed" if failed else "current"


async def _admitted(
    reach: LiveReach,
    row: SourceRow,
    ops: Sequence[ActiveOp],
    seen: dict[tuple[str, tuple[str, ...]], bool],
) -> list[ActiveOp]:
    """The operations of `ops`, the registration `row`'s, whose audience admits the caller
    on its namespace, each verdict read once per namespace and audience into `seen`. A
    request narrowed to an audience is admitted to those with no audience alone and reads
    no role an operation's audience names (`LiveReach.audience_admits`); it is admitted to
    no operation that reads a person's account (`connected` or `obo`, by the operation's
    own mode, else its registration's: `model.op_mode`), nor in a namespace the live reach
    refuses or cannot verify (`LiveReach.admits`), such as a bot's working namespace in its
    delegated or strict run, which the gate admits though the audience does not read it:
    every call of these answers `skipped: audience`, `not_found` or `unavailable:
    reach_unverified` there (`broker._classify`). The card lists none of them, and so no
    catalogue hit, which is read from the card, serves one."""
    if reach.narrowed and await reach.admits(row.namespace) is not True:
        return []
    out: list[ActiveOp] = []
    for a in ops:
        if reach.narrowed and op_mode(a.operation, row) in PERSON_MODES:
            continue
        key = (row.namespace, a.operation.audience)
        if (verdict := seen.get(key)) is None:
            verdict = seen[key] = await reach.audience_admits(*key) is True
        if verdict:
            out.append(a)
    return out


async def _fleet_has_lines() -> bool:
    """Whether every live replica runs `schema_cards.CATALOG_LINES_MIGRATION`: an earlier
    build's index refresh turns each line it did not produce into a tombstone. One
    heartbeat read per `instances.FLEET_CACHE_S`. Raises while the replicas cannot be read,
    so the refresh keeps the lines it has rather than retiring them."""
    ready = await instances.fleet_state_cached(schema_cards.CATALOG_LINES_MIGRATION)
    if ready is None:
        raise BackendUnavailableError("the Loom servers' versions are not read yet")
    return ready


class LiveCards:
    """The catalogue's live sources: a card per registration, and index lines."""

    card_type: ClassVar[CardType] = "registration"

    async def cards(
        self, org: str, namespaces: Sequence[str], *, names: Collection[str] = ()
    ) -> list[CatalogCard]:
        """The card of every live registration of `namespaces`, or of each named in
        `names` when given, which the caller reads, each listing the operations its role
        and subject admit, and under an audience that narrows the read those the audience
        may call (`_admitted`): one registration read and two spec reads, whatever the
        number of registrations, and one role read per namespace and role an audience
        names, with a viewer's read per namespace under an audience that narrows the
        read."""
        from server.knowledge.api.models_catalog import (
            CatalogCard,
            LiveCardView,
            ModeView,
            RungView,
        )
        from server.live.app.sources import ad_hoc_allowed  # sources imports this module

        rows = await registrations.rows(org, namespaces)
        if names:
            wanted = set(names)
            rows = [r for r in rows if r.source_name in wanted]
        found = await _with_specs(org, rows)
        if not found:
            return []
        reach = broker.request_reach(current_auth())
        live = RungView(name="live")
        seen: dict[tuple[str, tuple[str, ...]], bool] = {}
        out: list[CatalogCard] = []
        for row, active, description in found:
            ops = await _admitted(reach, row, active, seen)
            out.append(
                CatalogCard(
                    type=self.card_type,
                    name=row.source_name,
                    namespace=row.namespace,
                    kind=f"live_{row.engine}",
                    engine="native",
                    owner="namespace",
                    state=_state(row, active),
                    description=description,
                    date_kind="event",
                    mode=ModeView(computed=live, capability_ceiling=live, terms_ceiling=live),
                    quality_tier="live",
                    live=LiveCardView(
                        source_name=row.source_name,
                        engine=row.engine,
                        active_spec=row.active_spec,
                        operations=[_op_view(row, a) for a in ops],
                        schema_cards=[
                            schema_cards.card_address(row.source_name, o) for o in row.objects
                        ],
                        ad_hoc_sql=ad_hoc_allowed(row),
                    ),
                )
            )
        return out

    async def index_lines(self, org: str, namespace: str) -> list[IndexLine]:
        """A line of each registration and one of each operation of its approved spec,
        with no audience applied: the catalogue section serves an operation's line only
        through the card that lists it for its reader. None for a namespace with no live
        registration, whatever the replicas run, and none until every live replica runs
        `schema_cards.CATALOG_LINES_MIGRATION` (`_fleet_has_lines`); the specs are read
        only then."""
        from server.knowledge.app.catalog import IndexLine
        from server.knowledge.domain.catalog_card import index_key, index_line

        rows = await registrations.rows(org, [namespace])
        if not rows or not await _fleet_has_lines():
            return []
        lines: list[IndexLine] = []
        for row, active, description in await _with_specs(org, rows):
            line = index_line(row.source_name, f"live_{row.engine}", "live", "live", description)
            lines.append(
                IndexLine("registration", row.source_name, row.source_name, line, row.source_id)
            )
            for a in active:
                op = a.operation
                lines.append(
                    IndexLine(
                        "operation",
                        index_key(row.source_name, op.id),
                        op.id,
                        schema_cards.op_line(row.namespace, row.source_name, op),
                        row.source_id,
                        op.id,
                    )
                )
        return lines
