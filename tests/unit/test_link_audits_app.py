"""`knowledge.links.audit` and the extractors' serving state over fake stores: the samples
drawn and shown, a label, the serving index, the downgrade a links read binds, the
worklist's versions and the source list's audit fields.

A defect these fail on: a sample drawn twice or from an owner or end the caller may not
read, an owner checked on a head without the namespace and label columns a links read's
check reads, a span cut from text of another revision or counted from the body alone, a
read receipt for an owner the answer does not show, a mirrored sample answered without
retaining the proof of the copies it rests on, a mirrored sample read, drawn past or
labelled under a per-item scope that serves no copy, a label of a sample the caller may
not read answered otherwise than a missing one, a label of a sample whose text changed, a
sample or label of a version the profile no longer runs, a label written as its version
stops running left counting, a mirrored source left out of its audit, waiting samples
read past those a call answers, a sample whose owner or match is gone read again by every
call, a link of a retired sample that a later draw cannot take again, a draw that keeps
two samples of one arm in a round or opens the same starts first in every call, draw
positions kept past the hour from the first draw or moved by a draw whose samples were
not stored, a serving index read per source or with no source to list, a due index read
on a links read's path or answering past its life, an index read begun before a label
answering the read after it, an index that cannot be read serving extractor rows strong
or saying nothing of it, a downgrade bound past what one parameter holds as it is
rendered, a floor count a deadline leaves short of some org at every pass, a source list
or worklist that names a version's audit wrongly, and a mirrored sample call run again
that draws or stores a sample a second time."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, field_access, reach
from server.auth.context import process_caller
from server.core import ch_params, label_scope, per_item_scope
from server.core.ch import sequential_reads_active
from server.core.errors import (
    AuthInsufficientError,
    LoomServerError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.field_classes import MASKED, Declaration
from server.core.label_scope import LabelScope
from server.core.naming import is_reserved_name
from server.identity.domain import relations
from server.knowledge.api.models_link_audits import KnowledgeLinksAuditInput, LinkAuditEnd
from server.knowledge.api.models_sources import KnowledgeSourceEntry, SourceExtractor
from server.knowledge.app import (
    copy_freshness,
    field_masking,
    item_links_read,
    item_links_write,
    link_audits,
    link_targets,
    mirrors,
    source_profile,
    source_publication,
)
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, LinkScope, Resolved, StrongOnly
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain import hidden_text, reference_rules
from server.knowledge.domain.addresses import key
from server.knowledge.domain.link_audits import Verdict
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile, extractor_specs
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    mirror_uri,
    source_id_tag,
)
from server.knowledge.store import documents as documents_store
from server.knowledge.store import link_audits as store
from server.knowledge.store import mirrors as mirrors_store
from server.knowledge.store import source_rules
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.link_audits import Position
from server.observability import degradations
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from tests.unit._field_class_world import parties_world, requests_with_another_party
from tests.unit.clock_fake import ManualClock
from tests.unit.principals import acting_as, over_http, principal

ORG, NS = "acme", "eng"
SRC = KnowledgeSource(ORG, NS, "tickets", "linear", "11111111-2222-4333-8444-000000000001")
OTHER = KnowledgeSource(ORG, "ops", "board", "linear", "11111111-2222-4333-8444-000000000002")
# A source of the same name whose copies live in its namespace's mirror, keyed by its id.
MIRRORED = KnowledgeSource(
    ORG, NS, "tickets", "linear", "11111111-2222-4333-8444-000000000003", access=MIRRORED_ACCESS
)
MIRROR = "acl-00112233445566778899aabb"
MIRRORED_ASSERTER = f"extractor:{MIRRORED.source_id}/ticket_refs@2"
TICKET: dict[str, Any] = {
    "id": "ticket_refs",
    "version": 2,
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
PROFILE = StoredProfile(SourceProfile.model_validate({"extractors": [TICKET]}), version=3)
DEFAULTS = StoredProfile(
    SourceProfile.model_validate({"extractors": [{"default": "closing_references"}]}), version=1
)
ASSERTER = "extractor:tickets/ticket_refs@2"
A = "https://tracker.example.com/OPS/1"
B = "https://tracker.example.com/OPS/2"
C = "https://tracker.example.com/OPS/3"
TARGET = "https://tracker.example.com/OPS/7"
AT = datetime(2026, 12, 1, 9, 0)
# A namespace admin who is a person, and an agent's service token with the same role.
PERSON = principal(
    Role.ADMIN, org=ORG, namespaces=(NS,), subject="ops@acme.com", service_account=False
)
AGENT = principal(Role.ADMIN, org=ORG, namespaces=(NS,))
# Another mirrored source of the namespace, whose copies share the mirror.
OTHER_MIRRORED_ID = "11111111-2222-4333-8444-000000000004"


def _doc(
    uri: str, title: str, content: str, revision: int = 4, tags: Sequence[str] = ("source:tickets",)
) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=f"d:{uri}",
        title=title,
        content=content,
        tags=list(tags),
        version=1,
        ingested_at=AT,
        revision=revision,
    )


def _link(
    owner: str,
    to: str = TARGET,
    sample_id: str = "",
    *,
    relation: str = "references",
    swapped: bool = False,
) -> dict[str, Any]:
    """A live link `owner` holds to `to`, as `item_links` stores it: `swapped` for an
    inverse spelling, which stores the ends the other way."""
    ends = (to, owner) if swapped else (owner, to)
    return {
        "owner_uri": owner,
        "relation": relation,
        "from_address": ends[0],
        "to_address": ends[1],
        "to_key": key(ORG, ends[1]),
        "from_key": key(ORG, ends[0]),
        "sample_id": sample_id or f"{abs(hash((owner, to))):016x}"[:16],
    }


def _key(link: Mapping[str, Any]) -> tuple[str, str, int, int]:
    return (link["owner_uri"], link["relation"], link["to_key"], link["from_key"])


class World:
    """The stores the audit reads and writes, by what a test sets."""

    def __init__(self) -> None:
        self.source = SRC
        # where the source's items and links live, and its namespace's live mirror
        self.owner_ns = NS
        self.mirror = ""
        # the mirrored sources whose copies the caller's read plan binds in the mirror
        self.bound = {MIRRORED.source_id}
        self.profile = PROFILE
        self.gate = True
        self.fail_insert = False
        self.docs: dict[str, DocumentRow] = {}
        # owners the caller may not read: out of its reach, or copies the plan refuses
        self.hidden: set[str] = set()
        # the caller's label scope, and the removals each owner's head carries
        self.labels = LabelScope(targets=(NS,))
        self.removed: dict[str, tuple[str, ...]] = {}
        # the copies each end rests on, by its address
        self.end_copies: dict[str, tuple[Admitted, ...]] = {}
        # each proof an answer retained, as (plan, admissions)
        self.retained: list[tuple[Any, tuple[Admitted, ...]]] = []
        # the live links of the version, read in key order past each arm's position
        self.candidates: list[dict[str, Any]] = []
        # sample ids of links a later version retracted
        self.retracted: set[str] = set()
        self.candidate_calls: list[dict[str, Any]] = []
        self.scopes = 0
        self.text_reads = 0
        # the owners each head read took
        self.head_owners: list[list[str]] = []
        # the owners each text read took
        self.read_owners: list[list[str]] = []
        self.rows: dict[str, dict[str, Any]] = {}
        self.inserted: list[dict[str, Any]] = []
        self.noted: list[tuple[str, str, int]] = []
        self.starts = [A, B, C]
        self.starts_reads: list[tuple[str, str]] = []
        # the label scope each starts read was asked under; None for the caller's
        self.starts_labels: list[LabelScope | None] = []
        # what changes once a label is written, before the label's check reads it
        self.after_label: Callable[[], None] | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        w = self

        async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
            return w.source if (namespace, name) == (NS, w.source.name) else None

        async def live_mirrors(org: str, namespaces: Sequence[str]) -> dict[str, str]:
            return {NS: w.mirror} if w.mirror and NS in namespaces else {}

        async def links_open() -> bool:
            return w.gate

        async def read(src: KnowledgeSource) -> StoredProfile:
            return w.profile

        async def known_numbers(*_: Any) -> dict[str, int]:
            return {}

        async def sample_source_uris(
            org: str, ns: str, tag: str, n: int, *, labels: LabelScope | None = None
        ) -> list[str]:
            w.starts_reads.append((ns, tag))
            w.starts_labels.append(labels)
            return list(w.starts)

        async def candidates(
            org: str,
            ns: str,
            asserter: str,
            arms: Sequence[Position],
            drawn: Sequence[str],
            *,
            per: int,
        ) -> list[dict[str, Any]]:
            # A draw's reads of the links wait on no other replica's writes.
            assert not sequential_reads_active()
            w.candidate_calls.append(
                {"asserter": asserter, "arms": list(arms), "drawn": list(drawn)}
            )
            links = sorted(w.candidates, key=_key)
            return [
                {**c, "arm": i}
                for i, at in enumerate(arms)
                for c in [
                    c
                    for c in links
                    if c["owner_uri"] >= at.owner_uri
                    and _key(c) > tuple(at)
                    and c["sample_id"] not in drawn
                ][:per]
            ]

        async def live_samples(org: str, ns: str, asserter: str, owners: Sequence[str]) -> set[str]:
            return {
                c["sample_id"]
                for c in w.candidates
                if c["owner_uri"] in owners and c["sample_id"] not in w.retracted
            }

        async def load_relations(org: str, namespace: str) -> relations.RelationIndex:
            return relations.index(())

        async def samples(*audit: Any) -> list[dict[str, Any]]:
            return sorted((dict(r) for r in w.rows.values()), key=lambda r: r["sample_id"])

        async def sample(*audit: Any) -> dict[str, Any] | None:
            *_, sample_id = audit
            row = w.rows.get(sample_id)
            return dict(row) if row is not None and not row["removed"] else None

        async def insert_samples(rows: list[dict[str, Any]]) -> None:
            if w.fail_insert and rows:
                raise RuntimeError("insert failed")
            w.inserted += rows
            for r in rows:
                w.rows[r["sample_id"]] = r

        async def insert_label(row: dict[str, Any]) -> None:
            w.inserted.append(row)
            w.rows[row["sample_id"]] = row
            if w.after_label is not None:
                w.after_label()

        async def label_counts(*audit: Any) -> tuple[int, int, int]:
            labels = [r["label"] for r in w.rows.values() if not r["removed"]]
            return labels.count("correct"), labels.count("incorrect"), labels.count("unlabelled")

        async def check(candidates: list[dict[str, str]]) -> list[Admitted]:
            return [
                Admitted(NS, c, {"version": 1})
                for c in candidates
                if c["source_uri"] not in w.hidden
            ]

        plan = SimpleNamespace(check=check, sources={})

        async def scope_for(org: str, namespace: str, **_: Any) -> LinkScope:
            w.scopes += 1
            # The (mirror, source) pairs as `source_access.prepare` binds them: only under a
            # per-item scope that serves items, and for no audience that narrows the read.
            serves = per_item_scope.current().items is per_item_scope.Items.ADMITTED
            serves = serves and not reach.narrowed()
            plan.sources = {(w.mirror, sid): NS for sid in w.bound} if w.mirror and serves else {}
            mirrored = tuple(sorted({m for m, _ in plan.sources}))
            return LinkScope(org, (NS,), 0, plan, mirrored, w.labels, EVERY_EXTRACTOR)  # type: ignore[arg-type]

        async def head_columns(
            org: str, ns: str, uris: list[str], cols: Any, *, deleted: bool
        ) -> dict:
            """The heads as the store selects them: the address, version and deletion,
            then the columns asked for alone."""
            w.head_owners.append(list(uris))
            out = {}
            for u in uris:
                if (doc := w.docs.get(u)) is None:
                    continue
                row = {
                    "source_uri": u,
                    "namespace": ns,
                    "version": doc.version,
                    "superseded_at": None,
                    "title": doc.title,
                    "tags": doc.tags,
                    "revision": doc.revision,
                    "source_class": "",
                    "actor": "",
                    "label_set_id": 0,
                    "reach_removed": list(w.removed.get(u, ())),
                }
                out[u] = {c: row[c] for c in ("source_uri", "version", "superseded_at", *cols)}
            return out

        async def readable(
            org: str, targets: Iterable[tuple[str, str]], **_: Any
        ) -> set[tuple[str, str]]:
            # A mirror opens to no token (`authz.check_authorized`).
            return {t for t in targets if t[1] not in w.hidden and not is_reserved_name(t[0])}

        async def resolve(
            scope: Any, ends: Mapping[str, Any], owners: Any = (), **_: Any
        ) -> tuple[dict[str, Resolved], dict[Any, Any]]:
            found = {
                k: Resolved(
                    e.address,
                    NS,
                    NS,
                    e.address,
                    "live",
                    title=e.address,
                    copies=w.end_copies.get(e.address, ()),
                )
                for k, e in ends.items()
                if e.address not in w.hidden
            }
            return found, {}

        async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[DocumentRow]:
            w.text_reads += 1
            w.read_owners.append(list(uris))
            return [w.docs[u] for u in uris if u in w.docs]

        monkeypatch.setattr(sources_store, "get_source", get_source)
        monkeypatch.setattr(mirrors, "live_mirrors", live_mirrors)
        monkeypatch.setattr(sources_store, "sample_source_uris", sample_source_uris)
        monkeypatch.setattr(item_links_write, "links_open", links_open)
        monkeypatch.setattr(source_profile, "read", read)
        monkeypatch.setattr(source_profile, "known_numbers", known_numbers)
        monkeypatch.setattr(link_audits, "load_relations", load_relations)
        for name, fn in (
            ("candidates", candidates),
            ("live_samples", live_samples),
            ("samples", samples),
            ("sample", sample),
            ("insert_samples", insert_samples),
            ("insert_label", insert_label),
            ("label_counts", label_counts),
        ):
            monkeypatch.setattr(store, name, fn)
        monkeypatch.setattr(item_links_read, "scope_for", scope_for)
        monkeypatch.setattr(link_targets, "readable", readable)
        monkeypatch.setattr(item_links_read, "resolve", resolve)
        monkeypatch.setattr(documents_store, "head_columns", head_columns)
        monkeypatch.setattr(documents_store, "get_many_by_uris", get_many_by_uris)
        monkeypatch.setattr(link_audits, "Proofs", lambda plan, items: (plan, items))
        monkeypatch.setattr(source_publication, "retain", w.retained.append)
        monkeypatch.setattr(
            link_audits,
            "note_document",
            lambda ns, uri, *, revision: w.noted.append((ns, uri, revision)),
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    link_audits._serving.clear()
    link_audits._starts.clear()
    link_audits._arms.clear()
    w = World()
    w.install(monkeypatch)
    # A person's own call over HTTP, as the dashboard makes it.
    with acting_as(PERSON), over_http():
        yield w


def _input(**kw: Any) -> KnowledgeLinksAuditInput:
    return KnowledgeLinksAuditInput.model_validate(
        {"org": ORG, "namespace": NS, "source": "tickets", "extractor": "ticket_refs", **kw}
    )


# --- the op's arguments -------------------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        {"action": "label"},
        {"action": "label", "sample_id": "0" * 16},
        {"action": "sample", "label": "correct"},
        {"action": "status", "sample_id": "0" * 16},
    ],
)
async def test_label_fields_belong_to_label(world: World, kw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as e:
        await link_audits.handle_knowledge_links_audit(_input(**kw))
    assert e.value.to_detail()["reason"] == "audit_args"


async def test_an_unknown_source_or_extractor_is_not_found(world: World) -> None:
    with pytest.raises(NotFoundError, match="no source of that name"):
        await link_audits.handle_knowledge_links_audit(_input(source="board"))
    with pytest.raises(NotFoundError, match="no extractor of that id and version"):
        await link_audits.handle_knowledge_links_audit(_input(extractor="other_refs"))
    with pytest.raises(NotFoundError, match="no extractor of that id and version"):
        await link_audits.handle_knowledge_links_audit(_input(version=3))


async def test_only_the_current_version_is_sampled_or_labelled(world: World) -> None:
    for kw in (
        {"action": "sample"},
        {"action": "label", "sample_id": "0" * 16, "label": "correct"},
    ):
        with pytest.raises(PreconditionFailedError) as e:
            await link_audits.handle_knowledge_links_audit(_input(version=1, **kw))
        assert (e.value.status_code, e.value.to_detail()["reason"]) == (
            409,
            "extractor_version_not_current",
        )
    earlier = await link_audits.handle_knowledge_links_audit(_input(version=1))
    # An earlier version's rows read as leads, whatever its labels, and no label it could
    # be given would promote it.
    # Its origin is not stored: the profile names the current version's alone.
    assert (earlier.version, earlier.serving, earlier.origin) == (1, "lead", None)
    assert earlier.labels_to_promote is None


async def test_status_answers_before_the_gate_and_sample_waits(world: World) -> None:
    world.gate = False
    status = await link_audits.handle_knowledge_links_audit(_input())
    assert (status.version, status.labels, status.labels_to_promote, status.lower_bound) == (
        2,
        0,
        73,
        None,
    )
    assert (status.serving, status.verdict, status.floor) == ("lead", "undecided", 0.95)
    with pytest.raises(LoomServerError) as e:
        await link_audits.handle_knowledge_links_audit(_input(action="sample"))
    assert (e.value.status_code, e.value.to_detail()["reason"]) == (503, "rollout_incomplete")
    assert world.candidate_calls == []


# --- drawing and showing samples ----------------------------------------------------------


def _stored(link: Mapping[str, Any], revision: int, span: tuple[int, int]) -> dict[str, Any]:
    """`link` as a sample drawn at the owner's `revision`, unlabelled."""
    return store.sample_row(
        org=ORG,
        namespace=NS,
        source="tickets",
        extractor="ticket_refs",
        version=2,
        owner_namespace=NS,
        owner_revision=revision,
        link=link,
        span=span,
        actor="sys",
    )


async def test_sample_skips_drawn_and_invisible(world: World) -> None:
    world.docs = {
        A: _doc(A, "Login fails", "Blocked by OPS-7 since Monday."),
        B: _doc(B, "Hidden", "See OPS-7."),
        C: _doc(C, "Old", "See OPS-7."),
        TARGET: _doc(TARGET, "Root cause", "x"),
    }
    world.hidden = {B}
    drawn = _link(C, sample_id="00000000000000aa")
    world.rows[drawn["sample_id"]] = _stored(
        drawn, 4, (len("Old\n\nSee "), len("Old\n\nSee OPS-7"))
    )
    world.rows[drawn["sample_id"]]["label"] = "correct"
    world.candidates = [
        _link(A, sample_id="00000000000000a1"),
        _link(B, sample_id="00000000000000b1"),
        drawn,
    ]
    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))

    # The version holds one sample, so the draw opens the second start and the third,
    # then the first in place of the two that read to the end, then the first again past
    # the link it kept; a link drawn already, or examined in a round before, is not read
    # again.
    assert world.candidate_calls == [
        {"asserter": ASSERTER, "arms": [Position(B), Position(C)], "drawn": ["00000000000000aa"]},
        {
            "asserter": ASSERTER,
            "arms": [Position(A)],
            "drawn": ["00000000000000aa", "00000000000000b1"],
        },
        {
            "asserter": ASSERTER,
            "arms": [Position(*_key(world.candidates[0]))],
            "drawn": ["00000000000000a1", "00000000000000aa", "00000000000000b1"],
        },
    ]
    [shown] = answer.samples
    assert (shown.sample_id, shown.owner.address, shown.owner.title) == (
        "00000000000000a1",
        A,
        "Login fails",
    )
    assert shown.span is not None and shown.span.text == "OPS-7" and not shown.stale
    # The span counts the title, the blank line and the body as one text.
    whole = "Login fails\n\nBlocked by OPS-7 since Monday."
    assert whole[shown.span.start : shown.span.end] == "OPS-7"
    assert (shown.span.before, shown.span.after) == ("Login fails\n\nBlocked by ", " since Monday.")
    assert (shown.from_.address, shown.to.address, shown.to.state) == (A, TARGET, "live")
    assert shown.model_dump(by_alias=True)["from"]["address"] == A
    [row] = [r for r in world.inserted if r["sample_id"] == "00000000000000a1"]
    assert (row["label"], row["version"], row["owner_revision"], row["user_id"]) == (
        "unlabelled",
        store.SAMPLE_VERSION,
        4,
        "-",
    )
    assert world.noted == [(NS, A, 4)]
    assert (answer.correct, answer.unlabelled) == (1, 1)
    # One scope for the call, and each round's owners' text read once.
    assert (world.scopes, world.text_reads) == (1, 1)


def test_a_span_is_cut_from_the_title_and_body_as_one_text() -> None:
    """Every window of the text a span counts in, the title, a blank line and the body, is
    cut from the title and the body as from the three joined."""
    doc = _doc(A, "OPS-7 fails", "Blocked by OPS-7.")
    whole = "OPS-7 fails\n\nBlocked by OPS-7."
    windows = [(i, j) for i in range(len(whole) + 2) for j in range(i, len(whole) + 3)]
    assert [w for w in windows if link_audits._joined(doc, *w) != whole[w[0] : w[1]]] == []


async def test_a_draw_spreads_its_samples_over_the_starts(world: World) -> None:
    """Each start's owner holds four readable links. A draw keeps one sample from each
    start it opens, and the next draw, the first one's samples labelled, opens the starts
    past them, so every start gives a sample before one gives a second."""
    owners = [f"https://tracker.example.com/OPS/{100 + i}" for i in range(6)]
    refs = [f"OPS-{200 + j}" for j in range(4)]
    world.docs = {u: _doc(u, "Ticket", f"Blocked by {', '.join(refs)}.") for u in owners}
    world.candidates = [
        _link(u, f"https://tracker.example.com/OPS/{200 + j}", f"{i:08x}{j:08x}")
        for i, u in enumerate(owners)
        for j in range(len(refs))
    ]
    world.starts = owners

    first = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=4))
    for row in world.rows.values():
        row["label"] = "correct"
    second = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=4))

    assert [s.owner.address for s in first.samples] == owners[:4]
    assert [s.owner.address for s in second.samples] == [*owners[4:], *owners[:2]]
    # One arm a sample, in one statement a draw.
    assert [len(c["arms"]) for c in world.candidate_calls] == [4, 4]


async def test_the_starts_of_a_draw_are_the_same_under_every_label_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draw's starts are its source's, read under the plain filter of the namespace and
    kept for every caller, so the draws of callers whose label scopes differ walk one ring
    of starts and spread their samples over it. Fails when the starts read takes the
    caller's label scope: a caller whose scope leaves out a start's row would draw from
    another ring."""
    held = [LabelScope(targets=(NS,))]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(held[0], targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    tag = "source:tickets"
    assert await link_audits._draw_starts(SRC, NS, tag) == (A, B, C)
    held[0] = LabelScope(targets=(NS,), unheld={NS: ("finance#0:default_label",)})
    assert await link_audits._draw_starts(SRC, NS, tag) == (A, B, C)
    assert world.starts_reads == [(NS, tag)]
    assert world.starts_labels == [label_scope.every_row(NS)]


async def test_a_draw_reads_on_past_the_links_it_left_out(world: World) -> None:
    """Every arm's first links are of owners the caller cannot read. A draw reads on past
    them round after round, and the next call reads on from where the last one stopped,
    to the readable links behind them."""
    owners = [f"https://tracker.example.com/OPS/{100 + i}" for i in range(24)]
    world.docs = {u: _doc(u, f"Ticket {u[-3:]}", "Blocked by OPS-7.") for u in owners}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    world.hidden = set(owners[:20])
    world.candidates = [_link(u, sample_id=f"{i:016x}") for i, u in enumerate(owners)]
    world.starts = [owners[0]]
    per_call = link_audits.DRAW_ROUNDS * link_audits.PER_START

    first = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    examined = len(world.candidate_calls)
    second = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert first.samples == [] and examined == link_audits.DRAW_ROUNDS
    # The second call's arm starts past the last link the first examined.
    assert world.candidate_calls[examined]["arms"] == [
        Position(*_key(world.candidates[per_call - 1]))
    ]
    [shown] = second.samples
    assert shown.owner.address == owners[20] and shown.span is not None


async def test_an_arm_past_the_last_link_is_not_read_again(world: World) -> None:
    world.docs = {TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    world.hidden = {A}
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=3))
    calls = len(world.candidate_calls)
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=3))
    # Each start's arm read to the end of the links: the hour's next call reads none.
    assert calls == 1 and len(world.candidate_calls) == calls


async def test_a_link_retracted_since_is_not_drawn(world: World) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    world.retracted = {"00000000000000a1"}
    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert answer.samples == [] and world.inserted == []


@pytest.mark.parametrize(
    ("relation", "stored", "swapped"),
    [
        # an inverse spelling: stored under its relation, the ends swapped
        ("blocked_by", "blocks", True),
        # an alias: stored under the relation it names
        ("related_to", "references", False),
    ],
)
async def test_a_link_is_matched_in_the_form_it_is_stored(
    world: World, relation: str, stored: str, swapped: bool
) -> None:
    rule = {**TICKET, "output": [{"type": "link", "relation": relation}]}
    world.profile = StoredProfile(SourceProfile.model_validate({"extractors": [rule]}), version=3)
    world.docs = {A: _doc(A, "Login fails", "Waits on OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    link = _link(A, sample_id="00000000000000a1", relation=stored, swapped=swapped)
    world.candidates = [link]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    [shown] = answer.samples
    assert (shown.relation, shown.from_.address, shown.to.address) == (
        stored,
        link["from_address"],
        link["to_address"],
    )
    assert shown.span is not None and shown.span.text == "OPS-7"


async def test_a_link_whose_match_is_gone_is_not_drawn(world: World) -> None:
    # The owner was edited and not derived again: its text no longer asserts the link.
    world.docs = {A: _doc(A, "Login fails", "Fixed now."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert answer.samples == [] and world.inserted == []


def _hiding(doc: DocumentRow, passage: str) -> DocumentRow:
    """`doc` with `passage` of its text marked as one its file hid (`vanish`), which no
    person showed to agents."""
    at = doc.content.index(passage)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(passage), "vanish", "", at, at + len(passage)
    )
    return doc.model_copy(
        update={"hidden_json": hidden_text.spans_json([span], checked=True), "hidden_checked": 1}
    )


async def test_the_match_is_found_in_the_text_a_read_serves(world: World) -> None:
    """The extractor runs over the text the derive reads, without the passages a read
    leaves out: a link only such a passage states, which the derive does not give, is
    not drawn, and a match past one is cut from the stored text at its stored place, not
    at the first match in the stored text, inside the passage."""
    passage = "Waits on OPS-7."
    only = _hiding(_doc(A, "Login fails", f"Slow.\n\n{passage}\n\nStill slow."), passage)
    after = _hiding(_doc(B, "Login fails", f"{passage}\n\nBlocked by OPS-7."), passage)
    world.docs = {A: only, B: after, TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [
        _link(A, sample_id="00000000000000a1"),
        _link(B, sample_id="00000000000000b1"),
    ]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))

    [shown] = answer.samples
    assert shown.from_.address == B and shown.span is not None
    at = len("Login fails\n\n") + after.content.index("Blocked by OPS-7") + len("Blocked by ")
    assert (shown.span.start, shown.span.end, shown.span.text) == (at, at + 5, "OPS-7")


async def test_a_revised_owner_is_cut_again_or_its_sample_retired(world: World) -> None:
    world.docs = {
        A: _doc(A, "Login fails", "Blocked by OPS-7."),
        B: _doc(B, "Slow page", "See OPS-7."),
        C: _doc(C, "Crash", "Also OPS-7."),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    world.candidates = [_link(u, sample_id=f"00000000000000{n}") for n, u in (("a1", A), ("b1", B))]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))
    # A still asserts the link at its new revision, B no longer does; C was added since.
    world.docs[A] = _doc(A, "Login fails", "Rewritten. Still waits on OPS-7.", revision=5)
    world.docs[B] = _doc(B, "Slow page", "Rewritten: nothing about it here.", revision=5)
    world.candidates.append(_link(C, sample_id="00000000000000c1"))
    world.noted.clear()

    again = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))

    # A is cut again from its text now; B's stale sample does not fill the count, so C is
    # drawn beside it, and B, retired, leaves the unlabelled count.
    cut, drawn = again.samples
    assert (cut.sample_id, cut.owner_revision, cut.stale, cut.owner.state) == (
        "00000000000000a1",
        5,
        False,
        "live",
    )
    assert cut.span is not None and cut.span.text == "OPS-7"
    assert world.rows["00000000000000a1"]["owner_revision"] == 5
    assert world.rows["00000000000000a1"]["version"] == store.SAMPLE_VERSION + 1
    assert drawn.sample_id == "00000000000000c1"
    assert {n[1] for n in world.noted} == {A, C}
    retired = world.rows["00000000000000b1"]
    assert (retired["removed"], retired["version"]) == (1, store.SAMPLE_VERSION + 1)
    assert again.unlabelled == 2

    # B asserts the link again; once the arms expire, a draw takes it above the retired row.
    world.docs[B] = _doc(B, "Slow page", "Back to OPS-7.", revision=6)
    link_audits._arms.clear()
    roomy = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=5))
    assert [s.sample_id for s in roomy.samples] == [
        f"00000000000000{n}" for n in ("a1", "c1", "b1")
    ]
    back = world.rows["00000000000000b1"]
    assert (back["removed"], back["version"], back["owner_revision"]) == (
        0,
        store.SAMPLE_VERSION + 2,
        6,
    )


async def test_gone_samples_are_retired_and_a_call_reads_a_bounded_few(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Samples left unlabelled whose owner was deleted or whose match is gone are retired
    by the call that finds them, the match gone answered last with no text while room is
    left, so the next call does not read them again; samples the caller cannot read cost
    a call at most one batch past those its count takes."""
    monkeypatch.setattr(link_audits, "_TEXT_BATCH", 2)
    deleted, edited, hidden, also_hidden, readable = (
        f"https://tracker.example.com/OPS/{n}" for n in (11, 12, 13, 14, 15)
    )
    span = (len("Ticket\n\nBlocked by "), len("Ticket\n\nBlocked by OPS-7"))
    for n, u in enumerate((deleted, edited, hidden, also_hidden, readable), 1):
        world.docs[u] = _doc(u, "Ticket", "Blocked by OPS-7.")
        drawn = _link(u, sample_id=f"00000000000000a{n}")
        world.rows[drawn["sample_id"]] = _stored(drawn, 4, span)
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    del world.docs[deleted]
    world.docs[edited] = _doc(edited, "Ticket", "Fixed, nothing to see.", revision=5)
    world.hidden = {hidden, also_hidden}

    first = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    # Two batches for a count of one: the readable sample behind them is not read.
    assert world.head_owners == [[deleted, edited], [hidden, also_hidden]]
    assert world.read_owners == [[edited]]
    [stale] = first.samples
    assert (stale.sample_id, stale.span, stale.stale) == ("00000000000000a2", None, True)
    assert [world.rows[f"00000000000000a{n}"]["removed"] for n in range(1, 6)] == [1, 1, 0, 0, 0]
    assert first.unlabelled == 3

    world.head_owners.clear()
    second = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert world.head_owners == [[hidden, also_hidden], [readable]]
    assert [s.sample_id for s in second.samples] == ["00000000000000a5"]


async def test_receipts_name_only_the_samples_answered(world: World) -> None:
    """Three drawn samples wait unlabelled: an answer of one shows that owner's text and
    records its receipt alone, and draws nothing."""
    world.docs = {u: _doc(u, f"Ticket {u[-1]}", "Blocked by OPS-7.") for u in (A, B, C)}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))
    for n, u in (("a1", A), ("b1", B), ("c1", C)):
        drawn = _link(u, sample_id=f"00000000000000{n}")
        world.rows[drawn["sample_id"]] = _stored(drawn, 4, span)

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    [shown] = answer.samples
    assert shown.sample_id == "00000000000000a1" and shown.span is not None
    assert world.noted == [(NS, A, 4)]
    assert world.candidate_calls == []


async def test_a_withheld_owner_s_sample_waits_until_it_is_served(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sample whose owner a read of the namespace leaves out is neither shown nor
    retired, and the owner is not read: the sample is answered again once it is served."""
    world.docs = {u: _doc(u, f"Ticket {u[-1]}", "Blocked by OPS-7.") for u in (A, B)}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))
    for n, u in (("a1", A), ("b1", B)):
        drawn = _link(u, sample_id=f"00000000000000{n}")
        world.rows[drawn["sample_id"]] = _stored(drawn, 4, span)
    withheld = {A}

    async def served(org: str, namespace: str, uris: Iterable[str], **_: Any) -> list[str]:
        return [u for u in uris if u not in withheld]

    monkeypatch.setattr(copy_freshness, "served", served)

    held = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert [s.sample_id for s in held.samples] == ["00000000000000b1"]
    assert world.head_owners == [[B]] and world.read_owners == [[B]]
    assert world.rows["00000000000000a1"]["removed"] == 0
    withheld.clear()
    again = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert [s.sample_id for s in again.samples] == ["00000000000000a1"]


async def test_waiting_samples_are_read_until_the_count_is_held(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The samples waiting unlabelled are read a batch at a time, in sample-id order, until
    a call holds as many as it answers: a call for one reads the first batch alone, so its
    cost follows the count rather than the samples waiting."""
    monkeypatch.setattr(link_audits, "_TEXT_BATCH", 2)
    world.docs = {u: _doc(u, f"Ticket {u[-1]}", "Blocked by OPS-7.") for u in (A, B, C)}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))
    for n, u in (("a1", A), ("b1", B), ("c1", C)):
        drawn = _link(u, sample_id=f"00000000000000{n}")
        world.rows[drawn["sample_id"]] = _stored(drawn, 4, span)

    one = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert [s.sample_id for s in one.samples] == ["00000000000000a1"]
    assert world.read_owners == [[A, B]]
    world.read_owners.clear()
    every = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=3))
    assert [s.sample_id for s in every.samples] == [
        f"00000000000000{n}" for n in ("a1", "b1", "c1")
    ]
    assert world.read_owners == [[A, B], [C]] and world.candidate_calls == []


async def test_a_mirrored_source_is_drawn_from_its_mirror(world: World) -> None:
    """A mirrored source's links live in its namespace's mirror, under its id: the draw
    starts from the mirror's copies, admitted by their access list, reads its asserter
    there, and shows each owner by its address, the copy's suffix left out. The answer
    retains one proof over the copies its sample rests on, its owner's and its end's, so
    access to either that ends before it is sent refuses it."""
    world.source, world.owner_ns, world.mirror = MIRRORED, MIRROR, MIRROR
    copy = mirror_uri(A, MIRRORED.source_id)
    tags = (source_id_tag(MIRRORED.source_id),)
    world.docs = {
        copy: _doc(copy, "Login fails", "Blocked by OPS-7.", tags=tags),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    target_copy = mirror_uri(TARGET, MIRRORED.source_id)
    world.end_copies = {
        TARGET: (Admitted(NS, {"namespace": MIRROR, "source_uri": target_copy}, {}),)
    }
    world.starts = [copy]
    world.candidates = [{**_link(A, sample_id="00000000000000a1"), "owner_uri": copy}]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert world.starts_reads == [(MIRROR, source_id_tag(MIRRORED.source_id))]
    assert [c["asserter"] for c in world.candidate_calls] == [MIRRORED_ASSERTER]
    [shown] = answer.samples
    assert (shown.owner.address, shown.from_.address) == (A, A)
    assert shown.span is not None and shown.span.text == "OPS-7"
    [row] = world.inserted
    assert (row["namespace"], row["owner_namespace"], row["owner_uri"]) == (NS, MIRROR, copy)
    assert world.noted == [(MIRROR, copy, 4)]
    [(plan, held)] = world.retained
    assert plan is (await item_links_read.scope_for(ORG, NS)).plan
    assert sorted(a.candidate["source_uri"] for a in held) == sorted([copy, target_copy])
    # A copy the access list no longer admits is not drawn, and none of it is answered.
    link_audits._arms.clear()
    world.rows, world.hidden = {}, {copy}
    refused = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert refused.samples == [] and "Login fails" not in refused.model_dump_json()
    # In a namespace with no mirror the source holds no copy: nothing is drawn.
    world.mirror, world.rows, world.starts_reads = "", {}, []
    empty = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert empty.samples == [] and world.starts_reads == []


async def test_a_mirrored_sample_call_run_again_answers_the_samples_drawn_and_draws_none(
    world: World,
) -> None:
    """A sample call that showed a mirrored copy keeps no stored answer, so the same call
    sent again runs the handler. The second run answers the samples the first drew, reads
    no link to draw from and stores no sample row, and each run retains the proof of the
    copies its answer rests on."""
    world.source, world.owner_ns, world.mirror = MIRRORED, MIRROR, MIRROR
    tags = (source_id_tag(MIRRORED.source_id),)
    copies = [mirror_uri(owner, MIRRORED.source_id) for owner in (A, B)]
    world.docs = {c: _doc(c, "Login fails", "Blocked by OPS-7.", tags=tags) for c in copies}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    world.starts = copies
    world.candidates = [
        {**_link(A, sample_id="00000000000000a1"), "owner_uri": copies[0]},
        {**_link(B, sample_id="00000000000000a2"), "owner_uri": copies[1]},
    ]
    request = _input(action="sample", count=2)

    first = await link_audits.handle_knowledge_links_audit(request)
    drawn, reads = list(world.inserted), len(world.candidate_calls)
    again = await link_audits.handle_knowledge_links_audit(request)

    assert [s.sample_id for s in first.samples] == ["00000000000000a1", "00000000000000a2"]
    assert again.samples == first.samples
    assert len(drawn) == 2 and world.inserted == drawn
    assert len(world.candidate_calls) == reads
    proved = [sorted(a.candidate["source_uri"] for a in held) for _, held in world.retained]
    assert proved == [sorted(copies), sorted(copies)]


_NO_ITEMS = per_item_scope.PerItemScope(per_item_scope.Items.NONE, per_item_scope.Rows.OWN)
# A group audience, bound as the gate binds the one a request names.
_GROUP = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


@contextlib.contextmanager
def _left_out(world: World, how: str) -> Iterator[None]:
    """Inside the block, a call whose read plan binds none of the mirrored source's
    copies: under a per-item scope that serves no item (`include_per_item` false or
    "own"), for an audience that narrows the read, or with the plan binding another
    source of the same mirror alone."""
    if how == "no_items":
        with per_item_scope.bound(_NO_ITEMS):
            yield
        return
    if how == "audience":
        with reach.bound(_GROUP):
            yield
        return
    bound, world.bound = world.bound, {OTHER_MIRRORED_ID}
    try:
        yield
    finally:
        world.bound = bound


@pytest.mark.parametrize("how", ["no_items", "audience", "other_source"])
async def test_a_mirrored_sample_is_withheld_unless_the_plan_binds_its_source(
    world: World, how: str
) -> None:
    """A mirrored source's samples are read only where the caller's read plan binds its
    copies, as `knowledge.get` answers a copy outside the plan as no document: under a
    per-item scope that serves no item, for an audience, or a plan that binds only another
    source of the mirror, none is drawn or shown, the mirror is not read, the draw's arms stay where
    they were, and a label of a sample drawn before answers as a missing one. The same
    caller, its source bound, is shown the sample."""
    world.source, world.owner_ns, world.mirror = MIRRORED, MIRROR, MIRROR
    copy = mirror_uri(A, MIRRORED.source_id)
    tags = (source_id_tag(MIRRORED.source_id),)
    world.docs = {
        copy: _doc(copy, "Login fails", "Blocked by OPS-7.", tags=tags),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    world.starts = [copy]
    world.candidates = [{**_link(A, sample_id="00000000000000a1"), "owner_uri": copy}]

    with _left_out(world, how):
        left_out = await link_audits.handle_knowledge_links_audit(_input(action="sample"))
    assert left_out.samples == [] and "Login fails" not in left_out.model_dump_json()
    assert (world.starts_reads, world.candidate_calls, world.head_owners) == ([], [], [])
    assert world.inserted == [] and world.noted == [] and world.retained == []

    admitted = await link_audits.handle_knowledge_links_audit(_input(action="sample"))
    [shown] = admitted.samples
    assert shown.span is not None and shown.span.text == "OPS-7"

    label = _input(action="label", sample_id=shown.sample_id, label="correct")
    with _left_out(world, how), pytest.raises(NotFoundError, match="no such audit"):
        await link_audits.handle_knowledge_links_audit(label)
    assert [r["label"] for r in world.rows.values()] == ["unlabelled"]


async def test_the_answer_echoes_the_audience_the_request_names(world: World) -> None:
    """Fails when the op takes no `audience`, which the gate then never reads from the
    body, so the call is served for the caller alone, or when the answer leaves out the
    echo by which a client tells an answer kept to its audience; one sent with none
    carries no such key."""
    op = OPERATIONS_BY_NAME["knowledge.links.audit"]
    asked = _input(audience="group:g")
    assert asked.audience == _GROUP.audience.sent
    with reach.bound(_GROUP):
        answer = gates.echoed(op, await link_audits.handle_knowledge_links_audit(asked))
    assert answer.model_dump()["audience"] == "group:g"
    alone = gates.echoed(op, await link_audits.handle_knowledge_links_audit(_input()))
    assert "audience" not in alone.model_dump()


async def test_an_ordinary_sources_samples_are_served_under_a_scope_that_serves_no_item(
    world: World,
) -> None:
    """A per-item scope that serves no item leaves out mirrored copies alone: a source
    whose items are the namespace's own is sampled and labelled as under any other."""
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    with per_item_scope.bound(_NO_ITEMS):
        answer = await link_audits.handle_knowledge_links_audit(_input(action="sample"))
        [shown] = answer.samples
        assert shown.span is not None and shown.span.text == "OPS-7"
        label = _input(action="label", sample_id=shown.sample_id, label="correct")
        labelled = await link_audits.handle_knowledge_links_audit(label)
    assert (labelled.correct, labelled.unlabelled) == (1, 0)


async def test_only_a_person_over_http_samples_or_labels(world: World) -> None:
    """Sample and label show stored item text, hidden passages too: an agent's admin token
    over HTTP, or a person's over MCP, is refused before any read, even of the source
    (the agent is refused for a source that does not exist, which a person is told is
    missing), and named as the act refused. Status answers counts, the interval and the
    serving state, no item text, to the agent too. A person's own HTTP call passes."""
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    sample = _input(action="sample")
    label = _input(action="label", sample_id="00000000000000a1", label="correct")
    missing = _input(action="sample", source="board")
    with acting_as(AGENT):
        for call in (sample, label, missing):
            with pytest.raises(AuthInsufficientError) as refused:
                await link_audits.handle_knowledge_links_audit(call)
            assert refused.value.extra == {"reason": "person_only", "refused_action": "link_audit"}
        status = await link_audits.handle_knowledge_links_audit(_input())
    with over_http(False):
        for call in (sample, label):
            with pytest.raises(AuthInsufficientError) as refused:
                await link_audits.handle_knowledge_links_audit(call)
            assert refused.value.extra == {"reason": "person_only", "refused_action": "link_audit"}
    assert (world.starts_reads, world.candidate_calls, world.head_owners) == ([], [], [])
    assert world.inserted == [] and world.read_owners == []
    assert (status.version, status.labels) == (2, 0)

    with pytest.raises(NotFoundError, match="no source of that name"):
        await link_audits.handle_knowledge_links_audit(missing)
    [shown] = (await link_audits.handle_knowledge_links_audit(sample)).samples
    labelled = await link_audits.handle_knowledge_links_audit(label)
    assert shown.sample_id == "00000000000000a1" and labelled.correct == 1


def _reads(world: World) -> list[int]:
    """How many reads and writes of each kind the world has recorded."""
    kinds = (
        world.starts_reads,
        world.candidate_calls,
        world.head_owners,
        world.read_owners,
        world.inserted,
        world.noted,
    )
    return [len(kind) for kind in kinds]


async def test_a_sample_is_refused_where_a_field_class_is_hidden_from_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sample reads the source, a link or an owner's text, or names a title,
    for a request a field class of the namespace is hidden from: an admin under an
    audience, or a person whose call runs through a bot or a trusted caller; or when the
    refusal names a value or a party of the request, differs for a source the namespace
    does not hold, or comes before the person check of an agent of a bot or of a bot a
    trusted caller carries; or when status, a label or the admin alone is refused for
    the class; or when a sample reads anything while the classes cannot be read."""
    title = "Call with ci@git.example"
    world.docs = {A: _doc(A, title, "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    parties_world(monkeypatch, [Declaration(NS, "customer", "contact", "facet:tickets/customer")])
    sample = _input(action="sample")
    missing = _input(action="sample", source="board")
    requests = await requests_with_another_party(
        monkeypatch, "knowledge.links.audit", org=ORG, namespace=NS
    )
    named = ("ci@git.example", "helper", "group:g", "u1", "gateway")
    for auth, bound in requests:
        reason = "person_only" if process_caller(auth) else "field_class_not_granted"
        with acting_as(auth), reach.bound(bound), over_http():
            for call in (sample, missing):
                with pytest.raises(AuthInsufficientError) as refused:
                    await link_audits.handle_knowledge_links_audit(call)
                assert refused.value.extra["reason"] == reason
                if reason == "field_class_not_granted":
                    assert not any(word in refused.value.message for word in named)
            status = await link_audits.handle_knowledge_links_audit(_input())
        assert (status.version, status.labels) == (2, 0)
    # Refused before the source is read: no sample is drawn, no arm moves and no read
    # receipt is noted.
    assert _reads(world) == [0, 0, 0, 0, 0, 0]
    assert link_audits._arms.get((ORG, NS, ASSERTER)) is None

    [shown] = (await link_audits.handle_knowledge_links_audit(sample)).samples
    assert (shown.sample_id, shown.owner.title) == ("00000000000000a1", title)
    person, bound = next((a, b) for a, b in requests if not process_caller(a))
    label = _input(action="label", sample_id=shown.sample_id, label="correct")
    with acting_as(person), reach.bound(bound), over_http():
        labelled = await link_audits.handle_knowledge_links_audit(label)
    assert labelled.correct == 1

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    before = _reads(world)
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await link_audits.handle_knowledge_links_audit(sample)
    assert _reads(world) == before
    assert (await link_audits.handle_knowledge_links_audit(_input())).correct == 1


async def test_an_end_stored_where_a_field_class_is_hidden_reads_its_title_masked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a served sample names by its title an end stored in a namespace where a
    field class is hidden from the request, or withholds that end's address, namespace
    or state, the owner's title, the span, or the end's title from the admin alone; or
    when a sample is served while the classes of its ends cannot be read, or such a call
    loses the sample it drew."""
    contract = "Contract of ci@git.example"
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]

    async def resolve(
        scope: Any, ends: Mapping[str, Any], owners: Any = (), **_: Any
    ) -> tuple[dict[str, Resolved], dict[Any, Any]]:
        """The link's `to` end as stored in `ops`, every other end in the namespace."""
        found = {
            k: Resolved(e.address, "ops", "ops", e.address, "live", title=contract)
            if e.address == TARGET
            else Resolved(e.address, NS, NS, e.address, "live", title=e.address)
            for k, e in ends.items()
        }
        return found, {}

    monkeypatch.setattr(item_links_read, "resolve", resolve)
    # `ops` alone declares a class, so no sample of the namespace is refused.
    parties_world(monkeypatch, [Declaration("ops", "customer", "contact", "facet:board/customer")])
    sample = _input(action="sample")

    async def grants_unread(org: str, namespace: str) -> Any:
        raise ConnectionError("down")

    with monkeypatch.context() as unread:
        unread.setattr(field_access, "held", grants_unread)
        with pytest.raises(field_masking.FieldClassesUnavailable):
            await link_audits.handle_knowledge_links_audit(sample)
    # The draw is stored and nothing of it was shown: the next call answers the sample.
    assert [(r["sample_id"], r["label"]) for r in world.rows.values()] == [
        ("00000000000000a1", "unlabelled")
    ]
    assert world.noted == [] and world.retained == []

    [alone] = (await link_audits.handle_knowledge_links_audit(sample)).samples
    assert (alone.sample_id, alone.to.title) == ("00000000000000a1", contract)
    requests = await requests_with_another_party(
        monkeypatch, "knowledge.links.audit", org=ORG, namespace=NS
    )
    people = [(auth, bound) for auth, bound in requests if not process_caller(auth)]
    assert len(people) >= 2
    for auth, bound in people:
        with acting_as(auth), reach.bound(bound), over_http():
            [shown] = (await link_audits.handle_knowledge_links_audit(sample)).samples
        assert shown.sample_id == alone.sample_id
        assert (shown.owner, shown.span, shown.from_) == (alone.owner, alone.span, alone.from_)
        assert (shown.owner.title, shown.span.text) == ("Login fails", "OPS-7")
        assert (shown.to.title, shown.to.address, shown.to.namespace, shown.to.state) == (
            MASKED,
            TARGET,
            "ops",
            "live",
        )
        assert "ci@git.example" not in shown.to.model_dump_json()


async def test_an_end_is_masked_by_where_it_is_stored_for_the_admin_alone_too_and_only_when_titled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a served sample names by its title an end stored in a mirror whose
    namespace declares a field class hidden from the request, or shows the mirror's name
    for it; when it names an end by its title to the admin alone whose own grants list no
    class where the end is stored, or withholds the owner's title or the span from that
    admin; or when an untitled end stored where a class is hidden reads as masked."""
    contract = "Contract of ci@git.example"
    mirror = "acl-" + "1e" * 12
    eight, nine = "https://tracker.example.com/OPS/8", "https://tracker.example.com/OPS/9"
    world.docs = {
        A: _doc(A, "Login fails", "Blocked by OPS-7."),
        B: _doc(B, "Export stalls", "See OPS-8."),
        C: _doc(C, "Sync lags", "See OPS-9."),
    }
    world.candidates = [
        _link(A, sample_id="00000000000000a1"),
        _link(B, eight, "00000000000000b1"),
        _link(C, nine, "00000000000000c1"),
    ]
    stored = {
        # A copy in a mirror of `legal`, which its node shows.
        TARGET: Resolved(
            TARGET, mirror, "legal", mirror_uri(TARGET, OTHER_MIRRORED_ID), "live", title=contract
        ),
        eight: Resolved(eight, "ops", "ops", eight, "live", title=contract),
        nine: Resolved(nine, "ops", "ops", nine, "live"),
    }

    async def resolve(
        scope: Any, ends: Mapping[str, Any], owners: Any = (), **_: Any
    ) -> tuple[dict[str, Resolved], dict[Any, Any]]:
        """Each link's `to` end as `stored` has it, every other end in the namespace."""
        found = {
            k: stored.get(e.address)
            or Resolved(e.address, NS, NS, e.address, "live", title=e.address)
            for k, e in ends.items()
        }
        return found, {}

    async def owners_of(keys: Any, **_: Any) -> dict[tuple[str, str], str]:
        return {k: "legal" for k in keys if k == (ORG, mirror)}

    async def admin_of_the_source_alone(org: str, namespace: str, role: Role) -> bool:
        return namespace == NS

    def to_ends(answer: Any) -> dict[str, LinkAuditEnd]:
        return {s.owner.address: s.to for s in answer.samples}

    def rest(answer: Any) -> list[tuple[Any, ...]]:
        return [(s.sample_id, s.owner, s.span, s.from_) for s in answer.samples]

    monkeypatch.setattr(item_links_read, "resolve", resolve)
    monkeypatch.setattr(mirrors_store, "owners_of", owners_of)
    # `ops` and `legal` declare a class and the source's namespace none, so no sample of
    # it is refused.
    parties_world(
        monkeypatch,
        [
            Declaration("ops", "customer", "contact", "facet:board/customer"),
            Declaration("legal", "customer", "contact", "facet:contracts/customer"),
        ],
    )
    sample = _input(action="sample", count=3)
    whole = {
        A: LinkAuditEnd(address=TARGET, title=contract, namespace="legal", state="live"),
        B: LinkAuditEnd(address=eight, title=contract, namespace="ops", state="live"),
        C: LinkAuditEnd(address=nine, title="", namespace="ops", state="live"),
    }
    masked = {
        A: whole[A].model_copy(update={"title": MASKED}),
        B: whole[B].model_copy(update={"title": MASKED}),
        C: whole[C],
    }
    alone = await link_audits.handle_knowledge_links_audit(sample)
    assert to_ends(alone) == whole
    assert {s.owner.address: (s.owner.title, s.span and s.span.text) for s in alone.samples} == {
        A: ("Login fails", "OPS-7"),
        B: ("Export stalls", "OPS-8"),
        C: ("Sync lags", "OPS-9"),
    }
    # The admin alone, an admin of the source's namespace only: the grants it holds
    # where the ends are stored list no class.
    with monkeypatch.context() as own:
        own.setattr(authz, "row_reach", admin_of_the_source_alone)
        narrower = await link_audits.handle_knowledge_links_audit(sample)
    assert to_ends(narrower) == masked and rest(narrower) == rest(alone)
    requests = await requests_with_another_party(
        monkeypatch, "knowledge.links.audit", org=ORG, namespace=NS
    )
    people = [(auth, bound) for auth, bound in requests if not process_caller(auth)]
    assert len(people) >= 2
    for auth, bound in people:
        with acting_as(auth), reach.bound(bound), over_http():
            seen = await link_audits.handle_knowledge_links_audit(sample)
        assert to_ends(seen) == masked and rest(seen) == rest(alone)
        assert "ci@git.example" not in seen.model_dump_json()


async def test_the_arms_keep_the_hour_of_the_first_draw(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draw that moves the arms again keeps the time the first one stored them at, so
    they expire an hour after it however often admins draw: past that hour a draw starts
    from the starts again."""
    owners = [f"https://tracker.example.com/OPS/{100 + i}" for i in range(12)]
    world.docs = {u: _doc(u, "Ticket", "Blocked by OPS-7.") for u in owners}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    # Every owner unreadable: each draw moves the arm past the links it examined.
    world.hidden = set(owners)
    world.candidates = [_link(u, sample_id=f"{i:016x}") for i, u in enumerate(owners)]
    world.starts = [owners[0]]
    now = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    async def draw() -> None:
        await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    await draw()  # moves the arm past every link, one round of four at a time
    now[0] += 1_800
    await draw()  # finds no link past it: the arm is at the end
    calls = len(world.candidate_calls)
    now[0] += 1_799
    await draw()
    # Still the hour of the first draw: the arm at the end reads nothing.
    assert len(world.candidate_calls) == calls
    now[0] += 2
    await draw()
    assert world.candidate_calls[calls]["arms"] == [Position(owners[0])]


async def test_a_failed_insert_leaves_the_arms_where_they_were(world: World) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    world.fail_insert = True
    with pytest.raises(RuntimeError):
        await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert link_audits._arms.get((ORG, NS, ASSERTER)) is None

    world.fail_insert = False
    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    # The link the failed draw kept is drawn again, not skipped for the hour.
    assert [s.sample_id for s in answer.samples] == ["00000000000000a1"]


# --- labels -------------------------------------------------------------------------------


async def test_a_label_writes_a_later_version_with_the_caller(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    held = link_audits.ServingIndex((), frozenset(), time.monotonic())
    link_audits._serving.put(ORG, held)
    reads = IndexReads(monkeypatch, [])

    answer = await link_audits.handle_knowledge_links_audit(
        _input(action="label", sample_id="00000000000000a1", label="correct")
    )

    labelled = world.rows["00000000000000a1"]
    assert (labelled["label"], labelled["user_id"], labelled["session_id"]) == (
        "correct",
        "ops@acme.com",
        "-",
    )
    assert labelled["version"] > store.SAMPLE_VERSION
    assert (answer.correct, answer.labels, answer.labels_to_promote) == (1, 1, 72)
    assert answer.samples == []
    # The labelling replica's links reads keep the held index while one read behind
    # them takes the serving state again.
    refresh = link_audits._serving_reads.running(ORG)
    assert link_audits._serving.get(ORG) is held and refresh is not None
    assert await refresh is link_audits._serving.get(ORG) is not held
    assert reads.calls == ["sources", "profiles", "labels"]


async def test_label_of_an_unreadable_sample_is_not_found(world: World) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    world.hidden = {A}
    label = {"action": "label", "label": "incorrect"}

    with pytest.raises(NotFoundError) as theirs:
        await link_audits.handle_knowledge_links_audit(
            _input(sample_id="00000000000000a1", **label)
        )
    with pytest.raises(NotFoundError) as absent:
        await link_audits.handle_knowledge_links_audit(
            _input(sample_id="0123456789abcdef", **label)
        )

    assert str(theirs.value) == str(absent.value) == "no such audit sample"
    assert world.rows["00000000000000a1"]["label"] == "unlabelled"


async def test_an_owner_the_label_scope_leaves_out_is_neither_sampled_nor_labelled(
    world: World,
) -> None:
    """Owners are checked as a links read checks them, on heads carrying their namespace
    and label columns: one whose head carries a removal the caller does not hold is not
    drawn, and its sample, drawn by an admin who held it, answers as a missing one."""
    world.docs = {
        A: _doc(A, "Login fails", "Blocked by OPS-7."),
        B: _doc(B, "Quarterly close", "Blocked by OPS-7."),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    world.removed = {B: ("eng#1:finance",)}
    world.labels = LabelScope(targets=(NS,), unheld={NS: ("eng#1:finance",)})
    withheld = _link(B, sample_id="00000000000000b1")
    world.candidates = [_link(A, sample_id="00000000000000a1"), withheld]
    world.starts = [A, B]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))

    assert [s.sample_id for s in answer.samples] == ["00000000000000a1"]
    assert "Quarterly close" not in answer.model_dump_json()
    world.rows[withheld["sample_id"]] = _stored(withheld, 4, (0, 5))
    with pytest.raises(NotFoundError, match="no such audit sample"):
        await link_audits.handle_knowledge_links_audit(
            _input(action="label", sample_id="00000000000000b1", label="correct")
        )
    assert world.rows["00000000000000b1"]["label"] == "unlabelled"


async def test_a_label_written_as_its_version_stops_is_retired_and_refused(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    """An apply that stops the inline version, or a removal of the source, between the
    label's reads and its write retired the version's labels before the label landed:
    the check after the write finds it, retires the label and refuses it, so it never
    counts. An apply that changes something else leaves the label standing, and a shipped
    rule's labels outlive a profile that drops it."""
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    drawn = dict(world.rows["00000000000000a1"])
    IndexReads(monkeypatch, [])
    label = {"action": "label", "sample_id": "00000000000000a1", "label": "correct"}
    narrowed = SourceProfile.model_validate({"extractors": [{**TICKET, "version": 3}]})
    for change in (
        lambda: setattr(world, "profile", StoredProfile(narrowed, version=4)),
        lambda: setattr(world, "source", dataclasses.replace(SRC, source_id=str(uuid.uuid4()))),
    ):
        world.profile, world.source, world.rows["00000000000000a1"] = PROFILE, SRC, dict(drawn)
        world.after_label = change
        link_audits._serving.put(ORG, link_audits.ServingIndex((), frozenset(), time.monotonic()))
        with pytest.raises(PreconditionFailedError) as e:
            await link_audits.handle_knowledge_links_audit(_input(**label))
        assert e.value.to_detail()["reason"] == "extractor_version_not_current"
        retired = world.rows["00000000000000a1"]
        assert (retired["label"], retired["removed"]) == ("correct", 1)
        assert retired["version"] == world.inserted[-2]["version"] + 1
        # Refused, it still reads the serving state again.
        refresh = link_audits._serving_reads.running(ORG)
        assert refresh is not None and await refresh is link_audits._serving.get(ORG)

    world.profile, world.source, world.rows["00000000000000a1"] = PROFILE, SRC, dict(drawn)
    world.after_label = lambda: setattr(world, "profile", StoredProfile(PROFILE.profile, version=4))
    assert (await link_audits.handle_knowledge_links_audit(_input(**label))).correct == 1
    [shipped] = extractor_specs(DEFAULTS.profile.extractors, reference_rules.default_rules())
    world.profile = StoredProfile(SourceProfile.model_validate({"extractors": []}), version=5)
    assert await link_audits._holds_labels(SRC, shipped)


async def test_a_label_of_a_sample_whose_item_changed_is_refused(world: World) -> None:
    """A label judges the text the labeller was shown: once the owner changed, the sample
    is labelled only after a draw cuts it again."""
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    world.docs[A] = _doc(A, "Login fails", "Rewritten: still waits on OPS-7.", revision=5)
    label = {"action": "label", "sample_id": "00000000000000a1", "label": "correct"}

    with pytest.raises(PreconditionFailedError) as e:
        await link_audits.handle_knowledge_links_audit(_input(**label))
    assert (e.value.status_code, e.value.to_detail()["reason"]) == (409, "audit_sample_stale")
    assert world.rows["00000000000000a1"]["label"] == "unlabelled"

    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    labelled = await link_audits.handle_knowledge_links_audit(_input(**label))
    assert labelled.correct == 1


# --- the serving index --------------------------------------------------------------------


PROFILES = {SRC.source_id: PROFILE, OTHER.source_id: DEFAULTS, MIRRORED.source_id: PROFILE}
# The batch profile read, which `IndexReads` replaces.
READ_ORG = source_profile.read_org


class IndexReads:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        labels: list[dict[str, Any]],
        *,
        sources: Sequence[KnowledgeSource] = (SRC, OTHER),
        mirror: str = "",
    ) -> None:
        self.calls: list[str] = []
        self.fail = False
        reads = self

        async def index_sources_of(org: str) -> list[KnowledgeSource]:
            reads.calls.append("sources")
            return list(sources)

        async def live_mirrors(org: str, namespaces: Sequence[str]) -> dict[str, str]:
            reads.calls.append("mirrors")
            return {ns: mirror for ns in namespaces} if mirror else {}

        async def read_org(
            org: str, sources: Sequence[KnowledgeSource]
        ) -> dict[str, StoredProfile]:
            reads.calls.append("profiles")
            return {s.source_id: PROFILES[s.source_id] for s in sources}

        async def org_label_counts(org: str) -> list[dict[str, Any]]:
            reads.calls.append("labels")
            if reads.fail:
                raise RuntimeError("store down")
            return labels

        monkeypatch.setattr(sources_store, "index_sources_of", index_sources_of)
        monkeypatch.setattr(mirrors, "live_mirrors", live_mirrors)
        monkeypatch.setattr(source_profile, "read_org", read_org)
        monkeypatch.setattr(store, "org_label_counts", org_label_counts)


def _counts(
    ns: str, source: str, ext: str, version: int, correct: int, incorrect: int
) -> dict[str, Any]:
    return {
        "namespace": ns,
        "source_name": source,
        "extractor_id": ext,
        "extractor_version": version,
        "correct": correct,
        "incorrect": incorrect,
    }


@pytest.fixture
def fresh() -> Iterator[None]:
    link_audits._serving.clear()
    link_audits._failed.clear()
    link_audits._floor.by_org, link_audits._floor.last = {}, ""
    yield
    link_audits._serving.clear()
    link_audits._failed.clear()
    link_audits._floor.by_org, link_audits._floor.last = {}, ""


async def test_serving_index_reads_sources_profiles_and_labels(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    reads = IndexReads(monkeypatch, [_counts(NS, "tickets", "ticket_refs", 2, 73, 0)])

    index = await link_audits.serving_index(ORG)
    again = await link_audits.serving_index(ORG)

    assert reads.calls == ["sources", "profiles", "labels"] and again is index
    assert index is not None
    by_ref = {a.ref: a.serving.serving for a in index.versions}
    assert by_ref == {"tickets/ticket_refs@2": "strong", "board/closing_references@1": "strong"}
    assert index.strong == {
        (NS, ASSERTER),
        ("ops", "extractor:board/closing_references@1"),
    }


class Statements:
    """A client that counts the statements sent to it and answers each with no row."""

    def __init__(self) -> None:
        self.sent = 0

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sent += 1
        return []


async def test_a_miss_reads_profiles_one_statement_a_batch(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A miss reads the sources and the labels in one statement each, and the profiles in
    one for each `_PROFILE_NAMES` sources: its cost grows with the org's sources, one
    statement past each batch, never one a source."""
    batch = source_rules._PROFILE_NAMES
    many = [
        KnowledgeSource(ORG, f"ns-{i % 5}", f"src-{i:03}", "linear", str(uuid.UUID(int=i + 1)))
        for i in range(2 * batch + 1)
    ]
    reads = IndexReads(monkeypatch, [], sources=many)
    monkeypatch.setattr(source_profile, "read_org", READ_ORG)
    profiles = Statements()
    monkeypatch.setattr(source_rules, "_default_client", lambda: profiles)

    index = await link_audits.serving_index(ORG)

    assert reads.calls == ["sources", "labels"] and profiles.sent == 3
    assert index is not None and index.versions == ()


async def test_an_org_with_no_source_reads_no_label(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """With no active source that holds links the index lists nothing, so its labels go
    unread, and the empty index is kept like any other."""
    reads = IndexReads(monkeypatch, [], sources=())

    index = await link_audits.serving_index(ORG)
    again = await link_audits.serving_index(ORG)

    assert reads.calls == ["sources"] and again is index
    assert index is not None and (index.versions, index.strong) == ((), frozenset())
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset())


async def test_a_mirrored_source_is_audited_under_its_mirror(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A mirrored source's rows name no mirror: the index reads its namespace's live
    mirror, in one more statement, and lists its versions under the mirror its links are
    stored in; in a namespace with no mirror it holds no copy and lists nothing."""
    passing = [_counts(NS, "tickets", "ticket_refs", 2, 73, 0)]
    reads = IndexReads(monkeypatch, passing, sources=(MIRRORED, OTHER), mirror=MIRROR)

    index = await link_audits.serving_index(ORG)

    assert reads.calls == ["sources", "mirrors", "profiles", "labels"]
    assert index is not None and (MIRROR, MIRRORED_ASSERTER) in index.strong
    assert await link_audits.downgrade_for(ORG, [NS, MIRROR]) == StrongOnly(
        frozenset({(MIRROR, MIRRORED_ASSERTER)})
    )
    link_audits._serving.clear()
    IndexReads(monkeypatch, [], sources=(MIRRORED,), mirror=MIRROR)
    [due] = await link_audits.due_versions(ORG, NS)
    assert (due.audited.ref, due.audited.owner_namespace, due.state) == (
        "tickets/ticket_refs@2",
        MIRROR,
        "too_few_labels",
    )
    link_audits._serving.clear()
    IndexReads(monkeypatch, [], sources=(MIRRORED,))
    assert await link_audits.due_versions(ORG, NS) == []


async def test_callers_that_miss_the_index_at_once_share_one_read(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    reads = IndexReads(monkeypatch, [])
    first, second = await asyncio.gather(
        link_audits.serving_index(ORG), link_audits.serving_index(ORG)
    )
    assert first is second and reads.calls == ["sources", "profiles", "labels"]


async def test_a_due_index_answers_while_one_read_replaces_it_behind(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """Half its life old, an org's index still answers every links read at once while one
    read behind them replaces it; past its life, a read waits on its own read."""
    reads = IndexReads(monkeypatch, [])
    now = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    held = await link_audits.serving_index(ORG)
    now[0] += link_audits.SERVING_REFRESH_S

    due = await link_audits.serving_index(ORG)
    again = await link_audits.serving_index(ORG)
    refresh = link_audits._serving_reads.running(ORG)

    assert due is held and again is held and refresh is not None
    replaced = await refresh
    assert await link_audits.serving_index(ORG) is replaced is not held
    assert reads.calls == ["sources", "profiles", "labels"] * 2
    now[0] += link_audits.SERVING_LIFE_S
    assert await link_audits.serving_index(ORG) is not replaced
    assert len(reads.calls) == 9


async def test_a_label_does_not_take_an_index_read_begun_before_it(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A read of the index runs, its labels read, when a label reads it again: the read
    the label starts, which holds it, is the one kept and served, and the earlier read's
    answer, ending after it, is not stored over it."""
    labels: list[dict[str, Any]] = []
    IndexReads(monkeypatch, labels)
    reading, gate = asyncio.Event(), asyncio.Event()
    calls = 0

    async def org_label_counts(org: str) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        seen = list(labels)
        if calls == 1:
            reading.set()
            await gate.wait()
        return seen

    monkeypatch.setattr(store, "org_label_counts", org_label_counts)
    before = asyncio.ensure_future(link_audits.serving_index(ORG))
    await reading.wait()

    labels.append(_counts(NS, "tickets", "ticket_refs", 2, 73, 0))
    link_audits._relabelled(ORG)
    refresh = link_audits._serving_reads.running(ORG)
    assert refresh is not None
    after = await asyncio.wait_for(refresh, 5)
    gate.set()
    earlier = await before

    assert (NS, ASSERTER) in after.strong and (NS, ASSERTER) not in earlier.strong
    assert link_audits._serving.get(ORG) is after and calls == 2
    assert await link_audits.serving_index(ORG) is after


async def test_a_label_leaves_another_orgs_index_read_to_land(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A label in one org touches no other org's index: a read of another org's index
    running across the label is stored, so that org's next links read takes it."""
    IndexReads(monkeypatch, [])
    reading, gate = asyncio.Event(), asyncio.Event()

    async def org_label_counts(org: str) -> list[dict[str, Any]]:
        if org == "beta":
            reading.set()
            await gate.wait()
        return []

    monkeypatch.setattr(store, "org_label_counts", org_label_counts)
    held = link_audits.ServingIndex((), frozenset(), time.monotonic())
    link_audits._serving.put(ORG, held)
    other = asyncio.ensure_future(link_audits.serving_index("beta"))
    await reading.wait()

    link_audits._relabelled(ORG)
    refresh = link_audits._serving_reads.running(ORG)
    assert refresh is not None and link_audits._serving.get(ORG) is held
    await refresh
    gate.set()
    stored = await other

    assert stored is not None and link_audits._serving.get("beta") is stored


async def test_serving_index_unreadable_fails_closed(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    reads = IndexReads(monkeypatch, [])
    reads.fail = True
    degradations.begin()
    assert await link_audits.serving_index(ORG) is None
    assert await link_audits.downgrade_for(ORG, [NS]) is EVERY_EXTRACTOR
    # The answer says why its extractor links are leads.
    assert degradations.current() == ["knowledge: extractor_links_lead (serving_unread)"]


async def test_downgrade_binds_the_strong_pairs_in_reach(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    IndexReads(monkeypatch, [_counts(NS, "tickets", "ticket_refs", 2, 73, 0)])
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset({(NS, ASSERTER)}))
    # A fresh inline extractor serves leads: no pair of its namespace is bound.
    link_audits._serving.clear()
    IndexReads(monkeypatch, [])
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset())


def _mirrored_pair(i: int) -> tuple[str, str]:
    """A strong pair as a mirrored source's shipped extractor names it, by the source's id."""
    return ("platform-eng", f"extractor:11111111-2222-4333-8444-{i:012x}/closing_references@1")


async def test_downgrade_binds_what_one_parameter_carries(fresh: None) -> None:
    """The strong pairs in reach are bound while the links read's one parameter carries
    them as the driver renders them; one pair more and every extractor link of the read
    is a lead, which its answer says."""
    degradations.begin()
    pairs: list[tuple[str, str]] = []
    size = 2
    while size + ch_params.rendered_width(_mirrored_pair(len(pairs))) <= ch_params.FIELD_BYTES:
        size += ch_params.rendered_width(_mirrored_pair(len(pairs)))
        pairs.append(_mirrored_pair(len(pairs)))
    link_audits._serving.put(ORG, link_audits.ServingIndex((), frozenset(pairs), time.monotonic()))

    down = await link_audits.downgrade_for(ORG, ["platform-eng"])

    assert isinstance(down, StrongOnly) and len(down.pairs) == len(pairs)
    terms = item_links_read.authority_terms(SimpleNamespace(downgraded=down), "strong")  # type: ignore[arg-type]
    bound = terms.params["strong"]
    assert ch_params.fits(bound)
    assert not ch_params.fits([*bound, _mirrored_pair(len(pairs))])
    assert degradations.current() == []
    # Strong pairs of a namespace the reader does not read are not bound.
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset())

    link_audits._serving.put(
        ORG,
        link_audits.ServingIndex(
            (), frozenset([*pairs, _mirrored_pair(len(pairs))]), time.monotonic()
        ),
    )
    assert await link_audits.downgrade_for(ORG, ["platform-eng"]) is EVERY_EXTRACTOR
    assert degradations.current() == ["knowledge: extractor_links_lead (serving_over_bound)"]


async def test_a_below_floor_default_is_due_and_counted(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    IndexReads(monkeypatch, [_counts("ops", "board", "closing_references", 1, 51, 9)])
    due = {d.audited.ref: (d.state, d.label) for d in await link_audits.due_versions(ORG, "ops")}
    assert due == {
        "board/closing_references@1": (
            "below_floor",
            "board: closing_references v1: 120 more correct labels to promote",
        )
    }
    [fresh_inline] = await link_audits.due_versions(ORG, NS)
    assert (fresh_inline.state, fresh_inline.label) == (
        "too_few_labels",
        "tickets: ticket_refs v2: 73 more correct labels to promote",
    )

    async def labelled_orgs() -> list[str]:
        return [ORG]

    monkeypatch.setattr(store, "labelled_orgs", labelled_orgs)
    # A count that reached no labelled org yet, as after a restart, answers none, not 0.
    assert await link_audits.below_floor_count(stop_at=time.monotonic()) is None
    assert await link_audits.below_floor_count(stop_at=time.monotonic() + 60) == 1
    # A count the deadline cuts short counts the org as the last count that read it.
    assert await link_audits.below_floor_count(stop_at=time.monotonic()) == 1


async def test_a_floor_count_cut_short_goes_on_at_the_next(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """Each count's deadline lets it read one org: the counts read the orgs in turn, each
    counting the orgs it did not reach as the last count that read them did, so every
    org is counted; none is answered until every org was read once, since a sum without
    an unread org could read 0 where versions are below the floor. An org with no label
    left drops out."""
    below = {"acme": 1, "beta": 2, "gamma": 0}
    orgs = sorted(below)
    read: list[str] = []
    clock = ManualClock()  # the module's clock alone: the event loop's keeps running

    async def labelled_orgs() -> list[str]:
        return list(orgs)

    async def read_index(org: str) -> Any:
        read.append(org)
        clock.advance(1)
        version = SimpleNamespace(serving=SimpleNamespace(verdict=Verdict.BELOW_FLOOR))
        return SimpleNamespace(versions=[version] * below[org])

    monkeypatch.setattr(store, "labelled_orgs", labelled_orgs)
    monkeypatch.setattr(link_audits, "read_index", read_index)
    monkeypatch.setattr(link_audits, "time", clock)

    counts = [await link_audits.below_floor_count(stop_at=clock.t + 1) for _ in range(4)]

    assert read == ["acme", "beta", "gamma", "acme"] and counts == [None, None, 3, 3]
    orgs.remove("beta")
    assert await link_audits.below_floor_count(stop_at=clock.t + 1) == 1
    assert read[-1] == "gamma"


async def test_a_due_entry_waits_since_its_profile_was_applied(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A lead-serving version's worklist entry waits since its source's profile was last
    applied, the profile row's version the index read with the profile: no further read.
    A source with no profile row waits since it was added."""
    applied = datetime(2026, 12, 1, 9, 30)
    stamped = dataclasses.replace(
        PROFILE, row_version=int(applied.replace(tzinfo=UTC).timestamp()) * 10**9
    )
    monkeypatch.setitem(PROFILES, SRC.source_id, stamped)
    reads = IndexReads(monkeypatch, [])

    _, _, [entry] = await knowledge_worklist.extractors_due(ORG, NS, 10, None)  # type: ignore[arg-type]

    assert (entry.ref, entry.waiting_since) == ("tickets/ticket_refs@2", applied)
    assert reads.calls == ["sources", "profiles", "labels"]


async def test_a_version_no_label_can_promote_says_so(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """At a floor of 1.0 no number of correct labels passes a version: one with too few
    labels is named so, not as below the floor."""
    IndexReads(monkeypatch, [])
    monkeypatch.setattr(settings, "knowledge_extractor_precision_floor", 1.0)
    [due] = await link_audits.due_versions(ORG, NS)
    assert (due.state, due.label) == (
        "too_few_labels",
        "tickets: ticket_refs v2: no number of correct labels promotes it at this floor",
    )


async def test_source_list_fills_each_extractor_audit(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    IndexReads(monkeypatch, [_counts(NS, "tickets", "ticket_refs", 2, 50, 0)])
    entry = KnowledgeSourceEntry.model_construct(
        name="tickets",
        extractors=[
            SourceExtractor(id="ticket_refs", version=2, origin="deployment", matched=3, linked=3),
            SourceExtractor(id="ticket_refs", version=1, origin="deployment", matched=0, linked=0),
        ],
    )
    monkeypatch.setattr(settings, "knowledge_extractor_precision_floor", 0.95)

    await link_audits.fill_serving(ORG, NS, [entry])

    current, earlier = entry.extractors
    assert (current.serving, current.labels, current.labels_to_promote) == ("lead", 50, 23)
    assert current.lower_bound == pytest.approx(0.92865, abs=1e-5)
    assert (earlier.serving, earlier.labels) == (None, None)
