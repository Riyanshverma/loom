"""Request bodies built from an op's input model, and the answer without what was sent,
for the integration walks that send every op: the cross-principal leakage suite, the walk
of read ops that must answer below 500 and the role census (`test_new_op_roles.py`)."""

from __future__ import annotations

import json
import typing
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.memory.api.models_session_brief import SessionBriefGetInput

# Response fields that echo the request's own query text; not a leak.
_ECHO_KEYS = {
    "query",
    "question",
    "queries",
    "embedded_queries",
    "rewritten_query",
    "sub_queries",
    "original_query",
    "query_text",
    "seed_entity",
    "entity",
    # memory.recall tokenises the caller's own query into the response
    "query_tokens",
}


class _Seed:
    def __init__(self, org: str, ns_a: str, ns_b: str) -> None:
        self.org, self.ns_a, self.ns_b = org, ns_a, ns_b
        self.nonces: list[str] = []
        self.keys: list[str] = []
        self.memory_ids: list[str] = []
        self.entity = ""
        self.value_text = ""
        # Canary rows in the blacklist / erasure / grants planes (empty when the seed
        # could not write one; the payload hints then fall back to random ids).
        self.pattern_id = ""
        self.erasure_id = ""
        self.ns_c = ""  # the throwaway namespace the erasure canary targets
        # Canaries in the conversation, run, working-memory and policy planes.
        self.thread_id = ""
        # The declared column and the source name of the canary schema check.
        self.schema_check_nonces: tuple[str, str] = ("", "")
        self.run_id = ""
        # A correction opened on a run whose id holds a nonce, and that run.
        self.correction_run = ""
        self.correction_id = ""
        # A second correction, cancelled with a reason that holds a nonce.
        self.cancelled_correction_id = ""
        # A third correction, closed with a change plan whose value holds a nonce.
        self.planned_correction_id = ""
        # A fourth correction, left open past its idle limit: the worklist lists it as
        # interrupted by its id, which the walk looks for as it looks for a nonce.
        self.interrupted_correction_id = ""
        # The memory the canary run read: its key holds a nonce.
        self.read_key = ""
        # A memory under stewardship that was never reviewed: its key holds a nonce.
        self.review_key = ""
        # An open `incorrect` report on that memory, which the worklist names by its key.
        self.report_id = ""
        # A name two namespace-wide definitions of namespace A disagree on, folded as a
        # dispute names it: it holds a nonce.
        self.dispute_name = ""
        # A skill of namespace A with an open draft: its name holds a nonce.
        self.draft_skill = ""
        self.policy_id = ""
        # A session brief canary.
        self.brief_key = ""
        # The conversation turn's nonce, which the adversarial conversation
        # search queries with.
        self.conversation_nonce = ""
        # Canaries in the task, profile, offload, decision and schema planes.
        self.inbox = ""
        self.task_id = ""
        # A question asked on a run of namespace A, with a nonce in every text field.
        self.question_id = ""
        self.question_inbox = ""
        self.blob_key = ""
        # The saved-message canary's conversation and message.
        self.saved_conversation_id = ""
        self.saved_message_id = ""
        # The knowledge canary's address and text, which a citation names and quotes.
        self.document_uri = ""
        self.document_text = ""
        # A proposal in namespace A that cites a document whose address holds a nonce.
        self.cited_uri = ""
        self.cited_key = ""
        # A served fact of namespace A that cites a deleted document whose address holds
        # a nonce: the address `curator.status` names beside the fact. The fact's key
        # holds a nonce of its own, which the worklist lists as changed evidence.
        self.stale_cited_uri = ""
        self.stale_cited_key = ""
        # A pending answer the curator drafted in namespace A: its key holds a nonce.
        self.answer_draft_key = ""
        # The agent one memory of namespace A is written under: its name holds a nonce,
        # for the reads that list who writes.
        self.agent_canary = ""
        # That memory's key: a nonce, then a long hex run, which the audit samples as a
        # hash-shaped key.
        self.hash_key = ""
        # The same memory, reported as harmful, which the curator's status lists by key.
        self.flagged_memory_id = ""
        # The ends of a path that exists in namespace A only through `path_mid`. A path
        # read echoes the ends it was asked for, so they hold no nonce; the names here
        # stand in for a seed that wrote no path.
        self.path_ends: tuple[str, str] = ("canary-a", "canary-b")
        # The entity between the two ends: its name holds a nonce.
        self.path_mid = ""

    def leaked(self, text: str) -> list[str]:
        """Nonces present anywhere in a response body EXCEPT in fields that
        echo the caller's own query — an echo is not a leak, a hit is."""
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            low = text.lower()
            return [n for n in self.nonces if n in low]
        found: set[str] = set()

        def walk(node: Any, key: str = "") -> None:
            if key in _ECHO_KEYS:
                return
            if isinstance(node, dict):
                for k, v in node.items():
                    walk(v, str(k))
            elif isinstance(node, list):
                for v in node:
                    walk(v, key)
            elif isinstance(node, str):
                low = node.lower()
                found.update(n for n in self.nonces if n in low)

        walk(data)
        return sorted(found)


def _post(base: str, token: str, op: str, payload: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=payload, headers={"Authorization": f"Bearer {token}"})


def unsent(r: httpx.Response, sent: dict[str, Any]) -> dict[str, Any]:
    """The answer without the fields the caller sent, which it may echo: comparing the
    answers for a real id and a random one on the rest shows a field that names the row."""
    return {k: v for k, v in r.json().items() if k not in sent}


def answer_but_ids(r: httpx.Response, ids: dict[str, str]) -> dict[str, Any]:
    """`unsent`, with each id of `ids` that a message names written as its field: a refusal
    that repeats the id it was asked for reads the same for a real id and a random one."""
    text = json.dumps(unsent(r, ids))
    for field, row_id in ids.items():
        text = text.replace(row_id, f"<{field}>")
    return dict(json.loads(text))


def _synth_payload(model: type, *, seed: _Seed, namespace: str) -> dict[str, Any] | None:
    """Minimal body for an input model, pointing every reference at tenant
    A's data. None when a required field cannot be synthesised."""
    hints: dict[str, Any] = {
        "org": seed.org,
        "namespace": namespace,
        "agent": "a",
        "target_namespace": namespace,
        "source_namespace": seed.ns_a,
        "memory_key": seed.keys[0],
        "memory_keys": seed.keys[:2],
        "memory_id": seed.memory_ids[0],
        "memory_ids": seed.memory_ids[:2],
        "query": seed.value_text,
        "question": seed.value_text,
        "text": seed.value_text,
        "seed_entity": seed.entity,
        "entity": seed.entity,
        "subject": seed.entity,
        # grants.resolve: one person to look up, so its model accepts the body.
        "subjects": ["canary@example.com"],
        "entities": [seed.entity],
        # The two ends of tenant A's canary path, which meet only at its middle entity.
        "entity_a": seed.path_ends[0],
        "entity_b": seed.path_ends[1],
        "prefix": "canary",
        "memory_key_prefix": "canary",
        "schema_name": "canary_schema",
        "record_id": str(uuid.uuid4()),
        "key": seed.keys[0],
        "name": "canary",
        "tag": "canary",
        "tags": ["canary"],
        "from_memory_key": seed.keys[0],
        "to_memory_key": seed.keys[1],
        "erasure_id": seed.erasure_id or str(uuid.uuid4()),
        # A words-kept-out entry's id: `sx_` and 12 hex characters.
        "entry_id": "sx_" + "0" * 12,
        "file": "canary.py",
        "path": "canary.py",
        # A commit is 40 lower-case hex characters.
        "base_commit": "a" * 40,
        "ranges": ["canary.py:1-2"],
        "session_id": "-",
        "user_id": "-",
        "pattern_id": seed.pattern_id or str(uuid.uuid4()),
        "from_agent": "a",
        "scope_value": seed.ns_c or namespace,
        "requester": "alice",
        # Point the conversation / run / working-memory / policy reads at tenant A's canaries
        "thread_id": seed.thread_id or "canary-thread",
        "run_id": seed.run_id or "run-canary",
        # The canary correction and the run it was opened on.
        "inputs": [f"run:{seed.correction_run or 'run-canary'}"],
        "correction_id": seed.correction_id or f"cor-{'0' * 20}-01",
        "policy_id": seed.policy_id or "canary-policy",
        "block_key": "scratchpad",
        "block_keys": ["scratchpad"],
        "operation": "memory.set",
        "pattern": seed.nonces[0] if seed.nonces else "canary",
        "candidate_id": str(uuid.uuid4()),
        "queue_ids": [uuid.uuid4().hex],
        "inbox": seed.inbox or "canary-inbox",
        "task_id": seed.task_id or str(uuid.uuid4()),
        "blob_key": seed.blob_key or "canary-blob",
        "label": "canary",
        "conversation_id": seed.saved_conversation_id or "canary",
        "message_ids": [seed.saved_message_id or "m1"],
        # Source worker setup names a profile by its opaque worker id and digest.
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "expected_generation": "0",
        # A worker account is named by the opaque id and generation its operator gave.
        "connection_id": str(uuid.uuid4()),
        "connection_generation": "1",
        # A citation of tenant A's canary document, with the canary's own text as the quote.
        "citations": [
            {
                "ref": {"namespace": seed.ns_a, "key": seed.document_uri or "canary", "version": 1},
                "quote": seed.document_text or seed.value_text,
            }
        ],
        # A worker source names its exact resources, and its registration the preview's
        # fingerprint.
        "selection": [{"type": "resource", "id": "canary"}],
        "fingerprint": "a" * 64,
        # The canary memory tenant A put under stewardship.
        "target_kind": "memory",
        "target_key": seed.keys[0],
        # Two versions of the canary memory, as decimal text.
        "baseline": "1",
        "compared": "2",
    }
    if "since" in model.model_fields and model.model_fields["since"].is_required():
        # A window that opens an hour before the call: the walk reaches an op that needs one.
        hints["since"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    if model is KnowledgeGetInput:
        # knowledge.get needs `source_uri` or `items`: read tenant A's canary document.
        hints["source_uri"] = seed.document_uri or "canary"
    if model is SessionBriefGetInput:
        # Without a key, a session or a project it is refused: read tenant A's canary brief.
        hints["brief_key"] = seed.brief_key
    if "identifiers" in model.model_fields:
        # erasure.speaker_preview: one person, by email, in the namespace probed.
        hints["namespaces"] = [namespace]
        hints["identifiers"] = {"emails": ["canary@example.com"]}
        # Its optional selection is the preview's own, not a worker source's resources.
        del hints["selection"]
    out: dict[str, Any] = {}
    for fname, field in model.model_fields.items():
        literal = typing.get_args(field.annotation)
        # A hint that is not one of a Literal field's values would only be refused.
        if fname in hints and (
            typing.get_origin(field.annotation) is not typing.Literal or hints[fname] in literal
        ):
            out[fname] = hints[fname]
            continue
        if not field.is_required():
            continue
        ann = field.annotation
        origin = typing.get_origin(ann)
        args = typing.get_args(ann)
        if ann is str:
            out[fname] = "canary"
        elif ann is int:
            out[fname] = 1
        elif ann is float:
            out[fname] = 1.0
        elif ann is bool:
            out[fname] = False
        elif origin in (list, tuple) or ann is list:
            out[fname] = []
        elif origin is dict or ann is dict:
            out[fname] = {}
        elif origin is typing.Literal and args:
            out[fname] = args[0]
        elif origin is typing.Union or str(origin) == "types.UnionType":
            non_none = [a for a in args if a is not type(None)]
            if str in non_none:
                out[fname] = "canary"
            elif non_none and typing.get_origin(non_none[0]) is typing.Literal:
                out[fname] = typing.get_args(non_none[0])[0]
            else:
                return None
        else:
            return None
    return out


def phantom_seed(org: str, namespace: str) -> _Seed:
    """A tenant that stored nothing: every reference the synthesiser builds
    points at a row that does not exist, which is what a purged namespace
    looks like to its owner."""
    tok = uuid.uuid4().hex[:8]
    s = _Seed(org, namespace, namespace)
    s.keys = [f"phantom_{tok}_0", f"phantom_{tok}_1"]
    s.memory_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    s.entity = f"phantom{tok}"
    s.value_text = f"phantom {tok} text"
    return s
