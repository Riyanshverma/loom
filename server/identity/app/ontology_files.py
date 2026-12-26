"""namespace.export_ontology: a namespace's vocabulary as a `loom-ontology/1` document
(`server/identity/domain/ontology_doc.py`), for a repository or a review; and
namespace.list_ontology_starters: the starter vocabularies Loom ships
(`server/identity/domain/ontology_starters.py`), read from no store.

The export reads every row of the namespace in the list's one statement and takes no
lease, since it writes nothing. Code refs are written in display form for the repositories
the caller can read; the others are counted, never named, and a row this build cannot read
is named, as kind/name, and left out. With `with_meta` each term carries Loom's version of
it: the digest the list serves as its `sha256`, when it last changed, by whom, and from
which file or starter.

A ref left out while the repository registry or a grant could not be read may be one the
caller reads, so the export refuses (503 `ref_access_unread`) rather than write a file that
says it is in a repository the caller cannot read.
"""

from __future__ import annotations

from typing import Any

from server.core.datetimes import iso_utc_ms
from server.core.errors import BackendUnavailableError
from server.identity.api.models_ontology_files import (
    ExportPartial,
    NamespaceExportOntologyInput,
    NamespaceExportOntologyOutput,
    NamespaceListOntologyStartersInput,
    NamespaceListOntologyStartersOutput,
    OntologyStarter,
    StarterTerm,
)
from server.identity.app.namespace_ontology import ref_view, shown_refs
from server.identity.domain import ontology_doc, ontology_hash, ontology_layers, ontology_starters
from server.identity.domain.ontology_doc import Document, Key, TermEntry
from server.identity.store import ontology as store

_REF_ACCESS_UNREAD = (
    "Not exported: whether you can read the repositories of some code refs could not be "
    "checked; try again."
)


async def handle_namespace_export_ontology(
    input: NamespaceExportOntologyInput,
) -> NamespaceExportOntologyOutput:
    org, namespace = input.org, input.namespace
    rows = await store.read_entries(org, namespace, kind=None, status=None)
    view = await ref_view(org, [ref for row in rows for ref in row.get("code_refs") or ()])
    terms: dict[Key, TermEntry] = {}
    shown: dict[str, str] = {}
    # Built only when asked: a default export hashes no term.
    meta: dict[Key, dict[str, Any]] | None = {} if input.with_meta else None
    unreadable: list[str] = []
    for row in rows:
        key = (str(row["kind"]), str(row["name"]))
        names, readable = shown_refs(row.get("code_refs") or (), view)
        entry = ontology_doc.entry_of(row, readable)
        if entry is None:
            unreadable.append("/".join(key))
            continue
        terms[key] = entry
        shown.update(zip(readable, names, strict=True))
        if meta is not None:
            meta[key] = {
                "sha256": ontology_hash.term_sha256(entry.stored_form()),
                "updated_at": iso_utc_ms(row["updated_at"]),
                "changed_by": str(row.get("created_by") or ""),
                "source": str(row.get("source") or ""),
            }
    hidden = sum(e.code_refs_hidden for e in terms.values())
    if hidden and view.unread:
        raise BackendUnavailableError(_REF_ACCESS_UNREAD, reason="ref_access_unread")
    doc = Document((org, namespace), terms)
    if input.format == "json":
        text = ontology_doc.render_json(doc, refs=shown, meta=meta)
    else:
        text = ontology_doc.render_yaml(doc, refs=shown, comments=_comments(terms), meta=meta)
    return NamespaceExportOntologyOutput(
        document=text,
        format=input.format,
        terms=len(terms),
        partial=ExportPartial(
            code_refs_hidden=hidden,
            unreadable=unreadable,
        ),
    )


def _comments(terms: dict[Key, TermEntry]) -> dict[Key, str]:
    """The comment above each follow and copy of a seed relation: the seed's shared fields
    as they are at export, which the entry does not hold."""
    out: dict[Key, str] = {}
    for key, entry in terms.items():
        if entry.layer in ("follow", "copy_of"):
            if shared := ontology_layers.inherited_fields(*key):
                out[key] = ontology_doc.inherited_comment(entry.layer_of, shared)
    return out


async def handle_namespace_list_ontology_starters(
    _input: NamespaceListOntologyStartersInput,
) -> NamespaceListOntologyStartersOutput:
    return NamespaceListOntologyStartersOutput(
        starters=[
            _starter(name, version)
            for name, versions in ontology_starters.STARTERS.items()
            for version in sorted(versions)
        ]
    )


def _starter(name: str, version: int) -> OntologyStarter:
    described = ontology_starters.DESCRIBED[name]
    terms = [
        StarterTerm.model_validate(
            {
                "kind": t.kind,
                "name": t.name,
                "description": t.values.get("description") or "",
                "aliases": t.values.get("aliases") or [],
                "follow": "seed" if t.layer == "follow" else "",
            }
        )
        for t in ontology_starters.document(name, version).terms.values()
    ]
    return OntologyStarter(
        name=name,
        version=version,
        latest=ontology_starters.latest(name),
        title=described.title,
        summary=described.summary,
        terms=terms,
    )
