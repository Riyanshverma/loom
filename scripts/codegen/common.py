"""What the generators share: the repository root, name casing, the facts an
SDK table carries per op, ruff formatting, the atomic write, and the
write-or-check protocol for a generated file."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

if TYPE_CHECKING:
    from pydantic import BaseModel

    from server.core.refusals import Refusal
    from server.operations.base import Operation

ROOT = Path(__file__).resolve().parents[2]

_WORD_SPLIT = re.compile(r"[._\-+\s]+")
_NON_IDENT = re.compile(r"[^A-Za-z0-9_]")
# A Markdown code span: a run of backticks up to the next run of the same length.
CODE_SPAN = r"(?<!`)(?P<ticks>`+)(?!`).+?(?<!`)(?P=ticks)(?!`)"
_CODE_SPAN_OR_ANGLE = re.compile(rf"{CODE_SPAN}|<(?!\s)", re.DOTALL)


def pascal(name: str) -> str:
    """`memory.set_from_messages` → `MemorySetFromMessages`."""
    return "".join(p[:1].upper() + p[1:] for p in _WORD_SPLIT.split(name) if p)


def ident(name: str) -> str:
    """`name` with every non-identifier character replaced, never starting with a digit."""
    n = _NON_IDENT.sub("_", name)
    return f"_{n}" if n[:1].isdigit() else n


def prose(text: str) -> str:
    """`text` for a Markdown page: outside a code span, a `<` that no white space follows
    is written `&lt;`, so a placeholder such as `<id>` shows as written and opens no
    element. A backslash escapes nothing here: no description writes one before a `<`."""
    return _CODE_SPAN_OR_ANGLE.sub(lambda found: found[0] if found["ticks"] else "&lt;", text)


@dataclass(frozen=True)
class OpFacts:
    """The declared spec of one served op, as the SDK tables spell it."""

    name: str
    idempotent: bool
    role: str  # the role's name (viewer / writer / admin / org_admin), not its ordinal
    maturity: str
    budget_p99_ms: int
    audit: bool
    # Changes nothing a reader could observe (`Operation.read_only`): the SDKs
    # send it no Idempotency-Key, and the server keeps no replay for it.
    read_only: bool
    # `Operation.client_timeout_s`: the attempt timeout the TypeScript and Python SDKs give
    # the op while its caller set none, 0 for their default.
    client_timeout_s: int
    # A read whose `agent` defaults to "*": a client sends "*" there, not its own agent.
    every_agent: bool
    # `Operation.contract`: the op's contract number, 0 while its schema is not pinned.
    contract: int
    # `Operation.replays`: false where the server keeps no answer of a keyed call and a
    # resend under the same key runs the op again. A read-only op keeps none whatever it
    # declares.
    replays: bool

    @classmethod
    def of(cls, op: Operation) -> OpFacts:
        fields = op.input_model.model_fields
        agent = fields.get("agent")
        return cls(
            name=op.name,
            idempotent=bool(op.idempotent),
            role=op.required_role.name.lower(),
            maturity=op.maturity,
            budget_p99_ms=int(op.budget_p99_ms),
            audit=bool(op.audit),
            read_only=op.read_only,
            client_timeout_s=int(op.client_timeout_s),
            # Reads not addressed by key: under "*" a key reads the newest row of any agent,
            # where a named agent reads its own first, and a write would change that row.
            every_agent=op.read_only
            and "memory_key" not in fields
            and agent is not None
            and agent.default == "*",
            contract=op.contract,
            replays=bool(op.replays),
        )


# The request fields that ask an op to answer for another time.
_TIME_FIELDS = ("known_as_of", "as_of")
# A further request field that asks one op for a state other than today's: the answer
# to it carries the block too.
_OTHER_STATE_FIELDS = {"knowledge.get": ("revision",)}


def _sent_when_set(annotation: Any) -> bool:
    """Whether a client can tell a time field that was sent from one that was not by
    testing it for null. A string field whose empty value means now (the `as_of` of
    `tracker.duplicate_check`) cannot be told so: `""` is sent and asks for today."""
    return annotation is not str


def _is_coverage(annotation: Any) -> bool:
    from server.core.read_envelope import Coverage

    return annotation is Coverage or Coverage in get_args(annotation)


def past_time_ops() -> dict[str, tuple[tuple[str, ...], str]]:
    """Each served op whose answer carries the shared `Coverage` block, by name: the
    request fields that ask it for another time (`known_as_of`, `as_of`, `version`
    where the input also has `known_as_of`, and `revision` on `knowledge.get`) and the
    output field that holds the block.
    The block is found by its type, since other outputs use the name `coverage` for
    something else. Every client raises when a request sent one of the fields and the
    answer has no block whose `clock` is set: a server that did not read the time fields
    served today's state. `search.query` answers a present-time block, one without
    `clock`, on every request, so the block's presence alone proves nothing. An op whose
    output has no block is absent and keeps its `as_of` unchecked, and so is one whose
    only time field is a string that is empty for now."""
    from server.operations.registry import ALL_OPERATIONS

    out: dict[str, tuple[tuple[str, ...], str]] = {}
    for op in sorted(ALL_OPERATIONS, key=lambda o: o.name):
        asked = op.input_model.model_fields
        fields = [
            name
            for name in _TIME_FIELDS
            if name in asked and _sent_when_set(asked[name].annotation)
        ]
        block = next(
            (n for n, f in op.output_model.model_fields.items() if _is_coverage(f.annotation)),
            None,
        )
        if block is None or not fields:
            continue
        if "known_as_of" in fields and "version" in asked:
            fields.append("version")
        fields += [name for name in _OTHER_STATE_FIELDS.get(op.name, ()) if name in asked]
        out[op.name] = (tuple(fields), block)
    return out


def every_agent_ops() -> list[str]:
    """The names of the served ops whose `agent` defaults to every agent's rows
    (`OpFacts.every_agent`), sorted."""
    from server.operations.registry import ALL_OPERATIONS

    return sorted(op.name for op in ALL_OPERATIONS if OpFacts.of(op).every_agent)


def session_content_ops() -> list[str]:
    """The names of the served ops the registry marks `session_content`, sorted: the
    ops a client that holds a session protection store refuses to send on its own once
    the store reads protected."""
    from server.operations.registry import ALL_OPERATIONS

    return sorted(op.name for op in ALL_OPERATIONS if op.session_content)


def stores_content_ops() -> list[str]:
    """The names of the served ops the registry marks `stores_content`, sorted: the
    writes a client built to require labelled writes sends only once the server reports
    them enforced."""
    from server.operations.registry import ALL_OPERATIONS

    return sorted(op.name for op in ALL_OPERATIONS if op.stores_content)


def reason_classes(rows: Sequence[Refusal] | None = None) -> dict[str, str]:
    """Each refusal reason with an SDK class of its own (`server.core.refusals`), with that
    class, sorted by reason. A class extends the class of one code, so a row whose code is
    another raises ValueError: the SDKs would raise a class the code does not answer."""
    from server.core.refusals import REFUSALS, SDK_CLASS_CODES

    out: dict[str, str] = {}
    for row in REFUSALS if rows is None else rows:
        if not row.sdk_class:
            continue
        if SDK_CLASS_CODES[row.sdk_class] != row.code:
            raise ValueError(f"{row.reason}: {row.sdk_class} cannot carry code {row.code}")
        out[row.reason] = row.sdk_class
    return dict(sorted(out.items()))


# How `APPLIED_FIELDS` writes a field of each item of a request's `entries` list.
_EACH_ENTRY = "entries[]."


def _entry_model(op: Operation) -> type[BaseModel]:
    """The model of each item of the op's `entries` request field."""
    from pydantic import BaseModel

    entries = op.input_model.model_fields.get("entries")
    if entries is not None:
        for arg in get_args(entries.annotation):
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                return arg
    raise ValueError(f"APPLIED_FIELDS: {op.name} has no `entries` list of models")


def mcp_tool_ops() -> dict[str, str]:
    """Each tool name a deployment's MCP listing may carry, with the op it calls, sorted by
    tool name: every op that is not hidden from MCP, the code upload tools included,
    which a deployment may serve. `loom_op` names its op per call and `loom_activate`
    calls none, so neither has an entry. The SDK tool helpers read it to check a call's
    applied fields."""
    from server.operations.registry import ALL_OPERATIONS
    from server.operations.toolsets import hidden_from_mcp

    return dict(
        sorted(
            (op.mcp_tool_name, op.name)
            for op in ALL_OPERATIONS
            if not hidden_from_mcp(op.name, code_upload_tools=True)
        )
    )


def loom_op_help() -> list[str]:
    """The `op` values a `loom_op` call reads as a help call, which runs no op, sorted. The
    SDK tool helpers add no scope to such a call and check nothing it answers."""
    from server.transport.mcp_op import LOOM_OP_HELP_NAMES

    return sorted(LOOM_OP_HELP_NAMES)


def no_default_namespace_ops() -> list[str]:
    """The ops an MCP call that names no namespace is given none for, sorted: those MCP
    fills no default namespace into (`arg_check.fills_namespace`), and the op `loom_search`
    runs, which reads the caller's home and own namespaces and drops one a call names
    (`mcp_auth._screen_tool_call`). The SDK tool helpers add the Agent's namespace to a call
    of any other op they know: a newer op's fill is the server's to decide."""
    from server.operations.registry import ALL_OPERATIONS
    from server.transport.arg_check import fills_namespace
    from server.transport.mcp_call import SEARCH_OP

    unfilled = {op.name for op in ALL_OPERATIONS if not fills_namespace(op.name)}
    return sorted(unfilled | {SEARCH_OP})


def mcp_agent_aliases() -> dict[str, str]:
    """The MCP client names the server takes as another agent id, each with that id,
    sorted (`mcp_identity.CLIENT_AGENT_ALIASES`). The SDK tool helpers fold an Agent's
    name with it as the server folds the connection's client name."""
    from server.transport.mcp_identity import CLIENT_AGENT_ALIASES

    return dict(sorted(CLIENT_AGENT_ALIASES.items()))


def mcp_agent_max_chars() -> int:
    """The longest agent id the server makes of an MCP client name."""
    from server.transport.mcp_identity import AGENT_MAX_CHARS

    return AGENT_MAX_CHARS


def toolset_max_chars() -> int:
    """The longest toolset value a token mint takes."""
    from server.operations.toolsets import TOOLSET_MAX_CHARS

    return TOOLSET_MAX_CHARS


def reply_chars_max() -> int:
    """The largest `reply_chars` a call or an MCP connection may send."""
    from server.operations.reply_shape import REPLY_CHARS_WIRE_MAX

    return REPLY_CHARS_WIRE_MAX


def contract_fields(op: Operation) -> tuple[str, ...]:
    """The request fields of an op with a contract that a server a release behind names
    in `ignored_args`, sorted: every top-level input field but those `ignored_args` never
    names (the identity and transport keys, `arguments.CARRIED_KEYS`) and those marked
    deprecated, which a server accepts and may name while they go. A required field stays:
    a server a contract behind does not know one that a contract rise added, and names it."""
    from server.operations.arguments import CARRIED_KEYS, wire_fields

    return tuple(
        sorted(
            name
            for name, info in wire_fields(op.input_model).items()
            if not info.deprecated and name not in CARRIED_KEYS
        )
    )


def applied_fields() -> dict[str, dict[str, str]]:
    """`server.operations.applied_fields.APPLIED_FIELDS`, checked against the registry:
    each op is served, each field is one of its input's (`entries[].f` one of each
    entry's), each proof is one of its output's, and a field of each entry names a proof,
    since a server that does not know it drops it without naming it. ValueError names the
    first entry that is not so, and the first field of `UNCHECKED_CONTRACT_FIELDS` that is
    not one of the `contract_fields` of an op with a contract, that its row checks, or that
    gives no reason. After the table's rows, every op whose input takes `ReplyResume` gets
    `reply_offset` with no proof (a continuation a server a release behind serves from the
    start names it in `ignored_args`), every content read (`Operation.returns_content`)
    gets `"audience": "audience"` (its answer echoes the audience it was read for), and
    every op with a contract gets each of its `contract_fields` the row does not hold and
    `UNCHECKED_CONTRACT_FIELDS` does not name, with no proof: a server a release behind
    names a field of a pinned op it does not know in `ignored_args`, so a client raises for
    every such field that went unapplied, whatever the server table says."""
    from server.operations.applied_fields import APPLIED_FIELDS, UNCHECKED_CONTRACT_FIELDS
    from server.operations.content import returns_content
    from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
    from server.operations.reply_shape import ReplyResume

    for name, fields in APPLIED_FIELDS.items():
        op = OPERATIONS_BY_NAME.get(name)
        if op is None:
            raise ValueError(f"APPLIED_FIELDS: no op is named {name}")
        for field, proof in fields.items():
            model, key = op.input_model, field
            if field.startswith(_EACH_ENTRY):
                if not proof:
                    raise ValueError(f"APPLIED_FIELDS: {name} {field} names no proof field")
                model, key = _entry_model(op), field.removeprefix(_EACH_ENTRY)
            if key not in model.model_fields:
                raise ValueError(f"APPLIED_FIELDS: {name} takes no request field {field}")
            if proof and proof not in op.output_model.model_fields:
                raise ValueError(f"APPLIED_FIELDS: {name} answers no field {proof}")
    for name, fields in UNCHECKED_CONTRACT_FIELDS.items():
        where, op = "UNCHECKED_CONTRACT_FIELDS:", OPERATIONS_BY_NAME.get(name)
        if op is None or not op.contract:
            raise ValueError(f"{where} {name} is no op with a contract")
        for field, reason in fields.items():
            if field not in contract_fields(op):
                raise ValueError(f"{where} {name} has no contract field {field}")
            if field in APPLIED_FIELDS.get(name, {}):
                raise ValueError(f"{where} APPLIED_FIELDS checks {name} {field}")
            if not reason:
                raise ValueError(f"{where} {name} {field} gives no reason")
    table = {name: dict(fields) for name, fields in APPLIED_FIELDS.items()}
    for op in sorted(ALL_OPERATIONS, key=lambda op: op.name):
        if issubclass(op.input_model, ReplyResume):
            table.setdefault(op.name, {})["reply_offset"] = ""
        if returns_content(op):
            table.setdefault(op.name, {})["audience"] = "audience"
        if op.contract:
            row = table.setdefault(op.name, {})
            unchecked = UNCHECKED_CONTRACT_FIELDS.get(op.name, {})
            for field in contract_fields(op):
                if field not in unchecked:
                    row.setdefault(field, "")
    return table


def running_checkout() -> Path | None:
    """The checkout whose scripts/ or schemas/ holds the running script, or
    None when the entry point is not a repository script (pytest, python -c)."""
    main = getattr(sys.modules.get("__main__"), "__file__", None)
    if not main:
        return None
    script = Path(main).resolve()
    for d in script.parents:
        if (d / "scripts" / "__init__.py").is_file() and (d / "server" / "__init__.py").is_file():
            return d if script.relative_to(d).parts[0] in ("scripts", "schemas") else None
    return None


def refuse_foreign_checkout() -> None:
    """Exit when the running script's checkout is not the one this module (and
    so every generated path) belongs to: a script run by file path from one
    checkout that imported another's `scripts` package (an editable install)
    would write that other checkout's files from its code."""
    run = running_checkout()
    if run is not None and run != ROOT:
        raise SystemExit(
            f"refusing to write: {sys.modules['__main__'].__file__} belongs to {run}, but "
            f"`scripts` was imported from {ROOT}. Put {run} first on sys.path "
            f"(run it as `python -m` from {run}, or with PYTHONPATH={run})."
        )


def write_atomic(path: Path, data: bytes) -> bool:
    """Replace `path` with `data` through a sibling temporary file, so a reader
    never sees a half-written file. Returns False, writing nothing, when the
    file already holds `data`. An existing file keeps its mode. Refuses to
    write for a script of another checkout (`refuse_foreign_checkout`)."""
    refuse_foreign_checkout()
    if path.is_file() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return True


def ruff_format(text: str, stdin_filename: str) -> str:
    """`text` formatted by `ruff format` under the repository's config, as if
    it were the file `stdin_filename` (relative to the root). Tries the running
    interpreter's ruff, then one on PATH; raises when neither runs, so a
    generator never writes or compares unformatted text."""
    candidates: list[list[str]] = [[sys.executable, "-m", "ruff"]]
    exe = shutil.which("ruff")
    if exe:
        candidates.append([exe])
    for base in candidates:
        try:
            res = subprocess.run(
                [*base, "format", "--stdin-filename", stdin_filename, "-"],
                input=text,
                capture_output=True,
                text=True,
                check=True,
                cwd=str(ROOT),
            )
        except (OSError, subprocess.CalledProcessError):
            continue
        return res.stdout
    raise RuntimeError(f"ruff format failed for {stdin_filename}: install the dev extras")


def _unchanged(text: str) -> str:
    return text


@dataclass(frozen=True)
class GeneratedFile:
    """A checked-in file a generator owns. `normalise` is applied to both
    sides before `--check` compares them."""

    path: Path
    command: str  # how to regenerate it
    normalise: Callable[[str], str] = _unchanged

    @property
    def display(self) -> str:
        try:
            return self.path.resolve().relative_to(ROOT).as_posix()
        except ValueError:
            return str(self.path)

    def is_current(self, text: str) -> bool:
        current = self.path.read_text(encoding="utf-8") if self.path.exists() else ""
        return self.normalise(current) == self.normalise(text)

    def sync(self, text: str, *, check: bool) -> int:
        """`check`: 1 when the file differs from `text`, and never writes.
        Otherwise write `text` when its bytes differ from the file's."""
        if check:
            if not self.is_current(text):
                print(f"{self.display} is stale: run {self.command}", file=sys.stderr)
                return 1
            print(f"{self.display} is current")
            return 0
        if write_atomic(self.path, text.encode("utf-8")):
            print(f"wrote {self.display} ({text.count(chr(10))} lines)")
        else:
            print(f"{self.display} is current")
        return 0


def generator_main(
    doc: str | None, target: GeneratedFile, build: Callable[[], str], argv: list[str] | None
) -> int:
    """The command line every single-file generator shares: `--check`, `--out`."""
    ap = argparse.ArgumentParser(
        description=doc, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--check", action="store_true", help="exit 1 when the file is stale")
    ap.add_argument("--out", type=Path, default=target.path, help=f"default {target.display}")
    args = ap.parse_args(argv)
    return replace(target, path=args.out).sync(build(), check=args.check)
