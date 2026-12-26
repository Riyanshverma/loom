"""The source's core: the admission gate every read passes (kill switch,
configuration, contract, restricted classification, declared audience), each
table's scope clause (`server/tracker/domain/scope.py`), and the one bounded,
cached read (`_rows`) with the process-wide cache behind it. Every reader family subclasses
`SourceBase`. What admission and the read need from outside the store (the
source registry's refresh, the credential and client, the contract check,
the directory's classification) comes through a `SourceGate`, installed
once by the app layer (`server/tracker/app/source.py`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from server.core.errors import caller_text
from server.core.listed_names import quoted_name, quoted_scope
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings
from server.tracker.domain import sources as _sources
from server.tracker.domain import store_loom
from server.tracker.domain.catalogue import TEMPLATES, parts_lacking
from server.tracker.domain.contract import (
    OPTIONAL,
    REQUIRED,
    ContractFailed,
    ContractReport,
    lacking_in,
)
from server.tracker.domain.current import CurrentRead, rule_counted
from server.tracker.domain.errors import AudienceRequired, TrackerUnavailable
from server.tracker.domain.item_ids import (
    EARLIER_MAX,
    FAMILY_OF_TABLE,
    LEGACY_KIND,
    end_forms_sql,
    end_in_sql,
    forms_sql,
    id_forms,
)
from server.tracker.domain.mapping import MappingError
from server.tracker.domain.relation_names import RelationNames
from server.tracker.domain.scope import (
    CONTAINER_TABLES,
    ITEM_TABLES,
    RESTRICTED_ONLY,
    ReadScope,
    ScopeClause,
    bugs_scope,
    scope_sql,
    settings_held,
)
from server.tracker.store.source import contract_reports
from server.tracker.store.source.sql import KIND_TABLES, held_refs

if TYPE_CHECKING:
    from server.tracker.domain.namespaces import TrackerNamespace

log = logging.getLogger(__name__)

# Where a namespace admin declares or widens a restricted namespace's audience. The
# refusals reach agents: they name this place, never the op.
_AUDIENCE_PLACE = "the dashboard's Trackers list on the Repositories page (Edit audience)"

# A read's rows by source, read and arguments, kept the TTL from its read's start.
_cache: TtlCache[str, list[dict[str, Any]]] = TtlCache(
    lambda: settings.tracker_live_cache_ttl_s, name="tracker.source_rows", maxsize=4096
)


def reset_cache_for_tests() -> None:
    _cache.clear()


async def no_rows() -> list[dict[str, Any]]:
    """The rows of a read left out, awaited beside the reads that run."""
    return []


# The tables a reader's statement names in the binding's database: the record contract's.
_TABLES = "|".join(sorted({*REQUIRED, *OPTIONAL}))


def _in_database(sql: str, was: str, now: str) -> str:
    """`sql` with each contract table it names in database `was` named in `now` instead.
    Only a table moves: where `was` is also an alias, the columns it qualifies stay."""
    return re.sub(rf"(?<![\w.]){re.escape(was)}\.(?=(?:{_TABLES})\b)", lambda _: f"{now}.", sql)


class SourceGate(Protocol):
    """What a read needs from outside the store, for either store a binding reads (an
    external database, or Loom's own: `cfg.store`). `query_rows` raises
    `TrackerUnavailable` when the client cannot serve (breaker open,
    credential unset); `ensure_contract` raises `ContractFailed` when the
    schema falls short. `active_binding` is the namespace bound to the store its
    binding reads now, which may be newer than the snapshot `cfg` came from (None: no
    longer configured; `TrackerUnavailable` when it cannot be read). `read_scope` is what
    the caller reads of the binding, fixed once per request; `edges` the strong links of
    items over Loom's store, read by their keys."""

    async def refresh_sources(self) -> None: ...

    async def active_binding(self, cfg: Any) -> Any | None: ...

    def configured(self, cfg: Any) -> bool: ...

    async def ensure_contract(self, cfg: Any) -> None: ...

    async def is_restricted(self, org: str, namespace: str) -> bool: ...

    async def relations(self, org: str, namespace: str) -> RelationNames: ...

    async def read_scope(self, cfg: Any) -> ReadScope: ...

    async def edges(
        self, source: Any, refs: Sequence[str], rel_types: Sequence[str] | None
    ) -> list[dict[str, Any]]: ...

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
    ) -> list[dict[str, Any]]: ...


_gate: SourceGate | None = None


def require_live_serve() -> None:
    """Refuse a tracker read while the kill switch `tracker_live_serve` is off: every read
    of a namespace (`SourceBase._bind`) and of a whole binding over Loom's store."""
    if not bool(settings.tracker_live_serve):
        raise TrackerUnavailable("LOOM_TRACKER_LIVE_SERVE is off")


def install_gate(gate: SourceGate) -> None:
    global _gate
    _gate = gate


def _the_gate() -> SourceGate:
    if _gate is None:
        raise TrackerUnavailable("the tracker source gate is not installed")
    return _gate


class SourceBase:
    """One tracker namespace's identity, guards and bounded read, which every
    reader family builds on. Constructed per request (as `TrackerSource`);
    the cache and the clients are process-wide."""

    def __init__(self, org: str, namespace: str) -> None:
        from server.tracker.domain.namespaces import tracker_namespace

        self.org = org
        self.namespace = namespace
        self.cfg = tracker_namespace(org, namespace)
        # the source's database; an unknown namespace never reads
        self.db = self.cfg.database if self.cfg is not None else ""
        # the namespace's relation registry, read once per request (`_relation_names`);
        # the lock makes readers gathered on one source share that read
        self._names: RelationNames | None = None
        self._names_lock = asyncio.Lock()
        # what this request's caller reads of the binding (`read_scope`), read once
        self._read_scope: ReadScope | None = None
        self._scope_lock = asyncio.Lock()
        # the store the binding reads now (`_bind`), read once, or its refusal; `_unbound_db`
        # is the snapshot's database, which a statement formatted before it names
        self._bound = False
        self._unbindable: TrackerUnavailable | None = None
        self._bind_lock = asyncio.Lock()
        self._unbound_db = self.db

    # -- guards ----------------------------------------------------------------

    @property
    def known(self) -> bool:
        return self.cfg is not None

    async def lacking(
        self,
        needs: Iterable[str],
        *,
        any_of: Sequence[Sequence[str]] = (),
        unknown_lacks: bool = False,
    ) -> list[str]:
        """Which of `needs` (`table`, `table.column` or a setting input), and of the
        groups `any_of` of which one will do, the source does not hold: a table it does
        not provide, a column it lacks or reads as a default, a restricted repository
        Loom's setting does not name (`contract.lacking_in`). Admission runs first, as
        before a read, so an unchecked source is checked before the verdict; with no
        report cached only a setting input can be lacking. A table the check was refused
        is lacking; one it left unknown is not, so the read runs, unless `unknown_lacks`
        — for a part of a larger read, which an absent table would fail as a whole.
        Raises `TrackerUnavailable` as a read would."""
        report, held = await self._inputs()
        return lacking_in(
            report, needs, any_of=any_of, unknown_lacks=unknown_lacks, settings_set=held
        )

    async def _parts_lacking(self, template: str) -> dict[str, list[str]]:
        """Each part of `template`'s answer whose inputs the source lacks, with those
        inputs (`catalogue.parts_lacking`)."""
        report, held = await self._inputs()
        return parts_lacking(TEMPLATES[template], report, settings_set=held)

    @staticmethod
    async def _read_parts(
        reads: Mapping[str, Callable[[], Awaitable[list[dict[str, Any]]]]],
        lacking: Mapping[str, list[str]],
    ) -> dict[str, list[dict[str, Any]]]:
        """The rows of each part of `reads` not in `lacking`, read side by side; a
        lacking part is not read and has no key."""
        held = [part for part in reads if part not in lacking]
        return dict(zip(held, await asyncio.gather(*(reads[p]() for p in held)), strict=True))

    async def _inputs(self) -> tuple[ContractReport | None, frozenset[str]]:
        """What decides whether an input is held, after admission: the source's contract
        report (`_report`), and the setting inputs Loom's own configuration holds."""
        await self._admit()
        return self._report(), settings_held()

    def _report(self) -> ContractReport | None:
        """The source's contract report: a binding on Loom's store's from its spec, an
        external source's as last cached under its credential. A binding switched to
        Loom's store may still have an external report cached under the same name, so the
        cache is never read for it."""
        if self.cfg is None:
            return None
        if self.cfg.store == "loom":
            spec = self.cfg.store_spec
            return store_loom.report(spec) if spec is not None else None
        return contract_reports.cached(self.cfg.credential)

    @property
    def on_loom(self) -> bool:
        """Whether the binding reads Loom's own store, as last read: the snapshot's word
        until `_bind` binds the store it reads now (`reads_loom`, `repos`)."""
        return self.cfg is not None and self.cfg.store == "loom"

    async def reads_loom(self) -> bool:
        """Whether the binding reads Loom's own store, once `_bind` bound the store it reads
        now, for a caller that picks its path before its first read: the binding's point
        read alone, never the store's contract check. When binding refuses, the snapshot's
        word, so a caller that reads no tracker row decides all the same; a read that
        follows refuses. A reader that answers nothing over Loom's store asks
        `_bound_on_loom`, which raises the refusal to its caller. A leg that answers nothing
        there and is admitted first asks `admitted_on_loom`."""
        with contextlib.suppress(TrackerUnavailable):
            await self._bind()
        return self.on_loom

    async def admitted_on_loom(self) -> bool:
        """`reads_loom` for a leg that answers nothing over Loom's store and admits the
        binding first, as a read does: a binding on Loom's store passes `_admit`, so one
        admission refuses raises `TrackerUnavailable` here. A binding on an external
        database is admitted by its own first read."""
        if not await self.reads_loom():
            return False
        await self._admit()
        return True

    async def _bound_on_loom(self) -> bool:
        """`on_loom` once `_bind` bound the store the binding reads now, for a reader that
        answers nothing over Loom's store: a binding that refuses raises
        `TrackerUnavailable` here as from a read, never an empty answer."""
        await self._bind()
        return self.on_loom

    async def _look_up(self) -> None:
        """Read the namespace's configuration again after a registry refresh when this
        process's snapshot lacks it: a source another process registered shows up in
        this one's snapshot within `tracker_sources_refresh_seconds`."""
        if self.cfg is not None:
            return
        from server.tracker.domain.namespaces import tracker_namespace

        await _the_gate().refresh_sources()
        self.cfg = tracker_namespace(self.org, self.namespace)
        if self.cfg is not None:
            self.db = self._unbound_db = self.cfg.database

    async def read_scope(self) -> ReadScope:
        """What this request's caller reads of the binding, read once per instance (a
        request) after admission: over Loom's store the namespaces it may read and their
        label condition; over an external source the namespace's scope digest. A grant,
        classification, label, field class or relation registry state that cannot be read
        makes the read unavailable.

        Every read of a tracker namespace over Loom's store passes here; a binding's health
        builds its own scope over all its namespaces, behind the same kill switch
        (`loom_reads.health`). Each marks what its unit builds unkeepable
        (`degradations.unkeepable`): its rows follow this caller's reach and the documents
        an erasure removes, so no stored brief, memo or answer cache keeps them, only the
        rows cache under the scope's digest, for at most `tracker_loom_store_cache_ttl_s`."""
        async with self._scope_lock:
            if self._read_scope is None:
                await self._admit()
                try:
                    self._read_scope = await _the_gate().read_scope(self.cfg)
                except TrackerUnavailable:
                    raise
                except Exception as e:
                    log.warning("tracker: the read scope failed: %s", type(e).__name__)
                    raise TrackerUnavailable(f"read scope: {caller_text(e)}") from e
            scope = self._read_scope
        if self.on_loom:
            degradations.unkeepable()
        return scope

    async def _loom_edges(
        self, refs: Sequence[str], rel_types: Sequence[str] | None
    ) -> list[dict[str, Any]]:
        """The strong links of the items `refs` names over Loom's store, in `edges_from`'s
        shape, read by the items' own keys: a bound reader never reads the `edges`
        projection, which scans every link of the binding."""
        await self._admit()
        try:
            return await _the_gate().edges(self, refs, rel_types)
        except TrackerUnavailable:
            raise
        except Exception as e:
            log.warning("tracker loom store edges failed: %s", type(e).__name__)
            raise TrackerUnavailable(f"edges: {caller_text(e)}") from e

    async def _admit(self) -> None:
        """Every read passes here first: the binding (`_bind`), its credential or spec, its
        contract, and the fail-closed classification check for a restricted namespace."""
        await self._bind()
        assert self.cfg is not None
        if not _the_gate().configured(self.cfg):
            if self.cfg.store == "loom":
                raise TrackerUnavailable(
                    f"the stored spec of tracker source {_sources.key_name(self.cfg.source)!r} "
                    "does not parse"
                )
            raise TrackerUnavailable(
                f"tracker credential {self.cfg.credential!r} is not configured"
            )
        await self._admit_contract()
        if self.cfg.restricted:
            try:
                ok = await _the_gate().is_restricted(self.org, self.namespace)
            except Exception as e:
                # The reason reaches the caller: the error's kind; the text is logged.
                log.warning("tracker: the classification read failed: %s: %s", type(e).__name__, e)
                raise TrackerUnavailable(f"classification unavailable: {caller_text(e)}") from e
            if not ok:
                raise TrackerUnavailable(
                    f"{self.namespace} is configured restricted but its directory row is not"
                )
        self._require_audience()

    async def _bind(self) -> None:
        """The kill switch, the namespace's configuration, and the store its binding reads
        now, bound once per instance (a request) before anything reads its endpoint or
        credential: a switch made on any replica is served from the next request, whatever
        store this process's snapshot names. Nothing here reads the store itself. Raises
        `TrackerUnavailable` when the binding is not configured or cannot be read, to every
        reader of the request: the next request reads it again."""
        require_live_serve()
        await self._look_up()
        if self.cfg is None:
            raise self._unconfigured_refusal()
        async with self._bind_lock:
            if self._bound:
                return
            if self._unbindable is not None:
                raise self._unbindable
            try:
                cfg = await _the_gate().active_binding(self.cfg)
                if cfg is None:
                    raise self._unconfigured_refusal()
            except TrackerUnavailable as e:
                self._unbindable = e
                raise
            self.cfg, self.db, self._bound = cfg, cfg.database, True

    def _in_bound_database(self, sql: str) -> str:
        """`sql` naming the database of the store `_bind` bound: a statement formatted
        before admission names the snapshot's, which a switch made since may have left."""
        if self._unbound_db != self.db:
            return _in_database(sql, self._unbound_db, self.db)
        return sql

    def _require_audience(self) -> None:
        """A restricted namespace serves nothing until a namespace admin declares
        its audience. The text reaches agents: it names where a person declares it."""
        assert self.cfg is not None
        if self.cfg.restricted and not self.cfg.audience_declared:
            _sources._warn_once(
                f"audience:{self.org}/{self.namespace}",
                f"tracker namespace {self.namespace} is restricted and declares no audience; "
                "it serves nothing",
            )
            raise AudienceRequired(
                ["audience"],
                f"{quoted_name(self.namespace)} is a restricted tracker namespace with no "
                f"audience; it serves nothing until a namespace admin declares one in "
                f"{_AUDIENCE_PLACE}",
            )

    def _unreached(self, what: str, lacking: list[str]) -> AudienceRequired:
        """The refusal of a read the declared audience does not reach (`lacking` names its
        tables), with where a namespace admin widens it."""
        return AudienceRequired(
            lacking,
            f"the audience of {quoted_name(self.namespace)} does not reach {what}; a namespace "
            f"admin widens it in {_AUDIENCE_PLACE}",
        )

    async def _admit_contract(self) -> None:
        """The source serves only while its schema meets the
        record contract (read once per process per TTL through its own
        credential). A failed check names what is missing; a check that
        cannot read is the source being unavailable."""
        try:
            await _the_gate().ensure_contract(self.cfg)
        except ContractFailed as e:
            raise TrackerUnavailable(str(e)) from e
        except TrackerUnavailable:
            raise
        except Exception as e:
            log.warning("tracker: the contract check failed: %s: %s", type(e).__name__, e)
            raise TrackerUnavailable(f"contract check: {caller_text(e)}") from e

    async def _relation_names(self) -> RelationNames:
        """The namespace's relation names, read once per instance (a request), after
        admission, so a namespace that may not read never reads its registry. Readers
        gathered on one instance wait for the first read. Fails closed: an unread
        registry makes the read unavailable, never unfiltered."""
        async with self._names_lock:
            if self._names is None:
                await self._admit()
                self._names = await self._read_relation_names()
            return self._names

    async def _read_relation_names(self) -> RelationNames:
        try:
            return await _the_gate().relations(self.org, self.namespace)
        except TrackerUnavailable:
            raise
        except Exception as e:
            # an unread registry refuses the read: an unfiltered one would widen it
            log.warning("tracker: the relation registry read failed: %s: %s", type(e).__name__, e)
            raise TrackerUnavailable(f"relation registry unavailable: {caller_text(e)}") from e

    async def _spellings(self, *names: str) -> list[str]:
        """The stored spellings of the relation `names`, sorted; [] when the registry
        maps none, and the reader then skips its statement."""
        return (await self._relation_names()).spellings(*names)

    async def _relation_arrays(self, *names: str) -> tuple[list[str], list[str]]:
        """The stored spellings of the relation `names`, every relation's when none is
        named, sorted, and the relation name of each in the same order: an edge read's
        filter and its `transform` arrays. Both are empty when the registry spells none,
        and the reader then skips its statement."""
        registry = await self._relation_names()
        spellings = registry.spellings(*names) if names else registry.every()
        return spellings, registry.names(spellings)

    def _unconfigured_refusal(self) -> TrackerUnavailable:
        """The refusal for a namespace with no tracker configuration, the scope quoted as
        a refusal names it (`quoted_scope`)."""
        return TrackerUnavailable(
            f"{quoted_scope(self.org, self.namespace)} is not a configured tracker namespace"
        )

    def _cfg(self) -> TrackerNamespace:
        """The namespace's configuration, once it may read at all. An unconfigured
        namespace has no predicate to build — `TrackerUnavailable`, the same answer
        `_admit` gives — and a restricted one without an audience none either."""
        if self.cfg is None:
            raise self._unconfigured_refusal()
        self._require_audience()
        return self.cfg

    def _item_scope(self, alias: str = "") -> str:
        """The item tables' clause, with a trailing " AND ": the namespace's
        repositories, and their private rows only where the audience reaches."""
        return scope_sql(self._cfg(), "github_issues", alias=alias).sql + " AND "

    def _readable_ids(self, *tables: str) -> str:
        """A subquery of every edge-end form (`_end_forms`) of every row of `tables` the
        namespace reads. A read that counts edges counts only those whose other end is one
        of them: an edge to a row out of scope changes nothing it answers. It scans the
        tables under the scope, so only pass-time reads use it."""
        scope = self._item_scope()
        return " UNION ALL ".join(
            f"SELECT f FROM {self.db}.{table} FINAL ARRAY JOIN {self._end_forms(table)} AS f"
            f" WHERE {scope}1"
            for table in tables
        )

    def _ids_follow_upstream(self, table: str) -> bool:
        """Whether `table`'s ids may follow `upstream_id`: its source maps the column or
        holds it, by its cached contract report. With none cached yet they may, and so
        before `_bind` bound the store the binding reads now, whose report a switch may have
        changed: comparing both forms never misses an end."""
        report = self._report() if self._bound else None
        return report is None or report.has_column(table, "upstream_id")

    def _end_forms(self, table: str) -> str:
        """The edge-end forms a row of `table` answers to, an `Array(UUID)` expression: its
        `id`, and its `source_id` form where its id may follow `upstream_id`, since an edge
        row names its ends by `source_id` (`item_ids.end_forms_sql`). Every statement that
        compares an issue or PR row with an edge end reads it, or `_end_in`."""
        return end_forms_sql(table, upstream=self._ids_follow_upstream(table))

    def _end_in(self, table: str, subquery: str) -> str:
        """Whether a row of `table` is an edge end among the ids `subquery` selects, over
        the forms `_end_forms` gives, under one `IN` (`item_ids.end_in_sql`)."""
        return end_in_sql(table, subquery, upstream=self._ids_follow_upstream(table))

    async def _audience_column(self, table: str) -> bool:
        """Whether the source holds a real `audience` column on `table`, from its contract
        report. A clause is built before its read's first statement, so admission runs
        here first: its contract check caches the report, which a cold replica does not
        hold yet, and without it no audience value would be read."""
        await self._admit()
        self._cfg()
        rep = self._report()
        return rep is not None and rep.has_column(table, "audience")

    async def _current(self, table: str) -> CurrentRead:
        """`table`'s current rows on this source (`current.CURRENT`): the tier filter
        applies where the source holds the tier column, and a restricted-only table's
        rows carry the `audience` column its scope clause reads where the source holds
        one, so the clause applies to each key's current row."""
        await self._admit()
        audience = table in RESTRICTED_ONLY and await self._audience_column(table)
        return CurrentRead(
            table,
            self.db,
            tier_applies=self._tier_applies(table),
            carry=("audience",) if audience else (),
        )

    def _tier_applies(self, table: str) -> bool:
        """Whether the source holds `table`'s tier column, from its cached contract report."""
        rep = self._report()
        return rep is not None and rep.tier_applies(table)

    def counted(self, table: str) -> dict[str, Any]:
        """What a read over `table`'s current rows counted on this source, for an answer
        with no row to say it (`current.rule_counted`). It reads the contract report the
        read was admitted with, so it neither admits again nor fails once the read served."""
        return rule_counted(table, tier_applies=self._tier_applies(table))

    async def _restricted_clause(self, table: str, alias: str, what: str) -> ScopeClause:
        self._require_restricted(what or table)
        column = await self._audience_column(table)
        return scope_sql(self._cfg(), table, alias=alias, audience_column=column)

    async def _restricted_scope(self, table: str, *, alias: str = "", what: str = "") -> str:
        """A restricted-only table's clause; a standard namespace is refused first, naming
        `what` (the table when not given), and a table the audience does not reach raises
        `AudienceRequired`."""
        clause = await self._restricted_clause(table, alias, what)
        if not clause.admits:
            raise self._unreached(table, list(clause.lacking))
        return clause.sql

    async def _restricted_scope_or_none(
        self, table: str, *, alias: str = "", what: str = ""
    ) -> str | None:
        """`_restricted_scope` for one part of a larger read: None leaves the part out."""
        clause = await self._restricted_clause(table, alias, what)
        return clause.sql if clause.admits else None

    async def _bugs_scope(self) -> str:
        column = await self._audience_column("qa_bugs")
        return bugs_scope(self._cfg(), audience_column=column).sql

    def _scope_params(self) -> dict[str, list[str]]:
        cfg = self._cfg()
        return {
            "scope_repos": list(cfg.repos),
            "scope_containers": list(cfg.aud_containers),
            "scope_values": list(cfg.aud_values),
        }

    async def repos(self) -> list[str]:
        """The namespace's repositories as the store `_bind` bound spells them. A switch
        stores them as its target store spells them, so a snapshot that predates one spells
        them as the store left behind: a ref or a repository a reader names is named from
        here. When binding refuses, the snapshot's: the read that follows refuses alike."""
        with contextlib.suppress(TrackerUnavailable):
            await self._bind()
        if self.cfg is None:
            raise self._unconfigured_refusal()
        return list(self.cfg.repos)

    def _require_restricted(self, what: str) -> None:
        """Incidents, escalations, customers, Slack and instances name
        customers and production systems: only a RESTRICTED namespace serves
        them, whatever the credential could read."""
        if self.cfg is None or not self.cfg.restricted:
            raise TrackerUnavailable(
                f"{what} is served only through a restricted tracker namespace"
            )

    def _window(self, days: int) -> int:
        return max(1, min(int(days or 90), 3650))

    def _trunk_pr_pred(self) -> str:
        return f"{self._item_scope()}is_merged = 1 AND is_backport_pr = 0 AND is_cherrypick_pr = 0"

    # -- bounded, cached read -------------------------------------------------

    @staticmethod
    def _text_budget() -> int:
        """Budget of a range scan — a text-index read (160–730 ms live), the edge graph
        read, or a read of the instance table's current rows, which scans every row in
        the window to find the instances it counts and again to read their latest rows:
        300 ms is a point read's budget, and none of these is a point read."""
        return int(settings.tracker_live_text_budget_ms)

    async def _rows(
        self,
        tag: str,
        sql: str,
        params: dict[str, Any],
        *,
        cache_key: Any,
        budget_ms: int | None = None,
        ttl_s: float | None = None,
        query_settings: dict[str, Any] | None = None,
        bound: store_loom.ItemBound | None = None,
    ) -> list[dict[str, Any]]:
        """One bounded, cached read. `bound` says what the statement selects items by (refs,
        or one column's values): over Loom's store the projection reads only those items;
        an external source ignores it. A refs bound past `BOUND_REFS_MAX` reads in parts
        of that many refs, side by side, each a bound read, and answers the parts' rows
        joined. That is the whole read's answer for a statement that selects its rows item
        by item. One that orders, limits or aggregates across items does so only within
        each part, which suits only a caller that keys the rows by item, as `pr_files` and
        `embed_items_by_number` do. The cache key holds the caller's scope digest, so two
        callers who read different rows never share an entry."""
        await self._admit()
        assert self.cfg is not None
        step = store_loom.BOUND_REFS_MAX
        if self.on_loom and bound is not None and len(bound.refs) > step:
            refs = sorted(set(bound.refs))
            parts = await asyncio.gather(
                *(
                    self._rows(
                        tag,
                        sql,
                        params,
                        cache_key=[cache_key, i],
                        budget_ms=budget_ms,
                        ttl_s=ttl_s,
                        query_settings=query_settings,
                        bound=store_loom.ItemBound(refs=tuple(refs[i : i + step])),
                    )
                    for i in range(0, len(refs), step)
                )
            )
            return [row for part in parts for row in part]
        scope = await self.read_scope()
        args = json.dumps(cache_key, sort_keys=True, default=str)
        key = (
            f"{self.org}|{self.namespace}|{self.cfg.store}|{self.cfg.scope_key}|{scope.digest}"
            f"|{tag}|{args}"
        )
        # a deleted or erased document leaves the answers over Loom's store within this bound
        ttl_cap = float(settings.tracker_loom_store_cache_ttl_s) if self.on_loom else None
        hit = _cache.get(key) if ttl_cap != 0 else None
        if hit is not None:
            return hit
        sql, params = self._statement(tag, sql, params, scope, bound)
        started = time.monotonic()
        gate = _the_gate()
        ms = budget_ms if budget_ms else int(settings.tracker_live_budget_ms)
        budget_s = max(0.05, ms / 1000.0)
        try:
            rows = await asyncio.wait_for(
                gate.query_rows(
                    sql,
                    params,
                    cfg=self.cfg,
                    scope=scope,
                    tag=tag,
                    max_execution_s=budget_s if budget_ms else None,
                    query_settings=query_settings,
                ),
                timeout=budget_s,
            )
        except TrackerUnavailable:
            raise
        except TimeoutError as e:
            # the caller's deadline, not the upstream's failure: the read is
            # unavailable, the breaker stays closed
            raise TrackerUnavailable(f"{tag} exceeded {int(budget_s * 1000)} ms") from e
        except Exception as e:
            if self.cfg.store == "loom":
                # no statement text and no value: they name the caller's namespaces
                log.warning("tracker loom store %s failed: %s", tag, type(e).__name__)
            else:
                log.warning("tracker %s failed: %s: %s", tag, type(e).__name__, e)
            raise TrackerUnavailable(f"{tag}: {caller_text(e)}") from e
        ttl = float(ttl_s) if ttl_s else float(settings.tracker_live_cache_ttl_s)
        if ttl_cap is not None:
            ttl = min(ttl, ttl_cap)
        if not rows:
            ttl = min(ttl, 60.0)  # an unknown number may land within minutes
        if ttl > 0:  # a 0 cap stores nothing
            _cache.put(key, rows, ttl_s=ttl, started=started)
        return rows

    def _statement(
        self,
        tag: str,
        sql: str,
        params: dict[str, Any],
        scope: ReadScope,
        bound: store_loom.ItemBound | None,
    ) -> tuple[str, dict[str, Any]]:
        """A contract statement as the binding's store reads it, with the scope values it
        binds (the digest keys them in the cache). A read whose rows are cached never
        renders it."""
        assert self.cfg is not None
        sql = self._in_bound_database(sql)
        if self.cfg.store == "loom":
            spec = self.cfg.store_spec
            if spec is None:
                raise TrackerUnavailable(f"{tag}: the binding's stored spec does not parse")
            try:
                sql, extra = store_loom.rewrite(sql, spec, scope, bound)
            except MappingError as e:
                # The reason reaches the caller: the error's kind; the text is logged.
                log.warning("tracker %s: the store-loom rewrite refused: %s", tag, e)
                raise TrackerUnavailable(f"{tag}: {caller_text(e)}") from e
            params = {**params, **extra}
        else:
            # The statement names the contract's columns; the
            # source's report says how this source spells them
            report = contract_reports.cached(self.cfg.credential)
            if report is not None:
                sql = report.rewrite(sql, self.db)
        bound_scope = {k: v for k, v in self._scope_params().items() if "{" + k + ":" in sql}
        return sql, {**params, **bound_scope}

    async def _resolve_ids(
        self,
        ids: list[str],
        kinds: set[str],
        *,
        tag: str,
        cols: str = "id, source_id",
        budget_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """`source_id` (and `cols`) for document ids, each row with the id it was found
        under (`end_id`), reading only the tables the edge types name — an id lookup is a
        scan (ids are not in any sort key), so every table left out is a scan saved. An
        issue or PR row is found under every form an edge end names it by (`_end_forms`).
        Unknown or empty types fall back to issues and PRs; restricted tables only on a
        restricted namespace, and only those its audience reaches. Each leg carries its
        table's scope clause, so a far end outside the namespace resolves to nothing."""
        assert self.cfg is not None
        tables = {KIND_TABLES[k] for k in kinds if k in KIND_TABLES} or {
            "github_issues",
            "github_prs",
        }
        if not self.cfg.restricted:
            tables -= CONTAINER_TABLES
        if not ids or not tables:
            return []
        parts = []
        for table in sorted(tables):
            kind = next(k for k, t in KIND_TABLES.items() if t == table)
            if table in CONTAINER_TABLES:
                clause = await self._restricted_scope_or_none(table)
                if clause is None:
                    continue
                parts.append(
                    f"SELECT {cols}, id AS end_id, '{kind}' AS kind FROM {self.db}.{table} FINAL"
                    f" WHERE {clause} AND id IN {{ids:Array(UUID)}}"
                )
            else:
                parts.append(
                    f"SELECT {cols}, f AS end_id, '{kind}' AS kind FROM {self.db}.{table} FINAL"
                    f" ARRAY JOIN {self._end_forms(table)} AS f"
                    f" WHERE {self._item_scope()}f IN {{ids:Array(UUID)}}"
                )
        if not parts:
            return []
        return await self._rows(
            tag, " UNION ALL ".join(parts), {"ids": ids}, cache_key=[tag, ids], budget_ms=budget_ms
        )

    async def _our_items(
        self,
        refs: Sequence[str],
        *,
        tables: Sequence[str] = ("github_issues", "github_prs"),
        budget_ms: int | None = None,
    ) -> dict[str, str]:
        """Each id an edge row may name an item by → the item's `source_id`, for the rows of
        `tables` that `refs` name and the namespace reads (`_item_rows`). A ref with no row
        in scope has no form, so no edge of it is read."""
        rows = await self._item_rows("our_ids", refs, tables=tables, budget_ms=budget_ms)
        return self._forms_of(rows)

    async def _item_rows(
        self,
        tag: str,
        refs: Sequence[str],
        *,
        tables: Sequence[str] = ("github_issues", "github_prs"),
        cols: Sequence[str] = (),
        budget_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """The rows of `tables` that `refs` name and the namespace reads, each with `id`,
        `source_id`, `upstream_id`, its `family`, the extra columns `cols` and, when the
        source holds `item_aliases`, its earlier `source_id`s (`earlier`), in one statement."""
        wanted = sorted(set(refs))
        if not wanted:
            return []
        scope = self._item_scope()
        select = ", ".join(("id", "source_id", "upstream_id", *cols))
        sql = " UNION ALL ".join(
            f"SELECT {select}, '{FAMILY_OF_TABLE[t]}' AS family"
            f" FROM {self.db}.{t} FINAL WHERE {scope}source_id IN {{refs:Array(String)}}"
            for t in tables
        )
        aliased = not await self.lacking(("item_aliases",), unknown_lacks=True)
        if aliased:
            earlier = self._earlier_sql()
            sql = f"SELECT * FROM ({sql}) AS i LEFT JOIN ({earlier}) AS a USING (source_id)"
        return await self._rows(
            tag,
            sql,
            {"refs": wanted},
            cache_key=[wanted, list(tables), list(cols), aliased],
            budget_ms=budget_ms,
            bound=store_loom.ItemBound(refs=tuple(wanted)),
        )

    def _earlier_sql(self) -> str:
        """A subquery of each item among `{refs}` with its earlier `source_id`s (`earlier`),
        the `EARLIER_MAX` newest by `moved_at` in the source's optional `item_aliases`. A ref
        is the item's only when it moved from it last, the greatest `(moved_at, source_id)`
        as `_resolve_far` resolves a far end under it; a blank ref, the item's own and one
        a current item row holds (`held_refs`) are left out."""
        earlier = (
            f"(SELECT earlier_source_id FROM {self.db}.item_aliases"
            " WHERE source_id IN {refs:Array(String)})"
        )
        return f"""
            SELECT last_mover AS source_id, groupArray(earlier_source_id) AS earlier FROM (
                SELECT earlier_source_id, argMax(source_id, (moved_at, source_id)) AS last_mover,
                       max(moved_at) AS last_moved
                FROM {self.db}.item_aliases
                WHERE earlier_source_id IN {earlier}
                  AND earlier_source_id NOT IN ('', source_id)
                  AND earlier_source_id NOT IN ({held_refs(self.db, earlier)})
                GROUP BY earlier_source_id
                HAVING last_mover IN {{refs:Array(String)}}
                ORDER BY last_mover, last_moved DESC, earlier_source_id
                LIMIT {EARLIER_MAX} BY last_mover
            )
            GROUP BY last_mover"""

    @staticmethod
    def _forms_of(rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
        """Each id an edge row may name an item by (`item_ids.id_forms`) → its `source_id`,
        for item rows as `_item_rows` reads them."""
        out: dict[str, str] = {}
        for r in rows:
            sid = str(r["source_id"])
            forms = id_forms(
                "change" if r.get("family") == "change" else "issue",
                row_id=UUID(str(r["id"])),
                upstream_key=str(r.get("upstream_id") or ""),
                source_id=sid,
                earlier=r.get("earlier") or (),
            )
            out.update(dict.fromkeys(map(str, forms), sid))
        return out

    async def _resolve_far(
        self,
        ends: Mapping[str, str],
        *,
        tag: str,
        cols: str = "id, source_id",
        budget_ms: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        """The rows the far ends of edges name (`ends`: stored id → edge type), keyed by the
        stored id, each read under its table's scope: by every form an edge end names the
        row by (`_resolve_ids`), then, for an issue or PR end still unresolved, as an
        earlier form of a moved item through `item_aliases`, to the item's current row. Of
        two items that moved from one ref the last mover wins, the greatest
        `(moved_at, source_id)` as in `_earlier_sql`, and an earlier ref a current item row
        holds is that item's (`held_refs`). An end that resolves to nothing in scope is
        dropped with its edge, and never counted."""
        ids = sorted(ends)
        rows = await self._resolve_ids(
            ids, set(ends.values()), tag=tag, cols=cols, budget_ms=budget_ms
        )
        found = {str(r["end_id"]): r for r in rows}
        moved = [i for i in ids if i not in found and KIND_TABLES.get(ends[i]) in ITEM_TABLES]
        if not moved or await self.lacking(("item_aliases",), unknown_lacks=True):
            return found
        aliased = await self._rows(
            f"{tag}_moved",
            f"""SELECT f AS far_id, source_id, earlier_source_id FROM {self.db}.item_aliases
                ARRAY JOIN {forms_sql("earlier_source_id")} AS f
                WHERE f IN {{far:Array(UUID)}} AND earlier_source_id NOT IN ('', source_id)
                ORDER BY moved_at DESC, source_id DESC
                LIMIT 1 BY far_id""",
            {"far": moved},
            cache_key=moved,
            budget_ms=budget_ms,
        )
        if not aliased:
            return found
        scope = self._item_scope()
        cur = sorted({str(a["source_id"]) for a in aliased})
        earlier = sorted({str(a["earlier_source_id"]) for a in aliased})
        # the moved items' rows in scope, and which earlier refs a current row holds
        rows, held = await asyncio.gather(
            self._rows(
                f"{tag}_current",
                " UNION ALL ".join(
                    f"SELECT {cols}, '{LEGACY_KIND[family]}' AS kind FROM {self.db}.{table} FINAL"
                    f" WHERE {scope}source_id IN {{cur:Array(String)}}"
                    for table, family in FAMILY_OF_TABLE.items()
                ),
                {"cur": cur},
                cache_key=cur,
                budget_ms=budget_ms,
                bound=store_loom.ItemBound(refs=tuple(cur)),
            ),
            self._rows(
                "held_refs",
                held_refs(self.db, "{earlier:Array(String)}"),
                {"earlier": earlier},
                cache_key=earlier,
                budget_ms=budget_ms,
            ),
        )
        by_ref = {str(r["source_id"]): r for r in rows}
        taken = {str(h["source_id"]) for h in held}
        found.update(
            (str(a["far_id"]), by_ref[str(a["source_id"])])
            for a in aliased
            if str(a["source_id"]) in by_ref and str(a["earlier_source_id"]) not in taken
        )
        return found
