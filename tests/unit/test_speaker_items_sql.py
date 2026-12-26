"""The preview record's key read (`speaker_items.preview_keys`), its rollout gate's reads
(`preview_holds`, `preview_holds_copies`) and a page of its rows (`items_page`), run as
real SQL on clickhouse-local: the keys a record holds as a kind in any namespace, with
states left out none recorded in one of them, with a flag left out none whose value sets
it, and with a flag only those whose value sets it; whether a record holds a row whose
value is of a kind asked, with a flag only one whose value sets it, and whether it holds
a copy under one of the mirrors asked; and a page of the namespaces asked alone.

A defect these fail on: a key of another kind or another record answered, a key recorded
in a state left out, with the flag left out or without the flag asked answered, a row
without the flag asked or of another namespace held, or a copy of another record or
another mirror, or a row of another kind in the copies' state, found, or a page that
reads a namespace not asked, every one when none is."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.erasure.store import speaker_items
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
PREVIEW = "6b0b2f4e-8a51-4f0e-9c3d-2e7a1b5c9d40"
OTHER = "0d4e9a77-35c2-4b1f-8e60-7f2c1a9b3e58"


def _row(preview: str, kind: str, ns: str, key: str, state: str, **extra: object) -> str:
    value = speaker_items.dumps({"kind": "document", "state": state, **extra})
    return f"('{ORG}', '{preview}', '{kind}', '{ns}', '{key}', '{value}', now(), 1)"


def _record(tmp_path: Path, *rows: str) -> KeptCH:
    return KeptCH(
        tmp_path,
        ddl("speaker_erasure_items"),
        "INSERT INTO loom.speaker_erasure_items"
        " (org, erasure_id, kind, namespace, key, value, requested_at, version) VALUES "
        + ", ".join(rows),
    )


async def test_the_keys_a_record_holds_leave_out_the_states_asked(tmp_path: Path) -> None:
    derived = speaker_items.PREVIEW_DERIVED
    ch = _record(
        tmp_path,
        _row(PREVIEW, derived, "eng", "kept", "kept"),
        _row(PREVIEW, derived, "eng", "copies", "mirrored"),
        _row(PREVIEW, derived, "eng", "hidden", "per_item"),
        _row(PREVIEW, derived, "ops", "listed", "listed"),
        _row(PREVIEW, speaker_items.PREVIEW_DOC, "eng", "item", "listed"),
        _row(OTHER, derived, "eng", "elsewhere", "kept"),
    )
    keys = ["kept", "copies", "hidden", "listed", "item", "elsewhere", "absent"]
    found = await speaker_items.preview_keys(ORG, PREVIEW, derived, keys, ch=ch)  # type: ignore[arg-type]
    assert found == {"kept", "copies", "hidden", "listed"}
    left = await speaker_items.preview_keys(
        ORG,
        PREVIEW,
        derived,
        keys,
        except_states=("per_item", "mirrored"),
        ch=ch,  # type: ignore[arg-type]
    )
    assert left == {"kept", "listed"}
    one = await speaker_items.preview_keys(
        ORG,
        PREVIEW,
        derived,
        keys,
        except_states=("mirrored",),
        ch=ch,  # type: ignore[arg-type]
    )
    assert one == {"kept", "hidden", "listed"}


async def test_the_keys_a_record_holds_with_a_flag_set(tmp_path: Path) -> None:
    derived = speaker_items.PREVIEW_DERIVED
    ch = _record(
        tmp_path,
        _row(PREVIEW, derived, "eng", "hidden", "per_item", per_item=True),
        _row(PREVIEW, derived, "eng", "shown", "listed", per_item=True),
        _row(PREVIEW, derived, "eng", "plain", "listed"),
        _row(PREVIEW, derived, "eng", "unset", "listed", per_item=False),
        _row(PREVIEW, derived, "eng", "kept", "kept"),
        _row(PREVIEW, derived, "eng", "flagged", "kept", per_item=True),
        _row(OTHER, derived, "eng", "elsewhere", "listed", per_item=True),
    )
    keys = ["hidden", "shown", "plain", "unset", "kept", "flagged", "elsewhere"]
    found = await speaker_items.preview_keys(ORG, PREVIEW, derived, keys, flag="per_item", ch=ch)  # type: ignore[arg-type]
    assert found == {"hidden", "shown", "flagged"}
    left = await speaker_items.preview_keys(
        ORG,
        PREVIEW,
        derived,
        keys,
        except_flag="per_item",
        ch=ch,  # type: ignore[arg-type]
    )
    assert left == {"plain", "unset", "kept"}
    both = await speaker_items.preview_keys(
        ORG,
        PREVIEW,
        derived,
        keys,
        except_states=("listed",),
        except_flag="per_item",
        ch=ch,  # type: ignore[arg-type]
    )
    assert both == {"kept"}  # in no state left out, without the flag


async def test_a_record_holds_a_copy_by_its_state_on_a_document_row_of_a_mirror(
    tmp_path: Path,
) -> None:
    mirror, other = "acl-0123456789abcdef01234567", "acl-76543210fedcba9876543210"
    state = speaker_items.MIRROR_STATE
    ch = _record(
        tmp_path,
        _row(PREVIEW, speaker_items.PREVIEW_DOC, mirror, "item", "listed"),
        _row(PREVIEW, speaker_items.PREVIEW_DERIVED, mirror, "row", state),
        _row(OTHER, speaker_items.PREVIEW_DOC, mirror, "drive://acme/copy", state),
    )

    async def holds(preview: str, mirrors: list[str]) -> bool:
        return await speaker_items.preview_holds_copies(ORG, preview, mirrors, ch=ch)  # type: ignore[arg-type]

    assert not await holds(PREVIEW, [mirror, other])
    assert await holds(OTHER, [other, mirror])
    assert not await holds(OTHER, [other])  # a copy behind a line the request leaves
    assert not await holds(OTHER, [])


async def test_a_record_holds_a_row_of_a_kind_asked_with_a_flag_set(tmp_path: Path) -> None:
    derived = speaker_items.PREVIEW_DERIVED
    ch = _record(
        tmp_path,
        _row(PREVIEW, derived, "eng", "plain", "listed"),
        _row(PREVIEW, derived, "eng", "unset", "listed", per_item=False),
        _row(PREVIEW, derived, "ops", "hidden", "per_item", per_item=True),
        _row(OTHER, derived, "support", "elsewhere", "listed", per_item=True),
    )

    async def holds(nss: list[str], kinds: tuple[str, ...] = ("document",), flag: str = "") -> bool:
        return await speaker_items.preview_holds(
            ORG, PREVIEW, derived, nss, kinds, flag=flag, ch=ch
        )

    assert await holds(["eng"])
    assert not await holds(["eng"], flag="per_item")  # unset, or set false
    assert await holds(["eng", "ops"], flag="per_item")
    assert not await holds(["ops"], ("memory",), flag="per_item")  # a value of another kind
    assert not await holds(["support"], flag="per_item")  # another record's


async def test_a_page_of_items_reads_the_namespaces_asked_alone(tmp_path: Path) -> None:
    doc = speaker_items.PREVIEW_DOC
    mirror = "acl-0123456789abcdef01234567"
    ch = _record(
        tmp_path,
        _row(PREVIEW, doc, mirror, "drive://acme/copy", speaker_items.MIRROR_STATE),
        _row(PREVIEW, doc, "eng", "a", "listed"),
        _row(PREVIEW, doc, "eng", "b", "listed"),
        _row(PREVIEW, doc, "legal", "x", "listed"),
        _row(PREVIEW, doc, "ops", "c", "listed"),
        _row(OTHER, doc, "eng", "z", "listed"),
    )

    async def page(
        after: tuple[str, str] | None, limit: int, nss: tuple[str, ...] | None = None
    ) -> list[tuple[str, str]]:
        rows = await speaker_items.items_page(
            ORG, PREVIEW, doc, after, limit, namespaces=nss, ch=ch
        )
        return [(ns, key) for _k, ns, key, _v in rows]

    assert await page(None, 10, ("eng", "ops")) == [("eng", "a"), ("eng", "b"), ("ops", "c")]
    assert await page(("eng", "a"), 2, ("ops", "eng")) == [("eng", "b"), ("ops", "c")]
    assert [ns for ns, _key in await page(None, 10)] == [mirror, "eng", "eng", "legal", "ops"]
    assert await page(None, 10, ()) == []  # no namespace asked reads none, not every one
