"""The sync turn of a `github` source (server/knowledge/app/source_sync_github.py) over the
in-memory registry and document store of test_knowledge_source_sync and the GitHub API of
`tests.unit.github_issues_fake`: what a turn lists, fetches and writes, where each
repository's listing resumes, and what it records of each repository. Every repository,
issue and comment is made up here."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import parse_iso_aware
from server.core.secrets_at_rest import seal
from server.knowledge.app import revalidation, source_sync
from server.knowledge.domain import failures, kinds
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.kinds import github
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.settings import settings
from tests.unit.github_issues_fake import (
    EPOCH,
    INSTALLATION,
    MARKED_LEVELS,
    FakeGitHub,
    at,
    credential,
    pem,
)
from tests.unit.hold_deferral_fakes import Records
from tests.unit.hold_deferral_fakes import records as records  # the fixture
from tests.unit.test_knowledge_source_sync import _detail, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

API, WEB = "acme/api", "acme/web"
# The time the revalidation pass reads (`revalidation._now`), a month past the fake's epoch.
REVALIDATED_AT = EPOCH + timedelta(days=31)


def _item(full_name: str, **kw: Any) -> dict[str, Any]:
    owner, name = full_name.split("/")
    return {"type": "repository", "id": full_name, "owner": owner, "name": name, **kw}


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture(autouse=True)
def stuck_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing page is stuck at its first failure, as `knowledge_page_retries` 0 makes it:
    these cases hold what a failed page keeps and retires, and
    test_github_source_page_step the smaller pages asked before."""
    monkeypatch.setattr(settings, "knowledge_page_retries", 0)


def _github(key: str, **kw: Any) -> KnowledgeSource:
    fields = {
        "kind": "github",
        "config": {},
        "items": [_item(API), _item(WEB)],
        "credential_enc": seal("knowledge_sources.credential", credential(key)),
        **kw,
    }
    return dataclasses.replace(_source(), **fields)


@pytest.fixture
def hub(world: _World, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub(key[1]).install(monkeypatch)
    fake.repo(API)
    fake.repo(WEB)
    world.sources = [_github(key[0])]
    monkeypatch.setattr(revalidation, "_now", lambda: REVALIDATED_AT)
    monkeypatch.setattr(revalidation.store, "revalidation_page", functools.partial(_page, world))
    return fake


async def _page(
    world: _World, org: str, namespace: str, tag: str, after: str, limit: int, *, ch: Any = None
) -> tuple[list[dict[str, Any]], str]:
    """The revalidation pass's page of the world's copies past `after`, each written when
    its `ingested_at` says, else when the pass runs, so a turn's own writes are not due."""
    uris = sorted(u for u, d in world.docs.items() if tag in d["tags"] and u > after)[:limit]
    now = revalidation._now().replace(tzinfo=None)
    rows = [
        {
            "source_uri": u,
            "ingested_at": world.docs[u].get("ingested_at") or now,
            "metadata": json.dumps(world.docs[u]["metadata"]),
        }
        for u in uris
    ]
    return rows, uris[-1] if uris else ""


def _sync(**kw: Any) -> source_sync.PassResult:
    return asyncio.run(source_sync.run_sync(**kw))


def _repositories(world: _World) -> dict[str, Any]:
    return _detail(world)["github_repositories"]


def _upserted(world: _World) -> dict[str, Any]:
    return {inp.source_uri: inp for inp, _ in world.upserts}


def _removals(world: _World) -> dict[str, str]:
    """Each retirement's address and the mechanism its audit row names; a row that names a
    listing's count or digest fails, since no GitHub retirement is a listing's."""
    found: dict[str, str] = {}
    for row in world.audits:
        if row["event"] == "knowledge.delete":
            subject = row["subject"]
            assert "listing_count" not in subject and "listing_digest" not in subject
            found[subject["source_uri"]] = subject["mechanism"]
    return found


def _whole_list_due(world: _World) -> None:
    """The next turn reads the installation's whole list, as one a full interval later."""
    detail = _detail(world)
    detail.pop("github_installation_listed_at", None)
    world.states["decks"]["detail"] = source_sync.json.dumps(detail)


def test_a_turn_writes_every_issue_of_each_repository_and_no_pull_request(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10, created=5, labels=("bug",), state="closed")
    hub.comment(API, 1, body="Seen on the main branch too.", minute=7)
    hub.issue(API, 2, updated=11, pull_request=True)
    hub.issue(WEB, 3, updated=12, login="dependabot[bot]", user_id=900)
    result = _sync()
    assert result.changed == 2 and result.failed == 0
    written = _upserted(world)
    assert set(written) == {"github://acme/api/issues/1", "github://acme/web/issues/3"}
    inp = written["github://acme/api/issues/1"]
    assert world.upserts[0][1] == SYNC_WORKER_ACTOR and inp.source_class == "imported"
    assert inp.title == "#1 Issue 1"
    assert inp.source_link == "https://github.com/acme/api/issues/1"
    assert "Seen on the main branch too." in inp.content
    # The base tags, the issue's own and the managed ones (author, creation month, repo).
    assert inp.tags == [
        "source-kind:design_doc",
        "source:decks",
        "repository:acme/api",
        "state:closed",
        "label:bug",
        "author:ana",
        "created:2026-01",
        "repo:abc",
    ]
    meta = inp.metadata
    assert meta["source_kind"] == "github" and meta["ingested_from"] == "acme/api#1"
    assert meta["source_revision"] == at(10) and meta["ingested_format"] == "markdown"
    assert meta["source_created_at"] == "2026-01-01T00:05:00+00:00"
    assert (meta["source_author"], meta["source_item_type"]) == ("ana", "issue_thread")
    assert meta["source_status"] == "current"
    # Each author is keyed by user id, the key a keep-out entry may hold.
    turn_map = world.turn_maps["github://acme/api/issues/1"]
    assert {"uid:github:id:501", "uid:github:id:502"} <= set(turn_map.speaker_keys())
    states = _repositories(world)
    assert states[API]["status"] == "ok" and states[API]["documents"] == 1
    assert states[WEB]["documents"] == 1 and states[API]["repo_id"] == 1000


def test_a_changed_issue_is_written_again_and_an_unchanged_one_is_not_fetched(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="First.")
    hub.issue(API, 2, updated=11)
    hub.comment(API, 2, body="Second.")
    _sync()
    hub.requests.clear()
    world.upserts.clear()
    hub.comment(API, 2, body="Third.")
    hub.issue(API, 2, updated=20)
    result = _sync()
    assert result.changed == 1
    assert list(_upserted(world)) == ["github://acme/api/issues/2"]
    assert "Third." in world.upserts[0][0].content
    # The listing starts from the stamp, a minute before the last change it saw.
    listing = next(r for r in hub.requests if r.url.path == f"/repos/{API}/issues")
    assert listing.url.params["since"] == "2026-01-01T00:10:00.000Z"
    assert hub.graphql_numbers() == [2]


def test_a_quiet_turn_sends_the_stated_number_of_requests(world: _World, hub: FakeGitHub) -> None:
    """Fails when a quiet turn of a source of two repositories, one issue each, sends more
    or fewer requests than tests/unit/source_quiet_turns.py and the page state."""
    from tests.unit.source_quiet_turns import by_name

    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=11)
    first = _sync()
    assert (first.changed, _detail(world)["status"]) == (2, "ok")
    hub.requests.clear()
    world.upserts.clear()
    quiet = _sync()
    assert (quiet.changed, quiet.removed, world.upserts) == (0, 0, [])
    assert len(hub.requests) == by_name("github").requests, hub.paths()


def test_an_issue_without_comments_sends_no_comment_query(
    world: _World, hub: FakeGitHub, upstream_budgets: FakeBudgets
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    assert "github://acme/api/issues/1" in _upserted(world)
    assert hub.graphql_numbers() == []
    assert not [k for k in upstream_budgets.rows if k.method_class == "graphql"]


def test_the_stamp_follows_each_whole_page_and_a_cut_turn_resumes_from_it(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 1051):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    assert len(world.upserts) == 400
    # Each page after the first starts again at the issue the page before ended on, so
    # four pages name 397 issues; the fifth met the pass bound: the stamp is the fourth's.
    assert _listings(hub, API)[:3] == ["", "2026-01-01T01:39:59.000Z", "2026-01-01T03:18:59.000Z"]
    state = _repositories(world)[API]
    assert state["stamp"] == "2026-01-01T06:36:00.000Z"  # at(397) less a minute
    assert "listed_at" not in state
    started = state["first_listing_at"]
    hub.requests.clear()
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2000)
    _sync()
    assert len(world.upserts) == 1050
    # The first listing resumed and ended: a full one from its first turn's start, so
    # no listing from the first page follows it.
    listings = _listings(hub, API)
    assert listings[0] == "2026-01-01T06:36:00.000Z" and "" not in listings
    state = _repositories(world)[API]
    newest = parse_iso_aware(at(1050))
    assert newest is not None
    assert state["stamp"] == source_sync.stamp_of(newest - timedelta(seconds=60))
    assert state["status"] == "ok" and state["documents"] == 1050
    assert state["full_listed_at"] == started and "first_listing_at" not in state


def test_the_first_listing_adds_each_turn_s_issues_and_stays_once_it_ended(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source's first listing, which reads on over turns from each
    repository's stamp, keeps only its largest turn's issues in place of their sum, a turn
    with a stamp begins a listing, or a quiet turn after it takes the ended listing's
    place."""
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 100)
    _sync()
    first = passes.ListingProgress.of(_detail(world))
    assert first is not None and not first.ended_at and first.base_done >= len(world.upserts)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 2000)
    _sync()
    done = passes.ListingProgress.of(_detail(world))
    assert done is not None and done.ended_at and done.started_at == first.started_at
    assert len(world.upserts) == 250 and 250 <= done.base_done < 250 + 4
    _sync()
    assert passes.ListingProgress.of(_detail(world)) == done


def test_author_tags_follow_the_option_and_the_author_is_stamped_either_way(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    assert "author:ana" in world.upserts[0][0].tags
    world.upserts.clear()
    off = {kinds.AUTHOR_TAGS.key: False}
    world.sources = [dataclasses.replace(world.sources[0], kind_options=off)]
    hub.issue(API, 1, updated=30)
    _sync()
    [(inp, _)] = world.upserts
    assert not any(t.startswith("author:") for t in inp.tags)
    assert inp.metadata["source_author"] == "ana"
    assert "repository:acme/api" in inp.tags


def test_a_repository_s_listing_time_moves_on_a_turn_that_changes_nothing(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    first = _repositories(world)[API]["listed_at"]
    _sync()
    second = _repositories(world)[API]["listed_at"]
    assert second > first
    found = github.synced_at(_detail(world), github.address(API, 1))
    assert found is not None and found.isoformat() == second


def test_a_private_repository_is_read_only_once_attested(world: _World, hub: FakeGitHub) -> None:
    hub.repo("acme/secret", private=True)
    hub.issue("acme/secret", 1, updated=10)
    hub.issue(API, 2, updated=10)
    src = world.sources[0]
    world.sources = [dataclasses.replace(src, items=[*src.items, _item("acme/secret")])]
    _sync()
    assert set(_upserted(world)) == {"github://acme/api/issues/2"}
    state = _repositories(world)["acme/secret"]
    assert "stamp" not in state
    assert (state["status"], state["status_reason"]) == ("no_access", "private_unattested")
    # Each entry records what its turn found, which a fresh read applies the same rule to.
    assert (state["private"], _repositories(world)[API]["private"]) == (True, False)
    assert _detail(world)["error"] == "no_access: acme/secret"
    # An attestation covers the private repositories it was given for, by GitHub's id.
    other = _attested(hub, API)
    world.sources = [dataclasses.replace(world.sources[0], kind_options=other)]
    _sync()
    assert "github://acme/secret/issues/1" not in _upserted(world)
    assert _repositories(world)["acme/secret"]["status_reason"] == "private_unattested"
    world.sources = [
        dataclasses.replace(world.sources[0], kind_options=_attested(hub, "acme/secret"))
    ]
    _sync()
    assert "github://acme/secret/issues/1" in _upserted(world)
    assert _repositories(world)["acme/secret"]["status"] == "ok"


def _attested(hub: FakeGitHub, *names: str) -> dict[str, Any]:
    """The kind options of a source whose attestation covers the repositories `names`."""
    covered = [(hub.repos[n].repo_id, n) for n in names]
    return {"private_repositories_attested": github.attestation({"at": at(0)}, covered)}


def test_an_attested_private_repository_a_cut_installation_list_misses_is_read(
    world: _World, hub: FakeGitHub
) -> None:
    hub.repo("acme/secret", private=True)
    hub.issue("acme/secret", 1, updated=10)
    attested = _attested(hub, "acme/secret")
    items = [_item(API), _item("acme/secret")]
    world.sources = [dataclasses.replace(world.sources[0], items=items, kind_options=attested)]
    # The installation's list stops at its first page: GitHub is asked of each repository.
    hub.queue("/installation/repositories", httpx.Response(502))
    _sync()
    assert "github://acme/secret/issues/1" in _upserted(world)
    assert _repositories(world)["acme/secret"]["status"] == "ok"
    assert "/repos/acme/secret" in hub.paths()


def test_a_public_repository_outside_the_installation_is_read(
    world: _World, hub: FakeGitHub
) -> None:
    hub.repo("acme/open", installed=False)
    hub.issue("acme/open", 4, updated=10)
    hub.repo("acme/hidden", private=True, installed=False)
    src = world.sources[0]
    items = [*src.items, _item("acme/open"), _item("acme/hidden")]
    world.sources = [dataclasses.replace(src, items=items)]
    result = _sync()
    assert "github://acme/open/issues/4" in _upserted(world)
    # One the token cannot see is named, and fails the turn.
    states = _repositories(world)
    assert states["acme/open"]["status"] == "ok"
    assert (states["acme/hidden"]["status"], states["acme/hidden"]["status_reason"]) == (
        "no_access",
        "http_404",
    )
    assert result.failed == 1 and _detail(world)["error"] == "no_access: acme/hidden"


def test_a_repository_removed_from_the_items_has_its_issues_retired_then_its_entry_dropped(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=10)
    _sync()
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.requests.clear()
    _sync()
    # The admin's item list asked for it: no lookup, no listing of it.
    address = github.address(WEB, 2)
    assert address not in world.docs and github.address(API, 1) in world.docs
    assert _removals(world) == {address: "scope_change"}
    assert f"/repos/{WEB}/issues" not in hub.paths() and hub.lookups() == []
    # Its entry stays while the turn's read of the copies held one of its issues, and
    # counts what the turn left of them.
    assert _repositories(world)[WEB]["documents"] == 0
    _sync()
    assert WEB not in _repositories(world)


def test_a_repository_s_state_keeps_keys_this_build_does_not_write(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    _sync()
    detail = _detail(world)
    detail["github_repositories"][API]["later_key"] = {"kept": True}
    world.states["decks"]["detail"] = source_sync.json.dumps(detail)
    _sync()
    assert _repositories(world)[API]["later_key"] == {"kept": True}


def test_a_rate_limit_ends_the_turn_and_names_when_the_repository_reads_again(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.queue(
        f"/repos/{API}/issues",
        httpx.Response(403, headers={"x-ratelimit-remaining": "0", "retry-after": "120"}),
    )
    _sync()
    detail = _detail(world)
    assert detail["status"] == "rate_limited"
    state = detail["github_repositories"][API]
    assert state["status"] == "rate_limited" and state["reset_at"]
    assert "stamp" not in state
    # Nothing more was asked of GitHub after the limit.
    assert hub.paths()[-1] == f"/repos/{API}/issues"
    assert world.upserts == []


def test_an_installation_that_could_write_fails_the_turn_naming_the_permission(
    world: _World, hub: FakeGitHub
) -> None:
    hub.permissions = {"issues": "write", "metadata": "read"}
    hub.issue(API, 1, updated=10)
    _sync()
    detail = _detail(world)
    assert detail["status"] == "credential_invalid"
    assert detail["error"] == "write permission: issues:write"
    assert world.upserts == []


def test_a_turn_s_failure_names_no_permission_or_level_of_another_shape(
    world: _World, hub: FakeGitHub
) -> None:
    hub.permissions = {"issues": "read", "metadata": "read", "<b>": "write", "contents": "w" * 40}
    _sync()
    named = "contents:unrecognised_level, unrecognised_permission"
    assert _detail(world)["error"] == "write permission: " + named


@pytest.mark.parametrize("level", list(MARKED_LEVELS.values()), ids=list(MARKED_LEVELS))
def test_a_turn_s_failure_holds_nothing_of_a_level_of_another_shape(
    world: _World, hub: FakeGitHub, level: Any
) -> None:
    """Fails when the source's sync state holds any of a level the installation's answer
    states in another shape."""
    hub.permissions = {"issues": "read", "metadata": "read", "contents": level}
    _sync()
    assert _detail(world)["error"] == "write permission: contents:unrecognised_level"
    assert "marker" not in world.states["decks"]["detail"]


def test_a_turn_s_failure_of_many_permissions_is_cut_as_a_client_error_is(
    world: _World, hub: FakeGitHub
) -> None:
    """Fails when the stored text grows with the number of permissions the answer names."""
    many = {f"perm_{chr(97 + i // 26)}{chr(97 + i % 26)}": "write" for i in range(40)}
    hub.permissions = {"issues": "read", "metadata": "read", **many}
    _sync()
    error = _detail(world)["error"]
    assert error.startswith("write permission: perm_aa:write, perm_ab:write") and len(error) == 200


@pytest.mark.parametrize("status", [403, 404])
def test_an_installation_github_refuses_fails_the_turn_as_a_credential_to_rotate(
    world: _World, hub: FakeGitHub, status: int
) -> None:
    # 404: no such installation of the App, or it was uninstalled; 403: it is suspended.
    path = f"/app/installations/{INSTALLATION}/access_tokens"
    hub.queue(path, httpx.Response(status, json={"message": "refused"}))
    hub.issue(API, 1, updated=10)
    _sync()
    detail = _detail(world)
    assert detail["status"] == "credential_invalid"
    assert detail["error"] == f"github installation: http_{status}"
    assert world.upserts == []


def test_a_credential_that_is_no_app_credential_fails_closed(
    world: _World, hub: FakeGitHub
) -> None:
    sealed = seal("knowledge_sources.credential", "not an app credential")
    world.sources = [dataclasses.replace(world.sources[0], credential_enc=sealed)]
    _sync()
    assert _detail(world)["status"] == "credential_invalid"
    assert hub.requests == []


def test_a_failed_listing_keeps_that_repository_s_stamp_and_reads_the_others(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=10)
    hub.queue(f"/repos/{API}/issues", httpx.Response(502))
    _sync()
    assert set(_upserted(world)) == {"github://acme/web/issues/2"}
    states = _repositories(world)
    assert "stamp" not in states[API] and states[WEB]["status"] == "ok"
    assert (states[API]["status"], states[API]["status_reason"]) == ("no_access", "http_502")
    assert _detail(world)["status"] == "failed"


def test_the_sync_block_shows_each_repository(world: _World, hub: FakeGitHub) -> None:
    from server.knowledge.domain import sources as domain

    hub.issue(API, 1, updated=10)
    _sync()
    shown = domain.sync_of(world.states["decks"]["detail"])["repositories"]
    assert [r["repository"] for r in shown] == [API, WEB]
    assert shown[0]["status"] == "ok" and shown[0]["documents"] == 1
    assert shown[0]["stamp"] == "2026-01-01T00:09:00.000Z"


def _listings(hub: FakeGitHub, full_name: str) -> list[str]:
    """The `since` of each page of the repository's issues asked by its name, '' for none:
    every page but one a next link names."""
    return [
        r.url.params.get("since", "")
        for r in hub.requests
        if r.url.path == f"/repos/{full_name}/issues"
    ]


def test_an_issue_that_waits_holds_the_stamp_below_it_over_every_later_page(
    world: _World, hub: FakeGitHub
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.page_size = 2
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="Seen again.")
    for n in (2, 3, 4):
        hub.issue(API, n, updated=10 + n)
    # The first issue's comments cannot be read; the second page is clean.
    hub.queue("/graphql", httpx.Response(502))
    _sync()
    assert set(_upserted(world)) == {f"github://acme/api/issues/{n}" for n in (2, 3, 4)}
    state = _repositories(world)[API]
    assert state["stamp"] == "2026-01-01T00:09:00.000Z"  # at(10) less a minute
    # Read, though its listing did not reach its end.
    assert "listed_at" not in state and state["status"] == "ok"
    hub.requests.clear()
    world.upserts.clear()
    _sync()
    assert _listings(hub, API)[0] == "2026-01-01T00:09:00.000Z"
    assert list(_upserted(world)) == ["github://acme/api/issues/1"]
    state = _repositories(world)[API]
    assert state["status"] == "ok" and state["stamp"] == "2026-01-01T00:13:00.000Z"


@pytest.mark.parametrize(
    ("answer", "failed"),
    [
        (httpx.Response(503), ("no_access", "http_503")),
        (
            httpx.Response(403, headers={"x-ratelimit-remaining": "0", "retry-after": "120"}),
            ("rate_limited", ""),
        ),
    ],
)
def test_a_repository_read_again_is_ok_while_one_of_its_issues_waits(
    world: _World,
    hub: FakeGitHub,
    upstream_budgets: FakeBudgets,
    answer: httpx.Response,
    failed: tuple[str, str],
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="Seen again.")
    hub.queue(f"/repos/{API}/issues", answer)
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state.get("status_reason", "")) == failed
    upstream_budgets.advance(600)  # past the rate limit's pause
    # The next turn reads it, though the issue's comments cannot be read yet.
    hub.queue("/graphql", httpx.Response(502))
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"], state["reset_at"]) == ("ok", "", "")
    assert "listed_at" not in state and world.upserts == []


def test_a_full_sync_request_lists_every_issue_once(world: _World, hub: FakeGitHub) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    _sync()
    # A listing from the start is a full one: the next turn lists changes alone.
    first = _repositories(world)[API]["full_listed_at"]
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:09:00.000Z"]
    _ask_full(world)
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:09:00.000Z", ""]
    state = _repositories(world)[API]
    assert state["full_listed_at"] > first and (state["phase"], state["full_since"]) == ("", "")
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:09:00.000Z"]


def _ask_full(world: _World) -> None:
    """A person's full sync request, made now."""
    from server.core.datetimes import utc_now

    detail = _detail(world)
    detail |= {"full": True, "requested_at": utc_now().isoformat(timespec="microseconds")}
    world.states["decks"]["detail"] = source_sync.json.dumps(detail)


def test_a_full_listing_the_pass_cuts_resumes_from_its_own_cursor(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    assert len(world.upserts) == 250
    # An ignore list changes every issue's revision; a full listing recomposes each one.
    item = _item(API, ignore_labels=["wontfix"])
    # No request: the turn lists the repository whole once its lists changed.
    world.sources = [dataclasses.replace(world.sources[0], items=[item])]
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 150)
    world.upserts.clear()
    _sync()
    # Two changed issues, then the full listing's first page and 48 of its second.
    assert len(world.upserts) == 150
    state = _repositories(world)[API]
    assert (state["phase"], state["full_since"]) == ("list", "2026-01-01T01:39:00.000Z")
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    world.upserts.clear()
    hub.requests.clear()
    _sync()
    # The listing of changes, then the full listing from its cursor, over two pages.
    assert _listings(hub, API) == [
        "2026-01-01T04:09:00.000Z",
        "2026-01-01T01:39:00.000Z",
        "2026-01-01T03:17:59.000Z",
    ]
    assert len(world.upserts) == 100  # issues 149 to 248
    state = _repositories(world)[API]
    assert (state["phase"], state["full_since"], state["status"]) == ("", "", "ok")
    # Once every issue carries the lists, the next turn lists changes alone.
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T04:09:00.000Z"]


def test_a_full_listing_due_outlasts_a_listing_of_changes_that_waits(
    world: _World, hub: FakeGitHub
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    _sync()
    hub.issue(API, 2, updated=20)
    hub.comment(API, 2, body="Seen again.")
    _ask_full(world)
    # Issue 2's comments cannot be read on any pass it waits: each listing of changes ends
    # on it, and the turn of its last pass, which gives it up, settles the request.
    for _ in range(failures.GIVE_UP_PASSES):
        hub.queue("/graphql", httpx.Response(502))
        _sync()
    assert "full" not in _detail(world) and _repositories(world)[API]["phase"] == "list"
    # The full listing it asked for runs at the next turn all the same.
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:19:00.000Z", ""]
    assert _repositories(world)[API]["phase"] == ""


def test_a_full_sync_asked_for_during_a_full_listing_lists_the_repository_again(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index.pass_budget import PassBudget

    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    _ask_full(world)
    # The full listing is cut after its first page.
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: len(_listings(hub, API)) >= 2)
    hub.requests.clear()
    _sync()
    state = _repositories(world)[API]
    assert (state["phase"], state["full_since"]) == ("list", "2026-01-01T01:39:00.000Z")
    begun = parse_iso_aware(state["full_started_at"])
    # Asked for again: the page the listing read is older than the request.
    _ask_full(world)
    asked = parse_iso_aware(_detail(world)["requested_at"])
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: False)
    hub.requests.clear()
    _sync()
    assert _listings(hub, API)[:2] == ["2026-01-01T04:09:00.000Z", ""]
    state = _repositories(world)[API]
    listed = parse_iso_aware(state["full_listed_at"])
    assert begun is not None and asked is not None and listed is not None
    assert begun < asked <= listed
    assert state["phase"] == "" and "full_started_at" not in state


def test_a_full_listing_resumed_over_turns_records_its_own_start(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    # An ignore-list change starts a full listing the pass cuts.
    item = _item(API, ignore_labels=["wontfix"])
    world.sources = [dataclasses.replace(world.sources[0], items=[item])]
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 150)
    _sync()
    begun = _repositories(world)[API]["full_started_at"]
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    state = _repositories(world)[API]
    assert (state["phase"], state["full_listed_at"]) == ("", begun)
    assert "full_started_at" not in state


def test_a_held_issue_its_suite_releases_is_written_by_a_full_listing(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.test_knowledge_source_sync import _suite_holds

    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    suite = _suite_holds(world, monkeypatch, github.address(API, 1))
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=20)
    _sync()
    assert list(_upserted(world)) == ["github://acme/api/issues/2"]
    assert list(_detail(world)["checks_held"]) == ["acme/api#1"]
    # Unchanged since the stamp, the issue is named again by a full listing alone.
    suite["state"][github.address(API, 1)] = "satisfied"
    world.upserts.clear()
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:19:00.000Z", ""]
    assert list(_upserted(world)) == ["github://acme/api/issues/1"]
    assert "checks_held" not in _detail(world)


def _held_then_released(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch, item: dict[str, Any]
) -> dict[str, Any]:
    """A turn whose required suite holds issue 1 of `item`'s repository and writes issue 2;
    the suite then passes issue 1's text. Returns the suite."""
    from tests.unit.test_knowledge_source_sync import _suite_holds

    world.sources = [dataclasses.replace(world.sources[0], items=[item])]
    suite = _suite_holds(world, monkeypatch, github.address(API, 1))
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=20)
    _sync()
    assert list(_detail(world)["checks_held"]) == ["acme/api#1"]
    suite["state"][github.address(API, 1)] = "satisfied"
    world.upserts.clear()
    hub.requests.clear()
    return suite


def test_a_released_held_issue_that_is_gone_is_forgotten_by_the_full_listing(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _held_then_released(world, hub, monkeypatch, _item(API))
    hub.issues[API] = [i for i in hub.issues[API] if i["number"] != 1]
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:19:00.000Z", ""]
    assert "checks_held" not in _detail(world) and world.upserts == []
    # Nothing is held any more: the next turn lists changes alone.
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:19:00.000Z"]


def test_a_released_held_issue_now_ignored_is_forgotten(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    _held_then_released(world, hub, monkeypatch, _item(API, ignore_labels=["wontfix"]))
    hub.issue(API, 1, updated=30, labels=("wontfix",))
    _sync()
    assert "checks_held" not in _detail(world) and world.upserts == []
    hub.requests.clear()
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:29:00.000Z"]


def test_a_given_up_issue_is_tried_again_by_the_next_full_listing(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="Seen again.")
    hub.queue("/graphql", httpx.Response(200, json={"errors": [{"type": "NOT_FOUND"}]}))
    _sync()
    assert world.upserts == []
    assert _detail(world)["file_waits"]["acme/api#1"][2] == "not_found"
    # Unchanged, it costs no fetch until a full listing grants it one more try.
    _sync()
    assert hub.graphql_numbers() == [1]
    monkeypatch.setattr(settings, "knowledge_source_sync_full_interval_seconds", 0)
    _sync()
    assert list(_upserted(world)) == ["github://acme/api/issues/1"]
    assert hub.graphql_numbers() == [1, 1]


def test_an_issue_changed_between_two_pages_moves_no_other_past_the_listing(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.page_size = 2
    for n in range(1, 6):
        hub.issue(API, n, updated=9 + n)
    answer = hub.answer
    pages: list[str] = []

    def edited_after_the_first_page(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if request.url.path.endswith("/issues"):
            pages.append(request.url.params.get("since", ""))
            if len(pages) == 1:
                # Issue 1 moves to the end of the order: an offset next link would now
                # start past issue 3.
                hub.issue(API, 1, updated=30)
        return response

    monkeypatch.setattr(hub, "answer", edited_after_the_first_page)
    _sync()
    written = [inp.source_uri for inp, _ in world.upserts]
    assert sorted(set(written)) == [github.address(API, n) for n in range(1, 6)]
    # Issue 1 at its first change, then at its new one; every later page by change time.
    assert written.count(github.address(API, 1)) == 2
    assert pages[1] == "2026-01-01T00:10:59.000Z"  # a second before issue 2's change
    state = _repositories(world)[API]
    assert state["status"] == "ok" and state["documents"] == 5


def test_a_listing_of_unchanged_issues_stops_at_the_time_bound_between_pages(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index.pass_budget import PassBudget

    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 251):
        hub.issue(API, n, updated=n)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 400)
    _sync()
    assert len(world.upserts) == 250
    _ask_full(world)
    hub.requests.clear()
    world.upserts.clear()
    # The time budget runs out once the listing of changes and one page of the full
    # listing, every issue on it unchanged, were asked.
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: len(_listings(hub, API)) >= 2)
    _sync()
    assert world.upserts == [] and _listings(hub, API) == ["2026-01-01T04:09:00.000Z", ""]
    detail = _detail(world)
    assert detail["status"] != "rate_limited" and detail["cut_reason"] == "time"
    state = _repositories(world)[API]
    assert (state["phase"], state["full_since"]) == ("list", "2026-01-01T01:39:00.000Z")
    assert state["status"] == "ok"
    # The next turn resumes the full listing from its cursor, not from the first page.
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: False)
    hub.requests.clear()
    _sync()
    listings = _listings(hub, API)
    assert listings[:2] == ["2026-01-01T04:09:00.000Z", "2026-01-01T01:39:00.000Z"]
    assert "" not in listings
    assert _repositories(world)[API]["phase"] == ""


def test_a_page_past_the_byte_bound_is_asked_again_in_smaller_pages(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.clients import github_issues

    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 31):
        hub.issue(API, n, updated=n, body=(f"Report {n}. " + "x" * 3000) if n <= 3 else "")
    # Pages of the 30 issues and of the first 25 pass the bound, the first 5 do not, and
    # neither do the 26 from the fifth on.
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 12_000)
    _sync()
    assert len(world.upserts) == 30
    sizes = [r.url.params["per_page"] for r in hub.requests if r.url.path.endswith("/issues")]
    # The page after the small one is asked whole again.
    assert sizes == ["100", "25", "5", "100"]
    assert _repositories(world)[API]["status"] == "ok"
    # Past the smallest page, the repository is `no_access` and keeps its stamp.
    stamp = _repositories(world)[API]["stamp"]
    hub.issue(API, 31, updated=40, body="y" * 5000)
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 2_000)
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"], state["stamp"]) == (
        "no_access",
        "too_large",
        stamp,
    )


def test_a_turn_cut_inside_a_repository_starts_the_next_turn_after_it(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(1, 151):
        hub.issue(API, n, updated=n)
    hub.issue(WEB, 1, updated=5)
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 100)
    _sync()
    assert {inp.source_uri.rpartition("/issues")[0] for inp, _ in world.upserts} == {
        "github://acme/api"
    }
    assert _detail(world)["github_next"] == WEB
    hub.requests.clear()
    _sync()
    # The repository after the cut one is read first; the cut one resumes after it.
    listed = [r.url.path for r in hub.requests if r.url.path.endswith("/issues")]
    assert listed[0] == f"/repos/{WEB}/issues"
    assert github.address(WEB, 1) in _upserted(world)
    assert _repositories(world)[API]["stamp"] > "2026-01-01T01:39:00.000Z"


def test_the_installation_s_list_is_read_only_as_far_as_it_names_the_items(
    world: _World, hub: FakeGitHub
) -> None:
    for n in range(250):
        hub.repo(f"acme/r{n:03d}")
    hub.issue(API, 1, updated=10)
    _sync()
    # The first turn reads the whole list, which counts a repository it lacks.
    assert hub.paths().count("/installation/repositories") == 3
    assert _detail(world)["github_installation_listed_at"]
    hub.requests.clear()
    _sync()
    # Both items are on the list's first page: its two other pages are not asked.
    assert hub.paths().count("/installation/repositories") == 1
    assert _repositories(world)[WEB]["status"] == "ok"


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (httpx.ConnectError("refused"), "unreachable"),
        (httpx.Response(200, content=b"<html>"), "bad_answer"),
        (httpx.Response(503), "http_503"),
    ],
)
def test_a_listing_that_fails_names_why(
    world: _World,
    hub: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    answer: httpx.Response | Exception,
    reason: str,
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    served = hub.answer

    def failing(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/issues"):
            return served(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(hub, "answer", failing)
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"]) == ("no_access", reason)


def test_a_credential_no_root_opens_is_logged_for_the_operator(
    world: _World, hub: FakeGitHub, caplog: pytest.LogCaptureFixture
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], credential_enc="not-sealed-here")]
    with caplog.at_level("WARNING"):
        _sync()
    assert _detail(world)["status"] == "credential_invalid" and hub.requests == []
    assert any("opens under no root" in r.getMessage() for r in caplog.records)


def test_a_turn_that_leaves_every_repository_listed_whole_reads_the_source_s_fields(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[int] = []
    monkeypatch.setattr(
        source_sync.catalog_probe,
        "record_fields",
        lambda _src, *, read: recorded.append(read),
    )
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="First.")
    hub.issue(WEB, 2, updated=10)
    hub.queue("/graphql", httpx.Response(502))
    _sync()
    # The issue of acme/api waits on its comments: that repository is not listed whole.
    assert "full_listed_at" not in _repositories(world)[API] and recorded == []
    _sync()
    assert len(recorded) == 1 and recorded[0] > 0
    _sync()
    # No full listing was due, so none ended: the fields stand.
    assert len(recorded) == 1


# ---- what retires a stored issue, and what never does ----------------------------------


def test_an_issue_an_ignored_label_leaves_out_is_retired_by_the_rule_and_written_again(
    world: _World, hub: FakeGitHub
) -> None:
    world.sources = [
        dataclasses.replace(world.sources[0], items=[_item(API, ignore_labels=["wontfix"])])
    ]
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=10)
    _sync()
    address = github.address(API, 1)
    assert address in world.docs
    # Labelled upstream: the label changed the issue, so the next listing of changes names it.
    hub.issue(API, 1, updated=20, labels=("wontfix",))
    hub.requests.clear()
    _sync()
    assert address not in world.docs and github.address(API, 2) in world.docs
    assert _removals(world) == {address: "rule"} and hub.lookups() == []
    assert _repositories(world)[API]["documents"] == 1
    # The label removed: the issue is written again.
    hub.issue(API, 1, updated=30)
    _sync()
    assert address in world.docs


def test_the_turn_that_lists_every_repository_whole_records_an_ignored_label_s_issue(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the turn that ends a repository's listing, every repository listed whole,
    records no issue an ignored label left out, records it under another rule than the
    label as the item's list holds it, or a turn that ends no listing records again."""
    from server.knowledge.app import source_unread

    rows: list[dict[str, Any]] = []

    async def fleet_at_cached(migration: int) -> bool:
        return True

    async def insert(found: list[dict[str, Any]]) -> None:
        rows.extend(found)

    monkeypatch.setattr(source_unread.instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(source_unread.store, "insert", insert)
    world.sources = [
        dataclasses.replace(world.sources[0], items=[_item(API, ignore_labels=["wontfix"])])
    ]
    hub.issue(API, 1, updated=10, labels=("WontFix",))
    hub.issue(API, 2, updated=10)
    _sync()
    recorded = _detail(world)["unread"]
    assert recorded["shared"]["counts"] == {"ignored_label": 1}
    assert [(r["reason"], r["rule_id"], r["address"]) for r in rows] == [
        ("ignored_label", "label:wontfix", github.address(API, 1))
    ]
    _sync()
    assert _detail(world)["unread"] == recorded and len(rows) == 1


def test_an_ignored_commenter_loses_only_comments_and_an_ignored_author_loses_issues(
    world: _World, hub: FakeGitHub
) -> None:
    items = [_item(API, ignore_comment_authors=["bot-x"])]
    world.sources = [dataclasses.replace(world.sources[0], items=items)]
    hub.issue(API, 1, updated=10)
    hub.comment(API, 1, body="Noise from the bot.", login="bot-x", user_id=777)
    hub.comment(API, 1, body="A person's reply.")
    hub.issue(API, 2, updated=11, login="bot-x", user_id=777)
    _sync()
    one, two = github.address(API, 1), github.address(API, 2)
    assert "A person's reply." in world.docs[one]["content"]
    assert "Noise from the bot." not in world.docs[one]["content"]
    assert two in world.docs  # the commenter's own issue stays
    # The item's lists change: the repository is listed whole at once, from its first issue.
    items = [_item(API, ignore_issue_authors=["bot-x"])]
    world.sources = [dataclasses.replace(world.sources[0], items=items)]
    hub.requests.clear()
    _sync()
    assert "" in _listings(hub, API)
    assert two not in world.docs and _removals(world) == {two: "rule"}
    assert "Noise from the bot." in world.docs[one]["content"]


def test_a_swept_issue_is_retired_only_when_its_own_lookup_answers_it_gone_or_moved(
    world: _World, hub: FakeGitHub
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 6):
        hub.issue(API, n, updated=n)
    _sync()
    # 1 deleted (404), 2 deleted (410), 3 transferred to another repository, 4 still its
    # repository's, which was renamed (the redirect names the same id), 5 still listed.
    hub.issues[API] = [i for i in hub.issues[API] if i["number"] == 5]
    moved = "https://api.github.com/repositories/{}/issues/9"
    hub.queue(f"/repos/{API}/issues/2", httpx.Response(410))
    hub.queue(
        f"/repos/{API}/issues/3", httpx.Response(301, headers={"location": moved.format(2000)})
    )
    renamed = moved.format(hub.repos[API].repo_id)
    hub.queue(f"/repos/{API}/issues/4", httpx.Response(301, headers={"location": renamed}))
    _ask_full(world)
    hub.requests.clear()
    _sync()
    # The listed issue is not asked; each other one is, in one query, then looked up once.
    assert hub.exist_batches() == [[1, 2, 3, 4]]
    assert sorted(hub.lookups()) == [f"/repos/{API}/issues/{n}" for n in (1, 2, 3, 4)]
    gone = {github.address(API, n): "lookup" for n in (1, 2, 3)}
    assert _removals(world) == gone
    assert {github.address(API, 4), github.address(API, 5)} <= set(world.docs)
    state = _repositories(world)[API]
    assert state["phase"] == "" and "swept_after" not in state
    # The next turn lists changes alone: nothing is swept or looked up.
    hub.requests.clear()
    _sync()
    assert hub.exist_batches() == [] and hub.lookups() == []


@pytest.mark.parametrize("status", [403, 500])
def test_a_listed_repository_github_refuses_keeps_its_issues_and_fails_the_turn(
    world: _World, hub: FakeGitHub, status: int
) -> None:
    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=10)
    _sync()
    hub.issues[API] = []
    _ask_full(world)
    hub.queue(f"/repos/{API}/issues", httpx.Response(status))
    result = _sync()
    assert github.address(API, 1) in world.docs and _removals(world) == {}
    assert hub.exist_batches() == [] and hub.lookups() == []
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"]) == ("no_access", f"http_{status}")
    detail = _detail(world)
    assert (detail["status"], detail["no_access"]) == ("failed", [API])
    assert result.failed == 1 and _repositories(world)[WEB]["status"] == "ok"


def test_a_repository_the_installation_no_longer_lists_is_retired_after_two_whole_lists(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=10)
    _sync()
    assert _repositories(world)[WEB]["in_installation"] == "1"
    address = github.address(WEB, 2)
    hub.repos[WEB].installed = False
    _sync()
    state = _repositories(world)[WEB]
    assert (state["status"], state["status_reason"]) == ("withdrawn_pending", "withdrawn")
    assert state["withdrawn_listings"] == 0 and _detail(world)["status"] == "ok"
    # A whole list that stops early counts nothing.
    _whole_list_due(world)
    hub.queue("/installation/repositories", httpx.Response(502))
    _sync()
    assert _repositories(world)[WEB]["withdrawn_listings"] == 0
    _whole_list_due(world)
    _sync()
    assert _repositories(world)[WEB]["withdrawn_listings"] == 1 and address in world.docs
    _whole_list_due(world)
    _sync()
    assert address not in world.docs and _removals(world) == {address: "scope_change"}
    assert _repositories(world)[WEB]["status"] == "withdrawn_pending"
    # Listed again: it is read, and every one of its issues is written again.
    hub.repos[WEB].installed = True
    _sync()
    state = _repositories(world)[WEB]
    assert (state["status"], state["withdrawn_listings"]) == ("ok", 0)
    assert address in world.docs


def test_a_public_repository_outside_the_installation_github_stops_answering_for_is_retired(
    world: _World, hub: FakeGitHub
) -> None:
    hub.repo("acme/open", installed=False)
    hub.issue("acme/open", 4, updated=10)
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API), _item("acme/open")])]
    _sync()
    address = github.address("acme/open", 4)
    assert address in world.docs
    del hub.repos["acme/open"]
    _sync()
    assert _repositories(world)["acme/open"]["status"] == "withdrawn_pending"
    # Between whole lists it is not asked again.
    hub.requests.clear()
    _sync()
    assert "/repos/acme/open" not in hub.paths()
    for count in (1, 2):
        _whole_list_due(world)
        _sync()
        assert _repositories(world)["acme/open"]["withdrawn_listings"] == count
    assert address not in world.docs and _removals(world) == {address: "scope_change"}


def test_a_rate_limit_pauses_the_source_retires_nothing_and_resumes_from_its_cursors(
    world: _World, hub: FakeGitHub, upstream_budgets: FakeBudgets
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=11)
    _sync()
    hub.issues[API] = [i for i in hub.issues[API] if i["number"] == 2]
    _ask_full(world)
    # The swept issue's own lookup meets the limit: GitHub asks for 30 s.
    hub.queue(f"/repos/{API}/issues/1", httpx.Response(429, headers={"retry-after": "30"}))
    _sync()
    detail = _detail(world)
    state = detail["github_repositories"][API]
    assert detail["status"] == "rate_limited" and detail["paused_until"]
    assert (state["status"], state["reset_at"]) == ("rate_limited", detail["paused_until"])
    assert (state["phase"], state["swept_after"]) == ("sweep", 0)
    assert github.address(API, 1) in world.docs and _removals(world) == {}
    stamp = state["stamp"]
    # Before the pause ends, a pass mints its token and asks GitHub nothing more.
    hub.requests.clear()
    _sync()
    assert hub.paths() == [f"/app/installations/{INSTALLATION}/access_tokens"]
    assert _detail(world)["status"] == "rate_limited" and _removals(world) == {}
    upstream_budgets.advance(60)
    hub.requests.clear()
    _sync()
    # From the stamp, then the sweep from its cursor; the issue's lookup retires it.
    assert _listings(hub, API) == [stamp] and hub.exist_batches() == [[1]]
    assert _removals(world) == {github.address(API, 1): "lookup"}
    assert _repositories(world)[API]["status"] == "ok"


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (httpx.Response(429, headers={"retry-after": "30"}), "rate_limited"),
        (httpx.Response(401, json={"message": "Bad credentials"}), "credential_invalid"),
    ],
)
def test_a_lookup_of_a_repository_outside_the_installation_that_ends_the_turn_names_no_access(
    world: _World, hub: FakeGitHub, answer: httpx.Response, status: str
) -> None:
    hub.repo("acme/open", installed=False)
    world.sources = [dataclasses.replace(world.sources[0], items=[_item("acme/open"), _item(API)])]
    hub.queue("/repos/acme/open", answer)
    _sync()
    detail = _detail(world)
    state = detail["github_repositories"]["acme/open"]
    assert detail["status"] == status and detail["no_access"] == []
    assert state.get("status") == ("rate_limited" if status == "rate_limited" else None)
    if status == "rate_limited":
        assert state["reset_at"] == detail["paused_until"]
    # Nothing was asked after it.
    assert hub.paths()[-1] == "/repos/acme/open"


def _swept_away(world: _World, hub: FakeGitHub, *kept: int) -> None:
    """Five issues of acme/api written, then all but `kept` gone upstream and a full sync
    asked for."""
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    for n in range(1, 6):
        hub.issue(API, n, updated=n)
    _sync()
    hub.issues[API] = [i for i in hub.issues[API] if i["number"] in kept]
    _ask_full(world)
    hub.requests.clear()


def test_a_sweep_batch_that_fails_retires_nothing_of_its_repository(
    world: _World, hub: FakeGitHub
) -> None:
    _swept_away(world, hub)
    error = {"errors": [{"type": "INTERNAL", "message": "Something went wrong"}]}
    hub.queue("/graphql", httpx.Response(200, json=error))
    _sync()
    assert len(world.docs) == 5 and hub.lookups() == [] and _removals(world) == {}
    state = _repositories(world)[API]
    assert (state["phase"], state["swept_after"], state["status"]) == ("sweep", 0, "ok")
    # The next turn sweeps again from its cursor.
    _sync()
    assert world.docs == {} and len(_removals(world)) == 5


def test_a_lookup_that_fails_retires_nothing(world: _World, hub: FakeGitHub) -> None:
    _swept_away(world, hub)
    for n in (1, 2):
        hub.queue(f"/repos/{API}/issues/{n}", httpx.Response(502))
    _sync()
    assert set(world.docs) == {github.address(API, 1), github.address(API, 2)}
    assert set(_removals(world)) == {github.address(API, n) for n in (3, 4, 5)}


def test_a_sweep_the_pass_bound_cuts_retires_nothing_and_keeps_its_cursor(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.clients import github_issues
    from server.code.app.index.pass_budget import PassBudget

    monkeypatch.setattr(github_issues, "EXIST_BATCH", 2)
    _swept_away(world, hub, 1, 2)
    # The time runs out once the sweep's first batch was asked.
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: len(hub.exist_batches()) >= 1)
    _sync()
    # The full listing named 1 and 2; 3 and 4 were found missing, and wait for a turn
    # that decides them.
    assert hub.exist_batches() == [[3, 4]] and hub.lookups() == []
    assert len(world.docs) == 5 and _removals(world) == {}
    state = _repositories(world)[API]
    assert (state["phase"], state["swept_after"]) == ("sweep", 0)
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: False)
    hub.requests.clear()
    _sync()
    assert hub.exist_batches() == [[1, 2], [3, 4], [5]]
    assert set(world.docs) == {github.address(API, 1), github.address(API, 2)}
    assert _repositories(world)[API]["phase"] == ""


def test_a_held_issue_its_lookup_answers_gone_is_deferred_with_the_lookup_s_mechanism(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import document_removals, legal_holds
    from server.knowledge.domain.legal_holds import HeldSet

    _swept_away(world, hub, 2, 3, 4, 5)
    address = github.address(API, 1)
    deferred: list[tuple[list[str], Any]] = []

    async def _held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({}, {address: (1,)})

    async def _defer(org: str, ns: str, docs: Any, **kw: Any) -> int:
        deferred.append((list(docs), kw["decided"]))
        return len(docs)

    monkeypatch.setattr(legal_holds, "held_set", _held_set)
    monkeypatch.setattr(document_removals, "defer_restorable", _defer)
    _sync()
    assert address in world.docs and _removals(world) == {}
    [(uris, decided)] = deferred
    assert uris == [address]
    assert (decided.mechanism, decided.listing_count, decided.listing_digest) == ("lookup", 0, "")


def _ruled_by_a_cut_turn(world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch) -> str:
    """acme/api's issue 1, labelled ignored on the page of a later change, is named by a
    turn the pass bound cuts before it retires anything: the stamp moves past the issue,
    and the repository's `ruled` keeps it with its copy's revision. Answers its address."""
    from server.code.app.index.pass_budget import PassBudget

    items = [_item(API, ignore_labels=["wontfix"]), _item(WEB)]
    world.sources = [dataclasses.replace(world.sources[0], items=items)]
    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=10)
    _sync()
    address = github.address(API, 1)
    hub.issue(API, 1, updated=20, labels=("wontfix",))
    hub.issue(API, 3, updated=30)
    # The time runs out once that page was handled: acme/web is not reached.
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: github.address(API, 3) in world.docs)
    _sync()
    assert address in world.docs and _removals(world) == {}
    revision = world.docs[address]["metadata"]["source_revision"]
    assert _repositories(world)[API]["ruled"] == {"1": revision}
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: False)
    hub.requests.clear()
    return address


def _set_repository_state(world: _World, key: str, **values: Any) -> None:
    """Set keys of a repository's sync state as another build's turn leaves them; None
    drops one."""
    detail = _detail(world)
    state = detail["github_repositories"][key]
    for name, value in values.items():
        if value is None:
            state.pop(name, None)
        else:
            state[name] = value
    world.states["decks"]["detail"] = source_sync.json.dumps(detail)


def test_an_ignored_issue_a_cut_turn_left_standing_is_retired_by_a_later_turn(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = _ruled_by_a_cut_turn(world, hub, monkeypatch)
    _sync()
    # The listing starts past the issue and reaches its end; the state still names it.
    assert _listings(hub, API) == ["2026-01-01T00:29:00.000Z"]
    assert address not in world.docs and _removals(world) == {address: "rule"}
    assert "ruled" not in _repositories(world)[API]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(429, headers={"retry-after": "30"}),
        httpx.Response(401, json={"message": "Bad credentials"}),
    ],
)
def test_an_ignored_issue_kept_from_a_cut_turn_waits_for_a_listing_that_reaches_its_end(
    world: _World,
    hub: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
    upstream_budgets: FakeBudgets,
    answer: httpx.Response,
) -> None:
    address = _ruled_by_a_cut_turn(world, hub, monkeypatch)
    # The label is removed upstream, and the repository's next listing stops on its first
    # page: it never named the issue again, so the entry is no evidence on this turn.
    hub.issue(API, 1, updated=40)
    hub.queue(f"/repos/{API}/issues", answer)
    _sync()
    assert address in world.docs and _removals(world) == {}
    assert list(_repositories(world)[API]["ruled"]) == ["1"]
    upstream_budgets.advance(60)
    _sync()
    # The listing names it outside the lists: written again, never retired.
    assert world.docs[address]["metadata"]["source_revision"].startswith(at(40))
    assert _removals(world) == {} and "ruled" not in _repositories(world)[API]


def test_an_ignored_issue_another_build_wrote_again_is_left_out_no_longer(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = _ruled_by_a_cut_turn(world, hub, monkeypatch)
    ruled = _repositories(world)[API]["ruled"]
    # The label is removed upstream, and a build that does not read `ruled` writes the
    # issue again and moves the stamp past it with a later change, keeping the key.
    hub.issue(API, 1, updated=40)
    hub.issue(API, 3, updated=50)
    _set_repository_state(world, API, ruled=None)
    _sync()
    assert world.docs[address]["metadata"]["source_revision"].startswith(at(40))
    _set_repository_state(world, API, ruled=ruled)
    hub.requests.clear()
    _sync()
    # The listing reaches its end without naming the issue, whose copy changed since the
    # entry was kept.
    assert _listings(hub, API) == ["2026-01-01T00:49:00.000Z"]
    assert address in world.docs and _removals(world) == {}
    assert "ruled" not in _repositories(world)[API]


def test_an_ignore_list_change_another_build_took_up_drops_the_issues_kept_before_it(
    world: _World, hub: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    address = _ruled_by_a_cut_turn(world, hub, monkeypatch)
    # The lists change to leave the issue in. A build that does not read `ruled` records
    # their digest and starts a full listing, keeping the key, and stops before it names the
    # issue again: its copy keeps the revision the entry holds.
    items = [_item(API, ignore_labels=["duplicate"]), _item(WEB)]
    world.sources = [dataclasses.replace(world.sources[0], items=items)]
    digest = github.ignore_digest(items[0])
    _set_repository_state(world, API, ignore_digest=digest, phase="list", full_since="")
    # This build's listing of changes reaches its end; its full listing is rate limited.
    served = hub.answer

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/repos/{API}/issues" and "since" not in request.url.params:
            hub.requests.append(request)
            return httpx.Response(429, headers={"retry-after": "30"})
        return served(request)

    monkeypatch.setattr(hub, "answer", answer)
    _sync()
    assert _listings(hub, API) == ["2026-01-01T00:29:00.000Z", ""]
    assert address in world.docs and _removals(world) == {}
    assert "ruled" not in _repositories(world)[API]


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        (httpx.Response(429, headers={"retry-after": "30"}), "rate_limited"),
        (httpx.Response(401, json={"message": "Bad credentials"}), "credential_invalid"),
    ],
)
def test_a_stop_a_lookup_meets_leaves_the_rule_s_retirement_made_and_the_sweep_where_it_was(
    world: _World, hub: FakeGitHub, answer: httpx.Response, status: str
) -> None:
    world.sources = [
        dataclasses.replace(world.sources[0], items=[_item(API, ignore_labels=["wontfix"])])
    ]
    for n in (1, 2, 3):
        hub.issue(API, n, updated=n)
    _sync()
    # 1 deleted upstream, 3 labelled: the swept candidate comes first in address order.
    hub.issues[API] = [i for i in hub.issues[API] if i["number"] != 1]
    hub.issue(API, 3, updated=20, labels=("wontfix",))
    hub.queue(f"/repos/{API}/issues/1", answer)
    _ask_full(world)
    _sync()
    detail = _detail(world)
    state = detail["github_repositories"][API]
    assert detail["status"] == status and hub.lookups() == [f"/repos/{API}/issues/1"]
    # The rule needs no answer of GitHub: it was decided before the lookup that stopped.
    assert _removals(world) == {github.address(API, 3): "rule"} and "ruled" not in state
    assert github.address(API, 1) in world.docs
    assert (state["phase"], state["swept_after"]) == ("sweep", 0)


def test_a_deferred_issue_listed_again_has_its_deferral_cancelled(
    world: _World, hub: FakeGitHub, records: Records
) -> None:
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(API)])]
    hub.issue(API, 1, updated=10)
    _sync()
    address = github.address(API, 1)
    # A hold kept it when its repository left the items; the repository is back.
    records.add(address, "store_retired", source_name="decks", mechanism="scope_change")
    _ask_full(world)
    hub.requests.clear()
    _sync()
    # The full listing named it at its own address: no candidate, and nothing to run on
    # the hold's release.
    assert _listings(hub, API)[-1] == "" and hub.exist_batches() == []
    assert records.state(address) == "cancelled" and address in world.docs


def test_a_deferred_ignored_issue_of_a_repository_that_fails_keeps_its_deferral(
    world: _World, hub: FakeGitHub, records: Records
) -> None:
    world.sources = [
        dataclasses.replace(world.sources[0], items=[_item(API, ignore_labels=["wontfix"])])
    ]
    hub.issue(API, 1, updated=10)
    hub.issue(API, 2, updated=10)
    _sync()
    address = github.address(API, 1)
    # A hold kept it when the rule retired it; it is labelled still, and changed again.
    records.add(address, "store_retired", source_name="decks", mechanism="rule")
    hub.issue(API, 1, updated=20, labels=("wontfix",))
    hub.issue(API, 2, updated=30)
    # Its page is handled, the next one fails: the repository is `no_access`.
    hub.page_size = 1
    hub.queue(f"/repositories/{hub.repos[API].repo_id}/issues", httpx.Response(500))
    _sync()
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"]) == ("no_access", "http_500")
    # Named only as the ignore list leaves it out: no listing outside the lists.
    assert records.state(address) == "deferred" and address in world.docs
    assert list(state["ruled"]) == ["1"] and _removals(world) == {}


def test_a_repository_the_installation_lists_by_its_id_under_another_name_keeps_its_issues(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(API, 1, updated=10)
    hub.issue(WEB, 2, updated=10)
    _sync()
    # Renamed upstream: the installation names its id as acme/new, the item acme/api.
    hub.repos["acme/new"] = hub.repos.pop(API)
    hub.issues["acme/new"] = hub.issues.pop(API)
    hub.requests.clear()
    result = _sync()
    state = _repositories(world)[API]
    assert (state["status"], state["status_reason"]) == ("no_access", "renamed: acme/new")
    detail = _detail(world)
    assert (detail["status"], detail["no_access"]) == ("failed", [API]) and result.failed == 1
    assert github.address(API, 1) in world.docs and _removals(world) == {}
    assert not [p for p in hub.paths() if p.startswith(("/repos/acme/api", "/repos/acme/new"))]


def test_a_turn_that_ends_before_its_repositories_names_those_its_items_recorded_unreadable(
    world: _World, hub: FakeGitHub
) -> None:
    hub.issue(WEB, 2, updated=10)
    hub.queue(f"/repos/{API}/issues", httpx.Response(403))
    _sync()
    assert _detail(world)["no_access"] == [API]
    # acme/api leaves the items, then the credential is refused before any repository is
    # read: the states stand, named as far as the items still hold them.
    world.sources = [dataclasses.replace(world.sources[0], items=[_item(WEB)])]
    mint = f"/app/installations/{INSTALLATION}/access_tokens"
    hub.queue(mint, httpx.Response(401, json={"message": "Bad credentials"}))
    _sync()
    detail = _detail(world)
    assert detail["status"] == "credential_invalid" and detail["no_access"] == []
    assert detail["github_repositories"][API]["status"] == "no_access"
