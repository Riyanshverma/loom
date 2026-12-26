"""A ClickHouse live source's stored row and a proven-query record's value, for the tests
of keeping, offering and receipting proven queries."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.live.domain.model import SourceRow
from server.live.domain.proven import run_tag

NS, NAME, RUN = "acme-shop", "orders", "assistant-0123"


def source_row(**over: Any) -> SourceRow:
    """The stored row of the live source `NAME` of `NS`, reading `shop.orders` and
    `shop.items` as its registration, every column but `over` at its value here."""
    columns = {f: "" for f in SourceRow.__dataclass_fields__} | {
        "org": "acme",
        "namespace": NS,
        "source_name": NAME,
        "source_id": "src-1",
        "version": 1,
        "deleted": False,
        "port": 8443,
        "secure": True,
        "generation": 1,
        "replica_hosts": [],
        "database": "shop",
        "objects": ["shop.orders", "shop.items"],
        "attested_objects": [],
        "value_columns": [],
        "ad_hoc_sql": 1,
        "cluster_reads": False,
        "engine": "clickhouse",
        "credential_mode": "service",
        "active_spec": "",
        "check_state": "ready",
        "check_ok_at": datetime(2026, 11, 2, 9),
    }
    return SourceRow.of(columns | over)


def proven_value(**over: Any) -> dict[str, Any]:
    """A proven query's value over `shop.orders` of `source_row`, every field but `over` at
    its value here."""
    return {
        "statement": "SELECT 1 FROM shop.orders WHERE id = {p1:Int64}",
        "params": [{"name": "p1", "type": "Int64"}],
        "example": {"p1": 7},
        "statement_digest": "a" * 64,
        "shape": "b" * 64,
        "tables": ["shop.orders"],
        "registration": f"{NS}/{NAME}",
        "source_id": "src-1",
        "columns": [],
        "as_of": "2026-11-02T10:00:00Z",
        "run": run_tag(RUN),
        **over,
    }
