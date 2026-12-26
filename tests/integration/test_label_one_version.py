"""A labelled memory key has one current version across a namespace and its derived shadow,
against a real ClickHouse. A keyed write reads the key under both names, compares against
the version its caller is served and tombstones the version under the other name; a
version the caller is not served answers as no version, byte for byte; a write's pinned
conflict peers are the namespace's own rows and, for a labelled write whose caller is
served them, the shadow rows of its own label set; the writer of a row it no longer reads
still revises and deletes it; a consolidation over both names stores the union of its
rows' labels and retires each under its own name; a write whose label state cannot be
read changes nothing; a labelled row is never promoted; two conditional writes under the
two names take one lock; a reply names the target. A document address is read and deleted
the same way across the two names.

The handlers run in-process. The test installs the request's label scope (a reader who
holds every label set of the shadow, some of them or none) and gives each write its label
as the server computes one. Skips without LOOM_CH_HOST, and under the Postgres authority, whose
heads the pair read does not reach.
"""

from __future__ import annotations

import asyncio
import itertools
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope, naming, pg, request_work
from server.core.errors import LabelledCopyRefusedError, LoomServerError
from server.knowledge.api.models_knowledge import KnowledgeDeleteInput, KnowledgeGetInput
from server.knowledge.app import document_reads, writes
from server.memory.api.models_crud import (
    MemoryDeleteInput,
    MemoryGetByIdInput,
    MemoryGetInput,
    MemorySetInput,
    MemoryUpdateByIdInput,
)
from server.memory.api.models_lifecycle import MemoryPromoteInput
from server.memory.api.models_records import (
    MemoryRecordQueryInput,
    MemoryRecordWriteInput,
    MemorySchemaRegisterInput,
)
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import curation, handlers, labels, promote, records, update
from server.memory.app.labels import SUPERSEDED_TRACE
from server.memory.app.write import handle_memory_set
from server.memory.domain.labels import LabelSet
from tests.integration._consolidation import SUMMARY, VALUES, consolidated, merge_answer
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "c"
SHADOW = naming.shadow_of(NS)
WHO = {"agent": "bot", "user_id": "u1", "session_id": "-"}
LABELLED = LabelSet(("r1#0",), (), "bot", "agent")
SECOND = LabelSet(("r2#0",), (), "bot", "agent")
BOTH = LabelSet((*LABELLED.entries, *SECOND.entries), (), "bot", "agent")
URI = "docs://plan.md"


@pytest.fixture
async def ch(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import get_client

    if pg.enabled():
        pytest.skip("the pair read and these admin reads are ClickHouse's")
    client = get_client()
    await client.connect()
    monkeypatch.setattr(label_scope, "_loader", None)
    yield client
    await client.disconnect()


@pytest.fixture
async def org(ch: Any) -> str:
    """A fresh org whose shadow holds the label sets (`labels.record_write`)."""
    org = unique_org("one-version")
    for label in (LABELLED, SECOND):
        await labels.record_write(org, NS, label, actor="sa:label-test")
    return org


def _reader(
    monkeypatch: pytest.MonkeyPatch,
    *,
    holds: bool,
    sets: tuple[LabelSet, ...] = (LABELLED, SECOND, BOTH),
) -> None:
    """The request's label scope: the targets it asks for, and their shadows' label sets
    (`sets`, none for no shadow) when it `holds` the labels' namespaces, noted on the
    running read as the server's loader notes them."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        held = tuple(label.label_set_id for label in sets)
        shadows = {naming.shadow_of(t): held for t in targets or ()} if holds and held else {}
        request_work.note_admitted(shadows, {})
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _shown(call: Any) -> Any:
    """A handler's reply as the transport presents it: each derived shadow the request
    was served from named as its target (`gates.handled`)."""
    with request_work.collect_served() as served:
        reply = await call
    return label_scope.present_answer(reply, served.admitted)


def _set(org: str, key: str, value: str, *, label: LabelSet | None = None, **kw: Any) -> Any:
    body = MemorySetInput(
        org=org, namespace=NS, memory_key=key, value=value, classify=False, **WHO, **kw
    )
    body._label = label
    return handle_memory_set(body)


async def _versions(ch: Any, org: str, key: str) -> list[dict[str, Any]]:
    """The key's heads under the target and its shadow, live or tombstoned (an admin read)."""
    return await ch.query_all(
        "SELECT namespace, toString(memory_id) AS id, tombstoned_at IS NOT NULL AS gone,"
        " source_trace, label_set_id, input_namespaces FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace IN ({ns:String}, {shadow:String})"
        " AND memory_key = {key:String} ORDER BY namespace"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "shadow": SHADOW, "key": key},
    )


def _live(rows: list[dict[str, Any]]) -> list[str]:
    return [str(r["namespace"]) for r in rows if not r["gone"]]


# The values two compared calls write differ by their key alone, so their hashes differ.
_VARYING = frozenset(
    {"memory_id", "record_id", "version", "request_id", "memory_key", "content_sha256"}
)


def _normal(value: Any, key: str) -> Any:
    """`value` with what differs between two keys' answers replaced: the ids, versions,
    hashes, the key itself and time stamps."""
    if isinstance(value, dict):
        return {
            k: "<v>" if k in _VARYING or k.endswith("_at") else _normal(v, key)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_normal(v, key) for v in value]
    if isinstance(value, str):
        return value.replace(key, "<key>")
    return value


async def _answer(call: Any, key: str) -> Any:
    """A call's answer, or its refusal's status and body, normalized."""
    try:
        out = await call
    except LoomServerError as e:
        return {"status": e.status_code, **_normal(e.to_detail(), key)}
    except HTTPException as e:
        return {"status": e.status_code, **_normal(e.detail, key)}
    return _normal(out.model_dump(mode="json"), key)


async def test_a_labelled_write_over_a_plain_version_leaves_one_live_version(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the labelled write leaves the plain version live beside it, announces
    its tombstone, or serves the labelled version to a reader without its namespace."""
    _reader(monkeypatch, holds=True)
    await _set(org, "plan_goal", "plain")
    await _set(org, "plan_goal", "built from r1", label=LABELLED)
    rows = await _versions(ch, org, "plan_goal")
    assert _live(rows) == [SHADOW]
    (tomb,) = [r for r in rows if r["gone"]]
    assert (tomb["namespace"], tomb["source_trace"]) == (NS, SUPERSEDED_TRACE)

    get = MemoryGetInput(org=org, namespace=NS, memory_key="plan_goal", **WHO)
    held = await handlers.handle_memory_get(get)
    assert held.found
    _reader(monkeypatch, holds=False)
    hidden = await handlers.handle_memory_get(get)
    missing = await handlers.handle_memory_get(get.model_copy(update={"memory_key": "plan_none"}))
    assert _normal(hidden.model_dump(mode="json"), "plan_goal") == _normal(
        missing.model_dump(mode="json"), "plan_none"
    )


async def test_a_hidden_version_answers_as_no_version(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a set, a stale `if_match_sha256` or a delete over a key whose current
    version the caller is not served answers otherwise than over a fresh key, or when the
    caller's set leaves the hidden version live beside its own."""
    _reader(monkeypatch, holds=True)
    seeds = {
        k: await _set(org, k, f"{k} built from r1", label=LABELLED) for k in ("k1", "k2", "k3")
    }
    _reader(monkeypatch, holds=False)
    stale = seeds["k2"].content_sha256  # read while the caller held r1
    calls = {
        "k1": lambda key: _set(org, key, f"mine {key}"),
        "k2": lambda key: _set(org, key, f"mine {key}", if_match_sha256=stale),
        "k3": lambda key: handlers.handle_memory_delete(
            MemoryDeleteInput(org=org, namespace=NS, memory_key=key, **WHO)
        ),
    }
    for key, call in calls.items():
        fresh = f"fresh-{key}"
        assert await _answer(call(key), key) == await _answer(call(fresh), fresh), key
    assert _live(await _versions(ch, org, "k1")) == [NS]
    assert _live(await _versions(ch, org, "k2")) == [SHADOW]  # refused: nothing changed
    assert _live(await _versions(ch, org, "k3")) == []


async def test_a_previous_builds_two_live_versions_leave_one(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a served writer's set leaves a live version under the other name: the
    state a build that does not supersede leaves behind."""
    _reader(monkeypatch, holds=True)
    await _set(org, "k", "plain")
    await ch.execute(
        "INSERT INTO loom.memory SELECT * REPLACE ({shadow:String} AS namespace,"
        " generateUUIDv4() AS memory_id, {set_id:UInt64} AS label_set_id,"
        " {entries:Array(String)} AS input_namespaces) FROM (SELECT * FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'k')",
        {
            "org": org,
            "ns": NS,
            "shadow": SHADOW,
            "set_id": LABELLED.label_set_id,
            "entries": list(LABELLED.entries),
        },
    )
    assert _live(await _versions(ch, org, "k")) == [NS, SHADOW]
    await _set(org, "k", "revised")
    assert len(_live(await _versions(ch, org, "k"))) == 1


def _as_writer(actor: str) -> None:
    """The calls that follow in this test's task write as `actor`, the writer the
    own-writer clause admits (`label_scope.OWN_ACTOR_COLUMNS`)."""
    from server.memory.domain.provenance import pipeline_actor_var

    pipeline_actor_var.set(actor)  # the test's own task context, which no other test reads


async def test_the_writer_of_a_row_it_no_longer_reads_revises_and_deletes_it(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the own-writer clause does not reach memory.update_by_id or
    memory.delete: the writer whose reach no longer admits its labelled row could neither
    revise nor remove it; or when it reaches a read: the writer would still be served the
    row; or when the revision drops the label of the row it replaced."""
    _as_writer("sa:label-bot")
    _reader(monkeypatch, holds=True)
    out = await _set(org, "k", "built from r1", label=LABELLED)
    _reader(monkeypatch, holds=False)
    by_id = await handlers.handle_memory_get_by_id(
        MemoryGetByIdInput(org=org, memory_id=out.memory_id)
    )
    assert by_id.found is False
    revised = await update.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org=org, memory_id=out.memory_id, value="revised from r1")
    )
    assert revised.updated is True
    (head,) = [r for r in await _versions(ch, org, "k") if not r["gone"]]
    assert (head["namespace"], head["label_set_id"]) == (SHADOW, LABELLED.label_set_id)
    deleted = await handlers.handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=NS, memory_key="k", **WHO)
    )
    assert (deleted.tombstoned, deleted.found) == (True, True)
    assert _live(await _versions(ch, org, "k")) == []


async def test_a_consolidation_over_both_names_stores_the_union_of_their_labels(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.consolidate over a plain row and two rows of other labels stores
    its summary without a merged row's label or under the target, where a reader the
    label excludes would read text built from the labelled rows; when memory.get serves
    the summary to a reader of no label, or of one merged row's label alone; or when a
    merged row stays live under the name it is stored under. The summary takes the plain
    row's key, whose version under the target goes with the merge."""
    _reader(monkeypatch, holds=True)
    await _set(org, "k1", VALUES["k1"])
    await _set(org, "k2", VALUES["k2"], label=LABELLED)
    await _set(org, "k3", VALUES["k3"], label=SECOND)
    out = await consolidated(monkeypatch, ch, org, NS, rows=3, answer=merge_answer("k1"), who=WHO)
    assert [(c.canonical_key, sorted(c.merged_keys)) for c in out.consolidated] == [
        ("k1", ["k1", "k2", "k3"])
    ]
    rows = await _versions(ch, org, "k1")
    assert [(r["namespace"], bool(r["gone"])) for r in rows] == [(NS, True), (SHADOW, False)]
    assert sorted(rows[1]["input_namespaces"]) == ["r1#0", "r2#0"]
    assert rows[1]["label_set_id"] == BOTH.label_set_id
    # Each merged row is retired under the name it is stored under.
    for key in ("k2", "k3"):
        held = [(r["namespace"], bool(r["gone"])) for r in await _versions(ch, org, key)]
        assert held == [(SHADOW, True)], key
    get = MemoryGetInput(org=org, namespace=NS, memory_key="k1", **WHO)
    served = await handlers.handle_memory_get(get)
    assert (served.found, served.value) == (True, SUMMARY)
    for sets in ((), (LABELLED,), (SECOND,)):
        _reader(monkeypatch, holds=True, sets=sets)
        hidden = await handlers.handle_memory_get(get)
        assert (hidden.found, hidden.value) == (False, None), sets


async def test_conditional_writes_under_both_names_take_one_lock(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a labelled and a plain write that both send the hash they read do not
    serialize: both pass the check and two versions stay live."""
    _reader(monkeypatch, holds=True)
    read = (await _set(org, "k", "plain")).content_sha256
    outcomes = await asyncio.gather(
        _set(org, "k", "built from r1", label=LABELLED, if_match_sha256=read),
        _set(org, "k", "other", if_match_sha256=read),
        return_exceptions=True,
    )
    refused = [o for o in outcomes if isinstance(o, HTTPException)]
    assert len(refused) == 1, outcomes
    assert refused[0].detail["code"] == "PRECONDITION_FAILED"
    assert len(_live(await _versions(ch, org, "k"))) == 1


async def test_an_unreadable_label_state_changes_nothing(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a set or a delete whose label scope cannot be read writes or tombstones
    a version instead of answering 503."""
    _reader(monkeypatch, holds=True)
    await _set(org, "k", "built from r1", label=LABELLED)
    before = await _versions(ch, org, "k")

    async def unreadable(*_a: Any) -> label_scope.LabelScope:
        raise LabelStateUnavailable()

    monkeypatch.setattr(label_scope, "_loader", unreadable)
    with pytest.raises(LabelStateUnavailable):
        await _set(org, "k", "mine")
    with pytest.raises(LabelStateUnavailable):
        await handlers.handle_memory_delete(
            MemoryDeleteInput(org=org, namespace=NS, memory_key="k", **WHO)
        )
    assert await _versions(ch, org, "k") == before


async def test_another_org_reads_neither_the_key_nor_the_id(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reader(monkeypatch, holds=True)
    out = await _set(org, "k", "built from r1", label=LABELLED)
    other = unique_org("one-version")
    get = await handlers.handle_memory_get(
        MemoryGetInput(org=other, namespace=NS, memory_key="k", **WHO)
    )
    by_id = await handlers.handle_memory_get_by_id(
        MemoryGetByIdInput(org=other, memory_id=out.memory_id)
    )
    assert (get.found, by_id.found) == (False, False)


async def test_a_labelled_row_is_never_promoted(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row of the shadow reaches loom.shared, which carries no label."""
    _reader(monkeypatch, holds=True)
    await _set(org, "k", "built from r1", label=LABELLED)
    with pytest.raises(LabelledCopyRefusedError) as refused:
        await promote.handle_memory_promote(
            MemoryPromoteInput(org=org, namespace=NS, memory_key="k", **WHO)
        )
    assert refused.value.code == "LABELLED_COPY_REFUSED"
    shared = await ch.query_all(
        "SELECT count() AS n FROM loom.shared WHERE org = {org:String}"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org},
    )
    assert int(shared[0]["n"]) == 0


async def test_a_record_write_checks_the_version_it_was_served(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `if_record_version` passes over a version the key moved past, or
    refuses the version the caller read."""
    _reader(monkeypatch, holds=True)
    await records.handle_memory_schema_register(
        MemorySchemaRegisterInput(
            org=org,
            namespace=NS,
            name="owner",
            fields=[{"name": "owner", "type": "string", "required": True}],
            created_by="label-test",
        )
    )

    def write(owner: str, **kw: Any) -> Any:
        return records.handle_memory_record_write(
            MemoryRecordWriteInput(
                org=org,
                namespace=NS,
                schema_name="owner",
                memory_key="k",
                fields={"owner": {"value": owner}},
                **WHO,
                **kw,
            )
        )

    async def served() -> str:
        """The version memory.record.query serves for the key's active record."""
        answer = await records.handle_memory_record_query(
            MemoryRecordQueryInput(org=org, namespace=NS, schema_name="owner")
        )
        (row,) = [r for r in answer.rows if r.memory_key == "k"]
        assert row.version is not None
        return row.version

    await write("ana", if_record_version="absent")
    read = await served()
    await write("bo", if_record_version=read)
    current = await served()
    assert int(current) > int(read)
    with pytest.raises(LoomServerError) as stale:
        await write("cy", if_record_version=read)
    assert stale.value.code == "PRECONDITION_FAILED"
    assert stale.value.extra["current_version"] == current


async def test_replies_over_a_shadow_row_name_the_target(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.get, memory.get_by_id or memory.history names the derived shadow
    a served row is stored under, once the transport presents the reply."""
    _reader(monkeypatch, holds=True)
    out = await _shown(_set(org, "k", "built from r1", label=LABELLED))
    replies = [
        out,
        await _shown(
            handlers.handle_memory_get(MemoryGetInput(org=org, namespace=NS, memory_key="k", **WHO))
        ),
        await _shown(
            handlers.handle_memory_get_by_id(MemoryGetByIdInput(org=org, memory_id=out.memory_id))
        ),
        await _shown(
            curation.handle_memory_history(
                MemoryHistoryInput(org=org, namespace=NS, memory_key="k", **WHO)
            )
        ),
    ]
    assert replies[1].found and replies[2].found and replies[3].rows
    for reply in replies:
        assert naming.SHADOW_SUFFIX not in reply.model_dump_json()


_PEER_TABLES = re.compile(r"FROM loom\.memory(_embeddings)?\b")


async def test_a_hidden_pinned_peer_is_no_peer(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write's conflict check weighs a pinned row its caller is not served,
    even for a write of the row's own label set: the write would be refused or marked over
    a row the caller cannot read, and the answer would name it. Fails too when it weighs a
    shadow row of another label set, or leaves out one of its own or a row of the
    namespace itself. The pinned rows are the writer's and another user's, which a
    statement of its own reads. Each peer statement the check runs carries the request's
    label condition, narrowed to the write's label set, over the vectors it ranks and over
    the rows it answers from them."""
    from server.core.ch import set_query_tag
    from server.memory.app import conflicts
    from server.memory.domain.fact_scope import EVERYWHERE_KEY
    from server.settings import settings

    dim = settings.embedding_dim
    emb = [1.0] + [0.0] * (dim - 1)
    ids: dict[str, str] = {}
    for user, key, label in (
        ("u1", "deploy_window", LABELLED),
        ("u2", "deploy_freeze", LABELLED),
        ("u1", "deploy_owner", None),
    ):
        memory_id = str(uuid.uuid4())
        ids[memory_id] = key
        seed = {
            "org": org,
            "id": memory_id,
            "ns": SHADOW if label else NS,
            "user": user,
            "key": key,
            "set_id": label.label_set_id if label else 0,
            "entries": list(label.entries) if label else [],
            "dim": dim,
            "emb": emb,
        }
        await ch.execute(
            "INSERT INTO loom.memory (memory_id, org, namespace, agent, user_id, session_id,"
            " memory_key, memory_type, value, version, pinned, label_set_id, input_namespaces)"
            " VALUES ({id:UUID}, {org:String}, {ns:String}, 'bot', {user:String}, '-',"
            " {key:String}, 'semantic', 'deploys run on fridays', 1, 1, {set_id:UInt64},"
            " {entries:Array(String)})",
            seed,
        )
        await ch.execute(
            "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
            " memory_key, memory_type, scope, content_excerpt, embedding_model, embedding_dim,"
            " embedding, memory_key_embedding, label_set_id)"
            " VALUES ({org:String}, {ns:String}, 'bot', {user:String}, '-', {key:String},"
            " 'semantic', 'private', 'deploys run on fridays', 'fake', {dim:UInt16},"
            " {emb:Array(Float32)}, arrayWithConstant({dim:UInt16}, 0), {set_id:UInt64})",
            seed,
        )

    async def peers(tag: str, label_set_id: int) -> tuple[list[str], list[str]]:
        """The keys of the rows the verdict on a write of the label set was reached on, and
        the statements over the rows and their vectors that read them, as ClickHouse logged
        them."""
        set_query_tag(tag)
        try:
            checked = await conflicts.check_on_commit(
                org=org,
                namespace=NS,
                agent="bot",
                memory_type="semantic",
                memory_key="deploy_day",
                new_value="deploys run on mondays",
                new_embedding=emb,
                new_user_id="u1",
                resolved_threshold=0.5,
                write_scope=EVERYWHERE_KEY,
                label_set_id=label_set_id,
            )
        finally:
            set_query_tag("")
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        logged = await ch.query_all(
            "SELECT query FROM system.query_log WHERE type = 'QueryFinish'"
            " AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
            params={"tag": tag, "tag_sp": f"{tag} "},
        )
        sql = [str(q["query"]) for q in logged]
        met = sorted(ids[i] for i in checked.read_ids)
        return met, [q for q in sql if _PEER_TABLES.search(q)]

    own, other = LABELLED.label_set_id, SECOND.label_set_id
    for written, holds in itertools.product((own, other, 0), (True, False)):
        case = f"set {written}, holds {holds}"
        labelled = ["deploy_freeze", "deploy_window"] if (written, holds) == (own, True) else []
        expected = sorted([*labelled, "deploy_owner"])
        _reader(monkeypatch, holds=holds)
        met, sql = await peers(f"it.one_version.{org}.{written}.{holds}", written)
        assert met == expected, case
        assert sql, case
        if written and holds:
            term = f"(namespace = '{SHADOW}') AND (label_set_id IN"
            assert all(term in q and str(written) in q for q in sql), case
            joined = [q for q in sql if "m.pinned = 1" in q]
            term = f"(m.namespace = '{SHADOW}') AND (m.label_set_id IN"
            assert joined and all(q.count(term) == 2 for q in joined), case
            unread = other if written == own else own
            assert not any(str(unread) in q for q in sql), case
        else:
            assert not any(f"'{SHADOW}'" in q for q in sql), case


async def _document(ch: Any, org: str, namespace: str, version: int, content: str) -> None:
    labelled = namespace == SHADOW
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        " superseded_at, label_set_id, input_namespaces)"
        " VALUES ({org:String}, {ns:String}, {uri:String}, {content:String}, [],"
        " {version:UInt64}, NULL, {set_id:UInt64}, {entries:Array(String)})",
        {
            "org": org,
            "ns": namespace,
            "uri": URI,
            "content": content,
            "version": version,
            "set_id": LABELLED.label_set_id if labelled else 0,
            "entries": ["r1"] if labelled else [],
        },
    )


async def _live_documents(ch: Any, org: str) -> list[str]:
    """The names a live document at URI is stored under (an admin read)."""
    rows = await ch.query_all(
        "SELECT namespace FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace IN ({ns:String}, {shadow:String}) AND source_uri = {uri:String}"
        " AND superseded_at IS NULL ORDER BY namespace"
        " SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "shadow": SHADOW, "uri": URI},
    )
    return [str(r["namespace"]) for r in rows]


async def test_knowledge_get_serves_the_newest_document_the_reader_is_served(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when knowledge.get reads the address under the target alone (a reader of r1
    would get the older plain document), serves the shadow's document to a reader
    without r1, or names the shadow in its reply."""
    await _document(ch, org, NS, 1, "the plain plan")
    await _document(ch, org, SHADOW, 2, "the plan built from r1")
    get = KnowledgeGetInput(org=org, namespace=NS, source_uri=URI)
    _reader(monkeypatch, holds=True)
    held = await _shown(document_reads.handle_knowledge_get(get))
    _reader(monkeypatch, holds=False)
    plain = await _shown(document_reads.handle_knowledge_get(get))
    assert (held.content, plain.content) == ("the plan built from r1", "the plain plan")
    assert naming.SHADOW_SUFFIX not in held.model_dump_json()


async def test_a_document_delete_leaves_no_live_document_under_either_name(
    ch: Any, org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when knowledge.delete removes the served document and leaves the other
    name's live, or when a caller served no document gets another answer than for a
    missing one or leaves the hidden document live."""
    delete = KnowledgeDeleteInput(org=org, namespace=NS, source_uri=URI)
    await _document(ch, org, NS, 1, "the plain plan")
    await _document(ch, org, SHADOW, 2, "the plan built from r1")
    _reader(monkeypatch, holds=True)
    assert (await writes.handle_knowledge_delete(delete)).deleted
    assert await _live_documents(ch, org) == []

    await _document(ch, org, SHADOW, 4, "the plan built from r1, again")
    _reader(monkeypatch, holds=False)
    hidden = await _answer(writes.handle_knowledge_delete(delete), URI)
    fresh = "docs://none.md"
    missing = await _answer(
        writes.handle_knowledge_delete(delete.model_copy(update={"source_uri": fresh})), fresh
    )
    assert hidden == missing
    assert await _live_documents(ch, org) == []
