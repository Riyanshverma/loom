"""`loom facts` (the Python SDK's command): what each command sends, what it prints for a
fact read the other way, and its exit codes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli

from server.core.errors import ValidationError as ServerValidationError
from server.identity.domain import type_tree
from server.identity.domain.type_tree import TypeEntry
from server.memory.app import type_filter
from tests.unit.test_cli_curator import _wired


class _Wire:
    """A server that answers each call with the next body and keeps what it got."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        self.replies = list(replies)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path.removeprefix("/v1/"), json.loads(request.content)))
        return httpx.Response(200, json=self.replies.pop(0))


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    def wire(*replies: dict[str, Any]) -> _Wire:
        return _wired(monkeypatch, tmp_path, _Wire(*replies))

    return wire


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, list[str], str]:
    code = cli.main(["facts", *argv])
    printed = capsys.readouterr()
    return code, printed.out.splitlines(), printed.err


OWNED = {
    "subject": "bob",
    "relation": "owns",
    "object": "acme",
    "co_occur": 5,
    "last_seen": "2026-12-01T10:00:00Z",
    "via_inverse": True,
    "read_from": "owned_by",
    "relation_stored": "own_by",
}
RENTED = {
    "subject": "bob",
    "relation": "rents",
    "object": "flat 4",
    "co_occur": 1,
    "last_seen": "2026-11-02T08:30:00Z",
}


def test_list_prints_a_fact_read_the_other_way_with_the_name_it_is_read_from(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired({"rows": [OWNED, RENTED], "truncated": False})
    code, out, err = _run(capsys, "list", "--namespace", "team", "subject=bob", "limit:=5")
    assert (code, err) == (0, "")
    ((op, body),) = wire.calls
    assert op == "facts.list" and body["namespace"] == "team"
    assert (body["subject"], body["limit"]) == ("bob", 5)
    assert out == [
        "SUBJECT  RELATION                   OBJECT  CO_OCCUR  LAST_SEEN",
        "bob      owns (read from owned_by)  acme    5         2026-12-01 10:00 UTC",
        "bob      rents                      flat 4  1         2026-11-02 08:30 UTC",
    ]
    # The verb as stored is the API's alone.
    assert "own_by" not in "\n".join(out)


def test_json_prints_the_answer_whole(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    answer = {"rows": [OWNED], "truncated": False, "degraded": ["facts.list: ontology_unread"]}
    wired(answer)
    code, out, err = _run(capsys, "list", "--namespace", "team", "--json")
    assert (code, err) == (0, "")
    assert json.loads("\n".join(out)) == answer


def test_an_empty_cell_and_an_empty_answer_print_their_placeholders(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired({"rows": [{**RENTED, "relation": "", "last_seen": None}]}, {"rows": []})
    _, out, _ = _run(capsys, "list", "--namespace", "team")
    assert out[1].split() == ["bob", "-", "flat", "4", "1", "-"]
    assert _run(capsys, "list", "--namespace", "team")[1] == ["No fact matches."]


def test_related_prints_each_neighbour_with_its_role(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired(
        {
            "entity": "acme",
            "related": [
                {"entity": "bob", "co_occur": 5, "role": "subject"},
                {"entity": "globex", "co_occur": 2, "role": "both"},
            ],
        }
    )
    code, out, _ = _run(capsys, "related", "--namespace", "team", "entity=acme")
    assert code == 0 and wire.calls[0][0] == "facts.related"
    assert wire.calls[0][1]["entity"] == "acme"
    assert out == [
        "NEIGHBOR  ROLE     CO_OCCUR",
        "bob       subject  5",
        "globex    both     2",
    ]


def test_traverse_prints_each_edge_as_its_relation_reads(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    node = {"cumulative_weight": 1.0, "via_co_occur": 3}
    wired(
        {
            "seed": "acme",
            "nodes": [
                {**node, "entity": "acme", "hop": 0, "path": ["acme"]},
                {
                    **node,
                    "entity": "bob",
                    "hop": 1,
                    "path": ["acme", "bob"],
                    "via_relation": "owns",
                    "via_direction": "in",
                    "via_inverse": True,
                    "read_from": "owned_by",
                },
                {
                    **node,
                    "entity": "flat 4",
                    "hop": 2,
                    "path": ["acme", "bob", "flat 4"],
                    "via_relation": "rents",
                    "via_direction": "out",
                },
            ],
        }
    )
    code, out, _ = _run(
        capsys, "traverse", "--namespace", "team", "seed_entity=acme", "relations=owns"
    )
    assert code == 0
    assert out == [
        "HOP  SUBJECT  RELATION                   OBJECT  CO_OCCUR",
        "1    bob      owns (read from owned_by)  acme    3",
        "2    bob      rents                      flat 4  3",
    ]


def test_path_prints_its_edges_in_order_and_says_when_there_is_none(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    edge = {"co_occur": 2}
    wired(
        {
            "entity_a": "acme",
            "entity_b": "flat 4",
            "found": True,
            "path": ["acme", "bob", "flat 4"],
            "edges": [
                {
                    **edge,
                    "entity_a": "acme",
                    "entity_b": "bob",
                    "relation": "owned_by",
                    "direction": "out",
                },
                {**edge, "entity_a": "bob", "entity_b": "flat 4"},
            ],
            "hops": 2,
            "truncated": False,
        },
        {
            "entity_a": "acme",
            "entity_b": "x",
            "found": False,
            "path": [],
            "edges": [],
            "hops": 3,
            "truncated": False,
        },
    )
    code, out, _ = _run(capsys, "path", "--namespace", "team", "entity_a=acme", "entity_b=flat 4")
    assert code == 0
    assert out == [
        "SUBJECT  RELATION  OBJECT  CO_OCCUR",
        "acme     owned_by  bob     2",
        "bob      -         flat 4  2",
    ]
    assert _run(capsys, "path", "--namespace", "team", "entity_a=acme", "entity_b=x")[1] == [
        "No path from acme to x was found."
    ]


def test_what_the_server_did_not_apply_is_printed_after_the_text(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wired({"rows": [], "ignored_args": ["subject_type"], "degraded": ["facts.list: x"]})
    code, out, err = _run(capsys, "list", "--namespace", "team", "subject=bob")
    assert code == 0 and out == ["No fact matches."]
    assert err.splitlines() == [
        "not applied by the server: subject_type",
        "degraded: facts.list: x",
    ]


def test_a_list_cut_by_its_type_labels_says_so_and_names_what_narrows_it(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    # Fails when a list the label budget cut reads as whole, or as cut by its limit.
    capped = "facts.list: entity_types_capped (code 158)"
    wire = wired({"rows": [OWNED], "truncated": True, "degraded": [capped]})
    code, _, err = _run(capsys, "list", "--namespace", "team", "subject_type=service")
    assert code == 0 and wire.calls[0][1]["subject_type"] == "service"
    assert err.splitlines() == [
        f"degraded: {capped}",
        "Type labels ran out, so some facts were left out: add subject, object or entity",
    ]


@pytest.mark.parametrize(
    ("command", "field", "line"),
    [
        ("list", "subject=bob", "More facts may exist: raise limit"),
        ("related", "entity=acme", "More neighbours may exist: raise top_k"),
        ("traverse", "seed_entity=acme", "More entities may be reachable: raise max_nodes"),
    ],
)
def test_a_cut_answer_names_the_field_to_raise(
    wired: Any, capsys: pytest.CaptureFixture[str], command: str, field: str, line: str
) -> None:
    wired({"rows": [], "related": [], "nodes": [], "truncated": True})
    code, _, err = _run(capsys, command, "--namespace", "team", field)
    assert code == 0 and err.splitlines() == [line]


def test_a_whole_answer_prints_no_cut_line(wired: Any, capsys: pytest.CaptureFixture[str]) -> None:
    wired({"rows": [OWNED], "truncated": False})
    assert _run(capsys, "list", "--namespace", "team")[2] == ""


def test_a_field_unknown_or_set_twice_is_refused_before_a_request(
    wired: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    wire = wired()
    with pytest.raises(SystemExit) as stop:
        cli.main(["facts", "list", "--namespace", "team", "subjekt=bob"])
    assert stop.value.code == 2
    code, _, err = _run(capsys, "list", "--namespace", "team", "namespace=other")
    assert code == 2 and "namespace is set by a flag and by a field" in err
    assert wire.calls == []


def test_a_refused_call_exits_1_with_the_refusal_on_standard_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Fails when a refusal prints as an empty answer and exits 0.
    refusal = {"code": "AUTH_INSUFFICIENT", "message": "role viewer required"}
    _wired(monkeypatch, tmp_path, lambda _: httpx.Response(403, json={"detail": refusal}))
    code, out, err = _run(capsys, "list", "--namespace", "team")
    assert (code, out) == (1, [])
    assert err == "loom facts: [AUTH_INSUFFICIENT] role viewer required\n"


# The commands the refusals below name, as `loom facts` prints them.
_ON = "--namespace team"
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
            "No entity type acount in 'team'. Accepted types: account, invoice; `loom ontology "
            f"list --kind entity_type {_ON}` lists them all.",
        ),
        (
            type_tree.EMPTY,
            "acount",
            "'team' has no accepted entity types; an admin adds them with `loom ontology set "
            f"NAME --kind entity_type {_ON} --apply`.",
        ),
        (
            _TYPES,
            "vendor",
            "vendor is pending in 'team'; an admin accepts it with `loom ontology accept vendor "
            f"--kind entity_type {_ON} --apply` before it can filter. Accepted types: account, "
            f"invoice; `loom ontology list --kind entity_type {_ON}` lists them all.",
        ),
    ],
)
def test_a_type_refusal_names_the_loom_ontology_commands(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    types: type_tree.TypeTree,
    spelling: str,
    line: str,
) -> None:
    """Fails when a type field that names no accepted entity type prints the ops the
    server's text names in place of the CLI's commands, or drops the rest of that text:
    the accepted types that fix a typo, and who accepts or adds a type."""
    with pytest.raises(ServerValidationError) as refused:
        type_filter.resolve(types, "team", spelling)
    detail = refused.value.to_detail()
    _wired(monkeypatch, tmp_path, lambda _: httpx.Response(422, json={"detail": detail}))
    code, out, err = _run(capsys, "list", "--namespace", "team", f"subject_type={spelling}")
    assert (code, out) == (1, [])
    assert err == f"loom facts list: {line}\n"
