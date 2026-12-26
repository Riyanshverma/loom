"""`code.bisect_candidates` over the tracker contract database (`_tracker_contract_db.py`)
and the link tables, called in this process.

The public widgets issue 1 can blame merged PR 41, which no stored document holds, with a
tracker `caused_by` edge (`bisect_world`; `edgeless_world` holds no edge). A code namespace
is bound to the public tracker namespace, and `caused_by` is a `strong` relation, so a
person's declared `caused_by` link is strong. `blame` writes such a link from issue 1 to
PR 41, owned by a document of a namespace; `verdict` syncs issue 1 into `pub` through a
source whose profile reads a verdict block naming PR 41, by a given author; `answer` is
the bisect of issue 1 as a caller who reads the code namespace, the tracker namespace
and `pub`, plus `also`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._tracker_contract_db import TrackerContractDb, doc_id

ISSUE = 1
PR = 41
ISSUE_URL = f"https://example.com/issues/{ISSUE}"
PR_URL = f"https://code.example.com/acme/widgets/pull/{PR}"
CODE_NS = "code-widgets"
PERSON = "person:ada"


def _merged_pr(ch_client: Any, db: TrackerContractDb, *, edge: bool) -> None:
    """PR 41, merged two days before issue 1 was opened, and with `edge` issue 1's
    `caused_by` edge to it."""
    ref = f"acme/widgets#{PR}"
    now = datetime.now(UTC).replace(microsecond=0)
    merged = now - timedelta(days=2)
    ch_client.insert(
        f"{db.database}.github_prs",
        [
            [
                doc_id("github_pr", ref),
                ref,
                PR,
                PR,
                PR_URL,
                "Change the widget reader",
                0,
                1,
                merged,
                merged,
                merged,
            ]
        ],
        column_names=[
            "id",
            "source_id",
            "number",
            "pr_number",
            "url",
            "title",
            "is_private",
            "is_merged",
            "created_at",
            "updated_at",
            "closed_at",
        ],
    )
    if not edge:
        return
    ch_client.insert(
        f"{db.database}.edges",
        [
            [
                "caused_by",
                "github_issue",
                "github_pr",
                doc_id("github_issue", f"acme/widgets#{ISSUE}"),
                doc_id("github_pr", ref),
                now,
            ]
        ],
        column_names=["rel_type", "from_type", "to_type", "from_id", "to_id", "created_at"],
    )


@pytest.fixture
def bisect_world(
    tracker_contract_db: TrackerContractDb, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> TrackerContractDb:
    """The contract database with PR 41 and its edge, the code namespace bound to the
    public tracker namespace, the link tables open and `caused_by` a strong relation."""
    return _world(tracker_contract_db, ch_client, monkeypatch, edge=True)


@pytest.fixture
def edgeless_world(
    tracker_contract_db: TrackerContractDb, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> TrackerContractDb:
    """`bisect_world` without the edge: only a link can name PR 41."""
    return _world(tracker_contract_db, ch_client, monkeypatch, edge=False)


def _world(
    db: TrackerContractDb, ch_client: Any, monkeypatch: pytest.MonkeyPatch, *, edge: bool
) -> TrackerContractDb:
    from server.code.app import bisect_causes
    from server.identity.domain import relations
    from server.identity.domain.relations import RelationDef
    from server.knowledge.app import item_links_write
    from server.tracker.app import binding
    from server.tracker.store.source import reset_cache_for_tests

    _merged_pr(ch_client, db, edge=edge)
    reset_cache_for_tests()

    async def opened(*_: Any) -> bool:
        return True

    async def bound(org: str, code_ns: str, **_: Any) -> str:
        return db.public if (org, code_ns) == (db.org, CODE_NS) else ""

    async def registry(org: str, namespace: str) -> Any:
        return relations.index(
            [RelationDef("caused_by", inverse="causes", authority_class="strong")]
        )

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_write, "load_relations", registry)
    monkeypatch.setattr(bisect_causes, "fleet_at_cached", opened)
    monkeypatch.setattr(binding, "authorized_tracker_namespace", bound)
    return db


async def blame(db: TrackerContractDb, namespace: str) -> None:
    """A document in `namespace` that states, as a person, that PR 41 caused issue 1."""
    from server.knowledge.app.item_links_write import assert_links
    from server.knowledge.domain.addresses import canonical
    from server.knowledge.domain.item_links import (
        Authority,
        Basis,
        ItemRef,
        LinkAssertion,
        Writer,
    )
    from tests.integration._mirrored_copy import document

    owner = f"notes/issue-{ISSUE}.md"
    await document(db.org, namespace, owner, "PR 41 broke the widget reader", title="Notes")
    link = LinkAssertion(
        "caused_by",
        canonical(ISSUE_URL),
        canonical(PR_URL),
        Basis.DECLARED,
        Authority.STRONG,
        PERSON,
    )
    writer = Writer(actor="ada@example.com", source_class="user", user_id="ada@example.com")
    await assert_links(
        ItemRef(db.org, namespace, owner, 1), [link], asserters=PERSON, writer=writer
    )


# A source of `pub` whose profile reads a verdict block naming the pull request that
# caused an issue: a `caused_by` link, strong only from TRIAGE, whom a trust entry names.
SOURCE = "issues"
TRIAGE, REVIEW = "triage-bot@example.com", "review-bot@example.com"
VERDICTS = {
    "extractors": [
        {
            "id": "pr_refs",
            "pattern": r"\bPR-(?P<number>[0-9]{1,6})\b",
            "address": {
                "template": "https://code.example.com/acme/widgets/pull/{number}",
                "context": "none",
            },
            "output": [{"type": "link", "relation": "references"}],
        }
    ],
    "blocks": [
        {
            "id": "verdict",
            "version": 1,
            "marker": "verdict",
            "format": "kv",
            "fields": {
                "caused_by": {
                    "type": "keyword",
                    "link": {"relation": "caused_by", "extractor": "pr_refs"},
                }
            },
            # The issue is no thread, so its block's author is the item's own, known
            # by name alone: a `name:` entry lists it, an email entry never matches.
            "authors": [f"name:{TRIAGE}", f"name:{REVIEW}"],
        }
    ],
    "trust": [
        {"id": "verdict_bot", "rule": "block:verdict", "field": "caused_by", "author": TRIAGE}
    ],
}


async def verdict(db: TrackerContractDb, ch_client: Any, author: str) -> None:
    """Issue 1 synced into `pub` by a source with the `VERDICTS` profile, its text holding
    a verdict block by `author` that names PR 41 as the cause, and its links derived."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.knowledge.app import item_links_write, source_profile
    from server.knowledge.app.document_effects import WriteContext
    from server.knowledge.domain.source_fields import AUTHOR_KEY
    from server.knowledge.domain.source_profile import SourceProfile
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as sources_store
    from server.knowledge.store.documents import DocumentRow
    from server.operations.base import Role
    from tests.integration._mirrored_copy import document
    from tests.integration._sources import seed_source

    seed_source(ch_client, db.org, "pub", SOURCE)
    src = await sources_store.get_source(db.org, "pub", SOURCE)
    assert src is not None
    admin = AuthInfo(
        subject="ops@example.com",
        org=db.org,
        namespaces=("pub",),
        roles=(Role.ADMIN,),
        is_service_account=True,
    )
    before = current_auth()
    set_current_auth(admin)
    try:
        await source_profile.apply(src, SourceProfile.model_validate(VERDICTS))
    finally:
        set_current_auth(before)
    row = await document(
        db.org,
        "pub",
        ISSUE_URL,
        f"Widget crash\n\n```verdict\ncaused_by: PR-{PR}\n```\n",
        title="Widget crash",
        tags=(f"source:{SOURCE}",),
        actor=SYNC_WORKER_ACTOR,
        metadata={AUTHOR_KEY: author},
        source_class="imported",
        user_id=author,
    )
    stored = DocumentRow.model_validate(row)
    await item_links_write.on_wave(
        [WriteContext(db.org, "pub", ISSUE_URL, "test", SYNC_WORKER_ACTOR, None, stored)]
    )


async def answer(db: TrackerContractDb, *also: str) -> dict[str, Any]:
    """The bisect of issue 1, as a viewer of the code namespace, the public tracker
    namespace, `pub` and `also`, without its trace id."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.api.models_history import CodeBisectCandidatesInput
    from server.code.app.bisect import handle_code_bisect_candidates
    from server.operations.base import Role

    caller = AuthInfo(
        subject="bo@example.com",
        org=db.org,
        namespaces=(CODE_NS, db.public, "pub", *also),
        roles=(Role.VIEWER,),
        is_service_account=True,
    )
    # Bound as a transport binds a request's caller, which forgets what the caller before
    # resolved: the namespaces a caller fans out to are kept for its request.
    before = current_auth()
    set_current_auth(caller)
    try:
        out = await handle_code_bisect_candidates(
            CodeBisectCandidatesInput(org=db.org, namespace=CODE_NS, issue_number=ISSUE)
        )
    finally:
        set_current_auth(before)
    return out.model_dump(mode="json", exclude={"trace_run_id"})
