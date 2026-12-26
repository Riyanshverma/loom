"""A write's label from its evidence (`server.memory.app.labels.label_for_write`), with
the run records, label state, reach and item reads faked: which refusal wins, what a
stable op or a closed run-reads gate stores instead, what an unreadable or unverifiable
item does, how the op handlers carry the label to the write and its answer, and the label
of the write `loom import` sends when `loom evaluate memory` reads its export back."""

from __future__ import annotations

import argparse
import asyncio
import itertools
import shlex
from collections.abc import Iterator, Sequence
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, machines, namespace_labels
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import LabelStateUnavailable, NamespaceLabelFacts
from server.cli import evaluate
from server.cli import okf as cli_okf
from server.cli.access import _add_mint_token_parser
from server.core import request_work
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    DerivationPendingError,
    DerivationRequiredError,
    DerivationUnknownError,
    DerivedFromMirrorError,
    LabelTooWideError,
    OverloadedError,
    ValidationError,
)
from server.core.label_scope import ItemRef, TargetGrants
from server.core.principals import personal_name
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerPutInput
from server.knowledge.app import copy_freshness, document_reads
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.api.models_working_memory import WorkingMemoryAppendInput
from server.memory.app import labels, run_reads, write
from server.memory.domain import okf_bundle as okf
from server.memory.domain.labels import Claims, Pair, Refusal, principal_of
from server.memory.domain.run_reads import (
    PARENT,
    PARENT_CHAIN_MAX,
    READ,
    READS_MAX,
    BeginRow,
    RunReads,
)
from server.observability import run_context
from server.operations.base import Role
from server.settings import settings

ORG = "acme"
BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
DELEGATED = principal_of(Claims("p1@example.com", token_id="jti-d", act="sa:x"))
# A bot acting for an end user, whose `@me` is the user's personal collection.
FOR_USER = principal_of(Claims("user:u1", token_id="jti-u", act="sa:x"))
USER_AUTH = AuthInfo(
    subject="user:u1", org=ORG, namespaces=("*",), roles=(), is_service_account=False
)
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
STABLE = SimpleNamespace(name="memory.set", maturity="stable", input_model=MemorySetInput)
EXPERIMENTAL = SimpleNamespace(
    name="knowledge.upsert", maturity="experimental", input_model=KnowledgeUpsertInput
)
WM_APPEND = SimpleNamespace(
    name="working_memory.append", maturity="experimental", input_model=WorkingMemoryAppendInput
)
INGEST = SimpleNamespace(
    name="knowledge.source.worker.put",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerPutInput,
)
MIRROR = "acl-0123456789abcdef01234567"
# The real reads of the grant facts and of a cited document's head, kept before the fixture
# replaces them.
TARGET_GRANTS = namespace_labels.target_grants
READABLE_HEADS = document_reads.readable_heads
# The real walk of a run's chain, kept before the fixture replaces it.
LABEL_READS = run_reads.label_reads


def _reads(*names: str, key: str = "k", truncated: bool = False) -> RunReads:
    return RunReads(
        run_key=key,
        begin=None,
        entries=frozenset(f"{n}#0" for n in names),
        audiences=frozenset({""}),
        chain=(key,),
        recorded=bool(names),
        incomplete=False,
        truncated=truncated,
    )


class World:
    """The records and state a label reads, each a dict a test fills."""

    def __init__(self) -> None:
        self.records: dict[str, RunReads] = {}
        self.begins: dict[str, BeginRow] = {}
        self.reach: dict[str, bool | None] = {}
        self.memory: dict[tuple[str, str], Any] = {}
        self.documents: dict[tuple[str, str], Any] = {}
        self.everyone: set[str] = set()
        self.org_readable: set[str] = set()
        self.default_label: set[str] = set()
        # The default label of each namespace, which a read of it records beside it.
        self.labelled: dict[str, tuple[str, ...]] = {}
        self.read_keys: list[str] = []
        # The names of each read of the label state's incarnations.
        self.state_reads: list[list[str]] = []
        self.item_reads: list[tuple[str, str, tuple[str, ...]]] = []
        self.reach_asked: list[str] = []
        self.counted: list[tuple[str, ...]] = []
        self.fail_records = self.fail_state = self.fail_items = False
        self.companions: set[tuple[str, str]] = set()
        self.gate: run_reads.Gate = "open"
        # Whether every live build stores labels, and applies removals.
        self.labels_ready = self.removals_ready = True
        # The targets whose settings label people's writes.
        self.person_writes: set[str] = set()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()
    run_reads._families.clear()

    async def label_reads(
        org: str, key: str, *, chain: bool = True, extra_keys: Sequence[str] = ()
    ) -> RunReads:
        w.read_keys.append(key)
        if w.fail_records:
            raise run_reads.RunReadsUnavailable("down")
        return w.records.get(key, _reads(key=key))

    async def begin_of(org: str, key: str) -> BeginRow | None:
        return w.begins.get(key) if org == ORG else None

    async def facts(org: str, names: Any) -> dict[str, Any]:
        w.state_reads.append(list(names))
        if w.fail_state:
            raise LabelStateUnavailable()
        return {n: NamespaceLabelFacts(default_label=tuple(w.labelled.get(n, ()))) for n in names}

    async def default_label(org: str, namespace: str) -> frozenset[str]:
        if w.fail_state:
            raise LabelStateUnavailable()
        return frozenset(w.default_label)

    async def label_person_writes(org: str, namespace: str) -> bool:
        return namespace in w.person_writes

    async def target_grants(org: str, target: str, names: Any) -> TargetGrants:
        if w.fail_state:
            raise LabelStateUnavailable()
        asked = set(names)
        return TargetGrants(
            target=target,
            default_label=frozenset(w.default_label),
            granted_everyone=frozenset(asked & (w.everyone | w.org_readable)),
            org_readable=frozenset(asked & w.org_readable),
        )

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        w.reach_asked.append(namespace)
        return w.reach.get(namespace, True)

    async def label_heads_by_keys(identity: Any, keys: list[str], **_: Any) -> list[Any]:
        w.item_reads.append(("memory", identity.namespace, tuple(keys)))
        if w.fail_items:
            raise TimeoutError("down")
        return [
            w.memory[(identity.namespace, k)] for k in keys if (identity.namespace, k) in w.memory
        ]

    async def readable_heads(org: str, namespace: str, uris: list[str]) -> list[Any]:
        w.item_reads.append(("knowledge", namespace, tuple(uris)))
        return [w.documents[(namespace, u)] for u in uris if (namespace, u) in w.documents]

    async def companion_of(org: str, parent: str, child: str) -> bool:
        return (parent, child) in w.companions

    async def gate() -> run_reads.Gate:
        return w.gate

    monkeypatch.setattr(run_reads, "gate", gate)
    monkeypatch.setattr(run_reads, "label_reads", label_reads)
    monkeypatch.setattr(run_reads, "companion_of", companion_of)
    monkeypatch.setattr(run_reads, "_reads", lambda: SimpleNamespace(begin_of=begin_of))
    monkeypatch.setattr(labels.namespace_labels, "facts", facts)
    monkeypatch.setattr(labels.namespace_labels, "default_label", default_label)
    monkeypatch.setattr(labels.namespace_labels, "label_person_writes", label_person_writes)
    monkeypatch.setattr(labels.namespace_labels, "target_grants", target_grants)

    async def labels_ready() -> bool:
        return w.labels_ready

    async def removals_ready() -> bool:
        return w.removals_ready

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(labels.namespace_labels, "label_writes_ready", labels_ready)
    monkeypatch.setattr(labels.namespace_labels, "removals_ready", removals_ready)
    monkeypatch.setattr(memory_repo, "label_heads_by_keys", label_heads_by_keys)
    monkeypatch.setattr(document_reads, "readable_heads", readable_heads)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(
        labels.metrics, "count_write_derivation_missing", lambda op: w.counted.append((op,))
    )
    monkeypatch.setattr(
        labels.metrics,
        "count_write_label_declared_empty",
        lambda op, declaration: w.counted.append((op, declaration)),
    )
    yield w
    run_reads._families.clear()


def _ctx(
    p: Any = BOT,
    op: Any = STABLE,
    audience: str = "",
    auth: AuthInfo | None = None,
    *,
    dry_run: bool = False,
) -> labels.WriteContext:
    return labels.WriteContext(ORG, "c", op, auth, p, audience, dry_run)


async def _label(
    p: Any = BOT,
    op: Any = STABLE,
    *,
    refs: tuple[str, ...] = (),
    run: str = "",
    names: tuple[str, ...] | None = None,
    audience: str = "",
    auth: AuthInfo | None = None,
) -> Any:
    declared = labels.Declared(tuple(labels.parse_ref(r) for r in refs), run, names)
    return await labels.label_for_write(_ctx(p, op, audience, auth), declared)


def _row(
    namespace: str, entries: tuple[str, ...] = (), removed: tuple[str, ...] = ()
) -> dict[str, Any]:
    return {"namespace": namespace, "input_namespaces": entries, "reach_removed": removed}


async def test_an_unreadable_run_record_is_derivation_pending(world: World) -> None:
    world.fail_records = True
    with pytest.raises(DerivationPendingError) as e:
        await _label()
    assert (e.value.extra["retry_after_s"], e.value.extra["reason"]) == (5, "derivation_pending")
    assert e.value.status_code == 503 and e.value.headers() == {"Retry-After": "5"}


async def test_unreadable_label_state_is_derivation_pending(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("r1")
    world.fail_state = True
    with pytest.raises(DerivationPendingError):
        await _label()


async def test_an_unread_grant_is_derivation_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str, names: Any, **_: Any) -> Any:
        raise TimeoutError("down")

    monkeypatch.setattr(labels.namespace_labels, "target_grants", TARGET_GRANTS)
    monkeypatch.setattr(labels.namespace_labels, "_grant_primitives", down)
    world.records["tok:jti-x::"] = _reads("col-a")
    with pytest.raises(DerivationPendingError) as e:
        await _label()
    assert isinstance(e.value.__cause__.__cause__, TimeoutError)


async def test_an_unread_personal_collection_owner_is_derivation_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import own_namespace, personal_namespace

    async def down(*_: Any) -> str:
        raise TimeoutError("down")

    monkeypatch.setattr(personal_namespace, "namespace_owner", down)
    monkeypatch.setattr(own_namespace, "person_behind", lambda auth: "p1@example.com")
    personal = personal_name(ORG, "user:p1")
    world.memory[(personal, "k")] = _row(personal)
    with pytest.raises(DerivationPendingError) as e:
        await _label(PERSON, refs=(f"memory:{personal}/k",))
    assert isinstance(e.value.__cause__.__cause__, TimeoutError)


async def test_an_unread_item_is_derivation_pending(world: World) -> None:
    world.fail_items = True
    with pytest.raises(DerivationPendingError) as e:
        await _label(refs=("memory:r1/k",))
    assert isinstance(e.value.__cause__.__cause__, TimeoutError)


@pytest.mark.parametrize(
    ("held", "uri"),
    [
        pytest.param(
            copy_freshness.Withheld(unread=frozenset({"docs"})),
            "source-doc:0123456789abcdef/a.md",
            id="copy stamps unread",
        ),
        pytest.param(
            copy_freshness.Withheld(tagged=frozenset({("docs", "source:wiki")})),
            "a.md",
            id="tags unread",
        ),
    ],
)
async def test_a_cited_document_whose_withholding_is_unread_is_derivation_pending(
    world: World, monkeypatch: pytest.MonkeyPatch, held: Any, uri: str
) -> None:
    """Fails when a document address left out because what the namespace withholds could
    not be read is answered as a missing document: the write would be stored without the
    document's namespace in its label."""

    async def withheld_for(org: str, pairs: Any, **_: Any) -> Any:
        return held

    async def tags_down(*_: Any, **__: Any) -> Any:
        raise TimeoutError("down")

    stored: list[Any] = []

    async def write_once(input: Any, **_: Any) -> Any:
        stored.append(input)
        return MemorySetOutput(version=1)

    monkeypatch.setattr(document_reads, "readable_heads", READABLE_HEADS)
    monkeypatch.setattr(copy_freshness, "withheld_for", withheld_for)
    monkeypatch.setattr(copy_freshness.documents, "tags_of", tags_down)
    monkeypatch.setattr(write, "_handle_memory_set", write_once)
    monkeypatch.setattr(
        labels.WriteContext, "current", classmethod(lambda cls, org, target, op, **_: _ctx())
    )
    body = MemorySetInput(
        org=ORG,
        namespace="c",
        agent="a",
        memory_key="k",
        value="v",
        derived_from=[f"knowledge:docs/{uri}"],
    )
    with pytest.raises(DerivationPendingError) as e:
        await write.handle_memory_set_op(body)
    assert isinstance(e.value.__cause__.__cause__, copy_freshness.StampsUnread)
    assert e.value.status_code == 503 and stored == []


async def test_the_label_state_is_read_once_for_declared_namespaces_and_items(
    world: World,
) -> None:
    """Fails when the declared namespaces, the unread ones and the items' targets each read
    their incarnations apart: one statement for all of them, and one more only for the
    namespace a default label names."""
    world.reach["r9"] = False
    world.labelled["r1"] = ("hr",)
    world.memory[("r2", "k")] = _row("r2")
    got = await _label(refs=("memory:r2/k",), names=("r1", "r9"))
    assert got.entries == ("hr#0", "r1#0", "r2#0", "r9#0")
    assert world.state_reads == [["r1", "r2", "r9"], ["hr"]]


@pytest.mark.parametrize("op", [STABLE, EXPERIMENTAL], ids=["stable", "experimental"])
async def test_an_undeclared_bot_write_that_read_nothing_is_refused_on_every_op(
    world: World, op: Any
) -> None:
    """Fails when a bot's write that declares nothing after reading nothing is stored, or
    its refusal goes uncounted or leaves the writer off the call's ledger row."""
    bag = request_work.RequestWork()
    with request_work.bind(bag), pytest.raises(DerivationRequiredError) as e:
        await _label(op=op)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.DERIVATION_REQUIRED_TEXT.format(fields="derived_from, derived_from_run"),
        "reason": "derivation_required",
        "namespaces": [],
    }
    assert e.value.mcp_message == labels.DERIVATION_REQUIRED_MCP_TEXT
    assert world.counted == [(op.name,)]
    assert (bag.writer_rule, bag.writer_kind) == ("bot", "service_account")


async def test_an_undeclared_dry_run_is_refused_uncounted(world: World) -> None:
    """Fails when a dry run's refusal counts as a refused write: a dry run stores nothing,
    and `loom memory import` sends one before each write."""
    bag = request_work.RequestWork()
    with request_work.bind(bag), pytest.raises(DerivationRequiredError):
        await labels.label_for_write(_ctx(dry_run=True), labels.Declared())
    assert world.counted == []
    assert (bag.writer_rule, bag.writer_kind) == ("bot", "service_account")


@pytest.mark.parametrize("op", [STABLE, EXPERIMENTAL], ids=["stable", "experimental"])
async def test_labels_empty_after_a_read_is_refused_on_every_op(world: World, op: Any) -> None:
    world.records["tok:jti-x::"] = _reads("r1")
    with pytest.raises(DerivationRequiredError) as e:
        await _label(op=op, names=())
    assert e.value.to_detail()["namespaces"] == ["r1"]
    assert e.value.mcp_message == labels.DERIVATION_REQUIRED_READ_MCP_TEXT.format(names="r1")
    assert world.counted == []


@pytest.mark.parametrize("gate", ["closed", "lost", "unknown"])
async def test_an_undeclared_write_is_refused_whatever_the_run_reads_gate(
    world: World, gate: run_reads.Gate
) -> None:
    """A replica that records no run's reads leaves nothing to prove a read either way, so
    the write declares what it derives from."""
    world.gate = gate
    with pytest.raises(DerivationRequiredError):
        await _label(op=EXPERIMENTAL)


async def test_a_working_memory_refusal_names_only_the_fields_the_op_takes(
    world: World,
) -> None:
    with pytest.raises(DerivationRequiredError) as e:
        await _label(op=WM_APPEND)
    said = e.value.to_detail()["message"]
    assert said == labels.DERIVATION_REQUIRED_TEXT.format(fields="derived_from_run")
    world.records["tok:jti-x::"] = _reads("r1")
    with pytest.raises(DerivationRequiredError) as e:
        await _label(op=WM_APPEND, names=())
    assert e.value.to_detail()["message"] == labels.DERIVATION_REQUIRED_READ_TEXT.format(
        names="r1", fields="derived_from_run"
    )


async def test_a_label_naming_a_namespace_waits_for_every_build_to_store_it(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("r1", "c")
    world.labels_ready = False
    with pytest.raises(OverloadedError) as e:
        await _label()
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("rollout_incomplete", 30)
    assert e.value.to_detail()["message"] == machines.ROLLOUT_INCOMPLETE
    world.labels_ready = True
    got = await _label()
    assert got.entries == ("r1#0",)


async def test_a_removal_waits_for_every_build_to_apply_removals(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("c", "e1")
    world.everyone = {"e1"}
    world.removals_ready = False
    with pytest.raises(OverloadedError) as e:
        await _label(op=EXPERIMENTAL)
    assert e.value.extra["reason"] == "rollout_incomplete"
    world.records["tok:jti-x::"] = _reads("c")
    assert (await _label(op=EXPERIMENTAL)).reach_removed == ()


# The script CI runs `loom evaluate memory` from, and the namespace a run of it exports and
# the one it reads the export back into (`evaluate.Run.copy`).
EVALUATION_SCRIPT = (
    Path(__file__).resolve().parents[2] / "examples" / "run_coding_agent_memory_comparison.sh"
)
EXPORTED = "evaluate-0123abcd"
READ_BACK = f"{EXPORTED}-copy"


def _evaluation_token(*more: str) -> AuthInfo:
    """The token CI runs `loom evaluate memory` with, as `loom mint-token` reads the
    script's words and `more` after them."""
    (line,) = [w for w in EVALUATION_SCRIPT.read_text().splitlines() if " mint-token " in w]
    words = shlex.split(line.partition("$(")[2].rpartition(")")[0])
    parser = argparse.ArgumentParser()
    _add_mint_token_parser(parser.add_subparsers())
    args = parser.parse_args([*words[words.index("mint-token") :], *more])
    return AuthInfo(
        subject=args.subject,
        org=ORG,
        namespaces=tuple(args.namespaces),
        roles=tuple(args.roles),
        is_service_account=args.service_account,
        token_id="jti-evaluate",
    )


def _read_back() -> MemorySetInput:
    """The memory.set `loom import` sends into `READ_BACK` from a bundle of the
    walkthrough's decision in `EXPORTED`, as the export writes it."""
    entry = {
        "org": ORG,
        "namespace": EXPORTED,
        "agent": "agent-a",
        "memory_key": evaluate.KEY,
        "memory_type": "semantic",
        "value": evaluate.NOW,
        "pinned": True,
        "files": [evaluate.FILE],
    }
    exported = okf.memory_to_concept(entry)
    (concept,) = cli_okf._walk_bundle({exported.path: okf.serialize_concept(exported)})
    parser = argparse.ArgumentParser()
    cli_okf.register_okf_cli(parser.add_subparsers())
    args = parser.parse_args(["import", "bundle", "--org", ORG, "--namespace", READ_BACK])
    return MemorySetInput.model_validate(cli_okf._concept_payload(concept, ORG, args))


async def _set_label(auth: AuthInfo, body: MemorySetInput) -> Any:
    """The label memory.set computes for `body` in a request made with `auth`."""

    async def bound() -> Any:
        set_current_auth(auth)
        return await write._write_label(body, "memory.set")

    # A task of its own: the request's auth stays out of the test's context.
    return await asyncio.create_task(bound())


async def test_the_evaluation_reads_its_export_back_under_the_token_ci_mints(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the write `loom import` sends to read the walkthrough's export back is
    refused under the token CI runs `loom evaluate memory` with. That token has read the
    exported namespace by then; a person's write reads no run record and is labelled from
    what it declares, and the import declares nothing."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    world.records["tok:jti-evaluate::"] = _reads(EXPORTED, READ_BACK)
    body = _read_back()
    assert (body.namespace, body.pinned, body.labels, body.derived_from) == (
        READ_BACK,
        True,
        None,
        None,
    )
    label = await _set_label(_evaluation_token(), body)
    assert (label.writer_rule, label.checked, label.entries) == ("person", True, ())
    assert world.read_keys == []


async def test_a_standard_tokens_copy_of_a_namespace_it_read_carries_its_label(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bot's write into one namespace after its token read another is stored
    without the label of what the token read. `loom mint-token` without `--user-token`
    mints a bot's token."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    world.records["tok:jti-evaluate::"] = _reads(EXPORTED, READ_BACK)
    label = await _set_label(_evaluation_token("--service-account"), _read_back())
    assert (label.writer_rule, label.entries) == ("bot", (f"{EXPORTED}#0",))


async def test_every_other_refusal_comes_before_the_fleet_gate(world: World) -> None:
    world.labels_ready = world.removals_ready = False
    world.records["tok:jti-x::"] = _reads("r1", MIRROR)
    with pytest.raises(DerivedFromMirrorError) as mirror:
        await _label()
    assert mirror.value.extra["namespaces"] == [MIRROR]
    world.records["tok:jti-x::"] = _reads(*(f"r{i:02}" for i in range(20)))
    with pytest.raises(LabelTooWideError) as wide:
        await _label()
    assert (wide.value.extra["cause"], wide.value.extra["limit"]) == ("width", 16)
    assert len(wide.value.extra["namespaces"]) == 20
    with pytest.raises(DerivationUnknownError):
        await _label(run="never-begun")


async def test_a_label_holds_as_many_namespaces_as_the_setting_allows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a label is held to another width than `write_label_max_namespaces`."""
    monkeypatch.setattr(settings, "write_label_max_namespaces", 3)
    world.records["tok:jti-x::"] = _reads("r1", "r2", "r3")
    assert (await _label()).entries == ("r1#0", "r2#0", "r3#0")
    world.records["tok:jti-x::"] = _reads("r1", "r2", "r3", "r4")
    with pytest.raises(LabelTooWideError) as e:
        await _label()
    assert (e.value.extra["cause"], e.value.extra["limit"]) == ("width", 3)
    assert e.value.extra["namespaces"] == ["r1", "r2", "r3", "r4"]


@pytest.mark.parametrize("reason", ["derivation_required", "derivation_pending"])
def test_a_derivation_refusal_is_never_answered_as_a_label_too_wide(reason: Any) -> None:
    """Fails when a path that answers the rules' refusals by `_refused` alone (a copy's)
    would answer a derivation refusal 422 `label_too_wide`, with a width message."""
    with pytest.raises(AssertionError):
        labels._refused(Refusal(reason, ("r1",)), 3)
    wide = labels._refused(Refusal("label_too_wide", ("r1", "r2"), cause="width"), 1)
    assert isinstance(wide, LabelTooWideError) and wide.extra["limit"] == 1


async def test_a_refusal_names_at_most_as_many_namespaces_as_a_label_may(world: World) -> None:
    world.records["tok:jti-x::"] = _reads(*(f"r{i:03}" for i in range(100)))
    with pytest.raises(LabelTooWideError) as e:
        await _label()
    detail = e.value.to_detail()
    assert detail["namespaces"] == [f"r{i:03}" for i in range(64)]
    assert detail["message"].startswith("This write's label names 100 namespaces")
    assert detail["message"].endswith(", r063 and 36 more.")


async def test_removed_namespaces_leave_an_empty_label(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("c", "e1", "k")
    world.everyone, world.default_label = {"e1"}, {"k"}
    got = await _label(op=EXPERIMENTAL)
    assert got.checked and got.entries == ()
    assert got.reach_removed == ("e1#0:everyone", "k#0:default_label")
    # The target's default label comes from the org's cached settings: no incarnation read.
    assert world.state_reads == []


@pytest.mark.parametrize(
    "declared",
    [
        pytest.param({"names": ("c~derived",)}, id="labels"),
        pytest.param({"refs": ("memory:c~derived/k",)}, id="memory item"),
        pytest.param({"refs": ("knowledge:c~derived/a.md",)}, id="knowledge item"),
    ],
)
async def test_a_shadow_name_is_refused_before_any_read(
    world: World, declared: dict[str, Any]
) -> None:
    for held in (None, _row("c~derived")):
        world.memory[("c~derived", "k")] = held
        with pytest.raises(ValidationError) as e:
            await _label(**declared)
        assert e.value.to_detail() == {
            "code": "VALIDATION_FAILED",
            "message": labels.LABEL_SHADOW_TEXT,
            "reason": "label_shadow",
        }
    assert world.reach_asked == [] and world.read_keys == []


async def test_an_item_named_by_a_person_entry_is_refused_before_any_read(
    world: World,
) -> None:
    # A person entry in a bot's `labels` names a reader (`test_labels_writer_rules`).
    with pytest.raises(ValidationError) as e:
        await _label(refs=("memory:user:p2/k",))
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.LABEL_PERSON_TEXT,
        "reason": "label_person",
    }
    assert world.reach_asked == [] and world.read_keys == []


async def test_an_item_named_twice_is_read_once(world: World) -> None:
    body = MemorySetInput(
        org=ORG,
        namespace="c",
        agent="a",
        memory_key="k",
        value="v",
        derived_from=["memory:c/k1", "memory:c/k1"],
    )
    declared = labels.Declared.of(body, [labels.parse_ref(r) for r in body.derived_from or ()])
    assert declared.derived_from == (labels.EvidenceRef("memory", "c", "k1"),)
    await labels.label_for_write(_ctx(), declared)
    assert world.reach_asked == ["c"]


async def test_derived_from_complete_is_refused_from_an_unregistered_writer(world: World) -> None:
    declared = labels.Declared((), "", (), complete=True)
    with pytest.raises(ValidationError) as e:
        await labels.label_for_write(_ctx(), declared)
    assert e.value.extra == {"reason": "declares_derivation_required"}


async def test_the_items_of_one_namespace_are_read_together(world: World) -> None:
    world.memory[("r1", "k1")] = _row("r1")
    refs = ("memory:r1/k1", "knowledge:r1/a.md", "memory:r1/k2", "memory:r2/k")
    await _label(refs=refs)
    assert sorted(world.item_reads) == [
        ("knowledge", "r1", ("a.md",)),
        ("memory", "r1", ("k1", "k2")),
        ("memory", "r2", ("k",)),
    ]


async def test_an_unreadable_item_answers_as_a_missing_one(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("c")
    world.reach["r1"] = False
    world.memory[("r1", "k")] = _row("r1")
    unreadable = await _label(refs=("memory:r1/k",))
    world.reach["r1"] = True
    world.memory.pop(("r1", "k"))
    missing = await _label(refs=("memory:r1/k",))
    assert unreadable == missing and unreadable.entries == ()


async def test_a_readable_item_adds_its_namespace_label_and_removals(world: World) -> None:
    world.memory[("r1", "k")] = _row("r1", ("r2#0",), ("r3#4:everyone",))
    world.documents[("c", "a.md")] = _row("c")
    got = await _label(refs=("memory:r1/k", "knowledge:c/a.md"))
    assert got.entries == ("r1#0", "r2#0", "r3#4")


async def test_an_unverifiable_item_reach_is_derivation_pending(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.reach["r1"] = None
    stored: list[Any] = []
    outcomes: list[str] = []

    async def write_once(input: Any, **_: Any) -> Any:
        stored.append(input)
        return MemorySetOutput(version=1)

    monkeypatch.setattr(write, "_handle_memory_set", write_once)
    monkeypatch.setattr(write, "count_write", outcomes.append)
    monkeypatch.setattr(
        labels.WriteContext, "current", classmethod(lambda cls, org, target, op, **_: _ctx())
    )
    body = MemorySetInput(
        org=ORG, namespace="c", agent="a", memory_key="k", value="v", derived_from=["memory:r1/k"]
    )
    with pytest.raises(DerivationPendingError) as e:
        await write.handle_memory_set_op(body)
    assert e.value.extra["retry_after_s"] == 5 and stored == []
    # Counted as the write's own failures are.
    assert outcomes == ["error"]


async def test_a_bots_own_session_run_without_begin_row_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s1")
    world.records["run:s1"] = _reads("c", key="run:s1")
    got, present = await labels._run_reads(_ctx(), BOT, person_reads=False)
    assert present and got.entries == frozenset({"c#0"}) and world.read_keys == ["run:s1"]
    monkeypatch.setattr(run_context, "claimed_run", lambda: "other")
    got, present = await labels._run_reads(_ctx(), BOT, person_reads=False)
    assert got.recorded is False and not present


async def test_a_run_of_another_family_labels_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "y0")
    world.begins["run:y0"] = BeginRow("sa:y", naive_utc_now())
    world.records["run:y0"] = _reads("r1", key="run:y0")
    assert (await labels._run_reads(_ctx(), BOT, person_reads=False))[0].recorded is False
    world.begins["run:y0"] = BeginRow("sa:x", naive_utc_now())
    run_reads._families.clear()
    got, _ = await labels._run_reads(_ctx(), BOT, person_reads=False)
    assert got.entries == frozenset({"r1#0"})


@pytest.mark.parametrize(
    ("begin", "family"),
    [
        pytest.param(None, "sa:x", id="no begin row"),
        pytest.param(timedelta(days=31), "sa:x", id="past retention"),
        pytest.param(timedelta(0), "sa:y", id="another writer"),
    ],
)
async def test_a_run_the_writer_may_not_cite_is_unknown(
    world: World, begin: timedelta | None, family: str
) -> None:
    if begin is not None:
        world.begins["run:y0"] = BeginRow(family, naive_utc_now() - begin)
    with pytest.raises(DerivationUnknownError) as e:
        await run_reads.cited(ORG, "y0", BOT)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": run_reads.DERIVATION_UNKNOWN_TEXT,
        "reason": "derivation_unknown",
        "namespaces": [],
    }


async def test_a_run_of_another_org_is_unknown(world: World) -> None:
    world.begins["run:y0"] = BeginRow("sa:x", naive_utc_now())
    with pytest.raises(DerivationUnknownError):
        await run_reads.cited("other-org", "y0", BOT)


async def test_a_companion_writer_cites_the_bots_run(world: World) -> None:
    world.begins["run:y0"] = BeginRow("sa:y", naive_utc_now())
    world.records["run:y0"] = _reads("r1", key="run:y0")
    world.companions.add(("sa:y", "sa:x"))
    got = await run_reads.cited(ORG, "y0", BOT)
    assert got.entries == frozenset({"r1#0"})


async def test_a_person_citing_another_persons_run_is_unknown(world: World) -> None:
    world.begins["run:q0"] = BeginRow("p2@example.com", naive_utc_now())
    with pytest.raises(DerivationUnknownError):
        await _label(PERSON, run="q0")


@pytest.mark.parametrize("op", [STABLE, EXPERIMENTAL], ids=["stable", "experimental"])
async def test_a_companions_cited_run_that_read_nothing_is_unknown(world: World, op: Any) -> None:
    """Fails when a companion writer's citation of its bot's run that recorded no read is
    stored as content from outside Loom, on a stable op too, instead of refused as a run
    the writer may not cite, in the body every other such run answers."""
    world.begins["run:y0"] = BeginRow("sa:y", naive_utc_now())
    world.companions.add(("sa:y", "sa:x"))
    with pytest.raises(DerivationUnknownError) as e:
        await _label(op=op, run="y0")
    with pytest.raises(DerivationUnknownError) as never_begun:
        await _label(op=op, run="never-begun")
    assert e.value.to_detail() == never_begun.value.to_detail()
    assert e.value.to_detail()["reason"] == "derivation_unknown"
    world.records["run:y0"] = _reads("r1", key="run:y0")
    got = await run_reads.cited(ORG, "y0", BOT)
    assert (got.entries, got.begin) == (frozenset({"r1#0"}), world.begins["run:y0"])
    label = await _label(op=op, run="y0")
    assert (label.entries, label.derived_from_run, label.declaration) == (("r1#0",), "y0", "")


def _walked(
    monkeypatch: pytest.MonkeyPatch, world: World, levels: dict[str, list[dict[str, Any]]]
) -> None:
    """Read each run's record through the real chain walk, from `levels`: the rows of each
    run key."""

    async def begin_of(org: str, key: str) -> BeginRow | None:
        return world.begins.get(key) if org == ORG else None

    async def read_level(org: str, keys: list[str], limit: int, since: Any) -> list[dict[str, Any]]:
        return [{"run_key": k, **r} for k in keys for r in levels.get(k, [])][:limit]

    monkeypatch.setattr(run_reads, "label_reads", LABEL_READS)
    monkeypatch.setattr(
        run_reads, "_reads", lambda: SimpleNamespace(begin_of=begin_of, read_level=read_level)
    )


def _level_row(kind: str, namespace: str) -> dict[str, Any]:
    return {"kind": kind, "namespace": namespace, "incarnation": 0, "audience": ""}


async def test_a_companions_cited_run_whose_parent_read_is_admitted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a companion's run that read nothing itself is refused although a run it
    continues read: the citation takes the chain's reads."""
    world.begins["run:y0"] = BeginRow("sa:y", naive_utc_now())
    world.companions.add(("sa:y", "sa:x"))
    _walked(
        monkeypatch,
        world,
        {"run:y0": [_level_row(PARENT, "run:y1")], "run:y1": [_level_row(READ, "r1")]},
    )
    got = await run_reads.cited(ORG, "y0", BOT)
    assert (got.entries, got.chain) == (frozenset({"r1#0"}), ("run:y0", "run:y1"))


async def test_a_companions_chain_cut_before_its_reads_is_too_wide(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a companion's chain cut at `PARENT_CHAIN_MAX` runs, whose only read sits
    past the cut, is refused as a run that read nothing instead of as a record too large to
    read."""
    world.begins["run:y0"] = BeginRow("sa:y", naive_utc_now())
    world.companions.add(("sa:y", "sa:x"))
    keys = [f"run:y{i}" for i in range(PARENT_CHAIN_MAX + 1)]
    levels = {k: [_level_row(PARENT, after)] for k, after in itertools.pairwise(keys)}
    levels[keys[-1]] = [_level_row(READ, "r1")]
    _walked(monkeypatch, world, levels)
    got = await run_reads.cited(ORG, "y0", BOT)
    assert (got.entries, got.truncated, len(got.chain)) == (frozenset(), True, PARENT_CHAIN_MAX)
    with pytest.raises(LabelTooWideError) as e:
        await _label(op=EXPERIMENTAL, run="y0")
    assert (e.value.extra["cause"], e.value.extra["limit"]) == ("reads", READS_MAX)


async def test_the_writers_own_cited_run_that_read_nothing_declares_external_content(
    world: World,
) -> None:
    world.begins["run:x0"] = BeginRow("sa:x", naive_utc_now())
    got = await _label(op=EXPERIMENTAL, run="x0")
    assert (got.declaration, got.derived_from_run, got.checked) == ("external", "x0", True)
    assert (got.entries, got.writer_rule) == ((), "bot")


async def test_a_delegated_write_reads_the_token_run_of_its_delegator(world: World) -> None:
    world.records["tok:jti-d:p1@example.com:user:p2"] = _reads("c")
    await _label(DELEGATED, audience="user:p2")
    assert world.read_keys == ["tok:jti-d:p1@example.com:user:p2"]
    world.read_keys.clear()
    with pytest.raises(DerivationRequiredError):
        await _label(BOT)
    assert world.read_keys == ["tok:jti-x::"]


async def test_a_person_reads_no_run_and_is_never_refused_for_no_declaration(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "p0")
    got = await _label(PERSON, op=EXPERIMENTAL)
    assert got.checked and got.entries == () and world.read_keys == []


def test_audit_fields_carry_the_label_and_the_sent_references() -> None:
    label = labels.LabelSet(
        (), (), "bot", "service_account", declaration="external", derived_from=("memory:r1/k",)
    )
    assert labels.audit_fields(label) == {
        "writer_rule": "bot",
        "writer_kind": "service_account",
        "label_checked": True,
        "declaration": "external",
        "derived_from_run": "",
        "derived_from": ["memory:r1/k"],
    }
    assert "derived_from" not in labels.audit_fields(labels.LabelSet((), (), "bot", "minted"))
    assert labels.audit_fields(None) == {}


async def test_the_label_keeps_the_references_the_write_sent(world: World) -> None:
    world.reach["r1"] = False
    refs = ("memory:r1/k", "knowledge:c/a.md")
    got = await _label(refs=refs)
    assert (got.declaration, got.derived_from) == ("external", refs)
    declared = labels.Declared(tuple(labels.parse_ref(r) for r in refs))
    assert (await labels.label_for_write(_ctx(None), declared)).derived_from == refs


def test_a_write_that_stored_no_row_names_no_label_namespace() -> None:
    """A merge, a restatement or a dry run stores no row, so its answer names no namespace
    of the label it computed."""
    label = labels.LabelSet(("r1#0",), (), "bot", "service_account")
    assert labels.reply_fields(label, stored=True)["input_namespaces"] == ["r1"]
    assert labels.reply_fields(label, stored=False)["input_namespaces"] == []


async def _receipt(monkeypatch: pytest.MonkeyPatch, body: MemorySetInput) -> dict[str, Any]:
    """The audit row memory.set's receipt of `body` emits."""
    from server.memory.app import set_commit
    from server.observability import audit

    emitted: list[dict[str, Any]] = []

    async def emit(**row: Any) -> None:
        emitted.append(row)

    monkeypatch.setattr(set_commit.pg, "enabled", lambda: False)
    monkeypatch.setattr(audit, "emit_strict", emit)
    await set_commit._audit_set_receipt(
        body,
        ch=None,
        memory_id="m1",
        content_hash={"content_sha256": "h"},
        source_class="first_party",
        verdict="new",
        actor="sa:x",
        memory_row={},
    )
    (row,) = emitted
    return row


@pytest.mark.parametrize("sent", [[], ["memory:r1/k"]], ids=["no references", "references"])
async def test_the_memory_set_receipt_carries_the_label(
    monkeypatch: pytest.MonkeyPatch, sent: list[str]
) -> None:
    body = MemorySetInput(
        org=ORG, namespace="c", agent="a", memory_key="k", value="v", derived_from=sent or None
    )
    body._label = labels.LabelSet(
        (), (), "bot", "service_account", declaration="external", derived_from=tuple(sent)
    )
    row = await _receipt(monkeypatch, body)
    subject = row["subject"]
    assert row["event_type"] == "memory.set"
    assert (subject["writer_rule"], subject["label_checked"]) == ("bot", True)
    assert (subject["declaration"], subject.get("derived_from")) == ("external", sent or None)
    assert "label_unchecked_reason" not in subject


@pytest.mark.parametrize("op", ["memory.bulk_set", "memory.import"])
async def test_a_bulk_entry_written_alone_is_audited_as_its_call(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when an entry a bulk call wrote alone for its label leaves a `memory.set`
    receipt, an op its writer never called."""
    body = MemorySetInput(org=ORG, namespace="c", agent="a", memory_key="k", value="v")
    body._label = labels.LabelSet((), (), "bot", "service_account", declaration="external")
    body._audited_as = op
    row = await _receipt(monkeypatch, body)
    assert (row["event_type"], row["subject"]["declaration"]) == (op, "external")


def test_a_bulk_write_audits_its_writer_and_each_entry_not_labelled_from_reads() -> None:
    """Fails when the batch's audit row leaves out a stored entry's declaration, cited run
    or cited items, which the same set alone records on its receipt, or repeats for each
    entry what a label computed from the writer's reads alone says."""
    reads = labels.LabelSet((), (), "bot", "service_account")
    external = labels.LabelSet((), (), "bot", "service_account", declaration="external")
    complete = labels.LabelSet((), (), "bot", "service_account", declaration="complete")
    cited = labels.LabelSet((), (), "bot", "service_account", derived_from_run="run-1")
    items = labels.LabelSet((), (), "bot", "service_account", derived_from=("memory:r1/k",))
    got = labels.bulk_audit_fields(
        [
            ("read", reads),
            ("outside", external),
            ("whole", complete),
            ("cited", cited),
            ("items", items),
        ]
    )
    plain = {"label_checked": True, "declaration": "", "derived_from_run": ""}
    assert got == {
        "writer_rule": "bot",
        "writer_kind": "service_account",
        "labels": {
            "outside": {**plain, "declaration": "external"},
            "whole": {**plain, "declaration": "complete"},
            "cited": {**plain, "derived_from_run": "run-1"},
            "items": {**plain, "derived_from": ["memory:r1/k"]},
        },
    }
    only_read = labels.bulk_audit_fields([("read", reads)])
    assert only_read == {"writer_rule": "bot", "writer_kind": "service_account"}
    assert labels.bulk_audit_fields([]) == {}


def test_a_bulk_write_audits_once_what_every_entry_has_alike() -> None:
    """Fails when the batch's audit row repeats for each entry a public client's bot, which
    is the call's, or the namespaces the token run read that every entry's label leaves
    out; or states once a `token_run_excluded` that is not every entry's."""
    bot = {"writer_rule": "bot", "writer_kind": "public_client", "act": "bot-1"}

    def label(excluded: tuple[str, ...], **fields: Any) -> labels.LabelSet:
        return labels.LabelSet(
            (), (), "bot", "public_client", token_run_excluded=excluded, act="bot-1", **fields
        )

    alike = labels.bulk_audit_fields([("a", label(("r1",))), ("b", label(("r1",)))])
    assert alike == {**bot, "token_run_excluded": ["r1"]}
    # A label that carries no `act` leaves the call's bot named once.
    external = labels.LabelSet((), (), "bot", "public_client", declaration="external")
    apart = labels.bulk_audit_fields([("a", label(("r1",))), ("b", label(())), ("c", external)])
    plain = {"label_checked": True, "declaration": "", "derived_from_run": ""}
    assert apart == {
        **bot,
        "labels": {
            "a": {**plain, "token_run_excluded": ["r1"]},
            "c": {**plain, "declaration": "external"},
        },
    }


@pytest.mark.parametrize(
    ("written", "outcome", "rows"),
    [(True, "published", 1), (None, "draft", 1), (False, "unchanged", 0)],
)
async def test_a_stored_upsert_leaves_one_audit_row_with_its_label(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    written: bool | None,
    outcome: str,
    rows: int,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput, KnowledgeUpsertOutput
    from server.knowledge.app import writes

    emitted: list[dict[str, Any]] = []

    async def emit(**row: Any) -> None:
        emitted.append(row)

    async def upsert(input: Any, **_: Any) -> Any:
        return KnowledgeUpsertOutput.model_construct(written=written, outcome=outcome, revision=2)

    async def no_document(*_: Any, **__: Any) -> Any:
        return None

    async def no_pair(*_: Any, **__: Any) -> Pair[Any]:
        return Pair(served=None, hidden=(), live=())

    world.records["tok:jti-x::"] = _reads("c")
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(writes.source_claims, "document_pair", no_pair)
    monkeypatch.setattr(writes.documents_repo, "get_one", no_document)
    monkeypatch.setattr(writes.audit, "emit_unawaited", emit)
    monkeypatch.setattr(writes, "writer_actor", lambda fallback="": "sa:x")
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, op: _ctx(op=EXPERIMENTAL)),
    )
    body = KnowledgeUpsertInput(
        org=ORG,
        namespace="c",
        source_uri="a.md",
        content="text",
        derived_from=[
            {"source_uri": "b.md", "revision": 1},
            {"namespace": "r1", "source_uri": "d.md", "revision": 1},
        ],
        labels=[],
    )
    world.reach["r1"] = False
    out = await writes.handle_knowledge_upsert_op(body)
    assert out.label_checked is True
    assert len(emitted) == rows
    # Counted only when stored.
    assert world.counted == [("knowledge.upsert", "external")] * rows
    if rows:
        assert emitted[0]["event_type"] == "knowledge.upsert"
        assert emitted[0]["subject"] == {
            "source_uri": "a.md",
            "revision": 2,
            "writer_rule": "bot",
            "writer_kind": "service_account",
            "label_checked": True,
            "declaration": "external",
            "derived_from_run": "",
            "derived_from": ["knowledge:c/b.md", "knowledge:r1/d.md"],
            # Stored in the target with no label set: no row label, and none stored.
            "row_labels": [],
        }


async def test_an_upsert_past_the_derived_from_bound_is_refused_before_any_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app import writes
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_derived_from_max", 2)
    monkeypatch.setattr(
        labels.WriteContext, "current", classmethod(lambda cls, org, target, op: _ctx())
    )
    body = KnowledgeUpsertInput(
        org=ORG,
        namespace="c",
        source_uri="a.md",
        content="text",
        derived_from=[{"source_uri": f"{i}.md", "revision": 1} for i in range(3)],
    )
    with pytest.raises(ValidationError) as e:
        await writes.handle_knowledge_upsert_op(body)
    assert e.value.extra == {"reason": "derived_from_limit", "count": 3, "limit": 2}
    assert world.reach_asked == [] and world.read_keys == []


@pytest.mark.parametrize("op", ["memory.set", "memory.pin"])
@pytest.mark.parametrize("noop", [False, True], ids=["stored", "nothing stored"])
async def test_the_registered_memory_handlers_carry_the_label_to_the_write(
    world: World, monkeypatch: pytest.MonkeyPatch, op: str, noop: bool
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    stored: list[Any] = []

    async def write_once(input: Any, **_: Any) -> Any:
        # The write path rebinds its input with model_copy: the label rides it.
        stored.append(input.model_copy(update={"tags": ["t"]}))
        return MemorySetOutput(version=0 if noop else 1, noop=noop)

    monkeypatch.setattr(write, "_handle_memory_set", write_once)
    monkeypatch.setattr(
        labels.WriteContext, "current", classmethod(lambda cls, org, target, name, **_: _ctx())
    )
    body = MemorySetInput(org=ORG, namespace="c", agent="a", memory_key="k", value="v", labels=[])
    out = await OPERATIONS_BY_NAME[op].handler(body)
    assert isinstance(out, MemorySetOutput)
    label = stored[0]._label
    assert (label.writer_rule, label.checked, label.declaration) == ("bot", True, "external")
    assert out.label_checked is True
    # A merge or a dry run stores nothing, so it counts nothing.
    assert world.counted == ([] if noop else [(op, "external")])


@pytest.mark.parametrize("dry_run", [False, True], ids=["write", "dry run"])
@pytest.mark.parametrize(
    ("name", "op"), [("memory.set", STABLE), ("memory.pin", EXPERIMENTAL)], ids=["set", "pin"]
)
async def test_a_refused_label_is_counted_as_the_writes_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch, name: str, op: Any, dry_run: bool
) -> None:
    """Fails when the refusal of a write is not counted as its outcome and as a bot's
    undeclared write, or when a dry run's is: a dry run counts no outcome."""
    from server.operations.registry import OPERATIONS_BY_NAME

    stored: list[Any] = []
    outcomes: list[str] = []

    async def write_once(input: Any, **_: Any) -> Any:
        stored.append(input)
        return MemorySetOutput(version=1)

    monkeypatch.setattr(write, "_handle_memory_set", write_once)
    monkeypatch.setattr(write, "count_write", outcomes.append)
    monkeypatch.setattr(
        labels.WriteContext,
        "current",
        classmethod(lambda cls, org, target, _, dry_run: _ctx(op=op, dry_run=dry_run)),
    )
    body = MemorySetInput(
        org=ORG, namespace="c", agent="a", memory_key="k", value="v", dry_run=dry_run
    )
    with pytest.raises(DerivationRequiredError):
        await OPERATIONS_BY_NAME[name].handler(body)
    counted = [] if dry_run else [(op.name,)]
    assert (outcomes, stored, world.counted) == ([] if dry_run else ["rejected"], [], counted)


async def test_a_declared_namespace_the_writer_does_not_read_adds_only_itself(
    world: World,
) -> None:
    world.labelled["hr"] = ("hr-board",)
    world.reach["hr"] = False
    # Its default label stays out of the label and of the width.
    assert (await _label(names=("hr",))).entries == ("hr#0",)
    world.reach["hr"] = True
    assert (await _label(names=("hr",))).entries == ("hr#0", "hr-board#0")
    world.reach["hr"] = None
    with pytest.raises(DerivationPendingError):
        await _label(names=("hr",))


async def test_an_unread_collection_is_labelled_alike_whatever_its_grants(world: World) -> None:
    world.reach["col-all"] = False
    got = []
    for everyone in (set(), {"col-all"}):
        world.everyone = everyone
        label = await _label(names=("col-all",))
        got.append((label.entries, label.reach_removed))
    # Granted to everyone or restricted, the writer learns nothing it does not read.
    assert got == [(("col-all#0",), ())] * 2
    world.reach["col-all"] = True
    got = await _label(names=("col-all",))
    assert (got.entries, got.reach_removed) == ((), ("col-all#0:everyone",))


async def test_org_readable_code_is_removed_under_its_own_rule(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("code-a", "e1")
    world.org_readable, world.everyone = {"code-a"}, {"e1"}
    got = await _label()
    assert got.entries == ()
    assert got.reach_removed == ("code-a#0:org_readable", "e1#0:everyone")


@pytest.mark.parametrize(
    "declared",
    [
        pytest.param({"refs": ("knowledge:@me/notes.md",)}, id="item"),
        pytest.param({"names": ("@me",)}, id="labels"),
    ],
)
async def test_a_personal_alias_names_the_writers_personal_collection(
    world: World, declared: dict[str, Any]
) -> None:
    personal = personal_name(ORG, "user:u1")
    world.documents[(personal, "notes.md")] = _row(personal)
    world.records["tok:jti-u:user:u1:"] = _reads("c")
    got = await _label(FOR_USER, auth=USER_AUTH, **declared)
    assert got.entries == (f"{personal}#0",)


async def test_a_personal_alias_resolves_in_the_audit_references(world: World) -> None:
    personal = personal_name(ORG, "user:u1")
    got = await _label(FOR_USER, auth=USER_AUTH, refs=("memory:@me/k", f"memory:{personal}/k"))
    assert got.derived_from == (f"memory:{personal}/k",)


@pytest.mark.parametrize(
    "declared",
    [
        pytest.param({"refs": ("memory:@me/k",)}, id="item"),
        pytest.param({"names": ("@me",)}, id="labels"),
    ],
)
async def test_a_personal_alias_without_a_personal_collection_is_refused(
    world: World, declared: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError) as e:
        await _label(**declared)
    assert e.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": labels.LABEL_ALIAS_TEXT,
        "reason": "label_alias",
    }
    assert world.reach_asked == [] and world.read_keys == []


async def test_an_ingest_writes_implicit_empty_label_stands_while_no_run_read(
    world: World,
) -> None:
    """Fails when the implicit `labels: []` of an ingest write whose runs read nothing is
    refused or labelled, or is counted when computed: the op counts it once its copy is
    stored (`count_stored`), so a write then refused counts nothing."""
    got = await labels.label_for_write(_ctx(op=INGEST), labels.Declared.implicit_empty())
    assert (got.checked, got.entries, got.declaration) == (True, (), "implicit")
    assert world.counted == []
    assert labels.audit_fields(got)["declaration"] == "implicit"
    labels.count_stored(INGEST.name, got)
    assert world.counted == [(INGEST.name, "implicit")]


async def test_an_ingest_writes_runs_reads_label_it_in_place_of_the_implicit_label(
    world: World,
) -> None:
    world.records["tok:jti-x::"] = _reads("r1")
    got = await labels.label_for_write(_ctx(op=INGEST), labels.Declared.implicit_empty())
    assert (got.entries, got.declaration) == (("r1#0",), "")
    labels.count_stored(INGEST.name, got)
    assert world.counted == []


async def test_one_call_reads_the_run_evidence_once_for_every_entry(world: World) -> None:
    world.records["tok:jti-x::"] = _reads("r1")
    declared = labels.Declared(labels=("r2",))
    with labels.one_call():
        first = await labels.label_for_write(_ctx(), declared)
        second = await labels.label_for_write(_ctx(), labels.Declared())
    assert world.read_keys.count("tok:jti-x::") == 1
    assert first.entries == ("r1#0", "r2#0") and second.entries == ("r1#0",)
    await labels.label_for_write(_ctx(), declared)
    await labels.label_for_write(_ctx(), declared)
    assert world.read_keys.count("tok:jti-x::") == 3


async def test_one_call_reads_a_refused_cited_run_once_for_every_entry(world: World) -> None:
    """Fails when a later entry of a bulk call that cites the same refused run reads its
    record again: a call whose entries all cite a companion's run that read nothing would
    walk the run's chain once per entry. Each entry is still refused, in the same body."""
    world.begins["run:y0"] = BeginRow("sa:y", naive_utc_now())
    world.companions.add(("sa:y", "sa:x"))
    details = []
    with labels.one_call():
        for _ in range(2):
            with pytest.raises(DerivationUnknownError) as e:
                await _label(op=EXPERIMENTAL, run="y0")
            details.append(e.value.to_detail())
    assert world.read_keys.count("run:y0") == 1
    assert details[0] == details[1] and details[0]["reason"] == "derivation_unknown"
    with pytest.raises(DerivationUnknownError):
        await _label(op=EXPERIMENTAL, run="y0")
    assert world.read_keys.count("run:y0") == 2


async def test_one_call_reads_each_cited_item_once_for_every_entry(world: World) -> None:
    """Fails when each entry of a bulk call reads an item it cites again: a call whose
    entries all cite one source would read it once per entry, one entry after another."""
    world.memory[("r1", "k")] = _row("r1", ("r2#0",))
    cites = labels.Declared((labels.parse_ref("memory:r1/k"),) * 2)
    with labels.one_call():
        first = await labels.label_for_write(_ctx(), cites)
        second = await labels.label_for_write(_ctx(), cites)
    assert world.reach_asked == ["r1"]
    assert first.entries == second.entries == ("r1#0", "r2#0")
    await labels.label_for_write(_ctx(), cites)
    assert world.reach_asked == ["r1", "r1"]


async def test_a_bulk_entry_answers_its_own_refusal(world: World) -> None:
    refused = await labels.entry_label(_ctx(op=EXPERIMENTAL), labels.Declared())
    assert isinstance(refused, DerivationRequiredError)
    world.fail_records = True
    with pytest.raises(DerivationPendingError):
        await labels.entry_label(_ctx(op=EXPERIMENTAL), labels.Declared(labels=()))


async def test_an_implicit_ingest_label_needs_no_build_to_store_labels(world: World) -> None:
    """While a live build does not store labelled rows, an ingest write whose runs read
    nothing is stored under its implicit `labels: []`, and one a read labels waits."""
    world.labels_ready = world.removals_ready = False
    got = await labels.label_for_write(_ctx(op=INGEST), labels.Declared.implicit_empty())
    assert (got.entries, got.declaration) == ((), "implicit")
    world.records["tok:jti-x::"] = _reads("r1")
    with pytest.raises(OverloadedError) as e:
        await labels.label_for_write(_ctx(op=INGEST), labels.Declared.implicit_empty())
    assert e.value.extra["reason"] == "rollout_incomplete"


async def test_a_bulk_entry_keeps_the_label_of_the_version_it_replaces(world: World) -> None:
    got = await labels.entry_label(
        _ctx(op=EXPERIMENTAL), labels.Declared(labels=()), replaced=(("r1#0",), ())
    )
    assert isinstance(got, labels.LabelSet) and got.entries == ("r1#0",)


async def test_a_bulk_entry_citing_another_orgs_run_is_refused_alone(world: World) -> None:
    world.begins["run:y0"] = BeginRow("sa:x", naive_utc_now())
    other = labels.WriteContext("other-org", "c", STABLE, None, BOT, "")
    cited = labels.Declared(derived_from_run="y0")
    assert isinstance(await labels.entry_label(_ctx(), cited), labels.LabelSet)
    assert isinstance(await labels.entry_label(other, cited), DerivationUnknownError)


async def test_a_bulk_entry_waiting_for_every_build_refuses_the_whole_call(world: World) -> None:
    world.labels_ready = False
    with pytest.raises(OverloadedError) as e:
        await labels.entry_label(_ctx(), labels.Declared(labels=("r1",)))
    assert e.value.extra["reason"] == "rollout_incomplete"


_PLAN = "https://docs.example.com/plan"


class _Record:
    """A run record store that keeps each statement's keys and answers each key's rows."""

    def __init__(self, begins: dict[str, BeginRow]) -> None:
        self.begins = begins
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self.statements: list[tuple[str, ...]] = []

    async def begin_of(self, org: str, key: str) -> BeginRow | None:
        self.statements.append((key,))
        return self.begins.get(key)

    async def read_level(
        self, org: str, keys: Sequence[str], limit: int, since: Any
    ) -> list[dict[str, Any]]:
        self.statements.append(tuple(keys))
        return [r for k in keys for r in self.rows.get(k, [])]

    async def incomplete_of(
        self, org: str, keys: Sequence[str], limit: int, since: Any
    ) -> set[tuple[str, str]]:
        self.statements.append(tuple(keys))
        return set()

    def read_item(self, key: str) -> None:
        self.rows[key] = [
            {
                "run_key": key,
                "kind": "item",
                "namespace": MIRROR,
                "incarnation": 0,
                "audience": "",
                "item": _PLAN,
                "reader_person": "",
                "delegator": "",
                "last_at": naive_utc_now(),
            }
        ]


@pytest.mark.parametrize(
    ("p", "run", "item_keys", "statements"),
    [
        # The run's begin row, its chain's level with the session run beside it, then the
        # token run's level (a bot's) or the markers' read (a person's).
        pytest.param(BOT, "r1", ("run:s1", "wid:bot:sa:x"), 3, id="bot in its run"),
        pytest.param(BOT, "", ("wid:bot:sa:x",), 1, id="bot in no run"),
        pytest.param(PERSON, "r1", ("run:s1", "wid:tok:jti-p"), 3, id="person in its run"),
        pytest.param(PERSON, "", (), 0, id="person in no run"),
    ],
)
async def test_a_writes_item_reads_ride_the_statements_of_its_run_records(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    p: Any,
    run: str,
    item_keys: tuple[str, ...],
    statements: int,
) -> None:
    """The MCP session's run joins the run's chain read, and the writer identity key the
    token run's (a bot's) or the run's (a person's): a write sends as many statements
    after an item read as before one, and the records it loads hold the item for
    `item_evidence`. A person's write in no run of its own reads no record at all."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(run_context, "claimed_run", lambda: run)
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s1" if run else "")
    world.person_writes.add("c")
    store = _Record({"run:r1": BeginRow(p.family, naive_utc_now())})
    monkeypatch.setattr(run_reads, "_reads", lambda: store)
    loaded: list[RunReads] = []

    def kept(read: Any) -> Any:
        async def wrapped(org: str, key: str, **kw: Any) -> RunReads:
            loaded.append(await read(org, key, **kw))
            return loaded[-1]

        return wrapped

    # A person's read takes its markers after the levels: the last record of a key wins.
    monkeypatch.setattr(run_reads, "marked_reads", kept(run_reads.marked_reads))
    monkeypatch.setattr(run_reads, "label_reads", kept(LABEL_READS))
    auth = AuthInfo(
        p.subject, ORG, ("c",), (Role.WRITER,), token_id=p.token_id, is_service_account=p is BOT
    )
    ctx = labels.WriteContext(ORG, "c", STABLE, auth, p, "")
    declared = labels.Declared(labels=())
    await labels.label_for_write(ctx, declared)
    before = list(store.statements)
    for key in item_keys:
        store.read_item(key)
    store.statements.clear()
    run_reads._families.clear()
    loaded.clear()
    await labels.label_for_write(ctx, declared)
    assert len(store.statements) == len(before) == statements
    read = {k for keys in store.statements for k in keys}
    assert set(item_keys) <= read
    by_key = {r.run_key: r for r in loaded}
    evidence = await labels.item_evidence(
        ctx, by_key.get("run:r1", labels._NO_READS), by_key.get("tok:jti-x::", labels._NO_READS)
    )
    assert sorted(e.key for e in evidence.entries) == sorted(item_keys)
    assert all(e.item == ItemRef(MIRROR, _PLAN) for e in evidence.entries)


def _read_row(key: str, namespace: str) -> dict[str, Any]:
    return {
        "run_key": key,
        "kind": "read",
        "namespace": namespace,
        "incarnation": 0,
        "audience": "",
    }


async def test_a_bots_run_that_read_nothing_is_labelled_from_its_token_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP session's run, read beside the write's run, adds its reads to the run's
    entries but does not make the run recorded: a bot's write in a begun run that read
    nothing is labelled from its token run, which holds every read of the token, so what
    it read outside the session is kept."""
    monkeypatch.setattr(run_reads, "label_reads", LABEL_READS)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r1")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s1")
    store = _Record({"run:r1": BeginRow(BOT.family, naive_utc_now())})
    store.rows["run:s1"] = [_read_row("run:s1", "public")]
    store.rows["tok:jti-x::"] = [_read_row("tok:jti-x::", n) for n in ("public", "secret")]
    monkeypatch.setattr(run_reads, "_reads", lambda: store)
    assert (await _label()).entries == ("public#0", "secret#0")
