"""tests/fixtures/ontology_audit_rows.json holds ontology audit rows in the subject shapes
their writers emit, and both term histories (the dashboard's and `loom audit term`) word
their sentences from it. Each writer is called here and its subject's key sets compared
with every fixture row of its event: a writer that renames or drops a key fails here, not
in a history that silently reads it as empty."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
from server.identity.api.models_ontology_confirm import NamespaceConfirmOntologyInput
from server.identity.api.models_ontology_files import NamespaceApplyOntologyInput
from server.identity.api.models_ontology_inherited import NamespaceSetInheritedOntologyInput
from server.identity.app.namespace_ontology import register_audit_subject
from server.identity.app.namespace_ontology_confirm import confirm_audit_subject
from server.identity.app.ontology_inherited import set_inherited_audit_subject
from server.identity.app.ontology_plan_apply import apply_audit_subject, term_audit_subject
from server.insights.store.audit import ONTOLOGY_EVENTS

# The keys a build before them did not write.
OLDER = frozenset(
    {
        "rejected",
        "written",
        "copy_of",
        "hidden",
        "memory_facts",
        "memory_facts_own",
        "derived",
        "reserved",
        "shadowed",
        "parent_type",
    }
)
ROWS = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "ontology_audit_rows.json").read_text()
)["rows"]


def _shape(subject: dict[str, Any], *, without: frozenset[str] = frozenset()) -> dict[str, Any]:
    """A subject's keys, and the keys of its nested `before` and `after` entries, but
    `without` at either level."""
    return {
        k: sorted(set(v) - without) if k in ("before", "after") and isinstance(v, dict) else None
        for k, v in subject.items()
        if k not in without
    }


def test_register_rows_carry_the_writers_keys() -> None:
    inp = NamespaceRegisterOntologyInput(
        org="acme", namespace="billing", kind="entity_type", name="x"
    )
    entry = {"status": "accepted"}
    emitted = register_audit_subject(inp, {"previous": entry, "entry": entry})
    rows = [r for r in ROWS if r["event_type"] == "namespace.register_ontology"]
    assert rows
    for row in rows:
        subject = dict(row["subject"])
        # A new term has no entry before the write: null, as the writer leaves it.
        if subject["before"] is None:
            subject["before"] = subject["after"]
        # A row an earlier build wrote has no verdict, no `written`, no layer state, no
        # derived rule, no decision-relation flags and no parent type; every other key is
        # the writer's.
        older = OLDER if row.get("older_build") else frozenset()
        assert _shape(subject) == _shape(emitted, without=older), row["case"]


def test_set_inherited_rows_carry_the_writers_keys() -> None:
    inp = NamespaceSetInheritedOntologyInput(
        org="acme", namespace="billing", kind="relation_verb", name="blocks", action="hide"
    )
    entry = register_audit_subject(
        NamespaceRegisterOntologyInput(
            org="acme", namespace="billing", kind="relation_verb", name="blocks"
        ),
        {"previous": {"status": "accepted"}, "entry": {"status": "accepted"}},
    )["after"]
    emitted = set_inherited_audit_subject(inp, {"previous": entry, "entry": entry})
    rows = [r for r in ROWS if r["event_type"] == "namespace.set_inherited_ontology"]
    assert rows
    for row in rows:
        assert _shape(row["subject"]) == _shape(emitted), row["case"]


def test_confirm_rows_carry_the_writers_keys() -> None:
    inp = NamespaceConfirmOntologyInput(
        org="acme", namespace="billing", kind="entity_type", name="x", seen_commits=["a" * 12]
    )
    written = confirm_audit_subject(inp, {})
    rows = [r for r in ROWS if r["event_type"] == "namespace.confirm_ontology"]
    assert rows and all(set(r["subject"]) == set(written) for r in rows)


def test_apply_rows_carry_the_writers_keys() -> None:
    """A written term's row and the apply's summary row, which names no term."""
    inp = NamespaceApplyOntologyInput(org="acme", namespace="billing", document="")
    term = term_audit_subject(
        inp,
        kind="entity_type",
        name="x",
        action="add",
        before="",
        after="accepted",
    )
    summary = apply_audit_subject(inp, {"applied": {"written": 0}, "rows": [], "totals": {}})
    rows = [r for r in ROWS if r["event_type"] == "namespace.apply_ontology"]
    assert {r["subject"]["kind"] == "-" for r in rows} == {True, False}
    for row in rows:
        written = summary if row["subject"]["kind"] == "-" else term
        assert set(row["subject"]) == set(written), row["case"]


def test_every_term_event_has_a_fixture_row() -> None:
    """Fails when an event joins the term filter with no worded row: its history lines
    would read as the bare event type on both surfaces."""
    assert {r["event_type"] for r in ROWS} == set(ONTOLOGY_EVENTS)
