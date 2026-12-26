"""`knowledge_item_derive`: a profile apply, or a class this build applies anew, walks
the source's stored items and derives again only those whose record is behind, from
their stored rows; an item behind on its key outputs is written again only when its
chunks' keys differ. A settled source reads no text, a repair reads records, never
documents, and items no lap walks get their lookup alias once. A defect these fail on:
a text read or an anti-join on a settled source, an item re-derived or rewritten when
its record or chunk keys are current, a key read again in a lap where every item is
behind, a busy item passed by the cursor, a lap held open by items that stay behind or by
a write or derive that runs past its deadline at every pass, a failure of the store
counted against an item or dropping the waves queued behind it, one item's failed
rewrite stopping its page or logging its address, a failed derive wave counted against
its other items or not counted at all, a failed pass kept once the item is derived, a
write moved it or no derive of it waits, an item counted twice, at every repair of an
idle source included, an address tried twice in a pass, a deleted item's pending record
left unread after a lap, a repair that reads the same pending records at every check,
addresses to try again past one page left to later passes, a lap page reading the
source's other pending records, a lap ended over items a gate that read closed left
underived, a later build's lap walked or ended, an item derived from the stored text
after its source's lap left underived, a rewrite attributed to no org, a mirrored
failure's text or a mirrored source's counts shown, or the alias catch-up
reading a namespace again once done, writing in a deactivated one, one deactivated while
under way included, held in place by a wave that fails past its deadline at every pass,
running its repair, a failed one too, more than once an hour, starting a repair cut
short from the org's first record or its namespace's, filing an item's address in the
org's row, or running unattributed to its org; a page
that writes on past its time, a lap's end or repair read that may miss this pass's own
writes, or a meeting's rewrite on the plain sync path.

The stores, the link writer's catch-up and the write path are in-memory fakes."""

from __future__ import annotations

import contextlib
import json
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import leases, org_registry
from server.core.ch import current_query_tag, sequential_reads_active
from server.core.errors import (
    BackendTimeoutError,
    BackendUnavailableError,
    ChecksRequiredError,
    OverloadedError,
    ProviderUnavailableError,
    ValidationError,
)
from server.knowledge.app import (
    boilerplate,
    item_derive,
    item_links_write,
    key_outputs,
    mirrors,
    source_profile,
    writes,
)
from server.knowledge.app.item_derive import KEYS_PER_READ, WORKER, run_pass
from server.knowledge.domain import item_derive as domain
from server.knowledge.domain.document_gate import HeldDocument
from server.knowledge.domain.item_derive import REPAIR_EVERY_S, DeriveState, Phase
from server.knowledge.domain.item_links import AliasReason, ItemRef
from server.knowledge.domain.source_profile import (
    KEYS_CLASS,
    SERVED_TEXT,
    STRIP_PROFILE_KEY,
    STRIPPED_BY_KEY,
    TEXT_CLASS,
    SourceProfile,
    StoredProfile,
    boilerplate_digest,
    digest_parts,
    digest_text,
)
from server.knowledge.domain.sources import (
    DERIVE_ALIAS_REPAIR_KEY,
    DERIVE_ALIASES_KEY,
    MIRRORED_ACCESS,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    copy_tag,
    home,
    item_derive_keys,
)
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import discussion_turns
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import item_derive as derive_store
from server.knowledge.store import item_links as item_links_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.item_derive import KeyRow, NamespaceKey
from server.knowledge.store.item_links import DerivationRecord
from server.knowledge.store.pg_documents import HeadMoved
from server.knowledge.workers import item_derive as worker
from server.llm import customer
from server.settings import settings
from server.workers import pass_context
from tests.unit.clock_fake import ManualClock

ORG, NS, MIRROR = "acme", "docs-ns", "acl-" + "1" * 24
AT = datetime(2026, 12, 1, 9, 0)
NOW = 1_800_000_000.0  # where the pass's clock stands (`_World.clock`), epoch seconds
ERROR_KEYS: dict[str, Any] = {
    "id": "error_codes",
    "pattern": r"\berror (?P<code>[0-9]{1,4})\b",
    "address": {"template": "https://errors.example.com/{code}", "context": "none"},
    "output": [{"type": "key", "kind": "error_code", "capture": "code"}],
}
PLAIN = SourceProfile()
KEYED = SourceProfile.model_validate({"extractors": [ERROR_KEYS]})
FOOTER: dict[str, Any] = {"id": "footer", "pattern": r"\n-- footer"}
KEYED_STRIPPED = SourceProfile.model_validate({"extractors": [ERROR_KEYS], "boilerplate": [FOOTER]})


def _src(
    name: str = "docs", org: str = ORG, namespace: str = NS, **changed: Any
) -> KnowledgeSource:
    return KnowledgeSource(org, namespace, name, "web", f"id-{org}-{name}", **changed)


@dataclass
class _World:
    sources: list[KnowledgeSource] = field(default_factory=list)
    profiles: dict[str, StoredProfile] = field(default_factory=dict)  # by source id
    docs: dict[tuple[str, str, str], DocumentRow] = field(default_factory=dict)  # live rows
    records: dict[tuple[str, str, str], DerivationRecord] = field(default_factory=dict)
    chunk_keys: dict[tuple[str, str, str], frozenset[str]] = field(default_factory=dict)
    states: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    tops: dict[tuple[str, str], int] = field(default_factory=dict)  # deleted rows' versions
    aliases: set[tuple[str, str, str]] = field(default_factory=set)  # items with a lookup alias
    busy: set[str] = field(default_factory=set)  # addresses whose claim another holds
    # by address: the failure of every catch-up wave that holds it
    fails: dict[str, Exception] = field(default_factory=dict)
    sweeps: list[bool] = field(default_factory=list)  # each catch_up's `pending`
    inactive: set[tuple[str, str]] = field(default_factory=set)  # deactivated namespaces
    keys_read: int = 0  # keys the lap's page reads returned
    # addresses a changed strip rule left lacking text only a fetch restores
    refetch: set[str] = field(default_factory=set)
    # addresses a re-strip keeps at their stored text, by reason
    kept: dict[str, str] = field(default_factory=dict)
    # addresses whose re-strip a later try may pass, by reason: no wave derives them, and
    # the re-strip marks their records pending
    later: dict[str, str] = field(default_factory=dict)
    upserts: list[tuple[Any, dict[str, Any]]] = field(default_factory=list)
    attributed: list[tuple[str, str]] = field(default_factory=list)  # each upsert's org, ns
    refuse: dict[str, BaseException] = field(default_factory=dict)  # by address
    derived: list[list[str]] = field(default_factory=list)  # each catch_up's addresses
    keys_checked: dict[str, tuple[int, str]] = field(default_factory=dict)
    waves: list[tuple[str, list[str]]] = field(default_factory=list)  # alias waves
    statements: list[tuple[str, str]] = field(default_factory=list)  # (name, org)
    tags: list[str] = field(default_factory=list)  # each statement's query tag
    sequential: dict[str, set[bool]] = field(default_factory=dict)  # by statement name
    wave_orgs: list[str] = field(default_factory=list)  # each alias wave's attributed org
    links_on: bool = True
    served_on: bool = False  # every replica derives from the text a read serves
    page_error: BaseException | None = None
    check_error: BaseException | None = None  # the served-text check's read's failure
    written: dict[tuple[str, str, str], int] = field(default_factory=dict)  # record versions
    # record versions without the `text` part a later one replaced, which a read with no
    # FINAL still finds: (org, namespace, address, version)
    replaced: list[tuple[str, str, str, int]] = field(default_factory=list)
    clock: ManualClock = field(default_factory=lambda: ManualClock(t=NOW))  # the pass's time

    # -- the world a test builds

    def source(self, src: KnowledgeSource, profile: SourceProfile, version: int) -> None:
        self.sources.append(src)
        self.profiles[src.source_id] = StoredProfile(profile, version)

    def wanted(self, src: KnowledgeSource) -> dict[str, str]:
        # a kind with no gate reads open
        return item_derive._wanted(
            self.profiles[src.source_id], src.kind, links=True, served_text_open=self.served_on
        )

    def doc(
        self,
        src: KnowledgeSource,
        uri: str,
        content: str = "plain text",
        *,
        namespace: str = NS,
        actor: str = SYNC_WORKER_ACTOR,
        tags: Sequence[str] | None = None,
        revision: int = 1,
        metadata: dict[str, Any] | None = None,
    ) -> DocumentRow:
        version = 10 + len(self.docs)
        row = DocumentRow(
            org=src.org,
            namespace=namespace,
            source_uri=uri,
            doc_id=f"d-{uri}",
            content=content,
            version=version,
            ingested_at=AT,
            tags=list(tags if tags is not None else [copy_tag(src)]),
            actor=actor,
            revision=revision,
            metadata=json.dumps({"source_link": "https://docs.example.com/a", **(metadata or {})}),
        )
        self.docs[(src.org, namespace, uri)] = row
        return row

    def record(
        self,
        src: KnowledgeSource,
        uri: str,
        digests: dict[str, str],
        *,
        state: str = "current",
        namespace: str = NS,
        source_name: str | None = None,
        at: float | None = None,
    ) -> None:
        """A record version written at `at` (the clock's time by default)."""
        row = self.docs.get((src.org, namespace, uri))
        moment = self.clock.t if at is None else at
        self.written[(src.org, namespace, uri)] = int(moment * 1_000_000_000)
        self.records[(src.org, namespace, uri)] = DerivationRecord(
            uri,
            src.name if source_name is None else source_name,
            row.revision if row else 1,
            "",
            self.profiles[src.source_id].version if src.source_id in self.profiles else 0,
            digest_text(digests),
            state,
            "-",
            "-",
            "-",
            1,
            False,
        )

    def settled(self, src: KnowledgeSource) -> None:
        """Every item of `src` current, its state idle at the profile, nothing changed
        since its last check."""
        wanted = self.wanted(src)
        ns = src.namespace
        for (org, at, uri), _row in list(self.docs.items()):
            if (org, at) == (src.org, ns):
                self.record(src, uri, wanted, namespace=ns)
        state = DeriveState(
            src.source_id,
            profile_version=self.profiles[src.source_id].version,
            target_digest=digest_text(wanted),
            done_at=self._top(src.org, ns),
            checked_at=0.0,
        )
        key, _control = item_derive_keys(src)
        self.states[(src.org, ns, key)] = state.stored()

    def state(self, src: KnowledgeSource, namespace: str = NS) -> DeriveState:
        key, _control = item_derive_keys(src)
        return DeriveState.of(self.states.get((src.org, namespace, key), {}), src.source_id)

    def names(self) -> list[str]:
        return [name for name, _org in self.statements]

    def _read(self, name: str, org: str = ORG) -> None:
        self.statements.append((name, org))
        self.tags.append(current_query_tag())
        self.sequential.setdefault(name, set()).add(sequential_reads_active())

    def _top(self, org: str, ns: str) -> int:
        versions = [r.version for (o, n, _u), r in self.docs.items() if (o, n) == (org, ns)]
        return max([*versions, self.tops.get((org, ns), 0)], default=0)

    def _live(self, org: str, ns: str, tag: str) -> list[DocumentRow]:
        return sorted(
            (
                r
                for (o, n, _u), r in self.docs.items()
                if (o, n) == (org, ns) and tag in r.tags and r.actor == SYNC_WORKER_ACTOR
            ),
            key=lambda r: r.source_uri,
        )

    def delete(self, src: KnowledgeSource, uri: str) -> None:
        row = self.docs.pop((src.org, NS, uri))
        self.tops[(src.org, NS)] = max(self._top(src.org, NS), row.version + 100)

    # -- the stores' functions

    async def all_active_sources(self) -> list[KnowledgeSource]:
        return list(self.sources)

    async def inactive_namespaces(self, pairs: Any) -> set[tuple[str, str]]:
        return {p for p in pairs if p in self.inactive}

    async def read_states(self) -> list[dict[str, Any]]:
        """Each row's detail as the store decodes it: no failure entries, and the first
        address to try again alone."""
        self._read("read_states")
        return [
            {
                "org": o,
                "namespace": n,
                "state_key": k,
                "detail": {f: v for f, v in d.items() if f not in ("failures", "retry")}
                | {"retry": list(d.get("retry", []))[:1]},
            }
            for (o, n, k), d in self.states.items()
            if k not in (DERIVE_ALIASES_KEY, DERIVE_ALIAS_REPAIR_KEY) or not n
        ]

    async def alias_position(self, org: str) -> Any:
        self._read("alias_position", org)
        rows = sorted(
            (n, d)
            for (o, n, k), d in self.states.items()
            if (o, k) == (org, DERIVE_ALIASES_KEY) and n
        )
        return (rows[-1][0], dict(rows[-1][1])) if rows else None

    async def read_keyed(self, org: str, keys: Sequence[tuple[str, str]]) -> Any:
        self._read("read_keyed", org)
        return {
            (n, k): dict(d) for (o, n, k), d in self.states.items() if o == org and (n, k) in keys
        }

    async def write_backfill_state(self, org: str, ns: str, key: str, detail: Any) -> None:
        self.states[(org, ns, key)] = json.loads(json.dumps(detail))

    async def read_org(self, org: str, srcs: Sequence[KnowledgeSource]) -> Any:
        self._read("org_profile_rows", org)
        return {s.source_id: self.profiles[s.source_id] for s in srcs}

    async def page_keys(self, org: str, ns: str, tag: str, *, after: str, n: int) -> Any:
        self._read("page_keys", org)
        if self.page_error is not None:
            raise self.page_error
        rows = [r for r in self._live(org, ns, tag) if r.source_uri > after][:n]
        self.keys_read += len(rows)
        return [KeyRow(r.source_uri, r.revision) for r in rows]

    async def keys_at(self, org: str, ns: str, tag: str, uris: Sequence[str]) -> Any:
        if not uris:
            return []
        self._read("keys_at", org)
        return [
            KeyRow(r.source_uri, r.revision)
            for r in self._live(org, ns, tag)
            if r.source_uri in uris
        ]

    async def live_count(self, org: str, ns: str, tag: str) -> int:
        self._read("live_count", org)
        return len(self._live(org, ns, tag))

    async def behind_uris(
        self, org: str, ns: str, tag: str, wanted: Any, *, after: str, n: int
    ) -> list[tuple[str, int]]:
        self._read("behind_uris", org)
        return [
            (r.source_uri, r.revision)
            for r in self._live(org, ns, tag)
            if r.source_uri > after
            and domain.behind(self.records.get((org, ns, r.source_uri)), r.revision, wanted)
        ][:n]

    async def unstamped_since(
        self, src: KnowledgeSource, ns: str, after: tuple[int, str], *, limit: int
    ) -> list[tuple[str, int]]:
        self._read("unstamped_records", src.org)
        if self.check_error is not None:
            raise self.check_error
        part = f"{TEXT_CLASS}={SERVED_TEXT}"
        found = [
            (self.written.get((o, n, u), 0), u)
            for (o, n, u), r in self.records.items()
            if (o, n, r.source_name, r.state) == (src.org, ns, src.name, "current")
            and part not in r.profile_digest.split(";")
        ]
        found += [(v, u) for o, n, u, v in self.replaced if (o, n) == (src.org, ns)]
        return [(u, v) for v, u in sorted(p for p in found if p > after)][:limit]

    async def source_max_version(self, org: str, ns: str, tag: str) -> int:
        self._read("max_version", org)
        return self._top(org, ns)

    async def derivation_records(self, org: str, ns: str, uris: Sequence[str]) -> Any:
        self._read("records", org)
        return {u: r for u in uris if (r := self.records.get((org, ns, u))) is not None}

    async def get_many_by_uris(self, org: str, ns: str, uris: list[str]) -> list[DocumentRow]:
        self._read("texts", org)
        return [r for u in uris if (r := self.docs.get((org, ns, u))) is not None]

    async def head_columns(
        self, org: str, ns: str, uris: list[str], columns: Sequence[str], **_: Any
    ) -> dict[str, dict[str, Any]]:
        self._read("heads", org)
        rows = {u: r for u in uris if (r := self.docs.get((org, ns, u))) is not None}
        return {u: {c: getattr(r, c) for c in columns} for u, r in rows.items()}

    async def live_keys_by_uri(
        self, org: str, ns: str, uris: Sequence[str], *, embedding_model: str
    ) -> Any:
        self._read("chunk_keys", org)
        return {u: k for u in uris if (k := self.chunk_keys.get((org, ns, u))) is not None}

    async def pending_of(
        self, src: KnowledgeSource, ns: str, *, limit: int, after: str = ""
    ) -> list[str]:
        self._read("pending_records", src.org)
        return sorted(
            u
            for (o, n, u), r in self.records.items()
            if (o, n) == (src.org, ns)
            and r.state == "pending"
            and r.source_name == src.name
            and u > after
        )[:limit]

    def _src_of(self, org: str, name: str) -> KnowledgeSource:
        return next(s for s in self.sources if (s.org, s.name) == (org, name))

    def _derive(
        self, src: KnowledgeSource, uri: str, keys_digest: str | None, ns: str = NS
    ) -> None:
        """A derive's record: the derive classes at the profile, the `text` part, which
        every derive of this build stamps, and the `keys` part the check stamps or the
        record's own."""
        derives = item_links_write.derive_classes()
        parts = {c: d for c, d in self.wanted(src).items() if c in derives}
        parts[TEXT_CLASS] = SERVED_TEXT
        held = self.records.get((src.org, ns, uri))
        keys = keys_digest
        if keys is None and held is not None:
            keys = digest_parts(held.profile_digest).get(KEYS_CLASS, "")
        if keys:
            parts[KEYS_CLASS] = keys
        self.record(src, uri, parts, namespace=ns)

    async def catch_up(
        self,
        src: KnowledgeSource,
        uris: Sequence[str],
        exhausted: Callable[[], bool],
        *,
        keys_checked: Any = None,
        pending: bool = True,
        refetch: list[str] | None = None,
        restrips: boilerplate.Restrips | None = None,
        profile: StoredProfile | None = None,
    ) -> item_links_write.CaughtUp:
        assert profile is self.profiles[src.source_id]  # the page's, read once a pass
        self.derived.append(list(uris))
        self.sweeps.append(pending)
        if not self.links_on:  # a gate read closed since the pass began: no wave runs
            return item_links_write.CaughtUp(0, list(dict.fromkeys(uris)), [])
        self.keys_checked |= dict(keys_checked or {})
        ns = home(src)[0]
        if error := next((self.fails[u] for u in uris if u in self.fails), None):
            # One wave holds a call's items: it fails once its heads are read, which leaves
            # them pending, and the answer names them all with its failure.
            for uri in uris:
                self.record(src, uri, {}, state="pending", namespace=ns)
            return item_links_write.CaughtUp(0, [], [(list(uris), error)])
        n = 0
        left: list[str] = []
        for uri in uris:
            if uri in self.refetch and refetch is not None:
                refetch.append(uri)
            if uri in self.kept and restrips is not None:
                restrips.kept[uri] = self.kept[uri]
            if uri in self.later and restrips is not None:
                restrips.later[uri] = self.later[uri]
                self._pending(src.org, ns, uri)
            elif uri in self.busy:
                left.append(uri)
            elif (src.org, ns, uri) in self.docs:
                checked = (keys_checked or {}).get(uri)
                self._derive(src, uri, checked[1] if checked else None, ns)
                n += 1
            elif (held := self.records.get((src.org, ns, uri))) is not None:
                self.records[(src.org, ns, uri)] = held._replace(state="retracted")
        return item_links_write.CaughtUp(n, left, [])

    def _pending(self, org: str, ns: str, uri: str) -> None:
        """The record a deferred derive leaves: `pending`, its digests kept."""
        if (held := self.records.get((org, ns, uri))) is not None:
            self.records[(org, ns, uri)] = held._replace(state="pending")
        else:
            src = next(s for s in self.sources if s.org == org)
            self.record(src, uri, {}, state="pending", namespace=ns)

    async def defer_links(
        self,
        org: str,
        ns: str,
        rows: Sequence[DocumentRow],
        *,
        charged: AbstractSet[str] = frozenset(),
    ) -> None:
        # A copy `charged` holds is marked pending too; only the catch-up's retry delay
        # reads that it failed alone.
        for r in rows:
            self._pending(org, ns, r.source_uri)

    async def handle_knowledge_upsert(self, request: Any, **kw: Any) -> Any:
        self.upserts.append((request, kw))
        named = customer.attribution()
        self.attributed.append((named.org, named.namespace))
        if (error := self.refuse.get(request.source_uri)) is not None:
            raise error
        key = (request.org, request.namespace, request.source_uri)
        row = self.docs[key]
        self.docs[key] = row.model_copy(
            update={"revision": row.revision + 1, "version": row.version + 1}
        )
        src = next(s for s in self.sources if copy_tag(s) in row.tags)
        stored = self.profiles[src.source_id]
        ext = source_profile.compiled_extractors(stored.profile, keys=True).compiled
        from server.knowledge.app import key_outputs

        self.chunk_keys[key] = key_outputs.document_keys(
            stored, ext, self.docs[key], known_numbers={}
        )
        self.record(src, request.source_uri, self.wanted(src))
        return SimpleNamespace()

    # -- the alias catch-up's

    async def directory_orgs(self) -> list[str]:
        self._read("directory_orgs")
        return sorted({o for (o, _n, _u) in self.docs} | {s.org for s in self.sources})

    async def next_namespace(self, org: str, after: str) -> str:
        self._read("next_namespace", org)
        found = sorted({n for (o, n, _u) in self.docs if o == org and n > after})
        return found[0] if found else ""

    async def page_all_keys(self, org: str, ns: str, *, after: str, n: int) -> Any:
        self._read(f"page_all_keys:{ns}", org)
        rows = sorted(
            (r for (o, x, u), r in self.docs.items() if (o, x) == (org, ns) and u > after),
            key=lambda r: r.source_uri,
        )[:n]
        return [NamespaceKey(r.source_uri, r.actor, tuple(r.tags)) for r in rows]

    async def live_aliases(self, org: str, ns: str, owners: Sequence[str]) -> Any:
        self._read("live_aliases", org)
        lookup = SimpleNamespace(reason=AliasReason.LOOKUP_FORM, removed=0)
        return {u: {1: lookup} for u in owners if (org, ns, u) in self.aliases}

    async def catch_up_wave(self, org: str, ns: str, uris: list[str], **_: Any) -> int | None:
        self.waves.append((ns, list(uris)))
        self.wave_orgs.append(customer.attribution().org)
        if set(uris) & self.busy:
            return None
        if error := next((self.fails[u] for u in uris if u in self.fails), None):
            # It fails once its heads are read, which leaves every record pending.
            for u in uris:
                self.record(_src(org=org), u, {}, state="pending", namespace=ns, source_name="")
            raise error
        n = 0
        for u in uris:
            if (org, ns, u) in self.docs:
                self.aliases.add((org, ns, u))
                n += 1
            if (held := self.records.get((org, ns, u))) is not None:
                state = "current" if (org, ns, u) in self.docs else "retracted"
                self.records[(org, ns, u)] = held._replace(state=state)
        return n

    async def pending_unsourced(
        self, org: str, *, after: tuple[str, str], n: int
    ) -> list[tuple[str, str]]:
        self._read("pending_unsourced", org)
        return sorted(
            (ns, u)
            for (o, ns, u), r in self.records.items()
            if o == org and r.state == "pending" and not r.source_name and (ns, u) > after
        )[:n]

    @contextlib.asynccontextmanager
    async def cluster_lease(self, name: str, **_: Any) -> AsyncIterator[None]:
        yield


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    for name in ("all_active_sources", "inactive_namespaces", "write_backfill_state"):
        monkeypatch.setattr(source_store, name, getattr(w, name))
    for name in (
        "read_states",
        "alias_position",
        "read_keyed",
        "page_keys",
        "keys_at",
        "live_count",
        "behind_uris",
        "directory_orgs",
        "next_namespace",
        "page_all_keys",
        "pending_unsourced",
    ):
        monkeypatch.setattr(derive_store, name, getattr(w, name))
    monkeypatch.setattr(source_profile, "read_org", w.read_org)
    monkeypatch.setattr(discussion_turns, "source_max_version", w.source_max_version)
    monkeypatch.setattr(item_links_store, "derivation_records", w.derivation_records)
    monkeypatch.setattr(item_links_store, "live_aliases", w.live_aliases)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", w.get_many_by_uris)
    monkeypatch.setattr(documents_repo, "head_columns", w.head_columns)
    monkeypatch.setattr(chunks_store, "live_keys_by_uri", w.live_keys_by_uri)
    monkeypatch.setattr(item_links_write, "catch_up", w.catch_up)
    monkeypatch.setattr(item_links_write, "catch_up_wave", w.catch_up_wave)
    monkeypatch.setattr(item_links_write, "pending_of", w.pending_of)
    monkeypatch.setattr(item_links_write, "unstamped_since", w.unstamped_since)
    monkeypatch.setattr(item_links_write, "links_open", lambda: _const(w.links_on))
    monkeypatch.setattr(item_links_write, "served_open", lambda: _const(w.served_on))
    monkeypatch.setattr(boilerplate, "defer_links", w.defer_links)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", w.handle_knowledge_upsert)
    monkeypatch.setattr(item_derive, "get_embedder", lambda: SimpleNamespace(model_name="fake"))
    monkeypatch.setattr(item_derive, "time", w.clock)
    monkeypatch.setattr(leases, "cluster_lease", w.cluster_lease)
    monkeypatch.setattr(mirrors, "live_mirror", AsyncMock(return_value=MIRROR))
    monkeypatch.setattr(org_registry, "work_refused", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        org_registry, "takes_work", lambda org, refused: refused is not None and org not in refused
    )
    return w


async def _const(value: bool) -> bool:
    return value


async def _run(deadline_s: float = 600.0) -> tuple[item_derive.DerivePassResult, Any]:
    pass_context.clear()
    with pass_context.ensure_pass(WORKER) as ctx:
        result = await run_pass(deadline_s=deadline_s)
    return result, ctx


def _no_alias_work(world: _World) -> None:
    """Every org's alias catch-up done and checked, so a pass reads none of it."""
    for org in {s.org for s in world.sources} | {o for (o, _n, _u) in world.docs}:
        world.states[(org, "", DERIVE_ALIASES_KEY)] = {"done": True, "checked_at": world.clock.t}


# -- a settled source


async def test_settled_source_reads_no_text(world: _World) -> None:
    for org in ("acme", "globex"):
        for i in range(25):
            src = _src(f"s{i:02d}", org)
            world.source(src, KEYED, 2)
            world.doc(src, f"kb://{org}/{i}", "error 42")
    for src in world.sources:
        world.settled(src)
    _no_alias_work(world)
    result, _ = await _run()
    # One profile read an org, the first pass's max-version reads, and no text.
    assert world.names().count("org_profile_rows") == 2
    assert {org for name, org in world.statements if name == "org_profile_rows"} == {
        "acme",
        "globex",
    }
    assert world.names().count("max_version") == 50
    assert not {"texts", "page_keys", "behind_uris", "pending_records"} & set(world.names())
    assert result.counted.key_texts_read == 0
    # Within the hour the next pass reads the states and profiles only.
    world.statements.clear()
    await _run()
    assert sorted(set(world.names())) == ["directory_orgs", "org_profile_rows", "read_states"]


async def test_before_the_gate_nothing_runs(world: _World) -> None:
    world.links_on = False
    src = _src()
    world.source(src, KEYED, 2)
    world.doc(src, "kb://a", "error 42")
    _result, ctx = await _run()
    assert world.statements == [] and world.upserts == []
    assert ctx.idle


# -- a lap


async def test_page_derives_only_behind_items(world: _World) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(5):
        world.doc(src, f"kb://{i}")
    world.settled(src)
    world.profiles[src.source_id] = StoredProfile(PLAIN, 2)  # an apply, the same digests
    world.record(src, "kb://1", {"links": "old"})
    world.record(src, "kb://3", {"links": "old"}, state="pending")
    result, _ = await _run()
    assert world.derived == [["kb://1", "kb://3"]]
    assert world.sweeps == [False]  # the lap's end and the repair read pending records
    assert result.counted.key_texts_read == 0  # none behind on its keys: no text read
    assert result.counted.derived == 2 and result.counted.examined == 5
    st = world.state(src)
    assert (st.phase, st.done, st.total, st.profile_version) == (Phase.IDLE, 5, 5, 2)


async def test_a_kind_gate_that_cannot_be_read_marks_nothing_due(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://1")
    world.settled(src)
    world.profiles[src.source_id] = StoredProfile(PLAIN, 2)
    world.record(src, "kb://1", {"links": "old"})
    before = world.state(src)

    async def unread(kind: str) -> None:
        return None

    monkeypatch.setattr(source_profile, "kind_gate", unread)
    await _run()
    # no lap starts and no item is derived until the gate reads again
    assert world.derived == [] and world.state(src) == before


async def test_the_cursor_stops_at_the_last_examined_key(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2)
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(5):
        world.doc(src, f"kb://{i}")
    world.settled(src)
    for i in (1, 2, 4):
        world.record(src, f"kb://{i}", {"links": "old"})
    world.profiles[src.source_id] = StoredProfile(PLAIN, 2)
    # The pass's time is spent once one page derived.
    monkeypatch.setattr(item_derive, "_spent", lambda stop_at: len(world.derived) >= 1)
    await _run()
    assert world.derived == [["kb://1", "kb://2"]]
    st = world.state(src)
    assert (st.phase, st.cursor, st.done, st.total) == (Phase.BACKFILL, "kb://2", 3, 5)


async def test_a_lap_where_every_item_is_behind_reads_each_key_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 5)
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(23):
        world.doc(src, f"kb://{i:02d}")
    _no_alias_work(world)
    await _run()
    assert [len(uris) for uris in world.derived] == [5, 5, 5, 5, 3]
    assert world.keys_read == 23
    assert world.state(src).phase is Phase.IDLE


async def test_a_page_reads_at_most_keys_per_read_keys(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(KEYS_PER_READ + 10):
        world.doc(src, f"kb://{i:05d}")
    world.settled(src)
    world.profiles[src.source_id] = StoredProfile(PLAIN, 2)  # an apply, the same digests
    _no_alias_work(world)
    turns: list[int] = []

    async def page_keys(*a: Any, **kw: Any) -> Any:
        turns.append(kw["n"])
        return await world.page_keys(*a, **kw)

    monkeypatch.setattr(derive_store, "page_keys", page_keys)
    monkeypatch.setattr(item_derive, "_spent", lambda stop_at: bool(turns))
    await _run()
    # None is behind: the reads grow from the turn's room to KEYS_PER_READ keys.
    st = world.state(src)
    assert sum(turns) == world.keys_read == st.done == KEYS_PER_READ and len(turns) < 6
    assert (st.phase, st.walked, st.cursor) == (
        Phase.BACKFILL,
        False,
        f"kb://{KEYS_PER_READ - 1:05d}",
    )
    monkeypatch.setattr(item_derive, "_spent", lambda stop_at: False)
    await _run()
    st = world.state(src)
    assert (st.phase, st.done, world.derived) == (Phase.IDLE, KEYS_PER_READ + 10, [])


async def test_key_change_rewrites_with_stored_vectors(world: _World) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a", "the build failed with error 42")
    world.doc(src, "kb://b", "nothing to key here")
    world.settled(src)
    world.profiles[src.source_id] = StoredProfile(KEYED, 2)  # an apply adding a key output
    result, _ = await _run()
    assert [(r.source_uri, kw["review_route"], kw["embed_path"]) for r, kw in world.upserts] == [
        ("kb://a", "internal:source-sync", "sync")
    ]
    request, kw = world.upserts[0]
    assert (request.content, request.source_class) == ("the build failed with error 42", "imported")
    assert request.metadata["source_link"] == "https://docs.example.com/a"
    assert kw["read_version"] == 10 and kw["rewrite"] is True and not kw["duplicate_hints"]
    assert world.attributed == [(ORG, NS)]  # a reuse miss's embedding call is the org's
    # The item whose chunks already hold the profile's keys (none) is checked, not written.
    keys = world.wanted(src)[KEYS_CLASS]
    assert world.keys_checked == {"kb://b": (1, keys)}
    assert result.counted.rewritten == 1 and result.counted.key_texts_read == 2
    for uri in ("kb://a", "kb://b"):
        record = world.records[(ORG, NS, uri)]
        assert digest_parts(record.profile_digest)[KEYS_CLASS] == keys
    assert world.chunk_keys[(ORG, NS, "kb://a")] == {"error_code:42"}


async def test_a_meetings_rewrite_embeds_on_the_discussion_path(world: _World) -> None:
    """A meeting's or chat's rewrite embeds as the sync writes it, on the path whose
    windows snap to its turns; any other item's on the sync's."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://m", "error 42 was raised", metadata={"ingested_format": "transcript"})
    world.doc(src, "kb://n", "error 43 was raised")
    world.settled(src)
    world.profiles[src.source_id] = StoredProfile(KEYED, 2)
    await _run()
    assert [(r.source_uri, kw["embed_path"]) for r, kw in world.upserts] == [
        ("kb://m", "discussion"),
        ("kb://n", "sync"),
    ]


async def test_key_apply_survives_a_sync_catch_up(world: _World) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(10):
        world.doc(src, f"kb://{i}", f"line {i}" + (" error 7" if i % 2 else ""))
    world.settled(src)
    world.profiles[src.source_id] = StoredProfile(KEYED, 2)
    # A sync pass derived every item under the new profile; its derive keeps `keys`.
    for i in range(10):
        world._derive(src, f"kb://{i}", None)
    assert all(KEYS_CLASS not in digest_parts(r.profile_digest) for r in world.records.values())
    await _run()
    assert sorted(r.source_uri for r, _kw in world.upserts) == [
        f"kb://{i}" for i in (1, 3, 5, 7, 9)
    ]
    assert sorted(world.keys_checked) == [f"kb://{i}" for i in (0, 2, 4, 6, 8)]
    keys = world.wanted(src)[KEYS_CLASS]
    assert all(digest_parts(r.profile_digest)[KEYS_CLASS] == keys for r in world.records.values())


async def test_rule_change_without_a_version_bump_rekeys(world: _World) -> None:
    src = _src()
    world.source(src, KEYED, 2)
    world.doc(src, "kb://a", "error 42 and error 43")
    world.chunk_keys[(ORG, NS, "kb://a")] = frozenset({"error_code:42", "error_code:43"})
    world.settled(src)
    narrowed = {**ERROR_KEYS, "pattern": r"\berror (?P<code>4[0-2])\b"}
    world.profiles[src.source_id] = StoredProfile(
        SourceProfile.model_validate({"extractors": [narrowed]}), 2
    )
    await _run()
    assert [r.source_uri for r, _kw in world.upserts] == ["kb://a"]
    assert world.chunk_keys[(ORG, NS, "kb://a")] == {"error_code:42"}
    assert world.state(src).phase is Phase.IDLE


async def test_keys_already_right_derive_without_a_rewrite(world: _World) -> None:
    src = _src()
    world.source(src, KEYED, 2)
    world.doc(src, "kb://a", "error 42")
    world.chunk_keys[(ORG, NS, "kb://a")] = frozenset({"error_code:42"})
    world.record(src, "kb://a", {k: v for k, v in world.wanted(src).items() if k != KEYS_CLASS})
    await _run()
    assert world.upserts == []
    assert world.keys_checked == {"kb://a": (1, world.wanted(src)[KEYS_CLASS])}
    stamped = {**world.wanted(src), TEXT_CLASS: SERVED_TEXT}  # whatever the gate reads
    assert digest_text(stamped) == world.records[(ORG, NS, "kb://a")].profile_digest


async def test_a_github_record_a_sync_write_keyed_stays_current_once_the_gate_opens(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kind's default container rule applies to the derive's classes alone: a github
    source with a key output of its own and no container rule wants the `keys` digest a
    sync write stamps (`key_outputs.key_profile`, under the source's own profile). A
    defect: the pass wants the digest with the default container, so every lap reads the
    text of each item a sync wrote and stamps the other digest."""

    async def opened(kind: str) -> bool:
        return True

    monkeypatch.setattr(source_profile, "kind_gate", opened)
    src = replace(_src(), kind="github")
    uri = "github://acme/api/issues/3"
    world.source(src, KEYED, 2)
    world.doc(src, uri, "The export failed with error 62.")
    stored = world.profiles[src.source_id]

    async def for_item(*_: Any) -> tuple[ItemRef, StoredProfile]:
        return ItemRef(ORG, NS, uri, 1, src.name), stored

    monkeypatch.setattr(source_profile, "for_item", for_item)
    written = await key_outputs.key_profile(
        ORG, NS, actor=SYNC_WORKER_ACTOR, source_uri=uri, tags=[copy_tag(src)]
    )
    assert written is not None and written.digest
    assert source_profile.kind_rules(stored, "github", links=True).applied.profile.container
    world.record(src, uri, {**world.wanted(src), KEYS_CLASS: written.digest})
    result, _ = await _run()
    assert world.upserts == [] and world.derived == [] and world.keys_checked == {}
    assert result.counted.key_texts_read == 0


async def test_head_moved_is_not_a_failure(world: _World) -> None:
    src = _src()
    world.source(src, KEYED, 2)
    world.doc(src, "kb://a", "error 42")
    world.refuse["kb://a"] = HeadMoved("moved")
    await _run()
    st = world.state(src)
    assert len(world.upserts) == 1 and st.failures == {} and st.unprocessed == {}


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (ValidationError("too many chunks", reason="too_large"), "too_large"),
        # the source's policy masks the stored text otherwise: a required suite holds it
        (
            ChecksRequiredError(
                [HeldDocument("kb://a", "billing", 2, "missing", 0, 0, 0, "0" * 64)]
            ),
            "checks_required",
        ),
        (RuntimeError("a contributor failed"), "RuntimeError"),
        # a write the item's own size keeps past its deadline at every pass
        (BackendTimeoutError("write past its deadline"), "backend_timeout"),
    ],
)
async def test_a_failed_rewrite_counts_unprocessed_after_max_attempts(
    world: _World, error: Exception, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A rewrite that fails fails its item alone: the page's other items are derived
    and its state filed, and the lap ends once the item counts as unprocessed. No log
    line names the item."""
    src = _src()
    world.source(src, KEYED, 2)
    world.doc(src, "kb://a", "error 42")
    world.doc(src, "kb://b", "nothing to key here")
    world.refuse["kb://a"] = error
    await _run()
    assert world.derived == [["kb://b"]]
    assert world.state(src).failures == {"kb://a@1": 1}
    for _ in range(domain.MAX_ATTEMPTS - 1):
        result, _ = await _run()
    st = world.state(src)
    assert st.unprocessed == {reason: 1} and result.counted.unprocessed == 1
    assert len(world.upserts) == domain.MAX_ATTEMPTS
    world.upserts.clear()
    await _run()
    assert world.upserts == [] and world.state(src).phase is Phase.IDLE
    # An error no Loom code names is logged, by the source alone.
    assert ("a rewrite failed" in caplog.text) == (reason == "RuntimeError")
    assert "kb://a" not in caplog.text


@pytest.mark.parametrize(
    "error", [BackendUnavailableError("down"), OverloadedError("too many parts")]
)
async def test_a_store_failure_of_a_rewrite_stops_the_page_and_counts_no_attempt(
    world: _World, error: Exception
) -> None:
    """A store that does not answer, or is in a state that clears by itself, is no item's
    failure: the page stops with its state as it was read, and the next pass writes the
    item again."""
    src = _src()
    world.source(src, KEYED, 2)
    world.doc(src, "kb://a", "error 42")
    world.refuse["kb://a"] = error
    for _ in range(domain.MAX_ATTEMPTS):
        result, _ = await _run()
        assert result.failed == 1 and world.derived == []
    assert world.state(src).failures == {}
    del world.refuse["kb://a"]
    await _run()
    assert len(world.upserts) == domain.MAX_ATTEMPTS + 1
    assert world.state(src).phase is Phase.IDLE


async def test_a_page_whose_time_is_spent_writes_no_more_and_files_its_state(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page whose time runs out among its rewrites reads no more text and writes
    nothing more: the items it did not reach are tried first next pass, as busy, and
    the page files its state, so the next pass reads none of its work again."""
    src = _src()
    world.source(src, KEYED, 2)
    for uri in ("kb://a", "kb://b", "kb://c"):
        world.doc(src, uri, "error 42")
    monkeypatch.setattr(item_derive, "TEXT_BATCH", 2)
    writes_left = [1]
    monkeypatch.setattr(item_derive, "_spent", lambda stop_at: len(world.upserts) >= writes_left[0])
    result, _ = await _run()
    st = world.state(src)
    assert [r.source_uri for r, _kw in world.upserts] == ["kb://a"]
    assert world.names().count("texts") == 1  # the second batch's text is never read
    assert (st.phase, st.retry, st.done) == (Phase.BACKFILL, ["kb://b", "kb://c"], 3)
    assert result.counted.busy == 2 and st.failures == {}
    writes_left[0] = 10
    await _run()
    assert [r.source_uri for r, _kw in world.upserts] == ["kb://a", "kb://b", "kb://c"]
    assert world.state(src).phase is Phase.IDLE


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (BackendTimeoutError("read past its deadline"), "backend_timeout"),
        (ValueError("a text this step cannot read"), "ValueError"),
    ],
)
async def test_a_failed_derive_counts_against_its_item_alone_and_the_lap_ends(
    world: _World, error: Exception, reason: str
) -> None:
    """A derive wave that fails past its statement deadline or on one item's text does
    not say which item failed: each of its items is derived again in a wave of its own,
    so only the failing one counts a failed pass, and from then on it runs alone. The
    lap ends once it counts as unprocessed under its reason."""
    src = _src()
    world.source(src, PLAIN, 1)
    for uri in ("kb://a", "kb://b", "kb://c"):
        world.doc(src, uri)
    world.fails["kb://b"] = error
    _no_alias_work(world)
    await _run()
    assert world.derived == [["kb://a", "kb://b", "kb://c"], ["kb://a"], ["kb://b"], ["kb://c"]]
    assert world.state(src).failures == {"kb://b@1": 1}
    assert {world.records[(ORG, NS, u)].state for u in ("kb://a", "kb://c")} == {"current"}
    for _ in range(domain.MAX_ATTEMPTS - 1):
        result, _ = await _run()
    st = world.state(src)
    assert (st.phase, st.unprocessed) == (Phase.IDLE, {reason: 1})
    assert result.counted.unprocessed == 1
    assert world.derived[4:] == [["kb://b"]] * (domain.MAX_ATTEMPTS - 1)


async def test_an_item_derived_after_a_failed_pass_keeps_no_failed_pass(world: _World) -> None:
    """A derive that passes after a failed one drops the item's failed pass, so the
    entries a lap leaves are those of the items it gave up on."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://b")
    world.fails["kb://b"] = ValueError("a text this step cannot read")
    _no_alias_work(world)
    await _run()
    assert world.state(src).failures == {"kb://b@1": 1}
    del world.fails["kb://b"]
    await _run()
    st = world.state(src)
    assert (st.phase, st.failures, st.unprocessed) == (Phase.IDLE, {}, {})
    assert world.derived[-1] == ["kb://b"]


async def test_a_deleted_item_given_up_on_is_retracted_no_more(world: _World) -> None:
    """A deleted item whose retract fails at every pass counts once, and a repair that
    finds its pending record again tries it no more."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://gone")
    world.settled(src)
    _no_alias_work(world)
    world.record(src, "kb://gone", world.wanted(src), state="pending")
    world.delete(src, "kb://gone")
    world.fails["kb://gone"] = BackendTimeoutError("retract past its deadline")
    for _ in range(domain.MAX_ATTEMPTS + 1):
        await _run()
    assert world.derived == [["kb://gone"]] * domain.MAX_ATTEMPTS
    assert world.state(src).unprocessed == {"backend_timeout": 1}
    world.tops[(ORG, NS)] += 1  # a write moves the version: the next repair reads again
    key, _ = item_derive_keys(src)
    world.states[(ORG, NS, key)]["checked_at"] = 0.0
    await _run()
    assert world.state(src).retry == ["kb://gone"]
    await _run()
    assert world.derived == [["kb://gone"]] * domain.MAX_ATTEMPTS
    assert world.state(src).unprocessed == {"backend_timeout": 1}


async def test_a_derive_the_store_stopped_waits_as_busy_and_counts_no_attempt(
    world: _World,
) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.fails["kb://a"] = BackendUnavailableError("down")
    for _ in range(domain.MAX_ATTEMPTS + 1):
        result, _ = await _run()
        assert result.counted.busy == 1
    st = world.state(src)
    assert (st.phase, st.retry, st.failures, st.unprocessed) == (
        Phase.BACKFILL,
        ["kb://a"],
        {},
        {},
    )
    world.fails.clear()
    await _run()
    assert world.state(src).phase is Phase.IDLE


async def test_a_store_failure_of_a_derive_leaves_its_queued_waves_busy(world: _World) -> None:
    """A failure of the store stops the waves still queued behind the one it failed: their
    items wait for the next pass with the failed wave's, and none counts a failed pass.
    The walk passes over the address the page took from its retry list."""
    src = _src()
    world.source(src, PLAIN, 1)
    for uri in ("kb://a", "kb://b", "kb://c"):
        world.doc(src, uri)
    _no_alias_work(world)
    lap = DeriveState(src.source_id)
    lap.start(Phase.BACKFILL, 1, world.wanted(src), 1.0)
    # `b` failed a pass: it runs in a wave of its own, queued behind `a` and `c`'s.
    lap.failures, lap.retry = {"kb://b@1": 1}, ["kb://b"]
    key, _control = item_derive_keys(src)
    world.states[(ORG, NS, key)] = lap.stored()
    world.fails["kb://a"] = BackendUnavailableError("down")
    result, _ = await _run()
    assert world.derived == [["kb://a", "kb://c"]]
    st = world.state(src)
    assert sorted(st.retry) == ["kb://a", "kb://b", "kb://c"]
    assert (st.failures, st.unprocessed) == ({"kb://b@1": 1}, {})
    assert result.counted.busy == 3


async def test_addresses_to_try_again_past_a_page_run_in_one_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass tries each address once: the busy ones of its pages wait for the next pass,
    which takes as many pages as they fill, and the lap ends there."""
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2)
    src = _src()
    world.source(src, PLAIN, 1)
    uris = [f"kb://{i}" for i in range(5)]
    for uri in uris:
        world.doc(src, uri)
    world.busy.update(uris)
    _no_alias_work(world)
    await _run()
    assert world.derived == [uris[:2], uris[2:4], uris[4:]]
    assert world.state(src).retry == uris
    world.busy.clear()
    world.derived.clear()
    await _run()
    assert world.derived == [uris[:2], uris[2:4], uris[4:]]
    assert world.state(src).phase is Phase.IDLE


async def test_busy_claim_goes_to_retry_and_runs_first_next_page(world: _World) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(3):
        world.doc(src, f"kb://{i}")
    world.busy.add("kb://1")
    result, _ = await _run()
    st = world.state(src)
    assert st.retry == ["kb://1"] and st.phase is Phase.BACKFILL and st.walked
    assert result.counted.busy == 1
    world.busy.clear()
    world.derived.clear()
    await _run()
    assert world.derived[0] == ["kb://1"]
    assert world.state(src).phase is Phase.IDLE


async def test_a_copy_only_a_fetch_makes_whole_counts_refetch_pending(world: _World) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(3):
        world.doc(src, f"kb://{i}")
    world.refetch.add("kb://1")
    result, _ = await _run()
    st = world.state(src)
    assert st.unprocessed == {"refetch_pending": 1} and result.counted.unprocessed == 1
    assert world.derived == [["kb://0", "kb://1", "kb://2"]]


async def test_a_copy_written_for_its_keys_that_only_a_fetch_makes_whole_is_counted(
    world: _World,
) -> None:
    """One apply adds a key output and drops the strip rule that stripped a copy: the
    re-strip leaves it as it is, the key step writes it again from its stored text, and
    it counts `refetch_pending` once, though no catch-up derives it."""
    src = _src()
    world.source(src, KEYED, 2)
    row = world.doc(src, "kb://a", "Saw error 42.")
    metadata = json.dumps({STRIPPED_BY_KEY: ["footer@0123abcd"]})
    world.docs[(ORG, NS, "kb://a")] = row.model_copy(update={"metadata": metadata})
    result, _ = await _run()
    assert len(world.upserts) == 1 and world.derived == []
    assert world.state(src).unprocessed == {"refetch_pending": 1}
    assert result.counted.unprocessed == 1


async def test_a_copy_whose_stripped_text_a_suite_holds_counts_checks_required(
    world: _World,
) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(2):
        world.doc(src, f"kb://{i}")
    world.kept["kb://0"] = "checks_required"
    result, _ = await _run()
    assert world.state(src).unprocessed == {"checks_required": 1}
    assert result.counted.unprocessed == 1


async def test_a_kept_copy_whose_claim_is_held_counts_at_the_pass_that_derives_it(
    world: _World,
) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://0")
    world.kept["kb://0"] = "too_large"  # the write path refused its stripped text
    world.busy.add("kb://0")
    await _run()
    assert world.state(src).unprocessed == {} and world.state(src).retry == ["kb://0"]
    world.busy.clear()
    await _run()
    assert world.state(src).unprocessed == {"too_large": 1}


async def test_a_copy_behind_on_its_keys_and_its_strip_rules_is_stripped_again(
    world: _World,
) -> None:
    """One apply changes a key output and a strip rule: the copy behind on both is
    written once, from its stored text stripped, a write that keys its chunks and
    derives it, rather than written again whole for its keys."""
    src = _src()
    world.source(src, KEYED_STRIPPED, 2)
    world.doc(src, "kb://a", "Saw error 42.\n-- footer")
    result, _ = await _run()
    ((request, kw),) = world.upserts
    assert request.content == "Saw error 42." and kw["read_version"] == 10
    assert request.metadata[STRIP_PROFILE_KEY] == boilerplate_digest(KEYED_STRIPPED)
    assert world.derived == []  # derived by its write
    assert result.counted.rewritten == 1 and result.counted.strip_texts_read == 1
    assert world.state(src).unprocessed == {}
    assert not domain.behind(world.records[(ORG, NS, "kb://a")], 2, world.wanted(src))


async def test_keyed_copies_are_stripped_again_a_text_batch_at_a_time(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-strip of the copies behind on their keys reads their text a TEXT_BATCH at a
    time, each batch ahead of its own key check, and the page counts the rows it read."""
    monkeypatch.setattr(item_derive, "TEXT_BATCH", 2)
    src = _src()
    world.source(src, KEYED_STRIPPED, 2)
    for uri in ("kb://a", "kb://b", "kb://c"):
        world.doc(src, uri, "Saw error 42.\n-- footer")
    result, _ = await _run()
    assert [name for name, _ in world.statements if name in ("heads", "texts")] == [
        "heads",
        "texts",
        "heads",
        "texts",
    ]
    assert result.counted.rewritten == 3 and result.counted.strip_texts_read == 3


async def test_a_keyed_copy_whose_restrip_and_rewrite_are_refused_counts_once(
    world: _World,
) -> None:
    """The write path refuses both the copy's stripped text and its stored text written
    for its keys: it counts under the refusal once, when the key rewrite gives up."""
    src = _src()
    world.source(src, KEYED_STRIPPED, 2)
    world.doc(src, "kb://a", "Saw error 42.\n-- footer")
    world.refuse["kb://a"] = ValidationError("too many chunks", reason="too_large")
    for _ in range(domain.MAX_ATTEMPTS):
        await _run()
    assert world.state(src).unprocessed == {"too_large": 1}
    tried = ["Saw error 42.", "Saw error 42.\n-- footer"] * domain.MAX_ATTEMPTS
    assert [request.content for request, _ in world.upserts] == tried


async def test_a_copy_whose_restrip_a_later_try_may_pass_counts_a_failed_pass(
    world: _World,
) -> None:
    """A copy whose re-strip a later try may pass is neither derived nor settled: the
    page counts a failed pass of it and tries it again first next pass, until the lap
    gives it up under its reason, its record `pending` for the sync's catch-up of any
    source kind to read."""
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(2):
        world.doc(src, f"kb://{i}")
    world.later["kb://0"] = "provider_unavailable"
    result, _ = await _run()
    st = world.state(src)
    assert result.counted.derived == 1 and st.retry == ["kb://0"]
    assert st.failures == {"kb://0@1": 1} and st.unprocessed == {}
    for _ in range(domain.MAX_ATTEMPTS - 1):
        await _run()
    assert world.state(src).unprocessed == {"provider_unavailable": 1}
    assert sum("kb://0" in w for w in world.derived) == domain.MAX_ATTEMPTS
    assert domain.behind(world.records.get((ORG, NS, "kb://0")), 1, world.wanted(src))
    assert await world.pending_of(src, NS, limit=10) == ["kb://0"]


async def test_a_keyed_copy_whose_restrip_a_later_try_may_pass_is_not_written_whole(
    world: _World,
) -> None:
    """The embedder fails the stripped text of a copy behind on its keys and its strip
    rules: the copy is neither written again whole for its keys nor derived, so its
    boilerplate is not kept for good; each pass tries the stripped text again, until the
    lap gives it up under the error's reason, its record marked `pending` by the
    re-strip, so the sync's catch-up of any source kind strips it later."""
    src = _src()
    world.source(src, KEYED_STRIPPED, 2)
    world.doc(src, "kb://a", "Saw error 42.\n-- footer")
    world.refuse["kb://a"] = ProviderUnavailableError("the embedder did not answer")
    for _ in range(domain.MAX_ATTEMPTS):
        await _run()
    assert world.state(src).unprocessed == {"provider_unavailable": 1}
    tried = ["Saw error 42."] * domain.MAX_ATTEMPTS
    assert [request.content for request, _ in world.upserts] == tried
    assert world.derived == [] and world.names().count("texts") == domain.MAX_ATTEMPTS
    assert domain.behind(world.records.get((ORG, NS, "kb://a")), 1, world.wanted(src))
    assert await world.pending_of(src, NS, limit=10) == ["kb://a"]


async def test_lap_end_catches_items_written_under_the_old_profile(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://b")
    real_catch_up = world.catch_up

    async def catch_up(
        src: KnowledgeSource, uris: Sequence[str], *a: Any, **kw: Any
    ) -> item_links_write.CaughtUp:
        n = await real_catch_up(src, uris, *a, **kw)
        if uris == ["kb://a", "kb://b"]:
            # A sync that started before the apply writes `a` again under the old profile.
            world.record(src, "kb://a", {"links": "old"})
        return n

    monkeypatch.setattr(item_links_write, "catch_up", catch_up)
    await _run()
    st = world.state(src)
    assert (st.phase, st.retry, st.swept) == (Phase.BACKFILL, ["kb://a"], True)
    assert world.names().count("behind_uris") == 1
    # It reads the records the page's derives just wrote, so it reads sequentially.
    assert world.sequential["behind_uris"] == {True}
    await _run()
    assert world.derived[-1] == ["kb://a"] and world.state(src).phase is Phase.IDLE
    assert world.names().count("behind_uris") == 1  # once a lap


async def test_a_lap_ends_however_many_items_stay_behind(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Items whose derive fails at every wave, more than the failure entries and one
    end-of-lap read hold, each count once, and the lap ends: those past the entries are
    left to the end-of-lap reads, which try each once more."""
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2_000)
    src = _src()
    world.source(src, PLAIN, 1)
    uris = [f"kb://{i:05d}" for i in range(domain.FAILURES_KEPT + 500)]
    for uri in uris:
        world.doc(src, uri)
        world.fails[uri] = ValueError("a text this step cannot read")
    _no_alias_work(world)
    for _ in range(domain.MAX_ATTEMPTS):
        await _run()
    st = world.state(src)
    assert (st.phase, st.unprocessed) == (Phase.IDLE, {"ValueError": len(uris)})
    assert world.names().count("behind_uris") == 2
    kept = set(uris[: domain.FAILURES_KEPT])
    tries = Counter(u for wave in world.derived if len(wave) == 1 for u in wave)
    assert tries == {u: domain.MAX_ATTEMPTS if u in kept else 2 for u in uris}


async def test_a_gate_closed_during_the_lap_end_check_keeps_the_lap_open(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gate that reads closed once the pass began, such as on a failed fleet read,
    derives none of the items the lap's end read found: they stay to try again, and the
    lap ends only once they were derived."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://b")
    _no_alias_work(world)
    real_catch_up = world.catch_up

    async def catch_up(
        src: KnowledgeSource, uris: Sequence[str], *a: Any, **kw: Any
    ) -> item_links_write.CaughtUp:
        n = await real_catch_up(src, uris, *a, **kw)
        if uris == ["kb://a", "kb://b"]:
            # A sync that started before the apply writes `a` again under the old profile.
            world.record(src, "kb://a", {"links": "old"})
        return n

    monkeypatch.setattr(item_links_write, "catch_up", catch_up)
    await _run()
    assert world.state(src).retry == ["kb://a"]
    # The pass reads the gate open, and the end check's page reads it closed.
    monkeypatch.setattr(item_links_write, "links_open", lambda: _const(True))
    world.links_on = False
    result, _ = await _run()
    st = world.state(src)
    assert (st.phase, st.retry, st.failures) == (Phase.BACKFILL, ["kb://a"], {})
    assert result.counted.busy == 1
    world.links_on = True
    await _run()
    assert world.derived[-1] == ["kb://a"] and world.state(src).phase is Phase.IDLE


async def test_cancel_stops_the_lap_and_resume_finishes_it(world: _World) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(3):
        world.doc(src, f"kb://{i}")
    _no_alias_work(world)
    world.busy.add("kb://2")  # the lap is not done after one pass
    await _run()
    st = world.state(src)
    key, control_key = item_derive_keys(src)
    world.states[(ORG, NS, control_key)] = {
        "source_id": src.source_id,
        "action": "cancel",
        "profile_version": st.profile_version,
        "by": "user:ada",
        "at": world.clock.t + 1,
    }
    world.busy.clear()
    world.derived.clear()
    await _run()
    await _run()
    assert world.derived == []
    world.states[(ORG, NS, control_key)] = {
        "source_id": src.source_id,
        "action": "resume",
        "profile_version": st.profile_version,
        "by": "user:ada",
        "at": world.clock.t + 2,
    }
    await _run()
    assert world.derived == [["kb://2"]] and world.state(src).phase is Phase.IDLE


async def test_a_later_builds_lap_is_left_to_the_build_that_started_it(world: _World) -> None:
    """A lap that targets a class this build does not apply reads no key and is never
    ended here, so this build's walk passes over no item behind on that class alone; its
    state stays as that build wrote it."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.settled(src)
    _no_alias_work(world)
    lap = world.state(src)
    lap.start(Phase.CATCH_UP, 1, {**world.wanted(src), "later": "f1"}, 1.0)
    key, _control = item_derive_keys(src)
    world.states[(ORG, NS, key)] = lap.stored()
    world.statements.clear()
    await _run()
    await _run()
    assert world.state(src) == lap and world.derived == []
    assert not {"page_keys", "behind_uris", "live_count", "read_keyed"} & set(world.names())


async def test_every_item_is_derived_again_once_every_replica_derives_from_served_text(
    world: _World,
) -> None:
    """A defect: an item an earlier build derived from the stored text, hidden passages
    in, keeps what it took from a passage until it is written again. Before every replica
    derives from the text a read serves, no lap starts and nothing is derived; once the
    gate opens, a catch-up lap derives every item whose record holds no `text` part, and
    the lap ends with each record holding it."""
    src = _src()
    world.source(src, PLAIN, 1)
    for i in range(3):
        world.doc(src, f"kb://{i}")
    world.settled(src)
    _no_alias_work(world)
    await _run()
    assert world.derived == [] and world.state(src).phase is Phase.IDLE
    world.served_on = True
    result, _ = await _run()
    assert world.derived == [["kb://0", "kb://1", "kb://2"]]
    assert result.counted.derived == 3 and result.counted.key_texts_read == 0
    st = world.state(src)
    assert (st.phase, st.done, st.total) == (Phase.IDLE, 3, 3)
    assert digest_parts(st.target_digest)[TEXT_CLASS] == SERVED_TEXT
    assert {digest_parts(r.profile_digest).get(TEXT_CLASS) for r in world.records.values()} == {
        SERVED_TEXT
    }
    world.derived.clear()
    await _run()
    assert world.derived == []


async def test_a_served_text_lap_is_left_to_a_process_that_reads_the_gate_open(
    world: _World,
) -> None:
    """A process whose answer still reads the gate closed, for up to the fleet cache's
    lag, compares no `text` part: it takes no page of a lap that targets one, so it passes
    over no item behind on that part alone, and it starts no lap of its own."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.settled(src)
    _no_alias_work(world)
    world.served_on = True
    lap = world.state(src)
    lap.start(Phase.CATCH_UP, 1, world.wanted(src), 1.0)
    key, _control = item_derive_keys(src)
    world.states[(ORG, NS, key)] = lap.stored()
    world.served_on = False
    world.statements.clear()
    await _run()
    assert world.state(src) == lap and world.derived == []
    assert not {"page_keys", "behind_uris", "live_count"} & set(world.names())


async def test_an_item_derived_from_the_stored_text_after_the_lap_is_derived_again(
    world: _World,
) -> None:
    """A rollback below the gate: the earlier build derives an item from the stored text
    after the source's lap ended, so its record holds no `text` part while the lap's
    target holds it, and no lap starts. The check, at most once an hour, reads the record
    versions written since its last read, finds the item behind and starts a catch-up
    lap that derives it. An item the lap gave up on is read and passed over, so no lap
    starts at every check; before the gate no check runs."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://b")
    world.settled(src)
    _no_alias_work(world)
    await _run()
    assert "unstamped_records" not in world.names()  # the gate reads closed
    world.served_on = True
    world.settled(src)
    world.statements.clear()
    await _run()
    assert world.derived == [] and "unstamped_records" in world.names()
    assert world.sequential["unstamped_records"] == {True}
    assert not {"keys_at", "page_keys", "behind_uris", "live_count"} & set(world.names())
    checked = world.state(src)
    assert checked.text_checked_at == world.clock.t
    assert (checked.text_checked_to, checked.text_checked_uri) == (_less_margin(world), "")
    earlier = {c: d for c, d in world.wanted(src).items() if c != TEXT_CLASS}
    world.record(src, "kb://b", earlier)  # the earlier build's derive
    world.statements.clear()
    await _run()  # within the hour
    assert world.derived == [] and "unstamped_records" not in world.names()
    world.clock.advance(REPAIR_EVERY_S)
    await _run()
    assert world.derived == [["kb://b"]]
    assert {digest_parts(r.profile_digest)[TEXT_CLASS] for r in world.records.values()} == {
        SERVED_TEXT
    }
    assert world.state(src).phase is Phase.IDLE
    # an item the lap gave up on keeps a record without the part
    gave_up = world.state(src)
    gave_up.failures = {"kb://a@1": domain.MAX_ATTEMPTS}
    key, _control = item_derive_keys(src)
    world.states[(ORG, NS, key)] = gave_up.stored()
    world.record(src, "kb://a", earlier)
    world.derived.clear()
    world.clock.advance(REPAIR_EVERY_S)
    world.statements.clear()
    await _run()
    assert world.derived == [] and {"unstamped_records", "records"} <= set(world.names())
    assert world.state(src).phase is Phase.IDLE


def _less_margin(world: _World) -> int:
    return int(world.clock.t * 1_000_000_000) - domain.TEXT_CHECK_MARGIN_S * 1_000_000_000


async def test_an_item_derived_from_the_stored_text_while_the_lap_waited_in_its_end_check(
    world: _World,
) -> None:
    """A defect: a rollback closes the gate while a lap is in its end check, past the
    address it read to, so the lap waits, as no build takes a page of it. The earlier
    build derives an item before that address from the stored text; the gate reopens and
    the end check, reading past that address, ends the lap. A check that reads from the
    lap's end less an hour never finds the item when the lap waited longer; one that
    reads from its start does."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://b")
    world.served_on = True
    world.settled(src)
    _no_alias_work(world)
    lap = world.state(src)
    lap.start(Phase.CATCH_UP, 1, world.wanted(src), world.clock.t)
    lap.walked, lap.swept_to = True, "kb://b"
    key, _control = item_derive_keys(src)
    world.states[(ORG, NS, key)] = lap.stored()
    world.served_on = False  # a rollback: the lap waits
    earlier = world.wanted(src)  # no `text` part
    world.clock.advance(60)
    world.record(src, "kb://a", earlier)  # the earlier build's derive
    await _run()
    assert world.derived == [] and world.state(src).phase is Phase.CATCH_UP
    world.clock.advance(2 * REPAIR_EVERY_S)
    world.served_on = True  # the gate reopens
    await _run()
    assert world.derived == [] and world.state(src).phase is Phase.IDLE  # the end check
    await _run()
    assert world.derived == [["kb://a"]]
    assert world.state(src).phase is Phase.IDLE
    assert digest_parts(world.records[(ORG, NS, "kb://a")].profile_digest)[TEXT_CLASS] == (
        SERVED_TEXT
    )


async def test_a_full_page_of_replaced_versions_starts_no_lap_and_the_next_pass_reads_on(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read with no FINAL finds the record versions a lap's derives replaced: a full
    page of them starts no lap, and the next pass reads past its last (version, address),
    so an item behind later in the read is found; versions one wave wrote alike are each
    read once."""
    monkeypatch.setattr(item_derive, "TEXT_CHECK_ITEMS", 2)
    src = _src()
    world.source(src, PLAIN, 1)
    for uri in ("kb://a", "kb://b", "kb://c", "kb://d"):
        world.doc(src, uri)
    world.served_on = True
    world.settled(src)
    _no_alias_work(world)
    at = int(world.clock.t * 1_000_000_000) - 10
    world.replaced = [(ORG, NS, u, at) for u in ("kb://a", "kb://b", "kb://c")]
    earlier = {c: d for c, d in world.wanted(src).items() if c != TEXT_CLASS}
    world.record(src, "kb://d", earlier)
    await _run()
    assert world.derived == []
    st = world.state(src)
    assert (st.text_checked_to, st.text_checked_uri) == (at, "kb://b")
    assert st.text_checked_at == 0.0  # the check goes on at the next pass
    await _run()
    assert world.derived == [["kb://d"]]


async def test_a_failed_served_text_check_waits_its_hour_and_the_repair_runs(
    world: _World,
) -> None:
    """A defect: a check that fails, at its deadline on a large namespace, files no state,
    so it runs again at every pass and the repair of pending records never runs."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.served_on = True
    world.settled(src)
    _no_alias_work(world)
    world.check_error = TimeoutError("past its deadline")
    result, _ = await _run()
    assert result.failed == 0 and "max_version" in world.names()
    st = world.state(src)
    assert (st.text_checked_at, st.text_checked_to) == (world.clock.t, 0)
    world.check_error = None
    world.statements.clear()
    await _run()
    assert "unstamped_records" not in world.names()
    world.clock.advance(REPAIR_EVERY_S)
    await _run()
    assert world.state(src).text_checked_to == _less_margin(world)


async def test_a_cancel_answers_the_counts_only_of_a_source_shown_to_its_namespace(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def read(src: KnowledgeSource) -> StoredProfile:
        return world.profiles[src.source_id]

    monkeypatch.setattr(source_profile, "read", read)
    drive = KnowledgeSource(
        ORG, NS, "drive", "gdrive", "id-drive", access=MIRRORED_ACCESS, mirror=MIRROR
    )
    answers = {}
    for src in (_src(), drive):
        world.source(src, PLAIN, 2)
        lap = DeriveState(src.source_id, profile_version=2, done=5, total=9)
        lap.start(Phase.BACKFILL, 2, world.wanted(src), 1.0)
        lap.done, lap.total = 5, 9
        key, _control = item_derive_keys(src)
        world.states[(ORG, home(src)[0], key)] = lap.stored()
        answers[src.name] = await item_derive.set_derivation(src, "cancel")
    assert {n: (a.state, a.done, a.total) for n, a in answers.items()} == {
        "docs": ("cancelled", 5, 9),
        "drive": ("cancelled", 0, 0),
    }
    _key, control_key = item_derive_keys(drive)
    assert world.states[(ORG, MIRROR, control_key)]["source_id"] == drive.source_id


async def test_a_cancel_or_resume_is_refused_while_the_kind_gate_cannot_be_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def read(src: KnowledgeSource) -> StoredProfile:
        return world.profiles[src.source_id]

    async def unread(kind: str) -> None:
        return None

    monkeypatch.setattr(source_profile, "read", read)
    monkeypatch.setattr(source_profile, "kind_gate", unread)
    src = _src()
    world.source(src, PLAIN, 2)
    lap = DeriveState(src.source_id, profile_version=2)
    lap.start(Phase.BACKFILL, 2, world.wanted(src), 1.0)
    key, control_key = item_derive_keys(src)
    world.states[(ORG, NS, key)] = lap.stored()
    for action in ("cancel", "resume"):
        with pytest.raises(OverloadedError) as e:
            await item_derive.set_derivation(src, action)
        assert e.value.extra["reason"] == "rollout_incomplete"
    assert (ORG, NS, control_key) not in world.states


# -- the repair of an idle source


async def test_repair_reads_pending_records_not_documents(world: _World) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://b")
    world.settled(src)
    _no_alias_work(world)
    world.doc(src, "kb://c")  # a write moved the top: its wave failed
    world.record(src, "kb://c", world.wanted(src), state="pending")
    world.statements.clear()
    await _run()
    assert "max_version" in world.names() and "pending_records" in world.names()
    assert world.sequential["max_version"] == world.sequential["pending_records"] == {True}
    assert not {"page_keys", "texts", "behind_uris", "live_count"} & set(world.names())
    assert world.state(src).retry == ["kb://c"]
    await _run()
    assert world.derived == [["kb://c"]]
    assert world.records[(ORG, NS, "kb://c")].state == "current"


async def test_the_repair_after_a_lap_retracts_an_item_deleted_with_its_retract_failed(
    world: _World,
) -> None:
    """A lap reads live items alone, so a deleted item whose retract failed keeps its
    pending record past the lap's end: the first repair after the lap reads it, and the
    item is retracted."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://gone")
    world.record(src, "kb://gone", world.wanted(src), state="pending")
    world.delete(src, "kb://gone")
    _no_alias_work(world)
    await _run()
    assert world.state(src).phase is Phase.IDLE and world.derived == [["kb://a"]]
    await _run()
    assert world.state(src).retry == ["kb://gone"]
    await _run()
    assert world.derived[1:] == [["kb://gone"]]
    assert world.records[(ORG, NS, "kb://gone")].state == "retracted"


async def test_repair_retracts_a_deleted_item_left_pending(world: _World) -> None:
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a")
    world.doc(src, "kb://gone")
    world.settled(src)
    _no_alias_work(world)
    world.record(src, "kb://gone", world.wanted(src), state="pending")
    world.delete(src, "kb://gone")
    await _run()
    st = world.state(src)
    assert st.retry == ["kb://gone"] and st.done_at == world._top(ORG, NS)
    await _run()
    assert world.derived == [["kb://gone"]]
    assert world.records[(ORG, NS, "kb://gone")].state == "retracted"
    # The repair read every pending record: the next reads none until the version moves.
    key, _ = item_derive_keys(src)
    world.states[(ORG, NS, key)]["checked_at"] = 0.0
    world.statements.clear()
    await _run()
    assert "max_version" in world.names() and "pending_records" not in world.names()


async def test_an_idle_source_counts_an_item_past_its_failure_entries_no_more(
    world: _World,
) -> None:
    """An item the lap counted once its failure entries were full keeps its pending
    record: each repair that finds it tries it again and counts it no more. The entries
    are those of deleted items the lap gave up on, whose records still read pending."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://x")
    world.settled(src)
    _no_alias_work(world)
    world.record(src, "kb://x", world.wanted(src), state="pending")
    world.fails["kb://x"] = ValueError("a text this step cannot read")
    given_up = [f"kb://gone-{i:04d}" for i in range(domain.FAILURES_KEPT)]
    for uri in given_up:
        world.record(src, uri, world.wanted(src), state="pending")
    key, _ = item_derive_keys(src)
    counted = {"ValueError": domain.FAILURES_KEPT + 1}
    world.states[(ORG, NS, key)] |= {
        "failures": {f"{u}@0": domain.MAX_ATTEMPTS for u in given_up},
        "unprocessed": counted,
    }
    for _ in range(2):
        world.tops[(ORG, NS)] = world._top(ORG, NS) + 1  # a write moves the version
        for _ in range(2):  # a page of the records given up on, then the one behind them
            world.states[(ORG, NS, key)]["checked_at"] = 0.0
            await _run()  # a repair reads a page
            await _run()  # and tries again what it found
    assert world.derived == [["kb://x"]] * 2
    st = world.state(src)
    assert st.unprocessed == counted and len(st.failures) == domain.FAILURES_KEPT


async def test_a_repair_drops_the_failed_passes_no_derive_waits_on(world: _World) -> None:
    """An item the lap gave up on that a later write derived keeps no failed pass: the
    repair's read of the pending records does not find it, so its entry goes, and the
    entries of the items it finds stay."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a", revision=2)  # written again since the lap gave up on it
    world.doc(src, "kb://b")
    world.settled(src)
    _no_alias_work(world)
    world.record(src, "kb://b", world.wanted(src), state="pending")
    key, _ = item_derive_keys(src)
    world.states[(ORG, NS, key)] |= {
        "failures": {"kb://a@1": domain.MAX_ATTEMPTS, "kb://b@1": domain.MAX_ATTEMPTS},
        "unprocessed": {"ValueError": 2},
    }
    world.tops[(ORG, NS)] = world._top(ORG, NS) + 1  # the write moved the version
    await _run()
    st = world.state(src)
    assert (st.retry, st.failures) == (["kb://b"], {"kb://b@1": domain.MAX_ATTEMPTS})
    await _run()
    assert world.derived == [] and world.state(src).unprocessed == {"ValueError": 2}


async def test_a_retried_address_drops_its_failed_passes_at_other_revisions(
    world: _World,
) -> None:
    """An address tried again keeps only the failed passes of its live revision: a write
    that moved it since derived it."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://a", revision=3)
    world.settled(src)
    _no_alias_work(world)
    world.record(src, "kb://a", world.wanted(src), state="pending")
    key, _ = item_derive_keys(src)
    world.states[(ORG, NS, key)] |= {
        "failures": {"kb://a@1": domain.MAX_ATTEMPTS, "kb://a@2": 1, "kb://z@1": 1},
        "retry": ["kb://a"],
    }
    await _run()
    assert world.derived == [["kb://a"]]
    assert world.state(src).failures == {"kb://z@1": 1}


async def test_the_repair_pages_past_records_given_up_on_then_rests(world: _World) -> None:
    """A repair reads a page of pending records a check, past the last page, so records
    the lap gave up on never hide those behind them; once a page comes back short it
    reads none until a document changes."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://z")
    world.settled(src)
    _no_alias_work(world)
    world.record(src, "kb://z", world.wanted(src), state="pending")
    given_up = [f"kb://gone-{i:04d}" for i in range(domain.RETRY_KEPT)]
    for uri in given_up:
        world.record(src, uri, world.wanted(src), state="pending")
    key, _ = item_derive_keys(src)
    world.states[(ORG, NS, key)]["failures"] = {f"{u}@0": domain.MAX_ATTEMPTS for u in given_up}
    world.tops[(ORG, NS)] = world._top(ORG, NS) + 1  # their deletes moved the version
    for _ in range(2):
        world.states[(ORG, NS, key)]["checked_at"] = 0.0
        await _run()  # a repair reads a page
        await _run()  # and tries again what it found
    assert world.derived == [["kb://z"]]
    assert world.records[(ORG, NS, "kb://z")].state == "current"
    world.states[(ORG, NS, key)]["checked_at"] = 0.0
    world.statements.clear()
    await _run()
    assert "max_version" in world.names() and "pending_records" not in world.names()


# -- mirrored sources and the pass's attribution


async def test_mirrored_failure_is_sync_failed_only(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    src = KnowledgeSource(ORG, NS, "drive", "gdrive", "id-drive", access=MIRRORED_ACCESS)
    world.source(src, PLAIN, 1)
    world.doc(src, "gdrive:1", namespace=MIRROR)
    world.page_error = RuntimeError("secret folder name")
    result, _ = await _run()
    assert result.private_work and result.errors == [f"{ORG}/{NS}/drive: SYNC_FAILED"]
    assert "secret folder name" not in caplog.text
    assert result.counted.sources == 0


async def test_query_tag_is_the_worker(world: _World) -> None:
    src = _src()
    world.source(src, KEYED, 2)
    world.doc(src, "kb://a", "error 42")
    await worker.run_pass()
    assert world.tags and set(world.tags) == {f"worker.{WORKER}"}


# -- the alias catch-up of items no source wrote


async def test_alias_catch_up_writes_missing_aliases_once(world: _World) -> None:
    src = _src(namespace="ns3")
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://synced", namespace="ns3")  # a copy the source's lap walks
    world.settled(src)
    pushed: dict[str, Any] = {"actor": "user:ada", "tags": ["guide"], "namespace": "ns3"}
    world.doc(src, "kb://p1", **pushed)
    world.doc(src, "kb://p2", **pushed)
    world.doc(src, "kb://p3", **pushed)
    world.aliases.add((ORG, "ns3", "kb://p3"))
    result, _ = await _run()
    assert world.waves == [("ns3", ["kb://p1", "kb://p2"])]
    assert world.wave_orgs == [ORG]  # its statements carry the org's quota key
    assert result.counted.aliases_written == 2
    assert world.states[(ORG, "ns3", DERIVE_ALIASES_KEY)] == {"cursor": "", "done": True}
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["done"] is True
    world.statements.clear()
    await _run()
    assert not [n for n in world.names() if n.startswith("page_all_keys")]
    assert "next_namespace" not in world.names()


async def test_alias_catch_up_holds_its_cursor_before_a_busy_wave(world: _World) -> None:
    src = _src()
    for i in range(3):
        world.doc(src, f"kb://p{i}", actor="user:ada", tags=[], namespace="ns3")
    world.busy.add("kb://p0")
    await _run()
    assert world.states[(ORG, "ns3", DERIVE_ALIASES_KEY)] == {"cursor": "", "done": False}
    world.busy.clear()
    await _run()
    assert world.waves[-1] == ("ns3", ["kb://p0", "kb://p1", "kb://p2"])
    assert world.states[(ORG, "ns3", DERIVE_ALIASES_KEY)]["done"] is True


async def test_an_alias_wave_past_its_deadline_at_every_pass_holds_no_namespace(
    world: _World,
) -> None:
    """A wave that fails past its statement deadline does not say which item failed: its
    items run again one a wave, the failing one is passed over with its record pending,
    and the namespace is done. The repair tries that item again an hour later and goes
    past it too."""
    src = _src()
    for i in range(3):
        world.doc(src, f"kb://p{i}", actor="user:ada", tags=[], namespace="ns3")
    world.fails["kb://p1"] = BackendTimeoutError("read past its deadline")
    result, _ = await _run()
    assert world.waves == [
        ("ns3", ["kb://p0", "kb://p1", "kb://p2"]),
        ("ns3", ["kb://p0"]),
        ("ns3", ["kb://p1"]),
        ("ns3", ["kb://p2"]),
    ]
    assert result.failed == 0 and result.counted.aliases_written == 2
    assert world.states[(ORG, "ns3", DERIVE_ALIASES_KEY)] == {"cursor": "", "done": True}
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["done"] is True
    assert world.records[(ORG, "ns3", "kb://p1")].state == "pending"
    world.waves.clear()
    world.states[(ORG, "", DERIVE_ALIASES_KEY)]["checked_at"] = 0.0
    result, _ = await _run()
    assert world.waves == [("ns3", ["kb://p1"])] and result.failed == 0
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["repair_from"] == ""


async def test_an_alias_repair_cut_short_files_its_address_under_its_namespace(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repair a held claim stops files the last address it reached on a row under the
    namespace it stopped in, which that namespace's erasure deletes, and only the
    namespace on the org's row, which is under none: the next check reads that namespace
    past that address, and one that read to the last record starts the next from the
    first."""
    src = _src()
    world.doc(src, "kb://z", actor="user:ada", tags=[], namespace="ns3")
    world.record(src, "kb://z", {}, state="pending", namespace="ns3", source_name="")
    world.states[(ORG, "", DERIVE_ALIASES_KEY)] = {"done": True, "checked_at": 0.0}
    stale = [("ns3", f"kb://s{i:04d}") for i in range(KEYS_PER_READ)]
    found = sorted([("ns2", "kb://a"), *stale, ("ns3", "kb://z")])
    reads: list[tuple[str, str]] = []

    async def pending(org: str, *, after: tuple[str, str], n: int) -> list[tuple[str, str]]:
        reads.append(after)
        return [p for p in found if p > after][:n]

    monkeypatch.setattr(derive_store, "pending_unsourced", pending)
    world.busy.add("kb://z")
    await _run()
    assert reads == [("", ""), found[KEYS_PER_READ - 1]] and world.waves == [("ns3", ["kb://z"])]
    org_row = world.states[(ORG, "", DERIVE_ALIASES_KEY)]
    assert org_row["repair_from"] == "ns3" and "kb://" not in json.dumps(org_row)
    assert world.states[(ORG, "ns3", DERIVE_ALIAS_REPAIR_KEY)] == {"after": stale[-1][1]}
    world.busy.clear()
    org_row["checked_at"] = 0.0
    await _run()
    assert reads[2:] == [stale[-1]] and world.waves[1:] == [("ns3", ["kb://z"])]
    assert world.records[(ORG, "ns3", "kb://z")].state == "current"
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["repair_from"] == ""


async def test_an_alias_repair_the_time_cuts_after_a_full_page_files_where_it_stopped(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repair the time cuts after a full page files the page's last address under its
    namespace and only the namespace on the org's row: the next check reads past it."""
    src = _src()
    world.doc(src, "kb://p", actor="user:ada", tags=[], namespace="ns3")
    world.states[(ORG, "", DERIVE_ALIASES_KEY)] = {"done": True, "checked_at": 0.0}
    found = [("ns3", f"kb://s{i:04d}") for i in range(KEYS_PER_READ + 1)]
    reads: list[tuple[str, str]] = []

    async def pending(org: str, *, after: tuple[str, str], n: int) -> list[tuple[str, str]]:
        reads.append(after)
        return [p for p in found if p > after][:n]

    monkeypatch.setattr(derive_store, "pending_unsourced", pending)
    monkeypatch.setattr(item_derive, "_spent", lambda stop_at: bool(reads))
    await _run()
    org_row = world.states[(ORG, "", DERIVE_ALIASES_KEY)]
    assert reads == [("", "")] and org_row["repair_from"] == "ns3"
    assert "kb://" not in json.dumps(org_row)
    assert world.states[(ORG, "ns3", DERIVE_ALIAS_REPAIR_KEY)] == {"after": "kb://s1999"}
    monkeypatch.setattr(item_derive, "_spent", lambda stop_at: False)
    org_row["checked_at"] = 0.0
    await _run()
    assert reads[1:] == [found[KEYS_PER_READ - 1]]
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["repair_from"] == ""


async def test_items_whose_alias_fails_past_a_checks_time_never_hold_the_next_check(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace whose pending items fail their waves at every check, more than a
    check's time can try: the next check reads past the last item the one before tried,
    so it reaches the namespace after it."""
    src = _src()
    failing = [f"kb://f{i}" for i in range(3)]
    for uri in failing:
        world.doc(src, uri, actor="user:ada", tags=[], namespace="ns3")
        world.record(src, uri, {}, state="pending", namespace="ns3", source_name="")
        world.fails[uri] = ValueError("a text no wave reads")
    world.doc(src, "kb://q", actor="user:ada", tags=[], namespace="ns4")
    world.record(src, "kb://q", {}, state="pending", namespace="ns4", source_name="")
    world.states[(ORG, "", DERIVE_ALIASES_KEY)] = {"done": True, "checked_at": 0.0}
    # A check's time runs out after three waves.
    monkeypatch.setattr(item_derive, "_spent", lambda stop_at: len(world.waves) >= 3)
    await _run()
    assert world.waves == [("ns3", failing), ("ns3", ["kb://f0"]), ("ns3", ["kb://f1"])]
    assert world.states[(ORG, "ns3", DERIVE_ALIAS_REPAIR_KEY)] == {"after": "kb://f1"}
    world.waves.clear()
    world.states[(ORG, "", DERIVE_ALIASES_KEY)]["checked_at"] = 0.0
    await _run()
    assert world.waves == [("ns3", ["kb://f2"]), ("ns4", ["kb://q"])]
    assert world.records[(ORG, "ns4", "kb://q")].state == "current"
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["repair_from"] == ""


async def test_alias_repair_reads_pending_unsourced_records(world: _World) -> None:
    src = _src()
    world.doc(src, "kb://p1", actor="user:ada", tags=[], namespace="ns3")
    world.record(src, "kb://p1", {}, state="pending", namespace="ns3", source_name="")
    world.states[(ORG, "", DERIVE_ALIASES_KEY)] = {"done": True, "checked_at": 0.0}
    result, _ = await _run()
    assert world.waves == [("ns3", ["kb://p1"])] and world.wave_orgs == [ORG]
    assert world.records[(ORG, "ns3", "kb://p1")].state == "current"
    assert result.counted.aliases_written == 1
    assert not [n for n in world.names() if n.startswith("page_all_keys")]
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["checked_at"] > 0


async def test_stale_pending_row_is_dropped_by_the_keyed_check(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _src()
    world.doc(src, "kb://p1", actor="user:ada", tags=[], namespace="ns3")
    world.record(src, "kb://p1", {}, namespace="ns3", source_name="")  # current
    world.states[(ORG, "", DERIVE_ALIASES_KEY)] = {"done": True, "checked_at": 0.0}

    async def stale(org: str, **_: Any) -> list[tuple[str, str]]:
        return [("ns3", "kb://p1")]  # an older pending version in another part

    monkeypatch.setattr(derive_store, "pending_unsourced", stale)
    await _run()
    assert world.waves == []


async def test_alias_catch_up_resumes_where_its_namespace_rows_stand(world: _World) -> None:
    """The pass's state read holds an org's own alias row alone: an org under way reads
    where it stands from its namespace rows, so one whose org row is missing walks no
    namespace again."""
    src = _src()
    for ns in ("ns1", "ns2", "ns3"):
        for i in range(3):
            world.doc(src, f"kb://{ns}-{i}", actor="user:ada", tags=[], namespace=ns)
    world.states[(ORG, "ns1", DERIVE_ALIASES_KEY)] = {"cursor": "", "done": True}
    world.states[(ORG, "ns2", DERIVE_ALIASES_KEY)] = {"cursor": "kb://ns2-0", "done": False}
    await _run()
    assert world.waves == [
        ("ns2", ["kb://ns2-1", "kb://ns2-2"]),
        ("ns3", ["kb://ns3-0", "kb://ns3-1", "kb://ns3-2"]),
    ]
    assert "page_all_keys:ns1" not in world.names()
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["done"] is True


async def test_alias_catch_up_skips_a_deactivated_namespace(world: _World) -> None:
    src = _src()
    world.doc(src, "kb://p1", actor="user:ada", tags=[], namespace="ns3")
    world.record(src, "kb://p1", {}, state="pending", namespace="ns3", source_name="")
    world.doc(src, "kb://q1", actor="user:ada", tags=[], namespace="ns4")
    world.inactive.add((ORG, "ns3"))
    await _run()
    assert world.waves == [("ns4", ["kb://q1"])]
    assert "page_all_keys:ns3" not in world.names()
    assert world.records[(ORG, "ns3", "kb://p1")].state == "pending"


async def test_alias_catch_up_leaves_a_namespace_deactivated_while_under_way(
    world: _World,
) -> None:
    src = _src()
    world.doc(src, "kb://p1", actor="user:ada", tags=[], namespace="ns3")
    world.doc(src, "kb://q1", actor="user:ada", tags=[], namespace="ns4")
    world.busy.add("kb://p1")  # the walk stops inside ns3
    await _run()
    assert world.states[(ORG, "ns3", DERIVE_ALIASES_KEY)] == {"cursor": "", "done": False}
    world.inactive.add((ORG, "ns3"))
    world.busy.clear()
    world.waves.clear()
    world.statements.clear()
    await _run()
    assert world.waves == [("ns4", ["kb://q1"])]
    assert "page_all_keys:ns3" not in world.names()


async def test_alias_catch_up_derives_a_copy_no_lap_walks(world: _World) -> None:
    """A worker source's copy is written by the sync's actor under its source tag, and
    no lap walks it: the catch-up's wave derives it, which writes its alias. A copy of a
    source whose lap the pass runs is that lap's."""
    src = _src()
    world.source(src, PLAIN, 1)
    world.doc(src, "kb://synced")
    world.settled(src)
    uploads = KnowledgeSource(ORG, NS, "uploads", "mcp", "id-uploads")
    world.source(uploads, PLAIN, 1)
    world.doc(uploads, "kb://uploaded")
    world.doc(src, "kb://pushed", actor="user:ada", tags=["guide"])
    await _run()
    assert world.waves == [(NS, ["kb://pushed", "kb://uploaded"])]


async def test_alias_repair_pages_past_stale_records(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read of pending records full of versions another part already replaced moves
    past them in the same check, so the record behind them is caught up."""
    src = _src()
    world.doc(src, "kb://z", actor="user:ada", tags=[], namespace="ns3")
    world.record(src, "kb://z", {}, state="pending", namespace="ns3", source_name="")
    world.states[(ORG, "", DERIVE_ALIASES_KEY)] = {"done": True, "checked_at": 0.0}
    found = sorted([("ns3", f"kb://s{i:04d}") for i in range(KEYS_PER_READ)] + [("ns3", "kb://z")])
    reads: list[tuple[str, str]] = []

    async def pending(org: str, *, after: tuple[str, str], n: int) -> list[tuple[str, str]]:
        reads.append(after)
        return [p for p in found if p > after][:n]

    monkeypatch.setattr(derive_store, "pending_unsourced", pending)
    await _run()
    assert world.waves == [("ns3", ["kb://z"])]
    assert reads == [("", ""), found[KEYS_PER_READ - 1]]


async def test_a_failed_alias_repair_waits_the_hour_and_the_walk_goes_on(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _src()
    world.doc(src, "kb://p1", actor="user:ada", tags=[], namespace="ns3")

    async def timed_out(org: str, **_: Any) -> list[tuple[str, str]]:
        raise RuntimeError("the read timed out")

    monkeypatch.setattr(derive_store, "pending_unsourced", timed_out)
    result, _ = await _run()
    assert result.failed == 1 and world.waves == []
    assert world.states[(ORG, "", DERIVE_ALIASES_KEY)]["checked_at"] > 0
    result, _ = await _run()
    assert result.failed == 0 and world.waves == [("ns3", ["kb://p1"])]


async def test_alias_repair_cut_short_waits_for_the_hour(world: _World) -> None:
    src = _src()
    world.doc(src, "kb://p1", actor="user:ada", tags=[], namespace="ns3")
    world.record(src, "kb://p1", {}, state="pending", namespace="ns3", source_name="")
    world.states[(ORG, "", DERIVE_ALIASES_KEY)] = {"done": True, "checked_at": 0.0}
    world.busy.add("kb://p1")  # a writer holds its claim: its write takes the item up
    await _run()
    checked = world.states[(ORG, "", DERIVE_ALIASES_KEY)]["checked_at"]
    assert checked > 0 and world.names().count("pending_unsourced") == 1
    world.statements.clear()
    world.states[(ORG, "", DERIVE_ALIASES_KEY)]["checked_at"] = checked - REPAIR_EVERY_S + 60
    await _run()
    assert "pending_unsourced" not in world.names()
