"""`loom login | logout | whoami | call | token | connect | pointers | curator | skill |
copy-rule | proposals | review | history | corrections | reports | worklist | holds | audit |
compliance | erasure | sources | live | memory | namespace | instructions | repo-group | docs |
agent-use | rename-plan | lookup | suites | definitions | ontology | facts | learnings |
stewardship | tasks | git-hook | session | runs | guardrails | why | pr | catch-up |
questions | parity | scip-upload`:
use a Loom server from the terminal with the session `loom login` stores. They are the
Python SDK's commands (`loom.cli`), so the CLI and `loom.login()` share one implementation and one
credentials file; `main` hands their arguments straight to the SDK's parser.
Registered here by name only, so `loom --help` lists them."""

from __future__ import annotations

import sys
from typing import Any

SDK_COMMANDS = {
    "login": "Sign in to a Loom server on any browser with a one-time code.",
    "logout": "End the stored session on the server and forget it here.",
    "whoami": "Show who the server verifies you as, with the credential a call sends.",
    "call": "Call any operation or API route with the stored session (`loom call --help`).",
    "token": "Make, list and revoke your own tokens for CI and agents (`loom token --help`).",
    "connect": "Print the dashboard link to connect your own Google, Notion or Linear account.",
    "pointers": "Print the code pointer block for the task prompt on standard input.",
    "curator": "Report what in a namespace needs a person, ask a model about chosen proposals, "
    "set its curator mode and name its reminders inbox (`loom curator --help`).",
    "skill": "List and read the server's skills, check a skill folder, save one as a draft, "
    "publish, reject, archive or delete it, write a published skill to a folder, report "
    "which revisions were fetched, and fork another namespace's skill (`loom skill --help`).",
    "copy-rule": "Preview a namespace's copy rule or run it to propose each new match for "
    "review, consent to its schedule, and list a namespace's rules (`loom copy-rule --help`).",
    "proposals": "List a namespace's pending proposals, read one whole, accept or reject by "
    "the hash of the text that was read, and read or set the namespace's review rule "
    "(`loom proposals --help`).",
    "review": "List the decisions of meetings and chat, email and issue threads that wait "
    "for review, read one with the quote it was mined from, and confirm, edit, mark wrong or "
    "withdraw by the hash of the text you read (`loom review --help`).",
    "history": "Read what a memory key or a namespace held at another time, or what a run "
    "was served, with what the answer covers (`loom history --help`).",
    "corrections": "List a namespace's corrections, read one, cancel an open one, and accept "
    "or reject a change plan (`loom corrections --help`).",
    "reports": "List a namespace's reports on memories and documents, read, file and settle "
    "one, and ask to remove a meeting or thread (`loom reports --help`; `loom report` prints a "
    "bug report about Loom itself).",
    "worklist": "Print what waits for a person's decision in a namespace, by kind, and one "
    "kind's rows (`loom worklist --help`).",
    "holds": "Place, change, list, read and release a namespace's legal holds, with what each "
    "covers and what a release lets run (`loom holds --help`).",
    "audit": "Check whether and why one document was deleted, and print a team vocabulary "
    "term's history (`loom audit --help`).",
    "compliance": "Export an org's evidence pack and verify a pack offline; remove "
    "namespaces from the labels of a target's labelled rows, or mark a run's Declared "
    "complete writes reviewed, after a dry run (loom compliance --help); the operator's "
    "loom compliance verify-chain checks the audit chain with database access.",
    "erasure": "Erase what is filed under a user id or namespaces; preview one person's "
    "words and items across a namespace's sources, with the accounts matched, what could not "
    "be checked, names they may appear under and titles that name them, and erase what the "
    "preview answered; export what Loom holds for a user, namespaces or a preview into one "
    "file; follow the erasures, and list or remove the words they keep out of later syncs "
    "(`loom erasure --help`).",
    "sources": "Read and change one source's retention and exclusion rules, previewed and "
    "confirmed, turn a Zoom source's recording links on or off, and print the catalogue's "
    "cards with their lint findings (`loom sources --help`); adding a source or its channels "
    "is the server CLI's `loom knowledge source`.",
    "live": "Connect a live source, approve its spec by digest, check, rotate and remove it, "
    "and run one of its named operations (`loom live --help`).",
    "memory": "Write, read and search memories (`loom memory set|get|search`, as `loom call "
    "memory.set|get|search`); preview one change over a set of memories and apply a plan "
    "file; preview the merges of an agent's near-duplicates and merge the clusters named by "
    "hash; make a memory kept for one session, branch or person apply everywhere; list, "
    "dismiss and undecline user corrections; list the memories to consider removing, and "
    "expire them or lower their confidence; write a live copy of a memory into another "
    "namespace now; import a memory store exported as JSON lines in idempotent batches, "
    "previewed with --dry-run and continued with --resume (`loom memory --help`).",
    "namespace": "List the namespaces you reach, show and set a namespace's settings, list "
    "and apply its tune drafts, take a namespace up, join one and decide join requests "
    "(`loom namespace --help`).",
    "instructions": "Render one instruction file into the files other coding agents read, "
    "and check the copies for drift (`loom instructions --help`).",
    "repo-group": "List, set and delete the repository groups of an org: named sets of code "
    "namespaces a maintainer of every member edits (`loom repo-group --help`).",
    "docs": "Loom's documents from a terminal with the stored session (`loom docs --help`; "
    "`loom knowledge`, in the server package, manages their sources and schema checks).",
    "agent-use": "Print how coding agents used the code index, one row per repository "
    "(`loom agent-use --help`).",
    "rename-plan": "Print the code index's plan to rename a definition, or with `--patch` "
    "the whole diff for `git apply` (`loom rename-plan --help`).",
    "lookup": "Print where a name is defined, what calls it, or what a file declares, from the "
    "code index of this checkout's repository, one place a line (`loom lookup --help`).",
    "suites": "List and read a namespace's regression suites, publish one from a file, retire "
    "one, dismiss drafts, read or record case results, and draw, label and report on a "
    "decision sample (`loom suites --help`).",
    "definitions": "List a namespace's definition drafts and the names whose definitions "
    "differ, and record by hash that two both apply or disagree, or withdraw that record "
    "(`loom definitions --help`).",
    "ontology": "List, read and edit a namespace's team vocabulary (usage notes, aliases, code "
    "refs, parent types, transitive verbs), list its entity types as a tree, follow a "
    "transitive relation, confirm stale terms and try a prompt (`loom ontology --help`).",
    "facts": "Read a namespace's entity graph under its registered relation names: facts, "
    "an entity's neighbours, a walk and a path (`loom facts --help`).",
    "learnings": "List the candidates that wait for review in a namespace, read one whole, "
    "and accept, reject or rewrite it, a curator's draft by the hash of the text read "
    "(`loom learnings --help`).",
    "stewardship": "List who answers for a namespace's shared memories and documents, read "
    "one with its reviews, assign a steward, and record a review by the hash of the content "
    "read (`loom stewardship --help`).",
    "tasks": "List the tasks of an inbox or the ones you posted, read one with a weekly "
    "reminder's counts, and accept, complete, dismiss or reassign it (`loom tasks --help`).",
    "git-hook": "Add or remove the opt-in Loom-Run commit trailer hook in a repository, and "
    "say whether it is installed (`loom git-hook --help`).",
    "session": "Print what one coding session cost and which memories it was served, or list "
    "sessions (`loom session --help`).",
    "runs": "List your active runs and a PR's runs, read one run whole, grade a closed run "
    "and retract a run's credit (`loom runs --help`; `loom history run` prints the text a "
    "run was served).",
    "guardrails": "Show, set and clear the extraction rules of an org or a namespace, "
    "list, add, remove and sweep the patterns a namespace never saves, and keep outbound "
    "screen terms (`loom guardrails --help`).",
    "why": "Print why lines of a file exist: the merged pull requests that last changed them, "
    "the runs behind each and the decisions linked to the file (`loom why --help`).",
    "pr": "Preview and apply the Loom decisions block of a pull request's description "
    "through gh (`loom pr decisions --help`).",
    "catch-up": "Print what merged in a folder, a file or a symbol since your last catch-up "
    "there, with the runs behind each pull request (`loom catch-up --help`).",
    "questions": "List the agent questions for you, read one, answer it or dismiss it "
    "(`loom questions --help`).",
    "parity": "Replay a baseline system's recorded queries under read-only tokens and report "
    "coverage, recall and identifier parity (`loom parity --help`).",
    "scip-upload": "Send a SCIP index or delta built on this host to a code namespace's "
    "compiler tier (`loom scip-upload --help`).",
}
# The SDK families whose name a server command family shares: `loom --help` lists the
# server's parser, whose help is the SDK's line, and `main` hands every subcommand but the
# server's own to the SDK.
SHARED_FAMILIES = frozenset({"compliance"})
# The server's own subcommand of a shared family. It reads the server's ClickHouse, so it
# runs with the checkout's .env, as every server command does.
VERIFY_CHAIN = ["compliance", "verify-chain"]


def runs_sdk_command(argv: list[str]) -> bool:
    """Whether `loom <argv>` is the SDK's command, which runs with the user's session and
    never the checkout's .env: one of `SDK_COMMANDS`, less `VERIFY_CHAIN`."""
    return bool(argv) and argv[0] in SDK_COMMANDS and argv[:2] != VERIFY_CHAIN


def run_sdk_command(argv: list[str]) -> int:
    try:
        from loom.cli import main
    except ImportError:
        print(
            f"loom {argv[0]} needs the Python SDK: pip install clickhouse-loom "
            "(from a clone: pip install ./sdk/python)",
            file=sys.stderr,
        )
        return 1
    return main(argv, prog="loom")


def add_login_parsers(sub: Any) -> None:
    """A parser per SDK command, for `loom --help`. A name a server parser registered first
    keeps that parser: argparse refuses a second one, which would stop every command from
    building its parser."""
    for name, help_text in SDK_COMMANDS.items():
        if name in sub.choices:
            continue
        sub.add_parser(name, help=help_text, add_help=False)
