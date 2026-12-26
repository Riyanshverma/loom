"""A statement's text as telemetry: its shape digest (appended to
`log_comment` when `ch_log_comment_statement_digest` is on) and the opt-in
capture of every executed statement for the analyzer corpus."""

from __future__ import annotations

import hashlib
import json
import logging
import re

log = logging.getLogger(__name__)


_DIGEST_HEAD_CHARS = 200
_DIGEST_WS = re.compile(r"\s+")
# Quoted strings, then numbers (a vector literal is thousands of them): the
# shape of a statement is what remains once its literals are masked.
_STRING = r"'(?:[^'\\]|\\.)*'"
_DIGEST_LITERALS = re.compile(_STRING + r"|-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b")
# A `--` comment, or a quoted string kept as it is, so a `--` inside one starts no
# comment. An apostrophe in a comment would otherwise open a literal that runs into the
# rest of the statement, and two statements that differ there would share a shape.
_COMMENTS = re.compile(f"({_STRING})" + r"|--[^\n]*")


def _flat(sql: str) -> str:
    return _DIGEST_WS.sub(" ", str(sql or "")).strip()


def masked_statement(sql: str) -> str:
    """The statement without its `--` comments, whitespace collapsed, with string and
    numeric literals masked: the text its shape hashes."""
    bare = _COMMENTS.sub(lambda m: m.group(1) or "", str(sql or ""))
    return _DIGEST_LITERALS.sub("?", _flat(bare))


def statement_shape(sql: str) -> str:
    """`sql:<shape12>`: a 12-hex sha1 of `masked_statement(sql)`, so it holds no
    literal. Two searches with different query vectors share a shape; two
    statements that differ in their SELECT list or joins do not."""
    return "sql:" + hashlib.sha1(masked_statement(sql).encode("utf-8")).hexdigest()[:12]


def statement_digest(sql: str) -> str:
    """`statement_shape(sql)` then the first 200 characters, whitespace collapsed."""
    return f"{statement_shape(sql)} {_flat(sql)[:_DIGEST_HEAD_CHARS]}"


def capture_statement(sql: str, path: str) -> None:
    """Append one JSON line per executed statement to `path`
    (`LOOM_CH_CAPTURE_STATEMENTS`) — `digest` and the text — so an acceptance run
    feeds the analyzer corpus the shapes production actually executes. A write
    failure never fails the statement."""
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"digest": statement_digest(sql), "sql": sql}) + "\n")
    except OSError as exc:  # pragma: no cover - a full disk is not a query failure
        log.debug("statement capture skipped: %s", exc)


__all__ = ["capture_statement", "masked_statement", "statement_digest", "statement_shape"]
