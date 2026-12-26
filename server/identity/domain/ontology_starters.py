"""The starter vocabularies: two small `loom-ontology/1` documents Loom ships, which
`namespace.plan_ontology` and `namespace.apply_ontology` take as `starter`
(docs/features/team-vocabulary.md#starter-vocabularies).

A starter applies create-only: it adds the terms a namespace does not hold and keeps every
term it holds. A starter's seed relations (engineering's `caused_by` and `member_of`) are
`follow: seed` entries with `memory_facts: true`, so a namespace that applies it uses them
for memory facts, and an apply with `status: pending` still writes them accepted: a
pending row over a seed relation would be a pending copy, which hides the relation from
links. No term has usage notes or code refs, so a starter tells agents nothing until an
admin writes notes. Each term an apply writes records `starter:<name>@<version>` as its
source.

The documents are kept as YAML text, parsed once per process by the reader every file
takes (`ontology_doc.from_mapping`).

Pure.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, NamedTuple

import yaml

from server.core import yaml_shape
from server.identity.domain import ontology_doc
from server.identity.domain.ontology_doc import ParsedDocument

# What a term an apply of a starter writes holds as its source, before `name@version`.
SOURCE_PREFIX: Final = "starter:"

_ENGINEERING_1: Final = """\
format: loom-ontology/1
terms:
  - kind: entity_type
    name: service
    description: "A deployable unit that runs and serves requests; not a library."
  - kind: entity_type
    name: library
    description: "Code other code imports; it does not run on its own."
  - kind: entity_type
    name: api
    aliases: [endpoint]
    description: "An interface other code calls: an HTTP route, an RPC method, an event topic."
  - kind: entity_type
    name: datastore
    aliases: [database]
    description: "A database, table, queue or bucket that holds data."
  - kind: entity_type
    name: team
    aliases: [squad]
    description: "A group of people that owns systems."
  - kind: entity_type
    name: person
    description: "One named person."
  - kind: entity_type
    name: decision
    aliases: [adr]
    description: "A recorded technical decision."
  - kind: entity_type
    name: incident
    aliases: [outage]
    description: "An unplanned outage or degradation."
  - kind: relation_verb
    name: owns
    description: "The team or person is accountable for it."
    inverse: owned_by
  - kind: relation_verb
    name: depends_on
    description: "The first needs the second to work."
    transitive: true
    inverse: dependency_of
  - kind: relation_verb
    name: implements
    description: "The service or library provides the API or decision."
    inverse: implemented_by
  - kind: relation_verb
    name: governed_by
    description: "It must follow the decision or policy."
    inverse: governs
  - kind: relation_verb
    name: mitigates
    description: "The change or decision reduces the incident or risk."
    inverse: mitigated_by
  - kind: relation_verb
    name: caused_by
    follow: seed
    memory_facts: true
    description: "The incident happened because of the other one."
  - kind: relation_verb
    name: member_of
    follow: seed
    memory_facts: true
    description: "The person belongs to the team."
"""

_CUSTOMER_1: Final = """\
format: loom-ontology/1
terms:
  - kind: entity_type
    name: account
    aliases: [company, client, customer]
    description: "A customer organisation."
  - kind: entity_type
    name: person
    aliases: [contact]
    description: "One named person."
  - kind: entity_type
    name: ticket
    aliases: [case]
    description: "A support request."
  - kind: entity_type
    name: product
    description: "Something the business sells."
  - kind: entity_type
    name: subscription
    aliases: [plan]
    description: >-
      A paid plan an account holds; its renewal date is a fact about it, not a relation.
  - kind: entity_type
    name: deal
    aliases: [opportunity]
    description: "A sales opportunity."
  - kind: entity_type
    name: policy
    description: "A rule the business follows."
  - kind: relation_verb
    name: belongs_to
    description: "The ticket, person or subscription is part of the account."
  - kind: relation_verb
    name: reported_by
    description: "The ticket was raised by the person."
    inverse: reporter_of
  - kind: relation_verb
    name: escalated_to
    description: "The ticket was handed to the person or team."
  - kind: relation_verb
    name: governed_by
    description: "It must follow the policy."
    inverse: governs
"""

# Each starter's documents by version, in the order the picker lists them.
STARTERS: Final[Mapping[str, Mapping[int, str]]] = MappingProxyType(
    {
        "engineering": MappingProxyType({1: _ENGINEERING_1}),
        "customer": MappingProxyType({1: _CUSTOMER_1}),
    }
)


class Described(NamedTuple):
    title: str
    summary: str


# Loom's words for each starter, which the dashboard's picker and `loom ontology starters`
# print.
DESCRIBED: Final[Mapping[str, Described]] = MappingProxyType(
    {
        "engineering": Described(
            "Engineering",
            "Services, libraries, APIs, datastores, teams, incidents and decisions, with "
            "ownership and dependencies",
        ),
        "customer": Described(
            "Customer",
            "Accounts, contacts, tickets, products, subscriptions, deals and policies",
        ),
    }
)


def latest(name: str) -> int:
    """The newest version of the starter `name`."""
    return max(STARTERS[name])


def resolve(ref: str) -> tuple[str, int] | None:
    """The starter and version `ref` names, `name` or `name@<digits>` (the input's
    pattern), a bare name being its latest version; None for a starter or a version Loom
    does not ship."""
    name, _, version = ref.partition("@")
    versions = STARTERS.get(name)
    if versions is None:
        return None
    number = int(version) if version else latest(name)
    return (name, number) if number in versions else None


def label(name: str, version: int) -> str:
    """`name@version`, as a plan names the starter and its terms record it."""
    return f"{name}@{version}"


@functools.cache
def document(name: str, version: int) -> ParsedDocument:
    """The starter's document as a file states it, parsed once per process."""
    _root, data = yaml_shape.load_mapping(
        STARTERS[name][version],
        max_depth=ontology_doc.DEPTH_MAX,
        loader=yaml.CSafeLoader,
        what="the document",
    )
    return ontology_doc.from_mapping(data, {})
