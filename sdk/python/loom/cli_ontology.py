"""`loom ontology`: list, read and edit a namespace's team vocabulary, its terms: an entity
type, a relation or an attribute, each with its description, usage notes, aliases, code
refs and, for an entity type, its parent type, and for a relation, whether it is
transitive.

  loom ontology list --namespace billing
  loom ontology list --kind entity_type --tree --namespace billing
  loom ontology list --kind entity_type --counts --namespace billing
  loom ontology show customer --namespace billing
  loom ontology set customer --usage-notes "Excludes test accounts (is_test)." \\
      --add-code-ref acme/billing:models/customer.py#Customer --namespace billing
  loom ontology set microservice --parent service --namespace billing --apply
  loom ontology retire customer --namespace billing --apply
  loom ontology restore customer --namespace billing --apply
  loom ontology hide blocks --namespace billing --apply
  loom ontology set caused_by --memory-facts --namespace billing --apply
  loom ontology verbs --namespace billing
  loom ontology closure depends_on --from checkout --namespace billing
  loom ontology stale --namespace billing
  loom ontology confirm customer --seen 3f2a9c1e0b7d --note "still the paying account" \\
      --namespace billing
  loom ontology try "Why is the invoice total off?" --file models/invoice.py
  loom ontology export --namespace billing -o ontology.yaml
  loom ontology apply ontology.yaml --base base.yaml --take-file customer --namespace billing
  loom ontology apply ontology.yaml --source acme/shop:ontology.yaml --commit 3f2a1c9e4b7d \\
      --namespace billing --apply
  loom ontology applied --source acme/shop:ontology.yaml --json --namespace billing
  loom ontology starters
  loom ontology apply --starter engineering --pending --namespace billing --apply
  loom ontology accept service microservice --namespace billing --apply
  loom ontology accept --source starter:engineering@1 --namespace billing --apply
  loom ontology retire service --with-subtypes --namespace billing --apply

`list` prints one line per term: KIND (the value --kind takes), NAME, STATUS (accepted,
pending, retired, rejected for a retired term that was never accepted, or hidden for a
seed relation hidden in the namespace), ORIGIN (namespace for the namespace's own term,
seed for a relation Loom ships, seed copy where the namespace sets its relation fields),
PARENT (an entity type's parent type), MEMORY_FACTS (for a seed relation, whether memory
facts use its aliases and inverse here), DELIVERED (whether agents are told the term when
its name or code comes up: accepted, with usage notes or code refs), REFS, the code refs
you can read with the others counted as hidden, STATE: possibly stale when code a ref
points at was renamed, changed or removed since the term was accepted or last confirmed,
waiting while a new ref waits for its first check, else current (not resolved is added,
for an admin, while a ref's code could not be found), and WARN, the number of the term's
warnings, which `show` prints. Without --status it lists every status; --stale lists the
possibly stale terms only; --tree lists each entity type under its parent type, its NAME
indented. --counts adds ENTITIES after STATE: about how many entities each accepted entity
type holds, each entity counted under the type most of its memories give it; when the
server could not count them, ENTITIES shows - and standard error says so.

An entity type may name a parent type, an entity type of the namespace it is a kind of
(`set --parent`; `--no-parent` makes it top-level): a relation whose endpoint types name
the parent type takes it too, and agents read "a kind of" the parent type in its line. At
most 3 parent types stand above a type, an accepted type takes an accepted parent type,
and a type that is the parent type of another is retired only once that one has another
parent type or is retired.

Every namespace inherits Loom's seed relations. `hide` turns one off in the namespace and
`unhide` turns it back on; `follow` drops the namespace's copy of its relation fields, so
the seed's apply again. `set --memory-facts` has memory facts use a seed relation, so that
facts stored under its aliases and inverse read as the relation; `--no-memory-facts` stops
it and `--inherit-memory-facts` returns to the seed's default, not used. A seed relation
is hidden, never retired, and a decision relation (decided_in, supersedes, restates,
revises) is never hidden.

`verbs` lists the verbs the namespace's facts store that no term of its vocabulary holds,
as stored (lemmatised), with how many facts and memories state each.

`stale` prints each possibly stale term with what changed and the `confirm` command that
records it still holds, with a --seen for each commit you read the change at. `confirm`
re-baselines the changed refs at those commits; the server refuses it while a ref is
Missing or changed at a commit you did not pass, and a namespace admin runs it.

A term is found by its name or an alias with case, `-`, `_`, spaces, CamelCase and
plurals folded, so `show Customers` finds `customer`. Where
several terms of one kind answer, the one whose name is written exactly as given is
taken, else the accepted one, else the latest; the others are named on standard error.
Without --kind, a name of one kind takes that kind, and `set` of a name no term has adds
an entity type.

A code ref is `<repo>:<path>#<Symbol>`: the repository as --repo takes it (owner/name, a
remote, an id or a code namespace; left out when the namespace has one repository), the
path from the repository root, and the symbol, left out for a whole file. The server
checks each new ref against the code index of a repository you can read.

`try` prints what agents would be told for a prompt, and with --file then for opening
that file: the exact text, the terms in it and the terms the prompt names but does not
deliver, with why. It reads no memory, so a governed definition that wins over a term
without code refs is not shown.

`export` writes the namespace's vocabulary as a loom-ontology/1 file (YAML, or JSON with
--format json) to -o FILE or standard output, and on standard error how many terms it
holds, what it leaves out (code refs in repositories you cannot read, counted and never
named, and terms this server cannot read) and, for a document past the 2 MiB a plan
reads, that it applies back in parts. --with-meta adds each term's meta (sha256,
updated_at, changed_by, source), which changes with every write to the term in Loom: leave
it off for a file a repository keeps.

`apply` reads a loom-ontology/1 file (FILE, or `-` for standard input; JSON for a `.json`
file or input that starts with `{`, else YAML) and prints what applying it would change:
`ACTION  KIND/NAME  CONSEQUENCE` for each term it adds, changes, retires, follows, hides,
shows, keeps or refuses (--all adds the unchanged ones), under a change or a conflict
one line per field with its value in the base, in Loom (with who changed it, and when)
and in the file, under a conflict the --take-file and --keep-loom flags that resolve it,
then the count of each action (`Add 2 · Change 1 · Refused 0 · 40 same`). --base names
the version of the file Loom last applied: a field changed in Loom alone keeps Loom's
value, and one changed in both is a conflict. --prune also retires terms the file does
not hold (with --base, only the ones the base held). With --source it prints the
version of that file the namespace last applied. --apply then applies exactly what the
plan printed, records --source and --commit unless --only or a skipped refusal left terms
out (said on standard error), and prints what changed; --skip-refused leaves refused
terms out and names them on standard error. A TERM is NAME or KIND/NAME;
a bare NAME takes the kind of the plan's row of that name.

`starters` prints each starter vocabulary Loom ships: `engineering@1  Engineering  15
terms`, its summary, then its term names. `apply --starter NAME[@VERSION]` plans one in
place of FILE, the latest version without @VERSION, and prints the version it planned: it
adds the terms the namespace does not hold and keeps every term it holds, so it takes no
--base, --prune, --source or --commit, and each term it adds records the starter as its
source (`starter:engineering@1`). With --pending its own terms are added pending, while
a starter's seed relations (engineering's caused_by and member_of) are added accepted: a
pending one would turn the seed relation off for links.

`applied` prints the version of each file the namespace last applied (`SOURCE  COMMIT
AT  BY`), --source one; nothing recorded prints so and exits 0, and a list that could not
read them exits 1.

`accept` accepts pending terms in one apply, so a pending entity type and its pending
parent type are accepted together; `accept --source LABEL` accepts every pending term an
apply recorded as LABEL, such as starter:engineering@1. `retire --with-subtypes` retires
an entity type with every live subtype below it, and `--detach-subtypes` makes its
subtypes top-level and retires it, in one apply. Each keeps every term's recorded source
and prints the plan's rows without --apply.

`set`, `retire`, `restore`, `hide`, `unhide` and `follow` print what they would change
and send nothing without --apply; `set` also prints the line agents would read for the
term as edited, whether saving a seed relation copies it, and fails as --apply would on a
code ref the server refuses. `set` re-sends the stored description, cardinality and
status (a seed relation's status only with --status), so editing a pending term's notes
keeps it pending; --code-ref and --alias replace a list, --add-... and --remove-... change
the stored one, and --no-code-refs and --no-aliases clear it (refs in repositories you
cannot read are kept). `retire` of a pending term rejects it, and `restore` brings a
rejected term back as pending and any other retired term back as accepted. With --apply
each saves only over the term as it read it: a term someone changed or added since is
refused, naming who and when, and a save that would leave the term as it stands changes
nothing.

`closure` follows one relation the namespace marks transitive from an entity, in one
direction, through the facts recorded in memories, and prints each entity reached with
the chain of facts behind it. An alias of the relation walks as its name does, and its
inverse walks the relation's facts the other way. Each arrow names the relation as the
closure serves its fact, the verb's name for an alias, and a fact stored under the
inverse is written as the closure reads it, its arrow naming the inverse:
`cart -depends_on (read from needed_by)-> pricing` for `pricing needed_by cart`.

`--json` prints the operation's answer: the term as listed for `show`, the document in
`document` for `export`, the starters for `starters`, the plan for `apply`, `accept` and
`retire` with a subtypes flag without --apply and the apply's answer with it, the `files`
list for `applied` (with --source its one file, or null), for a run without --apply
`{"register_ontology": <the body --apply sends>}`, with `preview` (the try answer for the
term, null from a server that cannot try one), `preview_without` (the fields a server a
release behind could not try, which the preview leaves out; absent when none) and `new`
for `set`, and for `stale` `{"namespace": ..., "terms": [...]}`, each term as listed with
its `confirm_command`, or null and the `confirm_refusal` that says why the server would
refuse it.

Exit 0 when the command did what it printed, a run without --apply, a save that changes
nothing and a prompt that delivers nothing included; 1 when the server refused or did not
apply the call, a plan holds a refused term (without --skip-refused) or an unresolved
conflict, the term changed after it was read, no term has the name, or the listing
could not read every code ref a code ref change sends back, a run without --apply
included; 2 for a usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import difflib
import json
import math
import re
import sys
import textwrap
from collections.abc import Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any

from loom import _checkout, cli_output
from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_curator import _line, _session, _session_options
from loom.cli_docs_marks import COMMIT_CHARS, known_roles
from loom.cli_facts import relation_cell
from loom.cli_person import ago
from loom.errors import (
    NotAppliedError,
    NotFound,
    Overloaded,
    PreconditionFailed,
    RateLimited,
    ValidationError,
)

LIST_OP = "namespace.list_ontology"
REGISTER_OP = "namespace.register_ontology"
SET_INHERITED_OP = "namespace.set_inherited_ontology"
VERBS_OP = "namespace.ontology_verbs"
CONFIRM_OP = "namespace.confirm_ontology"
TRAVERSE_OP = "facts.traverse"
TRY_OP = "namespace.try_ontology"
EXPORT_OP = "namespace.export_ontology"
PLAN_OP = "namespace.plan_ontology"
APPLY_OP = "namespace.apply_ontology"
# The most bytes of a document a plan or an apply reads (the server's
# `ontology_doc.MAX_BYTES`): an export past it applies back in parts.
PLAN_MAX_BYTES = 2 * 1024 * 1024
STARTERS_OP = "namespace.list_ontology_starters"
KINDS = ("entity_type", "relation_verb", "attribute")
# A kind as a person reads it, with its article.
KIND_WORD = {"entity_type": "entity type", "relation_verb": "relation", "attribute": "attribute"}
_ARTICLE = {"entity_type": "an", "relation_verb": "a", "attribute": "an"}
# The status words the command takes and prints, and the wire's.
_WIRE_STATUS = {"accepted": "accepted", "pending": "pending", "retired": "tombstoned"}
# The characters of a description the extraction prompt shows.
_DESCRIPTION_SHOWN = 160
_HEADER = (
    "KIND",
    "NAME",
    "STATUS",
    "ORIGIN",
    "PARENT",
    "MEMORY_FACTS",
    "DELIVERED",
    "REFS",
    "STATE",
    "WARN",
)
# The action `set_inherited_ontology` takes for each command, and the flag of each
# memory-facts action.
_INHERITED_ACTION = {"hide": "hide", "unhide": "show", "follow": "follow"}
_MEMORY_FACTS_FLAG = {
    "use_for_memory_facts": "--memory-facts",
    "stop_using_for_memory_facts": "--no-memory-facts",
    "inherit_memory_facts": "--inherit-memory-facts",
}
# What --apply did, and what a change the term already had says.
_INHERITED_DONE = {
    "hide": "Hid {name} in {namespace}.",
    "show": "{name} shows again in {namespace}.",
    "follow": "{namespace} follows the seed's {name} again.",
    "use_for_memory_facts": "{name} is used for memory facts in {namespace}.",
    "stop_using_for_memory_facts": "{name} is no longer used for memory facts in {namespace}.",
    "inherit_memory_facts": "{namespace} takes {name}'s memory-facts use from the seed again.",
}
_INHERITED_SAME = {
    "hide": "{name} is already hidden in {namespace}; nothing changed",
    "use_for_memory_facts": (
        "{name} is already used for memory facts in {namespace}; nothing changed"
    ),
    "stop_using_for_memory_facts": (
        "{name} is already not used for memory facts in {namespace}; nothing changed"
    ),
    "inherit_memory_facts": (
        "{namespace} already inherits {name}'s memory-facts use from the seed; nothing changed"
    ),
}
# A refusal that leaves nothing to do, as the command words it.
_INHERITED_NOTHING = {
    "not_hidden": "{name} is not hidden in {namespace}; nothing to unhide",
    "not_copied": "{namespace} does not keep a copy of {name}; nothing to follow",
}
# The command that does to the namespace's own term what each action would do to a seed
# relation: the server's refusal names the register op instead.
_OWN_TERM_COMMAND = {"hide": "retire", "show": "restore"}
_OLDER_SERVER_INHERITED = (
    "this server does not support hiding, showing or following inherited terms yet; "
    "try again after the upgrade"
)
_OLDER_SERVER_MEMORY_FACTS = (
    "this server does not support choosing the relations memory facts use yet; "
    "try again after the upgrade"
)
_OLDER_SERVER_VERBS = "this server cannot list stored verbs yet; try again after the upgrade"
_VERBS_MAX = 50
_REFS_UNREAD = (
    "the server could not read every code ref the term stores, so a code ref change "
    "could drop the ones it hid; try again when it can"
)
# A ref's state and change as a person reads them, the dashboard's words.
STATE_WORD = {
    "pending": "waiting for a check",
    "current": "current",
    "renamed": "renamed",
    "changed": "changed",
    "missing": "missing",
    "unresolved": "not resolved",
}
CHANGE_WORD = {
    "signature": "signature change",
    "members": "member change",
    "columns": "column change",
}
_STALE = ("renamed", "changed", "missing")
ONTOLOGY_TEXT = {
    "cli.ontology_needs_admin": "confirming this needs admin on {namespace}; ask an admin of it",
    "cli.ontology_missing": (
        "Code ref {ref} is Missing; remove or replace it first: edit it in Structure, or run "
        "`{command}`."
    ),
    "cli.ontology_hidden": (
        "A changed ref is in a repository you cannot read; an admin who can read it confirms it."
    ),
    "cli.ontology_still_stale": (
        "{name} is still possibly stale: editing keeps a Changed ref's flag; read the change "
        "with `{show}` and confirm it."
    ),
}
# Seconds a confirm waits before its one retry when the server names none.
_BUSY_WAIT_S = 10.0
# The fields of a register body that make the line a try of the term renders.
_TRY_FIELDS = (
    "kind",
    "name",
    "status",
    "description",
    "usage_notes",
    "code_refs",
    "transitive",
    "aliases",
    "parent_type",
)
# The fields of a try a server a release behind refuses, which `set` asks again without.
_TRY_NEWER = ("parent_type",)
_TRY_OLDER = "this server cannot try a parent type yet: the line leaves it out"
# Why agents would not be told a term, as the try answer's `why` says it.
_NOT_DELIVERED = {
    "pending": "it is pending; accept it",
    "retired": "it is retired",
    "no_notes_or_refs": "it has no usage notes or code refs",
    "delivery_off": "delivery is off on this server",
    "over_cap": "it is past the delivery limit (vocabulary_entries_max)",
    "over_budget": "its line is longer than a prompt's block holds",
}
# A term a prompt names but does not deliver, in a few words.
_LEFT_OUT = {
    "common_word_guard": "common word",
    "over_budget": "over the budget",
    "entry_cap": "past the 5-term limit",
}
_DELIVERY_OFF = "Delivery is off on this server (vocabulary_section_tokens is 0)"
_NO_TRY = "this server cannot try a prompt yet"
_OLDER_SERVER_ALIASES = (
    "this server cannot store an entity type's aliases yet; try again after the upgrade"
)
_OLDER_SERVER_CLOSURE = "this server cannot follow one relation yet"
_OLDER_SERVER_CONFIRM = "this server cannot confirm a term yet; try again after the upgrade"
_OLDER_SERVER_FILES = "this server does not support ontology files yet; try again after the upgrade"
_OLDER_SERVER_STARTERS = (
    "this server does not support starter vocabularies yet; try again after the upgrade"
)
# The prefix of the source a starter's terms record, `starter:engineering@1`.
_STARTER_SOURCE = "starter:"
# The width `starters` wraps a starter's term names at.
_STARTER_NAMES_WIDTH = 100
# facts.traverse's bound on max_nodes.
_NODES_MAX = 5000
_CLOSURE_HELP = (
    "Follows one transitive relation through the facts recorded in memories, not code\n"
    "imports: for code dependencies use code.impact or code.callers."
)


class _Stop(Exception):
    """A command that ends with `why` on standard error and the exit `code`: 2 for a
    command line the parser took that cannot run, 1 for a term that is not there or a
    refusal the command words itself, 0 for nothing to do."""

    def __init__(self, code: int, why: str) -> None:
        super().__init__(why)
        self.code, self.why = code, why


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "ontology",
        help="list, read and edit a namespace's team vocabulary terms",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    listing = _action(actions, "list", "one line per term")
    listing.add_argument("--kind", choices=KINDS, metavar="KIND", help=_KIND_HELP)
    statuses = listing.add_mutually_exclusive_group()
    statuses.add_argument(
        "--status", choices=tuple(_WIRE_STATUS), help=_STATUS_HELP + " (default: every status)"
    )
    statuses.add_argument(
        "--retired",
        dest="status",
        action="store_const",
        const="retired",
        help="only retired and rejected terms: --status retired",
    )
    statuses.add_argument(
        "--hidden",
        dest="status",
        action="store_const",
        const="hidden",
        help="only the seed relations hidden in the namespace",
    )
    listing.add_argument("--stale", action="store_true", help="only the possibly stale terms")
    listing.add_argument(
        "--tree",
        action="store_true",
        help="each entity type under its parent type, its NAME indented (not with --json)",
    )
    listing.add_argument(
        "--counts",
        action="store_true",
        help="an ENTITIES column: about how many entities each accepted entity type holds",
    )
    show = _action(actions, "show", "every field of one term")
    _name_arguments(show, "the term, or KIND/NAME")
    setting = _action(actions, "set", "add a term or change its fields; a dry run without --apply")
    _name_arguments(setting, "the term; a name no term has adds one")
    _set_arguments(setting)
    add_apply_flags(setting, sends="register the term")
    _action(actions, "stale", "each possibly stale term, what changed and how to confirm it")
    confirm = _action(actions, "confirm", "record that a possibly stale term still holds")
    _name_arguments(confirm, "the term")
    confirm.add_argument(
        "--seen",
        action="append",
        required=True,
        metavar="COMMIT",
        help="a commit you read a change at, as `stale` prints it; one per changed ref",
    )
    confirm.add_argument(
        "--note", default="", metavar="TEXT", help="why it still holds, at most 300 characters"
    )
    retiring = _action(
        actions, "retire", "retire a term, or reject a pending one; a dry run without --apply"
    )
    _name_arguments(retiring, "the term")
    subtypes = retiring.add_mutually_exclusive_group()
    subtypes.add_argument(
        "--with-subtypes",
        action="store_true",
        help="an entity type: retire every live subtype below it too, in one apply",
    )
    subtypes.add_argument(
        "--detach-subtypes",
        action="store_true",
        help="an entity type: make its subtypes top-level, then retire it, in one apply",
    )
    add_apply_flags(retiring, sends="retire the term")
    for verb, help, sends in (
        ("restore", "bring a retired or rejected term back", "restore the term"),
        ("hide", "turn a seed relation off in the namespace", "hide the term"),
        ("unhide", "turn a hidden seed relation back on", "show the term"),
        ("follow", "drop the namespace's copy of a seed relation's fields", "follow the seed"),
    ):
        action = _action(actions, verb, f"{help}; a dry run without --apply")
        _name_arguments(action, "the term")
        add_apply_flags(action, sends=sends)
    verbs = _action(actions, "verbs", "verbs facts store that the vocabulary does not hold")
    verbs.add_argument(
        "--limit",
        type=int,
        choices=range(1, _VERBS_MAX + 1),
        default=20,
        metavar="N",
        help=f"the most verbs listed, most memories first, up to {_VERBS_MAX} (default: 20)",
    )
    _closure_arguments(
        _action(
            actions,
            "closure",
            "what one transitive relation reaches from an entity, with the facts behind each",
            description=f"{_CLOSURE_HELP}\n\n{__doc__}",
        )
    )
    trying = _action(actions, "try", "what agents are told for a prompt, then a file read")
    trying.add_argument("prompt", nargs="?", default="", metavar="PROMPT", help="the prompt")
    trying.add_argument(
        "--file", default="", metavar="PATH", help="a repository-relative path an agent opens"
    )
    trying.add_argument(
        "--repo",
        default="",
        metavar="R",
        type=_checkout.without_user_info,
        help="the repository of --file (default: the namespace's one repository you can read)",
    )
    exporting = _action(actions, "export", "the vocabulary as a loom-ontology/1 file")
    exporting.add_argument(
        "--format",
        choices=("yaml", "json"),
        default="yaml",
        help="the file's format (default: yaml)",
    )
    exporting.add_argument(
        "--with-meta",
        action="store_true",
        help="add each term's meta, Loom's version of it; it changes with every write to the "
        "term in Loom, so leave it off for a file a repository keeps",
    )
    exporting.add_argument(
        "-o",
        "--output",
        default="",
        metavar="FILE",
        help="write the file to FILE (default: standard output)",
    )
    _apply_arguments(
        _action(actions, "apply", "plan a loom-ontology/1 file or a starter; apply it with --apply")
    )
    _action(actions, "starters", "the starter vocabularies apply --starter adds")
    applied = _action(actions, "applied", "the version of each file the namespace last applied")
    applied.add_argument(
        "--source", default="", metavar="LABEL", help="only the file an apply recorded as LABEL"
    )
    _accept_arguments(
        _action(actions, "accept", "accept pending terms in one apply; a dry run without --apply")
    )


def _accept_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("names", nargs="*", metavar="NAME", help="a pending term, or KIND/NAME")
    p.add_argument("--kind", choices=KINDS, metavar="KIND", help=_KIND_HELP)
    p.add_argument(
        "--source",
        default="",
        metavar="LABEL",
        help="every pending term an apply recorded as LABEL, such as starter:engineering@1, in "
        "place of NAME",
    )
    add_apply_flags(p, sends="accept the terms")


def _apply_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "file",
        nargs="?",
        default="",
        metavar="FILE",
        help="the loom-ontology/1 file, or - for standard input",
    )
    p.add_argument(
        "--starter",
        type=_starter_ref,
        metavar="NAME[@VERSION]",
        help="plan a starter vocabulary `starters` lists in place of FILE (default version: the "
        "latest)",
    )
    p.add_argument(
        "--base",
        default="",
        metavar="FILE",
        help="the version of the file Loom last applied, in the file's format: a term changed "
        "in Loom and in the file since then is a conflict, and one changed in Loom alone keeps "
        "Loom's values",
    )
    p.add_argument(
        "--create-only", action="store_true", help="add terms; never change one Loom holds"
    )
    p.add_argument(
        "--prune",
        action="store_true",
        help="also retire terms not in the file (with --base: only terms the base listed)",
    )
    p.add_argument(
        "--take-file",
        dest="resolve",
        action="append",
        type=lambda t: ("take_file", t),
        metavar="TERM",
        help="resolve TERM's conflict with the file's values; repeat for each term",
    )
    p.add_argument(
        "--keep-loom",
        dest="resolve",
        action="append",
        type=lambda t: ("keep_loom", t),
        metavar="TERM",
        help="keep Loom's values of TERM; the later of --take-file and --keep-loom wins",
    )
    p.add_argument(
        "--only", action="append", metavar="TERM", help="apply only TERM; repeat for each term"
    )
    p.add_argument(
        "--retarget",
        action="store_true",
        help="allow --prune when the file was exported from another namespace",
    )
    p.add_argument(
        "--source",
        default="",
        metavar="LABEL",
        help="the file's label, such as acme/shop:ontology.yaml, recorded with the apply",
    )
    p.add_argument(
        "--commit", default="", metavar="SHA", help="the file's commit, recorded with --source"
    )
    p.add_argument(
        "--skip-refused",
        action="store_true",
        help="leave refused terms out and apply the rest; a conflict still stops",
    )
    p.add_argument("--pending", action="store_true", help="add new terms as pending")
    p.add_argument("--all", action="store_true", help="print every row, unchanged ones too")
    add_apply_flags(p, sends="apply the file as planned")


def _starter_ref(text: str) -> str:
    """A starter as the server takes it, NAME or NAME@VERSION; any other text is a usage
    error, so a refusal of the plan is never about how the starter was written."""
    if not re.fullmatch(r"[a-z]+(@[0-9]+)?", text):
        raise argparse.ArgumentTypeError(
            f"{text!r} is not NAME or NAME@VERSION, such as engineering or engineering@1"
        )
    return text


_KIND_HELP = "the term's kind as KIND prints it: entity_type, relation_verb or attribute"
_STATUS_HELP = (
    "accepted, pending or retired (retired: retired and rejected terms, which the wire "
    "calls tombstoned)"
)


def _action(
    actions: Any, name: str, help: str, *, description: str | None = __doc__
) -> argparse.ArgumentParser:
    p: argparse.ArgumentParser = actions.add_parser(
        name,
        help=help,
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", metavar="NS", help="the namespace (default: the session's)")
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)
    return p


def _name_arguments(p: argparse.ArgumentParser, help: str) -> None:
    p.add_argument("name", metavar="NAME", help=help)
    p.add_argument("--kind", choices=KINDS, metavar="KIND", help=_KIND_HELP)


def split_term(name: str, kind: str | None) -> tuple[str | None, str]:
    """(kind, name) a term argument names: with no `--kind`, KIND/NAME split at its first
    `/` when the part before it is a kind, since an entity type's name may hold a `/`;
    else `kind` and the whole argument."""
    prefix, slash, rest = name.partition("/")
    if not kind and slash and prefix in KINDS:
        return prefix, rest
    return kind, name


def _set_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--description",
        metavar="TEXT",
        help="what the name means; the extraction prompt shows its first 160 characters",
    )
    p.add_argument(
        "--usage-notes",
        metavar="TEXT",
        help='operational facts about the term, at most 300 characters; "" clears them',
    )
    refs = p.add_argument_group("code refs, each <repo>:<path>#<Symbol>")
    refs.add_argument("--code-ref", action="append", metavar="REF", help="replace the refs")
    refs.add_argument("--add-code-ref", action="append", metavar="REF", help="add a ref")
    refs.add_argument("--remove-code-ref", action="append", metavar="REF", help="remove a ref")
    refs.add_argument("--no-code-refs", action="store_true", help="clear the refs you can read")
    aliases = p.add_argument_group(
        "aliases: other names of the term",
        "Of an entity type, delivery, extraction and filters accept them. Of a relation, "
        "upstream spellings stored under it.",
    )
    aliases.add_argument("--alias", action="append", metavar="ALIAS", help="replace the aliases")
    aliases.add_argument("--add-alias", action="append", metavar="ALIAS", help="add an alias")
    aliases.add_argument(
        "--remove-alias", action="append", metavar="ALIAS", help="remove a stored alias"
    )
    aliases.add_argument("--no-aliases", action="store_true", help="clear the aliases")
    parent = p.add_mutually_exclusive_group()
    parent.add_argument(
        "--parent",
        metavar="TYPE",
        help="an entity type only: the entity type it is a kind of",
    )
    parent.add_argument(
        "--no-parent",
        dest="parent",
        action="store_const",
        const="",
        help="an entity type only: make it a top-level type",
    )
    flag = p.add_mutually_exclusive_group()
    flag.add_argument(
        "--transitive",
        dest="transitive",
        action="store_const",
        const=True,
        help="a relation only: A r B and B r C imply A r C",
    )
    flag.add_argument(
        "--no-transitive",
        dest="transitive",
        action="store_const",
        const=False,
        help="not transitive",
    )
    p.add_argument(
        "--status",
        choices=tuple(_WIRE_STATUS),
        help=_STATUS_HELP + " (default: the stored status; accepted for a new term)",
    )
    use = p.add_mutually_exclusive_group()
    for option, action, help in (
        ("--memory-facts", "use_for_memory_facts", "a seed relation only: memory facts use it"),
        (
            "--no-memory-facts",
            "stop_using_for_memory_facts",
            "a seed relation only: memory facts stop using it",
        ),
        (
            "--inherit-memory-facts",
            "inherit_memory_facts",
            "a seed relation only: memory facts use it as the seed's default says (not used)",
        ),
    ):
        use.add_argument(option, dest="memory_facts", action="store_const", const=action, help=help)


def _nodes_max(text: str) -> int:
    value = int(text)
    if not 1 <= value <= _NODES_MAX:
        raise argparse.ArgumentTypeError(f"between 1 and {_NODES_MAX}")
    return value


def _closure_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "relation",
        metavar="RELATION",
        help="a relation marked transitive, an alias of it, or its inverse, which walks the "
        "other way",
    )
    p.add_argument(
        "--from", dest="seed", metavar="ENTITY", required=True, help="the entity to start at"
    )
    p.add_argument(
        "--direction",
        choices=("out", "in"),
        default="out",
        help="out: what ENTITY reaches; in: what reaches ENTITY (default: out)",
    )
    p.add_argument(
        "--max-hops", type=int, choices=range(1, 5), metavar="H", help="1 to 4 (default: 4)"
    )
    p.add_argument(
        "--max-nodes",
        type=_nodes_max,
        metavar="N",
        help=f"the most entities listed, up to {_NODES_MAX} (default: 400)",
    )
    p.add_argument("--as-of", metavar="TIME", help="follow only the facts valid at that time")


def status_word(entry: Mapping[str, Any]) -> str:
    """The status a person reads: a tombstoned term is hidden (a seed relation), retired,
    or rejected when it was never accepted."""
    status = str(entry.get("status") or "")
    if entry.get("hidden"):
        return "hidden"
    if status != "tombstoned":
        return status
    return "rejected" if entry.get("rejected") else "retired"


def _origin_cell(entry: Mapping[str, Any]) -> str:
    """namespace, seed or seed copy; '-' from a server that does not say."""
    origin = str(entry.get("origin") or "-")
    return f"{_line(origin)} copy" if entry.get("copy_of") else _line(origin)


def _memory_facts_cell(entry: Mapping[str, Any]) -> str:
    """yes or no for a seed relation; '-' for another term."""
    used = entry.get("memory_facts")
    return "-" if used is None else "yes" if used else "no"


def _parent_cell(entry: Mapping[str, Any]) -> str:
    return _line(entry.get("parent_type")) if entry.get("parent_type") else "-"


def _warn_cell(entry: Mapping[str, Any]) -> str:
    return str(len(entry.get("warnings") or ())) if entry.get("warnings") else "-"


def _kind_word(kind: object) -> str:
    return KIND_WORD.get(str(kind), str(kind))


def _refs_cell(entry: Mapping[str, Any]) -> str:
    shown, hidden = len(entry.get("code_refs") or ()), int(entry.get("code_refs_hidden") or 0)
    if not shown and not hidden:
        return "-"
    return f"{shown} (+{hidden} hidden)" if hidden else str(shown)


def _state_cell(entry: Mapping[str, Any]) -> str:
    """possibly stale, else waiting while a ref waits for its first check, else current;
    not resolved added where a ref's code could not be found; - with no ref you can read
    and none stale."""
    states = {str(r.get("state")) for r in entry.get("refs") or () if isinstance(r, Mapping)}
    words = []
    if entry.get("possibly_stale"):
        words.append("possibly stale")
    elif "pending" in states:
        words.append("waiting")
    elif states - {"unresolved"}:
        words.append("current")
    if "unresolved" in states:
        words.append("not resolved")
    return ", ".join(words) or "-"


def _delivered_cell(entry: Mapping[str, Any]) -> str:
    """yes or no; '-' from a server that does not say."""
    if "delivered" not in entry:
        return "-"
    return "yes" if entry["delivered"] else "no"


def tree_order(
    entries: Sequence[Mapping[str, Any]],
) -> list[tuple[int, Mapping[str, Any]]]:
    """`entries` with each entity type right after its parent type, the types under one
    parent type by name, and how many parent types stand above each among them; the other
    kinds, and the top-level types, keep their place. A type whose parent type is not
    listed is top-level here, and so is the first listed type of a loop of parent types, in
    its place among the entity types. The dashboard's Structure list nests its types the
    same way (`treeOrder`, frontend/src/views/structure/treeOrder.ts), over its own order of
    the rows, pending first, where the list here keeps the server's kind and name order."""
    types = {str(e.get("name")): e for e in entries if e.get("kind") == "entity_type"}

    def parent_of(name: str) -> str:
        parent = str(types[name].get("parent_type") or "")
        return parent if parent != name and parent in types else ""

    children: dict[str, list[str]] = {}
    for name in sorted(types):
        if parent := parent_of(name):
            children.setdefault(parent, []).append(name)
    # The types on a loop of parent types: a walk up from one comes back to it. Each type
    # has one parent type, so every type is walked once.
    looped: set[str] = set()
    walked: set[str] = set()
    for start in types:
        path: list[str] = []
        at = start
        while at and at not in walked:
            walked.add(at)
            path.append(at)
            at = parent_of(at)
        if at in path:
            looped.update(path[path.index(at) :])
    placed: set[str] = set()
    ordered: list[tuple[int, Mapping[str, Any]]] = []

    def under(name: str, depth: int) -> None:
        placed.add(name)
        ordered.append((depth, types[name]))
        for child in children.get(name, ()):
            if child not in placed:
                under(child, depth + 1)

    for e in entries:
        name = str(e.get("name"))
        if e.get("kind") != "entity_type":
            ordered.append((0, e))
        elif name not in placed and (not parent_of(name) or name in looped):
            under(name, 0)
    return ordered


# The line a list with --counts prints on standard error when the server could not count,
# and where its ENTITIES column goes: after STATE.
COUNTS_UNREAD = "Could not count entities per type."
_ENTITIES_AT = _HEADER.index("STATE") + 1


def _entities_cell(entry: Mapping[str, Any], counts: object) -> str:
    """About how many entities an accepted entity type holds, by `counts`, the answer's
    `type_counts`; - for another term, or when the server could not count."""
    if not isinstance(counts, Mapping) or entry.get("kind") != "entity_type":
        return "-"
    n = counts.get(str(entry.get("name")))
    return f"about {n}" if isinstance(n, int) else "-"


def render_list(
    answer: Mapping[str, Any], *, stale: bool = False, tree: bool = False, counts: bool = False
) -> str:
    """The table, then what keeps the namespace's terms from agents, when the answer's
    `delivery` says so; with `tree`, the entity types in `tree_order`, each NAME indented
    two spaces a parent type above it; with `counts`, an ENTITIES column after STATE."""
    entries = [e for e in answer.get("entries") or () if isinstance(e, Mapping)]
    if stale:
        entries = [e for e in entries if e.get("possibly_stale")]
    if not entries:
        what = "possibly stale term" if stale else "term"
        return f"No {what} in {_line(answer.get('namespace'))}."
    rows = tree_order(entries) if tree else [(0, e) for e in entries]
    header = list(_HEADER)
    if counts:
        header.insert(_ENTITIES_AT, "ENTITIES")
    cells = [header]
    for depth, e in rows:
        row = [
            _line(e.get("kind")),
            "  " * depth + _line(e.get("name")),
            status_word(e),
            _origin_cell(e),
            _parent_cell(e),
            _memory_facts_cell(e),
            _delivered_cell(e),
            _refs_cell(e),
            _state_cell(e),
            _warn_cell(e),
        ]
        if counts:
            row.insert(_ENTITIES_AT, _entities_cell(e, answer.get("type_counts")))
        cells.append(row)
    widths = [max(len(row[i]) for row in cells) for i in range(len(header))]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in cells
    ]
    delivery = answer.get("delivery") or {}
    if delivery.get("enabled") is False:
        lines.append(f"{_DELIVERY_OFF}; an operator turns it on.")
    elif capped := int(delivery.get("capped") or 0):
        lines.append(
            f"{capped} deliverable {'term is' if capped == 1 else 'terms are'} past "
            "vocabulary_entries_max and not delivered; retire some, or ask an operator to "
            "raise the limit."
        )
    lines += [_line(w.get("text")) for w in answer.get("section_warnings") or ()]
    return "\n".join(lines)


def render_show(entry: Mapping[str, Any], confirm: str = "") -> str:
    """Every field of a term that holds a value, one per line under its heading line; each
    code ref with its state and what changed, the last confirmation, and `confirm`, the
    confirm line of a possibly stale term."""
    lines = [f"{_kind_word(entry.get('kind'))} {_line(entry.get('name'))} ({status_word(entry)})"]

    def field(label: str, value: object) -> None:
        if value not in (None, "", [], False):
            lines.append(f"  {label}: {_line(value)}")

    field("description", entry.get("description"))
    field("parent type", entry.get("parent_type"))
    field("usage notes", entry.get("usage_notes"))
    field("aliases", ", ".join(entry.get("aliases") or ()))
    hidden = int(entry.get("code_refs_hidden") or 0)
    if refs := [r for r in entry.get("refs") or () if isinstance(r, Mapping)]:
        lines.append("  code refs:")
        lines += [f"    {line}" for r in refs for line in _ref_lines(r)]
        if hidden:
            lines.append(f"    +{hidden} in repositories you cannot read")
    else:
        shown = ", ".join(entry.get("code_refs") or ())
        if hidden:
            shown = f"{shown} (+{hidden} in repositories you cannot read)".lstrip()
        field("code refs", shown)
    field("last confirmed", _confirmation(refs))
    field("cardinality", entry.get("cardinality"))
    if entry.get("kind") == "relation_verb":
        field("transitive", "yes" if entry.get("transitive") else "")
        field("inverse", entry.get("inverse"))
        field("direction", entry.get("direction"))
        field("authority class", entry.get("authority_class"))
        field("from types", ", ".join(entry.get("from_types") or ()))
        field("to types", ", ".join(entry.get("to_types") or ()))
        attributes = [a.get("name") for a in entry.get("attributes") or () if isinstance(a, dict)]
        field("attributes", ", ".join(map(str, attributes)))
    if entry.get("memory_facts") is not None:
        field("memory facts", "used" if entry["memory_facts"] else "not used")
    # A seed relation the namespace stores no row of has no digest of its own.
    if entry.get("sha256") == "absent":
        lines.append("  origin: Loom's seed vocabulary, not registered in this namespace")
    else:
        if entry.get("origin") == "seed":
            copied = "copied here" if entry.get("copy_of") else "following its fields"
            field("origin", f"Loom's seed vocabulary, {copied}")
        field("changed", f"{entry.get('updated_at')} by {entry.get('created_by') or '-'}")
    for warning in entry.get("warnings") or ():
        field("warning", warning.get("text"))
    if confirm:
        lines.append(f"  {confirm}")
    return "\n".join(lines)


def _ref_lines(ref: Mapping[str, Any]) -> list[str]:
    """A ref with its state and change words, then what changed: where it is now, the
    commit, the signatures or the members before and after."""
    state = str(ref.get("state") or "")
    words = STATE_WORD.get(state, state)
    if change := CHANGE_WORD.get(str(ref.get("change") or "")):
        words += f", {change}"
    lines = [f"{_line(ref.get('ref'))} ({words})"]
    if ref.get("now"):
        lines.append(f"  now: {_line(ref['now'])}")
    if ref.get("commit"):
        lines.append(f"  at commit {_line(str(ref['commit'])[:12])}")
    before, after = ref.get("signature_before") or "", ref.get("signature_now") or ""
    if before != after:
        lines += [f"  - {_line(before)}", f"  + {_line(after)}"]
    was, now = list(ref.get("members_before") or ()), list(ref.get("members_now") or ())
    lines += [f"  - {_line(m)}" for m in was if m not in now]
    lines += [f"  + {_line(m)}" for m in now if m not in was]
    return lines


def _confirmation(refs: Sequence[Mapping[str, Any]]) -> str:
    """The newest confirmation among `refs`: by whom, when, and its note."""
    confirmed = [r for r in refs if r.get("confirmed_at")]
    if not confirmed:
        return ""
    newest = max(confirmed, key=lambda r: str(r["confirmed_at"]))
    said = f"by {newest.get('confirmed_by') or '-'} at {newest['confirmed_at']}"
    return f"{said}: {newest['confirmed_note']}" if newest.get("confirmed_note") else said


def _confirm_argv(entry: Mapping[str, Any], namespace: str) -> list[str] | None:
    """The `loom ontology confirm` words of a possibly stale term, a --seen for each commit
    a readable ref changed at; None where the server would refuse it (`_refusal`)."""
    if _refusal(entry, namespace, []):
        return None
    refs = [r for r in entry.get("refs") or () if r.get("state") in _STALE and r.get("commit")]
    words = ["loom", "ontology", "confirm", str(entry["name"]), "--kind", str(entry["kind"])]
    for commit in dict.fromkeys(str(r["commit"])[:12] for r in refs):
        words += ["--seen", commit]
    return [*words, "--namespace", namespace]


def _refusal(entry: Mapping[str, Any], namespace: str, session: Sequence[str]) -> str:
    """Why the server would refuse to confirm the term: a Missing ref, whose remedy it
    names, or a changed ref in a repository the caller cannot read; "" otherwise."""
    for ref in entry.get("refs") or ():
        if ref.get("state") == "missing":
            remove = ["loom", "ontology", "set", str(entry["name"]), "--kind", str(entry["kind"])]
            remove += ["--remove-code-ref", str(ref["ref"])]
            command = cli_output.printed_command(remove, session, ["--namespace", namespace])
            return ONTOLOGY_TEXT["cli.ontology_missing"].format(
                ref=_line(ref["ref"]), command=command
            )
    if entry.get("stale_hidden"):
        return ONTOLOGY_TEXT["cli.ontology_hidden"]
    return ""


def confirm_line(
    entry: Mapping[str, Any], namespace: str, session: Sequence[str], role: str | None
) -> str:
    """What a reader of a possibly stale term can do: why a confirm would be refused, that
    it needs an admin when the reader's role is known and is not admin, else the confirm
    command; "" for a term that is not possibly stale."""
    if not entry.get("possibly_stale"):
        return ""
    if refused := _refusal(entry, namespace, session):
        return refused
    if role is not None and role != "admin":
        return ONTOLOGY_TEXT["cli.ontology_needs_admin"].format(namespace=_line(namespace))
    argv = _confirm_argv(entry, namespace)
    assert argv is not None  # no refusal
    return cli_output.printed_command(argv[:-2], session, argv[-2:])


async def _role(agent: Any) -> str | None:
    """The caller's role on the agent's namespace when known: None under an admin claim or
    for a role the grants do not show, where the server decides."""
    return (await known_roles(agent, None)).get(agent.namespace)


def _dump(value: object) -> str:
    return json.dumps(value, indent=2, default=str)


def _quoted(text: object) -> str:
    return _line(json.dumps(str(text), ensure_ascii=False))


def _words(name: str) -> str:
    """`name` lower-cased with its separators as spaces: close enough to the server's fold
    to find a typo, which the `names` filter, comparing folded names, does not."""
    return " ".join(re.findall(r"[^\W_]+", name.lower()))


def _kind_of(name: str, given: str | None, terms: Sequence[Mapping[str, Any]]) -> str | None:
    """The kind the command acts on: the one given, else the one kind the terms have;
    None when they have none. Several kinds: a usage error."""
    if given:
        return given
    kinds = list(dict.fromkeys(str(t.get("kind")) for t in terms))
    if len(kinds) > 1:
        named = " and ".join(f"{_ARTICLE.get(k, 'a')} {_kind_word(k)}" for k in kinds)
        raise _Stop(2, f"{_line(name)} is {named}; add --kind")
    return kinds[0] if kinds else None


def _chosen(name: str, terms: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The term `name` reaches among `terms` of one kind: the one stored under `name` as
    written, else the accepted one, else the one changed last. The others are named on
    standard error."""
    if not terms:
        return None
    exact = [t for t in terms if t.get("name") == name]
    accepted = [t for t in terms if t.get("status") == "accepted"]
    latest = max(terms, key=lambda t: str(t.get("updated_at") or ""))
    chosen = (exact or accepted or [latest])[0]
    for t in terms:
        if t is not chosen:
            print(f"also matches: {_line(t.get('name'))} ({status_word(t)})", file=sys.stderr)
    return chosen


async def _resolved(
    agent: Any, name: str, kind: str | None
) -> tuple[str | None, Mapping[str, Any] | None, Mapping[str, Any]]:
    """(kind, term) that `name` reaches, the term None when none has the name, and the
    listing of every term, of any status, that `name` names, of `kind` when given."""
    body: dict[str, Any] = {"names": [name], "status": None}
    if kind:
        body["kind"] = kind
    answer: dict[str, Any] = await agent.call(LIST_OP, body)
    terms = [e for e in answer.get("entries") or () if isinstance(e, Mapping)]
    kind = _kind_of(name, kind, terms)
    return kind, _chosen(name, [t for t in terms if t.get("kind") == kind]), answer


async def _existing(agent: Any, args: argparse.Namespace) -> tuple[str, Mapping[str, Any]]:
    """The kind and term `args.name` reaches, said first when the name differs; a stop
    when no term has it."""
    kind, term, _answer = await _resolved(agent, args.name, args.kind)
    if kind is None or term is None:
        raise _Stop(1, f"no term {_line(args.name)} in {_line(agent.namespace)}")
    _using(args, args.name, term)
    return kind, term


def _using(args: argparse.Namespace, name: str, term: Mapping[str, Any]) -> None:
    """Which term the command reached, when `name`, as given, is not the stored one,
    before anything else it prints: on standard error under --json."""
    if term.get("name") == name:
        return
    said = f"{_line(name)}: using {_kind_word(term.get('kind'))} "
    said += f"{_line(term.get('name'))} ({status_word(term)})."
    print(said, file=sys.stderr if args.json else sys.stdout)


async def _list(args: argparse.Namespace, agent: Any) -> int:
    hidden = args.status == "hidden"
    status = "tombstoned" if hidden else _WIRE_STATUS[args.status] if args.status else None
    body: dict[str, Any] = {"status": status}
    if args.kind:
        body["kind"] = args.kind
    if args.counts:
        body["counts"] = True
    answer = await agent.call(LIST_OP, body)
    if hidden:
        answer = {**answer, "entries": [e for e in answer.get("entries") or () if e.get("hidden")]}
    if args.json:
        if args.stale:
            entries = answer.get("entries") or []
            answer = {**answer, "entries": [e for e in entries if e.get("possibly_stale")]}
        print(_dump(answer))
    else:
        print(render_list(answer, stale=args.stale, tree=args.tree, counts=args.counts))
    cli_output.print_notes(answer)
    # A server that ignores `counts` raises NotAppliedError in the transport, so a null
    # here is a count that failed.
    if args.counts and answer.get("type_counts") is None:
        print(COUNTS_UNREAD, file=sys.stderr)
    return 0


async def _show(args: argparse.Namespace, agent: Any) -> int:
    kind, name = split_term(args.name, args.kind)
    _kind, term, answer = await _resolved(agent, name, kind)
    if term is None:
        raise _Stop(1, f"no term {_line(name)} in {_line(agent.namespace)}")
    if args.json:
        print(_dump(term))
    else:
        role = await _role(agent) if term.get("possibly_stale") else None
        session = cli_output.session_words(args)
        print(render_show(term, confirm_line(term, agent.namespace, session, role)))
    cli_output.print_notes(answer)
    return 0


async def _stale(args: argparse.Namespace, agent: Any) -> int:
    """Each possibly stale accepted term: its last confirmation, the refs that changed and
    its confirm line."""
    answer = await agent.call(LIST_OP, {"status": "accepted"})
    terms = [e for e in answer.get("entries") or () if e.get("possibly_stale")]
    session = cli_output.session_words(args)
    if args.json:  # no confirm line is printed, so no role is read
        listed = []
        for t in terms:
            argv = _confirm_argv(t, agent.namespace)
            command = cli_output.shell_command(argv[:-2], session, argv[-2:]) if argv else None
            refusal = _refusal(t, agent.namespace, session) or None
            listed.append({**t, "confirm_command": command, "confirm_refusal": refusal})
        print(_dump({"namespace": agent.namespace, "terms": listed}))
    elif not terms:
        print(f"No possibly stale term in {_line(agent.namespace)}.")
    else:
        print(_stale_blocks(agent.namespace, terms, session, await _role(agent)))
    cli_output.print_notes(answer)
    return 0


def _stale_blocks(
    namespace: str,
    terms: Sequence[Mapping[str, Any]],
    session: Sequence[str],
    role: str | None,
) -> str:
    """One block a possibly stale term: its last confirmation, the refs that changed and
    its confirm line."""
    blocks = []
    for t in terms:
        refs = [r for r in t.get("refs") or () if r.get("state") in _STALE]
        lines = [f"{_kind_word(t.get('kind'))} {_line(t.get('name'))}"]
        if confirmed := _confirmation(t.get("refs") or []):
            lines.append(f"  last confirmed {confirmed}")
        lines += [f"  {line}" for r in refs for line in _ref_lines(r)]
        if t.get("stale_hidden"):
            lines.append("  a changed ref is in a repository you cannot read")
        lines.append(f"  {confirm_line(t, namespace, session, role)}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


async def _confirm(args: argparse.Namespace, agent: Any) -> int:
    """Confirm the term at the commits given, retrying once while a check of one of its
    repositories holds it. A refusal prints the server's message and each change not
    read."""
    kind, term = await _existing(agent, args)
    name = str(term["name"])
    body = {"kind": kind, "name": name, "seen_commits": args.seen, "note": args.note}
    for attempt in (1, 2):
        try:
            # one retry of its own, after saying so: not the transport's silent ones
            answer = await agent.call(CONFIRM_OP, body, retry={"max_attempts": 1})
            break
        except Overloaded as e:
            if attempt == 2 or (e.detail or {}).get("reason") != "repository_busy":
                raise
            repo = (e.detail or {}).get("repo") or "a repository this term refers to"
            wait = float(e.retry_after_s or _BUSY_WAIT_S)
            print(
                f"A check of {_line(repo)} is running; trying again in {wait:g} s.", file=sys.stderr
            )
            await asyncio.sleep(wait)
        except NotFound as e:
            if cli_output.op_not_served(e):  # a server a release behind
                raise _Stop(1, _OLDER_SERVER_CONFIRM) from e
            raise
        except PreconditionFailed as e:
            unseen = (e.detail or {}).get("unseen") or []
            lines = [
                str((e.detail or {}).get("message") or e),
                *(f"  {_line(u.get('ref'))} at {_line(u.get('commit'))}" for u in unseen),
            ]
            raise _Stop(1, "\n".join(lines)) from e
    if args.json:
        print(_dump(answer))
    elif not answer.get("confirmed"):
        print(f"{_line(name)} is not flagged; nothing to confirm.")
    else:
        commits = ", ".join(_line(str(c)[:12]) for c in answer.get("commits") or ())
        n = int(answer.get("cleared") or 0)
        print(f"Confirmed {_line(name)} at {commits} ({n} {'ref' if n == 1 else 'refs'}).")
    cli_output.print_notes(answer)
    return 0


def _edited(
    args: argparse.Namespace,
    field: str,
    clear: str,
    stored: Sequence[str],
    sent_as: Mapping[str, str],
) -> list[str] | None:
    """The list `set` sends for `field` (`code_ref` or `alias`, whose flag `clear`
    clears it), None when no flag of it was given. `stored` is the stored list in the
    form it is sent back; `sent_as` maps another form a person may type of a stored item
    (a ref's display form) to that one."""
    flag, clear_flag = field.replace("_", "-"), clear.replace("_", "-")
    replace, add, remove = (getattr(args, f"{p}{field}") for p in ("", "add_", "remove_"))
    cleared = getattr(args, clear)
    if replace is not None and cleared:
        raise _Stop(2, f"--{flag} and --{clear_flag} do not combine")
    if (replace is not None or cleared) and (add or remove):
        why = f"--add-{flag} and --remove-{flag} change the stored list"
        raise _Stop(2, f"{why}: not with --{flag} or --{clear_flag}")
    if cleared:
        return []
    if replace is not None:
        return list(dict.fromkeys(sent_as.get(item, item) for item in replace))
    if not add and not remove:
        return None
    removed = {sent_as.get(item, item) for item in remove or ()}
    if missing := [item for item in remove or () if sent_as.get(item, item) not in stored]:
        raise _Stop(2, f"--remove-{flag} {_line(missing[0])}: the term does not store it")
    added = (sent_as.get(item, item) for item in add or ())
    return list(dict.fromkeys([*(item for item in stored if item not in removed), *added]))


def _set_body(
    args: argparse.Namespace, kind: str, term: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The `namespace.register_ontology` body of `set`. A stored term's description,
    cardinality and status are sent back unless a flag changes them: the register replaces
    the first two with what is sent, and reads an omitted status as accepted for the
    namespace's own term and as the stored one for a seed relation."""
    stored = term or {}
    declared = [str(r) for r in stored.get("code_refs_declared") or ()]
    shown = [str(r) for r in stored.get("code_refs") or ()]
    body: dict[str, Any] = {"kind": kind, "name": str(stored.get("name") or args.name)}
    description = stored.get("description") if args.description is None else args.description
    if description is not None:
        body["description"] = description
    if stored.get("cardinality"):
        body["cardinality"] = stored["cardinality"]
    # A seed relation's status is its hide and memory-facts use, which a register keeps:
    # sent only when --status asks for it, or when it is hidden, which a server a release
    # behind would otherwise store as accepted.
    applies = stored.get("origin") == "seed" and stored.get("status") != "tombstoned"
    kept = None if applies else stored.get("status")
    status = _WIRE_STATUS[args.status] if args.status else kept
    if status:
        body["status"] = status
    if args.usage_notes is not None:
        body["usage_notes"] = args.usage_notes
    # A kept ref goes back in its id form, so two repositories of one owner/name never
    # make the server resolve it again.
    refs = _edited(
        args, "code_ref", "no_code_refs", declared, dict(zip(shown, declared, strict=False))
    )
    if refs is not None:
        body["code_refs"] = refs
    aliases = _edited(
        args, "alias", "no_aliases", [str(a) for a in stored.get("aliases") or ()], {}
    )
    if aliases is not None:
        body["aliases"] = aliases
    if args.transitive is not None:
        body["transitive"] = args.transitive
    if args.parent is not None:
        body["parent_type"] = args.parent
    # Saved only over the term as read: one changed or added since is refused. A term a
    # server a release behind listed has no digest, so none is sent; a new term always
    # sends `absent`, which that server ignores and names in `ignored_args`: it stores the
    # term without the check, and the call exits 1 saying so.
    sha = stored.get("sha256") if term else "absent"
    if sha:
        body["if_match_sha256"] = sha
    return body


def _list_changes(label: str, before: Sequence[str], after: Sequence[str]) -> list[str]:
    added = [f"{label}: + {_line(item)}" for item in after if item not in before]
    return added + [f"{label}: - {_line(item)}" for item in before if item not in after]


def _changes(term: Mapping[str, Any] | None, body: Mapping[str, Any]) -> list[str]:
    """One line per field `body` changes, in display form."""
    stored = term or {}
    lines = [
        f"{label}: {_quoted(stored.get(key) or '')} -> {_quoted(body[key])}"
        for label, key in (("description", "description"), ("usage notes", "usage_notes"))
        if key in body and body[key] != (stored.get(key) or "")
    ]
    if "aliases" in body:
        lines += _list_changes("aliases", stored.get("aliases") or [], body["aliases"])
    if "code_refs" in body:
        shown = stored.get("code_refs") or []
        display = dict(zip(stored.get("code_refs_declared") or (), shown, strict=False))
        after = [display.get(ref, ref) for ref in body["code_refs"]]
        lines += _list_changes("code refs", shown, after)
    if "transitive" in body and body["transitive"] != bool(stored.get("transitive")):
        lines.append("transitive: no -> yes" if body["transitive"] else "transitive: yes -> no")
    if "parent_type" in body and body["parent_type"] != (stored.get("parent_type") or ""):
        was, now = stored.get("parent_type") or "none", body["parent_type"] or "none"
        lines.append(f"parent type: {_line(was)} -> {_line(now)}")
    if term and "status" in body and body["status"] != term.get("status"):
        lines.append(f"status: {status_word(term)} -> {status_word(body)}")
    return lines


async def _new_term_lines(args: argparse.Namespace, agent: Any, kind: str) -> list[str]:
    """What a dry run of `set` says first for a name no term has: what --apply adds, and
    up to three stored names close to it."""
    status = status_word({"status": _WIRE_STATUS[args.status] if args.status else "accepted"})
    name = _line(args.name)
    line = f"{name} is not registered: --apply adds a new {_kind_word(kind)} {name} ({status})"
    hints = [] if args.kind else ["--kind for another kind"]
    hints += [] if args.status else ["--status pending to hold it"]
    lines = [line + (f"; pass {', or '.join(hints)}." if hints else ".")]
    answer = await agent.call(LIST_OP, {"status": None})
    spellings: dict[str, str] = {}
    for entry in answer.get("entries") or ():
        for spelling in (entry.get("name"), *(entry.get("aliases") or ())):
            spellings.setdefault(_words(str(spelling)), str(entry.get("name")))
    close = difflib.get_close_matches(_words(args.name), list(spellings), n=3, cutoff=0.8)
    if close:
        names = dict.fromkeys(_line(spellings[c]) for c in close)
        lines.append(f"did you mean {', '.join(names)}?")
    return lines


async def _registered(
    agent: Any, args: argparse.Namespace, body: Mapping[str, Any]
) -> dict[str, Any]:
    """The register's answer. An older server refuses an entity type's aliases as it does
    a relation's fields on another kind: said as what it is. A refused code ref is named
    as sent: its position counts the stored refs too, and a long ref is not quoted. A term
    changed after the command read it stops with who changed it and the command that shows
    it as it is now, and a term past the namespace's live terms with the limit. A word
    another relation holds is noted with the command that frees it: the hide of a seed
    relation, never of a decision relation, or, for a stored spelling, the retire of the
    namespace's own relation. A refused inverse, which neither `set` nor `restore` sends,
    is noted with the call that sends one."""
    try:
        answer: dict[str, Any] = await agent.call(REGISTER_OP, dict(body))
    except PreconditionFailed as e:
        detail = e.detail or {}
        if detail.get("reason") != "ontology_entry_moved":
            raise
        raise _Stop(1, _moved(args, agent, body, detail)) from e
    except ValidationError as e:
        detail = e.detail or {}
        if full := _entries_max(detail, agent.namespace):
            raise _Stop(1, full) from e
        reason, index = str(detail.get("reason") or ""), detail.get("index")
        refs = body.get("code_refs") or []
        if reason == "relation_fields_on_kind":
            if body.get("kind") == "entity_type" and "aliases" in body:
                raise _Stop(1, _OLDER_SERVER_ALIASES) from e
        elif reason == "relation_spelling_taken":
            # Two of the relation's own spellings, read from both ends: no other term to free.
            free = ""
            if detail.get("other") != body["name"]:
                free = _retire_note(args, agent.namespace, detail) or _hide_note(
                    args, agent.namespace, detail
                )
            for note in (free, _inverse_note(args, agent.namespace, detail)):
                if note:
                    e.add_note(note)
        elif note := _hide_note(args, agent.namespace, detail):
            e.add_note(note)
        elif reason.startswith("ref_") and type(index) is int and 0 < index <= len(refs):
            e.add_note(f"code ref {index} is {_quoted(refs[index - 1])}")
        elif note := _type_note(args, agent, body, detail):
            e.add_note(note)
        raise
    return answer


def _type_note(
    args: argparse.Namespace, agent: Any, body: Mapping[str, Any], detail: Mapping[str, Any]
) -> str:
    """The commands that do what a parent-type refusal asks, in one apply: accept a pending
    parent type with its subtype, or retire a type with its subtypes or detach them."""
    reason, name = detail.get("reason"), str(body["name"])
    session, where = cli_output.session_words(args), ["--namespace", agent.namespace]
    if reason == "parent_type_pending" and detail.get("parent"):
        argv = ["loom", "ontology", "accept", str(detail["parent"]), name, "--apply"]
        return _REFUSAL_TEXT["parent_type_pending"].format(
            command=cli_output.printed_command(argv, session, where)
        )
    if reason == "type_has_children" and body.get("status") == "tombstoned":
        argv = ["loom", "ontology", "retire", name]
        return _REFUSAL_TEXT["type_has_children"].format(
            with_subtypes=cli_output.printed_command(
                [*argv, "--with-subtypes", "--apply"], session, where
            ),
            detach=cli_output.printed_command(
                [*argv, "--detach-subtypes", "--apply"], session, where
            ),
        )
    return ""


def _moved(
    args: argparse.Namespace, agent: Any, body: Mapping[str, Any], detail: Mapping[str, Any]
) -> str:
    """The line of a save refused because the term `body` saves changed after the command
    read it: who changed it, and `show` for the term as it is now. The edit is the person's
    command, run again once they have read the change: it reads the term afresh."""
    name, at = str(body["name"]), detail.get("changed_at")
    who = ", ".join(w for w in (_line(detail.get("changed_by") or ""), at and ago(at)) if w)
    show = ["loom", "ontology", "show", name, "--kind", str(body["kind"])]
    command = cli_output.printed_command(
        show, cli_output.session_words(args), ["--namespace", agent.namespace]
    )
    said = f"{_line(name)} changed in {_line(agent.namespace)} after it was read"
    return (
        f"{said}{f' ({who})' if who else ''}; read it with `{command}`, then run this command again"
    )


def _unchanged(name: str) -> str:
    return f"{_line(name)} is already stored this way; nothing changed."


async def _tried(
    agent: Any, body: Mapping[str, Any]
) -> tuple[dict[str, Any] | None, tuple[str, ...]]:
    """The try answer for the term as `body` would leave it, with its refs checked as a
    register checks them (a refusal raises, as --apply would); None from a server without
    the op (`cli_output.op_not_served`). Beside it, the fields of `_TRY_NEWER` the answer
    leaves out, when the server, a release behind, refused one of them."""
    entry = {key: body[key] for key in _TRY_FIELDS if key in body}
    try:
        answer: dict[str, Any] = await agent.call(TRY_OP, {"entry": entry})
    except NotFound as e:
        if not cli_output.op_not_served(e):
            raise
        return None, ()
    except ValidationError as e:
        newer = tuple(key for key in _TRY_NEWER if key in entry)
        if not any(_unknown_entry_field(e, key) for key in newer):
            raise
        older = {key: value for key, value in entry.items() if key not in _TRY_NEWER}
        return await agent.call(TRY_OP, {"entry": older}), newer
    return answer, ()


def _unknown_entry_field(e: ValidationError, key: str) -> bool:
    """Whether a refused try refuses `entry.<key>` as a field it does not know, as the
    closed entry of a server a release behind does. Any other refusal there is of the
    value, which this server checks, so the dry run reports it."""
    errors = (e.detail or {}).get("errors") or []
    return any(
        isinstance(err, Mapping)
        and err.get("type") == "extra_forbidden"
        and [part for part in err.get("loc") or () if part != "body"] == ["entry", key]
        for err in errors
    )


def _code_forms(word: str) -> str:
    """How a prompt writes `word` as code, which the common-word guard lets match."""
    return f"(`{word}`, {word[:1].upper()}{word[1:]} mid-sentence, {word}.id)"


def _preview_lines(name: str, kind: str, answer: Mapping[str, Any]) -> list[str]:
    """The line agents would read for the term, its tokens, why they would not be told it,
    and the common-word sentence when only code names it."""
    preview = answer.get("preview") or {}
    budget = int(answer.get("budget_tokens") or 0)
    tokens = int(preview.get("tokens") or 0)
    held = (
        f"{tokens} of the {budget} tokens a prompt's block holds" if budget else f"{tokens} tokens"
    )
    lines = [f"line ({held}): {_line(preview.get('line'))}"]
    if not preview.get("delivered", True):
        why = str(preview.get("why") or "")
        lines.append(f"not delivered: {_NOT_DELIVERED.get(why, _line(why))}")
    if preview.get("code_only"):
        files = " or the agent opens one of its files" if preview.get("code_refs") else ""
        said = f"{_line(name)} is a common word: agents get this line when a prompt writes it "
        said += f"as code {_code_forms(_line(name))}{files}. To match it in plain prose, "
        if kind == "attribute":
            said += "register it as an attribute named in two or more words."
        else:
            said += "add an alias of two or more words (--add-alias)."
        lines.append(said)
    return lines


# The flags of `set` that send a register; the memory-facts flags send none of them.
_REGISTER_FLAGS = (
    "description",
    "usage_notes",
    "code_ref",
    "add_code_ref",
    "remove_code_ref",
    "alias",
    "add_alias",
    "remove_alias",
    "transitive",
    "status",
    "parent",
)


async def _set_memory_facts(args: argparse.Namespace, agent: Any) -> int:
    """`set --memory-facts`, `--no-memory-facts` or `--inherit-memory-facts`: an action of
    its own, so no register flag goes with it."""
    sent = [f for f in _REGISTER_FLAGS if getattr(args, f) is not None]
    if sent or args.no_code_refs or args.no_aliases:
        flag = _MEMORY_FACTS_FLAG[args.memory_facts]
        raise _Stop(2, f"{flag} is a change of its own; run set again for the other fields")
    kind, term = await _existing(agent, args)
    return await _set_inherited(args, agent, kind, term, args.memory_facts)


async def _set(args: argparse.Namespace, agent: Any) -> int:
    if args.memory_facts:
        return await _set_memory_facts(args, agent)
    kind, term, listing = await _resolved(agent, args.name, args.kind)
    kind = kind or "entity_type"
    if term is not None:
        _using(args, args.name, term)
    edits_refs = args.code_ref is not None or args.no_code_refs
    edits_refs = edits_refs or args.add_code_ref or args.remove_code_ref
    hid = term is not None and term.get("code_refs_hidden") and listing.get("degraded")
    if hid and edits_refs:
        # A hidden ref may be one the register reads, and drops when it is not sent back;
        # the dry run could not show that either.
        cli_output.print_notes(listing)
        raise _Stop(1, _REFS_UNREAD)
    body = _set_body(args, kind, term)
    if args.dry_run:
        await _set_dry_run(args, agent, kind, term, body, listing)
        return 0
    answer = await _registered(agent, args, body)
    if args.json:
        print(_dump({"new": term is None, **answer}))
    elif answer.get("written") is False:
        print(_unchanged(str(body["name"])))
    else:
        entry = answer.get("entry") or answer
        verb = "Added" if term is None else "Registered"
        line = f"{verb} {_kind_word(kind)} {_line(body['name'])} ({status_word(entry)})."
        if states := entry.get("refs"):
            shown = (
                f"{_line(r.get('ref'))} ({STATE_WORD.get(r.get('state'), '')})" for r in states
            )
            line += f" Code: {', '.join(shown)}"
        elif refs := entry.get("code_refs"):
            line += f" Code: {', '.join(map(_line, refs))}"
        print(line)
        if entry.get("possibly_stale"):
            print(_still_stale(args, agent, entry, await _role(agent)))
    cli_output.print_notes(listing, answer)
    return 0


async def _set_dry_run(
    args: argparse.Namespace,
    agent: Any,
    kind: str,
    term: Mapping[str, Any] | None,
    body: Mapping[str, Any],
    listing: Mapping[str, Any],
) -> None:
    """`set` without --apply: what the register would change and the line agents would
    read, or with --json the body and the try answer, naming the fields it leaves out;
    then the notes of `listing` and of the try answer, each once."""
    tried, untried = await _tried(agent, body)
    if args.json:
        out: dict[str, object] = {"register_ontology": body, "preview": tried, "new": term is None}
        if untried:
            out["preview_without"] = list(untried)
        print(_dump(out))
    else:
        lines = await _new_term_lines(args, agent, kind) if term is None else []
        lines += _changes(term, body) or ["no change"]
        description = body.get("description") or ""
        stored = (term or {}).get("description") or ""
        if len(description) > _DESCRIPTION_SHOWN and description != stored:
            lines.append(
                f"agents read its first {_DESCRIPTION_SHOWN} characters; "
                "put operational detail in --usage-notes"
            )
        lines += _layer_lines(term, tried, agent.namespace)
        if tried is not None:
            lines += _preview_lines(str(body["name"]), kind, tried)
        if untried:
            lines.append(_TRY_OLDER)
        print("\n".join([*lines, APPLY_HINT]))
    cli_output.print_notes(listing, tried)


def _layer_lines(
    term: Mapping[str, Any] | None, tried: Mapping[str, Any] | None, namespace: str
) -> list[str]:
    """Whether saving a seed relation keeps it following the seed or makes a copy, as the
    try answer's `layer_effect` says; none for the namespace's own term."""
    effect = (tried or {}).get("layer_effect")
    ns = _line(namespace)
    if effect == "copies":
        return [f"makes a copy for {ns}; later seed changes no longer reach it"]
    if effect == "follows":
        return [f"saves {ns}'s own fields; {ns} keeps following the seed"]
    if term is not None and term.get("origin") == "seed":
        return ["this server cannot tell whether saving copies the term"]
    return []


async def _inherited(args: argparse.Namespace, agent: Any) -> int:
    """`hide`, `unhide` or `follow` of a seed relation."""
    kind, term = await _existing(agent, args)
    return await _set_inherited(args, agent, kind, term, _INHERITED_ACTION[args.action])


async def _set_inherited(
    args: argparse.Namespace, agent: Any, kind: str, term: Mapping[str, Any], action: str
) -> int:
    """One `namespace.set_inherited_ontology` action: its dry run prints what it changes,
    and --apply sends it over the term as read (`if_match_sha256`)."""
    name, namespace = str(term["name"]), agent.namespace
    words = {"name": _line(name), "namespace": _line(namespace)}
    body: dict[str, Any] = {"kind": kind, "name": name, "action": action}
    if args.dry_run:
        body["dry_run"] = True
    elif term.get("sha256"):
        body["if_match_sha256"] = term["sha256"]
    try:
        answer: dict[str, Any] = await agent.call(SET_INHERITED_OP, body)
    except NotFound as e:
        if e.code == "UNKNOWN_OP" or not (e.detail or {}).get("code"):
            older = _OLDER_SERVER_MEMORY_FACTS if action in _MEMORY_FACTS_FLAG else None
            raise _Stop(1, older or _OLDER_SERVER_INHERITED) from e
        raise
    except PreconditionFailed as e:
        detail = e.detail or {}
        if detail.get("reason") != "ontology_entry_moved":
            raise
        raise _Stop(1, _moved(args, agent, body, detail)) from e
    except ValidationError as e:
        if (stop := _inherited_refusal(args, agent, body, e, term)) is not None:
            raise stop from e
        raise
    entry, previous = answer.get("entry") or {}, answer.get("previous") or {}
    # Nothing to change when the term served after it is the one served before.
    same = entry.get("sha256") == previous.get("sha256")
    if args.json:
        print(_dump(answer))
    elif same:
        print(_INHERITED_SAME.get(action, "{name}: nothing changed").format(**words))
    elif args.dry_run:
        lines = [_line(answer.get("consequence"))]
        if folds := answer.get("folds"):
            lines.append(f"spellings: {', '.join(map(_line, folds))}")
        print("\n".join([*lines, APPLY_HINT]))
    else:
        print(_INHERITED_DONE[action].format(**words))
    cli_output.print_notes(answer)
    return 0


def _inherited_refusal(
    args: argparse.Namespace,
    agent: Any,
    body: Mapping[str, Any],
    e: ValidationError,
    term: Mapping[str, Any],
) -> _Stop | None:
    """How the command words a refusal of the action `body` sends over `term` as read,
    None to raise it as the server words it: a refusal that leaves nothing to do exits 0,
    `hide` or `unhide` of the namespace's own term names its `retire` or `restore`, a
    memory-facts change of a pending copy names the commands that accept or drop it (after
    the `unhide` of a hidden one), a term past the namespace's live terms names the limit,
    and a spelling one of its own terms holds is noted with that term's retire."""
    detail = e.detail or {}
    reason, name, namespace = str(detail.get("reason") or ""), str(body["name"]), agent.namespace
    words = {"name": _line(name), "namespace": _line(namespace)}
    if (nothing := _INHERITED_NOTHING.get(reason)) is not None:
        return _Stop(0, nothing.format(**words))
    if full := _entries_max(detail, namespace):
        return _Stop(1, full)
    session = cli_output.session_words(args)
    if reason == "not_inherited" and (verb := _OWN_TERM_COMMAND.get(str(body["action"]))):
        argv = ["loom", "ontology", verb, name, "--kind", str(body["kind"])]
        command = cli_output.printed_command(argv, session, ["--namespace", namespace, "--apply"])
        own = f"{words['name']} is {words['namespace']}'s own term"
        return _Stop(1, f"{own}; {verb} it with `{command}`")
    if reason == "pending_copy":
        kind, scope = ["--kind", str(body["kind"])], ["--namespace", namespace, "--apply"]
        accept = ["loom", "ontology", "set", name, *kind, "--status", "accepted"]
        follow = ["loom", "ontology", "follow", name, *kind]
        steps = (
            f"accept it with `{cli_output.printed_command(accept, session, scope)}`, or drop "
            f"the copy with `{cli_output.printed_command(follow, session, scope)}`, first"
        )
        if term.get("hidden"):
            unhide = ["loom", "ontology", "unhide", name, *kind]
            return _Stop(
                1,
                f"{words['name']} is a hidden pending copy in {words['namespace']}; show it "
                f"with `{cli_output.printed_command(unhide, session, scope)}`, then {steps}",
            )
        return _Stop(1, f"{words['name']} is pending in {words['namespace']}; {steps}")
    if note := _retire_note(args, namespace, detail):
        e.add_note(note)
    return None


def _retire_note(args: argparse.Namespace, namespace: str, detail: Mapping[str, Any]) -> str:
    """The retire of the namespace's own relation that holds the spelling a
    `relation_spelling_taken` refusal names, the way out its text gives; '' for another
    refusal, and for a seed relation holding it, which is never retired."""
    other = str(detail.get("other") or "")
    if detail.get("reason") != "relation_spelling_taken" or not other:
        return ""
    if detail.get("other_origin") != "namespace":
        return ""
    argv = ["loom", "ontology", "retire", other]
    argv += ["--kind", str(detail.get("other_kind") or "relation_verb")]
    command = cli_output.printed_command(
        argv, cli_output.session_words(args), ["--namespace", namespace, "--apply"]
    )
    return f"retire {_line(other)} with `{command}`"


def _hide_note(args: argparse.Namespace, namespace: str, detail: Mapping[str, Any]) -> str:
    """The hide of the seed relation a refusal names as holding a word of the written
    term, the way out a seed relation takes in place of a retire; '' for any other holder,
    and for a decision relation (`other_reserved`), which is never hidden. The holder may
    share the term's name: an entity type `blocks` is refused over the seed relation."""
    other = str(detail.get("other") or "")
    if detail.get("other_origin") != "seed" or not other:
        return ""
    if detail.get("other_reserved"):
        return ""
    argv = ["loom", "ontology", "hide", other]
    argv += ["--kind", str(detail.get("other_kind") or "relation_verb")]
    command = cli_output.printed_command(
        argv, cli_output.session_words(args), ["--namespace", namespace, "--apply"]
    )
    return f"hide {_line(other)} with `{command}`"


def _inverse_note(args: argparse.Namespace, namespace: str, detail: Mapping[str, Any]) -> str:
    """How to send another inverse for a refusal of the inverse a register keeps, or takes
    from the seed, since no `loom ontology` register sends one; '' for a refusal of another
    field. An empty inverse is left to the server's text: a seed relation with no other
    relation field would follow the seed again, and be refused again."""
    if detail.get("field") != "inverse":
        return ""
    call = ["loom", "call", REGISTER_OP, "--data", "@FILE"]
    command = cli_output.printed_command(
        call, cli_output.session_words(args), ["--namespace", namespace]
    )
    return (
        "this command sends no inverse: add another inverse to the register_ontology object "
        f"it prints with --json and no --apply, and send that object with `{command}`"
    )


def render_verbs(answer: Mapping[str, Any]) -> str:
    """The stored verbs no term holds, most memories first, and whether more exist."""
    ns = _line(answer.get("namespace"))
    if answer.get("skipped") == "not_memory":
        return f"{ns} holds no memories' facts, so no verb is stored there."
    verbs = [v for v in answer.get("verbs") or () if isinstance(v, Mapping)]
    if not verbs:
        return f"No verb outside {ns}'s vocabulary is stored on two or more memories."
    cells = [("STORED_AS", "FACTS", "MEMORIES")] + [
        (_line(v.get("stored")), str(v.get("facts") or 0), str(v.get("memories") or 0))
        for v in verbs
    ]
    widths = [max(len(row[i]) for row in cells) for i in range(3)]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in cells
    ]
    if answer.get("truncated"):
        lines.append(f"More verbs may exist: raise --limit (up to {_VERBS_MAX}).")
    return "\n".join(lines)


async def _verbs(args: argparse.Namespace, agent: Any) -> int:
    try:
        answer = await agent.call(VERBS_OP, {"limit": args.limit})
    except NotFound as e:
        if e.code == "UNKNOWN_OP" or not (e.detail or {}).get("code"):
            raise _Stop(1, _OLDER_SERVER_VERBS) from e
        raise
    print(_dump(answer) if args.json else render_verbs(answer))
    cli_output.print_notes(answer)
    return 0


def _still_stale(
    args: argparse.Namespace, agent: Any, entry: Mapping[str, Any], role: str | None
) -> str:
    """What `set --apply` says of a term the edit left possibly stale, and its confirm
    line."""
    session = cli_output.session_words(args)
    show = ["loom", "ontology", "show", str(entry["name"]), "--kind", str(entry["kind"])]
    show_cmd = cli_output.printed_command(show, session, ["--namespace", agent.namespace])
    said = ONTOLOGY_TEXT["cli.ontology_still_stale"].format(
        name=_line(entry["name"]), show=show_cmd
    )
    return f"{said}\n{confirm_line(entry, agent.namespace, session, role)}"


async def _retire_or_restore(args: argparse.Namespace, agent: Any) -> int:
    """`retire` or `restore`: a register of the stored term with only its status changed.
    The description and cardinality are sent back, as the register replaces them; the
    vocabulary fields are left out, which keeps them."""
    kind, term = await _existing(agent, args)
    name, restore = str(term["name"]), args.action == "restore"
    if getattr(args, "with_subtypes", False) or getattr(args, "detach_subtypes", False):
        return await _retire_subtypes(args, agent, kind, term)
    if term.get("origin") == "seed":
        if term.get("reserved") and not restore:
            said = f"{_line(name)} is a decision relation from the seed"
            raise _Stop(1, f"{said}; a namespace never retires or hides it")
        # A seed relation is hidden and shown, never retired or restored.
        verb, done = ("unhide", "show it") if restore else ("hide", "hide it")
        argv = ["loom", "ontology", verb, name, "--kind", kind]
        command = cli_output.printed_command(
            argv, cli_output.session_words(args), ["--namespace", agent.namespace, "--apply"]
        )
        raise _Stop(1, f"{_line(name)} comes from the seed; {done} with `{command}`")
    if (term.get("status") == "tombstoned") != restore:
        raise _Stop(0, f"{_line(name)} is {status_word(term)}; nothing to {args.action}")
    # A term never accepted comes back pending, so extraction does not read it unreviewed.
    status = ("pending" if term.get("rejected") else "accepted") if restore else "tombstoned"
    body: dict[str, Any] = {
        "kind": kind,
        "name": name,
        "description": term.get("description") or "",
        "status": status,
    }
    if term.get("cardinality"):
        body["cardinality"] = term["cardinality"]
    if term.get("sha256"):
        body["if_match_sha256"] = term["sha256"]
    if args.dry_run:
        said = f"status: {status_word(term)} -> {status_word(body)}\n{APPLY_HINT}"
        print(_dump({"register_ontology": body}) if args.json else said)
        return 0
    answer = await _registered(agent, args, body)
    if args.json:
        print(_dump(answer))
    elif answer.get("written") is False:
        print(_unchanged(name))
    elif not restore:
        rejected = (answer.get("entry") or {}).get("rejected")
        then = " (it was pending; restore brings it back as pending)" if rejected else ""
        print(f"{'Rejected' if rejected else 'Retired'} {_line(name)}{then}.")
    elif status == "pending":
        accept = ["loom", "ontology", "set", name, "--kind", kind, "--status", "accepted"]
        accept += ["--namespace", agent.namespace, "--apply"]
        command = cli_output.printed_command(accept, cli_output.session_words(args))
        print(f"Restored {_line(name)} as pending; accept it with `{command}`.")
    else:
        print(f"Restored {_line(name)}.")
    cli_output.print_notes(answer)
    return 0


def render_closure(answer: Mapping[str, Any], seed: str, relation: str, direction: str) -> str:
    """What a closure reached, as a tree: each entity under the one it was reached from,
    with the chain of facts behind it, written in the direction the closure serves them.
    Each arrow names its fact's relation as the closure serves it (the verb's name when
    `relation` is an alias) and the inverse the fact is read from, as `loom facts` does, so
    an arrow holds registered names alone. The head line keeps the spelling asked."""
    seed, relation = _line(seed), _line(relation)
    nodes = [n for n in answer.get("nodes") or () if isinstance(n, Mapping)]
    if not nodes:
        if direction == "out":
            return f"{seed} reaches nothing by {relation}."
        return f"Nothing reaches {seed} by {relation}."
    head = f"What {seed} reaches" if direction == "out" else f"What reaches {seed}"
    lines = [f"{head} by {relation} (facts recorded in memories):"]
    for node in _tree(nodes):
        path = [_line(name) for name in node.get("path") or ()]
        # The fact from path[i] to path[i + 1] is chain[i].
        chain = node.get("chain") or []
        facts = [chain[i] if i < len(chain) else {} for i in range(len(path) - 1)]
        arrows = [
            relation_cell(f.get("relation") or relation, f.get("via_inverse"), f.get("read_from"))
            for f in facts
        ]
        if direction != "out":
            path.reverse()
            arrows.reverse()
        via = "".join([*path[:1], *(f" -{a}-> {n}" for a, n in zip(arrows, path[1:], strict=True))])
        lines.append(f"{'  ' * int(node.get('hop') or 1)}{_line(node.get('entity'))}  via: {via}")
    if answer.get("truncated"):
        lines.append(f"Stopped at {len(nodes)} nodes; raise --max-nodes (up to {_NODES_MAX}).")
    return "\n".join(lines)


def _tree(nodes: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """`nodes` depth first: each after the node its path reaches it from (`path[-2]`), a
    first hop after the seed."""
    children: dict[str, list[Mapping[str, Any]]] = {}
    for node in nodes:
        path: Sequence[Any] = node.get("path") or ()
        parent = str(path[-2]) if int(node.get("hop") or 1) > 1 and len(path) > 1 else ""
        children.setdefault(parent, []).append(node)
    ordered: list[Mapping[str, Any]] = []

    def visit(parent: str) -> None:
        for node in children.pop(parent, ()):
            ordered.append(node)
            visit(str(node.get("entity")))

    visit("")
    # A node whose parent is not listed still prints, after the tree.
    return ordered + [n for rest in children.values() for n in rest]


async def _closure(args: argparse.Namespace, agent: Any) -> int:
    body: dict[str, Any] = {
        "seed_entity": args.seed,
        "relations": [args.relation],
        "closure": args.direction,
    }
    # Sent only when given: a closure walks 4 hops and lists 400 nodes by default.
    for field, value in (
        ("max_hops", args.max_hops),
        ("max_nodes", args.max_nodes),
        ("as_of", args.as_of),
    ):
        if value is not None:
            body[field] = value
    try:
        answer = await agent.call(TRAVERSE_OP, body)
    except NotAppliedError as e:
        raise _Stop(1, _OLDER_SERVER_CLOSURE) from e
    if args.json:
        print(_dump(answer))
    else:
        print(render_closure(answer, args.seed, args.relation, args.direction))
    cli_output.print_notes(answer)
    return 0


def _how(tried: Mapping[str, Any]) -> str:
    why = str(tried.get("why") or "")
    if why == "file":
        return "points at this file"
    return f"its alias {_line(why.removeprefix('alias:'))}" if why != "name" else "its name"


def _names(entries: Sequence[Mapping[str, Any]]) -> str:
    return ", ".join(_line(e.get("name")) for e in entries)


def _terms_word(n: int) -> str:
    return "1 term" if n == 1 else f"{n} terms"


def _try_summary(answer: Mapping[str, Any], prompted: bool, path: str) -> list[str]:
    """The lines that say what the try found: the prompt's, then the file's."""
    matched, skipped = answer.get("matched") or [], answer.get("skipped") or []
    files = answer.get("file_matched") or []
    lines = []
    if prompted:
        left = ", ".join(f"{_line(s.get('name'))} ({_left_out(s)})" for s in skipped)
        if matched:
            verb = "matches" if len(matched) == 1 else "match"
            line = f"{_terms_word(len(matched))} {verb}: {_names(matched)} "
            line += f"({answer.get('tokens')} of {answer.get('budget_tokens')} tokens)"
            lines.append(line + (f"; {len(skipped)} left out: {left}." if skipped else "."))
        elif skipped:
            lines.append(f"No term is delivered; {len(skipped)} left out: {left}.")
        else:
            lines.append("No term matches this prompt.")
    if path and prompted:
        adds = f"{_terms_word(len(files))}: {_names(files)}" if files else "no term"
        lines.append(f"Opening {_line(path)} then adds {adds}.")
    elif path and files:
        verb = "points" if len(files) == 1 else "point"
        lines.append(f"{_terms_word(len(files))} {verb} at {_line(path)}: {_names(files)}.")
    elif path:
        lines.append(f"No term points at {_line(path)}.")
    return lines


def _left_out(skip: Mapping[str, Any]) -> str:
    """Why a skipped term is left out, in a few words; a reason this client does not know
    (a newer server's) as the server wrote it."""
    reason = str(skip.get("reason") or "")
    return _LEFT_OUT.get(reason) or _line(reason)


def _skip_line(skip: Mapping[str, Any], budget: int, remedy: Callable[[str, str], str]) -> str:
    """A term the prompt names but does not deliver, with why in words; a common word's
    names the key the guard held and, when no other name matches prose, the remedy."""
    name = _line(skip.get("name"))
    reason = skip.get("reason")
    if reason == "over_budget":
        return f"{name}: over the {budget}-token budget of a prompt"
    if reason == "entry_cap":
        return f"{name}: past the 5-term limit of a prompt"
    if reason != "common_word_guard":
        return f"{name}: {_left_out(skip)}"
    why = str(skip.get("why") or "name")
    key = name if why == "name" else _line(why.removeprefix("alias:"))
    said = f"{key} is a common word: it matches only written as code {_code_forms(key)}"
    if not skip.get("code_only"):
        return f"{said}; in plain prose, a prompt names {name} by another of its names."
    kind = str(skip.get("id") or "").partition("/")[0]
    said += f". To match {name} in plain prose, "
    if kind == "attribute":
        return said + "register it as an attribute named in two or more words."
    command = remedy(str(skip.get("name")), kind)
    return said + f"add an alias of two or more words ({command})."


def render_try(
    answer: Mapping[str, Any], *, prompted: bool, path: str, remedy: Callable[[str, str], str]
) -> str:
    """What a try found, in the dashboard's Try a prompt words: the summary, the block
    after the prompt and the one after opening `path`, each with its terms, then the terms
    left out. `remedy(name, kind)` is the command that adds an alias."""
    if not answer.get("enabled"):
        return f"{_DELIVERY_OFF}."
    if not answer.get("entries"):
        return (
            "This namespace delivers no term yet: give an accepted term usage notes or code refs."
        )
    first = "prompt of a session" if prompted else "file an agent opens in a session"
    lines = [
        *_try_summary(answer, prompted, path),
        f"As the first {first}: nothing was delivered before it.",
    ]
    blocks = []
    if prompted:
        blocks.append(("After this prompt", "text", "matched", "for this prompt"))
    if path:
        opens = f"When the agent {'then ' if prompted else ''}opens {_line(path)}"
        beyond = "for this file beyond what the prompt gave" if prompted else "for this file"
        blocks.append((opens, "file_text", "file_matched", beyond))
    for heading, text, terms, none in blocks:
        lines += ["", f"{heading}:"]
        block = str(answer.get(text) or "")
        lines += [_line(row) for row in block.splitlines()] or [
            f"Agents get no vocabulary text {none}."
        ]
        for tried in answer.get(terms) or ():
            lines.append(
                f"  {_line(tried.get('name'))}: {_how(tried)}, {tried.get('tokens')} tokens"
            )
    if skipped := answer.get("skipped") or []:
        budget = int(answer.get("budget_tokens") or 0)
        lines += ["", "Left out:", *(f"  {_skip_line(s, budget, remedy)}" for s in skipped)]
    lines += [
        "",
        "Governed definitions can win for a term without code refs; this does not search memories.",
    ]
    return "\n".join(lines)


async def _try(args: argparse.Namespace, agent: Any) -> int:
    prompted, path = bool(args.prompt.strip()), args.file.strip()
    if not prompted and not path:
        raise _Stop(2, "give a PROMPT, --file PATH or both")
    # the repository as the server resolves it, as every `--repo` is sent
    repo = _checkout.repo_sent(args.repo) if args.repo else ""
    body = {k: v for k, v in (("prompt", args.prompt), ("file_path", path), ("repo", repo)) if v}
    try:
        answer = await agent.call(TRY_OP, body)
    except NotFound as e:
        if not cli_output.op_not_served(e):
            raise
        raise _Stop(1, _NO_TRY) from e
    session = cli_output.session_words(args)

    def remedy(name: str, kind: str) -> str:
        head = cli_output.printed_command(["loom", "ontology", "set", name, "--kind", kind], [])
        tail = cli_output.printed_command(["--namespace", agent.namespace], session)
        return f'`{head} --add-alias "<two words>" {tail}`'

    print(
        _dump(answer)
        if args.json
        else render_try(answer, prompted=prompted, path=path, remedy=remedy)
    )
    cli_output.print_notes(answer)
    return 0


def export_summary(answer: Mapping[str, Any]) -> list[str]:
    """What an export wrote, for standard error: how many terms, what it left out and,
    for a document past the bytes a plan reads, that it applies back in parts."""
    terms = int(answer.get("terms") or 0)
    said = f"Exported {terms} {'term' if terms == 1 else 'terms'}."
    partial = answer.get("partial") or {}
    hidden = int(partial.get("code_refs_hidden") or 0)
    if hidden == 1:
        said += " 1 code ref in a repository you cannot read was left out."
    elif hidden:
        said += f" {hidden} code refs in repositories you cannot read were left out."
    lines = [said]
    if unreadable := partial.get("unreadable"):
        names = ", ".join(map(str, unreadable))
        if len(unreadable) == 1:
            lines.append(f"1 term this server cannot read was left out ({names}).")
        else:
            lines.append(
                f"{len(unreadable)} terms this server cannot read were left out ({names})."
            )
    size = len(str(answer.get("document") or "").encode())
    if size > PLAN_MAX_BYTES:
        # rounded up, so a file just past the bound never reads as the bound
        mib = math.ceil(size * 10 / 2**20) / 10
        bound = PLAN_MAX_BYTES // 2**20
        lines.append(
            f"The file is {mib:.1f} MiB, past the {bound} MiB a plan reads: apply it in parts."
        )
    return lines


async def _export(args: argparse.Namespace, agent: Any) -> int:
    try:
        answer = await agent.call(EXPORT_OP, {"format": args.format, "with_meta": args.with_meta})
    except NotFound as e:
        if cli_output.op_not_served(e):
            raise _Stop(1, _OLDER_SERVER_FILES) from e
        raise
    document = str(answer["document"])
    if args.output:
        out = Path(args.output)
        await asyncio.to_thread(out.write_text, document, encoding="utf-8", newline="")
    if args.json:
        print(_dump(answer))
    elif not args.output:
        sys.stdout.write(document)
    sys.stdout.flush()
    for line in export_summary(answer):
        print(line, file=sys.stderr)
    cli_output.print_notes(answer)
    return 0


_ACTION_WORD = {
    "add": "Add",
    "change": "Change",
    "conflict": "Conflict",
    "kept": "Kept",
    "retire": "Retire",
    "follow": "Follow",
    "hide": "Hide",
    "show": "Show",
    "refused": "Refused",
    "untouched": "Untouched",
}
# Rows a plan prints only with --all: what an apply leaves as it is.
_QUIET = ("same", "untouched")
_VALUE_SHOWN = 80
_FILE_BUSY = "Too many {what} in {namespace} right now; try again in {s:g} s"
_LEASE_BUSY = (
    "Another change to {namespace}'s vocabulary is being saved; try again shortly. Nothing "
    "was changed."
)
# The wait before an apply that met another save's claim on the vocabulary goes once more.
_LEASE_RETRY_S = 1.0
_NOTHING_TO_APPLY = "Nothing to change: every term in the file matches {namespace}."
# An apply that left terms out records no version: a later --base keeps the one before.
_UNRECORDED = (
    "Not recorded as the applied version of {source}: this apply left terms out, so the "
    "version recorded before stays the base."
)
# The CLI's words for the server's own: the server names op fields, the CLI its flags.
_REFUSAL_TEXT = {
    "plan_refused": (
        "resolve each conflict with --take-file or --keep-loom, and fix the refused terms or "
        "pass --skip-refused"
    ),
    "parent_type_pending": "accept both with `{command}`",
    "type_has_children": (
        "retire them with it, `{with_subtypes}`, or make them top-level first, `{detach}`"
    ),
    "ontology_entries_max": (
        "{namespace} holds {count} live terms, the limit; retire terms first, or ask an "
        "operator to raise the limit"
    ),
}


def _entries_max(detail: Mapping[str, Any], namespace: str) -> str:
    """The line of a write refused past the namespace's live terms, in place of the
    server's, which names the setting; '' for any other refusal, and for a file whose terms
    name too many new code refs (`field` code_refs), whose count is of those terms."""
    if detail.get("reason") != "ontology_entries_max" or detail.get("field"):
        return ""
    count = f"{int(detail.get('count') or 0):,}"
    return _REFUSAL_TEXT["ontology_entries_max"].format(namespace=_line(namespace), count=count)


def _document(path: str) -> tuple[str, str]:
    """The text of FILE, or of standard input for `-`, and its format: json for a `.json`
    file, or for standard input that starts with `{`; else yaml."""
    if path == "-":
        text = sys.stdin.read()
        return text, _content_format(text)
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise _Stop(2, f"cannot read {_line(path)}: {e}") from e
    return text, "json" if path.lower().endswith(".json") else "yaml"


def _content_format(text: str) -> str:
    """The format of a document by its content: json when it starts with `{`, else yaml."""
    return "json" if text.lstrip().startswith("{") else "yaml"


async def _file_call(
    agent: Any, op: str, body: Mapping[str, Any], *, changes: bool = False
) -> dict[str, Any]:
    """One plan or apply call. A 429 or a busy parse waits the time the server names and
    sends it once more, and an apply that met another save's claim on the vocabulary (a
    503 with no reason) waits 1 s; a second one stops. `changes`: an in-memory apply, said
    as a vocabulary change rather than a file check; a starter's call is a vocabulary
    check, as it reads no file."""
    for attempt in (1, 2):
        try:
            # one retry of its own, after the server's wait: not the transport's silent ones
            answer: dict[str, Any] = await agent.call(op, dict(body), retry={"max_attempts": 1})
            return answer
        except (RateLimited, Overloaded) as e:
            reason = (e.detail or {}).get("reason")
            lease_busy = isinstance(e, Overloaded) and not reason
            if isinstance(e, Overloaded) and reason != "parse_busy" and not lease_busy:
                raise
            wait = _LEASE_RETRY_S if lease_busy else float(e.retry_after_s or 1)
            if attempt == 2:
                namespace = _line(agent.namespace)
                if changes:
                    what = "vocabulary changes"
                else:
                    what = "vocabulary checks" if body.get("starter") else "file checks"
                said = _FILE_BUSY.format(what=what, namespace=namespace, s=wait)
                if lease_busy:
                    said = _LEASE_BUSY.format(namespace=namespace)
                raise _Stop(1, said) from e
            await asyncio.sleep(wait)
        except NotFound as e:
            if cli_output.op_not_served(e):
                raise _Stop(1, _OLDER_SERVER_FILES) from e
            raise
    raise AssertionError("unreachable")


def _cut(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, list):
        text = ", ".join(map(str, value)) or "-"
    elif isinstance(value, (dict, bool)):
        text = json.dumps(value, sort_keys=True)
    else:
        text = str(value)
    text = _line(text)
    shown = text if len(text) <= _VALUE_SHOWN else text[: _VALUE_SHOWN - 1] + "…"
    return f'"{shown}"' if isinstance(value, str) else shown


def _field_line(field: Mapping[str, Any], row: Mapping[str, Any], with_base: bool) -> str:
    """`description: base "…" · loom "…" (ann, 3 d ago) · file "…"`."""
    who = ", ".join(w for w in (_line(row.get("by") or ""), row.get("at") and ago(row["at"])) if w)
    parts = [f"base {_cut(field.get('base'))}"] if with_base else []
    parts.append(f"loom {_cut(field.get('loom'))}" + (f" ({who})" if who else ""))
    parts.append(f"file {_cut(field.get('file'))}")
    return f"    {_line(field.get('field'))}: {' · '.join(parts)}"


def _term_ref(row: Mapping[str, Any], names: Mapping[str, int]) -> str:
    """The term as a flag takes it: NAME, or KIND/NAME when another row has the name."""
    name = str(row.get("name"))
    return f"{row.get('kind')}/{name}" if names.get(name, 0) > 1 else name


def plan_counts(rows: Sequence[Mapping[str, Any]]) -> str:
    """`Add 2 · Change 1 · Refused 0 · 40 same`: each action a row has, Refused always."""
    counts: dict[str, int] = {}
    for r in rows:
        counts[str(r.get("action"))] = counts.get(str(r.get("action")), 0) + 1
    said = [
        f"{word} {counts.get(action, 0)}"
        for action, word in _ACTION_WORD.items()
        if counts.get(action) or action == "refused"
    ]
    return " · ".join([*said, f"{counts.get('same', 0)} same"])


def render_plan(
    answer: Mapping[str, Any], *, every: bool = False, with_base: bool = False
) -> list[str]:
    """`ACTION  KIND/NAME  CONSEQUENCE` for each row an apply changes or refuses (every row
    with `every`), under a change or a conflict one line per field, under a conflict the
    flags that resolve it; then the totals."""
    rows = [r for r in answer.get("rows") or () if isinstance(r, Mapping)]
    names: dict[str, int] = {}
    for r in rows:
        names[str(r.get("name"))] = names.get(str(r.get("name")), 0) + 1
    shown = [r for r in rows if every or r.get("action") not in _QUIET]
    cells = [("ACTION", "KIND/NAME", "CONSEQUENCE")]
    for r in shown:
        refusal = r.get("refusal") or {}
        said = refusal.get("text") if r.get("action") == "refused" else r.get("consequence")
        cells.append(
            (str(r.get("action")), f"{r.get('kind')}/{_line(r.get('name'))}", _line(said or ""))
        )
    widths = [max(len(c[i]) for c in cells) for i in range(2)]
    lines: list[str] = []
    for i, cell in enumerate(cells):
        lines.append(f"{cell[0].ljust(widths[0])}  {cell[1].ljust(widths[1])}  {cell[2]}".rstrip())
        if i == 0:
            continue
        r = shown[i - 1]
        if r.get("action") in ("change", "conflict"):
            lines += [_field_line(f, r, with_base) for f in r.get("fields") or ()]
        if r.get("action") == "conflict":
            ref = _term_ref(r, names)
            lines.append(f"    resolve with --take-file {ref} or --keep-loom {ref}")
    if not shown:
        lines = []
    lines.append(plan_counts(rows))
    return lines


def _types_line(answer: Mapping[str, Any], namespace: str, skip: bool) -> str:
    """The warning when the accepted entity types after the apply pass what extraction
    offers per input."""
    offered = int(answer.get("offered_per_input") or 0)
    after = int(answer.get("types_accepted") or 0) + sum(
        int(r.get("type_delta") or 0)
        for r in answer.get("rows") or ()
        if r.get("action") not in ("same", "kept", "untouched")
        and not (skip and r.get("action") == "refused")
    )
    if not offered or after <= offered:
        return ""
    return (
        f"After this, {namespace} accepts {after} types; extraction offers {offered} per "
        "input, those the input names first."
    )


def _last_applied_line(answer: Mapping[str, Any], source: str, namespace: str) -> str:
    applied = answer.get("last_applied")
    if isinstance(applied, Mapping):
        commit = str(applied.get("commit") or "")[:COMMIT_CHARS]
        what = f"Last applied {commit} by" if commit else "Last applied by"
        return f"{what} {_line(applied.get('by'))}, {ago(applied.get('at'))}."
    return f"No applied version of {_line(source)} in {namespace}."


def _files_unread(answer: object, op: str) -> bool:
    """Whether the answer says its applied files were not read (`<op>: files_unread`)."""
    degraded = answer.get("degraded") if isinstance(answer, Mapping) else None
    return any(isinstance(d, str) and d.startswith(f"{op}: files_unread") for d in degraded or ())


def _blocked(answer: Mapping[str, Any], skip: bool) -> bool:
    rows = answer.get("rows") or ()
    return any(r.get("action") == "conflict" for r in rows) or (
        not skip and any(r.get("action") == "refused" for r in rows)
    )


def _choices(args: argparse.Namespace) -> tuple[list[tuple[str, str | None, str]], list[str]]:
    """Each --take-file and --keep-loom as (flag, kind or None, name), in order, then the
    --only terms."""
    resolve = [(flag, *split_term(text, None)) for flag, text in args.resolve or ()]
    return resolve, list(args.only or ())


def _kind_in(name: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """The kind of the plan's row of exactly `name`; a usage error for none or several."""
    kinds = list(dict.fromkeys(str(r.get("kind")) for r in rows if r.get("name") == name))
    if not kinds:
        raise _Stop(2, f"no term {_line(name)} in this plan; write KIND/NAME")
    if len(kinds) > 1:
        named = " and ".join(f"{_ARTICLE.get(k, 'a')} {_kind_word(k)}" for k in kinds)
        raise _Stop(2, f"{_line(name)} names {named}; write KIND/NAME")
    return kinds[0]


def _ref_fields(
    resolve: Sequence[tuple[str, str | None, str]],
    only: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """`take_file`, `keep_loom` and `only` as the op takes them, each bare NAME given the
    kind of its row in `rows`; a term in both flags takes the later one."""
    last: dict[tuple[str, str], str] = {}
    for flag, kind, name in resolve:
        last[(kind or _kind_in(name, rows), name)] = flag
    fields: dict[str, Any] = {}
    for flag in ("take_file", "keep_loom"):
        if terms := [{"kind": k, "name": n} for (k, n), f in last.items() if f == flag]:
            fields[flag] = terms
    if only:
        written = [split_term(text, None) for text in only]
        keys = dict.fromkeys((kind or _kind_in(name, rows), name) for kind, name in written)
        fields["only"] = [{"kind": k, "name": n} for k, n in keys]
    return fields


async def _planned(
    agent: Any,
    body: dict[str, Any],
    resolve: Sequence[tuple[str, str | None, str]],
    only: Sequence[str],
) -> dict[str, Any]:
    """The plan of `body` with the term flags; a bare NAME takes its kind from a first plan
    without the bare terms."""
    bare = any(c[1] is None for c in resolve) or any(split_term(t, None)[0] is None for t in only)
    rows: list[Mapping[str, Any]] = []
    if bare:
        kinded = [c for c in resolve if c[1] is not None]
        known = [t for t in only if split_term(t, None)[0] is not None]
        first = await _file_call(agent, PLAN_OP, {**body, **_ref_fields(kinded, known, [])})
        rows = list(first.get("rows") or ())
    body.update(_ref_fields(resolve, only, rows))
    return await _file_call(agent, PLAN_OP, body)


def applied_sentence(answer: Mapping[str, Any], namespace: str) -> str:
    """What an apply changed: how many changes, when extraction uses new terms
    and how many terms with usage notes reach agents."""
    written = int((answer.get("applied") or {}).get("written") or 0)
    if not written:
        return _NOTHING_TO_APPLY.format(namespace=namespace)
    # only an accepted term reaches extraction and agents
    rows = [
        r
        for r in answer.get("rows") or ()
        if r.get("action") not in (*_QUIET, "kept", "refused", "conflict")
        and not any(
            f.get("field") == "status" and f.get("result") != "accepted"
            for f in r.get("fields") or ()
        )
    ]
    notes = sum(
        1
        for r in rows
        if any(f.get("field") == "usage_notes" and f.get("result") for f in r.get("fields") or ())
    )
    said = f"Applied {written} {'change' if written == 1 else 'changes'}."
    if any(r.get("action") == "add" for r in rows):
        said += " Extraction uses the new terms within a minute"
        said += f"; {_reach(notes)}" if notes else "."
    elif notes:
        said += f" {_reach(notes)}"
    return said


def _reach(n: int) -> str:
    if n == 1:
        return "1 term with usage notes reaches agents in new sessions."
    return f"{n} terms with usage notes reach agents in new sessions."


def _skipped_line(answer: Mapping[str, Any]) -> str:
    skipped = (answer.get("applied") or {}).get("skipped") or []
    if not skipped:
        return ""
    names = ", ".join(_line(t.get("name")) for t in skipped)
    return f"Skipped {len(skipped)} refused: {names}"


def _plan_refused(e: ValidationError, then: str = _REFUSAL_TEXT["plan_refused"]) -> _Stop:
    """A 422 `plan_refused`: its refused and conflicting rows, and `then`, the CLI's words
    for resolving them."""
    detail = e.detail or {}
    rows = [r for r in detail.get("rows") or () if r.get("action") in ("refused", "conflict")]
    lines = render_plan({"rows": rows})[:-1] if rows else []
    for line in lines:
        print(line)
    said = str(detail.get("message") or e).split(";", 1)[0].removeprefix("Not applied: ")
    return _Stop(1, f"{said}; nothing was written: {then}")


# A starter's terms have no usage notes, so they change extraction alone.
_STARTER_REACH = (
    "Extraction uses them within a minute; agents are told nothing new until a term has "
    "usage notes."
)
# What --starter refuses beside it: a starter only adds terms the namespace does not hold.
_STARTER_FLAGS = (
    ("base", "--base"),
    ("prune", "--prune"),
    ("source", "--source"),
    ("commit", "--commit"),
)


def _starter_sentence(args: argparse.Namespace, agent: Any, answer: Mapping[str, Any]) -> str:
    """What a starter's apply added, and when extraction uses its terms or the command
    that accepts the pending ones."""
    namespace = _line(agent.namespace)
    version = _line(answer.get("version"))
    written = int((answer.get("applied") or {}).get("written") or 0)
    if not written:
        return f"Nothing to add: {namespace} holds every term of {version}."
    pending = 0
    if args.pending:  # the starter's own terms are added pending, its seed relations accepted
        pending = sum(
            1
            for r in answer.get("rows") or ()
            if r.get("action") == "add"
            and not any(
                f.get("field") == "layer" and f.get("result") == "follow"
                for f in r.get("fields") or ()
            )
        )
    said = f"Added {written} {'term' if written == 1 else 'terms'} from {version}."
    if pending:
        argv = ["loom", "ontology", "accept", "--source", f"{_STARTER_SOURCE}{version}", "--apply"]
        where = ["--namespace", agent.namespace]
        command = cli_output.printed_command(argv, cli_output.session_words(args), where)
        if written == 1:
            which = "It is pending; accept it"
        elif pending == 1:
            which = "1 of them is pending; accept it"
        else:
            which = f"{pending} of them are pending; accept them"
        return f"{said} {which} with `{command}`."
    return f"{said} {_STARTER_REACH}"


def _apply_body(args: argparse.Namespace, namespace: str) -> dict[str, Any]:
    """The plan's body for FILE or --starter; a usage error for both, neither, or a flag
    a starter does not take."""
    if bool(args.file) == bool(args.starter):
        raise _Stop(
            2, "give FILE or --starter, not both" if args.file else "give FILE or --starter"
        )
    common = {
        "on_refusal": "skip" if args.skip_refused else "stop",
        "status": "pending" if args.pending else "accepted",
    }
    if args.starter:
        if flags := [flag for attr, flag in _STARTER_FLAGS if getattr(args, attr)]:
            said = f"--starter only adds the terms {namespace} does not hold"
            raise _Stop(2, f"{said}; leave out {' and '.join(flags)}")
        return {"starter": args.starter, **common}
    document, fmt = _document(args.file)
    body: dict[str, Any] = {
        "document": document,
        "format": fmt,
        "mode": "create_only" if args.create_only else "create_update",
        "prune": args.prune,
        "retarget": args.retarget,
        **common,
    }
    if args.base:
        base, base_fmt = _document(args.base)
        if base_fmt != fmt:
            # A job writes the base under any name (`git show ... > base.yaml`): its
            # content decides.
            base_fmt = _content_format(base)
        if base_fmt != fmt:  # the server reads both in the request's one format
            raise _Stop(
                2,
                f"--base {_line(args.base)} is {base_fmt} and {_line(args.file)} is {fmt}: "
                f"give the base in the file's format",
            )
        body["base"] = base
    if args.source:
        body["source"] = args.source
    if args.commit:
        body["commit"] = args.commit
    return body


def _older_starter(e: ValidationError) -> bool:
    """Whether a refused starter plan or apply came from a server without starters: it
    requires `document`. The plan and the apply may reach servers of different builds."""
    errors = (e.detail or {}).get("errors") or ()
    return any(
        err.get("type") == "missing" and list(err.get("loc") or ())[-1:] == ["document"]
        for err in errors
        if isinstance(err, Mapping)
    )


async def _apply_file(args: argparse.Namespace, agent: Any) -> int:
    """`apply FILE` or `apply --starter`: the plan, printed; with --apply, the apply of
    what it previewed."""
    namespace = _line(agent.namespace)
    body = _apply_body(args, namespace)
    resolve, only = _choices(args)
    try:
        plan = await _planned(agent, body, resolve, only)
    except ValidationError as e:
        if args.starter and _older_starter(e):
            raise _Stop(1, _OLDER_SERVER_STARTERS) from e
        raise
    blocked = _blocked(plan, args.skip_refused)
    if args.dry_run or blocked:
        print(_dump(plan) if args.json else "\n".join(_plan_lines(args, plan, namespace)))
        if args.source and _files_unread(plan, PLAN_OP):
            print(f"Could not read the applied version of {_line(args.source)}.", file=sys.stderr)
        cli_output.print_notes(plan)
        return 1 if blocked else 0
    applying = {**body, "expect": plan["expect"]}
    if args.starter:  # a bare NAME resolves to the latest on each call, maybe on another build
        applying["starter"] = plan["version"]
    try:
        answer = await _file_call(agent, APPLY_OP, applying)
    except ValidationError as e:
        if (e.detail or {}).get("reason") == "plan_refused":
            raise _plan_refused(e) from e
        if args.starter and _older_starter(e):
            raise _Stop(1, _OLDER_SERVER_STARTERS) from e
        raise
    if args.json:
        print(_dump(answer))
    elif args.starter:
        print(_starter_sentence(args, agent, answer))
    else:
        print(applied_sentence(answer, namespace))
    sys.stdout.flush()
    if skipped := _skipped_line(answer):
        print(skipped, file=sys.stderr)
    if args.source and not (answer.get("applied") or {}).get("recorded"):
        print(_UNRECORDED.format(source=_line(args.source)), file=sys.stderr)
    cli_output.print_notes(answer)
    return 0


def _plan_lines(args: argparse.Namespace, plan: Mapping[str, Any], namespace: str) -> list[str]:
    """A plan as `apply` prints it: the rows and totals, then the lines that bear on it,
    and the dry-run hint unless the plan cannot be applied."""
    lines = render_plan(plan, every=args.all, with_base=bool(args.base))
    if mismatch := plan.get("scope_mismatch"):
        lines.append(_line(mismatch))
    if args.source and not _files_unread(plan, PLAN_OP):
        lines.append(_last_applied_line(plan, args.source, namespace))
    if first := plan.get("first_types"):
        lines.append(_line(first))
    if types := _types_line(plan, namespace, args.skip_refused):
        lines.append(types)
    if version := plan.get("version"):
        lines.append(f"Starter vocabulary {_line(version)}.")
    if _blocked(plan, args.skip_refused):
        lines.append(f"Not applied: {_REFUSAL_TEXT['plan_refused']}.")
    elif args.dry_run:
        lines.append(APPLY_HINT)
    return lines


def render_starters(starters: Sequence[Mapping[str, Any]]) -> str:
    """One block per starter, a blank line between: `engineering@1  Engineering  15
    terms`, its summary, then its term names wrapped at 100 columns."""
    blocks = []
    for s in starters:
        terms = s.get("terms") or ()
        head = f"{_line(s.get('name'))}@{s.get('version')}  {_line(s.get('title'))}"
        names = ", ".join(_line(t.get("name")) for t in terms)
        blocks.append(
            "\n".join(
                [
                    f"{head}  {len(terms)} {'term' if len(terms) == 1 else 'terms'}",
                    _line(s.get("summary")),
                    textwrap.fill(names, width=_STARTER_NAMES_WIDTH, break_on_hyphens=False),
                ]
            )
        )
    return "\n\n".join(blocks)


async def _starters(args: argparse.Namespace, agent: Any) -> int:
    """`starters`: the starter vocabularies `apply --starter` takes."""
    try:
        answer = await agent.call(STARTERS_OP, {})
    except NotFound as e:
        if cli_output.op_not_served(e):
            raise _Stop(1, _OLDER_SERVER_STARTERS) from e
        raise
    print(_dump(answer) if args.json else render_starters(answer.get("starters") or ()))
    cli_output.print_notes(answer)
    return 0


def render_applied(files: Sequence[Mapping[str, Any]]) -> str:
    """`SOURCE  COMMIT  AT  BY`, the commit at 12 characters."""
    cells = [("SOURCE", "COMMIT", "AT", "BY")] + [
        (
            _line(f.get("source")),
            str(f.get("commit") or "-")[:COMMIT_CHARS],
            cli_output.utc_minute(f.get("at")),
            _line(f.get("by")),
        )
        for f in files
    ]
    widths = [max(len(c[i]) for c in cells) for i in range(4)]
    return "\n".join(
        "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip() for row in cells
    )


async def _applied(args: argparse.Namespace, agent: Any) -> int:
    """`applied`: the version of each file the namespace last applied. Nothing recorded
    exits 0, so a first CI run takes no base; nothing read exits 1, never as nothing
    recorded."""
    body: dict[str, Any] = {"files_source": args.source} if args.source else {}
    answer = await agent.call(LIST_OP, body)
    namespace = _line(agent.namespace)
    files = answer.get("files")
    if not isinstance(files, list) or cli_output.unapplied(answer, body):
        raise _Stop(1, _OLDER_SERVER_FILES)
    if _files_unread(answer, LIST_OP):
        said = f"could not read the applied versions in {namespace}"
        raise _Stop(1, f"{said}; nothing was decided, run it again")
    if args.json:
        print(_dump((files[0] if files else None) if args.source else files))
    elif files:
        print(render_applied(files))
    elif args.source:
        print(f"No applied version of {_line(args.source)} in {namespace}.")
    else:
        print(f"No applied file in {namespace}.")
    if not args.source and answer.get("files_truncated"):
        print("Showing the 100 latest; name one with --source.", file=sys.stderr)
    cli_output.print_notes(answer)
    return 0


async def _exported_terms(
    agent: Any,
) -> tuple[dict[str, Any], dict[tuple[str, str], dict[str, Any]]]:
    """The namespace's vocabulary as a loom-ontology/1 JSON document, and its terms by
    kind and name: an in-memory apply sends terms with every field as stored."""
    try:
        answer = await agent.call(EXPORT_OP, {"format": "json"})
    except NotFound as e:
        if cli_output.op_not_served(e):
            raise _Stop(1, _OLDER_SERVER_FILES) from e
        raise
    doc = json.loads(str(answer["document"]))
    return doc, {(str(t["kind"]), str(t["name"])): t for t in doc.get("terms") or ()}


async def _in_memory_apply(
    args: argparse.Namespace,
    agent: Any,
    doc: dict[str, Any],
    terms: Sequence[dict[str, Any]],
    done: str,
) -> int:
    """One apply of `terms`, edited from their exported fields, with `only` naming them and
    each term's recorded source kept: the dry run prints the plan's rows; --apply prints
    `done`."""
    body: dict[str, Any] = {
        "document": json.dumps({**doc, "terms": list(terms)}),
        "format": "json",
        "only": [{"kind": t["kind"], "name": t["name"]} for t in terms],
        "keep_source": True,
    }
    plan = await _file_call(agent, PLAN_OP, body, changes=True)
    blocked = _blocked(plan, False)
    if args.dry_run or blocked:
        if args.json:
            print(_dump(plan))
        else:
            lines = render_plan(plan)
            lines += _accept_parents(args, agent, plan, terms)
            lines.append("Nothing was changed." if blocked else APPLY_HINT)
            print("\n".join(lines))
        return 1 if blocked else 0
    try:
        answer = await _file_call(agent, APPLY_OP, {**body, "expect": plan["expect"]}, changes=True)
    except ValidationError as e:
        if (e.detail or {}).get("reason") == "plan_refused":
            raise _plan_refused(e, "read the terms again and run this command again") from e
        raise
    print(_dump(answer) if args.json else done)
    cli_output.print_notes(answer)
    return 0


def _accept_parents(
    args: argparse.Namespace,
    agent: Any,
    plan: Mapping[str, Any],
    terms: Sequence[Mapping[str, Any]],
) -> list[str]:
    """For each term refused while its parent type is pending, the accept of both."""
    parents = {(t["kind"], t["name"]): str(t.get("parent_type") or "") for t in terms}
    lines = []
    for r in plan.get("rows") or ():
        parent = parents.get((r.get("kind"), r.get("name")))
        if parent and (r.get("refusal") or {}).get("reason") == "parent_type_pending":
            note = _type_note(args, agent, r, {"reason": "parent_type_pending", "parent": parent})
            lines.append(f"    {note}")
    return lines


def _listed(names: Sequence[str]) -> str:
    shown = [_line(n) for n in names]
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} and {shown[-1]}"


async def _accept(args: argparse.Namespace, agent: Any) -> int:
    """`accept TERM...`: one apply of the pending terms as accepted, so a pending type and
    its pending parent type are accepted together."""
    if bool(args.names) == bool(args.source):
        raise _Stop(
            2,
            "give pending terms or --source, not both"
            if args.source
            else "give pending terms or --source",
        )
    if args.source:
        return await _accept_source(args, agent)
    keys: list[tuple[str, str]] = []
    for text in args.names:
        kind, name = split_term(text, args.kind)
        kind, term, _answer = await _resolved(agent, name, kind)
        if kind is None or term is None:
            raise _Stop(1, f"no term {_line(name)} in {_line(agent.namespace)}")
        _using(args, name, term)
        keys.append((kind, str(term["name"])))
    doc, exported = await _exported_terms(agent)
    pending = [k for k in dict.fromkeys(keys) if exported.get(k, {}).get("status") == "pending"]
    if not pending:
        raise _Stop(0, f"{_listed([n for _k, n in keys])}: nothing pending to accept")
    terms = [{**exported[k], "status": "accepted"} for k in pending]
    return await _in_memory_apply(
        args, agent, doc, terms, f"Accepted {_listed([n for _k, n in pending])}."
    )


async def _accept_source(args: argparse.Namespace, agent: Any) -> int:
    """`accept --source LABEL`: one apply of every pending term an apply recorded as
    LABEL, as accepted. A starter's label names its version, as each term records it."""
    if args.kind:
        raise _Stop(
            2, f"--source accepts every pending term from {_line(args.source)}; leave out --kind"
        )
    if args.source.startswith(_STARTER_SOURCE) and "@" not in args.source:
        label = _line(args.source)
        raise _Stop(
            2,
            f"--source {label} names no version; give the one its terms record, such as {label}@1",
        )
    answer = await agent.call(LIST_OP, {"status": "pending"})
    keys = [
        (str(e["kind"]), str(e["name"]))
        for e in answer.get("entries") or ()
        if e.get("source") == args.source
    ]
    doc, exported = await _exported_terms(agent)
    pending = [k for k in keys if exported.get(k, {}).get("status") == "pending"]
    if not pending:
        namespace = _line(agent.namespace)
        raise _Stop(
            0, f"no pending term from {_line(args.source)} in {namespace}; nothing to accept"
        )
    terms = [{**exported[k], "status": "accepted"} for k in pending]
    label = _line(args.source.removeprefix(_STARTER_SOURCE))
    done = f"Accepted {len(terms)} {'term' if len(terms) == 1 else 'terms'} from {label}."
    return await _in_memory_apply(args, agent, doc, terms, done)


async def _retire_subtypes(
    args: argparse.Namespace, agent: Any, kind: str, term: Mapping[str, Any]
) -> int:
    """`retire --with-subtypes` or `--detach-subtypes`: one apply that retires the type
    with every live subtype below it, or makes its subtypes top-level and retires it."""
    if kind != "entity_type":
        raise _Stop(2, "--with-subtypes and --detach-subtypes take an entity type")
    name = str(term["name"])
    doc, exported = await _exported_terms(agent)
    live = {
        n: t
        for (k, n), t in exported.items()
        if k == "entity_type" and t.get("status", "accepted") in ("accepted", "pending")
    }
    children: dict[str, list[str]] = {}
    for n, t in live.items():
        children.setdefault(str(t.get("parent_type") or ""), []).append(n)
    if name not in live:
        raise _Stop(0, f"{_line(name)} is {status_word(term)}; nothing to retire")
    if args.with_subtypes:
        below, stack = [], list(children.get(name, ()))
        while stack:
            n = stack.pop()
            if n not in below:
                below.append(n)
                stack += children.get(n, ())
        terms = [{**live[n], "status": "retired"} for n in [*below, name]]
        them = f"its {len(below)} {'subtype' if len(below) == 1 else 'subtypes'}"
        done = f"Retired {_line(name)} and {them}." if below else f"Retired {_line(name)}."
    else:
        below = sorted(children.get(name, ()))
        moved = [{k: v for k, v in live[n].items() if k != "parent_type"} for n in below]
        terms = [*moved, {**live[name], "status": "retired"}]
        now = "is top-level now" if len(below) == 1 else "are top-level now"
        done = (
            f"Retired {_line(name)}; {_listed(below)} {now}."
            if below
            else f"Retired {_line(name)}."
        )
    return await _in_memory_apply(args, agent, doc, terms, done)


_RUNNERS: dict[str, Callable[[argparse.Namespace, Any], Coroutine[Any, Any, int]]] = {
    "list": _list,
    "show": _show,
    "set": _set,
    "stale": _stale,
    "confirm": _confirm,
    "retire": _retire_or_restore,
    "restore": _retire_or_restore,
    "hide": _inherited,
    "unhide": _inherited,
    "follow": _inherited,
    "verbs": _verbs,
    "closure": _closure,
    "try": _try,
    "export": _export,
    "apply": _apply_file,
    "applied": _applied,
    "starters": _starters,
    "accept": _accept,
}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom ontology <action>`. A stop of the command's own prints its line and exits
    with its code; a request that fails raises, as every command's does."""

    async def go() -> int:
        async with _session(args, base_url, defaults_namespace=True) as agent:
            return await _RUNNERS[args.action](args, agent)

    try:
        return asyncio.run(go())
    except _Stop as stop:
        # After anything printed, and on standard error.
        sys.stdout.flush()
        print(f"loom ontology {args.action}: {stop.why}", file=sys.stderr)
        return stop.code
