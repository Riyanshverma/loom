"""Every read op takes `reply_chars` and has a reply shape the transport fits it by; the
declared shapes name real input fields, a cut names a continuation (a parker's, the op's own
hook, or the replay an `offset` shape and a `ReplyResume` input make) unless its op counts
dropped rows (`NO_RESUME`), fits or pages itself (`FITS_ITSELF`, `PAGES_ITSELF`), is never
replayed (`NOT_REPLAYED`: it answers anew, its call carries a credential or its call is as
large as a page) or is never cut (`WHOLE_ONLY`), a relevance search never replays, no op that
replays reaches a model call however many calls down but through a ranking its cut pinned
(`REPLAYS_PINNED`), and the refusal words its next step by the bound that set the budget."""

from __future__ import annotations

import dataclasses
import functools
import inspect
import pkgutil
import re
import typing

import pytest

from server.core.errors import ReplyBudgetTooSmallError
from server.core.paths import REPO_ROOT
from server.core.read_envelope import RESUME_ARGS
from server.knowledge.app import session_search
from server.llm import client as llm_client
from server.memory.app import rerank
from server.memory.app.search.handler import handle_memory_search
from server.operations.base import MCP_HIDDEN
from server.operations.registry import ALL_OPERATIONS
from server.operations.reply_shape import (
    DEFAULT_SHAPE,
    NARROW_HINTS,
    OFFSET,
    REPLY_CHARS_WIRE_MAX,
    ReplyResume,
)
from server.settings import Settings
from server.transport.reply_budget import PARKERS, PINNERS, shape_of
from tests.unit._call_graph import Function, callees, calls_method, paths_to
from tests.unit._credential_fields import credential_fields
from tests.unit.tracked_files import tracked

BY_NAME = {op.name: op for op in ALL_OPERATIONS}
# The ops whose reply is never cut, each with why.
WHOLE_ONLY = {
    "audit.reads": "its `next` resumes after the page's last row, past any row a cut left out",
    "content.screen": "a host posts the `redacted` text as served, so a cut would post part of it",
    "erasure.speaker_preview": "a confirmation erases what the preview lists",
    "memory.chain": "its edges name its nodes, and its own boolean `cut` is the walk's",
    "namespace.plan_ontology": "an apply sent its `expect` writes what the plan previewed",
}
# The write ops that take `reply_chars` and ignore it, each with why.
WRITES_WITH_THE_FIELD = {
    "erasure.speaker_preview": "its preview is refused rather than served past the budget",
}
# The ops whose cut names no continuation: each counts the rows it dropped.
NO_RESUME = {"insights.query": "counts dropped rows"}
# The searches over all a namespace holds, or all the caller's namespaces hold: a cut parks
# the hits it left out, since a replay would run the retrieval again over content written
# between pages and repeat or skip a hit. An op that replays another ranked read is in
# `REPLAYS_A_COSTLY_READ`, with why its replay stands.
RELEVANCE_SEARCHES = ("search.query", "knowledge.search", "conversation.search", "memory.search")
# The parkers that park some answers only, each with the answers whose cut names no
# continuation: an answer at another time parks nothing, since a page reads each hit as
# it is now and cannot serve it as it was then, and a turn search under a token scoped
# below the namespace parks no turn.
_AT_ANOTHER_TIME = ("as_of", "known_as_of")
_PARKS_NONE_AT_ANOTHER_TIME = "an answer at another time (`as_of`, `known_as_of`) parks nothing"
PARKS_SOME = {
    **dict.fromkeys(
        ("search.query", "knowledge.search", "memory.search"), _PARKS_NONE_AT_ANOTHER_TIME
    ),
    "conversation.search": (
        "under a token scoped below the namespace, a page cannot keep a turn to the token's "
        "user, so the cut parks none"
    ),
    "code.search": (
        "a symbol route ranks no pool, a search of several namespaces keeps none and a "
        "deployment with cursors off stores none, so the cut of such an answer names no "
        "continuation"
    ),
}
# The read ops whose call may ask a model and whose cut parks what it left out, each with
# why it may ask: a page reads each item again by key under the caller's access then, and
# asks no model.
_SEARCH_MAY_ASK = "a memory search, which may ask a model"
ASKS_AND_PARKS = {
    "code.search": "may expand its query and pick among its hits with a model",
    "code.bisect_candidates": "may rerank its candidates with a model",
    "decision.precedents": f"ranks its precedents through {_SEARCH_MAY_ASK}",
    "memory.demonstrate": f"ranks its examples through {_SEARCH_MAY_ASK}",
    "procedure.match": f"ranks its procedures through {_SEARCH_MAY_ASK}",
}
# The read ops whose call may ask a model and whose cut parks nothing, each with why: a
# replay would pay, record and answer again, and a ranking the model sets can differ on
# each page.
ANSWERS_ANEW = {
    "memory.ask": "synthesizes its answer with a model and credits the memories it cites",
    "memory.brief": "answers through memory.ask",
    "code.ask": "may synthesize its answer with a model, and writes a search trace",
    "tracker.duplicate_check": "may rerank and judge its candidates with a model",
    "namespace.tune": "drafts entity types with a model under `draft_entity_types`",
    "context.pack": "its document section may rerank with a model",
    "memory.stack": "matches procedures on its `seed_query` through procedure.match",
}
# The read ops whose call carries a credential, each with why: a `next` repeats the call's
# arguments, so the reply would send the credential back and each page would use it again.
HOLDS_A_CREDENTIAL = {
    "code.repo.remote_branches": "its `access_token` reads a private remote",
    "tracker.source.inspect": "its `password` connects to the database it inspects",
}
# The read ops whose call is as large as a page, each with why: a `next` repeats the call's
# arguments, which would take most of each page.
REPEATS_A_LARGE_CALL = {
    "skill.check": "its `files` are the folder it checks, up to 256 files",
    "memory.instructions_plan": (
        "its `files` are the repository's instruction files, up to 8 of 256 KiB, whose lines "
        "a replay would embed again"
    ),
}
# The read ops whose call is never replayed: a cut of one falls where its reply is largest
# and names no continuation, and its shape names the fields that narrow it.
NOT_REPLAYED = {**ANSWERS_ANEW, **HOLDS_A_CREDENTIAL, **REPEATS_A_LARGE_CALL}
# The read ops whose call may ask a model and that continue by replaying it, each with
# why its replays ask none: a cut pins what the call ranked (`PINNERS`), and each replay
# reads it by key in place of the ranking, through a call `PINNED_CALLS` names.
REPLAYS_PINNED = {
    "code.context_pack": (
        "builds a task's briefing around a code.search, which may ask a model: a cut parks "
        "the search's hits, and each replay builds the briefing again from them"
    ),
}
# The calls toward a ranking that a replay of an op in `REPLAYS_PINNED` never makes, each
# with why: the scans of what a replay reaches do not follow them.
PINNED_CALLS = {
    (
        "server.code.app.context.handle_code_context_pack",
        "server.code.app.context._task_hits",
    ): "a replay sends the `page` its cut parked the search's hits in, read by key instead",
}
# The model clients: a call that reaches one asks a model. The reranker dispatcher calls
# a reranking model, a provider's or a local one, under the fast posture too.
MODEL_CLIENTS = (
    llm_client.get_llm_client,
    llm_client.get_llm_client_for_model,
    llm_client.get_llm_client_without_fallback,
    rerank.rerank,
)
# The calls toward a model client the scan does not follow, each with why the call asks no
# model on that path.
NO_MODEL_CALL = {
    (
        "server.memory.app.link_suggestions.model_missing",
        "server.memory.app.link_suggestions._client",
    ): "builds the suggestion model's client only to tell whether a key is set",
    (
        "server.tracker.app.loom_reads.similar",
        "server.memory.app.loom_search.handler.handle_search",
    ): (
        "sends a search that reads the knowledge section alone with the query rewrite off and "
        "no reranker (`similar_request`, pinned by tests/unit/test_tracker_loom_reads.py); the "
        "memory and tracker sections, which ask models, are not run"
    ),
}
# The ops that continue by replaying a read that costs more than a keyed read, each with
# why the replay stands: a page costs what the first call cost, an answer that changed
# between pages says `set_changed`, and a cache between pages would need a key bound to the
# caller and an erasure path. Each op that replays a ranked search (`RANKED_SEARCHES`) or
# an embedding call (`_embeds`) is one.
REPLAYS_A_COSTLY_READ = {
    "memory.recall": (
        "ranks turns by BM25 in one statement whose order ends on each turn's id, so a replay "
        "over the same turns ranks them alike"
    ),
    "knowledge.source.live": "reads the upstream resource again through its source worker",
    "knowledge.query": "runs its plan again over the datasets' live snapshots",
    "conversation.search_saved_messages": (
        "ranks one user's saved turns as conversation.search ranks turns, by words and by "
        "embedding, each leg ordered by score and then by time and fused in that order, so a "
        "replay over the same turns ranks them alike; it embeds the query again"
    ),
    "memory.search_trace": (
        "scores the vector leg alone, at most `top_k` rows in one statement whose order ends "
        "on the memory key, so a replay over the same rows ranks them alike; it embeds the "
        "query again"
    ),
    "namespace.search_categories": (
        "ranks the namespace's categories in one statement whose order ends on the category "
        "id, so a replay over the same categories ranks them alike; it embeds the query again"
    ),
    "tracker.similar": (
        "over a tracker database, fuses its legs in an order that ends on each item's source "
        "id, so a replay over the same items ranks them alike; it reads the tracker again, "
        "and its vector leg embeds the query text again unless the item's stored vector "
        "serves. On a binding over Loom's store, each page runs the knowledge search again "
        "and embeds the query again; the search orders its hits by `relevance_key`, which "
        "ends on no unique key, so a replay may reorder tied hits, and the page then says "
        "`set_changed`"
    ),
}
# The searches that rank what they read, which an op that replays one is listed for.
RANKED_SEARCHES = (handle_memory_search, session_search.search)


def _embeds(fn: Function) -> bool:
    """Whether `fn` calls an embedder (`embed`, `embed_many`), which a scan reaches through
    the value it calls (`calls_method`), other than as an embedder's own method (a provider
    over another, which a scan reaches through the class its factory names)."""
    own = fn.__module__.startswith("server.embedding.") and "." in fn.__qualname__
    return not own and calls_method(fn, ("embed", "embed_many"))


def _costly(fn: Function) -> bool:
    """Whether `fn` is a ranked search or an embedding call: an op that replays one is
    listed in `REPLAYS_A_COSTLY_READ`."""
    return fn in RANKED_SEARCHES or _embeds(fn)


# The ops that fit themselves to the budget and name what they left out in their own
# answer, with no continuation.
FITS_ITSELF = {
    name: "its own cursor or range reads on: it fits through the code reply's budget"
    for name in ("code.read", "code.diagram", "code.rename_plan")
}
# The ops that fit themselves and name the call that reads on in a `cut.next` of their
# answer, each with the reads they serve with none.
PAGES_ITSELF = {
    "knowledge.get": (
        "a read with `include_turns` pages its turns by `turns_cursor`, and a cut the "
        "transport still makes of it names no continuation"
    ),
    "live.query": (
        "each call's cut pages its stored rows by handle; a call cut only by its `max_rows`, "
        "or whose rows were not stored, names no `next`, and an answer still past its budget "
        "loses calls from the end with no continuation"
    ),
    "knowledge.catalog": (
        "every page it cuts names its `next`; a page still past its budget as the transport "
        "measures it is cut where it is largest, with no continuation"
    ),
}
# The shapes declared on the ops a client reads most, as the transport cuts them.
DECLARED = {
    "search.query": (
        "items",
        (
            "memory.results",
            "knowledge.results",
            "conversations.results",
            "tracker.results",
            "catalog.results",
            "live.results",
        ),
        ("top_k", "sections", "bodies", "fields", "snippet_chars"),
    ),
    "knowledge.search": (
        "items",
        ("results", "live.results"),
        ("top_k", "fields", "snippet_chars"),
    ),
    "memory.search": ("items", ("results",), ("top_k", "bodies")),
    "knowledge.list": ("items", ("rows",), ("limit",)),
    "ops.capabilities": ("items", ("ops",), ()),
    "insights.query": ("rows", ("rows",), ("limit", "sql")),
    "context.fetch": ("ranges", ("content",), ("limit", "pattern")),
    "knowledge.source.live": ("ranges", ("document.text",), ()),
    "knowledge.query": ("items", ("rows",), ("limit",)),
    "ops.incidents": ("items", ("incidents", "objectives"), ()),
    "session.brief_list": ("items", ("briefs",), ()),
    "knowledge.get": ("self", ("content",), ("chars", "lines", "fields")),
    "knowledge.outline": (
        "items",
        ("sections", "document_anchors", "document_marks", "anchor_warnings"),
        ("section_path", "include_children"),
    ),
    "skill.get": (
        "items",
        ("files", "unserved_files", "operations", "evidence", "history", "approvals"),
        ("include_files", "path", "history", "include_evidence"),
    ),
    "conversation.search": ("items", ("hits",), ("top_k",)),
    "code.search": ("items", ("results",), ("top_k", "token_budget", "bodies")),
    "code.bisect_candidates": ("items", ("candidates",), ("limit",)),
    "decision.precedents": ("items", ("precedents",), ("top_k",)),
    "memory.demonstrate": ("items", ("demonstrations",), ("k", "max_block_chars")),
    "procedure.match": ("items", ("matches",), ("top_k",)),
    "code.context_pack": ("items", ("lessons",), ("token_budget", "sections")),
    "code.read": ("self", (), ()),
    "code.diagram": ("self", (), ()),
    "code.rename_plan": ("self", (), ()),
    "audit.reads": ("whole", (), ("limit",)),
    "content.screen": ("whole", (), ("text",)),
    "erasure.speaker_preview": ("whole", (), ("namespaces",)),
    "memory.chain": ("whole", (), ("depth", "direction")),
    "namespace.plan_ontology": ("whole", (), ("only",)),
}


def test_every_read_op_takes_reply_chars_and_has_a_shape():
    for op in ALL_OPERATIONS:
        if not op.read_only:
            continue
        assert "reply_chars" in op.input_model.model_fields, op.name
        assert shape_of(op) is not None, op.name


def test_a_write_op_takes_reply_chars_only_for_a_named_reason():
    writes = {
        op.name
        for op in ALL_OPERATIONS
        if not op.read_only and "reply_chars" in op.input_model.model_fields
    }
    assert writes == set(WRITES_WITH_THE_FIELD)


def test_the_declared_shapes():
    for name, (kind, paths, narrow) in DECLARED.items():
        shape = BY_NAME[name].reply_shape
        assert shape is not None, name
        assert (shape.kind, shape.paths, shape.narrow) == (kind, paths, narrow), name


def test_only_the_listed_ops_are_served_whole():
    whole = {op.name for op in ALL_OPERATIONS if op.reply_shape and op.reply_shape.kind == "whole"}
    assert whole == set(WHOLE_ONLY)
    for name in whole:
        shape = BY_NAME[name].reply_shape
        assert shape is not None and shape.narrow and shape.resume is None, name
        assert name not in PARKERS, name
        assert "reply_chars" in BY_NAME[name].input_model.model_fields, name


def _resumes_by_offset(op) -> bool:
    shape = shape_of(op)
    return shape is not None and shape.resume == OFFSET


def test_a_cut_names_a_continuation_unless_its_op_is_listed_with_why():
    fitted = {op.name for op in ALL_OPERATIONS if shape_of(op) is not None}
    hooked = {
        op.name: op for op in ALL_OPERATIONS if op.reply_shape and callable(op.reply_shape.resume)
    }
    replayed = {op.name for op in ALL_OPERATIONS if _resumes_by_offset(op)}
    listed = {*PARKERS, *PAGES_ITSELF, *FITS_ITSELF, *WHOLE_ONLY, *NOT_REPLAYED}
    assert set(NO_RESUME) == fitted - set(hooked) - replayed - listed
    assert set(NO_RESUME) == {n for n in fitted if shape_of(BY_NAME[n]).kind == "rows"}
    assert set(NO_RESUME.values()) == {"counts dropped rows"}
    assert all(PAGES_ITSELF.values()) and all(FITS_ITSELF.values()) and all(NOT_REPLAYED.values())
    # A parker that parks some answers only says which it parks none of: each that takes
    # a time field parks none at another time, and the turn search none under a scope
    # below the namespace.
    timed = {
        name
        for name in PARKERS
        if set(_AT_ANOTHER_TIME) & set(BY_NAME[name].input_model.model_fields)
    }
    assert {n for n, why in PARKS_SOME.items() if why == _PARKS_NONE_AT_ANOTHER_TIME} == timed
    assert set(PARKS_SOME) - timed == {"conversation.search", "code.search"}
    assert set(PARKS_SOME) <= set(PARKERS) and all(PARKS_SOME.values())
    # A replay of a costly read is listed with why only while the op replays, and each op
    # that replays a ranked search or an embedding call is listed.
    costly = paths_to([BY_NAME[n].handler for n in replayed], _costly, skip=PINNED_CALLS)
    assert {n for n in replayed if BY_NAME[n].handler in costly} <= set(REPLAYS_A_COSTLY_READ)
    # The scan sees an embedding call the handler makes itself, through a value.
    assert BY_NAME["namespace.search_categories"].handler in costly
    assert set(REPLAYS_A_COSTLY_READ) <= replayed and all(REPLAYS_A_COSTLY_READ.values())
    # An op that pages itself fits itself, and types the cut it writes as the envelope's.
    for name in PAGES_ITSELF:
        op = BY_NAME[name]
        assert op.reply_shape is not None and op.reply_shape.kind == "self", name
        assert {"truncated", "cut"} <= set(op.output_model.model_fields), name
    # A resume hook's continuation also sets the answer's own cursor field.
    for name, op in hooked.items():
        assert op.reply_shape is not None and op.reply_shape.resume_field is not None, name
        field, argument = op.reply_shape.resume_field
        assert field in op.output_model.model_fields, name
        assert argument in op.input_model.model_fields, name


def test_a_derived_field_follows_a_part_the_shape_cuts():
    """A field rendered from a list's items, or from a text, is named under one of the
    shape's paths, so a cut that shortens the list or the text leaves it out."""
    derived = {
        op.name: op.reply_shape
        for op in ALL_OPERATIONS
        if op.reply_shape and op.reply_shape.derived
    }
    assert set(derived) == {
        "search.query",
        "memory.search",
        "knowledge.get",
        "knowledge.search",
        "memory.demonstrate",
    }
    for name, shape in derived.items():
        for path, fields in shape.derived:
            assert path in shape.paths and fields, name


def test_a_continuation_a_next_replaces_is_one_its_parker_reads_past():
    """A continuation of the answer's own that a cut leaves out only while the cut names a
    `next` is the knowledge section's page of a listing by date, whose parker parks the
    listing's cursor with the hits a cut drops, and a code search's cursor, which the cut's
    cursor into the same pool reads past."""
    replaced = {
        op.name: op.reply_shape.replaced_by_next
        for op in ALL_OPERATIONS
        if op.reply_shape and op.reply_shape.replaced_by_next
    }
    assert replaced == {
        "search.query": ("knowledge.cut",),
        "code.search": ("next_cursor", "has_more"),
    }
    assert set(replaced) <= set(PARKERS)


def _item_models(op, path: str) -> list[type]:
    """The models of the items the list at the top-level `path` of `op`'s answer holds."""
    annotation = op.output_model.model_fields[path].annotation
    held = (annotation, *typing.get_args(annotation))
    return [typing.get_args(a)[0] for a in held if typing.get_origin(a) is list]


# The item fields each call counts anew, by op, which a replay's digest leaves out.
PER_CALL = {"ops.incidents": ("age_s",), "session.brief_list": ("age_seconds",)}


def test_a_field_the_digest_leaves_out_is_an_item_field_of_a_replay():
    """A field each call counts anew is declared on an item of one of the lists of a shape
    that replays, so any other change between pages still says `set_changed`."""
    declared = {
        op.name: op.reply_shape.per_call
        for op in ALL_OPERATIONS
        if op.reply_shape and op.reply_shape.per_call
    }
    assert declared == PER_CALL
    for name, fields in declared.items():
        op = BY_NAME[name]
        shape = op.reply_shape
        assert shape.kind == "items" and shape.resume == OFFSET, name
        models = [model for path in shape.paths for model in _item_models(op, path)]
        assert all(any(f in m.model_fields for m in models) for f in fields), name


# The lists that hold one entry per item of a list the shape cuts, by op.
PAIRED = {"knowledge.query": (("rows", "row_ids"),)}


def test_a_paired_list_is_one_of_the_answer_beside_a_list_the_shape_cuts():
    """A list that holds an entry per item of another (a query's row ids) is paired with it
    on a shape that cuts that list, so no page parts an entry from its item."""
    declared = {
        op.name: op.reply_shape.paired
        for op in ALL_OPERATIONS
        if op.reply_shape and op.reply_shape.paired
    }
    assert declared == PAIRED
    for name, pairs in declared.items():
        op = BY_NAME[name]
        fields = op.output_model.model_fields
        for path, paired_list in pairs:
            assert op.reply_shape.kind == "items" and path in op.reply_shape.paths, name
            assert paired_list not in op.reply_shape.paths, name
            assert typing.get_origin(fields[paired_list].annotation) is list, name


def test_a_span_field_is_one_a_cut_of_the_paged_text_leaves_out():
    """A shape's `span` names a field of its op's answer, declared on each op that pages a
    text itself and on no other, and rendered from the text it pages, so a page the
    transport cuts in its text holds no span and reads as an answer its op did not page."""
    spans = {op.name: op for op in ALL_OPERATIONS if op.reply_shape and op.reply_shape.span}
    assert set(spans) == {n for n in PAGES_ITSELF if BY_NAME[n].reply_shape.paths}
    for name, op in spans.items():
        shape = op.reply_shape
        assert shape is not None and shape.span is not None and shape.paths, name
        assert shape.span in op.output_model.model_fields, name
        assert shape.span in dict(shape.derived).get(shape.paths[0], ()), name


def test_rows_have_no_continuation():
    for op in ALL_OPERATIONS:
        shape = shape_of(op)
        if shape is not None and shape.kind == "rows":
            assert shape.resume is None and op.name not in PARKERS, op.name


def test_every_narrow_name_is_an_input_field():
    for op in ALL_OPERATIONS:
        if op.reply_shape is None:
            continue
        for name in op.reply_shape.narrow:
            assert name in op.input_model.model_fields, (op.name, name)
    assert set(NARROW_HINTS) <= {n for op in ALL_OPERATIONS for n in op.input_model.model_fields}


def test_a_field_that_shortens_one_lists_items_names_a_list_the_shape_cuts():
    """Fails when `narrow_items` names a field the shape does not offer or a list it does not
    cut, or when a shape that offers `snippet_chars` does not say which list it shortens."""
    for op in ALL_OPERATIONS:
        if (shape := op.reply_shape) is None:
            continue
        shortens = dict(shape.narrow_items)
        assert set(shortens) <= set(shape.narrow), op.name
        assert set(shortens.values()) <= set(shape.paths), op.name
        assert ("snippet_chars" in shape.narrow) == ("snippet_chars" in shortens), op.name


def _offset_shape_problems(op) -> list[str]:
    """What breaks the offset rule for `op`: an `offset` shape exactly when its input takes
    `ReplyResume` (`knowledge.get`, which pages itself, takes it with no such shape), and
    never on a relevance search."""
    problems = []
    takes = issubclass(op.input_model, ReplyResume)
    if takes != _resumes_by_offset(op) and op.name != "knowledge.get":
        problems.append(f"{op.name}: offset shape and ReplyResume input disagree")
    if op.name in RELEVANCE_SEARCHES and (takes or _resumes_by_offset(op)):
        problems.append(f"{op.name}: a relevance search replays")
    return problems


def test_an_offset_shape_goes_with_a_resume_input_and_never_with_a_relevance_search():
    problems = [p for op in ALL_OPERATIONS for p in _offset_shape_problems(op)]
    assert problems == []
    assert issubclass(BY_NAME["knowledge.get"].input_model, ReplyResume)
    for name in RELEVANCE_SEARCHES:
        assert name in PARKERS, name


def test_an_offset_shape_on_a_relevance_search_is_caught():
    op = BY_NAME["memory.search"]
    assert op.reply_shape is not None
    seeded = dataclasses.replace(op, reply_shape=dataclasses.replace(op.reply_shape, resume=OFFSET))
    assert _offset_shape_problems(seeded) == [
        "memory.search: offset shape and ReplyResume input disagree",
        "memory.search: a relevance search replays",
    ]


@functools.cache
def _model_paths() -> dict[str, tuple[str, ...]]:
    """Each op that replays, answers anew or asks and parks whose handler reaches a model
    client, however many calls down (`tests/unit/_call_graph.py`), with the shortest chain
    of calls there, never through a call `NO_MODEL_CALL` or `PINNED_CALLS` names."""
    asks = {*ANSWERS_ANEW, *ASKS_AND_PARKS}
    ops = [op for op in ALL_OPERATIONS if _resumes_by_offset(op) or op.name in asks]
    skip = {*NO_MODEL_CALL, *PINNED_CALLS}
    found = paths_to([op.handler for op in ops], MODEL_CLIENTS, skip=skip)
    return {op.name: found[op.handler] for op in ops if op.handler in found}


def test_an_op_that_is_never_replayed_is_cut_with_no_continuation():
    """A replay runs the handler again with the call's arguments: an op whose call asks a
    model, carries a credential or is as large as a page is cut where its reply is largest
    with no continuation, and takes none of the continuation fields."""
    for name in NOT_REPLAYED:
        op = BY_NAME[name]
        shape = op.reply_shape
        assert shape is not None and shape.kind == "items" and not shape.paths, name
        assert shape.resume is None and name not in PARKERS, name
        assert shape.narrow or name in HOLDS_A_CREDENTIAL, name
        assert not issubclass(op.input_model, ReplyResume), name


def test_no_op_that_replays_reaches_a_model_call():
    """Fails when the handler of an op that replays reaches a model client, however many
    calls down: list the op in `ANSWERS_ANEW` with a shape that does not replay, or, when
    the path asks no model, its call in `NO_MODEL_CALL` with why."""
    paths = _model_paths()
    asks = {*ANSWERS_ANEW, *ASKS_AND_PARKS}
    assert {n: " -> ".join(p) for n, p in paths.items() if n not in asks} == {}
    # The scan sees the model call of each op that answers anew or asks and parks.
    assert set(ANSWERS_ANEW) | set(ASKS_AND_PARKS) <= set(paths)


def test_an_op_that_may_ask_a_model_and_parks_never_replays():
    """A cut of an op whose call may ask a model names the call that reads the items it
    left out by key, through the op's parker, never a replay of the call."""
    assert not set(ASKS_AND_PARKS) & set(ANSWERS_ANEW) and all(ASKS_AND_PARKS.values())
    for name in ASKS_AND_PARKS:
        op = BY_NAME[name]
        shape = op.reply_shape
        assert name in PARKERS and shape is not None and shape.kind == "items", name
        assert shape.paths and shape.resume is None, name
        assert not issubclass(op.input_model, ReplyResume), name


def test_an_op_whose_replay_is_pinned_reaches_a_model_only_through_a_call_it_skips():
    """An op that may ask a model and replays has a pin that its cut stores (`PINNERS`) and
    takes the `page` its replays send, and its handler reaches a model client only through
    a call `PINNED_CALLS` names, which no replay makes."""
    assert set(REPLAYS_PINNED) == set(PINNERS) and all(REPLAYS_PINNED.values())
    assert all(PINNED_CALLS.values())
    for name in REPLAYS_PINNED:
        op = BY_NAME[name]
        assert _resumes_by_offset(op) and issubclass(op.input_model, ReplyResume), name
        assert "page" in op.input_model.model_fields and name not in PARKERS, name
    handlers = [BY_NAME[name].handler for name in REPLAYS_PINNED]
    asked = paths_to(handlers, MODEL_CLIENTS, skip=NO_MODEL_CALL)
    assert all(handler in asked for handler in handlers)
    assert not set(_model_paths()) & set(REPLAYS_PINNED)


def test_each_call_the_model_scan_skips_is_one_the_caller_makes():
    for caller, callee in {**NO_MODEL_CALL, **PINNED_CALLS}:
        made = callees(inspect.unwrap(pkgutil.resolve_name(caller)))
        assert inspect.unwrap(pkgutil.resolve_name(callee)) in made, caller


def test_no_replayed_call_carries_a_credential():
    """A `next` repeats every argument its call sent: an op whose input carries a
    credential never replays, so no reply sends the credential back."""
    holding = {
        op.name
        for op in ALL_OPERATIONS
        if "reply_chars" in op.input_model.model_fields and credential_fields(op.input_model)
    }
    assert holding == set(HOLDS_A_CREDENTIAL)
    replayed = [op for op in ALL_OPERATIONS if issubclass(op.input_model, ReplyResume)]
    assert [op.name for op in replayed if credential_fields(op.input_model)] == []


def test_a_whole_op_takes_no_resume_fields():
    for name in WHOLE_ONLY:
        assert not issubclass(BY_NAME[name].input_model, ReplyResume), name
        assert name not in NO_RESUME, name


def test_the_continuation_fields_are_hidden_from_mcp_listings():
    """The listing test (`test_mcp_listing_budget.py`) leaves every `MCP_HIDDEN` field out
    of each listed tool's schema: a `cut.next` alone sends these."""
    for op in ALL_OPERATIONS:
        if issubclass(op.input_model, ReplyResume):
            for name in RESUME_ARGS:
                assert op.input_model.model_fields[name].json_schema_extra == MCP_HIDDEN
    # A read at a past time names what its position counts, as only a `cut.next` sends it.
    unit = BY_NAME["knowledge.get"].input_model.model_fields["reply_unit"]
    assert unit.json_schema_extra == MCP_HIDDEN


# The top-level lists of a lead shape's answer that its cut leaves whole, each of short
# names or numbers; every other list is one of its paths, so a cut can shorten every list
# that grows with the data.
UNCUT_LISTS = {
    "knowledge.outline": {"section_chunk_idxs", "repositories"},
    "skill.get": {"contributors"},
    "code.context_pack": set(),
}


def test_a_lead_is_a_text_served_before_the_items_of_an_offset_shape():
    leads = {op.name: op for op in ALL_OPERATIONS if op.reply_shape and op.reply_shape.lead}
    assert set(leads) == set(UNCUT_LISTS)
    for name, op in leads.items():
        shape = op.reply_shape
        assert shape is not None and shape.kind == "items" and shape.resume == OFFSET, name
        fields = op.output_model.model_fields
        assert set(shape.lead) <= fields.keys(), name
        lists = {
            key for key, field in fields.items() if typing.get_origin(field.annotation) is list
        }
        assert lists - set(shape.paths) == UNCUT_LISTS[name], name


def test_a_read_op_with_no_declared_shape_takes_the_measured_default():
    for name in ("memory.get", "memory.recall", "audit.list"):
        assert BY_NAME[name].reply_shape is None
        assert shape_of(BY_NAME[name]) is DEFAULT_SHAPE
    assert DEFAULT_SHAPE.kind == "items" and DEFAULT_SHAPE.paths == ()
    assert DEFAULT_SHAPE.resume == OFFSET
    declared_items = [
        op.name for op in ALL_OPERATIONS if op.reply_shape and op.reply_shape.kind == "items"
    ]
    # A declared `items` shape names its paths, but that of an op that is never replayed,
    # which is cut where its reply is largest, as the default is, and the default itself
    # with what the answer holds beside its rows (`spare`).
    for name in declared_items:
        shape = BY_NAME[name].reply_shape
        assert shape is not None
        default = dataclasses.replace(shape, spare=(), spare_left_out="") == DEFAULT_SHAPE
        assert shape.paths or name in NOT_REPLAYED or default, name


def test_the_wire_maximum_is_the_ceiling_setting_maximum():
    field = Settings.model_fields["mcp_reply_max_chars"]
    bounds = {type(m).__name__: m for m in field.metadata}
    assert bounds["Le"].le == REPLY_CHARS_WIRE_MAX
    assert bounds["Ge"].ge == 8_000
    assert field.default == 48_000


@pytest.mark.parametrize(
    ("bound_by", "retry"),
    [("call", True), ("connection", False), ("transport_ceiling", False)],
)
def test_the_refusal_offers_a_larger_reply_chars_only_when_the_call_set_the_budget(bound_by, retry):
    refused = ReplyBudgetTooSmallError(
        min_reply_chars=9_100, bound_by=bound_by, chars=4_000, narrow=("top_k", "bodies")
    )
    step = refused.extra["next_step"]
    assert ("Retry with reply_chars of at least 9100" in step) is retry
    assert "with top_k or bodies" in step
    assert refused.message.endswith(step)
    assert refused.status_code == 422 and refused.code == "VALIDATION_FAILED"
    assert refused.extra["min_reply_chars"] == 9_100
    assert refused.extra["bound_by"] == bound_by


def test_a_refusal_with_nothing_to_narrow_says_narrow_the_call():
    refused = ReplyBudgetTooSmallError(
        min_reply_chars=100, bound_by="connection", chars=50, narrow=()
    )
    assert refused.extra["next_step"].startswith("Narrow the call;")
    assert refused.extra["narrow"] == []


def test_no_module_names_the_retired_reply_constant():
    retired = re.compile(r"(?<![A-Z_])MCP_REPLY_MAX" + "_CHARS")
    listed = tracked("server", "sdk", "integrations", "docs")
    sources = [name for name in listed if name.endswith((".py", ".ts", ".md", ".json"))]
    assert sources, "no tracked source was listed"
    for name in sources:
        text = (REPO_ROOT / name).read_text(encoding="utf-8", errors="ignore")
        assert not retired.search(text), name
