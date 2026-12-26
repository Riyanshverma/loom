"""Documents and chunks in memory for unit tests of the knowledge write routes:
`DocumentStore(monkeypatch)` stands in for the document and chunk stores a
`knowledge.bulk_add` writes through, and `DocumentWrites(monkeypatch)` adds the
single-document seams `knowledge.add` and `knowledge.upsert` use."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.core.ch import sequential_reads_active
from server.core.vectors import codes_state
from server.knowledge.app import writes as kh
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.embedder_tokens import CountsTokens
from tests.unit.source_claims_fake import FakeLeases


class _Embedder(CountsTokens):
    model_name = "fake"
    dim = 4

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return [[0.0] * self.dim for _ in texts]


class DocumentStore:
    """Documents and chunks in memory, with the stores' rules: the newest version row of
    a source is its document, live or a tombstone, a write retires a source's older
    chunk versions only when asked, and under the Postgres authority a write over a
    version that is no longer the head is refused. A delete made on another replica
    reaches a read of the documents only when that read is sequentially consistent or
    an own write's (`own_write` of `documents.get_many_by_uris`).
    Source claims are taken in memory (`claims`) and exclude no other writer, as an
    older build's write takes none."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, postgres: bool = False) -> None:
        self.postgres = postgres
        self.documents: dict[str, documents_repo.DocumentRow] = {}
        # A source's row on the replica that has not received its delete.
        self.behind: dict[str, documents_repo.DocumentRow] = {}
        self.chunks: list[dict[str, Any]] = []
        self.retired: set[tuple[str, int]] = set()
        self.own_retirements: list[tuple[str, int]] = []  # what a load retired of its own
        self.document_inserts = 0
        self.retirement_fails = False
        self.embedder = _Embedder()

        async def no_width_check(table: str, dim: int) -> None:
            return None

        monkeypatch.setattr(pg, "enabled", lambda: postgres)
        monkeypatch.setattr(kh, "get_embedder", lambda: self.embedder)
        monkeypatch.setattr(codes_state, "refuse_width", no_width_check)
        self.claims = FakeLeases.install(monkeypatch, heads=False)
        monkeypatch.setattr(documents_repo, "get_many_by_uris", self.get_many_by_uris)
        monkeypatch.setattr(documents_repo, "document_heads", self.document_heads)
        monkeypatch.setattr(documents_repo, "head_versions", self.head_versions)
        monkeypatch.setattr(documents_repo, "head_columns", self.head_columns)
        monkeypatch.setattr(documents_repo, "insert_many", self.insert_many)
        monkeypatch.setattr(documents_repo, "live_versions", self.document_versions)
        monkeypatch.setattr(knowledge_repo, "insert_chunks", self.insert_chunks)
        monkeypatch.setattr(knowledge_repo, "live_versions_by_uri", self.live_versions_by_uri)
        monkeypatch.setattr(knowledge_repo, "retire_versions", self.retire_versions)

    async def get_many_by_uris(
        self,
        org: str,
        namespace: str,
        uris: list[str],
        *,
        include_superseded: bool = False,
        own_write: bool = False,
    ) -> list[documents_repo.DocumentRow]:
        current = own_write or sequential_reads_active()
        rows = self.documents if current else {**self.documents, **self.behind}
        found = [rows[u] for u in uris if u in rows]
        return [d for d in found if include_superseded or d.superseded_at is None]

    async def document_heads(
        self,
        org: str,
        namespace: str,
        uris: list[str],
        *,
        deleted: bool = False,
        own_write: bool = False,
    ) -> dict[str, documents_repo.DocumentHead]:
        found = await DocumentStore.get_many_by_uris(
            self, org, namespace, uris, include_superseded=deleted, own_write=own_write
        )
        return {
            d.source_uri: documents_repo.DocumentHead(
                d.version, d.content_sha256, d.user_id, d.revision, d.superseded_at is not None
            )
            for d in found
        }

    async def head_versions(self, org: str, namespace: str, uris: Any) -> dict[str, int]:
        """No head apart from the rows: none stands above the row a read answers."""
        return {}

    async def head_columns(
        self,
        org: str,
        namespace: str,
        uris: list[str],
        columns: Any,
        *,
        deleted: bool,
        own_write: bool = False,
    ) -> dict[str, dict[str, Any]]:
        found = await DocumentStore.get_many_by_uris(
            self, org, namespace, uris, include_superseded=deleted, own_write=own_write
        )
        return {
            d.source_uri: {
                "source_uri": d.source_uri,
                "version": d.version,
                "superseded_at": d.superseded_at,
            }
            for d in found
        }

    async def insert_many(
        self,
        rows: list[Any],
        *,
        admission: Any,
        over: Any,
        retire_older: Any = frozenset(),
        built_from: Any = (),
        chunked: bool = False,
    ) -> int:
        self.document_inserts += len(rows)
        for row in rows:
            uri = row["source_uri"]
            held = self.documents.get(uri)
            if self.postgres and over.get(uri, 0) != (held.version if held else 0):
                raise HeadMoved(uri)
            if held is None or held.version < row["version"]:
                self.documents[uri] = documents_repo.DocumentRow(**row)
            elif uri in self.behind:  # the replica this write reached lacks the newer row
                self.behind[uri] = documents_repo.DocumentRow(**row)
        if self.retirement_fails:
            raise documents_repo.OlderNotRetired(RuntimeError("the retirement was cut off"))
        for row in rows:
            if row["source_uri"] in retire_older:
                self.retired |= {
                    (c["source_uri"], c["doc_version"])
                    for c in self.chunks
                    if c["source_uri"] == row["source_uri"] and c["doc_version"] < row["version"]
                }
        return len(rows)

    async def document_versions(self, org: str, namespace: str, uris: list[str]) -> dict[str, int]:
        live = await self.get_many_by_uris(org, namespace, uris)
        return {d.source_uri: d.version for d in live}

    async def insert_chunks(self, rows: list[Any]) -> int:
        self.chunks.extend(rows)
        return len(rows)

    async def live_versions_by_uri(
        self, org: str, namespace: str, uris: list[str], *, embedding_model: str
    ) -> dict[str, set[int]]:
        return {u: live for u in uris if (live := self.live(u))}

    async def retire_versions(
        self, org: str, namespace: str, versions: Any, *, embedding_models: Any, when: Any
    ) -> None:
        self.own_retirements += [(u, int(v)) for u, v in versions]
        self.retired |= set(self.own_retirements)

    def delete(self, uri: str, *, past: int, elsewhere: bool = False) -> None:
        """A delete of `uri` as it lands under the ClickHouse authority: the chunk
        versions stored at that moment and older than its tombstone are retired, then
        the tombstone, newer than `past`, is the source's row. With `elsewhere` it lands
        on another replica, and the one a load writes to has not received it."""
        held = self.documents[uri]
        if elsewhere:
            self.behind[uri] = held
        version = max(held.version, past) + 1
        self.retired |= {
            (uri, c["doc_version"])
            for c in self.chunks
            if c["source_uri"] == uri and c["doc_version"] < version
        }
        tombstone = {"version": version, "superseded_at": datetime(2024, 5, 1, 10)}
        self.documents[uri] = held.model_copy(update=tombstone)

    def live(self, uri: str) -> set[int]:
        """The versions of `uri` that hold live chunks."""
        versions = {c["doc_version"] for c in self.chunks if c["source_uri"] == uri}
        return {v for v in versions if (uri, v) not in self.retired}

    def live_text(self, uri: str) -> set[str]:
        return {
            c["content"]
            for c in self.chunks
            if c["source_uri"] == uri and (uri, c["doc_version"]) not in self.retired
        }


class DocumentWrites(DocumentStore):
    """`DocumentStore` with the single-document seams an add and an upsert use, a log of
    what each write read and wrote, and a restore."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, postgres: bool = False) -> None:
        self.log: list[str] = []
        self.check_fails = False
        super().__init__(monkeypatch, postgres=postgres)

        async def none(*a: Any, **kw: Any) -> None:
            return None

        async def zero(*a: Any, **kw: Any) -> int:
            return 0

        monkeypatch.setattr(documents_repo, "get_one", self.get_one)
        monkeypatch.setattr(documents_repo, "insert_one", self.insert_one)
        monkeypatch.setattr(knowledge_repo, "find_doc_by_content_sha256", none)
        monkeypatch.setattr(knowledge_repo, "count_active_for_doc", zero)
        monkeypatch.setattr(knowledge_repo, "count_matching_chunk_hashes", zero)

    async def get_one(
        self,
        org: str,
        namespace: str,
        uri: str,
        *,
        include_superseded: bool = False,
        own_write: bool = False,
    ) -> documents_repo.DocumentRow | None:
        found = await documents_repo.get_many_by_uris(
            org, namespace, [uri], include_superseded=include_superseded, own_write=own_write
        )
        return found[0] if found else None

    async def insert_one(
        self,
        row: Any,
        *,
        admission: Any,
        over: int,
        retire_older: bool = False,
        built_from: str = "",
        chunked: bool = False,
    ) -> None:
        await documents_repo.insert_many(
            [row],
            admission=admission,
            over={row["source_uri"]: over},
            retire_older={row["source_uri"]} if retire_older else frozenset(),
            chunked=chunked,
        )

    async def get_many_by_uris(
        self,
        org: str,
        namespace: str,
        uris: list[str],
        *,
        include_superseded: bool = False,
        own_write: bool = False,
    ) -> list[documents_repo.DocumentRow]:
        if uris:  # the store reads nothing for no source
            self.log.append("rows read")
        return await super().get_many_by_uris(
            org, namespace, uris, include_superseded=include_superseded, own_write=own_write
        )

    async def document_versions(self, org: str, namespace: str, uris: list[str]) -> dict[str, int]:
        self.log.append("versions read")
        if self.check_fails:
            raise RuntimeError("the read was cut off")
        live = await super().get_many_by_uris(org, namespace, uris)
        return {d.source_uri: d.version for d in live}

    async def insert_many(self, rows: list[Any], **kw: Any) -> int:
        self.log.append("row written")
        return await super().insert_many(rows, **kw)

    def restore(self, uri: str) -> None:
        """A restore of `uri`: its delete's retirement of the chunks is taken back, a
        write's retirement of its own chunks stays, and the row is live again."""
        self.retired = {r for r in self.retired if r[0] != uri or r in self.own_retirements}
        held = self.documents[uri]
        live = {"version": held.version + 1, "superseded_at": None}
        self.documents[uri] = held.model_copy(update=live)

    def after_the_row(self) -> list[str]:
        """What the last write did once its document row was in."""
        last = len(self.log) - self.log[::-1].index("row written")
        return self.log[last:]
