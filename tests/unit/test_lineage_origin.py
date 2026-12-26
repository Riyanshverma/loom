"""Where a mined decision's words were said (`lineage.origin_of`), per stored item type,
before and after every live server serves the email and issue origins."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.domain import lineage

_ITEMS: dict[str, dict[str, Any]] = {
    "meeting_transcript": {"ingested_format": "transcript"},
    "slack_thread": {"source_kind": "slack", "source_item_type": "slack_thread"},
    "slack_channel_day": {"source_kind": "slack", "source_item_type": "slack_channel_day"},
    "issue_thread": {"source_kind": "github", "source_item_type": "issue_thread"},
    "email_thread": {"source_kind": "imap", "source_item_type": "email_thread"},
    "pr_description": {"source_kind": "pr", "source_item_type": "pr_description"},
    "other_document": {"ingested_format": "markdown"},
}


@pytest.mark.parametrize(
    ("item", "narrow", "wide"),
    [
        ("meeting_transcript", "meeting", "meeting"),
        ("slack_thread", "chat", "chat"),
        ("slack_channel_day", "chat", "chat"),
        ("issue_thread", "chat", "issue"),
        ("email_thread", "chat", "email"),
        ("pr_description", "document", "document"),
        ("other_document", "document", "document"),
    ],
)
def test_the_origin_of_each_item_type(item: str, narrow: str, wide: str) -> None:
    md = _ITEMS[item]
    assert lineage.origin_of(md, widened=False) == narrow
    assert lineage.origin_of(md, widened=True) == wide


def test_every_origin_is_one_the_closed_list_holds() -> None:
    for md in _ITEMS.values():
        for widened in (False, True):
            assert lineage.origin_of(md, widened=widened) in lineage.ORIGINS
    assert set(lineage.DISCUSSION_ORIGINS) < set(lineage.ORIGINS)
