"""namespace.plan_ontology and namespace.apply_ontology over HTTP against the real table: an
unchanged export plans every term `same`, and applying it writes nothing and records its
commit; a base turns on the three-way check, which keeps what Loom changed and refuses a
field both sides changed until a resolution names the term; an apply compared with its
preview's `expect` refuses a term changed since; a prune with a base retires only what the
base listed; a refusal under `stop` writes nothing and records no commit, nor does a
`skip` that leaves the refused term out; a viewer plans
but cannot apply; a document one byte past 2 MiB is refused as too large; an apply refuses
an alias another replica stored after this server cached the namespace; and a file near
the entries limit applies whole, changes every term, then prunes, each in one apply."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx

from tests.integration._payloads import _post
from tests.integration._resources import unique_org

PLAN, APPLY = "namespace.plan_ontology", "namespace.apply_ontology"
REGISTER, LIST = "namespace.register_ontology", "namespace.list_ontology"
HEAD = "format: loom-ontology/1\nterms:\n"


class _Namespace:
    def __init__(self, url: str, mint: Any) -> None:
        tag = uuid.uuid4().hex[:8]
        self.url, self.org, self.ns = url, unique_org("ontology-apply"), f"apply-{tag}"
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=["admin"], subject=f"ada-{tag}")
        self.viewer = mint(
            org=self.org, namespaces=[self.ns], roles=["viewer"], subject=f"vic-{tag}"
        )

    def ask(self, op: str, token: str, **body: Any) -> httpx.Response:
        return _post(self.url, token, op, {"org": self.org, "namespace": self.ns, **body})

    def ok(self, op: str, token: str | None = None, **body: Any) -> dict[str, Any]:
        r = self.ask(op, token or self.admin, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
        return r.json()

    def rows(self, answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {r["name"]: r for r in answer["rows"]}

    def entry(self, name: str) -> dict[str, Any]:
        listed = self.ok(LIST, status=None, names=[name])["entries"]
        return next(e for e in listed if e["name"] == name)


def _doc(*terms: str) -> str:
    return HEAD + "".join(terms)


def _type(name: str, **fields: str) -> str:
    lines = [f"  - kind: entity_type\n    name: {name}\n"]
    lines += [f"    {k}: {v}\n" for k, v in fields.items()]
    return "".join(lines)


def _verb(name: str, **fields: str) -> str:
    """A relation verb with an inverse, which its definition checks read."""
    lines = [f"  - kind: relation_verb\n    name: {name}\n    inverse: {name}_by\n"]
    lines += [f"    {k}: {v}\n" for k, v in fields.items()]
    return "".join(lines)


def test_an_unchanged_export_applies_as_all_same_and_records_its_commit(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    space.ok(REGISTER, kind="entity_type", name="customer", description="A paying account.")
    space.ok(REGISTER, kind="relation_verb", name="fixes", inverse="resolved_by")
    space.ok("namespace.set_inherited_ontology", kind="relation_verb", name="blocks", action="hide")
    document = space.ok("namespace.export_ontology", space.viewer)["document"]

    plan = space.ok(PLAN, space.viewer, document=document, source="acme/shop:ontology.yaml")
    assert plan["totals"] == {"same": 3} and plan["expect"] == []
    assert plan["last_applied"] is None
    applied = space.ok(
        APPLY, document=document, expect=[], source="acme/shop:ontology.yaml", commit="3f2a1c9"
    )
    assert applied["applied"] == {"written": 0, "skipped": [], "recorded": True, "starter": ""}
    files = space.ok(LIST, files_source="acme/shop:ontology.yaml")["files"]
    assert [(f["source"], f["commit"], f["terms_written"]) for f in files] == [
        ("acme/shop:ontology.yaml", "3f2a1c9", 0)
    ]
    again = space.ok(PLAN, space.viewer, document=document, source="acme/shop:ontology.yaml")
    assert again["last_applied"]["commit"] == "3f2a1c9"


def test_a_viewer_plans_a_file_but_cannot_apply_it(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    document = _doc(_type("customer", description="A paying account."))
    plan = space.ok(PLAN, space.viewer, document=document)
    assert plan["totals"] == {"add": 1} and plan["first_types"]
    assert space.ask(APPLY, space.viewer, document=document).status_code == 403
    assert space.ok(LIST, status=None)["entries"][0]["name"] != "customer"


def test_a_base_keeps_loom_s_edits_and_refuses_a_field_both_sides_changed(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    base = _doc(_type("customer", description="A paying account."))
    space.ok(APPLY, document=base, source="repo:ontology.yaml")
    # Loom adds an alias; the file adds usage notes: one change keeps both.
    space.ok(
        REGISTER,
        kind="entity_type",
        name="customer",
        description="A paying account.",
        aliases=["client"],
    )
    edited = _doc(_type("customer", description="A paying account.", usage_notes="In cents."))
    row = space.rows(space.ok(PLAN, document=edited, base=base))["customer"]
    assert row["action"] == "change", row
    applied = space.ok(APPLY, document=edited, base=base)
    assert applied["applied"]["written"] == 1
    entry = space.entry("customer")
    assert (entry["aliases"], entry["usage_notes"]) == (["client"], "In cents.")
    assert entry["source"] == "file:"

    # Both sides change the description: a conflict naming the field and the editor.
    space.ok(REGISTER, kind="entity_type", name="customer", description="Loom's words.")
    theirs = _doc(_type("customer", description="The file's words.", usage_notes="In cents."))
    row = space.rows(space.ok(PLAN, document=theirs, base=edited))["customer"]
    assert (row["action"], row["cause"]) == ("conflict", "changed_in_loom")
    assert [f["field"] for f in row["fields"] if f["conflict"]] == ["description"]
    assert row["by"].startswith("ada-")
    refused = space.ask(APPLY, space.admin, document=theirs, base=edited)
    assert refused.status_code == 422 and refused.json()["detail"]["reason"] == "plan_refused"
    take = [{"kind": "entity_type", "name": "customer"}]
    space.ok(APPLY, document=theirs, base=edited, take_file=take)
    assert space.entry("customer")["description"] == "The file's words."


def test_an_apply_refuses_a_term_changed_after_its_preview(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    space.ok(REGISTER, kind="entity_type", name="customer", description="A paying account.")
    document = _doc(_type("customer", description="A customer of ours."))
    plan = space.ok(PLAN, document=document)
    space.ok(REGISTER, kind="entity_type", name="customer", description="Changed meanwhile.")
    r = space.ask(APPLY, space.admin, document=document, expect=plan["expect"])
    assert r.status_code == 422, r.text[:300]
    body = r.json()["detail"]
    assert body["reason"] == "plan_refused"
    assert [(x["name"], x["cause"]) for x in body["rows"]] == [
        ("customer", "changed_since_preview")
    ]
    assert space.entry("customer")["description"] == "Changed meanwhile."


def test_a_prune_with_a_base_retires_only_what_the_base_listed(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    base = _doc(_type("client"))
    space.ok(APPLY, document=base)
    space.ok(REGISTER, kind="entity_type", name="lead", description="Added in Structure.")
    renamed = _doc(_type("customer"))
    plan = space.ok(PLAN, document=renamed, base=base, prune=True)
    assert {r["name"]: r["action"] for r in plan["rows"]} == {
        "client": "retire",
        "customer": "add",
        "lead": "untouched",
    }
    space.ok(APPLY, document=renamed, base=base, prune=True, expect=plan["expect"])
    assert space.entry("client")["status"] == "tombstoned"
    assert space.entry("lead")["status"] == "accepted"


def test_a_refusal_under_stop_writes_nothing_and_records_no_commit(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    # Two terms of one file that fold alike: the later one is refused.
    document = _doc(_type("customer", aliases="[buyer]"), _type("shopper", aliases="[Buyer]"))
    plan = space.ok(PLAN, document=document)
    assert space.rows(plan)["shopper"]["action"] == "refused"
    assert space.rows(plan)["shopper"]["refusal"]["text"].startswith("Not applied: ")
    r = space.ask(APPLY, space.admin, document=document, source="repo:o.yaml", commit="abcdef1")
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "plan_refused"
    assert space.ok(LIST, files_source="repo:o.yaml")["files"] == []
    skipped = space.ok(
        APPLY, document=document, on_refusal="skip", source="repo:o.yaml", commit="abcdef1"
    )["applied"]
    shopper = {"kind": "entity_type", "name": "shopper"}
    assert skipped == {"written": 1, "skipped": [shopper], "recorded": False, "starter": ""}
    # a term left out keeps the file's version unrecorded, so the next base plans it again
    assert space.ok(LIST, files_source="repo:o.yaml")["files"] == []


def test_an_apply_refuses_an_alias_another_replica_stored_after_this_one_cached(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when an apply checks names against this server's cached snapshot, which does
    not hold a row another replica stored after the cache was read."""
    space = _Namespace(control_plane_url, mint_test_token)
    space.ok(REGISTER, kind="entity_type", name="customer")
    # A closure read caches the namespace's snapshot on this server; its answer is not
    # what the test reads.
    space.ask(
        "facts.traverse", space.admin, seed_entity="checkout", relations=["blocks"], closure="out"
    )
    at = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = {
        "org": space.org,
        "namespace": space.ns,
        "kind": "entity_type",
        "name": "account",
        "status": "accepted",
        "description": "",
        "cardinality": "",
        "created_by": "another-replica",
        "created_at": at,
        "updated_at": at,
        "aliases": ["patron"],
        "ever_accepted": 1,
    }
    ch_client.insert("loom.namespace_ontology", [list(row.values())], column_names=list(row))
    r = space.ask(APPLY, space.admin, document=_doc(_type("customer", aliases="[patron]")))
    assert r.status_code == 422, r.text[:600]
    detail = r.json()["detail"]
    assert detail["reason"] == "plan_refused"
    assert [(x["name"], x["refusal"]["reason"]) for x in detail["rows"]] == [
        ("customer", "alias_taken")
    ]
    assert space.entry("customer")["aliases"] == []


def test_a_file_from_another_namespace_refuses_a_prune_without_retarget(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    space.ok(REGISTER, kind="entity_type", name="lead")
    document = "format: loom-ontology/1\nscope: {org: acme, namespace: billing}\nterms: []\n"
    plan = space.ok(PLAN, document=document, prune=True)
    assert plan["scope_mismatch"] == "This file was exported from acme/billing."
    assert space.rows(plan)["lead"]["action"] == "refused"
    plan = space.ok(PLAN, document=document, prune=True, retarget=True)
    assert space.rows(plan)["lead"]["action"] == "retire"


def test_a_document_fault_names_its_line(control_plane_url: str, mint_test_token: Any) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    document = _doc(_type("customer"), "  - kind: entity_type\n    name: no\n")
    r = space.ask(PLAN, space.viewer, document=document)
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "document_invalid"
    assert r.json()["detail"]["document"] == "file"
    assert (
        r.json()["detail"]["message"] == "Not applied: line 6: name must be a name, got a boolean"
    )
    # the same fault in the base names the base, so a client marks the line in its text
    r = space.ask(PLAN, space.viewer, document=_doc(_type("customer")), base=document)
    assert r.status_code == 422, r.text[:300]
    assert (r.json()["detail"]["document"], r.json()["detail"]["line"]) == ("base", 6)
    assert r.json()["detail"]["message"].startswith("Not applied: the base, line 6: ")
    # one byte past 2 MiB, counted in bytes, not characters
    r = space.ask(PLAN, space.viewer, document="#" * (2 * 1024 * 1024 + 1))
    assert r.status_code == 422, r.text[:300]
    assert r.json()["detail"]["reason"] == "document_too_large"


def test_one_apply_retires_a_parent_type_with_its_subtypes_or_detaches_them(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A register refuses to retire a type live types name as their parent type; an apply
    that retires or detaches the subtypes in the same file writes them first."""
    space = _Namespace(control_plane_url, mint_test_token)
    space.ok(APPLY, document=_doc(_type("party"), _type("customer", parent_type="party")))
    alone = space.ask(REGISTER, space.admin, kind="entity_type", name="party", status="tombstoned")
    assert alone.status_code == 422 and alone.json()["detail"]["reason"] == "type_has_children"

    detached = space.ok(APPLY, document=_doc(_type("party", status="retired"), _type("customer")))
    assert {n: r["action"] for n, r in space.rows(detached).items()} == {
        "customer": "change",
        "party": "retire",
    }
    assert space.entry("customer")["parent_type"] == ""
    assert space.entry("party")["status"] == "tombstoned"

    space.ok(APPLY, document=_doc(_type("vendor"), _type("supplier", parent_type="vendor")))
    retired = space.ok(
        APPLY,
        document=_doc(
            _type("vendor", status="retired"),
            _type("supplier", parent_type="vendor", status="retired"),
        ),
        only=[
            {"kind": "entity_type", "name": "vendor"},
            {"kind": "entity_type", "name": "supplier"},
        ],
    )
    assert retired["applied"]["written"] == 2
    assert {space.entry(n)["status"] for n in ("vendor", "supplier")} == {"tombstoned"}


def test_a_file_near_the_entries_limit_applies_whole_changes_whole_then_prunes_in_one_apply(
    control_plane_url: str, mint_test_token: Any
) -> None:
    space = _Namespace(control_plane_url, mint_test_token)
    names = [f"term_{i:04d}" for i in range(4_700)]
    verbs = [f"verb_{i:03d}" for i in range(200)]
    first = _doc(*(_type(n, aliases=f"[{n}_alias]") for n in names), *(_verb(v) for v in verbs))
    added = space.ok(APPLY, document=first)
    assert (added["totals"], added["applied"]["written"]) == ({"add": 4_900}, 4_900)
    # every term changed in one file: each check reads indexes kept in place, so this ends
    # well within the client's 30 s, where checking every term against every other did not
    full = _doc(
        *(_type(n, aliases=f"[{n}_alias]", description="Changed.") for n in names),
        *(_verb(v, description="Changed.") for v in verbs),
    )
    changed = space.ok(APPLY, document=full, source="repo:ontology.yaml", commit="aaaaaaa")
    assert (changed["totals"], changed["applied"]["written"]) == ({"change": 4_900}, 4_900)
    kept = _doc(
        *(_type(n, aliases=f"[{n}_alias]", description="Changed.") for n in names[200:]),
        *(_verb(v, description="Changed.") for v in verbs),
    )
    plan = space.ok(PLAN, document=kept, base=full, prune=True, source="repo:ontology.yaml")
    assert plan["totals"] == {"retire": 200, "same": 4_700}
    assert plan["last_applied"]["commit"] == "aaaaaaa"
    pruned = space.ok(
        APPLY,
        document=kept,
        base=full,
        prune=True,
        expect=plan["expect"],
        source="repo:ontology.yaml",
        commit="bbbbbbb",
    )
    assert pruned["applied"]["written"] == 200
    assert pruned["plan_sha256"] == plan["plan_sha256"]
    assert space.entry("term_0199")["status"] == "tombstoned"
    assert space.entry("term_0200")["status"] == "accepted"
    files = space.ok(LIST, files_source="repo:ontology.yaml")["files"]
    assert [(f["commit"], f["terms_written"]) for f in files] == [("bbbbbbb", 200)]
