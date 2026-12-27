"""A linked corpus in one org, for the integration tests of the link target checks and of
the reads built on them. Generic and synthetic, written in the test's process.

`eng` holds the source `tracker_a`, whose items are stored documents: the issues
`issue://example/app/1..3`, each written a second earlier than the one before it, so a
listing newest first reads them in order, and the changes `change://example/app/10..12`.
Each issue states a `fixed_by` link to its change, changes 10 and 11 a `backport` link
to the next one, and each change has a `target_branch` facet. The first issue also
references three targets `eng` does not hold: `OPS_TARGET`, a document of `ops` found
through its lookup alias; `MIRROR_TARGET`, a restricted copy a mirror holds the same way;
and `ENTITY_TARGET`, an entity record of `ops`. The source `tracker_b` of `eng` has five
items, each referencing six `legacy://` tickets and the missing `issue://example/app/99`:
30 links and 5. `reader` reads `eng` and not `ops`; `ops_reader` reads both.

`add_fix_lines` adds the derived rule `fix_lines` (`FIX_LINES_RULE`: the change that fixes
an issue, then optionally that change's backport, with each one's `target_branch`), with
`fixed_by` and `backport` registered in `eng` as relations of their own, so the links the
corpus states are read under the names it writes (a namespace's spelling shadows the
seed's inverse `fixed_by`). It also states a path through `ops`: the third issue is fixed
by `OPS_TARGET` too, and `ops` states that `OPS_TARGET` carries the fix to the first
change.

Every link is a lead, read with `authority: all`; `strong_fix_links` states tracker_a's
`fixed_by` and `backport` links strong, so a read at the default authority follows them.

Each item, link, alias and facet row is written as the link writer stores it, through the
link store's row builders, one insert per table; the documents through
`tests/integration/_mirrored_copy`, the entity record through the record writer, whose
gates `open_writers` opens.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core import instances, keyed_hash
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.app import item_links_write
from server.knowledge.domain import derived_rules
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.addresses import entity_address
from server.knowledge.domain.item_links import (
    AliasReason,
    Authority,
    Basis,
    DerivationCounts,
    ItemRef,
    LinkAssertion,
    Writer,
    field_asserter,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import item_links as links_store
from server.memory.app import entity_records
from server.memory.domain.entity_kinds import EntitySpec, record_input
from server.memory.domain.provenance import cli_actor
from server.operations.base import Role
from tests.integration import _mirrored_copy
from tests.integration._sources import seed_source

ENG, OPS = "eng", "ops"
TRACKER_A, TRACKER_B = "tracker_a", "tracker_b"
FIXED_BY, BACKPORT, REFERENCES = "fixed_by", "backport", "references"
ISSUES = tuple(f"issue://example/app/{n}" for n in (1, 2, 3))
CHANGES = tuple(f"change://example/app/{n}" for n in (10, 11, 12))
BRANCHES = dict(zip(CHANGES, ("main", "release-1", "release-2"), strict=True))
OPS_TARGET = "https://wiki.example.com/ops/runbook"
ENTITY_TARGET = entity_address("service", "billing")
TRACKER_B_ITEMS = tuple(f"https://tickets.example.com/acme/{n}" for n in range(1, 6))
LEGACY_PER_ITEM = 6
MISSING = "issue://example/app/99"
WRITER = Writer(actor=SYNC_WORKER_ACTOR, source_class="imported", user_id="sync@example.com")
FIX_LINES = "fix_lines"
# `fix_lines` as `namespace.register_ontology` takes it in `derived`.
FIX_LINES_RULE: dict[str, Any] = {
    "path": [{"relation": FIXED_BY}, {"relation": BACKPORT, "optional": True}],
    "project": "target_branch",
}
# The spec of the entity kind `service`, which `ops` accepts.
SERVICE = EntitySpec(key_pattern="[a-z][a-z0-9-]{1,62}", names=["title"])


@dataclass(frozen=True, slots=True)
class Corpus:
    """What `seed` wrote: the org, the mirror and the address its copy is read by, and
    the version every link row carries."""

    org: str
    mirror: str
    mirror_target: str
    version: int

    def legacy(self, item: str) -> list[str]:
        """The legacy tickets `item` of tracker_b references."""
        n = TRACKER_B_ITEMS.index(item)
        return [f"legacy://tickets/{n * LEGACY_PER_ITEM + i + 1}" for i in range(LEGACY_PER_ITEM)]

    def resolved_by_eng(self) -> list[tuple[str, str]]:
        """(relation, target) of each tracker_a link to an item `eng` holds."""
        links = [(FIXED_BY, change) for change in CHANGES]
        return links + [(BACKPORT, change) for change in CHANGES[1:]]


def open_writers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gates the entity record writer waits on, open (their own tests check them),
    and a test entity hash key, so the corpus never draws the deployment's."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(instances, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


def reader(org: str) -> AuthInfo:
    """A reader of `eng` without `ops`."""
    return AuthInfo(
        subject="reader@example.com",
        org=org,
        namespaces=(ENG,),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


def ops_reader(org: str) -> AuthInfo:
    """A reader of `eng` and `ops`."""
    return AuthInfo(
        subject="ops-reader@example.com",
        org=org,
        namespaces=(ENG, OPS),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


def link(
    org: str,
    owner: str,
    to: str,
    *,
    source: str,
    version: int,
    relation: str = REFERENCES,
    asserter: str = "",
    namespace: str = ENG,
    authority: Authority = Authority.LEAD,
    **kw: Any,
) -> dict[str, Any]:
    """A version of the link `owner` of `source` in `namespace` states to `to`, a lead
    unless `authority` is strong, as the profile rule `refs` trusting it stores it."""
    rule = "refs" if authority == Authority.STRONG else ""
    a = LinkAssertion(
        relation,
        owner,
        to,
        Basis.STATED,
        authority,
        asserter or field_asserter("refs"),
        authority_rule=rule,
    )
    item = ItemRef(org, namespace, owner, 1, source)
    return links_store.link_row(
        item, a, WRITER, asserted_at=naive_utc_now_ms(), version=version, **kw
    )


def insert(ch_client: Any, table: str, rows: Sequence[dict[str, Any]]) -> None:
    ch_client.insert(table, [list(r.values()) for r in rows], column_names=list(rows[0]))


async def seed(org: str, ch_client: Any, *, version: int) -> Corpus:
    """Write the corpus into `org`, every link at `version`; inside `stores()`, with
    `open_writers` applied."""
    for name in (TRACKER_A, TRACKER_B):
        seed_source(ch_client, org, ENG, name)
    now = datetime.now(UTC)
    for i, uri in enumerate(ISSUES):
        written = now - timedelta(seconds=i)
        await _mirrored_copy.document(
            org, ENG, uri, f"The item {uri}.", title=uri, ingested_at=written
        )
    for uri in CHANGES:
        await _mirrored_copy.document(org, ENG, uri, f"The item {uri}.", title=uri)
    await _mirrored_copy.document(org, OPS, OPS_TARGET, "The on-call runbook.", title="Runbook")
    copy = await _mirrored_copy.install(
        org, ENG, "The restricted plan.", AccessList(owner="source-owner"), name="restricted"
    )
    aliases = [lookup(org, ns, uri, version) for ns, uri in _held(copy.mirror, copy.uri)]
    insert(ch_client, "loom.address_aliases", aliases)
    records = [_record(org, owner, TRACKER_A, version) for owner in (*ISSUES, *CHANGES)]
    records += [_record(org, owner, TRACKER_B, version) for owner in TRACKER_B_ITEMS]
    insert(ch_client, "loom.item_derivations", records)
    corpus = Corpus(org, copy.mirror, copy.public_uri, version)
    insert(ch_client, "loom.item_links", _links(corpus))
    facets = [facet(org, c, "target_branch", BRANCHES[c], version) for c in CHANGES]
    insert(ch_client, "loom.document_facets", facets)
    _register_service(ch_client, org)
    await entity_records.put_records(
        org,
        OPS,
        "service",
        "catalog:inventory/services",
        [record_input(org, "service", SERVICE, key="billing", names=["Billing"])],
        actor=cli_actor("entity-import"),
        source_class="external",
    )
    return corpus


def _held(mirror: str, copy_uri: str) -> list[tuple[str, str]]:
    """(namespace, stored address) of each document the corpus stores."""
    return [(ENG, uri) for uri in (*ISSUES, *CHANGES)] + [(OPS, OPS_TARGET), (mirror, copy_uri)]


def lookup(org: str, ns: str, uri: str, version: int) -> dict[str, Any]:
    """A document's own lookup alias, as the link writer stores it for each item it
    derives: its address in canonical form names the address it is stored under."""
    return links_store.alias_row(
        ItemRef(org, ns, uri, 1),
        WRITER,
        alias_address=uri,
        canonical_address=uri,
        reason=AliasReason.LOOKUP_FORM,
        asserted_at=naive_utc_now_ms(),
        version=version,
    )


def _record(org: str, owner: str, source: str, version: int) -> dict[str, Any]:
    return links_store.derivation_row(
        ItemRef(org, ENG, owner, 1, source),
        WRITER,
        content_sha256="ab" * 32,
        profile_version=1,
        profile_digest="d",
        state="current",
        counts=DerivationCounts(links_written=1),
        version=version,
    )


def _links(c: Corpus) -> list[dict[str, Any]]:
    def a(owner: str, to: str, relation: str = REFERENCES) -> dict[str, Any]:
        return link(c.org, owner, to, source=TRACKER_A, version=c.version, relation=relation)

    rows = [a(owner, to, relation) for relation, owner, to in _fix_ends()]
    rows += [a(ISSUES[0], to) for to in (OPS_TARGET, c.mirror_target, ENTITY_TARGET)]
    for item in TRACKER_B_ITEMS:
        rows += [
            link(c.org, item, to, source=TRACKER_B, version=c.version)
            for to in (*c.legacy(item), MISSING)
        ]
    return rows


def _fix_ends() -> list[tuple[str, str, str]]:
    """(relation, owner, target) of each `fixed_by` and `backport` link of tracker_a."""
    fixes = [(FIXED_BY, issue, change) for issue, change in zip(ISSUES, CHANGES, strict=True)]
    return fixes + [
        (BACKPORT, change, later) for change, later in zip(CHANGES, CHANGES[1:], strict=False)
    ]


def strong_fix_links(ch_client: Any, c: Corpus) -> None:
    """Each `fixed_by` and `backport` link of tracker_a stated strong, a version later, so
    a read at the default authority follows it."""
    rows = [
        link(
            c.org,
            owner,
            to,
            source=TRACKER_A,
            version=c.version + 1,
            relation=relation,
            authority=Authority.STRONG,
        )
        for relation, owner, to in _fix_ends()
    ]
    insert(ch_client, "loom.item_links", rows)


def facet(org: str, item: str, field: str, value: str, version: int) -> dict[str, Any]:
    """The keyword facet value `value` of `field` that tracker_a's `item` carries in `eng`,
    as the facet writer stores it."""
    return {
        "org": org,
        "namespace": ENG,
        "field": field,
        "value": value,
        "source_uri": item,
        "value_type": "keyword",
        "source_name": TRACKER_A,
        "rule_id": field,
        "revision": 1,
        "user_id": WRITER.user_id,
        "actor": WRITER.actor,
        "source_class": WRITER.source_class,
        "version": version,
    }


def _register_service(ch_client: Any, org: str) -> None:
    """`service` as an accepted entity kind of `ops`."""
    ch_client.insert(
        "loom.namespace_ontology",
        [[org, OPS, "entity_type", "service", "accepted", SERVICE.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )


def add_fix_lines(ch_client: Any, c: Corpus) -> None:
    """Register `fix_lines` and the relations it follows in `eng`, as the registry stores
    them, and state the path through `ops` (see the module docstring)."""
    rule = derived_rules.DerivedRule(
        FIX_LINES,
        (derived_rules.Step(FIXED_BY, "out"), derived_rules.Step(BACKPORT, "out", True)),
        "target_branch",
    )
    columns = ["org", "namespace", "kind", "name", "status", "from_types", "to_types"]
    verb = [c.org, ENG, "relation_verb"]
    entries = [[*verb, name, "accepted", ["item"], ["item"], ""] for name in (FIXED_BY, BACKPORT)]
    entries.append([*verb, FIX_LINES, "accepted", [], [], derived_rules.to_json(rule)])
    ch_client.insert("loom.namespace_ontology", entries, column_names=[*columns, "derived_json"])
    rows = [
        link(c.org, ISSUES[2], OPS_TARGET, source=TRACKER_A, version=c.version, relation=FIXED_BY),
        link(
            c.org,
            OPS_TARGET,
            CHANGES[0],
            source="",
            version=c.version,
            relation=BACKPORT,
            namespace=OPS,
        ),
    ]
    insert(ch_client, "loom.item_links", rows)
