"""The request fields a client checks the server applied.

A server a release behind serves a call whose field it does not know: it answers 200
without it and names a top-level field in `ignored_args`, and drops a field of each bulk
entry without naming it. This table names, per op, the fields a client checks and, per
field, the answer field only a server that applied it sends with a value ('':
`ignored_args` alone tells). The SDK generators copy the table into each generated SDK
(`loom.ops.APPLIED_FIELDS`, each TypeScript `OpSpec.appliedFields`, and the Ruby, Rust
and Go op tables), and each SDK raises its not-applied error when an answer shows a sent
field was not applied (Python and TypeScript raise `OlderReplicaError` for
`expected_revision`). A field of each item of a list is written `entries[].<name>` and
must name a proof. A row of an op that echoes the audience it read for names
`"audience": "audience"`: an SDK then counts an `X-Loom-Audience` request header as an
audience sent, and an answer without the echo as not applied. The generators' table
(`scripts/codegen/common.py` `applied_fields()`) adds `reply_offset` to every op whose input
takes `ReplyResume`, since a server a release behind serves a continuation from the start,
and to every op with a contract each field `contract_fields` returns that its row here
lacks and `UNCHECKED_CONTRACT_FIELDS` does not name, with no proof: an SDK checks every
other field of a pinned op, whether or not its row here names it."""

# The fields a labelled write declares its derivation with, and the answer field a server
# that applies them sends.
_LABEL_FIELDS: dict[str, str] = {
    "derived_from": "label_checked",
    "derived_from_complete": "label_checked",
    "derived_from_run": "label_checked",
    "labels": "label_checked",
}

# The same, for a write that cites no item (`derived_from`).
_RUN_LABEL_FIELDS: dict[str, str] = {
    name: proof for name, proof in _LABEL_FIELDS.items() if name != "derived_from"
}

# The fields each entry of a bulk write declares its derivation with: a server that labels
# each entry answers `labels_applied`, on a dry run too, whichever of them an entry sent.
_ENTRY_LABEL_FIELDS: dict[str, str] = {
    f"entries[].{name}": "labels_applied" for name in _LABEL_FIELDS
}

APPLIED_FIELDS: dict[str, dict[str, str]] = {
    # A server a release behind answers over the home namespace alone, names `namespaces`
    # and `live` in `ignored_args`, and answers neither `namespaces_read` nor `live`.
    "assistant.ask": {"live": "live", "namespaces": "namespaces_read"},
    # A server a release behind answers every row of the namespace, unfiltered, as though
    # each were about the document or the term, and with `mirror_purges` the namespace's
    # rows alone, as though its mirrors held no purge; it names the fields in
    # `ignored_args`.
    "audit.list": {
        "document": "",
        "document_day": "",
        "document_source": "",
        "mirror_purges": "",
        "term_kind": "",
        "term_name": "",
    },
    # A server a release behind refuses a `page` call, which names no symbol, path, issue,
    # fix or text, as it refuses any such bisect: it runs none.
    "code.bisect_candidates": {"page": ""},
    # A server a release behind builds a task briefing's `page` by searching again, and
    # names `page` in `ignored_args`: the answer is the first page of another briefing.
    "code.context_pack": {"page": ""},
    # A read that asked for the reading order: an older server answers the stored order,
    # and names `order` in `ignored_args`.
    "code.review_brief": {"order": ""},
    # The switches of automatic anchors, which `ignored_args` alone tells. A server that
    # stores the document set's card answers it in `card`.
    "code.repo.set_documents": {
        "auto_anchor_exclude": "",
        "auto_anchors": "",
        "body_marks": "",
        "description": "card",
        "item_descriptions": "card",
        "tags": "card",
    },
    # A server a release behind stores offers alone and answers without `read_back`.
    "code.repo.set_pr_decisions": {"read_back": "read_back"},
    # A server a release behind names the attribution opt-out lists, `dry_run`,
    # `facet_person_grouping`, the label settings and a default answer set in `ignored_args`
    # and writes the call's other settings. `ignored_args` alone tells for the lists, the
    # default answer set and every label setting but `label_person_writes`, which a current
    # server echoes: a current server answers no `attribution_preview` for empty lists,
    # which change nothing, no `label_settings` for a change back to the defaults, and
    # nothing that proves a default answer set. A call that sends only
    # `facet_person_grouping`, a default answer set or label settings sends no setting that
    # server knows, so it refuses it with a 422 (`supply at least one collection setting`)
    # and stores nothing. A server that does not keep decision categories treats
    # `decision_categories` alike: it names the field in `ignored_args` beside another
    # setting it writes, and refuses a call that sends only the list with that 422.
    "collection.settings_set": {
        "assistant_default_namespaces": "",
        "attribution_opt_out_add": "",
        "attribution_opt_out_remove": "",
        "decision_categories": "",
        "declassify_review": "",
        "declassify_role": "",
        "default_label": "",
        "dry_run": "",
        "facet_person_grouping": "",
        "label_person_writes": "label_person_writes",
        "working_for": "",
    },
    # A server a release behind runs a fresh search for a `page` and names it in
    # `ignored_args`: the answer is the first page again.
    "conversation.search": {"page": ""},
    # A server a release behind answers the ledger sums without the measures, and names
    # `measures` in `ignored_args`.
    "cost.summary": {"measures": ""},
    # A server a release behind searches `namespace` alone, and names `namespaces` in
    # `ignored_args`. For a `page` it searches again and names `page` there: the answer is
    # the first precedents again.
    "decision.precedents": {"namespaces": "", "page": ""},
    # A server a release behind writes the decision without its depends_on edges, and
    # supersedes none of the decisions `supersedes` names. It stores no owner or due date
    # and checks no evidence; a server that applies them answers the stored fields in
    # `people`.
    "decision.record": {
        "depends_on": "",
        "due": "people",
        "evidence": "",
        "owner": "people",
        "supersedes": "",
    },
    # A server a release behind signs a link for the person alone, which binds no token to
    # an audience, and answers no `audiences`.
    "delegation.consent_link": {"audiences": "audiences"},
    # A server a release behind answers every erasure the caller may see, as though each
    # were the person's, and names `person_email` in `ignored_args`.
    "erasure.list": {"person_email": ""},
    # A server a release behind answers every row, every neighbour or every node, of any
    # entity type, and names the type filters in `ignored_args`.
    "facts.list": {"object_type": "", "subject_type": ""},
    "facts.related": {"neighbor_type": ""},
    # A server a release behind answers a closure with a plain walk of the relation, both
    # directions, trimmed per parent, with no chains, and names `closure` in
    # `ignored_args`; it walks nodes of every entity type and names `node_types` there.
    "facts.traverse": {"closure": "", "node_types": ""},
    # A server a release behind writes the grant without the field classes and names
    # `field_classes` in `ignored_args`, so a caller never believes a grant lists classes
    # an older replica dropped.
    "grants.create": {"field_classes": ""},
    # A server a release behind refuses `dry_run` (`arg_check.DRY_RUN_KEYS`) and revokes
    # nothing. Only a server without that guard would revoke the grant; its answer then
    # carries no `dry_run`, which the SDKs report as not applied.
    "grants.revoke": {"dry_run": "dry_run"},
    # A server a release behind runs the statement without the document sets, so a
    # statement that reads one fails, and names `doc_sets` in `ignored_args`; a current
    # one answers `doc_sets`.
    "insights.query": {"doc_sets": "doc_sets"},
    # A namespace's rules, the protected prefixes among them; a server that stores them
    # answers them in `document_rules`. A server that does not keep the `link_suggestions`
    # switch names it in `ignored_args`; nothing else in the answer tells. A server a
    # release behind names the attribution opt-out lists and `dry_run` there too and writes
    # the rest of the call; a current one answers no `attribution_preview` for empty lists.
    # A server that does not restrict names `classification` and stores nothing of it, and
    # one that does not keep the memory protection, the automatic clean-up or the person
    # grouping names it. A server that stores `label_person_writes` echoes it; one a release
    # behind names the other label settings in `ignored_args`, a default answer set and
    # `decision_categories` likewise.
    "namespace.register": {
        "archived_down_rank_factor": "",
        "archived_on": "",
        "assistant_default_namespaces": "",
        "attribution_opt_out_add": "",
        "attribution_opt_out_remove": "",
        "classification": "classification",
        "clean_up_auto": "",
        "decision_categories": "",
        "declassify_review": "",
        "declassify_role": "",
        "default_label": "",
        "document_auto_anchors": "document_rules",
        "document_repo": "document_rules",
        "document_review": "document_rules",
        "dry_run": "",
        "facet_person_grouping": "",
        "label_person_writes": "label_person_writes",
        "link_suggestions": "",
        "memory_protection": "memory_protection",
        "writer_proposals": "writer_proposals",
        "preferred_namespaces": "",
        "protected_prefixes": "document_rules",
        "working_for": "",
    },
    # A server that counts answers the counts on the rows it may; `ignored_args` tells.
    "namespace.list_mine": {"include_review_counts": ""},
    # A server a release behind stores the entry without its vocabulary fields or its
    # parent type, or over whatever is stored without checking a digest, and names them in
    # `ignored_args`.
    "namespace.register_ontology": {
        "code_refs": "",
        "if_match_sha256": "",
        "parent_type": "",
        "transitive": "",
        "usage_notes": "",
    },
    # A server a release behind answers every entry, unfiltered, and no applied files,
    # and names `names` and `files_source` in `ignored_args`; it counts no entity and
    # names `counts` there. A count that failed answers `type_counts: null` with the
    # entries, which is no refusal of the field.
    "namespace.list_ontology": {"counts": "", "files_source": "", "names": ""},
    # A server a release behind drafts from the namespace's memories alone, none from
    # code, and names the three fields in `ignored_args`.
    "namespace.tune": {"code_repos": "", "max_code_proposals": "", "sources": ""},
    # A server that stores a source's card answers it in `card`. A server a release behind
    # stores neither `discover_org_wide` nor `profile` and names each in `ignored_args`,
    # which alone tells for `profile`: a dry run answers none. A server that checks a
    # source's tier answers `tier_check`.
    "knowledge.source.add": {
        "repo": "",
        "members_notified": "",
        "backfill_days": "",
        "recording_links": "",
        "archived_on": "",
        "authority": "card",
        "description": "card",
        "item_descriptions": "card",
        "item_tags": "card",
        "kind_options": "",
        "preferred_sources": "",
        "tags": "card",
        "discover_org_wide": "",
        "profile": "",
        "tier": "tier_check",
        "tier_override_reason": "tier_check",
    },
    # A server a release behind answers the list without the unresolved-reference reports
    # and names `unresolved` in `ignored_args`; a current one answers a report on each
    # source entry to a namespace admin, and names the field in `applied` to anyone else.
    "knowledge.source.list": {"unresolved": ""},
    # A server a release behind sets up the provider's own scheme in place of Standard
    # Webhooks, and names `scheme` in `ignored_args`.
    "knowledge.source.push_configure": {"scheme": ""},
    # A server a release behind records a plain sync request in place of a qualification,
    # and names `qualify` in `ignored_args`; one that qualifies no revision names
    # `profile_digest` and qualifies the assigned spec.
    "knowledge.source.sync_now": {"qualify": "", "profile_digest": ""},
    # As the add; a server whose card holds no examples answers `card` too, so
    # `ignored_args` alone tells whether `examples` was applied. A server that sets the
    # contract answers it in `contract`. A server a release behind keeps a recording
    # source's config and names `config` in `ignored_args`. A server that stores a bot
    # mapping echoes it in `reads_as`, `{}` included. A server a release behind stores a
    # `reads_as` mapping sent with `dry_run`, unchecked, and names `dry_run` in
    # `ignored_args`, which alone tells. A server a release behind names `profile` and
    # `dry_run` and changes nothing.
    "knowledge.source.update": {
        "repo": "",
        "config": "",
        "members_notified": "",
        "read_again": "",
        "backfill_days": "",
        "recording_links": "",
        "confirm": "",
        "optout_reaction": "",
        "archived_on": "",
        "authority": "card",
        "description": "card",
        "examples": "",
        "item_descriptions": "card",
        "item_tags": "card",
        "kind_options": "",
        "preferred_sources": "",
        "tags": "card",
        "discover_org_wide": "",
        "modes": "contract",
        "lag_bounds": "contract",
        "terms": "contract",
        "deletion_lag_action": "contract",
        "reads_as": "reads_as",
        "profile": "",
        "dry_run": "",
        "tier": "tier_check",
        "tier_override_reason": "tier_check",
    },
    # A server a release behind answers the sources of every state and kind, with an
    # unfiltered `next`, and names `states` and `kinds` in `ignored_args`.
    "knowledge.source.list_org": {"kinds": "", "states": ""},
    # A guarded write answers `outcome`; a guarded bulk add answers `outcomes`. A bulk add
    # that reads `derived_from` answers `sources_linked`, one that reads `replaces`
    # `replaces_linked`, one that labels each entry `labels_applied` (an entry's
    # `derived_from` is read by a release behind as well, as a link alone).
    # `change_note`, `decisions` and `expected_draft_sha256` change no answer field of
    # every answer: `ignored_args` alone tells.
    "knowledge.add": {
        "change_note": "",
        "decisions": "",
        "derived_from": "",
        "expected_draft_sha256": "",
        "expected_revision": "outcome",
        "replaces": "",
    },
    "knowledge.bulk_add": {
        "entries[].derived_from": "sources_linked",
        "entries[].derived_from_complete": "labels_applied",
        "entries[].derived_from_run": "labels_applied",
        "entries[].expected_revision": "outcomes",
        "entries[].labels": "labels_applied",
        "entries[].replaces": "replaces_linked",
    },
    "knowledge.delete": {"expected_revision": "outcome"},
    # Reads, whose fields `ignored_args` alone tells: a missing document answers
    # `line_count` null whether or not `lines` was applied, a document without hidden
    # passages answers alike with or without `include_hidden`, and a document that is no
    # meeting or chat answers no turns with or without `include_turns`. A server a
    # release behind serves the whole text for `chars`, and a read at a past time whole,
    # from the start, whatever position its continuation names: `reply_unit`, which only
    # such a continuation sends, is what it names in `ignored_args`. One before
    # `machine_authored` serves the text bots and agents wrote, as `include` does, and one
    # before `fresh` the stored copy alone (a missing document answers no fresh field
    # either way). A server that reads several documents answers them in `items`. A deleted
    # document answers no `graph` with `links`, and a document without facets no
    # `facet_explain` with `explain`.
    "knowledge.get": {
        "chars": "",
        "draft": "",
        "draft_id": "",
        "explain": "",
        "fresh": "",
        "include_hidden": "",
        "include_turns": "",
        "items": "items",
        "lines": "",
        "links": "",
        "machine_authored": "",
        "reply_unit": "",
        "turns_cursor": "",
    },
    # A server a release behind answers the first page again for a continuation's
    # `cursor`, and names it in `ignored_args`.
    "knowledge.catalog": {"cursor": ""},
    "knowledge.citations.check": {"include_turns": ""},
    "knowledge.grep": {"include_hidden": ""},
    "knowledge.inspect": {
        "check_texts": "",
        "decisions_of": "",
        "document_budget_bytes": "",
        "finding": "",
        "sample_cursor": "",
        "section_budget_bytes": "",
    },
    "knowledge.list": {
        "cause": "",
        "deleted_only": "",
        "delimiter": "",
        "exclude_replaced": "",
        "has_open_draft": "",
        "hidden_not_checked": "",
        "holds_hidden_text": "",
        "mine": "",
        "my_drafts": "",
        "property_equals": "",
        "protected": "",
        "repo": "",
        "rests_on": "",
        "stale": "",
    },
    # A recheck answers a job like an upload's ingest. A server a release behind ingests an
    # audio or video upload as text and names `transcription` in `ignored_args`, as a
    # current one does for a file that is not audio or video.
    "knowledge.ingest": {"recheck_hidden": "", "transcription": ""},
    "knowledge.outline": {"include_hidden": ""},
    # A meeting's or chat's hit answers its first and last cited turns with or without
    # `include_turns`: `ignored_args` alone tells. A server that does not match whole
    # identifiers answers every chunk that holds the literal anywhere, and one a release
    # behind leaves no tag out. One that predates the reply budget answers past
    # `reply_chars` and runs the search again for a `page`, serving its first hits; one a
    # release behind answers every `page` with `page_expired`. One that does not fold
    # serves hits already seen and every passage of a document, and names `exclude` and
    # `collapse_documents`; `dedupe` is not checked, since serving the copies unfolded is
    # the answer `dedupe: false` gives. One before `machine_authored` ranks the passages
    # bots and agents wrote as `include` does. Neither ranking hint is checked: a server a
    # release behind ranks as `prefer: []` does, an order that drops no hit, and serves
    # no rewrite, the answer a deployment with the rewrite leg off gives. One a release
    # behind serves its hits as last synced, unrechecked, and names `recheck_permissions`.
    # One a release behind names `expand` in `ignored_args`, and its hits carry no
    # `linked`, which a hit with no readable link lacks too. One a release behind serves
    # documents without the link filters, and names `linked_to` and `not_linked`.
    # One a release behind serves hits without the facet filter and counts nothing;
    # `ignored_args` alone tells, since a current server's answer lacks `facet_counts`
    # when it could not read them.
    "knowledge.search": {
        "collapse_documents": "",
        "contains_whole": "",
        "date": "",
        "exclude": "",
        "exclude_tags": "",
        "expand": "",
        "facet_counts": "",
        "facet_values": "",
        "facets": "",
        "include_hidden": "",
        "include_turns": "",
        "kinds": "",
        "lifecycle": "",
        "linked_to": "",
        "machine_authored": "",
        "not_linked": "",
        "page": "",
        "recheck_permissions": "",
        "reply_chars": "",
        "sources": "",
    },
    # A server a release behind assigns a source every reader of the namespace reads, and
    # names `access` and `permission_lag_bound_s` in `ignored_args`; one before
    # `discover_org_wide` stores none and names it there. One before the contract fields
    # names `modes` and `lag_bounds` there and refuses `terms` as a near spelling of
    # `items` (UNKNOWN_ARGUMENT), writing nothing.
    "knowledge.source.worker_assign": {
        "access": "",
        "permission_lag_bound_s": "",
        "discover_org_wide": "",
        "modes": "contract",
        "lag_bounds": "contract",
        "terms": "contract",
        "deletion_lag_action": "contract",
    },
    "knowledge.source.worker_assign_preview": {
        "access": "",
        "permission_lag_bound_s": "",
        "discover_org_wide": "",
        "modes": "",
        "lag_bounds": "",
        "terms": "",
        "deletion_lag_action": "",
    },
    "knowledge.synthesize": {"include_hidden": "", "include_turns": ""},
    # A server that confirms answers `confirm_results`; one that protects, `protected`.
    "knowledge.update_metadata": {
        "auto_anchors": "",
        "check": "",
        "confirm": "confirm_results",
        "expected_revision": "outcome",
        "hidden_visible": "hidden_visible",
        "replaces": "",
        "protected": "protected",
    },
    # `change_note`, `decisions` and `expected_draft_sha256` change no answer field of
    # every answer: `ignored_args` alone tells. A server that labels writes answers
    # `label_checked` for the label fields; one a release behind names them in
    # `ignored_args` and stores the write unlabelled.
    "knowledge.upsert": {
        "change_note": "",
        "decisions": "",
        "derived_from": "",
        "derived_from_complete": "label_checked",
        "derived_from_run": "label_checked",
        "expected_draft_sha256": "",
        "expected_revision": "outcome",
        "labels": "label_checked",
        "replaces": "",
    },
    # A server a release behind sets the documents method of the whole namespace in place
    # of the class and scope asked for, and answers every class's status in the old flat
    # shape; it names `vector_class` and `scope` in `ignored_args`.
    "knowledge.vector_search_set": {"scope": "", "vector_class": ""},
    "knowledge.vector_search_status": {"vector_class": ""},
    # A server that checks a live source's tier answers `tier_check` on every add; one a
    # release behind stores the source with no tier and names both fields in
    # `ignored_args`.
    "live.source.add": {"tier": "tier_check", "tier_override_reason": "tier_check"},
    # A server a release behind lists every author's links, as though each were the
    # caller's own, and names `own` in `ignored_args`; one that applied it answers `own`.
    "memory.export_evidence": {"own": "own"},
    # A server a release behind searches again for a `page` and names it in
    # `ignored_args`: the answer is the first examples again.
    "memory.demonstrate": {"page": ""},
    # The documents part, whose fields are absent when empty: `ignored_args` alone tells.
    "memory.for_file": {"include_documents": ""},
    # A server a release behind answers no `embedding_models`, which a miss, an unchanged
    # poll and a chunk key leave out too, nor `entity_types`, which a miss leaves out too:
    # `ignored_args` alone tells.
    "memory.get": {"include_embedding_models": "", "with_entity_types": ""},
    # As memory.get's.
    "memory.get_by_id": {"with_entity_types": ""},
    # A server a release behind writes each entry with no end, so reads keep serving it,
    # and answers no `valid_to_written`; it drops the entries' label fields without naming
    # them, stores the entries unlabelled and answers no `labels_applied`.
    "memory.import": {**_ENTRY_LABEL_FIELDS, "entries[].valid_to": "valid_to_written"},
    # A server a release behind answers every hit, whatever its date or the types of its
    # entities, any one of `tags` enough and no tag left out, and names the date window,
    # the entity type and the tag fields in `ignored_args`.
    "memory.search": {
        "entity_type": "",
        "exclude_tags": "",
        "since": "",
        "tags_every": "",
        "until": "",
    },
    # The tag fields, as for memory.search: a server a release behind scores candidates
    # carrying any one of `tags` and leaves no tag out.
    "memory.search_trace": {"exclude_tags": "", "tags_every": ""},
    # A server a release behind stores the edge as a plain re-link: the call's fields and
    # the caller as its author, at to_key.
    "memory.link": {"reaffirm": "", "successor_key": ""},
    # A server a release behind stores a one-off as a rule that applies everywhere, an
    # open idea as decided and a private note in the team's namespace, and names the fields
    # in `ignored_args`. Python raises `PrivateNotKept` for the note. A server that labels
    # writes answers `label_checked`; one a release behind names the label fields in
    # `ignored_args` and stores the write unlabelled. It stores no entity type and names
    # `entity_types` there too, as memory.update and memory.update_by_id do. memory.pin
    # takes memory.set's fields.
    "memory.pin": {
        **_LABEL_FIELDS,
        "entity_types": "",
        "only_for": "",
        "private": "",
        "stage": "",
    },
    # A server a release behind writes the record unconditionally, whatever the key's
    # active record is; `ignored_args` alone tells.
    "memory.record.write": {"if_record_version": ""},
    "memory.set": {
        **_LABEL_FIELDS,
        "entity_types": "",
        "only_for": "",
        "private": "",
        "stage": "",
    },
    "memory.update": {"entity_types": ""},
    "memory.update_by_id": {"entity_types": ""},
    # A release behind drops the entries' label fields and entity types without naming
    # them, stores the entries unlabelled and untyped and answers no `labels_applied` and
    # no `types_resolved`.
    "memory.bulk_set": {**_ENTRY_LABEL_FIELDS, "entries[].entity_types": "types_resolved"},
    # The answer echoes no class: `ignored_args` alone tells.
    "memory.set_from_messages": {"source_class": ""},
    # No answer field proves it was applied: `ignored_args` alone tells.
    "namespace.worklist": {"upstream_key": ""},
    # A server a release behind lists the first ops again for a continuation's `cursor`,
    # and names it in `ignored_args`.
    "ops.capabilities": {"cursor": ""},
    # A server a release behind matches again for a `page` and names it in
    # `ignored_args`: the answer is the first matches again.
    "procedure.match": {"page": ""},
    # A server a release behind lists every run of the namespaces read, as though each
    # were the pull request's, and lists no presence of other namespaces' runs; it names
    # `pr_number` and `my_repos` in `ignored_args`.
    "run.active": {"my_repos": "", "pr_number": ""},
    # A server a release behind opens the run without linking it to the run it continues,
    # and names `parent_run` in `ignored_args`; one that links it echoes it.
    "run.begin": {"parent_run": "parent_run"},
    # A window, the entity type and the tag fields, as for memory.search; `include_turns`
    # as for knowledge.search. A server a release behind gives the live sources its own
    # deadline and names `live_deadline_ms` in `ignored_args`. One a release behind serves hits
    # without the literal filters, and names `contains`, `contains_whole`, `match` and
    # `uri_prefix` in `ignored_args`, and answers past `reply_chars`. `exclude` and
    # `collapse_documents` as for knowledge.search. One a release behind searches its
    # default scope for `namespaces`, and serves the documents without `session_ids`,
    # `source_classes`, `formats` or `block_types`; it names each in `ignored_args`.
    # `recheck_permissions`, `expand` and the link filters as for knowledge.search, and so
    # are the facet fields. The ranking options, `prefer` and `rewrite` among them, change
    # the order, not what is read, and this row leaves them out; the op has a contract, so
    # an SDK checks them all the same.
    "search.query": {
        "block_types": "",
        "collapse_documents": "",
        "contains": "",
        "contains_whole": "",
        "date": "",
        "entity_type": "",
        "exclude": "",
        "exclude_tags": "",
        "expand": "",
        "facet_counts": "",
        "facet_values": "",
        "facets": "",
        "formats": "",
        "include_turns": "",
        "kinds": "",
        "lifecycle": "",
        "linked_to": "",
        "live_deadline_ms": "",
        "match": "",
        "namespaces": "",
        "not_linked": "",
        "order": "",
        "recheck_permissions": "",
        "reply_chars": "",
        "session_ids": "",
        "since": "",
        "source_classes": "",
        "sources": "",
        "tags_every": "",
        "until": "",
        "uri_prefix": "",
    },
    # A server a release behind lists the namespace's briefs unfiltered, closed workstreams
    # among them, and names the filters in `ignored_args`; an empty list proves nothing.
    "session.brief_list": {
        "branch": "",
        "key_prefixes": "",
        "repo": "",
        "saved_within_days": "",
        "state": "",
    },
    # A server a release behind makes the decision a dry run asks it to judge, and answers
    # without `dry_run`.
    "skill.decide": {"dry_run": "dry_run"},
    # A server that has no `dry_run` on the op and does not refuse the key stores the
    # assignment a dry run asks it to judge, and answers without `dry_run`.
    "stewardship.assign": {"dry_run": "dry_run"},
    # A server a release behind lists every question, another person's too, and counts no
    # fleet's questions; `ignored_args` alone tells.
    "task.counts": {"question_namespaces": ""},
    # A server a release behind answers a task's first events again for `since_seq`, and
    # names it in `ignored_args`.
    "task.history": {"since_seq": ""},
    "task.list": {"for_me": ""},
    # A server a release behind serves a store switch as a mapping change with no
    # `mapping`, which returns the binding to Loom's views, and names the switch fields in
    # `ignored_args`; one that switches answers the store the binding reads in `store`.
    "tracker.source.set_mapping": {
        "allow_address_ids": "store",
        "store": "store",
        "store_spec": "store",
    },
    # A server that labels working-memory blocks answers `label_checked`; one a release
    # behind names these fields in `ignored_args` and stores the block unlabelled.
    "working_memory.append": _RUN_LABEL_FIELDS,
    "working_memory.replace": _RUN_LABEL_FIELDS,
    "working_memory.set": _RUN_LABEL_FIELDS,
}

# The fields of an op with a contract that no SDK checks, each with why. A field is here for
# one of two reasons:
# - a server a release behind names it in `ignored_args`, but what changes without it is
#   when the answer returns, not what is stored or read, and SDK tools send it on every
#   call, so an error would refuse calls the server served;
# - a server that knows it may still name it in `ignored_args` for a reason the caller
#   cannot see in its own request, such as its role, so an error would refuse a call
#   served as designed that the caller could not avoid; the caller reads `ignored_args`
#   for it itself, as `loom sources catalog --lint` does.
# A field a current server names for a reason the request shows stays checked and is
# declared in `NAMED_CONTRACT_FIELDS` below.
UNCHECKED_CONTRACT_FIELDS: dict[str, dict[str, str]] = {
    "knowledge.catalog": {
        "lint": (
            "named for the caller's role, which its request does not show: a caller who is "
            "no admin of a namespace it read, or who reads for an audience, gets no card_lint"
        ),
    },
    "memory.set": {
        "wait_for_verdict": (
            "the SDK tools and framework adapters send it on every remember; a server that "
            "does not know it stores the memory and answers before the verdict, and an error "
            "there would only make a caller that retries write it twice"
        ),
    },
}

# The fields of an op with a contract that a server of this release names in
# `ignored_args` on purpose, for a reason the caller's own request shows, each with that
# reason. Every SDK checks them like any other contract field: the caller can leave the
# field out. `tests/unit/test_ignored_args_census.py` holds every contract field that a
# pinned op's handler module, or a `server.` module it imports, names in `ignored_args` to
# this table or to `UNCHECKED_CONTRACT_FIELDS`.
NAMED_CONTRACT_FIELDS: dict[str, dict[str, str]] = {
    "knowledge.get": {
        "links": (
            "named at a past time, where links are read only as they stand now, and for a "
            "catalogue card, which no link names: the request shows both"
        ),
    },
}
