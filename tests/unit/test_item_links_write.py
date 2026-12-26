"""`server.knowledge.app.item_links_write`: explicit declarations, the document write's
derive, the alias-only route, retraction on deletion and on a source's removal, the
sync's catch-up, the governance pass over the sources removed in the last day and a move,
over an in-memory store that keeps every version as the tables do and answers the newest
version of each key, as the store's reads do."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.machines import ROLLOUT_INCOMPLETE
from server.code.app import memory_links
from server.code.app.index.pass_budget import PassBudget
from server.core import leases, rmt_carry
from server.core.ch import class_timeout_s, current_query_tag, query_tag
from server.core.errors import OverloadedError
from server.core.paths import MIGRATIONS_DIR
from server.knowledge.app import anchoring, item_links_write, source_governance
from server.knowledge.app import sources as source_ops
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.item_links_write import (
    EVERY_ASSERTER,
    SOURCE_ASSERTERS,
    assert_aliases,
    assert_links,
    carry_on_move,
    catch_up,
    on_wave,
    retract_source,
    unsourced,
)
from server.knowledge.app.item_links_write import links_open as gate_of_the_build
from server.knowledge.app.item_links_write import may_hold_rows as rows_of_the_build
from server.knowledge.app.item_links_write import served_open as served_text_of_the_build
from server.knowledge.app.source_governance import PassReads
from server.knowledge.domain.addresses import key
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.facets import LiveFacet
from server.knowledge.domain.item_links import (
    _SOURCE_KINDS,
    FAILED_ALONE,
    LINK_STORE_MIGRATION,
    LINK_WRITE_MIGRATION,
    SERVED_TEXT_MIGRATION,
    AliasAssertion,
    AliasReason,
    Authority,
    Basis,
    Contribution,
    Contributor,
    DeriveInput,
    ItemRef,
    LinkAssertion,
    LiveAlias,
    LiveRow,
    Writer,
    asserter_kind,
    owns,
)
from server.knowledge.domain.source_profile import STRIPPED_BY_KEY
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    REMOVAL_MARK,
    SYNC_WORKER_ACTOR,
    TURN_LEASE_TTL_S,
    KnowledgeSource,
    RemovalMark,
    removal_mark,
    turn_lease_name,
)
from server.knowledge.store import document_facets as facets_store
from server.knowledge.store import item_links as store
from server.knowledge.store import source_rules as source_rules_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.item_links import DerivationRecord
from server.settings import settings
from tests.fixtures.links.relation_seed_world import world

ORG, NS = "acme", "pub"
NOW = datetime(2026, 12, 1, 12, 0)
PERSON = Writer(actor="ada@example.com", source_class="user", user_id="ada@example.com")
SID = "0b6f3a52-9c1e-4d7a-8e21-5f4c3b2a1d09"


class Store:
    """Every version every insert wrote, by table, each insert in order, and the query tag
    each store call ran under; an insert into a table named in `fail` raises at the call
    `fail` counts down to."""

    def __init__(self) -> None:
        self.links: list[dict[str, Any]] = []
        self.aliases: list[dict[str, Any]] = []
        self.facets: list[dict[str, Any]] = []
        self.facet_reads = 0
        self.records: list[dict[str, Any]] = []
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.fail: dict[str, int] = {}
        # (namespace, source key, bound) of each read of pending items
        self.pending_reads: list[tuple[str, str, int]] = []
        self.tags: list[str] = []
        # the live profile rows of every source, and each read's (namespace, names)
        self.profiles: list[dict[str, Any]] = []
        self.profile_reads: list[tuple[str, list[str]]] = []
        # the id each (namespace, source name) is registered under, as the registry holds it
        self.registered: dict[tuple[str, str], str] = {}
        # the (namespace, source name) keys of each read of the registry by name
        self.kind_reads: list[list[tuple[str, str]]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Store:
        for name in (
            "live_owned",
            "live_aliases",
            "derivation_records",
            "retract_source_rows",
            "mark_source_pending",
            "pending_items",
            "holds_items",
            "insert_links",
            "insert_aliases",
            "insert_derivations",
        ):
            monkeypatch.setattr(store, name, self._tagged(getattr(self, name)))
        for name in ("live_facets", "insert_facets"):
            monkeypatch.setattr(facets_store, name, self._tagged(getattr(self, name)))
        monkeypatch.setattr(source_rules_store, "profile_rows", self.profile_rows)
        monkeypatch.setattr(item_links_write.sources_store, "source_kinds", self.source_kinds)
        return self

    def _tagged(self, call: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def tagged(*args: Any, **kwargs: Any) -> Any:
            self.tags.append(current_query_tag())
            return await call(*args, **kwargs)

        return tagged

    async def source_kinds(
        self, org: str, names: Sequence[tuple[str, str]], ids: Sequence[str], **_: Any
    ) -> list[tuple[str, str, str, str]]:
        self.kind_reads.append(list(names))
        return [
            (ns, n, self.registered[(ns, n)], "gdrive")
            for ns, n in names
            if (ns, n) in self.registered
        ]

    async def profile_rows(
        self, org: str, namespace: str, names: Sequence[str], kinds: Sequence[str], **_: Any
    ) -> list[dict[str, Any]]:
        self.profile_reads.append((namespace, sorted(names)))
        return [
            r
            for r in self.profiles
            if r["namespace"] == namespace and r["source_name"] in names and r["kind"] in kinds
        ]

    def _insert(self, table: str, into: list[dict[str, Any]], rows: list[dict[str, Any]]) -> None:
        if table in self.fail:
            self.fail[table] -= 1
            if self.fail[table] == 0:
                raise ConnectionError("store unavailable")
        self.calls.append((table, rows))
        into.extend(dict(r) for r in rows)

    async def insert_links(self, rows: list[dict[str, Any]], **_: Any) -> None:
        self._insert("links", self.links, rows)

    async def insert_aliases(self, rows: list[dict[str, Any]], **_: Any) -> None:
        self._insert("aliases", self.aliases, rows)

    async def insert_facets(self, rows: list[dict[str, Any]], **_: Any) -> None:
        self._insert("facets", self.facets, rows)

    async def insert_derivations(self, rows: list[dict[str, Any]], **_: Any) -> None:
        self._insert("records", self.records, rows)

    @staticmethod
    def _newest(rows: list[dict[str, Any]], key_of: Any) -> dict[Any, dict[str, Any]]:
        out: dict[Any, dict[str, Any]] = {}
        for r in rows:
            k = key_of(r)
            if k not in out or r["version"] >= out[k]["version"]:
                out[k] = r
        return out

    def newest_links(self) -> dict[Any, dict[str, Any]]:
        return self._newest(
            self.links,
            lambda r: (
                r["org"],
                r["namespace"],
                r["owner_uri"],
                r["asserter"],
                r["relation"],
                r["to_key"],
                r["from_key"],
            ),
        )

    def newest_aliases(self) -> dict[Any, dict[str, Any]]:
        return self._newest(
            self.aliases,
            lambda r: (
                r["org"],
                r["namespace"],
                r["owner_uri"],
                r["alias_key"],
                r["canonical_address"],
            ),
        )

    def newest_facets(self) -> dict[Any, dict[str, Any]]:
        return self._newest(
            self.facets,
            lambda r: (r["org"], r["namespace"], r["source_uri"], r["field"], r["value"]),
        )

    def newest_records(self) -> dict[Any, dict[str, Any]]:
        return self._newest(self.records, lambda r: (r["org"], r["namespace"], r["source_uri"]))

    async def live_owned(self, org: str, namespace: str, owners: Sequence[str], **_: Any):
        out: dict[str, dict[Any, LiveRow]] = {}
        for r in self.newest_links().values():
            if (r["org"], r["namespace"]) == (org, namespace) and r["owner_uri"] in owners:
                row = LiveRow(**{f: r[f] for f in LiveRow._fields})
                out.setdefault(r["owner_uri"], {})[row.key] = row
        return out

    async def live_aliases(self, org: str, namespace: str, owners: Sequence[str], **_: Any):
        out: dict[str, dict[Any, LiveAlias]] = {}
        for r in self.newest_aliases().values():
            if (r["org"], r["namespace"]) == (org, namespace) and r["owner_uri"] in owners:
                row = LiveAlias(**{f: r[f] for f in LiveAlias._fields})
                out.setdefault(r["owner_uri"], {})[row.key] = row
        return out

    async def live_facets(self, org: str, namespace: str, owners: Sequence[str], **_: Any):
        self.facet_reads += 1
        out: dict[str, dict[Any, LiveFacet]] = {}
        for r in self.newest_facets().values():
            if (r["org"], r["namespace"]) == (org, namespace) and r["source_uri"] in owners:
                fields = {f: r[f] for f in LiveFacet._fields}
                row = LiveFacet(**{**fields, "value_version": tuple(r["value_version"])})
                out.setdefault(r["source_uri"], {})[row.key] = row
        return out

    @staticmethod
    def failed_alone(r: dict[str, Any]) -> bool:
        """Whether the record counts a derive that failed alone, as the read selects it."""
        return r["counts"].get(FAILED_ALONE, 0) > 0

    async def derivation_records(self, org: str, namespace: str, uris: Sequence[str], **_: Any):
        return {
            r["source_uri"]: DerivationRecord(
                **{f: r[f] for f in DerivationRecord._fields if f in r},
                failed_alone=self.failed_alone(r),
            )
            for r in self.newest_records().values()
            if (r["org"], r["namespace"]) == (org, namespace) and r["source_uri"] in uris
        }

    def _source_records(
        self, org: str, namespace: str, source_name: str, *states: str
    ) -> dict[str, dict[str, Any]]:
        """The newest record of each item `source_name` wrote, of `states`, by item."""
        return {
            r["source_uri"]: r
            for r in self.newest_records().values()
            if (r["org"], r["namespace"], r["source_name"]) == (org, namespace, source_name)
            and r["state"] in states
        }

    def _restated(
        self, scope: tuple[str, str, str], state: str, of: str, actor: str, now_ns: int
    ) -> list[dict[str, Any]]:
        """The records of `scope` (org, namespace, source name) in state `of`, as `state`."""
        return [
            {**r, "state": state, "actor": actor, "version": max(r["version"] + 1, now_ns)}
            for r in self._source_records(*scope, of).values()
        ]

    async def retract_source_rows(
        self,
        org: str,
        namespace: str,
        source_name: str,
        prefixes: Sequence[str],
        *,
        actor: str,
        now_ns: int,
        **_: Any,
    ) -> int:
        """The statements as the store runs them, every item on one page, each reading
        what the ones before it left (their SQL and its pages are checked on
        clickhouse-local in test_item_links_store_sql.py); one writing no row is not
        recorded."""

        def gone(r: dict[str, Any], marked: int = 0) -> dict[str, Any]:
            passed = max(r["version"] + 1, marked, now_ns)
            return {**r, "removed": 1, "removed_at": NOW, "actor": actor, "version": passed}

        scope = (org, namespace, source_name)

        def links() -> list[dict[str, Any]]:
            held = self._source_records(*scope, "pending", "current")
            marked = {uri: r["version"] for uri, r in held.items()}
            return [
                gone(r, marked[r["owner_uri"]])
                for r in self.newest_links().values()
                if (r["org"], r["namespace"]) == (org, namespace)
                and r["owner_uri"] in marked
                and (not r["removed"] or r["version"] >= marked[r["owner_uri"]])
                and owns(r["asserter"], tuple(prefixes))
            ]

        def aliases() -> list[dict[str, Any]]:
            held = self._source_records(*scope, "pending", "current")
            return [
                gone(r)
                for r in self.newest_aliases().values()
                if (r["org"], r["namespace"]) == (org, namespace)
                and r["owner_uri"] in held
                and not r["removed"]
            ]

        def facets() -> list[dict[str, Any]]:
            held = self._source_records(*scope, "pending", "current")
            return [
                gone(r)
                for r in self.newest_facets().values()
                if (r["org"], r["namespace"]) == (org, namespace)
                and r["source_uri"] in held
                and not r["removed"]
            ]

        statements = (
            (
                "records",
                self.records,
                lambda: self._restated(scope, "pending", "current", actor, now_ns),
            ),
            ("links", self.links, links),
            ("aliases", self.aliases, aliases),
            ("facets", self.facets, facets),
            (
                "records",
                self.records,
                lambda: self._restated(scope, "retracted", "pending", actor, now_ns),
            ),
        )
        written = 0
        for table, into, rows_of in statements:
            if rows := rows_of():
                self._insert(table, into, rows)
                written += len(rows)
        return written

    async def mark_source_pending(
        self, org: str, namespace: str, source_name: str, *, actor: str, now_ns: int, **_: Any
    ) -> int:
        """The first of `retract_source_rows`' statements alone."""
        rows = self._restated((org, namespace, source_name), "pending", "current", actor, now_ns)
        if rows:
            self._insert("records", self.records, rows)
        return len(rows)

    async def pending_items(
        self,
        org: str,
        namespace: str,
        source_name: str,
        *,
        limit: int,
        failed_since: int | None = None,
        **_: Any,
    ) -> list[str]:
        self.pending_reads.append((namespace, source_name, limit))
        pending = self._source_records(org, namespace, source_name, "pending")
        return sorted(
            uri
            for uri, r in pending.items()
            if failed_since is None or not (self.failed_alone(r) and r["version"] >= failed_since)
        )[:limit]

    async def holds_items(self, org: str, namespace: str, source_name: str, **_: Any) -> bool:
        return bool(self._source_records(org, namespace, source_name, "pending", "current"))

    # What a reader sees.

    def live(self, owner: str, namespace: str = NS) -> dict[tuple[str, str, str], dict[str, Any]]:
        """The owner's live links by (asserter, relation, to_address)."""
        return {
            (r["asserter"], r["relation"], r["to_address"]): r
            for r in self.newest_links().values()
            if (r["namespace"], r["owner_uri"]) == (namespace, owner) and not r["removed"]
        }

    def live_facet_values(self, owner: str, namespace: str = NS) -> dict[str, list[str]]:
        """The owner's live facets: field -> its values, sorted."""
        out: dict[str, list[str]] = {}
        for r in sorted(self.newest_facets().values(), key=lambda r: (r["field"], r["value"])):
            if (r["namespace"], r["source_uri"]) == (namespace, owner) and not r["removed"]:
                out.setdefault(r["field"], []).append(r["value"])
        return out

    def live_alias_reasons(self, owner: str, namespace: str = NS) -> dict[str, str]:
        """The owner's live aliases: alias address -> reason."""
        return {
            r["alias_address"]: r["reason"]
            for r in self.newest_aliases().values()
            if (r["namespace"], r["owner_uri"]) == (namespace, owner) and not r["removed"]
        }

    def record(self, uri: str, namespace: str = NS) -> dict[str, Any] | None:
        return self.newest_records().get((ORG, namespace, uri))

    def tables(self) -> list[str]:
        return [table for table, _ in self.calls]

    def mark(self) -> int:
        return len(self.calls)

    def since(self, mark: int) -> list[str]:
        return [table for table, _ in self.calls[mark:]]


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch) -> Store:
    """An open gate, the fixture registry, an active source, and the in-memory store."""

    async def opened() -> bool:
        return True

    async def registry(org: str, namespace: str) -> Any:
        return world()

    async def active(org: str, namespace: str, name: str, **_: Any) -> Any:
        return object()

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_write, "load_relations", registry)
    monkeypatch.setattr(item_links_write.sources_store, "get_source", active)
    monkeypatch.setattr(item_links_write, "writer_actor", lambda: "ops@example.com")
    return Store().install(monkeypatch)


def doc(
    uri: str,
    *,
    namespace: str = NS,
    actor: str = SYNC_WORKER_ACTOR,
    tags: Sequence[str] = ("source:docs",),
    refs: Sequence[str] = (),
    revision: int = 1,
    content: str = "text",
    deleted: bool = False,
) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=uri,
        doc_id=f"id:{uri}",
        title="Title",
        content=content,
        tags=list(tags),
        metadata=json.dumps({"refs": list(refs)}),
        version=revision,
        ingested_at=NOW,
        superseded_at=NOW if deleted else None,
        actor=actor,
        source_class="derived",
        revision=revision,
        content_sha256=f"sha-{revision}",
        agent="sync",
        user_id="ada@example.com",
        session_id="s1",
    )


def stored(row: DocumentRow, prior: DocumentRow | None = None) -> WriteContext:
    return WriteContext(row.org, row.namespace, row.source_uri, "test", row.actor, prior, row)


def deleted(prior: DocumentRow, actor: str = "ops@example.com") -> WriteContext:
    return WriteContext.deleted(prior, route="test", actor=actor)


def refs_of(i: DeriveInput) -> Contribution:
    return Contribution(
        links=tuple(
            LinkAssertion(
                "references", i.owner_address, to, Basis.DECLARED, Authority.LEAD, "field:refs"
            )
            for to in i.metadata.get("refs", [])
        )
    )


REFS = Contributor("links", ("field:",), refs_of)


@pytest.fixture
def contributing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(item_links_write, "_CONTRIBUTORS", (REFS,))


def assertion(
    to: str, *, relation: str = "references", asserter: str = "person:ada", **kw: Any
) -> LinkAssertion:
    fields = {
        "relation": relation,
        "from_address": "kb://docs/a.md",
        "to_address": to,
        "basis": Basis.DECLARED,
        "authority": Authority.LEAD,
        "asserter": asserter,
    } | kw
    return LinkAssertion(**fields)


A = ItemRef(ORG, NS, "kb://docs/a.md", revision=1)


async def declare(item: ItemRef, *assertions: LinkAssertion, asserters: Any = "person:ada"):
    return await assert_links(item, assertions, asserters=asserters, writer=PERSON)


# ---- the registry, the attributes and the settle ----


async def test_unregistered_relation_is_refused_and_counted(links: Store) -> None:
    counts = await declare(A, assertion("kb://docs/b.md", relation="frobs"))
    assert (counts.refused, counts.written) == ({"relation_unknown": 1}, 0)
    assert links.links == []


async def test_a_decision_relation_is_refused_to_a_declaration_and_a_derive(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = await declare(A, assertion("kb://docs/b.md", relation="Superseded by"))
    assert (counts.refused, counts.written) == ({"relation_reserved": 1}, 0)

    def supersedes(i: DeriveInput) -> Contribution:
        return Contribution(
            links=tuple(
                LinkAssertion(
                    "supersedes", i.owner_address, to, Basis.DECLARED, Authority.LEAD, "field:refs"
                )
                for to in i.metadata.get("refs", [])
            )
        )

    monkeypatch.setattr(
        item_links_write, "_CONTRIBUTORS", (Contributor("links", ("field:",), supersedes),)
    )
    await on_wave([stored(doc("kb://docs/d.md", refs=["kb://docs/b.md"]))])
    assert links.links == []
    record = links.record("kb://docs/d.md")
    assert record is not None
    assert (record["links_refused"], record["counts"]) == (1, {"relation_reserved": 1})


async def test_upstream_spelling_is_stored_under_its_name(links: Store) -> None:
    await declare(A, assertion("kb://docs/b.md", relation="Blocked by"))
    [row] = links.live(A.owner_uri).values()
    assert (row["relation"], row["from_address"], row["to_address"]) == (
        "blocks",
        "kb://docs/b.md",
        "kb://docs/a.md",
    )


async def test_retired_relation_stops_new_links(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    await declare(A, assertion("kb://docs/bug.md", relation="fixes"))

    async def retired(org: str, namespace: str) -> Any:
        return world(retired=("fixes",))

    monkeypatch.setattr(item_links_write, "load_relations", retired)
    counts = await declare(A, assertion("kb://docs/bug-2.md", relation="fixes"))
    assert counts.refused == {"relation_retired": 1}
    # a stored link of a retired relation stays until its owner retracts
    assert list(links.live(A.owner_uri)) == [("person:ada", "fixes", "kb://docs/bug.md")]


async def test_entity_end_refused_by_endpoint_types(links: Store) -> None:
    counts = await declare(A, assertion("entity:error_code/62"))
    assert counts.refused == {"endpoint_type": 1}


async def test_attribute_outside_its_type_is_refused_not_stored(links: Store) -> None:
    counts = await declare(
        A, assertion("kb://docs/b.md", relation="tracks", attributes={"weight": "soon"})
    )
    assert (counts.invalid, counts.reasons) == (1, {"attribute_type": 1})
    assert links.links == []
    ok = await declare(
        A, assertion("kb://docs/b.md", relation="tracks", attributes={"weight": "2.50"})
    )
    assert ok.written == 1
    assert [r["attributes"] for r in links.live(A.owner_uri).values()] == [{"weight": "2.5"}]


async def test_a_self_link_and_an_asserter_outside_the_class_are_counted(links: Store) -> None:
    counts = await declare(
        A,
        assertion("kb://docs/a.md"),
        assertion("kb://docs/b.md", asserter="person:bo"),
        assertion("   "),
    )
    assert counts.refused == {"self_link": 1}
    assert (counts.invalid, dict(counts.reasons)) == (
        2,
        {"self_link": 1, "asserter_invalid": 1, "address_invalid": 1},
    )


async def test_an_asserter_of_no_known_kind_is_refused_though_the_class_owns_it(
    links: Store,
) -> None:
    counts = await declare(A, assertion("kb://docs/b.md", asserter="rule:x"), asserters="rule:")
    assert (counts.written, counts.invalid, dict(counts.reasons)) == (
        0,
        1,
        {"asserter_invalid": 1},
    )
    assert links.links == []


async def test_settle_runs_once_for_every_assertion(links: Store) -> None:
    await declare(
        A,
        assertion("kb://docs/1.md", relation="tracks"),
        assertion(
            "kb://docs/2.md", relation="mentions", authority=Authority.STRONG, authority_rule="t1"
        ),
        assertion("kb://docs/3.md", authority=Authority.STRONG, authority_rule="t1"),
        assertion("kb://docs/4.md", relation="tracks", basis=Basis.STATED),
        assertion("kb://docs/5.md", relation="tracks", ceiling="lead"),
    )
    settled = {
        to: (r["authority"], r["authority_rule"])
        for (_, _, to), r in links.live(A.owner_uri).items()
    }
    assert settled == {
        "kb://docs/1.md": ("strong", "relation:tracks"),
        "kb://docs/2.md": ("lead", ""),
        "kb://docs/3.md": ("strong", "t1"),
        "kb://docs/4.md": ("lead", ""),
        "kb://docs/5.md": ("lead", ""),
    }


# ---- an explicit declaration ----


async def test_a_declaration_replaces_only_its_class(links: Store) -> None:
    await declare(A, assertion("kb://docs/b.md"), assertion("kb://docs/c.md"))
    await assert_links(
        A, [assertion("kb://docs/x.md", asserter="person:bo")], asserters="person:bo", writer=PERSON
    )
    counts = await declare(A, assertion("kb://docs/b.md"))
    assert (counts.written, counts.retracted) == (0, 1)
    assert sorted(to for _, _, to in links.live(A.owner_uri)) == [
        "kb://docs/b.md",
        "kb://docs/x.md",
    ]
    mark = links.mark()
    assert (await declare(A, assertion("kb://docs/b.md"))).written == 0
    assert links.since(mark) == []  # an unchanged set writes nothing


async def test_declared_link_loses_signature_parameters(
    links: Store, monkeypatch: pytest.MonkeyPatch, contributing: None
) -> None:
    signed = "https://files.example/a/report.pdf?v=2&X-Store-Signature=abc&X-Store-Credential=k1&token=t9"
    counts = await declare(A, assertion(signed))
    [row] = links.live(A.owner_uri).values()
    plain = "https://files.example/a/report.pdf?v=2"
    assert (row["to_address"], row["to_key"]) == (plain, key(ORG, plain))
    assert not any(
        secret in json.dumps(r, default=str) for r in links.links for secret in ("abc", "k1", "t9")
    )
    assert counts.reasons == {"signature_stripped": 1}
    await on_wave([stored(doc("kb://docs/d.md", refs=[signed]))])
    assert links.record("kb://docs/d.md")["counts"] == {"signature_stripped": 1}


async def test_signed_and_unsigned_forms_are_one_link(links: Store) -> None:
    counts = await declare(
        A,
        assertion("https://files.example/a.pdf?sig=abc"),
        assertion("https://files.example/a.pdf"),
    )
    assert counts.written == 1


async def test_alias_address_loses_signature_parameters(links: Store) -> None:
    owner = "kb://docs/a.md"
    counts = await assert_aliases(
        ORG,
        NS,
        {
            owner: [
                AliasAssertion(
                    "https://files.example/old?access_token=s3cr3t&p=1", owner, AliasReason.MOVED
                )
            ]
        },
        writer=PERSON,
        reasons=frozenset({AliasReason.MOVED}),
    )
    [row] = links.aliases
    assert (row["alias_address"], row["alias_key"], row["canonical_address"]) == (
        "https://files.example/old?p=1",
        key(ORG, "https://files.example/old?p=1"),
        owner,
    )
    assert counts[owner].reasons == {"signature_stripped": 1}


async def test_a_retraction_tombstones_each_owners_aliases_up_to_its_cut(links: Store) -> None:
    """An expired entity record's aliases go before its rows. Fails when an alias its owner
    asserted after the cut (a record written again) is tombstoned, one asserted at or
    before it stays live, a tombstone loses the row's keys or names another actor than
    the remover, or an owner without a cut is touched."""
    owners = [f"entity:service/{name}" for name in ("api", "web", "db")]
    for owner in owners:
        await assert_aliases(
            ORG,
            NS,
            {owner: [AliasAssertion(f"{owner}-old", owner, AliasReason.EXTERNAL_KEY)]},
            writer=PERSON,
            reasons=frozenset({AliasReason.EXTERNAL_KEY}),
            source_name="catalog:inventory/services",
        )
    before = {r["owner_uri"]: r for r in links.newest_aliases().values()}
    gone, again, other = owners
    cuts = {gone: before[gone]["version"], again: before[again]["version"] - 1}
    mark = links.mark()
    remover = "process:entity-catalog"
    assert await item_links_write.retract_aliases(ORG, NS, cuts, actor=remover) == 1
    assert links.since(mark) == ["aliases"]
    after = {r["owner_uri"]: r for r in links.newest_aliases().values()}
    assert (after[gone]["removed"], after[gone]["actor"]) == (1, remover)
    assert after[gone]["version"] > before[gone]["version"]
    kept = ("alias_key", "alias_address", "canonical_address", "user_id", "source_name")
    assert {c: after[gone][c] for c in kept} == {c: before[gone][c] for c in kept}
    assert after[again] == before[again] and after[other] == before[other]
    # A second retraction finds nothing live up to the cuts, and writes nothing.
    mark = links.mark()
    assert await item_links_write.retract_aliases(ORG, NS, cuts, actor=remover) == 0
    assert links.since(mark) == []


async def test_a_retraction_before_the_link_gate_opens_writes_nothing(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    with pytest.raises(OverloadedError):
        await item_links_write.retract_aliases(ORG, NS, {"entity:service/api": 7}, actor="x")
    assert links.calls == []
    # No owner to retract reads nothing, gate or not.
    assert await item_links_write.retract_aliases(ORG, NS, {}, actor="x") == 0


async def test_cap_keeps_room_for_the_other_classes(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_per_item_max", 100)
    await assert_links(
        A,
        [assertion(f"kb://docs/p{n}.md", asserter="person:bo") for n in range(40)],
        asserters="person:bo",
        writer=PERSON,
    )
    counts = await declare(A, *(assertion(f"kb://docs/{n}.md") for n in range(70)))
    assert (counts.written, counts.capped) == (60, 10)


# ---- the gate ----


async def test_before_the_gate_derive_writes_nothing_and_assert_refuses(
    links: Store, monkeypatch: pytest.MonkeyPatch, contributing: None
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    monkeypatch.setattr(item_links_write, "may_hold_rows", closed)
    await on_wave([stored(doc("kb://docs/d.md", refs=["kb://docs/b.md"]))])
    await on_wave([deleted(doc("kb://docs/e.md"))])
    with pytest.raises(OverloadedError) as refused:
        await declare(A, assertion("kb://docs/b.md"))
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert str(refused.value) == ROLLOUT_INCOMPLETE
    assert links.calls == []
    assert (
        await retract_source(
            KnowledgeSource(org=ORG, namespace=NS, name="docs", kind="web", source_id=SID)
        )
        == 0
    )


async def test_gate_is_the_writer_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []

    async def fleet(migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(item_links_write, "fleet_at_cached", fleet)
    assert await gate_of_the_build() is False
    assert asked == [LINK_WRITE_MIGRATION]
    assert LINK_WRITE_MIGRATION > LINK_STORE_MIGRATION
    [marker] = MIGRATIONS_DIR.glob("*_item_link_writers.sql")
    assert marker.name == f"{LINK_WRITE_MIGRATION:03d}_item_link_writers.sql"
    statements = [
        line
        for line in marker.read_text().splitlines()
        if line.strip() and not line.startswith("--")
    ]
    assert statements == []


async def test_the_served_text_gate_is_its_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a renumbered migration leaves the re-derive waiting on another file, or
    when the marker holds a statement."""
    asked: list[int] = []

    async def fleet(migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(item_links_write, "fleet_at_cached", fleet)
    assert await served_text_of_the_build() is False
    assert asked == [SERVED_TEXT_MIGRATION]
    [marker] = MIGRATIONS_DIR.glob("*_served_text_derive_gate.sql")
    assert marker.name == f"{SERVED_TEXT_MIGRATION:03d}_served_text_derive_gate.sql"
    lines = marker.read_text().splitlines()
    assert [line for line in lines if line.strip() and not line.startswith("--")] == []


async def test_gate_read_error_counts_as_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import instances

    async def unread(ch: Any, migration: int) -> None:
        return None  # what `fleet_state` answers when the heartbeats cannot be read

    instances._fleet.clear()
    monkeypatch.setattr(instances, "fleet_state", unread)
    assert await gate_of_the_build() is False


@pytest.mark.parametrize(
    ("cached", "fresh", "expected"),
    [(True, False, True), (False, True, True), (False, None, True), (False, False, False)],
)
async def test_rows_may_exist_unless_a_fresh_read_shows_the_fleet_behind(
    monkeypatch: pytest.MonkeyPatch, cached: bool, fresh: bool | None, expected: bool
) -> None:
    """A cached closed gate is read again uncached; an unread fleet counts as open, so a
    removal never skips rows another replica may have written."""
    asked: list[int] = []

    async def gate() -> bool:
        return cached

    async def fleet(ch: Any, migration: int) -> bool | None:
        asked.append(migration)
        return fresh

    monkeypatch.setattr(item_links_write, "links_open", gate)
    monkeypatch.setattr(item_links_write, "fleet_state", fleet)
    monkeypatch.setattr(item_links_write, "get_client", lambda: None)
    assert await rows_of_the_build() is expected
    assert asked == ([] if cached else [LINK_WRITE_MIGRATION])


async def test_with_the_gate_read_closed_rows_written_still_retract_and_move(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replica whose cached gate still reads closed after another opened it and wrote:
    a deletion, a source's removal and a move reach the rows; a new item states none."""
    d, e = (doc(f"kb://docs/{n}.md", refs=[f"kb://docs/{n}x.md"]) for n in "de")
    await on_wave([stored(d), stored(e)])
    await declare(A, assertion("kb://docs/b.md"))

    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    await on_wave([deleted(d), stored(doc("kb://docs/f.md", refs=["kb://docs/fx.md"]))])
    assert (links.live(d.source_uri), links.live_alias_reasons(d.source_uri)) == ({}, {})
    assert links.record(d.source_uri)["state"] == "retracted"
    assert links.record("kb://docs/f.md") is None
    assert await retract_source(_source()) > 0
    assert (links.live(e.source_uri), links.record(e.source_uri)["state"]) == ({}, "retracted")
    here, there = (
        doc(A.owner_uri, namespace=ns, actor="agent:bot", tags=()) for ns in (NS, "team")
    )
    await carry_on_move(here, there, actor="ops@example.com")
    assert list(links.live(A.owner_uri, "team")) == [("person:ada", "references", "kb://docs/b.md")]


# ---- the derive ----


async def test_write_order_is_pending_links_aliases_current(
    links: Store, contributing: None
) -> None:
    await on_wave([stored(doc("kb://docs/d.md", refs=["kb://docs/b.md"]))])
    assert links.tables() == ["records", "links", "aliases", "records"]
    assert [r["state"] for _, rows in links.calls if _ == "records" for r in rows] == [
        "pending",
        "current",
    ]


async def test_derived_item_owns_its_lookup_alias_once(links: Store) -> None:
    row = doc("HTTPS://Docs.Example/A?x=1#top")
    await on_wave([stored(row)])
    [alias] = links.aliases
    assert (alias["alias_address"], alias["canonical_address"], alias["reason"]) == (
        "https://docs.example/A?x=1",
        row.source_uri,
        "lookup_form",
    )
    assert alias["alias_key"] == key(ORG, row.source_uri)
    mark = links.mark()
    await on_wave([stored(row)])
    assert links.since(mark) == []


async def test_unchanged_item_writes_no_record(links: Store, contributing: None) -> None:
    row = doc("kb://docs/d.md", refs=["kb://docs/b.md", "kb://docs/c.md"])
    await on_wave([stored(row)])
    assert links.record(row.source_uri)["state"] == "current"
    mark = links.mark()
    await on_wave([stored(row)])
    assert links.since(mark) == []
    # a new revision with the same links writes only its record
    await on_wave(
        [stored(doc("kb://docs/d.md", refs=["kb://docs/b.md", "kb://docs/c.md"], revision=2))]
    )
    assert links.since(mark) == ["records"]
    assert links.record(row.source_uri)["revision"] == 2


async def test_one_removed_upstream_is_tombstoned(links: Store, contributing: None) -> None:
    await on_wave(
        [stored(doc("kb://docs/d.md", refs=["kb://docs/a.md", "kb://docs/b.md", "kb://docs/c.md"]))]
    )
    await on_wave(
        [stored(doc("kb://docs/d.md", refs=["kb://docs/a.md", "kb://docs/b.md"], revision=2))]
    )
    assert sorted(to for _, _, to in links.live("kb://docs/d.md")) == [
        "kb://docs/a.md",
        "kb://docs/b.md",
    ]
    record = links.record("kb://docs/d.md")
    assert (record["links_written"], record["links_retracted"], record["state"]) == (
        0,
        1,
        "current",
    )


async def test_derive_owns_only_registered_classes(links: Store, contributing: None) -> None:
    owner = ItemRef(ORG, NS, "kb://docs/d.md", revision=1)
    await assert_links(
        owner,
        [assertion("kb://docs/x.md", from_address=owner.owner_uri, asserter="extractor:docs/r@1")],
        asserters="extractor:",
        writer=PERSON,
    )
    await on_wave([stored(doc("kb://docs/d.md"))])
    assert list(links.live(owner.owner_uri)) == [
        ("extractor:docs/r@1", "references", "kb://docs/x.md")
    ]


async def test_failed_statement_leaves_more_links_and_pending(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = [doc(f"kb://docs/{n}.md", refs=["kb://docs/x.md", "kb://docs/y.md"]) for n in "de"]
    await on_wave([stored(r) for r in first])
    monkeypatch.setattr(item_links_write, "STATEMENT_ROWS_MAX", 2)
    links.fail["links"] = 2  # the second link statement
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    await on_wave(
        [
            stored(doc(f"kb://docs/{n}.md", refs=["kb://docs/x.md", "kb://docs/z.md"], revision=2))
            for n in "de"
        ]
    )
    assert sorted(to for _, _, to in links.live("kb://docs/d.md")) == [
        "kb://docs/x.md",
        "kb://docs/z.md",
    ]
    # the second item keeps its old set: no tombstone of it was written
    assert sorted(to for _, _, to in links.live("kb://docs/e.md")) == [
        "kb://docs/x.md",
        "kb://docs/y.md",
    ]
    assert [links.record(f"kb://docs/{n}.md")["state"] for n in "de"] == ["pending", "pending"]
    assert deferred == [2]
    await on_wave(
        [stored(doc("kb://docs/e.md", refs=["kb://docs/x.md", "kb://docs/z.md"], revision=2))]
    )
    assert sorted(to for _, _, to in links.live("kb://docs/e.md")) == [
        "kb://docs/x.md",
        "kb://docs/z.md",
    ]
    assert links.record("kb://docs/e.md")["state"] == "current"
    # the pending record rewrote the unchanged row too, past its live version
    rewritten = [
        r
        for r in links.links
        if r["owner_uri"] == "kb://docs/e.md" and r["to_address"] == "kb://docs/x.md"
    ]
    assert len(rewritten) == 2 and rewritten[1]["version"] > rewritten[0]["version"]


async def test_derive_failure_never_fails_the_write(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    links.fail["links"] = 1
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    await on_wave([stored(doc("kb://docs/d.md", refs=["kb://docs/b.md"]))])
    assert deferred == [1]
    assert links.record("kb://docs/d.md")["state"] == "pending"


async def test_writer_identity_lands_on_every_row(links: Store, contributing: None) -> None:
    await on_wave([stored(doc("kb://docs/d.md", refs=["kb://docs/b.md"]))])
    await on_wave([deleted(doc("kb://docs/d.md"))])
    for row in [*links.links, *links.aliases]:
        assert (row["user_id"], row["agent"], row["session_id"], row["source_class"]) == (
            "ada@example.com",
            "sync",
            "s1",
            "derived",
        )
    actors = {(r["removed"], r["actor"]) for r in [*links.links, *links.aliases]}
    assert actors == {(0, SYNC_WORKER_ACTOR), (1, "ops@example.com")}
    assert {(r["state"], r["user_id"]) for r in links.records} >= {("retracted", "ada@example.com")}


# ---- the owner head's label ----

REMOVAL = "ops#5:public"


def labelled(row: DocumentRow, label_set_id: int = 0, *removals: str) -> DocumentRow:
    """`row` with the label columns of a head a label or removals reached."""
    return row.model_copy(update={"label_set_id": label_set_id, "reach_removed": list(removals)})


def label_of(row: dict[str, Any]) -> tuple[int, tuple[str, ...]]:
    return int(row["label_set_id"]), tuple(row["reach_removed"])


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Whether every live build copies an owner's label columns (open by default; None
    for a fleet that cannot be read), how often a derive read it, and the owners each
    held-back count named."""
    state: dict[str, Any] = {"open": True, "reads": 0, "skipped": []}

    async def gate() -> bool | None:
        state["reads"] += 1
        return state["open"]  # type: ignore[no-any-return]

    monkeypatch.setattr(item_links_write.labels, "derivation_fleet_state", gate)
    monkeypatch.setattr(
        item_links_write,
        "count_labels_derivation_skipped",
        lambda worker, n: state["skipped"].append((worker, n)),
    )
    return state


async def test_every_row_of_a_labelled_owner_copies_its_heads_label(
    links: Store, contributing: None, gate: dict[str, Any]
) -> None:
    """Links, their tombstones and the record copy the owner head's label columns, a
    deleted owner's those of the row before it, and a shadow owner's rows stay under its
    namespace."""
    uri, shadow = "kb://docs/d.md", f"{NS}~derived"
    refs = ["kb://docs/b.md", "kb://docs/c.md"]
    await on_wave([stored(labelled(doc(uri, refs=refs), 0, REMOVAL))])
    await on_wave([stored(labelled(doc(uri, refs=refs[:1], revision=2), 0, REMOVAL))])
    await on_wave([deleted(labelled(doc(uri, revision=2), 0, REMOVAL))])
    await on_wave([stored(labelled(doc(uri, namespace=shadow, refs=refs[:1]), 9))])
    assert {(r["namespace"], label_of(r)) for r in [*links.links, *links.records]} == {
        (NS, (0, (REMOVAL,))),
        (shadow, (9, ())),
    }
    assert {r["removed"] for r in links.links if r["namespace"] == NS} == {0, 1}
    assert links.record(uri)["state"] == "retracted"


async def test_a_relabelled_owner_writes_its_rows_again_with_the_new_label(
    links: Store, contributing: None, gate: dict[str, Any]
) -> None:
    """An owner whose head took other label columns at the same text writes every row it
    holds again, so none keeps the label it no longer has."""
    row = doc("kb://docs/d.md", refs=["kb://docs/b.md"])
    await on_wave([stored(row)])
    assert gate["reads"] == 0  # a plain owner never needs the gate
    mark = links.mark()
    await on_wave([stored(labelled(row, 0, REMOVAL))])
    assert links.since(mark) == ["records", "links", "records"]
    assert [label_of(r) for r in links.live(row.source_uri).values()] == [(0, (REMOVAL,))]
    assert label_of(links.record(row.source_uri)) == (0, (REMOVAL,))
    mark = links.mark()
    await on_wave([stored(labelled(row, 0, REMOVAL))])
    assert links.since(mark) == []


@pytest.mark.parametrize(
    "held",
    [
        labelled(doc("kb://docs/d.md", refs=["kb://docs/b.md"]), 0, REMOVAL),
        labelled(doc("kb://docs/d.md", refs=["kb://docs/b.md"]), 9),
        doc("kb://docs/d.md", namespace=f"{NS}~derived", refs=["kb://docs/b.md"]),
    ],
    ids=["removals", "label_set", "shadow"],
)
async def test_before_the_gate_a_labelled_owner_derives_nothing_and_waits(
    held: DocumentRow, links: Store, contributing: None, gate: dict[str, Any]
) -> None:
    """Until every live build copies an owner's label columns, an owner that is a shadow
    row or carries a label set or removals derives no link: what its source wrote before
    is tombstoned, its record reads pending for the catch-up, and it is counted. A plain
    owner of the same wave derives."""
    plain = doc("kb://docs/p.md", refs=["kb://docs/b.md"])
    before = doc(held.source_uri, namespace=held.namespace, refs=["kb://docs/c.md"])
    await on_wave([stored(before)])
    gate["open"] = False
    await on_wave([stored(held), stored(plain)])
    assert links.live(held.source_uri, held.namespace) == {}
    gone = [r for r in links.links if r["owner_uri"] == held.source_uri and r["removed"]]
    assert [r["to_address"] for r in gone] == ["kb://docs/c.md"]
    assert links.record(held.source_uri, held.namespace)["state"] == "pending"
    assert gate["skipped"] == [("item_links", 1)]
    assert list(links.live(plain.source_uri)) == [("field:refs", "references", "kb://docs/b.md")]


async def test_an_owner_retracted_with_no_row_keeps_its_records_label(
    links: Store, contributing: None, gate: dict[str, Any]
) -> None:
    """Fails when an owner whose rows are gone, retracted with no stored row before it,
    takes the empty label of the bare owner: every tombstone of its links would be sent
    again under no label, still naming the addresses its labelled links named."""
    uri = "kb://docs/d.md"
    await on_wave([stored(labelled(doc(uri, refs=["kb://docs/b.md"]), 0, REMOVAL))])
    bare = item_links_write._entry_of(ORG, NS, uri, None, SYNC_WORKER_ACTOR)
    await item_links_write._retract(ORG, NS, [bare], EVERY_ASSERTER)
    assert links.live(uri) == {}
    assert {label_of(r) for r in links.links if r["owner_uri"] == uri} == {(0, (REMOVAL,))}
    record = links.record(uri)
    assert record is not None and record["state"] == "retracted"
    assert label_of(record) == (0, (REMOVAL,))


async def test_a_headless_owner_of_a_failed_wave_keeps_its_records_label(
    links: Store, contributing: None, gate: dict[str, Any]
) -> None:
    """Fails when a wave that fails over an owner with no row, stored or before it, marks
    its record pending under the bare owner's empty label: the retraction that follows
    takes that label from the record, and writes the owner's record without its label."""
    uri = "kb://docs/d.md"
    await on_wave([stored(labelled(doc(uri, refs=["kb://docs/b.md"]), 0, REMOVAL))])
    gone = WriteContext(ORG, NS, uri, "test", "ops@example.com", None, None)
    links.fail["links"] = 1
    await on_wave([gone])
    assert (links.record(uri) or {}).get("state") == "pending"
    await on_wave([gone])
    assert links.live(uri) == {}
    owned = [r for r in links.links if r["owner_uri"] == uri]
    records = [r for r in links.records if r["source_uri"] == uri]
    assert {label_of(r) for r in [*owned, *records]} == {(0, (REMOVAL,))}
    assert (links.record(uri) or {}).get("state") == "retracted"


async def test_a_headless_owner_with_no_record_keeps_each_links_label(
    links: Store, contributing: None, gate: dict[str, Any]
) -> None:
    """Fails when an owner with neither a row nor a record to take label columns from, as
    a removal at a closing owner reads none, tombstones its links under the bare owner's
    empty label: each tombstone keeps the label of the link it retires."""
    uri = "kb://docs/d.md"
    await on_wave([stored(labelled(doc(uri, refs=["kb://docs/b.md"]), 0, REMOVAL))])
    links.records.clear()
    bare = item_links_write._entry_of(ORG, NS, uri, None, SYNC_WORKER_ACTOR)
    await item_links_write._retract(ORG, NS, [bare], EVERY_ASSERTER)
    gone = [r for r in links.links if r["owner_uri"] == uri and r["removed"]]
    assert [label_of(r) for r in gone] == [(0, (REMOVAL,))]


async def test_an_unread_gate_withdraws_nothing_a_labelled_owner_holds(
    links: Store, contributing: None, gate: dict[str, Any]
) -> None:
    """Fails when a fleet that cannot be read counts as one behind: the links a build that
    copies label columns wrote for a labelled owner would be tombstoned. The wave is
    refused instead, and the owner's record reads pending for the catch-up."""
    uri = "kb://docs/d.md"
    await on_wave([stored(labelled(doc(uri, refs=["kb://docs/b.md"]), 0, REMOVAL))])
    gate["open"] = None
    await on_wave([stored(labelled(doc(uri, refs=["kb://docs/c.md"], revision=2), 0, REMOVAL))])
    assert list(links.live(uri)) == [("field:refs", "references", "kb://docs/b.md")]
    assert (links.record(uri) or {}).get("state") == "pending"
    assert gate["skipped"] == []


def test_a_facet_tombstone_carries_its_owner_heads_label() -> None:
    """The item-keyed facet read holds no label column: a tombstone takes the owner's."""
    item = ItemRef(ORG, NS, "kb://docs/d.md", 2, label_set_id=9, reach_removed=(REMOVAL,))
    live = LiveFacet(
        field="team",
        value="billing",
        value_type="keyword",
        value_number=0.0,
        value_time=NOW,
        value_version=(),
        source_name="docs",
        rule_id="r1",
        revision=1,
        explain="{}",
        removed=0,
        removed_at=NOW,
        agent="-",
        user_id="-",
        session_id="-",
        actor=SYNC_WORKER_ACTOR,
        source_class="derived",
        version=1,
    )
    owned = item_links_write.Owned(
        item_links_write.Entry(item, PERSON),
        item_links_write.LinkDiff(),
        item_links_write.AliasDiff(),
        item_links_write.WriteCounts(),
        None,
        facets=item_links_write.FacetDiff(tombstones=(live,)),
    )
    plan = item_links_write.Plan(ORG, NS, (owned,), NOW, 2)
    _, (tombstone,) = item_links_write._facet_rows(plan, owned)
    assert label_of(tombstone) == (9, (REMOVAL,))


async def test_contributors_run_off_the_loop_past_the_threshold(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran_on: list[int] = []

    def step(i: DeriveInput) -> Contribution:
        ran_on.append(threading.get_ident())
        return Contribution()

    monkeypatch.setattr(
        item_links_write, "_CONTRIBUTORS", (Contributor("links", ("field:",), step),)
    )
    await on_wave([stored(doc("kb://docs/big.md", content="x" * 20_000))])
    await on_wave([stored(doc("kb://docs/small.md", content="x" * 1_000))])
    loop_thread = threading.get_ident()
    assert ran_on[0] != loop_thread and ran_on[1] == loop_thread


async def test_off_loop_moves_a_long_text_step_to_a_thread() -> None:
    here = threading.get_ident()
    assert await anchoring.off_loop(20_000, threading.get_ident) != here
    assert await anchoring.off_loop(1_000, threading.get_ident) == here


async def test_parse_uses_off_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.app.document_rules import NamespaceAnchorRules
    from server.knowledge.domain.anchor_grammar import AnchorRules, RepoScope
    from server.knowledge.domain.frontmatter import read_frontmatter

    ran_on: list[int] = []
    real = anchoring.grammar.parse_document

    def spy(**kw: Any) -> Any:
        ran_on.append(threading.get_ident())
        return real(**kw)

    monkeypatch.setattr(anchoring.grammar, "parse_document", spy)
    inputs = anchoring._ScopeInputs("", "", NamespaceAnchorRules())
    for chars in (20_000, 1_000):
        row = doc("kb://docs/p.md", actor="agent:bot", tags=(), content="# Title\n" + "x" * chars)
        fm = read_frontmatter(row.content)
        scope = RepoScope((), "none", "")
        setting = anchoring._Setting(None, fm, (), inputs, scope, {}, AnchorRules(), {})
        await anchoring._parse(row, setting, None, None)
    loop_thread = threading.get_ident()
    assert ran_on[0] != loop_thread and ran_on[1] == loop_thread


async def test_pushed_documents_are_not_derived(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    def spy(i: DeriveInput) -> Contribution:
        called.append(i.item.owner_uri)
        return Contribution()

    monkeypatch.setattr(
        item_links_write, "_CONTRIBUTORS", (Contributor("links", ("field:",), spy),)
    )
    await on_wave([stored(doc("kb://docs/p.md", actor="agent:bot"))])
    await on_wave([stored(doc("kb://docs/q.md", tags=()))])
    assert called == []


async def test_a_worker_copy_derives_no_link_of_its_text(links: Store) -> None:
    """A worker source's items are its worker's: while its source has no profile stored,
    its copy's text states no link, where a synced item's does under the defaults, and
    the copy still takes its current record."""
    text = "The guide is at https://docs.example.com/guide."
    synced = doc("kb://docs/n.md", content=text)
    copy = doc(assigned_uri(SID, "doc-1"), content=text, tags=("source:helper",))
    await on_wave([stored(synced), stored(copy)])
    assert list(links.live(synced.source_uri)) == [
        ("stated:text", "references", "https://docs.example.com/guide")
    ]
    assert links.live(copy.source_uri) == {}
    assert links.record(copy.source_uri)["state"] == "current"


MIRRORED = f"kb://docs/m.md#{SID}"
MIRROR_SOURCE = KnowledgeSource(
    org=ORG,
    namespace="team",
    name="drive",
    kind="gdrive",
    source_id=SID,
    access=MIRRORED_ACCESS,
    mirror="acl-1",
)


@pytest.fixture
def mirrored(links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The mirror `acl-1` of `team`, whose one active registration is `drive`; the reads
    of registrations, registries and registry rows asked, in order."""
    asked: list[str] = []

    async def owners(org: str, namespaces: Sequence[str], **_: Any) -> dict[str, str]:
        return {"acl-1": "team"}

    async def registered(org: str, namespaces: list[str], **_: Any) -> list[dict[str, Any]]:
        asked.extend(f"registrations:{ns}" for ns in namespaces)
        return [{"namespace": "team", "name": "drive", "source_id": SID}]

    async def registry(org: str, namespace: str) -> Any:
        asked.append(f"registry:{namespace}")
        return world()

    async def registry_row(org: str, namespace: str, name: str, **_: Any) -> Any:
        asked.append(f"source:{namespace}/{name}")
        return object()

    monkeypatch.setattr(item_links_write.legal_holds, "mirror_owners", owners)
    monkeypatch.setattr(item_links_write.source_access, "active_sources", registered)
    monkeypatch.setattr(item_links_write, "load_relations", registry)
    monkeypatch.setattr(item_links_write.sources_store, "get_source", registry_row)
    return asked


def copy_of(uri: str, sid: str, name: str, **kw: Any) -> DocumentRow:
    """A mirrored copy as a sync writes it: its source's name tag beside its id tag."""
    return doc(
        uri,
        namespace="acl-1",
        tags=["source-kind:design_doc", f"source:{name}", f"source-id:{sid}"],
        **kw,
    )


async def test_mirrored_copy_derives_under_its_registration(
    links: Store, mirrored: list[str]
) -> None:
    unregistered = f"{'1' * 8}-1111-4111-8111-{'1' * 12}"
    other = f"kb://docs/n.md#{unregistered}"
    rows = [
        copy_of(MIRRORED, SID, "drive", refs=["kb://docs/b.md"]),
        copy_of(other, unregistered, "gone"),
    ]
    await on_wave([stored(r) for r in rows])
    # keyed by the registration, its links checked against its namespace's registry, and
    # its registry row read there after the wave
    assert mirrored == ["registrations:team", "registry:team", "source:team/drive"]
    assert links.record(MIRRORED, "acl-1")["source_name"] == SID
    assert list(links.live(MIRRORED, "acl-1")) == [("field:refs", "references", "kb://docs/b.md")]
    # the lookup alias keeps the stored address, suffix and all
    assert links.live_alias_reasons(MIRRORED, "acl-1") == {"kb://docs/m.md": "lookup_form"}
    # a copy no active registration holds is left out
    assert links.record(other, "acl-1") is None


async def test_removing_a_mirrored_source_retracts_its_copies(
    links: Store, mirrored: list[str]
) -> None:
    await on_wave([stored(copy_of(MIRRORED, SID, "drive", refs=["kb://docs/b.md"]))])
    # the record marked pending, then a link, an alias, and the record retracted
    assert await retract_source(MIRROR_SOURCE) == 4
    assert (links.live(MIRRORED, "acl-1"), links.live_alias_reasons(MIRRORED, "acl-1")) == (
        {},
        {},
    )
    assert links.record(MIRRORED, "acl-1")["state"] == "retracted"


# ---- the alias-only route ----


async def _synced_and_declared(links: Store, contributing: None) -> str:
    """An item a source wrote with links of every source class and an `external_key`
    alias, plus a person's link and a `moved` alias of its own."""
    owner = "kb://docs/d.md"
    item = ItemRef(ORG, NS, owner, 1, "docs")
    for asserter in (
        "field:refs",
        "stated:text",
        "extractor:docs/r@1",
        "block:docs/b@1",
        "person:ada",
    ):
        cls = asserter if asserter.startswith("person") else asserter.split(":")[0] + ":"
        await assert_links(
            item,
            [assertion(f"kb://docs/{asserter}.md", from_address=owner, asserter=asserter)],
            asserters=cls,
            writer=PERSON,
        )
    await assert_aliases(
        ORG,
        NS,
        {owner: [AliasAssertion("ext:42", owner, AliasReason.EXTERNAL_KEY)]},
        writer=PERSON,
        reasons=frozenset({AliasReason.EXTERNAL_KEY}),
        source_name="docs",
    )
    await assert_aliases(
        ORG,
        NS,
        {owner: [AliasAssertion("kb://old/d.md", owner, AliasReason.MOVED)]},
        writer=PERSON,
        reasons=frozenset({AliasReason.MOVED}),
    )
    return owner


async def test_unsourced_row_retracts_every_source_class(links: Store, contributing: None) -> None:
    owner = await _synced_and_declared(links, contributing)
    before = len(links.records)
    await on_wave([stored(doc(owner, actor="agent:bot"))])
    assert list(links.live(owner)) == [("person:ada", "references", "kb://docs/person:ada.md")]
    assert links.live_alias_reasons(owner) == {"kb://old/d.md": "moved", owner: "lookup_form"}
    assert len(links.records) == before  # the wave writes no record


async def test_unsourced_repair_retracts_source_links(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = await _synced_and_declared(links, contributing)
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda n: None)
    links.fail["links"] = 1
    await on_wave([stored(doc(owner, actor="agent:bot"))])
    assert links.record(owner)["state"] == "pending"  # the wave failed before its links
    await unsourced(ORG, NS, [doc(owner, actor="agent:bot")])
    assert [asserter for asserter, _, _ in links.live(owner)] == ["person:ada"]
    record = links.record(owner)
    assert (record["state"], record["source_name"]) == ("current", "")


async def test_an_item_a_person_took_from_the_sync_outlives_its_source(
    links: Store, contributing: None
) -> None:
    owner = "kb://docs/d.md"
    await on_wave([stored(doc(owner, refs=["kb://docs/b.md"]))])
    await on_wave([stored(doc(owner, actor="agent:bot", revision=2))])
    # the source's record ends, so the source's removal no longer selects the item
    record = links.record(owner)
    assert (record["state"], record["source_name"], record["revision"]) == ("current", "", 2)
    assert links.live(owner) == {}
    mark = links.mark()
    assert await retract_source(_source()) == 0
    assert links.since(mark) == []
    assert links.live_alias_reasons(owner) == {owner: "lookup_form"}
    # a later edit of the item keeps its record in step and its alias as it is
    mark = links.mark()
    await on_wave([stored(doc(owner, actor="agent:bot", revision=3))])
    assert links.since(mark) == ["records"]
    assert links.record(owner)["revision"] == 3


async def test_pushed_document_owns_its_lookup_alias_once(links: Store) -> None:
    owner = "kb://docs/p.md"
    item = ItemRef(ORG, NS, owner, 1)
    await assert_links(
        item,
        [assertion("kb://docs/x.md", from_address=owner)],
        asserters="person:ada",
        writer=PERSON,
    )
    await assert_aliases(
        ORG,
        NS,
        {owner: [AliasAssertion("kb://old/p.md", owner, AliasReason.MOVED)]},
        writer=PERSON,
        reasons=frozenset({AliasReason.MOVED}),
    )
    mark = links.mark()
    row = doc(owner, actor="agent:bot", tags=())
    await on_wave([stored(row)])
    assert links.since(mark) == ["aliases"]
    assert links.live_alias_reasons(owner) == {"kb://old/p.md": "moved", owner: "lookup_form"}
    assert list(links.live(owner)) == [("person:ada", "references", "kb://docs/x.md")]
    mark = links.mark()
    await on_wave([stored(row)])
    assert links.since(mark) == []


async def test_failed_unsourced_wave_marks_pending(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    links.fail["aliases"] = 1
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda n: None)
    await on_wave([stored(doc("kb://docs/p.md", actor="agent:bot", tags=()))])
    record = links.record("kb://docs/p.md")
    assert (record["state"], record["source_name"]) == ("pending", "")


# ---- retraction ----


async def test_delete_retracts_every_class_and_alias(links: Store, contributing: None) -> None:
    owner = await _synced_and_declared(links, contributing)
    await on_wave([stored(doc(owner, refs=["kb://docs/b.md"]))])
    await on_wave([deleted(doc(owner))])
    assert (links.live(owner), links.live_alias_reasons(owner)) == ({}, {})
    assert links.record(owner)["state"] == "retracted"
    mark = links.mark()
    await on_wave([deleted(doc(owner))])
    assert links.since(mark) == []


def _source() -> KnowledgeSource:
    return KnowledgeSource(org=ORG, namespace=NS, name="docs", kind="web", source_id=SID)


async def test_retract_source_tombstones_the_source_items_once(
    links: Store, contributing: None
) -> None:
    rows = [doc(f"kb://docs/{n}.md", refs=["kb://docs/x.md"]) for n in "de"]
    await on_wave([stored(r) for r in rows])
    links.fail["aliases"] = 1
    with pytest.raises(ConnectionError):
        await retract_source(_source())
    # the records read pending, so the retry selects the same items
    assert {links.record(r.source_uri)["state"] for r in rows} == {"pending"}
    mark = links.mark()
    # the link tombstones of the page the failed call cut go again, should their end rows
    # be lost; then its two aliases and two records
    assert await retract_source(_source()) == 6
    assert links.since(mark) == ["links", "aliases", "records"]
    assert all(
        links.live(r.source_uri) == {} == links.live_alias_reasons(r.source_uri) for r in rows
    )
    assert {links.record(r.source_uri)["state"] for r in rows} == {"retracted"}
    assert {r["actor"] for r in [*links.links, *links.aliases] if r["removed"]} == {
        "ops@example.com"
    }
    mark = links.mark()
    assert await retract_source(_source()) == 0
    assert links.since(mark) == []


async def test_a_failed_removal_leaves_its_items_to_derive_again(
    links: Store, contributing: None, heads: dict[str, DocumentRow]
) -> None:
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    links.fail["aliases"] = 1
    with pytest.raises(ConnectionError):
        await retract_source(_source())
    assert links.live(row.source_uri) == {}  # tombstoned before the alias statement failed
    # the source stays active: its next sync marks the item behind and derives it again
    copies = [{"source_uri": row.source_uri, "revision": "1"}]
    await item_links_write.behind(_source(), copies)
    assert copies[0].get("links_behind") == "1"
    heads[row.source_uri] = row
    assert (await catch_up(_source(), [row.source_uri], lambda: False)).derived == 1
    assert list(links.live(row.source_uri)) == [("field:refs", "references", "kb://docs/x.md")]
    assert links.record(row.source_uri)["state"] == "current"


async def test_retract_source_keeps_explicit_links(links: Store, contributing: None) -> None:
    owner = await _synced_and_declared(links, contributing)
    await on_wave([stored(doc(owner, refs=["kb://docs/b.md"]))])
    await retract_source(_source())
    assert [asserter for asserter, _, _ in links.live(owner)] == ["person:ada"]
    assert links.live_alias_reasons(owner) == {}


async def test_retract_source_retracts_its_own_board_listings_rows_alone(
    links: Store, contributing: None
) -> None:
    """A removal retracts the rows the source's board listings wrote on its items, never
    the rows another source's listing of the board wrote there, whose name starts alike."""
    owner = await _synced_and_declared(links, contributing)
    item = ItemRef(ORG, NS, owner, 1, "docs")
    for asserter in ("board:docs/acme/7", "board:docs-archive/acme/7"):
        to = "kb://boards/acme/7.md"
        await declare(
            item, assertion(to, from_address=owner, asserter=asserter), asserters=asserter
        )
    await on_wave([stored(doc(owner, refs=["kb://docs/b.md"]))])
    await retract_source(_source())
    assert sorted(asserter for asserter, _, _ in links.live(owner)) == [
        "board:docs-archive/acme/7",
        "person:ada",
    ]


async def test_a_wave_racing_a_source_removal_leaves_no_live_row(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = {"docs": True}

    async def registry_row(org: str, namespace: str, name: str, **_: Any) -> Any:
        return object() if active[name] else None

    async def latest(org: str, namespace: str, name: str, **_: Any) -> KnowledgeSource:
        return _source()

    monkeypatch.setattr(item_links_write.sources_store, "get_source", registry_row)
    monkeypatch.setattr(item_links_write.sources_store, "latest_source", latest)
    await on_wave([stored(doc("kb://docs/d.md", refs=["kb://docs/x.md"]))])
    await retract_source(_source())  # the removal's first call
    # (a) a wave of a turn still running writes between the two calls
    await on_wave([stored(doc("kb://docs/e.md", refs=["kb://docs/x.md"]))])
    active["docs"] = False  # the registry row is retired
    await retract_source(_source())  # the removal's second call
    # (b) a wave writes after the second call: its own check retracts what it wrote
    await on_wave([stored(doc("kb://docs/f.md", refs=["kb://docs/x.md"]))])
    for n in "def":
        uri = f"kb://docs/{n}.md"
        assert (links.live(uri), links.live_alias_reasons(uri)) == ({}, {})
        assert links.record(uri)["state"] == "retracted"


async def test_a_late_retraction_is_cut_inside_its_claims_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late retraction that outlasts its share of what is left of the claim's block
    raises TimeoutError, an Exception its caller handles, while the block is still open;
    outside a claim it runs to its end."""

    async def slow(src: KnowledgeSource) -> int:
        await asyncio.sleep(3600)  # a namespace too large for the block
        return 0

    async def quick(src: KnowledgeSource) -> int:
        return 4

    monkeypatch.setattr(item_links_write, "retract_source", slow)
    end = time.monotonic() + 60
    async with asyncio.timeout(60):  # the claim's block
        with rmt_carry.under_lease(end), pytest.raises(TimeoutError):
            await item_links_write.retract_late(_source(), share=0.001)  # 60 ms of it
        assert time.monotonic() < end - 30
    monkeypatch.setattr(item_links_write, "retract_source", quick)
    assert await item_links_write.retract_late(_source(), share=0.001) == 4


async def test_a_wave_writing_after_a_removals_first_pass_is_left_to_its_second(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wave that read its item before the removal's first pass and wrote its rows after
    it ends `current`, its record versioned when written, so the second pass selects the
    item and tombstones the rows the first one never read."""
    uri = "kb://docs/d.md"
    await on_wave([stored(doc(uri, refs=["kb://docs/x.md"]))])
    write_links = store.insert_links

    async def after_the_first_pass(rows: list[dict[str, Any]], **kw: Any) -> None:
        monkeypatch.setattr(store, "insert_links", write_links)
        await retract_source(_source())  # the removal's first pass runs whole meanwhile
        await write_links(rows, **kw)

    monkeypatch.setattr(store, "insert_links", after_the_first_pass)
    await on_wave([stored(doc(uri, refs=["kb://docs/y.md"], revision=2))])
    assert list(links.live(uri)) == [("field:refs", "references", "kb://docs/y.md")]
    assert links.record(uri)["state"] == "current"
    await retract_source(_source())  # the second pass, under the lease
    assert (links.live(uri), links.live_alias_reasons(uri)) == ({}, {})
    assert links.record(uri)["state"] == "retracted"


async def test_a_refused_removal_leaves_a_racing_waves_item_to_derive_again(
    links: Store, contributing: None, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wave that read its unchanged item before the removal's first pass and wrote its
    `current` record after it stands over tombstoned rows. The removal, refused, marks
    the source's `current` records pending, so the source's next turn marks the item
    behind and derives it again."""
    uri = "kb://docs/d.md"
    await on_wave([stored(doc(uri, refs=["kb://docs/x.md"]))])
    read_records = store.derivation_records

    async def then_the_first_pass(*args: Any, **kw: Any) -> dict[str, DerivationRecord]:
        monkeypatch.setattr(store, "derivation_records", read_records)
        read = await read_records(*args, **kw)  # the wave's last read
        await retract_source(_source())  # the removal's first pass runs whole meanwhile
        return read

    monkeypatch.setattr(store, "derivation_records", then_the_first_pass)
    row = doc(uri, refs=["kb://docs/x.md"], revision=2)
    await on_wave([stored(row)])
    assert (links.live(uri), links.record(uri)["state"]) == ({}, "current")
    copies = [{"source_uri": uri, "revision": "2"}]
    await item_links_write.behind(_source(), copies)
    assert "links_behind" not in copies[0]  # current at its revision: nothing derives it
    await item_links_write.mark_source_pending(_source())  # the removal is refused
    await item_links_write.behind(_source(), copies)
    assert copies[0].get("links_behind") == "1"
    heads[uri] = row
    assert (await catch_up(_source(), [uri], lambda: False)).derived == 1
    assert list(links.live(uri)) == [("field:refs", "references", "kb://docs/x.md")]
    assert links.live_alias_reasons(uri) == {uri: "lookup_form"}
    assert links.record(uri)["state"] == "current"


def _retired_past_any_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """The source `docs` retired, and a retraction of it that outlasts any claim's block,
    which a wave cuts at a share of 5 ms of a 5 s block."""

    async def registry_row(org: str, namespace: str, name: str, **_: Any) -> Any:
        return None

    async def latest(org: str, namespace: str, name: str, **_: Any) -> KnowledgeSource:
        return _source()

    async def slow(src: KnowledgeSource) -> int:
        await asyncio.sleep(3600)
        return 0

    monkeypatch.setattr(item_links_write.sources_store, "get_source", registry_row)
    monkeypatch.setattr(item_links_write.sources_store, "latest_source", latest)
    monkeypatch.setattr(item_links_write, "retract_source", slow)
    monkeypatch.setattr(item_links_write, "WAVE_RETRACT_SHARE", 0.001)


async def test_a_waves_cut_late_retraction_runs_after_its_other_documents(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wave's retraction of a source removed meanwhile is its last step: cut inside its
    claim's block, it leaves the wave's deleted document retracted and its pushed one
    aliased, and every record of the wave reads pending."""
    old = doc("kb://docs/old.md", refs=["kb://docs/x.md"])
    await on_wave([stored(old)])
    _retired_past_any_block(monkeypatch)
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    new = doc("kb://docs/new.md", refs=["kb://docs/x.md"])
    pushed = doc("kb://docs/p.md", actor="agent:bot", tags=())
    async with asyncio.timeout(5):  # the claim's block
        with rmt_carry.under_lease(time.monotonic() + 5):
            await on_wave([stored(new), stored(pushed), deleted(old)])
    assert (links.live(old.source_uri), links.live_alias_reasons(old.source_uri)) == ({}, {})
    assert links.live_alias_reasons(pushed.source_uri) == {pushed.source_uri: "lookup_form"}
    assert deferred == [3]
    assert {links.record(r.source_uri)["state"] for r in (new, pushed, old)} == {"pending"}


# ---- the sync's catch-up ----


@pytest.fixture
def heads(monkeypatch: pytest.MonkeyPatch) -> dict[str, DocumentRow]:
    """The documents' newest rows the catch-up reads under claims that are always free."""
    found: dict[str, DocumentRow] = {}

    async def newest(org: str, namespace: str, uris: list[str], **_: Any) -> list[DocumentRow]:
        return [found[u] for u in uris if u in found]

    @asynccontextmanager
    async def free(*_: Any, **__: Any) -> AsyncIterator[bool]:
        yield True

    monkeypatch.setattr(item_links_write.documents_store, "get_many_by_uris", newest)
    monkeypatch.setattr(item_links_write, "claim_sources", free)
    return found


async def test_catch_up_derives_live_copies_and_retracts_a_gone_head(
    links: Store, contributing: None, heads: dict[str, DocumentRow]
) -> None:
    live, gone = (
        doc("kb://docs/d.md", refs=["kb://docs/x.md"]),
        doc("kb://docs/e.md", refs=["kb://docs/y.md"]),
    )
    await on_wave([stored(gone)])
    links.records.append(
        {**links.records[-1], "state": "pending", "version": links.records[-1]["version"] + 1}
    )
    heads.update({live.source_uri: live, gone.source_uri: doc(gone.source_uri, deleted=True)})
    src = _source()
    assert (await catch_up(src, [live.source_uri, gone.source_uri], lambda: False)).derived == 1
    assert links.record(live.source_uri)["state"] == "current"
    assert (links.live(gone.source_uri), links.record(gone.source_uri)["state"]) == (
        {},
        "retracted",
    )
    mark = links.mark()
    await catch_up(src, [live.source_uri, gone.source_uri], lambda: False)
    assert links.since(mark) == []


async def test_a_catch_ups_cut_late_retraction_runs_after_its_gone_heads(
    links: Store, contributing: None, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    live, gone = (
        doc("kb://docs/d.md", refs=["kb://docs/x.md"]),
        doc("kb://docs/e.md", refs=["kb://docs/y.md"]),
    )
    await on_wave([stored(gone)])
    _retired_past_any_block(monkeypatch)
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    heads.update({live.source_uri: live, gone.source_uri: doc(gone.source_uri, deleted=True)})
    async with asyncio.timeout(5):  # the claim's block
        with rmt_carry.under_lease(time.monotonic() + 5):
            assert (await catch_up(_source(), list(heads), lambda: False)).derived == 0
    assert links.live(gone.source_uri) == {}
    # as a failed document wave's, every copy's record reads pending
    assert {links.record(r.source_uri)["state"] for r in (live, gone)} == {"pending"}
    assert deferred == [2]


async def test_catch_up_stops_once_the_pass_is_spent(
    links: Store, heads: dict[str, DocumentRow]
) -> None:
    heads.update({f"kb://docs/{n}.md": doc(f"kb://docs/{n}.md") for n in range(150)})
    # the pass is spent once the first wave has written its copies' records
    done = await catch_up(_source(), list(heads), lambda: bool(links.records))
    assert done == (100, list(heads)[100:], [])


@pytest.mark.parametrize("why", ["gate_closed", "no_home"])
async def test_catch_up_that_runs_no_wave_answers_every_copy_unreached(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """A gate that reads closed, as on a failed fleet read, or a source whose copies have
    no home, derives nothing and names every copy asked, once, as not reached, so a
    caller that walked past them keeps them for a later pass."""
    heads.update({f"kb://docs/{n}.md": doc(f"kb://docs/{n}.md") for n in range(3)})

    async def closed(*_: Any) -> Any:
        return "" if why == "no_home" else False

    monkeypatch.setattr(item_links_write, "home_of" if why == "no_home" else "links_open", closed)
    done = await catch_up(_source(), [*heads, "kb://docs/0.md"], lambda: False)
    assert done == (0, list(heads), [])
    assert links.calls == []


async def test_catch_up_leaves_the_copies_past_its_waves_to_a_later_turn(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_links_write, "CATCH_UP_WAVES", 2)
    heads.update({f"kb://docs/{n}.md": doc(f"kb://docs/{n}.md") for n in range(250)})
    done = await catch_up(_source(), list(heads), lambda: False)
    assert done == (200, list(heads)[200:], [])
    assert links.record("kb://docs/249.md") is None
    assert (await catch_up(_source(), list(heads)[200:], lambda: False)).derived == 50


async def test_a_wave_that_fails_defers_its_copies_and_keeps_the_ones_before_it(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copies a wave derived before a later one failed are answered, and only the
    failed wave's copies and those after it are counted deferred: not the first wave's
    copy whose head was deleted, which it retracted. The answer names the failure and the
    failed wave's copies apart from those after it."""
    heads.update({f"kb://docs/{n:03}.md": doc(f"kb://docs/{n:03}.md") for n in range(250)})
    heads["kb://docs/000.md"] = doc("kb://docs/000.md", deleted=True)
    deferred: list[int] = []
    read = item_links_write.documents_store.get_many_by_uris
    calls = 0

    async def second_fails(*a: Any, **kw: Any) -> list[DocumentRow]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ConnectionError("store unavailable")
        return await read(*a, **kw)

    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    monkeypatch.setattr(item_links_write.documents_store, "get_many_by_uris", second_fails)
    done = await catch_up(_source(), list(heads), lambda: False)
    assert done.derived == 99 and deferred == [150]
    [(wave, error)] = done.failed
    assert (wave, done.left) == (list(heads)[100:200], list(heads)[200:])
    assert isinstance(error, ConnectionError)


def _fails_on(monkeypatch: pytest.MonkeyPatch, failing: Callable[[str], bool]) -> list[int]:
    """A contributor that raises on the text of each item `failing` names, as it would at
    every turn; the copies counted deferred are answered."""

    def contribute(i: DeriveInput) -> Contribution:
        if failing(i.owner_address):
            raise ValueError("a text this step cannot read")
        return Contribution()

    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    monkeypatch.setattr(
        item_links_write, "_CONTRIBUTORS", (Contributor("links", ("field:",), contribute),)
    )
    return deferred


async def test_a_wave_no_retry_would_pass_is_split_until_the_failing_copy_is_alone(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A contributor that fails on one item's text fails its wave the same way at every
    turn: the wave is split in halves until that copy is alone, so it alone reads pending,
    counts the derive that failed alone and is counted deferred, and its wave's other
    copies and the waves after it are derived. The answer names that copy's wave of one
    with its failure."""
    heads.update({f"kb://docs/{n:03}.md": doc(f"kb://docs/{n:03}.md") for n in range(250)})
    deferred = _fails_on(monkeypatch, lambda uri: uri == "kb://docs/042.md")
    done = await catch_up(_source(), list(heads), lambda: False)
    assert (done.derived, done.left, deferred) == (249, [], [1])
    [(wave, error)] = done.failed
    assert wave == ["kb://docs/042.md"] and isinstance(error, ValueError)
    states = {uri: links.record(uri)["state"] for uri in heads}
    assert {uri for uri, state in states.items() if state != "current"} == {"kb://docs/042.md"}
    assert states["kb://docs/042.md"] == "pending"
    assert {uri for uri in heads if Store.failed_alone(links.record(uri))} == {"kb://docs/042.md"}


async def test_a_split_waves_halves_count_against_the_turns_waves(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each half of a split wave is a wave of the turn's CATCH_UP_WAVES, run before the
    next wave, so a failure on every item costs a turn no more than its waves: the first
    wave's copies read pending, those its halves left alone are set aside, the halves left
    without a wave are counted deferred, and the waves after it wait for a later turn. The
    answer names each copy set aside as a failed wave of one, and every other copy as not
    reached, in address order."""
    heads.update({f"kb://docs/{n:03}.md": doc(f"kb://docs/{n:03}.md") for n in range(250)})
    deferred = _fails_on(monkeypatch, lambda uri: True)
    read, attempts = item_links_write.documents_store.get_many_by_uris, 0

    async def counted(*a: Any, **kw: Any) -> list[DocumentRow]:
        nonlocal attempts
        attempts += 1
        return await read(*a, **kw)

    monkeypatch.setattr(item_links_write.documents_store, "get_many_by_uris", counted)
    done = await catch_up(_source(), list(heads), lambda: False)
    assert (attempts, sum(deferred)) == (item_links_write.CATCH_UP_WAVES, 100)
    first, rest = list(heads)[:100], list(heads)[100:]
    assert (done.derived, done.left) == (0, first[8:] + rest)
    assert [wave for wave, _e in done.failed] == [[uri] for uri in first[:8]]
    assert {links.record(uri)["state"] for uri in first} == {"pending"}
    assert {uri for uri in first if Store.failed_alone(links.record(uri))} == set(first[:8])
    assert all(links.record(uri) is None for uri in rest)


async def _sync_turn(heads: dict[str, DocumentRow]) -> int:
    """A turn of a source that marks its copies behind: it lists the copies `behind`
    marks, then catches up."""
    copies = [{"source_uri": uri, "revision": str(r.revision)} for uri, r in heads.items()]
    await item_links_write.behind(_source(), copies)
    listed = [c["source_uri"] for c in copies if c.get("links_behind")]
    return (await catch_up(_source(), listed, lambda: False)).derived


async def test_copies_that_always_fail_are_set_aside_and_the_next_turn_derives_the_rest(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copies that always fail at the front of the address order lead the first turn's
    first wave, whose halves take its waves and set eight of them aside. The next turn
    lists neither those nor the copies derived, sets the last two aside and derives the
    rest, and the turn after it has nothing to derive: only the failing copies stay
    pending."""
    heads.update({f"kb://docs/{n:03}.md": doc(f"kb://docs/{n:03}.md") for n in range(250)})
    failing = {f"kb://docs/{n:03}.md" for n in range(10)}
    _fails_on(monkeypatch, failing.__contains__)
    assert [await _sync_turn(heads) for _ in range(3)] == [0, 240, 0]
    states = {uri: links.record(uri)["state"] for uri in heads}
    assert {uri for uri, state in states.items() if state != "current"} == failing
    assert {states[uri] for uri in failing} == {"pending"}
    assert all(Store.failed_alone(links.record(uri)) for uri in failing)


async def test_a_backlog_with_a_failing_copy_in_every_wave_is_derived_past_them(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """2,500 items read pending, one in each run of 100 of the first 2,000 always failing:
    every wave of the first read fails. Each turn sets aside a failing copy or two and
    derives the halves without one, and later turns read past those set aside, so the
    backlog drains: every other item is derived, those past the first 2,000 among them,
    and the next turn reads nothing to derive."""
    rows = [doc(f"kb://docs/{n:04}.md") for n in range(2500)]
    await on_wave([stored(r) for r in rows])
    links.records += [
        {**r, "state": "pending", "version": r["version"] + 1}
        for r in links.newest_records().values()
    ]
    heads.update({r.source_uri: r for r in rows})
    failing = {rows[n].source_uri for n in range(50, 2000, 100)}
    _fails_on(monkeypatch, failing.__contains__)
    derived = [(await catch_up(_source(), [], lambda: False)).derived for _ in range(17)]
    assert all(derived[:-1]) and derived[-1] == 0 and sum(derived) == 2480
    left = {uri: r for (_, _, uri), r in links.newest_records().items() if r["state"] != "current"}
    assert left.keys() == failing
    assert all(r["state"] == "pending" and Store.failed_alone(r) for r in left.values())


async def test_a_listed_waves_halves_run_before_the_pending_items_are_read(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listed wave that fails on one copy is split and its halves run before the next
    wave: the pending items are read for the waves the halves leave, and the copy set
    aside is not read among them."""
    monkeypatch.setattr(item_links_write, "CATCH_UP_WAVES", 6)
    rows = [doc(f"kb://docs/{n:03}.md") for n in range(400)]
    await on_wave([stored(r) for r in rows[100:]])
    for r in rows[100:]:
        record = links.record(r.source_uri)
        links.records.append({**record, "state": "pending", "version": record["version"] + 1})
    heads.update({r.source_uri: r for r in rows})
    _fails_on(monkeypatch, lambda uri: uri == "kb://docs/001.md")
    listed = [r.source_uri for r in rows[:4]]
    # the listed wave, its two halves, the halves of the failing one, then one pending wave
    assert (await catch_up(_source(), listed, lambda: False)).derived == 103
    assert links.pending_reads == [(NS, "docs", 104)]
    states = [links.record(r.source_uri)["state"] for r in rows[:4] + rows[100:]]
    assert states[:4] == ["current", "pending", "current", "current"]
    assert set(states[4:104]) == {"current"} and set(states[104:]) == {"pending"}


async def test_a_copy_set_aside_is_tried_again_once_its_retry_time_has_passed(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy whose derive failed alone is neither listed behind at its revision nor read
    pending until FAILED_RETRY_S has passed; a new revision is behind at once. Then a
    build that no longer fails on it derives it."""
    row = doc("kb://docs/d.md")
    heads[row.source_uri] = row
    failing = {row.source_uri}
    _fails_on(monkeypatch, failing.__contains__)
    assert (await catch_up(_source(), [row.source_uri], lambda: False)).derived == 0
    assert Store.failed_alone(links.record(row.source_uri))
    copies = [
        {"source_uri": row.source_uri, "revision": "1"},
        {"source_uri": row.source_uri, "revision": "2"},
    ]
    await item_links_write.behind(_source(), copies)
    assert [c.get("links_behind", "") for c in copies] == ["", "1"]
    mark = links.mark()
    assert (await catch_up(_source(), [], lambda: False)).derived == 0
    assert links.since(mark) == []
    failing.clear()
    monkeypatch.setattr(item_links_write, "FAILED_RETRY_S", 0)
    copies = [{"source_uri": row.source_uri, "revision": "1"}]
    await item_links_write.behind(_source(), copies)
    assert copies[0].get("links_behind") == "1"
    assert (await catch_up(_source(), [], lambda: False)).derived == 1
    record = links.record(row.source_uri)
    assert (record["state"], Store.failed_alone(record)) == ("current", False)


async def test_a_failed_catch_up_defers_each_copy_once(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    deferred: list[int] = []

    async def down(*_: Any, **__: Any) -> list[DocumentRow]:
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    monkeypatch.setattr(item_links_write.documents_store, "get_many_by_uris", down)
    uris = ["kb://docs/d.md", "kb://docs/d.md", "kb://docs/e.md"]
    assert (await catch_up(_source(), uris, lambda: False)).derived == 0
    assert deferred == [2]


async def test_catch_up_names_a_copy_only_a_fetch_makes_whole_from_its_waves_heads(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy a strip rule the profile no longer holds stripped lacks text only the
    upstream holds: its wave names it for a fetch from the heads it read and derives it,
    and a profile without strip rules reads no copy's metadata besides."""
    stripped = doc("kb://docs/d.md").model_copy(
        update={"metadata": json.dumps({STRIPPED_BY_KEY: ["footer@0123abcd"]})}
    )
    heads.update({r.source_uri: r for r in (stripped, doc("kb://docs/e.md"))})
    metadata_reads: list[list[str]] = []

    async def head_columns(org: str, ns: str, uris: list[str], *_: Any, **__: Any) -> Any:
        metadata_reads.append(uris)
        return {}

    monkeypatch.setattr(item_links_write.documents_store, "head_columns", head_columns)
    refetch: list[str] = []
    done = await catch_up(_source(), list(heads), lambda: False, refetch=refetch)
    assert done.derived == 2
    assert refetch == [stripped.source_uri] and metadata_reads == []


async def test_a_failed_wave_names_no_copy_for_a_fetch(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy only a fetch makes whole is named once its wave is derived: a wave that
    fails answers it among its failures, and the turn that derives it names it."""
    stripped = doc("kb://docs/d.md").model_copy(
        update={"metadata": json.dumps({STRIPPED_BY_KEY: ["footer@0123abcd"]})}
    )
    heads[stripped.source_uri] = stripped

    def fails(i: DeriveInput) -> Contribution:
        raise ValueError("a text this step cannot read")

    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda _: None)
    monkeypatch.setattr(
        item_links_write, "_CONTRIBUTORS", (Contributor("links", ("field:",), fails),)
    )
    refetch: list[str] = []
    done = await catch_up(_source(), list(heads), lambda: False, refetch=refetch)
    assert done.derived == 0 and refetch == []
    [(wave, error)] = done.failed
    assert wave == [stripped.source_uri] and isinstance(error, ValueError)


async def test_behind_marks_copies_whose_record_is_not_current(
    links: Store, contributing: None
) -> None:
    await on_wave([stored(doc("kb://docs/d.md")), stored(doc("kb://docs/e.md"))])
    copies = [
        {"source_uri": "kb://docs/d.md", "revision": "1"},
        {"source_uri": "kb://docs/e.md", "revision": "2"},
        {"source_uri": "kb://docs/f.md", "revision": "1"},
    ]
    await item_links_write.behind(_source(), copies)
    assert [c.get("links_behind", "") for c in copies] == ["", "1", "1"]


async def test_catch_up_retracts_a_copy_deleted_in_a_failed_wave_by_its_record(
    links: Store, contributing: None, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy deleted in a wave that failed keeps its rows under a pending record named by
    the row before it, and no listing names it again: the source's next catch-up finds it
    by that record and retracts it by the deleted row, once."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    links.fail["links"] = 1  # the deletion's tombstones
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda n: None)
    await on_wave([deleted(row)])
    assert list(links.live(row.source_uri)) == [("field:refs", "references", "kb://docs/x.md")]
    assert links.record(row.source_uri)["state"] == "pending"
    heads[row.source_uri] = doc(row.source_uri, deleted=True)
    assert (await catch_up(_source(), [], lambda: False)).derived == 0
    assert (links.live(row.source_uri), links.live_alias_reasons(row.source_uri)) == ({}, {})
    assert links.record(row.source_uri)["state"] == "retracted"
    mark = links.mark()
    await catch_up(_source(), [], lambda: False)
    assert links.since(mark) == []


async def test_catch_up_takes_pending_items_after_the_listed_copies_within_its_waves(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The items whose record reads pending follow the listed copies' waves, in address
    order, as many as the waves they leave hold; those past them wait for a later turn."""
    monkeypatch.setattr(item_links_write, "CATCH_UP_WAVES", 2)
    rows = [doc(f"kb://docs/{n:03}.md") for n in range(250)]
    await on_wave([stored(r) for r in rows])
    for r in rows:
        record = links.record(r.source_uri)
        links.records.append({**record, "state": "pending", "version": record["version"] + 1})
    heads.update({r.source_uri: r for r in rows})
    # one listed copy takes the first wave; the second holds 100 pending items besides it
    assert (await catch_up(_source(), [rows[-1].source_uri], lambda: False)).derived == 101
    assert links.pending_reads == [(NS, "docs", 101)]
    states = [links.record(r.source_uri)["state"] for r in rows]
    assert states[-1] == "current"
    assert states[:100] == ["current"] * 100 and set(states[100:-1]) == {"pending"}
    assert (await catch_up(_source(), [], lambda: False)).derived == 149
    assert links.pending_reads[1:] == [(NS, "docs", 200)]
    assert {links.record(r.source_uri)["state"] for r in rows} == {"current"}


async def test_the_listed_copies_are_derived_whatever_the_pending_read_does(
    links: Store, heads: dict[str, DocumentRow], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listed copies' waves run first: a spent pass, waves with no room or a caller
    that reads them itself (`pending=False`) leave the pending items unread, and a pending
    read that fails defers nothing already derived."""
    rows = [doc(f"kb://docs/{n:03}.md") for n in range(3)]
    heads.update({r.source_uri: r for r in rows})
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    # the pass is spent once the listed copy's wave has written its record
    done = await catch_up(_source(), [rows[0].source_uri], lambda: bool(links.records))
    assert done.derived == 1
    monkeypatch.setattr(item_links_write, "CATCH_UP_WAVES", 1)
    assert (await catch_up(_source(), [rows[1].source_uri], lambda: False)).derived == 1
    assert links.pending_reads == []

    async def down(*_: Any, **__: Any) -> list[str]:
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(item_links_write, "CATCH_UP_WAVES", 20)
    done = await catch_up(_source(), [rows[2].source_uri], lambda: False, pending=False)
    assert done == (1, [], []) and links.pending_reads == []
    monkeypatch.setattr(store, "pending_items", down)
    assert (await catch_up(_source(), [rows[2].source_uri], lambda: False)).derived == 1
    assert {links.record(r.source_uri)["state"] for r in rows} == {"current"}
    assert deferred == []


async def test_a_mirrored_sources_catch_up_reads_its_pending_items_by_id_in_its_mirror(
    links: Store,
    mirrored: list[str],
    heads: dict[str, DocumentRow],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirrored copy's record carries its source's id and lives in the mirror, so the
    catch-up reads the pending items there by that id, and retracts a copy deleted in a
    failed wave in the mirror."""
    row = copy_of(MIRRORED, SID, "drive", refs=["kb://docs/b.md"])
    await on_wave([stored(row)])
    links.fail["links"] = 1  # the deletion's tombstones
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda n: None)
    await on_wave([deleted(row)])
    assert links.record(MIRRORED, "acl-1")["state"] == "pending"
    heads[MIRRORED] = copy_of(MIRRORED, SID, "drive", deleted=True)
    assert (await catch_up(MIRROR_SOURCE, [], lambda: False)).derived == 0
    assert links.pending_reads == [("acl-1", SID, 2000)]
    assert (links.live(MIRRORED, "acl-1"), links.live_alias_reasons(MIRRORED, "acl-1")) == (
        {},
        {},
    )
    assert links.record(MIRRORED, "acl-1")["state"] == "retracted"


# ---- the governance pass over the sources removed in the last day ----

WIKI = KnowledgeSource(
    org=ORG, namespace=NS, name="wiki", kind="web", source_id="5c1d7e2a-3b4f-4a6e-9d8c-7b6a5f4e3d21"
)


class _States:
    """Sync states as `store.write_state` writes them, `store.read_states` reads them back
    and `store.read_removal_marks` reads their removal marks, a state written for another
    source id being none as in Postgres, or with `by_id` off read by name alone as on
    ClickHouse; `reads` holds the namespace of each state read and the org of each marks
    read. `cursors` holds the worker cursor rows a `Cursor` keeps, by state namespace and
    key. The namespace's sources lease is always free."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, str]] = {}
        self.reads: list[str] = []
        self.by_id = True
        self.cursors: dict[tuple[str, str], str] = {}

        async def cursor(name: str, *, namespace: str) -> str:
            return self.cursors.get((namespace, name), "")

        async def set_cursor(name: str, value: str, *, namespace: str) -> None:
            self.cursors[(namespace, name)] = value

        @asynccontextmanager
        async def free(*_: Any, **__: Any) -> AsyncIterator[None]:
            yield

        monkeypatch.setattr(source_ops.store, "read_states", self.read)
        monkeypatch.setattr(source_ops.store, "read_removal_marks", self.read_marks)
        monkeypatch.setattr(source_ops.store, "write_state", self.write)
        monkeypatch.setattr(source_ops, "sources_lease", free)
        monkeypatch.setattr(memory_links, "link_cursor", cursor)
        monkeypatch.setattr(memory_links, "set_link_cursor", set_cursor)

    def _state(self, org: str, namespace: str, name: str, sid: str) -> dict[str, str] | None:
        row = self.rows.get((org, namespace, name))
        if row is None or (self.by_id and row["source_id"] != sid):
            return None
        return {"state_value": row["state_value"], "detail": row["detail"]}

    async def read(
        self, org: str, namespace: str, sources: Any, **_: Any
    ) -> dict[str, dict[str, str]]:
        self.reads.append(namespace)
        return {
            name: state
            for name, sid in sources.items()
            if (state := self._state(org, namespace, name, sid)) is not None
        }

    async def read_marks(
        self, org: str, sources: Any, **_: Any
    ) -> dict[tuple[str, str], dict[str, Any]]:
        self.reads.append(org)
        marks = {}
        for (namespace, name), sid in sources.items():
            state = self._state(org, namespace, name, sid)
            mark = json.loads(state["detail"]).get(REMOVAL_MARK) if state else None
            if isinstance(mark, dict):
                marks[(namespace, name)] = mark
        return marks

    async def write(
        self,
        org: str,
        namespace: str,
        name: str,
        *,
        source_id: str,
        state_value: str,
        detail: dict[str, Any],
        **_: Any,
    ) -> None:
        self.rows[(org, namespace, name)] = {
            "source_id": source_id,
            "state_value": state_value,
            "detail": json.dumps(detail),
        }

    def removal(self, src: KnowledgeSource) -> RemovalMark | None:
        """`src`'s removal's mark as its sync state holds it."""
        row = self.rows.get((src.org, src.namespace, src.name))
        return removal_mark(
            json.loads(row["detail"]).get(REMOVAL_MARK) if row else None, src.source_id
        )


@pytest.fixture
def states(monkeypatch: pytest.MonkeyPatch) -> _States:
    return _States(monkeypatch)


async def _retired(
    monkeypatch: pytest.MonkeyPatch,
    states: _States,
    *removed: KnowledgeSource,
    busy: bool = False,
    marked: Sequence[KnowledgeSource] | None = None,
) -> list[str]:
    """`removed`, newest row first, are the sources retired in the last day, and no active
    source holds their names; each of `marked` (all of them unless given) carries the
    removal's mark as the removal writes it in `states`, removed in the order given a
    minute apart, the last a minute ago, and `states.reads` then holds the pass's reads
    only; their namespaces are active and no erasure is open. The turn leases the pass
    takes are recorded in the list answered, each followed by "<name>: left to expire"
    when the pass let it expire; they are free, or with `busy` held by a turn still
    running."""
    marked = removed if marked is None else marked
    now = datetime.now(UTC)
    for i, src in enumerate(marked):
        await source_ops._mark_removed(src, now - timedelta(minutes=len(marked) - i))
    states.reads.clear()
    taken: list[str] = []

    async def since(after: datetime, **_: Any) -> list[KnowledgeSource]:
        return list(removed)

    async def no_source(org: str, namespace: str, name: str, **_: Any) -> None:
        return None

    async def none_inactive(pairs: Any, **_: Any) -> set[tuple[str, str]]:
        return set()

    async def no_erasure(org: str, **_: Any) -> list[dict[str, Any]]:
        return []

    @asynccontextmanager
    async def turn(name: str, **_: Any) -> AsyncIterator[Any]:
        taken.append(name)
        if busy:
            raise leases.LeaseBusy(name)
        yield SimpleNamespace(let_expire=lambda: taken.append(f"{name}: left to expire"))

    monkeypatch.setattr(source_governance.store, "retired_since", since)
    monkeypatch.setattr(source_governance.store, "get_source", no_source)
    monkeypatch.setattr(source_governance.store, "inactive_namespaces", none_inactive)
    monkeypatch.setattr(source_governance.ledger_reads, "open_namespace_erasures", no_erasure)
    monkeypatch.setattr(source_governance.leases, "cluster_lease", turn)
    return taken


def _budget(seconds: float = 60.0) -> PassBudget:
    return PassBudget(time.monotonic(), time.monotonic() + seconds)


def _spent_after(monkeypatch: pytest.MonkeyPatch, retractions: int) -> PassBudget:
    """A pass budget that runs out once `retractions` retractions have returned."""
    budget, returned = _budget(), 0
    retract = item_links_write.retract_source

    async def counted(src: KnowledgeSource) -> int:
        nonlocal returned
        written = await retract(src)
        returned += 1
        if returned >= retractions:
            budget.stop_after = time.monotonic()
        return written

    monkeypatch.setattr(item_links_write, "retract_source", counted)
    return budget


async def _governance_pass(budget: PassBudget | None = None) -> source_governance.Tally:
    tally = source_governance.Tally()
    await source_governance._retired_links(budget or _budget(), tally, PassReads())
    return tally


def _probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names of the sources the pass probes for items, in order."""
    probed: list[str] = []
    holds = item_links_write.holds_items

    async def probe(src: KnowledgeSource) -> bool:
        probed.append(src.name)
        return await holds(src)

    monkeypatch.setattr(item_links_write, "holds_items", probe)
    return probed


async def test_a_governance_pass_retracts_what_a_racing_wave_left_under_a_removed_source(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """A wave that wrote after the removal's first pass and read the registry before the
    source was retired leaves its rows under a `current` record, which a failed or cut
    late pass never reached. The next governance pass finds the source among those
    removed in the last day and retracts them under its turn lease, then records the
    removal's repair done: the pass after it reads the mark only, writes nothing, probes
    nothing and takes no lease."""
    racing = doc("kb://docs/e.md", refs=["kb://docs/x.md"])
    await on_wave([stored(doc("kb://docs/d.md", refs=["kb://docs/x.md"]))])
    await retract_source(_source())  # the removal's first pass
    await on_wave([stored(racing)])  # its registry check reads the source still active
    assert links.record(racing.source_uri)["state"] == "current"
    taken = await _retired(monkeypatch, states, _source())  # retired; its late pass failed
    probed = _probes(monkeypatch)
    tally = await _governance_pass()
    assert (links.live(racing.source_uri), links.live_alias_reasons(racing.source_uri)) == ({}, {})
    assert links.record(racing.source_uri)["state"] == "retracted"
    assert (tally.retired_links, tally.behind) == (1, False)
    assert (taken, probed) == ([turn_lease_name(ORG, NS, "docs")], ["docs"])
    assert (mark := states.removal(_source())) is not None and mark.done
    write, read = links.mark(), len(states.reads)
    again = await _governance_pass()
    assert (links.since(write), again.retired_links, taken[1:], probed[1:]) == ([], 0, [], [])
    assert states.reads[read:] == [ORG]  # one keyed read of the org's marks


async def test_a_removed_source_that_holds_nothing_is_marked_done_after_one_probe(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """A removal whose late pass finished leaves nothing: the first pass probes the
    source once under its turn lease, retracts nothing and records the repair done, so
    the passes after it neither probe it nor take its lease."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    await retract_source(_source())  # the removal's passes, both finished
    taken = await _retired(monkeypatch, states, _source())
    probed = _probes(monkeypatch)
    write = links.mark()
    first = await _governance_pass()
    assert (first.retired_links, first.behind, links.since(write)) == (0, False, [])
    assert (taken, probed) == ([turn_lease_name(ORG, NS, "docs")], ["docs"])
    assert (mark := states.removal(_source())) is not None and mark.done
    again = await _governance_pass()
    assert (again.retired_links, again.behind, taken[1:], probed[1:]) == (0, False, [], [])


async def test_a_retired_sources_pass_is_bounded_and_leaves_the_rest_behind(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """A source starts only while the pass has budget, a source whose turn still runs is
    left, and a retraction is cut at the budget's end: each marks the pass behind, and the
    rows it did not reach stay live, their removal's mark open, for the next pass."""
    docs = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    wiki = doc("kb://wiki/w.md", tags=("source:wiki",), refs=["kb://docs/x.md"])
    await on_wave([stored(docs), stored(wiki)])
    await _retired(monkeypatch, states, _source(), WIKI)
    spent = await _governance_pass(_spent_after(monkeypatch, 1))  # docs, removed first
    assert links.live(docs.source_uri) == {} and links.live(wiki.source_uri) != {}
    assert (spent.retired_links, spent.behind) == (1, True)
    assert (mark := states.removal(WIKI)) is not None and not mark.done

    taken = await _retired(monkeypatch, states, WIKI, busy=True)
    busy = await _governance_pass()
    assert links.live(wiki.source_uri) != {}
    assert (busy.retired_links, busy.behind, taken) == (0, True, [turn_lease_name(ORG, NS, "wiki")])

    async def slow(src: KnowledgeSource) -> int:
        await asyncio.sleep(3600)  # a source too large for what the pass has left
        return 0

    taken = await _retired(monkeypatch, states, WIKI)
    monkeypatch.setattr(item_links_write, "retract_source", slow)
    cut = await _governance_pass(_budget(seconds=0.05))
    assert links.live(wiki.source_uri) != {}
    assert (cut.retired_links, cut.behind) == (0, True)
    assert (mark := states.removal(WIKI)) is not None and not mark.done
    # its statement in flight may still land: an erasure's first step waits for the lease
    lease = turn_lease_name(ORG, NS, "wiki")
    assert taken == [lease, f"{lease}: left to expire"]


async def test_the_oldest_removal_is_repaired_first(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """The removals are taken by their marks' times, not the registry's order, so a
    source removed before another is reached first, and a budget that ends between them
    leaves the newer one to the next pass."""
    docs = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    wiki = doc("kb://wiki/w.md", tags=("source:wiki",), refs=["kb://docs/x.md"])
    await on_wave([stored(docs), stored(wiki)])
    # the registry answers docs first; wiki was removed a minute before it
    taken = await _retired(monkeypatch, states, _source(), WIKI, marked=(WIKI, _source()))
    tally = await _governance_pass(_spent_after(monkeypatch, 1))
    assert links.live(wiki.source_uri) == {} and links.live(docs.source_uri) != {}
    assert (tally.retired_links, tally.behind, taken) == (
        1,
        True,
        [turn_lease_name(ORG, NS, "wiki")],
    )


async def test_the_next_pass_starts_at_the_org_the_budget_ended_in(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """The repair takes an org at a time, its marks one keyed read. A budget that ends
    before an org is reached leaves the pass behind and that org stored as the next
    pass's first, so whichever process runs the next pass, the orgs after one that takes
    the whole budget are still reached. A pass that reaches every org clears it."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    elsewhere = KnowledgeSource(
        org="zz", namespace=NS, name="decks", kind="web", source_id=WIKI.source_id
    )
    taken = await _retired(monkeypatch, states, _source(), elsewhere)
    spent = await _governance_pass(_spent_after(monkeypatch, 1))
    assert (links.live(row.source_uri), spent.retired_links, spent.behind) == ({}, 1, True)
    assert (taken, states.reads) == ([turn_lease_name(ORG, NS, "docs")], [ORG, ORG, NS])
    assert (mark := states.removal(elsewhere)) is not None and not mark.done
    assert states.cursors == {(source_governance.WORKER, "links_repair_from"): '"zz"'}
    states.reads.clear()
    again = await _governance_pass()
    assert (again.retired_links, again.behind, taken[1:]) == (
        0,
        False,
        [turn_lease_name("zz", NS, "decks")],
    )
    # zz first: its marks, the read under its lease and its done write's; then the org's marks
    assert states.reads == ["zz", "zz", NS, ORG]
    assert (mark := states.removal(elsewhere)) is not None and mark.done
    assert await source_governance._REPAIR_FROM.read() == ""


async def test_a_failed_write_of_the_next_passs_first_org_is_noted_and_the_repair_stands(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """The org the budget ended in is stored as the next pass's first. A failed write of
    it is noted on the pass, the retraction made stands, and nothing is stored, so the
    next pass starts at the org this one started at."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    elsewhere = KnowledgeSource(
        org="zz", namespace=NS, name="decks", kind="web", source_id=WIKI.source_id
    )
    await _retired(monkeypatch, states, _source(), elsewhere)

    async def refused(name: str, value: str, *, namespace: str) -> None:
        raise ConnectionError("store unavailable")

    noted: list[str] = []
    monkeypatch.setattr(memory_links, "set_link_cursor", refused)
    monkeypatch.setattr(
        source_governance.pass_context, "note_failure", lambda e, what: noted.append(what)
    )
    spent = await _governance_pass(_spent_after(monkeypatch, 1))
    assert (links.live(row.source_uri), spent.retired_links, spent.behind) == ({}, 1, True)
    assert (noted, states.cursors) == (["retired source links"], {})


@pytest.mark.parametrize(
    ("reads", "read"),
    [("store", "read_removal_marks"), ("ledger_reads", "open_namespace_erasures")],
)
async def test_an_orgs_failed_read_is_noted_and_the_orgs_after_it_are_repaired(
    links: Store,
    contributing: None,
    monkeypatch: pytest.MonkeyPatch,
    states: _States,
    reads: str,
    read: str,
) -> None:
    """One org's unread removal marks or open erasures are noted on the pass once and
    leave its marks open; the orgs after it are repaired in the same pass, which is not
    behind, so the next pass starts at the first org."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    unread = KnowledgeSource(
        org="aa", namespace=NS, name="decks", kind="web", source_id=WIKI.source_id
    )
    taken = await _retired(monkeypatch, states, unread, _source())
    module = getattr(source_governance, reads)
    answer = getattr(module, read)

    async def fails_in_aa(org: str, *a: Any, **kw: Any) -> Any:
        if org == unread.org:
            raise ConnectionError("store unavailable")
        return await answer(org, *a, **kw)

    noted: list[str] = []
    monkeypatch.setattr(module, read, fails_in_aa)
    monkeypatch.setattr(
        source_governance.pass_context, "note_failure", lambda e, what: noted.append(what)
    )
    tally = await _governance_pass()
    assert noted == ["retired source links"]
    assert (links.live(row.source_uri), tally.retired_links, tally.behind) == ({}, 1, False)
    assert taken == [turn_lease_name(ORG, NS, "docs")]
    assert (mark := states.removal(_source())) is not None and mark.done
    assert (mark := states.removal(unread)) is not None and not mark.done
    assert await source_governance._REPAIR_FROM.read() == ""


async def test_a_failed_retraction_lets_its_turn_lease_expire(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """A statement that failed may still run on the server to its bound, within the
    lease's TTL: the lease is left to expire, not released, the failure noted, and the
    removal's mark left open."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    taken = await _retired(monkeypatch, states, _source())
    links.fail["links"] = 1  # the retraction's link tombstones
    noted: list[str] = []
    monkeypatch.setattr(
        source_governance.pass_context, "note_failure", lambda e, what: noted.append(what)
    )
    tally = await _governance_pass()
    lease = turn_lease_name(ORG, NS, "docs")
    assert (taken, noted) == ([lease, f"{lease}: left to expire"], ["retired source links"])
    assert (tally.retired_links, tally.behind) == (0, False)
    assert (mark := states.removal(_source())) is not None and not mark.done


async def test_a_busy_done_write_counts_the_retraction_and_leaves_the_pass_behind(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """A retraction is counted once it returns. A sources lease too busy for the done
    write leaves the mark open and the pass behind, with no failure noted: the next pass
    finds the source holding nothing and records it done then."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    taken = await _retired(monkeypatch, states, _source())
    free = source_ops.sources_lease

    @asynccontextmanager
    async def busy(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        raise OverloadedError(f"another change to the document sources of {namespace!r}")
        yield

    noted: list[str] = []
    monkeypatch.setattr(
        source_governance.pass_context, "note_failure", lambda e, what: noted.append(what)
    )
    monkeypatch.setattr(source_ops, "sources_lease", busy)
    tally = await _governance_pass()
    assert (links.live(row.source_uri), tally.retired_links, tally.behind, noted) == (
        {},
        1,
        True,
        [],
    )
    assert (mark := states.removal(_source())) is not None and not mark.done
    monkeypatch.setattr(source_ops, "sources_lease", free)
    probed = _probes(monkeypatch)
    again = await _governance_pass()
    assert (again.retired_links, again.behind, probed, len(taken)) == (0, False, ["docs"], 2)
    assert (mark := states.removal(_source())) is not None and mark.done


async def test_the_retractions_statements_end_within_the_turn_leases_ttl(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """Each statement of the retraction is bounded from the turn lease's TTL, whatever the
    write timeout says (0 turns it off): one still running once a cut lets the lease
    expire ends before the lease does."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    await _retired(monkeypatch, states, _source())
    monkeypatch.setattr(settings, "ch_timeout_write_s", 0)
    bounds: list[float] = []

    async def retract(src: KnowledgeSource) -> int:
        bounds.append(class_timeout_s("write"))
        return 0

    monkeypatch.setattr(item_links_write, "retract_source", retract)
    await _governance_pass()
    assert bounds == [leases.statement_bound(TURN_LEASE_TTL_S)]
    assert 0 < bounds[0] < TURN_LEASE_TTL_S


async def test_a_budget_the_reads_under_the_lease_spend_sends_no_retraction(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """The reads under the turn lease may spend what is left of the budget: the retraction
    is then not started and the lease is released, not left to expire, since nothing was
    sent; the pass is behind and the removal's mark open."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    taken = await _retired(monkeypatch, states, _source())
    budget, holds = _budget(), item_links_write.holds_items
    retracted: list[str] = []

    async def spends(src: KnowledgeSource) -> bool:
        budget.stop_after = time.monotonic()  # the probe takes what the budget had left
        return await holds(src)

    async def retract(src: KnowledgeSource) -> int:
        retracted.append(src.name)
        return 0

    monkeypatch.setattr(item_links_write, "holds_items", spends)
    monkeypatch.setattr(item_links_write, "retract_source", retract)
    tally = await _governance_pass(budget)
    assert (retracted, tally.retired_links, tally.behind) == ([], 0, True)
    assert taken == [turn_lease_name(ORG, NS, "docs")]
    assert (mark := states.removal(_source())) is not None and not mark.done


async def test_the_done_write_waits_for_the_sources_lease_within_the_budget(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """The done write waits for the namespace's sources lease no longer than the budget
    has left, so a busy lease cannot carry the repair past its share."""
    await _retired(monkeypatch, states, _source())
    waits: list[float] = []

    @asynccontextmanager
    async def lease(org: str, namespace: str, *, wait_s: float, **_: Any) -> AsyncIterator[None]:
        waits.append(wait_s)
        yield

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    await _governance_pass(_budget(seconds=1.0))
    (wait,) = waits
    assert 0 < wait <= 1.0 < source_ops.SOURCES_LEASE_WAIT_S
    assert (mark := states.removal(_source())) is not None and mark.done


@pytest.mark.parametrize("by_id", [True, False], ids=["read by id", "read by name"])
async def test_a_done_write_leaves_a_state_without_the_removals_mark(
    states: _States, by_id: bool
) -> None:
    """A name added again between the probe and the done write starts a fresh state under
    a new id, without the mark: the write leaves it as it is, whether the state store
    reads a state by its source id (Postgres) or by name alone (ClickHouse)."""
    states.by_id = by_id
    await source_ops._mark_removed(_source(), datetime.now(UTC))
    added = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="docs",
        kind="web",
        source_id="9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c6b",
    )
    await states.write(ORG, NS, "docs", source_id=added.source_id, state_value="", detail={})
    before = dict(states.rows)
    await source_ops.mark_removal_done(_source(), datetime.now(UTC), wait_s=0)
    assert states.rows == before


async def test_a_name_added_again_is_left_to_the_new_sources_turns(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    await _retired(monkeypatch, states, _source())

    async def added(org: str, namespace: str, name: str, **_: Any) -> KnowledgeSource:
        return _source()

    monkeypatch.setattr(source_governance.store, "get_source", added)
    tally = await _governance_pass()
    assert list(links.live(row.source_uri)) == [("field:refs", "references", "kb://docs/x.md")]
    assert (tally.retired_links, tally.behind) == (0, False)


async def _wiki_retired_with_its_namespace(monkeypatch: pytest.MonkeyPatch) -> KnowledgeSource:
    """`wiki`'s inactive row as `deactivate_namespace_sources` writes it when its namespace
    goes away, with no copy queued and no exclusion list or governance to drop."""
    written: list[KnowledgeSource] = []

    async def listed(org: str, namespace: str, **_: Any) -> list[KnowledgeSource]:
        return [WIKI]

    async def insert(src: KnowledgeSource, **_: Any) -> None:
        written.append(src)

    async def nothing(*_: Any, **__: Any) -> Any:
        return None

    async def no_lists(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(source_ops.store, "list_sources", listed)
    monkeypatch.setattr(source_ops.store, "insert_source", insert)
    monkeypatch.setattr(source_ops.exclusion_store, "read", no_lists)
    from server.knowledge.app import source_push

    monkeypatch.setattr(source_push.store, "get", nothing)
    assert await source_ops.deactivate_namespace_sources(ORG, NS) == ["wiki"]
    (row,) = written
    assert not row.active
    return row


@pytest.mark.parametrize(
    "retired", ["with its namespace", "with its namespace, registered again", "before it"]
)
async def test_a_source_retired_with_its_namespace_keeps_its_links(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States, retired: str
) -> None:
    """A namespace's deletion retires its sources and retracts no link: its rows are the
    namespace's, which a restore keeps and an erasure deletes. No removal marked them, so
    the pass leaves them alone whatever the namespace reads now, a namespace registered
    again within the day included: it neither probes them nor takes their leases. A
    source removed before its namespace was deleted carries the removal's mark, and its
    inactive namespace leaves it alone too, without a read of its state."""
    wiki = doc("kb://wiki/w.md", tags=("source:wiki",), refs=["kb://docs/x.md"])
    await on_wave([stored(wiki)])
    if retired == "before it":
        taken = await _retired(monkeypatch, states, WIKI)
    else:
        # the marks the pass could read are the ones the retirement itself wrote
        row = await _wiki_retired_with_its_namespace(monkeypatch)
        taken = await _retired(monkeypatch, states, row, marked=())
    probed = _probes(monkeypatch)

    async def deleted_namespace(pairs: Any, **_: Any) -> set[tuple[str, str]]:
        return {(ORG, NS)}

    if retired != "with its namespace, registered again":
        monkeypatch.setattr(source_governance.store, "inactive_namespaces", deleted_namespace)
    tally = await _governance_pass()
    assert list(links.live(wiki.source_uri)) == [("field:refs", "references", "kb://docs/x.md")]
    assert (tally.retired_links, tally.behind, taken, probed) == (0, False, [], [])
    assert states.reads == ([ORG] if retired == "with its namespace, registered again" else [])


@pytest.mark.parametrize("opened", ["before the pass", "under the lease"])
async def test_a_source_an_open_erasure_may_cover_is_left_to_its_steps(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States, opened: str
) -> None:
    """An erasure's first step retires the namespace's sources so nothing writes back what
    its later steps delete: a tombstone or record the pass wrote after those deletes
    would outlive the erasure. A source an open erasure may cover is left alone, and so is
    one whose erasure opened once the pass read the ledger: its first step waits for the
    turn lease the pass holds, and the pass reads the ledger again under it."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    taken = await _retired(monkeypatch, states, _source())
    reads = 0

    async def erasures(org: str, **_: Any) -> list[dict[str, Any]]:
        nonlocal reads
        reads += 1
        if opened == "under the lease" and reads == 1:
            return []
        return [{"scope_type": "namespace", "scope_value": NS}]

    monkeypatch.setattr(source_governance.ledger_reads, "open_namespace_erasures", erasures)
    tally = await _governance_pass()
    assert list(links.live(row.source_uri)) == [("field:refs", "references", "kb://docs/x.md")]
    assert links.record(row.source_uri)["state"] == "current"
    assert (tally.retired_links, tally.behind) == (0, False)
    assert taken == ([] if opened == "before the pass" else [turn_lease_name(ORG, NS, "docs")])
    assert (mark := states.removal(_source())) is not None and not mark.done


async def test_the_removal_mark_is_read_again_under_the_turn_lease(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """The marks read before the lease only pick the sources to take: the decision rests
    on the read under the turn lease, beside the registry's. A state written between the
    two that no longer carries the source's mark leaves it alone, unprobed."""
    row = doc("kb://docs/d.md", refs=["kb://docs/x.md"])
    await on_wave([stored(row)])
    taken = await _retired(monkeypatch, states, _source())
    probed = _probes(monkeypatch)
    read = states.read_marks
    reads = 0

    async def then_rewritten(org: str, sources: Any, **kw: Any) -> Any:
        nonlocal reads
        found = await read(org, sources, **kw)
        reads += 1
        if reads == 1:
            states.rows.clear()  # a state written after the pass's read, with no mark
        return found

    monkeypatch.setattr(source_governance.store, "read_removal_marks", then_rewritten)
    tally = await _governance_pass()
    assert list(links.live(row.source_uri)) == [("field:refs", "references", "kb://docs/x.md")]
    assert (tally.retired_links, tally.behind, states.reads, probed) == (0, False, [ORG, ORG], [])
    assert taken == [turn_lease_name(ORG, NS, "docs")]


def _quiet_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """No active source, governance row, deleting control, rule or due change: the
    deployment-wide reads of `run_once` give the namespaces' visits nothing to do."""

    async def empty(*_: Any, **__: Any) -> Any:
        return []

    async def none_set(*_: Any, **__: Any) -> set[Any]:
        return set()

    async def no_rows(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(source_governance.store, "all_active_sources", empty)
    monkeypatch.setattr(source_governance.gov_store, "pass_order", no_rows)
    monkeypatch.setattr(source_governance.store_controls, "controls_in_force", none_set)
    monkeypatch.setattr(source_governance.store_rules, "ruled_sources", none_set)
    monkeypatch.setattr(source_governance.store_controls, "due_changes", empty)


async def test_the_sources_leg_retracts_the_removed_sources_links_within_its_share(
    links: Store, contributing: None, monkeypatch: pytest.MonkeyPatch, states: _States
) -> None:
    """Every pass of the sources leg runs the retraction first, within RETIRED_LINKS_SHARE
    of its time, so the sources after it cannot starve it and it cannot take theirs."""
    racing = doc("kb://docs/e.md", refs=["kb://docs/x.md"])
    await on_wave([stored(racing)])
    _quiet_deployment(monkeypatch)
    await _retired(monkeypatch, states, _source())
    tally = await source_governance.run_once(stop_at=time.monotonic() + 60, reads=PassReads())
    assert (links.live(racing.source_uri), links.record(racing.source_uri)["state"]) == (
        {},
        "retracted",
    )
    assert (tally.retired_links, tally.behind) == (1, False)

    async def slow(src: KnowledgeSource) -> int:
        await asyncio.sleep(3600)
        return 0

    async def holds(src: KnowledgeSource) -> bool:
        return True

    given: list[PassBudget] = []
    repair = source_governance._retired_links

    async def watched(budget: PassBudget, tally: source_governance.Tally, reads: Any) -> None:
        given.append(budget)
        await repair(budget, tally, reads)

    await _retired(monkeypatch, states, _source())  # removed again: its mark open
    monkeypatch.setattr(item_links_write, "retract_source", slow)
    monkeypatch.setattr(item_links_write, "holds_items", holds)
    monkeypatch.setattr(source_governance, "_retired_links", watched)
    cut = await source_governance.run_once(stop_at=time.monotonic() + 2.0, reads=PassReads())
    (budget,) = given
    assert budget.seconds == pytest.approx(0.2, abs=0.05)  # a tenth of the leg's 2 seconds
    assert (cut.retired_links, cut.behind) == (0, True)


# ---- a move ----


async def test_a_move_carries_the_owned_rows(links: Store) -> None:
    owner = "kb://docs/a.md"
    await declare(A, assertion("kb://docs/b.md"))
    src_row, dst_row = (
        doc(owner, actor="agent:bot", tags=()),
        doc(owner, namespace="team", actor="agent:bot", tags=()),
    )
    await on_wave([stored(src_row)])
    await carry_on_move(src_row, dst_row, actor="ops@example.com")
    await on_wave([stored(dst_row), deleted(src_row)])
    [moved] = links.live(owner, "team").values()
    [first] = [r for r in links.links if r["namespace"] == NS and not r["removed"]]
    assert (moved["asserted_at"], moved["asserter"], moved["actor"]) == (
        first["asserted_at"],
        "person:ada",
        "ops@example.com",
    )
    assert links.live_alias_reasons(owner, "team") == {owner: "lookup_form"}
    assert (links.live(owner), links.live_alias_reasons(owner)) == ({}, {})


async def test_a_failed_carry_is_logged_and_never_raises(
    links: Store, caplog: pytest.LogCaptureFixture
) -> None:
    await declare(A, assertion("kb://docs/b.md"))
    links.fail["links"] = 1
    here, there = (
        doc(A.owner_uri, namespace=ns, actor="agent:bot", tags=()) for ns in (NS, "team")
    )
    with caplog.at_level("WARNING", logger="loom.knowledge.item_links_write"):
        await carry_on_move(here, there, actor="ops@example.com")
    assert links.live(A.owner_uri, "team") == {}
    assert "not carried: ConnectionError" in caplog.text


# ---- the query tag ----


def _moved() -> Any:
    here, there = (
        doc(A.owner_uri, namespace=ns, actor="agent:bot", tags=()) for ns in (NS, "team")
    )
    return carry_on_move(here, there, actor="ops@example.com")


@pytest.mark.parametrize("outer", ["knowledge.move rq1", "worker.knowledge_source_sync"])
@pytest.mark.parametrize(
    ("step", "run"),
    [
        pytest.param(
            "knowledge.links.assert",
            lambda: declare(A, assertion("kb://docs/b.md")),
            id="assert_links",
        ),
        pytest.param(
            "knowledge.links.assert",
            lambda: assert_aliases(
                ORG,
                NS,
                {A.owner_uri: [AliasAssertion("kb://docs/old.md", A.owner_uri, AliasReason.MOVED)]},
                writer=PERSON,
                reasons=frozenset({AliasReason.MOVED}),
            ),
            id="assert_aliases",
        ),
        pytest.param(
            "knowledge.links.derive",
            lambda: on_wave([stored(doc("kb://docs/d.md", refs=["kb://docs/x.md"]))]),
            id="on_wave",
        ),
        pytest.param(
            "knowledge.links.retract_source", lambda: retract_source(_source()), id="retract_source"
        ),
        pytest.param(
            "knowledge.links.retract_source",
            lambda: item_links_write.mark_source_pending(_source()),
            id="mark_source_pending",
        ),
        pytest.param(
            "knowledge.links.retract_source",
            lambda: item_links_write.holds_items(_source()),
            id="holds_items",
        ),
        pytest.param(
            "knowledge.links.catch_up",
            lambda: catch_up(_source(), ["kb://docs/d.md"], lambda: False),
            id="catch_up",
        ),
        pytest.param("knowledge.links.move", _moved, id="carry_on_move"),
    ],
)
async def test_a_link_steps_statements_keep_their_callers_tag_first(
    links: Store,
    contributing: None,
    heads: dict[str, DocumentRow],
    outer: str,
    step: str,
    run: Callable[[], Awaitable[Any]],
) -> None:
    """Fails when a step tags its statements with its own name alone:
    `insights.store.usage_measures` counts a request's statements by the operation and
    the request id first in the tag, and `insights.store.usage` counts a worker's by the
    `worker.` prefix."""
    with query_tag(outer):
        await run()
    assert links.tags
    assert set(links.tags) == {f"{outer} {step}"}


def test_source_asserters_are_the_derive_owned_prefixes() -> None:
    assert SOURCE_ASSERTERS == ("field:", "stated:", "extractor:", "block:")


def test_an_owners_deletion_retracts_every_asserter_kind() -> None:
    # the prefixes asserter_kind accepts, each once, so no stored row outlives its owner
    prefixes = {p.removesuffix(":") for p in EVERY_ASSERTER if p.endswith(":")}
    assert prefixes == {*_SOURCE_KINDS, "person", "agent"}
    assert len(prefixes) == len(EVERY_ASSERTER)
    assert all(asserter_kind(f"{p}x") for p in EVERY_ASSERTER)
