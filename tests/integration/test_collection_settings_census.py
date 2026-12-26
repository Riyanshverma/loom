"""Every setting the dashboard's General and Governance tabs write, on the real schema: set
and cleared on a namespace through `namespace.register` and on a collection through
`collection.settings_set`, and read back where the settings dialogs read it, `namespace.get`
for both and the collection's `collection.list` item too. Person grouping starts at
`allow`, is set to `deny` and then to `allow` again, and `label_person_writes` starts off,
is turned on and off again and read back each time. The attribution opt-out goes
through its dry run, which writes nothing, and its confirm, which files one audit row of
counts; the counts name only the people the list gains or loses, so removing someone not
on the list counts no one. The default answer set, which the dialogs do not show, is set,
cleared and read back the same way, and a viewer is served only the members it reads.

Under the Postgres authority a registration the registry refuses for text it cannot store
leaves `label_person_writes` off.

`namespace.register` naming a collection is refused. An org admin without a grant on the
collection, and the admin of another org, are answered as for a collection nobody created.
The body `tests/fixtures/settings_attribution_opt_out.json` holds, which the dashboard's
end-to-end test sends, is the body `loom call collection.settings_set` builds from the
tokens a person types, and the two calls answer the same preview.

A defect these fail on: a field one subject takes and the other ignores, a read-back that
drops a field, a cleared field that keeps its value, a dry run that writes or files an
audit row, a count of the request rather than of the list, a namespace write that reaches
a collection, an answer that tells an outsider the collection exists, a label setting a
refused registration stores, and a CLI body that differs from the dashboard's.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.core import pg
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._in_process import run
from tests.integration._resources import unique_org

FIXTURE = json.loads(
    (
        Path(__file__).resolve().parents[1] / "fixtures" / "settings_attribution_opt_out.json"
    ).read_text()
)
ARCHIVED_ON = "2026-01-31"
ANA = Participant("Ana Ruiz", "ana.ruiz@example.com", "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@example.com", "zoom-ben")
_CHANGED = (
    "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND namespace = {ns:String}"
    " AND event_type = 'namespace.attribution_opt_out.changed'"
)


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return dict(r.json())


def _person(
    mint: Callable[..., str], org: str, namespaces: list[str], *roles: str, subject: str = ""
) -> str:
    return mint(
        org=org,
        namespaces=namespaces,
        roles=list(roles),
        subject=subject or f"{roles[0]}-{uuid.uuid4().hex[:6]}@example.com",
        is_service_account=False,
    )


class _Subject:
    """A namespace or a collection, and the call that sets its settings."""

    def __init__(self, url: str, token: str, org: str, name: str, owner: str = "") -> None:
        self.url, self.token, self.org, self.name, self.owner = url, token, org, name, owner

    @property
    def op(self) -> str:
        return "namespace.register" if self.owner else "collection.settings_set"

    def set(self, fields: dict[str, Any]) -> httpx.Response:
        body = {"org": self.org, "namespace": self.name, **fields}
        return _call(
            self.url,
            self.token,
            self.op,
            {**body, "owner_email": self.owner} if self.owner else body,
        )

    def got(self, token: str | None = None) -> dict[str, Any]:
        body = {"org": self.org, "namespace": self.name}
        return _post(self.url, token or self.token, "namespace.get", body)

    def listed(self) -> dict[str, Any]:
        rows = _post(self.url, self.token, "collection.list", {"org": self.org})["collections"]
        [row] = [c for c in rows if c["namespace"] == self.name]
        return dict(row)

    def reads(self) -> list[dict[str, Any]]:
        """Where the dialogs read the settings: `namespace.get`, and a collection's list item."""
        return [self.got()] if self.owner else [self.got(), self.listed()]


def _subjects(url: str, mint: Callable[..., str], label: str) -> tuple[str, str, list[_Subject]]:
    """An org holding a namespace, its replacement and a collection, all three reached by
    one admin; the replacement's name, and the namespace and the collection to set."""
    org, tag = unique_org(label), uuid.uuid4().hex[:6]
    ns, replacement, col = f"eng-{tag}", f"wiki-{tag}", f"col-s-{tag}"
    admin = _person(mint, org, [ns, replacement, col], "admin")
    owner = "ada@example.com"
    for name in (ns, replacement):
        _post(
            url, admin, "namespace.register", {"org": org, "namespace": name, "owner_email": owner}
        )
    _post(url, admin, "collection.create", {"org": org, "namespace": col})
    return (
        admin,
        replacement,
        [_Subject(url, admin, org, ns, owner), _Subject(url, admin, org, col)],
    )


def test_each_archive_setting_is_set_and_cleared_on_a_namespace_and_a_collection(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _admin, replacement, subjects = _subjects(
        control_plane_url, mint_test_token, "settings-archive"
    )
    for subject in subjects:
        set_to = {
            "archived_on": ARCHIVED_ON,
            "preferred_namespaces": [replacement],
            "archived_down_rank_factor": 0.25,
        }
        r = subject.set(set_to)
        assert r.status_code == 200, f"{subject.op}: {r.status_code} {r.text[:500]}"
        for read in subject.reads():
            assert {k: read[k] for k in set_to} == set_to, (subject.op, read)

        cleared = {
            "archived_on": None,
            "preferred_namespaces": [],
            "archived_down_rank_factor": None,
        }
        r = subject.set(cleared)
        assert r.status_code == 200, f"{subject.op}: {r.status_code} {r.text[:500]}"
        for read in subject.reads():
            assert {k: read[k] for k in cleared} == cleared, (subject.op, read)


def test_person_grouping_is_denied_and_allowed_again_on_a_namespace_and_a_collection(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _admin, _replacement, subjects = _subjects(
        control_plane_url, mint_test_token, "settings-grouping"
    )
    for subject in subjects:
        assert all(read["facet_person_grouping"] == "allow" for read in subject.reads())
        for policy in ("deny", "allow"):
            r = subject.set({"facet_person_grouping": policy})
            assert r.status_code == 200, f"{subject.op}: {r.status_code} {r.text[:500]}"
            for read in subject.reads():
                assert read["facet_person_grouping"] == policy, (subject.op, read)


def test_label_person_writes_is_turned_on_and_off_and_read_back_on_a_namespace_and_a_collection(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _admin, _replacement, subjects = _subjects(
        control_plane_url, mint_test_token, "settings-label-people"
    )
    for subject in subjects:
        assert all(read["label_person_writes"] is False for read in subject.reads())
        for value in (True, False):
            r = subject.set({"label_person_writes": value})
            assert r.status_code == 200, f"{subject.op}: {r.status_code} {r.text[:500]}"
            assert r.json()["label_person_writes"] is value, (subject.op, r.json())
            for read in subject.reads():
                assert read["label_person_writes"] is value, (subject.op, read)


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres registry's refusal of unstorable text")
def test_a_registration_postgres_refuses_leaves_label_person_writes_off(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """A NUL in the description is text the Postgres registry cannot store, refused 422.
    Fails when `namespace.register` turns the label settings on before that refusal, which
    the caller is told stored nothing."""
    _admin, _replacement, subjects = _subjects(
        control_plane_url, mint_test_token, "settings-label-refused"
    )
    namespace = subjects[0]
    r = namespace.set({"description": "plans\u0000", "label_person_writes": True})
    assert r.status_code == 422, f"{namespace.op}: {r.status_code} {r.text[:500]}"
    assert "Postgres cannot store" in r.text, r.text[:500]
    assert namespace.got()["label_person_writes"] is False


def test_decision_categories_are_set_and_reset_on_a_namespace_and_a_collection(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    _admin, _replacement, subjects = _subjects(
        control_plane_url, mint_test_token, "settings-categories"
    )
    for subject in subjects:
        r = subject.set({"decision_categories": ["billing", "data  platform", "billing"]})
        assert r.status_code == 200, f"{subject.op}: {r.status_code} {r.text[:500]}"
        for read in subject.reads():
            assert read["decision_categories"] == ["billing", "data platform"], (subject.op, read)

        refused = subject.set({"decision_categories": ["Billing"]})
        assert refused.status_code == 422, (subject.op, refused.text[:500])

        # An emptied list stores none, so mining takes the defaults again.
        assert subject.set({"decision_categories": []}).status_code == 200
        for read in subject.reads():
            assert read["decision_categories"] == [], (subject.op, read)


def test_an_opt_out_is_dry_run_confirmed_and_read_back_on_a_namespace_and_a_collection(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    url = control_plane_url
    _admin, _replacement, subjects = _subjects(url, mint_test_token, "settings-optout")
    for subject in subjects:
        weekly = _speakers.source(subject.org, subject.name, "Weekly planning", "recording")

        async def seed(weekly: Any = weekly) -> None:
            await sources_store.insert_source(weekly)
            await _speakers.meeting(
                weekly, "Weekly planning", [("Ana Ruiz", "We ship on Friday.")], [ANA, BEN]
            )

        run(seed)
        audited = {"org": subject.org, "ns": subject.name}
        add = {"attribution_opt_out_add": [f"Ana Ruiz <{ANA.email}>"]}

        r = subject.set({**add, "dry_run": True})
        assert r.status_code == 200, r.text[:500]
        preview = r.json()["attribution_preview"]
        assert (preview["meeting_maps"], preview["added"], preview["removed"]) == (1, 1, 0)
        assert len(preview["preview_sha256"]) == 64
        assert all(read["attribution_opt_out"] == [] for read in subject.reads()), (
            "a dry run writes nothing"
        )
        assert ch_client.query(_CHANGED, parameters=audited).result_rows == []

        done = subject.set({**add, "preview_sha256": preview["preview_sha256"]})
        assert (
            done.status_code == 200 and done.json()["attribution_preview"]["preview_sha256"] == ""
        )
        for read in subject.reads():
            assert [e["hint"] for e in read["attribution_opt_out"]] == ["a•••@example.com"]

        # Someone not on the list: the dry run counts no one, and Ana stays listed.
        stray = subject.set({"attribution_opt_out_remove": [BEN.email], "dry_run": True})
        assert stray.status_code == 200, stray.text[:500]
        counted = stray.json()["attribution_preview"]
        assert (counted["added"], counted["removed"]) == (0, 0)

        remove = {"attribution_opt_out_remove": [ANA.email]}
        r = subject.set({**remove, "dry_run": True})
        assert r.json()["attribution_preview"]["removed"] == 1
        sha = r.json()["attribution_preview"]["preview_sha256"]
        assert subject.set({**remove, "preview_sha256": sha}).status_code == 200
        assert all(read["attribution_opt_out"] == [] for read in subject.reads())

        rows = ch_client.query(_CHANGED, parameters=audited).result_rows
        counts = sorted((json.loads(s)["added"], json.loads(s)["removed"]) for (s,) in rows)
        assert counts == [(0, 1), (1, 0)], subject.op


def test_a_default_answer_set_is_set_cleared_and_served_within_the_readers_reach(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """The set is stored without blank names, repeats or the subject itself, read back
    whole by its admin, and served to a viewer only as far as the viewer reads it. A null
    set keeps the stored one: on its own, `collection.settings_set` refuses it as no
    setting at all."""
    url = control_plane_url
    admin, replacement, [ns, col] = _subjects(url, mint_test_token, "settings-answers")
    reader = "val@example.com"
    viewer = _person(mint_test_token, col.org, [ns.name, col.name], "viewer", subject=reader)
    grant = {"org": col.org, "namespace": col.name, "subject": reader, "role": "viewer"}
    _post(url, admin, "grants.create", grant)
    for subject in (ns, col):
        sent = [subject.name, f" {replacement} ", replacement, "  ", ns.name]
        r = subject.set({"assistant_default_namespaces": sent})
        assert r.status_code == 200, f"{subject.op}: {r.status_code} {r.text[:500]}"
        stored = [replacement] if subject is ns else [replacement, ns.name]
        for read in subject.reads():
            assert read["assistant_default_namespaces"] == stored, (subject.op, read)
        # The viewer reads the namespace and the collection, and neither's replacement.
        shown = [] if subject is ns else [ns.name]
        assert subject.got(viewer)["assistant_default_namespaces"] == shown
        # Null keeps the set; sent alone to a collection, it is no setting at all.
        kept = subject.set({"assistant_default_namespaces": None})
        if subject is ns:
            assert kept.status_code == 200, kept.text[:500]
        else:
            assert kept.status_code == 422, kept.text[:500]
            assert "supply at least one collection setting" in kept.text
        assert subject.got()["assistant_default_namespaces"] == stored
    listed = _post(url, viewer, "collection.list", {"org": col.org})["collections"]
    [row] = [c for c in listed if c["namespace"] == col.name]
    assert row["assistant_default_namespaces"] == [ns.name]
    for subject in (ns, col):
        assert subject.set({"assistant_default_namespaces": []}).status_code == 200
        for read in subject.reads():
            assert read["assistant_default_namespaces"] == [], (subject.op, read)


def test_a_viewer_reads_no_list_and_a_namespace_write_never_reaches_a_collection(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    admin, _replacement, [ns, col] = _subjects(url, mint_test_token, "settings-reach")
    reader = "vic@example.com"
    viewer = _person(mint_test_token, col.org, [ns.name, col.name], "viewer", subject=reader)
    grant = {"org": col.org, "namespace": col.name, "subject": reader, "role": "viewer"}
    _post(url, admin, "grants.create", grant)
    assert ns.got(viewer)["attribution_opt_out"] is None
    assert col.got(viewer)["attribution_opt_out"] is None

    body = {"org": col.org, "namespace": col.name, "owner_email": "ada@example.com"}
    r = _call(url, admin, "namespace.register", {**body, "archived_on": ARCHIVED_ON})
    assert r.status_code in (400, 422), r.text[:500]
    assert "a collection is changed with the collection operations only" in r.text
    assert col.got()["archived_on"] is None


def test_an_outsider_is_answered_for_the_collection_as_for_none(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    _admin, _replacement, [_ns, col] = _subjects(url, mint_test_token, "settings-outsider")
    absent = f"col-none-{uuid.uuid4().hex[:6]}"
    org_admin = _person(mint_test_token, col.org, ["*"], "org_admin", "admin")
    change = {"org": col.org, "archived_on": ARCHIVED_ON}
    for op, body in (
        ("collection.settings_set", change),
        ("namespace.get", {"org": col.org}),
    ):
        theirs = _call(url, org_admin, op, {**body, "namespace": col.name})
        none = _call(url, org_admin, op, {**body, "namespace": absent})
        assert theirs.status_code == none.status_code, (op, theirs.text[:300], none.text[:300])
        assert _without_ids(theirs.json(), col.name) == _without_ids(none.json(), absent), op
    assert col.got()["archived_on"] is None

    other_org = unique_org("settings-outsider-other")
    stranger = _person(mint_test_token, other_org, ["*"], "org_admin", "admin")
    listed = _post(url, stranger, "collection.list", {"org": other_org})["collections"]
    assert col.name not in json.dumps(listed)


def _without_ids(body: Any, name: str) -> Any:
    """`body` with `name` read as `<ns>` and without the request id."""
    found = json.loads(json.dumps(body).replace(name, "<ns>"))
    if isinstance(found, dict):
        found.pop("request_id", None)
        if isinstance(found.get("detail"), dict):
            found["detail"].pop("request_id", None)
    return found


def test_the_dashboards_opt_out_body_is_the_one_loom_call_builds_and_answers_alike(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loom import cli, cli_fields

    url = control_plane_url
    admin, _replacement, [_ns, col] = _subjects(url, mint_test_token, "settings-cli")
    tokens = [
        f"org={col.org}",
        f"namespace={col.name}",
        "attribution_opt_out_add=p@example.com",
        "dry_run=true",
    ]
    built = cli_fields.build_body("collection.settings_set", tokens)
    assert {k: v for k, v in built.items() if k not in ("org", "namespace")} == FIXTURE

    over_http = _post(
        url, admin, "collection.settings_set", {"org": col.org, "namespace": col.name, **FIXTURE}
    )
    monkeypatch.setenv("LOOM_API_KEY", admin)
    capsys.readouterr()
    code = cli.main(["call", "collection.settings_set", *tokens, "--org", col.org, "--server", url])
    printed = capsys.readouterr()
    assert code == 0, printed.err
    assert json.loads(printed.out)["attribution_preview"] == over_http["attribution_preview"]
    assert over_http["changed"] is False and col.got()["attribution_opt_out"] == []
