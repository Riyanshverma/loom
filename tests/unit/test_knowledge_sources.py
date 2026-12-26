"""knowledge.source.*: the document-source registry ops, over an in-memory store
and a stub probe, and the ADMIN gate on every write and on `check`."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

import server.auth.authz as authz
from server.auth import reach
from server.auth.authz import Role, check_authorized
from server.auth.jwt import AuthInfo
from server.core import instances, leases, rmt_carry
from server.core.ch import sequential_reads_active
from server.core.errors import (
    BadConfigError,
    ErasureRunningError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    SourceReplacedError,
    ValidationError,
)
from server.core.principals import personal_name
from server.core.secrets_at_rest import unseal
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceParseLinksInput,
    KnowledgeSourceRemoveInput,
    KnowledgeSourceRotateInput,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceUpdateInput,
    SourceRetirements,
)
from server.knowledge.app import source_gates, source_probes
from server.knowledge.app import sources as app
from server.knowledge.domain import rolling
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.source_profile import is_profile_kind
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.knowledge.store.revocation_queue import Revocation
from server.observability import degradations
from server.observability.event_args import bounded_error
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.conftest import AuditRetirements
from tests.unit.schema_ddl import column_names
from tests.unit.single_user import serve

ORG, NS = "acme", "code-acme-app"
FOLDER = "1AbCdEfGhIjKlMnOp"
SECRET = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'
REAL_PROBE = source_probes.probe


class _Store:
    """The store module's functions over a dict of the latest row per name."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], KnowledgeSource] = {}
        self.states: dict[str, dict[str, str]] = {}
        # Live documents the sync worker wrote with each name's tag.
        self.documents: dict[str, int] = {}
        # The store items those documents came from, fewer where an item has two copies;
        # as many as the documents when not set.
        self.items: dict[str, int] = {}
        self.inactive: set[tuple[str, str]] = set()
        self.claimed: set[str] = set()
        # Whether each namespace read was sequential.
        self.sequential: list[bool] = []
        # What the fixture's fakes saw: each probe (kind, config, credential) and its
        # items, the leases taken and watched, and the open erasures to answer.
        self.probes: list[tuple[str, dict[str, Any], str]] = []
        self.probed_items: list[Any] = []
        self.leases: list[str] = []
        self.watched: list[str] = []
        self.erasures: list[dict[str, Any]] = []
        # The turn maps of the meeting and chat documents (counts by precision, and each
        # document's), and every read of them: (what, org, namespace, tag or uris).
        self.turn_counts = {"turn": 0, "marker": 0, "section": 0, "pending": 0}
        self.precisions: dict[str, str] = {}
        self.turn_reads: list[tuple[Any, ...]] = []
        # A removal for good: the change rows it wrote, the copies the request found
        # removed (none: the worker removes them) and each notice to the administrators.
        self.changes: list[dict[str, Any]] = []
        self.removed_now = 0
        # The revocation purge entries by source id.
        self.revocations: dict[str, Revocation] = {}
        self.mailed: list[dict[str, Any]] = []

    async def inactive_namespaces(self, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        self.sequential.append(sequential_reads_active())
        return {p for p in pairs if p in self.inactive}

    async def directory_row(self, org: str, namespace: str) -> store.DirectoryRow:
        self.sequential.append(sequential_reads_active())
        inactive = (org, namespace) in self.inactive
        return store.DirectoryRow(inactive, not inactive and namespace in self.claimed)

    async def sources_in(self, org: str, names: list[str]) -> list[tuple[str, str]]:
        self.sequential.append(sequential_reads_active())
        found = [(n, name) for (o, n, name) in self.rows if o == org]
        return sorted(f for f in found if f[0] in names)

    async def list_sources(self, org: str, ns: str) -> list[KnowledgeSource]:
        found = [s for (o, n, _), s in self.rows.items() if (o, n) == (org, ns) and s.active]
        return sorted(found, key=lambda s: s.name)

    async def get_source(self, org: str, ns: str, name: str) -> KnowledgeSource | None:
        src = self.rows.get((org, ns, name))
        return src if src and src.active else None

    async def latest_source(self, org: str, ns: str, name: str) -> KnowledgeSource | None:
        return self.rows.get((org, ns, name))

    async def active_count(
        self, org: str, ns: str, *, connected: bool = False, owner_subject: str | None = None
    ) -> int:
        return sum(
            (source.credential_mode == "connected") == connected
            and (owner_subject is None or source.owner_subject == owner_subject)
            for source in await self.list_sources(org, ns)
        )

    async def insert_source(self, src: KnowledgeSource) -> None:
        self.rows[(src.org, src.namespace, src.name)] = src

    async def retire_mapped(self, org: str, names: list[str]) -> int:
        mapped = [
            s
            for (o, n, _), s in self.rows.items()
            if o == org and n in names and not s.active and s.reads_as
        ]
        for src in mapped:
            await self.insert_source(domain.retired(src, src.pending_delete))
        return len(mapped)

    async def read_states(
        self, org: str, ns: str, names: dict[str, str], **_: Any
    ) -> dict[str, Any]:
        return {n: self.states[n] for n in names if n in self.states}

    async def read_follow_states(
        self, org: str, ns: str, names: dict[str, str]
    ) -> dict[str, dict[str, Any]]:
        details = {
            n: json.loads(s["detail"]) for n, s in (await self.read_states(org, ns, names)).items()
        }
        # The members the store answers, as its Postgres path takes them from `detail`.
        return {n: store._follow_members(d) for n, d in details.items()}

    async def write_state(
        self, org: str, ns: str, name: str, *, source_id: str, state_value: str, detail: Any
    ):
        self.states[name] = {"state_value": state_value, "detail": json.dumps(detail)}

    async def source_documents(self, org: str, ns: str, tag: str) -> list[dict[str, Any]]:
        return [
            {
                "source_uri": "https://x/1",
                "title": "Deck",
                "source_revision": "r1",
                "source_modified_at": "2026-03-04T10:00:00Z",
            }
        ]

    async def precision_counts(self, org: str, ns: str, tag: str) -> dict[str, int]:
        self.turn_reads.append(("counts", org, ns, tag))
        return dict(self.turn_counts)

    async def precisions_of(self, org: str, ns: str, uris: list[str]) -> dict[str, str]:
        self.turn_reads.append(("precisions", org, ns, tuple(uris)))
        return {uri: p for uri, p in self.precisions.items() if uri in uris}

    async def count_documents(self, org: str, ns: str, tag: str) -> int:
        return self.documents.get(tag.removeprefix("source:"), 0)

    async def count_items(self, org: str, ns: str, tag: str) -> int:
        name = tag.removeprefix("source:")
        return self.items.get(name, self.documents.get(name, 0))


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _Store:
    from server.knowledge.store import source_push as push_store

    async def no_push(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(push_store, "get", no_push)
    fake = _Store()
    monkeypatch.setattr(app, "store", fake)
    monkeypatch.setattr(app.discussion_turns, "precision_counts", fake.precision_counts)
    monkeypatch.setattr(app.discussion_turns, "precisions_of", fake.precisions_of)
    monkeypatch.setattr(settings, "jwt_secret", "unit-test-root-secret")

    async def _no_mirror(src: KnowledgeSource) -> bool:
        return False

    async def _no_entry(src: KnowledgeSource, **_: Any) -> None:
        return None

    monkeypatch.setattr(app, "_queue_retirement", _no_mirror)
    monkeypatch.setattr(app, "_queue_removal", _no_entry)

    async def _probe(
        kind: str, config: dict[str, Any], credential: str, *, items: Any = None, **_: Any
    ) -> source_probes.Probe:
        fake.probes.append((kind, config, credential))
        fake.probed_items.append(items)
        return source_probes.Probe(documents=3, sample=["Deck"], items=items or [])

    monkeypatch.setattr(source_probes, "probe", _probe)

    @contextlib.asynccontextmanager
    async def _holding(name: str, **kw: Any) -> AsyncIterator[bool]:
        fake.leases.append(name)
        yield True

    async def _has_live_holder(name: str, **_kw: Any) -> bool:
        fake.watched.append(name)
        return False

    monkeypatch.setattr(leases, "holding", _holding)
    monkeypatch.setattr(leases, "has_live_holder", _has_live_holder)

    async def _open(org: str, *, ch=None) -> list[dict[str, Any]]:
        return list(fake.erasures)

    from server.erasure.app import ledger_reads

    monkeypatch.setattr(ledger_reads, "open_namespace_erasures", _open)

    async def _revocations(org: str, ns: str, ids: list[str]) -> dict[str, Revocation]:
        return {i: fake.revocations[i] for i in ids if i in fake.revocations}

    monkeypatch.setattr(app.revocation_queue, "of_sources", _revocations)

    async def _pending(org: str, ns: str, *, listed: list[str]) -> list[Revocation]:
        found = (
            e
            for e in fake.revocations.values()
            if e.state == "pending" and e.source_id not in listed
        )
        return sorted(found, key=lambda e: (e.name, e.key))

    monkeypatch.setattr(app.revocation_queue, "pending_in", _pending)
    _removal_for_good(fake, monkeypatch)
    return fake


def _removal_for_good(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """A removal for good on a fleet that runs its version, over `fake`."""
    from server.identity.app import admin_mail
    from server.knowledge.app import mirrors, source_retirements, source_rules

    async def _fleet() -> None:
        return None

    async def _insert_changes(rows: list[dict[str, Any]]) -> None:
        fake.changes.extend(rows)

    async def _left(src: KnowledgeSource, change: Any, *, assigned: bool) -> int:
        return change.documents - fake.removed_now

    async def _mailed(*args: Any, **kwargs: Any) -> None:
        fake.mailed.append({"args": args, **kwargs})

    async def _mirror(org: str, namespace: str) -> str:
        return ""

    monkeypatch.setattr(source_rules, "require_privacy_fleet", _fleet)
    monkeypatch.setattr(app.controls_store, "next_change_no", AsyncMock(return_value=7))
    monkeypatch.setattr(app.controls_store, "change_next_version", AsyncMock(return_value=1))
    monkeypatch.setattr(app.controls_store, "insert_changes", _insert_changes)
    monkeypatch.setattr(source_retirements, "remove_removed", _left)
    monkeypatch.setattr(admin_mail, "tell_source_admins", _mailed)
    monkeypatch.setattr(mirrors, "live_mirror", _mirror)


def _add(**kw: Any) -> KnowledgeSourceAddInput:
    body: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "design-decks",
        "kind": "gdrive",
        "config": {"folder_ids": [FOLDER]},
        "credential": SECRET,
    }
    body.update(kw)
    return KnowledgeSourceAddInput(**body)


# A terms attestation with no `rolling_days`: the Drive source keeps its copies as any
# source does, so it is not rolling and may be mined.
ATTESTED = {"terms_attestation": {"at": "2026-01-01T00:00:00+00:00", "sha256": "0" * 64}}


def _mined(fake: _Store, name: str = "design-decks") -> None:
    """The source as one stored attested, with mining on."""
    key = (ORG, NS, name)
    fake.rows[key] = dataclasses.replace(fake.rows[key], kind_options=ATTESTED, mine_decisions=True)


def _after_first_read(fake: _Store, change: Any) -> None:
    """Run `change` right after the next read of a source, as a concurrent call would."""
    read = fake.get_source

    async def _read_then_change(org: str, ns: str, name: str) -> KnowledgeSource | None:
        fake.get_source = read  # type: ignore[method-assign]
        src = await read(org, ns, name)
        await change(org, ns, name)
        return src

    fake.get_source = _read_then_change  # type: ignore[method-assign]


def _unmarked(fake: _Store, name: str) -> dict[str, str]:
    """`name`'s sync state once its removal's mark, which names the retired row, is taken
    out of it: a removal adds the mark and leaves the rest of the state as it was."""
    state = dict(fake.states[name])
    detail = json.loads(state["detail"])
    mark = detail.pop(domain.REMOVAL_MARK)
    assert domain.removal_mark(mark, fake.rows[(ORG, NS, name)].source_id) is not None
    return {**state, "detail": json.dumps(detail)}


def _code(call: Any) -> str:
    with pytest.raises((ValidationError, NotFoundError)) as e:
        asyncio.run(call)
    return str(e.value.to_detail()["code"])


def test_add_probes_then_stores_the_credential_sealed(fake: _Store) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(name=" Design-Decks ")))
    assert not out.dry_run and out.name == "design-decks"
    assert out.probe.documents == 3 and out.probe.sample == ["Deck"]
    assert out.config == {"folder_ids": [FOLDER], "include": ["docs", "slides", "pdf", "pptx"]}
    src = fake.rows[(ORG, NS, "design-decks")]
    assert src.kind == "gdrive" and src.active and domain.id_list_config(src) == out.config
    assert SECRET not in src.credential_enc
    assert unseal("knowledge_sources.credential", src.credential_enc) == SECRET
    assert SECRET not in out.model_dump_json()


def test_a_page_store_source_stores_its_ids_in_one_form(fake: _Store) -> None:
    page = "0123456789abcdef0123456789ABCDEF"
    dashed = "01234567-89ab-cdef-0123-456789abcdef"
    config = {"page_ids": [page, dashed], "database_ids": ["fedcba98-7654-3210-fedc-ba9876543210"]}
    out = asyncio.run(app.handle_knowledge_source_add(_add(kind="notion", config=config)))
    assert out.config == {
        "page_ids": [dashed],
        "database_ids": ["fedcba98-7654-3210-fedc-ba9876543210"],
    }
    assert fake.probes[-1][0] == "notion"


def test_list_and_inspect_answer_the_blocks_a_page_store_s_last_turn_left_out(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {"page_ids": ["01234567-89ab-cdef-0123-456789abcdef"]}
    asyncio.run(app.handle_knowledge_source_add(_add(kind="notion", config=config)))
    # As a turn stores them: summed over the pages it wrote, by block type.
    left_out = {"audio": 1, "child_database": 2}
    detail = {"status": "ok", "skipped_blocks": left_out}
    fake.states["design-decks"] = {"state_value": "stamp", "detail": json.dumps(detail)}
    monkeypatch.setattr(settings, "knowledge_source_sync_enabled", True)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert listed.sources[0].sync.skipped_blocks == left_out
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    assert asyncio.run(app.handle_knowledge_source_inspect(body)).sync.skipped_blocks == left_out


def test_a_dry_run_probes_and_writes_nothing(fake: _Store) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(dry_run=True)))
    assert out.dry_run
    assert fake.rows == {} and len(fake.probes) == 1


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"name": "x"}, "BAD_NAME"),
        ({"kind": "ftp"}, "BAD_KIND"),
        ({"kind": "notion"}, "BAD_CONFIG"),  # a folder config is not a page store's
        ({"kind": "notion", "config": {"page_ids": []}}, "BAD_CONFIG"),
        ({"kind": "notion", "config": {"page_ids": ["not-an-id"]}}, "BAD_CONFIG"),
        ({"kind": "notion", "config": {"page_ids": "a" * 32}}, "BAD_CONFIG"),
        (
            {"kind": "notion", "config": {"page_ids": [f"{n:032x}" for n in range(21)]}},
            "BAD_CONFIG",
        ),
        ({"kind": "notion", "config": {"database_ids": [{"id": 1}]}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": ["bad id'"]}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": [FOLDER + "\n"]}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": [FOLDER], "include": ["xls"]}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": [FOLDER], "include": [["docs"]]}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": [FOLDER], "include": [{"k": 1}]}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": [["x"]]}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": FOLDER}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": []}}, "BAD_CONFIG"),
        ({"config": {"folder_ids": [FOLDER], "host": "h"}}, "BAD_CONFIG"),
        ({"credential": " "}, "CREDENTIAL_REFUSED"),
    ],
)
def test_add_refuses_before_any_probe(fake: _Store, kw: dict[str, Any], code: str) -> None:
    assert _code(app.handle_knowledge_source_add(_add(**kw))) == code
    assert fake.rows == {} and fake.probes == []


def test_add_refuses_a_taken_name_and_a_full_namespace(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert _code(app.handle_knowledge_source_add(_add())) == "SOURCE_EXISTS"
    monkeypatch.setattr(settings, "knowledge_sources_max_per_namespace", 1)
    assert _code(app.handle_knowledge_source_add(_add(name="other"))) == "SOURCE_QUOTA"


def test_add_without_a_root_secret_refuses(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "sealing_secret", "")
    assert _code(app.handle_knowledge_source_add(_add())) == "NO_ROOT_SECRET"
    assert fake.rows == {}


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (source_probes.CredentialRefused("http_403"), "CREDENTIAL_REFUSED"),
        (source_probes.SourceUnreachable("http_500"), "SOURCE_UNREACHABLE"),
    ],
)
def test_a_failed_probe_stores_nothing(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, error: Exception, code: str
) -> None:
    async def _fail(*_: Any, **__: Any) -> source_probes.Probe:
        raise error

    monkeypatch.setattr(source_probes, "probe", _fail)
    assert _code(app.handle_knowledge_source_add(_add())) == code
    assert fake.rows == {}


def test_a_folder_config_naming_docx_is_stored_in_the_table_s_order_and_probed(
    fake: _Store,
) -> None:
    config = {"folder_ids": [FOLDER], "include": ["docx", "pdf"]}
    out = asyncio.run(app.handle_knowledge_source_add(_add(config=config)))
    assert out.config["include"] == ["pdf", "docx"]
    assert fake.rows[(ORG, NS, "design-decks")].config == {"include": ["pdf", "docx"]}
    assert fake.probes[-1][1]["include"] == ["pdf", "docx"]


def _purged_source(fake: _Store) -> KnowledgeSource:
    """A listed source whose revocation purge is done: 14 copies removed, 12 purged for
    good and 2 that hold 3 defers."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, "design-decks")]
    learned = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
    fake.revocations[src.source_id] = Revocation(
        org=ORG,
        namespace=NS,
        name=src.name,
        source_id=src.source_id,
        kind="gdrive",
        homes=(NS,),
        tag="source:design-decks",
        prefix="",
        cause="credential_revoked",
        learned_at=learned,
        due_by=datetime(2026, 4, 1, 10, 0, tzinfo=UTC),
        state="done",
        removed=14,
        purged=12,
        deferred=2,
        hold_ids=(3,),
        done_at=datetime(2026, 4, 1, 9, 40, tzinfo=UTC),
    )
    return src


def test_list_and_inspect_show_a_revocation_purge_its_holds_to_an_admin_alone(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source's revocation purge is left out of its sync block, when its
    deferring holds are shown to a caller who is not an admin of the namespace, or when
    a mirrored source's counts are shown to anyone but such an admin."""
    src = _purged_source(fake)
    listed = KnowledgeSourceListInput(org=ORG, namespace=NS)
    inspected = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=src.name)
    for admin in (True, False):
        monkeypatch.setattr(app._WorkerViewer, "admin", AsyncMock(return_value=admin))
        entry = asyncio.run(app.handle_knowledge_source_list(listed)).sources[0]
        shown = asyncio.run(app.handle_knowledge_source_inspect(inspected))
        for sync in (entry.sync, shown.sync):
            assert sync.revocation is not None
            got = sync.revocation.model_dump()
            assert got == {
                "state": "done",
                "learned_at": "2026-04-01T09:00:00+00:00",
                "due_by": "2026-04-01T10:00:00+00:00",
                "done_at": "2026-04-01T09:40:00+00:00",
                "removed": 14,
                "purged": 12,
                "deferred": 2,
                "hold_ids": ["H-3"] if admin else None,
            }
    fake.rows[(ORG, NS, src.name)] = dataclasses.replace(src, access=domain.MIRRORED_ACCESS)
    for admin, counts in ((False, (0, 0, 0)), (True, (14, 12, 2))):
        monkeypatch.setattr(app._WorkerViewer, "admin", AsyncMock(return_value=admin))
        revocation = (
            asyncio.run(app.handle_knowledge_source_list(listed)).sources[0].sync.revocation
        )
        assert revocation is not None
        assert (revocation.removed, revocation.purged, revocation.deferred) == counts


def _narrowed() -> contextlib.AbstractContextManager[None]:
    """A request narrowed to an audience: a group, which is neither the caller alone nor
    a person the request reads as."""
    audience = reach.Audience("group", name="g", sent="group:g")
    return reach.bound(reach.Reach(org=ORG, audience=audience))


def _gate_answers_admin(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """`row_in_scope` passing every role, as it passes a namespace admin's request, and
    the log of what it was asked. It takes keywords: `_WorkerViewer._role` passes
    `hides_answer`, and reads a stub that raises on it as a refusal."""
    asked: list[tuple[Any, ...]] = []

    async def admin(*args: Any, **kwargs: Any) -> bool:
        asked.append((*args, kwargs))
        return True

    monkeypatch.setattr(app.authz, "row_in_scope", admin)
    return asked


def test_a_source_read_narrowed_to_an_audience_is_no_administrator_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request narrowed to an audience reads a namespace's sources as its
    administrator, or asks the gate for the admin role to decide it, or when a request
    for the caller alone that the gate passes does not."""
    asked = _gate_answers_admin(monkeypatch)
    viewer = app._WorkerViewer(app._Caller())
    with _narrowed():
        assert asyncio.run(viewer.admin_in(ORG, NS)) is False
    assert asked == []
    assert asyncio.run(viewer.admin_in(ORG, NS)) is True
    assert asked == [(ORG, NS, Role.ADMIN, {"hides_answer": False})]


def test_list_and_inspect_narrowed_to_an_audience_answer_a_revocation_purge_as_to_a_reader(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source read narrowed to an audience names the holds that defer a
    revocation purge, lists the purge of a source the list does not hold, counts a
    mirrored source's, or answers the purge's state, times or counts otherwise for a
    source whose copies are in no mirror, or when an admin's read for the caller alone
    names no hold."""
    src = _purged_source(fake)
    done = fake.revocations[src.source_id]
    # A source the list does not hold, whose purge is pending again under the hold.
    fake.revocations["s-stopped"] = dataclasses.replace(
        done, name="old-drive", source_id="s-stopped", state="pending", done_at=None
    )
    asked = _gate_answers_admin(monkeypatch)
    listed = KnowledgeSourceListInput(org=ORG, namespace=NS)
    inspected = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=src.name)

    def read() -> dict[str, dict[str, Any]]:
        """Each revocation block answered, whole."""
        out = asyncio.run(app.handle_knowledge_source_list(listed))
        shown = asyncio.run(app.handle_knowledge_source_inspect(inspected))
        blocks = {
            "list": out.sources[0].sync.revocation,
            "inspect": shown.sync.revocation,
            **{f"revoked {r.name}": r.revocation for r in out.revoked_sources},
        }
        return {where: block.model_dump() for where, block in blocks.items() if block is not None}

    def admin_asked() -> list[tuple[Any, ...]]:
        return [call for call in asked if call[2] is Role.ADMIN]

    with _narrowed():
        narrowed = read()
    assert admin_asked() == []
    alone = read()
    assert admin_asked() != []  # the viewer itself ran: the gate made the caller an admin
    assert {w: (b["state"], b["deferred"], b["hold_ids"]) for w, b in alone.items()} == {
        "list": ("done", 2, ["H-3"]),
        "inspect": ("done", 2, ["H-3"]),
        "revoked old-drive": ("pending", 2, ["H-3"]),
    }
    assert narrowed == {where: {**alone[where], "hold_ids": None} for where in ("list", "inspect")}
    fake.rows[(ORG, NS, src.name)] = dataclasses.replace(src, access=domain.MIRRORED_ACCESS)
    with _narrowed():
        counted = read()
    assert {w: (b["removed"], b["purged"], b["deferred"]) for w, b in counted.items()} == {
        "list": (0, 0, 0),
        "inspect": (0, 0, 0),
    }


def test_a_connected_sources_revocation_purge_is_shown_to_its_admins_not_its_readers(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the revocation purge of a connected source, whose sync block only its
    owner with standing is shown, is shown to a reader of the namespace who is neither
    that owner nor an admin of the namespace."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, "design-decks")]
    fake.rows[(ORG, NS, src.name)] = dataclasses.replace(
        src, credential_mode="connected", owner_subject="someone-else"
    )
    learned = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)
    fake.revocations[src.source_id] = Revocation(
        org=ORG,
        namespace=NS,
        name=src.name,
        source_id=src.source_id,
        kind="gdrive",
        homes=(NS,),
        tag="source:design-decks",
        prefix="",
        cause="credential_revoked",
        learned_at=learned,
        due_by=learned + timedelta(hours=1),
    )
    listed = KnowledgeSourceListInput(org=ORG, namespace=NS)
    inspected = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=src.name)
    for admin in (False, True):
        monkeypatch.setattr(app._WorkerViewer, "admin", AsyncMock(return_value=admin))
        entry = asyncio.run(app.handle_knowledge_source_list(listed)).sources[0]
        shown = asyncio.run(app.handle_knowledge_source_inspect(inspected))
        for sync in (entry.sync, shown.sync):
            assert (sync.revocation is not None) is admin, admin


def test_list_answers_the_pending_purge_of_a_source_it_no_longer_lists(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pending revocation purge of a source no longer listed, such as a
    connected source whose account was disconnected, is answered by no list, when a listed
    source's entry is answered there too, or when a stopped source's entry is shown to a
    reader who is not an admin of the namespace, but for an assigned source's."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, "design-decks")]
    learned = datetime(2026, 4, 1, 9, 0, tzinfo=UTC)

    def entry(name: str, source_id: str, **more: Any) -> Revocation:
        fields: dict[str, Any] = {
            "org": ORG,
            "namespace": NS,
            "name": name,
            "source_id": source_id,
            "kind": "gdrive",
            "homes": (NS,),
            "tag": domain.source_id_tag(source_id),
            "prefix": "",
            "cause": "credential_revoked",
            "learned_at": learned,
            "due_by": learned + timedelta(hours=1),
        }
        return Revocation(**(fields | more))

    fake.revocations = {
        src.source_id: entry(src.name, src.source_id),
        "s-stopped": entry("old-drive", "s-stopped"),
        "s-pages": entry("old-pages", "s-pages", tag="", prefix=assigned_prefix("s-pages")),
    }
    listed = KnowledgeSourceListInput(org=ORG, namespace=NS)
    for admin, names in ((True, ["old-drive", "old-pages"]), (False, ["old-pages"])):
        monkeypatch.setattr(app._WorkerViewer, "admin_in", AsyncMock(return_value=admin))
        out = asyncio.run(app.handle_knowledge_source_list(listed))
        assert [r.name for r in out.revoked_sources] == names
        shown = out.revoked_sources[-1].revocation
        assert (shown.state, shown.due_by, shown.hold_ids) == (
            "pending",
            "2026-04-01T10:00:00+00:00",
            [] if admin else None,
        )
        assert out.sources[0].sync.revocation is not None


def test_list_and_inspect_return_config_and_sync_never_the_credential(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    _mined(fake)
    fake.states["design-decks"] = {
        "state_value": "stamp",
        "detail": json.dumps(
            {
                "requested_at": "t",
                "full": True,
                "pending_extract": 1,
                "mined": {"https://x/mined": "r1"},
                "status": "ok",
                "changed": 2,
                "full_listed_at": "t0",
                "last_full_at": "t-last",
                "first_full_at": "t-first",
            }
        ),
    }
    monkeypatch.setattr(settings, "knowledge_source_sync_enabled", True)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert [s.name for s in listed.sources] == ["design-decks"]
    assert listed.enabled
    sync = listed.sources[0].sync.model_dump()
    assert (sync["requested_at"], sync["status"], sync["changed"]) == ("t", "ok", 2)
    # When the last and the first full listing completed, as the sync state holds them.
    assert (sync["last_full_at"], sync["first_full_at"]) == ("t-last", "t-first")
    # The pending count is shown, never the mined documents' addresses.
    # The fields only a source assigned to a worker subject fills stay empty.
    assigned_only = {"reason", "verified_at", "copies_expired_at", "silent", "next_due_at"}
    assigned_only |= {"copies_withheld_at", "copies_delete_at", "copies_withheld"}
    assigned_only |= {"verified_gap_seconds", "outside_bound"}
    assigned_only |= {"absent_held", "copies", "reader_stats", "failed_reasons"}
    assigned_only |= {"dropped_elements"}
    assigned_only |= {"profile_changed", "fields", "identities", "api_version_held"}
    assigned_only |= {"objects_audio", "objects_video", "objects_document"}
    # Derived from the setting when shown, never stored; empty with no revoked token. A
    # recording source read by scope shows its window from its stored cursor.
    derived = {"revoked_purge_at", "window_phase", "window_end"}
    # A github source's, from each repository's state; empty for any other kind. A page
    # store workspace source's traversal, and a page store source's id pass, from its
    # stored state; null for any other.
    derived |= {"repositories", "traversal", "unshare"}
    # Counted by the list from the source's held values, and when read from its waits;
    # never stored.
    counted = {"held_now", "failed_counts"}
    # Judged by the list from the stored state, as the org-wide list judges it.
    judged = {"health", "last_success_age_s", "lag_bound_s"}
    # Read from the revocation purge queue; null with no entry.
    queued = {"revocation"}
    # A recording source's, from its governance state while it follows the store.
    governed = {"store_deleted_held"}
    # From the change notifications the state records, to a namespace admin: none here.
    hinted = {"last_hint_at", "hint_share"}
    # Left out while the last turn unfurled no link.
    omitted = {"unfurl"}
    shown = set(domain.SYNC_FIELDS) - omitted | assigned_only | derived | counted | judged | queued
    shown |= governed | hinted
    assert set(sync) == shown and sync["pending_extract"] == 1
    assert not any(sync[field] for field in assigned_only | derived | queued | governed | hinted)
    # A source that is not assigned is in none of the list's counts.
    assert listed.copy_counts.model_dump() == {
        "expired_sources_week": 0,
        "silent_sources": 0,
        "withheld_sources": 0,
    }
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.documents[0].source_uri == "https://x/1"
    sealed = fake.rows[(ORG, NS, "design-decks")].credential_enc
    assert sealed and sealed != SECRET
    for entry in (listed.sources[0], seen):
        assert (entry.credential_mode, entry.access, entry.owner_subject) == (
            "shared",
            "namespace",
            "",
        )
    for answer in (listed, seen):
        values: list[Any] = [answer.model_dump(mode="json")]
        while values:
            value = values.pop()
            if isinstance(value, dict):
                for key, item in value.items():
                    assert "credential" not in key.lower() or key == "credential_mode"
                    assert key.lower() not in {
                        "access_token",
                        "refresh_token",
                        "client_secret",
                        "private_key",
                        "authorization",
                    }
                    values.append(item)
            elif isinstance(value, list):
                values.extend(value)
            elif isinstance(value, str):
                assert all(secret not in value for secret in (SECRET, sealed, "x/mined"))
        assert all(secret not in answer.model_dump_json() for secret in (SECRET, sealed, "x/mined"))


def test_list_and_inspect_show_what_the_last_listing_did_not_read_to_admins_alone(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, no_grant_reads: None
) -> None:
    """Fails when an admin is not shown the last full listing's unread record, inspect
    leaves out its sampled items or reads them with less consistency than the state that
    names their listing, or a writer is shown any of it."""
    from server.core.ch import sequential_reads_active
    from server.knowledge.app import source_unread
    from server.knowledge.domain.source_unread import Part, Summary
    from tests.unit.principals import acting_as

    asyncio.run(app.handle_knowledge_source_add(_add()))
    summary = Summary("pass-1", "2026-12-20T08:00:00+00:00", Part({"excluded": 1}), Part())
    fake.states["design-decks"] = {
        "state_value": "stamp",
        "detail": json.dumps({"status": "ok", "unread": summary.stored()}),
    }
    row = {
        "namespace": NS,
        "reason": "excluded",
        "rule_id": "r-1",
        "address": "https://docs.example.com/a",
        "item_key": "",
        "item_private": False,
        "seen_at": datetime(2026, 12, 20, 8, 0, tzinfo=UTC),
    }

    sequential: list[bool] = []

    async def read_listing(org: str, namespaces: list[str], sid: str, lid: str) -> Any:
        assert (namespaces, lid) == ([NS], "pass-1")
        sequential.append(sequential_reads_active())
        return [row]

    monkeypatch.setattr(source_unread.store, "read_listing", read_listing)
    list_body = KnowledgeSourceListInput(org=ORG, namespace=NS)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    with acting_as(_auth(Role.ADMIN)):
        listed = asyncio.run(app.handle_knowledge_source_list(list_body))
        seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    shown = listed.sources[0].unread
    assert shown is not None and (shown.listing_id, shown.counts) == ("pass-1", {"excluded": 1})
    assert shown.items == []
    assert seen.unread is not None
    assert [(i.reason, i.rule_id, i.address) for i in seen.unread.items] == [
        ("excluded", "r-1", "https://docs.example.com/a")
    ]
    assert sequential == [True]
    with acting_as(_auth(Role.WRITER)):
        listed = asyncio.run(app.handle_knowledge_source_list(list_body))
        seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert listed.sources[0].unread is None and seen.unread is None


def test_a_mirrored_sources_unread_record_goes_to_platform_admins_alone(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, no_grant_reads: None
) -> None:
    """Fails when an admin below platform admin is answered anything computed from a
    mirrored source's record (an address, a count or a keep-out line) or its request reads
    the mirror, when a platform admin is not shown the record from the mirror row, or when
    another org's admin is shown the source at all."""
    from server.knowledge.api.models_source_unread import KnowledgeSourceUnread
    from server.knowledge.app import mirrors, source_passes, source_unread
    from server.knowledge.domain.source_unread import Part, PersonLine, Summary
    from tests.unit.principals import acting_as

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    src = fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)
    fake.states[src.name] = {"state_value": "", "detail": json.dumps({"status": "ok"})}
    line = PersonLine("entry-1", "2026-12-01T00:00:00+00:00", 1)
    summary = Summary(
        "pass-1", "2026-12-20T08:00:00+00:00", Part(), Part({"excluded": 2}, person=(line,))
    )
    row = {
        "namespace": "mirror-1",
        "reason": "excluded",
        "rule_id": "r-1",
        "address": "https://docs.example.com/private",
        "item_key": "",
        "item_private": True,
        "seen_at": datetime(2026, 12, 20, 8, 0, tzinfo=UTC),
    }
    mirror_reads: list[str] = []

    async def live_mirror(org: str, namespace: str) -> str:
        return "mirror-1" if org == ORG else ""

    async def read_mirror(org: str, ns: str, names: dict[str, str], **_: Any) -> Any:
        mirror_reads.append(ns)
        return {n: fake.states[n] for n in names if n in fake.states}

    async def read_listing(org: str, namespaces: list[str], sid: str, lid: str) -> Any:
        mirror_reads.extend(n for n in namespaces if n != NS)
        return [row] if "mirror-1" in namespaces and src.source_id in fake.states else []

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(app.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(source_passes.source_store, "read_states", read_mirror)
    monkeypatch.setattr(source_unread.store, "read_listing", read_listing)
    list_body = KnowledgeSourceListInput(org=ORG, namespace=NS)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=src.name)

    def answers(platform_admin: bool) -> tuple[Any, Any]:
        monkeypatch.setattr(authz, "is_platform_admin", lambda _auth: platform_admin)
        with acting_as(_auth(Role.ADMIN)):
            listed = asyncio.run(app.handle_knowledge_source_list(list_body))
            seen = asyncio.run(app.handle_knowledge_source_inspect(body))
        return listed, seen

    unseeded = answers(False)
    fake.states[src.source_id] = {
        "state_value": "",
        "detail": json.dumps({"unread": summary.stored()}),
    }
    seeded = answers(False)
    private_only = KnowledgeSourceUnread(listing_id="", at="", private_only=True)
    assert seeded[0].sources[0].unread == seeded[1].unread == private_only
    assert [a.model_dump_json() for a in seeded] == [a.model_dump_json() for a in unseeded]
    assert mirror_reads == []
    # A platform admin reads the mirror once a request, and is shown the private part.
    whole = answers(True)
    listed, seen = whole[0].sources[0].unread, whole[1].unread
    assert listed is not None and seen is not None and not listed.private_only
    assert listed.counts == seen.counts == {"excluded": 2}
    assert [(i.rule_id, i.entry_id, i.address) for i in listed.items] == [("person", "entry-1", "")]
    assert [i.address for i in seen.items] == ["", "https://docs.example.com/private"]
    assert mirror_reads == ["mirror-1", "mirror-1", "mirror-1"]
    # Another org's admin is shown no source, so no record.
    with acting_as(_auth(Role.ADMIN, org="other-org")):
        other = asyncio.run(
            app.handle_knowledge_source_list(
                KnowledgeSourceListInput(org="other-org", namespace=NS)
            )
        )
    assert other.sources == []


class _Counted:
    """The fake store with each call's name recorded, in order."""

    def __init__(self, inner: _Store, calls: list[str]) -> None:
        self._inner, self._calls = inner, calls

    def __getattr__(self, name: str) -> Any:
        call = getattr(self._inner, name)

        async def counted(*args: Any, **kw: Any) -> Any:
            self._calls.append(name)
            return await call(*args, **kw)

        return counted


def test_every_source_answer_states_its_access_rule(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed = asyncio.run(app.handle_knowledge_source_add(_add(dry_run=True)))
    added = asyncio.run(app.handle_knowledge_source_add(_add()))
    calls: list[str] = []
    monkeypatch.setattr(app, "store", _Counted(fake, calls))
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    # The rule is computed from the row the list read: no statement is added for it.
    assert calls == ["list_sources", "read_states", "directory_row"]
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    for answer in (probed, added, listed.sources[0], seen):
        assert answer.access_rule is not None
        assert answer.access_rule.model_dump() == {
            "reader_policy": "collection_wide",
            "reason": "",
            "stores_copy": True,
            "later_matches": True,  # a folder lists what is in it on each pass
            "limits": [],
            "permission_lag_bound_s": None,  # only a mirrored source has a bound
            "capped": False,
            "recheck_after_s": None,  # only a source read per item takes one
        }
    # A worker row states no rule, and nothing that follows from its items.
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(
        fake.rows[key],
        worker_history=domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    worker = listed.sources[0].access_rule
    assert worker is not None and worker.model_dump(exclude_defaults=True) == {
        "reader_policy": "not_stated"
    }


def test_unknown_sources_are_not_found(fake: _Store) -> None:
    assert (
        _code(
            app.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="nope")
            )
        )
        == "SOURCE_NOT_FOUND"
    )
    assert (
        _code(
            app.handle_knowledge_source_sync_now(
                KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="nope")
            )
        )
        == "SOURCE_NOT_FOUND"
    )
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace="other"))
    )
    assert listed.sources == []


def test_rotate_replaces_only_the_credential(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    before = fake.rows[(ORG, NS, "design-decks")]
    new = SECRET.replace("a@b", "c@d")
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential=new)
    out = asyncio.run(app.handle_knowledge_source_rotate(body))
    after = fake.rows[(ORG, NS, "design-decks")]
    assert out.probe.documents == 3 and out.rotated_at
    assert unseal("knowledge_sources.credential", after.credential_enc) == new
    assert (after.kind, after.config, after.created_by, after.created_at) == (
        before.kind,
        before.config,
        before.created_by,
        before.created_at,
    )


def test_check_with_a_credential_that_no_longer_opens_fails_closed(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    monkeypatch.setattr(settings, "sealing_secret", "another-root-secret")
    out = asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    assert not out.reachable and out.summary.startswith("credential_invalid")
    assert len(fake.probes) == 1  # the add's only


def test_check_reports_the_probe(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    out = asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    assert out.reachable and out.documents == 3 and out.checked_at
    assert fake.probes[-1][2] == SECRET


def test_remove_needs_the_name_and_keeps_documents_by_default(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    wrong = KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name="design-decks", confirm="x")
    assert _code(app.handle_knowledge_source_remove(wrong)) == "CONFIRM_REQUIRED"
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    out = asyncio.run(app.handle_knowledge_source_remove(body))
    assert out.documents_pending == 0
    assert fake.rows[(ORG, NS, "design-decks")].active is False
    # the add's reset, and the removal's mark
    assert _unmarked(fake, "design-decks") == {"state_value": "", "detail": "{}"}
    # The name is free again, and the add's fresh state carries no removal's mark.
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert domain.REMOVAL_MARK not in json.loads(fake.states["design-decks"]["detail"])


@pytest.mark.parametrize(
    "call",
    [
        lambda: app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="design-decks")
        ),
        lambda: app.handle_knowledge_source_rotate(
            KnowledgeSourceRotateInput(
                org=ORG, namespace=NS, name="design-decks", credential=SECRET
            )
        ),
        lambda: app.handle_knowledge_source_sync_now(
            KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
        ),
        lambda: app.handle_knowledge_source_update(
            KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", include=["pdf"])
        ),
    ],
)
def test_a_mirrored_source_is_refused(fake: _Store, call: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)
    assert _code(call()) == "SOURCE_NOT_SERVED"


def _refused(call: Any) -> tuple[str, str, str]:
    with pytest.raises(ValidationError) as e:
        asyncio.run(call)
    detail = e.value.to_detail()
    return str(detail["code"]), str(detail.get("reason", "")), str(e.value)


def test_a_rolling_drive_source_is_never_mined(fake: _Store, fleet: Any) -> None:
    """Fails when a decision is mined from a copy derived again within a window: a Drive
    source stores mining off when the add leaves it out, refuses it sent on at the add
    and at an update, and a row that still says on lists it off."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    assert fake.rows[key].mine_decisions is False
    code, reason, text = _refused(
        app.handle_knowledge_source_add(_add(name="plans", mine_decisions=True))
    )
    assert (code, reason) == ("BAD_CONFIG", "mine_decisions") and "rolling_days" in text
    assert (ORG, NS, "plans") not in fake.rows
    asyncio.run(app.handle_knowledge_source_add(_add(name="notes", mine_decisions=False)))
    assert fake.rows[(ORG, NS, "notes")].mine_decisions is False
    before = dict(fake.rows)
    code, reason, _ = _refused(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert (code, reason) == ("BAD_CONFIG", "mine_decisions") and fake.rows == before
    # A row stored before the window applied, with mining on, is not mined.
    fake.rows[key] = dataclasses.replace(fake.rows[key], mine_decisions=True)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert {s.name: s.mine_decisions for s in listed.sources}["design-decks"] is False
    # Kept as any source (a terms attestation and no `rolling_days`), it is mined.
    _mined(fake)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert {s.name: s.mine_decisions for s in listed.sources}["design-decks"] is True


@pytest.mark.parametrize("mode", ["connected", "crawl"])
def test_a_connected_or_crawl_drive_source_is_rolling_with_the_defaults(mode: str) -> None:
    """Fails when a mirrored Drive source is not rolling with the type's defaults: it
    takes no `kind_options`, so its window is 28 days with re-derivation on."""
    src = KnowledgeSource(ORG, NS, "drive", "gdrive", "id-drive", credential_mode=mode)
    assert rolling.rolling_of(src) == rolling.Rolling(28, True)


@pytest.mark.parametrize("mode", ["connected", "crawl"])
@pytest.mark.parametrize("options", [{"rolling_days": 10}, {"rolling_rederive": False}])
def test_a_connected_or_crawl_drive_source_takes_no_rolling_option(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, mode: str, options: dict[str, Any]
) -> None:
    """Fails when a connected or crawl Drive source takes a window or a strict mode of its
    own: it keeps the type's defaults, so `rolling_days` and `rolling_rederive` are
    refused at its add and at its update, before the mode's own handler, and nothing is
    written."""
    from server.knowledge.app import connected_sources, crawl_sources

    async def _must_not_run(*_: Any, **__: Any) -> Any:
        raise AssertionError("the call reached the mode's own handler")

    for handler in ("add", "update"):
        monkeypatch.setattr(crawl_sources, handler, _must_not_run)
        monkeypatch.setattr(connected_sources, handler, _must_not_run)
    body = _add(name="drive", credential_mode=mode, kind_options=options)
    assert _refused(app.handle_knowledge_source_add(body))[:2] == ("BAD_CONFIG", "kind_options")
    assert (ORG, NS, "drive") not in fake.rows
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], credential_mode=mode)
    before = dict(fake.rows)
    code, reason, _ = _refused(app.handle_knowledge_source_update(_update(kind_options=options)))
    assert (code, reason) == ("BAD_CONFIG", "kind_options") and fake.rows == before


def test_inspect_counts_the_decisions_mined_from_the_source_s_documents(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the counts are read for another source or namespace, or when a failed
    read fails the source's inspect instead of leaving zero counts and a note."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    reads: list[tuple[str, ...]] = []

    async def cascade_by_source(org: str, ns: str, name: str) -> Any:
        reads.append(("cascade", org, ns, name))
        return app.decision_lineage.CascadeTally(retired=4, deleted=1, kept=2)

    async def source_decisions(org: str, ns: str, name: str) -> Any:
        reads.append(("decisions", org, ns, name))
        return app.decision_lineage.SourceTally(unfrozen=5, frozen=3)

    monkeypatch.setattr(app.decision_lineage, "cascade_by_source", cascade_by_source)
    monkeypatch.setattr(app.decision_lineage, "source_decisions", source_decisions)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.cascade.model_dump() == {"retired": 4, "deleted": 1, "kept": 2}
    assert seen.decisions.model_dump() == {"unfrozen": 5, "frozen": 3}
    assert reads == [
        ("cascade", ORG, NS, "design-decks"),
        ("decisions", ORG, NS, "design-decks"),
    ]

    async def down(*_: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(app.decision_lineage, "source_decisions", down)

    async def inspect_noted() -> tuple[Any, list[str]]:
        degradations.begin()
        return await app.handle_knowledge_source_inspect(body), degradations.current()

    seen, noted = asyncio.run(inspect_noted())
    assert seen.cascade.model_dump() == {"retired": 0, "deleted": 0, "kept": 0}
    assert seen.decisions.model_dump() == {"unfrozen": 0, "frozen": 0}
    assert any(n.startswith("knowledge.source.inspect: decision_counts_unread") for n in noted)


def test_inspect_lists_no_document_a_read_leaves_out(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when inspect, which every reader of the namespace calls, names a document of
    a source withheld past its deletion bound, of any source while the namespace's
    withhold cards were not read, or one the caller's label condition hides: a served read
    answers none of them."""
    from server.knowledge.app import copy_freshness
    from server.knowledge.store import documents as documents_store

    asyncio.run(app.handle_knowledge_source_add(_add()))
    tag = domain.source_tag("design-decks")
    stored = {"https://x/1": "Deck", "https://x/2": "Plan"}
    hidden: set[str] = set()
    held = {"withheld": copy_freshness.Withheld()}

    async def source_documents(org: str, ns: str, tag_: str) -> list[dict[str, Any]]:
        return [{"source_uri": u, "title": t, "tags": [tag_]} for u, t in stored.items()]

    async def tags_of(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, list[str]]:
        return {u: [tag] for u in uris if u in stored}

    async def label_hidden(org: str, ns: str, uris: list[str], **_: Any) -> set[str]:
        return hidden & set(uris)

    async def native(org: str, namespaces: Any, ch: Any) -> copy_freshness.Withheld:
        return held["withheld"]

    monkeypatch.setattr(fake, "source_documents", source_documents)
    monkeypatch.setattr(documents_store, "tags_of", tags_of)
    monkeypatch.setattr(documents_store, "label_hidden", label_hidden)
    monkeypatch.setattr(copy_freshness, "_native", native)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")

    def listed() -> list[tuple[str, str]]:
        seen = asyncio.run(app.handle_knowledge_source_inspect(body))
        return [(d.source_uri, d.title) for d in seen.documents]

    assert listed() == list(stored.items())
    hidden.add("https://x/2")
    assert listed() == [("https://x/1", "Deck")]
    hidden.clear()
    held["withheld"] = copy_freshness.Withheld(org=ORG, tagged=frozenset({(NS, tag)}))
    assert listed() == []
    held["withheld"] = copy_freshness.Withheld(org=ORG, unread_native=frozenset({NS}))
    assert listed() == []


def _retirement_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[Any, ...]], dict[str, bool]]:
    """The two retirement reads, answering one count and one listing: the log of each
    read, and who administers which namespace, which the test sets."""
    from server.knowledge.store import document_removals as removals_store

    reads: list[tuple[Any, ...]] = []
    at = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)

    async def summary(org: str, ns: str, *, source_name: str, days: int) -> Any:
        reads.append(("summary", org, ns, source_name, days))
        return [removals_store.RetirementTally("listing", "store_retired", 3, at)]

    async def last(org: str, ns: str, *, source_name: str, days: int) -> Any:
        reads.append(("last", org, ns, source_name, days))
        return removals_store.ListingRecord(at, "p_1", 40, "cd" * 32, "", 3)

    reach = authz.row_reach

    async def admin(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return admin_of.get(ns, False) if role is Role.ADMIN else await reach(org, ns, role)

    admin_of: dict[str, bool] = {}
    monkeypatch.setattr(app.removals_store, "retirement_summary", summary)
    monkeypatch.setattr(app.removals_store, "last_listing", last)
    monkeypatch.setattr(authz, "row_reach", admin)
    return reads, admin_of


def test_inspect_shows_an_admin_how_the_source_s_documents_were_retired(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the retirements are read for another source or namespace, shown to a
    caller who does not administer the source's namespace, or when a failed read fails
    the inspect instead of leaving them unset with a note."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    reads, admin_of = _retirement_reads(monkeypatch)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.retirements is None and reads == []
    assert "retirements" not in seen.model_dump(mode="json", exclude_none=True)

    reads.clear()
    admin_of[NS] = True
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.retirements is not None
    assert seen.retirements.model_dump() == {
        "days": app.RETIREMENT_WINDOW_DAYS,
        "counts": [
            {
                "mechanism": "listing",
                "cause": "store_retired",
                "count": 3,
                "last_at": "2026-12-01T09:30:00+00:00",
            }
        ],
        "last_listing": {
            "at": "2026-12-01T09:30:00+00:00",
            "pass_id": "p_1",
            "listing_count": 40,
            "listing_digest": "cd" * 32,
            "profile_digest": "",
            "retired": 3,
        },
    }
    window = (ORG, NS, "design-decks", app.RETIREMENT_WINDOW_DAYS)
    assert sorted(reads) == [("last", *window), ("summary", *window)]

    async def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(app.removals_store, "last_listing", down)

    async def inspect_noted() -> tuple[Any, list[str]]:
        degradations.begin()
        return await app.handle_knowledge_source_inspect(body), degradations.current()

    seen, noted = asyncio.run(inspect_noted())
    assert seen.retirements is None
    assert any(n.startswith("knowledge.source.inspect: retirements_unread") for n in noted)


@pytest.mark.parametrize("platform_admin", [False, True])
def test_a_mirrored_source_s_retirements_are_a_platform_admin_s_alone(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, platform_admin: bool
) -> None:
    """Fails when an admin of the namespace who is no platform admin is shown how a
    mirrored source's copies were retired, or when they are read outside its mirror,
    which the registry row does not name."""
    from server.knowledge.app import mirrors

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)

    async def live_mirror(org: str, ns: str) -> str:
        assert (org, ns) == (ORG, NS)
        return "mirror-of-the-namespace"

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    reads, admin_of = _retirement_reads(monkeypatch)
    admin_of[NS] = True  # an admin of the namespace either way
    monkeypatch.setattr(authz, "is_platform_admin", lambda _auth: platform_admin)
    src = fake.rows[key]
    output = SimpleNamespace(retirements=None)
    viewer = app._WorkerViewer(app._Caller())
    asyncio.run(app._fill_retirements(src, output, viewer))  # type: ignore[arg-type]
    if not platform_admin:
        assert output.retirements is None and reads == []
        return
    assert output.retirements is not None
    assert {r[2] for r in reads} == {"mirror-of-the-namespace"}


@pytest.mark.parametrize("mirrored", [True, False])
def test_a_read_narrowed_to_an_audience_answers_no_retirements(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, mirrored: bool
) -> None:
    """Fails when a read narrowed to an audience answers how a source's documents were
    retired, or reads it, for a caller who administers the source's namespace and is a
    platform admin, whether the source's copies are in a mirror or not, or when that
    caller's read for itself alone answers none."""
    from server.knowledge.app import mirrors

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    if mirrored:
        fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)

    async def live_mirror(org: str, ns: str) -> str:
        return "mirror-of-the-namespace"

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    reads, admin_of = _retirement_reads(monkeypatch)
    admin_of[NS] = True
    monkeypatch.setattr(authz, "is_platform_admin", lambda _auth: True)
    output = SimpleNamespace(retirements=None)

    def fill() -> None:
        viewer = app._WorkerViewer(app._Caller())
        asyncio.run(app._fill_retirements(fake.rows[key], output, viewer))  # type: ignore[arg-type]

    with _narrowed():
        fill()
    assert output.retirements is None and reads == []
    fill()
    assert output.retirements is not None and len(reads) == 2


def test_a_mirrored_source_with_no_mirror_yet_has_retired_nothing(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored source whose namespace has no mirror yet, so nothing synced
    or retired, is read anyway or noted as a failed read."""
    from server.knowledge.app import mirrors

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)

    async def live_mirror(org: str, ns: str) -> str:
        return ""

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    reads, _ = _retirement_reads(monkeypatch)
    monkeypatch.setattr(authz, "is_platform_admin", lambda _auth: True)
    output = SimpleNamespace(retirements=None)

    async def fill() -> list[str]:
        degradations.begin()
        viewer = app._WorkerViewer(app._Caller())
        await app._fill_retirements(fake.rows[key], output, viewer)  # type: ignore[arg-type]
        return degradations.current()

    assert asyncio.run(fill()) == [] and reads == []
    assert output.retirements == SourceRetirements(days=app.RETIREMENT_WINDOW_DAYS)


def test_inspect_counts_a_meeting_source_s_documents_by_their_turn_maps(fake: _Store) -> None:
    """Fails when the counts or a document's precision are read under another tag or
    namespace, or when a document's item time is not its upstream modified time."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.turn_counts = {"turn": 0, "marker": 412, "section": 3, "pending": 2}
    fake.precisions = {"https://x/1": "marker"}
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.time_precision_counts == {"turn": 0, "marker": 412, "section": 3, "pending": 2}
    [doc] = seen.documents
    assert (doc.time_precision, doc.item_time) == ("marker", "2026-03-04T10:00:00+00:00")
    assert fake.turn_reads == [
        ("counts", ORG, NS, "source:design-decks"),
        ("precisions", ORG, NS, ("https://x/1",)),
    ]


def test_a_source_without_meeting_or_chat_documents_answers_no_counts(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    # Every count zero: the source holds no meeting or chat document.
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.time_precision_counts == {}
    assert [d.time_precision for d in seen.documents] == [""]
    # A kind whose maps inspect does not count (`domain.turn_mapped`) is not read at all.
    fake.turn_reads.clear()
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], kind="github")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.time_precision_counts == {} and fake.turn_reads == []
    # The item time is the document's own, read with no turn map.
    assert [d.item_time for d in seen.documents] == ["2026-03-04T10:00:00+00:00"]


def test_a_recording_source_of_a_removed_provider_answers_no_turn_times(fake: _Store) -> None:
    """Fails when inspect counts `pending` for transcripts no backfill maps: a recording
    source of a removed provider keeps its stored transcripts, which never get a map, and
    the dashboard would say they are being read again forever."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(
        fake.rows[key], kind="recording", config={"provider": "meet", "ids": ["abc-defg-hij"]}
    )
    fake.turn_counts = {"turn": 0, "marker": 0, "section": 0, "pending": 7}
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.time_precision_counts == {} and fake.turn_reads == []
    assert [d.time_precision for d in seen.documents] == [""]


def test_an_unread_turn_map_count_leaves_a_note_and_no_counts(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.turn_counts = {"turn": 0, "marker": 412, "section": 0, "pending": 0}

    async def down(*_: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(app.discussion_turns, "precisions_of", down)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")

    async def inspect_noted() -> tuple[Any, list[str]]:
        degradations.begin()
        return await app.handle_knowledge_source_inspect(body), degradations.current()

    seen, noted = asyncio.run(inspect_noted())
    assert seen.time_precision_counts == {}
    assert [d.time_precision for d in seen.documents] == [""]
    assert any(n.startswith("knowledge.source.inspect: turn_times_unread") for n in noted)


def test_a_caller_not_shown_a_source_s_details_reads_no_turn_times(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(
        fake.rows[key],
        worker_history=domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    fake.turn_counts = {"turn": 0, "marker": 412, "section": 0, "pending": 0}
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert seen.time_precision_counts == {} and fake.turn_reads == []


def test_list_and_inspect_answer_a_mirrored_source_without_its_config(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    # Named, with `config` empty: as a build without items stores it.
    assert [s.name for s in listed.sources] == ["design-decks"] == [seen.name]
    assert listed.sources[0].config == {} and seen.config == {}
    # A mirror's turn maps are counted for nobody: its documents are the checked sample.
    assert seen.time_precision_counts == {} and fake.turn_reads == []


def test_list_names_each_source_s_extractors_with_counts_only_where_served(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extractors of each listed source come from its stored profile, with the counts
    its sync state holds for a source it serves and zero for a mirror; every answer names
    the shipped defaults, that of a namespace with no source too."""
    from server.knowledge.app import source_profile
    from server.knowledge.domain import reference_rules
    from server.knowledge.domain import source_profile as profiles
    from server.knowledge.store import source_rules as rules_store

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    rule = {
        "id": "deck_refs",
        "pattern": r"\bDECK-(?P<number>[0-9]{1,6})\b",
        "address": {"template": "https://decks.example.com/{number}", "context": "none"},
        "output": [{"type": "link", "relation": "references"}],
    }
    profile = profiles.SourceProfile.model_validate(
        {"extractors": [rule, {"default": "url_references"}]}
    )

    at = datetime(2026, 1, 1, tzinfo=UTC)

    async def rows(org: str, namespace: str, names: list[str]) -> dict[str, list[Any]]:
        src = fake.rows[key]
        return {
            "design-decks": [
                rules_store.profile_row(
                    src, kind, rule_id, value, created_by="ops@acme.com", created_at=at, version=1
                )
                for kind, rule_id, value in profiles.encode(profile, 1, extra={})
            ]
        }

    monkeypatch.setattr(source_profile, "read_profile_rows", rows)
    counts = {
        "deployment/deck_refs@1": {
            "matched": 5,
            "linked": 4,
            "dropped": {"x": 1},
            "read_in_part": 2,
        }
    }
    fake.states["design-decks"] = {
        "state_value": "",
        "detail": json.dumps({"status": "ok", "extractor_counts": counts}),
    }
    shipped = sorted(reference_rules.default_rules(), key=lambda r: r.id)
    defaults = [{"id": r.id, "version": r.version} for r in shipped]
    url = reference_rules.default_rule("url_references")

    def listed(namespace: str = NS) -> Any:
        body = KnowledgeSourceListInput(org=ORG, namespace=namespace)
        return asyncio.run(app.handle_knowledge_source_list(body))

    served = listed()
    # No version of the source has an audit to show.
    unaudited = {"serving": None, "labels": None, "lower_bound": None, "labels_to_promote": None}
    assert [d.model_dump() for d in served.extractor_defaults or []] == defaults
    assert [e.model_dump() for e in served.sources[0].extractors] == [
        {
            "id": "deck_refs",
            "version": 1,
            "origin": "deployment",
            "matched": 5,
            "linked": 4,
            "dropped": {"x": 1},
            "read_in_part": 2,
            **unaudited,
        },
        {
            "id": "url_references",
            "version": url.version,
            "origin": "default",
            "matched": 0,
            "linked": 0,
            "dropped": {},
            "read_in_part": 0,
            **unaudited,
        },
    ]
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)
    mirrored = listed().sources[0].extractors
    assert [(e.id, e.origin) for e in mirrored] == [
        ("deck_refs", "deployment"),
        ("url_references", "default"),
    ]
    assert [(e.matched, e.linked, e.dropped) for e in mirrored] == [(0, 0, {}), (0, 0, {})]
    empty = listed("other")
    assert empty.sources == []
    assert [d.model_dump() for d in empty.extractor_defaults or []] == defaults


def test_list_and_inspect_show_a_mirrored_source_s_sync_without_its_counts(
    fake: _Store,
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)
    detail = {
        "status": "ok",
        "last_synced_at": "2026-01-01T00:00:00+00:00",
        "documents_seen": 412,
        "changed": 3,
        "unconverted_reasons": {"too_large": 1},
        "error": "export f1: http_503",
    }
    fake.states["design-decks"] = {"state_value": "", "detail": json.dumps(detail)}
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    seen = asyncio.run(app.handle_knowledge_source_inspect(body))
    # What the mirror holds goes only to a platform admin: no count, reason or error.
    for sync in (listed.sources[0].sync, seen.sync):
        shown = sync.model_dump(exclude_defaults=True)
        assert shown == {"status": "ok", "last_synced_at": "2026-01-01T00:00:00+00:00"}


def test_a_mirrored_source_stays_mirrored_when_removed_or_retired(fake: _Store) -> None:
    # The later build retires its documents from the mirror by this value.
    for name in ("design-decks", "other"):
        asyncio.run(app.handle_knowledge_source_add(_add(name=name)))
        key = (ORG, NS, name)
        fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks", delete_documents=True
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    asyncio.run(app.deactivate_namespace_sources(ORG, NS))
    for name in ("design-decks", "other"):
        row = fake.rows[(ORG, NS, name)]
        assert not row.active and row.access == domain.MIRRORED_ACCESS


@pytest.mark.parametrize("pending_delete", [True, False])
def test_a_removed_mirrored_source_keeps_its_name_from_an_add(
    fake: _Store, pending_delete: bool
) -> None:
    # Its documents and any delete request for them stay with the build that writes
    # mirrors.
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(
        fake.rows[key], access=domain.MIRRORED_ACCESS, active=False, pending_delete=pending_delete
    )
    assert _code(app.handle_knowledge_source_add(_add())) == "SOURCE_NOT_SERVED"
    row = fake.rows[key]
    assert row.access == domain.MIRRORED_ACCESS and row.pending_delete is pending_delete


def test_a_removed_worker_source_keeps_its_name_from_an_add(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], credential_mode="worker", active=False)
    assert _code(app.handle_knowledge_source_add(_add())) == "SOURCE_WORKER_OWNED"
    assert fake.rows[key].credential_mode == "worker"
    # An active worker source's name is taken like any other.
    fake.rows[key] = dataclasses.replace(fake.rows[key], active=True)
    assert _code(app.handle_knowledge_source_add(_add())) == "SOURCE_EXISTS"


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("store unavailable"),
        OperationalError("HTTP driver received HTTP status 502"),
        DatabaseError("Code: 209. DB::NetException: Timeout exceeded while reading from socket"),
        DatabaseError("Code: 252. DB::Exception: Too many parts (3000) in table"),
    ],
    ids=["socket", "proxy-status", "no-answer-code", "passing-state"],
)
def test_remove_fails_closed_when_its_links_are_not_retracted(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """A failure a retry may pass while the source's links are retracted, the store down,
    no answer from a server, or ClickHouse in a state that clears by itself, answers a
    retryable 503 and leaves the source: the registry row stays active."""
    from server.core.errors import BackendUnavailableError

    async def down(src: Any) -> int:
        raise failure

    asyncio.run(app.handle_knowledge_source_add(_add()))
    monkeypatch.setattr(app.item_links_write, "retract_source", down)
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    with pytest.raises(BackendUnavailableError) as refused:
        asyncio.run(app.handle_knowledge_source_remove(body))
    assert refused.value.extra.get("retry_after_s") == 5
    assert "the source was not removed" in str(refused.value)
    assert fake.rows[(ORG, NS, "design-decks")].active is True


def test_remove_retracts_the_links_before_it_takes_the_lease(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large source's retraction outlasts the lease's bound on one write, so it runs
    before the lease. A source added again before the lease's read has its own links
    retracted under it before its removal, and once more after it."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    first = fake.rows[key]
    steps: list[str] = []

    async def retract(src: KnowledgeSource) -> int:
        steps.append(f"retract {src.source_id}")
        return 0

    @contextlib.asynccontextmanager
    async def _readded(org: str, namespace: str) -> AsyncIterator[None]:
        steps.append("lease")
        fake.rows[key] = dataclasses.replace(first, source_id="another")
        yield

    monkeypatch.setattr(app.item_links_write, "retract_source", retract)
    monkeypatch.setattr(app, "sources_lease", _readded)
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    assert steps == [f"retract {first.source_id}", "lease", "retract another", "retract another"]
    assert fake.rows[key].active is False


def test_a_removal_refused_after_its_retraction_leaves_the_items_to_derive_again(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal refused once its links were retracted, here by its journal entry after
    the source was added again, marks the `current` records of every source it retracted
    `pending`, so an item a racing wave wrote `current` over tombstoned rows is derived
    again; the refusal answers as it was raised, and the source stays."""
    from server.core.errors import OverloadedError

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    first = fake.rows[key]
    steps: list[str] = []

    async def retract(src: KnowledgeSource) -> int:
        steps.append(f"retract {src.source_id}")
        return 0

    async def mark(src: KnowledgeSource) -> int:
        steps.append(f"pending {src.source_id}")
        return 0

    @contextlib.asynccontextmanager
    async def readded(org: str, namespace: str) -> AsyncIterator[None]:
        fake.rows[key] = dataclasses.replace(first, source_id="another")
        yield

    @contextlib.asynccontextmanager
    async def refused(*_: Any, **__: Any) -> AsyncIterator[list[str]]:
        raise OverloadedError("the journal is busy; retry")
        yield []

    monkeypatch.setattr(app.item_links_write, "retract_source", retract)
    monkeypatch.setattr(app.item_links_write, "mark_source_pending", mark)
    monkeypatch.setattr(app, "sources_lease", readded)
    monkeypatch.setattr(app.governance_journal, "removal", refused)
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    with pytest.raises(OverloadedError, match="the journal is busy"):
        asyncio.run(app.handle_knowledge_source_remove(body))
    assert steps == [
        f"retract {first.source_id}",
        "retract another",
        f"pending {first.source_id}",
        "pending another",
    ]
    assert fake.rows[key].active is True


@pytest.mark.parametrize(
    "failure",
    [
        ValueError("unknown access"),
        DatabaseError("Code: 47. DB::Exception: Unknown expression identifier `marked`"),
    ],
    ids=["unknown-access", "refused-statement"],
)
def test_a_retraction_error_no_retry_passes_is_not_answered_as_retryable(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Only a failure a retry may pass turns into the retryable 503: an error no retry
    passes, such as an access this build does not know or a statement ClickHouse
    refuses, raises as it is and removes nothing."""

    async def refused(src: Any) -> int:
        raise failure

    asyncio.run(app.handle_knowledge_source_add(_add()))
    monkeypatch.setattr(app.item_links_write, "retract_source", refused)
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    with pytest.raises(type(failure)) as raised:
        asyncio.run(app.handle_knowledge_source_remove(body))
    assert raised.value is failure
    assert fake.rows[(ORG, NS, "design-decks")].active is True


def test_a_late_retraction_cut_in_the_leases_block_leaves_every_other_step(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The late retraction reads every derivation record of the namespace, so it runs
    last under the lease and is cut inside the lease's block: one that outlasts its share
    is logged, the block stays open, and every other step of the removal runs."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    steps: list[str] = []

    async def retract(src: KnowledgeSource) -> int:
        if "lease" in steps:  # the late pass, over a namespace too large for the block
            steps.append("late retraction")
            await asyncio.sleep(3600)
        return 0

    @contextlib.asynccontextmanager
    async def block(org: str, namespace: str) -> AsyncIterator[None]:
        steps.append("lease")
        end = time.monotonic() + 60
        async with asyncio.timeout(60):  # past it, the claim would answer ClaimExpired
            with rmt_carry.under_lease(end):
                yield
        steps.append("lease released")

    def recorded(name: str, step: Any) -> Any:
        async def run(*args: Any, **kwargs: Any) -> Any:
            steps.append(name)
            return await step(*args, **kwargs)

        return run

    for name in ("_drop_exclusions", "_drop_governance", "_cancel_candidates"):
        monkeypatch.setattr(app, name, recorded(name, getattr(app, name)))
    monkeypatch.setattr(
        app.catalog_admin, "blank_card", recorded("blank_card", app.catalog_admin.blank_card)
    )
    monkeypatch.setattr(app.item_links_write, "retract_source", retract)
    monkeypatch.setattr(app, "sources_lease", block)
    monkeypatch.setattr(app, "LATE_RETRACT_SHARE", 0.001)  # cut 60 ms into the block
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    with caplog.at_level(logging.WARNING, logger=app.log.name):
        out = asyncio.run(app.handle_knowledge_source_remove(body))
    assert out.name == "design-decks"
    assert steps == [
        "lease",
        "_drop_exclusions",
        "blank_card",
        "_drop_governance",
        "late retraction",
        "lease released",
        "_cancel_candidates",
    ]
    assert fake.rows[(ORG, NS, "design-decks")].active is False
    assert "late links of a removed source in acme not retracted: TimeoutError" in caplog.text


def test_remove_with_documents_marks_them_for_the_worker(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.states["design-decks"] = {"state_value": "stamp", "detail": json.dumps({"status": "ok"})}
    fake.documents["design-decks"] = 7
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks", delete_documents=True
    )
    assert asyncio.run(app.handle_knowledge_source_remove(body)).documents_pending == 7
    row = fake.rows[(ORG, NS, "design-decks")]
    assert (row.active, row.pending_delete, row.credential_enc) == (False, True, "")
    # The request is on the registry row; the sync state is left as it was, but for the
    # removal's mark.
    assert _unmarked(fake, "design-decks") == {
        "state_value": "stamp",
        "detail": json.dumps({"status": "ok"}),
    }


def test_a_source_retired_with_its_namespace_can_still_have_its_documents_retired(
    fake: _Store,
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    asyncio.run(app.deactivate_namespace_sources(ORG, NS))
    fake.documents["design-decks"] = 3
    keep = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    assert _code(app.handle_knowledge_source_remove(keep)) == "SOURCE_NOT_FOUND"
    body = keep.model_copy(update={"delete_documents": True})
    assert asyncio.run(app.handle_knowledge_source_remove(body)).documents_pending == 3
    row = fake.rows[(ORG, NS, "design-decks")]
    assert (row.active, row.pending_delete) == (False, True)


def test_a_delete_request_with_no_documents_yet_is_recorded_and_frees_the_name(
    fake: _Store,
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks", delete_documents=True
    )
    assert asyncio.run(app.handle_knowledge_source_remove(body)).documents_pending == 0
    # Recorded anyway: a sync turn running meanwhile may still write a document.
    assert fake.rows[(ORG, NS, "design-decks")].pending_delete is True
    # No document waits to be retired, so the name is free again.
    assert asyncio.run(app.handle_knowledge_source_add(_add())).name == "design-decks"


def test_sync_now_records_the_request_in_the_state_row(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks", full=True)
    out = asyncio.run(app.handle_knowledge_source_sync_now(body))
    assert out.name == "design-decks"
    detail = json.loads(fake.states["design-decks"]["detail"])
    assert detail["full"] is True and detail["requested_at"]


def test_add_is_refused_while_an_erasure_of_its_namespace_runs(fake: _Store) -> None:
    erasures = fake.erasures
    erasures.append({"scope_type": "namespace_list", "scope_value": '{"namespaces": ["other"]}'})
    asyncio.run(app.handle_knowledge_source_add(_add(name="first")))
    erasures.append({"scope_type": "namespace", "scope_value": NS})
    with pytest.raises(ErasureRunningError):
        asyncio.run(app.handle_knowledge_source_add(_add(name="second")))
    assert len(fake.probes) == 1  # the refused add never probed


def test_an_erasure_that_starts_during_the_probe_refuses_the_add_under_its_lease(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    erasures = fake.erasures

    async def _probe(
        kind: str, config: dict[str, Any], credential: str, **_: Any
    ) -> source_probes.Probe:
        erasures.append({"scope_type": "namespace", "scope_value": NS})
        return source_probes.Probe(documents=3, sample=["Deck"])

    monkeypatch.setattr(source_probes, "probe", _probe)
    with pytest.raises(ErasureRunningError):
        asyncio.run(app.handle_knowledge_source_add(_add()))
    assert not fake.rows


def test_sync_now_refuses_a_source_of_an_inactive_namespace(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.inactive.add((ORG, NS))
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    assert _code(app.handle_knowledge_source_sync_now(body)) == "NAMESPACE_INACTIVE"
    assert "requested_at" not in json.loads(fake.states["design-decks"]["detail"])


def test_audit_subjects_carry_no_credential() -> None:
    add = OPERATIONS_BY_NAME["knowledge.source.add"]
    items = [{"type": "folder", "id": FOLDER, "recursive": False}]
    response = {
        "name": "design-decks",
        "kind": "gdrive",
        "items": items,
        "include": ["docs"],
        "config": {"folder_ids": [FOLDER]},
    }
    subject = add.audit_subject(_add(), response)  # type: ignore[misc]
    assert subject == {
        "org": ORG,
        "namespace": NS,
        "name": "design-decks",
        "kind": "gdrive",
        "items": items,
        "include": ["docs"],
        "config": {"folder_ids": [FOLDER]},
        # As stored: a Drive source is rolling, and a rolling source is not mined.
        "mine_decisions": False,
        "dry_run": False,
    }
    unmined = add.audit_subject(_add(mine_decisions=False), response)  # type: ignore[misc]
    assert unmined == subject
    rotate = OPERATIONS_BY_NAME["knowledge.source.rotate"]
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential=SECRET)
    assert SECRET not in json.dumps(rotate.audit_subject(body, {"name": "design-decks"}))  # type: ignore[misc]


# ---- the gate --------------------------------------------------------------

ADMIN_OPS = (
    "knowledge.source.add",
    "knowledge.source.update",
    "knowledge.source.check",
    "knowledge.source.rotate",
    "knowledge.source.remove",
    "knowledge.source.sync_now",
)


@pytest.fixture
def no_grant_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(*_: Any) -> None:
        return None

    async def _false(*_: Any) -> bool:
        return False

    monkeypatch.setattr(authz, "_lookup_grant", _none)
    monkeypatch.setattr(authz, "claim_cap", _none)
    monkeypatch.setattr(authz, "may_be_restricted", _false)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", _false)


def _auth(role: Role, org: str = ORG) -> AuthInfo:
    return AuthInfo(
        subject=f"{role.name.lower()}@{org}",
        org=org,
        namespaces=(NS,),
        roles=(role,),
        is_service_account=False,
    )


@pytest.mark.parametrize("name", ADMIN_OPS)
def test_source_entry_role_keeps_connected_writers_and_shared_admins(
    no_grant_reads: None, name: str
) -> None:
    op = OPERATIONS_BY_NAME[name]
    expected = Role.ADMIN if name == "knowledge.source.rotate" else Role.WRITER
    assert op.required_role == expected and not op.skip_namespace_authz
    assert op.audit == (name != "knowledge.source.check")
    asyncio.run(check_authorized(_auth(Role.ADMIN), op.required_role, ORG, NS))
    if expected == Role.WRITER:
        asyncio.run(check_authorized(_auth(Role.WRITER), op.required_role, ORG, NS))
    refused_callers = [_auth(Role.VIEWER), _auth(Role.ADMIN, org="other")]
    if expected == Role.ADMIN:
        refused_callers.append(_auth(Role.WRITER))
    for refused in refused_callers:
        with pytest.raises(PermissionError):
            asyncio.run(check_authorized(refused, op.required_role, ORG, NS))


@pytest.mark.parametrize(
    "name", ["knowledge.source.list", "knowledge.source.inspect", "knowledge.source.parse_links"]
)
def test_reads_are_open_to_the_namespace_reader(no_grant_reads: None, name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert op.required_role == Role.VIEWER and op.read_only
    asyncio.run(check_authorized(_auth(Role.VIEWER), op.required_role, ORG, NS))
    with pytest.raises(PermissionError):
        asyncio.run(check_authorized(_auth(Role.VIEWER, org="other"), op.required_role, ORG, NS))


# ---- the statements ----------------------------------------------------------


def test_statements_read_final_on_the_key_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = (
        RecordingCH()
        .on("FROM loom.knowledge_sources", [])
        .on("FROM loom.code_index_state", [])
        .on("FROM loom.documents", [])
    )
    ch.install(monkeypatch)
    asyncio.run(store.list_sources(ORG, NS))
    asyncio.run(store.get_source(ORG, NS, "d"))
    asyncio.run(store.read_states(ORG, NS, {"d": "id-d"}))
    asyncio.run(store.source_documents(ORG, NS, domain.source_tag("d")))
    for st in ch.statements("FROM loom."):
        assert "FINAL" in st.sql and "org = {org:String} AND namespace = {ns:String}" in st.sql
    assert ch.statements("FROM loom.code_index_state")[0].params["keys"] == ["knowledge_source:d"]
    # A source's documents are those the sync worker wrote, never a caller's tagged ones.
    asyncio.run(store.count_documents(ORG, NS, domain.source_tag("d")))
    asyncio.run(store.count_items(ORG, NS, domain.source_tag("d")))
    for st in ch.statements("FROM loom.documents"):
        assert st.params["tag"] == "source:d"
        assert st.params["actor"] == domain.SYNC_WORKER_ACTOR == "worker:knowledge-source-sync"
        assert "actor = {actor:String}" in st.sql
    assert "LIMIT 200" in ch.statements("FROM loom.documents")[0].sql


def test_a_registry_write_is_a_full_row(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH()
    ch.install(monkeypatch)
    config = {"folder_ids": [FOLDER], "include": ["docs"]}
    src = KnowledgeSource(
        org=ORG, namespace=NS, name="d", kind="gdrive", source_id=str(uuid.uuid4()),
        config=config, items=domain.items_from_config("gdrive", config),
    )  # fmt: skip
    asyncio.run(store.insert_source(src))
    [row] = ch.inserted("knowledge_sources")
    # Every column but `version`, which the column's DEFAULT (the server's clock) sets,
    # so the lease-serialized writes of every replica order by one clock.
    assert set(row) | {"version"} == set(column_names("knowledge_sources"))
    assert "version" not in row
    assert json.loads(row["config_json"]) == config and row["active"] is True


def test_a_mirrored_source_is_stored_where_a_build_without_items_finds_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH()
    ch.install(monkeypatch)
    config = {"folder_ids": [FOLDER]}
    src = KnowledgeSource(
        org=ORG, namespace=NS, name="d", kind="gdrive", source_id=str(uuid.uuid4()),
        config=config, items=domain.items_from_config("gdrive", config), access=domain.MIRRORED_ACCESS,
    )  # fmt: skip
    asyncio.run(store.insert_source(app._with_credential(src, SECRET)))
    [row] = ch.inserted("knowledge_sources")
    assert row["kind"] == "" and row["source_kind"] == "gdrive"
    assert (
        row["credential_enc"] == ""
        and row["secret_enc"]
        and row["access"] == domain.MIRRORED_ACCESS
    )
    # Read back, it is still mirrored; an empty value reads `namespace`.
    assert store._source(row).access == domain.MIRRORED_ACCESS
    assert store._source({**row, "access": ""}).access == "namespace"


def test_a_sync_state_write_leaves_the_version_to_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH()
    ch.install(monkeypatch)
    asyncio.run(
        store.write_state(
            ORG, NS, "d", source_id="sid", state_value="", detail={"requested_at": "t"}
        )
    )
    [row] = ch.inserted("code_index_state")
    assert set(row) | {"version"} == set(column_names("code_index_state"))
    assert "version" not in row and row["state_key"] == "knowledge_source:d"


def test_sync_state_of_reports_only_reader_fields() -> None:
    detail = json.dumps(
        {"requested_at": "t", "full": True, "full_listed_at": "t0", "changed": "2", "removed": 1}
    )
    # The worker's bookkeeping stays out, and a field of the wrong type is left out.
    assert domain.sync_of(detail) == {"requested_at": "t", "removed": 1}
    assert domain.sync_of("not json") == {}


def test_rotate_does_not_bring_back_a_source_removed_during_its_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))

    async def _probe_while_removed(*_: Any, **__: Any) -> source_probes.Probe:
        body = KnowledgeSourceRemoveInput(
            org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
        )
        await app.handle_knowledge_source_remove(body)
        return source_probes.Probe(documents=1)

    monkeypatch.setattr(source_probes, "probe", _probe_while_removed)
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential=SECRET)
    assert _code(app.handle_knowledge_source_rotate(body)) == "SOURCE_NOT_FOUND"
    row = fake.rows[(ORG, NS, "design-decks")]
    assert row.active is False and row.credential_enc == ""


def test_add_checks_the_name_again_after_its_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _probe_while_added(*_: Any, **__: Any) -> source_probes.Probe:
        await fake.insert_source(
            KnowledgeSource(
                org=ORG,
                namespace=NS,
                name="design-decks",
                kind="gdrive",
                source_id=str(uuid.uuid4()),
            )
        )
        return source_probes.Probe(documents=1)

    monkeypatch.setattr(source_probes, "probe", _probe_while_added)
    assert _code(app.handle_knowledge_source_add(_add())) == "SOURCE_EXISTS"
    assert fake.rows[(ORG, NS, "design-decks")].created_by == ""  # the other add's row


def test_remove_clears_the_stored_credential(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    assert fake.rows[(ORG, NS, "design-decks")].credential_enc == ""


def test_a_name_with_documents_pending_deletion_cannot_be_added_again(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.documents["design-decks"] = 3
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks", delete_documents=True
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    assert _code(app.handle_knowledge_source_add(_add())) == "SOURCE_DELETE_PENDING"
    assert len(fake.probes) == 1  # the refused add never probed
    # Another name is free.
    asyncio.run(app.handle_knowledge_source_add(_add(name="design-decks-2")))
    # Once the documents are retired, the name is free too.
    fake.documents["design-decks"] = 0
    asyncio.run(app.handle_knowledge_source_add(_add()))


def test_a_sync_now_after_a_remove_leaves_the_delete_request(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # sync_now read the source; a remove with documents to retire lands before its lease.
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.documents["design-decks"] = 3

    async def _remove(org: str, ns: str, name: str) -> None:
        body = KnowledgeSourceRemoveInput(
            org=org, namespace=ns, name=name, confirm=name, delete_documents=True
        )
        await app.handle_knowledge_source_remove(body)

    _after_first_read(fake, _remove)
    states = dict(fake.states)
    sync = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    assert _code(app.handle_knowledge_source_sync_now(sync)) == "SOURCE_NOT_FOUND"
    assert {**fake.states, "design-decks": _unmarked(fake, "design-decks")} == states
    row = fake.rows[(ORG, NS, "design-decks")]
    assert (row.active, row.pending_delete) == (False, True)


def test_a_name_whose_kept_documents_remain_cannot_be_added_again(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.documents["design-decks"] = 4
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    with pytest.raises(ValidationError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add()))
    assert e.value.to_detail()["code"] == "SOURCE_DOCUMENTS_KEPT"
    assert "delete_documents=true" in str(e.value) and "4 left" in str(e.value)


def test_a_source_lives_on_any_namespace(fake: _Store) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-notes")))
    assert out.namespace == "team-notes"
    assert fake.rows[(ORG, "team-notes", "design-decks")].active


def test_add_refuses_an_inactive_namespace_before_its_probe(fake: _Store) -> None:
    fake.inactive.add((ORG, "team-notes"))
    assert _code(app.handle_knowledge_source_add(_add(namespace="team-notes"))) == (
        "NAMESPACE_INACTIVE"
    )
    assert fake.probes == [] and fake.rows == {}


def test_add_checks_the_namespace_again_after_its_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _deleted_during_probe(*_: Any, **__: Any) -> source_probes.Probe:
        fake.inactive.add((ORG, "team-notes"))
        return source_probes.Probe(documents=1)

    monkeypatch.setattr(source_probes, "probe", _deleted_during_probe)
    assert _code(app.handle_knowledge_source_add(_add(namespace="team-notes"))) == (
        "NAMESPACE_INACTIVE"
    )
    assert fake.rows == {}


def test_a_name_added_again_starts_with_a_fresh_sync_state(
    fake: _Store, audit_retirements: AuditRetirements
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.states["design-decks"] = {
        "state_value": "old-stamp",
        "detail": json.dumps({"status": "ok", "documents_seen": 9}),
    }
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    # Its extractor audits go with it, so the next source of the name starts from none.
    assert audit_retirements.calls == [(ORG, NS, ("design-decks",))]
    real_insert = fake.insert_source

    async def _insert_after_reset(src: KnowledgeSource) -> None:
        # The state is reset before the source goes active, never after.
        assert fake.states["design-decks"]["state_value"] == ""
        return await real_insert(src)

    fake.insert_source = _insert_after_reset  # type: ignore[method-assign]
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert fake.states["design-decks"] == {"state_value": "", "detail": "{}"}
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    assert seen.sync.model_dump() == app.KnowledgeSourceSync().model_dump()


def test_list_and_inspect_hide_details_of_a_worker_marked_shared_source(fake):
    asyncio.run(app.handle_knowledge_source_add(_add()))
    name = "design-decks"
    key = (ORG, NS, name)
    fake.rows[key] = dataclasses.replace(
        fake.rows[key],
        owner_subject="synthetic-owner",
        created_by="synthetic-creator",
        worker_history=domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    fake.states[name] = {"detail": '{"status":"private-worker-status"}'}

    listing = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=name)
        )
    )
    for entry in (listing.sources[0], inspected):
        # Its only marker is the legacy kind; it still answers as a worker row.
        assert entry.kind == "mcp"
        assert not entry.owner_subject and not entry.created_by
        assert not entry.items and not entry.config
        assert entry.sync == app.KnowledgeSourceSync()
    assert not inspected.documents


def test_a_callers_connected_worker_row_is_not_owned_and_shows_no_sync(fake, monkeypatch):
    from server.knowledge.app import connected_accounts

    asyncio.run(app.handle_knowledge_source_add(_add()))
    name = "design-decks"
    key = (ORG, NS, name)
    fake.rows[key] = dataclasses.replace(
        fake.rows[key],
        credential_mode="connected",
        owner_subject="synthetic-owner",
        worker_history=domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    monkeypatch.setattr(app.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(
        connected_accounts, "own_subject", AsyncMock(return_value=(ORG, "synthetic-owner"))
    )
    fake.states[name] = {"detail": '{"status":"private-worker-status"}'}

    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=name)
        )
    )
    assert inspected.owned_by_caller is False and not inspected.owner_subject
    assert inspected.sync == app.KnowledgeSourceSync()
    listing = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert listing.sources[0].owned_by_caller is False


@pytest.mark.parametrize("after_lease", [False, True])
def test_native_sync_refuses_a_worker_marker_without_writing(fake, monkeypatch, after_lease):
    from server.knowledge.app import connected_sources

    asyncio.run(app.handle_knowledge_source_add(_add()))
    name = "design-decks"
    key = (ORG, NS, name)
    native = dataclasses.replace(fake.rows[key], credential_mode="connected", access="mirrored")
    worker = dataclasses.replace(
        native,
        worker_history=domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    selected = iter((native, worker) if after_lease else (worker, worker))

    async def load(*args):
        return next(selected)

    monkeypatch.setattr(app, "_source_or_404", load)
    object_auth = object()
    monkeypatch.setattr(connected_sources, "current_auth", lambda: object_auth)
    monkeypatch.setattr(connected_sources.request_work, "mark_mirrored", lambda: True)
    before = dict(fake.states)
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name=name, full=True)
    assert _code(app.handle_knowledge_source_sync_now(body)) == "SOURCE_WORKER_OWNED"
    assert fake.states == before


@pytest.mark.parametrize("after_lease", [False, True])
def test_update_refuses_a_worker_marker_without_writing(fake, monkeypatch, after_lease):
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    native = fake.rows[key]
    worker = dataclasses.replace(
        native, worker_history=domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}")
    )
    selected = iter((native, worker) if after_lease else (worker,))

    async def load(*args):
        return next(selected)

    monkeypatch.setattr(app, "_source_or_404", load)
    before = dict(fake.rows)
    with pytest.raises(ValidationError, match="which this operation does not manage") as refused:
        asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert fake.rows == before


@pytest.mark.parametrize(
    "change",
    [
        {"mine_decisions": True},
        {"mine_decisions": False},
        {"include": ["pdf"]},
        {"recording_links": True},
    ],
    ids=["mining-on", "mining-off", "include", "recording-links"],
)
def test_a_pause_beside_another_change_of_a_worker_source_is_refused_as_one(fake, change):
    """Fails when `paused` beside another change of a worker source writes a row, or is
    answered with that change's own refusal instead of the worker source's."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(
        fake.rows[key], credential_mode="worker", access=domain.MIRRORED_ACCESS
    )
    before = dict(fake.rows)
    body = _update(paused=True, **change)
    assert _code(app.handle_knowledge_source_update(body)) == "SOURCE_WORKER_OWNED"
    assert fake.rows == before


@pytest.mark.parametrize("after_lease", [False, True])
def test_rotate_refuses_a_worker_source(fake, monkeypatch, after_lease):
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    native = fake.rows[key]
    worker = dataclasses.replace(
        native, worker_history=domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}")
    )
    # Before the probe, or only on the reread under the lease after it.
    selected = iter((native, worker) if after_lease else (worker,))

    async def load(*args):
        return next(selected)

    monkeypatch.setattr(app, "_source_or_404", load)
    probes, before = list(fake.probes), dict(fake.rows)
    body = KnowledgeSourceRotateInput(
        org=ORG, namespace=NS, name="design-decks", credential=SECRET.replace("a@b", "c@d")
    )
    with pytest.raises(ValidationError, match="which this operation does not manage") as refused:
        asyncio.run(app.handle_knowledge_source_rotate(body))
    assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert fake.rows == before
    assert (len(fake.probes) > len(probes)) is after_lease


def test_check_refuses_a_worker_source_before_authorization(fake, monkeypatch):
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(
        fake.rows[key], worker_history=domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}")
    )

    async def not_admin(*args):
        return False

    monkeypatch.setattr(app.authz, "row_in_scope", not_admin)
    body = KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="design-decks")
    with pytest.raises(ValidationError, match="which this operation does not manage") as refused:
        asyncio.run(app.handle_knowledge_source_check(body))
    assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"


def test_the_call_ledger_keeps_no_credential() -> None:
    # Only allow-listed argument names reach loom.agent_events (MCP and HTTP alike), and
    # the map is built through the op's input model: its digest covers no credential.
    from server.observability.event_args import IDENTIFIER_KEYS, TEXT_KEYS, project_args

    assert "credential" not in IDENTIFIER_KEYS | TEXT_KEYS
    body = _add().model_dump()
    args = project_args(body, KnowledgeSourceAddInput)
    assert "credential" not in args and SECRET not in json.dumps(args)
    assert "_sha256" in args
    assert args == project_args({**body, "credential": "another"}, KnowledgeSourceAddInput)


def test_rotate_refuses_a_source_removed_and_added_again_during_its_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    first = fake.rows[(ORG, NS, "design-decks")]
    assert first.source_id
    # Added again within the same second, with the same kind and config: only the
    # registration id tells the two apart.
    readded = dataclasses.replace(first, source_id=str(uuid.uuid4()))
    assert readded.created_at == first.created_at

    async def _probe_while_replaced(*_: Any, **__: Any) -> source_probes.Probe:
        fake.rows[(ORG, NS, "design-decks")] = readded
        return source_probes.Probe(documents=1)

    monkeypatch.setattr(source_probes, "probe", _probe_while_replaced)
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential=SECRET)
    with pytest.raises(SourceReplacedError) as e:
        asyncio.run(app.handle_knowledge_source_rotate(body))
    assert e.value.to_detail()["code"] == "SOURCE_REPLACED" and e.value.status_code == 409
    # The source that holds the name now keeps its own credential.
    assert fake.rows[(ORG, NS, "design-decks")] is readded


LEASE = f"knowledge-source:{ORG}:{NS}"


def test_each_registry_write_holds_the_namespace_lease(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert fake.leases == [LEASE]
    rotate = KnowledgeSourceRotateInput(
        org=ORG, namespace=NS, name="design-decks", credential=SECRET
    )
    asyncio.run(app.handle_knowledge_source_rotate(rotate))
    asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    asyncio.run(
        app.handle_knowledge_source_sync_now(
            KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    remove = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(remove))
    # add, rotate, sync_now and remove; check writes nothing.
    assert fake.leases == [LEASE] * 4
    # A dry run probes and writes nothing, so it takes none.
    asyncio.run(app.handle_knowledge_source_add(_add(name="other", dry_run=True)))
    assert len(fake.leases) == 4


def _write_calls() -> list[Any]:
    return [
        lambda: app.handle_knowledge_source_add(_add(name="other")),
        lambda: app.handle_knowledge_source_rotate(
            KnowledgeSourceRotateInput(
                org=ORG, namespace=NS, name="design-decks", credential=SECRET
            )
        ),
        lambda: app.handle_knowledge_source_remove(
            KnowledgeSourceRemoveInput(
                org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
            )
        ),
        lambda: app.handle_knowledge_source_sync_now(
            KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
        ),
    ]


@pytest.mark.parametrize("which", [0, 1, 2, 3], ids=["add", "rotate", "remove", "sync_now"])
def test_a_busy_lease_refuses_and_writes_nothing(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, which: int
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    before = dict(fake.rows)

    @contextlib.asynccontextmanager
    async def _busy(name: str, **kw: Any) -> AsyncIterator[bool]:
        yield False

    monkeypatch.setattr(leases, "holding", _busy)
    states = dict(fake.states)
    with pytest.raises(OverloadedError):
        asyncio.run(_write_calls()[which]())
    assert fake.rows == before and fake.states == states


@pytest.mark.parametrize("which", [0, 1, 2, 3], ids=["add", "rotate", "remove", "sync_now"])
def test_a_lease_store_that_cannot_answer_refuses(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, which: int
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    before = dict(fake.rows)

    @contextlib.asynccontextmanager
    async def _down(name: str, **kw: Any) -> AsyncIterator[bool]:
        raise leases.LeaseUnavailable("the lease store did not answer")
        yield True  # pragma: no cover

    monkeypatch.setattr(leases, "holding", _down)
    states = dict(fake.states)
    with pytest.raises(leases.LeaseUnavailable):
        asyncio.run(_write_calls()[which]())
    assert fake.rows == before and fake.states == states


def test_a_sync_request_for_a_replaced_source_is_not_recorded_on_the_new_one(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.states["design-decks"] = {"state_value": "old-stamp", "detail": "{}"}

    async def _replace(org: str, ns: str, name: str) -> None:
        # sync_now read the first source; a remove and a new add land before its lease.
        remove = KnowledgeSourceRemoveInput(org=org, namespace=ns, name=name, confirm=name)
        await app.handle_knowledge_source_remove(remove)
        await app.handle_knowledge_source_add(_add())

    _after_first_read(fake, _replace)
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    with pytest.raises(SourceReplacedError, match="sync_now again for the current source"):
        asyncio.run(app.handle_knowledge_source_sync_now(body))
    assert fake.states["design-decks"]["state_value"] == ""


def test_remove_counts_documents_with_sequential_consistency(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    seen: list[bool] = []

    async def _count(org: str, ns: str, tag: str) -> int:
        seen.append(sequential_reads_active())
        return 2

    fake.count_documents = _count  # type: ignore[method-assign]
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks", delete_documents=True
    )
    out = asyncio.run(app.handle_knowledge_source_remove(body))
    assert out.documents_pending == 2 and fake.changes[0]["documents"] == 2
    assert seen == [True]


def test_each_registration_gets_its_own_id_carried_by_later_writes(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    first = fake.rows[(ORG, NS, "design-decks")].source_id
    uuid.UUID(first)
    rotate = KnowledgeSourceRotateInput(
        org=ORG, namespace=NS, name="design-decks", credential=SECRET
    )
    asyncio.run(app.handle_knowledge_source_rotate(rotate))
    assert fake.rows[(ORG, NS, "design-decks")].source_id == first
    remove = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(remove))
    assert fake.rows[(ORG, NS, "design-decks")].source_id == first
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert fake.rows[(ORG, NS, "design-decks")].source_id not in ("", first)


def test_a_name_with_a_trailing_newline_is_no_valid_name() -> None:
    # `$` would accept "name\n"; the rule is matched whole.
    assert domain.valid_name("design-decks")
    assert not domain.valid_name("design-decks\n")


def test_rotate_serves_a_source_on_a_plain_namespace(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-notes")))
    body = KnowledgeSourceRotateInput(
        org=ORG, namespace="team-notes", name="design-decks", credential=SECRET
    )
    assert asyncio.run(app.handle_knowledge_source_rotate(body)).name == "design-decks"
    assert len(fake.probes) == 2


def test_rotate_stores_no_credential_on_a_source_whose_namespace_is_gone(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-notes")))
    before = fake.rows[(ORG, "team-notes", "design-decks")].credential_enc
    fake.inactive.add((ORG, "team-notes"))
    body = KnowledgeSourceRotateInput(
        org=ORG, namespace="team-notes", name="design-decks", credential=SECRET
    )
    probes = len(fake.probes)
    assert _code(app.handle_knowledge_source_rotate(body)) == "NAMESPACE_INACTIVE"
    assert fake.rows[(ORG, "team-notes", "design-decks")].credential_enc == before
    # Refused before the probe, as add is.
    assert len(fake.probes) == probes


def test_rotate_reads_the_namespace_again_sequentially_under_its_lease(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-notes")))
    fake.sequential.clear()
    body = KnowledgeSourceRotateInput(
        org=ORG, namespace="team-notes", name="design-decks", credential=SECRET
    )
    asyncio.run(app.handle_knowledge_source_rotate(body))
    assert fake.sequential == [False, True]


def test_deactivating_a_namespace_s_sources_clears_their_credentials(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-notes")))
    assert asyncio.run(app.deactivate_namespace_sources(ORG, "team-notes")) == ["design-decks"]
    row = fake.rows[(ORG, "team-notes", "design-decks")]
    assert (row.active, row.credential_enc) == (False, "")


def test_a_namespace_delete_retires_its_sources(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.identity.app import namespace as ns_app

    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-notes")))
    taken: list[str] = fake.leases

    @contextlib.asynccontextmanager
    async def _claim(*_a: Any) -> AsyncIterator[None]:
        taken.append("account")
        yield

    async def _row(*_a: Any, **_k: Any) -> dict[str, Any] | None:
        return None  # a namespace with no directory row still loses its sources

    monkeypatch.setattr(ns_app, "account_change", _claim)
    monkeypatch.setattr(ns_app.namespaces_repo, "fetch_row", _row)
    taken.clear()
    out = asyncio.run(ns_app.delete_namespace(ORG, "team-notes"))
    assert (out.deleted, out.sources_retired) == (False, ["design-decks"])
    row = fake.rows[(ORG, "team-notes", "design-decks")]
    assert (row.active, row.credential_enc) == (False, "")
    # The sources lease, then the account's claim, as code.repo.remove takes them.
    assert taken == [f"knowledge-source:{ORG}:team-notes", "account"]


@pytest.mark.parametrize(
    "own",
    ["personal-bob", "personal-bob-1a2b3c", "u-bob-0a1b2c3d", personal_name(ORG, "user:bob")],
)
def test_a_person_s_own_place_holds_no_source(fake: _Store, own: str) -> None:
    assert _code(app.handle_knowledge_source_add(_add(namespace=own))) == "PERSONAL_NAMESPACE"
    assert fake.probes == []


def test_a_namespace_a_person_claimed_at_signup_holds_no_source(fake: _Store) -> None:
    fake.claimed.add("alice-notes")
    assert _code(app.handle_knowledge_source_add(_add(namespace="alice-notes"))) == (
        "PERSONAL_NAMESPACE"
    )
    assert fake.probes == []


def test_the_source_list_tells_a_persons_own_place(fake: _Store) -> None:
    fake.claimed.add("alice-notes")

    def accepts(namespace: str) -> bool:
        listed = asyncio.run(
            app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=namespace))
        )
        return listed.accepts_sources

    assert accepts(NS)
    assert not accepts("alice-notes")
    assert not accepts("personal-alice")
    assert not accepts("col-me-alice")
    fake.inactive.add((ORG, "retired"))
    assert not accepts("retired")


@pytest.mark.parametrize("mode", ["shared", "connected"])
def test_self_service_off_refuses_add_before_the_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_self_service_enabled", False)
    assert _code(app.handle_knowledge_source_add(_add(credential_mode=mode))) == (
        "SELF_SERVICE_OFF"
    )
    assert fake.rows == {} and fake.probes == []


def test_self_service_off_refuses_rotate_and_keeps_the_stored_credential(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    before = fake.rows[(ORG, NS, "design-decks")].credential_enc
    monkeypatch.setattr(settings, "knowledge_source_self_service_enabled", False)
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential="k2")
    assert _code(app.handle_knowledge_source_rotate(body)) == "SELF_SERVICE_OFF"
    assert fake.rows[(ORG, NS, "design-decks")].credential_enc == before
    assert len(fake.probes) == 1  # the add's only


def test_self_service_off_keeps_the_reads_and_the_list_says_so(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))

    def listed() -> Any:
        body = KnowledgeSourceListInput(org=ORG, namespace=NS)
        return asyncio.run(app.handle_knowledge_source_list(body))

    assert listed().self_service
    monkeypatch.setattr(settings, "knowledge_source_self_service_enabled", False)
    out = listed()
    assert not out.self_service and out.accepts_sources
    assert [s.name for s in out.sources] == ["design-decks"]
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    assert asyncio.run(app.handle_knowledge_source_inspect(body)).name == "design-decks"
    links = KnowledgeSourceParseLinksInput(org=ORG, namespace=NS, links=[LINK])
    assert asyncio.run(app.handle_knowledge_source_parse_links(links)).links[0].kind == "gdrive"


def test_a_collection_the_tree_no_longer_holds_takes_no_source(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _in_tree(org: str, ns: str) -> bool:
        return ns == "col-kept"

    from server.identity.app import collections

    monkeypatch.setattr(collections, "in_tree", _in_tree)
    assert _code(app.handle_knowledge_source_add(_add(namespace="col-gone"))) == (
        "NAMESPACE_INACTIVE"
    )
    assert asyncio.run(app.handle_knowledge_source_add(_add(namespace="col-kept"))).name


def test_a_namespace_erasure_retires_the_sources_of_every_namespace(fake: _Store) -> None:
    from server.erasure.app import saga_steps

    for ns in ("team-a", "team-b"):
        asyncio.run(app.handle_knowledge_source_add(_add(namespace=ns)))
    fake.leases.clear()
    fake.sequential.clear()
    erased = ["team-a", "team-b", "team-empty"]
    retired = asyncio.run(saga_steps._step_retire_knowledge_sources_by_ns(ORG, erased))
    assert retired == 2
    assert not any(src.active or src.credential_enc for src in fake.rows.values())
    # Every namespace's source lease is watched until no add holds it, one with no source
    # too: an add that holds it lands before the sequential read, and a later one sees the
    # erasure. Only namespaces with a source take the lease. Then each source's sync turn
    # lease is watched until free, so no turn running outlives the step.
    assert fake.sequential == [True]
    assert fake.leases == [
        f"knowledge-source:{ORG}:team-a",
        f"knowledge-source:{ORG}:team-b",
    ]
    assert fake.watched == [
        f"knowledge-source:{ORG}:team-a",
        f"knowledge-source:{ORG}:team-b",
        f"knowledge-source:{ORG}:team-empty",
        f"knowledge-source-sync:{ORG}/team-a/design-decks",
        f"knowledge-source-sync:{ORG}/team-b/design-decks",
    ]


def test_a_namespace_erasure_clears_the_mapping_an_inactive_row_kept(fake: _Store) -> None:
    """Fails when an inactive row that still holds a reads_as mapping, as a build that
    does not know the key leaves a retired assigned row, keeps it past the erasure."""
    from server.erasure.app import saga_steps

    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-a")))
    key = (ORG, "team-a", "kept")
    fake.rows[key] = dataclasses.replace(
        fake.rows[(ORG, "team-a", "design-decks")],
        name="kept",
        active=False,
        reads_as={"desk": ("user:ann@example.com",)},
    )
    assert asyncio.run(saga_steps._step_retire_knowledge_sources_by_ns(ORG, ["team-a"])) == 2
    assert fake.rows[key].reads_as == {} and not fake.rows[key].active


def _turn(name: str, namespace: str = "team-a") -> str:
    return f"knowledge-source-sync:{ORG}/{namespace}/{name}"


def _clocked(monkeypatch: pytest.MonkeyPatch, busy: dict[str, float]) -> ManualClock:
    """A manual clock for `retire_sources_of`, and leases (by full name) held until
    `busy`'s times."""
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(app, "asyncio", SimpleNamespace(sleep=clock.async_sleep))

    async def _has_live_holder(name: str, **_kw: Any) -> bool:
        return clock.t < busy.get(name, 0.0)

    monkeypatch.setattr(leases, "has_live_holder", _has_live_holder)
    return clock


def test_the_erasure_step_s_turn_waits_share_one_deadline(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("decks", "notes"):
        asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-a", name=name)))
    # decks's turn gives its lease up after 20 s; notes's never does.
    clock = _clocked(monkeypatch, {_turn("decks"): 120.0, _turn("notes"): float("inf")})
    with pytest.raises(OverloadedError):
        asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=30.0))
    assert clock.t == 130.0


def test_the_erasure_step_waits_less_than_the_recovery_workers_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import saga_steps
    from server.workers.registry import pass_deadline_seconds

    waits: list[float] = []

    async def _retire(org: str, namespaces: list[str], *, wait_s: float) -> int:
        waits.append(wait_s)
        return 0

    monkeypatch.setattr(saga_steps, "retire_sources_of", _retire)
    asyncio.run(saga_steps._step_retire_knowledge_sources_by_ns(ORG, ["team-a"]))
    # A turn still running fails the step; the saga's retries wait it out.
    assert waits and waits[0] < pass_deadline_seconds("erasure_recovery") / 2


def test_the_erasure_step_waits_out_a_running_turn_and_its_retry_waits_again(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-a")))
    busy = {_turn("design-decks"): float("inf")}
    clock = _clocked(monkeypatch, busy)
    with pytest.raises(OverloadedError):
        asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=1.0))
    assert not any(src.active for src in fake.rows.values())
    # The retry finds no active source, and still waits for the turn until it ends.
    busy[_turn("design-decks")] = clock.t + 0.5
    assert asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=1.0)) == 0
    assert clock.sleeps[-1] == 0.5


def test_the_erasure_step_waits_for_a_source_an_older_build_added_after_its_read(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An older build's add takes the lease but reads no ledger, so it can land between
    # the step's read and its lease: the re-list under the lease waits for its turn too.
    for name in ("decks", "notes"):
        asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-a", name=name)))
    read = fake.sources_in

    async def _before_notes(org: str, names: list[str]) -> list[tuple[str, str]]:
        return [row for row in await read(org, names) if row[1] == "decks"]

    monkeypatch.setattr(fake, "sources_in", _before_notes)
    _clocked(monkeypatch, {_turn("notes"): float("inf")})
    with pytest.raises(OverloadedError):
        asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=1.0))
    assert not any(src.active for src in fake.rows.values())


def test_add_reads_the_namespace_again_sequentially_under_its_lease(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-notes")))
    # Before the probe any replica will do; under the lease, the read sees every write.
    assert fake.sequential == [False, True]


def test_the_erasure_step_waits_while_an_add_holds_the_sources_lease(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An add holding the lease may have checked the ledger before the erasure: the step
    # reads the sources only once it lets go, and fails (retried) while it holds on.
    held = f"knowledge-source:{ORG}:team-a"
    busy = {held: float("inf")}
    clock = _clocked(monkeypatch, busy)
    with pytest.raises(OverloadedError, match="document sources"):
        asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=1.0))
    assert clock.t == 101.0
    assert fake.sequential == []  # the sources were never read
    # Once it lets go, the read follows and sees what the add wrote.
    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-a")))
    fake.sequential.clear()
    busy[held] = clock.t + 0.5
    assert asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=1.0)) == 1
    assert fake.sequential == [True]


def test_the_erasure_step_fails_at_its_deadline_while_the_retirement_lease_is_held(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-a")))
    # An add holds the lease for the first 10 s of the step's 30; then another change
    # takes it for good, and the retirement waits only the 20 s left (a fresh 30 s wait
    # would end at 140).
    clock = _clocked(monkeypatch, {f"knowledge-source:{ORG}:team-a": 110.0})

    @contextlib.asynccontextmanager
    async def _held_elsewhere(name: str, *, wait_s: float, **_kw: Any) -> AsyncIterator[bool]:
        await clock.async_sleep(wait_s)
        yield False

    monkeypatch.setattr(leases, "holding", _held_elsewhere)
    with pytest.raises(OverloadedError):
        asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=30.0))
    assert clock.t == 130.0


# ---- items, links and update -------------------------------------------------

LINK = f"https://drive.google.com/drive/folders/{FOLDER}"
FILE = "1FiLeIdOfADocument_x"


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """Whether every live process runs the items migration; each read is counted."""
    from server.auth import machines

    state = {"ready": True, "reads": 0}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        assert migration == source_gates.ITEMS_MIGRATION
        state["reads"] += 1
        return bool(state["ready"])

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state  # type: ignore[return-value]


def _folder(folder_id: str = FOLDER, recursive: bool = False) -> dict[str, Any]:
    return {"type": "folder", "id": folder_id, "recursive": recursive}


def _stored(fake: _Store, name: str = "design-decks") -> KnowledgeSource:
    return fake.rows[(ORG, NS, name)]


def test_add_takes_links_and_stores_them_as_id_list_config(fake: _Store, fleet: Any) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(config=None, links=[LINK])))
    assert out.items == [_folder()] and out.config["folder_ids"] == [FOLDER]
    src = _stored(fake)
    assert domain.id_list_config(src) is not None and src.credential_enc and not src.secret_enc
    assert app.credential_of(src) == SECRET
    # The id-list config needs no gate.
    assert fleet["reads"] == 0


def test_add_takes_items_id_list_config_cannot_hold(fake: _Store, fleet: Any) -> None:
    items = [_folder(recursive=True), {"type": "file", "id": FILE}]
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(config=None, items=items, include=["docs"]))
    )
    assert out.items == items and out.config == {} and out.include == ["docs"]
    src = _stored(fake)
    assert src.secret_enc and not src.credential_enc and app.credential_of(src) == SECRET
    assert out.probe.checked == 2 and not out.probe.sampled
    assert fleet["reads"] == 1


def test_add_takes_items_and_links_together(fake: _Store, fleet: Any) -> None:
    drive = {"type": "shared_drive", "id": "0AbCdEfGhIjKlMnOpQr"}
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(config=None, items=[drive], links=[LINK]))
    )
    # The given items come first, the links' after them.
    assert out.items == [drive, _folder()]


def test_add_turns_a_config_into_items(fake: _Store) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add()))
    assert out.items == [_folder()]
    assert fake.probed_items == [[_folder()]]


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"config": None}, "BAD_CONFIG"),
        ({"links": [LINK]}, "BAD_CONFIG"),
        ({"links": [LINK], "items": [_folder()]}, "BAD_CONFIG"),
        ({"config": None, "links": []}, "BAD_CONFIG"),
        ({"include": ["docs"]}, "BAD_CONFIG"),
        ({"kind": "recording", "config": None, "items": [_folder()]}, "BAD_CONFIG"),
        ({"config": None, "items": [{"type": "folder", "id": "x' or '1"}]}, "BAD_CONFIG"),
        ({"config": None, "links": [LINK, "https://example.com/a", "nope"]}, "BAD_LINK"),
        (
            {"config": None, "links": [f"https://www.notion.so/{'a' * 32}"]},
            "BAD_LINK",
        ),
    ],
)
def test_add_refuses_what_it_cannot_read_before_any_probe(
    fake: _Store, kw: dict[str, Any], code: str
) -> None:
    assert _code(app.handle_knowledge_source_add(_add(**kw))) == code
    assert fake.probes == []


def test_bad_link_names_each_unreadable_link_of_a_few(fake: _Store) -> None:
    body = _add(config=None, links=[LINK, "https://example.com/a", "https://example.com/b"])
    with pytest.raises(ValidationError) as e:
        asyncio.run(app.handle_knowledge_source_add(body))
    message = str(e.value)
    assert "example.com/a" in message and "example.com/b" in message and FOLDER not in message


def test_add_of_a_source_without_a_kind_waits_for_the_fleet(fake: _Store, fleet: Any) -> None:
    fleet["ready"] = False
    body = _add(config=None, items=[_folder(recursive=True)])
    fake.probes.clear()
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_add(body))
    assert e.value.extra["retry_after_s"] == 30
    # Refused before any probe.
    assert fake.rows == {} and fake.probes == []
    # A source the id-list config holds is not held back.
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, links=[LINK])))
    assert _stored(fake).kind == "gdrive"


def test_a_probe_checks_a_sample_of_many_items(fake: _Store, fleet: Any) -> None:
    items = [{"type": "file", "id": f"{FILE}{n:02d}"} for n in range(30)]
    out = asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    assert out.probe.checked == 20 and out.probe.sampled
    assert fake.probed_items == [items[10:]]


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def test_an_item_added_in_another_form_reports_the_held_form_removed(
    fake: _Store, fleet: Any
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    out = asyncio.run(
        app.handle_knowledge_source_update(_update(add_items=[_folder(recursive=True)]))
    )
    assert out.items == out.added == [_folder(recursive=True)]
    assert out.removed == [_folder()]


def test_an_add_of_a_folder_and_the_drive_of_its_id_keeps_the_drive(
    fake: _Store, fleet: Any
) -> None:
    drive = {"type": "shared_drive", "id": FOLDER}
    out = asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=[_folder(), drive])))
    assert out.items == [drive]


def test_update_adds_and_removes_items(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    before = _stored(fake)
    fake.probed_items.clear()
    out = asyncio.run(
        app.handle_knowledge_source_update(
            _update(
                add_items=[{"type": "file", "id": FILE}],
                add_links=[LINK.replace(FOLDER, "2QrStUvWxYzAbCdEf")],
            )
        )
    )
    assert out.items == [_folder(), {"type": "file", "id": FILE}, _folder("2QrStUvWxYzAbCdEf")]
    assert out.added == out.items[1:] and out.removed == [] and out.config == {}
    # Only the added items are probed.
    assert fake.probed_items == [out.items[1:]]
    after = _stored(fake)
    assert after.source_id == before.source_id
    # The source no longer fits the id-list config: its credential moved to the other column.
    assert after.secret_enc and not after.credential_enc and app.credential_of(after) == SECRET
    out = asyncio.run(
        app.handle_knowledge_source_update(_update(remove_items=[{"type": "file", "id": FILE}]))
    )
    assert out.items == [_folder(), _folder("2QrStUvWxYzAbCdEf")] and out.config["folder_ids"]
    assert _stored(fake).credential_enc and not _stored(fake).secret_enc


def test_update_changes_include_of_a_source_without_file_items(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.probes.clear()
    out = asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert out.include == ["pdf"] and out.config["include"] == ["pdf"]
    assert fake.probes == [] and out.probe.checked == 0


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({}, "BAD_CONFIG"),
        ({"remove_items": [_folder()]}, "BAD_CONFIG"),
        ({"remove_links": [LINK]}, "BAD_CONFIG"),
        ({"remove_items": [{"type": "file", "id": FILE}]}, "BAD_CONFIG"),
        ({"add_links": ["https://example.com/x"]}, "BAD_LINK"),
    ],
)
def test_update_refuses_what_it_cannot_do_before_any_probe(
    fake: _Store, kw: dict[str, Any], code: str
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.probes.clear()
    stored = _stored(fake)
    assert _code(app.handle_knowledge_source_update(_update(**kw))) == code
    assert fake.probes == [] and _stored(fake) == stored


def test_meet_recording_registration_refuses_before_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = dict(fake.rows)

    async def _must_not_probe(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("rejected Meet registration reached a provider probe")

    monkeypatch.setattr(source_probes, "probe", _must_not_probe)
    config = {"provider": "meet", "ids": ["spaces/old-space"]}
    assert (
        _code(app.handle_knowledge_source_add(_add(kind="recording", config=config)))
        == "BAD_CONFIG"
    )
    assert fake.rows == before


def test_update_of_a_recording_source_is_refused(fake: _Store) -> None:
    config = {"provider": "zoom", "ids": ["123456789"]}
    asyncio.run(app.handle_knowledge_source_add(_add(kind="recording", config=config)))
    assert _code(app.handle_knowledge_source_update(_update(include=["pdf"]))) == "BAD_KIND"


def test_update_refuses_a_source_replaced_during_its_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, fleet: Any
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    readded = dataclasses.replace(_stored(fake), source_id=str(uuid.uuid4()))

    async def _probe_while_replaced(*_: Any, **__: Any) -> source_probes.Probe:
        fake.rows[(ORG, NS, "design-decks")] = readded
        return source_probes.Probe(documents=1)

    monkeypatch.setattr(source_probes, "probe", _probe_while_replaced)
    with pytest.raises(SourceReplacedError):
        asyncio.run(
            app.handle_knowledge_source_update(_update(add_items=[{"type": "file", "id": FILE}]))
        )
    assert _stored(fake) is readded


def test_update_retries_when_the_source_changed_during_its_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, fleet: Any
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    other = "2QrStUvWxYzAbCdEf"
    added_meanwhile = dataclasses.replace(_stored(fake), items=[_folder(), _folder(other)])

    async def _probe_while_updated(*_: Any, **__: Any) -> source_probes.Probe:
        fake.rows[(ORG, NS, "design-decks")] = added_meanwhile
        return source_probes.Probe(documents=1)

    monkeypatch.setattr(source_probes, "probe", _probe_while_updated)
    # What the probe checked holds for the source as it was read: the caller retries.
    with pytest.raises(OverloadedError):
        asyncio.run(
            app.handle_knowledge_source_update(_update(add_items=[{"type": "file", "id": FILE}]))
        )
    assert _stored(fake) == added_meanwhile


def test_update_of_a_source_without_a_kind_waits_for_the_fleet(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    stored = _stored(fake)
    fleet["ready"] = False
    fake.probes.clear()
    with pytest.raises(OverloadedError):
        asyncio.run(
            app.handle_knowledge_source_update(_update(add_items=[_folder(recursive=True)]))
        )
    # Refused before any probe: a rollout answer spends no store call.
    assert _stored(fake) == stored and fake.probes == []


def test_update_records_the_items_it_added_and_removed() -> None:
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    body = _update(add_items=[{"type": "file", "id": FILE}])
    response = {"name": "design-decks", "added": [{"type": "file", "id": FILE}], "removed": []}
    assert op.audit_subject(body, response) == {  # type: ignore[misc]
        "org": ORG,
        "namespace": NS,
        "name": "design-decks",
        "added": [{"type": "file", "id": FILE}],
        "removed": [],
        "include": None,
        "mine_decisions": None,
    }
    # The switch is recorded as the call set it.
    off = op.audit_subject(_update(mine_decisions=False), {**response, "added": []})  # type: ignore[misc]
    assert (off["mine_decisions"], off["added"]) == (False, [])


def test_parse_links_answers_each_link_and_reads_no_store(fake: _Store) -> None:
    body = KnowledgeSourceParseLinksInput(org=ORG, namespace=NS, links=[LINK, "nope"])
    out = asyncio.run(app.handle_knowledge_source_parse_links(body))
    assert [(p.kind, p.item, bool(p.unreadable)) for p in out.links] == [
        ("gdrive", _folder(), False),
        ("", {}, True),
    ]
    assert fake.rows == {} and fake.probes == []


@pytest.mark.parametrize(
    ("given", "found"),
    [
        ("01234567-89ab-cdef-0123-456789abcdef", "01234567-89ab-cdef-0123-456789abcdef"),
        ("0123456789ABCDEF0123456789abcdef", "01234567-89ab-cdef-0123-456789abcdef"),
        (
            "https://www.notion.so/acme/Plan-0123456789abcdef0123456789abcdef",
            "01234567-89ab-cdef-0123-456789abcdef",
        ),
        (
            "https://www.notion.so/acme/0123456789abcdef0123456789abcdef?v=fedcba9876543210fedcba9876543210",
            "01234567-89ab-cdef-0123-456789abcdef",
        ),
        (
            "https://acme.notion.site/Rows-fedcba9876543210fedcba9876543210?p=0123456789abcdef0123456789abcdef",
            "01234567-89ab-cdef-0123-456789abcdef",
        ),
        ("https://example.com/Plan-0123456789abcdef0123456789abcdef", ""),
        ("the planning rows", ""),
    ],
    ids=["dashed", "bare", "page-link", "view-link", "peeked", "other-host", "no-id"],
)
def test_notion_id_reads_an_id_or_a_page_store_link(given: str, found: str) -> None:
    from server.knowledge.domain.source_links import notion_id

    assert notion_id(given) == found


def test_list_and_inspect_answer_items_and_id_list_config(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    items = [_folder(recursive=True)]
    asyncio.run(app.handle_knowledge_source_add(_add(name="walked", config=None, items=items)))
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    by_name = {s.name: s for s in listed.sources}
    assert by_name["design-decks"].config["folder_ids"] == [FOLDER]
    assert by_name["walked"].items == items and by_name["walked"].config == {}
    assert by_name["walked"].include == ["docs", "slides", "pdf", "pptx"]
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="walked")
        )
    )
    assert inspected.items == items and inspected.config == {}


def test_update_is_refused_on_a_gone_namespace_and_during_an_erasure(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.probes.clear()
    stored = _stored(fake)
    fake.erasures.append({"scope_type": "namespace", "scope_value": NS})
    body = _update(add_items=[{"type": "file", "id": FILE}])
    with pytest.raises(ErasureRunningError):
        asyncio.run(app.handle_knowledge_source_update(body))
    fake.erasures.clear()
    fake.inactive.add((ORG, NS))
    assert _code(app.handle_knowledge_source_update(body)) == "NAMESPACE_INACTIVE"
    # Refused before the probe, and nothing stored.
    assert fake.probes == [] and _stored(fake) == stored


def test_an_update_asks_the_next_turn_for_a_full_listing(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert not json.loads(fake.states["design-decks"]["detail"]).get("full")
    asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    detail = json.loads(fake.states["design-decks"]["detail"])
    # An incremental turn would skip an added item's older files.
    assert detail["full"] is True and detail["requested_at"]


def test_an_unknown_repo_is_quoted_without_any_part_of_its_user_info(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the `repo` of a source, sent as a URL whose user name holds an `@`, is
    resolved with its user info or quoted with a part of it in the refusal for a
    repository this server does not know."""
    asked: list[str] = []

    async def unknown(org: str, ref: str) -> None:
        asked.append(ref)

    monkeypatch.setattr(app, "readable_repo", unknown)
    sent = "https://ci@corp.example:made-up@git.example/acme/api.git"
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add(repo=sent)))
    assert refused.value.message == (
        "repo: git.example/acme/api is unknown to this server, or you cannot read it"
    )
    assert asked == ["https://git.example/acme/api.git"]
    assert fake.probes == [] and fake.rows == {}


def test_an_unknown_repo_whose_reduction_holds_an_at_sign_is_not_named(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the refusal names a source's `repo` by a reduction that holds an `@`:
    the text before it can be a part of a user info."""

    async def unknown(org: str, ref: str) -> None:
        return None

    monkeypatch.setattr(app, "readable_repo", unknown)
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(
            app.handle_knowledge_source_add(_add(repo="ci:made/up@git.example/acme/nothing"))
        )
    assert refused.value.message == (
        "repo: the repository named is unknown to this server, or you cannot read it"
    )
    assert fake.probes == [] and fake.rows == {}


@pytest.mark.parametrize(
    "path",
    [
        "/srv/git/acme/nothing.git",
        "file:///srv/git/acme/nothing.git",
        "C:/Users/ci/acme/nothing",
    ],
)
def test_an_unknown_repo_named_by_a_path_on_the_machine_is_not_named(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when the refusal names a source's `repo` that is a path on the machine,
    plain, as a `file` URL or with a drive letter: it then holds a folder of the path."""

    async def unknown(org: str, ref: str) -> None:
        return None

    monkeypatch.setattr(app, "readable_repo", unknown)
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add(repo=path)))
    assert refused.value.message == (
        "repo: the repository named is unknown to this server, or you cannot read it"
    )
    assert fake.probes == [] and fake.rows == {}


@pytest.mark.parametrize(
    "sent",
    [
        "ssh://ci:made-up%40git.example/acme/nothing.git",
        "ci%40git.example:acme/nothing.git",
        "git.example/acme/nothing%3Fmade-up",
        "https://git.example/acme/nothing%23made-up",
    ],
)
def test_an_unknown_repo_written_with_a_percent_encoded_character_is_not_named(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, sent: str
) -> None:
    """Fails when the refusal, or the first line the ledger keeps of it, names a
    source's `repo` that holds a percent-encoded `@`, `?` or `#`: either then holds a
    part of the value sent."""

    async def unknown(org: str, ref: str) -> None:
        return None

    monkeypatch.setattr(app, "readable_repo", unknown)
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add(repo=sent)))
    refusal = "repo: the repository named is unknown to this server, or you cannot read it"
    assert refused.value.message == refusal
    assert bounded_error(refused.value) == ("BadConfigError", refusal)
    assert fake.probes == [] and fake.rows == {}


def test_a_filter_names_no_person() -> None:
    # An owner email would stay in the registry after the person's erasure.
    with pytest.raises(BadConfigError, match="unknown"):
        domain.parse_items("gdrive", [{"type": "filter", "owner": "a.person@example.com"}])


def test_a_folder_link_removes_the_shared_drive_it_names(fake: _Store, fleet: Any) -> None:
    drive_id = "0AbCdEfGhIjKlMnOpQr"
    items = [{"type": "shared_drive", "id": drive_id}, _folder()]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    link = f"https://drive.google.com/drive/folders/{drive_id}"
    out = asyncio.run(app.handle_knowledge_source_update(_update(remove_links=[link])))
    assert out.items == [_folder()] and out.removed == [{"type": "shared_drive", "id": drive_id}]


def test_a_dry_run_is_answered_during_a_rollout(fake: _Store, fleet: Any) -> None:
    fleet["ready"] = False
    body = _add(config=None, items=[_folder(recursive=True)], dry_run=True)
    assert asyncio.run(app.handle_knowledge_source_add(body)).dry_run
    assert fake.rows == {} and fleet["reads"] == 0


def test_update_refuses_an_erasure_that_starts_during_its_probe(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, fleet: Any
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    stored = _stored(fake)
    erasures = fake.erasures

    async def _probe(*_: Any, **__: Any) -> source_probes.Probe:
        erasures.append({"scope_type": "namespace", "scope_value": NS})
        return source_probes.Probe(documents=1)

    monkeypatch.setattr(source_probes, "probe", _probe)
    with pytest.raises(ErasureRunningError):
        asyncio.run(
            app.handle_knowledge_source_update(_update(add_items=[{"type": "file", "id": FILE}]))
        )
    assert _stored(fake) == stored


def test_update_refuses_a_person_s_own_place(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.claimed.add(NS)
    assert _code(app.handle_knowledge_source_update(_update(include=["pdf"]))) == (
        "PERSONAL_NAMESPACE"
    )


def test_an_update_asks_again_over_a_full_request_already_waiting(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    waiting = "2026-01-01T00:00:00+00:00"
    fake.states["design-decks"] = {
        "state_value": "",
        "detail": json.dumps({"full": True, "requested_at": waiting}),
    }
    asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    # A turn already running over the old items clears only the request it read.
    detail = json.loads(fake.states["design-decks"]["detail"])
    assert detail["full"] is True and detail["requested_at"] != waiting


NOON = 1_767_268_800.0  # 2026-01-01T12:00:00Z


def _request_clock(monkeypatch: pytest.MonkeyPatch, at: float) -> ManualClock:
    """A manual clock under every request stamp."""
    clock = ManualClock(t=at)
    monkeypatch.setattr(app, "utc_now", lambda: datetime.fromtimestamp(clock(), UTC))
    return clock


def _asked(fake: _Store) -> str:
    return str(json.loads(fake.states["design-decks"]["detail"])["requested_at"])


def test_an_update_s_request_differs_from_one_made_in_the_same_second(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _request_clock(monkeypatch, NOON + 0.25)
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks", full=True)
    asyncio.run(app.handle_knowledge_source_sync_now(body))
    same_second = _asked(fake)
    clock.advance(0.5)
    asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert _asked(fake) != same_second


def test_a_request_made_again_in_the_same_second_is_a_new_request(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the end of a turn clears a request stamped in the second of the one
    the turn read at its start: the files changed since its listing wait for the poll."""
    from server.knowledge.app import source_sync

    clock = _request_clock(monkeypatch, NOON + 0.25)
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    asyncio.run(app.handle_knowledge_source_sync_now(body))
    read = dict(fake.states["design-decks"])  # what a turn starts from
    clock.advance(0.5)
    asyncio.run(app.handle_knowledge_source_sync_now(body))
    again = _asked(fake)
    monkeypatch.setattr(source_sync, "store", fake)
    src = fake.rows[(ORG, NS, "design-decks")]
    asyncio.run(source_sync._write_state(src, read, source_sync.TurnResult()))
    detail = json.loads(fake.states["design-decks"]["detail"])
    assert detail["status"] == "ok" and detail["requested_at"] == again


def test_a_turn_recorded_for_a_source_that_never_followed_writes_no_follow_key(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when recording a turn of a source that never held a follow item adds the
    follow keys a removed one is cleared to."""
    from server.knowledge.app import source_sync

    asyncio.run(app.handle_knowledge_source_add(_add()))
    monkeypatch.setattr(source_sync, "store", fake)
    src = fake.rows[(ORG, NS, "design-decks")]
    asyncio.run(source_sync._write_state(src, {}, source_sync.TurnResult()))
    detail = json.loads(fake.states["design-decks"]["detail"])
    assert detail["status"] == "ok"
    assert [key for key in detail if key.startswith("follow_")] == []


def test_a_mirrored_page_source_that_lost_its_workspace_during_a_turn_keeps_no_page_map(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the mirror row of a page store source whose workspace item an update
    removed during the turn keeps the traversal's page map, which a namespace source's row
    drops: a page turn would read every page it knew as a child of its own pages."""
    from server.knowledge.app import source_sync
    from server.knowledge.domain.kinds import notion

    was = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="wiki",
        kind="notion",
        source_id=str(uuid.uuid4()),
        items=[{"type": "workspace"}],
        access=domain.MIRRORED_ACCESS,
        credential_mode="connected",
    )
    fake.rows[(ORG, NS, was.name)] = dataclasses.replace(was, items=[{"type": "page", "id": "p1"}])
    monkeypatch.setattr(source_sync, "store", fake)
    turn = source_sync.TurnResult(mirror="mirror-ns")
    turn.kind_state[notion.CHILD_PAGES] = {"p2": "p1|1"}
    asyncio.run(source_sync._write_state(was, {}, turn))
    assert notion.CHILD_PAGES not in json.loads(fake.states[was.source_id]["detail"])


@pytest.mark.parametrize("writer", ["sync_now", "sync_now_full", "full_sync", "update"])
def test_every_request_stamp_has_microseconds(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """Fails when a writer stamps a request to the second, or drops the fraction of a
    whole second: such a stamp equals another made in that second."""
    _request_clock(monkeypatch, NOON)
    asyncio.run(app.handle_knowledge_source_add(_add()))
    if writer == "update":
        asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    elif writer == "full_sync":
        asyncio.run(app.request_full_sync(fake.rows[(ORG, NS, "design-decks")]))
    else:
        full = writer == "sync_now_full"
        body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks", full=full)
        asyncio.run(app.handle_knowledge_source_sync_now(body))
    assert _asked(fake) == "2026-01-01T12:00:00.000000+00:00"


@pytest.mark.parametrize(
    ("kind", "most", "items"),
    [("linear", 20, "project items"), ("notion", 20, "items"), ("gdrive", 300, "items")],
)
def test_a_source_holds_as_many_items_as_its_kind_reads(kind: str, most: int, items: str) -> None:
    item = {
        "linear": lambda n: {"type": "project", "id": f"{n:08d}-0000-4000-8000-000000000000"},
        "notion": lambda n: {"type": "page", "id": f"{n:032x}"},
        "gdrive": lambda n: {"type": "file", "id": f"{FILE}{n:03d}"},
    }[kind]
    app._require_count(kind, [item(n) for n in range(most)], ["items"])
    with pytest.raises(BadConfigError, match=f"^items: at most {most} {items}"):
        app._require_count(kind, [item(n) for n in range(most + 1)], ["items"])


P1 = "11111111-1111-4111-8111-111111111111"
P2 = "22222222-2222-4222-8222-222222222222"
P3 = "33333333-3333-4333-8333-333333333333"


def _linear(monkeypatch: pytest.MonkeyPatch, slugs: dict[str, str]) -> list[list[str]]:
    """A tracker whose short ids name `slugs`; each lookup's short ids, in order."""
    from server.clients import linear

    asked: list[list[str]] = []

    async def _ids(credential: str, wanted: list[str]) -> dict[str, str]:
        asked.append(list(wanted))
        return {s: slugs[s] for s in wanted if s in slugs}

    monkeypatch.setattr(linear, "project_ids", _ids)
    return asked


def test_update_resolves_added_and_removed_short_ids_in_one_lookup(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {"project_ids": [P1, P2]}
    asyncio.run(app.handle_knowledge_source_add(_add(kind="linear", config=config)))
    asked = _linear(monkeypatch, {"aaaaaaaaaaaa": P3, "bbbbbbbbbbbb": P2})
    out = asyncio.run(
        app.handle_knowledge_source_update(
            _update(
                add_items=[{"type": "project", "slug_id": "aaaaaaaaaaaa"}],
                remove_items=[{"type": "project", "slug_id": "bbbbbbbbbbbb"}],
            )
        )
    )
    assert asked == [["aaaaaaaaaaaa", "bbbbbbbbbbbb"]]
    assert out.added == [{"type": "project", "id": P3}]
    assert out.removed == [{"type": "project", "id": P2}]
    assert _stored(fake).items == [{"type": "project", "id": P1}, {"type": "project", "id": P3}]


def test_a_project_named_by_id_and_by_short_id_is_stored_once(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _linear(monkeypatch, {"aaaaaaaaaaaa": P1})
    items = [{"type": "project", "id": P1}, {"type": "project", "slug_id": "aaaaaaaaaaaa"}]
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(kind="linear", config=None, items=items))
    )
    assert out.items == [{"type": "project", "id": P1}]
    # Probed once, its duplicate dropped before the probe.
    assert fake.probed_items[-1] == [{"type": "project", "id": P1}]
    assert out.probe.checked == 1


def test_update_refuses_a_tracker_source_grown_past_its_twenty(fake: _Store, fleet: Any) -> None:
    held = [f"{n:08d}-0000-4000-8000-000000000000" for n in range(15)]
    asyncio.run(app.handle_knowledge_source_add(_add(kind="linear", config={"project_ids": held})))
    more = [
        {"type": "project", "id": f"{n:08d}-0000-4000-8000-000000000000"} for n in range(15, 21)
    ]
    with pytest.raises(BadConfigError, match="at most 20 project items"):
        asyncio.run(app.handle_knowledge_source_update(_update(add_items=more)))


def test_update_refuses_an_item_both_added_and_removed(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    stored = _stored(fake)
    probes = len(fake.probes)
    body = _update(add_items=[_folder()], remove_items=[_folder()])
    assert _code(app.handle_knowledge_source_update(body)) == "BAD_CONFIG"
    # Refused before any probe.
    assert _stored(fake) == stored and len(fake.probes) == probes


def test_update_refuses_a_held_drive_both_added_and_removed_by_its_folder_link(
    fake: _Store, fleet: Any
) -> None:
    drive_id = "0AbCdEfGhIjKlMnOpQr"
    items = [{"type": "shared_drive", "id": drive_id}, _folder()]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    probes = len(fake.probes)
    link = f"https://drive.google.com/drive/folders/{drive_id}"
    body = _update(add_links=[link], remove_links=[link])
    assert _code(app.handle_knowledge_source_update(body)) == "BAD_CONFIG"
    assert len(fake.probes) == probes


def test_update_adds_and_removes_a_filter_item(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    item = {"type": "filter", "name_contains": "plan", "in": FOLDER}
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[item])))
    assert item in out.items
    out = asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[item])))
    assert out.items == [_folder()] and out.removed == [item]


def test_update_answers_a_removed_item_as_the_source_held_it(fake: _Store, fleet: Any) -> None:
    items = [_folder(recursive=True), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    # The link reads `recursive: false`; the answer names the folder as it was stored.
    out = asyncio.run(app.handle_knowledge_source_update(_update(remove_links=[LINK])))
    assert out.removed == [_folder(recursive=True)]


def _foreign_probe(monkeypatch: pytest.MonkeyPatch, foreign: list[str]) -> list[Any]:
    """A probe that names `foreign` as files of a kind the source does not read."""
    calls: list[Any] = []

    async def _probe(
        kind: str, config: dict[str, Any], credential: str, **kw: Any
    ) -> source_probes.Probe:
        calls.append(kw.get("items"))
        named = {f: domain.GDRIVE_MIME_TYPES["docs"] for f in foreign}
        return source_probes.Probe(documents=0, items=kw.get("items") or [], foreign=named)

    monkeypatch.setattr(source_probes, "probe", _probe)
    return calls


def test_add_refuses_a_file_of_a_kind_its_include_does_not_name(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _foreign_probe(monkeypatch, [FILE])
    body = _add(config=None, items=[{"type": "file", "id": FILE}])
    assert _code(app.handle_knowledge_source_add(body)) == "BAD_CONFIG"
    assert fake.rows == {}


def test_an_include_update_probes_the_stored_files_and_rotate_is_not_refused(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    stored = _stored(fake)
    calls = _foreign_probe(monkeypatch, [FILE])
    # A narrower include that no longer names the stored file's kind is refused.
    assert _code(app.handle_knowledge_source_update(_update(include=["pdf"]))) == "BAD_CONFIG"
    assert calls == [[{"type": "file", "id": FILE}]] and _stored(fake) == stored
    # The shared probe names the file but refuses nothing, so rotate still works.
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential=SECRET)
    assert asyncio.run(app.handle_knowledge_source_rotate(body)).name == "design-decks"


def test_a_folder_added_beside_the_drive_of_its_id_adds_nothing(fake: _Store, fleet: Any) -> None:
    drive = {"type": "shared_drive", "id": "0AbCdEfGhIjKlMnOpQr"}
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=[drive])))
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[_folder(drive["id"])])))
    assert out.items == [drive] and out.added == []


def test_an_update_swapping_a_drive_for_its_root_folder_adds_the_folder(
    fake: _Store, fleet: Any
) -> None:
    drive = {"type": "shared_drive", "id": "0AbCdEfGhIjKlMnOpQr"}
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=[drive, _folder()])))
    out = asyncio.run(
        app.handle_knowledge_source_update(
            _update(remove_items=[drive], add_items=[_folder(drive["id"])])
        )
    )
    assert out.items == [_folder(), _folder(drive["id"])]
    assert out.added == [_folder(drive["id"])] and out.removed == [drive]


def test_an_add_of_a_drive_and_a_link_to_its_root_folder_keeps_the_drive(
    fake: _Store, fleet: Any
) -> None:
    drive = {"type": "shared_drive", "id": "0AbCdEfGhIjKlMnOpQr"}
    link = f"https://drive.google.com/drive/folders/{drive['id']}"
    body = _add(config=None, items=[drive], links=[link])
    assert asyncio.run(app.handle_knowledge_source_add(body)).items == [drive]


def test_a_filter_whose_kinds_include_does_not_name_is_refused(fake: _Store, fleet: Any) -> None:
    item = {"type": "filter", "kinds": ["docx"]}
    body = _add(config=None, items=[item], include=["docs"])
    assert _code(app.handle_knowledge_source_add(body)) == "BAD_CONFIG"
    asyncio.run(app.handle_knowledge_source_add(_add()))
    # Nor can an update narrow include below a stored filter's kinds.
    asyncio.run(
        app.handle_knowledge_source_update(
            _update(add_items=[{"type": "filter", "kinds": ["pdf"]}])
        )
    )
    assert _code(app.handle_knowledge_source_update(_update(include=["docs"]))) == "BAD_CONFIG"


def test_an_include_update_that_removes_the_file_it_would_refuse_succeeds(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    calls = _foreign_probe(monkeypatch, [FILE])
    body = _update(include=["pdf"], remove_items=[{"type": "file", "id": FILE}])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    # The file goes with this call, so it is not probed against the new include.
    assert out.items == [_folder()] and calls == []


def test_an_include_restated_unchanged_is_no_change(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    calls = _foreign_probe(monkeypatch, [])
    include = list(_stored(fake).config["include"])
    stored = _stored(fake)
    # A retried call restates what landed: it answers the source, probing and writing none.
    out = asyncio.run(app.handle_knowledge_source_update(_update(include=include)))
    assert out.include == include and out.added == [] and calls == []
    assert _stored(fake) == stored
    # Restated beside an added item, only the added item is probed.
    asyncio.run(
        app.handle_knowledge_source_update(
            _update(add_items=[_folder("2QrStUvWxYzAbCdEf")], include=include)
        )
    )
    assert calls == [[_folder("2QrStUvWxYzAbCdEf")]]


def test_an_include_only_update_answers_the_stored_files_probe(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    _foreign_probe(monkeypatch, [])
    out = asyncio.run(app.handle_knowledge_source_update(_update(include=["docs"])))
    assert out.probe.checked == 1


def test_an_include_update_retries_when_another_update_adds_a_file_during_its_probe(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    other = {"type": "file", "id": f"{FILE}2"}

    async def _probe_while_added(*_: Any, **kw: Any) -> source_probes.Probe:
        row = _stored(fake)
        fake.rows[(ORG, NS, "design-decks")] = dataclasses.replace(row, items=[*row.items, other])
        return source_probes.Probe(documents=1, items=kw.get("items") or [])

    monkeypatch.setattr(source_probes, "probe", _probe_while_added)
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))


def test_a_file_add_retries_when_another_update_changes_include_during_its_probe(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))

    async def _probe_while_narrowed(*_: Any, **kw: Any) -> source_probes.Probe:
        row = _stored(fake)
        fake.rows[(ORG, NS, "design-decks")] = dataclasses.replace(row, config={"include": ["pdf"]})
        return source_probes.Probe(documents=1, items=kw.get("items") or [])

    monkeypatch.setattr(source_probes, "probe", _probe_while_narrowed)
    body = _update(add_items=[{"type": "file", "id": FILE}])
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_update(body))


def test_an_update_with_its_own_include_also_retries_when_another_changed_it(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))

    async def _probe_while_narrowed(*_: Any, **kw: Any) -> source_probes.Probe:
        row = _stored(fake)
        fake.rows[(ORG, NS, "design-decks")] = dataclasses.replace(row, config={"include": ["pdf"]})
        return source_probes.Probe(documents=1, items=kw.get("items") or [])

    monkeypatch.setattr(source_probes, "probe", _probe_while_narrowed)
    body = _update(add_items=[{"type": "file", "id": FILE}], include=["docs", "pdf"])
    # Any change during the probe is retried: the caller sees the other change first.
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_update(body))


def test_a_plain_sync_now_leaves_an_update_s_full_request_as_it_is(
    fake: _Store, fleet: Any
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    before = fake.states["design-decks"]["detail"]
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    asyncio.run(app.handle_knowledge_source_sync_now(body))
    # Neither narrowed nor started over: the request's file waits are reset only once.
    assert fake.states["design-decks"]["detail"] == before


def test_an_update_retries_when_a_rotate_landed_during_its_probe(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))

    async def _probe_while_rotated(*_: Any, **kw: Any) -> source_probes.Probe:
        row = _stored(fake)
        fake.rows[(ORG, NS, "design-decks")] = dataclasses.replace(row, credential_enc="other")
        return source_probes.Probe(documents=1, items=kw.get("items") or [])

    monkeypatch.setattr(source_probes, "probe", _probe_while_rotated)
    # The added folder was probed with the old credential only.
    with pytest.raises(OverloadedError):
        asyncio.run(
            app.handle_knowledge_source_update(_update(add_items=[_folder("2QrStUvWxYzAbCdEf")]))
        )


def test_a_rotate_retries_when_an_update_landed_during_its_probe(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))

    async def _probe_while_updated(*_: Any, **kw: Any) -> source_probes.Probe:
        row = _stored(fake)
        fake.rows[(ORG, NS, "design-decks")] = dataclasses.replace(
            row, items=[*row.items, _folder("2QrStUvWxYzAbCdEf")]
        )
        return source_probes.Probe(documents=1, items=kw.get("items") or [])

    monkeypatch.setattr(source_probes, "probe", _probe_while_updated)
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential=SECRET)
    # The new credential never saw the folder the update added.
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_rotate(body))


def test_bad_link_message_stays_bounded_for_overlong_links(fake: _Store) -> None:
    long = "https://drive.google.com/drive/folders/" + "a" * 2000
    with pytest.raises(ValidationError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(config=None, links=[long] * 3)))
    # Each link and its reason are cut, so the message never grows with the input, and
    # the reason still says why.
    assert e.value.to_detail()["code"] == "BAD_LINK" and len(str(e.value)) < 3 * 250
    assert "is not an id" in str(e.value)


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"config": None, "items": [{"type": "folder", "id": "a" * 100_000}]}, "BAD_CONFIG"),
        ({"config": {"folder_ids": ["a" * 100_000]}}, "BAD_CONFIG"),
        ({"config": None, "items": [_folder()], "include": ["x" * 100_000]}, "BAD_CONFIG"),
        ({"config": None, "items": [{**_folder(), "k" * 100_000: 1}]}, "BAD_CONFIG"),
        ({"config": {"folder_ids": [FOLDER], "k" * 100_000: 1}}, "BAD_CONFIG"),
        ({"kind": "k" * 100_000}, "BAD_KIND"),
    ],
)
def test_a_refused_value_is_quoted_in_part(fake: _Store, kw: dict[str, Any], code: str) -> None:
    with pytest.raises(ValidationError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(**kw)))
    # At most 40 characters of it, quoted, the cut marked.
    assert e.value.to_detail()["code"] == code and len(str(e.value)) < 200
    assert "…" in str(e.value)


def test_unknown_keys_name_the_first_and_count_the_rest(fake: _Store) -> None:
    item = {**_folder(), "aa": 1, "bb": 2}
    with pytest.raises(ValidationError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=[item])))
    assert "unknown key 'aa' and 1 more" in str(e.value)


def test_a_value_that_fits_is_quoted_whole() -> None:
    assert domain.shown("a" * 40) == repr("a" * 40)
    assert domain.shown("a" * 41) == repr("a" * 40) + "…"


def test_an_unknown_source_name_is_quoted_in_part(fake: _Store) -> None:
    body = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="n" * 100_000, include=["pdf"])
    with pytest.raises(NotFoundError) as e:
        asyncio.run(app.handle_knowledge_source_update(body))
    assert e.value.to_detail()["code"] == "SOURCE_NOT_FOUND" and len(str(e.value)) < 200
    assert "…" in str(e.value)


@pytest.mark.parametrize(
    ("confirm", "code"), [("n" * 100_000, "SOURCE_NOT_FOUND"), ("other", "CONFIRM_REQUIRED")]
)
def test_remove_quotes_a_long_name_in_part(fake: _Store, confirm: str, code: str) -> None:
    body = KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name="n" * 100_000, confirm=confirm)
    with pytest.raises((NotFoundError, ValidationError)) as e:
        asyncio.run(app.handle_knowledge_source_remove(body))
    assert e.value.to_detail()["code"] == code and len(str(e.value)) < 200
    assert "…" in str(e.value)


def test_update_names_the_field_a_bad_item_came_in(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    with pytest.raises(ValidationError, match=r"add_items\[0\]\.id"):
        asyncio.run(
            app.handle_knowledge_source_update(_update(add_items=[{"type": "folder", "id": "x y"}]))
        )
    with pytest.raises(ValidationError, match=r"remove_items\[0\]\.id"):
        asyncio.run(
            app.handle_knowledge_source_update(
                _update(remove_items=[{"type": "folder", "id": "x y"}])
            )
        )


def test_bad_link_names_the_first_ten_and_counts_the_rest(fake: _Store) -> None:
    links = [f"https://example.com/{n}" for n in range(25)]
    with pytest.raises(ValidationError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(config=None, links=links)))
    message = str(e.value)
    assert "example.com/9" in message and "example.com/10" not in message
    assert message.endswith("and 15 more")


def test_update_counts_added_items_and_links_together(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    items = [{"type": "file", "id": f"{FILE}{n:03d}"} for n in range(200)]
    links = [f"https://drive.google.com/file/d/{FILE}{n:03d}x/view" for n in range(200)]
    with pytest.raises(ValidationError, match="add_items and add_links: at most 300"):
        asyncio.run(app.handle_knowledge_source_update(_update(add_items=items, add_links=links)))


def test_a_count_refusal_names_only_the_fields_sent(fake: _Store, fleet: Any) -> None:
    # A page store keeps 20 items, so 21 links pass the wire's bound and reach the count.
    links = [f"https://www.notion.so/Page-{n:032x}" for n in range(21)]
    body = _add(kind="notion", config=None, links=links)
    with pytest.raises(ValidationError, match=r"^links: at most 20"):
        asyncio.run(app.handle_knowledge_source_add(body))


def test_a_drive_added_for_a_held_folder_of_its_id_replaces_it(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive_id = "0AbCdEfGhIjKlMnOpQr"
    asyncio.run(
        app.handle_knowledge_source_add(_add(config=None, items=[_folder(drive_id), _folder()]))
    )

    async def _as_drive(*_: Any, **kw: Any) -> source_probes.Probe:
        # The probe finds the recursive folder is the drive's root.
        return source_probes.Probe(documents=1, items=[{"type": "shared_drive", "id": drive_id}])

    monkeypatch.setattr(source_probes, "probe", _as_drive)
    body = _update(add_items=[_folder(drive_id, recursive=True)])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.items == [_folder(), {"type": "shared_drive", "id": drive_id}]
    # The folder the drive replaced is named as removed.
    assert out.removed == [_folder(drive_id)]


def test_a_drive_removed_and_added_back_as_its_root_folder_is_refused(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive = {"type": "shared_drive", "id": "0AbCdEfGhIjKlMnOpQr"}
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=[drive, _folder()])))
    stored = _stored(fake)

    async def _as_drive(*_: Any, **kw: Any) -> source_probes.Probe:
        return source_probes.Probe(documents=1, items=[drive])

    monkeypatch.setattr(source_probes, "probe", _as_drive)
    # The probe names the folder as the drive, so the source re-read under its lease
    # refuses the change.
    body = _update(remove_items=[drive], add_items=[_folder(drive["id"], recursive=True)])
    assert _code(app.handle_knowledge_source_update(body)) == "BAD_CONFIG"
    assert _stored(fake) == stored


def test_the_fleet_gate_names_the_items_migration() -> None:
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    found = migrations.glob(f"{source_gates.ITEMS_MIGRATION:03d}_*.sql")
    assert [p.name for p in found] == [
        f"{source_gates.ITEMS_MIGRATION:03d}_knowledge_source_items.sql"
    ]


def test_an_include_update_over_an_unshared_kept_file_says_it_can_be_removed(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))

    async def _unshared(*_: Any, **__: Any) -> source_probes.Probe:
        message = f"file {FILE}: not found; share it with the service account"
        raise source_probes.SourceUnreachable(message, FILE)

    monkeypatch.setattr(source_probes, "probe", _unshared)
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert raised.value.to_detail()["code"] == "SOURCE_UNREACHABLE"
    assert raised.value.message.endswith(
        "share it with the service account, or remove it with remove_items"
    )


def test_an_include_update_the_store_does_not_answer_gives_no_remove_hint(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))

    async def _slow(*_: Any, **__: Any) -> source_probes.Probe:
        raise source_probes.SourceUnreachable("the source did not answer within 20 s")

    monkeypatch.setattr(source_probes, "probe", _slow)
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert "remove_items" not in raised.value.message


def test_only_an_unseen_removed_short_id_says_to_remove_by_id(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {"project_ids": [P1, P2]}
    asyncio.run(app.handle_knowledge_source_add(_add(kind="linear", config=config)))
    _linear(monkeypatch, {})
    gone = [{"type": "project", "slug_id": "bbbbbbbbbbbb"}]
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_update(_update(remove_items=gone)))
    assert raised.value.message.endswith("; remove a source's own project by its id")
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_update(_update(add_items=gone)))
    assert raised.value.message.endswith("the key's account must see it")


def test_a_kept_file_of_a_dropped_kind_names_both_ways_out(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    _foreign_probe(monkeypatch, [FILE])
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert raised.value.message == (
        f"file {FILE}: not a kind the source's include names; name its kind in include, "
        "or remove it with remove_items"
    )


def test_a_file_of_a_type_the_sync_does_not_read_is_named_as_such(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _probe(kind: str, config: dict[str, Any], credential: str, **kw: Any) -> Any:
        return source_probes.Probe(documents=0, items=kw["items"], foreign={FILE: "image/png"})

    monkeypatch.setattr(source_probes, "probe", _probe)
    body = _add(config=None, items=[{"type": "file", "id": FILE}])
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_add(body))
    assert raised.value.message == f"file {FILE}: 'image/png' is a type the sync does not read"


def test_a_folder_given_as_a_file_item_says_to_add_it_as_a_folder(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = "application/vnd.google-apps.folder"

    async def _probe(kind: str, config: dict[str, Any], credential: str, **kw: Any) -> Any:
        return source_probes.Probe(documents=0, items=kw["items"], foreign={FILE: folder})

    monkeypatch.setattr(source_probes, "probe", _probe)
    body = _add(config=None, items=[{"type": "file", "id": FILE}])
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_add(body))
    assert raised.value.message == f"file {FILE}: a folder; add it as a folder item"


def _trashed_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _probe(kind: str, config: dict[str, Any], credential: str, **kw: Any) -> Any:
        return source_probes.Probe(documents=0, items=kw["items"], trashed=[FILE])

    monkeypatch.setattr(source_probes, "probe", _probe)


def test_add_refuses_a_trashed_file(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _trashed_probe(monkeypatch)
    items = [_folder(), {"type": "file", "id": FILE}]
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    assert raised.value.to_detail()["code"] == "SOURCE_UNREACHABLE"
    assert raised.value.message.endswith(f"file {FILE}: in the trash; restore it first")


def test_rotate_is_not_refused_over_a_trashed_file(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    _trashed_probe(monkeypatch)
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="design-decks", credential=SECRET)
    assert asyncio.run(app.handle_knowledge_source_rotate(body)).name == "design-decks"


def test_an_include_update_over_a_trashed_kept_file_says_it_can_be_removed(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    items = [_folder(), {"type": "file", "id": FILE}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    _trashed_probe(monkeypatch)
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert raised.value.message.endswith(
        "in the trash; restore it first, or remove it with remove_items"
    )


def test_update_adding_a_trashed_file_is_refused_and_check_is_not(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    _trashed_probe(monkeypatch)
    added = [{"type": "file", "id": FILE}]
    assert _code(app.handle_knowledge_source_update(_update(add_items=added))) == (
        "SOURCE_UNREACHABLE"
    )
    body = KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="design-decks")
    assert asyncio.run(app.handle_knowledge_source_check(body)).reachable


def test_a_folder_link_to_a_held_drive_changes_nothing(fake: _Store, fleet: Any) -> None:
    drive_id = "0AbCdEfGhIjKlMnOpQr"
    items = [{"type": "shared_drive", "id": drive_id}, _folder()]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    stored = _stored(fake)
    fake.probes.clear()
    link = f"https://drive.google.com/drive/folders/{drive_id}"
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_links=[link])))
    assert out.items == items and out.added == [] and out.removed == []
    assert _stored(fake) == stored and fake.probes == []


def test_an_update_adding_held_items_again_writes_and_probes_nothing(
    fake: _Store, fleet: Any
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    stored, states = _stored(fake), dict(fake.states)
    fake.probes.clear()
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[_folder()])))
    assert out.items == [_folder()] and out.added == []
    assert _stored(fake) == stored and fake.probes == []
    # No full listing is asked for either.
    assert fake.states == states


def test_a_folder_link_over_a_held_recursive_folder_changes_nothing(
    fake: _Store, fleet: Any
) -> None:
    items = [_folder(recursive=True)]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    stored, states = _stored(fake), dict(fake.states)
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_links=[LINK])))
    # The link names the folder the source walks; only an item given narrows it.
    assert out.items == items and out.added == []
    assert _stored(fake) == stored and fake.states == states
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[_folder()])))
    assert out.items == [_folder()]


def test_an_item_given_wins_over_a_link_to_the_same_folder(fake: _Store, fleet: Any) -> None:
    out = asyncio.run(
        app.handle_knowledge_source_add(
            _add(config=None, items=[_folder(recursive=True)], links=[LINK])
        )
    )
    assert out.items == [_folder(recursive=True)]
    other = "2QrStUvWxYzAbCdEf"
    link = f"https://drive.google.com/drive/folders/{other}"
    body = _update(add_items=[_folder(other, recursive=True)], add_links=[link])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.items == [_folder(recursive=True), _folder(other, recursive=True)]
    # A held recursive folder: the item given narrows it, the link beside it does not undo that.
    body = _update(add_items=[_folder()], add_links=[LINK])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert _folder() in out.items and _folder(recursive=True) not in out.items


def test_a_folder_the_probe_names_as_a_held_drive_changes_nothing(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    drive_id = "0AbCdEfGhIjKlMnOpQr"
    items = [{"type": "shared_drive", "id": drive_id}, _folder()]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    stored, states = _stored(fake), dict(fake.states)

    async def _as_drive(*_: Any, **kw: Any) -> source_probes.Probe:
        return source_probes.Probe(documents=1, items=[{"type": "shared_drive", "id": drive_id}])

    monkeypatch.setattr(source_probes, "probe", _as_drive)
    body = _update(add_items=[_folder(drive_id, recursive=True)])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.items == items and out.added == []
    assert _stored(fake) == stored and fake.states == states


def test_a_project_named_by_id_and_by_link_counts_once(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [f"{n:08x}-1111-4111-8111-111111111111" for n in range(20)]
    _linear(monkeypatch, {"aaaaaaaaaaaa": ids[0]})
    items = [{"type": "project", "id": i} for i in ids]
    link = "https://linear.app/acme/project/q3-planning-aaaaaaaaaaaa"
    body = _add(kind="linear", config=None, items=items, links=[link])
    # 21 entries, 20 projects: the bound counts the projects.
    assert len(asyncio.run(app.handle_knowledge_source_add(body)).items) == 20


def test_a_folder_entry_removes_the_shared_drive_of_its_id(fake: _Store, fleet: Any) -> None:
    drive_id = "0AbCdEfGhIjKlMnOpQr"
    items = [{"type": "shared_drive", "id": drive_id}, _folder()]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=items)))
    out = asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[_folder(drive_id)])))
    assert out.items == [_folder()] and out.removed == [{"type": "shared_drive", "id": drive_id}]


def test_a_project_named_by_id_and_by_short_id_in_items_counts_once(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [f"{n:08x}-1111-4111-8111-111111111111" for n in range(20)]
    _linear(monkeypatch, {"aaaaaaaaaaaa": ids[0]})
    items = [{"type": "project", "id": i} for i in ids]
    items.append({"type": "project", "slug_id": "aaaaaaaaaaaa"})
    body = _add(kind="linear", config=None, items=items)
    assert len(asyncio.run(app.handle_knowledge_source_add(body)).items) == 20


def test_an_update_counts_a_project_named_by_id_and_by_link_once(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = [f"{n:08x}-1111-4111-8111-111111111111" for n in range(19)]
    asyncio.run(app.handle_knowledge_source_add(_add(kind="linear", config={"project_ids": held})))
    _linear(monkeypatch, {"bbbbbbbbbbbb": P3})
    link = "https://linear.app/acme/project/q3-planning-bbbbbbbbbbbb"
    body = _update(add_items=[{"type": "project", "id": P3}], add_links=[link])
    assert len(asyncio.run(app.handle_knowledge_source_update(body)).items) == 20


def test_a_call_too_large_is_refused_before_the_short_id_lookup(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _linear(monkeypatch, {})
    links = [f"https://linear.app/acme/project/p-{n:012x}" for n in range(21)]
    with pytest.raises(BadConfigError, match="^links: at most 20"):
        asyncio.run(app.handle_knowledge_source_add(_add(kind="linear", config=None, links=links)))
    assert asked == []


def test_an_update_too_large_is_refused_before_the_short_id_lookup(
    fake: _Store, fleet: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(kind="linear", config={"project_ids": [P1]})))
    asked = _linear(monkeypatch, {})
    links = [f"https://linear.app/acme/project/p-{n:012x}" for n in range(21)]
    with pytest.raises(BadConfigError, match="^add_links: at most 20"):
        asyncio.run(app.handle_knowledge_source_update(_update(add_links=links)))
    # Removals past what the source holds are refused before the lookup too.
    with pytest.raises(
        BadConfigError, match="^remove_links: names more items than the source holds"
    ):
        asyncio.run(app.handle_knowledge_source_update(_update(remove_links=links[:2])))
    assert asked == []


def test_an_unreadable_link_is_named_with_its_field(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = _update(remove_links=["https://example.com/a"])
    with pytest.raises(ValidationError, match=r"^unreadable remove_links: "):
        asyncio.run(app.handle_knowledge_source_update(body))


@pytest.mark.parametrize(
    "body", [{"include": ["docs", "slides", "pdf", "pptx"]}, {"add_items": [_folder()]}]
)
def test_an_update_that_changes_nothing_is_still_refused_during_an_erasure(
    fake: _Store, fleet: Any, body: dict[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.erasures.append({"scope_type": "namespace", "scope_value": NS})
    # However a no-op is phrased, it answers as every update does.
    with pytest.raises(ErasureRunningError):
        asyncio.run(app.handle_knowledge_source_update(_update(**body)))


def test_a_folder_entry_and_a_drive_entry_of_one_id_remove_the_drive_once(
    fake: _Store, fleet: Any
) -> None:
    drive_id = "0AbCdEfGhIjKlMnOpQr"
    drive = {"type": "shared_drive", "id": drive_id}
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=[drive, _folder()])))
    body = _update(remove_items=[_folder(drive_id), drive])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.items == [_folder()] and out.removed == [drive]


def test_an_update_naming_nothing_says_what_to_name(fake: _Store, fleet: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    with pytest.raises(
        BadConfigError, match="^name an item, a link, include, mine_decisions or a kind option"
    ):
        asyncio.run(app.handle_knowledge_source_update(_update()))


def test_redundant_folder_and_drive_entries_count_as_the_items_they_name(
    fake: _Store, fleet: Any
) -> None:
    x, y = "0AbCdEfGhIjKlMnOpQr", "0BbCdEfGhIjKlMnOpQr"
    drives = [{"type": "shared_drive", "id": x}, {"type": "shared_drive", "id": y}]
    asyncio.run(app.handle_knowledge_source_add(_add(config=None, items=[*drives, _folder()])))
    body = _update(remove_items=[_folder(x), drives[0], _folder(y), drives[1]])
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.items == [_folder()] and out.removed == drives


@pytest.mark.parametrize("axis", ["namespace", "person"])
def test_connected_source_quota_uses_its_own_namespace_and_owner_bounds(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, axis: str
) -> None:
    from dataclasses import replace

    monkeypatch.setattr(
        settings, "knowledge_connected_sources_max_per_namespace", 1 if axis == "namespace" else 2
    )
    monkeypatch.setattr(settings, "knowledge_connected_sources_max_per_person", 1)
    # Shared credentials consume their separate quota and never stand in for an owner.
    shared = KnowledgeSource(ORG, NS, "shared", "gdrive", "shared-id")
    connected = replace(
        shared,
        name="connected",
        source_id="connected-id",
        credential_mode="connected",
        owner_subject="person",
    )
    fake.rows[(ORG, NS, shared.name)] = shared
    fake.rows[(ORG, NS, connected.name)] = connected
    with pytest.raises(ValidationError) as caught:
        asyncio.run(app._require_free(ORG, NS, "another", owner_subject="person"))
    assert caught.value.to_detail()["code"] == "SOURCE_QUOTA"
    assert ("person" in str(caught.value)) == (axis == "person")


def test_shared_source_writer_is_refused_before_probe_or_registry_write(
    fake: _Store, no_grant_reads: None
) -> None:
    from server.core.errors import AuthInsufficientError
    from tests.unit.principals import acting_as

    with acting_as(_auth(Role.WRITER)), pytest.raises(AuthInsufficientError):
        asyncio.run(app.handle_knowledge_source_add(_add()))
    assert fake.rows == {} and fake.probes == []


MARK = (ORG, NS, "design-decks")


def test_sync_now_and_update_mark_a_served_source_only(
    fake: _Store, fleet: Any, request_markers: Any
) -> None:
    """Fails when a request for a source the request worker serves leaves no marker (it
    then waits for the sync pass), or when one it does not serve leaves a marker that
    every pass of the worker would read."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    asyncio.run(app.handle_knowledge_source_sync_now(body))
    asyncio.run(app.handle_knowledge_source_sync_now(body))  # asked again: one row
    assert request_markers.writes == [(*MARK, True)]
    request_markers.pending.clear()
    asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert request_markers.writes == [(*MARK, True)] * 2
    # `loom knowledge sync --full` runs the turns itself: its request leaves no marker.
    request_markers.pending.clear()
    src = fake.rows[MARK]
    fake.states.pop("design-decks")
    asyncio.run(app.request_full_sync(src))
    assert _asked(fake) and len(request_markers.writes) == 2
    state = fake.states["design-decks"]
    for other in (
        dataclasses.replace(src, access=domain.MIRRORED_ACCESS),
        dataclasses.replace(src, credential_mode="connected", owner_subject="person"),
        dataclasses.replace(src, credential_mode="crawl"),
        dataclasses.replace(src, credential_mode="worker", worker_subject="sa:worker"),
    ):
        assert asyncio.run(app.start_soon(other, state)) == ""
    fake.inactive.add((ORG, NS))
    assert asyncio.run(app.start_soon(src, state)) == ""
    fake.inactive.clear()
    fake.erasures.append({"scope_type": "namespace", "scope_value": NS})
    assert asyncio.run(app.start_soon(src, state)) == ""
    fake.erasures.clear()
    assert len(request_markers.writes) == 2
    assert asyncio.run(app.start_soon(src, state)) and len(request_markers.writes) == 3


@pytest.mark.parametrize("status", ["rate_limited", "credential_invalid", "failed"])
def test_start_soon_writes_no_marker_after_a_turn_that_was_not_ok(
    fake: _Store, request_markers: Any, status: str
) -> None:
    """Fails when asking again and again starts a turn each time on a source the
    provider is refusing: more requests than polling sends it."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.states["design-decks"] = {
        "state_value": "",
        "detail": json.dumps({"status": status, "last_synced_at": "2026-01-01T11:00:00+00:00"}),
    }
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    out = asyncio.run(app.handle_knowledge_source_sync_now(body))
    assert out.starts_after == "" and _asked(fake)  # recorded, for the sync pass
    assert request_markers.writes == []
    asyncio.run(request_markers.write(ORG, NS, "sentinel", pending=False))
    assert request_markers.writes == [(ORG, NS, "sentinel", False)]


def test_sync_now_answers_when_the_turn_can_start(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer promises a start the gap forbids, or hides one that is due."""
    monkeypatch.setattr(settings, "knowledge_source_sync_request_gap_seconds", 120)
    clock = _request_clock(monkeypatch, NOON)
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks")
    # Never synced: now.
    out = asyncio.run(app.handle_knowledge_source_sync_now(body))
    assert out.starts_after == "2026-01-01T12:00:00+00:00"
    synced = {"status": "ok", "last_synced_at": "2026-01-01T11:59:30+00:00"}
    fake.states["design-decks"] = {"state_value": "", "detail": json.dumps(synced)}
    # 30 s after its last turn: the end of the gap.
    out = asyncio.run(app.handle_knowledge_source_sync_now(body))
    assert out.starts_after == "2026-01-01T12:01:30+00:00"
    clock.advance(300)  # past the gap: now
    out = asyncio.run(app.handle_knowledge_source_sync_now(body))
    assert out.starts_after == "2026-01-01T12:05:00+00:00"
    fake.rows[MARK] = dataclasses.replace(fake.rows[MARK], access=domain.MIRRORED_ACCESS)
    assert asyncio.run(app.start_soon(fake.rows[MARK], fake.states["design-decks"])) == ""


def test_the_local_single_user_is_the_sources_creator(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source added without a token on a single-user server only this
    machine reaches records no creator, or records `you` on any other server."""
    serve(monkeypatch, bind_host="0.0.0.0")
    asyncio.run(app.handle_knowledge_source_add(_add(name="elsewhere")))
    assert fake.rows[(ORG, NS, "elsewhere")].created_by == ""
    serve(monkeypatch)
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert fake.rows[(ORG, NS, "design-decks")].created_by == "you"


def test_clickhouse_only_source_writes_open_no_postgres_session(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ClickHouse server and chDB share this path: the KeeperMap lease alone serializes
    source writes, with no Postgres session and no Postgres state left behind."""
    from server.core import pg

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a ClickHouse-only source write opened a Postgres session")

    for name in ("lock_session", "dedicated", "connect_dedicated"):
        monkeypatch.setattr(pg, name, refuse)
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    asyncio.run(app.handle_knowledge_source_add(_add()))
    asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))

    async def sync_turn() -> None:
        # A sync turn's two leases: its start and its state write.
        for _ in range(2):
            async with app.sources_lease(ORG, NS):
                pass

    asyncio.run(sync_turn())
    lease = app._sources_lease_name(ORG, NS)
    assert fake.leases.count(lease) >= 4 and not pg.authority_state_present()


# ---- source retention: add, list, inspect, removal ---------------------------


class _Governed:
    """The controls, change and governance rows of a namespace's sources, newest each,
    with every statement logged beside whether the sources lease was held."""

    def __init__(self) -> None:
        self.controls: dict[str, dict[str, Any]] = {}
        self.changes: dict[str, dict[str, Any]] = {}  # by change id
        self.states: dict[str, tuple[str, dict[str, Any]]] = {}
        self.rules: dict[tuple[str, str], dict[str, Any]] = {}  # (source, rule id) -> newest
        self.sent: list[tuple[str, bool]] = []
        self.order: list[str] = []
        self.cancelled: list[tuple[str, bool]] = []
        self.versions: list[int] = []
        self.held = False
        self.fleet = True
        self.admin = True
        self.fail_reads = False
        self.checks: dict[str, Any] = {}  # a recording source's store check row

    def log(self, statement: str) -> None:
        self.sent.append((statement, self.held))
        if self.fail_reads and statement.startswith("read"):
            raise RuntimeError("the replica did not answer")

    def under_lease(self) -> list[str]:
        return [s for s, held in self.sent if held]

    def count_of(self, statement: str) -> int:
        return sum(s == statement for s, _ in self.sent)

    def controls_row(self, src: KnowledgeSource, days: int, **over: Any) -> None:
        self.controls[src.name] = {
            "source_name": src.name,
            "source_id": src.source_id,
            "retention_days": days,
            "retention_scope": "",
            "follow_store": 0,
            "recording_links": 0,
            "optout_reaction": "",
            "secret_policy": "",
            "secret_allow_patterns": [],
            "exclude_authors": ["answer_app"],
            "bot_threads_exclude": 0,
            "bot_threads_keep_channels": [],
            "bot_threads_keep_authors": [],
            "backfill_days": None,
            "version": 3,
            **over,
        }

    def rule(self, src: KnowledgeSource, rule_id: str, text: str) -> None:
        """An active title rule of the source's live id, as `set_rules` writes it."""
        from server.knowledge.domain.source_rules import Rule, parse_rule
        from server.knowledge.store import source_rules as rules_store

        kind, value, keys = parse_rule(src.kind, "title_contains", {"text": text}, "")
        rule = Rule(rule_id, kind, value, keys, "", "", datetime.now(UTC))
        self.rules[(src.name, rule_id)] = rules_store.rule_row(
            src, rule, actor="human:ana@acme.com", version=2
        )

    def profile_row(self, src: KnowledgeSource, kind: str, rule_id: str) -> None:
        """An active profile row of the source's live id: a JSON value, no match keys."""
        from server.knowledge.domain.source_rules import Rule
        from server.knowledge.store import source_rules as rules_store

        rule = Rule(rule_id, kind, {"pattern": "ACME-[0-9]+"}, (), "", "", datetime.now(UTC))
        self.rules[(src.name, rule_id)] = rules_store.rule_row(
            src, rule, actor="human:ana@acme.com", version=2
        )

    def pending(self, src: KnowledgeSource, change_id: str, **over: Any) -> None:
        at = datetime.now(UTC).replace(microsecond=0)
        self.changes[change_id] = {
            "source_name": src.name,
            "source_id": src.source_id,
            "change_id": change_id,
            "cause": "retention",
            "rule_id": "",
            "state": "pending",
            "deletes_at": at,
            "documents": 4,
            "by_type": json.dumps({"other_document": 4}),
            "previous": json.dumps({"retention_days": 0, "retention_scope": "discussions"}),
            "next": json.dumps({"retention_days": 30, "retention_scope": "discussions"}),
            "confirmed_by": "human:ana@acme.com",
            "created_at": at,
            "changed_at": at,
            "version": 1,
            **over,
        }


@pytest.fixture
def governed(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> _Governed:
    from server.auth import machines
    from server.knowledge.app import document_removals, source_controls
    from server.knowledge.domain.source_controls import apply_state_delta
    from server.knowledge.store import source_controls as controls_store
    from server.knowledge.store import source_governance as gov_store
    from server.knowledge.store import source_rules as rules_store
    from server.knowledge.store import store_check as check_store

    g = _Governed()

    @contextlib.asynccontextmanager
    async def sources_lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        g.held = True
        try:
            yield
        finally:
            g.held = False

    async def read_controls(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
        g.log("read controls")
        return {n: dict(g.controls[n]) for n in names if n in g.controls}

    async def read_changes(org: str, ns: str, names: Any, **kw: Any) -> list[dict[str, Any]]:
        g.log("read changes")
        return [
            dict(r)
            for r in g.changes.values()
            if r["source_name"] in names and r["state"] in kw["states"]
        ]

    async def next_version(*_: Any, **__: Any) -> int:
        g.log("next version")
        g.versions.append(len(g.versions) + 10)
        return g.versions[-1]

    async def insert_controls(rows: Any, **_: Any) -> None:
        g.log("insert controls")
        g.order.append("controls")
        g.controls.update((r["source_name"], dict(r)) for r in rows)

    async def insert_changes(rows: Any, **_: Any) -> None:
        g.log("insert changes")
        g.changes.update((r["change_id"], dict(r)) for r in rows)

    async def read_states(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
        g.log("read states")
        return {n: gov_store.StoredState(*g.states[n]) for n in names if n in g.states}

    async def update_states(org: str, ns: str, deltas: Any, **_: Any) -> dict[str, Any]:
        if not deltas:
            return {}
        g.log("read states")
        written = {}
        for name, (source_id, delta) in deltas.items():
            stored_id, detail = g.states.get(name, ("", None))
            written[name] = apply_state_delta(detail, stored_id, source_id, delta)
            g.states[name] = (source_id, written[name])
        g.log("insert states")
        return written

    async def read_rules(
        org: str, ns: str, names: Any, *, with_profile: bool = False, **_: Any
    ) -> list[dict[str, Any]]:
        g.log("read rules")
        return [
            dict(r)
            for r in g.rules.values()
            if r["source_name"] in names and r["state"] == "active"
            if with_profile or not is_profile_kind(r["kind"])
        ]

    async def insert_rules(rows: Any, **_: Any) -> None:
        g.log("insert rules")
        g.order.append("rules")
        g.rules.update(((r["source_name"], r["rule_id"]), dict(r)) for r in rows)

    async def fleet_at(client: Any, migration: int) -> bool:
        return g.fleet

    async def is_admin(org: str, ns: str) -> bool:
        return g.admin

    async def cancel_candidates(org: str, ns: str, change_id: str) -> int:
        g.cancelled.append((change_id, g.held))
        return 0

    async def read_checks(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
        g.log("read checks")
        return {n: g.checks[n] for n in names if n in g.checks}

    async def write_checks(org: str, ns: str, rows: Any, **_: Any) -> None:
        g.log("insert checks")
        g.checks.update(rows)

    real_insert = fake.insert_source

    async def insert_source(src: KnowledgeSource) -> None:
        g.order.append("source")
        await real_insert(src)

    for target, name, fn in [
        (app, "sources_lease", sources_lease),
        (controls_store, "read_controls", read_controls),
        (controls_store, "read_changes", read_changes),
        (controls_store, "controls_next_version", next_version),
        (controls_store, "change_next_version", next_version),
        (controls_store, "insert_controls", insert_controls),
        (controls_store, "insert_changes", insert_changes),
        (gov_store, "read_states", read_states),
        (gov_store, "update_states", update_states),
        (rules_store, "read_active", read_rules),
        (rules_store, "rules_next_version", next_version),
        (rules_store, "insert", insert_rules),
        (machines, "fleet_at", fleet_at),
        (source_controls, "is_admin", is_admin),
        (document_removals, "cancel_candidates", cancel_candidates),
        (check_store, "read_checks", read_checks),
        (check_store, "write_checks", write_checks),
        (fake, "insert_source", insert_source),
    ]:
        monkeypatch.setattr(target, name, fn)
    return g


def _retention(days: int = 30, scope: str | None = None) -> dict[str, Any]:
    return {"retention_days": days, "retention_scope": scope}


def test_an_add_with_retention_writes_its_controls_before_the_source_row(
    fake: _Store, governed: _Governed
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(retention=_retention(30))))
    src = fake.rows[(ORG, NS, "design-decks")]
    assert governed.order == ["controls", "source"]  # in force before the first sync pass
    row = governed.controls["design-decks"]
    assert (row["source_id"], row["retention_days"], row["retention_scope"]) == (
        src.source_id,
        30,
        "",  # no scope sent: a Drive source's default, discussions, applies
    )
    assert ("insert controls", True) in governed.sent


def test_an_add_with_retention_waits_for_every_replica_to_read_controls(
    fake: _Store, governed: _Governed
) -> None:
    governed.fleet = False
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(retention=_retention(30))))
    assert e.value.to_detail().get("retry_after_s") == 30
    assert fake.rows == {} and governed.controls == {}
    # A dry run validates and writes nothing, whatever the fleet runs.
    out = asyncio.run(app.handle_knowledge_source_add(_add(retention=_retention(30), dry_run=True)))
    assert out.dry_run and fake.rows == {} and governed.order == []


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        # Notion holds no transcripts: retention there names every document.
        (
            {"kind": "notion", "config": {"page_ids": ["0123456789abcdef0123456789abcdef"]}},
            "scope_required",
        ),
        ({"credential_mode": "connected"}, "not_governable"),
    ],
)
def test_an_add_whose_retention_cannot_apply_is_refused_before_any_probe(
    fake: _Store, governed: _Governed, kw: dict[str, Any], reason: str
) -> None:
    with pytest.raises(BadConfigError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(retention=_retention(30), **kw)))
    assert e.value.to_detail()["reason"] == reason
    assert fake.probes == [] and fake.rows == {} and governed.order == []


def test_an_add_with_rules_writes_them_before_the_source_row(
    fake: _Store, governed: _Governed
) -> None:
    rules = [{"kind": "title_contains", "value": {"text": "[privileged]"}, "note": "counsel"}]
    asyncio.run(app.handle_knowledge_source_add(_add(rules=rules)))
    src = fake.rows[(ORG, NS, "design-decks")]
    assert governed.order == ["rules", "source"]  # in force before the first sync pass
    row = governed.rules[("design-decks", "r_1")]
    assert (row["source_id"], row["kind"], row["note"], row["state"]) == (
        src.source_id,
        "title_contains",
        "counsel",
        "active",
    )
    assert row["match_keys"] == ["t:[privileged]"]
    listed, inspected = _listed_and_inspected()
    assert listed.rule_counts == {"title_contains": 1} == inspected.rule_counts
    assert [r.rule_id for r in inspected.rules or []] == ["r_1"]
    governed.admin = False
    listed, inspected = _listed_and_inspected()
    assert inspected.rule_counts == {"title_contains": 1} and inspected.rules is None


def test_an_add_with_a_field_rule_waits_for_every_build_that_reads_its_kind(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an add writes a length rule while a live build would read it as
    unreadable and block the source."""
    from server.auth import machines
    from server.knowledge.domain.source_rules import RULE_KINDS_MIGRATION

    async def fleet_at(client: Any, migration: int) -> bool:
        return migration != RULE_KINDS_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    rules = [{"kind": "min_length", "value": {"chars": "200"}}]
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(rules=rules)))
    assert e.value.to_detail()["reason"] == "rollout_incomplete"
    assert fake.rows == {} and governed.rules == {}
    title = [{"kind": "title_contains", "value": {"text": "[privileged]"}}]
    asyncio.run(app.handle_knowledge_source_add(_add(rules=title)))
    assert [r["kind"] for r in governed.rules.values()] == ["title_contains"]


@pytest.mark.parametrize(
    ("kw", "rule", "reason"),
    [
        ({}, {"kind": "document", "value": {"address": "https://x/1"}}, "rule_kind"),
        ({}, {"kind": "title_contains", "value": {"text": "ab"}}, "title_short"),
        (
            {"credential_mode": "connected"},
            {"kind": "title_contains", "value": {"text": "abc"}},
            "not_governable",
        ),
    ],
)
def test_an_add_whose_rules_cannot_apply_is_refused_before_any_probe(
    fake: _Store, governed: _Governed, kw: dict[str, Any], rule: dict[str, Any], reason: str
) -> None:
    with pytest.raises(BadConfigError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(rules=[rule], **kw)))
    assert e.value.to_detail()["reason"] == reason
    assert fake.probes == [] and fake.rows == {} and governed.order == []


def _listed_and_inspected() -> tuple[Any, Any]:
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    return listed.sources[0], asyncio.run(app.handle_knowledge_source_inspect(body))


def test_list_and_inspect_show_retention_and_a_change_s_values_to_admins_only(
    fake: _Store, governed: _Governed
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, "design-decks")]
    governed.controls_row(src, 30)
    governed.pending(src, "pc_1")
    counts = {"retention_pending": 5, "retention_pending_held": 2, "retention_unknown_time": 1}
    governed.states["design-decks"] = (src.source_id, {"counts": counts})
    for entry in _listed_and_inspected():
        assert (entry.retention_days, entry.retention_scope) == (30, "discussions")
        assert (entry.retention_pending, entry.retention_unknown_time) == (5, 1)
        [change] = entry.pending_changes
        assert change.id == "pc_1" and change.confirmed_by == "human:ana@acme.com"
        assert change.next == {"retention_days": 30, "retention_scope": "discussions"}
        assert not entry.retention_unreadable
    governed.admin = False
    for entry in _listed_and_inspected():
        assert entry.retention_days == 30 and entry.retention_pending == 3  # held left out
        [change] = entry.pending_changes
        assert (change.previous, change.next, change.confirmed_by) == (None, None, None)
        assert change.documents == 4


def test_a_following_recording_source_shows_the_store_deletions_governance_held(
    fake: _Store, governed: _Governed
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    src = fake.rows[key] = dataclasses.replace(fake.rows[key], kind="recording")
    governed.controls_row(src, 0, follow_store=1)
    governed.states["design-decks"] = (src.source_id, {"counts": {"store_deleted_held": 4}})
    for entry in _listed_and_inspected():
        assert entry.sync.store_deleted_held == 4
    # Off, the count is left out until governance or the turn-off clears it.
    governed.controls_row(src, 0)
    for entry in _listed_and_inspected():
        assert entry.sync.store_deleted_held is None


def test_a_source_whose_retention_does_not_read_shows_blocked_with_the_defaults(
    fake: _Store, governed: _Governed
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, "design-decks")]
    governed.controls_row(src, 99_999)  # out of range: never the defaults silently
    for entry in _listed_and_inspected():
        assert entry.retention_unreadable and entry.retention_days == 0
        assert (entry.sync.status, entry.sync.reason) == ("blocked", "retention_unreadable")
    # Readable controls beside a change row that does not decode: blocked, with values.
    governed.controls_row(src, 30)
    governed.pending(src, "pc_7", by_type="[]")
    for entry in _listed_and_inspected():
        assert not entry.retention_unreadable and entry.retention_days == 30
        assert entry.sync.reason == "retention_unreadable"
    # Reads that fail answer every source unreadable, never "no retention".
    governed.fail_reads = True
    for entry in _listed_and_inspected():
        assert entry.retention_unreadable and entry.sync.status == "blocked"


def test_removing_a_source_cancels_its_changes_and_resets_its_rows(
    fake: _Store, governed: _Governed
) -> None:
    from server.knowledge.store.source_controls import NIL_SOURCE_ID

    asyncio.run(app.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, "design-decks")]
    governed.controls_row(src, 30)
    governed.pending(src, "pc_1")
    governed.states["design-decks"] = (
        src.source_id,
        {"unsettled": ["pc_0"], "counts": {"retention_pending": 9}, "more": True},
    )
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    assert governed.changes["pc_1"]["state"] == "cancelled"
    controls = governed.controls["design-decks"]
    assert (controls["source_id"], controls["retention_days"]) == (NIL_SOURCE_ID, 0)
    assert governed.states["design-decks"][1] == {"v": 1, "unsettled": ["pc_0", "pc_1"]}
    # The candidates are cancelled after the lease, the sources' rows under it.
    assert governed.cancelled == [("pc_1", False)]
    assert {"insert changes", "insert controls", "insert states"} <= set(governed.under_lease())
    assert governed.count_of("read checks") == 0  # a gdrive source has no store check


def test_removing_a_following_recording_source_leaves_its_store_ids_to_settle(
    fake: _Store, governed: _Governed
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    src = fake.rows[key] = dataclasses.replace(fake.rows[key], kind="recording")
    governed.controls_row(src, 0, follow_store=1)
    governed.checks["design-decks"] = _done_check(src, "sc_9")
    governed.states["design-decks"] = (src.source_id, {"unsettled": []})
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    follow = f"follow_store:{src.source_id}"
    assert governed.states["design-decks"][1]["unsettled"] == [follow, "sc_9"]
    assert tuple(governed.checks["design-decks"]) == ("", "")  # written empty
    assert "insert checks" in governed.under_lease()
    assert governed.cancelled == [(follow, False), ("sc_9", False)]


def test_removing_a_source_before_its_new_check_ran_cancels_the_check_it_replaced(
    fake: _Store, governed: _Governed
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    src = fake.rows[key] = dataclasses.replace(fake.rows[key], kind="recording")
    governed.checks["design-decks"] = _done_check(
        src, "sc_9", state="running", finished_at=None, replaces="sc_8"
    )
    governed.states["design-decks"] = (src.source_id, {"unsettled": []})
    body = KnowledgeSourceRemoveInput(
        org=ORG, namespace=NS, name="design-decks", confirm="design-decks"
    )
    asyncio.run(app.handle_knowledge_source_remove(body))
    assert governed.states["design-decks"][1]["unsettled"] == ["sc_9", "sc_8"]
    assert governed.cancelled == [("sc_9", False), ("sc_8", False)]


def test_retiring_a_namespace_s_sources_leaves_their_ids_to_governance(
    fake: _Store, governed: _Governed, audit_retirements: AuditRetirements
) -> None:
    for name in ("calls", "decks", "notes"):
        asyncio.run(app.handle_knowledge_source_add(_add(name=name)))
        src = fake.rows[(ORG, NS, name)]
        governed.pending(src, f"pc_{name}")
    asyncio.run(app.deactivate_namespace_sources(ORG, NS))
    assert {c["state"] for c in governed.changes.values()} == {"cancelled"}
    for name in ("calls", "decks", "notes"):
        assert governed.states[name][1]["unsettled"] == [f"pc_{name}"]
    assert governed.cancelled == []  # governance's next pass settles them
    assert audit_retirements.calls == [(ORG, NS, ("calls", "decks", "notes"))]


# What `_drop_governance` sends while the sources lease is held, one term per change:
DROP_GOVERNANCE_STATEMENTS = (
    3  # one read each of the controls, pending changes and governance rows
    + 2  # the cancelled changes: their version and one insert
    + 2  # the controls back to the defaults: their version and one insert
    + 2  # the governance rows: one re-read and one insert
    + 3  # the exclusion rules: one read, their version and one insert
    + 2  # the store check rows of recording sources: one read and one insert
)


def _done_check(src: KnowledgeSource, check_id: str = "sc_1", **more: Any) -> Any:
    from server.knowledge.domain import store_check as check
    from server.knowledge.store.store_check import StoredCheck

    fields = {"state": "done", "finished_at": datetime.now(UTC), **more}
    return StoredCheck(src.source_id, check.encode(check.CheckState(check_id=check_id, **fields)))


def _sources(count: int, prefix: str, **kw: Any) -> list[KnowledgeSource]:
    return [
        KnowledgeSource(
            org=ORG,
            namespace=NS,
            name=f"{prefix}-{i:03}",
            kind="gdrive",
            source_id=str(uuid.UUID(int=i + (1000 if prefix == "served" else 0))),
            **kw,
        )
        for i in range(count)
    ]


@pytest.mark.parametrize("served_count", [3, 300])
def test_dropping_governance_sends_the_same_statements_for_any_count(
    governed: _Governed, served_count: int
) -> None:
    unserved = _sources(20, "mirror", access=domain.MIRRORED_ACCESS)
    unserved += _sources(20, "connected", credential_mode="connected")
    served = _sources(served_count, "served")
    # Every other one a recording source with a done store check.
    served = [
        dataclasses.replace(s, kind="recording") if i % 2 else s for i, s in enumerate(served)
    ]
    for src in served:
        governed.controls_row(src, 30)
        governed.rule(src, "r_1", "salary")
        governed.pending(src, f"pc_{src.name}")
        governed.states[src.name] = (src.source_id, {"unsettled": []})
        if src.kind == "recording":
            governed.checks[src.name] = _done_check(src)
    governed.held = True
    asyncio.run(app._drop_governance(ORG, NS, unserved + served))
    assert len(governed.sent) == DROP_GOVERNANCE_STATEMENTS
    for table in ("controls", "changes", "states", "rules", "checks"):
        assert governed.count_of(f"insert {table}") == 1
    # Each served source's rule is written removed and blanked.
    assert all(
        (r["state"], r["value"], r["match_keys"], r["note"]) == ("removed", "{}", [], "")
        for r in governed.rules.values()
    )
    # Each written row's version is newer than any it replaces.
    assert all(r["version"] > 3 for r in governed.controls.values())
    assert all(r["version"] > 1 for r in governed.changes.values())


def test_dropping_governance_blanks_a_removed_source_s_profile_rows_with_its_rules(
    governed: _Governed,
) -> None:
    (src,) = _sources(1, "served")
    governed.rule(src, "r_1", "salary")
    governed.profile_row(src, "profile", "p_profile")
    governed.profile_row(src, "reference", "p_reference_a")
    asyncio.run(app._drop_governance(ORG, NS, [src]))
    assert governed.count_of("insert rules") == 1
    assert {
        rule_id: (r["kind"], r["state"], r["value"], r["match_keys"])
        for (_, rule_id), r in governed.rules.items()
    } == {
        "r_1": ("title_contains", "removed", "{}", []),
        "p_profile": ("profile", "removed", "{}", []),
        "p_reference_a": ("reference", "removed", "{}", []),
    }


def test_dropping_governance_of_sources_with_none_sends_only_the_reads(
    governed: _Governed,
) -> None:
    asyncio.run(
        app._drop_governance(ORG, NS, _sources(40, "connected", credential_mode="connected"))
    )
    assert governed.sent == []
    # A mirrored source takes exclusions and document rules: its rows are read too.
    mirrored = _sources(2, "mirror", access=domain.MIRRORED_ACCESS)
    asyncio.run(app._drop_governance(ORG, NS, _sources(3, "served") + mirrored))
    assert [s for s, _ in governed.sent] == [
        "read controls",
        "read changes",
        "read states",
        "read rules",
    ]


def test_dropping_governance_cancels_an_assigned_source_s_pending_change(
    governed: _Governed,
) -> None:
    """Fails when a removed source assigned to a worker subject, which takes retention
    while its copies live in the namespace, keeps its controls or its pending change: the
    change would wait where no view shows it, its candidates open."""
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="scout-notes",
        kind="mcp",
        source_id=str(uuid.UUID(int=7)),
        credential_mode="worker",
        worker_subject="sa:fleet:scout",
    )
    governed.controls_row(src, 30)
    governed.pending(src, "pc_1")
    assert asyncio.run(app._drop_governance(ORG, NS, [src])) == {src.name: ["pc_1"]}
    assert governed.changes["pc_1"]["state"] == "cancelled"
    assert governed.controls[src.name]["retention_days"] == 0
    assert governed.states[src.name][1]["unsettled"] == ["pc_1"]


def test_the_erasure_step_deletes_the_controls_once_every_turn_has_ended(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    asyncio.run(app.handle_knowledge_source_add(_add(namespace="team-a")))
    clock = _clocked(monkeypatch, {_turn("design-decks"): 110.0})
    deleted: list[float] = []

    async def delete_namespaces(org: str, namespaces: list[str], **_: Any) -> None:
        deleted.append(clock.t)

    monkeypatch.setattr(controls_store, "delete_namespaces", delete_namespaces)
    # A turn still running at the deadline: nothing is deleted, the retry deletes.
    with pytest.raises(OverloadedError):
        asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=5.0))
    assert deleted == []
    asyncio.run(app.retire_sources_of(ORG, ["team-a"], wait_s=30.0))
    assert deleted == [110.0]


def test_the_list_counts_each_source_s_cascade_in_one_read(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import decision_lineage
    from server.memory.store import decision_sources

    for name in ("calls", "decks"):
        asyncio.run(app.handle_knowledge_source_add(_add(name=name)))
    reads: list[list[str]] = []

    async def cascade_by_sources(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
        reads.append(list(names))
        return {"calls": {"retired": 2, "deleted": 1}}

    monkeypatch.setattr(decision_sources, "cascade_by_sources", cascade_by_sources)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    cascades = {s.name: s.cascade.model_dump() for s in listed.sources if s.cascade}
    assert cascades == {
        "calls": {"retired": 2, "deleted": 1, "kept": 0},
        "decks": {"retired": 0, "deleted": 0, "kept": 0},  # no edge: zeros
    }
    assert reads == [["calls", "decks"]]

    async def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the replica did not answer")

    monkeypatch.setattr(decision_lineage, "cascade_by_sources", down)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert [s.cascade for s in listed.sources] == [None, None]


# ------------------------------------------------------------------ a recording source's links

ZOOM = {"provider": "zoom", "ids": ["84512345678"]}


@pytest.fixture
def links(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A recording source named `weekly`, its controls row as the store holds it, every
    controls write with whether the sources lease was held, and the fleet's gate."""
    from server.auth import machines
    from server.knowledge.app import source_controls
    from server.knowledge.store import discussion_turns
    from server.knowledge.store import source_controls as controls_store

    asyncio.run(app.handle_knowledge_source_add(_add(name="weekly", kind="recording", config=ZOOM)))
    state: dict[str, Any] = {"row": None, "writes": [], "ready": True, "counted": []}
    held: list[bool] = []

    @contextlib.asynccontextmanager
    async def _lease(org: str, namespace: str) -> AsyncIterator[None]:
        held.append(True)
        try:
            yield
        finally:
            held.pop()

    async def read_controls(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        row = state["row"]
        return {"weekly": row} if row is not None and "weekly" in names else {}

    async def insert_controls(rows: Any, **_: Any) -> None:
        state["writes"].append((bool(held), [dict(r) for r in rows]))
        state["row"] = dict(rows[-1])

    async def fleet_at(ch: Any, migration: int) -> bool:
        assert migration == source_controls.SOURCE_CONTROLS_MIGRATION
        return bool(state["ready"])

    async def count(org: str, namespace: str, tag: str) -> int:
        state["counted"].append(tag)
        return 1030

    monkeypatch.setattr(app, "sources_lease", _lease)
    monkeypatch.setattr(controls_store, "read_controls", read_controls)
    monkeypatch.setattr(controls_store, "insert_controls", insert_controls)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(discussion_turns, "source_document_count", count)
    return state


def _links_update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="weekly", **kw)


def _switched_on(fake: _Store, links: dict[str, Any]) -> None:
    links["row"] = {
        "source_name": "weekly",
        "source_id": _stored(fake, "weekly").source_id,
        "retention_days": 0,
        "retention_scope": "",
        "follow_store": 0,
        "recording_links": 1,
        "optout_reaction": "",
        "secret_policy": "",
        "secret_allow_patterns": [],
        "exclude_authors": ["answer_app"],
        "bot_threads_exclude": 0,
        "bot_threads_keep_channels": [],
        "bot_threads_keep_authors": [],
        "backfill_days": None,
        "version": 1,
    }


def test_turning_links_on_needs_the_source_s_name(fake: _Store, links: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as refused:
        asyncio.run(app.handle_knowledge_source_update(_links_update(recording_links=True)))
    detail = refused.value.to_detail()
    assert detail["code"] == "CONFIRM_REQUIRED" and detail["transcripts"] == 1030
    assert "1,030 transcripts" in str(detail["message"]) and "('weekly')" in str(detail["message"])
    assert links["counted"] == ["source:weekly"] and links["writes"] == []
    wrong = _links_update(recording_links=True, confirm="weekly-2")
    assert _code(app.handle_knowledge_source_update(wrong)) == "CONFIRM_REQUIRED"
    assert links["writes"] == []


def test_turning_links_on_writes_the_controls_under_the_lease(
    fake: _Store, links: dict[str, Any]
) -> None:
    before = dict(fake.rows)
    body = _links_update(recording_links=True, confirm="  Weekly ")
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.recording_links is True and out.name == "weekly"
    [(under_lease, [row])] = links["writes"]
    assert under_lease and row["recording_links"] == 1
    assert row["source_id"] == _stored(fake, "weekly").source_id
    # The switch lives in the controls: the source row is not written again.
    assert fake.rows == before
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert subject["recording_links"] is True


def test_turning_links_off_needs_no_name_and_the_value_in_force_writes_nothing(
    fake: _Store, links: dict[str, Any]
) -> None:
    _switched_on(fake, links)
    out = asyncio.run(app.handle_knowledge_source_update(_links_update(recording_links=False)))
    assert out.recording_links is False
    assert [row[0]["recording_links"] for _, row in links["writes"]] == [0]
    again = asyncio.run(app.handle_knowledge_source_update(_links_update(recording_links=False)))
    assert again.recording_links is False and len(links["writes"]) == 1
    assert links["counted"] == []


def test_links_wait_for_every_replica_to_read_the_controls(
    fake: _Store, links: dict[str, Any]
) -> None:
    links["ready"] = False
    with pytest.raises(OverloadedError) as waiting:
        asyncio.run(app.handle_knowledge_source_update(_links_update(recording_links=False)))
    assert waiting.value.to_detail()["retry_after_s"] == 30
    assert links["writes"] == []


def test_links_on_another_kind_are_refused(fake: _Store, links: dict[str, Any]) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    body = _update(recording_links=True, confirm="design-decks")
    assert _code(app.handle_knowledge_source_update(body)) == "BAD_CONFIG"
    gdrive = _add(name="decks-two", recording_links=True)
    assert _code(app.handle_knowledge_source_add(gdrive)) == "BAD_CONFIG"
    assert links["writes"] == []


@pytest.mark.parametrize("mode", ["crawl", "connected"])
def test_links_on_a_crawl_or_connected_source_are_refused_before_its_update(
    fake: _Store, links: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from server.knowledge.app import connected_sources, crawl_sources

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], credential_mode=mode)

    async def _must_not_run(*_: Any, **__: Any) -> Any:
        raise AssertionError("the update reached the mode's own handler")

    monkeypatch.setattr(crawl_sources, "update", _must_not_run)
    monkeypatch.setattr(connected_sources, "update", _must_not_run)
    body = _update(recording_links=True, confirm="design-decks")
    assert _code(app.handle_knowledge_source_update(body)) == "BAD_CONFIG"


def test_a_recording_source_takes_a_switch_and_answers_the_links_in_force(
    fake: _Store, links: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _switched_on(fake, links)
    out = asyncio.run(app.handle_knowledge_source_update(_links_update(mine_decisions=False)))
    assert out.recording_links is True and _stored(fake, "weekly").mine_decisions is False
    monkeypatch.setattr(app, "_source_repo", AsyncMock(return_value="repo-1"))
    monkeypatch.setattr(app.document_rules, "judge_scope_change", AsyncMock())
    out = asyncio.run(app.handle_knowledge_source_update(_links_update(repo="acme/web")))
    assert out.repo == "repo-1" and _stored(fake, "weekly").repo == "repo-1"
    assert out.recording_links is True and links["writes"] == []
    # An item change is still refused, and the switch sent beside it is left as it was.
    body = _links_update(recording_links=False, include=["pdf"])
    assert _code(app.handle_knowledge_source_update(body)) == "BAD_KIND"
    assert links["writes"] == []


def test_an_add_sets_links_on_before_the_source_goes_active(
    fake: _Store, links: dict[str, Any]
) -> None:
    body = _add(name="standup", kind="recording", config=ZOOM, recording_links=True)
    out = asyncio.run(app.handle_knowledge_source_add(body))
    assert out.recording_links is True
    [(_, [row])] = links["writes"]
    assert row["recording_links"] == 1 and row["source_name"] == "standup"
    assert row["source_id"] == _stored(fake, "standup").source_id
    subject = app.source_add_audit_subject(body, out.model_dump())
    assert subject["recording_links"] is True


def test_links_over_controls_that_do_not_decode_are_refused_and_nothing_is_written(
    fake: _Store, links: dict[str, Any]
) -> None:
    _switched_on(fake, links)
    links["row"] = {**links["row"], "recording_links": 7}
    with pytest.raises(PreconditionFailedError) as refused:
        asyncio.run(app.handle_knowledge_source_update(_links_update(recording_links=False)))
    assert refused.value.to_detail()["reason"] == "retention_unreadable"
    assert links["writes"] == []


def test_a_links_change_keeps_the_stored_retention_and_reads_the_row_once_under_the_lease(
    fake: _Store, links: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    _switched_on(fake, links)
    links["row"] = {**links["row"], "recording_links": 0, "retention_days": 30}
    links["row"]["retention_scope"] = "all"
    read = controls_store.read_controls
    reads: list[int] = []

    async def counted(*args: Any, **kw: Any) -> dict[str, Any]:
        reads.append(1)
        return await read(*args, **kw)

    monkeypatch.setattr(controls_store, "read_controls", counted)
    body = _links_update(recording_links=True, confirm="weekly")
    assert asyncio.run(app.handle_knowledge_source_update(body)).recording_links is True
    [(_, [row])] = links["writes"]
    assert (row["recording_links"], row["retention_days"], row["retention_scope"]) == (1, 30, "all")
    # One read for the value in force, one under the lease that the write replaces.
    assert len(reads) == 2


@pytest.mark.parametrize("beside", [{}, {"mine_decisions": False}])
def test_a_links_change_the_update_refuses_under_the_lease_is_not_written(
    fake: _Store, links: dict[str, Any], monkeypatch: pytest.MonkeyPatch, beside: dict[str, Any]
) -> None:
    # Fails when the switch is written before the update's own refusals under the lease:
    # the source added again meanwhile, or an erasure of the namespace started.
    key = (ORG, NS, "weekly")
    first = fake.rows[key]
    body = _links_update(recording_links=True, confirm="weekly", **beside)

    @contextlib.asynccontextmanager
    async def _readded(org: str, namespace: str) -> AsyncIterator[None]:
        fake.rows[key] = dataclasses.replace(first, source_id="another")
        yield

    monkeypatch.setattr(app, "sources_lease", _readded)
    with pytest.raises(SourceReplacedError):
        asyncio.run(app.handle_knowledge_source_update(body))
    assert links["writes"] == []
    fake.rows[key] = first
    monkeypatch.setattr(app, "sources_lease", lambda org, namespace: contextlib.nullcontext())
    erasing = AsyncMock(side_effect=ErasureRunningError("an erasure will still run"))
    monkeypatch.setattr(app, "_require_no_erasure", erasing)
    with pytest.raises(ErasureRunningError):
        asyncio.run(app.handle_knowledge_source_update(body))
    assert links["writes"] == [] and _stored(fake, "weekly").mine_decisions is True


# ------------------------------------------------------------------ a recording source read by scope

PEOPLE = ["ada@example.com", "grace@example.com", "u-alan"]
BY_SCOPE = {"provider": "zoom", "scope": "users", "users": PEOPLE, "backfill_days": 90}


@pytest.fixture
def scoped(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The namespace title a notice names, the fleet's gate (whether every process reads a
    scope, and each migration it was asked about), and the sources' controls rows."""
    from server.auth import machines
    from server.knowledge.app import source_notices
    from server.knowledge.store import source_controls as controls_store

    state: dict[str, Any] = {"ready": True, "asked": [], "controls": {}}

    async def _title(org: str, namespace: str) -> str:
        return "Engineering"

    async def _fleet_at(ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return bool(state["ready"])

    async def _read_controls(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        return {n: state["controls"][n] for n in names if n in state["controls"]}

    async def _read_changes(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(source_notices, "namespace_title", _title)
    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr(controls_store, "read_controls", _read_controls)
    monkeypatch.setattr(controls_store, "read_changes", _read_changes)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def _scope_notice(config: dict[str, Any] = BY_SCOPE) -> str:
    from server.knowledge.domain import recording_scope

    scope = recording_scope.parse(config)[0]
    return recording_scope.notice_text(scope, namespace_title="Engineering")


def _add_calls(config: dict[str, Any] = BY_SCOPE, **kw: Any) -> KnowledgeSourceAddInput:
    return _add(name="calls", kind="recording", config=config, **kw)


def test_a_scoped_add_without_the_statement_is_refused_with_its_notice(
    fake: _Store, scoped: dict[str, Any]
) -> None:
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add_calls()))
    detail = refused.value.to_detail()
    assert detail["reason"] == "notice_required" and detail["notice"] == _scope_notice()
    assert fake.probes == [] and (ORG, NS, "calls") not in fake.rows
    # A dry run answers the notice without refusing, and stores nothing.
    dry = asyncio.run(app.handle_knowledge_source_add(_add_calls(dry_run=True)))
    assert dry.notice == _scope_notice() and (ORG, NS, "calls") not in fake.rows


def test_a_scoped_add_with_the_statement_is_stored_out_of_an_older_build_s_reach(
    fake: _Store, scoped: dict[str, Any]
) -> None:
    from server.knowledge.domain import recording_scope

    out = asyncio.run(
        app.handle_knowledge_source_add(_add_calls(BY_SCOPE | {"participants_notified": True}))
    )
    assert out.notice == _scope_notice() and out.config == BY_SCOPE
    src = fake.rows[(ORG, NS, "calls")]
    assert src.config == BY_SCOPE and domain.id_list_config(src) is None
    assert recording_scope.RECORDING_SCOPE_MIGRATION in scoped["asked"]
    op = OPERATIONS_BY_NAME["knowledge.source.add"]
    body = _add_calls(BY_SCOPE | {"participants_notified": True})
    subject = op.audit_subject(body, out.model_dump())  # type: ignore[misc]
    assert subject["notice_sha256"] == source_notices_sha(out.notice)
    assert subject["participants_notified"] is True
    assert subject["config"]["users"]["count"] == 3
    assert not any(p in json.dumps(subject) for p in PEOPLE)
    # An id list is stored as the exact list an older build reads.
    ids = asyncio.run(
        app.handle_knowledge_source_add(
            _add(
                name="weekly", kind="recording", config={"provider": "zoom", "ids": ["84512345678"]}
            )
        )
    )
    assert ids.notice == "" and domain.id_list_config(fake.rows[(ORG, NS, "weekly")]) is not None


def source_notices_sha(notice: str) -> str:
    from server.knowledge.app import source_notices

    return source_notices.notice_sha256(notice)


def test_a_scoped_add_waits_for_the_fleet_before_any_probe(
    fake: _Store, scoped: dict[str, Any]
) -> None:
    scoped["ready"] = False
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(
            app.handle_knowledge_source_add(_add_calls(BY_SCOPE | {"participants_notified": True}))
        )
    assert refused.value.to_detail()["retry_after_s"] == 30
    assert fake.probes == [] and (ORG, NS, "calls") not in fake.rows
    # An id list needs no fleet.
    asyncio.run(
        app.handle_knowledge_source_add(
            _add(
                name="weekly", kind="recording", config={"provider": "zoom", "ids": ["84512345678"]}
            )
        )
    )
    assert (ORG, NS, "weekly") in fake.rows


def test_a_recording_option_sent_in_kind_options_is_refused_by_the_transport(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording source's options live in `config`: one sent in `kind_options` is a field
    the closed model does not take, refused by name before the handler runs."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.transport.http as http

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(http, "emit_agent_event", lambda **kw: None)
    served = FastAPI()
    http.attach(served)
    body = _add_calls().model_dump(mode="json", exclude_none=True)
    body["kind_options"] = {"scope": "users"}
    answer = TestClient(served, raise_server_exceptions=False).post(
        "/v1/knowledge.source.add", json=body
    )
    assert answer.status_code == 422, answer.text
    detail = answer.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert [(e["type"], e["loc"]) for e in detail["errors"]] == [
        ("extra_forbidden", ["kind_options", "scope"])
    ]
    assert fake.rows == {} and fake.probes == []


@pytest.mark.parametrize("field", [{"backfill_days": 30}, {"members_notified": True}])
def test_a_recording_add_takes_its_window_and_statement_in_config(
    fake: _Store, scoped: dict[str, Any], field: dict[str, Any]
) -> None:
    with pytest.raises(BadConfigError, match="backfill_days and participants_notified in config"):
        asyncio.run(app.handle_knowledge_source_add(_add_calls(**field)))


def _update_calls(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="calls", **kw)


def test_a_widening_update_needs_the_statement_and_a_narrowing_one_does_not(
    fake: _Store, scoped: dict[str, Any]
) -> None:
    asyncio.run(
        app.handle_knowledge_source_add(_add_calls(BY_SCOPE | {"participants_notified": True}))
    )
    wider = BY_SCOPE | {"users": [*PEOPLE, "linus@example.com"]}
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_update(_update_calls(config=wider)))
    assert refused.value.to_detail()["notice"] == _scope_notice(wider)
    assert fake.rows[(ORG, NS, "calls")].config == BY_SCOPE
    narrower = BY_SCOPE | {"users": PEOPLE[:2]}
    out = asyncio.run(app.handle_knowledge_source_update(_update_calls(config=narrower)))
    assert out.notice == "" and fake.rows[(ORG, NS, "calls")].config == narrower
    attested = wider | {"participants_notified": True}
    out = asyncio.run(app.handle_knowledge_source_update(_update_calls(config=attested)))
    stored = wider | {"users": sorted(wider["users"])}
    assert out.notice == _scope_notice(wider) and fake.rows[(ORG, NS, "calls")].config == stored
    # The same people in another order change nothing.
    reordered = stored | {"users": stored["users"][::-1]}
    out = asyncio.run(app.handle_knowledge_source_update(_update_calls(config=reordered)))
    assert out.config == stored and fake.rows[(ORG, NS, "calls")].config == stored


def test_an_update_from_meeting_ids_to_people_reseals_the_credential_a_turn_reads(
    fake: _Store, scoped: dict[str, Any]
) -> None:
    from server.knowledge.domain import recording_scope

    ids = {"provider": "zoom", "ids": ["84512345678"]}
    asyncio.run(app.handle_knowledge_source_add(_add_calls(ids)))
    before = fake.rows[(ORG, NS, "calls")]
    assert before.credential_enc and not before.secret_enc
    attested = BY_SCOPE | {"participants_notified": True}
    out = asyncio.run(app.handle_knowledge_source_update(_update_calls(config=attested)))
    after = fake.rows[(ORG, NS, "calls")]
    assert out.notice == _scope_notice() and after.source_id == before.source_id
    # Out of an older build's reach, its credential moved with it: a sync turn reads the
    # scope and opens the credential.
    assert domain.id_list_config(after) is None and after.config == BY_SCOPE
    assert after.secret_enc and not after.credential_enc and app.credential_of(after) == SECRET
    assert recording_scope.stored_or_none(after.config) is not None


def test_a_source_moved_from_people_to_meeting_ids_shows_no_walk(
    fake: _Store, scoped: dict[str, Any]
) -> None:
    from server.knowledge.domain import recording_scope

    asyncio.run(
        app.handle_knowledge_source_add(_add_calls(BY_SCOPE | {"participants_notified": True}))
    )
    walk = recording_scope.WindowCursor("full", datetime.now(UTC), 1, "k", None)
    fake.states["calls"] = {
        "state_value": "",
        "detail": json.dumps(
            dict.fromkeys(recording_scope.WALK_KEYS, 1)
            | {"window_cursor": walk.encoded(), "window_advanced_at": "t", "status": "ok"}
        ),
    }
    ids = {"provider": "zoom", "ids": ["84512345678"]}
    asyncio.run(app.handle_knowledge_source_update(_update_calls(config=ids)))
    detail = json.loads(fake.states["calls"]["detail"])
    assert detail["status"] == "ok" and detail["full"] is True
    assert not set(recording_scope.WALK_KEYS) & set(detail)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    sync = listed.sources[0].sync.model_dump()
    walked = {"window_phase", "window_end", "days_listed", "days_total", "users_walked"}
    walked |= {"users_total", "window_advanced_at", "page_token_expired", "users_not_found"}
    assert {k: sync[k] for k in walked} == dict.fromkeys(walked)


def test_a_source_that_reads_people_follows_the_store(fake: _Store, scoped: dict[str, Any]) -> None:
    """Its sync asks Zoom for each listed person's recordings, so an add that reads people
    may follow the store, and a source that follows it moves to people as it is."""
    from server.knowledge.domain import source_controls as controls_domain
    from server.knowledge.store import source_controls as controls_store

    attested = BY_SCOPE | {"participants_notified": True}
    dry = asyncio.run(
        app.handle_knowledge_source_add(
            _add_calls(attested, retention={"follow_store": True}, dry_run=True)
        )
    )
    assert dry.notice == _scope_notice() and (ORG, NS, "calls") not in fake.rows
    ids = {"provider": "zoom", "ids": ["84512345678"]}
    asyncio.run(app.handle_knowledge_source_add(_add_calls(ids)))
    src = fake.rows[(ORG, NS, "calls")]
    following = dataclasses.replace(
        controls_domain.defaults("recording", src.source_id), follow_store=True
    )
    scoped["controls"]["calls"] = controls_store.controls_row(
        src, following, "", actor="x", version=1
    )
    asyncio.run(app.handle_knowledge_source_update(_update_calls(config=attested)))
    assert fake.rows[(ORG, NS, "calls")].config == BY_SCOPE


def test_an_update_replaces_only_a_recording_source_s_config(fake: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_update(_update(config={"folder_ids": [FOLDER]})))
    assert refused.value.to_detail()["reason"] == "config"


def test_a_scoped_check_says_how_many_people_it_reads(
    fake: _Store, scoped: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(
        app.handle_knowledge_source_add(_add_calls(BY_SCOPE | {"participants_notified": True}))
    )

    async def _probe(kind: str, config: dict[str, Any], credential: str, **_: Any) -> Any:
        return source_probes.Probe(documents=4, sample=["Weekly sync"], users=3)

    monkeypatch.setattr(source_probes, "probe", _probe)
    checked = asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="calls")
        )
    )
    assert checked.users == 3
    assert (
        checked.summary
        == "reads the meetings of 3 people; 4 documents in the newest month of the first of them"
    )


def test_a_check_answers_a_user_the_store_does_not_know_and_raises_any_other_refusal(
    fake: _Store, scoped: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(
        app.handle_knowledge_source_add(_add_calls(BY_SCOPE | {"participants_notified": True}))
    )
    refusal: dict[str, Exception | None] = {"raised": None}

    async def _probe(kind: str, config: dict[str, Any], credential: str, **_: Any) -> Any:
        if refusal["raised"] is not None:
            raise refusal["raised"]
        return source_probes.Probe(documents=4, users=3, unknown_user=1)

    monkeypatch.setattr(source_probes, "probe", _probe)
    check = KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="calls")
    checked = asyncio.run(app.handle_knowledge_source_check(check))
    assert not checked.reachable and "config.users[1]" in checked.summary
    refusal["raised"] = BadConfigError("config.provider: one of zoom")
    with pytest.raises(BadConfigError, match="config.provider"):
        asyncio.run(app.handle_knowledge_source_check(check))


def test_a_scoped_source_rotates_past_a_person_the_store_no_longer_knows(
    fake: _Store, scoped: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new credential is probed against the stored config, and a person who left the
    store account, whom the walk counts, does not refuse it: an update could not drop that
    person while the stored credential is revoked, so a refusal here would leave no way
    out but removing the source."""
    import httpx

    from server.clients import recording
    from tests.fixtures.recording_store import RecordingStore

    asyncio.run(
        app.handle_knowledge_source_add(_add_calls(BY_SCOPE | {"participants_notified": True}))
    )
    store = RecordingStore()
    store.add_user("u-ada", PEOPLE[0])  # the other two have left the account
    client = httpx.AsyncClient(transport=httpx.MockTransport(store.answer))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    monkeypatch.setattr(source_probes, "probe", REAL_PROBE)
    new = json.dumps({"account_id": "acc", "client_id": "zc", "client_secret": "rotated"})
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="calls", credential=new)
    out = asyncio.run(app.handle_knowledge_source_rotate(body))
    assert out.probe.users == 3
    assert app.credential_of(fake.rows[(ORG, NS, "calls")]) == new
    assert [user for user, *_ in store.listings()] == [PEOPLE[0]]
    # An add of the same people is refused, naming the first unknown one by index.
    config = BY_SCOPE | {"participants_notified": True}
    again = _add(name="calls-2", kind="recording", config=config, credential=new)
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(again))
    assert refused.value.to_detail()["index"] == 1


def test_only_a_namespace_administrator_is_shown_the_people_a_source_reads(
    fake: _Store, scoped: dict[str, Any], no_grant_reads: None
) -> None:
    """Every reader of a namespace is shown a shared source's details; the people its
    config reads and leaves out go only to an administrator of the namespace."""
    from tests.unit.principals import acting_as

    config = BY_SCOPE | {"exclude_users": ["linus@example.com"]}
    asyncio.run(
        app.handle_knowledge_source_add(_add_calls(config | {"participants_notified": True}))
    )

    async def answers() -> list[dict[str, Any]]:
        listed = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        seen = await app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="calls")
        )
        return [listed.sources[0].config, seen.config]

    with acting_as(_auth(Role.VIEWER)):
        shown = asyncio.run(answers())
    assert shown == [{"provider": "zoom", "scope": "users", "backfill_days": 90}] * 2
    with acting_as(_auth(Role.ADMIN)):
        assert asyncio.run(answers()) == [config] * 2


# ------------------------------------------------------------------ a recording source of an account

ACCOUNT = {"provider": "zoom", "scope": "account", "audience": "namespace"}
ZOOM_KEY = json.dumps({"account_id": "acc", "client_id": "zc", "client_secret": "zs"})


@pytest.fixture
def account_store(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The meeting store the real probe reads, with three active users."""
    import httpx

    from server.clients import recording
    from tests.fixtures.recording_store import RecordingStore

    store = RecordingStore()
    for n, email in enumerate([*PEOPLE[:2], "alan@example.com"]):
        store.add_user(f"u-{n}", email)
    client = httpx.AsyncClient(transport=httpx.MockTransport(store.answer_slowly))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    monkeypatch.setattr(source_probes, "probe", REAL_PROBE)
    return store


def _add_account(config: dict[str, Any] = ACCOUNT, **kw: Any) -> KnowledgeSourceAddInput:
    attested = config | {"participants_notified": True}
    return _add(name="calls", kind="recording", config=attested, credential=ZOOM_KEY, **kw)


def test_an_account_needs_an_audience_and_the_statement_before_any_store_request(
    fake: _Store, scoped: dict[str, Any], account_store: Any
) -> None:
    unnamed = {"provider": "zoom", "scope": "account", "participants_notified": True}
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add_calls(unnamed, credential=ZOOM_KEY)))
    assert refused.value.to_detail()["reason"] == "audience_required"
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add_calls(ACCOUNT, credential=ZOOM_KEY)))
    detail = refused.value.to_detail()
    assert detail["reason"] == "notice_required" and detail["notice"] == _scope_notice(ACCOUNT)
    assert "by everyone in the account" in detail["notice"]
    assert account_store.requests == [] and (ORG, NS, "calls") not in fake.rows


@pytest.mark.parametrize("total", [True, False], ids=["total", "no-total"])
def test_an_account_over_the_bound_is_refused_at_add_before_any_listing(
    fake: _Store,
    scoped: dict[str, Any],
    account_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    total: bool,
) -> None:
    """Fourteen active users against a bound of ten: the store's total refuses in one
    users request, and without one the users listing stops once eleven were read."""
    for k in range(11):
        account_store.add_user(f"s-{k}", f"staff{k}@example.com")
    account_store.page_size, account_store.answers_total = 1, total
    monkeypatch.setattr(settings, "knowledge_recording_account_max_users", 10)
    for dry_run in (True, False):
        account_store.requests.clear()
        with pytest.raises(BadConfigError) as refused:
            asyncio.run(app.handle_knowledge_source_add(_add_account(dry_run=dry_run)))
        detail = refused.value.to_detail()
        assert detail["reason"] == "too_many_users"
        assert "more than 10 active users" in detail["message"]
        assert "knowledge_recording_account_max_users" in detail["message"]
        assert "Ask a platform admin" in detail["message"]
        assert account_store.listings() == []
        # The first page, or the walk capped one past the bound, its first page read once.
        assert len(account_store.user_listings()) == (1 if total else 11)
        assert (ORG, NS, "calls") not in fake.rows


def test_an_account_whose_credential_cannot_list_its_users_is_refused_naming_the_scope(
    fake: _Store, scoped: dict[str, Any], account_store: Any
) -> None:
    """Fails when an account add or rotation whose credential lacks the user-listing scope
    answers a refused credential, or asks the store for the account's users, or when a
    check answers it reachable."""
    from server.clients import recording
    from server.knowledge.domain import recording_scope

    granted = account_store.scopes
    lacking = " ".join(s for s in granted.split() if s not in recording.USER_LIST_SCOPES)
    named = recording_scope.USERS_SCOPE_TEXT.format(scope=recording.USER_LIST_SCOPES[0])
    account_store.scopes = lacking
    for dry_run in (True, False):
        with pytest.raises(BadConfigError) as refused:
            asyncio.run(app.handle_knowledge_source_add(_add_account(dry_run=dry_run)))
        detail = refused.value.to_detail()
        assert (detail["reason"], detail["message"]) == ("users_scope_required", named)
    assert account_store.user_listings() == [] and (ORG, NS, "calls") not in fake.rows
    account_store.scopes = granted
    asyncio.run(app.handle_knowledge_source_add(_add_account()))
    account_store.scopes = lacking
    check = KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="calls")
    checked = asyncio.run(app.handle_knowledge_source_check(check))
    assert not checked.reachable and named in checked.summary
    before = fake.rows[(ORG, NS, "calls")]
    rotate = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="calls", credential=ZOOM_KEY)
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_rotate(rotate))
    assert refused.value.to_detail()["reason"] == "users_scope_required"
    assert fake.rows[(ORG, NS, "calls")] == before


def test_a_dry_run_of_an_account_counts_its_users_and_samples_the_first_one_read(
    fake: _Store, scoped: dict[str, Any], account_store: Any
) -> None:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    account_store.add_meeting("u-1", account_store.meeting("m-1", now, topic="Weekly sync"))
    config = ACCOUNT | {"exclude_users": [PEOPLE[0]]}
    dry = asyncio.run(app.handle_knowledge_source_add(_add_account(config, dry_run=True)))
    assert dry.probe is not None
    assert (dry.probe.users, dry.probe.users_estimated) == (2, False)
    assert (dry.probe.documents, len(dry.probe.sample)) == (1, 1)
    assert [user for user, *_ in account_store.listings()] == ["u-1"]
    assert account_store.user_listings() == [""]


@pytest.mark.parametrize("total", [True, False], ids=["total", "no-total"])
def test_an_account_probe_reads_one_users_page_when_the_store_answers_a_total(
    fake: _Store,
    scoped: dict[str, Any],
    account_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    total: bool,
) -> None:
    """Scaled down tenfold: each store request takes 0.1 s against a probe bound of 2 s,
    the store's request budget left out. An account of 9,000 users answers in a token
    exchange, one users page and one listing when the store answers its total; without
    one, the 30 pages of its users pass the bound."""
    from server.clients import _vendor

    async def _no_draw(what: str, documented: Any = None) -> None:
        return None

    for k in range(9_000 - 3):
        account_store.add_user(f"s-{k}", f"staff{k}@example.com")
    account_store.answers_total = total
    account_store.latency_s = 0.1
    monkeypatch.setattr(_vendor, "draw", _no_draw)
    monkeypatch.setattr(settings, "knowledge_source_probe_timeout_s", 2.0)
    if not total:
        with pytest.raises(ValidationError) as refused:
            asyncio.run(app.handle_knowledge_source_add(_add_account(dry_run=True)))
        detail = refused.value.to_detail()
        assert detail["code"] == "SOURCE_UNREACHABLE"
        assert "did not answer within 2 s" in detail["message"]
        return
    dry = asyncio.run(app.handle_knowledge_source_add(_add_account(dry_run=True)))
    assert dry.probe is not None and dry.probe.users == 9_000
    assert account_store.user_listings() == [""] and len(account_store.listings()) == 1
    assert dry.transcription is None  # the source transcribes nothing


def test_a_dry_run_of_an_account_projects_its_transcription_within_the_probe_s_bound(
    fake: _Store, scoped: dict[str, Any], account_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scaled down tenfold, as above: the 9,000 users counted from one users page, the
    projection lists the people after the first until the probe's bound of 2 s ends, then
    answers the hours of the people it read, scaled to the account, as an estimate, not a
    floor. It never lists the store's users again nor the first person's month."""
    from server.clients import _vendor
    from server.knowledge.app import extractors

    async def _no_draw(what: str, documented: Any = None) -> None:
        return None

    async def _fleet_state(migration: int) -> bool | None:
        return True

    async def _route(fmt: str, media_type: str = "") -> Any:
        # A local route that takes media as long as the setting does, so it bounds no
        # meeting the projection counts.
        return SimpleNamespace(
            backend="local", max_media_seconds=settings.knowledge_stt_max_media_seconds
        )

    for k in range(9_000 - 3):
        account_store.add_user(f"s-{k}", f"staff{k}@example.com")
    started = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for user in ("u-0", "u-1"):
        meeting = account_store.meeting(f"m-{user}", started, transcript=False)
        account_store.add_meeting(user, meeting | {"duration": 60})
    account_store.latency_s = 0.1
    monkeypatch.setattr(_vendor, "draw", _no_draw)
    monkeypatch.setattr(instances, "fleet_state_cached", _fleet_state)
    monkeypatch.setattr(extractors, "media_route", _route)
    monkeypatch.setattr(settings, "knowledge_source_probe_timeout_s", 2.0)
    body = _add_account(ACCOUNT | {"transcribe": True}, dry_run=True)
    dry = asyncio.run(app.handle_knowledge_source_add(body))
    assert dry.probe is not None and dry.probe.users == 9_000
    t = dry.transcription
    assert t is not None and t.estimated and not t.cut
    assert t.route == "local" and t.files_counted == 2
    listed = [user for user, *_ in account_store.listings()]
    assert account_store.user_listings() == [""]
    assert listed[:3] == ["u-0", "u-1", "u-2"] and 3 < len(listed) < 20
    assert len(set(listed)) == len(listed)
    # Two hours among the people read, for every one of the 9,000.
    assert t.audio_hours_per_window == round(2 * 9_000 / len(listed), 1)


def test_a_check_of_an_account_says_about_when_it_may_count_excluded_people(
    fake: _Store, scoped: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add_account(ACCOUNT | {"exclude_users": ["u-x"]})))

    async def _probe(kind: str, config: dict[str, Any], credential: str, **_: Any) -> Any:
        return source_probes.Probe(documents=12, users=9_000, users_estimated=True)

    monkeypatch.setattr(source_probes, "probe", _probe)
    check = KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="calls")
    checked = asyncio.run(app.handle_knowledge_source_check(check))
    assert (checked.users, checked.users_estimated) == (9_000, True)
    assert checked.summary.startswith("reads the meetings of about 9000 people;")

    async def _over(kind: str, config: dict[str, Any], credential: str, **_: Any) -> Any:
        return source_probes.Probe(documents=0, over_bound=10)

    monkeypatch.setattr(source_probes, "probe", _over)
    checked = asyncio.run(app.handle_knowledge_source_check(check))
    assert not checked.reachable and "more than 10 active users" in checked.summary


def test_an_update_never_changes_who_reads_a_recording_source_s_copies(
    fake: _Store, scoped: dict[str, Any]
) -> None:
    from server.knowledge.domain import recording_scope

    asyncio.run(app.handle_knowledge_source_add(_add_account()))
    attendees = ACCOUNT | {"audience": "participants", "participants_notified": True}
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_update(_update_calls(config=attendees)))
    detail = refused.value.to_detail()
    assert detail["reason"] == "audience_change"
    assert detail["message"] == recording_scope.AUDIENCE_CHANGE_TEXT
    assert fake.rows[(ORG, NS, "calls")].config == ACCOUNT


def test_an_account_or_an_audience_waits_for_the_fleet_that_reads_it(
    fake: _Store, scoped: dict[str, Any], account_store: Any
) -> None:
    from server.knowledge.app import source_gates
    from server.knowledge.domain import recording_scope

    gate = recording_scope.RECORDING_AUDIENCE_MIGRATION
    attendees = BY_SCOPE | {"audience": "participants", "audience_groups": ["team@example.com"]}
    for config in (ACCOUNT, attendees, BY_SCOPE | {"audience": "participants"}):
        assert source_gates.gate_of("recording", [], {}, config) == gate
    scoped["ready"] = False
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add_account()))
    assert refused.value.to_detail()["retry_after_s"] == 30
    assert scoped["asked"] == [gate] and account_store.requests == []
    assert (ORG, NS, "calls") not in fake.rows


def test_inspect_reads_the_sources_state_sequentially(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when inspect reads the sync state of a source whose details the caller is
    shown from a replica behind the pass records it reads sequentially, so it may show a
    turn's pass beside the listing as it was before that turn."""
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.states["design-decks"] = {"state_value": "", "detail": json.dumps({"status": "ok"})}
    read, seen = fake.read_states, []

    async def read_states(*args: Any, **kw: Any) -> dict[str, Any]:
        seen.append(sequential_reads_active())
        return await read(*args, **kw)

    monkeypatch.setattr(fake, "read_states", read_states)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    assert asyncio.run(app.handle_knowledge_source_inspect(body)).sync.status == "ok"
    assert seen == [True]


@pytest.mark.parametrize("narrowed", [True, False])
def test_a_platform_admin_s_read_narrowed_to_an_audience_shows_no_mirrored_progress(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, narrowed: bool
) -> None:
    """Fails when a platform admin's list or inspect narrowed to an audience shows a
    mirrored source's listing read off its mirror, or reads the mirror at all, or when
    the same admin's read for itself does not show it."""
    from server.knowledge.app import mirrors, source_passes
    from server.knowledge.domain import source_passes as passes

    asyncio.run(app.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=domain.MIRRORED_ACCESS)
    read: list[str] = []

    async def live_mirror(org: str, ns: str) -> str:
        return "mirror-of-the-namespace"

    async def mirror_states(org: str, ns: str, ids: dict[str, str]) -> dict[str, Any]:
        read.append(ns)
        listing = passes.ListingProgress("2026-03-01T10:00:00+00:00", base_done=40)
        return {sid: {"detail": json.dumps({passes.LISTING: listing.stored()})} for sid in ids}

    async def nothing_recorded(migration: int) -> bool:
        return False

    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(source_passes.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(source_passes.source_store, "read_states", mirror_states)
    monkeypatch.setattr(source_passes.instances, "fleet_at_cached", nothing_recorded)
    monkeypatch.setattr(authz, "is_platform_admin", lambda _auth: True)
    _retirement_reads(monkeypatch)  # inspect reads a mirrored source's retirements too
    listed = KnowledgeSourceListInput(org=ORG, namespace=NS)
    inspected = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    with _narrowed() if narrowed else contextlib.nullcontext():
        entry = asyncio.run(app.handle_knowledge_source_list(listed)).sources[0]
        seen = asyncio.run(app.handle_knowledge_source_inspect(inspected))
    for progress in (entry.progress, seen.progress):
        assert progress is not None
        if not narrowed:
            assert (progress.scope, progress.documents_done) == ("all", 40)
            continue
        assert progress.scope == "admitted"
        figures = progress.model_dump(exclude={"engine", "scope"})
        assert set(figures.values()) <= {None, ""}, figures
    assert read == ([] if narrowed else ["mirror-of-the-namespace"] * 2)
