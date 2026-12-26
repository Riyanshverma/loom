"""The board step of a `github` source's sync turn (`app.github_boards.step`), over the
GitHub API of `tests.unit.github_issues_fake`, the link writer's in-memory store of
`test_item_links_write` and a board state held in memory: each board item the source
stores gets one strong `member_of` link to the board, as the source's own asserter of the
board, carrying its status and fields; a move rewrites that one row; an item gone from a
complete listing is tombstoned, and a listing that fails, is cut or runs past its bound
removes nothing and is not asked for again before the board's interval, and a board whose
item count is past the bound is not read past its first page; links the writer refuses
fail the board; each link and tombstone carries its item head's label columns, written
again when they change, and a member whose head carries removals has no link until every
live build copies them; a board no item selects any more has its rows retracted, and no
other board's nor another source's, and a board is listed only once its entry is stored;
items the installation may not see are counted, never fetched, and a turn that read only
part of the installation's list counts a repository past it as the last listing did; a
rule proposes a board without reading its items, an owner whose list fails or that a cut
pass leaves unlisted keeps its proposals and its count of capped boards and stops no
other owner's; without the projects permission nothing is read; and the state is read on
every replica's writes, written only when changed, under the sources lease and never once
the source is removed, and none of it is read by a source added again under the name.
Every board and item is made up here.

A defect these fail on: a link written for an item the source does not store or one the
installation may not see; a rewrite of an unchanged row; a removal after an incomplete
listing; a board whose listing never ends asked for on every turn; every page of a board
read only to find it too large; a board shown `ok` while every link was refused; a link
without its head's label set or removals, or kept under ones the head no longer carries;
a board's links written before its entry, which a deselection then never finds; a
refresh or a deselection that retracts another board's or another source's rows; counts
that move between turns that read the installation's list whole and turns that do not; a
proposed board's items read; one owner's failed list dropping every owner's proposals or
its capped count; proposals stamped asked by a pass that asked no owner; a read without
the permission; a stale state read; a state row written on every turn; a removed source's
state written back by its last turn or read by its successor."""

from __future__ import annotations

import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.clients import github_issues
from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError
from server.identity.domain import relations
from server.identity.domain.relations import AttributeDef, RelationDef
from server.knowledge.app import github_boards as step_module
from server.knowledge.app import item_links_write, source_sync
from server.knowledge.domain.item_links import owns
from server.knowledge.domain.kinds import github, github_boards
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import item_links as links_store
from server.knowledge.store import source_boards
from server.memory.app import labels
from server.settings import settings
from tests.unit.github_issues_fake import APP_ID, INSTALLATION, TOKEN, FakeGitHub, pem
from tests.unit.test_item_links_write import NS, ORG, Store
from tests.unit.test_item_links_write import links as links  # the fixture

REPO, TOOLS, OUTSIDE = "acme/widgets", "acme/tools", "acme/secret"
BOARD = "github://acme/projects/7"
READS = {"issues": "read", "metadata": "read", "organization_projects": "read"}
FIELDS = (("PVTSSF_status", "Status", "SINGLE_SELECT"), ("PVTF_points", "Points", "NUMBER"))

pytestmark = pytest.mark.usefixtures("draw_scope")


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def hub(key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub(key[1], permissions=dict(READS)).install(monkeypatch)
    fake.repo(REPO)
    fake.board("acme", 7, title="Roadmap", fields=FIELDS)
    return fake


@dataclasses.dataclass
class World:
    """The board state rows by source name, the addresses the sources store and the label
    columns of those stored with any, the ids of the sources removed, how many state rows
    were written, whether each state read saw every replica's writes, and whether each
    write held the sources lease."""

    states: dict[str, str] = dataclasses.field(default_factory=dict)
    stored: set[str] = dataclasses.field(default_factory=set)
    labels: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    removed: set[str] = dataclasses.field(default_factory=set)
    writes: int = 0
    sequential: list[bool] = dataclasses.field(default_factory=list)
    leased: list[bool] = dataclasses.field(default_factory=list)
    holding: bool = False


@pytest.fixture
def world(links: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    held = World()

    async def read(org: str, namespace: str, name: str, source_id: str, **_: Any) -> Any:
        held.sequential.append(sequential_reads_active())
        return source_boards._parsed(held.states.get(name, ""), source_id)

    async def write(org: str, namespace: str, name: str, state: Any, **_: Any) -> None:
        held.writes += 1
        held.leased.append(held.holding)
        held.states[name] = source_boards.encoded(state)

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        held.holding = True
        try:
            yield
        finally:
            held.holding = False

    async def registered(src: KnowledgeSource) -> KnowledgeSource | None:
        return None if src.source_id in held.removed else src

    async def heads(
        org: str, namespace: str, uris: Any, columns: Any, *, deleted: bool, **_: Any
    ) -> dict[str, dict[str, Any]]:
        assert deleted and {"revision", "label_set_id", "reach_removed"} <= set(columns)
        return {
            u: {
                "source_uri": u,
                "version": 1,
                "superseded_at": None,
                "revision": 2,
                **held.labels.get(u, {"label_set_id": 0, "reach_removed": []}),
            }
            for u in uris
            if u in held.stored
        }

    async def owned_end_rows(
        org: str,
        namespace: str,
        ends: Any,
        *,
        relation: str,
        direction: str,
        prefixes: Any,
        authority: str = "",
        limit: int,
        **_: Any,
    ) -> list[dict[str, Any]]:
        found = [
            {
                "end_address": r["to_address"],
                "owner_uri": r["owner_uri"],
                "asserter": r["asserter"],
                "other_address": r["from_address"],
                "authority": r["authority"],
                "attributes": r["attributes"],
                "asserted_revision": r["asserted_revision"],
                "label_set_id": r["label_set_id"],
                "reach_removed": r["reach_removed"],
            }
            for r in links.newest_links().values()
            if (r["org"], r["namespace"], r["relation"]) == (org, namespace, relation)
            and r["to_address"] in ends
            and not r["removed"]
            and owns(r["asserter"], tuple(prefixes))
        ]
        return found[:limit]

    monkeypatch.setattr(source_boards, "read", read)
    monkeypatch.setattr(source_boards, "write", write)
    monkeypatch.setattr(step_module.source_ops, "sources_lease", lease)
    monkeypatch.setattr(step_module.source_ops, "current_native_source", registered)
    monkeypatch.setattr(step_module.documents_store, "head_columns", heads)
    monkeypatch.setattr(links_store, "owned_end_rows", owned_end_rows)
    yield held


def _src(
    *items: dict[str, Any], rules: list[str] | None = None, name: str = "widgets"
) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name=name,
        kind="github",
        source_id="0b6f3a52-9c1e-4d7a-8e21-5f4c3b2a1d10",
        items=list(items) or [_repo(boards=[7])],
        kind_options={github.BOARD_RULES.key: rules} if rules else {},
    )


def _repo(name: str = "widgets", **kw: Any) -> dict[str, Any]:
    return {"type": "repository", "id": f"acme/{name}", "owner": "acme", "name": name, **kw}


def _inst(permissions: dict[str, str] = READS) -> Any:
    from server.clients.github_issues import Installation

    return Installation(TOKEN, INSTALLATION, APP_ID, permissions)


async def _step(
    world: World,
    src: KnowledgeSource,
    *,
    inst: Any = None,
    cut_after: int | None = None,
    detail: dict[str, Any] | None = None,
    due: bool = True,
    inside: frozenset[str] = frozenset({REPO}),
    complete: bool = True,
) -> source_sync.TurnResult:
    """One step, every board due: the state's listing times are cleared first, unless
    `due` is False. The pass is cut once it was asked `cut_after` times whether it is.
    `inside` is the installation's whole list unless `complete` is False."""
    if src.name in world.states and due:
        state = json.loads(world.states[src.name])
        for entry in state["boards"].values():
            entry["tried_at"] = ""
        state["proposals_tried_at"] = ""
        world.states[src.name] = json.dumps(state)
    result = source_sync.TurnResult()
    asked = [0]

    def cut_by() -> bool:
        asked[0] += 1
        return cut_after is not None and asked[0] > cut_after

    run: Any = SimpleNamespace(cut_by=cut_by)
    held = {step_module.HELD: True} if detail is None else detail
    await step_module.step(src, inst or _inst(), inside, held, run, result, complete=complete)
    return result


def _issue(n: int) -> str:
    return github.address(REPO, n)


def _state(world: World) -> dict[str, Any]:
    return json.loads(world.states["widgets"])


def _live(links: Store, uri: str) -> dict[tuple[str, str, str], dict[str, Any]]:
    return links.live(uri)


def _link(board: int = 7, source: str = "widgets") -> tuple[str, str, str]:
    """The key of a live row the source's listing of the board writes."""
    return (f"board:{source}/acme/{board}", "member_of", f"github://acme/projects/{board}")


async def test_a_listing_links_each_stored_member_to_the_board(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board_item("acme", 7, repo=REPO, n=1, values={"PVTSSF_status": "Done", "PVTF_points": 3})
    hub.board_item("acme", 7, repo=REPO, n=2, values={"PVTSSF_status": "Todo"})
    world.stored = {_issue(1), _issue(2)}
    await _step(world, _src())
    row = _live(links, _issue(1))[_link()]
    assert (row["authority"], row["basis"], row["authority_rule"]) == (
        "strong",
        "declared",
        "default:board_membership",
    )
    assert row["attributes"] == {"status": "Done", "field.PVTF_points": "3"}
    assert (row["actor"], row["source_class"]) == (SYNC_WORKER_ACTOR, "imported")
    entry = _state(world)["boards"]["acme/7"]
    assert (entry["status"], entry["title"], entry["counts"]["member"]) == ("ok", "Roadmap", 2)
    assert entry["fields"] == {"PVTSSF_status": "Status", "PVTF_points": "Points"}
    assert entry["listed_at"]


async def test_a_move_rewrites_only_its_row(world: World, hub: FakeGitHub, links: Store) -> None:
    hub.board_item("acme", 7, repo=REPO, n=1, values={"PVTSSF_status": "Todo"})
    hub.board_item("acme", 7, repo=REPO, n=2, values={"PVTSSF_status": "Todo"})
    world.stored = {_issue(1), _issue(2)}
    await _step(world, _src())
    before = links.mark()
    hub.boards[("acme", 7)].items[0]["fieldValues"]["nodes"][0]["name"] = "Done"
    await _step(world, _src())
    [(table, rows)] = links.calls[before:]
    assert table == "links" and {r["owner_uri"] for r in rows} == {_issue(1)}
    assert _live(links, _issue(1))[_link()]["attributes"]["status"] == ("Done")
    # Unchanged: a further listing writes nothing.
    before = links.mark()
    await _step(world, _src())
    assert links.since(before) == []


async def test_an_item_gone_from_a_complete_listing_is_tombstoned(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board_item("acme", 7, repo=REPO, n=1)
    hub.board_item("acme", 7, repo=REPO, n=2)
    world.stored = {_issue(1), _issue(2)}
    await _step(world, _src())
    hub.boards[("acme", 7)].items.pop()
    await _step(world, _src())
    assert _live(links, _issue(2)) == {}
    assert _link() in _live(links, _issue(1))


@pytest.mark.parametrize("ending", ["failed", "cut", "too_large"])
async def test_an_incomplete_listing_writes_and_removes_nothing(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    hub.board_page_size = 1
    hub.board_item("acme", 7, repo=REPO, n=1)
    hub.board_item("acme", 7, repo=REPO, n=2)
    world.stored = {_issue(1), _issue(2)}
    await _step(world, _src())
    hub.boards[("acme", 7)].items.pop()
    hub.board_item("acme", 7, repo=REPO, n=3, values={})
    world.stored.add(_issue(3))
    before = links.mark()
    if ending == "failed":
        hub.queue("/graphql", httpx.Response(502, json={"message": "Bad gateway"}))
    if ending == "too_large":
        monkeypatch.setattr(github_boards, "BOARD_ITEM_PAGES", 1)
    await _step(world, _src(), cut_after=1 if ending == "cut" else None)
    assert links.since(before) == []
    assert _link() in _live(links, _issue(2))
    status = _state(world)["boards"]["acme/7"]["status"]
    assert status == {"failed": "failed", "cut": "ok", "too_large": "too_large"}[ending]
    # The listing is not asked for again before the board's interval, however it ended.
    asked = len(hub.board_queries())
    await _step(world, _src(), due=False)
    assert len(hub.board_queries()) == asked


async def test_a_board_past_the_bound_is_too_large_at_its_first_page(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its item count says the listing would run past its pages: the rest is not read."""
    hub.board_page_size = 1
    for n in (1, 2, 3):
        hub.board_item("acme", 7, repo=REPO, n=n)
    world.stored = {_issue(n) for n in (1, 2, 3)}
    monkeypatch.setattr(github_issues, "BOARD_ITEM_PAGE", 1)
    monkeypatch.setattr(github_boards, "BOARD_ITEM_PAGES", 2)
    await _step(world, _src())
    assert _state(world)["boards"]["acme/7"]["status"] == "too_large"
    assert len(hub.board_queries()) == 1 and links.calls == []


async def test_links_the_writer_refuses_fail_the_board(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace's own `member_of` that declares attributes of its own is served without
    the board's: every link is refused, and the board says so rather than `ok`."""
    own = RelationDef(
        "member_of", inverse="has_member", attributes=(AttributeDef("role", "keyword"),)
    )

    async def registry(org: str, namespace: str) -> Any:
        return relations.index([own])

    monkeypatch.setattr(item_links_write, "load_relations", registry)
    hub.board_item("acme", 7, repo=REPO, n=1, values={"PVTSSF_status": "Done"})
    world.stored = {_issue(1)}
    await _step(world, _src())
    entry = _state(world)["boards"]["acme/7"]
    assert (entry["status"], entry["error"]) == ("failed", "links refused: attribute_unknown")
    assert entry["listed_at"] and entry["counts"]["member"] == 1
    assert _live(links, _issue(1)) == {}


async def test_an_item_listed_before_it_is_stored_keeps_its_link(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board_item("acme", 7, repo=REPO, n=1)
    world.stored = {_issue(1)}
    await _step(world, _src())
    world.stored = set()
    await _step(world, _src())
    assert _link() in _live(links, _issue(1))
    assert _state(world)["boards"]["acme/7"]["counts"]["pending"] == 1


async def test_items_it_may_not_see_are_counted_and_never_fetched(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board_item("acme", 7, repo=OUTSIDE, n=4)
    hub.board_item("acme", 7, repo=OUTSIDE, n=5)
    hub.board_item("acme", 7, kind="REDACTED")
    # GitHub answers this one's content null, with an error beside the rest of the page.
    hub.repo("acme/vault", private=True, installed=False)
    hub.board_item("acme", 7, repo="acme/vault", n=8)
    hub.board_item("acme", 7, kind="DRAFT_ISSUE")
    hub.board_item("acme", 7, kind="PULL_REQUEST", repo=REPO, n=6)
    world.stored = {github.address(OUTSIDE, 4), github.pull_address(REPO, 6)}
    await _step(world, _src())
    entry = _state(world)["boards"]["acme/7"]
    assert entry["status"] == "ok"
    assert entry["counts"] == {
        "member": 0,
        "withheld": 4,
        "not_indexed": 1,
        "drafts": 1,
        "pending": 0,
    }
    assert entry["withheld_by_repository"] == {OUTSIDE: 2}
    assert links.calls == []
    # Only the board's own query: no request names an item outside the installation.
    assert {r.url.path for r in hub.requests} == {"/graphql"}


async def test_a_partial_installation_list_counts_as_the_last_listing_did(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    """A turn that read the installation's list only until it named the source's own
    repositories: an installation repository past it stays `not_indexed`, and one outside
    the installation stays `withheld`, as the turn that read the list whole counted them."""
    hub.board_item("acme", 7, repo=REPO, n=1)
    hub.board_item("acme", 7, repo=TOOLS, n=2)
    hub.board_item("acme", 7, repo=OUTSIDE, n=3)
    world.stored = {_issue(1)}
    await _step(world, _src(), inside=frozenset({REPO, TOOLS}))
    whole = _state(world)["boards"]["acme/7"]
    assert (whole["counts"]["not_indexed"], whole["counts"]["withheld"]) == (1, 1)
    assert whole["withheld_by_repository"] == {OUTSIDE: 1}
    await _step(world, _src(), complete=False)
    partial = _state(world)["boards"]["acme/7"]
    assert (partial["counts"], partial["withheld_by_repository"]) == (
        whole["counts"],
        whole["withheld_by_repository"],
    )


async def test_deselecting_one_board_leaves_anothers_rows(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board("acme", 10, title="Backlog", fields=FIELDS)
    for board in (7, 10):
        hub.board_item("acme", board, repo=REPO, n=1, values={"PVTSSF_status": "Todo"})
    world.stored = {_issue(1)}
    await _step(world, _src(_repo(boards=[7, 10])))
    ten = _live(links, _issue(1))[_link(10)]
    hub.boards[("acme", 7)].items[0]["fieldValues"]["nodes"][0]["name"] = "Done"
    await _step(world, _src(_repo(boards=[7, 10])))
    after = _live(links, _issue(1))[_link(10)]
    assert after["version"] == ten["version"]
    await _step(world, _src(_repo(boards=[10])))
    assert list(_live(links, _issue(1))) == [_link(10)]
    assert list(_state(world)["boards"]) == ["acme/10"]


async def test_two_sources_listing_one_board_leave_each_others_rows(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    """Two sources of the namespace, on installations that each cover only their own
    repository, select board 7: each counts the other's items withheld, and neither its
    refresh nor its deselection removes the other's rows."""
    hub.board_item("acme", 7, repo=REPO, n=1)
    hub.board_item("acme", 7, repo=TOOLS, n=2)
    tools_issue = github.address(TOOLS, 2)
    world.stored = {_issue(1), tools_issue}
    await _step(world, _src(_repo("tools", boards=[7]), name="tools"), inside=frozenset({TOOLS}))
    theirs = _live(links, tools_issue)
    assert list(theirs) == [_link(source="tools")]
    await _step(world, _src())
    assert _link() in _live(links, _issue(1))
    assert _state(world)["boards"]["acme/7"]["counts"]["withheld"] == 1
    assert _live(links, tools_issue) == theirs
    await _step(world, _src(_repo()))
    assert _live(links, _issue(1)) == {}
    assert _live(links, tools_issue) == theirs


async def test_a_rule_proposes_a_board_without_reading_its_items(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub.board("acme", 8, title="Roadmap 2028")
    hub.board("acme", 9, title="Roadmap 2029", closed=True)
    hub.board("acme", 11, title="Roadmap 2030")
    hub.board_item("acme", 8, repo=REPO, n=1)
    world.stored = {_issue(1)}
    monkeypatch.setattr(settings, "knowledge_boards_per_source_max", 2)
    src = _src(_repo(boards=[7]), rules=["roadmap 20*"])
    await _step(world, src)
    state = _state(world)
    assert [(p["number"], p["title"], p["rule"]) for p in state["proposed"]] == [
        (8, "Roadmap 2028", "roadmap 20*")
    ]
    assert state["capped_by_owner"] == {"acme": 1}
    assert {q.get("number") for q in hub.board_queries()} == {None, 7}
    assert links.calls == []
    first_seen = state["proposed"][0]["first_seen"]
    # Approved: the next turn lists it and links its items; it is no longer proposed.
    await _step(world, _src(_repo(boards=[7, 8]), rules=["roadmap 20*"]))
    assert _link(8) in _live(links, _issue(1))
    # Selection took the room: the other match is counted, not listed.
    assert (_state(world)["proposed"], _state(world)["capped_by_owner"]) == ([], {"acme": 1})
    assert first_seen


async def test_an_owner_whose_list_fails_keeps_its_proposals_and_stops_no_other(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board("acme", 8, title="Roadmap 2028")
    hub.board("globex", 3, title="Roadmap 2029")
    rules = ["roadmap 20*"]
    src = _src(_repo(), {**_repo("tools"), "id": "globex/tools", "owner": "globex"}, rules=rules)
    await _step(world, src)
    assert [(p["owner"], p["number"]) for p in _state(world)["proposed"]] == [
        ("acme", 8),
        ("globex", 3),
    ]
    # acme's list fails: its stored proposal stays, and globex is still listed.
    hub.queue("/graphql", httpx.Response(502, json={"message": "Bad gateway"}))
    hub.board("globex", 4, title="Roadmap 2030")
    await _step(world, src)
    state = _state(world)
    assert [(p["owner"], p["number"]) for p in state["proposed"]] == [
        ("acme", 8),
        ("globex", 3),
        ("globex", 4),
    ]
    assert state["proposal_rules"] == rules and state["proposals_tried_at"]


async def test_a_cut_proposals_listing_keeps_what_it_did_not_list(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board("acme", 8, title="Roadmap 2028")
    rules = ["roadmap 20*"]
    await _step(world, _src(_repo(), rules=rules))
    # Rules that still match it: the cut listing keeps the proposal and the old rules.
    wider = ["roadmap *"]
    await _step(world, _src(_repo(), rules=wider), cut_after=0)
    state = _state(world)
    assert [(p["number"], p["rule"]) for p in state["proposed"]] == [(8, "roadmap *")]
    assert state["proposal_rules"] == rules


async def test_an_owner_left_unlisted_keeps_its_count_of_capped_boards(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listing whose owner's list fails, or that a pass already cut, did not see the
    owner's capped boards again: their count stays, and a cut pass that asked no owner
    leaves the proposals due."""
    for n in (8, 11, 12):
        hub.board("acme", n, title=f"Roadmap {n}")
    monkeypatch.setattr(settings, "knowledge_boards_per_source_max", 2)
    src = _src(_repo(), rules=["roadmap *"])

    def shown() -> tuple[list[int], dict[str, int]]:
        state = _state(world)
        return [p["number"] for p in state["proposed"]], state["capped_by_owner"]

    await _step(world, src)
    assert shown() == ([8, 11], {"acme": 1})
    hub.queue("/graphql", httpx.Response(502, json={"message": "Bad gateway"}))
    await _step(world, src)
    assert shown() == ([8, 11], {"acme": 1})
    await _step(world, src, cut_after=0)
    assert shown() == ([8, 11], {"acme": 1})
    assert _state(world)["proposals_tried_at"] == ""


async def test_an_approved_board_leaves_the_proposals_before_their_next_listing(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board("acme", 8, title="Roadmap 2028")
    rules = ["roadmap 20*"]
    await _step(world, _src(_repo(), rules=rules))
    assert [p["number"] for p in _state(world)["proposed"]] == [8]
    asked = len(hub.board_queries())
    # The proposals' listing is not due: only the approved board's own listing is asked.
    run: Any = SimpleNamespace(cut_by=lambda: False)
    held = {step_module.HELD: True}
    approved = _src(_repo(boards=[8]), rules=rules)
    await step_module.step(
        approved, _inst(), frozenset({REPO}), held, run, source_sync.TurnResult(), complete=True
    )
    assert [q.get("number") for q in hub.board_queries()[asked:]] == [8]
    assert _state(world)["proposed"] == []


async def test_without_the_projects_permission_nothing_is_read(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    hub.board_item("acme", 7, repo=REPO, n=1)
    world.stored = {_issue(1)}
    result = await _step(world, _src(), inst=_inst({"issues": "read", "metadata": "read"}))
    assert _state(world)["boards"]["acme/7"]["status"] == "no_permission"
    assert step_module.NO_PERMISSION_NOTE in result.note
    assert hub.requests == [] and links.calls == []


async def test_a_rate_limit_ends_the_step(world: World, hub: FakeGitHub, links: Store) -> None:
    limited = {"data": None, "errors": [{"type": "RATE_LIMITED", "message": "slow down"}]}
    hub.queue("/graphql", httpx.Response(200, json=limited))
    result = await _step(world, _src())
    assert result.status == "rate_limited" and links.calls == []


async def test_a_closed_write_gate_leaves_the_board_pending(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    hub.board_item("acme", 7, repo=REPO, n=1)
    world.stored = {_issue(1)}
    await _step(world, _src())
    assert _state(world)["boards"]["acme/7"]["status"] == "pending"
    assert links.calls == []


async def test_the_state_is_read_fresh_and_written_only_when_it_changed(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    """A state read from a replica behind the last turn's write would undo that turn; a
    turn with no listing due changes nothing, so it writes no row. A board first selected
    has its entry written before its listing, and the listing's after it."""
    hub.board_item("acme", 7, repo=REPO, n=1)
    world.stored = {_issue(1)}
    await _step(world, _src())
    assert (world.writes, world.sequential) == (2, [True])
    await _step(world, _src(), due=False)
    assert world.writes == 2
    await _step(world, _src(_repo()), due=False)
    assert world.writes == 3 and _state(world)["boards"] == {}


async def test_a_later_builds_state_is_left_to_that_build(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    """A state of a version past this build's would lose what this build cannot read if
    written over: the turn lists no board, writes no link and leaves the row as it is."""
    hub.board_item("acme", 7, repo=REPO, n=1)
    world.stored = {_issue(1)}
    later = {
        "v": source_boards.VERSION + 1,
        "source": _src().source_id,
        "boards": {"acme/7": {"status": "ok", "listed_at": "", "tried_at": ""}},
        "capped_by_owner": {"acme": 3},
    }
    world.states[_src().name] = json.dumps(later)
    result = await _step(world, _src(), due=False)
    assert (world.writes, json.loads(world.states[_src().name])) == (0, later)
    assert hub.board_queries() == [] and links.calls == []
    assert result.kind_state[step_module.HELD] is True


async def test_a_source_added_again_under_the_name_reads_none_of_the_removed_ones_state(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    """A turn of the removed source that ran past the removal wrote its state after the
    removal emptied it: the source added again lists the board at once all the same."""
    hub.board_item("acme", 7, repo=REPO, n=1)
    world.stored = {_issue(1)}
    await _step(world, _src())
    asked = len(hub.board_queries())
    again = dataclasses.replace(_src(), source_id="5d2e8c1b-7a4f-4b3e-9c6d-1e0f2a3b4c5d")
    await _step(world, again, due=False)
    assert len(hub.board_queries()) == asked + 1
    assert _state(world)["source"] == again.source_id


async def test_a_turn_still_running_at_its_sources_removal_writes_no_state(
    world: World, hub: FakeGitHub, links: Store
) -> None:
    """The removal emptied the state under the sources lease once it retired the row: a
    turn that ran past it writes none of its listing back, nor lists a board whose entry
    it could not store, and a registered source's state is written under that lease."""
    hub.board_item("acme", 7, repo=REPO, n=1)
    world.stored = {_issue(1)}
    world.removed.add(_src().source_id)
    await _step(world, _src())
    assert (world.writes, world.states) == (0, {})
    assert hub.board_queries() == [] and links.calls == []
    world.removed.clear()
    await _step(world, _src())
    assert world.leased == [True, True]


async def test_a_board_whose_entry_is_not_stored_is_not_listed(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deselection finds a board's links through its stored entry alone: a board first
    selected whose entry a busy lease kept from the state writes no link, so deselecting
    it before a later turn stores the entry leaves none behind."""
    hub.board_item("acme", 7, repo=REPO, n=1)
    world.stored = {_issue(1)}
    busy = [True]

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        if busy[0]:
            raise OverloadedError("sources busy", retry_after_s=1)
        yield

    monkeypatch.setattr(step_module.source_ops, "sources_lease", lease)
    await _step(world, _src())
    assert (world.writes, hub.board_queries(), links.calls) == (0, [], [])
    busy[0] = False
    await _step(world, _src())
    assert _link() in _live(links, _issue(1))
    await _step(world, _src(_repo()))
    assert _live(links, _issue(1)) == {} and _state(world)["boards"] == {}


async def test_a_link_carries_its_heads_label_columns_and_follows_their_change(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every link and tombstone of an item copies its head's label set and removals; a
    head that takes other ones has its unchanged link written again with them."""

    async def carried() -> bool:
        return True

    monkeypatch.setattr(labels, "derivation_fleet_state", carried)
    hub.board_item("acme", 7, repo=REPO, n=1, values={"PVTSSF_status": "Todo"})
    hub.board_item("acme", 7, repo=REPO, n=2, values={"PVTSSF_status": "Todo"})
    world.stored = {_issue(1), _issue(2)}
    world.labels[_issue(1)] = {"label_set_id": 7, "reach_removed": ["eng#1:legal"]}
    await _step(world, _src())
    row = _live(links, _issue(1))[_link()]
    assert (row["label_set_id"], list(row["reach_removed"])) == (7, ["eng#1:legal"])
    before = links.mark()
    world.labels[_issue(1)] = {"label_set_id": 0, "reach_removed": ["eng#1:hr"]}
    await _step(world, _src())
    [(table, rows)] = links.calls[before:]
    assert table == "links" and [r["owner_uri"] for r in rows] == [_issue(1)]
    assert (rows[0]["label_set_id"], list(rows[0]["reach_removed"])) == (0, ["eng#1:hr"])
    assert rows[0]["attributes"] == {"status": "Todo"}
    # Gone from the board: its tombstone carries the head's label columns too.
    hub.boards[("acme", 7)].items.pop(0)
    before = links.mark()
    await _step(world, _src())
    [(_, [gone])] = links.calls[before:]
    assert (gone["owner_uri"], gone["removed"]) == (_issue(1), 1)
    assert (gone["label_set_id"], list(gone["reach_removed"])) == (0, ["eng#1:hr"])


async def test_a_labelled_member_waits_until_every_build_copies_its_labels(
    world: World, hub: FakeGitHub, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before every live build copies an owner head's label columns, a member whose head
    carries removals has no link, and the one it held is retracted; it is still counted a
    member, and the plain member beside it is linked. A fleet that cannot be read
    retracts nothing: the board waits `pending`."""
    gate: list[bool | None] = [None]

    async def carried() -> bool | None:
        return gate[0]

    monkeypatch.setattr(labels, "derivation_fleet_state", carried)
    hub.board_item("acme", 7, repo=REPO, n=1)
    hub.board_item("acme", 7, repo=REPO, n=2)
    world.stored = {_issue(1), _issue(2)}
    await _step(world, _src())
    assert _link() in _live(links, _issue(1))
    world.labels[_issue(1)] = {"label_set_id": 0, "reach_removed": ["eng#1:legal"]}
    before = links.mark()
    await _step(world, _src())
    assert _state(world)["boards"]["acme/7"]["status"] == "pending"
    assert links.calls[before:] == [] and _link() in _live(links, _issue(1))
    gate[0] = False
    await _step(world, _src())
    assert _live(links, _issue(1)) == {} and _link() in _live(links, _issue(2))
    assert _state(world)["boards"]["acme/7"]["counts"]["member"] == 2
    gate[0] = True
    await _step(world, _src())
    row = _live(links, _issue(1))[_link()]
    assert list(row["reach_removed"]) == ["eng#1:legal"]


async def test_a_source_with_no_board_reads_no_state(world: World, hub: FakeGitHub) -> None:
    result = await _step(world, _src(_repo()), detail={})
    assert world.states == {} and hub.requests == [] and result.kind_state == {}


def test_the_kind_takes_only_the_apps_credential() -> None:
    from server.knowledge.api.models_sources import KnowledgeSourceKindOptions

    assert not any("token" in f for f in KnowledgeSourceKindOptions.model_fields)
    with pytest.raises(ValueError):
        github.parse_credential(json.dumps({"token": "ghp_x"}))
