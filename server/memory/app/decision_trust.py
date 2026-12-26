"""The fields every decision row carries on every read: where it came from (`origin`), its
outcome quote with the turn it was said in (`quote`), whether its document is gone while a
person keeps it (`source_gone`), whether a person stands behind it (`confirmation`, folded
from its review records) and the words to check against the recording (`check_flags`). A
read of one decision also serves the review actions the caller may take on it
(`review_actions`, `review_refusals` with their sentences, `caller_participant`,
`caller_review`), and how to use it (`use_guidance`, `decision_guidance`): an unconfirmed
meeting or chat decision is a lead, and one whose document is gone has no source to check.
A read that serves the people fields (who decided, who owns it, when it is due, each with
its basis) reads the active records of the page's decisions, one statement per namespace.

One read round per page, never per row: the edges of the extractor's rows, the review
records of every decision, and for a quote's link the facts of the documents they cite,
side by side. A document in another namespace than the decision's serves its facts and
links only to a caller who may read that namespace; its recorded participant emails decide
only whether the caller took part, and are never served. Nothing here raises: a read that
fails leaves its fields at their defaults and names itself in `degraded`
(`decision_trust: …`).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Coroutine, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, Final, NamedTuple, TypeGuard

from pydantic import BaseModel

from server.auth import aliases as auth_aliases
from server.auth.authz import row_reach
from server.core.datetimes import as_aware_utc
from server.knowledge.app import discussion_reads
from server.knowledge.app.discussion_reads import ItemFacts
from server.memory.api.models_crud import MemoryGetByIdOutput, MemoryGetOutput
from server.memory.api.models_trust import (
    PEOPLE_SERVED,
    CheckFlagOut,
    Confirmation,
    DecisionPeopleFields,
    DecisionPeopleOptional,
    DecisionTrustOut,
    QuoteOut,
    ReviewEntry,
)
from server.memory.app import decision_gates
from server.memory.app.code_link_reads import guidance_code_states
from server.memory.app.decision_people_resolve import served_addresses
from server.memory.app.decisions import parse_record_json
from server.memory.app.event_ref_reads import guidance_event_flags
from server.memory.app.provenance import deciding_actor
from server.memory.app.use_guidance import guidance_source_states
from server.memory.domain import memory_stage, trust
from server.memory.domain.decision_people import People, PeopleAddresses, read_people
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.lineage import (
    DISCUSSION_ORIGINS,
    EXTRACTOR_AGENT,
    REMOVAL_CAUSES,
    SUPPORTING_STATES,
    LineageEdge,
    MemoryKey,
    Quote,
    own_edges,
    parse_citation,
    pick_cited,
)
from server.memory.domain.provenance import copied_of
from server.memory.domain.quote_turns import (
    flag_quote,
    precision_of,
    quote_link,
    quote_offset_text,
    section_window_text,
)
from server.memory.domain.review_copy import refusal_text
from server.memory.domain.review_state import (
    CALLER_REVIEWS,
    CallerReview,
    ReviewRecord,
    RowFacts,
    adopted,
    allowed_actions,
    derive_confirmation,
    own_reject,
    own_standing,
    unconfirmed_kind,
)
from server.memory.domain.use_guidance import DiscussionFacts, UseGuidance, guidance_for_row
from server.memory.store import MemoryRow, decision_reviews, decision_sources
from server.memory.store.reads import guidance_heads
from server.memory.store.records import active_decision_records
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from server.operations.base import Role

# The review actions a read with `with_actions` serves.
ACTION_WIRE: Final = frozenset(
    {
        "review_actions",
        "review_refusals",
        "review_refusal_text",
        "caller_participant",
        "caller_review",
    }
)
# The wire fields `trust_fields` computes; `want` names those a read serves.
TRUST_WIRE: Final = (
    frozenset(
        {
            "origin",
            "check_flags",
            "quote",
            "source_gone",
            "confirmation",
            "reviews",
            "lineage_folded",
        }
    )
    | ACTION_WIRE
)
# The people fields `trust_fields` reads from the decisions' active records, only for a read
# whose `want` names one: a read that serves every trust field (`want` None) reads none.
PEOPLE_WIRE: Final = frozenset(PEOPLE_SERVED)
# The people fields that read the persons' addresses for the reader as well.
ADDRESS_WIRE: Final = frozenset({"decision_maker_address", "owner_address"})
# The fields read from a decision's review records: a check flag's `reviewed` is.
REVIEW_WIRE: Final = frozenset({"confirmation", "reviews", "check_flags"}) | ACTION_WIRE
# The trust fields a decision's use guidance is decided with (`facts_of`).
GUIDANCE_WIRE: Final = frozenset({"origin", "confirmation", "check_flags", "source_gone"})
# not a setting: the bound of a single-row read's guidance reads (memory.get, get_by_id)
ROW_GUIDANCE_TIMEOUT_S: Final = 0.05
# The head columns `row_facts` reads: a row served without them is read again for them.
_FACT_COLUMNS: Final = (
    "content_sha256",
    "actor",
    "status",
    "pinned",
    "verified_by",
    "verified_sha256",
    "verified_at",
    "confirmed_at",
)
# Which of a row's own edges speaks for it: live, else kept, else refused, else the first.
_EDGE_RANK: Final = {"live": 0, "kept": 1, "refused": 2}

Row = MemoryRow | Mapping[str, Any]
_IDENTITY: Final = ("namespace", "agent", "user_id", "session_id", "memory_key")
DocAddress = tuple[str, str]  # (doc_namespace, source_uri)


@dataclass(slots=True)
class TrustFields:
    origin: str  # meeting | chat | email | issue | document | recorded
    check_flags: list[CheckFlagOut] = field(default_factory=list)
    quote: QuoteOut | None = None  # the outcome quote (the edge's first) with its turn
    # The quoted document's title and address, set only where the read of its facts found
    # it and the caller may read it: what a search hit names of where the quote was said.
    source_title: str = ""
    quote_source: DocAddress | None = None
    source_gone: bool = False  # an edge kept with a removal cause: its document is gone
    confirmation: Confirmation = field(default_factory=Confirmation)
    reviews: list[ReviewEntry] | None = None  # only for a read with include_reviews
    # Only for a read with `with_actions`: the caller's review actions and refusals.
    review_actions: list[str] | None = None
    review_refusals: dict[str, str] | None = None  # action -> reason
    review_refusal_text: dict[str, str] | None = None  # action -> its sentence
    caller_participant: bool | None = None
    caller_review: str | None = None  # the action of the caller's standing review, or ''
    # Only for a read whose `want` names a people field: the active record's people fields,
    # None when the record was not read, and with an address field their addresses for
    # the reader.
    people: People | None = None
    people_addresses: PeopleAddresses | None = None
    # The decision's sources folded past the lineage cap: its live and kept folded edges.
    lineage_folded: int = 0

    def offer_nothing(self) -> None:
        """No review action, for a read that could not decide which the caller may take."""
        self.review_actions, self.review_refusals, self.review_refusal_text = [], {}, {}
        self.caller_participant, self.caller_review = False, ""


class ReviewOffer(NamedTuple):
    """What a caller may do to one decision."""

    participant: bool  # one of their verified emails is on its item's participant list
    actions: list[str]
    refusals: dict[str, str]  # action -> reason


def review_offer(
    *,
    caller: str,
    aliases: Iterable[str],
    can_write: bool,
    is_admin: bool,
    origin: str,
    facts: ItemFacts | None,
    row: RowFacts,
    records: Sequence[ReviewRecord],
) -> ReviewOffer:
    """The review actions `caller` (the folded deciding actor) may take on the decision:
    a person whose verified email (`aliases`, lower-cased) is among the recorded emails of
    the meeting or chat it was mined from (`facts`) took part, and confirms with read
    access; a name never matches. `records` are the adopted records; `is_admin`: the
    caller administers the decision's namespace."""
    emails = (
        facts.participant_emails
        if facts is not None and origin in DISCUSSION_ORIGINS
        else frozenset[str]()
    )
    participant = caller.startswith(trust.HUMAN_PREFIX) and not emails.isdisjoint(aliases)
    actions, refusals = allowed_actions(
        can_write=can_write,
        is_admin=is_admin,
        caller=caller,
        caller_participant=participant,
        item_has_emails=bool(emails),
        origin=origin,
        row=row,
        records=records,
    )
    return ReviewOffer(participant, actions, refusals)


class ReviewChoice(NamedTuple):
    """The review fields one decision serves one caller."""

    actions: list[str]
    refusals: dict[str, str]  # action -> reason
    refusal_text: dict[str, str]  # action -> its sentence
    participant: bool
    caller_review: CallerReview  # the action of the caller's standing review, or ''


def review_choice(
    *,
    caller: str,
    aliases: Sequence[str],
    can_write: bool,
    is_admin: bool,
    origin: str,
    facts: ItemFacts | None,
    row: RowFacts,
    records: Sequence[ReviewRecord],
) -> ReviewChoice:
    """`review_offer`, with the sentence of each refusal naming only the caller's own
    emails (`aliases`), and the action of the caller's own standing review: their mark on
    a rejected decision, else their confirmation."""
    offer = review_offer(
        caller=caller,
        aliases=aliases,
        can_write=can_write,
        is_admin=is_admin,
        origin=origin,
        facts=facts,
        row=row,
        records=records,
    )
    mine = (
        own_reject(records, caller) if row.status == "rejected" else own_standing(records, caller)
    )
    action = mine.action if mine is not None else ""
    return ReviewChoice(
        offer.actions,
        offer.refusals,
        {
            a: refusal_text(a, why, origin=origin, participant=offer.participant, emails=aliases)
            for a, why in offer.refusals.items()
        },
        offer.participant,
        action if action in CALLER_REVIEWS else "",
    )


def check_flags_out(
    edge: LineageEdge, confirmation: Confirmation, *, files: int
) -> list[CheckFlagOut]:
    """The served check flags of a meeting decision's edge, in their stored order: each
    with the recording file of the quote its time comes from (`flag_quote`) and where to
    listen in it, read against the item's `files` recording files (0 when not known), and
    checked once a person confirmed or edited the decision at its current content; [] for
    any other origin."""
    if edge.origin != "meeting":
        return []
    checked = confirmation.state in ("confirmed", "corrected")
    out = []
    for f in edge.check_flags:
        q = flag_quote(f, edge.quotes)
        file = q.recording_file if q is not None else 0
        precision = precision_of("meeting", q) if q is not None else "section"
        out.append(
            CheckFlagOut(
                **asdict(f),
                reviewed=checked,
                recording_file=file,
                offset_text=quote_offset_text(f.offset_ms, precision, file=file, files=files),
            )
        )
    return out


def cited_facts(
    edge: LineageEdge | None,
    cite: tuple[str, list[str]] | None,
    facts: Mapping[DocAddress, ItemFacts],
) -> ItemFacts | None:
    """The facts of the document a mined decision cites: its edge's document, else the
    one its citation names among those read."""
    if edge is not None and edge.address in facts:
        return facts[edge.address]
    if cite is None:
        return None
    ns, candidates = cite
    return facts.get((ns, pick_cited(candidates, [uri for n, uri in facts if n == ns])))


def wanted_trust_fields(fields: Iterable[str] | None) -> frozenset[str] | None:
    """The trust fields a `fields` whitelist serves; None (all) without one."""
    return TRUST_WIRE & frozenset(fields) if fields else None


def declared_trust_fields(*models: type[BaseModel]) -> frozenset[str]:
    """The trust fields the model classes declare, people fields included: all a read
    serving them computes."""
    return (TRUST_WIRE | PEOPLE_WIRE).intersection(name for m in models for name in m.model_fields)


def apply_trust(model: BaseModel, t: TrustFields | DecisionTrustOut | None) -> None:
    """Set each trust field `model` declares from `t`, a row's computed fields or a decision
    row that carries them, and the people fields when `t` read them; nothing when `t` is
    None."""
    if t is None:
        return
    for name in declared_trust_fields(type(model)):
        if hasattr(t, name):
            setattr(model, name, getattr(t, name))
    if (
        isinstance(model, (DecisionPeopleFields, DecisionPeopleOptional))
        and isinstance(t, TrustFields)
        and t.people is not None
    ):
        model.set_people(t.people, t.people_addresses)


def quote_out(
    origin: str, section: str, q: Quote, f: ItemFacts | None, *, doc_readable: bool = True
) -> QuoteOut:
    """The served form of a stored quote. `f`, the cited document's facts, gives the link
    and the recording file count; a document the caller may not read (`doc_readable`
    False) serves the decision's own copy of the words alone, no link."""
    facts = f if doc_readable else None
    files = facts.recording_files if facts else 0
    precision = precision_of(origin, q)
    meeting = origin == "meeting"
    permalink = q.permalink if doc_readable else ""
    link, link_kind = quote_link(
        origin,
        permalink=permalink,
        recording_link=facts.recording_link if facts else "",
        source_link=facts.source_link if facts else "",
    )
    # A section heading over a later recording file reads on the first file's timeline,
    # so a window is served only when the facts name one file.
    one_file = facts is not None and facts.recording_files <= 1
    return QuoteOut(
        text=q.text,
        turn_id=q.turn_id,
        speaker=q.speaker,
        offset_start_ms=q.offset_start_ms,
        offset_end_ms=q.offset_end_ms,
        said_at=q.said_at,
        permalink=permalink,
        recording_file=q.recording_file,
        recording_files=files,
        offset_text=(
            quote_offset_text(q.offset_start_ms, precision, file=q.recording_file, files=files)
            if meeting
            else ""
        ),
        link=link,
        link_kind=link_kind,
        time_precision=precision,
        section_window=(
            section_window_text(section) if meeting and q.turn_id is None and one_file else ""
        ),
    )


def _field(row: Row, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)


def _key(row: Row) -> MemoryKey:
    agent, user_id, session_id = (str(_field(row, n)) for n in ("agent", "user_id", "session_id"))
    return (
        str(_field(row, "namespace")),
        agent,
        user_id,
        session_id,
        str(_field(row, "memory_key")),
    )


def _mined_key(key: MemoryKey) -> bool:
    """Whether `key` is under the extractor's identity."""
    return key[1:4] == (EXTRACTOR_AGENT, "-", "-")


def is_mined(row: Row) -> bool:
    """Whether `row` is the extractor's: a decision mined from a document."""
    return _mined_key(_key(row))


def _speaking_edge(edges: Iterable[LineageEdge]) -> LineageEdge | None:
    """The edge among `edges` that speaks for its row (`_EDGE_RANK`); None without one."""
    return min(edges, key=lambda e: _EDGE_RANK.get(e.state, len(_EDGE_RANK)), default=None)


def own_edge(memory_id: str, edges: Sequence[LineageEdge]) -> LineageEdge | None:
    """The row's own edge (`memory_id` its own) that speaks for it; None without one."""
    return _speaking_edge(e for e in edges if e.memory_id == memory_id)


async def _bounded[T](read: Awaitable[T], timeout_s: float | None) -> T:
    return await (read if timeout_s is None else asyncio.wait_for(read, timeout_s))


async def _reads(org: str, ns: str) -> bool:
    reach = await row_reach(org, ns, Role.VIEWER)
    if reach is None:
        degradations.partial("identity", "decision_source_unverified")
    return bool(reach)


class CitedDocs(NamedTuple):
    """The cited document namespaces the caller may read, the facts read keyed by document
    address, and the namespaces whose facts could not be read."""

    readable: set[str]
    facts: dict[DocAddress, ItemFacts]
    unread: set[str]


async def _document(
    org: str, ns: str, uris: set[str], *, own: bool, with_facts: bool, for_emails: bool
) -> tuple[bool, dict[str, ItemFacts] | None]:
    """Whether the caller may read the cited document namespace, and with `with_facts`
    the facts of its cited documents when it may, or with `for_emails` whether it may or
    not (their participant emails decide only whether the caller took part); None when
    they could not be read. The facts add to an answer the caller gets either way, so a
    grant that cannot be read answers no and is named in `degraded` (`identity:
    decision_source_unverified`), since the answer may then be short."""
    readable = own or await _reads(org, ns)
    if not (with_facts and (readable or for_emails)):
        return readable, {}
    try:
        return readable, await discussion_reads.item_facts(org, ns, sorted(uris))
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "item_facts_unread", e)
        return readable, None


async def cited_documents(
    org: str, cited: Mapping[str, set[str]], page: set[str], *, with_facts: bool, for_emails: bool
) -> CitedDocs:
    """The cited namespaces' `CitedDocs`. A namespace of a row on the page is readable: the
    read served the caller that row."""
    found = await asyncio.gather(
        *(
            _document(org, ns, uris, own=ns in page, with_facts=with_facts, for_emails=for_emails)
            for ns, uris in cited.items()
        )
    )
    docs = CitedDocs(set(), {}, set())
    for ns, (readable, facts) in zip(cited, found, strict=True):
        if readable:
            docs.readable.add(ns)
        if facts is None:
            docs.unread.add(ns)
        else:
            docs.facts.update({(ns, uri): f for uri, f in facts.items()})
    return docs


async def fallback_origins(
    org: str, cites: Mapping[str, tuple[str, list[str]] | None]
) -> dict[str, str]:
    """memory_id -> origin of each extractor row with no edge, from the head of the
    document its citation names (the read the edge backfill makes); `document` when the
    citation names none."""
    by_ns: dict[str, set[str]] = {}
    for cite in cites.values():
        if cite is not None:
            by_ns.setdefault(cite[0], set()).update(cite[1])
    namespaces = sorted(by_ns)
    if not namespaces:
        return dict.fromkeys(cites, "document")
    try:
        widened = await decision_gates.versions_ready()
        answers = await asyncio.gather(
            *(
                discussion_reads.document_origins(org, ns, sorted(by_ns[ns]), widened=widened)
                for ns in namespaces
            )
        )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "origins_unread", e)
        answers = [{} for _ in namespaces]
    heads = dict(zip(namespaces, answers, strict=True))
    out: dict[str, str] = {}
    for mid, cite in cites.items():
        known = heads.get(cite[0], {}) if cite else {}
        head = known.get(pick_cited(cite[1], known.keys())) if cite else None
        out[mid] = head[0] if head else "document"
    return out


def row_facts(row: Row, *, current_sha256: str | None = None) -> RowFacts:
    """A decision head as the review folds read it, from a MemoryRow or a head dict.
    `current_sha256` names the live hash when the caller computed it."""
    sha = current_sha256
    if sha is None:
        sha = (
            trust.selected_row_sha256(row)
            if isinstance(row, Mapping)
            else trust.row_content_sha256(row)
        )
    verified_at = _field(row, "verified_at")
    updated_at = _field(row, "updated_at")
    return RowFacts(
        memory_id=str(_field(row, "memory_id")),
        memory_type=str(_field(row, "memory_type") or ""),
        status=str(_field(row, "status") or "active"),
        pinned=bool(_field(row, "pinned")),
        head_actor=trust.fold_principal(str(_field(row, "actor") or "")),
        current_sha256=sha,
        extractor_row=is_mined(row),
        verified_by=str(_field(row, "verified_by") or ""),
        verified_sha256=str(_field(row, "verified_sha256") or ""),
        verified_at=as_aware_utc(verified_at) if verified_at is not None else None,
        verified_via=str(_field(row, "verified_via") or ""),
        updated_at=as_aware_utc(updated_at) if updated_at is not None else None,
        rejection_reason=str(_field(row, "rejection_reason") or ""),
    )


def _lacks_facts(row: Row) -> TypeGuard[Mapping[str, Any]]:
    """A served dict without the head columns `row_facts` reads: its head is read too."""
    return isinstance(row, Mapping) and not all(c in row for c in _FACT_COLUMNS)


class _Reviews(NamedTuple):
    """What the review read found: memory_id -> the row its facts are read from, the
    records (None when unread), the namespaces the caller may write, and for a read with
    actions those they administer, the caller (the folded deciding actor) and their
    lower-cased spellings."""

    facts: dict[str, RowFacts]
    records: decision_reviews.RecordsRead | None
    writable: frozenset[str]
    administered: frozenset[str] = frozenset()
    caller: str = ""
    aliases: Sequence[str] = ()
    roles_read: bool = True  # the write roles and spellings were read


async def caller_aliases(org: str, actor: str) -> list[str]:
    """A person's lower-cased spellings, their handle and each verified email the directory
    ties to their account, as a participant is matched; [] for any other actor. Raises
    when the directory cannot be read: the handle alone would refuse a participant."""
    if not actor.startswith(trust.HUMAN_PREFIX):
        return []
    return auth_aliases.lowered(await auth_aliases.aliases_of(org, trust.subject_of(actor)))


async def trust_fields(
    org: str,
    rows: Sequence[Row],
    *,
    with_links: bool = False,
    with_reviews: bool = False,
    with_actions: bool = False,
    want: frozenset[str] | None = None,
    timeout_s: float | None = None,
) -> dict[str, TrustFields]:
    """memory_id -> the trust fields of each decision among `rows` (MemoryRows, or head
    dicts with the identity tuple, `memory_id`, `memory_type` and `source_resource_id`;
    a dict without the head columns `row_facts` reads has its head read for them); other
    rows are absent. `want` names the wire fields served (None: all), and a read no
    wanted field needs is skipped; `with_links` also reads the cited documents' facts for
    a meeting quote's link and recording file count; `with_reviews` serves the review
    records themselves, with a correction's texts; `with_actions` serves the review
    actions the caller may take, reading the cited documents' facts (a namespace the
    caller cannot read only for its participant emails), the caller's spellings and
    their write role. `timeout_s` bounds the read round: past it a read counts as
    failed, and an extractor row with no edge read is left out, since the fallback read
    is not made. Never raises."""
    decisions = [r for r in rows if _field(r, "memory_type") == "decision"]
    wanted = TRUST_WIRE if want is None else (TRUST_WIRE | PEOPLE_WIRE) & want
    if not decisions or not wanted:
        return {}
    actions = with_actions and bool(wanted & ACTION_WIRE)
    mined = {str(_field(r, "memory_id")): r for r in decisions if is_mined(r)}
    cites = {
        mid: parse_citation(str(_field(r, "source_resource_id") or "")) for mid, r in mined.items()
    }
    page = {str(_field(r, "namespace")) for r in decisions}
    reviewed = bool(wanted & REVIEW_WIRE)
    # A page of recorded decisions reads their review records alone.
    (edges, docs), reviews, people = await asyncio.gather(
        _read_round(
            org,
            mined,
            cites if actions or "quote" in wanted else {},
            page,
            with_facts=with_links or actions,
            for_emails=actions,
            timeout_s=timeout_s,
        )
        if mined
        else skipped(({}, CitedDocs(set(), {}, set()))),
        _review_round(
            org, decisions, with_reviews=with_reviews, actions=actions, timeout_s=timeout_s
        )
        if reviewed
        else skipped(None),
        _people_round(
            org, decisions, with_addresses=bool(wanted & ADDRESS_WIRE), timeout_s=timeout_s
        )
        if wanted & PEOPLE_WIRE
        else skipped({}),
    )
    own = {mid: own_edge(mid, edges.get(_key(r), [])) for mid, r in mined.items()}
    # A row whose citation was not read is left out rather than read as a document.
    edgeless = {
        mid: cites[mid]
        for mid, e in own.items()
        if e is None and _field(mined[mid], "source_resource_id") is not None
    }
    fallback = await fallback_origins(org, edgeless) if edgeless and timeout_s is None else {}
    out: dict[str, TrustFields] = {}
    for r in decisions:
        mid = str(_field(r, "memory_id"))
        edge = own.get(mid)
        if mid not in mined:
            out[mid] = TrustFields(origin="recorded")
        elif edge is not None:
            out[mid] = _edge_fields(edge, docs.facts, docs.readable | page)
            # The current row's sources, as the placement folds them.
            out[mid].lineage_folded = folded_count(own_edges(mid, edges.get(_key(mined[mid]), [])))
        elif mid in fallback:
            out[mid] = TrustFields(origin=fallback[mid])
        if mid in out and mid in people:
            out[mid].people, out[mid].people_addresses = people[mid]
    # Each mined decision's cited document's facts, for whether the caller took part;
    # absent where they could not be read.
    row_docs = (
        {
            mid: cited_facts(own.get(mid), cite, docs.facts)
            for mid, cite in cites.items()
            if cite is None or cite[0] not in docs.unread
        }
        if actions
        else None
    )
    if reviews is not None:
        await _apply_reviews(
            org, out, decisions, reviews, with_reviews=with_reviews, row_docs=row_docs
        )
    if "check_flags" in wanted:
        for mid, edge in own.items():
            if edge is not None and mid in out:
                t = out[mid]
                files = t.quote.recording_files if t.quote is not None else 0
                t.check_flags = check_flags_out(edge, t.confirmation, files=files)
    return out


async def _people_round(
    org: str, decisions: Sequence[Row], *, with_addresses: bool, timeout_s: float | None
) -> dict[str, tuple[People, PeopleAddresses | None]]:
    """memory_id -> the people fields of each decision's active record, its writer's, as
    `read_people` serves them, and `with_addresses` their addresses for the reader (one
    lookup for the page, `served_addresses`): one record read per namespace, side by side,
    each under `timeout_s`. A decision whose record was not found is absent. A read that
    fails, or runs past its bound, leaves the page's people unset and names
    `decision_trust: people_unread` in `degraded`."""
    by_ns: dict[str, dict[tuple[str, str, str, str], str]] = {}
    for r in decisions:
        ns, agent, user_id, session_id, key = _key(r)
        by_ns.setdefault(ns, {})[(agent, user_id, session_id, key)] = str(_field(r, "memory_id"))
    names = sorted(by_ns)
    try:
        found = await asyncio.gather(
            *(
                _bounded(
                    active_decision_records(org, ns, sorted({w[3] for w in by_ns[ns]})),
                    timeout_s,
                )
                for ns in names
            )
        )
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "people_unread", e)
        return {}
    people: dict[str, People] = {}
    for ns, records in zip(names, found, strict=True):
        for rec in records:
            mid = by_ns[ns].get((*rec.identity, rec.memory_key))
            if mid is not None:
                people[mid] = read_people(
                    parse_record_json(rec.record_json), writer_agent=rec.identity[0]
                )
    if not with_addresses:
        return {mid: (p, None) for mid, p in people.items()}
    addresses = await served_addresses(org, list(people.values()))
    return {mid: (p, a) for (mid, p), a in zip(people.items(), addresses, strict=True)}


async def skipped[T](value: T) -> T:
    """The slot of a read a gather does not make: answers `value`."""
    return value


async def _review_round(
    org: str,
    decisions: Sequence[Row],
    *,
    with_reviews: bool,
    actions: bool,
    timeout_s: float | None,
) -> _Reviews:
    """The review records of every decision, the heads of the rows served without the
    columns the fold reads, with `with_reviews` or `actions` the namespaces the caller may
    write, and with `actions` the caller's spellings, side by side; a failed read is named
    in `degraded`. A row whose head was not read is left out of the facts."""
    lacking = [r for r in decisions if _lacks_facts(r)]
    namespaces = sorted({str(_field(r, "namespace")) for r in decisions})
    pairs = [(str(_field(r, "namespace")), str(_field(r, "memory_id"))) for r in decisions]
    actor = deciding_actor() if actions else ""
    heads, records, writable, aliases = await asyncio.gather(
        _bounded(guidance_heads([(org, *_key(r)) for r in lacking]), timeout_s),
        _bounded(decision_reviews.records_of(org, pairs), timeout_s),
        _bounded(_roles(org, namespaces, admin=actions), timeout_s)
        if with_reviews or actions
        else skipped((set[str](), set[str](), True)),
        _bounded(caller_aliases(org, actor), timeout_s),
        return_exceptions=True,
    )
    roles_read = True
    if isinstance(aliases, BaseException):
        degradations.partial("decision_trust", "roles_unread", aliases)
        aliases, roles_read = [], False
    if isinstance(heads, BaseException):
        degradations.partial("decision_trust", "heads_unread", heads)
        heads = {}
    if isinstance(records, BaseException):
        degradations.partial("decision_trust", "review_records_unread", records)
        records = None
    administered: set[str] = set()
    if isinstance(writable, BaseException):
        degradations.partial("decision_trust", "roles_unread", writable)
        writable, roles_read = set(), False
    else:
        writable, administered, complete = writable
        roles_read = roles_read and complete
    found: dict[str, RowFacts] = {}
    unfolded = False
    for r in decisions:
        merged: Row = r
        if _lacks_facts(r):
            head = heads.get((org, *_key(r)))
            if not head:
                unfolded = True
                continue
            merged = {**r, **head}
        found[str(_field(r, "memory_id"))] = row_facts(merged)
    if unfolded and records is not None:
        # A row whose head was not read keeps the unconfirmed default, never a confirmation
        # folded from the columns it lacks, and the read says its records went unread.
        degradations.partial("decision_trust", "review_records_unread")
    caller = trust.fold_principal(actor)
    return _Reviews(
        found,
        records,
        frozenset(writable),
        frozenset(administered),
        caller,
        aliases,
        roles_read,
    )


async def _roles(
    org: str, namespaces: Sequence[str], *, admin: bool
) -> tuple[set[str], set[str], bool]:
    """The namespaces the caller may write (a review's reason and note are theirs alone),
    with `admin` those they administer (a namespace admin reopens another person's mark),
    and whether every grant was read. A grant that cannot be read answers no, named in
    `degraded`."""

    async def reach(role: Role) -> list[bool | None]:
        return await asyncio.gather(*(row_reach(org, ns, role) for ns in namespaces))

    not_admin: list[bool | None] = [False] * len(namespaces)
    writes, admins = await asyncio.gather(
        reach(Role.WRITER), reach(Role.ADMIN) if admin else skipped(not_admin)
    )
    unread = None in writes or None in admins
    if unread:
        degradations.partial("decision_trust", "roles_unread")
    return (
        {ns for ns, r in zip(namespaces, writes, strict=True) if r},
        {ns for ns, r in zip(namespaces, admins, strict=True) if r},
        not unread,
    )


async def _apply_reviews(
    org: str,
    out: Mapping[str, TrustFields],
    decisions: Sequence[Row],
    reviews: _Reviews,
    *,
    with_reviews: bool,
    row_docs: Mapping[str, ItemFacts | None] | None,
) -> None:
    """Each served decision's confirmation, folded from its records and its attestation,
    with `with_reviews` the records themselves, and with `row_docs` (a read with actions:
    each mined decision's cited document's facts, absent where they went unread) the
    review actions the caller may take. An unread or over-cap read leaves the decision
    unconfirmed and offering nothing, and names itself in `degraded`, never read as a
    fact; a meeting or chat decision whose document's facts went unread, or a read of the
    caller's roles or spellings that failed, offers nothing too."""
    for r in decisions:
        mid = str(_field(r, "memory_id"))
        t = out.get(mid)
        facts = reviews.facts.get(mid)
        if t is None:
            continue
        if row_docs is not None:
            t.offer_nothing()
        if reviews.records is None or facts is None:
            continue
        try:
            records = adopted(reviews.records.get(mid), facts)
        except decision_reviews.RecordsTooMany:
            degradations.partial("decision_trust", "review_records_over_cap")
            continue
        t.confirmation = derive_confirmation(
            records, current_sha256=facts.current_sha256, head_actor=facts.head_actor
        )
        ns = str(_field(r, "namespace"))
        if with_reviews:
            found = await review_versions(org, r, _correction_hashes(records))
            writer = ns in reviews.writable
            t.reviews = [
                ReviewEntry.of(rec, writer=writer, texts=found.texts, copied=found.copied)
                for rec in records
            ]
        if (
            row_docs is not None
            and reviews.roles_read
            and (mid in row_docs or t.origin not in DISCUSSION_ORIGINS)
        ):
            _offer(
                t,
                reviews,
                records,
                facts,
                row_docs.get(mid),
                can_write=ns in reviews.writable,
                is_admin=ns in reviews.administered,
            )


def _offer(
    t: TrustFields,
    reviews: _Reviews,
    records: Sequence[ReviewRecord],
    row: RowFacts,
    facts: ItemFacts | None,
    *,
    can_write: bool,
    is_admin: bool,
) -> None:
    """Set the review actions `reviews.caller` may take on the decision `t` serves, with
    the sentence of each refusal naming only the caller's own emails, and the caller's
    own standing review."""
    choice = review_choice(
        caller=reviews.caller,
        aliases=reviews.aliases,
        can_write=can_write,
        is_admin=is_admin,
        origin=t.origin,
        facts=facts,
        row=row,
        records=records,
    )
    t.review_actions, t.review_refusals = choice.actions, choice.refusals
    t.review_refusal_text = choice.refusal_text
    t.caller_participant, t.caller_review = choice.participant, choice.caller_review


def _correction_hashes(records: Sequence[ReviewRecord]) -> list[str]:
    return sorted(
        {h for r in records if r.action == "correct" for h in (r.sha256_before, r.sha256_after)}
    )


class ReviewTexts(NamedTuple):
    """What a decision's review records name by content hash: the decision's statement
    text at each (`texts`), and the class of each version copied from outside Loom, or
    `imported` for one that names no class (`copied`, `provenance.copied_of`), which a
    record of a decision rewritten in Loom since names, so its texts are fenced as that
    version's."""

    texts: dict[str, str | None]
    copied: dict[str, str]


async def review_versions(org: str, row: Row, hashes: Sequence[str]) -> ReviewTexts:
    """content hash -> the decision's statement text at that hash, as memory.history
    serves that version: None for a version no longer there or that the history guards
    hide, and every text None when the row or any of the versions reads `high`; and the
    class of each served version that was copied. A failed read answers every text None,
    named in `degraded`."""
    if not hashes:
        return ReviewTexts({}, {})
    unread = ReviewTexts(dict.fromkeys(hashes), {})
    if _field(row, "sensitivity") == "high":
        return unread
    from server.memory.app.curation import history_row
    from server.memory.app.past_time import history_guard
    from server.memory.store.history import versions_by_hashes
    from server.memory.store.rows import Identity

    ns, agent, user_id, session_id, memory_key = _key(row)
    identity = Identity(org=org, namespace=ns, agent=agent, user_id=user_id, session_id=session_id)
    try:
        found = await versions_by_hashes(identity, memory_key, hashes)
        guard = await history_guard(org, ns, memory_key, list(found.values()), int(time.time()))
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "review_texts_unread", e)
        return unread
    if any(v.sensitivity == "high" for v in found.values()):
        return unread
    texts, copied = dict(unread.texts), {}
    for sha, version in found.items():
        if guard.hides(version):
            continue
        value = history_row(version, guard, readable=set()).value
        texts[sha] = value if isinstance(value, str) or value is None else json.dumps(value)
        if cls := copied_of(version.source_class):
            copied[sha] = cls
    return ReviewTexts(texts, copied)


async def _read_round(
    org: str,
    mined: Mapping[str, Row],
    cites: Mapping[str, tuple[str, list[str]] | None],
    page: set[str],
    *,
    with_facts: bool,
    for_emails: bool,
    timeout_s: float | None,
) -> tuple[dict[MemoryKey, list[LineageEdge]], CitedDocs]:
    """The edges of the extractor's rows and, for their quotes and their participants, the
    cited namespaces' `CitedDocs`, read side by side; a failed read answers empty."""
    cited: dict[str, set[str]] = {}
    for cite in cites.values():
        if cite is not None:
            cited.setdefault(cite[0], set()).update(cite[1])
    keys = [_key(r) for r in mined.values()]
    edges, docs = await asyncio.gather(
        _bounded(decision_sources.edges_of_decisions(org, keys), timeout_s),
        _bounded(
            cited_documents(org, cited, page, with_facts=with_facts, for_emails=for_emails),
            timeout_s,
        ),
        return_exceptions=True,
    )
    if isinstance(edges, BaseException):
        degradations.partial("decision_trust", "edges_unread", edges)
        edges = {}
    if isinstance(docs, BaseException):
        # Unread is unreadable: a foreign document's facts and links are withheld.
        degradations.partial("decision_trust", "item_facts_unread", docs)
        docs = CitedDocs(set(), {}, set(cited))
    return edges, docs


def folded_count(edges: Iterable[LineageEdge]) -> int:
    """How many of a decision's sources were folded past the lineage cap: its live and
    kept edges with stance `folded`."""
    return sum(1 for e in edges if e.stance == "folded" and e.state in SUPPORTING_STATES)


def _edge_fields(
    edge: LineageEdge, facts: Mapping[DocAddress, ItemFacts], readable: set[str]
) -> TrustFields:
    """The trust fields an extractor row's own edge gives: with a quote, the quoted
    document's title and address when its facts were read and the caller may read it."""
    t = TrustFields(origin=edge.origin, source_gone=source_gone_of(edge))
    if not edge.quotes:
        return t
    doc = facts.get(edge.address)
    doc_readable = edge.doc_namespace in readable
    t.quote = quote_out(edge.origin, edge.section, edge.quotes[0], doc, doc_readable=doc_readable)
    if doc is not None and doc_readable:
        t.source_title, t.quote_source = doc.title, edge.address
    return t


def source_gone_of(edge: LineageEdge | None) -> bool:
    """Whether a mined decision's own edge says its document is gone while a person keeps
    it: kept with a removal cause, which every keep by the cascade, the backfill or
    memory.restore carries."""
    return edge is not None and edge.state == "kept" and edge.cause in REMOVAL_CAUSES


async def apply_page_trust(
    org: str,
    pairs: Sequence[tuple[BaseModel, Row]],
    *,
    want: frozenset[str] | None = None,
    timeout_s: float | None = None,
) -> None:
    """Set the trust fields of each served model from its row, one `trust_fields` call
    for the page computing only the fields the models declare (and `want` names): a page
    that serves no quote reads no cited document."""
    declared = declared_trust_fields(*{type(m) for m, _r in pairs})
    want = declared if want is None else declared & want
    trust = await trust_fields(org, [r for _m, r in pairs], want=want, timeout_s=timeout_s)
    for model, row in pairs:
        apply_trust(model, trust.get(str(_field(row, "memory_id"))))


async def apply_head_trust(org: str, pairs: Sequence[tuple[BaseModel, Mapping[str, Any]]]) -> None:
    """Set the trust fields of each served decision whose row names its identity and key
    but not its head (memory.related, memory.timeline): one head read of the decision
    rows for their memory ids, citations and the columns their confirmation is folded
    from, then one `trust_fields` call. A decision whose head was not read is left
    without them."""
    decisions = [(m, r) for m, r in pairs if r.get("memory_type") == "decision"]
    if not decisions:
        return
    keys = [(org, *_key(r)) for _m, r in decisions]
    try:
        heads = await guidance_heads(keys)
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "heads_unread", e)
        heads = {}
    rows: list[tuple[BaseModel, Row]] = [
        (model, {**heads[k], **{n: r[n] for n in _IDENTITY if n in r}, "memory_type": "decision"})
        for (model, r), k in zip(decisions, keys, strict=True)
        if k in heads
    ]
    await apply_page_trust(org, rows)


async def unread_row_origins(org: str, keys: Iterable[MemoryKey]) -> dict[MemoryKey, TrustFields]:
    """The trust fields of each extractor key among `keys` whose row was not read (a
    decision record whose writer's row is gone): the origin its speaking edge names, else
    `document`, so a mined decision never reads `recorded`. Other keys are absent. Never
    raises."""
    mined = [k for k in keys if _mined_key(k)]
    if not mined:
        return {}
    try:
        edges = await decision_sources.edges_of_decisions(org, mined)
    except Exception as e:  # noqa: BLE001 — trust fields degrade, never fail a read
        degradations.partial("decision_trust", "edges_unread", e)
        edges = {}
    out: dict[MemoryKey, TrustFields] = {}
    for k in mined:
        edge = _speaking_edge(edges.get(k, ()))
        out[k] = TrustFields(origin=edge.origin if edge else "document")
    return out


def facts_of(t: TrustFields | None) -> DiscussionFacts | None:
    """What a decision's trust fields say of how far to rely on it; None for a row that
    is no decision (no trust fields)."""
    if t is None:
        return None
    state = t.confirmation.state
    return DiscussionFacts(
        unconfirmed=unconfirmed_kind(t.origin, state) != "",
        flags_open=bool(t.check_flags) and state not in ("confirmed", "corrected"),
        source_gone=t.source_gone,
    )


def guidance_head(row: Row) -> Mapping[str, Any]:
    """`row` as the guidance reads take it: a head dict as it is, a MemoryRow's dump with
    its live hash."""
    if isinstance(row, Mapping):
        return row
    return row.model_dump() | {"content_sha256": trust.row_content_sha256(row)}


class _GuidanceReads(NamedTuple):
    """Each head's code state, source state and event flag, aligned with the heads."""

    code: list[str]
    source: list[str]
    events: list[EventFlag | None]


async def _guidance_reads(
    org: str, heads: Sequence[Mapping[str, Any]], *, timeout_s: float, op: str
) -> _GuidanceReads:
    """The code states, source states and event flags of `heads`, side by side, each
    under `timeout_s`. A code or source read past its bound, or a source read that
    fails, leaves its states `unknown` and names `guidance_unread` under `op` in
    `degraded`. The other reads degrade on their own: a code read that fails reads
    `unknown` and names `use_guidance: code_state_unknown`, and an event read past its
    bound or failing reads no event and names `use_guidance: event_state_unknown`."""
    code, source, events = await asyncio.gather(
        asyncio.wait_for(guidance_code_states(org, heads), timeout_s),
        asyncio.wait_for(guidance_source_states(org, heads), timeout_s),
        guidance_event_flags(org, heads, timeout_s=timeout_s),
        return_exceptions=True,
    )
    unknown = ["unknown"] * len(heads)
    for failed in (code, source, events):
        if isinstance(failed, BaseException):
            degradations.partial(op, "guidance_unread", failed)
    return _GuidanceReads(
        unknown if isinstance(code, BaseException) else code,
        unknown if isinstance(source, BaseException) else source,
        [None] * len(heads) if isinstance(events, BaseException) else events,
    )


def _guided(
    head: Mapping[str, Any],
    code: str,
    source: str,
    event: EventFlag | None,
    t: TrustFields | None,
    upstream_state: str = "not_applicable",
) -> UseGuidance:
    """The guidance of `head` from its guidance reads, decided with its trust fields `t`
    and its upstream state."""
    return guidance_for_row(
        head,
        code_state=code,
        source_state=source,
        stage=memory_stage.row_stage(head),
        event_state="closed" if event else "not_applicable",
        upstream_state=upstream_state,
        discussion=facts_of(t),
    )


async def decision_guidance(
    org: str,
    rows: Sequence[Row],
    trust: Mapping[str, TrustFields],
    *,
    timeout_s: float,
    op: str,
) -> dict[str, UseGuidance]:
    """memory_id -> how to use each decision among `rows` (MemoryRows or head dicts),
    decided with its trust fields (`trust`, by memory_id): a lead to validate while no
    person confirmed a meeting or chat decision, and no source to recheck once its
    document is gone. A search hit's guidance also reads a dispute and the row's upstream
    state; these rows read neither (the review queue's page; a row read alone adds the
    upstream state its answer read, `RowTrust.guidance`). Never raises."""
    heads = [guidance_head(r) for r in rows if _field(r, "memory_type") == "decision"]
    if not heads:
        return {}
    reads = await _guidance_reads(org, heads, timeout_s=timeout_s, op=op)
    return {
        str(h["memory_id"]): _guided(h, code, source, event, trust.get(str(h["memory_id"])))
        for h, code, source, event in zip(
            heads, reads.code, reads.source, reads.events, strict=True
        )
    }


class RowTrust(NamedTuple):
    """A row read alone: its trust fields, and its guidance reads with the head they read
    when its use guidance is wanted; each None when the read serves none (a row that is
    no decision, or `fields` that name none)."""

    fields: TrustFields | None = None
    head: Mapping[str, Any] | None = None
    reads: _GuidanceReads | None = None

    def guidance(self, upstream_state: str = "not_applicable") -> UseGuidance | None:
        """The row's use guidance, decided with its upstream state as the same answer's
        `upstream_changes` read it (`upstream.RowUpstream.state`), so a row a memory it
        rests on changed reads `upstream_recheck_needed` as its search hit does; None
        when the read serves none."""
        if self.head is None or self.reads is None:
            return None
        (code,), (source,), (event,) = self.reads
        return _guided(self.head, code, source, event, self.fields, upstream_state)


def apply_row_trust(
    out: MemoryGetOutput | MemoryGetByIdOutput, read: RowTrust, *, upstream_state: str
) -> None:
    """Set what `row_trust` read on a single-row read's output: its trust fields
    (`apply_trust`) and its `use_guidance`, decided with the row's upstream state."""
    apply_trust(out, read.fields)
    out.use_guidance = read.guidance(upstream_state)


def _reads_trust(row: MemoryRow, want: frozenset[str] | None) -> bool:
    """Whether `row_trust` reads for `row`: a decision whose read wants a trust field."""
    return row.memory_type == "decision" and want != frozenset()


def row_trust(
    org: str,
    row: MemoryRow,
    fields: Sequence[str] | None = None,
    *,
    with_reviews: bool = False,
    guidance_op: str = "",
) -> Coroutine[Any, Any, RowTrust]:
    """The read of the trust fields a `fields` whitelist serves (all without one) of a row
    read alone (memory.get, memory.get_by_id), its people fields among them, with the
    cited document's facts and the review actions the caller may take, and with
    `with_reviews` its review records; with `guidance_op`, the op name, the reads its use
    guidance is decided from too (`RowTrust.guidance`) when `fields` names it or is unset,
    run beside them. Nothing for a row that is no decision or a read that wants none of
    them. The request is priced as its decision shape when the call is made, not when the
    read runs: a shape noted inside a task `asyncio.gather` makes is lost to the request,
    so this is no coroutine function."""
    want = wanted_trust_fields(fields)
    if fields and "use_guidance" not in fields:
        guidance_op = ""
    if guidance_op and want is not None:
        want |= GUIDANCE_WIRE
    people = PEOPLE_WIRE.intersection(fields) if fields else PEOPLE_WIRE
    want = (TRUST_WIRE if want is None else want) | people
    if _reads_trust(row, want):
        audited = current_budget_shape() == "audited"
        shape = "decision_reviews" if with_reviews else "decision"
        note_budget_shape(f"audited_{shape}" if audited and not with_reviews else shape)
    return _row_trust(org, row, want, with_reviews, guidance_op)


async def _row_trust(
    org: str, row: MemoryRow, want: frozenset[str] | None, with_reviews: bool, guidance_op: str
) -> RowTrust:
    if not _reads_trust(row, want):
        return RowTrust()
    found = trust_fields(
        org, [row], with_links=True, with_reviews=with_reviews, with_actions=True, want=want
    )
    if not guidance_op:
        return RowTrust((await found).get(str(row.memory_id)))
    head = guidance_head(row)
    trust, reads = await asyncio.gather(
        found, _guidance_reads(org, [head], timeout_s=ROW_GUIDANCE_TIMEOUT_S, op=guidance_op)
    )
    return RowTrust(trust.get(str(row.memory_id)), head, reads)


__all__ = [
    "ACTION_WIRE",
    "ADDRESS_WIRE",
    "GUIDANCE_WIRE",
    "PEOPLE_WIRE",
    "ROW_GUIDANCE_TIMEOUT_S",
    "TRUST_WIRE",
    "CitedDocs",
    "ReviewChoice",
    "ReviewOffer",
    "ReviewTexts",
    "RowTrust",
    "TrustFields",
    "apply_head_trust",
    "apply_page_trust",
    "apply_row_trust",
    "apply_trust",
    "caller_aliases",
    "check_flags_out",
    "cited_documents",
    "cited_facts",
    "decision_guidance",
    "declared_trust_fields",
    "facts_of",
    "fallback_origins",
    "guidance_head",
    "is_mined",
    "own_edge",
    "quote_out",
    "review_choice",
    "review_offer",
    "review_versions",
    "row_facts",
    "row_trust",
    "skipped",
    "source_gone_of",
    "trust_fields",
    "unread_row_origins",
    "wanted_trust_fields",
]
