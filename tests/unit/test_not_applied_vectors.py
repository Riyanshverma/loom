"""Every Loom SDK checks a 2xx answer against the op's `APPLIED_FIELDS` row by one rule,
held to `sdk/testdata/not_applied_vectors.json`: this runs the Python side of it, the
missing fields and the error built from them, vector by vector. The TypeScript, Ruby, Rust
and Go suites read the same file."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom import NotAppliedError, OlderReplicaError
from loom._not_applied import GUARD_FIELD, audience_sent, missing_fields, not_applied_error
from loom.ops import APPLIED_FIELDS

VECTORS = Path(__file__).resolve().parents[2] / "sdk" / "testdata" / "not_applied_vectors.json"
VECTOR_KEYS = {"name", "op", "read_only", "applied", "payload", "headers", "answer", "raises"}
RAISES_KEYS = {"fields", "stored", "message"}


def _file() -> dict[str, Any]:
    # A missing file fails collection: every SDK's check is held to this one file.
    loaded: dict[str, Any] = json.loads(VECTORS.read_text(encoding="utf-8"))
    return loaded


def _vectors() -> list[dict[str, Any]]:
    return list(_file()["vectors"])


def test_the_file_is_well_formed() -> None:
    file = _file()
    assert file["description"] and file["vectors"]
    names = [v["name"] for v in file["vectors"]]
    assert len(names) == len(set(names)), "a vector name repeats"
    for vector in file["vectors"]:
        assert set(vector) == VECTOR_KEYS, vector["name"]
        raises = vector["raises"]
        assert raises is None or {"fields", "stored"} <= set(raises) <= RAISES_KEYS, vector["name"]


@pytest.mark.parametrize("vector", _vectors(), ids=lambda v: str(v["name"]))
def test_each_vector_gives_its_outcome(vector: dict[str, Any]) -> None:
    # A null row is the op's row in the generated table, as a call checks it.
    applied = vector["applied"]
    missing = missing_fields(
        APPLIED_FIELDS.get(vector["op"], {}) if applied is None else applied,
        vector["payload"],
        vector["answer"],
        audience_header=audience_sent(vector["headers"]),
    )
    names = [f.removeprefix("entries[].") for f in missing]
    raises = vector["raises"]
    if raises is None:
        assert names == []
        return
    assert names == raises["fields"]
    err = not_applied_error(vector["op"], names, stored=not vector["read_only"])
    assert (err.fields, err.stored) == (tuple(raises["fields"]), raises["stored"])
    assert (err.category, err.retryable) == ("dependency", not raises["stored"])
    if GUARD_FIELD in names:
        assert type(err) is OlderReplicaError
    else:
        assert type(err) is NotAppliedError
    if "message" in raises:
        assert str(err) == raises["message"]
