"""`loom login | logout | whoami | call | token | connect | pointers | curator | skill |
copy-rule | proposals | review | history | corrections | reports | worklist | holds | audit |
compliance | erasure | sources | live | memory | namespace | instructions | repo-group | docs |
agent-use | rename-plan | lookup | suites | definitions | ontology | facts | learnings |
stewardship | tasks | git-hook | session | runs | guardrails | why | pr | catch-up |
questions | parity | scip-upload`:
use the dashboard's API from a terminal or an agent's shell. `python -m loom …` runs it
with only the SDK installed; the server's `loom` command hands these commands to it.

`loom call` reaches the whole API with the stored session (or LOOM_API_KEY):

  loom call memory.search query="deploy window" top_k=5 --namespace support
  loom call /v1/me/service_accounts
  loom call /v1/me/service_accounts.create --data '{"name": "ci", "namespaces": ["support"]}'

`loom call <op> --help` prints the op's reference as the server documents it, and the
fields the installed SDK knows when the server cannot be asked. `loom call --list
[PREFIX]` lists the server's operations with the role each needs and marks the ones
this SDK lacks.

`loom token` makes, lists and revokes your own tokens (`loom token --help`).

`loom pointers` reads a task prompt on standard input and prints the code pointer
block to put above it (`loom pointers --help`).

`loom curator status` reports a namespace's proposal queue and the facts that need a
second look (`loom curator --help`).

`loom skill list` and `loom skill show` read the skills the server holds,
`loom skill check <dir>` checks a skill folder against the server's package rules,
`loom skill save <dir>` saves one as a namespace's draft, `loom skill delete` deletes
a revision or a whole skill, `loom skill pull` writes a published skill to a folder and
`loom skill status` compares such folders with the server (`loom skill --help`).

`loom copy-rule run <rule_id>` previews a namespace's copy rule, and with `--apply`
proposes each new match; `loom copy-rule schedule <rule_id>` stores the owner's consent
that the rule runs unattended at the revision previewed, and `loom copy-rule list`
prints a namespace's rules with their schedules (`loom copy-rule --help`).

`loom proposals list` prints a namespace's pending proposals, `loom proposals show`
prints one whole with the hash of that read, and `loom proposals accept` and
`loom proposals reject` decide by that hash (`loom proposals --help`).

`loom history get <memory_key>` reads what a key held at another time and prints what
the answer covers (`loom history --help`).

`loom corrections list` prints a namespace's corrections with the interrupted ones
marked, `loom corrections show` prints one with its inputs and the review calls the
caller may make, `loom corrections cancel` ends an open one with a reason, and
`loom corrections accept` publishes a change plan named by its hash
(`loom corrections --help`).

`loom reports list` prints a namespace's reports on memories and documents, `loom
reports show` prints one, `loom reports file` files one and `loom reports evidence` adds
references to it, and `loom reports take`, `release`, `ask-evidence`, `resolve`,
`dismiss` and `reopen` settle one under the version they read (`loom reports --help`).
`loom report`, without the `s`, prints a bug report about Loom itself.

`loom worklist` prints what waits for a person's decision in a namespace, by kind, and
with `--kind` one kind's rows, then how many join requests wait for you
(`loom worklist --help`).

`loom erasure speaker preview` lists where one person's words and items are across a
namespace's sources and what an erasure would change, and changes nothing in the sources;
`loom erasure speaker erase` erases what a saved preview answered, and `loom erasure
status` and `list` follow the erasures (`loom erasure --help`).

`loom sources catalog` prints each source's catalogue card in a namespace, and with
`--lint` the findings on its texts (`loom sources --help`).

`loom live source add` connects a live source, reading its credential from a file,
standard input or an environment variable, never an argument; `set-spec` and `approve`
store and approve its spec by digest, `check`, `list`, `rotate` and `remove` follow and
change it, and `loom live query` runs one of its named operations (`loom live --help`).

`loom memory apply` previews one change over a set of memories, with the pinned and
verified rows counted, saves the rows that would change as a plan file with `--out`, and
applies a plan file with `--from` and `--apply`. `loom memory consolidate` previews the
merges of one agent's near-duplicate memories to a file with `--out`, and merges the
clusters named with `--apply <file> --only <hash>` (`loom memory --help`).

`loom namespace list` prints the namespaces you reach and whether each is in your
sessions, `loom namespace requests` the join requests that wait for you, and
`loom namespace approve` and `loom namespace deny` decide one (`loom namespace --help`).

`loom instructions sync` renders one instruction file into the files other coding agents
read, and with `--check` names each copy that drifted (`loom instructions --help`).

`loom repo-group list` prints the repository groups you can see, `loom repo-group set`
creates a group or sets or changes its members, and `loom repo-group delete` deletes one
(`loom repo-group --help`).

`loom docs ls` lists a folder of a namespace's documents, `loom docs cat` prints a
document or a range of its lines or characters, and `loom docs grep` prints the lines that
match a pattern as `path:line:text`. `loom docs stale` lists the sections whose code
changed since they were written, `loom docs confirm` records that one still holds,
`loom docs enable` turns a repository's Markdown files into documents, and
`loom docs check` checks stored documents, or a branch's Markdown files before they merge
(`loom docs --help`).

`loom agent-use` prints how coding agents used the code index, one line per repository,
for every repository you can read, a repository group or one repository
(`loom agent-use --help`).

`loom rename-plan NAME NEW_NAME` prints the code index's plan to rename a definition, a
page at a time, and with `--patch` the whole diff for `git apply`, made without the files
the checkout changed (`loom rename-plan --help`).

`loom lookup def NAME`, `loom lookup callers NAME` and `loom lookup outline PATH` print
where a name is defined, what calls it and what a file declares, from the code index of
this checkout's repository or of the one `--namespace` names, one place a line
(`loom lookup --help`).

`loom suites list` prints a namespace's regression suites and `loom suites show` one
with its cases and waiting drafts, or with `--out` the file `loom suites publish`
takes; `publish` prints what a suite file would change and with `--apply` publishes it,
`loom suites retire` publishes a suite's cases with nothing covered, `loom suites
drafts dismiss` dismisses waiting drafts, `loom suites results` prints how the cases
went for one content and `loom suites submit` records a result set; `loom suites
decisions` draws, labels and reports on a deployment decision stratum
(`loom suites --help`).

`loom definitions disputes` prints the names whose definitions in a namespace differ,
`loom definitions allow` and `loom definitions confirm` record, under the hashes of the
two texts read, that two definitions both apply or that they disagree, and
`loom definitions withdraw` removes such a record (`loom definitions --help`).

`loom learnings list` prints the candidates that wait for review in a namespace,
`loom learnings show` prints one whole with the hash the server serves for a curator's
draft, and `loom learnings accept`, `reject` and `rewrite` decide a pending one, a draft
by that hash (`loom learnings --help`).

`loom stewardship list` prints who answers for a namespace's shared memories and
documents, `loom stewardship show` prints one item with its reviews and the content
under review, `loom stewardship assign` names a steward and a review interval, and
`loom stewardship review` records a review by the hash of the content read
(`loom stewardship --help`).

`loom tasks list` prints the tasks of an inbox or the ones you posted, `loom tasks show`
prints one, a weekly reminder with its counts as lines, `loom tasks accept`, `complete`,
`dismiss` and `reassign` move one, and `loom tasks inboxes` lists a namespace's inboxes
(`loom tasks --help`).

`loom git-hook install` adds a block to a repository's prepare-commit-msg hook that
writes `Loom-Run: <run id>` into a commit message while LOOM_RUN_ID holds a run id,
`loom git-hook uninstall` removes it and `loom git-hook status` says whether it is
installed (`loom git-hook --help`).

`loom session show` prints what one coding session cost and which memories it was served, your
latest in this checkout's repository unless you name one, and `loom session list` lists your
sessions (`loom session --help`).

`loom runs` lists your active runs with their state, worktree, branch and checks, or with
`--pr` the runs of a pull request, `loom runs show` prints one run whole, `loom runs list`
prints a namespace's runs, `loom runs grade` records whether a closed run's result held
up, and `loom runs retract-credit` cancels a run's memory credit (`loom runs --help`).

`loom guardrails rules show` prints the extraction rules an org or a namespace runs
under, `loom guardrails rules set` and `clear` change them, and `loom guardrails
never-save list`, `add`, `remove` and `sweep` manage the patterns a namespace never
saves (`loom guardrails --help`).

`loom why PATH:L1-L2` prints why lines of a file exist: the merged pull requests that last
changed them, the runs you can read linked to each, with their goal, decisions and
checks, and the decisions linked to the file (`loom why --help`).

`loom pr decisions [N]` prints the Loom decisions block of a pull request's description,
from the decisions of the runs behind it, with a preview and the command that applies it
with gh, and with `--apply` writes it (`loom pr decisions --help`).

`loom catch-up SCOPE` prints what merged in a folder, a file or a symbol since your last
catch-up there: the merged pull requests, oldest first by module, with the runs you can
read behind each; at your terminal it remembers where you got to (`loom catch-up --help`).

`loom questions` lists the questions agents asked you in the namespaces you read,
`loom questions show` prints one with its options numbered, and `loom questions answer`
and `loom questions dismiss` answer or close one by its id or the first characters of it
(`loom questions --help`).

`loom parity run` replays a baseline search system's recorded queries against the server
under read-only tokens and writes a report of coverage, recall and identifier parity, with
an exit code from its thresholds (`loom parity --help`).

An op name is POSTed to /v1/<op> with org and namespace filled in from the
token (`--org`, `--namespace` override). Its fields are typed from the op table of
the installed SDK. `name=text` sends a number or a boolean where the field takes
only that (`top_k=5`, `explain=true`; the booleans are `true` and `false`) and the
text as typed where it takes text (`memory_key=2024` stays text). A list field
takes one token per element (`tags=a tags=b`), and `lines.start=10` sets the key
`start` inside the object `lines`. `name:=json` sends a JSON value and replaces what
the body holds there (`tags:='["a"]'`); an object or a list of objects is written
that way. `value=@notes.txt` reads the text from a file, less one trailing newline,
and `value=@-` reads it from standard input, which one field or `--data -` may read;
`name:=@file` reads JSON. A text that starts with `@` is written as JSON
(`name:='"@x"'`). A text another program supplies is passed as JSON (`name:=`) or in
`--data`, never as `name=$TEXT`, which reads a file when the text starts with `@`.
`--data` is the body the fields are applied to: a field wins over it, a list field
appends to its list, and its keys are sent as given. A name the op lacks, a field
that is not a list given twice, and text where the field takes a number, a boolean
or JSON are refused before any request (exit 2); a field this SDK does not know goes
in `--data`.

A path starting with `/` is sent as given: GET without a body, POST with one. Its
`key=value` sends text as it is and `key:=json` a JSON value: nothing is typed or read
from a file. A POST to `/v1/<op>` of an op the installed SDK knows is sent as
`loom call <op>` sends it, but with the body as given and outside the ambient run
LOOM_AUTO_RUN=1 binds: it carries the audience, and its answer is checked as below.
Under an audience, `--audience` or LOOM_AUDIENCE, a POST to `/v1/<name>` of an op the
installed SDK lacks is refused before any request (exit 2), since no answer of it can
be checked against the audience; `--audience ''` calls it without one.

A field the server served the call without is named on standard error after the
answer: `not applied by the server: <field>`.

`--run-id ID` labels an op call with a run through the `X-Loom-Run-Id` header, so
the run lists what the call read; it adds nothing to the body and filters nothing.
`--show-request-id` prints `request-id: <id>` on standard error after the answer, and
after the lines of a call that failed when the failure carries one: the id that names
the call in the server's ledger, in a report about a search and in a report of the
failure.

A command declares session protection when its standard output is a terminal and it
does not run as a workload agent, so the worker source operations answer a person at a
terminal. A host that sets LOOM_SESSION_PROTECTION decides instead: `v1` declares, with
output piped too, and any other non-empty value does not. `loom call --list` sends no
declaration.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import math
import sys
import typing
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple, NoReturn, Protocol
from urllib.parse import parse_qsl, urlsplit

from loom import (
    _checkout,
    _person_only,
    cli_agent_use,
    cli_audit,
    cli_catch_up,
    cli_compliance,
    cli_copy_rule,
    cli_corrections,
    cli_curator,
    cli_definitions,
    cli_docs,
    cli_erasure,
    cli_facts,
    cli_fields,
    cli_git_hook,
    cli_guardrails,
    cli_history,
    cli_holds,
    cli_instructions,
    cli_learnings,
    cli_live,
    cli_lookup,
    cli_memory,
    cli_namespace,
    cli_ontology,
    cli_output,
    cli_parity,
    cli_pr_decisions,
    cli_proposals,
    cli_questions,
    cli_rename,
    cli_repo_groups,
    cli_reports,
    cli_review,
    cli_runs,
    cli_scip_upload,
    cli_secrets,
    cli_session,
    cli_skill,
    cli_sources,
    cli_stewardship,
    cli_suites,
    cli_tasks,
    cli_why,
    cli_worklist,
    credentials,
    ops,
)
from loom._not_applied import AUDIENCE_HEADER
from loom.audience import configured_audience
from loom.cli_declaration import agent_options, answer_hint, scope
from loom.cli_default_namespace import take_identity
from loom.cli_docs import _escaped
from loom.errors import AuthInsufficient, BackendUnavailable, NotAppliedError
from loom.ops import OPS, TOOLSET_MAX_CHARS
from loom.run import run_header
from loom.transport import HEADER_VALUE_RULE, is_header_value


class _Family(Protocol):
    """A command family: one module that adds its parser and runs its command."""

    def add_parser(self, sub: Any, /) -> None: ...

    def run(self, args: argparse.Namespace, base_url: str | None, /) -> int:
        """Run the parsed command against `base_url` (None for `OWN_SERVER`); the exit code."""
        ...


# Every command a module of its own implements, in the order `--help` lists them. A new
# family is one row here.
FAMILIES: tuple[tuple[str, _Family], ...] = (
    ("curator", cli_curator),
    ("skill", cli_skill),
    ("copy-rule", cli_copy_rule),
    ("proposals", cli_proposals),
    ("review", cli_review),
    ("history", cli_history),
    ("corrections", cli_corrections),
    ("reports", cli_reports),
    ("worklist", cli_worklist),
    ("holds", cli_holds),
    ("audit", cli_audit),
    ("compliance", cli_compliance),
    ("erasure", cli_erasure),
    ("sources", cli_sources),
    ("live", cli_live),
    ("memory", cli_memory),
    ("namespace", cli_namespace),
    ("instructions", cli_instructions),
    ("repo-group", cli_repo_groups),
    ("docs", cli_docs),
    ("agent-use", cli_agent_use),
    ("rename-plan", cli_rename),
    ("lookup", cli_lookup),
    ("suites", cli_suites),
    ("definitions", cli_definitions),
    ("ontology", cli_ontology),
    ("facts", cli_facts),
    ("learnings", cli_learnings),
    ("stewardship", cli_stewardship),
    ("tasks", cli_tasks),
    ("git-hook", cli_git_hook),
    ("session", cli_session),
    ("runs", cli_runs),
    ("guardrails", cli_guardrails),
    ("why", cli_why),
    ("pr", cli_pr_decisions),
    ("catch-up", cli_catch_up),
    ("questions", cli_questions),
    ("parity", cli_parity),
    ("scip-upload", cli_scip_upload),
)
# Families that read their server from their own flags and are handed none: a parity
# replay goes only to a server it was named, so no stored session is read for it.
OWN_SERVER = frozenset({"parity"})

COMMANDS = (
    "login",
    "logout",
    "whoami",
    "call",
    "token",
    "connect",
    "pointers",
    *(name for name, _ in FAMILIES),
)

_CONNECT_KINDS = {"google": "gdrive", "notion": "notion", "linear": "linear"}
# The writes `loom call` names the checkout's branch on (`_branch_headers`).
_KEPT_TO_A_BRANCH = frozenset({"/v1/memory.set", "/v1/memory.pin"})
# The most `help.get` reads one `loom call <op> --help` sends.
_REFERENCE_READS = 5


def _field(pair: str) -> tuple[str, Any]:
    key, sep, raw = pair.partition("=")
    if not sep or not key or key == ":":
        raise argparse.ArgumentTypeError(f"expected key=value or key:=json, got {pair!r}")
    if not key.endswith(":"):
        return key, raw
    try:
        return key[:-1], json.loads(raw)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"{key[:-1]}: not JSON: {raw!r}") from e


def _run_id(value: str) -> str:
    if not run_header(value):
        raise argparse.ArgumentTypeError("a run id is printable ASCII and not blank")
    return value


def _header_value(value: str) -> str:
    """A flag's value that goes as a header, refused here so the refusal names the flag."""
    if not is_header_value(value):
        raise argparse.ArgumentTypeError(HEADER_VALUE_RULE)
    return value


def _body(args: argparse.Namespace) -> dict[str, Any] | None:
    data = args.data
    if data == "-":
        data = sys.stdin.read()
    elif data and data.startswith("@"):
        with open(data[1:], encoding="utf-8") as f:
            data = f.read()
    body = json.loads(data) if data else {}
    if not isinstance(body, dict):
        raise ValueError("--data must be a JSON object")
    target = args.target or ""
    if target.startswith("/"):
        # A route is sent as given: its fields are untyped and no name is checked.
        body.update(dict(map(_field, args.fields)))
    elif target in OPS:
        body = cli_fields.build_body(target, args.fields, body, stdin_taken=args.data == "-")
    return body if (args.data or args.fields) else None


def _take_tokens(
    parser: argparse.ArgumentParser, args: argparse.Namespace, extra: list[str]
) -> None:
    """Take the arguments argparse left over. Field tokens may follow options
    (`--namespace x query=…`), for `loom call` and for a command that declares the op
    its tokens belong to (`set_defaults(tokens_op=...)`); anything else left over is a
    mistake. Sets `args.body` for `call` and `args.token_fields` for such a command.
    `loom call` with `--help` or `--list` sends no body: no token is typed and no file or
    standard input is read. A command that reads a secret (`secret_fields`) refuses a
    leftover that is no token of another field of its op, and prints none of them. A
    `name=@-` token is refused when an option the command declares reads standard input
    (`set_defaults(stdin_options=...)`, the dests of such options) was given `-`."""
    tokens_op = getattr(args, "tokens_op", None)
    # Before anything else that prints a leftover argument: one may be a secret.
    secret = getattr(args, "secret_fields", ())
    if secret and extra:
        # `add_secret_options` asks its command to declare the op.
        op: str = args.tokens_op
        fields = [*(f.field for f in cli_fields.forms(op)), *cli_fields.ANY_OP_KEYS]
        # The op's help reads no org: the server options alone.
        listing = cli_output.printed_command(
            ["loom", "call", op, "--help"], cli_output.server_words(args)
        )
        if refused := cli_secrets.leftover_refusal(
            args.command, op, extra, secret, fields, listing
        ):
            parser.exit(2, refused + "\n")
    takes = args.cmd == "call" or tokens_op is not None
    if extra and (not takes or any(x.startswith("-") for x in extra)):
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    try:
        if args.cmd == "call":
            args.fields = [*args.fields, *extra]
            asks = args.list or getattr(args, "help", None) is not None
            args.body = None if asks else _body(args)
        elif tokens_op is not None:
            readers = getattr(args, "stdin_options", ())
            taken = any(getattr(args, dest, None) == "-" for dest in readers)
            args.token_fields = cli_fields.build_body(tokens_op, extra, stdin_taken=taken)
    except cli_fields.UnknownField as e:
        # The route sends the body as given, with no org: the server options alone.
        route = ["loom", "call", f"/v1/{e.op}"]
        _refuse(parser, f"{e}: {cli_output.printed_command(route, cli_output.server_words(args))}")
    except (cli_fields.FieldError, argparse.ArgumentTypeError) as e:
        _refuse(parser, str(e))
    except (ValueError, OSError) as e:
        _refuse(parser, f"--data: {e}")


def _refuse(parser: argparse.ArgumentParser, message: str) -> NoReturn:
    """A refused field, as argparse words an error, without the usage of every command."""
    parser.exit(2, f"{parser.prog}: error: {message}\n")


def _server(args: argparse.Namespace) -> str | None:
    """--server, else `credentials.call_server()`. None with --profile: that profile's session
    names its own server. None for a command that takes no --server: it calls none."""
    if not hasattr(args, "server"):
        return None
    if args.profile:
        return str(args.server) if args.server else None
    return str(args.server or credentials.call_server()).rstrip("/")


def _takes_default_namespace(op: str) -> bool:
    """Whether the token's default namespace fills `op`'s, as MCP fills it: an op that
    takes a namespace, but no code op, whose namespace comes from the code plane, and no
    tracker op, which names a tracker index."""
    if op.startswith(("code.", "tracker.")):
        return False
    return "namespace" in typing.get_type_hints(getattr(ops, OPS[op].input))


def _in_plane_org(op: str) -> bool:
    """Whether `op` acts in its plane's org when the call names none: a code op, which MCP
    leaves unfilled too (`mcp_identity.fills_caller_org`). A tracker op acts in the
    caller's org, as other ops do."""
    return op.startswith("code.")


def _branch_headers(path: str, body: Mapping[str, Any]) -> dict[str, str]:
    """The headers that name the checkout's repository and branch (`_checkout.work_line`) on a
    save with `only_for=branch`; {} for any other call, a save whose own tags name either,
    and a branch no header can carry: the server then decides."""
    if path not in _KEPT_TO_A_BRANCH or body.get("only_for") != "branch":
        return {}
    tags = body.get("tags")
    if isinstance(tags, list) and any(str(t).startswith(("branch:", "repo:")) for t in tags):
        return {}
    repo, branch = _checkout.work_line()
    if not (repo and is_header_value(branch)):
        return {}
    return {"X-Loom-Repo": f"repo:{repo}", "X-Loom-Branch": branch}


async def _call(args: argparse.Namespace) -> tuple[Any, str]:
    """The answer to print and the call's request id, '' when none is known: asked for
    only with --show-request-id for an op, the response's `X-Request-Id` for a /path."""
    from loom.agent import Agent

    body = args.body
    agent = Agent(
        args.org or "",
        args.namespace or "",
        "loom-cli",
        base_url=_server(args),
        profile=args.profile,
        audience=args.audience,
        **agent_options(),
    )
    try:
        if not args.target.startswith("/"):
            # The identity an op needs, from the token unless given; the body's merges
            # over it.
            named = body or {}
            await take_identity(
                agent,
                "loom call",
                org=args.org or str(named.get("org") or ""),
                namespace=args.namespace or "",
                defaults="namespace" not in named and _takes_default_namespace(args.target),
                plane=_in_plane_org(args.target),
            )
            # A person's act only from a person's terminal: an agent's shell may hold
            # this session.
            tokenless = agent.transport.token_claims() is None
            body = await _person_only.checked(agent, args.target, body, tokenless=tokenless)
            label = run_header(args.run_id)
            ambient = agent.transport.before_post  # the ambient run's label, or None

            # The transport's hook is what labels a call the SDK makes inside a run.
            async def labelled(path: str, payload: dict[str, Any]) -> dict[str, str]:
                run = label or (await ambient(path, payload) if ambient else {})
                return {**run, **_branch_headers(path, payload)}

            agent.transport.before_post = labelled
            if args.show_request_id:
                answer = await agent.call_with_meta(args.target, body or {})
                return answer.data, answer.request_id
            return await agent.call(args.target, body or {}), ""
        method = _path_method(args)
        if op := _person_only.op_of_path(method, args.target):  # the op, by its route
            tokenless = agent.transport.token_claims() is None
            body = await _person_only.checked(agent, op, body, tokenless=tokenless)
            if op in OPS:
                # Sent as `loom call <op>` sends it, the body as given: the audience goes
                # with it and an answer that does not show a field applied raises.
                answer = await agent.transport.post_with_meta(
                    f"/v1/{op}", body or {}, as_given=True
                )
                return answer.data, answer.request_id
        resp = await agent.transport.request(method, args.target, json=body)
        request_id = resp.headers.get("x-request-id", "")
        if "json" in resp.headers.get("content-type", ""):
            return resp.json(), request_id
        sys.stdout.buffer.write(resp.content)
        return None, request_id
    finally:
        await agent.close()


async def _token(args: argparse.Namespace) -> Any:
    """`loom token create | list | revoke` with the stored session."""
    from loom.agent import Agent

    agent = Agent(
        "", "", "loom-cli", base_url=_server(args), profile=args.profile, **agent_options()
    )
    try:
        if args.action == "list":
            return await agent.account.tokens()
        if args.action == "revoke":
            return await agent.account.revoke_token(args.name)
        entries, saves_to = _token_target(args.entries or ["*"], args.saves_to)
        return await agent.account.create_token(
            entries,
            name=args.name,
            ttl_days=args.ttl_days,
            saves_to=saves_to,
            toolset=args.toolset,
            personal=args.personal,
            live_accounts=False if args.no_live_accounts else None,
        )
    finally:
        await agent.close()


# A minted token stands, and is shown once, whatever the server did with `--toolset` or
# with a personal token's live accounts: what each field missing means for it.
_TOKEN_THEN = {
    "toolset": "add ?toolset=<name> to the MCP URL above",
    "live_accounts": "it searches no connected account live; make another once the server "
    "is upgraded",
}


def _token_then(fields: tuple[str, ...]) -> str:
    """What a token minted without `fields` means, after the line that names them."""
    made = f"the token was made without {'them' if len(fields) > 1 else 'it'}"
    return "; ".join([made, *(_TOKEN_THEN[f] for f in fields)])


def _run_token(args: argparse.Namespace) -> int:
    """`loom token`: the answer as JSON. A token minted without `--toolset`, or a
    `--personal` one without live accounts, is printed all the same, before the line that
    says so; a `--personal` mint refused for how its caller signed in says which
    credential it needs."""
    try:
        answer = asyncio.run(_token(args))
    except NotAppliedError as e:
        if e.answer is None:
            raise
        print(json.dumps(e.answer, indent=2, default=str))
        sys.stdout.flush()
        print(cli_output.not_applied_line(e.fields, _token_then(e.fields)), file=sys.stderr)
        return 1
    except AuthInsufficient as e:
        if e.detail.get("reason") != "sign_in_required":
            raise
        cli_output.report(_typed(args), e, args)
        # The sign-in at the run's `--server` and `--profile`, the session this mint reads.
        print(
            "loom token create: --personal needs a signed-in session, not a token from "
            f"LOOM_API_KEY or a file; {cli_output.sign_in(args)}",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(answer, indent=2, default=str))
    return 0


async def _connect(args: argparse.Namespace) -> str:
    """Read the server's dashboard link; consent starts in the browser so its
    callback receives the binding cookie set by the authenticated start route."""
    from loom.agent import Agent

    agent = Agent(
        "", "", "loom-cli", base_url=_server(args), profile=args.profile, **agent_options()
    )
    try:
        answer = await agent.client.connection.list()
        kind = _CONNECT_KINDS[args.provider]
        if not isinstance(answer, dict):
            raise BackendUnavailable("invalid connected-account response")
        entries = answer.get("connections")
        if not isinstance(entries, list):
            raise BackendUnavailable("invalid connected-account response")
        matches = [
            entry for entry in entries if isinstance(entry, dict) and entry.get("kind") == kind
        ]
        if len(matches) != 1:
            raise BackendUnavailable("invalid connected-account response")
        return _connect_url(matches[0].get("connect_url"), kind)
    finally:
        await agent.close()


def _connect_url(value: Any, kind: str) -> str:
    """Only print a provider dashboard link, never consent or credential material."""
    refused = BackendUnavailable("invalid connected-account dashboard link")
    if not isinstance(value, str) or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise refused
    try:
        url = urlsplit(value)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.fragment
            or "\\" in value
            or not url.path.endswith("/settings/connected-accounts")
            or parse_qsl(url.query, keep_blank_values=True) != [("kind", kind)]
        ):
            raise refused
        _ = url.port
    except ValueError:
        raise refused from None
    return value


_POINTERS_HELP = """Read a task prompt on standard input and print the code pointer block to
put above it, built by the coding-agent plugins' rule: the same query, gate and text.

  loom pointers --namespace code-myrepo < task.md

Prints nothing when the index does not stand behind its answer, when the answer
holds no place to edit, and for a prompt that is not a task (a short reply, a
slash command, a question about one named definition). A request that fails
prints nothing on standard output, says why on standard error and exits 1.

Sends one code.search with no reranker and no model-backed leg. Of the prompt it
sends at most 2,000 characters of the request inside it, with common credential
shapes replaced by [redacted]; the server keeps that text in its search trace.
"""


async def _pointers(args: argparse.Namespace) -> str:
    """`loom pointers`: the block for the prompt on standard input, or "", in the code
    plane's org (`cli_default_namespace.code_agent`)."""
    from loom.cli_default_namespace import code_agent

    prompt = sys.stdin.read()
    async with code_agent(args, _server(args)) as agent:
        block: str = await agent.code.pointer_block(
            prompt, namespace=args.namespace, top_k=args.top_k, checkout_prefix=args.checkout_prefix
        )
        return block


def _pointers_parser(sub: Any) -> None:
    p = sub.add_parser(
        "pointers",
        help="print the code pointer block for the task prompt on standard input",
        description=_POINTERS_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", required=True, help="the code namespace to search")
    p.add_argument(
        "--org",
        help="its org (default: the token's; for a * token, the server's code org; "
        "with no token, dev)",
    )
    p.add_argument("--top-k", type=int, default=3, choices=range(1, 6), help="most pointers listed")
    p.add_argument(
        "--checkout-prefix",
        default="",
        help="written before each path: the checkout's directory under the agent's "
        "working directory, such as repo/",
    )
    p.add_argument(
        "--server",
        help=credentials.SERVER_HELP,
    )
    p.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")


def _connect_parser(sub: Any) -> None:
    p = sub.add_parser(
        "connect",
        help="print the dashboard link to connect your own provider account",
        description="Open the printed link, sign in to the dashboard as the intended account "
        "owner, and choose Connect or Reconnect. Consent completes in that browser.",
    )
    p.add_argument("provider", choices=tuple(_CONNECT_KINDS))
    p.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")
    p.add_argument(
        "--server",
        help=credentials.SERVER_HELP,
    )


def _token_target(entries: list[Any], saves_to: str | None) -> tuple[Any, str | None]:
    """The namespaces and `saves_to` a `token create` sends. A `*` token records
    where it saves as the namespace named before `*`, so `--saves-to` moves that
    name to the front; a list token sends it as `saves_to`."""
    names = [e["namespace"] if isinstance(e, dict) else e for e in entries]
    if "*" not in names:
        return entries, saves_to
    if saves_to:
        # Moved, not rewritten: a role named for it stays, so the server still refuses a role
        # beside "*" rather than mint the namespace at the caller's own role.
        first = [e for e, n in zip(entries, names, strict=True) if n == saves_to] or [saves_to]
        entries = [*first, *(e for e, n in zip(entries, names, strict=True) if n != saves_to)]
    return (entries if entries != ["*"] else "*"), None


def _toolset_name(value: str) -> str:
    """A `--toolset` value, sent as typed: the server answers whether it names a listing."""
    if not value.strip() or len(value) > TOOLSET_MAX_CHARS:
        raise argparse.ArgumentTypeError(
            f"expected a toolset name of 1 to {TOOLSET_MAX_CHARS} characters, such as context"
        )
    return value


def _role_entry(value: str) -> dict[str, str]:
    ns, sep, role = value.partition("=")
    if not sep:
        raise argparse.ArgumentTypeError(f"expected NS=ROLE, got {value!r}")
    return {"namespace": ns, "role": role}


_TOKEN_HELP = """Your tokens for agents, scripts and CI, as the dashboard's Settings make
them. With no --namespace a token reads every namespace you belong to, now and
later; with some, it reads only those, in the order you name them (first =
searched first), at a role no higher than your sign-in can give. The answer
holds the token once, each MCP client's setup, and where calls that name no
namespace save (`saves_to`).

  loom token create                                  # everything you belong to
  loom token create --name ci --namespace-role support=writer --namespace docs
  loom token create --name nightly --namespace support --ttl-days 0   # never expires
  loom token create --name notes --namespace handbook --namespace mine --saves-to mine
  loom token create --name reader --toolset context --namespace docs
  loom token create --personal --toolset coding+context --namespace app --namespace app-notes
  loom token list
  loom token revoke --name ci
"""


def _whoami_parser(sub: Any) -> None:
    p = sub.add_parser(
        "whoami",
        help="show who the server verifies you as, with the credential a call sends",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--profile", help="credentials profile (default: the credential a call sends)")
    p.add_argument("--server", help=credentials.SERVER_HELP)
    p.add_argument(
        "--on-behalf-of",
        type=_header_value,
        metavar="SUBJECT",
        help=f"ask as a trusted caller acting for SUBJECT ({credentials.ON_BEHALF_OF_HEADER})",
    )
    p.add_argument(
        "--audience",
        type=_header_value,
        metavar="PRINCIPAL",
        help=f"ask for a content read answered for PRINCIPAL ({AUDIENCE_HEADER})",
    )


def _token_parser(sub: Any) -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--profile", help="credentials profile (default: LOOM_PROFILE or 'default')"
    )
    common.add_argument(
        "--server",
        help=credentials.SERVER_HELP,
    )
    p = sub.add_parser(
        "token",
        help="make, list and revoke your tokens for CI and agents",
        description=_TOKEN_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    create = actions.add_parser(
        "create",
        parents=[common],
        help="a token that reads everything you belong to, or only the namespaces named",
    )
    create.add_argument(
        "--name", help="its name, unique in the org while it lives (default: token-<day>-<hex>)"
    )
    # Both into one list, so their order on the command line is the read priority.
    create.add_argument(
        "--namespace-role",
        dest="entries",
        action="append",
        type=_role_entry,
        metavar="NS=ROLE",
        help="a namespace and the role there (repeatable)",
    )
    create.add_argument(
        "--namespace",
        dest="entries",
        action="append",
        metavar="NS",
        help="a namespace at the most your sign-in can give there (repeatable); '*' reads "
        "everything you belong to, the default",
    )
    create.add_argument(
        "--saves-to",
        metavar="NS",
        help="where calls that name no namespace save: a memory namespace it may write "
        "(default: the parent token's when it may write there, else the first; with '*', "
        "where you work unless named)",
    )
    create.add_argument(
        "--ttl-days", type=int, default=None, help="days it lives (default 90; 0: never expires)"
    )
    create.add_argument(
        "--toolset",
        metavar="NAME",
        type=_toolset_name,
        help="the MCP listing the printed setups mount, such as context, core+context or "
        "coding+context (default: coding for coding agents, the server's for other clients); "
        "a setup, never a grant",
    )
    create.add_argument(
        "--personal",
        action="store_true",
        help="a My coding agent token that acts as you; needs the session `loom login` stores",
    )
    create.add_argument(
        "--no-live-accounts",
        action="store_true",
        help="with --personal: the token never searches your connected accounts live as you "
        "(default: it does)",
    )
    actions.add_parser("list", parents=[common], help="the tokens you made")
    revoke = actions.add_parser("revoke", parents=[common], help="end a token now")
    revoke.add_argument("--name", required=True)


class _CallHelp(argparse.Action):
    """`-h` and `--help` of `loom call`: keeps the command's help text for `main`, which
    prints it, or with an op named the op's reference."""

    def __init__(self, option_strings: Sequence[str], dest: str, help: str | None = None) -> None:
        super().__init__(option_strings, dest, nargs=0, default=None, help=help)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[Any] | None,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, parser.format_help())


def _call_parser(sub: Any) -> None:
    p = sub.add_parser(
        "call",
        help="call any operation or API route with the stored session",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
    )
    p.add_argument(
        "-h",
        "--help",
        action=_CallHelp,
        help="print this help, or with an op name its reference",
    )
    p.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")
    p.add_argument(
        "--server",
        help=credentials.SERVER_HELP,
    )
    p.add_argument(
        "target",
        nargs="?",
        help="an op name (memory.search), a /path, or with --list a name prefix",
    )
    p.add_argument(
        "fields",
        nargs="*",
        help="name=text, name:=json, a.b=text or name=@file body fields",
    )
    p.add_argument("--data", help="a JSON body, @file, or - for stdin")
    p.add_argument("--org", help="org for an op (default: the token's)")
    p.add_argument("--audience", help=cli_docs.AUDIENCE_HELP)
    p.add_argument(
        "--namespace", help="namespace for an op (default: your token's default namespace)"
    )
    p.add_argument("--method", choices=("GET", "POST"), help="for a /path")
    p.add_argument(
        "--run-id",
        type=_run_id,
        help="label an op call with this run (the X-Loom-Run-Id header)",
    )
    p.add_argument(
        "--show-request-id",
        action="store_true",
        help="after the answer or a failure, print `request-id: <id>` on standard error",
    )
    p.add_argument(
        "--list",
        action="store_true",
        help="list the server's operations and the role each needs; a PREFIX after it "
        "filters by name",
    )


def build_parser(prog: str = "loom") -> argparse.ArgumentParser:
    """The parser of every command in `COMMANDS`, in that order. Building it reads no
    environment variable and no file and sends nothing."""
    parser = argparse.ArgumentParser(prog=prog, description="Use Loom from the command line.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, help_text in (
        ("login", "sign in on any browser with a one-time code"),
        ("logout", "end the session on the server and forget it here"),
    ):
        p = sub.add_parser(
            name, help=help_text, formatter_class=argparse.RawDescriptionHelpFormatter
        )
        p.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")
        if name == "login":
            p.add_argument("--server", help="server URL (default: LOOM_BASE_URL or localhost)")
            p.add_argument("--no-browser", action="store_true", help="only print the URL")
            p.add_argument("--org", help="sign in at this org's cell, as the router names it")
            p.add_argument(
                "--wait",
                type=float,
                help=f"seconds to wait out the router's rate limit for --org "
                f"(default {credentials.ORG_LOOKUP_WAIT_S:g})",
            )
    _whoami_parser(sub)
    _call_parser(sub)
    _token_parser(sub)
    _connect_parser(sub)
    _pointers_parser(sub)
    for _name, family in FAMILIES:
        family.add_parser(sub)
    return parser


def _reference(op: str) -> tuple[str, str]:
    """The docs page that holds `op`'s reference and the anchor of its section there:
    the page of the name's first segment, and the name without its dots."""
    return f"reference/operations/{op.partition('.')[0]}.md", op.replace(".", "")


class _Reference(NamedTuple):
    """What the server answered for an op's reference."""

    # The reads' texts joined; "" when the reference was not served.
    text: str = ""
    # Where the rest starts when the last read allowed was still cut, else 0.
    rest: int = 0
    # Why the reference was not served; "" when it was.
    why: str = ""
    # The server answered that its docs hold no section for the op.
    absent: bool = False


async def _read_reference(args: argparse.Namespace, op: str) -> _Reference:
    """`op`'s section of the reference the server ships, read with `help.get` from where
    each cut answer says the rest starts. A read is sent once: the installed table
    answers for a failure."""
    from loom.agent import Agent
    from loom.ops import HelpGetBody

    path, anchor = _reference(op)
    # Without pacing a 429 is not resent after the server's hint: it is a failure.
    agent = Agent(
        "",
        "",
        "loom-cli",
        base_url=_server(args),
        profile=args.profile,
        timeout_s=10.0,
        pacing=False,
        **agent_options(),
    )
    texts: list[str] = []
    offset = 0
    try:
        for _ in range(_REFERENCE_READS):
            body: HelpGetBody = {"path": path, "anchor": anchor}
            if offset:
                body["offset"] = offset
            answer = await agent.client.help.get(body, retry={"max_attempts": 1})
            if answer.get("available") is not True:
                return _Reference(why="this server ships no documentation")
            if answer.get("found") is not True:
                return _Reference(why=f"it has no section for {_escaped(op)}", absent=True)
            texts.append(str(answer.get("text") or ""))
            rest = answer.get("next_offset")
            if answer.get("truncated") is not True or not isinstance(rest, int) or rest <= offset:
                return _Reference("".join(texts))
            offset = rest
        return _Reference("".join(texts), rest=offset)
    finally:
        await agent.close()


def contract_words(contract: int, maturity: str) -> str:
    """'contract 2 (stable)' once a number is set; the maturity alone ('experimental') while
    it is 0, which pins no schema. The op reference's line ends with the same words
    (`scripts/codegen/docs_reference.py`)."""
    return f"contract {contract} ({maturity})" if contract >= 1 else maturity


def _offline_help(op: str) -> str:
    """What the installed op table says of `op`: its name, its route with the role it
    needs, its kind and its contract, then one line per field: the name, how its value is
    written, its type, `required`, and the values it takes."""
    spec = OPS[op]
    kind = "read" if spec.read_only else "idempotent" if spec.idempotent else "write"
    audited = ", audited" if spec.audit else ""
    words = contract_words(spec.contract, spec.maturity)
    out = [op, f"POST /v1/{op} (role {spec.role}, {kind}{audited}, {words})"]
    rows = [
        (
            form.field,
            (":=json" if form.form == "json" else f"={form.form}")
            + (" ..." if form.repeat else ""),
            form.type,
            "required" if form.required else "",
            f"one of: {', '.join(c or repr(c) for c in form.choices)}" if form.choices else "",
        )
        for form in cli_fields.forms(op)
    ]
    if rows:
        widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
        out.append("")
        out += [
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
            for row in rows
        ]
    return "\n".join(out)


def _path_method(args: argparse.Namespace) -> str:
    """The method a `loom call /path` sends: `--method`, else POST with a body and GET
    without one."""
    return str(args.method or ("POST" if args.body is not None else "GET"))


def _audience(args: argparse.Namespace) -> str:
    """The audience the run's calls carry: `--audience`, else LOOM_AUDIENCE; '' for
    none."""
    return configured_audience(getattr(args, "audience", None))


def _unchecked_route_op(args: argparse.Namespace) -> str:
    """The op a POST to `/v1/<name>` calls when the installed table lacks it, so no
    answer of it can be checked; '' for any other target, a route with a further path
    segment (`/v1/me/...`) among them."""
    op = _person_only.op_of_path(_path_method(args), args.target)
    return op if op and op not in OPS and "/" not in op else ""


# Why an op the installed table lacks is not called by its route under an audience.
_NOT_UNDER_AUDIENCE = "cannot be called by its route under an audience until the SDK knows it"


def _unknown_operation(name: str, session: Sequence[str], *, audience: bool = False) -> str:
    """The refusal of a name the installed table lacks, with the command that lists the
    server's operations and the route that calls the name, or, under an `audience`, why
    the route does not. `session` is the run's `--server` and `--profile`: neither
    command sends an org."""
    listing = cli_output.printed_command(["loom", "call", "--list"], session)
    # A misspelled op: its route serves nothing, so the refusal names the op it meant.
    # 0.9 takes a name one character off; two ops of one family score up to 0.89
    # (`memory.create`, `memory.related`).
    near = difflib.get_close_matches(name, OPS, n=1, cutoff=0.9)
    if near:
        return (
            f"loom call: unknown operation {name!r}; did you mean {near[0]!r}? "
            f"`{listing}` lists the server's operations"
        )
    if audience:
        return (
            f"loom call: unknown operation {name!r}: `{listing}` lists the server's "
            f"operations; one this SDK lacks {_NOT_UNDER_AUDIENCE}"
        )
    route = cli_output.printed_command(["loom", "call", f"/v1/{name}"], session)
    return (
        f"loom call: unknown operation {name!r}: `{listing}` lists the server's "
        "operations; one this SDK lacks is called by its route, "
        f"`{route}`, which fills in and types nothing"
    )


def _op_help(args: argparse.Namespace) -> int:
    """`loom call <op> --help`: the op's reference as the server documents it. When the
    server cannot serve it, the installed table's fields, with the reason on standard
    error; exit 2 for a name neither knows."""
    op = args.target
    try:
        reference = asyncio.run(_read_reference(args, op))
    except cli_output.FAILURES as e:
        reference = _Reference(why=_escaped(e))
    # The name as typed, safe to print on standard error.
    name = _escaped(op)
    if not reference.why:
        print(cli_docs.line(reference.text.rstrip("\n"), keep="\t\n"))
        if reference.rest:
            # After the reference, and on standard error: a script reads the reference alone.
            sys.stdout.flush()
            path, anchor = _reference(name)
            words = ["loom", "call", "help.get", f"path={path}", f"anchor={anchor}"]
            words.append(f"offset:={reference.rest}")
            # `help.get` is an op call: it sends the org.
            read_on = cli_output.printed_command(words, cli_output.session_words(args))
            print(
                f"loom {_typed(args)}: the reference for {name} is longer than five reads; "
                f"the rest starts at offset {reference.rest} ({read_on})",
                file=sys.stderr,
            )
        return 0
    unread = (
        f"loom {_typed(args)}: the server's reference for {name} could not be read "
        f"({reference.why})"
    )
    if op in OPS:
        print(_offline_help(op))
        sys.stdout.flush()
        print(f"{unread}; this is the installed SDK's table", file=sys.stderr)
        return 0
    if not reference.absent:
        # The server did not say whether it knows the name.
        print(unread, file=sys.stderr)
    session = cli_output.server_words(args)
    print(_unknown_operation(op, session, audience=bool(_audience(args))), file=sys.stderr)
    return 2


async def _operations(args: argparse.Namespace) -> Any:
    """The server's operation list, as `GET /v1/operations` answers it. The read is sent
    once, a 429 included (no pacing): the installed table answers for a failure."""
    from loom.agent import Agent

    agent = Agent(
        "",
        "",
        "loom-cli",
        base_url=_server(args),
        profile=args.profile,
        timeout_s=10.0,
        pacing=False,
        **agent_options(),
    )
    try:
        response = await agent.transport.request("GET", "/v1/operations")
    finally:
        await agent.close()
    try:
        return response.json()
    except ValueError:
        # A page answered 200: the decoder's own text names a column, not the cause.
        raise ValueError("the answer is not JSON") from None


def _served_roles(answer: Any) -> dict[str, str]:
    """The role each operation of a `/v1/operations` answer needs, by name, in lower case
    as the installed table writes it; "" where a row names none. An element that is not
    an object with a text `name` is no row."""
    roles = {}
    for row in answer if isinstance(answer, list) else []:
        if isinstance(row, dict) and isinstance(row.get("name"), str):
            role = row.get("required_role")
            roles[row["name"]] = role.lower() if isinstance(role, str) else ""
    return roles


def _list_ops(args: argparse.Namespace) -> int:
    """`loom call --list [PREFIX]`: the server's operations by name with the role each
    needs, an op this SDK lacks marked. When the server's list cannot be read, the
    installed table, with the reason on standard error."""
    prefix = args.target or ""
    why = ""
    try:
        answer = asyncio.run(_operations(args))
    except cli_output.FAILURES as e:
        answer, why = None, _escaped(e)
    roles = _served_roles(answer)
    notes = []
    if not roles:
        why = why or "the answer names no operation"
        notes.append(
            f"loom call: the server's operations could not be read ({why}); this is the "
            "installed SDK's table"
        )
        roles = {name: spec.role for name, spec in OPS.items()}
    names = sorted(name for name in roles if name.startswith(prefix))
    under_audience = bool(_audience(args))
    for name in names:
        shown = cli_docs.line(name)
        lacks = ""
        if name not in OPS:
            how = _NOT_UNDER_AUDIENCE if under_audience else f"call it as /v1/{shown}"
            lacks = f"  not in this SDK: {how}"
        print(f"{shown:<40} {cli_docs.line(roles[name])}{lacks}".rstrip())
    if not names:
        notes.append(f"loom call: no operation starts with {prefix!r}")
    # After the table, and on standard error: a script reads the table alone.
    sys.stdout.flush()
    for note in notes:
        print(note, file=sys.stderr)
    return 0


def run(args: argparse.Namespace) -> int:
    """Run one parsed command: prints the answer, returns the exit code. The command
    looks up its server and credential in a command's order (`credentials.command_order`),
    and runs inside its declaration scope, so every agent it builds declares or none does.
    `loom call --list` runs outside it and declares nothing: the operation list is a JSON
    list, which a declaring command's capsule withholds, and it is public."""
    with credentials.command_order():
        if args.cmd == "call" and args.list:
            return _run(args)
        with scope():
            return _run(args)


def _run(args: argparse.Namespace) -> int:
    try:
        if family := dict(FAMILIES).get(args.cmd):
            return family.run(args, None if args.cmd in OWN_SERVER else _server(args))
        if args.cmd == "login":
            credentials.login(
                args.server,
                profile=args.profile,
                open_browser=not args.no_browser,
                org=args.org,
                wait_s=credentials.ORG_LOOKUP_WAIT_S if args.wait is None else args.wait,
            )
        elif args.cmd == "logout":
            confirmed = credentials.logout(args.profile)
            print("Signed out." if confirmed else "Signed out here; the server did not confirm.")
        elif args.cmd == "whoami":
            answer = credentials.whoami(
                args.profile,
                args.server,
                on_behalf_of=args.on_behalf_of or "",
                audience=args.audience or "",
            )
            print(json.dumps(answer, indent=2))
        elif args.cmd == "token":
            return _run_token(args)
        elif args.cmd == "connect":
            url = asyncio.run(_connect(args))
            print(f"To connect {args.provider}, open:\n{url}")
            print("Sign in as the intended account owner and choose Connect or Reconnect.")
        elif args.cmd == "pointers":
            if block := asyncio.run(_pointers(args)):
                print(block)
        elif args.list:
            return _list_ops(args)
        elif getattr(args, "help", None) is not None:
            return _op_help(args)
        else:
            return _run_call(args)
    # A declared command's capsule withholds an answer it cannot observe.
    except cli_output.FAILURES as e:
        if args.cmd == "connect":
            print(
                "loom connect: could not read your provider dashboard link. "
                f"Check your server and sign-in: {cli_output.sign_in(args)}.",
                file=sys.stderr,
            )
        else:
            cli_output.report(_typed(args), e, args)
            request_id = getattr(e, "request_id", "")
            if request_id and getattr(args, "show_request_id", False):
                # A failure is the call a report most needs to name.
                print(f"request-id: {_escaped(request_id)}", file=sys.stderr)
        return 1
    return 0


def _typed(args: argparse.Namespace) -> str:
    """The command as its errors name it: `memory set` for the `call` it runs as."""
    return str(getattr(args, "typed", None) or args.cmd)


def _run_call(args: argparse.Namespace) -> int:
    """`loom call <op | /path>`: the answer as JSON on standard output, then on standard
    error the fields the server did not apply and, when asked, the request id."""
    target = args.target
    # The listing and a route send no org: a refusal names them with the server options.
    session = cli_output.server_words(args)
    if not target:
        listing = cli_output.printed_command(["loom", "call", "--list"], session)
        print(f"loom call: name an op or a /path (`{listing}` lists the ops)", file=sys.stderr)
        return 2
    under_audience = bool(_audience(args))
    if not (target.startswith("/") or target in OPS):
        print(_unknown_operation(target, session, audience=under_audience), file=sys.stderr)
        return 2
    if under_audience and (op := _unchecked_route_op(args)):
        # An op this SDK lacks: no answer of it can be checked against the audience, and
        # one sent without it would read for the caller alone.
        print(
            f"loom call: /v1/{op} is no op this SDK knows, so its answer cannot be checked "
            "against the audience: upgrade the SDK, or call it with --audience ''",
            file=sys.stderr,
        )
        return 2
    result, request_id = asyncio.run(_call(args))
    if result is not None:
        print(json.dumps(result, indent=2, default=str))
    # After the answer, and on standard error: a script reads the answer alone.
    sys.stdout.flush()
    if ignored := cli_output.ignored_line(result):
        print(ignored, file=sys.stderr)
    if args.show_request_id and request_id:
        print(f"request-id: {_escaped(request_id)}", file=sys.stderr)
    if hint := answer_hint(target, result):
        print(hint, file=sys.stderr)
    return 0


def _check(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Refuse, before the command runs, what the parser alone cannot."""
    if args.cmd == "login" and args.org == "":
        parser.error("--org needs an org")
    if args.cmd == "login" and args.wait is not None and not args.org:
        parser.error("--wait applies only with --org")
    if args.cmd in ("login", "scip-upload") and args.wait is not None:
        if not math.isfinite(args.wait) or args.wait < 0:
            parser.error("--wait is a number of seconds, 0 or more")
    if args.cmd == "token" and getattr(args, "no_live_accounts", False) and not args.personal:
        parser.error("--no-live-accounts applies only with --personal")
    if args.cmd != "call":
        return
    if args.list and (args.fields or args.data is not None):
        parser.error("--list takes one optional PREFIX and no field")
    if args.run_id is not None and (args.target or "").startswith("/"):
        parser.error("--run-id labels an op call, not a /path")


def parse(parser: argparse.ArgumentParser, words: list[str]) -> argparse.Namespace:
    """The arguments a run given `words` reads, field tokens taken. A line the parser
    refuses exits. `loom memory get|set|search` is `loom call memory.get|set|search`,
    help included."""
    called = cli_memory.as_call(words)
    args, extra = parser.parse_known_args(called or words)
    if called:
        args.typed = " ".join(words[:2])  # what its errors name
    _take_tokens(parser, args, extra)
    return args


def main(argv: list[str] | None = None, prog: str = "python -m loom") -> int:
    parser = build_parser(prog)
    args = parse(parser, list(sys.argv[1:] if argv is None else argv))
    text = getattr(args, "help", None)
    target = getattr(args, "target", None) or ""
    if text is not None and (not target or target.startswith("/") or args.list):
        # `loom call --help` with no op named: the command's own help.
        print(text, end="")
        return 0
    _check(parser, args)
    return run(args)
