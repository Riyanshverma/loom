"""The sentences Loom answers an agent or a person about its documents, worded once.

`TEMPLATES` holds every fixed template and `REFUSALS` every refusal, each under its key
of the string catalogue; the functions below pick and fill them: how a write that stored
nothing names the live revision (`conflict_note`), where a document's text is fixed
(`write_mode`, `fix_clause`, `get_line`), what a marked section's note says (`hit_note`,
`mark_note`, `replaced_line`), a repository's check state (`check_line`), what turning its
documents on does (`documents_enable_effects`), an anchor warning (`warning_text`), a
frontmatter replaces entry not linked (`link_warning_text`), a decision mark and a
document's Rests on list (`decision_note`, `rests_on_message`), a `decisions` entry not
linked (`decision_warning_text`), how a line names a section (`location`) and the file
hook's lines (`hook_row_lines`, `edit_line`, `checkout_lines`,
`overflow_line`, `documents_off_notice`). A template's `[...]` part is printed only when
every value it names is set (`_fill`). Pure: no I/O."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from server.core.invisible_chars import json_literal
from server.erasure.domain.scopes import ERASED
from server.knowledge.domain import marks as marks_domain
from server.knowledge.domain.decision_links import DECISIONS_MAX, ChangeKind, parse_ref
from server.knowledge.domain.document_links import UNVERIFIED
from server.knowledge.domain.frontmatter import MULTILINE, PROPERTY
from server.knowledge.domain.sections import ALT_SEPARATOR
from server.knowledge.domain.sources import SOURCE_METADATA_OWNERS
from server.memory.domain import code_change, prompt_fence, review_policy, trust
from server.memory.domain.decision_schema import Stage

if TYPE_CHECKING:
    from server.knowledge.domain.anchor_grammar import AnchorWarning
    from server.knowledge.domain.document_links import LinkWarning
    from server.knowledge.domain.text_owner import TextOwner
    from server.knowledge.domain.write_outcome import DocumentCurrent

WriteMode = Literal[
    "publish",
    "draft",
    "protected",
    "repository",
    "source",
    "source_draft",
    "source_protected",
    "file",
    "file_protected",
    "file_refused",
]
# a reader's review verdict on a document that is not a repository's
ReaderVerdict = Literal["publish", "draft", "locked", "review_required"]
TrustClass = Literal["possibly_stale", "code_changed_body", "code_moved", "back"]
NAMED = 2  # anchors a note and a lean hit name before "+N more"
COMMIT_CHARS = 12  # every commit a sentence prints; fields carry the full sha
BRANCH_FIX_ONCE = "A mark your branch already fixes clears at the merge: don't confirm it."
LEAVE_DRAFT = "a draft waiting for review already changes this section: leave it"
# The write modes in which a redraft is the fix: a protected document keeps its clause,
# since the code drafter's write is refused there too.
REDRAFT_MODES: frozenset[WriteMode] = frozenset({"publish", "draft"})
# how a sentence names a repository to a caller who cannot read it, when the document
# names it by no reference of its own: the namespace's default, or nothing on the page
DEFAULT_REPOSITORY = "this namespace's default repository"
UNREADABLE_REPOSITORY = "a repository you cannot read"
NO_SOURCE_NAME = "its source"
UNREADABLE_SCENARIO = "a decision you cannot read"  # a decision's scenario to a non-reader
_LEVEL = " (level with the index)"  # check.checked's tail when the check is level

TEMPLATES: dict[str, str] = {
    # How a note names a writer (`actor_label`) and when it wrote (`written_when`).
    "actor.person": "{name} (person)",
    "actor.agent": "{name} (agent)",
    "actor.worker": "Loom ({name})",
    "written_when": "{at:%Y-%m-%d %H:%M} UTC",
    # Where to fix a section's text, by write mode (`fix_clause`).
    "fix.publish": "fix it with knowledge.upsert",
    "fix.draft": "your fix will be held as a draft for review",
    "fix.protected": "protected: tell the user what should change",
    "fix.repository": "fix {repo_path} in {repo} and commit",
    "fix.source": "fix it in {source_name}",
    "fix.source_draft": "fix it in {source_name}",
    "fix.source_protected": "fix it in {source_name}",
    "fix.file": "upload a new revision",
    "fix.file_protected": "protected: tell the user what should change",
    "fix.file_refused": (
        "uploads by agents are refused here; tell the user a new revision is needed"
    ),
    # A document whose live text is the text Loom drafted from code (`TextOwner.redraft`).
    "fix.redraft": "redraft it with `{command}`",
    "LEAVE_DRAFT": LEAVE_DRAFT,
    # How to change a document, on knowledge.get (`get_line`).
    "get.publish": "send expected_revision: {revision} when you write this document",
    "get.unnumbered": (
        "write this document without expected_revision: it has no revision number yet, and "
        "that write numbers it"
    ),
    "get.draft": "your write will be held as a draft for review",
    "get.protected": "protected: only a person can change it",
    "get.repository": (
        "edit {repo_path} in {repo} and commit; if you are not working in that repository, "
        "tell the user"
    ),
    "get.source": "fix it in {source_name}; an edit here lasts until the next sync",
    "get.source_draft": (
        "fix it in {source_name}; an edit here is held as a draft for review and lasts until "
        "the next sync"
    ),
    "get.source_protected": (
        "fix it in {source_name}; Loom's copy is protected, so an edit here is refused"
    ),
    "get.file": "upload a new revision",
    "get.file_protected": "protected: only a person can change it",
    "get.file_refused": (
        "uploads by agents are refused here; tell the user a new revision is needed"
    ),
    # A marked section's note on a hit (`hit_note`) and on a mark (`mark_note`).
    "hit.label": " (code_state={state})",
    "hit.not_checked_since": " (not checked since {c}: {reason})",
    "hit.not_checked": " (not checked: {reason})",
    "hit.unreadable": (
        " (may be stale: the code this section describes changed since it was written; "
        "treat it as unverified, or ask someone who can read the repository)"
    ),
    "hit.decision_unreadable": (
        " (may be stale: a decision this document rests on changed; treat it as "
        "unverified, or ask someone who can read its decisions)"
    ),
    "hit.decision_unread": (
        " (may be stale: a decision this document rests on changed, and its decisions could "
        "not be read just now; treat it as unverified and search again)"
    ),
    "hit.changed_body": (
        "the body of {a1} changed in {c}[, now {n_at}; update the names in this section]"
        "[; {a2}][; +{n} more]; the section may still hold; {fix}"
    ),
    "hit.changed": (
        "the code this section describes changed: {p1}[; {p2}][; +{n} more]; check the code "
        "before relying on it; {fix}"
    ),
    "hit.changed_part": (
        "{a} ({signature_or_body})[, now {n_at}], anchored at {c_anchored}, changed in {c}"
    ),
    "hit.missing": (
        "the code this section describes is gone, changed in {c}: {edit1}[; {edit2}]"
        "[; +{n} more]; {fix}"
    ),
    "hit.unresolved": (
        "{a} was renamed or removed and could not be followed, changed in {c}: {edit1}"
        "[; {edit2}][; +{n} more]; {fix}"
    ),
    "hit.moved": "code moved: {moved_note}; update the names in this section",
    "hit.returned": (
        "code is back to the text this section was written against: {a1}[; {a2}][; +{n} more]"
    ),
    "edit.automatic": (
        "the section names `{name}`, which no longer exists: update or remove that name"
    ),
    "edit.frontmatter_path": "the `{declared_in}:` entry `{declared}` matches no file",
    "edit.frontmatter_symbol": "the `{declared_in}:` entry `{declared}` names no definition",
    "edit.inline": "the `loom:covers` line names `{declared}`",
    "once.indexed": code_change.INDEXED + ".",
    "BRANCH_FIX_ONCE": BRANCH_FIX_ONCE,
    "synth_stale": "[Loom: this section may be stale: {what_changed}, {c}]",
    # the commit is printed only to a caller who reads the mark's repositories
    "synth_stale_unread": "[Loom: this section may be stale: {what_changed}]",
    "synth_stale_source": "[Loom: this page may be stale: {what_changed}]",
    "synth_stale_decision": "[Loom: this document may be stale: a decision it rests on changed]",
    # the first change its reader can read, as its note leads with it
    "synth_stale_decision_lead": "[Loom: this document may be stale: {what_changed}]",
    "cannot_check.code": "Only someone who can read {repos} can check this; ask a steward who can",
    "cannot_check.source": (
        "Only someone who can read this page's sources can check this; ask a steward who can"
    ),
    "cannot_check.decision": (
        "Only someone who can read the decisions this document names can check this; "
        "ask a steward who can"
    ),
    "cannot_check.decision_unread": (
        "Its decisions could not be read just now; try again to check it"
    ),
    # A decision mark's note (`decision_note`): a lead per changed decision its reader can
    # read, then what to check and the fix (`decision_fix`). `{key}` and `{s_key}` print a
    # key as the document names it (bare in the decision's own namespace); a decision
    # with no record yet has no scenario, and its lead names its key alone.
    "decision.lead.superseded": (
        'Decision superseded: this document rests on[ "{scenario}"] ({key}), superseded[ on '
        '{date}] by[ "{s_scenario}"] ({s_key})[, which decided: "{s_outcome}"]'
    ),
    "decision.lead.superseded_unread": (
        'Decision superseded: this document rests on[ "{scenario}"] ({key}), superseded[ on '
        "{date}] by a decision you cannot read"
    ),
    "decision.lead.superseded_none": (
        'Decision superseded: this document rests on[ "{scenario}"] ({key}), superseded[ on {date}]'
    ),
    "decision.lead.revised": (
        'Decision revised:[ "{scenario}"] ({key}) was revised[ on {date}][; it now decides: '
        '"{outcome}"]'
    ),
    "decision.lead.outcome_worked": (
        'Decision outcome recorded:[ "{scenario}"] ({key}) was recorded as working[ on {date}]'
    ),
    "decision.lead.outcome_failed": (
        'Decision outcome recorded:[ "{scenario}"] ({key}) was recorded as not working[ on {date}]'
    ),
    "decision.lead.outcome_unknown": (
        'Decision outcome recorded:[ "{scenario}"] ({key}) had its outcome recorded[ on '
        '{date}][: "{realized}"]'
    ),
    "decision.lead.changed": 'Decision changed:[ "{scenario}"] ({key}) changed[ on {date}]',
    "decision.lead.retired": (
        'Decision withdrawn:[ "{scenario}"] ({key}) was withdrawn[ on {date}]'
    ),
    "decision.lead.expired": 'Decision expired:[ "{scenario}"] ({key})[ was valid until {date}]',
    "decision.tail.superseded": "; check that this document matches it before relying on it; {fix}",
    "decision.tail.revised": "; compare it with what this document says; {fix}",
    "decision.tail.outcome_worked": (
        ". If this document says the result is not known yet, update it; otherwise confirm it "
        "is still accurate."
    ),
    "decision.tail.outcome_failed": "; check whether this document still recommends it; {fix}",
    "decision.tail.removed": "; {fix}",
    "decision.more": "+{n} more decisions changed",
    "decision.tail.several": "; check this document against them before relying on it; {fix}",
    # The key edits of a fix, by where the document's text is changed.
    "decision.fix.loom": "{fix}: in the decisions: list of its frontmatter text, {edits}",
    "decision.fix.loom_delete": (
        "{fix}: delete {key} from the decisions: list of its frontmatter text"
    ),
    "decision.fix.repository": "fix {repo_path} in {repo}: in decisions:, {edits}, and commit",
    "decision.fix.source": "fix it in {source_name}: in decisions:, {edits}",
    "decision.edit.swap": "replace {key} with {s_key}",
    "decision.edit.delete": "delete {key}",
    "decision.fix.confirm": "{fix}, then confirm it is still accurate",
    "decision.fix.redraft_confirm": (
        "redraft it with `{command}`; publish it, then confirm it is still accurate"
    ),
    "decision.fix.ask": (
        "ask someone who can read the decision that superseded it, or delete {key} from the "
        "decisions: list of its frontmatter text"
    ),
    # Where else a bare key may be: each namespace its reader reads that holds it, else
    # how to name another namespace.
    "decision.hint": " Write {ns}/{key}.",
    "decision.hint_any": " If it is in another namespace, write <namespace>/{key}.",
    # A closed decision part's line in the stale history (`decision_close_line`).
    "history.decision_gone": (
        "Decision removed: it was erased or removed for privacy; the part closed."
    ),
    "history.decision_returned": (
        'Decision back: "{scenario}" is again as this document last saw it; the part closed.'
    ),
    "history.decision_returned_unread": (
        "Decision back as this document last saw it; the part closed."
    ),
    # One decision of a document's Rests on list, in its state (knowledge.get `rests_on`).
    "rests_on.current": "Current",
    "rests_on.changed": "Changed[ on {date}]",  # a change kind a later build wrote
    "rests_on.changed.superseded": "Changed: superseded[ by {s_scenario}][ on {date}]",
    "rests_on.changed.revised": "Changed: revised[ on {date}]",
    "rests_on.changed.outcome_worked": "Changed: outcome recorded: it worked[ on {date}]",
    "rests_on.changed.outcome_failed": "Changed: outcome recorded: it did not work[ on {date}]",
    "rests_on.changed.outcome_unknown": "Changed: outcome recorded[ on {date}]",
    "rests_on.changed.retired": "Changed: withdrawn[ on {date}]",
    "rests_on.changed.expired": "Changed: expired[ on {date}]",
    "rests_on.kept.superseded": (
        "Superseded[ by {s_scenario}]; kept[ by {who}][ on {date}]; its changes do not mark "
        "this document"
    ),
    "rests_on.kept.retired": (
        "Withdrawn; kept[ by {who}][ on {date}]; its changes do not mark this document"
    ),
    "rests_on.kept.expired": (
        "Expired; kept[ by {who}][ on {date}]; its changes do not mark this document"
    ),
    "rests_on.not_linked_yet": "Not linked yet: links start when the server upgrade finishes",
    "rests_on.unread": "Couldn't read this decision just now; try again.",
    "rests_on.unreadable": "A decision you can't read",
    "rests_on.unknown": "Not linked: not found in {ns}, or not readable.",
    "rests_on.unverified": (
        "Not linked: Loom could not check access to {ns} for this revision. Saving its text "
        "again links it when whoever saves can read {ns}."
    ),
    "rests_on.not_live.superseded": "Not linked: superseded[ by {s_scenario}] before it was named",
    "rests_on.not_live.retired": "Not linked: withdrawn before it was named",
    "rests_on.not_live.expired": "Not linked: expired before it was named",
    "rests_on.own_namespace_only": (
        "Not linked: a repository or synced document links only decisions in {doc_ns}"
    ),
    "rests_on.not_a_key": "Not linked: {declared} is not a decision key",
    "rests_on.limit_exceeded": (
        "Not linked: decisions: names {n} keys; only the first {max} are linked"
    ),
    # A `decisions` entry a write stored and did not link, or linked and still names
    # after its decision left (`decision_warning_text`).
    "decision_warning.unknown": (
        "Stored; decisions: {declared} is not linked: it is not in {ns}, or you cannot read it."
    ),
    "decision_warning.not_live.superseded": (
        'Stored; decisions: {declared} is not linked: it was superseded[ by "{s_scenario}"] '
        "before it was named."
    ),
    "decision_warning.not_live.retired": (
        "Stored; decisions: {declared} is not linked: it was withdrawn before it was named."
    ),
    "decision_warning.not_live.expired": (
        "Stored; decisions: {declared} is not linked: it expired before it was named."
    ),
    "decision_warning.name_instead": " Name {s_key} instead.",
    "decision_warning.not_a_key": (
        "Stored; decisions: {declared} is not linked: it is not a decision key. Write "
        "decision:<16 hex>, <namespace>/decision:<16 hex> or memory:<namespace>/decision:<16 hex>."
    ),
    "decision_warning.not_linked_yet": (
        "Stored; decisions: {declared} is not linked yet: links start when the server upgrade "
        "finishes."
    ),
    "decision_warning.own_namespace_only": (
        "Stored; decisions: {declared} is not linked: a repository or synced document links "
        "only decisions in {doc_ns}."
    ),
    "decision_warning.still_names.superseded": (
        "Stored; decisions: {declared} stays linked: the decisions: list in this document's "
        "frontmatter text still names it, and it was superseded[ on {date}][ by {s_key}]. The "
        "document stays possibly stale until that list names the new key in its place or the "
        "document is confirmed."
    ),
    "decision_warning.still_names.retired": (
        "Stored; decisions: {declared} stays linked: the decisions: list in this document's "
        "frontmatter text still names it, and it was withdrawn[ on {date}]. The document stays "
        "possibly stale until the key is deleted from that list or the document is confirmed."
    ),
    "decision_warning.still_names.expired": (
        "Stored; decisions: {declared} stays linked: the decisions: list in this document's "
        "frontmatter text still names it, and it expired[ on {date}]. The document stays "
        "possibly stale until the key is deleted from that list or the document is confirmed."
    ),
    "decision_warning.still_names.unreadable": (
        "Stored; decisions: {declared} stays linked: the decisions: list in this document's "
        "frontmatter text still names it, and a decision this document rests on changed; ask "
        "someone who can read it."
    ),
    "decision_warning.argument_adds": " The decisions argument only adds keys.",
    "decision_warning.decision_key_in_supersedes": (
        "Stored; {detail}: {declared} is a decision key, and {detail}: names documents. Name "
        "it under decisions:, or supersede it with decision.record supersedes."
    ),
    "decision_warning.limit_exceeded": (
        "Stored; decisions: names {detail} keys; only the first {max} are linked."
    ),
    # An item of a write's `decisions` argument that was not merged into its text
    # (`merge_warning_text`).
    "decision_merge.not_a_key": (
        "Not merged; decisions: {item} was not added: it is not a decision key. Send "
        "decision:<16 hex>, <namespace>/decision:<16 hex> or memory:<namespace>/decision:<16 hex>, "
        "optionally followed by a # comment on the same line."
    ),
    "decision_merge.property": (
        "Not merged; decisions: {item} was not added: decisions: in this document's frontmatter "
        "is not a list. Make it a list to name decisions."
    ),
    "decision_merge.multiline": (
        "Not merged; decisions: {item} was not added: decisions: in this document's frontmatter "
        "is a bracketed list over more than one line, or holds an entry over more than one "
        "line. Write each entry on a line of its own after a dash to name decisions."
    ),
    "decision_merge.unreadable": (
        "Not merged; decisions: {item} was not added: the frontmatter could not be read ({fault})."
    ),
    # What a page built from other documents is told of a source that changed
    # (`source_clause`); `display` is the source's address, with its namespace when it is
    # not the page's, and `more` counts the note's other parts.
    "source.revised": (
        "built from {display}, now revision {now}, was {used}[; +{more} more]: check it "
        "before relying on this page"
    ),
    "source.deleted": (
        "built from {display}, which was deleted[; +{more} more]: check it before relying "
        "on this page"
    ),
    "source.gone": (
        "a document it was built from is no longer available[; +{more} more]: check before "
        "relying on this page"
    ),
    "source.revised_unread": (
        "a source you cannot read changed since this page was built[; +{more} more]"
    ),
    "source.deleted_unread": "a source you cannot read is no longer available[; +{more} more]",
    # Several changed: how many, the first in its `source.first.*` words, then the check.
    "source.several": (
        "built from {total} documents, {n} changed since: {first}[; +{more} more]; check "
        "them before relying on this page"
    ),
    "source.first.revised": "{display} is now revision {now}, was {used}",
    "source.first.deleted": "{display} was deleted",
    "source.first.gone": "one is no longer available",
    "source.first.revised_unread": "one you cannot read changed",
    "source.first.deleted_unread": "one you cannot read is no longer available",
    "source.returned": "{display} is back to the text this page was built from[; +{n} more]",
    # A document a live document replaces (`replaced_line`): the replacer as its reader
    # may know of it; `{named}` is `[<address>] <title>`.
    "replaced.readable": "replaced by {named}: read that one instead",
    "replaced.unreadable": "replaced by a document you cannot read",
    # A frontmatter replaces or supersedes entry stored but not linked (`link_warning_text`).
    "link_warning.replaces_unknown": (
        "Stored; {key}: {declared} is not linked: it names no document you can write."
    ),
    "link_warning.replaces_unverified": (
        "Stored; {key}: {declared} is not linked yet: the next save by a person or an agent "
        "links it."
    ),
    "link_warning.bad_syntax": "Stored; {key}: {declared} is not a document address ({detail}).",
    "link_warning.limit_exceeded": (
        "Stored; only the first {max} replaces and supersedes entries are linked."
    ),
    # A repository's check state (`check_line`) and its reason (`reason_words`).
    "check.checked": "Loom has checked {repo} up to {c}",
    "check.checked_unread": "Loom has checked {repo}",
    "check.behind": "{repo}: checks are {lag} behind the index (checked up to {c})",
    "check.behind_unread": "{repo}: checks are behind the index",
    "check.failing": "{repo}: anchor checks fail: {error}",
    "check.failing_unread": "{repo}: anchor checks fail",
    "check.backfilling": (
        "{repo}: Loom is anchoring existing documents; marks start when it finishes"
    ),
    "check.not_checked": "{repo}: not checked: {reason}",
    "check.documents_off": (
        "{repo}: repository documents are off, so its Markdown files are not checked "
        "(loom docs enable --repo {repo_arg})"
    ),
    "reason.no_mirror": "no git mirror on this server",
    "reason.worker_off": "the anchor worker is off",
    "reason.not_indexed": "the repository is not indexed",
    "reason.unknown": "unknown to this server, or you cannot read it",
    "reason.behind": "checks trail the indexed code",
    "reason.failing": "the last checks failed",
    "reason.backfilling": "existing documents are still being anchored",
    # A `mine` list with nothing to list (`mine_none`).
    "mine_none": (
        "Nothing listed is yours to act on: no document of {namespaces} names you as its "
        "steward or fallback steward."
    ),
    # What is wrong with an anchor a write could not track (`warning_text`).
    "warning.bad_syntax": "`{declared}` is not an anchor: {detail}",
    "warning.bad_loom_repo": (
        "loom-repo: `{declared}` names no repository: write it as code.repos lists it "
        "(`widgets` or `acme/widgets`), with its host (`github.com/acme/widgets`), or by its id"
    ),
    "warning.no_repository_scope": (
        "this document names no repository: add a line such as `loom-repo: acme/widgets` (a "
        "repository as code.repos lists it) to its frontmatter, or set the namespace's default "
        "repository (document_repo)"
    ),
    "warning.limit_exceeded": "anchors past {detail} are not tracked",
    # a commit is printed only to a caller who reads every repository of the scope
    "warning.glob_matches_nothing": "{declared} matches no file[ at {c}]",
    "warning.glob_matches_nothing_repos": (
        "{declared} matches no file in this document's repositories"
    ),
    "warning.glob_ambiguous_repositories": (
        "`{declared}` matches files in more than one of this document's repositories, so it is "
        "not tracked"
    ),
    "warning.repository_unknown": (
        "repository `{declared}` is unknown to this server, or you cannot read it"
    ),
    "warning.repository_unknown_default": (
        "the namespace's default repository is unknown to this server, or you cannot read it"
    ),
    "warning.symbol_not_found": "`{declared}` names no definition[ at {c}]",
    "warning.symbol_ambiguous": (
        "`{declared}` names several definitions[ at {c}]: write it with its file (`path#Name`)"
    ),
    "warning.symbol_ambiguous_repositories": (
        "`{declared}` is defined in more than one of this document's repositories, so it is "
        "not tracked: write it with its file (`path#Name`)"
    ),
    "warnings_note": "Stored; {n} anchor{s} {is_are} not tracked: {first}[; +{more} more].",
    # How a line names a section (`location`): a repository's document by its file, any
    # other by its address and title. The document level and the preamble drop the
    # heading part.
    "hook.location_repository": "{repo_path} › {heading_path}",
    "hook.location": "[{source_uri}] {title} › {heading_path}",
    # The file hook's lines of a covering row (`anchor_phrase`, `row_line`, `pointer`,
    # `row_note`); a row by an agent names it, so agent-written text is never anonymous.
    "hook.anchor_symbol": "describes {name}",
    "hook.anchor_file": "covers this file",
    "hook.anchor_glob": "covers {declared}",
    "hook.line": "  - {location} ({anchor_phrase})[, by {author}]",
    "hook.short_line": "  - {location}",
    "hook.pointer_repository": "    Read it in your checkout: {location}",
    "hook.pointer": (
        "    Read it: loom_op knowledge.outline "
        "{{namespace: {ns}, source_uri: {uri}, section_path: {path}}}"
    ),
    "hook.note": "    {note}",
    "hook.substituted": "    (nearer sections are possibly stale; showing {location})",
    "hook.documents_header": "Docs covering {path} (Loom):",
    # every open mark of the document read, whatever its trust class
    "hook.marks_header": "Marked sections in {path} (Loom):",
    "hook.mark_line": "  - {location}: {note}",
    # What a marked repository section's local copy says (`checkout_lines`).
    "checkout.changes": (
        "    {location}: your checkout changes this section; the mark clears when your change "
        "reaches trunk, no confirm needed"
    ),
    "checkout.still_names": (
        "    {location}: your checkout changes this section but still names {name}: {edit}"
    ),
    "checkout.predates": (
        "    {location}: your checkout predates {c}, which marked this section: {note}"
    ),
    "edit.renamed": "the section names `{was}`, which is now `{name}`: update that name",
    # The line before an edit of code a section describes (`edit_line`): the head, then
    # what the writer's change asks of the section by write mode; the short form once the
    # session's document budget is spent (`edit_line_short`).
    "edit.head": "{location} describes {symbol} in this file",
    "edit.short": "{location} describes {symbol} in this file.",
    "edit.publish": (
        "; when your change reaches trunk the section will be marked possibly stale: update it "
        "then with knowledge.upsert."
    ),
    "edit.draft": (
        "; when your change reaches trunk the section will be marked possibly stale: your "
        "update will be held as a draft for review."
    ),
    "edit.protected": (
        "; when your change reaches trunk the section will be marked possibly stale: it is "
        "protected, so tell the user what should change."
    ),
    "edit.repository": (
        "; if your change makes that section wrong, update it in the same pull request."
    ),
    "edit.source": "; fix it in {source_name} after the merge.",
    "edit.source_draft": "; fix it in {source_name} after the merge.",
    "edit.source_protected": "; fix it in {source_name} after the merge.",
    "edit.file": (
        "; when your change reaches trunk the section will be marked possibly stale: upload a "
        "new revision then."
    ),
    "edit.file_protected": (
        "; when your change reaches trunk the section will be marked possibly stale: it is "
        "protected, so tell the user what should change."
    ),
    "edit.file_refused": (
        "; when your change reaches trunk the section will be marked possibly stale: uploads by "
        "agents are refused here, so tell the user a new revision is needed."
    ),
    # The ready-to-run call for the rows a part leaves out (`overflow_line`,
    # `marks_overflow_line`); values JSON-quoted, keys bare.
    "overflow.one": (
        "  1 more covering section: loom_op knowledge.covering {{path: {path}, repo: {repo}}}"
    ),
    "overflow.many": (
        "  {n} more covering sections: loom_op knowledge.covering {{path: {path}, repo: {repo}}}"
    ),
    "overflow.edit_one": (
        "1 more section describes code in this file: loom_op knowledge.covering "
        "{{path: {path}, repo: {repo}}}"
    ),
    "overflow.edit_many": (
        "{n} more sections describe code in this file: loom_op knowledge.covering "
        "{{path: {path}, repo: {repo}}}"
    ),
    "overflow.marks_one": (
        "  1 more marked section: loom_op knowledge.outline {{namespace: {ns}, source_uri: {uri}}}"
    ),
    "overflow.marks_many": (
        "  {n} more marked sections: loom_op knowledge.outline "
        "{{namespace: {ns}, source_uri: {uri}}}"
    ),
    # What turning a repository's own Markdown files into documents does, for the person who
    # decides (`documents_enable_effects`), and what a person is told once while they are not
    # (`documents_off_notice`), which words the effects as one more thing it does ({also}):
    # the same for every client; the agent's own instruction is served apart
    # (`DOCUMENTS_OFF_AGENT`), never in the relayed text.
    "documents_enable_effects": (
        "Turning it on {also}puts {poss_repo} Markdown in loom_search and the file hook for "
        "everyone who reads {repo}, and makes Loom's copies read-only (you edit the file and "
        "commit)."
    ),
    # As `documents_enable_effects`, for an option that writes the documents into a
    # collection: its readers find them, and no file hook shows them. {readers} is the
    # collection's name, or `documents_enable_effects.unnamed` for a person not told it.
    "documents_enable_effects.collection": (
        "Turning it on {also}puts {poss_repo} Markdown in loom_search for everyone who reads "
        "{readers}, and makes Loom's copies read-only (you edit the file and commit)."
    ),
    "documents_enable_effects.unnamed": "the collection the documents go to",
    "documents_off_notice": (
        "Loom can mark docs in {repo} when the code they describe changes. {effects} "
    ),
    "documents_off.can_enable": "Run loom docs enable --repo {repo_arg} in your terminal.",
    "documents_off.ask_admin": "Ask an admin of {repo} to run loom docs enable --repo {repo_arg}.",
    "documents_off.agent": (
        "Don't run loom docs enable yourself or call code.repo.set_documents: only a person "
        "turns repository documents on, from their own terminal."
    ),
    # A read that left hidden passages out of the text it served (`hidden_omitted_note`).
    "hidden.omitted": (
        "{n} hidden passage{s} of the original {was_were} left out of this text; a whole-text "
        "write built on it removes them."
    ),
}

REFUSALS: dict[str, str] = {
    # `expected_revision: 0` (create only) at an address that holds a live document.
    "conflict_create_only": "Not written: a document already exists at {uri} (revision {r}).",
    # `expected_revision: N` with another revision live.
    "conflict": (
        "Not written: {uri} is at revision {r} (by {actor_label}, {written_when}); you read "
        "{expected}. Read it again (knowledge.get) and redo your edit on it."
    ),
    # As `conflict`, for a live revision whose row records no writer (a server without
    # sign-in records none).
    "conflict_no_actor": (
        "Not written: {uri} is at revision {r} (written {written_when}); you read {expected}. "
        "Read it again (knowledge.get) and redo your edit on it."
    ),
    # `expected_revision: N` at an address where nothing is live.
    "conflict_nothing_live": (
        "Not written: no document is live at {uri}; you read revision {expected}. Read it "
        "again (knowledge.get) before you write it."
    ),
    # Any `expected_revision` at a live document no write numbered (revision 0, a row older
    # than revision numbers): no value names it; a text write without one numbers it.
    "conflict_unnumbered": (
        "Not written: {uri} has no revision number yet, so expected_revision cannot name "
        "it. Read it again (knowledge.get), redo your edit on it and send it without "
        "expected_revision."
    ),
    # A guarded write whose revision is the one a read serves, at an address whose head
    # ClickHouse does not hold (`write_outcome.Settled.unpublished`).
    "conflict_unpublished": (
        "Not written: {uri} has a newer version that a read of the document does not "
        "serve until an operator's reconcile publishes or deletes it. Reading it again "
        "and sending this write again changes nothing until then."
    ),
    # A text write to a repository's document by anyone but the mirror (423).
    "mirrored_from_repository": (
        "{uri} is mirrored from {repo_path} in {repo}; edit that file and commit (if you are "
        "not working in that repository, tell the user). The mark clears when the commit "
        "reaches trunk; never confirm a section you changed in an unmerged branch."
    ),
    # A confirm whose `seen_commit` is not the mark's latest commit (`{commit}` at 12
    # characters); nothing of the call was written.
    "confirm_moved_on": (
        "Not confirmed: {section} changed again in {commit}. Read that change first."
    ),
    # A confirm by a caller who cannot read a repository, source or decision of the mark
    # (403); it names none.
    "cannot_read_change": (
        "Not confirmed: you cannot read the change behind this mark. Tell the user; someone "
        "who can read it must check the section."
    ),
    # A decision confirm whose decision changed again since the version it names (409).
    "decision_changed": (
        "Not confirmed: decision {key} changed again since version {version}; it is at "
        "version {version_now}. Read it, then confirm with that version."
    ),
    # A decision confirm entry with a section (422).
    "confirm_section_not_document": (
        'confirm[{index}]: a decision mark is document level; send section "".'
    ),
    # A confirm from an agent without a note (422).
    "confirm_note_required": (
        "Not confirmed: say in note why the section still holds after the change."
    ),
    # A confirm entry whose section address names no section, or several (422).
    "confirm_section_unknown": (
        'confirm[{index}]: no single section of {uri} is addressed as "{section}"; use the '
        'heading path joined with " > ".'
    ),
    # A confirm entry that names more than one of seen_commit, seen_source, seen_decision
    # and mark_id (422): one form would be applied and the other dropped.
    "confirm_forms_combined": (
        "confirm[{index}]: send one of seen_commit, seen_source, seen_decision and mark_id; "
        "confirm each in an entry of its own."
    ),
    # A confirm entry without a 7-40 hex `seen_commit` (422).
    "confirm_seen_commit_required": (
        "confirm[{index}]: send seen_commit, the commit you read the change at."
    ),
    # knowledge.list `repo` or `order: "stale_since"` without `stale: true` (422).
    "repo_needs_stale": "repo lists a repository's stale sections: send it with stale: true.",
    "stale_since_needs_stale": (
        "order stale_since lists stale sections: send it with stale: true."
    ),
    # knowledge.list `cause` without `stale: true` (422).
    "cause_needs_stale": (
        "cause lists stale documents by what marked them: send it with stale: true."
    ),
    # knowledge.add or knowledge.upsert sending `decisions` with no text (422).
    "decisions_need_text": "decisions is merged into the document's text: send it with content.",
    # knowledge.list `rests_on` that names no decision (422).
    "rests_on_invalid": (
        "rests_on takes decision:<16 hex>, <namespace>/decision:<16 hex> or "
        "memory:<namespace>/decision:<16 hex>."
    ),
    # knowledge.list `rests_on` naming a bare key on a repository's list or over several
    # namespaces (422).
    "rests_on_needs_namespace": (
        "rests_on: {key} names no namespace, which a list of a repository or of several "
        "namespaces needs; write <namespace>/{key}."
    ),
    # `include_hidden` from an agent or over MCP (403).
    "include_hidden_person_only": (
        "Hidden passages are served only to a person. Work from the visible text; tell the "
        "user if you need the hidden part."
    ),
    # `hidden_visible` from an agent or over MCP (403).
    "hidden_visible_person_only": (
        "Only a person can choose which hidden passages agents read. Tell the user."
    ),
    # A `hidden_visible` entry that is not a passage the document holds now (422).
    "hidden_passage_unknown": (
        "Entry {index} of hidden_visible names no hidden passage this document holds now; "
        "read it with include_hidden."
    ),
    # A `hidden_visible` of more than `hidden_text.VISIBLE_MAX` entries (422).
    "hidden_visible_too_many": (
        "hidden_visible holds at most {limit} entries; send all_current to show every "
        "passage the document holds."
    ),
    # knowledge.ingest with both or neither of upload_id and recheck_hidden (422).
    "upload_or_recheck": (
        "Send upload_id to ingest a file, or recheck_hidden to re-check a live document; not both."
    ),
    # knowledge.ingest recheck_hidden with a field that describes an upload (422).
    "recheck_fields": (
        "A recheck keeps the live document's revision, title, tags, metadata and options: "
        "send it without {fields}."
    ),
    # A recheck of a document Loom did not extract from DOCX, HTML or PDF (422).
    "not_extracted": "Only DOCX, HTML and PDF files Loom extracted are checked for hidden text.",
    # A recheck of a document whose original is not stored (409).
    "no_original": "This document's original is not stored: it stays not checked.",
    # A download of an original that holds hidden text, by an agent or over MCP (403).
    "download_hidden": (
        "This original holds text hidden from agents; read it with knowledge.get, which "
        "leaves the hidden passages out."
    ),
    # A `derived_from` entry naming a source that is missing, unreadable, at a revision
    # above its live one, the page itself or named twice (422); `{field}` is the entry's
    # field path. One text for every case.
    "derived_from_unknown": (
        "Not written: {field} names no document you can read at that revision."
    ),
    # A `replaces` entry naming a document that is missing, in a namespace the writer
    # cannot write, malformed, the document itself or named twice (422); `{field}` is the
    # entry's field path. One text for every case.
    "replaces_unknown": "Not written: {field} names no document you can write.",
    # A `derived_from` list longer than knowledge_derived_from_max (422); `{field}` is the
    # list's path (`derived_from`, `entries[2].derived_from`).
    "derived_from_limit": (
        "Not written: {field} names {n} sources; a write may name at most {max} "
        "(setting knowledge_derived_from_max)."
    ),
    # A `replaces` list longer than knowledge_replaces_max (422); `{field}` as above.
    "replaces_limit": (
        "Not written: {field} names {n} documents; a write may replace at most {max} "
        "(setting knowledge_replaces_max)."
    ),
    # A built-from confirm whose `seen_source` is not the source's live revision (or its
    # last one, deleted); nothing of the call was written.
    "confirm_source_moved_on": (
        "Not confirmed: {uri} is now at revision {revision}. Read that revision first."
    ),
    "confirm_source_deleted": (
        "Not confirmed: {uri} was deleted at revision {revision}; send that revision with "
        "deleted: true."
    ),
    # A built-from confirm entry with a section (422).
    "confirm_source_section": (
        'confirm[{index}]: a page\'s built-from mark is document level: send section "".'
    ),
    # A `mark_id` confirm of a mark whose open parts still name sources (422).
    "confirm_mark_names_sources": (
        "confirm[{index}]: this mark still names sources you can read: confirm each with "
        "seen_source."
    ),
    # An agent's act on a document a person protected, or on one under a protected prefix
    # (423); `{person}` is the protector's `actor_label`.
    "document_protected": (
        "{op} refused: {uri} is protected by {person}; only a person can change it. Leave it "
        "as it is and tell the user what you would change. Don't look for another way to "
        "write it."
    ),
    # As `document_protected`, for a protector a user erasure removed or a prefix whose
    # setter it blanked: the document stays protected and the refusal names no one.
    "document_protected_no_actor": (
        "{op} refused: {uri} is protected; only a person can change it. Leave it as it is and "
        "tell the user what you would change. Don't look for another way to write it."
    ),
    # An agent's write whose `replaces` names a protected document the page does not
    # replace yet, or one under a protected prefix (423, `refused_action: "replaces"`),
    # by the entry as sent: the write's own document is not what was refused.
    "replaces_protected": (
        "{op} refused: {declared} is protected by {person}, and only a person can mark it "
        "replaced. Leave it out of replaces and tell the user what your document replaces. "
        "Don't look for another way to replace it."
    ),
    # As `replaces_protected`, under a prefix whose setter a user erasure blanked.
    "replaces_protected_no_actor": (
        "{op} refused: {declared} is protected, and only a person can mark it replaced. "
        "Leave it out of replaces and tell the user what your document replaces. Don't "
        "look for another way to replace it."
    ),
    # An agent's create of a document under a protected prefix (423).
    "prefix_protected": (
        "Not created: documents under {prefix} are protected (prefix set by {person}); tell "
        "the user what you would write. Don't look for another way to write it."
    ),
    # As `prefix_protected`, for a prefix whose setter a user erasure blanked.
    "prefix_protected_no_actor": (
        "Not created: documents under {prefix} are protected; tell the user what you would "
        "write. Don't look for another way to write it."
    ),
    # As `prefix_protected`, under the prefix '', which covers the whole namespace.
    "namespace_protected": (
        "Not created: every document in {ns} is protected (set by {person}); tell the user "
        "what you would write. Don't look for another way to write it."
    ),
    # As `namespace_protected`, for a setter a user erasure blanked.
    "namespace_protected_no_actor": (
        "Not created: every document in {ns} is protected; tell the user what you would "
        "write. Don't look for another way to write it."
    ),
    # An agent's setting change that would close marks on protected documents of a
    # namespace it reads (423); it names no document.
    "scope_protected": (
        "{op} refused: turning automatic anchors off or changing the repository here would "
        "close marks on documents a person protected in {ns}; only a person can do it. Tell "
        "the user. Don't do it yourself another way."
    ),
    # As `scope_protected`, for a namespace the caller cannot read (403): it names nothing
    # of it.
    "scope_person_only": (
        "{op} refused: this change would close marks on documents that a person protected "
        "or holds for review; only a person can make it. Tell the user. Don't do it yourself "
        "another way."
    ),
    # As `scope_protected`, for a namespace under Agent drafts (403 review_required).
    "scope_review_required": (
        "{op} refused: agent changes to the documents of {ns} need a person's review, and "
        "this setting would close their marks. Tell the user; a person can change it. Don't "
        "do it yourself another way."
    ),
    # An agent's change to a published document under Agent drafts that cannot be held as
    # a draft (403): a delete, a move, a metadata edit, a confirm, an ingest.
    "review_required": (
        "{op} refused: agent changes to published documents in {ns} need a person's review; "
        "only text edits can be held as drafts. Leave it and tell the user; a person can do "
        "it on the Documents page. Don't do it yourself another way."
    ),
    # An agent token, or any call not over HTTP, setting protection or protected prefixes
    # (403).
    "protection_person_only": "Only a person can change protection. Tell the user.",
    # The same, turning Agent drafts on or off.
    "policy_person_only": "Only a person can change document review. Tell the user.",
    # The same, changing a collection's document rules.
    "rules_person_only": "Only a person can change a collection's document rules. Tell the user.",
    # The same, drawing or labelling extractor link samples, which show stored item text.
    "link_audit_person_only": (
        "Only a person can draw or label extractor link samples. Tell the user; a namespace "
        "admin does it on Review queue → Link audits."
    ),
    # The same, confirming an agent's finding (knowledge.links.confirm).
    "link_confirm_person_only": (
        "Only a person confirms an agent's finding, in the document's Links section or with "
        "`loom call knowledge.links.confirm`. Tell the user."
    ),
    # A record write whose record is stored while another write of its finding holds the
    # finding's lease (503).
    "finding_busy_stored": (
        "The record is stored; its finding link was not written because another write of "
        "this finding is in progress. Write the record again to link it."
    ),
    # A confirmation while another write of the finding holds its lease (503).
    "finding_busy_confirm": (
        "Another write of this finding is in progress; nothing was confirmed. Try again in a "
        "second."
    ),
    # A record write whose record is stored and whose link the link store failed or
    # refused (503).
    "finding_unlinked": (
        "The record is stored; its finding link was not written. Write the record again to "
        "link it, or to read why the link is refused."
    ),
    # The same, attesting a mail source's mailbox or acknowledging its wide credential.
    "attestation_person_only": (
        "Only a person admin can attest a mailbox or acknowledge a wide credential, over "
        "HTTP, with `--attest-mailbox MAILBOX PURPOSE OWNER` or "
        "`--acknowledge-wide-credential`: on `loom knowledge source update --namespace <ns> "
        "--name <source>` for a registered source, and on `loom knowledge source assign` or "
        "in the dashboard (Add a source, then a worker subject's connection, then Mailbox or "
        "list archive) for a new one. Tell the user."
    ),
    # The same, publishing or rejecting a document draft.
    "draft_person_only": (
        "Document drafts are published or rejected by a person. Tell the user; a person can "
        "do it on the Documents page. Don't do it yourself another way."
    ),
    # A publish whose approved_sha256 is not the hash of the draft's title and text (409).
    "approved_sha256": (
        "This draft's title or text changed since you read it; read it again and approve "
        "what it holds."
    ),
    # A decision on a draft already decided the other way (409).
    "draft_decided": "This draft was already {state}; nothing changed.",
    # A decision on a draft a newer revision overtook (409).
    "draft_outdated": (
        "Revision {revision} was published after this draft was made; reject it or ask for a "
        "new draft."
    ),
    # A publish of a draft whose text the live revision already holds (409).
    "draft_live": (
        "Revision {revision} already holds what this draft proposes; there is nothing to "
        "publish. Reject it with a note."
    ),
    # An agent's new draft past the limits (409).
    "author_drafts_max": (
        "You hold {n} drafts waiting for review in {ns}; ask the user to review them before "
        "writing more."
    ),
    "namespace_drafts_max": (
        "{ns} holds {n} drafts waiting for review; ask the user to review them before writing more."
    ),
    # A write judged a draft before it embedded and publish under the claim (503).
    "rules_changed": (
        "{ns}'s review settings changed while this write was prepared; nothing was written. "
        "Send it again."
    ),
    # An agent's text write held as a draft (200 outcome draft); `{link}` opens it on the
    # Documents page.
    "draft_stored": (
        "Held as a draft for review; readers still get revision {revision}. Your next write "
        "to this document must build on this draft (expected_draft_sha256: {hash}). A person "
        "with writer role on {ns} publishes it on the Documents page: tell the user a draft "
        "waits: {link}."
    ),
    # `draft_stored` of a new document's draft, with nothing live at its address.
    "draft_stored_new": (
        "Held as a draft for review; readers find no document at {uri} yet. Your next write "
        "to this document must build on this draft (expected_draft_sha256: {hash}). A person "
        "with writer role on {ns} publishes it on the Documents page: tell the user a draft "
        "waits: {link}."
    ),
    "draft_stored_replaces": " Publishing creates {uri} and marks {old_uri} replaced.",
    "draft_stored_source": " The next sync overwrites a published edit; fix it in {source_name}.",
    # An agent's write to a document it holds an open draft of, without naming the draft
    # (200 conflict own_draft).
    "conflict_own_draft": (
        "Not written: your draft of {uri} waits for review. Read it (knowledge.get, draft: "
        '"mine"), redo your edit on it and send expected_draft_sha256.'
    ),
    # A write naming a draft that was decided or outdated (200 conflict draft_decided);
    # `{note}` is ": <the decision note>" or ''.
    "conflict_draft_decided": (
        "Not written: the draft you built on was {state}{note}. Read {uri} again "
        "(knowledge.get), redo your edit on revision {revision} and send it without "
        "expected_draft_sha256."
    ),
    # A write naming a hash no draft of its author has, while it holds no open draft (200
    # conflict draft_unknown).
    "conflict_draft_unknown": (
        "Not written: you hold no draft of {uri} with that expected_draft_sha256. Read {uri} "
        "(knowledge.get), redo your edit on revision {revision} and send it without "
        "expected_draft_sha256."
    ),
    # A person who neither set the protection nor administers the namespace removing it.
    "protection_owner": ("Only {person} or an admin of {ns} can remove this protection; ask them."),
    # As `protection_owner`, for a protector a user erasure removed.
    "protection_owner_no_actor": "Only an admin of {ns} can remove this protection; ask them.",
    # Protecting a repository's document (409): it is read-only in Loom already.
    "protect_repository_document": (
        "{uri} is already read-only in Loom except to the repository mirror; protect "
        "{repo_path} in the repository instead."
    ),
    # An agent's write whose namespace's review rules could not be read (503).
    "rules_unread": ("Could not read {ns}'s review settings; nothing was written. Retry in {n} s."),
    # As `rules_unread`, naming no namespace: a setting change's scope may hold one the
    # caller cannot read.
    "rules_unread_many": (
        "Could not read the review settings of the namespaces this change reaches; nothing "
        "was changed. Retry in {n} s."
    ),
    # namespace.get's note to a person whose session token writes as a person in a
    # namespace holding protection or Agent drafts.
    "person_token_rules": (
        "This session's Loom token writes as a person ({subject}): document protection and "
        "Agent drafts in {ns} do not hold its writes. Use a coding-agent token (Settings › "
        "Tokens) so they apply."
    ),
    # An agent token, or any call not over HTTP, approving a composite read (403).
    "composite_person_only": (
        "Only a person approves a composite read, on the Catalogue tab or with `loom call "
        "knowledge.composite.approve`. Tell the user."
    ),
    # A declared composite read part that its op's input model refuses (422 invalid_part).
    "composite_invalid_part": (
        "Part {part} does not fit its op's input at {field}; run with dry_run for every "
        "part's errors."
    ),
    # An approval of a version whose description, a parameter's description or a string
    # default the card lint refuses (422 description_lint); `field` names the text.
    "composite_description_lint": (
        "The composite's {field} cannot be published: {rule} ({detail}). Edit it and set "
        "the composite again."
    ),
    # A change to one composite read while another holds its lease, or one that brings a
    # name into service while another holds the namespace's (503).
    "composite_busy": "Another change to this namespace's composite reads is in progress; retry.",
    # A new composite read name in a namespace that holds the most (422).
    "too_many_composites": (
        "This namespace already holds {limit} composite reads; remove one first."
    ),
    # A declaration with more parts than knowledge_composite_max_parts (422 too_many_parts).
    "composite_too_many_parts": (
        "Not stored: the composite declares {sent} parts and knowledge_composite_max_parts "
        "allows {limit}; remove parts or split it."
    ),
    # A binding of a parameter the declaration does not declare (422 undeclared_parameter).
    "composite_undeclared_parameter": (
        "Not stored: part {part}, bindings[{binding}], binds parameter {param}, which the "
        "composite does not declare; add it to params."
    ),
    # A binding of a part the declaration does not declare (422 unknown_part).
    "composite_unknown_part": (
        "Not stored: part {part}, bindings[{binding}], reads part {names}, which the "
        "composite does not declare."
    ),
    # A binding of the part itself or a later one (422 forward_reference).
    "composite_forward_reference": (
        "Not stored: part {part}, bindings[{binding}], reads part {names}, which is this "
        "part or a later one; a binding reads only an earlier part."
    ),
    # A live part that calls a composite read (422 nested_composite).
    "composite_nested": (
        "Not stored: part {part} calls another composite read; a live part calls a "
        "registration's named operation."
    ),
    # A discard of a version that is not pending (404 composite_not_pending).
    "composite_not_pending": (
        "No pending version {digest12} of {name} in this namespace; nothing was discarded."
    ),
}

_WORKER_PREFIX = "worker:"


def actor_label(actor: str) -> str:
    """How a note names a writer (`server.memory.app.provenance.writer_actor`): `dana
    (person)` for `human:dana`, `ci-bot (agent)` for `process:ci-bot` and any other
    token's actor, what a source's refusal calls a Loom worker that owns its documents'
    source fields, `Loom (<name>)` for another worker; '' for none, and for the
    `<erased>` a user erasure writes in place of the user."""
    if not actor or actor == ERASED:
        return ""
    if actor in SOURCE_METADATA_OWNERS:
        return SOURCE_METADATA_OWNERS[actor]
    if actor.startswith(_WORKER_PREFIX):
        return TEMPLATES["actor.worker"].format(name=actor.removeprefix(_WORKER_PREFIX))
    if review_policy.is_person(actor):
        return TEMPLATES["actor.person"].format(name=actor.removeprefix(trust.HUMAN_PREFIX))
    return TEMPLATES["actor.agent"].format(name=actor.removeprefix(trust.PROCESS_PREFIX))


def written_when(at: datetime | None) -> str:
    """`2026-12-12 10:04 UTC` for a time stored in UTC (naive) or with an offset; '' for
    none."""
    if at is None:
        return ""
    utc = at.astimezone(UTC) if at.tzinfo is not None else at
    return TEMPLATES["written_when"].format(at=utc)


def conflict_note(source_uri: str, current: DocumentCurrent, *, expected: int) -> str:
    """The sentence of a write that stored nothing because `current`, the live document,
    is not the revision it named (`expected`, 0 for create only)."""
    label = actor_label(current.actor)
    if current.written_at is None:  # nothing live: a live revision has its write time
        key = "conflict_nothing_live"
    elif current.revision == 0:
        key = "conflict_unnumbered"
    elif expected == 0:
        key = "conflict_create_only"
    else:
        key = "conflict" if label else "conflict_no_actor"
    return REFUSALS[key].format(
        uri=source_uri,
        r=current.revision,
        actor_label=label,
        written_when=written_when(current.written_at),
        expected=expected,
    )


def hidden_omitted_note(n: int) -> str:
    """The sentence of a read that left `n` hidden passages out of its text; '' for 0."""
    if not n:
        return ""
    return TEMPLATES["hidden.omitted"].format(
        n=n, s="" if n == 1 else "s", was_were="was" if n == 1 else "were"
    )


def refusal_text(code: str, **fields: Any) -> str:
    """The refusal `code` filled with `fields`; a field it names and `fields` lacks raises
    KeyError."""
    return REFUSALS[code].format_map(fields)


_OPTIONAL = re.compile(r"\[([^\[\]]*)\]")
_NAMES = re.compile(r"\{(\w+)")


def _fill(key: str, /, **fields: Any) -> str:
    """TEMPLATES[key] filled with `fields`, each `[...]` part dropped unless every value it
    names is set."""

    def part(m: re.Match[str]) -> str:
        return m.group(1) if all(fields[n] for n in _NAMES.findall(m.group(1))) else ""

    return _OPTIONAL.sub(part, TEMPLATES[key]).format_map(fields)


def _c(commit: str) -> str:
    return commit[:COMMIT_CHARS]


# ---- Served marks: what a reader is told of a document's marks (marks_read.served) ----


@dataclass(frozen=True)
class ServedPlace:
    path: str
    name: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class ServedClose:
    at: datetime
    how: str
    by: str
    by_kind: str
    by_channel: str
    note: str
    revision: int
    commit: str  # '' for a caller who cannot read the part's repository
    commit_author: str
    replaced_by: ServedReplacer | None = None  # `replaced`: the document whose link closed it


@dataclass(frozen=True)
class ServedSource:
    """A source a page was built from, as one reader may know of it: unreadable leaves out
    its namespace, address, title and revisions."""

    readable: bool
    state: str  # live | revised | deleted | gone | returned
    namespace: str
    source_uri: str
    display: str  # the address, with its namespace when not the page's
    title: str
    revision: int
    revision_now: int


@dataclass(frozen=True)
class ServedReplacer:
    """The live document that replaces a document, as one reader may know of it:
    unreadable leaves out its namespace, address and title."""

    readable: bool
    namespace: str = ""
    source_uri: str = ""
    display: str = ""  # the address, with its namespace when not the replaced document's
    title: str = ""


def replaced_line(replacer: ServedReplacer) -> str:
    """What a replaced document's hit says of the document that replaces it."""
    if not replacer.readable:
        return TEMPLATES["replaced.unreadable"]
    named = f"[{replacer.display}] {replacer.title}".rstrip()
    return TEMPLATES["replaced.readable"].format(named=named)


def link_warning_text(w: LinkWarning, *, replaces_max: int) -> str:
    """Why a frontmatter replaces entry was stored but not linked, in one sentence. A
    `limit_exceeded` warning names `replaces_max`, the setting as it is now, which may
    differ from the one in force when the warning was stored; its `detail` keeps the
    count it was raised on."""
    if w.code == "limit_exceeded":
        return TEMPLATES["link_warning.limit_exceeded"].format(max=replaces_max)
    if w.code == "replaces_unknown" and w.detail == UNVERIFIED:
        return TEMPLATES["link_warning.replaces_unverified"].format(key=w.key, declared=w.declared)
    return TEMPLATES[f"link_warning.{w.code}"].format(
        key=w.key, declared=w.declared, detail=w.detail
    )


@dataclass(frozen=True)
class ServedDecision:
    """One decision a document rests on, as one reader is told it. Unreadable, or unread,
    leaves every key, text and version field empty and names no change kind: the kind of
    a change is read in the reader's scope as its text is."""

    readable: bool
    # The read of the decision failed: neither readable nor unreadable is known. Never set
    # together with readable.
    unread: bool = False
    namespace: str = ""
    key: str = ""
    printed: str = ""  # how a note prints it (`decision_links.display_key`)
    stage: Stage | Literal[""] = ""
    change_kind: ChangeKind | Literal[""] = ""  # '' for a decision named by no part
    changed_at: datetime | None = None
    scenario: str = ""
    outcome: str = ""  # the decision's outcome now, cut for a note
    realized_outcome: str = ""  # cut for a note
    worked: bool | None = None  # outcome_recorded: whether it worked; None: not said
    # superseded: the successor's address and how a note prints it; '' when there is none
    # or its reader cannot read it
    successor: str = ""
    successor_printed: str = ""
    successor_readable: bool = False
    successor_scenario: str = ""  # UNREADABLE_SCENARIO for a successor its reader cannot read
    successor_outcome: str = ""
    # Who made the change, as a note names a writer (`actor_label`): the successor's
    # writer for superseded (with a readable successor), the decision's own for revised
    # and outcome_recorded; '' otherwise.
    changed_by: str = ""
    revision_used: int = 0  # the version the document was written or confirmed against
    revision_now: int = 0


UNREADABLE_DECISION = ServedDecision(readable=False)
UNREAD_DECISION = ServedDecision(readable=False, unread=True)


@dataclass(frozen=True)
class ServedPart:
    key: str
    kind: str
    channel: str
    declared: str
    declared_in: str
    repo_id: str  # the part's repository ('' for a source)
    code_namespace: str  # its trunk code namespace; '' for a caller who cannot read it
    change_readable: bool  # the caller reads the part's repository
    state: str
    change_kind: str
    open: bool
    # '' and None for a caller who cannot read the part's repository
    anchored_commit: str
    first_commit: str
    latest_commit: str
    latest_author: str
    place: ServedPlace | None
    was: ServedPlace | None
    opened_at: datetime
    returned_at: datetime | None
    closed: ServedClose | None
    source: ServedSource | None = None  # a built-from part's source
    decision: ServedDecision | None = None  # a decision part's decision


@dataclass(frozen=True)
class ServedMark:
    """One mark as one reader is told it: an open one, or an episode of a history."""

    mark_id: str
    cause: Literal["code", "source", "decision"]
    section_key: str
    section: str  # the section's address; '' for the document level
    section_path: tuple[str, ...]
    repo_ids: tuple[str, ...]  # the repositories of its open parts
    code_namespaces: tuple[str, ...]
    # parallel to repo_ids: the display name to a reader, else the reference the
    # document declares (marks_read.declared_label)
    repo_labels: tuple[str, ...]
    worst_state: str
    demotes: bool
    sorts_last: bool
    change_readable: bool  # the caller reads every part's repository
    # '' unless change_readable
    first_commit: str
    latest_commit: str
    latest_commit_author: str
    section_sha256: str
    opened_at: datetime
    changed_at: datetime
    parts: tuple[ServedPart, ...]
    # every open changed part is a body change its repository labels instead of demoting
    body_label: bool
    # how a closed episode closed; None while open
    closed: ServedClose | None = None
    sources_total: int = 0  # a built-from mark: the page's live sources

    @property
    def open_parts(self) -> list[ServedPart]:
        return [p for p in self.parts if p.open]


@dataclass(frozen=True)
class CheckView:
    """One repository's check state as a note needs it."""

    # the display name to a reader, else the reference the document declares
    repo_label: str
    state: str
    reason: str
    # '' and 0 for a caller who cannot read the repository
    checked_commit: str
    lag_s: int
    error: str
    documents_off: bool
    anchored: bool  # the trunk holds a live anchor
    repo_id: str
    readable: bool
    # owner/name, trunk code namespace and indexed head; '' for a caller who cannot read
    # the repository
    name: str = ""
    code_namespace: str = ""
    indexed_head: str = ""


# ---- Where a section is ----

_HEADING_PART = " › {heading_path}"


def location(owner: TextOwner, *, source_uri: str, title: str, section_path: Sequence[str]) -> str:
    """How a line names a section: `docs/specs/auth.md › Token validation` for a
    repository's document, else `[source_uri] Title › Heading`; the heading part is left
    out for the document level and the preamble (an empty `section_path`). Filled without
    `_fill`, whose `[...]` would take the address's brackets for an optional part."""
    if owner.kind == "repository":
        key, fields = "hook.location_repository", {"repo_path": owner.repo_path or source_uri}
    else:
        key, fields = "hook.location", {"source_uri": source_uri, "title": title}
    template = TEMPLATES[key]
    if not section_path:
        template = template.replace(_HEADING_PART, "")
    if key == "hook.location" and not title:
        template = template.replace(" {title}", "")
    return template.format_map({**fields, "heading_path": ALT_SEPARATOR.join(section_path)})


# ---- Where the text is fixed ----


def write_mode(owner: TextOwner, verdict: ReaderVerdict = "publish") -> WriteMode:
    """How a reader changes a document of `owner` under the review `verdict` it would
    get: a repository's document only in its repository, whatever the verdict."""
    if owner.kind == "repository":
        return "repository"
    return _MODES[owner.kind][verdict]


_MODES: dict[str, dict[str, WriteMode]] = {
    # review_required reads as protected: knowledge.upsert drafts rather than refuses
    "loom": {
        "publish": "publish",
        "draft": "draft",
        "locked": "protected",
        "review_required": "protected",
    },
    "source": {
        "publish": "source",
        "draft": "source_draft",
        "locked": "source_protected",
        "review_required": "source_protected",
    },
    # an ingest is never held as a draft: the policy refuses an agent's upload
    "file": {
        "publish": "file",
        "draft": "file_refused",
        "locked": "file_protected",
        "review_required": "file_refused",
    },
}


def _owner_fields(owner: TextOwner) -> dict[str, str]:
    return {
        "repo_path": owner.repo_path,
        "repo": owner.repo_name or owner.repo,
        "source_name": owner.source_name or NO_SOURCE_NAME,
    }


def fix_clause(owner: TextOwner, mode: WriteMode, *, draft_clears: bool) -> str:
    """Where a reader fixes a marked section: leave it to the waiting draft that already
    changes it; redraft a document whose live text Loom drafted from code; else by write
    mode."""
    if draft_clears:
        return LEAVE_DRAFT
    if owner.redraft and mode in REDRAFT_MODES:
        return TEMPLATES["fix.redraft"].format(command=owner.redraft)
    return TEMPLATES[f"fix.{mode}"].format_map(_owner_fields(owner))


def get_line(owner: TextOwner, mode: WriteMode, *, revision: int) -> str:
    """knowledge.get's line on how to change the document: the revision to send as
    `expected_revision`, or where its text is owned. A live revision no write numbered
    (0) is named by no value, so its writer sends none."""
    key = "get.unnumbered" if mode == "publish" and revision == 0 else f"get.{mode}"
    return TEMPLATES[key].format_map({**_owner_fields(owner), "revision": revision})


# ---- A marked section's note ----


def _anchor(p: ServedPart) -> str:
    """The anchor as a note names it: where it was written against, else as declared."""
    if p.kind == "symbol":
        name = p.was.name if p.was and p.was.name else p.declared.removeprefix("#")
    elif p.kind == "file":
        name = p.was.path if p.was else p.declared
    else:
        name = p.declared
    return f"`{name}`"


def _now_at(p: ServedPart) -> str:
    """Where the part's code is now, when not where it was anchored; '' otherwise."""
    if p.place is None or p.place == p.was:
        return ""
    if p.kind != "symbol":
        return f"`{p.place.path}`"
    lines = f":{p.place.start_line}-{p.place.end_line}" if p.place.start_line > 0 else ""
    return f"`{p.place.name}` at {p.place.path}{lines}"


def _edit(p: ServedPart) -> str:
    """The edit that drops a part whose code is gone, by how it was declared."""
    if p.channel == "automatic":
        name = p.was.name if p.was and p.was.name else p.declared.removeprefix("#")
        return TEMPLATES["edit.automatic"].format(name=name)
    if p.channel == "frontmatter":
        key = "edit.frontmatter_symbol" if p.kind == "symbol" else "edit.frontmatter_path"
        return TEMPLATES[key].format(declared_in=p.declared_in, declared=p.declared)
    return TEMPLATES["edit.inline"].format(declared=p.declared)


def _changed_part(p: ServedPart) -> str:
    return _fill(
        "hit.changed_part",
        a=_anchor(p),
        signature_or_body=p.change_kind or "body",
        n_at=_now_at(p),
        c_anchored=_c(p.anchored_commit),
        c=_c(p.latest_commit),
    )


def _gone_part(p: ServedPart) -> str:
    return _changed_part(p) if p.state == "changed" else _edit(p)


def _code_group(parts: Sequence[tuple[ServedPart, ServedMark]], n: int, fix: str) -> str:
    """The note of the changed, unresolved and missing parts, worst first, worded by the
    worst state; `n` parts past the named ones."""
    first, second = parts[0][0], parts[1][0] if len(parts) > 1 else None
    if first.state == "changed" and all(m.body_label for _, m in parts):
        return _fill(
            "hit.changed_body",
            a1=_anchor(first),
            c=_c(first.latest_commit),
            n_at=_now_at(first),
            a2=_anchor(second) if second else "",
            n=n,
            fix=fix,
        )
    if first.state == "changed":
        return _fill(
            "hit.changed",
            p1=_changed_part(first),
            p2=_changed_part(second) if second else "",
            n=n,
            fix=fix,
        )
    return _fill(
        "hit.missing" if first.state == "missing" else "hit.unresolved",
        a=_anchor(first),
        c=_c(first.latest_commit),
        edit1=_gone_part(first),
        edit2=_gone_part(second) if second else "",
        n=n,
        fix=fix,
    )


def _moved_link(p: ServedPart) -> dict[str, Any]:
    """A moved part as `code_change.moved_note` reads a memory's relocated link."""
    place, was = p.place, p.was
    assert place is not None and was is not None
    return {
        "path": place.path,
        "symbol": place.name,
        "start_line": place.start_line,
        "end_line": place.end_line,
        "was_path": was.path,
        "was_symbol": was.name,
    }


_RANK = code_change.STATE_RANK
# a built-from mark's lead source: deleted, then revised, then one no longer available
_SOURCE_LEAD = {"deleted": 0, "revised": 1, "gone": 2}


def _source_form(p: ServedPart) -> tuple[str, dict[str, Any]]:
    """How one changed source of a page is worded, as its reader may know of it: the
    template's last key segment and its fields."""
    src = p.source
    if p.state == "gone" or src is None:
        return "gone", {}
    state = "deleted" if p.state == "deleted" else "revised"
    if not src.readable:
        return f"{state}_unread", {}
    return state, {"display": src.display, "now": src.revision_now, "used": src.revision}


def source_clause(p: ServedPart, *, more: int = 0) -> str:
    """What one changed source of a page says; `more` other parts count as `+N more`
    before its closing check."""
    form, fields = _source_form(p)
    return _fill(f"source.{form}", more=more, **fields)


def _source_group(src: Sequence[tuple[ServedPart, ServedMark]], later: int) -> str:
    """The note of a page's changed sources: the one, or how many of how many and the
    first; `later` parts of later groups count as `+N more`."""
    if len(src) == 1:
        return source_clause(src[0][0], more=later)
    form, fields = _source_form(src[0][0])
    first = TEMPLATES[f"source.first.{form}"].format(**fields)
    total = max(src[0][1].sources_total, len(src))
    return _fill("source.several", total=total, n=len(src), first=first, more=later)


def _sources_back(back: Sequence[tuple[ServedPart, ServedMark]]) -> str:
    """The note of sources back to the text the page was built from: the first its reader
    can read, the others as `+N more`; '' when they can read none."""
    shown = [p.source for p, _ in back if p.source is not None and p.source.readable]
    return _fill("source.returned", display=shown[0].display, n=len(back) - 1) if shown else ""


def _source_order(x: tuple[ServedPart, ServedMark]) -> tuple[int, str]:
    src = x[0].source
    return (_SOURCE_LEAD[x[0].state], src.display if src else "")


def _lead(parts: Sequence[tuple[ServedPart, ServedMark]], fix: str) -> str:
    """The first non-empty group, in the order code changes, changed sources, moves, code
    returns, source returns; the parts past its first NAMED and every later group's count
    as `+N more`. A returned part is no alarm: alone it says the code or the source is
    back."""
    code = sorted(
        (x for x in parts if x[0].state in ("changed", "unresolved", "missing")),
        key=lambda x: -_RANK[x[0].state],
    )
    src = sorted((x for x in parts if x[0].state in _SOURCE_LEAD), key=_source_order)
    moved = [x for x in parts if x[0].state == "moved" and x[0].place and x[0].was]
    returned = [x for x in parts if x[0].state == "returned"]
    back = [x for x in returned if x[1].cause == "code"]
    src_back = [x for x in returned if x[1].cause == "source"]
    groups = [g for g in (code, src, moved, back, src_back) if g]
    if not groups:
        return ""
    lead, later = groups[0], sum(len(g) for g in groups[1:])
    n = max(len(lead) - NAMED, 0) + later
    if lead is code:
        return _code_group(code, n, fix)
    if lead is src:
        return _source_group(src, later)
    if lead is moved:
        note = code_change.moved_note([_moved_link(p) for p, _ in moved[:NAMED]])
        return TEMPLATES["hit.moved"].format(moved_note=note + (f"; +{n} more" if n else ""))
    if lead is back:
        a2 = _anchor(back[1][0]) if len(back) > 1 else ""
        return _fill("hit.returned", a1=_anchor(back[0][0]), a2=a2, n=n)
    return _sources_back(src_back)


# ---- Decision marks ----

# the forms of a decision's change, in the order a note names them; `changed` words a
# change kind a later build wrote
_DECISION_FORMS = (
    "superseded",
    "retired",
    "expired",
    "revised",
    "outcome_failed",
    "outcome_unknown",
    "changed",
    "outcome_worked",
)
_DECISION_TAIL = {
    "superseded": "decision.tail.superseded",
    "retired": "decision.tail.removed",
    "expired": "decision.tail.removed",
    "revised": "decision.tail.revised",
    "outcome_failed": "decision.tail.outcome_failed",
    "outcome_unknown": "decision.tail.revised",
    "changed": "decision.tail.revised",
    "outcome_worked": "decision.tail.outcome_worked",
}
_OUTCOME_FORM = {True: "outcome_worked", False: "outcome_failed", None: "outcome_unknown"}
_DEPARTED = ("superseded", "retired", "expired")  # a key a fix deletes or swaps


def change_form(d: ServedDecision) -> str:
    """How a decision's change is worded: its kind, an outcome by whether it worked; ''
    with no change its reader may know of."""
    if d.change_kind == "outcome_recorded":
        return _OUTCOME_FORM[d.worked]
    return d.change_kind


def _form(d: ServedDecision) -> str:
    """How a note words a readable decision's change: its change form, `changed` for a
    kind this build does not know."""
    return change_form(d) or "changed"


def successor_scenario(succ: ServedDecision | None) -> str:
    """A successor's scenario as its reader is told it: UNREADABLE_SCENARIO for one they
    cannot read; '' when there is none."""
    if succ is None:
        return ""
    return succ.scenario if succ.readable else UNREADABLE_SCENARIO


def day(at: datetime | None) -> str:
    """The UTC day of `at` (naive UTC or aware) as a note prints it; '' for none."""
    if at is None:
        return ""
    return (at.astimezone(UTC) if at.tzinfo is not None else at).strftime("%Y-%m-%d")


def _decision_lead(d: ServedDecision) -> str:
    form = _form(d)
    if form == "superseded" and not d.successor_readable:
        form = "superseded_unread" if d.successor_scenario else "superseded_none"
    return _fill(
        f"decision.lead.{form}",
        scenario=d.scenario,
        key=d.printed,
        date=day(d.changed_at),
        s_scenario=d.successor_scenario,
        s_key=d.successor_printed,
        s_outcome=d.successor_outcome,
        outcome=d.outcome,
        realized=d.realized_outcome,
    )


def _worded(parts: Iterable[ServedDecision]) -> list[ServedDecision]:
    """The parts a note words (readable), in the order it names them: by form, then by
    printed key."""
    readable = [d for d in parts if d.readable]
    return sorted(readable, key=lambda d: (_DECISION_FORMS.index(_form(d)), d.printed))


def decision_fix(
    parts: Sequence[ServedDecision], owner: TextOwner, mode: WriteMode, *, draft_clears: bool
) -> str:
    """The one fix of a decision mark's readable `parts`: leave it to a waiting draft that
    clears the mark; else the key edits in the document's `decisions:` (a swap for a
    readable successor, a delete for a decision that left with none), where its owner
    changes the text, then a confirm when a part's key stays right (revised, outcome).
    A lone part superseded by a decision its reader cannot read asks someone who can. A
    document whose live text Loom drafted from code is redrafted instead of edited: the
    redraft lists the decisions as they are now, and publishing it closes the part of each
    one it no longer lists."""
    if draft_clears:
        return LEAVE_DRAFT
    if owner.redraft and mode in REDRAFT_MODES:
        if any(d.change_kind not in _DEPARTED for d in parts):
            return TEMPLATES["decision.fix.redraft_confirm"].format(command=owner.redraft)
        return TEMPLATES["fix.redraft"].format(command=owner.redraft)
    edits: list[str] = []
    for d in parts:
        if d.change_kind == "superseded" and d.successor_readable:
            edits.append(
                TEMPLATES["decision.edit.swap"].format(key=d.printed, s_key=d.successor_printed)
            )
        elif d.change_kind == "superseded" and d.successor_scenario and len(parts) == 1:
            return TEMPLATES["decision.fix.ask"].format(key=d.printed)
        elif d.change_kind in _DEPARTED:
            edits.append(TEMPLATES["decision.edit.delete"].format(key=d.printed))
    deletes = [d.printed for d in parts if d.change_kind in _DEPARTED and not d.successor_readable]
    clause = fix_clause(owner, mode, draft_clears=False)
    if not edits:
        fix = clause
    elif owner.kind in ("repository", "source"):
        fields = _owner_fields(owner)
        fix = TEMPLATES[f"decision.fix.{owner.kind}"].format(edits=", ".join(edits), **fields)
    elif len(edits) == 1 and deletes:
        fix = TEMPLATES["decision.fix.loom_delete"].format(fix=clause, key=deletes[0])
    else:
        fix = TEMPLATES["decision.fix.loom"].format(fix=clause, edits=", ".join(edits))
    if len(edits) < len(parts):  # a revised or outcome part: its key stays right
        return TEMPLATES["decision.fix.confirm"].format(fix=fix)
    return fix


def decision_note(
    parts: Sequence[ServedDecision], owner: TextOwner, mode: WriteMode, *, draft_clears: bool
) -> str:
    """A decision mark's note from its open parts as served: one part, its lead and what to
    check with the fix; several, the first NAMED leads, the rest counted (unreadable ones
    too) and one fix for every readable part. '' when its reader can read no part: the
    hit line and `cannot_check_note` speak instead."""
    shown = _worded(parts)
    if not shown:
        return ""
    fix = decision_fix(shown, owner, mode, draft_clears=draft_clears)
    if len(parts) == 1:
        tail = TEMPLATES[_DECISION_TAIL[_form(shown[0])]]
        return _decision_lead(shown[0]) + tail.format(fix=fix)
    named = shown[:NAMED]
    text = ". ".join(_decision_lead(d) for d in named)
    if more := len(parts) - len(named):
        text += "; " + TEMPLATES["decision.more"].format(n=more)
    return text + TEMPLATES["decision.tail.several"].format(fix=fix)


def _decisions_of(mark: ServedMark) -> list[ServedDecision]:
    """The open parts' decisions of a decision mark, a part served with none unreadable."""
    return [p.decision or UNREADABLE_DECISION for p in mark.open_parts]


def fenced_decisions(mark: ServedMark) -> ServedMark:
    """`mark` with what its parts' decisions quote (`_decision_lead`: the scenario, the
    outcome and the realized one, the successor's scenario and outcome) fenced as data on
    the line (`prompt_fence.fenced_line`), for lines a client pastes into a prompt as
    served: a mark reads a decision's text from its record without the record's class,
    and any of it may be copied, so its text is fenced whatever the class, as the answer's
    `decision` fields are (`prompt_fence.UNTRUSTED_ANY_CLASS_FIELDS_UNDER`).
    `UNREADABLE_SCENARIO` is Loom's and stays. The same mark when no part quotes any."""
    parts = tuple(_fenced_part(p) for p in mark.parts)
    if all(a is b for a, b in zip(parts, mark.parts, strict=True)):
        return mark
    return replace(mark, parts=parts)


def _quoted(label: str, text: str) -> str:
    """A decision's `text` as a note quotes it on a fenced line."""
    if not text or text == UNREADABLE_SCENARIO:
        return text
    return prompt_fence.fenced_line(label, text)


def _fenced_part(p: ServedPart) -> ServedPart:
    d = p.decision
    if d is None:
        return p
    fenced = replace(
        d,
        scenario=_quoted("scenario", d.scenario),
        outcome=_quoted("outcome", d.outcome),
        realized_outcome=_quoted("realized_outcome", d.realized_outcome),
        successor_scenario=_quoted("successor_scenario", d.successor_scenario),
        successor_outcome=_quoted("successor_outcome", d.successor_outcome),
    )
    return p if fenced == d else replace(p, decision=fenced)


def _decision_clause(
    mark: ServedMark, owner: TextOwner, mode: WriteMode, draft_clears: bool
) -> str:
    parts = _decisions_of(mark)
    if note := decision_note(parts, owner, mode, draft_clears=draft_clears):
        return f" ({note})"
    unread = any(d.unread for d in parts)
    return TEMPLATES["hit.decision_unread" if unread else "hit.decision_unreadable"]


def decision_close_line(p: ServedPart) -> str:
    """The stale history's line for a decision part closed because its decision holds no
    row, or because it is back as the document last saw it; '' for any other close."""
    how = p.closed.how if p.closed is not None else ""
    if how == "decision_gone":
        return TEMPLATES["history.decision_gone"]
    if how != "decision_returned":
        return ""
    d = p.decision
    if d is None or not d.readable or not d.scenario:
        return TEMPLATES["history.decision_returned_unread"]
    return TEMPLATES["history.decision_returned"].format(scenario=d.scenario)


def decision_hint(key: str, namespaces: Sequence[str] | None) -> str:
    """Where else a bare `key` may be named: ` Write <namespace>/<key>.` for each of
    `namespaces` (those its reader reads that hold it), else how to name another one, as
    also when they could not be read (None)."""
    if namespaces:
        return "".join(TEMPLATES["decision.hint"].format(ns=ns, key=key) for ns in namespaces)
    return TEMPLATES["decision.hint_any"].format(key=key)


def rests_on_message(state: str, **fields: Any) -> str:
    """One entry of a document's Rests on list in one line: TEMPLATES[`rests_on.<state>`]
    filled with `fields`."""
    return _fill(f"rests_on.{state}", **fields)


def decision_warning_text(
    w: LinkWarning,
    *,
    doc_namespace: str,
    loom_held: bool,
    view: ServedDecision | None,
    successor: ServedDecision | None,
    elsewhere: Sequence[str] = (),
) -> str:
    """Why a write stored a `decisions` entry and did not link it, or keeps a link to a
    decision that left, worded for its writer. `view`: the decision as the writer may
    know of it (still_names_changed: its open part); `successor`: the decision that
    superseded it (not_live); `elsewhere`: the other namespaces the writer reads that hold
    a bare key (unknown); `loom_held`: the document's text is written in Loom."""
    fields = {"declared": w.declared, "detail": w.detail, "doc_ns": doc_namespace}
    if w.code == "unknown":
        ref = parse_ref(w.declared, "")
        ns = ref.namespace if ref is not None and ref.namespace else doc_namespace
        text = TEMPLATES["decision_warning.unknown"].format(ns=ns, **fields)
        if ref is not None and not ref.namespace:  # a bare key
            return text + decision_hint(ref.key, elsewhere)
        return text
    if w.code == "not_live":
        s_scenario = successor_scenario(successor)
        text = _fill(f"decision_warning.not_live.{w.detail}", s_scenario=s_scenario, **fields)
        if successor is None or not successor.readable:
            return text
        return text + TEMPLATES["decision_warning.name_instead"].format(s_key=successor.printed)
    if w.code == "still_names_changed":
        if view is None or not view.readable:
            text = TEMPLATES["decision_warning.still_names.unreadable"].format(**fields)
        else:
            text = _fill(
                f"decision_warning.still_names.{w.detail}",
                date=day(view.changed_at),
                s_key=view.successor_printed,
                **fields,
            )
        return text + TEMPLATES["decision_warning.argument_adds"] if loom_held else text
    return TEMPLATES[f"decision_warning.{w.code}"].format(max=DECISIONS_MAX, **fields)


def merge_warning_text(item: str, code: str, detail: str) -> str:
    """Why an item of a `decisions` argument was not merged into the document's text:
    `code` not_a_key, or not_merged with `detail` property, multiline or the fault that
    left the frontmatter unread."""
    if code == "not_a_key":
        return TEMPLATES["decision_merge.not_a_key"].format(item=item)
    if detail in (PROPERTY, MULTILINE):
        return TEMPLATES[f"decision_merge.{detail}"].format(item=item)
    return TEMPLATES["decision_merge.unreadable"].format(item=item, fault=detail)


def reason_words(state: str, reason: str) -> str:
    """Why a repository is not checked, in words; '' when it is."""
    if state == "checked":
        return ""
    return TEMPLATES[f"reason.{reason}" if state == "not_checked" else f"reason.{state}"]


def _not_checked(check: CheckView) -> str:
    reason = reason_words(check.state, check.reason)
    if check.checked_commit:
        return TEMPLATES["hit.not_checked_since"].format(c=_c(check.checked_commit), reason=reason)
    return TEMPLATES["hit.not_checked"].format(reason=reason)


def _clauses(
    marks: Sequence[ServedMark],
    checks: Sequence[CheckView],
    owner: TextOwner,
    mode: WriteMode,
    draft_clears: bool,
) -> list[str]:
    """The bracketed clauses of a note: a repository not checked, a code change the
    caller cannot read (whose parts are then left out), what changed, and each decision
    mark as its reader may know of it."""
    out: list[str] = []
    unchecked = [c for c in checks if c.state != "checked"]
    if unchecked:
        out.append(_not_checked(unchecked[0]))
    code = [m for m in marks if m.cause == "code"]
    if any(not m.change_readable for m in code):
        out.append(TEMPLATES["hit.unreadable"])
    parts = [(p, m) for m in code if m.change_readable for p in m.open_parts]
    parts += [(p, m) for m in marks if m.cause == "source" for p in m.open_parts]
    lead = _lead(parts, fix_clause(owner, mode, draft_clears=draft_clears))
    if lead:
        out.append(f" ({lead})")
    out += [
        _decision_clause(m, owner, mode, draft_clears)
        for m in marks
        if m.cause == "decision" and m.open_parts
    ]
    return out


def _label(marks: Sequence[ServedMark], checks: Sequence[CheckView]) -> str:
    """The section's code state as its note's label: `unknown` when a repository is not
    checked, else its worst open part's; '' when every part is back (it reads fresh)."""
    if any(c.state != "checked" for c in checks):
        return TEMPLATES["hit.label"].format(state="unknown")
    states = [p.state for m in marks if m.cause == "code" for p in m.open_parts]
    alarms = [s for s in states if s in _RANK and s != "returned"]
    return TEMPLATES["hit.label"].format(state=max(alarms, key=_RANK.__getitem__)) if alarms else ""


def hit_note(
    marks: Sequence[ServedMark],
    checks: Sequence[CheckView],
    *,
    owner: TextOwner,
    mode: WriteMode,
    draft_clears: bool,
    replaced_by: ServedReplacer | None = None,
) -> str:
    """A search hit's note, with its leading space: the document that replaces this one
    first, then the code state label, what changed, where to fix the text and what to
    check; '' when nothing applies. `marks` are the open marks that apply to the hit,
    already served to its reader; `checks` the repositories of its section's anchors and
    marks; `replaced_by` the live document that replaces it."""
    lead = f" ({replaced_line(replaced_by)})" if replaced_by is not None else ""
    clauses = _clauses(marks, checks, owner, mode, draft_clears)
    return lead + (_label(marks, checks) + "".join(clauses) if clauses else "")


def _bare(clause: str) -> str:
    return clause.removeprefix(" (").removesuffix(")")


def mark_note(
    mark: ServedMark,
    check: CheckView | None,
    *,
    owner: TextOwner,
    mode: WriteMode,
    draft_clears: bool,
) -> str:
    """One mark's note as `hit_note` words it, without the label and the brackets."""
    clauses = _clauses([mark], [check] if check else [], owner, mode, draft_clears)
    return "; ".join(_bare(c) for c in clauses)


def trust_class(mark: ServedMark) -> TrustClass:
    """How a list counts the mark: possibly stale when it ranks its section lower, else a
    body change its repository labels, else code moved, else back (every open part
    returned: counted nowhere). A decision mark is always possibly stale."""
    if mark.cause == "decision" or mark.demotes:
        return "possibly_stale"
    states = {p.state for p in mark.open_parts}
    if "changed" in states:
        return "code_changed_body"
    return "code_moved" if "moved" in states else "back"


def cannot_check_note(mark: ServedMark) -> str:
    """Who can check a mark whose change the caller cannot read, naming each repository
    as the caller may see it; '' when the caller reads it all. A decision mark whose
    decisions could not be read says to try again, never to ask a steward."""
    if mark.change_readable:
        return ""
    if mark.cause == "decision":
        parts = _decisions_of(mark)
        if any(not d.readable and not d.unread for d in parts):
            return TEMPLATES["cannot_check.decision"]
        return TEMPLATES["cannot_check.decision_unread"] if any(d.unread for d in parts) else ""
    if mark.cause == "source":
        return TEMPLATES["cannot_check.source"]
    unread = {p.repo_id for p in mark.parts if not p.change_readable}
    labels = [
        label for rid, label in zip(mark.repo_ids, mark.repo_labels, strict=True) if rid in unread
    ]
    return TEMPLATES["cannot_check.code"].format(repos=", ".join(labels or [UNREADABLE_REPOSITORY]))


_FIRST_CLAUSE = {
    "changed": TEMPLATES["hit.changed"].partition(":")[0],
    "missing": TEMPLATES["hit.missing"].partition(",")[0],
    "unresolved": TEMPLATES["hit.unresolved"].partition(",")[0],
}


def synth_stale_line(mark: ServedMark) -> str:
    """The line a synthesis window carries before a section with a demoting mark: the
    first clause of its note (its worst open code part's, as `_lead` orders them) and the
    commit that marked it; for a page built from other documents, its first changed
    source; for a document resting on decisions, the first change its reader can read,
    else that one changed."""
    if mark.cause == "decision":
        shown = _worded(_decisions_of(mark))
        if not shown:
            return TEMPLATES["synth_stale_decision"]
        return TEMPLATES["synth_stale_decision_lead"].format(what_changed=_decision_lead(shown[0]))
    if mark.cause == "source":
        changed = sorted(
            ((p, mark) for p in mark.open_parts if p.state in _SOURCE_LEAD), key=_source_order
        )
        what = source_clause(changed[0][0]) if changed else _fill("source.gone", more=0)
        return TEMPLATES["synth_stale_source"].format(what_changed=what)
    first = max(
        (p for p in mark.open_parts if p.state in _FIRST_CLAUSE),
        key=lambda p: _RANK[p.state],
        default=None,
    )
    clause = _FIRST_CLAUSE[first.state if first else "changed"]
    what_changed = clause.format(a=_anchor(first) if first else "")
    if not mark.latest_commit:  # a repository the caller cannot read
        return TEMPLATES["synth_stale_unread"].format(what_changed=what_changed)
    return TEMPLATES["synth_stale"].format(what_changed=what_changed, c=_c(mark.latest_commit))


def _read(item: Any, name: str) -> Any:
    return item.get(name) if isinstance(item, Mapping) else getattr(item, name, None)


def once_per_reply(hits: Iterable[Any]) -> str:
    """What a reply says once of the knowledge hits it serves (each a model or its dump):
    that a code state describes the repository as indexed, and that a mark a branch
    already fixes clears at the merge when a repository document's section is marked;
    '' when no hit names code."""
    served = list(hits)
    said: list[str] = []
    if any(str(_read(h, "code_state") or "") in _RANK for h in served):
        said.append(TEMPLATES["once.indexed"])
    if any(
        _read(_read(h, "text_owner") or {}, "kind") == "repository" and _read(h, "stale_anchors")
        for h in served
    ):
        said.append(BRANCH_FIX_ONCE)
    return " ".join(said)


# ---- Check state ----


def _lag(seconds: int) -> str:
    minutes = seconds // 60
    return f"{minutes} min" if minutes < 120 else f"{seconds // 3600} h"


def _state_line(check: CheckView) -> str:
    fields = {
        "repo": check.repo_label,
        "c": _c(check.checked_commit),
        "lag": _lag(check.lag_s),
        "error": check.error,
        "reason": reason_words(check.state, check.reason),
    }
    if check.state in ("not_checked", "backfilling"):
        return TEMPLATES[f"check.{check.state}"].format_map(fields)
    line = TEMPLATES[f"check.{check.state}" + ("" if check.readable else "_unread")].format_map(
        fields
    )
    level = check.state == "checked" and check.readable and check.lag_s == 0
    return line + _LEVEL if level else line


def check_line(check: CheckView) -> str:
    """A repository's check state in one line, the only wording of it: with its own
    Markdown off, that line alone when its trunk holds no anchor, else after the state."""
    if not check.documents_off:
        return _state_line(check)
    off = TEMPLATES["check.documents_off"].format(
        repo=check.repo_label, repo_arg=shlex.quote(check.repo_label)
    )
    return f"{_state_line(check)}; {off}" if check.anchored else off


def mine_none(namespaces: Sequence[str]) -> str:
    """Why a `mine` list lists nothing."""
    return TEMPLATES["mine_none"].format(namespaces=", ".join(namespaces))


# ---- Anchor warnings ----


def _warning_form(w: AnchorWarning) -> tuple[str, dict[str, str]]:
    declared, detail = w.declared, w.detail
    if w.code == "bad_syntax":
        if detail == "loom-repo":
            return "warning.bad_loom_repo", {"declared": declared}
        return "warning.bad_syntax", {"declared": declared, "detail": detail}
    if w.code == "limit_exceeded":
        return "warning.limit_exceeded", {"detail": detail}
    if w.code == "glob_matches_nothing":
        if detail == "repositories":
            return "warning.glob_matches_nothing_repos", {"declared": declared}
        if detail == "ambiguous_repositories":
            return "warning.glob_ambiguous_repositories", {"declared": declared}
        return "warning.glob_matches_nothing", {"declared": declared, "c": _c(detail)}
    if w.code == "repository_unknown":
        if declared:
            return "warning.repository_unknown", {"declared": declared}
        return "warning.repository_unknown_default", {}
    if w.code == "symbol_unresolved":
        if detail == "ambiguous_repositories":
            return "warning.symbol_ambiguous_repositories", {"declared": declared}
        reason, _, head = detail.partition("@")
        key = "warning.symbol_ambiguous" if reason == "ambiguous" else "warning.symbol_not_found"
        return key, {"declared": declared, "c": _c(head)}
    return "warning.no_repository_scope", {}


def warning_text(w: AnchorWarning, *, with_commit: bool = True) -> str:
    """What is wrong with one anchor (or the document's anchors), in one sentence;
    `with_commit` False leaves out the commit its detail names, for a caller who does not
    read every repository of the document's scope."""
    key, fields = _warning_form(w)
    if not with_commit and "c" in fields:
        fields["c"] = ""
    return _fill(key, **fields)


def warnings_note(warnings: Sequence[AnchorWarning]) -> str:
    """The sentence of a write stored with anchors it could not track: how many, and the
    first; '' for none."""
    if not warnings:
        return ""
    n = len(warnings)
    return _fill(
        "warnings_note",
        n=n,
        s="" if n == 1 else "s",
        is_are="is" if n == 1 else "are",
        first=warning_text(warnings[0]),
        more=n - 1,
    )


# ---- The file hook (memory.for_file's documents) ----


def anchor_phrase(kind: str, declared: str) -> str:
    """What a covering row's line says of its anchor: the symbol it describes (the
    declared name after `#`), the file, or the glob as declared."""
    if kind == "symbol":
        return TEMPLATES["hook.anchor_symbol"].format(name=declared.rpartition("#")[2])
    if kind == "file":
        return TEMPLATES["hook.anchor_file"]
    return TEMPLATES["hook.anchor_glob"].format(declared=declared)


@dataclass(frozen=True)
class HookLines:
    line: str  # hook.line
    short_line: str  # hook.short_line
    pointer: str  # where to read the section: the checkout, else a knowledge.outline call
    note: str  # hook.note when the section is marked, else ''


@dataclass(frozen=True)
class HookRow:
    """What a covering row's lines are built from."""

    location: str
    owner: TextOwner
    mode: WriteMode
    anchor_kind: str
    anchor_declared: str
    actor: str  # the writer of the section's revision
    namespace: str
    source_uri: str
    section_path: tuple[str, ...]
    served: tuple[ServedMark, ...]  # the open marks that apply to the section
    checks: tuple[CheckView, ...]


def _pointer(row: HookRow) -> str:
    if row.owner.kind == "repository":
        return TEMPLATES["hook.pointer_repository"].format(location=row.location)
    return TEMPLATES["hook.pointer"].format(
        ns=json_literal(row.namespace),
        uri=json_literal(row.source_uri),
        path=json_literal(list(row.section_path)),
    )


def hook_row_lines(row: HookRow) -> HookLines:
    """A covering row as the hook prints it. The line names the writer when an agent
    wrote the section, so agent-written text is never anonymous; the note is the hit
    note without its leading space (a covering row's reader reads its repository)."""
    by_agent = row.actor and marks_domain.actor_kind(row.actor) == "agent"
    note = hit_note(row.served, row.checks, owner=row.owner, mode=row.mode, draft_clears=False)
    return HookLines(
        line=_fill(
            "hook.line",
            location=row.location,
            anchor_phrase=anchor_phrase(row.anchor_kind, row.anchor_declared),
            author=actor_label(row.actor) if by_agent else "",
        ),
        short_line=short_line(row.location),
        pointer=_pointer(row),
        note=TEMPLATES["hook.note"].format(note=note.lstrip()) if note else "",
    )


def short_line(location: str) -> str:
    """A row's or a mark's line once the session's document budget is spent."""
    return TEMPLATES["hook.short_line"].format(location=location)


def hook_substituted(location: str) -> str:
    """The label above a text shown in place of nearer sections' that are marked."""
    return TEMPLATES["hook.substituted"].format(location=location)


def documents_header(path: str) -> str:
    return TEMPLATES["hook.documents_header"].format(path=path)


def marks_header(path: str) -> str:
    return TEMPLATES["hook.marks_header"].format(path=path)


def mark_line(location: str, note: str) -> str:
    return TEMPLATES["hook.mark_line"].format(location=location, note=note)


def edit_line(location: str, symbol: str, owner: TextOwner, mode: WriteMode) -> str:
    """The line before an edit of code a section describes: what the change asks of the
    section, by write mode."""
    head = TEMPLATES["edit.head"].format(location=location, symbol=symbol)
    return head + TEMPLATES[f"edit.{mode}"].format_map(_owner_fields(owner))


def edit_line_short(location: str, symbol: str) -> str:
    """The edit line once the session's document budget is spent."""
    return TEMPLATES["edit.short"].format(location=location, symbol=symbol)


@dataclass(frozen=True)
class CheckoutLines:
    """What the hook may say of a marked repository section once it compares the
    checkout's copy: the lines it chooses among and what it compares them by."""

    marking_commit: str  # the mark's latest commit: is it in the checkout?
    gone_names: tuple[str, ...]  # names whose citation keeps the mark open after the merge
    changes: str
    still_names: Mapping[str, str]  # gone name -> its line
    predates: str


def _gone(p: ServedPart) -> tuple[str, str] | None:
    """(the gone name, the edit that drops it) of an open code part whose name no longer
    resolves on trunk; None for one whose name still does."""
    if p.state in ("missing", "unresolved"):
        if p.channel == "automatic":
            name = p.was.name if p.was and p.was.name else p.declared
        else:
            name = p.declared.rpartition("#")[2] if p.kind == "symbol" else p.declared
        return name, _edit(p)
    was, place = p.was, p.place
    if p.state in ("moved", "changed") and was and place and was.name and place.name != was.name:
        return was.name, TEMPLATES["edit.renamed"].format(was=was.name, name=place.name)
    return None


def checkout_lines(location: str, mark: ServedMark, *, note: str) -> CheckoutLines:
    """The checkout lines of `mark` on the section at `location`; `note` is the mark's
    own note (`MarkOut.note`)."""
    gone: dict[str, str] = {}
    for p in mark.open_parts:
        found = _gone(p) if mark.cause == "code" else None
        if found is not None and found[0] not in gone:
            gone[found[0]] = found[1]
    return CheckoutLines(
        marking_commit=mark.latest_commit,
        gone_names=tuple(gone),
        changes=TEMPLATES["checkout.changes"].format(location=location),
        still_names={
            name: TEMPLATES["checkout.still_names"].format(location=location, name=name, edit=e)
            for name, e in gone.items()
        },
        predates=TEMPLATES["checkout.predates"].format(
            location=location, c=_c(mark.latest_commit), note=note
        ),
    )


def _call(path: str, repo: str) -> dict[str, str]:
    """A knowledge.covering call's values, JSON-quoted."""
    return {"path": json_literal(path), "repo": json_literal(repo)}


def overflow_line(n: int, path: str, repo: str, *, edit: bool) -> str:
    """The ready-to-run call for the `n` covering sections a part leaves out: the
    documents block's (`edit=False`) or an edit line's. `repo` is the display name."""
    key = ("overflow.edit_" if edit else "overflow.") + ("one" if n == 1 else "many")
    return TEMPLATES[key].format(n=n, **_call(path, repo))


def overflow_template(path: str, repo: str) -> str:
    """The edit line's overflow for more than one section, with the literal `{n}` the
    plugin fills."""
    return TEMPLATES["overflow.edit_many"].format(n="{n}", **_call(path, repo))


def marks_overflow_line(n: int, namespace: str, source_uri: str) -> str:
    """The ready-to-run call for the `n` marks of a document the marks part leaves out."""
    key = "overflow.marks_one" if n == 1 else "overflow.marks_many"
    return TEMPLATES[key].format(n=n, ns=json_literal(namespace), uri=json_literal(source_uri))


def _documents_fields(repo: str, *, also: str = "") -> dict[str, str]:
    """`repo` (a display name) as the documents sentences print it: as is, possessive
    (`widgets'`, `payments-svc's`), and quoted for a shell command; `also` words the
    effects as one more thing turning it on does."""
    poss = f"{repo}'" if repo.endswith("s") else f"{repo}'s"
    return {"repo": repo, "poss_repo": poss, "repo_arg": shlex.quote(repo), "also": also}


def documents_enable_effects(repo: str, *, collection: str = "", named: bool = True) -> str:
    """What turning on the repository's own Markdown files as documents does, for the
    person who decides: who reads them, the readers of `repo`, or of the `collection` the
    option writes them into, named only when `named`."""
    return _effects(_documents_fields(repo), collection, named=named)


def _effects(fields: dict[str, str], collection: str, *, named: bool) -> str:
    if not collection:
        return TEMPLATES["documents_enable_effects"].format_map(fields)
    readers = collection if named else TEMPLATES["documents_enable_effects.unnamed"]
    return TEMPLATES["documents_enable_effects.collection"].format_map(
        {**fields, "readers": readers}
    )


def documents_off_notice(
    repo: str, *, can_enable: bool, collection: str = "", named: bool = True
) -> str:
    """What a person is told once of a repository whose Markdown files are not
    documents: the same text for every client, with no instruction to an agent
    (`DOCUMENTS_OFF_AGENT` is served apart). `repo` is the display name; `collection` and
    `named` word who reads them as `documents_enable_effects` does."""
    fields = _documents_fields(repo, also="also ")
    effects = _effects(fields, collection, named=named)
    tail = "documents_off.can_enable" if can_enable else "documents_off.ask_admin"
    notice = TEMPLATES["documents_off_notice"].format(repo=repo, effects=effects)
    return notice + TEMPLATES[tail].format_map(fields)


DOCUMENTS_OFF_AGENT = TEMPLATES["documents_off.agent"]
