"""A source card's admin fields: the description, tags, item descriptions, item tags and
authority grade a namespace admin sets on a document source (`knowledge.source.add` and
`.update`) or on a repository's document set (`code.repo.set_documents`), and the card
`knowledge.source.list` and `.inspect` answer (docs/features/knowledge.md, Source cards).

A sent text passes the lint before anything is written: a refusing finding answers 422
with every refusing finding and writes nothing, and an advising one is answered beside the
card. A stored text is linted again at every read with the phrases and operation names in
force, so a text a later phrase catches is left out of the card and named to admins.

Every write runs under the namespace's sources lease, reads the stored row under it and
writes one row through `catalog_store.card_row`, which keeps every column the write does
not change. Writes wait for every live replica to know the table (`require_cards_fleet`),
so no build that runs a namespace erasure misses a row."""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final, get_args

from pydantic import BaseModel
from pydantic import ValidationError as ModelError
from pydantic_core.core_schema import ErrorType

from server.auth import authz, machines
from server.core import ch, governance_journal
from server.core.ch import sequential_reads
from server.core.errors import BadConfigError, OverloadedError, ValidationError
from server.core.listed_names import quoted_name
from server.core.naming import fits_namespace
from server.identity.app.namespace_lifecycle import reach_of
from server.knowledge.api.models_catalog import CardLintFinding, SourceCardSummary
from server.knowledge.api.models_contract import TERMS_NOTE_MAX
from server.knowledge.api.models_sources import (
    KnowledgeSourceMailbox,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
)
from server.knowledge.app import (
    contract_admin,
    contract_view,
    document_rules,
    lifecycle,
    mail_guard,
    mode_advice,
)
from server.knowledge.domain import catalog_card as card
from server.knowledge.domain import contract_choice
from server.knowledge.domain import sources as domain
from server.knowledge.domain.card_tag_state import OwnerState, source_state_key, tags_pending
from server.knowledge.domain.catalog_card import CardFields, LintFinding
from server.knowledge.domain.contract_choice import CardContract
from server.knowledge.domain.source_links import KIND_HOSTS
from server.knowledge.domain.sources import LINEAR_LIFECYCLE_MIGRATION, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as store
from server.knowledge.store.catalog import CARD_DEFAULTS, CardRow
from server.memory.app.provenance import writer_actor
from server.observability import degradations
from server.observability.metrics import record_catalog_lint
from server.operations.base import Role
from server.settings import settings

CATALOG_CARDS_MIGRATION: Final = 284  # the migration that creates the card table
# The pydantic rules whose message names the rule and its bounds, never the value; a
# validator's own text (`value_error`, `assertion_error`, a custom type) may quote it.
_RULE_ERRORS: Final = frozenset(get_args(ErrorType)) - {"value_error", "assertion_error"}
_INSTRUCTS = "a card describes data and instructs no agent"
# The tail of a refusal's message, by the rule of its first refusing finding.
_WHY: Mapping[str, str] = {
    "too_long": "",
    "control_chars": "a card holds no hidden or control character",
    "registry_name": _INSTRUCTS,
    "loom_word": _INSTRUCTS,
    "agent_phrase": _INSTRUCTS,
    "foreign_url": "a card links only to the hosts its source reads",
}
_TAG_REASONS = frozenset({"reserved_prefix", "tag_syntax"})


@dataclass(frozen=True, slots=True)
class CardContext:
    # The live registration, read under the sources lease; None for a repository set.
    src: KnowledgeSource | None
    stored: CardRow | None  # the card's stored row, else None
    # The names of the namespace's active sources, read under the lease when a sent field
    # needs them (`CardUpdate.needs_names`); empty otherwise.
    names: frozenset[str] = frozenset()
    # The source's sync state, read under the lease when a sent field needs it
    # (`CardUpdate.needs_detail` or `needs_mail`); empty otherwise.
    detail: Mapping[str, Any] = dataclasses.field(default_factory=lambda: MappingProxyType({}))
    # A mail source's entries and facts, read under the lease when a sent field needs them
    # (`CardUpdate.needs_mail`); None otherwise.
    mail: mail_guard.MailContext | None = None


@dataclass(frozen=True, slots=True)
class CardUpdate:
    fields: tuple[str, ...]  # wire fields of knowledge.source.update that write the card
    # The column changes for the sent fields of this entry, from `ctx.stored`; raises the
    # entry's 422 refusals and writes nothing.
    changes: Callable[[CardContext, Mapping[str, Any]], Mapping[str, Any]]
    # A check of the sent fields of this entry that reads, run before `changes` under the
    # sources lease; raises the entry's 422 refusals.
    check: Callable[[CardContext, Mapping[str, Any]], Awaitable[None]] | None = None
    # What runs once a write changed one of the entry's columns, after the sources lease.
    after: Callable[[KnowledgeSource], None] | None = None
    # The card columns whose change runs `after`; empty for the columns its fields name.
    after_on: tuple[str, ...] = ()
    # The fields whose changes read `ctx.names`, when sent.
    needs_names: tuple[str, ...] = ()
    # Whether the entry's changes read `ctx.detail`.
    needs_detail: bool = False
    # The fields whose changes read `ctx.mail`, when sent.
    needs_mail: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Cards:
    """The cards `cards_of` read, by source name; both maps {} when they could not be
    read."""

    # Each card as an answer shows it.
    summaries: dict[str, SourceCardSummary] = dataclasses.field(default_factory=dict)
    # The contract columns each card's row holds, which the contract view reads; never
    # served as they are.
    contracts: dict[str, CardContract] = dataclasses.field(default_factory=dict)


def _fields(row: Mapping[str, Any] | None) -> CardFields:
    """The card a stored row holds; the blank card for none, and `unrated` for a grade a
    later build wrote."""
    if row is None:
        return CardFields()
    authority = row.get("authority")
    return CardFields(
        description=str(row.get("description") or ""),
        tags=tuple(row.get("tags") or ()),
        item_descriptions=dict(row.get("item_descriptions") or {}),
        item_tags={k: tuple(v) for k, v in (row.get("item_tags") or {}).items()},
        authority=authority if authority in card.AUTHORITIES else card.AUTHORITY_DEFAULT,
        examples=tuple(card.parse_examples(str(row.get("examples") or ""))),
    )


def _require_entries(fields: CardFields) -> None:
    """The stored maps after the merge, not only the request, hold at most
    ITEM_CARD_ENTRIES_MAX items."""
    for name in ("item_descriptions", "item_tags"):
        if len(getattr(fields, name)) > card.ITEM_CARD_ENTRIES_MAX:
            raise ValidationError(
                f"{name}: at most {card.ITEM_CARD_ENTRIES_MAX} items", reason="too_many_items"
            )


_TEXT_FIELDS = ("description", "tags", "item_descriptions", "item_tags", "authority")


def _text_changes(ctx: CardContext, sent: Mapping[str, Any]) -> dict[str, Any]:
    """The sent text columns merged over the stored card."""
    merged = card.merge_card(_fields(ctx.stored), **sent)
    _require_entries(merged)
    columns = {
        "description": merged.description,
        "tags": list(merged.tags),
        "item_descriptions": dict(merged.item_descriptions),
        "item_tags": {key: list(tags) for key, tags in merged.item_tags.items()},
        "authority": merged.authority,
    }
    return {name: columns[name] for name in sent}


async def _call_problem(src: KnowledgeSource, example: card.CardExample) -> str | None:
    """The first problem of the example's expected call as the probe sends it
    (`catalog_probe.call_input`), as its handler checks it before any read
    (`catalog_probe.check_before_read`) and as that handler refuses it once it reads, as
    the probe's viewer, the card its address names (`catalog_probe.check_shown`); None
    when it fits. An error of the card's read is not the call's: it raises."""
    from server.knowledge.app import catalog_probe  # catalog_probe imports this module

    try:
        _op, payload = catalog_probe.call_input(src, example)
        catalog_probe.check_before_read(payload)
    except ValidationError as e:
        return e.message
    except ModelError as e:
        first = e.errors(include_input=False)[0]
        said = first["msg"] if first["type"] in _RULE_ERRORS else "holds a value the op refuses"
        return f"{'.'.join(map(str, first['loc']))} {said}"
    try:
        await catalog_probe.check_shown(src, payload)
    except ValidationError as e:
        return e.message
    return None


async def _check_examples(ctx: CardContext, sent: Mapping[str, Any]) -> None:
    """Each sent example's expected call checked (`_call_problem`): the first one refused
    answers 422 `BAD_CONFIG` with reason `example_call_arguments` and the example's field,
    naming the first problem and no value sent."""
    src = ctx.src
    assert src is not None  # a repository set writes through _place_card, which takes none
    for i, example in enumerate(sent["examples"]):
        if example.expected_call is None or (problem := await _call_problem(src, example)) is None:
            continue
        field = f"examples[{i}].expected_call.arguments"
        raise BadConfigError(
            f"{field} do not fit {example.expected_call.op}: {problem}",
            reason="example_call_arguments",
            field=field,
        )


def _example_changes(ctx: CardContext, sent: Mapping[str, Any]) -> dict[str, Any]:
    """The sent examples, which replace the stored ones whole, once their check passed
    (`_check_examples`)."""
    return {"examples": card.examples_json(sent["examples"])}


def _start_probe(src: KnowledgeSource) -> None:
    from server.knowledge.app import catalog_probe  # catalog_probe imports this module

    catalog_probe.start(src)


def start_index(src: KnowledgeSource) -> None:
    """The catalogue index of the source's namespace refreshed, beside the caller."""
    # catalog_section reads the catalogue, which imports this module
    from server.knowledge.app import catalog_section

    catalog_section.start_refresh(src.org, src.namespace)


def _preferred_entry(namespace: str, entry: str) -> str:
    """A replacement of a source of `namespace` as stored, the name lower-cased: `name`
    for a source of `namespace`, however it was written, `namespace/name` for one
    elsewhere. 422 for any other shape."""
    home, sep, name = entry.strip().rpartition("/")
    name = domain.normalize_name(name)
    if not domain.valid_name(name) or (sep and not fits_namespace(home)):
        raise ValidationError(
            f"preferred_sources entry {domain.shown(entry)} is not 'name' or 'namespace/name'."
        )
    return f"{home}/{name}" if sep and home != namespace else name


def lifecycle_columns(
    namespace: str, name: str, sent: Mapping[str, Any], names: frozenset[str]
) -> dict[str, Any]:
    """The archive columns of source `name` of `namespace` that `sent` sets: the date
    ('' clears it) and the replacements once each in order. 422 for an entry of another
    shape, one that names the source itself, or a source of `namespace` that is none of
    `names`, its active sources; an entry of another namespace is not checked, since
    every read serves only the replacements its reader reaches."""
    changes: dict[str, Any] = {}
    if "archived_on" in sent:
        changes["archived_on"] = sent["archived_on"] or None
    if "preferred_sources" not in sent:
        return changes
    stored = list(dict.fromkeys(_preferred_entry(namespace, e) for e in sent["preferred_sources"]))
    if name in stored:
        raise ValidationError(
            "preferred_sources names this source itself; name the sources that replace it."
        )
    for entry in stored:
        if "/" not in entry and entry not in names:
            raise ValidationError(
                f"preferred_sources entry {domain.shown(entry)} names no source in "
                f"{quoted_name(namespace)}."
            )
    changes["preferred_sources"] = stored
    return changes


def _lifecycle_changes(ctx: CardContext, sent: Mapping[str, Any]) -> dict[str, Any]:
    if ctx.src is None:
        raise ValueError("a repository set takes no archive")
    return lifecycle_columns(ctx.src.namespace, ctx.src.name, sent, ctx.names)


def _mail_changes(ctx: CardContext, _sent: Mapping[str, Any]) -> dict[str, Any]:
    """A mail source's fields as merged over the stored ones and decided
    (`mail_guard.decide_sent`): the 422 of a refused mailbox, else the `mail` column."""
    mail = ctx.mail
    # A repository set writes its text fields alone, and `_context` reads the mail context
    # whenever a mail field is sent.
    if mail is None:
        raise RuntimeError("a source's card write with a mail field")
    mail_guard.require_none_refused(mail.after, mail.verdicts)
    return {"mail": mail.after.as_json()}


# Every card field of knowledge.source.update. A change that adds one appends its entry,
# and `update_card` writes every sent card field of every entry in one row.
CARD_UPDATES: tuple[CardUpdate, ...] = (
    # The text a card's index line holds: its description's first sentence and its items'.
    CardUpdate(
        _TEXT_FIELDS,
        _text_changes,
        after=start_index,
        after_on=("description", "item_descriptions"),
    ),
    CardUpdate(
        ("archived_on", "preferred_sources"),
        _lifecycle_changes,
        needs_names=("preferred_sources",),
    ),
    CardUpdate(("examples",), _example_changes, check=_check_examples, after=_start_probe),
    # A contract change moves the mode and tier the card's index line shows.
    CardUpdate(
        contract_admin.CONTRACT_FIELDS,
        contract_admin.changes,
        after=start_index,
        after_on=contract_choice.CONTRACT_COLUMNS,
        needs_detail=True,
    ),
    CardUpdate(mail_guard.MAIL_CARD_FIELDS, _mail_changes, needs_mail=mail_guard.MAIL_CARD_FIELDS),
)
CARD_FIELDS = tuple(f for u in CARD_UPDATES for f in u.fields)
REPO_CARD_FIELDS = ("description", "tags", "item_descriptions")  # a repository set takes no grade


def card_key_of_repository(repo_id: str) -> str:
    return f"repo:{repo_id}"


def card_fields_sent(input: BaseModel, fields: Sequence[str] = CARD_FIELDS) -> dict[str, Any]:
    """The card fields `input` sets, by name; {} for none."""
    return {f: v for f in fields if (v := getattr(input, f, None)) is not None}


def require_card_alone(input: KnowledgeSourceUpdateInput) -> None:
    """Card fields go in a call of their own: one atomic write under one role
    (`domain.changed_fields`)."""
    other = sorted(domain.changed_fields(input) - set(CARD_FIELDS))
    if other:
        raise BadConfigError(
            f"the card fields ({', '.join(CARD_FIELDS)}) are set in their own call: send "
            f"them without {', '.join(other)}",
            reason="card_alone",
        )


async def require_cards_fleet(sent: Mapping[str, Any] | None = None) -> None:
    """A card write waits for every live replica to run the card table's migration, so
    every build that erases a namespace deletes its cards. One whose `sent` fields give a
    tracker team's item tags waits for every replica to key a tracker copy by its team
    (`LINEAR_LIFECYCLE_MIGRATION`): an older one would stamp the team's copies without
    them under the card's digest, which a newer one then takes as applied."""
    item_tags = (sent or {}).get("item_tags") or {}
    teams = any(tags and key.startswith(card.TEAM_ITEM) for key, tags in item_tags.items())
    at = LINEAR_LIFECYCLE_MIGRATION if teams else CATALOG_CARDS_MIGRATION
    if not await machines.fleet_at(ch.get_client(), at):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )


async def _require_card_admin(org: str, namespace: str) -> None:
    if not await authz.row_in_scope(org, namespace, Role.ADMIN):
        raise await authz.scope_refusal(
            "a namespace administrator sets a source's card", Role.ADMIN, org, namespace
        )


@functools.cache
def registry_names() -> frozenset[str]:
    """Every operation's name; fixed at import, so the cache never goes stale."""
    from server.operations.registry import OPERATIONS_BY_NAME  # the registry imports this plane

    return frozenset(OPERATIONS_BY_NAME)


def phrases() -> tuple[str, ...]:
    """`catalog_lint_agent_phrases` as in force now: lower-cased, stripped, distinct."""
    raw = settings.catalog_lint_agent_phrases.split(",")
    return tuple(dict.fromkeys(p.strip().lower() for p in raw if p.strip()))


def _with_parents(host: str) -> list[str]:
    """`host` and every domain it is a subdomain of: a.b.c, b.c and c."""
    labels = host.split(".")
    return [".".join(labels[i:]) for i in range(len(labels))]


async def origins_for(src: KnowledgeSource, linked: Sequence[str]) -> tuple[str, ...]:
    """The hosts a source's card may link to, enough to judge texts that link to `linked`:
    a native kind's own hosts; for a worker source whose copies stay in its namespace,
    those of `linked` and their parent domains that its copies' links name, read only
    when a text links somewhere; none for a worker source whose copies are mirrored,
    since an answer that depended on them would disclose them."""
    if not domain.is_worker_source(src):
        return KIND_HOSTS.get(src.kind, ())
    if src.access != domain.NAMESPACE_ACCESS or not linked:
        return ()
    asked = {parent for host in linked for parent in _with_parents(host)}
    hosts = await catalog_store.source_link_hosts(
        src.org, src.namespace, domain.source_id_tag(src.source_id), sorted(asked)
    )
    return tuple(hosts)


def origins_for_repository(git_remote: str, link_template: str) -> tuple[str, ...]:
    """The repository remote's host and its document link template's host."""
    hosts = (card.link_host(git_remote), card.link_host(link_template))
    return tuple(dict.fromkeys(h for h in hosts if h))


def _texts(fields: Mapping[str, Any]) -> list[tuple[str, str, int]]:
    """(field, text, bound) of each text `fields` sends that is not empty."""
    texts = [("description", fields.get("description") or "", card.DESCRIPTION_MAX)]
    texts += [
        (f"item_descriptions.{key}", text, card.ITEM_DESCRIPTION_MAX)
        for key, text in (fields.get("item_descriptions") or {}).items()
    ]
    return [t for t in texts if t[1]]


def _examples(fields: Mapping[str, Any]) -> list[card.CardExample]:
    return list(fields.get("examples") or ())


def _example_texts(fields: Mapping[str, Any]) -> list[tuple[str, str, int]]:
    """(field, text, bound) of each text the examples in `fields` show (`example_texts`)."""
    examples = enumerate(_examples(fields))
    return [t for i, e in examples for t in card.example_texts(e, f"examples[{i}]")]


def linked_hosts(fields: Mapping[str, Any]) -> tuple[str, ...]:
    """The hosts the texts and the examples' texts in `fields` link to."""
    texts = [text for _, text, _ in (*_texts(fields), *_example_texts(fields))]
    hosts = (h for text in texts for h in card.link_hosts(text))
    return tuple(dict.fromkeys(h for h in hosts if h))


def _lint(fields: Mapping[str, Any], origins: Sequence[str] | None) -> list[LintFinding]:
    """The lint of the texts, tags and examples in `fields`; an empty text is not linted,
    and an example's texts take the refusing rules alone."""
    names, said = registry_names(), phrases()
    found = card.check_tags(fields.get("tags") or (), field="tags")
    for key, tags in (fields.get("item_tags") or {}).items():
        found += card.check_tags(tags, field=f"item_tags.{key}")
    for field, text, most in _texts(fields):
        found += card.lint(
            text,
            field=field,
            max_chars=most,
            origins=origins,
            registry_names=names,
            phrases=said,
        )
    for i, example in enumerate(_examples(fields)):
        found += card.check_example_tags(example.tags, field=f"examples[{i}].tags")
    for field, text, most in _example_texts(fields):
        findings = card.lint(
            text,
            field=field,
            max_chars=most,
            origins=origins,
            registry_names=names,
            phrases=said,
        )
        found += card.refusing(findings)
    return found


def _wire(findings: Iterable[LintFinding]) -> list[CardLintFinding]:
    return [CardLintFinding(**dataclasses.asdict(f)) for f in findings]


def _refusal(findings: list[LintFinding]) -> ValidationError:
    """The 422 of a card write with refusing findings, its reason and message from the
    first and `findings` naming every one."""
    first = findings[0]
    reason = first.rule if first.rule in _TAG_REASONS else "description_lint"
    if first.rule == "reserved_prefix":
        message = f"{first.field}: the prefix {first.detail} is set by Loom, not by hand"
    elif first.rule == "tag_syntax":
        message = (
            f"{first.field}: a tag is <prefix>:<value>: the prefix 1-{card.TAG_PREFIX_MAX} "
            "of a-z, 0-9, ., _ and -, starting with a letter or digit, the value "
            f"1-{card.TAG_VALUE_MAX} characters with no space, comma, control character or "
            "character that renders as nothing"
        )
    else:
        why = _WHY.get(first.rule, _INSTRUCTS)
        message = f'{first.field}: {first.rule} ("{first.detail}")' + (f"; {why}" if why else "")
    return ValidationError(
        message, reason=reason, findings=[f.model_dump() for f in _wire(findings)]
    )


def check_card(fields: Mapping[str, Any], *, origins: Sequence[str]) -> list[LintFinding]:
    """The lint of a card write's sent fields, each finding counted: 422 with
    `item_not_taggable` for item tags on a key whose copies carry no item key, or with the
    first refusing finding's reason (`reserved_prefix`, `tag_syntax`, else
    `description_lint`) and every refusing finding. Answers the advising findings."""
    for key, tags in (fields.get("item_tags") or {}).items():
        if tags and key.split(":", 1)[0] not in card.TAGGABLE_ITEM_TYPES:
            raise ValidationError(
                f"item_tags: {domain.shown(key)} names an item whose copies carry no item "
                f"key; {', '.join(card.TAGGABLE_ITEM_TYPES)} items take tags",
                reason="item_not_taggable",
            )
    found = _lint(fields, origins)
    for f in found:
        record_catalog_lint(f.rule, f.action)
    if refused := card.refusing(found):
        raise _refusal(refused)
    return found


def note_refusals(note: str) -> list[LintFinding]:
    """The refusing findings on a source's terms note (`terms.note`): those of a card's
    text, with no host a link may name, since the contract view that shows the note reads
    no origin of its source. An empty note has none."""
    if not note:
        return []
    found = card.lint(
        note,
        field="terms.note",
        max_chars=TERMS_NOTE_MAX,
        origins=(),
        registry_names=registry_names(),
        phrases=phrases(),
    )
    return card.refusing(found)


def check_note(note: str) -> None:
    """422 for a terms note a refusing finding holds (`note_refusals`), as for a card's
    text, each finding counted."""
    if refused := note_refusals(note):
        for f in refused:
            record_catalog_lint(f.rule, f.action)
        raise _refusal(refused)


def summary_for(
    fields: CardFields | None,
    *,
    admin: bool,
    items: bool = False,
    item_maps_for_all: bool = False,
    advice: Sequence[LintFinding] = (),
) -> SourceCardSummary:
    """The card as an answer shows it. Each stored text is linted again with the phrases
    and operation names in force (no origins: a link to a host the source later lost
    stays served): a caught text is left out, and named to an admin in `card_lint`. The
    item maps, and their findings, only when `items`, to an admin or with
    `item_maps_for_all` to anyone; `card_lint` only to an admin, with `advice`."""
    shown = fields or CardFields()
    names, said = registry_names(), phrases()

    def caught_in(text: str, field: str, most: int) -> list[LintFinding]:
        return card.caught_at_read(
            text, field=field, max_chars=most, registry_names=names, phrases=said
        )

    caught = caught_in(shown.description, "description", card.DESCRIPTION_MAX)
    summary = SourceCardSummary(
        description=None if caught else shown.description or None,
        tags=list(shown.tags),
        authority=shown.authority,
    )
    for i, example in enumerate(shown.examples):
        parts = card.example_texts(example, f"examples[{i}]")
        found = [f for field, text, most in parts for f in caught_in(text, field, most)]
        caught += found
        if not found:
            summary.examples.append(example)
    if items and (admin or item_maps_for_all):
        texts: dict[str, str] = {}
        for key, text in shown.item_descriptions.items():
            found = caught_in(text, f"item_descriptions.{key}", card.ITEM_DESCRIPTION_MAX)
            caught += found
            if not found:
                texts[key] = text
        summary.item_descriptions = texts
        summary.item_tags = {key: list(tags) for key, tags in shown.item_tags.items()}
    if admin:
        summary.card_lint = _wire([*caught, *advice])
    return summary


def shown_card(row: Mapping[str, Any] | None) -> SourceCardSummary:
    """A stored card as every reader is shown it, its item texts included: what its
    catalogue index lines say."""
    return summary_for(_fields(row), admin=False, items=True, item_maps_for_all=True)


def with_owner(
    summary: SourceCardSummary, row: Mapping[str, Any] | None, *, admin: bool
) -> SourceCardSummary:
    """`summary` with the owner fields of the stored `row`, the blank card's for None:
    `derived` to anyone, the owner webhook to an admin alone ('' for none)."""
    held: Mapping[str, Any] = row or CARD_DEFAULTS
    summary.derived = bool(held.get("derived"))
    if admin:
        summary.owner_webhook = str(held.get("owner_webhook") or "")
    return summary


def shown_examples(raw: str) -> list[card.CardExample]:
    """A card's stored examples (`raw`) as its answers show them (`summary_for`): each one
    whose texts no refusing finding holds now. The probe runs these, so each of its
    results indexes the list a reader sees."""
    stored = CardFields(examples=tuple(card.parse_examples(raw)))
    return summary_for(stored, admin=False).examples


async def cards_of(
    srcs: Sequence[KnowledgeSource],
    *,
    op: str,
    admin: Callable[[], Awaitable[bool]],
    items: bool = False,
    item_maps_for_all: bool = False,
) -> Cards:
    """The cards of one namespace's sources by name, from one read per list of names a
    parameter carries, with the contract columns of each. `admin`, the caller's role
    check, runs first, so the item maps, a card's largest columns, are read only where
    they are shown (`items`): to an admin, or to every caller with `item_maps_for_all`, as
    the catalogue shows an item's text to whoever sees the item. A list reads no map, and
    its `card_lint`, an admin's alone, names the description's findings alone. A source
    with no card answers the blank card. No card when the cards could not be read."""
    if not srcs:
        return Cards()
    shown = await admin()
    maps = catalog_store.ITEM_MAPS if items and (shown or item_maps_for_all) else ()
    try:
        rows = await catalog_store.read_shown_cards(
            srcs[0].org, srcs[0].namespace, [(s.name, s.source_id) for s in srcs], maps=maps
        )
    except Exception as e:  # noqa: BLE001 — the cards must not fail the sources' answer
        degradations.partial(op, "cards_unread", e)
        return Cards()
    own = {s.name: rows.get((s.name, s.source_id)) for s in srcs}
    pending = await _tags_pending(srcs, own, op=op)
    reach = reach_of(srcs[0].org)
    archives = await lifecycle.card_lifecycles(srcs[0].namespace, list(own.values()), reach)
    out = Cards()
    for (name, row), archive in zip(own.items(), archives, strict=True):
        out.summaries[name] = with_owner(
            summary_for(
                _fields(row),
                admin=shown and row is not None,
                items=items,
                item_maps_for_all=item_maps_for_all,
            ),
            row,
            admin=shown,
        )
        out.summaries[name].tags_pending = pending.get(name)
        out.summaries[name].lifecycle = archive
        out.contracts[name] = contract_choice.card_contract(row)
    return out


async def repository_summaries(
    org: str, namespace: str, card_keys: Sequence[str], *, op: str
) -> dict[str, SourceCardSummary] | None:
    """{card key: the card as a list shows it} of the repository sets `card_keys` of
    `namespace` (`repo:<id>`, no source id), a set with no card answering the blank one;
    None when the cards could not be read."""
    if not card_keys:
        return {}
    try:
        rows = await catalog_store.read_shown_cards(org, namespace, [(k, "") for k in card_keys])
    except Exception as e:  # noqa: BLE001 — the cards must not fail the sets' answer
        degradations.partial(op, "cards_unread", e)
        return None
    return {k: summary_for(_fields(rows.get((k, ""))), admin=False) for k in card_keys}


async def _tags_pending(
    srcs: Sequence[KnowledgeSource], rows: Mapping[str, Mapping[str, Any] | None], *, op: str
) -> dict[str, bool]:
    """Whether each namespace-wide source's copies may not all carry its card's tags yet
    (`card_tag_state.tags_pending`), from the catalogue leg's state row beside them. A
    mirrored source's row is in its mirror, whose state no answer reads, so it answers
    none; {} when the read failed."""
    org, ns = srcs[0].org, srcs[0].namespace
    homes = {
        s.name: (org, ns, source_state_key(s.source_id))
        for s in srcs
        if s.access == domain.NAMESPACE_ACCESS
    }
    if not homes:
        return {}
    try:
        states = await catalog_store.read_owner_states(list(homes.values()))
    except Exception as e:  # noqa: BLE001 — the copies' state must not fail the sources' answer
        degradations.partial(op, "tags_pending_unread", e)
        return {}
    return {
        name: tags_pending(
            OwnerState.parse(states[at]) if at in states else None,
            int((rows.get(name) or {}).get("version") or 0),
        )
        for name, at in homes.items()
    }


def changes_card(stored: CardRow | None, changes: Mapping[str, Any]) -> bool:
    """Whether `changes` sets a column of `stored`, or of the blank card for None, to
    another value: what a card write writes a row for."""
    base: Mapping[str, Any] = stored or CARD_DEFAULTS
    return any(base[column] != value for column, value in changes.items())


async def _write_card(
    org: str,
    namespace: str,
    key: str,
    source_id: str,
    stored: CardRow | None,
    changes: Mapping[str, Any],
) -> CardRow | None:
    """One row of `changes` over `stored`; nothing, and None, when no column changes. The
    caller holds the namespace's sources lease and read `stored` under it: the row
    written for `source_id`, or None."""
    if not changes_card(stored, changes):
        return None
    version = await catalog_store.card_next_version(org, namespace, key, source_id)
    row = catalog_store.card_row(
        stored,
        org,
        namespace,
        key,
        source_id=source_id,
        changes=changes,
        actor=writer_actor(),
        version=version,
    )
    await catalog_store.write_card(row)
    return row


async def write_changes(
    src: KnowledgeSource, stored: CardRow | None, changes: Mapping[str, Any]
) -> CardRow | None:
    """The one card write of a source: `changes` over `stored`, the row of the source's id
    the caller read under the namespace's sources lease (`_stored_card`), which it
    holds."""
    return await _write_card(src.org, src.namespace, src.name, src.source_id, stored, changes)


async def _changes(ctx: CardContext, sent: Mapping[str, Any]) -> dict[str, Any]:
    """The column changes of every entry with a sent field, each entry's check first; the
    first refusal wins."""
    changes: dict[str, Any] = {}
    for u in CARD_UPDATES:
        if asked := {f: sent[f] for f in u.fields if f in sent}:
            if u.check is not None:
                await u.check(ctx, asked)
            changes |= u.changes(ctx, asked)
    return changes


def _needs_names(sent: Mapping[str, Any]) -> bool:
    return any(f in sent for u in CARD_UPDATES for f in u.needs_names)


def _needs_detail(sent: Mapping[str, Any]) -> bool:
    return any(u.needs_detail and f in sent for u in CARD_UPDATES for f in u.fields)


async def _source_names(org: str, namespace: str) -> frozenset[str]:
    with sequential_reads():
        return frozenset(s.name for s in await store.list_sources(org, namespace))


def _needs_mail(sent: Mapping[str, Any]) -> bool:
    return any(f in sent for u in CARD_UPDATES for f in u.needs_mail)


async def _context(
    src: KnowledgeSource, stored: CardRow | None, sent: Mapping[str, Any]
) -> CardContext:
    """The context of a write of `sent` to `src`'s card, under the namespace's sources
    lease: the active source names, the sync state and a mail source's facts read only
    when a sent field needs them."""
    from server.knowledge.app.sources import sync_detail  # it imports this module

    names = await _source_names(src.org, src.namespace) if _needs_names(sent) else frozenset()
    mailed = _needs_mail(sent)
    detail = await sync_detail(src) if mailed or _needs_detail(sent) else MappingProxyType({})
    mail = await mail_guard.decide_sent(src.org, stored, sent, detail) if mailed else None
    return CardContext(src, stored, names, detail, mail)


async def _stored_card(org: str, namespace: str, key: str, source_id: str) -> CardRow | None:
    """The stored row of `key` written for `source_id`, read sequentially."""
    card = (namespace, key, source_id)
    with sequential_reads():
        return (await catalog_store.read_cards(org, [card])).get(card)


async def stored_card(src: KnowledgeSource) -> CardRow | None:
    """The stored card of the source's id, the row its next write starts from."""
    return await _stored_card(src.org, src.namespace, src.name, src.source_id)


async def update_card(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput
) -> KnowledgeSourceUpdateOutput:
    """`knowledge.source.update` with card fields, of a source of any kind: checked,
    linted, then written as one row under the namespace's sources lease."""
    # It imports this module.
    from server.knowledge.app.sources import card_update_registration, sources_lease

    require_card_alone(input)
    sent = card_fields_sent(input)
    mail = card_fields_sent(input, mail_guard.MAIL_CARD_FIELDS)
    if mail_guard.person_acts(mail):
        # Before any read: an agent, or any call not over HTTP, attests nothing.
        document_rules.require_person("mailbox_attestation")
    await _require_card_admin(input.org, input.namespace)
    if mail:
        # First: the mail migration is later than both migrations the card gate waits for,
        # so a fleet behind either is behind it too, and this refusal says the call stored
        # nothing.
        await mail_guard.require_fleet()
    await require_cards_fleet(sent)
    advice = check_card(sent, origins=await origins_for(src, linked_hosts(sent)))
    async with sources_lease(input.org, input.namespace):
        with sequential_reads():
            live = await store.get_source(input.org, input.namespace, src.name)
        if live is None or live.source_id != src.source_id:
            raise domain.source_not_found(input.namespace, src.name)
        stored = await _stored_card(live.org, live.namespace, live.name, live.source_id)
        ctx = await _context(live, stored, sent)
        changes = await _changes(ctx, sent)
        restrictive, widening = (
            mail_guard.journal_changes(live, ctx.mail.before, ctx.mail.after)
            if ctx.mail is not None
            else ([], [])
        )
        # A withdrawal is recorded before the card stops naming it, an attestation after.
        await governance_journal.record(restrictive)
        row = await write_changes(live, stored, changes)
        await governance_journal.record(widening)
    if row is not None:
        _after(live, stored or CARD_DEFAULTS, row)
    if modes := sent.get("modes"):
        # The advice a mode change settles goes, whether or not the rung moved.
        await mode_advice.clear(live, {n: c.rung() if c else None for n, c in modes.items()})
    shown = with_owner(
        summary_for(_fields(row or stored), admin=True, items=True, advice=advice),
        row or stored,
        admin=True,
    )
    shown.lifecycle = await lifecycle.card_lifecycle(
        live.namespace, row or stored, reach_of(live.org)
    )
    registration = await card_update_registration(live)
    # The contract as it stands after the write, to a call that changed it.
    contract = (
        contract_view.view(
            live, ctx.detail, contract_choice.card_contract(row or stored), admin=True
        )
        if any(f in sent for f in contract_admin.CONTRACT_FIELDS)
        else None
    )
    return KnowledgeSourceUpdateOutput(
        name=live.name,
        card=shown,
        contract=contract,
        mailboxes=_mailboxes(ctx.mail),
        **registration,
    )


def _mailboxes(mail: mail_guard.MailContext | None) -> list[KnowledgeSourceMailbox] | None:
    """The mailboxes a write of a mail source's fields answers; None for any other write."""
    return None if mail is None else mail_guard.shown(mail.after, mail.entries, mail.verdicts)


def _after(src: KnowledgeSource, before: Mapping[str, Any], row: Mapping[str, Any]) -> None:
    """Each `after` of an entry whose `after_on` columns the write changed, once, however
    many such entries name it."""
    hooks = [
        u.after
        for u in CARD_UPDATES
        if u.after is not None and any(before[c] != row[c] for c in u.after_on or u.fields)
    ]
    for hook in dict.fromkeys(hooks):
        hook(src)


async def check_add_card(
    org: str, namespace: str, name: str, kind: str, sent: Mapping[str, Any], *, dry_run: bool
) -> SourceCardSummary:
    """An add's card fields, before its probe: linted against the kind's hosts, the
    archive checked against the namespace's sources as they are now, and for a real add
    the fleet gate. Answers the card the add stores, with its advice."""
    advice = check_card(sent, origins=KIND_HOSTS.get(kind, ()))
    names = await _source_names(org, namespace) if _needs_names(sent) else frozenset()
    archive = lifecycle_columns(namespace, name, sent, names)
    if not dry_run:
        await require_cards_fleet(sent)
    fields = card.merge_card(CardFields(), **{f: sent[f] for f in _TEXT_FIELDS if f in sent})
    summary = summary_for(fields, admin=True, items=True, advice=advice)
    summary.lifecycle = await lifecycle.card_lifecycle(namespace, archive, reach_of(org))
    return summary


async def add_card_changes(src: KnowledgeSource, sent: Mapping[str, Any]) -> dict[str, Any]:
    """An add's card columns, checked again under the add's sources lease before it writes
    anything, so a refusal leaves no row."""
    return await _changes(await _context(src, None, sent), sent)


async def insert_add_card(src: KnowledgeSource, changes: Mapping[str, Any]) -> None:
    """An add's card, under the add's sources lease before the source row goes active: the
    first row of the new source id's card, whatever an earlier source of the name left."""
    await write_changes(src, None, changes)


async def repository_card(
    org: str,
    namespace: str,
    repo_id: str,
    sent: Mapping[str, Any],
    *,
    origins: Sequence[str],
    moved_from: str = "",
) -> SourceCardSummary:
    """`code.repo.set_documents`'s card of the repository's document set, keyed
    `repo:<repository>` with no source id, in `namespace`, where its documents go: with
    card fields sent, linted and written under the namespace's sources lease; the stored
    card either way. When the documents move there from `moved_from`, the card follows
    them in the same write (`_place_card`), so a call the sent fields refuse moves
    nothing."""
    key = card_key_of_repository(repo_id)
    if not sent and moved_from in ("", namespace):
        stored = await _stored_card(org, namespace, key, "")
        return summary_for(_fields(stored), admin=True, items=True)
    await require_cards_fleet()
    advice = check_card(sent, origins=origins) if sent else []
    row = await _place_card(org, key, moved_from or namespace, namespace, sent)
    return summary_for(_fields(row), admin=True, items=True, advice=advice)


async def move_card(org: str, card_key: str, from_ns: str, to_ns: str) -> None:
    """A repository set's card follows its documents to another namespace
    (`_place_card`)."""
    if from_ns == to_ns:
        return
    await require_cards_fleet()
    await _place_card(org, card_key, from_ns, to_ns, {})


async def _place_card(
    org: str, key: str, from_ns: str, to_ns: str, sent: Mapping[str, Any]
) -> CardRow | None:
    """Write a repository set's card in `to_ns` and answer it: the `sent` fields merged
    over the card it holds. When `from_ns` is another namespace and holds a card that is
    not blank, `to_ns` first takes every registered column of it, a later change's
    included, and the `from_ns` card is written back blank; a blank one moves nothing, so
    a move sent again after it ended keeps the card it moved. The merge refuses before
    either write. Under both namespaces' sources leases (`sources_leases`)."""
    from server.knowledge.app.sources import sources_leases  # it imports this module

    here, there = (from_ns, key, ""), (to_ns, key, "")  # a set holds no source id
    async with sources_leases(org, from_ns, to_ns):
        with sequential_reads():
            held = await catalog_store.read_cards(org, list(dict.fromkeys((here, there))))
        stored = held.get(there)
        moved = held.get(here) if from_ns != to_ns else None
        taken = {
            column: value for column, value in (moved or {}).items() if column in CARD_DEFAULTS
        }
        if taken == catalog_store.blank_changes():
            moved, taken = None, {}
        if sent:
            taken |= _text_changes(CardContext(None, moved or stored), sent)
        row = await _write_card(org, to_ns, key, "", stored, taken)
        if moved is not None:
            await _write_card(org, from_ns, key, "", moved, catalog_store.blank_changes())
    return row or stored


async def blank_card(src: KnowledgeSource) -> None:
    """A removed source's card written back blank for its id, every registered column at
    its default: removing a source removes its admin data. The caller holds the sources
    lease."""
    stored = await stored_card(src)
    if stored is not None:
        await write_changes(src, stored, catalog_store.blank_changes())
