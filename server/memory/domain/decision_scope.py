"""The scope a mined decision is one record in (docs/architecture/decision-lineage.md,
Versions and scopes): a namespace. A candidate is placed only onto the extractor's
decisions of its own scope, and a version carries its target's scope. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Scope:
    list_origin: str  # '' for the namespace scope
    store: str  # the namespace the rows live in

    @property
    def value(self) -> str:
        """The record key `scope` of a decision of this scope: '' for the namespace."""
        return self.list_origin


def scope_of(namespace: str) -> Scope:
    """The scope a document's decisions are placed in: its target namespace."""
    return Scope(list_origin="", store=namespace)


def scope_value(record: Mapping[str, Any]) -> str:
    """The scope a stored decision record names; '' (the namespace) when none."""
    return str(record.get("scope") or "")
