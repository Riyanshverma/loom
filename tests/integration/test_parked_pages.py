"""A relevance search cut by its reply budget continues from a parked list of the hits it
left out, against a running server: following `cut.next` until it is absent serves every
hit of the uncut answer once, in its order, by relevance and by date, and a page runs no
search. A hit that changed, was excluded or deleted between the call and the page, held
the words of a person erased in between, or took a label removal that lapsed for the
caller, is counted `changed_since_page`; a page past its lifetime is answered
`page_expired`, over HTTP and over MCP, and no source's access bound changes that
lifetime. A page presented by another caller or in another namespace, and one whose caller
lost a grant, are the tenant-isolation cases of `test_cross_principal_leakage.py`, which
reuses the helpers here.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import auth_on, minted_identity, past_rate_limit, unique_org

pytestmark = [pytest.mark.asyncio]

QUERY = "harbor ledger"
_FILLER = "lantern quartz meadow copper violet summit ember canyon willow "


def _compact(body: Any) -> int:
    return len(json.dumps(body, separators=(",", ":"), ensure_ascii=False))


def _client(base: str, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


async def _post(
    http: httpx.AsyncClient, op: str, body: dict[str, Any], request_id: str = ""
) -> dict[str, Any]:
    headers = {"X-Request-Id": request_id} if request_id else None
    response = await past_rate_limit(lambda: http.post(f"/v1/{op}", json=body, headers=headers))
    assert response.status_code == 200, response.text[:500]
    return dict(response.json())


# A budget that holds the rest of a parked list in one page.
_WHOLE_PAGE = 200_000
# The tables a document search ranks by, which a page never reads.
_RANKED_TABLES = frozenset({"loom.chunk_vectors", "loom.chunk_terms"})


async def _page(http: httpx.AsyncClient, op: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The page `arguments` names, once it is readable: a cut parks its list by an unwaited
    insert, and a read ahead of its flush finds none."""

    async def served() -> dict[str, Any] | None:
        out = await _post(http, op, arguments)
        return None if out.get("abstain_code") == "page_expired" else out

    return await eventually(served, max_wait=30, description=f"page {arguments['page']}")


async def _documents(http: httpx.AsyncClient, org: str, ns: str, n: int) -> list[str]:
    """`n` documents that a lexical search for QUERY ranks in the order written: each holds
    the query's words fewer times than the one before. `labels: []`: the content is from
    outside Loom, which a bot's token has to declare."""
    uris = []
    for i in range(n):
        uri = f"doc://ledgers/{i:02d}"
        content = f"Harbor ledger {i:02d}. " + "harbor ledger " * (n - i) + _FILLER * 6
        await _post(
            http,
            "knowledge.upsert",
            {
                "org": org,
                "namespace": ns,
                "source_uri": uri,
                "title": f"Ledger {i}",
                "content": content,
                "labels": [],
            },
        )
        uris.append(uri)
    return uris


def _search(org: str, ns: str, **extra: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "query": QUERY,
        "search_mode": "lexical",
        "namespace_scope": "this",
        "top_k": 30,
        **extra,
    }


async def _found(http: httpx.AsyncClient, body: dict[str, Any], n: int) -> dict[str, Any]:
    """The uncut answer once it holds `n` hits: a write is searchable once its insert
    lands."""

    async def answer() -> dict[str, Any] | None:
        out = await _post(http, "knowledge.search", body)
        return out if len(out["results"]) >= n else None

    return await eventually(answer, max_wait=30, description=f"{n} hits are searchable")


def _budget(full: dict[str, Any], kept: int) -> int:
    """A budget that holds about the first `kept` hits of `full` with a cut's fields."""
    head = {**full, "results": full["results"][:kept]}
    return _compact(head) + 600


async def _pages(
    http: httpx.AsyncClient, op: str, first: dict[str, Any], hits: Callable[[Any], list[Any]]
) -> tuple[list[Any], list[dict[str, Any]]]:
    """The hits of `first` and of every page its continuations name, followed until a
    page names none, and each page's answer."""
    served, answers, body = list(hits(first)), [], first
    while (body.get("cut") or {}).get("next"):
        call = body["cut"]["next"]
        assert call["op"] == op and call["arguments"]["page"].startswith("page/")
        assert "cursor" not in call["arguments"]
        body = await _page(http, op, call["arguments"])
        answers.append(body)
        served += hits(body)
        assert len(answers) < 30, "the pages never end"
    return served, answers


def _uris(hits: list[dict[str, Any]]) -> list[str]:
    return [h["source_uri"] for h in hits]


async def _rest(http: httpx.AsyncClient, op: str, cut: dict[str, Any]) -> dict[str, Any]:
    """The rest of the list `cut` parked, read as one page: its budget (`_WHOLE_PAGE`)
    makes the page's first window hold every ref left, and the page counts the refs it
    withholds among them."""
    arguments = {**cut["cut"]["next"]["arguments"], "reply_chars": _WHOLE_PAGE}
    page = await _page(http, op, arguments)
    assert "cut" not in page, page["cut"]
    return page


def _withheld(page: dict[str, Any]) -> int:
    return int((page["coverage"].get("withheld") or {}).get("changed_since_page", 0))


async def test_a_cut_knowledge_search_continues_until_every_hit_is_served(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Every hit of the uncut answer is served once, in its order, across the cut answer
    and its pages; a page reads the chunks by key under its own tag, ranks nothing, and
    leaves one receipt per hit it serves."""
    me = minted_identity(mint_test_token, "parked-knowledge")
    async with _client(control_plane_url, me["token"]) as http:
        uris = await _documents(http, me["org"], me["namespace"], 20)
        full = await _found(http, _search(me["org"], me["namespace"]), 20)
        assert _uris(full["results"]) == uris and "cut" not in full
        budget = _budget(full, 12)
        cut = await _post(
            http, "knowledge.search", _search(me["org"], me["namespace"], reply_chars=budget)
        )
        assert cut["truncated"] is True and cut["cut"]["reason"] == "reply_budget"
        kept = len(cut["results"])
        assert 0 < kept < 20 and cut["cut"]["dropped"] == 20 - kept
        assert set(cut["cut"]["next"]["arguments"]) == {
            "page",
            "org",
            "namespace",
            "query",
            "reply_chars",
        }
        served, pages = await _pages(http, "knowledge.search", cut, lambda b: b["results"])
        assert _uris(served) == uris
        for page in pages:
            assert _compact(page) <= budget
            assert "abstain_code" not in page and page["coverage"]["complete"] is True

        # One page again, under a request id of its own: what it ran and what it receipted.
        request_id = f"parked-{uuid.uuid4().hex[:12]}"
        page = await _post(
            http, "knowledge.search", cut["cut"]["next"]["arguments"], request_id=request_id
        )
        assert _uris(page["results"]) == uris[kept : kept + len(page["results"])]
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    statements = ch_client.query(
        "SELECT log_comment, tables FROM system.query_log WHERE type = 'QueryFinish'"
        " AND startsWith(log_comment, {tag:String})",
        parameters={"tag": f"knowledge.search {request_id}"},
    ).result_rows
    chunk_reads = [comment for comment, tables in statements if "loom.chunks" in tables]
    assert chunk_reads and all("search.page" in comment for comment in chunk_reads), statements
    # No ranking: neither the vectors nor the postings of the chunks are read.
    ranked = [tables for _, tables in statements if _RANKED_TABLES & set(tables)]
    assert not ranked, statements

    async def receipts() -> list[str]:
        rows = ch_client.query(
            "SELECT item_key FROM loom.read_receipts WHERE org = {org:String}"
            " AND request_id = {rid:String} ORDER BY item_key",
            parameters={"org": me["org"], "rid": request_id},
        ).result_rows
        return [str(r[0]) for r in rows] if len(rows) >= len(page["results"]) else []

    assert await eventually(receipts, description="the page's receipts land") == sorted(
        _uris(page["results"])
    )


def _hits(answer: dict[str, Any]) -> list[tuple[str, str]]:
    """The hits of a `search.query` answer by section, in the order it serves them."""
    memory = [("memory", h["memory_key"]) for h in answer["memory"].get("results") or []]
    docs = (answer.get("knowledge") or {}).get("results") or []
    return memory + [("knowledge", h["source_uri"]) for h in docs]


async def test_a_cut_unified_search_continues_in_each_section(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """`search.query`: the memory and document hits a cut left out are served by its
    pages in their sections, each once and in order, and no page runs a section."""
    me = minted_identity(mint_test_token, "parked-unified")
    org, ns = me["org"], me["namespace"]
    async with _client(control_plane_url, me["token"]) as http:
        for i in range(10):
            await _post(
                http,
                "memory.set",
                {
                    "org": org,
                    "namespace": ns,
                    "agent": "a",
                    "memory_key": f"note-{i:02d}",
                    "memory_type": "preference",
                    "value": f"harbor ledger note {i}: " + "harbor ledger " * (10 - i) + _FILLER,
                },
            )
        uris = await _documents(http, org, ns, 10)
        await _found(http, _search(org, ns), 10)
        body = {"org": org, "namespace": ns, "query": QUERY, "top_k": 20, "namespace_scope": "this"}

        answers: list[dict[str, Any]] = []

        async def whole() -> dict[str, Any] | None:
            # The answer once two in a row agree and both sections hold hits.
            out = await _post(http, "search.query", body)
            answers.append(out)
            settled = len(answers) > 1 and _hits(answers[-2]) == _hits(out)
            ready = out["memory"].get("results") and out["knowledge"].get("results")
            return out if settled and ready else None

        full = await eventually(whole, max_wait=30, description="both sections are searchable")
        assert "memory" not in (full.get("cut") or {}) and "cut" not in full["memory"]
        budget = _compact({**full, "knowledge": {"results": []}}) // 2 + 1500
        cut = await _post(http, "search.query", {**body, "reply_chars": budget})
        assert cut["truncated"] is True

        served, pages = await _pages(http, "search.query", cut, _hits)
        assert served == _hits(full) and len(set(served)) == len(served)
        docs = [k for s, k in served if s == "knowledge"]
        assert docs and docs == uris[: len(docs)]
        for page in pages:
            legs = {leg["leg"] for leg in page["coverage"]["legs"]}
            assert legs <= {"memory", "knowledge"}, page["coverage"]
            assert "abstain_code" not in page


async def test_a_hit_changed_or_no_longer_readable_is_counted_and_the_rest_served(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Between the call and its pages one dropped document is written again, one is
    deleted and a mirrored copy's access list stops admitting the caller: none of the three
    is served, `changed_since_page` counts them, and the others are served in order."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that checks bearers: an access list admits a person")
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy
    from tests.integration._consolidation import process_stores

    org, ns = unique_org("parked-changed"), "ledgers"
    person = f"reader-{uuid.uuid4().hex[:6]}@example.com"
    token = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["writer"],
        subject=person,
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    async with _client(control_plane_url, token) as http:
        uris = await _documents(http, org, ns, 14)
        async with process_stores(control_plane_url):
            copy = await _mirrored_copy.install(
                # Mostly other words: it ranks after every document.
                org,
                ns,
                "harbor ledger copy " + _FILLER * 12,
                AccessList(owner=person),
            )
        # Ranked by meaning: each store scores its own words, so a word match in the mirror
        # does not compare with one in the namespace.
        body = _search(org, ns, search_mode="semantic")
        full = await _found(http, body, 15)
        order = _uris(full["results"])
        assert order == [*uris, copy.public_uri]
        cut = await _post(http, "knowledge.search", {**body, "reply_chars": _budget(full, 6)})
        kept = len(cut["results"])
        assert 0 < kept < 10
        rewritten, deleted = uris[-3], uris[-1]
        await _post(
            http,
            "knowledge.upsert",
            {
                "org": org,
                "namespace": ns,
                "source_uri": rewritten,
                "content": "harbor ledger, rewritten",
            },
        )
        await _post(http, "knowledge.delete", {"org": org, "namespace": ns, "source_uri": deleted})
        async with process_stores(control_plane_url):
            await _mirrored_copy.set_access(copy, AccessList())
        page = await _rest(http, "knowledge.search", cut)
    gone = {rewritten, deleted, copy.public_uri}
    assert _uris(cut["results"]) + _uris(page["results"]) == [u for u in order if u not in gone]
    assert _withheld(page) == 3
    assert "harbor ledger copy" not in json.dumps(page)
    assert "abstain_code" not in page


async def test_a_page_past_its_lifetime_answers_page_expired(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Once a page's row expires its caller gets the answer an unknown handle gets: no
    hits, `page_expired`, an incomplete coverage, on either op."""
    me = minted_identity(mint_test_token, "parked-expired")
    org, ns = me["org"], me["namespace"]
    async with _client(control_plane_url, me["token"]) as http:
        await _documents(http, org, ns, 12)
        full = await _found(http, _search(org, ns), 12)
        cut = await _post(http, "knowledge.search", _search(org, ns, reply_chars=_budget(full, 4)))
        arguments = cut["cut"]["next"]["arguments"]
        assert (await _page(http, "knowledge.search", arguments))["results"]
        unknown = await _post(
            http, "knowledge.search", {**arguments, "page": "page/0123456789abcdef0123@1"}
        )
        row = _parked_row(ch_client, org, ns, arguments["page"])
        # The list holds the hits' addresses and the call's arguments, none of their text.
        assert "lantern" not in row["content"] and "Ledger " not in row["content"]
        _expired(ch_client, row)
        expired = await _post(http, "knowledge.search", arguments)
        assert expired == unknown
        assert expired["results"] == [] and expired["abstain_code"] == "page_expired"
        assert expired["coverage"]["complete"] is False
        loom = await _post(
            http,
            "search.query",
            {"org": org, "namespace": ns, "query": QUERY, "page": arguments["page"]},
        )
        assert loom["abstain_code"] == "page_expired" and loom["knowledge"] == {}
        assert loom["coverage"]["complete"] is False


def _parked_row(ch_client: Any, org: str, ns: str, handle: str) -> dict[str, Any]:
    """The row of the list a page handle names, as stored."""
    [row] = ch_client.query(
        "SELECT * FROM loom.context_blobs FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND blob_key = {key:String}",
        parameters={"org": org, "ns": ns, "key": handle.rpartition("@")[0]},
    ).named_results()
    return dict(row)


def _expired(ch_client: Any, row: dict[str, Any]) -> None:
    """Expire the page `row` holds: a row of the same key at a later version and a past
    expiry."""
    ch_client.insert(
        "loom.context_blobs",
        [[*{**row, "version": row["version"] + 1, "expires_at": row["created_at"]}.values()]],
        column_names=list(row),
    )


async def test_a_sources_access_bound_leaves_a_page_its_own_lifetime(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    worker_source_org: Any,
) -> None:
    """A namespace holding a mirrored source whose access lists are trusted for a bound of
    their own keeps a parked list for `search_page_ttl_s` all the same: a page checks
    access when it is read, so no source's bound sets how long the list lives."""
    from tests.integration.test_source_worker_turn_ch import HOME, HOST, _assigned

    operator = mint_test_token(org="*", roles=["platform_admin"], subject="parked-operator")
    async with _client(control_plane_url, operator) as admin:
        listed = await _post(admin, "admin/settings.list", {})
    value = {row["name"]: row["value"] for row in listed["settings"]}
    ttl = int(value["search_page_ttl_s"])
    bound = max(ttl + 600, 2 * int(value["knowledge_source_sync_interval_seconds"]))
    org, _ = _assigned(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        "parked-bound",
        access="mirrored",
        permission_lag_bound_s=bound,
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin", "writer"], subject=HOST)
    async with _client(control_plane_url, host) as http:
        await _documents(http, org, HOME, 8)
        full = await _found(http, _search(org, HOME), 8)
        cut = await _post(
            http, "knowledge.search", _search(org, HOME, reply_chars=_budget(full, 3))
        )
        arguments = cut["cut"]["next"]["arguments"]
        assert (await _page(http, "knowledge.search", arguments))["results"]
    row = _parked_row(ch_client, org, HOME, arguments["page"])
    assert (row["expires_at"] - row["created_at"]).total_seconds() == ttl


def _session(ref: str) -> str:
    """The session a conversation hit's `session:<id>#<n>` ref names."""
    return ref.removeprefix("session:").rpartition("#")[0]


async def test_a_cut_unified_search_serves_parked_turns_and_withholds_a_deleted_session(
    agent: Any, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """`search.query`: the conversation turns a cut left out are read again by their refs
    on its page. A session deleted between the call and the page is withheld turn by turn
    as `changed_since_page`, with none of its text, and the other turns are served in
    order."""
    org, ns = agent.org, agent.namespace
    token = mint_test_token(org=org, roles=["admin"], subject="parked-turns-admin")
    async with _client(control_plane_url, token) as http:
        await _post(
            http, "conversation.set_logging", {"org": org, "namespace": ns, "enabled": True}
        )
        # Two turns a session: a search serves at most two of one session.
        for s in range(5):
            for i in range(2):
                said = f"harbor ledger {s}-{i}: " + "harbor ledger " * (2 - i) + _FILLER
                await agent.conversations.append(f"thr-{s}", uuid.uuid4().hex, "user", said)
        body = {
            "org": org,
            "namespace": ns,
            "query": QUERY,
            "top_k": 20,
            "namespace_scope": "this",
            "sections": ["conversations"],
        }
        answers: list[list[str]] = []

        async def whole() -> dict[str, Any] | None:
            # The answer once it holds every turn and two in a row agree.
            out = await _post(http, "search.query", body)
            answers.append([h["ref"] for h in out["conversations"]["results"]])
            settled = len(answers) > 1 and answers[-2] == answers[-1]
            return out if settled and len(answers[-1]) == 10 else None

        full = await eventually(whole, max_wait=30, description="every turn is searchable")
        order = [h["ref"] for h in full["conversations"]["results"]]
        head = {**full, "conversations": {"results": full["conversations"]["results"][:3]}}
        cut = await _post(http, "search.query", {**body, "reply_chars": _compact(head) + 600})
        kept = [h["ref"] for h in cut["conversations"]["results"]]
        assert kept == order[: len(kept)] and 0 < len(kept) < 7
        gone = _session(order[-1])
        deleted = await _post(
            http,
            "conversation.delete",
            {
                "org": org,
                "namespace": ns,
                "agent": agent.agent,
                "thread_id": gone,
                "confirm_thread_id": gone,
            },
        )
        assert deleted["status"] == "completed", deleted
        page = await _rest(http, "search.query", cut)
    dropped = order[len(kept) :]
    served = [h["ref"] for h in page["conversations"]["results"]]
    assert served == [ref for ref in dropped if _session(ref) != gone]
    assert served and _withheld(page) == len(dropped) - len(served)
    assert f"harbor ledger {gone.removeprefix('thr-')}-" not in json.dumps(page)


async def test_an_excluded_document_is_withheld_and_the_rest_served(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    worker_source_org: Any,
) -> None:
    """A source's document excluded from it (`knowledge.source.exclude`) between the call
    and its page is retired: the page counts it `changed_since_page`, with none of its
    text, and serves the others in order."""
    from tests.integration.test_source_worker_turn_ch import (
        HOME,
        HOST,
        _assigned,
        _claimed,
        _upload,
    )
    from tests.integration.test_source_worker_turn_ch import _post as post_sync

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "parked-exclude"
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    turn = _claimed(control_plane_url, worker, org)
    at = {"org": org, "namespace": HOME, "name": "notes"}
    uris = []
    for i in range(8):
        text = f"# Ledger {i}\n\nHarbor ledger {i}. " + "harbor ledger " * (8 - i) + _FILLER * 6
        put = post_sync(
            control_plane_url,
            worker,
            "knowledge.source.worker.put",
            {**at, "claim": turn["claim"], **_upload(f"page-{i}", text)},
        )
        assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
        uris.append(put.json()["source_uri"])
    done = post_sync(
        control_plane_url,
        worker,
        "knowledge.source.worker.commit",
        {**at, "claim": turn["claim"], "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200, done.text[:300]
    async with _client(control_plane_url, host) as http:
        full = await _found(http, _search(org, HOME), 8)
        assert _uris(full["results"]) == uris
        cut = await _post(
            http, "knowledge.search", _search(org, HOME, reply_chars=_budget(full, 3))
        )
        kept = len(cut["results"])
        assert 0 < kept < 6
        excluded = uris[-2]
        answer = await _post(http, "knowledge.source.exclude", {**at, "add": [excluded]})
        assert answer["retired"] == [excluded]
        page = await _rest(http, "knowledge.search", cut)
    assert _uris(page["results"]) == [u for u in uris[kept:] if u != excluded]
    assert _withheld(page) == 1
    assert "Ledger 6" not in json.dumps(page)


# The person a speaker erasure removes from the transcript the last case writes.
_ANA_EMAIL = "ana.ruiz@acme.test"


def _documents_of(answer: dict[str, Any]) -> list[str]:
    """The document hits of a `search.query` answer, in the order it serves them."""
    return _uris((answer.get("knowledge") or {}).get("results") or [])


async def _finished_erasure(http: httpx.AsyncClient, org: str, erasure_id: str) -> dict[str, Any]:
    """The speaker erasure's status once it ended."""

    async def ended() -> dict[str, Any] | None:
        status = await _post(http, "erasure.status", {"org": org, "erasure_id": erasure_id})
        return status if status.get("status") in ("completed", "failed", "abandoned") else None

    return await eventually(ended, max_wait=420, interval=2, description="the erasure's end")


async def test_a_person_erased_between_the_call_and_its_page_is_withheld_and_the_rest_served(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A transcript in which one person speaks ranks among the hits a cut `search.query`
    left out. A speaker erasure of that person, requested from its preview and finished
    between the call and its page, rewrites the transcript: the page serves none of it,
    counts it `changed_since_page`, serves the others in order and leaves one receipt per
    hit it serves."""
    from loom.erasure import speaker_request_from_preview

    from server.knowledge.domain.discussion import Participant
    from server.knowledge.store import sources as sources_store
    from tests.integration import _speakers
    from tests.integration._consolidation import process_stores

    me = minted_identity(mint_test_token, "parked-erased")
    org, ns = me["org"], me["namespace"]
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    ana = Participant("Ana Ruiz", _ANA_EMAIL, "zoom-ana")
    ben = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
    # A person writes the documents: `search.query` serves a bot's text after every other
    # hit, which would rank the transcript first.
    author = mint_test_token(
        org=org, namespaces=[ns], subject="dee@acme.test", is_service_account=False
    )
    async with _client(control_plane_url, author) as writing:
        uris = await _documents(writing, org, ns, 19)
    async with _client(control_plane_url, me["token"]) as http:
        weekly = _speakers.source(org, ns, "Weekly planning", "recording")
        async with process_stores(control_plane_url):
            await sources_store.insert_source(weekly)
            # Mostly other words: it ranks after every document.
            meeting = await _speakers.meeting(
                weekly,
                "Weekly planning",
                [("Ana Ruiz", "harbor ledger " + _FILLER * 12), ("Ben Ortiz", _FILLER)],
                [ana, ben],
            )
        body = {
            "org": org,
            "namespace": ns,
            "query": QUERY,
            "sections": ["knowledge"],
            "search_mode": "lexical",
            "namespace_scope": "this",
            "top_k": 30,
        }

        async def whole() -> dict[str, Any] | None:
            out = await _post(http, "search.query", body)
            return out if len(_documents_of(out)) >= 20 else None

        full = await eventually(whole, max_wait=30, description="20 hits are searchable")
        order = _documents_of(full)
        assert order == [*uris, meeting], order
        budget = _compact({**full, "knowledge": {"results": full["knowledge"]["results"][:12]}})
        cut = await _post(http, "search.query", {**body, "reply_chars": budget + 600})
        kept = _documents_of(cut)
        assert cut["truncated"] is True and 0 < len(kept) < 19, kept

        async with _client(control_plane_url, admin) as erasing:
            request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [_ANA_EMAIL]}}
            answer = await _post(erasing, "erasure.speaker_preview", request)
            sent = speaker_request_from_preview(
                {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-9"
            )
            started = await _post(erasing, "erasure.request", {"org": org, **sent})
            status = await _finished_erasure(erasing, org, started["erasure_id"])
        assert status["status"] == "completed" and status["documents_rewritten"] == 1, status

        page = await _rest(http, "search.query", cut)
        # The same page again, under a request id of its own: what it receipted.
        request_id = f"parked-erased-{uuid.uuid4().hex[:12]}"
        arguments = {**cut["cut"]["next"]["arguments"], "reply_chars": _WHOLE_PAGE}
        again = await _post(http, "search.query", arguments, request_id=request_id)
    served = _documents_of(page)
    assert kept + served == uris
    assert _documents_of(again) == served
    assert _withheld(page) == 1
    assert "Ana Ruiz" not in json.dumps(page) and "abstain_code" not in page

    async def receipts() -> list[str]:
        rows = ch_client.query(
            "SELECT item_key FROM loom.read_receipts WHERE org = {org:String}"
            " AND request_id = {rid:String} ORDER BY item_key",
            parameters={"org": org, "rid": request_id},
        ).result_rows
        return [str(r[0]) for r in rows] if len(rows) >= len(served) else []

    assert await eventually(receipts, description="the page's receipts land") == sorted(served)


@pytest.mark.slow
async def test_a_removal_that_lapses_between_the_call_and_its_page_withholds_its_document(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """One document a cut `search.query` left out takes a label removal that lapses for a
    caller who does not hold the removed namespace (the seed of `test_label_lapse_reads`)
    between the call and its page. That caller's page serves none of it, counts it
    `changed_since_page`, serves the others in order, and its keyed chunk read tests
    `reach_removed`. A caller who holds the removed namespace is served every document its
    own cut left out: the seed's newer row is not what withholds it."""
    from tests.integration._op_timing import Statement
    from tests.integration.test_label_lapse_reads import (
        _ADOPTED_S,
        _ENTRY,
        _carry,
        _removals,
        _removals_tested,
        _skip_under_postgres,
        _unconditioned,
    )

    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("parked-lapse"), uuid.uuid4().hex[:6]
    ns, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    readers = {
        name: mint_test_token(org=org, namespaces=held, roles=["viewer"], subject=f"{name}-{tag}")
        for name, held in (("lacking", [ns]), ("holding", [ns, removed]))
    }
    body = {
        "org": org,
        "namespace": ns,
        "query": QUERY,
        "sections": ["knowledge"],
        "search_mode": "lexical",
        "namespace_scope": "this",
        "top_k": 30,
    }
    async with _client(control_plane_url, writer) as http:
        uris = await _documents(http, org, ns, 10)
    cuts: dict[str, dict[str, Any]] = {}
    for name, token in readers.items():
        async with _client(control_plane_url, token) as http:

            async def whole(http: httpx.AsyncClient = http) -> dict[str, Any] | None:
                out = await _post(http, "search.query", body)
                return out if _documents_of(out) == uris else None

            full = await eventually(whole, max_wait=30, description="every document is searchable")
            head = _compact({**full, "knowledge": {"results": full["knowledge"]["results"][:3]}})
            cuts[name] = await _post(http, "search.query", {**body, "reply_chars": head + 600})
    kept = {name: len(_documents_of(cut)) for name, cut in cuts.items()}
    assert all(cut["truncated"] for cut in cuts.values()) and 0 < kept["lacking"] < 8, kept
    lapsed = uris[kept["lacking"] + 1]  # a dropped document, neither the first nor the last
    _carry(ch_client, org, ns, lapsed, _ENTRY.format(removed=removed))
    _removals(ch_client, org, ns, removed)

    request_id = f"parked-lapse-{uuid.uuid4().hex[:12]}"
    async with _client(control_plane_url, readers["lacking"]) as http:

        async def hidden() -> bool:
            at = {"org": org, "namespace": ns, "source_uri": lapsed}
            return not (await _post(http, "knowledge.get", at))["found"]

        await eventually(hidden, max_wait=_ADOPTED_S, description="the lapsed document hidden")
        arguments = {**cuts["lacking"]["cut"]["next"]["arguments"], "reply_chars": _WHOLE_PAGE}
        page = await _post(http, "search.query", arguments, request_id=request_id)
    async with _client(control_plane_url, readers["holding"]) as http:
        holder = await _rest(http, "search.query", cuts["holding"])
    assert "abstain_code" not in page and "cut" not in page
    assert _documents_of(page) == [u for u in uris[kept["lacking"] :] if u != lapsed]
    assert _withheld(page) == 1 and lapsed not in json.dumps(page)
    assert _documents_of(holder) == uris[kept["holding"] :] and _withheld(holder) == 0

    ch_client.command("SYSTEM FLUSH LOGS query_log")
    rows = ch_client.query(
        "SELECT log_comment, query_kind, tables, query FROM system.query_log"
        " WHERE event_date >= yesterday() AND type = 'QueryFinish'"
        " AND startsWith(log_comment, {tag:String}) AND has(tables, 'loom.chunks')",
        parameters={"tag": f"search.query {request_id}"},
    ).result_rows
    chunk_reads = [
        Statement(kind, frozenset(tables), query)
        for comment, kind, tables, query in rows
        if "search.page" in comment
    ]
    assert any(_removals_tested(s) for s in chunk_reads), rows
    left = [s.query[:200] for s in chunk_reads if not (_removals_tested(s) or _unconditioned(s))]
    assert left == []


async def test_a_cut_search_by_date_continues_from_its_page_and_not_a_cursor(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """A `knowledge.search` by date cut by its budget names a page of its list, never a
    cursor; following each page until none is left serves the uncut answer once, newest
    first."""
    me = minted_identity(mint_test_token, "parked-recent")
    org, ns = me["org"], me["namespace"]
    async with _client(control_plane_url, me["token"]) as http:
        uris = []
        for i in range(10):
            uri = f"doc://dated/{i:02d}"
            await _post(
                http,
                "knowledge.add",
                {
                    "org": org,
                    "namespace": ns,
                    "source_uri": uri,
                    "content": f"Harbor ledger {i}. " + _FILLER * 8,
                    "source_modified_at": f"2024-03-{20 - i:02d}T09:00:00Z",
                },
            )
            uris.append(uri)
        body = _search(org, ns, order="recent")
        full = await _found(http, body, 10)
        assert _uris(full["results"]) == uris
        cut = await _post(http, "knowledge.search", {**body, "reply_chars": _budget(full, 3)})
        assert cut["truncated"] is True and "cursor" not in cut["cut"]["next"]["arguments"]
        served, _ = await _pages(http, "knowledge.search", cut, lambda b: b["results"])
    assert _uris(served) == uris


async def _mcp(http: httpx.AsyncClient, arguments: dict[str, Any], query: str = "") -> Any:
    response = await http.post(
        f"/mcp{query}",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_search", "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text[:500]
    return response.json()["result"]


async def test_over_mcp_a_cut_names_the_page_as_a_tool_call_and_an_expired_page_is_an_error(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    me = minted_identity(mint_test_token, "parked-mcp")
    org, ns = me["org"], me["namespace"]
    # Over MCP loom_search reads the token's home namespace.
    token = mint_test_token(org=org, namespaces=[ns])
    async with _client(control_plane_url, token) as http:
        await _documents(http, org, ns, 12)
        await _found(http, _search(org, ns), 12)
        arguments = {"query": QUERY, "top_k": 20, "sections": ["knowledge"]}
        whole = await _mcp(http, arguments)
        assert not whole.get("isError"), whole
        ranked = _uris(whole["structuredContent"]["knowledge"]["results"])
        assert len(ranked) > 4
        cut = await _mcp(http, arguments, "?reply_chars=4000")
        assert not cut.get("isError"), cut
        call = cut["structuredContent"]["cut"]["next"]
        assert call["tool"] == "loom_search" and call["arguments"]["page"].startswith("page/")
        served = _uris(cut["structuredContent"]["knowledge"]["results"])
        while call:

            async def readable(arguments: dict[str, Any] = call["arguments"]) -> Any:
                # The list is parked by an unwaited insert: a read ahead of its flush is an
                # expired page.
                page = await _mcp(http, arguments, "?reply_chars=4000")
                return None if page.get("isError") else page

            page = await eventually(readable, max_wait=30, description="the page is readable")
            served += _uris(page["structuredContent"]["knowledge"]["results"])
            call = (page["structuredContent"].get("cut") or {}).get("next")
        assert served == ranked

        expired = await _mcp(http, {**arguments, "page": "page/0123456789abcdef0123@3"})
        assert expired["isError"] is True
        assert expired["structuredContent"]["abstain_code"] == "page_expired"
        assert "Run the search again without page" in expired["content"][0]["text"]
