"""A speaker erasure's world in memory, for the unit tests of its saga and its release
runner: live and deleted discussion documents, legal holds, the decisions that quote the
person, the write-ahead items and preview records, the copies earlier erasures left
outside their reach, and every write a step makes.
`World.install` puts it in place of the stores `speaker_saga` reads and writes; a rewrite
stores the renderer's output as the next head, so a later read sees what the saga left.
"""

from __future__ import annotations

import dataclasses
import json
import time
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import aliases, machines
from server.code.app import person_rows
from server.core import keyed_hash
from server.core.datetimes import naive_utc_now
from server.core.naming import is_reserved_name
from server.erasure.app import hold_waits, saga_steps, speaker_entries, speaker_saga
from server.erasure.domain import scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import (
    outside_rows,
    speaker_code_rows,
    speaker_items,
    speaker_suppressions,
    steps_ledgers,
    steps_memory,
)
from server.erasure.store.outside_rows import Left, OutsideRow
from server.erasure.store.speaker_items import After, Item
from server.insights.domain.audit_chain import RECEIPT_TABLES
from server.knowledge.app import (
    discussion_reads,
    document_removals,
    legal_holds,
    mirrors,
    source_rules,
    speaker_documents,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.speaker_documents import LoadedDoc, Rewritten
from server.knowledge.domain.discussion import Participant, Turn, TurnMap, normalize_name
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.speaker_text import remove_turns
from server.knowledge.store.document_purge import PurgeResult
from server.knowledge.store.documents import DocumentRow
from server.memory.app import entity_key, speaker_decisions
from server.memory.app.speaker_decisions import FoundDecision
from server.memory.domain.decision_people import People
from server.memory.domain.decision_verdicts import Judged, Kept, judged_versions, version_texts
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, MemoryKey, Quote
from server.memory.store import decision_sources

ORG = "o"
NS = "eng"
ERASURE_ID = "3f1c2b7e-0d4e-4c55-9a7b-2f1e8c0d9a11"
PREVIEW_ID = "0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e20"
EMAIL = "ana@acme.com"
WHEN = datetime(2026, 10, 2, 15, 0)
ANA = Participant("Ana Ruiz", EMAIL, "")
BEN = Participant("Ben Ode", "ben@acme.com", "")
SHIP = "We ship the export on Friday after the review is done"
DEMO = "Then the demo moves to Monday morning for everyone"


def meeting(
    uri: str,
    turns: Sequence[tuple[str, str]],
    participants: Sequence[Participant] = (ANA, BEN),
    *,
    title: str = "Weekly planning",
    revision: int = 2,
    ns: str = NS,
    source: str = "zoom",
) -> LoadedDoc:
    """A Zoom meeting's head: one `<speaker>: <words>` paragraph per turn."""
    text, spans = "", []
    for speaker, words in turns:
        if text:
            text += "\n\n"
        start = len(text)
        text += f"{speaker}: {words}"
        spans.append((start, len(text)))
    names = [normalize_name(p.name) for p in participants]
    turn_map = TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=WHEN,
        time_precision="turn",
        recording_start=WHEN,
        recording_link="",
        topic="",
        participants=tuple(participants),
        turns=tuple(
            Turn(
                i + 1,
                speaker,
                names.index(normalize_name(speaker)) if normalize_name(speaker) in names else -1,
                None,
                None,
                None,
                start,
                end,
                "",
                None,
            )
            for i, ((speaker, _w), (start, end)) in enumerate(zip(turns, spans, strict=True))
        ),
        low_confidence=(),
        confidence_available=False,
    )
    tags = [f"source:{source}"]
    row = DocumentRow(
        org=ORG,
        namespace=ns,
        source_uri=uri,
        doc_id=f"d-{revision}-{uri}",
        title=title,
        content=text,
        tags=tags,
        metadata=json.dumps({"ingested_format": "transcript"}),
        version=revision * 10,
        ingested_at=WHEN,
        revision=revision,
    )
    return LoadedDoc(
        source_uri=uri,
        row=row,
        text=text,
        turn_map=turn_map,
        tags=tuple(tags),
        source_names=frozenset({source}),
        source_name=source,
        item_type="meeting_transcript",
        item_time=WHEN,
    )


def timed(
    uri: str,
    turns: Sequence[tuple[str, str, int]],
    participants: Sequence[Participant] = (ANA, BEN),
    **kw: Any,
) -> LoadedDoc:
    """A meeting whose turns keep their recording offsets, (speaker, words, offset ms)
    each: every passage has an identity a later revision names it by."""
    d = meeting(uri, [(who, words) for who, words, _ in turns], participants, **kw)
    at = tuple(
        dataclasses.replace(t, offset_start_ms=ms, recording_file=1)
        for t, (_who, _words, ms) in zip(d.turn_map.turns, turns, strict=True)
    )
    return dataclasses.replace(d, turn_map=dataclasses.replace(d.turn_map, turns=at))


def request(
    *,
    emails: Sequence[str] = (EMAIL,),
    names: Sequence[str] = (),
    slack_ids: Sequence[str] = (),
    namespaces: Sequence[str] = (NS,),
    selection: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
    titles: Mapping[str, Mapping[str, str]] | None = None,
    retitle_later: bool = False,
    include_naming: bool = False,
    preview_id: str = "",
    upstream_ids: Sequence[str] = (),
    mirrors: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """A speaker scope's request form; with no `preview_id`, an earlier release's, whose
    selection names every document the erasure changes."""
    return {
        **({"preview_id": preview_id} if preview_id else {}),
        "namespaces": list(namespaces),
        "identifiers": {
            "emails": list(emails),
            "speaker_names": list(names),
            **({"slack_user_ids": list(slack_ids)} if slack_ids else {}),
            **({"upstream_ids": list(upstream_ids)} if upstream_ids else {}),
        },
        "selection": {
            ns: {u: list(v) for u, v in d.items()} for ns, d in (selection or {}).items()
        },
        "titles": {ns: dict(d) for ns, d in (titles or {}).items()},
        **({"mirrors": dict(mirrors)} if mirrors else {}),
        "retitle_later": retitle_later,
        "include_naming_decisions": include_naming,
    }


def stored(
    req: Mapping[str, Any],
    *,
    narrowed: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
    reach: scopes.DecisionReach = "scope",
    org: str = ORG,
    person_keys: Sequence[str] | None = (),
) -> str:
    """The stored form of a request, as `prepare` writes it; `narrowed` names labels, and
    `person_keys` None stores none, as a build before them did."""
    return scopes.hash_speaker_scope(
        org,
        scopes.parse_speaker_scope(json.dumps(req)),
        preview_sha256="",
        narrowed={
            ns: {u: [sm.label_hash(org, x) for x in labels] for u, labels in docs.items()}
            for ns, docs in (narrowed or {}).items()
        },
        decisions_reach=reach,
        person_keys=person_keys,
    )


def run_of(
    scope_value: str,
    *,
    detail: dict[str, Any] | None = None,
    replay: bool = False,
    restored: bool = False,
) -> speaker_saga.SpeakerRun:
    scope = scopes.parse_speaker_scope(scope_value)
    return speaker_saga.SpeakerRun(
        org=ORG,
        erasure_id=ERASURE_ID,
        scope=scope,
        person=sm.HashedPerson.of_scope(ORG, scope),
        detail=detail if detail is not None else speaker_saga._fresh_detail(),
        requested_at=WHEN,
        actor="human:ada",
        reference="T-1",
        replay=replay,
        restored=restored,
        namespaces=(*scope.namespaces, *scope.included_mirrors),
    )


def entry_of(
    scope_value: str,
    ns: str = NS,
    *,
    selected: Mapping[str, frozenset[str]] | None = None,
    org: str = ORG,
) -> sm.SuppressionEntry:
    """The suppression entry `speaker.suppress` writes in `ns` for a scope stored in `org`."""
    scope = scopes.parse_speaker_scope(scope_value)
    titles = scope.titles.get(ns, {})
    return sm.SuppressionEntry(
        entry_id=speaker_entries.entry_id_of(ERASURE_ID, ns),
        erasure_id=ERASURE_ID,
        reference="T-1",
        person=sm.HashedPerson.of_scope(org, scope),
        retitle_later=scope.retitle_later,
        retitled=frozenset(address_sha256(u) for u, c in titles.items() if c == "retitle"),
        selected=dict(selected or {}),
        kept_titles=frozenset(address_sha256(u) for u, c in titles.items() if c == "keep"),
        decision_reach=(
            ("*",)
            if scope.decisions_reach == "org"
            else (*scope.namespaces, *scope.included_mirrors)
        ),
        include_naming_decisions=scope.include_naming_decisions,
        state="active",
    )


def version(
    version_id: str,
    outcome: str,
    *,
    current: bool = False,
    memory_versions: tuple[int, ...] = (),
) -> VersionRead:
    """One record version of a decision, as the version reader answers it."""
    return VersionRead(
        version_id=version_id,
        said_at=WHEN,
        ingested_at=WHEN,
        status="active" if current else "superseded",
        current=current,
        texts={"outcome": outcome},
        people=People(),
        edges=(),
        memory_versions=memory_versions,
    )


def decision(key: str, uri: str, *, ns: str = NS, naming: bool = False) -> FoundDecision:
    return FoundDecision(
        key=(ns, EXTRACTOR_AGENT, "-", "-", key),
        memory_id=f"m-{key}",
        outcome="ship on Friday",
        source_uri=uri,
        frozen_by="",
        quoting=not naming,
        naming=naming,
    )


def mined_edge(
    f: FoundDecision, doc_ns: str, uri: str, revision: int, turn: int, text: str = SHIP
) -> LineageEdge:
    """The served edge of a decision mined from revision `revision` of `uri`, its one
    quote, `text`, located in turn `turn` there."""
    return LineageEdge(
        org=ORG,
        key=f.key,
        doc_namespace=doc_ns,
        source_uri=uri,
        memory_id=f.memory_id,
        section="",
        doc_revision=revision,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=WHEN,
        quotes=(Quote(text, turn, "", None, None, None, ""),),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
    )


@dataclass
class World:
    live: dict[tuple[str, str], LoadedDoc] = field(default_factory=dict)
    gone: dict[tuple[str, str], LoadedDoc] = field(default_factory=dict)
    holds: dict[tuple[str, str], tuple[int, ...]] = field(default_factory=dict)
    # address -> what find_decisions answers for that document
    quoting: dict[str, list[FoundDecision]] = field(default_factory=dict)
    # (namespace, address) -> the decisions mined from a revision of it, each with that
    # revision and the turn its quote was said in there: find_decisions answers one when
    # the person's turns it is given at that revision hold the turn.
    mined: dict[tuple[str, str], list[tuple[FoundDecision, int, int]]] = field(default_factory=dict)
    # namespace -> the edges mined late there: (decision key, source_uri, doc_revision)
    late: dict[str, list[tuple[MemoryKey, str, int]]] = field(default_factory=dict)
    # the store's clock, which stamps an edge's changed_at, and the cut late_edges read
    edge_now: datetime = WHEN
    late_since: list[datetime] = field(default_factory=list)
    stored_keys: set[MemoryKey] = field(default_factory=set)
    unconfirmed: set[MemoryKey] = field(default_factory=set)
    conflicts: dict[str, int] = field(default_factory=dict)
    leaky: set[str] = field(default_factory=set)
    deferred: set[str] = field(default_factory=set)  # deleted documents a removal defers
    notes: dict[tuple[str, str], str] = field(default_factory=dict)
    entries: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    active_counts: dict[str, int] = field(default_factory=dict)
    below: dict[tuple[str, str], int] = field(default_factory=dict)  # rows under each head
    # The erasure's removal record of each address (one per erasure and address, as
    # `removal_id_for` keys it): the doc_id of the head it removed, a later removal there
    # writing over it.
    privacy: dict[tuple[str, str], str] = field(default_factory=dict)
    items: list[tuple[str, str, str, str]] = field(default_factory=list)  # each insert's rows
    # loom.speaker_erasure_items, both stores as one: (erasure or preview id, kind,
    # namespace, key) -> value, a later write of an item replacing the earlier
    item_store: dict[tuple[str, str, str, str], str] = field(default_factory=dict)
    item_reads: list[tuple[str, str | None, int]] = field(default_factory=list)
    waits: list[dict[str, Any]] = field(default_factory=list)
    # address -> its wait row, as the release leg reads it and `note_decision_keys` writes it
    wait_rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    wait_writes: list[dict[str, Any]] = field(default_factory=list)
    purged_keys: list[list[MemoryKey]] = field(default_factory=list)
    rewritten: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    # Each document load: (`current` or `deleted`, an address asked for).
    loads: list[tuple[str, str]] = field(default_factory=list)
    # The receipts and ledger rows: the values they name people by, each namespace's
    # mirrors, the addresses of Loom principals, and the rows naming the person per table.
    receipt_values: list[str] = field(default_factory=list)
    mirrors: dict[str, str] = field(default_factory=dict)
    principals: set[str] = field(default_factory=set)
    receipt_rows: dict[str, int] = field(default_factory=dict)
    receipt_scopes: list[tuple[list[str], list[str]]] = field(default_factory=list)
    # The text each address still holds below its head (or with no head at all), which a
    # rewrite adds the replaced head's to and a purge clears.
    copies: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    # The versions each address stores below its head (or with no head at all), maps
    # included, which S6a reads with the heads: a rewrite adds the replaced head and a
    # purge clears them (`below_head` sets one with its copy).
    versions: dict[tuple[str, str], list[LoadedDoc]] = field(default_factory=dict)
    # Each namespace's live mirror, as the preview's mirror lines name them.
    live_mirrors: dict[str, str] = field(default_factory=dict)
    # The person's code-host logins the code rows name, the namespaces whose history names
    # its authors by login, each strip's (ns, logins) and each census count's namespaces.
    logins: tuple[str, ...] = ()
    code_hosted: tuple[str, ...] = (NS, "sales")
    stripped: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    code_counted: list[tuple[str, ...]] = field(default_factory=list)
    # The highest migration every live replica runs (`machines.fleet_at`).
    fleet_runs: int = 10**6
    # The person's entity rows per table, and the (person keys, reach) each entity erase
    # and count ran with.
    entity_rows: dict[str, int] = field(default_factory=dict)
    entity_scopes: list[tuple[list[str], list[str] | None]] = field(default_factory=list)
    # loom.speaker_outside_rows: (namespace, row key, erasure that left it) -> the row
    outside: dict[tuple[str, str, str], OutsideRow] = field(default_factory=dict)
    # the version each of those rows was last written at
    outside_versions: dict[tuple[str, str, str], int] = field(default_factory=dict)
    # key -> the texts of a served decision, as `texts_of` answers them
    decision_texts: dict[MemoryKey, list[str]] = field(default_factory=dict)
    # key -> its judgement over its versions; otherwise judged over `decision_versions`,
    # else as its pages found it, else as a decision with no record version
    judged: dict[MemoryKey, Judged] = field(default_factory=dict)
    # key -> its record versions, as the version reader answers them
    decision_versions: dict[MemoryKey, list[VersionRead]] = field(default_factory=dict)
    # namespace -> the decision keys a stored record of which holds the person's keys
    holding: dict[str, list[MemoryKey]] = field(default_factory=dict)
    # the decision keys whose row no read serves (deleted, or in a status none serves)
    unserved: set[MemoryKey] = field(default_factory=set)
    # each change to a kept decision: (what, key, its argument); the records a rewrite
    # leaves and the edges a version stamp leaves; key -> what a kept decision still holds
    # by census key, and each page of kept decisions the census read
    kept_changes: list[tuple[str, MemoryKey, Any]] = field(default_factory=list)
    restamp_left: int = 0
    stamp_left: int = 0
    kept_left: dict[MemoryKey, dict[str, int]] = field(default_factory=dict)
    kept_pages: list[tuple[str, list[MemoryKey]]] = field(default_factory=list)
    # a writer's decision key -> its rows holding the person's keys, by table: the purge
    # takes the extractor's, a record rewrite every writer's records and field rows at the
    # memory key, and a tag clear their live rows (`loom.memory`)
    people_rows: dict[MemoryKey, dict[str, int]] = field(default_factory=dict)

    def add(self, *docs: LoadedDoc, deleted: bool = False) -> None:
        for d in docs:
            (self.gone if deleted else self.live)[(d.row.namespace, d.source_uri)] = d

    def head(self, uri: str, ns: str = NS) -> LoadedDoc:
        return self.live[(ns, uri)]

    def below_head(self, *docs: LoadedDoc) -> None:
        """`docs` stored below their address's head: each a version S6a reads by its map,
        its text a copy, and a row `version_residue` counts."""
        for d in docs:
            at = (d.row.namespace, d.source_uri)
            self.versions.setdefault(at, []).append(d)
            self.copies.setdefault(at, []).append(d.text)
            self.below[at] = self.below.get(at, 0) + 1

    def forget_below(self, ns: str, uri: str) -> None:
        """A purge of every row below the address's head."""
        self.below[(ns, uri)] = 0
        self.copies.pop((ns, uri), None)
        self.versions.pop((ns, uri), None)

    def copied_preview(self, *docs: LoadedDoc) -> None:
        """The preview record of `docs` under the erasure's id, as `speaker.suppress`
        copies it: each document's listed turns and the runs of the person's words there."""
        self.preview(*docs)
        for (the_id, kind, ns, key), value in list(self.item_store.items()):
            if the_id == PREVIEW_ID and kind in (
                speaker_items.PREVIEW_DOC,
                speaker_items.PREVIEW_RUNS,
            ):
                self.item_store[(ERASURE_ID, kind, ns, key)] = value

    def recorded(self, kind: str, ns: str | None = None) -> dict[str, dict[str, Any]]:
        """key -> value of the items of `kind` the saga recorded (in `ns`)."""
        return {
            k: json.loads(v or "{}")
            for (e, kd, n, k), v in sorted(self.item_store.items())
            if e == ERASURE_ID and kd == kind and (ns is None or n == ns)
        }

    def decisions(self) -> set[MemoryKey]:
        """The decision keys the saga recorded."""
        return {speaker_items.key_of(k) for k in self.recorded("decision")}

    def preview(
        self,
        *docs: LoadedDoc,
        ns: str = NS,
        names: Sequence[str] = (),
        selected: Mapping[str, Sequence[str]] | None = None,
        age: timedelta = timedelta(),
        identified: Sequence[str] = (),
        identified_uids: Sequence[str] = (),
        person_keys: Sequence[str] | None = (),
    ) -> None:
        """The record a preview of `ns` by EMAIL and `names` wrote under PREVIEW_ID `age`
        ago: each of `docs` with every name matched selected, or the labels `selected`
        names for it (a preview again with the admin's choices), the hash of each chat
        member id `identified` and each other upstream id `identified_uids` (`<kind>:<id>`)
        found by the person's stored identity, which keyed it, and the person keys of the
        upstream ids' records (None: no such row, as a build before it wrote)."""
        marker = speaker_items.dumps({"at": (naive_utc_now() - age).isoformat()})
        rows: list[Item] = [(speaker_items.PREVIEW_NAMESPACE, ns, "", marker)]
        if person_keys is not None:
            value = speaker_items.dumps({"keys": sorted(person_keys)})
            rows.append((speaker_items.PREVIEW_PERSON_KEYS, "", "", value))
        rows += [
            speaker_items.identified_item(ns, "slack_id", person_hash(ORG, "slack_id", m))
            for m in identified
        ]
        rows += [
            speaker_items.identified_item(ns, "uid", person_hash(ORG, "uid", u))
            for u in identified_uids
        ]
        person = sm.ClearPerson.of([EMAIL], identified, names).with_uids(identified_uids)
        for d in docs:
            m_all = sm.match_turn_map(person, d.turn_map, d.text, selected=None)
            m = m_all
            if selected is not None and d.source_uri in selected:
                keys = frozenset(person.selection_key(x) for x in selected[d.source_uri])
                m = sm.match_turn_map(person, d.turn_map, d.text, selected=keys)
            said = [t for t in d.turn_map.turns if t.turn_id in set(m.turn_ids)]
            bodies = {sm.turn_sha256(t.speaker, sm.turn_body(d.text, t)): t for t in said}
            value = {
                "rev": d.row.revision,
                "deleted": False,
                "held": False,
                "matched": sorted(sm.label_hash(ORG, x) for x in m_all.labels),
                "turns": [
                    {
                        "hash": h,
                        "id": sm.passage_identity(d.turn_map, t),
                        "label": sm.selection_hash(ORG, t.speaker),
                    }
                    for h, t in bodies.items()
                ],
            }
            rows.append((speaker_items.PREVIEW_DOC, ns, d.source_uri, speaker_items.dumps(value)))
            runs = sm.runs_record(ORG, {h: sm.turn_body(d.text, t) for h, t in bodies.items()})
            if runs["runs"]:
                rows.append(
                    (speaker_items.PREVIEW_RUNS, ns, d.source_uri, speaker_items.dumps(runs))
                )
        for kind, n, key, value in rows:
            self.item_store[(PREVIEW_ID, kind, n, key)] = value

    def rows(self, uris: Sequence[str], entry_id: str) -> list[dict[str, Any]]:
        """The waiting rows of `uris` the release leg hands the runner: the same row each
        pass, so a key one pass writes on it is read by the next."""
        for uri in uris:
            self.wait_rows.setdefault(
                uri,
                {
                    "erasure_id": ERASURE_ID,
                    "source_uri": uri,
                    "suppression_entry": entry_id,
                    "decision_keys": [],
                    "state": hold_waits.WAITING,
                    "version": 1,
                },
            )
        return [self.wait_rows[u] for u in uris]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> World:
        w = self

        async def insert_items(org: str, erasure_id: str, at: Any, rows: Any, **kw: Any) -> None:
            w.calls.append("record")
            w.items.extend(rows)
            for kind, ns, key, value in rows:
                w.item_store[(erasure_id, kind, ns, key)] = value

        def stored_page(
            the_id: str, kind: str, namespace: str | None, after: After, limit: int
        ) -> list[Item]:
            w.item_reads.append((kind, namespace, limit))
            found = sorted(
                (n, k, v)
                for (e, kd, n, k), v in w.item_store.items()
                if e == the_id
                and kd == kind
                and (namespace is None or n == namespace)
                and (after is None or (n, k) > after)
            )
            return [(kind, n, k, v) for n, k, v in found[:limit]]

        async def page(
            org: str,
            erasure_id: str,
            kind: str,
            namespace: str | None,
            after: After,
            limit: int,
            **kw: Any,
        ) -> list[Item]:
            return stored_page(erasure_id, kind, namespace, after, limit)

        async def values(
            org: str, erasure_id: str, kind: str, namespace: str, keys: Sequence[str], **kw: Any
        ) -> dict[str, str]:
            return {
                k: w.item_store[(erasure_id, kind, namespace, k)]
                for k in keys
                if (erasure_id, kind, namespace, k) in w.item_store
            }

        async def preview_page(
            org: str,
            preview_id: str,
            kind: str,
            namespace: str,
            after: str | None,
            limit: int,
            **kw: Any,
        ) -> list[Item]:
            at = None if after is None else (namespace, after)
            return stored_page(preview_id, kind, namespace, at, limit)

        async def preview_values(
            org: str, preview_id: str, kind: str, namespace: str, keys: Sequence[str], **kw: Any
        ) -> dict[str, str]:
            return await values(org, preview_id, kind, namespace, keys)

        async def read_identified(
            org: str, preview_id: str, namespaces: Sequence[str], *, limit: int, **kw: Any
        ) -> scopes.IdentifiedHashes:
            # Every row of a record carries its markers' stamp: one too old to confirm
            # holds none.
            age = speaker_items.PREVIEW_CONFIRMABLE
            confirmable = {
                n
                for n in namespaces
                if await speaker_items.preview_marker(org, preview_id, n, younger_than=age)
            }
            by_kind: dict[str, set[str]] = {"slack_id": set(), "uid": set()}
            for (e, kd, n, k), kind in w.item_store.items():
                if e == preview_id and kd == speaker_items.PREVIEW_IDENTIFIED and n in confirmable:
                    by_kind[kind].add(k)
            slack_ids, uids = (frozenset(sorted(by_kind[k])[:limit]) for k in ("slack_id", "uid"))
            return scopes.IdentifiedHashes(slack_ids, uids)

        async def items_page(
            org: str, erasure_id: str, kind: str, after: After, limit: int, **kw: Any
        ) -> list[Item]:
            return stored_page(erasure_id, kind, None, after, limit)

        async def preview_keys(
            org: str,
            preview_id: str,
            kind: str,
            keys: Sequence[str],
            *,
            except_states: Collection[str] = (),
            except_flag: str = "",
            **kw: Any,
        ) -> set[str]:
            def wanted(v: dict[str, Any]) -> bool:
                return v.get("state") not in except_states and not v.get(except_flag)

            return {
                k
                for (e, kd, _n, k), v in w.item_store.items()
                if (e, kd) == (preview_id, kind) and k in keys and wanted(json.loads(v or "{}"))
            }

        async def count(org: str, erasure_id: str, kind: str, **kw: Any) -> int:
            return sum((e, kd) == (erasure_id, kind) for (e, kd, _n, _k) in w.item_store)

        async def entry(org: str, ns: str, entry_id: str) -> Any:
            return w.entries.get((ns, entry_id))

        async def active_count(org: str, ns: str) -> int:
            return w.active_counts.get(ns, 0)

        async def insert_entry(org: str, ns: str, **kw: Any) -> None:
            w.calls.append(f"entry:{ns}")
            w.entries[(ns, kw["entry_id"])] = kw

        async def nothing(*a: Any, **kw: Any) -> Any:
            return {}

        async def wait_turns_end(*a: Any, **kw: Any) -> None:
            w.calls.append("wait_turns")

        def matched(ns: str, person: sm.HashedPerson, deleted: bool) -> dict[str, str]:
            docs = w.gone if deleted else w.live
            return {
                u: sm.match_turn_map(person, d.turn_map, d.text, selected=None).basis
                for (n, u), d in docs.items()
                if n == ns
            }

        async def matching_by_hash(
            org: str,
            ns: str,
            person: Any,
            *,
            name_only: bool,
            deleted: bool = False,
            limit: int,
            after: str = "",
        ) -> list[str]:
            wanted = ("name_only",) if name_only else ("email", "uid", "slack_id")
            found = matched(ns, person, deleted)
            return sorted(u for u, basis in found.items() if basis in wanted and u > after)[:limit]

        async def named_in_any_version(
            org: str, ns: str, person: sm.HashedPerson, *, limit: int, after: str = ""
        ) -> list[str]:
            w.calls.append(f"named_in_any_version:{ns}")
            stored = [*w.live.items(), *w.gone.items()]
            stored += [(at, d) for at, below in w.versions.items() for d in below]
            strong = ("email", "uid", "slack_id")
            found = {
                u
                for (n, u), d in stored
                if n == ns
                and u > after
                and sm.match_turn_map(person, d.turn_map, d.text, selected=None).basis in strong
            }
            return sorted(found)[:limit]

        async def no_list(*a: Any, **kw: Any) -> list[Any]:
            return []

        async def load_current(org: str, ns: str, uris: Sequence[str]) -> dict[str, LoadedDoc]:
            w.loads += [("current", u) for u in uris]
            return {u: w.live[(ns, u)] for u in uris if (ns, u) in w.live}

        async def load_deleted(org: str, ns: str, uris: Sequence[str]) -> dict[str, LoadedDoc]:
            w.loads += [("deleted", u) for u in uris]
            return {u: w.gone[(ns, u)] for u in uris if (ns, u) in w.gone}

        async def rewrite_document(
            org: str,
            ns: str,
            d: LoadedDoc,
            m: sm.DocMatch,
            retitle_at: datetime | None,
            *,
            erasure_id: str,
            actor: str,
        ) -> Rewritten:
            uri = d.source_uri
            w.calls.append(f"rewrite:{uri}")
            if w.conflicts.get(uri, 0) > 0:
                w.conflicts[uri] -= 1
                return Rewritten(False, True, d.row.revision, 0, 0, False)
            if uri in w.leaky:
                return Rewritten(False, False, d.row.revision, 0, 0, False, leaked=True)
            r = remove_turns(
                d.text,
                d.turn_map,
                d.row.title,
                turn_ids=m.turn_ids,
                participants=m.participants,
                retitle_at=retitle_at,
                unfurled=d.unfurled,
            )
            revision = d.row.revision + 1
            row = d.row.model_copy(
                update={
                    "title": r.title,
                    "content": r.text,
                    "revision": revision,
                    "version": d.row.version + 1,
                }
            )
            w.live[(ns, uri)] = dataclasses.replace(d, row=row, text=r.text, turn_map=r.turn_map)
            w.below_head(d)
            w.rewritten.append(uri)
            return Rewritten(
                True, False, revision, r.turns_removed, r.participants_removed, r.retitled
            )

        def head_of(ns: str, uri: str) -> LoadedDoc | None:
            """The address's head, a deleted one included, as `head_facts` reads it."""
            return w.live[(ns, uri)] if (ns, uri) in w.live else w.gone.get((ns, uri))

        async def version_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, int]:
            return {u: d.row.revision for u in uris if (d := head_of(ns, u)) is not None}

        async def version_head_ids(
            org: str, ns: str, uris: Sequence[str]
        ) -> dict[str, speaker_documents.VersionHead]:
            return {
                u: speaker_documents.VersionHead(d.row.revision, d.row.doc_id)
                for u in uris
                if (d := head_of(ns, u)) is not None
            }

        async def version_residue(org: str, ns: str, below: Mapping[str, int]) -> dict[str, int]:
            n = sum(w.below.get((ns, u), 0) for u in below)
            return {"loom.chunks": n} if n else {}

        async def purge_older_versions(
            org: str, ns: str, below: Mapping[str, int], **kw: Any
        ) -> PurgeResult:
            w.calls.append("purge_below:" + ",".join(sorted(below)))
            for u in below:
                w.forget_below(ns, u)
            return PurgeResult(done=sorted(below), left=[], statements=1)

        async def purge_headless(org: str, ns: str, uris: Sequence[str], **kw: Any) -> PurgeResult:
            w.calls.append("purge_headless:" + ",".join(sorted(uris)))
            for u in uris:
                w.forget_below(ns, u)
            return PurgeResult(done=sorted(uris), left=[], statements=1)

        async def retained_copies(
            org: str,
            ns: str,
            heads: Mapping[str, LoadedDoc | None],
            runs: Mapping[str, Collection[str]],
        ) -> dict[str, sm.Copies]:
            return {u: sm.Copies.of(org, w.copies.get((ns, u), ()), runs[u]) for u in heads}

        async def source_kinds(org: str, namespaces: Sequence[str]) -> list[str]:
            return ["recording"]

        async def live_mirrors(org: str, namespaces: Sequence[str]) -> dict[str, str]:
            return {ns: m for ns, m in w.live_mirrors.items() if ns in namespaces}

        async def home_of(org: str, namespace: str) -> str:
            return next((ns for ns, m in w.live_mirrors.items() if m == namespace), namespace)

        async def logins_of(
            org: str, namespaces: Sequence[str], uid_hashes: Any, **kw: Any
        ) -> list[str]:
            return sorted(w.logins) if uid_hashes else []

        async def strip_text_rows(org: str, ns: str, logins: Sequence[str], **kw: Any) -> int:
            w.calls.append(f"strip:{ns}")
            w.stripped.append((ns, tuple(logins)))
            return len(logins)

        async def count_code_rows(org: str, namespaces: Any, logins: Any, **kw: Any) -> Any:
            w.code_counted.append(tuple(namespaces))
            return {}

        async def fleet_at(ch: Any, migration: int) -> bool:
            return migration <= w.fleet_runs

        async def remove_deleted(
            org: str, ns: str, docs: Mapping[str, str], **kw: Any
        ) -> document_removals.RemoveResult:
            # As `privacy_remove` with `expected`: an address whose head is another
            # document than the one named is left in `moved`; else the record names the
            # head, and a live head (one restored) is tombstoned; an address with no row
            # gets no record.
            w.calls.append("remove_deleted:" + ",".join(sorted(docs)))
            out = document_removals.RemoveResult()
            for u, doc_id in sorted(docs.items()):
                d = head_of(ns, u)
                if d is not None and d.row.doc_id != doc_id:
                    out.moved.append(u)
                elif u in w.deferred:
                    out.deferred.append(u)
                elif d is not None:
                    w.privacy[(ns, u)] = d.row.doc_id
                    if (ns, u) in w.live:
                        w.gone[(ns, u)] = w.live.pop((ns, u))
                    out.removed.append(u)
            return out

        async def unrecorded_removals(org: str, ns: str, docs: Mapping[str, str]) -> set[str]:
            return {u for u, doc_id in docs.items() if w.privacy.get((ns, u)) != doc_id}

        async def purge_deleted(
            org: str, ns: str, docs: Mapping[str, str], **kw: Any
        ) -> PurgeResult:
            # A record of the doc_id asked for, as `privacy_removal` finds one: one naming
            # another document removed another, and the address is left.
            w.calls.append("purge_deleted:" + ",".join(sorted(docs)))
            done = sorted(u for u, doc_id in docs.items() if w.privacy.get((ns, u)) == doc_id)
            for u in done:
                if (ns, u) in w.gone and w.gone[(ns, u)].row.doc_id == docs[u]:
                    del w.gone[(ns, u)]
                w.forget_below(ns, u)
            return PurgeResult(done=done, left=sorted(set(docs) - set(done)), statements=1)

        async def deleted_residue(org: str, ns: str, docs: Mapping[str, str]) -> dict[str, int]:
            out: dict[str, int] = {}
            if missing := sum(1 for u, doc_id in docs.items() if w.privacy.get((ns, u)) != doc_id):
                out["loom.documents"] = missing
            # The removed document's rows only, by its doc_id: a document written at the
            # address since is a write after the removal.
            left = sum(
                1
                for u, doc_id in docs.items()
                if w.privacy.get((ns, u)) == doc_id
                and (ns, u) in w.gone
                and w.gone[(ns, u)].row.doc_id == doc_id
            )
            if left:
                out["versions:loom.documents"] = left
            return out

        async def head_titles(org: str, ns: str, uris: Sequence[str]) -> dict[str, str]:
            return {u: w.live[(ns, u)].row.title for u in uris if (ns, u) in w.live}

        async def held_set(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {u: ids for (n, u), ids in w.holds.items() if n == ns})

        async def held_documents(
            org: str, ns: str, uris: Sequence[str], *, held: HeldSet | None = None
        ) -> dict[str, tuple[int, ...]]:
            return {u: w.holds[(ns, u)] for u in uris if (ns, u) in w.holds}

        async def find_decisions(org: str, ns: str, runs: Mapping[str, Any], **kw: Any) -> Any:
            """As the real one judges a quote by the person's turn at the revision its edge
            cites, over the edges given, or read when none are."""
            w.calls.append("find_decisions")
            out = [f for u in sorted(runs) for f in w.quoting.get(u, [])]
            turns = kw["person_turn_ids"]
            edges = kw.get("edges")
            if edges is None:
                edges = await speaker_decisions.served_edges(org, ns, sorted(runs))
            by_key = {f.key: f for at, mined in w.mined.items() for f, _r, _t in mined}
            out += [
                by_key[e.key]
                for e in edges
                if e.source_uri in runs
                and any(
                    q.turn_id in turns.get((e.source_uri, e.doc_revision), ()) for q in e.quotes
                )
            ]
            return out

        async def judge_keys(
            org: str, keys: Any, quoted_of: Any, **kw: Any
        ) -> dict[MemoryKey, Judged]:
            w.calls.append("judge_keys")
            read = {k: w.decision_versions.get(k, []) for k in keys}
            quoted = set(await quoted_of(read))
            found = [f for fs in w.quoting.values() for f in fs]
            found += [f for mined in w.mined.values() for f, _r, _t in mined]
            out: dict[MemoryKey, Judged] = {}
            for k in keys:
                mine = [f for f in found if f.key == k]
                if k in w.judged:
                    out[k] = w.judged[k]
                elif read[k]:
                    out[k] = judged_versions(
                        read[k],
                        {i for kk, i in quoted if kk == k},
                        held=k in w.holding.get(k[0], []),
                        person_keys=kw["person_keys"],
                        needles=kw["needles"],
                    )
                else:
                    judged = (
                        "quoting"
                        if any(f.quoting for f in mine)
                        else "naming"
                        if any(f.naming for f in mine)
                        else ""
                    )
                    out[k] = Judged(judged, versioned=bool(mine))
            return out

        async def holding_pages(org: str, ns: str, person_keys: Any, *, limit: int) -> Any:
            keys = sorted(w.holding.get(ns, [])) if person_keys else []
            for i in range(0, len(keys), limit):
                yield keys[i : i + limit]

        async def served_keys(org: str, keys: Any) -> set[MemoryKey]:
            return set(keys) - w.unserved

        async def decision_namespaces(org: str) -> list[str]:
            # As the read leaves out the mirrors and code stores.
            return sorted(ns for ns in w.holding if not is_reserved_name(ns))

        def at_key(key: MemoryKey) -> list[MemoryKey]:
            """Every writer's decision key at `key`'s memory key."""
            return [k for k in w.people_rows if (k[0], k[4]) == (key[0], key[4])]

        async def restamp_kept(org: str, key: MemoryKey, scrub: Any, **kw: Any) -> int:
            w.kept_changes.append(("restamp", key, (sorted(scrub), sorted(kw["person_keys"]))))
            if kw["person_keys"] and not w.restamp_left:
                for k in at_key(key):
                    w.people_rows[k] = {
                        t: n for t, n in w.people_rows[k].items() if t == "loom.memory"
                    }
            return w.restamp_left

        async def scrub_versions(org: str, key: MemoryKey, scrub: Any, **kw: Any) -> int:
            if scrub:
                w.kept_changes.append(("scrub", key, {r: list(v) for r, v in scrub.items()}))
            return w.stamp_left

        async def delete_proposals(org: str, key: MemoryKey, ids: Sequence[str]) -> int:
            if ids:
                w.kept_changes.append(("proposals", key, list(ids)))
            return 0

        async def clear_people(org: str, key: MemoryKey, person_keys: Any) -> int:
            w.kept_changes.append(("clear", key, sorted(person_keys)))
            for k in at_key(key):
                w.people_rows[k].pop("loom.memory", None)
            return 1

        async def kept_residue(
            org: str, ns: str, page: Sequence[Kept], **kw: Any
        ) -> dict[str, int]:
            w.kept_pages.append((ns, [k.key for k in page]))
            out: dict[str, int] = defaultdict(int)
            for k in page:
                for table, n in w.kept_left.get(k.key, {}).items():
                    out[table] += n
                for held in at_key(k.key) if k.clear else ():
                    for table, n in w.people_rows[held].items():
                        out[f"decision_people:{table}"] += n
            return {t: n for t, n in out.items() if n}

        def said(ns: str, uri: str, revision: int, turn: int) -> str:
            """The words of turn `turn` in the stored revision `revision` of `uri`."""
            for d in (*w.versions.get((ns, uri), ()), head_of(ns, uri)):
                if d is not None and d.row.revision == revision:
                    for t in d.turn_map.turns:
                        if t.turn_id == turn:
                            return sm.turn_body(d.text, t)
            return SHIP

        async def edges_of_documents(
            org: str, doc_namespace: str, uris: Sequence[str], **kw: Any
        ) -> list[LineageEdge]:
            w.calls.append(f"edges:{doc_namespace}:{','.join(sorted(set(uris)))}")
            return [
                mined_edge(f, doc_namespace, u, rev, turn, said(doc_namespace, u, rev, turn))
                for u in sorted(set(uris))
                for f, rev, turn in w.mined.get((doc_namespace, u), [])
            ]

        async def turn_maps(
            org: str, ns: str, pairs: Sequence[tuple[str, int]]
        ) -> dict[tuple[str, int], TurnMap]:
            w.calls.append("turn_maps:" + ",".join(f"{u}@{r}" for u, r in pairs))
            out: dict[tuple[str, int], TurnMap] = {}
            for uri, rev in pairs:
                for d in (*w.versions.get((ns, uri), ()), head_of(ns, uri)):
                    if d is not None and d.row.revision == rev:
                        out[(uri, rev)] = d.turn_map
            return out

        async def purge(org: str, keys: Sequence[MemoryKey], *, erasure_id: str) -> list[MemoryKey]:
            w.calls.append("purge_decisions")
            w.purged_keys.append(list(keys))
            # Every head goes, confirmed or not, so no later find_decisions finds one.
            for uri, found in w.quoting.items():
                w.quoting[uri] = [f for f in found if f.key not in keys]
            for at, mined in w.mined.items():
                w.mined[at] = [m for m in mined if m[0].key not in keys]
            w.stored_keys -= set(keys) - w.unconfirmed
            for k in set(keys) - w.unconfirmed:
                w.people_rows.pop(k, None)
            return sorted(set(keys) & w.unconfirmed)

        async def texts_of(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, list[str]]:
            return {k: list(w.decision_texts[k]) for k in keys if k in w.decision_texts}

        async def every_text_of(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, list[str]]:
            # Over every record version, as `texts_of` answers one with none.
            whole = [k for k in keys if not w.decision_versions.get(k)]
            out = {
                k: [t for v in w.decision_versions[k] for t in version_texts(v)]
                for k in keys
                if k not in whole
            }
            return out | await texts_of(org, whole)

        async def record_outside(
            org: str, erasure_id: str, rows: Sequence[Left], person: Sequence[str], **kw: Any
        ) -> None:
            w.calls.append("record_outside")
            version = kw.get("version") or time.time_ns()
            for r in rows:
                k = (r.namespace, r.row_key, erasure_id)
                if (w.outside_versions.get(k) or 0) > version:
                    continue  # the table keeps a row's highest version
                w.outside_versions[k] = version
                w.outside[k] = OutsideRow(
                    r.namespace,
                    r.row_key,
                    erasure_id,
                    r.kind,
                    r.basis,
                    tuple(sorted(person)),
                    tuple(sorted(r.runs_sha256)),
                    r.label_set_id,
                    per_item=r.per_item,
                    mirror_line=r.mirror_line,
                )

        async def for_person(
            org: str, namespaces: Any, person: Any, *, kinds: Any, limit: int, **kw: Any
        ) -> list[OutsideRow]:
            after = kw.get("after")
            found = [
                r
                for r in w.outside.values()
                if not r.removed_by
                and r.kind in kinds
                and set(r.person_sha256) & set(person)
                and (namespaces is None or r.namespace in namespaces)
                and (after is None or r.key > after)
            ]
            return sorted(found, key=lambda r: r.key)[:limit]

        async def mark_removed(org: str, keys: Any, erasure_id: str, **kw: Any) -> int:
            marked = 0
            for k in set(keys):
                r = w.outside.get(k)
                if r is not None and not r.removed_by:
                    w.outside[k] = dataclasses.replace(
                        r, removed_by=erasure_id, person_sha256=(), runs_sha256=()
                    )
                    w.outside_versions[k] = time.time_ns()
                    marked += 1
            return marked

        async def late_edges(
            org: str, ns: str, revisions: Mapping[str, int], since: Any
        ) -> list[MemoryKey]:
            """As production reads them: an edge from a document of `revisions` at or below
            the revision recorded there."""
            w.late_since.append(since)
            return sorted(
                {
                    k
                    for k, uri, rev in w.late.get(ns, [])
                    if uri in revisions and rev <= revisions[uri]
                }
            )

        async def edge_clock() -> datetime:
            return w.edge_now

        async def residue(org: str, keys: Sequence[MemoryKey]) -> dict[str, int]:
            n = len(set(keys) & w.stored_keys)
            return {"decisions:loom.memory": n} if n else {}

        async def record_waits(*a: Any, **kw: Any) -> None:
            w.calls.append("waits")
            w.waits.append({"namespace": a[1], "scope_type": a[3], "docs": a[4], **kw})
            # A row for every address given, as the store keeps one.
            w.rows(list(a[4]), kw.get("suppression_entry", ""))
            for uri, keys in (kw.get("decision_keys") or {}).items():
                [row] = w.rows([uri], kw["suppression_entry"])
                row["decision_keys"] = sorted({*row["decision_keys"], *keys})

        async def stored_rows(
            org: str, ns: str, erasure_id: str, uris: Sequence[str]
        ) -> dict[str, dict[str, Any]]:
            return {u: w.wait_rows[u] for u in uris if u in w.wait_rows}

        async def write_waits(rows: Sequence[Mapping[str, Any]]) -> None:
            w.calls.append("wait_row")
            w.wait_writes.extend(dict(r) for r in rows)

        async def retitle_document_notes(org: str, ns: str, fn: Any) -> int:
            changed = 0
            for (n, address), note in sorted(w.notes.items()):
                if n != ns:
                    continue
                new = fn(address, note)
                if new is not None and new != note:
                    w.notes[(n, address)] = new
                    changed += 1
            return changed

        async def drop_caches(org: str, namespaces: Any) -> None:
            w.calls.append("drop_caches")

        async def save() -> None:
            return None

        async def mirrors_of(org: str, namespace: Any, **kw: Any) -> dict[str, str]:
            w.calls.append(f"mirrors:{','.join(namespace)}:{kw.get('live_only', False)}")
            return dict(w.mirrors)

        async def speaker_values(org: str, namespaces: Sequence[str], **kw: Any) -> list[str]:
            return list(w.receipt_values)

        async def held_by_loom_principal(org: str, email: str, **kw: Any) -> bool:
            w.calls.append(f"held:{email}")
            return email in w.principals

        async def delete_speaker_receipts(
            org: str, namespaces: Sequence[str], spellings: Sequence[str], **kw: Any
        ) -> int:
            w.calls.append("receipts")
            w.receipt_scopes.append((list(namespaces), list(spellings)))
            return sum(w.receipt_rows.pop(t, 0) for t in RECEIPT_TABLES)

        async def scrub_speaker_events(
            org: str, namespaces: Sequence[str], spellings: Sequence[str], **kw: Any
        ) -> int:
            w.calls.append("events")
            tables = (*steps_memory.EVENT_TABLES, "loom.agent_spend_hourly")
            return sum(w.receipt_rows.pop(t, 0) for t in tables)

        async def count_speaker_rows(
            org: str, namespaces: Sequence[str], spellings: Sequence[str], **kw: Any
        ) -> dict[str, int]:
            return {t: n for t, n in w.receipt_rows.items() if n and spellings}

        async def erase_entity_person(org: str, contact_keys: Sequence[str], **kw: Any) -> int:
            w.calls.append("entities")
            reach = kw["namespaces"]
            w.entity_scopes.append((list(contact_keys), None if reach is None else list(reach)))
            return sum(w.entity_rows.pop(t) for t in list(w.entity_rows))

        async def entity_person_residue(
            org: str, contact_keys: Sequence[str], reach: Sequence[str] | None
        ) -> dict[str, int]:
            w.entity_scopes.append((list(contact_keys), None if reach is None else list(reach)))
            return dict(w.entity_rows)

        async def entity_key_loaded() -> None:
            keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)

        monkeypatch.setattr(keyed_hash, "_label_keys", {})

        monkeypatch.setattr(saga_steps, "mirrors_of", mirrors_of)
        monkeypatch.setattr(saga_steps, "erase_entity_person", erase_entity_person)
        monkeypatch.setattr(saga_steps, "entity_person_residue", entity_person_residue)
        monkeypatch.setattr(entity_key, "ensure", entity_key_loaded)
        monkeypatch.setattr(steps_ledgers, "speaker_values", speaker_values)
        monkeypatch.setattr(steps_ledgers, "delete_speaker_receipts", delete_speaker_receipts)
        monkeypatch.setattr(steps_ledgers, "count_speaker_rows", count_speaker_rows)
        monkeypatch.setattr(steps_memory, "scrub_speaker_events", scrub_speaker_events)
        monkeypatch.setattr(aliases, "held_by_loom_principal", held_by_loom_principal)
        monkeypatch.setattr(speaker_items, "insert_items", insert_items)
        monkeypatch.setattr(speaker_items, "page", page)
        monkeypatch.setattr(speaker_items, "values", values)
        monkeypatch.setattr(speaker_items, "preview_page", preview_page)
        monkeypatch.setattr(speaker_items, "preview_values", preview_values)
        monkeypatch.setattr(speaker_items, "read_identified", read_identified)
        monkeypatch.setattr(speaker_documents, "purge_headless", purge_headless)
        monkeypatch.setattr(speaker_documents, "retained_copies", retained_copies)
        monkeypatch.setattr(speaker_documents, "source_kinds", source_kinds)
        monkeypatch.setattr(mirrors, "live_mirrors", live_mirrors)
        monkeypatch.setattr(mirrors, "home_of", home_of)
        monkeypatch.setattr(speaker_code_rows, "logins_of", logins_of)
        monkeypatch.setattr(speaker_code_rows, "strip_text_rows", strip_text_rows)
        monkeypatch.setattr(speaker_code_rows, "count_code_rows", count_code_rows)
        monkeypatch.setattr(person_rows, "citation_repositories", lambda org: {})
        monkeypatch.setattr(
            person_rows, "login_repositories", lambda org: dict.fromkeys(w.code_hosted, "acme/app")
        )
        monkeypatch.setattr(machines, "fleet_at", fleet_at)
        monkeypatch.setattr(speaker_saga, "get_client", lambda: None)
        monkeypatch.setattr(speaker_items, "items_page", items_page)
        monkeypatch.setattr(speaker_items, "preview_keys", preview_keys)
        monkeypatch.setattr(speaker_items, "count", count)
        monkeypatch.setattr(speaker_saga.pg, "enabled", lambda: False)
        monkeypatch.setattr(speaker_suppressions, "entry", entry)
        monkeypatch.setattr(speaker_suppressions, "active_count", active_count)
        monkeypatch.setattr(speaker_suppressions, "insert_entry", insert_entry)
        monkeypatch.setattr(speaker_documents, "running_turns", nothing)
        monkeypatch.setattr(speaker_documents, "wait_turns_end", wait_turns_end)
        monkeypatch.setattr(speaker_documents, "matching_by_hash", matching_by_hash)
        monkeypatch.setattr(speaker_documents, "named_in_any_version", named_in_any_version)
        monkeypatch.setattr(speaker_documents, "owed_heads", no_list)
        monkeypatch.setattr(speaker_documents, "pending_uris", no_list)
        monkeypatch.setattr(speaker_documents, "load_current", load_current)
        monkeypatch.setattr(speaker_documents, "load_deleted", load_deleted)
        monkeypatch.setattr(speaker_documents, "rewrite_document", rewrite_document)
        monkeypatch.setattr(speaker_documents, "version_heads", version_heads)
        monkeypatch.setattr(speaker_documents, "version_head_ids", version_head_ids)
        monkeypatch.setattr(speaker_documents, "version_residue", version_residue)
        monkeypatch.setattr(speaker_documents, "purge_older_versions", purge_older_versions)
        monkeypatch.setattr(speaker_documents, "remove_deleted", remove_deleted)
        monkeypatch.setattr(speaker_documents, "unrecorded_removals", unrecorded_removals)
        monkeypatch.setattr(speaker_documents, "purge_deleted", purge_deleted)
        monkeypatch.setattr(speaker_documents, "deleted_residue", deleted_residue)
        monkeypatch.setattr(speaker_documents, "head_titles", head_titles)
        monkeypatch.setattr(legal_holds, "held_set", held_set)
        monkeypatch.setattr(legal_holds, "held_documents", held_documents)
        monkeypatch.setattr(speaker_decisions, "find_decisions", find_decisions)
        monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
        monkeypatch.setattr(discussion_reads, "turn_maps", turn_maps)
        monkeypatch.setattr(speaker_decisions, "judge_keys", judge_keys)
        monkeypatch.setattr(speaker_decisions, "holding_pages", holding_pages)
        monkeypatch.setattr(speaker_decisions, "served_keys", served_keys)
        monkeypatch.setattr(speaker_decisions, "decision_namespaces", decision_namespaces)
        monkeypatch.setattr(speaker_decisions, "restamp_kept", restamp_kept)
        monkeypatch.setattr(speaker_decisions, "scrub_versions", scrub_versions)
        monkeypatch.setattr(speaker_decisions, "delete_proposals", delete_proposals)
        monkeypatch.setattr(speaker_decisions, "clear_people", clear_people)
        monkeypatch.setattr(speaker_decisions, "kept_residue", kept_residue)
        monkeypatch.setattr(speaker_decisions, "purge", purge)
        monkeypatch.setattr(speaker_decisions, "late_edges", late_edges)
        monkeypatch.setattr(speaker_decisions, "edge_clock", edge_clock)
        monkeypatch.setattr(speaker_decisions, "residue", residue)
        monkeypatch.setattr(speaker_decisions, "texts_of", texts_of)
        monkeypatch.setattr(speaker_decisions, "every_text_of", every_text_of)
        monkeypatch.setattr(outside_rows, "record", record_outside)
        monkeypatch.setattr(outside_rows, "for_person", for_person)
        monkeypatch.setattr(outside_rows, "mark_removed", mark_removed)
        monkeypatch.setattr(hold_waits, "record_waits", record_waits)
        monkeypatch.setattr(hold_waits.store, "write", write_waits)
        monkeypatch.setattr(hold_waits.store, "stored_rows", stored_rows)
        monkeypatch.setattr(source_rules, "retitle_document_notes", retitle_document_notes)
        monkeypatch.setattr(speaker_saga, "drop_answer_caches", drop_caches)
        return w


def written_at_removal(
    w: World, monkeypatch: pytest.MonkeyPatch, doc: LoadedDoc, *, deleted: bool = False
) -> None:
    """`doc` written at its address once, live or deleted, after a step read the head
    there and before its removal reads the head again (`remove_deleted`, whichever fake is
    installed): the deleted document there becomes a version below the new head."""
    removal = speaker_documents.remove_deleted
    pending = [doc]

    async def remove_deleted(org: str, ns: str, docs: Any, **kw: Any) -> Any:
        for d in pending:
            at = (d.row.namespace, d.source_uri)
            if at in w.gone:
                w.below_head(w.gone.pop(at))
            w.add(d, deleted=deleted)
        pending.clear()
        return await removal(org, ns, docs, **kw)

    monkeypatch.setattr(speaker_documents, "remove_deleted", remove_deleted)
