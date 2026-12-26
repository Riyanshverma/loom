"""Generate the TypeScript SDK's operation table and wire types from the
server's operation registry.

Every `Operation` in `server.operations.registry.ALL_OPERATIONS` declares a Pydantic
input and output model. This script turns those into
`sdk/typescript/src/generated/ops.ts`: one TypeScript interface per model
(shared `$defs` hoisted once), an `OPS` table (each op's name, group, method,
role, idempotency, maturity, latency budget, audit and read-only flags, client
timeout, the time and coverage fields of an op that answers for another time, and
the request fields a client checks were applied with their proof fields), and an
`OpMap` type that binds the two so `client.call("memory.search", input)` is typed
end to end. The TypeScript client never hand-maintains a shape: what the server
serves is what the SDK types. Beside them go the tables the toolset helper shares with
the Python SDK: the status of each code Python maps to its class by code, and the
writes Python stamps a run into.

    python scripts/codegen/sdk_ts_gen.py           # write the file
    python scripts/codegen/sdk_ts_gen.py --check   # exit 1 when the file is stale (CI)

JSON Schema → TypeScript rules (the subset Pydantic v2 emits here):
  string/integer/number/boolean/null → string/number/boolean/null
  enum / const                      → literal union
  anyOf                             → union (a `{type: null}` member → `| null`)
  array (items)                     → T[]; prefixItems → tuple
  object (properties)               → interface / inline object; required set
                                      drives `?`; additionalProperties → Record
  $ref → #/$defs/Name               → hoisted named type
Type names: `<Op>Input` / `<Op>Output` for a model one op uses; the Pydantic
class name for a model several ops share, and for its `$defs` references, so
a name never depends on which op sorts first.
  format date-time / date           → string (documented in a comment)
  Any / unconstrained               → unknown
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "sdk" / "python"):  # run as a file; the SDK from this checkout
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from scripts.codegen.common import (  # noqa: E402
    GeneratedFile,
    OpFacts,
    applied_fields,
    generator_main,
    ident,
    loom_op_help,
    mcp_agent_aliases,
    mcp_agent_max_chars,
    mcp_tool_ops,
    no_default_namespace_ops,
    pascal,
    past_time_ops,
    reason_classes,
    reply_chars_max,
    stores_content_ops,
    toolset_max_chars,
)

COMMAND = "python scripts/codegen/sdk_ts_gen.py"


def _camel(name: str) -> str:
    p = pascal(name)
    return p[:1].lower() + p[1:]


def _quote_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", key) else json.dumps(key)


def _declaration(name: str, body: str) -> str:
    if body.startswith("{"):
        return f"export interface {name} {body}"
    return f"export type {name} = {body};"


class Emitter:
    """Collects hoisted type declarations; renders inline types otherwise."""

    def __init__(self, names: dict[str, str] | None = None) -> None:
        self.decls: dict[str, str] = {}  # ts name -> declaration body
        self._by_hash: dict[str, str] = {}  # schema hash -> ts name
        self._defs: dict[str, dict[str, Any]] = {}
        self._names = names or {}  # model class name -> ts name

    # -- naming -------------------------------------------------------------
    def _unique_name(self, wanted: str, schema: dict[str, Any]) -> str:
        # `$defs` is the envelope a top-level schema carries, not the model:
        # a model reached as a `$ref` elsewhere hashes the same.
        body = {k: v for k, v in schema.items() if k != "$defs"}
        h = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:10]
        if h in self._by_hash:
            return self._by_hash[h]
        name = wanted
        n = 2
        while name in self.decls and self.decls[name] != "":
            # a different schema already owns this name
            name = f"{wanted}{n}"
            n += 1
        self._by_hash[h] = name
        return name

    # -- entry points ---------------------------------------------------------
    def declare(self, name: str, schema: dict[str, Any]) -> str:
        """Declare `schema` under `name` (an interface when it is an object),
        hoisting its `$defs`. Returns the TS name used."""
        self._defs = dict(schema.get("$defs") or {})
        body = self.render(schema)
        final = self._unique_name(name, schema)
        if final not in self.decls:
            self.decls[final] = _declaration(final, body)
        return final

    def _declare_def(self, ref: str) -> str:
        key = ref.split("/")[-1]
        schema = self._defs.get(key)
        if schema is None:
            return "unknown"
        final = self._unique_name(self._names.get(key) or ident(pascal(key)), schema)
        if final not in self.decls:
            self.decls[final] = ""  # reserve: a recursive $ref renders the name
            self.decls[final] = _declaration(final, self.render(schema))
        return final

    # -- rendering ------------------------------------------------------------
    def render(self, s: Any, *, indent: int = 0) -> str:
        if not isinstance(s, dict):
            return "unknown"
        if "$ref" in s:
            return self._declare_def(str(s["$ref"]))
        if "const" in s:
            return json.dumps(s["const"])
        if "enum" in s:
            vals = [json.dumps(v) for v in s["enum"]]
            return " | ".join(vals) if vals else "never"
        if "anyOf" in s or "oneOf" in s:
            members = s.get("anyOf") or s.get("oneOf") or []
            parts: list[str] = []
            for m in members:
                r = self.render(m, indent=indent)
                if r not in parts:
                    parts.append(r)
            return " | ".join(parts) if parts else "unknown"
        if "allOf" in s:
            members = s["allOf"]
            if len(members) == 1:
                return self.render(members[0], indent=indent)
            return " & ".join(self.render(m, indent=indent) for m in members)
        t = s.get("type")
        if isinstance(t, list):
            return " | ".join(self.render({**s, "type": x}, indent=indent) for x in t)
        if t == "string":
            return "string"
        if t in ("integer", "number"):
            return "number"
        if t == "boolean":
            return "boolean"
        if t == "null":
            return "null"
        if t == "array":
            if "prefixItems" in s:
                return (
                    "[" + ", ".join(self.render(i, indent=indent) for i in s["prefixItems"]) + "]"
                )
            inner = self.render(s.get("items", {}), indent=indent)
            return f"Array<{inner}>" if (" " in inner or "|" in inner) else f"{inner}[]"
        if t == "object" or "properties" in s:
            props = s.get("properties") or {}
            required = set(s.get("required") or [])
            addl = s.get("additionalProperties")
            if not props:
                if isinstance(addl, dict):
                    return f"Record<string, {self.render(addl, indent=indent)}>"
                return "Record<string, unknown>"
            pad = "  " * (indent + 1)
            lines = ["{"]
            for key, sub in props.items():
                doc = str(sub.get("description") or "").strip()
                if doc:
                    doc1 = doc.split("\n")[0][:160]
                    lines.append(f"{pad}/** {doc1} */")
                opt = "" if key in required else "?"
                fmt = sub.get("format")
                ts = self.render(sub, indent=indent + 1)
                note = f" // {fmt}" if fmt in ("date-time", "date") else ""
                lines.append(f"{pad}{_quote_key(key)}{opt}: {ts};{note}")
            if isinstance(addl, dict):
                lines.append(f"{pad}[key: string]: {self.render(addl, indent=indent + 1)};")
            lines.append("  " * indent + "}")
            return "\n".join(lines)
        return "unknown"


def _ts_bool(value: bool) -> str:
    return "true" if value else "false"


def _literal(node: ast.expr | None) -> Any:
    return node.value if isinstance(node, ast.Constant) else None


def _answered(node: ast.AST) -> tuple[Any, Any]:
    """The code and the status `node` answers with: an error class's `code` and
    `status_code`, or an `HTTPException`'s `status_code` and the `"code"` of its `detail`
    dict; Nones for any other node."""
    if isinstance(node, ast.ClassDef):
        bound: dict[str, Any] = {}
        value: ast.expr | None
        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target, value = stmt.targets[0], stmt.value
            elif isinstance(stmt, ast.AnnAssign):
                target, value = stmt.target, stmt.value
            else:
                continue
            if isinstance(target, ast.Name):
                bound[target.id] = _literal(value)
        return bound.get("code"), bound.get("status_code")
    if not isinstance(node, ast.Call):
        return None, None
    func = node.func
    called = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
    if called != "HTTPException":
        return None, None
    given = {k.arg: k.value for k in node.keywords}
    detail = given.get("detail")
    entries = zip(detail.keys, detail.values, strict=True) if isinstance(detail, ast.Dict) else ()
    code = next((_literal(v) for k, v in entries if _literal(k) == "code"), None)
    return code, _literal(given.get("status_code"))


def code_statuses() -> dict[str, int]:
    """The status the server answers each code with that the Python SDK maps to its class
    by code (`loom.errors.ERROR_CODES`), sorted by code. An MCP refusal names a code and
    no status: read at this status, it gets the class Python raises. Read from the source
    under server/, so no module needs importing: the `status_code` of the error class that
    declares the code, else the status of each `HTTPException` whose `detail` names it. A
    code answered at no status, or by no class and at two, fails the build."""
    from loom.errors import ERROR_CODES

    by_class: defaultdict[str, set[int]] = defaultdict(set)
    by_exception: defaultdict[str, set[int]] = defaultdict(set)
    named = re.compile("|".join(re.escape(json.dumps(code)) for code in ERROR_CODES))
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if not named.search(text):  # server/ is large: only a module naming a code is parsed
            continue
        for node in ast.walk(ast.parse(text)):
            code, status = _answered(node)
            if code in ERROR_CODES and isinstance(status, int):
                (by_class if isinstance(node, ast.ClassDef) else by_exception)[code].add(status)
    statuses: dict[str, int] = {}
    for code in sorted(ERROR_CODES):
        answered = by_class.get(code) or by_exception.get(code) or set()
        if len(answered) != 1:
            raise SystemExit(
                f"CODE_STATUS: the server answers {code} at {sorted(answered) or 'no status'}; "
                "an error class that declares the code and its status_code names the one"
            )
        (statuses[code],) = answered
    return statuses


def run_write_ops() -> list[str]:
    """The writes the Python SDK stamps a run into when their body names none
    (`loom.run.AMBIENT_WRITE_PATHS`), sorted."""
    from loom.run import AMBIENT_WRITE_PATHS

    return sorted(path.removeprefix("/v1/") for path in AMBIENT_WRITE_PATHS)


def build() -> str:
    from server.operations.registry import ALL_OPERATIONS

    ops = sorted(ALL_OPERATIONS, key=lambda o: o.name)
    uses = Counter(m for op in ops for m in (op.input_model, op.output_model))
    names: dict[str, str] = {}
    for op in ops:
        for suffix, model in (("Input", op.input_model), ("Output", op.output_model)):
            shared = uses[model] > 1
            names[model.__name__] = model.__name__ if shared else f"{pascal(op.name)}{suffix}"
    em = Emitter(names)
    rows: list[tuple[OpFacts, str, str]] = []  # (facts, input type, output type)
    for op in ops:
        inputs = op.input_model.model_json_schema()
        if op.name == "conflicts.list":
            # The server accepts the cursor's decimal text. A JS number rounds a UInt64.
            inputs["properties"]["before_version"]["anyOf"].insert(1, {"type": "string"})
        in_name = em.declare(names[op.input_model.__name__], inputs)
        out_name = em.declare(names[op.output_model.__name__], op.output_model.model_json_schema())
        rows.append((OpFacts.of(op), in_name, out_name))
    lines: list[str] = [
        "// GENERATED by scripts/codegen/sdk_ts_gen.py from server.operations.registry.ALL_OPERATIONS — do not edit.",  # noqa: E501
        f"// Regenerate: {COMMAND}   (CI: --check)",
        "// Dates ride the wire as ISO-8601 strings (Pydantic date-time / date); see the // notes.",
        "/* eslint-disable */",
        "",
    ]
    for decl in em.decls.values():
        lines += [decl, ""]
    lines += [
        "/** One served operation; the HTTP path is `/v1/${name}`. */",
        "export interface OpSpec {",
        "  readonly name: OpName;",
        "  readonly group: string;",
        "  readonly method: string;",
        "  readonly idempotent: boolean;",
        "  readonly role: string;",
        '  readonly maturity: "stable" | "experimental" | "";',
        "  /** The op's contract number (`Operation.contract`); absent while its schema is not pinned. */",  # noqa: E501
        "  readonly contract?: number;",
        "  readonly budgetP99Ms: number;",
        "  readonly audit: boolean;",
        "  readonly readOnly: boolean;",
        "  /** The attempt timeout while the caller set none (`Operation.client_timeout_s`). */",
        "  readonly clientTimeoutMs?: number;",
        '  /** The op\'s `agent` defaults to every agent\'s rows (`"*"`): `Agent.call` sends `"*"` there, not its own name, unless the caller names an agent. */',  # noqa: E501
        "  readonly everyAgent?: boolean;",
        "  /** `false`: the server keeps no answer of a keyed call (`Operation.replays`), so a resend under the same key runs the op again; absent, it keeps one unless the op is read-only. */",  # noqa: E501
        "  readonly replays?: false;",
        "  /** The request fields that ask the op for another time; set where the answer carries `coverageField`. */",  # noqa: E501
        "  readonly timeFields?: readonly string[];",
        "  /** The answer field that holds the coverage block of an answer for another time. */",
        "  readonly coverageField?: string;",
        '  /** Request fields a client checks were applied, each with the answer field that proves it (`""`: `ignored_args` alone tells); `entries[].<name>` is a field of each entry. */',  # noqa: E501
        "  readonly appliedFields?: Readonly<Record<string, string>>;",
        "  /** The op stores content under a label the server computes: a client built with `requireWriteLabels` sends it only once the server reports labels enforced. */",  # noqa: E501
        "  readonly storesContent?: true;",
        "}",
        "",
        "export type OpName =",
    ]
    lines += [f"  | {json.dumps(f.name)}" for f, _, _ in rows]
    lines[-1] += ";"
    lines += [
        "",
        "/** Input/output type per operation; `call(name, input)` is typed through this map. */",
        "export interface OpMap {",
    ]
    lines += [
        f"  {json.dumps(f.name)}: {{ input: {in_name}; output: {out_name} }};"
        for f, in_name, out_name in rows
    ]
    lines += ["}", "", "export const OPS: readonly OpSpec[] = ["]
    past_time = past_time_ops()
    applied = applied_fields()
    stores = set(stores_content_ops())
    for f, _, _ in rows:
        group, _, method = f.name.partition(".")
        fields = ", ".join(
            [
                f"name: {json.dumps(f.name)}",
                f"group: {json.dumps(group)}",
                f"method: {json.dumps(_camel(method))}",
                f"idempotent: {_ts_bool(f.idempotent)}",
                f"role: {json.dumps(f.role)}",
                f"maturity: {json.dumps(f.maturity)}",
                *([f"contract: {f.contract}"] if f.contract else []),
                f"budgetP99Ms: {f.budget_p99_ms}",
                f"audit: {_ts_bool(f.audit)}",
                f"readOnly: {_ts_bool(f.read_only)}",
                *([f"clientTimeoutMs: {f.client_timeout_s * 1000}"] if f.client_timeout_s else []),
                *(["everyAgent: true"] if f.every_agent else []),
                *([] if f.replays else ["replays: false"]),
                *(
                    [
                        f"timeFields: {json.dumps(list(past_time[f.name][0]))}",
                        f"coverageField: {json.dumps(past_time[f.name][1])}",
                    ]
                    if f.name in past_time
                    else []
                ),
                *([f"appliedFields: {json.dumps(applied[f.name])}"] if f.name in applied else []),
                *(["storesContent: true"] if f.name in stores else []),
            ]
        )
        lines.append(f"  {{ {fields} }},")
    lines += [
        "] as const;",
        "",
        "export const OP_BY_NAME: Readonly<Record<OpName, OpSpec>> = Object.fromEntries(",
        "  OPS.map((o) => [o.name, o]),",
        ") as Readonly<Record<OpName, OpSpec>>;",
        "",
        # The table's length, not a written number: every new op would rewrite that line,
        # so two changes that each add one would merge cleanly into a count one short.
        "export const GENERATED_OP_COUNT = OPS.length;",
        "",
        "/** Each tool an MCP listing may carry, with the op it calls (`loom_op` names its op per call). */",  # noqa: E501
        "export const MCP_TOOL_OPS: Readonly<Record<string, OpName>> = {",
        *[f"  {json.dumps(tool)}: {json.dumps(op)}," for tool, op in mcp_tool_ops().items()],
        "};",
        "",
        "/** The `op` values a `loom_op` call reads as a help call, which runs no op. */",
        f"export const LOOM_OP_HELP: ReadonlySet<string> = new Set({json.dumps(loom_op_help())});",
        "",
        "/**",
        " * The ops an MCP call that names no namespace is given none for: a code op's comes from",
        " * the connection's code scope, a tracker op names its index, and a search reads the",
        " * caller's home and own namespaces.",
        " */",
        "export const NO_DEFAULT_NAMESPACE_OPS: ReadonlySet<string> = new Set([",
        *[f"  {json.dumps(name)}," for name in no_default_namespace_ops()],
        "]);",
        "",
        "/** The MCP client names the server takes as another agent id, with that id. */",
        "export const MCP_AGENT_ALIASES: ReadonlyMap<string, string> = new Map([",
        *[
            f"  [{json.dumps(name)}, {json.dumps(agent)}],"
            for name, agent in mcp_agent_aliases().items()
        ],
        "]);",
        "",
        "/** The longest agent id the server makes of an MCP client name. */",
        f"export const MCP_AGENT_MAX_CHARS = {mcp_agent_max_chars()};",
        "",
        "/** The largest `reply_chars` a call or an MCP connection may send. */",
        f"export const REPLY_CHARS_MAX = {reply_chars_max():_};",
        "",
        "/** The longest toolset value a token mint takes. */",
        f"export const TOOLSET_MAX_CHARS = {toolset_max_chars()};",
        "",
        "/**",
        " * The HTTP status of each code the Python SDK maps to its class by code, as the server",
        " * answers it: an answer that names a code and no status, as an MCP refusal does, read",
        " * at this status gets the class Python raises.",
        " */",
        "export const CODE_STATUS: ReadonlyMap<string, number> = new Map([",
        *[f"  [{json.dumps(code)}, {status}]," for code, status in code_statuses().items()],
        "]);",
        "",
        "/**",
        " * Each refusal reason with an error class of its own, by the class's name: an answer",
        " * whose code is the class's code and whose `reason` is listed raises that class.",
        " */",
        "export const REASON_CLASSES: ReadonlyMap<string, string> = new Map([",
        *[f"  [{json.dumps(r)}, {json.dumps(c)}]," for r, c in reason_classes().items()],
        "]);",
        "",
        "/** The writes whose body takes the call's run when it names none, as the Python SDK stamps them. */",  # noqa: E501
        f"export const RUN_WRITE_OPS: ReadonlySet<OpName> = new Set<OpName>({json.dumps(run_write_ops())});",  # noqa: E501
        "",
    ]
    return "\n".join(lines)


TARGET = GeneratedFile(ROOT / "sdk" / "typescript" / "src" / "generated" / "ops.ts", COMMAND)


def main(argv: list[str] | None = None) -> int:
    return generator_main(__doc__, TARGET, build, argv)


if __name__ == "__main__":
    raise SystemExit(main())
