"""A coding plugin's hook writes on a server that labels a write from the reads it derives
from, played by `integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs`
(scenario `labels`) under a person's own agent token.

Under Claude Code the session's MCP connection names the session's run, and the agent
reads a memory of `restricted`, a namespace a teammate who reads `notes` does not, under
it. The working-memory note the Stop hook writes into `notes` cites that run, so it is
stored in the derived shadow of `notes` labelled with `restricted`: the person reads it,
and the teammate does not. The rule the person then saves with `loom: save "<text>"`
declares nothing and cites no run, so it is stored in `notes` unlabelled, and the teammate
reads it.

Codex's hooks cite no run. Into `notes` the working-memory note is stored from its
declarations, unlabelled, and the ledger names its writer a personal agent under the
person rules. Into a namespace whose `label_person_writes` setting is on, the note is
refused 422 `derivation_required` naming that setting; the next prompt's context carries
the `Tell the user once:` line that names the setting and where an admin turns it off, no
hook writes to stderr (the driver fails on any), and the second Stop sends that namespace
no note.

Runs against a real control plane and ClickHouse (LOOM_BASE_URL, LOOM_CH_*) that require
sign-in, with node and git on PATH. Skips under the Postgres authority, whose working-memory
head the ClickHouse read of the stored note does not reach.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, ch_client_from_env, ch_target, unique_org

ROOT = Path(__file__).resolve().parents[2]
DRIVER = ROOT / "integrations/claude-code-plugin/tests/e2e/run-ledger-session.mjs"
NOTES, RESTRICTED, LABELLED = "notes", "restricted", "labelled"
KEY = "release-train"
SETTING = "label_person_writes"
# The rule the person saves as typed at the end of the Claude Code session.
SAID = "Release notes go out with every train"


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60.0,
        trust_env=False,
    )


def _ok(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    out: dict[str, Any] = r.json()
    return out


@pytest.fixture(scope="module")
def world(control_plane_url: str) -> dict[str, str]:
    """An org whose person holds `notes` and `labelled` as a writer and `restricted` as a
    viewer, a teammate who reads `notes` and `labelled` alone, a memory in `restricted`,
    `label_person_writes` on for `labelled`, the person's own agent token and the
    teammate's sign-in."""
    from server.auth.jwt import mint_token

    if not shutil.which("node") or not shutil.which("git"):
        pytest.skip("the plugin session needs node and git on PATH")
    ch_target()  # skips without LOOM_CH_HOST
    if not auth_on_sync(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    health = httpx.get(f"{control_plane_url}/health", timeout=30.0, trust_env=False).json()
    if health.get("storage_authority") == "postgres":
        pytest.skip("the stored note is read from ClickHouse")
    url, org, tag = control_plane_url, unique_org("plugin-labels"), uuid.uuid4().hex[:6]
    person, teammate = f"maya-{tag}", f"sam-{tag}"
    # The admin owns each namespace it registers: an owner is the caller or a person of
    # the org.
    owner = "ci-admin"
    admin = mint_token(
        subject=owner,
        org=org,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        ttl_seconds=900,
    )
    for namespace in (NOTES, RESTRICTED, LABELLED):
        register = {"org": org, "namespace": namespace, "owner_email": owner}
        _ok(url, admin, "namespace.register", register)
    turned = _ok(
        url,
        admin,
        "namespace.register",
        {"org": org, "namespace": LABELLED, "owner_email": owner, SETTING: True},
    )
    assert turned[SETTING] is True, turned
    held = (
        (NOTES, person, "writer"),
        (LABELLED, person, "writer"),
        (RESTRICTED, person, "viewer"),
        (NOTES, teammate, "viewer"),
        (LABELLED, teammate, "viewer"),
    )
    for namespace, subject, role in held:
        grant = {"org": org, "namespace": namespace, "subject": subject, "role": role}
        _ok(url, admin, "grants.create", grant)
    acl_change_adopted()
    seed = {"org": org, "namespace": RESTRICTED, "agent": "seed", "memory_key": KEY}
    # `labels: []`: the admin's bot has read nothing, and the seed is from outside Loom.
    seed_value = {"value": "The release train leaves on Thursdays.", "labels": []}
    _ok(url, admin, "memory.set", {**seed, **seed_value})
    # The person signed in, and connects their own agent.
    signed_in = mint_token(
        person,
        org,
        [NOTES, LABELLED, RESTRICTED],
        ["writer"],
        is_service_account=False,
        session_id=f"sign-in-{uuid.uuid4().hex}",
        first_party=True,
        ttl_seconds=900,
    )

    def own_token() -> str:
        body = {
            "name": f"agent-{uuid.uuid4().hex[:8]}",
            "namespaces": [NOTES, LABELLED, RESTRICTED],
        }
        r = _post(url, signed_in, "me/personal_tokens.create", {**body, "ttl_days": 1})
        assert r.status_code == 200, r.text[:500]
        token: str = r.json()["token"]
        return token

    token = wait_until(own_token, max_wait=30.0, description="the person's agent token")
    teammate_token = mint_token(
        teammate,
        org,
        [NOTES, LABELLED],
        ["viewer"],
        is_service_account=False,
        session_id=f"sign-in-{uuid.uuid4().hex}",
        first_party=True,
        ttl_seconds=900,
    )
    return {"url": url, "org": org, "token": token, "teammate": teammate_token}


def _session(
    world: dict[str, str], plugin: str, namespace: str, tmp: Path, said: str = ""
) -> dict[str, Any]:
    """The `labels` session of `plugin`, its hooks writing to `namespace` and, with `said`,
    ending with the person's `loom: save` of it; its report."""
    node = shutil.which("node")
    assert node
    report = tmp / "report.json"
    env = {"PATH": os.environ["PATH"], "LOOM_API_KEY": world["token"]}
    if "SystemRoot" in os.environ:
        env["SystemRoot"] = os.environ["SystemRoot"]
    args = ["--plugin", plugin, "--server", world["url"], "--org", world["org"]]
    args += ["--namespace", namespace, "--scenario", "labels", "--report", str(report)]
    args += ["--readns", RESTRICTED, "--readkey", KEY]
    if said:
        args += ["--said", said]
    done = subprocess.run(
        [node, str(DRIVER), *args], env=env, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-4000:]
    out: dict[str, Any] = json.loads(report.read_text())
    return out


def _notes(session: dict[str, Any]) -> list[dict[str, Any]]:
    """The session's working_memory.set requests, as the recorder logged them."""
    return [r for r in session["requests"] if r["path"] == "/v1/working_memory.set"]


def _block(note: dict[str, Any]) -> dict[str, Any]:
    """The working_memory.get body that reads the block of the sent note `note`."""
    return {k: note[k] for k in ("org", "namespace", "agent", "block_key")}


def _stored(note: dict[str, Any]) -> list[tuple[Any, ...]]:
    """The live rows of the block of the sent note `note`, once one landed: (namespace,
    input_namespaces, derived_from_run)."""
    ch = ch_client_from_env()
    try:

        def stored() -> list[tuple[Any, ...]]:
            rows = ch.query(
                "SELECT namespace, input_namespaces, derived_from_run FROM loom.working_memory FINAL"
                " WHERE org = {org:String} AND agent = {agent:String} AND block_key = {key:String}"
                " AND tombstoned_at IS NULL",
                parameters={"org": note["org"], "agent": note["agent"], "key": note["block_key"]},
            ).result_rows
            return [tuple(r) for r in rows]

        rows: list[tuple[Any, ...]] = wait_until(stored, description="the stored note")
    finally:
        ch.close()
    return rows


def _writers(note: dict[str, Any]) -> set[tuple[str, str]]:
    """The writer rule and kind the ledger rows of the sent note `note`'s writes name, once
    one landed: a row is written after its answer."""
    ch = ch_client_from_env()
    try:

        def noted() -> set[tuple[str, str]]:
            rows = ch.query(
                "SELECT args['writer_rule'], args['writer_kind'] FROM loom.agent_events"
                " WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}"
                " AND operation = 'working_memory.set' AND success",
                parameters={"org": note["org"], "ns": note["namespace"], "agent": note["agent"]},
            ).result_rows
            return {(str(rule), str(kind)) for rule, kind in rows}

        kinds: set[tuple[str, str]] = wait_until(
            noted, max_wait=30.0, description="the notes' ledger rows"
        )
    finally:
        ch.close()
    return kinds


@pytest.fixture(scope="module")
def claude_code(world: dict[str, str], tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The `labels` session under Claude Code, its hooks writing to `notes`, ending with the
    person's `loom: save` of SAID."""
    return _session(world, "claude-code", NOTES, tmp_path_factory.mktemp("claude-code"), SAID)


def test_claude_codes_note_cites_the_connections_run_and_is_labelled_with_what_it_read(
    world: dict[str, str], claude_code: dict[str, Any]
) -> None:
    session = claude_code
    run = session["helper"]["X-Loom-Run-Id"]
    assert run == f"cc-{session['session_id']}"
    assert session["read"]["found"] is True, session["read"]
    notes = _notes(session)
    assert notes, "no working-memory note was sent"
    for sent in notes:
        assert json.loads(sent["body"])["derived_from_run"] == run
        assert sent["status"] == 200, sent.get("answer")
    note = json.loads(notes[-1]["body"])
    assert _stored(note) == [(f"{NOTES}~derived", [RESTRICTED], run)]
    # Served to the person, who reads `restricted`, and withheld from the teammate, who does not.
    block = _block(note)
    assert _ok(world["url"], world["token"], "working_memory.get", block)["found"] is True
    assert _ok(world["url"], world["teammate"], "working_memory.get", block)["found"] is False


def test_a_rule_the_person_saves_declares_nothing_and_is_read_by_a_teammate(
    world: dict[str, str], claude_code: dict[str, Any]
) -> None:
    [save] = [
        r
        for r in claude_code["requests"]
        if r["path"] == "/v1/memory.set"
        and any(t.startswith("save:") for t in json.loads(r["body"]).get("tags", []))
    ]
    assert save["status"] == 200, save.get("answer")
    body = json.loads(save["body"])
    assert body["value"] == SAID, body
    assert not {"derived_from_run", "derived_from", "labels"} & body.keys(), body
    read = {
        "org": body["org"],
        "namespace": NOTES,
        "agent": body["agent"],
        "memory_key": body["memory_key"],
    }
    got = _ok(world["url"], world["teammate"], "memory.get", read)
    assert (got["found"], got["value"]) == (True, SAID), got


def test_codexs_note_cites_no_run_and_is_stored_from_its_declarations(
    world: dict[str, str], tmp_path: Path
) -> None:
    session = _session(world, "codex", NOTES, tmp_path)
    assert session["read"]["found"] is True, session["read"]
    notes = _notes(session)
    assert notes, "no working-memory note was sent"
    for sent in notes:
        assert "derived_from_run" not in json.loads(sent["body"])
        assert sent["status"] == 200, sent.get("answer")
    note = json.loads(notes[-1]["body"])
    # What the session read of `restricted` is in no label: the note declares nothing.
    assert _stored(note) == [(NOTES, [], "")]
    assert _writers(note) == {("person", "personal_agent")}
    block = _block(note)
    assert _ok(world["url"], world["teammate"], "working_memory.get", block)["found"] is True


def test_codexs_note_into_a_namespace_labelling_persons_writes_is_refused_and_told_once(
    world: dict[str, str], tmp_path: Path
) -> None:
    session = _session(world, "codex", LABELLED, tmp_path)
    [refused] = _notes(session)
    assert "derived_from_run" not in json.loads(refused["body"])
    assert refused["status"] == 422, refused
    detail = json.loads(refused["answer"])["detail"]
    assert (detail["reason"], detail["setting"]) == ("derivation_required", SETTING), detail

    def told(printed: list[dict[str, str]]) -> list[str]:
        lines = []
        for hook in printed:
            try:
                context = json.loads(hook["stdout"])["hookSpecificOutput"]["additionalContext"]
            except (ValueError, KeyError, TypeError):
                continue
            lines += [x for x in context.splitlines() if x.startswith("Tell the user once: ")]
        return [x for x in lines if "did not store" in x]

    first, second = session["prompts"]
    assert told(first) == []
    [line] = told(second)
    assert line.startswith("Tell the user once: Loom did not store this session's "), line
    assert "working-memory note" in line and f" in {LABELLED}: " in line, line
    assert SETTING in line and "Namespace settings → Governance" in line, line
