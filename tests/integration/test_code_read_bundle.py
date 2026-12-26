"""`code.read` with `prefix` over HTTP and MCP against seeded index rows: a namespace with
no mirror on the server answers with outlines within the budget and leaves out tombstoned
rows and other namespaces' rows, counts sum the seeded sizes at each extension's rate as
the planner costs them and measure the longest path as the planner escapes it, the scope
reads keep to an entry's indexed prefixes, and over MCP the budget is clamped and the
reply stays under 48,000 characters."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from server.code.app import read_bundle
from server.code.domain import bundle
from server.code.domain.units import reply_chars
from server.code.store.index import CodeRepo
from server.code.store.index.rows import build_row
from server.core.ch import CHClient, query_tag
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

HEAD = "e" * 40
_CAP = 8_000_000  # the per-file read cap, past every seeded file


def _files(dirs: int, per_dir: int, functions: int) -> tuple[list[dict], list[dict]]:
    files, symbols = [], []
    for d in range(dirs):
        for i in range(per_dir):
            path = f"pkg/d{d}/module_{i:03}.py"
            loc = functions * 12
            files.append({"path": path, "size_bytes": loc * 40, "loc": loc})
            for k in range(functions):
                name = f"handler_{d}_{i}_{k}"
                symbols.append(
                    {
                        "path": path,
                        "symbol_id": f"py:{path}:{name}",
                        "qualified_name": name,
                        "name": name,
                        "kind": "function",
                        "signature": '(request, *, timeout=30, retries=3, "quoted")',
                        "start_line": 1 + k * 12,
                        "end_line": 12 + k * 12,
                    }
                )
    return files, symbols


@asynccontextmanager
async def _repo() -> AsyncIterator[CodeRepo]:
    client = CHClient()
    with query_tag("integration.code_read_bundle"):
        try:
            await client.connect()
            yield CodeRepo(client)
        finally:
            await client.disconnect()


async def _seed(org: str, namespace: str, files: list[dict], symbols: list[dict]) -> None:
    async with _repo() as repo:
        await repo.insert_rows(
            "code_files",
            [
                build_row(
                    "code_files",
                    **{
                        "org": org,
                        "namespace": namespace,
                        "lang": "python",
                        "chunk_count": 1,
                        "indexed_commit": HEAD,
                        "blob_sha": f"{n:040x}",
                        **f,
                    },
                )
                for n, f in enumerate(files, 1)
            ],
        )
        if symbols:
            await repo.insert_rows(
                "code_symbols",
                [
                    build_row(
                        "code_symbols", org=org, namespace=namespace, indexed_commit=HEAD, **s
                    )
                    for s in symbols
                ],
            )
        await repo.set_state(org, namespace, "git_head", HEAD)


async def _read(http: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    response = await http.post("/v1/code.read", json=body)
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_namespace_without_a_mirror_gets_outlines_within_budget_and_counts(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, namespace = unique_org("read-bundle"), "code-bundle"
    files, symbols = _files(3, 6, 8)
    # One more file under the prefix, with a declaration: tombstoned in this namespace
    # after it was written, and live in another namespace of the org.
    more, more_symbols = _files(4, 1, 1)
    gone, declared = more[-1], more_symbols[-1:]  # pkg/d3/module_000.py
    await _seed(org, namespace, [*files, gone], [*symbols, *declared])
    await _seed(org, namespace, [{**gone, "tombstoned_at": dt.datetime(2026, 1, 1)}], [])
    await _seed(org, "code-bundle-other", [gone], declared)
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    base = {"org": org, "namespace": namespace, "prefix": "pkg/"}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as http:
        reply = await _read(http, {**base, "token_budget": 3_000})
        block = reply["bundle"]
        assert reply["results"] == [] and not reply.get("lessons")
        assert block["budget"] == 3_000 and block["fill"] == 1.0
        assert bundle.reply_tokens(reply) <= block["total_tokens"] <= 3_000
        assert {f["mode"] for f in block["files"]} == {"outline"}
        assert "source unread on this server: outlines only" in block["summary"]
        assert len(block["files"]) + block["left_out_count"] == len(files)
        shown = [f["path"] for f in block["files"]] + [r["path"] for r in block["left_out"]]
        assert gone["path"] not in shown
        for f in block["files"]:
            assert f["text"].startswith("1-12 function handler_")
            assert "--- body" not in f["text"]  # no source to cut bodies from

        counts = (await _read(http, {**base, "count_only": True}))["counts"]
        assert counts["files"] == len(files)
        assert counts["total_tokens"] == sum(
            bundle.file_cost_estimate(f["path"], f["size_bytes"]) for f in files
        )
        assert sorted(c["dir"] for c in counts["children"]) == ["pkg/d0/", "pkg/d1/", "pkg/d2/"]
        assert counts["children_more"] == 0 and counts["fits"] is False

        response = await http.post("/v1/code.read", json={**base, "prefix": "nowhere/"})
        assert response.status_code == 404, response.text
        response = await http.post(
            "/v1/code.read", json={**base, "path": "pkg/d0/module_000.py", "start_line": 1}
        )
        assert response.status_code == 422, response.text


async def test_outline_rows_stop_at_what_the_budget_could_carry(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    # 300 files of 6 functions. A 2,000-token bundle reads 1,454 rows: the first statement's
    # 200 files leave 254 to the second, which ends inside module_242.
    assert bundle.outline_rows_max(bundle.budget_for(2_000, mcp=False)) == 1_454
    org, namespace = unique_org("read-bundle-cap"), "code-bundle"
    files, symbols = _files(1, 300, 6)
    await _seed(org, namespace, files, symbols)
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as http:
        body = {"org": org, "namespace": namespace, "prefix": "pkg/", "token_budget": 2_000}
        reply = await _read(http, body)
    block = reply["bundle"]
    assert (
        "outline rows capped at pkg/d0/module_242.py, later files have none" in (block["summary"])
    )
    assert bundle.reply_tokens(reply) <= block["total_tokens"] <= 2_000
    assert len(block["files"]) + block["left_out_count"] == len(files)


# Each extension's rate, a dotfile and multi-dot names, in mixed case: ClickHouse's RE2
# match and its `transform` of the extension table must cost each as the planner does.
_RATED = [
    "conf/app.yaml",
    "conf/ci.YML",
    "conf/.env.local",
    "db/Schema.SQL",
    "db/seed.sql",
    "bin/run.sh",
    "bin/build.d/step.SH",
    "home/.bashrc",
    "dist/archive.tar.gz",
    "dist/trailing.",
    "web/page.min.Js",
    "web/layout.xml",
    "Makefile",
    "notes.md",
    "src/a.py",
    "src/b.PY",
]


async def test_a_count_costs_each_file_at_its_extensions_rate(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, namespace = unique_org("read-count-rates"), "code-bundle"
    files = [
        {"path": path, "size_bytes": 1_000 + 37 * i, "loc": 40} for i, path in enumerate(_RATED)
    ]
    assert len({bundle.rate(f["path"]) for f in files}) >= 4  # the rates under test differ
    await _seed(org, namespace, files, [])
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as http:
        body = {"org": org, "namespace": namespace, "prefix": "", "count_only": True}
        counts = (await _read(http, body))["counts"]
    by_child: dict[str, int] = {}
    for f in files:
        child = bundle.child_of("", f["path"])
        cost = bundle.file_cost_estimate(f["path"], f["size_bytes"])
        by_child[child] = by_child.get(child, 0) + cost
    assert counts["files"] == len(files)
    assert counts["total_tokens"] == sum(by_child.values())
    assert {c["dir"]: c["tokens"] for c in counts["children"]} == by_child


async def test_the_scope_reads_keep_to_the_entrys_indexed_prefixes() -> None:
    org, namespace = unique_org("read-bundle-indexed"), "code-bundle"
    files, _ = _files(2, 3, 1)
    await _seed(org, namespace, files, [])
    kept = sorted(f["path"] for f in files if f["path"].startswith("pkg/d1/"))
    async with _repo() as repo:
        rows, totals = await repo.files_under_prefix(
            org, namespace, prefix="pkg/", indexed=("pkg/d1/",), limit=10
        )
        assert [r["path"] for r in rows] == kept and totals["scope_files"] == len(kept)
        children, totals = await repo.prefix_token_counts(
            org,
            namespace,
            prefix="pkg/",
            base="pkg/",
            indexed=("pkg/d1/",),
            max_file_bytes=_CAP,
        )
    assert children == [
        {
            "dir": "pkg/d1/",
            "files": len(kept),
            "tokens": sum(
                bundle.file_cost_estimate(f["path"], f["size_bytes"])
                for f in files
                if f["path"] in kept
            ),
        }
    ]
    assert totals["scope_files"] == len(kept)


async def test_a_count_finds_the_files_no_bundle_reads_whole() -> None:
    # A notebook in any case, a file past the cap, a row without a blob id and a file
    # declared without its text (no chunks, declarations, 40 bytes or more); an empty
    # file without chunks, or a smaller one with declarations, is read whole. The
    # statement counts as the bundle reads a row.
    org, namespace = unique_org("read-count-unreadable"), "code-bundle"
    cap = 5_000  # below _CAP: the statement takes the cap it is given
    floor = bundle.DECLARED_ONLY_MIN_BYTES
    chunkless = {"loc": 2, "chunk_count": 0}
    files = [
        {"path": "ok/a.py", "size_bytes": 100, "loc": 4},
        {"path": "ok/__init__.py", "size_bytes": 0, "loc": 1, "chunk_count": 0},
        {"path": "ok/at_cap.py", "size_bytes": cap, "loc": 4},
        {"path": "ok/const.py", "size_bytes": floor - 1, "symbol_count": 2, **chunkless},
        {"path": "ok/no_decl.sh", "size_bytes": 2_000, **chunkless},
        {"path": "nb/Run.IPYNB", "size_bytes": 100, "loc": 4},
        {"path": "big/data.py", "size_bytes": cap + 1, "loc": 4},
        {"path": "old/x.py", "size_bytes": 100, "loc": 4, "blob_sha": ""},
        {"path": "gen/at_floor.py", "size_bytes": floor, "symbol_count": 1, **chunkless},
        {"path": "gen/types_pb2.py", "size_bytes": 2_000, "symbol_count": 40, **chunkless},
    ]
    await _seed(org, namespace, files, [])
    async with _repo() as repo:
        for prefix, unreadable in (
            ("ok/", 0),
            ("nb/", 1),
            ("big/", 1),
            ("old/", 1),
            ("gen/", 2),
            ("", 5),
        ):
            _, totals = await repo.prefix_token_counts(
                org, namespace, prefix=prefix, base=prefix, indexed=(), max_file_bytes=cap
            )
            assert totals["unreadable_files"] == unreadable, prefix
        rows, _ = await repo.files_under_prefix(org, namespace, prefix="", indexed=(), limit=10)
    unread = sorted(r["path"] for r in rows if not read_bundle._file_plan(r, cap).readable)
    assert unread == [
        "big/data.py",
        "gen/at_floor.py",
        "gen/types_pb2.py",
        "nb/Run.IPYNB",
        "old/x.py",
    ]


# Each kind of character JSON escapes differently: a quote, a backslash, \b \f \n \r \t (2
# characters), another control character, DEL and a non-ASCII one (6), one past U+FFFF (12).
_ESCAPED = [
    "plain.py",
    'q"uote.py',
    "back\\slash.py",
    "tab\t.py",
    "new\nline.md",
    "bs\x08ff\x0ccr\r.py",
    "ctl\x01.py",
    "del\x7f.py",
    "\u00e9t\u00e9.py",
    "\u540d\u524d.ts",
    "\U0001f600.py",
]


async def test_a_count_measures_the_longest_path_as_a_bundle_escapes_it() -> None:
    org, namespace = unique_org("read-count-widest"), "code-bundle"
    files = [
        {"path": f"w{i:02}/{name}", "size_bytes": 100, "loc": 4} for i, name in enumerate(_ESCAPED)
    ]
    await _seed(org, namespace, files, [])
    async with _repo() as repo:
        for f in files:
            directory = f["path"][:4]
            _, totals = await repo.prefix_token_counts(
                org, namespace, prefix=directory, base=directory, indexed=(), max_file_bytes=_CAP
            )
            assert totals["widest_path"] == bundle.escaped_len(f["path"]), f["path"]
        _, totals = await repo.prefix_token_counts(
            org, namespace, prefix="", base="", indexed=(), max_file_bytes=_CAP
        )
    assert totals["widest_path"] == max(bundle.escaped_len(f["path"]) for f in files)


async def test_over_mcp_the_budget_is_clamped_and_the_reply_stays_under_48000_characters(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, namespace = unique_org("read-bundle-mcp"), "code-bundle"
    files, symbols = _files(4, 40, 30)
    await _seed(org, namespace, files, symbols)
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as http:
        response = await http.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "loom_code_read",
                    "arguments": {
                        "org": org,
                        "namespace": namespace,
                        "prefix": "pkg/",
                        "token_budget": 30_000,
                    },
                },
            },
        )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert not result.get("isError"), result
    text = result["content"][0]["text"]
    assert len(text) <= 48_000
    reply = json.loads(text)
    block = reply["bundle"]
    assert (block["budget"], block["fill"]) == (20_000, 0.85)
    assert block["total_tokens"] <= 12_000
    assert "budget clamped to 12,000 over MCP" in block["summary"]
    assert block["left_out_count"] > 0 and reply_chars(reply) <= 48_000


async def _mcp_read(http: httpx.AsyncClient, arguments: dict[str, Any], query: str) -> Any:
    response = await http.post(
        f"/mcp{query}",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_code_read", "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert not result.get("isError"), result
    return result


async def test_under_a_connection_budget_a_bundle_fits_itself_and_names_what_it_left_out(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """`code.read` fits its own reply (`self`): under the connection's `?reply_chars=` the
    bundle plans within a quarter of it in tokens, the transport cuts nothing, and a file
    it left out is read by its own path."""
    org, namespace = unique_org("read-bundle-budget"), "code-bundle"
    files, symbols = _files(4, 40, 30)
    await _seed(org, namespace, files, symbols)
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    base = {"org": org, "namespace": namespace, "token_budget": 20_000}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=60
    ) as http:
        result = await _mcp_read(http, {**base, "prefix": "pkg/"}, "?reply_chars=12000")
        text = result["content"][0]["text"]
        assert len(text) <= 12_000 and reply_chars(result["structuredContent"]) <= 12_000
        reply = json.loads(text)
        assert "cut" not in reply and "truncated" not in reply, "the bundle fitted itself"
        block = reply["bundle"]
        assert block["total_tokens"] <= bundle.effective_max(12_000)
        assert block["left_out_count"] > 0 and block["left_out"]
        rest = block["left_out"][0]["path"]
        again = await _mcp_read(http, {**base, "prefix": rest}, "?reply_chars=12000")
        assert [f["path"] for f in json.loads(again["content"][0]["text"])["bundle"]["files"]] == [
            rest
        ]


async def test_file_declarations_are_scoped_and_rechecked_after_a_name_repair() -> None:
    from server.code.app import file_declarations

    org, ns = unique_org("file-declarations"), "code-declarations"
    files, symbols = _files(1, 2, 1)
    root = {**files[0], "path": "main.py"}
    rows = [root, files[1]]
    await _seed(org, ns, rows, [symbols[1]])
    await _seed(org, "code-other", rows, [{**symbols[0], "path": root["path"]}])
    async with _repo() as repo:
        before = await file_declarations.generation(repo, org, ns)
        listed, total = await repo.list_files(org, ns, glob_re="^.*$", limit=500)
        assert total == 2
        found = await file_declarations.listing(repo, org, ns, listed, before, include_links=False)
        assert found is not None
        result, head = found
        assert head == HEAD
        assert result[0]["path"] == "main.py" and result[0]["declarations"] == []
        assert result[1]["declarations"] == [
            {
                "name": "handler_0_1_0",
                "qualified_name": "handler_0_1_0",
                "kind": "function",
                "tier": "treesitter",
                "start_line": 1,
                "end_line": 12,
            }
        ]
        await repo.set_state(org, ns, "name_table", HEAD)
        assert (
            await file_declarations.listing(repo, org, ns, listed, before, include_links=False)
            is None
        )


async def test_file_links_check_chunk_paths_when_symbol_keys_collapse(monkeypatch) -> None:
    import uuid

    from server.code.app import file_declarations, file_links
    from server.embedding.embedder import served_model_label
    from server.settings import settings

    org, ns = unique_org("link-owners"), "code-owners"
    files, symbols = _files(1, 3, 1)
    caller, target, other = symbols
    model = served_model_label(settings.embedding_model)
    # This checks the store's owner evidence without depending on machine load.
    monkeypatch.setattr(file_links, "_SECONDS", 10)
    await _seed(org, ns, files[:2], [caller, target])

    def chunk(symbol: dict, namespace: str = ns) -> dict:
        return build_row(
            "code_chunks",
            org=org,
            namespace=namespace,
            embedding_model=model,
            path=symbol["path"],
            chunk_id=str(uuid.uuid4()),
            symbol_ids=[symbol["symbol_id"]],
            indexed_commit=HEAD,
        )

    twin = {**target, "path": other["path"]}
    async with _repo() as repo:
        await repo.insert_rows(
            "code_chunks",
            [chunk(caller), chunk(target), chunk(target), chunk(twin, "code-other")],
        )
        edge = build_row(
            "code_edges",
            org=org,
            namespace=ns,
            path=caller["path"],
            line=2,
            from_symbol_id=caller["symbol_id"],
            to_symbol_id=target["symbol_id"],
            from_qualified_name=caller["qualified_name"],
            to_qualified_name=target["qualified_name"],
            indexed_commit=HEAD,
        )
        await repo.insert_rows("code_edges", [edge])

        async def listing() -> list[dict]:
            before = await file_declarations.generation(repo, org, ns)
            paths, _ = await repo.list_files(org, ns, glob_re="^.*$", limit=500)
            out = await file_declarations.listing(repo, org, ns, paths, before, include_links=True)
            assert out is not None
            return out[0]

        assert [f["links"] for f in await listing()] == [[[0, 1, 0, "calls"]], []]
        # Like two platform files with the same signature, the paths share
        # a parser id and qualified name. Only one symbol survives FINAL.
        await _seed(org, ns, files[2:], [twin])
        await repo.insert_rows("code_chunks", [chunk(twin)])
        rows = await listing()
        assert len(rows) == 3
        assert sum(len(f["declarations"]) for f in rows) == 2
        assert all("links" not in f for f in rows)
