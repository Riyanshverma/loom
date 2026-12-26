"""Guidance for search results is bound to the authorized served head."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.seal import SEALED
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_crud import CodeLink
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import search_pages, serve_line
from server.memory.app.search import guidance
from server.memory.domain.fact_scope import ServeLine
from server.memory.store import pg_memory, reads
from server.memory.store.rows import IDENTITY_COLUMNS
from tests.unit.memory_rows import CONTENT_KEY, sealed

_INPUT = MemorySearchInput(org="o", namespace="n", query="deploy")
_KEY = ("o", "n", "a", "u", "s", "notes/deploy")


def _hit(*, version: int = 42, user: str = "u") -> _MemorySearchHit:
    hit = _MemorySearchHit(
        memory_key=_KEY[-1],
        memory_type="semantic",
        content_excerpt="a deployed excerpt",
        distance=0,
        similarity=1,
        version=version,
    )
    hit._row_identity = ("a", user, "s")
    hit._row_content_sha256 = "a" * 64
    return hit


def _copy_hit() -> _MemorySearchHit:
    """A decision's promoted copy, which holds no tags."""
    hit = _hit()
    hit.memory_type = "decision"
    hit._row_identity, hit._row_tags = ("_shared", "-", "-"), ()
    return hit


def _pack_input() -> MemorySearchInput:
    pack = _INPUT.model_copy()
    pack._serve_line = ServeLine()
    return pack


def _head(**fields: Any) -> dict[str, Any]:
    return {
        "version": 42,
        "status": "active",
        "source_class": "asserted",
        "source_trace": "",
        "source_resource_id": "",
        "requires_review": 0,
        "verified_by": "human:reviewer",
        "verified_sha256": "a" * 64,
        "content_sha256": "a" * 64,
        "tags": [],
        "files": [],
        **fields,
    }


@pytest.mark.asyncio
async def test_search_and_page_project_same_exact_authorized_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        assert keys == [_KEY]
        return {_KEY: _head()}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    assert hit.use_guidance is not None and hit.use_guidance.review == "human"
    wire = hit.model_dump()
    assert (wire["agent"], wire["user_id"], wire["session_id"]) == ("a", "u", "s")
    parked = search_pages.parked_row(hit)
    assert "use_guidance" not in parked
    parked["use_guidance"] = hit.use_guidance.model_dump()
    round_trip = search_pages.unparked(parked)
    assert round_trip is not None and round_trip.use_guidance is None
    assert await guidance.attach_search_guidance(_INPUT, [round_trip], parked=True) == [round_trip]
    assert round_trip.use_guidance == hit.use_guidance


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["fresh", "changed", "unknown", "not_applicable"])
async def test_parked_hit_refreshes_cached_code_state(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        assert keys == [_KEY]
        return {_KEY: _head()}

    async def code_states(org: str, rows: list[dict[str, Any]]) -> list[str]:
        return [state]

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "guidance_code_states", code_states)
    hit = _hit()
    hit.code_state = "missing"
    hit.code_changed_since = "commit-a"  # the page-one state, since moved or unreadable
    hit.code_moved = [CodeLink(code_namespace="c", path="old.py", state="moved")]
    await guidance.attach_search_guidance(_INPUT, [hit], snapshot_only=True)
    parked = search_pages.unparked(search_pages.parked_row(hit))
    assert parked is not None
    assert await guidance.attach_search_guidance(_INPUT, [parked], parked=True) == [parked]
    assert parked.use_guidance is not None and parked.use_guidance.freshness.code == state
    assert parked.code_state == (state if state in ("changed", "fresh") else "")
    assert parked.code_changed_since == ""
    assert parked.code_moved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unknown", "not_applicable"])
async def test_a_parked_hit_that_names_a_file_and_shows_no_link_reads_unlinked(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """`unlinked` is no link state: a page stores the hit without it, and the page that
    serves the hit labels it again after its own code read found no link state."""

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head()}

    async def code_states(org: str, rows: list[dict[str, Any]]) -> list[str]:
        return [state]

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "guidance_code_states", code_states)
    hit = _hit()
    hit.content_excerpt = "the deploy step is in server/deploy.py"
    hit.code_state = "unlinked"
    await guidance.attach_search_guidance(_INPUT, [hit], snapshot_only=True)
    stored = search_pages.parked_row(hit)
    assert stored["code_state"] == ""
    parked = search_pages.unparked(stored)
    assert parked is not None and parked.code_state == "unlinked"
    assert await guidance.attach_search_guidance(_INPUT, [parked], parked=True) == [parked]
    assert parked.use_guidance is not None and parked.use_guidance.freshness.code == state
    assert parked.code_state == "unlinked"


@pytest.mark.asyncio
async def test_search_guidance_classifies_the_served_quarantined_procedure(monkeypatch):
    async def heads(keys):
        return {_KEY: _head()}

    async def fields(versions):
        return dict.fromkeys(versions, '{"quarantined": {}}')

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "procedure_fields", fields)
    hit = _hit()
    hit.memory_type = "procedural"
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    assert hit.use_guidance is not None
    assert hit.use_guidance.lifecycle.procedure_status == "quarantined"
    assert hit.use_guidance.next_step == "inspect_only"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head",
    [
        None,
        _head(version=43),
        _head(tombstoned_at="now"),
        _head(redacted_at="now"),
        _head(sensitivity="high"),
        _head(status="rejected"),
    ],
)
async def test_parked_hit_cannot_keep_guidance_after_edit_or_erasure(
    monkeypatch: pytest.MonkeyPatch,
    head: dict[str, Any] | None,
) -> None:
    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        assert keys == [_KEY]
        return {} if head is None else {_KEY: head}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    hit._row_content_sha256 = ""  # no served digest to tie a newer head to this body
    fresh = await guidance.attach_search_guidance(_INPUT, [hit])
    if head is not None and head.get("version") == 43:
        assert fresh == [hit]
        assert hit.use_guidance is not None and hit.use_guidance.review == "unknown"
    else:
        assert fresh == []
    assert await guidance.attach_search_guidance(_INPUT, [hit], parked=True) == []


@pytest.mark.asyncio
async def test_narrower_page_scope_never_reads_or_serves_another_users_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        assert keys == [_KEY]
        return {_KEY: _head()}

    monkeypatch.setattr(guidance, "request_scope", lambda: ReadFilters("own_user", "u", None))
    monkeypatch.setattr(guidance, "guidance_heads", heads)
    mine, other = _hit(), _hit(user="other")
    assert await guidance.attach_search_guidance(_INPUT, [mine, other], parked=True) == [mine]
    assert other.use_guidance is None


@pytest.mark.asyncio
async def test_unavailable_current_evidence_cannot_reuse_a_parked_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        raise OSError("store unreachable")

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    assert hit.use_guidance is not None and hit.use_guidance.review == "unknown"
    assert await guidance.attach_search_guidance(_INPUT, [hit], parked=True) == []


_PROCEDURE = '{"quarantined": {}}'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "procedure_fields"),
    [
        ({"memory_type": "semantic", "value": "a fact"}, None),
        # An object as a writer stores it: its text in both columns.
        (
            {"memory_type": "procedural", "value": _PROCEDURE, "value_json": _PROCEDURE},
            _PROCEDURE,
        ),
    ],
)
async def test_postgres_guidance_projection_decodes_sparse_defaults(
    monkeypatch: pytest.MonkeyPatch,
    stored: dict[str, Any],
    procedure_fields: str | None,
) -> None:
    async def fetch(query: str, *params: Any) -> list[dict[str, Any]]:
        assert params == tuple([part] for part in _KEY)
        # the head's stored row, sparse and sealed, beside its typed columns; a head that is
        # no procedure comes without its ciphertext and its key
        row = sealed({"source_class": "asserted", "requires_review": 0, **stored})
        procedural = stored["memory_type"] == "procedural"
        if not procedural:
            del row[SEALED]
        return [
            {
                **dict(zip(IDENTITY_COLUMNS, _KEY, strict=True)),
                "memory_id": "m",
                "version": 42,
                "content_sha256": "c" * 64,
                "procedural": procedural,
                "row": row,
                "content_key": CONTENT_KEY if procedural else None,
            }
        ]

    monkeypatch.setattr(pg_memory.pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory.pg, "fetch", fetch)
    heads = await reads.guidance_heads([_KEY])
    assert (heads[_KEY]["memory_id"], heads[_KEY]["version"]) == ("m", 42)
    assert heads[_KEY]["status"] == "active"
    assert heads[_KEY]["verified_by"] == ""
    assert heads[_KEY]["source_trace"] == ""
    assert heads[_KEY]["tags"] == []
    assert "value" not in heads[_KEY]
    # A procedure's whole body, opened, for the classifier.
    assert heads[_KEY].get("procedure_fields") == procedure_fields


@pytest.mark.asyncio
async def test_source_lookup_failure_keeps_authorized_code_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head(source_class="external", source_resource_id="doc")}

    async def source_states(org: str, rows: list[dict[str, Any]]) -> list[str]:
        assert org == "o" and len(rows) == 1
        raise TimeoutError

    async def code_states(org: str, rows: list[dict[str, Any]]) -> list[str]:
        return ["changed"]

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "guidance_source_states", source_states)
    monkeypatch.setattr(guidance, "guidance_code_states", code_states)
    hit = _hit()
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    assert hit.use_guidance is not None
    assert hit.use_guidance.freshness.source == "unknown"
    assert hit.use_guidance.freshness.code == "changed"
    assert hit.use_guidance.next_step == "recheck_source"


async def test_parked_hit_rejects_replacement_with_same_version(monkeypatch):
    head = _head()

    async def heads(keys):
        return {_KEY: head}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    await guidance.attach_search_guidance(_INPUT, [hit], snapshot_only=True)
    parked = search_pages.unparked(search_pages.parked_row(hit))
    assert parked is not None
    head.update(content_sha256="b" * 64, verified_sha256="b" * 64)
    assert await guidance.attach_search_guidance(_INPUT, [parked], parked=True) == []


async def test_a_tail_hit_keeps_its_served_digest_when_the_first_read_timed_out(monkeypatch):
    head = _head()

    async def slow(keys):
        raise TimeoutError

    monkeypatch.setattr(guidance, "guidance_heads", slow)
    hit = _hit()
    await guidance.attach_search_guidance(_INPUT, [hit])
    parked = search_pages.unparked(search_pages.parked_row(hit))
    assert parked is not None and parked._guidance_content_sha256 == "a" * 64

    async def heads(keys):
        return {_KEY: head}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    head.update(content_sha256="b" * 64, verified_sha256="b" * 64)
    assert await guidance.attach_search_guidance(_INPUT, [parked], parked=True) == []


@pytest.mark.parametrize(
    "change",
    [{"content_sha256": "b" * 64}, {"tombstoned_at": "2000-01-01T00:00:00"}],
    ids=["replaced-same-version", "tombstoned"],
)
@pytest.mark.parametrize("parked", [False, True])
async def test_a_shared_hit_is_dropped_when_its_head_is_no_longer_current(
    monkeypatch, change, parked
):
    head = {"version": 42, "content_sha256": "a" * 64}
    heads = {"row": head}

    async def shared_heads(org, keys):
        return {("n", _KEY[-1]): heads["row"]}

    monkeypatch.setattr(guidance, "shared_guidance_heads", shared_heads)
    hit = _hit()
    hit._row_identity = ("_shared", "-", "-")
    # The live pass records the served digest; a parked page restores it.
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    served = search_pages.unparked(search_pages.parked_row(hit)) if parked else hit
    assert served is not None
    heads["row"] = dict(head, **change)
    assert await guidance.attach_search_guidance(_INPUT, [served], parked=parked) == []
    heads["row"] = dict(head)
    assert await guidance.attach_search_guidance(_INPUT, [served], parked=parked) == [served]


async def test_unchanged_superseded_anchor_hit_survives_a_handle_only_continuation(monkeypatch):
    """An anchor hit read under `include_superseded` keeps the status its row had, so the
    continuation (whose request does not repeat the flag) serves it while the row is unchanged."""
    head = _head(status="superseded")

    async def heads(keys):
        return {_KEY: head}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    served = MemorySearchInput(org="o", namespace="n", query="deploy", include_superseded=True)
    hit = _hit()
    hit.source = "anchor"
    hit.status = "superseded"
    await guidance.attach_search_guidance(served, [hit], snapshot_only=True)
    parked = search_pages.unparked(search_pages.parked_row(hit))
    assert parked is not None and parked.status == "superseded"
    assert await guidance.attach_search_guidance(_INPUT, [parked], parked=True) == [parked]
    # A hit parked without its status (the anchor pool did not select it) is dropped.
    parked.status = ""
    assert await guidance.attach_search_guidance(_INPUT, [parked], parked=True) == []


@pytest.mark.asyncio
async def test_key_match_superseded_hit_survives_a_handle_only_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key-match arm's own hit, as that arm builds it, carries its row's status through
    the parked page, so an unchanged superseded row stays served."""
    import server.core.ch as ch_mod
    from server.memory.app.search.key_match import _run_key_match_pool

    row = {
        "memory_key": _KEY[-1],
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "version": 42,
        "status": "superseded",
        "content_sha256": "a" * 64,
        "similarity": 0.7,
        "strength": 0.9,
    }

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [{"any_key": 1}] if "any_key" in sql else [row]

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head(status="superseded")}

    monkeypatch.setattr(ch_mod, "get_client", lambda: _CH())
    monkeypatch.setattr(guidance, "guidance_heads", heads)
    served = MemorySearchInput(
        org="o",
        namespace="n",
        agent="a",
        query="deploy notes",
        key_match_mode="always",
        include_superseded=True,
    )
    ctx = SimpleNamespace(
        input=served,
        all_hits=[],
        actual_work={},
        namespaces=["n"],
        query_vec=[0.1],
        embedder=SimpleNamespace(model_name="m"),
        endpoint=None,
        query_shape="",
        type_scope=None,
    )
    await _run_key_match_pool(ctx)
    (hit,) = ctx.all_hits
    assert hit.status == "superseded"
    await guidance.attach_search_guidance(served, [hit], snapshot_only=True)
    parked = search_pages.unparked(search_pages.parked_row(hit))
    assert parked is not None and parked.status == "superseded"
    assert await guidance.attach_search_guidance(_INPUT, [parked], parked=True) == [parked]


async def test_previous_build_cursor_cannot_give_folded_passage_parent_approval(monkeypatch):
    async def heads(keys):
        return {_KEY: _head()}

    async def states(org, rows):
        return ["not_applicable"] * len(rows)

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "guidance_code_states", states)
    monkeypatch.setattr(guidance, "guidance_source_states", states)
    parent = _hit()
    await guidance.attach_search_guidance(_INPUT, [parent])
    assert parent.use_guidance is not None
    assert parent.use_guidance.next_step == "follow_if_applicable"

    # The old ClickHouse cursor retained the identity and version but omitted chunk identity.
    cursor = _hit().model_dump()
    cursor.update(content_excerpt="folded passage", row_identity=["a", "u", "s"])
    hit = search_pages.unparked(cursor)
    assert hit is not None
    assert await guidance.attach_search_guidance(_INPUT, [hit], parked=True) == [hit]
    assert hit.content_excerpt == "folded passage"
    assert hit.use_guidance is not None
    assert hit.use_guidance.review == "unknown"
    assert hit.use_guidance.next_step == "validate_lead"


async def test_parked_hit_keeps_review_when_a_metadata_write_advances_the_version(monkeypatch):
    head = _head()

    async def heads(keys):
        return {_KEY: head}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    await guidance.attach_search_guidance(_INPUT, [hit], snapshot_only=True)
    parked = search_pages.unparked(search_pages.parked_row(hit))
    assert parked is not None
    head["version"] += 2
    assert await guidance.attach_search_guidance(_INPUT, [parked], parked=True) == [parked]
    assert parked.use_guidance is not None and parked.use_guidance.review == "human"


@pytest.mark.parametrize("matches", [True, False])
@pytest.mark.parametrize("as_bytes", [True, False])
async def test_fresh_vector_uses_current_review_only_for_matching_content(
    monkeypatch, matches, as_bytes
):
    from server.memory.app.retrieval.search import _fact_rows_to_hits
    from server.memory.app.search.vector_legs import _stamp_row_fields
    from server.memory.domain.search_types import SearchQuery

    async def heads(keys):
        return {_KEY: _head(version=43)}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    digest = ("a" if matches else "b") * 64
    (vector_hit,) = _fact_rows_to_hits(
        [
            {
                "memory_key": _KEY[-1],
                "memory_type": "semantic",
                "content_excerpt": "a deployed excerpt",
                "distance": 0,
                "rank_score": 1,
                "content_sha256": digest.encode() if as_bytes else digest,
            }
        ],
        SearchQuery(
            org="o",
            namespace="n",
            scope="private",
            agent="a",
            embedding_model="test",
            query_vec=[1.0],
            top_k=1,
        ),
        "0.0",
    )
    hit = _stamp_row_fields(vector_hit, _hit())
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    assert hit.use_guidance is not None
    assert hit.use_guidance.review == ("human" if matches else "unknown")
    assert hit._guidance_head_version == (43 if matches else 0)


def _shadow_hit() -> Any:
    """A fact leg's hit of a row of `n` stored in its derived shadow, as the wire serves it."""
    from server.memory.app.retrieval.search import _fact_rows_to_hits
    from server.memory.app.search.vector_legs import _stamp_row_fields
    from server.memory.domain.search_types import SearchQuery

    (leg_hit,) = _fact_rows_to_hits(
        [
            {
                "memory_key": _KEY[-1],
                "memory_type": "semantic",
                "content_excerpt": "a deployed excerpt",
                "distance": 0,
                "rank_score": 1,
                "version": 42,
                "content_sha256": "a" * 64,
                "namespace": "n~derived",
                "agent": "a",
                "user_id": "u",
                "session_id": "s",
            }
        ],
        SearchQuery(
            org="o",
            namespace="n",
            scope="private",
            agent="a",
            embedding_model="test",
            query_vec=[1.0],
            top_k=1,
        ),
        "0.0",
    )
    hit = _stamp_row_fields(leg_hit, _hit())
    hit.namespace = "n"
    return hit


_SHADOW_KEY = ("o", "n~derived", *_KEY[2:])


def _reader_holds(
    monkeypatch: pytest.MonkeyPatch, *label_sets: int, unheld: tuple[str, ...] = ()
) -> None:
    """The caller's label scope over `n`: the sets of its shadow it may read, and the
    removal entries of `n` it does not hold."""
    from server.core import label_scope

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=tuple(sorted(targets)),
            shadows={"n~derived": label_sets},
            unheld={"n": unheld} if unheld else {},
        )

    monkeypatch.setattr(label_scope, "scope", scope)


@pytest.mark.asyncio
async def test_a_labelled_hit_is_judged_by_its_head_in_the_derived_shadow(monkeypatch):
    """A labelled row is stored in its target's derived shadow and served under the
    target's name. The head read takes the namespace the leg read the row in, so the hit is
    served on the head of the row the leg admitted, and its receipt, which the run's record
    takes its namespaces from, names the shadow."""
    from server.memory.app.read_receipts import hit_item

    asked: list[tuple[str, ...]] = []

    async def heads(keys):
        asked.extend(keys)
        return {_SHADOW_KEY: _head(label_set_id=7)} if _SHADOW_KEY in keys else {}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    _reader_holds(monkeypatch, 7)
    hit = _shadow_hit()
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    assert asked == [_SHADOW_KEY]
    assert hit.use_guidance is not None and hit.use_guidance.review == "human"
    assert hit.model_dump()["namespace"] == "n"
    item = hit_item(hit, "n")
    assert item is not None and (item.namespace, item.version) == ("n~derived", 42)
    page = search_pages.unparked(search_pages.parked_row(hit))
    assert page is not None
    assert await guidance.attach_search_guidance(_INPUT, [page], parked=True) == [page]
    assert asked == [_SHADOW_KEY, _SHADOW_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "head"),
    [
        ((), {"label_set_id": 7}),
        ((8,), {"label_set_id": 7}),
        ((7,), {"label_set_id": 7}),
        ((7,), None),
    ],
)
async def test_a_parked_labelled_row_is_served_only_to_a_reader_its_label_admits(
    monkeypatch, held, head
):
    """A parked page is served to whoever sends its handle: each row's head is tested
    against the label condition of the caller reading the page, so a reader who does not
    hold the row's label set (another reader of the target, or one whose grant was revoked)
    gets none of it, and a row whose head is gone is not served."""

    async def heads(keys):
        return {_SHADOW_KEY: _head(**head)} if head is not None and _SHADOW_KEY in keys else {}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    _reader_holds(monkeypatch, *held)
    page = search_pages.unparked(search_pages.parked_row(_shadow_hit()))
    assert page is not None
    kept = await guidance.attach_search_guidance(_INPUT, [page], parked=True)
    assert kept == ([page] if 7 in held and head is not None else [])


_REMOVAL = "finance#0:default_label"


@pytest.mark.asyncio
@pytest.mark.parametrize("holds_removal", [True, False])
async def test_a_parked_target_row_carrying_a_removal_its_reader_lacks_is_not_served(
    monkeypatch, holds_removal
):
    """A row of the target itself is tested on its head too: one carrying a removal entry
    the reading caller does not hold is left out, by the page's head read and by the label
    test its counts take, and a reader the condition leaves no row of `n` out of passes
    with no head read for the label."""
    asked: list[tuple[str, ...]] = []

    async def heads(keys):
        asked.extend(keys)
        return {_KEY: _head(reach_removed=[_REMOVAL])} if _KEY in keys else {}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    _reader_holds(monkeypatch, unheld=() if holds_removal else (_REMOVAL,))
    page = search_pages.unparked(search_pages.parked_row(_hit()))
    assert page is not None
    assert await guidance.label_withheld(_INPUT, [page]) == (set() if holds_removal else {0})
    assert asked == ([] if holds_removal else [_KEY])
    kept = await guidance.attach_search_guidance(_INPUT, [page], parked=True)
    assert kept == ([page] if holds_removal else [])


@pytest.mark.asyncio
async def test_a_parked_shadow_row_whose_head_was_not_read_is_left_out(monkeypatch):
    """The label test alone, apart from the evidence a head gives: a row of a derived
    shadow whose head read failed is left out, and a row of the target is not."""
    _reader_holds(monkeypatch, 7)
    shadow, target = _shadow_hit(), _hit()
    keys = {0: _SHADOW_KEY, 1: _KEY}
    assert await guidance._label_denied(_INPUT, [shadow, target], keys, None) == {0}
    assert await guidance._label_denied(_INPUT, [shadow, target], keys, {}) == {0}

    async def heads(keys):
        raise RuntimeError("heads unreadable")

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    assert await guidance.label_withheld(_INPUT, [shadow, target]) == {0}


def _parked_leg_hit(source: str, stored: str, label: Any, **fields: Any) -> _MemorySearchHit:
    """A hit of a leg that reads no head of its own (a chunk, an observation, a record),
    of a row stored in `stored`, as a page parks and reads it back."""
    from server.memory.app.search.vector_legs import _stamp_row_fields
    from server.memory.domain.search_types import SearchHit

    key = f"{source}:s:0"
    leg_hit = SearchHit(
        memory_key=key,
        memory_type="episodic",
        content_excerpt="a deployed excerpt",
        distance=0.1,
        rank_score=0.9,
        source=source,
        row_namespace=stored,
        label=label,
        **fields,
    )
    wire = _MemorySearchHit(
        memory_key=key,
        memory_type="episodic",
        content_excerpt="a deployed excerpt",
        distance=0.1,
        similarity=0.9,
        source=source,
        namespace="n",
    )
    hit = search_pages.unparked(search_pages.parked_row(_stamp_row_fields(leg_hit, wire)))
    assert hit is not None
    return hit


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["chunk", "observation", "record"])
@pytest.mark.parametrize(
    ("stored", "label", "held", "unheld", "served"),
    [
        ("n~derived", (7, (), ()), (7,), (), True),
        ("n~derived", (7, (), ()), (8,), (), False),
        ("n~derived", None, (7,), (), False),
        ("n", (0, (_REMOVAL,), ()), (), (_REMOVAL,), False),
        ("n", (0, (_REMOVAL,), ()), (), (), True),
        ("n", (0, (), ()), (), (_REMOVAL,), True),
    ],
)
async def test_a_parked_hit_with_no_head_is_tested_on_its_own_label_columns(
    monkeypatch, source, stored, label, held, unheld, served
):
    """A chunk, an observation and a record hit name no head the page could read: each is
    tested on the label columns its leg read with the row, and one of a derived shadow
    whose leg read none is left out."""
    asked: list[tuple[str, ...]] = []

    async def heads(keys):
        asked.extend(keys)
        return {}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    _reader_holds(monkeypatch, *held, unheld=unheld)
    identity = {"identity": ("a", "u", "s")} if source != "record" else {}
    hit = _parked_leg_hit(source, stored, label, **identity)
    assert await guidance.label_withheld(_INPUT, [hit]) == (set() if served else {0})
    kept = await guidance.attach_search_guidance(_INPUT, [hit], parked=True, same_parked_scope=True)
    assert kept == ([hit] if served else [])
    assert not [k for k in asked if k[-1] == hit.memory_key], "no head of the hit's own key"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served", "review"), [("a" * 64, "human"), ("", "unknown"), ("b" * 64, None)]
)
async def test_a_tier_hit_inherits_review_only_when_the_served_body_is_the_reviewed_one(
    monkeypatch, served, review
):
    """A tier hit (recent_first) is read from the list; the authority's head at the same
    version may hold a replacement body. Review follows the body served, so a hit with no
    served digest has none, and one with another digest is not served."""

    async def heads(keys):
        return {_KEY: _head()}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    hit._row_content_sha256 = served
    hit.score_components = {"recent_first": 1.0}
    kept = await guidance.attach_search_guidance(_INPUT, [hit])
    if review is None:
        assert kept == []
    else:
        assert hit.use_guidance is not None and hit.use_guidance.review == review


@pytest.mark.parametrize("parked", [False, True])
async def test_a_live_shared_hit_stays_served_without_guidance_when_a_newer_head_holds_other_content(
    monkeypatch, parked
):
    """A re-promoted shared row is still the hit's own revision for a reader: the hit is
    kept, but the newer head's lifecycle is not read as its review."""
    head = {"version": 42, "content_sha256": "a" * 64}
    heads = {"row": head}

    async def shared_heads(org, keys):
        return {("n", _KEY[-1]): heads["row"]}

    monkeypatch.setattr(guidance, "shared_guidance_heads", shared_heads)
    hit = _hit()
    hit._row_identity = ("_shared", "-", "-")
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    served = search_pages.unparked(search_pages.parked_row(hit)) if parked else hit
    assert served is not None
    heads["row"] = {"version": 43, "content_sha256": "b" * 64}
    # A parked page keeps a fact body only while its head still serves it, as for a private row.
    kept = await guidance.attach_search_guidance(_INPUT, [served], parked=parked)
    assert kept == ([] if parked else [served])
    assert served.use_guidance is None or served.use_guidance.review == "unknown"
    heads["row"] = {"version": 42, "content_sha256": "b" * 64}
    assert await guidance.attach_search_guidance(_INPUT, [served], parked=parked) == []


@pytest.mark.parametrize("value", [{}, [], "", 0, False, None])
async def test_a_shared_head_hashes_the_body_the_embedding_digest_was_taken_from(
    monkeypatch, value
):
    import json

    from server.core.hashing import sha256_value
    from server.memory.store import shared

    row = {"namespace": "n", "memory_key": "k", "value": json.dumps(value), "version": 1}

    async def rows(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [row]

    monkeypatch.setattr(shared, "query_all_sliced", rows)
    monkeypatch.setattr(shared, "_default_client", lambda: None)
    heads = await shared.guidance_heads("o", [("n", "k")])
    assert heads[("n", "k")]["content_sha256"] == sha256_value(value)


@pytest.mark.parametrize(
    ("parked", "note"),
    [
        (False, "memory.search: guidance_heads_unread (OSError)"),
        (True, "memory.search: parked_hits_dropped (OSError)"),
    ],
)
async def test_a_head_read_that_fails_is_named_in_degraded(monkeypatch, parked, note):
    """Without its head a fresh hit keeps guidance from its own row and a parked hit is
    dropped; the answer names either."""
    from server.observability import degradations

    async def heads(keys):
        raise OSError("store unreachable")

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    degradations.begin()
    kept = await guidance.attach_search_guidance(_INPUT, [hit], parked=parked)
    assert kept == ([] if parked else [hit])
    assert degradations.current() == [note]


@pytest.mark.parametrize("kind", ["code", "source"])
async def test_an_evidence_state_read_that_fails_is_named_in_degraded(monkeypatch, kind):
    from server.observability import degradations

    async def heads(keys):
        return {_KEY: _head(source_class="external", source_resource_id="doc")}

    async def down(org, rows):
        raise TimeoutError

    async def known(org, rows):
        return ["unknown"]

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "guidance_code_states", down if kind == "code" else known)
    monkeypatch.setattr(guidance, "guidance_source_states", down if kind == "source" else known)
    hit = _hit()
    degradations.begin()
    assert await guidance.attach_search_guidance(_INPUT, [hit]) == [hit]
    assert hit.use_guidance is not None
    assert getattr(hit.use_guidance.freshness, kind) == "unknown"
    assert degradations.current() == [f"use_guidance: {kind}_state_unknown (TimeoutError)"]


_ASSISTANT = ["source:claude-code", "source_role:assistant"]


@pytest.mark.asyncio
async def test_stage_from_the_head(monkeypatch: pytest.MonkeyPatch) -> None:
    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head(tags=_ASSISTANT, verified_by="", pinned=0)}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    hit.memory_type = "preference"
    await guidance.attach_search_guidance(_INPUT, [hit])
    assert (hit.said_by, hit.stage) == ("assistant", "undecided")
    assert hit.use_guidance is not None and "stage_undecided" in hit.use_guidance.reasons

    async def pinned(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head(tags=_ASSISTANT, verified_by="", pinned=1)}

    monkeypatch.setattr(guidance, "guidance_heads", pinned)
    hit = _hit()
    hit.memory_type = "preference"
    await guidance.attach_search_guidance(_INPUT, [hit])
    assert (hit.said_by, hit.stage) == ("assistant", "decided")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("head", "stage"),
    [
        ({"memory_type": "semantic", "tags": ["decision:proposed"], "pinned": 1}, ""),
        ({"memory_type": "semantic", "tags": ["decision:proposed"]}, "undecided"),
        ({"memory_type": "preference", "tags": _ASSISTANT}, "decided"),
        ({"memory_type": "preference", "tags": _ASSISTANT, "verified_by": ""}, "undecided"),
    ],
    ids=["pinned", "proposed", "attested-preference", "assistant-preference"],
)
async def test_a_passage_of_a_long_memory_takes_the_stage_of_its_row(
    monkeypatch: pytest.MonkeyPatch, head: dict[str, Any], stage: str
) -> None:
    """Fails when a pack leaves out a pinned or attested long memory because the search
    found it by a passage, or serves an undecided one under the passage's own type."""

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head(**{"pinned": 0, **head})}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    hit.memory_type = "episodic"
    hit._chunk_typed = True
    hit._row_content_sha256 = ""
    hit._row_tags = tuple(head["tags"])
    await guidance.attach_search_guidance(_INPUT, [hit])
    assert (hit.stage, hit.memory_type) == (stage, "episodic")
    # The approval is the whole memory's: it says nothing of the passage.
    assert hit.use_guidance is not None and hit.use_guidance.review != "human"
    served, _ = serve_line.pack_hits([hit], [], ServeLine(), repo_tags=(), top_k=5)
    assert served == ([] if stage == "undecided" else [hit])


@pytest.mark.asyncio
async def test_a_passage_whose_memory_could_not_be_read_reads_as_a_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pack serves an assistant's undecided preference, found by a passage, as
    decided because the read of its row failed: the passage's own type is no rule's."""

    async def failed(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        raise TimeoutError

    monkeypatch.setattr(guidance, "guidance_heads", failed)
    for tags, stage in ((_ASSISTANT, "undecided"), (["source_role:user", *_ASSISTANT], "decided")):
        hit = _hit()
        hit.memory_type = "episodic"
        hit._chunk_typed = True
        hit._row_tags = tuple(tags)
        await guidance.attach_search_guidance(_INPUT, [hit])
        assert hit.stage == stage
        served, _ = serve_line.pack_hits([hit], [], ServeLine(), repo_tags=(), top_k=5)
        assert served == ([] if stage == "undecided" else [hit])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "stage"),
    [
        ({"tags": ["decision:proposed"]}, "undecided"),
        ({"tags": ["decision:proposed"], "pinned": 1}, "decided"),
        ({"tags": ["decision:proposed"], "content_sha256": "b" * 64}, "decided"),
        (None, "decided"),
    ],
    ids=["proposed", "pinned", "rewritten-since", "gone"],
)
@pytest.mark.parametrize("agent", ["a", "ci/bot"])
async def test_a_promoted_copy_takes_the_stage_of_its_source_for_a_pack_alone(
    monkeypatch: pytest.MonkeyPatch, source: dict[str, Any] | None, stage: str, agent: str
) -> None:
    """Fails when a pack is served the promoted copy of a decision nobody made, or loses one
    whose source a person pinned or that the copy no longer repeats. The copy names its
    source in one string, which a `/` in the agent leaves ambiguous."""
    promoted = (*_KEY[:2], agent, *_KEY[3:])
    asked: list[list[tuple[str, ...]]] = []

    async def shared_heads(org: str, keys: Any) -> dict[Any, Any]:
        head = {"version": 42, "content_sha256": "a" * 64, "promoted_from": ["/".join(promoted)]}
        return dict.fromkeys(keys, head)

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        asked.append(keys)
        row = {"memory_type": "decision", "verified_by": "", "pinned": 0}
        return {} if source is None else {promoted: _head(**{**row, **source})}

    monkeypatch.setattr(guidance, "shared_guidance_heads", shared_heads)
    monkeypatch.setattr(guidance, "guidance_heads", heads)
    for request, served in ((_INPUT, "decided"), (_pack_input(), stage)):
        hit = _copy_hit()
        await guidance.attach_search_guidance(request, [hit])
        assert hit.stage == served
    [read] = [keys for keys in asked if keys]  # a search reads no source
    assert promoted in read


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entries", "stage"),
    [
        (["o/n/only-three/fields"], "undecided"),
        (["elsewhere/n/a/u/s/k"], "undecided"),
        ([], "decided"),
    ],
    ids=["malformed", "another-org", "none"],
)
async def test_a_pack_leaves_out_a_copy_whose_source_no_key_names(
    monkeypatch: pytest.MonkeyPatch, entries: list[str], stage: str
) -> None:
    """Fails when a pack prints as decided a copy that names its source in a form no key can
    be read from. A copy that names none was promoted from no memory."""

    async def shared_heads(org: str, keys: Any) -> dict[Any, Any]:
        head = {"version": 42, "content_sha256": "a" * 64, "promoted_from": entries}
        return dict.fromkeys(keys, head)

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {}

    monkeypatch.setattr(guidance, "shared_guidance_heads", shared_heads)
    monkeypatch.setattr(guidance, "guidance_heads", heads)
    for request, served in ((_INPUT, "decided"), (_pack_input(), stage)):
        hit = _copy_hit()
        await guidance.attach_search_guidance(request, [hit])
        assert hit.stage == served


@pytest.mark.asyncio
@pytest.mark.parametrize("unread", ["shared_guidance_heads", "guidance_heads"])
async def test_a_pack_leaves_out_a_promoted_copy_it_could_not_judge(
    monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when a pack prints a copy as decided because the read of its row, or of the
    memory it was promoted from, failed."""

    async def shared_heads(org: str, keys: Any) -> dict[Any, Any]:
        head = {"version": 42, "content_sha256": "a" * 64, "promoted_from": ["/".join(_KEY)]}
        return dict.fromkeys(keys, head)

    async def failed(*_: Any) -> dict[Any, Any]:
        raise TimeoutError

    monkeypatch.setattr(guidance, "shared_guidance_heads", shared_heads)
    monkeypatch.setattr(guidance, unread, failed)
    for request, served in ((_INPUT, "decided"), (_pack_input(), "undecided")):
        hit = _copy_hit()
        await guidance.attach_search_guidance(request, [hit])
        assert hit.stage == served


@pytest.mark.asyncio
async def test_stage_from_row_tags_without_head(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        raise TimeoutError  # the head read timed out

    monkeypatch.setattr(guidance, "guidance_heads", no_heads)
    hit = _hit()
    hit.memory_type = "preference"
    hit._row_tags = _ASSISTANT
    await guidance.attach_search_guidance(_INPUT, [hit])
    assert (hit.said_by, hit.stage) == ("assistant", "undecided")
    # a hit whose tags nobody read stays unstaged
    hit = _hit()
    await guidance.attach_search_guidance(_INPUT, [hit])
    assert (hit.said_by, hit.stage) == ("", "")


_FLAG = {"ref": "#12", "kind": "pr", "state": "merged", "at": "2026-12-09T10:00:00Z", "cue": "w"}


@pytest.mark.asyncio
async def test_an_out_of_date_hit_carries_its_event_and_asks_for_a_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.domain.event_refs import EventFlag

    flag = EventFlag.model_validate(_FLAG)

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head()}

    async def flagged(org: str, rows: list[Any], **_: Any) -> list[Any]:
        return [flag] * len(rows)

    async def changed(org: str, rows: list[Any]) -> list[str]:
        return ["changed"] * len(rows)

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "guidance_event_flags", flagged)
    hit = _hit()
    await guidance.attach_search_guidance(_INPUT, [hit])
    assert hit.event == flag
    assert hit.use_guidance is not None and hit.use_guidance.next_step == "recheck_source"
    assert hit.use_guidance.reasons[0] == "event_recheck_needed"
    wire = hit.model_dump(mode="json")
    assert wire["event"]["ref"] == "#12" and wire["use_guidance"]["freshness"]["event"] == "closed"

    # a code recheck is named first, the event's after it
    monkeypatch.setattr(guidance, "guidance_code_states", changed)
    hit = _hit()
    await guidance.attach_search_guidance(_INPUT, [hit])
    assert hit.use_guidance is not None
    assert hit.use_guidance.reasons[:2] == ["code_recheck_needed", "event_recheck_needed"]


@pytest.mark.asyncio
async def test_a_hit_no_event_marks_keeps_todays_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head()}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit()
    await guidance.attach_search_guidance(_INPUT, [hit])
    wire = hit.model_dump(mode="json")
    assert "event" not in wire
    assert "event" not in wire["use_guidance"]["freshness"]
    assert "event_recheck_needed" not in wire["use_guidance"]["reasons"]


def test_rebuilt_guidance_keeps_the_event() -> None:
    from server.memory.domain.use_guidance import at_code_state, guidance_for_row, with_dispute

    base = guidance_for_row(_head(), code_state="fresh", event_state="closed")
    assert base.freshness.event == "closed" and base.next_step == "recheck_source"
    moved = at_code_state(base, "changed")
    assert moved.freshness.event == "closed"
    assert moved.reasons[:2] == ["code_recheck_needed", "event_recheck_needed"]
    disputed = with_dispute(base, "none", None)
    assert disputed.freshness.event == "closed" and disputed.next_step == "recheck_source"
    # an event never makes the guidance uncertain: it is no evidence the read lacks
    unread = guidance_for_row(_head(), code_state="fresh", event_state="unknown")
    assert unread.freshness.event == "not_applicable"


# ------------------------------------------------------------------ discussion facts


def _facts(**over: bool) -> Any:
    from server.memory.domain.use_guidance import DiscussionFacts

    base = {"unconfirmed": False, "flags_open": False, "source_gone": False}
    return DiscussionFacts(**(base | over))


_MINED = {"source_class": "extracted", "verified_by": "", "verified_sha256": ""}


def test_an_unconfirmed_meeting_decision_is_a_lead() -> None:
    """AC-T9: fails when a decision no person confirmed reads as one to follow, or when its
    reason comes before the rule's."""
    from server.memory.domain.use_guidance import guidance_for_row

    g = guidance_for_row(
        _head(**_MINED), code_state="fresh", discussion=_facts(unconfirmed=True, flags_open=True)
    )
    assert g.next_step == "validate_lead" and g.review == "none"
    named = [
        r
        for r in g.reasons
        if r in ("no_attestation", "discussion_unconfirmed", "check_flags_open")
    ]
    assert named == ["no_attestation", "discussion_unconfirmed", "check_flags_open"]


def test_a_kept_decision_whose_document_left_rechecks_no_source() -> None:
    """AC-T21: fails when a decision whose document the cascade removed asks for a source
    recheck it can never do, or when its reason is not named after the rule's."""
    from server.memory.domain.use_guidance import guidance_for_row

    confirmed = guidance_for_row(
        _head(), code_state="fresh", source_state="missing", discussion=_facts(source_gone=True)
    )
    assert confirmed.next_step == "follow_if_applicable"
    assert confirmed.reasons[:2] == ["human_review_current", "source_removed"]
    frozen = guidance_for_row(
        _head(**_MINED),
        code_state="fresh",
        source_state="missing",
        discussion=_facts(source_gone=True, unconfirmed=True),
    )
    assert frozen.next_step == "validate_lead"
    assert frozen.reasons[:3] == ["no_attestation", "discussion_unconfirmed", "source_removed"]
    for g in (confirmed, frozen):
        assert "source_recheck_needed" not in g.reasons and g.next_step != "recheck_source"
    # a missing source the cascade recorded no removal for is still rechecked
    missing = guidance_for_row(
        _head(), code_state="fresh", source_state="missing", discussion=_facts()
    )
    assert missing.next_step == "recheck_source" and "source_removed" not in missing.reasons


def test_a_kept_decision_whose_code_changed_still_asks_for_a_recheck() -> None:
    """Fails when a gone document hides a later caution: the decision's linked code
    changed, or a PR it names merged, after a person confirmed it."""
    from server.memory.domain.use_guidance import guidance_for_row

    gone = _facts(source_gone=True)
    changed = guidance_for_row(
        _head(), code_state="changed", source_state="missing", discussion=gone
    )
    assert changed.next_step == "recheck_source"
    assert changed.reasons[0] == "code_recheck_needed" and "source_removed" in changed.reasons
    closed = guidance_for_row(
        _head(), code_state="fresh", source_state="missing", event_state="closed", discussion=gone
    )
    assert (closed.next_step, closed.reasons[0]) == ("recheck_source", "event_recheck_needed")


def test_rebuilt_guidance_keeps_the_discussion_reasons() -> None:
    """Fails when a guidance decided again, from the model or from its dump, drops the
    decision's facts: each is read back from the reason it names."""
    from server.memory.domain.use_guidance import (
        UseGuidance,
        at_code_state,
        guidance_for_row,
        with_dispute,
    )

    facts = _facts(unconfirmed=True, flags_open=True, source_gone=True)
    base = guidance_for_row(
        _head(**_MINED), code_state="fresh", source_state="missing", discussion=facts
    )
    named = ["discussion_unconfirmed", "check_flags_open", "source_removed"]
    for again in (base, UseGuidance.model_validate(base.model_dump())):
        moved = at_code_state(again, "changed")
        assert moved.next_step == "recheck_source"
        assert [r for r in moved.reasons if r in named] == named
        assert "source_recheck_needed" not in moved.reasons
        disputed = with_dispute(again, "none", None)
        assert disputed.next_step == "validate_lead"
        assert [r for r in disputed.reasons if r in named] == named
    # a row that is no decision carries none of them
    plain = guidance_for_row(_head(**_MINED), code_state="fresh")
    assert not {"discussion_unconfirmed", "check_flags_open", "source_removed"} & set(plain.reasons)


def test_facts_of_reads_the_trust_fields() -> None:
    from server.memory.app.decision_trust import TrustFields, facts_of
    from server.memory.domain.review_state import Confirmation

    flag: Any = SimpleNamespace(reviewed=False)
    assert facts_of(None) is None
    lead = facts_of(TrustFields(origin="meeting", check_flags=[flag]))
    assert lead is not None and (lead.unconfirmed, lead.flags_open) == (True, True)
    assert lead.source_gone is False
    kept = facts_of(
        TrustFields(
            origin="chat",
            check_flags=[flag],
            source_gone=True,
            confirmation=Confirmation(state="corrected"),
        )
    )
    assert kept is not None
    assert (kept.unconfirmed, kept.flags_open, kept.source_gone) == (False, False, True)
    recorded = facts_of(TrustFields(origin="recorded"))
    assert recorded is not None and not recorded.unconfirmed


@pytest.mark.asyncio
async def test_a_meeting_decision_hit_is_guided_as_a_lead(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a search hit's guidance is decided without its decision's trust facts."""
    from server.memory.app.decision_trust import TrustFields

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {_KEY: _head(**_MINED)}

    async def trust(org: str, rows: list[dict[str, Any]], **_: Any) -> dict[str, TrustFields]:
        return {str(r["memory_id"]): TrustFields(origin="meeting") for r in rows}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "trust_fields", trust)
    hit = _hit()
    hit.memory_type = "decision"
    await guidance.attach_search_guidance(_INPUT, [hit])
    assert hit.origin == "meeting" and hit.use_guidance is not None
    assert hit.use_guidance.next_step == "validate_lead"
    assert "discussion_unconfirmed" in hit.use_guidance.reasons
