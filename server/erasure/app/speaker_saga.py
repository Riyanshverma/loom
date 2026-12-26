"""The speaker erasure's saga: one person's turns removed from the meetings and chats of
some namespaces, the titles that name them neutralized, older versions purged, the
decisions that quote them deleted, and an entry per namespace that keeps the person's
words out of every later discussion write (docs/architecture/speaker-erasure.md).

Steps, in order: `speaker.suppress` (entries first, closing the race with a sync),
`speaker.decisions` (quotes are matched on the person's turns at the head and in the
versions below it, so before the rewrite and the purge), `speaker.entities` (the person's
entity records in reach and the rows naming them, found by the scope's emails),
`speaker.rewrite`, `speaker.code_rows` (the code plane's rows by the person's code-host
logins, stripped of their text), `speaker.receipts` (the read receipts and ledger rows that
name the person by an identifier that is no Loom user id), `speaker.purge_versions`, then
`verify.residue`. The decisions, rewrite and purge steps cover each mirror the request
includes as well. Each step is idempotent per page. `speaker.suppress` first copies the
preview record under the erasure's id: each document the preview listed with every name it
matched, which the stored edits narrow. The decisions and rewrite steps record what they
are about to change in `loom.speaker_erasure_items` before the write, and the purge acts on
what they recorded; the receipts and entities steps record nothing and find their rows
again on each run. Every list is read page by page, so no count of the person's items stops
an erasure. A legal hold wins: a held document is listed, left, and erased by the release
runner registered at the end of this module. The entities step binds no hold: it plans from
the records it deletes last, so no release could find a held document's mention links of
the person again.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections import Counter, defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple

from server.auth import aliases, authz, machines
from server.auth.fail_closed import note_answered_unverified
from server.auth.jwt import AuthInfo
from server.auth.org_view import admits_org_wide, org_wide_view_read
from server.code.app import person_rows
from server.core import governance_journal, leases, pg
from server.core.background import bounded_gather
from server.core.ch import decision_reads, get_client
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.naming import RESERVED_REFUSED, is_reserved_name
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import hold_waits, speaker_entries, speaker_outside
from server.erasure.app.speaker_authz import across_namespaces
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.added_rows import ADDED_PART
from server.erasure.domain.keep_out import KEEP_OUT_UIDS_MIGRATION
from server.erasure.domain.person_hash import (
    hash_prefix,
    label_hashes,
    person_hash,
    text_names_person,
)
from server.erasure.domain.scope_sentences import requester_view
from server.erasure.domain.scopes import (
    MAX_IDENTIFIERS,
    PERSON_DECISION_MIGRATION,
    DecisionReach,
    IdentifiedHashes,
    SpeakerScope,
    hash_speaker_scope,
    in_reach,
    parse_speaker_scope,
    speaker_summary_of,
)
from server.erasure.domain.speaker_match import (
    DocMatch,
    HashedPerson,
    SuppressionEntry,
    match_turn_map,
)
from server.erasure.domain.step_claims import StepClaimBusy, step_holder
from server.erasure.store import hold_waits as waits_store
from server.erasure.store import (
    pg_ledger,
    speaker_code_rows,
    speaker_items,
    steps_ledgers,
    steps_memory,
)
from server.erasure.store import speaker_suppressions as entries_store
from server.erasure.store import steps_graph as graph_steps
from server.erasure.store.rows import RequestRow
from server.erasure.store.speaker_items import (
    DECISION_FOUND,
    DECISION_KEPT,
    DECISION_QUOTE,
    After,
    Item,
    decision_item,
    found_item,
    found_items,
    kept_of,
    kept_value,
    key_of,
    key_text,
    loads,
    outside_item,
    quote_key,
)
from server.insights.domain.audit_chain import RECEIPT_TABLES
from server.knowledge.app import (
    document_state,
    legal_holds,
    mirrors,
    removal_requests,
    source_claims,
    source_rules,
    speaker_documents,
    suppression,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.app.speaker_documents import (
    LoadedDoc,
    OwedHeadsTooMany,
    Rewritten,
    SpeakerHeadsUnpublished,
)
from server.knowledge.domain import speaker_text
from server.knowledge.domain.discussion import (
    DiscussionItem,
    ItemMeta,
    Turn,
    normalize_name,
    turn_mapped_doc,
)
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import TURN_LEASE_TTL_S
from server.memory.app import speaker_decisions
from server.memory.domain.decision_verdicts import Judged, Kept
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import MemoryKey, pr_citation
from server.observability import audit, degradations
from server.operations.base import Role
from server.settings import KEEP_OUT_MAX_SETTING, settings
from server.workers import pass_context

log = logging.getLogger(__name__)

PAGE = 20  # not a setting: documents held in memory at once
REWRITE_CONCURRENCY = 4  # not a setting: rewrites of one page at once
ITEM_PAGE = 1_000  # not a setting: recorded items one read holds
MATCH_PAGE = 1_000  # not a setting: matches past the preview one read lists
DECISION_BATCH = 1_000  # not a setting: recorded decision keys one purge takes
MAX_REMOVED_KEYS = 2_000  # not a setting: removed-turn hashes one document item keeps
PENDING_SCAN = 2_000  # not a setting: unmapped heads a name-only count reads per namespace
NAME_ONLY_SCAN = 5_000  # not a setting: name-only documents a count reads per namespace
TURN_WAIT_POLL_S = 0.5  # not a setting: the wait between two reads of the running turns
# Bounds an upload's publish that read the entries before they existed: it writes within
# its source claim.
SETTLE_S = 2 * source_claims.SOURCE_CLAIM_S
CLAIM_TTL_S = 60.0  # not a setting: the takeover wait of a claim renewed every 10 s
CLAIM_WAIT_S = 10.0  # not a setting: the wait for another run's claim before leaving it the row
HEARTBEAT_S = 120.0  # not a setting: two beats fit in recovery's 300 s stale threshold
# The budget of a run with no write deadline.
SPEAKER_RUN_S = 600.0  # not a setting: recovery's MAX_PASS_SECONDS is sized to fit it
SPEAKER_STEP_NAMES = (
    "speaker.suppress",
    "speaker.decisions",
    "speaker.derived",
    "speaker.added",
    "speaker.entities",
    "speaker.rewrite",
    "speaker.code_rows",
    "speaker.receipts",
    "speaker.purge_versions",
)
# The steps with Postgres writes, each marked in the Postgres ledger once they commit.
SPEAKER_PG_STEPS = frozenset(
    {
        "speaker.decisions",
        "speaker.derived",
        "speaker.added",
        "speaker.rewrite",
        "speaker.purge_versions",
    }
)
_SLACK_ITEMS = ("slack_thread", "slack_channel_day")
# The run's detail key of the namespaces `speaker.suppress` wrote a limited entry in.
_LIMITED = "limited_namespaces"
_TRAILING_UTC = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC$")
_RECORD_GONE = (
    "This preview can no longer be confirmed: it is more than 89 days old, Loom no longer "
    "holds it, or an earlier release made it. Preview again; your choices are kept."
)
_CONFIRMED_IN_UPGRADE = "This erasure was confirmed during an upgrade. Preview again and confirm."
_NO_PREVIEW_ID = (
    "This request carries no preview_id: the client that built it is older than this "
    "server. Reload the dashboard, or upgrade the Loom CLI or SDK, then preview again."
)
_COUNT_KEYS = (
    "documents_rewritten",
    "turns_removed",
    "titles_rewritten",
    "titles_kept",
    "decisions_purged",
    "decisions_outside_scope",
    "decisions_person_removed",
    "found_after_preview",
    "name_only_not_erased",
    "deleted_documents_purged",
    "already_removed",
    "copies_purged",
    "code_rows_stripped",
    *sm.DERIVED_COUNT_KEYS,
)
# A saga count of the decisions stored in a mirror the request includes that the erasure
# purged or kept with the person removed: this prefix and the mirror's code. They are
# counted on the mirror's line alone (`speaker_derived.line_counts`).
DECISION_LINE: Final = "mirror_decisions:"


def turn_wait_max_s() -> float:
    """How long a step waits for sync turns that read the entries before they existed:
    the longest a sync pass runs, plus a lapsed lease's TTL. Read per call."""
    return float(settings.knowledge_source_sync_max_pass_seconds) + TURN_LEASE_TTL_S


class SpeakerRunBusy(StepClaimBusy):
    """Another run of this speaker saga holds its claim."""


def _record_lost(namespace: str) -> str:
    """Why a saga stopped before erasing: the preview it confirmed is gone."""
    return (
        f"Loom no longer holds the preview this erasure confirmed for {quoted_name(namespace)}"
        " (a preview is kept 90 days); preview again and request a new erasure."
    )


def _full_text(namespace: str, cap: int) -> str:
    """Why a namespace takes no more keep-out entry, and the two ways to make room."""
    return (
        f"{quoted_name(namespace)} already keeps the words of {cap:,} erased people out of "
        f"later syncs ({KEEP_OUT_MAX_SETTING}); remove entries no longer needed, or have a "
        f"platform admin raise {KEEP_OUT_MAX_SETTING}, then erase again."
    )


async def refuse_full_namespaces(org: str, namespaces: Iterable[str]) -> None:
    """409 `suppressions_full` for the first of `namespaces` that keeps
    `erasure_keep_out_max_entries` people out already: a confirmation that would write it
    one more entry is refused before anything is erased."""
    cap = settings.erasure_keep_out_max_entries
    for ns in namespaces:
        if await speaker_entries.active_count(org, ns) >= cap:
            raise PreconditionFailedError(
                _full_text(ns, cap),
                reason="suppressions_full",
                namespace=ns,
                setting=KEEP_OUT_MAX_SETTING,
            )


class SuppressionsFull(Exception):
    def __init__(self, namespace: str, cap: int) -> None:
        super().__init__(_full_text(namespace, cap))


class SpeakerPurgeIncomplete(Exception):
    """A purge left documents for a later try (the purge back-pressure)."""


class SpeakerDeliveriesOwed(Exception):
    """More documents of a namespace wait for delivery to ClickHouse than one read lists."""


# ============================================================
# The run
# ============================================================


def _fresh_detail() -> dict[str, Any]:
    return {"v": 1, "counts": dict.fromkeys(_COUNT_KEYS, 0)}


def _iso_now() -> str:
    return datetime.now(UTC).replace(tzinfo=None).isoformat(timespec="milliseconds")


def _parse_iso(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


async def _no_save() -> None:
    return None


@dataclass
class SpeakerRun:
    org: str
    erasure_id: str
    scope: SpeakerScope  # stored form
    person: HashedPerson
    detail: dict[str, Any]
    requested_at: datetime
    actor: str
    reference: str
    replay: bool = False
    # Started by `replay_steps` after a restore, `discover` replay included: its erasure
    # completed, so a stored scope without `person_keys` is no refusal (`step_decisions`).
    restored: bool = False
    save: Callable[[], Awaitable[None]] = _no_save
    on_progress: Callable[[], None] = lambda: None
    # The scope's namespaces, then each mirror the request includes: what the rewrite, the
    # purge and the census cover. A mirror holds no selection: every strong match in it is
    # erased. Of a mirror's record the saga holds only the runs of the person's words in
    # the copies the preview matched, which a row built from one is judged on (`Runs`).
    namespaces: tuple[str, ...] = field(default=())
    # The person's code-host logins, lower-cased, as the code rows of `code_namespaces`
    # write them: read once a run from the stored upstream-id hashes (`logins`).
    code_logins: tuple[str, ...] | None = None
    # The keys a decision's owner and decision maker are matched by, drawn once a run
    # (`person_keys`).
    _person_keys: frozenset[str] | None = field(default=None, repr=False)
    # Each address's `aliases.held_by_loom_principal` answer, read once per run: the step
    # and the census share it. Kept in memory only, as the scope stores hashes.
    principals: dict[str, bool] = field(default_factory=dict)
    # The selection of the namespace a step works in and the labels the preview showed
    # there, read once a namespace (`selection`, `shown`).
    chosen: tuple[str, dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]] | None = field(
        default=None, repr=False
    )

    @property
    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = self.detail.setdefault("counts", dict.fromkeys(_COUNT_KEYS, 0))
        return counts

    async def record(self, rows: Sequence[Item]) -> None:
        """Write `rows` ahead of the writes they guard, in both stores."""
        if not rows:
            return
        await speaker_items.insert_items(self.org, self.erasure_id, self.requested_at, rows)
        self.on_progress()

    async def recorded(
        self, kind: str, namespace: str | None, *, limit: int = 0
    ) -> AsyncIterator[list[Item]]:
        """The items of `kind` this saga recorded in `namespace` (None: every one), page
        by page in (namespace, key) order, `limit` (ITEM_PAGE when 0) a page."""
        limit = limit or ITEM_PAGE
        after: After = None
        while True:
            rows = await speaker_items.page(
                self.org,
                self.erasure_id,
                kind,
                namespace,
                after,
                limit,
                requested_at=self.requested_at,
            )
            if rows:
                yield rows
            if len(rows) < limit:
                return
            after = (rows[-1][1], rows[-1][2])

    async def values(self, kind: str, namespace: str, keys: Sequence[str]) -> dict[str, str]:
        """address -> value of the items of `kind` recorded for `keys` in `namespace`."""
        return await speaker_items.values(self.org, self.erasure_id, kind, namespace, keys)

    def mirror(self, ns: str) -> bool:
        """Whether `ns` is a mirror the request includes rather than a scope namespace."""
        return ns not in self.scope.namespaces

    def code_namespaces(self) -> list[str]:
        """The scope's namespaces whose change history names its authors by code-host
        login (`person_rows.login_repositories`), the only ones a preview lists code rows
        of: an author of the same name in another history is another forge's account."""
        by_login = person_rows.login_repositories(self.org)
        return [ns for ns in self.scope.namespaces if ns in by_login]

    async def logins(self) -> tuple[str, ...]:
        """The person's code-host logins (`code_logins`), found from the rows of
        `code_namespaces` that name them: a stored scope keeps only their hashes."""
        if self.code_logins is None:
            prefix = f"{hash_prefix(self.org, 'uid')}{sm.CODE_HOST_KIND}:"
            self.code_logins = tuple(
                await speaker_code_rows.logins_of(
                    self.org, self.code_namespaces(), self.person.uids, prefix=prefix
                )
            )
        return self.code_logins

    async def person_keys(self) -> frozenset[str]:
        """The keys a decision's owner and decision maker are matched by (`_person_keys`):
        the entity person keys of the stored scope's emails (`scope_entity_keys`), and the
        person keys of the records the upstream ids name, as the preview recorded them
        (none in a scope a build before PERSON_DECISION_MIGRATION stored).
        EntityKeyUnavailable while the entity hash key cannot be loaded: the step fails,
        and the saga runs it again."""
        if self._person_keys is None:
            from server.erasure.app.saga_steps import scope_entity_keys  # it imports this module

            emails = await scope_entity_keys(self.scope.emails) if self.scope.emails else ()
            self._person_keys = frozenset((*emails, *(self.scope.person_keys or ())))
        return self._person_keys

    async def selection(self, ns: str) -> Mapping[str, tuple[str, ...]]:
        """address -> the labels (name hashes) the erasure removes in each document of `ns`
        the preview listed: every name it matched, unless the stored narrowing names the
        document, and then those of its names the preview matched there (() leaves it
        out), so a narrowing never adds a label. A document absent was found past the
        preview. A namespace lists a bounded number of documents; read once a namespace in
        turn."""
        return (await self._chosen(ns))[1]

    async def shown(self, ns: str) -> Mapping[str, tuple[str, ...]]:
        """address -> the labels (name hashes) the preview matched in each document of `ns`
        it listed, before the narrowing."""
        return (await self._chosen(ns))[2]

    async def _chosen(
        self, ns: str
    ) -> tuple[str, dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
        if self.chosen is None or self.chosen[0] != ns:
            shown: dict[str, tuple[str, ...]] = {}
            # A decision read: the run keeps the answer for whichever step reads it first, until one
            # reads another namespace, and each rewrite, judgement, purge or census decides by it.
            with decision_reads():
                async for rows in self.recorded(speaker_items.PREVIEW_DOC, ns):
                    for _kind, _ns, uri, value in rows:
                        shown[uri] = tuple(json.loads(value or "{}").get("matched") or ())
            self.chosen = (ns, narrowed(shown, self.scope.selection.get(ns, {})), shown)
        return self.chosen


def narrowed(
    shown: Mapping[str, tuple[str, ...]], narrowing: Mapping[str, tuple[str, ...]]
) -> dict[str, tuple[str, ...]]:
    """address -> the labels the erasure removes, of the documents the preview listed
    (`shown`: the labels it matched in each) and those the stored narrowing names: every
    label matched, unless the narrowing names the document, and then those of its labels
    the preview matched there (() leaves it out), so a narrowing never adds a label."""
    chosen = dict(shown)
    for uri, labels in narrowing.items():
        offered = frozenset(shown.get(uri, ()))
        chosen[uri] = tuple(h for h in labels if h in offered) if uri in shown else labels
    return chosen


async def start_run(
    org: str,
    erasure_id: str,
    scope_value: str,
    row: Mapping[str, Any],
    *,
    replay: bool = False,
    restored: bool = False,
    on_progress: Callable[[], None] = lambda: None,
) -> SpeakerRun:
    """The run of a stored speaker scope: its person and its detail from the ledger row;
    the items both stores hold are read page by page as the steps need them."""
    scope = parse_speaker_scope(scope_value)
    try:
        detail = json.loads(str(row.get("detail") or "")) if row.get("detail") else {}
    except json.JSONDecodeError:
        detail = {}
    if not isinstance(detail, dict) or not detail:
        detail = _fresh_detail()
    requested_at = row["requested_at"]
    from server.erasure.app import saga  # it imports this module

    return SpeakerRun(
        org=org,
        erasure_id=erasure_id,
        scope=scope,
        person=HashedPerson.of_scope(org, scope),
        detail=detail,
        requested_at=requested_at,
        actor=saga.audit_actor(row),
        reference=str(row.get("reference") or ""),
        replay=replay,
        restored=restored,
        on_progress=on_progress,
        namespaces=(*scope.namespaces, *scope.included_mirrors),
    )


@asynccontextmanager
async def saga_claim(org: str, erasure_id: str) -> AsyncIterator[None]:
    """One run of the saga at a time, from before its items are read through its census:
    another run's claim raises SpeakerRunBusy inside the step error, which leaves the row
    to that run."""
    from server.erasure.app.saga_steps import ErasureStepError

    name = f"erasure_speaker/{org}/{erasure_id}"
    holder = step_holder(erasure_id, leases.default_holder())
    try:
        async with leases.cluster_lease(
            name, ttl_s=CLAIM_TTL_S, wait_s=CLAIM_WAIT_S, holder=holder
        ):
            yield
    except leases.LeaseBusy as e:
        busy = SpeakerRunBusy(
            "another run of this speaker erasure is working", holder=e.holder, saga=erasure_id
        )
        raise ErasureStepError("speaker.claim", busy) from e
    except leases.LeaseUnavailable as e:
        raise ErasureStepError("speaker.claim", e) from e


@asynccontextmanager
async def beating(save: Callable[[], Awaitable[None]]) -> AsyncIterator[None]:
    """A checkpoint at once and every HEARTBEAT_S while the block runs, so a step that
    outlives the stale threshold is not taken for a dead run."""

    async def beat() -> None:
        while True:
            try:
                await save()
            except Exception as e:  # noqa: BLE001 — a missed beat leaves the row to the claim
                log.warning("speaker erasure: heartbeat not written: %s", type(e).__name__)
            await asyncio.sleep(HEARTBEAT_S)

    task = asyncio.create_task(beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ============================================================
# Preparation (erasure.request)
# ============================================================


def _needs_admin(ns: str) -> AuthInsufficientError:
    return AuthInsufficientError(f"Previewing an erasure needs admin on {quoted_name(ns)}.")


async def authorize(input: ErasureRequestInput, auth: AuthInfo | None) -> DecisionReach:
    """Who may erase this scope: admin on its one namespace, or an org admin for several;
    an org admin admitted by the org-wide view alone never names a restricted namespace
    hidden from it or a collection it may not read. A refusal by a view a failed read cut
    is marked the server's (`org_view.org_wide_view_read`). The reach of the decisions the
    saga purges: the org for an org-wide admin, else the scope's namespaces."""
    scope = parse_speaker_scope(input.scope_value)
    org, named = input.org, sorted(scope.namespaces)
    if any(is_reserved_name(ns) for ns in named):
        raise AuthInsufficientError(f"{RESERVED_REFUSED}: no speaker erasure names one")
    if auth is None:
        return "org"
    view_needed = False
    if len(named) > 1:
        if not authz.org_wide_admin(auth, org):
            raise AuthInsufficientError(across_namespaces(org))
        view_needed = True
    elif not await authz.row_in_scope(org, named[0], Role.ADMIN):
        if not authz.org_wide_admin(auth, org):
            raise _needs_admin(named[0])
        view_needed = True
    if view_needed:
        view, cut = await org_wide_view_read(auth, org, erasing=True)
        for ns in named:
            if view is None or not admits_org_wide(ns, view):
                if cut:
                    note_answered_unverified()
                raise _needs_admin(ns)
    return "org" if authz.org_wide_admin(auth, org) else "scope"


def registered_detail(auth: AuthInfo | None, reach: DecisionReach) -> str:
    """The ledger row's first detail: fresh counts, and the kind of view the requester
    confirms from, which the receipt's scope sentence follows whoever reads it
    (`scope_sentences.requester_view`). A detail key an older build keeps as it reads it,
    where a key of the stored scope would make it unreadable there."""
    view = requester_view(
        reach, "platform_admin" if auth is None or authz.is_platform_admin(auth) else "org_admin"
    )
    return json.dumps({**_fresh_detail(), "view": view}, sort_keys=True, separators=(",", ":"))


def _ledger_person(org: str, scope: SpeakerScope, found: IdentifiedHashes) -> HashedPerson:
    """The person a request names, hashed as the ledger stores them: the request's ids and
    `found`, the hashes of the upstream ids its preview found by the person's stored
    identity (`speaker_items.read_identified`)."""
    person = HashedPerson.of_request(org, scope)
    return replace(
        person, slack_ids=person.slack_ids | found.slack_ids, uids=person.uids | found.uids
    )


def _stored_requester(requester: str, person: HashedPerson) -> str:
    """The requester as stored: one of the person's own emails or Slack member ids (one
    the preview found by their stored identity included) as its hash."""
    for kind, hashes in (("email", person.emails), ("slack_id", person.slack_ids)):
        try:
            mine = person_hash(person.org, kind, requester)  # type: ignore[arg-type]
        except ValueError:
            continue
        if mine in hashes:
            return f"person:{mine}"
    return requester


async def prepare(
    input: ErasureRequestInput,
    *,
    decisions_reach: DecisionReach,
    report: tuple[str, str] = ("", ""),
) -> ErasureRequestInput:
    """The request with its scope checked against the preview record and stored hashed:
    it must name the record (else `preview_stale`: a client older than the server built
    it) and no namespace may already keep `erasure_keep_out_max_entries` people out,
    both checked before anything is read. The upstream ids the preview found by the
    person's stored identity, which a record young enough to confirm holds as hashes,
    then join the request's of their kind (chat member ids or other upstream ids), and
    each kind must hold at most MAX_IDENTIFIERS (else VALIDATION_FAILED), checked before
    any namespace's record is read: each selected document is judged, and the scope
    stored, with them whatever the request names. The record must hold the scope's
    namespaces and the person keys row (`_recorded_person_keys`; else `preview_stale`:
    an earlier build's preview, or one past its 89 days, which adds no id, refused before
    any rollout wait), the preview's hash must be the record's with this narrowing
    applied and each mirror it names a live mirror of a scope namespace (else
    `preview_mismatch`), and no passage of the person the preview showed in a selected
    document may have changed (`_narrowed`). Each namespace's record is read once, and
    its selected documents loaded, before those checks answer in that order. Last, every
    request waits for every replica to run PERSON_DECISION_MIGRATION: a build before it
    judges a decision by its active record alone and parses no scope stored with
    `person_keys`. It implies UNNAMED_LABEL_MIGRATION, before which a build selects no
    turn or entry by `sm.UNNAMED`, and SCOPE_VERSIONS_MIGRATION, before which a build
    judges a decision against the head alone, not the version below it the decision was
    mined from, reads the scope's namespaces past the listed documents by their heads
    alone, and parses no scope stored with `scope_versions`. That implies
    MIRROR_VERSIONS_MIGRATION and PERSON_SOURCES_MIGRATION, whose builds read a mirror
    by every version, the upstream ids and the mirror lines, and accept a passage its
    source removed since the preview, SPEAKER_ERASURE_MIGRATION, before which a build
    reads no speaker scope, and the read receipts' MIGRATION_V2, before which a build
    resumes the saga without `speaker.receipts`. The record's added rows are
    checked with the namespaces' records (`speaker_added.plan`): a kept one waits for the
    rollout of their step, and one in a namespace the preview did not search needs this
    caller's own reach there, before the stale check, which also refuses, unnamed, a kept
    one this caller is not shown. A requester who is the person, by
    an id the request names or one the record adds, is stored as `person:<hash>`;
    `input` keeps the added ids for its audit row. `report`: the (namespace, report id)
    of the removal request the erasure answers, kept in the stored scope with the person
    keys the record holds."""
    scope = parse_speaker_scope(input.scope_value)
    if scope.hashed:
        raise ValidationError("send the scope erasure.speaker_preview took, not a stored one")
    if not scope.preview_id:
        raise _stale_without_record(_NO_PREVIEW_ID, scope)
    org = input.org
    await refuse_full_namespaces(org, scope.namespaces)
    found = await speaker_items.read_identified(
        org, scope.preview_id, scope.namespaces, limit=MAX_IDENTIFIERS + 1
    )
    person = _ledger_person(org, scope, found)
    for what, ids in (("Slack member ids", person.slack_ids), ("upstream ids", person.uids)):
        if len(ids) > MAX_IDENTIFIERS:
            raise ValidationError(
                f"The {what} sent and those the preview found from the person's email are "
                f"more than {MAX_IDENTIFIERS}, the most one erasure takes; send fewer, or "
                "build the request from the preview answer"
            )
    parts: dict[str, str] = {}
    narrowed: dict[str, dict[str, tuple[str, ...]]] = {}
    stale: list[dict[str, str]] = []
    for ns in scope.namespaces:
        record = await speaker_items.read_preview(org, scope.preview_id, ns)
        if record is None:
            continue
        choices = _choices(org, scope, ns, record)
        parts[ns] = sm.preview_namespace_sha256(
            {uri: names for uri, (names, _turns) in choices.items()},
            {uri: turns for uri, (names, turns) in choices.items() if names},
        )
        narrowed[ns], changed = await _narrowed(org, scope.preview_id, ns, person, record, choices)
        stale += [{"namespace": ns, "source_uri": u} for u in changed]
    if not parts:
        raise _stale_without_record(_RECORD_GONE, scope)
    person_keys = await _recorded_person_keys(org, scope.preview_id)
    if person_keys is None:
        raise _stale_without_record(_RECORD_GONE, scope)
    from server.erasure.app import speaker_added  # it imports this module

    added = await speaker_added.plan(org, scope)
    await speaker_added.require_rollout(added.kept, scope.added_left_out)
    hashed = {**parts, ADDED_PART: added.part} if added.part else parts
    if len(parts) < len(scope.namespaces) or sm.preview_sha256(hashed) != input.preview_sha256:
        raise ValidationError(
            "preview_sha256 is not the hash of this preview's record with this selection; "
            "build the request from the preview answer, or preview again",
            reason="preview_mismatch",
        )
    await _check_mirrors(org, scope)
    await speaker_added.check_reach(org, added.namespaces, decisions_reach)
    if stale or added.stale or added.withheld:
        raise PreconditionFailedError(
            "This person's words in a selected document or an added row changed since the "
            "preview, or the preview holds an added row you may not read. Preview again; "
            "your choices are kept.",
            reason="preview_stale",
            documents=stale,
            added_rows=added.stale,
        )
    await refuse_full_namespaces(org, sorted(added.entries))
    await machines.require_fleet(get_client(), PERSON_DECISION_MIGRATION)
    input._identified = found  # the audit row names them too (request_audit_subject)
    return input.model_copy(
        update={
            "scope_value": hash_speaker_scope(
                org,
                scope,
                preview_sha256=input.preview_sha256,
                narrowed=narrowed,
                decisions_reach=decisions_reach,
                report=report,
                identified=found,
                added_namespaces=sorted(added.namespaces),
                added_sha256=added.kept_sha256,
                person_keys=person_keys,
            ),
            "requester": _stored_requester(input.requester, person),
            "preview_sha256": "",
        }
    )


async def _recorded_person_keys(org: str, preview_id: str) -> list[str] | None:
    """The person keys of the records the person's upstream ids name, as the record holds
    them in its one namespace-less row; None for a record without the row, which an
    earlier build wrote and whose keys no later read can supply."""
    rows = await speaker_items.preview_page(
        org, preview_id, speaker_items.PREVIEW_PERSON_KEYS, "", None, 1
    )
    keys = json.loads(rows[0][3] or "{}").get("keys") if rows else None
    return sorted({str(k) for k in keys}) if isinstance(keys, list) else None


def _stale_without_record(message: str, scope: SpeakerScope) -> PreconditionFailedError:
    """`preview_stale` with no record to judge the request by, naming the edits that keep
    a name: the client shows them again once the person is previewed again."""
    return PreconditionFailedError(
        message,
        reason="preview_stale",
        documents=[
            {"namespace": ns, "source_uri": uri}
            for ns, docs in scope.selection.items()
            for uri, labels in docs.items()
            if labels
        ],
    )


def _choices(
    org: str, scope: SpeakerScope, ns: str, record: Mapping[str, Mapping[str, Any]]
) -> dict[str, tuple[list[str], list[str]]]:
    """address -> (the name hashes the erasure removes, the turn hashes the preview showed)
    of each document the preview listed in `ns`: every name matched, or those of the
    narrowing that matched where it names the document. ValidationError for a narrowing
    of a document the preview did not list."""
    edits = scope.selection.get(ns, {})
    if set(edits) - set(record):
        raise ValidationError(
            "the selection names a document the preview did not list; build the request "
            "from the preview answer",
            reason="preview_mismatch",
        )
    out: dict[str, tuple[list[str], list[str]]] = {}
    for uri, value in record.items():
        matched = list(value.get("matched") or ())
        if uri in edits:
            matched = sorted(set(label_hashes(org, edits[uri])).intersection(matched))
        out[uri] = (matched, [str(t["hash"]) for t in value.get("turns") or ()])
    return out


async def _check_mirrors(org: str, scope: SpeakerScope) -> None:
    """ValidationError `preview_mismatch` unless each mirror the request names is the live
    mirror of one of the scope's namespaces, as the preview's mirror lines name them."""
    if not scope.mirrors:
        return
    live = set((await mirrors.live_mirrors(org, scope.namespaces)).values())
    if set(scope.mirrors) - live:
        raise ValidationError(
            "mirrors names a mirror no namespace of this preview has; build the request "
            "from the preview answer, or preview again",
            reason="preview_mismatch",
        )


async def _narrowed(
    org: str,
    preview_id: str,
    ns: str,
    person: HashedPerson,
    record: Mapping[str, Mapping[str, Any]],
    choices: Mapping[str, tuple[list[str], list[str]]],
) -> tuple[dict[str, tuple[str, ...]], list[str]]:
    """(the documents of `ns` the erasure narrows: left out, or with a name of the
    person's left; the selected ones a passage of the person the preview showed is stale
    in), from the namespace's preview `record` and the `choices` made of it. A passage
    still in its document is kept; one gone from it is judged by `speaker_match.on_head`
    against the document's head (live, else deleted): stale when the person's turn there
    holds other words or its words moved into another author's turn. A passage the source
    removed refuses nothing, whether a copy still holds it (the saga purges the copies) or
    none does, so the confirmation reads no copy."""
    out: dict[str, tuple[str, ...]] = {uri: () for uri, (names, _t) in choices.items() if not names}
    stale: list[str] = []
    for page in pages(sorted(uri for uri, (names, _t) in choices.items() if names)):
        loaded = await speaker_documents.load_current(org, ns, page)
        missing = [u for u in page if u not in loaded]
        loaded.update(await speaker_documents.load_deleted(org, ns, missing))
        absent: dict[str, sm.ItemNow | None] = {}
        for uri in page:
            names, want = choices[uri]
            d = loaded.get(uri)
            if d is None:
                if want:
                    absent[uri] = None
                continue
            m_sel = match_turn_map(person, d.turn_map, d.text, selected=frozenset(names))
            m_all = match_turn_map(person, d.turn_map, d.text, selected=None)
            if not set(want) <= set(m_sel.turn_hashes):
                absent[uri] = sm.item_now(org, d.turn_map, d.text, m_all)
            if (m_sel.turn_ids, m_sel.participants) != (m_all.turn_ids, m_all.participants):
                out[uri] = tuple(names)
        if absent:
            stale += await _stale_passages(org, preview_id, ns, absent, record)
    return out, stale


async def _stale_passages(
    org: str,
    preview_id: str,
    ns: str,
    absent: Mapping[str, sm.ItemNow | None],
    record: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """The documents of `absent` (address -> its head's `ItemNow`, None for no head) that
    hold a stale passage, judged from their turns in the preview `record` and their runs
    against the head alone: the saga reads the copies below it (`_record_gone`)."""
    uris = sorted(absent)
    runs = await speaker_items.preview_values(org, preview_id, speaker_items.PREVIEW_RUNS, ns, uris)
    stale: list[str] = []
    for uri in uris:
        passages = sm.passages_of(record[uri], json.loads(runs.get(uri) or "{}"))
        if any(sm.on_head(p, absent[uri]) in sm.STALE for p in passages):
            stale.append(uri)
    return stale


def request_audit_subject(input: ErasureRequestInput, response: Any) -> dict[str, Any]:
    """What `erasure.request`'s audit row records: for a speaker scope its summary and the
    person's hashes, never a clear identifier; for another its subject and reference."""
    if input.scope_type != "speaker":
        return {**audit.input_subject(input), "reference": input.reference}
    try:
        scope = parse_speaker_scope(input.scope_value)
    except ValueError:
        return {"scope_type": "speaker", "scope": "{}", "reference": input.reference}
    # The person as the ledger's stored scope holds them, so the counts and hashes are its
    # own: each kind's distinct hashes ("Ana@acme.com" and "ana@acme.com" are one email),
    # the ids `prepare` added from the preview record among them.
    person = _ledger_person(input.org, scope, input._identified)
    counts = len(person.emails), len(person.slack_ids), len(person.names), len(person.uids)
    return {
        "scope_type": "speaker",
        "scope": speaker_summary_of(scope.namespaces, *counts),
        "person_sha256": sorted(person.emails | person.slack_ids | person.uids),
        "reference": input.reference,
        "requester": _stored_requester(input.requester, person),
        "preview_sha256": input.preview_sha256,
    }


# ============================================================
# speaker.suppress
# ============================================================


def _identifier_counts(scope: SpeakerScope) -> dict[str, int]:
    return {
        "emails": len(scope.emails),
        "slack_user_ids": len(scope.slack_user_ids),
        "speaker_names": len(scope.speaker_names),
    }


def _titles_of(scope: SpeakerScope, ns: str, choice: str) -> set[str]:
    return {address_sha256(u) for u, c in scope.titles.get(ns, {}).items() if c == choice}


async def _copy_preview(run: SpeakerRun) -> None:
    """The preview record's rows under the erasure's id: the ledger row covers them under
    either authority, and every step reads them as the saga's own. Read a page at a time
    (run hashes RUNS_PAGE rows a read) and written through one `ItemBatch` across
    namespaces, so no read or insert grows with the person's words and small namespaces
    share inserts. Written again by a resume (the rows are keyed). A namespace's record is
    copied only while it is younger than PREVIEW_COPYABLE, so no merge has removed part of
    it; its marker is added last and lands in the insert of its other rows or a later one,
    so a saga that holds the marker holds the namespace's whole record. Before the first
    marker it copies, of each mirror the request includes, the run rows of the person's
    copies there, never their `preview_doc` rows, so a mirror keeps no selection. Copies
    nothing for a scope an earlier build stored, whose selection names every document it
    erases. PreconditionFailedError when neither a record young enough nor the saga's copy
    holds a namespace, since the saga would erase only the edits there."""
    preview_id = run.scope.preview_id
    if not preview_id:
        return
    from server.erasure.app import speaker_added  # it imports this module

    batch = speaker_items.ItemBatch(run.record)
    # Before the first marker: a saga that holds one holds the added rows too. Decision
    # reads: the person row found decides the copy, and a short page ends it.
    with decision_reads():
        await speaker_added.copy_rows(run, batch)
    mirrors = run.scope.included_mirrors
    for ns in run.scope.namespaces:
        held, marker = await _preview_held(run.org, preview_id, run.erasure_id, ns)
        if not held:
            raise PreconditionFailedError(_record_lost(ns), reason="preview_stale", namespace=ns)
        if marker is None:  # the saga's copy holds it
            continue
        # Decision reads: a short page ends that kind's copy, and the marker added after the
        # namespace's rows makes every step erase by a record without the documents that
        # page left out.
        with decision_reads():
            for mirror in mirrors:  # once, before the first marker
                await _copy_kind(run, batch, speaker_items.PREVIEW_RUNS, mirror)
            mirrors = ()
            for kind in speaker_items.PREVIEW_ROWS:
                await _copy_kind(run, batch, kind, ns)
        await batch.add([marker])
    await batch.close()
    run.chosen = None


async def _copy_kind(run: SpeakerRun, batch: speaker_items.ItemBatch, kind: str, ns: str) -> None:
    """The preview record's rows of `kind` in `ns` added to `batch`, a page at a time (run
    rows RUNS_PAGE a read)."""
    limit = speaker_items.RUNS_PAGE if kind == speaker_items.PREVIEW_RUNS else ITEM_PAGE
    after: str | None = None
    while rows := await speaker_items.preview_page(
        run.org, run.scope.preview_id, kind, ns, after, limit
    ):
        await batch.add(rows)
        if len(rows) < limit:
            return
        after = rows[-1][2]


async def _preview_held(
    org: str, preview_id: str, erasure_id: str, ns: str
) -> tuple[bool, Item | None]:
    """Whether the saga can erase the namespace by its preview record, with the record's
    marker when it is young enough to copy (PREVIEW_COPYABLE). Otherwise the saga's copy
    holds it when it holds the copy's marker, copied last: held, with no marker. Decision
    reads: a marker they miss fails the saga `preview_stale`, or lists the erasure for
    re-issue in a journal replay (`preview_lost`), while a record holds it."""
    with decision_reads():
        marker = await speaker_items.preview_marker(
            org, preview_id, ns, younger_than=speaker_items.PREVIEW_COPYABLE
        )
        if marker is not None:
            return True, marker
        copied = await speaker_items.values(
            org, erasure_id, speaker_items.PREVIEW_NAMESPACE, ns, [""]
        )
    return bool(copied), None


async def preview_lost(org: str, erasure_id: str, scope_value: str) -> bool:
    """Whether the saga of a stored speaker scope would fail closed at `speaker.suppress`
    (`_copy_preview`): a namespace's preview record is neither young enough to copy nor
    copied under the erasure id (`_preview_held`). Without the Postgres authority a
    restore to a point before the preview takes back both, and the saga erases by that
    record."""
    scope = parse_speaker_scope(scope_value)
    if not scope.preview_id:
        return False
    for ns in scope.namespaces:
        held, _marker = await _preview_held(org, scope.preview_id, erasure_id, ns)
        if not held:
            return True
    return False


async def step_suppress(run: SpeakerRun) -> int:
    """The preview record copied, an entry per namespace (written again by a resume,
    never revived once removed), then a wait for the sync turns that read the entries
    before they existed. An entry holds the person's upstream ids only once every replica
    reads them (KEEP_OUT_UIDS_MIGRATION, which the confirmation's gate implies): until
    then the step fails as transient, writing nothing, and the saga runs it again."""
    from server.erasure.app import speaker_added  # it imports this module

    if run.person.uids:
        await machines.require_fleet(get_client(), KEEP_OUT_UIDS_MIGRATION)
    await _copy_preview(run)
    if "matched_ids" not in run.detail:
        run.detail["matched_ids"] = await _matched_ids(run)
        run.detail["upstream_holders"] = await speaker_documents.source_kinds(
            run.org, run.scope.namespaces
        )
    added, forms = await speaker_added.entry_parts(run)
    written = 0
    limited = _limited(run, added)
    for ns in [*run.scope.namespaces, *limited]:
        part = added.get(ns, speaker_added.EntryPart())
        entry_id = speaker_entries.entry_id_of(run.erasure_id, ns)
        if await entries_store.entry(run.org, ns, entry_id) is not None:
            continue
        cap = settings.erasure_keep_out_max_entries
        if await entries_store.active_count(run.org, ns) >= cap:
            raise SuppressionsFull(ns, cap)
        await entries_store.insert_entry(
            run.org,
            ns,
            entry_id=entry_id,
            erasure_id=run.erasure_id,
            reference=run.reference,
            emails=run.person.emails,
            slack_ids=run.person.slack_ids,
            names=run.person.names,
            title_tokens=run.person.title_tokens,
            uids=run.person.uids,
            retitled=_titles_of(run.scope, ns, "retitle"),
            kept_titles=_titles_of(run.scope, ns, "keep"),
            selected={
                address_sha256(u): tuple(h) for u, h in run.scope.narrowed.get(ns, {}).items()
            },
            # As `in_reach`: the release of a held copy in an included mirror reads it.
            decision_reach=(
                ("*",)
                if run.scope.decisions_reach == "org"
                else (*run.scope.namespaces, *run.scope.included_mirrors)
            ),
            include_naming_decisions=run.scope.include_naming_decisions,
            retitle_later=run.scope.retitle_later,
            counts=_identifier_counts(run.scope),
            added=part.added,
            forms=forms if part.added else (),
            units=part.units,
            limited=ns not in run.scope.namespaces,
        )
        written += 1
    if "suppressed_at" not in run.detail:
        # The census waits for the turns of the namespaces with a limited entry too.
        run.detail |= {"suppressed_at": _iso_now(), _LIMITED: limited}
        await run.save()
    await _wait_for_turns(run, limited)
    return written


async def _matched_ids(run: SpeakerRun) -> list[dict[str, str]]:
    """The upstream ids the preview matched, each as its hash with its kind and the step
    that found it, once each across namespaces: what the receipt lists. Read from the
    record's copy a page at a time, each namespace's ids one row."""
    seen: dict[tuple[str, str], dict[str, str]] = {}
    async for rows in run.recorded(speaker_items.PREVIEW_IDS, None):
        for _kind, _ns, _key, value in rows:
            for i in json.loads(value or "{}").get("ids") or ():
                seen.setdefault((str(i["kind"]), str(i["id_sha256"])), i)
    return [seen[k] for k in sorted(seen)]


def _limited(run: SpeakerRun, added: Collection[str]) -> list[str]:
    """The namespaces the preview did not search that get an entry: those where a kept
    added row needs one (`added`, from `speaker_added.entry_parts`). Each entry applies
    only at the addresses it holds."""
    return [ns for ns in run.scope.added_namespaces if ns in added]


async def _wait_for_turns(run: SpeakerRun, limited: Iterable[str]) -> None:
    """Wait for the sync turns running now in the scope's namespaces and in `limited`
    (`_limited`), whose entries a running turn read before they existed."""
    namespaces = [*run.scope.namespaces, *limited]
    running = await speaker_documents.running_turns(run.org, namespaces)
    await speaker_documents.wait_turns_end(
        running, deadline=time.monotonic() + turn_wait_max_s(), poll_s=TURN_WAIT_POLL_S
    )


# ============================================================
# Candidates
# ============================================================


def pages(uris: Sequence[str]) -> list[list[str]]:
    """`uris` in pages of PAGE addresses, in their order."""
    return [list(uris[i : i + PAGE]) for i in range(0, len(uris), PAGE)]


async def _owed(run: SpeakerRun, ns: str) -> list[speaker_documents.OwedHead]:
    try:
        return await speaker_documents.owed_heads(run.org, ns)
    except OwedHeadsTooMany as e:
        raise SpeakerDeliveriesOwed(
            f"more than {speaker_documents.MAX_OWED_HEADS:,} documents of {quoted_name(ns)} "
            "wait for delivery to ClickHouse"
        ) from e


async def listed_pages(run: SpeakerRun, ns: str) -> AsyncIterator[list[str]]:
    """The documents of a scope namespace the preview listed with a name selected, PAGE
    at a time; a listed document the admin left out is never loaded. `version_pages`
    yields the documents found past the preview's list."""
    sel = await run.selection(ns)
    for page in pages(sorted(u for u, labels in sel.items() if labels)):
        yield page


async def _owed_naming(run: SpeakerRun, ns: str) -> set[str]:
    """The heads of `ns` ClickHouse is still owed, live or deleted, whose map names the
    person by email, upstream id or Slack id."""
    return {
        h.source_uri
        for h in await _owed(run, ns)
        if sm.key_basis(run.person, h.keys) in sm.STRONG_BASES
    }


async def version_pages(run: SpeakerRun, ns: str) -> AsyncIterator[list[str]]:
    """The documents of `ns` past the preview's a step loads, PAGE at a time: the heads
    ClickHouse is still owed whose map names the person by email, upstream id or Slack id,
    live or deleted, then every address any stored version of which names them so (S6a)
    past those, MATCH_PAGE a read; a document the preview listed, left out or not, is never
    one of them. What the namespace stores decides, read when the step runs: a head edited
    or deleted before or since the preview still leaves the version that named the person,
    and the step judges each head it loads. A version that names them by a name alone,
    which another person may share, finds nothing. In an included mirror, of which a
    preview lists nothing, these are every document a step loads. However many documents
    match, a step holds one page, and each is recorded before its write."""
    sel = await run.selection(ns)
    owed = await _owed_naming(run, ns) - set(sel)
    for page in pages(sorted(owed)):
        yield page
    after = ""
    while True:
        hits = await speaker_documents.named_in_any_version(
            run.org, ns, run.person, limit=MATCH_PAGE, after=after
        )
        for page in pages([u for u in hits if u not in sel and u not in owed]):
            yield page
        if len(hits) < MATCH_PAGE:
            return
        after = hits[-1]


async def name_only_count(run: SpeakerRun, ns: str) -> int:
    """The documents of `ns` the preview did not list that name the person by a name
    alone: another person may share it, so they are counted, never erased. One the saga
    recorded `erased`, which a stored version naming the person by a stronger key found,
    is not counted: its head stays, and the versions below it go. A count, read to
    NAME_ONLY_SCAN."""
    listed = set(await run.selection(ns))
    found: set[str] = set()
    for deleted in (False, True):
        found.update(
            await speaker_documents.matching_by_hash(
                run.org,
                ns,
                run.person,
                name_only=True,
                deleted=deleted,
                limit=NAME_ONLY_SCAN + 1,
            )
        )
    found.update(
        h.source_uri
        for h in await _owed(run, ns)
        if sm.key_basis(run.person, h.keys) == "name_only"
    )
    if run.person.names and len(found - listed) < NAME_ONLY_SCAN:
        pending = await speaker_documents.pending_uris(run.org, ns, limit=PENDING_SCAN)
        for deleted in (False, True):
            uris = [p.source_uri for p in pending if p.deleted == deleted]
            uris = [u for u in uris if u not in listed and u not in found]
            for page in pages(uris):
                load = speaker_documents.load_deleted if deleted else speaker_documents.load_current
                for uri, d in (await load(run.org, ns, page)).items():
                    m = match_turn_map(run.person, d.turn_map, d.text, selected=None)
                    if m.basis == "name_only":
                        found.add(uri)
    found -= listed
    found -= set(await run.values("erased", ns, sorted(found)))
    return min(len(found), NAME_ONLY_SCAN)


# ============================================================
# Plans
# ============================================================


_NO_MATCH = DocMatch(turn_ids=(), labels=(), basis="", participants=(), turn_hashes=())


@dataclass(frozen=True, slots=True)
class Plan:
    m: DocMatch
    retitle_at: datetime | None
    title_kept: bool  # names the person and stays
    new: bool  # found after the preview

    def writes(self) -> bool:
        return bool(self.m.turn_ids or self.m.participants or self.retitle_at is not None)

    def value(self, d: LoadedDoc) -> str:
        """The `document` record of the head `d` this plan was made over."""
        return self.record(
            d.row.revision, sm.removed_turn_keys(d.turn_map, d.text, self.m.turn_ids)
        )

    def record(self, rev: int, removed: Sequence[str]) -> str:
        """The `document` record of revision `rev`, `removed` the keys of the turns this
        plan removes there."""
        return speaker_items.dumps(
            {
                "rev": rev,
                "turns": len(self.m.turn_ids),
                "participants": len(self.m.participants),
                "retitled": self.retitle_at is not None,
                "new": self.new,
                "removed": list(removed[:MAX_REMOVED_KEYS]),
            }
        )


def _kept_value(rev: int, new: bool) -> str:
    """The `document` record of revision `rev` when the rewrite stored nothing over it and
    the head written since stays: a plan with nothing to change."""
    return Plan(m=_NO_MATCH, retitle_at=None, title_kept=False, new=new).record(rev, ())


def retitling(scope: SpeakerScope) -> bool:
    return scope.retitle_later or any(
        c == "retitle" for docs in scope.titles.values() for c in docs.values()
    )


def _retitle(run: SpeakerRun, ns: str, uri: str, d: LoadedDoc) -> tuple[datetime | None, bool]:
    """(the time a neutral title shows, or None; whether a title that names the person
    stays)."""
    if d.item_type in _SLACK_ITEMS or d.turn_map.kind == "chat":
        return None, False
    if text_names_person(f"{d.row.title} {d.turn_map.topic}", run.person.needles) is None:
        return None, False
    choice = run.scope.titles.get(ns, {}).get(uri)
    if choice == "retitle" or (choice is None and run.scope.retitle_later):
        return speaker_text.neutral_title_time(d.turn_map, d.row.ingested_at), False
    return None, True


def plan_document(
    run: SpeakerRun, ns: str, d: LoadedDoc, sel: Mapping[str, tuple[str, ...]]
) -> Plan | None:
    """What the saga changes in one loaded document, `sel` the namespace's selection
    (`SpeakerRun.selection`); None for a document found after the preview whose only
    match is a name (another person may share it)."""
    new = d.source_uri not in sel
    selected = None if new else frozenset(sel[d.source_uri])
    m = match_turn_map(run.person, d.turn_map, d.text, selected=selected)
    if new and m.basis == "name_only":
        return None
    retitle_at, kept = _retitle(run, ns, d.source_uri, d)
    return Plan(m=m, retitle_at=retitle_at, title_kept=kept, new=new)


Source = tuple[str, str]  # (namespace, address): an item a derived row or decision was drawn from


class Runs:
    """One page's sources: which of them the request erases (a listed item of one of its
    namespaces with a label it removes, or one of the person's copies behind a mirror line
    it includes that ties them by more than a name, never one behind a line it leaves) and
    the keyed runs of the person's words in each under the labels it removes, as the
    preview recorded them and as the item reads now: what a derived row or a decision is
    judged on (`speaker_derived`, `speaker_outside`). Dropped with the page."""

    def __init__(self, run: SpeakerRun) -> None:
        self.run = run
        self.selected: dict[str, dict[str, tuple[str, ...]]] = {}  # ns -> address -> labels
        self.copies: set[Source] = set()
        self.runs: dict[Source, frozenset[str]] = {}

    async def load(self, sources: Iterable[Source]) -> None:
        """The selection and runs of those of `sources` in a scope namespace, and the runs
        of those that are copies behind a mirror line the request includes (a source with
        an address: one with none stands for copies past a search's bound), one read of
        each a namespace."""
        by_ns: dict[str, set[str]] = defaultdict(set)
        mirrors = self.run.scope.included_mirrors
        for ns, uri in sources:
            if ns in self.run.scope.namespaces or (uri and ns in mirrors):
                by_ns[ns].add(uri)
        for ns, uris in sorted(by_ns.items()):
            wanted = sorted(uris)
            if self.run.mirror(ns):
                await self._read(ns, wanted, {}, {})
                continue
            listed = await self.run.values(speaker_items.PREVIEW_DOC, ns, wanted)
            sel = self.selected.setdefault(ns, {})
            sel.update(_selected(self.run, ns, listed, wanted))
            await self._read(ns, [u for u in wanted if sel.get(u)], sel, listed)

    def erased(self, sources: Iterable[Source]) -> list[Source]:
        """Those of the loaded `sources` the request erases."""
        return sorted(
            s for s in sources if s in self.copies or self.selected.get(s[0], {}).get(s[1])
        )

    def of(self, sources: Iterable[Source]) -> frozenset[str]:
        """The runs of the loaded `sources`."""
        return frozenset().union(*(self.runs.get(s, frozenset()) for s in sources))

    async def _read(
        self,
        ns: str,
        uris: list[str],
        sel: Mapping[str, tuple[str, ...]],
        listed: Mapping[str, str],
    ) -> None:
        """The runs of each of `uris`: those the preview recorded under the labels the
        request removes there (`listed`, the preview record's rows), so a passage the
        source removed since still counts and a label the narrowing left adds none, and
        those of the person's turns under those labels in the source as stored now. A copy
        behind a mirror line has no labels: every run the preview recorded of the person's
        words there, and every turn of theirs (`plan_document` with no selection). The
        request erases a copy only when the preview recorded its runs or it ties the person
        by an email or an id now: one that names them by a name alone holds a namesake's
        words as far as the erasure knows, as in a record an earlier build wrote, which
        lists such a copy among a row's sources."""
        run = self.run
        in_mirror = run.mirror(ns)
        for page in pages(uris):
            recorded = await run.values(speaker_items.PREVIEW_RUNS, ns, page)
            loaded = await speaker_documents.load_current(run.org, ns, page)
            loaded.update(
                await speaker_documents.load_deleted(
                    run.org, ns, [u for u in page if u not in loaded]
                )
            )
            for uri in page:
                hashes = set(
                    (loads(recorded.get(uri)).get("runs") or ())
                    if in_mirror
                    else sm.selected_runs(
                        loads(listed.get(uri)), loads(recorded.get(uri)), sel[uri]
                    )
                )
                d = loaded.get(uri)
                p = plan_document(run, ns, d, sel) if d is not None else None
                if in_mirror and (
                    uri in recorded or (p is not None and p.m.basis in sm.STRONG_BASES)
                ):
                    self.copies.add((ns, uri))
                if d is not None and p is not None and p.m.turn_ids:
                    bodies = sm.turn_bodies(d.text, d.turn_map, p.m.turn_ids)
                    hashes |= sm.text_run_hashes(run.org, bodies)
                self.runs[(ns, uri)] = frozenset(hashes)


def _selected(
    run: SpeakerRun, ns: str, listed: Mapping[str, str], uris: Sequence[str]
) -> dict[str, tuple[str, ...]]:
    """address -> the labels the erasure removes in each of `uris` the preview listed in
    `ns` (`listed`, the preview record's rows) or the stored narrowing names, by the rule
    `SpeakerRun.selection` reads the whole namespace by (`narrowed`), for these addresses
    alone."""
    shown = {u: tuple(loads(v).get("matched") or ()) for u, v in listed.items()}
    narrowing = run.scope.selection.get(ns, {})
    return narrowed(shown, {u: narrowing[u] for u in uris if u in narrowing})


def _by_key(rows: Sequence[Item]) -> dict[str, dict[str, Any]]:
    """address -> value of a page of recorded items."""
    return {key: json.loads(value or "{}") for _kind, _ns, key, value in rows}


async def _held(run: SpeakerRun, ns: str, uris: Sequence[str]) -> set[str]:
    """The addresses of `uris` the saga holds: those it listed `held` that a wait row
    of the erasure names, in either state. A listed address no wait row names is read
    as any other: `speaker.purge_versions` reads the holds before it purges there, and
    the census counts it."""
    # Decision reads: these decide what a purge and the census leave to a release.
    with decision_reads():
        listed = await run.values("held", ns, uris)
        if not listed:
            return set()
        rows = await waits_store.stored_rows(run.org, ns, run.erasure_id, sorted(listed))
    return set(rows)


async def _unheld(run: SpeakerRun, ns: str, by_uri: Mapping[str, Any]) -> list[str]:
    """The addresses of a page the saga does not hold (`_held`)."""
    held = await _held(run, ns, list(by_uri))
    return sorted(u for u in by_uri if u not in held)


# ============================================================
# speaker.decisions
# ============================================================


async def drop_answer_caches(org: str, namespaces: Collection[str]) -> None:
    """The cached answers that may quote the rows an erasure purged or scrubbed, of every
    namespace named: deleted inside the removal path `erasure.request`, as quorum writes,
    on every route that calls it, with no record of its own. The write-mark bumps run
    outside it."""
    names = sorted(set(namespaces))
    if not names:
        return
    with governance_journal.journalled_by("erasure.request"):
        await graph_steps.delete_llm_response_cache_by_namespace(org, names)
        await graph_steps.delete_ask_precedents_by_namespace(org, names)
        await graph_steps.delete_code_answers_by_namespace(org, names)
    from server.core import namespace_write_marks

    for ns in names:
        await namespace_write_marks.bump(org, ns, "erasure")


# Whether a turn of the stored map of a version below a head, at an address, is the
# person's, given what it names them by (`speaker_match.turn_bases`).
TurnFilter = Callable[[str, Turn, str], bool]


async def _judged_decisions(
    org: str,
    ns: str,
    person: HashedPerson,
    *,
    at_heads: Sequence[tuple[LoadedDoc, DocMatch]],
    below: Mapping[str, int | None],
    theirs: TurnFilter,
    person_keys: Collection[str] = (),
) -> list[speaker_decisions.FoundDecision]:
    """The decisions mined from documents of `ns` that quote or name the person: judged by
    the person's turns, labels and words at each loaded head of `at_heads` (with the match
    there), and by their turns (`theirs`) in the map of each version below a head of
    `below` (address -> its head's revision; None for an address every revision of which
    goes or has no head) that a decision cites, whether or not the head still holds them;
    `person_keys` matches a decision's owner and decision maker. The text below a head is
    not read: a quote names the turn it was said in. One edge read, then PAGE maps at a
    time, all decision reads: the decisions they find go."""
    runs: dict[str, set[tuple[str, ...]]] = {}
    labels: dict[str, frozenset[str]] = {}
    turn_ids: dict[tuple[str, int], frozenset[int]] = {}
    for d, m in at_heads:
        # A decision quotes a turn: a document where the person only attends has none,
        # and `speaker.rewrite` takes them off its participants.
        if m.turn_ids:
            _matched(runs, labels, turn_ids, d, m)
    uris = sorted({d.source_uri for d, _m in at_heads} | set(below))
    with decision_reads():
        edges = await speaker_decisions.served_edges(org, ns, uris)
        pairs: list[tuple[str, int]] = []
        for uri, revs in sorted(speaker_decisions.cited_revisions(edges).items()):
            if uri in below:
                head = below[uri]
                pairs += [(uri, rev) for rev in sorted(revs) if head is None or rev < head]
        for start in range(0, len(pairs), PAGE):
            maps = await speaker_documents.turn_maps(org, ns, pairs[start : start + PAGE])
            for (uri, rev), turn_map in maps.items():
                mine = frozenset(
                    t.turn_id
                    for t, basis in sm.turn_bases(person, turn_map)
                    if theirs(uri, t, basis)
                )
                if mine:
                    turn_ids[(uri, rev)] = mine
                    runs.setdefault(uri, set())
        if not runs:
            return []
        return await speaker_decisions.find_decisions(
            org,
            ns,
            runs,
            person_labels=labels,
            person_turn_ids=turn_ids,
            needles=person.needles,
            person_keys=person_keys,
            edges=edges,
        )


def _matched(
    runs: dict[str, set[tuple[str, ...]]],
    labels: dict[str, frozenset[str]],
    turn_ids: dict[tuple[str, int], frozenset[int]],
    d: LoadedDoc,
    m: DocMatch,
) -> None:
    runs[d.source_uri] = sm.quote_runs(sm.turn_bodies(d.text, d.turn_map, m.turn_ids))
    labels[d.source_uri] = frozenset(normalize_name(x) for x in m.labels)
    turn_ids[(d.source_uri, d.row.revision)] = frozenset(m.turn_ids)


async def _saga_decisions(
    run: SpeakerRun,
    ns: str,
    sel: Mapping[str, tuple[str, ...]],
    loaded: Mapping[str, LoadedDoc],
    below: Mapping[str, int | None],
) -> list[speaker_decisions.FoundDecision]:
    """`_judged_decisions` for the saga: at each head of `loaded` by its plan, and below
    the heads of `below` by `_below_the_head`, with the stored scope's person keys."""
    at_heads = [
        (d, p.m) for d in loaded.values() if (p := plan_document(run, ns, d, sel)) is not None
    ]
    return await _judged_decisions(
        run.org,
        ns,
        run.person,
        at_heads=at_heads,
        below=below,
        theirs=_below_the_head(run.person, sel, await run.shown(ns)),
        person_keys=await run.person_keys(),
    )


def _below_the_head(
    person: HashedPerson,
    sel: Mapping[str, tuple[str, ...]],
    shown: Mapping[str, tuple[str, ...]],
) -> TurnFilter:
    """The saga's judge of a turn in a version below a head. A revision below may label
    the person otherwise than the head the preview read, and another person by a name the
    request gives, so a turn there is theirs under a label the selection keeps, or tied to
    their email, upstream id or Slack id under any label the preview did not show there
    (one it showed and the selection does not keep, the narrowing dropped): never by a
    name alone the preview did not show, and in a document found past the preview never by
    a name alone at all."""

    def theirs(uri: str, t: Turn, basis: str) -> bool:
        key = person.selection_key(t.speaker)
        if key in sel.get(uri, ()):
            return True
        return basis in sm.STRONG_BASES and key not in shown.get(uri, ())

    return theirs


async def _purge_quoting_below(run: SpeakerRun, ns: str, below: Mapping[str, int | None]) -> None:
    """Before `speaker.purge_versions` purges below the heads of `below` (None: every
    row of the address), the decisions mined from those versions that quote the person
    recorded and purged (`_purge_found`): the maps that tell them go with the versions,
    and the step that recorded a document may be one that judged its decisions at the
    head alone (a build N-1, or `speaker.rewrite` after `speaker.decisions` ran)."""
    if below:
        found = await _saga_decisions(run, ns, await run.selection(ns), {}, below)
        await _purge_found(run, ns, found)


def _wanted(f: speaker_decisions.FoundDecision, include_naming: bool) -> bool:
    """Whether a decision one page found goes whole where that page alone judges it (a
    decision with no record version, the hold release, a decision mined from a held
    document): its current version quotes the person there, or, when asked, it names
    them. One only an earlier version or a proposal quotes is never purged: a mining of a
    held document keeps it and changes it (`_keep_quoting`)."""
    return f.quoting or (include_naming and f.naming)


def _revisions(docs: Mapping[str, Mapping[str, Any]]) -> dict[str, int]:
    return {u: int(v.get("rev") or 0) for u, v in docs.items()}


def _since(run: SpeakerRun) -> datetime:
    return _parse_iso(run.detail.get("decisions_started_at")) or run.requested_at


async def _record_decisions(
    run: SpeakerRun, ns: str
) -> tuple[set[MemoryKey], list[speaker_decisions.FoundDecision]]:
    """Each in-reach decision of `ns`'s documents a page finds quoting or naming the
    person recorded as found, with the versions it finds quoting them, before any write,
    a page at a time, a decision with no record version judged on its row's record alone;
    then those mined late from a recorded document and those read back from the changes
    the person authored, recorded for the purge. Answers the keys of the last two outside
    the reach, which stay and the receipt counts, and the decisions the pages found
    outside it, which `speaker_outside` records for a later confirmation once judged. The
    pages are those `speaker.rewrite` loads: in a scope namespace the listed documents,
    live heads then deleted ones, and in either namespace every document past them any
    stored version of which names the person by email, upstream id or Slack id
    (`version_pages`), so a decision mined from a version below a head that no longer
    holds them is judged too."""
    sel = await run.selection(ns)
    include_naming = run.scope.include_naming_decisions
    outside: set[MemoryKey] = set()
    left: list[speaker_decisions.FoundDecision] = []

    async def record(keys: Collection[MemoryKey]) -> None:
        mine = {k for k in keys if in_reach(run.scope, k[0])}
        outside.update(set(keys) - mine)
        await run.record([decision_item(k) for k in sorted(mine)])

    async def judge(loaded: Mapping[str, LoadedDoc], headless: Collection[str] = ()) -> None:
        # Each loaded head and the versions below it, every version of one with none.
        below: dict[str, int | None] = {u: d.row.revision for u, d in loaded.items()}
        below.update(dict.fromkeys(headless))
        found = await _saga_decisions(run, ns, sel, loaded, below)
        left.extend(f for f in found if not in_reach(run.scope, f.key[0]))
        mine = [f for f in found if in_reach(run.scope, f.key[0])]
        await run.record(
            [
                *(i for f in mine if f.versioned for i in found_items(f.key, f.quoted)),
                *(
                    decision_item(f.key)
                    for f in mine
                    if not f.versioned and _wanted(f, include_naming)
                ),
            ]
        )

    # The step records, judges, purges and keeps what these reads answer.
    with decision_reads():
        if not run.mirror(ns):
            # The listed documents the live pages found no head of: the deleted pages
            # judge those with none at all.
            not_live: set[str] = set()
            async for page in listed_pages(run, ns):
                live = await speaker_documents.load_current(run.org, ns, page)
                not_live.update(u for u in page if u not in live)
                await judge(live)
            async for page in listed_pages(run, ns):
                gone = await speaker_documents.load_deleted(run.org, ns, page)
                await judge(gone, [u for u in page if u in not_live and u not in gone])
        async for page in version_pages(run, ns):
            live = await speaker_documents.load_current(run.org, ns, page)
            missing = [u for u in page if u not in live]
            gone = await speaker_documents.load_deleted(run.org, ns, missing)
            await judge({**live, **gone}, [u for u in missing if u not in gone])
        async for rows in run.recorded("document", ns):
            # Mined from the text before the rewrite removed the person's words, which the
            # recorded runs may not hold: no version can be judged, so they go whole.
            revisions = _revisions(_by_key(rows))
            await record(await speaker_decisions.late_edges(run.org, ns, revisions, _since(run)))
        if not run.mirror(ns):
            await record(await _read_back(run, ns))
    return outside, left


async def _read_back(run: SpeakerRun, ns: str) -> list[MemoryKey]:
    """The decisions read back from the descriptions of the changes the person's logins
    authored in `ns`'s history, DECISION_BATCH changes a read: `speaker.code_rows` strips
    those descriptions, and a decision mined from one quotes the person."""
    logins = await run.logins()
    repo = person_rows.citation_repositories(run.org).get(ns) if logins else None
    if repo is None:
        return []
    keys: set[MemoryKey] = set()
    after = 0
    while prs := await speaker_code_rows.authored_changes(
        run.org, ns, logins, after=after, limit=DECISION_BATCH
    ):
        cited = [pr_citation(repo, n) for n in prs]
        keys.update(await speaker_decisions.read_back(run.org, ns, cited))
        if len(prs) < DECISION_BATCH:
            break
        after = prs[-1]
    return sorted(keys)


async def _people_namespaces(run: SpeakerRun) -> list[str]:
    """Where the decisions naming the person by key are read, every one in reach: the
    scope's namespaces and the mirrors the request includes, and for an org-wide
    confirmation each other namespace of the org holding a decision record but the
    mirrors and code stores, which `in_reach` admits; a mirror the request leaves is never
    read. No caller's view narrows it: the requester a run carries would hide their
    restricted, label-hidden and unread namespaces, and a resumed run carries none."""
    if run.scope.decisions_reach != "org":
        return list(run.namespaces)
    others = await speaker_decisions.decision_namespaces(run.org)
    return sorted({*others, *run.namespaces})


async def _record_holding(run: SpeakerRun, pkeys: frozenset[str]) -> None:
    """Each in-reach decision a stored record of which holds one of the person's keys, a
    page at a time: no count of them stops the step. In the scope's namespaces, whose
    preview lists such a decision when a read serves its row, each served one is recorded
    as found and judged with the others. Any other, in a mirror the request includes,
    another namespace of an org-wide confirmation (neither of which its preview read for
    them), or with no served row (deleted, in a status no read serves, or none at all), is
    judged at once and kept whatever `include_naming_decisions` asks, the person removed
    from it: a confirmation deletes no decision its preview could not list."""
    if not pkeys:
        return
    for ns in await _people_namespaces(run):
        async for page in speaker_decisions.holding_pages(run.org, ns, pkeys, limit=DECISION_BATCH):
            listed: set[MemoryKey] = set()
            if ns in run.scope.namespaces:
                listed = await speaker_decisions.served_keys(run.org, page)
                await run.record([found_item(k) for k in page if k in listed])
            if unlisted := [k for k in page if k not in listed]:
                await _judge_page(run, ns, unlisted, pkeys, include_naming=False)


async def _judged_outside(
    run: SpeakerRun,
    found: Sequence[tuple[str, speaker_decisions.FoundDecision]],
    pkeys: frozenset[str],
) -> list[tuple[str, speaker_decisions.FoundDecision]]:
    """The decisions found outside the reach that the erasure would delete or keep with
    the person removed, each judged once over every page's quotes, with `quoting` set by
    that judgement: a kept one still holds their words or keys, which a later
    confirmation that reaches it removes. One with no record version, which a page finds
    only quoting or naming the person, is left whatever `include_naming_decisions` asks,
    as the preview counts it."""
    quoted: dict[MemoryKey, set[str]] = defaultdict(set)
    for _ns, f in found:
        if f.versioned:
            quoted[f.key] |= f.quoted
    judged = await speaker_decisions.judge_keys(
        run.org,
        quoted,
        speaker_decisions.quoted_in(quoted),
        person_keys=pkeys,
        needles=run.person.needles,
    )
    quoting = {
        k: j.judgement in ("quoting", "scrub_only") for k, j in judged.items() if j.judgement
    }
    return [
        (ns, replace(f, quoting=quoting[f.key], naming=not quoting[f.key]))
        for ns, f in found
        if f.versioned and f.key in quoting
    ] + [(ns, f) for ns, f in found if not f.versioned]


async def _judge_recorded(run: SpeakerRun, pkeys: frozenset[str]) -> None:
    """Every recorded decision judged over its versions, DECISION_BATCH at a time
    (`_judge_page`), before any write."""
    include_naming = run.scope.include_naming_decisions
    async for rows in run.recorded(DECISION_FOUND, None, limit=DECISION_BATCH):
        found_keys = (key_of(key) for _k, _n, key, _v in rows)
        for ns, found in sorted(speaker_decisions.by_namespace(found_keys).items()):
            await _judge_page(run, ns, found, pkeys, include_naming=include_naming)


async def _judge_page(
    run: SpeakerRun,
    ns: str,
    found: Sequence[MemoryKey],
    pkeys: frozenset[str],
    *,
    include_naming: bool,
) -> tuple[list[MemoryKey], list[Kept]]:
    """Recorded decisions of `ns` judged over their versions, each with the versions any
    page recorded quoting the person, a naming one deleted only with `include_naming`: one
    to delete recorded for the purge, and one kept recorded with what keeping it changes,
    added to what an earlier run recorded for it (a judgement never drops a recorded item).
    A purged one whose stored records hold the person's keys is also recorded with their
    clear: its purge takes the extractor's rows alone, and another writer's records and row
    at its key keep the keys until cleared. Answers the keys to purge and the changes to
    write after the purge, only where the judgement added to their item, a purged
    decision's being its clear alone: `speaker.decisions` writes every recorded item, and
    the census reopens it while one holds anything."""

    async def quoted_of(
        read: Mapping[MemoryKey, Sequence[VersionRead]],
    ) -> set[tuple[MemoryKey, str]]:
        asked = {
            quote_key(k, v.version_id): (k, v.version_id) for k, vs in read.items() for v in vs
        }
        held = await run.values(DECISION_QUOTE, ns, list(asked))
        return {pair for key, pair in asked.items() if key in held}

    judged = await speaker_decisions.judge_keys(
        run.org, found, quoted_of, person_keys=pkeys, needles=run.person.needles
    )
    purge = {
        k for k, j in judged.items() if j.purged(include_naming) and speaker_decisions.purgeable(k)
    }
    changes = {
        k: Judged(j.judgement, clear=True) if k in purge else j
        for k, j in judged.items()
        if j.clear or (k not in purge and (j.scrub or j.proposals))
    }
    recorded = await run.values(DECISION_KEPT, ns, [key_text(k) for k in changes])
    kept = [kept_of(k, recorded.get(key_text(k))).merged(j) for k, j in sorted(changes.items())]
    added = [c for c in kept if kept_value(c) != recorded.get(key_text(c.key))]
    await run.record(
        [
            *(decision_item(k) for k in sorted(purge)),
            *((DECISION_KEPT, ns, key_text(c.key), kept_value(c)) for c in added),
        ]
    )
    return sorted(purge), [c.written(purged=c.key in purge) for c in added]


_KeptPage = tuple[str, list[Kept], list[Kept]]


async def _kept_pages(run: SpeakerRun) -> AsyncIterator[_KeptPage]:
    """The recorded kept items, DECISION_BATCH at a time, by namespace: the kept
    decisions, and the people clears of those recorded as purged (`Kept.written`)."""
    async for rows in run.recorded(DECISION_KEPT, None, limit=DECISION_BATCH):
        values = {key: value for _k, _n, key, value in rows}
        for ns, page in sorted(speaker_decisions.by_namespace(map(key_of, values)).items()):
            purged = await run.values("decision", ns, [key_text(k) for k in page])
            kept: list[Kept] = []
            cleared: list[Kept] = []
            for k in page:
                item = kept_of(k, values[key_text(k)])
                if key_text(k) not in purged:
                    kept.append(item)
                elif item.clear:
                    cleared.append(item.written(purged=True))
            yield ns, kept, cleared


async def _keep(org: str, actor: str, kept: Kept, pkeys: frozenset[str]) -> None:
    """One kept decision changed by `actor`: its records rewritten once (the scrubbed
    versions emptied, the person's keys out of every record holding them), then its
    scrubbed versions' edges and memory versions, its proposals with their edges, and its
    row's people tags. A record rewrite that leaves a record raises before the rest, and a
    scrub that leaves an edge or a memory version (the row's live head) raises after the
    others: the next run builds them again from storage."""
    k = kept.key
    matched = pkeys if kept.clear else frozenset()
    if await speaker_decisions.restamp_kept(org, k, kept.scrub, person_keys=matched):
        raise SpeakerPurgeIncomplete(
            f"a record of decision {k[4]} in {k[0]} changed; the erasure retries"
        )
    if await speaker_decisions.scrub_versions(org, k, kept.scrub, redacted_by=actor):
        raise SpeakerPurgeIncomplete(
            f"a quote or memory version of decision {k[4]} in {k[0]} is left; the erasure retries"
        )
    if await speaker_decisions.delete_proposals(org, k, kept.proposals):
        raise SpeakerPurgeIncomplete(
            f"a quote of a proposal of decision {k[4]} in {k[0]} is left; the erasure retries"
        )
    if kept.clear:
        await speaker_decisions.clear_people(org, k, pkeys)


async def _keep_recorded(run: SpeakerRun, pkeys: frozenset[str]) -> tuple[set[str], Counter[str]]:
    """Each recorded kept item written (`_keep`), after the purge. Answers the namespaces
    changed and the kept decisions of each."""
    changed: set[str] = set()
    removed: Counter[str] = Counter()
    async for ns, kept, cleared in _kept_pages(run):
        for item in (*kept, *cleared):
            await _keep(run.org, run.actor, item, pkeys)
        if kept or cleared:
            changed.add(ns)
        removed[ns] += len(kept)
    return changed, removed


async def step_decisions(run: SpeakerRun) -> int:
    """Every in-reach decision found through the person's items or a stored people field,
    judged version by version: one whose current version quotes the person (or, when
    asked, that names them) purged with every version and copy, DECISION_BATCH recorded
    keys at a time, the person's keys then cleared from another writer's records and row
    at its key; a kept one with its earlier versions that quote the person scrubbed,
    its proposals that quote or link them deleted and their keys cleared from its people
    fields; the cached answers that may quote them dropped. Those found through the
    person's current words, those of the preview record that quote the recorded words of
    their erased sources, and those earlier erasures left that this reach holds; the ones
    outside the reach recorded for a later confirmation (`speaker_outside`), the judged
    ones of earlier erasures marked once purged. Every run writes what is recorded, and
    first records what it judges anew; under replay only the recorded items: a recompute
    cannot see purged rows, and the decisions it left outside its reach are written again
    from its items. A scope a build before PERSON_DECISION_MIGRATION stored holds no
    upstream id's person key, and none can be computed after its preview: its run fails
    `preview_stale` before it reads anything, unless `replay_steps` started it, whose
    erasure judged its decisions on that build."""
    if run.scope.person_keys is None and not run.restored:
        raise PreconditionFailedError(_CONFIRMED_IN_UPGRADE, reason="preview_stale")
    pkeys = await run.person_keys()
    if "decisions_started_at" not in run.detail:
        # On the clock that stamps an edge's `changed_at`, to its millisecond: an edge
        # written before the step never reads as a late extraction, whose key goes.
        started = await speaker_decisions.edge_clock()
        run.detail["decisions_started_at"] = started.isoformat(timespec="milliseconds")
        await run.save()
    outside: set[MemoryKey] = set()
    if run.replay:
        await speaker_outside.restore(run, (speaker_outside.DECISION,))
    else:
        found: list[tuple[str, speaker_decisions.FoundDecision]] = []
        for ns in run.namespaces:
            outside_keys, outside_found = await _record_decisions(run, ns)
            outside |= outside_keys
            found += [(ns, f) for f in outside_found]
        await _record_holding(run, pkeys)
        outside |= await speaker_outside.judge_decisions(
            run, await _judged_outside(run, found, pkeys), lambda: Runs(run)
        )
        await _judge_recorded(run, pkeys)
        # Kept, so the purge step counts those it finds too once (`_purge_found`).
        await run.record([outside_item(k) for k in sorted(outside)])
        await speaker_outside.note_recorded(run, "speaker.decisions", (speaker_outside.DECISION,))
    left = 0
    purged: Counter[str] = Counter()
    namespaces = set(run.scope.namespaces)
    async for rows in run.recorded("decision", None, limit=DECISION_BATCH):
        keys = [key_of(key) for _kind, _ns, key, _value in rows]
        left += len(await speaker_decisions.purge(run.org, keys, erasure_id=run.erasure_id))
        purged.update(k[0] for k in keys)
        namespaces.update(purged)
    await drop_answer_caches(run.org, namespaces)
    if left:
        # Still unconfirmed after the purge's own wait (a busy fence, a content send in
        # flight, a mutation backlog): the step is not done while a recorded key holds
        # rows, and its next run purges the recorded keys again by key.
        raise SpeakerPurgeIncomplete(f"{left} decisions wait for a purge to finish")
    changed, removed = await _keep_recorded(run, pkeys)
    if changed:
        # After their writes: a cached answer may quote a scrubbed version, also in a
        # namespace an org-wide confirmation reached through a people field alone.
        await drop_answer_caches(run.org, changed)
        namespaces |= changed
    await speaker_outside.mark(run, (speaker_outside.DECISION,))
    if not run.replay:
        # Also on a rerun the census reopens; `speaker.purge_versions` counts again, with
        # the kept decisions the rewrite step adds.
        await _decision_counts(run, purged, removed)
    speaker_outside.note_reached(run, namespaces)
    await run.save()
    await _mark_pg_step(run, "speaker.decisions")
    return purged.total()


# ============================================================
# speaker.derived
# ============================================================


async def step_derived(run: SpeakerRun) -> int:
    """The documents, memories and shadow rows built from the person's items, judged,
    erased or scrubbed (`speaker_derived.step`); marked in the Postgres ledger once its
    writes committed."""
    from server.erasure.app import speaker_derived  # it imports this module

    erased = await speaker_derived.step(run)
    await _mark_pg_step(run, "speaker.derived")
    return erased


async def step_added(run: SpeakerRun) -> int:
    """The rows the requester added from the identifier search, each erased by its label
    (`speaker_added.step`); marked in the Postgres ledger once its writes committed."""
    from server.erasure.app import speaker_added  # it imports this module

    erased = await speaker_added.step(run)
    await _mark_pg_step(run, "speaker.added")
    return erased


# ============================================================
# speaker.entities
# ============================================================


def entity_reach(scope: SpeakerScope) -> tuple[str, ...] | None:
    """The namespaces the person's entity rows are erased in, as for decisions
    (`in_reach`): every namespace of the org (None) under an org-wide confirmation, the
    stored scope's and the mirrors it includes under a namespace admin's."""
    if scope.decisions_reach == "org":
        return None
    return (*scope.namespaces, *scope.included_mirrors)


async def step_entities(run: SpeakerRun) -> int:
    """The person's entity records in reach, those joined to them, their aliases, pair
    rows and the mention links naming them (`saga_steps.erase_entity_person`), found by
    the stored scope's emails. A scope with no email reads nothing."""
    # saga_steps imports this module
    from server.erasure.app.saga_steps import erase_entity_person, scope_entity_keys

    if not run.scope.emails:
        return 0
    keys = await scope_entity_keys(run.scope.emails)
    return await erase_entity_person(
        run.org, keys, user_id=None, namespaces=entity_reach(run.scope)
    )


# ============================================================
# speaker.rewrite
# ============================================================


async def _hold_waits(
    run: SpeakerRun,
    ns: str,
    held: Mapping[str, tuple[int, ...]],
    turns: Mapping[str, int],
    source_names: Mapping[str, str] | None = None,
) -> None:
    """The held documents of a page listed, and a wait row each that names the entry the
    release erases them by: in an included mirror, which holds no entry, that of the
    namespace it mirrors. The wait rows are written before the `held` items, so a caller
    stopped between the two writes has recorded no address `held` without its wait row."""
    if not held:
        return
    home = await mirrors.home_of(run.org, ns) if run.mirror(ns) else ns
    await hold_waits.record_waits(
        run.org,
        ns,
        run.erasure_id,
        "speaker",
        dict(held),
        reference=run.reference,
        suppression_entry=speaker_entries.entry_id_of(run.erasure_id, home),
        turns=dict(turns),
        source_names=dict(source_names or {}),
        reopen_done=True,
    )
    await run.record([("held", ns, u, "") for u in sorted(held)])


async def step_rewrite(run: SpeakerRun) -> int:
    """Each found document rewritten without the person's turns, participants and the
    titles that name them (held ones listed and left), deleted ones removed for good, the
    `document` rule notes that name them retitled, in the scope's namespaces and in each
    mirror the request includes; each listed document whose head no longer holds the
    person recorded as `erased` or `already_removed` (`_record_gone`) from the head the
    page loaded, and each document past the listed ones a stored version of which names
    them by email, upstream id or Slack id recorded `erased` (`_rewrite_versions`). After
    the live pages and those found past them, before the listed deleted pages and the
    retitled notes, each document recorded with a turn removed is recorded again with no
    turn removed (`_record_kept`) when its head is the revision just above the one
    recorded, has nothing left to change and holds a turn the record names as removed.
    Page by page: each page's documents are recorded before its writes."""
    written = names = 0
    for ns in run.namespaces:
        held = await legal_holds.held_set(run.org, ns)
        sel = await run.selection(ns)
        if run.mirror(ns):
            # Its sources' rules and name-only matches are the home namespace's.
            written += await _rewrite_versions(run, ns, sel, held)
            await _record_kept(run, ns, sel)
            continue
        # The listed documents the live pages found no head of: the deleted pages judge
        # those with none at all.
        not_live: set[str] = set()
        async for page in listed_pages(run, ns):
            written += await rewrite_page(run, ns, sel, page, held, not_live)
        written += await _rewrite_versions(run, ns, sel, held)
        # Before `_retitle_notes`, which reads the records' `retitled`.
        await _record_kept(run, ns, sel)
        async for page in listed_pages(run, ns):
            await _remove_deleted(run, ns, sel, page, held, not_live)
        await _retitle_notes(run, ns)
        # While the namespace's selection is the one cached.
        names += await name_only_count(run, ns)
    run.counts["name_only_not_erased"] = min(names, NAME_ONLY_SCAN)
    await run.save()
    await _mark_pg_step(run, "speaker.rewrite")
    return written


async def _rewrite_versions(
    run: SpeakerRun, ns: str, sel: Mapping[str, tuple[str, ...]], held: HeldSet
) -> int:
    """`speaker.rewrite` over the documents past the listed ones, a page of
    `version_pages` at a time: each live head that holds the person rewritten, each
    deleted one removed for good, and each document whose head holds none of their turns,
    participants or titles to change, names them by a name alone, or that has no head,
    recorded `erased` (`_record_gone`), so `speaker.purge_versions` purges the versions
    below its head, or the whole document under a deleted head that does not name them by
    a name alone."""
    written = 0
    async for page in version_pages(run, ns):
        not_live: set[str] = set()
        written += await rewrite_page(run, ns, sel, page, held, not_live)
        await _remove_deleted(run, ns, sel, sorted(not_live), held, not_live)
    return written


def _left_person(p: Plan | None) -> bool:
    """Whether a document a page loaded holds none of the person's selected turns and
    participants at the head its plan read, and has no title to change either: a document
    its plan writes is rewritten, removed or left to its hold, which takes the versions
    below with it. A head past the preview's that names them by a name alone (no plan)
    left them too. A page never holds a document the request left out: `listed_pages`
    yields those with a name selected, and `version_pages` none the preview listed."""
    return p is None or not p.writes()


async def _record_gone(
    run: SpeakerRun, ns: str, heads: Mapping[str, LoadedDoc | None], *, deleted: bool
) -> None:
    """Each document of `heads` (address -> its head, live or deleted; None for none) that
    holds none of the person's selected turns, recorded once unless this saga rewrote or
    removed it: `already_removed` when no revision below its head or restorable head holds
    a passage of the person the preview showed (`speaker_match.gone`), else `erased`,
    which `speaker.purge_versions` purges every version of below its head, and with
    `deleted` the deleted head too (recorded with its doc_id). A document past the
    preview's, of which the preview showed no passage, is `erased`: a stored version that
    names the person by email, upstream id or Slack id found it (`version_pages`). Before
    a document is recorded `erased`, the decisions mined from the versions it leaves are
    judged and purged (`_purge_quoting_below`): in a saga a build N-1 stored, N-1 may run
    `speaker.purge_versions` after this step and purge them unjudged, though N-1 alone,
    reading heads, never finds a document past the preview."""
    todo = sorted(heads)
    for kind in ("document", "deleted", "erased", "already_removed"):
        done = await run.values(kind, ns, todo)
        todo = [u for u in todo if u not in done]
    if not todo:
        return
    sel = await run.selection(ns)
    listed = {u: heads[u] for u in todo if u in sel}
    holding = {u for u in todo if u not in sel}
    if listed:
        holding |= await _copies_holding(run, ns, listed)
    rows: list[Item] = []
    # What `speaker.purge_versions` takes: below a head that stays, every row else.
    below: dict[str, int | None] = {}
    for uri in todo:
        if uri not in holding:
            rows.append(("already_removed", ns, uri, ""))
            continue
        d = heads[uri]
        value: dict[str, Any] = {"rev": d.row.revision if d else 0, "deleted": False}
        if deleted and d is not None:
            value.update(deleted=True, doc_id=d.row.doc_id)
        rows.append(("erased", ns, uri, speaker_items.dumps(value)))
        below[uri] = None if d is None or deleted else d.row.revision
    await _purge_quoting_below(run, ns, below)
    await run.record(rows)


async def _copies_holding(
    run: SpeakerRun, ns: str, heads: Mapping[str, LoadedDoc | None]
) -> set[str]:
    """The addresses of `heads` whose head, a revision below it or a restorable head
    still holds a passage of the person the preview showed (`speaker_match.gone`)."""
    uris = sorted(heads)
    # Decision reads: a passage they miss is never judged, so a document whose copies still
    # hold it would keep its versions as `already_removed`, and one whose runs they miss is
    # held by any copy with text, so the document would be recorded `erased` and purged.
    with decision_reads():
        docs = await run.values(speaker_items.PREVIEW_DOC, ns, uris)
        runs = await run.values(speaker_items.PREVIEW_RUNS, ns, uris)
    passages = {
        u: sm.passages_of(json.loads(docs.get(u) or "{}"), json.loads(runs.get(u) or "{}"))
        for u in uris
    }
    copies = await speaker_documents.retained_copies(
        run.org, ns, dict(heads), {u: {r for p in passages[u] for r in p.runs} for u in uris}
    )
    holding: set[str] = set()
    for uri in uris:
        d = heads[uri]
        now = None
        if d is not None:
            mine = match_turn_map(run.person, d.turn_map, d.text, selected=None)
            now = sm.item_now(run.org, d.turn_map, d.text, mine)
        if not {sm.gone(p, now, copies[uri]) for p in passages[uri]} <= {"already_removed"}:
            holding.add(uri)
    return holding


async def _record_kept(run: SpeakerRun, ns: str, sel: Mapping[str, tuple[str, ...]]) -> None:
    """Each document of `ns` recorded with a turn to remove whose live head, the revision
    just above the record, has nothing to change and holds a turn whose key the record
    names as removed, recorded again as the rewrite's second try records a fresh head with
    nothing to change (`_kept_value`, the record's revision and `new` kept). A record
    guards one write, the rewrite of the revision it names, which would store that next
    revision without the turns it removes: so a source wrote it and the rewrite stored
    nothing. The second try records so when it reads that head; the record stays when the
    step stopped before the second try's record, when the second try's own rewrite met a
    source's write, or when a source wrote the head after a rewrite refused for a leak.

    Read from the records, a page at a time, not from the pages a step loads: they find a
    document past the preview's by a stored version naming the person, which
    `speaker.purge_versions` purges. A head whose plan still writes (one held, say) keeps
    its record.

    A key is a turn's label and words, which a turn the rewrite keeps can share with a
    removed one: a namesake whose participant has another email, or a turn with no
    participant under an erasure by email alone. The census counts such a turn in the
    saga's own rewrite as a removed turn back, and the rerun it reopens takes that
    rewrite for a source's write: the document's record then counts no turn removed and
    no title rewritten, and the census no longer counts a removed turn a source writes
    back into that document."""
    async for rows in run.recorded("document", ns):
        docs = _by_key(rows)
        named = [u for u, v in docs.items() if v.get("removed")]
        heads = await speaker_documents.version_heads(run.org, ns, named)
        moved = [u for u in named if heads.get(u) == int(docs[u].get("rev") or 0) + 1]
        for page in pages(moved):
            kept: list[Item] = []
            for uri, d in (await speaker_documents.load_current(run.org, ns, page)).items():
                item, rev = docs[uri], int(docs[uri].get("rev") or 0)
                p = plan_document(run, ns, d, sel)
                if d.row.revision != rev + 1 or (p is not None and p.writes()):
                    continue
                if returned_turns(d, item, skip=frozenset()):
                    kept.append(("document", ns, uri, _kept_value(rev, bool(item.get("new")))))
            await run.record(kept)


async def rewrite_page(
    run: SpeakerRun,
    ns: str,
    sel: Mapping[str, tuple[str, ...]],
    page: Sequence[str],
    held: HeldSet,
    not_live: set[str],
) -> int:
    """`page`'s live documents in `ns` rewritten without the person's turns, participants
    and the titles that name them, each recorded before its write; a held one is listed
    and waits for its hold, and one that names them no more is recorded gone. Adds the
    addresses with no live head to `not_live`. Answers the documents written."""
    loaded = await speaker_documents.load_current(run.org, ns, page)
    not_live.update(u for u in page if u not in loaded)
    held_docs = await legal_holds.held_documents(run.org, ns, list(loaded), held=held)
    titles: list[Item] = []
    waits: dict[str, tuple[int, ...]] = {}
    wait_turns: dict[str, int] = {}
    plans: list[tuple[LoadedDoc, Plan]] = []
    left: dict[str, LoadedDoc | None] = {}
    for uri, d in loaded.items():
        p = plan_document(run, ns, d, sel)
        if _left_person(p):
            left[uri] = d
        if p is None:
            continue
        if p.title_kept:
            titles.append(("title_kept", ns, uri, ""))
        if not p.writes():
            continue
        if hold_ids := held_docs.get(uri, ()):
            waits[uri] = hold_ids
            wait_turns[uri] = len(p.m.turn_ids)
            continue
        plans.append((d, p))
    # The row the page read may be an older one under a head ClickHouse does not hold.
    await _refuse_unpublished(run, ns, sorted(left))
    await _record_gone(run, ns, left, deleted=False)
    await run.record(titles)
    await _hold_waits(run, ns, waits, wait_turns, {u: loaded[u].source_name for u in waits})
    await _late_quoting(run, ns, sel, {d.source_uri: d for d, _ in plans})
    await run.record([("document", ns, d.source_uri, p.value(d)) for d, p in plans])
    results = await bounded_gather(
        REWRITE_CONCURRENCY, [_rewrite_retrying(run, ns, sel, d, p) for d, p in plans]
    )
    return sum(1 for r in results if r.written)


async def _rewrite_retrying(
    run: SpeakerRun, ns: str, sel: Mapping[str, tuple[str, ...]], d: LoadedDoc, p: Plan
) -> Rewritten:
    """The rewrite, and once more over a fresh head when the head moved since the load.
    When the fresh head still has something to change, the second try reads the holds and
    that head's source tags again before any record or write, and lists and leaves a head a
    hold covers as `rewrite_page` does. No hold is read for a fresh head with nothing to
    change: nothing is written for it, and `speaker.purge_versions` reads the holds before
    it purges below it.
    When the fresh head has nothing to change, the planned head is recorded again with no
    turn removed: a turn of it the fresh head still holds is kept by its own match (a name
    alone, say), not one the saga removed that came back. The record keeps the planned
    head's revision, so a decision mined late from the fresh head, which stays, is not
    purged (`speaker_decisions.late_edges` reads up to that revision); the versions below
    the fresh head go as below any recorded document, and `_count_documents` counts the
    document as one whose head moved past the record, with no turn removed. A step that
    stops between the two records, or whose second rewrite meets a source's write that
    leaves nothing to change, leaves a record `_record_kept` replaces after the live
    pages, before the notes are retitled (in an included mirror, after its pages)."""
    r = await speaker_documents.rewrite_document(
        run.org, ns, d, p.m, p.retitle_at, erasure_id=run.erasure_id, actor=run.actor
    )
    if not r.conflict:
        return r
    fresh = (await speaker_documents.load_current(run.org, ns, [d.source_uri])).get(d.source_uri)
    if fresh is None:
        return r
    again = plan_document(run, ns, fresh, sel)
    if again is None or not again.writes():
        await run.record([("document", ns, d.source_uri, _kept_value(d.row.revision, p.new))])
        return Rewritten(False, False, fresh.row.revision, 0, 0, False)
    uri = d.source_uri
    # Read after the load: a head committed since then fails the write's version check.
    if hold_ids := (await legal_holds.held_documents(run.org, ns, [uri])).get(uri):
        await _hold_waits(
            run, ns, {uri: hold_ids}, {uri: len(again.m.turn_ids)}, {uri: fresh.source_name}
        )
        return Rewritten(False, False, fresh.row.revision, 0, 0, False)
    await run.record([("document", ns, fresh.source_uri, again.value(fresh))])
    r = await speaker_documents.rewrite_document(
        run.org, ns, fresh, again.m, again.retitle_at, erasure_id=run.erasure_id, actor=run.actor
    )
    return Rewritten(False, True, r.revision, 0, 0, False) if r.conflict else r


async def _late_quoting(
    run: SpeakerRun, ns: str, sel: Mapping[str, tuple[str, ...]], docs: Mapping[str, LoadedDoc]
) -> None:
    """The decisions mined from the current text of the documents a page is about to
    rewrite since `speaker.decisions` ran, judged as that step judges them before the
    rewrites take source claims (`_purge_found`). Those of the versions below go before
    their purge (`_purge_quoting_below`). A purged decision serves no edge, so the read
    finds only those still stored."""
    if docs:
        await _purge_found(run, ns, await _saga_decisions(run, ns, sel, docs, {}))


async def _purge_found(
    run: SpeakerRun, ns: str, found: Sequence[speaker_decisions.FoundDecision]
) -> None:
    """The in-reach decisions of `found` judged as `speaker.decisions` judges them: each
    recorded with the versions quoting the person, then one to delete recorded and purged,
    and one kept changed where the judgement added to its recorded item (that step wrote
    the rest), a purged one's people clear once its purge is confirmed; the cached answers
    that may quote them dropped. One outside the reach that the erasure purges (quoting
    the person, naming them too when asked) stays, recorded `decision_outside` for the
    receipt."""
    include_naming = run.scope.include_naming_decisions
    pkeys = await run.person_keys()
    mine = [f for f in found if in_reach(run.scope, f.key[0])]
    outside = {f.key for f in found if _wanted(f, include_naming)} - {f.key for f in mine}
    await run.record([outside_item(k) for k in sorted(outside)])
    late = {f.key for f in mine if not f.versioned and _wanted(f, include_naming)}
    await run.record(
        [
            *(i for f in mine if f.versioned for i in found_items(f.key, f.quoted)),
            *(decision_item(k) for k in sorted(late)),
        ]
    )
    kept: list[Kept] = []
    versioned = {f.key for f in mine if f.versioned}
    for kns, keys in sorted(speaker_decisions.by_namespace(versioned).items()):
        purge, changed = await _judge_page(
            run, kns, sorted(keys), pkeys, include_naming=include_naming
        )
        late.update(purge)
        kept += changed
    if not (late or kept):
        return
    left: set[MemoryKey] = set()
    if late:
        # A key left unconfirmed is recorded: the census counts its rows and reopens
        # `speaker.decisions`, which purges it again and only then writes its people clear.
        left.update(await speaker_decisions.purge(run.org, sorted(late), erasure_id=run.erasure_id))
    for k in kept:
        if k.key not in left:
            await _keep(run.org, run.actor, k, pkeys)
    await drop_answer_caches(run.org, {ns, *(k[0] for k in late), *(k.key[0] for k in kept)})


async def _refuse_unpublished(run: SpeakerRun, ns: str, uris: Sequence[str]) -> None:
    """Fail the step while a document of `uris`, listed and about to be recorded as gone
    or for removal, has a head the full read leaves out
    (`speaker_documents.unpublished_heads`): the person's turns are in that head, so the
    address is not recorded as gone, whether the read answers no row of it or an older
    live row without those turns, and an older deleted row ClickHouse holds under it is
    not recorded for removal. No read for no address."""
    if not uris:
        return
    waiting = await speaker_documents.unpublished_heads(run.org, ns, uris)
    if waiting:
        raise SpeakerHeadsUnpublished(ns, len(waiting))


async def _remove_deleted(
    run: SpeakerRun,
    ns: str,
    sel: Mapping[str, tuple[str, ...]],
    page: Sequence[str],
    held: HeldSet,
    not_live: set[str],
) -> int:
    """Each deleted document of a page holding the person's turns: a privacy removal
    record, so no restore brings it back (`speaker.purge_versions` purges it whole). Never
    rewritten: a new live revision would undelete it. A document whose deleted
    head holds none of the person's turns, or that has no head at all, is judged gone
    (`_record_gone`), the deleted head to go with it; a deleted head past the preview's
    that names them by a name alone is kept as a live one is, since another person may
    share the name, and only the rows below it go. A document whose head ClickHouse does
    not hold at its version fails the step (`_refuse_unpublished`), whether the read
    answers no row of it or an older deleted one."""
    loaded = await speaker_documents.load_deleted(run.org, ns, page)
    plans: dict[str, Plan] = {}
    unread = [u for u in page if u in not_live and u not in loaded]
    await _refuse_unpublished(run, ns, [*unread, *loaded])
    left: dict[str, LoadedDoc | None] = dict.fromkeys(unread)
    named: dict[str, LoadedDoc | None] = {}
    for u, d in loaded.items():
        p = plan_document(run, ns, d, sel)
        if p is not None and p.writes():
            plans[u] = p
        if _left_person(p):
            (named if p is None else left)[u] = d
    await _record_gone(run, ns, left, deleted=True)
    await _record_gone(run, ns, named, deleted=False)
    if not plans:
        return 0
    held_docs = await legal_holds.held_documents(run.org, ns, sorted(plans), held=held)
    waits = {u: held_docs[u] for u in plans if held_docs.get(u)}
    await _hold_waits(
        run,
        ns,
        waits,
        {u: len(plans[u].m.turn_ids) for u in waits},
        {u: loaded[u].source_name for u in waits},
    )
    free = sorted(set(plans) - set(waits))
    await run.record(
        [
            (
                "deleted",
                ns,
                u,
                speaker_items.dumps(
                    {
                        "doc_id": loaded[u].row.doc_id,
                        "rev": loaded[u].row.revision,
                        "turns": len(plans[u].m.turn_ids),
                        "new": plans[u].new,
                    }
                ),
            )
            for u in free
        ]
    )
    if not free:
        return 0
    # An address written again since it was loaded is left (`res.moved`), its record kept:
    # `speaker.purge_versions` purges below the new head (`_moved`).
    res = await speaker_documents.remove_deleted(
        run.org, ns, {u: loaded[u].row.doc_id for u in free}, erasure_id=run.erasure_id, held=held
    )
    if res.deferred:
        # A hold placed since `held` was read: the holds read now name it, else the step
        # runs again and judges the document anew.
        now = await legal_holds.held_documents(run.org, ns, res.deferred)
        waits = {u: ids for u in res.deferred if (ids := now.get(u, ()))}
        await _hold_waits(
            run,
            ns,
            waits,
            {u: len(plans[u].m.turn_ids) for u in waits},
            {u: loaded[u].source_name for u in waits},
        )
        if unnamed := len(res.deferred) - len(waits):
            raise SpeakerPurgeIncomplete(
                f"{unnamed} deleted documents wait for their legal holds to be read"
            )
    return len(res.removed)


def note_retitle(
    run: SpeakerRun, ns: str, titles: Mapping[str, str]
) -> Callable[[str, str], str | None]:
    """What a `document` rule's note becomes: the new title of a document the erasure
    retitled; "Meeting" (with a recording title's time) for a note that names the person
    while the erasure retitles anything and the admin did not keep that title; else None."""
    kept = _titles_of(run.scope, ns, "keep")
    retitles = retitling(run.scope)

    def answer(address: str, note: str) -> str | None:
        if address in titles:
            return titles[address]
        if not retitles or address_sha256(address) in kept:
            return None
        if text_names_person(note, run.person.needles) is None:
            return None
        m = _TRAILING_UTC.search(note)
        return f"Meeting · {m[1]} UTC" if m else "Meeting"

    return answer


async def _retitled_titles(run: SpeakerRun, ns: str) -> dict[str, str]:
    """address -> head title of each document of `ns` the saga retitled and does not hold
    (`_held`), read a page of recorded documents at a time."""
    titles: dict[str, str] = {}
    async for rows in run.recorded("document", ns):
        docs = _by_key(rows)
        retitled = {u: v for u, v in docs.items() if v.get("retitled")}
        unheld = await _unheld(run, ns, retitled)
        titles.update(await speaker_documents.head_titles(run.org, ns, unheld))
    return titles


async def _retitle_notes(run: SpeakerRun, ns: str) -> int:
    """The notes of the namespace's `document` exclusion rules that name the person: the
    title of the document each excluded, which a purge left as the one copy of it."""
    titles = await _retitled_titles(run, ns)
    return await source_rules.retitle_document_notes(run.org, ns, note_retitle(run, ns, titles))


async def note_residue(run: SpeakerRun, ns: str) -> int:
    """The notes `_retitle_notes` would still change, read under the governance lease
    without a write."""
    retitle = note_retitle(run, ns, await _retitled_titles(run, ns))
    left = 0

    def count(address: str, note: str) -> str | None:
        nonlocal left
        new = retitle(address, note)
        if new is not None and new != note:
            left += 1
        return None

    await source_rules.retitle_document_notes(run.org, ns, count)
    return left


# ============================================================
# speaker.code_rows
# ============================================================


async def step_code_rows(run: SpeakerRun) -> int:
    """The code plane's rows of the person's code-host logins in each scope namespace
    whose history names its authors by login (`code_namespaces`) written again without
    their text, every version still holding it deleted
    (`speaker_code_rows.strip_text_rows`): a change keeps its number, files and merge
    commit. The keep-out entries blank the text of every later sync of their rows. Run
    again, it finds nothing left; under replay the rows it strips again are not counted."""
    logins = await run.logins()
    stripped = 0
    if logins:
        for ns in run.code_namespaces():
            stripped += await speaker_code_rows.strip_text_rows(run.org, ns, logins)
        holders = run.detail.setdefault("upstream_holders", [])
        if sm.CODE_HOST_KIND not in holders:
            holders.append(sm.CODE_HOST_KIND)
            holders.sort()
    if stripped and not run.replay:
        run.counts["code_rows_stripped"] = run.counts.get("code_rows_stripped", 0) + stripped
    await run.save()
    return stripped


# ============================================================
# speaker.purge_versions
# ============================================================


async def _held_since(
    run: SpeakerRun, ns: str, part: Sequence[str], by_uri: Mapping[str, Mapping[str, Any]]
) -> set[str]:
    """The addresses of `part` a hold placed since the rewrite covers, listed and left."""
    if not part:
        return set()
    held = await legal_holds.held_set(run.org, ns)
    newly = await legal_holds.held_documents(run.org, ns, list(part), held=held)
    newly = {u: ids for u, ids in newly.items() if ids}
    if newly:
        await _hold_waits(run, ns, newly, {u: int(by_uri[u].get("turns") or 0) for u in newly})
    return set(newly)


def _count_documents(
    out: dict[str, int],
    docs: Mapping[str, Mapping[str, Any]],
    unheld: Sequence[str],
    heads: Mapping[str, int],
) -> int:
    """The counts of a page's unheld documents whose head is above the revision recorded;
    answers how many."""
    n = 0
    for uri in unheld:
        v = docs[uri]
        if heads.get(uri, -1) <= int(v.get("rev") or 0):
            continue
        n += 1
        out["documents_rewritten"] += 1
        out["turns_removed"] += int(v.get("turns") or 0)
        out["titles_rewritten"] += int(bool(v.get("retitled")))
        out["found_after_preview"] += int(bool(v.get("new")))
    return n


async def _rewritten(run: SpeakerRun, ns: str, recorded: Mapping[str, str]) -> set[str]:
    """The addresses of `recorded` (address -> its `document` record) whose head is above
    the revision recorded: those `_count_documents` counts."""
    docs = {u: json.loads(v or "{}") for u, v in recorded.items()}
    if not docs:
        return set()
    heads = await speaker_documents.version_heads(run.org, ns, sorted(docs))
    return {u for u, v in docs.items() if heads.get(u, -1) > int(v.get("rev") or 0)}


# What `speaker.purge_versions` counts of each namespace's recorded documents.
_DOCUMENT_COUNTS = (
    "documents_rewritten",
    "turns_removed",
    "titles_rewritten",
    "found_after_preview",
    "titles_kept",
    "deleted_documents_purged",
    "already_removed",
    "copies_purged",
)


async def step_purge_versions(run: SpeakerRun) -> int:
    """Every version below each rewritten head, every version of each deleted document
    removed, and below the head of each document recorded `erased` (a listed one, one
    found past the preview, a mirror's), or every row of one with no head or whose
    deleted head goes, a page of recorded documents (PURGE_BATCH) at a time, in the
    scope's namespaces and the mirrors included; a hold placed since the rewrite wins.
    Before each purge, the decisions mined from the versions it takes that quote the
    person are recorded and judged (`_purge_quoting_below`), whichever step and build
    recorded the document. A mirror's documents are counted on its line, each address
    once (`_purge_namespace`), the scope's in the receipt's counts; the decisions as
    `_decision_counts` counts them, each one's namespace reached and its cached answers
    dropped. Each count, and each mirror line, is at least what an earlier run reported
    (`_at_least`)."""
    purged = 0
    totals = dict.fromkeys(_DOCUMENT_COUNTS, 0)
    lines: dict[str, int] = {}
    for ns in run.namespaces:
        counts, done, line = await _purge_namespace(run, ns)
        purged += done
        if run.mirror(ns):
            lines[ns] = line
        else:
            for key, n in counts.items():
                totals[key] += n
    # The recorded keys are read again, not carried from speaker.decisions: a resume can
    # start at this step in another process, and the ledger's detail does not grow with
    # the person's decisions. A decision the rewrite step purged or changed is among
    # them, reached, counted and its cached answers dropped, even when a retry of that
    # step changed nothing more.
    namespaces = set(run.scope.namespaces)
    decisions: Counter[str] = Counter()
    async for rows in run.recorded("decision", None):
        decisions.update(ns for _kind, ns, _key, _value in rows)
    removed: Counter[str] = Counter()
    async for ns, kept, _cleared in _kept_pages(run):
        if kept:
            removed[ns] += len(kept)
    # A purged decision's namespace is among the recorded keys' already.
    namespaces.update(decisions, removed)
    await drop_answer_caches(run.org, namespaces)
    run.counts.update(_at_least(run.counts, totals))
    if not run.replay:
        await _decision_counts(run, decisions, removed)
    if lines:
        run.detail["mirror_lines"] = _at_least(run.detail.get("mirror_lines") or {}, lines)
    speaker_outside.note_reached(run, namespaces)
    await run.save()
    await _mark_pg_step(run, "speaker.purge_versions")
    return purged


def _at_least(stored: Mapping[str, Any], read: Mapping[str, int]) -> dict[str, int]:
    """Each count of `read`, raised to the `stored` one. A step reads its counts again from
    the saga's items, which end 90 days after the request (the table's TTL): a step run
    after that reads less, so what it reads is a floor, never a total, and the receipt keeps
    at least what an earlier run reported."""
    return {key: max(int(stored.get(key) or 0), n) for key, n in read.items()}


async def _decision_counts(
    run: SpeakerRun, purged: Mapping[str, int], removed: Mapping[str, int]
) -> None:
    """The receipt's decision counts, at least the stored ones (`_at_least`):
    `decisions_purged`, the `decision` items read (`purged`, namespace -> its keys),
    `decisions_outside_scope`, the `decision_outside` items, each key once, and
    `decisions_person_removed`, the kept decisions recorded (`removed`). A decision
    stored in a mirror the request includes is counted on that mirror's line alone
    (`DECISION_LINE`), which only a platform admin is answered. A step a census reopens
    finds again only what the purges left, and a build that records no
    `decision_outside` item set its count alone."""
    outside = 0
    async for rows in run.recorded(speaker_items.OUTSIDE, None):
        outside += len(rows)
    lines = set(run.scope.included_mirrors)
    read = {
        "decisions_purged": sum(n for ns, n in purged.items() if ns not in lines),
        "decisions_outside_scope": outside,
        "decisions_person_removed": sum(n for ns, n in removed.items() if ns not in lines),
    }
    for ns in lines:
        if n := purged.get(ns, 0) + removed.get(ns, 0):
            read[DECISION_LINE + ns] = n
    run.counts.update(_at_least(run.counts, read))


async def _purge_namespace(run: SpeakerRun, ns: str) -> tuple[dict[str, int], int, int]:
    """`speaker.purge_versions` in one namespace: (its `_DOCUMENT_COUNTS`, the addresses
    purged, and in a mirror the documents its line counts). The line counts each address
    once, unheld and purged, under one kind in a fixed order, `document` (its head
    rewritten) before `deleted` before `erased`, whatever order they were recorded in: a
    head naming the person written since at an address recorded `erased` or `deleted` is
    recorded again under another kind when `speaker.rewrite` runs again, which the census
    reopens. A page at a time, each page reading the other kinds' records of its
    addresses."""
    purged = line = 0
    batch = speaker_decisions.PURGE_BATCH
    counts = dict.fromkeys(_DOCUMENT_COUNTS, 0)
    mirror = run.mirror(ns)
    async for rows in run.recorded("document", ns, limit=batch):
        docs = _by_key(rows)
        live = await _unheld(run, ns, docs)
        heads = await speaker_documents.version_heads(run.org, ns, live)
        part = [u for u in live if u in heads]
        newly = await _held_since(run, ns, part, docs)
        below = {u: heads[u] for u in part if u not in newly}
        await _purge_quoting_below(run, ns, below)
        res = await speaker_documents.purge_older_versions(
            run.org, ns, below, pass_id=run.erasure_id, actor=run.actor
        )
        if res.left:
            raise SpeakerPurgeIncomplete(f"{len(res.left)} documents wait for a purge to finish")
        purged += len(res.done)
        line += _count_documents(counts, docs, [u for u in live if u not in newly], heads)
    async for rows in run.recorded("deleted", ns, limit=batch):
        deleted = _by_key(rows)
        gone = await _unheld(run, ns, deleted)
        newly = await _held_since(run, ns, gone, deleted)
        removed = [u for u in gone if u not in newly]
        # Read before the purge takes the head `_count_documents` read.
        counted_earlier: set[str] = set()
        if mirror:
            counted_earlier = await _rewritten(run, ns, await run.values("document", ns, removed))
        doc_ids = {u: str(deleted[u].get("doc_id") or "") for u in removed}
        moved = await _moved(run, ns, doc_ids)
        await _purge_quoting_below(run, ns, {**dict.fromkeys(doc_ids), **moved})
        results = [
            await speaker_documents.purge_deleted(
                run.org,
                ns,
                {u: doc_id for u, doc_id in doc_ids.items() if u not in moved},
                erasure_id=run.erasure_id,
                actor=run.actor,
            ),
            await speaker_documents.purge_older_versions(
                run.org, ns, moved, pass_id=run.erasure_id, actor=run.actor
            ),
        ]
        if left := sum(len(r.left) for r in results):
            raise SpeakerPurgeIncomplete(f"{left} deleted documents wait for a purge to finish")
        purged += sum(len(r.done) for r in results)
        counts["deleted_documents_purged"] += len(removed)
        if mirror:
            line += len(set(removed) - counted_earlier)
    async for rows in run.recorded("title_kept", ns):
        counts["titles_kept"] += len(rows)
    async for rows in run.recorded("erased", ns, limit=batch):
        done, free, targets = await _purge_erased(run, ns, _by_key(rows))
        purged += done
        counts["copies_purged"] += len(free)
        if mirror:
            counted_earlier = await _rewritten(run, ns, targets.documents) | targets.deleted
            line += len(set(free) - counted_earlier)
    async for rows in run.recorded("already_removed", ns):
        counts["already_removed"] += len(rows)
    return counts, purged, line


class _ErasedTargets(NamedTuple):
    """What `_erased_targets` reads of a page of addresses recorded `erased`."""

    gone: dict[str, str]  # removed whole: address -> the doc_id recorded
    below: dict[str, int]  # every row below the head purged: address -> its revision
    headless: list[str]  # every row purged
    documents: dict[str, str]  # also recorded `document`: address -> that record
    deleted: set[str]  # also recorded `deleted`


async def _purge_erased(
    run: SpeakerRun, ns: str, erased: Mapping[str, Mapping[str, Any]]
) -> tuple[int, list[str], _ErasedTargets]:
    """Every version of a page of `erased` documents, whose head no longer holds the
    person while a copy may, as `_erased_targets` reads them: below a head, every row of
    an address with none, and the deleted document recorded removed for good with every
    version. A hold placed since wins. (the addresses purged, the documents erased: those
    no hold keeps, and what `_erased_targets` read)."""
    free = await _unheld(run, ns, erased)
    newly = await _held_since(run, ns, free, erased)
    free = [u for u in free if u not in newly]
    targets = await _erased_targets(run, ns, erased, free)
    gone, below = targets.gone, dict(targets.below)
    # A deleted document written over since keeps its new head, which this judges too.
    await _purge_quoting_below(
        run, ns, {**dict.fromkeys(gone), **below, **dict.fromkeys(targets.headless)}
    )
    if gone:
        held = await legal_holds.held_set(run.org, ns)
        res = await speaker_documents.remove_deleted(
            run.org, ns, gone, erasure_id=run.erasure_id, held=held
        )
        if res.deferred:
            raise SpeakerPurgeIncomplete(
                f"{len(res.deferred)} deleted documents wait for their legal holds to be read"
            )
        # Written again since its head was read: the removal left it, and only the rows
        # below the new head go.
        below.update(await speaker_documents.version_heads(run.org, ns, res.moved))
        gone = {u: doc_id for u, doc_id in gone.items() if u not in res.moved}
    results = [
        await speaker_documents.purge_older_versions(
            run.org, ns, below, pass_id=run.erasure_id, actor=run.actor
        ),
        await speaker_documents.purge_headless(
            run.org, ns, targets.headless, pass_id=run.erasure_id, actor=run.actor
        ),
        await speaker_documents.purge_deleted(
            run.org, ns, gone, erasure_id=run.erasure_id, actor=run.actor
        ),
    ]
    if left := sum(len(r.left) for r in results):
        raise SpeakerPurgeIncomplete(f"{left} documents wait for a purge to finish")
    return sum(len(r.done) for r in results), free, targets


async def _erased_targets(
    run: SpeakerRun, ns: str, erased: Mapping[str, Mapping[str, Any]], free: Sequence[str]
) -> _ErasedTargets:
    """What `speaker.purge_versions` purges, and the census reads, of the addresses of
    `free` recorded `erased`, by their heads now: the deleted document recorded is removed
    whole while it is still the head or no row is left; any other head has every row below
    it purged, and an address with no row every row. A document written since over the
    deleted one recorded stays (`remove_deleted` names the document read), and the census
    reads the rows below it rather than the recorded document's removal record: when the
    new document came before any removal, that record was never written, and
    `deleted_residue` would count the address for good. An address also recorded
    `document` or `deleted` is left out: a head naming the person written there since,
    whose own purge takes every row below it or of the address."""
    documents = await run.values("document", ns, free)
    deleted = set(await run.values("deleted", ns, free))
    todo = [u for u in free if u not in documents and u not in deleted]
    heads = await speaker_documents.version_head_ids(run.org, ns, todo)
    gone: dict[str, str] = {}
    below: dict[str, int] = {}
    headless: list[str] = []
    for uri in todo:
        doc_id, head = str(erased[uri].get("doc_id") or ""), heads.get(uri)
        if erased[uri].get("deleted") and (head is None or head.doc_id == doc_id):
            gone[uri] = doc_id
        elif head is not None:
            below[uri] = head.revision
        else:
            headless.append(uri)
    return _ErasedTargets(gone, below, headless, documents, deleted)


async def _moved(run: SpeakerRun, ns: str, docs: Mapping[str, str]) -> dict[str, int]:
    """The addresses of `docs` recorded `deleted` (address -> the doc_id recorded) whose
    head is now another document and that hold no removal record of the one recorded:
    `remove_deleted` leaves an address written again since its head was read, as no
    record may name what was written there. Address -> the new head's revision: the rows
    below it, the recorded document's among them, are purged and counted in place of its
    whole purge, which needs its record."""
    heads = await speaker_documents.version_head_ids(run.org, ns, sorted(docs))
    other = {u: h.revision for u, h in heads.items() if h.doc_id != docs[u]}
    if not other:
        return {}
    unrecorded = await speaker_documents.unrecorded_removals(
        run.org, ns, {u: docs[u] for u in other}
    )
    return {u: rev for u, rev in other.items() if u in unrecorded}


async def _mark_pg_step(run: SpeakerRun, name: str) -> None:
    """Under Postgres, the step's mark once its last Postgres write committed: a restore
    taken after it skips the step, one taken before runs it again."""
    if not pg.enabled():
        return
    async with pg.transaction() as conn:
        await pg_ledger.mark_step(conn, run.org, run.erasure_id, name)


# ============================================================
# speaker.receipts
# ============================================================


async def receipt_scope(run: SpeakerRun) -> tuple[list[str], list[str]]:
    """(namespaces, spellings) of `speaker.receipts`. The namespaces: the stored scope's
    and every mirror they have had, a deleted one included, since a private receipt of a
    mirrored item is filed under the mirror's name. The spellings: the values those
    namespaces' receipts, ledger rows and spend rollup rows name the person by, lower-cased,
    less each address that names a Loom principal (`aliases.held_by_loom_principal`), whose
    rows only a user erasure takes. Every address is checked before the step sends a
    statement, once per run (`run.principals`), and a check that cannot be read raises, so
    the step never runs on a partial list."""
    from server.erasure.app.saga_steps import mirrors_of  # it imports this module

    mirrors = await mirrors_of(run.org, list(run.scope.namespaces))
    namespaces = list(dict.fromkeys([*run.scope.namespaces, *mirrors]))
    values = await steps_ledgers.speaker_values(
        run.org, namespaces, emails=run.person.emails, slack_ids=run.person.slack_ids
    )
    unmapped, addresses = sm.receipt_spellings(run.person, values)
    for a in sorted(addresses - run.principals.keys()):
        run.principals[a] = await aliases.held_by_loom_principal(run.org, a)
    return namespaces, sorted(unmapped | {a for a in addresses if not run.principals[a]})


async def step_receipts(run: SpeakerRun) -> int:
    """The receipts that name the person by an identifier that is no Loom user id, and
    their ledger rows scrubbed (`SPEAKER_RECEIPT_SQL`, `SPEAKER_EVENT_SQL`). A person found
    only by a transcript name, or only by a Loom principal's address, has no spelling:
    nothing is sent."""
    namespaces, spellings = await receipt_scope(run)
    if not spellings:
        return 0
    deleted = await steps_ledgers.delete_speaker_receipts(run.org, namespaces, spellings)
    return deleted + await steps_memory.scrub_speaker_events(run.org, namespaces, spellings)


# ============================================================
# verify.residue
# ============================================================


def returned_turns(d: LoadedDoc, item: Mapping[str, Any] | None, *, skip: frozenset[int]) -> int:
    """The head turns, outside `skip`, whose hash a recorded removal holds: a removed turn
    back under a label the match no longer ties to the person."""
    if not item:
        return 0
    removed = set(item.get("removed") or ())
    if not removed:
        return 0
    return sum(1 for t in d.turn_map.turns if t.turn_id not in skip and _turn_key(d, t) in removed)


def _turn_key(d: LoadedDoc, t: Turn) -> str:
    """The key `removed_turn_keys` records for one turn."""
    return sm.turn_sha256(t.speaker, sm.turn_body(d.text, t))[: sm.REMOVED_KEY_CHARS]


def _bump(out: dict[str, int], key: str, n: int) -> None:
    if n:
        out[key] = out.get(key, 0) + n


async def speaker_residue(run: SpeakerRun) -> dict[str, int]:
    """What the saga left, per census key, held documents skipped: turns, participants
    and titles still in a head, versions below a rewritten head, restorable deleted
    documents, the documents past the preview's a stored version of which names the
    person that the saga did not record, late or recorded decisions still stored, rule notes
    still naming the person, receipts, ledger rows and spend rollup rows still naming
    them, code rows of the person's logins, read again, that still hold text, and the
    person's entity rows in the erasure's reach. Decision statements: a short count passes
    an erasure with rows live. Every list is read a page at a time. EntityKeyUnavailable
    while the entity hash key cannot be loaded and the scope holds an email."""
    with decision_reads():
        return await _speaker_residue(run)


def _live_residue(
    out: dict[str, int],
    run: SpeakerRun,
    ns: str,
    sel: Mapping[str, tuple[str, ...]],
    d: LoadedDoc,
    item: Mapping[str, Any] | None,
) -> bool:
    """What a live head still holds of the person: removed turns back, their turns and
    participants, a title naming them. Whether it counted any."""
    p = plan_document(run, ns, d, sel)
    skip = frozenset(p.m.turn_ids) if p is not None else frozenset()
    returned = returned_turns(d, item, skip=skip)
    _bump(out, "loom.discussion_turns", returned)
    if p is None:
        return returned > 0
    named = len(p.m.turn_ids) + len(p.m.participants)
    titled = int(p.retitle_at is not None and _titled(d, p))
    _bump(out, "loom.discussion_turns", named)
    _bump(out, "loom.documents", titled)
    return returned + named + titled > 0


async def _unrecorded(run: SpeakerRun, ns: str, kind: str, page: Sequence[str]) -> list[str]:
    """The addresses of a candidate page the saga neither recorded as `kind` nor holds
    (`_held`)."""
    known = {*await run.values(kind, ns, page), *await _held(run, ns, page)}
    return [u for u in page if u not in known]


async def _deleted_head_residue(
    out: dict[str, int],
    run: SpeakerRun,
    ns: str,
    sel: Mapping[str, tuple[str, ...]],
    page: Sequence[str],
    held: Collection[str],
) -> set[str]:
    """Each deleted head of `page` not held that holds the person's turns or participants,
    or a title due its neutral form, as `_remove_deleted` removes such a head
    (`loom.documents`), unless it is the document the saga recorded `deleted` there, whose
    removal `deleted_residue` counts: a source can write the address again since and
    delete the new document while it still names them, and `deleted_residue` reads that
    one as a write after the removal. The addresses counted."""
    rest = [u for u in page if u not in held]
    if not rest:
        return set()
    removed = {
        u: str(json.loads(v or "{}").get("doc_id") or "")
        for u, v in (await run.values("deleted", ns, rest)).items()
    }
    counted: set[str] = set()
    for uri, d in (await speaker_documents.load_deleted(run.org, ns, rest)).items():
        if removed.get(uri) == d.row.doc_id:
            continue
        p = plan_document(run, ns, d, sel)
        if p is not None and (p.m.turn_ids or p.m.participants or _titled(d, p)):
            _bump(out, "loom.documents", 1)
            counted.add(uri)
    return counted


async def _versions_residue(
    out: dict[str, int],
    run: SpeakerRun,
    ns: str,
    sel: Mapping[str, tuple[str, ...]],
    page: Sequence[str],
) -> None:
    """What a page of `version_pages` still holds, each head judged as a listed one is:
    the person's turns, participants and titles in a live head not recorded `document` or
    held (`_live_residue`), and a deleted head not held that holds their turns,
    participants or title, other than the one recorded `deleted`
    (`_deleted_head_residue`), whatever else the saga recorded there: a later write can
    store a head naming them at an address recorded `erased` or `deleted`, whose own
    counts read only the rows below the head or of the document removed. A document
    recorded under none of those kinds whose head counted nothing is one
    `loom.discussion_turns` more: a stored version below its head names the person, and no
    step recorded it. Each reopens `speaker.rewrite`."""
    recorded = {
        kind: set(await run.values(kind, ns, page)) for kind in ("document", "deleted", "erased")
    }
    held = recorded["held"] = await _held(run, ns, page)
    loaded = await speaker_documents.load_current(
        run.org, ns, [u for u in page if u not in recorded["document"] and u not in held]
    )
    counted: set[str] = set()
    for uri, d in loaded.items():
        if _live_residue(out, run, ns, sel, d, None):
            counted.add(uri)
    counted |= await _deleted_head_residue(
        out, run, ns, sel, [u for u in page if u not in loaded], held
    )
    unrecorded = [u for u in page if not any(u in r for r in recorded.values())]
    _bump(out, "loom.discussion_turns", sum(u not in counted for u in unrecorded))


async def _speaker_residue(run: SpeakerRun) -> dict[str, int]:
    out: dict[str, int] = {}
    # Read again here, under the census's decision settings: a login a step's read missed
    # would be missed by its count too.
    run.code_logins = None
    for ns in run.namespaces:
        sel = await run.selection(ns)
        # A decision mined from documents on two pages is one residue row.
        late: set[MemoryKey] = set()
        async for rows in run.recorded("document", ns):
            docs = _by_key(rows)
            unheld = await _unheld(run, ns, docs)
            for page in pages(unheld):
                for uri, d in (await speaker_documents.load_current(run.org, ns, page)).items():
                    _live_residue(out, run, ns, sel, d, docs[uri])
            below = await speaker_documents.version_heads(run.org, ns, unheld)
            for table, n in (await speaker_documents.version_residue(run.org, ns, below)).items():
                _bump(out, f"versions:{table}", n)
            found = await speaker_decisions.late_edges(run.org, ns, _revisions(docs), _since(run))
            late.update(k for k in found if in_reach(run.scope, k[0]))
        _bump(out, "loom.decision_sources", len(late))
        if not run.mirror(ns):
            async for page in listed_pages(run, ns):
                rest = await _unrecorded(run, ns, "document", page)
                for d in (await speaker_documents.load_current(run.org, ns, rest)).values():
                    _live_residue(out, run, ns, sel, d, None)
        async for page in version_pages(run, ns):
            await _versions_residue(out, run, ns, sel, page)
        async for rows in run.recorded("deleted", ns):
            deleted = _by_key(rows)
            unheld_deleted = {
                u: str(deleted[u].get("doc_id") or "") for u in await _unheld(run, ns, deleted)
            }
            moved = await _moved(run, ns, unheld_deleted)
            removed = {u: doc_id for u, doc_id in unheld_deleted.items() if u not in moved}
            for key, n in (await speaker_documents.deleted_residue(run.org, ns, removed)).items():
                _bump(out, key, n)
            for table, n in (await speaker_documents.version_residue(run.org, ns, moved)).items():
                _bump(out, f"versions:{table}", n)
        if not run.mirror(ns):
            async for page in listed_pages(run, ns):
                held = await _held(run, ns, page)
                await _deleted_head_residue(out, run, ns, sel, page, held)
        async for rows in run.recorded("erased", ns):
            erased = _by_key(rows)
            free = await _unheld(run, ns, erased)
            targets = await _erased_targets(run, ns, erased, free)
            below = {**targets.below, **dict.fromkeys(targets.headless, speaker_documents.HEADLESS)}
            for table, n in (await speaker_documents.version_residue(run.org, ns, below)).items():
                _bump(out, f"versions:{table}", n)
            residue = await speaker_documents.deleted_residue(run.org, ns, targets.gone)
            for key, n in residue.items():
                # The removal record of a document recorded `erased` is
                # `speaker.purge_versions`'s to write, whichever step recorded it, so its
                # absence reopens that step (`versions:loom.documents`), not the rewrite.
                _bump(out, key if key.startswith("versions:") else f"versions:{key}", n)
        if not run.mirror(ns):
            _bump(out, "notes:loom.knowledge_source_rules", await note_residue(run, ns))
    await _decision_residue(run, out)
    from server.erasure.app import speaker_derived  # it imports this module

    for key, n in (await speaker_derived.residue(run)).items():
        _bump(out, key, n)
    from server.erasure.app import speaker_added  # it imports this module

    for key, n in (await speaker_added.residue(run)).items():
        _bump(out, key, n)
    namespaces, spellings = await receipt_scope(run)
    counted = await steps_ledgers.count_speaker_rows(run.org, namespaces, spellings)
    for table, n in counted.items():
        _bump(out, table if table in RECEIPT_TABLES else f"events:{table}", n)
    code = await speaker_code_rows.count_code_rows(
        run.org, run.code_namespaces(), await run.logins()
    )
    for table, n in code.items():
        _bump(out, table, n)
    if run.scope.emails:
        from server.erasure.app.saga_steps import entity_person_residue, scope_entity_keys

        entity_keys = await scope_entity_keys(run.scope.emails)
        reach = entity_reach(run.scope)
        for table, n in (await entity_person_residue(run.org, entity_keys, reach)).items():
            _bump(out, table, n)
    return out


async def _decision_residue(run: SpeakerRun, out: dict[str, int]) -> None:
    """What the recorded decisions still hold, added to `out`: the purged ones' rows,
    DECISION_BATCH keys a read (`speaker_decisions.residue`), then what the recorded kept
    items left (`speaker_decisions.kept_residue`), a page of each namespace at a time: a
    purged decision's, its people clear alone."""
    async for rows in run.recorded("decision", None, limit=DECISION_BATCH):
        keys = [key_of(key) for _kind, _ns, key, _value in rows]
        for key, n in (await speaker_decisions.residue(run.org, keys)).items():
            _bump(out, key, n)
    pkeys = await run.person_keys()
    async for ns, kept, cleared in _kept_pages(run):
        page = [*kept, *cleared]
        for table, n in (
            await speaker_decisions.kept_residue(run.org, ns, page, person_keys=pkeys)
        ).items():
            _bump(out, table, n)


def _titled(d: LoadedDoc, p: Plan) -> bool:
    """Whether a neutral title is still due: the head's title is not the one it gets."""
    if p.retitle_at is None:
        return False
    return d.row.title != speaker_text.NEUTRAL_TITLE.format(p.retitle_at)


async def step_verify(run: SpeakerRun, holder: dict[str, Any]) -> int:
    """The census, once every write that read the entries before `speaker.suppress`, and
    every extraction that read a page before its rewrite, has landed."""
    from server.erasure.app.saga_steps import ErasureResidueError  # it imports this module

    suppressed = _parse_iso(run.detail.get("suppressed_at"))
    if suppressed is not None:
        left = (suppressed + timedelta(seconds=SETTLE_S) - naive_utc_now()).total_seconds()
        if left > 0:
            await asyncio.sleep(left)
    await _wait_for_turns(run, run.detail.get(_LIMITED) or ())
    per_table = await speaker_residue(run)
    holder["per_table"] = per_table
    holder["count"] = sum(per_table.values())
    holder["verified_at"] = datetime.now(UTC).replace(tzinfo=None)
    if holder["count"]:
        raise ErasureResidueError(per_table)
    return 0


SpeakerStep = tuple[str, Callable[[SpeakerRun], Awaitable[int]]]
# Names are stored in steps_completed: renaming one reruns it.
SPEAKER_STEPS: tuple[SpeakerStep, ...] = (
    ("speaker.suppress", step_suppress),
    ("speaker.decisions", step_decisions),
    ("speaker.derived", step_derived),
    ("speaker.added", step_added),
    ("speaker.entities", step_entities),
    ("speaker.rewrite", step_rewrite),
    ("speaker.code_rows", step_code_rows),
    ("speaker.receipts", step_receipts),
    ("speaker.purge_versions", step_purge_versions),
)


async def replay_steps(
    org: str,
    erasure_id: str,
    scope_value: str,
    row: RequestRow,
    steps: Sequence[tuple[str, Any]],
    *,
    discover: bool = False,
) -> None:
    """`steps` of a completed speaker saga again after a restore, under its claim: the
    entries written again, exactly the recorded decisions purged, every recorded head
    rewritten if it holds the person again, the person's code rows stripped again,
    versions below each recorded head purged. With `discover`, the steps run as a first
    run does, the decisions found again: the restore took back the items the saga
    recorded (`replay.replay`)."""
    from server.erasure.app.saga_steps import ErasureStepError
    from server.erasure.store import mutations as erasure_mutations

    async with saga_claim(org, erasure_id):
        run = await start_run(org, erasure_id, scope_value, row, replay=not discover, restored=True)

        async def save() -> None:
            row["detail"] = json.dumps(run.detail, sort_keys=True, separators=(",", ":"))

        run.save = save
        for name, step in steps:
            with erasure_mutations.step_scope(name):
                try:
                    await step(run)
                except Exception as e:  # any step error is reported as that step's
                    raise ErasureStepError(name, e) from e


# ============================================================
# Decisions mined from a held document
# ============================================================


def _meta(d: LoadedDoc) -> ItemMeta:
    return ItemMeta(
        item_id=d.source_uri,
        address=d.source_uri,
        item_type=d.item_type,
        item_time=d.item_time,
        title=d.row.title,
        topic=d.turn_map.topic,
    )


def _item(d: LoadedDoc) -> DiscussionItem:
    return DiscussionItem(_meta(d), d.row.title, d.text, d.turn_map, {})


async def _discussion_head(org: str, namespace: str, source_uri: str) -> bool:
    """Whether the document's head is live and turn-mapped: a meeting, a chat, or a page
    whose map names its blocks' authors."""
    facts = (await document_state.head_facts(org, namespace, [source_uri])).get(source_uri)
    return facts is not None and not facts.deleted and turn_mapped_doc(facts.metadata)


async def after_mined(org: str, namespace: str, source_uri: str) -> int:
    """The decisions just mined from a held turn-mapped document (a meeting, a chat or a
    page whose map names its blocks' authors) that quote a person an entry of the namespace
    keeps out, judged at its head by the entry's match there, and in each version below it a
    decision cites as the release judges them (`_judged_at_head`, not a mirror's): memory is
    not held, so they go now. Those whose current version quotes the person are purged
    (`_reached`): their keys are written on the document's wait row first, and the keys
    that row names already, which an earlier purge left unconfirmed and no read finds
    again, are purged with them. Those only an earlier version or a proposal of which
    quotes them (a change the mining placed onto another document's decision) are kept,
    those versions scrubbed and those proposals deleted (`_keep_quoting`).
    SpeakerPurgeIncomplete when a key is still unconfirmed or a kept decision's change is
    left: the mining try fails, and the next one tries again, as the release does for the
    row's keys. Answers the keys purged: 0, with one keyed read, in a namespace with no
    entry; 0 for a head that is absent, deleted or not turn-mapped, also when the entries
    cannot be read (SuppressionUnreadable only for a turn-mapped head)."""
    try:
        sup = await suppression.suppressor(org, namespace)
    except suppression.SuppressionUnreadable:
        if not await _discussion_head(org, namespace, source_uri):
            return 0
        raise
    if not sup.entries or not await _discussion_head(org, namespace, source_uri):
        return 0
    d = (await speaker_documents.load_current(org, namespace, [source_uri])).get(source_uri)
    if d is None:
        return 0
    address = address_sha256(source_uri)
    hold_ids: tuple[int, ...] | None = None
    # Each entry with the keys it purges, those it keeps changed (`_quoting_earlier`) and
    # the person's turns.
    found: list[tuple[SuppressionEntry, set[MemoryKey], dict[MemoryKey, frozenset[str]], int]] = []
    for hit in sup.hits(_item(d)):
        m = match_turn_map(hit.person, d.turn_map, d.text, selected=hit.selected_for(address))
        if not m.turn_ids:
            continue
        if hold_ids is None:
            held = await legal_holds.held_set(org, namespace)
            hold_ids = (
                ()
                if held.empty()
                else (
                    await legal_holds.held_documents(org, namespace, [source_uri], held=held)
                ).get(source_uri, ())
            )
        if not hold_ids:
            return 0
        se = await speaker_entries.entry(org, namespace, hit.entry_id)
        if se is not None:
            judged = await _judged_at_head(org, namespace, d, m, se, mirror=False)
            reach = _reached(se, judged)
            found.append((se, reach, _quoting_earlier(se, judged, reach), len(m.turn_ids)))
    keys: set[MemoryKey] = set()
    left: set[MemoryKey] = set()
    for se, mine, _quoting, turns in found:
        recorded = await hold_waits.waiting_decision_keys(org, namespace, se.erasure_id, source_uri)
        if mine:
            await hold_waits.record_waits(
                org,
                namespace,
                se.erasure_id,
                "speaker",
                {source_uri: hold_ids or ()},
                reference=se.reference,
                suppression_entry=se.entry_id,
                turns={source_uri: turns},
                source_names={source_uri: d.source_name},
                reopen_done=True,
                decision_keys={source_uri: [key_text(k) for k in mine]},
            )
        if wanted := mine | {key_of(k) for k in recorded}:
            left.update(
                await speaker_decisions.purge(org, sorted(wanted), erasure_id=se.erasure_id)
            )
            keys |= wanted
    changed: set[str] = set()
    for se, _mine, quoting, _turns in found:
        changed |= await _keep_quoting(org, se, {k: q for k, q in quoting.items() if k not in keys})
    if keys or changed:
        await drop_answer_caches(org, {namespace, *(k[0] for k in keys), *changed})
    if left:
        raise SpeakerPurgeIncomplete(f"{len(left)} decisions wait for a purge to finish")
    return len(keys)


def _quoting_earlier(
    se: SuppressionEntry,
    judged: Sequence[speaker_decisions.FoundDecision],
    reach: Collection[MemoryKey],
) -> dict[MemoryKey, frozenset[str]]:
    """The decisions of `judged` in the entry's reach that it does not purge (`reach`) but
    of which a version or a proposal quotes the person, each with those ids."""
    return {
        f.key: f.quoted
        for f in judged
        if f.versioned and f.quoted and f.key not in reach and se.reaches(f.key[0])
    }


async def _keep_quoting(
    org: str, se: SuppressionEntry, quoted: Mapping[MemoryKey, frozenset[str]]
) -> set[str]:
    """The decisions of `quoted` (key -> the ids of its versions and proposals quoting the
    person the entry keeps out) judged over every version and proposal, and each the
    erasure keeps changed as `speaker.decisions` changes one (`_keep`): its earlier
    versions quoting the person scrubbed and its proposals quoting them deleted. One
    judged to purge since the read is the next mining's, which finds it again. Answers
    the namespaces changed."""
    if not quoted:
        return set()
    judged = await speaker_decisions.judge_keys(
        org,
        quoted,
        speaker_decisions.quoted_in(quoted),
        person_keys=(),
        needles=se.person.needles,
    )
    include_naming = bool(se.include_naming_decisions)
    changed: set[str] = set()
    for k, j in sorted(judged.items()):
        if j.purged(include_naming) or not (j.scrub or j.proposals):
            continue
        kept = Kept(k, j.scrub, j.proposals)
        await _keep(org, speaker_text.SPEAKER_ERASURE_ACTOR, kept, frozenset())
        changed.add(k[0])
    return changed


async def _in_reach(
    org: str, namespace: str, d: LoadedDoc, m: DocMatch, se: SuppressionEntry, *, mirror: bool
) -> set[MemoryKey]:
    """The decisions mined from `d` that the entry's erasure purges (`_reached` of
    `_judged_at_head`). One only an earlier version or a proposal quotes stays: the
    mining that stored it changed it (`after_mined`), and `speaker.decisions` one stored
    before the entry."""
    return _reached(se, await _judged_at_head(org, namespace, d, m, se, mirror=mirror))


async def _judged_at_head(
    org: str, namespace: str, d: LoadedDoc, m: DocMatch, se: SuppressionEntry, *, mirror: bool
) -> list[speaker_decisions.FoundDecision]:
    """The decisions mined from `d` that quote or name the person the entry keeps out:
    judged by `m`, the person's turns at the head, and by their turns in the map of each
    version below it a decision cites (`_entry_below_the_head`). One edge read."""
    return await _judged_decisions(
        org,
        namespace,
        se.person,
        at_heads=[(d, m)],
        below={d.source_uri: d.row.revision},
        theirs=_entry_below_the_head(se, mirror),
    )


async def _headless_reach(
    org: str, namespace: str, uri: str, se: SuppressionEntry, *, mirror: bool
) -> set[MemoryKey]:
    """The decisions mined from any version of `uri`, an `erased` document with no head
    left, that the entry's erasure purges (`_reached`)."""
    judged = await _judged_decisions(
        org,
        namespace,
        se.person,
        at_heads=[],
        below={uri: None},
        theirs=_entry_below_the_head(se, mirror),
    )
    return _reached(se, judged)


def _reached(
    se: SuppressionEntry, found: Sequence[speaker_decisions.FoundDecision]
) -> set[MemoryKey]:
    """The keys of `found` the entry's erasure purges: their current version quoting the
    person (naming them too, when it asked), each in a namespace of its reach."""
    include_naming = bool(se.include_naming_decisions)
    return {f.key for f in found if _wanted(f, include_naming) and se.reaches(f.key[0])}


def _entry_below_the_head(se: SuppressionEntry, mirror: bool) -> TurnFilter:
    """The release's judge of a turn in a version below a head, by the entry: a turn
    under a label the entry keeps in a document it narrows, else one tied to the person's
    email, upstream id or Slack id. The entry does not record the labels the preview
    showed, so a name alone below the head never counts; in an included mirror the
    entry's choices, those of the namespace it mirrors, do not apply."""

    def theirs(uri: str, t: Turn, basis: str) -> bool:
        if not mirror and (kept := se.selected_for(address_sha256(uri))) is not None:
            return se.person.selection_key(t.speaker) in kept
        return basis in sm.STRONG_BASES

    return theirs


# ============================================================
# Release runner
# ============================================================


def _release_retitle(se: SuppressionEntry, d: LoadedDoc, *, mirror: bool) -> datetime | None:
    """The time of the neutral title a head gets, as `_retitle` judges it; None: the title
    stays. In a mirror, whose titles no request chose, by `retitle_later` alone."""
    address = address_sha256(d.source_uri)
    if d.item_type in _SLACK_ITEMS or d.turn_map.kind == "chat":
        return None
    if mirror:
        if not se.retitle_later:
            return None
    elif address in se.kept_titles or not (se.retitle_later or address in se.retitled):
        return None
    if text_names_person(f"{d.row.title} {d.turn_map.topic}", se.person.needles) is None:
        return None
    return speaker_text.neutral_title_time(d.turn_map, d.row.ingested_at)


def _release_plan(
    se: SuppressionEntry, d: LoadedDoc, *, mirror: bool, erased: bool
) -> tuple[DocMatch, datetime | None]:
    """What the release changes in a head: the person's turns and participants, and the
    time of a neutral title (None: the title stays). In an included mirror, as
    `plan_document` judges a mirror's document: none is listed, narrowed or given a title
    choice (the entry's choices are those of the namespace it mirrors, by address, and
    leave a copy at the same address alone), and a match by a name alone is none, since
    another person may share the name. In a scope namespace by the entry's choices: the
    entry does not say which documents the preview listed, so a match by a name alone
    counts there, in a held document the saga planned to rewrite, but not in one it
    recorded `erased` (`erased`), whose head held none of the person's selected turns: the
    saga keeps such a head when it names them by a name alone, and so does the release."""
    if mirror:
        m = match_turn_map(se.person, d.turn_map, d.text, selected=None)
    else:
        address = address_sha256(d.source_uri)
        m = match_turn_map(se.person, d.turn_map, d.text, selected=se.selected_for(address))
    if m.basis == "name_only" and (mirror or erased):
        return _NO_MATCH, None
    return m, _release_retitle(se, d, mirror=mirror)


async def erase_released(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[dict[str, Any]],
) -> None:
    """The speaker erasure of documents a released hold kept, each head judged by
    `_release_plan`: their decisions that quote the person purged, a live head that holds
    the person rewritten and the versions below every live head purged, a deleted head
    that holds the person, or the deleted document an `erased` record names, removed for
    good, and every row of a document recorded `erased` with no head left purged. Below
    any other deleted head, such as one written during the hold, one an `erased` record
    does not name, or a mirror's that names the person by a name alone, only the rows go
    (`_release_deleted`). ReleaseLeft for those still held, with a head ClickHouse does
    not hold at its version (`speaker_documents.unpublished_heads`), written again as
    their removal ran, deleted or purged as their rewrite ran, conflicted twice, leaky,
    still holding the person, or with a decision not confirmed purged. Decision
    statements: a short read reports a document erased with the person still stored."""
    with decision_reads():
        await _erase_released(org, namespace, docs, erasure_id=erasure_id, rows=rows)


async def _erase_released(
    org: str,
    namespace: str,
    docs: Sequence[str],
    *,
    erasure_id: str,
    rows: Sequence[dict[str, Any]],
) -> None:
    entry_id = str(rows[0].get("suppression_entry") or "") if rows else ""
    if not entry_id:
        return
    # A mirror holds no entry: its copies are erased by the namespace's it mirrors.
    home = await mirrors.home_of(org, namespace)
    mirror = home != namespace
    se = await speaker_entries.entry(org, home, entry_id)
    if se is None:
        # A namespace erasure removed the entry with the namespace's documents. The keys
        # the rows name may lie in other namespaces of the entry's reach: they still go.
        await _purge_recorded(org, namespace, erasure_id, rows)
        return
    row_of = {str(r["source_uri"]): r for r in rows}
    left: set[str] = set()
    removed: dict[str, frozenset[str]] = {}
    clean: list[str] = []
    headless: list[str] = []
    recorded_erased: set[str] = set()
    for page in pages(list(docs)):
        loaded = await speaker_documents.load_current(org, namespace, page)
        tomb = await speaker_documents.load_deleted(
            org, namespace, [u for u in page if u not in loaded]
        )
        # The saga's `erased` documents: the deleted document a record names goes whole
        # whatever its head holds, and every row of one with no head left goes.
        erased = await speaker_items.values(org, erasure_id, "erased", namespace, page)
        recorded_erased.update(erased)
        held = await legal_holds.held_set(org, namespace)
        newly = await legal_holds.held_documents(
            org, namespace, sorted({*loaded, *tomb}), held=held
        )
        # A head ClickHouse does not hold at its version may hold the person's turns, and
        # the loads answer an older row of its address or none: its row waits as a held
        # one's does, with every row and decision of the address.
        left |= {u for u, ids in newly.items() if ids} | set(
            await speaker_documents.unpublished_heads(org, namespace, page)
        )
        for uri, d in loaded.items():
            if uri in left:
                continue
            m, retitle_at = _release_plan(se, d, mirror=mirror, erased=uri in erased)
            if not await _release_decisions(
                org,
                namespace,
                erasure_id,
                row_of.get(uri),
                await _in_reach(org, namespace, d, m, se, mirror=mirror),
            ):
                left.add(uri)
                continue
            if m.turn_ids or m.participants or retitle_at is not None:
                keys = await _release_rewrite(
                    org,
                    namespace,
                    uri,
                    se,
                    d,
                    m,
                    retitle_at,
                    erasure_id=erasure_id,
                    mirror=mirror,
                    erased=uri in erased,
                )
                if keys is None:
                    left.add(uri)
                    continue
                # The turns the written head left out: one back after it is residue.
                removed[uri] = keys
            clean.append(uri)
        free = {u: d for u, d in tomb.items() if u not in left}
        left |= await _release_deleted(
            org,
            namespace,
            se,
            free,
            held=held,
            erasure_id=erasure_id,
            row_of=row_of,
            erased=erased,
            mirror=mirror,
        )
        for uri in page:
            if uri in loaded or uri in tomb or uri in left:
                continue
            # A document purged whole since: a hold placed after the release leg read its
            # wait keeps it, by the source that row names, as no head names one. Else only
            # the keys its row names are left to purge, and every row of an `erased` one.
            if held.covers(row_of[uri].get("source_name") or None, uri):
                left.add(uri)
            elif not await _release_decisions(
                org,
                namespace,
                erasure_id,
                row_of[uri],
                await _headless_reach(org, namespace, uri, se, mirror=mirror)
                if uri in erased
                else set(),
            ):
                left.add(uri)
            elif uri in erased:
                headless.append(uri)
    below = await speaker_documents.version_heads(
        org, namespace, [u for u in clean if u not in left]
    )
    res = await speaker_documents.purge_older_versions(
        org, namespace, below, pass_id=erasure_id, actor=speaker_text.SPEAKER_ERASURE_ACTOR
    )
    left |= set(res.left)
    left |= await document_residue(
        org,
        namespace,
        se,
        [u for u in clean if u not in left],
        removed,
        mirror=mirror,
        erased=recorded_erased,
    )
    left |= await _release_headless(org, namespace, headless, erasure_id=erasure_id)
    if left:
        raise hold_waits.ReleaseLeft(sorted(left))


async def _release_deleted(
    org: str,
    namespace: str,
    se: SuppressionEntry,
    tomb: Mapping[str, LoadedDoc],
    *,
    held: HeldSet,
    erasure_id: str,
    row_of: Mapping[str, dict[str, Any]],
    erased: Mapping[str, str],
    mirror: bool,
) -> set[str]:
    """The deleted heads of a release page, each of a document that held the person when
    it was held (its wait row says so): their decisions purged, then a head the person is
    to be erased from as `_remove_deleted` judges it (`_release_plan`: their turns, a
    participant, or a title to neutralize), or the deleted document an `erased` record
    names (`_erased_targets`), removed for good with every version. Below any other deleted
    head every row is purged and the head stays, as below a live one: in a mirror one that
    names the person by a name alone, or one written at the address during the hold, which
    is not the document held. Answers the addresses left: a decision not confirmed gone, a
    hold the removal found, a document written at the address after this page was loaded
    (the next try judges it), rows a purge left."""
    left: set[str] = set()
    gone: dict[str, str] = {}
    below: dict[str, int] = {}
    for uri, d in tomb.items():
        m, retitle_at = _release_plan(se, d, mirror=mirror, erased=uri in erased)
        recorded = json.loads(erased.get(uri) or "{}")
        if not await _release_decisions(
            org,
            namespace,
            erasure_id,
            row_of.get(uri),
            await _in_reach(org, namespace, d, m, se, mirror=mirror),
        ):
            left.add(uri)
        elif m.turn_ids or m.participants or retitle_at is not None:
            gone[uri] = d.row.doc_id
        elif recorded.get("deleted") and str(recorded.get("doc_id") or "") == d.row.doc_id:
            gone[uri] = d.row.doc_id
        else:
            below[uri] = d.row.revision
    if gone:
        removal = await speaker_documents.remove_deleted(
            org, namespace, gone, erasure_id=erasure_id, held=held
        )
        # A hold the removal found keeps the document restorable, and a document written at
        # the address since the page was loaded may hold the person: both wait on.
        left |= set(removal.deferred) | set(removal.moved)
        gone = {u: doc_id for u, doc_id in gone.items() if u not in left}
    if gone:
        res = await speaker_documents.purge_deleted(
            org, namespace, gone, erasure_id=erasure_id, actor=speaker_text.SPEAKER_ERASURE_ACTOR
        )
        left |= set(res.left)
        residue = await speaker_documents.deleted_residue(org, namespace, gone)
        if any(residue.values()):
            left |= set(gone) - set(res.done)
    if below:
        kept = await speaker_documents.purge_older_versions(
            org, namespace, below, pass_id=erasure_id, actor=speaker_text.SPEAKER_ERASURE_ACTOR
        )
        left |= set(kept.left)
        if any((await speaker_documents.version_residue(org, namespace, below)).values()):
            left |= set(below) - set(kept.done)
    return left


async def _release_headless(
    org: str, namespace: str, uris: Sequence[str], *, erasure_id: str
) -> set[str]:
    """Every row of the released `erased` documents with no head left, as
    `speaker.purge_versions` purges them: the addresses left, all of them while any row
    remains."""
    if not uris:
        return set()
    res = await speaker_documents.purge_headless(
        org, namespace, uris, pass_id=erasure_id, actor=speaker_text.SPEAKER_ERASURE_ACTOR
    )
    residue = await speaker_documents.erased_residue(org, namespace, uris)
    return set(uris) if res.left or any(residue.values()) else set()


async def _release_rewrite(
    org: str,
    namespace: str,
    uri: str,
    se: SuppressionEntry,
    d: LoadedDoc,
    m: DocMatch,
    retitle_at: datetime | None,
    *,
    erasure_id: str,
    mirror: bool,
    erased: bool,
) -> frozenset[str] | None:
    """The release's rewrite of the live head `d` as `_release_plan` judged it (`m`,
    `retitle_at`), and once more over the head written since its load on a conflict
    (`_release_again`): the keys of the turns the written head left out, or None when it
    conflicted twice, leaked, found no live head left or found a hold covering the head
    written since."""
    keys = frozenset(sm.removed_turn_keys(d.turn_map, d.text, m.turn_ids))
    r = await speaker_documents.rewrite_document(
        org,
        namespace,
        d,
        m,
        retitle_at,
        erasure_id=erasure_id,
        actor=speaker_text.SPEAKER_ERASURE_ACTOR,
    )
    if r.conflict:
        r, keys = await _release_again(
            org, namespace, uri, se, erasure_id, mirror=mirror, erased=erased
        )
    if r.conflict or r.leaked:
        return None
    return keys


async def _release_again(
    org: str,
    namespace: str,
    uri: str,
    se: SuppressionEntry,
    erasure_id: str,
    *,
    mirror: bool,
    erased: bool,
) -> tuple[Rewritten, frozenset[str]]:
    """The release's rewrite once more over the head written since its load, judged anew
    (`_release_plan`): what it wrote, and the keys of the turns it removed (none when the
    fresh head holds nothing of the person, so a passage the first head held by a stronger
    key is not residue in a head that names them by a name alone). A conflict when no live
    head is left (a deleted one, or none, is the next try's to judge), and when a hold
    covers the fresh head, read again after the load and before the head is judged."""
    fresh = (await speaker_documents.load_current(org, namespace, [uri])).get(uri)
    if fresh is None:
        # Deleted since the load, or purged whole: the next try judges what is there.
        return Rewritten(False, True, 0, 0, 0, False), frozenset()
    if (await legal_holds.held_documents(org, namespace, [uri])).get(uri):
        # A hold covers the head written since: the row waits, as a held one of the page.
        return Rewritten(False, True, fresh.row.revision, 0, 0, False), frozenset()
    m, retitle_at = _release_plan(se, fresh, mirror=mirror, erased=erased)
    if not (m.turn_ids or m.participants or retitle_at is not None):
        return Rewritten(False, False, fresh.row.revision, 0, 0, False), frozenset()
    r = await speaker_documents.rewrite_document(
        org,
        namespace,
        fresh,
        m,
        retitle_at,
        erasure_id=erasure_id,
        actor=speaker_text.SPEAKER_ERASURE_ACTOR,
    )
    return r, frozenset(sm.removed_turn_keys(fresh.turn_map, fresh.text, m.turn_ids))


async def _release_decisions(
    org: str, namespace: str, erasure_id: str, row: dict[str, Any] | None, found: set[MemoryKey]
) -> bool:
    """The decisions of a released document purged before the release purges its
    versions: `found`, those a read finds (`_in_reach` for a document with a head,
    `_headless_reach` for an `erased` one with none), and those its wait row names, which a
    purge before left unconfirmed (their heads gone, so no read finds them). The found keys
    are written on the row before the purge. Whether every one was confirmed: until then
    the caller keeps the text and the row waits."""
    if row is not None:
        await hold_waits.note_decision_keys(row, [key_text(k) for k in found])
    return not await _purge_keys(org, namespace, found | _recorded(row), erasure_id=erasure_id)


def _recorded(row: Mapping[str, Any] | None) -> set[MemoryKey]:
    """The decision keys a wait row names."""
    return {key_of(k) for k in row.get("decision_keys") or ()} if row is not None else set()


async def _purge_keys(
    org: str, namespace: str, keys: set[MemoryKey], *, erasure_id: str
) -> set[MemoryKey]:
    """`keys` purged and the cached answers of their namespaces dropped: the keys still
    unconfirmed."""
    if not keys:
        return set()
    left = await speaker_decisions.purge(org, sorted(keys), erasure_id=erasure_id)
    await drop_answer_caches(org, {namespace, *(k[0] for k in keys)})
    return set(left)


async def _purge_recorded(
    org: str, namespace: str, erasure_id: str, rows: Sequence[Mapping[str, Any]]
) -> None:
    """The decision keys `rows` name purged. ReleaseLeft naming each row a key of which is
    still unconfirmed."""
    by_uri = {str(r["source_uri"]): _recorded(r) for r in rows}
    keys: set[MemoryKey] = set().union(*by_uri.values())
    if left := await _purge_keys(org, namespace, keys, erasure_id=erasure_id):
        raise hold_waits.ReleaseLeft(sorted(u for u, ks in by_uri.items() if ks & left))


async def document_residue(
    org: str,
    namespace: str,
    se: SuppressionEntry,
    uris: Sequence[str],
    removed: Mapping[str, frozenset[str]],
    *,
    mirror: bool,
    erased: Collection[str] = (),
) -> set[str]:
    """The addresses of `uris` whose head still holds the person as the release judges it
    (`_release_plan`: a turn, a participant, a title; `erased` the addresses the saga
    recorded `erased`), or a removed turn's hash, or a row below its head."""
    out: set[str] = set()
    for page in pages(list(uris)):
        loaded = await speaker_documents.load_current(org, namespace, page)
        for uri, d in loaded.items():
            m, retitle_at = _release_plan(se, d, mirror=mirror, erased=uri in erased)
            if m.turn_ids or m.participants or retitle_at is not None:
                out.add(uri)
                continue
            gone = removed.get(uri, frozenset())
            if gone and any(_turn_key(d, t) in gone for t in d.turn_map.turns):
                out.add(uri)
        below = await speaker_documents.version_heads(
            org, namespace, [u for u in loaded if u not in out]
        )
        if below:
            by_table = await speaker_documents.version_residue(org, namespace, below)
            if any(by_table.values()):
                out |= set(below)
    return out


# ============================================================
# Removal requests an erasure answers
# ============================================================


async def after_saga(org: str, erasure_id: str) -> None:
    """A completed speaker saga, its completed row written, resolves the removal requests
    taken for it, or records on them that it completed while documents wait on a legal
    hold (`removal_requests.after_saga`). The saga stays completed whatever this does."""
    try:
        await removal_requests.after_saga(org, erasure_id)
    except Exception as e:  # noqa: BLE001 — a completed erasure never fails on its request
        log.warning("erasure %s: removal requests not finished: %s", erasure_id, type(e).__name__)
        degradations.partial("erasure", "removal_request_unfinished", e)


async def after_abandoned(org: str, erasure_id: str) -> None:
    """A speaker saga the recovery worker abandoned hands the removal requests taken for
    it back to their assignees (`removal_requests.after_abandoned`). The abandonment
    stands whatever this does."""
    try:
        handed = await removal_requests.after_abandoned(org, erasure_id)
    except Exception as e:  # noqa: BLE001 — the abandonment is recorded whatever its requests do
        log.warning(
            "erasure %s: removal requests not handed back: %s", erasure_id, type(e).__name__
        )
        pass_context.note_failure(e, "erasure.removal_requests")
        return
    if handed:
        log.info("erasure %s abandoned: %d removal requests handed back", erasure_id, handed)


hold_waits.RELEASE_RUNNERS["speaker"] = hold_waits.ReleaseRunner(
    run=erase_released, finished=removal_requests.after_waits_done
)
