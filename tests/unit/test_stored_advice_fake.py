"""The stored-advice fake holds a body as the table does, through JSON, dates its rows on
the test's clock, and takes every parameter the real store and leases require."""

from __future__ import annotations

import dataclasses
import inspect
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest

from server.core import leases
from server.memory.app import stored_advice
from tests.unit.clock_fake import ManualClock
from tests.unit.stored_advice_fake import StoredAdvice

KEY = stored_advice.AdviceKey("o", "ns", "kind/1", "", 86400)


@pytest.mark.asyncio
async def test_a_body_reads_back_through_json_dated_on_the_clock() -> None:
    clock = ManualClock(t=100.0)
    fake = StoredAdvice(clock)
    fake.put(KEY, 40, {"codes": ("a", "b")})
    clock.advance(10)
    found = await fake.read(KEY)
    assert found is not None
    at, body = found
    assert body == {"codes": ["a", "b"]} and fake.at(0) - at == timedelta(seconds=50)
    body["codes"].append("c")  # a reader's change is not stored
    assert await fake.read(KEY) == (at, {"codes": ["a", "b"]})
    assert await fake.read(dataclasses.replace(KEY, agent="bot")) is None
    assert fake.reads == 3


def test_the_fake_takes_every_parameter_the_real_calls_require(
    _no_stored_advice: tuple[Callable[..., Any], Callable[..., Any]],
) -> None:
    real_read, real_write = _no_stored_advice
    pairs = [
        (real_read, StoredAdvice.read),
        (real_write, StoredAdvice.write),
        (leases.take, StoredAdvice.take),
        (leases.release_shielded, StoredAdvice.release_shielded),
    ]
    for real, fake in pairs:
        required = [
            name
            for name, p in inspect.signature(real).parameters.items()
            if p.default is inspect.Parameter.empty
        ]
        assert list(inspect.signature(fake).parameters)[1:] == required, real.__name__
