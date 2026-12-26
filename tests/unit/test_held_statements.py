"""The reads that say which documents a legal hold keeps from an erasure
(`server/erasure/store/steps_held.py`), against a recording client: a release page of
10,000 documents binds no list longer than one form field, bytes another head still names
stay, a user runner's chunk versions are the user's own, a filter past its parameters is
FilterOverflow, a user's address set reaches the documents and drafts that name them
through columns other than `user_id`, a user's held originals are those of every writer's
held documents, in every stored version, the user's filter by address and census carry
those of them the user's own upload records name, the filter of a run beside a hold none,
and the census gives them to the Postgres count, a user's scope with no user id is refused,
a user's erasable originals are their own that no held version names, their Postgres
upload records among them, the held heads not yet published are read before the stored
versions, the count of a user's upload records leaves out those of an original such a
head names, past one filter the originals run as pages of their own, before the
pages of documents, and the census leaves out a held document's rows of the index's
staging table as of the index table."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from server.core import ch_params
from server.erasure.domain.held_scope import FilterOverflow
from server.erasure.store import steps_held
from server.erasure.store.predicates import DOCUMENT_PERSON, DRAFT_PERSON

ORG, NS = "acme", "legal"
PAGE = 10_000


class _Recording:
    """Answers each read from `answer(sql, params)` and keeps every statement."""

    def __init__(self, answer: Callable[[str, dict[str, Any]], list[dict[str, Any]]]) -> None:
        self.answer = answer
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.statements.append((sql, dict(params or {})))
        return self.answer(sql, params or {})


def _sha(uri: str) -> str:
    return f"{abs(hash(uri)):064d}"[-64:]


def _page_world(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """A namespace where no document is held, each document has one chunk version and
    one original in ten, and every tenth of those originals another head names too."""
    if "cityHash64(p.1, p.2)" in sql:
        return [{"k": i} for i, _ in enumerate(params["pairs"])]
    if "FROM loom.chunk_terms" in sql:
        return [
            {"namespace": ns, "source_uri": uri, "version_id": 10**12 + i}
            for i, (ns, uri) in enumerate(params["pairs"])
        ]
    if "WHERE sha IN {shas:Array(String)}" in sql:
        rows = []
        for sha in params["shas"]:
            n = int(sha) % 10_000
            rows.append({"namespace": NS, "source_uri": f"doc://{n:05d}.md", "sha": sha})
            if n % 100 == 0:
                rows.append({"namespace": NS, "source_uri": "doc://other.md", "sha": sha})
        return rows
    if "AS sha FROM loom.documents FINAL" in sql:
        return [
            {"namespace": ns, "source_uri": uri, "sha": f"{int(uri[6:11]):064d}"}
            for ns, uri in params["pairs"]
            if int(uri[6:11]) % 10 == 0
        ]
    return []  # nothing held


def _release(**kw: Any) -> tuple[steps_held.ReleaseKeys, _Recording]:
    ch = _Recording(_page_world)
    docs = [f"doc://{i:05d}.md" for i in range(PAGE)]
    keys = asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=ch, **kw))  # type: ignore[arg-type]
    return keys, ch


def test_a_release_page_binds_no_list_past_one_form_field() -> None:
    keys, ch = _release()
    assert len(keys.filter.docs) == PAGE
    lists = 0
    for sql, params in ch.statements:
        for name, value in params.items():
            if isinstance(value, list):
                lists += 1
                assert ch_params.fits(value), f"{name} of {sql[:80]}"
    assert lists > len(ch.statements)  # the page's lists went out a slice at a time


def test_bytes_another_head_names_stay_and_the_pages_own_go() -> None:
    keys, _ = _release()
    owned = {sha for _, sha in keys.originals}
    assert len(owned) == 900  # one original in ten, less the tenth another head names
    assert f"{0:064d}" not in owned and f"{10:064d}" in owned
    assert keys.originals[(NS, f"{10:064d}")] == ("doc://00010.md",)


def test_a_user_runner_reads_the_chunk_versions_of_the_user_alone() -> None:
    _, ch = _release(user_id="ana")
    (sql, params), *_ = [s for s in ch.statements if "FROM loom.chunk_terms" in s[0]]
    assert sql.endswith(" AND user_id = {uid:String}") and params["uid"] == "ana"
    _, ch = _release()
    (sql, _), *_ = [s for s in ch.statements if "FROM loom.chunk_terms" in s[0]]
    assert "user_id" not in sql


def test_a_page_past_one_filter_is_filter_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steps_held, "chunks", lambda values: [[v] for v in values])
    with pytest.raises(FilterOverflow):
        asyncio.run(
            steps_held.release_keys(
                ORG,
                NS,
                [f"doc://{i:05d}.md" for i in range(5)],
                ch=_Recording(_page_world),  # type: ignore[arg-type]
            )
        )


def test_a_document_held_again_is_left_out_of_the_release() -> None:
    def world(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "WHERE source_uri IN {uris:Array(String)}" in sql:
            return [{"source_uri": "doc://00002.md"}]
        return _page_world(sql, params)

    keys = asyncio.run(
        steps_held.release_keys(
            ORG,
            NS,
            ["doc://00001.md", "doc://00002.md"],
            ch=_Recording(world),  # type: ignore[arg-type]
        )
    )
    assert keys.filter.docs == ((NS, "doc://00001.md"),)


def test_a_users_addresses_reach_the_documents_and_drafts_that_name_them() -> None:
    """A document another writer wrote that names the user as publisher, protector or
    hidden-passage reviewer is the user's: the documents step blanks the name, so a held
    one is kept and waits, and an unheld one of a held namespace is in a page."""
    sql = steps_held.scope_addresses_sql(user=True)

    def branch(table: str) -> str:
        return next(b for b in sql.split(" UNION DISTINCT ") if f" FROM {table} WHERE " in b)

    assert DOCUMENT_PERSON in branch("loom.documents")
    assert DRAFT_PERSON in branch("loom.document_drafts")
    assert "target_user_id" in branch("loom.document_links")
    assert DOCUMENT_PERSON not in branch("loom.chunks")
    assert DOCUMENT_PERSON not in steps_held.scope_addresses_sql(user=False)
    params = steps_held._params(ORG, "user_id", [NS], ["Ana", "ana@acme.com"], {})
    assert params["uids"] == params["spellings"] == ["ana", "ana@acme.com"]
    assert "spellings" not in steps_held._params(ORG, "namespace", [NS], [], {})


MIRROR = "acl-" + "a1" * 12
SHADOW = f"{NS}~derived"


def _holds_of_legal(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """`legal` has an active hold."""
    return [{"namespace": NS}] if "FROM loom.legal_holds" in sql else []


def test_a_mirror_is_paired_with_its_namespace_from_the_postgres_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the registry's ClickHouse rows are frozen, so the pair
    a statement binds comes from Postgres, and a name with no mirror's form reads none."""
    from server.core import pg

    fetched: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.knowledge_mirrors" in sql
        fetched.append(args)
        return [{"mirror": MIRROR, "namespace": NS}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _Recording(_holds_of_legal)
    params = asyncio.run(steps_held.held_params_of(ORG, [MIRROR, NS], ch=ch))  # type: ignore[arg-type]
    assert params["held_mirrors"] == [(MIRROR, NS)] and params["held_ns"] == [MIRROR, NS]
    assert fetched == [(ORG, [NS])]
    assert not any("knowledge_mirrors" in sql for sql, _ in ch.statements)
    assert asyncio.run(steps_held.held_params_of(ORG, [NS], ch=ch))["held_mirrors"] == []  # type: ignore[arg-type]
    assert fetched == [(ORG, [NS])]


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_an_unread_postgres_registry_is_unreadable_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        raise ConnectionError("pool closed")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    with pytest.raises(steps_held.HoldsUnreadable):
        asyncio.run(
            steps_held.held_namespaces(ORG, "user_id", "ana", ch=_Recording(_holds_of_legal))
        )  # type: ignore[arg-type]


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_scope_that_names_no_mirror_reads_its_holds_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace scope with no mirror's name reads its held namespaces filtered by the
    scope and no registry, so an unread registry stops no erasure of it."""
    from server.core import pg

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        raise ConnectionError("pool closed")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _Recording(_holds_of_legal)
    held = asyncio.run(steps_held.held_namespaces(ORG, "namespace_list", [NS, "open"], ch=ch))  # type: ignore[arg-type]
    assert held == [NS]
    [(sql, params)] = ch.statements
    assert "namespace IN {held_ns:Array(String)}" in sql and params["held_ns"] == [NS, "open"]
    # A derived shadow reads its target's holds in the same statement, and no registry.
    held = asyncio.run(
        steps_held.held_namespaces(ORG, "namespace_list", [SHADOW, "open~derived"], ch=ch)  # type: ignore[arg-type]
    )
    assert held == [SHADOW]
    assert ch.statements[-1][1]["held_ns"] == [NS, SHADOW, "open", "open~derived"]


@pytest.mark.legal_holds
def test_a_users_held_scope_reads_the_registry_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The held namespaces of a user's scope and the pairs its statement binds come from
    one read of the holds and one of the registry; a held namespace's derived shadow is
    held by its holds, named with no read."""
    from server.core import pg

    fetched: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        fetched.append(args)
        return [{"mirror": MIRROR, "namespace": NS}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _Recording(_holds_of_legal)
    params: dict[str, Any] = {}
    asyncio.run(steps_held.bind_held(params, ORG, "user_id", "ana", ch=ch))  # type: ignore[arg-type]
    assert params["held_ns"] == [MIRROR, NS, SHADOW] and params["held_mirrors"] == [(MIRROR, NS)]
    assert params["held_shadows"] == [(SHADOW, NS)]
    assert len(fetched) == 1 and len(ch.statements) == 1


@pytest.mark.legal_holds
def test_a_held_scope_given_its_holders_reads_neither_the_holds_nor_the_registry_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step reads the scope's held namespaces and its mirrors' namespaces once, and
    hands them to the held scope, so the two reads never disagree within a step."""
    from server.core import pg

    holds, registry = (
        "SELECT DISTINCT namespace FROM loom.legal_holds",
        "SELECT mirror, namespace FROM loom.knowledge_mirrors",
    )

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql.startswith(holds):
            return [{"namespace": NS}]
        if sql.startswith(registry):
            return [{"mirror": MIRROR, "namespace": NS}]
        return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _Recording(answer)
    holders = asyncio.run(steps_held.scope_holders(ORG, "user_id", "ana", ch=ch))  # type: ignore[arg-type]
    held = asyncio.run(
        steps_held.held_scope(
            ORG, "user_id", "ana", user_id="ana", spellings=["ana"], holders=holders, ch=ch
        )  # type: ignore[arg-type]
    )
    assert held.namespaces == (MIRROR, NS, SHADOW)
    assert held.mirrors == ((MIRROR, NS), (SHADOW, NS))
    assert [sql.startswith((holds, registry)) for sql, _ in ch.statements].count(True) == 2


def test_an_unpublished_head_in_a_held_repositorys_document_set_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a namespace whose only hold names a repository reads
    the heads not published yet under the repository's address prefix, and keeps those
    the hold covers by their address: never a document that only carries its tag."""
    from server.core import pg
    from server.knowledge.domain.legal_holds import HeldSet

    rid = "0a1b2c3d4e"
    uri = f"repo-doc:{rid}:docs/a.md"
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        head = {"namespace": NS, "tags": [f"repo:{rid}"], "blob_path": "", "artifact_sha256": ""}
        head |= {"mine": True, "theirs": False}
        return [{**head, "source_uri": uri}, {**head, "source_uri": "docs://links-it"}]

    async def held_sets(org: str, namespaces: Any, **_: Any) -> dict[str, HeldSet]:
        return {NS: HeldSet({}, {}, {rid: (3,)})}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "held_sets", held_sets)
    found = asyncio.run(steps_held._unpublished(ORG, [NS], [], owners={}))
    assert found == ([(NS, uri, "", "", "")], [])
    [(sql, args)] = sent
    assert "starts_with(h.source_uri, p)" in sql and args[2:5] == ([], [], [f"repo-doc:{rid}:"])


def test_a_users_unpublished_held_heads_are_read_with_every_other_writers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For a user the read answers each held head not published yet, of any writer: which
    of them are the user's is a column of the answer, computed by the statement, and no
    condition on its rows. So is the column that says which are another writer's that
    names nobody of the user's. The user's heads are the scope's; the rest are apart,
    another writer's at an address with no row of the user's among them."""
    from server.core import pg
    from server.knowledge.domain.legal_holds import HeldSet

    own, theirs = "doc://own.md", "doc://theirs.md"
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "octet_length(v)" in sql:
            return []  # no stored name longer in bytes than in characters
        sent.append((sql, args))
        head = {"namespace": NS, "tags": [], "artifact_sha256": ""}
        return [
            {**head, "source_uri": own, "blob_path": "a" * 64, "mine": True, "theirs": False},
            {
                **head,
                "source_uri": theirs,
                "blob_path": "b" * 64,
                "mine": False,
                "theirs": True,
                "users_delivery": False,
            },
        ]

    async def held_sets(org: str, namespaces: Any, **_: Any) -> dict[str, HeldSet]:
        return {NS: HeldSet({}, {own: (1,), theirs: (1,)})}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "held_sets", held_sets)
    ch = _Recording(lambda _sql, _params: [])  # no row of the user's at any address
    found = asyncio.run(steps_held._unpublished(ORG, [NS], ["Ana"], owners={}, ch=ch))  # type: ignore[arg-type]
    assert found == ([(NS, own, "", "a" * 64, "")], [(NS, theirs, "", "b" * 64, "")])
    [(sql, args)] = sent
    select, where = sql.split(" FROM loom.knowledge_heads h WHERE ")
    assert select.endswith(" AS mine") and "$6" in select and "$6" not in where
    assert select.count(" AS theirs, ") == 1 and "theirs" not in where
    assert args[5] == ["ana"]


def _under_postgres(
    monkeypatch: pytest.MonkeyPatch, uploaded: list[tuple[str, str]]
) -> list[tuple[Any, ...]]:
    """The Postgres authority with no mirror in its registry and no delivery not yet
    settled, where the user's upload records name `uploaded`: the calls of that read, as
    (org, user id, namespaces)."""
    from server.core import pg
    from server.erasure.store import steps_pg

    asked: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.knowledge_mirrors" in sql or "FROM loom.knowledge_deliveries" in sql
        return []

    async def uploaded_by(org: str, user_id: str, *, namespaces: Any = None) -> list[Any]:
        asked.append((org, user_id, namespaces))
        return list(uploaded)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_pg, "uploaded_by", uploaded_by)
    return asked


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_filter_carries_only_the_held_originals_their_upload_records_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a user's filter by address or census carries a held original the user
    has no upload record of, or drops one they have. The held documents name 503
    originals: one the user uploaded, 500 of other writers, and those of two heads not
    yet published, the user's and another writer's. The user's four upload records name
    the first, the two unpublished heads' and one no held document names. The filter by
    address and the census both carry the three held ones. The fourth is erasable, and
    is all the filter of a run beside a hold names: it carries no held original, nor
    does the filter that leaves the held namespaces out."""
    own, mine, theirs, free = "a" * 64, "b" * 64, "c" * 64, "d" * 64
    others = [f"{i:064d}" for i in range(500)]
    uploaded = [(NS, own), (NS, mine), (NS, theirs), (NS, free)]

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished(
            [(NS, "doc://mine.md", "", mine, "")], [(NS, "doc://theirs.md", "", theirs, "")]
        )

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if _reads_kept_originals(sql):
            return [{"namespace": NS, "sha": sha} for sha in (own, *others)]
        if "cityHash64(p.1, p.2)" in sql:
            return [{"k": 2}]
        return _one_held_namespace(sql, params)

    _under_postgres(monkeypatch, uploaded)
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    ch = _Recording(answer)
    held = _user_scope(ch)
    wanted = ((NS, own), (NS, mine), (NS, theirs))
    by_address = held.by_address(set())
    assert by_address.held_blobs == wanted, f"{len(by_address.held_blobs)} bound for 4 records"
    assert held.held_uploads == wanted and held.erasable_blobs == ((NS, free),)
    exclude = steps_held.exclusion(held)
    assert exclude is not None
    assert (exclude.blobs, exclude.held_blobs) == ((((NS, free),),), ())
    assert held.outside().held_blobs == ()
    _, _, counted = asyncio.run(
        steps_held.held_addresses(ORG, "user_id", "ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
    )
    assert tuple(counted) == wanted


@pytest.mark.legal_holds
def test_a_users_scope_with_no_user_id_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the held scope of a user is read with no user id: the user's upload
    records would be read for no user, and the list a replay's delete binds and the
    erasable originals of a run would both lack every original only those records name.
    The call is refused before any read, as one with no spellings is."""
    _under_postgres(monkeypatch, [(NS, "a" * 64)])
    ch = _Recording(_one_held_namespace)
    with pytest.raises(TypeError, match="user id"):
        asyncio.run(steps_held.held_scope(ORG, "user_id", "ana", spellings=["ana"], ch=ch))  # type: ignore[arg-type]
    assert ch.statements == []
    with pytest.raises(TypeError, match="spellings"):
        asyncio.run(steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", ch=ch))  # type: ignore[arg-type]
    # A namespace's scope names no user.
    assert asyncio.run(steps_held.held_scope(ORG, "namespace", NS, ch=ch)).namespaces == (NS,)  # type: ignore[arg-type]


@pytest.mark.legal_holds
def test_held_addresses_names_the_held_originals_a_user_uploaded_and_none_for_a_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For a user scope `held_addresses` answers, of the originals and artifacts the held
    documents name, those of a head not published yet among them, whoever wrote it, the
    ones an upload record of the user's in the held namespaces names: the list the held
    scope of a document step holds. Here the records name each kind: the original of a
    stored version, the original and the artifact of the user's unpublished head, the
    original of another writer's, and the original a version ClickHouse stores at the
    address of the user's unpublished head names. A record of an original no held
    document names is not among them, and is erasable. Another writer's unpublished head
    at an address with no row of the user's is a held document of the user's scope here,
    since it names an original of the user's upload records. A namespace scope's count
    does not use the originals: it reads neither them nor an upload record."""
    held, fresh, theirs = "doc://held.md", "doc://fresh.md", "doc://theirs.md"
    published, original, artifact, shared = "c" * 64, "a" * 64, "b" * 64, "d" * 64
    older = "f" * 64
    originals = steps_held.originals_sql(held=True, stored=True)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql.startswith("SELECT DISTINCT namespace FROM loom.legal_holds"):
            return [{"namespace": NS}]
        if sql == originals:
            return [{"namespace": NS, "sha": published}]
        if sql.startswith(_STORED_AT):  # the versions stored at the unpublished heads' addresses
            return [{"namespace": NS, "source_uri": fresh, "sha": older}]
        if sql.startswith(_HELD_DOCUMENTS):
            return [{"namespace": NS, "source_uri": held, "k": 1, "stag": ""}]
        if "cityHash64(p.1, p.2)" in sql:
            return [{"k": 2}]
        return []

    async def unpublished(
        org: str, held_ns: Any, spellings: Any, **_: Any
    ) -> steps_held.Unpublished:
        # As the read answers: for a user their own heads apart from the other writers',
        # and with no user every head as the scope's.
        mine, others = [(NS, fresh, "", original, artifact)], [(NS, theirs, "", shared, "")]
        if spellings:
            return steps_held.Unpublished(mine, others)
        return steps_held.Unpublished([*mine, *others], [])

    named = [(NS, original), (NS, artifact), (NS, published), (NS, shared), (NS, older)]
    unheld = (NS, "e" * 64)
    asked = _under_postgres(monkeypatch, [*named, unheld])
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)

    ch = _Recording(answer)
    of_user = asyncio.run(
        steps_held.held_addresses(ORG, "user_id", "ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
    )
    assert of_user == ([NS, SHADOW], [(NS, fresh), (NS, held)], named)
    assert asked == [(ORG, "ana", [NS, SHADOW])]
    assert [sql for sql, _ in ch.statements].count(originals) == 1
    scope = asyncio.run(
        steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
    )
    assert scope.held_uploads == tuple(named)
    assert scope.erasable_blobs == (unheld,)
    assert [(ns, uri) for ns, uri, _ in scope.docs] == [(NS, held), (NS, fresh), (NS, theirs)]

    ch = _Recording(answer)
    asked.clear()
    of_namespace = asyncio.run(steps_held.held_addresses(ORG, "namespace", NS, ch=ch))  # type: ignore[arg-type]
    assert of_namespace == ([NS], [(NS, fresh), (NS, held), (NS, theirs)], [])
    assert not any(_reads_kept_originals(sql) for sql, _ in ch.statements)
    assert asked == []


@pytest.mark.legal_holds
def test_for_the_postgres_count_a_census_reads_no_kept_original_when_the_user_uploaded_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of what a census hands its Postgres count, for a user with no
    upload record in a held namespace, reads the originals the held documents name, or
    answers one: it answers the held documents as for any user and no original, and
    sends ClickHouse no read of the kept originals."""
    held = "doc://held.md"

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if _reads_kept_originals(sql):
            return [{"namespace": NS, "sha": "a" * 64}]
        if sql.startswith("SELECT namespace, source_uri"):  # the held documents
            return [{"namespace": NS, "source_uri": held}]
        return _one_held_namespace(sql, params)

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished([], [(NS, "doc://theirs.md", "", "b" * 64, "")])

    asked = _under_postgres(monkeypatch, [])
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    ch = _Recording(answer)
    found = asyncio.run(
        steps_held.held_addresses(ORG, "user_id", "ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
    )
    assert found == ([NS, SHADOW], [(NS, held)], [])
    assert asked == [(ORG, "ana", [NS, SHADOW])]
    assert not any(_reads_kept_originals(sql) for sql, _ in ch.statements)


@pytest.mark.legal_holds
def test_a_users_upload_records_unread_fail_the_census_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a census of a user's scope answers a list of held originals though the
    user's upload records could not be read: the list may lack an original the step
    keeps, so the read is one of holds that cannot be read."""
    from server.erasure.store import steps_pg

    async def unread(*_: Any, **__: Any) -> list[Any]:
        raise ConnectionError("pool closed")

    _under_postgres(monkeypatch, [])
    monkeypatch.setattr(steps_pg, "uploaded_by", unread)
    with pytest.raises(steps_held.HoldsUnreadable):
        asyncio.run(
            steps_held.held_addresses(
                ORG, "user_id", "ana", spellings=["ana"], ch=_Recording(_one_held_namespace)
            )  # type: ignore[arg-type]
        )


def test_a_users_census_hands_the_held_originals_to_the_postgres_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a user scope's census, the one that decides and the
    one kept as evidence, gives the Postgres count what `held_addresses` answered: the
    held namespaces, the held documents and, of the originals the held documents name,
    those the user's upload records name."""
    from server.core import authority_copy, pg
    from server.erasure.store import census, memory_names

    document, original = (NS, "doc://held.md"), (NS, "a" * 64)
    asked: list[tuple[Any, ...]] = []
    counted: list[dict[str, Any]] = []

    async def held_addresses(*args: Any, **_: Any) -> tuple[list[Any], list[Any], list[Any]]:
        asked.append(args)
        return [NS], [document], [original]

    async def pg_residue(*_: Any, **given: Any) -> dict[str, int]:
        counted.append(given)
        return {}

    async def nothing(*_: Any, **__: Any) -> dict[str, int]:
        return {}

    async def none_named(*_: Any, **__: Any) -> memory_names.Named:
        return memory_names.Named()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(memory_names, "named_memories", none_named)
    monkeypatch.setattr(steps_held, "held_addresses", held_addresses)
    monkeypatch.setattr(census, "pg_residue", pg_residue)
    monkeypatch.setattr(census, "table_residue", nothing)
    monkeypatch.setattr(census, "_proven_residue", nothing)
    monkeypatch.setattr(authority_copy, "residue", nothing)

    asyncio.run(census.residue_census(ORG, "user_id", "ana", spellings=["ana"]))
    _, errors = asyncio.run(census.evidence_census(ORG, "user_id", "ana", spellings=["ana"]))
    assert errors == {} and asked == [(ORG, "user_id", "ana")] * 2
    assert [given.get("held_originals") for given in counted] == [[original]] * 2
    assert [given.get("held_documents") for given in counted] == [[document]] * 2
    assert [given.get("held_namespaces") for given in counted] == [[NS]] * 2


def _one_held_namespace(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """`legal` has an active hold, and every other read answers nothing."""
    return [{"namespace": NS}] if sql.startswith(_HELD_NAMESPACES) else []


_HELD_NAMESPACES = "SELECT DISTINCT namespace FROM loom.legal_holds"
# The reads of the originals a version of a document names: over the heads, and over
# every stored version. `HELD_DOCUMENTS_SQL`, which each of them embeds, reads
# `loom.documents FINAL` itself, so a case tells them apart by these.
_OF_HEADS = "AS sha FROM loom.documents FINAL WHERE"
_OF_STORED = "AS sha FROM loom.documents WHERE"
# The read of the originals the versions stored at bound addresses name, and the two
# reads of the held documents ClickHouse lists: a census's and a step's.
_STORED_AT = "SELECT namespace, source_uri, sha FROM ("
_HELD_DOCUMENTS = (
    "SELECT namespace, source_uri FROM (",
    "SELECT namespace, source_uri, cityHash64(",
)


def _reads_kept_originals(sql: str) -> bool:
    """Whether `sql` is the read of the originals the held documents name: its own
    condition, before the held documents' text opens on the next line, is `IN` them."""
    return sql.startswith(
        "SELECT DISTINCT namespace, sha FROM (SELECT namespace, arrayJoin("
    ) and sql.split("\n", 1)[0].endswith(" AND (namespace, source_uri) IN (")


def _user_scope(ch: _Recording) -> Any:
    return asyncio.run(
        steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", spellings=["ana"], ch=ch)  # type: ignore[arg-type]
    )


@pytest.mark.legal_holds
def test_a_users_erasable_originals_are_their_own_that_no_held_version_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's erasable originals of the held namespaces are those their upload records
    and the stored versions of their documents name, less those a stored version of a
    held document names: one statement, whose rows are the list."""
    from server.core import pg

    own = ((NS, "a" * 64), (NS, "b" * 64))

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if " UNION ALL " in sql and "FROM loom.blob_uploads" in sql:
            return [{"namespace": ns, "sha": sha} for ns, sha in own]
        return _one_held_namespace(sql, params)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _Recording(answer)
    held = _user_scope(ch)
    # The read of the user's records alone, for the held documents that name them, has
    # no union.
    read = [(sql, params) for sql, params in ch.statements if " UNION ALL " in sql]
    assert len(read) == 1, "no statement of the held scope reads the user's own originals"
    [(sql, params)] = read
    uploads, written = sql.split(" UNION ALL ", 1)
    mine = "WHERE org = {org:String} AND user_id = {uid:String} AND namespace IN {held_ns:Array(String)}"
    assert uploads.endswith(f"toString(sha256) AS sha FROM loom.blob_uploads {mine}")
    assert written.startswith(
        f"SELECT namespace, arrayJoin([blob_path, artifact_sha256]) AS sha FROM loom.documents {mine}"
    )
    kept = steps_held.originals_sql(held=True, stored=True)
    assert sql.endswith(f") WHERE sha != '' AND (namespace, sha) NOT IN ({kept})")
    assert params["uid"] == "ana" and params["held_ns"] == [NS, SHADOW]
    assert held.erasable_blobs == own


@pytest.mark.legal_holds
@pytest.mark.parametrize(
    ("scope_type", "scope", "user"),
    [("user_id", "ana", {"user_id": "ana", "spellings": ["ana"]}), ("namespace", NS, {})],
    ids=["user", "namespace"],
)
def test_a_held_scope_reads_the_unpublished_held_heads_before_the_stored_versions(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope: str, user: dict[str, Any]
) -> None:
    """`held_scope` reads the held heads a delivery still owes before its first read of the
    stored versions: a head committed before the step is then unpublished at that read or
    stored at the later ones, so its document and its original are held either way. Read
    after them, a head published in between would be in neither list."""
    from server.core import pg

    order: list[str] = []

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append("stored")
        return []

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        order.append("unpublished")
        return steps_held.Unpublished([], [])

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    asyncio.run(
        steps_held.held_scope(
            ORG, scope_type, scope, holders=([NS], {}), ch=_Recording(stored), **user
        )  # type: ignore[arg-type]
    )
    # The held documents, their chunk versions, the kept originals and the erasable
    # ones, and for a user the user's upload records: with none, the held documents
    # that name their originals are not read.
    assert order == ["unpublished", *["stored"] * (5 if user else 4)]


@pytest.mark.legal_holds
def test_a_users_held_originals_are_those_of_every_stored_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's scope reads the originals a hold keeps from every stored version of the
    held documents, with one text for a document step's held scope and the census's held
    addresses, which reads them for a user with an upload record in a held namespace, so
    both keep the same originals. A namespace's scope reads the heads."""

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished([], [])

    _under_postgres(monkeypatch, [(NS, "a" * 64)])
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)

    def kept(run: Callable[[_Recording], Any]) -> set[str]:
        ch = _Recording(_one_held_namespace)
        asyncio.run(run(ch))
        return {sql for sql, _ in ch.statements if _reads_kept_originals(sql)}

    user: dict[str, Any] = {"spellings": ["ana"]}
    text = steps_held.originals_sql(held=True, stored=True)
    assert _OF_STORED in text and _OF_HEADS not in text
    of_step = kept(
        lambda ch: steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", ch=ch, **user)  # type: ignore[arg-type]
    )
    of_census = kept(lambda ch: steps_held.held_addresses(ORG, "user_id", "ana", ch=ch, **user))  # type: ignore[arg-type]
    assert of_step == {text} and of_census == {text}

    of_namespace = kept(lambda ch: steps_held.held_scope(ORG, "namespace", NS, ch=ch))  # type: ignore[arg-type]
    assert of_namespace == {steps_held.originals_sql(held=True)}
    [text] = of_namespace
    assert _OF_HEADS in text and _OF_STORED not in text


@pytest.mark.legal_holds
def test_a_page_of_a_catalog_walk_reads_the_originals_the_held_heads_name_among_its_hashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of a held namespace's catalog walk asks which of its hashes a held head
    names: one statement over the heads ClickHouse stores, the read of the kept
    originals cut to the hashes bound, and the held heads not yet published, read with
    the holds the walk read once. It answers, of the hashes given, those either names."""
    from server.knowledge.domain.legal_holds import HeldSet

    stored, fresh, theirs, free, elsewhere = (letter * 64 for letter in "abcde")
    given: list[dict[str, Any]] = []

    async def unpublished(org: str, held_ns: Any, spellings: Any, **kw: Any) -> Any:
        given.append({"held_ns": held_ns, "spellings": spellings, **kw})
        return steps_held.Unpublished(
            [(NS, "doc://fresh.md", "", fresh, "")],
            [(NS, "doc://theirs.md", "", "", theirs), ("other", "doc://x.md", "", elsewhere, "")],
        )

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"namespace": NS, "sha": sha} for sha in params["shas"] if sha == stored]

    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    ch = _Recording(answer)
    holds = steps_held.NamespaceHolds({}, {NS: HeldSet({"plans": (1,)}, {})})
    shas = [free, elsewhere, theirs, fresh, stored]
    kept = asyncio.run(steps_held.held_originals_among(ORG, NS, shas, holds, ch=ch))  # type: ignore[arg-type]

    assert kept == {stored, fresh, theirs}
    [(sql, params)] = ch.statements
    of_heads = steps_held.originals_sql(held=True)
    assert sql == of_heads + " AND sha IN {shas:Array(String)}" and _OF_HEADS in sql
    assert params == {
        "org": ORG,
        "held_ns": [NS],
        "held_mirrors": [],
        "held_shadows": [],
        "shas": sorted(shas),
    }
    [read] = given
    assert read["held_ns"] == [NS] and read["spellings"] == ()
    assert read["sets"] is holds.sets and read["owners"] is holds.owners


def test_a_users_census_leaves_out_only_the_originals_a_held_version_names() -> None:
    """Of a user's upload records in a held namespace the census leaves out those of an
    original a stored version of a held document names, and counts every other: the
    condition names no erasable list and no user. A namespace's condition reads the
    heads."""
    of_user = steps_held.held_rows_sql("blob", user=True)
    assert "toString(sha256)) NOT IN (" not in of_user and "{uid:String}" not in of_user
    assert of_user == (
        "(namespace IN {held_ns:Array(String)} AND (namespace, toString(sha256)) IN "
        f"({steps_held.originals_sql(held=True, stored=True)}))"
    )
    kept, erasable = steps_held.originals_sql(held=True), steps_held.originals_sql(held=False)
    assert steps_held.held_rows_sql("blob") == (
        "(namespace IN {held_ns:Array(String)} AND ((namespace, toString(sha256)) IN "
        f"({kept}) OR (namespace, toString(sha256)) NOT IN ({erasable})))"
    )
    assert _OF_HEADS in kept and _OF_HEADS in erasable


_UNPUBLISHED = "(namespace, toString(sha256)) IN {held_unpublished:Array(Tuple(String, String))}"


class _Counting(_Recording):
    """A recording client whose counts answer zero."""

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, int]:
        self.statements.append((sql, dict(params or {})))
        return {"n": 0}


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_census_leaves_out_the_upload_record_of_an_original_an_unpublished_held_head_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ClickHouse count of a user's upload records leaves out the records of the
    originals a held head committed in Postgres and not yet published names, any
    writer's, beside those the stored versions of the held documents name: the kept
    originals of the user's step, which `held_scope` unites the same way. The heads are
    read before the first count, and no other count of the census binds them into its
    statement."""
    from server.erasure.store import census

    fresh, artifact, theirs = "a" * 64, "b" * 64, "c" * 64
    heads = steps_held.Unpublished(
        [(NS, "doc://fresh.md", "", fresh, artifact)], [(NS, "doc://theirs.md", "", theirs, "")]
    )
    ch = _Counting(_one_held_namespace)
    reads_at: list[int] = []

    async def unpublished(org: str, held_ns: Any, spellings: Any, **_: Any) -> Any:
        assert (org, list(held_ns), tuple(spellings)) == (ORG, [NS, SHADOW], ())
        reads_at.append(sum(sql.startswith("SELECT count()") for sql, _ in ch.statements))
        return heads

    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    asyncio.run(
        census.table_residue(ORG, "user_id", "ana", contact_keys=[], spellings=["ana"], ch=ch)
    )  # type: ignore[arg-type]

    counts = [(sql, params) for sql, params in ch.statements if sql.startswith("SELECT count()")]
    [(uploads, bound)] = [c for c in counts if " FROM loom.blob_uploads WHERE " in c[0]]
    kept = steps_held.held_rows_sql("blob", user=True, unpublished=_UNPUBLISHED)
    assert uploads.endswith(f" AND NOT ({kept})")
    stored = steps_held.originals_sql(held=True, stored=True)
    assert kept == (
        "(namespace IN {held_ns:Array(String)} AND ((namespace, toString(sha256)) IN "
        f"({stored}) OR {_UNPUBLISHED}))"
    )
    assert bound["held_unpublished"] == [(NS, fresh), (NS, artifact), (NS, theirs)]
    assert set(bound["held_unpublished"]) == steps_held._named_originals((), heads)
    assert reads_at == [0]
    assert [sql for sql, _ in counts if "held_unpublished" in sql] == [uploads]


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_count_that_reads_no_upload_record_reads_no_unpublished_held_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A count of a user's scope that reaches no upload record binds the held namespaces
    alone: it sends no read of the held heads not yet published, which only the count
    of the user's upload records leaves out by a list."""

    async def unread(*_: Any, **__: Any) -> Any:
        raise AssertionError("a count with no upload record read the unpublished heads")

    monkeypatch.setattr(steps_held, "_unpublished", unread)
    params: dict[str, Any] = {}
    ch = _Recording(_one_held_namespace)
    assert asyncio.run(steps_held.bind_held(params, ORG, "user_id", "ana", ch=ch)) == ""  # type: ignore[arg-type]
    assert params == {
        "org": ORG,
        "held_ns": [NS, SHADOW],
        "held_mirrors": [],
        "held_shadows": [(SHADOW, NS)],
    }
    assert "held_unpublished" not in steps_held.held_exclusion("loom.blob_uploads", "user_id", [NS])


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
def test_a_census_leaves_out_a_held_documents_rows_of_the_index_staging_table(
    scope_type: str,
) -> None:
    """The census count of `loom.chunk_vectors_staging` leaves out the rows a hold keeps,
    as the count of `loom.chunk_vectors` does: the index step drops a held namespace's
    partitions of both, and a build may fill the staging table again from the chunks the
    hold kept before the census counts. Fails when the staging table takes no hold
    condition, so the census of an erasure beside a hold counts those rows."""
    index = steps_held.held_exclusion("loom.chunk_vectors", scope_type, [NS])
    assert index.startswith(" AND NOT (")
    assert steps_held.held_exclusion("loom.chunk_vectors_staging", scope_type, [NS]) == index


def test_a_users_release_reads_the_originals_of_every_stored_version() -> None:
    """A user's release runner reads the originals of its documents, and the other
    documents that name them, from every stored version, so an older version's original
    is the runner's to erase and to count; a namespace's runner reads the heads."""
    originals = "arrayJoin([blob_path, artifact_sha256]) AS sha FROM loom.documents"
    docs = [f"doc://{i:05d}.md" for i in range(20)]

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # `_page_world` answers the reads of the heads: here, those of every version.
        return _page_world(sql.replace(_OF_STORED, _OF_HEADS), params)

    ch = _Recording(stored)
    keys = asyncio.run(steps_held.release_keys(ORG, NS, docs, user_id="ana", ch=ch))  # type: ignore[arg-type]
    of_user = [sql for sql, _ in ch.statements if originals in sql]
    assert len(of_user) == 2
    assert not any("AS sha FROM loom.documents FINAL" in sql for sql in of_user)
    assert keys.originals == {(NS, f"{10:064d}"): ("doc://00010.md",)}

    ch = _Recording(_page_world)
    asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=ch))  # type: ignore[arg-type]
    of_namespace = [sql for sql, _ in ch.statements if originals in sql]
    assert len(of_namespace) == 2
    assert all("AS sha FROM loom.documents FINAL" in sql for sql in of_namespace)


@pytest.mark.legal_holds
def test_under_postgres_a_users_erasable_originals_include_their_postgres_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a user's upload records are Postgres rows: those of
    the held namespaces join the erasable originals, but for an original a hold keeps,
    that of a held head not published yet among them. Records that cannot be read are
    holds that cannot be read."""
    from server.core import pg
    from server.erasure.store import steps_pg

    kept, fresh, free, own = "a" * 64, "b" * 64, "c" * 64, "d" * 64
    asked: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        # No mirror in the registry, and no delivery not yet settled at the head's address.
        assert "loom.knowledge_mirrors" in sql or "FROM loom.knowledge_deliveries" in sql
        return []

    async def uploaded_by(org: str, user_id: str, *, namespaces: Any = None) -> list[Any]:
        asked.append((org, user_id, namespaces))
        return [(NS, kept), (NS, fresh), (NS, free)]

    async def unread(*_: Any, **__: Any) -> list[Any]:
        raise ConnectionError("pool closed")

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished([(NS, "doc://fresh.md", "", fresh, "")], [])

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if _reads_kept_originals(sql):
            return [{"namespace": NS, "sha": kept}]
        if "FROM loom.blob_uploads" in sql:
            return [{"namespace": NS, "sha": own}]
        if "cityHash64(p.1, p.2)" in sql:
            return [{"k": 2}]
        return _one_held_namespace(sql, params)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_pg, "uploaded_by", uploaded_by)
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    held = _user_scope(_Recording(answer))
    assert asked == [(ORG, "ana", [NS, SHADOW])]
    assert held.held_uploads == ((NS, kept), (NS, fresh))
    assert held.erasable_blobs == ((NS, free), (NS, own))

    monkeypatch.setattr(steps_pg, "uploaded_by", unread)
    with pytest.raises(steps_held.HoldsUnreadable):
        _user_scope(_Recording(answer))


def test_a_users_originals_past_one_filter_run_as_pages_of_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past one filter a user's erasable originals of the held namespaces run before the
    address pages, while the rows that name them are stored, as include filters with no
    document that each bind as many lists as a filter holds, whether the scope has no
    address left or a page of them. Under such a page a document statement matches
    nothing. A namespace's scope has none."""
    from server.erasure.domain.held_scope import HELD_PARAMS, HeldScope

    monkeypatch.setattr(steps_held, "chunks", lambda values: [[v] for v in values])
    originals = tuple((NS, f"{i:064d}") for i in range(5))
    held = HeldScope(namespaces=(NS,), erasable_blobs=originals)
    address = (NS, "doc://00001.md")

    def one_address(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "LIMIT {page:UInt32}" in sql:
            return [{"namespace": address[0], "source_uri": address[1]}]
        return [{"k": 1}] if "cityHash64(p.1, p.2)" in sql else []

    async def pages(answer: Any, scope_type: str, scope: str, **kw: Any) -> list[Any]:
        found = steps_held.erasable_pages(ORG, scope_type, scope, held, ch=_Recording(answer), **kw)  # type: ignore[arg-type]
        return [f async for f in found]

    user: dict[str, Any] = {"user_id": "ana", "spellings": ["ana"]}
    of_user = asyncio.run(pages(lambda sql, params: [], "user_id", "ana", **user))
    assert [(f.mode, f.docs, f.doc_keys, f.version_ids) for f in of_user] == [
        ("include", (), (), ())
    ] * 2
    assert [len(f.blobs) for f in of_user] == [HELD_PARAMS, 1]
    assert tuple(b for f in of_user for part in f.blobs for b in part) == originals
    assert of_user[0].predicate("doc") == (" AND 0", {})

    before_addresses = asyncio.run(pages(one_address, "user_id", "ana", **user))
    assert [f.docs for f in before_addresses] == [(), (), (address,)]
    assert before_addresses[:2] == of_user

    assert asyncio.run(pages(lambda sql, params: [], "namespace", NS)) == []
    assert [f.docs for f in asyncio.run(pages(one_address, "namespace", NS))] == [(address,)]


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_past_one_filter_no_page_carries_an_unpublished_held_heads_original_or_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past one filter, a held head of the user committed in Postgres and not yet
    published names an original that a stored version of a paged document of the user
    also names, and ClickHouse lists the head's address among the erasable ones, since
    the head it stores there is under no hold. No page's filter carries that original or
    that address: the pages of originals carry the erasable originals, the page of
    addresses the paged document with the erasable original it names, and no other."""
    kept, own = "a" * 64, "b" * 64
    others = [f"{i:064d}" for i in range(5)]
    paged, fresh = (NS, "doc://paged.md"), (NS, "doc://fresh.md")

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished([(NS, fresh[1], "", kept, "")], [])

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "LIMIT {page:UInt32}" in sql:
            listed = [a for a in (fresh, paged) if a > (params["a_ns"], params["a_uri"])]
            return [{"namespace": ns, "source_uri": uri} for ns, uri in listed]
        if "cityHash64(p.1, p.2)" in sql:
            return [{"k": i} for i, _ in enumerate(params["pairs"], 1)]
        named = [{"namespace": NS, "source_uri": paged[1], "sha": sha} for sha in (kept, own)]
        if sql.startswith("SELECT namespace, source_uri, sha FROM ("):
            # The originals the stored versions of the page's documents name.
            return named if paged in {tuple(p) for p in params["pairs"]} else []
        if "WHERE sha IN {shas:Array(String)}" in sql:
            # The stored versions that name them: the paged document's alone.
            return [r for r in named if r["sha"] in params["shas"]]
        return _one_held_namespace(sql, params)

    _under_postgres(monkeypatch, [(NS, kept), (NS, own), *((NS, sha) for sha in others)])
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    monkeypatch.setattr(steps_held, "chunks", lambda values: [[v] for v in values])
    ch = _Recording(answer)
    held = _user_scope(ch)
    assert fresh in {(ns, uri) for ns, uri, _ in held.docs}
    assert set(held.erasable_blobs) == {(NS, own), *((NS, sha) for sha in others)}
    assert steps_held.exclusion(held) is None  # past one filter

    async def pages() -> list[Any]:
        found = steps_held.erasable_pages(
            ORG,
            "user_id",
            "ana",
            held,
            user_id="ana",
            spellings=["ana"],
            ch=ch,  # type: ignore[arg-type]
        )
        return [f async for f in found]

    filters = asyncio.run(pages())
    assert all(f.mode == "include" for f in filters)
    carried = [b for f in filters for part in f.blobs for b in part]
    assert (NS, kept) not in carried
    assert set(carried) == set(held.erasable_blobs)
    assert [f.docs for f in filters if f.docs] == [(paged,)]
    [of_addresses] = [f for f in filters if f.docs]
    assert of_addresses.blobs == (((NS, own),),)


def test_the_pages_of_a_held_namespace_go_on_past_the_held_addresses_a_full_page_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse lists five addresses of a held namespace as erasable, two to a page.
    Three of them are held documents of the scope, each through a head committed in
    Postgres and not yet published: the last address of the first page and both of the
    second. The walk goes on from the last address a page listed, held or not, and ends
    on a short page: the document after the held ones is reached, no page carries a held
    address, and three pages are listed."""
    from server.erasure.domain.held_scope import HeldScope

    first, last = (NS, "doc://a.md"), (NS, "doc://e.md")
    held_addresses = [(NS, f"doc://{letter}.md") for letter in "bcd"]
    listed = sorted([first, *held_addresses, last])
    held = HeldScope(namespaces=(NS,), docs=tuple((ns, uri, "") for ns, uri in held_addresses))
    keysets: list[tuple[str, str]] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "LIMIT {page:UInt32}" in sql:
            after = (params["a_ns"], params["a_uri"])
            keysets.append(after)
            assert len(keysets) <= len(listed), "the walk reads the same page again"
            left = [a for a in listed if a > after][: params["page"]]
            return [{"namespace": ns, "source_uri": uri} for ns, uri in left]
        if "cityHash64(p.1, p.2)" in sql:
            return [{"k": i} for i, _ in enumerate(params["pairs"], 1)]
        return []

    async def pages() -> list[Any]:
        found = steps_held.erasable_pages(ORG, "namespace", NS, held, ch=_Recording(answer))  # type: ignore[arg-type]
        return [f async for f in found]

    monkeypatch.setattr(steps_held, "ERASABLE_PAGE", 2)
    filters = asyncio.run(pages())
    assert [f.docs for f in filters] == [(first,), (last,)]
    assert keysets == [("", ""), held_addresses[0], held_addresses[2]]


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_release_keeps_what_a_held_head_not_yet_published_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release runner reads the held heads of its namespace committed in Postgres and
    not yet published before any stored version. An original such a head names stays
    out of the runner's filter, though only a released document names it in ClickHouse,
    and a released document with such a head at its own address is left out, so its row
    waits."""
    order: list[str] = []
    original = f"{10:064d}"  # doc://00010.md's alone, by ClickHouse's rows
    again = "doc://00020.md"

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        order.append("unpublished")
        heads = [(NS, "doc://fresh.md", "", original, ""), (NS, again, "", "", "")]
        return steps_held.Unpublished(heads[:1], heads[1:])

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append("stored")
        return _page_world(sql, params)

    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    docs = [f"doc://{i:05d}.md" for i in range(30)]
    keys = asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=_Recording(stored)))  # type: ignore[arg-type]

    assert order[0] == "unpublished" and order.count("unpublished") == 1
    released = [uri for _, uri in keys.filter.docs]
    assert again not in released and len(released) == 29
    # Of the three originals the thirty documents name, another stored head names the
    # first, the head not yet published the second, and the third is the document's
    # that is left out.
    assert keys.originals == {} and keys.filter.blobs == ()


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
@pytest.mark.parametrize(
    ("scope_type", "spellings", "bound_at"), [("user_id", ["Ana"], "$7"), ("namespace", [], "$6")]
)
def test_a_replays_bound_reaches_the_read_of_the_heads_a_delivery_still_owes(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, spellings: list[str], bound_at: str
) -> None:
    """A held scope read with a replay's bound takes as the scope's, of the heads a
    delivery still owes, those its erasure covered. Any scope: a head last committed
    before the bound. A user's: a head the user wrote whose text was written before it,
    and, under one negation of the writer test, another writer's head that names the
    user in a person column since before it, so a text the user wrote from the bound on
    is not the scope's under a name its head keeps from before. A namespace's: a head
    first committed before the bound whose text was written before it, with no test of
    a user. The bound is the last argument, in UTC, compared in the column that says
    which heads are the scope's and in no condition on the rows, so a head left out is
    answered with the other writers' and its original stays kept. With no bound the
    read sends the same statement less that condition. The column that says which heads
    another writer wrote that name nobody of the user's holds no bound: it reads the
    same with one and without, and is `false` for a namespace's scope."""
    from datetime import UTC, datetime

    from server.core import pg
    from server.erasure.domain.scopes import PERSON_COLUMNS
    from server.erasure.store import steps_pg
    from server.knowledge.domain.legal_holds import HeldSet

    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "octet_length(v)" in sql:
            return []  # no stored name longer in bytes than in characters
        # A user's scope also reads the user's upload records; the heads are this case.
        if "FROM loom.knowledge_heads" in sql:
            sent.append((sql, args))
        return []

    async def held_sets(org: str, namespaces: Any, **_: Any) -> dict[str, HeldSet]:
        return {NS: HeldSet({"plans": (1,)}, {})}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "held_sets", held_sets)

    def read(**bound: Any) -> Any:
        return steps_held.held_scope(
            ORG,
            scope_type,
            "ana" if spellings else NS,
            user_id="ana" if spellings else "",
            spellings=spellings,
            holders=([NS], {}),
            ch=_Recording(lambda _sql, _params: []),  # type: ignore[arg-type]
            **bound,
        )

    asyncio.run(read())
    asyncio.run(read(before=datetime(2026, 3, 1, 12, 0, 1)))
    (plain, plain_args), (bounded, bounded_args) = sent
    # The bound as the row's ISO text reads it: the same instant, a UTC timestamp.
    at = f"({bound_at}::timestamptz AT TIME ZONE 'UTC')"
    written_before = f"(h.row->>'ingested_at')::timestamp < {at}"
    if spellings:
        wrote = 'lower(h.user_id COLLATE "C") = ANY($6::text[])'
        named = [
            f"({steps_pg._pg_named_before(key, set_at, '$6', at)})"
            for key, set_at in PERSON_COLUMNS.items()
        ]
        covered = f"({wrote} AND {written_before}) OR (NOT {wrote} AND ({' OR '.join(named)}))"
    else:
        covered = f"(h.first_committed_at < {bound_at} AND {written_before})"
    condition = f" AND (h.committed_at < {bound_at} OR {covered})"
    for time in ("committed_at", "ingested_at", "protected_at", "hidden_visible_at"):
        assert time not in plain
    assert bounded.count(condition) == 1
    assert bounded.replace(condition, "") == plain
    select, where = bounded.split(" FROM loom.knowledge_heads h WHERE ")
    assert select.endswith(f"{condition} AS mine")

    def theirs(statement: str) -> str:
        return statement.split(" AS artifact_sha256, ")[1].split(" AS theirs, ")[0]

    # The bound is in `mine` alone: the other column reads the same with it and without.
    assert theirs(bounded) == theirs(plain) and bound_at not in theirs(bounded)
    for time in ("committed_at", "ingested_at", "protected_at", "hidden_visible_at", bound_at):
        assert time not in where
    if spellings:
        # One name test per person column, each with the time that name was set, all
        # under the one negation of the writer test; a first commit is not read.
        assert condition.count("NOT ") == 1 and "first_committed_at" not in bounded
        assert theirs(plain).startswith(f"NOT COALESCE({wrote} OR ")
        assert theirs(plain).endswith(", false)")
        others = condition.split(f" OR (NOT {wrote} AND (")[1]
        for key, set_at in PERSON_COLUMNS.items():
            assert others.count(f"row->>'{key}'") == 1
            assert others.count(f"(row->>'{set_at}')::timestamp < {at}") == 1
    else:
        assert "user_id" not in bounded and "$7" not in bounded
        assert theirs(plain) == "false"
    assert bounded_args == (*plain_args, datetime(2026, 3, 1, 12, 0, 1, tzinfo=UTC))
    assert len(bounded_args) == int(bound_at[1:])


_AMONG = "IN {pairs:Array(Tuple(String, String))}"


def test_the_address_read_among_given_addresses_binds_them_in_each_tables_own_read() -> None:
    """The read of a scope's addresses among bound ones holds the condition on the
    addresses once in the read of each table of `ADDRESS_TABLES`, on `owner_uri` for a
    table keyed by its owner and on `source_uri` for every other, so each table is read
    by its own key. Without it the read holds no such condition, and is the same text
    less those conditions, for a user's rows and a namespace's, with a keyset or none."""
    import re

    from server.erasure.store.mutations import DOC_FILTER_KINDS

    among = steps_held.scope_addresses_sql(user=True, among=True)
    union = among.removeprefix("SELECT namespace, source_uri FROM (").removesuffix(")")
    branches = union.split(" UNION DISTINCT ")
    owned = 0
    for table, branch in zip(steps_held.ADDRESS_TABLES, branches, strict=True):
        by_owner = DOC_FILTER_KINDS.get(table) == "owner_doc"
        owned += by_owner
        assert f" FROM {table} WHERE " in branch
        uri = "owner_uri" if by_owner else "source_uri"
        assert branch.count(_AMONG) == 1 and branch.endswith(f" AND (namespace, {uri}) {_AMONG}")
    assert 0 < owned < len(branches)
    condition = re.compile(r" AND \(namespace, (?:owner|source)_uri\) " + re.escape(_AMONG))
    for user in (True, False):
        for after in (True, False):
            plain = steps_held.scope_addresses_sql(user=user, after=after)
            assert "{pairs:" not in plain
            bound = steps_held.scope_addresses_sql(user=user, after=after, among=True)
            assert condition.sub("", bound) == plain


def _other_writers_heads(
    monkeypatch: pytest.MonkeyPatch, *uris: str, theirs: bool = True
) -> list[tuple[Any, ...]]:
    """The Postgres authority with no mirror and no upload record, where the source
    `plans` of `legal` is held and the heads a delivery still owes are another writer's
    at `uris`, tagged with that source, that name nobody of the user's (`theirs`): each
    head as `_unpublished` answers it."""
    from server.erasure.store import steps_pg
    from server.knowledge.domain.legal_holds import HeldSet

    async def owed(org: str, namespaces: Any, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        # A user's scope reads the held namespace's shadow too.
        assert (org, set(namespaces) - {SHADOW}) == (ORG, {NS})
        head = {"namespace": NS, "tags": ["source:plans"], "artifact_sha256": ""}
        answered = {"mine": not theirs, "theirs": theirs, "users_delivery": False}
        return [{**head, "source_uri": u, "blob_path": _sha(u), **answered} for u in uris]

    async def held_sets(org: str, namespaces: Any, **_: Any) -> dict[str, HeldSet]:
        return {NS: HeldSet({"plans": (1,)}, {})}

    _under_postgres(monkeypatch, [])
    monkeypatch.setattr(steps_pg, "held_unpublished_heads", owed)
    monkeypatch.setattr(steps_held, "held_sets", held_sets)
    return [(NS, u, "plans", _sha(u), "") for u in uris]


def _rows_of_the_user_at(*uris: str) -> Callable[[str, dict[str, Any]], list[dict[str, Any]]]:
    """A ClickHouse with one held namespace that stores a row of the user's at `uris`
    alone, and lists no held document."""
    among = steps_held.scope_addresses_sql(user=True, among=True)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql == among:
            return [{"namespace": NS, "source_uri": u} for _, u in params["pairs"] if u in uris]
        return _one_held_namespace(sql, params)

    return answer


@pytest.mark.legal_holds
def test_another_writers_unpublished_held_head_is_a_users_where_a_row_of_theirs_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of two held heads not yet published that another writer wrote and that name
    nobody of the user's, the one at whose address ClickHouse stores a row of the user's
    is a held document of the user's scope, and the other stays apart. One statement
    asks ClickHouse which: the read of the user's addresses in the held namespaces among
    exactly those two, bound as that read binds a user's spellings and the held
    namespaces. A namespace's read, a read whose heads are all the scope's and one under
    the ClickHouse authority send no such statement."""
    from server.core import pg

    stored, bare = "doc://stored.md", "doc://bare.md"
    with_row, without = _other_writers_heads(monkeypatch, stored, bare)
    among = steps_held.scope_addresses_sql(user=True, among=True)

    def read(spellings: list[str]) -> tuple[steps_held.Unpublished, _Recording]:
        ch = _Recording(_rows_of_the_user_at(stored))
        found = asyncio.run(steps_held._unpublished(ORG, [NS], spellings, owners={}, ch=ch))  # type: ignore[arg-type]
        return found, ch

    found, ch = read(["Ana"])
    assert found == ([with_row], [without])
    [(sql, params)] = ch.statements
    assert sql == among
    assert params["pairs"] == sorted([(NS, stored), (NS, bare)])
    bound = steps_held._params(ORG, "user_id", [NS], ["Ana"], {})
    assert {name: params[name] for name in bound} == bound
    assert (params["org"], params["held_ns"], params["uids"]) == (ORG, [NS], ["ana"])

    # A read with no spellings, a namespace's, asks ClickHouse nothing.
    found, ch = read([])
    assert found == ([], [with_row, without]) and ch.statements == []
    _other_writers_heads(monkeypatch, stored, bare, theirs=False)
    found, ch = read(["Ana"])
    assert found == ([with_row, without], []) and ch.statements == []
    monkeypatch.setattr(pg, "enabled", lambda: False)
    found, ch = read(["Ana"])
    assert found == ([], []) and ch.statements == []


@pytest.mark.legal_holds
def test_a_user_whose_only_held_document_is_another_writers_unpublished_head_has_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse lists no held document of the user's, and the one held head not yet
    published is another writer's that names nobody of the user's. The erasure of the
    user would skip a held document where ClickHouse stores a row of the user's at that
    head's address, and none where it stores no such row."""
    owed = "doc://owed.md"
    _other_writers_heads(monkeypatch, owed)

    def skips(*stored: str) -> bool:
        ch = _Recording(_rows_of_the_user_at(*stored))
        return asyncio.run(
            steps_held.scope_has_held_documents(
                ORG,
                "user_id",
                "ana",
                user_id="ana",
                spellings=["ana"],
                ch=ch,  # type: ignore[arg-type]
            )
        )

    assert skips(owed) is True
    assert skips() is False


@pytest.mark.legal_holds
def test_the_versions_stored_at_an_unpublished_held_heads_address_are_read_after_the_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step's held scope, a census's held addresses and the list a count of a user's
    upload records binds each read, after the held heads not yet published, the
    originals the versions ClickHouse stores at those heads' addresses name, bound to
    exactly those addresses: every stored version for a user, with one text for the
    three, and the head ClickHouse stores for a namespace's held scope. The originals
    that read answers are kept: one the user's upload record names is among the held
    uploads and not among the erasable originals, the count's list holds it, and for a
    namespace one an erasable head also names is not among the erasable originals."""
    owed, original, stored = "doc://owed.md", "a" * 64, "b" * 64
    order: list[str] = []
    of_erasable_heads = steps_held.originals_sql(held=False)

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        order.append("unpublished")
        return steps_held.Unpublished([], [(NS, owed, "plans", original, "")])

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql.startswith(_STORED_AT):
            order.append("stored at")
            return [
                {"namespace": ns, "source_uri": uri, "sha": stored} for ns, uri in params["pairs"]
            ]
        if sql == of_erasable_heads:
            return [{"namespace": NS, "sha": stored}]  # an erasable head names the bytes too
        return _one_held_namespace(sql, params)

    _under_postgres(monkeypatch, [(NS, stored)])
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)

    def stored_at(run: Callable[[_Recording], Any]) -> tuple[str, Any]:
        order.clear()
        ch = _Recording(answer)
        out = asyncio.run(run(ch))
        assert order == ["unpublished", "stored at"]
        [(sql, params)] = [s for s in ch.statements if s[0].startswith(_STORED_AT)]
        assert (params["org"], params["pairs"]) == (ORG, [(NS, owed)])
        return sql, out

    user: dict[str, Any] = {"spellings": ["ana"]}
    of_step, held = stored_at(
        lambda ch: steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", ch=ch, **user)  # type: ignore[arg-type]
    )
    assert held.held_uploads == ((NS, stored),) and held.erasable_blobs == ()
    of_census, (_, _, counted) = stored_at(
        lambda ch: steps_held.held_addresses(ORG, "user_id", "ana", ch=ch, **user)  # type: ignore[arg-type]
    )
    assert counted == [(NS, stored)]
    bound: dict[str, Any] = {}
    of_count, term = stored_at(
        lambda ch: steps_held.bind_held(bound, ORG, "user_id", "ana", uploads=True, ch=ch)  # type: ignore[arg-type]
    )
    assert term == _UNPUBLISHED and bound["held_unpublished"] == [(NS, original), (NS, stored)]
    assert of_step == of_census == of_count
    assert _OF_STORED in of_step and _OF_HEADS not in of_step

    of_namespace, held = stored_at(lambda ch: steps_held.held_scope(ORG, "namespace", NS, ch=ch))  # type: ignore[arg-type]
    assert _OF_HEADS in of_namespace and _OF_STORED not in of_namespace
    assert held.erasable_blobs == () and held.keeps_object(NS, stored)


@pytest.mark.legal_holds
@pytest.mark.parametrize("unread", ["the user's rows", "the stored versions"])
def test_an_unread_address_of_an_unpublished_held_head_fails_the_held_scope(
    monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """A held scope whose read of the user's rows at the addresses of another writer's
    held heads not yet published fails, or whose read of the versions stored at such
    addresses fails, is one of holds that cannot be read: no step runs on a scope that
    lacks what either would have kept."""
    owed = "doc://owed.md"
    _other_writers_heads(monkeypatch, owed)
    failing = steps_held.scope_addresses_sql(user=True, among=True)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql == failing if unread == "the user's rows" else sql.startswith(_STORED_AT):
            raise ConnectionError("connection reset")
        return _rows_of_the_user_at(owed)(sql, params)

    with pytest.raises(steps_held.HoldsUnreadable):
        _user_scope(_Recording(answer))


@pytest.mark.legal_holds
def test_another_writers_unpublished_held_head_is_a_users_where_their_delivery_is_not_settled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of the held heads not yet published says, for a user, at which of them a
    delivery not yet settled is the user's, one the user wrote or that names the user in
    a person column: a column the statement computes from the deliveries at the head's
    address under the user's spellings, in no condition on the rows, the same with a
    replay's bound and without, and `false` with no user. Another writer's head that
    names nobody of the user's is a held document of the user's scope where that column
    is true, and ClickHouse is asked only about the other such heads."""
    from datetime import datetime

    from server.core import pg
    from server.erasure.domain.scopes import PERSON_COLUMNS
    from server.erasure.store import steps_pg
    from server.knowledge.domain.legal_holds import HeldSet

    with_delivery, bare = "doc://delivery.md", "doc://bare.md"
    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "octet_length(v)" in sql:
            return []  # no stored name longer in bytes than in characters
        sent.append(sql)
        head = {"namespace": NS, "tags": ["source:plans"], "blob_path": "", "artifact_sha256": ""}
        head |= {"mine": False, "theirs": True}
        return [
            {**head, "source_uri": with_delivery, "users_delivery": True},
            {**head, "source_uri": bare, "users_delivery": False},
        ]

    async def held_sets(org: str, namespaces: Any, **_: Any) -> dict[str, HeldSet]:
        return {NS: HeldSet({"plans": (1,)}, {})}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "held_sets", held_sets)
    ch = _Recording(lambda _sql, _params: [])  # ClickHouse stores no row of the user's
    found = asyncio.run(steps_held._unpublished(ORG, [NS], ["Ana"], owners={}, ch=ch))  # type: ignore[arg-type]
    assert found == ([(NS, with_delivery, "plans", "", "")], [(NS, bare, "plans", "", "")])
    [(sql, params)] = ch.statements
    assert sql == steps_held.scope_addresses_sql(user=True, among=True)
    assert params["pairs"] == [(NS, bare)]

    def column(statement: str) -> str:
        select, where = statement.split(" FROM loom.knowledge_heads h WHERE ")
        assert " AS users_delivery" not in where
        return select.split(" AS theirs, ")[1].split(" AS users_delivery, ")[0]

    of_user = column(sent[0])
    # The writer of the delivery, or a name in one of its person columns: what the
    # Postgres steps delete by and rewrite by.
    names = [steps_pg._pg_names_user(key, "$6", "u.row") for key in PERSON_COLUMNS]
    assert of_user == (
        "EXISTS (SELECT 1 FROM loom.knowledge_deliveries u WHERE u.org = h.org "
        "AND u.namespace = h.namespace AND u.source_uri = h.source_uri AND NOT u.settled "
        f'AND (lower(u.user_id COLLATE "C") = ANY($6::text[]) OR {" OR ".join(names)}))'
    )
    for key in PERSON_COLUMNS:
        assert of_user.count(f"u.row->>'{key}'") == 1
    assert of_user.count(" = ANY($6::text[])") == 1 + len(PERSON_COLUMNS)
    read = steps_pg.held_unpublished_heads
    asyncio.run(
        read(ORG, [NS], ["source:plans"], [], [], spellings=["ana"], before=datetime(2026, 3, 1))
    )
    asyncio.run(read(ORG, [NS], ["source:plans"], [], []))
    assert [column(statement) for statement in sent[1:]] == [of_user, "false"]


@pytest.mark.legal_holds
def test_the_originals_of_deliveries_not_settled_at_an_unpublished_held_heads_address_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's held scope, a census's held addresses and the list a count of a user's
    upload records binds each keep the originals and artifacts that the deliveries not
    yet settled at the addresses of the held heads not yet published name, any writer's:
    versions Postgres holds that ClickHouse does not store yet. One Postgres statement
    reads them by exactly those addresses, after the read of the heads and before the
    read of the versions ClickHouse stores there, so a delivery published in between is
    read at the second. One the user's upload record names is among the held uploads and
    not among the erasable originals. A namespace's held scope sends the same read and
    keeps what it answers, also where an erasable head names the same bytes, and a read
    that fails is one of holds that cannot be read."""
    from server.core import pg
    from server.knowledge.domain.owed_originals import OWED_SHAS

    owed, original, delivered = "doc://owed.md", "a" * 64, "c" * 64
    order: list[str] = []
    sent: list[tuple[str, tuple[Any, ...]]] = []
    state = {"unread": False}
    of_erasable_heads = steps_held.originals_sql(held=False)

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        order.append("unpublished")
        return steps_held.Unpublished([(NS, owed, "plans", original, "")], [])

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM loom.knowledge_deliveries" not in sql:
            return []  # the mirror registry
        if state["unread"]:
            raise ConnectionError("connection reset")
        order.append("deliveries")
        sent.append((sql, args))
        return [{"namespace": NS, "source_uri": owed, "sha": delivered}]

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql.startswith(_STORED_AT):
            order.append("stored at")
        if sql == of_erasable_heads:
            return [{"namespace": NS, "sha": delivered}]  # an erasable head names it too
        return _one_held_namespace(sql, params)

    _under_postgres(monkeypatch, [(NS, delivered)])
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)

    def read(run: Callable[[_Recording], Any]) -> Any:
        order.clear()
        sent.clear()
        return asyncio.run(run(_Recording(answer)))

    user: dict[str, Any] = {"spellings": ["ana"]}
    held = read(
        lambda ch: steps_held.held_scope(ORG, "user_id", "ana", user_id="ana", ch=ch, **user)  # type: ignore[arg-type]
    )
    assert held.held_uploads == ((NS, delivered),) and held.erasable_blobs == ()
    assert order == ["unpublished", "deliveries", "stored at"]
    [(sql, args)] = sent
    assert sql == (
        "SELECT DISTINCT namespace, source_uri, sha "
        f"FROM loom.knowledge_deliveries, {OWED_SHAS} AS sha "
        "WHERE org = $1 AND NOT settled AND (namespace, source_uri) IN "
        "(SELECT * FROM unnest($2::text[], $3::text[]))"
    )
    assert args == (ORG, [NS], [owed])
    _, _, counted = read(
        lambda ch: steps_held.held_addresses(ORG, "user_id", "ana", ch=ch, **user)  # type: ignore[arg-type]
    )
    assert counted == [(NS, delivered)] and order == ["unpublished", "deliveries", "stored at"]
    bound: dict[str, Any] = {}
    read(lambda ch: steps_held.bind_held(bound, ORG, "user_id", "ana", uploads=True, ch=ch))  # type: ignore[arg-type]
    assert bound["held_unpublished"] == [(NS, original), (NS, delivered)]
    assert order == ["unpublished", "deliveries", "stored at"]

    held = read(lambda ch: steps_held.held_scope(ORG, "namespace", NS, ch=ch))  # type: ignore[arg-type]
    assert order == ["unpublished", "deliveries", "stored at"]
    assert [args for _, args in sent] == [(ORG, [NS], [owed])]
    assert held.erasable_blobs == () and held.keeps_object(NS, delivered)

    state["unread"] = True
    with pytest.raises(steps_held.HoldsUnreadable):
        _user_scope(_Recording(answer))


# The read of a user's upload records of the held namespaces, and the parameter the
# read of the held documents that name their originals binds.
_RECORDS_OF_USER = (
    "SELECT DISTINCT namespace, toString(sha256) AS sha FROM loom.blob_uploads "
    "WHERE org = {org:String} AND user_id = {uid:String} AND namespace IN {held_ns:Array(String)}"
)
_RECORDED = "{recorded:Array(Tuple(String, String))}"
_VERSIONS_AT = "SELECT DISTINCT version_id FROM loom.chunk_terms WHERE org = {org:String} AND term"


@pytest.mark.legal_holds
def test_a_users_held_scope_reads_the_held_documents_that_name_their_recorded_originals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's held scope reads the user's upload records of the held namespaces by the
    user and those namespaces alone, with no bound list, cuts them to the originals the
    held documents name, and reads the held documents with a stored version that names
    one of those: each is a held document of the scope whoever wrote it, with its key
    and the chunk versions stored at its address. The select that compares the hashes
    of the stored versions is bound by the held documents, so the table's key cuts it
    to their addresses. The record of an original no held version names stays erasable.
    With no record of a kept original the second read is not sent, and a namespace's
    scope sends neither. Either read failing is one of holds that cannot be read."""
    from server.core import pg

    kept, free, theirs = "a" * 64, "b" * 64, "doc://theirs.md"
    state: dict[str, Any] = {"records": [kept, free], "unread": ""}

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if state["unread"] and state["unread"] in sql:
            raise ConnectionError("connection reset")
        if sql == _RECORDS_OF_USER:
            return [{"namespace": NS, "sha": sha} for sha in state["records"]]
        if " UNION ALL " in sql:  # the user's own originals no held version names
            return [{"namespace": NS, "sha": free}]
        if _reads_kept_originals(sql):
            return [{"namespace": NS, "sha": kept}]
        if _RECORDED in sql:
            return [{"namespace": NS, "source_uri": theirs, "stag": "source:plans"}]
        if sql.startswith(_VERSIONS_AT):
            return [{"version_id": 99}]
        if "cityHash64(p.1, p.2)" in sql:
            return [{"k": 7}]
        return _one_held_namespace(sql, params)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _Recording(answer)
    held = _user_scope(ch)
    [(_, params)] = [s for s in ch.statements if s[0] == _RECORDS_OF_USER]
    assert (params["org"], params["uid"], params["held_ns"]) == (ORG, "ana", [NS, SHADOW])
    [(sql, params)] = [s for s in ch.statements if _RECORDED in s[0]]
    assert params["recorded"] == [(NS, kept)], "the records are cut to the kept originals"
    scoped = "WHERE org = {org:String} AND namespace IN {held_ns:Array(String)} "
    assert sql == (
        "SELECT namespace, source_uri, "
        "arrayFirst(x -> startsWith(x, 'source:'), argMax(tags, version)) AS stag "
        f"FROM loom.documents {scoped}"
        "AND (namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents "
        f"{scoped}AND (namespace, source_uri) IN ({steps_held.HELD_DOCUMENTS_SQL}) "
        f"AND ((namespace, blob_path) IN {_RECORDED} "
        f"OR (namespace, artifact_sha256) IN {_RECORDED})) "
        "GROUP BY namespace, source_uri"
    )
    [(_, params)] = [s for s in ch.statements if s[0].startswith(_VERSIONS_AT)]
    assert params["pairs"] == [(NS, theirs)]
    assert held.docs == ((NS, theirs, "plans"),)
    assert (held.doc_keys, held.version_ids) == ((7,), (99,))
    assert held.erasable_blobs == ((NS, free),)

    for records in ([free], []):
        state["records"] = records
        ch = _Recording(answer)
        held = _user_scope(ch)
        assert [sql for sql, _ in ch.statements].count(_RECORDS_OF_USER) == 1
        assert not any(_RECORDED in sql for sql, _ in ch.statements)
        assert held.docs == ()

    ch = _Recording(answer)
    asyncio.run(steps_held.held_scope(ORG, "namespace", NS, ch=ch))  # type: ignore[arg-type]
    sent = [sql for sql, _ in ch.statements]
    assert _RECORDS_OF_USER not in sent and not any(_RECORDED in sql for sql in sent)

    state["records"] = [kept, free]
    for unread in (_RECORDS_OF_USER, _RECORDED):
        state["unread"] = unread
        ch = _Recording(answer)
        with pytest.raises(steps_held.HoldsUnreadable):
            _user_scope(ch)
        assert unread in ch.statements[-1][0], "the scope stops at the read that failed"


@pytest.mark.legal_holds
def test_under_postgres_a_users_held_scope_names_the_held_documents_of_their_postgres_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a user's upload records are Postgres rows: the read
    of the held documents binds those of them the held documents name. Another writer's
    held head not yet published is a held document of the scope where it names one of
    them, or where a version stored at its address does, and stays apart where neither
    does. Under a replay's bound no such head is one: the documents ClickHouse lists
    are."""
    from datetime import datetime

    kept, at_head, behind = "a" * 64, "b" * 64, "c" * 64
    listed, owed, under, bare = (f"doc://{name}.md" for name in ("listed", "owed", "under", "bare"))

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        others = [(NS, owed, "plans", at_head, ""), (NS, under, "plans", "", "")]
        return steps_held.Unpublished([], [*others, (NS, bare, "plans", "d" * 64, "")])

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if _reads_kept_originals(sql):
            return [{"namespace": NS, "sha": kept}]
        if sql.startswith(_STORED_AT):  # the versions stored at the heads' addresses
            return [{"namespace": NS, "source_uri": under, "sha": behind}]
        if _RECORDED in sql:
            return [{"namespace": NS, "source_uri": listed, "stag": ""}]
        if "cityHash64(p.1, p.2)" in sql:
            return [{"k": i} for i, _ in enumerate(params["pairs"], 1)]
        return _one_held_namespace(sql, params)

    _under_postgres(monkeypatch, [(NS, kept), (NS, at_head), (NS, behind)])
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    ch = _Recording(answer)
    held = _user_scope(ch)
    [(_, params)] = [s for s in ch.statements if _RECORDED in s[0]]
    assert params["recorded"] == [(NS, kept), (NS, at_head), (NS, behind)]
    assert held.docs == ((NS, listed, ""), (NS, owed, "plans"), (NS, under, "plans"))
    assert held.doc_keys == (1, 2, 3)

    bounded = asyncio.run(
        steps_held.held_scope(
            ORG,
            "user_id",
            "ana",
            user_id="ana",
            spellings=["ana"],
            before=datetime(2026, 3, 1),
            ch=_Recording(answer),  # type: ignore[arg-type]
        )
    )
    assert bounded.docs == ((NS, listed, ""),)


_SHARED = "WHERE sha IN {shas:Array(String)}"


def test_a_users_release_keeps_out_only_what_a_held_document_or_the_users_own_names() -> None:
    """A user's release runner asks which of the originals its documents name a stored
    version of a document under an active hold names, or a stored version the user
    wrote, with the hold parameters of the namespace bound: those stay out of its
    filter, and bytes another writer's unheld document names do not. A namespace's
    runner asks which any other head names."""
    docs = [f"doc://{i:05d}.md" for i in range(20)]
    inner = "arrayJoin([blob_path, artifact_sha256]) AS sha FROM loom.documents"
    scoped = "WHERE org = {org:String} AND namespace IN {held_ns:Array(String)}) "

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return _page_world(sql.replace(_OF_STORED, _OF_HEADS), params)

    ch = _Recording(stored)
    asyncio.run(steps_held.release_keys(ORG, NS, docs, user_id="ana", ch=ch))  # type: ignore[arg-type]
    [(sql, params)] = [s for s in ch.statements if _SHARED in s[0]]
    assert sql == (
        "SELECT DISTINCT namespace, source_uri, sha FROM (SELECT namespace, source_uri, "
        f"user_id, {inner} {scoped}{_SHARED} AND (user_id = {{uid:String}} "
        f"OR (namespace, source_uri) IN ({steps_held.HELD_DOCUMENTS_SQL}))"
    )
    bound = steps_held.held_params(ORG, [NS], owners={})
    assert {name: params[name] for name in bound} == bound and params["uid"] == "ana"

    ch = _Recording(_page_world)
    asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=ch))  # type: ignore[arg-type]
    [(sql, params)] = [s for s in ch.statements if _SHARED in s[0]]
    assert sql == (
        "SELECT DISTINCT namespace, source_uri, sha FROM (SELECT namespace, source_uri, "
        f"{inner} FINAL {scoped}{_SHARED}"
    )
    assert set(params) == {"org", "held_ns", "shas"}


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
@pytest.mark.parametrize("user", [{"user_id": "ana"}, {}], ids=["user", "namespace"])
def test_a_release_leaves_out_a_document_with_a_delivery_not_yet_settled_at_its_address(
    monkeypatch: pytest.MonkeyPatch, user: dict[str, Any]
) -> None:
    """A release runner reads, before any stored version, the deliveries not yet settled
    at the addresses of its documents that name an original or an artifact: one Postgres
    statement bound to exactly those addresses. A document with one is left out of the
    filter, with the original only it names in ClickHouse, so its row waits for the pass
    after the delivery lands. A read that fails is one of holds that cannot be read."""
    from server.core import pg

    owed = "doc://00010.md"  # by ClickHouse's rows the only document that names its original
    docs = [f"doc://{i:05d}.md" for i in range(20)]
    order: list[str] = []
    sent: list[tuple[Any, ...]] = []
    state = {"unread": False}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        # The read by address binds its addresses as two lists.
        if "unnest($2::text[], $3::text[])" not in sql:
            return []  # the mirror registry, and the user's writes not yet stored
        if state["unread"]:
            raise ConnectionError("connection reset")
        order.append("deliveries")
        sent.append(args)
        return [{"namespace": NS, "source_uri": owed, "sha": "c" * 64}]

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished([], [])

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append("stored")
        return _page_world(sql.replace(_OF_STORED, _OF_HEADS), params)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)

    def release() -> steps_held.ReleaseKeys:
        return asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=_Recording(stored), **user))  # type: ignore[arg-type]

    keys = release()
    assert order[0] == "deliveries" and order.count("deliveries") == 1
    assert sent == [(ORG, [NS] * len(docs), docs)]
    released = [uri for _, uri in keys.filter.docs]
    assert owed not in released and len(released) == len(docs) - 1
    # Of the two originals the documents name, another stored document names the first,
    # and the second is the document's that is left out.
    assert keys.originals == {} and keys.filter.blobs == ()

    state["unread"] = True
    with pytest.raises(steps_held.HoldsUnreadable):
        release()


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_users_release_keeps_what_the_address_of_a_held_head_not_yet_published_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A user's release runner keeps out of its filter the originals that the versions
    ClickHouse stores at the address of a held head not yet published name, and those
    the deliveries not yet settled there name, read by that address after the heads
    (`_stored_at`): ClickHouse lists no hold on a document held only through such a
    head. A namespace's runner reads neither."""
    from server.core import pg

    owed = "doc://owed.md"
    stored_there, owed_there = f"{10:064d}", f"{20:064d}"  # doc://00010.md's, doc://00020.md's
    docs = [f"doc://{i:05d}.md" for i in range(30)]
    asked: list[Any] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM loom.knowledge_deliveries" not in sql or args[2] != [owed]:
            return []  # the mirror registry, and no delivery at the runner's documents
        asked.append("deliveries")
        return [{"namespace": NS, "source_uri": owed, "sha": owed_there}]

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished([], [(NS, owed, "plans", "", "")])

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql.startswith(_STORED_AT) and params["pairs"] == [(NS, owed)]:
            asked.append("stored at")
            return [{"namespace": NS, "source_uri": owed, "sha": stored_there}]
        return _page_world(sql.replace(_OF_STORED, _OF_HEADS), params)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)
    keys = asyncio.run(
        steps_held.release_keys(ORG, NS, docs, user_id="ana", ch=_Recording(stored))  # type: ignore[arg-type]
    )
    assert asked == ["deliveries", "stored at"]
    assert len(keys.filter.docs) == len(docs)
    assert keys.originals == {} and keys.filter.blobs == ()

    asked.clear()
    keys = asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=_Recording(stored)))  # type: ignore[arg-type]
    assert asked == []
    assert set(keys.originals) == {(NS, stored_there), (NS, owed_there)}


def test_a_users_release_reads_the_users_writes_not_yet_stored_before_any_stored_version() -> None:
    """A user's release runner reads, once a call and before any statement over
    `loom.documents`, the originals that the user's unexpired uploads and open ingestion
    jobs of its namespace name, bound by org, user, namespace and the open states. An
    original the read answers stays out of the filter. A namespace's runner sends no
    such read."""
    docs = [f"doc://{i:05d}.md" for i in range(20)]
    unstored = f"{10:064d}"  # doc://00010.md's alone, by ClickHouse's rows

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM loom.knowledge_uploads" in sql:
            return [{"namespace": NS, "sha": unstored}]
        return _page_world(sql.replace(_OF_STORED, _OF_HEADS), params)

    ch = _Recording(stored)
    keys = asyncio.run(steps_held.release_keys(ORG, NS, docs, user_id="ana", ch=ch))  # type: ignore[arg-type]
    texts = [sql for sql, _ in ch.statements]
    [at] = [i for i, sql in enumerate(texts) if "FROM loom.knowledge_uploads" in sql]
    assert texts[at] == steps_held._USERS_UNSTORED
    assert "FROM loom.knowledge_ingestions FINAL" in texts[at]
    assert ch.statements[at][1] == {
        "org": ORG,
        "uid": "ana",
        "ns": NS,
        "open": ["pending", "processing"],
    }
    assert at < min(i for i, sql in enumerate(texts) if "loom.documents" in sql)
    assert keys.originals == {}

    ch = _Recording(_page_world)
    asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=ch))  # type: ignore[arg-type]
    assert not any("loom.knowledge_uploads" in sql for sql, _ in ch.statements)


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_under_postgres_a_users_release_reads_the_users_writes_not_yet_stored_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a user's release runner reads the user's writes of
    its namespace that are no stored version yet in one Postgres statement bound by
    org, user and namespace: the deliveries not yet settled, the open jobs and the
    unexpired uploads. It is sent before any ClickHouse statement over `loom.documents`,
    and no ClickHouse statement reads the uploads or the jobs. An original it answers
    stays out of the filter. A namespace's runner sends none, and a read that fails is
    one of holds that cannot be read."""
    from server.core import pg
    from server.knowledge.domain import owed_originals

    docs = [f"doc://{i:05d}.md" for i in range(20)]
    unstored = f"{10:064d}"  # doc://00010.md's alone, by ClickHouse's rows
    order: list[str] = []
    sent: list[tuple[str, tuple[Any, ...]]] = []
    state = {"unread": False}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        if "FROM loom.knowledge_jobs" not in sql:
            return []  # the mirror registry, and no delivery at the runner's addresses
        if state["unread"]:
            raise ConnectionError("connection reset")
        order.append("unstored")
        sent.append((sql, args))
        return [{"namespace": NS, "sha": unstored}]

    async def unpublished(*_: Any, **__: Any) -> steps_held.Unpublished:
        return steps_held.Unpublished([], [])

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "loom.documents" in sql:
            order.append("stored")
        return _page_world(sql.replace(_OF_STORED, _OF_HEADS), params)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "_unpublished", unpublished)

    def release(**user: Any) -> tuple[steps_held.ReleaseKeys, _Recording]:
        ch = _Recording(stored)
        return asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=ch, **user)), ch  # type: ignore[arg-type]

    keys, ch = release(user_id="ana")
    [(sql, args)] = sent
    assert args == (ORG, "ana", NS)
    for part in (
        "FROM loom.knowledge_deliveries",
        "FROM loom.knowledge_jobs",
        "FROM loom.knowledge_uploads",
        "NOT settled",
        owed_originals.OPEN_JOB,
        f"FROM loom.knowledge_jobs, {owed_originals.JOB_SHAS} AS sha",
        "expires_at > now()",
    ):
        assert part in sql, part
    assert order[0] == "unstored" and "stored" in order
    read_in_clickhouse = ("loom.knowledge_uploads", "loom.knowledge_ingestions")
    assert not any(table in s for s, _ in ch.statements for table in read_in_clickhouse)
    assert keys.originals == {}

    sent.clear()
    keys, _ = release()
    assert sent == [] and keys.originals == {(NS, unstored): ("doc://00010.md",)}

    state["unread"] = True
    with pytest.raises(steps_held.HoldsUnreadable):
        release(user_id="ana")
