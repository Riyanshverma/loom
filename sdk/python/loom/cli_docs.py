"""`loom docs`: Loom's documents from a terminal, with the stored session (`loom login`).
`loom knowledge`, in the server package, manages their sources and schema checks;
`loom docs` needs only the SDK and reaches any server you signed in to.

  loom docs ls docs/adr/
  loom docs cat docs/adr/0001.md --lines 10:40 -n
  loom docs grep -i 'token validation' docs/
  loom docs search 'token validation' --since 2026-12-01
  loom docs stale --repo widgets
  loom docs covering src/auth/token.ts
  loom docs covering --changed
  loom docs confirm docs/specs/auth.md --repo widgets --section 'Token validation' \\
      --seen a1b2c3d4e5f6 --note "the change kept the token check"
  loom docs enable --repo widgets
  loom docs recheck-hidden --namespace team --apply
  loom docs check --changed
  loom docs from-code services/upload --repo widgets
  loom docs drafts
  loom docs publish --row 1
  loom docs deleted docs/

Every command acts in `--namespace` (default: your token's default namespace, as
`loom call` reads it; for `from-code`, the repository's trunk). `ls`, `grep`, `covering`
and `search` take a comma-separated list there (`--namespace docs,docs-internal`): they act
in the first name and also read the others; every other command takes one name. `--repo`
names a repository by its code namespace, owner/name, host/owner/name, remote URL or id. A
document is its source_uri, its `knowledge:<namespace>/<source_uri>` address, or with
`--repo` its path in the repository; with neither `--namespace` nor `--repo`, a file of
the current checkout is that repository's document when the checkout's origin is a
repository this server indexes.

What the server did not apply or could not read is printed on standard error after the
output; with `--json`, only when standard output does not hold the answer, which carries
both.

Exit 0 when the command did what was asked, 1 for a negative answer (nothing to print, no
passage, a declined prompt, a section not confirmed), 2 when it could not run: a usage
error, no terminal for what a person must do, a refusal of the server, a server out of
reach, an unknown target, or a field or an operation the server does not support.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import posixpath
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, TextIO

from loom import _checkout
from loom.cli_declaration import agent_options
from loom.cli_default_namespace import (
    code_org,
    command_name,
    take_default_namespace,
    take_identity,
)
from loom.credentials import SERVER_HELP
from loom.errors import LoomError, NotAppliedError

if TYPE_CHECKING:
    from loom.agent import Agent

EXIT_OK, EXIT_NEGATIVE, EXIT_FAILED = 0, 1, 2
# Every string a `loom docs` command prints of its own, by key; `loom call` prints
# `cli.no_terminal` and `cli.declined` too, and a command that prints a refusal through
# `refused_lines` prints `cli.refused_field`, `cli.refused_row` with its
# `cli.refused_row_user` and `cli.refused_row_session`, and `cli.refused_more` under it.
CLI_TEXT: Mapping[str, str] = {
    "cli.refused": "loom docs {cmd}: {message} ({reason})",
    # One line a field of a refused request, under the refusal.
    "cli.refused_field": "  {where}: {message}",
    # One line a memory row a refused restore or rollback names, under the refusal: its
    # key and agent, then the user and the session it has (`who`). Each name stands
    # between quotes (`_quoted`), so a key that ends as the line does reads as a key.
    "cli.refused_row": "  {key} (agent {agent}{who})",
    "cli.refused_row_user": ", user {user}",
    "cli.refused_row_session": ", session {session}",
    # After the field lines: how many errors the server counted and did not list, and
    # after the row lines how many rows. The server package's commands and the dashboard
    # count in the same words.
    "cli.refused_more": "  and {n} more not listed",
    # What a command refuses before it sends a request.
    "cli.usage": "loom docs {cmd}: {message}",
    "cli.not_supported": "this server does not support {field}; nothing was {what}",
    "cli.no_terminal": "{cmd}: a person must run this in their own terminal; agents: tell the user",
    "cli.declined": "nothing was changed",
    "cli.no_such_document": "loom docs {cmd}: {address}: no such document",
    "cli.repo_unknown": "loom docs {cmd}: {ref}: unknown to this server, or you cannot read it",
    # For a reference nothing is sent for, and for one that is not printed: no value. It
    # offers what names any repository: one whose path has one part has no id.
    "cli.repo_not_named": (
        "loom docs {cmd}: --repo, or without it the origin of this checkout, names no "
        "repository; pass --repo with the host and path of the repository (no @, ? or #), "
        "its repo:<id> or its code namespace"
    ),
    "cli.repo_ambiguous": (
        "loom docs {cmd}: {ref} names more than one repository ({names}); name one by its "
        "code namespace"
    ),
    "cli.repo_no_address": (
        "loom docs {cmd}: {repo}: its entry names no host, owner and name, so its files have "
        "no document address"
    ),
    "cli.repo_needed": (
        "loom docs {cmd}: name the repository with --repo; this directory is not a checkout of one"
    ),
    "cli.enable_already_on": "{repo}: repository documents are already on ({paths})",
    "cli.enable_not_admin": (
        "loom docs enable: only an admin of {repo} can turn on repository documents; ask one "
        "to run {cmd}"
    ),
    "cli.enable_paths": "Paths: {paths}",
    "cli.enable_prompt": "Turn on repository documents for {repo}? [y/N] ",
    "cli.enable_done": (
        "repository documents are on for {repo}; the next ingest pass brings the files over"
    ),
    "cli.location_repository": "{repo_path} › {section}",
    "cli.location": "[{uri}] {section}",
    "cli.location_document": "(whole document)",
    "cli.scope_usage": "loom docs {cmd}: name --repo or --namespace, not both",
    # `--namespace` split at its commas (`split_namespace`).
    "cli.namespace_one": (
        "--namespace names one namespace here; ls, grep, covering and search take a "
        "comma-separated list"
    ),
    "cli.namespace_none": "--namespace lists no namespace",
    "cli.stale_ahead": ", your {trunk} is {n} commits ahead",
    "cli.stale_refresh_hint": " (--refresh checks now)",
    "cli.stale_refresh_refused": (
        "loom docs stale: could not refresh {repo} ({message}); listing what Loom last checked"
    ),
    # Printed class by class, a class of no mark left out.
    "cli.stale_counts": (
        "{a} possibly stale sections · {b} code changed (body) · {m} code moved · {r} back "
        "to anchored text"
    ),
    "cli.label.code_changed_body": "[code changed (body)]",
    "cli.label.code_moved": "[code moved]",
    "cli.label.back": "[code back to anchored text]",
    "cli.label.back_source": "[source back to the revision it was built from]",
    "cli.stale_by": "by {author}",
    # Who changed a decision a document rests on, and the day (UTC) when the server names it.
    "cli.stale_by_decision": "{kind} by {who} on {date}",
    "cli.stale_by_decision_undated": "{kind} by {who}",
    "cli.stale_confirm": '{cmd} --note "<why it still holds>"',
    "cli.stale_confirm_source": '{cmd} --note "<why it still holds>"',
    "cli.stale_confirm_decision": '{cmd} --note "<why it still holds>"',
    # A decision mark lists under the namespace of the document resting on the decision.
    "cli.stale_decision_hint": (
        "No decision marks on {repo}'s documents; for documents in another namespace: loom "
        "docs stale --namespace <namespace> --cause decision."
    ),
    "cli.stale_needs_writer": (
        "confirming this needs writer on {namespace}; ask a writer of it, or an admin of it "
        "to grant you writer"
    ),
    "cli.stale_by_commit": "{c} ({author}): {n} sections",
    "cli.stale_by_source": "built from: {n} documents",
    # What this checkout's copy of a marked section of its own repository means.
    "cli.stale_fixed": "fixed in your checkout",
    "cli.stale_fixed_confirm": "clears when your change reaches trunk; don't confirm",
    "cli.stale_predates": "your checkout predates {c}",
    "cli.covering_usage": "loom docs covering: name a path, --symbol or --changed",
    "cli.covering_header.one": "{path} in {repo}: 1 covering section",
    "cli.covering_header.many": "{path} in {repo}: {n} covering sections",
    "cli.covering_anchor.symbol": "describes {name}",
    "cli.covering_anchor.file": "covers {path}",
    "cli.covering_anchor.glob": "covers {declared}",
    # Covering rows may be unmarked, so the class a stale listing leaves bare has a label.
    "cli.label.possibly_stale": "[possibly stale]",
    "cli.covering_not_in_hook": "not in your hook: {reason}",
    "cli.covering_reason.not_taken_up": "not taken up",
    "cli.covering_reason.host_loaded": "loaded by the agent already",
    "cli.covering_reason.glob_without_prefix": "glob without a folder",
    "cli.covering_more": "{n} more: {cmd}",
    # Past --limit's bound no command lists more.
    "cli.covering_nearest": "the nearest {n} of {total} covering sections are listed",
    "cli.covering_changed_cut": "{n} more changed files were left out; name them one at a time",
    "cli.covering_changed_failed": (
        "loom docs covering: git could not list this checkout's changes against {base}"
    ),
    "cli.covering_changed_no_checkout": (
        "loom docs covering: --changed reads a git checkout; this directory is not one"
    ),
    "cli.covering_changed_none": "the branch changes no file against {base}",
    "cli.covering_none.one": "1 changed file has no covering section",
    "cli.covering_none.many": "{m} changed files have no covering section",
    "cli.row_missing": (
        "loom docs confirm: no row {n} in a listing from this server and org; run `{listing}` first"
    ),
    "cli.row_changed": (
        "row {n}: the mark changed since the listing; run `{listing}` and read the change first"
    ),
    "cli.row_changed_note": "  now: {note}",
    "cli.confirm_usage": (
        "loom docs confirm: name one of: a document with --section <heading> or --document, "
        "--row <n>, or --commit <commit> with --moved, --body or --returned"
    ),
    "cli.confirm_seen_usage": (
        "loom docs confirm: name what you read: --seen <commit> for a code mark, "
        "--document with --seen-revision <source>@<n> (and --mark <mark_id> for a source no "
        "longer available) for a built-from mark, or --document with --seen-decision "
        "<namespace>/decision:<hex>@<n> for a decision mark"
    ),
    "cli.confirm_bad_seen_revision": (
        "loom docs confirm: --seen-revision takes <source>@<revision>, or "
        "<source>@<revision>:deleted for a deleted source's last revision"
    ),
    "cli.confirm_bad_seen_decision": (
        "loom docs confirm: --seen-decision takes <namespace>/decision:<16 hex>@<version>"
    ),
    "cli.confirm_done": "confirmed {location}",
    "cli.confirm_not_open": (
        "{location}: not confirmed; it has no open mark now (cleared, or its text changed "
        "since the listing); run `{listing}`"
    ),
    "cli.confirm_revision_moved": (
        "{location}: not confirmed; the document changed since it was read; run `{listing}`"
    ),
    "cli.confirm_prompt": "{location} is {why}; confirm it as you? [y/N] ",
    "cli.confirm_why.protected": "protected",
    "cli.confirm_why.agent_drafts": "under Agent drafts",
    "cli.confirm_commit_list": (
        "{n} sections where {c} {what}; each is confirmed with its own seen commit:"
    ),
    "cli.confirm_commit_what.moved": "moved the code",
    "cli.confirm_commit_what.body": "changed only bodies",
    "cli.confirm_commit_what.returned": "changed code that is now back as the text describes it",
    "cli.stale_draft": "draft waiting ({author}, {age}): {cmd}",
    "cli.diff_needs_uri": "loom docs {cmd}: name the document with --uri",
    # The review of agents' document drafts and the rules that hold them.
    "cli.review.draft_row": (
        '[{n}] {uri}  {id} by {author}, {age}, base revision {base}, {size}: "{note}"'
    ),
    "cli.review.draft_row_new": (
        "[{n}] {uri}  {id} by {author}, {age}, a new document replacing {replaces}, {size}: "
        '"{note}"'
    ),
    "cli.review.draft_row_code": (
        '[{n}] {uri}  {id} Loom, from code at {author}\'s request, {age}, {base}, {size}: "{note}"'
    ),
    "cli.review.row_base_new": "a new document",
    "cli.review.row_base": "base revision {base}",
    "cli.review.none": "no document draft waits for review",
    "cli.review.decided_header": "Outdated or decided in the last 30 days:",
    "cli.review.decided_row": "{id} {uri}: {state}{by}{note}",
    "cli.review.usage": "loom docs {cmd}: name a draft id or --row <n>",
    "cli.review.row_missing": (
        "loom docs {cmd}: no row {n} in a drafts listing from this server and org; run "
        "`{listing}` first"
    ),
    "cli.review.no_draft": (
        "loom docs {cmd}: {id}: no such draft of {address}, or you cannot read it"
    ),
    "cli.review.id_ambiguous": (
        "loom docs {cmd}: {id} starts more than one draft id of {address}; give the whole id"
    ),
    "cli.review.not_open": (
        "loom docs {cmd}: draft {id} is {state}; only an open draft is published"
    ),
    "cli.review.change_note": "Change note: {note}",
    "cli.review.authors": "{draft} against {published}",
    "cli.review.authors_code": (
        "Drafted from code by Loom at {author}'s request against {published}"
    ),
    "cli.review.base": "Builds on revision {base}; written {age} ago",
    "cli.review.base_new": "A new document; written {age} ago",
    "cli.review.state": "This draft is {state}: {note}",
    "cli.review.creates": "Publishing creates {uri}",
    "cli.review.replaces": "Publishing marks replaced:",
    "cli.review.replaced": "  {name}",
    "cli.review.replaced_refused": "  {name}: you cannot replace it, so publishing is refused",
    "cli.review.sources": "Publishing records it built from:",
    "cli.review.source.live": "  {name} at revision {revision}",
    "cli.review.source.revised": "  {name} at revision {revision}, since revised to {now}",
    "cli.review.source.deleted": "  {name} at revision {revision}, since deleted",
    "cli.review.source_refused": "  a source you cannot read or record: publishing is refused",
    "cli.review.unreplaces": "Publishing no longer marks replaced:",
    "cli.review.unrecords": "Publishing no longer records it built from:",
    "cli.review.unread": "  a document you cannot read",
    "cli.review.clears": "Publishing clears:",
    "cli.review.after_draft": "Opened after this draft; publishing does not address it:",
    "cli.review.mark": "  {section}",
    "cli.review.outdates": "Publishing outdates the open drafts {drafts}",
    "cli.review.synced": "{source} syncs this document: its next sync replaces what you publish",
    "cli.review.stat": "{plus} added, {minus} removed",
    "cli.review.publish_prompt": "Publish draft {id} of {uri} as revision {revision}? [y/N] ",
    "cli.review.reject_prompt": "Reject draft {id} of {uri}? [y/N] ",
    "cli.review.publish_prompt_new": "Publish draft {id}, creating {uri}? [y/N] ",
    "cli.review.publish_prompt_links": (
        "Publish the links of draft {id} of {uri}, keeping revision {revision}? [y/N] "
    ),
    "cli.review.published": "published draft {id} of {uri} as revision {revision}",
    "cli.review.published_links": (
        "published the links of draft {id} of {uri}; revision {revision} stays live"
    ),
    "cli.review.rejected": "rejected draft {id} of {uri}",
    "cli.review.protect_usage": "loom docs {cmd}: name a document or --prefix <prefix>, not both",
    "cli.review.namespace_unknown": "loom docs {cmd}: {namespace}: no such namespace or collection",
    "cli.review.prefix_what": "every document of {namespace} under '{prefix}', now and later",
    "cli.review.protect_prompt": "Protect {what}? [y/N] ",
    "cli.review.unprotect_prompt": "Remove the protection of {what}? [y/N] ",
    "cli.review.protected": "protected {what}",
    "cli.review.unprotected": "removed the protection of {what}",
    "cli.review.prefix_unchanged": "{what}: already protected",
    "cli.review.prefix_absent": "{what}: no such protected prefix",
    "cli.review.children_without": "collections inside {namespace} without this rule: {names}",
    "cli.review.policy": "{namespace}: document review is {policy}{by}",
    "cli.review.policy_unchanged": "{namespace}: document review is already {policy}",
    "cli.review.policy_change": "setting document review of {namespace} to {policy}: {what}",
    "cli.review.policy_what.agent_drafts": (
        "an agent's text edit of a published document waits as a draft a person publishes or "
        "rejects, and its other changes to one are refused"
    ),
    "cli.review.policy_what.off": (
        "agents' edits of published documents are published; drafts already waiting stay decidable"
    ),
    "cli.review.policy_apply": "nothing was changed; to set it, run {cmd}",
    "cli.review.policy_prompt": "Set document review of {namespace} to {policy}? [y/N] ",
    "cli.review.policy_done": "{namespace}: document review is now {policy}",
    "cli.files.ls_stopped": "loom docs ls: stopped after {n} entries; list a deeper prefix",
    "cli.files.replaced": "loom docs cat: {address}: replaced by {replacer}: read that one instead",
    "cli.files.replaced_unreadable": (
        "loom docs cat: {address}: replaced by a document you cannot read"
    ),
    "cli.files.turns_alone": "loom docs cat: --turns takes no --lines, -n or --fresh",
    "cli.files.turns_one_address": "loom docs cat: --turns reads one address",
    "cli.files.cat_orgs": (
        "loom docs cat: the addresses are in more than one org ({orgs}); read each org's "
        "documents in a cat of its own"
    ),
    "cli.files.pages_alone": (
        "loom docs cat: --chars and --reply-chars take no --lines, -n or --turns"
    ),
    # A paged read that stopped short, after what it printed: where, then why.
    "cli.files.stopped": "loom docs cat: {address}: stopped at character {at} of {total}: {why}",
    "cli.files.stopped_at": "loom docs cat: {address}: stopped at character {at}: {why}",
    "cli.files.cut_short": "the server cut its answer and names no call that reads on",
    "cli.files.changed": "the document changed between two pages, which do not join; read it again",
    "cli.files.unsupported": "this server does not support {field}",
    # What --fresh says of each document printed, after the documents: `outcome` is
    # changed or unchanged, or the state of one no longer present at its source.
    "cli.files.fresh": "{address}: fresh: read {read_at}, {outcome}",
    # For an entity, how many rows its live operation read (--json prints them), and
    # whether rows were left out.
    "cli.files.fresh_rows": "{address}: fresh: read {read_at}, rows: {n}",
    "cli.files.fresh_rows_cut": "{address}: fresh: read {read_at}, rows: {n}, more left out",
    "cli.files.fresh_unavailable": "{address}: fresh unavailable: {reason}",
    "cli.files.no_turns": "loom docs cat: {address}: no turns (time_precision: {precision})",
    "cli.files.not_discussion": "loom docs cat: {address}: not a meeting or chat document",
    "cli.files.grep_stopped": (
        "loom docs grep: stopped after {n} lines; narrow the pattern or the prefix, or raise "
        "--limit"
    ),
    "cli.search.live_sources": (
        "live_sources is not read here: loom call knowledge.search prints the live section"
    ),
    "cli.search.whole_alone": "--whole needs --exact",
    "cli.search.where_revision": "revision {n}",
    "cli.search.speakers_more": "{names} and {n} more",
    "cli.search.where_created": "created {at}",
    "cli.search.where_from": "synced from {name}",
    "cli.search.where_from_kind": "({kind})",
    "cli.search.where_authority": "authority {authority}",
    "cli.search.where_recorded": "recorded {at}",
    "cli.search.where_key": "key {path}",
    "cli.search.where_page": "page {n}",
    "cli.search.where_pages": "pages {a}-{b}",
    "cli.search.where_slide": "slide {n}",
    "cli.search.where_slides": "slides {a}-{b}",
    "cli.search.where_row": "row {n}",
    "cli.search.where_rows": "rows {a}-{b}",
    "cli.search.where_line": "line {n}",
    "cli.search.where_lines": "lines {a}-{b}",
    "cli.search.and": " and ",
    "cli.search.scores": "score {score}  similarity {similarity}",
    "cli.search.score_lexical": "lexical {score}",
    "cli.search.score_keys": "keys {keys}",
    "cli.search.score_folded": "folded {n}",
    "cli.search.score_noise": "noise",
    "cli.search.not_scored": "not scored: ordered by date",
    "cli.search.ranked": "ranked by: {parts}",
    "cli.search.ranked_recent": "ranked by: date, newest first",
    "cli.search.vector": "vector search {methods}",
    "cli.search.vector_scanned": "vector search {methods} ({reasons})",
    "cli.search.method.hnsw": "hnsw index",
    "cli.search.method.brute_force": "brute force",
    # Why a search ranked a namespace by a scan rather than by its method, by the
    # server's word.
    "cli.search.skip.building": "index building",
    "cli.search.skip.merging": "index merging",
    "cli.search.skip.filtered": "filtered search",
    "cli.search.skip.permission": "label removals",
    "cli.search.skip.page_size": "large page",
    "cli.search.skip.version_resolved": "past record time",
    "cli.search.skip.requested": "brute force requested",
    "cli.search.skip.unverified": "index not verified",
    "cli.search.skip.failed": "index failed",
    "cli.search.skip.cold": "index not loaded",
    "cli.search.skip.below_min_size": "below graph minimum",
    "cli.search.lexical": "lexical search {methods}",
    "cli.search.reranked": "reranked by {name}",
    "cli.search.tie": (
        "more passages matched the words equally than the page holds, so the closest in "
        "meaning are shown"
    ),
    "cli.search.not_searched": "not searched: {names}; name one with --namespace to search it",
    "cli.search.not_searched_more": " and {n} more",
    "cli.search.more": "more: --cursor {cursor}",
    "cli.search.more_page": "more: --page {page}",
    "cli.hidden.counts": "{namespace}: {n} not checked ({m} with a stored original, {k} without)",
    "cli.hidden.effect": (
        "With --apply each document with a stored original is re-extracted from it. One "
        "whose extracted text differs from its live revision is reported as text_changed and "
        "left as it is: nothing is published, no mark is raised, no draft is outdated. "
        "Documents without a stored original stay not checked."
    ),
    "cli.hidden.skipped": "{namespace}: skipped ({message})",
    "cli.hidden.unread": (
        "{namespace}: the server could not count the documents not checked; run it again"
    ),
    "cli.hidden.replaced": (
        "the last run's progress file is replaced; --resume continues it instead"
    ),
    "cli.hidden.progress": (
        "{namespace}: {done} documents: {checked} checked, {text_changed} text_changed, "
        "{no_original} no_original, {gone} gone, {conflict} conflict, {failed} failed"
    ),
    "cli.hidden.left": (
        "{namespace}: still not checked: {n} ({k} without a stored original, {t} whose text "
        "changed: ingest them again to publish the new text)"
    ),
    "cli.check.usage": (
        "loom docs check: name a document, --repo, --namespace, --changed or --local"
    ),
    "cli.check.checkout_usage": (
        "loom docs check: --changed or --local checks this checkout: name one of them, with no "
        "document or --namespace beside it"
    ),
    "cli.check.checkout_codes": (
        "loom docs check: --changed and --local check only {checked}, not {codes}"
    ),
    "cli.check.code_missing": (
        "this server does not run the document check {code}; nothing was checked"
    ),
    "cli.check.header": "{target}: document checks",
    "cli.check.finding": "{code}  {severity}  documents: {count}{status}",
    "cli.check.finding_repositories": "{code}  {severity}  repositories: {count}{status}",
    "cli.check.counts": "counts",
    "cli.check.not_counted": "not counted (--codes)",
    "cli.check.place": "  {where}  {detail}",
    "cli.check.place_group": "  group {group}  {where}  {detail}",
    "cli.check.place_boilerplate": "  shared boilerplate  {where}  {detail}",
    "cli.check.low": "  {repo}: {value} {share}",
    "cli.check.remedy": "  remedy: {remedy}",
    "cli.check.note": "  note: {note}",
    "cli.check.not_checked": "{code}: not checked: {reason}",
    "cli.check.precision": "  precision over {days} days: {buckets}",
    "cli.check.confirms": (
        "  confirms: {n}, by agents or unattended {share} · open longer than {days} days: {old}"
    ),
    "cli.check.anchor": "  {where}  `{declared}` ({channel} {kind}): {state}",
    "cli.check.anchor_totals": "anchors of {n} documents by state and channel: {totals}",
    "cli.check.state.missing": "missing — nothing at the indexed head",
    "cli.check.state.unresolved": "unresolved — no definition by that name",
    "cli.check.state.ambiguous": "unresolved — several definitions by that name",
    "cli.check.state.repository_unknown": (
        "not compared — the repository is unknown to this server, or you cannot read it"
    ),
    "cli.check.state.not_indexed": "not compared — the repository is not indexed yet",
    "cli.check.state.no_repository_scope": "not compared — the document names no repository",
    "cli.check.summary": "findings that count: {codes}",
    "cli.check.summary_clean": "no finding counts",
    "cli.check.no_checkout": (
        "loom docs check: --changed and --local read a git checkout; run it inside one"
    ),
    "cli.check.no_base": (
        "loom docs check: this checkout does not hold {base} or its history; fetch the base "
        "branch (actions/checkout with fetch-depth: 0)"
    ),
    "cli.check.local_no_base": (
        "loom docs check: this checkout does not hold {base}; a symbol anchor resolves after "
        "merge only in an untracked file"
    ),
    "cli.check.git_failed": "loom docs check: git could not list this checkout's files",
    "cli.check.no_files": "no Markdown file to check",
    "cli.check.outside": "{path}: its real path is outside the checkout; not checked",
    "cli.check.dangling": "{path}: a symbolic link to nothing; not checked",
    "cli.check.too_large": "{path}: over 1 MiB, not checked",
    "cli.check.checkout_header": (
        "{repo}: {n} Markdown files of this checkout, against the code indexed at {commit}"
    ),
    "cli.check.not_indexed": "no commit yet",
    "cli.check.file": "{path}",
    "cli.check.file_not_selected": (
        "{path}  (the repository's document paths do not select it: it is not a document)"
    ),
    "cli.check.text_anchor": "  {code}  {where}  `{declared}` ({channel} {kind}): {state}{status}",
    "cli.check.text_resolves": (
        "  anchor_broken  {where}  `{declared}` ({channel} {kind}): {state}; resolves after merge"
    ),
    "cli.check.text_warning": "  {code}  {where}  {text}{status}",
    "cli.check.text_link": "  {code}  {where}  link to `{link}`: no Loom document there{status}",
    "cli.check.text_note": "{code}: {note}",
    # `loom docs deleted`: why each document was deleted (`deleted_reason`; `person` for
    # "" too), what a restore brings back, and the lines under it.
    "cli.deleted.person": "deleted{who}",
    "cli.deleted.moved": "moved to {where}{who}",
    "cli.deleted.source_retired": "deleted{who}; {cause}: {source} was removed",
    "cli.deleted.store_retired": "deleted; {cause}: {source} no longer lists it",
    "cli.deleted.copy_expired": "deleted; {cause}: {source}'s connection expired or lost access",
    "cli.deleted.excluded": "excluded from {source}{who}",
    "cli.deleted.decisions": "  {n} decisions come back if restored by {until}",
    "cli.deleted.decisions_one": "  1 decision comes back if restored by {until}",
    "cli.deleted.decisions_gone": "  its decisions won't come back",
    "cli.deleted.note_store": "  note: {source}'s next sync may delete it again",
    "cli.deleted.note_copy": (
        "  note: {source}'s next sync imports a fresh copy once its access is verified, and "
        "may delete this one"
    ),
    "cli.deleted.restore": "  restore: {command}",
    "cli.deleted.past_retention": "  past {source}'s {days}-day retention",
    "cli.deleted.not_restorable": (
        "  not restorable: a restore would be deleted for good at {source}'s next retention pass"
    ),
    "cli.deleted.let_in": "  let back in: {command}",
    "cli.deleted.move_back": "  not restorable here: restore it, or move it back, from {where}",
    "cli.deleted.more": "more: {command}",
    # `loom docs from-code`: a drafted document, who publishes it and the review commands;
    # a tree's rows, why it stopped and the command that goes on; what was left out.
    "cli.from_code.one": (
        "{uri} in {namespace}  draft {id}  {facts} facts, {checked} citations checked, "
        "{dropped} dropped, {purpose}"
    ),
    "cli.from_code.held": (
        "Held as a draft; nobody's search returns it until {publisher} publishes it."
    ),
    "cli.from_code.review": "Review:  loom docs diff {id} --uri knowledge:{namespace}/{uri}",
    "cli.from_code.publish": "Publish: loom docs publish {id} --uri knowledge:{namespace}/{uri}",
    "cli.from_code.row": "{head} {detail}",
    "cli.from_code.label.draft": "drafted",
    "cli.from_code.label.unchanged": "unchanged",
    "cli.from_code.label.skipped": "skipped",
    "cli.from_code.label.edited_since_draft": "not drafted",
    "cli.from_code.detail.draft": "{facts} facts, {purpose}",
    "cli.from_code.detail.cost": ", model ${cost}",
    "cli.from_code.detail.index": "the index of the modules",
    "cli.from_code.detail.skipped": (
        'rejected by {by} on {date}: "{note}"; to draft it anyway: {command}'
    ),
    "cli.from_code.detail.edited": (
        "edited after it was drafted; update the marked sections by hand, or replace the "
        "edits: {command}"
    ),
    "cli.from_code.stopped.author_drafts_max": (
        "stopped: {n} drafts by you wait for review in {namespace}, the most one author may have."
    ),
    "cli.from_code.stopped.namespace_drafts_max": (
        "stopped: {n} drafts wait for review in {namespace}, the most one namespace may hold."
    ),
    "cli.from_code.stopped_then": (
        "Publish or reject some (loom docs drafts --namespace {namespace}), then run: {command}"
    ),
    "cli.from_code.left": "{n} modules left: {command}",
    "cli.from_code.index_left": "the index page is left: {command}",
    "cli.from_code.degraded.purpose_model_skipped": (
        "purpose: no model wrote it this time (the namespace's daily cost cap is reached, or "
        "the model call failed); the next run asks again."
    ),
    "cli.from_code.degraded.files_truncated": (
        "files: only the first 5,000 files under the path were read."
    ),
    "cli.from_code.degraded.called_by_unread": (
        "Called by: the code index did not answer; redraft to fill it."
    ),
    "cli.from_code.degraded.calls_into_unread": (
        "Calls into: the code index did not answer; redraft to fill it."
    ),
    "cli.from_code.degraded.tests_unread": (
        "Tests: the code index did not answer; redraft to fill it."
    ),
    "cli.from_code.degraded.decisions_truncated": (
        "Decisions: more decided decisions touch these files than one draft reads; the newest "
        "200 were read."
    ),
    "cli.from_code.degraded.protected_skipped": (
        "protected: a person protected some of these documents against agents' writes; "
        "they were passed over."
    ),
    "cli.from_code.degraded.paths_refused_skipped": (
        "paths: some modules' paths cannot be written as a document's paths entry; they were "
        "passed over."
    ),
    "cli.from_code.degraded.other": "{code}: left out this time.",
    "cli.from_code.not_served": "this server does not draft documents from code yet; update it",
}
# The address form that names a document's namespace: namespace names never hold '/'.
KNOWLEDGE_ADDRESS = "knowledge:"
# What `--repo` names, for every command that takes it.
REPO_HELP = "the repository: its code namespace, owner/name, host/owner/name, remote URL or id"
ENABLE_DESCRIPTION = """Turn a repository's own Markdown files into documents: what turning
it on does is printed first, and a person at a terminal answers before anything changes.
Only an admin of the repository can turn it on. The paths are --paths, else the stored
ones, else the server's default; the link template is kept.

Exit 0 when the documents are on (now or already), 1 when you answered no, 2 when it could
not run: no terminal, not an admin, an unknown repository, one whose entry names no host,
owner and name, or a server that does not support it."""

Runner = Callable[[argparse.Namespace, "Agent"], Awaitable[int]]
Done = Literal["listed", "printed", "searched", "changed", "checked", "confirmed"]


class Stop(Exception):
    """Ends a command with exit `code`; what it had to say is printed."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def add_parser(sub: Any) -> None:
    from loom import (
        cli_docs_check,
        cli_docs_covering,
        cli_docs_deleted,
        cli_docs_files,
        cli_docs_from_code,
        cli_docs_hidden,
        cli_docs_marks,
        cli_docs_review,
        cli_docs_search,
    )

    p = sub.add_parser(
        "docs",
        help="read and search Loom's documents with the stored session "
        "(`loom knowledge`, in the server package, manages their sources and schema checks)",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    common = common_options("the namespace to act in (default: your token's default namespace)")
    listing = common_options(
        "the namespace to act in, or a comma-separated list: the first is acted in and the "
        "rest are read too (default: your token's default namespace)"
    )
    actions = p.add_subparsers(dest="action", required=True)
    cli_docs_files.add_ls_parser(actions, listing)
    cli_docs_files.add_cat_parser(actions, common)
    cli_docs_files.add_grep_parser(actions, listing)
    cli_docs_search.add_search_parser(actions, listing)
    cli_docs_marks.add_stale_parser(actions, common)
    cli_docs_marks.add_confirm_parser(actions, common)
    cli_docs_covering.add_covering_parser(actions, listing)
    cli_docs_check.add_check_parser(actions, common)
    cli_docs_from_code.add_parser(
        actions, common_options("write into this namespace instead of the repository's trunk")
    )
    _add_enable_parser(actions, common)
    cli_docs_hidden.add_parser(actions, common)
    cli_docs_review.add_parsers(actions, common)
    cli_docs_deleted.add_parser(actions, common)


# The help of `--audience` on `loom call` and the `loom docs` commands.
AUDIENCE_HELP = (
    "Answer audience: who will read the answer (group:<id>, everyone, public or a person), "
    "sent as X-Loom-Audience (default: LOOM_AUDIENCE)"
)


def common_options(namespace_help: str) -> argparse.ArgumentParser:
    """The options every `loom docs` command takes, with what `--namespace` means for it."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--namespace", help=namespace_help)
    common.add_argument("--org", help="its org (default: the token's)")
    common.add_argument("--audience", help=AUDIENCE_HELP)
    common.add_argument(
        "--server",
        help=SERVER_HELP,
    )
    common.add_argument(
        "--profile", help="credentials profile (default: LOOM_PROFILE or 'default')"
    )
    common.add_argument("--json", action="store_true", help="print the operation's answer")
    return common


# The `loom docs` commands whose operation also reads other namespaces (`namespaces`), each
# with the attribute of its arguments that holds them: their `--namespace` takes a
# comma-separated list (`split_namespace`). Every other command acts in one namespace.
NAMESPACE_LISTS: Mapping[str, str] = {
    "ls": "also",
    "grep": "also",
    "covering": "namespaces",
    "search": "namespaces",
}
# Of those, the commands whose operation reads exactly `namespace` and `namespaces` when
# `namespaces` is set, and fans out over the caller's other namespaces when it is empty: a
# list that leaves one name is sent as that name in `namespaces`, so a typed list always
# keeps the command to the names given.
NAMED_SET_ONLY = frozenset({"search"})


def split_namespace(args: argparse.Namespace) -> None:
    """Read a comma-separated `--namespace`: each name stripped, an empty one left out and a
    repeat kept once (the operations read each name once). The first becomes
    `args.namespace`; for a command of `NAMESPACE_LISTS` the rest come before the names its
    `--in` gave, or for one of `NAMED_SET_ONLY` the first alone when no other is left. A
    value with no comma is one name, left as typed. No namespace name holds a comma
    (`server/core/naming.py`). Raises ValueError for a list of more than one name where the
    command acts in one namespace, or for one that names none."""
    text = args.namespace or ""
    if "," not in text:
        return
    names = list(dict.fromkeys(name for part in text.split(",") if (name := part.strip())))
    if not names:
        raise ValueError(CLI_TEXT["cli.namespace_none"])
    others = NAMESPACE_LISTS.get(args.action)
    if len(names) > 1 and others is None:
        raise ValueError(CLI_TEXT["cli.namespace_one"])
    args.namespace = names[0]
    rest = names[1:] or (names if args.action in NAMED_SET_ONLY else [])
    if others is not None and rest:
        given = getattr(args, others, None) or []
        setattr(args, others, list(dict.fromkeys([*rest, *given])))


def add_command(
    actions: Any,
    common: argparse.ArgumentParser,
    name: str,
    help_text: str,
    *,
    description: str | None,
    **options: Any,
) -> Any:
    """The parser of one `loom docs` command, with the group's common options."""
    return actions.add_parser(
        name,
        parents=[common],
        help=help_text,
        description=description,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        **options,
    )


def _add_enable_parser(actions: Any, common: argparse.ArgumentParser) -> None:
    p = add_command(
        actions,
        common,
        "enable",
        "turn a repository's Markdown files into documents (a person, at a terminal)",
        description=ENABLE_DESCRIPTION,
    )
    p.add_argument("--repo", required=True, type=_checkout.without_user_info, help=REPO_HELP)
    p.add_argument(
        "--paths",
        nargs="+",
        metavar="GLOB",
        help="the files to take, as globs from the repository root (default: the stored "
        "ones, else the server's)",
    )


def add_filter_options(p: argparse.ArgumentParser, what: str) -> None:
    """The tag and date filters `search` and `ls` share; `what` is what a tag keeps. Each
    flag takes one value, so a word after it is never read as a second one."""
    tags = p.add_mutually_exclusive_group()
    tags.add_argument(
        "--tag",
        action="append",
        metavar="T",
        help=f"only {what} that carry this tag (repeatable: any of them)",
    )
    tags.add_argument(
        "--all-tags",
        action="append",
        metavar="T",
        help=f"only {what} that carry this tag (repeatable: every one of them)",
    )
    p.add_argument(
        "--since",
        metavar="DATE",
        help="only documents dated at or after DATE: a day (YYYY-MM-DD, in UTC) or ISO 8601 "
        "with an offset",
    )
    p.add_argument("--until", metavar="DATE", help="only documents dated at or before DATE")


def filter_fields(args: argparse.Namespace) -> dict[str, Any]:
    """The operation's fields for the flags of `add_filter_options` that were given."""
    fields: dict[str, Any] = {}
    if args.tag:
        fields["tags"] = list(args.tag)
    if args.all_tags:
        fields["tags"] = list(args.all_tags)
        fields["tags_every"] = True
    if args.since is not None:
        fields["since"] = day_bound(args.since)
    if args.until is not None:
        fields["until"] = day_bound(args.until, end=True)
    return fields


def day_bound(text: str, *, end: bool = False) -> str:
    """A day (`YYYY-MM-DD`) as its first second in UTC, or its last with `end`, which is
    the instant a date filter compares to; any other text as typed, for the server to
    judge."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return text
    return f"{text}T23:59:59Z" if end else f"{text}T00:00:00Z"


def positive(text: str) -> int:
    """An argument that counts something: 1 or more."""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("expected a number of 1 or more")
    return value


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run one `loom docs` command; its exit code."""
    from loom import (
        cli_docs_check,
        cli_docs_covering,
        cli_docs_deleted,
        cli_docs_files,
        cli_docs_from_code,
        cli_docs_hidden,
        cli_docs_marks,
        cli_docs_review,
        cli_docs_search,
    )

    commands: dict[str, tuple[Runner, Done]] = {
        "ls": (cli_docs_files.run_ls, "listed"),
        "cat": (cli_docs_files.run_cat, "printed"),
        "grep": (cli_docs_files.run_grep, "searched"),
        "search": (cli_docs_search.run_search, "printed"),
        "stale": (cli_docs_marks.run_stale, "listed"),
        "confirm": (cli_docs_marks.run_confirm, "changed"),
        "covering": (cli_docs_covering.run_covering, "listed"),
        "check": (cli_docs_check.run_check, "checked"),
        "from-code": (cli_docs_from_code.run_from_code, "changed"),
        "enable": (run_enable, "changed"),
        "recheck-hidden": (cli_docs_hidden.run_recheck, "changed"),
        "drafts": (cli_docs_review.run_drafts, "listed"),
        "diff": (cli_docs_review.run_diff, "printed"),
        "publish": (cli_docs_review.run_publish, "changed"),
        "reject": (cli_docs_review.run_reject, "changed"),
        "protect": (cli_docs_review.run_protect, "changed"),
        "unprotect": (cli_docs_review.run_unprotect, "changed"),
        "review-policy": (cli_docs_review.run_review_policy, "changed"),
        "deleted": (cli_docs_deleted.run_deleted, "listed"),
    }
    runner, done = commands[args.action]
    try:
        split_namespace(args)
    except ValueError as e:
        warn("cli.usage", cmd=args.action, message=e)
        return EXIT_FAILED

    async def go() -> int:
        try:
            # `from-code` writes to the repository's trunk unless --namespace names one,
            # in the code plane's org. A document target may name its own namespace: the
            # token's default is asked only when it names none (`resolve_document`).
            code = args.action == "from-code"
            later = not args.namespace and _names_document(args)
            async with docs_session(
                args, base_url, defaults_namespace=not (code or later), plane=code
            ) as agent:
                return await runner(args, agent)
        except Stop as e:
            return e.code
        except NotAppliedError as e:
            return refuse_not_applied(e.fields, what=done)
        except LoomError as e:
            return fail(args.action, e)

    return asyncio.run(go())


def _names_document(args: argparse.Namespace) -> bool:
    """Whether the action names a document: `cat`'s addresses, a target or `--uri`."""
    return any(getattr(args, name, None) for name in ("address", "target", "uri"))


@contextlib.asynccontextmanager
async def docs_session(
    args: argparse.Namespace,
    base_url: str | None,
    *,
    consumer: str = "",
    quiet: bool = False,
    defaults_namespace: bool = True,
    plane: bool = False,
) -> AsyncIterator[Agent]:
    """An agent with the stored session on `--namespace` and `--org`, each from the token
    unless given (`take_identity`; the namespace only when `defaults_namespace`, the org
    the code plane's for a `*` token where `plane`, and a line on standard error unless
    `quiet`), labelled `consumer` ('' leaves the label to the token), closed on the way
    out."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "",
        args.namespace or "",
        "loom-cli",
        base_url=base_url,
        profile=args.profile,
        consumer=consumer,
        # A command outside `loom docs` takes no --audience; LOOM_AUDIENCE still applies.
        audience=getattr(args, "audience", None),
        **agent_options(),
    )
    try:
        await take_identity(
            agent,
            command_name(args),
            org=args.org or "",
            namespace=args.namespace or "",
            defaults=defaults_namespace,
            quiet=quiet,
            plane=plane,
        )
        yield agent
    finally:
        await agent.close()


def say(key: str, /, **fields: object) -> None:
    """`CLI_TEXT[key]` filled with `fields`, on standard output."""
    print(line(CLI_TEXT[key].format_map(fields)))


def warn(key: str, /, **fields: object) -> None:
    """`CLI_TEXT[key]` filled with `fields`, on standard error."""
    print(_escaped(CLI_TEXT[key].format_map(fields)), file=sys.stderr)


def text_out(args: argparse.Namespace) -> TextIO:
    """Where a line that is not the answer goes: standard error under --json, which
    prints only the answers on standard output."""
    return sys.stderr if args.json else sys.stdout


def say_text(args: argparse.Namespace, key: str, /, **fields: object) -> None:
    """`CLI_TEXT[key]` filled with `fields`, on `text_out(args)`."""
    print_text(args, CLI_TEXT[key].format_map(fields))


def print_text(args: argparse.Namespace, text: object) -> None:
    """`text` on `text_out(args)`, escaped by `line` as that stream needs."""
    out = text_out(args)
    print(line(text, out=out), file=out)


def fail(cmd: str, err: LoomError) -> int:
    """Print a refusal of the server, or why it could not be reached, with its reason (the
    error code when it names none), then the `refused_lines` of its detail; exit 2."""
    message = err.detail.get("message") or str(err)
    reason = err.detail.get("reason") or err.code
    warn("cli.refused", cmd=cmd, message=message, reason=reason)
    for named in refused_lines(err.detail):
        print(named, file=sys.stderr)
    return EXIT_FAILED


def refused_lines(detail: Mapping[str, Any]) -> list[str]:
    """What a command prints under a refusal's first line, escaped: each error the
    refusal lists, in the server's order, as its field and what is wrong with it, then how
    many errors the server counted and did not list (`errors_more`, a whole number of 1 or
    more). An entry of `errors` that is not an object (a policy refusal lists texts) has
    no line. A refused namespace restore or rollback lists memory rows in place of errors
    (`refused_rows`): each prints its key and agent, and its user and session when it
    has one (`_refused_row`), then how many of the rows the server counted
    (`refused_rows_total`) it did not list."""
    listed = detail.get("errors")
    lines = []
    for named in listed if isinstance(listed, list) else []:
        if isinstance(named, Mapping):
            where = ".".join(str(part) for part in named.get("loc") or [])
            message = named.get("msg") or ""
            # A refusal of the whole call names no field: its sentence alone.
            field = CLI_TEXT["cli.refused_field"].format(where=where, message=message)
            lines.append(field if where else f"  {message}")
    more = _whole(detail.get("errors_more"))
    rows = detail.get("refused_rows")
    if isinstance(rows, list):
        lines += [_refused_row(row) for row in rows if isinstance(row, Mapping)]
        more = _whole(detail.get("refused_rows_total")) - len(rows)
    if more >= 1:
        lines.append(CLI_TEXT["cli.refused_more"].format(n=more))
    return [_escaped(text) for text in lines]


def _whole(n: object) -> int:
    """`n` when a refusal's detail holds a whole number there, else 0."""
    return n if isinstance(n, int) and not isinstance(n, bool) else 0


# The user and the session of a memory row that has none.
_NO_ONE = ("", "-")


def _refused_row(row: Mapping[str, Any]) -> str:
    """The line of one entry of `refused_rows`: the row's key and agent, then its user
    and its session when the row has one, each between quotes."""
    who = ""
    for word, column in (("user", "user_id"), ("session", "session_id")):
        name = str(row.get(column) or "")
        if name not in _NO_ONE:
            who += CLI_TEXT[f"cli.refused_row_{word}"].format_map({word: _quoted(name)})
    return CLI_TEXT["cli.refused_row"].format(
        key=_quoted(row.get("memory_key") or ""), agent=_quoted(row.get("agent") or ""), who=who
    )


def _quoted(name: object) -> str:
    """`name` between single quotes, with each backslash and each single quote of it
    after a backslash: the text between the quotes is the name and nothing else."""
    return "'" + str(name).replace("\\", "\\\\").replace("'", "\\'") + "'"


def refuse_not_applied(fields: Sequence[str], *, what: Done) -> int:
    """Print that the server does not support `fields` (or an operation), so nothing was
    done; exit 2."""
    warn("cli.not_supported", field=", ".join(fields), what=what)
    return EXIT_FAILED


def on_terminal() -> bool:
    """Whether a person can answer here: standard input and output are a terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def client_channel() -> Literal["cli", "cli_unattended"]:
    """How a write reached Loom, as the server records it: `cli` from a person's terminal,
    `cli_unattended` from a script or an agent's shell."""
    return "cli" if on_terminal() else "cli_unattended"


def confirm_on_terminal(prompt: str) -> bool:
    """Whether the person at the terminal answered yes to `prompt`; False without one."""
    if not on_terminal():
        return False
    try:
        return input(line(prompt)).strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def need_terminal(cmd: str) -> int:
    """Refuse what only a person at a terminal may do; exit 2."""
    warn("cli.no_terminal", cmd=f"loom docs {cmd}")
    return EXIT_FAILED


def sent_reference(ref: str, *, cmd: str) -> str:
    """`ref` as a command sends and prints it (`_checkout.repo_sent`): its host and
    path, the `host/owner/name` with any part after it, where both builds that serve
    during an upgrade read that text as the reference, else the value as read, which
    holds no `@`; a value that names no host as given, which holds none of `://`, `@`,
    `?`, `#` and `\\` and is no path on the machine; '' for none. A reference nothing
    is sent for ends the command with the line that holds none of it."""
    try:
        return _checkout.repo_sent(ref)
    except ValueError:
        warn("cli.repo_not_named", cmd=cmd)
        raise Stop(EXIT_FAILED) from None


async def repositories(agent: Agent, ref: str) -> list[dict[str, Any]]:
    """The trunk rows of `code.repos` the caller reads that `ref` names. The server matches
    a reference by the last two parts of its reduction, which may name one repository
    on each of several hosts, so the host a reference states is matched here, as are a
    code namespace and an id. A reference that states a host is asked for by its host
    and path (`_checkout.host_and_path`), which the server keys as it keys the entry:
    the owner/name of an owner that holds a `:`, written alone, reads as a host and a
    path. One that holds a `/` and states no host is asked for by its owner/name
    (`_checkout.owner_name`). Where that owner/name holds a `:`, in its name, the rows
    kept are those whose `repo` reads as it: a server replica one release behind keys
    the text by the parts around the `:` and lists the entries of that key (the rule "A
    remote names its host, owner and name whatever its scheme is called, and a `:` ends
    the host only before the first `/`" of docs/architecture/rolling-upgrades.md). A
    reference that holds a `/` and names no owner and name (`_names_none`), or that
    `_checkout.unnamed` holds back, names no repository, and nothing is sent for it."""
    named = "/" in ref
    if _names_none(ref) or _checkout.unnamed(ref):
        return []
    asked = {"repo": _checkout.host_and_path(ref) or _checkout.owner_name(ref)} if named else {}
    answer = await agent.call("code.repos", {"org": code_org(agent), **asked})
    rows = [
        r
        for r in answer.get("repos") or []
        if r.get("readable") and r.get("namespace") == r.get("primary_namespace")
    ]
    if not named:
        wanted = ref.removeprefix("repo:")
        return [r for r in rows if wanted in (r["namespace"], _repo_id(r))]
    if hosted := _checkout.canonical_remote(ref):
        rid = _checkout.repo_id(ref)
        return [r for r in rows if rid == _repo_id(r) or hosted == r.get("repo_key")]
    key = _checkout.owner_name(ref)
    if ":" in key:
        return [r for r in rows if _checkout.owner_name(str(r.get("repo") or "")) == key]
    return rows


def _names_none(ref: str) -> bool:
    """Whether `ref` holds a `/` and names no owner and name."""
    return "/" in ref and not _checkout.owner_name(ref)


def _repo_id(row: Mapping[str, Any]) -> str:
    return str((row.get("documents") or {}).get("repo_id") or "")


async def one_repository(agent: Agent, ref: str) -> dict[str, Any] | None:
    """The trunk row of the one repository `ref` names; None when it names none or
    several, or the server refuses the read (code intelligence off, no code namespace)."""
    try:
        rows = await repositories(agent, ref)
    except LoomError:
        return None
    return rows[0] if len(rows) == 1 else None


async def repository(agent: Agent, ref: str, *, cmd: str) -> dict[str, Any]:
    """The trunk row of the one repository `ref` names; an unknown or unreadable one, or a
    reference that names several, ends the command with a line that names it by what
    the server was asked by: its host and path (`_checkout.host_and_path`), else as
    `sent_reference` gives it. A reference the server was not asked for (`_names_none`,
    `_checkout.unnamed`) ends it with a line that holds none of the value."""
    rows = await repositories(agent, ref)
    if len(rows) == 1:
        return rows[0]
    if _names_none(ref):
        warn("cli.repo_not_named", cmd=cmd)
        raise Stop(EXIT_FAILED)
    shown = _checkout.host_and_path(ref) or sent_reference(ref, cmd=cmd)
    if rows:
        names = ", ".join(r["namespace"] for r in rows)
        warn("cli.repo_ambiguous", cmd=cmd, ref=shown, names=names)
    else:
        warn("cli.repo_unknown", cmd=cmd, ref=shown)
    raise Stop(EXIT_FAILED)


async def resolve_document(
    agent: Agent, target: str, *, cmd: str, repo: str = "", namespace: str = ""
) -> tuple[str, str]:
    """(namespace, source_uri) of a document target, by one rule in this order:
    `knowledge:<namespace>/<source_uri>` is that address; with `repo`, the target is a
    path in that repository; with neither `repo` nor `namespace` (what the person typed),
    a file of the current checkout is a document of the checkout's repository when its
    origin names one this server indexes; anything else is a source_uri in the agent's
    namespace, the token's default when the session left it to here. A repository's
    document is read in the repository's org (`in_repository_org`)."""
    if addressed := knowledge_address(target):
        return addressed
    row, path = None, target
    if repo:
        row = await repository(agent, repo, cmd=cmd)
    elif not namespace and (found := await _checkout_document(agent, target)):
        row, path = found
    if row is not None:
        in_repository_org(agent, row)
        return repository_document(row, path, cmd=cmd)
    if not namespace and not agent.namespace:
        await take_default_namespace(agent, f"loom docs {cmd}")
    return agent.namespace, target


def in_repository_org(agent: Agent, row: Mapping[str, Any]) -> None:
    """Send the agent's calls to the org of the repository of the trunk row `row`, where
    its documents are: a listing may hold another org's, and a `*` token's listing is the
    code plane's (`code_org`)."""
    agent.org = str(row.get("org") or agent.org)


def knowledge_address(target: str) -> tuple[str, str] | None:
    """(namespace, source_uri) of `knowledge:<namespace>/<source_uri>`, None for any other
    text: a namespace name holds no `/`, so the first one ends it."""
    named, slash, source_uri = target.removeprefix(KNOWLEDGE_ADDRESS).partition("/")
    if target.startswith(KNOWLEDGE_ADDRESS) and named and slash and source_uri:
        return named, source_uri
    return None


async def checkout_repository(agent: Agent, origin: str) -> dict[str, Any] | None:
    """The trunk row of the repository a checkout's `origin` names, when it names one
    repository this server indexes. None when it names none or several, or one the server
    serves an empty id for: its entry names no host, owner and name, so no document is
    its own, and a command acts as in a checkout of a repository this server does not
    index. The row of a server that serves no id is returned as it is."""
    row = await one_repository(agent, origin)
    if row is None or (row.get("documents") or {}).get("repo_id") == "":
        return None
    return row


async def _checkout_document(agent: Agent, target: str) -> tuple[dict[str, Any], str] | None:
    """(trunk row, path) of `target` when it is a file of the current checkout and the
    checkout's origin names a repository (`checkout_repository`) whose documents have an
    address; None otherwise."""
    found = _checkout.file_in_checkout(target)
    if found is None:
        return None
    path, origin = found
    row = await checkout_repository(agent, origin)
    if row is None or not _repo_id(row):
        return None
    return row, path


def repository_document(row: Mapping[str, Any], path: str, *, cmd: str) -> tuple[str, str]:
    """(namespace, source_uri) of the document of the file at `path` in the repository of
    the trunk row `row`: its trunk code namespace and `repo-doc:<id>:<path>`."""
    return row["namespace"], _repo_document_uri(_address_id(row, cmd=cmd), path)


def _address_id(row: Mapping[str, Any], *, cmd: str) -> str:
    """The id the addresses of the documents of the trunk row `row`'s repository carry. A
    server that serves no id, or a repository whose entry names no host, owner and name,
    ends the command."""
    docs = row.get("documents") or {}
    if "repo_id" not in docs:
        raise NotAppliedError("", ("repository-document addresses",))
    if not docs["repo_id"]:
        warn("cli.repo_no_address", cmd=cmd, repo=row["namespace"])
        raise Stop(EXIT_FAILED)
    return str(docs["repo_id"])


def _repo_document_uri(rid: str, path: str) -> str:
    return f"repo-doc:{rid}:{posixpath.normpath(path)}"


async def run_enable(args: argparse.Namespace, agent: Agent) -> int:
    """Turn on a repository's Markdown files as documents, after a person at a terminal
    read what that does and answered yes."""
    # Imported here: it imports this module.
    from loom.cli_output import print_notes, session_words, shell_command

    row = await repository(agent, args.repo, cmd="enable")
    repo, docs = row["namespace"], row.get("documents") or {}
    if "enable_effects" not in docs:
        return refuse_not_applied(["repository-document notices"], what="changed")
    stored = list(docs.get("paths") or [])
    if docs.get("enabled") and args.paths in (None, stored):
        say_text(args, "cli.enable_already_on", repo=repo, paths=", ".join(stored))
        return EXIT_OK
    _address_id(row, cmd="enable")  # ends it before the prompt: the server would refuse
    if not docs.get("can_enable"):
        ask = shell_command(["loom", "docs", "enable", "--repo", repo], session_words(args))
        warn("cli.enable_not_admin", repo=repo, cmd=ask)
        return EXIT_FAILED
    paths = args.paths or stored
    print_text(args, docs["enable_effects"])
    say_text(args, "cli.enable_paths", paths=", ".join(paths))
    if not on_terminal():
        return need_terminal("enable")
    if not confirm_on_terminal(CLI_TEXT["cli.enable_prompt"].format(repo=repo)):
        say_text(args, "cli.declined")
        return EXIT_NEGATIVE
    answer = await agent.call(
        "code.repo.set_documents",
        {
            "org": row["org"],  # the repository's: a listing may hold another org's
            "namespace": repo,
            "enabled": True,
            "paths": paths,
            "link_template": docs.get("link_template", ""),
        },
    )
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        say("cli.enable_done", repo=repo)
        print_notes(answer)
    return EXIT_OK


def address(namespace: str, source_uri: str, *, qualified: bool) -> str:
    """A document's address as the commands print it: its source_uri, or its knowledge
    address when the command reads more than one namespace, so `cat` reads it back."""
    return f"{KNOWLEDGE_ADDRESS}{namespace}/{source_uri}" if qualified else source_uri


def line(text: object, *, keep: str = "\t", out: TextIO | None = None) -> str:
    """`text` for `out` (standard output by default): as stored when it is piped, so tools
    read it exactly; on a terminal every character that is not printable, but those in
    `keep`, is shown escaped, so stored control sequences never reach the terminal."""
    return _escaped(text, keep) if (out or sys.stdout).isatty() else str(text)


def _escaped(text: object, keep: str = "") -> str:
    """`text` with every character that is not printable, but those in `keep`, in its
    `repr` form."""
    return "".join(c if c.isprintable() or c in keep else repr(c)[1:-1] for c in str(text))
