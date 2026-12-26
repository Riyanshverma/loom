"""A proposed live operation is a private review candidate: only a namespace's
administrators list or review it, and this build refuses its promote as a rolling
upgrade's, since a later build approves it into a live source's spec."""

from __future__ import annotations

import pytest

from server.core.errors import OverloadedError
from server.memory.api.models_learnings import LearningsReviewInput
from server.memory.app import learnings
from server.memory.domain.definitions import LIVE_OPERATION_DRAFT_KIND, PRIVATE_CANDIDATE_KINDS


def test_a_proposed_live_operation_is_a_private_candidate() -> None:
    assert LIVE_OPERATION_DRAFT_KIND in PRIVATE_CANDIDATE_KINDS


async def test_its_promote_is_refused_until_a_later_build_serves_it() -> None:
    review = LearningsReviewInput(
        org="acme", namespace="team", candidate_id="c1", decision="promote"
    )
    row = {"source_kind": LIVE_OPERATION_DRAFT_KIND, "value": "SELECT 1"}
    with pytest.raises(OverloadedError) as refused:
        await learnings._promote(review, row, [], agent_rule=False, uncertain=None)
    assert refused.value.status_code == 503
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
