"""The `loom call` lines the repositories and sharing pages print for a repository's
audience grants and a collection's grant to public send what the dashboard posts for the
same change. Each line is a case of tests/fixtures/access_call_bodies.json, and
`cli_fields.build_body` of its tokens is the case's body, which
frontend/src/api/accessCallBodies.test.ts asserts the dashboard's calls post. The server's
answers to both are compared by the ops' own integration tests."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import pytest
from loom import cli_fields

ROOT = Path(__file__).resolve().parents[2]
CASES: dict[str, dict] = json.loads(
    (ROOT / "tests" / "fixtures" / "access_call_bodies.json").read_text()
)
PAGES = ("docs/features/code-index/repositories.md", "docs/features/namespaces-and-sharing.md")
CALL = re.compile(r"^\s*loom call (code\.repo\.set_access|grants\.create) (.+)$", re.M)


def _documented() -> set[tuple[str, tuple[str, ...]]]:
    """(op, tokens) of each `loom call` line of PAGES that sets a repository's audience
    grants or grants a collection to public, its continuation lines joined and a trailing
    `# comment` left out, as the shell reads it."""
    found = set()
    for page in PAGES:
        text = (ROOT / page).read_text().replace("\\\n", " ")
        for op, rest in CALL.findall(text):
            tokens = tuple(shlex.split(rest, comments=True))
            if (
                op == "code.repo.set_access"
                and any(t.startswith("audience_grants") for t in tokens)
            ) or (op == "grants.create" and "subject=public" in tokens):
                found.add((op, tokens))
    return found


def test_each_documented_line_is_a_case() -> None:
    """Fails when a page prints a line for either change that no case holds, or a case
    that no page prints: each documented form is checked against the dashboard's body."""
    cases = {(case["op"], tuple(case["tokens"])) for case in CASES.values()}
    assert _documented() == cases


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_cli_sends_the_body_the_dashboard_posts(name: str) -> None:
    """Fails when `loom call` builds another body from a documented line than the one the
    dashboard posts for the same change: a list field takes one token per entry."""
    case = CASES[name]
    assert cli_fields.build_body(case["op"], case["tokens"]) == case["body"]
