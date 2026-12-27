"""A mirrored copy of one source document, installed as a source's sync leaves it: an
active mirrored source of the namespace, its mirror with a current listing, and the
copy's row and chunk in the mirror under an access list. `install_container` installs a
thread of a chat source's private channel, or an issue of a tracker source's private
team, the same way, with the container in the source's state and the catalogue's rows
counted. `document` writes one row and its chunk, which is
also how a test stores an ordinary document beside the copy. The caller holds a connected
`get_client()`."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

# The stamp the copy's row and chunk are written at: older than any time a test asks for.
_VERSION = 10


@dataclass
class MirroredCopy:
    """The copy: `public_uri` is the address a reader of `namespace` names, `uri` the
    address it is stored at in `mirror`."""

    org: str
    namespace: str
    mirror: str
    source: str
    content: str
    public_uri: str = "gdrive:mirrored-copy"
    row: dict[str, Any] = field(default_factory=dict)

    @property
    def uri(self) -> str:
        return f"{self.public_uri}#{self.source}"


async def document(
    org: str,
    namespace: str,
    uri: str,
    content: str,
    *,
    title: str,
    embed: str = "",
    access_json: str = "",
    tags: tuple[str, ...] = (),
    actor: str = "",
    metadata: dict[str, Any] | None = None,
    source_class: str = "",
    user_id: str = "-",
    ingested_at: datetime | None = None,
) -> dict[str, Any]:
    """Write a document's row and its one chunk, the whole text with its place in it,
    published, as `actor`, with `metadata` and `source_class`, for `user_id` alone when
    it names one, and answer the row. The chunk is embedded as `embed`, or as its own
    text, and its copy row written first, so a search for that text finds it. Both are
    written at `ingested_at`, now when None, to the second, which dates a document with no
    source date in a listing by date."""
    from server.core import pg
    from server.core.ch import get_client
    from server.embedding import get_embedder
    from server.knowledge.store import pg_documents
    from tests.integration import _copy_vectors

    embedder = get_embedder()
    assert embedder.model_name.startswith("fake-"), "This fixture uses only fake embeddings"
    row = {
        "org": org,
        "namespace": namespace,
        "source_uri": uri,
        "doc_id": str(uuid4()),
        "content": content,
        "title": title,
        "metadata": json.dumps(metadata or {}),
        "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "tags": list(tags),
        "version": _VERSION,
        "revision": 0,
        "superseded_at": None,
        "ingested_at": (ingested_at or datetime.now(UTC)).replace(microsecond=0),
        "access_json": access_json,
        "actor": actor,
        "source_class": source_class,
        "user_id": user_id,
    }
    ch = get_client()
    vector = await embedder.embed(embed or content)
    await ch.insert("loom.documents", [row])
    await _copy_vectors.stored(
        [
            {
                "org": org,
                "namespace": namespace,
                "source_uri": uri,
                "chunk_idx": 0,
                "content": content,
                "doc_version": _VERSION,
                # The one chunk is the whole text: it starts at its first character.
                "chunk_metadata": json.dumps({"revision": 0, "char_start": 0, "line_start": 1}),
                "embedding_model": embedder.model_name,
                "embedding_dim": len(vector),
                "embedding": vector,
                "tags": list(tags),
                "ingested_at": row["ingested_at"],
                "source_class": source_class,
                "user_id": user_id,
            }
        ]
    )
    if pg.enabled():
        await pg_documents.commit([row], over={}, targets={uri: 1}, chunked={uri})
    return row


async def install(
    org: str,
    namespace: str,
    content: str,
    access: Any,
    *,
    embed: str = "",
    tags: tuple[str, ...] = (),
    name: str = "mirrored",
    actor: str = "",
    metadata: dict[str, Any] | None = None,
    source_class: str = "",
    kind: str = "gdrive",
    item: dict[str, Any] | None = None,
    kind_options: dict[str, Any] | None = None,
    public_uri: str = "",
    config: dict[str, Any] | None = None,
) -> MirroredCopy:
    """Register the source `name` of `kind`, with its one `item` and `kind_options`, or with
    its `config` and no item (a recording source), and its mirror and write the copy at
    `public_uri` under `access`, embedded as `embed`, or
    as its own text, with `tags` beside its `source-id:` tag, as `actor` (the sync
    worker's own copy, which a removal of the source reaches, needs its) with `metadata`
    and `source_class` (the sync's copy says where it came from with both)."""
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.access_list import to_json
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import mirrors, sources

    copy = MirroredCopy(org, namespace, new_mirror_name(), str(uuid4()), content)
    if public_uri:
        copy.public_uri = public_uri
    now = datetime.now(UTC).replace(microsecond=0)
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=namespace,
            name=name,
            kind=kind,
            source_id=copy.source,
            created_at=now,
            items=[item]
            if item
            else ([] if config else [{"type": "file", "id": "synthetic-file"}]),
            config=config or {},
            kind_options=kind_options or {},
            access="mirrored",
            active=True,
        )
    )
    await mirrors.add_mirror(org, namespace, copy.mirror)
    await mirrors.record_listing(org, copy.mirror, copy.source, name, now)
    copy.row = await document(
        org,
        copy.mirror,
        copy.uri,
        content,
        title="Mirrored copy",
        embed=embed,
        access_json=to_json(access),
        tags=("source-id:" + copy.source, *tags),
        actor=actor,
        metadata=metadata,
        source_class=source_class,
    )
    return copy


async def install_container(
    org: str,
    namespace: str,
    content: str,
    access: Any,
    *,
    container_id: str = "C0SEEDED01",
    container_name: str = "seeded-private",
    name: str = "seeded-chat",
    kind: str = "slack",
) -> MirroredCopy:
    """Register the source `name` of `kind`, a chat source whose private channels' copies
    their members read or a tracker (`linear`) source whose private teams' copies their
    members read, with its one channel or team `container_id`, which its state under the
    mirror names `container_name` and marks private, and write one thread of the channel
    or issue of the team holding `content` under `access`, as the source's sync writes it;
    then count the source into the catalogue, as the end of its sync turn does. A thread's
    address names its channel and an issue's metadata its team (`source_container`), so
    the copy is counted under the container's item."""
    from server.knowledge.app import catalog_stats
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
    from server.knowledge.store import sources

    if kind == "linear":
        item = {"type": "team", "id": container_id}
        options: dict[str, Any] = {"private_teams": {"access": "members"}}
        public_uri = f"linear://{uuid4()}/issue/{uuid4()}"
        metadata: dict[str, Any] | None = {"source_container": container_id}
        entry = {"name": container_name, "key": "SEC", "status": "ok", "private": "1"}
        detail: dict[str, Any] = {"linear_teams": {container_id: entry | {"acl_state": "ok"}}}
    else:
        item = {"type": "channel", "id": container_id}
        options = {"private_channels": {"access": "members"}}
        public_uri = f"slack://T0SEEDED01/{container_id}/1700000000.000100"
        metadata = None
        entry = {"name": container_name, "status": "ok", "private": "1"}
        detail = {"slack_channels": {container_id: entry}}
    copy = await install(
        org,
        namespace,
        content,
        access,
        name=name,
        actor=SYNC_WORKER_ACTOR,
        metadata=metadata,
        kind=kind,
        item=item,
        kind_options=options,
        public_uri=public_uri,
    )
    await sources.write_state(
        org, copy.mirror, copy.source, source_id=copy.source, state_value="", detail=detail
    )
    registered = await sources.get_source(org, namespace, name)
    assert isinstance(registered, KnowledgeSource), registered
    assert await catalog_stats.refresh(replace(registered, mirror=copy.mirror)) > 0
    return copy


async def set_access(copy: MirroredCopy, access: Any) -> None:
    """Write the copy's row again under `access`, as a sync that read a changed list."""
    from server.core import pg
    from server.core.ch import get_client
    from server.knowledge.domain.access_list import to_json
    from server.knowledge.store import pg_documents

    before = copy.row
    copy.row = {**before, "version": before["version"] + 1, "access_json": to_json(access)}
    if pg.enabled():
        await pg_documents.commit(
            [copy.row], over={copy.uri: before["version"]}, targets={copy.uri: 1}
        )
    else:
        await get_client().insert("loom.documents", [copy.row])
