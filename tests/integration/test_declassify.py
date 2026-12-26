"""`governance.declassify` and `governance.labelled_list` against a live server.

Neither tells a caller anything of a namespace it does not read: a namespace another
reader holds and one nobody registered answer the same, a declassify that drops the first
is refused as for the second, and a labelled list of either is refused at the gate in the
same words; the namespaces view of the caller's own namespace names neither. The holder of
both namespaces is answered, as the positive control.

A removal that lapsed, when everyone's grant on the namespace it names is revoked or the
target's default label stops naming it, is served with the row's label to a reader of
that namespace, listed in the namespace's Removal lapsed view, selected by a lapsed
filter, and gone after the confirm, so the row is served again to a reader of the target
alone. `loom compliance declassify` prints a dry run whose last line applies it, and that
line refuses a hash the selection no longer has.

The cases skip on a server that does not require sign-in, where every request is one
person's.
"""

from __future__ import annotations

import shlex
import time
import uuid
from typing import Any

import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import needs_sign_in, ok, person, post
from tests.integration.test_label_lapse import _KEY as _LAPSED_KEY
from tests.integration.test_label_lapse import lapse, lapsed_world

_KEY = "release_plan"


def _world(base: str) -> tuple[str, str, str, str]:
    """An org whose namespace `a` holds a memory its own admin wrote, a namespace `b`, and
    the name of a namespace nobody registered."""
    needs_sign_in(base)
    org, tag = unique_org("declassify-leak"), uuid.uuid4().hex[:6]
    a, b, nobody = f"dc-a-{tag}", f"dc-b-{tag}", f"dc-x-{tag}"
    admin_a = person(org, [a], "admin-a", "admin")
    ok(
        base,
        admin_a,
        "memory.set",
        {"org": org, "namespace": a, "agent": "ui", "memory_key": _KEY, "value": "Ship on Friday."},
    )
    return org, a, b, nobody


def _same(theirs: Any, absent: Any, real: str, random: str) -> None:
    assert theirs.status_code == absent.status_code, (theirs.text[:300], absent.text[:300])
    assert theirs.text.replace(real, "<ns>") == absent.text.replace(random, "<ns>")
    assert _KEY not in theirs.text


def test_governance_declassify_out_of_reach_answers_as_missing(control_plane_url: str) -> None:
    """B's admin dropping A from the labels of B's rows is refused as for a namespace
    nobody registered, and the dry run of the holder of both names A."""
    org, a, b, nobody = _world(control_plane_url)
    admin_b = person(org, [b], "admin-b", "admin")

    def dry_run(token: str, drop: str) -> Any:
        body = {"org": org, "namespace": b, "run": "r1", "drop_namespaces": [drop], "dry_run": True}
        return post(control_plane_url, token, "governance.declassify", body)

    theirs, absent = dry_run(admin_b, a), dry_run(admin_b, nobody)
    assert theirs.status_code == 404, theirs.text[:300]
    _same(theirs, absent, a, nobody)

    both = person(org, [a, b], "admin-ab", "admin")
    seen = dry_run(both, a)
    assert seen.status_code == 200, seen.text[:300]
    answer = seen.json()
    assert (answer["dry_run"], answer["count"], answer["dropped_namespaces"]) == (True, 0, [a])
    assert answer["preview_sha256"]


def test_governance_labelled_list_out_of_reach_answers_as_missing(control_plane_url: str) -> None:
    """B's viewer listing A's labelled rows is refused as for a namespace nobody
    registered, and B's namespaces view names neither; A's admin is offered A as a target."""
    org, a, b, nobody = _world(control_plane_url)
    viewer_b = person(org, [b], "viewer-b", "viewer")

    def listed(token: str, namespace: str, view: str) -> Any:
        body = {"org": org, "namespace": namespace, "view": view}
        return post(control_plane_url, token, "governance.labelled_list", body)

    for view in (
        "rows",
        "removal_lapsed",
        "declared_complete",
        "external_content",
        "target_counts",
    ):
        theirs, absent = listed(viewer_b, a, view), listed(viewer_b, nobody, view)
        assert theirs.status_code == 403, (view, theirs.text[:300])
        _same(theirs, absent, a, nobody)

    own = listed(viewer_b, b, "namespaces")
    assert own.status_code == 200, own.text[:300]
    assert a not in own.text and nobody not in own.text

    admin_a = person(org, [a], "admin-a", "admin")
    seen = listed(admin_a, a, "namespaces")
    assert seen.status_code == 200, seen.text[:300]
    assert {"namespace": a, "role": "target_admin", "pending": None} in seen.json()["namespaces"]


@pytest.mark.parametrize(
    ("change", "reason"),
    [("revoke", "everyone_revoked"), ("narrowed_label", "default_label_narrowed")],
)
def test_a_lapsed_removal_is_listed_and_declassified(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, change: str, reason: str
) -> None:
    """Fails when the lapsed removal is not served with the row's label to a reader of
    its namespace, missing from that namespace's Removal lapsed view, left out of a
    lapsed filter's selection, or left on the row after the confirm."""
    with lapsed_world(change, control_plane_url, mint_test_token, ch_client) as w:
        within = lapse(change, w, ch_client)
        # Each read may be another server process: wait until the change binds every one.
        time.sleep(within)
        assert not w.listed(w.lacking)
        holder = mint_test_token(
            org=w.org,
            namespaces=[w.t, w.n],
            roles=["admin"],
            # The subject that holds `n`: a token's namespaces alone reach no collection.
            subject=w.owner_subject,
            is_service_account=False,
        )
        at = {"org": w.org, "namespace": w.t, "agent": "bot", "memory_key": _LAPSED_KEY}
        got = ok(control_plane_url, holder, "memory.get", at)
        assert got["label"]["lapsed"] == [{"namespace": w.n, "reason": reason}], got

        view = {"org": w.org, "namespace": w.n, "view": "removal_lapsed"}
        listed = ok(control_plane_url, holder, "governance.labelled_list", view)
        rows = [(r["id"], r["target"], r["lapsed"]) for r in listed["rows"]]
        assert rows == [(w.memory_id, w.t, [{"namespace": w.n, "reason": reason}])], listed

        call = {"org": w.org, "namespace": w.t, "filter": {"lapsed": True}}
        dry = ok(control_plane_url, holder, "governance.declassify", {**call, "dry_run": True})
        assert (dry["count"], dry["dropped_namespaces"]) == (1, [w.n]), dry
        confirm = {**call, "dry_run": False, "preview_sha256": dry["preview_sha256"]}
        done = ok(control_plane_url, holder, "governance.declassify", confirm)
        assert done["declassified"] == 1, done
        wait_until(lambda: w.found(w.lacking), max_wait=within, description="the row served again")
        assert not ok(control_plane_url, holder, "governance.labelled_list", view)["rows"]


def test_the_cli_applies_its_dry_run_with_the_line_it_prints(
    control_plane_url: str,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when the dry run's last line does not apply it, or applies a stale hash."""
    from loom import cli

    needs_sign_in(control_plane_url)
    org, tag = unique_org("declassify-cli"), uuid.uuid4().hex[:6]
    a, b = f"dc-a-{tag}", f"dc-b-{tag}"
    holder = person(org, [a, b], f"holder-{tag}@example.com", "admin")
    source = {"org": org, "namespace": a, "agent": "ui", "memory_key": "src", "value": "Friday."}
    ok(control_plane_url, holder, "memory.set", source)
    bot = mint_test_token(org=org, namespaces=[b], roles=["writer"], subject=f"sa:dc-{tag}")
    at = {"org": org, "namespace": b, "agent": "bot", "memory_key": _KEY}
    wrote = ok(
        control_plane_url,
        bot,
        "memory.set",
        {**at, "value": "Ship on Friday.", "tags": ["x"], "labels": [a]},
    )
    assert wrote["input_namespaces"] == [a], wrote
    reader = person(org, [b], f"reader-{tag}@example.com", "viewer")
    assert ok(control_plane_url, reader, "memory.get", at)["found"] is False

    monkeypatch.setenv("LOOM_API_KEY", holder)
    server = ["--org", org, "--server", control_plane_url]

    def loom(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = cli.main(list(argv))
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    selection = ["--namespace", b, "--filter", "tags=x", "--drop", a]
    code, out, err = loom("compliance", "declassify", *selection, "--dry-run", *server)
    assert code == 0, err
    lines = out.splitlines()
    assert lines[0] == "1 rows" and f"dropping: {a}" in lines, out
    applied = shlex.split(lines[-1].removeprefix("apply: "))
    assert applied[:3] == ["loom", "compliance", "declassify"] and "--confirm" in applied, out

    stale = [*applied[1:-1], "0" * 64]
    code, _, err = loom(*stale)
    assert (code, "PRECONDITION_FAILED (preview_changed)" in err) == (1, True), err
    code, out, err = loom(*applied[1:])
    assert code == 0, err
    assert out.splitlines() == ["declassified 1 of 1 rows (1 moved to the target)"], out
    assert ok(control_plane_url, reader, "memory.get", at)["found"] is True
