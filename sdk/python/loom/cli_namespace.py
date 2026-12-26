"""`loom namespace`: the namespaces you reach, a namespace's settings, its tune drafts,
taking a namespace up, joining one, and the join requests that wait for you.

  loom namespace list
  loom namespace show support
  loom namespace set support retention_days=30 visibility=public --apply
  loom namespace tune support --out drafts.json
  loom namespace tune support --from drafts.json --only 1 --apply
  loom namespace take-up support
  loom namespace join support --role writer
  loom namespace requests
  loom namespace approve support bob@example.com
  loom namespace deny support bob@example.com

`list` prints one line for each namespace you reach: your role on it, its kind and
whether it is in your sessions. A join request that waits for an admin is printed as
`<role> requested, waiting`, not as a role you hold. `list --all` prints every namespace
of the org, for an org admin.

`show` prints the settings a namespace's row holds, one line a field, each value as the
token that sets it: the owner, the tags, the visibility, the retention, the review rule,
the memory protection rule, the automatic clean-up, the curator's mode, the reminder
inbox, the proposal rule, the user-correction switch, the link-suggestion switch and the
coverage sweep first, then every other field the server answers.

`set` changes settings of a registered namespace, written as `name=value` tokens. It
reads the row and changes only the settings that differ. A dry run writes nothing.
`--apply` sends a person's change (`protected_prefixes`, `document_review`, `memory_protection`,
`writer_proposals` or `classification`) only once the person at the terminal agrees.

`tune` reads the drafts of changes to the namespace's guide, categories and other
settings, and writes nothing. `--out FILE` keeps them with the values they were read
with. `--from FILE` prints the drafts you choose, and with `--apply` sends the ids of
the guide and category drafts, never a text, so the server applies only a draft it still
proposes, and registers each ontology draft `--only` names, or with `--reject` rejects
it.

`take-up` records your visit to a namespace, which puts a namespace you hold a grant on
in your sessions.

`join` gives you a role on a namespace, viewer unless `--role` names another, or asks its
admins for it.

`requests` lists the join requests of the org that you may decide, and `approve` and
`deny` decide one, named by its namespace and the subject who asked.

Every action takes `--json`, which prints what the server answered, or for a dry run of
`set` and of `tune --from` the bodies `--apply` would send, and `--org`, `--server` and
`--profile`; `loom namespace <action> --help` describes each action.

Exit codes: 0 when the row, a dry run, a listing or the drafts were printed, a change
was applied or had nothing to change, every chosen draft is `applied`, `noop` or
registered, the visit was recorded, a join was answered, a request that waits included,
or a request was decided; 1 when the namespace has no row, the server refused the call
or did not apply a changed field, the person at the terminal said no, a chosen draft is
`refused`, `not_proposed`, `not_applicable` or `failed` or its register was refused, or
no request of the subject waits; 2 for a usage error, before any request, or a person's
change with no terminal.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import math
import os
import re
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loom import cli_output
from loom._person_only import person_only_reason, require_terminal
from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_curator import _line, _plural, _session, _session_options
from loom.cli_fields import forms, token
from loom.cli_memory import _write_owner_only
from loom.cli_output import notes
from loom.cli_proposals import _age
from loom.cli_skill import _shown
from loom.cli_suites import _ask
from loom.errors import LoomError, NotAppliedError
from loom.token import TokenClaims, role_on, role_satisfies

OP = "namespace.list_mine"
# Every namespace of the org, for an org admin (`list --all`).
ALL_OP = "namespace.list"
# The rows one `namespace.list` page holds at most.
ALL_PAGE = 2000
GET_OP = "namespace.get"
REGISTER_OP = "namespace.register"
TUNE_OP = "namespace.tune"
TUNE_APPLY_OP = "namespace.tune_apply"
# The write of an ontology draft, accepted or tombstoned: one call a draft.
REGISTER_ONTOLOGY_OP = "namespace.register_ontology"
MARK_SEEN_OP = "namespace.mark_seen"
JOIN_OP = "namespace.join"
# The join requests the caller may decide, org-wide, and the op that decides one.
PENDING_OP = "grants.pending_for_me"
DECIDE_OP = "grants.approve"
# The requests one `grants.pending_for_me` call asks for, its default: a full page is
# printed as "at least" that many.
REQUESTS_PAGE = 500
# The settings `show` prints first, in this order.
POLICY_FIELDS = (
    "owner_email",
    "tags",
    "visibility",
    "retention_days",
    "review_policy",
    "memory_protection",
    "writer_proposals",
    "clean_up_auto",
    "curator_mode",
    "reminder_inbox",
    "proposal_policy",
    "user_corrections",
    "link_suggestions",
    "coverage_sweep",
)
# The fields of `namespace.register` that `set` takes no token for: the org is `--org`,
# the namespace is the first argument, and the op merges `tag_registry` entry by entry.
# The command takes the expected owner from the row it read.
NOT_SET = ("org", "namespace", "tag_registry", "expected_owner_email")
# The fields whose change `namespace.register` previews: a run without --apply sends their
# dry run alone, and --apply sends them with the preview_sha256 that dry run printed.
OPT_OUT_FIELDS = ("attribution_opt_out_add", "attribution_opt_out_remove")
LABEL_PREVIEWED = ("default_label", "working_for")
PREVIEWED_FIELDS = (*OPT_OUT_FIELDS, *LABEL_PREVIEWED)
# The label settings `namespace.get` serves in `label_settings`, and what each holds there
# while it holds its default (`label_settings` is null then).
LABEL_DEFAULTS: dict[str, Any] = {
    "default_label": [],
    "working_for": [],
    "declassify_role": "admin",
    "label_person_writes": False,
    "declassify_review": False,
}
# The note `namespace.get` names in `degraded` when it could not read the label settings:
# its `label_settings` null then says nothing of what is stored.
LABELS_UNREAD = "namespace.get: label_settings_unread"
# The tokens that confirm a previewed change: sent as given, never compared with the row.
CONFIRM_FIELDS = ("preview_sha256", "dry_run")
_NEEDS_PREVIEW = (
    "an attribution_opt_out_add, attribution_opt_out_remove, default_label or working_for "
    "change needs the preview_sha256 its dry run prints: run the command without --apply first"
)
_CONFIRMS_NOTHING = (
    "preview_sha256 and dry_run confirm an attribution_opt_out_add, "
    "attribution_opt_out_remove, default_label or working_for change; give one, or leave "
    "them out"
)
# The settings `namespace.register` stores a null for, which returns them to the
# inherited value. It reads a null for any other setting as "keep the stored value".
NULL_INHERITS = ("capture_generation_io", "coverage_sweep", "conflict_threshold")
# The draft targets `namespace.tune_apply` writes.
APPLIED_TARGETS = ("namespace.guide", "namespace.category")
# The most drafts one `namespace.tune_apply` names; the server refuses more.
MAX_APPLIED = 20
# One value of `--only`: an index or an inclusive range, comma-separated.
_INDEXES = re.compile(r"[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*")
_HEADER = ("NAMESPACE", "ROLE", "KIND", "IN YOUR SESSIONS")
_ALL_HEADER = ("NAMESPACE", "KIND", "VISIBILITY", "OWNER")
_REQUESTS_HEADER = ("NAMESPACE", "SUBJECT", "ASKS FOR", "HOLDS", "WAITING")
# The wire's decision for each deciding action.
_DECISIONS = {"approve": "approve", "deny": "reject"}
# On standard error after the list of a token that names `*`, whose claim reaches more
# than the rows: `{listing}` for a token `namespace.list` admits, else `{show}` and `{org}`.
_STAR_HEAD = "Your token names `*`, so it reaches namespaces this list leaves out"
_STAR_LISTS = _STAR_HEAD + "; `{listing}` lists every namespace of the org."
_STAR_SHOWS = _STAR_HEAD + "; `{show}` reads one by name, and an org admin of {org} lists them all."
# What the last column prints for the served `in_sessions`; anything else is a dash.
_SAYS = {True: "yes", False: "no"}
# The keys of an answer that `notes` prints on standard error.
_NOTED = ("ignored_args", "did_you_mean", "degraded")
# The statuses of a `namespace.tune_apply` result, in the order the head counts them.
_STATUSES = ("applied", "noop", "refused", "not_proposed", "not_applicable", "failed")
_DONE = ("applied", "noop")
_NOT_A_SETTING = "the namespace is the first argument and the org is --org"
_ASSIST_NOTE = (
    "curator_mode assist sends content of this namespace to the deployment's model "
    "provider; `loom curator mode --help` lists what is sent."
)
# `auto` only rejects, at `reject_after_fails` failed graded runs (`policy_verdict`): with a
# count of 0 the policy changes nothing.
_AUTO_NOTE = (
    "proposal_policy mode auto rejects a proposal once its failed graded runs reach "
    "reject_after_fails, and this policy's reject_after_fails is 0, so it rejects none. "
    "No mode accepts a proposal: a person who administers the namespace does, with "
    "`loom proposals accept`."
)
# `{listing}` is the command that lists the caller's namespaces, as a run prints it.
_TAKEN_UP_NOTE = (
    "`{listing}` shows whether it is in your sessions: a memory namespace you "
    "hold no grant on, or a namespace a token inherits, is not."
)
# What `set` prints as the stored value of a field the `namespace.get` answer lacks.
_NOT_SERVED = "(not served)"
_GUIDE_UNDO = "undo available"
# When an applied category draft can be undone, and the operation that undoes it.
_CATEGORY_UNDO_WHEN = "available while no memory is filed under it"
_CATEGORY_UNDO = f"undo {_CATEGORY_UNDO_WHEN}"
REMOVE_CATEGORY_OP = "namespace.remove_category"

_LIST_DOC = """The namespaces you reach, and whether each is in your sessions.

  loom namespace list
  loom namespace list --org acme
  loom namespace list --all
  loom namespace list --json

The command prints one line for each row `namespace.list_mine` answers: the namespace,
your role on it, its kind, and whether it is in your sessions (`in_sessions`). A
namespace is in your sessions once you took it up: a session's context pack then reads a
memory namespace's guide and pinned memories at session start, and the coding plugins'
file hook offers a collection's or personal namespace's documents that cover the file
being edited. A grant alone does not take a namespace up.

A scoped or delegated token can hold less than your grant: its role is printed beside
the grant's, as `admin (token: writer)`, or `admin (token: none)` where it holds no role
there. A join request that is not approved yet gives no access: its role cell reads
`<role> requested, waiting`. A request for a higher role on a namespace you already
reach reads `<role> (<higher role> requested, waiting)`.
Where the server names the admins who can approve, a line under the table lists them. A
namespace your token names with no grant behind it reads `<role> (token)`, the role the
token holds there, or `token` when the server names no role.

The last column is `yes`, `no`, or `-` where the server states nothing: nothing reads
the row's take-up (a repository, a tracker, or a collection or personal namespace whose
kind the server's knowledge search does not span), its grant is a request that is not
approved yet, the state could not be read, or the server serves no such field.

When a row reads `no`, the output ends with the command that takes the first such
namespace up. A namespace a client token inherits from the person who made it is taken
up by that person, not by the token, so such a row is named in no command. A token that
names `*` reaches namespaces it holds no grant on, which the list leaves out; a line on
standard error says so, and names `--all` for a token that may run it and
`loom namespace show NAMESPACE` for any other.

`--all` lists every namespace of the org instead, from `namespace.list`, which needs an
org admin of that org (a token of the org itself, not `*`) or a platform admin: one line
each with its kind, its visibility and its owner, in name order, collections and the
restricted namespaces you cannot read left out. What a page could not read is printed
on standard error after the list.

`--json` prints the rows as the server answered them; what goes to standard error is
the same.
"""

_SHOW_DOC = """Print the settings a namespace's row holds.

  loom namespace show support
  loom namespace show support --json

The command posts `namespace.get` and prints one line a field: its name and its value.
A setting is named as `namespace.register` takes it and its value is the token that sets
it; the answer also holds fields no setting changes, such as `own` and `guide_revision`.
`classification` is `standard` or `restricted`; only `loom namespace set <namespace>
classification=restricted --apply` changes it, and never back. A text is printed as it
is; an empty text, a number, a switch, a list, an object and `null` are printed as JSON,
the form `name:=json` takes. First come the owner, the tags, the visibility, the
retention, the review rule, the memory protection rule, the automatic clean-up, the
curator's mode, the reminder inbox, the proposal rule, the user-correction switch, the
link-suggestion switch and the coverage sweep; then, after a blank line, every other
field the server answers, in its order. A field the server does not serve prints no
line.

`--json` prints the operation's answer. The caller is a viewer of the namespace.

Exit codes: 0 when the row was printed, 1 when the namespace has no row or the server
refused the call, 2 for a usage error.
"""

_SET_DOC = """Change settings of a registered namespace.

  loom namespace set support retention_days=30 visibility=public
  loom namespace set support retention_days=30 visibility=public --apply
  loom namespace set support tags=team tags=billing --apply
  loom namespace set support proposal_policy.mode=auto proposal_policy.reject_after_fails=3
  loom namespace set support coverage_sweep:=null --apply

A setting is one token: `name=text`, or `name:=json` for a list, an object or any JSON
value. A list takes one `name=text` token for each element, and `a.b=text` sets one
key of an object. The names are the fields of `namespace.register`:
`loom call namespace.register --help` lists them with their types and choices.

The command reads the namespace's row with `namespace.get` and prints each setting
given with its stored value and the new one. With `--apply` it sends one
`namespace.register` to change the fields that differ from the stored row.
When changing `writer_proposals`, a transfer since the read stops the save.
Read the new owner before retrying.
When nothing differs it sends nothing. It creates no namespace.

What the settings `loom namespace show` prints first take:

  owner_email       the owner; an account with a login keeps its stored owner
  tags              the labels; the list is replaced whole (`tags=a tags=b`)
  visibility        `private` or `public`
  retention_days    the days rows are kept; `retention_days=0` inherits the
                    deployment's retention
  review_policy     `off` or `independent`; only a signed-in person who administers
                    the namespace changes it
  writer_proposals  `off` or `required`. With `required`, writers and agents submit
                    shared memories for an admin to review. An admin can save directly.
  memory_protection `off` or `people`: with `people` only a person changes a memory
                    a person pinned or verified; only a signed-in person who
                    administers the namespace changes it
  clean_up_auto     `misleading` or `misleading_and_unused`: once a day Loom
                    expires those memories that no person wrote, changed, pinned
                    or verified, at most 50, each restorable for 14 days;
                    `clean_up_auto=` with nothing after it turns it off
  curator_mode      `off`, `findings` or `assist`; `loom curator mode --help` lists
                    what `assist` sends to the deployment's model provider
  reminder_inbox    a task inbox the namespace owns; `reminder_inbox=` with nothing
                    after it turns the reminder off
  proposal_policy   `proposal_policy.mode` (`manual` or `auto`), `.min_passes`,
                    `.max_fails` and `.reject_after_fails`; `auto` rejects a
                    proposal at `.reject_after_fails` failed graded runs, so it
                    needs a count above 0, and no mode accepts one
  user_corrections  `user_corrections=false` counts no user correction from the
                    namespace's sessions
  link_suggestions  `link_suggestions=false` makes no link or kind suggestion from
                    the namespace's coding sessions
  coverage_sweep    `true` or `false` forces the extraction coverage sweep on or
                    off; `coverage_sweep:=null` lets the density gates decide
  classification    `restricted` only: narrows who may read the namespace and is
                    never undone

An object given is laid over the stored one, so `proposal_policy.reject_after_fails=3`
keeps the stored mode; `name:='{}'` clears the object. `name:=null` is taken only by
`capture_generation_io`, `coverage_sweep` and `conflict_threshold`, which it returns to
the inherited value. It is refused for every other setting, where the operation reads
a null as "keep the stored value". `tag_registry` is not set here: the operation adds or
replaces an entry and removes none, so it goes through `loom call namespace.register`.
Only a person changes `protected_prefixes`, `document_review`, `writer_proposals` or
`memory_protection`. `--apply` asks for confirmation at the terminal. Without one it
sends nothing and exits 2. `classification=restricted` is one too, and permanent: after
it, a read or write needs a direct grant of the caller's own, and a token that names the
namespace or the caller's own sign-in, so grants that are not direct, tokens whose
namespace claim is `*` and org-readable rules stop reaching it. The dry run prints that,
with how many people hold a direct grant there (`grants.list`); `--apply` prints it
again and asks the person to type the namespace's name, and any other answer sends
nothing.
The namespace is the first argument and the org is `--org`: neither is a token.

The attribution opt-out list is changed in two steps:

  loom namespace set support attribution_opt_out_add:='["Ana Ruiz <ana@example.com>"]'

`attribution_opt_out_add` names people as an email or `Name <email>`, and
`attribution_opt_out_remove` takes emails off the list. Without `--apply`, a run that
gives either sends `namespace.register` with `dry_run: true`, the stored owner and tags
and only those two fields; the server writes nothing and answers how many stored meeting
maps the change rewrites to read the people as `Participant`. The command prints those
counts and the line that applies the change: the same command with
`preview_sha256=<hash>` and `--apply`. `--apply` without `preview_sha256` sends nothing
and exits 2; a namespace that changed since the dry run is refused, and its dry run is
run again.

A namespace's label settings are changed the same way. An org admin sets the default
label, the namespaces every row here is labelled with, so a reader is served its rows
only while it reads each of them too, and the bots the namespace works for:

  loom namespace set support default_label=hr
  loom namespace set support default_label:='["hr","finance"]' working_for=triage-bot

Without `--apply` the command sends their dry run and prints who loses reach: the people
and groups granted here who read every namespace of the stored label and not every one of
the new label (past 200 people, those checked one by one, admins first), the rows a
namespace taken out of it withholds, the namespace's admins who lose its administration,
and whether you keep reach; then the line that applies it with its `preview_sha256`.
`default_label:='[]'` clears the label, and the bots with it, since they need one. A
namespace admin sets `label_person_writes` and `declassify_review` (`true` or `false`)
with `--apply` alone; `declassify_role` is `admin` on a namespace. A label setting the
namespace already holds is printed under "already held, not sent". A default label that
names a namespace you cannot read is changed only by an org admin who reads it: the
command sends nothing and exits 2.

`--json` prints the row a dry run would send, the server's answer to a previewed dry
run (the apply line goes to standard error), and with `--apply` the operation's answer.
The caller is an admin of the namespace; a refusal is printed as the server gave it.

Exit codes: 0 when the dry run was printed, the change was applied or nothing differed;
1 when the namespace has no row, a label setting is given while the server could not read
the stored ones, the server refused the call or did not apply a changed field, or the
person at the terminal said no; 2 for a usage error, before any request,
a default label change while the label names a namespace you cannot read, or a person's
change with no terminal.
"""

_TUNE_DOC = """Read the drafts of changes to a namespace's settings, and apply the ones you choose.

  loom namespace tune support
  loom namespace tune support min_rows=10 max_category_proposals=10 --out drafts.json
  loom namespace tune support sources=code --out drafts.json
  loom namespace tune support --from drafts.json --only 1 --only 2
  loom namespace tune support --from drafts.json --only 1 --only 2 --apply
  loom namespace tune support --from drafts.json --only 3,5,10-24 --apply
  loom namespace tune support --from drafts.json --only 4 --reject --apply

Without `--from` the command posts `namespace.tune` and prints one line for each draft:
its index, its target, its title and whether this command applies it. It reads drafts
and writes nothing. The operation's inputs are tokens: `min_rows=10`,
`max_category_proposals=10`, `max_ontology_proposals=3`, `draft_entity_types=true`,
`sources=code`, `max_code_proposals=20`, `code_repos=acme/shop`, `window_seconds=` and
`sample_limit=` (`loom call namespace.tune --help` lists them); a list field takes one
token an element, so `sources=memories sources=code` sends both. `sources=code` drafts
entity types from the domain types in the code index of the namespace's repositories,
each with its code refs, and the listing prints the symbols behind each.
`--out FILE` keeps the drafts with the values they were read with, in a file only its
owner reads: it holds the guide's text and memory keys.

`--from FILE` reads such a file and never posts `namespace.tune`. It prints the chosen
drafts: a guide draft as a diff of the current and the proposed text, a category draft
as its name and its two descriptions, an ontology draft as the name it would register.
`--only` chooses drafts by their index in the file, as one index or a list of indexes
and ranges (`3,5,10-24`), and is repeated for more; with none, every guide and category
draft is chosen. An ontology draft is chosen only by `--only`: registering a term needs
an admin, and agents read an accepted one. With `--apply` the chosen guide and category
drafts go in one `namespace.tune_apply` with their ids and the values they were read
with, never a text, so the server computes the drafts again and applies only a draft it
still proposes; each chosen ontology draft is one `namespace.register_ontology`, the
write the draft names, which accepts its name. `--reject` sends each chosen ontology
draft's reject instead, which registers the name tombstoned with what was drafted, so
it is not drafted again; it takes `--only` and ontology drafts alone.

The command applies at most 20 guide and category drafts in one call. A guide draft has
an undo, which the result prints as the two calls to make. A category draft has one
while no memory is filed under the category, which the result prints as the
`loom call namespace.remove_category` to run. An ontology draft is undone with
`loom ontology`. Every other draft's line names the operation and the role that apply
it.

`--json` prints the operation's answer. With `--from` it prints
`{"tune_apply": ..., "register_ontology": [...]}`: in a dry run the bodies `--apply`
would send, with `--apply` the answers, each refused register as its name and error,
with `stored` true for one the server stored without a field it does not apply;
`tune_apply` is null when no guide or category draft is chosen. Reading takes a viewer
of the namespace, applying a guide or category draft a writer, an ontology draft an
admin.

Exit codes: 0 when the drafts or the dry run were printed, or every chosen draft is
`applied` or `noop` or registered; 1 when the server refused the call, a chosen draft is
`refused`, `not_proposed`, `not_applicable` or `failed`, or a register was refused or
stored without a field the server does not apply; 2 for a usage error, before any
request.
"""

_TAKE_UP_DOC = """Take a namespace up: record your visit to it.

  loom namespace take-up support
  loom namespace take-up support --json

A namespace is in your sessions once you took it up: a session's context pack then
reads a memory namespace's guide and pinned memories, and the coding plugins' file hook
offers a collection's documents that cover the file being edited. The command posts
`namespace.mark_seen`, which records the caller's visit. A visit takes up a namespace
you hold a grant on, and a collection you reach through the grant of a collection above
it, of a group or of the org.

The visit does nothing for a memory namespace you hold no grant on, and nothing for a
namespace a client token inherits from the person who made it: that person takes it up.
`loom namespace list` shows whether the namespace is in your sessions.

`--json` prints the operation's answer.

Exit codes: 0 when the visit was recorded, 1 when the server refused the call, 2 for a
usage error.
"""

_JOIN_DOC = """Join a namespace, or ask its admins for a role.

  loom namespace join support
  loom namespace join support --role writer

The command posts `namespace.join` for `--role`, viewer by default. Viewer on an open
namespace that is not restricted is granted at once. A join for more than you hold waits
for an admin's approval, and the command names who can give it; until then you keep the
role you hold, or have no access. A closed namespace and a collection take no join: ask
an admin for a grant. A repository has no writer role: ask for viewer or admin.

`--json` prints the operation's answer.

Exit codes: 0 when the join was answered, a request that waits included, 1 when the
server refused the call, 2 for a usage error.
"""

_REQUESTS_DOC = """The join requests that wait for you to decide them, across the org.

  loom namespace requests
  loom namespace requests --org acme --json

The command posts `grants.pending_for_me` and prints one line for each request, newest
first: the namespace, the subject who asked, the role asked for, the role the subject
holds there now (`none` for a first join) and how long the request has waited. It lists
the requests in the namespaces you administer and, for an org admin, those on a
namespace with no admin, which a line under the table names: their requests wait on the
org's admins. Then come the commands that approve and deny the first request.

`--json` prints the operation's answer.

Exit codes: 0 when the requests were printed, none included, 1 when the server refused
the call, 2 for a usage error.
"""

_APPROVE_DOC = """Approve a join request: give the subject the role it asked for.

  loom namespace approve support bob@example.com
  loom namespace approve support sa:coder --role viewer

The command posts `grants.approve` for the request of SUBJECT on NS, as `loom namespace
requests` prints them. `--role` gives another role than the one asked for, never one
below the role the subject already holds. The caller is an admin of the namespace, or
an org admin where the namespace has no admin.

`--json` prints the operation's answer.

Exit codes: 0 when the request was approved, 1 when no request of the subject waits on
the namespace or the server refused the call, 2 for a usage error.
"""

_DENY_DOC = """Deny a join request.

  loom namespace deny support bob@example.com

The command posts `grants.approve` with `decision=reject` for the request of SUBJECT on
NS, as `loom namespace requests` prints them. A subject that held a role there before
keeps it; one with no access is left with none. The caller is an admin of the
namespace, or an org admin where the namespace has no admin.

`--json` prints the operation's answer.

Exit codes: 0 when the request was denied, 1 when no request of the subject waits on the
namespace or the server refused the call, 2 for a usage error.
"""


class _Usage(Exception):
    """A mistake in the command line, or a change the command cannot make, that an action
    finds before it sends a change; exit 2."""


def _action(actions: Any, name: str, help: str, description: str) -> argparse.ArgumentParser:
    """The parser of one action on a namespace: NS, its first argument."""
    p: argparse.ArgumentParser = actions.add_parser(
        name,
        help=help,
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("namespace", metavar="NS", help="the namespace")
    return p


def _common(p: argparse.ArgumentParser, json_help: str = "print the operation's answer") -> None:
    p.add_argument("--json", action="store_true", help=json_help)
    _session_options(p)


def _set_parser(actions: Any) -> None:
    p = _action(actions, "set", "change settings of a registered namespace", _SET_DOC)
    add_apply_flags(
        p,
        sends=f"send the changed settings with {REGISTER_OP}",
        dry_run=(
            "print what --apply would send, send nothing; with attribution_opt_out_add, "
            "attribution_opt_out_remove, default_label or working_for, send their dry run "
            "(dry_run: true), which writes nothing"
        ),
    )
    _common(
        p,
        "print the row a dry run would send, the answer to a previewed dry run, or the "
        "operation's answer",
    )
    p.set_defaults(tokens_op=REGISTER_OP)


def _tune_parser(actions: Any) -> None:
    p = _action(
        actions,
        "tune",
        "read the drafts of changes to the namespace's settings, and apply chosen ones",
        _TUNE_DOC,
    )
    file = p.add_mutually_exclusive_group()
    file.add_argument("--out", metavar="FILE", help="keep the drafts read in FILE")
    file.add_argument(
        "--from",
        dest="drafts",
        metavar="FILE",
        help="print the drafts of FILE, a file --out wrote, and read none from the server",
    )
    p.add_argument(
        "--only",
        action="append",
        metavar="N[,M-K]",
        help=(
            "with --from: choose these drafts of the file, by index or range (3,5,10-24); "
            "repeat it for more"
        ),
    )
    p.add_argument(
        "--reject",
        action="store_true",
        help=f"with --from and --only: reject the chosen ontology drafts ({REGISTER_ONTOLOGY_OP})",
    )
    add_apply_flags(
        p,
        sends=f"send the chosen drafts with {TUNE_APPLY_OP}",
        dry_run="print the chosen drafts, send nothing",
    )
    _common(p)
    p.set_defaults(tokens_op=TUNE_OP)


def _decide_parser(actions: Any, name: str, help: str, description: str) -> None:
    p = _action(actions, name, help, description)
    p.add_argument(
        "subject",
        metavar="SUBJECT",
        help="who asked: an email or a service account's subject, as `requests` prints it",
    )
    if name == "approve":
        p.add_argument(
            "--role",
            choices=("viewer", "writer", "admin"),
            help="give this role instead of the one asked for",
        )
    _common(p)


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "namespace",
        help=(
            "list the namespaces you reach, show and set a namespace's settings, list and "
            "apply its tune drafts, take a namespace up, join one, and list and decide "
            "the join requests that wait for you"
        ),
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    listing = actions.add_parser(
        "list",
        help=(
            "one line for each namespace you reach, with whether it is in your sessions; "
            "--all: every namespace of the org"
        ),
        description=_LIST_DOC,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    listing.add_argument(
        "--all",
        action="store_true",
        help="list every namespace of the org (org admins; `namespace.list`)",
    )
    _common(listing, "print the rows as served")
    _common(_action(actions, "show", "print the settings a namespace's row holds", _SHOW_DOC))
    _set_parser(actions)
    _tune_parser(actions)
    _common(_action(actions, "take-up", "record your visit to a namespace", _TAKE_UP_DOC))
    join = _action(actions, "join", "join a namespace, or ask its admins for a role", _JOIN_DOC)
    join.add_argument(
        "--role",
        choices=("viewer", "writer", "admin"),
        default="viewer",
        help="the role to take or ask for (default: viewer)",
    )
    _common(join)
    _common(
        actions.add_parser(
            "requests",
            help="the join requests of the org that wait for you to decide them",
            description=_REQUESTS_DOC,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
    )
    _decide_parser(actions, "approve", "approve a join request", _APPROVE_DOC)
    _decide_parser(actions, "deny", "deny a join request", _DENY_DOC)


async def stored_row(agent: Any, namespace: str) -> dict[str, Any]:
    """The `namespace.get` answer for the agent's namespace. Raises ValueError when the
    namespace has no row."""
    stored: dict[str, Any] = await agent.call(GET_OP, {})
    if stored.get("found") is not True:
        raise ValueError(f"namespace {namespace!r} is not registered")
    return stored


def _compared(stored: Mapping[str, Any], given: Mapping[str, Any]) -> dict[str, Any]:
    """The stored row with its label settings under the names `namespace.register` takes
    them by, so a label setting given compares with its stored value. Raises ValueError,
    before anything is sent, when one is given and the answer could not read them
    (`LABELS_UNREAD`): there is no stored value to compare it with."""
    if "label_settings" not in stored:
        return dict(stored)
    if any(name in given for name in LABEL_DEFAULTS) and any(
        str(note).startswith(LABELS_UNREAD) for note in stored.get("degraded") or ()
    ):
        raise ValueError(
            "Loom couldn't read the namespace's label settings, so the ones given cannot be "
            "compared with them; nothing was sent. Try again in a minute."
        )
    labels = stored["label_settings"] or {}
    return {
        **stored,
        **{name: _as_stored(name, labels.get(name, held)) for name, held in LABEL_DEFAULTS.items()},
    }


def _hidden_label(stored: Mapping[str, Any]) -> int:
    """How many namespaces of the stored default label the caller is not shown."""
    labels = stored.get("label_settings") or {}
    return int(labels.get("default_label_hidden") or 0)


def _as_stored(name: str, value: Any) -> Any:
    """`value` as the server stores `name`: a label list of names de-duplicated and sorted,
    so a list given in another order or with a repeat compares equal to the stored one."""
    if name in LABEL_PREVIEWED and isinstance(value, list):
        if all(isinstance(v, str) for v in value):
            return sorted(set(value))
    return value


def register_row(
    org: str, namespace: str, stored: Mapping[str, Any], changes: Mapping[str, Any]
) -> dict[str, Any]:
    """The registration that applies the changes the person saw."""
    row = {"org": org, "namespace": namespace, "owner_email": stored["owner_email"]}
    if "writer_proposals" in changes:
        if "writer_proposals" not in stored:
            raise _Usage("This server does not serve the proposal rule for writers.")
        # The owner or tags may have changed during the confirmation prompt.
        row["expected_owner_email"] = stored["owner_email"]
    else:
        row["tags"] = list(stored.get("tags") or [])
    return {**row, **changes}


def _say(text: str, answer: object = None) -> None:
    """Print `text`, then on standard error what `answer` says the server did not apply
    or could not read: a script reads the output alone."""
    if text:
        print(text)
    sys.stdout.flush()
    for note in notes(answer):
        print(note, file=sys.stderr)


def _json(shown: object) -> str:
    return json.dumps(shown, indent=2, default=str)


async def _mine(
    args: argparse.Namespace, base_url: str | None
) -> tuple[str, dict[str, Any], TokenClaims | None]:
    """The org asked about, what `namespace.list_mine` answers for it and the token's
    claims (None without a token)."""
    # Neither op names a namespace. The org is `--org`, else the token's, a `*` token's
    # the one the server answers (`take_identity`).
    async with _session(argparse.Namespace(**{**vars(args), "namespace": ""}), base_url) as agent:
        answer: dict[str, Any] = await agent.call(OP, {})
        return agent.org, answer, agent.transport.token_claims()


async def _every(
    args: argparse.Namespace, base_url: str | None
) -> tuple[str, list[Any], list[dict[str, Any]]]:
    """The org asked about, every row `namespace.list` answers for it, page by page, and
    each page's answer."""
    async with _session(argparse.Namespace(**{**vars(args), "namespace": ""}), base_url) as agent:
        rows: list[Any] = []
        answers: list[dict[str, Any]] = []
        body: dict[str, Any] = {"limit": ALL_PAGE}
        while True:
            answer: dict[str, Any] = await agent.call(ALL_OP, body)
            answers.append(answer)
            rows += _served_rows(answer)
            if not answer.get("next_cursor"):
                return agent.org, rows, answers
            body["cursor"] = answer["next_cursor"]


def _served_rows(answer: Mapping[str, Any]) -> list[Any]:
    served = answer.get("rows")
    return served if isinstance(served, list) else []


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """`header` and `rows` in columns as wide as their widest cell."""
    cells = [header, *rows]
    widths = [max(len(line[i]) for line in cells) for i in range(len(header))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in cells
    ]


def _in_sessions(row: Mapping[str, Any]) -> str:
    """`yes` or `no` for a served true or false; a dash for null and for no field."""
    state = row.get("in_sessions")
    return _SAYS[state] if isinstance(state, bool) else "-"


def _role(row: Mapping[str, Any], own_roles: bool = False) -> str:
    """The role cell. A `pending` row is a join request with no access yet, whose role
    is the one asked for; an active row may wait for a higher one. A `jwt` row is a
    namespace the token names with no grant behind it: the role the token holds there.
    On a grant row, a lower role a scoped or delegated token holds is printed beside it,
    and `none` where list_mine answered that token's own role there (`own_roles`) and it
    holds none."""
    role = _line(row.get("role") or "-")
    held = row.get("token_role")
    if role == "jwt":
        return f"{_line(held)} (token)" if held else "token"
    if row.get("status") == "pending":
        return f"{role} requested, waiting"
    if held and held != row.get("role"):
        role = f"{role} (token: {_line(held)})"
    elif own_roles and not held:
        role = f"{role} (token: none)"
    if asked := row.get("pending_role"):
        return f"{role} ({_line(asked)} requested, waiting)"
    return role


def render(org: str, rows: list[Any], session: Sequence[str], own_roles: bool = False) -> str:
    """The table, then who can approve each waiting request, then the command that takes
    up the first namespace that reads `no` and whose taking up is the caller's own act,
    then who takes up an inherited one. `session` is the `--org`, `--server` and
    `--profile` this command was given; `own_roles`, whether the rows answer the token's
    own role on each active row (`_own_roles`)."""
    served = [r for r in rows if isinstance(r, Mapping)]
    if not served:
        return f"You reach no namespace in {_line(org)}."
    lines = _table(
        _HEADER,
        [
            (
                _line(r.get("namespace")),
                _role(r, own_roles),
                _line(r.get("kind") or "-"),
                _in_sessions(r),
            )
            for r in served
        ],
    )
    for r in served:
        admins = r.get("pending_admins")
        if isinstance(admins, list) and admins:
            waits = ", ".join(_line(a) for a in admins)
            lines.append(f"{_line(r.get('namespace'))}: the request waits for an admin: {waits}")
    missing = [r for r in served if r.get("in_sessions") is False]
    own = next((r for r in missing if not r.get("inherited")), None)
    if own is not None:
        # The name is the answer's text: one quoted, escaped word, as the printer writes it.
        take_up = ["loom", "namespace", "take-up", str(own.get("namespace"))]
        lines.append(f"Take one up: {cli_output.printed_command(take_up, session)}")
    if any(r.get("inherited") for r in missing):
        lines.append(
            "A namespace this token inherits is taken up by the person who made the token."
        )
    return "\n".join(lines)


def render_all(org: str, rows: list[Any]) -> str:
    """Every namespace of the org as `namespace.list` answers it: its name, kind,
    visibility and owner."""
    served = [r for r in rows if isinstance(r, Mapping)]
    if not served:
        return f"{_line(org)} holds no namespace you can read."
    cells = ("namespace", "kind", "visibility", "owner_email")
    return "\n".join(
        _table(_ALL_HEADER, [tuple(_line(r.get(c) or "-") for c in cells) for r in served])
    )


def _list(args: argparse.Namespace, base_url: str | None) -> int:
    session = cli_output.session_words(args)
    if args.all:
        org, rows, answers = asyncio.run(_every(args, base_url))
        print(_json(rows) if args.json else render_all(org, rows))
        cli_output.print_notes(*answers)
        return 0
    org, answer, claims = asyncio.run(_mine(args, base_url))
    rows = _served_rows(answer)
    # `--json` prints the rows alone, so the answer's notes are printed with it too.
    _say(
        _json(rows) if args.json else render(org, rows, session, _own_roles(claims, answer)), answer
    )
    # A flat `*` claim reaches every namespace of the org (`context.flat_star_claim`): a
    # scoped token's role map, or a delegated token's creator's grants, list_mine lists.
    if claims is not None and "*" in claims.namespaces and not (claims.ns_roles or claims.creator):
        print(_star_note(claims, org, session), file=sys.stderr)
    return 0


def _own_roles(claims: TokenClaims | None, answer: Mapping[str, Any]) -> bool:
    """Whether the answer names the token's own role on every active row: a token scoped
    per namespace or delegated, which list_mine asks about there, and an answer that says
    it read those roles (`token_roles_read`, which an older server does not send)."""
    return (
        bool(claims and (claims.ns_roles or claims.creator))
        and answer.get("token_roles_read") is True
    )


def _star_note(claims: TokenClaims, org: str, session: Sequence[str]) -> str:
    """What a list leaves out for a token with a flat `*` claim, and the step it can run:
    `--all` where `namespace.list` admits it (a platform admin that wields the role, or an
    org admin of a token of one org), else reading one namespace by name."""
    role = role_on(claims)
    if role == "platform_admin" and (
        claims.parents or (claims.session_id and not claims.first_party)
    ):
        # Held, not wielded: the server counts it as a sign-in's writer (`wielded_roles`).
        role = "writer"
    lists = role_satisfies(role, "platform_admin") or (
        role_satisfies(role, "org_admin") and claims.org not in (None, "", "*")
    )
    if lists:
        listing = cli_output.printed_command(["loom", "namespace", "list", "--all"], session)
        return _STAR_LISTS.format(listing=listing)
    show = cli_output.printed_command(["loom", "namespace", "show", "NAMESPACE"], session)
    return _STAR_SHOWS.format(show=show, org=_line(org))


def _value(value: object) -> str:
    """A served value as the token that would set it: a text that is not empty as it is,
    anything else as JSON, so `""`, `null`, `true`, `0`, a list and an object are told
    apart."""
    if isinstance(value, str) and value:
        return _line(value)
    return _line(json.dumps(value, ensure_ascii=False, default=str))


def render_show(answer: Mapping[str, Any]) -> str:
    """The namespace, then one line for each field of its row that the answer holds: the
    policy fields first, then the rest in the order served."""
    policy = [name for name in POLICY_FIELDS if name in answer]
    left_out = {*POLICY_FIELDS, "found", "namespace", *_NOTED}
    rest = [name for name in answer if name not in left_out]
    width = max((len(name) for name in (*policy, *rest)), default=0)

    def rows(names: Sequence[str]) -> list[str]:
        return [f"  {_line(name).ljust(width)}  {_value(answer[name])}" for name in names]

    lines = [_line(answer.get("namespace")), *rows(policy)]
    if rest:
        lines += ["", *rows(rest)]
    return "\n".join(lines)


def _show(args: argparse.Namespace, base_url: str | None) -> int:
    async def go() -> dict[str, Any]:
        async with _session(args, base_url) as agent:
            return await stored_row(agent, args.namespace)

    answer = asyncio.run(go())
    if args.json:
        print(_json(answer))
    else:
        _say(render_show(answer), answer)
    return 0


def _refused_setting(args: argparse.Namespace, given: Mapping[str, Any]) -> None:
    """Refuse the tokens `set` cannot send as a change that is stored as printed."""
    call = ["loom", "call", REGISTER_OP]
    if not given:
        # The op's help reads no org: the server options alone.
        listing = cli_output.printed_command([*call, "--help"], cli_output.server_words(args))
        raise _Usage(f"name at least one setting, as name=value; `{listing}` lists them")
    allowed = {f.field for f in forms(REGISTER_OP)} - set(NOT_SET)
    for name, value in given.items():
        if name == "tag_registry":
            # The run's namespace: a call that names none writes to the token's default.
            call += cli_output.option("--namespace", args.namespace)
            raise _Usage(
                f"tag_registry is not set here: {REGISTER_OP} adds or replaces an entry by "
                "its memory_type and removes none, so no before and after can be printed; "
                f"send it with {cli_output.printed_command(call, cli_output.session_words(args))}"
            )
        if name not in allowed:
            raise _Usage(
                f"{_line(name)} is not a field of {REGISTER_OP} this command takes; "
                f"{_NOT_A_SETTING}"
            )
        if value is None and name not in NULL_INHERITS:
            raise _Usage(
                f"{name}:=null changes nothing: {REGISTER_OP} reads a null there as "
                f'"keep the stored value"; only {", ".join(NULL_INHERITS[:-1])} and '
                f"{NULL_INHERITS[-1]} take null, which returns them to the inherited value"
            )
        if value == [] and name in OPT_OUT_FIELDS:
            raise _Usage(f"{name}:=[] changes nothing: name at least one person")


def _same(before: object, after: object) -> bool:
    """Whether the row holds `after`. `conflict_threshold` and `daily_cost_cap_usd` are
    single-precision columns, so a stored 0.7 is served as 0.699999988079071."""
    if isinstance(before, float) and isinstance(after, float):
        return math.isclose(before, after, rel_tol=1e-6)
    return before == after


def _changes(
    stored: Mapping[str, Any], given: Mapping[str, Any]
) -> tuple[dict[str, tuple[str, Any]], list[str]]:
    """The fields given that differ from the stored row, each with its stored value as
    printed and its new value, in the order given; and the names of the ones the row
    already holds. An object given is laid over the stored one, one level, since the op
    replaces an object whole; an empty one is sent as given, which clears."""
    changed: dict[str, tuple[str, Any]] = {}
    held: list[str] = []
    for name, value in given.items():
        if name not in stored:
            changed[name] = (_NOT_SERVED, value)
            continue
        before = stored[name]
        after = value
        if isinstance(value, dict) and value and isinstance(before, dict):
            after = {**before, **value}
        if not _same(before, after):
            changed[name] = (_value(before), after)
        else:
            held.append(name)
    return changed, held


def _set_lines(
    namespace: str,
    changed: Mapping[str, tuple[str, Any]],
    held: Sequence[str],
    answer: Mapping[str, Any] | None,
) -> list[str]:
    """What `set` prints for the fields that differ: each with its stored and its new
    value, the fields the row already held, and for a dry run how to send them."""
    width = max(map(len, changed))
    head = "would send" if answer is None else "sent"
    lines = [
        f"{head} {REGISTER_OP} for {_line(namespace)}:",
        *(
            f"  {name.ljust(width)}  {before} -> {_value(after)}"
            for name, (before, after) in changed.items()
        ),
    ]
    if held:
        lines.append(f"already held, not sent: {', '.join(held)}")
    policy = changed.get("proposal_policy", ("", None))[1]
    if (
        isinstance(policy, Mapping)
        and policy.get("mode") == "auto"
        and not policy.get("reject_after_fails")
    ):
        lines.append(_AUTO_NOTE)
    if answer is not None:
        if applies_by := answer.get("retention_applies_by"):
            lines.append(
                f"the new retention reaches the rows written before it by about {_line(applies_by)}"
            )
        return lines
    if changed.get("curator_mode", ("", None))[1] == "assist":
        lines.append(_ASSIST_NOTE)
    return [*lines, APPLY_HINT]


async def _restrict_lines(agent: Any, namespace: str) -> list[str]:
    """What restricting `namespace` does, with how many people hold a direct grant there:
    the active rows of one `grants.list` page."""
    page = await agent.call(
        "grants.list",
        {"org": str(agent.org), "namespace": namespace, "limit": 500, "fields": ["status"]},
    )
    active = sum(1 for row in page.get("rows") or [] if row.get("status") == "active")
    held = "500 or more" if page.get("truncated") else str(active)
    return [
        f"restricting {namespace} is permanent: no command or op returns it to standard",
        f"after it, a read or write needs a direct grant of the caller's own, and a token "
        f"that names {namespace} or the caller's own sign-in: {held} people hold a direct "
        "grant here",
        "grants that are not direct (group or inherited), tokens whose namespace claim is `*` "
        "and org-readable rules stop reaching it",
        "visibility becomes private, and the join policy approval unless it is closed or approval",
    ]


def _set(args: argparse.Namespace, base_url: str | None) -> int:
    given: dict[str, Any] = args.token_fields
    _refused_setting(args, given)
    if any(name in given for name in PREVIEWED_FIELDS):
        return _set_previewed(args, base_url, given)
    if any(name in given for name in CONFIRM_FIELDS):
        raise _Usage(_CONFIRMS_NOTHING)

    async def go() -> tuple[dict[str, Any], dict[str, tuple[str, Any]], list[str], Any, list[str]]:
        async with _session(args, base_url) as agent:
            stored = await stored_row(agent, args.namespace)
            changed, held = _changes(_compared(stored, given), given)
            after = {name: value for name, (_, value) in changed.items()}
            body = register_row(str(agent.org), args.namespace, stored, after)
            restrict = "classification" in changed
            effect = await _restrict_lines(agent, args.namespace) if restrict else []
            answer = None
            if changed and not args.dry_run:
                if reason := person_only_reason(REGISTER_OP, body):
                    # an agent's shell may hold this session
                    tokenless = agent.transport.token_claims() is None
                    require_terminal(
                        "loom namespace set",
                        reason,
                        tokenless=tokenless,
                        typed=args.namespace if restrict else "",
                        lines=effect,
                    )
                # One attempt: a refusal is printed at once.
                answer = await agent.call(REGISTER_OP, body, retry={"max_attempts": 1})
            return body, changed, held, answer, effect

    body, changed, held, answer, effect = asyncio.run(go())
    if not changed:
        said = f"no change: {_line(args.namespace)} already holds every value given"
        print(said, file=sys.stderr if args.json else sys.stdout)
        return 0
    if not args.json:
        lines = _set_lines(args.namespace, changed, held, answer)
        if answer is None and effect:
            # The restriction's effect, under the changed fields and above the apply line.
            lines[-1:-1] = [_line(text) for text in effect]
        _say("\n".join(lines), answer)
    elif answer is None:
        print(_json(body))
        # The hint goes to standard error, so standard output holds the JSON alone.
        print(APPLY_HINT, file=sys.stderr)
    else:
        print(_json(answer))
    ignored = answer.get("ignored_args") if answer is not None else None
    # A changed field the answer names as ignored was not applied by the server.
    return 1 if isinstance(ignored, list) and any(name in changed for name in ignored) else 0


def _apply_line(args: argparse.Namespace, given: Mapping[str, Any], sha: str) -> str:
    """The command that applies a previewed change: the tokens given, with the dry run's
    `preview_sha256`, and `--apply`."""
    tokens = [token(n, v) for n, v in given.items() if n not in CONFIRM_FIELDS]
    return cli_output.printed_command(
        ["loom", "namespace", "set", args.namespace],
        cli_output.session_words(args),
        [*tokens, f"preview_sha256={sha}", "--apply"],
    )


def _preview_lines(preview: Mapping[str, Any]) -> list[str]:
    """The counts of an attribution opt-out dry run."""
    maps, held = int(preview.get("meeting_maps") or 0), int(preview.get("held") or 0)
    names = "names" if maps == 1 else "name"
    lines = [f"{_plural(maps, 'stored meeting map')} {names} these people; nothing was written."]
    if held:
        verb = "is" if held == 1 else "are"
        lines.append(f"{held} held by a legal hold {verb} rewritten when it is released.")
    if preview.get("mirrored"):
        lines.append("Maps in mirrored copies are rewritten too, not counted.")
    return lines


def _label_lines(preview: Mapping[str, Any]) -> list[str]:
    """The counts of a default label or working_for change: who loses reach, the rows a
    namespace taken out withholds, the admins who lose administration, what the bots a
    working_for change names read in their runs for people, and the caller."""

    def n(key: str) -> int:
        return int(preview.get(key) or 0)

    persons, groups = n("persons_losing"), n("groups_losing")
    judged, holders = n("persons_judged"), n("grant_holders")
    if persons or groups:
        people = "1 person" if persons == 1 else f"{persons} people"
        lines = [f"{people} and {_plural(groups, 'group')} lose reach"]
    else:
        lines = ["Nobody checked loses reach" if judged < holders else "Nobody loses reach"]
    if judged < holders:
        lines.append(
            f"Checked {judged} of {holders} people one by one, admins first: more may lose reach."
        )
    if rows := n("rows_withheld"):
        lines.append(f"{_plural(rows, 'row')} {'is' if rows == 1 else 'are'} withheld")
    if total := n("admins_losing_total"):
        named = [str(a) for a in preview.get("admins_losing") or ()]
        more = f" (and {total - len(named)} more)" if total > len(named) else ""
        lines.append(f"Admins who lose its administration: {', '.join(named)}{more}")
    if preview.get("working_for_rows") is not None:
        capped = "+" if preview.get("working_for_delegators_capped") else ""
        lines += [
            f"Rows in this namespace: {n('working_for_rows')}",
            f"Rows not written by these bots: {n('working_for_rows_not_by_named_bots')}",
            "Delegators of these bots with no grant here: "
            f"{n('working_for_delegators_without_grant')}{capped}",
        ]
    if preview.get("caller_keeps") is False:
        lines.append("You lose reach to this namespace and its administration.")
    else:
        lines.append("You keep reach.")
    return lines


def _print_dry_run(
    args: argparse.Namespace, given: Mapping[str, Any], held: list[str], answer: Mapping[str, Any]
) -> None:
    """Print a previewed change's dry run: the counts of each preview the server answered,
    the label settings already held, and the command that applies it."""
    opt_out, labels = answer.get("attribution_preview"), answer.get("label_preview")
    value = next(str(p.get("preview_sha256") or "") for p in (opt_out, labels) if p)
    apply = _apply_line(args, given, value)
    held_line = [f"already held, not sent: {', '.join(held)}"] if held else []
    if args.json:
        # Standard output holds the answer alone.
        print(_json(answer))
        print("\n".join([*held_line, f"apply: {apply}"]), file=sys.stderr)
        return
    lines = [f"dry run of {REGISTER_OP} for {_line(args.namespace)}:"]
    lines += _preview_lines(opt_out) if opt_out else []
    lines += _label_lines(labels) if labels else []
    _say("\n".join([*lines, *held_line, f"apply: {apply}"]), answer)


def _relabelled(
    compared: Mapping[str, Any], given: Mapping[str, Any]
) -> tuple[dict[str, tuple[str, Any]], list[str]]:
    """The default label and bots given, compared with the stored row as `_changes` does. The
    bots need a label, so emptying it clears the stored bots in the same change."""
    labels = {n: _as_stored(n, given[n]) for n in LABEL_PREVIEWED if n in given}
    if labels.get("default_label") == [] and compared.get("working_for"):
        labels.setdefault("working_for", [])
    return _changes(compared, labels)


def _set_previewed(args: argparse.Namespace, base_url: str | None, given: dict[str, Any]) -> int:
    """`set` with a previewed change: without --apply its dry run, which sends the
    previewed fields alone; with --apply the change confirmed by `preview_sha256`, with
    the other settings given. A label setting the row already holds is not sent; when
    nothing previewed is left, the other settings given go as any `set`."""
    others = {n: v for n, v in given.items() if n not in PREVIEWED_FIELDS + CONFIRM_FIELDS}
    sha = given.get("preview_sha256")
    if not args.dry_run and not sha:
        raise _Usage(_NEEDS_PREVIEW)

    async def go() -> tuple[dict[str, Any], dict[str, tuple[str, Any]], list[str], Any]:
        async with _session(args, base_url) as agent:
            stored = await stored_row(agent, args.namespace)
            org, compared = str(agent.org), _compared(stored, given)
            if "default_label" in given and (hidden := _hidden_label(stored)):
                # The names it is not shown can be neither compared nor sent back.
                raise _Usage(
                    f"the default label also names {_plural(hidden, 'namespace')} you cannot "
                    "read, so only an org admin who reads them changes it; nothing was sent"
                )
            relabelled, held = _relabelled(compared, given)
            previewed = {n: given[n] for n in OPT_OUT_FIELDS if n in given}
            previewed |= {n: v for n, (_, v) in relabelled.items()}
            if not previewed:
                return previewed, {}, held, None
            if args.dry_run:
                body = register_row(org, args.namespace, stored, {**previewed, "dry_run": True})
                answer = await agent.call(REGISTER_OP, body, retry={"max_attempts": 1})
                if not (answer.get("attribution_preview") or answer.get("label_preview")):
                    # The namespace holds every value sent: another change set it since
                    # the row was read.
                    return {}, {}, [*held, *previewed], None
                return previewed, {}, held, answer
            changed, kept = _changes(compared, others)
            after = {name: value for name, (_, value) in changed.items()}
            # `dry_run` is left at its default: a server a release behind, which writes
            # the call, would name it as not applied.
            confirm = {**previewed, "preview_sha256": sha}
            body = register_row(org, args.namespace, stored, {**after, **confirm})
            if reason := person_only_reason(REGISTER_OP, body):
                tokenless = agent.transport.token_claims() is None
                require_terminal("loom namespace set", reason, tokenless=tokenless)
            answer = await agent.call(REGISTER_OP, body, retry={"max_attempts": 1})
            return previewed, changed, [*held, *kept], answer

    previewed, changed, held, answer = asyncio.run(go())
    if answer is None:
        # Every label setting given is held: the others go as any `set` does. Under --json
        # standard output holds the answer alone.
        print(
            f"already held, not sent: {', '.join(held)}",
            file=sys.stderr if args.json else sys.stdout,
        )
        if not others:
            return 0
        return _set(argparse.Namespace(**{**vars(args), "token_fields": others}), base_url)
    if args.dry_run:
        # The apply line also names the bots cleared with an emptied label, which the command
        # adds itself.
        implied = {n: v for n, v in previewed.items() if n not in given}
        _print_dry_run(args, {**given, **implied}, held, answer)
        return 0
    # A server that reads the previewed fields answers the preview of each one the call
    # changes; the transport raised `NotAppliedError` for one that ignored them.
    opt_out, labels = answer.get("attribution_preview"), answer.get("label_preview")
    if args.json:
        print(_json(answer))
    else:
        shown = {**changed, **{n: ("(previewed)", v) for n, v in previewed.items()}}
        lines = _set_lines(args.namespace, shown, held, answer)
        if opt_out:
            maps = int(opt_out.get("meeting_maps") or 0)
            verb = "is" if maps == 1 else "are"
            lines.append(f"{_plural(maps, 'stored meeting map')} {verb} rewritten.")
        lines += _label_lines(labels) if labels else []
        _say("\n".join(lines), answer)
    ignored = answer.get("ignored_args")
    sent = {*changed, *previewed}
    return 1 if isinstance(ignored, list) and any(name in sent for name in ignored) else 0


def _how(draft: Mapping[str, Any]) -> Mapping[str, Any]:
    """The write a draft names (`apply`)."""
    how = draft.get("apply")
    return how if isinstance(how, Mapping) else {}


def _applies(draft: Mapping[str, Any]) -> bool:
    """Whether `namespace.tune_apply` writes this draft: a guide or a category whose
    write is a Loom op with its whole arguments."""
    how = _how(draft)
    return (
        draft.get("target") in APPLIED_TARGETS
        and (how.get("via") or "op") == "op"
        and how.get("args_complete") is not False
    )


def _ontology_applies(draft: Mapping[str, Any]) -> bool:
    """Whether this command registers this draft: an ontology draft, whose write is one
    `namespace.register_ontology`. Only `--only` chooses one."""
    return (
        draft.get("target") == "namespace.ontology"
        and _how(draft).get("op") == REGISTER_ONTOLOGY_OP
    )


def _undo(draft: Mapping[str, Any]) -> str:
    return _GUIDE_UNDO if draft.get("target") == "namespace.guide" else _CATEGORY_UNDO


def _code_lines(draft: Mapping[str, Any], namespace: str, session: Sequence[str]) -> list[str]:
    """What the listing prints under a draft from code: the symbols it names, its
    drafted description, and when agents are told it once accepted."""
    evidence = draft.get("evidence")
    found = evidence.get("code_symbols") if isinstance(evidence, Mapping) else None
    if not isinstance(evidence, Mapping) or not isinstance(found, list) or not found:
        return []
    symbols = [s for s in found if isinstance(s, Mapping)]
    named = ", ".join(
        f"{_line(s.get('kind'))} {_line(s.get('repo'))}:{_line(s.get('path'))}"
        f"#{_line(s.get('qualified_name'))}"
        for s in symbols
    )
    args = _how(draft).get("args")
    sent: Mapping[str, Any] = args if isinstance(args, Mapping) else {}
    name = str(sent.get("name") or draft.get("proposed") or "")
    description = str(sent.get("description") or "")
    lines = [f"code: {named}", f"description: {_line(description or '(none drafted)')}"]
    told = "this description" if description else "its name and code refs"
    if evidence.get("code_only") is True:
        alias = ["loom", "ontology", "set", name, "--kind", "entity_type"]
        alias += ["--add-alias", "<two words>", "--namespace", namespace]
        command = cli_output.printed_command(alias, session)
        lines.append(
            f"{_line(name)} is a common word: accepting tells agents {told} when a prompt "
            f"writes it as code (`{_line(name)}`, {_line(name.capitalize())} mid-sentence, "
            f"{_line(name)}.id) or the agent opens one of its files. To match it in plain "
            f"prose, add an alias of two or more words after accepting (`{command}`)."
        )
    else:
        lines.append(f"accepting tells agents {told} when the term comes up")
    return lines


def _drafts(answer: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    found = answer.get("proposals")
    return [d for d in found if isinstance(d, Mapping)] if isinstance(found, list) else []


def render_drafts(
    answer: Mapping[str, Any], namespace: str, out: str | None, session: Sequence[str]
) -> str:
    """One line for each draft `namespace.tune` answered: its place in `proposals`, from
    1, its target, its title and whether this command applies it; then the sections
    that drafted nothing, then what to run next. `session` is the `--org`, `--server`
    and `--profile` this command was given."""
    drafts = _drafts(answer)
    name = _line(namespace)
    lines = [f"No draft for {name}."]
    if drafts:
        index = len(str(len(drafts)))
        target = max(len(_line(d.get("target"))) for d in drafts)
        count = _plural(len(drafts), "draft")
        lines = [f"{count} for {name}, read {_line(answer.get('computed_at'))}:"]
        for at, d in enumerate(drafts, 1):
            how = _how(d)
            if _applies(d):
                said = f"applies; {_undo(d)}"
            elif _ontology_applies(d):
                said = f"ontology draft: choose it with --only {at}"
            else:
                said = (
                    f"not applied here: {_line(how.get('op'))}, {_line(how.get('required_role'))}"
                )
            lines.append(
                f"  {str(at).rjust(index)}  {_line(d.get('target')).ljust(target)}  "
                f"{_line(d.get('title'))}  [{said}]"
            )
            under = " " * (index + 4)
            lines += [f"{under}{line}" for line in _code_lines(d, namespace, session)]
    skipped = answer.get("skipped")
    lines += [f"skipped: {_line(s)}" for s in (skipped if isinstance(skipped, list) else [])]
    if out is not None:
        file = _line(shlex.quote(out))
        lines.append(
            f"written to {file}; read the chosen drafts with "
            f"`loom namespace tune {name}{cli_output.session_tail(session)} "
            f"--from {file} --only INDEX`, "
            "then add --apply"
        )
    elif any(_applies(d) for d in drafts):
        lines.append("add --out FILE to keep the drafts: --from FILE applies the ones you choose")
    return "\n".join(lines)


def _tune_read(args: argparse.Namespace, base_url: str | None) -> int:
    inputs: dict[str, Any] = args.token_fields
    allowed = {f.field for f in forms(TUNE_OP)} - {"org", "namespace"}
    for name in inputs:
        if name not in allowed:
            raise _Usage(
                f"{_line(name)} is not a field of {TUNE_OP} this command takes; {_NOT_A_SETTING}"
            )
    if args.out is not None:
        folder = Path(args.out).parent
        if not folder.is_dir():
            raise _Usage(f"--out: the folder of {_line(args.out)} does not exist")
        if Path(args.out).is_dir() or not os.access(folder, os.W_OK | os.X_OK):
            raise _Usage(f"--out: {_line(args.out)} cannot be written")
    answer = _ask(args, base_url, TUNE_OP, inputs)
    if args.out is not None:
        kept = {"inputs": inputs, "answer": answer}
        _write_owner_only(args.out, json.dumps(kept, indent=2, ensure_ascii=False) + "\n")
    if args.json:
        print(_json(answer))
    else:
        session = cli_output.session_words(args)
        _say(render_drafts(answer, args.namespace, args.out, session), answer)
    return 0


def _read_drafts(path: str) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """The `inputs` and the `answer` of a file `--out` wrote."""
    try:
        with open(path, encoding="utf-8") as f:
            held = json.load(f)
    except (OSError, ValueError):
        held = None
    inputs = held.get("inputs") if isinstance(held, dict) else None
    answer = held.get("answer") if isinstance(held, dict) else None
    drafts = answer.get("proposals") if isinstance(answer, dict) else None
    if (
        not isinstance(inputs, dict)
        or not isinstance(answer, dict)
        or not isinstance(drafts, list)
        or not all(isinstance(d, dict) for d in drafts)
    ):
        raise _Usage(f"{_line(path)} is not a drafts file written by --out")
    return inputs, answer


def _indexes(given: Sequence[str], count: int, file: str) -> list[int]:
    """The draft indexes `--only` names, from 1, each once and in the order given: each
    value holds indexes and inclusive ranges, comma-separated (`3,5,10-24`)."""
    chosen: dict[int, None] = {}
    for value in given:
        if not _INDEXES.fullmatch(value):
            raise _Usage(f"--only {_line(value)}: name drafts by index or range, as 3,5,10-24")
        for part in value.split(","):
            first, _, last = part.partition("-")
            low, high = int(first), int(last or first)
            if high < low:
                raise _Usage(f"--only {_line(value)}: the range {part} ends before it starts")
            if low < 1 or high > count:
                raise _Usage(f"{file} holds no draft {low if low < 1 else high}: it has {count}")
            chosen.update(dict.fromkeys(range(low, high + 1)))
    return list(chosen)


def _chosen(args: argparse.Namespace, drafts: Sequence[Mapping[str, Any]]) -> list[int]:
    """The indexes of the drafts to apply, from 1: the ones `--only` names, each once and
    in the order given, else every guide and category draft of the file."""
    file = _line(args.drafts)
    if not args.only:
        if args.reject:
            raise _Usage("--reject takes the drafts to reject: add --only N[,M-K]")
        chosen = [at for at, d in enumerate(drafts, 1) if _applies(d)]
    else:
        chosen = _indexes(args.only, len(drafts), file)
        for at in chosen:
            draft = drafts[at - 1]
            if not (_applies(draft) or _ontology_applies(draft)):
                raise _Usage(
                    f"draft {at} ({_line(draft.get('target'))}) is not applied by this "
                    f"command: {_line(_how(draft).get('op'))} applies it"
                )
            if args.reject and not _ontology_applies(draft):
                kind = str(draft.get("target")).removeprefix("namespace.")
                raise _Usage(f"draft {at} is a {kind} draft; --reject applies to ontology drafts")
    if sum(_applies(drafts[at - 1]) for at in chosen) > MAX_APPLIED:
        raise _Usage(f"at most {MAX_APPLIED} drafts in one call: name them with --only")
    return chosen


def _register_body(draft: Mapping[str, Any], reject: bool) -> dict[str, Any]:
    """The `namespace.register_ontology` body an ontology draft names: its accept, or
    with `reject` its reject, as drafted."""
    how = draft.get("reject") if reject else draft.get("apply")
    args = how.get("args") if isinstance(how, Mapping) else None
    return dict(args) if isinstance(args, Mapping) else {}


def _chosen_lines(at: int, draft: Mapping[str, Any]) -> list[str]:
    """What a `--from` dry run prints for one chosen draft: a guide's change as a diff,
    a category's name and its two descriptions, and whether the write has an undo."""
    head = f"{at}  {_line(draft.get('target'))}  {_line(draft.get('title'))}"
    current = str(draft.get("current") or "")
    if draft.get("target") == "namespace.guide":
        diff = difflib.unified_diff(
            current.splitlines(),
            str(draft.get("proposed") or "").splitlines(),
            f"current guide, revision {draft.get('current_revision')}",
            "proposed guide",
            lineterm="",
        )
        change = [_shown(line, keep="\t") for line in diff]
        return [head, *(change or ["the guide already holds this text"]), "  undo: available"]
    sent = _how(draft).get("args")
    named: Mapping[str, Any] = sent if isinstance(sent, Mapping) else {}
    return [
        head,
        f"  name      {_line(named.get('name', ''))}",
        f"  current   {_line(current or '(none)')}",
        f"  proposed  {_line(named.get('description', ''))}",
        f"  undo: {_CATEGORY_UNDO_WHEN}",
    ]


def _undo_line(undo: Mapping[str, Any]) -> str:
    """The two calls that put an applied guide draft back."""
    restore, expected = undo.get("restore_revision"), _line(undo.get("expected_revision"))
    if restore == 0:
        return (
            'undo: there was no guide; clear it with namespace.guide_set, content "" and '
            f"expected_revision {expected}"
        )
    return (
        f"undo: read revision {_line(restore)} with namespace.guide_get and save its content "
        f"with namespace.guide_set, expected_revision {expected}"
    )


def _category_undo_line(
    undo: Mapping[str, Any], draft: Mapping[str, Any], namespace: str, session: Sequence[str]
) -> str:
    """The call that removes the category an applied draft registered: the draft's name
    at the digest the answer carries."""
    sent = _how(draft).get("args")
    fields = {
        "namespace": namespace,
        "name": str(sent.get("name") or "") if isinstance(sent, Mapping) else "",
        "if_match_sha256": str(undo.get("if_match_sha256") or ""),
    }
    words = ["loom", "call", REMOVE_CATEGORY_OP, *(token(n, v) for n, v in fields.items())]
    return f"undo: {cli_output.printed_command(words, session)}"


def _results(answer: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    found = answer.get("results")
    return [r for r in found if isinstance(r, Mapping)] if isinstance(found, list) else []


def render_applied(
    answer: Mapping[str, Any],
    namespace: str,
    chosen: Sequence[int],
    drafts: Sequence[Mapping[str, Any]],
    session: Sequence[str],
) -> str:
    """What `namespace.tune_apply` did: the statuses it counts, in the server's words,
    then one line a result in the order sent, under the draft's index in the file, and
    under an applied draft the undo its result names. `drafts` are the file's, which
    `chosen` indexes from 1; `session` is the `--org`, `--server` and `--profile` this
    command was given."""
    counted = [f"{answer[s]} {s}" for s in _STATUSES if (answer.get(s) or 0) > 0]
    lines = [f"{TUNE_APPLY_OP} for {_line(namespace)}: {', '.join(counted) or 'no result'}"]
    results = _results(answer)
    index = max((len(str(at)) for at in chosen), default=1)
    target = max((len(_line(r.get("target"))) for r in results), default=0)
    for at, r in zip(chosen, results, strict=False):
        cells = [f"  {str(at).rjust(index)}  {_line(r.get('target')).ljust(target)}"]
        cells.append(_line(r.get("status")))
        if r.get("revision") is not None:
            cells.append(f"revision {_line(r.get('revision'))}")
        code, detail = r.get("code"), r.get("detail")
        if code or detail:
            cells.append(_line(f"{code}: {detail}" if code and detail else code or detail))
        lines.append("  ".join(cells))
        under = " " * (index + 6)
        if isinstance(undo := r.get("undo"), Mapping):
            lines.append(f"{under}{_undo_line(undo)}")
        if isinstance(removal := r.get("undo_category"), Mapping):
            lines.append(
                f"{under}{_category_undo_line(removal, drafts[at - 1], namespace, session)}"
            )
    return "\n".join(lines)


@dataclass
class _Sent:
    """What the `--from` form chose and would send, and once sent the answers: the
    guide and category drafts' one `namespace.tune_apply` (`applied`, their indexes;
    `body`, None when there are none), and one register body an ontology draft
    (`registers`), each answered or refused with an error (`registered`)."""

    applied: list[int]
    body: dict[str, Any] | None
    registers: list[dict[str, Any]]
    answer: dict[str, Any] | None = None
    registered: list[dict[str, Any] | LoomError] = field(default_factory=list)


def _tune_apply(args: argparse.Namespace, base_url: str | None) -> int:
    if args.token_fields:
        raise _Usage(
            "--from takes the drafts and the values they were read with from the file: "
            "name no field"
        )
    inputs, held = _read_drafts(args.drafts)
    drafts = _drafts(held)

    async def go() -> _Sent:
        async with _session(args, base_url) as agent:
            ours = (str(agent.org), args.namespace)
            theirs = (held.get("org"), held.get("namespace"))
            if theirs != ours:
                raise _Usage(
                    f"{_line(args.drafts)} holds the drafts of "
                    f"{_line(theirs[0])}/{_line(theirs[1])}, not of "
                    f"{_line(ours[0])}/{_line(ours[1])}"
                )
            chosen = _chosen(args, drafts)
            applied = [at for at in chosen if _applies(drafts[at - 1])]
            # The ids and revisions alone: the server computes the drafts again, with
            # the values the file was read with, and writes only one it still proposes.
            body: dict[str, Any] | None = None
            if applied:
                body = {
                    "proposals": [
                        {
                            name: drafts[at - 1].get(name)
                            for name in ("target", "id", "current_revision")
                        }
                        for at in applied
                    ],
                    **{n: inputs[n] for n in ("min_rows", "max_category_proposals") if n in inputs},
                }
            # An ontology draft's write as drafted: the register refuses it once the
            # namespace stores the name.
            registers = [
                _register_body(drafts[at - 1], args.reject)
                for at in chosen
                if _ontology_applies(drafts[at - 1])
            ]
            sent = _Sent(applied, body, registers)
            if args.dry_run:
                return sent
            if body is not None:
                sent.answer = await agent.call(TUNE_APPLY_OP, body)
            for register in registers:
                try:
                    sent.registered.append(await agent.call(REGISTER_ONTOLOGY_OP, register))
                except LoomError as e:
                    sent.registered.append(e)
            return sent

    return _applied(args, drafts, asyncio.run(go()))


def _register_line(args: argparse.Namespace, body: Mapping[str, Any], done: object) -> str:
    """One ontology draft's line: what a dry run would send (`done` None), what was
    sent, with the fields the server stored it without, or why the server refused it."""
    name = _line(body.get("name"))
    said = name if args.reject else f"{name} ({_line(body.get('status'))})"
    # A server a release behind stores the register without the draft's precondition.
    if isinstance(done, NotAppliedError) and done.stored:
        without = cli_output.not_applied_line(done.fields, cli_output.stored_without(done.fields))
        return f"{'rejected' if args.reject else 'registered'} {said}; {without}"
    if isinstance(done, LoomError):
        message = done.detail.get("message") or str(done)
        verb = "reject" if args.reject else "register"
        return f"could not {verb} {name}: {_line(done.code)}: {_line(message)}"
    if done is None:
        return f"would {'reject' if args.reject else 'register'} {said}"
    return f"{'rejected' if args.reject else 'registered'} {said}"


def _registered_json(done: dict[str, Any] | LoomError, body: Mapping[str, Any]) -> object:
    if isinstance(done, LoomError):
        message = done.detail.get("message") or str(done)
        stored = {"stored": True} if isinstance(done, NotAppliedError) and done.stored else {}
        return {
            "name": body.get("name"),
            **stored,
            "error": {"code": done.code, "message": message},
        }
    return done


def _applied(args: argparse.Namespace, drafts: Sequence[Mapping[str, Any]], sent: _Sent) -> int:
    """Print what the `--from` form chose, would send or sent; the exit code."""
    if args.json:
        if args.dry_run:
            shown: object = {"tune_apply": sent.body, "register_ontology": sent.registers}
        else:
            answered = [
                _registered_json(d, b) for d, b in zip(sent.registered, sent.registers, strict=True)
            ]
            shown = {"tune_apply": sent.answer, "register_ontology": answered}
        print(_json(shown))
    if not (sent.applied or sent.registers):
        said = f"nothing to apply: {_line(args.drafts)} holds no guide or category draft"
        if found := sum(_ontology_applies(d) for d in drafts):
            are = "draft is" if found == 1 else "drafts are"
            said += f"; its {found} ontology {are} chosen with --only N[,M-K]"
        print(said, file=sys.stderr if args.json else sys.stdout)
        return 0
    if args.dry_run:
        if args.json:
            # The hint goes to standard error, so standard output holds the JSON alone.
            print(APPLY_HINT, file=sys.stderr)
            return 0
        lines = [line for at in sent.applied for line in _chosen_lines(at, drafts[at - 1])]
        if sent.applied:
            count = _plural(len(sent.applied), "draft")
            lines.append(f"would send {TUNE_APPLY_OP} for {count} of {_line(args.namespace)}")
        lines += [_register_line(args, b, None) for b in sent.registers]
        print("\n".join([*lines, APPLY_HINT]))
        return 0
    answers = [d for d in sent.registered if not isinstance(d, LoomError)]
    if not args.json:
        lines = []
        if sent.answer is not None:
            session = cli_output.session_words(args)
            lines.append(render_applied(sent.answer, args.namespace, sent.applied, drafts, session))
        lines += [
            _register_line(args, b, d) for b, d in zip(sent.registers, sent.registered, strict=True)
        ]
        print("\n".join(lines))
        sys.stdout.flush()
        cli_output.print_notes(sent.answer, *answers)
    done = sent.answer is None or all(r.get("status") in _DONE for r in _results(sent.answer))
    return 0 if done and len(answers) == len(sent.registers) else 1


def _tune(args: argparse.Namespace, base_url: str | None) -> int:
    if args.drafts is not None:
        return _tune_apply(args, base_url)
    if args.only or args.reject or not args.dry_run:
        raise _Usage(
            "--only, --reject and --apply take a drafts file: read with --out FILE, then run "
            "--from FILE"
        )
    return _tune_read(args, base_url)


def _take_up(args: argparse.Namespace, base_url: str | None) -> int:
    answer = _ask(args, base_url, MARK_SEEN_OP, {})
    if args.json:
        print(_json(answer))
        return 0
    seen = _line(answer.get("seen_at"))
    listing = cli_output.printed_command(
        ["loom", "namespace", "list"], cli_output.session_words(args)
    )
    note = _TAKEN_UP_NOTE.format(listing=listing)
    _say(f"Took up {_line(args.namespace)} (visit recorded {seen}).\n{note}", answer)
    return 0


def render_join(answer: Mapping[str, Any], namespace: str) -> list[str]:
    """What a `namespace.join` answer says: the role held, or none yet, then the request
    that waits for an admin."""
    ns, role = _line(namespace), _line(answer.get("role"))
    if answer.get("status") == "pending":
        # The answer's role is the one asked for exactly when the caller holds none.
        holds = answer.get("role") != answer.get("requested_role")
        lines = [f"You hold {role} on {ns}." if holds else f"No access to {ns} yet."]
    elif answer.get("joined"):
        lines = [f"Joined {ns} as {role}."]
    else:
        lines = [f"You already hold {role} on {ns}."]
    if asked := answer.get("requested_role"):
        admins = ", ".join(map(_line, answer.get("pending_admins") or [])) or "the org's admins"
        lines.append(f"Your request for {_line(asked)} waits for an admin's approval: {admins}.")
    return lines


def _join(args: argparse.Namespace, base_url: str | None) -> int:
    answer = _ask(args, base_url, JOIN_OP, {"role": args.role})
    if args.json:
        print(_json(answer))
    else:
        _say("\n".join(render_join(answer, args.namespace)), answer)
    return 0


async def pending_requests(agent: Any) -> dict[str, Any]:
    """The `grants.pending_for_me` answer: the join requests of the agent's org that the
    caller may decide, newest first, at most `REQUESTS_PAGE` of them."""
    answer: dict[str, Any] = await agent.call(PENDING_OP, {"limit": REQUESTS_PAGE})
    return answer


def request_rows(answer: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [r for r in _served_rows(answer) if isinstance(r, Mapping)]


def _holds(row: Mapping[str, Any]) -> str:
    """The role a requester holds now. A first join's row carries the role asked for as
    its current role (the grant row's, as `render_join` reads a join's answer): none."""
    current = row.get("current_role")
    return "none" if not current or current == row.get("requested_role") else _line(current)


def render_requests(org: str, rows: Sequence[Mapping[str, Any]], session: Sequence[str]) -> str:
    """The table of requests, the namespaces among them with no admin, then the commands
    that approve and deny the first one. `session` is the `--org`, `--server` and
    `--profile` this command was given."""
    if not rows:
        return f"No join request waits for you in {_line(org)}."
    lines = _table(
        _REQUESTS_HEADER,
        [
            (
                _line(r.get("namespace")),
                _line(r.get("subject")),
                _line(r.get("requested_role") or "-"),
                _holds(r),
                _age(r.get("pending_since")),
            )
            for r in rows
        ],
    )
    if len(rows) >= REQUESTS_PAGE:
        lines.append(f"The newest {REQUESTS_PAGE} are listed: decide them to list the rest.")
    for ns in dict.fromkeys(_line(r.get("namespace")) for r in rows if r.get("has_admin") is False):
        lines.append(f"{ns} has no admin: its requests wait on the org's admins.")
    first = [str(rows[0].get("namespace")), str(rows[0].get("subject"))]
    for verb in _DECISIONS:
        command = cli_output.printed_command(["loom", "namespace", verb, *first], session)
        lines.append(f"{verb.capitalize()} one: {command}")
    return "\n".join(lines)


def _requests(args: argparse.Namespace, base_url: str | None) -> int:
    async def go() -> tuple[str, dict[str, Any]]:
        # The op names no namespace: the org is `--org`, else the token's (`take_identity`).
        bare = argparse.Namespace(**{**vars(args), "namespace": ""})
        async with _session(bare, base_url) as agent:
            return agent.org, await pending_requests(agent)

    org, answer = asyncio.run(go())
    if args.json:
        print(_json(answer))
    else:
        _say(render_requests(org, request_rows(answer), cli_output.session_words(args)), answer)
    return 0


def render_decided(answer: Mapping[str, Any], action: str, namespace: str) -> str:
    """What a `grants.approve` answer that decided a request says."""
    who, ns, role = (_line(v) for v in (answer.get("subject"), namespace, answer.get("role")))
    if action == "approve":
        return f"Approved: {who} holds {role} on {ns}."
    return f"Denied {who}'s request for {role} on {ns}."


def _decide(args: argparse.Namespace, base_url: str | None) -> int:
    body: dict[str, Any] = {"subject": args.subject, "decision": _DECISIONS[args.action]}
    if getattr(args, "role", None):
        body["role"] = args.role
    answer = _ask(args, base_url, DECIDE_OP, body)
    # A request is decided when the answer names its role; with none, no request waited.
    decided = bool(answer.get("role"))
    if args.json:
        print(_json(answer))
    elif decided:
        _say(render_decided(answer, args.action, args.namespace), answer)
    else:
        listing = cli_output.printed_command(
            ["loom", "namespace", "requests"], cli_output.session_words(args)
        )
        print(
            f"loom namespace {args.action}: no request of {_line(args.subject)} waits on "
            f"{_line(args.namespace)}; nothing changed (`{listing}` lists the requests)",
            file=sys.stderr,
        )
    return 0 if decided else 1


_RUNNERS: dict[str, Callable[[argparse.Namespace, str | None], int]] = {
    "list": _list,
    "show": _show,
    "set": _set,
    "tune": _tune,
    "take-up": _take_up,
    "join": _join,
    "requests": _requests,
    "approve": _decide,
    "deny": _decide,
}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom namespace <action>`: prints its text and returns the exit code. A
    mistake in the command line that an action finds is exit 2 before any change is sent;
    a request that fails raises, as every command's does."""
    try:
        return _RUNNERS[args.action](args, base_url)
    except _Usage as e:
        print(f"loom namespace {args.action}: {e}", file=sys.stderr)
        return 2
