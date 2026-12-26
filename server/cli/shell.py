"""Shell clients of a running server (`ingest-transcript`, `memory-search`)
and `set-host` (platform admins in the operator's `.env`).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import unicodedata
from pathlib import Path
from typing import Any

from server.cli._client import (
    add_client_options,
    connect,
    error_line,
    json_headers,
    jwt_claims,
    not_signed_in,
    option,
    print_notes,
    printed_command,
    refusal_code,
    refusal_detail,
    refused_for_agent,
    renewed,
    run_notes,
    sdk_words,
    server_shown,
    undeclared_hint,
)
from server.cli._ingest_http import check_op
from server.cli._ingest_sessions import (
    Tally,
    finish_import,
    import_target,
    import_turns,
    ingest_jsonl_file,
    ingest_mode,
    interrupted,
    new_batch_id,
    no_token,
    prepare_args,
    run_sessions,
    run_undo,
)
from server.cli._paths import write_private
from server.cli._transcript_exports import ExportTurn
from server.cli._transcripts import CLIENT_IDS
from server.cli._transcripts.model import turn_msg_ids
from server.core.http_redirects import drop_location

# Skipped namespaces named one to a line; the rest are counted.
_SKIPPED_NAMED = 20


def _cmd_memory_search(args: argparse.Namespace) -> int:
    """Run memory.search from the shell.

    Default: human-readable list, then what the answer left out. With --json: the op's
    answer. With --json-agent: a self-describing
    {"command": "search", "query": ..., "results": [...]} envelope for
    line-oriented-JSON pipelines.
    """
    import asyncio
    import sys

    import httpx

    token, source = connect(args, own_client=True)
    if refused_for_agent(source):
        return 2
    headers = json_headers(token)
    # The token's org: authz checks the body's org against it.
    body = _search_body(args, args.org or str(jwt_claims(token).get("org") or "") or "dev")

    async def _go() -> int:
        hooks = {"response": [drop_location]}
        async with httpx.AsyncClient(timeout=30.0, event_hooks=hooks) as client:
            try:
                r = await _search_post(client, args.server_url, body, headers, token)
            except httpx.HTTPError as e:  # refused, timed out, dropped
                shown = server_shown(args.server_url)
                print(
                    f"  ✗ memory.search: no answer from {shown} ({type(e).__name__})",
                    file=sys.stderr,
                )
                return 1
            if r.status_code != 200:
                if refused := _type_refusal(args, r.status_code, r.content):
                    print(f"  ✗ memory.search: {refused}", file=sys.stderr)
                    return 1
                line = error_line(r.status_code, r.reason_phrase, r.content)
                print(f"  ✗ memory.search returned {line}", file=sys.stderr)
                if r.status_code == 401 and not token:
                    print(not_signed_in(args), file=sys.stderr)
                if hint := undeclared_hint(refusal_code(r.content)):
                    print(hint, file=sys.stderr)
                return 1
            try:
                data = r.json()
            except ValueError:
                data = None
            if not isinstance(data, dict):
                shown = server_shown(args.server_url)
                print(
                    f"  ✗ memory.search: {shown} did not answer a JSON object",
                    file=sys.stderr,
                )
                return 1
            if _filter_not_applied(args, data):
                return 1
            _print_answer(data, args)
            return 0

    return asyncio.run(_go())


def _search_body(args: argparse.Namespace, org: str) -> dict[str, Any]:
    """The memory.search request: a filter, a scope or `explain` only with its flag."""
    body: dict[str, Any] = {
        "org": org,
        "namespace": args.namespace,
        "agent": args.agent,
        "user_id": args.user_id,
        "query": args.query,
        "top_k": int(args.top_k),
        "search_mode": args.search_mode,
    }
    if args.namespace_scope:
        body["namespace_scope"] = args.namespace_scope
    if args.reviewed_only:
        # A namespace's default body tier may be one the filter refuses; the command
        # prints memory rows.
        body |= {"reviewed_only": True, "bodies": "full"}
    if args.since:
        body["since"] = args.since
    if args.until:
        body["until"] = args.until
    if args.entity_type:
        body["entity_type"] = args.entity_type
    if args.tags:
        body["tags"] = list(args.tags)
    if args.memory_type:
        body["memory_type"] = args.memory_type
    if args.explain:
        body["explain"] = True
    return body


# What the server's entity-type refusals (`server.memory.app.type_filter`) name as the way
# to list, add or accept entity types, each said here as the `loom ontology` command.
_LIST_TYPES = 'namespace.list_ontology {kind: "entity_type"}'
_ADD_TYPES = "namespace.register_ontology"
_ACCEPT_TYPE = "an admin accepts it"


def _type_refusal(args: argparse.Namespace, status: int, raw: bytes) -> str:
    """The server's text of an `--entity-type` that names no accepted entity type in the
    addressed namespace (422 `entity_type_unknown` or `entity_type_pending`), with the ops
    it names and a pending type's accept said as `loom ontology` commands; '' for any other
    answer. The rest of the text, the accepted types among it, is the server's."""
    if status != 422:
        return ""
    detail = refusal_detail(raw)
    if detail.get("reason") not in ("entity_type_unknown", "entity_type_pending"):
        return ""
    session, where = sdk_words(args), option("--namespace", args.namespace)
    kind, apply = ["--kind", "entity_type"], [*where, "--apply"]
    listing = printed_command(["loom", "ontology", "list", *kind], session, where)
    add = printed_command(["loom", "ontology", "set", "NAME", *kind], session, apply)
    accept = ["loom", "ontology", "accept", args.entity_type, *kind]
    said_as = {
        _LIST_TYPES: f"`{listing}`",
        _ADD_TYPES: f"`{add}`",
        _ACCEPT_TYPE: f"{_ACCEPT_TYPE} with `{printed_command(accept, session, apply)}`",
    }
    text = _one_line(detail.get("message"))
    for said, command in said_as.items():
        text = text.replace(said, command)
    return text


def _print_answer(data: dict[str, Any], args: argparse.Namespace) -> None:
    """The answer in the form the flags chose: the op's answer as served (`--json`), the
    agent envelope (`--json-agent`), or the text with its notes on standard error. The
    two JSON forms hold the notes, so they print nothing on standard error."""
    import json

    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
        return
    results = [h for h in data.get("results") or [] if isinstance(h, dict)]
    taken_up = [h for h in data.get("taken_up_results") or [] if isinstance(h, dict)]
    notes = [h for h in data.get("private_results") or [] if isinstance(h, dict)]
    if args.json_agent:
        envelope = {
            "command": "search",
            "query": args.query,
            "namespace": args.namespace,
            "results": [_agent_hit(h, args.explain) for h in results],
            "taken_up_results": [
                {**_agent_hit(h, args.explain), "author": h.get("author", "")} for h in taken_up
            ],
            **({"private_results": [_agent_hit(h, args.explain) for h in notes]} if notes else {}),
            **_left_out(data),
        }
        print(json.dumps(envelope, indent=2))
        return
    _print_text(data, results, taken_up, notes, args)


def _print_text(
    data: dict[str, Any],
    results: list[dict[str, Any]],
    taken_up: list[dict[str, Any]],
    notes: list[dict[str, Any]],
    args: argparse.Namespace,
) -> None:
    """The text form. Standard output: the line of an abstaining answer, the hits, then
    the namespaces the search did not read. With no hit, the server's sentence on where it
    looked (`searched`) stands in their place. Standard error, after them: the fields the
    server did not apply and what the answer is missing (`print_notes`)."""
    if data.get("abstain") is True:
        reason = _one_line(data.get("abstain_reason"))[:200]
        nearest = ": the hits below are the nearest memories, not matches." if results else "."
        print(f"  No confident match{f' ({reason})' if reason else ''}{nearest}")
    if not results and not taken_up and not notes:
        print(f"  {_one_line(data.get('searched')) or '(no hits)'}")
    else:
        _print_home(results, args)
        _print_beside(taken_up, "taken up", args.explain)
        _print_beside(notes, "your private notes", args.explain)
    skipped = _strings(data, "namespaces_skipped")
    for namespace in skipped[:_SKIPPED_NAMED]:
        print(f"  Not searched: {_one_line(namespace)}")
    if len(skipped) > _SKIPPED_NAMED:
        print(f"  and {len(skipped) - _SKIPPED_NAMED} more")
    if skipped:
        print("  Pass a namespace above as --namespace to search it.")
    _print_type_check(data, args.entity_type)
    print_notes(data)


def _print_type_check(data: dict[str, Any], entity_type: str | None) -> None:
    """What an `--entity-type` search's `type_check` says: the namespaces it did not search
    and those it checked on the ranked hits alone, and whether it left out hits it could not
    check."""
    check = data.get("type_check")
    if not isinstance(check, dict):
        return
    for namespace in _strings(check, "skipped"):
        print(
            f"  {entity_type} is not an accepted entity type in {_one_line(namespace)}; "
            "not searched"
        )
    for namespace in _strings(check, "ranked_only"):
        print(
            f"  {entity_type} checked on the ranked hits alone in {_one_line(namespace)}, "
            "so fewer hits may show"
        )
    if check.get("partial") is True:
        print("  Some hits could not be type-checked and were left out.")


def _strings(data: dict[str, Any], name: str) -> list[str]:
    """The answer's list `name`, in its order: an entry that is not a string is skipped,
    and a value that is not a list reads as empty."""
    value = data.get(name)
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _left_out(data: dict[str, Any]) -> dict[str, Any]:
    """The `--json-agent` envelope's keys for where an answer with no hit looked, and what
    the answer skipped, could not match with confidence, fell back on or did not apply, each
    only when the answer has it."""
    out: dict[str, Any] = {}
    if searched := data.get("searched"):
        out["searched"] = searched
    if skipped := _strings(data, "namespaces_skipped"):
        out["namespaces_skipped"] = skipped
    if data.get("abstain") is True:
        out["abstain"] = True
        out["abstain_code"] = data.get("abstain_code") or ""
        out["abstain_reason"] = data.get("abstain_reason") or ""
    if degraded := _strings(data, "degraded"):
        out["degraded"] = degraded
    if ignored := _strings(data, "ignored_args"):
        out["ignored_args"] = ignored
    if isinstance(check := data.get("type_check"), dict):
        out["type_check"] = check
    return out


def _why(hit: dict[str, Any], explain: bool) -> str:
    """Why a hit ranked where it did, as `loom_search` words it (`why_note`); "" without
    `--explain` or with nothing to explain. The import loads the operation registry, so
    it happens only with the flag."""
    if not explain:
        return ""
    from server.transport.mcp_tools import why_note

    return why_note(hit)


async def _search_post(
    client: Any, server_url: str, body: dict[str, Any], headers: dict[str, str], token: str
) -> Any:
    """POST memory.search. A 401 to a `loom login` session's token is answered by one
    refresh and one resend; the second answer stands."""
    import asyncio

    url = f"{server_url}/v1/memory.search"
    r = await client.post(url, json=body, headers=headers)
    if r.status_code == 401 and (newer := await asyncio.to_thread(renewed, token, url)):
        headers["Authorization"] = f"Bearer {newer}"
        r = await client.post(url, json=body, headers=headers)
    return r


# The filter flags whose field a server that does not know it answers without.
_FILTER_FLAGS = (
    ("reviewed_only", "--reviewed-only"),
    ("since", "--since"),
    ("until", "--until"),
    ("entity_type", "--entity-type"),
)


def _filter_not_applied(args: argparse.Namespace, data: dict[str, Any]) -> bool:
    """Whether the server ignored `--reviewed-only`, `--since`, `--until` or `--entity-type`, and so
    answered unfiltered hits: says which on stderr, and in the `--json-agent` envelope,
    so that none is printed."""
    import json
    import sys

    ignored = data.get("ignored_args") or []
    flags = [flag for field, flag in _FILTER_FLAGS if getattr(args, field) and field in ignored]
    if not flags:
        return False
    error = f"this server did not apply {' and '.join(flags)}"
    if args.json_agent:
        envelope = {
            "command": "search",
            "query": args.query,
            "namespace": args.namespace,
            "results": [],
            "taken_up_results": [],
            "error": error,
        }
        print(json.dumps(envelope, indent=2))
    print(error, file=sys.stderr)
    return True


def _print_home(results: list[dict[str, Any]], args: argparse.Namespace) -> None:
    """The hits of the addressed namespace, numbered, each with its excerpt, which opens
    with the hit's label (`_hit_label`) under one legend line naming the labels printed and
    ends with what became of its code (`_code_note`).
    Under a definition whose guidance carries a dispute object, one item per other claim: data
    with its own writer, under a lead that prefers no claim, its body on one line. A
    claim that is itself a hit is printed once: its excerpt starts with the lead. A
    disputed definition whose dispute object is incomplete says so: once for the
    definitions that share a key with it, after the last of them printed, and after the
    read that lists every claim when no line named it yet. Under `--explain` a hit's
    last line says why it ranked there."""
    from server.memory.domain import served_label
    from server.memory.domain.context_layout import (
        dispute_item_line,
        dispute_of,
        place_dispute_items,
        unshown_note,
        unshown_notes,
    )

    if results:
        print(f"  {len(results)} hit(s) for {args.query!r}:")
    else:
        print(f"  (no hits in {_one_line(args.namespace)})")
    labels = [_hit_label(h) for h in results]
    if legend := served_label.legend(labels):
        print(f"  {legend}")
    disputes = [
        (
            str(h.get("memory_key") or "")
            if (h.get("namespace") or args.namespace) == args.namespace
            else "",
            dispute_of(h.get("use_guidance")),
        )
        for h in results
    ]
    leads, under = place_dispute_items(disputes)
    read_named = False
    rows = zip(results, labels, leads, under, unshown_notes(disputes), strict=True)
    for i, (h, label, lead, claims, noted) in enumerate(rows, 1):
        src = _one_line(h.get("source", "fact"))
        src_tag = "" if src == "fact" else f"[{src}] "
        key = _one_line(h.get("memory_key"))
        excerpt = _one_line(h.get("content_excerpt"))[:160]
        sim = h.get("similarity", 0.0)
        print(f"  {i:2d}. {src_tag}{key}  (sim={sim:.3f})")
        # The label opens the excerpt's line and the code note follows it, so the cut at 160
        # characters drops neither.
        opening = f"{served_label.lead(label)}{_one_line(lead) + ' ' if lead else ''}"
        lines = [f"{opening}{excerpt}{_code_note(h)}"]
        for claim in claims:
            lines.append(_one_line(dispute_item_line(claim, body_chars=160, read=not read_named)))
            read_named = True
        if noted:
            lines[-1] += unshown_note(read=not read_named)
            read_named = True
        if why := _one_line(_why(h, args.explain)):
            lines.append(f"why: {why}")
        for line in lines:
            print(f"      {line}")


def _hit_label(h: dict[str, Any]) -> str:
    """The one parenthetical a hit's line carries, as `loom_search` prints it
    (`served_label.line_label`): out of date, contradicted by a user, refuted or set
    aside, undecided, an unconfirmed discussion decision, or the hit's scope; "" for
    none."""
    from server.memory.domain import served_label

    label = served_label.line_label(
        str(h.get("stage") or ""),
        str(h.get("said_by") or ""),
        h.get("event"),
        not_current=served_label.not_current_of(h),
        contradicted_on=str(h.get("contradicted_by_user") or ""),
        scope=str(h.get("fact_scope_label") or ""),
        unconfirmed=served_label.unconfirmed_of(h),
    )
    return _one_line(label)


def _code_note(h: dict[str, Any]) -> str:
    """What a hit's line says after its excerpt of the code its memory is about
    (`code_change.note`): changed, gone or moved since the memory was written; "" for code
    that stands and for a memory that names none."""
    from server.memory.domain import code_change

    state, commit = str(h.get("code_state") or ""), str(h.get("code_changed_since") or "")
    return _one_line(code_change.note(state, commit, h.get("code_moved") or []))


def _agent_hit(h: dict[str, Any], explain: bool) -> dict[str, Any]:
    """One hit of the `--json-agent` envelope, with its use guidance as served. An
    undecided hit keeps its `stage` and `said_by`, as an MCP result does, an out-of-date
    one its `event`: the PR or issue, the day and, on a server with sign-in, the writer, one
    whose code is not what it was written against its `code_state` and the commit, and one
    kept for a session, a branch or a person its scope's label. Under `--explain` a hit with
    a reason for its rank carries it as `why`, the key an MCP result uses."""
    from server.memory.domain.code_change import STALE

    hit = {
        "memory_key": h.get("memory_key"),
        "content": h.get("content_excerpt"),
        "similarity": h.get("similarity"),
        "source": h.get("source", "fact"),
        "temporal_anchor": h.get("temporal_anchor", ""),
        "namespace": h.get("namespace", ""),
    }
    if h.get("use_guidance") is not None:
        hit["use_guidance"] = h["use_guidance"]
    if h.get("stage") == "undecided":
        hit["stage"] = "undecided"
        hit["said_by"] = h.get("said_by") or ""
    if h.get("event"):
        hit["event"] = h["event"]
    if h.get("code_state") in STALE:
        hit["code_state"] = h["code_state"]
        hit["code_changed_since"] = h.get("code_changed_since") or ""
    if h.get("fact_scope_label"):
        hit["fact_scope_label"] = h["fact_scope_label"]
    if why := _why(h, explain):
        hit["why"] = why
    return hit


def _one_line(text: object) -> str:
    """`text` on one terminal line: each control character becomes a space, so a stored
    value cannot start a line of its own or move the cursor."""
    return "".join(" " if unicodedata.category(c) == "Cc" else c for c in str(text or ""))


def _print_beside(hits: list[dict[str, Any]], what: str, explain: bool) -> None:
    """The hits a search answers beside its own, in the order answered, each namespace's
    under one heading line that says `what` they are, each excerpt opening with the hit's
    label (`_hit_label`), under one legend line naming the labels printed, and ending with
    what became of its code (`_code_note`). With `explain` a hit's last line says why it
    ranked there."""
    from server.memory.domain import served_label

    labels = [_hit_label(h) for h in hits]
    # A line names its writer ("by dana"): the legend says that is whose session saved it.
    writer_shown = any(h.get("author") for h in hits)
    if legend := served_label.legend(labels, writer_shown=writer_shown):
        print(f"  {legend}")
    groups: dict[str, list[tuple[dict[str, Any], str]]] = {}
    for h, label in zip(hits, labels, strict=True):
        groups.setdefault(str(h.get("namespace") or ""), []).append((h, label))
    for namespace, group in groups.items():
        print(f"  From {_one_line(namespace)} ({what}):")
        for i, (h, label) in enumerate(group, 1):
            author = _one_line(h.get("author"))
            by = f"  by {author}" if author else ""
            sim = float(h.get("similarity") or 0.0)
            print(f"  {i:2d}. {_one_line(h.get('memory_key'))}  (sim={sim:.3f}){by}")
            excerpt = _one_line(h.get("content_excerpt"))[:160]
            print(f"      {served_label.lead(label)}{excerpt}{_code_note(h)}")
            if why := _one_line(_why(h, explain)):
                print(f"      why: {why}")


def _default_thread_id(src: Path) -> str:
    """The thread a transcript file lands in: its resolved path, so editing or
    re-exporting the file appends to the same thread instead of starting one."""
    return f"ingest-{hashlib.sha256(str(src).encode()).hexdigest()[:16]}"


def _select_export_conversations(
    args: argparse.Namespace, fmt: str, convs: list[Any]
) -> list[Any] | None:
    """Filter and pick conversations from an export; return None if user quit or errored."""
    from server.cli._transcript_exports import (
        filter_conversations,
        format_conversation_table,
        parse_date_bound,
        parse_selection,
    )

    try:
        since_raw = str(getattr(args, "since", "") or "")
        until_raw = str(getattr(args, "until", "") or "")
        since = parse_date_bound(since_raw) if since_raw else None
        until = parse_date_bound(until_raw, end_of_day=True) if until_raw else None
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return None

    filtered = filter_conversations(
        convs,
        title=str(getattr(args, "title", "") or ""),
        since=since,
        until=until,
    )
    if getattr(args, "list", False):
        print(format_conversation_table(fmt, filtered))
        return []
    if not filtered:
        print(f"Detected {fmt} export: 0 matching conversation(s).")
        return []

    select_spec = str(getattr(args, "select", "") or "").strip()
    if select_spec:
        try:
            return parse_selection(select_spec, filtered)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return None

    if sys.stdin.isatty() and not getattr(args, "dry_run", False):
        print(format_conversation_table(fmt, filtered))
        try:
            reply = input("Select conversations to import (e.g. 1,3-5, all, or q to quit): ")
        except EOFError:
            return []
        try:
            return parse_selection(reply, filtered)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return None

    if not getattr(args, "dry_run", False) and not any(
        str(getattr(args, name, "") or "").strip() for name in ("title", "since", "until")
    ):
        print(
            "ERROR: non-interactive imports require --select (use --select all for everything) "
            "or a title/date filter.",
            file=sys.stderr,
        )
        return None
    return filtered


def _ingest_export_zip(args: argparse.Namespace, src: Path, token: str) -> int:
    """Read a Claude or ChatGPT `.zip` export, select conversations, redact, and import."""
    from server.cli._transcript_exports import (
        read_export_zip,
        redact_head,
        sanitize_display_title,
    )

    try:
        fmt, convs = read_export_zip(src)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 4

    picked = _select_export_conversations(args, fmt, convs)
    if picked is None:
        return 4
    if not picked:
        return 0
    if args.thread_id and len(picked) > 1:
        print(
            "ERROR: --thread-id can only be used when importing a single conversation",
            file=sys.stderr,
        )
        return 4

    if args.dry_run:
        total_turns = sum(len(c.turns) for c in picked)
        print(f"would ingest {total_turns} turns across {len(picked)} {fmt} conversation(s)")
        for c in picked:
            tid = sanitize_display_title(args.thread_id or c.conv_id)
            print(f"  {tid} ({len(c.turns)} turns): {sanitize_display_title(c.title)}")
        return 0

    target = import_target(args, token, new_batch_id())
    cap_code = check_op(target.base, target.headers, "conversation.import", "importing exports")
    if cap_code != 0:
        return cap_code
    tally = Tally()
    try:
        for c in picked:
            redacted = [
                ExportTurn(t.role, redact_head(t.content, token=token), t.msg_id, t.ts)
                for t in c.turns
            ]
            import_turns(
                target,
                thread_id=args.thread_id or c.conv_id,
                turns=redacted,
                source="",
                use_import=True,
                tally=tally,
            )
            if tally.rc or tally.logging_off:
                break
    except KeyboardInterrupt:
        return interrupted(target, tally)
    done = (
        f"✓ ingested {tally.written} turns across {len(picked)} {fmt} conversation(s) "
        f"on {target.namespace} ({tally.duplicate + tally.deleted} skipped)"
    )
    return finish_import(target, tally, done, use_import=True)


def _parse_file_turns(src: Path) -> tuple[list[dict[str, str]], int]:
    """Parse a .json or .md transcript file into (turns, error_rc)."""
    import json as _json
    import re

    turns: list[dict[str, str]] = []
    raw = src.read_text(encoding="utf-8")
    if src.suffix.lower() == ".json":
        try:
            parsed = _json.loads(raw)
        except _json.JSONDecodeError as e:
            print(f"ERROR: invalid JSON in {src}: {e}", file=sys.stderr)
            return [], 4
        if not isinstance(parsed, list):
            print(
                "ERROR: JSON must be a top-level array of {role, content} objects",
                file=sys.stderr,
            )
            return [], 4
        for i, item in enumerate(parsed):
            if not isinstance(item, dict) or "role" not in item or "content" not in item:
                print(f"ERROR: item {i} missing role/content", file=sys.stderr)
                return [], 4
            turns.append({"role": str(item["role"]), "content": str(item["content"])})
    else:
        header_re = re.compile(r"^\s*#\s*(user|assistant|system|tool)\s*$", re.IGNORECASE)
        current_role: str | None = None
        current_body: list[str] = []
        for line in raw.splitlines():
            m = header_re.match(line)
            if m:
                if current_role is not None and current_body:
                    turns.append(
                        {
                            "role": current_role,
                            "content": "\n".join(current_body).strip(),
                        }
                    )
                current_role = m.group(1).lower()
                current_body = []
            elif current_role is not None:
                current_body.append(line)
        if current_role is not None and current_body:
            turns.append({"role": current_role, "content": "\n".join(current_body).strip()})

    turns = [t for t in turns if t["content"].strip()]
    if not turns:
        print(
            f"ERROR: no valid turns parsed from {src}. Expected JSON array of {{role, content}} "
            "or markdown with `# user` / `# assistant` headers.",
            file=sys.stderr,
        )
        return [], 5
    return turns, 0


def _home() -> Path:
    # `HOME` wins over the OS home folder on every OS, as the coding-agent plugin reads it.
    return Path(os.environ.get("HOME") or Path.home())


def _ingest_file(args: argparse.Namespace) -> int:
    """`--file`: a `.zip` export, a `.jsonl` session, or a `.json`/`.md` chat into one
    thread; writes unless --dry-run."""
    if getattr(args, "list", False):
        # Listing reads only the local archive: it needs no token or namespace.
        listed = Path(args.file).expanduser().resolve()
        if not listed.is_file():
            print(f"ERROR: file not found: {listed}", file=sys.stderr)
            return 3
        return _ingest_export_zip(args, listed, "")

    token = ""
    if not args.dry_run:
        token, source = connect(args)
        if refused_for_agent(source):
            return 2
        if not token:
            print(no_token(args), file=sys.stderr)
            return 2
    if not getattr(args, "namespace", None):
        print("ERROR: --namespace is required with --file", file=sys.stderr)
        return 2

    src = Path(args.file).expanduser().resolve()
    if not src.is_file():
        print(f"ERROR: file not found: {src}", file=sys.stderr)
        return 3
    suffix = src.suffix.lower()
    if suffix == ".zip":
        return _ingest_export_zip(args, src, token)
    thread_id = getattr(args, "thread_id", None) or _default_thread_id(src)
    if suffix == ".jsonl":
        return ingest_jsonl_file(
            args, src, token, thread_id=thread_id, home=_home(), env=os.environ
        )

    turns, parse_rc = _parse_file_turns(src)
    if parse_rc != 0:
        return parse_rc
    if args.dry_run:
        # Counts and sizes only: the transcript text stays out of the terminal
        # and whatever log captures it.
        print(f"would ingest {len(turns)} turns into thread {thread_id}")
        for i, t in enumerate(turns):
            print(f"  [{i}] {len(t['content'].encode('utf-8'))} bytes")
        return 0

    target = import_target(args, token, new_batch_id())
    ids = turn_msg_ids([(t["role"], t["content"]) for t in turns])
    export = [
        ExportTurn(t["role"], t["content"], mid, None) for t, mid in zip(turns, ids, strict=True)
    ]
    # No source times in these formats: conversation.append stamps each turn now.
    tally = Tally()
    try:
        import_turns(
            target, thread_id=thread_id, turns=export, source="", use_import=False, tally=tally
        )
    except KeyboardInterrupt:
        return interrupted(target, tally)
    done = f"✓ ingested {tally.written} turns into thread {thread_id} on {target.namespace}"
    return finish_import(target, tally, done, use_import=False)


@run_notes()
def _cmd_ingest_transcript(args: argparse.Namespace) -> int:
    """Import chat history into Loom's conversation record.

    Without --file: the sessions coding tools keep on this machine (the current
    checkout's, or --project, --client, --discover), listed unless --apply; with
    --extract the turns an import writes are also extracted into memories. With
    --undo: the turns one earlier run wrote. With --file, one file, written unless
    --dry-run:
      - .zip: Claude or ChatGPT account data export archive.
      - .jsonl: Claude Code or Codex session transcript.
      - .json: an array of {role, content} objects.
      - .md (default): markdown with `# user` / `# assistant` H1 headers;
        content is everything between two headers.
    """
    rc = prepare_args(args)
    if rc is not None:
        return rc
    mode = ingest_mode(args)
    if mode == "undo":
        return run_undo(args)
    if mode == "sessions":
        return run_sessions(
            args, home=_home(), env=os.environ, platform=sys.platform, cwd=Path.cwd()
        )
    return _ingest_file(args)


def _cmd_set_host(args: argparse.Namespace) -> int:
    """Write LOOM_PLATFORM_ADMINS into the operator's .env so the designated
    hosts auto-promote to platform_admin on next login. Idempotent.

    An email promotes an SSO (OIDC) sign-in with that verified email; a login
    handle (the namespace a person signed up with) promotes that password
    account. Requires a container restart to take effect (the docker compose
    command is printed).
    """
    from server.core.naming import validate_namespace_name

    # Split on commas + flatten + lowercase + dedupe, rejecting anything that
    # is neither an email nor a login handle.
    raw: list[str] = []
    for token in args.emails:
        raw.extend(part.strip() for part in token.split(",") if part.strip())
    incoming: list[str] = []
    for e in raw:
        low = e.lower()
        if "@" in low:
            valid = "." in low.split("@", 1)[1]
        else:
            try:
                validate_namespace_name(low)
                valid = True
            except ValueError:
                valid = False
        if not valid:
            print(f"ERROR: not an email or a login handle: {e!r}", file=sys.stderr)
            return 2
        if low not in incoming:
            incoming.append(low)

    env_path = Path(args.env_file).expanduser().resolve()
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    elif not args.dry_run:
        env_path.parent.mkdir(parents=True, exist_ok=True)

    # Locate the LOOM_PLATFORM_ADMINS line; track its value so --append unions.
    key = "LOOM_PLATFORM_ADMINS"
    existing_value = ""
    found_idx = -1
    for i, raw_line in enumerate(lines):
        s = raw_line.lstrip()
        if s.startswith("#"):
            continue
        if "=" not in s:
            continue
        k, _, v = s.partition("=")
        if k.strip() == key:
            found_idx = i
            existing_value = v.strip().strip('"').strip("'")
            break

    if args.append and existing_value:
        existing: list[str] = []
        for part in existing_value.split(","):
            t = part.strip().lower()
            if t and t not in existing:
                existing.append(t)
        final = existing[:]
        for e in incoming:
            if e not in final:
                final.append(e)
    else:
        final = incoming

    new_line = f"{key}={','.join(final)}"

    if args.dry_run:
        print(f"would write to: {env_path}")
        print(f"  old: {key}={existing_value or '(unset)'}")
        print(f"  new: {new_line}")
        return 0

    if found_idx >= 0:
        lines[found_idx] = new_line
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("# Operators of this Loom — promoted to platform_admin at their next login.")
        lines.append(new_line)

    text = "\n".join(lines)
    write_private(env_path, text if text.endswith("\n") else text + "\n")

    print(f"✓ wrote {key} → {env_path}")
    print(f"  hosts: {', '.join(final)}")
    print("  next: restart Loom so the new env is picked up:")
    print(
        "    docker compose --env-file .env -f compose.yaml -f dev/docker-compose.dev.yml"
        " --profile bundled up -d --force-recreate loom"
    )
    print(
        "  then have each host sign out and back in to the dashboard"
        " to mint a fresh platform_admin JWT."
    )
    return 0


def _newest_arg(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from err
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0 (got {value})")
    return value


def _retention_days_arg(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from err
    if not 0 <= value <= 36500:
        raise argparse.ArgumentTypeError(f"must be between 0 and 36500 (got {value})")
    return value


def _add_memory_search_parser(sub: Any) -> None:
    """`loom memory-search` and its flags."""
    p_msearch = sub.add_parser(
        "memory-search",
        help=(
            "Print one line per memory.search hit, with filter flags; --json-agent emits a "
            "`{command, results}` JSON envelope for agent pipelines. `loom memory search` "
            "sends the same operation with `name=value` fields and the token's default "
            "namespace."
        ),
    )
    add_client_options(p_msearch)
    p_msearch.add_argument("--org", default="", help="default: the token's org, else dev")
    p_msearch.add_argument("--namespace", required=True, help="Namespace to search.")
    p_msearch.add_argument(
        "--agent", default="*", help="only this agent's memories (default: every agent's)"
    )
    p_msearch.add_argument(
        "--user-id",
        default="-",
        help="User to filter the search by (default '-' leaves the user filter unset, "
        "so rows written for any user can match).",
    )
    p_msearch.add_argument("--query", required=True, help="Text to search for.")
    p_msearch.add_argument(
        "--top-k", type=int, default=10, help="Number of results to print (default 10)."
    )
    p_msearch.add_argument(
        "--search-mode",
        default="bm25_hybrid",
        help="semantic, lexical, hybrid, bm25_hybrid, related, graph, rrf or temporal "
        "(default bm25_hybrid).",
    )
    p_msearch.add_argument(
        "--namespace-scope",
        choices=["this", "all_mine", "taken_up"],
        default=None,
        help="Namespaces to read: this (the addressed one), all_mine (also your own "
        "namespaces) or taken_up (the addressed one, and up to three hits from the "
        "namespaces you took up, printed after it). Default: the deployment's.",
    )
    p_msearch.add_argument(
        "--reviewed-only",
        action="store_true",
        help="only rows a person other than the writer verified at their current text",
    )
    p_msearch.add_argument(
        "--since",
        default=None,
        metavar="TIME",
        help="Only rows dated at or after this ISO 8601 time with an offset "
        "(2026-11-02T00:00:00Z): when what a row states happened, else when it was written.",
    )
    p_msearch.add_argument(
        "--until",
        default=None,
        metavar="TIME",
        help="Only rows dated at or before this ISO 8601 time with an offset, by the same date.",
    )
    p_msearch.add_argument(
        "--entity-type",
        default=None,
        metavar="TYPE",
        help="Only rows naming an entity of this accepted entity type or one of its subtypes.",
    )
    p_msearch.add_argument(
        "--tag",
        action="append",
        dest="tags",
        default=None,
        metavar="TAG",
        help="Only memories that carry this tag; repeat the flag to match any of several.",
    )
    p_msearch.add_argument(
        "--type",
        dest="memory_type",
        default=None,
        metavar="TYPE",
        help="Only memories of this type: semantic, procedural, preference, reflection or "
        "decision (default: every type but reflection).",
    )
    p_msearch.add_argument(
        "--explain",
        action="store_true",
        help="Print under each hit why it ranked there, as the server reports it, at any --top-k.",
    )
    form = p_msearch.add_mutually_exclusive_group()
    form.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    form.add_argument(
        "--json-agent",
        action="store_true",
        help="Emit a `{command, query, namespace, results, taken_up_results}` JSON envelope "
        "on stdout for agent pipelines (Aider, Continue, OpenCode, etc.); it also carries "
        "`private_results`, `namespaces_skipped`, `abstain`, `degraded`, `ignored_args` "
        "and `type_check` when the answer has them.",
    )
    p_msearch.set_defaults(func=_cmd_memory_search)


def _add_shell_client_parsers(sub: Any) -> None:
    """The shell clients of a running server: `ingest-transcript`, `memory-search`
    and `set-host`."""
    p_ingest = sub.add_parser(
        "ingest-transcript",
        help=(
            "Import into Loom's conversation record the sessions coding tools keep on this "
            "machine, a transcript file, or a Claude or ChatGPT export .zip. Sessions of "
            "Claude Code, Codex, Gemini CLI, opencode, GitHub Copilot (VS Code chat and "
            "Copilot CLI) and Cursor are listed unless --apply; --undo removes what one "
            "earlier run wrote."
        ),
    )
    add_client_options(p_ingest)
    p_ingest.add_argument("--org", default="", help="default: the token's org, else dev")
    p_ingest.add_argument(
        "--namespace",
        default=None,
        help="Namespace to import into (required with --file, --apply and --undo).",
    )
    p_ingest.add_argument(
        "--agent",
        default="ingest-cli",
        help="Agent identifier on the conversation rows (default ingest-cli).",
    )
    p_ingest.add_argument(
        "--thread-id",
        default=None,
        help="Thread to append to (default: a hash of the file's resolved path, so "
        "re-ingesting an edited file adds only its new turns).",
    )
    p_ingest.add_argument(
        "--file",
        default=None,
        help="Path to one transcript file: a Claude Code or Codex .jsonl session, markdown "
        "(`# user` / `# assistant`), a JSON array of {role, content} objects, or a "
        "Claude/ChatGPT export .zip. The other clients' sessions are found by --project, "
        "--client and --discover.",
    )
    p_ingest.add_argument(
        "--discover",
        action="store_true",
        help="List local sessions of every client (Claude Code, Codex, Gemini CLI, "
        "opencode, VS Code chat, Copilot CLI, Cursor) by project; with --apply, import "
        "them all.",
    )
    p_ingest.add_argument(
        "--project",
        action="append",
        default=[],
        help="Project name or path whose Claude Code, Codex, Gemini CLI, opencode, VS Code "
        "chat, Copilot CLI and Cursor sessions to import (repeatable; default: the "
        "checkout of the current folder).",
    )
    p_ingest.add_argument(
        "--client",
        action="append",
        choices=CLIENT_IDS,
        default=[],
        help="Only sessions of this client (repeatable): " + ", ".join(CLIENT_IDS) + ".",
    )
    p_ingest.add_argument(
        "--extract",
        action="store_true",
        help="Also have the server extract memories, stored as imported, from the turns of "
        "the Claude Code, Codex and Cursor sessions the import writes, in the windows the "
        "coding-agent plugins send; needs a server with "
        "LOOM_MEMORY_EXTRACT_DECLARED_SOURCE_CLASS on. A later run does not extract turns "
        "it finds stored.",
    )
    p_ingest.add_argument(
        "--undo",
        default="",
        help="Remove the turns of one earlier import (its imp_… batch id); a dry run "
        "unless --apply.",
    )
    p_ingest.add_argument(
        "--newest",
        type=_newest_arg,
        default=0,
        help="Import at most the N newest sessions per run (0 = all).",
    )
    p_ingest.add_argument(
        "--retention-days",
        type=_retention_days_arg,
        default=None,
        help="Skip sessions whose last turn is older than N days (0 = the namespace setting).",
    )
    p_ingest.add_argument(
        "--list",
        action="store_true",
        help="For .zip exports: detect the format, list conversations by title, "
        "date and message count, and exit without writing.",
    )
    p_ingest.add_argument(
        "--title",
        default="",
        help="For .zip exports: filter conversations whose title contains this text.",
    )
    p_ingest.add_argument(
        "--since",
        default="",
        help="Sessions (and .zip conversations) on or after this date (YYYY-MM-DD).",
    )
    p_ingest.add_argument(
        "--until",
        default="",
        help="Sessions (and .zip conversations) on or before this date (YYYY-MM-DD).",
    )
    p_ingest.add_argument(
        "--select",
        default="",
        help="For .zip exports: conversations to import (all, 1,3-5, or conversation IDs).",
    )
    # Not add_apply_flags: --file writes by default, so prepare_args resolves the default.
    apply = p_ingest.add_mutually_exclusive_group()
    apply.add_argument(
        "--apply",
        dest="dry_run",
        action="store_false",
        help="Import the listed sessions or remove the --undo batch (default: a dry run, "
        "except with --file, which writes without it).",
    )
    apply.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Report what would be written and write nothing (the default, except with "
        "--file); with --file, print the turn count and each turn's size in bytes, never "
        "its text.",
    )
    p_ingest.set_defaults(dry_run=None, apply_gated=False)
    p_ingest.set_defaults(func=_cmd_ingest_transcript)

    _add_memory_search_parser(sub)

    p_host = sub.add_parser(
        "set-host",
        help=(
            "Designate the Loom host(s) for this deployment. Writes the "
            "given login handle(s) or email(s) to LOOM_PLATFORM_ADMINS in the "
            ".env (--env-file, default ./.env): a handle promotes that password "
            "account to platform_admin, an email promotes an SSO sign-in with "
            "that verified email. Multiple OK (on-call rotation, co-operators, "
            "etc.). Re-login required after to pick up the role."
        ),
    )
    p_host.add_argument(
        "emails",
        nargs="+",
        help="Operator login handle(s) or SSO email(s). Comma-separated also works. Replaces "
        "the existing LOOM_PLATFORM_ADMINS list — pass --append to "
        "extend instead.",
    )
    p_host.add_argument(
        "--env-file",
        default=".env",
        help="Path to the .env to update (default: .env at cwd).",
    )
    p_host.add_argument(
        "--append",
        action="store_true",
        help="Add to the existing host list instead of replacing it.",
    )
    p_host.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without writing.",
    )
    p_host.set_defaults(func=_cmd_set_host)
