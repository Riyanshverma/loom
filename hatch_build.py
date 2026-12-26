"""The server wheel's build hook: the files the server reads at runtime, in the
checkout's layout under `server/_shipped/` (`server.core.paths.SHIPPED_ROOT`), and the
reference extractor (`loom_extractor`) beside the `server` package, so that an installed
wheel runs on its own: Loom Lite (`clickhouse-loom-lite`) is this wheel.

A file that is absent is left out: the image builds this wheel from `server/` alone
and runs the server from its own copy of the checkout. A direct wheel build
(`uv build --wheel`) under `LOOM_WHEEL_SHIPPED=require` fails on an absent file (an
unbuilt dashboard, say). An editable install reads the checkout in place.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

# Where the wheel puts them: `server.core.paths` reads them from there.
DESTINATION = "server/_shipped"
SHIPPED = (
    "schemas/migrations",
    "schemas/pg_migrations",
    "schemas/router_migrations",
    "schemas/content_migrations",
    "schemas/schema.sql",
    "frontend/dist",
    "scripts/scip_harness",
    "skills/loom",
    "bench/fixtures/code_calibration_probes.jsonl",
    # the code hook on its own, for a client that runs no Loom plugin
    "integrations/code-hook",
)
EXTRACTOR = "extractor/loom_extractor"
# The transcriber's bundled clip, which the server wheel, without the transcriber's
# runtimes, never reads.
EXTRACTOR_SKIPPED = frozenset({"fixtures"})
# The pages help.search reads: Markdown under docs/, outside these directories and
# hidden ones (server/help/app/docs.py `_SKIPPED_DIRS`).
DOCS_SKIPPED = frozenset({"development", "dist", "node_modules"})


def files(path: Path, *, skipped: frozenset[str] = frozenset(), suffix: str = "") -> list[Path]:
    """The files at or under `path`, without bytecode caches, hidden directories or
    the `skipped` ones; only those ending in `suffix` when it is given."""
    if path.is_file():
        return [path]
    found = []
    for parent, dirs, names in path.walk():
        dirs[:] = sorted(
            d for d in dirs if not d.startswith(".") and d != "__pycache__" and d not in skipped
        )
        found += [
            parent / n for n in sorted(names) if n.endswith(suffix) and not n.endswith(".pyc")
        ]
    return found


class ShippedFiles(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if version == "editable":
            return
        root = Path(self.root)
        required = os.environ.get("LOOM_WHEEL_SHIPPED") == "require"
        include: dict[str, str] = build_data["force_include"]
        found = {rel: files(root / rel) for rel in SHIPPED if (root / rel).exists()}
        if (root / "docs").is_dir():
            found["docs"] = files(root / "docs", skipped=DOCS_SKIPPED, suffix=".md")
        for file in (f for group in found.values() for f in group):
            include[str(file)] = f"{DESTINATION}/{file.relative_to(root).as_posix()}"
        # `loom lite` runs it as `python -m loom_extractor`.
        extractor = root / "extractor"
        if (extractor / "loom_extractor").is_dir():
            found[EXTRACTOR] = files(extractor / "loom_extractor", skipped=EXTRACTOR_SKIPPED)
            for file in found[EXTRACTOR]:
                include[str(file)] = file.relative_to(extractor).as_posix()
        missing = [rel for rel in (*SHIPPED, "docs", EXTRACTOR) if rel not in found]
        if required and missing:
            raise RuntimeError(f"LOOM_WHEEL_SHIPPED=require: missing {', '.join(missing)}")
