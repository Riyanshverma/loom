"""An ontology file applied over a repository indexed in this process. By an admin who
cannot read a term's repository: the export leaves the ref out and counts it, the plan of
that export reads every term `same` and its apply writes nothing, and an edit applied from
it keeps the ref the admin never saw. With a base that writes its refs as paths in the
namespace's repository: a ref the file replaces is removed, and so is one the file drops
whose code is gone."""

from __future__ import annotations

import json
from typing import Any

from tests.integration.test_ontology_drift import ORG, _admin, _entry, _register, _Repo
from tests.integration.test_ontology_drift import indexed as indexed  # the fixture


async def _export(env: _Repo) -> Any:
    from server.identity.api.models_ontology_files import NamespaceExportOntologyInput
    from server.identity.app.ontology_files import handle_namespace_export_ontology

    return await handle_namespace_export_ontology(
        NamespaceExportOntologyInput(org=ORG, namespace=env.ns)
    )


async def _plan_and_apply(env: _Repo, document: str, **fields: Any) -> tuple[Any, Any]:
    from server.identity.api.models_ontology_files import (
        NamespaceApplyOntologyInput,
        NamespacePlanOntologyInput,
    )
    from server.identity.app.ontology_plan_apply import (
        handle_namespace_apply_ontology,
        handle_namespace_plan_ontology,
    )

    body = {"org": ORG, "namespace": env.ns, "document": document, **fields}
    plan = await handle_namespace_plan_ontology(NamespacePlanOntologyInput(**body))
    expect = [e.model_dump() for e in plan.expect]
    applied = await handle_namespace_apply_ontology(
        NamespaceApplyOntologyInput(**body, expect=expect)
    )
    return plan, applied


async def test_an_export_applied_back_without_the_repository_keeps_its_hidden_ref(
    indexed: _Repo,
) -> None:
    await _register(indexed, ["models/customer.py#Customer.save"], description="A buyer.")
    before = await _entry(indexed)
    assert len(before.code_refs) == 1
    with _admin(indexed.ns):  # an admin of the vocabulary alone
        exported = await _export(indexed)
        assert exported.partial.code_refs_hidden == 1
        assert "models/customer.py" not in exported.document
        plan, applied = await _plan_and_apply(indexed, exported.document)
        assert {r.action for r in plan.rows} == {"same"}
        assert plan.expect == [] and applied.applied.written == 0
        edited = exported.document.replace("A buyer.", "A paying account.")
        plan, applied = await _plan_and_apply(indexed, edited)
        [row] = [r for r in plan.rows if r.name == "customer"]
        assert row.action == "change" and applied.applied.written == 1
    after = await _entry(indexed)
    assert after.description == "A paying account."
    assert after.code_refs == before.code_refs


def _customer(*refs: str) -> str:
    """A JSON file of the customer type as `_register` stores it, with `refs`."""
    term = {"kind": "entity_type", "name": "customer", "description": "A buyer."}
    return json.dumps({"format": "loom-ontology/1", "terms": [{**term, "code_refs": [*refs]}]})


async def test_a_base_ref_written_as_a_path_is_removed_when_the_file_replaces_or_drops_it(
    indexed: _Repo,
) -> None:
    save, load = "models/customer.py#Customer.save", "models/customer.py#Customer.load"
    await _register(indexed, [save], description="A buyer.")
    with _admin(indexed.ns, indexed.trunk):
        plan, applied = await _plan_and_apply(
            indexed, _customer(load), base=_customer(save), format="json"
        )
        [row] = plan.rows
        assert row.action == "change" and applied.applied.written == 1
        assert (await _entry(indexed)).code_refs == [f"{indexed.name}:{load}"]
        await indexed.commit({"models/customer.py": None})
        plan, applied = await _plan_and_apply(
            indexed, _customer(), base=_customer(load), format="json"
        )
        [row] = plan.rows
        assert row.action == "change" and applied.applied.written == 1
    assert (await _entry(indexed)).code_refs == []
