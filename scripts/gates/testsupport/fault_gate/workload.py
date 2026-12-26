"""The fault gate's workload: four orgs that share namespace names, user ids, session ids
and memory keys, writers and readers at about 20 requests a second each (a hosted rung's
orgs and rates instead, rungs.py), the preload, the erasures and the reads after a
quiesce. Every request lands in the ledger with its send
and answer times, which the oracle judges.

Every written text carries its own sentinel `fg:<org>:<write id>`. The ledger's times are
the gate's wall clock (time.time()), as the store scan's row times are.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from scripts.gates.testsupport.fault_gate import oracle, schedule
from scripts.gates.testsupport.fault_gate.oracle import Erasure, Hit, Ident, Read, ReadBack, Write

AGENT = "fg"
# The person whose turns the speaker erasure removes, and the one who stays.
PERSON = ("Ana Ruiz", "ana.ruiz@example.com")
OTHER = ("Ben Ortiz", "ben.ortiz@example.com")
REQUESTER = "fault-gate"
WRITES_PER_S = 20.0
READS_PER_S = 20.0
# Requests one org may have in flight, so a stalled store does not pile up thousands.
IN_FLIGHT = 24
TIMEOUT_S = 60.0
_WORDS = (
    "ledger harbour copper violet signal meadow lantern quartz orbit canyon ember falcon "
    "glacier hollow island jasmine kettle lagoon marble nectar oyster pepper quiver raven "
    "saddle timber umbra velvet willow yonder zephyr anchor bramble cinder drizzle"
).split()


def text(rng: random.Random, sentinel: str, words: int = 24) -> str:
    return f"{sentinel} " + " ".join(rng.choice(_WORDS) for _ in range(words))


@dataclass
class Answer:
    status: int
    body: Any
    code: str = ""
    committed: bool | None = None
    unknown: bool = False
    # The client's exception when no answer came (status 0).
    error: str = ""

    def __str__(self) -> str:
        said = f"{self.status} {self.code}"
        return f"{said} ({self.error})" if self.error else said


def sign_as_the_servers(root: str = schedule.JWT_SECRET) -> None:
    """This process signs as kid `default` under the root the servers verify that kid with
    (schedule.JWT_SECRET locally, the cell's at a hosted rung), not under its own settings'
    secret. The gate calls it once, at its start."""
    from server.auth import keyring
    from server.settings import settings

    settings.jwt_secret = root
    keyring.sign_with_root_only()


class Tokens:
    """A JWT per org, signed under the servers' root (`sign_as_the_servers`), renewed well
    before it ends."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}

    def get(self, org: str, admin: bool = False) -> str:
        from server.auth.jwt import mint_token

        key = (org, "admin" if admin else "org")
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < 1200:
            return cached[1]
        if admin:
            token = mint_token(
                "fault-gate-admin",
                org,
                ["*"],
                ["platform_admin"],
                ttl_seconds=3600,
                is_service_account=False,
            )
        else:
            token = mint_token(f"fault-gate-{org}", org, ["*"], ["org_admin"], ttl_seconds=3600)
        self._cache[key] = (time.monotonic(), token)
        return token


class Client:
    def __init__(self, tokens: Tokens, connections: int = 200) -> None:
        self.tokens = tokens
        # Every connection kept open between requests, so a rung's rate is not spent on
        # handshakes.
        limits = httpx.Limits(max_connections=connections, max_keepalive_connections=connections)
        self.http = httpx.AsyncClient(timeout=TIMEOUT_S, limits=limits, trust_env=False)

    async def call(
        self, url: str, op: str, body: Mapping[str, Any], *, org: str, admin: bool = False
    ) -> Answer:
        headers = {"Authorization": f"Bearer {self.tokens.get(org, admin)}"}
        try:
            r = await self.http.post(f"{url}/v1/{op}", json=body, headers=headers)
        except httpx.HTTPError as e:
            return Answer(0, None, "CONNECTION", unknown=True, error=f"{type(e).__name__}: {e}")
        try:
            data = r.json()
        except ValueError:
            data = None
        if r.is_success:
            return Answer(r.status_code, data)
        detail = (data or {}).get("detail") if isinstance(data, dict) else None
        detail = detail if isinstance(detail, dict) else {}
        return Answer(
            r.status_code,
            data,
            str(detail.get("code", "")),
            detail.get("committed"),
            bool(detail.get("outcome_unknown")),
        )

    async def close(self) -> None:
        await self.http.aclose()


@dataclass
class Ledger:
    writes: list[Write] = field(default_factory=list)
    reads: list[Read] = field(default_factory=list)
    erasures: list[Erasure] = field(default_factory=list)
    other: list[dict[str, Any]] = field(default_factory=list)
    # The reads a hosted rung's ledger did not keep (Workload.bounded).
    reads_not_kept: int = 0
    _next: int = 0

    def next_id(self) -> int:
        self._next += 1
        return self._next

    def dump(self, path: Path) -> None:
        with path.open("w") as out:
            for kind, rows in (
                ("write", self.writes),
                ("read", self.reads),
                ("erasure", self.erasures),
            ):
                for row in rows:
                    out.write(json.dumps({"kind": kind, **asdict(row)}, default=str) + "\n")
            for other in self.other:
                out.write(json.dumps({"kind": "other", **other}, default=str) + "\n")


# The writes a search finds, and the search that finds each.
_SEARCHED = {
    "memory.set": "memory.search",
    "memory.update_by_id": "memory.search",
    "memory.bulk_set": "memory.search",
    "knowledge.upsert": "knowledge.search",
}


def _sentinels(data: Any) -> tuple[str, ...]:
    return tuple(sorted(oracle.sentinels(json.dumps(data, default=str)))) if data else ()


def _results(body: Any) -> list[dict[str, Any]]:
    if not isinstance(body, dict):
        return []
    rows = body.get("results") or body.get("rows") or []
    return [r for r in rows if isinstance(r, dict)]


def _short(body: Any) -> bool:
    """A search that reported a shortfall: a coverage leg with a reason, or `degraded`."""
    if not isinstance(body, dict):
        return False
    if body.get("degraded"):
        return True
    coverage = body.get("coverage") or {}
    legs = coverage.get("legs") if isinstance(coverage, dict) else None
    return bool(coverage.get("reason")) or any(
        isinstance(leg, dict) and leg.get("reason") for leg in legs or ()
    )


def _stored_scope(op: schedule.Op) -> tuple[str, str]:
    """The user and session `op`'s write is stored under. A document's body names neither,
    so it is stored under '-' for both."""
    if op.op == "knowledge.upsert":
        return "-", "-"
    return op.user_id, op.session_id


class Workload:
    """The writers, readers, erasures and admin changes, over servers A, B and C.

    At a hosted rung (`bounded`) the ledger keeps only the reads the oracle's read checks
    could fault (`_judgeable`) and counts the rest: a run at a rung's rate sends millions,
    which would not fit in the gate's memory, and the checks find nothing in the others."""

    def __init__(
        self,
        seed: int,
        urls: Mapping[str, str],
        out: Path,
        *,
        orgs: tuple[str, ...] = schedule.ORGS,
        rates: Mapping[str, Mapping[str, float]] | None = None,
        connections: int = 200,
        bounded: bool = False,
    ) -> None:
        self.seed = seed
        self.urls = dict(urls)
        # Servers a call may name that a random pick never takes (a hosted rung's eraser).
        self.named: dict[str, str] = {}
        self.out = out
        self.orgs = orgs
        # Each of the local rung's orgs (schedule.ORGS), whose names the erasure scopes and
        # the meetings use, and the org of this run standing for it.
        self.standing = dict(zip(schedule.ORGS, orgs, strict=False))
        # "write" and "read" -> op -> requests a second over every org; None for the local
        # rung's shares at WRITES_PER_S and READS_PER_S.
        self.rates = rates
        self.bounded = bounded
        self.ledger = Ledger()
        self.client = Client(Tokens(), connections)
        # The phase running, and (phase, "sent" | "skipped" | "unanswered", op) -> count:
        # the requests the loops sent, those the in-flight cap skipped and those that got
        # no answer.
        self.phase = ""
        self.counts: Counter[tuple[str, str, str]] = Counter()
        self.rng = random.Random(seed)
        self.running = False
        self.stopped_orgs: set[str] = set()
        self.meetings: dict[str, list[str]] = defaultdict(list)
        self.churn = False
        self._tasks: list[asyncio.Task[Any]] = []
        self._in_flight: dict[int, Write] = {}
        self._memory_ids: dict[Ident, str] = {}
        self._acked: dict[str, list[Write]] = defaultdict(list)
        # Erasure id -> the writes it covers that a search can return, found once.
        self._covered: dict[int, list[Write]] = {}
        # With `bounded`: each memory key's highest version an acknowledged write stored.
        self._newest: dict[Ident, int] = {}

    # -- requests ---------------------------------------------------------------------------

    def url(self, server: str | None = None) -> str:
        if server:
            return self.named.get(server) or self.urls[server]
        return self.rng.choice(list(self.urls.values()))

    def org(self, local: str) -> str:
        """The org of this run that stands for `local`, one of schedule.ORGS."""
        return self.standing[local]

    def waiting(self, since: float) -> int:
        """The writes sent at `since` or later still waiting for their answer."""
        return sum(1 for w in self._in_flight.values() if w.sent >= since)

    def acknowledged_since(self, at: float) -> bool:
        """Whether a write sent after `at` was acknowledged, looking from the ledger's newest
        end, since writes join it as they are answered."""
        for w in reversed(self.ledger.writes):
            if w.answered < at:
                return False
            if w.sent > at and w.acknowledged():
                return True
        return False

    def _write(self, op: str, org: str, namespace: str, key: str, **kw: Any) -> Write:
        wid = self.ledger.next_id()
        w = Write(wid, op, org, namespace, key, sentinel=f"fg:{org}:{wid}", agent=AGENT, **kw)
        return w

    def _record(self, w: Write, a: Answer) -> None:
        w.answered = time.time()
        w.status, w.code, w.committed, w.unknown_outcome = a.status, a.code, a.committed, a.unknown
        self.ledger.writes.append(w)
        if w.acknowledged():
            self._acked[w.org].append(w)
            if self.bounded and w.op in oracle.MEMORY_WRITES and w.stored_at_key():
                self._newest[w.ident()] = max(w.version, self._newest.get(w.ident(), 0))

    async def write(self, op: schedule.Op, server: str | None = None) -> None:
        if self.blocked(op):
            return
        user_id, session_id = _stored_scope(op)
        if op.op == "memory.bulk_set":
            await self.bulk_set(
                op.org,
                op.namespace,
                [op.key, f"{op.key}-b", f"{op.key}-c"],
                user_id,
                session_id,
                server,
            )
            return
        w = self._write(op.op, op.org, op.namespace, op.key, user_id=user_id, session_id=session_id)
        ident = w.ident()
        body: dict[str, Any] = {"org": op.org}
        value = text(self.rng, w.sentinel)
        name = op.op
        if op.op == "memory.update_by_id" and ident in self._memory_ids:
            body |= {"memory_id": self._memory_ids[ident], "value": value}
        elif op.op in ("memory.set", "memory.update_by_id"):
            name = w.op = "memory.set"
            body |= self._ident(op) | {"memory_key": op.key, "value": value}
        elif op.op == "memory.delete":
            body |= self._ident(op) | {"memory_key": op.key}
            w.sentinel = ""
        elif op.op == "knowledge.upsert":
            w.key = f"https://docs.example.com/{op.org}/{op.namespace}/{op.key}"
            body |= {
                "namespace": op.namespace,
                "source_uri": w.key,
                "content": value,
                "title": op.key,
            }
        elif op.op == "conversation.append":
            w.key = f"turn-{w.id}"
            body |= {
                "namespace": op.namespace,
                "agent": AGENT,
                "thread_id": op.session_id,
                "role": "user",
                "content": value,
                "user_id": op.user_id,
            }
        self._in_flight[w.id] = w
        w.sent = time.time()
        try:
            a = await self.client.call(self.url(server), name, body, org=op.org)
        finally:
            self._in_flight.pop(w.id, None)
        self._count_unanswered(op.op, a)
        if isinstance(a.body, dict):
            w.version = int(a.body.get("version") or a.body.get("new_version") or 0)
            w.memory_id = str(a.body.get("memory_id") or body.get("memory_id") or "")
            w.row_status = str(a.body.get("status") or "")
            w.verdict = str(a.body.get("conflict_verdict") or "")
            w.merged_into = str(a.body.get("merged_into_key") or "")
            w.duplicate_of = str(a.body.get("duplicate_of") or "")
            if op.op == "conversation.append":
                w.stored = a.body.get("stored") is not False
            if w.memory_id and w.version:
                self._memory_ids[ident] = w.memory_id
        self._record(w, a)

    def _ident(self, op: schedule.Op) -> dict[str, str]:
        return {
            "namespace": op.namespace,
            "agent": AGENT,
            "user_id": op.user_id,
            "session_id": op.session_id,
        }

    async def bulk_set(
        self,
        org: str,
        namespace: str,
        keys: list[str],
        user_id: str = "-",
        session_id: str = "-",
        server: str | None = None,
    ) -> None:
        """One memory.bulk_set: a ledger row per entry, judged as a write of its key."""
        rid = self.ledger.next_id()
        entries = [
            self._write(
                "memory.bulk_set",
                org,
                namespace,
                k,
                user_id=user_id,
                session_id=session_id,
                request=rid,
            )
            for k in keys
        ]
        body = {
            "org": org,
            "namespace": namespace,
            "agent": AGENT,
            "user_id": user_id,
            "session_id": session_id,
            "entries": [
                {"memory_key": w.key, "value": text(self.rng, w.sentinel)} for w in entries
            ],
        }
        sent = time.time()
        for w in entries:
            w.sent = sent
            self._in_flight[w.id] = w
        try:
            a = await self.client.call(self.url(server), "memory.bulk_set", body, org=org)
        finally:
            for w in entries:
                self._in_flight.pop(w.id, None)
        self._count_unanswered("memory.bulk_set", a)
        out = a.body if isinstance(a.body, dict) else {}
        written = {r.get("memory_key"): r for r in out.get("written") or () if isinstance(r, dict)}
        lists = {
            name: set(out.get(name) or ())
            for name in (
                "merged",
                "proposed",
                "duplicates",
                "conflicted",
                "rejected_pinned",
                "skipped_pinned",
                "skipped_protected",
                "skipped_locked",
                "skipped_blacklisted",
                "skipped_review_required",
            )
        }
        keepers = out.get("identity_duplicates") or {}
        for w in entries:
            r = written.get(w.key) or {}
            w.version = int(r.get("version") or 0)
            w.memory_id = str(r.get("memory_id") or "")
            w.verdict = str(r.get("conflict_verdict") or "")
            w.peers = tuple(
                str(p.get("memory_key", "")) for p in r.get("peers") or () if isinstance(p, dict)
            )
            w.lists = tuple(sorted(name for name, keys in lists.items() if w.key in keys))
            w.keeper = str(keepers.get(w.key, ""))
            if w.keeper:
                w.verdict = "identity_duplicate"
            if w.memory_id and w.version:
                self._memory_ids[w.ident()] = w.memory_id
            self._record(w, a)

    async def read(self, op: schedule.Op, server: str | None = None, query: str = "") -> None:
        if not query:
            acked = self._acked.get(op.org) or []
            sample = self.rng.choice(acked) if acked else None
            query = sample.sentinel if sample and sample.sentinel else op.key
        rid = self.ledger.next_id()
        ident: Ident = (op.org, op.namespace, AGENT, op.user_id, op.session_id, op.key)
        body: dict[str, Any] = {"org": op.org, "namespace": op.namespace}
        asked = None
        if op.op in ("memory.get", "memory.history"):
            body |= self._ident(op) | {"memory_key": op.key}
            if op.op == "memory.history":
                body["limit"] = 5
            asked = ident
        else:
            body |= {"query": query, "top_k": 10}
        r = Read(rid, op.op, op.org, time.time(), 0.0, asked=asked)
        a = await self.client.call(self.url(server), op.op, body, org=op.org)
        r.answered, r.status, r.code = time.time(), a.status, a.code
        self._count_unanswered(op.op, a)
        if 200 <= a.status < 300:
            r.hits, r.found, r.short = self._hits(op, a.body)
        if not self.bounded or self._judgeable(r):
            self.ledger.reads.append(r)
        else:
            self.ledger.reads_not_kept += 1

    def _count_unanswered(self, op: str, a: Answer) -> None:
        if a.status == 0:
            self.counts[(self.phase, "unanswered", op)] += 1

    def _judgeable(self, r: Read) -> bool:
        """Whether a check of oracle.during_reads could fault `r`, judged with what is known
        once it is answered, which is all those checks read of a read sent earlier: another
        org's sentinel (I3); its org has an erasure that completed before it was sent (I2);
        or a version below the highest this key's acknowledged writes stored, a superset of
        those the monotonic check (I1) fails."""
        if not 200 <= r.status < 300:
            return False
        done = (e for e in self.ledger.erasures if e.t_done is not None and e.t_done < r.sent)
        if any(e.org == r.org for e in done):
            return True
        if any(oracle.sentinel_org(s) != r.org for h in r.hits for s in h.sentinels):
            return True
        if r.op in ("memory.get", "memory.history") and r.asked is not None:
            newest = self._newest.get(r.asked)
            answered = max((h.version for h in r.hits), default=0)
            return newest is not None and (not r.found or answered < newest)
        return not r.short and any(
            h.version and h.version < self._newest.get(h.ident(), 0) for h in r.hits
        )

    def _hits(self, op: schedule.Op, body: Any) -> tuple[tuple[Hit, ...], bool, bool]:
        if not isinstance(body, dict):
            return (), False, False
        if op.op == "memory.get":
            found = bool(body.get("found", True))
            hit = Hit(
                op.org,
                op.namespace,
                op.key,
                int(body.get("version") or 0),
                _sentinels(body.get("value")),
                AGENT,
                op.user_id,
                op.session_id,
            )
            return ((hit,) if found else ()), found, False
        if op.op == "memory.history":
            rows = _results(body)
            hits = tuple(
                Hit(
                    op.org,
                    op.namespace,
                    op.key,
                    int(r.get("version") or 0),
                    _sentinels(r),
                    AGENT,
                    op.user_id,
                    op.session_id,
                )
                for r in rows
            )
            return hits, bool(rows), False
        hits = tuple(
            Hit(
                op.org,
                str(r.get("namespace") or op.namespace),
                str(r.get("memory_key") or r.get("source_uri") or ""),
                int(r.get("version") or 0),
                _sentinels(r),
                str(r.get("agent") or AGENT),
                str(r.get("user_id") or "-"),
                str(r.get("session_id") or "-"),
            )
            for r in _results(body)
        )
        # Another org's sentinel anywhere in the answer is a cross-org read.
        stray = tuple(s for s in _sentinels(body) if oracle.sentinel_org(s) != op.org)
        if stray:
            hits += (Hit(op.org, op.namespace, "", 0, stray),)
        return hits, True, _short(body)

    # -- erasure scopes ---------------------------------------------------------------------

    def blocked(self, op: schedule.Op) -> bool:
        """Whether a writer must not send `op`: its org stopped, or an erasure's scope holds
        it while writes there are stopped (a quiet scope from its request on, a contended one
        from t_stop to t_done)."""
        if op.org in self.stopped_orgs:
            return True
        user_id, session_id = _stored_scope(op)
        probe = Write(
            0,
            op.op,
            op.org,
            op.namespace,
            op.key,
            agent=AGENT,
            user_id=user_id,
            session_id=session_id,
        )
        for e in self.ledger.erasures:
            if not e.holds(probe):
                continue
            if not e.contended or (e.t_stop is not None and e.t_done is None):
                return True
        return False

    async def erase(
        self,
        scope_type: str,
        org: str,
        value: str,
        *,
        contended: bool = False,
        server: str | None = None,
        meetings: tuple[str, ...] = (),
    ) -> Erasure:
        """One erasure.request, followed to its end. A quiet scope's writers stop first, and
        the request goes once no write in its scope is in flight."""
        if scope_type == "session":
            value = json.dumps({"namespace": schedule.NAMESPACES[0], "session_id": value})
        if scope_type == "speaker":
            value = PERSON[0]
        e = Erasure(
            self.ledger.next_id(),
            scope_type,
            org,
            value,
            float("inf"),
            contended,
            meetings=meetings,
        )
        self.ledger.erasures.append(e)
        for _ in range(int(TIMEOUT_S * 10)):  # a write's timeout at most
            if contended or not any(e.holds(w) for w in self._in_flight.values()):
                break
            await asyncio.sleep(0.1)
        body: dict[str, Any] = {
            "org": org,
            "scope_type": scope_type,
            "scope_value": value,
            "requester": REQUESTER,
            "reference": f"fg-{e.id}",
        }
        if scope_type == "speaker":
            body = await self._speaker_body(org, e)
        e.t_send = time.time()
        a = await self.client.call(self.url(server), "erasure.request", body, org=org)
        self._seen(e, a.body if 200 <= a.status < 300 else None)
        await self.follow(e, server)
        return e

    async def _speaker_body(self, org: str, e: Erasure) -> dict[str, Any]:
        from loom.erasure import speaker_request_from_preview

        namespace = schedule.NAMESPACES[0]
        request = {"org": org, "namespaces": [namespace], "identifiers": {"emails": [PERSON[1]]}}
        a = await self.client.call(self.url(), "erasure.speaker_preview", request, org=org)
        if not 200 <= a.status < 300:
            raise RuntimeError(f"erasure.speaker_preview answered {a}")
        body = speaker_request_from_preview(
            {"request": request, "answer": a.body}, requester=REQUESTER, reference=f"fg-{e.id}"
        )
        return {"org": org, **body}

    def _seen(self, e: Erasure, body: Any) -> None:
        if not isinstance(body, dict):
            return
        e.ref = str(body.get("erasure_id") or e.ref)
        state = str(body.get("status") or e.state)
        if state != "in_progress" and e.t_stop is None:
            e.t_stop = time.time()
        if state == "completed" and e.t_done is None:
            e.t_done = time.time()
            e.census = body.get("census") or {}
        e.state = state
        e.failure_reason = str(body.get("failure_reason") or "")

    async def listed(self, e: Erasure, server: str | None = None) -> dict[str, Any]:
        """`e`'s saga row in erasure.list, found by its reference; empty until the request
        wrote it."""
        a = await self.client.call(
            self.url(server), "erasure.list", {"org": e.org, "limit": 500}, org=e.org
        )
        return next((r for r in _results(a.body) if r.get("reference") == f"fg-{e.id}"), {})

    async def follow(self, e: Erasure, server: str | None = None, until: float = 3600.0) -> None:
        """Poll erasure.status (finding the saga in erasure.list by its reference when the
        request's answer was lost) until it completes, fails for good, or `until` passes."""
        end = time.monotonic() + until
        while e.state == "in_progress" and time.monotonic() < end:
            await asyncio.sleep(2.0)
            if not e.ref:
                e.ref = str((await self.listed(e, server)).get("erasure_id") or "")
                continue
            a = await self.client.call(
                self.url(server), "erasure.status", {"erasure_id": e.ref}, org=e.org
            )
            if 200 <= a.status < 300:
                self._seen(e, a.body)

    # -- loops ------------------------------------------------------------------------------

    def start(self) -> None:
        self.running = True
        for org in self.orgs:
            self._tasks.append(asyncio.create_task(self._loop(org, "write", self.write)))
            self._tasks.append(asyncio.create_task(self._loop(org, "read", self.read)))
        self._tasks.append(asyncio.create_task(self._probe()))
        self._tasks.append(asyncio.create_task(self._churn()))

    async def stop(self) -> None:
        self.running = False
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for _ in range(int(TIMEOUT_S * 5)):  # a write's timeout at most
            if not self._in_flight:
                break
            await asyncio.sleep(0.2)

    def rate(self, kind: str) -> float:
        """Requests a second of `kind` over every org."""
        if self.rates is None:
            return WRITES_PER_S if kind == "write" else READS_PER_S
        return sum(self.rates[kind].values())

    async def _loop(
        self, org: str, kind: str, send: Callable[[schedule.Op], Awaitable[None]]
    ) -> None:
        period = len(self.orgs) / self.rate(kind)
        rates = self.rates[kind] if self.rates is not None else None
        gate = asyncio.Semaphore(IN_FLIGHT)
        pending: set[asyncio.Task[None]] = set()
        # Each op is due a period after the last was due, so time spent sending does not
        # lower the rate; a loop more than a period late starts again from now.
        due = time.monotonic()

        async def one(op: schedule.Op) -> None:
            async with gate:
                await send(op)

        ops = schedule.ops(self.seed, org, kind, rates, stands_for=self.stands_for(org))
        for op in ops:
            if not self.running:
                break
            if gate.locked():
                self.counts[(self.phase, "skipped", op.op)] += 1
            else:
                self.counts[(self.phase, "sent", op.op)] += 1
                task = asyncio.create_task(one(op))
                pending.add(task)
                task.add_done_callback(pending.discard)
            due = max(due + period, time.monotonic())
            await asyncio.sleep(due - time.monotonic())

    def stands_for(self, org: str) -> str:
        """The org of schedule.ORGS that `org` stands for, or itself."""
        return next((local for local, o in self.standing.items() if o == org), org)

    async def _probe(self) -> None:
        """Every second, a keyed search for a covered sentinel of each completed erasure:
        no read that began after t_done may return one."""
        while self.running:
            await asyncio.sleep(1.0)
            for e in list(self.ledger.erasures):
                if e.t_done is None or e.scope_type == "speaker":
                    continue
                if e.id not in self._covered:
                    # Final once t_done is set: a covered write was answered before t_send.
                    self._covered[e.id] = [
                        w for w in self.ledger.writes if w.op in _SEARCHED and e.covers(w)
                    ]
                covered = self._covered[e.id]
                if not covered:
                    continue
                w = self.rng.choice(covered)
                op = schedule.Op(
                    _SEARCHED[w.op], e.org, w.namespace, w.user_id, w.session_id, w.key
                )
                await self.read(op, query=w.sentinel)

    async def _churn(self) -> None:
        """While `churn` is set (F2, F3 and F8): namespace registrations and updates, which
        the security mirror carries, and grants."""
        n = 0
        while self.running:
            await asyncio.sleep(5.0)
            if not self.churn:
                continue
            n += 1
            org = self.orgs[n % 3]
            calls = [
                (
                    "namespace.register",
                    {"org": org, "namespace": f"churn-{n}", "description": f"churn {n}"},
                ),
                (
                    "namespace.register",
                    {
                        "org": org,
                        "namespace": schedule.NAMESPACES[n % 4],
                        "description": f"rev {n}",
                    },
                ),
                (
                    "grants.create",
                    {
                        "org": org,
                        "namespace": schedule.NAMESPACES[n % 4],
                        "subject": f"churn-{n}",
                        "role": "viewer",
                    },
                ),
            ]
            for op, body in calls:
                a = await self.client.call(self.url(), op, body, org=org)
                self.ledger.other.append(
                    {"op": op, "org": org, "status": a.status, "code": a.code, "at": time.time()}
                )

    # -- preload ----------------------------------------------------------------------------

    async def preload(
        self,
        memories: int,
        chunks: int,
        turns: int,
        meet: Callable[[list[dict[str, Any]]], list[str]],
    ) -> dict[str, Any]:
        """`memories` through memory.bulk_set, documents until `chunks` chunks, `turns` raw
        turns over the sessions, and two meetings an org."""
        gate = asyncio.Semaphore(8)
        per_ns = max(1, memories // (len(self.orgs) * len(schedule.NAMESPACES)))

        async def bulk(org: str, ns: str, start: int) -> None:
            async with gate:
                await self.bulk_set(
                    org, ns, [f"p-{i}" for i in range(start, min(start + 500, per_ns))]
                )

        await asyncio.gather(
            *(
                bulk(o, ns, s)
                for o in self.orgs
                for ns in schedule.NAMESPACES
                for s in range(0, per_ns, 500)
            )
        )
        made = 0
        n = 0
        while made < chunks:
            batch = []
            for org in self.orgs:
                n += 1
                batch.append(self._doc(org, schedule.NAMESPACES[n % 4], f"doc-{n}", gate))
            made += sum(await asyncio.gather(*batch))
            if n > chunks:  # a chunker that makes none would loop for ever
                break
        await asyncio.gather(
            *(
                self.write(
                    schedule.Op(
                        "conversation.append",
                        org,
                        schedule.NAMESPACES[0],
                        "-",
                        schedule.SESSIONS[i % 4],
                        "t",
                    )
                )
                for org in self.orgs
                for i in range(max(1, turns // len(self.orgs)))
            )
        )
        plan = self._meetings()
        uris = await asyncio.to_thread(meet, plan)
        for m, uri in zip(plan, uris, strict=True):
            self.meetings[m["org"]].append(uri)
            for (who, words), wid in zip(m["lines"], m["ids"], strict=True):
                self.ledger.writes.append(
                    Write(
                        wid,
                        "meeting",
                        m["org"],
                        m["namespace"],
                        uri,
                        sentinel=words.split()[0],
                        speaker=who,
                        sent=time.time(),
                        answered=time.time(),
                    )
                )
        memories = per_ns * len(self.orgs) * len(schedule.NAMESPACES)
        return {"memories": memories, "chunks": made, "documents": n, "meetings": len(uris)}

    async def _doc(self, org: str, ns: str, key: str, gate: asyncio.Semaphore) -> int:
        async with gate:
            w = self._write(
                "knowledge.upsert", org, ns, f"https://docs.example.com/{org}/{ns}/{key}"
            )
            paragraphs = "\n\n".join(text(self.rng, w.sentinel, 120) for _ in range(5))
            body = {
                "org": org,
                "namespace": ns,
                "source_uri": w.key,
                "content": paragraphs,
                "title": key,
            }
            w.sent = time.time()
            a = await self.client.call(self.url("A"), "knowledge.upsert", body, org=org)
            self._record(w, a)
            return int((a.body or {}).get("chunks_created") or 0) if isinstance(a.body, dict) else 0

    def _meetings(self) -> list[dict[str, Any]]:
        plan = []
        for org in self.standing.values():
            for n in range(2):
                ids, lines = [], []
                for i in range(6):
                    wid = self.ledger.next_id()
                    who = PERSON if i % 2 == 0 else OTHER
                    ids.append(wid)
                    lines.append((who[0], text(self.rng, f"fg:{org}:{wid}", 12)))
                plan.append(
                    {
                        "org": org,
                        "namespace": schedule.NAMESPACES[0],
                        "source": "Weekly planning",
                        "title": f"Planning {n + 1}",
                        "people": [PERSON, OTHER],
                        "lines": lines,
                        "ids": ids,
                    }
                )
        return plan

    # -- reads after a quiesce --------------------------------------------------------------

    async def readback(
        self, deleted: set[str], writes: list[Write] | None = None
    ) -> tuple[dict[Ident, ReadBack], dict[tuple[str, str, str], ReadBack]]:
        """Every memory key `writes` (default: the ledger's) wrote through memory.bulk_get
        (1,000 a call), and every document through knowledge.get, through server A."""
        by_scope: dict[tuple[str, str, str, str, str], set[str]] = defaultdict(set)
        docs: set[tuple[str, str, str]] = set()
        for w in self.ledger.writes if writes is None else writes:
            if w.org in deleted:
                continue
            if w.op in oracle.MEMORY_WRITES:
                by_scope[w.ident()[:5]].add(w.key)
                for k in (w.merged_into, w.keeper, w.duplicate_of, *w.peers):
                    if k:
                        by_scope[w.ident()[:5]].add(k)
            elif w.op in oracle.DOCUMENT_WRITES:
                docs.add((w.org, w.namespace, w.key))
        gate = asyncio.Semaphore(8)
        memory: dict[Ident, ReadBack] = {}
        documents: dict[tuple[str, str, str], ReadBack] = {}

        async def bulk(scope: tuple[str, str, str, str, str], keys: list[str]) -> None:
            org, ns, agent, user, session = scope
            body = {
                "org": org,
                "namespace": ns,
                "agent": agent,
                "user_id": user,
                "session_id": session,
                "memory_keys": keys,
            }
            async with gate:
                a = await self._retry(
                    lambda: self.client.call(self.url("A"), "memory.bulk_get", body, org=org)
                )
            results = (a.body or {}).get("results") or {}
            for k in keys:
                r = results.get(k)
                memory[(*scope, k)] = (
                    ReadBack(
                        True,
                        int(r.get("version") or 0),
                        str(r.get("memory_id") or ""),
                        str(r.get("status") or ""),
                        _sentinels(r.get("value")),
                    )
                    if isinstance(r, dict) and r.get("found", True)
                    else ReadBack(False)
                )

        async def doc(org: str, ns: str, uri: str) -> None:
            async with gate:
                a = await self._retry(
                    lambda: self.client.call(
                        self.url("A"),
                        "knowledge.get",
                        {"org": org, "namespace": ns, "source_uri": uri},
                        org=org,
                    )
                )
            ok = 200 <= a.status < 300 and isinstance(a.body, dict) and a.body.get("found", True)
            documents[(org, ns, uri)] = ReadBack(
                bool(ok),
                int((a.body or {}).get("version") or 0) if ok else 0,
                sentinels=_sentinels(a.body) if ok else (),
            )

        jobs = [
            bulk(s, sorted(keys)[i : i + 1000])
            for s, keys in by_scope.items()
            for i in range(0, len(keys), 1000)
        ]
        jobs += [doc(*d) for d in sorted(docs)]
        await asyncio.gather(*jobs)
        return memory, documents

    async def _retry(self, call: Callable[[], Awaitable[Answer]]) -> Answer:
        """A read after the quiesce, retried through a transient refusal; the last answer."""
        a = await call()
        for _ in range(5):
            if a.status not in (0, 429, 502, 503, 504):
                break
            await asyncio.sleep(2.0)
            a = await call()
        if a.status == 0 or a.status >= 500 or a.status == 429:
            raise RuntimeError(f"a read after the quiesce kept failing: {a}")
        return a

    async def visibility(self, faults: Iterable[float], deleted: set[str]) -> list[str]:
        """Search visibility, sampled: 1,000 seeded keys and up to 1,000 writes acknowledged
        within 60 s of a fault's start or heal, each found by a keyed search within 60 s. A
        write answered `pending` has longer, by the time the orphan scan takes to reach it,
        since a fault can lose the step that stores its search document."""
        by_ident: dict[Ident, list[Write]] = defaultdict(list)
        for w in self.ledger.writes:
            if w.op in oracle.MEMORY_WRITES:
                by_ident[w.ident()].append(w)
        live = []
        for ws in by_ident.values():
            acks = [w for w in ws if w.acknowledged()]
            if not acks:
                continue
            w = max(acks, key=oracle.order)
            # A later write whose outcome or version is not known may hold the key instead.
            if oracle.open_after(ws, w):
                continue
            if (
                w.op == "memory.set"
                and w.org not in deleted
                and w.stored_at_key()
                and w.sentinel
                and not any(e.covers(w) or e.overlaps(w) for e in self.ledger.erasures)
            ):
                live.append(w)
        rng = random.Random(self.seed)
        sample = rng.sample(live, min(1000, len(live)))
        marks = list(faults)
        near = [
            w for w in live if any(abs(w.answered - t) <= 60 for t in marks) and w not in sample
        ][:1000]
        gate = asyncio.Semaphore(32)
        missed: list[str] = []

        async def find(w: Write) -> None:
            body = {"org": w.org, "namespace": w.namespace, "query": w.sentinel, "top_k": 10}
            bound = 60
            if w.verdict == "pending":
                bound += schedule.ORPHAN_GRACE_S + schedule.ORPHAN_SCAN_S
            end = time.monotonic() + bound
            while time.monotonic() < end:
                async with gate:  # for the call alone: a row not found yet holds no turn
                    a = await self.client.call(self.url("A"), "memory.search", body, org=w.org)
                if any(w.sentinel in _sentinels(r) for r in _results(a.body)):
                    return
                await asyncio.sleep(5.0)
            missed.append(
                f"request {w.id} ({w.org}/{w.namespace}/{w.key}) not found by search in {bound} s"
            )

        await asyncio.gather(*(find(w) for w in sample + near))
        return missed
