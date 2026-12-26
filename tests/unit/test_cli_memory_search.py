"""`loom memory-search` sends the org the token is for (authz compares the
body's org with it), not a hard-coded `dev`."""

from __future__ import annotations

import argparse
import base64
import json
from typing import Any

import pytest

from server.cli import _client, shell
from server.core.errors import ValidationError
from server.identity.domain import type_tree
from server.identity.domain.type_tree import TypeEntry
from server.memory.app import type_filter
from tests.unit.login_session import empty_home, refreshes, sign_in


def _jwt(claims: dict[str, Any]) -> str:
    seg = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{seg}.sig"


@pytest.mark.parametrize(
    ("org_flag", "token", "want"),
    [
        ("", _jwt({"org": "acme"}), "acme"),
        ("other", _jwt({"org": "acme"}), "other"),
        ("", "", "dev"),
    ],
)
def test_the_body_org_follows_flag_then_token_then_dev(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, org_flag: str, token: str, want: str
) -> None:
    import httpx

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LOOM_API_KEY", raising=False)
    sent: list[dict[str, Any]] = []

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        sent.append(json)
        return httpx.Response(200, json={"results": []})

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    args = argparse.Namespace(
        server_url="http://x",
        token=token or None,
        org=org_flag,
        namespace="n",
        agent="cli",
        user_id="-",
        query="q",
        top_k=3,
        search_mode="bm25_hybrid",
        namespace_scope=None,
        reviewed_only=False,
        since=None,
        until=None,
        entity_type=None,
        tags=None,
        memory_type=None,
        explain=False,
        json=False,
        json_agent=False,
    )
    assert shell._cmd_memory_search(args) == 0
    assert sent[0]["org"] == want


@pytest.mark.parametrize(("org_flag", "want"), [("", "acme"), ("other", "other")])
def test_ingest_transcript_sends_a_valid_conversation_append(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, org_flag: str, want: str
) -> None:
    """`loom ingest-transcript`: every turn's body carries the org
    ConversationAppendInput requires (else each append 422s) — the flag, then
    the token's org, as memory-search resolves it."""

    from server.knowledge.api.models_conversations import ConversationAppendInput

    src = tmp_path / "chat.json"
    src.write_text(json.dumps([{"role": "user", "content": "hi"}]))
    sent: list[dict[str, Any]] = []

    class _Resp:
        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def read(self) -> bytes:
            return b"{}"

    def _urlopen(req: Any, timeout: float = 0) -> _Resp:
        sent.append(json.loads(req.data))
        return _Resp()

    monkeypatch.setattr(_client, "open_request", _urlopen)
    args = argparse.Namespace(
        server_url="http://x",
        token=_jwt({"org": "acme"}),
        org=org_flag,
        namespace="n",
        agent="ingest-cli",
        thread_id="t1",
        file=str(src),
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(args) == 0
    assert [b["org"] for b in sent] == [want]
    ConversationAppendInput.model_validate(sent[0])


def test_ingest_transcript_read_timeout_is_one_line_and_exit_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "chat.json"
    src.write_text(json.dumps([{"role": "user", "content": "hi"}]))

    def _urlopen(req: Any, timeout: float = 0) -> Any:
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(_client, "open_request", _urlopen)
    args = argparse.Namespace(
        server_url="http://x",
        token="t",
        file=str(src),
        namespace="n",
        org="o",
        agent="a",
        thread_id="th",
        dry_run=False,
    )
    assert shell._cmd_ingest_transcript(args) == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "TimeoutError" in err[0] and "0 turn(s)" in err[0]


def _search_args(**more: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "server_url": "http://x",
        "token": "t",
        "org": "o",
        "namespace": "n",
        "agent": "cli",
        "user_id": "-",
        "query": "secret query text",
        "top_k": 3,
        "search_mode": "bm25_hybrid",
        "namespace_scope": None,
        "reviewed_only": False,
        "since": None,
        "until": None,
        "entity_type": None,
        "tags": None,
        "memory_type": None,
        "explain": False,
        "json": False,
        "json_agent": False,
    }
    return argparse.Namespace(**{**base, **more})


def _answering(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> list[dict[str, Any]]:
    """`memory.search` answers `answer`; the bodies sent."""
    import httpx

    sent: list[dict[str, Any]] = []

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        sent.append(json)
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    return sent


def _taken_up_hit(namespace: str, key: str, author: str, excerpt: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "memory_key": key,
        "author": author,
        "content_excerpt": excerpt,
        "similarity": 0.5,
        "source": "fact",
    }


def test_namespace_scope_is_sent_and_the_hits_print_under_their_namespace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the flag is not sent, when a taken-up hit is printed among the home
    hits or without its namespace and writer, when a home search with no hit returns
    before the taken-up hits print, or when a stored control character reaches the
    terminal."""
    home = {
        "memory_key": "mi\rne",
        "source": "chat\x07log",
        "content_excerpt": "my\tnote\x1b[2J",
        "similarity": 0.9,
    }
    taken = [
        _taken_up_hit("team-a", "rules/lint", "human:ada@example.com", "Run make\nlint.\x1b[2J"),
        _taken_up_hit("team-b", "rules/test", "", "Run the tests."),
        _taken_up_hit("team-a", "rules/push", "agent:bot", "Push once."),
    ]
    sent = _answering(monkeypatch, {"results": [home], "taken_up_results": taken})
    assert shell._cmd_memory_search(_search_args(namespace_scope="taken_up")) == 0
    assert sent[0]["namespace_scope"] == "taken_up"
    assert capsys.readouterr().out.splitlines() == [
        "  1 hit(s) for 'secret query text':",
        "   1. [chat log] mi ne  (sim=0.900)",
        "      my note [2J",
        "  From team-a (taken up):",
        "   1. rules/lint  (sim=0.500)  by human:ada@example.com",
        "      Run make lint. [2J",
        "   2. rules/push  (sim=0.500)  by agent:bot",
        "      Push once.",
        "  From team-b (taken up):",
        "   1. rules/test  (sim=0.500)",
        "      Run the tests.",
    ]

    _answering(monkeypatch, {"results": [], "taken_up_results": taken[1:2]})
    assert shell._cmd_memory_search(_search_args(namespace_scope="taken_up")) == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "  (no hits in n)",
        "  From team-b (taken up):",
    ]


def test_no_flag_sends_no_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the command sends a scope the caller did not choose, which would
    override the deployment's default, or prints a group for an answer with none."""
    sent = _answering(monkeypatch, {"results": []})
    assert shell._cmd_memory_search(_search_args()) == 0
    assert "namespace_scope" not in sent[0]
    assert capsys.readouterr().out == "  (no hits)\n"
    parsed = _parser().parse_args(["memory-search", "--namespace", "n", "--query", "q"])
    assert parsed.namespace_scope is None
    with pytest.raises(SystemExit):
        _parser().parse_args(
            ["memory-search", "--namespace", "n", "--query", "q", "--namespace-scope", "every"]
        )


def test_json_agent_carries_taken_up_results(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the envelope leaves the taken-up hits out, gives them another shape
    than `results`, drops the writer, or has no list for an answer with none."""
    taken = [_taken_up_hit("team-a", "rules/lint", "human:ada@example.com", "Run make lint.")]
    _answering(monkeypatch, {"results": [], "taken_up_results": taken})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["results"] == []
    assert envelope["taken_up_results"] == [
        {
            "memory_key": "rules/lint",
            "content": "Run make lint.",
            "similarity": 0.5,
            "source": "fact",
            "temporal_anchor": "",
            "namespace": "team-a",
            "author": "human:ada@example.com",
        }
    ]
    _answering(monkeypatch, {"results": []})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    assert json.loads(capsys.readouterr().out)["taken_up_results"] == []


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    shell._add_shell_client_parsers(parser.add_subparsers(dest="command"))
    return parser


@pytest.mark.parametrize(
    ("answer", "want"),
    [
        # a refused connection: one line naming the server, no traceback
        (None, "no answer from http://x (ConnectError)"),
        # a proxy's login page on a 200
        ((200, b"<html>sign in</html>"), "did not answer a JSON object"),
        # an error envelope: its code and message, never the raw body (which echoes the query)
        (
            (422, b'{"detail": {"code": "BAD", "message": "no", "echo": "secret query text"}}'),
            "returned HTTP 422 BAD: no",
        ),
    ],
)
def test_memory_search_failures_are_one_line_without_the_body(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: tuple[int, bytes] | None,
    want: str,
) -> None:
    import httpx

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        if answer is None:
            raise httpx.ConnectError("refused")
        return httpx.Response(answer[0], content=answer[1])

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    assert shell._cmd_memory_search(_search_args()) == 1
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and want in err[0]
    assert "secret query text" not in err[0]


@pytest.mark.parametrize(
    ("answer", "line"),
    [
        (None, "  ✗ memory.search: no answer from https://loom.example/base (ConnectError)"),
        (
            (200, b"<html>sign in</html>"),
            "  ✗ memory.search: https://loom.example/base did not answer a JSON object",
        ),
    ],
    ids=["no answer", "no JSON object"],
)
def test_a_memory_search_failure_names_the_server_without_a_credential(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: tuple[int, bytes] | None,
    line: str,
) -> None:
    """Fails when the line of a search that got no answer, or no JSON object, holds the
    query or the fragment of the server's address."""
    import httpx

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        if answer is None:
            raise httpx.ConnectError("refused")
        return httpx.Response(answer[0], content=answer[1])

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    address = "https://loom.example/base?key=word#frag"
    assert shell._cmd_memory_search(_search_args(server_url=address)) == 1
    assert capsys.readouterr().err == line + "\n"


def test_reviewed_only_is_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the flag does not reach the request, when it leaves the body tier to a
    namespace default the filter refuses, or when a search without it sends either field."""
    hit = {"memory_key": "reviewed", "content_excerpt": "checked", "similarity": 0.9}
    sent = _answering(monkeypatch, {"results": [hit]})
    assert shell._cmd_memory_search(_search_args(reviewed_only=True)) == 0
    assert sent[0]["reviewed_only"] is True
    assert sent[0]["bodies"] == "full"
    assert "reviewed" in capsys.readouterr().out
    assert shell._cmd_memory_search(_search_args()) == 0
    assert "reviewed_only" not in sent[1]
    assert "bodies" not in sent[1]


def test_a_date_window_is_sent_as_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `--since` or `--until` does not reach the request as typed, or when a
    search without them sends either field."""
    sent = _answering(monkeypatch, {"results": []})
    args = _search_args(since="2026-11-02T00:00:00Z", until="2026-11-09T00:00:00+02:00")
    assert shell._cmd_memory_search(args) == 0
    assert (sent[0]["since"], sent[0]["until"]) == (
        "2026-11-02T00:00:00Z",
        "2026-11-09T00:00:00+02:00",
    )
    assert shell._cmd_memory_search(_search_args(since="2026-11-02T00:00:00Z")) == 0
    assert "until" not in sent[1]
    assert shell._cmd_memory_search(_search_args()) == 0
    assert "since" not in sent[2] and "until" not in sent[2]
    parsed = _parser().parse_args([*_SEARCH, "--since", "2026-11-02T00:00:00Z", "--until", "x"])
    assert (parsed.since, parsed.until) == ("2026-11-02T00:00:00Z", "x")


@pytest.mark.parametrize(
    ("flags", "ignored", "error"),
    [
        ({"since": "2026-11-02T00:00:00Z"}, ["since"], "--since"),
        (
            {"since": "2026-11-02T00:00:00Z", "until": "2026-11-09T00:00:00Z"},
            ["since", "until"],
            "--since and --until",
        ),
        ({"reviewed_only": True, "until": "2026-11-09T00:00:00Z"}, ["until"], "--until"),
    ],
)
def test_an_ignored_date_window_prints_no_hit_and_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: dict[str, Any],
    ignored: list[str],
    error: str,
) -> None:
    """A server that does not know `since` or `until` answers unfiltered hits and names
    them in `ignored_args`. Fails when the command prints a hit or exits 0, or names a
    flag the server applied."""
    hit = {"memory_key": "undated", "content_excerpt": "from any time", "similarity": 0.9}
    _answering(monkeypatch, {"results": [hit], "ignored_args": ignored})
    assert shell._cmd_memory_search(_search_args(**flags)) == 1
    printed = capsys.readouterr()
    assert printed.err.strip() == f"this server did not apply {error}"
    assert printed.out == ""


def test_an_entity_type_is_sent_and_its_type_check_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--entity-type` does not reach the request, when a search without it sends
    the field, or when the text or the agent envelope leaves out what `type_check` says."""
    check = {"ranked_only": ["team-a"], "skipped": ["team-b"], "partial": True}
    hit = {"memory_key": "acct", "content_excerpt": "acme renews in May", "similarity": 0.9}
    sent = _answering(monkeypatch, {"results": [hit], "type_check": check})
    assert shell._cmd_memory_search(_search_args(entity_type="account")) == 0
    assert sent[0]["entity_type"] == "account"
    out = capsys.readouterr().out
    assert "  account is not an accepted entity type in team-b; not searched\n" in out
    assert "  account checked on the ranked hits alone in team-a, so fewer hits may show\n" in out
    assert "Some hits could not be type-checked and were left out." in out
    assert shell._cmd_memory_search(_search_args(entity_type="account", json_agent=True)) == 0
    assert json.loads(capsys.readouterr().out)["type_check"] == check
    assert shell._cmd_memory_search(_search_args()) == 0
    assert "entity_type" not in sent[2]
    parsed = _parser().parse_args([*_SEARCH, "--entity-type", "account"])
    assert parsed.entity_type == "account"


# The commands the refusals below name, as `loom memory-search` prints them.
_ON = "--org o --server http://x --namespace n"
_TYPES = type_tree.build(
    [
        TypeEntry("account", "accepted"),
        TypeEntry("invoice", "accepted"),
        TypeEntry("vendor", "pending"),
    ]
)


@pytest.mark.parametrize(
    ("types", "spelling", "line"),
    [
        (
            _TYPES,
            "acount",
            "No entity type acount in 'n'. Accepted types: account, invoice; `loom ontology "
            f"list --kind entity_type {_ON}` lists them all.",
        ),
        (
            type_tree.EMPTY,
            "acount",
            "'n' has no accepted entity types; an admin adds them with `loom ontology set NAME "
            f"--kind entity_type {_ON} --apply`.",
        ),
        (
            _TYPES,
            "vendor",
            "vendor is pending in 'n'; an admin accepts it with `loom ontology accept vendor "
            f"--kind entity_type {_ON} --apply` before it can filter. Accepted types: account, "
            f"invoice; `loom ontology list --kind entity_type {_ON}` lists them all.",
        ),
    ],
)
def test_an_entity_type_refusal_names_the_loom_ontology_commands(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    types: type_tree.TypeTree,
    spelling: str,
    line: str,
) -> None:
    """Fails when an `--entity-type` that names no accepted type prints the ops the
    server's text names in place of the CLI's commands, or drops the rest of that text:
    the accepted types that fix a typo, and who accepts or adds a type."""
    import httpx

    with pytest.raises(ValidationError) as refused:
        type_filter.resolve(types, "n", spelling)

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        return httpx.Response(422, json={"detail": refused.value.to_detail()})

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    assert shell._cmd_memory_search(_search_args(entity_type=spelling)) == 1
    printed = capsys.readouterr()
    assert printed.err == f"  ✗ memory.search: {line}\n"
    assert printed.out == ""


def test_an_ignored_entity_type_prints_no_hit_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A server that does not know `entity_type` answers hits of every type and names it in
    `ignored_args`. Fails when the command prints one of them or exits 0."""
    hit = {"memory_key": "untyped", "content_excerpt": "of any type", "similarity": 0.9}
    _answering(monkeypatch, {"results": [hit], "ignored_args": ["entity_type"]})
    assert shell._cmd_memory_search(_search_args(entity_type="account")) == 1
    printed = capsys.readouterr()
    assert printed.err.strip() == "this server did not apply --entity-type"
    assert printed.out == ""


@pytest.mark.parametrize(
    "left_out",
    [
        {},
        {"degraded": ["rerank: input_order_kept (ReadTimeout)"], "namespaces_skipped": ["team-c"]},
    ],
)
@pytest.mark.parametrize("json_agent", [False, True])
def test_an_ignored_reviewed_only_prints_no_hit_and_exits_1(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    json_agent: bool,
    left_out: dict[str, Any],
) -> None:
    """A server that does not know the field answers unfiltered hits and names the field
    in `ignored_args`. Fails when the command prints one of them or exits 0, or prints
    what else the unfiltered answer left out."""
    hit = {"memory_key": "unreviewed", "content_excerpt": "nobody checked", "similarity": 0.9}
    _answering(monkeypatch, {"results": [hit], "ignored_args": ["reviewed_only"], **left_out})
    args = _search_args(reviewed_only=True, json_agent=json_agent)
    assert shell._cmd_memory_search(args) == 1
    printed = capsys.readouterr()
    assert printed.err.strip() == "this server did not apply --reviewed-only"
    assert "unreviewed" not in printed.out and "nobody checked" not in printed.out
    assert "team-c" not in printed.out and "input_order_kept" not in printed.out
    if json_agent:
        envelope = json.loads(printed.out)
        assert envelope["error"] == "this server did not apply --reviewed-only"
        assert envelope["results"] == []
    else:
        assert printed.out == ""


def _disputed_hit() -> dict[str, Any]:
    """A definition hit as `memory.search` serves it with another claim of its name."""
    return {
        "memory_key": "definition/a",
        "content_excerpt": "thirty days",
        "similarity": 0.9,
        "use_guidance": {
            "next_step": "clarify_dispute",
            "dispute": "unresolved",
            "definition_dispute": {
                "state": "suspected",
                "names": ["active user"],
                "applies_to": {},
                "others": [
                    {
                        "memory_key": "definition/b",
                        "memory_id": "m-2",
                        "version": 3,
                        "content_sha256": "b" * 64,
                        "actor": "agent:b",
                        "term": "Active User",
                        "applies_to": {},
                        "body": "ninety\ndays\x1b[2J " + "x" * 300,
                    },
                    {
                        "memory_key": "definition/c",
                        "memory_id": "m-3",
                        "version": 1,
                        "content_sha256": "c" * 64,
                        "actor": "",
                        "term": "active user",
                        "applies_to": {},
                        "body": None,
                    },
                ],
                "incomplete": False,
            },
        },
    }


def test_the_human_output_prints_the_dispute_items(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a disputed definition is printed alone, when another claim is printed
    without its writer or the lead, when its body spans lines, passes 160 characters,
    is cut with no mark of the cut or carries a control character to the terminal, or
    when the read that lists every claim is named on no item or on more than the first."""
    lead = (
        'DISPUTED with definition/a (name "active%20user"): none is preferred, so show '
        "both or ask which applies."
    )
    _answering(monkeypatch, {"results": [_disputed_hit()]})
    assert shell._cmd_memory_search(_search_args()) == 0
    body = ("ninety days [2J " + "x" * 300)[:159] + "…"
    assert capsys.readouterr().out.splitlines() == [
        "  1 hit(s) for 'secret query text':",
        "   1. definition/a  (sim=0.900)",
        "      thirty days",
        f"      - [definition/b by=agent:b] {lead} {body}"
        " (every claim: memory.definitions.disputes)",
        f"      - [definition/c by=unknown] {lead} (text not shown)",
    ]
    # A claim that is itself a hit is printed once: its excerpt starts with the lead.
    other = {"memory_key": "definition/b", "content_excerpt": "ninety days", "similarity": 0.8}
    _answering(monkeypatch, {"results": [_disputed_hit(), other]})
    assert shell._cmd_memory_search(_search_args()) == 0
    printed = capsys.readouterr().out.splitlines()
    assert printed[3:] == [
        f"      - [definition/c by=unknown] {lead} (text not shown)"
        " (every claim: memory.definitions.disputes)",
        "   2. definition/b  (sim=0.800)",
        f"      {lead} ninety days",
    ]
    # The lead of a hit's own excerpt quotes stored text: a control character in it is a space.
    hit = _disputed_hit()
    hit["use_guidance"]["definition_dispute"]["names"] = ["active\x07user"]
    _answering(monkeypatch, {"results": [hit, other]})
    assert shell._cmd_memory_search(_search_args()) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        '      DISPUTED with definition/a (name "active user"): none is preferred, so show '
        "both or ask which applies. ninety days"
    )


@pytest.mark.parametrize(("chars", "printed"), [(160, "n" * 160), (161, "n" * 159 + "…")])
def test_the_human_output_cuts_a_claims_body_past_160_characters(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], chars: int, printed: str
) -> None:
    """Fails when a claim's body that is exactly as long as an excerpt may be is cut, or
    one a character longer is printed whole or cut with no mark."""
    hit = _disputed_hit()
    hit["use_guidance"]["definition_dispute"]["others"][0]["body"] = "n" * chars
    _answering(monkeypatch, {"results": [hit]})
    assert shell._cmd_memory_search(_search_args()) == 0
    assert capsys.readouterr().out.splitlines()[3] == (
        '      - [definition/b by=agent:b] DISPUTED with definition/a (name "active%20user"): '
        f"none is preferred, so show both or ask which applies. {printed}"
        " (every claim: memory.definitions.disputes)"
    )


def test_the_human_output_says_when_a_dispute_may_not_show_every_definition(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an incomplete dispute object prints its listed definitions and
    nothing says that it may not show them all, when the note is printed more than
    once for the definitions that share a key or anywhere but after the last of them
    printed, when it is printed and no line names the read that lists every claim, and
    when a complete dispute prints it."""
    note = " (disputed: the definitions of this name may not all be shown in full)"

    def printed(results: list[dict[str, Any]]) -> list[str]:
        _answering(monkeypatch, {"results": results})
        assert shell._cmd_memory_search(_search_args()) == 0
        return capsys.readouterr().out.splitlines()

    def cut_hit() -> dict[str, Any]:
        hit = _disputed_hit()
        hit["use_guidance"]["definition_dispute"]["incomplete"] = True
        return hit

    whole = printed([_disputed_hit()])
    assert note not in "\n".join(whole)
    # The last item is the name's last printed definition.
    assert printed([cut_hit()]) == [*whole[:-1], whole[-1] + note]
    # A claim that is a hit after the definition is the last printed one.
    other = {"memory_key": "definition/b", "content_excerpt": "ninety days", "similarity": 0.8}
    whole = printed([_disputed_hit(), other])
    assert whole[-1].endswith(" ninety days")
    assert printed([cut_hit(), other]) == [*whole[:-1], whole[-1] + note]
    # Every listed definition is a hit: no item is printed, so the last hit's excerpt
    # ends with the read no line named yet, then the note.
    third = {"memory_key": "definition/c", "content_excerpt": "sixty days", "similarity": 0.7}
    whole = printed([_disputed_hit(), other, third])
    read = " (every claim: memory.definitions.disputes)"
    assert read not in "\n".join(whole) and whole[-1].endswith(" sixty days")
    assert printed([cut_hit(), other, third]) == [*whole[:-1], whole[-1] + read + note]


def test_json_agent_carries_use_guidance(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the envelope drops a hit's use guidance or changes it, or adds the
    key to a hit that was served none."""
    hit = _disputed_hit()
    plain = {"memory_key": "mine", "content_excerpt": "my note", "similarity": 0.5}
    _answering(monkeypatch, {"results": [hit, plain]})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    first, second = json.loads(capsys.readouterr().out)["results"]
    assert first["use_guidance"] == hit["use_guidance"]
    assert "use_guidance" not in second


# A PR the memory names as unfinished, merged since: the memory is out of date.
_MERGED = {
    "ref": "#4127",
    "kind": "pr",
    "state": "merged",
    "at": "2026-12-09T10:00:00Z",
    "cue": "in_progress",
    "writer": "human:ada@example.com",
}


def test_the_human_output_labels_undecided_and_out_of_date_hits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an undecided or out-of-date hit prints as a plain rule: without its
    label opening its excerpt's line, so the cut at 160 characters can drop it, or
    without the legend line that opens its section; when a hit with no label gets one;
    or when the taken-up legend does not say that `by` names whose session saved a line."""
    from server.memory.domain.served_label import (
        OUT_OF_DATE_PART,
        RULE_PART,
        SAID_PART,
        UNDECIDED_PART,
        WRITER_CLAUSE,
    )

    floated = "Use tabs. " + "x" * 200
    home = [
        {
            "memory_key": "pref/tabs",
            "content_excerpt": floated,
            "similarity": 0.9,
            "stage": "undecided",
            "said_by": "assistant",
        },
        {
            "memory_key": "todo/merge",
            "content_excerpt": "Finish #4127.",
            "similarity": 0.8,
            "event": _MERGED,
        },
        {"memory_key": "mine", "content_excerpt": "my note", "similarity": 0.7, "stage": "decided"},
    ]
    taken = {
        **_taken_up_hit("team-a", "rules/lint", "human:ada@example.com", "Lint first."),
        "stage": "undecided",
        "said_by": "assistant",
    }
    _answering(monkeypatch, {"results": home, "taken_up_results": [taken]})
    assert shell._cmd_memory_search(_search_args(namespace_scope="taken_up")) == 0
    assert capsys.readouterr().out.splitlines() == [
        "  3 hit(s) for 'secret query text':",
        f"  {UNDECIDED_PART}; {SAID_PART}; {RULE_PART}; {OUT_OF_DATE_PART}.",
        "   1. pref/tabs  (sim=0.900)",
        f"      (undecided, said=assistant) {floated[:160]}",
        "   2. todo/merge  (sim=0.800)",
        "      (out of date: PR #4127 merged 2026-12-09) Finish #4127.",
        "   3. mine  (sim=0.700)",
        "      my note",
        f"  {UNDECIDED_PART}; {SAID_PART}{WRITER_CLAUSE}; {RULE_PART}.",
        "  From team-a (taken up):",
        "   1. rules/lint  (sim=0.500)  by human:ada@example.com",
        "      (undecided, said=assistant) Lint first.",
    ]


def test_json_agent_carries_the_stage_of_an_undecided_hit_and_the_event_of_an_out_of_date_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the envelope drops an undecided hit's stage or speaker, or an out-of-date
    hit's event (its PR, day and writer), on a home or a taken-up hit, or when it adds
    them to a decided hit, as the MCP result keeps them only on an undecided one."""
    undecided = {
        "memory_key": "pref/tabs",
        "content_excerpt": "Use tabs.",
        "similarity": 0.9,
        "stage": "undecided",
        "said_by": "assistant",
    }
    decided = {**undecided, "memory_key": "pref/spaces", "stage": "decided", "said_by": "user"}
    stale = {"memory_key": "todo/merge", "content_excerpt": "Finish #4127.", "event": _MERGED}
    taken = {**_taken_up_hit("team-a", "rules/lint", "", "Lint first."), "stage": "undecided"}
    _answering(monkeypatch, {"results": [undecided, decided, stale], "taken_up_results": [taken]})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    envelope = json.loads(capsys.readouterr().out)
    first, second, third = envelope["results"]
    assert (first["stage"], first["said_by"]) == ("undecided", "assistant")
    assert "stage" not in second and "said_by" not in second and "event" not in second
    assert third["event"] == _MERGED and "stage" not in third
    [taken_up] = envelope["taken_up_results"]
    assert (taken_up["stage"], taken_up["said_by"]) == ("undecided", "")


def _bearers(monkeypatch: pytest.MonkeyPatch, accepts: str, hit: dict[str, Any]) -> list[str]:
    """`memory.search` answers `hit` to the bearer `accepts` and 401 to any other; the
    `Authorization` header of each request."""
    import httpx

    seen: list[str] = []

    async def _post(self: Any, url: str, json: dict[str, Any], headers: Any) -> httpx.Response:
        seen.append(headers.get("Authorization", ""))
        if seen[-1] != f"Bearer {accepts}":
            refusal = {"detail": {"code": "AUTH_INVALID", "message": "expired"}}
            return httpx.Response(401, json=refusal)
        return httpx.Response(200, json={"results": [hit]})

    monkeypatch.setattr(httpx.AsyncClient, "post", _post)
    return seen


def test_a_sessions_401_is_refreshed_and_the_hits_print(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a search signed by a `loom login` session whose access token expired
    ends with the 401, or is sent more than once after the refresh."""
    stale = _jwt({"org": "acme"})
    sign_in(empty_home(monkeypatch, tmp_path), default=("http://x", stale))
    asked = refreshes(monkeypatch, "T2")
    hit = {"memory_key": "kept", "content_excerpt": "found", "similarity": 0.9}
    seen = _bearers(monkeypatch, "T2", hit)
    assert shell._cmd_memory_search(_search_args(server_url=None, token=None, org="")) == 0
    assert "kept" in capsys.readouterr().out
    assert seen == [f"Bearer {stale}", "Bearer T2"] and len(asked) == 1


def test_a_padded_session_token_is_sent_stripped_and_its_401_is_refreshed(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a search signed by a `loom login` session sends the white space the
    credentials file holds at the ends of the token, or names the header's text to the
    refresh after a 401: the SDK compares the refused token with the stored text."""
    stored = " sk-madeup-key\n"
    sign_in(empty_home(monkeypatch, tmp_path), default=("http://x", stored))
    asked = refreshes(monkeypatch, "T2")
    hit = {"memory_key": "kept", "content_excerpt": "found", "similarity": 0.9}
    seen = _bearers(monkeypatch, "T2", hit)
    assert shell._cmd_memory_search(_search_args(server_url=None, token=None)) == 0
    assert "kept" in capsys.readouterr().out
    assert seen == ["Bearer sk-madeup-key", "Bearer T2"]
    assert asked == [{"profile": "default", "refused": stored, "server": "http://x"}]


def test_a_session_token_of_white_space_only_searches_as_one_that_found_no_token(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a search whose stored session token is only white space puts a bearer
    on the request, takes the config file's token or the saved one in its place, or asks
    a refresh after the 401."""
    home = empty_home(monkeypatch, tmp_path)
    sign_in(home, default=("http://x", " \n "))
    (home / ".loom" / "config.json").write_text(json.dumps({"token": "cfg.tok"}))
    (home / ".loom" / "token").write_text("file.tok\n")
    asked = refreshes(monkeypatch, "T2")
    seen = _bearers(monkeypatch, "T2", {})
    assert shell._cmd_memory_search(_search_args(server_url=None, token=None)) == 1
    assert capsys.readouterr().err.splitlines() == [
        "  ✗ memory.search returned HTTP 401 AUTH_INVALID: expired",
        "not signed in; run `loom login --server http://x`",
    ]
    assert seen == [""] and asked == []


def test_a_tokenless_401_says_to_sign_in(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_home(monkeypatch, tmp_path)
    seen = _bearers(monkeypatch, "T2", {})
    assert shell._cmd_memory_search(_search_args(token=None)) == 1
    assert capsys.readouterr().err.splitlines() == [
        "  ✗ memory.search returned HTTP 401 AUTH_INVALID: expired",
        "not signed in; run `loom login --server http://x`",
    ]
    # A refused token is the server's line alone, and is not sent again.
    assert shell._cmd_memory_search(_search_args(token="minted")) == 1
    assert len(capsys.readouterr().err.splitlines()) == 1
    assert seen == ["", "Bearer minted"]


_SEARCH = ["memory-search", "--namespace", "n", "--query", "q"]
_PLAIN = {"memory_key": "mine", "content_excerpt": "my note", "similarity": 0.5}
_PASS_A_NAMESPACE = "  Pass a namespace above as --namespace to search it."


def test_the_three_flags_reach_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `--tag`, `--type` or `--explain` does not parse, does not reach the
    request under the op's field name, makes a body `memory.search` refuses, or when a
    search without them sends one of the three keys."""
    from server.memory.api.models_search import MemorySearchInput

    flags = ["--tag", "a", "--tag", "b", "--type", "decision", "--explain"]
    parsed = _parser().parse_args([*_SEARCH, *flags])
    assert (parsed.tags, parsed.memory_type, parsed.explain) == (["a", "b"], "decision", True)
    plain = _parser().parse_args(_SEARCH)
    assert (plain.tags, plain.memory_type, plain.explain) == (None, None, False)

    sent = _answering(monkeypatch, {"results": []})
    args = _search_args(tags=["a", "b"], memory_type="decision", explain=True)
    assert shell._cmd_memory_search(args) == 0
    assert sent[0]["tags"] == ["a", "b"]
    assert (sent[0]["memory_type"], sent[0]["explain"]) == ("decision", True)
    MemorySearchInput.model_validate(sent[0])
    assert shell._cmd_memory_search(_search_args()) == 0
    assert not {"tags", "memory_type", "explain"} & set(sent[1])


def test_skipped_namespaces_print_one_line_each_after_the_hits(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a namespace the search did not read is not named after the taken-up
    section, when a control character in a name reaches the terminal, when more than 20
    names print, or when an entry that is no string, or a value that is no list, prints."""
    taken = [_taken_up_hit("team-a", "rules/lint", "", "Run make lint.")]
    skipped = ["team-c", "team\x1b[2J-d"]
    _answering(
        monkeypatch, {"results": [], "taken_up_results": taken, "namespaces_skipped": skipped}
    )
    assert shell._cmd_memory_search(_search_args(namespace_scope="taken_up")) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines()[-5:] == [
        "   1. rules/lint  (sim=0.500)",
        "      Run make lint.",
        "  Not searched: team-c",
        "  Not searched: team [2J-d",
        _PASS_A_NAMESPACE,
    ]
    assert printed.err == ""

    names = [f"team-{i}" for i in range(23)]
    _answering(
        monkeypatch, {"results": [_PLAIN], "namespaces_skipped": [*names[:5], 7, *names[5:]]}
    )
    assert shell._cmd_memory_search(_search_args()) == 0
    assert capsys.readouterr().out.splitlines()[3:] == [
        *[f"  Not searched: {name}" for name in names[:20]],
        "  and 3 more",
        _PASS_A_NAMESPACE,
    ]

    _answering(monkeypatch, {"results": [], "namespaces_skipped": "team-c"})
    assert shell._cmd_memory_search(_search_args()) == 0
    assert capsys.readouterr().out == "  (no hits)\n"


def test_skipped_namespaces_print_when_nothing_matched(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an answer with no hit returns before it names the namespaces that were
    not read: "nothing matches there" and "it was not read" would print alike."""
    _answering(monkeypatch, {"results": [], "namespaces_skipped": ["team-c"]})
    assert shell._cmd_memory_search(_search_args(namespace_scope="taken_up")) == 0
    assert capsys.readouterr().out.splitlines() == [
        "  (no hits)",
        "  Not searched: team-c",
        _PASS_A_NAMESPACE,
    ]


_NEAREST = ": the hits below are the nearest memories, not matches."
_LOW = "top similarity 0.12 is below 0.30"


@pytest.mark.parametrize(
    ("results", "reason", "first"),
    [
        ([_PLAIN], _LOW, f"  No confident match ({_LOW}){_NEAREST}"),
        ([], _LOW, f"  No confident match ({_LOW})."),
        ([_PLAIN], "", f"  No confident match{_NEAREST}"),
        ([], "", "  No confident match."),
        # cut at 200 characters, on one line
        ([], "x" * 150 + "\n" + "y" * 149, f"  No confident match ({'x' * 150} {'y' * 49})."),
    ],
)
def test_an_abstaining_answer_says_so_before_the_hits(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    results: list[dict[str, Any]],
    reason: str,
    first: str,
) -> None:
    """Fails when the hits of an abstaining answer print as matches: without the line
    before them, with a reason that spans lines or passes 200 characters, with an empty
    parenthesis, or when an answer that does not abstain prints the line."""
    answer = {"results": results, "abstain": True, "abstain_reason": reason}
    _answering(monkeypatch, answer)
    assert shell._cmd_memory_search(_search_args()) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == first
    assert out[1] == ("  1 hit(s) for 'secret query text':" if results else "  (no hits)")
    _answering(monkeypatch, {**answer, "abstain": False})
    assert shell._cmd_memory_search(_search_args()) == 0
    assert "No confident match" not in capsys.readouterr().out


def test_notes_go_to_standard_error_after_the_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a field the server did not apply or a degraded entry is not printed,
    is printed among the hits, changes the exit code, differs from the wording the SDK's
    commands print (`loom.cli_output.notes`), carries a control character as it was
    sent, or when an entry that is not text is left out."""
    from loom.cli_output import notes

    answer = {
        "results": [_PLAIN],
        "degraded": ["rerank: input_order_kept (ReadTimeout)", "graph: skipped (Timeout)"],
        "ignored_args": ["tagz", "explain_all"],
        "did_you_mean": {"tagz": "tags"},
    }
    _answering(monkeypatch, answer)
    assert shell._cmd_memory_search(_search_args()) == 0
    printed = capsys.readouterr()
    lines = [
        "not applied by the server: tagz (did you mean tags?), explain_all",
        "degraded: rerank: input_order_kept (ReadTimeout)",
        "degraded: graph: skipped (Timeout)",
    ]
    assert printed.err.splitlines() == lines == notes(answer)
    assert "not applied" not in printed.out and "degraded" not in printed.out
    assert printed.out.splitlines()[-1] == "      my note"

    hostile = {"results": [], "degraded": ["rerank:\x1b[2J kept", 7]}
    _answering(monkeypatch, hostile)
    assert shell._cmd_memory_search(_search_args()) == 0
    lines = ["degraded: rerank:\\x1b[2J kept", "degraded: 7"]
    assert capsys.readouterr().err.splitlines() == lines == notes(hostile)


def test_explain_prints_why_under_each_hit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--explain` prints no reason under a hit that has one, prints it
    anywhere but as the hit's last line, prints a line for a hit with nothing to
    explain, words it otherwise than `loom_search` does, or when a search without the
    flag prints one."""
    disputed = _disputed_hit()
    disputed["use_guidance"]["definition_dispute"]["incomplete"] = True
    disputed |= {
        "explanation": "key_match",
        "score_components": {"rerank_delta": 3, "date_proximity_boost": 0.12},
    }
    taken = {
        **_taken_up_hit("team-a", "rules/lint", "", "Lint first."),
        "score_components": {"foreign": 1.0},
    }
    answer = {"results": [disputed, _PLAIN], "taken_up_results": [taken]}
    sent = _answering(monkeypatch, answer)
    assert shell._cmd_memory_search(_search_args(explain=True)) == 0
    assert sent[0]["explain"] is True
    out = capsys.readouterr().out.splitlines()
    # under a disputed definition: after its items and the note that ends the last of them
    assert out[4].startswith("      - [definition/c by=unknown] ")
    assert out[4].endswith(" (disputed: the definitions of this name may not all be shown in full)")
    assert out[5:] == [
        "      why: key_match, reranked+3, date+0.12",
        "   2. mine  (sim=0.500)",
        "      my note",
        "  From team-a (taken up):",
        "   1. rules/lint  (sim=0.500)",
        "      Lint first.",
        "      why: foreign+1.00",
    ]
    assert shell._cmd_memory_search(_search_args()) == 0
    assert "explain" not in sent[1]
    plain = capsys.readouterr().out.splitlines()
    assert plain == [line for line in out if "why:" not in line]


def test_json_agent_carries_what_the_answer_left_out(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the envelope drops what the answer says it skipped, could not answer
    with confidence, fell back on or did not apply, prints a note on standard error
    beside it, changes for an answer with none of them, or, under `--explain`, gives a
    hit no `why`."""
    explained = {**_PLAIN, "explanation": "key_match"}
    left_out = {
        "namespaces_skipped": ["team-c"],
        "abstain": True,
        "abstain_code": "below_threshold",
        "abstain_reason": _LOW,
        "degraded": ["rerank: input_order_kept (ReadTimeout)"],
        "ignored_args": ["tagz"],
    }
    answer = {"results": [explained], **left_out, "did_you_mean": {"tagz": "tags"}}
    _answering(monkeypatch, answer)
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    printed = capsys.readouterr()
    envelope = json.loads(printed.out)
    five = ["command", "query", "namespace", "results", "taken_up_results"]
    assert list(envelope) == [*five, *left_out]
    assert {name: envelope[name] for name in left_out} == left_out
    assert "why" not in envelope["results"][0]
    assert printed.err == ""

    # An answer that left nothing out prints the five keys, byte for byte.
    nothing = {"abstain": False, "abstain_reason": "", "degraded": [], "namespaces_skipped": []}
    _answering(monkeypatch, {"results": [_PLAIN], **nothing})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    hit = {
        "memory_key": "mine",
        "content": "my note",
        "similarity": 0.5,
        "source": "fact",
        "temporal_anchor": "",
        "namespace": "",
    }
    plain = {
        "command": "search",
        "query": "secret query text",
        "namespace": "n",
        "results": [hit],
        "taken_up_results": [],
    }
    assert capsys.readouterr().out == json.dumps(plain, indent=2) + "\n"

    taken = {
        **_taken_up_hit("team-a", "rules/lint", "", "Lint first."),
        "score_components": {"foreign": 1.0},
    }
    _answering(monkeypatch, {"results": [explained, _PLAIN], "taken_up_results": [taken]})
    assert shell._cmd_memory_search(_search_args(json_agent=True, explain=True)) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["results"][0]["why"] == "key_match"
    assert "why" not in envelope["results"][1]
    assert envelope["taken_up_results"][0]["why"] == "foreign+1.00"


def _code_hit(key: str, state: str, commit: str = "", **more: Any) -> dict[str, Any]:
    """A hit linked to code in `state`, as `memory.search` serves it."""
    return {**_PLAIN, "memory_key": key, "code_state": state, "code_changed_since": commit, **more}


_CHANGED = " (its code changed since it was written, commit 4be1c22d0e: check before relying on it)"
_MISSING = " (the code it is about is gone: check before relying on it)"


def test_a_hits_line_ends_with_what_became_of_its_code(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a hit whose code changed, is gone or moved reads like any other, in the
    home, the taken-up or the private block, when the cut of a long excerpt drops the note,
    when a path in it reaches the terminal with a control character, or when a hit whose
    code stands or that names none gets a note."""
    moved = {"path": "b\x1b[2J.py", "symbol": "run", "was_path": "a.py", "was_symbol": "run"}
    answer = {
        "results": [
            _code_hit("changed", "changed", "4be1c22d0e", content_excerpt="x" * 300),
            _code_hit("missing", "missing"),
            _code_hit("fresh", "fresh"),
            _code_hit("moved", "moved", code_moved=[moved]),
            _PLAIN,
        ],
        "taken_up_results": [_code_hit("theirs", "changed", "4be1c22d0e", namespace="team-a")],
        "private_results": [_code_hit("note", "missing", namespace="me")],
    }
    _answering(monkeypatch, answer)
    assert shell._cmd_memory_search(_search_args()) == 0
    out = capsys.readouterr().out.splitlines()
    assert [line for line in out if line.startswith("      ")] == [
        f"      {'x' * 160}{_CHANGED}",
        f"      my note{_MISSING}",
        "      my note",
        "      my note (code moved: `run` is now at b [2J.py)",
        "      my note",
        f"      my note{_CHANGED}",
        f"      my note{_MISSING}",
    ]


def test_json_agent_carries_the_state_of_stale_code_and_the_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when an agent reads a hit whose code changed or is gone, or one kept for a
    branch, as any other, or when a hit whose code stands gains a key."""
    scope = "(branch feat/oauth only)"
    hits = [
        _code_hit("changed", "changed", "4be1c22d0e"),
        _code_hit("missing", "missing"),
        _code_hit("unresolved", "unresolved", "4be1c22d0e", fact_scope_label=scope),
        _code_hit("fresh", "fresh"),
        _code_hit("unlinked", "unlinked", fact_scope_label=""),
    ]
    _answering(monkeypatch, {"results": hits, "private_results": [hits[0]]})
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    envelope = json.loads(capsys.readouterr().out)
    names = ("code_state", "code_changed_since", "fact_scope_label")
    marks = [{n: hit[n] for n in names if n in hit} for hit in envelope["results"]]
    changed = {"code_state": "changed", "code_changed_since": "4be1c22d0e"}
    assert marks == [
        changed,
        {"code_state": "missing", "code_changed_since": ""},
        {**changed, "code_state": "unresolved", "fact_scope_label": scope},
        {},
        {},
    ]
    assert changed.items() <= envelope["private_results"][0].items()


def test_an_answer_with_no_hit_says_where_it_looked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the server's sentence is dropped for `(no hits)`, in the text or in the
    agent envelope, or when an answer without one prints anything but `(no hits)`."""
    searched = "Nothing found. Searched: n and your private notes, nothing else."
    _answering(monkeypatch, {"results": [], "searched": searched})
    assert shell._cmd_memory_search(_search_args()) == 0
    assert capsys.readouterr().out == f"  {searched}\n"
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    assert json.loads(capsys.readouterr().out)["searched"] == searched
    _answering(monkeypatch, {"results": []})
    assert shell._cmd_memory_search(_search_args()) == 0
    assert capsys.readouterr().out == "  (no hits)\n"
    assert shell._cmd_memory_search(_search_args(json_agent=True)) == 0
    assert "searched" not in json.loads(capsys.readouterr().out)


def test_json_prints_the_ops_answer_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `--json` drops or adds a key of the op's answer, prints a note on
    standard error, prints the unfiltered hits of an unapplied `--reviewed-only`, or
    when the parser takes `--json` and `--json-agent` together."""
    answer = {
        "results": [{**_PLAIN, "explanation": "key_match"}],
        "namespaces_skipped": ["team-c"],
        "abstain": True,
        "abstain_reason": _LOW,
        "degraded": ["rerank: input_order_kept (ReadTimeout)"],
        "ignored_args": ["tagz"],
        "coverage": {"namespaces_read": 3},
    }
    sent = _answering(monkeypatch, answer)
    assert shell._cmd_memory_search(_search_args(json=True)) == 0
    printed = capsys.readouterr()
    assert json.loads(printed.out) == answer and printed.err == ""
    # `--explain` asks the server and adds nothing of its own.
    assert shell._cmd_memory_search(_search_args(json=True, explain=True)) == 0
    assert sent[1]["explain"] is True
    assert json.loads(capsys.readouterr().out) == answer

    _answering(monkeypatch, {"results": [_PLAIN], "ignored_args": ["reviewed_only"]})
    assert shell._cmd_memory_search(_search_args(json=True, reviewed_only=True)) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err == "this server did not apply --reviewed-only\n"

    with pytest.raises(SystemExit) as refused:
        _parser().parse_args([*_SEARCH, "--json", "--json-agent"])
    assert refused.value.code == 2
    alone = _parser().parse_args([*_SEARCH, "--json"])
    assert (alone.json, alone.json_agent) == (True, False)
    agent = _parser().parse_args([*_SEARCH, "--json-agent"])
    assert (agent.json, agent.json_agent) == (False, True)
