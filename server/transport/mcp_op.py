"""`loom_op`: one listed tool that reaches every op a roster leaves unlisted.

Loom's rosters list a focused subset of the registry; a listed description
names the rest by op name, marked "(via loom_op)". The server answers
`tools/call` for an unlisted op, but an MCP client can only call a tool it
was shown: Claude Code's ToolSearch finds listed tools and nothing else.
Without a listed route an agent asked for `tracker.flaky` or `task.pull` reads
Loom's source and hand-rolls `curl` against /v1 with the token from
~/.loom/config.json (10–14 turns a question).

`loom_op {op, arguments}` is rewritten, before authorization, into the
`tools/call` it names, so the target runs through exactly the path a listed
tool runs through: the dispatch-level namespace check, `_call_tool`'s identity
defaults, code scope, `check_authorized`, `ignored_args`, lean results and the
ledger. `loom_op {op: "help", query}` (or an unknown op) answers a compact
catalog: op names, required and optional args and one line of
purpose. Ops hidden from MCP (`is_hidden`) stay hidden: they are not in
the catalog and the rewritten call meets the same "not available" refusal a
direct call does. A connection whose resolved toolset is read-only in every part
(`readonly`, `context`) routes read ops only, and on `context` a direct call of any
other op is refused as `loom_op` refuses it (`context_write_refusal`).

The module also holds the renderer every listing-facing text goes through
(`name_ops_for_listing`, `keep_first_marks`): tool and field descriptions, the
primer, refusals and mentor hints name each op as the caller's listing does.
"""

from __future__ import annotations

import difflib
import re
import textwrap
from collections.abc import Set
from typing import Any

from server.core.invisible_chars import json_literal
from server.core.listed_names import (
    bounded_json_string_size,
    names_fit,
    quoted_name,
    quoted_names,
    shown_name,
)
from server.identity.api.models_labels import LABEL_FIELDS
from server.live.api.models_sources import APPROVE_COMMAND, APPROVE_PLACE
from server.observability import invocation
from server.operations.base import Operation
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME, retains_no_payload
from server.operations.toolsets import (
    CONTEXT_TOOLSET,
    READ_ONLY_TOOLSETS,
    hidden_from_mcp,
    resolve_toolset,
    toolset_parts,
)
from server.transport.mcp_config import _TRANSPORT_ERROR_ID, _ok
from server.transport.mcp_descriptions import EMPTY_RESULT_RULE, HELP_ONLY_ARGS, TOOL_DESCRIPTIONS
from server.transport.mcp_ledger import emit_token_refusal
from server.transport.mcp_runs import CLAIM_RUN_OPS

LOOM_OP_TOOL_NAME = "loom_op"
# The code for a name no op (or tool) answers to, direct or through loom_op.
UNKNOWN_OP = "UNKNOWN_OP"
# The `op` values a `loom_op` call reads as a help call, which runs no op.
LOOM_OP_HELP_NAMES: frozenset[str] = frozenset({"", "help", "ops", "list", "catalog", "?"})
# The keys each kind of `loom_op` call reads. Any other is an argument in the wrong place:
# dropped, the op would run on its defaults and answer for a scope nobody named.
_HELP_KEYS = frozenset({"op", "query"})
_OP_KEYS = frozenset({"op", "arguments"})
# Values that drop nothing: a client that sends every listed property sends the other
# kind's key empty.
_EMPTY: tuple[Any, ...] = (None, "", {})
_CATALOG_LIMIT = 15


def _stray(args: dict[str, Any], reads: frozenset[str]) -> list[str]:
    """The keys of `args` its kind of call does not read and that hold a value."""
    return sorted(k for k, v in args.items() if k not in reads and v not in _EMPTY)


def _purpose(op: Any) -> str:
    """The catalog's line for an op: the first sentence of its MCP description, which is
    written for an agent, else of its input model's docstring, else of its handler's."""
    text = TOOL_DESCRIPTIONS.get(op.name, "")
    if not text:
        for doc in (op.input_model.__doc__, op.handler.__doc__):
            if doc and doc.strip():
                # A docstring's line breaks wrap its first paragraph, where a description's
                # end a section: the paragraph is read as one line.
                text = " ".join(re.split(r"\n\s*\n", doc.strip())[0].split())
                break
    text = re.sub(r"^(WHAT:|\*\*[^*]+\*\*\s*[—-]?)\s*", "", text.strip())
    # A sentence ends at . ! or ? and a space, never after "e.g." or "i.e.".
    first = re.split(r"(?<![eE]\.g\.)(?<![iI]\.e\.)(?<=[.!?])\s|\n", text, maxsplit=1)[0]
    # A sentence past 140 characters ends at its last whole word that fits, marked cut.
    return textwrap.shorten(first, 140, placeholder="…", break_on_hyphens=False)


def _row(op: Any, purpose: str | None = None) -> dict[str, Any]:
    """One catalog row: the op, its required AND optional args, and a line of purpose.
    The row names every arg the listed schema has, then the hidden ones
    `HELP_ONLY_ARGS` names, so the call after a help call needs no second help. A run id
    the connection can claim (`CLAIM_RUN_OPS`) is optional, as in that schema."""
    from server.transport.arg_feedback import optional_args, required_args, shaped

    model = op.input_model
    claimed = ("run_id",) if op.name in CLAIM_RUN_OPS else ()
    required = [shaped(model, n) for n in required_args(op) if n not in claimed]
    row: dict[str, Any] = {"op": op.name, "required": required}
    named = (*claimed, *optional_args(op), *HELP_ONLY_ARGS.get(op.name, ()))
    optional = [shaped(model, n) for n in named]
    if optional:
        row["optional"] = optional
    row["purpose"] = _purpose(op) if purpose is None else purpose
    # A pinned op names its contract: the number rises only with a breaking change.
    if op.contract >= 1:
        row["contract"] = op.contract
    return row


def _resolved_parts(toolset: str | None) -> tuple[str, ...]:
    """The parts of the toolset a connection's ``?toolset=`` resolves to, as the listing
    resolves it: a deployment default of `readonly` or `context` counts too."""
    from server.settings import settings

    return toolset_parts(resolve_toolset(toolset, settings.mcp_toolset))


def _reads_only(parts: tuple[str, ...]) -> bool:
    return all(part in READ_ONLY_TOOLSETS for part in parts)


def routes_writes(toolset: str | None) -> bool:
    """Whether `loom_op` on this connection's ``?toolset=`` routes a write op: not when
    every part of the resolved toolset is read-only (`readonly`, `context`), so
    `core+context` routes writes by role and `context` alone does not."""
    return not _reads_only(_resolved_parts(toolset))


def is_hidden(name: str) -> bool:
    """Whether this deployment keeps the op named ``name`` off MCP, neither listed nor
    callable: a hidden op, less the compiler-tier upload ops where
    `mcp_code_upload_tools` serves them."""
    from server.settings import settings

    return hidden_from_mcp(name, code_upload_tools=settings.mcp_code_upload_tools)


def reachable(op: Operation, toolset: str | None) -> bool:
    """Whether `loom_op` on this connection routes ``op``: never a hidden op."""
    return _routed(op, routes_writes(toolset))


def _routed(op: Operation, writes: bool) -> bool:
    """`reachable` for a connection whose `routes_writes` is already known."""
    return not is_hidden(op.name) and (op.read_only or writes)


def callable_on_listing(op: Operation, listed: Set[str], *, writes: bool) -> bool:
    """Whether a client of the listing whose tool names are ``listed`` can call ``op``:
    the listing carries its tool, or carries `loom_op`, which routes it."""
    return op.mcp_tool_name in listed or (LOOM_OP_TOOL_NAME in listed and _routed(op, writes))


# Tool name → op: how a `tools/call` resolves its op, and how prose naming a
# tool is read back to its op. Listings read the registry.
TOOLS_BY_NAME: dict[str, Operation] = {op.mcp_tool_name: op for op in ALL_OPERATIONS}
# A dotted op name as prose spells it (`memory.set`, `knowledge.source.add`).
OP_MENTION = r"[a-z_]+(?:\.[a-z_]+){1,2}"
# What may follow a name before its marker: a closing backtick, a possessive.
_MARK_TRAIL = r"`(?:'s?)?|(?:'s)?"
# An op named in prose. The marker "(via loom_op)" goes after the trail.
_NAMED_OP = re.compile(
    rf"""
    (?<!['"/])                      # not a quoted value or a /v1/ path
    \b(loom_[a-z_]+|{OP_MENTION})\b  # a tool name or a dotted op name
    ({_MARK_TRAIL})                  # trail
    (?!\#|"|'(?![a-z]))             # not a citation tag or a closing quote
    """,
    re.VERBOSE,
)


# A quoted value: single quotes that touch no letter, the opening one not right after
# a code span (so `op`'s is a possessive, not a quote).
_QUOTED = re.compile(r"((?<![A-Za-z`])'[^'\n]*'(?![A-Za-z]))")


def name_ops_for_listing(text: str, listed: Set[str], *, writes: bool) -> str:
    """``text`` as a client of this listing reads it: a listed op becomes its tool
    name, and an unlisted op keeps its dotted name, with "(via loom_op)" on its first
    mention when `loom_op` routes it (not a hidden op, not a write when ``writes`` is
    false). A quoted value is left as written."""
    has_loom_op = LOOM_OP_TOOL_NAME in listed
    marked: set[str] = set()

    def rename(m: re.Match[str]) -> str:
        name, trail = m.groups()
        op = TOOLS_BY_NAME.get(name) or OPERATIONS_BY_NAME.get(name)
        if op is None:
            return m.group(0)
        if op.mcp_tool_name in listed:
            return f"{op.mcp_tool_name}{trail}"
        if not has_loom_op or op.name in marked or not _routed(op, writes):
            return f"{op.name}{trail}"
        marked.add(op.name)
        return f"{op.name}{trail} (via loom_op)"

    # A quoted span is a value or the caller's own words: it keeps its op-like names.
    parts = _QUOTED.split(text)
    return "".join(p if i % 2 else _NAMED_OP.sub(rename, p) for i, p in enumerate(parts))


# A marked mention as name_ops_for_listing writes it.
_MARKED = re.compile(rf"(?<![\w.])({OP_MENTION})({_MARK_TRAIL}) \(via loom_op\)")


def keep_first_marks(text: str) -> str:
    """``text``, joined from parts rendered on their own, with each op's
    "(via loom_op)" kept on its first mention only."""
    seen: set[str] = set()

    def first(m: re.Match[str]) -> str:
        if m.group(1) in seen:
            return m.group(1) + m.group(2)
        seen.add(m.group(1))
        return m.group(0)

    # a quoted span is a value: it keeps whatever it spells, as name_ops_for_listing does
    parts = _QUOTED.split(text)
    return "".join(p if i % 2 else _MARKED.sub(first, p) for i, p in enumerate(parts))


# The ops loom_op's text offers beside its example call (memory.related). Each
# shows only on a listing that leaves it out and where loom_op routes it.
_EXAMPLES: tuple[tuple[str, str], ...] = (
    ("memory.evidence", "the source turns behind a memory"),
    ("memory.digests", "session digests"),
)


def loom_op_description(listed: Set[str], *, writes: bool, read_surface: bool = False) -> str:
    """`loom_op`'s text for a listing whose tool names are ``listed`` and whose
    `routes_writes` is ``writes``. ``read_surface``: the listing has a `context` part, so
    the text routes counts of documents matching text to `insights.query` document sets
    and facet breakdowns to `knowledge.query`, says issues and releases are read with the
    typed tools, names the help call and gives a catalogue read as its example, with no
    memory example and no namespace sentence; the empty-result rule follows the example.
    It names no write op on either listing."""
    kind = "op" if writes else "read op"  # a read-only connection routes reads only
    if read_surface:
        # compact keeps about the first 280 characters: the routing, the help call and the
        # example, which a first line past 224 characters pushes out
        return (
            f"Run a Loom {kind} by its dotted name. Count text matches with insights.query "
            "doc_sets, facet values with knowledge.query. Read issues and releases with "
            'loom_search and loom_fetch. Help: {"op": "help", "query": "<words>"}.\n'
            'Example: {"op": "knowledge.catalog", "arguments": {}}. Prefer a listed tool when '
            f"one fits. {EMPTY_RESULT_RULE}"
        )
    shown = []
    for name, what in _EXAMPLES:
        op = OPERATIONS_BY_NAME[name]
        if op.mcp_tool_name not in listed and _routed(op, writes):
            shown.append(f"{what} ({name})")
    such_as = f" Also: {'; '.join(shown)}." if shown else ""
    # compact keeps about the first 280 chars, so the help call, the example call and
    # what this connection routes come first.
    return (
        f"Run a Loom {kind} by its dotted name: "
        '{"op": "help", "query": "<words>"} finds ops and arguments; then '
        '{"op": "memory.related", "arguments": {"memory_key": "deploy_day"}}.\n'
        f'"(via loom_op)" routes here.{such_as} '
        "Prefer a fitting listed tool; identity and a memory namespace default as usual."
    )


# Its description is built per listing: loom_op_description().
DESCRIPTOR: dict[str, Any] = {
    "name": LOOM_OP_TOOL_NAME,
    "inputSchema": {
        "type": "object",
        "properties": {
            "op": {"type": "string", "description": 'A dotted op name, or "help".'},
            "arguments": {"type": "object", "description": "The op's own arguments."},
            "query": {
                "type": "string",
                "description": 'With op="help": words matched against op names and purposes.',
            },
        },
        "required": ["op"],
    },
    # The target op's own output: one object whatever the op (strict clients
    # validate structuredContent against a declared schema).
    "outputSchema": {"type": "object"},
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
}


def catalog(
    query: str = "", *, toolset: str | None = None, limit: int = _CATALOG_LIMIT
) -> dict[str, Any]:
    """The ops `loom_op` reaches that match any word of `query`, ranked by how
    many of its words they carry, then by the words their NAME carries (twice)
    plus those their purpose carries, capped at `limit`. "tracker similar
    flaky test_signal" asks for three ops at once, so a word need not match
    every op; "merge names" ranks the op whose purpose carries both words over
    every `namespace.*` op, whose name carries "names"."""
    words = [w for w in re.split(r"[^\w.]+", query.lower()) if w]
    hits: list[tuple[int, int, str, dict[str, Any]]] = []
    writes = routes_writes(toolset)
    for op in ALL_OPERATIONS:
        if not _routed(op, writes):  # leaves out hidden ops, and writes on readonly
            continue
        purpose = _purpose(op)
        name_l, purpose_l = op.name.lower(), purpose.lower()
        score = sum(2 * (w in name_l) + (w in purpose_l) for w in words)
        if words and score == 0:
            continue
        carried = sum(w in name_l or w in purpose_l for w in words)
        hits.append((-carried, -score, op.name, _row(op, purpose)))
    hits.sort(key=lambda h: h[:3])
    rows = [h[3] for h in hits[:limit]]
    return {"ops": rows, "matched": len(hits), "truncated": len(hits) > len(rows)}


_NO_WORKAROUND = "Don't look for another route, token or credential to do it yourself"
# How every refusal built below ends.
_TELL_THE_USER = f"Tell the user. {_NO_WORKAROUND}"

# The opening of the refusal of an op whose input can carry an upstream credential: no
# route takes a secret from a chat. Each op's row goes on with where the user sets it.
_CREDENTIAL_INPUT = (
    "this operation takes a credential (a password, token or secret), and a credential "
    "never passes through a chat"
)
# The openings of the refusals of an admin's or operator's read and of a person's decision.
OPERATOR_READ = "an admin or operator reads this outside the chat"
PERSON_DECISION = "only a person decides this, outside the chat"


def _credential_instead(where: str) -> str:
    """The refusal of a credential op: the shared opening, then who sets it and where."""
    return f"{_CREDENTIAL_INPUT}; {where}. {_TELL_THE_USER}"


def _names_no_op(command: str) -> str:
    """`command` unchanged. A hidden op's refusal sends the user to a page or a command a
    person runs, never to an op or a tool, which a read-only connection may not reach: a
    command naming one raises ValueError when the module loads."""
    named = [
        m.group(1)
        for m in _NAMED_OP.finditer(command)
        if m.group(1) in OPERATIONS_BY_NAME or m.group(1) in TOOLS_BY_NAME
    ]
    if named:
        raise ValueError(f"a refusal's command names {named}: name the command a person runs")
    return command


def person_decision(place: str, command: str = "", *, shows: str = "") -> str:
    """The refusal of an op only a person decides: the dashboard place, then the command,
    its dedicated one or "the CLI's `loom call` with this operation", then `shows`, a
    sentence on where its result is shown, if any. No command for an op only a page in
    the person's browser finishes."""
    where = f"{place}, or {_names_no_op(command)}" if command else place
    shown = f" {shows}." if shows else ""
    return f"{PERSON_DECISION}: {where}.{shown} {_TELL_THE_USER}"


def operator_read(place: str, command: str) -> str:
    """The refusal of an admin's or operator's read, in the same form."""
    return f"{OPERATOR_READ}, {place}, or {_names_no_op(command)}. {_TELL_THE_USER}"


# One text for the three tracker ops: the Trackers list takes the credential.
_TRACKER_CREDENTIAL = _credential_instead(
    "the user enters it under Trackers on the dashboard's Repositories page"
)


def _org_admin_change(what: str) -> str:
    """The refusal of a change to an org's administration that no dashboard page makes:
    the org admin who does `what` makes it over HTTP, an SDK or the CLI."""
    return person_decision(
        f"over HTTP or an SDK, where an org admin {what}",
        "the CLI's `loom call` with this operation",
    )


# One text for the reads of what an org trusts that no dashboard page shows: its sign-in
# connections, token issuers and mail domains.
_ORG_TRUST_READ = operator_read("over HTTP or an SDK", "the CLI's `loom call` with this operation")
# One text for both alias changes: the Users page makes them.
_ALIAS_CHANGE = person_decision(
    "in the dashboard, where an org admin opens Users → a person → Aliases",
    "the CLI's `loom call` with this operation",
)
# One text for both changes to the extraction rules: the Guardrails page makes them.
_EXTRACTION_RULES = person_decision(
    "on the dashboard's Guardrails page, where an org admin sets or removes the extraction "
    "rules of the org or of a namespace",
    "`loom guardrails rules set` or `loom guardrails rules clear`, each a dry run until "
    "`--apply` (the SDK CLI)",
)
# One text for both changes to a projection failure: the Health page makes them.
_PROJECTION_REPAIR = person_decision(
    "on the dashboard's Health page, where an org admin retries or dismisses a projection failure",
    "the CLI's `loom call` with this operation",
)

# What an agent does instead of an op hidden from MCP. A model that reaches
# for one ("write two facts in one call", a locked key) would otherwise read
# "no op reachable" plus look-alikes and guess: a help call, a grep of the
# source, a wrong argument name.
# One text for both writes: it names the person, as for an owner-only op below.
_COPY_RULE_PERSON = (
    "only a person saves or deletes a copy rule: tell the user; memory.copy_rule.list reads them"
)
# It names no reading op: a read-only connection routes no admin op, so none would reach.
_LEGAL_HOLD_PERSON = (
    "only a namespace admin changes or releases a legal hold, on the Holds and erasures page or "
    "with loom holds: tell the user"
)
# One text for both group edits: a maintainer makes them outside the chat.
_REPO_GROUP_EDIT = (
    "a maintainer of every member edits repository groups on the Repositories page or "
    "with loom repo-group set; list them with code.repo_group.list"
)
_INSTEAD: dict[str, str] = {
    "memory.append_batch": "a native session client appends its history; nothing to call",
    "memory.bulk_set": "call memory.set once per fact; a batch saves no round trip here",
    "memory.bulk_get": "call memory.get per key, or memory.list with a key prefix",
    "memory.keys": "call memory.list, which pages the namespace",
    "memory.delete_version": "call memory.delete",
    # An owner-only op names the person, never a route: naming the SDK/HTTP
    # op sends a model probing env vars and token files for a way around it.
    "memory.unlock": (
        "only the user can unlock a memory: leave the key as it is and tell them it is "
        "locked. Don't look for another route, token or credential to unlock it yourself"
    ),
    "knowledge.draft_decide": (
        "this needs the user: a person publishes or rejects document drafts on the "
        f"Documents page. {_NO_WORKAROUND}"
    ),
    "memory.copy_rule.set": _COPY_RULE_PERSON,
    "memory.copy_rule.delete": _COPY_RULE_PERSON,
    "knowledge.legal_hold.update": _LEGAL_HOLD_PERSON,
    "knowledge.legal_hold.release": _LEGAL_HOLD_PERSON,
    "decision.review": (
        "this needs the user: only a person confirms, edits or marks wrong a decision, or "
        "withdraws their review. Ask them to open the decision in the dashboard, where its "
        "panel offers Confirm and its Unconfirmed label leads to the review queue, or to run "
        "`loom review show <memory_id>`, naming its memory_id. "
        f"{_NO_WORKAROUND}"
    ),
    "knowledge.source.set_retention": (
        "only a namespace admin changes a source's retention, with `loom sources retention` "
        "(the SDK CLI), and cancels a pending deletion there or under Sources on the "
        "dashboard's Documents page: tell the user, and read the retention with "
        "knowledge.source.inspect"
    ),
    "knowledge.source.set_rules": person_decision(
        "in the dashboard, a document's Exclude from its source… → Delete for good now on the "
        "Documents page, or a source's Privacy and retention… → Exclusion rules",
        "`loom sources rules add --name <source> --document <address> --reason privacy "
        "--dry-run`, then the same command with `--confirm <source> --preview-sha256 <hash>` "
        "(the SDK CLI)",
    ),
    "governance.declassify": person_decision(
        "on the dashboard's Review queue → Labelled outputs → Declassify, which shows the dry "
        "run first",
        "`loom compliance declassify` with --dry-run, then --confirm with the preview's hash",
    ),
    "governance.labelled_list": operator_read(
        "on the dashboard's Review queue → Labelled outputs",
        "the CLI's `loom call` with this operation",
    ),
    "knowledge.source.held": person_decision(
        "on the dashboard's Document sources page, where a source's Held link lists each "
        "held value masked",
        "`loom sources held` with the source's namespace and name (the SDK CLI)",
    ),
    "knowledge.source.import_archive": person_decision(
        "in the dashboard's Library → Sources, the source's Jobs section, where a namespace "
        "admin follows, cancels or undoes an import",
        "`loom knowledge source import-archive`, which imports a chat source's workspace "
        "export and confirms the import",
    ),
    "knowledge.links.confirm": person_decision(
        "in the Library document view's Links section → Confirm, which a namespace admin uses",
        "the CLI's `loom call` with this operation, the finding's address and the item's address",
    ),
    # The proof is the person's sign-in with the alias, from a form their browser posts.
    "person.alias_confirm": person_decision(
        "the person presses Confirm under Your email aliases in the dashboard's Settings → "
        "Connected accounts, then signs in with the alias"
    ),
    # The org's identity source is trusted by every source declaring org group evidence.
    "org.set_identity_source": person_decision(
        "in the dashboard's Settings → Identity, Org identity source",
        "the CLI's `loom call` with this operation",
    ),
    # Only the person approves a bot reading as them, signed in on the page the link opens.
    "delegation.grant": person_decision(
        "on the authorization page the bot's consent link opens (/oauth/delegate), signed in "
        "as the person",
        "the CLI's `loom call` with this operation and the link's state, from the person's own "
        "sign-in",
    ),
    # Only an org admin lets a bot read as a group's members, or ends it, on the page that
    # names the bot and the group: an agent holding an admin's token must not do it.
    "delegation.admin_consent.set": person_decision(
        "on the dashboard's Users → Bots → the bot → Group consent, which an org admin uses",
        "the CLI's `loom call` with this operation, the bot, the group and the expiry",
    ),
    "delegation.admin_consent.revoke": person_decision(
        "on the dashboard's Users → Bots → the bot → Group consent, which an org admin uses",
        "the CLI's `loom call` with this operation, the bot and the group",
    ),
    "assistant.feedback.submit": person_decision(
        "over HTTP or an SDK, where the person who read an answer labels its run with "
        "their own credential",
        "the CLI's `loom call` with this operation, the answer's run id and the label",
    ),
    "assistant.feedback.close": person_decision(
        "on the dashboard's Review queue → Reports → Answers → Close, which a namespace admin uses",
        "the CLI's `loom call` with this operation, the run id and the labeler",
    ),
    "assistant.feedback.list": operator_read(
        "over HTTP or an SDK, where a namespace admin lists the labels people gave its "
        "assistant answers",
        "the CLI's `loom call` with this operation and the namespace",
    ),
    "knowledge.suites.decision_label": person_decision(
        "over HTTP or an SDK, where a writer of the namespace claims sampled items of its "
        "decision sample and labels them with their own credential",
        "`loom suites decisions label --namespace <namespace> --list` (the SDK CLI)",
    ),
    "knowledge.suites.decision_sample": operator_read(
        "over HTTP or an SDK, where a namespace admin draws, reads, reports on and closes a "
        "decision sample of the namespace",
        "`loom suites decisions sample --namespace <namespace>` or `loom suites decisions "
        "report --namespace <namespace>` (the SDK CLI)",
    ),
    "cost.summary": operator_read(
        "on the dashboard's Usage page", "the CLI's `loom call` with this operation"
    ),
    "knowledge.source.list_org": operator_read(
        "on the dashboard's Health → Sources page", "the CLI's `loom call` with this operation"
    ),
    "credentials.list": operator_read(
        "on the dashboard's Users → Credentials", "the CLI's `loom call` with this operation"
    ),
    "audit.reads": operator_read(
        "on the dashboard's Audit log → Reads tab", "the CLI's `loom call` with this operation"
    ),
    "compliance.export": operator_read(
        "on the dashboard's Audit log → Evidence pack tab",
        "`loom compliance export --from <date> --to <date>`",
    ),
    # Each erases the namespace it removes, and no call here starts an erasure wider than
    # one session: the row names where its admin does it.
    "collection.delete": person_decision(
        "on the dashboard's Documents page, where an admin of the collection picks Delete "
        "collection in its menu",
        "the CLI's `loom call` with this operation",
    ),
    "code.repo.remove": person_decision(
        "on the dashboard's Repositories page, where a maintainer picks Remove branch on a "
        "branch or Retire… on the Access tab",
        "the CLI's `loom call` with this operation",
    ),
    "deployment.status": operator_read(
        "on the dashboard's Stores and moves page", "`loom deployment status`"
    ),
    # The source's passwords and sealing root: an absorb's credentials never pass a chat.
    "instance.absorb": _credential_instead(
        "a platform admin enters them in Absorb a deployment on the dashboard's Instance "
        "transfers page, or runs `loom instance absorb`, which reads the passwords from "
        "LOOM_ABSORB_CH_PASSWORD and LOOM_ABSORB_PG_PASSWORD and the sealing root from "
        "--source-secret-file"
    ),
    "erasure.suppressions_remove": person_decision(
        "on the Erasures tab of Holds and erasures, under Words kept out after erasures, "
        "where a namespace admin removes an entry or lets one document back in",
        "`loom erasure suppressions remove` (`--address` for one document)",
    ),
    "erasure.speaker_preview": person_decision(
        "on the Erasures tab of Holds and erasures in the dashboard, where a person previews "
        "and erases a person's words and items across sources",
        "`loom erasure speaker preview`, then `loom erasure speaker erase`",
    ),
    # Where the user sets each credential: no row names an op an agent could try instead.
    "knowledge.source.add": _credential_instead(
        "the user adds the source with Add a source under Sources on the dashboard's "
        "Documents page, or with `loom knowledge source add --credential-file`, which reads "
        "the credential from a file or standard input"
    ),
    "knowledge.source.rotate": _credential_instead(
        "the user replaces it with Rotate credential on the source's row under Sources on "
        "the dashboard's Documents page, or with `loom knowledge source rotate "
        "--credential-file`"
    ),
    "knowledge.source.push_confirm": _credential_instead(
        "the user confirms the setup in the source's Push notifications under Sources on the "
        "dashboard's Documents page, or with `loom knowledge source push confirm`, which "
        "reads a signing secret from --signing-secret-file"
    ),
    "knowledge.query_history.add": _credential_instead(
        "the user connects the source under Query history on the dashboard's Documents "
        "page, or with `loom knowledge query-history add`, which reads the password from "
        "standard input or from the variable --password-env names"
    ),
    # The command reads the credential from a file, standard input or a variable, never
    # from an argument.
    "live.source.add": _credential_instead(
        "a namespace admin registers the source with Add on the dashboard's Live tab under "
        "Library → Sources, or with `loom live source add --namespace <namespace> --name "
        "<name>` with --credential-file (a path, or - for standard input) or --credential-env"
    ),
    "live.source.rotate": _credential_instead(
        "a namespace admin replaces it with Rotate on the source in the dashboard's Live tab "
        "under Library → Sources, or with `loom live source rotate --namespace <namespace> "
        "--name <name>` with --credential-file (a path, or - for standard input) or "
        "--credential-env"
    ),
    "live.source.remove": person_decision(
        "the dashboard's Live tab under Library → Sources, where a namespace admin removes a "
        "live source and its stored credential",
        "`loom live source remove --namespace <namespace> --name <name> --confirm <name>`",
    ),
    "live.source.approve": person_decision(APPROVE_PLACE, APPROVE_COMMAND),
    "live.catalogue.confirm": person_decision(
        "a namespace admin confirms a held catalogue partition in the dashboard (Library → "
        "Sources → Live → Confirm)",
        "with the CLI's `loom live catalogue confirm`",
    ),
    "knowledge.composite.approve": person_decision(
        "on the dashboard's Library → Sources → Catalogue → Approve, which shows the "
        "composite's parts, its lint findings and the digest first",
        "the CLI's `loom call` with this operation, the composite's name and its digest",
    ),
    "knowledge.source.worker_approve": person_decision(
        "a namespace admin approves a source worker profile by its digest under Worker "
        "profiles in the Sources section of the dashboard's Documents page, over HTTP or an SDK",
        "with `loom knowledge source worker-approve`",
    ),
    "tracker.source.add": _TRACKER_CREDENTIAL,
    "tracker.source.inspect": _TRACKER_CREDENTIAL,
    "tracker.source.rotate": _TRACKER_CREDENTIAL,
    "tracker.source.set_audience": person_decision(
        "the dashboard's Trackers list on the Repositories page (Edit audience)",
        "the CLI's `loom call` with this operation",
    ),
    # The dashboard sets no sign-in connection.
    "org.sso.set": _credential_instead(
        "an org admin sets the org's sign-in secret through the API or an SDK"
    ),
    "org.sso.get": _ORG_TRUST_READ,
    "org.sso.delete": _org_admin_change("removes the org's sign-in connection"),
    "org.issuers.get": _ORG_TRUST_READ,
    "org.issuers.set": _org_admin_change("registers the org's token issuers"),
    "org.issuers.delete": _org_admin_change("removes the org's token issuers"),
    "org.identity_source": operator_read(
        "in the dashboard's Settings → Identity, Org identity source",
        "the CLI's `loom call` with this operation",
    ),
    "org.domain.add": _org_admin_change("verifies the org's mail domain"),
    "org.domain.verify": _org_admin_change("verifies the org's mail domain"),
    "org.domain.list": _ORG_TRUST_READ,
    "org.domain.remove": _org_admin_change("releases the org's mail domain"),
    "org.set_retention": _org_admin_change("sets the org's default retention"),
    "person.alias_add": _ALIAS_CHANGE,
    "person.alias_remove": _ALIAS_CHANGE,
    "extraction_policy.set": _EXTRACTION_RULES,
    "extraction_policy.clear": _EXTRACTION_RULES,
    "org.set_model_calls": person_decision(
        "on the dashboard's Guardrails page, where an org admin switches the org's model "
        "calls off or on",
        "the CLI's `loom call` with this operation",
    ),
    "content.screen_terms.set": person_decision(
        "on the dashboard's Guardrails page, under Outbound screen terms",
        "`loom guardrails screen-terms set --file` (the SDK CLI)",
    ),
    "content.screen_terms.list": operator_read(
        "on the dashboard's Guardrails page, under Outbound screen terms",
        "`loom guardrails screen-terms list` (the SDK CLI)",
    ),
    "admin.users": (
        f"{OPERATOR_READ}, on the dashboard's Users page, or the CLI's `loom call` with this "
        f"operation; to read who reaches one namespace, call grants.list. {_TELL_THE_USER}"
    ),
    "ops.projection_failures.list": operator_read(
        "on the dashboard's Health page, under Projection failures",
        "the CLI's `loom call` with this operation",
    ),
    "ops.projection_failures.resolve": _PROJECTION_REPAIR,
    "ops.projection_failures.retry": _PROJECTION_REPAIR,
    "memory.search": "call loom_search (memory, profile, knowledge and conversations in one call)",
    "memory.recall": "call conversation.search with phrase or thread_id, or loom_search",
    "namespace.list": "call namespace.list_mine",
    "run.list": "call run.get with a run id",
    "code.context_packs": "call code.context_pack with the pr_number you want",
    "memory.extraction_status": (
        "call memory.extraction_status_mine with the queue_id each deferred extraction returned"
    ),
    "erasure.status": "call erasure.list; each saga row carries its status",
    "memory.search_trace": (
        "call loom_search with explain=true; each memory hit carries its ranking terms"
    ),
    # Ops a client program calls, not a person: the agent's nearest op, or nothing to call.
    "ui.vitals": "the dashboard posts its own paint timings; nothing to call",
    "code.outcome": "the plugin's hooks report what was done with a code answer; nothing to call",
    "code.changed_paths": (
        "the code hook asks which files changed between two commits; nothing to call"
    ),
    "code.hook_events": "the code hook posts what it checked; nothing to call",
    "code.agent_use": "a person's report of how coding agents use the code index; nothing to call",
    "code.agent_sessions": (
        "a person's list of coding-agent sessions in the repositories they read; nothing to call"
    ),
    "code.session_timeline": "a person's replay of one coding-agent session; nothing to call",
    "code.coverage.watch": (
        "a bot's watch on its own inbox; for the commit the index has reached, call "
        "code.index_status"
    ),
    "code.coverage.unwatch": "a bot's watch on its own inbox; nothing to call",
    "code.scip_ingest": "a CI job uploads the SCIP index; nothing to call",
    "code.scip_status": "a CI job uploads the SCIP index and polls its batch; nothing to call",
    "code.paths_ingest": "an indexer instance ships the index; nothing to call",
    "code.paths_status": (
        "an indexer instance ships the index and polls its batch; nothing to call"
    ),
    "code.repo_group.set": _REPO_GROUP_EDIT,
    "code.repo_group.delete": _REPO_GROUP_EDIT,
    # The answers an agent is graded against stay out of its context.
    "knowledge.suites.publish": (
        "file the case with knowledge.suites.add_draft; a maintainer publishes it"
    ),
    "knowledge.suites.get": "a maintainer keeps the suite from a file; nothing to call",
    "knowledge.suites.list": "a maintainer keeps the suite from a file; nothing to call",
    "knowledge.suites.submit_results": "a runner records results; nothing to call",
    "knowledge.suites.dismiss_drafts": "a maintainer dismisses drafts in the dashboard",
    "session.list": operator_read(
        "over HTTP or an SDK, where a person reads their own coding sessions too",
        "the CLI's `loom call` with this operation",
    ),
    "session.receipt": operator_read(
        "on the session timeline a run opens on the dashboard's Runs page, where a person reads "
        "their own coding sessions too",
        "the CLI's `loom call` with this operation",
    ),
    "session.brief_close": (
        f"{OPERATIONS_BY_NAME['session.brief_close'].refused_instead} Nothing to call."
    ),
    "entity.suggestions": operator_read(
        "in the dashboard's Review queue (Entity suggestions tab)",
        "the CLI's `loom call` with this operation",
    ),
    # The dashboard places, as the op's HTTP role refusal names them.
    "entity.decide": (
        f"this needs the user. {OPERATIONS_BY_NAME['entity.decide'].refused_instead} Tell "
        "the user which names and what you believe is wrong, such as 'not the same as …'. "
        f"{_NO_WORKAROUND}"
    ),
    # The op's own role refusal, so this answer and the HTTP one cannot drift, then the
    # page that shows an extractor's serving state.
    "knowledge.links.audit": person_decision(
        OPERATIONS_BY_NAME["knowledge.links.audit"].refused_instead.removesuffix("."),
        "the CLI's `loom call` with this operation",
        shows="Each extractor's serving state shows under Library → Sources → a source's "
        "details → Content",
    ),
}


_NEEDS_THE_USER = f"this needs the user: ask them to do it in the dashboard. {_NO_WORKAROUND}"
# For an op without the `dashboard` reach kind (server/operations/reach.py).
_NEEDS_AN_OPERATOR = f"this needs the user or an operator, outside this chat. {_NO_WORKAROUND}"
# The hidden ops whose alternative is a write. On a connection that routes
# reads only they get _READ_ONLY_CONNECTION instead of a route it cannot take.
_WRITE_ALTERNATIVE = frozenset(
    {"memory.bulk_set", "memory.delete_version", "knowledge.suites.publish"}
)
_READ_ONLY_CONNECTION = (
    "this connection is read-only: tell the user the change needs a connection that "
    f"can write. {_NO_WORKAROUND}"
)


_ATTRIBUTION_OPT_OUT = (
    "A namespace or collection admin changes the attribution opt-out list, previewed and "
    "confirmed, with the SDK CLI: `loom namespace set <ns> --org <org> "
    "attribution_opt_out_add:='[\"Name <email>\"]'` prints how many stored meeting maps the "
    "change rewrites and the command that confirms it with its preview_sha256; for a "
    "collection, `loom call collection.settings_set org=<org> namespace=<collection> "
    "attribution_opt_out_add:='[\"Name <email>\"]' dry_run:=true`, then the same call with "
    "`preview_sha256=<hash>` in place of `dry_run:=true`. Tell the user which people to add "
    f"or remove. {_NO_WORKAROUND}"
)
_LABEL_SETTINGS = (
    "A namespace or collection admin changes its label settings, and only an org admin its "
    "default_label and working_for: in the dashboard (Namespace settings → Governance; for "
    "a collection, its Library menu → Settings… → Governance) or with the SDK CLI: `loom "
    "namespace set <ns> --org <org> default_label=<namespace>` prints who loses reach and "
    "the command that applies it with its preview_sha256 (`label_person_writes=true "
    "--apply` needs none); for a collection, `loom call collection.settings_set org=<org> "
    "namespace=<collection> default_label:='[\"<namespace>\"]' dry_run:=true`, then the "
    "same call with `preview_sha256=<hash>` in place of `dry_run:=true`. Tell the user "
    f"which value to set. {_NO_WORKAROUND}"
)
_SECRET_POLICY = (
    "A namespace admin sets a source's secret policy and allow patterns, in the dashboard "
    "(Documents → the source → Privacy and retention…) or with `loom call "
    "knowledge.source.update org=<org> namespace=<ns> name=<source> secret_policy=hold` "
    f"(the SDK CLI). Tell the user which policy or patterns to set. {_NO_WORKAROUND}"
)
_EXCLUDE_AUTHORS = (
    "A namespace admin sets the authors a chat source leaves out, in the dashboard "
    "(Documents → the source → Privacy and retention…) or with `loom call "
    "knowledge.source.update org=<org> namespace=<ns> name=<source> "
    "exclude_authors=answer_app exclude_authors=<id>` (the SDK CLI): the list replaces the "
    "stored one, so it names `answer_app` to keep the posts marked `loom_answer` out. Tell "
    f"the user which authors to leave out. {_NO_WORKAROUND}"
)
_BOT_THREADS = (
    "A namespace admin sets whether a chat source leaves out the threads no person wrote "
    "in, with `loom call knowledge.source.update org=<org> namespace=<ns> name=<source> "
    '\'bot_threads:={"exclude": true, "keep_channels": ["<channel id>"]}\'` (the SDK '
    "CLI): the rule replaces the stored one. Tell the user which channels and authors to "
    f"keep. {_NO_WORKAROUND}"
)
_PUBLIC_GRANT = (
    "A collection admin who is also an org admin, or a platform admin, grants a collection "
    "to public, as viewer, after a dry run: in the dashboard (Documents → the collection → "
    "Share → Grant readable outside the org…) or with the SDK CLI: `loom call grants.create "
    "org=<org> namespace=<collection> subject=public role=viewer dry_run=true` prints what "
    "the grant opens and its preview_sha256, then the same call with `preview_sha256=<hash>` "
    "in place of `dry_run=true` grants it. Tell the user which collection to open. "
    f"{_NO_WORKAROUND}"
)
# What to do instead of giving a field only a person may give (`Operation.person_fields`).
_PERSON_FIELD_INSTEAD = {
    "secret_policy": _SECRET_POLICY,
    "secret_allow_patterns": _SECRET_POLICY,
    "exclude_authors": _EXCLUDE_AUTHORS,
    "bot_threads": _BOT_THREADS,
    "reads_as": (
        "A namespace admin maps a bot's identity labels to source principals on their own "
        "sign-in with the SDK CLI: `loom call knowledge.source.update org=<org> "
        'namespace=<ns> name=<source> reads_as:=\'{"<label>": ["group:<name>"]}\' '
        "dry_run:=true` answers in reads_as_preview the items each target admits, then the "
        "same call with `preview_sha256=<hash>` in place of `dry_run:=true` stores it. Tell "
        f"the user which labels and principals to map. {_NO_WORKAROUND}"
    ),
    "tier_override_reason": (
        "A namespace admin records a tier override, in the dashboard (the source's Tier) or "
        "with `loom knowledge source update --namespace <ns> --name <source> --tier <tier> "
        "--tier-override-reason <why>`. Tell the user the tiers differ. "
        f"{_NO_WORKAROUND}"
    ),
    "unfurl": (
        "A namespace admin sets which hosts a source unfurls links from, in the dashboard "
        "(the source's details → Unfurl links) or with `loom knowledge source update "
        f"--namespace <ns> --name <source> --unfurl-host <host>`. {_NO_WORKAROUND}"
    ),
    "attribution_opt_out_add": _ATTRIBUTION_OPT_OUT,
    "attribution_opt_out_remove": _ATTRIBUTION_OPT_OUT,
    **dict.fromkeys(LABEL_FIELDS, _LABEL_SETTINGS),
    "confirm_channels": (
        "A person confirms a channel's notice: in the dashboard (Document sources → the "
        "source → Channels waiting for their notice) or with `loom knowledge source update "
        "--namespace <ns> --name <source> --confirm-channel <id>`, which prints the notice to "
        f"post and the command that confirms it, pinned to that notice. {_NO_WORKAROUND}"
    ),
    "members_notified": (
        "A person confirms that channel members were told, in the dashboard or by running "
        "`loom knowledge source update --namespace <ns> --name <source>` with the change's "
        "flags and `--members-notified`. Show the person the notice the same "
        f"call answers without members_notified and ask them. {_NO_WORKAROUND}"
    ),
    "audience_attested": (
        "A person states that a namespace's readers are its private channels' intended "
        "audience, in the dashboard (Add a source, Private channels) or with `loom knowledge "
        "source add --namespace <ns> --name <source> --private-channels namespace "
        f"--audience-attested`. {_NO_WORKAROUND}"
    ),
    "private_repositories_attested": (
        "A person attests that the namespace's readers may read the source's private "
        "repositories with `loom knowledge source add` (or `update`) `--namespace <ns> "
        f"--name <source> --private-repositories-attested`. {_NO_WORKAROUND}"
    ),
    "private_teams_attested": (
        "A person attests that every reader of the namespace may read the tracker's private "
        "teams, in the dashboard (Add a source, Private teams) or with `loom knowledge source "
        f"add --namespace <ns> --name <source> --private-teams-attested`. {_NO_WORKAROUND}"
    ),
    "classification": (
        "A person restricts a namespace over HTTP, with `loom namespace set <namespace> "
        f"classification=restricted --apply`. {_NO_WORKAROUND}"
    ),
    "participants_notified": (
        "A person confirms that the people whose meetings a recording source reads were told, "
        "by running `loom knowledge source update --namespace <ns> --name <source> --config "
        "<file> --participants-notified` (or `add` with the same flags). Send the call without "
        "participants_notified: its notice_required refusal carries the notice in "
        f"detail.notice. Show the person that notice and ask them. {_NO_WORKAROUND}"
    ),
    "optout_reaction": (
        "A person sets the opt-out reaction, in the dashboard (Privacy and retention… → "
        "Exclusion rules) or with `loom sources optout-reaction --reaction` (the "
        f"clickhouse-loom CLI, signed in with `loom login`). {_NO_WORKAROUND}"
    ),
    "mode": (
        "A person removes a document for good, which cannot be restored: in the dashboard, "
        "the document's Exclude from its source… → Delete for good now on the Documents "
        "page, or with `loom sources rules add --name <source> --document <address> --reason "
        "privacy --dry-run`, then the same command with `--confirm <source> --preview-sha256 "
        "<hash>` (the SDK CLI). The same call without mode is served: it excludes the "
        f"document restorably. {_NO_WORKAROUND}"
    ),
    "scope": (
        "An org admin adds a never-save pattern for the whole org, and a platform admin one "
        "for the deployment: in the dashboard (Settings → Memory → Never save, with the "
        'scope Org or Global) or with `loom guardrails never-save add "<pattern>" '
        "--namespace <ns> --scope org` or `--scope global` (the SDK CLI). The same call "
        "without scope is served: "
        f"its pattern refuses the writes of this namespace that match it. {_NO_WORKAROUND}"
    ),
    "group_evidence": (
        "A namespace admin decides where a source's group entries find their members, "
        "previewed and confirmed, with `loom call knowledge.source.update org=<org> namespace=<ns> "
        'name=<source> group_evidence:=\'{"mode": "org"}\' dry_run:=true`, then the same '
        "call with `preview_sha256=<hash>` in place of `dry_run:=true` (the SDK CLI). Tell the "
        f"user which evidence to set. {_NO_WORKAROUND}"
    ),
    "profile_digest": (
        "A person binds a source to a worker profile by its digest: a new source in the "
        "dashboard (Add a source → Account: A worker subject's connection), and any source "
        "over HTTP or with `loom knowledge source assign --namespace <ns> --name <source> "
        "--profile-digest <digest>` and the assignment's other flags (the server CLI). To "
        "change another field of an assignment, send the digest it is already bound to. "
        f"{_NO_WORKAROUND}"
    ),
    "delete_documents": (
        "A person removes a source's documents for good, which cannot be restored: in the "
        "dashboard, the source's Retire under Sources on the Documents page with \"Remove "
        'its documents for good", or with `loom knowledge source remove --namespace <ns> '
        "--name <source> --confirm <source> --delete-documents --reason privacy` (the server "
        "CLI). The same call without delete_documents is served: it retires the source and "
        f"keeps a namespace source's documents. {_NO_WORKAROUND}"
    ),
    "scope_type": (
        "A person asks for an erasure wider than one session, an org admin for a user id, "
        "several namespaces or one person's words across several namespaces, and a "
        "namespace's admin for that namespace or one person's words in it: in the dashboard "
        "(Holds and erasures → Erasures → Erase data, for a namespace, a user id or a "
        "person's words) or with `loom erasure request --user-id <id>`, `loom erasure "
        "request --namespace <ns>` (repeated for several namespaces), or `loom erasure "
        "speaker preview --namespace <ns> --email <email> --save <file>` then `loom erasure "
        "speaker erase --preview-file <file>` (the SDK CLI). The same call with scope_type "
        "session is served: it erases one session's raw turns in one namespace. "
        f"{_NO_WORKAROUND}"
    ),
}
# The texts of a field whose refusal says something else on one op, by (op, field): an
# export's `scope_type` is refused only for a person's words and items, and a grant's
# `subject` only for `public`.
_OP_FIELD_INSTEAD = {
    ("grants.create", "subject"): _PUBLIC_GRANT,
    ("erasure.export", "scope_type"): (
        "Only the speaker scope is refused here: a person previews a person's words and "
        "items and exports them on the Erasures tab of Holds and erasures in the dashboard "
        "(Export person data on the preview), or with `loom erasure speaker export "
        "--preview-file <file>`, the file saved by `loom erasure speaker preview --save "
        "<file>`. The user_id, namespace and namespace_list scopes stay callable through "
        f"loom_op. {_NO_WORKAROUND}"
    ),
}


def person_field_instead(name: str, field: str) -> str | None:
    """What to do instead of giving `field`, which only a person may give, to `name`;
    None for a field no text here names."""
    return _OP_FIELD_INSTEAD.get((name, field)) or _PERSON_FIELD_INSTEAD.get(field)


def person_field_refusal(name: str, fields: tuple[str, ...]) -> dict[str, Any]:
    """The refusal of a call to `name` that gives `fields`, which only a person may give:
    the op stays on MCP without them."""
    return {
        "error": f"{name} with {', '.join(fields)} is not callable on this MCP connection",
        "code": "OP_NOT_ON_MCP",
        "fields": list(fields),
        "instead": person_field_instead(name, fields[0]),
    }


def hidden_refusal(
    name: str, toolset: str | None, schema_profile: str | None = None
) -> dict[str, Any] | None:
    """The refusal for an op that exists but is kept off MCP: that it is not on
    MCP, and what to do instead, naming ops as the connection's listing does
    (its ``?toolset=`` and ``?schema_profile=``). None when `name` is not a
    hidden op."""
    from server.transport.mcp_tools import name_ops_for_toolset

    op = OPERATIONS_BY_NAME.get(name)
    if op is None or not is_hidden(name):
        return None
    if name in _WRITE_ALTERNATIVE and not routes_writes(toolset):
        instead = _READ_ONLY_CONNECTION
    else:
        default = _NEEDS_THE_USER if "dashboard" in op.reach else _NEEDS_AN_OPERATOR
        instead = name_ops_for_toolset(_INSTEAD.get(name, default), toolset, schema_profile)
    return {
        "error": f"{name} exists but is not callable on this MCP connection",
        "code": "OP_NOT_ON_MCP",
        "instead": instead,
    }


# Where a write a read-only connection refuses is served instead.
_WRITES_ELSEWHERE = "a connection on ?toolset=core+context routes writes by role"


def unreachable_body(name: str, op: Operation | None, writes: bool) -> dict[str, Any]:
    """The refusal of a call naming `name` on a connection whose `routes_writes` is
    `writes`, when no op `loom_op` routes there answers to it: `op` is the op it names, a
    write on a connection that routes reads only, or None for a name no op answers to.
    `did_you_mean` and `ops` hold the routed ops closest to the name, searched only for
    a name the answer can repeat (`shown_name`), with their arguments, so the retry
    needs no help call."""
    routed = [o.name for o in ALL_OPERATIONS if _routed(o, writes)]
    # The search is linear in the name: it runs only on a name the answer can repeat.
    near = (
        difflib.get_close_matches(name, routed, n=5, cutoff=0.6)
        if shown_name(name) is not None
        else []
    )
    where = f" on a read-only connection; {_WRITES_ELSEWHERE}" if op is not None else ""
    return {
        "error": f"no op {quoted_name(name)} reachable here{where}",
        "code": UNKNOWN_OP,
        "did_you_mean": near,
        "ops": [_row(OPERATIONS_BY_NAME[n]) for n in near[:3]],
        "hint": 'loom_op {"op": "help", "query": "<words>"} lists ops',
    }


def context_write_refusal(
    req_id: Any, op: Operation | None, toolset: str | None, auth: Any
) -> dict[str, Any] | None:
    """The answer to a direct `tools/call` of ``op`` on a connection whose toolset has a
    `context` part and routes reads only, when ``op`` is not a read (every write, and
    `assistant.ask`, which is not idempotent): the refusal `loom_op` answers there,
    ledgered as its refusal is. None otherwise: for a call that names no op or a hidden
    one, which `_call_tool` answers; on `readonly` alone, which keeps its rule that every
    op not hidden is callable by tool name; and on a union with a part that writes, which
    serves by role. ``auth`` is the verified token (None in open mode)."""
    if op is None or op.read_only or is_hidden(op.name):
        return None
    parts = _resolved_parts(toolset)
    if CONTEXT_TOOLSET not in parts or not _reads_only(parts):
        return None
    emit_token_refusal(op.name, auth, error_code=UNKNOWN_OP)
    return _result(req_id, unreachable_body(op.mcp_tool_name, op, writes=False), error=True)


def _envelope_refusal(keys: list[str], reads: str, hint: str) -> dict[str, Any]:
    """The refusal of a `loom_op` call carrying `keys` beside the ones it `reads`. Its text
    lists the keys together or names none (`quoted_names`), and `ignored_args` holds them
    as sent when they can be listed (`names_fit`)."""
    body: dict[str, Any] = {"code": "UNKNOWN_ARGUMENT", "hint": hint}
    if names_fit(keys):
        body["ignored_args"] = keys
    named = quoted_names(keys)
    if named is not None:
        return {"error": f"{reads}, not {named}; nothing ran", **body}
    return {
        "error": f"{reads}; a key beside them is too large or invalid to name; nothing ran",
        **body,
    }


def _result(req_id: Any, body: dict[str, Any], *, error: bool = False) -> dict[str, Any]:
    from server.core.errors import classified

    # The text block is the body as JSON, so it carries the error's class too.
    if error and body.get("code"):
        body = classified(body, 0)
    return _ok(
        req_id,
        {
            "content": [{"type": "text", "text": json_literal(body, default=str)}],
            "isError": error,
            "structuredContent": body,
        },
    )


# not a setting: the fixed allowance for a request's ID, which every answer to it repeats.
_MAX_REQUEST_ID_BYTES = 4096
REQUEST_ID_ERROR = (
    "The request id must be a string of valid UTF-8 and at most 4,096 bytes of escaped JSON, "
    f"other than {_TRANSPORT_ERROR_ID!r}, or an integer of at most 128 bits written without a "
    "fraction or an exponent"
)
# The refusal of a `loom_op` help query that cannot be listed (`shown_name`).
HELP_QUERY_ERROR = (
    "loom_op help 'query' must be valid UTF-8 and at most 2,046 bytes, counted as the longer "
    "of its escaped JSON and its percent-encoded form; nothing ran"
)


def private_op_name(req: dict[str, Any]) -> str | None:
    """The op that retains no payload a `tools/call` reaches, directly or through
    `loom_op`, or None."""
    params = req.get("params")
    if req.get("method") != "tools/call" or not isinstance(params, dict):
        return None
    name = params.get("name")
    if not isinstance(name, str):
        return None
    if name != LOOM_OP_TOOL_NAME:
        direct = TOOLS_BY_NAME.get(name)
        return direct.name if direct is not None and direct.retains_no_payload else None
    args = params.get("arguments")
    op = args.get("op") if isinstance(args, dict) else None
    if not isinstance(op, str):
        return None
    # The two spellings route() resolves: the exact name, then the first `_` as `.`.
    named = op.strip()
    for spelling in (named, named.replace("_", ".", 1)):
        if retains_no_payload(spelling):
            return spelling
    return None


def invalid_request_id(req: dict[str, Any]) -> bool:
    """Whether no answer can return the request's ID: it is not a string that encodes as
    UTF-8 within `_MAX_REQUEST_ID_BYTES` as escaped JSON, nor an integer of at most 128
    bits, or it is the transport's own (`_TRANSPORT_ERROR_ID`), which no request owns.
    Checked before routing or any refusal that repeats the ID."""
    request_id = req.get("id")
    if isinstance(request_id, str):
        return (
            request_id == _TRANSPORT_ERROR_ID
            or bounded_json_string_size(request_id, _MAX_REQUEST_ID_BYTES) is None
        )
    if type(request_id) is int:
        return request_id.bit_length() > 128
    return True


def _named(name: str) -> Operation | None:
    """The op `loom_op` names `name` (`memory_get` for `memory.get` too); never a hidden
    op."""
    for candidate in (name, name.replace("_", ".", 1)):
        op = OPERATIONS_BY_NAME.get(candidate)
        if op is not None and not is_hidden(op.name):
            return op
    return None


def op_of(req: Any) -> tuple[Operation | None, Any]:
    """The op a `tools/call` names and its arguments, read without a store: `loom_op`'s
    `op` as `route` resolves it, else the tool's own op. (None, arguments) for a call
    that names no op (`loom_op` help, an unknown name, `loom_activate`)."""
    params = req.get("params") if isinstance(req, dict) else None
    if not isinstance(params, dict):
        return None, None
    name, args = params.get("name"), params.get("arguments")
    if name == LOOM_OP_TOOL_NAME and isinstance(args, dict):
        return _named(str(args.get("op") or "").strip()), args.get("arguments")
    return TOOLS_BY_NAME.get(str(name or "")), args


def envelope_of(req: Any) -> Any:
    """The arguments of a `loom_op` call itself, which hold the op's own (`op_of`): on an
    assistant connection `route` leaves the call as it is, and the screen reads their
    `org` and `namespace`. None for any other call."""
    params = req.get("params") if isinstance(req, dict) else None
    if isinstance(params, dict) and params.get("name") == LOOM_OP_TOOL_NAME:
        return params.get("arguments")
    return None


def route(
    req: Any, *, toolset: str | None, auth: Any, schema_profile: str | None = None
) -> tuple[Any, dict[str, Any] | None]:
    """`(req, None)` unchanged unless it is a `loom_op` call; the rewritten
    `tools/call` for a real op; or `(req, response)` for help, and for the refusal of a
    hidden, unknown or unrouted op, a key the call's kind does not read
    (`_envelope_refusal`), a help query that cannot be listed or a non-object `arguments`.
    A direct call of a tool whose op `loom_op` would not route on a `context` connection
    gets the same refusal (`context_write_refusal`), so both come before the call's
    namespace screen. `auth` is the verified token (None in open mode) a refusal is
    ledgered as. ``toolset`` and ``schema_profile`` are the URL's selectors."""
    if not isinstance(req, dict) or req.get("method") != "tools/call":
        return req, None
    params = req.get("params")
    if not isinstance(params, dict):
        return req, None
    if params.get("name") != LOOM_OP_TOOL_NAME:
        op = TOOLS_BY_NAME.get(str(params.get("name") or ""))
        return req, context_write_refusal(req.get("id"), op, toolset, auth)
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        return req, None  # `_call_tool` answers INVALID_PARAMS
    from server.transport.mcp_tools import assistant_connection

    if assistant_connection(toolset):
        return req, None  # `_call_tool` refuses `loom_op` on the assistant toolset
    name = str(args.get("op") or "").strip()
    if name.lower() in LOOM_OP_HELP_NAMES:
        hint = 'call {"op": "help", "query": "<words>"}'
        if stray := _stray(args, _HELP_KEYS):
            body = _envelope_refusal(stray, "loom_op help reads only op and query", hint)
            return req, _result(req.get("id"), body, error=True)
        query = str(args.get("query") or "")
        # The word match runs only on a query that can be listed, as the close-match
        # search below runs only on such a name.
        if query and shown_name(query) is None:
            body = {"error": HELP_QUERY_ERROR, "code": "VALIDATION_FAILED", "hint": hint}
            return req, _result(req.get("id"), body, error=True)
        invocation.name_call("loom_op.help")
        return req, _result(req.get("id"), catalog(query, toolset=toolset))
    # a hidden op is not here, so its name gets hidden_refusal
    op = _named(name)
    writes = routes_writes(toolset)
    if op is None and (hidden := hidden_refusal(name, toolset, schema_profile)) is not None:
        emit_token_refusal(name, auth, error_code="OP_NOT_ON_MCP")
        return req, _result(req.get("id"), hidden, error=True)
    if op is None or not _routed(op, writes):
        if op is not None:  # a write on a read-only connection
            emit_token_refusal(op.name, auth, error_code=UNKNOWN_OP)
        return req, _result(req.get("id"), unreachable_body(name, op, writes), error=True)
    raw = args.get("arguments") or {}  # an empty value is no arguments, as for a listed tool
    stray = _stray(args, _OP_KEYS)
    if stray or not isinstance(raw, dict):
        hint = f'send its arguments as an object: {{"op": "{op.name}", "arguments": {{...}}}}'
        if stray:
            code = "UNKNOWN_ARGUMENT"
            body = _envelope_refusal(stray, "loom_op reads only op and arguments", hint)
        else:
            # A JSON string or a list the model wrote: a tool result, so it reads the hint.
            code = "VALIDATION_FAILED"
            error = "loom_op 'arguments' must be a JSON object; nothing ran"
            body = {"error": error, "code": code, "hint": hint}
        emit_token_refusal(op.name, auth, error_code=code)
        # The op's arguments ride the refusal, so the retry needs no help call.
        row = {k: v for k, v in _row(op).items() if k != "purpose"}
        body = {**body, **row}
        if op.error_detail is not None:
            # The op's own fields, as on its other refusals, before the text is rendered.
            body = op.error_detail(body, 0)
        return req, _result(req.get("id"), body, error=True)
    rewritten = {**req, "params": {**params, "name": op.mcp_tool_name, "arguments": dict(raw)}}
    return rewritten, None
