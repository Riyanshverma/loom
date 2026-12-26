"""A bot's write derived from a restricted read, over HTTP: it is stored in the target's
derived shadow with its label, served under the target's name only to a reader of every
namespace it came from, read back by a follow-up call that names the target, named
`<target>~derived` by no answer of HTTP or MCP, and its document's hits carry the audience
label `labelled` (docs/architecture/security.md#result-labels). A later write that read,
searched or cites it carries its label on; a citation spelled with the shadow's name is
refused; a parked page withholds it from a reader who does not hold one of the namespaces
it came from, whether that reader lost one or sent another's handle; another org with the
same names reads none of it; a key the target holds locked takes no labelled write;
`memory.copy_to` and `memory.cross_promote` refuse to copy it into another namespace, whose
reads check no label; `memory.promote` refuses to copy it to the shared layer, which
carries no label (docs/architecture/labels.md); and `memory.instructions_plan` lists it
for a reader of every namespace it came from and answers any other reader as it does when
no such memory exists.

Skips without LOOM_BASE_URL and LOOM_CH_HOST, and on a server that does not enforce auth
(an auth-off server labels no write). The ClickHouse reads of where a row is stored skip
under the Postgres authority, whose heads live in Postgres.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.transport.mcp_op import is_hidden
from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, unique_org

SHADOW = "~derived"
VALUE = "The r1 incident review names three follow-ups for the platform team."
OWN_VALUE = "The platform team tracks each incident review follow-up on one board."
CITED_VALUE = "Two of the review's follow-ups are owned by the storage team this quarter."
ONWARD_VALUE = "The storage team reviews the platform board's incident items each week."


@dataclass
class World:
    """One org with a restricted namespace `r1` (and `r2`), a target `c` and a second
    target `d`, each name tagged so runs never share them."""

    base: str
    org: str
    r1: str
    r2: str
    c: str
    d: str
    mint: Any

    def token(self, *namespaces: str, role: str = "writer", subject: str = "") -> str:
        name = subject or f"sa:label-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), roles=[role], subject=name))

    def post(self, token: str, op: str, body: dict[str, Any], run: str = "") -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"}
        if run:
            headers["X-Loom-Run-Id"] = run
        with httpx.Client(base_url=self.base, timeout=60.0) as c:
            r = c.post(f"/v1/{op}", json={"org": self.org, **body}, headers=headers)
        # No answer that serves names a shadow; a refusal may quote the reserved form.
        if r.status_code < 300:
            assert SHADOW not in r.text, f"{op} named a shadow: {r.text[:400]}"
        return r

    def ok(self, token: str, op: str, body: dict[str, Any], run: str = "") -> dict[str, Any]:
        r = self.post(token, op, body, run)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    def mcp(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """The result of a `tools/call` of `loom_op` for `op`."""
        call = {"name": "loom_op", "arguments": {"op": op, "arguments": {"org": self.org, **body}}}
        with httpx.Client(base_url=self.base, timeout=60.0) as c:
            r = c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
                headers={"Authorization": f"Bearer {token}"},
            )
        assert r.status_code == 200, r.text[:400]
        result: dict[str, Any] = r.json()["result"]
        assert result.get("isError") is not True, result
        assert SHADOW not in json.dumps(result), f"{op} over MCP named a shadow"
        return result

    def begin(self, token: str, agent: str) -> str:
        run = f"run-{uuid.uuid4().hex[:10]}"
        self.ok(
            token,
            "run.begin",
            {"namespace": self.c, "agent": agent, "run_id": run, "goal": "summarise"},
        )
        return run

    def set(self, token: str, ns: str, key: str, run: str = "", **extra: Any) -> dict[str, Any]:
        body = {"namespace": ns, "agent": "x", "memory_key": key, "value": VALUE, **extra}
        return self.ok(token, "memory.set", body, run)

    def get(self, token: str, ns: str, key: str, run: str = "") -> dict[str, Any]:
        return self.ok(token, "memory.get", {"namespace": ns, "agent": "x", "memory_key": key}, run)

    def listed(self, token: str, ns: str) -> dict[str, dict[str, Any]]:
        out = self.ok(token, "memory.list", {"namespace": ns, "agent": "x"})
        return {str(e["memory_key"]): e for e in out.get("entries", [])}


@pytest.fixture
def world(control_plane_url: str, mint_test_token: Any) -> World:
    if not auth_on_sync(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    tag = uuid.uuid4().hex[:6]
    return World(
        control_plane_url,
        unique_org("label-shadow"),
        f"r1-{tag}",
        f"r2-{tag}",
        f"c-{tag}",
        f"d-{tag}",
        mint_test_token,
    )


def _postgres(base: str) -> bool:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.get("/v1/health").json().get("storage_authority") == "postgres"


def _stored(ch_client: Any, org: str, ns: str, key: str) -> list[tuple[Any, ...]]:
    """The live row of `key` in `ns`: its value (stored as its JSON encoding), label set id
    and entries."""
    rows = ch_client.query(
        "SELECT value, label_set_id, input_namespaces FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND memory_key = {key:String} AND tombstoned_at IS NULL",
        parameters={"org": org, "ns": ns, "key": key},
    ).result_rows
    return [(json.loads(value), set_id, list(entries)) for value, set_id, entries in rows]


def _summary(
    w: World, value: str = VALUE, *, key: str = "summary", read: str = "", **fields: Any
) -> tuple[str, str]:
    """Bot x reads `r1` (or `read`) under a run and writes `key` (`value`, with `fields`)
    into `c` under it: the row is stored apart, labelled with the namespace the run read.
    Returns the bot's token and the run."""
    read = read or w.r1
    x = w.token(read, w.c, w.d, subject=f"sa:x-{uuid.uuid4().hex[:6]}")
    w.set(x, read, "incident", labels=[])
    run = w.begin(x, "x")
    assert w.get(x, read, "incident", run)["found"] is True
    out = w.set(x, w.c, key, run, value=value, **fields)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [read]), out
    # The write stored the shadow's first label set: another server process serves the row
    # from its next watermark poll.
    acl_change_adopted()
    return x, run


@pytest.mark.slow
def test_a_write_from_a_restricted_read_is_served_only_to_readers_of_both(
    world: World, ch_client: Any
) -> None:
    w = world
    x, run = _summary(w)
    if not _postgres(w.base):
        [(value, set_id, entries)] = _stored(ch_client, w.org, f"{w.c}{SHADOW}", "summary")
        assert (value, set_id != 0, entries) == (VALUE, True, [f"{w.r1}#0"])
        assert _stored(ch_client, w.org, w.c, "summary") == []

    both = w.token(w.c, w.r1, role="viewer")
    entry = w.listed(both, w.c)["summary"]
    # A keyed read of the namespace the list was asked for serves the same row.
    got = w.get(both, w.c, "summary")
    assert (got["found"], got["memory_id"], got["value"]) == (True, entry["memory_id"], VALUE)

    def searched() -> bool:
        out = w.ok(both, "memory.search", {"namespace": w.c, "query": "incident review follow-ups"})
        hits = [h for h in out.get("results", []) if h.get("memory_key") == "summary"]
        return bool(hits) and all(h.get("namespace") == w.c for h in hits)

    wait_until(searched, max_wait=60.0, description="the labelled row searchable under c")

    only_c = w.token(w.c, role="viewer")
    assert "summary" not in w.listed(only_c, w.c)
    assert w.get(only_c, w.c, "summary")["found"] is False
    out = w.ok(only_c, "memory.search", {"namespace": w.c, "query": "incident review follow-ups"})
    assert all(h.get("memory_key") != "summary" for h in out.get("results", []))
    assert "label" not in json.dumps((out.get("coverage") or {}).get("withheld") or {})

    # A write citing the run from a fresh run carries the same label. Each write below has a
    # text of its own: one that restates a row its readers read is merged into it, and
    # stores no row of its own.
    fresh = w.begin(x, "x")
    out = w.set(x, w.c, "cited", fresh, value=CITED_VALUE, derived_from_run=run)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [w.r1])
    # A write into r1 from a run that read r1 alone is stored there, unlabelled.
    own = w.begin(x, "x")
    assert w.get(x, w.r1, "incident", own)["found"] is True
    out = w.set(x, w.r1, "own", own, value=OWN_VALUE)
    assert (out["label_checked"], out["input_namespaces"]) == (True, []), out
    if not _postgres(w.base):
        [(_, set_id, _)] = _stored(ch_client, w.org, w.r1, "own")
        assert set_id == 0
    # A write's reply tells what its target holds, so `run` read c when it wrote `summary`:
    # its write into r1 carries c, and is stored in r1's shadow.
    out = w.set(x, w.r1, "onward", run, value=ONWARD_VALUE)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [w.c]), out
    if not _postgres(w.base):
        [(value, _, entries)] = _stored(ch_client, w.org, f"{w.r1}{SHADOW}", "onward")
        assert (value, entries) == (ONWARD_VALUE, [f"{w.c}#0"])


# A ticket number the labelled row holds: memory.ask's identifier lookup reads the row
# for it, and its ranked search can serve the row too.
TICKET = "117831"
_ASKED = {"query": TICKET, "llm_cache": False}


@pytest.mark.slow
@pytest.mark.parametrize("op", ["memory.search", "memory.search_trace", "memory.ask"])
def test_a_search_that_serves_a_labelled_row_labels_its_runs_next_write(
    world: World, op: str
) -> None:
    """A bot's search of the target serves the row stored in its shadow, and the run it
    searched under records the row's label: the run's next write, into another namespace,
    is labelled with the namespace the row came from. memory.ask is asked for a ticket
    number the row holds, which its identifier lookup reads and its ranked search can
    serve too: the run records the row's label whichever of them serves it."""
    w = world
    x, _ = _summary(w, f"{VALUE} It is tracked as ticket {TICKET}.")
    run = w.begin(x, "x")
    asked = _ASKED if op == "memory.ask" else {"query": "incident review follow-ups"}

    def served() -> bool:
        out = w.ok(x, op, {"namespace": w.c, **asked}, run)
        return any(h.get("memory_key") == "summary" for h in out.get("results", []))

    wait_until(served, max_wait=60.0, description=f"{op} serves the labelled row")
    out = w.set(x, w.d, "after-search", run, value="The platform team owns the follow-ups.")
    assert w.r1 in out["input_namespaces"], out


# A memory search whose first page holds the target's own rows and whose tail holds the
# labelled one, which says more than the question.
PAGED = "incident review follow-ups"


@pytest.mark.slow
def test_a_parked_memory_page_serves_a_labelled_row_only_to_a_reader_of_its_label(
    world: World,
) -> None:
    """A reader of `c` and `r1` pages a search of `c` whose tail holds the row labelled
    `[r1]`. A reader of `c` alone who sends the page's handle is served the rest of the
    tail and none of that row; the reader of both is served it, and the run it read the
    page under records its label."""
    w = world
    _summary(w)
    plain = w.token(w.c)
    for name in ("alpha", "bravo", "charlie"):
        w.set(plain, w.c, f"plain-{name}", value=f"{PAGED}: {name}", labels=[])
    reader = w.token(w.c, w.r1, w.d, subject=f"sa:a-{uuid.uuid4().hex[:6]}")
    other = w.token(w.c, role="viewer")
    body: dict[str, Any] = {"namespace": w.c, "query": PAGED, "min_similarity": 0}

    def keys(out: dict[str, Any]) -> list[str]:
        return [str(h.get("memory_key")) for h in out.get("results", [])]

    plains = {f"plain-{name}" for name in ("alpha", "bravo", "charlie")}

    def ranked() -> list[str] | None:
        order = keys(w.ok(reader, "memory.search", {**body, "top_k": 20}))
        return order if {"summary", *plains} <= set(order) else None

    order = wait_until(ranked, max_wait=60.0, description="every row is searchable")
    assert order is not None and order.index("summary") >= 2, order
    first = w.ok(reader, "memory.search", {**body, "top_k": 2, "paging": True})
    assert "summary" not in keys(first) and first.get("next_page"), first
    page = {**body, "top_k": 20, "page": first["next_page"]}

    def read(token: str, run: str = "") -> dict[str, Any] | None:
        # The tail is parked by an insert a read just after it may not find yet.
        out = w.ok(token, "memory.search", page, run)
        return None if out.get("abstain_code") == "page_expired" else out

    withheld = wait_until(lambda: read(other), max_wait=30.0, description="the page is parked")
    assert withheld is not None and "summary" not in keys(withheld), withheld
    # The plain rows the first page left out are in the tail, which the reader of c alone
    # is served.
    rest = plains - set(keys(first))
    assert rest and rest <= set(keys(withheld)), (keys(first), withheld)
    run = w.begin(reader, "x")
    served = read(reader, run)
    assert served is not None and "summary" in keys(served), served
    out = w.set(reader, w.d, "after-page", run, value="The platform team owns the follow-ups.")
    assert w.r1 in out["input_namespaces"], out


@pytest.mark.slow
def test_a_read_or_citation_of_a_labelled_row_carries_its_label(world: World) -> None:
    w = world
    _summary(w)
    y = w.token(w.c, w.r1, w.d, subject=f"sa:y-{uuid.uuid4().hex[:6]}")
    run = w.begin(y, "x")
    assert w.get(y, w.c, "summary", run)["found"] is True
    # Each write has a text of its own: one that restates a row its readers read is merged
    # into it, and stores no row of its own.
    again = w.set(y, w.c, "again", run, value=CITED_VALUE)
    assert set(again["input_namespaces"]) == {w.r1}, again
    onward = w.set(y, w.d, "onward", run, value=OWN_VALUE)
    assert set(onward["input_namespaces"]) == {w.c, w.r1}, onward

    # A citation of the row by the name it was served under carries the same label.
    fresh = w.begin(y, "x")
    cited = w.set(y, w.d, "cited", fresh, value=CITED_VALUE, derived_from=[f"memory:{w.c}/summary"])
    assert set(cited["input_namespaces"]) == {w.c, w.r1}
    refused = w.post(
        y,
        "memory.set",
        {
            "namespace": w.d,
            "agent": "x",
            "memory_key": "refused",
            "value": VALUE,
            "derived_from": [f"memory:{w.c}{SHADOW}/summary"],
        },
        fresh,
    )
    assert refused.status_code == 422 and "label_shadow" in refused.text, refused.text[:300]
    assert w.get(y, w.d, "refused")["found"] is False


@pytest.mark.slow
def test_a_labelled_row_is_not_promoted_to_the_shared_layer(world: World) -> None:
    """The shared layer carries no label, so a promoted copy would serve the row to every
    reader of the target: the promotion answers the copy paths' code and the shared layer
    holds no copy."""
    w = world
    _summary(w)
    admin = w.token(w.c, w.r1, role="admin")
    refused = w.post(
        admin, "memory.promote", {"namespace": w.c, "agent": "x", "memory_key": "summary"}
    )
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["code"] == "LABELLED_COPY_REFUSED"
    shared = w.ok(
        w.token(w.c, role="viewer"),
        "memory.search",
        {"namespace": w.c, "query": "incident review follow-ups", "scope": "shared"},
    )
    assert all(h.get("memory_key") != "summary" for h in shared.get("results", []))


@pytest.mark.slow
def test_a_row_of_two_restricted_namespaces_needs_both(world: World) -> None:
    w = world
    x = w.token(w.r1, w.r2, w.c)
    # Each setup row by a token of its own: a bot's write outside a run is labelled from its
    # token's run, which holds every reply it was served.
    w.set(w.token(w.r1), w.r1, "one", labels=[])
    w.set(w.token(w.r2), w.r2, "two", labels=[])
    run = w.begin(x, "x")
    w.get(x, w.r1, "one", run)
    w.get(x, w.r2, "two", run)
    assert set(w.set(x, w.c, "joined", run)["input_namespaces"]) == {w.r1, w.r2}
    acl_change_adopted()
    assert "joined" in w.listed(w.token(w.c, w.r1, w.r2, role="viewer"), w.c)
    assert "joined" not in w.listed(w.token(w.c, w.r1, role="viewer"), w.c)
    outline = w.ok(
        w.token(w.c, w.r1, w.r2, role="viewer"), "memory.outline", {"namespace": w.c, "agent": "x"}
    )
    assert SHADOW not in json.dumps(outline)


@pytest.mark.slow
def test_a_locked_key_of_the_target_takes_no_labelled_write(world: World, ch_client: Any) -> None:
    """A reader of both namespaces would be served the labelled row in place of the
    target's locked one: the write is refused as the same write unlabelled is, and nothing
    is stored apart."""
    w = world
    x = w.token(w.r1, w.c, subject=f"sa:x-{uuid.uuid4().hex[:6]}")
    # Each setup row by a token of its own: a bot's write outside a run is labelled from its
    # token's run, which holds every reply it was served.
    w.set(w.token(w.r1), w.r1, "incident", labels=[])
    w.set(w.token(w.c), w.c, "held", labels=[])
    lock = {"namespace": w.c, "agent": "x", "memory_key": "held", "reason": "kept as written"}
    assert w.ok(x, "memory.lock", lock)["locked"] is True
    run = w.begin(x, "x")
    assert w.get(x, w.r1, "incident", run)["found"] is True
    changed = {"namespace": w.c, "agent": "x", "memory_key": "held", "value": "A new summary."}
    refused = w.post(x, "memory.set", changed, run)
    assert refused.status_code == 423, refused.text[:300]
    assert refused.json()["detail"]["code"] == "LOCKED"
    # The same run's write to a key the target does not hold is stored apart.
    fresh = w.set(x, w.c, "fresh", run, value="The r1 review moved the release to Thursday.")
    assert fresh["input_namespaces"] == [w.r1], fresh
    both = w.token(w.c, w.r1, role="viewer")
    got = w.get(both, w.c, "held")
    assert (got["found"], got["value"]) == (True, VALUE)
    if not _postgres(w.base):
        assert _stored(ch_client, w.org, f"{w.c}{SHADOW}", "held") == []


@pytest.mark.slow
def test_a_labelled_row_copied_into_another_namespace_carries_its_label(world: World) -> None:
    """A copy computes its own label from the row it copies: `memory.copy_to` and
    `memory.cross_promote` of the row labelled `[r1]` store a copy in the destination's
    shadow, which a reader of the destination alone does not find and a reader of the
    destination, `c` and `r1` does. No answer names the shadow."""
    w = world
    x, _ = _summary(w)
    both = w.token(w.c, w.r1, role="viewer")
    memory_id = w.get(both, w.c, "summary")["memory_id"]
    admin = w.token(w.r1, w.c, w.d, role="admin")
    copies = {
        "memory.copy_to": (x, {"memory_key": "summary"}, "summary"),
        "memory.cross_promote": (
            admin,
            {"from_memory_id": memory_id, "target_key": "summary_promoted"},
            "summary_promoted",
        ),
    }
    only_d = w.token(w.d, role="viewer")
    every = w.token(w.d, w.c, w.r1, role="viewer")
    for op, (token, source, key) in copies.items():
        body = {"from_org": w.org, "from_namespace": w.c, "to_namespace": w.d, **source}
        assert SHADOW not in json.dumps(w.ok(token, op, body)), op
        # The copy may store the shadow's first label set: read it from the next poll.
        acl_change_adopted()
        at = {"namespace": w.d, "agent": "-", "memory_key": key}
        assert w.ok(only_d, "memory.get", at)["found"] is False, op
        assert w.ok(every, "memory.get", at)["found"] is True, op


# Three rules a person stated, each in words of its own: a write that restates a row its
# readers read is merged into it.
RULE = "Run the formatter before each commit."
OWN_RULE = "Name each branch after the issue it closes."
OTHER_RULE = "Keep every schema migration additive."


def _as_asked(answer: dict[str, Any], named: str) -> str:
    """The answer as text, with the id the caller named replaced: a refusal repeats it."""
    return json.dumps(answer, sort_keys=True).replace(named, "<named>")


@pytest.mark.slow
def test_an_instructions_plan_answers_a_reader_without_the_label_as_for_no_memory(
    world: World,
) -> None:
    """A rule tagged for a repository and stored in `c`'s shadow, labelled `[r1]`, is in
    the plan of a reader of `c` and `r1`. A reader of `c` alone gets the plan it got before
    the rule was written, and for the rule's full id and its 12 hex digits the answer it
    gets for an id no memory holds; so does a reader of `c` and `r2`, who reads another
    label set of the shadow, so its plan tests the label columns of the keys it located.
    None of those answers holds the rule's text, its id or `r1`'s name, and no answer names
    the shadow (`World.post`). The whole answers are compared: an answer carries no request
    id or timing, and the one field that differs by request is the id a refusal repeats."""
    w = world
    repo = f"repo:{uuid.uuid4().hex[:10]}"
    tags = [repo, "source:claude-code", "source_role:user"]
    w.set(w.token(w.c), w.c, "own-rule", value=OWN_RULE, tags=tags, labels=[])
    _summary(w, OTHER_RULE, key="other-rule", read=w.r2, tags=tags)
    body = {
        "namespaces": [w.c],
        "repo": repo,
        "client": "claude-code",
        "include_taken_up": False,
        "files": [{"path": "AGENTS.md", "text": "# App\n"}],
    }

    def plan(token: str, *named: str) -> dict[str, Any]:
        return w.ok(token, "memory.instructions_plan", {**body, "memory_ids": list(named)})

    def rules(answer: dict[str, Any]) -> set[str]:
        parts = ("added", "updated", "already_stated", "close")
        return {str(line["memory_id"]) for part in parts for line in answer[part]}

    def settled(token: str, held: int) -> dict[str, Any]:
        # The locate reads ClickHouse, which a write under the Postgres authority reaches
        # after it answers.
        def read() -> dict[str, Any] | None:
            out = plan(token)
            return out if len(rules(out)) == held else None

        out = wait_until(read, max_wait=60.0, interval=1.0, description=f"a plan of {held} rules")
        assert out is not None
        return out

    only_c = w.token(w.c, role="viewer")
    other = w.token(w.c, w.r2, role="viewer")
    before = {only_c: settled(only_c, 1), other: settled(other, 2)}

    _summary(w, RULE, key="rule", tags=tags)
    both = w.token(w.c, w.r1, role="viewer")
    memory_id = str(w.get(both, w.c, "rule")["memory_id"])
    short = memory_id.replace("-", "")[:12]

    def served() -> dict[str, Any] | None:
        out = plan(both)
        return out if memory_id in rules(out) else None

    held = wait_until(served, max_wait=60.0, interval=1.0, description="the rule in a plan")
    assert held is not None and RULE in json.dumps(held), held

    unknown = {memory_id: str(uuid.uuid4()), short: uuid.uuid4().hex[:12]}
    for reader in (only_c, other):
        unnamed = plan(reader)
        assert unnamed == before[reader]
        answers = [json.dumps(unnamed)]
        for named, absent in unknown.items():
            answers.append(_as_asked(plan(reader, named), named))
            assert answers[-1] == _as_asked(plan(reader, absent), absent), named
        for answer in answers:
            assert not [told for told in (RULE, w.r1, memory_id, short) if told in answer], answer


QUERY = "harbor ledger"
_FILLER = "lantern quartz meadow copper violet summit ember canyon willow " * 6


def _document(words: int, extra: str = "") -> str:
    """A document that a search for QUERY ranks above every one with fewer `words`."""
    return f"Harbor ledger {words:02d}. {'harbor ledger ' * words}{_FILLER}{extra}"


def _knowledge_uris(answer: dict[str, Any]) -> list[str]:
    return [h["source_uri"] for h in (answer.get("knowledge") or {}).get("results") or []]


@pytest.mark.slow
def test_a_parked_page_withholds_a_labelled_ref_its_reader_lost(world: World) -> None:
    """A reader of `c` and `r1` who reads `r2` through a grant gets the documents labelled
    `{r1, r2}` from a paged `search.query`: one on its first page, the other among the refs
    the cut parked. Once the grant is revoked and the grant poll has passed, the next page
    withholds the parked labelled ref as `changed_since_page`, with none of its text, and
    serves the other refs in order."""
    w = world
    x = w.token(w.r1, w.r2, w.c)
    # Each setup row by a token of its own, as in the case above.
    w.set(w.token(w.r1), w.r1, "one", labels=[])
    w.set(w.token(w.r2), w.r2, "two", labels=[])
    run = w.begin(x, "x")
    w.get(x, w.r1, "one", run)
    w.get(x, w.r2, "two", run)
    first, last = "notes/first.md", "notes/last.md"
    for uri, content in ((first, _document(12)), (last, _document(1, "tideline " * 30))):
        out = w.ok(
            x, "knowledge.upsert", {"namespace": w.c, "source_uri": uri, "content": content}, run
        )
        assert set(out.get("input_namespaces") or ()) == {w.r1, w.r2}, out
    # The documents stored the shadow's first label set: another server process serves
    # them from its next watermark poll.
    acl_change_adopted()
    plain = w.token(w.c)
    for i, words in enumerate(range(10, 6, -1)):
        doc = {
            "namespace": w.c,
            "source_uri": f"notes/plain-{i}.md",
            "content": _document(words),
            # A bot's document written outside a run declares its content from outside Loom.
            "labels": [],
        }
        assert not w.ok(plain, "knowledge.upsert", doc).get("input_namespaces")

    subject = f"reader-{uuid.uuid4().hex[:6]}"
    reader = w.token(w.c, w.r1, role="viewer", subject=subject)
    admin = w.token(w.r2, role="admin", subject=f"owner-{uuid.uuid4().hex[:6]}")
    grant = {"namespace": w.r2, "subject": subject}
    w.ok(admin, "grants.create", {**grant, "role": "viewer"})

    def reads_r2(status: int) -> bool:
        asked = {"namespace": w.r2, "query": QUERY}
        return w.post(reader, "knowledge.search", asked).status_code == status

    # A grant reaches each process at its next read of the grants.
    wait_until(lambda: reads_r2(200), max_wait=30.0, description="the grant is read")
    # Ranked by the query's words alone, every hit served whatever its similarity.
    body: dict[str, Any] = {
        "namespace": w.c,
        "query": QUERY,
        "top_k": 20,
        "namespace_scope": "this",
        "sections": ["knowledge"],
        "search_mode": "lexical",
        "min_similarity": 0,
    }
    answers: list[list[str]] = []

    def whole() -> dict[str, Any] | None:
        # The answer once it holds every document and two in a row agree.
        out = w.ok(reader, "search.query", body)
        answers.append(_knowledge_uris(out))
        settled = len(answers) > 1 and answers[-2] == answers[-1]
        return out if settled and len(answers[-1]) == 6 else None

    full = wait_until(whole, max_wait=60.0, description="every document is searchable")
    assert full is not None
    order = _knowledge_uris(full)
    assert order.index(first) < order.index(last), order
    shown = order.index(first) + 1
    head = {
        **full,
        "knowledge": {**full["knowledge"], "results": full["knowledge"]["results"][:shown]},
    }
    budget = len(json.dumps(head, separators=(",", ":"), ensure_ascii=False)) + 600
    cut = w.ok(reader, "search.query", {**body, "reply_chars": budget})
    kept = _knowledge_uris(cut)
    assert kept == order[: len(kept)] and first in kept and last not in kept, (kept, order)

    w.ok(admin, "grants.revoke", grant)
    wait_until(lambda: reads_r2(403), max_wait=30.0, description="the revoke is read")
    arguments = {**cut["cut"]["next"]["arguments"], "reply_chars": 200_000}

    def page() -> dict[str, Any] | None:
        # A cut parks its list by an unwaited insert: a read ahead of its flush finds none.
        out = w.ok(reader, "search.query", arguments)
        return None if out.get("abstain_code") == "page_expired" else out

    rest = wait_until(page, max_wait=30.0, description="the parked page is readable")
    assert rest is not None
    assert "cut" not in rest, rest["cut"]
    assert _knowledge_uris(rest) == [uri for uri in order[len(kept) :] if uri != last]
    withheld = (rest.get("coverage") or {}).get("withheld") or {}
    assert withheld.get("changed_since_page") == 1, rest.get("coverage")
    assert "tideline" not in json.dumps(rest)


@pytest.mark.slow
def test_no_answer_names_a_shadow(world: World) -> None:
    """The reads of each family serve the labelled rows under the target's name, over HTTP
    and, for each op MCP serves, over MCP: the memory reads (keyed, bulk, listed, searched,
    dated), `loom.search`, a context pack, and the knowledge reads of a labelled document,
    which a keyed `knowledge.get` of the target answers as missing to a reader of the target
    alone. An admin's export of the target, the snapshot of an admin who reads the labelled
    rows, which holds them under the target's name with their label, and the snapshot of an
    admin of the target alone, which holds none of them, name no shadow either. The answer
    is rewritten once at the transport for every op (`label_scope.present_answer`), so one
    op of each family stands for its family."""
    w = world
    x, run = _summary(w)
    out = w.ok(
        x,
        "knowledge.upsert",
        {"namespace": w.c, "source_uri": "notes/review.md", "title": "Review", "content": VALUE},
        run,
    )
    assert out.get("input_namespaces") == [w.r1], out
    both = w.token(w.c, w.r1, role="viewer")
    at = {"namespace": w.c, "agent": "x"}
    reads = {
        "memory.list": at,
        "memory.get": {**at, "memory_key": "summary"},
        "memory.bulk_get": {**at, "memory_keys": ["summary"]},
        "memory.history": {**at, "memory_key": "summary"},
        # A timeline scans only what one of its filters names.
        "memory.timeline": {**at, "top_k": 10, "memory_key_prefix": "summary"},
        "memory.search": {**at, "query": "incident review"},
        "search.query": {"namespace": w.c, "query": "incident review follow-ups"},
        "context.pack": {**at, "query": "incident review follow-ups"},
        "knowledge.list": {"namespace": w.c},
        "knowledge.get": {"namespace": w.c, "source_uri": "notes/review.md"},
        "knowledge.search": {"namespace": w.c, "query": "incident review follow-ups"},
    }
    for op, body in reads.items():
        w.ok(both, op, body)
        # An op MCP keeps off (memory.bulk_get, memory.search) is read over HTTP alone.
        if not is_hidden(op):
            w.mcp(both, op, body)
    # The bulk read answers the key with the row the keyed read serves.
    bulk = w.ok(both, "memory.bulk_get", reads["memory.bulk_get"])["results"]["summary"]
    keyed = w.ok(both, "memory.get", reads["memory.get"])
    assert (bulk["value"], bulk["memory_id"]) == (VALUE, keyed["memory_id"]), bulk
    admin = w.token(w.c, w.r1, role="admin")
    # An admin of both reads the label set: the snapshot holds the labelled row, with its
    # label, under c's name.
    whole = w.ok(admin, "namespace.snapshot", {"namespace": w.c})
    [held] = whole["memories"]
    assert (held["memory_key"], held["input_namespaces"]) == ("summary", [f"{w.r1}#0"]), held
    assert VALUE in json.dumps(held), held
    # An admin of c alone reads none of the shadow's label sets: the snapshot reads c alone.
    alone = w.post(w.token(w.c, role="admin"), "namespace.snapshot", {"namespace": w.c})
    assert alone.status_code == 200, alone.text[:300]
    assert (alone.json()["memory_count"], alone.json()["memories"]) == (0, [])
    # No part of it, its audit tail included, carries the labelled rows' content.
    assert VALUE not in alone.text, alone.text[:400]
    export = {"scope_type": "namespace", "scope_value": w.c, "requester": "label-test"}
    w.ok(admin, "erasure.export", export)
    listed = w.ok(both, "knowledge.list", {"namespace": w.c})
    docs = [d for d in listed.get("rows", []) if d.get("source_uri") == "notes/review.md"]
    assert [d.get("namespace") for d in docs] == [w.c], listed
    # A keyed get serves the address's one current document across target and shadow:
    # the labelled one, under the target's name, to a reader of both; a reader of c alone
    # is answered as for a missing document.
    address = {"namespace": w.c, "source_uri": "notes/review.md"}
    got = w.ok(both, "knowledge.get", address)
    assert (got.get("found"), got.get("namespace"), got.get("content")) == (True, w.c, VALUE), got
    missing = w.ok(w.token(w.c, role="viewer"), "knowledge.get", address)
    assert (missing.get("found"), missing.get("content")) == (False, None), missing
    assert VALUE not in json.dumps(missing), missing

    def searched() -> bool:
        out = w.ok(both, "knowledge.search", reads["knowledge.search"])
        hits = [h for h in out.get("results", []) if h.get("source_uri") == "notes/review.md"]
        return bool(hits) and all(h.get("namespace") in ("", w.c) for h in hits)

    wait_until(searched, max_wait=60.0, description="the labelled document searchable under c")


@pytest.mark.slow
def test_a_labelled_document_is_labelled_where_it_is_stored(world: World) -> None:
    """A labelled document served under its target reads `labelled`, not the target's
    label: on `knowledge.search`, on the `knowledge` section of `search.query` and in the
    MCP result's `_meta.ifc`, whose items name the target. The target's own document reads
    the target's label (`members`). No body names the shadow (`World.post`, `World.mcp`)."""
    w = world
    x, run = _summary(w)
    labelled = {"namespace": w.c, "source_uri": "notes/review.md", "title": "Review"}
    w.ok(x, "knowledge.upsert", {**labelled, "content": VALUE}, run)
    # A bot's document written outside a run declares its content from outside Loom.
    own = {"namespace": w.c, "source_uri": "notes/own.md", "title": "Board", "labels": []}
    w.ok(w.token(w.c), "knowledge.upsert", {**own, "content": OWN_VALUE})
    both = w.token(w.c, w.r1, role="viewer")
    query = {"namespace": w.c, "query": "incident review follow-ups platform team"}

    def hits() -> dict[str, dict[str, Any]]:
        out = w.ok(both, "knowledge.search", {**query, "top_k": 20})
        return {h["source_uri"]: h for h in out.get("results", [])}

    def both_found() -> bool:
        return {"notes/review.md", "notes/own.md"} <= hits().keys()

    wait_until(both_found, max_wait=60.0, description="both documents searchable under c")
    found = hits()
    shadow, plain = found["notes/review.md"], found["notes/own.md"]
    assert (shadow["namespace"], shadow["audience_label"]) == (w.c, "labelled"), shadow
    assert shadow["_meta"]["ifc"]["audience_label"] == "labelled"
    assert (plain["namespace"], plain["audience_label"]) == (w.c, "members"), plain
    unified = w.ok(both, "search.query", {**query, "min_similarity": 0})["knowledge"]["results"]
    served = {h["source_uri"]: h["audience_label"] for h in unified}
    assert served.get("notes/review.md") == "labelled", served
    result = w.mcp(both, "knowledge.search", {**query, "top_k": 20})
    ifc = result["_meta"]["ifc"]
    assert {i["namespace"] for i in ifc["items"]} == {w.c}
    assert {"labelled", "members"} <= set(ifc["audience_labels"])


@pytest.mark.slow
def test_another_org_reads_none_of_an_orgs_shadow(
    world: World, control_plane_url: str, mint_test_token: Any
) -> None:
    w = world
    _summary(w)
    other = World(
        control_plane_url, unique_org("label-other"), w.r1, w.r2, w.c, w.d, mint_test_token
    )
    reader = other.token(w.c, w.r1, role="viewer")
    assert "summary" not in other.listed(reader, w.c)
    assert other.get(reader, w.c, "summary")["found"] is False
    named = other.post(
        reader, "memory.get", {"namespace": f"{w.c}{SHADOW}", "memory_key": "summary"}
    )
    assert named.status_code >= 400 and VALUE not in named.text, named.text[:300]
