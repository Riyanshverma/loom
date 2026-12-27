"""Server-side error taxonomy.

Mirrors the SDK's exception hierarchy at `sdk/python/loom/errors.py`: every
server `code` is a class the SDK deserializes via `errors.from_response`.
"""

from __future__ import annotations

import difflib
import itertools
import json
import logging
import time
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final, Literal, get_args

from server.core.listed_names import KEY_NOT_SHOWN, quoted_name, quoted_names, shown_loc
from server.core.refusals import next_step_for

if TYPE_CHECKING:
    from fastapi import FastAPI

    from server.core.read_envelope import BoundBy


class LoomServerError(Exception):
    """Base class. Subclasses set `code` (matches the SDK's `ERROR_CODES`)
    and `status_code`."""

    code: str = "INTERNAL_ERROR"
    status_code: int = 500

    def __init__(self, message: str = "", **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.extra: dict[str, Any] = extra

    def to_detail(self) -> dict[str, Any]:
        d: dict[str, Any] = {"code": self.code, "message": self.message}
        d.update(self.extra)
        return d

    def headers(self) -> dict[str, str] | None:
        """The retry hint on the standard header too, for any client or proxy."""
        hint = self.extra.get("retry_after_s")
        return {"Retry-After": str(hint)} if hint is not None else None


class ValidationError(LoomServerError):
    """422 — the body fails the op's input model, or the handler refuses a value it was
    sent, with `detail.reason` where the op names one. `decision.review` answers it with
    `reason` `not_a_decision` for a memory that is no decision, `hash` for an
    `if_match_sha256` that is not a 64-character content hash, `marked_wrong` for a review
    of a decision marked wrong by someone the caller cannot reopen for,
    `nothing_to_withdraw` for a withdraw with no confirmation or mark of the caller's
    standing, `no_change` for a correction that changes nothing, `key_change` for one
    that changes the category or scenario, `fields` for `fields` sent with an action other
    than `correct`, `reason` for a `reason` sent with an action other than `reject`, and
    `review_history_full` for a decision past the review record limit.
    `grants.create` answers it with `reason` `field_class_undefined`, with `field` and the
    `defined` classes, for a field class the deployment does not define, and
    `namespace.restore` for one a snapshot's grant lists; a source profile's apply, dry
    run or add answers it with that reason for a facet rule's `field_class`, and with
    `field_class_conflict`, with `field` and `classes`, for a field two rules, or another
    source of the namespace, give two classes.
    `memory.reject` answers it with `reason` `use_decision_review` for a decision the
    decision extractor mined, which `decision.review` marks wrong. `decision.record`
    answers it with `reason` `supersedes_proposed` for `supersedes` sent with stage
    `proposed`. `erasure.request` answers it with `reason` `preview_mismatch` for a
    speaker scope whose `preview_sha256` is not the hash of its preview's record with its
    selection, whose selection names a document the preview did not list, or whose
    `mirrors` names a mirror that is no live mirror of a namespace of the scope: build the
    request from the preview answer and send it unchanged. `erasure.speaker_preview`
    answers it with `reason` `preview_org_too_large` for `["*"]` over more namespaces with
    meetings or chats than `erasure_preview_org_max_namespaces` in the caller's view,
    naming and counting none: preview named namespaces (`namespace.list` lists them), 500
    at a time, or ask a platform admin to raise the setting.
    `memory.set_aside` answers it with `reason` `field_missing` and `field` for a call with
    no `reason` and no `restore`, or with reason `other` and no note, `note_sensitive` for a
    note that reads as a secret or other high-sensitivity text, and `not_a_kind` for a key
    whose readable rows are no requirement, hypothesis, experiment or decision.
    `experiment.record` and `memory.link` answer it with `reason` `planned_has_outcome` for
    a supports, validates or refutes outcome from a planned experiment.
    `namespace.register_ontology` answers it with `reason` `relation_fields_on_kind`,
    `relation_name`, `relation_endpoint`, `relation_direction`, `relation_attribute`,
    `relation_attributes_max`, `relation_alias_conflict`, `relations_max` or
    `relation_unreadable`, with the `field` at fault for a relation field, or
    `relation_reserved` for relation fields or a derived rule on a decision relation's
    name, which only decision lineage writes;
    `transitive_on_kind`, `aliases_on_attribute`, `description_too_long`, `code_refs_max`,
    `alias_taken` or `name_taken` (with the `other` entry they name); or, for a code ref,
    `ref_syntax`, `ref_repository_required`, `ref_repository_unknown`,
    `ref_repository_ambiguous`, `ref_not_indexed`, `ref_path_missing`, `ref_symbol_missing`
    or `ref_symbol_ambiguous`, with the ref's 1-based `index` and `text`; or, for an entity
    kind's spec (`entity`), `field_not_allowed` for one sent with another kind,
    `kind_name_invalid` for a name no entity address holds, the spec's first refusal
    (`key_pattern_invalid`, `field_name_invalid`, `duplicate_name`, `contact_attribute`,
    `tie_context_undeclared`, `contact_needs_person_kind` or `person_needs_contact_key`)
    with its `field` and every refusal in `refusals`, or `live_binding_invalid` with `field`
    `entity.live` for a live binding whose operation the kind's records cannot call with
    their key; or, for a derived rule (`derived`), `derived_relation_fields` for one sent
    with a relation field, `relation_kind_change` for a rule that would replace a live
    stored or seed relation or the reverse, `derived_path_too_long`, `first_step_optional`,
    `optional_before_required`, `unknown_relation` or `derived_of_derived` with the path's
    `field`, and `unknown_facet` for a `project` no source of the namespace declares, naming
    those that are in `declared` and `declared_more`; and nothing was written.
    `namespace.plan_ontology` and `namespace.apply_ontology` answer it with `reason`
    `document_too_large` for a document over 2 MiB and `document_invalid` for a document
    that is no `loom-ontology/1` file (with the 1-based `line` where the file has one),
    each with the `document` it refuses, `file` or `base`, and `document_invalid` for
    `keep_source` with `source`, `commit` or `starter`, `prune` with
    `mode: "create_only"`, neither or both of `document` and `starter`, or a starter with
    `base`, `prune`, `source` or `commit`, and `starter_unknown` for a starter Loom does not
    ship;
    `namespace.apply_ontology` answers it with `reason` `plan_refused`, the plan's `rows`
    and nothing written, for a term the plan refused or a conflict left unresolved. A
    register, a seed move or an apply that would leave a namespace more live terms than
    `namespace_ontology_entries_max` answers it with `reason` `ontology_entries_max`, its
    `count` and `limit`.
    `entity.decide` on entity addresses answers it with `reason` `address_and_name`,
    `decision_not_allowed`, `address_invalid`, `kind_mismatch`, `kind_unknown`,
    `pair_invalid` or `keep_invalid`, and its `field`. `facts.traverse` with `closure`
    answers it with `reason` `closure_needs_one_relation`, or `relation_not_transitive`
    with `relation`.
    `facts.list`, `facts.related` and `facts.traverse` answer it, with `entity_type`, for a
    type filter that names no accepted entity type (`entity_type_unknown`) or a pending one
    (`entity_type_pending`); an unanchored `facts.list` answers it with `reason`
    `entity_type_too_broad` for a type of more than 10,000 entities, or when the read of its
    entities passes its row cap: add subject, object or entity, or name a subtype (the
    first cause only). `memory.search` and `search.query` answer it so for an
    `entity_type` that names an accepted type in none of the namespaces they read, in the
    addressed namespace's words, and with `reason` `entity_type_scope` beside `scope`
    "shared", whose rows carry no entity type.
    `namespace.confirm_ontology` answers it with `reason` `ontology_not_accepted` for an
    entry that is not accepted. The assistant answers it with `reason` `question_too_long`
    for a question over 20,000 characters, `namespaces_over_limit` for a request naming
    more namespaces, the home namespace included, than `assistant_max_namespaces` (with
    `count` and `limit`), or a list of more than 100, and `default_namespaces_over_limit`
    (with `count` and `limit`) for a request naming none whose home namespace's default
    answer set is longer than that with it: an admin must shorten the set.
    `namespace.register` and `collection.settings_set` answer it with `reason`
    `namespaces_over_limit` (with `count` and `limit`) for a default answer set longer than
    `assistant_max_namespaces` counted with the namespace, and nothing was written.
    `assistant.feedback.submit` answers it with `reason` `note_too_long` (with `limit`) for
    a note longer than `answer_feedback_note_chars`, and `note_on_retracted` for a note
    sent with the label `retracted`; nothing was written. `delegation.grant` answers it
    with `reason` `nothing_to_approve` when the bot holds no namespace the person can read,
    or none of those shown any more, and nothing was written; `delegation.consent_link`
    with `reason` `link_too_long` for a `platform_user_hint`, return URL, client state and
    audiences that make a link longer than a sign-in carries, with `field` `audiences` when
    the link fits without them and `return_url` otherwise, and with `field` `audiences` and
    `reason` `consent_audience_kind` for a person audience, which a consent never binds, or
    `audience_unresolved` for an audience that is no group of the org, `everyone` or
    `public`, or for a group with no member.
    `delegation.admin_consent.set` answers it with `field` `bot` and `reason`
    `not_delegation_bot` for a bot not registered to read as people or `no_ceiling` for
    one that reads no namespace, `field` `expires_at` and `reason` `expires_at` for an end
    not after now or past `auth_delegation_max_days` ahead, `field` `group` and `reason`
    `group_unknown` for an id no group with members holds, and `reason`
    `too_many_group_consents` when the org holds 1000 live group consents; nothing was
    written. `delegation.revoke` answers it with `reason` `use_admin_consent_revoke` to an
    org admin who names a group consent that does not hold them:
    `delegation.admin_consent.revoke` ends it.
    `memory_schema.register` and `.propose` answer it with `reason` `invalid_link` and the
    `field` at fault for a `link` whose address field is no string identity field, whose
    title field is no other string field, or that a built-in record kind's schema
    declares, or with the relation's refusal (`relation_unknown`, `relation_retired`,
    `endpoint_type`, `derived_relation`, `relation_reserved`, `attribute_missing` for a
    relation that requires an attribute) at `link.relation`; nothing was written.
    `memory.record.write` answers it with `reason` `invalid_address` for a record of a
    schema that declares a `link` whose address field holds no item address or whose key
    makes an address over 2,048 characters, or with the relation's refusal, and nothing
    was written. `knowledge.links.confirm` answers it with `reason` `not_a_finding` for a
    record whose schema declares no link or that names no item, or with the relation's
    refusal; nothing was confirmed.
    A source card's write (`knowledge.source.add`, `.update`, `code.repo.set_documents`)
    answers it with `reason` `description_lint` for a description or a text of an example
    that instructs agents, names an operation or a `loom_` word, links to another origin
    or holds a hidden or control character, `reserved_prefix` for a tag of a prefix Loom
    sets itself and `tag_syntax` for a tag not of the form `<prefix>:<value>` or with a
    hidden or control character, these with `findings` naming every refusing finding,
    `item_not_taggable` for item tags on an item whose copies carry no item key, and
    `too_many_items`; nothing was written. A card field sent beside another change
    answers `BAD_CONFIG` with `reason` `card_alone`, and one sent to a connected or crawl
    add `card_after_add`; an example's expected call whose arguments its op does not take
    or refuses answers `BAD_CONFIG` with `reason` `example_call_arguments` and `field`.
    A source's declared rate sent beside another change answers `reason` `rate_alone`,
    and one the source does not take (a crawl source's, a method class its client never
    sends) `rate_budget`; `discover_org_wide` sent beside another change answers
    `discovery_alone`; `reads_as` beside another change than its `dry_run` or
    `preview_sha256` answers `reads_as_alone`, and `dry_run` or `preview_sha256` with
    neither `reads_as` nor `profile` `nothing_to_preview`. `knowledge.source.add` answers
    it with `reason` `tier_mismatch`, `tier` and `deployment_tier` for a source of another
    environment tier than the deployment's sent with no override reason: a namespace admin
    adds it with `tier_override_reason`, or the source takes the deployment's tier;
    nothing was written. `live.source.add` answers the same for a live source, and
    `live.source.rotate`, `.approve` and `.check` for one held for its tier, which a
    re-add that sets its tier or records an override reason resolves first; nothing was
    written. A tier change (`knowledge.source.update` with `tier` or
    `tier_override_reason`) sent beside another change answers `tier_alone`, with `fields`
    naming the others, and an `unfurl` option `unfurl_alone`; an unfurl host that is not
    one host name or IP literal answers `invalid_host`, one listed twice `duplicate_host`,
    and one the deployment's outbound host allowlist does not admit `host_not_allowlisted`,
    each with `field` naming its place. `knowledge.source.update` answers it with `reason`
    `reads_as_person` and `targets` for a `reads_as` mapping that adds a person, a
    `user:` target the source did not map that is an account's verified email or login
    handle or a verified alias of one: map a service identity, a shared identity or a
    group, and read as a person through their consented delegation; nothing was written.
    A source's link `profile` (`knowledge.source.add`, `.update`) answers it
    with the `field` at fault, such as `profile.links[0].relation`, and `reason`
    `relation_unknown`, `relation_retired`, `derived_relation` (a derived rule, computed at
    read and never stored), `relation_reserved` (a decision relation, which only decision
    lineage writes), `profile_endpoint_type`, `profile_attribute`, `profile_template`,
    `person_edges_off` or `rule_id_reserved`, and for its reference extractors with the
    `extractor` too: `extractor_duplicate` for an id two entries take,
    `extractor_default_unknown` for a default Loom does not ship, `extractors_max` (with
    `limit`) for more than the deployment runs, `rule_id_shared` for an id a field rule
    has, `profile_key_kind` for a key output's kind longer than 32 characters and
    `profile_key_kind_reserved` for one that names a source kind, `pattern_invalid`,
    `pattern_too_large` or `template_field` for a rule that does not compile,
    `container_invalid` for a container rule that names no container field,
    `extractor_version_reused` for an extractor id and version given to another rule, and
    for its backport rules `backports_kind` on a source of another kind than `github` and
    `backport_rule_invalid` for a rule a derive would not run as written, its `field`
    naming the rule and its part, such as `profile.backports[2].title`, and
    `worker_source_rule` for a strip rule or an extractor with a key output on a source
    assigned to a worker subject, whose put stores the text it was sent; an update
    answers `profile_alone` for `profile` sent beside another change than its `dry_run`,
    and `derivation_alone`, with `field` `derivation`, for `derivation` sent beside any
    other change; nothing was written.
    `knowledge.source.worker.put` answers it with `field` `access` and `reason`
    `namespace_source` for an access list sent to a source every reader of its namespace
    reads, and `knowledge.bulk_add` with `field` `source` and `reason`
    `access_needs_source` for an entry that carries an access list, which only a mirrored
    source's upload stores; nothing was written. Any document write answers it with
    `reason` `access_list_not_in_mirror` for a row that would store an access list
    outside a mirror, where every reader of the namespace would read it; nothing was
    written. `knowledge.source.worker_assign` and its preview answer `BAD_CONFIG` with
    `reason` `bound_above_cap`, `setting` and `limit` for a `permission_lag_bound_s`
    above the deployment's cap: send a bound within `limit` seconds, or have a platform
    admin raise the setting.
    `knowledge.get` with `links` answers it with `reason` `relation_unknown` and `field`
    `links.relations` for a relation the namespace does not register, naming the ones it
    does; nothing was read. `knowledge.get` of an entity address answers it with `reason`
    `entity_option` and `fields` for the fields of a document's read it was sent (`lines`,
    `chars`, `revision` and the like), which an entity record has none of; nothing was
    read. `knowledge.links.audit` answers it with `reason` `audit_args`
    for `sample_id` or `label` sent with an action other than `label`, and for action
    `label` sent without both; nothing was written.
    `knowledge.suites.publish` answers it with `field` and `case_id` for a case's pin:
    `reason` `pin_outside_namespace` for one that names another namespace, `pin_shape`
    for one without the field its kind names its item by or with one its kind does not
    use, `pin_repeated` for one that repeats an earlier pin of the case, `pin_not_found`
    for one that names no item of the namespace, and `pin_not_current` for one that asks
    for a revision that is not its item's current one.
    `code.repo.set_access` answers it with `reason` `nothing_to_change` for a call that
    sets no classification, join policy, `inherits_trunk_access` or `audience_grants`,
    `inherit_alone` for `inherits_trunk_access` sent beside an access change or
    `audience_grants`, `audience_alone` for `audience_grants` sent beside an access change,
    `nothing_to_preview` for a `dry_run` that neither turns a restricted branch's
    `inherits_trunk_access` on nor sets `audience_grants`, `inherit_not_allowed` with `why`
    `trunk` (the namespace is a trunk, or its repository has none), `classification` (the
    branch is classified otherwise than its trunk) or `join_policy` (its join policy is
    stricter than the trunk's), `preview_too_large` for a trunk or branch with more live
    grants than a preview counts, `audience_grants_spelling` for an entry that is not
    `group:<id>` or `public`, `audience_grants_everyone` for `everyone`, which is no
    audience grant, `audience_grants_inherited` for a branch that reads its trunk's
    audience grants, and `public_grant_restricted` for `public` on a restricted
    repository; nothing was written. A list of more than 16 audience grants, or an entry
    empty or past 140 characters, fails the input model and carries no reason.
    `knowledge.suites.decision_sample` answers it for a `draw` with `reason` `window` for an
    item-time window that is empty or wider than 366 days, and `unknown_source` with
    `source` for a source name the namespace does not hold; nothing was written.
    `knowledge.suites.decision_label` answers it with `reason` `invalid_labels` and the
    problems in `lines` for decisions whose spans or pointers do not fit the item's set,
    or whose `revisions` name no revision of an item they are read from, and
    `review_in_queue` for a label of a sampled decision, which `decision.review`
    reviews.
    `live.query` answers it with `reason` `limit_exceeded`, `setting`
    `live_query_max_calls` and `limit` for a request with more calls than that setting
    allows; nothing was run. A page read of a `live.query` handle answers it with `reason`
    `handle_expired`, `expired_at` and, for the caller that stored the handle while its
    rows are kept, `next`, the call that makes the result again.
    `knowledge.search` and `search.query` answer it, before any search read, with `reason`
    `unknown_facet`, `field`, `declared` (at most 50 names) and `declared_more` for a
    `facets` or `facet_counts` field no source in scope declares, `facet_value_invalid`
    with `field` and `types` for a value or bound the field's types do not take,
    `facet_range_type` for a range over a field that is no number, duration, datetime or
    version, `facet_type_conflict` for a range over a field the sources declare as two
    types, `facet_past_time` for `facets` or `facet_counts` beside a time field, and
    `limit_exceeded` with `setting` `knowledge_facet_count_max_fields`, `limit` and `count`
    for more counted fields than that setting allows, and with `reason`
    `person_grouping_denied`, `fields` and `denied_in` for a count over a person-typed
    field while a namespace the search reads denies person grouping (each such namespace
    gets an audit row `knowledge.person_grouping_refused`). `knowledge.query` answers it
    for a `facets` dataset, before any statement over its items, with `reason`
    `facet_dataset_alone` for a plan that reads it beside another dataset, a join or a
    select, `unknown_source` with `field` `sources`, `index` and `nearest` for a name that
    is no live source of the namespace, of one of `kinds` when it names any,
    `unknown_facet` as a search does, `facet_type_conflict` with `field` and `types` for a
    field the dataset's sources declare as two types, `facet_filter_op` with `field` for a
    filter other than `eq`, `in`, `lt`, `le`, `gt`, `ge`, `is_null` and `not_null`,
    `aggregate_type` with `field` and `fn` for an aggregate the field's type does not
    take, `facet_value_invalid` or `facet_range_type` for a filter value as a search
    does, and `person_grouping_denied` for a `group_by` over a person-typed field as a
    search does. `knowledge.synthesize` answers it with `reason` `facets_not_served` for a
    `facets` dataset, which `knowledge.query` reads; nothing was read.
    `live.source.add` and `live.source.rotate` answer it with `reason` `checklist` and
    `checks` (each check's number, verdict, sentence and the statement that fixes it) for
    a check the target failed, `check_timeout` for a checklist past its bound, and
    `engine_unavailable` for an engine this build does not serve; `live.source.add` with
    `credential_required` for a call that must send the credential, and with
    `engine_unavailable` for a mapped source on a deployment without the Postgres storage
    authority or without a source worker of that worker id. Nothing was stored, and a
    rotate keeps the stored credential. `live.source.set_spec` answers it with `reason`
    `spec_invalid` and `findings` (each finding's field, rule, detail, operation id and
    sentence) for a spec that fails its checks, `attestation_missing` and `operation` for
    a mapped operation sending a POST that `attest_read_posts` does not attest only reads,
    `card_unknown` with `field` for card text that names a table the source may not read
    or a column its table lacks, `description_lint` with `findings` for the source's
    description, a table's card text, an operation's title, description, tags or
    parameter description that instructs agents, names an operation or a `loom_` word,
    links anywhere or holds a hidden or control character, and, for a declared entity
    catalogue, its first problem's code (`catalogue_operation_unknown`,
    `catalogue_operation_parameters`, `catalogue_operation_audience`,
    `catalogue_needs_service_identity`, `catalogue_kind_unknown`,
    `catalogue_attribute_not_identity`, `catalogue_attribute_unmapped`,
    `catalogue_match_key_unknown` or `catalogue_column_unknown`) with each problem's
    `code` and `operation` in `problems`; `live.source.approve` with `digest_mismatch` for
    a digest that is not the source's pending spec, `spec_incomplete` for a pending spec
    whose stored rows no longer give its digest, `spec_invalid` for one the source's
    limits no longer allow, and `check_failed` with `checks` for an operation whose golden
    parameters do not return its declared columns; both with `bound_operation_audience`
    for a spec that gives an operation an entity kind binds to an audience, and
    `engine_unavailable` for an engine that serves no spec. Nothing was stored.
    `knowledge.composite.set` answers it with `reason` `too_many_parts` with `limit`,
    `sent` and `setting` `knowledge_composite_max_parts`,
    `invalid_part` with `part` and `field` (and `parts`, each refused part's errors, for a
    request its op's input refuses), `undeclared_parameter` with `part`, `binding` and
    `param`, `unknown_part` or `forward_reference` with `part`, `binding` and `names`,
    `nested_composite` with `part`, and `too_many_composites` with `limit`; nothing was
    stored. `knowledge.composite.approve` answers it with `reason` `description_lint` and
    `findings` for a description the card lint refuses, and `too_many_composites` with
    `limit` for a superseded version that brings back a name with no pending or approved
    version while the namespace holds its limit of names; nothing changed.
    `knowledge.source.held` answers it with `reason`
    `item_id_missing` for a release or a purge with no `item_id`, `held_item_purged` for a
    release of a purged item and `held_item_released` for a purge of a released one;
    nothing was written.
    `grants.approve`, `grants.invite` and an invitation's accept, a namespace adoption,
    `namespace.join` (a join over a row held under `public`), `namespace.register` and a
    `grants.create` to an email whose account signs in under the handle `public` answer it
    with `reason` `public_reserved` for the reserved subject `public`: no grant is written
    under it but a collection's confirmed public grant (`grants.create` of `public` with
    its dry run's `preview_sha256`), and no new account takes it as its
    owner or its name (self-signup and an org claim too); nothing was written.
    `audit.reads` answers it with `reason` `window_invalid` for a window that ends at or
    before it starts once `since` is moved up to the receipt retention, or for a `since`
    or `until` a DateTime column does not hold (before 1970-01-01 or past 2106-02-07,
    before or after its rounding up to a whole second), and with `page_expired` for a
    continuation sent later than the continuation lifetime after its page: start again
    from the first page.
    `compliance.export` and its pack route answer it with `reason` `window_invalid` for a
    window that ends at or before it starts once `until` is clamped to now,
    `window_too_wide` with `days` and `max_days` for one longer than
    `compliance_export_max_window_days`, and `pack_too_large` with `sections` and
    `max_bytes` when the estimate passes `compliance_export_max_bytes`: narrow the window or
    drop sections. A pack that grows past it while it streams stops there instead.
    `audit.list` answers it with `reason` `term_kind_missing` and `field` `term_name` for a
    `term_name` sent without `term_kind`, with `term_beside_document` and `field`
    `term_kind` for a term sent beside `document`, `document_source` or `document_day`,
    and with `mirror_purges_without_namespace` and `field` `mirror_purges` for
    `mirror_purges` sent without `namespace`.
    `grants.create` answers it with `reason` `nothing_to_preview` for `dry_run` or
    `preview_sha256` sent with a subject other than `public`, whose grant has no dry run,
    and with `public_grant_restricted`, `public_grant_role` or `public_grant_field_classes`
    for a grant to `public` of a restricted collection, of a role above viewer or that
    lists `field_classes`; nothing was written.
    Every read op, and `erasure.speaker_preview`, answers it with `reason`
    `reply_budget_too_small` (`ReplyBudgetTooSmallError`) when the reply does not fit its
    reply budget with one item kept, clipped where it can be, or its text through its first
    non-blank character or a page of the whitespace before it, or an answer that is never
    cut does not fit whole.
    `search.query` and `knowledge.search` answer it with `reason` `limit_exceeded`
    (`LimitExceededError`) and `field`, `setting`, `limit` and `sent` for a `top_k`, or a
    count of `sources` or `kinds`, past the setting that bounds it (`search_top_k_max`,
    `search_sources_max`), and with `reason` `unknown_source`, `field`, the 0-based `index`
    of the first refused entry and `nearest` (up to five readable source names close to
    it, which the message lists too) for a source name that is not one the caller can
    read: the same answer whether the source does not exist or sits where the caller
    cannot read. Both answer it with `reason` `key_kind_needs_query` and `field` `kinds`
    for a key kind a readable source declares sent with a query that holds no term.
    `search.query` answers it with `reason` `sources_without_section` and `field` for
    `sources` or `kinds` sent with `sections` that hold no section they filter
    (`knowledge`, `catalog`, or the live sources). With a link filter both answer
    it with `reason` `relation_unknown` and `field` `linked_to.relations` or
    `not_linked.relations` for a relation the addressed namespace does not register,
    `link_filter_address` and `field` `linked_to.address` for an address no link can
    name, `limit_exceeded`, `field`, `setting` `knowledge_links_traverse_max_nodes` and
    `limit` for an item with more links, or more candidate documents holding a link,
    than that setting, and `link_filter_candidates` and `field` `not_linked` for a search
    with more candidate documents than one `not_linked` reads; the message names the
    narrowing to send, and nothing was searched. A read that takes `fields` answers it with
    `reason` `unknown_field`, `field` (the first unknown name sent), `unknown_fields` and
    `known_fields` for a name the op does not serve, before any read.
    `insights.query` answers it with `reason` `limit_exceeded` (`field` `doc_sets`) for
    more document sets than `insights_doc_sets_max`, and with a search's refusals of a
    set's fields (its `limit_exceeded` and `unknown_source` for `sources` and `kinds`
    among them) with the set's `name`; with `DocSetRefusedError` and `name`, `reason`
    `doc_set_unsupplied` for a statement that reads `docs_<name>` after FROM or JOIN while
    `doc_sets` names no such set, `doc_set_unreferenced` for a set the statement never
    reads that way, and `doc_set_no_word` for a set whose `query` holds no letter or
    digit.
    Every content read, and `GET /v1/knowledge.download`, answers it with `reason`
    `audience_unresolved` and `field` `audience` for an audience that names no group of
    the org with a member, no person of the org, or whose membership could not be read,
    in the same words for each, and for one that is no audience at all: post nothing
    under it. `webhook.register` answers it with `reason` `egress_refused` for a URL whose
    host the outbound host allowlist does not list while `outbound_hosts_mode` is
    `enforce`.
    `run.begin` answers it with `reason` `parent_is_self` for a `parent_run` that names
    the run it opens, and `parent_chain_too_long` for a begin whose chain of runs, with
    this run and the runs it already continues, would pass 16.
    `namespace.restore` and `namespace.rollback` answer it with `reason` `forgotten` for
    rows whose value a previous deletion refuses, with `refused_rows`, the first 50 of
    them by `memory_key`, `agent`, `user_id` and `session_id`, and `refused_rows_total`,
    the count of all (`server.memory.domain.refused_rows`): no memory is written.
    `erasure.suppressions_remove` with `address` answers it with `reason`
    `confirm_is_entry_id` for a `confirm` equal to the entry id, `confirm_required` for one
    other than the address, `link_not_recognised` for a link that resolves to no address
    the caller is shown, in Check a link's words, `link_ambiguous` with `addresses` for one
    that resolves to more than one, `address_not_kept_out` with `entry_id` for an address
    the entry does not keep out and `address_keeps_units` for one it keeps the person's
    words out of alone; nothing was removed.
    `memory.set`, `memory.pin` and `knowledge.upsert` answer it when the write's label cannot
    be computed or stored, with `namespaces` naming what the writer read or declared:
    `derivation_required`, `derivation_unknown`, `derived_from_mirror` and
    `label_too_wide` (`DerivationRequiredError` and the classes after it); `label_shadow`
    for `labels` or `derived_from` naming a derived shadow, `label_person` for an item of
    `derived_from` whose namespace is a person's label entry (`user:`), or for such an
    entry in the `labels` of a writer under the person rules, `label_alias` for
    `@me` from a writer with no personal collection, `declares_derivation_required` for
    `derived_from_complete` from a writer not registered with `--declares-derivation`, and
    `person_entry_user` for a write whose label holds a person's entry while the request
    names another `user_id`. Nothing was written.
    `knowledge.source.worker.put` answers `derivation_required` (cause `derived_source`)
    for an upload its derived source needs a declaration for, `derived_from_mirror` for a
    mirror's copy whose label names or drops a namespace, and `label_too_wide` (cause
    `source_copy`) for a namespace source's copy whose label names one; the turn goes on.
    `memory.bulk_set`, `memory.import` and `knowledge.bulk_add` answer each of these
    reasons on the entry it refuses, the others stored, and `labelled_entries_over_limit`
    on each entry past the first 200 of a `memory.bulk_set` or `knowledge.bulk_add` call to
    be written alone for their labels, which another call writes."""

    code = "VALIDATION_FAILED"
    status_code = 422


class DerivationRequiredError(ValidationError):
    """422 VALIDATION_FAILED, reason `derivation_required`: a bot's write that declares no
    derivation while its run recorded no read, or that declares content from outside Loom
    (`labels: []`) after its run read; `namespaces` names what its run read, empty when it
    read nothing. A personal agent's write that sends no run and declares nothing, into a
    namespace that labels people's writes, names that setting in `setting`
    (`label_person_writes`). An entry of a source that carries content built from Loom
    reads that sends neither `labels` nor `derived_from_run` names `cause`
    `derived_source`. Over MCP the message is `mcp_message`, which names only the fields
    MCP lists."""

    def __init__(
        self,
        message: str,
        *,
        namespaces: Sequence[str] = (),
        mcp_message: str = "",
        setting: str = "",
        cause: str = "",
    ) -> None:
        extra: dict[str, Any] = {"setting": setting} if setting else {}
        if cause:
            extra["cause"] = cause
        super().__init__(
            message, reason="derivation_required", namespaces=list(namespaces), **extra
        )
        self.mcp_message = mcp_message


class DerivationUnknownError(ValidationError):
    """422 VALIDATION_FAILED, reason `derivation_unknown`: `derived_from_run` names no run
    the writer may cite. An unknown run, another org's, one past retention, and another
    writer's, unless that writer named this one its companion writer and the run or a run
    it continues recorded a read, share one body, `namespaces: []`."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="derivation_unknown", namespaces=[])


class DerivedFromMirrorError(ValidationError):
    """422 VALIDATION_FAILED, reason `derived_from_mirror`: the write's label would name an
    access-mirrored namespace (`namespaces`), whose items each have their own readers."""

    def __init__(self, message: str, *, namespaces: Sequence[str]) -> None:
        super().__init__(message, reason="derived_from_mirror", namespaces=list(namespaces))


class LabelTooWideError(ValidationError):
    """422 VALIDATION_FAILED, reason `label_too_wide`: the write's label cannot be stored.
    `cause` says why: `width`, more namespaces after the removals than `limit`
    (`write_label_max_namespaces`); `reads`, a run's record holds more namespaces than a
    label is computed from; `persons`, the label names more than one person, from the
    reads, the declared labels or the cited items (`limit` 1); `source_copy`, a source
    worker's copy, which is stored in its namespace, names one (`limit` 0). Not
    retryable."""

    def __init__(self, message: str, *, namespaces: Sequence[str], limit: int, cause: str) -> None:
        super().__init__(
            message,
            reason="label_too_wide",
            namespaces=list(namespaces),
            limit=limit,
            cause=cause,
        )


class AudienceRequestError(ValidationError):
    """400 — a content read's `audience` field and its `X-Loom-Audience` header name
    different audiences (`reason` `audience_conflict`, `field` `audience`): send one, or
    the same in both. The code stays `VALIDATION_FAILED`."""

    status_code = 400


class AudienceRequiredError(AudienceRequestError):
    """400 — a bot registered to require an audience (`require_audience`) sent a call that
    answers content (a write such as `memory.set` included), or
    `GET /v1/knowledge.download`, that names none by its field, its `X-Loom-Audience`
    header or its token (`reason` `audience_required`, `field` `audience`): send the
    audience. Counted in `loom.auth.refusals` too. The code stays `VALIDATION_FAILED`."""


class SelfLinkError(ValidationError):
    """422 — `memory.link` names one key at both ends of an edge, or as its own successor:
    a key never links to itself, and nothing was written. `field` is `to_key` for equal
    ends, or `successor_key` for a re-point whose successor is the edge's `from_key`. A
    tombstone of a self link stored before this refusal is accepted."""

    code = "SELF_LINK"
    status_code = 422


class VectorInputTooLargeError(ValidationError):
    """422 — an entity filter exceeds 64 raw names, or its summary seeds exceed 256
    distinct names. Narrow the query or filter; the names asked are never truncated
    (a name's cluster above 256 names is cut, noted `identity_capped`)."""

    code = "VECTOR_INPUT_TOO_LARGE"
    status_code = 422


class ScopeUnknownError(ValidationError):
    """422 — a save with `only_for` names no session, nor, for `branch`, a branch and its
    repository: add the tags `branch:<name>` and `repo:<id>`, or pass `session_id`. The save
    is a `memory.set`, a `memory.pin` or an entry of a `memory.bulk_set`. The `X-Loom-Branch`
    and `X-Loom-Repo` headers name the first two, `X-Loom-Lineage` or
    `X-Loom-Conversation-Id` the session. An entry with the tag `scope:branch` needs its
    branch and repository whatever session is named. Nothing was written. Leave `only_for`
    out only for a memory that applies everywhere."""

    code = "SCOPE_UNKNOWN"
    status_code = 422


class RetentionAppliesError(ValidationError):
    """422 — a `namespace.register` turns the automatic clean-up on (`clean_up_auto`) in a
    namespace that removes memories by age (its own `retention_days`, its org's default or
    `retention_memory_days`), where Loom does not expire single ones on its own. Nothing was
    changed; set the namespace's retention to 0 where it is its own, or leave the clean-up
    off."""

    code = "RETENTION_APPLIES"
    status_code = 422


class PrivateUnavailableError(LoomServerError):
    """403 — a `memory.set` or `memory.pin` with `private: true` was not saved, in the
    person's own namespace or anywhere else. `why` says what is missing: `no_person` (the
    token is not a person's), `no_reach` (the person's own namespace is outside the token's
    reach, or they have none), `no_sign_in` (a server without sign-in keeps nothing private)
    or `not_addressed` (the call names no team namespace). The message names the step. Do
    not save the note to the team instead: tell the user."""

    code = "PRIVATE_UNAVAILABLE"
    status_code = 403


class KeyInUseError(LoomServerError):
    """409 — a `memory.set` or `memory.pin` with `private: true` names a key that the person's
    own namespace already holds for something else: a memory of their own, or a private note
    about another team. Nothing was saved: choose another key."""

    code = "KEY_IN_USE"
    status_code = 409


class KeyTakenError(LoomServerError):
    """409 — `memory.move_to_team` moved nothing: the team holds another text under the key,
    or the same text for another repository, session, branch or person, or in a row no read
    serves. Such a row is a proposal, a redirect or an ended memory. `private` and `team` hold
    both, each with its `key` and `value`, and `team` its `memory_id`; the team's `value` is
    null for a high-sensitivity memory. Move the note under another key with `new_key`, or
    change the team's memory."""

    code = "KEY_TAKEN"
    status_code = 409


class ScopeTooLargeError(ValidationError):
    """422 — the scope is too large: a search, a coding-agent report, a source's retention
    preview or a cost summary by group would read past its bound. A memory.search or
    memory.search_trace of a namespace past `search_scope_ceiling_rows` vector rows: narrow
    it with read_scope (own_user with user_id, own_session with session_id), user_id,
    session_id or session_ids, or an agent under scope private. A `code.agent_use` or
    `code.agent_sessions` read past its budget: fewer days (since_days), one branch or one
    client. A `knowledge.source.set_retention` whose preview would read more than 200,000
    of the source's documents or chat threads in scope past the cut-off: set a longer
    retention first and shorten it in steps. A `cost.summary` grouped by `idp_group` under
    the Postgres authority, for an org whose groups hold more than
    `cost_group_members_ceiling_rows` member rows (`field` `group_by`, with `ceiling`):
    group by other dimensions. A content read by a bot that can write whose answer holds
    more items than Loom reads to record which namespaces its run read (`reason`
    `answer_too_large`), which was not sent: ask for fewer items. A search's `facets` or
    `facet_counts` (`field` `facets`) over namespaces whose live sources are more than one
    read takes: narrow the namespaces. A `knowledge.query` facets dataset (`field`
    `datasets`) over a namespace whose live sources are more than one read takes, which
    its `sources` and `kinds` do not narrow."""

    code = "SCOPE_TOO_LARGE"
    status_code = 422


class BadConfigError(ValidationError):
    """422 — a document source's config or items it cannot use, or a change it cannot
    make; the message, Loom's own, names what to fix."""

    code = "BAD_CONFIG"
    status_code = 422


class SecretRefusedError(ValidationError):
    """422 — a document write's text holds a credential-shaped value and the secret
    policy that applies to it (its source's, else `knowledge_secret_policy_default`) is
    `refuse`; nothing was stored. `detail.kinds` names the detector kinds, never the
    values; a `knowledge.bulk_add` names the entry at fault in `entry`, and refuses the
    whole call. Remove the value, or ask a namespace admin to change the source's policy,
    or an operator to change `knowledge_secret_policy_default` for a write with no source.
    A source worker's put answers VALIDATION_FAILED with `reason` `secret_refused` and the
    same `kinds` instead: every worker build counts that code against the one document
    and goes on past it."""

    code = "SECRET_REFUSED"
    status_code = 422

    def __init__(self, *, kinds: Sequence[str], entry: int | None = None) -> None:
        super().__init__(
            "The text holds a credential-shaped value and the secret policy refuses it; "
            "remove the value, or ask a namespace admin to change the source's secret policy, "
            "or an operator to change knowledge_secret_policy_default for a write with no "
            "source.",
            reason="secret_refused",
            kinds=sorted(set(kinds)),
            **({"entry": entry} if entry is not None else {}),
        )


class RuleUncheckableError(ValidationError):
    """422 — a `participant` exclusion rule on a source whose credential cannot read
    participants: the message names the missing read scope (`missing_scope`). Add the
    scope at the store, rotate the credential, then add the rule again."""

    code = "RULE_UNCHECKABLE"
    status_code = 422


class KnownAsOfInFutureError(ValidationError):
    """422 — a read of the past names a record time later than now by more than the
    clock tolerance; the message names the field. Send an instant at or before now."""

    code = "KNOWN_AS_OF_IN_FUTURE"
    status_code = 422


class AsOfAmbiguousError(ValidationError):
    """422 — a read of the past names its record time twice: `known_as_of` with
    `as_of_basis="knowledge_time"`, or `version` with `known_as_of` or `as_of`. The
    message names the fields and what to send instead."""

    code = "AS_OF_AMBIGUOUS"
    status_code = 422


class DateRangeEmptyError(ValidationError):
    """422 — a read names `until` earlier than `since`, a date range that holds no
    document or memory row: swap the two bounds."""

    code = "DATE_RANGE_EMPTY"
    status_code = 422


class PastTimeUnsupportedError(ValidationError):
    """422 — a time field (`known_as_of`, `as_of`, `as_of_basis`) the op cannot honour, or
    one sent with an argument only today's state answers (`lines` or `chars` on a passages
    answer of `knowledge.get`). The message names the field and the op. Nothing was read
    at another time."""

    code = "PAST_TIME_UNSUPPORTED"
    status_code = 422


class OrderRecentNeedsAWordError(ValidationError):
    """422 — a search ordered by date (`knowledge.search` with `order: "recent"`, or a
    `search.query` whose query holds no word) names no word, no `contains` and no filter
    that says which documents to list. `detail.admits` names the filters that count and
    `detail.list_op` the op that reads documents by date without any: add a word or one
    of them, or call `knowledge.list`. `reason` is `order_recent_needs_a_word`."""

    code = "ORDER_RECENT_NEEDS_A_WORD"
    status_code = 422

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message, reason="order_recent_needs_a_word", **extra)


class LimitExceededError(ValidationError):
    """422 `VALIDATION_FAILED`, `reason` `limit_exceeded` — a request names more of a list,
    or a larger count, than the setting that bounds it: `field` is the request field,
    `setting` the setting, `limit` its value and `sent` what the request named. Send at
    most `limit`, or ask a platform admin to raise the setting."""

    def __init__(self, *, field: str, setting: str, limit: int, sent: int) -> None:
        super().__init__(
            f"{field}: {sent} sent, at most {limit} (setting {setting}).",
            reason="limit_exceeded",
            field=field,
            setting=setting,
            limit=limit,
            sent=sent,
        )


class DocSetRefusedError(ValidationError):
    """422 `VALIDATION_FAILED` — an `insights.query` whose `doc_sets` and statement do not
    match, or whose set cannot be read as sent: `reason` says which, `name` names the
    set. Fix the set or the statement as the message says."""

    def __init__(self, message: str, *, reason: str, name: str) -> None:
        super().__init__(message, reason=reason, name=name)


# The refusal of a source name a search cannot read. It never holds the name sent, so an
# unknown name and one in a namespace the caller cannot read answer the same bytes.
UNKNOWN_SOURCE: Final = (
    "A source in `{field}` is not one{of_kinds} this caller can read. {close} "
    "knowledge.catalog lists the sources you can read."
)
NEAREST_SOME: Final = (
    "Readable sources close to it: {names}; send one of them or leave `{field}` out."
)
NEAREST_NONE: Final = "No readable source name is close to it; leave `{field}` out."
# The most readable names the refusal suggests.
NEAREST_SOURCES_MAX: Final = 5  # not a setting: a hint's length, read by a model


def unknown_source(
    field: str, index: int, nearest: Sequence[str], *, kinds: Sequence[str] = ()
) -> ValidationError:
    """The refusal of the source name at `index` of `field`, with `nearest`: readable names
    only, chosen by the caller from the readable set. The message lists them too, since a
    tool's text carries the message and never `detail`; the refusal is the same for a
    name that does not exist and one the caller cannot read, because `nearest` is ranked
    over readable names alone. A caller that reads the sources of `kinds` alone names
    them too, listed together or not at all (`quoted_names`), else counted."""
    close = (
        NEAREST_SOME.format(names=", ".join(nearest), field=field)
        if nearest
        else NEAREST_NONE.format(field=field)
    )
    return ValidationError(
        UNKNOWN_SOURCE.format(field=field, of_kinds=_of_kinds(kinds), close=close),
        reason="unknown_source",
        field=field,
        index=index,
        nearest=list(nearest),
    )


def refuse_unknown_source(
    names: Sequence[str],
    known: Collection[str],
    *,
    among: Iterable[str] | None = None,
    kinds: Sequence[str] = (),
) -> None:
    """Refuse the first of `names` not in `known` (`unknown_source` of field `sources`,
    with `kinds`), with the names of `among`, `known` when not given, close to it."""
    for index, name in enumerate(names):
        if name not in known:
            pool = sorted(known if among is None else among)
            nearest = difflib.get_close_matches(name, pool, n=NEAREST_SOURCES_MAX)
            raise unknown_source("sources", index, nearest, kinds=kinds)


def _of_kinds(kinds: Sequence[str]) -> str:
    """The kinds an `unknown_source` refusal names; '' for none."""
    if not kinds:
        return ""
    listed = quoted_names(kinds)
    if listed is None:
        return f" of the {len(kinds)} kinds named"
    return f" of kind {listed}" if len(kinds) == 1 else f" of kinds {listed}"


class ReplyBudgetTooSmallError(ValidationError):
    """422 `VALIDATION_FAILED`, `reason` `reply_budget_too_small` — the reply does not fit
    its budget with one item kept, clipped where it can be, or its text through its first
    non-blank character or a page of the whitespace before it, or, for an answer that is
    never cut (a person preview, a memory chain), whole. `min_reply_chars` is the least
    budget that serves it, `bound_by` what set the budget (`call`, `connection` or
    `transport_ceiling`), `narrow` the input fields that make the reply smaller and
    `next_step` the action: a retry at `min_reply_chars` only when the call's own
    `reply_chars` set the budget, since a larger one is clamped back to the connection's
    value or the ceiling."""

    def __init__(
        self,
        *,
        min_reply_chars: int,
        bound_by: BoundBy,
        chars: int,
        narrow: Sequence[str],
        hints: Mapping[str, str] | None = None,
    ) -> None:
        options = " or ".join((hints or {}).get(name, name) for name in narrow)
        fact, step = _REPLY_BUDGET_WORDS[bound_by]
        next_step = step.format(min=min_reply_chars, narrow=f" with {options}" if options else "")
        super().__init__(
            f"{fact.format(chars=chars, min=min_reply_chars)} {next_step}",
            reason="reply_budget_too_small",
            min_reply_chars=min_reply_chars,
            bound_by=bound_by,
            narrow=list(narrow),
            next_step=next_step,
        )


# Per bound: the fact, then the step, whose `{narrow}` is " with <the fields>" or nothing.
# Only the call's own value is worth raising: a larger `reply_chars` is clamped back to the
# connection's value or the transport ceiling.
_REPLY_BUDGET_WORDS: Final[dict[str, tuple[str, str]]] = {
    "call": (
        "reply_chars {chars} is below the {min} characters this reply needs.",
        "Retry with reply_chars of at least {min}, or narrow the call{narrow}.",
    ),
    "connection": (
        "The connection's reply_chars {chars} is below the {min} characters this reply needs.",
        "Narrow the call{narrow}; the connection's reply_chars caps this call, so a larger "
        "reply_chars cannot help.",
    ),
    "transport_ceiling": (
        "The transport ceiling mcp_reply_max_chars ({chars}) is below the {min} characters "
        "this reply needs.",
        "Narrow the call{narrow}; the transport ceiling caps this call, so a larger "
        "reply_chars cannot help.",
    ),
}


class GlossaryNeedsLexicalError(ValidationError):
    """422 — a `knowledge.search` sends `glossary` with `search_mode: "semantic"`: send
    `"hybrid"` or `"lexical"`, or leave `glossary` out."""

    code = "GLOSSARY_NEEDS_LEXICAL"
    status_code = 422


class GlossaryOrderRecentError(ValidationError):
    """422 — a `knowledge.search` sends `glossary` with `order: "recent"`: send
    `order: "relevance"`, or leave `glossary` out."""

    code = "GLOSSARY_ORDER_RECENT"
    status_code = 422


class TooManyTokensError(ValidationError):
    """422 — a `knowledge.search` asks for `match: "all"` with more words in its query
    than one statement takes a term for: shorten the query, or send `contains` for an
    exact string."""

    code = "TOO_MANY_TOKENS"
    status_code = 422


class CursorInvalidError(ValidationError):
    """422 — the `cursor` of a paged read cannot be read as one this op issued, such as a
    `next_cursor` of another op: start again without a cursor."""

    code = "CURSOR_INVALID"
    status_code = 422


class CursorVersionUnknownError(ValidationError):
    """422 — the `cursor` of a paged read (`knowledge.search`, `knowledge.catalog`,
    `code.agent_sessions`, `code.session_timeline`, `session.receipt`, `session.list`,
    `entity.history`) was issued in a form this build does not read: start again without a
    cursor."""

    code = "CURSOR_VERSION_UNKNOWN"
    status_code = 422


class CursorFiltersChangedError(ValidationError):
    """422 — the `cursor` of a paged read (`knowledge.search`, `knowledge.catalog`,
    `code.agent_sessions`, `code.session_timeline`, `session.receipt`, `session.list`,
    `entity.history`) was made for another query or filters, or for another caller: send
    those, or start again without it."""

    code = "CURSOR_FILTERS_CHANGED"
    status_code = 422


class CursorNeedsOrderRecentError(ValidationError):
    """422 — a `knowledge.search` sends a `cursor` without `order: "recent"`: only a
    search ordered by date is paged."""

    code = "CURSOR_NEEDS_ORDER_RECENT"
    status_code = 422


class CursorOrderChangedError(ValidationError):
    """422 — the `cursor` of a `knowledge.list` was issued for another order of the list:
    under the other `order`, or by a list by time and sent with `delimiter` to list a
    folder in path order. Start again without a cursor."""

    code = "CURSOR_ORDER_CHANGED"
    status_code = 422


class AuthInsufficientError(LoomServerError, PermissionError):
    """A public 403 that remains catchable as ``PermissionError`` internally.

    Domain callers handle authorization failures as ``PermissionError``
    while the transport receives the stable structured error code. A knowledge report,
    a correction or an answer's label (`assistant.feedback.submit`) answers it when the
    directory ties the token to two accounts: the record needs one person.
    `knowledge.corrections.checkpoint` and `knowledge.corrections.close` answer it to an
    admin of the namespace who did not open the correction: its opener records the stages
    and the result. A document's
    protection and a namespace's protected prefixes are changed only by a person over
    HTTP (`reason: person_only`, with `refused_action`), which is also the answer to an
    agent's setting change that would close marks on protected documents in a namespace
    it cannot read; a protection is removed only by its setter or an admin of the
    namespace (`reason: protection_owner`, with `can_remove`). `decision.review` answers it
    to a caller who may read the decision but not take the action, with `reason`:
    `writer_required` (confirming a document's or a recorded decision, a service
    account's confirm, and every correction or mark need write access), `not_participant`
    (none of the caller's verified emails is among the meeting's or the Slack
    conversation's recorded emails), `no_participant_emails` (the item recorded none, so
    only writers confirm), `admin_required` (marking wrong a decision another person
    confirmed or edited, or one that is pinned) or `person_required` (a call with no
    person or service account behind it, or a service account's correction, mark or
    withdraw); the message names no email. `knowledge.source.add` answers it with `reason:
    admin_required` for a `tier_override_reason` from a caller who is no admin of the
    namespace. `memory.set_aside` answers it with `reason:
    not_permitted` when every kind row at the key the caller can read is another
    person's: only a team row or the caller's own is set aside, whatever the caller's
    role. Every op answers it with `reason: subject_refused` when the subject a trusted
    caller acts for is refused (revoked, deprovisioned, or an `sa:` subject naming no
    active bot). `assistant.feedback.close` answers it with `reason: note_unreadable` to an
    admin of the answer's namespace who does not read every namespace the answer read,
    naming none of them. The assistant answers it with `reason`: `org_wide` for an
    org-wide token, `narrowed` for a token whose reads are narrower than its namespace,
    `token_expires_soon` (with `left_s`) for a token that expires sooner than an answer
    may run, and `no_read` for a caller that cannot read the namespace.
    `grants.create` of `public` answers it with `reason: public_grant_admin` to an admin of
    the collection who is not an org admin: only an org admin opens a collection to anyone.
    `delegation.consent_link` and `delegation.grant` answer it with `reason:
    delegation_disabled` where bots may not read as people (`auth_delegation_enabled`),
    and with `reason: delegation_not_registered` for a bot that is gone, disabled, not
    registered with `delegation: consented`, or that no longer registers the link's return
    URL. `delegation.grant` answers it with `reason: revoked` when the person is revoked
    outright, or a cutoff of theirs is later than their sign-in.
    `delegation.admin_consent.set` answers it with `reason: delegation_disabled` too, and
    the three `delegation.admin_consent.*` ops with `reason: person_required` for a token
    the org admin does not use themselves (a bot reading as them, a token minted from
    another, an impersonation or a service account). The connected-account ops,
    `knowledge.source_add` of a connected source and a non-admin owner's sync and retirement
    controls on a connected or worker source answer it with `reason:
    sign_in_session_required` to a caller with no sign-in session of its own (a password
    sign-in to the dashboard, a minted or service token, a token acting for another
    account): single sign-on in the dashboard or `loom login` gives one. The connect route
    answers it to those and to an MCP client's sign-in, which is not first-party: connect
    from the dashboard signed in with single sign-on. With sign-in off the message names
    `LOOM_AUTH_REQUIRED=true` instead.
    A content read answers it with `reason: audience_bound` when the request names
    another audience than the one its token is bound to (`aud_principal`), and with
    `reason: audience_user_rows` when it names an audience and a user's rows (a
    `user_id`, `read_scope` `own_session`), and for a token pinned to a user under any
    audience but the person it reads as, spelled as the request names that person (the
    token's subject, or `X-Loom-On-Behalf-Of`); an op that cannot keep its answer to an
    audience, and a route outside the op endpoint called with an audience-bound token or
    `X-Loom-Audience` (an MCP request with the header among them), answer
    `reason: audience_unsupported`: send it without an audience, or read through an op
    that takes one.
    `knowledge.download` answers `reason: field_class_not_granted` for an original file
    whose item holds a value of a field class the request does not read: its
    bytes cannot be masked, and `knowledge.get` serves the masked text. `knowledge.query`,
    and `knowledge.synthesize` with `datasets`, answer it for a source's dataset whose item
    holds such a value, and `knowledge.inspect`, `knowledge.source.inspect`, the profile
    preview of `knowledge.source.update` (`dry_run`), `knowledge.dedup_list`, the list
    and a release or purge without its confirm of `knowledge.source.held`, a `sample` of
    `knowledge.links.audit`, and an `insights.query` that names `doc_sets` or whose
    statement may read the documents table, in a namespace with a field of such a class:
    they mask no value. A search's `facets` condition, and a facets dataset's `where`,
    answer it, with `field`, for a facet field of such a class: the items a filter keeps
    would confirm its value.
    `knowledge.suites.decision_label` answers it with `reason: person_required` to a
    credential with no person behind it, and with `reason: not_assigned` for an item the
    caller holds no claim on, no longer reads, or holds to do something else with (a
    label of a set held to adjudicate, or the reverse).
    """

    code = "AUTH_INSUFFICIENT"
    status_code = 403


class SessionProtectionRequiredError(LoomServerError):
    """409 — session-content operations need the client's protection promise; a protection
    proof that could not be read answers 503 `BACKEND_UNAVAILABLE` instead."""

    code = "SESSION_PROTECTION_REQUIRED"
    status_code = 409

    def __init__(self) -> None:
        super().__init__("This operation requires a client that protects session content")


class IdentityIncompleteError(LoomServerError):
    """A scoped token named no org+namespace, a call with no token named a
    namespace but no org on a server that is not single-user, or an MCP code
    read named no namespace and cannot read the default. NOT a permissions
    failure — the caller may be authorized; the request did not say where.
    Distinct from AUTH_INSUFFICIENT (403) so callers stop chasing their token
    when the real fix is 'put org/namespace in the body'."""

    code = "IDENTITY_INCOMPLETE"
    status_code = 400


class NotFoundError(LoomServerError):
    code = "RESOURCE_NOT_FOUND"
    status_code = 404


class NamespaceNotFoundError(LoomServerError):
    """404 — the namespace is not one the caller may name here: a missing one, or one an
    org-wide read hides from it, answered alike, with no reason."""

    code = "NAMESPACE_NOT_FOUND"
    status_code = 404


class UnknownBranchError(LoomServerError):
    """404 — a code call named `<repository>@<branch>` and the repository indexes no such
    branch the caller can read. `branches` lists the ones the caller can read; retry
    with one of them."""

    code = "UNKNOWN_BRANCH"
    status_code = 404

    def __init__(
        self,
        message: str = "",
        *,
        repository: str = "",
        branch: str = "",
        branches: list[str] | None = None,
    ) -> None:
        super().__init__(message, repository=repository, branch=branch, branches=branches or [])


class RunRequiredError(LoomServerError):
    """422 — No run_id was sent and the X-Loom-Run-Id header names no active run in this
    namespace: pass run_id. The header is a claim, not an address: a claimed run that is
    absent or closed answers this, never 404."""

    code = "RUN_REQUIRED"
    status_code = 422


class WrongRepositoryError(LoomServerError):
    """403 — the sent files are not of the repository, or not under the paths, that the
    addressed code namespace indexes. Name the namespace of the checkout's repository."""

    code = "WRONG_REPOSITORY"
    status_code = 403


class RunNotYoursError(LoomServerError):
    """409 — the run is another principal's: only the run's own person, or any writer for
    a service run, may write this. The message names what to do instead."""

    code = "RUN_NOT_YOURS"
    status_code = 409


class OneRepoRequiredError(LoomServerError):
    """422 — `run.active` was sent `pr_number` with no entry in `repos`, or with several:
    name exactly the one repository the pull request belongs to."""

    code = "ONE_REPO_REQUIRED"
    status_code = 422


class RunNotActiveError(LoomServerError):
    """409 — `question.ask` named a run that is closed (`status` says how): only an active
    run asks a person. Begin a run, or ask on the run that is still working."""

    code = "RUN_NOT_ACTIVE"
    status_code = 409


class QuestionLimitError(LoomServerError):
    """409 — the run already holds five open questions (`open_questions` lists their ids
    and titles). Nothing was asked: wait for an answer, or dismiss one with task.cancel,
    before asking another."""

    code = "QUESTION_LIMIT"
    status_code = 409


class QuestionInboxTakenError(LoomServerError):
    """409 — the run namespace's default question inbox (`inbox`) is registered to another
    namespace. Nothing was asked: pass `to`, an inbox starting with `questions-` that your
    namespace's people answer."""

    code = "QUESTION_INBOX_TAKEN"
    status_code = 409


class NotAQuestionInboxError(LoomServerError):
    """422 — `question.ask`'s `to` names an inbox (`inbox`) whose name does not start with
    `questions-`. A question waits only in a question inbox: pass one, or leave `to` out
    to ask in the run namespace's default inbox."""

    code = "NOT_A_QUESTION_INBOX"
    status_code = 422


class QuestionAnsweredError(LoomServerError):
    """409 — the question was already answered, or an earlier decision settled it; the
    answer is the decision `decision_key` in `decision_namespace`. A second answer is not
    recorded: revise that decision instead."""

    code = "QUESTION_ANSWERED"
    status_code = 409


class QuestionDismissedError(LoomServerError):
    """409 — the question was dismissed (its task cancelled, marked won't do or failed),
    so nothing waits for an answer and none is recorded."""

    code = "QUESTION_DISMISSED"
    status_code = 409


class DocumentLockedError(LoomServerError):
    """423 — nothing was stored because what the call changes is locked: a memory under a
    lock (only its user unlocks it), a document mirrored from a repository file (edit that
    file and commit), or a document a person protected against agents' writes (leave it
    and tell the user). This class raises the documents' refusals, and its `reason` says
    which: `mirrored_from_repository` names `repo` and `repo_path`; `document_protected`
    covers a document a person protected and an address under a protected prefix, and
    names `protected_by`, `protected_at`, `refused_action` and `prefix`, and `source_uris`
    for a call refused whole. A setting change that would close marks on protected
    documents answers it with `refused_action` naming the setting and no document.
    `server.memory.domain.lock` raises the memory's."""

    code = "LOCKED"
    status_code = 423


class DraftLimitError(LoomServerError):
    """409 — an agent's text write under Agent drafts, or a one-path `code.draft_doc` call
    by anyone under any review policy (a tree's answers `stopped`), that would hold one
    draft too many: 20 waiting drafts per author in a namespace (`reason:
    author_drafts_max`) or 100 in the namespace (`reason: namespace_drafts_max`). Nothing
    was stored: ask the user to review the waiting drafts before writing more."""

    code = "DRAFT_LIMIT"
    status_code = 409


class DraftOutdatedError(LoomServerError):
    """409 — a person's publish of a document draft that a newer revision overtook, or
    whose document was deleted, after the draft was made. The draft is now `outdated`:
    reject it, or ask its author for a new draft."""

    code = "DRAFT_OUTDATED"
    status_code = 409


class NotProtectedError(LoomServerError):
    """409 — `memory.suggest_change` on a memory that is neither pinned nor protected: an
    agent changes it itself. Nothing was filed."""

    code = "NOT_PROTECTED"
    status_code = 409

    def __init__(self, memory_key: str) -> None:
        super().__init__(
            f"`{memory_key}` is neither pinned nor protected. Change it with `memory.update`.",
            memory_key=memory_key,
        )


class ChangeRequestLimitError(LoomServerError):
    """429 — the namespace holds 200 changes that agents asked for and no person decided
    yet. Nothing was filed: tell the user what you would change."""

    code = "CHANGE_REQUEST_LIMIT"
    status_code = 429


class MemoryMovedError(LoomServerError):
    """409 — the memory changed after the person read the card they decide on
    (`memory.change_request_decide`). Nothing was written: `current` is the memory as it is
    now, with its text and the `version_text` to decide again with."""

    code = "MEMORY_MOVED"
    status_code = 409

    def __init__(self, memory_key: str, current: dict[str, Any]) -> None:
        super().__init__(
            f"`{memory_key}` changed since you read it. Nothing was written.",
            memory_key=memory_key,
            current=current,
        )


class IdempotentConflictError(LoomServerError):
    """409 — the idempotency key was sent before with another body: the write it keyed is
    already recorded. Send a new key for a new write; the first body sent again with this
    key replays that write's answer."""

    code = "IDEMPOTENT_CONFLICT"
    status_code = 409


class PreconditionFailedError(LoomServerError):
    """409 — `if_match_sha256` mismatch, a stale `approved_sha256`, an erasure during a
    `namespace.restore`, or a copy rule refused for its source, its ceiling of 100 or
    its schedule's revision. A schedule is refused when it is sent with a save that
    stores a new revision, or for a revision the rule is not at, and with `reason:
    "unverified"` on a deployment that does not require sign-in, which no retry
    changes. A mismatch returns the live hash so the caller can retry without a
    separate read, and an empty hash for a row graded `high`: a read by key serves
    that one; for `approved_sha256`, show the current text again and approve
    that, never resend the returned hash unseen.
    An allow of two definitions and a confirm that two disagree (`conflicts.resolve`)
    return the second one's live hash as `peer_current_sha256`. A copy rule's refusal
    carries no hash: delete the rule and save another, or delete a rule first; for a
    schedule, save the rule without one when the message says its revision is not
    stored, preview the revision the message names, then consent to it. A service
    account's `memory.copy_rule.run` answers it for a rule that is not due, with
    `next_due` (UTC): call again then; and where scheduled and requested runs are
    turned off (`copy_rule_runs_enabled`), which an operator changes. A category
    register's refusal carries no hash: list the categories again. `org.set_retention`
    answers it, with no hash, on a ClickHouse-only deployment (set each namespace's
    `retention_days`), and until every table under namespace retention reads its
    retention stamps and every live process runs the release that added it: retry once
    the backfill and the rollout are done. On a ClickHouse-only deployment
    `namespace.register` answers it, with no hash, for a `retention_days` or `warm_days`
    that would render a table's TTL past the server's `max_query_size`: clear another
    namespace's value, or have the operator raise the limit.
    `/v1/admin/tenant_quota.set` answers it on a ClickHouse-only deployment to a request
    that sets a `memories` or `documents` limit, which only the Postgres memory authority
    holds; a clear is taken in both modes. `knowledge.corrections.open` answers it with
    `reason: "attempts_exhausted"` once one opener's input set has had 20 attempts: open a
    correction on another set of inputs. `knowledge.corrections.cancel` answers it with
    `reason: "state"` and the `state` of a correction that is closed: only an open
    correction is cancelled. `knowledge.corrections.checkpoint` and
    `knowledge.corrections.close` answer it with `reason: "state"` and the `state` of a
    correction that is not open, a closed one's `result` beside it: open the same inputs
    again for the next attempt. A checkpoint also answers it with `reason:
    "stage_differs"` when the stage's name is stored with other content: record the
    stage under another name. `knowledge.vector_search_set` answers it with
    `reason: "not_eligible"` when the namespace cannot take `hnsw` or `ivf` now (a
    deployment state, or for `ivf` a graph still in place): the message is the sentence
    a namespace admin's `knowledge.vector_search_status` answers for the method in the
    scope's `refused`.
    `skill.decide` answers it for a publish of a skill revision whose evidence is gone
    (`reason: "evidence_unavailable"`, with `positions` and `contributors`): a
    contributor saves the revision again without those entries.
    `curator.opinions_request` answers it for a prerequisite of the curator that does
    not hold, with `gate`, `title` and `changed_by` as `curator.status` lists it under
    `setup`: the role named changes it; and while the namespace's newest request is
    open, with its `request_id` and `state` (`queued` or `running`): ask again once
    `curator.status` reports it closed. `code.repo_group.set` answers it with
    `current_version` when `if_version` is stale, 0 where no live group has the name: list
    the group again and send that version, or 0 to create it. `memory.record.write`
    answers it with `current_version` when `if_record_version` is not the version of the
    key's active record the caller is served, '' where it is served none: query the
    record again and send that version, or `absent`. `org.sso.set`, `org.sso.get`
    and `org.sso.delete` answer it on a ClickHouse-only deployment, and `org.sso.set` where
    an org's connection would not serve (no org hosts, or a cell that requires SCIM), for
    an issuer that is the deployment's own or not a public https host, and for a second
    connection with an issuer the org has or a second enabled one: the message says which.
    `memory.link` answers it to a `reaffirm` with a `successor_key` that is not what
    replaced the rows at `to_key` now, with `reason: "successor_changed"` and the live
    replacements in `successors`: send one of their keys; and with `reason:
    "no_successor"` and empty `successors` when no live row replaced them: send
    `reaffirm` without `successor_key`.
    `knowledge.update_metadata` answers it for `protected: true` on a repository's
    document (`reason: "mirrored_from_repository"`, with `repo` and `repo_path`): it is
    read-only in Loom already; protect the file in the repository. It answers it to a
    `confirm` whose decision changed again since the version it names (`reason:
    "decision_changed"`, with `index`, `namespace`, `key` and `version_now`): read the
    decision again and confirm with `version_now`.
    `entity.decide` answers it with `blocking_decisions`, each `{decision_id, decision,
    names, actor, decided_at, reason}`: for a `same` or a `different` a decision in force
    refuses (`reason: "blocking_decisions"`; revoke the one named, then decide again),
    and for a revoke by names that matches several decisions in force (`reason:
    "ambiguous_decision"`; send `decision_id`). It answers it with `reason:
    "cluster_too_large"` when the names' clusters are larger than one identity read
    gathers, which no retry changes.
    `knowledge.draft_decide` answers it with `reason: "draft_decided"` and the `state` of
    a draft already decided the other way, and with `reason: "draft_live"` for a draft
    whose text the live revision already holds: reject it with a note.
    `knowledge.legal_hold.place`, and `update` with `add_targets`, answer it from a
    server of an older release that cannot place holds (`reason:
    "holds_not_in_release"`): it reads and releases holds; a later release places them.
    `namespace.snapshot` answers it for a namespace holding a memory with a label, a
    removal or a cited run until every server runs a release that restores them (`reason:
    "labels_not_in_release"`): take the snapshot once the upgrade is complete.
    `knowledge.legal_hold.update` and `release` answer it with `confirm` and a
    `preview_sha256` that no longer matches what the change lets run (`reason:
    "preview_stale"`, a fresh `would_run`, no hash): show the new counts and preview again.
    `decision.review` answers it to a confirm whose `if_match_sha256` is not the
    decision's content: read the decision again and confirm what it says.
    `knowledge.source.set_retention` answers it with `reason` `preview_stale` (a fresh
    `would_delete`, no hash), `change_pending` (with `pending_change`), `change_applied`
    or `change_unreadable` (with `change_ids`: cancel each with `cancel_pending`): show
    the new counts to the person and preview again.
    `code.draft_doc` answers it with `reason: "index_not_ready"` for a repository with no
    indexed head yet: draft once its first index finishes (`code.index_status`).
    `code.repo.remove` answers it with code `DOCUMENTS_PLACED` for a repository whose
    Markdown documents are in a collection or still leave one, and `code.repo.remove_all`
    lists such a branch under `refused` with that code: turn the documents off with
    `code.repo.set_documents`, then remove it once `code.repos` shows
    `documents.leaving` false.
    `erasure.request` with a `speaker` scope answers it with `reason: "preview_stale"` and
    `documents` (each `{namespace, source_uri}`) when the person's words in a selected
    document changed since the preview, or when Loom no longer holds the preview's record
    (more than 89 days old, or made by an earlier release; `documents` names the documents
    the selection edits): show the person's documents again and preview again. A request
    with no `preview_id` was built by a client older than the server: reload the
    dashboard, or upgrade the CLI or SDK, then preview again. It also answers it with
    `reason: "suppressions_full"`, `namespace` and `setting` when a namespace already keeps
    `erasure_keep_out_max_entries` erased people out of later syncs: remove entries no
    longer needed, or have a platform admin raise the setting, then erase again.
    `/v1/admin/settings.set` answers it with `reason: "fleet_not_ready"` and `setting`
    for a value that waits for every live process to run the release that applies it
    (`outbound_hosts_mode=enforce`, `outbound_hosts_implicit=false`, a save or a reset of
    an outbound host setting that leaves `enforce` with no allowlist entry,
    `knowledge_source_max_documents` above 200,000, `erasure_keep_out_max_entries` above
    10,000, `audit_reads_required` other than `off`): set or reset it once the rollout
    ends.
    A confirmed widening (`knowledge.source.worker_assign` from `mirrored` to
    `namespace`, `knowledge.source.update` with a `reads_as` mapping that adds a target)
    answers it with `reason: "preview_required"` when sent without the `preview_sha256` of
    its dry run, and with `reason: "preview_changed"` when that hash no longer matches what
    the change does now: show the new dry run and confirm its hash.
    `code.repo.set_access` turning a restricted branch's `inherits_trunk_access` on, sent
    without a `preview_sha256`, answers its dry run instead, and with one that no longer
    matches the trunk's grants answers it with `reason: "preview_changed"`; so does one
    that adds `public` to a repository's `audience_grants`, whose hash also covers the
    grants the repository held. It answers `reason: "audience_grants_entry_owned"`, with
    `entry`, for a repository whose deployment configuration entry sets its audience
    grants: change them there.
    `namespace.register` and `collection.settings_set` answer it with `reason:
    "preview_changed"` when the `preview_sha256` of a dry run no longer matches what the
    change of `default_label`, `working_for` or the attribution opt-out list does now:
    show the new dry run and confirm its value. `grants.create` of `public` answers it with
    `reason: "preview_changed"` when the collection's grants, its label settings or the
    removals the grant lapses changed since its dry run, and with `reason:
    "preview_required"` for a `preview_sha256` that no dry run of the caller's on the
    collection answered within the last 24 hours: run the dry run again and confirm its
    hash.
    `governance.declassify` answers it with `reason: "preview_changed"` when the selection
    changed since the dry run: run the dry run again and confirm its new `preview_sha256`.
    `namespace.confirm_ontology` answers it, with nothing written, for a stale ref in a
    repository the caller cannot read (`reason: "ontology_ref_unreadable"`: an admin who
    reads it confirms), a Missing one (`reason: "ontology_ref_missing"`, with `ref`: remove
    or replace it first), and a stale ref that changed at a commit not among
    `seen_commits` (`reason: "ontology_changed_since_seen"`, with `unseen`, each `{ref,
    commit}`: read those changes and confirm again).
    `namespace.register_ontology` answers it, with nothing written, to an
    `if_match_sha256` that is not the term's digest now (`reason: "ontology_entry_moved"`,
    with `changed_by` and `changed_at`, `changed_by` empty and `changed_at` null for a term
    no longer stored);
    `current_sha256` holds the digest now: show what changed, then send it to save over the
    change.
    `namespace.remove_category` answers it, with nothing written, to an `if_match_sha256`
    that is not the digest of the category's description now (`reason: "category_moved"`:
    read the categories again), and for a category a live memory link points at (`reason:
    "category_in_use"`, with `item_count`: rescind each link, then remove it).
    `delegation.grant` answers it with `reason: "link_expired"` for a consent link past its
    expiry and `reason: "link_spent"` for one used already, by an approval, a denial or an
    approval that may not have been recorded: nothing was recorded now; ask the bot for a
    new link. `delegation.consent_link` answers it with `reason:
    "no_public_address"` on a server that names no address of its own
    (`public_base_url`, `oauth_issuer`), where a link would be a path no person can open:
    an operator sets one. `compliance.export` and its pack route answer it with `reason:
    "export_running"` while another export of the org streams: one runs per org at a time.
    `knowledge.source.update` with `profile` or `derivation` answers it with `reason:
    "profile_unreadable"` and the `row` of the source's stored link profile that this
    server cannot read (a later release wrote it): nothing was written; send the change
    from a server of that release. With `derivation` it answers `reason:
    "derivation_not_running"` for a `cancel` while the source has no re-derivation to
    cancel, and `reason: "derivation_not_cancelled"` for a `resume` while it has no
    cancelled one to resume: nothing was written.
    `knowledge.links.audit` answers it with `reason: "extractor_version_not_current"` for a
    `sample` or a `label` of a version the source's profile no longer runs: audit the
    current one. It answers a `label` with `reason: "audit_sample_stale"` when the sample's
    item changed since the sample was drawn: draw samples again, which cuts it again from
    the item's text while the match is still there. Nothing was written.
    `knowledge.links.confirm` answers it with `reason: "finding_changed"` and
    `current_address` when the finding's record names another item than the
    `from_address` sent: nothing was confirmed; read the links again.
    `knowledge.source.import_archive` answers an undo with `job_id` and `reason:
    "not_imported"` for a job that ended before it imported anything, `reason:
    "job_stalled"` for one that stopped without progress (undo it once the source's next
    sync turn ends it), and `reason: "nothing_to_undo"` once every document the job wrote
    was rewritten or removed; and a `cancel_job` of an undo with `reason:
    "undo_not_cancellable"`: wait for it to end, then import the archive again to bring
    its documents back. Nothing was written.
    `knowledge.suites.decision_sample` answers a `draw` with `reason: "task_open"` and the
    open task's `task_id` while the namespace has an open task: close it first.
    `knowledge.suites.decision_label` answers it with `reason: "task_closed"` for an
    action other than `list` while the namespace has no open task, or naming a closed
    one; `"item_changed"` for a label of an item whose document changed after it was
    labelled, or with a pointer to such an item or to one whose document is gone, each
    named in `items`, or, with each pinned revision by item in `revisions`, of an item
    the label is read from that is pinned at another revision than the one it was read
    at;
    `"stale"`, with the current `label_version`, for an `if_version` of another version;
    `"both_labelled"` for a label that would replace one once the item's other label is
    in; `"not_disputed"` for an adjudication of an item whose labels agree; and
    `"not_seated"` for a label or adjudication by a holder of the set past the seats it
    needs, whose claim earlier claims outrank.
    Any other op that answers it names the precondition in its own description, and the
    message says which one failed."""

    code = "PRECONDITION_FAILED"
    status_code = 409

    def __init__(
        self,
        message: str = "",
        *,
        current_sha256: str = "",
        peer_current_sha256: str | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(message, current_sha256=current_sha256, **extra)
        if peer_current_sha256 is not None:
            self.extra["peer_current_sha256"] = peer_current_sha256


class DependsOnNotLinkedError(LoomServerError):
    """500, or the failed write's own server status (503 when ClickHouse did not answer or
    timed out) — a record op (`decision.record`, `requirement.record`, `hypothesis.record`,
    `experiment.record`) recorded its row and record, and the edges to some of its `depends_on` or
    `derived_from` keys were not written. `memory_key` and `record_id` name what was
    recorded and `depends_on_failed` the keys: call the op again with the same fields,
    which restates the record and writes them, or add them with `memory.link`.
    `resting_documents` and `resting_documents_total` name the documents resting on a
    decision when the call changed its claims. The same call sent again, which an SDK sends
    on its own after this 5xx, names none: `memory.backlinks` on the key lists them."""

    code = "DEPENDS_ON_NOT_LINKED"
    status_code = 500

    def __init__(
        self,
        message: str = "",
        *,
        status: int = 500,
        memory_key: str = "",
        record_id: str = "",
        depends_on_failed: list[str] | None = None,
        resting_documents: list[dict[str, str]] | None = None,
        resting_documents_total: int = 0,
    ) -> None:
        super().__init__(
            message,
            memory_key=memory_key,
            record_id=record_id,
            depends_on_failed=depends_on_failed or [],
            resting_documents=resting_documents or [],
            resting_documents_total=resting_documents_total,
        )
        self.status_code = status


class ChecksRequiredError(LoomServerError):
    """409 — a write holds new served text under a memory key or a document address a
    required regression suite covers, and the suite holds no satisfied checks for that
    exact text at its current revision. Nothing was written. `held` lists up to 50 held
    keys in batch order, each
    with `memory_key`, `suite`, `revision`, `state`, the deciding set's `passed`, `failed`
    and `unavailable` cases, its `drifted` cases (left out of the counts because their
    pinned evidence changed, which only a publish that pins the current evidence
    clears), and `content_sha256`, the hash results are recorded under;
    `held_total` counts every held key. An administrator of the namespace records passing
    results for each hash with `knowledge.suites.submit_results`; the same write then
    succeeds. Results cannot clear drifted cases: for an entry with `drifted` above 0 the
    message names first the publish that pins the current evidence, which writes a new
    revision, then results for the hash at that revision. A token narrowed below the
    namespace reads `state` as '' and no counts.
    `content_sha256` is '' for a row graded `high` whose value the request did not carry:
    read the row with `memory.get_by_id` for its hash, or, when a restore is refused, the
    key's newest version with `memory.history`, or, when a namespace rollback is refused,
    the key's newest version at or before the rollback's instant with `memory.history`
    (`until`). Resending the write alone changes nothing.

    A document write answers it the same way for new text under an address a required
    suite covers: each `held` entry carries `source_uri` in place of `memory_key`, and
    its `content_sha256`, the hash of the document's title and text, is always served.
    Results for a document are recorded with `source_uri`. Nothing of the refused
    revision is stored, and the stored revision stays served."""

    code = "CHECKS_REQUIRED"
    status_code = 409
    # The entries `detail.held` serves; the error keeps every one in `held`.
    WIRE_MAX = 50
    # The read the message names for the hash of a `high` row the request did not carry.
    # A restore's key holds no live row, so `memory.get_by_id` answers nothing for it.
    LIVE_ROW_READ = "the row with memory.get_by_id"
    DELETED_ROW_READ = "the key's newest version with memory.history"
    # A rollback holds an earlier version: the live row holds another text and hash.
    ROLLED_BACK_ROW_READ = (
        "the key's newest version at or before the rollback's instant with "
        "memory.history (its `until`)"
    )

    def __init__(self, held: Sequence[Any], *, narrowed: bool = False) -> None:
        super().__init__("")
        # Each entry answers `wire(narrowed=..., value_carried=...)` with its served shape
        # (`server.memory.domain.suite_gate.Held`); a held document answers
        # `wire(narrowed=...)` (`server.knowledge.domain.document_gate.HeldDocument`).
        self.held = list(held)
        self.narrowed = narrowed
        self.value_carried = False
        self.hash_read = self.LIVE_ROW_READ
        self._render()

    def mark_value_carried(self, carried: bool = True) -> ChecksRequiredError:
        """Say whether the request carried the held values, which decides whether the
        hash of a row graded `high` is served. Returns the error, to raise."""
        self.value_carried = carried
        self._render()
        return self

    def mark_hash_read(self, read: str) -> ChecksRequiredError:
        """Name the read that serves the hash of a held `high` row, as the message
        words it (`LIVE_ROW_READ` unless told). Returns the error, to raise."""
        self.hash_read = read
        self._render()
        return self

    def _render(self) -> None:
        # A held document always serves its hash, so its entry takes no `value_carried`.
        wire = [
            entry.wire(narrowed=self.narrowed)
            if hasattr(entry, "source_uri")
            else entry.wire(narrowed=self.narrowed, value_carried=self.value_carried)
            for entry in self.held
        ]
        self.extra = {"held": wire[: self.WIRE_MAX], "held_total": len(wire)}
        self.message = _checks_required_message(wire, self.hash_read)
        self.args = (self.message,)


def _cases_drifted(drifted: int) -> str:
    cases = f"{drifted} case" if drifted == 1 else f"{drifted} cases"
    return f"{cases} drifted: the pinned evidence changed or is gone"


def _repin_commands(suite: str) -> str:
    """The CLI's re-pin of `suite`, whole. The suite's namespace stays a placeholder: the
    caller acts in the namespace it called."""
    return (
        f"`loom suites show {suite} --namespace <namespace> --out suite.json`, then "
        "`loom suites publish suite.json --namespace <namespace> --repin --apply`"
    )


def suite_repin_remedy(suite: str, drifted: int) -> str:
    """What clears the drifted cases of a required suite, as a reviewer reads it: only a
    publish that pins the current evidence, and a pin of evidence that is gone is
    removed first, since a re-pin of it answers `pin_not_found`."""
    return (
        f"{_cases_drifted(drifted)}. Pin the current evidence on the Regression suites "
        f"page (Pin current evidence), or run {_repin_commands(suite)}; for evidence that "
        "is gone, remove its pin or its case from suite.json first"
    )


def _checks_required_message(wire: list[dict[str, Any]], hash_read: str) -> str:
    """The one sentence of the refusal, worded from its first entry: a memory key's, or
    a document's when the entry names a `source_uri`. An entry with drifted cases names
    the re-pin first: the publish writes a revision, and results count only at it."""
    first = wire[0]
    document = "source_uri" in first
    state = f", {first['state']}" if first["state"] else ""
    # A narrowed token is served no counts, so its entry names no drift.
    drifted = first.get("drifted") or 0
    # The re-pin is the administrator's step, as the results are: the writer reading the
    # refusal may not be the one who acts.
    repin = (
        "pins the current evidence (Pin current evidence on the Regression suites page, or "
        f"{_repin_commands(first['suite'])}, with any pin whose evidence is gone, or its "
        "case, removed from suite.json first), then "
        if drifted
        else ""
    )
    at = " at the new revision" if drifted else ""
    if first["content_sha256"]:
        act = (
            f"an administrator of the namespace {repin}records passing results{at} for "
            f"content hash {first['content_sha256']} with knowledge.suites.submit_results"
            f"{' (source_uri)' if document else ''}, then send the same write again"
        )
    else:
        act = (
            f"read {hash_read} for its content hash; an administrator of the namespace "
            f"{repin}records passing results{at} for it with "
            "knowledge.suites.submit_results, then send the same write again"
        )
    if drifted:
        act = f"{_cases_drifted(drifted)}; {act}"
    more = len(wire) - 1
    one, many = ("document is", "documents are") if document else ("key is", "keys are")
    rest = f"; {more} more {one if more == 1 else many} held" if more else ""
    name = first["source_uri"] if document else first["memory_key"]
    return (
        f"'{name}' is held by required regression suite '{first['suite']}' "
        f"(revision {first['revision']}{state}): {act}{rest}."
    )


class CollectionNameTakenError(LoomServerError):
    """409 — no name could be had: the one asked for is used or was a deleted
    collection's (`deleted`), or every name a title derives is taken; `suggestion` is
    a free name when one was found, else ''."""

    code = "COLLECTION_NAME_TAKEN"
    status_code = 409

    def __init__(self, message: str = "", *, deleted: bool = False, suggestion: str = "") -> None:
        super().__init__(message, deleted=deleted, suggestion=suggestion)


class DefinitionPromotionRefusedError(LoomServerError):
    """422 — a definition is promoted only from its live namespace-wide row under a
    `definition/` key, to that same key, and a row of another type is never promoted under
    a `definition/` key."""

    code = "DEFINITION_PROMOTION_REFUSED"
    status_code = 422


class LabelledCopyRefusedError(LoomServerError):
    """422 — no row that carries a label is copied out of its namespace as it is stored
    (`memory.promote`, `memory.move_to_team`, `knowledge.move`): one written from reads of
    other namespaces, served only to a reader of all of them, or one that carries a
    removal. The copy would be stored in the destination itself, where no read checks a
    label, and be served to every reader there; a removal of the destination itself would
    stop the destination's snapshot while an upgrade is in progress. A copy into the row's
    own namespace keeps its removals, except a promotion: the shared layer has no label
    column.
    `knowledge.move`'s refusal names every such document of the call (`labelled`,
    `labelled_count`). Nothing is written."""

    code = "LABELLED_COPY_REFUSED"
    status_code = 422


class SensitiveDefinitionRefusedError(LoomServerError):
    """422 — a definition labelled `medium`, or whose value reads as `medium` or `high`, is
    not promoted: the shared layer serves it to every reader of the namespace."""

    code = "SENSITIVE_DEFINITION_REFUSED"
    status_code = 422


class DefinitionCeilingError(LoomServerError):
    """409 — the promotion would leave the namespace past `memory_shared_definitions_max`
    shared definitions: at the ceiling, demote one to add a new key; past it, demote
    until at most that many remain."""

    code = "DEFINITION_CEILING"
    status_code = 409


class DefinitionNameTakenError(LoomServerError):
    """409 — another shared definition holds this term or an alias; `conflicting_keys`
    names those definitions and `names` the folded names they hold."""

    code = "DEFINITION_NAME_TAKEN"
    status_code = 409

    def __init__(self, message: str = "", *, conflicting_keys: list[str], names: list[str]) -> None:
        super().__init__(message, conflicting_keys=conflicting_keys, names=names)


class TenancyRefusedError(LoomServerError):
    """503 — this cell's Postgres refused a row for an org the cell holds no tenancy row for
    (its org triggers), or a tenancy row (its `loom.tenancy` guard;
    docs/architecture/cells.md): the session that wrote it is not marked as one that ran the
    tenancy check. Nothing was written. A served request meets it only when this process's
    sessions lost the marker (a pooler or proxy that drops the startup parameter: point
    LOOM_PG_DSN straight at Postgres; `loom doctor` names it), a fault of the server, not of
    the call: not retried, since only an operator clears it. A writer that predates the
    check, or a script, meets the SQLSTATE itself; a current Loom with LOOM_CELL unset meets
    this error."""

    code = "TENANCY_REFUSED"
    status_code = 503


class WrongCellError(LoomServerError):
    """409 — the org a verified call acts in is placed in another cell of this
    deployment, or in none and the caller may not place it (docs/architecture/cells.md).
    Nothing was written; the client calls the org's own cell. `detail.org` names the org
    and `detail.cell` its cell when the router named one ('' otherwise): the SDKs carry
    both on `WrongCell`, and `GET /cells/lookup` gives that cell's host."""

    code = "WRONG_CELL"
    status_code = 409

    def __init__(self, org: str, *, cell: str = "") -> None:
        if cell:
            message = (
                f"org {quoted_name(org)} is not held by this cell: it is placed in cell {cell!r}. "
                "Call that cell."
            )
        else:
            message = (
                f"org {quoted_name(org)} is not held by this cell. An org reaches a cell through a "
                "request with a token of that org."
            )
        super().__init__(message, org=org, cell=cell)


class QuotaExceededError(LoomServerError):
    """409 — the write would take its org past its limit on what it holds, under the
    Postgres memory authority: `unit` (`memories` or `documents`), `limit`, and the org's
    `usage` as counted at `measured_at` (UTC). `adding` is what the write adds. Nothing
    was written. Revisions of live memories and sources, deletes and erasure stay open:
    delete what the org no longer needs, or ask a platform admin to raise the org's limit
    (`/v1/admin/tenant_quota.set`)."""

    code = "QUOTA_EXCEEDED"
    status_code = 409

    def __init__(self, unit: str, limit: int, usage: int, adding: int, measured_at: str) -> None:
        super().__init__(
            f"this org holds {usage} live {unit}, and adding {adding} would pass its limit "
            f"of {limit}: delete some, or ask a platform admin to raise the limit",
            unit=unit,
            limit=limit,
            usage=usage,
            adding=adding,
            measured_at=measured_at,
        )


class RepoQuotaError(LoomServerError):
    """409 — the org holds as many repository indexes as its limit (`limit`): an
    org's own limit set through `/v1/admin/tenant_quota.set`, else
    `code_self_service_max_repos`. Nothing was added; remove one (`code.repo.remove`) or ask
    a platform admin to raise the limit."""

    code = "REPO_QUOTA"
    status_code = 409

    def __init__(self, limit: int) -> None:
        super().__init__(
            f"this org already holds {limit} repository indexes; remove one or ask a "
            "platform admin to raise the limit",
            limit=limit,
        )


class RunChecksLimitError(LoomServerError):
    """409 — `run.progress` or `run.complete` reported checks whose new ids would take the
    run past the distinct check ids it may hold (`limit`); `held` is how many it holds.
    Nothing was written; a report of at most `limit - held` new ids, or of ids the run
    holds, is stored. Report a long-lived job's checks under runs of its own."""

    code = "RUN_CHECKS_LIMIT"
    status_code = 409

    def __init__(self, limit: int, held: int) -> None:
        super().__init__(
            f"this call's new check ids would take the run past {limit}: it holds {held}, "
            f"room for {max(limit - held, 0)} more",
            limit=limit,
            held=held,
        )


class OrgSuspendedError(LoomServerError):
    """403 — the org a call acts in is not active in this cell's org registry, or with no
    router in the deployment's own org directory: suspended, or in a state this build does
    not know (docs/architecture/cells.md, "Suspending an org"). The call wrote nothing; a
    platform admin can make the org active again with org.update. Worker passes leave the
    org's queued work in place until it is active again."""

    code = "ORG_SUSPENDED"
    status_code = 403

    def __init__(self, org: str, state: str) -> None:
        super().__init__(
            f"org {quoted_name(org)} is {state}, not active: this cell refuses calls in it",
            org=org,
            state=state,
        )


class OrgNotFoundError(LoomServerError):
    """404 — the org a call acts in has no row in this cell's org registry, which is
    required here (docs/architecture/cells.md, "The org registry"). Nothing was written."""

    code = "ORG_NOT_FOUND"
    status_code = 404

    def __init__(self, org: str) -> None:
        super().__init__(
            "this cell's org registry, which is required here, has no row for org "
            f"{quoted_name(org)}: a platform admin creates it with org.create",
            org=org,
        )


class OrgExistsError(LoomServerError):
    """409 — `org.create` names an org the org directory holds from another create request,
    an org placed before the directory registered it, or another spelling of a placed org's
    name; with no router, a sign-up names an org already in use. Any create or sign-up
    also refuses an org that an absorb begun here and not landed brings
    (docs/architecture/cells.md, "The org directory"; docs/architecture/deployment-moves.md).
    Nothing was written: `org.get` reads an org the directory holds, though not one an
    absorb brings until it lands; or create the org under another name."""

    code = "ORG_EXISTS"
    status_code = 409

    def __init__(self, message: str, org: str) -> None:
        super().__init__(message, org=org)


class OrgNameRetiredError(LoomServerError):
    """409 — `org.create`, a sign-up or an import names an org that was deleted or is being
    deleted: a deleted org's name is never used again (docs/architecture/cells.md,
    "Deleting an org"). Nothing was written; create the org under another name."""

    code = "ORG_NAME_RETIRED"
    status_code = 409

    def __init__(self, org: str) -> None:
        super().__init__(f"org {quoted_name(org)} was deleted, and its name is retired", org=org)


class OrgNotSuspendedError(LoomServerError):
    """409 — `org.delete` names an org that is not suspended: a platform admin suspends an
    org with org.update before deleting it (docs/architecture/cells.md, "Deleting an
    org"). Nothing was written."""

    code = "ORG_NOT_SUSPENDED"
    status_code = 409

    def __init__(self, message: str, org: str) -> None:
        super().__init__(message, org=org)


class OrgDeleteGraceError(LoomServerError):
    """409 — `org.delete` names an org suspended less than `LOOM_ORG_DELETE_GRACE_DAYS` ago,
    with no `immediate` (docs/architecture/cells.md, "Deleting an org"). Nothing was
    written; delete it after `deletable_at`, or with `immediate` and a reason."""

    code = "ORG_DELETE_GRACE"
    status_code = 409

    def __init__(self, message: str, org: str, deletable_at: str) -> None:
        super().__init__(message, org=org, deletable_at=deletable_at)


class OrgRegistryRequiredError(LoomServerError):
    """409 — `org.delete` on a first cell whose org registry is not required yet: a deleted
    org has no live row, and only a required registry refuses an org with none
    (docs/architecture/cells.md, "The org registry"). Nothing was written; an operator makes
    the registry required first."""

    code = "ORG_REGISTRY_REQUIRED"
    status_code = 409

    def __init__(self, message: str) -> None:
        super().__init__(message)


class CellFullError(LoomServerError):
    """409 — `org.create` found every cell it may place the new org on closed, not attached,
    or at its placement limit (`loom cell limit`); the message names each cell and why.
    Nothing was written; an operator raises a limit, opens a cell or attaches one."""

    code = "CELL_FULL"
    status_code = 409


class OwnerClaimSpentError(LoomServerError):
    """409 — an org's owner claim was redeemed, expired or reissued before this redeem spent
    it (docs/architecture/cells.md, "Owner claims"). Nothing was written; a platform admin
    reissues the claim with `org.update`."""

    code = "OWNER_CLAIM_SPENT"
    status_code = 409


class DomainClaimedError(LoomServerError):
    """409 — another org verified this mail domain (docs/architecture/cells.md, "Platform
    sign-in"): one org holds a domain. Nothing was written; that org's admin releases it
    with `org.domain.remove`."""

    code = "DOMAIN_CLAIMED"
    status_code = 409


class DirectoryReconcilingError(LoomServerError):
    """409 — the cell an org is placed on has not read the router's org directory to its end
    since its last control claim or a directory restore, so the directory writes no row of
    its orgs yet; the message names the cell. Nothing was written; the cell catches up within
    seconds: retry after `retry_after_s`."""

    code = "DIRECTORY_RECONCILING"
    status_code = 409

    def __init__(self, message: str, *, retry_after_s: int = 5) -> None:
        super().__init__(message, retry_after_s=retry_after_s)


class OrgRegistryUnavailableError(LoomServerError):
    """503 — the org ops need the router's org directory, which the first cell of a router
    serves (`LOOM_CELL` set, under the Postgres authority), an org's own cell for its
    `remove_org_admin`, and `org.scim.*` the Postgres authority, which holds an org's SCIM
    tokens. Here an org is the claim its tokens carry. Not retried: only the deployment's
    configuration changes it."""

    code = "ORG_REGISTRY_UNAVAILABLE"
    status_code = 503

    def __init__(self, message: str) -> None:
        super().__init__(message)


class SourceReplacedError(LoomServerError):
    """409 — the document source was removed and added again as another source
    during the call (an update's or a rotate's probe, a sync request, a push
    confirmation, an archive import); act on the current one."""

    code = "SOURCE_REPLACED"
    status_code = 409


class ImportInProgressError(LoomServerError):
    """409 — the document source already has an archive import job previewing, queued,
    running, cancelling, waiting to undo or undoing (`job_id`, `state`). A previewing,
    queued or running job can be stopped with `cancel_job`; for the others, wait for it to
    end. Nothing was written."""

    code = "IMPORT_IN_PROGRESS"
    status_code = 409


class SourceWorkerNamespaceSharedError(LoomServerError):
    """409 — the agent whose namespace it is has lent it to another agent, so no document
    source is assigned to a worker subject there: the copies would reach readers the
    assignment never named. The agent takes its shares back (`grants.unshare_agent`)
    first."""

    code = "SOURCE_WORKER_NAMESPACE_SHARED"
    status_code = 409


class NamespaceHoldsAssignedSourceError(LoomServerError):
    """409 — the namespace holds a document source assigned to its agent's worker
    subject, so the agent does not lend it to another agent: who reads those copies is
    not widened in Loom. Remove the source (`knowledge.source.remove`) first."""

    code = "NAMESPACE_HOLDS_ASSIGNED_SOURCE"
    status_code = 409


class SourceRetiringError(LoomServerError):
    """409 — the copies of a source assigned to a worker subject are still being retired.
    Until the retirement is cleared, no source takes the name of a removed one, and a
    switched one, whose copies at its previous home are going, takes no other switch;
    retry then, or use another name."""

    code = "SOURCE_RETIRING"
    status_code = 409


class SourcePausedError(LoomServerError):
    """409 — the source is paused, so it takes no sync or refresh request. Resume it with
    `knowledge.source.update` (`paused: false`), then ask again."""

    code = "SOURCE_PAUSED"
    status_code = 409


class SourceAddressTakenError(LoomServerError):
    """409 — a document that a worker subject uploads for its source has an address
    another writer's live document already holds. Nothing was written, and that
    document is left as it is."""

    code = "SOURCE_ADDRESS_TAKEN"
    status_code = 409


class ClaimLostError(LoomServerError):
    """409 — the turn a worker subject claimed on a document source is no longer its
    own: the turn ran past its bound, the source's registration was rewritten (changed,
    paused or removed), the claim is not one the server issued, or the caller is not
    the source's worker subject. Nothing was written. Call
    `knowledge.source.worker.claim` again for the next turn. `reason: tier_mismatch`: the
    deployment's environment tier changed since the claim and no longer matches the
    source's, whose turns wait until a namespace admin resolves it."""

    code = "CLAIM_LOST"
    status_code = 409


class ErasureRunningError(LoomServerError):
    """409 — an erasure that will still run covers the namespace: a document source added
    or updated now would outlast it, since its first step may already have read the
    namespace's sources. Retry once the erasure finishes (`erasure.status`). A knowledge
    report or a correction is refused the same way while an erasure that reaches the row,
    its namespace's or one of the people it names, is unfinished or finished after the
    request began; so is an answer report's close while one that deletes its label is,
    a live source's add, rotate or remove while an erasure of its namespace is, and a
    proposed live operation's approval while an erasure of the person who wrote the kept
    run its golden parameters come from is. `knowledge.suites.decision_label` answers it
    while an erasure of the namespace, of a sampled item's namespace or of the person who
    drew the items is unfinished or finished after the request began, when the action
    would pin an item again or mark it drifted: that row copies the item row the erasure
    may have taken. A content shard's writer answers it while its namespace's directory
    row is `dropping` (docs/architecture/content-directory.md)."""

    code = "ERASURE_RUNNING"
    status_code = 409


class LegalHoldError(LoomServerError):
    """423 — a legal hold preserves a document the call would delete, move or strip of its
    source:* tags (knowledge.delete, knowledge.bulk_delete, knowledge.move,
    knowledge.source.exclude, knowledge.add/upsert/bulk_add/update_metadata/ingest, a
    knowledge.move whose copy would replace a deleted document at its destination, and a
    knowledge.source.held purge, which deletes the document's earlier versions).
    Nothing was written, for any document of the call, unless a move met a hold placed
    while it ran, under one document's claims: that document stays, and every other
    document the call moved stays moved (`moved` names them). It names every held
    document of the call (`held`, `held_count`) and their namespace (`namespace`, a
    move's destination for a deleted document there); a namespace admin's answer also
    names the holds (`hold_ids`), anyone else's, and that of a request narrowed to an
    audience, none. Leave the documents out and call again; a namespace admin releases a
    hold when its matter closes. namespace.delete, collection.delete and code.repo.remove
    refuse the same way while a legal hold is active on the namespace (`hold_ids` names
    the holds); nothing is removed."""

    code = "LEGAL_HOLD"
    status_code = 423


class HoldsUnreadableError(LoomServerError):
    """503 — the namespace's legal holds could not be read, so every document of it is held:
    nothing was changed, unless a move met it for one document, under its claims or when
    the erasures waiting on it could not be read: that document stays, and every other
    document the call moved stays moved (`moved` names them). A source worker's commit
    answers it too when a hold placed since its read kept a copy it reports gone; for
    either cause, the copies past retention it already removed for good stay removed.
    Retry after `retry_after_s`."""

    code = "HOLDS_UNREADABLE"
    status_code = 503
    failure_dependency = "store"  # a background pass holds on it, charging no item

    def __init__(self, message: str = "", *, retry_after_s: int = 5, **extra: Any) -> None:
        super().__init__(message, retry_after_s=retry_after_s, **extra)


class ReadsLlmFreeError(LoomServerError):
    """409 — `memory.ask` or `code.ask` asked for a model's answer while
    `LOOM_READS_LLM_FREE` is on. Resending the same request never succeeds;
    the retrieval-only flag the message names returns the recalled evidence."""

    code = "READS_LLM_FREE"
    status_code = 409


class LLMDisabledError(LoomServerError):
    """409 — the op needs a server-side LLM, which `LOOM_LLM_PROVIDER=none` turns off.
    Resending never succeeds; an operator who sets an LLM provider ends it. The LLM
    client factories raise it, so no client exists under `none`."""

    code = "LLM_DISABLED"
    status_code = 409


class GrantWouldDowngradeError(LoomServerError):
    """409 — `grants.create` asked for a role below the subject's current
    active grant on that namespace. The grants table is a
    ReplacingMergeTree keyed on (org, namespace, subject), so the insert would
    silently replace an admin with a viewer. Carries both roles; the caller
    repeats the call with `replace=true` to lower the grant on purpose."""

    code = "GRANT_WOULD_DOWNGRADE"
    status_code = 409

    def __init__(
        self, message: str = "", *, current_role: str = "", requested_role: str = ""
    ) -> None:
        super().__init__(message, current_role=current_role, requested_role=requested_role)


class GrantBusyError(LoomServerError):
    """503 — the call lost a race on a grant, account, bot or tracker source: another
    change held it past the wait, changed it after the call read it, or moved the bot to
    another org; send it again.

    The call did not make the change the race was over. Retry after `retry_after_s`: an
    admin route (`/v1/admin/bots.*`, `/v1/admin/sso.*`) sent again as it was reads the row
    afresh and admits the org it is in then; an op is resent as its idempotency allows."""

    code = "GRANT_BUSY"
    status_code = 503

    def __init__(self, message: str = "", *, retry_after_s: int = 1) -> None:
        super().__init__(message, retry_after_s=retry_after_s)


class OverloadedError(LoomServerError):
    """503 — too busy, retry: a namespace's document-source lease, definition-promotion or
    credit-retraction claim, the ClickHouse pool or its streams, ClickHouse's shared memory,
    the process's Postgres pool or one of its classes of Postgres sessions, the document
    bucket's transfers or streams, an override's lock, the blacklist's regex matchers, or a
    conversation delete or compaction stayed contended. The ClickHouse pool: every pooled
    connection was busy past `ch_pool_wait_ms`, or no slot of the pool's share freed within
    the statement's class deadline; the Postgres pool or a session class
    (`pg.PgPoolBusyError`, `pg.PgSessionBusyError`): every connection or session stayed in
    use past `pg_acquire_wait_ms`, or a background task's statement timeout; ClickHouse's
    memory: a statement found the server's or the ClickHouse user's memory, which every
    query shares, used up; the lock or lease: a sibling held it past its wait; the matchers:
    the org's share of them stayed busy, and the write is refused rather than stored
    unchecked; a conversation compaction: writes to the thread's embeddings kept landing;
    insights.query while its replica's probe has no answer from ClickHouse, or, with
    `doc_sets`, before the probe found the form a document set takes (`retry_after_s` 5); a
    document source a build without items cannot read, while such a build may still serve; a
    source another write changed during an update's or a rotate's probe;
    `knowledge.corrections.open` while a live replica lacks the corrections table
    (`retry_after_s` 30) or while another open of the same inputs by the same opener holds
    their claim, and a checkpoint, a close or a cancel of a correction likewise; a service
    account's `memory.copy_rule.run` while a live replica lacks the copy rule run table
    (`retry_after_s` 30), or while another run of the rule is writing;
    `assistant.feedback.submit` while a live replica lacks the answer feedback table
    (`reason: "rollout_incomplete"`, `retry_after_s` 30); a retention
    lengthening (`namespace.register`, `org.set_retention`) a table's full hold list cannot
    take, until its next hold restamp; `namespace.register` turning a namespace's review
    rule on while a live replica lacks the rule's column (`retry_after_s` 30); a write the
    review rule checks while the namespace's rule cannot be read (`retry_after_s` 1); a
    facet count or a facets `group_by` over a person-typed field while a namespace's person
    grouping setting cannot be read (`retry_after_s` 1; nothing was counted); a
    session erasure or `conversation.delete` while a live replica lacks the session scope
    (`retry_after_s` 30); every speaker erasure while a live replica runs a build before
    the one that judges a decision at the revision it was mined from and reads the scope's
    namespaces by every stored version, which implies the speaker scope, the read
    receipts' person columns and private store, and the build that strips code rows and
    rewrites mirror copies (`reason: "rollout_incomplete"`, `retry_after_s` 30); an
    erasure request with a `reference` while a live replica lacks the speaker scope
    (`retry_after_s` 30); a `conversation.delete`
    while the caller has three session deletes unfinished (`retry_after_s` 60); a write of a
    knowledge document whose source's claim another write held past its 10 s wait (`reason:
    "source_busy"`, `retry_after_s` 2; nothing was written); a `knowledge.grep` call while
    every grep slot of the process stayed busy past `ch_pool_wait_ms` (`reason:
    "grep_busy"`); an agent's document change while its namespace's review rules cannot be
    read (`reason: "rules_unread"`, `retry_after_s` 5; nothing was written); turning
    protection on while a live replica runs a build that does not enforce it (`reason:
    "rollout_incomplete"`, `retry_after_s` 30); `decision.review` while a live replica lacks
    the review records table (`retry_after_s` 30), while another review of the decision is
    being saved (`retry_after_s` 1), or while a namespace erasure runs or the erasure ledger
    cannot be read when an attestation no record explains must be recorded first
    (`retry_after_s` 2; nothing was written); `session.brief_save` while another save of the
    same session brief held its claim past the 10 s wait (`retry_after_s` 2; nothing was
    written); `code.repo.set_pr_decisions` while another save of the same trunk's switches
    held its claim past the 5 s wait (`retry_after_s` 1; nothing was written);
    `knowledge.composite.set`, `.approve` or `.remove` while another change of the same
    composite read held its lease past the 5 s wait, or a set or approve that brings a name
    into service while another such change of the namespace did (`reason: "composite_busy"`,
    `retry_after_s` 1; nothing was written), and `knowledge.composite.set` while a live
    replica lacks the composite reads table (`reason: "rollout_incomplete"`,
    `retry_after_s` 30; nothing was written); `erasure.suppressions_remove` while another
    Remove of the same keep-out entry held its claim past the 5 s wait (`retry_after_s` 1;
    nothing was removed); the
    assistant while this web process already runs its limit of answers in the namespace
    (`reason: "answer_slots"`, `retry_after_s` 5), or under an audience while a live replica
    runs a build that does not read an answer token's audience (`reason:
    "rollout_incomplete"`, `retry_after_s` 30); the fleet
    gate of a workstream brief's close (`session.brief_close`) while a live replica lacks
    the workstream marks table (`retry_after_s` 30); a `memory.move` of a requirement,
    hypothesis, experiment or decision row that holds kind status or set-aside tags while a
    live replica runs a build that drops them, and a `hypothesis.record`,
    `requirement.record`, `experiment.record` or `memory.set_aside` while one does
    (`retry_after_s` 30; nothing was written); a `code.scip_ingest` part whose upload lease
    ended before it was stored (`retry_after_s` 1; nothing was stored); an `org.issuers.set`
    naming required claim conditions while a live replica runs a build that does not enforce
    them (`reason: "rollout_incomplete"`, `retry_after_s` 30; nothing was written); a
    `knowledge.source.update` with `secret_policy` or `secret_allow_patterns`, or a
    `knowledge.source.held` list, while a live replica runs a build that does not screen
    documents, with `exclude_authors` while a live replica runs a build that stores no
    author kinds, or with `bot_threads` while one runs a build that stores no bot thread
    rule (`reason: "rollout_incomplete"`, `retry_after_s` 30, the text
    `machines.ROLLOUT_INCOMPLETE`; nothing was written); a `bots.create` that sets
    `companion_writer` or `declares_derivation` while a live replica runs an older build,
    and, once every replica ran this one and an older build serves again, any content
    call, a write such as `memory.set` included, and any `run.begin` by a bot whose reads
    are recorded, before its handler runs (the same reason, retry and text; nothing was
    stored or served); a `memory.set`, `memory.pin` or `knowledge.upsert` whose label
    names a namespace while a live replica runs a build that does not store labelled rows,
    or whose label drops a namespace for every reader of its target while one does not
    apply removals, and a `namespace.restore` of a snapshot row that carries such a label
    (the same reason, retry and text; nothing was written); a `namespace` or
    `namespace_list` erasure that reaches rows other namespaces hold labelled with an
    erased name while a live replica runs a build without the step that erases them (the
    same reason, retry and text; no saga was started); a `knowledge.source.held` release
    or purge while a live replica runs a build whose purge of a document's older versions
    deletes the decision (the same reason, retry and text; nothing was written); a
    `knowledge.source.held` call on a mirrored source whose readers could not be checked
    (`retry_after_s` 30; nothing was listed or written); a `knowledge.source.add`,
    `.update` or `.worker_assign` turning `discover_org_wide` on while a live replica runs
    a build that does not read it (`reason: "rollout_incomplete"`, `retry_after_s` 30;
    nothing was written); a `knowledge.source.add` whose profile declares
    `unresolvable_schemes`, or a `.update` that changes them to a non-empty list, while a
    live replica lacks the link target checks table (the same reason and retry; nothing
    was written); a `namespace.register` or `collection.settings_set` changing a label
    setting while a live replica runs a build that does not apply default labels (the same
    reason, retry and text; nothing was written); a
    `knowledge.suites.publish` while a live replica runs a build that serves no suite, or
    that drops or does not check what the publish carries (a document selection, the
    requirement, a case's pin), its text naming what that replica lacks (`retry_after_s`
    30; nothing was written); a `knowledge.suites.decision_sample` `draw` or `close` while
    a live replica lacks the decision strata table (`reason: "rollout_incomplete"`,
    `retry_after_s` 30, the text `machines.ROLLOUT_INCOMPLETE`; nothing was written), and a
    `draw` while another draw of the namespace holds its claim (`reason: "draw_busy"`,
    `retry_after_s` 5; nothing was written); a write
    that waits until every live replica runs its build (`reason: "rollout_incomplete"`,
    `retry_after_s` 30, the text `machines.ROLLOUT_INCOMPLETE`; nothing was written): a
    source rule or control, a source card, a `github` source's repository item `boards`
    or kind option `board_rules`, a legal hold on a mirrored source or a repository's
    documents, a repository documents option with a collection, link rules, path facets
    or `{doc_path}` (`code.repo.set_documents`), a `namespace.register` or
    `collection.settings_set` that sets an archive field (`archived_on`,
    `preferred_namespaces`, `archived_down_rank_factor`) or `decision_categories`, turns
    `memory_protection` on, changes the attribution opt-out list (its dry run too), changes
    `facet_person_grouping` or changes the default answer set, a
    `namespace.register_ontology` that sends a relation field, a derived rule or an entity
    kind's spec, a `memory_schema.register` or `.propose` that declares a `link`,
    an archive import (`knowledge.source.import_archive`), a source's assignment to a
    worker subject, its preview and a pause, a resume or a `discover_org_wide` change of
    an assigned source (`knowledge.source.worker_assign`, `.worker_assign_preview`,
    `.update`), an assignment or its preview with `access: mirrored`, a push source's
    assignment or its preview, a table source's that sets `owner_webhook` or `derived`, a
    `webhook.register` with `source.erasure_notice`, a
    `knowledge.source.push_configure` with `scheme: standard_webhooks`, a source's
    environment tier (a `knowledge.source.add` that stores a `tier`, and every
    `knowledge.source.update` with `tier` or `tier_override_reason`), a live source's
    environment tier or override (a `live.source.add` that changes either), a
    `knowledge.ingest` of an audio or video upload, an explicit declaration of an item's
    links or aliases before every live replica runs the link writers, a `grants.create`
    that lists `field_classes`, a source profile whose facet rule gains a `field_class` or
    a `namespace.restore` whose snapshot's grants list one before every live replica
    serves field classes, a `grants.create` to `public` (its dry run too) while a live
    replica does not read public grants, a live source's add, rotate or remove while a
    live replica lacks the live source tables, a `decision.record` that sends `owner`,
    `due` or `evidence`, a person erasure (`erasure.request`, scope `speaker`) whose
    preview record holds a derived document, memory or shadow row, a
    group consent (`delegation.admin_consent.set`) or a member's opt-out of one
    (`delegation.revoke`), a `content.screen_terms.set` while a live replica lacks the
    outbound screen's terms table, and a `learnings.review` promote of a proposed live
    operation, which a later build approves; a live source's add, rotate or remove while
    another change of the namespace's live sources holds their claim (`retry_after_s` 1; nothing was
    written); an archive import
    while the org already runs `knowledge_source_archive_jobs_max_per_org` jobs (`reason: "busy"`,
    `retry_after_s` 60; nothing was written); an archive import's undo while a document
    under the job's addresses still waits on its publication to ClickHouse (`reason:
    "publication_pending"`, `retry_after_s` 30; nothing was counted or written); a
    `cost.summary` grouped by `idp_group` under
    the Postgres authority while the process's `cost_group_reads_max_concurrent` slots for
    such reads stayed busy past the op's budget (`reason: "group_reads_busy"`,
    `retry_after_s` 1); a document write whose text the secret screen's detector failed on
    while a live replica runs a build that cannot read a held passage (`reason:
    "screen_failed"`, `retry_after_s` 30; nothing was written: once every replica can, the
    retry holds the text); a `namespace.confirm_ontology` while a check of one of the
    entry's repositories held its refs lease past the 10 s wait (`reason:
    "repository_busy"`, `retry_after_s` 10, `repo` when the caller reads the repository;
    nothing was written); a page read of a `live.query` handle while the caller's access
    to a page's namespace or its operation's audience cannot be verified (`reason:
    "reach_unverified"`, `retry_after_s` 5); a `code.paths_ingest` part 0 while its
    namespace holds `WAITING_BATCHES_MAX` batches that wait to be applied, or that would
    take the stored parts of its org's waiting batches past
    `code_paths_org_waiting_max_bytes` (`retry_after_s` 60; nothing was stored), or a part
    whose start or part lease another upload holds (`retry_after_s` 1); a result a code
    op builds at one indexed head (a map, a drafted document, a bundle, a diagram, a rename
    plan) while a shipped index is half applied to an entry another Loom instance indexes
    (`reason: "shipment_unfinished"`, `retry_after_s` 60; nothing was built);
    `compliance.export` and its pack route while a live replica lacks the export table
    (`reason: "rollout_incomplete"`, `retry_after_s` 30); a `knowledge.source.update` that
    sets a source's `unfurl` option while a live replica lacks its column (`reason:
    "rollout_incomplete"`, `retry_after_s` 30; nothing was written); a
    `namespace.register_ontology` while another save of the namespace's vocabulary held
    its claim past the 5 s wait, or a `namespace.apply_ontology` past the 10 s wait
    (`retry_after_s` 1; nothing was written); a `namespace.plan_ontology` or
    `namespace.apply_ontology` whose YAML waited 2 seconds for the process's parse slot
    (`reason: "parse_busy"`, `retry_after_s` 2); a write that files a session's text in a
    team (`memory.set_from_messages`, `observe.record`, `session.brief_save`,
    `run.complete`, and `working_memory.set`, `.append` and `.replace`) while the person's
    private notes, which it leaves out, cannot be read (`reason: "private_notes_unread"`,
    `retry_after_s` 5; no memory was stored); a `code.index_status` or `code.repos` call
    whose status computation could not start before the status would be
    `code_status_ttl_s` old, behind its namespace's earlier computation or with every
    status slot of the process busy (`reason: "status_busy"`, `retry_after_s` 1; the
    refused status sent no read); a `memory.record.write` of a record whose schema
    declares a `link`, after its record is stored, while another write of its finding
    held the finding's lease past the 5 s wait (`reason: "finding_busy"`) or when the link
    store failed or refused its link (`reason: "finding_unlinked"`),
    `retry_after_s` 1, the text saying the record is stored: write it again to link it, or
    to read the refusal; a `knowledge.links.confirm` while another write of the
    finding held its lease (`reason: "finding_busy"`, `retry_after_s` 1; nothing was
    confirmed); and a `knowledge.source.worker_assign`, its preview or a
    `knowledge.source.update` that sends mail fields while a store of people's addresses
    the personal-mailbox guard reads cannot be read (`reason: "person_stores_unread"`,
    `retry_after_s` 5; nothing was written).
    Safe to resend on an idempotent op, when it came before the handler ran, or when the
    raise names `retryable` itself; `retry_after_s` is the wait."""

    code = "OVERLOADED"
    status_code = 503

    def __init__(self, message: str = "", *, retry_after_s: int = 1, **extra: Any) -> None:
        super().__init__(message, retry_after_s=retry_after_s, **extra)

    @property
    def failure_dependency(self) -> str | None:
        """`store` for a busy pool, stream or memory, which a background pass holds on,
        charging no item; None for a refusal with a `reason` (a contended claim, a rollout
        not finished), which is the item's to retry: holding every job on it would stall
        the pass for one item's contention."""
        return None if self.extra.get("reason") else "store"


class OverrideBusyError(OverloadedError):
    """OVERLOADED because another web process was updating the same runtime
    override; the admin route waits it out, and nothing changed."""


class RateLimitedError(LoomServerError):
    """429 — the caller is over one of its admission limits (the org's in-flight requests,
    memory vector scans, knowledge.grep calls, one caller's identity.members_in checks or
    cost.summary reads by idp_group under the Postgres authority, `reason:
    "group_reads_org_busy"`), or the assistant's share of the
    namespace's daily model cost cap is spent (`reason: "daily_cap"`, `retry_after_s`
    3600); `retry_after_s` is the hint the SDK's retry layer honours. A refusal by a token
    bucket names the bucket in `tier`: `namespace`, `slot`, `org`, `actor`, `subject`,
    `trust_domain`, or a bot's own `bot_rate` or `bot_daily_requests`. A bot over its own
    quota answers with `reason` `bot_rate` (its rate), `bot_daily_requests` (its requests in
    a rolling 24 hours) or `bot_daily_cost` (its spend in the last 24 hours, with
    `limit_usd`, `spent_usd` and a 3600 s wait), each naming the `bot` and its bound."""

    code = "RATE_LIMITED"
    status_code = 429

    def __init__(self, message: str = "", *, retry_after_s: int = 1, **extra: Any) -> None:
        super().__init__(message, retry_after_s=retry_after_s, **extra)


class GatewayRequiredError(LoomServerError):
    """503 — a model call named a host LOOM_INFERENCE_GATEWAY_HOSTS does not
    list while the gateway is required (`LOOM_INFERENCE_GATEWAY_REQUIRED`, or a
    workload token); the message names the host. Also every data-plane request
    on a server whose saved model configuration the check refuses, until a
    replacement is saved or the configuration is reset; that answer names no
    host. A setting to fix, not an outage: never retried. A classifier or
    reranker refused the same way fails open instead: the caller's type, or
    the input order, stays."""

    code = "GATEWAY_REQUIRED"
    status_code = 503


class EgressRefused(LoomServerError):
    """503 — an outbound call named a host the outbound host allowlist does not list
    while `outbound_hosts_mode` is `enforce`; the message names the host, and nothing
    was sent to it. A setting to fix, not an outage: never retried, and no provider is
    marked failing for it. A webhook or tracker host check answers the same sentence
    through its own refusal."""

    code = "EGRESS_REFUSED"
    status_code = 503


class ModelCallRefused(LoomServerError):
    """403 — the inference gateway refused the call for the identity it was made
    for: that identity's refusal, not the provider's failure. The answer is one
    `LOOM_INFERENCE_IDENTITY_REFUSALS_JSON` lists under `refused` (an agent over
    its budget, an agent not allowed). It is not retried, marks no provider
    failing and switches no org off; a background job leaves that identity's
    calls to the same model for `LOOM_INFERENCE_REFUSAL_COOLDOWN_SECONDS`.
    `gateway_status` and `gateway_code` say what the gateway answered."""

    code = "MODEL_CALL_REFUSED"
    status_code = 403

    def __init__(self, message: str = "", *, hold_s: float = 0.0, **extra: Any) -> None:
        super().__init__(message, **extra)
        # How long a job leaves the identity's calls to that route and model (0: none
        # held); not part of the answer.
        self.hold_s = hold_s


class ModelCallDeferred(ModelCallRefused):
    """503 — the inference gateway asked the call's identity to wait for
    `retry_after_s`, its `Retry-After`. The answer is one
    `LOOM_INFERENCE_IDENTITY_REFUSALS_JSON` lists under `wait` (too many of the
    agent's requests in progress). A request's call asked to wait two seconds or
    less waits once and asks again first; a background job holds that identity's
    calls to the same model as long. The SDKs raise it as `BackendUnavailable`,
    the wait in `detail.retry_after_s` and the `Retry-After` header."""

    code = "MODEL_CALL_DEFERRED"
    status_code = 503


class ModelEndpointInsecure(ModelCallRefused):
    """503 — a model call for a restricted scope named a plain-HTTP or keyless endpoint
    whose host is neither loopback nor listed with a reason in
    `model_endpoint_insecure_allowed`; nothing was sent. The message names the endpoint's
    setting, and its host only to a platform admin. A setting to fix: never retried. A
    background job leaves the scope's calls for `hold_s`, no attempt spent; a call the
    answer can do without, such as a reranker, a classifier, the duplicate check's judge,
    code.ask's question embedding, or the vector leg of a code search, a tracker search or
    the bisect fusion, falls back as for any failure of that call. Without its synthesis,
    code.ask abstains with the cited evidence, as when the synthesis fails."""

    code = "MODEL_ENDPOINT_INSECURE"
    status_code = 503


class BackendUnavailableError(LoomServerError):
    """503 — ClickHouse, the document bucket, a cell's tenancy read or placement, the
    router's directory or git failed, an `at_commit` read's mirror is not ready, or a
    session-protection proof was not read. The router's lookup and operator API send the
    code for their directory. `retry_after_s` is the wait: 1 s, unless the router named
    one, the mirror read asks for half of `LOOM_CODE_BOOTSTRAP_MIRROR_RETRY_S` (at most
    60 s either way), a credit retraction's mutation check, a session-protection proof
    that was not read, a mirror latch that could not be set or a source removal whose links
    could not be retracted (the source is not removed) asks for 5 s, a brief save whose
    insert was not confirmed asks for 30 s, or a memory deletion met a write fence left to
    expire, when it is the seconds until that fence expires (1 to 60). A knowledge report or
    a correction answers it when the directory that names the token's person could not be
    read, or when its write fence stayed contended: resend the same call. A list at another
    time answers it when each of its three readings of a page met an erasure the reading
    before it lacked: resend once the erasures have landed. `cost.summary` answers
    it when the cost rollup refreshed between its two reads three times running: resend
    the call. `decision.record` answers it when the store did not answer, or did not
    confirm a retirement, while it retired the decisions `supersedes` names, once the
    decision itself was recorded: resend the same call, which supersedes them.
    A read of several memory keys answers it when each of its four fetches lacked the
    version its locate had just named for a key, because the key was written again and
    that version merged away, or the fetch's replica trails the locate's: resend the
    call.
    On content shards (docs/architecture/content-directory.md), a read of a namespace's
    documents answers it with `reason: "namespace_moved"` and a 1 s wait when the namespace
    moved again after the read had read the directory a second time, and a namespace's
    writer with `reason: "namespace_restoring"` and a 30 s wait while its namespace is being
    restored: resend the call.
    `memory.instructions_plan` answers it when each of its two passes read a memory
    that changed between the pass's two reads of it: resend the call.
    `code.draft_doc` answers it with `reason: "index_unread"` when the repository's index
    could not be read before anything was drafted: resend the call.
    `facts.list`, `facts.related` and `facts.traverse` with a type filter, and
    `memory.search` and `search.query` with `entity_type`, answer it with
    `reason: "ontology_unread"` or `"entity_types_unread"` and a 10 s wait when the
    namespace's vocabulary or its entity types could not be read: nothing was filtered,
    so resend the call.
    `erasure.suppressions_remove` with `address` answers it when resolving the link could
    not read what `knowledge.source.locate` reads, or more keep-out entries hold the
    link's addresses than `erasure_keep_out_max_entries`: nothing was removed.
    `namespace.confirm_ontology` answers it with `reason: "ref_access_unread"` when the
    repository registry or a grant that decides whether the caller reads a stale ref's
    repository could not be read: nothing was written; resend the call.
    `namespace.export_ontology` answers it the same way when such a read failed and the
    export would leave a code ref out: no document was written; resend the call.
    `namespace.apply_ontology` answers it with `reason: "files_unrecorded"` when its terms
    were written but the file's record was not: resend it with a `base` or without
    `prune`, which records the file and writes nothing more; a prune with no `base` sent
    again with the same `expect` is refused and records nothing, and planned again it steps
    its seed relations again.
    `namespace.register` and `collection.settings_set` answer it with `reason:
    "optout_unreadable"` and a 5 s wait when a change to the attribution opt-out list
    finds the stored list unreadable, and with `reason: "label_reach_unread"` and a 5 s
    wait when a grant that decides whether the caller reads a namespace a `default_label`
    change adds could not be read: nothing was changed, so resend the call.
    A call sent with an idempotency key answers it with `reason: "idempotency_unavailable"`
    when the store of stored answers or of in-progress claims did not answer: nothing
    ran, so resend the same call with the same key.
    With no router, every call in an org answers it while this process has not read the
    deployment's org directory within `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS`, and
    org.update answers it, with a 30 s wait, for a suspension while a live replica runs a
    build that would still serve the org: resend once the rollout ends.
    `live.source.check` answers it, with a 30 s wait, under `outbound_hosts_mode=enforce`
    with `outbound_hosts_implicit` true while its process has not read the approved live
    source hosts: nothing was checked.
    `live.source.add`, `.rotate`, `.check` and `.approve` answer it with `reason:
    "connections_in_use"` and a 10 s wait when the target refused the check's login
    because every connection the login may hold is in use, and the process held none of
    them idle to run the check on; `.add` and `.rotate` also when the check passed on an
    idle one, and `.check` when it ran on one with no passing login result stored, since
    an idle connection proves no new login: nothing was stored. A connection limit of 0
    refuses every new login, so the message also says to raise it.
    `knowledge.access.explain` answers it when a grant, an org admin row, an access list, a
    membership or a directory row that decides its answer could not be read: resend the call.
    `grants.resolve` answers it with `reason: "grant_directory_unread"` and `retryable: true`
    when the namespace's grants or the account directory that ties a person's spellings could
    not be read: no spelling was answered as ungranted, so resend the call.
    A change of a tracker source (`tracker.source.add`, `set_mapping`, `set_audience`,
    `rotate`, `remove`) answers it with `reason: "sources_registry_unread"` and `retryable:
    true` when the source registry could not be read under the source's claim: nothing was
    written, so resend the call. `tracker.source.check` answers it the same way when the
    registry row that names the store a binding reads could not be read: nothing was
    checked, so resend the call.
    `namespace.try_ontology` answers it with `reason: "vocabulary_unread"` and a 10 s wait
    when the namespace's team vocabulary could not be read, never an empty block: resend
    the call.
    `knowledge.source.update` with card fields answers it with `reason:
    "card_shown_unverified"`, `retryable: true` and a 5 s wait when an example's
    `knowledge.get` names a card whose look-up could not tell whether the probe's reader
    is shown it: nothing was written, so resend the call.
    A write that makes or writes a namespace's mirror (`knowledge.source.add` of a
    mirrored source, `knowledge.source.worker.put` and `.put_identities` of one) answers it
    when the deployment's mirror latch could not be set first: nothing was written to the
    mirror, so resend the call (a `.put_identities` page writes its users, which are not
    kept in the mirror, before its groups).
    `erasure.request` answers it for a `speaker` scope with `reason: "grants_unread"` when
    a grant that decides whether the caller may read or erase a row added from the
    identifier search that the erasure changes could not be read: nothing was stored;
    resend the call. It answers it with the same reason for a `namespace` or
    `namespace_list` scope, and `collection.delete` does too, when the admin check of a
    namespace that holds rows labelled with an erased name, the label sets of its derived
    shadow, or the grant of a namespace one of those sets names could not be read: no
    erasure was started; resend the call.
    `knowledge.source.held` answers it with `reason: "sealing_unavailable"`, `retryable:
    false` and no retry hint when a held value cannot be opened, because the secret it
    was sealed under is not set on this server: an operator fixes the deployment's
    settings, and nothing was written.
    `delegation.grant` answers it with `retryable: false` and no retry hint once it has
    spent the consent link: `reason: "not_recorded"` when the consent may not have been
    recorded, with `outcome_unknown: true` once its write was sent (a write cut off may
    still land), and `reason: "bot_not_told"` when it was recorded but no code could be
    signed for the bot. A resend finds the link spent: ask the bot for a new link, whose
    approval records or renews the consent.
    Any op that opens or seals a stored credential answers it with `reason:
    "sealing_unavailable"` and a 30 s wait while its process's key manager has not
    unwrapped the sealing root (LOOM_SEALING_KMS_KEY): resend once it answers. A signer of
    audit notes answers it with `reason: "audit_key_unavailable"` and a 5 s wait while no
    audit key is active or its private part does not open there.
    `knowledge.source.locate` answers it when a stored row, a keep-out entry, an exclusion
    list, a listing's unread row or the caller's access plan that decides its answer could
    not be read: nothing partial is answered; resend the call.

    The proof is not read when it runs past its deadline, when the store could not answer
    one of its statements (no connection, every pooled connection in use, or a state of
    the store's own that clears by itself), or when the process's ClickHouse client
    reconnected while the proof ran. The session-content gate runs it before the body is
    validated, so resending that refusal is safe on any op.

    `entity.decide` answers it with `reason: "identity_unavailable"` when the identity
    of its names could not be read with sequential consistency in its slice, and nothing
    was decided. Once the decision's audit row is written, a failure of the identity key,
    the graph mark or the decision's rows answers it with `outcome_unknown: true`: resend
    the same call, which writes the same decision. `entity.history` answers it with
    `reason: "identity_unavailable"` to a continuation by `entity` whose identity could
    not be read: resend the same cursor. The assistant answers it with `reason:
    "spend_unread"` when its spend in the namespace could not be read: an unread spend is
    never under the cap. Nothing ran yet, so that refusal is `retryable` on the op as on
    the assistant's chat route.

    `session.brief_save` answers it with `outcome_unknown: true` once its insert was
    sent and the claim it holds ran out or the insert was not confirmed: the revision may
    be stored. Sent again after `retry_after_s` (30 s, by when an unconfirmed insert can
    no longer land), the save answers `already-saved` when the brief's newest revision
    holds its session and `event_cursor`; otherwise it is merged again, and items the
    model words differently are kept twice. Before the insert it answers without the
    field, and nothing was written.

    A change that holds a claim of `server.auth.grant_claims` (operation `grant_change`)
    answers it when it outruns the claim's bound, with `outcome_unknown: true` when the
    bound cut a Postgres commit's wait or a ClickHouse write or DDL statement whose
    attempt had started (the client cannot tell whether it reached the server): the
    change may be in force, and is read before it is sent again. After a cut statement
    `retry_after_s` is the statement's bound, the longest the server runs a statement it
    waits on; a mutation the statement queued is applied after that.

    A block that holds a claim of `server.core.leases` (`holding`, `holding_all`) answers
    it when it outruns the claim's bound (`ClaimExpired`), with `outcome_unknown: true`
    when the bound cut a write that may be in force: a Postgres commit that was sent, a
    document's publication, a ClickHouse write or DDL statement whose attempt had started,
    or under a claim that settles its writes an insert ClickHouse has not answered. A
    block of such a claim that returns with an insert unanswered answers it the same way
    (`LeaseUnavailable`). With an insert unanswered the claim's keys are left to expire,
    and `retry_after_s` is the claim's TTL; after a cut statement it is the statement's
    bound. The write is read before the call is sent again. An op that answers a claim's
    expiry with an error of its own carries that error's fields instead.

    Any request answers it with `reason: "label_state_unavailable"` and a 5 s wait when its
    org's namespace label settings could not be read, or hold more rows than one read takes
    (docs/architecture/labels.md): nothing was decided, so resend the call.

    A content call answers it with `reason: "run_label_unavailable"`, a `cause` and a 5 s
    wait when the run's record of the namespaces the reply serves from cannot be stored
    (`RunLabelUnavailableError`): before the handler runs, for a bot that can write while
    the replicas cannot be read and for any caller whose request names a run that cannot
    be read; after it, for a read by a bot that can write and for a person's read whose
    run could not be marked either. Nothing the call found was sent, though a read
    refused after its handler may have left its audit row, so resend the call.

    A knowledge read that masks field class values, or refuses the values it cannot mask,
    and a page of a stored live result answer it with `reason: "field_classes_unavailable"`
    and a 5 s wait when the org's field class declarations could not be read or are more
    than one read takes, or a mirror's owner, the caller's grants or the values the items
    hold under a classed field could not be read (docs/architecture/sharing.md, Field
    classes): nothing was served, so resend the call. Values past one read's bound are
    served: the items' texts read `masked` whole. A write that is stored (a metadata
    update, a dataset approval, a draft decision, each corrections op but
    `knowledge.corrections.get`, a legal hold's `place`, `update` and `release`) never
    answers it: its answer's texts, for a hold each document title, read `masked` whole
    and `degraded` names `field_classes_unread`.

    A removal (a delete, a clear, a redaction, a source or namespace removal, an erasure)
    answers it with `reason: "governance_outbox_unavailable"` when its governance record
    could not be written first (`GovernanceOutboxUnavailable`): nothing was removed, and the
    refusal is `retryable`.

    A call whose rate limiter failed answers it with `reason: "rate_limiter_unavailable"`
    and a 5 s wait while `ratelimit_on_error` refuses such calls (its default): nothing ran.
    A call of a bot with a daily cost quota answers it with `reason: "bot_spend_unread"` and
    a 5 s wait when the bot's spend could not be read: nothing ran.
    `compliance.export` and its pack route answer it with `reason: "evidence_unavailable"`
    and a 5 s wait when no audit key is active, a section's estimate or first read failed
    (`section` names it), the export lease could not be read, or, on the route, the
    export's audit row could not be written, the lease was lost or the steps before the
    stream ran out of time: no pack was written; resend the call.

    A read that `audit_reads_required` covers answers it with `reason:
    "read_receipts_unavailable"` and a 5 s wait when its read receipts could not be
    committed before the reply (the receipt store, or a majority of the receipt table's
    replicas, did not confirm them, or not every live replica is known to be able to erase
    them yet): nothing was served, so resend the read.

    A content read under an audience that narrows it answers it with `reason:
    "audience_directory_unread"` and `retryable: true` when the namespace directory or the
    repositories' audience grants, which decide the repositories the audience reads, could
    not be read: nothing was served, so resend the read.

    `content.screen` answers it with `reason: "screen_unavailable"` and a 5 s wait when
    the outbound screen could not run: the org's terms could not be read, they are more
    than `outbound_screen_terms_max`, the screen outlasted `outbound_screen_timeout_ms`,
    or the classifier gave no clear verdict. Post nothing; resend, or ask an org admin.

    The router sends the code without raising this class; on an operator change it means
    the change may have been made.

    The public message deliberately excludes the driver URL and credentials;
    operators get the concrete connection error from health and server logs.
    """

    code = "BACKEND_UNAVAILABLE"
    status_code = 503
    failure_dependency = "store"  # a background pass holds on it, charging no item

    def __init__(
        self,
        message: str = "",
        *,
        operation: str = "",
        outcome_unknown: bool = False,
        retry_after_s: int | None = 1,
        reason: str = "",
        retryable: bool | None = None,
    ) -> None:
        # `retryable`: True for a refusal raised before the op ran, which a resend of an op
        # that is not idempotent may follow too; None leaves it to the code's class.
        # `retry_after_s` None: no resend can pass, so no retry hint is sent.
        super().__init__(
            message,
            operation=operation,
            outcome_unknown=outcome_unknown,
            **({"retry_after_s": retry_after_s} if retry_after_s is not None else {}),
            **({"reason": reason} if reason else {}),
            **({"retryable": retryable} if retryable is not None else {}),
        )


class RunLabelUnavailableError(BackendUnavailableError):
    """503 `BACKEND_UNAVAILABLE`, reason `run_label_unavailable`: a content call or a
    `run.begin` whose run's record cannot be stored durably, refused before its handler
    runs or, for a read, once it answered, so nothing it found was sent. A read refused
    after its handler may have left its audit row. A call that writes
    (`content_writes.WRITES`) is never refused after its handler; an audited read and one
    above the viewer role are reads. `cause` says why:
    `store_unavailable` (the waited insert failed, or the run the request names could not
    be read, which refuses a person's call too), `label_state` (the namespaces' label
    state could not be read), `served_unknown` (a served item's namespace could not be
    read), `fleet_unread` (which builds serve could not be read), `store` for a person's
    read whose marker could not be stored either, or `items` for anyone whose item reads
    could be neither recorded nor marked lost. Retryable after `retry_after_s`. An answer
    with too many items to record refuses a bot that can write with `ScopeTooLargeError`
    instead, since a resend answers alike."""

    def __init__(self, message: str, *, cause: str, retry_after_s: int = 5) -> None:
        super().__init__(message, retry_after_s=retry_after_s, reason="run_label_unavailable")
        self.extra["cause"] = cause


RUN_LABEL_UNAVAILABLE_TEXT = (
    "Loom could not record which namespaces this run read ({cause}), so this call was "
    "refused and nothing it found was sent. Retry; if it persists, `loom doctor` names "
    "the cause."
)


class DerivationPendingError(BackendUnavailableError):
    """503 `BACKEND_UNAVAILABLE`, reason `derivation_pending`: what the write's label is
    built from could not be read (the record of the run's reads, the label state of a
    namespace the write read, an item it names, a grant to everyone, a personal
    collection's owner or the writer's reach on a namespace), so the write's label is
    unknown and nothing was stored. Retryable after `retry_after_s`, but for a person's
    write, into a namespace that labels people's writes, from a run that lost reads, that
    continues one or that cites one (`run_incomplete`): that one passes only from a new run
    that neither continues nor cites such a run (the message says so), so it carries no
    retry hint and is classed `configuration`, which no SDK resends."""

    def __init__(self, message: str, *, run_incomplete: bool = False) -> None:
        if not run_incomplete:
            super().__init__(message, retry_after_s=5, reason="derivation_pending")
            return
        super().__init__(message, retry_after_s=None, reason="derivation_pending", retryable=False)
        self.extra["category"] = "configuration"
        # No resend passes, so the row's retry step does not apply.
        self.extra["next_step"] = (
            "Write from a new run that neither continues nor cites a run that lost reads."
        )


class GovernanceOutboxUnavailable(BackendUnavailableError):
    """503 `BACKEND_UNAVAILABLE` with `reason: "governance_outbox_unavailable"`: a removal's
    governance record could not be written before the removal, so nothing was removed.
    Resend the same call."""

    def __init__(self) -> None:
        super().__init__(
            "The change was not made: its governance record could not be written. "
            "Retry; nothing changed.",
            reason="governance_outbox_unavailable",
            retryable=True,
        )


class BackendTimeoutError(LoomServerError):
    """504 — a ClickHouse statement ran past its class deadline (reads 30 s,
    writes 60 s, DDL 300 s). The slot is released and the
    statement is not retried; `detail` names the class and the bound."""

    code = "BACKEND_TIMEOUT"
    status_code = 504
    failure_dependency = "store"  # a background pass holds on it, charging no item

    def __init__(
        self, message: str = "", *, statement_class: str = "", timeout_s: float = 0.0
    ) -> None:
        super().__init__(message, statement_class=statement_class, timeout_s=timeout_s)


class RequestDeadlineError(LoomServerError):
    """504 — a write the request was about to start was refused: the request ran past its
    write deadline, 600 s after the check that admitted it. The writes it started before
    then stand; a retry is admitted with a deadline of its own."""

    code = "REQUEST_DEADLINE"
    status_code = 504


# A read the server could not make now (down, past its deadline, out of connections):
# answered 503/504 so a caller retries, never a refusal or an empty answer.
BACKEND_NOT_NOW = (BackendUnavailableError, BackendTimeoutError, OverloadedError)

# The org registry's refusals (docs/architecture/cells.md, "The org registry"): the
# caller's, never retried. A path that turns them into its own answer names this tuple, so
# a refusal added here reaches every such path.
ORG_REFUSED = (OrgSuspendedError, OrgNotFoundError)


class EmbedTimeoutError(LoomServerError):
    """503 — the query embedding did not answer within
    `memory_search_embed_bound_s` on any attempt. The search wrote nothing;
    an SDK caller has already retried it."""

    code = "EMBED_TIMEOUT"
    status_code = 503
    failure_dependency = "embedder"  # a background pass holds on it, charging no item


class ProviderUnavailableError(LoomServerError):
    """503 — a model or embedding provider did not answer after the client's own retries.
    No connection, a timeout, or a status the client retries (`RETRYABLE_STATUS`) on its
    last try, once the call's retry budget (`LOOM_LLM_RETRY_TOTAL_S`,
    `LOOM_EMBEDDING_RETRY_TOTAL_S`) leaves no time for another. The op that
    needed the answer stops there: `memory.set` and `memory.bulk_set` embed before they
    write, so they have stored nothing (a new memory that answers before its embed raises
    none: the embedding worker embeds it), and `memory.ask` has no answer without its
    synthesis. `provider` and `model` name the call; the message names the last failure's
    status and any error code the body adds to it, never the provider's answer body. A
    request the provider refused (another 4xx) keeps its own error, and a leg that can do
    without the call drops and is named in `degraded` instead."""

    code = "PROVIDER_UNAVAILABLE"
    status_code = 503
    failure_dependency = "embedder"  # a background pass holds on it, charging no item


class ProviderRefusedError(LoomServerError):
    """503 — a model or embedding provider refused the call as configured: 401 or 403 for
    the deployment's credentials, 404 for a model it does not serve. Also the answer when
    the served embedder's provider needs a key the server does not have
    (`EmbedderKeyMissing`), the `local` embedder lacks its `fastembed` package
    (`EmbedderExtraMissing`), or a job's own model is of a provider without its key
    (`LLMKeyMissing`), and nothing was sent. Every later call fails the same way
    until an operator fixes the key, the package or the model name, so a resend changes
    nothing. `provider` and `model` name the call, `provider_status` is what the provider
    answered and `provider_code` the error code its body gave, each left out when there is
    none; the message never carries the provider's own text, which can quote part of the
    key."""

    code = "PROVIDER_REFUSED"
    status_code = 503


class RetryBudgetExhaustedError(ProviderUnavailableError):
    """503 — this server's retries to a model or embedding provider are past their share
    of its first attempts, so no retry was sent. The share is
    `LOOM_UPSTREAM_RETRY_BUDGET_RATIO` of the first attempts over the last 60 s, and never
    fewer than 3 retries a minute; the call ends with its last failure as the cause. The
    provider is failing many calls at once: back off for `retry_after_s` before resending.
    `provider` and `model` name the call; the message names the last failure's status and
    any error code the body adds to it, as PROVIDER_UNAVAILABLE's does."""

    code = "RETRY_BUDGET_EXHAUSTED"
    status_code = 503

    def __init__(
        self, provider: str, *, retry_after_s: int, model: str = "", failure: str = ""
    ) -> None:
        # The retry loop knows only the provider; `unavailable_after_retries`, around every
        # provider call, raises the error again with the model and the last failure.
        retries = (
            f"the {provider} model {model} failed ({failure}); retries to it"
            if model
            else f"retries to {provider}"
        )
        super().__init__(
            f"{retries} are past this server's share of first attempts "
            f"(upstream_retry_budget_ratio); no retry was sent; try again in {retry_after_s} s",
            provider=provider,
            model=model,
            retry_after_s=retry_after_s,
        )


class CodedWidthMismatchError(LoomServerError):
    """503 — a vector in the write is not the width its `Quantized` column was
    created at, so ClickHouse would refuse the insert. `memory.set`, `bulk_set`,
    `update` / `update_by_id` and the `knowledge.*` writes are refused before any
    of their rows lands, every other write at the insert that carries the vector;
    `/v1/health` reports `coded_width_mismatch`."""

    code = "CODED_WIDTH_MISMATCH"
    status_code = 503

    def __init__(
        self, message: str = "", *, column: str = "", stored: int = 0, written: int = 0
    ) -> None:
        super().__init__(message, column=column, stored=stored, written=written)


class SchemaPendingError(LoomServerError):
    """503 — the statement names a table that a migration this build carries
    but the service has not applied would create. Refused
    before it reaches ClickHouse, so a leg that treats a failed read as
    additive continues and the ledger row says which table it went without;
    a statement with no such fallback fails the request with the table and
    the migration named."""

    code = "SCHEMA_PENDING"
    status_code = 503

    def __init__(self, message: str = "", *, table: str = "", migration: str = "") -> None:
        super().__init__(message, table=table, migration=migration)


def caller_text(e: BaseException) -> str:
    """An error as a caller-facing field shows it: a Loom error's code and message,
    which are written for callers; any other error's kind only, since its text can
    carry a statement, a server address or a remote response. The caller logs the
    text."""
    if isinstance(e, LoomServerError):
        return f"{e.code}: {e.message}" if e.message else e.code
    return type(e).__name__


def error_code(e: BaseException) -> str:
    """An error's code as a coverage leg names it: a Loom error's own, else
    `INTERNAL_ERROR`, whose text stays in the server log."""
    return e.code if isinstance(e, LoomServerError) else "INTERNAL_ERROR"


def error_kind(e: BaseException) -> str:
    """An error as a surface without a token shows it: a Loom error's code, any other
    error's class. Even a Loom error's message can name a host (a gateway refusal
    names the one it refused)."""
    return e.code if isinstance(e, LoomServerError) else type(e).__name__


# When each (place, kind) was last logged by `shown_unauthenticated`.
_logged_at: dict[tuple[str, str], float] = {}


def shown_unauthenticated(log: logging.Logger, place: str, e: BaseException) -> str:
    """`error_kind(e)` for a surface any caller can poll without a token, with the
    text logged at most once a minute per place and kind, however often it is polled."""
    kind = error_kind(e)
    now = time.monotonic()
    if now - _logged_at.get((place, kind), float("-inf")) >= 60.0:
        _logged_at[(place, kind)] = now
        log.warning("%s failed: %s: %s", place, type(e).__name__, e)
    return kind


# The wire codes of the `LoomServerError` classes, as `caller_text` leads with them.
_LOOM_CODES: set[str] = set()


def _is_loom_code(word: str) -> bool:
    """`word` is the code of a `LoomServerError` class loaded (`BACKEND_UNAVAILABLE`).
    A known code is a set lookup; an upper-case word not in the set walks the classes
    again, since a module imported later can add one (`ERROR` from a driver walks
    each time, and is not one)."""
    if word in _LOOM_CODES or not word.isupper():
        return word in _LOOM_CODES
    todo: list[type[LoomServerError]] = [LoomServerError]
    while todo:
        cls = todo.pop()
        _LOOM_CODES.add(cls.code)
        todo.extend(cls.__subclasses__())
    return word in _LOOM_CODES


def stored_caller_text(text: str) -> str:
    """An error a row stored, cut to `caller_text`'s shape: `<CODE>: <message>` is kept
    whole when `<CODE>` is a Loom error's (a driver's `ERROR: ...` is not),
    `<Kind>: <text>` (what a build before `caller_text` stored) keeps the kind, and
    text in neither shape reads as `""`. For a field read back from a table that
    an older build may have written. A bare identifier is kept whatever its case
    (`ConnectTimeout`, `gaierror`): one word carries no statement or address. Before
    `: <text>`, a kind is a class name that ends in `Error` or `Exception`, so a
    driver's own lead word (`Code: 241. ...`) is not one."""
    kind, sep, rest = text.partition(": ")
    if rest and _is_loom_code(kind):
        return text
    if not kind.isidentifier():
        return ""
    if not sep:
        return kind
    if kind[0].isupper() and kind.endswith(("Error", "Exception")):
        return kind
    return ""


class AnalysisUnavailableError(LoomServerError):
    """`insights.query` cannot run on this replica: the probe each process
    runs on an interval found, or a statement's login met, the analyst
    ClickHouse user missing, wider than the allowlist, or refusing this
    replica's key or password. Only an operator's fix ends
    it, so it is not retried: `loom doctor` names the cause and the fix. A
    replica whose probe has no answer from ClickHouse, or a ClickHouse short
    of memory, answers OVERLOADED instead. A call with `doc_sets` answers it
    too where the analyst user reads neither form a document set takes
    (health finding `analysis_doc_sets_unavailable`)."""

    code = "ANALYSIS_UNAVAILABLE"
    status_code = 503


class AssistantUnavailableError(LoomServerError):
    """The native assistant cannot answer: it is disabled, lacks a provider, model, price or
    credentials, has a zero answer ceiling, or uses a route Loom refuses while the inference
    gateway is required. Those routes are Bedrock, Vertex, and a local model at a host
    LOOM_INFERENCE_GATEWAY_HOSTS does not list. It also refuses a default
    `assistant_reasoning_effort` on a provider that takes none (`effort_unsupported`). With
    auth off the assistant also refuses while the revocation list or signing keyring its
    answer tokens are checked against is not fresh, retryable since each clears once the
    process next reads its own table, loom.revoked_tokens or loom.signing_keys, from
    ClickHouse or, under the Postgres authority, from Postgres.
    `detail.reason` names the refusal; `/v1/health` reports a configured assistant that
    cannot answer."""

    code = "ASSISTANT_UNAVAILABLE"
    status_code = 503


class AssistantSelfCallError(LoomServerError):
    """An assistant answer's own token, or a token delegated from one, asked the
    assistant: the assistant never calls itself (docs/architecture/assistant.md)."""

    code = "ASSISTANT_SELF_CALL"
    status_code = 403


# Why an assistant answer ended unfinished, as `AssistantUpstreamError.reason` names it.
UpstreamReason = Literal[
    # An answer bound ran out: the question needs more than one answer may read or write.
    "step_budget",
    "tool_budget",
    "cost_ceiling",
    "token_budget",
    "context_bound",
    "output_bound",
    "output_token_cap",
    "result_bound",
    # The answer ran past its total deadline.
    "deadline",
    # The answer's sources or names could not be checked.
    "unverified_citation",
    "unknown_name",
    # A tool call or the model failed.
    "tool_failed",
    "model_failed",
    # The model asked for a call outside the answer's plan, and nothing was sent for it.
    "tool_outside_plan",
    # A tool call named a namespace outside what the answer may read with that tool.
    "namespace_not_in_set",
    # The model provider refused the request itself: only a configuration change ends it.
    "provider_refused",
]
# The bounds an answer ran out of: the same question asked again meets them again.
ANSWER_BOUNDS: Final[tuple[UpstreamReason, ...]] = (
    "step_budget",
    "tool_budget",
    "cost_ceiling",
    "token_budget",
    "context_bound",
    "output_bound",
    "output_token_cap",
    "result_bound",
)


class AssistantUpstreamError(LoomServerError):
    """The native assistant could not complete its answer, with `detail.reason`: an
    answer bound ran out (`step_budget`, `tool_budget`, `cost_ceiling`, `token_budget`,
    `context_bound`, `output_bound`, `output_token_cap`, `result_bound`), the answer ran
    past its deadline (`deadline`), its sources or names could not be checked
    (`unverified_citation`, `unknown_name`), a tool call or the model failed
    (`tool_failed`, `model_failed`), the model asked for a call outside the answer's plan,
    which nothing was sent for (`tool_outside_plan`), a tool call named a namespace outside
    what the answer reads with that tool (`namespace_not_in_set`), or the model provider
    refused the request itself (`provider_refused`). `retryable` follows the reason: false
    for a bound and for a provider's refusal (category `configuration`), true otherwise,
    with `retry_after_s` 5.
    Each answer spends model budget, so clients ask again explicitly rather than retrying
    it."""

    code = "ASSISTANT_UPSTREAM_FAILED"
    status_code = 503

    def __init__(self, message: str = "", *, reason: UpstreamReason) -> None:
        if reason == "provider_refused":
            super().__init__(message, reason=reason, category="configuration", retryable=False)
        elif reason in ANSWER_BOUNDS:
            super().__init__(message, reason=reason)  # no wait ends a bound
        else:
            super().__init__(message, reason=reason, retry_after_s=5)


class AnswerAlreadyStartedError(LoomServerError):
    """An answer with this request's turn key is running (`detail.reason` `running`) or
    completed within the turn-key window (`completed`), on any replica; `detail.run_id`
    names that answer ('' when the server cannot tell). Nothing ran and nothing was spent:
    use that answer rather than asking again (docs/architecture/assistant.md, "Turn
    keys")."""

    code = "ANSWER_ALREADY_STARTED"
    status_code = 409

    def __init__(self, *, reason: Literal["running", "completed"], run_id: str) -> None:
        message = (
            "an answer with this turn key is running"
            if reason == "running"
            else "an answer with this turn key completed"
        )
        super().__init__(message, reason=reason, run_id=run_id)


# How a caller acts on an error without knowing its code: `category` says whose move it
# is, `retryable` whether resending the same request unchanged can succeed later (after
# `retry_after_s` when the error names one). The status decides unless the code is listed;
# an error that knows better (a refusal whose check could not run) sets its own.
ErrorCategory = Literal["input", "auth", "capacity", "dependency", "configuration", "internal"]

# Codes that mean a call ran out of time, whatever their category.
TIMEOUT_CODES = frozenset({"BACKEND_TIMEOUT", "EMBED_TIMEOUT"})

CLASS_BY_CODE: dict[str, tuple[ErrorCategory, bool]] = {
    # Busy or not ready, not down: the same request succeeds once that passes. On an op
    # that is not idempotent a handler's answer may follow a write (OVERLOADED too: each
    # statement waits for a pool slot), so there it is not retryable (`handler_failure_detail`).
    "OVERLOADED": ("capacity", True),
    "GRANT_BUSY": ("capacity", True),
    "ERASURE_RUNNING": ("capacity", True),
    "IDEMPOTENT_IN_PROGRESS": ("capacity", True),
    "MODEL_CALL_DEFERRED": ("capacity", True),
    "MODEL_CHANGE_IN_PROGRESS": ("capacity", True),
    "CONFIG_DRIFT": ("capacity", True),
    "IDEMPOTENT_TAKEN_OVER": ("capacity", True),
    "ADMISSION_CONTENDED": ("capacity", True),
    "PROJECTION_BEHIND": ("capacity", True),
    "MIRROR_BEHIND": ("capacity", True),
    "DIRECTORY_RECONCILING": ("capacity", True),
    # Passing results for the held text end it; resending the same write alone does not.
    "CHECKS_REQUIRED": ("input", False),
    # Committed already, and its message says not to make the write again.
    "PUBLICATION_PENDING": ("dependency", False),
    # The decision is recorded; the same call again restates it and writes the edges.
    "DEPENDS_ON_NOT_LINKED": ("dependency", True),
    # Only an operator's fix ends these; resending changes nothing.
    "SESSION_PROTECTION_REQUIRED": ("configuration", False),
    "SCHEMA_PENDING": ("configuration", False),
    "TENANCY_REFUSED": ("configuration", False),
    "OVERRIDE_NOT_STORED": ("configuration", False),
    "CODED_WIDTH_MISMATCH": ("configuration", False),
    "PROVIDER_REFUSED": ("configuration", False),
    "ANALYSIS_UNAVAILABLE": ("configuration", False),
    "ORG_REGISTRY_UNAVAILABLE": ("configuration", False),
    "CELL_FULL": ("configuration", False),
    # The org holds its limit: a delete or a raised limit ends it, not a resend.
    "QUOTA_EXCEEDED": ("capacity", False),
    "REPO_QUOTA": ("capacity", False),
    # The run holds its limit of checks: a resend with new ids never fits.
    "RUN_CHECKS_LIMIT": ("capacity", False),
    # The run holds its limit of open questions: an answer or a dismissal ends it.
    "QUESTION_LIMIT": ("capacity", False),
    # The namespace's queue empties at a person's pace, so a resend is refused again.
    "CHANGE_REQUEST_LIMIT": ("capacity", False),
    # The source's import job may run for hours, so a resend does not help; the job's end
    # or a cancel does.
    "IMPORT_IN_PROGRESS": ("capacity", False),
    "ASSISTANT_UNAVAILABLE": ("configuration", False),
    "ASSISTANT_UPSTREAM_FAILED": ("dependency", True),
    # The same key answers the same way until its window ends: use the run id.
    "ANSWER_ALREADY_STARTED": ("input", False),
    "GATEWAY_REQUIRED": ("configuration", False),
    "MODEL_ENDPOINT_INSECURE": ("configuration", False),
    "EGRESS_REFUSED": ("configuration", False),
    "INTEGRATION_NOT_CONFIGURED": ("configuration", False),
    "MODEL_CALLS_DISABLED": ("configuration", False),
    "LLM_DISABLED": ("configuration", False),
    "NO_SIGNING_KEY": ("configuration", False),
    # Nothing that must be sealed is stored until an operator sets a sealing root.
    "NO_ROOT_SECRET": ("configuration", False),
    # The router's lookup before any cell is registered: a settled answer, not an outage.
    "NO_CELL": ("configuration", False),
    # The router's operator API with no LOOM_ROUTER_OPERATOR_SHA256: nothing was done.
    "NO_OPERATOR_CREDENTIAL": ("configuration", False),
    # The router's operator API names a cell the directory does not hold: a settled answer.
    "NO_SUCH_CELL": ("input", False),
    # A cell's administration read before `loom cell automation` registered its bots.
    "ADMINISTRATION_UNPROVISIONED": ("configuration", False),
    # The router's administration census or point read names a cell that is not serving and
    # enforced: a first cell mid-attach, or a later cell, which `loom cell remove` takes out.
    "CELL_NOT_READY": ("configuration", False),
    # The router's placement of a new org name past cell.ORG_MAX_BYTES: no resend places it.
    "ORG_TOO_LONG": ("input", False),
    # A registration's probe: the listener is past its rate, unreachable, or unable to
    # read a store; or the first cell's upstream (its main port) cannot be reached yet.
    "PROBE_BUSY": ("capacity", True),
    "PROBE_UNREACHABLE": ("dependency", True),
    # The provider fails many calls at once: the same request may succeed after the wait.
    "RETRY_BUDGET_EXHAUSTED": ("dependency", True),
    # Listed, not left to the status: the MCP screen's refusals carry none.
    "RATE_LIMITED": ("capacity", True),
    "AUTH_INVALID": ("auth", False),
    "AUTH_INSUFFICIENT": ("auth", False),
    "ASSISTANT_SELF_CALL": ("auth", False),
    "POLICY_FORBIDDEN": ("auth", False),
    "NAMESPACE_NOT_ACCESSIBLE": ("auth", False),
    "ORG_MISMATCH": ("auth", False),
}


# The refusals that can say their check could not run (a grant or a policy trace that could
# not be read); the errors reference lists them.
UnverifiedCode = Literal["AUTH_INSUFFICIENT", "POLICY_FORBIDDEN", "NAMESPACE_NOT_ACCESSIBLE"]
UNVERIFIED_CODES = frozenset(get_args(UnverifiedCode))


def unverified_class(code: UnverifiedCode, unverified: bool) -> dict[str, Any]:
    """The class of a `code` refusal whose check could not run: the caller may be allowed,
    so the same request can succeed once the store answers. Empty when the check ran.
    `code` is checked by its type only: mypy keeps each call site's code in
    `UNVERIFIED_CODES`, which the errors reference lists."""
    return {"category": "dependency", "retryable": True} if unverified else {}


def error_class(code: str, status: int) -> tuple[ErrorCategory, bool]:
    """`(category, retryable)` for an error `code` answered with HTTP `status`
    (0 for an MCP refusal that has none)."""
    if code in CLASS_BY_CODE:
        return CLASS_BY_CODE[code]
    if status in (401, 403):
        return "auth", False
    if status in (408, 429):
        return "capacity", True
    if status in (502, 503, 504):
        return "dependency", True
    if status >= 500:
        return "internal", False
    return "input", False


def coded_statuses() -> dict[str, int]:
    """Every `LoomServerError` code and its HTTP status, for a failure recorded by its
    code alone. Walked on each call, not cached: a subclass imported later must not read
    as a code no class declares."""
    out: dict[str, int] = {}
    stack: list[type[LoomServerError]] = [LoomServerError]
    while stack:
        cls = stack.pop()
        out[cls.code] = int(cls.status_code)
        stack.extend(cls.__subclasses__())
    return out


def classified(detail: dict[str, Any], status: int) -> dict[str, Any]:
    """`detail` with the `category` and `retryable` every coded error body carries,
    unless the error set them itself, and the `next_step` of its reason's row
    (`server.core.refusals`) when it sets none."""
    category, retryable = error_class(str(detail.get("code") or ""), status)
    out = {
        **detail,
        "category": detail.get("category", category),
        "retryable": detail.get("retryable", retryable),
    }
    if "next_step" not in out and (step := next_step_for(out)) is not None:
        out["next_step"] = step
    return out


def default_code(status: int) -> str:
    """The code a 4xx raised with no code of its own is answered under on MCP."""
    return {
        400: "BAD_REQUEST",
        403: "AUTH_INSUFFICIENT",
        404: "RESOURCE_NOT_FOUND",
        409: "CONFLICT",
        422: "VALIDATION_FAILED",
        423: "LOCKED",
        429: "RATE_LIMITED",
    }.get(status, f"HTTP_{status}")


# A 401 means the credential itself failed: the client must re-authenticate, so MCP
# answers it as a transport error, never a refusal.
NOT_REFUSALS = frozenset({401})


def status_and_detail(e: BaseException) -> tuple[int, Any, dict[str, str]] | None:
    """The status, detail and headers of a LoomServerError or an HTTPException; None for
    any other error."""
    if isinstance(e, LoomServerError):
        return int(e.status_code), e.to_detail(), {}
    status = getattr(e, "status_code", None)
    if isinstance(status, int) and hasattr(e, "detail"):  # fastapi/starlette HTTPException
        return status, getattr(e, "detail", None), dict(getattr(e, "headers", None) or {})
    return None


def wire_code(error: BaseException | str | None, row_code: str) -> str:
    """The code MCP answers `error` under, which the request metrics carry for it on both
    transports: the detail's own code, else the default code of a 4xx refusal, else
    INTERNAL_ERROR. A 401 is never a refusal, so without a code it is INTERNAL_ERROR.
    `row_code` for an error with no status."""
    if not isinstance(error, BaseException) or (got := status_and_detail(error)) is None:
        return row_code
    status, detail, _ = got
    if isinstance(detail, dict) and detail.get("code"):
        return str(detail["code"])
    if 400 <= status < 500 and status not in NOT_REFUSALS:
        return default_code(status)
    return "INTERNAL_ERROR"


def handler_failure_detail(detail: Any, status: int, idempotent: bool) -> Any:
    """A handler's 5xx on an op that is not idempotent may follow a write the call
    made, so resending it unchanged is not safe: `retryable` false. A 4xx, an idempotent
    op, a detail with no code (which carries no class at all) and an error that names
    `retryable` itself (a refusal raised before any write) are left as they are."""
    if idempotent or status < 500 or not isinstance(detail, dict) or not detail.get("code"):
        return detail
    return {**detail, "retryable": detail.get("retryable", False)}


# Each code's entry in the error catalogue; an HTTP error names it in a `Link` header.
ERROR_CATALOGUE_URL = "https://github.com/ClickHouse/loom/blob/main/docs/reference/errors.md"


def error_help_link(code: str) -> str:
    """The RFC 8288 `Link` value pointing a client at `code`'s catalogue entry."""
    return f'<{ERROR_CATALOGUE_URL}#{code.lower()}>; rel="help"'


def _with_help_link(headers: dict[str, str] | None, detail: object) -> dict[str, str] | None:
    code = detail.get("code") if isinstance(detail, dict) else None
    if not isinstance(code, str) or not code:
        return headers
    return {**(headers or {}), "Link": error_help_link(code)}


def loads_keeping_non_finite(text: str) -> Any:
    """JSON text parsed with any non-finite number (`Infinity`, `NaN`) kept as a
    string, so the result serialises again: a constraint of a 422's error may hold one."""
    return json.loads(text, parse_constant=str)


def items_keeping_non_finite(text: str) -> Iterator[Any]:
    """The items of a JSON array written without whitespace between them, decoded one
    at a time as `loads_keeping_non_finite` decodes them: a reader that stops early
    decodes none of the rest."""
    decode = json.JSONDecoder(parse_constant=str).raw_decode
    at = 1
    while text[at] != "]":
        item, at = decode(text, at)
        yield item
        if text[at] == ",":
            at += 1


ERRORS_LISTED = 20  # not a setting: a wire bound of a validation refusal
ERROR_TEXT_CHARS = 500  # not a setting: a wire bound of a validation refusal
LOC_SEGMENTS = 16  # not a setting: a wire bound of a validation refusal
# The bytes the `loc`s of the errors after the first take with the first's, as JSON with
# ASCII escapes: seven keys at the bound of a listed name fit, each under a parent.
LOC_BYTES = 16_384  # not a setting: a wire bound of a validation refusal
_CUT = "…"


def cut_text(text: str, chars: int) -> str:
    """`text` when it is at most `chars` characters, else its first `chars - 1` and `…`."""
    return text if len(text) <= chars else text[: chars - 1] + _CUT


def _loc_bytes(loc: list[Any]) -> int:
    return len(json.dumps(loc))


def _listed_error(error: dict[str, Any]) -> dict[str, Any]:
    listed: dict[str, Any] = {}
    if "type" in error:
        listed["type"] = error["type"]
    note = ""
    if "loc" in error:
        loc, hidden = shown_loc(error["loc"])
        note = KEY_NOT_SHOWN if hidden else ""
        listed["loc"] = loc if len(loc) <= LOC_SEGMENTS else [*loc[: LOC_SEGMENTS - 1], _CUT]
    if "msg" in error:
        msg = str(error["msg"])
        if error.get("type") == "value_error":
            # A validator's own sentence, without the prefix pydantic puts before it.
            msg = msg.removeprefix("Value error, ")
        listed["msg"] = cut_text(msg, ERROR_TEXT_CHARS - len(note)) + note
    ctx = {
        name: cut_text(value, ERROR_TEXT_CHARS) if isinstance(value, str) else value
        for name, value in (error.get("ctx") or {}).items()
        if not isinstance(value, list | dict)
    }
    if ctx:
        listed["ctx"] = ctx
    return listed


def listed_errors(errors: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The errors a validation refusal lists: the first `ERRORS_LISTED` of `errors`,
    each with its `type`, its `loc` (at most `LOC_SEGMENTS` segments), its `msg` (a
    validator's sentence as raised) and the scalar values of its `ctx` (each text at most
    `ERROR_TEXT_CHARS` characters). A cut is marked `…`. A key the caller chose is never
    cut: a `loc` ends at the parent of a key no answer can repeat, and its `msg` ends with
    `KEY_NOT_SHOWN` (`shown_loc`). An error after the first is listed only while the
    `loc`s listed stay within `LOC_BYTES` together: the list ends before the first that
    would pass it, and the refusal counts the rest as left out (`errors_more`). No error
    has `input`, and a `msg` or `ctx` text that quotes a value of the call is cut like any
    other."""
    listed: list[dict[str, Any]] = []
    loc_bytes = 0
    for error in itertools.islice(errors, ERRORS_LISTED):
        one = _listed_error(error)
        loc_bytes += _loc_bytes(one["loc"]) if "loc" in one else 0
        if listed and loc_bytes > LOC_BYTES:
            break
        listed.append(one)
    return listed


def register_exception_handler(app: FastAPI) -> None:
    """Turn any LoomServerError into `{"detail": {"code", "message", ...}}`, give every
    coded HTTP error its `category` and `retryable` fields and a
    `Link: <catalogue#code>; rel="help"` header, and keep a request body's 422 JSON-safe."""
    from fastapi import Request
    from fastapi.encoders import jsonable_encoder
    from fastapi.exception_handlers import http_exception_handler
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse, Response
    from starlette.exceptions import HTTPException as StarletteHTTPException

    from server.core.request_work import flag_response, mirror_marked

    @app.exception_handler(LoomServerError)
    async def _handle_loom_error(_: Request, exc: LoomServerError) -> JSONResponse:
        detail = classified(exc.to_detail(), exc.status_code)
        return JSONResponse(
            status_code=exc.status_code,
            content=flag_response({"detail": detail}),
            headers=_with_help_link(exc.headers(), detail),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_error(request: Request, exc: StarletteHTTPException) -> Response:
        headers = _with_help_link(getattr(exc, "headers", None), exc.detail)
        detail = exc.detail
        if isinstance(detail, dict) and detail.get("code"):
            detail = classified(detail, exc.status_code)
        if mirror_marked() and exc.status_code not in (204, 304):
            return JSONResponse(
                status_code=exc.status_code,
                content=flag_response({"detail": detail}),
                headers=headers,
            )
        # Never write onto exc: a module-level HTTPException is raised on every request.
        answer = StarletteHTTPException(exc.status_code, detail=detail, headers=headers)
        return await http_exception_handler(request, answer)

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's own 422 with the errors a refusal lists (`listed_errors`). An error's
        # `input` is dropped before the encode, so no value of the body is serialised.
        first = [
            {name: value for name, value in error.items() if name not in ("input", "url")}
            for error in itertools.islice(exc.errors(), ERRORS_LISTED)
        ]
        errors = listed_errors(loads_keeping_non_finite(json.dumps(jsonable_encoder(first))))
        return JSONResponse(status_code=422, content=flag_response({"detail": errors}))
