"""`server.clients.github_issues` for pull requests: an issue page holds the ones GitHub
lists among its issues apart, and a pull request's detail query answers its facts, labels,
reviews and comments, its older comments read a page at a time as an issue's are, until
the bodies read, its reviews' included, reach the byte bound; a repository GitHub answers
null for is no missing pull request, and a query that fails with a server error is asked
again smaller as the policy allows, the reviews a smaller answer left out asked again by
themselves at the size asked, and smaller only while that reads more of them. Every
request goes through `tests.unit.github_issues_fake.FakeGitHub`, inside the unit suite's
draw scope. Every pull request is made up here."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from server.clients import github_issues, page_step
from tests.unit.clock_fake import ManualClock
from tests.unit.github_issues_fake import APP_ID, INSTALLATION, TOKEN, FakeGitHub, at, pem

REPO = "acme/api"

pytestmark = pytest.mark.usefixtures("draw_scope")


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def fake(key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    found = FakeGitHub(key[1]).install(monkeypatch)
    found.repo(REPO)
    return found


def _inst() -> github_issues.Installation:
    reads = {"issues": "read", "metadata": "read", "pull_requests": "read"}
    return github_issues.Installation(TOKEN, INSTALLATION, APP_ID, reads)


async def test_a_page_holds_its_pull_requests_apart_from_its_issues(fake: FakeGitHub) -> None:
    fake.issue(REPO, 1, updated=1)
    fake.issue(REPO, 2, updated=2, pull_request=True)
    fake.issue(REPO, 3, updated=3)
    page = await github_issues.issue_page(_inst(), REPO, since="")
    assert [i["number"] for i in page.issues] == [1, 3]
    assert [p["number"] for p in page.pulls] == [2]
    assert page.newest == at(3)


async def test_a_detail_query_answers_the_facts_reviews_and_every_comment_oldest_first(
    fake: FakeGitHub,
) -> None:
    fake.issue(REPO, 12, updated=40, pull_request=True, labels=("export",), merged=50)
    for n in range(150):
        fake.comment(REPO, 12, body=f"{n:03d}", minute=n)
    fake.review(REPO, 12, state="APPROVED", body="Ship it.", minute=45)
    node = await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=1_000_000)
    assert (node["number"], node["state"], node["mergedAt"]) == (12, "MERGED", at(50))
    assert node["labels"]["nodes"] == [{"name": "export"}]
    assert [r["state"] for r in node["reviews"]["nodes"]] == ["APPROVED"]
    bodies = [c["body"] for c in node["comments"]["nodes"]]
    assert bodies == [f"{n:03d}" for n in range(150)]
    assert node["comments"]["totalCount"] == 150
    # The detail query, then one page of the older comments by the pull request's field.
    queries = [json.loads(r.content) for r in fake.requests]
    assert fake.pull_numbers() == [12]
    assert "pullRequest(number" in queries[1]["query"] and queries[1]["variables"]["before"]


async def test_the_reviews_bodies_count_towards_the_byte_bound(fake: FakeGitHub) -> None:
    fake.issue(REPO, 12, updated=40, pull_request=True)
    for n in range(150):
        fake.comment(REPO, 12, body="x" * 10, minute=n)
    fake.review(REPO, 12, state="COMMENTED", body="y" * 5_000)
    node = await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=5_000)
    # The first page's comments and the review passed the bound: no older page is read.
    assert len(node["comments"]["nodes"]) == 100 and len(fake.requests) == 1


async def test_a_number_that_is_no_pull_request_is_not_found(fake: FakeGitHub) -> None:
    fake.issue(REPO, 1, updated=1)
    with pytest.raises(github_issues.NotFound):
        await github_issues.pull_detail(_inst(), REPO, 1, max_bytes=100)
    fake.queue("/graphql", httpx.Response(200, json={"errors": [{"type": "INTERNAL"}]}))
    with pytest.raises(github_issues.VendorError, match="graphql_error"):
        await github_issues.pull_detail(_inst(), REPO, 1, max_bytes=100)
    fake.queue("/graphql", httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]}))
    with pytest.raises(github_issues.RateLimited):
        await github_issues.pull_detail(_inst(), REPO, 1, max_bytes=100)
    answer = {"data": {"repository": {"pullRequest": {"title": "no number"}}}}
    fake.queue("/graphql", httpx.Response(200, json=answer))
    with pytest.raises(github_issues.VendorError, match="unexpected answer"):
        await github_issues.pull_detail(_inst(), REPO, 1, max_bytes=100)


async def test_a_detail_past_the_byte_bound_is_asked_again_for_fewer_comments(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.issue(REPO, 12, updated=40, pull_request=True)
    for n in range(30):
        fake.comment(REPO, 12, body=f"{n:03d}" + "x" * 997, minute=n)
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 20_000)
    node = await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=1_000_000)
    assert [c["body"][:3] for c in node["comments"]["nodes"]] == [f"{n:03d}" for n in range(30)]
    sizes = [json.loads(r.content)["variables"]["last"] for r in fake.requests]
    # The older comments are asked at the size the detail answered at, never larger.
    assert sizes == [100, 25, 5, 5, 5, 5, 5, 5]


async def test_a_repository_github_answers_null_for_is_no_missing_pull_request(
    fake: FakeGitHub,
) -> None:
    fake.issue(REPO, 12, updated=40, pull_request=True)
    error = {"type": "NOT_FOUND", "path": ["repository"]}
    answer = {"data": {"repository": None}, "errors": [error]}
    fake.queue("/graphql", httpx.Response(200, json=answer))
    with pytest.raises(github_issues.VendorError, match="repository_unreadable") as raised:
        await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=100)
    assert not isinstance(raised.value, github_issues.NotFound)


async def test_a_failing_detail_is_asked_again_smaller_as_the_policy_allows(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    monkeypatch.setattr(page_step, "_sleep", clock.async_sleep)
    fake.issue(REPO, 12, updated=40, pull_request=True)
    for n in range(120):
        fake.comment(REPO, 12, body=f"{n:03d}", minute=n)
    fake.queue("/graphql", httpx.Response(502))
    policy = page_step.StepPolicy(floor=1, retries=6)
    node = await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=10**6, policy=policy)
    assert [c["body"] for c in node["comments"]["nodes"]] == [f"{n:03d}" for n in range(120)]
    sizes = [json.loads(r.content)["variables"]["last"] for r in fake.requests]
    # The detail answered at 50; its older comment page is asked at the full size again.
    assert sizes == [100, 50, 100] and clock.sleeps == [1]
    # By default a failing page is stuck at once.
    fake.queue("/graphql", httpx.Response(502))
    with pytest.raises(page_step.PageStuck):
        await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=100)


async def test_reviews_a_smaller_answer_left_out_are_asked_again_at_the_size_asked(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a detail query that answered only at 50 leaves the pull request with
    its latest 50 reviews of 70, which would replace a copy that held them all."""
    clock = ManualClock()
    monkeypatch.setattr(page_step, "_sleep", clock.async_sleep)
    fake.issue(REPO, 12, updated=40, pull_request=True)
    for n in range(70):
        fake.review(REPO, 12, state="COMMENTED", body=f"{n:03d}", minute=n)
    fake.queue("/graphql", httpx.Response(502))
    policy = page_step.StepPolicy(floor=1, retries=6)
    node = await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=10**6, policy=policy)
    assert [r["body"] for r in node["reviews"]["nodes"]] == [f"{n:03d}" for n in range(70)]
    queries = [json.loads(r.content) for r in fake.requests]
    assert [q["variables"]["last"] for q in queries] == [100, 50, 100]
    assert "comments(" not in queries[2]["query"]
    # The reviews' own query still failing at that size leaves the pull request unread.
    stuck = page_step.StepPolicy(floor=1, retries=1)
    smaller = fake._pull({"owner": "acme", "name": "api", "number": 12, "last": 50})
    for answer in (httpx.Response(502), smaller, httpx.Response(502), httpx.Response(502)):
        fake.queue("/graphql", answer)
    with pytest.raises(page_step.PageStuck, match="pull request reviews at size 100"):
        await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=10**6, policy=stuck)


async def test_reviews_past_the_byte_bound_by_themselves_keep_the_detail_s_own(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the reviews' own query passing PAGE_MAX_BYTES gives the pull request up
    as too large, although its detail query answered smaller with its latest reviews."""
    clock = ManualClock()
    monkeypatch.setattr(page_step, "_sleep", clock.async_sleep)
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 75_000)
    fake.issue(REPO, 12, updated=40, pull_request=True)
    for n in range(70):
        fake.review(REPO, 12, state="COMMENTED", body=f"{n:03d}" + "x" * 997, minute=n)
    fake.queue("/graphql", httpx.Response(502))
    policy = page_step.StepPolicy(floor=1, retries=6)
    node = await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=10**6, policy=policy)
    bodies = [r["body"][:3] for r in node["reviews"]["nodes"]]
    assert bodies == [f"{n:03d}" for n in range(20, 70)]
    sizes = [json.loads(r.content)["variables"]["last"] for r in fake.requests]
    # 25, the next size down, would read fewer than the detail did: it is not asked.
    assert sizes == [100, 50, 100]


async def test_reviews_past_the_byte_bound_step_down_while_that_reads_more_than_the_detail(
    fake: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the reviews' own query passing PAGE_MAX_BYTES keeps the detail's
    reviews although a smaller size still reads more: the detail answered only at 12, so
    the reviews asked at 100 by themselves step down to 25 and store those."""
    clock = ManualClock()
    monkeypatch.setattr(page_step, "_sleep", clock.async_sleep)
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 40_000)
    fake.issue(REPO, 12, updated=40, pull_request=True)
    for n in range(70):
        fake.review(REPO, 12, state="COMMENTED", body=f"{n:03d}" + "x" * 997, minute=n)
    for _ in range(3):
        fake.queue("/graphql", httpx.Response(502))
    policy = page_step.StepPolicy(floor=1, retries=6)
    node = await github_issues.pull_detail(_inst(), REPO, 12, max_bytes=10**6, policy=policy)
    bodies = [r["body"][:3] for r in node["reviews"]["nodes"]]
    assert bodies == [f"{n:03d}" for n in range(45, 70)]
    sizes = [json.loads(r.content)["variables"]["last"] for r in fake.requests]
    assert sizes == [100, 50, 25, 12, 100, 25]
