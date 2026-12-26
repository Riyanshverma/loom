"""The statements of a vector class's shared graph index: the build's
(`server/core/vectors/index/build.py`) on the class's indexed base tables
(`classes.BASES`), its graph table `loom.<class>_hnsw` and its staging table
`loom.<class>_hnsw_staging`, and a search's candidate read. `ClassIndexStore` is the
build's `IndexStore` of one class. The statements on the class's state table are core's
(`server/core/vectors/index/state.py`), and so are the ones on the staging table that
every plane shares (`server/core/vectors/index/staging.py`).

An index row names its base table (`base`), the scope a search reads it under, the base
row's key (`item_key`) and its version: (scope, item_key, version) names one row of a
base. The walk moves along the class's base tables in the order of `BASES`, and in each
along its key, the order of its sort key; a cursor is the base's place in that order
and an `item_key`, which orders as the key does, so one range of the walk is a range of
the base table's primary key and of the index table's. Every insert carries
`materialize_skip_indexes_on_insert = 0`: the part is written without its graph, and a
merge builds it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from functools import cache
from typing import Any, Final

from server.core.ch import statement_timeout
from server.core.ch_class_settings import traffic_class_settings
from server.core.ch_writes import MAX_PARTITIONS_PER_INSERT
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import staging
from server.core.vectors.index import warm as warm_replicas
from server.core.vectors.index.classes import (
    BASES,
    CLASS_INDEXES,
    BaseSpec,
    VectorClass,
    bases_of,
    key_of,
    key_text,
)
from server.core.vectors.index.domain import (
    COUNT_NAMES,
    FILL_SECONDS,
    FILL_TIME_LIMIT_SECONDS,
    INDEX_INSERT_SETTINGS,
    METHOD,
    RESCORED_ROWS_PER_GRAPH,
    SEARCH_READ_MARGIN_SECONDS,
    SOURCE_SETTINGS,
    count_columns,
    graph_read_settings,
)

# A stored vector's key in a class's index: its base table, scope, item key and version.
Key = tuple[str, str, str, int]

INDEX_COLUMNS: Final = (
    "org",
    "namespace",
    "embedding_model",
    "base",
    "scope",
    "item_key",
    "version",
    "agent",
    "user_id",
    "session_id",
    "embedding",
)
_INDEX_COLUMNS = f"({', '.join(INDEX_COLUMNS)})"
_KEY = "base, scope, item_key, version"
_KEY_TYPE = "Array(Tuple(String, String, String, UInt64))"
_OF_INDEX = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
_OF_KEY = "({of_base:String}, {of_scope:String}, {of_key:String}, {of_v:UInt64})"
_REFERENCE = "{q:Array(Float32)}"
FILL_SETTINGS: Final[dict[str, Any]] = {
    **INDEX_INSERT_SETTINGS,
    **SOURCE_SETTINGS,
    "max_execution_time": FILL_SECONDS,
}
COUNTS_SETTINGS: Final[dict[str, Any]] = {
    **SOURCE_SETTINGS,
    "max_execution_time": FILL_TIME_LIMIT_SECONDS,
}
# The parts of the namespace's partitions, as the document index reads its own.
PARTS = (
    "SELECT count() AS parts, sum(rows) AS n, sum(if(secondary_indices_uncompressed_bytes > 0, "
    "least(rows, {graph_rows:UInt32}), rows)) AS estimate, groupArray(rows) AS part_rows, "
    "sum(bytes_on_disk) AS disk_bytes FROM system.parts "
    "WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)}"
)


# --- The statements on one base table ---


def _source_range(spec: BaseSpec, lower: bool, upper: bool) -> str:
    """The base table's rows of a range of the walk: keys after `{after}`, up to
    `{upto}`, each bound when the range has it."""
    terms = [f"{spec.key_sql} > {{after:{spec.key_type}}}"] if lower else []
    terms += [f"{spec.key_sql} <= {{upto:{spec.key_type}}}"] if upper else []
    return "".join(f" AND {t}" for t in terms)


def _index_range(lower: bool, upper: bool) -> str:
    """The index rows of the same range, by their item key."""
    terms = ["item_key > {after_key:String}"] if lower else []
    terms += ["item_key <= {upto_key:String}"] if upper else []
    return "".join(f" AND {t}" for t in terms)


def _of_base(spec: BaseSpec) -> str:
    return f"{_OF_INDEX} AND base = '{spec.table}'"


def _row_key(spec: BaseSpec) -> str:
    """A base row's (scope, item_key, version), as its index row holds them."""
    return f"{spec.index_scope_sql}, {spec.item_key_sql}, {spec.version_sql}"


def _live(spec: BaseSpec) -> str:
    """The base table's live heads of the model under `FINAL`: what the index holds."""
    return (
        f"FROM loom.{spec.table} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        f"AND embedding_model = {{model:String}} AND {spec.live_sql}"
    )


def _indexable(spec: BaseSpec) -> str:
    """The live heads of the build's width: the rows a build copies. One head per key:
    FINAL leaves a key's head alone."""
    return (
        f"{_live(spec)} AND embedding_dim = {{dim:UInt16}} "
        f"AND length({spec.column}) = {{dim:UInt16}}"
    )


def _missing_rows(spec: BaseSpec, table: str, lower: bool, upper: bool) -> str:
    """The live heads of a range, of the build's width, that `table` holds no row of
    under their scope, key and version."""
    return (
        f"{_indexable(spec)}{_source_range(spec, lower, upper)} "
        f"AND ({_row_key(spec)}) NOT IN (SELECT scope, item_key, version FROM {table} "
        f"WHERE {_of_base(spec)}{_index_range(lower, upper)})"
    )


@cache
def graph_rows_sql(cls: VectorClass) -> str:
    """The rows a build of the class's graph copies in a namespace, one count of each of
    its base tables summed in one read."""
    counts = " + ".join(f"(SELECT count() {_indexable(spec)})" for spec in bases_of(cls))
    return f"SELECT {counts} AS n"


@cache
def batch_end_sql(table: str, lower: bool) -> str:
    """Where a batch of the base table's rows after `{after}` ends: the key of the last
    of the next `n` rows of the model, and how many there were. A fill copies a batch in
    one insert, which may span at most 100 partitions, so a batch of a table whose rows
    go to their agent's scope ends before the first key of its 101st scope, and `rest`
    counts the rows of the next `n` it leaves to the next batch."""
    spec = BASES[table]
    after = f" AND c > {{after:{spec.key_type}}}" if lower else ""
    scope = f", {spec.index_scope_sql} AS s" if spec.agent_scoped else ""
    rows = (
        f"SELECT {spec.key_sql} AS c{scope} FROM loom.{spec.table} "
        f"WHERE {_OF_INDEX} AND {spec.allowed_sql}{after} ORDER BY c LIMIT {{n:UInt32}}"
    )
    if not spec.agent_scoped:
        return f"SELECT max(c) AS upto, count() AS n FROM ({rows})"
    # The scopes of the rows up to each key, the key's own rows included (the frame's
    # default), so a batch ends between two keys.
    cap = MAX_PARTITIONS_PER_INSERT
    return (
        f"SELECT maxIf(c, scopes <= {cap}) AS upto, count() AS n, "
        f"countIf(scopes > {cap}) AS rest FROM "
        f"(SELECT c, uniqExact(s) OVER (ORDER BY c) AS scopes FROM ({rows}))"
    )


@cache
def missing_sql(table: str, target: str, lower: bool, upper: bool) -> str:
    spec = BASES[table]
    return f"SELECT count() AS n {_missing_rows(spec, target, lower, upper)}"


@cache
def fill_sql(table: str, target: str, lower: bool, upper: bool) -> str:
    """The fill: the index rows of at most `rows` of those heads, copied into `target`
    inside ClickHouse. The vector goes under a name of its own: a column's name would
    shadow the column the statement's filters read."""
    spec = BASES[table]
    identity = ", ".join(spec.identity_sql(c) for c in ("agent", "user_id", "session_id"))
    return (
        f"INSERT INTO {target} {_INDEX_COLUMNS} SELECT org, namespace, embedding_model, "
        f"'{spec.table}', {_row_key(spec)}, {identity}, {spec.column} AS vector "
        f"{_missing_rows(spec, target, lower, upper)} LIMIT {{rows:UInt32}}"
    )


@cache
def counts_sql(table: str, index: str, lower: bool, upper: bool) -> str:
    """The index rows of a range, their distinct (scope, key, version), and their dead
    rows: those that name no live head of the model under its scope. None expires: a
    class's index rows carry no TTL."""
    spec = BASES[table]
    dead = (
        f"(scope, item_key, version) NOT IN (SELECT {_row_key(spec)} "
        f"{_live(spec)}{_source_range(spec, lower, upper)})"
    )
    return (
        f"SELECT count() AS n, uniqExact(scope, item_key, version) AS keys, "
        f"{count_columns(dead, expiring=False)} "
        f"FROM {index} WHERE {_of_base(spec)}{_index_range(lower, upper)}"
    )


# --- The statements on the class's tables ---


def _partition_ids(table: str) -> str:
    return (
        f"SELECT DISTINCT _partition_id AS partition_id FROM {table} "
        f"WHERE {_OF_INDEX} ORDER BY partition_id"
    )


def _sample(table: str) -> str:
    return f"SELECT {_KEY} FROM {table} WHERE {_OF_INDEX}"


def _stored_vector(table: str) -> str:
    """The vector `table` stores under the key `_OF_KEY`, as a scalar subquery: an empty
    vector when it holds none, which fails the statement at the first row it compares."""
    return (
        f"(SELECT any(CAST(embedding AS Array(Float32))) FROM {table} "
        f"WHERE {_OF_INDEX} AND ({_KEY}) = {_OF_KEY})"
    )


def _candidates_of_stored(table: str) -> str:
    """The nearest rows of the namespace's partitions of `table` to its stored vector:
    a candidate read of every graph of the namespace."""
    return (
        f"WITH {_stored_vector(table)} AS q SELECT {_KEY}, cosineDistance(embedding, q) "
        f"AS distance FROM {table} WHERE {_OF_INDEX} ORDER BY distance ASC LIMIT {{c:UInt32}}"
    )


def _in_partition_of_stored(table: str) -> str:
    """The `WHERE` of a read of the stored vector's own partition: its base and scope,
    where a search of the vector's rows reads."""
    return f"{_OF_INDEX} AND base = {{of_base:String}} AND scope = {{of_scope:String}}"


class Statements:
    """Every statement of one class's index that names its tables."""

    def __init__(self, cls: VectorClass) -> None:
        spec = CLASS_INDEXES[cls]
        self.index, self.staging = spec.index_table, spec.staging_table
        self.partition_ids = {
            False: _partition_ids(self.index),
            True: _partition_ids(self.staging),
        }
        self.sample_one = {
            False: f"{_sample(self.index)} LIMIT 1",
            True: f"{_sample(self.staging)} LIMIT 1",
        }
        self.sample_staging = (
            f"{_sample(self.staging)} ORDER BY cityHash64({_KEY}), {_KEY} LIMIT {{n:UInt32}}"
        )
        self.held_keys_staging = (
            f"SELECT uniqExact({_KEY}) AS n FROM {self.staging} WHERE {_OF_INDEX} "
            f"AND ({_KEY}) IN {{keys:{_KEY_TYPE}}}"
        )
        self.warm_each = warm_replicas.each_warmed(_candidates_of_stored(self.index))
        self.load_probe_staging = (
            "SELECT hostName() AS replica, count() AS n FROM "
            f"({_candidates_of_stored(self.staging)})"
        )
        # The nearest keys of a stored vector of the staging table among the candidates of
        # its own partition, each once, without the vector's own row.
        self.nearest_keys_staging = (
            f"WITH {_stored_vector(self.staging)} AS q SELECT {_KEY}, distance FROM ("
            f"SELECT {_KEY}, cosineDistance(embedding, q) AS distance FROM {self.staging} "
            f"WHERE {_in_partition_of_stored(self.staging)} ORDER BY distance ASC "
            f"LIMIT {{c:UInt32}}) WHERE ({_KEY}) != {_OF_KEY} "
            f"ORDER BY distance ASC, {_KEY} LIMIT 1 BY {_KEY} LIMIT {{k:UInt32}}"
        )
        # Its nearest rows of the same partition by the exact scan, which the recall check
        # compares with: the sort by more than the distance reads no graph.
        self.exact_neighbours_staging = (
            f"SELECT {_KEY}, cosineDistance(embedding, {_stored_vector(self.staging)}) "
            f"AS distance FROM {self.staging} WHERE {_in_partition_of_stored(self.staging)} "
            f"AND ({_KEY}) != {_OF_KEY} ORDER BY distance ASC, {_KEY} LIMIT 1 BY {_KEY} "
            "LIMIT {k:UInt32}"
        )
        # A search's read through one partition's graph: the item keys of its `c` nearest
        # rows, each once with its nearest distance and its rows among them (`n`). The
        # `WHERE` holds partition-key columns only, so ClickHouse filters nothing after
        # the graph. The distance is exact: the candidates are rescored from the table's
        # own column.
        self.candidates = (
            "SELECT item_key, min(distance) AS distance, count() AS n FROM ("
            f"SELECT item_key, cosineDistance(embedding, {_REFERENCE}) AS distance "
            f"FROM {self.index} WHERE {_OF_INDEX} AND base = {{base:String}} "
            "AND scope = {scope:String} ORDER BY distance ASC LIMIT {c:UInt32}) "
            "GROUP BY item_key ORDER BY distance ASC, item_key"
        )
        # The namespaces that hold a row of the graph table, each with whether it holds a
        # `method` row.
        self.indexed_named = (
            "SELECT org, namespace, (org, namespace) IN (SELECT org, namespace FROM "
            f"{spec.state_table} FINAL WHERE slot = '{METHOD}') AS named FROM "
            f"(SELECT org, namespace FROM {self.index} GROUP BY org, namespace) "
            "ORDER BY org, namespace"
        )


# --- The build's store ---


def parse_key(raw: Any) -> Key:
    """A key as a `build` row's `detail` holds it: a list of four values."""
    base, scope, item, version = raw
    return str(base), str(scope), str(item), int(version)


def _key(row: dict[str, Any]) -> Key:
    return str(row["base"]), str(row["scope"]), str(row["item_key"]), int(row["version"])


def _distances(rows: list[dict[str, Any]]) -> dict[Key, float]:
    return {_key(r): float(r["distance"]) for r in rows}


def _stored_params(org: str, namespace: str, model: str, of: Key) -> dict[str, Any]:
    base, scope, item, version = of
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "of_base": base,
        "of_scope": scope,
        "of_key": item,
        "of_v": version,
    }


class ClassIndexStore:
    """The build's `IndexStore` of one class's shared graph index. A class's index rows
    carry no TTL, so a walk's `days` and `grace_s` are 0 (`class_index_build.py`) and its
    statements take neither: a row whose base row expired counts as a dead row. `fill`,
    `missing` and `counts` accept the two for the protocol alone and ignore them."""

    def __init__(self, cls: VectorClass, *, ch: _CHClient | None = None) -> None:
        self.cls = cls
        self.bases = bases_of(cls)
        self.sql = _statements(cls)
        self._ch = ch

    @property
    def client(self) -> _CHClient:
        return self._ch or _default_client()

    # The walk's cursor: '' for the start, else the place of a base table in `bases` and
    # an item key of it.

    def _place(self, raw: str) -> tuple[int, str | None]:
        if not raw:
            return 0, None
        at, key = json.loads(raw)
        return int(at), str(key)

    def _cursor(self, at: int, key: str) -> str:
        return json.dumps([at, key])

    def _bound(self, spec: BaseSpec, name: str, key: str) -> dict[str, Any]:
        """The parameters of a range's bound `name` at the item key `key`: the base
        row's key and the item key itself."""
        values = key_of(spec.table, key)
        return {name: values[0] if len(values) == 1 else values, f"{name}_key": key}

    def _ranges(self, after: str, upto: str | None) -> list[tuple[BaseSpec, dict[str, Any]]]:
        """Each base table a range of the walk covers, with the bounds it has there:
        from `after` up to `upto`, or to the end for None."""
        start, low = self._place(after)
        end, high = (len(self.bases) - 1, None) if upto is None else self._place(upto)
        out: list[tuple[BaseSpec, dict[str, Any]]] = []
        for at in range(start, end + 1):
            spec = self.bases[at]
            bounds: dict[str, Any] = {}
            if at == start and low is not None:
                bounds |= self._bound(spec, "after", low)
            if at == end and high is not None:
                bounds |= self._bound(spec, "upto", high)
            out.append((spec, bounds))
        return out

    async def batch_end(
        self, org: str, namespace: str, *, model: str, after: str, rows: int
    ) -> tuple[str, bool]:
        """The cursor a batch of about `rows` base rows after `after` ends at, and whether
        it is the namespace's last. A batch ends in one base table and spans at most 100
        scopes (`batch_end_sql`). ('', True) when no row follows `after`."""
        start, low = self._place(after)
        for at in range(start, len(self.bases)):
            spec = self.bases[at]
            params: dict[str, Any] = {"org": org, "ns": namespace, "model": model, "n": rows}
            lower = at == start and low is not None
            if lower and low is not None:
                params |= self._bound(spec, "after", low)
            row = await self.client.query_one(batch_end_sql(spec.table, lower), params)
            n = int((row or {}).get("n") or 0)
            if row and n:
                upto = row["upto"]
                values = upto if len(spec.key) > 1 else (upto,)
                rest = int(row.get("rest") or 0)
                last = n < rows and not rest and at == len(self.bases) - 1
                return self._cursor(at, key_text(spec.table, values)), last
        return "", True

    async def missing(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        after: str,
        upto: str,
        staged: bool = False,
        days: int = 0,
    ) -> int:
        """The live heads of a range that hold no index row, or no row of the staging
        table with `staged`."""
        target = self.sql.staging if staged else self.sql.index
        n = 0
        for spec, bounds in self._ranges(after, upto):
            sql = missing_sql(spec.table, target, "after" in bounds, "upto" in bounds)
            params = {"org": org, "ns": namespace, "model": model, "dim": dim, **bounds}
            rows = await self.client.query_all(sql, params, settings=SOURCE_SETTINGS)
            n += int(rows[0]["n"] or 0) if rows else 0
        return n

    async def fill(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        after: str,
        upto: str,
        rows: int,
        staged: bool = False,
        days: int = 0,
    ) -> None:
        """Copy the index rows of at most `rows` of those heads of each base table of the
        range into the index table, or the staging table with `staged`, inside
        ClickHouse, at the `background` traffic class's priority."""
        target = self.sql.staging if staged else self.sql.index
        for spec, bounds in self._ranges(after, upto):
            sql = fill_sql(spec.table, target, "after" in bounds, "upto" in bounds)
            params = {"org": org, "ns": namespace, "model": model, "dim": dim, "rows": rows}
            with statement_timeout(FILL_SECONDS):
                await self.client.execute(
                    sql,
                    params={**params, **bounds},
                    settings={**traffic_class_settings("background"), **FILL_SETTINGS},
                )

    async def counts(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        after: str,
        upto: str | None,
        days: int = 0,
        grace_s: int = 0,
    ) -> dict[str, int]:
        """The index rows of the range from `after` up to `upto`, or to the end for None:
        how many (`n`), their distinct (scope, key, version) (`keys`) and the dead rows
        among them (`dead`)."""
        total = dict.fromkeys(COUNT_NAMES, 0)
        for spec, bounds in self._ranges(after, upto):
            sql = counts_sql(spec.table, self.sql.index, "after" in bounds, "upto" in bounds)
            with statement_timeout(FILL_TIME_LIMIT_SECONDS):
                rows = await self.client.query_all(
                    sql,
                    params={"org": org, "ns": namespace, "model": model, **bounds},
                    settings=COUNTS_SETTINGS,
                )
            for name in COUNT_NAMES:
                total[name] += int(rows[0][name]) if rows else 0
        return total

    async def partition_ids(
        self, org: str, namespace: str, *, model: str, staged: bool = False
    ) -> list[str]:
        """The ids of the namespace's partitions of `model` in the graph table, or the
        staging table with `staged`, read under the namespace's own predicate."""
        rows = await self.client.query_all(
            self.sql.partition_ids[staged], params={"org": org, "ns": namespace, "model": model}
        )
        table = self.sql.staging if staged else self.sql.index
        return staging.checked_ids(table, (str(row["partition_id"]) for row in rows))

    async def parts(self, org: str, namespace: str, *, model: str) -> dict[str, Any]:
        """The index's active parts on the replica that answers, as the document index
        reads its own."""
        ids = await self.partition_ids(org, namespace, model=model)
        names = ("parts", "n", "estimate", "disk_bytes")
        if not ids:
            return {**dict.fromkeys(names, 0), "part_rows": []}
        row = await self.client.query_one(
            PARTS,
            {
                "table": self.sql.index.removeprefix("loom."),
                "ids": ids,
                "graph_rows": RESCORED_ROWS_PER_GRAPH,
            },
        )
        if row is None:
            raise ValueError(f"system.parts returned no row for {self.sql.index}")
        return {
            **{name: int(row[name] or 0) for name in names},
            "part_rows": [int(n) for n in row["part_rows"] or ()],
        }

    async def graph_rows(self, org: str, namespace: str, *, model: str, dim: int) -> int:
        """The rows the namespace's graph holds once built at `model` and `dim`
        (`graph_rows_sql`)."""
        rows = await self.client.query_all(
            graph_rows_sql(self.cls),
            {"org": org, "ns": namespace, "model": model, "dim": dim},
            settings=SOURCE_SETTINGS,
        )
        return int(rows[0]["n"] or 0) if rows else 0

    async def stored_key(
        self, org: str, namespace: str, *, model: str, staged: bool = False
    ) -> Key | None:
        row = await self.client.query_one(
            self.sql.sample_one[staged], {"org": org, "ns": namespace, "model": model}
        )
        return _key(row) if row else None

    async def staging_sample(
        self, org: str, namespace: str, *, model: str, vectors: int
    ) -> list[Key]:
        rows = await self.client.query_all(
            self.sql.sample_staging,
            params={"org": org, "ns": namespace, "model": model, "n": vectors},
        )
        return [_key(r) for r in rows]

    async def staging_held_keys(
        self, org: str, namespace: str, *, model: str, keys: Sequence[Key]
    ) -> int:
        row = await self.client.query_one(
            self.sql.held_keys_staging,
            {"org": org, "ns": namespace, "model": model, "keys": list(keys)},
        )
        return int((row or {}).get("n") or 0)

    async def staging_nearest_keys(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
        keys: int,
    ) -> dict[Key, float]:
        with statement_timeout(seconds):
            rows = await self.client.query_all(
                self.sql.nearest_keys_staging,
                params={**_stored_params(org, namespace, model, of), "c": count, "k": keys},
                settings=graph_read_settings(count, candidate_list, seconds),
            )
        return _distances(rows)

    async def staging_exact_neighbours(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        of: Key,
        count: int,
    ) -> dict[Key, float]:
        """The `count` rows of the stored vector's partition of the staging table nearest
        to it by the exact scan, its own row left out. The staging table holds the
        copies of live heads a build filled; `dim` is the build's width, which every one
        of them has."""
        del dim
        rows = await self.client.query_all(
            self.sql.exact_neighbours_staging,
            params={**_stored_params(org, namespace, model, of), "k": count},
            settings={"use_skip_indexes": 0},
        )
        return _distances(rows)

    async def warm(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
    ) -> dict[str, float]:
        """Load the graphs of every partition of the namespace on every replica with a
        candidate read of the stored vector of the key `of`; each replica that returned
        candidates, with its clock's time then."""
        with statement_timeout(seconds):
            return await warm_replicas.warm_up(
                self.client,
                self.sql.warm_each,
                {**_stored_params(org, namespace, model, of), "c": count},
                read_settings=graph_read_settings(count, candidate_list, seconds),
            )

    async def indexed(self) -> dict[tuple[str, str], bool]:
        """Every (org, namespace) that holds a row of the graph table, in order, and
        whether it holds a `method` row. The class's state is ClickHouse's under either
        authority."""
        rows = await self.client.query_all(self.sql.indexed_named)
        return {(str(r["org"]), str(r["namespace"])): bool(r["named"]) for r in rows}

    async def staging_load_probe(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
    ) -> str:
        with statement_timeout(seconds):
            rows = await self.client.query_all(
                self.sql.load_probe_staging,
                params={**_stored_params(org, namespace, model, of), "c": count},
                settings=graph_read_settings(count, candidate_list, seconds),
            )
        return str(rows[0]["replica"]) if rows else ""


async def candidates(
    cls: VectorClass,
    base: str,
    org: str,
    namespace: str,
    *,
    scope: str,
    model: str,
    vector: Sequence[float],
    count: int,
    candidate_list: int,
    seconds: float,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The item keys of the `count` index rows of one partition (base table and scope)
    nearest to `vector`, nearest first, each with its exact distance and its rows among
    them (`n`): a search's read through the partition's graph. ClickHouse has `seconds`
    and throws past them; this process waits a margin longer."""
    with statement_timeout(seconds + SEARCH_READ_MARGIN_SECONDS):
        return await (ch or _default_client()).query_all(
            _statements(cls).candidates,
            params={
                "org": org,
                "ns": namespace,
                "model": model,
                "base": base,
                "scope": scope,
                "q": list(vector),
                "c": count,
            },
            settings=graph_read_settings(count, candidate_list, seconds),
        )


@cache
def _statements(cls: VectorClass) -> Statements:
    return Statements(cls)
