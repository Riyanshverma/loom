"""Repository for loom.namespace_ontology: a namespace's entity types, relation verbs and
memory-key attributes, one row per version of an entry, the newest `updated_at` current
(`version` is MATERIALIZED from it, at second resolution).

Every statement filters on `(org, namespace)`, a prefix of the table's key, from the
caller's checked input.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from server.core import ch_params
from server.core.repo_base import _CHClient, _default_client

TABLE: Final = "loom.namespace_ontology"
# Every column a registration writes.
ROW_COLUMNS: Final = (
    "org",
    "namespace",
    "kind",
    "name",
    "status",
    "description",
    "cardinality",
    "created_by",
    "created_at",
    "updated_at",
    "inverse",
    "direction",
    "authority_class",
    "from_types",
    "to_types",
    "attributes",
    "aliases",
    "usage_notes",
    "code_refs",
    "transitive",
    "ever_accepted",
    "entity_spec",
    "derived_json",
    "parent_type",
    "source",
)
_RELATION = "inverse, direction, authority_class, from_types, to_types, attributes, aliases"
_ENTRY = (
    "kind, name, status, description, cardinality, created_by, created_at, updated_at, "
    f"{_RELATION}, usage_notes, code_refs, transitive, ever_accepted, entity_spec, derived_json, "
    "parent_type, source"
)


async def read_entry(
    org: str, namespace: str, kind: str, name: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The stored entry of the name, any status; None when it was never registered."""
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        f"SELECT {_ENTRY} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND kind = {kind:String} AND name = {name:String} LIMIT 1",
        params={"org": org, "ns": namespace, "kind": kind, "name": name},
    )
    return row


async def read_entries(
    org: str,
    namespace: str,
    *,
    kind: str | None,
    status: str | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The rows a list of `kind` at `status` (None: every one) derives its answer from, by
    kind and then name; with neither, every row of the namespace, which an export reads.
    The list filters the merged view itself, so a relation verb of the kind is read at
    every status (a seed relation's row serves a status it does not store,
    `ontology_layers.served_status`), and the accepted entity types under any filter,
    which the answer's extraction offer and warnings count."""
    ch = ch or _default_client()
    where = "org = {org:String} AND namespace = {ns:String}"
    params: dict[str, Any] = {"org": org, "ns": namespace}
    listed: list[str] = []
    if kind is not None:
        listed.append("kind = {kind:String}")
        params["kind"] = kind
    if status is not None:
        listed.append("(status = {status:String} OR kind = 'relation_verb')")
        params["status"] = status
    if listed:
        where += (
            f" AND (({' AND '.join(listed)}) OR (kind = 'entity_type' AND status = 'accepted'))"
        )
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_ENTRY} FROM {TABLE} FINAL WHERE {where} ORDER BY kind, name",
        params=params,
    )
    return rows


async def read_live_code_refs(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The code refs of the namespace's entries that are neither retired nor hidden
    (`ontology_layers.is_hidden`), by kind and then name, each entry's in its order: the
    code its vocabulary is about. Reads only the refs."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT code_refs FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND NOT startsWith(status, 'tombstoned') AND notEmpty(code_refs) ORDER BY kind, name",
        params={"org": org, "ns": namespace},
    )
    return [ref for r in rows for ref in r["code_refs"]]


async def vocabulary_namespaces(*, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """(org, namespace) of every namespace with an entry that stored code refs in some
    version: no FINAL, a superset the reconcile pass reads again per namespace."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT DISTINCT org, namespace FROM {TABLE} WHERE notEmpty(code_refs)"
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def stored_refs(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[tuple[str, str], tuple[str, tuple[str, ...]]]:
    """(kind, name) -> (status, code refs) of each entry of the namespace that stores code
    refs: what keeps a ref row counted (an accepted entry that still stores its ref)."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT kind, name, status, code_refs FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND notEmpty(code_refs)",
        params={"org": org, "ns": namespace},
    )
    return {
        (str(r["kind"]), str(r["name"])): (str(r["status"]), tuple(r["code_refs"])) for r in rows
    }


async def read_snapshot(
    org: str, namespace: str, *, chars: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """What the ontology cache holds: the accepted and pending entries of every kind, an
    entity type's description cut to `chars` (the extraction prompt shows that much) and
    its entity spec, a relation verb's transitive flag and derived rule, and every relation
    verb whatever its status, so a retired relation still renders stored links. A pending
    entry is read for the notes a write answers (a pending type or verb); readers of the
    accepted vocabulary test `status` themselves. An entity type's parent type builds the
    type tree."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT kind, name, status, cardinality, "
        "if(kind = 'entity_type', leftUTF8(description, {chars:UInt32}), '') AS description, "
        f"transitive, {_RELATION}, entity_spec, derived_json, parent_type FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND (status IN ('accepted', 'pending') OR kind = 'relation_verb') "
        "ORDER BY kind, name",
        params={"org": org, "ns": namespace, "chars": chars},
    )
    return rows


async def read_relation_verbs(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The relation verbs of `namespaces` at every status, each row with its namespace, by
    namespace and then name: the rows `read_snapshot` builds each one's relation registry
    from, for many namespaces in one statement (`ch_params.one_of` binds a list past one
    form field in parts)."""
    ch = ch or _default_client()
    within, params = ch_params.one_of("namespace", namespaces, "namespaces")
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT namespace, kind, name, status, cardinality, transitive, {_RELATION}, "
        f"derived_json FROM {TABLE} FINAL WHERE org = {{org:String}} AND {within} "
        "AND kind = 'relation_verb' ORDER BY namespace, name",
        params={"org": org, **params},
    )
    return rows


async def read_layers(
    org: str,
    namespace: str,
    *,
    keys: Sequence[tuple[str, str]],
    chars: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """What a write checks, in one statement: the accepted and pending rows (the pending
    entity types' parent types a write's checks walk, and every live row counts toward
    `namespace_ontology_entries_max`), every relation verb, every column, an entity type's
    description cut to `chars` and another's left out, and the rows of `keys` ((kind,
    name) pairs) at any status with their text whole."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT kind, name, status, cardinality, created_by, created_at, updated_at, "
        f"{_RELATION}, usage_notes, code_refs, transitive, ever_accepted, entity_spec, "
        "derived_json, parent_type, source, "
        "multiIf((kind, name) IN {keys:Array(Tuple(String, String))}, "
        "description, kind = 'entity_type', leftUTF8(description, {chars:UInt32}), '') "
        "AS description "
        f"FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND (status IN ('accepted', 'pending') OR kind = 'relation_verb' "
        "OR (kind, name) IN {keys:Array(Tuple(String, String))}) "
        "ORDER BY kind, name",
        params={"org": org, "ns": namespace, "keys": list(keys), "chars": chars},
    )
    return rows


async def entity_kind_namespaces(
    org: str,
    kind: str,
    *,
    limit: int,
    after: str = "",
    namespaces: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[str]:
    """The namespaces of the org whose accepted entity type `kind` carries a spec, by
    name, after `after` and, given `namespaces`, among them alone, at most `limit`."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "kind": kind, "limit": limit}
    scope = ""
    if after:
        scope += "AND namespace > {after:String} "
        params["after"] = after
    if namespaces is not None:
        scope += "AND namespace IN {reach:Array(String)} "
        params["reach"] = sorted(set(namespaces))
    rows = await ch.query_all(
        f"SELECT namespace FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} {scope}AND kind = 'entity_type' AND name = {{kind:String}} "
        "AND status = 'accepted' AND entity_spec != '' "
        "ORDER BY namespace LIMIT {limit:UInt32}",
        params=params,
    )
    return [str(r["namespace"]) for r in rows]


# The rows agents may be told: accepted, or a seed relation's row that applies
# (`ontology_layers.refs_live`), with usage notes or code refs.
_DELIVERABLE = (
    "status IN ('accepted', 'follows', 'unused') AND (usage_notes != '' OR notEmpty(code_refs))"
)


async def any_vocabulary(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the namespace may hold an entry agents are told. No FINAL, so an older
    version of an entry counts too: a yes may compile nothing, a no is always right, since
    the newest version of every entry is in some part."""
    ch = ch or _default_client()
    row = await ch.query_one(
        f"SELECT 1 AS found FROM {TABLE} "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND {_DELIVERABLE} LIMIT 1",
        params={"org": org, "ns": namespace},
    )
    return row is not None


async def read_vocabulary(
    org: str, namespace: str, *, chars: int, cap: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The entries agents may be told, by kind and then name, at most `cap` of them, each
    description cut to `chars`, with what their line names: an entity type's parent type,
    and a relation verb's relation fields, which give its inverse; `total` on every row
    counts them all, past the cap too."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT kind, name, status, transitive, {_RELATION}, derived_json, parent_type, "
        "usage_notes, code_refs, leftUTF8(description, {chars:UInt32}) AS description, "
        "count() OVER () AS total "
        f"FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND {_DELIVERABLE} ORDER BY kind, name LIMIT {{cap:UInt32}}",
        params={"org": org, "ns": namespace, "chars": chars, "cap": cap},
    )
    return rows


async def read_type_parents(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """(name, parent type) of every accepted entity type, by name: what the type tree a
    delivered line names parent types from is built of, as the snapshot builds it from the
    same rows."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT name, parent_type FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND kind = 'entity_type' AND status = 'accepted' ORDER BY name",
        params={"org": org, "ns": namespace},
    )
    return [(str(r["name"]), str(r["parent_type"])) for r in rows]


async def person_kind_specs(
    org: str, *, limit: int, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """(namespace, kind, spec) of each accepted entity type of the org whose spec marks
    its records people, by namespace and kind, at most `limit`."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, name, entity_spec FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND kind = 'entity_type' AND status = 'accepted' "
        "AND entity_spec != '' AND JSONExtractBool(entity_spec, 'person') "
        "ORDER BY namespace, name LIMIT {limit:UInt32}",
        params={"org": org, "limit": limit},
    )
    return [(str(r["namespace"]), str(r["name"]), str(r["entity_spec"])) for r in rows]


async def next_entity_namespace(
    org: str, namespace: str, refused: Collection[str], *, ch: _CHClient | None = None
) -> tuple[str, str] | None:
    """The first `(org, namespace)` after (`org`, `namespace`) with an accepted entity
    type that carries a spec, leaving out the orgs `refused` lists; None past the last."""
    row = await (ch or _default_client()).query_one(
        f"SELECT org, namespace FROM {TABLE} FINAL "
        "WHERE (org > {org:String} OR (org = {org:String} AND namespace > {ns:String})) "
        "AND org NOT IN {refused:Array(String)} "
        "AND kind = 'entity_type' AND status = 'accepted' AND entity_spec != '' "
        "ORDER BY org, namespace LIMIT 1",
        params={"org": org, "ns": namespace, "refused": sorted(refused)},
    )
    return (str(row["org"]), str(row["namespace"])) if row else None


async def insert_entry(row: Mapping[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write one version of an entry; `row` holds exactly `ROW_COLUMNS`."""
    await insert_entries([row], ch=ch)


async def insert_entries(rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write one version of each entry in one insert, so a reader sees all of them or
    none (an apply's block is one part); each row holds exactly `ROW_COLUMNS`."""
    for row in rows:
        if set(row) != set(ROW_COLUMNS):
            wrong = sorted(set(row) ^ set(ROW_COLUMNS))
            raise ValueError(f"an ontology row holds {wrong} wrongly")
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, [dict(row) for row in rows])
