"""What a speaker preview reads of the knowledge plane: the meetings, chats and other
turn-mapped documents that may hold one person's turns, each with its text and turn map,
the sources of the namespaces it searches, the chat member ids stored beside the person's
emails or on a participant whose stored identity holds their keys, and the Slack member
ids of the person's emails (docs/architecture/speaker-erasure.md).

Turn maps come through `discussion_reads`, the one app-layer turn-map reader. No role is
checked here: the caller passes namespaces it has authorized, never a reserved one.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, NamedTuple

from server.clients import slack
from server.core import ch_params, label_scope, pg
from server.core.background import bounded_gather
from server.core.ch import sequential_reads
from server.core.listed_names import quoted_name
from server.core.pg_lease import PublicationPending
from server.erasure.domain.person_hash import key_prefix
from server.erasure.domain.speaker_match import (
    Copies,
    DocMatch,
    HashedPerson,
    leaked_windows,
    turn_body,
)
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import (
    copy_freshness,
    discussion_reads,
    document_removals,
    document_state,
    hidden_reads,
    mirrors,
    removal_audit,
    source_draw,
    writes,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.sources import credential_of
from server.knowledge.domain import access_list, convert, kinds, speaker_text
from server.knowledge.domain.discussion import TurnMap, discussion_kind, turn_mapped_doc
from server.knowledge.domain.hidden_text import HiddenMarks
from server.knowledge.domain.legal_holds import HeldSet, source_name_of, source_names_of
from server.knowledge.domain.removals import Removal, privacy_removal
from server.knowledge.domain.sources import (
    CHAT_KIND,
    MIRRORED_ACCESS,
    SOURCE_METADATA_OWNERS,
    KnowledgeSource,
    is_assigned,
    json_object,
    served,
    turn_lease_name,
)
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR, paragraph_turn_map
from server.knowledge.domain.transcripts import drive_export_turn_map
from server.knowledge.domain.unfurl import CARRY, Carry, Sections
from server.knowledge.store import document_purge
from server.knowledge.store import documents as documents_store
from server.knowledge.store import sources as sources_store
from server.knowledge.store import speaker_matches as store
from server.knowledge.store.document_purge import PurgeResult
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from server.knowledge.store.speaker_matches import (
    IdentifiedId,
    LabelCount,
    Pending,
    StoredId,
    TitleHit,
)
from server.llm import customer
from server.memory.app.provenance import acting_as
from server.memory.domain.lineage import item_time_of, item_type_of
from server.observability import audit

log = logging.getLogger(__name__)

REWRITTEN_EVENT = "knowledge.document.rewritten"

SlackMissReason = Literal["slack_email_scope_missing", "slack_unreachable"]
# Why a document was rewritten: a person's erasure, its source's retention, or its
# namespace's attribution opt-out list.
RewriteCause = Literal["erasure", "retention", "attribution_opt_out"]
# Why a document's older versions were purged: its rewrite's cause, or the purge of a value
# its source held aside (`held_items`), whose rewrite no rewritten row records.
PurgeCause = Literal[RewriteCause, "held_purge"]

MAX_OWED_HEADS = 1000  # not a setting: past it a namespace's owed heads are not read in part
MAX_STORED_IDS = 100  # not a setting: (id, email) rows S8 answers a namespace
# not a setting: upstream ids S10 answers a namespace, chat member ids and user ids
# together; past it the person's email is a shared address (a team mailbox), whose
# accounts are other people's
MAX_IDENTIFIED_IDS = 100
# not a setting: the mirrors one preview counts worker sources' copies in, each in one
# ClickHouse statement for every 500 of its sources and, under Postgres, one more before
MAX_MIRRORS_COUNTED = 200
_COUNTS_AT_ONCE = 4  # not a setting: one request's fan-out; the ClickHouse pool bounds the total
_EMAIL_SCOPE = "users:read.email"


class OwedHeadsTooMany(Exception):
    """More heads of a namespace wait for delivery to ClickHouse than one read lists: a
    partial list would leave documents out, so the namespace is not searched."""


@dataclass(frozen=True, slots=True)
class IdentifiedIds:
    """What S10 found in the namespaces it read in full: each chat member id once per email
    whose person key its participant holds, as S8 answers an id stored beside an email;
    each user id of another kind once; and the namespaces past MAX_IDENTIFIED_IDS, which
    answer none of their ids."""

    member_ids: tuple[StoredId, ...] = ()
    upstream_ids: tuple[IdentifiedId, ...] = ()
    capped: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class OwedHead:
    source_uri: str
    revision: int
    deleted: bool
    keys: tuple[str, ...]  # the speaker keys of the map at that revision


@dataclass(frozen=True, slots=True)
class LoadedDoc:
    source_uri: str
    row: DocumentRow
    text: str
    # The stored map, or for a discussion one read from the text when none is stored or
    # the stored one is a turnless `section` map.
    turn_map: TurnMap
    tags: tuple[str, ...]
    source_names: frozenset[str]  # every `source:` tag of the head: what hold coverage tests
    source_name: str  # the first one, '' for none: attribution only
    item_type: str
    item_time: datetime | None

    @property
    def unfurled(self) -> Sections | None:
        """The pages the head quotes after its item's text (`documents.unfurl_json`), over
        `text`; None for none. A rewrite moves them, and cuts each one only its removed
        turns linked (`speaker_text.remove_turns`)."""
        raw = self.row.unfurl_json
        return Sections.from_json(raw, self.text) if raw else None


async def discussion_namespaces(
    org: str, *, limit: int, where: str = "", params: Mapping[str, Any] | None = None
) -> list[str]:
    """S0: the org's namespaces with a turn map or a discussion document, within the
    org-wide view `where` and `params` name."""
    return await store.discussion_namespaces(org, limit=limit, where=where, params=params)


async def candidate_uris(org: str, ns: str, keys: Sequence[str], *, limit: int) -> list[str]:
    """S1: the live heads whose map at their revision names one of `keys`."""
    return [u for u, _ in await store.candidate_uris(org, ns, keys, limit=limit)]


async def deleted_candidate_uris(
    org: str, ns: str, keys: Sequence[str], *, limit: int
) -> list[str]:
    """S1d: S1 for tombstone heads."""
    return [u for u, _ in await store.deleted_candidate_uris(org, ns, keys, limit=limit)]


async def candidate_count(org: str, ns: str, keys: Sequence[str], *, deleted: bool) -> int:
    """S1c: how many heads S1 (S1d with `deleted`) answers with no limit."""
    return await store.candidate_count(org, ns, keys, deleted=deleted)


async def namespaces_matching(
    org: str, namespaces: Sequence[str], keys: Sequence[str], *, limit: int
) -> set[str]:
    """S1m: the namespaces whose maps name one of `keys`, any revision."""
    return await store.namespaces_matching(org, namespaces, keys, limit=limit)


async def pending_uris(org: str, ns: str, *, limit: int) -> list[Pending]:
    """S2: discussion heads with no map, or a map with no speaker key, at their revision."""
    return await store.pending_uris(org, ns, limit=limit)


async def unchecked_counts_org(
    org: str, namespaces: Sequence[str]
) -> dict[str, dict[str, dict[str, int]]]:
    """S3m: namespace -> source tag -> head counts by what a map lacks."""
    return await store.unchecked_counts(org, namespaces)


async def top_labels(
    org: str, ns: str, *, source_names: Sequence[str], per_source: int
) -> set[str]:
    """S4t: the most common `name:` labels of each named source. A source name '' is the
    uploads, which carry no `source:` tag: S4t reads their tag as ''."""
    tags = [f"source:{n}" if n else "" for n in source_names]
    return await store.top_labels(org, ns, source_tags=tags, per_source=per_source)


async def label_counts(org: str, ns: str, labels: Sequence[str]) -> list[LabelCount]:
    """S4: the item count of each `name:` label per source, with a sample document."""
    return await store.label_counts(org, ns, labels)


async def titles_naming(
    org: str, ns: str, needles: Collection[tuple[str, ...]], *, limit: int
) -> list[TitleHit]:
    """S5: live discussion heads whose title or topic names a needle (a token sequence)."""
    return await store.titles_naming(org, ns, needles, limit=limit)


async def titles_naming_org(
    org: str, namespaces: Sequence[str], needles: Collection[tuple[str, ...]], *, limit_by: int
) -> dict[str, list[TitleHit]]:
    """S5m: S5 over every namespace of `namespaces`."""
    return await store.titles_naming_org(org, namespaces, needles, limit_by=limit_by)


async def stored_ids(
    org: str, namespaces: Sequence[str], emails: Collection[str]
) -> tuple[list[StoredId], frozenset[str]]:
    """S8: the member ids the chat maps of `namespaces` store beside one of `emails` on one
    participant, at most MAX_STORED_IDS a namespace; and the namespaces whose ids were not
    read in full. S8 reads one row past the bound a namespace: a namespace that holds it
    answers none of its rows, and no other namespace's share shrinks."""
    rows = await store.stored_ids(
        org,
        namespaces,
        sorted({e.strip().lower() for e in emails}),
        limit_by=MAX_STORED_IDS + 1,
    )
    held = Counter(r.namespace for r in rows)
    cut = frozenset(ns for ns, n in held.items() if n > MAX_STORED_IDS)
    return [r for r in rows if r.namespace not in cut], cut


async def identified_ids(
    org: str, namespaces: Sequence[str], keyed: Mapping[str, str]
) -> IdentifiedIds:
    """S10: the upstream ids the maps of `namespaces` hold on a participant whose stored
    person identity holds one of the person keys of `keyed` (person key -> the email it
    is drawn from), at most MAX_IDENTIFIED_IDS a namespace. S10 reads one id past the
    bound a namespace: a namespace that holds it answers none of its ids, and no other
    namespace's share shrinks."""
    rows = await store.identified_ids(
        org, namespaces, sorted(keyed), limit_by=MAX_IDENTIFIED_IDS + 1
    )
    held = Counter(r.namespace for r in rows)
    capped = frozenset(ns for ns, n in held.items() if n > MAX_IDENTIFIED_IDS)
    kept = [r for r in rows if r.namespace not in capped]
    return IdentifiedIds(
        member_ids=tuple(
            StoredId(r.namespace, r.id, keyed[k])
            for r in kept
            if r.kind == CHAT_KIND
            for k in r.keys
        ),
        upstream_ids=tuple(r for r in kept if r.kind != CHAT_KIND),
        capped=capped,
    )


async def owed_heads(org: str, ns: str) -> list[OwedHead]:
    """The heads of `ns`, live and tombstone, whose `loom.documents` row ClickHouse is
    still owed under the Postgres authority, each with its map's speaker keys; a head
    with no map at its revision is left out. [] under the ClickHouse authority, and when
    nothing is owed (one Postgres statement). OwedHeadsTooMany past MAX_OWED_HEADS."""
    heads = await documents_store.heads_owed_in(org, ns, limit=MAX_OWED_HEADS + 1)
    if len(heads) > MAX_OWED_HEADS:
        raise OwedHeadsTooMany(ns)
    if not heads:
        return []
    keys = await store.owed_map_keys(org, ns, [(u, r) for u, r, _ in heads])
    return [OwedHead(u, r, d, keys[u, r]) for u, r, d in heads if (u, r) in keys]


def _metadata(row: DocumentRow) -> dict[str, Any]:
    return json_object(row.metadata)


def _parsed_map(text: str, item_time: datetime | None) -> TurnMap | None:
    return drive_export_turn_map(text, item_time=item_time) or paragraph_turn_map(text)


async def loaded(org: str, ns: str, rows: Sequence[DocumentRow]) -> dict[str, LoadedDoc]:
    """Each discussion document of `rows`, heads already read, with its turn map: the
    stored one at its revision, else one read from the text (a Meet export's markers, or
    `<label>: ` paragraphs); a document with neither is left out. One statement."""
    maps = await discussion_reads.turn_maps(org, ns, [(r.source_uri, r.revision) for r in rows])
    out: dict[str, LoadedDoc] = {}
    for row in rows:
        metadata = _metadata(row)
        if not turn_mapped_doc(metadata):
            continue
        item_time = item_time_of(metadata)
        stored = maps.get((row.source_uri, row.revision))
        turn_map = stored
        # A page that is no discussion is read only by its stored map of block authors:
        # its `Name: text` paragraphs are prose, not turns.
        unmapped = stored is None or (stored.time_precision == "section" and not stored.turns)
        if unmapped and discussion_kind(metadata):
            turn_map = _parsed_map(row.content, item_time)
        if turn_map is None:
            continue
        out[row.source_uri] = LoadedDoc(
            source_uri=row.source_uri,
            row=row,
            text=row.content,
            turn_map=turn_map,
            tags=tuple(row.tags),
            source_names=source_names_of(row.tags),
            source_name=source_name_of(row.tags) or "",
            item_type=item_type_of(metadata),
            item_time=item_time,
        )
    return out


async def load_current(org: str, ns: str, uris: Sequence[str]) -> dict[str, LoadedDoc]:
    """The live head of each turn-mapped document of `uris` with its turn map: the stored
    one, else, for a discussion, one read from the text (a Meet export's markers, or
    `<label>: ` paragraphs); a document with neither is left out. Two statements; the head
    read answers a Postgres head ClickHouse does not have yet."""
    # person-only: an admin's speaker preview and erasure read the person's turns in the text
    if not uris:
        return {}
    rows = await documents_store.get_many_by_uris(org, ns, list(uris), own_write=True)
    return await loaded(org, ns, rows)


async def turn_maps(
    org: str, ns: str, pairs: Sequence[tuple[str, int]]
) -> dict[tuple[str, int], TurnMap]:
    """The stored map of each (address, revision) of `pairs` that has one, turns included:
    a version below a head, whose map a speaker erasure judges the decisions mined from it
    by. One keyed read per form field's worth of pairs (`turn_maps_many`)."""
    return await discussion_reads.turn_maps(org, ns, pairs)


async def load_deleted(org: str, ns: str, uris: Sequence[str]) -> dict[str, LoadedDoc]:
    """`load_current` for heads that are tombstones (still restorable)."""
    # person-only: an admin's speaker preview and erasure read the person's turns in the text
    if not uris:
        return {}
    rows = await documents_store.get_many_by_uris(org, ns, list(uris), include_superseded=True)
    return await loaded(org, ns, [r for r in rows if r.superseded_at is not None])


async def unpublished_heads(org: str, ns: str, uris: Sequence[str]) -> list[str]:
    """Under the Postgres authority, the sources of `uris` with a head, live or deleted,
    newer than the row the full read answers, or that it answers no row of: a head
    ClickHouse does not hold at its version, which `load_current` and `load_deleted`
    leave out until the reconcile after a ClickHouse restore publishes it. One read of
    the heads, and for those that answer one of the versions the full read finds."""
    if not uris or not pg.enabled():
        return []
    heads = await documents_store.document_heads(org, ns, list(uris), deleted=True, own_write=True)
    if not heads:
        return []
    read = await documents_store.head_facts(org, ns, sorted(heads))
    return sorted(
        u for u, head in heads.items() if int(read.get(u, {}).get("version", 0)) < head.version
    )


@dataclass(frozen=True, slots=True)
class HeadLabel:
    """What naming a document an earlier preview listed reads of its newest row."""

    title: str
    revision: int
    item_time: datetime | None
    deleted: bool


def _head_label(row: Mapping[str, Any]) -> HeadLabel:
    raw = row.get("metadata")
    metadata = raw if isinstance(raw, dict) else json_object(str(raw or ""))
    return HeadLabel(
        title=str(row.get("title") or ""),
        revision=int(row.get("revision") or 0),
        item_time=item_time_of(metadata),
        deleted=row.get("superseded_at") is not None,
    )


async def heads_of(org: str, ns: str, uris: Sequence[str]) -> dict[str, HeadLabel]:
    """The labels of the newest row of each of `uris`, a tombstone included, for naming a
    document an earlier preview listed: its title and metadata columns, never its text."""
    if not uris:
        return {}
    rows = await documents_store.head_labels(org, ns, list(uris), include_superseded=True)
    return {uri: _head_label(row) for uri, row in rows.items()}


@dataclass(frozen=True, slots=True)
class SpeakerSources:
    org: str
    slack: tuple[KnowledgeSource, ...]  # served `slack` sources
    kinds: Mapping[tuple[str, str], str]  # (ns, source name) -> kind
    # (ns, source name) of recording sources whose last pass could not read participants.
    participants_unavailable: frozenset[tuple[str, str]]
    # ns -> its live mirror -> the active sources whose per-item copies it holds
    mirrors: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    # (ns, source name) of the sources on a mirror line no longer at `mirrored` access,
    # whose copies there the switch is retiring.
    retiring: frozenset[tuple[str, str]] = frozenset()
    served: tuple[KnowledgeSource, ...] = ()  # every served source, by namespace and name
    # every active source, mirrored ones included, whose identity streams name accounts
    active: tuple[KnowledgeSource, ...] = ()
    # Namespaces whose mirror copies were not counted (MAX_MIRRORS_COUNTED): none of their
    # sources is answered, and they are not searched.
    uncounted: frozenset[str] = frozenset()


async def sources_of(org: str, namespaces: Sequence[str]) -> SpeakerSources:
    """The active sources of every namespace in one read, then, when one may keep copies in
    a mirror, the live mirrors of their namespaces in one more (`mirrors.live_mirrors`, the
    rule the sync reads), and when a recording source is, their sync states in one more.
    A mirrored source keeps its copies in its namespace's live mirror (`mirrors.homed`), so
    it is on that mirror's line. A source assigned to a worker at namespace access is on
    the line while copies a switch off `mirrored` left there wait to be retired, as the
    retirement counts them (`source_retirements.holding_at`): one read of each mirror for
    all its such sources, `_COUNTS_AT_ONCE` mirrors at once, for the first
    MAX_MIRRORS_COUNTED by namespace. A namespace whose mirror is past them is `uncounted`,
    so one previewed alone is counted whatever number of sources it holds.
    One in a namespace with no live mirror holds no copy in one, so it is on no line."""
    from server.knowledge.app import source_retirements  # its sync reaches this module

    found = await sources_store.active_sources_in(org, list(namespaces))
    may_hold = [s for s in found if s.access == MIRRORED_ACCESS or is_assigned(s)]
    homes = await mirrors.live_mirrors(org, sorted({s.namespace for s in may_hold}))
    # ns -> the ids of its worker sources at namespace access, by namespace as `found` is
    at_namespace: dict[str, list[str]] = {}
    for s in may_hold:
        if s.access != MIRRORED_ACCESS and s.namespace in homes:
            at_namespace.setdefault(s.namespace, []).append(s.source_id)
    counted = list(at_namespace)[:MAX_MIRRORS_COUNTED]
    uncounted = frozenset(at_namespace).difference(counted)
    found = [s for s in found if s.namespace not in uncounted]
    held = await bounded_gather(
        _COUNTS_AT_ONCE,
        [source_retirements.holding_at(org, homes[ns], at_namespace[ns]) for ns in counted],
    )
    left = {source_id for ids in held for source_id in ids}
    by_ns: dict[str, dict[str, list[str]]] = {}
    for s in found:
        if (code := homes.get(s.namespace)) and (
            s.access == MIRRORED_ACCESS or s.source_id in left
        ):
            by_ns.setdefault(s.namespace, {}).setdefault(code, []).append(s.name)
    recording = {(s.namespace, s.name): s.source_id for s in found if s.kind == "recording"}
    states = await sources_store.read_states_of(org, recording) if recording else {}
    unavailable = frozenset(key for key, state in states.items() if _no_participants(state))
    served_ = tuple(sorted((s for s in found if served(s)), key=lambda s: (s.namespace, s.name)))
    return SpeakerSources(
        org=org,
        slack=tuple(s for s in served_ if s.kind == "slack"),
        kinds={(s.namespace, s.name): s.kind for s in found},
        participants_unavailable=unavailable,
        mirrors={
            ns: {code: tuple(sorted(names)) for code, names in sorted(by.items())}
            for ns, by in by_ns.items()
        },
        retiring=frozenset((s.namespace, s.name) for s in found if s.source_id in left),
        served=served_,
        active=tuple(found),
        uncounted=uncounted,
    )


def _no_participants(state: Mapping[str, str]) -> bool:
    found = json_object(state.get("detail", "")).get("participants")
    return isinstance(found, dict) and found.get("state") == "unavailable"


@dataclass(frozen=True, slots=True)
class SlackFound:
    email: str
    workspace: str
    member_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SlackMiss:
    source_name: str
    reason: SlackMissReason


@dataclass(frozen=True, slots=True)
class SlackSpace:
    """A Slack workspace that answered `auth.test`: its token, the served source whose
    budget its calls draw on, and the (namespace, name) of the served sources that read
    it."""

    token: str
    drawer: KnowledgeSource
    sources: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class SlackResolution:
    by_namespace: Mapping[str, tuple[tuple[SlackFound, ...], tuple[SlackMiss, ...]]]
    # The workspaces that answered, one a team: a preview asks them its member ids' names.
    spaces: tuple[SlackSpace, ...] = ()
    # (namespace, name) of the served sources whose token opens no workspace that answered:
    # no names pass reads them, so a member id there has no known name.
    unanswered: tuple[tuple[str, str], ...] = ()

    def of_namespace(self, ns: str) -> tuple[tuple[SlackFound, ...], tuple[SlackMiss, ...]]:
        return self.by_namespace.get(ns, ((), ()))

    def found_in(self, namespaces: Iterable[str]) -> list[SlackFound]:
        """What the lookups found for the served sources of `namespaces`, each (email,
        workspace) once, by email then workspace."""
        out: dict[tuple[str, str], SlackFound] = {}
        for ns in namespaces:
            for f in self.of_namespace(ns)[0]:
                out.setdefault((f.email.lower(), f.workspace), f)
        return [out[k] for k in sorted(out)]


@dataclass
class _Workspace:
    """One Slack workspace's answers: whether its token may read emails, and the member
    id of each email it found."""

    team_id: str
    name: str
    token: str
    may_read_emails: bool
    unreachable: bool = False
    found: dict[str, str] = field(default_factory=dict)


def _workspace_name(auth: slack.SlackAuth) -> str:
    host = auth.url.removeprefix("https://").split(".", 1)[0]
    return host or auth.team_id


def _left(deadline: float) -> float:
    """The seconds left before `deadline`, a `time.monotonic()`."""
    return max(0.0, deadline - time.monotonic())


async def _workspace(token: str, drawer: KnowledgeSource, deadline: float) -> _Workspace | None:
    """The token's workspace, drawn on `drawer`'s budget by `deadline`; None when Slack did
    not answer by then, refused the token or its budget refused the call."""
    try:
        with source_draw.live_scope(drawer, deadline=deadline):
            async with asyncio.timeout(_left(deadline)):
                auth = await slack.auth_test(token)
    except Exception as e:  # noqa: BLE001 — an unanswered Slack is a line, never a failed preview
        log.info("speaker preview: auth.test failed: %s", type(e).__name__)
        return None
    return _Workspace(auth.team_id, _workspace_name(auth), token, _EMAIL_SCOPE in auth.scopes)


async def _look_up(
    ws: _Workspace, emails: Sequence[str], drawer: KnowledgeSource, deadline: float
) -> None:
    """Each email's member id, while the token may read emails, drawn on `drawer`'s
    budget by `deadline`. A failure is never "no member": the workspace reads unreachable,
    and a 429, a refused draw, an outage or the deadline ends its lookups."""
    if not ws.may_read_emails:
        return
    with source_draw.live_scope(drawer, deadline=deadline):
        for email in emails:
            try:
                async with asyncio.timeout(_left(deadline)):
                    member = await slack.lookup_by_email(ws.token, email)
            except ValueError:
                continue  # an address Slack does not take matches no member
            except Exception as e:  # noqa: BLE001 — a failed or late lookup is a line, never a deletion signal
                log.info("speaker preview: users.lookupByEmail failed: %s", type(e).__name__)
                ws.unreachable = True
                return
            if member:
                ws.found[email] = member


def _tokens(srcs: SpeakerSources) -> dict[str, list[KnowledgeSource]]:
    """token -> the served Slack sources it reads; a credential that no longer opens, or
    holds no bot token, reads nothing."""
    out: dict[str, list[KnowledgeSource]] = {}
    for src in srcs.slack:
        credential = credential_of(src, warn=False)
        if not credential:
            continue
        try:
            out.setdefault(slack.parse_credential(credential), []).append(src)
        except slack.TokenRefused:
            continue
    return out


async def resolve_slack_org(
    srcs: SpeakerSources, emails: Iterable[str], *, names_wanted: bool = False, deadline: float
) -> SlackResolution:
    """Each email's member id in each Slack workspace the namespaces' served sources
    read, and the workspaces that answered (`spaces`): `auth.test` once per token, a lookup
    once per (workspace, email), workspaces side by side, every call by `deadline` (a
    `time.monotonic()`). With no email nothing is asked, unless `names_wanted` (member ids
    given, whose names the workspaces are asked next), when only `auth.test` is. A source
    whose token cannot read emails, or whose workspace did not answer, is a miss of its
    namespace; one whose workspace did not answer, or that holds no usable token, is
    `unanswered`. A token's calls draw from the budget of the served source with the
    lowest id that holds it, one its admin did not pause first. A paused source's token is
    still asked, since an erasure must not lose a person's member ids to a pause."""
    wanted = sorted(set(emails))
    if not wanted and not names_wanted:
        return SlackResolution({})
    tokens = _tokens(srcs)
    read = {(s.namespace, s.name) for held in tokens.values() for s in held}
    unanswered = {(s.namespace, s.name) for s in srcs.slack} - read
    if not tokens:
        return SlackResolution({}, unanswered=tuple(sorted(unanswered)))
    drawers = {
        token: min(held, key=lambda s: (s.paused, s.source_id)) for token, held in tokens.items()
    }
    answers = await asyncio.gather(
        *(_workspace(token, drawers[token], deadline) for token in tokens)
    )
    spaces = dict(zip(tokens, answers, strict=True))
    teams: dict[str, _Workspace] = {}
    for ws in spaces.values():
        if ws is not None:
            teams.setdefault(ws.team_id, ws)
    if wanted:
        await asyncio.gather(
            *(_look_up(ws, wanted, drawers[ws.token], deadline) for ws in teams.values())
        )
    found: dict[str, dict[tuple[str, str], SlackFound]] = {}
    missed: dict[str, list[SlackMiss]] = {}
    reading: dict[str, list[tuple[str, str]]] = {}  # team -> (ns, name) of its sources
    for token, sources in tokens.items():
        asked = spaces[token]
        team = teams[asked.team_id] if asked is not None else None
        if team is not None:
            reading.setdefault(team.team_id, []).extend((s.namespace, s.name) for s in sources)
        else:
            unanswered.update((s.namespace, s.name) for s in sources)
        for src in sources if wanted else ():
            if miss := _miss(team):
                missed.setdefault(src.namespace, []).append(SlackMiss(src.name, miss))
            if team is None:
                continue
            for email, member in sorted(team.found.items()):
                found.setdefault(src.namespace, {})[team.team_id, email] = SlackFound(
                    email, team.name, (member,)
                )
    return SlackResolution(
        {
            ns: (tuple(found.get(ns, {}).values()), tuple(missed.get(ns, ())))
            for ns in sorted(set(found) | set(missed))
        },
        tuple(
            SlackSpace(ws.token, drawers[ws.token], tuple(sorted(reading[team_id])))
            for team_id, ws in sorted(teams.items())
        ),
        tuple(sorted(unanswered)),
    )


def _miss(team: _Workspace | None) -> SlackMissReason | None:
    if team is None or team.unreachable:
        return "slack_unreachable"
    return None if team.may_read_emails else "slack_email_scope_missing"


__all__ = [
    "MAX_OWED_HEADS",
    "HeadLabel",
    "IdentifiedId",
    "IdentifiedIds",
    "LabelCount",
    "LoadedDoc",
    "OwedHead",
    "OwedHeadsTooMany",
    "Pending",
    "SlackFound",
    "SlackMiss",
    "SlackResolution",
    "SlackSpace",
    "SpeakerSources",
    "StoredId",
    "TitleHit",
    "candidate_count",
    "candidate_uris",
    "deleted_candidate_uris",
    "discussion_namespaces",
    "heads_of",
    "identified_ids",
    "label_counts",
    "load_current",
    "load_deleted",
    "loaded",
    "namespaces_matching",
    "owed_heads",
    "pending_uris",
    "resolve_slack_org",
    "sources_of",
    "stored_ids",
    "titles_naming",
    "titles_naming_org",
    "top_labels",
    "unchecked_counts_org",
]


# ---- What a speaker erasure's saga and release do to the documents it found ----


class SpeakerTurnsRunning(Exception):
    """Sync turns that read the suppression entries before the saga wrote them still run
    past the wait's bound: the step runs again."""


class SpeakerHeadsUnpublished(Exception):
    """Documents of a namespace that a step records as gone or removes have a head
    ClickHouse does not hold at its version: the step waits for the reconcile after a
    ClickHouse restore to publish them or, for a document whose privacy removal is
    purged, for the reconcile after a Postgres restore to delete its head."""

    def __init__(self, namespace: str, count: int) -> None:
        super().__init__(
            f"{count:,} documents of {quoted_name(namespace)} have a head ClickHouse does not "
            "hold; `loom reconcile --restored clickhouse --point <time> --apply` publishes them "
            "or, for a document whose privacy removal is purged, "
            "`loom reconcile --restored postgres --point <time> --apply` deletes its head"
        )


async def _funnel[T](org: str, ns: str, uris: Sequence[str], call: Awaitable[T]) -> T:
    """`call`, a write of the removal funnel for an erasure. The funnel's refusal over a
    head ClickHouse does not hold at its version (`HeadUnpublished` or `HeadMoved`,
    worded for the caller of a delete) is raised as `SpeakerHeadsUnpublished`, with the
    documents of `uris` that have such a head counted (`unpublished_heads`), at least
    the refused one."""
    try:
        return await call
    except HeadMoved as e:
        waiting = 0
        for part in ch_params.chunks(sorted(uris)):
            waiting += len(await unpublished_heads(org, ns, part))
        raise SpeakerHeadsUnpublished(ns, max(waiting, 1)) from e


@dataclass(frozen=True, slots=True)
class Rewritten:
    written: bool  # a new revision stored (or committed, its publication pending)
    conflict: bool  # the head moved since the load: nothing stored
    revision: int
    turns_removed: int
    participants_removed: int
    retitled: bool
    leaked: bool = False  # the post-condition refused the write
    # Committed over the version read, its delivery to ClickHouse still owed.
    pending: bool = False


async def matching_by_hash(
    org: str,
    ns: str,
    person: HashedPerson,
    *,
    name_only: bool,
    deleted: bool = False,
    limit: int,
    after: str = "",
) -> list[str]:
    """S6: the heads of `ns` whose map names the person by email, Slack id or upstream id,
    or (`name_only`) by a name alone, by address after `after`."""
    found = await store.matching_by_hash(
        org,
        ns,
        prefix=key_prefix(org),
        emails=person.emails,
        slack_ids=person.slack_ids,
        names=person.names,
        uids=person.uids,
        name_only=name_only,
        deleted=deleted,
        limit=limit,
        after=after,
    )
    return [u for u, _ in found]


async def named_in_any_version(
    org: str, ns: str, person: HashedPerson, *, limit: int, after: str = ""
) -> list[str]:
    """S6a: the addresses of `ns` any stored version of which names the person by email,
    Slack id or upstream id, whatever its head holds now, by address after `after`."""
    return await store.named_in_any_version(
        org,
        ns,
        prefix=key_prefix(org),
        hashes=person.emails | person.slack_ids | person.uids,
        limit=limit,
        after=after,
    )


RETAINED_ROWS = 64  # not a setting: rows below a head the saga's rewrite reads an address
RETAINED_ROW_BYTES = 1_000_000  # not a setting: bytes of one such row it reads
# not a setting: bytes one read of a page's copies carries, whatever its addresses hold
RETAINED_READ_BYTES = 8_000_000


async def retained_copies(
    org: str,
    ns: str,
    heads: Mapping[str, LoadedDoc | None],
    runs: Mapping[str, Collection[str]],
) -> dict[str, Copies]:
    """What each address of `heads` (address -> its head, live or deleted, None for none)
    still holds below its head of the runs `runs` names for it (its passages' `runs`), as
    `Copies`: an address no row holds holds none. A read that stopped short (RETAINED_ROWS
    rows, a row past RETAINED_ROW_BYTES, the rows past RETAINED_READ_BYTES for the page)
    is `partial`, which `speaker_match.gone` reads as a copy that may hold the passage."""
    floors = {u: (d.row.revision, d.row.version) if d else None for u, d in heads.items()}
    # not served: only the run hashes a copy holds and whether any holds text leave
    found = await store.retained_text(
        org, ns, floors, per=RETAINED_ROWS, cap=RETAINED_ROW_BYTES, total=RETAINED_READ_BYTES
    )

    def judged() -> dict[str, Copies]:
        return {
            u: Copies.of(org, texts, runs.get(u, ()), partial=partial)
            for u, (texts, partial) in found.items()
        }

    # Off the event loop: a page's copies hash up to RETAINED_READ_BYTES of text.
    copies = await asyncio.to_thread(judged) if found else {}
    return {u: copies.get(u, Copies()) for u in heads}


async def source_kinds(org: str, namespaces: Sequence[str]) -> list[str]:
    """The kinds of the active sources of `namespaces`, sorted, in one read: the upstream
    systems that keep their own originals of what a speaker erasure there removes."""
    return sorted({s.kind for s in await sources_store.active_sources_in(org, list(namespaces))})


class VersionHead(NamedTuple):
    """An address's head, a deleted one included: its revision and its document's id."""

    revision: int
    doc_id: str


async def version_head_ids(org: str, ns: str, uris: Sequence[str]) -> dict[str, VersionHead]:
    """Each address's head, a deleted one included, with the id of its document: a
    document written at the address since has another; an address with no row is absent."""
    if not uris:
        return {}
    facts = await document_state.head_facts(org, ns, uris)
    return {u: VersionHead(f.revision, f.doc_id) for u, f in facts.items()}


async def version_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, int]:
    """Each address's head revision, which the versions below it are purged under; an
    address with no row is absent."""
    return {u: h.revision for u, h in (await version_head_ids(org, ns, uris)).items()}


async def head_titles(org: str, ns: str, uris: Sequence[str]) -> dict[str, str]:
    """The title of each live head of `uris`; [] reads nothing."""
    # not served: only each head's title leaves it
    out: dict[str, str] = {}
    wanted = sorted(set(uris))
    for i in range(0, len(wanted), 20):
        rows = await documents_store.get_many_by_uris(org, ns, wanted[i : i + 20], own_write=True)
        out.update({r.source_uri: r.title for r in rows if r.superseded_at is None})
    return out


def _bodies(d: LoadedDoc, turn_ids: Collection[int]) -> tuple[list[str], list[str]]:
    """The bodies of the removed turns and of the kept ones."""
    wanted = set(turn_ids)
    removed = [turn_body(d.text, t) for t in d.turn_map.turns if t.turn_id in wanted]
    kept = [turn_body(d.text, t) for t in d.turn_map.turns if t.turn_id not in wanted]
    return removed, kept


async def rewrite_document(
    org: str,
    ns: str,
    d: LoadedDoc,
    m: DocMatch,
    retitle_at: datetime | None,
    *,
    erasure_id: str,
    actor: str,
) -> Rewritten:
    """A new revision of `d` without the person's turns and participants (and with a
    neutral title when `retitle_at`), stored by `store_rewrite`. A removed author takes
    `source_author` and their `author:` tag with them (`kinds.author_kept`). Nothing is
    stored when the item's new text, title or topic still holds a removed turn's 8-word
    run; the pages the text still quotes are their hosts' words, not a turn's."""
    r = speaker_text.remove_turns(
        d.text,
        d.turn_map,
        d.row.title,
        turn_ids=m.turn_ids,
        participants=m.participants,
        retitle_at=retitle_at,
        unfurled=d.unfurled,
    )
    removed, kept = _bodies(d, m.turn_ids)
    own = r.unfurled.item_text(r.text) if r.unfurled is not None else r.text
    leaks = leaked_windows([own, r.title, r.turn_map.topic], removed, kept)
    if leaks:
        log.warning(
            "speaker rewrite refused: %d removed windows survive (erasure %s)", leaks, erasure_id
        )
        return Rewritten(False, False, d.row.revision, 0, 0, False, leaked=True)
    metadata, tags = kinds.author_kept(json_object(d.row.metadata), d.row.tags, r.turn_map)
    return await store_rewrite(
        org,
        ns,
        d,
        r,
        cause="erasure",
        run_id=erasure_id,
        actor=actor,
        review_route="internal:erasure",
        metadata=metadata,
        tags=tags,
    )


@dataclass(frozen=True, slots=True)
class StoredRevision:
    written: bool  # stored, or committed with its publication pending
    # The new revision once written; else the head's, or the one the funnel answered.
    revision: int
    pending: bool = False  # committed over the version read, its delivery still owed


async def store_revision(
    row: DocumentRow,
    content: str,
    *,
    review_route: str,
    writer: str,
    title: str | None = None,
    description: str | None = None,
    tags: Sequence[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
    turn_map: TurnMap | None = None,
    hidden: HiddenMarks | None = None,
    carry_original: bool = False,
    unfurled: Sections | None | Carry = CARRY,
) -> StoredRevision:
    """`content` stored as the next revision of the head `row` through the document
    funnel, as the writer the head had when a source owns it, else as `writer`, and
    checked against the version read (`read_version`), so a write since is never
    overwritten: that, or an answer that stored nothing, is not written. `title`,
    `description`, `tags` and `metadata` replace the head's (default: the head's own).
    `unfurled`: the head's quoted sections moved onto `content`, None for none; left out,
    the write carries them as `unfurl.carried` does."""
    org, ns = row.org, row.namespace
    body = KnowledgeUpsertInput(
        org=org,
        namespace=ns,
        source_uri=row.source_uri,
        content=content,
        title=row.title if title is None else title,
        description=row.description if description is None else description,
        tags=list(row.tags if tags is None else tags),
        metadata=dict(metadata) if metadata is not None else json_object(row.metadata),
        agent=row.agent,
        session_id=row.session_id,
        source_class=row.source_class or None,
    )
    stamp = {
        "agent": row.agent or "-",
        "user_id": row.user_id or "-",
        "session_id": row.session_id or "-",
        "actor": row.actor if row.actor in SOURCE_METADATA_OWNERS else writer,
        "source_class": row.source_class or "asserted",
    }
    try:
        with acting_as(stamp["actor"]), customer.for_org(org, namespace=ns):
            out = await writes.handle_knowledge_upsert(
                body,
                stamp=stamp,
                carry_original=carry_original,
                turn_map=turn_map,
                hidden=hidden,
                unfurled=unfurled,
                read_version=row.version,
                permissions=access_list.from_json(row.access_json),
                duplicate_hints=False,
                review_route=review_route,
                # Its source's screen, where a refuse policy masks: a rewrite that stored
                # nothing would leave the words it removes.
                rewrite=True,
            )
    except HeadMoved:
        return StoredRevision(False, row.revision)
    except PublicationPending:
        return StoredRevision(True, row.revision + 1, pending=True)  # the worker publishes it
    if not out.written:
        # Stored nothing (a writer won the source, or the write was held): the caller
        # reads the head again, as after a move.
        return StoredRevision(False, int(out.revision or row.revision))
    return StoredRevision(True, int(out.revision or row.revision + 1))


async def store_rewrite(
    org: str,
    ns: str,
    d: LoadedDoc,
    r: speaker_text.Rewrite,
    *,
    cause: RewriteCause,
    run_id: str,
    actor: str,
    review_route: str,
    metadata: Mapping[str, Any] | None = None,
    description: str | None = None,
    tags: Sequence[str] | None = None,
    writer: str = SPEAKER_ERASURE_ACTOR,
) -> Rewritten:
    """`r` stored as a new revision of `d` (`store_revision`, as `writer` unless a source
    owns it): unguarded, so a participant-only plan stores its reduced map. A write since,
    or an answer that stored nothing, is a `conflict`, audited as nothing; a stored one is
    audited (`audit_rewritten`). `metadata`, `description` and `tags` replace the head's
    (default: its metadata, a description of the new text, and its tags); the quoted
    sections are `r`'s (`speaker_text.Rewrite.unfurled`)."""
    stored = await store_revision(
        d.row,
        r.text,
        title=r.title,
        description=convert.description_of(r.text) if description is None else description,
        tags=tags,
        metadata=metadata,
        turn_map=r.turn_map,
        review_route=review_route,
        writer=writer,
        unfurled=r.unfurled,
    )
    if not stored.written:
        return Rewritten(False, True, stored.revision, 0, 0, False)
    await audit_rewritten(org, ns, d, r, cause=cause, run_id=run_id, actor=actor)
    return Rewritten(
        True,
        False,
        stored.revision,
        r.turns_removed,
        r.participants_removed,
        r.retitled,
        pending=stored.pending,
    )


async def audit_rewritten(
    org: str,
    ns: str,
    d: LoadedDoc,
    r: speaker_text.Rewrite,
    *,
    cause: RewriteCause,
    run_id: str,
    actor: str,
) -> None:
    """One `knowledge.document.rewritten` row for a stored rewrite, naming its erasure
    (`erasure_id`) or its retention or opt-out pass (`pass_id`); never a title or a word
    of the text."""
    id_key = "erasure_id" if cause == "erasure" else "pass_id"
    await audit.emit_many(
        REWRITTEN_EVENT,
        org=org,
        namespace=ns,
        actor=actor,
        subjects=[
            {
                "address_sha256": address_sha256(d.source_uri),
                "cause": cause,
                id_key: run_id,
                "turns": r.turns_removed,
                "participants": r.participants_removed,
                "retitled": r.retitled,
            }
        ],
    )


async def purge_older_versions(
    org: str,
    ns: str,
    below: Mapping[str, int],
    *,
    pass_id: str,
    actor: str,
    cause: PurgeCause = "erasure",
) -> PurgeResult:
    """Every version below each address's head (`below`), clean later ones included, and
    a `knowledge.document.purged` row naming `cause`, `older_versions` and `pass_id` (the
    id of the erasure, run or held item that purged) for each address done: the head
    stays. An erasure's receipt counts the content keys the purge deletes."""
    if not below:
        return PurgeResult(done=[], left=[], statements=0)
    res = await document_purge.purge_documents(
        org,
        ns,
        sorted(below),
        below_revision=dict(below),
        vectors="now",
        sagas=[pass_id] if cause == "erasure" else [],
    )
    await removal_audit.audit_removed(
        [_removed_row(org, ns, u, cause, older_versions=True) for u in res.done],
        event_type=removal_audit.PURGED,
        pass_id=pass_id,
        actor=actor,
    )
    return res


# The floor a purge of an address with no head reads: every version, none spared.
HEADLESS = document_purge.FULL - 1


async def purge_headless(
    org: str, ns: str, uris: Sequence[str], *, pass_id: str, actor: str
) -> PurgeResult:
    """Every version of each address of `uris`, read with no head: what is left below
    where a head would be. A head written since stays (`purge_older_versions` floors a
    live head at its revision)."""
    return await purge_older_versions(
        org, ns, dict.fromkeys(uris, HEADLESS), pass_id=pass_id, actor=actor
    )


async def erased_residue(org: str, ns: str, uris: Sequence[str]) -> dict[str, int]:
    """The rows still stored of addresses whose every copy of the person's words a
    speaker erasure purged: below a live head, and every row of an address with none."""
    heads = await version_heads(org, ns, uris)
    return await version_residue(org, ns, {u: heads.get(u, HEADLESS) for u in uris})


async def version_residue(org: str, ns: str, below: Mapping[str, int]) -> dict[str, int]:
    """The rows still stored below each address's head, per table."""
    if not below:
        return {}
    return await document_purge.residue(org, ns, sorted(below), below_revision=dict(below))


def _removed_row(
    org: str, ns: str, uri: str, cause: PurgeCause = "erasure", *, older_versions: bool = False
) -> removal_audit.RemovedRow:
    return removal_audit.RemovedRow(
        org=org,
        namespace=ns,
        source_uri=uri,
        item_type="",
        item_time=None,
        cause=cause,
        source_name="",
        mechanism=cause,
        older_versions=older_versions,
    )


async def remove_deleted(
    org: str, ns: str, docs: Mapping[str, str], *, erasure_id: str, held: HeldSet
) -> document_removals.RemoveResult:
    """A privacy removal record (cause `erasure`) for each deleted document of `docs`
    (address -> the doc_id read at its head), so `knowledge.restore` answers it purged and
    the whole purge may run. An address whose head is another document by now is left
    alone and answered in `moved`: the removal record names the head it finds, and the
    erasure's one record of the address would name what was written there since.
    `SpeakerHeadsUnpublished` when the funnel refuses the call over a head ClickHouse
    does not hold at its version."""
    if not docs:
        return document_removals.RemoveResult()
    return await _funnel(
        org,
        ns,
        sorted(docs),
        document_removals.privacy_remove(
            org,
            ns,
            sorted(docs),
            cause="erasure",
            source=None,
            pass_id=erasure_id,
            actor=SPEAKER_ERASURE_ACTOR,
            held=held,
            decided=document_removals.decided_for(None, "erasure"),
            expected=docs,
        ),
    )


def _erasure_records(
    records: Mapping[str, Sequence[Removal]], docs: Mapping[str, str]
) -> dict[str, Removal]:
    out: dict[str, Removal] = {}
    for uri, doc_id in docs.items():
        r = privacy_removal(records.get(uri, ()), doc_id)
        if r is not None:
            out[uri] = r
    return out


async def purge_deleted(
    org: str, ns: str, docs: Mapping[str, str], *, erasure_id: str, actor: str
) -> PurgeResult:
    """The whole purge of each deleted document (address -> the doc_id its removal record
    names): every version and copy of that document, what was written at the address
    since kept. Records go `purged` and each address done gets a purged audit row; an
    address restored before its record joins `left` after a tombstone again, and
    `SpeakerHeadsUnpublished` is raised when the funnel refuses that tombstone over a
    head ClickHouse does not hold at its version."""
    if not docs:
        return PurgeResult(done=[], left=[], statements=0)
    records = await document_removals.removed_records_of(org, ns, sorted(docs))
    by_uri = _erasure_records(records, docs)
    wanted = sorted(by_uri)
    if not wanted:
        return PurgeResult(done=[], left=sorted(docs), statements=0)
    removed_at = {u: r.changed_at for u, r in by_uri.items() if r.changed_at is not None}
    removed_ids = {u: {docs[u]} for u in wanted}
    res = await document_purge.purge_documents(
        org,
        ns,
        wanted,
        removed_doc_ids=removed_ids,
        removed_at=removed_at,
        vectors="now",
        sagas=[erasure_id],
    )
    if res.unremoved:
        again = [by_uri[u] for u in res.unremoved if u in by_uri]
        await _funnel(
            org,
            ns,
            res.unremoved,
            document_removals.tombstone_again(
                org, ns, again, actor=SPEAKER_ERASURE_ACTOR, pass_id=erasure_id
            ),
        )
    done = [u for u in res.done if u not in set(res.unremoved)]
    open_records = [by_uri[u] for u in done if by_uri[u].state == "removed"]
    await document_removals.set_state(org, ns, open_records, "purged", pass_id=erasure_id)
    await removal_audit.audit_removed(
        [_removed_row(org, ns, u) for u in done],
        event_type=removal_audit.PURGED,
        pass_id=erasure_id,
        actor=actor,
    )
    left = sorted({*res.left, *res.unremoved, *(set(docs) - set(wanted))})
    return PurgeResult(done=done, left=left, statements=res.statements)


async def unrecorded_removals(org: str, ns: str, docs: Mapping[str, str]) -> set[str]:
    """The addresses of `docs` (address -> a deleted document's doc_id) that hold no
    privacy record of that document: its removal was never written."""
    if not docs:
        return set()
    records = await document_removals.removed_records_of(org, ns, sorted(docs))
    return set(docs) - set(_erasure_records(records, docs))


async def deleted_residue(org: str, ns: str, docs: Mapping[str, str]) -> dict[str, int]:
    """What a deleted document's removal left: `loom.documents` counts an address with no
    privacy record of its doc_id (restorable still), and each table the rows of that
    document still stored."""
    if not docs:
        return {}
    records = await document_removals.removed_records_of(org, ns, sorted(docs))
    by_uri = _erasure_records(records, docs)
    return await _removal_residue(org, ns, by_uri, len(docs) - len(by_uri))


async def _removal_residue(
    org: str, ns: str, by_uri: Mapping[str, Removal], missing: int
) -> dict[str, int]:
    """What the privacy records `by_uri` left: `missing` addresses counted in
    `loom.documents`, and in each table the rows of the doc_id a record names still
    stored (`versions:<table>`)."""
    out: dict[str, int] = {}
    if missing:
        out["loom.documents"] = missing
    if by_uri:
        removed_at = {u: r.changed_at for u, r in by_uri.items() if r.changed_at is not None}
        left = await document_purge.residue(
            org,
            ns,
            sorted(by_uri),
            removed_doc_ids={u: {r.doc_id} for u, r in by_uri.items()},
            removed_at=removed_at,
        )
        for table, n in left.items():
            if n:
                out[f"versions:{table}"] = out.get(f"versions:{table}", 0) + n
    return out


# ---- Documents derived from a person's items ----


async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, DocumentRow]:
    """The newest row of each document of `uris`, of any kind, with its title and text,
    a deleted one too (`superseded_at` set: its writer's delete left it restorable): what
    a person erasure judges a document built from the person's items by. Read 20 at a
    time; the head read answers a Postgres head ClickHouse does not have yet."""
    # person-only: an admin's person preview and erasure judge the text of a derived page
    out: dict[str, DocumentRow] = {}
    wanted = sorted(set(uris))
    for i in range(0, len(wanted), 20):
        rows = await documents_store.get_many_by_uris(
            org, ns, wanted[i : i + 20], include_superseded=True, own_write=True
        )
        out.update((r.source_uri, r) for r in rows)
    return out


# The read whose hidden passages a served head's text is counted under.
_LISTING_OP = "erasure.speaker_preview"


@dataclass(frozen=True, slots=True)
class ServedHead:
    """A live head as a read of its namespace serves it to the caller."""

    row: DocumentRow  # its stored text in `row.content`: what the person is matched in
    # A head the read withholds: a copy every read withholds while its source's connection
    # is unverified, or a row the caller's label scope leaves out. No text is served.
    withheld: bool = False

    def served(self) -> str:
        """The text the preview's listing serves a head not withheld: the stored one
        without the passages its original hid (`hidden_reads.served`)."""
        r = self.row
        return hidden_reads.served(r.content, r.hidden_json, r.hidden_visible, op=_LISTING_OP).text


async def served_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, ServedHead]:
    """`derived_heads` as a read of `ns` serves them to its caller: a copy every read
    withholds (`copy_freshness`) and a row the caller's label scope leaves out
    (`label_scope.admits`, as `knowledge.get` asks it) are `withheld`."""
    heads = await derived_heads(org, ns, uris)
    if not heads:
        return {}
    fresh = set(await copy_freshness.served(org, ns, sorted(heads)))
    label = await label_scope.scope(org, [ns])
    return {
        u: ServedHead(h, withheld=u not in fresh or not label_scope.admits(h, label))
        for u, h in heads.items()
    }


async def erase_derived(
    org: str, ns: str, revisions: Mapping[str, int | None], *, erasure_id: str, held: HeldSet
) -> tuple[PurgeResult, list[str]]:
    """Every version and copy of each document of `revisions` (address -> the revision
    its erasure judged, None for whatever its head is now; at most
    `document_purge.MAX_ADDRESSES` addresses) whose head is still that revision, or is
    gone: a privacy removal record (cause `erasure`) that takes the head out of every
    read, then the whole purge (`purge_deleted`). Each record of a document a source syncs
    names that source and how the erasure was decided for it (`decided_for(source,
    "erasure")`), so a later sync of the same item is judged by the keep-out entry, not
    written back as new. A document a hold covers gets a `deferred` record and stays, in
    `left`; the caller records a wait for it rather than naming it here. Also answers the
    addresses whose head a write has moved past the judged revision, left untouched: the
    erasure never judged that text. `SpeakerHeadsUnpublished` when the funnel refuses a
    removal over a head ClickHouse does not hold at its version."""
    if not revisions:
        return PurgeResult(done=[], left=[], statements=0), []
    facts = await document_state.head_facts(org, ns, sorted(revisions))
    revised = sorted(
        u for u, f in facts.items() if revisions[u] is not None and f.revision != revisions[u]
    )
    by_source: dict[str, list[str]] = {}
    for uri in sorted(set(revisions) - set(revised)):
        head = facts.get(uri)
        name = source_name_of(head.tags) if head is not None else None
        by_source.setdefault(name or "", []).append(uri)
    done: list[str] = []
    left: list[str] = []
    statements = 0
    for name, group in sorted(by_source.items()):
        src = await sources_store.get_source(org, ns, name) if name else None
        removed = await _funnel(
            org,
            ns,
            group,
            document_removals.privacy_remove(
                org,
                ns,
                group,
                cause="erasure",
                source=src,
                pass_id=erasure_id,
                actor=SPEAKER_ERASURE_ACTOR,
                held=held,
                decided=document_removals.decided_for(src, "erasure"),
            ),
        )
        docs = {u: facts[u].doc_id for u in removed.removed if u in facts}
        res = await purge_deleted(org, ns, docs, erasure_id=erasure_id, actor=SPEAKER_ERASURE_ACTOR)
        done += res.done
        left += [*res.left, *removed.deferred]
        statements += res.statements
    return PurgeResult(done=sorted(done), left=sorted(set(left)), statements=statements), revised


async def derived_residue(
    org: str, ns: str, uris: Sequence[str], *, erasure_id: str
) -> dict[str, int]:
    """What the erasure `erasure_id` left of each erased derived document of `uris`, as
    `deleted_residue` counts it, for the doc_id the newest privacy record that erasure
    wrote names (the head its removal took, which a writer may have revised since the
    erasure judged it), else the newest of any pass's (another removal took the document
    first, so this one found nothing to record). An address with no privacy record
    counts in `loom.documents` while a head is stored there."""
    wanted = sorted(set(uris))
    if not wanted:
        return {}
    records = await document_removals.removed_records_of(org, ns, wanted)
    by_uri: dict[str, Removal] = {}
    for u in wanted:
        found = records.get(u, ())
        own = [r for r in found if r.pass_id == erasure_id]
        if (r := privacy_removal(own, None) or privacy_removal(found, None)) is not None:
            by_uri[u] = r
    unrecorded = [u for u in wanted if u not in by_uri]
    stored = await document_state.head_facts(org, ns, unrecorded) if unrecorded else {}
    return await _removal_residue(org, ns, by_uri, len(stored))


def revision_plan_of(
    revisions: Mapping[str, Sequence[int]],
    versions: Mapping[str, Sequence[int]],
    parses: Mapping[str, Sequence[int]],
) -> document_purge.RevisionPlan:
    """The plan of a revision purge as a caller recorded it before the purge: what
    `revision_residue` counts after it."""
    return document_purge.RevisionPlan(
        pairs=sorted((u, int(r)) for u, rs in revisions.items() for r in rs),
        vpairs=sorted((u, int(v)) for u, vs in versions.items() for v in vs),
        ppairs=sorted((u, int(v)) for u, vs in parses.items() for v in vs),
    )


async def revision_plan(
    org: str, ns: str, revisions: Mapping[str, Sequence[int]]
) -> document_purge.RevisionPlan:
    """The revisions of `revisions` below each head and the versions their rows carry,
    read before a purge: `purge_revisions` deletes exactly these."""
    return await document_purge.revision_plan(org, ns, revisions)


# The addresses one `purge_revisions` call takes.
PURGE_ADDRESSES_MAX = document_purge.MAX_ADDRESSES


async def purge_revisions(
    org: str, ns: str, revisions: Mapping[str, Sequence[int]], *, pass_id: str, actor: str
) -> document_purge.RevisionPlan:
    """The named revisions below each document's head (address -> revisions), every row
    that holds them, and a `knowledge.document.purged` row (`older_versions`) for each
    address that lost one: the head and the revisions not named stay. `pass_id` is the
    erasure's, whose receipt counts the content keys the purge rotates."""
    plan = await document_purge.purge_revisions(org, ns, revisions, sagas=[pass_id])
    await removal_audit.audit_removed(
        [_removed_row(org, ns, u, older_versions=True) for u in sorted({u for u, _ in plan.pairs})],
        event_type=removal_audit.PURGED,
        pass_id=pass_id,
        actor=actor,
    )
    return plan


async def revision_residue(org: str, ns: str, plan: document_purge.RevisionPlan) -> dict[str, int]:
    """The rows of a revision purge's plan still stored, per table."""
    return await document_purge.revision_residue(org, ns, plan)


async def running_turns(org: str, namespaces: Sequence[str]) -> dict[str, tuple[str, datetime]]:
    """The turn lease of every source of `namespaces` (any kind, active or not) a live
    holder keeps now: lease name -> (holder, acquired_at)."""
    out: dict[str, tuple[str, datetime]] = {}
    with sequential_reads():
        found = await sources_store.sources_in(org, sorted(set(namespaces)))
        for ns, name in found:
            lease = turn_lease_name(org, ns, name)
            h = await sources_store.turn_holder(lease)
            if h is not None and not h.stale:
                out[lease] = (h.holder, h.acquired_at)
    return out


async def wait_turns_end(
    running: Mapping[str, tuple[str, datetime]], *, deadline: float, poll_s: float
) -> None:
    """Return once none of `running` is still held by the same turn (ended, lapsed, or
    taken by a later one, which read the entries); SpeakerTurnsRunning past `deadline`."""
    left = dict(running)
    while left:
        for lease, held in list(left.items()):
            h = await sources_store.turn_holder(lease)
            if h is None or h.stale or (h.holder, h.acquired_at) != held:
                del left[lease]
        if not left:
            return
        if time.monotonic() >= deadline:
            raise SpeakerTurnsRunning(f"{len(left)} sync turns still running")
        await asyncio.sleep(poll_s)
