"""`loom export` / `loom import` — a namespace, or every one, as git-native OKF bundles.

  loom export --namespace NS --out ./knowledge      # rows → Markdown files
  loom import ./knowledge --namespace NS [--verify]  # Markdown files → rows
  loom export --out ./memory                         # every namespace, ./memory/<ns>/
  loom import ./memory                               # each folder into its namespace

Both talk to a running Loom over HTTP with the caller's JWT, or with none on a
single-user server (Loom Lite's default), so they work against any deployment
and go through the same authz, conflict detection and audit as every other write.
The mapping lives in `server/memory/domain/okf_bundle.py` (pure, unit-tested); this
module is the transport and the file system.

Export writes nothing to Loom: `memory.list` pages every live row of the namespace
(all agents), `memory.bulk_get` fetches full values in batches, and the
planned files are written under `--out`. A complete export also removes the
files an earlier export wrote there that this one no longer writes, so a directory
exported into again (a git checkout) stays the namespace; files without Loom's
frontmatter are left alone. Commit the result to a repo the team already
reviews — memory changes, deletes included, become a diff. With `--own` the bundle is
planned from the rows no import wrote, after the whole namespace was read: what this
Loom wrote itself, for machines that exchange memory through a folder each.

Typed edges travel: export pages the namespace's live
`operator_edges` through `memory.export_evidence kind=edges` and writes them
as `relates_to` frontmatter; import re-creates them with `memory.link`
(`--no-links` skips either side). Provenance travels: the
`loom:` block carries `source_class`, `sensitivity`, `superseded_by` and
`valid_to`; `sensitivity: high` rows stay home unless `--include-high`. Pins and files
travel: an import adds a pin the bundle marks and never takes one away.

Import is `memory.set` per concept (under the writer each file records, or `--agent`), subject
to conflict detection. A concept whose live row or pending proposal already holds
everything the set would write is skipped, as is an edge that is already live: re-sending
them would count as reinforcement and write version and audit rows, so a
scheduled sync stays a no-op until the source changes. A concept whose copy was rejected
at the target is not sent again until its text changes. `--prune` deletes the
rows an earlier import wrote whose key has left the bundle, and retracts the caller's own
row of each link an earlier import wrote that has left it, when the export marked its
typed links complete. With
`--verify`, concepts whose frontmatter carries a `human:` verification are
re-attested through `memory.verify` AS THE IMPORTING CALLER — the server
decides the actor from the token (without one, the single user of a server only this
machine reaches, such as Loom Lite); the bundle's actor is recorded in the memory's
tags for provenance, never forged.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from server.cli._client import (
    add_client_options,
    connect,
    count_notes,
    error_line,
    json_headers,
    jwt_claims,
    not_signed_in,
    printed_command,
    refusal_code,
    refusal_detail,
    refused_for_agent,
    renewed,
    run_notes,
    sdk_words,
    shed_wait_s,
    undeclared_hint,
)
from server.cli._proposed import stored_as_proposal, waiting_lines
from server.core.datetimes import naive_utc_now as _now
from server.core.datetimes import to_naive_utc
from server.core.hashing import sha256_value
from server.core.http_redirects import drop_location
from server.core.naming import SENTINEL, fits_rule, named
from server.memory.domain import okf_bundle as okf
from server.memory.domain import okf_evidence as okf_ev
from server.memory.domain import okf_lint
from server.memory.domain.conflicts import canonical
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.edge_relations import canonical_edge
from server.memory.domain.files import detect_value_files, normalize_files
from server.memory.domain.graph_quality import canonical_entities
from server.memory.domain.procedural_contract import retype_for
from server.memory.domain.provenance import (
    OKF_IMPORT_SOURCE,
    OKF_TRACE_PREFIX,
    class_from_trace,
    is_okf_trace,
)
from server.memory.domain.record_kinds import is_reserved
from server.memory.domain.sensitivity import ATTRIBUTE_TAG_PREFIX, SENSITIVITY_TAG_PREFIX, is_high
from server.memory.domain.set_chunk_session import SESSION_PREFIX
from server.memory.domain.trust import actor_for

_PAGE = 1000
_BULK = 500
_DIGESTS = 2000  # not a setting: the most digests memory.export_evidence serves in one call
# Listings of a namespace that keeps changing before the export gives up calling it complete.
_LIST_ATTEMPTS = 3  # not a setting: a CLI's consistency retry while a namespace changes
# The agent of a concept that names none, imported without --agent.
_NO_AGENT = "okf-import"
# A target row: (agent, user_id, session_id, memory_key).
type Row = tuple[str, str, str, str]
# Tags memory.set adds itself (sensitivity tier, attribute labels); a live row carrying one
# the bundle lacks is not a change, since the next write adds it back.
_SERVER_TAGS = (SENSITIVITY_TAG_PREFIX, ATTRIBUTE_TAG_PREFIX)
_LIVE_FIELDS = [
    # the writer, read when the import keeps each row's identity
    "agent",
    "user_id",
    "session_id",
    "memory_type",
    "confidence",
    "source_trace",
    "valid_at",
    "tags",
    "verification",
    "expires_at",
    # prune deletes only the version this listing saw with the import's trace
    "version",
    # a row no import wrote that changed after the export is not written over
    "updated_at",
    # a pending proposal is named among the keys that wait for a review, and a changed
    # concept is written to it as a proposal (`_set_body`)
    "status",
    "pinned",
]
# What memory.list does not return, or blanks for a high row (its hash and entities are
# served by key only); read with memory.bulk_get.
_BULK_FIELDS = ["valid_to", "source_class", "content_sha256", "entities", "source_resource_id"]
# What memory.bulk_get is asked of a concept no listing returned, to find the row the target
# rejected: the status that tells a rejected row, the hash `_holds_text` compares, and the
# trace and time `_moved_on` reads. A rejected copy is compared by the hash alone.
_REJECTED_FIELDS = ["status", "content_sha256", "source_trace", "updated_at"]


def _resolve_token(args: argparse.Namespace) -> str:
    """The token `connect` resolved, '' for none (a single-user server, as Loom Lite runs
    by default, takes calls without one), with `args.server_url` set to its server; exit
    2 for an agent without one, and exit 1 for a server `address_refusal` refuses, before
    a session's token is read."""
    token, source = connect(args, own_client=True)
    if refused_for_agent(source):
        sys.exit(2)
    return token


def _resolve_org(args: argparse.Namespace, token: str) -> str:
    """`--org`, else the token's; '' without a token, which a single-user server fills
    with its own org (`gates.with_single_user_identity`)."""
    org = args.org or str(jwt_claims(token).get("org") or "")
    if not org and token:
        print("Could not infer org from the token; pass --org.", file=sys.stderr)
        sys.exit(2)
    return org


class _OpRefused(RuntimeError):
    """A non-200 answer: its printed line, with the error envelope's `code` and `detail`
    for a caller that counts one refusal apart or reads a field the line cuts."""

    def __init__(self, line: str, raw: bytes) -> None:
        super().__init__(line)
        self.detail = refusal_detail(raw)
        self.code = str(self.detail.get("code") or "")


def _suite_refusal(e: RuntimeError) -> str:
    """The line of a write a required regression suite refused: the suite and the hash
    to record results under, read from `detail.held` because the capped error line can
    cut the hash. '' for any other failure."""
    if not isinstance(e, _OpRefused) or e.code != "CHECKS_REQUIRED":
        return ""
    held = e.detail.get("held") or [{}]
    first = held[0] if isinstance(held[0], dict) else {}
    return (
        f"held by required regression suite {first.get('suite', '')!r} "
        f"(revision {first.get('revision', '')}): record passing results for content hash "
        f"{first.get('content_sha256', '')} with knowledge.suites.submit_results, "
        "then import again"
    )


class _Client:
    def __init__(self, args: argparse.Namespace, token: str) -> None:
        import httpx

        # Kept beside the client: `renewed` is asked with the token a call was sent with
        # and the URL as it was given, which httpx rewrites (host case, a default port).
        self._base, self._token = args.server_url.rstrip("/"), token
        # What a 401 to a call sent without a token adds to its line.
        self._signed_out = "" if token else not_signed_in(args)
        self._hinted = False
        self._c = httpx.AsyncClient(
            base_url=self._base,
            timeout=60.0,
            headers=json_headers(token),
            event_hooks={"response": [drop_location]},
        )

    async def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """The op's JSON object. Every failure is a RuntimeError — no answer, a
        non-200 (named by its error envelope, never the raw body, which can
        quote the concept's content back), a body that is not JSON — so an
        import counts it against the one concept, link or batch and goes on. A 401 to
        a `loom login` session's token is answered by one refresh and one resend, and a
        call the server's request pool refused before it ran (`shed_wait_s`) by one
        resend after the wait it names: `memory.import_evidence` is a batch op, which
        the pool refuses before it is full. The client's first refusal for a missing
        session protection says how a call declares it."""
        import httpx

        try:
            sent = self._token
            r = await self._c.post(f"/v1/{op}", json=body)
            if r.status_code == 401 and (
                token := await asyncio.to_thread(renewed, sent, f"{self._base}/v1/{op}")
            ):
                self._token = token
                self._c.headers["Authorization"] = f"Bearer {token}"
                r = await self._c.post(f"/v1/{op}", json=body)
            if (wait := shed_wait_s(r.status_code, r.content)) is not None:
                await asyncio.sleep(wait)
                r = await self._c.post(f"/v1/{op}", json=body)
        except httpx.HTTPError as e:
            raise RuntimeError(f"{op} → no answer ({type(e).__name__}: {e})") from e
        if r.status_code != 200:
            line = f"{op} → {error_line(r.status_code, r.reason_phrase, r.content)}"
            if r.status_code == 401 and self._signed_out:
                line += f"; {self._signed_out}"
            if not self._hinted and (hint := undeclared_hint(refusal_code(r.content))):
                self._hinted = True
                line += f"; {hint}"
            raise _OpRefused(line, r.content)
        try:
            data = r.json()
        except ValueError as e:
            raise RuntimeError(f"{op} → HTTP 200, not a JSON answer") from e
        count_notes(data)
        return data if isinstance(data, dict) else {}

    async def close(self) -> None:
        await self._c.aclose()

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


# ------------------------------------------------------------------
# export
# ------------------------------------------------------------------


async def _fetch_namespace(
    client: _Client,
    org: str,
    namespace: str,
    *,
    include_tombstoned: bool,
    include_high: bool = False,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], list[str], str, bool]:
    """Every live row of `namespace` (all agents, users and sessions), full
    values, as memory_to_concept dicts; the keys left out because bulk_get did not
    answer them; why the rows are not known to be every row ('' when they are); and
    whether the listing stopped at `limit`, which caps the rows for smoke runs."""
    # Offset pages shift when the namespace changes mid-listing, which can skip a live row;
    # a bundle that says complete without it would let --prune delete its copy. An export
    # that stopped at --limit, or keeps deleted rows, is never complete, so it is listed once.
    for _ in range(_LIST_ATTEMPTS):
        entries, capped = await _list_namespace(
            client, org, namespace, include_tombstoned=include_tombstoned, limit=limit
        )
        if capped or include_tombstoned:
            why = ""
            break
        why = await _not_listed(client, org, namespace, entries)
        if why != _SHIFTED:
            break
    rows, unreadable = await _with_full_values(
        client,
        org,
        namespace,
        entries,
        include_tombstoned=include_tombstoned,
        include_high=include_high,
    )
    if unreadable and not why:
        # Its absence says nothing about the rows around it.
        why = "a listed row was deleted before its full read"
    return rows, unreadable, why, capped


_SHIFTED = "the source changed while it was read (a row was written while it was listed)"


async def _list_namespace(
    client: _Client,
    org: str,
    namespace: str,
    *,
    include_tombstoned: bool,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """The `memory.list` entries of every row, and whether the listing stopped at `limit`."""
    query: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        # "*" drops the predicate on each identity column (memory.list
        # otherwise scopes to one writer identity, default '-').
        "agent": "*",
        "user_id": "*",
        "session_id": "*",
        "sort_by": "recency",
        "include_tombstoned": include_tombstoned,
        # memory.list hides superseded and duplicate rows by default; the
        # bundle renders them as `status: deprecated`, and a bundle without
        # them would let --prune delete their copies.
        "include_superseded": True,
        "include_duplicates": True,
    }
    # A row a shifted page served twice counts once, as the pages arrive: a repeat must not
    # count toward --limit.
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    offset = 0
    while True:
        page_size = _PAGE if limit is None else max(1, min(_PAGE, limit - len(seen)))
        page = await client.post("memory.list", {**query, "limit": page_size, "offset": offset})
        rows = page.get("entries") or []
        for r in rows:
            seen.setdefault(_entry_id(r), r)
        if not page.get("truncated") or not rows:
            return list(seen.values()), False
        # Stopped at the limit only when the server said more rows remain: a namespace of
        # exactly `limit` rows was read whole.
        if limit is not None and len(seen) >= limit:
            return list(seen.values())[:limit], True
        offset += len(rows)


async def _not_listed(
    client: _Client, org: str, namespace: str, entries: list[dict[str, Any]]
) -> str:
    """Why `entries` may miss a live row, or '' when every row memory.keys reads (one
    statement, so the namespace at one moment) is among them. A row written after that
    moment is a later change, which the next export carries."""
    try:
        got = await client.post("memory.keys", {"org": org, "namespace": namespace})
    except RuntimeError as e:
        return f"the source did not answer memory.keys ({e})"
    keys = got.get("keys") or []
    if got.get("truncated"):
        return f"the source holds more live rows than one memory.keys answer ({len(keys)})"
    listed = {_entry_id(r) for r in entries}
    for k in keys:
        if (
            k.get("agent"),
            k.get("user_id"),
            k.get("session_id"),
            k.get("memory_key"),
        ) not in listed:
            return _SHIFTED
    return ""


def _entry_id(r: dict[str, Any]) -> tuple[Any, ...]:
    return (r.get("agent"), r.get("user_id"), r.get("session_id"), r.get("memory_key"))


async def _with_full_values(
    client: _Client,
    org: str,
    namespace: str,
    entries: list[dict[str, Any]],
    *,
    include_tombstoned: bool,
    include_high: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """The entries with their full values, and the keys left out because `memory.bulk_get`
    did not answer them: deleted since the listing, or, with `include_tombstoned`, a deleted
    row whose list preview is a cut value. A deleted row the list carries in full keeps it."""
    # Full values (list previews are capped) grouped by the writer identity,
    # since bulk_get resolves keys within one identity tuple.
    by_ident: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for r in entries:
        ident = (r.get("agent") or "*", r.get("user_id") or "-", r.get("session_id") or "-")
        by_ident.setdefault(ident, []).append(r)

    out: list[dict[str, Any]] = []
    unreadable: list[str] = []
    for (agent, user_id, session_id), rows in by_ident.items():
        # A row the list already calls high stays home, so its value is never read.
        held = {
            r["memory_key"]
            for r in rows
            if not include_high and is_high(r.get("sensitivity"), r.get("tags"))
        }
        keys = [r["memory_key"] for r in rows if r["memory_key"] not in held]
        full: dict[str, dict[str, Any]] = {}
        for i in range(0, len(keys), _BULK):
            got = await client.post(
                "memory.bulk_get",
                {
                    "org": org,
                    "namespace": namespace,
                    "agent": agent or "*",
                    "user_id": user_id,
                    "session_id": session_id,
                    "memory_keys": keys[i : i + _BULK],
                },
            )
            full.update(got.get("results") or {})
        for r in rows:
            g = full.get(r["memory_key"])
            if g is not None and _answered_by_parent(r["memory_key"], g, r.get("version")):
                # A key shaped like a chunk id that bulk_get answered with its parent's row
                # (no row held the key when it read): that is not this row's value.
                g = None
            if g is None and r["memory_key"] not in held and _past_retention(r):
                # bulk_get never serves a high row past its retention window; the list still
                # does until the expiry sweep. It has left the source, as the bundle says.
                continue
            kept_deleted = include_tombstoned and r.get("tombstoned_at")
            if (
                g is None
                and r["memory_key"] not in held
                and not (kept_deleted and not r.get("value_truncated"))
            ):
                # Deleted since the listing, or a deleted row the list does not carry in full
                # (a cut preview, or none for a high row).
                unreadable.append(r["memory_key"])
                continue
            merged = {**r, **{k: v for k, v in (g or {}).items() if v not in (None, "", [], {})}}
            if g is not None:
                # bulk_get's answer, kept even when empty, unless the list says high: during
                # a rolling upgrade the two reads can reach builds that disagree.
                high = is_high(r.get("sensitivity"), r.get("tags"))
                merged["sensitivity"] = "high" if high else g.get("sensitivity")
            merged.setdefault("namespace", namespace)
            merged["agent"] = agent if agent != "*" else (r.get("agent") or "")
            out.append(merged)
    return out, unreadable


def _past_retention(r: dict[str, Any]) -> bool:
    """A high row whose `expires_at` has passed: memory.bulk_get no longer serves it."""
    expires = _when(r.get("expires_at"))
    if not isinstance(expires, datetime) or not is_high(r.get("sensitivity"), r.get("tags")):
        return False
    return expires <= _now()


def _answered_by_parent(
    memory_key: str, answer: dict[str, Any], listed_version: int | None
) -> bool:
    """Whether bulk_get answered `memory_key` with another row: a chunk-id-shaped key
    (`chunk:memory.set:<parent>:<n>`) that no row holds reads its parent. This build marks
    that answer with `resolved_from`, and a duplicate row's own answer with `duplicate_of`,
    which an older build's bulk_get never filled. An older build marks a parent's answer only
    by `canonical_key` (a duplicate parent's own canonical), so a chunk-shaped key answered
    with a canonical key and another version than the listed row is taken as another row's
    too."""
    if answer.get("resolved_from"):
        return True
    if answer.get("duplicate_of"):
        return False  # the row's own answer: it is a duplicate
    rest = memory_key.removeprefix("chunk:memory.set:")
    parent, _, index = rest.rpartition(":")
    if rest == memory_key or not index.isdigit():
        return False
    version = answer.get("version")
    other_version = listed_version is not None and version not in (None, listed_version)
    canonical = answer.get("canonical_key")
    return canonical == parent or (bool(canonical) and other_version)


async def _fetch_evidence(
    client: _Client, org: str, namespace: str, *, include_high: bool, page: int = 500
) -> tuple[list[okf_ev.ChunkRecord], list[okf_ev.DigestRecord], int, bool]:
    """Every live raw chunk (with its memory_chunk_sources links) and session
    digest of the namespace, through memory.export_evidence, how many the
    server held back as 'high', and whether the digests are all of them: the server
    serves the first `_DIGESTS` digests and pages no further."""
    chunks: list[okf_ev.ChunkRecord] = []
    held = 0
    cursor = ""
    while True:
        resp = await client.post(
            "memory.export_evidence",
            {
                "org": org,
                "namespace": namespace,
                "kind": "chunks",
                "limit": page,
                "cursor": cursor,
                "include_high": include_high,
            },
        )
        held += int(resp.get("held_high") or 0)
        for c in resp.get("chunks") or []:
            chunks.append(
                okf_ev.ChunkRecord(
                    session_id=str(c.get("session_id") or ""),
                    chunk_index=int(c.get("chunk_index") or 0),
                    content=str(c.get("content") or ""),
                    content_sha256=str(c.get("content_sha256") or ""),
                    agent=str(c.get("agent") or ""),
                    parent_memory_key=str(c.get("parent_memory_key") or ""),
                    memory_keys=[str(k) for k in (c.get("memory_keys") or [])],
                    line_start=int(c.get("line_start") or 0),
                    line_end=int(c.get("line_end") or 0),
                    created_at=str(c.get("created_at") or ""),
                    source_url=str(c.get("source_url") or ""),
                    source_class=okf_ev.class_named(c),
                )
            )
        cursor = str(resp.get("next_cursor") or "")
        if not resp.get("has_more") or not cursor:
            break
    resp = await client.post(
        "memory.export_evidence",
        {
            "org": org,
            "namespace": namespace,
            "kind": "digests",
            "limit": _DIGESTS,
            "include_high": include_high,
        },
    )
    held += int(resp.get("held_high") or 0)
    digests = [
        okf_ev.DigestRecord(
            session_id=str(d.get("session_id") or ""),
            summary_text=str(d.get("summary_text") or ""),
            agent=str(d.get("agent") or "-"),
            user_id=str(d.get("user_id") or "-"),
            key_facts=[str(k) for k in (d.get("key_facts") or [])],
            derived_from=[str(k) for k in (d.get("derived_from") or [])],
            valid_at=str(d.get("valid_at") or ""),
            created_at=str(d.get("created_at") or ""),
            source_class=okf_ev.class_named(d),
        )
        for d in (resp.get("digests") or [])
    ]
    return chunks, digests, held, not resp.get("has_more")


class _OwnNotListed(RuntimeError):
    """An answer to a read of the caller's own links that does not say it lists them."""


async def _fetch_edges(
    client: _Client, org: str, namespace: str, *, own: bool = False, page: int = 2000
) -> tuple[list[dict[str, Any]], str]:
    """Every live typed edge of the namespace, paged by edge
    `(from_key, to_key, relation)` through memory.export_evidence kind=edges, and why the
    edges are not known to be every one ('' when they are): a page the server answered in
    part, or a listing that ended before its last page. With `own`, the edges the caller
    holds a live row of, each with that row's explanation. A server that does not know
    `own` lists every author's edges and names the field in `ignored_args`; only an answer
    that says `own` is taken as the caller's, and any other raises `_OwnNotListed`."""
    edges: list[dict[str, Any]] = []
    cursor, why = "", ""
    body = {"org": org, "namespace": namespace, "kind": "edges", "limit": page}
    if own:
        body["own"] = True
    while True:
        resp = await client.post("memory.export_evidence", {**body, "cursor": cursor})
        if own and resp.get("own") is not True:
            raise _OwnNotListed("memory.export_evidence → the answer does not say `own`")
        if resp.get("degraded"):
            why = why or "the server answered a page of typed links in part"
        edges.extend(dict(e) for e in (resp.get("edges") or []))
        cursor = str(resp.get("next_cursor") or "")
        if not resp.get("has_more"):
            return edges, why
        if not cursor:
            return edges, why or "the listing of typed links ended before its last page"


def _server_build(server_url: str) -> str:
    """The exporting server's `build_commit` from /v1/health, '' when unreachable;
    the generation pointer records which build rendered."""
    try:
        import httpx

        r = httpx.get(f"{server_url.rstrip('/')}/v1/health", timeout=5.0)
        data = r.json() if r.status_code == 200 else {}
        return str(data.get("build_commit") or "") if isinstance(data, dict) else ""
    except Exception:  # noqa: BLE001 — the pointer is informational
        return ""


def _plan_export(
    entries: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    chunks: list[okf_ev.ChunkRecord],
    digests: list[okf_ev.DigestRecord],
    *,
    namespace: str,
    title: str | None,
    include_high: bool,
    server_url: str = "",
    complete: bool,
    links_complete: bool,
) -> tuple[dict[str, str], list[str], int]:
    """The bundle's files, its orphan concepts, and how many `high` rows stayed
    home. Digests link to the concepts they compressed."""
    kept = [e for e in entries if okf.is_exportable(e, include_high=include_high)]
    files = okf.plan_bundle(
        kept,
        namespace=namespace,
        exported_at=datetime.now(UTC),
        title=title,
        edges=edges,
        build_commit=_server_build(server_url),
        complete=complete,
        links_complete=links_complete,
    )
    orphans = okf.bundle_orphans(files)  # concepts only: evidence files are not concepts
    if chunks or digests:
        paths = okf.concept_paths_by_key(okf.plan_concepts(kept, edges))
        files.update(okf_ev.plan_files(chunks, digests, paths))
        files["log.md"] = files.get("log.md", "") + (
            f"* **Evidence**: {len(chunks)} raw chunks (`evidence/`) and {len(digests)} "
            f"session digests (`digests/`) travel with the concepts; the importing server "
            f"re-embeds them.\n"
        )
    return files, orphans, len(entries) - len(kept)


def _frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """A file's frontmatter mapping and body; {} when it has none."""
    fm_text, body, has_fm = okf.split_frontmatter(text)
    try:
        fm = yaml.safe_load(fm_text) if has_fm else None
    except Exception:  # noqa: BLE001 — a file Loom cannot parse is not one it wrote
        return {}, body
    return (fm if isinstance(fm, dict) else {}), body


def _export_shaped(rel: str) -> bool:
    """A path an export writes: `<type>/<name>.md`, `digests/<session>.md` or
    `evidence/<session>/<n>.md`. A file deeper down, such as an older export in a
    subfolder, is never one this export wrote."""
    parts = rel.split("/")
    return len(parts) == (3 if parts[0] == okf_ev.EVIDENCE_DIR else 2)


def _written_kind(rel: str, text: str, namespace: str) -> str:
    """What an export of `namespace` wrote at the export-shaped `rel`, read from its
    frontmatter: `concept`, `chunk`, `digest`, or "" for a file it did not write. A concept
    names the namespace, sits in its type's directory and its body is still the one an
    export wrote (`okf_lint.written_by_export`), so a file whose body a person writes or
    edits, even in a copy of an exported one, stays."""
    fm, body = _frontmatter(text)
    raw = fm.get("loom")
    loom: dict[str, Any] = raw if isinstance(raw, dict) else {}
    if okf_ev.is_evidence_path(rel):
        return str(loom.get("kind") or "")
    ours = (
        okf.is_concept_path(rel)
        and loom.get("memory_key")
        and loom.get("namespace") == namespace
        and rel.split("/")[0] == okf.type_directory(str(loom.get("memory_type") or ""))
        and okf_lint.written_by_export(fm, body, loom)
    )
    return "concept" if ours else ""


def _stale_files(
    out_dir: Path, files: dict[str, str], *, namespace: str, kinds: Collection[str]
) -> list[str]:
    """The files under `out_dir` an earlier export of `namespace` wrote that this one does
    not, of `kinds` (`concept`, `chunk`, `digest`), with the index of each type directory
    they leave holding nothing else. Left there, a deleted row's file would break the corpus
    digest (so `--prune` refuses) and an import would write the row again."""
    bundle = okf_lint.read_bundle(out_dir)
    stale = [
        rel
        for rel, text in bundle.items()
        if rel not in files and _export_shaped(rel) and _written_kind(rel, text, namespace) in kinds
    ]
    gone = set(stale)
    for d in {rel.split("/")[0] for rel in stale if not okf_ev.is_evidence_path(rel)}:
        left = [
            c
            for c in (out_dir / d).iterdir()
            if c.name != "index.md" and not c.name.startswith(".") and f"{d}/{c.name}" not in gone
        ]
        if f"{d}/index.md" in bundle and f"{d}/index.md" not in files and not left:
            stale.append(f"{d}/index.md")
    return sorted(stale)


def _removable(
    out_dir: Path,
    files: dict[str, str],
    *,
    namespace: str,
    evidence: bool,
    complete: bool,
    all_digests: bool,
) -> list[str]:
    """What an export removes. Only one that read every row knows a missing file's row
    has left, and it removes only the kinds of file it read whole."""
    if not complete:
        return []
    kinds = {"concept"}
    if evidence:
        kinds |= {"chunk", "digest"} if all_digests else {"chunk"}
    return _stale_files(out_dir, files, namespace=namespace, kinds=kinds)


def _write_bundle(
    out_dir: Path, files: dict[str, str], stale: Sequence[str] = ()
) -> tuple[int, int]:
    # Removed first: on a case-insensitive file system a stale name can be a planned one.
    for rel in stale:
        (out_dir / rel).unlink(missing_ok=True)
    created = updated = 0
    for rel, text in files.items():
        p = out_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists():
            if p.read_text(encoding="utf-8") == text:
                continue
            updated += 1
        else:
            created += 1
        p.write_text(text, encoding="utf-8")
    emptied = {d for rel in stale for d in (out_dir / rel).parents if out_dir in d.parents}
    for d in sorted(emptied, key=lambda d: len(d.parts), reverse=True):
        if not any(d.iterdir()):
            d.rmdir()
    return created, updated


def _import_wrote(row: dict[str, Any]) -> bool:
    """Whether an import wrote the row, which makes it a copy: its `source_trace` is an
    import's by the server's own test (`provenance.is_okf_trace`), which reads the mark
    behind a set-aside prefix and before a move marker, so a copy that was set aside or
    moved is still a copy, whether the read served its trace with them or without.
    `--prune` withdraws no row without it, `_home` tells a copy from a concept coming
    home by it, and `loom export --own` leaves the same rows out. Neither the class nor
    the agent says it: a curated document's row is `imported` too, a copy can declare
    `derived`, and an import without `--agent` writes under each row's own agent."""
    return is_okf_trace(row.get("source_trace"))


def _source_row(agent: Any, user_id: Any, session_id: Any, memory_key: str) -> Row:
    """The row a session digest of this agent, user and session was built from at
    `memory_key`, and a listed row's own identity, in one spelling."""
    return (
        str(agent or SENTINEL),
        str(user_id or SENTINEL),
        str(session_id or SENTINEL),
        memory_key,
    )


@dataclass
class _Planned:
    """What a bundle is planned from: the rows, the raw chunks, the session digests and
    the typed links."""

    entries: list[dict[str, Any]]
    chunks: list[okf_ev.ChunkRecord]
    digests: list[okf_ev.DigestRecord]
    edges: list[dict[str, Any]]


def _not_imported(read: _Planned) -> tuple[_Planned, Counter[str]]:
    """What `loom export --own` plans the bundle from, and how many `rows`, `chunks`,
    `digests` and `links` it left out. A row stays home when an import wrote it. A raw
    chunk stays home when an import wrote it (its `source_url` carries the mark, or is the
    `okf-import` source some imported chunks carry, which memory.export_evidence names
    `imported`) or when memory.set derived it from a row's value (a `memory.set:`
    session): the target derives those again as it writes the row, for a copy's value as
    for any other. A session digest repeats the rows it was built from, those under its
    own agent, user and session at the keys of `derived_from`, so it travels only when
    each of them is a row this Loom wrote; one that names no row stays home. A typed link
    stays home when its explanation starts with the mark an import writes.
    memory.export_evidence serves an edge with the explanation of its newest live row, and
    an import links only an edge that is not live, so a link that also holds a later row of
    this Loom's travels."""
    entries, chunks, digests, edges = read.entries, read.chunks, read.digests, read.edges
    rows = [e for e in entries if not _import_wrote(e)]
    wrote = {
        _source_row(e.get("agent"), e.get("user_id"), e.get("session_id"), e["memory_key"])
        for e in rows
    }
    kept_chunks = [
        c
        for c in chunks
        if not c.source_url.startswith(OKF_TRACE_PREFIX)
        and c.source_url != OKF_IMPORT_SOURCE
        and not c.session_id.startswith(SESSION_PREFIX)
    ]
    kept_digests = [
        d
        for d in digests
        if d.derived_from
        and all(_source_row(d.agent, d.user_id, d.session_id, k) in wrote for k in d.derived_from)
    ]
    kept_edges = [
        e for e in edges if not str(e.get("explanation") or "").startswith(okf.IMPORT_LINK_MARK)
    ]
    left_out = Counter(
        rows=len(entries) - len(rows),
        chunks=len(chunks) - len(kept_chunks),
        digests=len(digests) - len(kept_digests),
        links=len(edges) - len(kept_edges),
    )
    return _Planned(rows, kept_chunks, kept_digests, kept_edges), left_out


def _travelling(
    args: argparse.Namespace, read: _Planned, unreadable: list[str]
) -> tuple[_Planned, int, Counter[str]]:
    """What a bundle is planned from, of what the export read; how many raw chunks and
    session digests this export held home as high; and what `--own` left out
    (`_not_imported`)."""
    held: set[str] = set()
    if not args.include_high:
        # The rows this export held home, which the server's rule may not cover (a level
        # it does not know, or a server that holds nothing back). Every row counts, a copy
        # too: a key held home holds its evidence home, whoever wrote the row.
        held = {e["memory_key"] for e in read.entries if not okf.is_exportable(e)}
        held.update(unreadable)  # left out, so their evidence is too
    plan, left_out = read, Counter[str]()
    if args.own:
        plan, left_out = _not_imported(read)
    held_here = 0
    if not args.include_high:
        chunks, digests, held_here = okf_ev.without_high(plan.chunks, plan.digests, held)
        plan = _Planned(plan.entries, chunks, digests, plan.edges)
    return plan, held_here, left_out


def _copies_note(args: argparse.Namespace, left_out: Counter[str]) -> str:
    """What an export's summary line ends with under `--own`, '' without it: how many rows
    it read and left out as copies, none included, so the line shows that the filter ran."""
    return f", {left_out['rows']} rows left out as copies (--own)" if args.own else ""


def _left_home_note(left_out: Counter[str]) -> str:
    """The line an export prints for the evidence and the links `--own` left out, '' for
    none."""
    parts = (
        (left_out["chunks"], "raw chunk(s) an import wrote or memory.set derived from a value"),
        (left_out["digests"], "session digest(s) not built from this Loom's own rows alone"),
        (left_out["links"], "typed link(s) an import wrote"),
    )
    said = [f"{count} {what}" for count, what in parts if count]
    return f"  --own left out {', '.join(said)}" if said else ""


async def _export_namespace(
    args: argparse.Namespace, token: str, org: str, namespace: str, out_dir: Path
) -> int:
    """`loom export` of one namespace into `out_dir`."""
    chunks: list[okf_ev.ChunkRecord] = []
    digests: list[okf_ev.DigestRecord] = []
    edges: list[dict[str, Any]] = []
    links_why = ""
    held_evidence = 0
    all_digests = True
    async with _Client(args, token) as client:
        entries, unreadable, why, capped = await _fetch_namespace(
            client,
            org,
            namespace,
            include_tombstoned=bool(args.include_tombstoned),
            include_high=bool(args.include_high),
            limit=args.limit,
        )
        if not args.no_evidence:
            chunks, digests, held_evidence, all_digests = await _fetch_evidence(
                client, org, namespace, include_high=bool(args.include_high)
            )
        if not args.no_links:
            edges, links_why = await _fetch_edges(client, org, namespace)
    # The listing and its comparison with memory.keys ran over every row, so `--own`
    # leaves the completeness of the bundle as it is: only what is planned narrows.
    plan, held_here, left_out = _travelling(
        args, _Planned(entries, chunks, digests, edges), unreadable
    )
    entries, chunks, digests = plan.entries, plan.chunks, plan.digests
    held_evidence += held_here
    # A bundle that keeps deleted rows says nothing about which keys left the source.
    complete = not why and not capped and not args.include_tombstoned
    files, orphans, skipped_high = _plan_export(
        entries,
        plan.edges,
        chunks,
        digests,
        namespace=namespace,
        title=args.title,
        include_high=bool(args.include_high),
        server_url=args.server_url,
        complete=complete,
        # Only a bundle marked complete carries it: plan_bundle writes it in no other.
        links_complete=not args.no_links and not links_why,
    )
    stale = _removable(
        out_dir,
        files,
        namespace=namespace,
        evidence=not args.no_evidence,
        complete=complete,
        all_digests=all_digests,
    )
    n_concepts = len(entries) - skipped_high
    evidence_note = (
        f", {len(chunks)} raw chunks, {len(digests)} session digests"
        if not args.no_evidence
        else ""
    )
    edge_note = "" if args.no_links else f", {len(edges)} typed edges read"
    if args.dry_run:
        print(
            f"would write {len(files)} files ({n_concepts} concepts{evidence_note}"
            f"{edge_note}) to {out_dir}{_copies_note(args, left_out)}"
        )
        for rel in sorted(files):
            print(f"  {rel}")
        for rel in stale:
            print(f"  remove {rel}")
    else:
        created, updated = _write_bundle(out_dir, files, stale)
        print(
            f"wrote {n_concepts} concepts{evidence_note}{edge_note} to {out_dir} "
            f"({created} new files, {updated} changed, "
            f"{len(files) - created - updated} unchanged, {len(stale)} removed)"
            f"{_copies_note(args, left_out)}"
        )
    if left_home := _left_home_note(left_out):
        print(left_home)
    if not all_digests:
        print(
            f"  only the first {_DIGESTS} session digests were read: no session digest "
            f"file {'would be' if args.dry_run else 'was'} removed, and those of later "
            "sessions stay as an earlier export wrote them"
        )
    if skipped_high:
        print(
            f"  {skipped_high} row(s) with sensitivity=high, or no known sensitivity, "
            f"stayed in the database (--include-high exports them)"
        )
    if held_evidence:
        print(
            f"  {held_evidence} raw chunk(s) or session digest(s) stayed in the database: "
            "linked to a row kept home, or holding a high shape "
            "(--include-high exports them)"
        )
    if unreadable:
        print(
            f"  {len(unreadable)} row(s) left out: bulk_get did not answer them (deleted "
            "since the list, a high row past its retention window, or a deleted row whose "
            "full value the list does not carry): "
            + ", ".join(unreadable[:5])
            + (" …" if len(unreadable) > 5 else "")
        )
    unmarked = _unmarked_note(args, capped=capped, why=why, links_why=links_why)
    if unmarked:
        print(unmarked)
    if orphans:
        print(
            f"  {len(orphans)} concept(s) carry no edge and share no entity with any "
            f"other (`loom lint` lists them as orphans): "
            + ", ".join(orphans[:5])
            + (" …" if len(orphans) > 5 else "")
        )
    if args.namespace and not args.dry_run:  # an export of every namespace prints one
        print("  check with:", printed_command(["loom", "lint", str(out_dir)]))
    return 0


def _unmarked_note(args: argparse.Namespace, *, capped: bool, why: str, links_why: str) -> str:
    """The line an export prints about a marker it left off the root index, '' for none:
    `loom.complete`, or, on a bundle marked complete, `loom.links_complete` when its typed
    links were not read whole. `--no-links` leaves that one off without a line: the caller
    chose it."""
    if args.include_tombstoned:
        return "  not marked complete: --include-tombstoned keeps deleted rows, so it never prunes"
    if capped:
        return f"  not marked complete: it stopped at --limit {args.limit}"
    if why:
        return f"  not marked complete: {why}; an import with --prune writes it and skips the prune"
    if links_why:
        return (
            f"  typed links not marked complete: {links_why}; an import with --prune "
            "retracts no link"
        )
    return ""


async def _memory_namespaces(args: argparse.Namespace, token: str, org: str) -> list[str]:
    """The memory namespaces the caller reads (without a token, a single-user server's),
    in name order: the org's every one for an org admin (namespace.list), else the
    caller's own (namespace.list_mine)."""
    names: set[str] = set()
    async with _Client(args, token) as client:
        try:
            cursor = None
            while True:
                page = await client.post(
                    "namespace.list", {"org": org, "limit": 2000, "cursor": cursor}
                )
                _refuse_partial("namespace.list", page)
                names |= {r["namespace"] for r in page.get("rows") or [] if _memory_kind(r)}
                cursor = page.get("next_cursor")
                if not cursor:
                    return sorted(names)
        except _OpRefused as e:
            # namespace.list is the org admin's: a member's token gets the role refusal, a
            # token scoped per namespace IDENTITY_INCOMPLETE. Any other refusal would narrow
            # an org admin's export without a word.
            if e.code not in ("AUTH_INSUFFICIENT", "IDENTITY_INCOMPLETE"):
                raise
            mine = await client.post("namespace.list_mine", {"org": org})
            _refuse_partial("namespace.list_mine", mine)
            claims = jwt_claims(token)
            # As the server's asks_token_role: such a token's role is asked on every row.
            every_row = bool(claims.get("ns_roles") or claims.get("creator"))
            return sorted(
                r["namespace"]
                for r in mine.get("rows") or []
                if r.get("status", "active") == "active"
                and _memory_kind(r)
                and not _unreadable(r, every_row, bool(mine.get("token_roles_read")))
            )


# The listing notes that mean namespaces were left out: a restricted one whose gate was
# not read, a token's inherited ones. Other notes (owners, metadata) do not narrow it.
_NARROWED = ("restricted_unread", "restricted_unverified", "inherited_rows_unread")


def _refuse_partial(op: str, page: dict[str, Any]) -> None:
    """Stops an export of every namespace whose listing left some out."""
    notes = [str(n) for n in page.get("degraded") or [] if any(k in str(n) for k in _NARROWED)]
    if notes:
        raise RuntimeError(f"{op} may leave out namespaces: {', '.join(notes)}")


def _memory_kind(row: dict[str, Any]) -> bool:
    return str(row.get("kind") or "memory") == "memory"


def _unreadable(row: dict[str, Any], every_row: bool, roles_read: bool) -> bool:
    """A namespace.list_mine row the token holds no role on: one whose `token_role` the
    answer asked (every row for a token scoped per namespace or delegated, a `jwt` row for
    any) and found none."""
    asked = every_row or row.get("role") == "jwt"
    return roles_read and asked and row.get("token_role") is None


@run_notes()
def _cmd_export_okf(args: argparse.Namespace) -> int:
    if args.title and not args.namespace:
        print(
            "--title needs --namespace: each namespace's index is titled with its name",
            file=sys.stderr,
        )
        return 2
    if args.own and args.include_tombstoned:
        print(
            "--own does not go with --include-tombstoned: a deleted row carries the trace "
            "of its removal, so nothing says whether an import wrote it",
            file=sys.stderr,
        )
        return 2
    out_dir = Path(args.out)
    if args.namespace and not _bundle_root(out_dir) and _namespace_folders(out_dir):
        print(
            f"{out_dir} holds a folder per namespace: export {args.namespace} into "
            f"{out_dir / args.namespace}",
            file=sys.stderr,
        )
        return 2
    if not args.namespace and _bundle_root(out_dir):
        print(
            f"{out_dir} holds one namespace's export (its index.md): export every namespace "
            "into an empty folder, or pass --namespace",
            file=sys.stderr,
        )
        return 2
    token = _resolve_token(args)
    org = _resolve_org(args, token)
    if args.namespace:
        try:
            return asyncio.run(_export_namespace(args, token, org, args.namespace, out_dir))
        except RuntimeError as e:
            print(f"could not export {args.namespace}: {e}", file=sys.stderr)
            return 1
    # Every memory namespace, each into a folder of its name, which `loom import` reads back.
    try:
        names = asyncio.run(_memory_namespaces(args, token, org))
    except RuntimeError as e:
        print(f"could not list the namespaces to export: {e}", file=sys.stderr)
        return 1
    rc, exported = 0, 0
    for namespace in names:
        print(f"{namespace}:")
        if not fits_rule(namespace):
            # Some such names (`a/b`, `..`, `Team` beside `team`) are no folder the import
            # of the folder reads back, or one every file system keeps apart.
            print(
                f"  ✗ {namespace}: not of the naming rule, so not exported with the others; "
                "export it with --namespace and --out of a folder of its own, and import "
                "that folder with --namespace",
                file=sys.stderr,
            )
            rc = 1
            continue
        try:
            done = asyncio.run(_export_namespace(args, token, org, namespace, out_dir / namespace))
        except RuntimeError as e:
            print(f"  ✗ {namespace}: {e}", file=sys.stderr)
            done = 1
        rc = max(rc, done)
        exported += done == 0
    if not names or not token:
        # Unlisted without a token: rows written before their namespace was registered, and,
        # on a server with another identity provider, a namespace written only without a
        # token, since such a write registers nothing.
        alone = printed_command(["--namespace", "NS", "--out", str(out_dir / "NS")])
        print(
            (
                "no memory namespace is listed for this caller: nothing exported; "
                if not names
                else ""
            )
            + "a namespace it reads that is not listed (under a `*` claim, or one no write has "
            f"registered) exports with {alone}"
        )
    if exported and not args.dry_run:
        print("check with:", printed_command(["loom", "lint", str(out_dir)]))
    return rc


# ------------------------------------------------------------------
# import
# ------------------------------------------------------------------


def _walk_bundle(files: dict[str, str]) -> list[okf.Concept]:
    """The concepts among a bundle's files, as `okf_lint.read_bundle` read them."""
    concepts: list[okf.Concept] = []
    for rel in sorted(files):
        parts = rel.split("/")
        if any(part.startswith(".") or part == "node_modules" for part in parts):
            continue
        if parts[-1] in okf.RESERVED_FILES:
            continue
        if okf_ev.is_evidence_path(rel):
            continue  # raw chunks and digests: `_walk_evidence`, not concepts
        c = okf.parse_concept(rel, files[rel])
        if not c.type:
            print(f"  skip {rel}: no `type` in frontmatter (not an OKF concept)", file=sys.stderr)
            continue
        concepts.append(c)
    return concepts


def _walk_evidence(root: Path) -> tuple[list[okf_ev.ChunkRecord], list[okf_ev.DigestRecord]]:
    files: dict[str, str] = {}
    for d in okf_ev.EVIDENCE_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.md")):
            if p.name in okf.RESERVED_FILES:
                continue
            files[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8")
    return okf_ev.parse_files(files)


def _session_batches(chunks: list[okf_ev.ChunkRecord]) -> list[list[okf_ev.ChunkRecord]]:
    """The chunks in calls of at most `okf_ev.IMPORT_MAX_ITEMS`, each session's chunks
    whole and in `chunk_index` order. The server finds a key cut at a chunk boundary
    only when both chunks arrive in one call, so only a session longer than the cap is
    split."""
    sessions: dict[str, list[okf_ev.ChunkRecord]] = {}
    for c in chunks:
        sessions.setdefault(c.session_id, []).append(c)
    batches: list[list[okf_ev.ChunkRecord]] = []
    current: list[okf_ev.ChunkRecord] = []
    for session in sessions.values():
        session.sort(key=lambda c: c.chunk_index)
        if current and len(current) + len(session) > okf_ev.IMPORT_MAX_ITEMS:
            batches.append(current)
            current = []
        while len(session) > okf_ev.IMPORT_MAX_ITEMS:
            batches.append(session[: okf_ev.IMPORT_MAX_ITEMS])
            session = session[okf_ev.IMPORT_MAX_ITEMS :]
        current += session
    if current:
        batches.append(current)
    return batches


def _stored_under(d: okf_ev.DigestRecord, args: argparse.Namespace) -> tuple[str, str, str]:
    """The (agent, user_id, session_id) the target stores a digest of this import under,
    as memory.import_evidence builds it: the agent of the call, the user the import names
    or else the digest's own, and the digest's session. The agent is `--agent`, or else
    the one the digest's file names, `-` included, and `_NO_AGENT` for a file that names
    none: the agent an import with no `--agent` writes a concept under. The target
    refuses the op to a token pinned to a user (`read_scope.honours_read_scope`), so the
    pin never sets the user."""
    agent = args.agent or d.agent or _NO_AGENT
    return agent, named(args.user_id) or d.user_id or SENTINEL, d.session_id


def _split_digests(
    digests: list[okf_ev.DigestRecord],
    args: argparse.Namespace,
    live: dict[Row, dict[str, Any]],
    keep: set[Row],
) -> tuple[list[okf_ev.DigestRecord], list[okf_ev.DigestRecord]]:
    """The digests the import sends, then those it does not. A digest travels with its
    rows, into a session the target did not write in: it is sent when it names a row,
    the bundle plans every row it names (`keep`) under the identity the target would
    store it under (`_stored_under`), and the target holds no live row no import wrote
    there (`live`). The target stores a digest only beside its rows: one that names
    none, or whose rows this import does not write there, would be embedded and then
    skipped, or checked against rows the import does not manage. A session the target
    wrote in has the target's own digest, built from its own writes, and the bundle's
    is never newer than that one."""
    own = {row[:3] for row, held in live.items() if _home(held)}
    sent: list[okf_ev.DigestRecord] = []
    not_sent: list[okf_ev.DigestRecord] = []
    for d in digests:
        identity = _stored_under(d, args)
        keys = d.derived_from
        planned = bool(keys) and all((*identity, key) in keep for key in keys)
        (sent if planned and identity not in own else not_sent).append(d)
    return sent, not_sent


def _digest_calls(
    digests: list[okf_ev.DigestRecord], args: argparse.Namespace
) -> list[tuple[str, list[okf_ev.DigestRecord]]]:
    """The digests in calls of at most `okf_ev.IMPORT_MAX_ITEMS`, each with the agent it
    is sent under (`_stored_under`), in the order of the agents' names. The target stores
    a digest under the agent of its call and looks there for the rows the digest repeats,
    and an import that names no agent writes each row under its writer's."""
    by_agent: dict[str, list[okf_ev.DigestRecord]] = {}
    for d in digests:
        by_agent.setdefault(_stored_under(d, args)[0], []).append(d)
    return [
        (name, by_agent[name][i : i + okf_ev.IMPORT_MAX_ITEMS])
        for name in sorted(by_agent)
        for i in range(0, len(by_agent[name]), okf_ev.IMPORT_MAX_ITEMS)
    ]


def _files_by_id(items: Iterable[tuple[str, str]]) -> dict[str, list[str]]:
    """The bundle files of a call's items, by the id the target names an item with: the
    id names a session, and for a chunk an index, so two files can hold one."""
    held: dict[str, list[str]] = {}
    for item, file in items:
        held.setdefault(item, []).append(file)
    return held


async def _import_evidence(
    client: _Client,
    org: str,
    args: argparse.Namespace,
    chunks: list[okf_ev.ChunkRecord],
    digests: list[okf_ev.DigestRecord],
) -> dict[str, int]:
    """memory.import_evidence in batches; the server re-embeds. Raw chunks go under
    `--agent` or `_NO_AGENT`, session digests under the agent `_digest_calls` gives each.
    Of the `skipped`, `forgotten` counts the chunks and digests the target left out for a
    text deleted there: a decision of the target, not a failure. Each is printed with its
    file, as a concept the target refuses for a deleted text is; where the target left out
    fewer items than the files of the call that hold their id, the line names those
    files."""
    totals = {
        "chunks_written": 0,
        "links_written": 0,
        "digests_written": 0,
        "edited": 0,
        "skipped": 0,
        "forgotten": 0,
        "failed": 0,
    }

    def _chunk(c: okf_ev.ChunkRecord) -> dict[str, Any]:
        return {
            "session_id": c.session_id,
            "chunk_index": c.chunk_index,
            "content": c.content,
            "content_sha256": c.content_sha256,
            "agent": c.agent,
            "parent_memory_key": c.parent_memory_key,
            "memory_keys": c.memory_keys,
            "line_start": c.line_start,
            "line_end": c.line_end,
            "created_at": c.created_at,
            # Not the file's `source_url`: the copy would read as a chunk this Loom wrote.
            "source_url": f"{OKF_TRACE_PREFIX}{c.file}",
        }

    def _digest(d: okf_ev.DigestRecord) -> dict[str, Any]:
        return {
            "session_id": d.session_id,
            "summary_text": d.summary_text,
            "agent": d.agent or SENTINEL,
            "user_id": d.user_id,
            "key_facts": d.key_facts,
            "derived_from": d.derived_from,
            "valid_at": d.valid_at,
            "created_at": d.created_at,
        }

    payload_base = {
        "org": org,
        "namespace": args.namespace,
        "agent": args.agent or _NO_AGENT,
        "user_id": args.user_id or SENTINEL,
    }
    # Each call with the files of its items (`_files_by_id`).
    calls: list[tuple[dict[str, Any], dict[str, list[str]]]] = []
    for group in _session_batches(chunks):
        files = _files_by_id((f"{c.session_id}:{c.chunk_index}", c.file) for c in group)
        calls.append(({**payload_base, "chunks": [_chunk(c) for c in group]}, files))
    for agent, digest_group in _digest_calls(digests, args):
        files = _files_by_id((d.session_id, d.file) for d in digest_group)
        items = [_digest(d) for d in digest_group]
        calls.append(({**payload_base, "agent": agent, "digests": items}, files))
    for body, files in calls:
        try:
            res = await client.post("memory.import_evidence", body)
        except RuntimeError as e:
            totals["failed"] += len(body.get("chunks") or []) + len(body.get("digests") or [])
            print(f"  ✗ import_evidence batch: {e}", file=sys.stderr)
            continue
        for k in ("chunks_written", "links_written", "digests_written", "skipped"):
            totals[k] += int(res.get(k) or 0)
        totals["edited"] += len(res.get("edited") or [])
        # A call carries chunks or digests, so its answer names ids of one kind.
        forgotten = [*(res.get("forgotten_chunks") or []), *(res.get("forgotten_digests") or [])]
        for item, times in Counter(forgotten).items():
            totals["forgotten"] += times
            held = files.get(item) or [item]
            # The answer names an id, not a file: one line a file when every file of the
            # call that holds the id is left out, else one a left-out item naming them all.
            names = held if times >= len(held) else [f"one of {', '.join(held)}"] * times
            for name in names:
                print(f"  skipped {name}: refused by a previous deletion")
    return totals


def _evidence_line(ev: dict[str, int], chunks: int, digests: int, not_sent: int) -> str:
    """What an import prints for the evidence of a bundle that holds `chunks` raw chunks
    and `digests` session digests, `not_sent` of which the import did not send
    (`_split_digests`): those written, then each count that is not zero. The skipped are
    the items the target skipped, and one it left out for a text deleted there is named
    apart from them."""
    counts = (
        (ev["edited"], "chunk(s) edited since export"),
        (not_sent, "digest(s) not sent"),
        (ev["skipped"] - ev["forgotten"], "skipped"),
        (ev["forgotten"], "refused by a previous deletion"),
        (ev["failed"], "FAILED"),
    )
    return (
        f"  evidence: {ev['chunks_written']}/{chunks} raw chunks "
        f"({ev['links_written']} links), {ev['digests_written']}/{digests} "
        "session digests re-embedded by the server"
        + "".join(f", {count} {what}" for count, what in counts if count)
    )


async def _send_evidence(
    client: _Client,
    org: str,
    args: argparse.Namespace,
    chunks: list[okf_ev.ChunkRecord],
    sent: list[okf_ev.DigestRecord],
    not_sent: int,
) -> int:
    """Import a bundle's raw chunks and the digests the import sends (`_split_digests`),
    print the evidence line and return how many items failed. The line counts the
    bundle's digests, the `not_sent` ones included, and names those apart."""
    ev = await _import_evidence(client, org, args, chunks, sent)
    print(_evidence_line(ev, len(chunks), len(sent) + not_sent, not_sent))
    return ev["failed"]


def _lint_before_import(root: Path, args: argparse.Namespace) -> int | None:
    """A bundle is linted before it is written. A critical
    finding refuses the import (exit 2) unless `--force-import`; warnings are
    printed and the import proceeds. `--no-lint` skips the gate."""
    if getattr(args, "no_lint", False):
        return None
    rep = okf_lint.lint_bundle(root)
    if rep.criticals or rep.warnings:
        print(rep.render(), file=sys.stderr)
    if rep.criticals and not getattr(args, "force_import", False):
        print(
            f"refusing to import: {len(rep.criticals)} critical lint finding(s); "
            "fix the bundle or pass --force-import",
            file=sys.stderr,
        )
        return 2
    return None


def _concept_payload(c: okf.Concept, org: str, args: argparse.Namespace) -> dict[str, Any]:
    """The memory.set body for one concept, identity included."""
    # A blank org (no token) is the one the server fills: unknown here, not a name.
    payload = okf.concept_to_memory(c, target_org=org or None, target_namespace=args.namespace)
    # memory.set detects no file beside a list it is sent, so one that only the edited body
    # names is added here.
    if payload.get("files") and okf_lint.edited_since_export({"title": c.title}, c.body, c.loom):
        payload["files"] = normalize_files(
            [*payload["files"], *detect_value_files(payload["value"])]
        )
    bundle_actor = okf.human_verified_actor(c)
    if bundle_actor:
        payload["tags"] = [*payload["tags"], f"okf:verified_by:{bundle_actor}"]
    if args.agent:
        agent, user_id = args.agent, args.user_id or SENTINEL
        session_id = (okf.concept_session_id(c) if args.keep_sessions else "") or (
            args.session_id or SENTINEL
        )
    else:  # each row comes back under the identity it was exported with
        agent = str(c.loom.get("agent") or _NO_AGENT)
        user_id = str(c.loom.get("user_id") or SENTINEL)
        session_id = okf.concept_session_id(c) or SENTINEL
    payload.update(
        {
            "org": org,
            "namespace": args.namespace,
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
            # The path inside the bundle, not where the bundle sits on disk: a run that
            # exports to a new directory must not look like a change to every row.
            "source_trace": f"{OKF_TRACE_PREFIX}{c.path}",
        }
    )
    return payload


def _row_of(payload: dict[str, Any]) -> Row:
    """The target row a memory.set payload writes."""
    return (payload["agent"], payload["user_id"], payload["session_id"], payload["memory_key"])


async def _live_rows(
    client: _Client, org: str, args: argparse.Namespace, planned: set[Row], *, with_files: bool
) -> tuple[dict[Row, dict[str, Any]], dict[Row, dict[str, Any]]]:
    """The live rows and pending proposals the import may write in the target namespace, by
    (agent, user_id, session_id, memory_key): under `--agent`, that agent's; without it,
    every writer's. A `planned` row also carries every field memory.set writes that a read
    returns, `files` only `with_files`; the rest only what the listing returns, which is all
    prune reads. With them, the `planned` rows the target holds as rejected, each with
    `_REJECTED_FIELDS` alone: no listing returns one and the read by key does. They are
    kept apart, so nothing reads one as a live row."""
    agent = args.agent or "*"
    user_id = (args.user_id or SENTINEL) if args.agent else "*"
    sessions = "*" if args.keep_sessions or not args.agent else (args.session_id or SENTINEL)
    rows: dict[Row, dict[str, Any]] = {}
    now = _now()
    offset = 0
    while True:
        page = await client.post(
            "memory.list",
            {
                "org": org,
                "namespace": args.namespace,
                "agent": agent,
                "user_id": user_id,
                "session_id": sessions,
                "limit": _PAGE,
                "offset": offset,
                "sort_by": "recency",
                # memory.set overwrites these rows too, so they count as live.
                "include_duplicates": True,
                "include_superseded": True,
                # A pending proposal is the row a write of its key lands on.
                "include_proposed": True,
                "fields": _LIVE_FIELDS,
            },
        )
        entries = page.get("entries") or []
        for r in entries:
            expires = _when(r.get("expires_at"))
            if isinstance(expires, datetime) and expires <= now:
                continue  # memory.get and search already hide it, so write it again
            # A scoped list leaves out the identity column it was scoped by; a stored ''
            # user is the '-' the plan writes.
            who = (
                r.get("agent") or agent,
                r.get("user_id") or args.user_id or SENTINEL,
            )
            rows[(*who, str(r.get("session_id") or SENTINEL), str(r["memory_key"]))] = r
        if not page.get("truncated") or not entries:
            break
        offset += len(entries)

    # A server that predates `files` answers 422 for it, so only a bundle that has files asks.
    fields = [*_BULK_FIELDS, "files"] if with_files else _BULK_FIELDS
    listed = rows.keys() & planned
    for row, g in (await _read_by_key(client, org, args.namespace, listed, fields)).items():
        rows[row].update({f: g.get(f) for f in fields})
    unlisted = planned - rows.keys()
    by_key = await _read_by_key(client, org, args.namespace, unlisted, _REJECTED_FIELDS)
    return rows, {row: g for row, g in by_key.items() if g.get("status") == "rejected"}


async def _read_by_key(
    client: _Client, org: str, namespace: str, rows: Collection[Row], fields: list[str]
) -> dict[Row, dict[str, Any]]:
    """`fields` of each of `rows` that memory.bulk_get answers with the row asked for: one
    call per `_BULK` keys of a writer."""
    by_writer: dict[tuple[str, str, str], list[str]] = {}
    for a, u, sid, key in sorted(rows):
        by_writer.setdefault((a, u, sid), []).append(key)
    read: dict[Row, dict[str, Any]] = {}
    for (a, u, sid), keys in by_writer.items():
        for i in range(0, len(keys), _BULK):
            got = await client.post(
                "memory.bulk_get",
                {
                    "org": org,
                    "namespace": namespace,
                    "agent": a,
                    "user_id": u,
                    "session_id": sid,
                    "memory_keys": keys[i : i + _BULK],
                    "fields": fields,
                },
            )
            for key, g in (got.get("results") or {}).items():
                if g.get("resolved_from"):
                    continue  # another row answered (the row asked for is gone): not its fields
                read[(a, u, sid, key)] = g
    return read


def _when(v: Any) -> datetime | str | None:
    """A bundle or wire timestamp as naive UTC whole seconds (the column's precision)."""
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v))
    except ValueError:
        return str(v)  # never equal to a parsed time, so the server sees and judges it
    return to_naive_utc(d).replace(microsecond=0)


def _one_per_row(
    concepts: list[okf.Concept], org: str, args: argparse.Namespace
) -> list[tuple[okf.Concept, dict[str, Any]]]:
    """The concepts with their payloads, one per target row. An export holds a key once
    per writer; under `--agent` every concept of a key lands on one row, and of those the
    most recently updated is written, so a run does not alternate between them."""
    newest: dict[Row, tuple[okf.Concept, dict[str, Any]]] = {}
    for c in concepts:
        p = _concept_payload(c, org, args)
        k = _row_of(p)
        if k not in newest or _updated_at(c) > _updated_at(newest[k][0]):
            newest[k] = (c, p)
    if len(newest) < len(concepts):
        print(
            f"  ! {len(concepts) - len(newest)} concept(s) share a key with a newer one "
            f"in the bundle; only the newest is written",
            file=sys.stderr,
        )
    return list(newest.values())


def _updated_at(c: okf.Concept) -> str:
    return str(c.loom.get("updated_at") or "")


def _exported_sha256(c: okf.Concept) -> str:
    """The stored value's hash an unedited concept file records, which the body may not
    carry exactly (outer whitespace, its own `# <title>` line); '' once the body changed."""
    recorded = str(c.loom.get("content_sha256") or "")
    if not recorded or okf_lint.edited_since_export({"title": c.title}, c.body, c.loom):
        return ""
    return recorded


def _home(row: dict[str, Any]) -> bool:
    """A row no import wrote (its trace is not `okf:`): the concept coming home. A trace the
    read did not return says nothing, so only a read one marks it."""
    return "source_trace" in row and not _import_wrote(row)


def _moved_on(row: dict[str, Any], c: okf.Concept) -> bool:
    """A row coming home that Loom changed after the file was exported: writing the file
    would undo that change. `memory.reject` and a decision's mark are writes that move
    `updated_at`, so a rejected row counts only when it also holds other content than the
    export recorded: it was edited, then rejected. A rejected proposal, whose rejection
    leaves `updated_at` as its last write set it, counts on the same two conditions."""
    exported, live = _when(c.loom.get("updated_at")), _when(row.get("updated_at"))
    later = (
        _home(row)
        and isinstance(exported, datetime)
        and isinstance(live, datetime)
        and live > exported
    )
    if not later or row.get("status") != "rejected":
        return later
    recorded = str(c.loom.get("content_sha256") or "")
    return bool(recorded) and str(row.get("content_sha256") or "") not in ("", recorded)


def _unchanged(payload: dict[str, Any], row: dict[str, Any], exported_sha256: str) -> bool:
    """True when the row, live or a pending proposal, holds the content and metadata
    memory.set would write. `content_sha256` covers the value only, so the metadata is
    compared too. The row's status is not compared: only `memory.proposal_decide` moves
    a fact out of its trial, so the import leaves a pending proposal that holds the
    concept as it is and sends a changed concept to it as a proposal (`_set_body`),
    whoever runs it. A row no import wrote (its trace is not `okf:`) is the concept coming
    home: the import's own marks, its trace, the class that trace implies and the `okf:`
    tags, are not compared, so an unedited round trip leaves the row as it was. A copy's
    trace is compared as its import stored it (`trace_body`), so a copy that was set aside
    or moved compares the same on a read that serves its trace with those marks as on one
    that serves it without."""
    home = _home(row)
    memory_type, sent = _as_stored(payload, row)
    tags = _without_owned_and_marks(sent, home)
    row_tags = _without_owned_and_marks(row.get("tags") or [], home)
    return (
        _holds_text_and_pin(payload, row, exported_sha256)
        and row.get("memory_type") == memory_type
        and (home or trace_body(row.get("source_trace")) == payload["source_trace"])
        and _comparable_tags(row_tags, tags) == set(tags)
        and math.isclose(float(row.get("confidence") or 0), payload["confidence"], abs_tol=1e-6)
        # A bundle without entities leaves them to the target's extractor.
        and (
            "entities" not in payload
            or (row.get("entities") or []) == canonical_entities(payload["entities"])
        )
        and _when(row.get("valid_at")) == _when(payload.get("valid_at"))
        and _when(row.get("valid_to")) == _when(payload.get("valid_to"))
        and _stored_class_matches(row, payload, home=home)
        # Without `files` the target keeps its own, detected from the text.
        and (
            "files" not in payload or _file_names(row.get("files")) == _file_names(payload["files"])
        )
        # memory.set stores the source as sent, and none for a concept that names none.
        and (row.get("source_resource_id") or "") == (payload.get("source_resource_id") or "")
    )


def _holds_text(payload: dict[str, Any], row: dict[str, Any], exported_sha256: str) -> bool:
    """Whether the row holds the concept's text, as the file reads or as it was exported."""
    texts = {sha256_value(payload["value"]), exported_sha256} - {""}
    return row.get("content_sha256") in texts


def _holds_text_and_pin(payload: dict[str, Any], row: dict[str, Any], exported_sha256: str) -> bool:
    """Whether the row holds the concept's text and its pin. An import never takes a pin
    away: a bundle without the mark says nothing of it."""
    return _holds_text(payload, row, exported_sha256) and (
        not payload.get("pinned") or bool(row.get("pinned"))
    )


def _file_names(files: list[str] | None) -> set[str]:
    """What two lists of files are compared by: neither order nor case is a change."""
    return {f.lower() for f in normalize_files(files or [])}


def _stored_class_matches(row: dict[str, Any], payload: dict[str, Any], *, home: bool) -> bool:
    """Whether the live row carries the class this write would store: the declared one, or,
    without one, what the server derives from the `okf:` trace (`imported`), which a row
    coming home never took. A source row that stops declaring `derived` must not leave its
    copy derived."""
    expected = payload.get("source_class") or (
        "" if home else class_from_trace(str(payload.get("source_trace") or ""))
    )
    return not expected or row.get("source_class") == expected


def _as_stored(payload: dict[str, Any], row: dict[str, Any]) -> tuple[str, list[str]]:
    """The type and tags `row` is compared with: the payload's, or, when the row has the
    type memory.set stores a procedural write of this value under, that type with the tag
    the write adds. A row of any other type compares as changed."""
    retype = retype_for(payload["memory_type"], payload["value"])
    if retype is None or row.get("memory_type") != retype.memory_type:
        return payload["memory_type"], payload["tags"]
    return retype.memory_type, [*payload["tags"], *retype.tags]


def _without_owned_and_marks(tags: list[str], home: bool) -> list[str]:
    """`tags` without those that are no difference on either side: a tag the server owns
    (a write drops the payload's and keeps the row's) and, on a row no import wrote
    (`home`), the import's own `okf:` tags."""
    return [t for t in tags if not (is_reserved(t) or (home and t.startswith(OKF_TRACE_PREFIX)))]


def _comparable_tags(row_tags: list[str], payload_tags: list[str]) -> set[str]:
    """The row's tags without those memory.set added that the payload does not carry."""
    return {t for t in row_tags if t in payload_tags or not t.startswith(_SERVER_TAGS)}


def _in_write_order(
    planned: list[tuple[okf.Concept, dict[str, Any]]],
) -> list[tuple[okf.Concept, dict[str, Any]]]:
    """The concepts that do not pin, then the pins, then those that would take the place of
    a pinned row if written before it.

    A pinned row refuses a later write of a close text, and one of its key that does not
    pin, so the bundle's own pins would keep its other rows out. But the target merges a
    write into a row that holds its text under another key, and a merged write pins nothing:
    an unpinned concept with the text of a pinned one goes after it, as the source's
    duplicates do. Not when the pin's write names another user: it is judged against that
    user's rows alone, and a shared row written after it would merge into the user's.

    Within each group shared rows go before a user's: a shared write merges into any user's
    row with its text, a user's write only into their own."""
    pins: dict[str, set[tuple[str, str]]] = {}  # text -> (user_id, memory_key) of each pin
    for _, p in planned:
        if "pinned" in p:
            pins.setdefault(_merge_text(p), set()).add((p["user_id"], p["memory_key"]))

    def rank(item: tuple[okf.Concept, dict[str, Any]]) -> tuple[bool, bool, bool]:
        c, p = item
        pinned = "pinned" in p
        takes_place = not pinned and any(
            user in (SENTINEL, p["user_id"]) and key != p["memory_key"]
            for user, key in pins.get(_merge_text(p), ())
        )
        return _is_duplicate(c) or takes_place, pinned, p["user_id"] != SENTINEL

    return sorted(planned, key=rank)


def _merge_text(payload: dict[str, Any]) -> str:
    """The form of a value the server merges by: two that are equal are one fact."""
    return canonical(json.dumps(payload["value"]))


# What to do about a row that changed in Loom since the export. No export writes a rejected
# row or a pending proposal, so the file of either is rewritten only once the row is served.
_MOVED_ON = "export again and re-apply any edit of this file"
_MOVED_ON_PROPOSED = (
    "the row waits for a review there and no export writes it: remove this file, or have a "
    f"review accept it and then {_MOVED_ON}"
)
_MOVED_ON_REJECTED = (
    "the row is rejected there and no export writes it: remove this file, or have the row "
    "served again (reopen and accept it, or, for a decision, withdraw its mark) and then "
    f"{_MOVED_ON}"
)


def _moved_on_remedy(row: dict[str, Any]) -> str:
    """What ends the failure of a row that changed in Loom since the export, by its status."""
    if row.get("status") == "rejected":
        return _MOVED_ON_REJECTED
    return _MOVED_ON_PROPOSED if row.get("status") == "proposed" else _MOVED_ON


async def _import_concepts(
    client: _Client,
    org: str,
    args: argparse.Namespace,
    planned: list[tuple[okf.Concept, dict[str, Any]]],
    live: dict[Row, dict[str, Any]],
    rejected: dict[Row, dict[str, Any]],
    waiting: list[str],
) -> Counter[str]:
    """memory.set per changed or new concept (conflict detection, blacklist and audit
    apply); `--verify` re-attests human-verified concepts as the caller. A write the
    server stored as a proposal is counted apart from the written ones and its key joins
    `waiting`, as does the key of a pending proposal that already holds the concept. A
    changed concept whose row is a pending proposal is written as one (`_set_body`). A
    concept whose `rejected` row holds its text is not sent, whatever else of it changed:
    the target binds a rejection to the text it judged, and the concept is counted apart.
    Nor is one whose row, live or rejected, changed in Loom since the export (`_moved_on`)."""
    n: Counter[str] = Counter()
    for c, payload in _in_write_order(planned):
        bundle_actor = okf.human_verified_actor(c)
        exported_sha256 = _exported_sha256(c)
        row, rejected_row = live.get(_row_of(payload)), rejected.get(_row_of(payload))
        if row is not None and _unchanged(payload, row, exported_sha256):
            n.update(await _left_as_is(client, org, args, c, payload, row, waiting))
            continue
        if rejected_row is not None and _holds_text(payload, rejected_row, exported_sha256):
            # The target judged this text: sending it again would undo that.
            n["rejected"] += 1
            print(f"  skipped {c.path}: rejected at the target")
            continue
        held = row if row is not None else rejected_row
        if held is not None and _moved_on(held, c):
            n["moved_on"] += 1
            print(
                f"  ✗ {c.path}: changed in Loom since the export, not written: "
                f"{_moved_on_remedy(held)}",
                file=sys.stderr,
            )
            continue
        if args.dry_run:
            _plan(c, _set_body(payload, row), waiting, bundle_actor if args.verify else "")
            n["written"] += 1
            continue
        try:
            body = _set_body(payload, row)
            res = await _send(client, body, over_rejected=rejected_row is not None)
        except RuntimeError as e:
            if (
                row is not None
                and isinstance(e, _OpRefused)
                and e.code == "PINNED_CONFLICT"
                and _holds_text_and_pin(payload, row, exported_sha256)
            ):
                # Only metadata differs, and the pin refuses it on every run: a scheduled copy
                # that has the text must not fail each time.
                print(
                    f"  skipped {c.path}: a pinned memory refuses the change to its metadata; "
                    "its text is already there"
                )
                n.update(await _left_as_is(client, org, args, c, payload, row, waiting))
            else:
                n.update(_refusal_counts(e, c))
            continue
        verdict = res.get("conflict_verdict")
        if verdict == "merge":
            # Folded into another key's row, so nothing lands at this key and the next run
            # sends it again.
            n["merged"] += 1
            if payload.get("pinned"):
                print(
                    f"  ! {c.path}: merged into {res.get('merged_into_key') or 'another key'}; "
                    "its pin was not written",
                    file=sys.stderr,
                )
            continue
        if stored_as_proposal(res):
            # Stored, and served to nobody until a review accepts it.
            n["proposed"] += 1
            waiting.append(payload["memory_key"])
        else:
            n["written"] += 1
            if verdict == "duplicate":
                _name_idle_pin(c, payload)
        # The judge runs after the write unless asked to wait: its conflicts arrive as pending.
        if verdict in ("conflict", "pending"):
            n[verdict] += 1
        if args.verify and bundle_actor:
            n[await _verify(client, org, args, payload, c)] += 1
    return n


async def _left_as_is(
    client: _Client,
    org: str,
    args: argparse.Namespace,
    c: okf.Concept,
    payload: dict[str, Any],
    row: dict[str, Any],
    waiting: list[str],
) -> list[str]:
    """The summary counts of a concept whose text `row` already holds, and which the run
    leaves as it is; `--verify` re-attests it when no attestation binds that text."""
    counts = ["unchanged"]
    if row.get("status") == "proposed":
        # Still served to nobody until a review accepts it.
        waiting.append(payload["memory_key"])
    if row.get("status") == "duplicate":
        _name_idle_pin(c, payload)
    unattested = row.get("verification") in ("none", "stale")
    if args.verify and not args.dry_run and unattested and okf.human_verified_actor(c):
        counts.append(await _verify(client, org, args, payload, c))
    return counts


def _name_idle_pin(c: okf.Concept, payload: dict[str, Any]) -> None:
    """Name a concept that pins and that the target holds as a duplicate of another row: a
    write is checked against the pins of live rows only."""
    if payload.get("pinned"):
        print(
            f"  ! {c.path}: stored as a duplicate of another memory; its pin guards nothing",
            file=sys.stderr,
        )


def _is_duplicate(c: okf.Concept) -> bool:
    """Whether the source held the concept as a duplicate of another row."""
    return str(c.loom.get("status") or "") == "duplicate"


def _refusal_counts(e: RuntimeError, c: okf.Concept) -> list[str]:
    """The summary counts a refused write adds to; it prints the concept's line."""
    code, detail = (e.code, e.detail) if isinstance(e, _OpRefused) else ("", {})
    if code == "VALIDATION_FAILED" and detail.get("reason") == "forgotten":
        # A previous deletion at the target intentionally refuses this text.
        print(f"  skipped {c.path}: refused by a previous deletion")
        return ["forgotten"]
    if code == "PINNED_CONFLICT" and _is_duplicate(c) and _exported_sha256(c):
        # In the source's own words it adds nothing to the pinned row it repeats; a refused
        # edit of it would be lost, so that one is a failure.
        print(f"  skipped {c.path}: a pinned memory refuses this duplicate")
        return ["merged"]
    suite = _suite_refusal(e)
    print(f"  ✗ {c.path}: {suite or e}", file=sys.stderr)
    if suite:
        return ["failed", "checks_required"]
    # A failure counted apart; the server's line names the remedy.
    return ["failed", "over_fact"] if code == "KEY_HOLDS_FACT" else ["failed"]


def _set_body(payload: dict[str, Any], row: dict[str, Any] | None) -> dict[str, Any]:
    """The memory.set body of a new or changed concept: the payload, as a proposal when
    the row it lands on is a pending proposal, which then holds the new content and still
    waits. Only `memory.proposal_decide` moves a fact out of its trial: the target refuses
    a plain write over a pending proposal from a caller the review rule does not cover."""
    if row is not None and row.get("status") == "proposed":
        return {**payload, "proposed": True}
    return payload


async def _send(client: _Client, body: dict[str, Any], *, over_rejected: bool) -> dict[str, Any]:
    """memory.set of `body`. Over a rejected row no read says whether a review rejected a
    proposal there or `memory.reject` marked a fact wrong, and the target does. Over the
    fact it stores the write as it stores a new concept: served, or as a proposal for a
    caller its review rule covers. Over the proposal, whose row still requires a review,
    it stores that caller's write as a proposal too and refuses any other caller's (403).
    The concept, which changed since the rejection, is then sent as a proposal: a new
    review of new content. The run counts a merge by its verdict, so it waits for it."""
    body = {**body, "wait_for_verdict": True}
    try:
        return await client.post("memory.set", body)
    except _OpRefused as e:
        if not over_rejected or e.code != "AUTH_INSUFFICIENT":
            raise
    return await client.post("memory.set", {**body, "proposed": True})


def _plan(c: okf.Concept, body: dict[str, Any], waiting: list[str], attested_by: str) -> None:
    """What a dry run does with the memory.set `body` a run would send for a concept: it
    prints the concept's line and names its key in `waiting` when the write would be stored
    as a proposal. `attested_by` is the bundle's human actor when the run would re-attest
    the row as the caller."""
    note = f" verify-as-caller (bundle: {attested_by})" if attested_by else ""
    cls = f" source_class={body['source_class']}" if body.get("source_class") else ""
    print(f"  {c.path} → {body['memory_type']}:{body['memory_key']} tags={body['tags']}{cls}{note}")
    if body.get("proposed"):
        waiting.append(body["memory_key"])


async def _verify(
    client: _Client, org: str, args: argparse.Namespace, payload: dict[str, Any], c: okf.Concept
) -> str:
    """memory.verify as the caller: the summary count it adds to."""
    try:
        v = await client.post(
            "memory.verify",
            {
                "org": org,
                "namespace": args.namespace,
                "agent": payload["agent"],
                "user_id": payload["user_id"],
                "session_id": payload["session_id"],
                "memory_key": payload["memory_key"],
            },
        )
    except RuntimeError as e:
        print(f"  ✗ {c.path}: verify failed: {e}", file=sys.stderr)
        return "verify_failed"
    return "verified" if v.get("found") else "verify_missed"


async def _import_links(
    client: _Client,
    org: str,
    args: argparse.Namespace,
    links: list[dict[str, str]],
    unresolved: list[dict[str, str]],
    live_edges: set[tuple[str, str, str]],
) -> Counter[str]:
    """Re-create the bundle's `relates_to` edges that are not live yet with memory.link; the
    author is whoever the token names. Entries that name no concept in the bundle (a
    `loom://` pointer, a file that did not travel) are reported, never written, and a self
    link, which memory.link refuses, is counted and skipped."""
    for u in unresolved[:10]:
        print(
            f"  ! {u['path']}: relates_to {u['kind']} → {u['target']} is not in the bundle; "
            f"not linked",
            file=sys.stderr,
        )
    if len(unresolved) > 10:
        print(f"  ! … {len(unresolved) - 10} more unresolved relates_to entries", file=sys.stderr)
    n: Counter[str] = Counter(links_unresolved=len(unresolved))
    # One key exported for several writers carries its edges once per concept. A self link
    # stored before memory.link refused them is exported but would fail on every run.
    edges = {_edge_key(e): e for e in links}
    wanted = {k: e for k, e in edges.items() if k[0] != k[1]}
    n["links_self"] = len(edges) - len(wanted)
    new = [e for k, e in wanted.items() if k not in live_edges]
    n["links_unchanged"] = len(wanted) - len(new)
    if args.dry_run:
        n["links"] = len(new)
        return n
    for e in new:
        try:
            await client.post(
                "memory.link",
                {
                    "org": org,
                    "namespace": args.namespace,
                    "from_key": e["from_key"],
                    "to_key": e["to_key"],
                    "relation": e["relation"],
                    "explanation": f"{okf.IMPORT_LINK_MARK}{e['path']}",
                },
            )
            n["links"] += 1
        except RuntimeError as err:
            n["links_failed"] += 1
            print(f"  ✗ link {e['from_key']} {e['relation']} {e['to_key']}: {err}", file=sys.stderr)
    return n


def _edge_key(e: dict[str, str]) -> tuple[str, str, str]:
    """(from_key, to_key, relation) as memory.link stores the edge."""
    edge = canonical_edge(e["from_key"], e["to_key"], e["relation"])
    return edge.from_key, edge.to_key, edge.relation


def _prune_refusal(files: dict[str, str], concepts: list[okf.Concept], *, empty_ok: bool) -> str:
    """Why this bundle must not be imported with --prune at all, or ''. An empty bundle
    (unless `empty_ok`) or one whose files no longer hash to `loom.corpus_digest` is not
    what the export wrote."""
    if not concepts and not empty_ok:
        return "the bundle has no concepts"
    declared = str(okf_lint.generation_pointer(files).get("corpus_digest") or "")
    if not declared:
        return "index.md carries no loom.corpus_digest, so this is not a complete export"
    if declared != okf_lint.bundle_digest(files):
        return (
            "the concept files do not match index.md's loom.corpus_digest: a partial or "
            "edited export, an incomplete export over an older bundle, or a concept file the "
            "export did not write (added or edited by hand, or another namespace's)"
        )
    return ""


def _marked_complete(files: dict[str, str]) -> bool:
    """Whether the export read every row: only then does the bundle say which keys have
    left the source."""
    return okf_lint.generation_pointer(files).get("complete") is True


_PRUNE_SKIPPED = (
    "not pruning this run: index.md does not mark the export complete (it stopped at "
    "--limit, ran with --include-tombstoned, could not tell it read every row, or an "
    "older release wrote it); "
    "the writes go ahead"
)


# What prune reads of a candidate before it deletes it.
_PRUNE_FIELDS = ["agent", "actor", "version", "lock_mode"]


def _own_actor(token: str) -> str:
    """The writer the server stamped on this caller's rows; the agent name is the
    client's. A server without sign-in stamps none on a call sent without a token."""
    if not token:
        return ""
    claims = jwt_claims(token)
    return actor_for(str(claims.get("sub") or ""), is_service_account=claims.get("sa") is True)


def _not_withdrawn(e: RuntimeError) -> str:
    """The line of a prune refused by a server that has no `withdraw_version`, '' for any
    other failure. Such a server answers 422 `UNKNOWN_ARGUMENT` in words that read as a
    misspelling of `version`, which the caller never typed: the line keeps the answer's
    `<op> → HTTP <status> <code>` and names the cause and the remedy instead. A target in
    a rolling upgrade answers 503 `rollout_incomplete`, whose own message says so."""
    if not isinstance(e, _OpRefused) or e.code != "UNKNOWN_ARGUMENT":
        return ""
    unread = e.detail.get("ignored_args")
    if not isinstance(unread, list) or "withdraw_version" not in unread:
        return ""
    return (
        f"{str(e).partition(': ')[0]}: the target is older than this client: its "
        "memory.delete_version takes no withdraw_version, so it cannot remove a copy "
        "without refusing its text. Nothing was deleted; upgrade the target, then import "
        "again"
    )


async def _prune(
    client: _Client,
    org: str,
    args: argparse.Namespace,
    live: dict[Row, dict[str, Any]],
    keep: set[Row],
    actor: str,
) -> tuple[Counter[str], set[str]]:
    """Delete each row an earlier import wrote whose key has left the bundle. Only rows
    under the import's identity that this token (or a run without one) wrote and nobody
    locked, still at the version the listing saw with the import's source_trace,
    qualify. memory.delete_version removes exactly that version: a row rewritten since is
    kept. It is sent with `withdraw_version`: the key left the bundle, which decides
    nothing about the text, so the target records no refusal of it and a concept that
    returns is written again. A server that cannot withdraw deletes nothing
    (`_not_withdrawn`). It also returns the keys it deleted a row of (would delete, in a
    dry run) and left no row of outside the bundle: a key with a copy that stays in
    another session, whoever wrote it, is not among them."""
    gone = sorted(k for k, r in live.items() if k not in keep and _import_wrote(r))
    n: Counter[str] = Counter()
    deleted: set[Row] = set()
    for row in gone:
        agent, user_id, session_id, key = row
        who = {
            "org": org,
            "namespace": args.namespace,
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
        }
        try:
            # memory.bulk_get reads the row stored under the key itself, a key shaped like a
            # search chunk's id too (memory.get reads those from the chunk table).
            answer = await client.post(
                "memory.bulk_get", {**who, "memory_keys": [key], "fields": _PRUNE_FIELDS}
            )
            got = (answer.get("results") or {}).get(key) or {}
            # Gone, or answered by a chunk's parent fact rather than a row under the key.
            if not got or got.get("resolved_from") or got.get("agent") != agent:
                continue
            listed = live[row].get("version")
            # Another writer's row, a copy someone locked to keep it, or one rewritten since
            # the listing that saw its import trace.
            if (
                got.get("actor") != actor
                or got.get("lock_mode")
                or got.get("version") is None
                or str(got["version"]) != str(listed)
            ):
                n["prune_kept"] += 1
                continue
            if args.dry_run:
                where = f" (session {session_id})" if session_id != "-" else ""
                print(f"  would delete {key}{where}")
                n["pruned"] += 1
                deleted.add(row)
                continue
            res = await client.post(
                "memory.delete_version",
                {**who, "memory_key": key, "version": str(listed), "withdraw_version": True},
            )
        except RuntimeError as e:
            n["prune_failed"] += 1
            print(f"  ✗ prune {key}: {_not_withdrawn(e) or e}", file=sys.stderr)
            continue
        if res.get("tombstoned"):
            n["pruned"] += 1
            deleted.add(row)
        else:
            # Rewritten, or gone, since prune's read: nothing of ours was deleted.
            n["prune_kept"] += 1
    left = {row[3] for row in live if row not in keep and row not in deleted}
    return n, {row[3] for row in deleted} - left


def _links_marked_complete(files: dict[str, str]) -> bool:
    """Whether the export read every typed link: only then does the bundle say which
    links have left the source."""
    return okf_lint.generation_pointer(files).get("links_complete") is True


# Why a pruning import retracted no link, by the count `_prune_links` answers it with.
_NO_LINK_RETRACTED = {
    "links_unmarked": (
        "the export does not mark its typed links complete (it ran with --no-links, could "
        "not read every link, or an older release wrote it)"
    ),
    "links_own_unlisted": "the server does not list a caller's own links",
    "links_unread": "this caller's links could not be read",
}


async def _prune_links(
    client: _Client,
    org: str,
    args: argparse.Namespace,
    ends: set[str],
    links: list[dict[str, str]],
    *,
    marked: bool,
) -> Counter[str]:
    """Retract each link an earlier import wrote that has left the bundle, with
    memory.link and `tombstone`: the caller's own row of the edge alone, so another
    author's row of it stays and the edge with it. `okf.links_left_behind` selects them
    from the caller's own live rows: a link someone made by hand, or one with an end
    outside `ends` (the keys the bundle holds and those this run pruned), is never among
    them. Nothing is retracted from a bundle whose export did not mark its typed links
    complete (`marked`), or when the server does not say the rows it listed are the
    caller's own."""
    if not marked:
        return Counter(links_unmarked=1)
    try:
        # A list read in part lists fewer links, each of them the caller's own: a link it
        # leaves out stays on this run.
        own, _ = await _fetch_edges(client, org, args.namespace, own=True)
    except _OwnNotListed:
        return Counter(links_own_unlisted=1)
    except RuntimeError as e:
        print(f"  ✗ cannot list this caller's links: {e}", file=sys.stderr)
        return Counter(links_unread=1)
    gone, kept = okf.links_left_behind(own, {_edge_key(e) for e in links}, ends)
    n: Counter[str] = Counter(links_kept=kept)
    for from_key, to_key, relation in gone:
        if args.dry_run:
            print(f"  would retract {from_key} {relation} {to_key}")
            n["links_retracted"] += 1
            continue
        edge = {"from_key": from_key, "to_key": to_key, "relation": relation}
        try:
            await client.post(
                "memory.link", {"org": org, "namespace": args.namespace, **edge, "tombstone": True}
            )
            n["links_retracted"] += 1
        except RuntimeError as err:
            n["links_retract_failed"] += 1
            print(f"  ✗ retract {from_key} {relation} {to_key}: {err}", file=sys.stderr)
    return n


def _retracted_part(n: Counter[str], would: str) -> str:
    """The last line's count of the links a pruning import retracted, with those it kept
    or failed to retract, or why it retracted none."""
    for count, why in _NO_LINK_RETRACTED.items():
        if n[count]:
            return f"no typed edge{would} retracted: {why}"
    notes = []
    if n["links_kept"]:
        notes.append(
            f"{n['links_kept']} kept: an end is not in the bundle and was not pruned by this run"
        )
    if n["links_retract_failed"]:
        notes.append(f"{n['links_retract_failed']} failed")
    return f"{n['links_retracted']} typed edges{would} retracted" + (
        f" ({', '.join(notes)})" if notes else ""
    )


def _import_destination(args: argparse.Namespace) -> str:
    """Label the destination with CLI arguments so token claims stay out of diagnostics."""
    return f"{args.org}/{args.namespace}" if args.org else f"namespace {args.namespace}"


def _print_import_summary(
    n: Counter[str],
    args: argparse.Namespace,
    rows: int,
    chunks: int,
    digests: int,
    *,
    prune_skipped: bool,
    waiting: list[str],
) -> None:
    """The keys of the writes stored as proposals, then the summary as the last line."""
    destination = _import_destination(args)
    would = " would be" if args.dry_run else ""
    moved = f", {n['moved_on']} changed in Loom since the export" if n["moved_on"] else ""
    rejected = f", {n['rejected']} rejected at the target" if n["rejected"] else ""
    if args.dry_run:
        unsent = n["digests_not_sent"]
        head = (
            f"dry run: {n['written']} of {rows} rows "
            f"({n['unchanged']} unchanged{rejected}{moved}), "
            f"{chunks} raw chunks and {digests} session digests would be written to {destination}"
            + (f", {unsent} digest(s) would not be sent" if unsent else "")
        )
    else:
        stored = n["proposed"]
        proposals = f"{stored} stored as {'a proposal' if stored == 1 else 'proposals'}, "
        head = (
            f"{rows} rows from the bundle into {destination}: {n['written']} written, "
            f"{proposals if stored else ''}{n['unchanged']} unchanged, {n['failed']} failed"
        )
        refusals = (
            ("checks_required", "refused by a required suite"),
            ("over_fact", "over an accepted fact"),
        )
        if refused := [f"{n[count]} {why}" for count, why in refusals if n[count]]:
            head += f" ({', '.join(refused)})"
        if n["merged"]:
            head += f", {n['merged']} merged into another key"
        if n["forgotten"]:
            head += f", {n['forgotten']} refused by a previous deletion"
        head += rejected + moved
        head += (
            f" ({n['conflict']} flagged conflicted, {n['pending']} awaiting a conflict verdict, "
            f"{n['verified']} re-attested as caller"
        )
        if n["verify_missed"]:
            head += f", {n['verify_missed']} not found to re-attest"
        if n["verify_failed"]:
            head += f", {n['verify_failed']} failed to re-attest"
        head += ")"
    parts = [head]
    if not args.no_links:
        notes = [f"{n['links_unchanged']} unchanged"]
        if n["links_unresolved"]:
            notes.append(f"{n['links_unresolved']} unresolved")
        if n["links_self"]:
            notes.append(f"{n['links_self']} self links skipped")
        if n["links_failed"]:
            notes.append(f"{n['links_failed']} failed")
        parts.append(f"{n['links']} typed edges{would} linked ({', '.join(notes)})")
    if prune_skipped:
        parts.append("prune skipped: the export is not complete")
    elif args.prune:
        notes = []
        if n["prune_kept"]:
            notes.append(
                f"{n['prune_kept']} kept: written by another writer under this --agent, "
                "locked, or changed during the run"
            )
        if n["prune_failed"]:
            notes.append(f"{n['prune_failed']} failed")
        parts.append(f"{n['pruned']}{would} pruned" + (f" ({', '.join(notes)})" if notes else ""))
        if not args.no_links:
            parts.append(_retracted_part(n, would))
    # The words of the line are built, from the stored sessions, only when it is printed.
    for line in waiting_lines(waiting, args.namespace, sdk_words(args)) if waiting else ():
        print(line)
    print(", ".join(parts))


def _bundles(root: Path, namespace: str | None) -> list[tuple[str | None, Path]]:
    """The bundles in `root`: each folder of it whose `index.md` declares `okf_version`
    (a type folder's index has no frontmatter), named for its namespace, as `loom export`
    of every namespace writes them (only `namespace`'s when one is named); `root` itself
    when its own `index.md` declares it or it holds no such folder."""
    found = _namespace_folders(root)
    if _bundle_root(root) or not found:
        return [(namespace, root)]
    return [b for b in found if namespace in (None, b[0])]


def _namespace_folders(root: Path) -> list[tuple[str, Path]]:
    if not root.is_dir():
        return []
    return [
        (d.name, d)
        for d in sorted(root.iterdir())
        if d.is_dir() and not d.name.startswith(".") and _bundle_root(d)
    ]


def _bundle_root(d: Path) -> bool:
    index = d / "index.md"
    return index.is_file() and "okf_version" in _frontmatter(index.read_text(errors="replace"))[0]


@run_notes()
def _cmd_import_okf(args: argparse.Namespace) -> int:
    if args.prune and not args.agent:
        # Prune deletes every import row of its agent that this bundle lacks, so each
        # bundle imported into a namespace needs an agent of its own.
        print("refusing to prune: --prune needs an explicit --agent", file=sys.stderr)
        return 2
    if not args.agent and (args.user_id or args.session_id or args.keep_sessions):
        print(
            "--user-id, --session-id and --keep-sessions need --agent: without it each row "
            "comes back under the identity it was exported with",
            file=sys.stderr,
        )
        return 2
    root = Path(args.path)
    if not root.is_dir():
        print(f"{root} is not a directory", file=sys.stderr)
        return 2
    if _bundle_root(root) and _namespace_folders(root):
        # Read whole, the namespace folders' concepts would land in this one namespace.
        print(
            f"{root} holds one namespace's export and namespace folders beside it: import "
            "each folder on its own",
            file=sys.stderr,
        )
        return 2
    bundles = _bundles(root, args.namespace)
    if not bundles:
        print(f"{root} holds no folder of namespace {args.namespace}", file=sys.stderr)
        return 2
    if bundles[0][0] is None:
        print("pass --namespace: the namespace to import this bundle into", file=sys.stderr)
        return 2
    rc = 0
    for namespace, path in bundles:
        if len(bundles) > 1:
            print(f"{namespace}:")
        one = argparse.Namespace(**{**vars(args), "namespace": namespace})
        rc = max(rc, _import_bundle(one, path, in_folder=path != root))
    return rc


def _import_bundle(args: argparse.Namespace, root: Path, *, in_folder: bool) -> int:
    """`loom import` of the bundle at `root` into `args.namespace`. In a folder of every
    namespace, the folder's name is one the export listed, so an empty bundle is that
    namespace with no rows left, which prune follows when the export marked it complete."""
    refused = _lint_before_import(root, args)
    if refused is not None:
        return refused

    # The keys prune keeps and the digest and marker it checks come from one read of the
    # bundle, even when the directory changes during the run.
    files = okf_lint.read_bundle(root)
    concepts = _walk_bundle(files)
    if args.prune:
        reason = _prune_refusal(files, concepts, empty_ok=in_folder)
        if reason:
            print(f"refusing to prune: {reason}", file=sys.stderr)
            return 2
    prune_skipped = bool(args.prune) and not _marked_complete(files)
    if prune_skipped:
        print(_PRUNE_SKIPPED, file=sys.stderr)
    prunes = bool(args.prune) and not prune_skipped
    token = _resolve_token(args)
    org = _resolve_org(args, token)
    ev_chunks, ev_digests = ([], []) if args.no_evidence else _walk_evidence(root)
    if not concepts and not ev_chunks and not ev_digests and not prunes:
        print("no concepts found")
        return 0

    async def _go() -> int:
        planned = _one_per_row(concepts, org, args)
        keep = {_row_of(p) for _, p in planned}
        links, unresolved = okf.resolve_relates_to(concepts)
        n: Counter[str] = Counter()
        waiting: list[str] = []
        async with _Client(args, token) as client:
            live_edges: set[tuple[str, str, str]] = set()
            try:
                live, rejected = await _live_rows(
                    client, org, args, keep, with_files=any("files" in p for _, p in planned)
                )
                if links and not args.no_links:
                    edges, _ = await _fetch_edges(client, org, args.namespace)
                    live_edges = {_edge_key(e) for e in edges}
            except RuntimeError as e:
                print(f"cannot read {_import_destination(args)}: {e}", file=sys.stderr)
                return 1
            if prunes:
                # Before the writes: a key renamed in the source would otherwise merge into
                # its stale row, which prune then deletes.
                actor = _own_actor(token)
                pruned, pruned_keys = await _prune(client, org, args, live, keep, actor)
                n.update(pruned)
                if not args.no_links:
                    # The keys the bundle holds and those this run pruned: a copy the
                    # prune left in place keeps its links.
                    ends = {row[3] for row in keep} | pruned_keys
                    marked = _links_marked_complete(files)
                    n.update(await _prune_links(client, org, args, ends, links, marked=marked))
            n.update(await _import_concepts(client, org, args, planned, live, rejected, waiting))
            if not args.no_links:
                n.update(await _import_links(client, org, args, links, unresolved, live_edges))
            sent, not_sent = _split_digests(ev_digests, args, live, keep)
            n["digests_not_sent"] = len(not_sent)
            if (ev_chunks or ev_digests) and not args.dry_run:
                n["evidence_failed"] = await _send_evidence(
                    client, org, args, ev_chunks, sent, len(not_sent)
                )
        _print_import_summary(
            n,
            args,
            len(planned),
            len(ev_chunks),
            len(sent),
            prune_skipped=prune_skipped,
            waiting=waiting,
        )
        failures = (
            "failed",
            "moved_on",
            "links_failed",
            "links_retract_failed",
            "links_unread",
            "prune_failed",
            "evidence_failed",
            "verify_failed",
        )
        return 1 if any(n[k] for k in failures) else 0

    return asyncio.run(_go())


# ------------------------------------------------------------------
# lint
# ------------------------------------------------------------------


def _cmd_okf_lint(args: argparse.Namespace) -> int:
    """The compile gate for a bundle directory, or for each namespace folder of one
    `loom export` of every namespace wrote: no server, no ClickHouse.
    Exit 2 on a critical finding, 1 on warnings (2 under --strict), 0 clean."""
    root = Path(args.path)
    bundles = _bundles(root, None) if root.is_dir() else [(None, root)]
    reports = [(ns, okf_lint.lint_bundle(path, strict=bool(args.strict))) for ns, path in bundles]
    if args.json and reports[0][0] is not None:
        # One document, keyed by namespace: a reader loads the whole output.
        print(json.dumps({ns: json.loads(okf_lint.report_json(r)) for ns, r in reports}, indent=2))
    else:
        for _, rep in reports:
            print(okf_lint.report_json(rep) if args.json else rep.render())
    return max(rep.exit_code for _, rep in reports)


# ------------------------------------------------------------------
# registration
# ------------------------------------------------------------------


def _common(p: argparse.ArgumentParser) -> None:
    add_client_options(p)
    p.add_argument(
        "--org",
        default=None,
        help="Org (default: the token's `org` claim; without a token, a single-user "
        "server's own; needed without a token on another server without sign-in)",
    )
    p.add_argument(
        "--namespace",
        default=None,
        help="Namespace to export, or to import into. Without it, export writes every "
        "memory namespace the token holds a role on (an org admin: the org's; without a "
        "token, a single-user server's) into a folder of its name, and "
        "import reads each such folder into the namespace it names",
    )


def register_okf_cli(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_exp = sub.add_parser(
        "export",
        help="Write a namespace's memories, or every namespace's, to a folder as Markdown "
        "files, one per memory, ready to commit to git.",
    )
    _common(p_exp)
    p_exp.add_argument(
        "--out",
        required=True,
        help="Bundle directory (created if missing); without --namespace, the folder that "
        "holds one bundle per namespace. A complete export also removes the files an "
        "earlier export wrote there that this one no longer writes; a namespace no longer "
        "listed keeps its folder",
    )
    p_exp.add_argument(
        "--title", default=None, help="Root index title (default: the namespace); needs --namespace"
    )
    p_exp.add_argument(
        "--include-tombstoned",
        action="store_true",
        help="Also export soft-deleted rows (status: deprecated); one the list does not "
        "carry in full (a value past the preview, or a high row under --include-high) is "
        "named and left out.",
    )
    p_exp.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Export at most N most-recent rows (smoke runs; default: all)",
    )
    p_exp.add_argument(
        "--dry-run",
        action="store_true",
        help="Read the namespace and list the files it would write and remove; write nothing",
    )
    p_exp.add_argument(
        "--no-evidence",
        action="store_true",
        help="Concepts only; skip the raw chunks and session digests "
        "(evidence/, digests/) the bundle carries by default.",
    )
    p_exp.add_argument(
        "--own",
        action="store_true",
        help="Write only what this Loom wrote itself: leave out the rows an import wrote "
        "(an okf: source_trace), the raw chunks an import wrote or memory.set derived from "
        "a row's value, the session digests not built from this Loom's own rows alone, and "
        "the typed links an import wrote. "
        "The whole namespace is still read, and the summary line counts the rows left out. "
        "For machines that exchange memory through a folder each; not with "
        "--include-tombstoned.",
    )
    p_exp.add_argument(
        "--no-links",
        action="store_true",
        help="Skip the namespace's typed edges (operator_edges → relates_to); "
        "shared-entity links are still written. An import of such a bundle with --prune "
        "retracts no link.",
    )
    p_exp.add_argument(
        "--include-high",
        action="store_true",
        help="Also export rows with sensitivity=high, the raw chunks and digests linked to "
        "them, and raw text that holds a high shape (a credential, card number, SSN or "
        "stated PIN); the server audits each released item. bulk_get does not serve a high "
        "row past its retention window, so it is named and left out. Off by default: a "
        "mirror repository is a wider audience than the namespace's grants.",
    )
    p_exp.set_defaults(func=_cmd_export_okf)

    p_imp = sub.add_parser(
        "import",
        help="Write the memories in a folder from `loom export` into a namespace, or each "
        "namespace's folder into its namespace.",
    )
    p_imp.add_argument(
        "path", help="Bundle directory (contains index.md), or a folder of them, one per namespace"
    )
    _common(p_imp)
    p_imp.add_argument(
        "--agent",
        default=None,
        help="Write every row under this agent. Without it, each row comes back under the "
        "agent, user and session it was exported with. Required with --prune; use one "
        "agent per bundle imported into a namespace.",
    )
    p_imp.add_argument(
        "--user-id", default=None, help="With --agent: user_id of the imported rows (default: -)"
    )
    p_imp.add_argument(
        "--session-id",
        default=None,
        help="With --agent: session_id of the imported rows (default: -)",
    )
    p_imp.add_argument(
        "--keep-sessions",
        action="store_true",
        help="With --agent: write each concept under the session recorded in its "
        "`loom.session_id` so a key that lived under "
        "several sessions stays several rows; --session-id is the fallback "
        "for rows that had none.",
    )
    p_imp.add_argument(
        "--verify",
        action="store_true",
        help="Re-attest concepts carrying a human: verification, as the caller",
    )
    p_imp.add_argument(
        "--dry-run",
        action="store_true",
        help="Lint the bundle and read the namespace, then list the rows it would write or "
        "prune and the links it would retract; write nothing",
    )
    p_imp.add_argument(
        "--no-evidence", action="store_true", help="Skip evidence/ and digests/ (concepts only)."
    )
    p_imp.add_argument(
        "--no-lint",
        action="store_true",
        help="Skip the lint gate that runs before the import.",
    )
    p_imp.add_argument(
        "--force-import",
        action="store_true",
        help="Import even when the lint gate reports critical findings.",
    )
    p_imp.add_argument(
        "--no-links",
        action="store_true",
        help="Do not re-create the bundle's relates_to edges with memory.link, and "
        "retract none with --prune.",
    )
    p_imp.add_argument(
        "--prune",
        action="store_true",
        help="Delete the rows an earlier import wrote (this --agent, an okf: source_trace, "
        "and the token this run sends, or none when it sends none) whose key is no longer "
        "in the bundle. Refuses an empty bundle (but not a namespace's folder imported "
        "through the folder that holds it) or one that does not match its "
        "loom.corpus_digest; a bundle its export did not mark "
        "complete is written but not pruned. Also retracts this caller's own row of each "
        "link an earlier import wrote that is no longer in the bundle, when both its keys "
        "are in the bundle or pruned by this run and the export marked its typed links "
        "complete. With --dry-run, lists the rows it would delete and the links it would "
        "retract.",
    )
    p_imp.set_defaults(func=_cmd_import_okf)

    p_lint = sub.add_parser(
        "lint",
        help="Check a folder `loom export` wrote, offline: the gate a memory "
        "repository's CI runs. Exit 2 critical, 1 warnings, 0 clean.",
    )
    p_lint.add_argument(
        "path", help="Bundle directory (contains index.md), or a folder of them, one per namespace"
    )
    p_lint.add_argument("--json", action="store_true", help="Machine-readable report")
    p_lint.add_argument(
        "--strict",
        action="store_true",
        help="Warnings fail too (exit 2); orphans stay informational.",
    )
    p_lint.set_defaults(func=_cmd_okf_lint)
