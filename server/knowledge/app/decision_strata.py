"""knowledge.suites.decision_sample: a namespace's deployment decision stratum
(docs/features/memory/decision-strata.md).

A namespace admin, the measurement owner, draws one task at a time by a stated rule,
recorded with the task: per origin, a precision sample of mined decisions and a labelling
sample of documents, each origin by its own first rows in the seeded hash order, so a
small origin is never crowded out by a large one. The documents are drawn from the
documents alone, never from what the miner made of them, so the sample is fixed before
any miner output is shown. A sampled document of the namespace itself takes up to
`LINKED_MAX` documents linked to it into its set; a document read through its own list
(a mirror's) is drawn alone. A rolling source's items are never drawn: they expire within
its window, and so would their labels (`drawn_from`); nor is a document holding a
detected hidden passage, which a report never scores (`ds.hides_passages`).

Both samples are drawn from what the caller's own read serves: a document the caller's
label condition leaves out, or a copy a read withholds (`copy_freshness`), is not drawn,
nor is a decision first said in one or whose record the caller's read does not return. A
reply names an item by reference and only when the reader's own read admits it: an item
of the namespace when the reader's label condition admits its document, a per-item item
when the reader's access list admits its copy now, the exact-address check a get of a
mirrored copy runs, whose proof the reply's publication checks again, and a decision
also when the reader's read returns its record. The rest are counted in
`hidden_items`. A per-item item reads as the namespace with `access:
per_item`, never as its mirror.

A report scores the task against the decision quality gate, per origin and per source:
precision from the people's reviews of the precision sample, recall from the labelled
documents' settled gold, each figure with its interval. Its latest is stored with the task
and read back by `get`. It writes nothing else: whether mining stays on is the admin's
call.

Every write waits until every live process runs `DECISION_STRATA_MIGRATION`: an older
process's erasure and privacy purge have no step for the table.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from server.auth import machines
from server.auth.context import current_auth
from server.core import ch_params, leases
from server.core.ch import get_client
from server.core.datetimes import (
    as_aware_utc,
    naive_utc_now_ms,
    naive_utc_now_seconds,
    to_naive_utc,
)
from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS, STRATUM_ORIGINS
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_decision_strata import (
    DecisionSampleInput,
    DecisionSampleOutput,
    OriginFigures,
    OriginProgress,
    SampledItemOut,
    SampleRuleIn,
    SourceFigures,
)
from server.knowledge.app import copy_freshness
from server.knowledge.app.document_reads import known_documents
from server.knowledge.domain import addresses, rolling
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain import sources as source_rules
from server.knowledge.domain.decision_strata import (
    DECISION_STRATA_MIGRATION,
    LINKED_MAX,
    ORIGIN_KEYS,
    SEED_MAX,
    TASK_DAYS,
    WINDOW_DAYS_DEFAULT,
    WINDOW_DAYS_MAX,
    SampleRule,
    progress_counts,
    rule_from_json,
    rule_text,
    rule_to_json,
    sampled_id,
)
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import decision_strata as store
from server.knowledge.store import documents
from server.knowledge.store.discussion_turns import turn_maps_many
from server.knowledge.store.mirrors import mirrors_of
from server.knowledge.store.sources import list_sources
from server.memory.app import decision_sample
from server.memory.app.provenance import writer_actor
from server.memory.domain.lineage import origin_of
from server.memory.domain.provenance import source_class_for

# not a setting: the links read per sampled document, of which the first LINKED_MAX live
# documents of mining sources not drawn already join its set
LINKS_READ: Final = 32
# not a setting: how long one draw's reads and insert may take under its namespace's
# claim, whose TTL is sized for it (`leases.claim_ttl_s`); each statement is bound to
# `leases.statement_bound` of that TTL
DRAW_WORK_S: Final = 48.0


async def require_fleet() -> None:
    """503 `rollout_incomplete` until every live replica runs `DECISION_STRATA_MIGRATION`:
    an older replica's erasure and privacy purge have no step for loom.decision_strata."""
    await machines.require_fleet(get_client(), DECISION_STRATA_MIGRATION)


async def handle_decision_sample(input: DecisionSampleInput) -> DecisionSampleOutput:
    if input.action == "draw":
        return await draw(input)
    row = await (close(input) if input.action == "close" else _named_task(input))
    if row is None:
        return DecisionSampleOutput(
            state="none", public_default_origins=list(RELEASED_DEFAULT_ORIGINS)
        )
    if input.action == "report":
        return await report(input, row)
    return await get(input, row)


def sample_audit_subject(input: DecisionSampleInput, response: dict[str, Any]) -> dict[str, Any]:
    """What the audit row records: the action, the task and its state, never an item."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "action": input.action,
        "task_id": str(response.get("task_id") or ""),
        "state": str(response.get("state") or ""),
    }


async def _named_task(input: DecisionSampleInput) -> dict[str, Any] | None:
    """The task `task_id` names, '' the latest; None when the namespace has none. A named
    task of another namespace, or of none, is missing (404)."""
    if not input.task_id:
        return await store.latest_task(input.org, input.namespace)
    row = await store.task(input.org, input.namespace, input.task_id)
    if row is None:
        raise NotFoundError("no decision sample task with this id in the namespace")
    return row


# --- draw -----------------------------------------------------------------------------------


async def draw(input: DecisionSampleInput) -> DecisionSampleOutput:
    """Draw a new task by `input.rule` and answer it as `get` does. 409 `task_open` while
    a task is open, 503 `draw_busy` while another draw of the namespace holds its claim."""
    await require_fleet()
    org, namespace = input.org, input.namespace
    claim = "decision-strata:" + json.dumps([org, namespace])
    async with leases.holding(claim, ttl_s=leases.claim_ttl_s(DRAW_WORK_S)) as held:
        if not held:
            raise OverloadedError(
                "another draw of this namespace is running; retry shortly",
                retry_after_s=5,
                reason="draw_busy",
            )
        latest = await store.latest_task(org, namespace)
        if latest is not None and latest["state"] == "open":
            raise PreconditionFailedError(
                "a decision sample task is open in this namespace; close it before drawing another",
                reason="task_open",
                task_id=latest["task_id"],
            )
        sources = await list_sources(org, namespace)
        rule = resolve_rule(input.rule or SampleRuleIn(), [s.name for s in sources])
        mining = [
            s.name
            for s in sources
            if drawn_from(s) and (not rule.sources or s.name in rule.sources)
        ]
        mirrors = await mirrors_of(org, [namespace], live_only=True)
        rows = await _drawn_rows(org, namespace, rule, mining, mirrors)
        await store.insert_rows(rows)
    return await get(input, rows[0])


def drawn_from(src: KnowledgeSource) -> bool:
    """A source whose items a stratum draws, as `rule_text` states it: one that is not
    rolling (`rolling.rolling_of`), and either the miner mines it (`sources.mines`) or it
    is mirrored, so the per-item documents a mirror holds are measured too. A rolling
    copy's expiry would take its labels with it."""
    return rolling.rolling_of(src) is None and (
        source_rules.mines(src) or src.access == source_rules.MIRRORED_ACCESS
    )


def resolve_rule(asked: SampleRuleIn, names: Sequence[str]) -> SampleRule:
    """`asked` with every default filled in: all five origins, the 90 days before now, a
    fresh seed. 422 `window` for an empty window or one wider than `WINDOW_DAYS_MAX`
    days, `unknown_source` naming a source the namespace does not hold."""
    until = asked.until.astimezone(UTC) if asked.until else datetime.now(UTC)
    since = asked.since.astimezone(UTC) if asked.since else until - timedelta(WINDOW_DAYS_DEFAULT)
    if not since < until <= since + timedelta(WINDOW_DAYS_MAX):
        raise ValidationError(
            f"since must be before until, at most {WINDOW_DAYS_MAX} days before it",
            reason="window",
        )
    unknown = next((s for s in asked.sources if s not in names), None)
    if unknown is not None:
        raise ValidationError(
            "the namespace holds no source of this name", reason="unknown_source", source=unknown
        )
    return SampleRule(
        origins=tuple(o for o in STRATUM_ORIGINS if not asked.origins or o in asked.origins),
        precision_per_origin=asked.precision_per_origin,
        documents_per_origin=asked.documents_per_origin,
        linked=asked.linked,
        since=since,
        until=until,
        sources=tuple(dict.fromkeys(asked.sources)),
        seed=secrets.randbelow(SEED_MAX + 1) if asked.seed is None else asked.seed,
    )


def written_by(*, default: str) -> dict[str, Any]:
    """Who writes a row, from the request alone: its actor, its source class (`default`
    unless the request declares a downgrade), and the user the token reads as."""
    auth = current_auth()
    return {
        "actor": writer_actor(),
        "source_class": source_class_for(default=default),
        "agent": "-",
        "user_id": (auth.read_user_id if auth is not None else "") or "-",
        "session_id": "-",
    }


class _Draw:
    """The rows of one draw: its task row first, then one row per item. `exclude` is the
    term that leaves out the copies a read of the drawn namespaces withholds
    (`copy_freshness.Withheld.sql`), which every document read of the draw takes."""

    def __init__(
        self, org: str, namespace: str, rule: SampleRule, exclude: Callable[[dict[str, Any]], str]
    ) -> None:
        self.org, self.namespace, self.rule, self.exclude = org, namespace, rule, exclude
        self.task_id = secrets.token_hex(16)
        self.common = {
            **store.BLANK,
            "org": org,
            "namespace": namespace,
            "task_id": self.task_id,
            **written_by(default="observed"),
            "expires_at": naive_utc_now_seconds() + timedelta(days=TASK_DAYS),
        }
        self.rows: list[dict[str, Any]] = [
            {**self.common, "row_kind": "task", "body": rule_to_json(rule), "state": "open"}
        ]
        self.drawn: set[tuple[str, str]] = set()  # (item_namespace, source_uri) of documents

    def item(
        self, kind: str, key_namespace: str, key: str, set_id: str = "", **columns: Any
    ) -> str:
        """Add an item row keyed by `key` (a decision's key or a document's address) in
        `key_namespace`; its set is `set_id`, else its own. Answers its id."""
        item_id = sampled_id(self.task_id, kind, key_namespace, key)
        self.rows.append(
            {
                **self.common,
                "row_kind": "item",
                "item_id": item_id,
                "item_kind": kind,
                "set_id": set_id or item_id,
                **columns,
            }
        )
        return item_id


async def _drawn_rows(
    org: str,
    namespace: str,
    rule: SampleRule,
    mining: Sequence[str],
    mirrors: Mapping[str, str],
) -> list[dict[str, Any]]:
    namespaces = [namespace, *mirrors]
    held = await copy_freshness.withheld(org, namespaces)
    out = _Draw(org, namespace, rule, held.sql)
    await _precision(out, namespaces, mining, mirrors)
    sampled = await _labelling(out, namespaces, mining, mirrors)
    if rule.linked and sampled:
        await _linked(out, sampled, mining)
    return out.rows


async def _precision(
    out: _Draw, namespaces: list[str], mining: Sequence[str], mirrors: Mapping[str, str]
) -> None:
    """Each origin's first mined decisions in the hash order whose first item the caller's
    read serves, by that item, with the people fields its mined version states. A decision
    whose active record the caller's read does not return is left out, and its origin
    reads short: a draw records what a record states only for a record its caller reads."""
    rule = out.rule
    found = await decision_sample.mined_candidates(
        out.org,
        namespaces,
        origins=rule.origins,
        per_origin=rule.precision_per_origin,
        seed=rule.seed,
        since=to_naive_utc(rule.since),
        until=to_naive_utc(rule.until),
        sources=mining,
        exclude=out.exclude,
    )
    stated = await decision_sample.people_stated(
        out.org, [(r["namespace"], r["memory_key"]) for r in found]
    )
    for r in found:
        people = stated.get((r["namespace"], r["memory_key"]))
        if people is None:
            continue
        out.item(
            "precision",
            r["namespace"],
            r["memory_key"],
            origin=r["origin"],
            item_namespace=r["doc_namespace"],
            source_uri=r["source_uri"],
            revision=int(r["doc_revision"]),
            source_name=r["source_name"],
            per_item=int(r["doc_namespace"] in mirrors),
            memory_id=r["memory_id"],
            memory_key=r["memory_key"],
            body=json.dumps(people),
        )


def _origin(row: Mapping[str, Any]) -> str:
    """A candidate document's origin, read from its origin keys alone, as decision mining
    reads it once every live server serves the `email` and `issue` origins."""
    return origin_of({k: row[k] for k in ORIGIN_KEYS if row[k]}, widened=True)


def _in_hash_order(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (int(r["h"]), r["namespace"], r["source_uri"]))


def _address(row: Mapping[str, Any]) -> ds.Address:
    """A candidate document's address."""
    return str(row["namespace"]), str(row["source_uri"])


async def _labelling(
    out: _Draw, namespaces: list[str], mining: Sequence[str], mirrors: Mapping[str, str]
) -> list[tuple[str, str]]:
    """Each origin's first documents in the hash order, with the revision live now; one
    no longer live is left out, and the origin reads short. Answers the sampled documents
    of the namespace itself, as (item id, address), in the hash order."""
    rule = out.rule
    if rule.documents_per_origin <= 0:
        return []
    found = await store.document_candidates(
        out.org,
        namespaces,
        mining,
        seed=rule.seed,
        per=rule.documents_per_origin,
        since=to_naive_utc(rule.since),
        until=to_naive_utc(rule.until),
        exclude=out.exclude,
    )
    taken: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in _in_hash_order(found):
        origin = _origin(r)
        if origin in rule.origins and len(taken[origin]) < rule.documents_per_origin:
            taken[origin].append(r)
    kept = _in_hash_order(r for rows in taken.values() for r in rows)
    heads = await live_heads(out.org, map(_address, kept))
    sampled: list[tuple[str, str]] = []
    for r in kept:
        head = heads.get(_address(r))
        if head is None:
            continue
        item_id = out.item(
            "labelling",
            r["namespace"],
            r["source_uri"],
            origin=_origin(r),
            item_namespace=r["namespace"],
            source_uri=r["source_uri"],
            revision=head.revision,
            source_name=r["source_name"],
            per_item=int(r["namespace"] in mirrors),
        )
        out.drawn.add((r["namespace"], r["source_uri"]))
        if r["namespace"] == out.namespace:
            sampled.append((item_id, r["source_uri"]))
    return sampled


async def _per_namespace[T](
    at: Iterable[ds.Address], read: Callable[[str, list[str]], Awaitable[Mapping[str, T]]]
) -> dict[ds.Address, T]:
    """What `read(namespace, source_uris)` answers by address for the addresses of `at`:
    per namespace, one read for each slice of its addresses that fits one form field
    (`ch_params.chunks`), every read made together."""
    by_namespace: dict[str, set[str]] = defaultdict(set)
    for ns, uri in at:
        by_namespace[ns].add(uri)
    parts = [
        (ns, part) for ns, uris in by_namespace.items() for part in ch_params.chunks(sorted(uris))
    ]
    found = await asyncio.gather(*(read(ns, part) for ns, part in parts))
    return {
        (ns, uri): value
        for (ns, _), by_uri in zip(parts, found, strict=True)
        for uri, value in by_uri.items()
    }


async def live_heads(
    org: str, at: Iterable[ds.Address]
) -> dict[ds.Address, documents.RevisionHead]:
    """The live head of each `(namespace, source_uri)` of `at` that a read serves, a
    withheld copy read as no document (`copy_freshness.kept_at`), read per namespace
    (`_per_namespace`) under either authority."""
    pairs = set(at)
    if not pairs:
        return {}
    served = await copy_freshness.kept_at(org, pairs)
    return await _per_namespace(served, lambda ns, uris: documents.revision_heads(org, ns, uris))


async def item_heads(
    org: str, items: Iterable[Mapping[str, Any]]
) -> dict[ds.Address, documents.RevisionHead]:
    """The live head of each sampled item's address."""
    return await live_heads(org, map(ds.item_address, items))


async def item_texts(org: str, items: Iterable[Mapping[str, Any]]) -> dict[ds.Address, ds.ItemText]:
    """The text of each sampled item's document at its pinned revision as its spans count
    it (`ds.ItemText`): no passage a read leaves out is read into a name, and a copy the
    reads withhold is not read at all (`copy_freshness.kept_at`). `ds.NO_TEXT` for a
    document gone, a copy withheld, or a live document at another revision. One read of
    the withhold state, then the documents per namespace (`_per_namespace`)."""
    pinned = {ds.item_address(r): int(r["revision"]) for r in items}

    async def read(ns: str, uris: list[str]) -> dict[str, ds.ItemText]:
        # served: hidden_text.served, by `ds.item_text`
        return {
            d.source_uri: ds.item_text(d.content, d.hidden_json, d.hidden_visible)
            for d in await documents.get_many_by_uris(org, ns, uris)
            if d.revision == pinned[(ns, d.source_uri)]
        }

    at = sorted(pinned)
    if not at:
        return {}
    kept = await copy_freshness.kept_at(org, at)
    return dict.fromkeys(at, ds.NO_TEXT) | await _per_namespace(kept, read)


async def heads_and_hidden(
    org: str, items: Sequence[Mapping[str, Any]]
) -> tuple[dict[ds.Address, documents.RevisionHead], set[ds.Address]]:
    """The live head of each of `items` (`item_heads`), and the addresses of its
    labelling items a report leaves out for a hidden passage: one withhold read for both
    (`copy_freshness.kept_at`), then per namespace (`_per_namespace`) the heads and the
    labelling items' revision and hidden-passage columns, no text, read together. Such an
    item's head is at its pinned revision, and the columns read at that revision list a
    detected passage (`ds.hides_passages`), or were read at another revision or not at
    all: a revision that lands between the two reads is not known to hold none. One whose
    head is gone or moved is left to the drift rules."""
    at = {ds.item_address(r) for r in items}
    if not at:
        return {}, set()
    pinned = {
        ds.item_address(r): int(r["revision"]) for r in items if r["item_kind"] == "labelling"
    }
    served = await copy_freshness.kept_at(org, sorted(at))

    async def columns(ns: str, uris: list[str]) -> dict[str, tuple[int, str]]:
        found = await documents.head_columns(
            org, ns, uris, ("revision", "hidden_json"), deleted=False
        )
        return {u: (int(h["revision"]), str(h.get("hidden_json") or "")) for u, h in found.items()}

    heads, read = await asyncio.gather(
        _per_namespace(served, lambda ns, uris: documents.revision_heads(org, ns, uris)),
        _per_namespace((a for a in served if a in pinned), columns),
    )
    hidden: set[ds.Address] = set()
    for address, revision in pinned.items():
        head = heads.get(address)
        if head is None or head.revision != revision:
            continue
        found = read.get(address)
        if found is None or found[0] != revision or ds.hides_passages(found[1]):
            hidden.add(address)
    return heads, hidden


def _key(org: str, uri: str) -> int:
    """The address key of `uri`; 0, which no key is, for an address no link can name."""
    try:
        return addresses.key(org, uri)
    except ValueError:
        return 0


async def _linked(out: _Draw, sampled: list[tuple[str, str]], mining: Sequence[str]) -> None:
    """Into each sampled document's set, in the hash order, up to `LINKED_MAX` live
    documents of the namespace's mining sources that one of its links names and no set
    holds yet. The links and the documents they name are read under the caller's label
    condition (`store.linked_addresses`, `store.documents_at`)."""
    keys: dict[int, list[str]] = defaultdict(list)  # address key -> sampled item ids
    for item_id, uri in sampled:
        if k := _key(out.org, uri):
            keys[k].append(item_id)
    links = await store.linked_addresses(
        out.org, out.namespace, list(keys), seed=out.rule.seed, per=LINKS_READ
    )
    if not links:
        return
    named: dict[str, list[int]] = defaultdict(list)  # sampled item id -> linked address keys
    for r in links:
        for item_id in keys[int(r["end_key"])]:
            named[item_id].append(int(r["other_key"]))
    found = await _named_documents(out, links, mining)
    for set_id, _uri in sampled:
        joined = 0
        for k in named.get(set_id, ()):
            if joined == LINKED_MAX:
                break
            if k not in found:
                continue
            r, head = found[k]
            if (out.namespace, r["source_uri"]) in out.drawn:
                continue
            out.item(
                "labelling",
                out.namespace,
                r["source_uri"],
                set_id,
                origin=_origin(r),
                item_namespace=out.namespace,
                source_uri=r["source_uri"],
                revision=head.revision,
                source_name=r["source_name"],
                per_item=0,
            )
            out.drawn.add((out.namespace, r["source_uri"]))
            joined += 1


async def _named_documents(
    out: _Draw, links: Sequence[Mapping[str, Any]], mining: Sequence[str]
) -> dict[int, tuple[dict[str, Any], documents.RevisionHead]]:
    """The live document of the namespace's mining sources at each address key `links`
    name. A link holds the canonical address, so a document is matched by its address
    key, whatever spelling it is stored at; of two spellings stored apart, the first."""
    wanted = {int(r["other_key"]) for r in links}
    found = await store.documents_at(
        out.org,
        out.namespace,
        mining,
        sorted({r["other_address"] for r in links}),
        exclude=out.exclude,
    )
    keyed = sorted(
        ((k, r) for r in found if (k := _key(out.org, r["source_uri"])) in wanted),
        key=lambda kr: kr[1]["source_uri"],
    )
    heads = await live_heads(out.org, (_address(r) for _, r in keyed))
    named: dict[int, tuple[dict[str, Any], documents.RevisionHead]] = {}
    for k, r in keyed:
        if (head := heads.get(_address(r))) is not None:
            named.setdefault(k, (r, head))
    return named


# --- get and close --------------------------------------------------------------------------


async def close(input: DecisionSampleInput) -> dict[str, Any] | None:
    """Close the task `input` names: the fleet gate first, before any statement, then a
    newer task row with `state = 'closed'` that copies every column of the one it
    replaces. A closed task is answered unchanged; a namespace with no task answers None
    and nothing is written."""
    await require_fleet()
    row = await _named_task(input)
    if row is None or row["state"] == "closed":
        return row
    closed = {**row, "org": input.org, "namespace": input.namespace, "state": "closed"}
    await store.insert_rows([closed])
    return closed


def _drawn_at(row: Mapping[str, Any]) -> datetime:
    """When the task was drawn: its rows expire `TASK_DAYS` after it (UTC)."""
    expires: datetime = row["expires_at"]
    return as_aware_utc(expires) - timedelta(days=TASK_DAYS)


def wire_rule(rule: SampleRule) -> SampleRuleIn:
    """`rule` as a reply names it, every field `SampleRuleIn` names filled in."""
    return SampleRuleIn.model_validate(asdict(rule))


@dataclass(frozen=True, slots=True)
class _Read:
    """What `get` answers from: the task's item, claim, label and adjudication rows, the
    item addresses that hold a live document, the sampled decisions' reviews and the
    task's latest report row (`body` and `ts`; None before the first). A report has read
    or written them all, so the `get` it answers with reads none again."""

    rows: Sequence[Mapping[str, Any]]
    live: Collection[ds.Address]
    reviews: Mapping[tuple[str, str], decision_sample.Review]
    report: Mapping[str, Any] | None


async def _read(org: str, namespace: str, task_id: str) -> _Read:
    """The task's rows and its stored latest report, read together, then the live heads
    of its items and the reviews of its sampled decisions, read together."""
    rows, report = await asyncio.gather(
        store.progress(org, namespace, task_id), store.stored_report(org, namespace, task_id)
    )
    items = [r for r in rows if r["row_kind"] == "item"]
    precision = [review_ref(r) for r in items if r["item_kind"] == "precision"]
    live, reviews = await asyncio.gather(
        item_heads(org, items), decision_sample.reviews(org, precision)
    )
    return _Read(rows, live.keys(), reviews, report)


async def get(
    input: DecisionSampleInput, row: dict[str, Any], *, read: _Read | None = None
) -> DecisionSampleOutput:
    """The task `row` reads, its progress per origin, its stored latest report and, with
    `include_items`, a page of the items the caller's own read admits; from `read` when
    one is given, else from one `_read`."""
    rule = rule_from_json(row["body"])
    task_id = str(row["task_id"])
    if read is None:
        read = await _read(input.org, input.namespace, task_id)
    out = DecisionSampleOutput(
        task_id=task_id,
        state=row["state"],
        rule=wire_rule(rule),
        rule_text=rule_text(rule),
        drawn_at=_drawn_at(row),
        origins=_progress(rule, read),
        public_default_origins=list(RELEASED_DEFAULT_ORIGINS),
    )
    if read.report is not None:
        _with_report(out, read.report)
    if not input.include_items:
        return out
    page = await store.items_page(
        input.org, input.namespace, task_id, after=input.cursor, limit=input.limit + 1
    )
    more = len(page) > input.limit
    page = page[: input.limit]
    shown = await admitted(input.org, input.namespace, page)
    out.items = [item_out(input.namespace, r) for r in page if r["item_id"] in shown]
    out.hidden_items = len(page) - len(out.items)
    out.next_cursor = page[-1]["item_id"] if more else ""
    return out


def _with_report(out: DecisionSampleOutput, stored: Mapping[str, Any]) -> None:
    """Fill `out` with the stored report `stored` as it was computed."""
    body = json.loads(stored["body"])
    out.figures = {o: OriginFigures.model_validate(f) for o, f in body["figures"].items()}
    out.by_source = {s: SourceFigures.model_validate(f) for s, f in body["by_source"].items()}
    out.below_gate = list(body["below"])
    out.reported_at = as_aware_utc(stored["ts"])


def _progress(rule: SampleRule, read: _Read) -> dict[str, OriginProgress]:
    """Per origin of the rule: what was drawn, what the draw found short of the rule, how
    far labelling and review got, and the items whose address holds no live document now."""
    out: dict[str, OriginProgress] = {origin: OriginProgress() for origin in rule.origins}
    for r in read.rows:
        if r["row_kind"] != "item":
            continue
        p = out.setdefault(r["origin"], OriginProgress())
        if r["item_kind"] == "precision":
            p.precision_drawn += 1
            review = read.reviews.get(review_ref(r))
            p.precision_reviewed += review is not None and review.outcome != "pending"
        elif r["set_id"] == r["item_id"]:
            p.documents_drawn += 1
        else:
            p.linked_drawn += 1
        p.left += ds.item_address(r) not in read.live
    marks = (r for r in read.rows if r["row_kind"] != "item")
    for origin, (claimed, twice, adjudicated) in progress_counts(marks).items():
        p = out.setdefault(origin, OriginProgress())
        p.claimed, p.labelled_twice, p.adjudicated = claimed, twice, adjudicated
    for origin, p in out.items():
        if origin in rule.origins:
            p.short = max(0, rule.precision_per_origin - p.precision_drawn) + max(
                0, rule.documents_per_origin - p.documents_drawn
            )
    return out


def _copy_of(row: Mapping[str, Any]) -> tuple[str, str]:
    """A per-item item's stored address as the item address a read serves it at and the
    source id of its copy: the text before and after its last `#`."""
    address, _, source = str(row["source_uri"]).rpartition("#")
    return address, source


def item_out(namespace: str, row: Mapping[str, Any]) -> SampledItemOut:
    return SampledItemOut(
        item_id=row["item_id"],
        item_kind=row["item_kind"],
        origin=row["origin"],
        namespace=namespace,
        access="per_item" if row["per_item"] else "namespace",
        source_uri=_copy_of(row)[0] if row["per_item"] else row["source_uri"],
        revision=int(row["revision"]),
        set_id=row["set_id"],
        memory_id=row["memory_id"],
        memory_key=row["memory_key"],
    )


async def admitted(org: str, namespace: str, items: Sequence[Mapping[str, Any]]) -> set[str]:
    """The ids of `items` the caller's own read admits. An item of the namespace: when the
    reader's label condition admits its document, live or deleted, as every knowledge
    read of the namespace does (`documents.admitted_at`), and no read withholds its copy
    (`copy_freshness.kept_at`). A per-item item: when the reader's access list admits
    its copy now, the exact-address check a get of a mirrored copy runs
    (`known_documents`), whose proof is retained, so the reply is sent only once it holds
    again. A decision, also only when the reader's read returns its active record: its
    lineage, the key and the document it names, is served only with it, and its record's
    label is not its first document's alone. No token writes a mirror, so a mined
    decision is the namespace's."""
    decisions = sorted({str(r["memory_key"]) for r in items if r["item_kind"] == "precision"})
    read = await decision_sample.records_read(org, namespace, decisions)
    # Item ids by their document's (namespace, address), and by their copy as
    # `known_documents` names it: (the item address, '<mirror>/<source id>').
    own: dict[tuple[str, str], list[str]] = defaultdict(list)
    copies: dict[tuple[str, str], list[str]] = defaultdict(list)
    for r in items:
        item_id = str(r["item_id"])
        if r["item_kind"] == "precision" and r["memory_key"] not in read:
            continue
        if r["per_item"]:
            address, source = _copy_of(r)
            copies[(address, f"{r['item_namespace']}/{source}")].append(item_id)
        else:
            own[(str(r["item_namespace"]), str(r["source_uri"]))].append(item_id)
    shown = await documents.admitted_at(org, await copy_freshness.kept_at(org, own))
    out = {i for key in shown for i in own[key]}
    if copies:
        known = await known_documents(org, namespace, list(copies), publish=True)
        out.update(i for key in known for i in copies[key])
    return out


# --- report ---------------------------------------------------------------------------------


async def report(input: DecisionSampleInput, row: dict[str, Any]) -> DecisionSampleOutput:
    """Score the task `row` reads, open or closed, store the result as its latest report,
    and answer as `get` does with the report it wrote. Every figure is a count over items,
    so no reply names a per-item item's address, and nothing but the report row is
    written."""
    await require_fleet()
    org, namespace, task_id = input.org, input.namespace, str(row["task_id"])
    rule = rule_from_json(row["body"])
    rows = await store.task_sets(org, namespace, task_id)
    items = [r for r in rows if r["row_kind"] == "item"]
    precision = [r for r in items if r["item_kind"] == "precision"]
    (heads, scored), reviews = await asyncio.gather(
        _live_and_scored(org, namespace, rows, items),
        decision_sample.reviews(org, [review_ref(r) for r in precision]),
    )
    # A review stands on the decision, not on the document it was first said in, so a
    # decision whose document is gone counts while its review stands.
    reviewed = [_reviewed(r, reviews[review_ref(r)]) for r in precision]
    by_origin = ds.report_figures(
        reviewed,
        scored.labelled,
        scored.lineage,
        rule.origins,
        checked=decision_sample.CHECKED_PEOPLE,
    )
    by_source = ds.source_figures(reviewed, scored.recalled)
    reported = {
        "org": org,
        "namespace": namespace,
        "task_id": task_id,
        "row_kind": "report",
        "item_id": "",
        "labeller": "",
        "body": ds.report_to_json(by_origin, by_source, ds.below_gate(by_origin)),
        "state": "",
        **written_by(default="observed"),
        "expires_at": row["expires_at"],
        # Stamped here, not by the column default, so the answer gives the row's own time.
        "ts": naive_utc_now_ms(),
    }
    await store.insert_rows([reported])
    return await get(input, row, read=_Read(rows, heads.keys(), reviews, reported))


def review_ref(row: Mapping[str, Any]) -> tuple[str, str]:
    """Where a sampled decision's review is read: its storing namespace and memory id."""
    return str(row["item_namespace"]), str(row["memory_id"])


def _reviewed(row: Mapping[str, Any], review: decision_sample.Review) -> ds.Reviewed:
    """A precision item with its review; its body says which people fields the mined
    version stated at the draw."""
    stated = json.loads(row["body"])
    return ds.Reviewed(
        origin=str(row["origin"]),
        source=str(row["source_name"]),
        outcome=review.outcome,
        stated=frozenset(k for k, v in stated.items() if v),
        corrected=review.corrected,
    )


@dataclass(frozen=True, slots=True)
class _ScoredSets:
    """The task's labelling sets as a report reads them, every item kept: `scored`, the
    items the figures count, and `read`, those whose text and turn map a report reads at
    the pinned revision."""

    sets: dict[str, ds.SetRows]
    scored: frozenset[str]
    read: frozenset[str]


def _scored_sets(
    rows: Iterable[dict[str, Any]],
    heads: Mapping[ds.Address, documents.RevisionHead],
    hidden: Collection[ds.Address],
) -> _ScoredSets:
    """The task's labelling sets, and which of their items a report scores. It scores no
    item whose address holds no live document, none that drifted (marked so, or moved from
    under its pinned revision under a holder's label, `SetRows.moved`, which the next
    labelling action marks), and none whose pinned revision holds a hidden passage
    (`hidden`). An item that moved with no such label is scored, unsettled, until
    labelling pins it again. A report reads the text of the scored items and of the hidden
    ones, live at their pinned revision, and of no other."""
    sets = ds.set_rows(r for r in rows if r["item_kind"] == "labelling")
    scored: set[str] = set()
    read: set[str] = set()
    for s in sets.values():
        for item_id, r in s.items.items():
            head = heads.get(ds.item_address(r))
            if (
                head is None
                or r["state"] == "drifted"
                or s.moved(item_id, head.revision) == "drifted"
            ):
                continue
            read.add(item_id)
            if ds.item_address(r) not in hidden:
                scored.add(item_id)
    return _ScoredSets(sets, frozenset(scored), frozenset(read))


class _Names:
    """Who a gold span names in its item at the pinned revision: a whole turn's speaker,
    from the item's turn map (`maps`, set once read), or a span's characters, from its
    text as the span counts it (`ds.ItemText`), read only for the spans asked. Only the
    items of `rows` are read; a span of another names no one."""

    def __init__(self, org: str, rows: Mapping[str, Mapping[str, Any]]) -> None:
        self.org, self.rows = org, rows
        self.maps: dict[str, TurnMap] = {}
        self.texts: dict[str, ds.ItemText] = {}

    async def read(self, asked: Iterable[tuple[str, ds.Span]]) -> None:
        """Read the text of each item a span of characters among `asked` needs, once."""
        wanted = {
            i for i, span in asked if not span.whole_turn and i in self.rows and i not in self.texts
        }
        found = await item_texts(self.org, (self.rows[i] for i in wanted))
        self.texts |= {i: found.get(ds.item_address(self.rows[i]), ds.NO_TEXT) for i in wanted}

    def turns(self, item_id: str) -> Sequence[Turn] | None:
        return ds.turns_of(self.maps.get(item_id))

    def __call__(self, item_id: str, span: ds.Span) -> str:
        text = self.texts.get(item_id, ds.NO_TEXT).of(span)
        return ds.person_named(span, text, self.turns(item_id))


@dataclass(frozen=True, slots=True)
class _Scored:
    """The labelling sample's half of a report."""

    # Every figure over the items with settled gold; the report takes their recall.
    labelled: dict[str, dict[str, ds.Figure]]
    # Every figure over the sets whose every item has settled gold; the report takes their
    # lineage figures.
    lineage: dict[str, dict[str, ds.Figure]]
    # Each settled gold decision's source, and whether a mined decision pairs with it.
    recalled: list[tuple[str, bool]]


async def _live_and_scored(
    org: str,
    namespace: str,
    rows: Sequence[dict[str, Any]],
    items: Sequence[Mapping[str, Any]],
) -> tuple[dict[ds.Address, documents.RevisionHead], _Scored]:
    """The live head of each of `items`, and the labelling half scored over them
    (`heads_and_hidden`)."""
    heads, hidden = await heads_and_hidden(org, items)
    return heads, await _scored(org, namespace, rows, heads, hidden)


async def _scored(
    org: str,
    namespace: str,
    rows: Sequence[dict[str, Any]],
    heads: Mapping[ds.Address, documents.RevisionHead],
    hidden: Collection[ds.Address],
) -> _Scored:
    """Score the mined decisions that quote the labelled documents against their settled
    gold. A quote's offsets count in its revision's whole text, so each is made relative
    to the turn holding its start before it is matched, and a decision is matched within
    each set it quotes apart. Turn maps are read for the items that may settle alone.

    An item the figures do not score (`_scored_sets`) is settled too, and its gold counts
    in no figure but joins its group (`ds.figures`), so two scored items its gold joins
    stay joined: its names are read only while it is live at its pinned revision, so one
    gone or drifted settles only where its labels agree without a name, or by its
    adjudication. A set counts in the lineage figures once every item of it is settled.
    Until then, a gold decision whose `same_as` names an item with no settled gold counts
    in no figure (`unknown`): whether it states the decision another item's gold states
    is not known, so a mined decision that quotes both would pair with one of them and
    read the other as missed."""
    scoring = _scored_sets(rows, heads, hidden)
    sets = scoring.sets
    by_item = {i: r for s in sets.values() for i, r in s.items.items()}
    settling = scoring.read & set().union(
        *(ds.settling_items(s.claims, s.labels, s.adjudications) for s in sets.values())
    )
    keys = {i: (*ds.item_address(by_item[i]), int(by_item[i]["revision"])) for i in settling}
    names = _Names(org, {i: by_item[i] for i in scoring.read})
    maps, _ = await asyncio.gather(
        turn_maps_many(org, list(keys.values())),
        names.read(set().union(*(ds.settling_people(s.claims, s.labels) for s in sets.values()))),
    )
    names.maps = {i: maps[k] for i, k in keys.items() if k in maps}
    every: dict[str, tuple[ds.GoldDecision, ...]] = {}
    for s in sets.values():
        settled = ds.settled_set(s.claims, s.labels, s.adjudications, person=names)
        # An item whose row a re-pin race or partial removal took is in no set, though its
        # labels remain.
        every |= {i: golds for i, golds in settled.items() if i in s.items}
    items = {
        i: ds.label_item(
            i,
            origin=str(by_item[i]["origin"]),
            set_id=str(by_item[i]["set_id"]),
            scope=i if by_item[i]["per_item"] else str(by_item[i]["item_namespace"]),
            turns=names.turns(i),
            text_chars=0,  # `match` and `figures` never read `turn_chars`
        )
        for i in every
        if i in scoring.scored
    }
    # A label's refs are its own; the item's id keeps them apart across the task.
    renamed = {i: [replace(g, ref=f"{i}/{g.ref}") for g in golds] for i, golds in every.items()}
    gold = [g for i in items for g in renamed[i]]
    joining = [g for golds in renamed.values() for g in golds]
    unknown = {g.ref for g in joining if any(p.item not in every for p in g.same_as)}
    counted = [g for g in gold if g.ref not in unknown]
    mined = _per_set(await _mined(org, namespace, by_item, items, names), items)
    m = ds.match(items, joining, mined, unchecked=unknown)
    await names.read(ds.recall_people(counted, mined, m))
    missed = set(m.missed)
    complete = {set_id for set_id, s in sets.items() if s.items and s.items.keys() <= every.keys()}
    whole = {i: item for i, item in items.items() if item.set_id in complete}
    whole_gold = [g for g in joining if str(by_item[g.item]["set_id"]) in complete]
    whole_mined = [d for d in mined if d.quotes[0][0] in whole]  # each quotes one set
    return _Scored(
        labelled=ds.figures(items, joining, mined, m, person=names, unchecked=unknown),
        lineage=ds.figures(
            whole,
            whole_gold,
            whole_mined,
            ds.match(whole, whole_gold, whole_mined, unchecked=unknown),
            person=ds.nobody,
            unchecked=unknown,
        ),
        recalled=[(str(by_item[g.item]["source_name"]), g.ref not in missed) for g in counted],
    )


async def _mined(
    org: str,
    namespace: str,
    rows: Mapping[str, Mapping[str, Any]],
    items: Mapping[str, ds.Item],
    names: _Names,
) -> list[ds.MinedDecision]:
    """The mined decisions of the namespace and of the items' namespaces that quote
    `items` (of `rows`) at their pinned revisions, each quote placed in its item's turns;
    a quote no turn holds is left out, and so is a decision with none left."""
    at = {ds.item_address(rows[i]): i for i in items}
    found = await decision_sample.mined_on_items(
        org,
        sorted({namespace, *(ns for ns, _ in at)}),
        [(*ds.item_address(rows[i]), int(rows[i]["revision"])) for i in items],
    )
    out: list[ds.MinedDecision] = []
    for d in found:
        quotes = tuple(
            (i, span)
            for ns, uri, start, end in d.quotes
            if (i := at.get((ns, uri))) is not None
            and (span := ds.revision_span(names.turns(i), start, end)) is not None
        )
        if quotes:
            origin = items[quotes[0][0]].origin
            out.append(
                ds.MinedDecision(
                    f"{d.namespace}/{d.memory_key}",
                    origin,
                    quotes,
                    maker=d.maker,
                    owner=d.owner,
                    due=d.due,
                )
            )
    return out


def _per_set(
    mined: Sequence[ds.MinedDecision], items: Mapping[str, ds.Item]
) -> list[ds.MinedDecision]:
    """Each mined decision's quotes on the items of one set as a decision of its own: gold
    pairs items within a set only, so each set's part of a decision pairs with that set's
    gold, and a pair of items across sets is never judged."""
    out: list[ds.MinedDecision] = []
    for d in mined:
        by_set: dict[str, list[tuple[str, ds.Span]]] = defaultdict(list)
        for i, span in d.quotes:
            by_set[items[i].set_id].append((i, span))
        out += [replace(d, id=f"{d.id}#{s}", quotes=tuple(q)) for s, q in by_set.items()]
    return out
