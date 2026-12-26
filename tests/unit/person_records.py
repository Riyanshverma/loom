"""Person records and decisions served through the statements the person address reads
make, for `person_identity.addresses` and `keys_of_address`: a `RecordingCH` answers the
holders, record and decision statements from the rows here by their parameters, so a
test counts the statements and checks what each one binds. A statement runs at NOW and
serves a record as `entity_records.LIVE_WINDOW` does: live, or retired less than its
bound `history_days` before."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth import authz
from server.core import instances
from server.memory.app import entity_read, person_identity
from server.memory.domain.entity_kinds import pair_ends
from server.observability import metrics
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
T0 = datetime(2026, 2, 2, 9, 0)
NOW = T0 + timedelta(days=365)  # when every statement runs
HOLDERS = "ARRAY JOIN arrayIntersect(person_keys"
DECISIONS = "FROM loom.entity_pairs FINAL"
RECORDS = "FROM loom.entity_records FINAL"
ENDS = re.compile(r"ends(_\d+)?")


@dataclass(frozen=True)
class Rec:
    namespace: str
    key: str
    origin: str
    days: int  # first seen this many days after T0
    person_keys: tuple[str, ...]
    kind: str = "person"
    retired_days_ago: int | None = None  # retired this many days before NOW; None: live

    def served(self, history_days: int) -> bool:
        """Whether a statement binding `history_days` serves the record."""
        return self.retired_days_ago is None or self.retired_days_ago < history_days

    @property
    def address(self) -> str:
        return f"entity:{self.kind}/{self.key}"

    def row(self) -> dict[str, Any]:
        seen = T0 + timedelta(days=self.days)
        return {
            "namespace": self.namespace,
            "kind": self.kind,
            "key": self.key,
            "origin": self.origin,
            "partition": "",
            "names": [self.key.title()],
            "name_keys": [],
            "aliases": [],
            "match_keys": [],
            "person_keys": list(self.person_keys),
            "attributes": {},
            "state": "live" if self.retired_days_ago is None else "retired",
            "retired_at": (
                None
                if self.retired_days_ago is None
                else NOW - timedelta(days=self.retired_days_ago)
            ),
            "first_seen": seen,
            "last_seen": seen,
            "version": 1,
            "source_class": "",
        }


class Counter:
    def __init__(self) -> None:
        self.by: dict[str, int] = {}

    def add(self, n: int, attributes: dict[str, Any]) -> None:
        self.by[attributes["outcome"]] = self.by.get(attributes["outcome"], 0) + n


@dataclass
class People:
    """The org's person kinds, the records and decisions stored, which namespaces the
    caller reads, and the statements made."""

    ch: RecordingCH
    kinds: list[tuple[str, str]] = field(
        default_factory=lambda: [("people", "person"), ("people-hr", "person")]
    )
    records: list[Rec] = field(default_factory=list)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    reach: dict[str, bool | None] = field(
        default_factory=lambda: {"people": True, "people-hr": True}
    )
    counter: Counter = field(default_factory=Counter)

    def holders_reads(self) -> list[dict[str, Any]]:
        return [s.params for s in self.ch.statements(HOLDERS)]

    def decide(self, a: Rec, b: Rec, state: str, *, keep: Rec | None = None) -> None:
        left, right = pair_ends(a.address, b.address)
        self.decisions.append(
            {
                "namespace": a.namespace,
                "kind": a.kind,
                "left_address": left,
                "right_address": right,
                "decision_id": f"d{len(self.decisions) + 1}",
                "pair_kind": "record_record",
                "state": state,
                "name_score": 0.0,
                "shared_keys": [],
                "co_mentions": 0,
                "person_keys": [],
                "keep": keep.address if keep is not None else "",
                "reason": "",
                "opened_at": T0,
                "decided_at": T0,
                "revoked_at": None,
                "version": 1,
            }
        )

    def _served(self, p: dict[str, Any]) -> list[Rec]:
        wanted = {tuple(pair) for pair in p["pairs"]}
        return [
            r
            for r in self.records
            if (r.namespace, r.kind) in wanted and r.served(p["history_days"])
        ]

    def _holders(self, sql: str, p: dict[str, Any]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        per_key: dict[str, int] = {}
        for r in self._served(p):
            for pk in (k for k in r.person_keys if k in p["keys"]):
                if per_key.get(pk, 0) < p["pool"]:
                    per_key[pk] = per_key.get(pk, 0) + 1
                    rows.append({"pk": pk, **r.row()})
        return rows

    def _records(self, sql: str, p: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            r.row()
            for r in self.records
            if r.namespace in p["nss"] and r.kind == p["kind"] and r.key in p["keys"]
            if r.served(p["history_days"])
        ]

    def decisions_reads(self) -> list[dict[str, Any]]:
        return [s.params for s in self.ch.statements(DECISIONS)]

    def _decisions(self, sql: str, p: dict[str, Any]) -> list[dict[str, Any]]:
        # the ends, bound in `ends`, `ends_1`, ... when one parameter cannot carry them; a
        # page in sort key order past the decision the one before ended on
        ends = {e for name, part in p.items() if ENDS.fullmatch(name) for e in part}
        past = (p["dn"], p["dl"], p["dr"], p["dd"])
        return sorted(
            (
                d
                for d in self.decisions
                if d["namespace"] in p["nss"]
                and d["kind"] == p["kind"]
                and d["left_address"] in ends
                and d["right_address"] in ends
                and _at(d) > past
            ),
            key=_at,
        )[: p["n"]]


def _at(d: dict[str, Any]) -> tuple[str, str, str, str]:
    """A decision's place in the pairs table's sort key."""
    return (d["namespace"], d["left_address"], d["right_address"], d["decision_id"])


def install(monkeypatch: pytest.MonkeyPatch) -> People:
    """An org whose person records are `People`'s, read by a caller whose reach it holds,
    with every replica able to hold a decision."""
    world = People(RecordingCH())
    world.ch.on(HOLDERS, world._holders).on(DECISIONS, world._decisions)
    world.ch.on(RECORDS, world._records).install(monkeypatch)

    async def person_kinds(org: str) -> tuple[tuple[str, str], ...]:
        return tuple(world.kinds)

    async def row_reach(org: str, ns: str, role: Any) -> bool | None:
        return world.reach.get(ns, False)

    async def fleet_at_cached(migration: int) -> bool:
        return True

    monkeypatch.setattr(person_identity, "person_kinds", person_kinds)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(entity_read, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(metrics, "_person_address", world.counter)
    return world
