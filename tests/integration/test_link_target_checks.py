"""The link target check pass against a ClickHouse server, run in this process over the
linked corpus (`tests/fixtures/linked_corpus.py`). The first pass gives each link a
source's item asserts one check row: `resolved` with `eng` holding tracker_a's issues and
changes, with `ops` holding a document found through its lookup alias and an entity
record, and with no holder but `mirrored` for a mirror's copy; `unresolved` for the
missing issue; `unresolvable` with no lookup for tracker_b's declared `legacy` scheme;
and none to a link an agent asserts, to a person or of an item no source wrote. After
tracker_b withdraws the scheme, the missing issue is stored and one link is retracted,
the next pass looks the legacy tickets up, rechecks the issue's links as resolved and
writes the retracted link's row as a tombstone.

A defect these fail on: a statement ClickHouse refuses (a key cursor, a FINAL page's
settings, the profile, owner, alias, head or entity reads), a lookup that misses a stored
document's head, an alias in another namespace or an entity record, a mirror named as a
holder, or a check row keyed apart from its link. The pass's other cases are the unit
tests' (`test_link_checks_pass.py`), with the stores stubbed. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import machines
from server.auth.jwt import AuthInfo
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.app import item_links_write, link_checks
from server.knowledge.app import source_profile as profiles
from server.knowledge.domain.addresses import person_address
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.operations.base import Role
from server.workers import status
from tests.fixtures import linked_corpus as corpus
from tests.integration._in_process import stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import as_caller, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

STRAY = "https://tickets.example.com/acme/stray"  # an item no source wrote


@pytest.fixture
def open_fleet(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the check table and the link writers, and the corpus's
    writers are open; a link version settles at once, so a retraction written after a
    pass is in the next."""

    async def opened(*_: Any) -> bool:
        return True

    corpus.open_writers(monkeypatch)
    monkeypatch.setattr(machines, "fleet_at", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(link_checks, "SETTLE_NS", 0)
    yield


def _admin(org: str) -> AuthInfo:
    return AuthInfo(
        subject="ops@example.com",
        org=org,
        namespaces=(corpus.ENG,),
        roles=(Role.ADMIN,),
        is_service_account=True,
    )


def _scoped(monkeypatch: pytest.MonkeyPatch, org: str) -> None:
    """The pass walks this test's org alone: the store holds every other test's sources."""
    every = sources_store.all_active_sources

    async def ours(**kw: Any) -> list[KnowledgeSource]:
        return [s for s in await every(**kw) if s.org == org]

    monkeypatch.setattr(sources_store, "all_active_sources", ours)


async def _declare(org: str, schemes: list[str]) -> None:
    src = await sources_store.get_source(org, corpus.ENG, corpus.TRACKER_B)
    assert src is not None
    declared = SourceProfile.model_validate({"unresolvable_schemes": schemes})
    await as_caller(_admin(org), lambda: profiles.apply(src, declared))


def _never_checked(ch_client: Any, org: str, version: int) -> None:
    """Links no check row is written for: one an agent asserts, one to a person and one
    of an item no source wrote."""
    first = corpus.ISSUES[0]
    a = corpus.TRACKER_A
    corpus.insert(
        ch_client,
        "loom.item_links",
        [
            corpus.link(
                org, first, corpus.MISSING, source=a, version=version, asserter="agent:helper"
            ),
            corpus.link(org, first, person_address("ada"), source=a, version=version),
            corpus.link(org, STRAY, corpus.ISSUES[1], source="", version=version),
        ],
    )


def _checks(ch_client: Any, org: str) -> dict[tuple[str, str, str], tuple[Any, ...]]:
    """(source, owner, target) -> (relation, state, holders, mirrored, removed) of every
    current check row of `eng`."""
    rows = ch_client.query(
        "SELECT source_name, owner_uri, to_address, relation, state, holders, mirrored, "
        "removed FROM loom.link_target_checks FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": corpus.ENG},
    ).result_rows
    return {(r[0], r[1], r[2]): (r[3], r[4], list(r[5]), r[6], r[7]) for r in rows}


async def test_a_pass_checks_each_source_link_where_its_target_is_held(
    ch_client: Any, open_fleet: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("linkcheck")
    _scoped(monkeypatch, org)
    old = time.time_ns() - 3600 * 10**9
    async with stores():
        c = await corpus.seed(org, ch_client, version=old)
        _never_checked(ch_client, org, old)
        await _declare(org, ["Legacy:"])
        first = await link_checks.run_pass()
        after_first = _checks(ch_client, org)
        shown = status.get_registry().snapshot()[link_checks.WORKER]["last_outcome"]

        await _declare(org, [])
        await document(org, corpus.ENG, corpus.MISSING, "The missing issue.", title="99")
        fixed = corpus.link(
            org,
            corpus.ISSUES[0],
            corpus.CHANGES[0],
            source=corpus.TRACKER_A,
            relation=corpus.FIXED_BY,
            version=time.time_ns(),
            removed_at=naive_utc_now_ms(),
        )
        corpus.insert(ch_client, "loom.item_links", [fixed])
        # the unresolved rows are due at once
        monkeypatch.setattr(link_checks, "RECHECK_AFTER_S", 0)
        second = await link_checks.run_pass()
        after_second = _checks(ch_client, org)

    a, b = corpus.TRACKER_A, corpus.TRACKER_B
    expected: dict[tuple[str, str, str], tuple[Any, ...]] = {}
    for issue, change in zip(corpus.ISSUES, corpus.CHANGES, strict=True):
        expected[(a, issue, change)] = (corpus.FIXED_BY, "resolved", [corpus.ENG], 0, 0)
    for change, later in zip(corpus.CHANGES, corpus.CHANGES[1:], strict=False):
        expected[(a, change, later)] = (corpus.BACKPORT, "resolved", [corpus.ENG], 0, 0)
    first_issue = corpus.ISSUES[0]
    expected[(a, first_issue, corpus.OPS_TARGET)] = ("references", "resolved", [corpus.OPS], 0, 0)
    expected[(a, first_issue, corpus.ENTITY_TARGET)] = (
        "references",
        "resolved",
        [corpus.OPS],
        0,
        0,
    )
    # a mirror holds the copy: no holder is named, only that a mirror holds it
    expected[(a, first_issue, c.mirror_target)] = ("references", "resolved", [], 1, 0)
    for item in corpus.TRACKER_B_ITEMS:
        for ticket in c.legacy(item):
            expected[(b, item, ticket)] = ("references", "unresolvable", [], 0, 0)
        expected[(b, item, corpus.MISSING)] = ("references", "unresolved", [], 0, 0)
    assert after_first == expected
    assert (first["resolved"], first["unresolved"], first["unresolvable_skipped"]) == (8, 5, 30)
    assert shown["unresolvable_skipped"] == 30 and shown["namespaces"] == 1

    # the withdrawn scheme's links are looked up, the stored issue's rechecked, and the
    # retracted link's row is a tombstone
    assert (second["rechecked"], second["retracted"]) == (35, 1)
    changed = {
        **{
            k: ("references", "unresolved", [], 0, 0)
            for k, v in expected.items()
            if v[1] == "unresolvable"
        },
        **{
            (b, item, corpus.MISSING): ("references", "resolved", [corpus.ENG], 0, 0)
            for item in corpus.TRACKER_B_ITEMS
        },
        (a, first_issue, corpus.CHANGES[0]): (corpus.FIXED_BY, "unresolved", [], 0, 1),
    }
    assert after_second == expected | changed
