"""Pure SQL-fragment builders for memory.search.

State-free, ClickHouse-client-free helpers that translate a SearchQuery
into WHERE clauses + bound params.
"""

from __future__ import annotations

from typing import Any

from server.core import bm25, label_scope
from server.core.label_scope import LabelScope
from server.core.listed_names import quoted_name
from server.core.tag_sql import TagFilter, exact_tag_filter, tag_where
from server.memory.domain.fact_scope import same_repository_sql
from server.memory.domain.record_kinds import private_where
from server.memory.domain.search_types import SearchQuery, TypeNames
from server.memory.domain.temporal_sql import served_status_sql

# A row whose excerpt holds one of the query's words of scripts written without spaces,
# bound as `unspaced_tokens`: the text indexes hold the whole run such a word is in, so
# the row is found by substring (`bm25.has_unspaced`).
UNSPACED_HIT = bm25.holds_any_sql("e.content_excerpt_lc", "unspaced_tokens")


def bind_unspaced(tokens: list[str], params: dict[str, Any]) -> bool:
    """Bind the words of scripts written without spaces among `tokens` as
    `unspaced_tokens`; whether there was one, so a predicate adds `UNSPACED_HIT`."""
    joined = bm25.unspaced(tokens)
    if joined:
        params["unspaced_tokens"] = joined
    return bool(joined)


def attested_copy_sql(alias: str = "e") -> str:
    """A leg's narrowing under `reviewed_only`: the search copy's flag, which any live
    attestation sets, a process's included. The review check decides; this only keeps
    rows it would drop out of the scan. `alias=""` renders the bare column."""
    return f"{alias}.verified = 1" if alias else "verified = 1"


def _plane_enabled(q: SearchQuery, plane: str) -> bool:
    """Whether an execution plane is enabled. An empty mask = all enabled."""
    return not q.execution_planes or plane in set(q.execution_planes)


def hard_tag_filter(q: Any) -> TagFilter | None:
    """The HARD tag filter of a search request or SearchQuery: rows carrying any one of
    its `tags` (every one under `tags_every`), unless `tags_soft` turned them into a rank
    boost, and none of its `exclude_tags`, which `tags_soft` leaves hard. Tags match as
    written. None = no hard filter. One reading of the request for every
    candidate-producing leg, so the predicate cannot be honoured by the fact leg and
    forgotten by another."""
    return exact_tag_filter(
        None if getattr(q, "tags_soft", False) else getattr(q, "tags", None),
        every=bool(getattr(q, "tags_every", False)),
        exclude=getattr(q, "exclude_tags", None),
    )


def hard_tag_where(q: Any, params: dict[str, Any], alias: str = "e") -> list[str]:
    """The predicates on the tags of a leg's rows, [] with none: `q`'s hard tag filter, the
    repositories an automatic surface serves (`repo_tags` of a SearchQuery, `_repo_tags`
    of a search request), and the private notes it reads (`private_tag`, `_private_tag`).
    `params` gains the tags they bind. `alias=""` renders the bare column."""
    dot = f"{alias}." if alias else ""
    where = []
    if (tag_filter := hard_tag_filter(q)) is not None:
        where.append(tag_where(tag_filter, params, f"{dot}tags"))
    if repo_tags := getattr(q, "repo_tags", ()) or getattr(q, "_repo_tags", ()):
        where.append(same_repository_sql(dot))
        params["repo_tags"] = list(repo_tags)
    private_tag = getattr(q, "private_tag", getattr(q, "_private_tag", None))
    return where + private_where(private_tag, params, f"{dot}tags")


def entity_type_where(
    names: TypeNames | None, params: dict[str, Any], alias: str = "e"
) -> list[str]:
    """The predicate that keeps a leg's rows naming one of a typed search's entity names
    (`SearchQuery.entity_names`), [] without a type. `params` gains the names it binds.
    `alias=""` renders the bare column."""
    if names is None:
        return []
    term, bound = names.term(f"{alias}.entities" if alias else "entities")
    params |= bound
    return [term]


def agent_filter(agent: Any) -> str:
    """The agent a request names for a per-agent predicate:
    the value, or "" when the request names none or a cross-agent sentinel —
    the `*` wildcard and the `-` identity default `_build_where` also skips."""
    value = str(agent or "")
    return "" if value in ("*", "-") else value


def agent_filter_note(agent: Any, scope: str) -> str:
    """What an abstaining `memory.search` adds to its reason when an agent filter narrowed
    it (a concrete agent under `scope="private"`): an empty answer otherwise reads as the
    namespace holding nothing on the query. '' when the search read every agent."""
    named = agent_filter(agent) if scope == "private" else ""
    if not named:
        return ""
    return (
        f'; it was narrowed to agent {quoted_name(named)}: leave out agent, or send "*", '
        "to read every agent's rows"
    )


def agent_or_shared_predicate(alias: str = "e") -> str:
    """`(<alias>.agent = {agent:String} OR <alias>.scope = 'shared')` — the
    additive legs' agent clause (the agent's own rows plus the namespace's
    shared rows), spelled once so the entity / temporal
    anchor pool, the key-match arm and the digest descent read the same
    clause with the same parameter name. `alias=""` renders bare columns."""
    agent_col = f"{alias}.agent" if alias else "agent"
    scope_col = f"{alias}.scope" if alias else "scope"
    return f"({agent_col} = {{agent:String}} OR {scope_col} = 'shared')"


def reads_whole_namespace(q: Any) -> bool:
    """Whether a search reads every row of its namespace's scope: none of `_build_where`'s
    sort-key predicates (agent, user_id, session_id, session_ids) applies. `q` is a
    memory.search or memory.search_trace input after `pin_read_filters`, which drops a `-`
    or empty user or session. A blank agent counts as whole, as memory.search reads every
    agent for it. A new sort-key predicate goes in `identity_bounds`, which the fact leg's
    head set takes too, and is added here."""
    if q.scope != "private" or agent_filter(q.agent):
        return False
    return q.user_id is None and q.session_id is None and not q.session_ids


def label_of(q: SearchQuery) -> LabelScope:
    """What `q` may read of its namespace: the request's label scope, which
    `retrieval.label.labelled` loads where a search starts. While a loader is installed, a
    query that skipped the load is refused, so no leg reads past the request's lapsed
    removals. Without one (unit tests, the CLI) it reads the namespace's plain filter, as
    `label_scope.scope` answers there. A scope loaded for another namespace is refused
    either way: its condition would read that namespace's rows."""
    if q.label is not None:
        if q.label.targets != (q.namespace,):
            raise RuntimeError("a memory search leg read a label scope of another namespace")
        return q.label
    if label_scope.installed():
        raise RuntimeError("a memory search leg read a query whose label scope was not loaded")
    return label_scope.every_row(q.namespace)


def names_sql(q: SearchQuery, params: dict[str, Any], alias: str = "e") -> str:
    """`q`'s namespace condition over a table of memory rows (`alias.` on each column; ""
    for none), its values bound in `params` (`label_scope.namespaces_sql`). It decides which
    rows a read serves, so it goes where versions are resolved: a FINAL read's WHERE, or the
    WHERE beside the fact leg's head test; never a PREWHERE, which the head set also takes."""
    return label_scope.namespaces_sql(label_of(q), params, alias=alias)


def names_key_sql(q: SearchQuery, params: dict[str, Any], alias: str = "e") -> str:
    """`q`'s namespace names alone (`label_scope.key_sql`), the same for every version of a
    row: the pruning term of a PREWHERE, and the term of a read that serves no row of its
    own, which leaves the rows to `names_sql`: a key set (the parent keys a date join reads,
    key match's pre-check) or an idf count."""
    return label_scope.key_sql(label_of(q), params, alias=alias)


def identity_bounds(q: SearchQuery, params: dict[str, Any], alias: str = "e") -> list[str]:
    """The read's user and session bounds over a table of memory rows (`alias.` on each
    column; "" for none), binding `user_id`, `session_id` and `session_ids`. They test
    columns of a row's identity, the same for every version of it, so the fact leg's head
    set takes them too (`fact_sql.head_test_sql`)."""
    col = f"{alias}." if alias else ""
    bounds: list[str] = []
    if q.user_id is not None:
        bounds.append(f"{col}user_id = {{user_id:String}}")
        params["user_id"] = q.user_id
    # Read scope. `session_id` sits in the sort key of memory_embeddings next to user_id,
    # so both predicates prune parts before the distance sort: the cheapest place to bound
    # how far one read can reach.
    if q.session_id is not None:
        bounds.append(f"{col}session_id = {{session_id:String}}")
        params["session_id"] = q.session_id
    if q.session_ids:
        # The caller's session set; same sort-key prune.
        bounds.append(f"{col}session_id IN {{session_ids:Array(String)}}")
        params["session_ids"] = [str(s) for s in q.session_ids]
    return bounds


def read_bounds(q: SearchQuery, params: dict[str, Any], alias: str = "e") -> list[str]:
    """The read's user, session and run bounds over a table of memory rows (`alias.` on
    each column; "" for none), binding `user_id`, `session_id`, `session_ids` and
    `run_id`. The fact leg and the chunk leg, its chunks and the parent rows that decide
    them, bound a read with these, so a row outside the read decides nothing."""
    bounds = identity_bounds(q, params, alias)
    if q.run_id is not None:
        col = f"{alias}." if alias else ""
        bounds.append(f"{col}run_id = {{run_id:String}}")
        params["run_id"] = q.run_id
    return bounds


# The fact leg's tests of a row's agent and vector model, columns of its identity
# (`identity_tests`).
_AGENT_TEST = "e.agent = {agent:String}"
_MODEL_TEST = "e.embedding_model = {model:String}"


def identity_tests(q: SearchQuery) -> set[str]:
    """The agent, model, user and session terms `_build_where` may emit, each a test of a
    row's identity, the same for every version of it: those the fact leg's head set takes
    beside the org, namespace and scope terms (`fact_sql.head_test_sql`)."""
    return {_AGENT_TEST, _MODEL_TEST, *identity_bounds(q, {})}


def _build_where(q: SearchQuery, *, ranked: bool = True) -> tuple[list[str], dict[str, Any]]:
    """The fact leg's WHERE over `loom.memory_embeddings AS e` and its params. `ranked`
    False leaves out what only ranking a vector needs (its model and dimension, the query
    vector): the rows the leg would serve, whatever their vectors. With `q.as_of_set` the
    WHERE is the identity, the vector's model and the semi-join on that set."""
    vector = (_MODEL_TEST, "e.embedding_dim > 0") if ranked else ()
    # `ns` stays bound for the tables the legs read beside the rows (categories, digests).
    params: dict[str, Any] = {"org": q.org, "ns": q.namespace, "scope": q.scope}
    identity = ["e.org = {org:String}", names_sql(q, params), "e.scope = {scope:String}"]
    if ranked:
        params.update(model=q.embedding_model, q=q.query_vec, top_k=int(q.top_k))
    if q.as_of_set is not None:
        # A search at another time: the set names each head then by its content hash, so
        # a stored vector ranks only while it is the vector of that text. The set has
        # applied the request's filters and the state of then; no test of today's row
        # stands beside it. A row with no hash matches nothing.
        heads, set_params = q.as_of_set
        semi_join = (
            "e.content_sha256 != '' AND (e.agent, e.user_id, e.session_id, e.memory_key,"
            f" e.content_sha256) IN ({heads})"
        )
        return [*identity, *vector, semi_join], {**set_params, **params}
    where = [
        *identity,
        *vector,
        "e.tombstoned_at IS NULL",
        # TTL drop; NULL = no expiry.
        "(e.expires_at IS NULL OR e.expires_at > now())",
        # Stated validity window: a fact whose own end date has
        # passed ("on antibiotics until the 14th", "worked at Acme until 2024")
        # is not current. NULL = open interval.
        "(e.valid_to IS NULL OR e.valid_to > now())",
        # Exclude superseded / rejected by default.
        served_status_sql(
            alias="e",
            include_duplicates=bool(getattr(q, "include_duplicates", False)),
            include_superseded=bool(getattr(q, "include_superseded", False)),
            include_proposed=bool(getattr(q, "include_proposed", False)),
        ),
    ]
    if q.reviewed_only:
        where.append(attested_copy_sql("e"))
    # A copy's created_at is its embed time, never earlier than the head's first write:
    # it may narrow `since`, but under `until` an undated row revised or re-embedded after
    # the bound would fall out. `date_window` dates that row by its head.
    if q.since is not None:
        where.append("ifNull(e.valid_at, e.created_at) >= {since:DateTime}")
        params["since"] = q.since
    if q.until is not None:
        where.append("(e.valid_at IS NULL OR e.valid_at <= {until:DateTime})")
        params["until"] = q.until
    # Scope `private` is per-agent; shared rows carry sentinel agent='_shared', so the
    # scope filter alone is right for shared reads. Wildcard `*` AND the `-`
    # identity sentinel (the default when no agent is set) both drop the
    # per-agent filter for cross-agent search — `-` is never a stored agent
    # value, so filtering on it returns zero real rows (same convention as
    # memory.list).
    if q.scope == "private" and q.agent not in ("*", "-"):
        where.append(_AGENT_TEST)
        params["agent"] = q.agent
    if q.memory_type:
        where.append("e.memory_type = {type:String}")
        params["type"] = q.memory_type
    elif q.memory_types:
        where.append("e.memory_type IN {types:Array(String)}")
        params["types"] = list(q.memory_types)
    else:
        # NON_SEARCHABLE_TYPES (episodic = session replay, profile =
        # always-loaded context) pollute NL-query ranking, and
        # HIDDEN_FROM_UNFILTERED_SEARCH (reflection = process lessons, not
        # facts) must not be synthesized into an answer as if they were
        # claims; both are excluded unless a memory_type asks for them.
        from server.memory.domain.memory_types import excluded_from_unfiltered_search

        where.append("e.memory_type NOT IN {non_searchable:Array(String)}")
        params["non_searchable"] = excluded_from_unfiltered_search()
    # Hard tag filter — `tags` unless tags_soft, in which case they become a ranking
    # boost (built in vector_search) rather than an eligibility gate. `exclude_tags` is
    # always a hard gate, tags_soft or not.
    where += hard_tag_where(q, params)
    where += read_bounds(q, params)
    where += entity_type_where(q.entity_names, params)
    if q.category and not q.category_soft:
        # Hard-filter to memory_keys linked to a category with this name;
        # subquery resolves name → id then joins through memory_categories.
        # (category_soft turns this into a rank boost instead — see vector_search.)
        where.append(
            "e.memory_key IN ("
            "  SELECT memory_key FROM loom.memory_categories FINAL"
            "  WHERE org = {org:String} AND namespace = {ns:String}"
            "    AND tombstoned_at IS NULL"
            "    AND category_id = ("
            "      SELECT category_id FROM loom.categories FINAL"
            "      WHERE org = {org:String} AND namespace = {ns:String}"
            "        AND name = {category:String}"
            "        AND tombstoned_at IS NULL"
            "      LIMIT 1"
            "    )"
            ")"
        )
        params["category"] = q.category
    return where, params
