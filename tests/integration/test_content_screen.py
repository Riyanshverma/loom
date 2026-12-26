"""`content.screen` and the outbound screen's term ops against a live server: an org admin's
term flags a viewer's text for a group as a `term` span that never names the term, the
caller alone is never screened, a detector redacts by default and blocks once the admin
sets it to, and the list shows the term with its author, through the op and through
`loom guardrails screen-terms list`. A list past a lowered `outbound_screen_terms_max`
refuses every screen with a retryable 503 and a Health problem. Another org's caller is
answered as for an org nobody registered and never reads or changes this org's terms; a
namespace's admin or viewer is refused the term ops. The role cases need a server that
enforces auth."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import overrides_adopted_sync, wait_until
from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]
ORG = unique_org("screen")
OTHER_ORG = unique_org("screen-other")
LIMIT_ORG = unique_org("screen-limit")
GROUP = "group:acme-readers"
Mint = Callable[..., str]


@pytest.fixture
def tokens(mint_test_token: Mint) -> dict[str, str]:
    def mint(org: str, namespaces: list[str], role: str, subject: str) -> str:
        return mint_test_token(org=org, namespaces=namespaces, roles=[role], subject=subject)

    return {
        "org_admin": mint(ORG, ["*"], "org_admin", "screen-admin@example.com"),
        "other_org": mint(OTHER_ORG, ["*"], "org_admin", "other-admin@example.com"),
        "other_viewer": mint(OTHER_ORG, ["team"], "viewer", "other-viewer@example.com"),
        "ns_admin": mint(ORG, ["team"], "admin", "ns-admin@example.com"),
        "viewer": mint(ORG, ["team"], "viewer", "viewer@example.com"),
    }


def _post(base_url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base_url}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60.0,
    )


def _term() -> str:
    return f"Project {uuid.uuid4().hex[:8]}"


def _add(base_url: str, token: str, term: str, action: str = "block") -> httpx.Response:
    return _post(
        base_url,
        token,
        "content.screen_terms.set",
        {"org": ORG, "add": [{"term": term, "action": action}]},
    )


def _listed(base_url: str, token: str, contains: str) -> list[dict[str, Any]]:
    r = _post(base_url, token, "content.screen_terms.list", {"org": ORG, "contains": contains})
    assert r.status_code == 200, r.text
    return list(r.json()["terms"])


def _screen(base_url: str, token: str, text: str, destination: str, org: str = ORG) -> Any:
    r = _post(
        base_url,
        token,
        "content.screen",
        {"org": org, "namespace": "team", "text": text, "destination": destination},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _same_refusal(real: httpx.Response, missing: httpx.Response) -> None:
    assert real.status_code == missing.status_code == 403, (real.text, missing.text)
    assert real.json()["detail"]["code"] == missing.json()["detail"]["code"]


def test_a_term_blocks_a_text_for_a_group_and_names_no_term(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    term = _term()
    assert _add(control_plane_url, tokens["org_admin"], term).status_code == 200
    text = f"The plan for {term} is ready."
    out = _screen(control_plane_url, tokens["viewer"], text, GROUP)
    assert out["verdict"] == "block" and out["screened"] is True
    assert out["redacted"] == ""
    assert [s["kind"] for s in out["spans"]] == ["term"]
    assert text[out["spans"][0]["start"] : out["spans"][0]["end"]] == term
    assert term not in str(out)
    # The caller alone: nothing is screened.
    alone = _screen(control_plane_url, tokens["viewer"], text, "")
    assert alone["verdict"] == "pass" and alone["screened"] is False and alone["redacted"] == text
    listed = _listed(control_plane_url, tokens["org_admin"], term)
    assert [(t["term"], t["action"]) for t in listed] == [(term, "block")]
    assert listed[0]["author"]


def test_the_cli_lists_a_term_with_its_author(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """`loom guardrails screen-terms list`, run as a person runs it, prints a term an admin
    set with its id, its action and its author."""
    term = _term()
    assert _add(control_plane_url, tokens["org_admin"], term).status_code == 200
    [listed] = _listed(control_plane_url, tokens["org_admin"], term)
    env = {k: v for k, v in os.environ.items() if k != "LOOM_PROFILE"}
    env |= {
        "LOOM_API_KEY": tokens["org_admin"],
        "LOOM_BASE_URL": control_plane_url,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(ROOT / "sdk" / "python"), os.environ.get("PYTHONPATH")])
        ),
    }
    command = ["guardrails", "screen-terms", "list", "--org", ORG, "--contains", term]
    done = subprocess.run(
        [sys.executable, "-m", "loom", *command],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        cwd=ROOT,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    [row] = [line for line in done.stdout.splitlines() if line.endswith(f"  {term}")]
    assert row.split()[:3] == [listed["term_id"], "block", listed["author"]]


@contextlib.contextmanager
def _setting(base_url: str, mint: Mint, name: str, value: int) -> Iterator[None]:
    """Live setting `name` at `value` on every process of the server while the block runs."""
    operator = mint(org="*", roles=["platform_admin"], subject="screen-operator")

    def sent(**body: Any) -> None:
        r = httpx.post(
            f"{base_url}/v1/admin/settings.set",
            json={"name": name, **body},
            headers={"Authorization": f"Bearer {operator}"},
            timeout=30,
        )
        assert r.status_code == 200, r.text

    sent(value=value)
    overrides_adopted_sync()
    try:
        yield
    finally:
        sent(clear=True)
        overrides_adopted_sync()


def test_a_list_past_a_lowered_limit_refuses_every_screen(
    control_plane_url: str, mint_test_token: Mint
) -> None:
    """A stored list past `outbound_screen_terms_max`, the limit lowered under it, is a
    screen that cannot run: `content.screen` answers 503 `screen_unavailable` with a
    five-second retry, and Health names `outbound_screen_unavailable` (`over_limit`)."""
    admin = mint_test_token(
        org=LIMIT_ORG, namespaces=["*"], roles=["org_admin"], subject="limit-admin@example.com"
    )
    viewer = mint_test_token(
        org=LIMIT_ORG, namespaces=["team"], roles=["viewer"], subject="limit-viewer@example.com"
    )
    terms = [_term(), _term()]
    added = _post(
        control_plane_url,
        admin,
        "content.screen_terms.set",
        {"org": LIMIT_ORG, "add": [{"term": t} for t in terms]},
    )
    assert added.status_code == 200, added.text
    text = f"The plan for {terms[0]} is ready."
    body = {"org": LIMIT_ORG, "namespace": "team", "text": text, "destination": GROUP}
    with _setting(control_plane_url, mint_test_token, "outbound_screen_terms_max", 1):
        r = _post(control_plane_url, viewer, "content.screen", body)
        assert r.status_code == 503, r.text
        assert r.headers["Retry-After"] == "5"
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("BACKEND_UNAVAILABLE", "screen_unavailable")
        assert terms[0] not in r.text

        def named() -> bool:
            # Each process names its own failures: a screen first, on whichever one serves it.
            _post(control_plane_url, viewer, "content.screen", body)
            health = httpx.get(f"{control_plane_url}/v1/health", timeout=30).json()
            return any(
                p["code"] == "outbound_screen_unavailable" and "over_limit" in p["message"]
                for p in health["problems"]
            )

        wait_until(named, max_wait=60, interval=1, description="Health to name the screen")
    out = _screen(control_plane_url, viewer, text, GROUP, org=LIMIT_ORG)
    assert out["verdict"] == "redact" and [s["kind"] for s in out["spans"]] == ["term"]


def _detector(base_url: str, token: str, action: str) -> None:
    r = _post(
        base_url, token, "content.screen_terms.set", {"org": ORG, "detectors": {"email": action}}
    )
    assert r.status_code == 200, r.text


def test_a_detector_redacts_until_set_to_block(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    text = "Write to ada@example.com today."
    out = _screen(control_plane_url, tokens["viewer"], text, "everyone")
    assert out["verdict"] == "redact" and "ada@example.com" not in out["redacted"]
    assert [s["kind"] for s in out["spans"]] == ["email"]
    _detector(control_plane_url, tokens["org_admin"], "block")
    try:
        out = _screen(control_plane_url, tokens["viewer"], text, "everyone")
        assert out["verdict"] == "block" and out["redacted"] == ""
        assert [s["kind"] for s in out["spans"]] == ["email"]
    finally:
        _detector(control_plane_url, tokens["org_admin"], "redact")
    out = _screen(control_plane_url, tokens["viewer"], text, "everyone")
    assert out["verdict"] == "redact"


def test_content_screen_terms_set_out_of_reach_answers_as_missing(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """Another org's admin setting this org's terms gets the answer an org nobody
    registered gets, and nothing is written."""
    term = _term()
    body = {"add": [{"term": term, "action": "block"}]}
    real = _post(
        control_plane_url, tokens["other_org"], "content.screen_terms.set", {"org": ORG, **body}
    )
    missing = _post(
        control_plane_url,
        tokens["other_org"],
        "content.screen_terms.set",
        {"org": unique_org("screen-none"), **body},
    )
    _same_refusal(real, missing)
    assert _listed(control_plane_url, tokens["org_admin"], term) == []


def test_content_screen_terms_list_out_of_reach_answers_as_missing(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """Another org's admin listing this org's terms gets the answer an org nobody
    registered gets, with no term in it."""
    term = _term()
    assert _add(control_plane_url, tokens["org_admin"], term).status_code == 200
    real = _post(control_plane_url, tokens["other_org"], "content.screen_terms.list", {"org": ORG})
    missing = _post(
        control_plane_url,
        tokens["other_org"],
        "content.screen_terms.list",
        {"org": unique_org("screen-none")},
    )
    _same_refusal(real, missing)
    assert term not in real.text


def test_content_screen_out_of_reach_answers_as_missing(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """Another org's viewer naming this org is answered as for an org nobody registered,
    and under its own org this org's terms find nothing."""
    term = _term()
    assert _add(control_plane_url, tokens["org_admin"], term).status_code == 200
    text = f"The plan for {term} is ready."
    body = {"namespace": "team", "text": text, "destination": GROUP}
    real = _post(control_plane_url, tokens["other_viewer"], "content.screen", {"org": ORG, **body})
    missing = _post(
        control_plane_url,
        tokens["other_viewer"],
        "content.screen",
        {"org": unique_org("screen-none"), **body},
    )
    _same_refusal(real, missing)
    theirs = _screen(control_plane_url, tokens["other_viewer"], text, GROUP, org=OTHER_ORG)
    assert theirs["verdict"] == "pass" and theirs["spans"] == []


@pytest.mark.parametrize("who", ["ns_admin", "viewer"])
def test_a_caller_without_the_orgs_admin_is_refused_the_terms(
    control_plane_url: str, tokens: dict[str, str], who: str
) -> None:
    for op, body in (
        ("content.screen_terms.list", {"org": ORG}),
        ("content.screen_terms.set", {"org": ORG, "add": [{"term": _term()}]}),
    ):
        refused = _post(control_plane_url, tokens[who], op, body)
        assert refused.status_code == 403, (op, refused.text)
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
