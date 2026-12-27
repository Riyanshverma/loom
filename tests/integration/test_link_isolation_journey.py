"""Link isolation probes: an item in a namespace the reader cannot read shows through no
link, count, rank, alias or report.

Over the linked corpus (`tests/fixtures/linked_corpus.py`), with the link target check
pass run in this process and every read made of the test server over HTTP
(`POST /v1/{op}`) or MCP (`tools/call` on `/mcp?toolset=context`), each answer parsed by
its op's output model:

1. Seed. A reader of `eng` without `ops` (the outsider) records four answers:
   `knowledge.get` of `issue://example/app/1` with `links: {depth: 2}`, `loom_fetch` of it
   with the same `links`, `loom_search` for its address with `facet_counts:
   ["target_branch"]` over `eng` and `ops`, and the resolution `knowledge.get` answers for
   an `eng` item that names the entity alias `svc-r`, which no record holds yet. Then R, a
   new item of `ops`, is written as the link writer stores it: a link from the issue to R,
   a link from R to `change://example/app/10`, a link R asserts between those two
   (`related_to`, read as `references`), R's own `target_branch` facet, and an `ops`
   entity record that declares the alias `svc-r`. The pass runs.
2. Counts, traversal and aliases. No edge, node, hit or facet value of the outsider's
   reads names R. A reader of `eng` and `ops` (the insider) is shown R's three links and
   the alias's record, and its facet counts differ from the outsider's by R's value
   alone, so no probe passes vacuously.
3. The report and the restricted tracker reads. An admin of `eng` without `ops` lists
   tracker_a's unresolved links: the link to R counts unresolved under its own address;
   an admin who reads `ops` is shown that link resolved. On the restricted tracker
   namespaces of `tracker_contract_db` (in this process, as
   `tests/integration/test_tracker_audience.py` reads them), two namespaces with disjoint
   audiences read disjoint rows, and one without an audience answers every section
   `not_provided`, lacking the audience.
4. Outcome: the restricted item shows to the outsider through no link, count, rank, alias
   or report field that a missing item would not give: the outsider's four reads equal
   step 1's field for field, no degree, count or rank moves and the mention stays
   unresolved with no target, and the report names nothing of R's document, neither its
   title, its facet value nor its namespace.

Skips without LOOM_BASE_URL or LOOM_CH_HOST."""

from __future__ import annotations

import time
import uuid
from typing import Any

import httpx
import pytest

from server.auth.jwt import AuthInfo
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_knowledge import KnowledgeGetOutput
from server.knowledge.api.models_sources import KnowledgeSourceListOutput
from server.knowledge.app import link_checks
from server.knowledge.app import source_profile as profiles
from server.knowledge.domain.addresses import entity_address
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    DerivationCounts,
    ItemRef,
    LinkAssertion,
    field_asserter,
)
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.store import item_links as links_store
from server.knowledge.store import sources as sources_store
from server.memory.api.models_loom_search import SearchOutput
from server.memory.app import entity_records
from server.memory.domain.entity_kinds import record_input
from server.memory.domain.provenance import cli_actor
from server.operations.base import Role
from tests.fixtures import linked_corpus as corpus
from tests.integration import _mirrored_copy
from tests.integration._in_process import stores
from tests.integration._payloads import _post
from tests.integration._resources import as_caller, past_rate_limit_sync, unique_org
from tests.integration._sources import seed_source
from tests.integration._tracker_contract_db import TrackerContractDb
from tests.integration.test_link_target_checks import _scoped
from tests.integration.test_link_target_checks import open_fleet as open_fleet  # the fixture
from tests.integration.test_tracker_audience import _ids

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

ISSUE, CHANGE = corpus.ISSUES[0], corpus.CHANGES[0]
MENTIONS = corpus.ISSUES[1]  # the eng item that names the alias
ALIAS = entity_address("service", "svc-r")
RESTRICTED = "https://wiki.example.com/ops/restricted-follow-up"
RECORD = entity_address("service", "svc-restricted")
OPS_SOURCE = "ops_tracker"
TITLE = "Restricted follow-up"
BRANCH = "hotfix-restricted"
FACETS = SourceProfile.model_validate(
    {
        "facets": [
            {
                "id": "target_branch",
                "field": "target_branch",
                "type": "keyword",
                "rule": {"kind": "field", "path": "target_branch"},
            }
        ]
    }
)


def _admin_of(org: str, *namespaces: str) -> AuthInfo:
    return AuthInfo(
        subject="ops@example.com",
        org=org,
        namespaces=namespaces,
        roles=(Role.ADMIN,),
        is_service_account=True,
    )


async def _declare_facets(org: str, ns: str, name: str) -> None:
    """`name` of `ns` declares the `target_branch` facet its rows carry."""
    src = await sources_store.get_source(org, ns, name)
    assert src is not None
    await as_caller(_admin_of(org, ns), lambda: profiles.apply(src, FACETS))


def _link(org: str, ns: str, owner: str, source: str, frm: str, to: str, relation: str) -> Any:
    """A version of the link `owner` of `source` in `ns` asserts from `frm` to `to`."""
    a = LinkAssertion(relation, frm, to, Basis.STATED, Authority.LEAD, field_asserter("refs"))
    return links_store.link_row(
        ItemRef(org, ns, owner, 1, source),
        a,
        corpus.WRITER,
        asserted_at=naive_utc_now_ms(),
        version=time.time_ns(),
    )


async def _seed_restricted(org: str, ch_client: Any) -> None:
    """R in `ops`: its document, lookup alias and derivation record, its three links, its
    facet value and an entity record declaring the alias `svc-r`."""
    seed_source(ch_client, org, corpus.OPS, OPS_SOURCE)
    await _declare_facets(org, corpus.OPS, OPS_SOURCE)
    content = f"{TITLE} to {ISSUE}."
    await _mirrored_copy.document(org, corpus.OPS, RESTRICTED, content, title=TITLE)
    version = time.time_ns()
    corpus.insert(
        ch_client,
        "loom.address_aliases",
        [corpus.lookup(org, corpus.OPS, RESTRICTED, version)],
    )
    corpus.insert(
        ch_client,
        "loom.item_derivations",
        [
            links_store.derivation_row(
                ItemRef(org, corpus.OPS, RESTRICTED, 1, OPS_SOURCE),
                corpus.WRITER,
                content_sha256="cd" * 32,
                profile_version=1,
                profile_digest="d",
                state="current",
                counts=DerivationCounts(links_written=2),
                version=version,
            )
        ],
    )
    a, eng, ops = corpus.TRACKER_A, corpus.ENG, corpus.OPS
    corpus.insert(
        ch_client,
        "loom.item_links",
        [
            _link(org, eng, ISSUE, a, ISSUE, RESTRICTED, corpus.REFERENCES),
            _link(org, ops, RESTRICTED, OPS_SOURCE, RESTRICTED, CHANGE, corpus.REFERENCES),
            _link(org, ops, RESTRICTED, OPS_SOURCE, ISSUE, CHANGE, "related_to"),
        ],
    )
    facet = {
        "org": org,
        "namespace": ops,
        "field": "target_branch",
        "value": BRANCH,
        "source_uri": RESTRICTED,
        "value_type": "keyword",
        "source_name": OPS_SOURCE,
        "rule_id": "target_branch",
        "revision": 1,
        "user_id": corpus.WRITER.user_id,
        "actor": corpus.WRITER.actor,
        "source_class": corpus.WRITER.source_class,
        "version": version,
    }
    corpus.insert(ch_client, "loom.document_facets", [facet])
    await entity_records.put_records(
        org,
        ops,
        "service",
        "catalog:inventory/services",
        [
            record_input(
                org,
                "service",
                corpus.SERVICE,
                key="svc-restricted",
                names=["Restricted service"],
                aliases=["svc-r"],
            )
        ],
        actor=cli_actor("entity-import"),
        source_class="external",
    )


class _Reads:
    """One principal's four probes of the server."""

    def __init__(self, base: str, org: str, token: str) -> None:
        self.base, self.org, self.token = base, org, token

    def op(self, name: str, body: dict[str, Any]) -> dict[str, Any]:
        r = _post(self.base, self.token, name, {"org": self.org, **body})
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def graph(self) -> dict[str, Any]:
        body = {"namespace": corpus.ENG, "source_uri": ISSUE, "links": {"depth": 2}}
        out = KnowledgeGetOutput.model_validate(self.op("knowledge.get", body))
        return out.model_dump(mode="json", by_alias=True)["graph"]

    def tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The structured answer of the MCP tool `name` on the `context` toolset."""
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        r = past_rate_limit_sync(
            lambda: httpx.post(
                f"{self.base}/mcp?toolset=context", json=body, headers=headers, timeout=60
            )
        )
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result["isError"] is False, result
        return dict(result["structuredContent"])

    def fetched(self) -> dict[str, Any]:
        arguments = {"namespace": corpus.ENG, "source_uri": ISSUE, "links": {"depth": 2}}
        out = KnowledgeGetOutput.model_validate(self.tool("loom_fetch", arguments))
        return out.model_dump(mode="json", by_alias=True)["graph"]

    def searched(self) -> tuple[list[tuple[str, float | None]], dict[str, Any]]:
        """The knowledge hits (address, score) of `loom_search` in rank order and its
        facet counts."""
        arguments = {
            "namespace": corpus.ENG,
            "query": ISSUE,
            "namespaces": [corpus.ENG, corpus.OPS],
            "facet_counts": ["target_branch"],
            "top_k": 20,
        }
        out = SearchOutput.model_validate(self.tool("loom_search", arguments))
        dumped = out.model_dump(mode="json")
        hits = [(h["source_uri"], h.get("score")) for h in dumped["knowledge"].get("results", [])]
        return hits, dumped["facet_counts"]

    def mention(self) -> dict[str, Any]:
        """The resolution of the eng item's link to the alias `svc-r`."""
        body = {"namespace": corpus.ENG, "source_uri": MENTIONS, "links": {}}
        out = KnowledgeGetOutput.model_validate(self.op("knowledge.get", body))
        graph = out.model_dump(mode="json", by_alias=True)["graph"]
        (edge,) = [e for e in graph["edges"] if e["to"] == ALIAS]
        return dict(edge["entity"])

    def all(self) -> dict[str, Any]:
        return {
            "graph": self.graph(),
            "fetched": self.fetched(),
            "searched": self.searched(),
            "mention": self.mention(),
        }

    def report(self) -> tuple[dict[str, Any], str]:
        """tracker_a's unresolved-reference report, and the list's raw body."""
        body = {"org": self.org, "namespace": corpus.ENG, "unresolved": True}
        r = _post(self.base, self.token, "knowledge.source.list", body)
        assert r.status_code == 200, r.text[:400]
        out = KnowledgeSourceListOutput.model_validate(r.json())
        (entry,) = [e for e in out.sources if e.name == corpus.TRACKER_A]
        assert entry.unresolved is not None
        return entry.unresolved.model_dump(mode="json"), r.text


def _ends(graph: dict[str, Any]) -> set[tuple[str, str]]:
    return {(e["from"], e["to"]) for e in graph["edges"]}


def _stated_by_restricted(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """The edges between the issue and the change that R asserts (`references`; the
    corpus's own link between them is `fixed_by`)."""
    return [
        e
        for e in graph["edges"]
        if {e["from"], e["to"]} == {ISSUE, CHANGE} and e["relation"] != corpus.FIXED_BY
    ]


def _branch_counts(answers: dict[str, Any]) -> dict[str, int]:
    """Each `target_branch` value of a principal's search and its count."""
    return {v["value"]: v["count"] for v in answers["searched"][1]["target_branch"]["values"]}


def _restricted(report: dict[str, Any]) -> list[dict[str, Any]]:
    """The report's group of tracker_a's links to the container R is in."""
    return [
        g
        for g in report["groups"]
        if (g["relation"], g["container"]) == (corpus.REFERENCES, RESTRICTED.rsplit("/", 1)[0])
    ]


async def test_a_restricted_item_never_shows_through_links_counts_ranks_aliases_or_reports(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    open_fleet: None,
    monkeypatch: pytest.MonkeyPatch,
    tracker_contract_db: TrackerContractDb,
) -> None:
    from server.tracker.app import router

    base, org = control_plane_url, unique_org("link-isolation")
    _scoped(monkeypatch, org)

    def token(subject: str, role: str, *namespaces: str) -> str:
        return mint_test_token(org=org, namespaces=list(namespaces), roles=[role], subject=subject)

    outsider = _Reads(base, org, token("otto", "viewer", corpus.ENG))
    insider = _Reads(base, org, token("ivy", "viewer", corpus.ENG, corpus.OPS))
    admin = _Reads(base, org, token("ada", "admin", corpus.ENG))
    ops_admin = _Reads(base, org, token("oz", "admin", corpus.ENG, corpus.OPS))

    # 1. Seed: the corpus, the facet its changes carry and the mention of the alias; the
    # outsider's four answers, recorded before anything of R is written.
    async with stores():
        await corpus.seed(org, ch_client, version=time.time_ns() - 3600 * 10**9)
        await _declare_facets(org, corpus.ENG, corpus.TRACKER_A)
        corpus.insert(
            ch_client,
            "loom.item_links",
            [_link(org, corpus.ENG, MENTIONS, corpus.TRACKER_A, MENTIONS, ALIAS, "mentions")],
        )
        before = outsider.all()
        assert before["mention"]["outcome"] == "unresolved" and not before["mention"]["targets"]
        await _seed_restricted(org, ch_client)
        await link_checks.run_pass()

    # 2. Counts, traversal and aliases: no outsider read names R.
    after = outsider.all()
    for answer in (after["graph"], after["fetched"]):
        assert RESTRICTED not in {n["address"] for n in answer["nodes"]}
        assert not [e for e in answer["edges"] if RESTRICTED in (e["from"], e["to"])]
        assert not _stated_by_restricted(answer)
    assert RESTRICTED not in {uri for uri, _ in after["searched"][0]}
    outside = _branch_counts(after)
    assert BRANCH not in outside
    # The insider is shown R in every probe, and its counts differ from the outsider's by
    # R's facet value alone, so none of the above passes vacuously.
    seen = insider.all()
    for answer in (seen["graph"], seen["fetched"]):
        assert {(ISSUE, RESTRICTED), (RESTRICTED, CHANGE)} <= _ends(answer)
        assert _stated_by_restricted(answer)
    assert RESTRICTED in {uri for uri, _ in seen["searched"][0]}
    assert _branch_counts(seen) == {**outside, BRANCH: 1}
    assert (seen["mention"]["outcome"], seen["mention"]["targets"]) == ("exact", [RECORD])

    # 3. The unresolved report counts the link to R unresolved under its own address; an
    # admin who reads ops is shown it resolved.
    report, raw = admin.report()
    (group,) = _restricted(report)
    # the corpus's link to the ops runbook and the link to R
    assert group["unresolved"] == 2 and RESTRICTED in group["samples"]
    resolved, _ = ops_admin.report()
    assert [g["unresolved"] for g in _restricted(resolved)] == [0]

    db = tracker_contract_db
    widgets, billing = await _ids(db, db.widgets), await _ids(db, db.billing)
    assert widgets and billing and not widgets & billing
    none = await router.answer(
        "customer escalations for Example Corp", org=db.org, tracker_namespace=db.none
    )
    assert none.sections and all(s.status == "not_provided" for s in none.sections)
    assert all(s.lacking == ["audience"] for s in none.sections)

    # 4. Outcome: the outsider is shown nothing of R that a missing item would not give.
    # Its reads are step 1's, before R was written, field for field, and the report names
    # nothing of R's document.
    assert after == before
    assert TITLE not in raw and BRANCH not in raw and f'"{corpus.OPS}"' not in raw
