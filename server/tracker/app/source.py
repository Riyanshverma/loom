"""The live tracker source as other packages reach it, and the gate its reads
pass through.

`tracker_source(org, namespace)` opens a namespace's source; `nearest_items`
is the vector read over loom's own index of the record. `_AppGate` is what the
store's admission and bounded read need from outside the store: the
self-service registry's refresh and the store a binding reads now, the QA client
(credential and read) or, for a binding on Loom's store, `loom_gate`, the
record-contract check, the directory's classification of a restricted namespace and the
namespace's relation registry. It is installed when this package is imported.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.tracker.app import loom_gate
from server.tracker.domain import store_loom
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.relation_names import RelationNames
from server.tracker.domain.scope import ReadScope
from server.tracker.store import source as store_source
from server.tracker.store.embed import EmbedHit, TrackerEmbedRepo
from server.tracker.store.source.base import install_gate


class _AppGate:
    """Each method answers for the binding's store: Loom's own (`loom_gate`) or an
    external database read through its credential's client."""

    async def refresh_sources(self) -> None:
        from server.tracker.app import registry_sources

        await registry_sources.refresh_db_sources()

    async def active_binding(self, cfg: Any) -> Any | None:
        """`cfg` bound to the store its registry row names now (`reconciled_store`: at most
        a second old, and read again with the registry when it names another store or spec
        than this process's snapshot), None for a row that is gone or retired. Any other key
        than a registry key is the operator's, configured or not, whose JSON declares
        external sources only, so its bindings read no row; a registry key
        (`is_registry_key`) reads its row, one this snapshot no longer holds included.
        Raises `TrackerUnavailable` when the row cannot be read."""
        from server.tracker.app import registry_sources
        from server.tracker.domain import sources
        from server.tracker.domain.namespaces import tracker_namespace

        if not sources.is_registry_key(cfg.source):
            return cfg
        row, refreshed = await registry_sources.reconciled_store(
            cfg.org, sources.key_name(cfg.source), cfg.store, cfg.store_spec
        )
        if refreshed:
            cfg = tracker_namespace(cfg.org, cfg.namespace)
        if row is None or not row.active or cfg is None:
            return None
        spec = store_loom.parse_spec(row.store_spec_json) if row.store == "loom" else None
        return dataclasses.replace(cfg, store=row.store, store_spec=spec)

    def configured(self, cfg: Any) -> bool:
        from server.tracker.domain import sources

        if cfg.store == "loom":
            return loom_gate.configured(cfg)
        return bool(sources.credential_configured(cfg.credential))

    async def ensure_contract(self, cfg: Any) -> None:
        from server.tracker.app import contract

        if cfg.store == "loom":
            await loom_gate.ensure(cfg)
            return
        await contract.ensure(cfg)

    async def is_restricted(self, org: str, namespace: str) -> bool:
        from server.identity.app import namespace_classification

        return bool(await namespace_classification.is_restricted(org, namespace))

    async def relations(self, org: str, namespace: str) -> RelationNames:
        from server.identity.app import namespace_ontology

        return RelationNames.of(await namespace_ontology.load_relations(org, namespace))

    async def read_scope(self, cfg: Any) -> ReadScope:
        if cfg.store == "loom":
            return await loom_gate.read_scope(cfg)
        return ReadScope(digest=cfg.scope_key)

    async def edges(
        self, source: Any, refs: Sequence[str], rel_types: Sequence[str] | None
    ) -> list[dict[str, Any]]:
        from server.tracker.app import loom_reads

        return await loom_reads.edges_for(source, refs, rel_types)

    async def query_rows(
        self,
        sql: str,
        params: dict[str, Any],
        *,
        cfg: Any,
        scope: ReadScope,
        tag: str,
        max_execution_s: float | None,
        query_settings: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        from server.tracker.store.source import qa_intel

        if cfg.store == "loom":
            return await loom_gate.query_rows(
                sql,
                params,
                scope=scope,
                tag=tag,
                max_execution_s=max_execution_s,
                query_settings=query_settings,
            )
        try:
            rows: list[dict[str, Any]] = await qa_intel.query_rows(
                sql,
                params,
                credential=cfg.credential,
                max_execution_s=max_execution_s,
                query_settings=query_settings,
            )
        except qa_intel.QaIntelUnavailable as e:
            raise TrackerUnavailable(str(e)) from e
        return rows


install_gate(_AppGate())


def tracker_source(org: str, namespace: str) -> store_source.TrackerSource:
    """The live source of one tracker namespace (the caller has authorized it)."""
    return store_source.TrackerSource(org, namespace)


async def nearest_items(
    org: str,
    namespace: str,
    *,
    vector: list[float],
    dim: int,
    limit: int = 50,
    kinds: list[str] | None = None,
    before: datetime | None = None,
    exclude: tuple[str, int] | None = None,
    numbers: list[int] | None = None,
) -> list[EmbedHit]:
    """The nearest live items of a tracker namespace to `vector`, a vector of the served
    embedder's model, in loom's own index of the record (`TrackerEmbedRepo.nearest`)."""
    from server.embedding.embedder import get_embedder

    return await TrackerEmbedRepo().nearest(
        org,
        namespace,
        vector=vector,
        dim=dim,
        limit=limit,
        kinds=kinds,
        before=before,
        exclude=exclude,
        numbers=numbers,
        model=get_embedder().model_name,
    )


__all__ = ["nearest_items", "tracker_source"]
