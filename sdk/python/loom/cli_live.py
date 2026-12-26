"""`loom live`: connect a live source and run one of its named operations.

  loom live source add --namespace analytics --name events host=ch.example.com \\
      login=loom_reader 'objects:=["logs.events"]' --credential-env LIVE_PASSWORD
  loom live source set-spec --namespace analytics --name events --spec-file spec.json
  loom live source approve --namespace analytics --name events --digest <digest>
  loom live source list --namespace analytics
  loom live catalogue confirm --namespace analytics --name events --operation services
  loom live query analytics/events/errors_by_service start=now-1h service=checkout

Signs in with the `loom login` session (pip install clickhouse-loom). `loom live source`
registers, checks, rotates and removes a live source and stores and approves its spec, and
`loom live catalogue confirm` confirms a held partition of one of its entity catalogues, as
a namespace admin; `loom live source list` and `loom live query` need a reader of the
namespace. A
credential is read from a file, standard input or an environment variable, never from an
argument. Each command prints the server's own words for a refusal and the fix it names.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final

from loom import cli_docs_search, cli_fields, cli_output
from loom.cli_curator import _line, _session_options
from loom.cli_docs import docs_session, positive
from loom.cli_output import THEN_RETRY, utc_minute
from loom.cli_proposals import _age
from loom.cli_secrets import SecretParser, add_secret_options, hint, read_secret, secret_given
from loom.cli_source_rules import EXIT_OK, EXIT_REFUSED, EXIT_USAGE, _say
from loom.errors import LoomError, NotAppliedError

# The op each `loom live source` subcommand calls.
OPS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "add": "live.source.add",
        "set-spec": "live.source.set_spec",
        "approve": "live.source.approve",
        "check": "live.source.check",
        "list": "live.source.list",
        "rotate": "live.source.rotate",
        "remove": "live.source.remove",
    }
)
QUERY_OP: Final = "live.query"
CONFIRM_OP: Final = "live.catalogue.confirm"
# The wire names the commands send and read; a test holds each to the generated ops.
NAME_FIELD, ENGINE_FIELD, CREDENTIAL_FIELD = "name", "engine", "credential"
MAPPED_ENGINE = "mapped"
MAPPED_NO_CREDENTIAL = "mapped sources hold no credential in Loom; nothing was sent"
SPEC_FIELD, DIGEST_FIELD, CALLS_FIELD, ROWS_FIELD = "spec", "digest", "calls", "sources"
APPLY_FIELD, REMOVED_FIELD, DRY_RUN_FIELD, SUMMARY_FIELD = "apply", "removed", "dry_run", "summary"
CARDS_RETIRED_FIELD = "cards_retired"
STATE_FIELD, SERVING_FIELD, CHECKS_FIELD, SENTENCE_FIELD = (
    "check_state",
    "serving",
    "checks",
    "sentence",
)
HOST_FIELD, LOGIN_FIELD, HOSTS_FIELD, MAX_AGE_FIELD = "host", "login", "hosts_added", "max_age_s"
EXPIRES_FIELD, CHECK_OK_FIELD, PENDING_FIELD = "check_expires_at", "check_ok_at", "pending"
CATALOGUES_FIELD, PARTITIONS_FIELD, HELD_FIELD = "catalogues", "partitions", "held"
SOURCE_NAME_FIELD, OPERATION_FIELD, PARTITION_FIELD = "source_name", "operation", "partition"
PREVIEW_FIELD, PREVIEW_DETAIL = "preview_sha256", "preview"
# The `reason` of a confirmation refused for a partition that is no longer held, and for a
# preview whose counts changed.
NOT_HELD, PREVIEW_CHANGED = "not_held", "preview_changed"
NOT_HELD_LINE: Final = (
    "partition {partition} is not held (already confirmed, or its count recovered)"
)
# How a catalogue's one partition, `''`, is named: it declares no partition column.
ONE_PARTITION: Final = "(one partition)"
# The `reason` of a refusal that asks for the credential, and of a failed checklist.
CREDENTIAL_REQUIRED: Final = "credential_required"
CHECKLIST_REASON: Final = "checklist"
# A source's environment tier: the add's fields, the tiers `--tier` takes (`inherit`
# sends '', the deployment's), the list row's check, and the reason of an add refused for
# a tier other than the deployment's.
TIER_FIELD, TIER_REASON_FIELD, TIER_CHECK_FIELD = "tier", "tier_override_reason", "tier_check"
TIERS: Final = ("production", "staging", "development")
INHERIT: Final = "inherit"
TIER_MISMATCH: Final = "tier_mismatch"
# Printed after an add refused for a tier other than the deployment's.
TIER_OVERRIDE_HINT: Final = (
    'Add --tier-override-reason "<why>" (a namespace admin) to add it anyway.'
)
# A list row's tier check whose tier does not match the deployment's: the row's state
# reads NOT_SERVING whatever its checks say, as the broker serves it no call.
MISMATCH, NOT_SERVING = "mismatch", "not serving"
# How a list row's tier reads beside the tier, by its check's state: every state but a
# match is named, so a source that takes the deployment's tier (`inherited`) reads apart
# from one stored with that tier, which a change of the deployment's tier would hold.
_TIER_NOTES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "unchecked": " (unchecked)",
        "inherited": " (inherited)",
        "override": " (override)",
        MISMATCH: " (mismatch)",
    }
)
# What a refused checklist left as it was: the tab's sentences.
REFUSED_LINES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "add": "refused; nothing was registered",
        "rotate": "refused; the old credential is still in use",
    }
)
# Who an operation's audience admits, in the words of the dashboard's Live tab
# (`audienceLabel`, frontend/src/lib/liveSources.ts): a "subject:<id>" entry reads
# "Subject <id>", and entries are joined with "; ".
EVERY_READER: Final = "Every reader of this namespace"
AUDIENCE_LABELS: Final[Mapping[str, str]] = MappingProxyType(
    {"role:writer": "Writers and admins", "role:admin": "Admins"}
)
HOSTS_LINE: Final = "Approving lets this live source reach these hosts: {hosts}"
# How a spec's diff names an entity catalogue it adds, changes or removes, as the tab does
# (`catalogueChangeLines`).
CATALOGUE_ADDED: Final = "New catalogue"
CATALOGUE_CHANGED: Final = "Changed catalogue"
CATALOGUE_REMOVED: Final = "Removed catalogue"
# The tab's sentence for a source a re-add or rotate moved, whose approved spec waits again.
REAPPROVE_LINE: Final = (
    "The connection changed; approve spec {digest} again to run its check on the new target"
)
# The fields a change prints first, the statement as its own lines; a value printed as
# compact JSON is cut at `_VALUE_CHARS`, as the tab cuts it.
_FIRST_FIELDS: Final = (
    "audience",
    "sql",
    "view",
    "promql",
    "query",
    "endpoint",
    "params",
    "columns",
)
_STATEMENTS: Final = frozenset({"sql", "view", "promql"})
_VALUE_CHARS: Final = 200
# An operation's address, as a catalogue hit shows it.
ADDRESS: Final = re.compile(r"[^/\s]+/(?:composite/[^/\s]+|[^/\s]+/[^/\s]+)")
_ADDRESS_FORM: Final = (
    "name the operation as <namespace>/<live source>/<operation> or "
    "<namespace>/composite/<name>, as catalogue hits show it"
)
PARAM_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
# The statuses of a call that answered rows, all or some of them.
SERVED: Final = frozenset({"ok", "partial", "cut_off"})

_RAW = argparse.RawDescriptionHelpFormatter
_EXITS: Final = """\
Exit 0 when the server answered; 1 when it refused, did not answer, or did not apply a
field the command sent; 2, before any request, for flags that do not go together or a
field token the command cannot send."""

_SOURCE_HELP: Final = f"""\
A live source is a database Loom reads at query time through the operations of its
approved spec. Each subcommand calls one operation, named in its help. Fields that have no
flag are field tokens, typed by the operation: `name=text`, `name:=json`.

{_EXITS}
"""
_ADD_HELP: Final = f"""\
Register a live source, or re-add one to change it (live.source.add). Loom runs its
checklist before it stores anything; a failing check prints `failed: <item>: <sentence>`,
what failed and the statement that fixes it, and nothing is stored. The connection is
field tokens: host=…, login=…, port:=8443, 'objects:=["logs.events"]',
'limits:={{"max_execution_s": 20}}'. The credential is read from --credential-file PATH
(- reads standard input) or --credential-env NAME; --credential or a credential=… token
exits 2 with nothing sent, the value shown nowhere, and so does any argument that is no
option of this command and no field of the op, a misspelt one included, since it may be
the credential. A re-add that keeps the host and the login may leave the credential out.
A mapped source (--engine mapped, with worker_id=… and profile_digest=…) holds no
credential in Loom: a credential option for it exits 2 with nothing read or sent.
--tier names the source's environment tier (inherit takes the deployment's); a tier
other than the deployment's needs --tier-override-reason. A re-add with --tier and no
credential option changes the tier alone: every field it leaves out keeps its stored
value. Needs a namespace admin.

  loom live source add --namespace analytics --name events host=ch.example.com \\
      login=loom_reader 'objects:=["logs.events"]' --credential-file -
  loom live source add --namespace analytics --name events --tier inherit

{_EXITS} A credential given as an argument, or an argument that
is no option and no field, also exits 2.
"""
_SET_SPEC_HELP: Final = f"""\
Store a live source's spec, its named operations, for approval
(live.source.set_spec). It prints the spec's digest, what approving it changes operation by
operation (who may run it and what it runs first, each before and after), the hosts
approving it lets this live source reach, and the command that approves it. Nothing serves
until a namespace admin approves that digest. Needs a namespace admin.

  loom live source set-spec --namespace analytics --name events --spec-file spec.json

{_EXITS} A --spec-file that is not a JSON object also exits 2.
"""
_APPROVE_HELP: Final = f"""\
Approve a live source's pending spec by the digest set-spec printed
(live.source.approve). Loom runs each operation with its golden parameters first; the
spec serves once they pass. Needs a namespace admin.

{_EXITS}
"""
_CHECK_HELP: Final = f"""\
Run a live source's checklist again (live.source.check) and print its state and each
failed check with the statement that fixes it. Needs a namespace admin.

{_EXITS} A check that failed also exits 1.
"""
_LIST_HELP: Final = f"""\
List the namespace's live sources (live.source.list): each with its engine, whether it
serves and when its checks last passed, its environment tier where it has one or the
deployment checks tiers, its host and login to a namespace admin, each operation you may
call with its probe state, and each entity catalogue with its state, its records and when
its last run was accepted. A namespace admin also reads each catalogue's last failure and
held partitions, with the command that reviews one, and the spec a source waits to
approve: who set it, what approving it changes and the command that approves it. A `TIER`
line names each source whose tier does not match the deployment's, which serves no call,
with the command that sets its tier.

{_EXITS}
"""
_ROTATE_HELP: Final = f"""\
Replace a live source's credential (live.source.rotate). Loom runs the checklist with the
new credential before it stores it; a failing check keeps the old one. The credential is
read from --credential-file PATH (- reads standard input) or --credential-env NAME, never
from an argument: an argument that is no option of this command and no field of the op, a
misspelt one included, exits 2 unshown, since it may be the credential. Needs a namespace
admin.

{_EXITS} A credential given as an argument, an argument that is
no option and no field, or no credential, also exits 2.
"""
_REMOVE_HELP: Final = f"""\
Remove a live source, its stored credential and its schema cards (live.source.remove):
every document under live-card:<name>:, whoever wrote it, except one a legal hold keeps.
For a name no source holds, it retires the cards left under the name. Without --confirm
it prints what would be removed and the command that removes it, and changes nothing;
with --confirm and the name again it removes it. Needs a namespace admin.

{_EXITS} A name no source holds also exits 1 unless a card left under it would be, or
was, retired; a --confirm that is not the name exits 2.
"""
_CATALOGUE_HELP: Final = f"""\
An entity catalogue refreshes the records of one entity kind from an operation of a live
source's approved spec. A refresh that returns fewer of a partition's rows than the keep
ratio of its last accepted count holds that partition: its previous records stay current
until a namespace admin confirms the new count.

{_EXITS}
"""
_CONFIRM_HELP: Final = """\
Confirm a held partition of a live source's entity catalogue (live.catalogue.confirm).
Without --preview-sha256 it prints the partition's accepted and proposed rows, about how
many records the next refresh retires, and the command that confirms, and changes nothing;
with the hash that preview printed it confirms, and the next refresh applies the new count.
Leave --partition out for a catalogue that declares no partition column. Needs a namespace
admin.

  loom live catalogue confirm --namespace analytics --name events --operation services \\
      --partition eu

Exit 0 when the server answered, or when the partition is not held (already confirmed, or
its count recovered); 1 when it refused, the preview changed since it was printed (the new
one is printed), it did not answer, or it did not apply a field the command sent; 2,
before any request, for a flag it does not know or one it needs and was not given.
"""
_QUERY_HELP: Final = """\
Run one named operation of a live source (live.query) and print its rows, after its
estimate where the source estimates or withheld the counts. Name it as
<namespace>/<live source>/<operation>, as a catalogue hit or `loom live source list`
shows it, with its parameters as `name=text` or `name:=json` for a typed value
(`limit:=100`, 'services:=["checkout"]'). A composite read, named
<namespace>/composite/<name>, prints a table of its parts, then each part's result. A
composite read's parameters take the same forms: name:=5 sends a number, name=5 the text
5. The server checks the parameters: a refusal prints its status, its reason and the fix
it names, and each operation the fix suggests as a `try:` line with the command that
runs it. --estimate-only asks for the estimate alone, prints it and reads no rows, and
--max-rows N returns at most N rows.
--calls-json PATH (- reads standard input) sends a JSON array of calls as written, each
with its `op` and `params` and any other call field, in one request.

  loom live query analytics/events/errors_by_service start=now-1h service=checkout
  loom live query --calls-json calls.json --json

Exit 0 when every call answered rows; 1 when a call or the request was refused, the server
did not answer, or it did not apply --max-age-s; 2, before any request, for an address
that is not one, a parameter that is not a token, or flags that do not go together.
"""


# ---------------------------------------------------------------- the parser


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "live",
        help="connect a live source and run its named operations",
        description=__doc__,
        formatter_class=_RAW,
    )
    cmds = p.add_subparsers(dest="live_cmd", required=True)
    source = cmds.add_parser(
        "source",
        help="register, approve, check, list, rotate and remove a live source",
        description=_SOURCE_HELP,
        formatter_class=_RAW,
    )
    verbs = source.add_subparsers(dest="source_cmd", required=True, parser_class=SecretParser)
    add = _verb(verbs, "add", "register or change a live source", _ADD_HELP)
    add.add_argument("--engine", metavar="NAME", help="the database engine (default: the server's)")
    add.add_argument(
        "--tier",
        choices=(*TIERS, INHERIT),
        help="the source's environment tier, inherit to take the deployment's (default: the "
        "stored one, on a first add the deployment's)",
    )
    add.add_argument(
        "--tier-override-reason",
        metavar="TEXT",
        help="a namespace admin's reason the source serves a deployment of another tier, "
        "recorded with who gave it and when; used only when the tiers differ",
    )
    add_secret_options(add, what=CREDENTIAL_FIELD)
    spec = _verb(verbs, "set-spec", "store a spec for approval", _SET_SPEC_HELP)
    spec.add_argument(
        "--spec-file",
        required=True,
        metavar="PATH",
        help="the spec as JSON; - reads standard input",
    )
    spec.set_defaults(stdin_options=("spec_file",))
    approve = _verb(verbs, "approve", "approve the pending spec by its digest", _APPROVE_HELP)
    approve.add_argument("--digest", required=True, help="the digest set-spec printed")
    _verb(verbs, "check", "run the checklist again", _CHECK_HELP)
    _verb(verbs, "list", "list the namespace's live sources", _LIST_HELP)
    rotate = _verb(verbs, "rotate", "replace the credential", _ROTATE_HELP)
    add_secret_options(rotate, what=CREDENTIAL_FIELD)
    remove = _verb(verbs, "remove", "remove a live source", _REMOVE_HELP)
    remove.add_argument("--confirm", metavar="NAME", help="the source's name again, to remove it")
    _add_catalogue(cmds)
    _add_query(cmds)


def _verb(verbs: Any, verb: str, help_text: str, description: str) -> SecretParser:
    """One `loom live source` subcommand with the options every one takes. `add` and
    `rotate`, which read a credential, take no abbreviated option and no short one, so a
    misspelt option or any `-h…` is left over and refused unshown, never read as another
    option or as help; their parser refuses argparse's own errors unshown too. `add`,
    `rotate`, `set-spec` and `list` take field tokens."""
    secret = verb in ("add", "rotate")
    p: SecretParser = verbs.add_parser(
        verb,
        help=help_text,
        description=description,
        formatter_class=_RAW,
        allow_abbrev=not secret,
        add_help=not secret,
    )
    if secret:
        p.add_argument("--help", action="help", help="show this help message and exit")
    if verb != "list":
        p.add_argument("--name", required=True, help="the live source's name")
    p.add_argument("--namespace", help="its namespace (default: the token's)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)
    p.set_defaults(command=f"loom live source {verb}")
    if verb in ("add", "rotate", "set-spec", "list"):
        p.set_defaults(tokens_op=OPS[verb])
    return p


def _seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1.0
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("a number of seconds, 0 or more")
    return seconds


def _add_catalogue(cmds: Any) -> None:
    catalogue = cmds.add_parser(
        "catalogue",
        help="confirm a held partition of a live source's entity catalogue",
        description=_CATALOGUE_HELP,
        formatter_class=_RAW,
    )
    verbs = catalogue.add_subparsers(dest="catalogue_cmd", required=True)
    c = verbs.add_parser(
        "confirm",
        help="review and confirm a held partition",
        description=_CONFIRM_HELP,
        formatter_class=_RAW,
    )
    c.add_argument("--name", required=True, help="the live source's name")
    c.add_argument("--operation", required=True, help="the catalogue's operation")
    c.add_argument(
        "--partition",
        default="",
        help="the held partition; leave it out for a catalogue with no partition column",
    )
    c.add_argument("--preview-sha256", default="", metavar="H", help="the hash the preview printed")
    c.add_argument("--namespace", help="its namespace (default: the token's)")
    c.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(c)
    c.set_defaults(command="loom live catalogue confirm")


def _add_query(cmds: Any) -> None:
    q = cmds.add_parser(
        "query",
        help="run one named operation of a live source",
        description=_QUERY_HELP,
        formatter_class=_RAW,
    )
    q.add_argument(
        "address", nargs="?", help="<namespace>/<live source>/<operation>, as a catalogue hit"
    )
    q.add_argument(
        "params", nargs="*", metavar="PARAM", help="name=text, or name:=json for a typed value"
    )
    q.add_argument(
        "--calls-json",
        metavar="PATH",
        help="a JSON array of calls, sent as written, in place of the address; - reads "
        "standard input",
    )
    q.add_argument(
        "--estimate-only", action="store_true", help="answer the estimate alone; read no rows"
    )
    q.add_argument("--max-rows", type=positive, metavar="N", help="return at most N rows")
    q.add_argument(
        "--max-age-s",
        type=_seconds,
        metavar="S",
        help="the oldest cached answer to take, in seconds; 0 reads the source",
    )
    q.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(q)
    q.set_defaults(command="loom live query", namespace=None)


# ---------------------------------------------------------------- the request


def _usage(command: str, message: str) -> int:
    print(f"{command}: {_line(message)}", file=sys.stderr)
    return EXIT_USAGE


def _json_file(option: str, path: str) -> Any:
    """The JSON value a file, or standard input for `-`, holds. Raises ValueError naming
    the option and the path for one that cannot be read or holds no JSON."""
    try:
        if path == "-":
            text = sys.stdin.read()
        else:
            with open(path, encoding="utf-8") as f:
                text = f.read()
    except OSError as e:
        raise ValueError(f"{option} {path}: {e.strerror or type(e).__name__}") from None
    except UnicodeDecodeError:
        raise ValueError(f"{option} {path}: not UTF-8 text") from None
    try:
        return json.loads(text)
    except ValueError as e:
        raise ValueError(f"{option} {path}: not JSON ({e})") from None


def parse_params(tokens: Sequence[str]) -> dict[str, Any]:
    """An operation's parameters from `name=text` and `name:=json` tokens. Raises
    `FieldError` for a token of another form, a name given twice or JSON that is not."""
    params: dict[str, Any] = {}
    for token in tokens:
        name, equals, raw = token.partition("=")
        as_json = name.endswith(":")
        name = name.removesuffix(":")
        if not equals or not PARAM_NAME.fullmatch(name):
            raise cli_fields.FieldError(f"expected name=text or name:=json, got {token!r}")
        if name in params:
            raise cli_fields.FieldError(f"{name} was given twice")
        if not as_json:
            params[name] = raw
            continue
        try:
            params[name] = json.loads(raw)
        except ValueError:
            raise cli_fields.FieldError(f"{name}: not JSON: {raw!r}") from None
    return params


def _source_body(args: argparse.Namespace) -> dict[str, Any]:
    """The body a `loom live source` subcommand sends: its flags, the credential where it
    takes one, then its field tokens. Raises ValueError (a `SecretError` among them) or
    `FieldError` for what it cannot send."""
    verb = args.source_cmd
    flags: dict[str, Any] = {} if verb == "list" else {NAME_FIELD: args.name}
    if verb == "add":
        if args.engine:
            flags[ENGINE_FIELD] = args.engine
        if args.tier is not None:
            flags[TIER_FIELD] = "" if args.tier == INHERIT else args.tier
        if args.tier_override_reason is not None:
            flags[TIER_REASON_FIELD] = args.tier_override_reason
    elif verb == "approve":
        flags[DIGEST_FIELD] = args.digest
    elif verb == "set-spec":
        spec = _json_file("--spec-file", args.spec_file)
        if not isinstance(spec, dict):
            raise ValueError(f"--spec-file {args.spec_file}: not a JSON object")
        flags[SPEC_FIELD] = spec
    elif verb == "remove" and args.confirm is not None:
        # The typed name is the confirmation; a remove without it is the server's dry run.
        if args.confirm != args.name:
            raise ValueError(f"confirm with --confirm {args.name}")
        flags[APPLY_FIELD] = True
    tokens = getattr(args, "token_fields", None) or {}
    given = verb == "add" and secret_given(args, what=CREDENTIAL_FIELD)
    # A mapped source's source worker holds every upstream credential: one named for it is
    # refused before it is read.
    if given and MAPPED_ENGINE in (args.engine, tokens.get(ENGINE_FIELD)):
        raise ValueError(MAPPED_NO_CREDENTIAL)
    # A re-add that keeps where and as whom the source connects keeps its credential.
    if verb == "rotate" or given:
        flags[CREDENTIAL_FIELD] = read_secret(args, what=CREDENTIAL_FIELD)
    return cli_fields.with_flags(flags, tokens)


def _query_request(args: argparse.Namespace) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The calls `loom live query` sends and the request's other fields. Raises ValueError
    or `FieldError` for what it cannot send."""
    top = {} if args.max_age_s is None else {MAX_AGE_FIELD: args.max_age_s}
    if args.calls_json is None:
        if args.address is None:
            raise ValueError("name the operation, or give --calls-json")
        if not ADDRESS.fullmatch(args.address):
            raise ValueError(_ADDRESS_FORM)
        call: dict[str, Any] = {"op": args.address, "params": parse_params(args.params)}
        if args.estimate_only:
            call["estimate_only"] = True
        if args.max_rows is not None:
            call["max_rows"] = args.max_rows
        return [call], top
    if args.address is not None:
        raise ValueError("--calls-json goes in place of the address and its parameters")
    if args.estimate_only:
        raise ValueError("--estimate-only goes with an address; a call sets estimate_only")
    if args.max_rows is not None:
        raise ValueError("--max-rows goes with an address; a call sets max_rows")
    calls = _json_file("--calls-json", args.calls_json)
    if not (isinstance(calls, list) and calls and all(isinstance(c, dict) for c in calls)):
        raise ValueError(f"--calls-json {args.calls_json}: not a non-empty JSON array of calls")
    return calls, top


# ---------------------------------------------------------------- words


def state_line(row: Mapping[str, Any]) -> str:
    """`<name>: <serving>`, the state the broker serves the source by, with when its last
    passing check expired for a stale one; `-` for a state an older server does not send."""
    state = row.get(SERVING_FIELD) or row.get(STATE_FIELD)
    line = f"{_line(row.get(NAME_FIELD, ''))}: {_line(state or '-')}"
    if state == "stale":
        line += f"; check expired at {utc_minute(row.get(EXPIRES_FIELD))}"
    return line


def check_lines(answer: Mapping[str, Any]) -> list[str]:
    """Whether the source serves (`state_line`), then each failed check
    (`failed_lines`). An answer to a caller below namespace admin carries no checks."""
    return [state_line(answer), *failed_lines(answer.get(CHECKS_FIELD))]


def failed_lines(checks: object) -> list[str]:
    """Each failed check: its number and sentence, what failed, and the statement that
    fixes it."""
    lines = []
    for item in checks if isinstance(checks, list) else []:
        if not isinstance(item, Mapping) or item.get("ok"):
            continue
        lines.append(f"  failed: {_line(item.get('item', ''))}: {_line(item.get(SENTENCE_FIELD))}")
        if subject := item.get("subject"):
            lines.append(f"    {_line(subject)}")
        if statement := item.get("statement"):
            lines.append(f"    run: {_line(statement)}")
    return lines


def check_failed(answer: Mapping[str, Any]) -> bool:
    """Whether the checklist refused the source or any check failed."""
    checks = answer.get(CHECKS_FIELD) or []
    failed = any(isinstance(c, Mapping) and not c.get("ok") for c in checks)
    return failed or answer.get(STATE_FIELD) == "refused"


def audience_text(audience: object) -> str:
    """Who an audience admits, in the Live tab's words: every reader for an empty one."""
    if not isinstance(audience, list | tuple):
        return _cell(audience)
    if not audience:
        return EVERY_READER
    named = []
    for entry in map(str, audience):
        if entry in AUDIENCE_LABELS:
            named.append(AUDIENCE_LABELS[entry])
        elif entry.startswith("subject:"):
            named.append(f"Subject {_line(entry.removeprefix('subject:'))}")
        else:
            named.append(_line(entry))
    return "; ".join(named)


def _value(field: str, value: object) -> str:
    # A key the operation holds on one side only: the tab shows a dash there too.
    if value is None:
        return "-"
    if field == "audience":
        return audience_text(value)
    text = _cell(value)
    return text if len(text) <= _VALUE_CHARS else text[: _VALUE_CHARS - 1] + "…"


def _field_lines(field: str, before: object, after: object, change: str) -> list[str]:
    if field in _STATEMENTS:
        lines = []
        for when, value in (("before", before), ("after", after)):
            if value is None:
                continue
            lines.append(f"    {field} {when}:")
            lines += [f"      {_line(part)}" for part in str(value).splitlines() or [""]]
        return lines
    if change == "added":
        return [f"    {field}: {_value(field, after)}"]
    if change == "removed":
        return [f"    {field}: {_value(field, before)}"]
    return [f"    {field}: {_value(field, before)} -> {_value(field, after)}"]


def _catalogue_reads(decl: Mapping[str, Any]) -> str:
    """What an entity catalogue reads, in the Live tab's words: its key, names, attribute
    columns and partition column."""
    held = decl.get("columns")
    columns: Mapping[str, Any] = held if isinstance(held, Mapping) else {}
    names = [_line(n) for n in columns.get("names") or []]
    attrs = columns.get("attributes")
    pairs = (
        [f"{_line(a)}={_line(c)}" for a, c in attrs.items()] if isinstance(attrs, Mapping) else []
    )
    partition = decl.get("partition_column")
    return " · ".join(
        [
            f"key {_line(columns.get('key', ''))}",
            f"names {', '.join(names)}" if names else "no names",
            f"attributes {', '.join(pairs)}" if pairs else "no attributes",
            f"partition column {_line(partition)}" if partition else "one partition",
        ]
    )


def catalogue_lines(changes: object) -> list[str]:
    """The entity catalogues approving a spec adds, changes (each field before and after)
    or removes, in the Live tab's words."""
    lines: list[str] = []
    for change in changes if isinstance(changes, list) else []:
        if not isinstance(change, Mapping):
            continue
        op = _line(change.get("operation", ""))
        was, now = change.get("before"), change.get("after")
        before: Mapping[str, Any] = was if isinstance(was, Mapping) else {}
        after: Mapping[str, Any] = now if isinstance(now, Mapping) else {}
        kind = change.get("change")
        if kind == "added":
            to = _line(after.get("entity_kind", ""))
            lines.append(f"  {CATALOGUE_ADDED}: {op} -> {to} · {_catalogue_reads(after)}")
        elif kind == "removed":
            lines.append(f"  {CATALOGUE_REMOVED}: {op} -> {_line(before.get('entity_kind', ''))}")
        else:
            lines.append(f"  {CATALOGUE_CHANGED}: {op}")
            for field in map(str, change.get("fields") or []):
                was_v, now_v = _value(field, before.get(field)), _value(field, after.get(field))
                lines.append(f"    {_line(field)}: {was_v} -> {now_v}")
    return lines


def diff_lines(diff: Mapping[str, Any]) -> list[str]:
    """What approving a spec changes, as the Live tab shows it: each operation added,
    changed (marked when it widens its audience) or removed, then its fields, the audience
    and the statement first, each value before and after; then a changed card text, then
    each entity catalogue added, changed or removed."""
    lines: list[str] = []
    for change in diff.get("changes") or []:
        if not isinstance(change, Mapping):
            continue
        kind = change.get("change")
        what = {"added": "new operation", "removed": "removed"}.get(str(kind), "changed")
        if kind == "changed" and change.get("widens_audience"):
            what += ", widens audience"
        lines.append(f"  {_line(change.get('id', ''))}: {what}")
        was, now = change.get("before"), change.get("after")
        before: Mapping[str, Any] = was if isinstance(was, Mapping) else {}
        after: Mapping[str, Any] = now if isinstance(now, Mapping) else {}
        names = [str(f) for f in change.get("fields") or [] if f != "id"]
        ordered = [f for f in _FIRST_FIELDS if f in names] + [
            f for f in names if f not in _FIRST_FIELDS
        ]
        for field in ordered:
            lines += _field_lines(field, before.get(field), after.get(field), str(kind))
    header = diff.get("header")
    if isinstance(header, Mapping) and header.get("fields"):
        fields = [str(f) for f in header["fields"]]
        lines.append(f"  header: {', '.join(map(_line, fields))}")
        old, new = header.get("before") or {}, header.get("after") or {}
        for field in fields:
            lines.append(
                f"    {field}: {_value(field, old.get(field))} -> {_value(field, new.get(field))}"
            )
    return lines + catalogue_lines(diff.get("catalogue_changes"))


def _hosts_line(hosts: object) -> list[str]:
    if not isinstance(hosts, list) or not hosts:
        return []
    return [HOSTS_LINE.format(hosts=", ".join(map(_line, hosts)))]


def _approve_command(args: argparse.Namespace, namespace: str, name: str, digest: str) -> str:
    words = ["loom", "live", "source", "approve", "--namespace", namespace, "--name", name]
    return cli_output.printed_command([*words, "--digest", digest], cli_output.session_words(args))


def set_spec_lines(
    args: argparse.Namespace, namespace: str, answer: Mapping[str, Any]
) -> list[str]:
    """The stored spec's digest, what approving it changes (`diff_lines`), the hosts it
    lets this live source reach, and the command that approves it."""
    name, digest = _line(answer.get(NAME_FIELD) or args.name), str(answer.get(DIGEST_FIELD, ""))
    if answer.get("state") == "unchanged":
        return [
            f"{name}: this spec is already active; digest {_line(digest)}",
            *_hosts_line(answer.get(HOSTS_FIELD)),
        ]
    return [
        f"spec stored for {name}, waiting for approval; digest {_line(digest)}",
        *diff_lines(answer),
        *_hosts_line(answer.get(HOSTS_FIELD)),
        f"approve it with `{_approve_command(args, namespace, args.name, digest)}`",
    ]


def _pending_lines(
    args: argparse.Namespace, namespace: str, row: Mapping[str, Any], pending: Mapping[str, Any]
) -> list[str]:
    """A namespace admin's pending spec: who set it and when, what approving it changes
    (or, for a source a move left waiting on its approved spec, that it needs approving
    again), the hosts it lets the source reach, and the command that approves it."""
    digest = str(pending.get(DIGEST_FIELD, ""))
    set_at = pending.get("set_at")
    by = _line(pending.get("set_by") or "-")
    at = utc_minute(set_at) if set_at else "-"
    lines = [f"  pending spec {_line(digest[:12])}, set by {by} at {at}:"]
    if digest and digest == row.get("active_spec"):
        lines.append(f"    {REAPPROVE_LINE.format(digest=_line(digest[:12]))}")
    else:
        diff = pending.get("diff")
        lines += [f"  {line}" for line in diff_lines(diff if isinstance(diff, Mapping) else {})]
    lines += [f"    {line}" for line in _hosts_line(pending.get(HOSTS_FIELD))]
    name = str(row.get(NAME_FIELD, ""))
    lines.append(f"    approve it with `{_approve_command(args, namespace, name, digest)}`")
    return lines


def _tier_cell(check: object) -> str:
    """A list row's tier: `<tier>` for a match, else `<tier> (<state>)` (`_TIER_NOTES`);
    '' for a row with no tier check."""
    if not isinstance(check, Mapping):
        return ""
    return f"  tier {_line(check.get(TIER_FIELD))}{_TIER_NOTES.get(str(check.get('state')), '')}"


def _tier_line(
    args: argparse.Namespace, namespace: str, name: str, check: Mapping[str, Any]
) -> str:
    """The `TIER` line of a source whose tier does not match the deployment's, with the
    commands that set its tier."""
    words = ["loom", "live", "source", "add", "--namespace", namespace, "--name", name]
    session = cli_output.session_words(args)
    tier = str(check.get(TIER_FIELD))
    inherit = cli_output.printed_command([*words, "--tier", INHERIT], session)
    override = cli_output.printed_command(
        [*words, "--tier", tier, "--tier-override-reason", "<why>"], session
    )
    return (
        f"TIER {_line(name)}: tier {_line(tier)} does not match this "
        f"{_line(check.get('deployment_tier'))} deployment; not serving. Set the tier with "
        f"`{inherit}` (or `{override}`, a namespace admin)."
    )


def list_lines(args: argparse.Namespace, namespace: str, answer: Mapping[str, Any]) -> list[str]:
    """One line per live source: its engine, whether it serves (NOT_SERVING for one whose
    tier does not match the deployment's), when its checks last passed (when they expired,
    for a stale one) and its tier where the answer carries its check; then its host and
    login when the answer shows them, one line per operation with its probe state, and a
    namespace admin's pending spec. After them, a `TIER` line (`_tier_line`) per source
    whose tier does not match the deployment's."""
    lines, held = [], []
    for row in answer.get(ROWS_FIELD) or []:
        check = row.get(TIER_CHECK_FIELD)
        mismatch = isinstance(check, Mapping) and check.get("state") == MISMATCH
        state = row.get(SERVING_FIELD) or row.get(STATE_FIELD) or "-"
        if state == "stale":
            when = f"check expired at {utc_minute(row.get(EXPIRES_FIELD))}"
        else:
            passed = row.get(CHECK_OK_FIELD)
            # `_age` reads `-` for text that is no time.
            age = _age(passed) if passed else "-"
            when = "last passing check " + ("-" if age == "-" else f"{age} ago")
        name, engine = _line(row.get(NAME_FIELD)), _line(row.get("engine") or "-")
        shown = NOT_SERVING if mismatch else state
        lines.append(f"{name}  {engine}  {_line(shown)}  {when}{_tier_cell(check)}")
        if mismatch:
            held.append(_tier_line(args, namespace, str(row.get(NAME_FIELD, "")), check))
        if row.get(HOST_FIELD) or row.get(LOGIN_FIELD):
            where = (_line(row.get(field) or "-") for field in (HOST_FIELD, LOGIN_FIELD))
            lines.append(f"  {'  '.join(where)}")
        for op in row.get("operations") or []:
            lines.append(f"  {_line(op.get('address'))}  probe {_line(op.get('probe_state'))}")
        lines += catalogue_state_lines(
            args, namespace, str(row.get(NAME_FIELD, "")), row.get(CATALOGUES_FIELD)
        )
        if isinstance(pending := row.get(PENDING_FIELD), Mapping):
            lines += _pending_lines(args, namespace, row, pending)
    return [*lines, *held] or ["No live sources."]


def _count(value: object) -> str:
    return str(value) if isinstance(value, int) and not isinstance(value, bool) else "-"


def partition_label(partition: str) -> str:
    """A catalogue partition as a line names it: `ONE_PARTITION` for `''`."""
    return _line(partition) if partition else ONE_PARTITION


def confirm_command(
    args: argparse.Namespace,
    namespace: str,
    name: str,
    operation: str,
    partition: str,
    digest: str = "",
) -> str:
    """The `loom live catalogue confirm` of a held partition: its preview, or with
    `digest` its confirmation. A catalogue's one partition, `''`, takes no --partition."""
    words = ["loom", "live", "catalogue", "confirm", "--namespace", namespace, "--name", name]
    words += cli_output.option("--operation", operation)
    if partition:
        words += cli_output.option("--partition", partition)
    if digest:
        words += cli_output.option("--preview-sha256", digest)
    return cli_output.printed_command(words, cli_output.session_words(args))


def catalogue_state_lines(
    args: argparse.Namespace, namespace: str, name: str, cards: object
) -> list[str]:
    """One line per entity catalogue of a live source: its operation, its kind, its
    state, its records and when its last run was accepted. A namespace admin's answer
    also carries the last failure's sentence and each held partition, with the command
    that previews its confirmation."""
    lines: list[str] = []
    for card in cards if isinstance(cards, list) else []:
        if not isinstance(card, Mapping):
            continue
        operation = str(card.get(OPERATION_FIELD, ""))
        accepted = card.get("last_accepted_at")
        age = _age(accepted) if accepted else "-"
        lines.append(
            f"  catalogue {_line(operation)} -> {_line(card.get('entity_kind') or '-')}  "
            f"{_line(card.get('state') or '-')}  {_count(card.get('rows'))} rows  "
            f"accepted {'-' if age == '-' else f'{age} ago'}"
        )
        if card.get("last_error_text"):
            lines.append(f"    error: {_line(card['last_error_text'])}")
        for part in card.get(PARTITIONS_FIELD) or []:
            held = part.get(HELD_FIELD) if isinstance(part, Mapping) else None
            if not isinstance(held, Mapping):
                continue
            partition = str(part.get("name") or "")
            review = confirm_command(args, namespace, name, operation, partition)
            lines.append(
                f"    held {partition_label(partition)}: {_count(held.get('accepted'))} accepted, "
                f"{_count(held.get('proposed'))} proposed, since "
                f"{utc_minute(held.get('first_held_at'))}; review with `{review}`"
            )
    return lines


def preview_lines(
    args: argparse.Namespace, namespace: str, preview: Mapping[str, Any]
) -> list[str]:
    """What confirming a held partition accepts: its accepted and proposed rows, about
    how many records the next refresh retires, and the command that confirms it."""
    digest = str(preview.get(PREVIEW_FIELD) or "")
    command = confirm_command(args, namespace, args.name, args.operation, args.partition, digest)
    return [
        f"partition {partition_label(args.partition)} of {_line(args.operation)}: "
        f"{_count(preview.get('accepted_rows'))} accepted, "
        f"{_count(preview.get('proposed_rows'))} proposed; the next refresh retires about "
        f"{_count(preview.get('would_retire'))} records",
        f"confirm with `{command}`",
    ]


def confirmed_lines(args: argparse.Namespace, answer: Mapping[str, Any]) -> list[str]:
    return [
        f"partition {partition_label(args.partition)} of {_line(args.operation)} confirmed: "
        f"{_count(answer.get('proposed_rows'))} rows accepted; the catalogue refreshes at the "
        "worker's next check"
    ]


def remove_lines(
    args: argparse.Namespace, namespace: str, answer: Mapping[str, Any]
) -> tuple[list[str], int]:
    """The server's sentence of what a remove would remove or removed, with the command
    that confirms a dry run. A name no source holds may still have schema cards left
    under it: exit 1 when there is no source and no card under the name would be, or was,
    retired, such as when a legal hold keeps each one."""
    summary = _line(answer.get(SUMMARY_FIELD) or "-")
    if not (answer.get(REMOVED_FIELD) or answer.get(CARDS_RETIRED_FIELD)):
        return [summary], EXIT_REFUSED
    if answer.get(DRY_RUN_FIELD) is False:
        return [summary], EXIT_OK
    words = ["loom", "live", "source", "remove", "--namespace", namespace, "--name", args.name]
    confirm = cli_output.printed_command(
        [*words, "--confirm", args.name], cli_output.session_words(args)
    )
    return [summary, f"confirm with `{confirm}`"], EXIT_OK


def estimate_line(call: Mapping[str, Any]) -> str:
    """What the call would read, as the source estimated it, and the estimate above which
    the call is refused; `-` for a figure the answer does not give. A PromQL call's
    estimate is its points per series, which the ceiling then bounds."""
    est = call.get("estimate") or {}
    if est.get("points") is not None:
        ceiling = est.get("ceiling", "-")
        points = est["points"]
        return f"estimate: {points} points per series; refused above {ceiling} points per series"
    if est.get("counts_withheld"):
        read = "counts withheld (table not attested)"
    elif not est.get("estimable"):
        read = "no estimate for this source"
    else:
        counts = ((est.get(k), k) for k in ("rows", "marks", "parts"))
        read = ", ".join(f"{'-' if n is None else n} {k}" for n, k in counts)
    return f"estimate: {read}; refused above {est.get('ceiling', '-')} estimated rows"


def suggested_command(entry: object, session: Sequence[str] = ()) -> str | None:
    """The `loom live query` that runs the example call of an operation a refusal suggests
    (an entry of its rewrite's `operations`) as printed, each parameter as
    `cli_fields.token` writes it; None for an entry whose example names no operation."""
    example = entry.get("example") if isinstance(entry, Mapping) else None
    if not isinstance(example, Mapping) or not isinstance(op := example.get("op"), str):
        return None
    params = example.get("params") or {}
    if not isinstance(params, Mapping):
        return None
    tokens = [cli_fields.token(name, value) for name, value in params.items()]
    return cli_output.printed_command(["loom", "live", "query", op, *tokens], session)


def refusal_lines(command: str, call: Mapping[str, Any], session: Sequence[str] = ()) -> list[str]:
    """A call that answered no rows: its status and reason, the server's fix (its `text`,
    else the whole rewrite as JSON), the command that runs each operation the fix
    suggests, with the run's `session` options, each proven query it offers
    (`proven_lines`), and when to retry."""
    status, reason = _line(call.get("status")), call.get("reason")
    lines = [f"{command}: {status}" + (f" ({_line(reason)})" if reason else "")]
    if rewrite := call.get("rewrite"):
        fix = rewrite if isinstance(rewrite, Mapping) else {}
        text = fix.get("text")
        if not isinstance(text, str):
            text = json.dumps(rewrite, separators=(",", ":"), ensure_ascii=False, default=str)
        lines.append(_line(text))
        suggested = fix.get("operations")
        for entry in suggested if isinstance(suggested, list) else []:
            if shown := suggested_command(entry, session):
                lines.append(f"  try: {shown}")
        proven = fix.get("proven_queries")
        for entry in proven if isinstance(proven, list) else []:
            if isinstance(entry, Mapping):
                lines += proven_lines(entry)
    if (after := call.get("retry_after_s")) is not None:
        lines.append(f"retry after {_line(after)} s")
    return lines


def proven_lines(entry: Mapping[str, Any]) -> list[str]:
    """A proven query a refusal offers: when the statement it was kept from ran, its
    statement a line at a time, and the values its parameters held then."""
    as_of = entry.get("as_of")
    lines = [f"  proven query (as of {_line(as_of)}):" if as_of else "  proven query:"]
    statement = entry.get("statement")
    lines += [
        f"    {_line(s)}" for s in (statement if isinstance(statement, str) else "").splitlines()
    ]
    example = entry.get("example")
    if isinstance(example, Mapping) and example:
        values = " ".join(f"{_line(name)}={_cell(value)}" for name, value in example.items())
        lines.append(f"    example: {values}")
    return lines


def _cell(value: object) -> str:
    if isinstance(value, str):
        return _line(value)
    return _line(json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str))


def _column(column: object) -> str:
    if isinstance(column, Mapping):
        return _line(column.get("name", ""))
    if isinstance(column, list | tuple) and column:
        return _line(column[0])
    return _line(column)


def table_lines(call: Mapping[str, Any]) -> list[str]:
    """The call's rows under its column names, each cell on one line, the columns aligned.
    A row is an object by column name (format `objects`) or an array in column order
    without the columns in `constants` (`table`), which are put back; a `csv` text prints
    as it came, a line at a time."""
    held = call.get("rows") or []
    if isinstance(held, str):
        return [_line(line) for line in held.splitlines()]
    names = [_column(c) for c in call.get("columns") or []]
    constants = call.get("constants") or {}

    def shown(row: Any) -> list[str]:
        if isinstance(row, Mapping):
            return [_cell(row.get(n)) for n in names]
        values = iter(row)
        return [_cell(constants[n] if n in constants else next(values, None)) for n in names]

    rows = [shown(row) for row in held]
    widths = [max([len(n), *(len(r[i]) for r in rows)]) for i, n in enumerate(names)]

    def joined(cells: Sequence[str]) -> str:
        return "  ".join(c.ljust(w) for c, w in zip(cells, widths, strict=False)).rstrip()

    return [joined(names), *map(joined, rows)]


def cut_line(call: Mapping[str, Any]) -> str:
    """For a call whose reading stopped short of every row: the rows read, the least
    there are in all when known, and why: an `ok` call's `cut.reason` (`limit` at its
    `max_rows`), another call's status and reason; "" for a call that read every row."""
    status = call.get("status")
    if status not in ("partial", "cut_off") and not call.get("truncated"):
        return ""
    line = f"cut: {_line(call.get('row_count', 0))} rows read"
    if (total := call.get("rows_total_at_least")) is not None:
        line += f", at least {_line(total)} in all"
    if status == "ok":
        cut = call.get("cut")
        reason = cut.get("reason") if isinstance(cut, Mapping) else None
        return line + (f" ({_line(reason)})" if reason else "")
    reason = call.get("reason")
    return line + f" ({_line(status)}" + (f": {_line(reason)})" if reason else ")")


# ---------------------------------------------------------------- a composite read's call

# The call entry's field that names the composite a call ran.
COMPOSITE_FIELD: Final = "composite"
_PART_COLUMNS: Final = ("PART", "KIND", "STATUS", "REASON", "MS")
PART_CUT: Final = "result cut to fit the reply"


def part_table_lines(call: Mapping[str, Any]) -> list[str]:
    """A composite call's parts, one a line: its id, kind, status, reason (`-` for none)
    and milliseconds."""
    parts = [p for p in call.get("parts") or () if isinstance(p, Mapping)]
    rows = [
        {
            "PART": p.get("id"),
            "KIND": p.get("kind"),
            "STATUS": p.get("status"),
            "REASON": p.get("reason") or "-",
            "MS": p.get("elapsed_ms") or 0,
        }
        for p in parts
    ]
    return table_lines({"columns": list(_PART_COLUMNS), "rows": rows})


def search_part_lines(result: Mapping[str, Any], home: str) -> list[str]:
    """A search part's document hits as `loom docs search` prints them, then a count of
    each other section's hits, which --json prints."""
    lines: list[str] = []
    for name, section in result.items():
        hits = section.get("results") if isinstance(section, Mapping) else None
        if not isinstance(hits, list):
            continue
        if name == "knowledge":
            shown = (h for h in hits if isinstance(h, Mapping))
            lines += [text for hit in shown for text in cli_docs_search.hit_lines(hit, home, False)]
        elif hits:
            lines.append(f"{_line(name)}: {len(hits)} hits; --json prints them")
    return lines


def fetch_part_lines(result: Mapping[str, Any]) -> list[str]:
    """A fetch part's documents, each address and title (or `not found`), then each
    linked item: its address, title and state."""
    items = result.get("items")
    lines: list[str] = []
    for item in items if isinstance(items, list) else [result]:
        if isinstance(item, Mapping):
            found = _line(item.get("title") or "") if item.get("found") else "not found"
            lines.append(f"{_line(item.get('source_uri') or '')}\t{found}")
    graph = result.get("graph")
    for node in (graph.get("nodes") if isinstance(graph, Mapping) else None) or ():
        if isinstance(node, Mapping) and (node.get("hop") or 0) >= 1:
            named = (node.get("address"), node.get("title") or "", node.get("state"))
            lines.append("  -> " + "\t".join(_line(v) for v in named))
    return lines


def composite_lines(call: Mapping[str, Any], home: str) -> list[str]:
    """A composite call's part table, then each part under `== <part> (<kind>)
    <status>`, through the printer of its op's own call: a search's hits, a fetch's
    documents and links, a query's or a live call's rows. A part with no result prints its
    reason, or that its result was cut to fit the reply."""
    lines = part_table_lines(call)
    for part in call.get("parts") or ():
        if not isinstance(part, Mapping):
            continue
        head = (part.get("id"), part.get("kind"), part.get("status"))
        lines += ["", "== {} ({}) {}".format(*(_line(v) for v in head))]
        result = part.get("result")
        if not isinstance(result, Mapping):
            why = PART_CUT if part.get("truncated") else part.get("reason") or part.get("status")
            lines.append(_line(why))
        elif part.get("kind") == "search":
            lines += search_part_lines(result, home)
        elif part.get("kind") == "fetch":
            lines += fetch_part_lines(result)
        elif result.get("columns") is not None:
            lines += table_lines(result)
    return lines


# ---------------------------------------------------------------- the calls


def _settled(code: int, answer: Mapping[str, Any], sent: Sequence[str], *, stands: bool) -> int:
    """`code`, or 1 with the not-applied line when the server ignored a field the command
    sent; then the notes of the answer, the fields it ignored that were not sent."""
    missed = cli_output.unapplied(answer, sent)
    if missed:
        then = cli_output.stored_without(missed) if stands else THEN_RETRY
        # A script reads standard output alone, and reads it whole before this line.
        sys.stdout.flush()
        print(cli_output.not_applied_line(missed, then), file=sys.stderr)
        ignored = [f for f in answer.get("ignored_args") or [] if f not in missed]
        answer, code = {**answer, "ignored_args": ignored}, EXIT_REFUSED
    cli_output.print_notes(answer)
    return code


def _refused(args: argparse.Namespace, op: str, body: Mapping[str, Any], e: LoomError) -> int:
    """A refused request, exit 1 (`cli_output.refused_call`), printing the checks that failed
    when the refusal carries them (a failed checklist, or an approval's failed check), the
    credential options when the server asks for a credential the command did not send, and
    `TIER_OVERRIDE_HINT` after an add refused for a tier other than the deployment's."""
    checks = e.detail.get(CHECKS_FIELD)
    # A refused checklist says first what it left as it was, as the Live tab does.
    left = REFUSED_LINES.get(getattr(args, "source_cmd", None) or "")
    head = (
        [f"{_line(args.name)}: {left}"]
        if left and e.detail.get("reason") == CHECKLIST_REASON
        else []
    )
    lines = [*head, *failed_lines(checks)] if isinstance(checks, list) else []
    what = "read" if op in (QUERY_OP, OPS["list"]) else "changed"
    code = cli_output.refused_call(args.command, op, e, what=what, json_out=args.json, lines=lines)
    if e.detail.get("reason") == CREDENTIAL_REQUIRED and CREDENTIAL_FIELD not in body:
        print(f"{args.command}: {hint(CREDENTIAL_FIELD)}", file=sys.stderr)
    if op == OPS["add"] and e.detail.get("reason") == TIER_MISMATCH:
        print(f"{args.command}: {TIER_OVERRIDE_HINT}", file=sys.stderr)
    return code


async def _source(args: argparse.Namespace, base_url: str | None, body: dict[str, Any]) -> int:
    verb = args.source_cmd
    async with docs_session(args, base_url) as agent:
        namespace = str(agent.namespace)
        try:
            answer = await agent.call(OPS[verb], body)
        except NotAppliedError:
            raise
        except LoomError as e:
            return _refused(args, OPS[verb], body, e)
    code = EXIT_OK
    if verb == "set-spec":
        lines = set_spec_lines(args, namespace, answer)
    elif verb == "list":
        lines = list_lines(args, namespace, answer)
    elif verb == "remove":
        lines, code = remove_lines(args, namespace, answer)
    else:
        lines = check_lines(answer)
        code = EXIT_REFUSED if verb == "check" and check_failed(answer) else EXIT_OK
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        _say(sys.stdout, lines)
    stands = verb in ("add", "rotate", "set-spec", "approve") or APPLY_FIELD in body
    return _settled(code, answer, list(body), stands=stands)


def _confirm_refused(args: argparse.Namespace, namespace: str, e: LoomError) -> int:
    """A refused confirmation: exit 0 with `NOT_HELD_LINE` for a partition that is not
    held, since what the command asked for is done or no longer needed; otherwise 1, with
    the new preview and its command when the preview changed."""
    reason = e.detail.get("reason")
    if reason == NOT_HELD:
        if args.json:
            print(json.dumps({"code": e.code, **e.detail}, indent=2, default=str))
        else:
            print(NOT_HELD_LINE.format(partition=partition_label(args.partition)))
        return EXIT_OK
    preview = e.detail.get(PREVIEW_DETAIL)
    lines: list[str] = []
    if reason == PREVIEW_CHANGED and isinstance(preview, Mapping):
        lines = preview_lines(args, namespace, preview)
    return cli_output.refused_call(
        args.command, CONFIRM_OP, e, what="changed", json_out=args.json, lines=lines
    )


async def _confirm(args: argparse.Namespace, base_url: str | None) -> int:
    body: dict[str, Any] = {
        SOURCE_NAME_FIELD: args.name,
        OPERATION_FIELD: args.operation,
        PARTITION_FIELD: args.partition,
    }
    if args.preview_sha256:
        body[PREVIEW_FIELD] = args.preview_sha256
    async with docs_session(args, base_url) as agent:
        namespace = str(agent.namespace)
        try:
            answer = await agent.call(CONFIRM_OP, body)
        except NotAppliedError:
            raise
        except LoomError as e:
            return _confirm_refused(args, namespace, e)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    elif answer.get("confirmed"):
        _say(sys.stdout, confirmed_lines(args, answer))
    else:
        _say(sys.stdout, preview_lines(args, namespace, answer))
    return _settled(EXIT_OK, answer, list(body), stands=bool(answer.get("confirmed")))


def _print_call(
    command: str,
    call: Mapping[str, Any],
    *,
    titled: bool,
    text: bool,
    estimate_only: bool,
    session: Sequence[str],
) -> int:
    """One call's answer: its estimate when it has one to show, and its rows on standard
    output (with --json, none: the answer holds them); the refusal or the cut on standard
    error. Exit 1 for a call that answered no rows. Every answered run carries its
    estimate: a call sent `estimate_only` prints it alone, and another prints it before
    its rows only where the source estimates or withheld the counts, so a source that
    never estimates prints no line on a run. A composite call prints its parts
    (`composite_lines`) instead of rows."""
    served = call.get("status") in SERVED
    estimate = call.get("estimate")
    # A composite call that ran its parts: their table and results, and no cut line.
    composite = isinstance(call.get(COMPOSITE_FIELD), Mapping) and call.get("parts") is not None
    if text:
        lines = [f"{_line(call.get('id', ''))}:"] if titled else []
        shown = isinstance(estimate, Mapping) and (
            estimate_only or estimate.get("estimable") or estimate.get("counts_withheld")
        )
        if shown:
            lines.append(estimate_line(call))
        if composite:
            lines += composite_lines(call, str(call.get("op") or "").split("/", 1)[0])
        elif served and not estimate_only and call.get("columns") is not None:
            lines += table_lines(call)
        if call.get("hint"):
            lines.append(_line(call["hint"]))
        _say(sys.stdout, lines)
    if not served:
        sys.stdout.flush()
        named = f"{command}: {_line(call.get('id', ''))}" if titled else command
        _say(sys.stderr, refusal_lines(named, call, session))
        return EXIT_REFUSED
    if not composite and (cut := cut_line(call)):
        sys.stdout.flush()
        print(cut, file=sys.stderr)
    return EXIT_OK


async def _query(
    args: argparse.Namespace, base_url: str | None, calls: list[dict[str, Any]], top: dict[str, Any]
) -> int:
    async with docs_session(args, base_url) as agent:
        try:
            answer = await agent.call(QUERY_OP, {CALLS_FIELD: calls, **top})
        except NotAppliedError:
            raise
        except LoomError as e:
            return _refused(args, QUERY_OP, {}, e)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    code, titled = EXIT_OK, args.calls_json is not None
    session = cli_output.session_words(args)
    for sent, call in zip(calls, answer.get(CALLS_FIELD) or [], strict=False):
        if isinstance(call, Mapping):
            code |= _print_call(
                args.command,
                call,
                titled=titled,
                text=not args.json,
                estimate_only=bool(sent.get("estimate_only")),
                session=session,
            )
    return _settled(code, answer, list(top), stands=False)


def _run_query(args: argparse.Namespace, base_url: str | None) -> int:
    try:
        calls, top = _query_request(args)
    except (ValueError, cli_fields.FieldError) as e:
        return _usage(args.command, str(e))
    # The calls' namespace is the session's, so no default namespace is looked up.
    op = calls[0].get("op")
    if isinstance(op, str) and "/" in op:
        args.namespace = op.split("/", 1)[0]
    return asyncio.run(_query(args, base_url, calls, top))


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom live`."""
    if args.live_cmd == "query":
        return _run_query(args, base_url)
    if args.live_cmd == "catalogue":
        return asyncio.run(_confirm(args, base_url))
    try:
        body = _source_body(args)
    except (ValueError, cli_fields.FieldError) as e:
        return _usage(args.command, str(e))
    return asyncio.run(_source(args, base_url, body))
