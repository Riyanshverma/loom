"""namespace.set_inherited_ontology and namespace.ontology_verbs.

A namespace inherits every seed relation (docs/architecture/team-vocabulary.md#seed-relations).
`set_inherited_ontology` changes one of its states without editing its fields: follow
drops the namespace's copy of the relation fields, hide and show turn the relation off and
on in the namespace, and the memory-facts actions choose whether memory facts use its
aliases and inverse (`ontology_layers.transition`). It runs as a register does: under the
namespace's vocabulary claim, over the rows read under it, with the `if_match_sha256`
precondition, the term's code-ref rows written and its stored facts counted after the
claim is released, and with `dry_run` it answers and refuses as the change would and
writes nothing.

`ontology_verbs` lists the verbs the namespace's facts store that its vocabulary holds in
no form, so an admin can register them.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, NoReturn

from server.auth import context as auth_context
from server.core.ch import query_step_tag, sequential_reads
from server.core.datetimes import naive_utc_now_seconds, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import ValidationError
from server.identity.api.models_ontology_inherited import (
    NamespaceOntologyVerbsInput,
    NamespaceOntologyVerbsOutput,
    NamespaceSetInheritedOntologyInput,
    NamespaceSetInheritedOntologyOutput,
    OntologyVerb,
)
from server.identity.app import namespace_kinds, ontology_lease
from server.identity.app import namespace_ontology as onto
from server.identity.app.namespace_tune import PLAIN_NAME
from server.identity.app.request_scope import request_scope
from server.identity.domain import ontology_layers, relation_map, relations
from server.identity.domain.ontology_layers import (
    MEMORY_FACTS_ACTIONS,
    SEED_BY_NAME,
    Moved,
    Refused,
    Term,
    refs_live,
    term_of,
)
from server.identity.domain.relations import RelationDef
from server.identity.domain.vocabulary import DESCRIPTION_CHARS
from server.identity.domain.vocabulary_fold import key_text
from server.identity.store import namespace_tune
from server.identity.store import ontology as store
from server.identity.store.ontology_refs import RefRow
from server.observability import degradations

log = logging.getLogger(__name__)

_TEXT = {
    "own_hide": (
        "Not changed: {name} is {namespace}'s own term; retire it with namespace.register_ontology."
    ),
    "own_show": (
        "Not changed: {name} is {namespace}'s own term; restore it with "
        "namespace.register_ontology."
    ),
    "own_follow": "Not changed: {name} is {namespace}'s own term; it follows nothing.",
    "none": "Not changed: {namespace} inherits no term {name}.",
    "memory_facts_seed_only": (
        "Not changed: {name} is registered by {namespace}; it is always used for memory facts "
        "while accepted."
    ),
    "memory_facts_kind": (
        "Not changed: memory-facts use applies to relations from the seed only, and {name} is "
        "{namespace}'s {kind_word}."
    ),
    "not_copied": (
        "Not changed: {namespace} does not keep a copy of {name}; it already follows the seed."
    ),
    "not_copied_hidden": (
        "Not changed: {name} is hidden in {namespace}; show it first, then follow the seed."
    ),
    "not_hidden": "Not changed: {name} is not hidden in {namespace}.",
    "relation_reserved": (
        "Not changed: {name} is a decision relation that Loom writes from decision lineage, "
        "so {namespace} cannot hide it; it can drop a copy of its fields with follow, and "
        "choose its memory-facts use."
    ),
    "pending_copy": (
        "Not changed: {name} is pending in {namespace}; accept it with "
        "namespace.register_ontology, or drop the copy with follow, then choose its "
        "memory-facts use."
    ),
    "pending_copy_hidden": (
        "Not changed: {name} is a hidden pending copy in {namespace}; show it, accept it "
        "with namespace.register_ontology or drop the copy with follow, then choose its "
        "memory-facts use."
    ),
    "spelling_stored": (
        "Not changed: {name} would store its {role} {spelling} as {namespace}'s {other} does; "
        "retire {namespace}'s {other} and register the verb under another name, or keep "
        "{name} {kept}."
    ),
    "spelling_stored_seed": (
        "Not changed: {name} would store its {role} {spelling} as {other} does, which memory "
        "facts use in {namespace}; stop using {other} for memory facts first, or keep {name} "
        "{kept}."
    ),
    "spelling_stored_pending": (
        "Not changed: {name} would store its {role} {spelling} as {other} does, a pending "
        "copy in {namespace}; hide {other} first, or keep {name} {kept}."
    ),
    "spelling_stored_pending_reserved": (
        "Not changed: {name} would store its {role} {spelling} as {other} does, a pending "
        "copy in {namespace}; drop that copy with follow first, or keep {name} {kept}."
    ),
    "spelling_words": (
        "Not changed: {name} would match the same words ({spelling}) as {kind_word} {other} "
        "in {namespace}; retire {other} first, or keep {name} {kept}."
    ),
    "spelling_words_seed": (
        "Not changed: {name} would match the same words ({spelling}) as the seed relation "
        "{other} in {namespace}; hide {other} first, or keep {name} {kept}."
    ),
    "spelling_words_reserved": (
        "Not changed: {name} would match the same words ({spelling}) as the decision "
        "relation {other} in {namespace}, which is never hidden; keep {name} {kept}."
    ),
    "hide": "{name} stops applying in {namespace}: links refuse it, and no fact reads it.",
    "show": "{name} applies in {namespace} again, as it was before it was hidden.",
    "show_pending": (
        "{name} is pending in {namespace} again, as it was before it was hidden; accept it "
        "or follow the seed to apply it."
    ),
    "follow": "{name}: the seed's fields apply in {namespace}; memory-facts use does not change.",
    "use": "{name} is used for memory facts in {namespace}",
    "stop": "{name} is no longer used for memory facts in {namespace}",
    "stays": (
        "{namespace} takes {name}'s memory-facts use from the seed again; it stays not used here."
    ),
    "stays_own": (
        "{name} stays not used for memory facts in {namespace}, now chosen here; "
        "inherit_memory_facts gives the choice back to the seed."
    ),
    "unchanged": "Nothing to change: {name} already has that state in {namespace}.",
    "hidden_use": (
        "{name} is hidden in {namespace}; once shown, it is {used} for memory facts there."
    ),
}
# What keeps the spellings a refused change would take free.
_KEPT = {
    "use_for_memory_facts": "unused",
    "show": "hidden",
    "follow": "as its copy",
    "inherit_memory_facts": "used",
}
_ROLE = {"name": "name", "inverse": "inverse"}
_SECOND = timedelta(seconds=1)


async def handle_namespace_set_inherited_ontology(
    input: NamespaceSetInheritedOntologyInput,
) -> NamespaceSetInheritedOntologyOutput:
    if not onto.seed_name(input.kind, input.name):
        await _refuse_own(input)
    if relations.is_reserved(input.name) and input.action == "hide":
        # Links read a decision relation as the seed's whatever the namespace stores. Show
        # stays open: a row of the name an earlier build retired reads hidden, and show is
        # how its memory-facts use comes back.
        words = {"name": input.name, "namespace": input.namespace}
        text = _TEXT["relation_reserved"].format(**words)
        raise ValidationError(text, reason="relation_reserved", field="action")
    # Every action may store a status an older build reads as not accepted.
    await onto.require_layer_fleet()
    if input.dry_run:
        changed = await _change(input)
    else:
        async with ontology_lease.scope_lease(input.org, input.namespace):
            changed = await _change(input)
    out = changed.out
    if changed.moved is not None:
        # Counted once the claim is released: the namespace's other vocabulary saves never
        # wait on a read of its facts.
        consequence = await _consequence(input, *changed.moved)
        out = out.model_copy(update={"consequence": consequence})
    if changed.written is None:
        return out
    return await _follow_refs(input, out, changed.written)


@dataclass(frozen=True, slots=True)
class _Written:
    """The row an action stored under the claim, and what its code-ref rows follow from."""

    row: dict[str, Any]
    stored: dict[str, Any] | None  # the row before the action
    refs: onto.Refs  # the refs the row keeps, and how the caller sees them
    live: list[RefRow]  # the live ref rows read before the action


@dataclass(frozen=True, slots=True)
class _Changed:
    """What `_change` answers, before the consequence it leaves to the caller."""

    out: NamespaceSetInheritedOntologyOutput
    # the term before and after the change; None when it already had the asked state
    moved: tuple[Term, Term] | None = None
    # the row stored, for `_follow_refs`; None for a dry run or no change
    written: _Written | None = None


async def _refuse_own(input: NamespaceSetInheritedOntologyInput) -> NoReturn:
    """The refusal of an action on a term the namespace does not inherit: its own term,
    which the register retires and restores, or none."""
    with sequential_reads():
        stored = await store.read_entry(input.org, input.namespace, input.kind, input.name)
    words = {
        "name": input.name,
        "namespace": input.namespace,
        "kind_word": onto.KIND_WORD[input.kind],
    }
    if input.action in MEMORY_FACTS_ACTIONS and stored is not None:
        key = "memory_facts_seed_only" if input.kind == "relation_verb" else "memory_facts_kind"
        reason = "memory_facts_seed_only"
    else:
        reason, key = "not_inherited", "none" if stored is None else f"own_{input.action}"
    raise ValidationError(_TEXT[key].format(**words), reason=reason, field="name")


async def _change(input: NamespaceSetInheritedOntologyInput) -> _Changed:
    """The action over the rows read now: refused, answered unchanged when the term
    already has the asked state, or stored (with `dry_run`, only answered). The answer
    comes back without its consequence, which reads the namespace's facts."""
    org, ns, key = input.org, input.namespace, (input.kind, input.name)
    with sequential_reads():
        with query_step_tag("ontology.layers"):
            rows = await store.read_layers(org, ns, keys=[key], chars=DESCRIPTION_CHARS)
        layers = onto.LayersView(rows)
        stored = layers.stored(*key)
        live = await onto.live_rows(org, ns, stored)
    term = layers.terms.get(*key)
    assert term is not None  # every seed relation is a term
    refs = list((stored or {}).get("code_refs") or ())
    view = await onto.ref_view(org, refs, admin=True)
    previous = _entry(stored, view, live, input.name)
    moved = ontology_layers.transition(term, input.action)
    if moved is None:
        return _Changed(_answer(input, previous, previous, term, term, written=False))
    # As a register's: a change sent over a term changed since it was read is told who
    # changed it (409) before it is refused for a state the caller did not see.
    onto.check_precondition(input.name, input.if_match_sha256, stored, view)
    if isinstance(moved, Refused):
        raise _refusal(input, moved, term)
    row = _row(input, stored, moved)
    after = term_of(row)
    check_moved_spellings(input, layers, term, after)
    onto.check_count(stored, moved.status, layers)
    onto.check_entries(ns, stored, moved.status, layers)
    written: _Written | None = None
    if not input.dry_run:
        await store.insert_entry(row)
        onto.forget(org, ns)
        written = _Written(row, stored, onto.Refs(refs, view), live)
    entry = _entry(row, view, live, input.name)
    out = _answer(input, entry, previous, term, after, written=not input.dry_run)
    return _Changed(out, (term, after), written)


async def _follow_refs(
    input: NamespaceSetInheritedOntologyInput,
    out: NamespaceSetInheritedOntologyOutput,
    written: _Written,
) -> NamespaceSetInheritedOntologyOutput:
    """The code-ref rows of the row stored follow it once the claim is released, under
    their own leases, so no request holds two claims (as a register's,
    `namespace_ontology._answer`): a hide tombstones them, kept for the show that brings
    them back. When rows were written, the entry is served with the live rows they left."""
    org, ns, row = input.org, input.namespace, written.row
    key = (org, ns, input.kind, input.name)
    live_after = refs_live(str(row["status"]))
    if not await onto.write_ref_rows(
        key, live_after, written.stored, written.refs, written.live, _actor()
    ):
        return out
    with sequential_reads():
        live = await onto.live_rows(org, ns, row)
    return out.model_copy(update={"entry": _entry(row, written.refs.view, live, input.name)})


def _actor() -> str:
    auth = auth_context.current_auth()
    return auth.subject if auth is not None and auth.subject else ""


def _row(
    input: NamespaceSetInheritedOntologyInput, stored: Mapping[str, Any] | None, moved: Moved
) -> dict[str, Any]:
    """The row the action stores: the stored one at the new status, its relation fields
    cleared on a follow; a new one holds no field of its own, so it follows the seed."""
    now = naive_utc_now_seconds()
    held = dict(stored or {})
    fields = onto.relation_columns(RelationDef(input.name))
    if stored is not None and not moved.follow:
        fields = {k: held[k] for k in fields}
    return {
        "org": input.org,
        "namespace": input.namespace,
        "kind": input.kind,
        "name": input.name,
        "status": moved.status,
        "description": str(held.get("description") or ""),
        "cardinality": str(held.get("cardinality") or ""),
        "created_by": _actor(),
        "created_at": held.get("created_at") or now,
        # As a register's: the later of two writes holds the higher version.
        "updated_at": now
        if stored is None
        else max(now, to_naive_utc(stored["updated_at"]) + _SECOND),
        **fields,
        "usage_notes": str(held.get("usage_notes") or ""),
        "code_refs": list(held.get("code_refs") or ()),
        "transitive": int(bool(held.get("transitive"))),
        # every seed relation was accepted before the namespace stored a row of it
        "ever_accepted": 1,
        "entity_spec": "",
        "parent_type": "",
        "source": str(held.get("source") or ""),
    }


def check_moved_spellings(
    input: NamespaceSetInheritedOntologyInput, layers: onto.LayersView, term: Term, after: Term
) -> None:
    """A change that makes the relation's spellings count again is refused when one of
    them is taken: by the stored form of a verb memory facts use or a pending one
    (Use, Show back to a used state, a follow restoring the seed's aliases and inverse),
    or by the words of another term that applies (Show, follow)."""
    before = term.relation
    rel = after.relation
    if rel is None:
        return
    served = relations.inherited(rel)
    if _claims(after):
        claimed = _claims(term)
        known = (
            {s for s, _ in relations.inherited(before).spellings()} if before and claimed else set()
        )
        hit = layers.spelling_claims.collides(served, known=known)
        if hit is not None and hit.reason == "relation_spelling_taken":
            role = _ROLE.get(hit.field, "alias")
            origin = "seed" if hit.other in SEED_BY_NAME else "namespace"
            key = "spelling_stored"
            if origin == "seed":
                # a seed relation is never retired: one memory facts use is stopped, and a
                # pending copy, which Stop using refuses, is hidden, or dropped with follow
                # when it is a decision relation's, which no hide takes
                holder = layers.terms.get("relation_verb", hit.other)
                if holder is None or holder.status != "pending":
                    key = "spelling_stored_seed"
                elif relations.is_reserved(hit.other):
                    key = "spelling_stored_pending_reserved"
                else:
                    key = "spelling_stored_pending"
            text = _TEXT[key].format(
                name=input.name,
                namespace=input.namespace,
                role=role,
                spelling=hit.spelling,
                other=hit.other,
                kept=_KEPT.get(input.action, "as it is"),
            )
            raise ValidationError(
                text,
                reason="relation_spelling_taken",
                field="action",
                spelling=hit.spelling,
                other=hit.other,
                other_kind="relation_verb",
                other_origin=origin,
            )
    if input.action not in ("show", "follow"):
        return
    words = {key_text(w): w for w in (input.name, *served.aliases)}
    for r in layers.holders:
        if (r["kind"], r["name"]) == (input.kind, input.name):
            continue
        for w in (r["name"], *onto.row_aliases(r)):
            if (spelling := words.get(key_text(w))) is not None:
                # a seed relation is hidden, never retired, and a decision relation neither
                origin = "seed" if r.get("seed") else "namespace"
                key = "spelling_words"
                if origin == "seed":
                    reserved = relations.is_reserved(r["name"])
                    key = "spelling_words_reserved" if reserved else "spelling_words_seed"
                text = _TEXT[key].format(
                    name=input.name,
                    namespace=input.namespace,
                    spelling=spelling,
                    kind_word=onto.KIND_WORD.get(r["kind"], r["kind"]),
                    other=r["name"],
                    kept=_KEPT.get(input.action, "as it is"),
                )
                raise ValidationError(
                    text,
                    reason="relation_spelling_taken",
                    field="action",
                    spelling=spelling,
                    other=r["name"],
                    other_kind=r["kind"],
                    other_origin=origin,
                )


def _claims(term: Term) -> bool:
    """Whether the term's spellings claim their stored forms: a pending copy, or a relation
    memory facts use that is not hidden."""
    return term.status == "pending" or bool(term.memory_facts) and not term.hidden


def _refusal(
    input: NamespaceSetInheritedOntologyInput, why: Refused, term: Term
) -> ValidationError:
    key: str = why.reason
    if key in ("not_copied", "pending_copy") and term.hidden:
        key += "_hidden"
    text = _TEXT[key].format(name=input.name, namespace=input.namespace)
    return ValidationError(text, reason=why.reason, field="action")


async def _consequence(input: NamespaceSetInheritedOntologyInput, term: Term, after: Term) -> str:
    """What the change does here, in one sentence. A change of memory-facts use names the
    spellings that start or stop reading as the relation, with how many stored facts each
    holds when they can be counted (one read; a failure drops the counts)."""
    words = {"name": input.name, "namespace": input.namespace}
    if input.action == "show" and after.status == "pending":
        return _TEXT["show_pending"].format(**words)
    if input.action not in MEMORY_FACTS_ACTIONS:
        return _TEXT[input.action].format(**words)
    if after.hidden:
        return _TEXT["hidden_use"].format(
            **words, used="used" if after.memory_facts else "not used"
        )
    if bool(term.memory_facts) == bool(after.memory_facts):
        return _TEXT["stays_own" if after.memory_facts_own else "stays"].format(**words)
    rel = relations.inherited(after.relation or SEED_BY_NAME[input.name])
    spelled = _folded(rel)
    counts = await _counts(input, [form for _, _, form in spelled])
    head = _TEXT["use" if after.memory_facts else "stop"].format(**words)
    if not spelled:
        return f"{head}."
    lines = []
    for spelling, inverse, form in spelled:
        n = counts.get(form, 0) if counts is not None else None
        facts = "facts" if n is None else f"{n} stored fact{'' if n == 1 else 's'}"
        way = ", the other way" if inverse else ""
        if after.memory_facts:
            lines.append(f"{facts} written as {spelling} read as {input.name}{way}")
        else:
            lines.append(f"{facts} written as {spelling} no longer read as {input.name}")
    joined = "; ".join(lines)
    if after.memory_facts:
        return f"{head}; {joined}."
    return f"{head}; facts keep their verb, so {joined}."


def _folded(rel: RelationDef) -> list[tuple[str, bool, str]]:
    """(spelling, inverse, stored form) of each spelling a memory-facts use reads as the
    relation, besides its name: those stored apart from the name, each form once."""
    own = relation_map.stored_form(rel.name)
    seen: set[str] = {own}
    out: list[tuple[str, bool, str]] = []
    for spelling, inverse in ontology_layers.folds(rel):
        form = relation_map.stored_form(spelling)
        if form not in seen:
            seen.add(form)
            out.append((spelling, inverse, form))
    return out


async def _counts(
    input: NamespaceSetInheritedOntologyInput, forms: Sequence[str]
) -> dict[str, int] | None:
    """{stored form: stored facts} of `forms` under the caller's read scope; None when the
    read fails, noted on the answer: the change never waits on a count."""
    if not forms:
        return {}
    try:
        return await namespace_tune.relation_form_counts(
            input.org, input.namespace, scope=request_scope(), forms=forms
        )
    except Exception as e:  # noqa: BLE001 — a count never blocks the change
        degradations.partial("identity", "relation_counts_unread", e)
        log.warning("relation counts of %s unread: %s", input.name, error_summary(e))
        return None


def _entry(
    row: Mapping[str, Any] | None, view: onto.RefView, live: Sequence[Any], name: str
) -> Any:
    """The term as the list serves it: the namespace's row, or the seed relation itself."""
    if row is None:
        return onto.seed_served(SEED_BY_NAME[name])
    delivery = onto.delivery_for([row], unfiltered=False)
    return onto.served_entry(row, view, delivery, live if refs_live(str(row["status"])) else ())


def _answer(
    input: NamespaceSetInheritedOntologyInput,
    entry: Any,
    previous: Any,
    term: Term,
    after: Term,
    *,
    written: bool,
) -> NamespaceSetInheritedOntologyOutput:
    folds: list[str] = []
    # Memory facts read the spellings differently only when the use of a relation that
    # applies changes: not on a hidden one, nor when the use stays (an unchanged answer too).
    if (
        input.action in MEMORY_FACTS_ACTIONS
        and bool(term.memory_facts) != bool(after.memory_facts)
        and not after.hidden
    ):
        rel = relations.inherited(after.relation or term.relation or SEED_BY_NAME[input.name])
        folds = [s for s, _, _ in _folded(rel)]
    consequence = _TEXT["unchanged"].format(name=input.name, namespace=input.namespace)
    return NamespaceSetInheritedOntologyOutput(
        org=input.org,
        namespace=input.namespace,
        kind=input.kind,
        name=input.name,
        action=input.action,
        entry=entry,
        previous=previous,
        written=written,
        consequence=consequence,
        folds=folds,
        dry_run=input.dry_run,
    )


def set_inherited_audit_subject(
    input: NamespaceSetInheritedOntologyInput, response: dict[str, Any]
) -> dict[str, Any]:
    """The action and the term before and after it, as a register's subject holds them
    (`namespace_ontology.audited_entry`): no free text. A dry run is recorded too."""
    return {
        "kind": input.kind,
        "name": input.name,
        # the term histories word the action with the namespace it applies in
        "namespace": input.namespace,
        "action": input.action,
        "dry_run": input.dry_run,
        # the layer the action changes; only a namespace's yet, so readers never infer it
        "layer": "namespace",
        "before": onto.audited_entry(response.get("previous")),
        "after": onto.audited_entry(response.get("entry")),
        "written": bool(response.get("written")),
    }


async def handle_namespace_ontology_verbs(
    input: NamespaceOntologyVerbsInput,
) -> NamespaceOntologyVerbsOutput:
    """The verbs the namespace's facts store, under the caller's read scope, that its
    vocabulary holds in no form: no relation memory facts use resolves them, and no seed
    relation or row of the namespace spells them. Each on at least two memories, most
    memories first; `limit` 0 reads nothing."""
    forms = {s: relation_map.stored_form(s) for s in input.stored_form_of}
    out = NamespaceOntologyVerbsOutput(org=input.org, namespace=input.namespace, stored_forms=forms)
    if input.limit == 0:
        return out
    kinds = await namespace_kinds.kind_map(input.org)
    if (kinds.get(input.namespace) or "memory") != "memory":
        return out.model_copy(update={"skipped": "not_memory"})
    snap = await onto.load_snapshot(input.org, input.namespace)
    held = {*snap.relation_map.by_stored, *snap.relation_map.collisions}
    for t in snap.terms.by_key.values():
        if t.kind == "relation_verb" and t.relation is not None:
            # a seed relation's row with no relation field holds the seed's spellings
            spellings = relations.inherited(t.relation).spellings()
            held.update(relation_map.stored_form(s) for s, _ in spellings)
    rows = await namespace_tune.relation_verbs(
        input.org,
        input.namespace,
        scope=request_scope(),
        min_rows=2,
        name_pattern=PLAIN_NAME.pattern,
        per=1,
        limit=input.limit + 1,
        exclude=sorted(held),
    )
    verbs = [
        OntologyVerb(
            stored=str(r["relation"]), facts=int(r["triples"]), memories=int(r["memories"])
        )
        for r in rows[: input.limit]
    ]
    return out.model_copy(update={"verbs": verbs, "truncated": len(rows) > input.limit})
