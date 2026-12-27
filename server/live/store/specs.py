"""A live source's specs (`loom.live_specs`): one row per operation of each spec, by the
spec's digest, and a header row (`operation = ''`) holding the card texts and the ids of
the spec's operations. A pending spec and the approved one live side by side under their
digests; the registration row names which is which. A golden-parameter probe carries one
operation's row forward with what it found (`probe_row`).

The row builders build whole rows and never insert them: `registrations.write_next`
stamps them with the registration row's version and inserts them before that row, under
the namespace's claim and the org's writer fence. A read keyed by a digest a registration
row named is a decision statement: what it answers decides what an approval activates and
which operations a caller is shown. `probes_due` and `failing_count` are the check
worker's deployment-wide reads, across every org: they decide which operations a pass
probes and what the failing-operations gauge counts, never what a caller may reach.
`approved_catalogues` is the entity catalogue worker's: it decides which catalogues run.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core.ch import decision_reads, sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.live.domain import probes
from server.live.domain import spec as specs
from server.live.domain.model import Operation, ProbeState, SourceRow, Spec, instant
from server.live.store.sources import SPEC_COLUMNS, SPECS, TABLE, TIER_SERVES
from server.memory.domain.provenance import source_class_for

# The stored header's form; a header of any other form reads as no header.
HEADER_FORMAT: Final = 1
_NEVER = datetime(1970, 1, 1)
_KEY = "org = {org:String} AND namespace = {ns:String} AND source_name = {name:String}"
_COLUMNS = ", ".join(SPEC_COLUMNS)
# The (namespace, name, digest) keys a read of many registrations' specs names.
_KEYS = (
    "org = {org:String} AND namespace IN {nss:Array(String)} "
    "AND (namespace, source_name, spec_digest) IN {keys:Array(Tuple(String, String, String))}"
)
# A spec's rows: its operations and its header.
_ROWS_MAX: Final = specs.OPERATIONS_MAX + 1
# The approved spec of each registration the check worker probes: serving (ready, not
# removed, its last passing check within `max_age`, not held for its tier on a deployment
# of tier `dep`, as the broker serves no other) and called with a credential of its own,
# as a probe runs under no caller's identity.
_PROBED = (
    f"SELECT org, namespace, source_name, active_spec FROM {TABLE} FINAL "
    "WHERE deleted = 0 AND check_state = 'ready' AND active_spec != '' "
    "AND check_ok_at >= now64(3) - toIntervalSecond({max_age:UInt32}) "
    f"AND credential_mode NOT IN ('connected', 'obo') AND {TIER_SERVES}"
)
_ACTIVE_OPS = "state = 'active' AND operation != '' AND deleted = 0"


# A stored probe state a card shows as it is; any other reads unknown.
_SHOWN_STATES: Final[dict[str, ProbeState]] = {"ok": "ok", "failing": "failing"}


@dataclass(frozen=True, slots=True)
class ActiveOp:
    """An approved operation and what its last golden-parameter probe found."""

    operation: Operation
    # ok | failing | unknown
    probe_state: str
    # When the last probe ran; None before the first.
    probed_at: datetime | None = None
    # Why the last probe failed; "" when it passed or none ran.
    probe_reason: str = ""
    # The probes in a row that failed; 0 after a passing one.
    consecutive_failures: int = 0

    @property
    def shown_state(self) -> ProbeState:
        """The probe state a card or a listing shows: ok or failing as stored, any other
        unknown."""
        return _SHOWN_STATES.get(self.probe_state, "unknown")


@dataclass(frozen=True, slots=True)
class DueOp:
    """An approved operation of a ready registration whose probe is due."""

    org: str
    namespace: str
    source_name: str
    spec_digest: str
    operation: Operation

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.org, self.namespace, self.source_name)


def _row(
    cur: SourceRow,
    digest: str,
    operation: str,
    definition: Mapping[str, Any],
    *,
    title: str = "",
    description: str = "",
    tags: Sequence[str] = (),
    actor: str,
    now: datetime,
) -> dict[str, Any]:
    """One pending row, every column but `version`, which the write stamps."""
    return {
        "org": cur.org,
        "namespace": cur.namespace,
        "source_name": cur.source_name,
        "spec_digest": digest,
        "operation": operation,
        "deleted": 0,
        "state": "pending",
        "definition": json.dumps(definition, ensure_ascii=False, sort_keys=True),
        "title": title,
        "description": description,
        "tags": list(tags),
        "probe_state": "unknown",
        "probed_at": _NEVER,
        "probe_reason": "",
        "consecutive_failures": 0,
        "set_by": actor,
        "approved_by": "",
        "approved_at": _NEVER,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": actor,
        "source_class": source_class_for(default="asserted"),
        "updated_at": now,
    }


def pending_rows(cur: SourceRow, spec: Spec, *, actor: str, now: datetime) -> list[dict[str, Any]]:
    """The rows of `spec` waiting for approval: its header and one row per operation,
    each holding the operation's canonical definition."""
    form = specs.canonical(spec)
    header = {
        "format": HEADER_FORMAT,
        "operations": [o["id"] for o in form["operations"]],
        "description": form["description"],
        "cards": form["cards"],
    }
    # Only when the spec declares some, as its canonical form holds them.
    if catalogues := form.get(specs.CATALOGUES):
        header[specs.CATALOGUES] = catalogues
    rows = [
        _row(
            cur,
            spec.digest,
            "",
            header,
            description=form["description"] or "",
            actor=actor,
            now=now,
        )
    ]
    rows += [
        _row(
            cur,
            spec.digest,
            o["id"],
            o,
            title=o["title"],
            description=o["description"],
            tags=o["tags"],
            actor=actor,
            now=now,
        )
        for o in form["operations"]
    ]
    return rows


def activation_rows(
    stored: Sequence[Mapping[str, Any]], *, approved_by: str, now: datetime
) -> list[dict[str, Any]]:
    """The stored rows of a spec, active and approved by `approved_by`."""
    return [
        {
            **r,
            "state": "active",
            "approved_by": approved_by,
            "approved_at": now,
            "actor": approved_by,
            "updated_at": now,
        }
        for r in stored
    ]


def retired_rows(
    stored: Sequence[Mapping[str, Any]], *, actor: str, now: datetime
) -> list[dict[str, Any]]:
    """The stored rows of a spec an approval or a newer pending spec replaced."""
    return [{**r, "state": "retired", "actor": actor, "updated_at": now} for r in stored]


def withdrawn_rows(
    stored: Sequence[Mapping[str, Any]], operation: str, *, actor: str, now: datetime
) -> list[dict[str, Any]]:
    """The stored rows of a pending spec retired before any approval, the golden
    parameters of `operation` emptied: the spec keeps none of the values it was set
    with."""
    rows = retired_rows(stored, actor=actor, now=now)
    for r in rows:
        if r["operation"] == operation:
            definition = {**json.loads(r["definition"]), "golden_params": {}}
            r["definition"] = json.dumps(definition, ensure_ascii=False, sort_keys=True)
    return rows


def probe_row(
    stored: Mapping[str, Any], outcome: probes.ProbeOutcome, *, actor: str, now: datetime
) -> dict[str, Any]:
    """An operation's stored row carried forward with what its probe found at `now`, one
    version past it. Every other write of the row stamps a version from the store's
    clock, which a probe's increments never reach."""
    return {
        **stored,
        "version": int(stored["version"]) + 1,
        "probe_state": outcome.state,
        "probed_at": now,
        "probe_reason": outcome.reason,
        "consecutive_failures": probes.next_failures(int(stored["consecutive_failures"]), outcome),
        "actor": actor,
        "updated_at": now,
    }


async def rows(
    org: str, namespace: str, name: str, digest: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every row of the registration's spec of `digest`, whole; none for no digest."""
    if not digest:
        return []
    with sequential_reads(), decision_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {SPECS} FINAL WHERE {_KEY} "
            "AND spec_digest = {digest:String} AND deleted = 0 "
            "ORDER BY operation LIMIT {lim:UInt32}",
            params={"org": org, "ns": namespace, "name": name, "digest": digest, "lim": _ROWS_MAX},
        )


def _header_of(definition: str) -> dict[str, Any] | None:
    """A stored header row's definition; None for a header of another format."""
    header: dict[str, Any] = json.loads(definition)
    return header if header.get("format") == HEADER_FORMAT else None


def spec_of(stored: Sequence[Mapping[str, Any]], *, namespace: str, name: str) -> Spec | None:
    """The spec its stored rows hold, its digest recomputed from them; None without a
    header of `HEADER_FORMAT`, with an operation the header names missing, or with rows
    that no longer hold a spec's shape."""
    header = next((_header_of(r["definition"]) for r in stored if r["operation"] == ""), None)
    if header is None:
        return None
    defined = {r["operation"]: json.loads(r["definition"]) for r in stored if r["operation"]}
    if any(op_id not in defined for op_id in header["operations"]):
        return None
    form = {
        "description": header["description"],
        "cards": header["cards"],
        "operations": [defined[op_id] for op_id in header["operations"]],
    }
    if specs.CATALOGUES in header:
        form[specs.CATALOGUES] = header[specs.CATALOGUES]
    return specs.stored_spec(form, namespace=namespace, source_name=name)


async def read(org: str, namespace: str, name: str, digest: str) -> Spec | None:
    """The registration's spec of `digest`, with its card texts and its entity catalogues
    (only when it declares some) in `Spec.header`; None for no digest or no whole spec
    under it."""
    return spec_of(await rows(org, namespace, name, digest), namespace=namespace, name=name)


@dataclass(frozen=True, slots=True)
class SetSpec:
    """A stored spec, who set it and when its header row was written."""

    spec: Spec
    set_by: str
    set_at: datetime | None


def set_spec_of(
    stored: Sequence[Mapping[str, Any]], *, namespace: str, name: str
) -> SetSpec | None:
    """The spec its stored rows hold (`spec_of`) with its header row's writer and time;
    None as `spec_of` answers it."""
    spec = spec_of(stored, namespace=namespace, name=name)
    if spec is None:
        return None
    header = next(r for r in stored if r["operation"] == "")
    at = header.get("updated_at")
    return SetSpec(
        spec,
        str(header.get("set_by") or ""),
        instant(at) if isinstance(at, datetime) else None,
    )


def _keyed(keys: Sequence[tuple[str, str, str]]) -> dict[str, Any]:
    """The parameters of a read of the (namespace, name, digest) keys with a digest."""
    wanted = [k for k in dict.fromkeys(keys) if k[2]]
    return {
        "nss": sorted({ns for ns, _, _ in wanted}),
        "keys": wanted,
        "lim": len(wanted) * _ROWS_MAX,
    }


async def active_operations(
    org: str, keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], tuple[ActiveOp, ...]]:
    """The operations of each (namespace, name, digest) key's spec, by (namespace, name),
    in one statement. A row counts only under the digest its own key asked for, so two
    namespaces' registrations of one name never merge."""
    params = _keyed(keys)
    if not params["keys"]:
        return {}
    with decision_reads():
        found = await (ch or _default_client()).query_all(
            "SELECT namespace, source_name, spec_digest, operation, definition, probe_state, "
            "probed_at, probe_reason, consecutive_failures "
            f"FROM {SPECS} FINAL WHERE {_KEYS} AND operation != '' AND deleted = 0 "
            "ORDER BY namespace, source_name, operation LIMIT {lim:UInt32}",
            params={"org": org, **params},
        )
    asked = {(ns, name): digest for ns, name, digest in params["keys"]}
    out: dict[tuple[str, str], list[ActiveOp]] = {}
    for r in found:
        key = (str(r["namespace"]), str(r["source_name"]))
        op = specs.stored_operation(json.loads(r["definition"]))
        if asked.get(key) == r["spec_digest"] and op is not None:
            out.setdefault(key, []).append(active_op(op, r))
    return {k: tuple(v) for k, v in out.items()}


async def keyed_rows(
    org: str, keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """Every row of each (namespace, name, digest) key's spec, whole, by its key, in one
    statement; a key with no digest reads nothing."""
    params = _keyed(keys)
    if not params["keys"]:
        return {}
    with decision_reads():
        found = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {SPECS} FINAL WHERE {_KEYS} AND deleted = 0 "
            "ORDER BY namespace, source_name, spec_digest, operation LIMIT {lim:UInt32}",
            params={"org": org, **params},
        )
    out: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in found:
        out.setdefault(
            (str(r["namespace"]), str(r["source_name"]), str(r["spec_digest"])), []
        ).append(r)
    return out


def active_op(op: Operation, r: Mapping[str, Any]) -> ActiveOp:
    """`op` with the last probe its stored row `r` holds."""
    probed = r.get("probed_at")
    return ActiveOp(
        op,
        str(r["probe_state"]),
        probed_at=instant(probed) if isinstance(probed, datetime) else None,
        probe_reason=str(r.get("probe_reason") or ""),
        consecutive_failures=int(r.get("consecutive_failures") or 0),
    )


async def active_ops(
    org: str, namespace: str, name: str, digest: str, *, ch: _CHClient | None = None
) -> tuple[ActiveOp, ...]:
    """The operations of one registration's spec of `digest`."""
    found = await active_operations(org, [(namespace, name, digest)], ch=ch)
    return found.get((namespace, name), ())


async def headers(
    org: str, keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], Mapping[str, Any]]:
    """The card texts (`description`, `cards`) and the entity catalogues (`catalogues`,
    only when it declares some) of each (namespace, name, digest) key's spec, by
    (namespace, name), in one statement, kept only under the digest each key asked for and
    from a header of `HEADER_FORMAT`."""
    params = _keyed(keys)
    if not params["keys"]:
        return {}
    with decision_reads():
        found = await (ch or _default_client()).query_all(
            f"SELECT namespace, source_name, spec_digest, definition FROM {SPECS} FINAL "
            f"WHERE {_KEYS} AND operation = '' AND deleted = 0 LIMIT {{lim:UInt32}}",
            params={"org": org, **params},
        )
    asked = {(ns, name): digest for ns, name, digest in params["keys"]}
    out: dict[tuple[str, str], Mapping[str, Any]] = {}
    for r in found:
        key = (str(r["namespace"]), str(r["source_name"]))
        if asked.get(key) == r["spec_digest"] and (header := _header_of(r["definition"])):
            texts = {"description": header["description"], "cards": header["cards"]}
            if catalogues := header.get(specs.CATALOGUES):
                texts[specs.CATALOGUES] = catalogues
            out[key] = texts
    return out


async def header(
    org: str, namespace: str, name: str, digest: str, *, ch: _CHClient | None = None
) -> Mapping[str, Any]:
    """The card texts and the entity catalogues (only when it declares some) of one
    registration's spec of `digest`; {} for none."""
    found = await headers(org, [(namespace, name, digest)], ch=ch)
    return found.get((namespace, name), {})


# not a setting: the approved specs with catalogues one read of the deployment takes; one
# more row read past it says the read was cut
APPROVED_CATALOGUES_MAX: Final = 10_000


@dataclass(frozen=True, slots=True)
class ApprovedCatalogues:
    """The entity catalogues an approved spec declares, as its stored header holds them."""

    org: str
    namespace: str
    source_name: str
    spec_digest: str
    catalogues: tuple[Mapping[str, Any], ...]


async def approved_catalogues(
    *, ch: _CHClient | None = None
) -> tuple[list[ApprovedCatalogues], bool]:
    """Every approved spec of the deployment that declares entity catalogues, from the
    header rows of each registration's current approval, at most `APPROVED_CATALOGUES_MAX`,
    and whether that is all of them: False when the read was cut, or held a header of a
    format this build cannot read."""
    # A decision read: a declaration it misses is marked missing, then removed. Only the
    # header's format and catalogues: its card texts are most of its bytes.
    with decision_reads():
        found = await (ch or _default_client()).query_all(
            "SELECT org, namespace, source_name, spec_digest, "
            "JSONExtractRaw(definition, 'format') AS format, "
            "JSONExtractRaw(definition, 'catalogues') AS catalogues "
            f"FROM {SPECS} FINAL "
            "WHERE operation = '' AND state = 'active' AND deleted = 0 "
            "AND JSONLength(definition, 'catalogues') > 0 "
            "AND (org, namespace, source_name, spec_digest) IN "
            f"(SELECT org, namespace, source_name, active_spec FROM {TABLE} FINAL "
            "WHERE deleted = 0 AND active_spec != '') "
            "ORDER BY org, namespace, source_name LIMIT {lim:UInt32}",
            params={"lim": APPROVED_CATALOGUES_MAX + 1},
        )
    complete = len(found) <= APPROVED_CATALOGUES_MAX
    out: list[ApprovedCatalogues] = []
    for r in found[:APPROVED_CATALOGUES_MAX]:
        if json.loads(str(r["format"]) or "null") != HEADER_FORMAT:
            complete = False
            continue
        out.append(
            ApprovedCatalogues(
                str(r["org"]),
                str(r["namespace"]),
                str(r["source_name"]),
                str(r["spec_digest"]),
                tuple(json.loads(str(r["catalogues"]))),
            )
        )
    return out, complete


async def probes_due(
    due_s: int,
    *,
    max_age_s: int,
    deployment_tier: str,
    refused: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[DueOp]:
    """The approved operations of every registration serving within `max_age_s` of its
    last passing check, and not held for its tier on a deployment of `deployment_tier`,
    whose last probe ran `due_s` or more ago, the longest unprobed first, of every org but
    those `refused`. A stored operation this build cannot read is left out."""
    found = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, source_name, spec_digest, definition FROM {SPECS} FINAL "
        f"WHERE {_ACTIVE_OPS} AND probed_at < now64(3) - toIntervalSecond({{due:UInt32}}) "
        f"AND (org, namespace, source_name, spec_digest) IN ({_PROBED} "
        "AND org NOT IN {refused:Array(String)}) "
        "ORDER BY probed_at LIMIT {lim:UInt32}",
        params={
            "due": due_s,
            "max_age": max_age_s,
            "dep": deployment_tier,
            "refused": list(refused),
            "lim": limit,
        },
    )
    out: list[DueOp] = []
    for r in found:
        op = specs.stored_operation(json.loads(r["definition"]))
        if op is not None:
            out.append(
                DueOp(
                    str(r["org"]),
                    str(r["namespace"]),
                    str(r["source_name"]),
                    str(r["spec_digest"]),
                    op,
                )
            )
    return out


async def op_row(
    org: str,
    namespace: str,
    name: str,
    digest: str,
    operation: str,
    *,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """One operation's stored row of the spec of `digest`, whole, a deleted one included;
    None when none was written. A decision statement: a probe write carries it forward."""
    with sequential_reads(), decision_reads():
        found = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {SPECS} FINAL WHERE {_KEY} "
            "AND spec_digest = {digest:String} AND operation = {op:String} LIMIT 1",
            params={"org": org, "ns": namespace, "name": name, "digest": digest, "op": operation},
        )
    return found[0] if found else None


async def failing_count(
    *, max_age_s: int, deployment_tier: str, ch: _CHClient | None = None
) -> int:
    """How many approved operations of registrations serving within `max_age_s` of their
    last passing check, and not held for their tier on a deployment of `deployment_tier`,
    across every org, failed their last probe."""
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n FROM {SPECS} FINAL WHERE {_ACTIVE_OPS} "
        "AND probe_state = 'failing' "
        f"AND (org, namespace, source_name, spec_digest) IN ({_PROBED})",
        params={"max_age": max_age_s, "dep": deployment_tier},
    )
    return int(row["n"]) if row else 0
