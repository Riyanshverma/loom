"""A namespace's composite reads (docs/features/knowledge.md, Composite reads): declare one
with a dry run, store it as pending under its digest, have a person approve the digest,
discard a pending version or retire the name; and the catalogue card of each approved
one (`CompositeCards`).

A set, an approval and a removal of one name hold the name's lease, read its rows and
write the next version of each row they change in one insert; one that brings the name
into service also holds the namespace's lease while it counts the names. A set waits until
every replica runs `COMPOSITES_MIGRATION`, so no row exists while an earlier build serves.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, ClassVar, Final
from urllib.parse import urlsplit

import pydantic
from pydantic_core import ErrorDetails

from server.auth import authz, machines
from server.core import ch, instances, leases
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.core.listed_names import KEY_NOT_SHOWN, names_fit, quoted_name, shown_loc
from server.core.read_envelope import Applied
from server.knowledge.api.models_catalog import CatalogCard, CompositeCardView
from server.knowledge.api.models_composite import (
    CompositeApproveInput,
    CompositeApproveOutput,
    CompositeEntry,
    CompositeListInput,
    CompositeListOutput,
    CompositeRemoveInput,
    CompositeRemoveOutput,
    CompositeSetInput,
    CompositeSetOutput,
    FieldError,
    LintView,
    ParamView,
    PartCheck,
    PartDetail,
    PartSummary,
)
from server.knowledge.app import catalog_admin, composite_run, document_rules, source_controls
from server.knowledge.app.catalog import IndexLine
from server.knowledge.domain import catalog_card, mark_notes
from server.knowledge.domain import composites as dom
from server.knowledge.store import composites as store
from server.live.app import query
from server.operations.arguments import unread_paths
from server.settings import settings

log = logging.getLogger(__name__)

# The migration that adds `loom.knowledge_composites`: a set writes once every replica
# runs it, and the index lines of composites wait for it too.
COMPOSITES_MIGRATION: Final = 383
LEASE_TTL_S: Final = 30  # not a setting: one read and one insert under the lease
LEASE_WAIT_S: Final = 5  # not a setting: another change of the same name or namespace
# not a setting: a namespace's names, each with an approved and a pending version, and one
# more to tell a full read
LIST_CAP: Final = 2 * dom.COMPOSITES_PER_NAMESPACE_MAX + 1
# A composite read's card type and kind in the catalogue.
CARD_TYPE: Final = "composite"
# The reason `applied` gives a caller other than a namespace admin who asked for pending
# versions.
ADMIN_ONLY: Final = "namespace_admin_only"

# `live.query` runs each call of `<namespace>/composite/<name>` through `composite_run`.
query.register_router(dom.COMPOSITE_SEGMENT, composite_run.route)


def call_op(namespace: str, name: str) -> str:
    """The op a `live.query` call names to run the composite."""
    return f"{namespace}/{dom.COMPOSITE_SEGMENT}/{name}"


def example(decl: dom.Declaration, namespace: str) -> dict[str, Any]:
    return {"op": call_op(namespace, decl.name), "params": dom.example_params(decl)}


def _request_error(kind: dom.PartKind, err: ErrorDetails) -> FieldError:
    """The op input's error as a part's, at its place in the part's request:
    `request.top_k`. A key an answer cannot repeat, such as a caller's key under a closed
    model, ends the place at its parent (`shown_loc`), as such a top-level key ends it at
    `request` (`_unread`), and the message says a key's name is not shown."""
    at, hidden = shown_loc(dom.request_loc(kind, err["loc"]))
    msg = str(err["msg"])[:200] + (KEY_NOT_SHOWN if hidden else "")
    return FieldError(loc=".".join(["request", *map(str, at)]), msg=msg)


def _unread(
    op_name: str, kind: dom.PartKind, model: type[pydantic.BaseModel], payload: Any
) -> list[FieldError]:
    """An error for each key of a part's op input (`dom.op_payload`), at the top level or
    inside an object a field of the input reads, that the model there has no field for
    (`unread_paths`): the op would drop it, so a stored request holds none. A key a
    transport reads off a call (`TRANSPORT_KEYS`) is one too unless the op has a field for
    it: a part runs through no transport, so nothing would read it. Each error is at the
    key's place in the part's request, `request.where.0.opp`. The keys are named together
    or, when they cannot all be listed (`names_fit`), not at all, in one error at
    `request`."""
    unread = [dom.request_loc(kind, at) for at in unread_paths(model, payload)]
    if not names_fit(str(at[-1]) for at in unread):
        told = f"The request holds keys {op_name} has no field for; their names are not shown"
        return [FieldError(loc="request", msg=told)]
    return [
        FieldError(loc=".".join(["request", *map(str, at)]), msg=f"{op_name} has no such field")
        for at in unread
    ]


def validate_part(org: str, namespace: str, decl: dom.Declaration, part: dom.Part) -> PartCheck:
    """The part's request, its bindings filled with placeholders, checked against its op's
    own input model, a key it has no field for refused at any depth; an error under a path
    a column fills is left to the run, where the value exists. The op's handler limits
    apply at run, and the part's namespace is not checked for reach: a part may read a
    namespace only some callers read."""
    from server.operations.registry import OPERATIONS_BY_NAME  # the registry imports this module

    op_name = dom.PART_OPS[part.kind]
    op = OPERATIONS_BY_NAME.get(op_name)
    if op is None:
        error = FieldError(loc="kind", msg=f"{op_name} is not served by this server")
        return PartCheck(id=part.id, kind=part.kind, op=op_name, valid=False, errors=[error])
    body = dom.placeholder_request(decl, part)
    ns = dom.part_namespace(part.kind, body, namespace)
    payload = dom.op_payload(part.kind, org, ns, part.id, body)
    errors: list[FieldError] = []
    try:
        op.input_model.model_validate(payload)
    except pydantic.ValidationError as e:
        errors = [
            _request_error(part.kind, err)
            for err in e.errors(include_url=False, include_input=False)
            if not dom.column_bound(part, err["loc"])
        ]
    except LoomServerError as e:  # an input model's own refusal, such as a field pair
        where = str(e.extra.get("field") or "")
        errors = [FieldError(loc=f"request.{where}" if where else "request", msg=e.message[:200])]
    errors += _unread(op_name, part.kind, op.input_model, payload)
    return PartCheck(id=part.id, kind=part.kind, op=op_name, valid=not errors, errors=errors)


def composite_origins() -> tuple[str, ...]:
    """The host a card's text may link to: this deployment's own. With none set, any
    link is foreign, so the lint refuses it."""
    host = urlsplit(settings.public_base_url).hostname if settings.public_base_url else None
    return (host,) if host else ()


def _lint(decl: dom.Declaration) -> list[catalog_card.LintFinding]:
    """The card lint on each text the card shows (`dom.card_texts`). A parameter's text
    takes the refusing rules alone, as a source card's example does: the advice is the
    description's."""
    origins = composite_origins()
    names, said = catalog_admin.registry_names(), catalog_admin.phrases()
    found: list[catalog_card.LintFinding] = []
    for field, text, most in dom.card_texts(decl):
        findings = catalog_card.lint(
            text, field=field, max_chars=most, origins=origins, registry_names=names, phrases=said
        )
        found += findings if field == "description" else catalog_card.refusing(findings)
    return found


def _served(decl: dom.Declaration) -> dom.Declaration:
    """The declaration as its card serves it: each text a refusing finding holds now left
    out, as a source card leaves out such a text (`catalog_admin.summary_for`)."""
    names, said = catalog_admin.registry_names(), catalog_admin.phrases()
    caught = [
        field
        for field, text, most in dom.card_texts(decl)
        if catalog_card.caught_at_read(
            text, field=field, max_chars=most, registry_names=names, phrases=said
        )
    ]
    return dom.without_texts(decl, caught) if caught else decl


def _view(f: catalog_card.LintFinding) -> LintView:
    return LintView(rule=f.rule, action=f.action, field=f.field, detail=f.detail)


@asynccontextmanager
async def _lease(key: str) -> AsyncIterator[None]:
    """`key`'s lease for one change: 503 `composite_busy` while another holds it. Every
    caller takes it before it writes anything, so the refusal is resendable on an op that
    is not idempotent too (`retryable`)."""
    async with leases.holding(
        key, ttl_s=LEASE_TTL_S, wait_s=LEASE_WAIT_S, settle_writes=True
    ) as mine:
        if not mine:
            raise OverloadedError(
                mark_notes.refusal_text("composite_busy"),
                retry_after_s=1,
                reason="composite_busy",
                retryable=True,
            )
        yield


def _name_lease(org: str, namespace: str, name: str) -> AbstractAsyncContextManager[None]:
    return _lease(f"composite:{org}:{namespace}:{name}")


@asynccontextmanager
async def _within_names_bound(
    org: str, namespace: str, held: Sequence[store.CompositeRow]
) -> AsyncIterator[None]:
    """The block of a change that writes under the name's lease. One that brings the name
    into service, whose `held` rows hold no pending or approved version, counts the
    namespace's names and writes under the namespace's lease too, so two new names cannot
    both take the last place: 422 `too_many_composites` at the bound. Every taker holds a
    name's lease first, so no two wait on each other."""
    if any(r.state in ("pending", "approved") for r in held):
        yield
        return
    async with _lease(f"composite-names:{org}:{namespace}"):
        if await store.names(org, namespace) >= (most := dom.COMPOSITES_PER_NAMESPACE_MAX):
            raise ValidationError(
                mark_notes.refusal_text("too_many_composites", limit=most),
                reason="too_many_composites",
                limit=most,
            )
        yield


def _refresh_cards(org: str, namespace: str) -> None:
    """The namespace's catalogue index refreshed beside the caller, which does not wait:
    the card itself is read from the table and serves at once, and a failed refresh keeps
    the old lines until the next change or governance pass."""
    from server.knowledge.app import catalog_section  # it reads the catalogue's providers

    catalog_section.start_refresh(org, namespace)


def _new_row(
    input: CompositeSetInput, decl: dom.Declaration, digest: str, version: int
) -> store.CompositeRow:
    """A pending version, under the namespace's identity: the row names no person, since
    the op's audit row says who set it."""
    return store.CompositeRow(
        org=input.org,
        namespace=input.namespace,
        name=decl.name,
        digest=digest,
        description=decl.description,
        declaration=dom.declaration_json(decl),
        state="pending",
        set_at=naive_utc_now_ms(),
        approved_at=None,
        version=version,
    )


async def handle_set(input: CompositeSetInput) -> CompositeSetOutput:
    decl = dom.parse(input.model_dump(), max_parts=settings.knowledge_composite_max_parts)
    checks = [validate_part(input.org, input.namespace, decl, p) for p in decl.parts]
    digest = dom.digest(decl)
    out = CompositeSetOutput(
        name=decl.name,
        digest=digest,
        state=None,
        stored=False,
        parts=checks,
        waves=dom.waves(decl),
        lint=[_view(f) for f in _lint(decl)],
    )
    if input.dry_run:
        return out
    if bad := [c for c in checks if not c.valid]:
        first = bad[0]
        field = first.errors[0].loc
        raise ValidationError(
            # `field` may name a caller's key, which the sentence holds escaped.
            mark_notes.refusal_text(
                "composite_invalid_part", part=first.id, field=quoted_name(field)
            ),
            reason="invalid_part",
            part=first.id,
            field=field,
            parts=[c.model_dump() for c in bad],
        )
    await machines.require_fleet(ch.get_client(), COMPOSITES_MIGRATION)
    async with _name_lease(input.org, input.namespace, decl.name):
        held = await store.rows(input.org, input.namespace, decl.name)
        same = next((r for r in held if r.digest == digest), None)
        if same is not None and same.state in ("pending", "approved"):
            return out.model_copy(update={"state": same.state})
        async with _within_names_bound(input.org, input.namespace, held):
            version = store.next_version(held)
            # One pending version per name: a new set supersedes the one waiting, which
            # stays approvable by its digest.
            older = [r.with_state("superseded", version) for r in held if r.state == "pending"]
            await store.write([_new_row(input, decl, digest, version), *older])
    log.info("composite %s/%s set %s state=pending", input.namespace, decl.name, digest[:12])
    return out.model_copy(update={"state": "pending", "stored": True})


async def handle_approve(input: CompositeApproveInput) -> CompositeApproveOutput:
    # Before any read: an agent learns nothing of which digests exist.
    document_rules.require_person("composite")
    async with _name_lease(input.org, input.namespace, input.name):
        held = await store.rows(input.org, input.namespace, input.name)
        row = next((r for r in held if r.digest == input.digest and r.state != "removed"), None)
        # A stored declaration that does not parse is treated as absent.
        decl = dom.from_json(row.name, row.description, row.declaration) if row else None
        if row is None or decl is None:
            raise NotFoundError(
                f"No composite {input.name} with digest {input.digest[:12]} in this namespace."
            )
        if row.state == "approved":
            return CompositeApproveOutput(
                name=row.name, digest=row.digest, state="approved", changed=False
            )
        if refusing := catalog_card.refusing(_lint(decl)):
            first = refusing[0]
            raise ValidationError(
                mark_notes.refusal_text(
                    "composite_description_lint",
                    field=first.field,
                    rule=first.rule,
                    detail=first.detail,
                ),
                reason="description_lint",
                field=first.field,
                findings=[_view(f).model_dump() for f in refusing],
            )
        current = next((r for r in held if r.state == "approved"), None)
        # A superseded digest of a name that holds no pending or approved one, after a
        # retire or a discard, brings the name back: within the namespace's bound.
        async with _within_names_bound(input.org, input.namespace, held):
            version = store.next_version(held)
            await store.write(
                [
                    row.approved(at=naive_utc_now_ms(), version=version),
                    *([current.with_state("superseded", version)] if current else []),
                ]
            )
    _refresh_cards(input.org, input.namespace)
    log.info("composite %s/%s approve %s", input.namespace, input.name, input.digest[:12])
    return CompositeApproveOutput(
        name=row.name,
        digest=row.digest,
        state="approved",
        changed=True,
        superseded=current.digest if current else None,
    )


async def handle_remove(input: CompositeRemoveInput) -> CompositeRemoveOutput:
    async with _name_lease(input.org, input.namespace, input.name):
        held = await store.rows(input.org, input.namespace, input.name)
        if input.digest is not None:
            # A discard: only that pending version, and the approved one keeps serving.
            gone = [r for r in held if r.digest == input.digest and r.state == "pending"]
            if not gone:
                raise NotFoundError(
                    mark_notes.refusal_text(
                        "composite_not_pending", digest12=input.digest[:12], name=input.name
                    ),
                    reason="composite_not_pending",
                )
        else:
            gone = [r for r in held if r.state in ("pending", "approved")]
            if not gone:
                raise NotFoundError(f"No composite {input.name} in this namespace.")
        version = store.next_version(held)
        await store.write([r.with_state("removed", version) for r in gone])
    if any(r.state == "approved" for r in gone):
        _refresh_cards(input.org, input.namespace)
    removed = [r.digest for r in gone]
    log.info("composite %s/%s remove %s", input.namespace, input.name, len(removed))
    return CompositeRemoveOutput(name=input.name, removed=removed)


def _entry(row: store.CompositeRow, decl: dom.Declaration, *, admin: bool) -> CompositeEntry:
    """The row as `admin`, a namespace admin, or another reader is shown it: an admin
    gets the texts as written, with their lint, and each part's request; another reader
    the texts as the card serves them, and each part's id and kind."""
    shown = decl if admin else _served(decl)
    parts: list[PartDetail | PartSummary] = []
    for p in decl.parts:
        if not admin:
            parts.append(PartSummary(id=p.id, kind=p.kind))
            continue
        op = str(p.request.get("op") or "") if p.kind == "live" else dom.PART_OPS[p.kind]
        parts.append(
            PartDetail(
                id=p.id,
                kind=p.kind,
                op=op,
                namespace=dom.part_namespace(p.kind, p.request, row.namespace),
                request=dict(p.request),
                bindings=[
                    {
                        k: v
                        for k, v in (
                            ("path", b.path),
                            ("param", b.param),
                            ("part", b.part),
                            ("select", b.select),
                        )
                        if v
                    }
                    for b in p.bindings
                ],
            )
        )
    return CompositeEntry(
        name=row.name,
        digest=row.digest,
        state=row.state,
        description=shown.description,
        params=[
            ParamView(
                name=p.name,
                type=p.type,
                required=p.required,
                default=p.default,
                description=p.description,
            )
            for p in shown.params
        ],
        parts=parts,
        waves=dom.waves(decl),
        example=example(shown, row.namespace),
        approved_at=row.approved_at,
        set_at=row.set_at if admin else None,
        lint=[_view(f) for f in _lint(decl)] if admin else None,
    )


async def handle_list(input: CompositeListInput) -> CompositeListOutput:
    admin = await source_controls.is_admin(input.org, input.namespace)
    pending = input.include_pending and admin
    states: tuple[store.State, ...] = ("approved", "pending") if pending else ("approved",)
    found = await store.listing(
        input.org, input.namespace, name=input.name or "", states=states, cap=LIST_CAP
    )
    truncated = len(found) >= LIST_CAP
    entries: list[CompositeEntry] = []
    for row in found[: LIST_CAP - 1]:
        decl = dom.from_json(row.name, row.description, row.declaration)
        if decl is None:
            log.error("composite %s/%s %s does not parse", row.namespace, row.name, row.digest[:12])
            continue
        entries.append(_entry(row, decl, admin=admin))
    # Not a refusal: a refusal would tell the caller that pending versions exist.
    applied = (
        [Applied(field="include_pending", requested=True, served=False, reason=ADMIN_ONLY)]
        if input.include_pending and not admin
        else []
    )
    return CompositeListOutput(composites=entries, applied=applied, truncated=truncated)


# The audit builders read the answer as the transport passes it, the dumped response body,
# by index: a renamed answer field raises rather than audits a null.
def set_audit_subject(i: CompositeSetInput, response: dict[str, Any]) -> dict[str, Any]:
    """The name and the digest: never the description or a request, since the audit log
    outlives erasures and the digest names the version."""
    return {
        "name": i.name,
        "digest": response["digest"],
        "state": response["state"],
        "dry_run": i.dry_run,
        "parts": len(i.parts),
    }


def approve_audit_subject(i: CompositeApproveInput, response: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": i.name,
        "digest": i.digest,
        "superseded": response["superseded"],
        "changed": response["changed"],
    }


def remove_audit_subject(i: CompositeRemoveInput, response: dict[str, Any]) -> dict[str, Any]:
    return {"name": i.name, "digest": i.digest, "removed": response["removed"]}


# ---- the catalogue cards ----------------------------------------------------------------


def _card(row: store.CompositeRow, decl: dom.Declaration) -> CatalogCard:
    shown = _served(decl)
    return CatalogCard(
        type=CARD_TYPE,
        name=row.name,
        namespace=row.namespace,
        kind=CARD_TYPE,
        engine="native",
        owner="namespace",
        state="current",
        description=shown.description or None,
        date_kind="",
        composite=CompositeCardView(
            digest=row.digest,
            params=dom.params_schema(shown),
            example=example(shown, row.namespace),
            parts=[{"id": p.id, "kind": p.kind} for p in decl.parts],
        ),
    )


def _index_line(decl: dom.Declaration) -> str:
    """`<name> · composite read[ · parameters <a>, <b>] — <first sentence>` of the
    description as the card serves it, at most INDEX_LINE_MAX characters."""
    kind = "composite read"
    if decl.params:
        kind += f" · parameters {', '.join(p.name for p in decl.params)}"
    description = _served(decl).description or None
    return catalog_card.index_line(decl.name, kind, None, None, description)


async def _approved(
    org: str, namespaces: Sequence[str], names: Collection[str] = ()
) -> list[tuple[store.CompositeRow, dom.Declaration]]:
    cap = len(set(namespaces)) * (dom.COMPOSITES_PER_NAMESPACE_MAX + 1)
    rows = await store.serving(org, namespaces, names=names, cap=cap)
    out: list[tuple[store.CompositeRow, dom.Declaration]] = []
    for row in rows:
        decl = dom.from_json(row.name, row.description, row.declaration)
        if decl is None:
            log.error("composite %s/%s %s does not parse", row.namespace, row.name, row.digest[:12])
            continue
        out.append((row, decl))
    return out


class CompositeCards:
    """The catalogue's composite reads: a card per approved composite, and its index
    line."""

    card_type: ClassVar[catalog_card.CardType] = CARD_TYPE

    async def cards(
        self, org: str, namespaces: Sequence[str], *, names: Collection[str] = ()
    ) -> list[CatalogCard]:
        """The card of each approved composite of `namespaces`, or of each named in
        `names`, in the namespaces the request's principal reads: one read, then one reach
        check per namespace that holds one."""
        found = await _approved(org, namespaces, names)
        if not found:
            return []
        readable = set(
            await authz.readable_among(
                org, {row.namespace for row, _ in found}, unverified="composite_reach_unverified"
            )
        )
        return [_card(row, decl) for row, decl in found if row.namespace in readable]

    async def index_lines(self, org: str, namespace: str) -> list[IndexLine]:
        """A line of each approved composite, with no visibility applied: the catalogue
        section serves a line only through the card its reader is shown. No line until every
        live replica runs COMPOSITES_MIGRATION, since an earlier build's refresh would
        retire each line it did not produce; raises while the replicas cannot be read, so
        the refresh keeps the lines it has."""
        found = await _approved(org, [namespace])
        if not found:
            return []
        ready = await instances.fleet_state_cached(COMPOSITES_MIGRATION)
        if ready is None:
            raise BackendUnavailableError("the Loom servers' versions are not read yet")
        if not ready:
            return []
        return [IndexLine(CARD_TYPE, row.name, row.name, _index_line(decl)) for row, decl in found]
