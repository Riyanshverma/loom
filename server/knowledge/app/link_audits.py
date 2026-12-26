"""Extractor audits (docs/architecture/links.md#extractor-audits): a namespace admin
draws samples of the live links of one reference extractor version of a source, each
with the match that asserted it and both ends, and labels each correct or incorrect.
The labels' Wilson interval decides the authority the version's links serve at, wherever
links are read: every link read binds the versions that serve strong
(`downgrade_for`, through `item_links_read.scope_for`), and any other extractor row reads
as a lead.

The serving index (`serving_index`) is every current extractor version of an org's active
sources with its audit, kept 30 s per replica: a label reads this replica's entry again
behind its links reads, and the others follow within that time. A read takes the sources,
their profiles and the labels, the profiles in one statement for each batch of sources
`source_profile.read_org` takes, so its cost grows with the org's sources; an index half
its life old is read again behind the links reads that still take it, so only a missing
one is read on their path. Namespace admins are listed the lead-serving versions in their
worklist (`due_versions`) and in the source list (`fill_serving`), and the governance
worker counts the versions below the floor across the deployment (`below_floor_count`).
"""

from __future__ import annotations

import asyncio
import bisect
import contextvars
import dataclasses
import logging
import math
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property, partial
from itertools import batched, islice
from typing import Any, Final

from server.auth.context import current_auth, org_quota_key
from server.core import ch_params, label_scope
from server.core.ch import query_tag, sequential_reads, set_quota_key
from server.core.errors import NotFoundError, PreconditionFailedError, ValidationError
from server.core.field_classes import MASKED, Masking
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.identity.app.namespace_ontology import load_relations
from server.identity.domain.relations import Refusal, RelationIndex
from server.knowledge.api.models_link_audits import (
    KnowledgeLinksAuditInput,
    KnowledgeLinksAuditOutput,
    LinkAuditEnd,
    LinkAuditSample,
    LinkAuditSpan,
)
from server.knowledge.api.models_sources import KnowledgeSourceEntry
from server.knowledge.app import (
    anchoring,
    copy_freshness,
    document_rules,
    field_masking,
    item_links_read,
    item_links_write,
    mirrors,
    source_profile,
    source_publication,
)
from server.knowledge.app.item_links_read import (
    EVERY_EXTRACTOR,
    Downgraded,
    EndRef,
    LinkScope,
    StrongOnly,
)
from server.knowledge.app.source_access import Admitted
from server.knowledge.app.source_corpus import Proofs
from server.knowledge.domain import extraction, hidden_text, reference_rules
from server.knowledge.domain import sources as domain
from server.knowledge.domain.addresses import key, parse_entity, strip_mirror
from server.knowledge.domain.extraction import CompiledExtractor
from server.knowledge.domain.item_links import (
    DeriveInput,
    ItemRef,
    extractor_asserter,
    stored_address,
)
from server.knowledge.domain.link_audits import Serving, Verdict, serving_of
from server.knowledge.domain.source_profile import ExtractorSpec, StoredProfile, extractor_specs
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_store
from server.knowledge.store import link_audits as store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.link_audits import Position
from server.memory.app.provenance import writer_actor
from server.memory.app.read_receipts import note_document
from server.observability import degradations
from server.settings import settings

log = logging.getLogger("loom.knowledge.link_audits")

# not a setting: the item addresses a source's draws start from, spread over its items
STARTS: Final = 100
# not a setting: the links one arm of a draw reads at a time, for each sample asked, so
# the checks can drop some
PER_START: Final = 4
# not a setting: the reads one draw makes, each on past what the one before examined,
# before it answers the samples it kept
DRAW_ROUNDS: Final = 3
# not a setting: the owners whose text one read takes, and the waiting samples a call
# reads at a time
_TEXT_BATCH: Final = 50
# A title and a body joined as the one text a sample's span counts characters in.
_TITLE_GAP: Final = "\n\n"
_EPOCH: Final = datetime(1970, 1, 1)
_NOT_FOUND: Final = "the source's profile has no extractor of that id and version"

# not a setting: how long an org's serving index answers on a replica, from the start of
# the read it comes from, so the other replicas take a label within it
SERVING_LIFE_S: Final = 30.0
# not a setting: how old an index is when a links read starts its next read, behind it
SERVING_REFRESH_S: Final = 15.0
_serving: TtlCache[str, ServingIndex] = TtlCache(
    SERVING_LIFE_S, name="knowledge.extractor_serving", maxsize=1_024
)
# One read of an org's index for every links read that misses it, or finds it due, at once.
_serving_reads: SingleFlight[str, ServingIndex] = SingleFlight()
# The orgs whose index read failed in the last minute: logged once.
_failed: TtlCache[str, bool] = TtlCache(
    60, name="knowledge.extractor_serving_failed", maxsize=1_024
)
# A source's draw starts by (org, owner namespace, source key), read once an hour: an item
# added since is read by the arm of the start before it.
_starts: TtlCache[tuple[str, str, str], tuple[str, ...]] = TtlCache(
    3_600, name="knowledge.link_audit_starts", maxsize=1_024
)


@dataclass(frozen=True, slots=True)
class _Arms:
    """Where each arm of an extractor version's draws reads on from, by its start
    (`_draw`): past the last link it examined, None once it read to the end of the
    version's links; and when the first draw that moved them ran (`time.monotonic`), the
    hour they are kept counted from."""

    started: float
    at: Mapping[str, Position | None]


# The arms of each extractor version's draws, by (org, owner namespace, asserter): a link
# one caller's draw left out is not examined again until the hour from the first draw ends.
_arms: TtlCache[tuple[str, str, str], _Arms] = TtlCache(
    3_600, name="knowledge.link_audit_arms", maxsize=1_024
)


# ---- the serving index ----


@dataclass(frozen=True, slots=True)
class Audited:
    """One current extractor version of an active source, with its audit."""

    source: KnowledgeSource
    extractor: str
    version: int
    # Where the source's items, and so the version's links, are stored.
    owner_namespace: str
    asserter: str
    serving: Serving
    # When the source's profile was last applied (naive UTC), what the worklist entry
    # waits since; None when no profile row is stored.
    applied_at: datetime | None = None

    @property
    def ref(self) -> str:
        """`<source>/<extractor>@<version>`: what the worklist names it by."""
        return f"{self.source.name}/{self.extractor}@{self.version}"


@dataclass(frozen=True)
class ServingIndex:
    """Every current extractor version of an org's active sources, with its audit."""

    versions: tuple[Audited, ...]
    # (owner namespace, asserter) of the versions that serve strong links.
    strong: frozenset[tuple[str, str]]
    # When the read it comes from started (`time.monotonic`).
    read_at: float

    @cached_property
    def widths(self) -> Mapping[tuple[str, str], int]:
        """Each strong pair with the bytes it adds to the parameter a links read binds
        it in (`ch_params.rendered_width`), worked out once per index."""
        return {p: ch_params.rendered_width(p) for p in self.strong}


def _audits(
    sources: Iterable[KnowledgeSource],
    stored: Mapping[str, StoredProfile],
    labels: Mapping[tuple[str, str, str, int], tuple[int, int]],
    read_at: float,
) -> ServingIndex:
    """The index of `sources` from their profiles (by source id) and labels (by
    registration namespace, source name, extractor id and version), read from `read_at`.
    A source whose profile could not be decoded, or whose links are off, lists nothing."""
    floor = settings.knowledge_extractor_precision_floor
    min_labels = settings.knowledge_extractor_audit_min_labels
    shipped = reference_rules.default_rules()
    out: list[Audited] = []
    for src in sources:
        p = stored.get(src.source_id)
        if p is None or not p.profile.link_edges:
            continue
        owner_namespace, _ = domain.home(src)
        source_key = item_links_write.record_key(src)
        applied = _EPOCH + timedelta(microseconds=p.row_version // 1000) if p.row_version else None
        for spec in extractor_specs(p.profile.extractors, shipped):
            rule = spec.rule
            correct, incorrect = labels.get(
                (src.namespace, src.name, rule.id, rule.version), (0, 0)
            )
            out.append(
                Audited(
                    source=src,
                    extractor=rule.id,
                    version=rule.version,
                    owner_namespace=owner_namespace,
                    asserter=extractor_asserter(source_key, rule.id, rule.version),
                    serving=serving_of(
                        spec.origin, correct, incorrect, floor=floor, min_labels=min_labels
                    ),
                    applied_at=applied,
                )
            )
    strong = frozenset(
        (a.owner_namespace, a.asserter) for a in out if a.serving.serving == "strong"
    )
    return ServingIndex(tuple(out), strong, read_at)


async def read_index(org: str) -> ServingIndex:
    """`serving_index`, raising as its reads raise. An index `SERVING_REFRESH_S` old,
    or one a label is reading again (`_relabelled`), still answers while one read
    replaces it behind the caller, so a caller waits on a read only for an org with no
    index read within its life: one read for the callers that miss it at once."""
    index = _serving.get(org)
    if index is None:
        return await _serving_reads.run(org, lambda: _read_index(org))
    if time.monotonic() - index.read_at >= SERVING_REFRESH_S:
        # Every links read of the org shares it: no caller's context.
        _serving_reads.start(org, partial(_refresh, org), context=contextvars.Context())
    return index


def _relabelled(org: str) -> None:
    """Read this replica's index of the org again behind its links reads after a label:
    the held index answers them until that read, which holds the label, replaces it, and
    no other org's entry or read is touched. A read of the index already running began
    before the label: this one runs beside it, and the earlier one's answer is not stored
    over it (`_read_index`). With neither, nothing is read: the next links read misses
    and reads an index that holds the label."""
    if _serving.get(org) is None and _serving_reads.running(org) is None:
        return
    _serving_reads.start(org, partial(_refresh, org), context=contextvars.Context(), max_age_s=0)


async def _refresh(org: str) -> ServingIndex:
    """The org's index read again behind the reads that found it due, charged to the org
    rather than to the caller that started it. A failed read leaves the held index to
    expire, and the next read after that reads on its caller's path."""
    set_quota_key(org_quota_key(org))
    return await _read_index(org)


async def _read_index(org: str) -> ServingIndex:
    generation, began = _serving.generation, time.monotonic()
    with query_tag("knowledge.extractor_serving"):
        found = await sources_store.index_sources_of(org)
        homed = await mirrors.homed_all(org, [s for s in found if not domain.is_worker_source(s)])
        sources = [s for s in homed if domain.has_home(s)]
        index = await _index_of(org, sources, began)
    # A read begun before the one whose index is held, as after a label, stores nothing.
    held = _serving.get(org)
    if held is None or held.read_at <= began:
        _serving.put(org, index, started=began, generation=generation)
    return index


async def _index_of(org: str, sources: Sequence[KnowledgeSource], read_at: float) -> ServingIndex:
    """The index of `sources`, the org's active sources that hold links: their profiles
    and the org's labels, read; no read when there is no such source."""
    if not sources:
        return ServingIndex((), frozenset(), read_at)
    stored = await source_profile.read_org(org, sources)
    labels = {
        (
            str(r["namespace"]),
            str(r["source_name"]),
            str(r["extractor_id"]),
            int(r["extractor_version"]),
        ): (int(r["correct"]), int(r["incorrect"]))
        for r in await store.org_label_counts(org)
    }
    return _audits(sources, stored, labels, read_at)


async def serving_index(org: str) -> ServingIndex | None:
    """Every current extractor version of the org's active sources and its audit, read
    on the caller's path only when the org has none held (`read_index`): one statement
    for the sources, one for each batch of them whose profiles `source_profile.read_org`
    reads (`source_rules._PROFILE_NAMES` sources), one for the labels and one for the
    mirrors when a source is mirrored; the first alone when no source can hold links.
    None when it cannot be read, which a link read takes as every extractor row a lead."""
    try:
        return await read_index(org)
    except Exception as e:  # noqa: BLE001 — an unread index serves every extractor as a lead
        if org not in _failed:
            _failed.put(org, True)
            log.warning("extractor serving state of %s unread: %s", org, type(e).__name__)
        return None


async def downgrade_for(org: str, namespaces: Collection[str]) -> Downgraded:
    """What a links read over `namespaces`, the namespaces its rows may be asserted in,
    binds as the extractors' serving state: the strong-serving versions stored there,
    when one parameter carries them (`ch_params.FIELD_BYTES` as the driver renders them),
    and every extractor row a lead past it or when the index cannot be read, which the
    answer notes."""
    index = await serving_index(org)
    if index is None:
        degradations.partial("knowledge", "extractor_links_lead", "serving_unread")
        return EVERY_EXTRACTOR
    wanted = set(namespaces)
    pairs = {p: width for p, width in index.widths.items() if p[0] in wanted}
    # The brackets, and each pair with the `, ` that follows it.
    if 2 + sum(pairs.values()) > ch_params.FIELD_BYTES:
        degradations.partial("knowledge", "extractor_links_lead", "serving_over_bound")
        return EVERY_EXTRACTOR
    return StrongOnly(frozenset(pairs))


def _due_word(s: Serving) -> str:
    """Why a lead-serving version waits: too few labels, below the floor, or neither
    passing nor below it."""
    if s.verdict is Verdict.BELOW_FLOOR:
        return "below_floor"
    if s.labels < settings.knowledge_extractor_audit_min_labels:
        return "too_few_labels"
    return "undecided"


def due_label(a: Audited) -> str:
    """A lead-serving version as its worklist entry names it: with the correct labels that
    would promote it, or that no number of them can."""
    head = f"{a.source.name}: {a.extractor} v{a.version}"
    k = a.serving.labels_to_promote
    if k is not None:
        return f"{head}: {k} more correct label{'' if k == 1 else 's'} to promote"
    if a.serving.verdict is Verdict.BELOW_FLOOR:
        return f"{head}: below the floor; change the rule and apply a new version"
    return f"{head}: no number of correct labels promotes it at this floor"


@dataclass(frozen=True, slots=True)
class Due:
    """A lead-serving version of a namespace's source, as its worklist entry lists it."""

    audited: Audited
    state: str
    label: str


async def due_versions(org: str, namespace: str) -> list[Due]:
    """The current extractor versions of the namespace's sources that serve leads, by
    source and extractor. Raises when the serving index cannot be read."""
    index = await read_index(org)
    due = sorted(
        (
            a
            for a in index.versions
            if a.source.namespace == namespace and a.serving.serving == "lead"
        ),
        key=lambda a: (a.source.name, a.extractor),
    )
    return [Due(a, _due_word(a.serving), due_label(a)) for a in due]


async def fill_serving(org: str, namespace: str, entries: Sequence[KnowledgeSourceEntry]) -> None:
    """Each listed extractor's serving state, labels, lower bound and labels to pass, from
    the serving index, for a namespace admin. A version the index does not list keeps
    them null, and so does every version when it cannot be read, which is noted."""
    index = await serving_index(org)
    if index is None:
        degradations.partial("knowledge.source.list", "extractor_serving_unread")
        return
    audits = {
        (a.source.name, a.extractor, a.version): a.serving
        for a in index.versions
        if a.source.namespace == namespace
    }
    for entry in entries:
        for x in entry.extractors:
            if (s := audits.get((entry.name, x.id, x.version))) is not None:
                x.serving, x.labels = s.serving, s.labels
                x.lower_bound, x.labels_to_promote = s.lower, s.labels_to_promote


@dataclass(slots=True)
class _FloorCounts:
    """Each labelled org's versions below the floor, as the last count that reached the
    org read them, and the org that count read last."""

    by_org: dict[str, int] = dataclasses.field(default_factory=dict)
    last: str = ""


_floor = _FloorCounts()


async def below_floor_count(*, stop_at: float) -> int | None:
    """The current extractor versions below the precision floor across the deployment,
    whatever their origin, read through the serving index of each org that holds labels.
    A count reads the orgs in turn from the one past the org the last count read, until
    `stop_at` (`time.monotonic`), and counts an org it does not reach as the last count
    that reached it did: one the deadline cuts short goes on at the next. None while an
    org no count of this process has reached holds labels, as after a restart, since a
    sum without it could read 0 where versions are below the floor. An org with no label
    left drops out. Raises as a read raises, the orgs read before it kept."""
    orgs = await store.labelled_orgs()
    labelled = set(orgs)
    counts = _floor.by_org = {o: n for o, n in _floor.by_org.items() if o in labelled}
    at = bisect.bisect_right(orgs, _floor.last)
    for org in [*orgs[at:], *orgs[:at]]:
        if time.monotonic() >= stop_at:
            break
        index = await read_index(org)
        counts[org] = sum(1 for a in index.versions if a.serving.verdict is Verdict.BELOW_FLOOR)
        _floor.last = org
    return sum(counts.values()) if labelled <= counts.keys() else None


# ---- the op ----


def _check_args(input: KnowledgeLinksAuditInput) -> None:
    if input.action == "label":
        if input.sample_id is None or input.label is None:
            raise ValidationError("label needs sample_id and label", reason="audit_args")
    elif input.sample_id is not None or input.label is not None:
        raise ValidationError("sample_id and label belong to action label", reason="audit_args")


def _extractor(
    stored: StoredProfile, extractor: str, version: int | None
) -> tuple[ExtractorSpec, int]:
    """The profile's extractor of that id at the version the profile runs now, and the
    version asked for: that one, or any earlier. NotFoundError for any other."""
    specs = extractor_specs(stored.profile.extractors, reference_rules.default_rules())
    spec = next((s for s in specs if s.rule.id == extractor), None)
    if spec is None or (version is not None and version > spec.rule.version):
        raise NotFoundError(_NOT_FOUND)
    return spec, spec.rule.version if version is None else version


async def handle_knowledge_links_audit(
    input: KnowledgeLinksAuditInput,
) -> KnowledgeLinksAuditOutput:
    """`knowledge.links.audit`: the extractor version's labels and interval, with sample
    the samples the caller may read, with label after labelling one. Sample and label
    show stored item text around each span, hidden passages too, so only a person takes
    them over HTTP (`document_rules.require_person`), refused before any read; status
    answers counts, the interval and the serving state, no item text, to any namespace
    admin. A sample masks no title and no span, so it is refused, after the person check
    and before any read, where a field class of the namespace is hidden from the request
    (`field_masking.refuse_hidden`). Only the version the profile runs now is sampled or
    labelled; sample and label wait for every live replica to run the link writers."""
    _check_args(input)
    if input.action != "status":
        document_rules.require_person("link_audit")
    org = input.org
    if input.action == "sample":
        # A sample shows its owner's title and the text around its span, none of it masked.
        await field_masking.refuse_hidden(org, [input.namespace], "knowledge.links.audit")
    src = await sources_store.get_source(org, input.namespace, input.source)
    if src is None:
        raise NotFoundError("no source of that name in the namespace")
    if input.action != "status" and not await item_links_write.links_open():
        raise item_links_write.not_ready()
    stored = await source_profile.read(src)
    spec, version = _extractor(stored, input.extractor, input.version)
    current = version == spec.rule.version
    if input.action != "status" and not current:
        raise PreconditionFailedError(
            "only the version the profile serves now can be sampled or labelled",
            reason="extractor_version_not_current",
        )
    audit = (org, src.namespace, src.name, spec.rule.id, version)
    shown: list[LinkAuditSample] = []
    with query_tag("knowledge.links.audit"):
        if input.action == "sample":
            shown = await _sample(src, stored, spec, input)
        elif input.action == "label":
            await _label(src, spec, input, audit)
        correct, incorrect, unlabelled = await store.label_counts(*audit)
    floor = settings.knowledge_extractor_precision_floor
    min_labels = settings.knowledge_extractor_audit_min_labels
    s = serving_of(spec.origin, correct, incorrect, floor=floor, min_labels=min_labels)
    return KnowledgeLinksAuditOutput(
        source=src.name,
        extractor=spec.rule.id,
        version=version,
        # An earlier version's own origin is not stored: the profile names the current
        # version's alone.
        origin=spec.origin if current else None,
        # An earlier version's rows read as leads until the backfill re-derives them.
        serving=s.serving if current else "lead",
        verdict=s.verdict.value,
        labels=s.labels,
        correct=correct,
        incorrect=incorrect,
        unlabelled=unlabelled,
        lower_bound=s.lower,
        upper_bound=s.upper,
        floor=floor,
        min_labels=min_labels,
        # No label promotes an earlier version: only the current one is labelled.
        labels_to_promote=s.labels_to_promote if current else None,
        samples=shown,
    )


async def _label(
    src: KnowledgeSource,
    spec: ExtractorSpec,
    input: KnowledgeLinksAuditInput,
    audit: tuple[str, str, str, str, int],
) -> None:
    """Label one sample the caller may read, while its owner is at the revision its span
    was cut at, the text the caller was shown; a sample it may not read, or one of a
    source whose items the caller's link scope does not read (`_reads_owners`), is
    answered as a missing one. A removal of the source, or an apply that stops running
    the version, retires its labels; one that does so while the label is written is
    found by the check after it (`_holds_labels`), which retires the label again and
    refuses it, so no later source of the name, nor rule of the id and version, counts
    it."""
    row = await store.sample(*audit, str(input.sample_id))
    read = None
    if row is not None:
        scope = await item_links_read.scope_for(src.org, src.namespace)
        if _reads_owners(scope, src, str(row["owner_namespace"])):
            read = await _readable(scope, str(row["owner_namespace"]), [row])
    if row is None or read is None or not read.shows(row):
        raise NotFoundError("no such audit sample")
    if int(read.heads[str(row["owner_uri"])].get("revision") or 0) != int(row["owner_revision"]):
        raise PreconditionFailedError(
            "the sample's item changed since it was drawn; draw samples again to label it "
            "as it is now",
            reason="audit_sample_stale",
        )
    labelled = store.label_row(row, str(input.label), **_labeller())
    await store.insert_label(labelled)
    try:
        if not await _holds_labels(src, spec):
            await store.insert_samples([store.retired_row(labelled)])
            raise PreconditionFailedError(
                "the extractor version stopped running while the label was written; "
                "nothing was labelled",
                reason="extractor_version_not_current",
            )
    finally:
        _relabelled(src.org)


async def _holds_labels(src: KnowledgeSource, spec: ExtractorSpec) -> bool:
    """Whether the version's labels still count, read on every replica's writes: the
    source is still registered under its id and, for an inline rule, its profile still
    runs the rule as it is. A shipped rule's labels outlive a profile that stops naming
    it (`extraction.stopped_inline`)."""
    with sequential_reads():
        now = await sources_store.get_source(src.org, src.namespace, src.name)
        if now is None or now.source_id != src.source_id:
            return False
        if spec.origin == "default":
            return True
        stored = await source_profile.read(now)
    return spec in extractor_specs(stored.profile.extractors, reference_rules.default_rules())


def _labeller() -> dict[str, str]:
    """Who labels: the caller's agent, its principal (which a user erasure of the person
    finds), no session, and its actor."""
    auth = current_auth()
    subject = auth.subject if auth is not None else ""
    agent = auth.agent_principal.removeprefix("agent:") if auth is not None else ""
    return {
        "agent": agent or "-",
        "user_id": subject or "-",
        "session_id": "-",
        "actor": writer_actor(),
    }


@dataclass(frozen=True, slots=True)
class _Cut:
    """What one call cuts and shows samples with: the source, its profile, the extractor
    version compiled, where the source's items are stored, the relation registry its
    links are stored under and the caller's link scope."""

    src: KnowledgeSource
    stored: StoredProfile
    ce: CompiledExtractor
    owner_namespace: str
    relations: RelationIndex
    scope: LinkScope

    @property
    def asserter(self) -> str:
        return self.ce.asserter(item_links_write.record_key(self.src))


@dataclass(frozen=True, slots=True)
class _Read:
    """What the caller may read of some samples' owners and ends: the live owners' heads
    and the resolved ends by address, and the owners' live text; the owners with no live
    head, deleted since; and the admission of each owner that is a mirrored copy, by its
    address (`item_links_read.visible`)."""

    heads: Mapping[str, Mapping[str, Any]]
    ends: Mapping[str, item_links_read.Resolved]
    texts: Mapping[str, documents_store.DocumentRow]
    gone: frozenset[str] = frozenset()
    copies: Mapping[str, Admitted] = dataclasses.field(default_factory=dict)

    def proofs(self, row: Mapping[str, Any]) -> dict[tuple[str, str], Admitted]:
        """The admissions of the mirrored copies a sample of `row` the caller may read
        rests on, by copy: its owner's, and those its ends rest on (`Resolved.copies`)."""
        held = [
            *self.ends[str(row["from_address"])].copies,
            *self.ends[str(row["to_address"])].copies,
        ]
        if (owner := self.copies.get(str(row["owner_uri"]))) is not None:
            held.append(owner)
        return {(a.candidate["namespace"], a.candidate["source_uri"]): a for a in held}

    def shows(self, row: Mapping[str, Any]) -> bool:
        """Whether the caller may read the row's owner and both its ends."""
        return (
            str(row["owner_uri"]) in self.heads
            and str(row["from_address"]) in self.ends
            and str(row["to_address"]) in self.ends
        )

    def cut_now(self, row: Mapping[str, Any]) -> bool:
        """Whether the row's owner text is still at the revision its span was cut at."""
        doc = self.texts.get(str(row["owner_uri"]))
        return doc is not None and doc.revision == int(row["owner_revision"])


# A sample to answer, and what the caller may read of it.
_Shown = tuple[Mapping[str, Any], _Read]


def _reads_owners(scope: LinkScope, src: KnowledgeSource, owner_namespace: str) -> bool:
    """Whether the caller's link scope reads the items of `src` stored in
    `owner_namespace`: a namespace it reads, or a mirror whose copies of `src` the read
    plan binds (`LinkScope.mirror_sources`), as `knowledge.get` reads a copy only through
    the plan. The plan binds (mirror, source) pairs, so a mirror it binds for another
    source of the namespace admits none of `src`'s, and a request whose per-item scope
    serves no item binds none (`source_access.prepare`). Otherwise the source's samples
    are neither read nor shown, and its draws do not move past its links."""
    return owner_namespace in scope.namespaces or src.source_id in scope.mirror_sources(
        owner_namespace
    )


async def _sample(
    src: KnowledgeSource,
    stored: StoredProfile,
    spec: ExtractorSpec,
    input: KnowledgeLinksAuditInput,
) -> list[LinkAuditSample]:
    """Up to `count` unlabelled samples the caller may read: those already drawn first,
    then new ones drawn from the version's live links, then those whose match is no
    longer in their owner's text, which show no text and which the call retires. A
    mirrored source's are drawn from its namespace's live mirror, and none while it has
    none or while the caller's link scope does not read its copies (`_reads_owners`).
    Only the samples answered are built (`_shown`), so neither a read receipt nor a
    retained proof names an owner the answer leaves out. The field classes of the
    namespaces their ends are stored in are read once the draw is stored: when they
    cannot be read the call refuses, and the next one answers the samples it drew."""
    src = await mirrors.homed(src)
    if not domain.has_home(src):
        return []
    loaded = await asyncio.to_thread(source_profile.compiled_extractors, stored.profile)
    ce = next((c for c in loaded.compiled if c.id == spec.rule.id), None)
    if ce is None:  # a rule this build cannot compile writes no link
        return []
    owner_namespace, tag = domain.home(src)
    scope = await item_links_read.scope_for(src.org, src.namespace)
    if not _reads_owners(scope, src, owner_namespace):
        return []
    relations = await load_relations(src.org, src.namespace)
    cut = _Cut(src, stored, ce, owner_namespace, relations, scope)
    rows = await store.samples(src.org, src.namespace, src.name, ce.id, ce.version)
    active = [r for r in rows if not r["removed"]]
    pending = [r for r in active if r["label"] == "unlabelled"]
    current, stale = await _pending(cut, pending, input.count)
    fresh: list[_Shown] = []
    if len(current) < input.count:
        drawn = {str(r["sample_id"]) for r in active}
        retired = {str(r["sample_id"]): int(r["version"]) for r in rows if r["removed"]}
        fresh = await _draw(cut, tag, drawn, retired, input.count - len(current))
    answered = [*current, *fresh, *stale][: input.count]
    stored_in = {
        read.ends[str(row[end])].namespace
        for row, read in answered
        for end in ("from_address", "to_address")
    }
    # An entity is stored in no namespace.
    masking = await field_masking.masking_for(src.org, sorted(stored_in - {""}))
    return _shown(cut, answered, input.context_chars, masking)


def _shown(
    cut: _Cut, samples: Sequence[_Shown], context_chars: int, masking: Masking
) -> list[LinkAuditSample]:
    """`samples` as the answer shows them, retaining the proof of every mirrored copy they
    rest on, their owners and ends: access to one that ends before the answer is sent
    refuses it. `masking` holds what is hidden from the request where their ends are
    stored."""
    proofs: dict[tuple[str, str], Admitted] = {}
    for row, read in samples:
        proofs |= read.proofs(row)
    source_publication.retain(Proofs(cut.scope.plan, tuple(proofs.values())))
    return [_sample_of(cut, row, read, context_chars, masking) for row, read in samples]


async def _pending(
    cut: _Cut, rows: Sequence[Mapping[str, Any]], count: int
) -> tuple[list[_Shown], list[_Shown]]:
    """Up to `count` samples of `rows`, drawn and unlabelled, the caller may read, with
    their text: the owner still at the revision a sample was cut at, or changed and its
    match found again in the text now, which is stored as the sample's new cut; and apart,
    up to `count` of those whose match is no longer there, with no text. A sample whose
    owner was deleted or whose match is gone is retired (`store.retired_row`), so no later
    call reads it again. `rows` are read `_TEXT_BATCH` at a time, in their order, until
    `count` samples with text are held, and at most one batch past what `count` takes,
    so a call reads what it answers, and samples the caller cannot read cost it at most
    that batch. The samples with no text come from the batches read."""
    current: list[_Shown] = []
    stale: list[_Shown] = []
    written: list[dict[str, Any]] = []
    # The batches `count` takes, and one more for samples the caller cannot read.
    batches = math.ceil(count / _TEXT_BATCH) + 1
    for part in islice(batched(rows, _TEXT_BATCH), batches):
        if len(current) >= count:
            break
        read = await _read(cut, part)
        written += [store.retired_row(r) for r in part if str(r["owner_uri"]) in read.gone]
        shown = [r for r in part if read.shows(r)]
        # The owners that changed since a sample of theirs was cut, with their text now.
        moved = {
            doc.source_uri: doc
            for r in shown
            if not read.cut_now(r) and (doc := read.texts.get(str(r["owner_uri"]))) is not None
        }
        spans = await _spans(cut, list(moved.values()))
        for r in shown:
            if not read.cut_now(r):
                doc = moved.get(str(r["owner_uri"]))
                span = spans[doc.source_uri].get(_link_of(r)) if doc is not None else None
                if doc is not None and span is not None:
                    r = store.recut_row(r, doc.revision, span)
                else:  # the match, or the owner's text, is gone
                    r = store.retired_row(r)
                written.append(r)
            (current if read.cut_now(r) else stale).append((r, read))
    await store.insert_samples(written)
    return current[:count], stale[:count]


def _position(at: Mapping[str, Position | None], start: str) -> Position | None:
    """Where the arm of `start` reads on from: before every link of its owner at first,
    None once it read to the end of the version's links."""
    return at[start] if start in at else Position(start)


async def _draw(
    cut: _Cut,
    tag: str,
    drawn: set[str],
    retired: Mapping[str, int],
    want: int,
) -> list[_Shown]:
    """Up to `want` new samples, stored unlabelled, each above the version of a retired
    sample of its link in `retired`: live links of the version not drawn yet, each the
    caller may read and with the match that asserts it in its owner's text now. A round
    opens one arm for each sample still wanted, from the starts with links left in turn:
    the first round from the start whose place is the number of samples the version
    holds, each later one past the last arm of the round before, so successive draws
    spread their samples over every start before one gives a second. An arm keeps one
    sample a round and stops at it; each link it examines before that moves it past the
    link, left out (an owner or end the caller cannot read, an end Loom does not store, a
    match no longer in the text). The rounds run until `want` are kept, the arms run out
    or DRAW_ROUNDS have read, and the next call within the hour from the first draw reads
    on from there. The arms move once the samples kept are stored, so a failed insert
    leaves them where they were."""
    org, owner_namespace, asserter = cut.src.org, cut.owner_namespace, cut.asserter
    starts = await _draw_starts(cut.src, owner_namespace, tag)
    arms_key = (org, owner_namespace, asserter)
    held = _arms.get(arms_key)
    started = held.started if held is not None else time.monotonic()
    at = dict(held.at) if held is not None else {}
    seen = set(drawn)
    rows: list[dict[str, Any]] = []
    out: list[_Shown] = []
    turn = len(drawn) + len(retired)  # the place of the start the first round opens
    for _ in range(DRAW_ROUNDS):
        ring = ((turn + j) % len(starts) for j in range(len(starts)))
        arms = [(i, p) for i in ring if (p := _position(at, starts[i])) is not None]
        arms = arms[: want - len(out)]
        if not arms:
            break
        found = await store.candidates(
            org, owner_namespace, asserter, [p for _, p in arms], sorted(seen), per=PER_START
        )
        uris = {str(r["owner_uri"]) for r in found}
        live = await store.live_samples(org, owner_namespace, asserter, sorted(uris))
        read = await _read(cut, [r for r in found if str(r["sample_id"]) in live])
        spans = await _spans(cut, list(read.texts.values()))
        by_arm: dict[int, list[dict[str, Any]]] = {}
        for r in found:
            by_arm.setdefault(int(r["arm"]), []).append(r)
        for arm, (i, _) in enumerate(arms):
            start = starts[i]
            examined = by_arm.get(arm, [])
            for link in examined:
                at[start] = Position(
                    str(link["owner_uri"]),
                    str(link["relation"]),
                    int(link["to_key"]),
                    int(link["from_key"]),
                )
                sample_id = str(link["sample_id"])
                if sample_id in seen:
                    continue
                seen.add(sample_id)
                doc = read.texts.get(str(link["owner_uri"]))
                if sample_id not in live or doc is None or not read.shows(link):
                    continue
                if (span := spans[doc.source_uri].get(_link_of(link))) is None:
                    continue
                row = store.sample_row(
                    org=org,
                    namespace=cut.src.namespace,
                    source=cut.src.name,
                    extractor=cut.ce.id,
                    version=cut.ce.version,
                    owner_namespace=owner_namespace,
                    owner_revision=doc.revision,
                    link=link,
                    span=span,
                    actor=writer_actor(),
                    retired=retired.get(sample_id, 0),
                )
                rows.append(row)
                out.append((row, read))
                break  # one sample an arm a round: it reads on from this link
            else:
                if len(examined) < PER_START:  # the arm read to the end of the links
                    at[start] = None
        turn = arms[-1][0] + 1
    await store.insert_samples(rows)
    # Kept for the hour from the first draw that moved them, however often they move.
    _arms.put(arms_key, _Arms(started, at), started=started)
    return out


async def _draw_starts(src: KnowledgeSource, owner_namespace: str, tag: str) -> tuple[str, ...]:
    """The addresses a source's draws start from: a stable sample of its items in hash
    order, read once an hour. They are the source's, read under the plain filter of the
    namespace and kept for every caller, so every draw of a version walks one ring of
    starts whatever its caller's label scope. A start serves no row: a draw checks each
    owner it reads as a links read does (`_readable`)."""
    cache_key = (src.org, owner_namespace, item_links_write.record_key(src))
    if (hit := _starts.get(cache_key)) is not None:
        return hit
    starts = tuple(
        await sources_store.sample_source_uris(
            src.org, owner_namespace, tag, STARTS, labels=label_scope.every_row(owner_namespace)
        )
    )
    _starts.put(cache_key, starts)
    return starts


def _link_of(row: Mapping[str, Any]) -> tuple[str, str, str]:
    """A link or sample's relation and ends, as `item_links` stores them."""
    return str(row["relation"]), str(row["from_address"]), str(row["to_address"])


async def _spans(
    cut: _Cut, docs: Sequence[documents_store.DocumentRow]
) -> dict[str, dict[tuple[str, str, str], tuple[int, int]]]:
    """The links the extractor asserts in each of `docs`, by its address (`_asserted`):
    the numbers a range check reads, read for them all, then one pure step over their
    text, in a worker thread past `anchoring.PARSE_IN_THREAD_CHARS`."""
    if not docs:
        return {}
    container = source_profile.container_spec(cut.stored.profile)
    known = await source_profile.known_numbers(
        cut.src.org,
        cut.owner_namespace,
        cut.stored.profile,
        source_profile.Loaded((cut.ce,), container=container),
        sorted({item_links_write.owner_address(d.source_uri) for d in docs}),
    )
    limit = settings.knowledge_extractor_matches_per_item_max
    return await anchoring.off_loop(
        sum(len(d.title) + len(d.content) for d in docs),
        lambda: {d.source_uri: _asserted(cut, d, known, container, limit) for d in docs},
    )


def _asserted(
    cut: _Cut,
    doc: documents_store.DocumentRow,
    known: Mapping[str, int],
    container: extraction.ContainerSpec,
    limit: int,
) -> dict[tuple[str, str, str], tuple[int, int]]:
    """Each link the extractor asserts in `doc` as the write path stores it (`_link_of`:
    its relation under its registered name, its ends in their stored form, swapped for an
    inverse spelling), with the characters of its first match. The extractor runs on the
    title and on the body as the derive runs it, over the text a read serves
    (`item_links_write.served_text`), so a link only a passage a read leaves out states
    is not found; the characters count in the stored title and body joined
    (`_TITLE_GAP`). Empty when the owner's address has no stored form, so no link of the
    extractor starts from it. Pure."""
    src = cut.src
    owner = item_links_write.owner_address(doc.source_uri)
    try:
        f, _ = stored_address(owner)
    except ValueError:
        return {}
    served = item_links_write.served_text(doc)
    inp = DeriveInput(
        item=ItemRef(
            src.org,
            cut.owner_namespace,
            doc.source_uri,
            doc.revision,
            item_links_write.record_key(src),
            src.namespace,
        ),
        owner_address=owner,
        title=doc.title,
        text=served.text,
        tags=tuple(doc.tags),
        metadata=domain.json_object(doc.metadata),
        profile=cut.stored,
        writer_is_sync=True,
        known_numbers=known,
    )
    facts = extraction.item_facts(inp, container)
    out: dict[tuple[str, str, str], tuple[int, int]] = {}
    for (relation, to), (fld, start, end) in extraction.asserted_spans(
        facts, cut.ce, limit=limit
    ).items():
        try:
            t, _ = stored_address(to)
        except ValueError:
            continue
        n = item_links_write.normalised(cut.relations, relation, f, t)
        if isinstance(n, Refusal):
            continue
        if fld == "title":
            at = (start, end)
        else:
            offset = len(doc.title) + len(_TITLE_GAP)
            a, b = hidden_text.stored_span(served.cuts, start, end)
            at = (a + offset, b + offset)
        out.setdefault((n.relation, n.from_address, n.to_address), at)
    return out


def _end_keys(org: str, rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Each end address of `rows` by its address key; an address no key takes is left
    out, which no read then admits."""
    out: dict[str, int] = {}
    for r in rows:
        for address in (str(r["from_address"]), str(r["to_address"])):
            try:
                out.setdefault(address, key(org, address))
            except ValueError:
                continue
    return out


async def _readable(
    scope: LinkScope, owner_namespace: str, rows: Sequence[Mapping[str, Any]]
) -> _Read:
    """The live owners of `rows` the caller may read, as their heads by address, each
    mirrored copy among them with its admission; the ends of their rows it may read,
    resolved, by address; and the owners with no live head; no text. An owner is checked
    as a links read checks it (`item_links_read.visible`), on the head a links read
    reads (`item_links_read.head_rows`), with the label columns that check reads. An
    owner a read of the namespace leaves out (`copy_freshness.served`) is neither read
    nor gone: its samples wait until it is served again."""
    uris = await copy_freshness.served(
        scope.org, owner_namespace, sorted({str(r["owner_uri"]) for r in rows})
    )
    found = await item_links_read.head_rows(scope.org, [(owner_namespace, u) for u in uris])
    live = {uri: h for (_, uri), h in found.items() if h.get("superseded_at") is None}
    seen = await item_links_read.visible(scope.org, scope, live.values())
    heads = {uri: h for uri, h in live.items() if (owner_namespace, uri) in seen}
    copies = {uri: a for uri in heads if (a := seen[owner_namespace, uri]) is not None}
    shown = [r for r in rows if str(r["owner_uri"]) in heads]
    refs = {a: EndRef(k, a, (), owner_namespace) for a, k in _end_keys(scope.org, shown).items()}
    ends, _ = await item_links_read.resolve(scope, refs)
    return _Read(heads, ends, {}, frozenset(uris).difference(live), copies)


async def _read(cut: _Cut, rows: Sequence[Mapping[str, Any]]) -> _Read:
    """What the caller may read of `rows`' owners and ends, the live text of each owner
    of a row it may read, and the owners deleted since."""
    # person-only: an admin labels a sample from its span in context (`require_person`)
    if not rows:
        return _Read({}, {}, {})
    shown = await _readable(cut.scope, cut.owner_namespace, rows)
    uris = sorted({str(r["owner_uri"]) for r in rows if shown.shows(r)})
    texts: dict[str, documents_store.DocumentRow] = {}
    for part in batched(uris, _TEXT_BATCH):
        texts |= {
            d.source_uri: d
            for d in await documents_store.get_many_by_uris(
                cut.src.org, cut.owner_namespace, list(part)
            )
        }
    return dataclasses.replace(shown, texts=texts)


def _end(r: item_links_read.Resolved, masking: Masking) -> LinkAuditEnd:
    if parse_entity(r.address) is not None:
        return LinkAuditEnd(address=r.address, state="unresolved")
    return LinkAuditEnd(
        address=r.address,
        # An end stored where a field class is hidden from the request is named without
        # its title, which can spell a classed value.
        title=MASKED if r.title and masking.names(r.namespace) else r.title,
        namespace=r.shown_namespace or r.namespace,
        state="live" if r.state == "live" else "gone",
    )


def _joined(doc: documents_store.DocumentRow, start: int, end: int) -> str:
    """Characters `start` to `end` of the owner's title and body joined by `_TITLE_GAP`,
    the text a span counts in, cut from each without copying the body whole."""
    head = doc.title + _TITLE_GAP
    return head[start:end] + doc.content[max(0, start - len(head)) : max(0, end - len(head))]


def _sample_of(
    cut: _Cut, row: Mapping[str, Any], read: _Read, context_chars: int, masking: Masking
) -> LinkAuditSample:
    """One stored sample the caller may read (`read.shows`): the owner and both ends, and
    its span in context while the owner's text is still at the revision it was cut at,
    which is noted for the answer's read receipt. The owner and the span are whole: a
    sample is refused where a field class of their namespace is hidden from the request."""
    uri, revision = str(row["owner_uri"]), int(row["owner_revision"])
    head = read.heads[uri]
    span = None
    if read.cut_now(row):
        doc = read.texts[uri]
        start, end = int(row["span_start"]), int(row["span_end"])
        span = LinkAuditSpan(
            start=start,
            end=end,
            text=_joined(doc, start, end),
            before=_joined(doc, max(0, start - context_chars), start),
            after=_joined(doc, end, end + context_chars),
        )
        note_document(cut.owner_namespace, uri, revision=revision)
    owner = LinkAuditEnd(
        address=strip_mirror(uri, list(head.get("tags") or ())),
        title=str(head.get("title") or ""),
        namespace=cut.src.namespace,
        state="live" if int(head.get("revision") or 0) == revision else "revised",
    )
    # Through the wire name: mypy reads the alias as the only constructor keyword.
    sample = {
        "sample_id": str(row["sample_id"]),
        "owner": owner,
        "owner_revision": revision,
        "relation": str(row["relation"]),
        "from": _end(read.ends[str(row["from_address"])], masking),
        "to": _end(read.ends[str(row["to_address"])], masking),
        "span": span,
        "stale": span is None,
        "label": str(row["label"]),
    }
    return LinkAuditSample.model_validate(sample)
