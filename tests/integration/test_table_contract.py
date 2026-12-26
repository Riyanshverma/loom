"""A table source of contract 1 against this run's ClickHouse and a running server: a
table that marks its deletions in a column keeps the copy of a row it no longer holds
and retires the copy of a row it marks; a snapshot table's copy of a row it no longer
holds is retired at the end of a whole listing, unless the share guard holds the loss
until it is accepted; and a per-document table's row is read only by the people its own
list names, while that list is fresh. The source's row shows the contract its turn
checked, and a user granted more than reading blocks the source, with the refused grant
shown to a namespace admin alone. The links and facets a row declares reach its copy
under the profile its source was given: a link of a known relation is served, one of an
unknown relation is not and is counted on the source's row, and a facet value the
profile's rule reads is found by a filter. A row its owner loaded waits for the source's
next turn until the owner signals the load with `knowledge.source.sync_now`, and is then
searchable within the source's content lag bound.

Who reads a per-document copy is checked where the server requires sign-in, so that
case skips elsewhere and runs in CI's auth-on step. That no other principal sees a
mirrored copy through any read is `test_assigned_mirror_source.py`'s probe, and the
server's withholding of a stored list past its bound is that module's too.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.readers.table_contract import ACCESS_COLUMNS
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile

from tests.integration._eventually import until_searchable, wait_until
from tests.integration._resources import (
    auth_on_sync,
    require_mirrored_sources,
    seed_namespaces,
    unique_org,
)
from tests.integration.fixtures.access import READER, Principal, session
from tests.integration.test_service_worker_turn import (
    _WORDS,
    DOCS,
    NAME,
    REPOSITORY,
    SERVICE,
    _Records,
    _until_idle,
)
from tests.integration.test_source_worker_turn_ch import HOST, _post

# A per-document source trusts a list for an hour: the profile's lag and the bound its
# assignment sets, which the deployment's least bound does not pass.
LAG_S = 3600
OTHER = Principal("ben")


def _assign(base: str, administrator: str, org: str, profile: Profile, **access: Any) -> None:
    mirrored = access.get("access") == "mirrored"
    if mirrored:
        require_mirrored_sources(base, administrator)
    made = _post(
        base,
        administrator,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": DOCS,
            "name": NAME,
            "worker_subject": SERVICE,
            "reader": "table",
            "ref": "records",
            "generation": 1,
            "profile_digest": profile.digest,
            "selection": "listed",
            # A mirrored source lists every document on each pass, to read each list again.
            "changed_since": not mirrored,
            "items": [{"id": REPOSITORY}],
            **access,
        },
    )
    assert made.status_code == 200 and made.json()["created"], made.text[:300]


def _service(base: str, mint_test_token: Any, org: str, directory: Path) -> HttpLoom:
    """The worker's client, signed in as the service account by its token file."""
    token = directory / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)
    return HttpLoom(origin=base, org=org, token=partial(read_token, token))


def _entry(base: str, token: str, org: str) -> dict[str, Any]:
    """The one source's entry of the namespace's list, as `token` is answered it."""
    listed = _post(base, token, "knowledge.source.list", {"org": org, "namespace": DOCS})
    assert listed.status_code == 200, listed.text[:300]
    (source,) = listed.json()["sources"]
    return dict(source)


@pytest.mark.parametrize("mode", ["column", "snapshot"])
async def test_a_row_the_table_no_longer_holds_loses_its_copy_only_in_snapshot_mode(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
    mode: Literal["column", "snapshot"],
) -> None:
    """Fails when a full turn over a column table retires the copy of a row the table no
    longer holds, a column table keeps the copy of a row it marks deleted, a full turn
    over a snapshot table keeps the copy of a row the table no longer holds, retires
    more than the share guard lets one turn retire, or keeps a loss the source's
    registrant accepted."""
    base = control_plane_url
    org = worker_source_org(unique_org(f"table-{mode}"))
    records = _Records(ch_client, tmp_path)
    try:
        for number, word in enumerate(_WORDS, start=1):
            records.write(number, f"The {word} pump is primed before each shift.", minute=number)
        profile = parse_profile(json.dumps({**records.profile(), "deletion_mode": mode}).encode())
        backend = ServiceBackend([profile])
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        _assign(base, administrator, org, profile)
        loom = _service(base, mint_test_token, org, tmp_path)
        reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")

        def found(number: int) -> bool:
            """Whether a reader of the namespace finds the copy of record `number`."""
            query = f"{_WORDS[number - 1]} pump"
            search = {"org": org, "namespace": DOCS, "query": query, "top_k": 5}
            answer = _post(base, reader, "knowledge.search", search)
            assert answer.status_code == 200, answer.text[:300]
            return any(
                (hit.get("synced_from") or {}).get("document_id") == f"{REPOSITORY}#{number}"
                for hit in answer.json()["results"]
            )

        def drop(*numbers: int) -> None:
            ch_client.command(
                f"ALTER TABLE {records.table} DELETE WHERE item_id IN {{gone:Array(String)}}",
                parameters={"gone": [f"{REPOSITORY}#{number}" for number in numbers]},
                settings={"mutations_sync": 2},
            )

        async def turn(*, by: str = writer, **request: Any) -> dict[str, Any]:
            at = {"org": org, "namespace": DOCS, "name": NAME, **request}
            asked = _post(base, by, "knowledge.source.sync_now", at)
            assert asked.status_code == 200, asked.text[:300]
            await _until_idle(loom, backend)
            return dict(_entry(base, reader, org)["sync"])

        try:
            await _until_idle(loom, backend)
            sync = _entry(base, reader, org)["sync"]
            assert (sync["status"], sync["documents_seen"], sync["changed"]) == ("ok", 30, 30)
            assert found(30)

            # Two rows leave the table, fewer than the share of a source one turn may
            # retire: a whole listing names neither.
            drop(29, 30)
            sync = await turn(full=True)
            assert (sync["status"], sync["documents_seen"]) == ("ok", 28)
            if mode == "snapshot":
                assert sync["removed"] == 2 and not found(30)

                # Five more leave, more than a tenth of the 28 copies: the loss is held,
                # and every copy is still served until the registrant accepts it.
                drop(*range(24, 29))
                sync = await turn(full=True)
                assert (sync["status"], sync["absent_held"], sync["removed"]) == ("ok", 5, 0)
                assert found(28)
                sync = await turn(by=administrator, accept_absent=True)
                assert (sync["status"], sync["absent_held"], sync["removed"]) == ("ok", 0, 5)
                assert not found(28) and found(23)
                return
            assert sync["removed"] == 0 and found(30)

            # A row the table marks deleted loses its copy at the next turn.
            records.write(1, "The quillfen pump is retired.", minute=60, deleted=1)
            sync = await turn(full=False)
            assert (sync["status"], sync["removed"]) == ("ok", 1)
            assert not found(1) and found(30)
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        records.drop()


async def test_a_per_document_row_is_read_only_by_whom_its_fresh_list_names(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
) -> None:
    """Fails when a per-document row is found by a person its list leaves out, a row
    whose list names only a group is found by anyone, a row whose list is older than the
    lag is sent or not counted, a row whose list alone was read again is not sent with
    it at the next turn, or a row whose list went missing loses the copy that holds the
    list read before, or is not counted."""
    base = control_plane_url
    if not auth_on_sync(base):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")
    org = worker_source_org(unique_org("table-acl"))
    seed_namespaces(ch_client, [{"org": org, "namespace": DOCS, "owner_email": HOST}])
    records = _Records(ch_client, tmp_path)
    try:
        ch_client.command(
            f"ALTER TABLE {records.table} ADD COLUMN acl_emails Array(String), "
            "ADD COLUMN acl_groups Array(String), ADD COLUMN acl_domains Array(String), "
            "ADD COLUMN acl_anyone UInt8, ADD COLUMN acl_checked_at Nullable(DateTime64(3, 'UTC'))"
        )
        now = datetime.now(UTC)

        def write(number: int, *, checked: datetime | None, **lists: list[str]) -> None:
            """Write record `number` as it was first written, with the list `lists` holds
            read at `checked`: only its list and that time change between versions."""
            records.write(
                number,
                f"The {_WORDS[number - 1]} pump is primed before each shift.",
                minute=number,
                acl_emails=lists.get("emails", []),
                acl_groups=lists.get("groups", []),
                acl_domains=[],
                acl_anyone=0,
                acl_checked_at=checked,
            )

        # A names a person, B a group alone, and C a person in a list read two hours ago.
        write(1, checked=now, emails=[READER.email])
        write(2, checked=now, groups=["team-x"])
        write(3, checked=now - timedelta(hours=2), emails=[READER.email])
        columns = {**records.profile()["columns"], **{name: name for name in ACCESS_COLUMNS}}
        document = {
            **records.profile(),
            "access": "per_document",
            "permission_lag_s": LAG_S,
            "deletion_mode": "column",
            "columns": columns,
        }
        profile = parse_profile(json.dumps(document).encode())
        backend = ServiceBackend([profile])
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        _assign(base, administrator, org, profile, access="mirrored", permission_lag_bound_s=LAG_S)
        loom = _service(base, mint_test_token, org, tmp_path)
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        sessions = {
            principal: session(mint_test_token, ch_client, principal, org=org, namespace=DOCS)
            for principal in (READER, OTHER)
        }

        def finds(principal: Principal, number: int) -> bool:
            """Whether `principal` finds the copy of record `number`."""
            word = _WORDS[number - 1]
            answer = httpx.post(
                f"{base}/v1/knowledge.search",
                json={"org": org, "namespace": DOCS, "query": f"{word} pump", "top_k": 5},
                headers={
                    "Authorization": f"Bearer {sessions[principal]}",
                    "X-Loom-Session-Protection": "v1",
                },
                timeout=60,
            )
            assert answer.status_code == 200, answer.text[:300]
            return word in json.dumps(answer.json()["results"])

        def readers(number: int) -> list[str]:
            return [p.name for p in (READER, OTHER) if finds(p, number)]

        def stored_checked_at(number: int) -> str:
            """When the list record `number`'s copy holds was read, as the copy stores it."""
            (row,) = ch_client.query(
                "SELECT access_json FROM loom.documents FINAL WHERE org = {org:String} "
                "AND title = {title:String} AND superseded_at IS NULL",
                parameters={"org": org, "title": f"Record {number}"},
            ).result_rows
            return str(json.loads(row[0])["checked_at"])

        async def turn() -> dict[str, Any]:
            """One turn the writer asks for, and the source's entry as an admin reads it,
            whose `access_missing` counts the turn's rows sent without a usable list."""
            at = {"org": org, "namespace": DOCS, "name": NAME}
            asked = _post(base, writer, "knowledge.source.sync_now", at)
            assert asked.status_code == 200, asked.text[:300]
            await _until_idle(loom, backend)
            return _entry(base, administrator, org)

        try:
            await _until_idle(loom, backend)
            entry = _entry(base, administrator, org)
            assert (entry["sync"]["status"], entry["access_missing"]) == ("ok", 1)
            assert readers(1) == [READER.name]
            assert readers(2) == [] and readers(3) == []

            # C's list alone is read again: its row is sent with it at the next turn.
            write(3, checked=datetime.now(UTC), emails=[READER.email])
            entry = await turn()
            assert (entry["sync"]["status"], entry["access_missing"]) == ("ok", 0)
            assert readers(3) == [READER.name]

            # A's list goes missing: nothing of the row is sent, and its copy keeps the
            # list it holds, served until that one passes the bound.
            read_before = stored_checked_at(1)
            write(1, checked=None, emails=[READER.email])
            entry = await turn()
            assert (entry["sync"]["status"], entry["access_missing"]) == ("ok", 1)
            assert stored_checked_at(1) == read_before
            assert readers(1) == [READER.name]
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        records.drop()


# What the profile of `_Records` declares, as the source's row answers it.
_DECLARED = {
    "contract": 1,
    "kind": "table",
    "access": "namespace",
    "deletion_mode": "snapshot",
    "permission_lag_s": None,
}


async def test_the_contract_a_turn_checked_and_a_refused_grant_reach_the_source_row(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
) -> None:
    """Fails when, after a turn on the approved digest, list or inspect does not answer
    the contract the profile declares and that its checks passed; when a user granted
    INSERT is read rather than blocking the source with `tool_not_allowed`; when the
    failed check and its detail reach a viewer, or do not name the grant for an admin;
    or when a principal of another namespace is answered any of it."""
    base = control_plane_url
    org = worker_source_org(unique_org("table-kit"))
    records = _Records(ch_client, tmp_path)
    try:
        for number, word in enumerate(_WORDS[:3], start=1):
            records.write(number, f"The {word} pump is primed before each shift.", minute=number)
        profile = parse_profile(json.dumps(records.profile()).encode())
        backend = ServiceBackend([profile])
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        _assign(base, administrator, org, profile)
        loom = _service(base, mint_test_token, org, tmp_path)
        viewer = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        other = mint_test_token(org=org, namespaces=["elsewhere"], roles=["admin"], subject="otto")
        at = {"org": org, "namespace": DOCS}

        def shown(who: str) -> list[dict[str, Any]]:
            """The source's entry as list answers it to `who`, then its inspection."""
            listed = _post(base, who, "knowledge.source.list", at)
            inspected = _post(base, who, "knowledge.source.inspect", {**at, "name": NAME})
            assert listed.status_code == 200, listed.text[:300]
            assert inspected.status_code == 200, inspected.text[:300]
            (entry,) = listed.json()["sources"]
            return [entry, inspected.json()]

        def kits(who: str) -> set[tuple[Any, ...]]:
            """What list and inspect answer `who` of the last turn's checks, once each
            answers the declared contract with the time it was checked."""
            found = set()
            for answer in shown(who):
                contract = answer["table_contract"]
                assert {key: contract.get(key) for key in _DECLARED} == _DECLARED, contract
                assert contract["checked_at"], contract
                found.add(
                    (
                        contract.get("kit_passed"),
                        contract.get("kit_check", ""),
                        contract.get("kit_detail", ""),
                    )
                )
            return found

        try:
            await _until_idle(loom, backend)
            assert shown(viewer)[0]["sync"]["status"] == "ok"
            for who in (viewer, administrator):
                assert kits(who) == {(True, "", "")}

            # The reader's user is granted INSERT: the next turn ends at its grant check,
            # and only an admin is shown which grant it refused.
            ch_client.command(f"GRANT INSERT ON {records.table} TO `{records.user}`")
            asked = _post(base, writer, "knowledge.source.sync_now", {**at, "name": NAME})
            assert asked.status_code == 200, asked.text[:300]
            await _until_idle(loom, backend)
            sync = shown(viewer)[0]["sync"]
            assert (sync["status"], sync["reason"]) == ("blocked", "tool_not_allowed")
            assert kits(viewer) == {(False, "", "")}
            ((passed, check, detail),) = kits(administrator)
            assert (passed, check) == (False, "grants")
            assert f"INSERT ON {records.database}.records" in detail, detail

            # A principal of another namespace is answered none of it.
            elsewhere = {"org": org, "namespace": "elsewhere"}
            listed = _post(base, other, "knowledge.source.list", elsewhere)
            assert listed.status_code == 200 and listed.json()["sources"] == [], listed.text[:300]
            for op, more in (
                ("knowledge.source.list", {}),
                ("knowledge.source.inspect", {"name": NAME}),
            ):
                refused = _post(base, other, op, {**at, **more})
                assert refused.status_code in (403, 404), refused.text[:300]
                assert "table_contract" not in refused.text and "INSERT" not in refused.text
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        records.drop()


# The facet rule the source's profile declares: a row's `priority` facet is read by it.
_PRIORITY = {
    "id": "priority",
    "field": "priority",
    "type": "enum",
    "values": ["high", "low"],
    "rule": {"kind": "field", "path": "priority"},
}
_LINKED = "https://wiki.example.com/runbook"
_UNKNOWN = "https://wiki.example.com/other"


async def test_the_links_and_facets_a_row_declares_reach_its_copy_under_the_profile(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
) -> None:
    """Fails when a row's declared link of a known relation is not served as a link of
    its copy, one of a relation the namespace does not know is served, a declared facet
    value the source's rule reads is not found by a facet filter, or one the rule cannot
    read is stored; or when the source's row does not count the refused link by its
    reason and the dropped value."""
    base = control_plane_url
    org = worker_source_org(unique_org("table-links"))
    records = _Records(ch_client, tmp_path)
    try:
        ch_client.command(
            f"ALTER TABLE {records.table} ADD COLUMN links String, "
            "ADD COLUMN facets Map(String, Array(String))"
        )
        declared = [
            {"relation": "references", "target": _LINKED},
            {"relation": "no_such_relation", "target": _UNKNOWN},
        ]
        records.write(
            1,
            f"The {_WORDS[0]} pump is primed before each shift.",
            minute=1,
            links=json.dumps(declared),
            facets={"priority": ["high", "urgent!"]},
        )
        columns = {**records.profile()["columns"], "links": "links", "facets": "facets"}
        profile = parse_profile(json.dumps({**records.profile(), "columns": columns}).encode())
        backend = ServiceBackend([profile])
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        _assign(base, administrator, org, profile)
        at = {"org": org, "namespace": DOCS}
        # The source's profile, which its copies take when they are written.
        stated = _post(
            base,
            administrator,
            "knowledge.source.update",
            {**at, "name": NAME, "profile": {"facets": [_PRIORITY]}},
        )
        assert stated.status_code == 200, stated.text[:300]
        # A link is served to a reader of the item it names; one that names nothing is not.
        for target in (_LINKED, _UNKNOWN):
            page = {**at, "source_uri": target, "content": "Prime the pump.", "labels": []}
            held = _post(base, administrator, "knowledge.upsert", page)
            assert held.status_code == 200, held.text[:300]
        loom = _service(base, mint_test_token, org, tmp_path)
        reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

        def hits(**facets: str) -> list[dict[str, Any]]:
            """The search hits of the row's copy, with its facets, under `facets`."""
            search = {
                **at,
                "query": f"{_WORDS[0]} pump",
                "top_k": 5,
                "fields": ["source_uri", "synced_from", "facets"],
                **({"facets": facets} if facets else {}),
            }
            answer = _post(base, reader, "knowledge.search", search)
            assert answer.status_code == 200, answer.text[:300]
            return [
                hit
                for hit in answer.json()["results"]
                if (hit.get("synced_from") or {}).get("document_id") == f"{REPOSITORY}#1"
            ]

        def edges(copy: str) -> list[tuple[str, str, str]]:
            """The links of the copy at `copy`, strong and leads, as a reader is served."""
            got = _post(
                base,
                reader,
                "knowledge.get",
                {**at, "source_uri": copy, "links": {"authority": "all"}},
            )
            assert got.status_code == 200, got.text[:300]
            return [(e["from"], e["relation"], e["to"]) for e in got.json()["graph"]["edges"]]

        try:
            await _until_idle(loom, backend)
            sync = _entry(base, reader, org)["sync"]
            assert sync["status"] == "ok"
            refused = (sync.get("links_refused"), sync.get("facets_dropped"))
            assert refused == ({"relation_unknown": 1}, 1), sync
            (hit,) = wait_until(lambda: hits(priority="high"), max_wait=60)
            assert hit["facets"] == {"priority": ["high"]}, hit
            copy = hit["source_uri"]
            linked = wait_until(lambda: edges(copy), max_wait=60)
            assert linked == [(copy, "references", _LINKED)], linked
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        records.drop()


async def test_a_load_its_owner_signals_is_searchable_within_the_content_bound(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
) -> None:
    """Fails when a row the table's owner loaded is read before the owner signals the
    load with knowledge.source.sync_now, while the source waits out its interval, or when
    the worker's next poll after the signal does not make it searchable within the
    source's content lag bound."""
    base = control_plane_url
    org = worker_source_org(unique_org("table-load"))
    records = _Records(ch_client, tmp_path)
    try:
        records.write(1, f"The {_WORDS[0]} pump is primed before each shift.", minute=1)
        profile = parse_profile(json.dumps(records.profile()).encode())
        backend = ServiceBackend([profile])
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        _assign(base, administrator, org, profile)
        loom = _service(base, mint_test_token, org, tmp_path)
        reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")
        owner = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")

        def found(number: int) -> bool:
            """Whether a reader of the namespace finds the copy of record `number`."""
            search = {"org": org, "namespace": DOCS, "query": f"{_WORDS[number - 1]} pump"}
            answer = _post(base, reader, "knowledge.search", {**search, "top_k": 5})
            assert answer.status_code == 200, answer.text[:300]
            return any(
                (hit.get("synced_from") or {}).get("document_id") == f"{REPOSITORY}#{number}"
                for hit in answer.json()["results"]
            )

        try:
            await _until_idle(loom, backend)
            assert found(1)
            records.write(2, f"The {_WORDS[1]} pump is primed before each shift.", minute=2)
            # The source is not due again within its interval: the row waits.
            await _until_idle(loom, backend)
            assert not found(2)
            at = {"org": org, "namespace": DOCS, "name": NAME}
            asked = _post(base, owner, "knowledge.source.sync_now", at)
            assert asked.status_code == 200, asked.text[:300]
            signalled = time.monotonic()
            await _until_idle(loom, backend)
            entry = _entry(base, reader, org)
            assert entry["sync"]["status"] == "ok"
            bound = entry["contract"]["lag_bounds"]["content_s"]
            await until_searchable(lambda: found(2), signalled, bound)
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        records.drop()
