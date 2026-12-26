"""The worker of each vector class with a shared graph table
(`server/memory/workers/class_vector_index.py`), run as its registry row starts it.

A defect these fail on: a row whose pass builds another class's index, a pass recorded
under another worker's name, a pass that found no work and is not marked idle, a pass
with work that is, and a row named otherwise than the class's index spec names its worker.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.core.vectors.index import classes
from server.memory.workers import class_vector_index
from server.workers import pass_context, registry
from server.workers.status import get_registry


@pytest.fixture(autouse=True)
def _fresh_registry() -> Iterator[None]:
    get_registry().reset()
    yield
    get_registry().reset()


def _recorded() -> dict[str, dict[str, int]]:
    """The last outcome of every worker that recorded a pass."""
    return {name: row["last_outcome"] for name, row in get_registry().snapshot().items()}


@pytest.mark.parametrize(
    ("worker", "cls"),
    [
        ("code_vector_index", "code"),
        ("conversations_vector_index", "conversations"),
        ("entities_vector_index", "entities"),
        ("tracker_vector_index", "tracker"),
        ("other_vector_index", "other"),
    ],
)
async def test_a_class_row_builds_its_own_class_under_its_own_name(
    worker: str, cls: classes.VectorClass, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row's pass builds another class's index, when its outcome is not
    returned or is recorded under another worker's name, when a pass that found no work is
    not marked idle or one with work is, or when the row's name is not the worker the
    class's index spec names."""
    (row,) = [w for w in registry._WORKERS if w.name == worker]
    assert classes.CLASS_INDEXES[cls].worker == worker
    spec = registry._spec_for(row)
    asked: list[str] = []
    outcomes = iter([{"ready": 1}, {}])

    async def run_once(of: str) -> dict[str, int]:
        asked.append(of)
        return next(outcomes)

    monkeypatch.setattr(class_vector_index, "run_once", run_once)

    async def supervised() -> tuple[object, pass_context.PassContext]:
        # As the supervisor runs a pass: its context is bound under the spec's name, and
        # keeps the outcome only of a pass recorded under that name.
        ctx = pass_context.begin(spec.name)
        try:
            return await spec.pass_callable(), ctx
        finally:
            pass_context.clear()

    done, ctx = await supervised()
    assert asked == [cls]
    assert done == {"ready": 1}
    assert _recorded() == {worker: {"ready": 1}}
    assert (ctx.outcome, ctx.idle) == ({"ready": 1}, False)

    done, ctx = await supervised()
    assert asked == [cls, cls]
    assert done == {}
    assert _recorded() == {worker: {}}
    assert (ctx.outcome, ctx.idle) == ({}, True)
