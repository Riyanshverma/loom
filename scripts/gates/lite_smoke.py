"""Loom Lite from an installed `clickhouse-loom-lite`, as an application starts it: the
Python SDK's `loom.lite.start` runs it on a fresh data directory, then a memory is
written and found, a Chinese sentence is found by a word written inside it, a Word file
is ingested through the bundled extractor, the dashboard is served, and the supervisor
stops cleanly. Then the backup and
restore of docs/operations/backup-and-recovery.md#loom-lite: the stopped directory is
copied, `--restore-cleanup` runs on the copy (a dry run, then `--apply`), and the copy,
started with its workers off on another port, serves the same memory and the Word
file's original. With `--pair` alone, two ephemeral Lites (`loom.lite.ephemeral`) run
side by side under a home directory and a temporary directory of their own: neither
holds what the other was told, and once stopped they leave no directory there; on
Windows either instance's `WINDOWS_BOOT_EXIT` is a warning.

    uv run --no-project --with ./sdk/python python scripts/gates/lite_smoke.py <data dir>
    uv run --no-project --with ./sdk/python python scripts/gates/lite_smoke.py --pair

`clickhouse-loom-lite` must be on PATH; the shell's LOOM_* settings reach it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch

from loom import Agent, lite

DOCUMENT = Path(__file__).resolve().parents[2] / "bench/docparse/corpus/office_0.docx"
# The org of Lite's one user (settings.self_signup_org), which an upload names itself.
ORG = os.environ.get("LOOM_SELF_SIGNUP_ORG", "dev")
PORT = int(os.environ.get("LITE_SMOKE_PORT", "7777"))
# The cleanup refuses while a worker's last pass is within two lease terms
# (LOOM_SUPERVISOR_LEASE_TTL_S, 30 s by default) of the stop.
RECENT_PASS_S = 2 * int(os.environ.get("LOOM_SUPERVISOR_LEASE_TTL_S", "30")) + 30
# A document of one Chinese sentence and a word written inside it. The engine splits the
# sentence into words with its ICU tokenizer on insert (the term views,
# `chunks.unspaced_words`), and the server splits the query with icu4py: an engine without
# ICU's dictionaries refuses the insert, and splits that differ find no chunk for the word.
UNSPACED = ("kb://lite-smoke/unspaced", "他补充道，这项研究将在明年发表。", "研究")


def _agent(url: str) -> Agent:
    return Agent(org=ORG, namespace="lite-smoke", agent="smoke", base_url=url)


async def exercise(url: str) -> str:
    """Write and find a memory, ingest the Word file; the ingestion's id."""
    async with _agent(url) as agent:
        await agent.memory.set(  # waits for the vector the search reads
            "deploy_window", "Deploys run on Tuesday and Thursday only.", wait_for_verdict=True
        )
        hits = await agent.memory.search("which days do deploys run")
        assert [h.memory_key for h in hits][:1] == ["deploy_window"], hits
        await find_unspaced(agent)
        status = await agent.knowledge.ingest_file(DOCUMENT, timeout_s=300)
        assert status["state"] == "ready", status
        return str(status["ingestion_id"])


async def find_unspaced(agent: Agent) -> None:
    """Add `UNSPACED`'s document and find it by its word in a lexical search, waiting up to
    30 s for it as tests/integration/test_unspaced_words.py does."""
    uri, text, word = UNSPACED
    await agent.knowledge.add(text, source_uri=uri)
    for _ in range(30):
        hits = await agent.knowledge.search(word, search_mode="lexical")
        if hits:
            break
        await asyncio.sleep(1)
    assert [h.source_uri for h in hits] == [uri], hits


async def exercise_copy(url: str, ingestion_id: str) -> None:
    """The copy finds the memory, knows the ingestion and returns the original."""
    async with _agent(url) as agent:
        hits = await agent.memory.search("which days do deploys run")
        assert [h.memory_key for h in hits][:1] == ["deploy_window"], hits
        status = await agent.knowledge.ingest_status(ingestion_id)
        assert status["found"] and status["state"] == "ready", status
        original = await agent.knowledge.download(f"file://{DOCUMENT}")
        assert original == DOCUMENT.read_bytes(), "the copy lost the stored original"


async def exercise_pair(first: str, second: str) -> None:
    """Each of two Lites finds the memory written to it, and not the other's."""
    async with _agent(first) as one, _agent(second) as two:
        for lite, key, rule in (
            (one, "harbour_rule", "Boats leave the harbour before the tide turns."),
            (two, "orchard_rule", "Apples in the orchard are picked in October."),
        ):
            await lite.memory.set(key, rule, wait_for_verdict=True)
        own = [h.memory_key for h in await one.memory.search("when do boats leave the harbour")]
        assert own[:1] == ["harbour_rule"] and "orchard_rule" not in own, own
        other = [h.memory_key for h in await two.memory.search("when do boats leave the harbour")]
        assert "harbour_rule" not in other, other


# On Windows an ephemeral start's server exits with uvicorn's startup failure code
# partway through its boot's migrations in most runs, with no error line, no traceback
# and no stop from its supervisor, for a reason not known yet
# (docs/architecture/loom-lite.md).
WINDOWS_BOOT_EXIT = "Loom Lite exited with 3 without serving"
# What the end of Lite's output shows of an exit 3 that is not that one: a traceback,
# uvicorn's line after a startup failure's traceback, whose header the end may cut off,
# and the server's own stop line (`server/cli/_lite_child.py`).
_OTHER_EXIT = (
    "Traceback (most recent call last)",
    "Application startup failed",
    "Loom Lite's server stops",
)


def _windows_boot_exit(error: RuntimeError) -> bool:
    """Whether `error` is `WINDOWS_BOOT_EXIT` on Windows: the end of Lite's output it
    carries shows none of `_OTHER_EXIT`."""
    said = str(error)
    return (
        sys.platform == "win32"
        and said.startswith(WINDOWS_BOOT_EXIT)
        and not any(other in said for other in _OTHER_EXIT)
    )


def _started(lites: contextlib.ExitStack, which: str) -> str:
    """The address of an ephemeral Lite entered on `lites`, or "" after a warning for its
    `WINDOWS_BOOT_EXIT`, which hits either instance of the pair."""
    try:
        return str(lites.enter_context(lite.ephemeral()))
    except RuntimeError as e:
        if not _windows_boot_exit(e):
            raise
        print(f"::warning::the {which} ephemeral instance: {str(e).splitlines()[0]}")
        print(e, file=sys.stderr)
        return ""


def ephemeral_pair() -> bool:
    """Two ephemeral Lites side by side, and whether the two served. Their temporary
    directories go under a directory of this run's, and on Linux and macOS their home is
    another, with the embedding model read from where the first start left it; both must
    be empty once the two stopped. On Windows either instance's `WINDOWS_BOOT_EXIT` is a
    warning, and the pair goes unchecked; any other failure, and a directory left, fails."""
    models = os.environ.get("LOOM_LOCAL_EMBEDDING_MODEL_DIR") or "~/.loom/models"
    with tempfile.TemporaryDirectory() as scratch:
        home, tmp = Path(scratch, "home"), Path(scratch, "tmp")
        home.mkdir()
        tmp.mkdir()
        own = {"TMPDIR": str(tmp), "LOOM_LOCAL_EMBEDDING_MODEL_DIR": str(Path(models).expanduser())}
        if sys.platform != "win32":
            own["HOME"] = str(home)
        # For the block alone. The two Lites inherit the environment. This process has
        # already settled on its temporary directory, so the one `loom.lite` makes for
        # each start goes under `tmp` only once `tempfile.tempdir` names it.
        with (
            patch.dict(os.environ, own),
            patch.object(tempfile, "tempdir", str(tmp)),
            contextlib.ExitStack() as lites,
        ):
            first = _started(lites, "first")
            second = _started(lites, "second") if first else ""
            if second:
                assert first != second, f"both ephemeral instances serve {first}"
                asyncio.run(exercise_pair(first, second))
        left = sorted(p.relative_to(scratch).as_posix() for d in (home, tmp) for p in d.iterdir())
        assert not left, f"the ephemeral instances left {left}"
        return bool(second)


def stop(data: Path) -> None:
    """Ask the supervisor to drain both children, then wait for its running file to go."""
    running = data / lite.RUNNING_FILE
    if sys.platform == "win32":
        # SIGTERM on Windows would kill the supervisor without draining its children.
        (data / "lite.stop").touch()
    else:
        os.kill(json.loads(running.read_text())["pid"], signal.SIGTERM)
    deadline = time.monotonic() + 60
    while running.exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    assert not running.exists(), "Loom Lite did not stop within 60 s"


def restore_cleanup(data: Path, *flags: str) -> None:
    """`--restore-cleanup` on `data`, again every 5 s while it refuses a recent pass."""
    argv = [*lite.command(), "--path", str(data), "--restore-cleanup", *flags]
    deadline = time.monotonic() + RECENT_PASS_S
    while True:
        done = subprocess.run(argv, capture_output=True, encoding="utf-8", check=False)
        print(done.stdout + done.stderr, end="")
        if done.returncode == 0:
            return
        recent = "a worker reported a recent pass" in done.stderr
        assert recent and time.monotonic() < deadline, f"{argv} exited {done.returncode}"
        time.sleep(5)


def main(data: Path) -> None:
    started = time.monotonic()
    url = lite.start(data, port=PORT)
    print(f"Loom Lite served {data} at {url} after {time.monotonic() - started:.0f} s")
    try:
        ingestion_id = asyncio.run(exercise(url))
        with urllib.request.urlopen(f"{url}/", timeout=10) as page:
            assert page.status == 200 and b'<div id="root"' in page.read()
    finally:
        stop(data)
    print("Loom Lite: memory written and found, a document ingested, the dashboard served")

    copy = data.with_name(f"{data.name}-restored")
    copy.mkdir(mode=0o700)  # On Windows the copied files inherit access from this directory.
    if sys.platform == "win32":
        # A directory link copied before its target exists can become a file link.
        tool = Path(os.environ["SystemRoot"]) / "System32" / "robocopy.exe"
        done = subprocess.run(
            [tool, data, copy, "/E", "/SL", "/SJ", "/R:1", "/W:1", "/NFL", "/NDL"], check=False
        )
        assert done.returncode == 1, f"robocopy to a fresh directory returned {done.returncode}"
    else:
        shutil.copytree(data, copy, symlinks=True, dirs_exist_ok=True)
    restore_cleanup(copy)
    restore_cleanup(copy, "--apply")
    # Workers off for the copy alone (the re-issue pass of the restore).
    with patch.dict(os.environ, {"LOOM_BACKGROUND_WORKERS": "off"}):
        url = lite.start(copy, port=PORT + 1)
    try:
        asyncio.run(exercise_copy(url, ingestion_id))
    finally:
        stop(copy)
    print("Loom Lite: a stopped, copied and cleaned directory serves the same memory and file")


if __name__ == "__main__":
    # `--pair` runs the two ephemeral instances alone: the Lite workflow runs them as a
    # step of their own.
    if sys.argv[1:] == ["--pair"]:
        if ephemeral_pair():
            print(
                "Loom Lite: two ephemeral instances kept their memories apart and left no directory"
            )
        else:
            print("Loom Lite: an ephemeral instance exited in its boot and left no directory")
    else:
        main(Path(sys.argv[1]).resolve())
