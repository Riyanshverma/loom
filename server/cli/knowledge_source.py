"""`loom knowledge source list|inspect|check|locate|add|update|rotate|sync-now|assign|exclude|
push|remove`, `import-archive` and its `worker-*` commands: a namespace's document sources
over a running server's `knowledge.source.*` ops, as the token's principal. `inspect`
prints one stored source and `check` probes one; both are in
`server.cli.knowledge_source_inspect`. `locate`, in `server.cli.knowledge_source_locate`,
prints where Loom stands on links or stored addresses. `push` reads, starts, confirms and
ends the change notifications a source's provider sends; its commands are in
`server.cli.knowledge_source_push`. `import-archive` uploads a chat source's workspace
export, previews its import and confirms it, and cancels or undoes an import; it is in
`server.cli.knowledge_source_archive`. Items are given as pasted links
(`--link`), as `TYPE[:VALUE]` (`--item`) or as JSON objects (`--item-json`), a recording
source's meetings as `--meeting-id` or its whole config as a JSON file (`--config`), and
one that reads named people needs `--participants-notified`, worded as Slack's notice;
`--kind-option` sets a shared native source's
options, typed as `loom call` types a field; a credential is read from a file, never from
the command line, by `add` and by `rotate`, which replaces it. A `slack` add or an
update that adds channels, reads one again (`--read-again`), confirms the notice of a
channel the follow item waits on (`--confirm-channel`) or widens the backfill window
(`--backfill-days`, 0 to 3,650) needs `--members-notified`: without it the command prints
the notice to post in each channel and the command that confirms it, and writes nothing.
An add of follow and propose items alone needs none, since nothing of a followed or
offered channel is read before its notice is confirmed, and an offered one is read once
a person adds the app; Loom never joins a channel. `add --private-channels
members|namespace` reads private channels on a restricted namespace, and `namespace`
access needs `--audience-attested`; both are set when the source is added, as is a
`linear` source's `--private-teams-attested`, which its `private_teams` access `namespace`
(`--kind-option`) needs. A field an older server did not apply ends the command with 1.
`add --retention-days` and `--retention-scope` set the retention a source starts with,
`add --rule-json` the exclusion rules, and `--follow-store` makes a recording source
delete what Zoom deleted, read back with `knowledge.source.inspect` after the add; the SDK
CLI's `loom sources retention` and `loom sources rules` change them later.
`update --pause` and `--resume` pause and resume a source, and `update
--description`, `--tag`, `--item-description`, `--item-tag`, `--authority`,
`--example-json`, `--archived-on` and `--preferred` set a source's card, alone in their
call. `sync-now` records a sync request and prints when its sync pass starts; `list` names
on stderr each source archived, or to be archived, with its date and the replacements the
caller reaches, each source whose sync pass held a retirement, which `sync-now
--accept-absent` accepts, and for a Slack source how far it follows Slack's deletions and
edits, until when Slack limited it, each channel it stopped reading with the command that
reads it again or removes it, and a token refused as revoked with when its copies are
deleted and the rotation that stops it, and to a namespace admin each assigned source's
copies withheld for a stale access list and documents not stored without one. `assign`
names the worker subject that syncs a source and takes no credential; with `--dry-run` it
previews the assignment in words and writes nothing. A switch of its `--access` to
`namespace` widens who reads the copies, so it needs `--preview-sha256`: sent without it,
the command prints the preview and the command that confirms it, and exits 2.
`--identity-stream` turns on the identity turns that read the source's users and groups,
and `--identity-kind` names the entity kind its users are recorded as. `exclude`
keeps documents out of a source by their addresses, and with `--remove` lets them back
in. `remove` retires a source of any kind and sends nothing unless the name is typed
again. A pause, a resume, a refresh and a removal of a worker source, and the pause of a
mirrored source, say what becomes of its stored copies (`_copies_sentence`). The
`worker-*` commands call the source worker setup ops: a selection is given as
`--resource` flags or a JSON file, and `worker-preview --save` writes the answer
`worker-register --preview-file` reads. `worker-resources` prints one page of the ids
and titles of the caller's own worker account, which `--resource` takes, and
`worker-capabilities` what the server behind that account supports. `worker-connect`
prints where a person connects their own account and starts nothing: the browser that
finishes a connection holds its cookie. `live` reads one resource of a worker source and
stores nothing. Those ops answer only a call that declares session protection
(`server.cli._client.declares`). `search` names up to three connected sources in one
`knowledge.search` and prints each source's hits and outcome, never the stored passages.
A command that words its answer ends with, on standard error, the fields the server did
not apply and what the answer is missing (`_call`)."""

from __future__ import annotations

import argparse
import json
import math
import shlex
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, tzinfo
from http import HTTPStatus
from pathlib import Path
from typing import Any, Literal, get_args, get_origin
from urllib.parse import urljoin

from server.cli._client import (
    THEN_RETRY,
    UNDECLARED_HINT,
    add_client_options,
    answered_detail,
    connect,
    declares,
    detail_line,
    jwt_claims,
    not_applied_line,
    not_signed_in,
    option,
    post_op,
    print_notes,
    printed_command,
    refused_for_agent,
    sdk_words,
    server_shown,
    session_words,
    stored_without,
    typed_command,
    unapplied,
    undeclared_hint,
)
from server.cli._paths import create_private
from server.cli._transcript_exports import sanitize_display_title
from server.core.hashing import sha256_text
from server.knowledge.domain import rate_budget
from server.knowledge.domain.removals import REASONS
from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S

_NO_MINING = "Do not mine decisions from this source's documents."
# not a setting: the channels one run confirms, `MAX_CONFIRM_CHANNELS` of
# `server.knowledge.domain.sources`. A test holds the two equal: importing that module here
# would load it at every start of `loom`.
CONFIRM_CHANNELS = 100


def register_knowledge_source_cli(ksub: Any) -> None:
    p = ksub.add_parser("source", help="A namespace's document sources, over a running server.")
    ssub = p.add_subparsers(dest="source_command", required=True)
    _register_reads(ssub)
    _register_add(ssub)
    _register_update(ssub)
    _register_rotate(ssub)
    p_sync = ssub.add_parser(
        "sync-now",
        help="Record a request to sync a source and print when its sync pass starts; nothing "
        "is fetched on the request (knowledge.source.sync_now).",
    )
    _common(p_sync)
    p_sync.add_argument("--name", required=True, help="The source's name in the namespace")
    p_sync.add_argument(
        "--full",
        action="store_true",
        help="List every document, not only those changed since the last sync",
    )
    p_sync.add_argument(
        "--accept-absent",
        action="store_true",
        help="Run a full sync pass that may retire every document the source no longer lists. "
        "Use after `loom knowledge source list` shows a held retirement you have checked.",
    )
    p_sync.set_defaults(func=_cmd_sync_now)
    _register_assign(ssub)
    p_remove = ssub.add_parser(
        "remove",
        help="Retire a source: its row goes inactive and its credential is cleared. The "
        "copies of a mirrored source and of one assigned to a worker subject always go; "
        "for an assigned source the answer's documents_pending counts those still live "
        "(knowledge.source.remove).",
    )
    _common(p_remove)
    p_remove.add_argument("--name", required=True, help="The source's name in the namespace")
    p_remove.add_argument(
        "--confirm", required=True, help="Type the source's name again to confirm"
    )
    p_remove.add_argument(
        "--delete-documents",
        action="store_true",
        help="Remove the source's documents for good, every copy, which cannot be restored; "
        "a namespace source's documents stay by default",
    )
    _removal_options(p_remove, "privacy, with --delete-documents only")
    p_remove.set_defaults(func=_cmd_remove)
    _register_exclude(ssub)
    _register_push(ssub)
    _register_archive(ssub)
    _register_worker_setup(ssub)
    _register_worker_resources(ssub)
    _register_worker_capabilities(ssub)
    _register_worker_links(ssub)
    _register_live(ssub)
    _register_search(ssub)


def _register_assign(ssub: Any) -> None:
    """`assign`: a source's worker assignment, with its access, identity and mail options."""
    p_assign = ssub.add_parser(
        "assign",
        help="Assign a source to a worker subject, or change that assignment; who reads the "
        "copies is set by --access (knowledge.source.worker_assign, experimental).",
    )
    _common(
        p_assign,
        "The namespace the copies live in: the agent's own for an agent's subject, a "
        "shared one for any other",
    )
    p_assign.add_argument("--name", required=True, help="The source's name in the namespace")
    p_assign.add_argument(
        "--worker-subject",
        required=True,
        help="The subject whose token syncs the source: an agent's, sa:<trust>:<agent>, "
        "or a service account's",
    )
    p_assign.add_argument(
        "--reader",
        required=True,
        help="The reader the worker runs; push for a source the owner's own service sends "
        "(PushSession in the SDKs), with the push profile digest, --selection listed and the "
        "one --item '*'",
    )
    p_assign.add_argument("--ref", required=True, help="The host's id of the connection")
    p_assign.add_argument(
        "--generation", required=True, type=int, help="The connection's generation, from 1"
    )
    p_assign.add_argument(
        "--profile-digest", required=True, help="The approved reader profile's SHA-256"
    )
    p_assign.add_argument(
        "--selection",
        required=True,
        choices=("selected", "listed"),
        help="selected: each --item is a document; listed: the one --item is a container",
    )
    p_assign.add_argument(
        "--item", action="append", required=True, help="An id to read; repeatable"
    )
    p_assign.add_argument(
        "--changed-since",
        action="store_true",
        help="listed: ask the container only for what changed since the last pass",
    )
    p_assign.add_argument(
        "--max-documents",
        type=int,
        default=None,
        help="The documents kept, at most; default 2000",
    )
    p_assign.add_argument(
        "--paused", action="store_true", help="Keep the assignment and stop its sync"
    )
    p_assign.add_argument(
        "--access",
        choices=("namespace", "mirrored"),
        default=None,
        help="Who reads the copies: namespace, every reader of the namespace; mirrored, only "
        "the readers each upload's access list names. Left out: namespace for a new source, "
        "and an assigned source keeps its own access and bound. Another access switches the "
        "source: its copies are retired and every document is sent again; a switch to "
        "namespace needs --preview-sha256",
    )
    p_assign.add_argument(
        "--permission-lag-bound-s",
        type=int,
        default=None,
        metavar="SECONDS",
        help="With --access mirrored: seconds a copy's access list is trusted after the worker "
        "read it; left out, the deployment's default",
    )
    p_assign.add_argument(
        "--identity-stream",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Whether the worker also reads the source's users and groups, in identity turns "
        "of their own: users become entity records of --identity-kind, and with --access "
        "mirrored a group entry admits the group's members. Left out: off for a new source, "
        "and an assigned source keeps its own",
    )
    p_assign.add_argument(
        "--identity-kind",
        default=None,
        metavar="KIND",
        help="The entity kind the source's users are recorded as, one the namespace defines. "
        "Left out: person for a new source, and an assigned source keeps its own",
    )
    p_assign.add_argument(
        "--owner-webhook",
        default=None,
        metavar="WEBHOOK_ID",
        help="Of a table or push source: the webhook_id of a webhook of the namespace that "
        "takes source.erasure_notice, told when an erasure removes documents of the source; "
        "'' clears it. Left out, the source keeps its own",
    )
    p_assign.add_argument(
        "--derived",
        choices=("true", "false"),
        default=None,
        help="Of a table or push source: true when its documents are produced from Loom "
        "reads, so each declares labels or derived_from_run. Left out, the source keeps its "
        "own",
    )
    _mailing(p_assign, shape=True)
    p_assign.add_argument(
        "--preview-sha256",
        default="",
        metavar="HASH",
        help="Confirms a switch to --access namespace: the preview_sha256 its --dry-run "
        "printed. Without it the switch is refused, and its preview is printed with the "
        "command that confirms it",
    )
    p_assign.add_argument(
        "--dry-run", action="store_true", help="Preview the assignment and write nothing"
    )
    p_assign.set_defaults(func=_cmd_assign)


def _register_reads(ssub: Any) -> None:
    """`list`, then `inspect`, `check` and `locate`."""
    text = "List the namespace's sources, items and sync state (knowledge.source.list)."
    p_list = ssub.add_parser("list", help=text, description=text)
    _common(p_list)
    shown = p_list.add_mutually_exclusive_group()
    shown.add_argument(
        "--json",
        action="store_true",
        help="Print the answer as JSON, as the command does without --progress or --unread",
    )
    shown.add_argument(
        "--progress",
        action="store_true",
        help="Print a table of each source's first and last complete listing, listing "
        "progress, write rate and last good pass instead",
    )
    shown.add_argument(
        "--unread",
        action="store_true",
        help="Print a table of what each source's last complete full listing did not read, "
        "by reason, instead; an admin of the namespace is shown the counts",
    )
    p_list.set_defaults(func=_cmd_list)
    # Imported here: the module takes its helpers from this one.
    from server.cli.knowledge_source_inspect import register_knowledge_source_inspect_cli

    register_knowledge_source_inspect_cli(ssub)
    from server.cli.knowledge_source_locate import register_knowledge_source_locate_cli

    register_knowledge_source_locate_cli(ssub)


def _register_exclude(ssub: Any) -> None:
    text = (
        "Keep documents of this source out of search: each copy is retired, and the source's "
        "sync passes store the document no more. --id is a "
        "document's address, its source_uri as `loom knowledge source inspect` and a search "
        "hit show it. With --remove the documents return at the next full sync pass "
        "(knowledge.source.exclude)."
    )
    p_exclude = ssub.add_parser("exclude", help=text, description=text)
    _common(p_exclude)
    p_exclude.add_argument("--name", required=True, help="The source's name in the namespace")
    p_exclude.add_argument(
        "--id",
        action="append",
        required=True,
        metavar="ADDRESS",
        help="A document's address; repeat for more, 100 at most",
    )
    p_exclude.add_argument(
        "--remove", action="store_true", help="Let the named documents back into the source"
    )
    _removal_options(p_exclude, "other")
    p_exclude.set_defaults(func=_cmd_exclude)


def _removal_options(p: Any, default: str) -> None:
    """--reason and --requester, which a removal records."""
    p.add_argument(
        "--reason",
        choices=REASONS,
        help=f"Why the documents go (default {default})",
    )
    p.add_argument(
        "--requester",
        default="",
        metavar="EMAIL_OR_PRINCIPAL",
        help="Who asked: an email address or a Loom principal (user:<id>); default you",
    )


def _register_push(ssub: Any) -> None:
    # Imported here: the module takes its helpers from this one.
    from server.cli.knowledge_source_push import register_knowledge_source_push_cli

    register_knowledge_source_push_cli(ssub)


def _register_archive(ssub: Any) -> None:
    # Imported here: the module takes its helpers from this one.
    from server.cli.knowledge_source_archive import register_knowledge_source_archive_cli

    register_knowledge_source_archive_cli(ssub)


def _register_add(ssub: Any) -> None:
    p_add = ssub.add_parser(
        "add",
        help="Register a source from links or items (a recording source: meeting ids with "
        "--meeting-id, or a --config file that names people to read), "
        "probed with the credential before anything is stored; a source added with a "
        "credential file is read by every reader of the namespace; a namespace admin may "
        "declare its upstream rate (knowledge.source.add).",
    )
    _common(p_add)
    p_add.add_argument("--name", required=True, help="The source's name in the namespace")
    p_add.add_argument(
        "--kind",
        help="The source kind: gdrive, github, linear, notion, recording or slack; recording "
        "when --config is given and --kind is not",
    )
    _items(p_add)
    _include(p_add, "default docs, slides, pdf, pptx")
    p_add.add_argument(
        "--meeting-id",
        action="append",
        default=[],
        help="A numeric Zoom meeting id (9 to 12 digits); repeat for several, up to 20; "
        "recording only",
    )
    p_add.add_argument(
        "--config",
        metavar="FILE",
        help="recording: the source's config as a JSON object file (- reads standard input), "
        'such as {"provider": "zoom", "scope": "users", "users": ["ada@example.com"]}; '
        "not with --meeting-id",
    )
    links = p_add.add_mutually_exclusive_group()
    links.add_argument(
        "--recording-links",
        action="store_true",
        default=False,
        help="Citations carry the Zoom share link with no passcode; agents may paste it "
        "(default off)",
    )
    links.add_argument(
        "--no-recording-links",
        dest="recording_links",
        action="store_false",
        help="Citations carry no Zoom link (the default)",
    )
    _credential(
        p_add,
        "The file holding the source's read-only credential (slack: the app's xoxb- bot "
        'token, bare or as JSON; github: {"app_id", "installation_id", "private_key"} as '
        'JSON, or the App flags instead; linear: the API key, or an app\'s {"client_id", '
        '"client_secret"} as JSON); - reads it from stdin',
    )
    p_add.add_argument(
        "--retention-days",
        type=int,
        metavar="D",
        help="Delete each document for good D days after its own time (a meeting's start, a "
        "document's last change); default none",
    )
    p_add.add_argument(
        "--retention-scope",
        choices=("discussions", "all"),
        help="What retention reaches: meeting transcripts and Slack items, or every document "
        "(notion, linear and github need all); default the kind's",
    )
    p_add.add_argument(
        "--rule-json",
        action="append",
        default=[],
        metavar="R",
        help='An exclusion rule in force before the first sync pass, as JSON: {"kind": '
        '"title_contains", "value": {"text": "[privileged]"}}; repeat for more; default none',
    )
    p_add.add_argument(
        "--follow-store",
        action="store_true",
        help="recording: delete Loom's copies of transcripts Zoom deletes, from the first "
        "sync pass; default off",
    )
    p_add.add_argument("--dry-run", action="store_true", help="Probe and store nothing")
    p_add.add_argument("--profile-file", metavar="FILE", help=_PROFILE_FILE_ADD)
    p_add.add_argument("--no-mining", action="store_true", help=_NO_MINING)
    p_add.add_argument(
        "--backfill-days",
        type=_backfill_days,
        default=None,
        help="slack: how many days before each channel is added its threads are also read, "
        "0-3,650 (default 30); change it with update",
    )
    _attesting(p_add)
    _private_channels(p_add)
    _private_teams(p_add)
    _kind_option(p_add)
    _rating(p_add)
    _tiering(p_add)
    p_add.set_defaults(func=_cmd_add)


# The tiers `--tier` takes; `update` takes `inherit` too, which sends ''.
_TIERS = ("production", "staging", "development")
_INHERIT = "inherit"


def _tiering(p: argparse.ArgumentParser, *, update: bool = False) -> None:
    """`--tier` and `--tier-override-reason`, each None when not given."""
    p.add_argument(
        "--tier",
        choices=(*_TIERS, _INHERIT) if update else _TIERS,
        default=None,
        help=(
            "The source's environment tier, inherit to take the deployment's; given alone. A "
            "tier other than the deployment's with no override stops the source's sync"
            if update
            else "The source's environment tier; default the deployment's. A tier other than "
            "the deployment's needs --tier-override-reason"
        ),
    )
    p.add_argument(
        "--tier-override-reason",
        default=None,
        metavar="TEXT",
        help="A namespace admin's reason the source runs on a deployment of another tier, "
        "recorded with who gave it and when; used only when the tiers differ",
    )


def _tier_body(args: argparse.Namespace) -> dict[str, Any]:
    """The tier fields a run sends; `inherit` as ''."""
    body: dict[str, Any] = {}
    if args.tier is not None:
        body["tier"] = "" if args.tier == _INHERIT else args.tier
    if args.tier_override_reason is not None:
        body["tier_override_reason"] = args.tier_override_reason
    return body


def _tier_flags(args: argparse.Namespace) -> list[str]:
    """The run's tier flags, for a command that runs it again."""
    return [
        *(option("--tier", args.tier) if args.tier is not None else []),
        *(
            option("--tier-override-reason", args.tier_override_reason)
            if args.tier_override_reason is not None
            else []
        ),
    ]


def _tier_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """One line for each listed source whose tier check is a mismatch, with the commands
    that resolve it (`_tier_line`), and for each one that syncs on an admin's override.
    An answer without the field, an older server's or one of a source with no tier, names
    none."""
    session = session_words(args)
    lines = []
    for source in out.get("sources") or []:
        check = source.get("tier_check") if isinstance(source, dict) else None
        if not isinstance(check, dict):
            continue
        name = str(source.get("name") or "")
        if check.get("state") == "mismatch":
            lines.append(_tier_line(args, name, check, session))
        elif check.get("state") == "override":
            lines.append(
                f"{_one_line(name)}: tier {_one_line(str(check.get('tier')))}, override "
                f"recorded for this {_one_line(str(check.get('deployment_tier')))} deployment"
            )
    return lines


def _tier_line(
    args: argparse.Namespace, name: str, check: Mapping[str, Any], session: list[str]
) -> str:
    """The `TIER` line of a source whose tier check is a mismatch."""
    words = ["loom", "knowledge", "source", "update"]
    words += [*option("--namespace", args.namespace), *option("--name", name)]
    tier = str(check.get("tier"))
    inherit = printed_command([*words, "--tier", _INHERIT], session)
    override = printed_command([*words, "--tier", tier, "--tier-override-reason", "<why>"], session)
    return (
        f"TIER {_one_line(name)}: tier {_one_line(tier)} does not match this "
        f"{_one_line(str(check.get('deployment_tier')))} deployment; sync stopped. Set the "
        f"tier: {inherit} (or {override}, a namespace admin)."
    )


def _private_channels(p: argparse.ArgumentParser) -> None:
    # On add only: a source's access is set when it is added.
    p.add_argument(
        "--private-channels",
        choices=("members", "namespace"),
        default=None,
        help="slack, on a restricted namespace when the deployment allows it: read the private "
        "channels the app is in; members: each copy is readable by the channel's current "
        "members only; namespace: by every reader of the namespace, which needs "
        "--audience-attested",
    )
    p.add_argument(
        "--audience-attested",
        action="store_true",
        default=False,
        help="slack: state that the namespace's readers are the intended audience of the "
        "private channels the source reads; only a person gives it",
    )


def _private_teams(p: argparse.ArgumentParser) -> None:
    # On add only: a source's access is set when it is added.
    p.add_argument(
        "--private-teams-attested",
        action="store_true",
        default=False,
        help="linear: attest that every reader of the namespace may read the issues of the "
        'private teams the source reads, which --kind-option private_teams:=\'{"access": '
        '"namespace"}\' needs; only a person gives it',
    )


def _private_options(args: argparse.Namespace) -> dict[str, Any]:
    """The `kind_options` the private-channel, private-team and private-repository flags
    give."""
    out: dict[str, Any] = {}
    if access := getattr(args, "private_channels", None):
        out["private_channels"] = {"access": access}
    if getattr(args, "audience_attested", False):
        out["audience_attested"] = True
    if getattr(args, "private_teams_attested", False):
        out["private_teams_attested"] = True
    if getattr(args, "private_repositories_attested", None):
        out["private_repositories_attested"] = True
    return out


def _private_flags(args: argparse.Namespace) -> list[str]:
    """The run's private-channel, private-team and private-repository flags, for a command
    that runs it again."""
    access = getattr(args, "private_channels", None)
    flags = option("--private-channels", access) if access else []
    if getattr(args, "audience_attested", False):
        flags.append("--audience-attested")
    if getattr(args, "private_teams_attested", False):
        flags.append("--private-teams-attested")
    if getattr(args, "private_repositories_attested", None):
        flags.append("--private-repositories-attested")
    return flags


def _credential(p: argparse.ArgumentParser, help: str) -> None:
    """`--credential-file`, or a GitHub App's key file with its id and installation, one of
    the two required."""
    given = p.add_mutually_exclusive_group(required=True)
    given.add_argument("--credential-file", help=help)
    given.add_argument(
        "--app-key-file",
        help="github: the file that holds the GitHub App's private key; with --app-id and "
        "--installation-id it makes the credential; - reads it from stdin",
    )
    p.add_argument("--app-id", help="github, with --app-key-file: the GitHub App's id or client id")
    p.add_argument(
        "--installation-id",
        type=int,
        help="github, with --app-key-file: the id of the App's installation that holds the "
        "repositories",
    )


def _credential_text(args: argparse.Namespace) -> str | None:
    """The credential a run gives: `--credential-file`'s text, or the JSON the GitHub App
    flags make; None with the reason printed."""
    app = (args.app_id, args.installation_id)
    if args.app_key_file is None:
        if app != (None, None):
            print("--app-id and --installation-id go with --app-key-file", file=sys.stderr)
            return None
        return _text_file(args.credential_file, "--credential-file")
    if None in app:
        print("--app-key-file: give --app-id and --installation-id with it", file=sys.stderr)
        return None
    key = _text_file(args.app_key_file, "--app-key-file")
    if key is None:
        return None
    return json.dumps(
        {"app_id": args.app_id, "installation_id": args.installation_id, "private_key": key}
    )


def _credential_flags(args: argparse.Namespace) -> list[str]:
    """The run's credential flags, for a command that runs it again."""
    if args.app_key_file is None:
        return ["--credential-file", args.credential_file]
    return [
        *option("--app-id", args.app_id),
        *option("--installation-id", str(args.installation_id)),
        *option("--app-key-file", args.app_key_file),
    ]


def _register_rotate(ssub: Any) -> None:
    p_rotate = ssub.add_parser(
        "rotate",
        help="Replace a source's credential, probed before it is stored; a probe that fails "
        "stores nothing (knowledge.source.rotate).",
    )
    _common(p_rotate)
    p_rotate.add_argument("--name", required=True, help="The source's name in the namespace")
    _credential(
        p_rotate,
        "The file holding the replacement credential, of the same form as add's; - reads it "
        "from stdin",
    )
    p_rotate.set_defaults(func=_cmd_rotate)


_UPDATE_HELP = (
    "Add and remove a source's items, read a Slack channel again, confirm the notice of its "
    "followed channels or change its backfill window, change its file kinds or turn its "
    "decision mining on or off, the added items probed with the stored credential; pause or "
    "resume a source's sync; set a source's card; declare its upstream rate; set the age past "
    "which its copies are rechecked live; preview and apply a change of its link profile; "
    "cancel and resume the backfill an apply starts; or set the hosts whose pages its "
    "items' links are quoted from (knowledge.source.update)."
)


def _register_update(ssub: Any) -> None:
    p_update = ssub.add_parser(
        "update",
        help=_UPDATE_HELP,
        description=_UPDATE_HELP,
        # A flag is spelled out: `--confirm` is no `--confirm-channel`, which starts reading.
        allow_abbrev=False,
    )
    _common(p_update)
    p_update.add_argument("--name", required=True, help="The source's name in the namespace")
    _items(p_update)
    _include(p_update, "replacing the stored file kinds")
    _items(p_update, prefix="remove-", verb="remove")
    p_update.add_argument(
        "--read-again",
        action="append",
        default=[],
        metavar="CHANNEL_ID",
        help="slack: a channel to read again from now, once it is public again or the app "
        "was invited back, with the threads of its backfill days; repeatable",
    )
    p_update.add_argument(
        "--backfill-days",
        type=_backfill_days,
        default=None,
        help="slack: a new backfill window, 0-3,650 days; a wider one needs --members-notified",
    )
    p_update.add_argument(
        "--confirm-channel",
        action="append",
        default=[],
        metavar="CHANNEL_ID",
        help="slack: a channel of the follow item waiting for its notice, to read from now; "
        "post the notice in it first and give --members-notified; repeatable, up to "
        f"{CONFIRM_CHANNELS} a run",
    )
    p_update.add_argument(
        "--notice-sha256",
        default=None,
        metavar="HEX",
        help="slack, with --confirm-channel: the SHA-256 of the notice you posted (inspect "
        "prints it); a changed notice refuses the run and prints the new one",
    )
    p_update.add_argument(
        "--config",
        metavar="FILE",
        help="A recording source's whole config as a JSON file (- reads standard input); it "
        "replaces the stored one",
    )
    _mining(p_update)
    _pausing(p_update)
    _attesting(p_update)
    _carding(p_update)
    _mailing(p_update, shape=False)
    _kind_option(p_update)
    p_update.add_argument(
        "--rolling-days",
        type=int,
        default=None,
        metavar="N",
        help="gdrive: the rolling window, 2 to 30 days: each copy is derived again before it "
        "is N days old (kind_options.rolling_days)",
    )
    _rating(p_update, clears=True)
    p_update.add_argument(
        "--recheck-after-s",
        type=_recheck_seconds,
        default=None,
        metavar="SECONDS",
        help="A shared or connected source whose copies are read per item: once a copy's "
        "access list is older than this, a read asks the source before serving it and "
        "withholds it when the source gives no answer; 0 turns it off. Given alone.",
    )
    _profiling(p_update)
    p_update.add_argument(
        "--derivation",
        choices=("cancel", "resume"),
        default=None,
        help="cancel stops the profile backfill; resume restarts it after a cancel (not "
        "--resume, which resumes a paused source). A namespace admin's, given alone.",
    )
    _tiering(p_update, update=True)
    _unfurling(p_update)
    p_update.set_defaults(func=_cmd_update)


def _unfurling(p: argparse.ArgumentParser) -> None:
    """The unfurl option's flags of `update`, each None or [] when not given."""
    p.add_argument(
        "--unfurl-host",
        action="append",
        default=[],
        metavar="HOST",
        help="A host whose pages the links in the source's items are quoted from, after each "
        "item's text; under outbound_hosts_mode=enforce, one on the outbound host allowlist. "
        "Repeatable: the flags name the whole list. The unfurl options go alone, a namespace "
        "admin's; an update keeps what it does not name",
    )
    for flag, what in (
        ("--unfurl-per-item", "Links quoted per item"),
        ("--unfurl-timeout-s", "Seconds one item's fetches may take together"),
        ("--unfurl-max-chars", "Characters kept per quoted page"),
    ):
        p.add_argument(
            flag,
            type=_unfurl_limit,
            default=None,
            metavar="N",
            help=f"{what}, at most the deployment's limit; setting takes that limit",
        )
    p.add_argument(
        "--unfurl-key-pattern",
        action="append",
        default=[],
        metavar="RE",
        help="An RE2 pattern: a link one matches may carry a key and is never requested. "
        "Repeatable: the flags name the whole list",
    )
    p.add_argument(
        "--no-unfurl-key-patterns",
        action="store_const",
        const=True,
        default=None,
        help="Clear the source's unfurl key patterns",
    )
    p.add_argument(
        "--no-unfurl",
        action="store_const",
        const=True,
        default=None,
        help="Turn unfurl off: no link of the source's items is quoted from its next change",
    )


def _unfurl_limit(value: str) -> int | str:
    """An unfurl limit: a whole number, or `setting` to take the deployment's."""
    if value == _SETTING:
        return value
    if not value.isdecimal():
        raise argparse.ArgumentTypeError(
            f"a whole number, or {_SETTING} to take the deployment's limit"
        )
    return int(value)


def _recheck_seconds(value: str) -> int:
    """`--recheck-after-s`: a whole number of seconds; the server holds it to its bound."""
    if not value.isdecimal():
        raise argparse.ArgumentTypeError("the recheck age is a whole number of seconds")
    return int(value)


_PROFILE_FILE = "A JSON file of source-profile keys to change (not the loom login profile)"
_PROFILE_FILE_ADD = (
    _PROFILE_FILE + ", stored with the source by a namespace admin; a refused profile stores "
    "no source; - reads it from stdin"
)
PROFILE_APPLY_HINT = "dry run: nothing was written; a namespace admin re-runs with --apply to write"


def _profiling(p: argparse.ArgumentParser) -> None:
    """`update`'s link profile flags: the file, previewed unless `--apply`, sent alone."""
    p.add_argument(
        "--profile-file",
        metavar="FILE",
        help=_PROFILE_FILE + "; previews the change over the source's stored items unless "
        "--apply, and goes with no other change; - reads it from stdin",
    )
    # No parser default: an update without --profile-file prints no profile hint.
    applying = p.add_mutually_exclusive_group()
    applying.add_argument(
        "--dry-run",
        action="store_true",
        help="With --profile-file: preview the change and write nothing (the default)",
    )
    applying.add_argument(
        "--apply",
        action="store_true",
        help="With --profile-file: write the change; a namespace admin's",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="With --profile-file: print the answer as JSON",
    )


def _backfill_days(value: str) -> int:
    """`--backfill-days`: a whole number of days within the server's bound."""
    from server.knowledge.domain.sources import MAX_BACKFILL_DAYS

    days = int(value) if value.isdecimal() else -1
    if not 0 <= days <= MAX_BACKFILL_DAYS:
        raise argparse.ArgumentTypeError(f"backfill days are 0 to {MAX_BACKFILL_DAYS:,}")
    return days


# The preview op's client timeout (`client_timeout_s`); the selection proof runs inline.
# A test holds the two equal: importing the op here would load its handlers.
PREVIEW_TIMEOUT_S = PUBLISHER_WAIT_TIMEOUT_S

_COLLECTION = "The collection (namespace)"


def _worker_parser(
    ssub: Any, name: str, summary: str, op: str | None = None
) -> argparse.ArgumentParser:
    """A worker command's parser, its help naming the op it calls: `op`, else the one
    named as the command is."""
    op = op or "knowledge.source." + name.replace("-", "_")
    answered = "experimental; answered only to a call that declares session protection"
    # How a call declares is a second sentence: the CLI reference prints the first.
    text = (
        f"{summary} ({op}; {answered}). A call declares at a terminal, or with "
        "LOOM_SESSION_PROTECTION=v1."
    )
    parser: argparse.ArgumentParser = ssub.add_parser(name, help=text, description=text)
    return parser


def _page_arguments(parser: argparse.ArgumentParser) -> None:
    _common(parser, _COLLECTION)
    parser.add_argument(
        "--limit", type=int, default=None, help="Profiles per page, 1-50; 20 by default"
    )
    parser.add_argument("--after-json", default=None, help="The previous page's next_page, as JSON")


def _register_worker_setup(ssub: Any) -> None:
    p_profiles = _worker_parser(
        ssub,
        "worker-profiles",
        "List the provisioned source worker profiles and the collection's approval of each",
    )
    _page_arguments(p_profiles)
    p_profiles.set_defaults(func=_cmd_worker_profiles)
    p_approve = _worker_parser(
        ssub,
        "worker-approve",
        "Set or revoke the collection's approval of one worker profile",
    )
    _common(p_approve, _COLLECTION)
    _profile(p_approve)
    modes = p_approve.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--mode",
        action="append",
        help="A mode to approve (live, snapshot, selected_refresh); repeatable",
    )
    modes.add_argument("--revoke", action="store_true", help="Revoke the approval")
    p_approve.add_argument("--team-access", action="store_true", help="Approve team reads")
    p_approve.add_argument(
        "--expected-generation", required=True, help="The approval_generation last read"
    )
    p_approve.set_defaults(func=_cmd_worker_approve)
    p_accounts = _worker_parser(
        ssub,
        "worker-accounts",
        "List the worker profiles the collection approves, with your own account on each",
    )
    _page_arguments(p_accounts)
    p_accounts.set_defaults(func=_cmd_worker_accounts)
    p_enroll = _worker_parser(
        ssub,
        "worker-enroll",
        "Link your own worker account to an approved profile",
    )
    _common(p_enroll, _COLLECTION)
    _profile(p_enroll)
    p_enroll.add_argument("--connection-id", required=True, help="Your worker account's ID")
    p_enroll.add_argument(
        "--connection-generation", required=True, help="That account's generation"
    )
    p_enroll.set_defaults(func=_cmd_worker_enroll)
    p_preview = _worker_parser(
        ssub,
        "worker-preview",
        "Check a worker source's selection through your linked account; nothing is written",
    )
    _worker_source(p_preview)
    p_preview.add_argument(
        "--save",
        default=None,
        metavar="FILE",
        help="Write the answer to a new file only you can read, for worker-register "
        "--preview-file, and print a summary; an existing file is never replaced",
    )
    p_preview.set_defaults(func=_cmd_worker_preview)
    p_register = _worker_parser(
        ssub,
        "worker-register",
        "Register the worker source a preview showed",
    )
    _worker_source(p_register)
    p_register.add_argument(
        "--preview-file",
        required=True,
        help="The file worker-preview --save wrote; - reads the answer from stdin",
    )
    p_register.set_defaults(func=_cmd_worker_register)


def _register_worker_resources(ssub: Any) -> None:
    p_resources = _worker_parser(
        ssub,
        "worker-resources",
        "List or search the resources of your own worker account; nothing is imported",
    )
    _common(p_resources, _COLLECTION)
    _profile(p_resources)
    p_resources.add_argument("--connection-id", required=True, help="Your worker account's ID")
    p_resources.add_argument(
        "--query", default=None, help="Search the account for this text; default: list it"
    )
    p_resources.add_argument(
        "--cursor", default=None, help="The previous page's cursor, with the same --query"
    )
    p_resources.add_argument("--json", action="store_true", help="Print the answer as JSON")
    p_resources.set_defaults(func=_cmd_worker_resources)


def _register_worker_capabilities(ssub: Any) -> None:
    p_capabilities = _worker_parser(
        ssub,
        "worker-capabilities",
        "Show what the server behind your own worker account supports",
    )
    _common(p_capabilities, _COLLECTION)
    _profile(p_capabilities)
    p_capabilities.add_argument("--connection-id", required=True, help="Your worker account's ID")
    p_capabilities.add_argument("--json", action="store_true", help="Print the answer as JSON")
    p_capabilities.set_defaults(func=_cmd_worker_capabilities)


def _register_worker_links(ssub: Any) -> None:
    p_link = _worker_parser(
        ssub,
        "worker-link",
        "Link your own enrolled worker account to a team worker source, to read it live",
    )
    _common(p_link, _COLLECTION)
    p_link.add_argument("--name", required=True, help="The team worker source's name")
    p_link.add_argument("--connection-id", required=True, help="Your worker account's ID")
    p_link.set_defaults(func=_cmd_worker_link)
    p_unlink = _worker_parser(
        ssub,
        "worker-unlink",
        "Unlink your own worker account from a worker source, or, as an administrator, a reader's",
    )
    _common(p_unlink, _COLLECTION)
    p_unlink.add_argument("--name", required=True, help="The worker source's name")
    p_unlink.add_argument(
        "--reader", default=None, help="Any verified spelling of the reader; default: yourself"
    )
    p_unlink.set_defaults(func=_cmd_worker_unlink)
    p_disconnect = _worker_parser(
        ssub,
        "worker-disconnect",
        "Disconnect your own worker accounts on a profile; stored copies are kept",
    )
    _common(p_disconnect, _COLLECTION)
    _profile(p_disconnect)
    p_disconnect.set_defaults(func=_cmd_worker_disconnect)
    p_connect = _worker_parser(
        ssub,
        "worker-connect",
        "Print where to connect your own account, for each profile a person authorizes",
        op="knowledge.source.worker_accounts",
    )
    _page_arguments(p_connect)
    p_connect.set_defaults(func=_cmd_worker_connect)


def _register_live(ssub: Any) -> None:
    p_live = _worker_parser(
        ssub,
        "live",
        "Read one selected resource of a worker source now, through your linked account; "
        "nothing is stored",
    )
    _common(p_live, _COLLECTION)
    p_live.add_argument("--name", required=True, help="The worker source's name")
    p_live.add_argument("--resource", required=True, metavar="ID", help="The resource's ID")
    p_live.add_argument("--json", action="store_true", help="Print the answer as JSON")
    p_live.set_defaults(func=_cmd_live)


def _register_search(ssub: Any) -> None:
    text = (
        "Search up to three connected sources now, beside the namespace's documents, and "
        "print each source's hits and what happened to it; nothing is stored "
        "(knowledge.search). A source answers only a call that declares session protection: "
        "at a terminal, or with LOOM_SESSION_PROTECTION=v1."
    )
    p_search = ssub.add_parser("search", help=text, description=text)
    p_search.add_argument("query", help="What to search for")
    _common(p_search, "The namespace searched; a --source with no namespace is one of its sources")
    p_search.add_argument(
        "--source",
        action="append",
        required=True,
        metavar="[NAMESPACE/]NAME",
        help="A connected source to search, split at its last /; repeatable, at most three",
    )
    p_search.add_argument(
        "--top-k", type=int, default=10, help="The hits returned, at most; default 10"
    )
    p_search.add_argument("--json", action="store_true", help="Print the live section as JSON")
    p_search.set_defaults(func=_cmd_search)


def _common(
    p: argparse.ArgumentParser,
    namespace_help: str = "The namespace the source's documents live in",
) -> None:
    p.add_argument("--namespace", required=True, help=namespace_help)
    p.add_argument("--org", default="", help="Default: the token's org")
    add_client_options(p)


def _items(p: argparse.ArgumentParser, prefix: str = "", verb: str = "read") -> None:
    p.add_argument(
        f"--{prefix}link", action="append", default=[], help=f"A link to {verb}; repeatable"
    )
    p.add_argument(
        f"--{prefix}item",
        action="append",
        default=[],
        metavar="TYPE[:VALUE]",
        help=f"An item to {verb} as TYPE[:VALUE], e.g. team:ENG or folder:<id>; repeatable",
    )
    p.add_argument(
        f"--{prefix}item-json",
        action="append",
        default=[],
        help=f'An item to {verb} as JSON, such as {{"type": "folder", "id": "..."}}; repeatable',
    )
    if not prefix:
        p.add_argument(
            "--exclude-data-source",
            action="append",
            default=[],
            metavar="ID_OR_LINK",
            help="notion, beside a workspace item: a data source whose rows are not read, by "
            "its id or a link to it (an exclude_data_source item); repeatable",
        )


def _kind_option(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--kind-option",
        action="append",
        default=[],
        metavar="KEY=TEXT|KEY:=JSON",
        help="A shared native source's option, such as author_tags=true: TEXT typed as the "
        "option is, JSON after :=; repeatable",
    )


def _include(p: argparse.ArgumentParser, then: str) -> None:
    """`--include`, its help ending with `then`: the default kinds, or what they replace."""
    p.add_argument(
        "--include",
        action="append",
        default=None,
        help="gdrive: a file kind to read (docs, slides, pdf, pptx, docx, sheets, xlsx, md, "
        f"txt, csv, html, audio, video), {then}; linear: the data sets of the team and "
        "workspace items given beside it (issues, projects, project_updates, documents, "
        "customer_requests), comma-separated; repeatable",
    )


def _mining(p: argparse.ArgumentParser) -> None:
    """`--mining` and `--no-mining`; with neither, `mining` is None and the op keeps the
    stored value."""
    group = p.add_mutually_exclusive_group()
    group.add_argument(
        "--mining",
        dest="mining",
        action="store_true",
        default=None,
        help="Mine decisions from this source's documents.",
    )
    group.add_argument(
        "--no-mining", dest="mining", action="store_false", default=None, help=_NO_MINING
    )


def _attesting(p: argparse.ArgumentParser) -> None:
    # None when not given, as every other change flag of `update` (`_UPDATE_CHANGES`).
    p.add_argument(
        "--members-notified",
        action="store_true",
        default=None,
        help="slack: say you posted the notice in each channel the call adds, reads again or "
        "confirms, or whose window it widens; without it such a call prints the notice and "
        "writes nothing, and a dry run of such a call prints it either way",
    )
    p.add_argument(
        "--participants-notified",
        action="store_true",
        default=None,
        help="recording: say you told the people whose meetings the source reads that Loom "
        "copies them; without it a config that reads named people prints the notice and "
        "writes nothing, and a dry run prints it either way",
    )
    p.add_argument(
        "--private-repositories-attested",
        action="store_true",
        default=None,
        help="github: state that the namespace's readers are the intended audience of the "
        "source's private repositories, which are read only with it; only a person gives it",
    )


_CLASS_RPS_FORM = "expected CLASS=RPS, for example conversations.history=0.8"


def _finite(text: str, least: float) -> float | None:
    """`text` as a finite number of at least `least`; None for anything else, `nan` and
    `inf` among them."""
    try:
        n = float(text)
    except ValueError:
        return None
    return n if n >= least and math.isfinite(n) else None


def _declared_rps(value: str) -> float:
    """`--declared-rps`: requests a second, at least RPS_MIN."""
    if (rps := _finite(value, rate_budget.RPS_MIN)) is None:
        raise argparse.ArgumentTypeError(
            f"expected requests a second of at least {rate_budget.RPS_MIN:g}, for example 2"
        )
    return rps


def _burst(value: str) -> float:
    """`--burst`: requests sent back to back, at least 1."""
    if (n := _finite(value, 1)) is None:
        raise argparse.ArgumentTypeError("expected a number of requests, at least 1")
    return n


def _class_rps(value: str) -> tuple[str, float]:
    """`--class-rps`: a method class and its rate, `CLASS=RPS`."""
    name, eq, rate = value.partition("=")
    rps = _finite(rate, rate_budget.RPS_MIN) if eq and name else None
    if rps is None:
        raise argparse.ArgumentTypeError(_CLASS_RPS_FORM)
    return name, rps


def _rating(p: argparse.ArgumentParser, *, clears: bool = False) -> None:
    """The declared upstream rate's flags, each None or [] when not given; `clears` adds
    `--no-rate-budget` and says what an update keeps. Setting a rate needs namespace
    administration."""

    def keeps(what: str) -> str:
        return f"; an update keeps the stored {what}" if clears else ""

    p.add_argument(
        "--declared-rps",
        type=_declared_rps,
        default=None,
        metavar="RPS",
        help="Namespace admins: requests a second of every kind of request the source sends "
        "that --class-rps does not name; default the upstream's documented rate. A source "
        "assigned to a worker stores it, but its worker's own requests do not run at it"
        + keeps("burst and class rates"),
    )
    p.add_argument(
        "--burst",
        type=_burst,
        default=None,
        metavar="N",
        help="With a declared rate: requests sent back to back at most, up to 100 seconds of "
        "requests at the lowest rate declared; default the larger of 1 and the rate"
        + keeps("rate and class rates"),
    )
    p.add_argument(
        "--class-rps",
        type=_class_rps,
        action="append",
        default=[],
        metavar="CLASS=RPS",
        help="Requests a second of one method class of the kind's client, such as "
        "conversations.history=0.8; repeatable" + keeps("rate, burst and other classes"),
    )
    if clears:
        p.add_argument(
            "--no-rate-budget",
            action="store_true",
            default=None,
            help="Clear the source's declared rate, its burst and every class rate: each "
            "request runs at its documented rate. To drop one class rate or the burst, clear "
            "the rate, then declare again what stays",
        )


def _rate_refused(args: argparse.Namespace, budget: Mapping[str, Any]) -> bool:
    """Print why `budget`, the rate the run sends, is one the server refuses; False when
    it takes it."""
    rated = (args.declared_rps, args.burst, args.class_rps) != (None, None, [])
    cap = rate_budget.burst_max(budget)
    burst = budget.get("burst")
    if getattr(args, "no_rate_budget", None) and rated:
        refusal = "--no-rate-budget goes without --declared-rps, --burst and --class-rps"
    elif burst is not None and not cap:
        refusal = "--burst goes with --declared-rps or --class-rps: alone it limits no request"
    elif burst is not None and burst > cap:
        most = rate_budget.millionths(cap)
        refusal = (
            f"--burst is at most {most} at the lowest rate declared: a burst holds the budget "
            f"back burst/rate seconds, {rate_budget.HOLD_MAX_S:g} at most"
            if args.burst is not None
            else f"the stored burst of {rate_budget.millionths(burst)} is past {most}, the most "
            f"at the lowest rate declared: give --burst {most} or less as well"
        )
    else:
        return False
    print(refusal, file=sys.stderr)
    return True


def _flag_rate(args: argparse.Namespace) -> dict[str, Any] | None:
    """The `rate_budget` the run's flags send: None for none, {} for `--no-rate-budget`."""
    if getattr(args, "no_rate_budget", None):
        return {}
    budget: dict[str, Any] = {}
    if args.declared_rps is not None:
        budget["declared_rps"] = args.declared_rps
    if args.burst is not None:
        budget["burst"] = args.burst
    if args.class_rps:
        budget["classes"] = dict(args.class_rps)
    return budget or None


def _pausing(p: argparse.ArgumentParser) -> None:
    """`--pause` and `--resume`; with neither, `paused` is None and the op changes no
    flag."""
    group = p.add_mutually_exclusive_group()
    group.add_argument(
        "--pause",
        dest="paused",
        action="store_true",
        default=None,
        help="Pause a source: it is not synced until it is resumed. Given alone.",
    )
    group.add_argument(
        "--resume",
        dest="paused",
        action="store_false",
        default=None,
        help="Resume a paused source. Given alone.",
    )


_AUTHORITIES = ("primary", "authoritative", "corroborating", "unrated")


def _mailing(p: argparse.ArgumentParser, *, shape: bool) -> None:
    """The mail source options; on `update`, card options, given alone."""
    if shape:
        p.add_argument(
            "--shape",
            choices=("email_thread",),
            default=None,
            help="email_thread: a mail source, which reads the mailboxes --mailbox names, each "
            "thread as one document",
        )
    p.add_argument(
        "--mailbox",
        action="append",
        default=None,
        metavar="MAILBOX",
        help="A mailbox or list archive the mail source reads; repeatable. The mailboxes "
        "given replace the stored list, and the attestation of one they drop is withdrawn",
    )
    p.add_argument(
        "--attest-mailbox",
        nargs=3,
        action="append",
        default=[],
        metavar=("MAILBOX", "PURPOSE", "OWNER"),
        help="A person admin's attestation of a mailbox the directory reports no type for: "
        "its purpose and the team that owns it; repeatable, three values each. Adds or "
        "replaces this mailbox's attestation; others stay",
    )
    p.add_argument(
        "--withdraw-attestation",
        action="append",
        default=[],
        metavar="MAILBOX",
        help="Withdraw this mailbox's attestation; repeatable. Others stay",
    )
    p.add_argument(
        "--acknowledge-wide-credential",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="A person admin's acknowledgement that the credential's reach cannot be checked "
        "against the named mailboxes; never admits one that reaches more",
    )


def _mail_body(args: argparse.Namespace) -> dict[str, Any]:
    """The mail fields the run gives: each flag sent only when given."""
    body: dict[str, Any] = {}
    if getattr(args, "shape", None) is not None:
        body["shape"] = args.shape
    if args.mailbox is not None:
        body["mailboxes"] = list(dict.fromkeys(args.mailbox))
    acts = [{"address": a, "purpose": p, "owner": o} for a, p, o in args.attest_mailbox]
    acts += [{"address": a, "withdraw": True} for a in args.withdraw_attestation]
    if acts:
        body["mailbox_attestations"] = acts
    if args.acknowledge_wide_credential is not None:
        body["mailbox_credential_ack"] = args.acknowledge_wide_credential
    return body


# The mail fields only a person admin sends: `PERSON_ONLY_FIELDS` of `loom call`.
_PERSON_ACTS = ("mailbox_attestations", "mailbox_credential_ack")
# What `loom call` says before it sends a person's act (the SDK's `loom._person_only`),
# word for word: the server package does not depend on the SDK.
_NO_TERMINAL = "{cmd}: a person must run this in their own terminal; agents: tell the user"
_LIMIT_TEXT = (
    "Loom tells a person from an agent by token kind only: sign-in, loom login and "
    "--user-token tokens are people; Standard and My coding agent tokens are agents. An "
    "agent that can run commands as you (a shell holding your loom login session) acts as "
    "you, and review does not stop it. Give agents their own tokens."
)
_SINGLE_USER_TEXT = (
    "On this single-user server, protection and Agent drafts hold against MCP calls only."
)
_PROMPT = "{cmd}: {reason}. Send it as you? [y/N] "
_DECLINED = "nothing was changed"


def _person_refusal(args: argparse.Namespace, cmd: str, body: Mapping[str, Any]) -> int | None:
    """None when `body` may be sent: it takes no person admin's act, or the person at the
    terminal agreed. A shell an agent runs can hold the person's `loom login` session, so
    `cmd` asks first, as `loom call` does, and otherwise exits 2 without a terminal and 1
    on a no, with nothing sent. A run with no token, as on a single-user server, says what
    holds there."""
    sent = [f for f in _PERSON_ACTS if f in body]
    if not sent:
        return None
    reason = f"it sets {', '.join(sent)}"
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(_NO_TERMINAL.format(cmd=f"{cmd} ({reason})"), file=sys.stderr)
        return 2
    print(_LIMIT_TEXT, file=sys.stderr)
    if not jwt_claims(connect(args)[0]):
        print(_SINGLE_USER_TEXT, file=sys.stderr)
    try:
        agreed = input(_PROMPT.format(cmd=cmd, reason=reason)).strip().lower() in {"y", "yes"}
    except EOFError:
        agreed = False
    if agreed:
        return None
    print(_DECLINED, file=sys.stderr)
    return 1


def _mailbox_lines(out: Mapping[str, Any]) -> list[str]:
    """Each mailbox an answer names, with its line, and the refusal of a refused one."""
    lines = []
    for m in out.get("mailboxes") or []:
        lines.append(f"mailbox {m.get('address')}: {m.get('text')}")
        if m.get("scope_text"):
            lines.append(f"  {m.get('scope_text')}")
        if m.get("refusal"):
            lines.append(f"  {m.get('refusal')}")
    return lines


def _mailbox_refusal(line: str, detail: Mapping[str, Any]) -> list[str]:
    """A refused mailbox: the text of each the guard refused, after its address when the
    text does not name it (a credential's refusal), else `line`."""
    refused = detail.get("mailboxes")
    if isinstance(refused, list) and refused:
        return [_named(m) for m in refused if isinstance(m, dict)]
    return [line]


def _named(refused: Mapping[str, Any]) -> str:
    address, text = str(refused.get("address") or ""), str(refused.get("text") or "")
    return text if address in text else f"{address}: {text}"


def _carding(p: argparse.ArgumentParser) -> None:
    """The card options: given alone, with no other change."""
    p.add_argument(
        "--description",
        default=None,
        help="The card's description: what the source holds, what its dates mean and where "
        "it stops, at most 500 characters; '' clears it",
    )
    p.add_argument(
        "--tag",
        action="append",
        default=None,
        help="A tag of the card, <prefix>:<value>; repeatable. The tags given replace the "
        "stored list",
    )
    p.add_argument(
        "--add-tag", action="append", default=[], help="A tag to add to the card's; repeatable"
    )
    p.add_argument(
        "--remove-tag",
        action="append",
        default=[],
        help="A tag to remove from the card's; repeatable",
    )
    p.add_argument("--clear-tags", action="store_true", help="Remove every tag of the card")
    p.add_argument(
        "--item-description",
        action="append",
        default=[],
        metavar="KEY=TEXT",
        help="An item's description, by its item key such as channel:<id>; KEY= removes it; "
        "repeatable. KEY is the `key` of an `items` entry in "
        "`loom sources catalog --source NAME --json`.",
    )
    p.add_argument(
        "--item-tag",
        action="append",
        default=[],
        metavar="KEY=TAG",
        help="Tag an item, KEY=TAG; repeat for more tags on one item. The tags given for an "
        "item replace its stored tags; KEY= removes them. KEY is the `key` of an `items` "
        "entry in `loom sources catalog --source NAME --json`.",
    )
    p.add_argument(
        "--authority",
        choices=_AUTHORITIES,
        default=None,
        help="How far readers may rely on the source",
    )
    p.add_argument(
        "--example-json",
        action="append",
        default=[],
        metavar="E",
        help='A question the source answers, as JSON: {"query": "open incidents", "tags": '
        '["state:open"], "fields": ["severity"]}, run at once and daily as a plain reader; '
        "repeat for more, at most 5. The examples given replace the stored list",
    )
    p.add_argument("--clear-examples", action="store_true", help="Remove every example of the card")
    p.add_argument(
        "--archived-on",
        default=None,
        metavar="YYYY-MM-DD",
        help="The date the source is archived from: searches label its hits archived and "
        "name its replacements; sync continues. '' clears it",
    )
    p.add_argument(
        "--preferred",
        action="append",
        default=None,
        metavar="SOURCE",
        help="A source that replaces this one, name or namespace/name; repeatable. A bare "
        "name must be an active source of the namespace; a namespace/name entry is not "
        "checked, and readers see only those they can reach. The sources given replace "
        "the stored list; --preferred '' clears it",
    )


def _profile(p: argparse.ArgumentParser) -> None:
    p.add_argument("--worker-id", required=True, help="The profile's worker ID")
    p.add_argument("--profile-digest", required=True, help="The profile's digest")


def _worker_source(p: argparse.ArgumentParser) -> None:
    _common(p, _COLLECTION)
    p.add_argument("--name", required=True, help="The source's name in the namespace")
    _profile(p)
    p.add_argument("--connection-id", required=True, help="Your linked worker account's ID")
    p.add_argument(
        "--mode",
        required=True,
        help="live, snapshot or selected_refresh; the last two answer unavailable unless the "
        "server keeps worker copies",
    )
    p.add_argument(
        "--interval-seconds",
        type=int,
        default=None,
        help="selected_refresh: the least seconds between a resource's copies, 300-86400",
    )
    p.add_argument(
        "--team-access",
        action="store_true",
        help="Let other members read; answers unavailable, since no operation links a team reader",
    )
    selection = p.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--resource",
        action="append",
        metavar="ID",
        help="A resource to read, by its ID; repeatable, kept in the order given",
    )
    selection.add_argument(
        "--selection-file",
        help='A JSON list of the resources to read, such as [{"type": "resource", "id": '
        '"..."}]; - reads it from stdin',
    )
    p.add_argument(
        "--replaces",
        default=None,
        metavar="SOURCE_ID",
        help="Replace the selection of your own source of this name and keep the source: "
        "its ID, worker.source_id in `loom knowledge source list`. Every other flag must "
        "be the source's own",
    )


def _item_objects(values: list[str], flag: str = "--item-json") -> list[dict[str, Any]] | None:
    """The items as objects, or None (with the reason printed) when one is not one."""
    out = []
    for value in values:
        try:
            item = json.loads(value)
        except ValueError:
            item = None
        if not isinstance(item, dict):
            print(f"{flag}: not a JSON object: {value[:80]}", file=sys.stderr)
            return None
        out.append(item)
    return out


def _typed_items(values: list[str], flag: str = "--item") -> list[dict[str, Any]] | None:
    """`TYPE[:VALUE]` items as objects (`{"type": TYPE, "id": VALUE}`, or `{"type": TYPE}`
    with no value), or None (with the reason printed) for one that is not one. A value
    that starts with `{` is JSON, which argparse read as an abbreviation of `{flag}-json`
    before this flag existed."""
    from server.knowledge.domain.sources import TRACKER_ID_RE

    out = []
    for value in values:
        if value.lstrip().startswith("{"):
            print(f"{flag}: takes TYPE[:VALUE]; give a JSON item with {flag}-json", file=sys.stderr)
            return None
        kind, _, ident = (part.strip() for part in value.partition(":"))
        if not kind:
            print(f"{flag}: expected TYPE[:VALUE], got {value[:80]!r}", file=sys.stderr)
            return None
        if kind == "team" and ident and not TRACKER_ID_RE.fullmatch(ident.lower()):
            out.append({"type": kind, "key": ident})  # the server resolves a key to its id
        else:
            out.append({"type": kind, "id": ident} if ident else {"type": kind})
    return out


_TRACKER_ITEMS = ("team", "workspace")


def _included(
    items: list[dict[str, Any]], include: list[str] | None
) -> tuple[list[dict[str, Any]], list[str] | None]:
    """The call's items and its own `include`: given beside team or workspace items, the
    data sets go into each of them (a tracker source's are each item's), comma-separated
    values split; else `include` stays the call's."""
    if not include or not any(i.get("type") in _TRACKER_ITEMS for i in items):
        return items, include
    sets = [d.strip() for value in include for d in value.split(",") if d.strip()]
    return [{**i, "include": sets} if i.get("type") in _TRACKER_ITEMS else i for i in items], None


def _all_items(args: argparse.Namespace, prefix: str = "") -> list[dict[str, Any]] | None:
    """The `--{prefix}item-json`, `--{prefix}item` and, unprefixed, `--exclude-data-source`
    items, in that order, or None with the reason printed."""
    attr = prefix.replace("-", "_")
    given = _item_objects(getattr(args, f"{attr}item_json"), f"--{prefix}item-json")
    if given is None:
        return None
    typed = _typed_items(getattr(args, f"{attr}item"), f"--{prefix}item")
    if typed is None:
        return None
    excluded = [] if prefix else getattr(args, "exclude_data_source", None) or []
    return given + typed + [{"type": "exclude_data_source", "id": v} for v in excluded]


def _option_form(annotation: Any) -> str:
    """How `--kind-option KEY=TEXT` types TEXT for a field of this annotation: `bool`,
    `int`, `text`, or `json` for a field that takes only `KEY:=JSON`."""
    args = [a for a in get_args(annotation) if a is not type(None)] or [annotation]
    if all(a is bool for a in args):
        return "bool"
    if all(a is int for a in args):
        return "int"
    if all(a is str or get_origin(a) is Literal for a in args):
        return "text"
    return "json"


def _kind_option_value(key: str, form: str, raw: str, as_json: bool) -> Any:
    """The value of one `--kind-option`; ValueError with the refusal `loom call` gives a
    field of the same type (`sdk/python/loom/cli_fields.py`)."""
    if as_json:
        try:
            return json.loads(raw)
        except ValueError:
            raise ValueError(f"{key}: not JSON: {raw!r}") from None
    if form == "json":
        raise ValueError(f"{key} takes JSON, not text: write {key}:=<json>")
    if form == "bool":
        if raw not in ("true", "false"):
            raise ValueError(f"{key}: expected true or false, got {raw!r}")
        return raw == "true"
    if form == "int":
        try:
            return int(raw)
        except ValueError:
            raise ValueError(f"{key}: expected a whole number, got {raw!r}") from None
    return raw


def _kind_options(values: list[str]) -> dict[str, Any] | None:
    """`--kind-option` values as the body's `kind_options`, or None with the reason
    printed. Only an unknown key and a value of the wrong type are refused here: an update
    names no kind, so the server refuses a key the kind does not take and a value its
    option refuses (BAD_CONFIG)."""
    # Imported here: the CLI loads no wire model until a command needs one.
    from server.knowledge.api.models_sources import KnowledgeSourceKindOptions

    fields = KnowledgeSourceKindOptions.model_fields
    out: dict[str, Any] = {}
    for value in values:
        key, equals, raw = value.partition("=")
        as_json = key.endswith(":")
        key = key.removesuffix(":").strip()
        try:
            if not equals or not key:
                raise ValueError(f"expected KEY=text or KEY:=json, got {value[:80]!r}")
            if key not in fields:
                raise ValueError(f"{key}: not a kind option; known: {', '.join(sorted(fields))}")
            form = _option_form(fields[key].annotation)
            out[key] = _kind_option_value(key, form, raw, as_json)
        except ValueError as e:
            print(f"--kind-option {e}", file=sys.stderr)
            return None
    return out


def _json_file(path: str, flag: str, kind: type, wrong: str) -> Any:
    """The file's JSON value of type `kind`, or None with the reason printed: the file's
    read error, or `wrong` for a value of another type."""
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        value = json.loads(text)
    except (OSError, ValueError) as e:
        # UnicodeDecodeError is a ValueError too.
        why = e.strerror if isinstance(e, OSError) else "not UTF-8 JSON"
        print(f"{flag}: cannot read {path} ({why})", file=sys.stderr)
        return None
    if not isinstance(value, kind):
        print(f"{flag}: {wrong}", file=sys.stderr)
        return None
    return value


def _text_file(path: str, flag: str) -> str | None:
    """The file's text with the space around it stripped, standard input's for `-`, or
    None with the reason printed: the file's read error, or that it is not UTF-8 text.
    The one reader of a file that holds a secret."""
    try:
        text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        why = "not UTF-8 text" if isinstance(e, UnicodeDecodeError) else e.strerror
        print(f"{flag}: cannot read {path} ({why})", file=sys.stderr)
        return None
    return text.strip()


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return ""


def _principal(args: argparse.Namespace) -> tuple[str, str] | None:
    """The token and the org a command calls with, on the server `connect` resolved, or
    None once it has printed why it has none: an agent with no token, or no `--org` and
    no token or one that names no org."""
    token, source = connect(args)
    if refused_for_agent(source):
        return None
    org = args.org or str(jwt_claims(token).get("org") or "")
    if not org and not token:
        print(f"{not_signed_in(args)}, or pass --org", file=sys.stderr)
        return None
    if not org:
        print("Could not infer org from the token; pass --org.", file=sys.stderr)
        return None
    return token, org


def _call(
    args: argparse.Namespace,
    op: str,
    body: dict[str, Any],
    timeout: float | None = None,
    has_status: bool = False,
    show: Callable[[dict[str, Any]], None] | None = None,
    refused: Callable[[argparse.Namespace, str, dict[str, Any]], list[str]] | None = None,
    notes: Callable[[dict[str, Any]], list[str]] | None = None,
    unserved: str = "",
    whole: bool = False,
    reported: Sequence[str] = (),
) -> int:
    """Call `op` and print its answer: as JSON, followed on stderr by the lines `notes`
    makes of it, or through `show` for a command that words it. After `show`, on stderr:
    the fields the server did not apply, but for those of `reported`, which the command
    reports itself (`refuse_unapplied`), and what the answer is missing (`print_notes`),
    unless `whole` says that `show` printed the answer itself as JSON, which holds both;
    then one line when the answer shown carries the server's mark of private source text
    (the JSON holds the mark itself). A refusal prints one line, or what `refused` makes
    of that line and the refusal's detail, and a 401 to a call sent without a token is
    followed by `not_signed_in`. A `denied` or `unavailable` status of a call that
    declared no session protection is followed by `UNDECLARED_HINT`, and so is its
    refusal with `SESSION_PROTECTION_REQUIRED`. With `unserved`, a server that does not
    serve `op` prints that sentence and exits 2. A `refused` that makes no line prints
    none: its command says what the refusal means."""
    principal = _principal(args)
    if principal is None:
        return 2
    token, org = principal
    request = {"org": org, "namespace": args.namespace, **body}
    # Only a command with its own wait passes one; the rest keep `post_op`'s.
    if timeout is None:
        status, out = post_op(args.server_url, op, request, token)
    else:
        status, out = post_op(args.server_url, op, request, token, timeout)
    if status == 0:
        print(f"{op} → no Loom answer: {out.get('detail', '')}", file=sys.stderr)
        return 1
    if status != 200:
        phrase = _phrase(status)
        detail = out.get("detail")
        if unserved and status in (404, 405) and not isinstance(detail, dict):
            # The transport's own answer for a path it does not serve: a Loom refusal's
            # detail is an object with a code.
            print(unserved, file=sys.stderr)
            return 2
        line = detail_line(status, phrase, answered_detail(out))
        refusal = detail if isinstance(detail, dict) else {}
        code = str(refusal.get("code") or "")
        lines = [f"{op} → {line}"] if refused is None else refused(args, f"{op} → {line}", refusal)
        if hint := undeclared_hint(code):
            lines.append(hint)
        if status == 401 and not token:
            lines.append(not_signed_in(args))
        if lines:
            print("\n".join(lines), file=sys.stderr)
        return 1
    if show is None:
        print(json.dumps(out, indent=2, sort_keys=True))
        for line in notes(out) if notes is not None else []:
            print(line, file=sys.stderr)
    else:
        show(out)
        if not whole:
            print_notes(out, reported=reported)
        if out.get("mirrored") is True:
            print("This answer holds text from a private source.", file=sys.stderr)
    # A worker setup op and a live read answer a refusal as a 200 carrying its `status`.
    if has_status and out.get("status") != "ok":
        print(f"{op} → {out.get('status')}", file=sys.stderr)
        if out.get("status") in ("denied", "unavailable") and not declares():
            print(UNDECLARED_HINT, file=sys.stderr)
        return 1
    return 0


def _held_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """One line for each listed source whose last full sync pass held a retirement: how many
    of its copies the listing no longer named, whether the last turn's time ended before
    it checked them (`cut_reason` `absence_check`), and the command that accepts the loss,
    with the options the run was given. An answer without the fields, an older server's,
    names none."""
    from server.knowledge.domain.sources import CUT_ABSENCE_CHECK

    session = session_words(args)
    lines = []
    for source in out.get("sources") or []:
        sync = source.get("sync") if isinstance(source, dict) else None
        if not isinstance(sync, dict):
            continue
        held = sync.get("absent_held")
        if type(held) is not int or held <= 0:
            continue
        name = str(source.get("name") or "")
        words = ["loom", "knowledge", "source", "sync-now"]
        words += [*option("--namespace", args.namespace), *option("--name", name)]
        accept = printed_command([*words, "--accept-absent"], session)
        cut = (
            " The last turn ran out of time before it checked them, so an acceptance it "
            "started with retired nothing."
            if sync.get("cut_reason") == CUT_ABSENCE_CHECK
            else ""
        )
        lines.append(
            f"HELD {_one_line(name)}: {held} of {sync.get('copies', 0)} documents are no "
            f"longer listed and were not retired.{cut} Check the source, then accept the "
            f"loss: {accept}"
        )
    return lines


def _record_results(args: argparse.Namespace) -> str:
    """The command that records results for a held file, in the run's namespace and on
    the run's server (`sdk_words`): a `loom call` that names no namespace writes to the
    token's default."""
    call = ["loom", "call", "knowledge.suites.submit_results"]
    command = printed_command(
        [*call, *option("--namespace", args.namespace)],
        sdk_words(args),
        ["--data", "@results.json"],
    )
    return (
        f"record passing results for a hash with: {command} "
        "(source_uri, content_sha256); the next sync writes the file"
    )


def _suite_held_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """The files a required regression suite holds, as the answer serves them: a line
    for each source that holds any, with their count; a line for each listed file, with
    its address, the hash results are recorded under, the suite and the state (left out
    when the server served none, as to a token narrowed below the namespace); how many
    more the answer does not list; and once, last, the command that records results.
    An answer without the fields, an older server's, names none. A name, an address and
    a suite are a writer's text: each is printed on one line (`_one_line`)."""
    lines = []
    for source in out.get("sources") or []:
        sync = source.get("sync") if isinstance(source, dict) else None
        if not isinstance(sync, dict):
            continue
        total = sync.get("checks_held_total")
        if type(total) is not int or total <= 0:
            continue
        name = _one_line(str(source.get("name") or ""))
        lines.append(f"{name}: {total} file(s) held by a required regression suite")
        listed = [f for f in sync.get("checks_held") or [] if isinstance(f, dict)]
        for f in listed:
            uri, sha, suite, state = (
                _one_line(str(f.get(key) or ""))
                for key in ("source_uri", "content_sha256", "suite", "state")
            )
            line = f"  {uri}  {sha}  suite {suite} revision {f.get('revision') or 0}"
            lines.append(f"{line}  {state}" if state else line)
        if total > len(listed):
            lines.append(f"  and {total - len(listed)} more")
    return [*lines, _record_results(args)] if lines else []


# How long a Slack source's follow times may trail before `list` calls it behind: the
# bound a source keeps while every pass turns it (`LoomSlackFollowBehind`).
# not a setting: the alert rule's threshold, which the chart's rules file states
SLACK_BEHIND_S = 26 * 3600
# What `list` says of a channel a Slack source stopped reading, by its status; `{c}` is
# the channel, `{again}` the command that reads it again, `{remove}` the one that
# removes it. `ok` says nothing.
_STOPPED = {
    "channel_private": (
        "{c} became private. Loom removes the threads it read from it and reads it no "
        "more. Once it is public, post the notice (the same command without "
        "--members-notified prints it) and run: {again}"
    ),
    "channel_external": (
        "{c} is now shared with another organisation. Loom removes the threads it read "
        "from it and reads it no more. Once it is no longer shared, post the notice (the "
        "same command without --members-notified prints it) and run: {again}"
    ),
    "not_in_channel": "The app was removed from {c}. Invite it back, then run: {again}",
    "channel_not_found": "{c} was deleted in Slack. Remove it: {remove}",
    "archived": "{c} is archived; nothing new is read.",
}


def _when(value: object) -> datetime | None:
    """An answer's ISO time with its offset, or None for an empty or unreadable one."""
    try:
        at = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _follow_line(name: str, sync: dict[str, Any], now: datetime) -> str:
    """How far a Slack source follows Slack's deletions and edits: the older of its walk's
    and its recent reply round's times, a warning past `SLACK_BEHIND_S`; '' while either
    is empty."""
    times: list[tuple[datetime, str]] = []
    for key in ("slack_changes_reflected_at", "slack_reply_edits_reflected_at"):
        at = _when(sync.get(key))
        if at is None:
            return ""
        times.append((at, str(sync[key])))
    at, shown = min(times)
    if (now - at).total_seconds() > SLACK_BEHIND_S:
        return f"{name}: Behind: Slack deletions and edits since {shown} may still show in Loom"
    return f"{name}: Slack deletions and edits reflected up to {shown}"


def _channel_lines(args: argparse.Namespace, name: str, source: dict[str, Any]) -> list[str]:
    """A line for each channel the source stopped reading, with the command that reads it
    again or removes it, with the options the run was given."""
    session = session_words(args)
    words = ["loom", "knowledge", "source", "update"]
    words += [*option("--namespace", args.namespace), *option("--name", name)]
    lines = []
    for channel in source.get("channels") or []:
        if not isinstance(channel, dict) or channel.get("follow"):
            continue
        said = _STOPPED.get(str(channel.get("status") or ""))
        if said is None:
            continue
        cid = _one_line(str(channel.get("id") or ""))
        label = _one_line(str(channel.get("name") or ""))
        again = printed_command(
            [*words, *option("--read-again", cid), "--members-notified"], session
        )
        item = json.dumps({"type": "channel", "id": cid})
        remove = printed_command([*words, *option("--remove-item-json", item)], session)
        c = f"#{label}" if label else cid
        lines.append(f"{_one_line(name)}: {said.format(c=c, again=again, remove=remove)}")
    return lines


def _waiting_line(args: argparse.Namespace, name: str, source: dict[str, Any]) -> list[str]:
    """One line for a source whose follow item has channels waiting for their notice: how
    many, since when the longest has waited, and the `inspect` command that lists them and
    prints the command that confirms them."""
    follow = source.get("follow")
    if not isinstance(follow, dict):
        return []
    waiting = follow.get("pending")
    if not isinstance(waiting, int) or waiting <= 0:
        return []
    since = _one_line(str(follow.get("oldest_pending_since") or ""))
    inspect = _again(args, "inspect", ["--name", name], notified=False)
    if waiting == 1:
        said = f"1 channel waits for its notice since {since}"
    else:
        said = f"{waiting} channels wait for their notice, the oldest since {since}"
    return [f"{_one_line(name)}: {said}; see: {inspect}"]


def _proposed_line(args: argparse.Namespace, name: str, source: dict[str, Any]) -> list[str]:
    """One line for a source whose propose item has offers: how many wait for a
    confirmation, how many for the app and, the app in them, how many for a place under
    the follow limit, and the `inspect` command that lists them and prints the command
    that confirms them. A caller below admin is answered no count."""
    propose = source.get("propose")
    if not isinstance(propose, dict):
        return []
    counts = [propose.get(key) for key in ("proposed", "awaiting", "awaiting_place")]
    proposed, awaiting, for_place = (n if isinstance(n, int) and n > 0 else 0 for n in counts)
    if not proposed and not awaiting and not for_place:
        return []
    inspect = _again(args, "inspect", ["--name", name], notified=False)
    said = f"{proposed} channel{'' if proposed == 1 else 's'} proposed, {awaiting} awaiting the app"
    if for_place:
        said += f", {for_place} awaiting a place under the follow limit"
    return [f"{_one_line(name)}: {said}; see: {inspect}"]


def _source_lines(
    out: dict[str, Any], lines_of: Callable[[dict[str, Any], dict[str, Any]], list[str]]
) -> list[str]:
    """The lines `lines_of` gives for each listed source and its `sync` block, {} for an
    answer without one."""
    lines = []
    for source in out.get("sources") or []:
        if isinstance(source, dict):
            found = source.get("sync")
            lines += lines_of(source, found if isinstance(found, dict) else {})
    return lines


def _slack_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """For each listed Slack source: how far it follows Slack's deletions and edits, and
    each channel it stopped reading. An answer without the fields, an older server's,
    names none."""
    now = datetime.now(UTC)

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        if source.get("kind") != "slack":
            return []
        name = str(source.get("name") or "")
        follow = _follow_line(_one_line(name), sync, now)
        lines = [follow] if follow else []
        return (
            lines
            + _channel_lines(args, name, source)
            + _waiting_line(args, name, source)
            + _proposed_line(args, name, source)
        )

    return _source_lines(out, lines_of)


def _disabled_lines(out: dict[str, Any]) -> list[str]:
    """For each listed source whose upstream API is turned off: its reason and what an
    admin does. An answer without `disabled`, an older server's, names none."""

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        off = sync.get("disabled")
        if sync.get("status") != "upstream_disabled" or not isinstance(off, dict):
            return []
        name, reason = str(source.get("name") or ""), str(off.get("reason") or "")
        action = str(off.get("action") or "")
        said = f"the upstream API is turned off ({_one_line(reason)}). {_one_line(action)}"
        return [f"{_one_line(name)}: {said}"]

    return _source_lines(out, lines_of)


def _revoked_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """For each listed source whose last sync pass found its token revoked for a day: since
    when, when its copies are deleted for good, and the rotation that stops it, with the
    options the run was given; once that time has passed, that the deletion has begun and
    that the rotation lets Loom read the source again. An answer without the fields, an
    older server's, names none."""
    session = session_words(args)
    now = datetime.now(UTC)

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        purge_at = sync.get("revoked_purge_at")
        if sync.get("status") != "credential_revoked" or not purge_at:
            return []
        name = str(source.get("name") or "")
        words = ["loom", "knowledge", "source", "rotate"]
        words += [*option("--namespace", args.namespace), *option("--name", name)]
        rotate = printed_command(words, session, ["--credential-file", "FILE"])
        since, at = _one_line(str(sync.get("revoked_since"))), _one_line(str(purge_at))
        refused = f"{_one_line(name)}: token refused since {since}"
        if (due := _when(purge_at)) is not None and due <= now:
            return [
                f"{refused}; Loom has been deleting its copies since {at};"
                f" to read the source again, run: {rotate}"
            ]
        return [f"{refused}; its copies are deleted for good on {at} unless you run: {rotate}"]

    return _source_lines(out, lines_of)


def _paused_lines(out: dict[str, Any]) -> list[str]:
    """For each listed source whose last sync pass ended rate_limited: when its upstream
    budget lets the next request out, while that is ahead. An answer without the field,
    an older server's, names none."""
    now = datetime.now(UTC)

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        until = _when(sync.get("paused_until"))
        if sync.get("status") != "rate_limited" or until is None or until <= now:
            return []
        name = _one_line(str(source.get("name") or ""))
        return [f"{name}: rate limited; continues at {sync.get('paused_until')}."]

    return _source_lines(out, lines_of)


def _link_lines(out: dict[str, Any]) -> list[str]:
    """For each listed source whose last sync pass counted any link: what it wrote,
    tombstoned, refused by reason, found invalid and cut at the per-item cap. An answer
    without the fields, an older server's, names none."""

    def count(sync: dict[str, Any], name: str) -> int:
        value = sync.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        found = sync.get("links_refused")
        refused = {
            str(k): v
            for k, v in (found if isinstance(found, dict) else {}).items()
            if isinstance(v, int) and not isinstance(v, bool) and v > 0
        }
        counts = [count(sync, f"links_{n}") for n in ("written", "retracted", "invalid", "capped")]
        if not any(counts) and not refused:
            return []
        written, retracted, invalid, capped = counts
        reasons = ", ".join(f"{_one_line(r)} {n}" for r, n in sorted(refused.items()))
        name = _one_line(str(source.get("name") or ""))
        when = _one_line(str(sync.get("last_synced_at") or ""))
        return [
            f"{name}: links last pass ({when}): {written} written, {retracted} retracted, "
            f"{sum(refused.values())} refused{f' ({reasons})' if reasons else ''}, "
            f"{invalid} invalid, {capped} capped"
        ]

    return _source_lines(out, lines_of)


def _extractor_lines(out: dict[str, Any]) -> list[str]:
    """For each listed source, a line per reference extractor its profile runs: what it
    matched, linked and dropped since its version first ran, and the items its scan read
    in part where there are any. An answer without the field, an older server's, names
    none."""

    def count(value: Any) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        name = _one_line(str(source.get("name") or ""))
        lines = []
        for e in source.get("extractors") or ():
            if not isinstance(e, dict):
                continue
            dropped = e.get("dropped")
            n = sum(count(v) for v in dropped.values()) if isinstance(dropped, dict) else 0
            cut = count(e.get("read_in_part"))
            label = _one_line(f"{e.get('origin')}/{e.get('id')}@{e.get('version')}")
            part = f", {cut} item{'' if cut == 1 else 's'} read in part" if cut else ""
            lines.append(
                f"{name}: extractor {label}: {count(e.get('matched'))} matched, "
                f"{count(e.get('linked'))} linked, {n} dropped{part} since this version first ran"
            )
        return lines

    return _source_lines(out, lines_of)


# What a cancelled re-derivation stops, and what goes on.
_DERIVATION_CANCELLED = "the backfill stops; items the sync reads again still re-derive"


def _derivation_line(name: str, derivation: Mapping[str, Any]) -> str:
    """A source's re-derivation in words, '' while it is current: its state and profile
    version, its counts when the answer holds them, and what a cancel stops."""

    def count(value: Any) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    state = str(derivation.get("state") or "current")
    if state == "current":
        return ""
    done, total = count(derivation.get("done")), count(derivation.get("total"))
    progress = f"{done:,} / {total:,}" if total else ""
    if state == "cancelled":
        at = f" at {progress}" if progress else ""
        return _one_line(f"{name}: derivation cancelled{at}: {_DERIVATION_CANCELLED}")
    found = derivation.get("unprocessed")
    unprocessed = {
        str(k): n
        for k, v in (found if isinstance(found, dict) else {}).items()
        if (n := count(v)) > 0
    }
    parts = [f"{state} v{count(derivation.get('profile_version'))}"]
    if progress:
        parts.append(progress)
    if unprocessed:
        parts.append(f"unprocessed: {_counted(unprocessed)}")
    return _one_line(f"{name}: derivation {', '.join(parts)}")


def _derivation_lines(out: dict[str, Any]) -> list[str]:
    """For each listed source whose re-derivation is not current: its line
    (`_derivation_line`). An answer without the field, an older server's, names none."""

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        found = source.get("derivation")
        if not isinstance(found, dict):
            return []
        line = _derivation_line(str(source.get("name") or ""), found)
        return [line] if line else []

    return _source_lines(out, lines_of)


def _reader_option_lines(out: dict[str, Any]) -> list[str]:
    """For each listed source whose worker reported its reader's options: each option
    that is set, a nested one as its first value with the rest in parentheses. An
    answer without the field, an older server's, names none."""

    def shown(value: Any) -> str:
        if isinstance(value, dict):
            head, *rest = [shown(one) for one in value.values()] or [""]
            return f"{head} ({', '.join(rest)})" if rest else head
        return json.dumps(value) if isinstance(value, bool) else str(value)

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        options = source.get("reader_options")
        if not isinstance(options, dict):
            return []
        name = _one_line(str(source.get("name") or ""))
        words = [
            f"{key}={shown(value)}"
            for key, value in options.items()
            if value is not None and value is not False
        ]
        return [_one_line(f"{name}: reader options: {', '.join(words) or 'none set'}")]

    return _source_lines(out, lines_of)


def _age_words(seconds: int) -> str:
    """An age in whole days, or in hours under a day."""
    if seconds >= 86400:
        return f"{seconds // 86400} d"
    return f"{seconds // 3600} h" if seconds >= 3600 else "<1 h"


def _rolling_lines(out: dict[str, Any]) -> list[str]:
    """For each listed source whose rolling window applies (`sync.rolling_since`): its
    window, how many copies were derived again and how many media copies were handed to
    transcription again, or that none is in strict mode, and once the governance pass read
    them the age of its oldest copy and the copies removed with none derived again. An
    answer without the fields, an older server's, names none."""
    from server.knowledge.domain.rolling import DEFAULT_DAYS

    def lines_of(source: dict[str, Any], sync: dict[str, Any]) -> list[str]:
        if not sync.get("rolling_since"):
            return []
        options = source.get("kind_options")
        options = options if isinstance(options, dict) else {}
        name = _one_line(str(source.get("name") or ""))
        window = f"{name}: {options.get('rolling_days') or DEFAULT_DAYS}-day window"
        age, purged = sync.get("max_derived_age_s"), sync.get("purged_unrederived")
        tail = f"; oldest copy {_age_words(age)}" if isinstance(age, int) and age > 0 else ""
        tail += f"; {purged} removed unrederived" if isinstance(purged, int) and purged > 0 else ""
        if options.get("rolling_rederive") is False:
            return [f"{window}: copies not re-derived{tail}"]
        total, queued = sync.get("rederived_total"), sync.get("rederive_queued")
        count = f"{total if isinstance(total, int) else 0} copies re-derived"
        if isinstance(queued, int) and queued > 0:
            count += f"; {queued} handed to transcription again"
        return [f"{window}: {count}{tail}"]

    return _source_lines(out, lines_of)


def _tags_pending_lines(out: dict[str, Any]) -> list[str]:
    """For each listed source whose copies do not all carry its card's tags yet: that they
    are being retagged. An answer without the field, an older server's, names none."""

    def lines_of(source: dict[str, Any], _sync: dict[str, Any]) -> list[str]:
        card = source.get("card")
        if not isinstance(card, dict) or card.get("tags_pending") is not True:
            return []
        name = _one_line(str(source.get("name") or ""))
        return [f"{name}: tags pending; its copies are being given the card's tags."]

    return _source_lines(out, lines_of)


def _minute(raw: Any, zone: tzinfo | None = UTC) -> str:
    """An ISO time of an answer to the minute in `zone`, the local zone for None, as
    `2026-12-13 15:05 UTC`: UTC when it names no offset, and as sent when it does not
    read."""
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        return _one_line(str(raw))
    at = at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    return at.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def _cancel_command(args: argparse.Namespace, name: str, change: dict[str, Any]) -> str:
    """The SDK CLI's `loom sources retention` command that stops a pending change, in the
    run's namespace, org and server (`sdk_words`); '' for an exclusion rule's change,
    which that command does not stop."""
    if str(change.get("cause") or "").startswith("rule"):
        return ""
    words = ["loom", "sources", "retention", *option("--namespace", args.namespace)]
    words += [*option("--name", name), *option("--cancel-pending", str(change.get("id")))]
    return printed_command(words, sdk_words(args))


def deferred_words(deferred: dict[str, Any], kind: str) -> str:
    """`retention passed 2, matched an exclusion rule 1`: the deferred deletions by cause
    in the words of `hold_causes.cause_words`."""
    from server.knowledge.domain.hold_causes import cause_words

    return ", ".join(
        f"{cause_words(str(cause), kind)} {n}"
        for cause, n in sorted(deferred.items())
        if type(n) is int and n > 0
    )


def _governance_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """A line for each pending deletion of a listed source, with the SDK CLI's command that
    stops it (shown to an admin, whose answer names who confirmed it), and one for each
    source whose deletions legal holds defer (admins). An answer without the fields, an
    older server's, names none."""
    lines = []
    for source in out.get("sources") or []:
        if not isinstance(source, dict):
            continue
        stored_name = str(source.get("name") or "")
        name = _one_line(stored_name)
        for change in source.get("pending_changes") or []:
            if not isinstance(change, dict):
                continue
            line = (
                f"{name}: {change.get('documents', 0)} documents will be deleted at "
                f"{_minute(change.get('deletes_at'))} ({_one_line(str(change.get('id')))})."
            )
            stop = _cancel_command(args, stored_name, change)
            if change.get("confirmed_by") is not None and stop:
                line += f" To stop the deletion: {stop}"
            lines.append(line)
        deferred = source.get("deferred_deletions")
        if isinstance(deferred, dict) and (
            total := sum(n for n in deferred.values() if type(n) is int and n > 0)
        ):
            words = deferred_words(deferred, str(source.get("kind") or ""))
            lines.append(f"{name}: {total} deletions deferred by legal holds ({words})")
    return lines


# Each access count of a source entry and what it counts, in the order a line names them.
_ACCESS_COUNTS = (
    ("access_stale", "copies withheld because their access list is older than its bound"),
    ("access_missing", "documents not stored because they have no usable list"),
    ("withheld_n1", "kept back by the worker"),
)


def _access_lines(sources: Sequence[Mapping[str, Any]]) -> list[str]:
    """`<name>: ...` of each listed source whose access counts, which a namespace admin
    alone is answered, are not all zero: its copies withheld for a list past the source's
    bound, its documents not stored for want of a usable list, and those its worker kept
    back, each part only when non-zero."""
    lines = []
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        parts = [
            f"{n} {words}"
            for field, words in _ACCESS_COUNTS
            if type(n := source.get(field)) is int and n > 0
        ]
        if parts:
            lines.append(f"{_one_line(str(source.get('name') or ''))}: {'; '.join(parts)}")
    return lines


def _lifecycle_lines(sources: Sequence[Mapping[str, Any]]) -> list[str]:
    """`<name>: archived on <date>; use <namespace/name>, ...` of each archived source, and
    `archives on <date>` of one whose archive date is still ahead."""
    lines = []
    for source in sources:
        held = (source.get("card") or {}).get("lifecycle") or {}
        if not held.get("archived_on"):
            continue
        when = "archived on" if held.get("status") == "archived" else "archives on"
        line = f"{source.get('name')}: {when} {held['archived_on']}"
        if preferred := held.get("preferred"):
            line += f"; use {', '.join(preferred)}"
        lines.append(line)
    return lines


def _cmd_list(args: argparse.Namespace) -> int:
    if args.progress:
        return _call(args, "knowledge.source.list", {}, show=_print_progress)
    if args.unread:
        return _call(args, "knowledge.source.list", {}, show=_print_unread)

    def notes(out: dict[str, Any]) -> list[str]:
        return (
            _lifecycle_lines(out.get("sources") or [])
            + _held_lines(args, out)
            + _tier_lines(args, out)
            + _suite_held_lines(args, out)
            + _slack_lines(args, out)
            + _disabled_lines(out)
            + _revoked_lines(args, out)
            + _paused_lines(out)
            + _reader_option_lines(out)
            + _rolling_lines(out)
            + _tags_pending_lines(out)
            + _governance_lines(args, out)
            + _access_lines(out.get("sources") or [])
            + _link_lines(out)
            + _extractor_lines(out)
            + _derivation_lines(out)
        )

    return _call(args, "knowledge.source.list", {}, notes=notes)


# What `list --progress` prints for an answer whose sources carry no `progress`.
_NO_PROGRESS = "This server does not report progress."


def _print_progress(out: dict[str, Any]) -> None:
    """`list --progress`: one row a source, its engine, when its first and its last
    complete listing ended, how far its current listing has come (`_progress_words`), the
    documents its passes wrote in the last hour and when its newest good pass ended; '—'
    for what the answer leaves empty."""
    sources = [s for s in out.get("sources") or [] if isinstance(s, dict)]
    if sources and not any("progress" in s for s in sources):
        print(_NO_PROGRESS, file=sys.stderr)
        return
    rows = [
        (
            "SOURCE",
            "ENGINE",
            "FIRST COMPLETE",
            "LAST COMPLETE",
            "PROGRESS",
            "WRITTEN/H",
            "LAST GOOD PASS",
        )
    ]
    for source in sources:
        found, sync = source.get("progress"), source.get("sync")
        progress: dict[str, Any] = found if isinstance(found, dict) else {}
        synced: dict[str, Any] = sync if isinstance(sync, dict) else {}
        passes = [p for p in source.get("last_good_pass") or [] if isinstance(p, dict)]
        ended = max((str(p.get("ended_at") or "") for p in passes), default="")
        rate = progress.get("rate_per_hour")
        rows.append(
            (
                str(source.get("name") or ""),
                str(progress.get("engine") or "—"),
                str(synced.get("first_full_at") or "—"),
                str(synced.get("last_full_at") or "—"),
                _progress_words(progress),
                f"{rate:,}" if type(rate) is int else "—",
                ended or "—",
            )
        )
    _print_table(rows)


def _print_table(rows: Sequence[Sequence[str]]) -> None:
    """`rows`, the first its header, as columns aligned to their widest cell."""
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print(
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        )


def _print_unread(out: dict[str, Any]) -> None:
    """`list --unread`: one row a source, when its last complete full listing was recorded
    and what it did not read (`unread_counts`); '—' for a source the answer gives no
    summary of."""
    rows = [("SOURCE", "LISTING", "NOT READ")]
    for source in out.get("sources") or ():
        if not isinstance(source, dict):
            continue
        found = source.get("unread")
        unread: dict[str, Any] = found if isinstance(found, dict) else {}
        rows.append(
            (
                _one_line(str(source.get("name") or "")),
                _one_line(str(unread.get("at") or "—")),
                unread_counts(unread) if unread else "—",
            )
        )
    _print_table(rows)


# What an admin below platform admin is told of a source whose every item is private.
PRIVATE_ONLY = "platform admins only: every item of the source is private"


def unread_counts(unread: dict[str, Any]) -> str:
    """An `unread` summary's counts as `reason=n`, then `reason=unknown` for each reason
    whose count could not be read; `none` when it counts nothing, and `PRIVATE_ONLY` for a
    record only platform admins are shown (`private_only`)."""
    if unread.get("private_only") is True:
        return PRIVATE_ONLY
    counts = unread.get("counts")
    pairs = [
        f"{_one_line(str(reason))}={n}"
        for reason, n in (counts.items() if isinstance(counts, dict) else ())
        if type(n) is int
    ]
    pairs += [f"{_one_line(str(r))}=unknown" for r in unread.get("uncounted") or ()]
    return ", ".join(pairs) or "none"


def _progress_words(progress: dict[str, Any]) -> str:
    """A source's `progress` in the words the dashboard shows without the rate: its items
    and documents done, of the upstream's estimate, and the pages a worker committed, "so
    far" while its listing runs. '—' when it says nothing, as for a source whose counts the
    caller is not shown (`scope: admitted`), whose figures the list leaves null."""

    def number(key: str) -> int | None:
        value = progress.get(key)
        return value if type(value) is int else None

    def noun(n: int, singular: str) -> str:
        return singular if n == 1 else f"{singular}s"

    if progress.get("scope") == "admitted":
        return "—"
    done, estimate = number("documents_done"), number("documents_total_estimate")
    parts = []
    items, total = number("items_done"), number("items_total")
    if items is not None and total is not None:
        parts.append(f"{items:,} of {total:,} {noun(total, 'item')}")
    if done is not None:
        parts.append(
            f"{done:,} of ~{estimate:,} {noun(estimate, 'document')}"
            if estimate
            else f"{done:,} {noun(done, 'document')}"
        )
    if (pages := number("pages_listed")) is not None:
        parts.append(f"{pages:,} {noun(pages, 'page')}")
    if not parts:
        return "—"
    return ", ".join(parts) + ("" if progress.get("listing_ended_at") else " so far")


_RECORDING_ITEMS = (
    "a recording source takes --meeting-id or --config, not --link, --item or --item-json"
)
_MEETING_ID_ALONE = "--meeting-id, --config and --recording-links go with --kind recording"
_BOTH_STDIN = (
    "--config and --credential-file cannot both read standard input: give one of them a file"
)
# Printed after a refusal of a recording add that names a config key an older build does
# not read: the message alone reads as the person's mistake.
_OLDER_BUILD = (
    "A Loom process may run an older build that does not read these recording options yet; "
    "retry once the rollout is done."
)
# What to do about a field an older server added the source without, after the line that
# says it was not applied.
_LINKS_NOT_ADDED = "Turn recording links on once every replica runs this build."
_RETENTION_NOT_ADDED = "Set the retention after the upgrade with:"
_RULES_NOT_ADDED = (
    "Add the exclusion rules after the upgrade with the SDK CLI's `sources rules add`."
)
# What an assignment sent with `--access mirrored` prints when the server stored it
# without `access` (and the bound that goes with it): every reader of the namespace reads
# its copies until it is switched.
_ACCESS_NOT_STORED = (
    "Every reader of the namespace reads this source's copies. Once every replica stores "
    "access lists, run the assignment again with --access mirrored: its copies are "
    "retired and each document is sent again with its list."
)
# A widening refused for a `preview_sha256` its preview no longer matches.
_PREVIEW_CHANGED = "what the change does has changed since its preview; run it again with --dry-run"
_PROFILE_NOT_ADDED = "Set the profile after the upgrade with:"
# An add the server stored whose profile then failed: `degraded` in the answer says why.
_PROFILE_NOT_STORED = (
    "The source was added without its profile; the answer's degraded says why. Set it with:"
)
_FOLLOW_NOT_ADDED = (
    "This server can't apply follow-the-store yet. Turn it on in Privacy and retention… "
    "after the upgrade."
)


def _retention(args: argparse.Namespace) -> dict[str, Any]:
    """The `retention` an add sends: the keys given, none when no flag was."""
    given = {
        "retention_days": args.retention_days,
        "retention_scope": args.retention_scope,
        "follow_store": True if args.follow_store else None,
    }
    return {key: value for key, value in given.items() if value is not None}


def _follow_store_read(args: argparse.Namespace) -> int:
    """After an add with `--follow-store`: the source read back, and 1 with a line when it
    does not follow the store, which an older server drops without naming it (the field
    is nested in `retention`)."""
    answered: dict[str, Any] = {}
    code = _call(
        args, "knowledge.source.inspect", {"name": args.name}, show=answered.update, whole=True
    )
    if code:
        return code
    if answered.get("follow_store") is not True:
        print(_FOLLOW_NOT_ADDED, file=sys.stderr)
        return 1
    return 0


def _retention_flags(args: argparse.Namespace) -> list[str]:
    """The retention flags the run was given, as a printed command repeats them."""
    flags: list[str] = []
    if args.retention_days is not None:
        flags += option("--retention-days", str(args.retention_days))
    if args.retention_scope:
        flags += option("--retention-scope", args.retention_scope)
    return flags


def _retention_command(args: argparse.Namespace) -> str:
    """The SDK CLI's `loom sources retention` command that sets the retention an add asked
    for, in the run's namespace, org and server (`sdk_words`)."""
    words = ["loom", "sources", "retention", *option("--namespace", args.namespace)]
    words += [*option("--name", args.name), *_retention_flags(args)]
    return printed_command(words, sdk_words(args))


def _profile_command(args: argparse.Namespace) -> str:
    """The update that sets the profile an add sent, from the same file, in the run's
    namespace, org and server (`_again`); a profile read from standard input is printed as
    `<file>`, as `_replayed_flags` prints it."""
    flags = ["--name", args.name, "--profile-file", _replayed_path(args.profile_file), "--apply"]
    return _again(args, "update", flags, notified=False)


def _replayed_path(path: str) -> str:
    """A file flag's value in a printed command: `<file>` for `-`, standard input, which a
    replayed command would wait on with nothing to read."""
    return "<file>" if path == "-" else path


def _add_items(args: argparse.Namespace) -> dict[str, Any] | None:
    """An add's items as its body sends them: a recording source's meetings or config in
    `config`, another kind's links and item objects; None, with the reason printed, for
    items the kind does not take."""
    kind = args.kind.strip().lower()
    if kind == "recording":
        return _recording_items(args)
    if args.participants_notified:
        print("--participants-notified: recording only", file=sys.stderr)
        return None
    if args.meeting_id or args.recording_links or args.config is not None:
        print(_MEETING_ID_ALONE, file=sys.stderr)
        return None
    excluded = getattr(args, "exclude_data_source", None)
    if not args.link and not args.item_json and not args.item and not excluded:
        print("give --link, --item or --item-json", file=sys.stderr)
        return None
    items = _all_items(args)
    if items is None:
        return None
    # A tracker source's data sets go into its items; another kind's include is the call's.
    items, include = _included(items, args.include) if kind == "linear" else (items, args.include)
    return {
        **({"items": items} if items else {}),
        **({"links": args.link} if args.link else {}),
        **({"include": include} if include else {}),
    }


def _recording_items(args: argparse.Namespace) -> dict[str, Any] | None:
    """A recording add's `config`: its meeting ids, or the `--config` file's object, with
    the statement `--participants-notified` makes; None with the reason printed."""
    if args.link or args.item_json or args.item or getattr(args, "exclude_data_source", None):
        print(_RECORDING_ITEMS, file=sys.stderr)
        return None
    if args.backfill_days is not None:
        print("recording: put backfill_days in the --config file", file=sys.stderr)
        return None
    if args.config is not None and args.meeting_id:
        print("give --meeting-id or --config, not both", file=sys.stderr)
        return None
    if args.config is not None:
        config = _json_file(args.config, "--config", dict, "not a JSON object")
        if config is None:
            return None
    elif args.meeting_id:
        config = {"provider": "zoom", "ids": args.meeting_id}
    else:
        print("give --meeting-id or --config", file=sys.stderr)
        return None
    if args.participants_notified:
        config = {**config, "participants_notified": True}
    return {"config": config}


def _reads_people(body: Mapping[str, Any]) -> bool:
    """Whether a recording add's config reads named people, which needs the notice: any
    scope but an id list."""
    config = body.get("config")
    return isinstance(config, dict) and str(config.get("scope") or "ids") != "ids"


def _add_body(args: argparse.Namespace) -> dict[str, Any] | None:
    """The body an add sends for the run's flags, or None with the reason printed."""
    fields = _add_items(args)
    if fields is None:
        return None
    credential = _credential_text(args)
    if credential is None:
        return None
    body: dict[str, Any] = {
        "name": args.name,
        "kind": args.kind,
        "credential": credential,
        "dry_run": args.dry_run,
        **fields,
    }
    if args.no_mining:
        body["mine_decisions"] = False
    # Off is the default, so it is never sent.
    if args.recording_links:
        body["recording_links"] = True
    if retention := _retention(args):
        body["retention"] = retention
    if rule_json := getattr(args, "rule_json", None):
        rules = _item_objects(rule_json, "--rule-json")
        if rules is None:
            return None
        body["rules"] = rules
    if getattr(args, "backfill_days", None) is not None:
        body["backfill_days"] = args.backfill_days
    if getattr(args, "members_notified", False):
        body["members_notified"] = True
    if args.kind_option:
        options = _kind_options(args.kind_option)
        if options is None:
            return None
        body["kind_options"] = options
    if private := _private_options(args):
        body["kind_options"] = {**body.get("kind_options", {}), **private}
    budget = _flag_rate(args)
    if _rate_refused(args, budget or {}):
        return None
    if budget is not None:
        body["rate_budget"] = budget
    if args.profile_file is not None:
        profile = _profile_object(args.profile_file)
        if profile is None:
            return None
        body["profile"] = profile
    return body | _tier_body(args)


def _cmd_add(args: argparse.Namespace) -> int:
    if not args.kind and args.config is None:
        print("give --kind", file=sys.stderr)
        return 2
    args.kind = args.kind or "recording"
    if args.config == "-" and args.credential_file == "-":
        print(_BOTH_STDIN, file=sys.stderr)
        return 2
    body = _add_body(args)
    if body is None:
        return 2
    kind = args.kind.strip().lower()
    notice_free = kind == "slack" and _notice_free(args, body)
    if notice_free:
        # Nothing is read before each channel's notice is confirmed: no attestation.
        body.pop("members_notified", None)
        if args.dry_run:
            return _notice_free_dry_run(args, body)
    elif kind == "slack" and (args.dry_run or "members_notified" not in body):
        return _notice_dry_run(args, body, confirm=_MEMBERS)
    elif kind == "recording" and _reads_people(body):
        if args.dry_run or body["config"].get("participants_notified") is not True:
            return _notice_dry_run(args, body, confirm=_PARTICIPANTS)
    code = _added(args, body)
    if code == 0 and notice_free:
        inspect = _again(args, "inspect", ["--name", args.name], notified=False)
        print(
            f"{_WAITS_FOR_NOTICE} Waiting channels appear after the first sync: {inspect}",
            file=sys.stderr,
        )
    if code or args.dry_run or not args.follow_store:
        return code
    return _follow_store_read(args)


def _added(args: argparse.Namespace, body: dict[str, Any]) -> int:
    """The add call: its answer, then on stderr the not-applied line for the fields it
    ignored, each with the command that sets it, and the update that sets a profile the
    server stored the source without. 1 for either, else the call's code."""
    after = {"retention": f"  {_retention_command(args)}"} if "retention" in body else {}
    if args.profile_file is not None:
        after["profile"] = f"  {_profile_command(args)}"
    # A dry run stores nothing, so its line asks for the add again after the upgrade.
    check = _AppliedCheck(body, after, stored=not args.dry_run)
    code = check.exit_code(
        _call(args, "knowledge.source.add", body, show=check, refused=_add_refusal, whole=True)
    )
    if code == 0 and check.stored and "profile" in after and check.answer.get("profile") is None:
        # A server that runs profiles answers one with every add it stored with one.
        print(_PROFILE_NOT_STORED, after["profile"], sep="\n", file=sys.stderr)
        return 1
    return code


# Printed after an add refused for a tier other than the deployment's.
_TIER_OVERRIDE_HINT = 'Add --tier-override-reason "<why>" (a namespace admin) to add it anyway.'


def _add_refusal(args: argparse.Namespace, line: str, detail: dict[str, Any]) -> list[str]:
    """A refused add: a config that reads named people sent without the statement prints
    the notice and the add command with `--participants-notified`; a tier other than the
    deployment's, sent without a reason, is followed by `_TIER_OVERRIDE_HINT`; a recording
    add refused for a config key an older build does not read is followed by
    `_OLDER_BUILD`. Any other refusal as `_profile_unserved` reads it."""
    from server.knowledge.domain.recording_scope import KEYS

    if detail.get("reason") == "notice_required":
        notice = str(detail.get("notice") or "")
        command = _again(args, "add", *_replayed_flags(args, {}), confirm=_PARTICIPANTS)
        return _notice_lines(notice, _TELL_PARTICIPANTS, command)
    if detail.get("reason") == "tier_mismatch":
        return [line, _TIER_OVERRIDE_HINT]
    newer = KEYS - {"provider", "ids"}
    if args.kind.strip().lower() == "recording" and any(f"'{k}'" in line for k in newer):
        return [line, _OLDER_BUILD]
    return _profile_unserved(args, line, detail)


# Slack items that read nothing until each channel's notice is confirmed, so an add that
# holds only these asks for no attestation.
_NOTICE_FREE_ITEMS = frozenset({"follow", "propose"})
_WAITS_FOR_NOTICE = "Nothing is read until each channel's notice is confirmed."


def _notice_free(args: argparse.Namespace, fields: dict[str, Any]) -> bool:
    """Whether a Slack add's items are all notice-free and it gives no link, which names a
    channel."""
    items = fields.get("items") or []
    return not args.link and bool(items) and all(i.get("type") in _NOTICE_FREE_ITEMS for i in items)


def _notice_free_dry_run(args: argparse.Namespace, body: dict[str, Any]) -> int:
    """A dry run of a notice-free Slack add: its answer, then the add command, with the
    window the answer names and no attestation, then the `inspect` command that lists the
    waiting channels once the source exists. It prints no notice: none is posted before a
    channel waits."""

    def show(out: dict[str, Any]) -> None:
        print(json.dumps(out, indent=2, sort_keys=True), flush=True)
        add = _again(args, "add", *_replayed_flags(args, out), notified=False)
        inspect = _again(args, "inspect", ["--name", args.name], notified=False)
        lines = [
            "Then add the source:",
            add,
            "After the add, nothing is read until each channel's notice is confirmed; waiting "
            f"channels appear after the first sync: {inspect}",
        ]
        print("\n".join(lines), file=sys.stderr)

    return _call(args, "knowledge.source.add", body, show=show, whole=True)


def _cmd_rotate(args: argparse.Namespace) -> int:
    credential = _credential_text(args)
    if credential is None:
        return 2
    body = {"name": args.name, "credential": credential}
    return _call(args, "knowledge.source.rotate", body)


# What a Slack add or update without `--members-notified` prints before the notice.
_TELL_MEMBERS = (
    "Tell each channel's members that Loom reads it (notice below), then run again with "
    "--members-notified."
)
# What an update that turned mining on prints before the notice, with channels waiting.
_TELL_MINING = (
    "Tell each channel's members that a model reads it to find decisions (notice below), "
    "then run the command after it."
)
# The status of a read channel waiting for a notice that names mining
# (`slack.MINING_PENDING_NOTICE`); not imported, so `loom` starts without the domain.
MINING_PENDING_NOTICE = "mining_pending_notice"
# What a recording add or update whose config reads named people prints before the notice
# without `--participants-notified`.
_TELL_PARTICIPANTS = (
    "Tell the people whose meetings this source reads that Loom copies them (notice "
    "below), then run again with --participants-notified."
)
_NO_NOTICE = "Loom could not build the notice. Check again."
# The flag that states a notice was given, by kind: a Slack source's channel members, a
# recording source's participants.
_MEMBERS = "--members-notified"
_PARTICIPANTS = "--participants-notified"
# The first lines a notice is printed under, by its flag: an add without the flag, and an
# asked dry run.
_TELL = {_MEMBERS: _TELL_MEMBERS, _PARTICIPANTS: _TELL_PARTICIPANTS}
_GIVE = {
    _MEMBERS: "Post this notice in each channel:",
    _PARTICIPANTS: "Give this notice to the people whose meetings this source reads:",
}
# The line an add prints after the not-applied line for a field it has a remedy for.
_REMEDY: Mapping[str, str] = {
    "recording_links": _LINKS_NOT_ADDED,
    "retention": _RETENTION_NOT_ADDED,
    "rules": _RULES_NOT_ADDED,
    "profile": _PROFILE_NOT_ADDED,
}


def _again(
    args: argparse.Namespace,
    verb: str,
    flags: list[str],
    answered: Sequence[str] = (),
    *,
    notified: bool = True,
    confirm: str = _MEMBERS,
) -> str:
    """The command that runs `verb` again, with `confirm` (the flag that states the notice
    was given) unless `notified` is False: the server, profile and org the run was given,
    the namespace, then `flags`, each value quoted, then `answered`, the words an answer
    gave, each escaped too. Never the token, and never a server `connect` resolved: one
    from the environment, a session or the config file can carry a credential nobody
    typed."""
    words = ["loom", "knowledge", "source", verb, *session_words(args)]
    tail = [*answered, confirm] if notified else list(answered)
    return typed_command([*words, "--namespace", args.namespace, *flags], tail)


def _item_flags(args: argparse.Namespace, prefix: str = "") -> list[str]:
    attr = prefix.replace("-", "_")
    flags: list[str] = []
    for link in getattr(args, f"{attr}link", None) or []:
        flags += [f"--{prefix}link", link]
    for item in getattr(args, f"{attr}item_json", None) or []:
        flags += [f"--{prefix}item-json", item]
    for item in getattr(args, f"{attr}item", None) or []:
        flags += [f"--{prefix}item", item]
    for value in [] if prefix else getattr(args, "exclude_data_source", None) or []:
        flags += ["--exclude-data-source", value]
    return flags


def _option_flags(args: argparse.Namespace) -> list[str]:
    """The run's `--kind-option` flags, for a command that runs it again."""
    return [word for value in args.kind_option for word in ("--kind-option", value)]


def _notice_lines(notice: str, first: str, command: str) -> list[str]:
    """`first`, the notice and the command that confirms it was posted; only that the
    notice could not be built when the answer has none, since nothing may be confirmed
    then."""
    if not notice:
        return [_NO_NOTICE]
    return [first, "", notice, "", command]


def _notice_dry_run(args: argparse.Namespace, body: dict[str, Any], *, confirm: str) -> int:
    """A dry run of an add that needs a notice, or such an add without `confirm`, the flag
    that states the notice was given: the dry run, then the notice and the command that
    adds the source with every flag the run was given and the window the notice
    describes. Exit 0 for an asked dry run, 2 for an add that wrote nothing, 1 when the
    notice was not built."""
    asked = bool(args.dry_run)
    notice = ""

    def show(out: dict[str, Any]) -> None:
        nonlocal notice
        if asked:
            print(json.dumps(out, indent=2, sort_keys=True))
        notice = str(out.get("notice") or "")
        first = _GIVE[confirm] if asked else _TELL[confirm]
        command = _again(args, "add", *_replayed_flags(args, out), confirm=confirm)
        lines = _notice_lines(notice, first, command)
        if asked and notice:
            lines[-1:] = ["Then add the source:", lines[-1]]
        print("\n".join(lines + _projection_lines(out)), file=sys.stderr)

    # An asked dry run prints the answer itself.
    code = _call(
        args,
        "knowledge.source.add",
        body | {"dry_run": True},
        show=show,
        refused=_add_refusal,
        whole=asked,
    )
    if code or not notice:
        return code or 1
    return 0 if asked else 2


def _replayed_flags(
    args: argparse.Namespace, out: Mapping[str, Any]
) -> tuple[list[str], list[str]]:
    """The flags of the add command a dry run prints, every one the body carries, so the
    source it adds is the one the dry run checked; and the window its answer names, as the
    answer's words. A config or profile read from standard input is printed as `<file>`:
    a replayed `-` would wait for input that is gone."""
    flags = ["--name", args.name, "--kind", args.kind, *_item_flags(args)]
    for meeting in args.meeting_id:
        flags += ["--meeting-id", meeting]
    if args.config is not None:
        flags += option("--config", _replayed_path(args.config))
    flags += [*_option_flags(args), *_private_flags(args)]
    flags += _credential_flags(args)
    for kind in args.include or []:
        flags += option("--include", kind)
    if args.no_mining:
        flags.append("--no-mining")
    if args.recording_links:
        flags.append("--recording-links")
    flags += _retention_flags(args) + ["--follow-store"] * bool(args.follow_store)
    for rule in args.rule_json:
        flags += option("--rule-json", rule)
    flags += _rate_flags(args) + _tier_flags(args)
    if args.profile_file is not None:
        flags += option("--profile-file", _replayed_path(args.profile_file))
    days = out.get("backfill_days")
    return flags, [] if days is None else option("--backfill-days", str(days))


def _rate_flags(args: argparse.Namespace) -> list[str]:
    """The run's declared rate flags, for a command that runs it again."""
    flags: list[str] = []
    if args.declared_rps is not None:
        flags += ["--declared-rps", repr(args.declared_rps)]
    if args.burst is not None:
        flags += ["--burst", repr(args.burst)]
    for method, rps in args.class_rps:
        flags += ["--class-rps", f"{method}={rps!r}"]
    return flags


def _asked(body: Mapping[str, Any]) -> list[str]:
    """The fields of an add or update body that carry what the run asked: not the source's
    name or the dry-run switch every add sends, and not an item list sent empty. A server
    that stops reading a field still names it in `ignored_args`, so a key every body
    carries would otherwise read as not applied. `mine_decisions: False` is a choice."""
    return [
        k for k, v in body.items() if k not in ("name", "dry_run") and v is not None and v != []
    ]


# The first sync's or backfill's clause in place of its days at a daily quota of 0.
_NO_QUOTA = (
    "and this namespace transcribes nothing until knowledge_stt_daily_audio_seconds is raised"
)
# Why a recording source's hours may be fewer: the meetings counted have no transcript file.
_MEETING_TRANSCRIPTS = (
    "These hours count meetings without a transcript file; one the store has a meeting "
    "transcript for is written from it and not transcribed (transcripts: all)."
)
# What an answer says of a source that transcribes when its projection could not be read.
_UNREAD = (
    "The audio and video this source transcribes could not be counted just now; a later "
    "dry run or check counts them."
)


def _projection_lines(out: Mapping[str, Any]) -> list[str]:
    """The transcription lines of an add dry run's or a check's answer `out`: its
    projection's (`_transcription_lines`), or the one line saying it could not be read
    (`transcription_unread`)."""
    if out.get("transcription_unread"):
        return [_UNREAD]
    return _transcription_lines(out.get("transcription"))


def _transcription_lines(t: object) -> list[str]:
    """What an add dry run's or a check's `transcription` projection says, the sentences
    the dashboard shows (`transcriptionLines`): the hours a window transcribes against the
    namespace's daily quota (for a Drive source that transcribes each file once, that it
    does), the first sync's (Drive) or backfill's (recording) hours, days and cost, and a
    warning when the quota does not cover a window; in place of them one warning when no
    transcriber, or no price, would take the media. "At least" in place of "about" for a
    floor (`cut`), "about" for an estimate (`estimated`), else "at most" for a recording
    source that keeps the store's own meeting transcripts (`meeting_transcripts`), with a
    line saying why. [] for none."""
    if not isinstance(t, dict):
        return []
    recording = t.get("backfill_days") is not None
    if t.get("route") == "none":
        item = "meeting without a transcript" if recording else "audio or video file"
        return [
            "No transcriber serves audio or video on this deployment, so nothing is "
            f"transcribed: each {item} is counted no_extractor. An operator enables one (the "
            "chart's transcriber.enabled, or audio and video routes in document_extractors_json)."
        ]
    if t.get("route") == "unpriced":
        return [
            "The remote transcriber has no price (knowledge_stt_price_per_minute_usd), so "
            "nothing is transcribed: each job ends stt_unpriced. A platform admin sets the price."
        ]
    if t.get("cut"):
        about = "at least"
    else:
        about = "at most" if t.get("meeting_transcripts") and not t.get("estimated") else "about"
    window = _days(t.get("window_days"))
    quota = f"this namespace transcribes up to {_hours(t.get('daily_quota_hours'))} a day."
    if t.get("audio_hours_per_window") is None:
        lines = [f"Each audio or video file is transcribed once, as it is new or changed; {quota}"]
    else:
        lines = [
            f"{about.capitalize()} {_hours(t.get('audio_hours_per_window'))} of audio to "
            f"transcribe every {window}{_cost(t.get('cost_usd_per_window'))}; {quota}"
        ]
    first = f"{about} {_hours(t.get('backfill_hours'))} of audio"
    if recording:
        first = f"First backfill: {first} over the last {_days(t.get('backfill_days'))}"
    else:
        first = f"First sync: {first}"
    cost = _cost(t.get("backfill_cost_usd"))
    if t.get("backfill_days_at_quota") is None:  # a quota of 0
        lines.append(f"{first}{cost}, {_NO_QUOTA}.")
    else:
        at_quota = _days(t.get("backfill_days_at_quota"))
        lines.append(f"{first}, about {at_quota} at the daily quota{cost}.")
    if t.get("meeting_transcripts"):
        lines.append(_MEETING_TRANSCRIPTS)
    if t.get("fits") is False:
        then = (
            "meetings wait longer and longer for a transcript."
            if recording
            else "copies expire before they are transcribed again."
        )
        lines.append(
            f"That is more than the daily quota transcribes in {window} "
            f"(knowledge_stt_daily_audio_seconds): {then}"
        )
    if t.get("route") == "unread":
        lines.append("The transcriber could not be read just now, so its cost is not known.")
    return lines


def _hours(raw: object) -> str:
    """Hours as the projection lines print them: one decimal, thousands separated."""
    return f"{raw if isinstance(raw, int | float) else 0:,.1f} h"


def _days(raw: object) -> str:
    """A count of days, thousands separated."""
    n = raw if isinstance(raw, int) else 0
    return f"{n:,} day" if n == 1 else f"{n:,} days"


def _cost(raw: object) -> str:
    """A cost clause, ", about $3.60"; '' for none."""
    return f", about ${raw:,.2f}" if isinstance(raw, int | float) else ""


class _AppliedCheck:
    """An answer's `show`: the answer as JSON, then on stderr one not-applied line for the
    fields the run asked (`_asked`) that the answer's `ignored_args` names (an older server
    answers without applying them). `stored`: the request was an add that made the source,
    which now stands without them, so the line says so, never asks for the add again, and
    each field's `_REMEDY` and line of `after` follow it. Then an add dry run's
    transcription projection (`_projection_lines`). `answer` keeps the answer."""

    def __init__(
        self, body: dict[str, Any], after: Mapping[str, str] | None = None, *, stored: bool = False
    ) -> None:
        self.body = body
        self.after = after or {}
        self.stored = stored
        self.missed: list[str] = []
        self.answer: dict[str, Any] = {}

    def __call__(self, out: dict[str, Any]) -> None:
        self.answer = out
        # Flushed: a script reads standard output whole before the line on standard error.
        print(json.dumps(out, indent=2, sort_keys=True), flush=True)
        self.missed = unapplied(out, _asked(self.body))
        for line in [*self._unapplied_lines(), *_projection_lines(out)]:
            print(line, file=sys.stderr)

    def _unapplied_lines(self) -> list[str]:
        if not self.missed:
            return []
        then = stored_without(self.missed, "the source") if self.stored else THEN_RETRY
        lines = [not_applied_line(self.missed, then)]
        if self.stored:
            for field in self.missed:
                lines += [line for line in (_REMEDY.get(field), self.after.get(field)) if line]
        return lines

    def exit_code(self, code: int) -> int:
        """1 for an answer that left a sent field unapplied, else `code`."""
        return 1 if code == 0 and self.missed else code


# What an answer's `copies` word says of a source's stored copies: a worker source's
# `kept`, `retiring`, `expiring` (worded with the answer's two times) or `none`, and
# `withheld_after_acl_bound` after the pause of a mirrored source Loom syncs itself
# (shared, connected or crawl).
_COPIES = {
    "kept": "Stored copies are kept.",
    "retiring": "Its stored copies will be removed.",
    "none": "Nothing is stored for this source.",
    "withheld_after_acl_bound": (
        "Its copies are withheld once its last listing is older than the permission bound."
    ),
}
_NOT_CHANGED = (
    "Not changed: the server that answered does not pause or refresh worker sources yet. Try again."
)


def _copies_sentence(out: dict[str, Any], *, paused: bool = False) -> str:
    """The sentence for an answer's `copies` word; `paused` after a pause. A word this
    command does not know is printed as sent, and an empty one prints nothing."""
    word = str(out.get("copies") or "")
    if word == "expiring":
        return (
            f"Its copies are withheld after {out.get('copies_withheld_at', '')} and deleted "
            f"on {out.get('copies_delete_at', '')} unless it is resumed and verified."
        )
    if word == "kept" and paused:
        return "Stored copies are kept and are not served while it is paused."
    return _COPIES.get(word, word)


def _control_refusal(args: argparse.Namespace, line: str, detail: dict[str, Any]) -> list[str]:
    """What a refused pause, resume or refresh prints: a paused source's refusal with the
    command that resumes it, and for a server that manages no worker source that
    nothing changed; any other refusal as it is."""
    code = detail.get("code")
    if code == "SOURCE_PAUSED":
        words = ["loom", "knowledge", "source", "update", *option("--name", args.name)]
        words += [*option("--namespace", args.namespace), "--resume"]
        return [line, f"Resume it: {printed_command(words, session_words(args))}"]
    if code == "SOURCE_WORKER_OWNED":
        return [_NOT_CHANGED]
    return [line]


def _show_sync_request(out: dict[str, Any], *, accepts: bool = False) -> None:
    """A recorded sync request: the source, whether the server runs the sync worker, and
    when the sync pass starts. `starts_after` is the earliest time the request worker
    starts the sync pass; an empty one, and an older server's answer without the field,
    is a request that waits for a pass. A deployment with sync off starts nothing,
    whatever time it answered. A worker source's answer also says what becomes of its stored copies;
    with `accepts`, a request that accepts a held retirement, it says what the accepted
    sync pass of an assigned source retires, and that a registration keeps its copies, in
    place of the sentence that the copies are kept."""
    enabled = out.get("enabled") is True
    if not enabled:
        starts = (
            "once sync is enabled on the server; the request is recorded and nothing runs "
            "until then"
        )
    elif out.get("starts_after"):
        starts = f"after {out['starts_after']}"
    else:
        # The answer does not say whether a worker subject syncs the source.
        starts = (
            "at the sync worker's next pass (an assigned source: at its worker subject's "
            "next claim)"
        )
    print(f"source: {out.get('name', '')}")
    print(f"sync enabled on the server: {'yes' if enabled else 'no'}")
    print(f"starts: {starts}")
    ignored = "accept_absent" in (out.get("ignored_args") or [])
    sentence = _copies_sentence(out)
    # `kept` is the answer of both worker sources and does not say which: an assigned
    # source, which holds a retirement, or a source worker's registration, which holds
    # none. A source the sync worker lists itself answers no word.
    if accepts and not ignored and out.get("copies") == "kept":
        sentence = (
            "An assigned source's next full sync pass retires every copy its listing no "
            "longer names; a source worker's registration keeps its copies."
        )
    if sentence:
        print(sentence)
    if ignored:
        # A server that does not read the field holds no retirement either.
        print(
            "The server that answered holds no retirement: --accept-absent was not read, "
            "and the request is a full sync.",
            file=sys.stderr,
        )


def _cmd_sync_now(args: argparse.Namespace) -> int:
    body = {"name": args.name, "full": args.full}
    if args.accept_absent:
        # Sent as a full request too: a server that does not read the field lists
        # every document all the same.
        body |= {"full": True, "accept_absent": True}
    return _call(
        args,
        "knowledge.source.sync_now",
        body,
        show=lambda out: _show_sync_request(out, accepts=args.accept_absent),
        refused=_control_refusal,
    )


def _rule_line(out: Mapping[str, Any]) -> str:
    """Who a previewed assignment's copies are read by. A policy other than
    `collection_wide` and `source_permission_checked` prints its code and reason as the
    server sent them."""
    rule = out.get("access_rule")
    rule = rule if isinstance(rule, dict) else {}
    policy, reason = str(rule.get("reader_policy") or ""), str(rule.get("reason") or "")
    if policy == "collection_wide":
        return "Read by: every reader of the namespace."
    if policy == "source_permission_checked":
        return "Read by: only the readers each copy's access list names, while the list is fresh."
    return f"Read by: {policy}{f' ({reason})' if reason else ''}."


def _switch_lines(out: Mapping[str, Any], namespace: str) -> list[str]:
    """What a previewed switch of a held source's access does, as of the preview: which
    way, the copies the source holds now, of a mirrored source's those whose list is past
    its bound, and for a widening the live grants whose holders then read them. None for
    an answer with no switch."""
    switch = out.get("switch")
    copies, stale = out.get("copies", 0), out.get("access_stale", 0)
    held = f"Copies now: {copies}" + (f", {stale} with a list past its bound." if stale else ".")
    if switch == "widen":
        return [
            f"This widens who reads the copies: every reader of {namespace} reads them once "
            "you confirm.",
            held,
            f"Live grants on the namespace: {out.get('readers', 0)}.",
        ]
    if switch == "narrow":
        return [
            f"This narrows who reads the copies: they stop being shown to every reader of "
            f"{namespace} at once, and each document is sent again with its list.",
            held,
        ]
    return []


def _assign_command(args: argparse.Namespace, preview_sha256: str) -> str:
    """The `assign` the run was, with every option it was given, confirmed with
    `preview_sha256`, on the run's server and profile."""
    words = ["loom", "knowledge", "source", "assign", *option("--namespace", args.namespace)]
    for flag, value in (
        ("--name", args.name),
        ("--worker-subject", args.worker_subject),
        ("--reader", args.reader),
        ("--ref", args.ref),
        ("--generation", str(args.generation)),
        ("--profile-digest", args.profile_digest),
        ("--selection", args.selection),
    ):
        words += option(flag, value)
    for item in args.item:
        words += option("--item", item)
    words += ["--changed-since"] * bool(args.changed_since) + ["--paused"] * bool(args.paused)
    for flag, given in (
        ("--max-documents", args.max_documents),
        ("--access", args.access),
        ("--permission-lag-bound-s", args.permission_lag_bound_s),
        ("--identity-kind", args.identity_kind),
        ("--owner-webhook", args.owner_webhook),
        ("--derived", args.derived),
    ):
        if given is not None:
            words += option(flag, str(given))
    if args.identity_stream is not None:
        words.append("--identity-stream" if args.identity_stream else "--no-identity-stream")
    if args.shape is not None:
        words += option("--shape", args.shape)
    for address in args.mailbox or []:
        words += option("--mailbox", address)
    for address, purpose, owner in args.attest_mailbox:
        words += ["--attest-mailbox", address, purpose, owner]
    for address in args.withdraw_attestation:
        words += option("--withdraw-attestation", address)
    if args.acknowledge_wide_credential is not None:
        ack = args.acknowledge_wide_credential
        words.append("--acknowledge-wide-credential" if ack else "--no-acknowledge-wide-credential")
    words += option("--preview-sha256", preview_sha256)
    return printed_command(words, session_words(args))


def _show_assign_preview(out: dict[str, Any], args: argparse.Namespace) -> None:
    """A previewed assignment in words: what it would do to the source, what a switch of
    its access does (`_switch_lines`), who reads the copies, whether a copy is stored,
    whether later matches are included and how many items it names; for a widening, the
    `preview_sha256` and the command that confirms it."""
    name, source_id = out.get("name", ""), out.get("source_id", "")
    if out.get("created") is True:
        print(f"Would create source {name}.")
    elif out.get("changed") is True:
        print(f"Would change source {name} (id {source_id}).")
    else:
        print(
            f"Source {name} (id {source_id}) is already as sent: the assignment would "
            "write nothing."
        )
    for line in _switch_lines(out, args.namespace):
        print(line)
    print(_rule_line(out))
    if most := out.get("permission_lag_bound_max_s"):
        print(
            f"A copy's list is trusted for {out.get('permission_lag_bound_default_s', 0)} s "
            f"unless set: between {out.get('permission_lag_bound_min_s', 0)} and {most} s "
            "on this server."
        )
    print("A copy is stored." if out.get("stores_copy") is True else "No copy is stored.")
    if out.get("includes_later_matches") is True:
        print("Later matches are included: the worker lists the container on each pass.")
    else:
        print("Later matches are not included: only the items named are read.")
    print(f"Items named: {out.get('item_count', 0)}.")
    for line in _mailbox_lines(out):
        print(line)
    if confirm := str(out.get("preview_sha256") or ""):
        print(f"preview_sha256: {confirm}")
        print(f"To confirm: {_assign_command(args, confirm)}")
    print("Nothing was written.")


def _widening_preview(args: argparse.Namespace, body: dict[str, Any]) -> int:
    """After a widening refused for want of its preview's hash: the preview of the same
    body as JSON on stdout, then on stderr what it widens, its counts, who then reads the
    copies and the command that confirms it. Nothing is written; 2, or the preview's own
    exit code when it is refused."""

    def show(out: dict[str, Any]) -> None:
        print(json.dumps(out, indent=2, sort_keys=True), flush=True)
        lines = [*_switch_lines(out, args.namespace), _rule_line(out)]
        if confirm := str(out.get("preview_sha256") or ""):
            lines.append(f"To confirm: {_assign_command(args, confirm)}")
        print("\n".join(lines), file=sys.stderr)

    code = _call(args, "knowledge.source.worker_assign_preview", body, show=show, whole=True)
    return code or 2


def _cmd_assign(args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        "name": args.name,
        "worker_subject": args.worker_subject,
        "reader": args.reader,
        "ref": args.ref,
        "generation": args.generation,
        "profile_digest": args.profile_digest,
        "selection": args.selection,
        "changed_since": args.changed_since,
        "items": [{"id": item} for item in args.item],
        "paused": args.paused,
    }
    if args.max_documents is not None:
        body["max_documents"] = args.max_documents
    # Sent only when given: a re-sent assignment keeps the source's access, bound and
    # identity options.
    for field in ("access", "permission_lag_bound_s", "identity_stream", "identity_kind"):
        if (value := getattr(args, field)) is not None:
            body[field] = value
    # Kept on the source's card: a run that leaves one out keeps the card's.
    if args.owner_webhook is not None:
        body["owner_webhook"] = args.owner_webhook
    if args.derived is not None:
        body["derived"] = args.derived == "true"
    body.update(_mail_body(args))
    if args.preview_sha256:
        body["preview_sha256"] = args.preview_sha256
    # A server that does not read `access` names it in `ignored_args`: the run exits 1, and
    # an assignment it stored is read by every reader of the namespace until a retry after
    # the upgrade switches it.
    after = {"access": _ACCESS_NOT_STORED} if args.access == "mirrored" else {}
    check = _AppliedCheck(body, after, stored=not args.dry_run)
    if not args.dry_run:
        # The preview writes nothing, so any admin sends it the person's fields.
        if (refused := _person_refusal(args, "loom knowledge source assign", body)) is not None:
            return refused
        reasons: list[str] = []
        code = _call(
            args,
            "knowledge.source.worker_assign",
            body,
            show=check,
            whole=True,
            refused=lambda _args, line, refusal: _widening_refused(line, refusal, reasons),
        )
        if reasons == ["preview_required"]:
            return _widening_preview(args, body)
        return 2 if reasons == ["preview_changed"] else check.exit_code(code)

    def show(out: dict[str, Any]) -> None:
        _show_assign_preview(out, args)
        check.missed = unapplied(out, _asked(body))

    code = _call(
        args,
        "knowledge.source.worker_assign_preview",
        body,
        show=show,
        unserved="This server cannot preview; nothing was written.",
    )
    return check.exit_code(code)


def _widening_refused(line: str, refusal: Mapping[str, Any], reasons: list[str]) -> list[str]:
    """What an assignment's refusal prints: nothing for a widening sent without its
    preview's hash, whose preview the command shows instead; `_PREVIEW_CHANGED` for one
    whose preview no longer holds; `line` for any other. The widening's reason is kept in
    `reasons`."""
    if refusal.get("code") == "PRECONDITION_FAILED":
        reason = str(refusal.get("reason") or "")
        if reason == "preview_required":
            reasons.append(reason)
            return []
        if reason == "preview_changed":
            reasons.append(reason)
            return [_PREVIEW_CHANGED]
    return _mailbox_refusal(line, refusal)


def _cmd_remove(args: argparse.Namespace) -> int:
    # The op compares `confirm` with the name and refuses a mismatch; the answer printed
    # carries `documents_pending` and, for a worker source, `copies`.
    body = {
        "name": args.name,
        "confirm": args.confirm,
        "delete_documents": args.delete_documents,
        **_asked_by(args),
    }
    return _call(args, "knowledge.source.remove", body, show=_show_removed, whole=True)


def _asked_by(args: argparse.Namespace) -> dict[str, str]:
    """The reason and requester given; the server's defaults for the rest."""
    given = {"reason": args.reason or "", "requester": args.requester}
    return {k: v for k, v in given.items() if v}


def _cmd_exclude(args: argparse.Namespace) -> int:
    # The answer printed carries `excluded`, the list's size, and `retired`, the
    # addresses of the copies the call retired.
    body = {"name": args.name, "remove" if args.remove else "add": args.id, **_asked_by(args)}
    return _call(args, "knowledge.source.exclude", body)


def _show_removed(out: dict[str, Any]) -> None:
    """A removal's answer as JSON on standard output, which a script parses, and what
    becomes of a worker source's stored copies on standard error."""
    print(json.dumps(out, indent=2, sort_keys=True))
    if sentence := _copies_sentence(out):
        print(sentence, file=sys.stderr)


# The dests of the declared rate's options of `update`, each None or [] when not given.
_RATE_OPTIONS = ("declared_rps", "burst", "class_rps", "no_rate_budget")
# The dests of the unfurl option's flags of `update`, each None or [] when not given, and
# the limit flags with the field each sets.
_UNFURL_OPTIONS = (
    "unfurl_host",
    "unfurl_per_item",
    "unfurl_timeout_s",
    "unfurl_max_chars",
    "unfurl_key_pattern",
    "no_unfurl_key_patterns",
    "no_unfurl",
)
_UNFURL_LIMITS = (
    ("unfurl_per_item", "per_item"),
    ("unfurl_timeout_s", "timeout_s"),
    ("unfurl_max_chars", "max_chars"),
)
# The limit flags' word for the deployment's limit: the update sends null.
_SETTING = "setting"
# The dests of every `update` flag that changes the source, each None or [] when not
# given (`--no-mining` gives False): `--pause`, `--resume` and the card options
# (`_CARD_OPTIONS`) are given without them, and the rate options beside `--pause` and
# `--resume` alone.
_UPDATE_CHANGES = (
    "link",
    "item",
    "item_json",
    "exclude_data_source",
    "remove_link",
    "remove_item",
    "remove_item_json",
    "include",
    "read_again",
    "backfill_days",
    "confirm_channel",
    "notice_sha256",
    "mining",
    "members_notified",
    "private_repositories_attested",
    "kind_option",
    "rolling_days",
    "config",
    "participants_notified",
    "recheck_after_s",
    "tier",
    "tier_override_reason",
    *_RATE_OPTIONS,
    *_UNFURL_OPTIONS,
)
# The dests of the card options of `update`, each None, [] or False when not given
# (`--acknowledge-wide-credential` None alone: `_card_given`).
_CARD_OPTIONS = (
    "description",
    "tag",
    "add_tag",
    "remove_tag",
    "clear_tags",
    "item_description",
    "item_tag",
    "authority",
    "example_json",
    "clear_examples",
    "archived_on",
    "preferred",
    "mailbox",
    "attest_mailbox",
    "withdraw_attestation",
    "acknowledge_wide_credential",
)


def _changes_asked(args: argparse.Namespace) -> bool:
    """Whether the run gives any flag of `_UPDATE_CHANGES`."""
    return any(getattr(args, dest) not in (None, []) for dest in _UPDATE_CHANGES)


def _pause(args: argparse.Namespace) -> int:
    """`update --pause` or `--resume`: the flag alone, and one line for the answer."""
    if _changes_asked(args):
        print("--pause and --resume are given alone, with no other change", file=sys.stderr)
        return 2

    def show(out: dict[str, Any]) -> None:
        did = "paused" if args.paused else "resumed"
        sentence = _copies_sentence(out, paused=args.paused)
        print(f"{out.get('name') or args.name}: {did}. {sentence}".rstrip())

    body = {"name": args.name, "paused": args.paused}
    return _call(args, "knowledge.source.update", body, show=show, refused=_control_refusal)


def _card_given(args: argparse.Namespace, dest: str) -> bool:
    """Whether the run gives card option `dest`; `--description ''` and
    `--no-acknowledge-wide-credential` count."""
    value = getattr(args, dest)
    if dest == "acknowledge_wide_credential":
        return value is not None
    return value not in (None, [], False)


def _card_asked(args: argparse.Namespace) -> bool:
    """Whether the run sets a card option."""
    return any(_card_given(args, dest) for dest in _CARD_OPTIONS)


def _pairs(values: list[str], flag: str) -> list[tuple[str, str]] | None:
    """Each `KEY=VALUE` of a flag, in order; None once it has printed a malformed one."""
    pairs = []
    for value in values:
        key, eq, text = value.partition("=")
        if not eq or not key:
            print(f"{flag} takes KEY=VALUE, such as channel:C123=...", file=sys.stderr)
            return None
        pairs.append((key, text))
    return pairs


def _inspected(args: argparse.Namespace) -> dict[str, Any] | None:
    """The source as `knowledge.source.inspect` answers it, or None once it has printed
    why the call failed."""
    out: dict[str, Any] = {}
    if _call(args, "knowledge.source.inspect", {"name": args.name}, show=out.update):
        return None
    return out


def _stored_card(args: argparse.Namespace) -> dict[str, Any] | None:
    """The source's card as `knowledge.source.inspect` answers it, or None once it has
    printed why there is none."""
    if (out := _inspected(args)) is None:
        return None
    card = out.get("card")
    if isinstance(card, dict):
        return card
    if "card" in out:  # null: the server keeps cards but could not read them (cards_unread)
        print("The source's card could not be read; try again.", file=sys.stderr)
    else:
        print("The server that answered keeps no source card.", file=sys.stderr)
    return None


def _card_misuse(args: argparse.Namespace) -> str:
    """Why the card options cannot be sent as given; '' when they can."""
    if _changes_asked(args) or args.paused is not None:
        return "card options go alone"
    merges = args.add_tag or args.remove_tag
    if args.tag is not None and merges:
        return "--tag replaces the list; use --add-tag and --remove-tag to change it"
    if args.clear_tags and (args.tag is not None or merges):
        return "--clear-tags goes without --tag, --add-tag and --remove-tag"
    if args.clear_examples and args.example_json:
        return "--clear-examples goes without --example-json"
    return ""


def _item_tags(pairs: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Each item's tags in flag order, without duplicates; `KEY=` alone gives []."""
    tags: dict[str, list[str]] = {}
    for key, tag in pairs:
        listed = tags.setdefault(key, [])
        if tag and tag not in listed:
            listed.append(tag)
    return tags


def _card_body(
    args: argparse.Namespace,
    texts: list[tuple[str, str]],
    tagged: list[tuple[str, str]],
    examples: list[dict[str, Any]],
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": args.name}
    if args.description is not None:
        body["description"] = args.description
    if args.tag is not None or args.clear_tags:
        body["tags"] = list(dict.fromkeys(args.tag or []))
    if texts:
        body["item_descriptions"] = dict(texts)
    if tagged:
        body["item_tags"] = _item_tags(tagged)
    if args.authority is not None:
        body["authority"] = args.authority
    if examples or args.clear_examples:
        body["examples"] = examples
    if args.archived_on is not None:
        body["archived_on"] = args.archived_on
    if args.preferred is not None:
        body["preferred_sources"] = list(dict.fromkeys(p for p in args.preferred if p))
    return body | _mail_body(args)


def _card_lines(body: Mapping[str, Any], out: Mapping[str, Any]) -> list[str]:
    """The card an update answered, for a person: its advice, the stored texts it hides,
    and the tags now stored after a tag option. Nothing from an answer without a card,
    which the not-applied line names."""
    card = out.get("card")
    if not isinstance(card, dict):
        return _mailbox_lines(out)
    lines = _mailbox_lines(out) + [
        f"advice: {f.get('field')}: {f.get('rule')}"
        if f.get("action") == "advise"
        else f"hidden: {f.get('field')}: {f.get('rule')} {f.get('detail')}"
        for f in card.get("card_lint") or []
    ]
    if "tags" in body:
        lines.append(f"tags now: {', '.join(card.get('tags') or []) or 'none'}")
    if "archived_on" in body or "preferred_sources" in body:
        lines += _lifecycle_lines([{"name": out.get("name") or body["name"], "card": card}])
        if "lifecycle" in card and not card["lifecycle"]:
            lines.append("archived: no")
    stored = card.get("item_tags") or {}
    for key in body.get("item_tags") or {}:
        lines.append(f"item tags now: {key}={','.join(stored.get(key) or []) or 'none'}")
    return lines


def _card_refusal(args: argparse.Namespace, line: str, detail: dict[str, Any]) -> list[str]:
    """A refused card: the message, then each refusing finding."""
    found = detail.get("findings") or []
    if not found:
        return _mailbox_refusal(line, detail)
    return [line, *(f"{f.get('field')}: {f.get('rule')} {f.get('detail')}" for f in found)]


def _card_update(args: argparse.Namespace) -> int:
    """The card options of `update`, sent alone. `--add-tag` and `--remove-tag` change the
    stored tags, read first through `knowledge.source.inspect`."""
    if why := _card_misuse(args):
        print(why, file=sys.stderr)
        return 2
    texts = _pairs(args.item_description, "--item-description")
    tagged = _pairs(args.item_tag, "--item-tag")
    examples = _item_objects(args.example_json, "--example-json")
    if texts is None or tagged is None or examples is None:
        return 2
    body = _card_body(args, texts, tagged, examples)
    if (refused := _person_refusal(args, "loom knowledge source update", body)) is not None:
        return refused
    if args.add_tag or args.remove_tag:
        stored = _stored_card(args)
        if stored is None:
            return 1
        dropped = set(args.remove_tag)
        kept = dict.fromkeys([*(stored.get("tags") or []), *args.add_tag])
        body["tags"] = [t for t in kept if t not in dropped]
    check = _AppliedCheck(body)

    def show(out: dict[str, Any]) -> None:
        check(out)
        for line in _card_lines(body, out):
            print(line, file=sys.stderr)

    code = _call(
        args, "knowledge.source.update", body, show=show, refused=_card_refusal, whole=True
    )
    return check.exit_code(code)


# Why an update sends no rate when inspect answers none: the rate is stored whole, so it
# would drop what the run does not name.
_RATE_UNREAD = (
    "knowledge.source.inspect answered no declared rate for this source, so none is sent: "
    "it shows one only to a namespace admin (on a connected source, its owner), a crawl "
    "source or a source a worker registered takes none, and an older server keeps none."
)


def _stored_rate(args: argparse.Namespace) -> dict[str, Any] | None:
    """The source's declared rate as `knowledge.source.inspect` answers it, in the form the
    server stores; None once it has printed why there is none to change."""
    if (out := _inspected(args)) is None:
        return None
    stored = out.get("rate_budget")
    if isinstance(stored, dict):
        return rate_budget.stored(stored)
    print(_RATE_UNREAD, file=sys.stderr)
    return None


def _merged_rate(args: argparse.Namespace, stored: Mapping[str, Any]) -> dict[str, Any]:
    """`stored` with the run's rate flags in place of what they name: each `--class-rps`
    replaces its own class and keeps the others."""
    flags = _flag_rate(args) or {}
    classes = {**stored.get("classes", {}), **flags.get("classes", {})}
    return rate_budget.stored({**stored, **flags, "classes": classes})


def _rate_update(args: argparse.Namespace) -> int:
    """The declared rate's options of `update`, sent alone or, for a source assigned to a
    worker, beside `--pause` or `--resume`. The server stores the rate whole, so the
    flags are merged into the stored one, read first through `knowledge.source.inspect`:
    an update changes only what it names, and `--no-rate-budget` clears it all."""
    others = [d for d in _UPDATE_CHANGES if d not in _RATE_OPTIONS]
    if any(getattr(args, d) not in (None, []) for d in others):
        print("rate options go alone, or beside --pause or --resume", file=sys.stderr)
        return 2
    budget: dict[str, Any] = {}
    if not args.no_rate_budget:
        if (stored := _stored_rate(args)) is None:
            return 1
        budget = _merged_rate(args, stored)
    if _rate_refused(args, budget):
        return 2
    body: dict[str, Any] = {"name": args.name, "rate_budget": budget}
    if args.paused is not None:
        body["paused"] = args.paused
    check = _AppliedCheck(body)
    return check.exit_code(_call(args, "knowledge.source.update", body, show=check, whole=True))


# Why an update sends no unfurl option when inspect answers one with no stored form: the
# option is stored whole, so it would drop what the run does not name.
_UNFURL_UNREAD = (
    "knowledge.source.inspect answered no stored unfurl option for this source, so none is "
    "sent: it shows one only to a namespace admin."
)


def _stored_unfurl(args: argparse.Namespace) -> dict[str, Any] | None:
    """The source's unfurl option as `knowledge.source.inspect` stores it (`unfurl.stored`),
    {} when it stores none or none this server can read; None once it has printed why the
    run cannot change it."""
    if (out := _inspected(args)) is None:
        return None
    view = out.get("unfurl")
    if not isinstance(view, dict) or view.get("readable") is False:
        return {}
    stored = view.get("stored")
    if isinstance(stored, dict):
        return stored
    print(_UNFURL_UNREAD, file=sys.stderr)
    return None


def _merged_unfurl(args: argparse.Namespace, stored: Mapping[str, Any]) -> dict[str, Any]:
    """`stored` with the run's unfurl flags in place of what they name: a list flag names
    the whole list, a limit flag its limit (`setting` sends null)."""
    option: dict[str, Any] = {
        "hosts": list(stored.get("hosts") or []),
        **{field: stored.get(field) for _, field in _UNFURL_LIMITS},
        "key_patterns": list(stored.get("key_patterns") or []),
    }
    if args.unfurl_host:
        option["hosts"] = list(args.unfurl_host)
    for dest, field in _UNFURL_LIMITS:
        if (value := getattr(args, dest)) is not None:
            option[field] = None if value == _SETTING else value
    if args.unfurl_key_pattern:
        option["key_patterns"] = list(args.unfurl_key_pattern)
    if args.no_unfurl_key_patterns:
        option["key_patterns"] = []
    return option


def _unfurl_update(args: argparse.Namespace) -> int:
    """`update`'s unfurl options, given alone. The server stores the option whole, so the
    flags are merged onto the stored one, read first through `knowledge.source.inspect`:
    an update changes only what it names, and `--no-unfurl` turns it off. A source with no
    option takes one only with its hosts (`--unfurl-host`)."""
    others = [d for d in _UPDATE_CHANGES if d not in _UNFURL_OPTIONS]
    if args.paused is not None or any(getattr(args, d) not in (None, []) for d in others):
        print("unfurl options go alone, with no other change", file=sys.stderr)
        return 2
    if args.no_unfurl:
        if any(getattr(args, d) not in (None, []) for d in _UNFURL_OPTIONS if d != "no_unfurl"):
            print("--no-unfurl goes without the other unfurl options", file=sys.stderr)
            return 2
        option: dict[str, Any] = {"hosts": []}
    else:
        if args.no_unfurl_key_patterns and args.unfurl_key_pattern:
            print("--no-unfurl-key-patterns goes without --unfurl-key-pattern", file=sys.stderr)
            return 2
        if (stored := _stored_unfurl(args)) is None:
            return 1
        option = _merged_unfurl(args, stored)
        if not option["hosts"]:
            print(
                "the source has no unfurl option to change: name its hosts with --unfurl-host",
                file=sys.stderr,
            )
            return 2
    body: dict[str, Any] = {"name": args.name, "unfurl": option}
    check = _AppliedCheck(body)
    return check.exit_code(_call(args, "knowledge.source.update", body, show=check, whole=True))


def _recheck_update(args: argparse.Namespace) -> int:
    """`update --recheck-after-s`: the flag alone, as the server takes it."""
    others = [d for d in _UPDATE_CHANGES if d != "recheck_after_s"]
    if args.paused is not None or any(getattr(args, d) not in (None, []) for d in others):
        print("--recheck-after-s is given alone, with no other change", file=sys.stderr)
        return 2
    body: dict[str, Any] = {"name": args.name, "recheck_after_s": args.recheck_after_s}
    check = _AppliedCheck(body)
    return check.exit_code(_call(args, "knowledge.source.update", body, show=check, whole=True))


def _tier_update(args: argparse.Namespace) -> int:
    """`update --tier` and `--tier-override-reason`: given alone, as the server takes
    them. An answer whose tier check is a mismatch prints the `TIER` line too: the
    source's sync stopped."""
    tiers = ("tier", "tier_override_reason")
    others = [d for d in _UPDATE_CHANGES if d not in tiers]
    if args.paused is not None or any(getattr(args, d) not in (None, []) for d in others):
        print("--tier and --tier-override-reason are given alone", file=sys.stderr)
        return 2
    body: dict[str, Any] = {"name": args.name, **_tier_body(args)}
    check = _AppliedCheck(body)

    def show(out: dict[str, Any]) -> None:
        check(out)
        tier = out.get("tier_check")
        if isinstance(tier, dict) and tier.get("state") == "mismatch":
            print(_tier_line(args, args.name, tier, session_words(args)), file=sys.stderr)

    return check.exit_code(_call(args, "knowledge.source.update", body, show=show, whole=True))


def _cmd_update(args: argparse.Namespace) -> int:
    if args.derivation is not None:
        return _derivation_update(args)
    if args.profile_file is not None or args.dry_run or args.apply or args.json:
        return _profile_update(args)
    if _card_asked(args):
        return _card_update(args)
    if args.tier is not None or args.tier_override_reason is not None:
        return _tier_update(args)
    if args.recheck_after_s is not None:
        return _recheck_update(args)
    if any(getattr(args, d) not in (None, []) for d in _UNFURL_OPTIONS):
        return _unfurl_update(args)
    if any(getattr(args, d) not in (None, []) for d in _RATE_OPTIONS):
        return _rate_update(args)
    if args.paused is not None:
        return _pause(args)
    # Each refusal stops the command, so only the first one is printed.
    added = _all_items(args)
    if added is None:
        return 2
    removed = _all_items(args, "remove-")
    if removed is None:
        return 2
    added, include = _included(added, args.include)
    body: dict[str, Any] = {
        "name": args.name,
        "add_items": added,
        "add_links": args.link,
        "remove_items": removed,
        "remove_links": args.remove_link,
    }
    if include:
        body["include"] = include
    if args.mining is not None:
        body["mine_decisions"] = args.mining
    if args.read_again:
        body["read_again"] = args.read_again
    if args.backfill_days is not None:
        body["backfill_days"] = args.backfill_days
    if args.confirm_channel:
        if len(args.confirm_channel) > CONFIRM_CHANNELS:
            print(
                f"--confirm-channel: at most {CONFIRM_CHANNELS} a run; confirm the rest in "
                "another run",
                file=sys.stderr,
            )
            return 2
        body["confirm_channels"] = args.confirm_channel
    if args.notice_sha256 is not None:
        body["expected_notice_sha256"] = args.notice_sha256
    if getattr(args, "members_notified", False):
        body["members_notified"] = True
    if args.kind_option:
        options = _kind_options(args.kind_option)
        if options is None:
            return 2
        body["kind_options"] = options
    if args.rolling_days is not None:
        # The server checks the bound: an update names no kind to check it by here.
        body["kind_options"] = {**body.get("kind_options", {}), "rolling_days": args.rolling_days}
    if args.config is not None or args.participants_notified:
        config = _update_config(args)
        if config is None:
            return 2
        body["config"] = config
    if args.private_repositories_attested:
        body["kind_options"] = {
            **body.get("kind_options", {}),
            "private_repositories_attested": True,
        }
    check = _AppliedCheck(body)

    def show(out: dict[str, Any]) -> None:
        check(out)
        for line in _mining_lines(args, out):
            print(line, file=sys.stderr)

    code = _call(
        args, "knowledge.source.update", body, show=show, refused=_update_refusal, whole=True
    )
    return check.exit_code(code)


def _channel_label(channel: Mapping[str, Any]) -> str:
    """`#name (id)` of an answer's channel, each on one line."""
    name, cid = (_one_line(str(channel.get(k) or "")) for k in ("name", "id"))
    return f"#{name} ({cid})"


def _mining_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """After an update that turned a Slack source's mining on while read channels wait for
    a notice that names it (the answer's `hint`): the hint, the first CONFIRM_CHANNELS of
    those channels and how many more, the notice and the command that confirms them,
    pinned to that notice; `inspect` prints the command for the rest. Nothing otherwise."""
    hint = str(out.get("hint") or "")
    channels = [c for c in out.get("channels") or () if isinstance(c, dict)]
    waiting = [c for c in channels if c.get("status") == MINING_PENDING_NOTICE]
    if not hint or not waiting:
        return []
    shown = waiting[:CONFIRM_CHANNELS]
    lines = [hint, *(_channel_label(c) for c in shown)]
    if len(waiting) > CONFIRM_CHANNELS:
        lines.append(f"and {len(waiting) - CONFIRM_CHANNELS} more: inspect prints their command")
    notice = str(out.get("notice") or "")
    ids = [str(c.get("id") or "") for c in shown]
    flags = ["--name", args.name, *_confirm_flags(args, ids, sha256_text(notice) if notice else "")]
    return lines + _notice_lines(notice, _TELL_MINING, _again(args, "update", flags))


def _update_config(args: argparse.Namespace) -> dict[str, Any] | None:
    """The `config` an update sends: the `--config` file's object, with the statement
    `--participants-notified` makes; None with the reason printed."""
    if args.config is None:
        print("--participants-notified goes with --config", file=sys.stderr)
        return None
    config = _json_file(args.config, "--config", dict, "not a JSON object")
    if config is None:
        return None
    return {**config, "participants_notified": True} if args.participants_notified else config


def _update_refusal(args: argparse.Namespace, line: str, detail: dict[str, Any]) -> list[str]:
    """A Slack update that names channels to add, read again or confirm, or widens the
    backfill window, without `--members-notified` is answered with the notice to post: it,
    and the command that confirms it, with the options the run was given; a confirmation's
    command pins the printed notice's SHA-256 unless the run pinned one, so a notice changed
    before the rerun is refused rather than confirmed unseen. A confirmation naming channels
    that no longer wait for their notice prints the command that confirms the others. Any
    other refusal as it is. A recording update whose config reads named people, sent
    without `--participants-notified`, is answered the same way with its notice."""
    reason = detail.get("reason")
    if reason == "notice_required":
        return _config_refusal(args, detail)
    if reason == "not_pending":
        named = {str(c.get("id")) for c in detail.get("channels") or () if isinstance(c, dict)}
        rest = [c for c in args.confirm_channel if c.strip().upper() not in named]
        if not rest:
            return [line]
        flags = ["--name", args.name, *_confirm_flags(args, rest)]
        return [line, "Confirm the others with:", _again(args, "update", flags)]
    if reason != "members_not_notified":
        return [line]
    notice = str(detail.get("notice") or "")
    flags = ["--name", args.name, *_item_flags(args), *_item_flags(args, "remove-")]
    for channel in args.read_again:
        flags += ["--read-again", channel]
    flags += _confirm_flags(args, args.confirm_channel, sha256_text(notice) if notice else "")
    if args.backfill_days is not None:
        flags += option("--backfill-days", str(args.backfill_days))
    if args.mining is not None:
        flags.append("--mining" if args.mining else "--no-mining")
    flags += _option_flags(args)
    return _notice_lines(notice, _TELL_MEMBERS, _again(args, "update", flags))


def _config_refusal(args: argparse.Namespace, detail: Mapping[str, Any]) -> list[str]:
    """A recording update refused for its missing notice: the notice, and the update
    command again with the run's options and `--participants-notified`."""
    flags = ["--name", args.name, *_item_flags(args), *_item_flags(args, "remove-")]
    for kind in args.include or []:
        flags += option("--include", kind)
    if args.mining is not None:
        flags.append("--mining" if args.mining else "--no-mining")
    flags += _option_flags(args)
    flags += option("--config", _replayed_path(args.config))
    command = _again(args, "update", flags, confirm=_PARTICIPANTS)
    return _notice_lines(str(detail.get("notice") or ""), _TELL_PARTICIPANTS, command)


def _confirm_flags(args: argparse.Namespace, channels: list[str], digest: str = "") -> list[str]:
    """`--confirm-channel` for each of `channels`, then `--notice-sha256`: the run's, else
    `digest`, else none; none at all without channels."""
    if not channels:
        return []
    flags = [word for c in channels for word in ("--confirm-channel", c)]
    pinned = args.notice_sha256 or digest
    return flags + (option("--notice-sha256", pinned) if pinned else [])


_PROFILE_KEYS = ("profile", "dry_run")


def _profile_object(path: str) -> dict[str, Any] | None:
    """`--profile-file`'s JSON object, or None with the reason printed."""
    found = _json_file(path, "--profile-file", dict, "expected a JSON object of profile keys")
    return dict(found) if found is not None else None


def _other_changes(args: argparse.Namespace) -> list[str]:
    """The update flags given that change a source's settings, card or pause: none goes
    with a profile change or a cancel or resume of its backfill."""
    other = [d for d in _UPDATE_CHANGES if getattr(args, d) not in (None, [])]
    other += [d for d in _CARD_OPTIONS if _card_given(args, d)]
    if args.paused is not None:
        other.append("pause" if args.paused else "resume")
    return other


def _profile_update(args: argparse.Namespace) -> int:
    """`update --profile-file`: a body of the name, the profile and, unless `--apply`,
    `dry_run`, so a writer previews what a namespace admin applies. Refused before any
    call (exit 2): `--dry-run`, `--apply` or `--json` without the file, and the file
    beside a flag that changes something else."""
    if args.profile_file is None:
        flag = "--dry-run" if args.dry_run else "--apply" if args.apply else "--json"
        print(f"{flag} goes with --profile-file", file=sys.stderr)
        return 2
    if other := _other_changes(args):
        print(
            "--profile-file is changed on its own: run it without "
            + ", ".join("--" + d.replace("_", "-") for d in other),
            file=sys.stderr,
        )
        return 2
    profile = _profile_object(args.profile_file)
    if profile is None:
        return 2
    body: dict[str, Any] = {"name": args.name, "profile": profile}
    if not args.apply:
        body["dry_run"] = True
    shown = _ProfileShown(body, as_json=args.json)
    code = _call(
        args, "knowledge.source.update", body, show=shown, refused=_profile_unserved, whole=True
    )
    return 1 if code == 0 and shown.missed else code


def _derivation_update(args: argparse.Namespace) -> int:
    """`update --derivation cancel|resume`: a body of the name and the action alone, and
    one line for the answer. Refused before any call (exit 2) beside any flag that
    changes something else; a server that does not read `derivation` names it in
    `ignored_args`, which prints the not-applied line (exit 1)."""
    other = _other_changes(args)
    if args.profile_file is not None:
        other.append("profile_file")
    other += [d for d in ("dry_run", "apply", "json") if getattr(args, d)]
    if other:
        print(
            "--derivation is given alone: run it without "
            + ", ".join("--" + d.replace("_", "-") for d in other),
            file=sys.stderr,
        )
        return 2
    body = {"name": args.name, "derivation": args.derivation}
    missed: list[str] = []

    def show(out: dict[str, Any]) -> None:
        missed.extend(unapplied(out, ["derivation"]))
        if missed:
            print(not_applied_line(missed, THEN_RETRY), file=sys.stderr)
            return
        found = out.get("derivation")
        name = _one_line(str(out.get("name") or args.name))
        line = _derivation_line(name, found) if isinstance(found, dict) else ""
        print(line or f"{name}: derivation current", flush=True)

    code = _call(args, "knowledge.source.update", body, show=show, whole=True)
    return 1 if code == 0 and missed else code


def _profile_unserved(args: argparse.Namespace, line: str, detail: dict[str, Any]) -> list[str]:
    """A 422 that refuses a profile key as unknown comes from a server that predates the
    key: said so, by the key's name. Any other refusal as it is."""
    for error in detail.get("errors") or ():
        loc = error.get("loc")
        if error.get("type") == "extra_forbidden" and isinstance(loc, list) and len(loc) == 2:
            if loc[0] == "profile":
                return [
                    f"this server does not run profile.{loc[1]} yet; try again after the upgrade"
                ]
    return [line]


def _link_line(sign: str, link: Mapping[str, Any]) -> str:
    return (
        f"    {sign} {link.get('relation')} {link.get('from')} -> {link.get('to')} "
        f"({link.get('authority')}, {link.get('asserter')})"
    )


def _counted(counts: Mapping[str, Any]) -> str:
    return ", ".join(f"{reason} {n}" for reason, n in sorted(counts.items()))


def _span(entry: Mapping[str, Any]) -> str:
    """A preview entry's characters in the stored text as `start-end`; `?-?` without."""
    span = entry.get("span")
    start, end = span if isinstance(span, list) and len(span) == 2 else ("?", "?")
    return f"{start}-{end}"


def _match_line(match: Mapping[str, Any]) -> str:
    """A reference extractor's match in a preview: the extractor, the span, the matched
    text on one line, the address it resolved to and its outcome."""
    text = json.dumps(str(match.get("text") or ""), ensure_ascii=False)
    return _one_line(
        f"    * {match.get('extractor')} {_span(match)} {text} -> "
        f"{match.get('address') or '-'} {match.get('outcome')}"
    )


def _key_line(key: Mapping[str, Any]) -> str:
    """One exact key a write under the previewed profile gives an item's chunks, and the
    characters of the stored text it was matched at."""
    return _one_line(f"    key {key.get('kind')}:{key.get('value')} {_span(key)}")


def _strip_line(strip: Mapping[str, Any]) -> str:
    """One passage a previewed strip rule removes from an item's stored text, as
    `start-end` characters of it."""
    return _one_line(
        f"    strip {strip.get('rule')} {strip.get('start')}-{strip.get('end')} "
        f"{strip.get('excerpt')!r}"
    )


def _block_line(block: Mapping[str, Any]) -> str:
    """One machine block a previewed block rule reads, with its author and whether it
    counts."""
    state = str(block.get("reason") or block.get("state"))
    if block.get("state") == "valid" and not block.get("trusted"):
        state = "untrusted"
    return _one_line(f"    block {block.get('block')} by {block.get('author') or '?'}: {state}")


def _facet_line(facet: Mapping[str, Any]) -> str:
    sign = {"added": "+", "removed": "-"}.get(str(facet.get("change")), " ")
    return _one_line(
        f"    {sign} facet {facet.get('field')}={facet.get('value')}  ({facet.get('rule_id')})"
    )


def _dropped_lines(dropped: Mapping[str, Any]) -> list[str]:
    """An item's drops in a preview: the link and extractor reasons on one line, then a
    line per facet rule and reason (`facet:<rule_id>:<reason>`)."""
    from server.knowledge.domain.facets import COUNT_PREFIX

    plain = {k: n for k, n in dropped.items() if not k.startswith(COUNT_PREFIX)}
    lines = [f"    dropped: {_counted(plain)}"] if plain else []
    for key, n in sorted(dropped.items()):
        if key.startswith(COUNT_PREFIX):
            rule, _, reason = key.removeprefix(COUNT_PREFIX).partition(":")
            lines.append(_one_line(f"    dropped {rule}: {reason} {n}"))
    return lines


def _preview_lines(preview: Mapping[str, Any]) -> list[str]:
    """A profile preview in words: how many items it read, the rule changes, the totals,
    then each listed item with its added (+), rewritten (~) and removed (-) links, its
    facet values (+ added, - removed, unchanged), what it dropped, its reference
    extractors' matches (*), the exact keys its chunks would get (key), the passages its
    strip rules remove (strip), its machine blocks (block) and whether only a fetch makes
    it whole, then the stored items the apply's backfill would re-derive, where the
    answer counts any."""
    sampled = int(preview.get("sampled") or 0)
    lines = [f"Previewed {sampled} item{'' if sampled == 1 else 's'}"]
    for key, changes in sorted((preview.get("rules") or {}).items()):
        for word in ("added", "removed", "changed"):
            if ids := changes.get(word):
                lines.append(f"  {key} {word}: {', '.join(ids)}")
    totals = preview.get("totals") or {}
    if totals:
        lines.append(f"  totals: {_counted(totals)}")
    for item in preview.get("items") or ():
        lines.append(f"  {item.get('source_uri')}: {int(item.get('unchanged') or 0)} unchanged")
        lines += [_link_line("+", link) for link in item.get("added") or ()]
        lines += [_link_line("~", link) for link in item.get("changed") or ()]
        lines += [_link_line("-", link) for link in item.get("removed") or ()]
        lines += [_facet_line(facet) for facet in item.get("facets") or ()]
        for word in ("refused", "invalid"):
            if counts := item.get(word):
                lines.append(f"    {word}: {_counted(counts)}")
        lines += _dropped_lines(item.get("dropped") or {})
        matches = item.get("matches") or ()
        lines += [_match_line(m) for m in matches]
        if (more := int(item.get("matches_total") or 0) - len(matches)) > 0:
            lines.append(f"    {more} more match{'' if more == 1 else 'es'}")
        keys = item.get("keys") or ()
        lines += [_key_line(k) for k in keys]
        if (more := int(item.get("keys_total") or 0) - len(keys)) > 0:
            lines.append(f"    {more} more key{'' if more == 1 else 's'}")
        lines += [_strip_line(strip) for strip in item.get("stripped") or ()]
        lines += [_block_line(block) for block in item.get("blocks") or ()]
        if item.get("refetch"):
            lines.append("    refetch: a changed strip rule left text only a fetch restores")
    if preview.get("truncated"):
        lines.append("  more items, links, facets, keys, strips or blocks than listed")
    backfill = preview.get("backfill")
    n = backfill.get("items") if isinstance(backfill, dict) else None
    # 0 when no class changes, and where the source's sync counts are not shown
    if isinstance(n, int) and not isinstance(n, bool) and n > 0:
        lines.append(f"backfill: {n:,} item{'' if n == 1 else 's'}")
    return lines


class _ProfileShown:
    """A profile update's `show`: the answer as JSON with `as_json`, else in words (the
    preview, or the applied version, digest and whether it changed), then, for a
    preview, `PROFILE_APPLY_HINT` on stderr. A profile or `dry_run` the answer's
    `ignored_args` names prints the not-applied line instead of the words and the hint."""

    def __init__(self, body: dict[str, Any], *, as_json: bool) -> None:
        self.body = body
        self.as_json = as_json
        self.missed: list[str] = []

    def __call__(self, out: dict[str, Any]) -> None:
        self.missed = unapplied(out, [k for k in _PROFILE_KEYS if k in self.body])
        if self.as_json:
            print(json.dumps(out, indent=2, sort_keys=True), flush=True)
        if self.missed:
            print(not_applied_line(self.missed, THEN_RETRY), file=sys.stderr)
            return
        if not self.as_json:
            if (preview := out.get("preview")) is not None:
                print("\n".join(_preview_lines(preview)), flush=True)
            elif (applied := out.get("profile")) is not None:
                changed = "true" if applied.get("changed") else "false"
                print(
                    f"profile: version {applied.get('profile_version')}, digest "
                    f"{applied.get('digest')}, changed {changed}",
                    flush=True,
                )
                if isinstance(derivation := out.get("derivation"), dict):
                    version = derivation.get("profile_version")
                    print(f"backfill: started for profile version {version}", flush=True)
        if self.body.get("dry_run"):
            print(PROFILE_APPLY_HINT, file=sys.stderr)


def _page_body(args: argparse.Namespace) -> dict[str, Any] | None:
    """A profile page's body, or None when `--after-json` is unreadable."""
    body: dict[str, Any] = {}
    if args.limit is not None:
        body["limit"] = args.limit
    if args.after_json is not None:
        after = _item_objects([args.after_json], "--after-json")
        if after is None:
            return None
        body["after"] = after[0]
    return body


def _cmd_worker_profiles(args: argparse.Namespace) -> int:
    body = _page_body(args)
    if body is None:
        return 2
    return _call(args, "knowledge.source.worker_profiles", body, has_status=True)


def _cmd_worker_accounts(args: argparse.Namespace) -> int:
    body = _page_body(args)
    if body is None:
        return 2
    return _call(args, "knowledge.source.worker_accounts", body, has_status=True)


def _cmd_worker_approve(args: argparse.Namespace) -> int:
    if args.revoke and args.team_access:
        # A revocation approves nothing, team access included.
        print("--team-access cannot go with --revoke", file=sys.stderr)
        return 2
    body = {
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "modes": [] if args.revoke else args.mode,
        "team_access": args.team_access,
        "expected_generation": args.expected_generation,
    }
    return _call(args, "knowledge.source.worker_approve", body, has_status=True)


def _cmd_worker_enroll(args: argparse.Namespace) -> int:
    body = {
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "connection_id": args.connection_id,
        "connection_generation": args.connection_generation,
    }
    return _call(args, "knowledge.source.worker_enroll", body, has_status=True)


def _one_line(text: str) -> str:
    """`text` with each control character and each Unicode line or paragraph separator a
    space, so it cannot break its line or move the cursor."""
    return "".join(
        " " if unicodedata.category(char) in ("Cc", "Zl", "Zp") else char for char in text
    )


def _show_resources(out: dict[str, Any]) -> None:
    """One page of an account's resources in words: on standard output a line a resource,
    its id, a tab and its title, each kept on its line (`_one_line`); then, on standard
    error, how to read on. `--json` prints an id exactly as sent."""
    if out.get("status") != "ok":
        return
    items = [item for item in out.get("items") or [] if isinstance(item, dict)]
    for item in items:
        print(f"{_one_line(str(item.get('id')))}\t{_one_line(str(item.get('title')))}")
    if not items:
        print("No resource matches.", file=sys.stderr)
    if out.get("next_cursor"):
        print(f"more: --cursor {shlex.quote(str(out['next_cursor']))}", file=sys.stderr)
    elif not out.get("complete"):
        print("This list may not be everything.", file=sys.stderr)


def _cmd_worker_resources(args: argparse.Namespace) -> int:
    body = {
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "connection_id": args.connection_id,
        **({} if args.query is None else {"query": args.query}),
        **({} if args.cursor is None else {"cursor": args.cursor}),
    }
    show = None if args.json else _show_resources
    return _call(args, "knowledge.source.worker_resources", body, has_status=True, show=show)


def _show_capabilities(out: dict[str, Any]) -> None:
    """What a server supports in words: on standard output a line a key, in the order of
    the worker's capability words, the key and its word, each kept on its line
    (`_one_line`). A status other than `ok` prints none."""
    from server.knowledge.domain.source_contract import WORKER_WORDS

    if out.get("status") != "ok":
        return
    for key in WORKER_WORDS:
        print(f"{key}: {_one_line(str(out.get(key)))}")


def _cmd_worker_capabilities(args: argparse.Namespace) -> int:
    body = {
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "connection_id": args.connection_id,
    }
    show = None if args.json else _show_capabilities
    return _call(args, "knowledge.source.worker_capabilities", body, has_status=True, show=show)


def _cmd_worker_link(args: argparse.Namespace) -> int:
    body = {"name": args.name, "connection_id": args.connection_id}
    return _call(args, "knowledge.source.worker_link", body, has_status=True)


def _cmd_worker_unlink(args: argparse.Namespace) -> int:
    body = {"name": args.name, **({} if args.reader is None else {"reader": args.reader})}
    return _call(args, "knowledge.source.worker_unlink", body, has_status=True)


# What each `credential` word of a disconnect means for the person who asked.
_DISCONNECTED = {
    "none": "You have no account on this profile here; nothing changed.",
    "deleted": "Disconnected. The stored token was deleted.",
    "kept": "Disconnected. The credential stays with your operator: ask them to delete it.",
    "pending": (
        "Loom has stopped reading. The worker has not confirmed the deletion yet:"
        " run the command again."
    ),
}
_COPIES_KEPT = (
    "Sources that read through this account have stopped; their stored copies are kept,"
    " are not served, and are removed when the source is retired."
)


def _cmd_worker_disconnect(args: argparse.Namespace) -> int:
    body = {"worker_id": args.worker_id, "profile_digest": args.profile_digest}
    answered: dict[str, Any] = {}

    def show(out: dict[str, Any]) -> None:
        answered.update(out)
        # A status other than `ok` is printed by `_call`, as for the other worker commands.
        if out.get("status") != "ok":
            return
        print(_DISCONNECTED.get(str(out.get("credential")), json.dumps(out, sort_keys=True)))
        if out.get("copies") == "kept":
            print(_COPIES_KEPT)

    code = _call(args, "knowledge.source.worker_disconnect", body, has_status=True, show=show)
    # The worker's half is not done: a script must not read that as success.
    return 1 if code == 0 and answered.get("credential") == "pending" else code


def _show_connect(args: argparse.Namespace, out: dict[str, Any]) -> None:
    """One line on standard output for each profile of the page a person authorizes: the
    worker id, the profile digest, `connected` or `not connected`, and where to connect,
    a relative address joined to the server URL as a line shows it (`server_shown`), each
    kept on its line (`_one_line`); then, on standard error, how to read on. A server URL
    that cannot be shown leaves the relative address as answered."""
    if out.get("status") != "ok":
        return
    profiles = [
        profile
        for profile in out.get("profiles") or []
        if isinstance(profile, dict) and profile.get("authorization") == "person"
    ]
    for profile in profiles:
        fields = (
            profile.get("worker_id"),
            profile.get("profile_digest"),
            "connected" if profile.get("account_linked") is True else "not connected",
            urljoin(
                server_shown(args.server_url).rstrip("/") + "/",
                str(profile.get("connect_url") or ""),
            ),
        )
        print("\t".join(_one_line(str(field)) for field in fields))
    if not profiles:
        print("No profile on this page lets a person connect their own account.", file=sys.stderr)
    if out.get("next_page"):
        print(f"more: --after-json {shlex.quote(json.dumps(out['next_page']))}", file=sys.stderr)


def _cmd_worker_connect(args: argparse.Namespace) -> int:
    """Reads the accounts list and calls nothing else: a connection is started in the
    browser that will finish it, which holds the cookie the start sets."""
    body = _page_body(args)
    if body is None:
        return 2
    op = "knowledge.source.worker_accounts"
    return _call(args, op, body, has_status=True, show=lambda out: _show_connect(args, out))


def _worker_source_body(args: argparse.Namespace) -> dict[str, Any] | None:
    """The fields preview and register share, or None when the selection is unreadable."""
    if args.resource:
        selection = [{"type": "resource", "id": resource} for resource in args.resource]
    else:
        selection = _json_file(args.selection_file, "--selection-file", list, "not a JSON list")
    if selection is None:
        return None
    return {
        "name": args.name,
        "worker_id": args.worker_id,
        "profile_digest": args.profile_digest,
        "connection_id": args.connection_id,
        "mode": args.mode,
        "team_access": args.team_access,
        "selection": selection,
        **({} if args.interval_seconds is None else {"interval_seconds": args.interval_seconds}),
        **({} if args.replaces is None else {"replaces": args.replaces}),
    }


# What a refused replacement adds to its status line, by status.
_REPLACEMENT_REFUSED = {
    "denied": "Only the selection changes: the worker, profile, connection, mode, interval "
    "and team access must be the source's own.",
    # A server that does not know `replaces` checks the name as for a new source.
    "name_taken": "The server that answered does not replace selections yet. Try again.",
}


def _replacement_lines(out: dict[str, Any]) -> list[str]:
    """What a replacement's answer says beside its JSON: a preview's counts and whether
    the members link again, a registration's sentence for its `copies` word, or why a
    refused one was refused."""
    status = out.get("status")
    if status != "ok":
        return [line] if (line := _REPLACEMENT_REFUSED.get(str(status))) else []
    lines = []
    if out.get("adds") is not None:
        lines.append(
            f"Adds {out.get('adds')}, removes {out.get('removes')}, keeps {out.get('keeps')}; "
            f"{out.get('retiring')} stored copies will be removed."
        )
    if out.get("team_links_end"):
        lines.append("Members who linked this source must link it again.")
    if out.get("copies") == "retiring":
        # The word's own sentence speaks of every copy; a replacement removes some.
        lines.append(f"{out.get('retiring')} stored copies will be removed; the rest are kept.")
    elif out.get("copies"):
        lines.append(_copies_sentence(out))
    return lines


def _save_path(value: str) -> Path | None:
    """Where `--save` writes, or None with the reason printed: standard output, a path
    that exists or a directory that does not. A saved preview is never replaced: its
    evidence expires, and a newer file under the same name would hide which preview a
    registration used."""
    path = Path(value)
    if value == "-":
        why = "names a file, not standard output"
    elif path.exists() or path.is_symlink():
        why = f"{value} exists and is not replaced; name a new file"
    elif not path.parent.is_dir():
        why = f"the directory of {value} does not exist"
    else:
        return path
    print(f"--save: {why}", file=sys.stderr)
    return None


def _saved_summary(out: dict[str, Any], path: Path) -> list[str]:
    """A saved preview in words. The fingerprint and the evidence stay in the file."""
    expires = out.get("expires_at")
    if isinstance(expires, int):
        expires = datetime.fromtimestamp(expires, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    stores = out.get("stores_copy")
    return [
        f"status: {out.get('status')}",
        f"selected: {out.get('selected')}",
        f"reader_policy: {out.get('reader_policy')}",
        f"stores_copy: {'yes' if stores is True else 'no' if stores is False else stores}",
        f"disclosure: {out.get('disclosure')}",
        f"expires_at: {expires}",
        f"saved: {path}",
    ]


def _call_worker_source(
    args: argparse.Namespace,
    op: str,
    body: dict[str, Any],
    timeout: float | None = None,
    save: Path | None = None,
) -> int:
    """Call a preview or a registration and print its answer as JSON on stdout. With
    `save`, an `ok` preview is written to that new file, which `worker-register
    --preview-file` reads, and stdout gets a summary; any other status is printed and
    nothing is written. A replacement's sentences go to stderr, after the status line of
    a refusal."""
    answered: dict[str, Any] = {}
    unsaved: list[str] = []

    def show(out: dict[str, Any]) -> None:
        answered.update(out)
        text = json.dumps(out, indent=2, sort_keys=True)
        if save is None:
            print(text)
        elif out.get("status") != "ok":
            print(f"status: {out.get('status')}")
        else:
            try:
                create_private(save, text + "\n")
            except OSError as e:
                # A file that appeared since the check is kept as it is; a write that
                # failed left none.
                unsaved.append(e.strerror or "not written")
                return
            print("\n".join(_saved_summary(out, save)))

    # Without `save` standard output is the answer itself.
    code = _call(args, op, body, timeout=timeout, has_status=True, show=show, whole=save is None)
    if unsaved:
        print(f"--save: {save} was not written ({unsaved[0]})", file=sys.stderr)
        code = 1
    if args.replaces is not None:
        for line in _replacement_lines(answered):
            print(line, file=sys.stderr)
    return code


def _cmd_worker_preview(args: argparse.Namespace) -> int:
    save = None
    if args.save is not None:
        save = _save_path(args.save)
        if save is None:
            return 2
    body = _worker_source_body(args)
    if body is None:
        return 2
    op = "knowledge.source.worker_preview"
    return _call_worker_source(args, op, body, timeout=PREVIEW_TIMEOUT_S, save=save)


def _cmd_worker_register(args: argparse.Namespace) -> int:
    if args.selection_file == "-" and args.preview_file == "-":
        print("--selection-file and --preview-file cannot both read stdin", file=sys.stderr)
        return 2
    body = _worker_source_body(args)
    if body is None:
        return 2
    wrong = "not an ok worker-preview answer"
    preview = _json_file(args.preview_file, "--preview-file", dict, wrong)
    if preview is None:
        return 2
    if preview.get("status") != "ok":
        print(f"--preview-file: {wrong}", file=sys.stderr)
        return 2
    body["fingerprint"] = preview.get("fingerprint")
    body["evidence"] = preview.get("evidence")
    return _call_worker_source(args, "knowledge.source.worker_register", body)


def _show_live(out: dict[str, Any]) -> None:
    """A live read in words: its status, and for a document its title, its link when
    the worker gave one, an empty line and the text."""
    print(f"status: {out.get('status')}")
    document = out.get("document")
    if out.get("status") != "ok" or not isinstance(document, dict):
        return
    print(f"title: {document.get('title', '')}")
    if document.get("source_link"):
        print(f"link: {document['source_link']}")
    print()
    print(document.get("text", ""))


def _cmd_live(args: argparse.Namespace) -> int:
    body = {"name": args.name, "resource_id": args.resource}
    show = None if args.json else _show_live
    return _call(args, "knowledge.source.live", body, has_status=True, show=show)


# not a setting: the most entries `live_sources` of `knowledge.search` takes.
_MAX_LIVE_SOURCES = 3
# An outcome's status and reason in words; a word not listed is printed as sent.
_LIVE_STATUS = {"cut_off": "cut off", "rate_limited": "rate limited", "not_found": "not found"}
_LIVE_REASON = {
    ("skipped", "kind"): "not a connected source with its own search",
    ("skipped", "owner"): "another person's connected source",
    ("skipped", "inactive"): "not active",
    ("skipped", "limit"): "over the number of sources one search asks",
    ("cut_off", "hits"): "the hit budget was spent before it",
    ("cut_off", "time"): "the search ran out of time",
}
_NOT_SERVED = "This deployment or this token serves no live search."
_NO_LIVE_SECTION = "This server does not search live sources by name."


def _live_selection(args: argparse.Namespace) -> list[dict[str, str]] | None:
    """The sources `--source` names, in order, each `{namespace, name}`: a value is split
    at its last `/` and a bare name is a source of `--namespace`. None, with the reason
    printed, for more than three, an empty part or one source named twice."""
    if len(args.source) > _MAX_LIVE_SOURCES:
        print(f"--source: at most {_MAX_LIVE_SOURCES} sources", file=sys.stderr)
        return None
    chosen: list[dict[str, str]] = []
    for value in args.source:
        namespace, slash, name = value.rpartition("/")
        ref = {"namespace": namespace if slash else args.namespace, "name": name}
        if not ref["namespace"] or not name:
            print(f"--source: not [<namespace>/]<name>: {value[:80]}", file=sys.stderr)
            return None
        if ref in chosen:
            print(f"--source: {ref['namespace']}/{name} is named twice", file=sys.stderr)
            return None
        chosen.append(ref)
    return chosen


def _source_name(ref: Any) -> str:
    """`<namespace>/<name>` of a hit's source or an outcome, on one line."""
    named = ref if isinstance(ref, dict) else {}
    return sanitize_display_title(f"{named.get('namespace', '')}/{named.get('name', '')}")


def _outcome_line(outcome: dict[str, Any]) -> str:
    """One source's outcome: its status in words, the hits the server counted and its
    reason in words. `not_found` says nothing else."""
    status = str(outcome.get("status") or "")
    line = f"{_source_name(outcome)}: {_LIVE_STATUS.get(status, sanitize_display_title(status))}"
    if status == "not_found":
        return line
    hits = outcome.get("hits", 0)
    line = f"{line}, {hits} hit{'' if hits == 1 else 's'}"
    reason = str(outcome.get("reason") or "")
    why = _LIVE_REASON.get((status, reason), sanitize_display_title(reason))
    return f"{line} ({why})" if why else line


def _show_live_search(live: dict[str, Any]) -> None:
    """A `live` section in words: each hit on one line with its excerpt under it, one
    line per named source, and why no source was searched. Text a source sent is kept on
    its line with its control characters escaped."""
    for hit in live.get("results") or []:
        title = sanitize_display_title(str(hit.get("title") or "")) or "(no title)"
        url = sanitize_display_title(str(hit.get("url") or ""))
        print(f"{title} ({_source_name(hit.get('source'))}) {url}")
        if hit.get("content"):
            print(f"  {sanitize_display_title(str(hit['content']))}")
    for outcome in live.get("sources") or []:
        print(_outcome_line(outcome))
    reason = str(live.get("reason") or "")
    # `not_declared` is said by the command, with or without `--json`.
    if reason and reason != "not_declared":
        print(_NOT_SERVED if reason == "not_served" else sanitize_display_title(reason))


def _cmd_search(args: argparse.Namespace) -> int:
    selection = _live_selection(args)
    if selection is None:
        return 2
    body: dict[str, Any] = {
        "query": args.query,
        "top_k": args.top_k,
        "namespace_scope": "this",
        "live_sources": selection,
    }
    # Each selection's namespace is one the request reads.
    others = dict.fromkeys(r["namespace"] for r in selection if r["namespace"] != args.namespace)
    if others:
        body["namespaces"] = list(others)
    unanswered: list[bool] = []

    def show(out: dict[str, Any]) -> None:
        live = out.get("live")
        if not isinstance(live, dict):
            # The server ignored the selection: said, never shown as a search with no hit.
            unanswered.append(True)
            print(_NO_LIVE_SECTION, file=sys.stderr)
        elif args.json:
            print(json.dumps(live, indent=2, sort_keys=True))
        else:
            _show_live_search(live)
        if isinstance(live, dict) and live.get("reason") == "not_declared" and not declares():
            print(UNDECLARED_HINT, file=sys.stderr)

    code = _call(args, "knowledge.search", body, show=show)
    return 1 if unanswered else code


__all__ = ["register_knowledge_source_cli"]
