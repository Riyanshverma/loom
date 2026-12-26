"""Builds N-1 and N side by side on one ClickHouse (a rolling upgrade).

Boots the base build (default: the merge base with origin/main) on an empty
ClickHouse, then this checkout, which applies its newer migrations, then the
base again: the N-1 replica restarting on N's schema. A third process runs
this checkout with a changed dashboard bundle, as N+1's frontend would be.
Then it writes from each build and reads from the other, and checks:

- memories, runs and conflict verdicts one build wrote read back whole on the
  other, and survive the other build's version writes;
- a read at another time answers with a coverage block on N, and on a base build
  that has no such field serves today's row and names the field in `ignored_args`;
- a search or an ask at another time answers with a coverage block on N; a base
  build with no such search refuses a time field it has no argument for or names it
  in `ignored_args`, answers `as_of` on `memory.search` and `memory.ask` with a date
  filter on today's rows, and returns no coverage block for any of them;
- a `context.pack` with documents and a `memory.ask` that N serves under a run leave a
  receipt for the document passage each shows, which `run.reliance` lists on either
  build; the same reads served by a base build without passage receipts list the
  run's memory and no document (what N's runs list is skipped where N-1 has no
  private receipt store: N writes no receipt while such a replica serves);
- a memory read N answers leaves no receipt in either table beside a base build without
  the private receipt store, and its receipt once that base build stops; a receipt the
  base build writes keeps one `receipt_id` and reads N's reader, source and leg columns
  at their defaults;
- a `run.complete` that names the version of each memory it relied on
  (`used_versions`) is served by a base build that does not know the field, which
  stores the keys and names the field in `ignored_args`, from the op and from the
  Python run scope; a run N closes with the version it was served reads
  `reported_and_served`, and after a grade by such a base build reads `reported` with
  no version (what the run reads is skipped where N-1 has no private receipt store);
- a document N deleted and the base build restored reads on N, at a time between the
  two, as deleted then, or, when the base build's record of the restore keeps no
  delete time, as restored since with the gap `not_recorded`;
- `memory.changes` on N lists, with a coverage block, the keys both builds wrote,
  and a base build that has no such op answers 404; `memory.history` with `since`
  and `until` lists the period's revisions on N, and a base build that does not
  read the two fields names them in `ignored_args`;
- a keyed `memory.update` N wrote, revised by N-1 (which carries its `client_op_id` where it
  does not know the column) and sent again to N once its stored answer is gone, answers
  N's revision as a committed replay, and N-1 serves the text it wrote;
- a session capture sent with `proposed` to a base build that does not know the field
  is served there: it names the field in `ignored_args`, and N lists the facts it wrote
  (skipped where N-1 knows the field); so is one sent with `expire_offered_before` alone
  (skipped where N-1 knows that field);
- while N-1 serves, N refuses `knowledge.schema_checks.set`,
  `knowledge.schema_checks.run`, and `knowledge.query_history.add` with `query_log`
  false, with a 503 and a 30-second retry, and N-1 answers
  `knowledge.schema_checks.set` as 404 (each skipped where N-1 carries the migration
  N waits for, and such an N-1 serves `knowledge.schema_checks.list`); N serves
  `knowledge.schema_checks.list` and `knowledge.schema_checks.get` beside either base;
- while N-1 serves without the archive import job table, N answers
  `knowledge.source.import_archive`, an empty dry run included, with a 503 `OVERLOADED`
  `rollout_incomplete` and a 30-second retry, and N-1 answers it as 404; once N-1 has
  stopped, N answers the empty dry run 422 `MODE_REQUIRED` with a positive `max_bytes`
  and `max_parts` (beside an N-1 with the table, at once); an N-1 with the op but no
  confirm refuses a confirm 422 `UNKNOWN_ARGUMENT` with `preview_sha256` in
  `ignored_args`, so it writes nothing (skipped where N-1 has no such op or knows the
  confirm);
- while N-1 serves without the recording scope's marker migration, N answers a
  `knowledge.source.add` of a recording source that reads people (`config.scope:
  "users"`) with a 503 `OVERLOADED` `rollout_incomplete` and a 30-second retry; once N-1
  has stopped, N takes the add past the gate to its probe, which refuses the placeholder
  credential with a 422 `CREDENTIAL_REFUSED` (skipped where N-1 carries the migration);
- N-1 without a document source's tier columns names `tier` and `tier_override_reason`
  in `ignored_args` on a card write it stores, which leaves the source with no tier; while
  it serves, N answers a `knowledge.source.update` that sets a tier with a 503
  `OVERLOADED` `rollout_incomplete` and a 30-second retry and stores nothing; once N-1 has
  stopped, N stores the tier and its inspect answers it (skipped where N-1 carries the
  migration);
- while N-1 serves without a live source's tier columns, N answers a `live.source.add`
  that sends a tier with a 503 `OVERLOADED` `rollout_incomplete` and a 30-second retry
  before its checklist runs, and N-1 takes the add as it takes one without the tier;
  once N-1 has stopped, N's add reaches the checklist (skipped where N-1 carries the
  migration);
- N-1 without the unfurl columns stores a card write of a source that also sets its
  `unfurl` option and names `unfurl` in `ignored_args`; while it serves, N answers a
  `knowledge.source.update` that sets the option with a 503 `OVERLOADED`
  `rollout_incomplete` and a 30-second retry and stores nothing; once N-1 has stopped, N
  stores the option and its inspect answers the hosts (skipped where N-1 carries the
  migration);
- a document N stores with a quoted page keeps its `unfurl_json` through N-1's metadata
  edit, and N still answers its `unfurled`; after N-1 writes other text over it, the
  value it carried is bound to no row's hash and N answers no `unfurled` (skipped where
  N-1 carries the migration);
- while N-1 serves without the private receipt store, N answers `audit.reads` with a 503
  `OVERLOADED` `rollout_incomplete` and a 30-second retry; once N-1 has stopped, N serves
  it (beside an N-1 with the store, at once);
- while N-1 serves without the evidence pack's export table, N answers `compliance.export`
  and `POST /v1/compliance/pack` with a 503 `OVERLOADED` `rollout_incomplete` and a
  30-second retry, and N-1 answers `compliance.export` as 404; once N-1 has stopped, N
  plans and streams the pack (beside an N-1 with the table, at once);
- while N-1 serves without the answer feedback table, N's offline assistant answers with
  no record (its completion's `feedback_recorded` false, a note bound of 0), N answers
  `assistant.feedback.submit` with a 503 `OVERLOADED` `rollout_incomplete` and a
  30-second retry, and N-1 answers it as 404; once N-1 has stopped, N records its next
  answer and takes its asker's label, and answers a label on the run it left unrecorded
  as 404 `RESOURCE_NOT_FOUND` (beside an N-1 with the table, it records at once and
  answers a run no answer recorded as 404);
- while N-1 serves, N refuses `outbound_hosts_mode=enforce` with a 409
  `fleet_not_ready` and stores nothing, so `ops.capabilities` still answers `egress: off`
  (skipped where N-1 carries the egress gate migration);
- while N-1 serves, N refuses `outbound_hosts_implicit=false` with a 409
  `fleet_not_ready` and stores nothing; once N-1 stops, N stores it and `enforce` beside
  it with an empty allowlist; N-1 then starts beside both rows, as a replica rolled back
  to it does: it answers ready, logs that it ignores each row and enforces nothing, and
  N's Health and `ops.capabilities` say `egress_pending` and `egress: pending`; beside
  it N refuses the allowlist saved empty, which leaves that same pair, with the same
  409; N+1 enforces beside both rows, and no longer once both overrides are cleared
  (skipped where N-1 carries the implicit listing's gate migration);
- while N-1 serves, N refuses `knowledge_source_max_documents` above 200,000 with a 409
  `fleet_not_ready` and stores nothing, and stores it once N-1 stops (skipped where N-1
  carries the document bound's gate migration);
- while N-1 serves, a document and a memory N writes with an evidence class store no
  author kind and no class, N-1 reads both and writes over them, and N reads N-1's
  text with neither; once N-1 stops, N stores its writer's kind and the class, and N-1,
  started again, reads that text (skipped where N-1 carries the provenance migration);
- while N-1 serves, a `memory.delete_version` with `withdraw_version` is refused by N-1
  with a 422 `UNKNOWN_ARGUMENT` and by N with a 503 `OVERLOADED` `rollout_incomplete` and
  a 30-second retry, and the row stays live at its version; once N-1 stops, N withdraws
  the version and serves a `memory.set` of the same text (skipped where N-1 carries the
  delete check's choice migration);
- while N-1 serves, N refuses `audit_reads_required=bots` with a 409 `fleet_not_ready`
  and stores nothing, and stores it once N-1 stops (skipped where N-1 carries the receipt
  commit's gate migration);
- a stored value each build seals opens on the other, both holding the servers' sealing
  root; N seals under it while N-1 serves, and a replica of N holding it as
  `LOOM_SEALING_SECRET_PREVIOUS` alone opens a value sealed under it. Each replica is a
  process of its build's tree with its server's environment, which reads the fleet from
  ClickHouse as a server of a build that seals by the fleet does;
- N reports `bot_flags: pending`; N-1 registers a bot on N's schema (a refusal fails the
  gate), N lists it with every flag at its default and an empty label, the token each
  build issues it is served by the other, and N replaces it, as N refuses a replace only
  over a row that carries a flag;
- while N-1 serves, N refuses to register a read-only, grants-only or strict bot with a
  422 naming the bot flag gate migration, and registers each once N-1 stops, reporting
  `bot_flags: enforced`; N-1, started again on N's schema, refuses a read-only or strict
  bot's token with a 503 `bot_flags_pending` and a 30-second retry, and refuses a
  grants-only bot's code read and grant with a 403, and N serves a read by the token N-1
  issues the read-only bot and refuses its write (that part skipped where N-1 reads no bot
  flags; all of it where N-1 carries the gate migration);
- while N-1 serves, N refuses a person erasure whose scope names an upstream id with a
  503 `OVERLOADED` `rollout_incomplete` and a 30-second retry, and writes no keep-out
  entry; once N-1 stops, N accepts it and the entry holds the upstream id's hash; N-1,
  started again beside that entry, lists it with its upstream id, and the runbook's
  rollback check counts it (all of it skipped where N-1 carries the person sources gate
  migration; the listing noted, not judged, where N-1 runs no keep-out of upstream ids);
- a bot quota N stores (`daily_requests: 1`, a `ratelimit.subject` override) refuses the
  bot's second call on N, and a base build that does not read the kind serves every call
  of the bot on its org and subject tiers (skipped where N-1 carries the bot quota);
- while N-1 serves, N answers a bot's delegation code redemption and token exchange at
  `/oauth/token` with a 503 `temporarily_unavailable` and a 30-second retry before it
  reads the bot's key proof, and once N-1 stops answers both `unauthorized_client`, as
  delegation is off by default (skipped where N-1 carries the delegation gate migration);
- N answers a signed-in person's `delegation.list` with their consents, none here, and N-1
  answers it as an op it does not serve (skipped where N-1 declares the op);
- a consent the person revokes on N stops N-1 taking a token whose parents name it within
  the `effective_within_s` the revoke answers;
- N registers a bot that declares an identity label, and N-1 serves its own token, never
  503; a `reads_as` mapping N stores on a mirrored source reads back on N and N-1 lists
  the source; N-1 names `reads_as` in `ignored_args` beside a discovery switch it sets,
  and its rewrite of the row drops the mapping, which narrows what a bot reads (skipped
  where N-1 maps labels on sources);
- while N-1 serves, N records no run's reads and refuses none: a bot that can write reads
  under a run N opened and is served, and `loom.run_reads` holds no row of the gate's org;
  a `run.begin` sent to N-1 with `parent_run` opens the run and names the field in
  `ignored_args` (skipped where N-1 carries the run reads migration);
- while N-1 serves, N refuses `entity.decide` on two entity addresses, a dry run and a
  commit, with a 503, a 30-second retry and reason `rollout_incomplete` (skipped where
  N-1 carries the entity pairs migration); an N-1 that refuses entity addresses refuses
  them with a 422 `entity_address_unsupported` and no retry, and another N-1's answer is
  printed;
- while N-1 serves, N refuses a `namespace.register_ontology` that sets an entity kind's
  `live` binding with a 503, a 30-second retry and reason `rollout_incomplete`, and
  registers the same kind without the binding (skipped where N-1 carries the entity
  catalogue gate migration, or has no entity records);
- an N-1 that does not switch a tracker's store refuses `store` on
  `tracker.source.set_mapping` with a 422 `store_switch_unsupported` and no retry, before
  it reads the binding, and N reads the field (another N-1's answer is printed);
- a grant N-1 writes lists no field class on N, and N-1 lists N's grants; while N-1
  serves, N refuses a `grants.create` that lists `field_classes` with a 503 `OVERLOADED`
  `rollout_incomplete` and a 30-second retry and writes one that lists `[]`, and N-1
  names `field_classes` in `ignored_args`; once N-1 stops, N writes the class, and a role
  change N writes that leaves the classes out keeps it; once N-1 serves again, a grant
  N-1 revokes and writes again lists no class (skipped where N-1 carries the grant
  column's migration);
- a content read sent with `audience`, in the field or the `X-Loom-Audience` header, is
  served by N-1 for the caller alone, with no echo and the field in `ignored_args`; N
  narrows it to the audience, which reads no ordinary namespace, and answers the
  namespace as one that does not exist; while N-1 serves, N reports
  `audience: pending` (rule 660; skipped where N-1 carries the audience gate migration);
- while N-1 serves, N refuses an org admin's `delegation.admin_consent.set` with a 503
  `OVERLOADED` `rollout_incomplete` and a 30-second retry, and answers a bot's
  person-assertion exchange under a group consent with a 503 `temporarily_unavailable`
  and a 30-second retry; once N-1 stops, N sets the group consent and issues a member of
  the group a token that names the group (all of it skipped where N-1 carries the group
  consents migration);
- while N-1 serves, N refuses a consented bot's `delegation.consent_link` that asks for
  audiences with a 503 `rollout_incomplete` and a 30-second retry and serves one that asks
  for none, whose approval through N-1 stores no audience; once N-1 stops, N serves the
  audiences and binds the approved consent's token to its one audience, and N-1, started
  again, refuses another audience on that token 403 `audience_bound` (rule 683; skipped
  where N-1 carries the consent audience migration or serves no delegation, and the
  refusal where N-1 reads no audience);
- a row a labelled write stored in the namespace's derived shadow is served by neither
  build to a reader that holds no label set: N-1, the build a rollback boots, reads
  the namespace's own rows alone or, as N does, the shadow under the caller's label
  condition;
- a namespace's default label set through N while N-1 serves: beside a base build that
  cannot read label settings N refuses the change, its dry run included, with a 503, a
  30-second retry and reason `rollout_incomplete` and stores nothing; beside one that
  reads them and does not apply them, N sets it after its dry run, and N-1 answers the
  namespace as missing to a caller that reads the namespace the label names, which N
  serves, while N refuses it to a caller that does not (skipped where N-1 sets default
  labels as N does);
- an assistant chat answer whose `loom` object names a namespace its asker cannot read
  answers on N with `namespaces_read`, the home namespace alone, and the name counted
  in `namespaces_unread_count`; a base build that does not read the object answers
  without either field, which the Python SDK raises as `NotAppliedError`, and refuses
  an audience the Python SDK sends, which rides the `X-Loom-Audience` header too, before
  the answer starts (rule 879; skipped where N-1 reads the object);
- a workstream brief each build saves from its own branch reads on N with both
  branches, which the revisions view fills from the head row any build writes, and on
  N-1 with both revisions; while N-1 serves, N refuses `session.brief_close` with a 503
  and a 30-second retry (skipped where N-1 carries the marks table);
- a relation field sent to `namespace.register_ontology` on N-1 is named in
  `ignored_args` and not stored; while N-1 serves, N refuses it with a 503, a 30-second
  retry and reason `rollout_incomplete`, and registers an entry with no relation field
  (skipped where N-1 declares the field);
- a writer's `entity_types` sent to `memory.set` on N-1, and `with_entity_types` sent to
  `memory.get`, are named in `ignored_args`, the write stored; N serves the type of a type
  row N-1 wrote (`typed_at` 0), then the type a write of the same value stores over it,
  clears it for a write of that value with `{}`, and N-1 reads the type rows N wrote,
  clears among them, taking a row's first type by name (skipped where N-1 declares the
  field);
- a record schema's `link` sent to `memory_schema.register` on N-1 is named in
  `ignored_args` and not stored; while N-1 serves, N refuses it with a 503, a 30-second
  retry and reason `rollout_incomplete`, and writes a record of a schema without `link`
  with no `finding`; once N-1 stops, N stores the link and a record write answers its
  `finding` (skipped where N-1 declares the field);
- an ontology entry's `usage_notes`, `code_refs` and `transitive` sent to
  `namespace.register_ontology` on N-1 are named in `ignored_args` and not stored, an
  entity type's `aliases` is refused with a 422 `relation_fields_on_kind` by a base
  build that declares the relation fields and named in `ignored_args` by one that
  declares none, and the list's `names` is named in `ignored_args`; while N-1 serves, N
  refuses each of the four with a 503, a 30-second retry and reason
  `rollout_incomplete` (skipped where N-1 declares the fields);
- while N-1 serves, N refuses a register that first stores a seed relation's row and a
  `namespace.set_inherited_ontology` action with a 503 `rollout_incomplete` and a
  30-second retry, and stores no row; once N-1 stops, N stores them as `follows` and
  `unused`, and N-1, started again, serves both rows at those statuses, not accepted
  (skipped where N-1 carries the layer gate migration);
- N-1 answers `namespace.plan_ontology` and `namespace.apply_ontology` 404, and this
  checkout's `loom ontology apply` against it says the server does not support ontology
  files and exits 1; N-1 names `files_source` in `ignored_args` on
  `namespace.list_ontology`, and `loom ontology applied --source` exits 1; N applies a
  file while N-1 serves (a 503 `rollout_incomplete` with a 30-second retry beside an N-1
  without the ontology types migration) and records its version, and N-1's register of
  the term the file wrote keeps the term's `source` (skipped where N-1 serves the plan);
- a branch's `inherits_trunk_access` sent alone to `code.repo.set_access` on N-1 is
  refused with a 422 and changes nothing; sent with a classification and a join policy,
  N-1 names it in `ignored_args` and keeps the stored value, and N sets it alone
  (skipped where N-1 declares the field);
- a repository's `audience_grants` sent to `code.repo.set_access` on N-1 is named in
  `ignored_args` and stores no audience row, and N stores it; N-1 then refuses a code
  search of the repository under that group, which it serves the caller alone, so no
  audience reads more than the org-readable code there, which is narrower (skipped
  where N-1 declares the field; the search, where N-1 carries no audience gate);
- a source profile change that sends `extractors` is refused with a 422 by a base build
  whose profile has none, and N previews it writing nothing (skipped where N-1 has no
  source profile, or one with extractors);
- a `github` repository item that sets `pulls` is refused with a 422 `BAD_CONFIG` naming
  the field by a base build whose repository item has none, so it is set once every
  replica runs N (skipped where N-1 has no `github` kind, or one whose item takes it);
- a search's `lifecycle` option sent to a base build that does not know it is named in
  `ignored_args`, as a source's `archived_on` and `preferred_sources` are on a card write
  that build stores, and a base build without the card table refuses that write, which
  names no field it knows, with a 422 `BAD_CONFIG`; while such a base build serves, N
  refuses a `namespace.register` that sets `archived_on` with a 503, a 30-second retry
  and reason `rollout_incomplete`, and stores no date (skipped where N-1 carries the
  lifecycle migration);
- a `namespace.register` that sets `facet_person_grouping` is served by a base build
  without the column, which names the field in `ignored_args` and stores nothing; while
  it serves, N refuses a change of the field with a 503, a 30-second retry and reason
  `rollout_incomplete`, and stores nothing; once it stops, N stores the change (skipped
  where N-1 carries the person grouping migration);
- a default answer set sent to `namespace.register` on N-1 is named in `ignored_args`
  and not stored; while N-1 serves, N refuses it with a 503, a 30-second retry and
  reason `rollout_incomplete`, and serves the namespace with an empty set (skipped where
  N-1 carries the migration);
- a report filed through N that cites a schema check's result as evidence
  (`schema_check:<result id>`) is served by N with the reference, and N takes more
  evidence on it; a base build that does not know the reference kind serves the report
  without the reference and refuses more evidence on it with a 422, and a base build
  that knows the kind serves the reference (skipped where the base build has no report
  table);
- a review of a document stored without `target_revision`, as a build that does not
  know the column writes it, reads on N as a review that stored no revision once the
  text is stored again under the same hash: `last_review.target_revision` is null and
  `rewritten_since_review` is false; a base build that does not know the column serves
  the item with neither field, and one that knows it answers as N does (skipped where
  N-1 has no stewardship ops);
- a `knowledge.query` over a facets dataset is refused with a 422 and no retry by
  either build: N-1 refuses a dataset kind it does not serve or a plan it cannot
  read, and N refuses the field with reason `unknown_facet`, as the gate's namespace
  holds no source that declares it;
- a row stored in a target's derived shadow (`<namespace>~derived`) reaches no read of
  the target on a base build that admits no shadow row: its `memory.get`, `memory.list`,
  `memory.search` and `knowledge.search`, an admin's `namespace.snapshot` and
  `erasure.export` of the target, and a platform admin's org-wide `erasure.export` of the
  row's user each answer and serve no shadow value and name no shadow, and a write it
  takes with `labels` stores no row in the shadow (a base that does not know the field
  names it in `ignored_args`); while a base build without the label-write migration
  serves, N answers a write whose label names a namespace with a 503
  `rollout_incomplete` and stores nothing (the reads skipped where N-1 admits shadow
  rows, the refusal where N-1 carries the migration); and while a base build that does
  not store labelled writes serves, N's `ops.capabilities` reads `write_labels: pending`;
- a `working_memory.set` with `labels` naming a namespace the target's other readers do
  not read is stored under the target by a base build without the working-memory gate,
  which names `labels` in `ignored_args`; while it serves, N reads `write_labels:
  pending` and refuses the write with a 503 `OVERLOADED` `rollout_incomplete` and a
  30-second retry, storing nothing; once it stops, N stores the block in the target's
  derived shadow and tombstones its row under the target at the same version, and the
  base build, started again, reads one head for the key at most, never its own earlier
  text (skipped where N-1 carries the gate);
- a column only a newer schema has (`ALTER ADD` here, as N+1's migration
  would) survives a version write by a build that does not know it
  (server/core/rmt_carry.py);
- a memory and a document that carry a label set and a removal keep both through
  a version write by N-1, which carries the columns, and then by N, whose builders
  take them from the row they replace;
- a request field only the newer build knows (`live_sources` on
  `knowledge.search`) is answered by a build that knows it and named in
  `ignored_args` by one that does not, and neither refuses the request;
- a `knowledge.search` with `glossary` is answered with a `glossary` block by a
  build that knows the field and named in `ignored_args` by one that does not, and
  neither refuses the request;
- a `search.query` with `rerank` is served by every build: N takes the field, and a
  base build that does not know it names it in `ignored_args`;
- a lexical `knowledge.search` with `order: "recent"` over one document is
  answered with that document as one unscored hit by a build that knows the
  field and named in `ignored_args` by one that does not, and neither refuses
  the request;
- the second page of that search, read with the `next_cursor` of a build that
  knows `cursor`, holds the older of two documents and not the newer from a
  build that knows the field, and is named in `ignored_args` by one that does
  not;
- a `knowledge.search` and a `search.query` reply N cuts to its reply budget name a page
  of the hits they left out. A base build that reads version 3 reference lists serves
  the same chunks in the same order as N. A version 2 reader answers both ops with
  `page_expired` and no hits. N's `search.query` serves the memory page a
  base build's `search.query` names (all but N's own checks skipped where N-1 has no
  reply budget, so names `page` on `knowledge.search` in `ignored_args`: a rolling
  upgrade to N starts from a build that has it);
- a `knowledge.catalog` chain of one pushed set a page, each page read on from the
  last one's `next` by the other replica of this checkout (N, then N+1, then N),
  serves every set of the whole answer once and in order; a base build sent N's
  cursor reads on as N does or names `cursor` in `ignored_args` (skipped where the
  base build has no catalogue, beside which no set is counted);
- a `search.query` naming a source the caller cannot read is refused `unknown_source` by
  N, and served by a base build without the field, which names `sources` in
  `ignored_args` and the Python SDK raises as `NotAppliedError`; N lists newest first a
  `search.query` with an empty `query` under a filter, which such a base build refuses on
  `query`; N serves a `knowledge.search` by date in `hybrid` mode lexical, naming the
  mode in `applied`, which such a base build refuses; such a base build answers N's page
  of a search by date `page_expired` with no hits, and refuses N's page of a listing with
  no word on `query` (a base build that knows the fields answers as N does);
- a `knowledge.outline` reply N cuts to its reply budget names the position it reads on
  from, which N serves from there; a base build whose outline takes no such fields serves
  the call from the start and names `reply_offset` and `reply_set` in `ignored_args`, so
  makes the Python SDK raise `NotAppliedError` (a base build that takes them answers as N);
- N lists `loom_search`, `loom_fetch`, `loom_query` and `loom_op` over MCP on
  `?toolset=context`, in that order, where a base build that lists `loom_fetch` there
  lists the same or the three without `loom_query`, in that order; N answers a call to
  the former fetch name `loom_knowledge_get` as an unknown tool, and a base build
  serves `loom_fetch`, or `loom_knowledge_get` where it does not list `loom_fetch`;
- N answers a `knowledge.get` whose `items` name two documents with both, in the
  order named; a base build without `items` refuses it with 422 for want of
  `source_uri` (a base build with `items` answers as N does);
- N answers a `knowledge.get` with `fresh` of a document an agent added with its stored
  text and `fresh_unavailable: no_binding`, over HTTP and as the MCP fetch tool; a base
  build without `fresh` serves the same text and names `fresh` in `ignored_args` on
  both;
- over an item of 301 links, strong and lead, read with `authority: all` and `limit`
  50, each `next` followed on N, on a base build that reads links at depth 1 and on the
  two in turn serves every link once, strong before lead and newest first; N walks an
  issue to its fix and the fix's backports at depth 2, which such a base build answers
  at depth 1 with `links.depth` in `applied`; both walk on from a hub's `next`, which
  asks for the graph alone by naming no field but `source_uri`; such a base build
  refuses with a 422 a `cap` cut's `next` that keeps `links` past
  `knowledge_fetch_max_items` items, reads one of no more items, which leaves `links`
  out, and answers a read of two items with `links` with both, no `graph` and `links`
  in `ignored_args` (skipped where the base build reads no links; a base build that
  walks answers as N does);
- a `knowledge.upsert` and a `knowledge.bulk_add` entry that name a revision that is
  not live are stored by neither on N, which answers `outcome: conflict` with
  `current` and the entry `conflict` in `outcomes`; a base build that does not know
  `expected_revision` names it in `ignored_args` on the upsert and answers neither
  `outcome` nor `outcomes` (skipped where it answers `outcome` without the guard);
- a publication the Python SDK writes on one build reads as absent on the other until
  its marker lands, then as complete with every part at revision 1, and its parts pass
  `published_only` there; a part written on a base build whose document write answers
  no `outcome` is refused by the helper as `unknown`, and N reads that set as absent;
- a lexical `knowledge.search` on N over a namespace whose one document N-1
  added answers that document as a hit: the chunk length N ranks with is
  computed by ClickHouse for the insert of a build that does not name it;
- a long document each build adds is cut into that build's windows (N-1's by its own
  settings, N's in the embedder's tokens), and a lexical `knowledge.search` on either
  build finds the passage near the end of both;
- a namespace whose `method` row says `ivf`, and that holds an `ivf` row of another
  class's slot, is searched by each build through its clusters, or by the scan on a
  base build before the migration that stores chunk vectors in the copy alone, with
  the rows a search that asks for brute force returns; each build answers its status,
  N with a default method for every vector class; and a `brute_force` set through N
  writes its row over the `ivf` one, after which N-1 searches by the scan within one
  method state cache period (the base build's checks skipped where it has no vector
  search method);
- a `decision.record` naming an owner is served by a base build without the people
  fields, which stores no owner and names it in `ignored_args`; while a base build
  without the person erasure's decision migration serves, N refuses it with a 503
  `rollout_incomplete` and records one naming no owner, and beside a base build that
  carries it N stores the owner `asserted`, which an outcome N-1 records keeps;
- a row link of a pair of entities that N-1 inserts, and then deletes by
  making its row `high` over one of them, enters and leaves the `by_fact`
  projection N's migration put on `loom.entity_edge_rows`;
- N answers `knowledge.get` and `knowledge.search` of a copy of an assigned
  source two days unverified as for a missing document; N-1 answers both
  without an error, which prints whether it served the copy, and stays ready
  after N set an override of the withhold setting;
- a chat source whose private channels' copies their members read answers
  `knowledge.source.list` and `inspect` to a platform admin and to the namespace's admin on
  N-1 within what N answers the same caller, channel by channel and field by field, while
  N shows that admin the channel by name, and neither build shows a viewer the channel or
  its id (skipped where N-1 reads no private channel);
- a preview of an assignment sent to an N-1 that does not serve it answers 404
  and neither build then lists a source of the name;
- a revoke dry run sent to each build is refused with a 422 `UNKNOWN_ARGUMENT` or
  answered as a dry run, and both builds then list the grant active;
- a one-document Remove, confirmed with the document's address, is refused by an N-1
  that does not know `address` with a 422 `CONFIRM_REQUIRED`, its entry still keeping
  the document out, and N then lets the document back while the entry stays active;
- a bot's row N writes into a place from a collection everyone in the org reads carries
  a removal of the collection, which each build serves to a reader of the place alone;
  once N revokes `everyone`, each build withholds the row from that reader within a
  grant poll and still serves it to a reader of the collection;
- a grant of a collection to `public` is refused by a base build without its write path
  as a grant to the reserved subject, 422 `public_reserved`, and its dry run with a 422;
  while a base build without the audience gate serves, N refuses the dry run with a 503
  `rollout_incomplete` and a 30-second retry; beside a base build that carries the gate,
  N grants the collection after its dry run, and the base build serves it, and never its
  child, to a read for the audience `public`, and answers the dry run's record in
  `audit.list` with no place and no count the caller's reach, read scope or removal
  entries decide, and not the hash N answered (rule 867);
- a link check (`knowledge.source.locate`) answers each entry in order on N, and a
  base build that does not serve it answers 404, which the dashboard shows as a
  server that does not check links yet;
- a worker turn N claimed lists `contract_v2` and asks to qualify; its last commit,
  carrying a report and served by a base build that lists no `contract_v2` in its
  claim answer, is answered `ok` with `qualification` in `ignored_args`, and N's next
  claim of the source asks again (skipped where N-1 lists `contract_v2` or serves no
  worker turn);
- a worker turn N claimed lists `contract_declared`; its done commit, carrying the
  spec's contract and served by a base build, is answered `ok` with `contract` in
  `ignored_args` and N's inspect shows the one data set of a source that declares none,
  and N stores the contract the next done commit carries, after which its inspect shows
  the declared data sets (skipped where N-1 lists `contract_declared` or serves no
  worker turn);
- a base build that stores reports serves a claim listing the worker's `features` and
  a last commit carrying `canary_put`, names each in `ignored_args`, asks for no access
  probe and stores the report, and N's next claim of the source asks for no
  qualification (skipped where N-1 reads `features`, stores no report or serves no
  worker turn);
- a worker turn N claimed lists `put_dates`; a put carrying `created_at` and
  `source_author` that a base build serves is `stored` without them, with both in
  `ignored_args`, N then holds the copy at that revision and searchable, so the
  worker's next turn puts nothing for it, and N stores both with the next revision
  (skipped where N-1 lists `put_dates` or serves no worker turn);
- a worker turn N claimed lists `link_patterns`; its last commit, carrying a report, the
  spec's link pattern and the check of it, served by a base build, is answered `ok` with
  both link fields in `ignored_args` and the report stored, after which N shows no link
  pattern, and N stores both from the next qualifying turn and shows the pattern proven
  (skipped where N-1 lists `link_patterns`, stores no report or serves no worker turn);
- a revision of a spec waits on N: a base build's claim listing `qualify_revision` binds
  the assigned spec; the last commit of the turn N bound to the revision, served by a
  base build, is refused 422 `UNKNOWN_ARGUMENT` when it carries `revision_contract`, a
  close match of `contract`, after which N shows the revision with no report, and sent
  without it is served as a turn of the assigned spec, `other_digest`, after which N's
  next claim binds the revision again and N records the report its last commit carries
  (skipped where N-1 lists `link_patterns` or not `contract_declared`, or serves no
  worker turn);
- N applies a source profile whose extractor has a `mention` and a `key` output, and
  N-1's sync write of an item that matches it, run in N-1's tree, derives the
  `mentions` link, defers no document and leaves the item's record `current` (skipped
  where N-1 runs no reference extractor);
- a worker turn N claimed lists `put_batch`; a base build that does not serve the op
  answers a batch 404, the answer on which the worker sends its turn's uploads by put,
  and stores the batch's document by put, and N stores the document's next revision in
  a batch (skipped where N-1 lists `put_batch` or serves no worker turn);
- `cost.summary` grouped by `model` on N books the ledger row of an op each build
  served, which named no model, under `''`, and splits a row written with
  `cost_by_model` into one row per model whose costs sum to the op's, counting the op
  once in `total_ops`; a base build reads that row too and counts it once;
- `cost.summary` grouped by `prompt_id` on N reads the row of an op N-1 served, which
  declared no turn, as the undeclared group `''`, and N lists the turn values in
  `group_by_values`; N-1 refuses the value with a 422 and its answers list none (skipped
  where N-1 serves the turn groupings);
- `cost.summary` with `measures` answers N's storage measure, and a base build that
  does not know the field serves the summary without it, names it in `ignored_args` and
  so makes the Python SDK raise `NotAppliedError`; grouped by `bot`, N answers and such a
  base build refuses the value with a 422 (a base build that knows both answers as N);
- `search.query` with `contains`, `match: "all"` and `uri_prefix` is served by N with the
  sections that cannot apply them skipped, and N names `phrase` in `ignored_args`,
  offering `contains`; a base build that does not know the filters serves every section,
  names them in `ignored_args`, so makes the Python SDK raise `NotAppliedError`, and
  still reads `phrase` where it declares it, naming it in `ignored_args` where it does
  not (a base build that knows them answers as N);
- `search.query` over a named set of namespaces with the document filters is served by
  N, which counts the name the caller cannot read in `namespaces_unread_count`; a base
  build that does not know them searches its default scope without the filters, names
  them in `ignored_args`, so makes the Python SDK raise `NotAppliedError`, and answers
  no count (a base build that knows them answers as N);
- `search.query` and `knowledge.search` with `recheck_permissions`, over HTTP and MCP's
  `loom_op`, are applied by N; a base build that does not know the field serves the hits
  as last synced and names it in `ignored_args`, so makes the Python SDK raise
  `NotAppliedError` (a base build that knows it answers as N);
- `knowledge.search` with `facets`, `facet_counts` and `facet_values` is refused by N
  with a 422 `unknown_facet` for a field no source in scope declares; a base build that
  does not know the fields answers without counts, names the three in `ignored_args`,
  and so makes the Python SDK raise `NotAppliedError` (a base build that knows them
  answers as N);
- `search.query` sent through N's Python SDK to N-1 with a field of N's stable-op vectors
  that N-1 names in `ignored_args` makes the SDK raise `NotAppliedError` naming it
  (skipped where N-1 names none);
- a client turn posted to N-1 with a prompt id is recorded and reads on N under the
  undeclared prompt `''`; N groups the turns by `prompt_id` and N-1 refuses the value
  with a 422 (where N-1 groups by it, the turn keeps its id);
- a source profile that declares unresolvable schemes is refused by N with a 503 and a
  30-second retry while N-1 serves, where N applies one that declares none, and by N-1
  with a 422 naming `profile.unresolvable_schemes`; once N-1 stops N stores it, and N-1,
  started again, reads the source (skipped where N-1 has the link target checks or
  applies no profile);
- `knowledge.source.list` with `unresolved` is applied by N: a report for the namespace
  admin, and `applied` naming the field for a writer; a base build that does not know
  the field answers the plain list and names it in `ignored_args`, so makes the Python
  SDK raise `NotAppliedError` (a base build that knows it answers as N);
- a build that boots on a ledger with migrations it does not carry logs the
  WARNING naming them;
- every asset a build's dashboard page names loads from a replica of the other
  build (needs npm);
- a `memory.record.write` sent with `if_record_version` to a base build that does not
  know the field is written there, which names it in `ignored_args`; N refuses the same
  stale version with a 409 naming the record's version (skipped where N-1 knows the
  field);
- after the cross-boot each build answers ready;
- each build answers `insights.query` on the analyst entities at N's version,
  and no logged statement text or error holds the scope key or its pads
  (both skipped where N-1 has no analysis plane);
- while N-1, which reads `loom.chunks.embedding`, serves, a document N adds stores
  each chunk's vector in `loom.chunks` as well as in its copy row, and once N-1 stops
  one N adds stores it in the copy row alone (rule 881; skipped where N-1 carries the
  rule's migration);
- with every process on `LOOM_BACKGROUND_WORKERS=auto`, exactly one process
  runs the workers, and it is N+1: its tree carries one no-op migration more,
  so N hands the lease over to it.

The rules these check are docs/architecture/rolling-upgrades.md. ClickHouse
runs in a throwaway container on its default config, so custom settings take
`SQL_`. `LOOM_CH_CONTAINER` gives the throwaway container an isolated name,
as in `dev/ci_start_clickhouse.sh`. The gate needs docker; without it, or `git`,
it skips with exit 0, or fails with `--require` (CI).

With `--schema-from-head` this checkout boots first on the empty ClickHouse and the
base build starts once, on the schema this checkout created: for a published base
build whose migrations the ClickHouse release under test refuses. That run checks
that the base build serves beside this checkout, not that it installs or that this
checkout migrates a schema the base build created.

    python scripts/gates/mixed_version.py [--base REV] [--schema-from-head] [--keep] [--require]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file: this checkout's server, not an installed one
    sys.path.insert(0, str(ROOT))

from server.core.instances import FLEET_CACHE_S  # noqa: E402
from server.core.sql_literal import sql_string  # noqa: E402
from server.insights.domain import analysis as boundary  # noqa: E402
from server.knowledge.domain import assigned_source  # noqa: E402
from server.knowledge.domain.search_order import UNSCORED_SOURCE  # noqa: E402
from server.knowledge.domain.sources import NAMESPACE_ACCESS  # noqa: E402

CH_IMAGE = os.environ.get("LOOM_CLICKHOUSE_IMAGE", "clickhouse/clickhouse-server:26.10.4.207")
CH_PASSWORD = "loomdev"
JWT_SECRET = "mixed-version-gate-secret-" + "0" * 32
SEALING_SECRET = "mixed-version-gate-sealing-root-" + "1" * 32
# How long the carrying processes may take to acknowledge a change of loom.memory's
# columns (server/core/rmt_carry.py `ACK_WAIT_S`).
CARRY_ACK_WAIT_S = 120.0
# The N+1 bundle: one line more in the entry module changes its hashed name.
NEXT_BUNDLE_LINE = '\nconsole.debug("mixed-version gate: the N+1 bundle");\n'
# How long a published asset or a settled lease may take to show.
SETTLE_S = 90.0
# How long a build may take to answer an op.
CALL_TIMEOUT_S = 60.0
# The most pages the links checks follow one read for: an item of 301 links, 50 a page.
LINK_PAGES_MAX = 12
# The most of a build's log a failed call prints.
LOGGED_MAX = 20000
# Where the record after a request's last one starts. uvicorn's `ERROR:` is left out:
# the traceback under it belongs to the request above.
_LOG_LINE = re.compile(r"^(?:\[req=|\d{4}-\d\d-\d\d |INFO:)", re.MULTILINE)
# How long a row link written or deleted beside a response may take to show.
LINK_WAIT_S = 30.0
# How long N may take to read a fleet without N-1 once N-1 has stopped: a stopping
# process writes its last beat as stopped, and N reads the list on its next beat (the
# default `instance_heartbeat_seconds` is 10); the live window (three beats) bounds it
# when that last beat is lost.
REOPEN_WAIT_S = 60.0
# A bot's PKCE pair for a consent link and its code (RFC 7636, appendix B).
PKCE_VERIFIER = "dBjftJeZ4CVP-mJ92K1a2wJ0q3pcgwKIAImQe3ORmTo"
PKCE_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
# How long past the refresh the revoke answers a build may take to read a revocation:
# one refresh's own time.
REVOCATION_WAIT_S = 10.0
# How long N may take to count a process that has just started serving: it beat once
# before it served, and N reads the list on its next beat.
BEAT_READ_S = 15.0
# How long a process may take to adopt an override of a setting: the default of
# `runtime_overrides_refresh_seconds`, which no build of the gate changes, and one
# refresh's own time.
OVERRIDE_WAIT_S = 15.0
# How long a person erasure N accepted may take to write its keep-out entries: its first
# step, which the saga runs as soon as the request is answered.
ENTRY_WAIT_S = 60.0
# The check docs/operations/upgrades.md runs before a rollback below the keep-out of
# upstream ids: above 0, no build before migration 296 may serve.
UID_ROLLBACK_CHECK = (
    "SELECT count() FROM loom.speaker_suppressions FINAL\n"
    "WHERE state = 'active' AND notEmpty(uid_sha256)"
)
# How long a process may take to read a row of loom.code_repos, and to ask the fleet
# again after it: the default of `code_repos_refresh_seconds`, which no build of the gate
# changes, and one read's own time.
REGISTRY_WAIT_S = 35.0
# One sealing step as a process of a build: `seal` refreshes the sealing root as a server
# of the build does (a build that seals by the fleet reads it then) and prints the value
# sealed; `open` prints what it opens to; `root` prints the root that opens it.
_SEALING = """
import asyncio, sys
from server.core import secrets_at_rest


async def refresh_root():
    try:
        from server.auth import sealing
    except ImportError:
        return
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        await sealing.refresh()
    finally:
        await ch.disconnect()


step, purpose, value = sys.argv[1:]
if step == "seal":
    asyncio.run(refresh_root())
    print(secrets_at_rest.seal(purpose, value))
elif step == "open":
    print(secrets_at_rest.unseal(purpose, value, warn=False))
else:
    print(secrets_at_rest.sealed_root(purpose, value))
"""
# A reference extractor whose match both mentions an entity and keys the chunk that
# holds it: a build before key outputs derives the mention and skips the key.
KEY_EXTRACTOR: dict[str, Any] = {
    "id": "error_codes",
    "pattern": r"\berror (?P<code>[0-9]{1,5})\b",
    "address": {"template": "error:{code}", "context": "none"},
    "output": [
        {"type": "mention", "entity_kind": "error_code", "capture": "code"},
        {"type": "key", "kind": "error_code", "capture": "code"},
    ],
}
# One item written in a build's own tree as its sync worker writes one, through the
# store helper of that tree's tests, which waits for the work the write left (its
# derive among it). Arguments: org, namespace, source name, address, text. Prints
# whether it wrote and the documents whose links its derive deferred, which
# `loom_links_derive_deferred_total` counts.
SYNC_WRITE = """
import asyncio, json, sys
from datetime import UTC, datetime
from server.code.app.index.repo_registry import read_registry_or_exit
from server.knowledge.app import item_links_write, source_sync
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources
from server.memory.domain.provenance import pipeline_actor
from server.wiring import wire
from tests.integration._in_process import stores

org, namespace, name, uri, text = sys.argv[1:]
deferred = []
item_links_write.record_links_deferred = deferred.append
wire()  # as a server does at import: the write's inserts stamp rows through its seams


async def main():
    async with stores():
        await read_registry_or_exit("sync_write")
        src = await sources.get_source(org, namespace, name)
        changed = datetime.now(UTC).replace(microsecond=0).isoformat()
        item = {"id": uri.rsplit("/", 1)[-1], "name": "Ticket", "modifiedTime": changed}
        with pipeline_actor(SYNC_WORKER_ACTOR):
            wrote = await source_sync.write_document(src, item, uri, text, ingested_format="")
    print(json.dumps({"wrote": wrote, "deferred": sum(deferred)}))


asyncio.run(main())
"""


def stored_event_columns(table: boundary.Table) -> str:
    """Event view `table`'s columns, each as text, read from `loom.agent_events`: what the
    view answers for an unmarked (ordinary) row, whose `args` and `success` the view does
    not mask. A column the view computes from the row is read through the view's own
    expression, since the table does not store it."""
    derived = boundary.DERIVED_EVENT_COLUMNS
    return ", ".join(f"toString({derived.get(c.name, c.name)})" for c in table.columns)


# How long a grant change may take to bind a build that did not make it: its next poll
# of the grant watermark, or a grant cache TTL, and a read.
GRANT_WAIT_S = 60.0


_PORTS: list[int] = []


def _free_port() -> int:
    if _PORTS:
        return _PORTS.pop(0)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _skip(why: str, *, required: bool) -> int:
    if required:
        print(f"mixed-version gate cannot run: {why}")
        return 1
    print(f"mixed-version gate skipped: {why}")
    return 0


def clickhouse_run_args(name: str, port: int) -> list[str]:
    """`docker run` for a throwaway ClickHouse named `name` on host port `port`, up to
    the image: the caller appends its own options, then the image."""
    cfg = ROOT / "deploy" / "clickhouse-config"
    mounts = [
        (ROOT / "deploy" / "lemmagen3", "/var/lib/clickhouse/lemmagen3"),
        (cfg / "lemmatizers.xml", "/etc/clickhouse-server/config.d/lemmatizers.xml"),
        (cfg / "nlp_user_settings.xml", "/etc/clickhouse-server/users.d/nlp_user_settings.xml"),
        (cfg / "keeper.xml", "/etc/clickhouse-server/config.d/keeper.xml"),
    ]
    cmd = ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8123"]
    cmd += ["-e", "CLICKHOUSE_DB=loom", "-e", "CLICKHOUSE_USER=loom"]
    cmd += [
        "-e",
        f"CLICKHOUSE_PASSWORD={CH_PASSWORD}",
        "-e",
        "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1",
    ]
    cmd += ["--ulimit", "nofile=262144:262144"]
    for src, dst in mounts:
        cmd += ["-v", f"{src}:{dst}:ro"]
    return cmd


def wait_clickhouse(port: int) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        with contextlib.suppress(httpx.HTTPError):
            if httpx.get(f"http://127.0.0.1:{port}/ping", timeout=2).status_code == 200:
                return
        time.sleep(1)
    raise RuntimeError("ClickHouse did not start")


@contextlib.contextmanager
def clickhouse(keep: bool, *, run_options: tuple[str, ...] = (), name: str = "") -> Iterator[int]:
    port = _free_port()
    name = name or os.environ.get("LOOM_CH_CONTAINER") or f"loom-mixed-{os.getpid()}"
    cmd = clickhouse_run_args(name, port)
    subprocess.run([*cmd, *run_options, CH_IMAGE], check=True, capture_output=True)
    try:
        wait_clickhouse(port)
        yield port
    finally:
        if not keep:
            # `-v`: the image declares its data directory as an anonymous volume.
            subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)


def sql(
    port: int,
    query: str,
    params: dict[str, str] | None = None,
    settings: dict[str, Any] | None = None,
) -> str:
    """`query`'s answer; `params` bind its `{name:Type}` placeholders. A
    setting that changes how the statement is logged goes with the request,
    since in a SETTINGS clause it does not cut the statement's own text."""
    bound = {f"param_{k}": v for k, v in (params or {}).items()}
    r = httpx.post(
        f"http://127.0.0.1:{port}/",
        params={"user": "loom", "password": CH_PASSWORD, **bound, **(settings or {})},
        content=query.encode(),
        timeout=60,
    )
    if r.status_code != 200:
        raise RuntimeError(f"ClickHouse: {r.text[:400]}")
    return r.text.strip()


def worktree_copy(into: Path) -> Path:
    """This checkout's files, tracked and untracked (not ignored), uncommitted edits included."""
    names = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard", "-z"],
        check=True,
        capture_output=True,
    ).stdout.split(b"\0")
    for name in filter(None, names):
        src = ROOT / name.decode()
        if src.is_file():
            dst = into / name.decode()
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    return into


def add_noop_migration(tree: Path) -> str:
    """One migration more than `tree` carries, so it boots with a higher
    schema_version, as N+1 would."""
    migrations = tree / "schemas" / "migrations"
    last = max(int(f.name[:3]) for f in migrations.glob("[0-9][0-9][0-9]_*.sql"))
    name = f"{last + 1:03d}_mixed_version_gate.sql"
    (migrations / name).write_text(
        "-- The mixed-version gate's N+1: no schema change.\nSELECT 1;\n"
    )
    return name


def build_frontend(tree: Path, *, node_modules: Path | None = None) -> bool:
    """`frontend/dist` for a tree that has none; False without npm."""
    front = tree / "frontend"
    if (front / "dist" / "index.html").exists():
        return True
    if not shutil.which("npm") or not (front / "package.json").exists():
        return False
    if not (front / "node_modules").exists():
        if node_modules is not None and node_modules.exists():
            (front / "node_modules").symlink_to(node_modules)
        else:
            subprocess.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=front, check=True)
    subprocess.run(["npm", "run", "build"], cwd=front, check=True, capture_output=True)
    return True


def base_tree(rev: str, into: Path) -> Path:
    into.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(ROOT), "archive", rev], check=True, capture_output=True
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(into)], input=archive, check=True)
    return into


class Server:
    """One Loom process of one build; `restart` keeps its port."""

    def __init__(self, name: str, tree: Path, ch_port: int, logs: Path) -> None:
        self.name, self.tree, self.ch_port = name, tree, ch_port
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = logs / f"{name}.log"
        self.proc: subprocess.Popen[bytes] | None = None
        self.workers = "off"
        # When the process last answered healthy: it beat once before it served.
        self.serving_since = 0.0

    def env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("LOOM_")}
        env.update(
            PYTHONPATH=str(self.tree),
            # No dotenv file: the head build runs in the checkout, whose `.env` would set
            # its embedder's width apart from the other build's.
            LOOM_ENV_FILE="",
            LOOM_CH_HOST="127.0.0.1",
            LOOM_CH_PORT=str(self.ch_port),
            LOOM_CH_USER="loom",
            LOOM_CH_PASSWORD=CH_PASSWORD,
            LOOM_CH_SECURE="false",
            LOOM_AUTH_REQUIRED="true",
            LOOM_OAUTH_ENABLED="true",  # a sign-in on every build, so they answer each other's
            LOOM_JWT_SECRET=JWT_SECRET,
            LOOM_SEALING_SECRET=SEALING_SECRET,
            LOOM_EMBEDDING_MODEL="fake-ngram-1024",
            LOOM_LLM_PROVIDER="fake",
            # The assistant on its offline provider, which calls no model.
            LOOM_ASSISTANT_ENABLED="true",
            LOOM_ASSISTANT_PROVIDER="fake",
            LOOM_BACKGROUND_WORKERS=self.workers,
            # The analysis probe's refused reads, which the gate searches the logs for.
            LOOM_CH_ANALYSIS_PROBE_INTERVAL_S="5",
            LOOM_LATENCY_BUDGET_MULTIPLIER="10",
            # Low enough that the fake embedder judges the two region facts close.
            LOOM_CONFLICT_THRESHOLD="0.5",
            LOOM_OTEL_ENABLED="false",
            LOOM_INSTANCE_LABEL=f"ci:mixed-version-{self.name}",
        )
        if self.workers != "off":
            env["LOOM_DEPLOYMENT"] = "1"  # one shared lease, not one per instance label
        return env

    def start(self) -> None:
        out = self.log.open("ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "server.main:app"]
            + ["--host", "127.0.0.1", "--port", str(self.port)],
            cwd=self.tree,
            env=self.env(),
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # its workers child stops with it
        )
        deadline = time.monotonic() + 600  # an empty database replays the journal
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.name} exited at boot:\n{self.tail()}")
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(f"{self.url}/v1/health", timeout=2).status_code == 200:
                    self.serving_since = time.monotonic()
                    return
            time.sleep(1)
        raise RuntimeError(f"{self.name} never became healthy:\n{self.tail()}")

    def ready(self) -> tuple[bool, list[str]]:
        """Whether `/v1/health/ready` answers 200 within SETTLE_S, and the
        checks that failed last."""
        deadline = time.monotonic() + SETTLE_S
        failing: list[str] = []
        while True:
            with contextlib.suppress(httpx.HTTPError, ValueError):
                r = httpx.get(f"{self.url}/v1/health/ready", timeout=10)
                if r.status_code == 200:
                    return True, []
                failing = list(r.json().get("failing") or [r.status_code])
            if time.monotonic() > deadline:
                return False, failing
            time.sleep(2)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(30)
        if self.proc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
        self.proc = None

    def restart(self) -> None:
        self.stop()
        self.start()

    def tail(self, n: int = 6000) -> str:
        return self.log.read_text(errors="replace")[-n:] if self.log.exists() else ""

    def logged(self, request_id: str) -> str:
        """What this build logged for `request_id`, through the traceback under its
        last line; the end of the log when it logged nothing for it."""
        text = self.log.read_text(errors="replace") if self.log.exists() else ""
        first, last = text.find(request_id), text.rfind(request_id)
        if first < 0:
            return self.tail()
        start = text.rfind("\n", 0, first) + 1
        end = text.find("\n", last)
        after = _LOG_LINE.search(text, end + 1) if end >= 0 else None
        return text[start : after.start() if after else len(text)][-LOGGED_MAX:]

    def call(
        self, token: str, op: str, body: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """The op's answer; `headers` are sent beside the token (`X-Loom-Run-Id`). A
        build that answers 5xx or not at all fails the call with what it logged for the
        request: the reply names only the request id."""
        request_id = uuid.uuid4().hex
        sent = {**(headers or {}), "Authorization": f"Bearer {token}", "X-Request-Id": request_id}
        try:
            r = httpx.post(f"{self.url}/v1/{op}", json=body, headers=sent, timeout=CALL_TIMEOUT_S)
        except httpx.TimeoutException as e:
            raise AssertionError(
                f"{self.name} {op}: no answer in {CALL_TIMEOUT_S:.0f} s\n{self.logged(request_id)}"
            ) from e
        if r.status_code >= 500:
            raise AssertionError(
                f"{self.name} {op}: {r.status_code} {r.text[:400]}\n{self.logged(request_id)}"
            )
        if r.status_code != 200:
            raise AssertionError(f"{self.name} {op}: {r.status_code} {r.text[:400]}")
        return dict(r.json())

    def mcp(
        self, token: str, method: str, params: dict[str, Any], toolset: str = "all"
    ) -> dict[str, Any]:
        """The `result` of one JSON-RPC request on `/mcp?toolset=...`, sent with a fresh
        `Mcp-Session-Id` as an MCP client's request after its `initialize`."""
        sent = {
            "Authorization": f"Bearer {token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            r = httpx.post(
                f"{self.url}/mcp",
                params={"toolset": toolset},
                json=body,
                headers=sent,
                timeout=CALL_TIMEOUT_S,
            )
        except httpx.TimeoutException as e:
            raise AssertionError(
                f"{self.name} {method}: no answer in {CALL_TIMEOUT_S:.0f} s"
            ) from e
        if r.status_code != 200 or "result" not in r.json():
            raise AssertionError(f"{self.name} {method}: {r.status_code} {r.text[:400]}")
        return dict(r.json()["result"])

    def page_assets(self) -> list[str]:
        """The `/assets/...` files this replica's dashboard page names."""
        page = httpx.get(f"{self.url}/", timeout=30).text
        return sorted(set(re.findall(r'(?:src|href)="(/assets/[^"]+)"', page)))

    def leader(self) -> tuple[bool, str]:
        r = httpx.get(f"{self.url}/v1/health", params={"include": "workers"}, timeout=10)
        lease = dict(r.json().get("workers_leader") or {})
        reason = str(lease.get("reason") or "")
        return bool(lease.get("held")) and reason.startswith("holds "), reason


class LinkGateWorld:
    """The documents and links of the links checks, in a namespace of their own: a hub
    item of 301 links (300 it states, every third a lead, a minute apart, and its fix's),
    and an issue, the change that fixes it and two backports of the change."""

    namespace = "mixed-links"
    hub = "kb://boards/release.md"
    issue, fix = "kb://issues/101.md", "kb://changes/7.md"
    backports = ("kb://changes/8.md", "kb://changes/9.md")
    leaves = tuple(f"kb://tasks/{i:03d}.md" for i in range(300))

    def __init__(self, org: str) -> None:
        self.org = org
        self.scope = {"org": org, "namespace": self.namespace}
        self.token = mint(org, self.namespace)
        self.at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=1)

    def documents(self) -> dict[str, Any]:
        """The `knowledge.bulk_add` of every item."""
        uris = [self.hub, self.issue, self.fix, *self.backports, *self.leaves]
        entries = [{"source_uri": u, "title": u, "content": f"A note of {u}."} for u in uris]
        return {**self.scope, "entries": entries}

    def _links(self) -> list[tuple[str, str, datetime, bool]]:
        """Each link as `(owner, target, asserted at, strong)`."""
        plain = [(self.fix, self.issue), (self.fix, self.hub)]
        plain += [(b, self.fix) for b in self.backports]
        out = [(owner, target, self.at, True) for owner, target in plain]
        for i, leaf in enumerate(self.leaves):
            out.append((self.hub, leaf, self.at + timedelta(minutes=i + 1), i % 3 != 0))
        return out

    def link_rows(self) -> list[dict[str, Any]]:
        """Every link's row of `loom.item_links`, as the link writer builds it, each time
        naive UTC as ClickHouse reads a JSON row's."""
        from server.knowledge.domain.item_links import (
            STATED_ASSERTER,
            Authority,
            Basis,
            ItemRef,
            LinkAssertion,
            Writer,
        )
        from server.knowledge.store.item_links import link_row

        writer = Writer(actor="human:gate", source_class="derived", user_id="gate")
        rows = []
        for version, (owner, target, at, strong) in enumerate(self._links(), 1):
            authority = Authority.STRONG if strong else Authority.LEAD
            a = LinkAssertion("references", owner, target, Basis.STATED, authority, STATED_ASSERTER)
            item = ItemRef(self.org, self.namespace, owner, 1)
            rows.append(link_row(item, a, writer, asserted_at=at, version=version))
        return rows

    def hub_order(self) -> list[tuple[str, str]]:
        """The hub's links as a read serves them, strong before lead, newest first: each
        one's other end and authority."""
        mine = [
            (target if owner == self.hub else owner, at, strong)
            for owner, target, at, strong in self._links()
            if self.hub in (owner, target)
        ]
        mine.sort(key=lambda m: (not m[2], -m[1].timestamp()))
        return [(other, "strong" if strong else "lead") for other, _, strong in mine]


def _hops(answer: dict[str, Any]) -> dict[str, int]:
    """Each node of an answer's graph and the hop it was reached at."""
    return {n["address"]: n["hop"] for n in (answer.get("graph") or {}).get("nodes") or []}


class StoreRows:
    """The gate's ClickHouse as a store's row writer reaches it: the rows are inserted
    as the writer built them."""

    def __init__(self, port: int) -> None:
        self.port = port

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        lines = "\n".join(json.dumps(row, default=str) for row in rows)
        sql(self.port, f"INSERT INTO {table} FORMAT JSONEachRow\n{lines}")


def mint(
    org: str,
    ns: str,
    role: str | list[str] = "admin",
    subject: str = "sa:mixed-version",
    person: bool = False,
    bot_flags: dict[str, Any] | None = None,
    session_id: str | None = None,
    parents: list[str] | None = None,
    first_party: bool = False,
    also: tuple[str, ...] = (),
) -> str:
    """A token every build verifies, with one role or a list; `person`: a person's, which
    the admin routes that make lasting credentials require; `bot_flags`: the flags a bot's
    row gives its token; `session_id`: the sign-in session it comes from, which a person's
    own ops require; `parents`: the ids whose revocation ends it; `first_party`: a sign-in
    at Loom's own page, which a person's approval of a bot requires; `also`: namespaces it
    reaches beside `ns`."""
    os.environ.setdefault("LOOM_JWT_SECRET", JWT_SECRET)
    import jwt

    from server.auth.jwt import mint_token

    raw = mint_token(
        subject=subject,
        org=org,
        namespaces=[ns, *also],
        roles=[role] if isinstance(role, str) else role,
        ttl_seconds=3600,
        secret=JWT_SECRET,
        is_service_account=not person,
        bot_flags=bot_flags,
        session_id=session_id,
        parents=parents,
        first_party=first_party,
    )
    # Signed as kid `default` (the root secret), which every build verifies.
    claims = jwt.decode(raw, JWT_SECRET, algorithms=["HS256"], options={"verify_aud": False})
    return jwt.encode(claims, JWT_SECRET, algorithm="HS256", headers={"kid": "default"})


def _no_such_op(refusal: AssertionError, op: str) -> bool:
    """Whether a build refused `op` with 404, as a build with no such op does. Read from
    the status `Server.call` writes first, not from the body or the log lines after it."""
    return f"{op}: 404 " in str(refusal).partition("\n")[0].partition("{")[0]


def _hits_at(answer: dict[str, Any], path: str) -> list[Any]:
    """The hits `answer` holds at the dotted `path`: none where it holds no list."""
    value: Any = answer
    for key in path.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, list) else []


def _page_chunks(answer: dict[str, Any], path: str) -> list[tuple[str, int]]:
    """Each hit's `(source_uri, chunk_idx)` in order: the check's documents share a
    namespace, and scores can differ by build."""
    return [(hit["source_uri"], hit["chunk_idx"]) for hit in _hits_at(answer, path)]


def _on_query(detail: dict[str, Any] | None) -> bool:
    """Whether the 422 `detail` lists an error of the field `query`."""
    return detail is not None and any(
        error.get("loc") == ["query"] for error in detail.get("errors") or []
    )


def _answers_past_time(answer: dict[str, Any]) -> bool:
    """Whether `answer` carries a past-time coverage block, one whose `clock` is set, as
    the SDKs check: some ops answer a present-time block on every request."""
    return isinstance((answer.get("coverage") or {}).get("clock"), str)


def outline_resumes(tree: Path) -> bool:
    """Whether the build at `tree` serves `knowledge.outline` from a position: its outline
    input takes the resume fields, whatever other bases it has."""
    models = tree / "server" / "knowledge" / "api" / "models_knowledge.py"
    return models.is_file() and bool(
        re.search(r"class KnowledgeOutlineInput\([^)]*\bReplyResume\b", models.read_text())
    )


class Scenario:
    """The checks, each run in both directions between the two builds."""

    def __init__(self, old: Server, new: Server, nxt: Server, ch_port: int) -> None:
        self.builds = {"N-1": old, "N": new}
        self.new = new
        self.next = nxt
        self.ch_port = ch_port
        self.org = f"mixed-{uuid.uuid4().hex[:8]}"
        self.ident = {"org": self.org, "namespace": "mixed", "agent": "gate"}
        self.token = mint(self.org, "mixed")
        self.failures: list[str] = []

    def check(self, cond: bool, what: str) -> None:
        print(("  ok    " if cond else "  FAIL  ") + what)
        if not cond:
            self.failures.append(what)

    def call(
        self, build: str, op: str, body: dict[str, Any], token: str | None = None
    ) -> dict[str, Any]:
        return self.builds[build].call(token or self.token, op, body)

    def get(self, build: str, key: str) -> dict[str, Any]:
        out = self.call(build, "memory.get", {**self.ident, "memory_key": key})
        return dict(out.get("memory") or out)

    def run_all(self) -> list[str]:
        self.all_ready()
        ids = self.memories_read_across()
        self.absence_precondition_across()
        self.past_time_get_across()
        self.past_time_list_across()
        self.past_time_search_across()
        self.past_time_skills_across()
        self.past_time_documents_across()
        self.passage_receipts_across()
        self.receipt_columns_across()
        self.reported_versions_across()
        self.base_restore_read_at_a_time()
        self.memory_changes_across()
        self.memory_amend_across()
        self.keyed_update_across()
        self.held_capture_across()
        self.capture_offer_across()
        self.record_version_across()
        self.schema_checks_wait_for_the_fleet()
        self.archive_import_waits_for_the_fleet()
        self.archive_confirm_waits_for_its_fields()
        self.recording_scope_waits_for_the_fleet()
        self.answer_feedback_waits_for_the_fleet()
        self.egress_enforce_waits_for_the_fleet()
        self.egress_implicit_off_waits_for_the_fleet()
        self.document_bound_waits_for_the_fleet()
        self.provenance_waits_for_the_fleet()
        self.delete_version_withdrawal_across()
        self.required_receipts_wait_for_the_fleet()
        self.sealed_values_across()
        self.access_lists_wait_for_the_fleet()
        self.receipt_reads_wait_for_the_fleet()
        self.evidence_pack_waits_for_the_fleet()
        self.assigned_retention_waits_for_the_fleet()
        self.bot_rows_across()
        self.flagged_bots_wait_for_the_fleet()
        self.person_sources_wait_for_the_fleet()
        self.bot_quota_across()
        self.delegation_waits_for_the_fleet()
        self.delegation_list_across()
        self.consent_revoke_across()
        self.branch_inheritance_waits_for_the_fleet()
        self.reads_as_across()
        self.run_reads_wait_for_the_fleet()
        self.entity_address_decisions_wait_for_the_fleet()
        self.live_bindings_wait_for_the_fleet()
        self.tracker_store_switch_across()
        self.grant_field_classes_across()
        self.audience_across()
        self.audience_required_bots_wait_for_the_fleet()
        self.group_consent_across()
        self.consent_audiences_wait_for_the_fleet()
        self.labelled_rows_across()
        self.labelled_row_stays_hidden()
        self.labelled_blocks_wait_for_the_fleet()
        self.default_label_across()
        self.answer_sets_across()
        self.workstream_briefs_across()
        self.relation_fields_across()
        self.entity_types_across()
        self.vocabulary_fields_across()
        self.seed_layers_wait_for_the_fleet()
        self.ontology_files_across()
        self.branch_access_across()
        self.repo_audience_across()
        self.profile_extractors_across()
        self.github_pulls_across()
        self.lifecycle_across()
        self.link_target_checks_across()
        self.unresolved_report_across()
        self.derived_relations_across()
        self.findings_across()
        self.person_grouping_waits_for_the_fleet()
        self.answer_defaults_across()
        self.check_evidence_across()
        self.review_without_revision_across()
        self.facets_dataset_across()
        for a, b in (("N", "N-1"), ("N-1", "N")):
            self.run_completes_across(a, b)
            self.verdict_survives(a, b)
        self.unknown_column_survives(ids)
        self.labels_survive_across(ids["N"])
        self.live_selection_across()
        self.glossary_across()
        self.search_rerank_across()
        self.search_by_date_across()
        self.search_cursor_across()
        self.listing_filters_across()
        self.parked_pages_across()
        self.catalog_cursor_across()
        self.continuation_across()
        self.context_listing_across()
        self.fetch_items_across()
        self.fetch_fresh_across()
        self.links_across()
        self.catalog_section_across()
        self.entity_address_across()
        self.guarded_writes_across()
        self.publication_across()
        self.stored_length_across()
        self.windows_across()
        self.vector_methods_across()
        self.decision_schema_across()
        self.decision_people_across()
        self.withheld_copy_across()
        self.private_channels_across()
        self.assignment_preview_unknown_to_base()
        self.labelled_outputs_unknown_to_base()
        self.revoke_dry_run_across()
        self.one_document_remove_on_the_base()
        self.removal_lapse_across()
        self.public_grant_across()
        self.link_check_across()
        self.qualification_across()
        self.declared_contract_across()
        self.table_contract_across()
        self.access_probe_across()
        self.put_dates_across()
        self.link_pattern_across()
        self.revision_turn_across()
        self.key_outputs_across()
        self.put_batch_across()
        self.api_version_hold_across()
        self.links_by_fact_maintained()
        self.cost_by_model_across()
        self.cost_turns_across()
        self.cost_measures_across()
        self.literal_filters_across()
        self.search_filters_across()
        self.named_namespaces_across()
        self.recheck_across()
        self.write_labels_across()
        self.facets_across()
        self.source_tier_across()
        self.live_tier_across()
        self.unfurl_option_across()
        self.unfurl_sections_across()
        self.pinned_fields_across()
        self.agent_turn_prompts_across()
        self.newer_ledger_warns()
        self.analysis_across()
        self.sign_in_across()
        self.dashboard_loads_across()
        self.shared_history_across()
        self.chunk_vectors_wait_for_the_fleet()
        self.one_leader()
        return self.failures

    def all_ready(self) -> None:
        for label, srv in {**self.builds, "N+1": self.next}.items():
            ok, failing = srv.ready()
            self.check(
                ok,
                f"{label} answers ready after the cross-boot"
                + (f" ({failing})" if failing else ""),
            )

    def memories_read_across(self) -> dict[str, str]:
        ids = {}
        for label in self.builds:
            body = {**self.ident, "memory_key": f"facts/{label}", "value": f"by {label}"}
            ids[label] = str(self.call(label, "memory.set", body)["memory_id"])
        for label, other in (("N", "N-1"), ("N-1", "N")):
            got = self.get(label, f"facts/{other}")
            self.check(got.get("value") == f"by {other}", f"{label} reads what {other} wrote")
        return ids

    def shared_history_across(self) -> None:
        """A promote by each build, and a demote by N-1, are in the history of shared
        copies: the view copies a row whichever build inserted it. After each write N
        states where the history of the namespace's shared copies starts and lists no
        gap of them with a count: a copy whose row the history did not receive is
        counted as written before it, and a key whose demote it did not receive as
        still arriving."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        # Each build promotes a fact on its own subject: a promote refuses a text the conflict
        # threshold judges close to a shared copy under another key, as `by N` is to `by N-1`.
        facts = {
            "N-1": "The harbour pilot boards at the outer buoy.",
            "N": "Invoices are archived after seven years.",
        }

        def held(what: str) -> None:
            block = self.call("N", "namespace.history_coverage", scope).get("coverage") or {}
            dated = [
                k
                for k in block.get("kinds") or []
                if k.get("kind") == "shared" and k.get("retained_from")
            ]
            counted = [
                g for g in block.get("gaps") or [] if g.get("kind") == "shared" and g.get("count")
            ]
            self.check(bool(dated) and not counted, f"the history of shared copies holds {what}")

        for label in self.builds:
            fact = {**self.ident, "memory_key": f"shared/{label}"}
            self.call(label, "memory.set", {**fact, "value": facts[label]})
            self.call(label, "memory.promote", fact)
            held(f"the copy {label} promoted")
        demoted = self.call("N-1", "memory.demote", {**scope, "memory_key": "shared/N-1"})
        self.check(demoted.get("demoted") is True, "N-1 demotes the copy it promoted")
        held("the demote by N-1")

    def past_time_get_across(self) -> None:
        """A read at another time on each build. N answers from the key's history with a
        verdict and a `coverage` block. A base build that has no `known_as_of` serves
        today's row, names the field in `ignored_args` and returns no `coverage`, which
        is how a caller tells that the time asked was not answered."""
        asked = datetime.now(UTC) - timedelta(seconds=1)
        body = {**self.ident, "memory_key": "facts/N", "known_as_of": asked.isoformat()}
        new = self.call("N", "memory.get", body)
        self.check(
            isinstance(new.get("coverage"), dict) and bool(new.get("verdict")),
            "N answers a read at another time with a verdict and a coverage block",
        )
        old = self.call("N-1", "memory.get", body)
        if "coverage" in old:
            self.check(bool(old.get("verdict")), "N-1 answers a read at another time as N does")
            return
        self.check(
            "known_as_of" in (old.get("ignored_args") or []),
            "N-1 names the time field it did not apply in ignored_args",
        )
        self.check(
            old.get("value") == "by N" and "verdict" not in old,
            "N-1 serves today's row for a read at another time, with no coverage",
        )

    def past_time_skills_across(self) -> None:
        """A skill and a guide read at another time on each build. N answers with a
        `coverage` block, for a skill and a guide that do not exist too. A base build
        that reads neither at a time refuses `known_as_of` or names it in `ignored_args`,
        and returns no `coverage`, which is how a caller tells that the time asked was
        not answered. A base build with no such op answers 404, which a caller reads as
        no answer."""
        asked = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        reads = (("skill.get", {"name": "mixed-version-notes"}), ("namespace.guide_get", {}))
        for op, named in reads:
            body = {**scope, **named, "known_as_of": asked}
            new = self.call("N", op, body)
            self.check(
                isinstance(new.get("coverage"), dict),
                f"N answers {op} with known_as_of with a coverage block",
            )
            try:
                old = self.call("N-1", op, body)
            except AssertionError as refusal:
                absent = _no_such_op(refusal, op)
                self.check(
                    absent or "PAST_TIME_UNSUPPORTED" in str(refusal),
                    f"N-1 answers a {op} it does not have as 404"
                    if absent
                    else f"N-1 refuses {op} with known_as_of only as a time field it cannot read",
                )
                continue
            if isinstance(old.get("coverage"), dict):
                continue
            self.check(
                "known_as_of" in (old.get("ignored_args") or []),
                f"N-1 answers {op} with known_as_of with no coverage and names the field",
            )

    def past_time_documents_across(self) -> None:
        """A document read and a document search at another time on each build. N answers
        with its block: `history_coverage` on `knowledge.get`, whose `coverage` says how
        much of the text came back, and `coverage` on `knowledge.search`. A base build
        that reads only today's documents refuses `known_as_of` or names it in
        `ignored_args`, and returns no block, which is how a caller tells that the time
        asked was not answered."""
        asked = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        reads = (
            ("knowledge.get", {"source_uri": "doc://mixed-version-notes"}, "history_coverage"),
            ("knowledge.search", {"query": "by N"}, "coverage"),
        )
        for op, named, block in reads:
            body = {**scope, **named, "known_as_of": asked}
            new = self.call("N", op, body)
            self.check(
                isinstance(new.get(block), dict),
                f"N answers {op} with known_as_of with a {block} block",
            )
            try:
                old = self.call("N-1", op, body)
            except AssertionError as refusal:
                self.check(
                    "PAST_TIME_UNSUPPORTED" in str(refusal),
                    f"N-1 refuses {op} with known_as_of only as a time field it cannot read",
                )
                continue
            if isinstance(old.get(block), dict):
                continue
            self.check(
                "known_as_of" in (old.get("ignored_args") or []),
                f"N-1 answers {op} with known_as_of with no {block} and names the field",
            )

    def receipts_beside_base(self) -> bool:
        """Whether N writes read receipts while N-1 serves: N waits until every live
        replica runs the migration that creates the private receipt store, which an
        older replica's erasure does not reach (`read_receipts.MIGRATION_V2`)."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        return any(migrations.glob("*_read_receipts_private.sql"))

    def receipt_columns_across(self) -> None:
        """One memory read by each build while both serve, each its own key. N-1
        writes its receipt with its own columns, and the reader, source and leg columns
        N added read at their defaults, with one stored `receipt_id` however often it is
        read. N writes no receipt, private or not, while an N-1 without the private
        store serves (rule 478): that N-1's user erasure matches no `person` or
        `audience`, so N writes no row only those name. Once that N-1 stops, the next
        read N serves writes its receipt, and N-1 starts again for the cases after this
        one. A base build without the receipt table writes none either; one with the
        private store and N each write their own, and the defaults and the reopening
        are not checked."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        recorded = any(migrations.glob("*_read_receipts.sql"))
        beside = self.receipts_beside_base()
        keys = {label: f"facts/receipt-columns-{label.lower()}" for label in ("N", "N-1")}
        # Two values far apart: a second write of the same fact is merged into the first
        # key, which leaves the second key with no row to read.
        values = {
            "N": f"the north stairwell holds {uuid.uuid4().hex[:8]} folding chairs",
            "N-1": f"invoices from {uuid.uuid4().hex[:8]} are filed every quarter",
        }
        for label, key in keys.items():
            self.call("N", "memory.set", {**self.ident, "memory_key": key, "value": values[label]})
            found = self.call(label, "memory.get", {**self.ident, "memory_key": key})
            self.check(bool(found.get("found")), f"{label} reads the memory N wrote for it")
        columns = (
            "SELECT person, toString(bot) AS bot, toString(leg) AS leg,"
            " toString(credential_mode) AS credential_mode, op_digest, source_id,"
            " toString(rows) AS rows, toString(bytes) AS bytes,"
            " toString(length(audience)) AS audience, toString(receipt_id) AS receipt_id"
        )
        where = "WHERE org = {org:String} AND item_key = {key:String}"

        def rows(label: str, table: str = "loom.read_receipts") -> list[dict[str, Any]]:
            query = f"{columns} FROM {table} {where} ORDER BY receipt_id FORMAT JSONEachRow"
            out = sql(self.ch_port, query, {"org": self.org, "key": keys[label]})
            return [json.loads(line) for line in out.splitlines() if line.strip()]

        deadline = time.monotonic() + LINK_WAIT_S
        while recorded and not rows("N-1") and time.monotonic() < deadline:
            time.sleep(0.5)
        time.sleep(2)  # past the batch's half second: a receipt N queued would be written
        first, again = rows("N-1"), rows("N-1")
        self.check(len(first) == int(recorded), "N-1 writes its own receipt")
        written = len(rows("N")) + len(rows("N", "loom.read_receipts_private"))
        self.check(
            written == int(beside),
            "N writes its receipt beside N-1"
            if beside
            else "N writes no receipt, private or not, while N-1 serves",
        )
        self.check(
            [r["receipt_id"] for r in first] == [r["receipt_id"] for r in again],
            "a receipt N-1 wrote has one receipt_id however often it is read",
        )
        if beside:
            return
        defaults = {
            "person": "",
            "bot": "",
            "leg": "indexed",
            "credential_mode": "",
            "op_digest": "",
            "source_id": "",
            "rows": "0",
            "bytes": "0",
            "audience": "0",
        }
        self.check(
            all({k: r[k] for k in defaults} == defaults for r in first),
            "N-1's receipt reads N's columns at their defaults",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            while not rows("N") and time.monotonic() < deadline:
                self.call("N", "memory.get", {**self.ident, "memory_key": keys["N"]})
                time.sleep(2)  # past the batch's half second
            self.check(bool(rows("N")), "N writes its receipt once N-1 has stopped")
        finally:
            base.start()

    def passage_receipts_across(self) -> None:
        """One document and one memory that match a question; the same `context.pack`
        with documents and the same `memory.ask`, served by each build under its own
        run. N receipts the passage each answer shows, so `run.reliance` lists the
        document under N's runs, and the base build reads that row as N does. A base
        build without passage receipts writes its answer's memory row alone: once that
        row is listed, its run names no document. A base build that writes them lists
        the document as N does. A base build without the private receipt store cannot
        erase every receipt N writes, so N writes none while it serves
        (`server/memory/app/read_receipts.py`): what N's runs list is skipped, and
        without the receipt table what any run lists."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        text = f"the gate keeps {uuid.uuid4().hex[:8]} spare gaskets in the east locker"
        uri, key = "doc://mixed-version-gaskets", "facts/gaskets"
        self.call("N", "knowledge.add", {**scope, "content": text, "source_uri": uri})
        # Waits for the vector the reads below find the memory by.
        fact = {**self.ident, "memory_key": key, "value": text, "wait_for_verdict": True}
        self.call("N", "memory.set", fact)
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        recorded = any(migrations.glob("*_read_receipts.sql"))
        beside = self.receipts_beside_base()
        receipts = self.builds["N-1"].tree / "server" / "memory" / "app" / "read_receipts.py"
        base_writes = recorded and "def ask_items(" in receipts.read_text()
        if not recorded:
            print("  skip  run.reliance: N writes no receipt while N-1 has no receipt table")
        elif not beside:
            print("  skip  what N's runs list: N writes no receipt while N-1 serves")
        cited = f"knowledge:{scope['namespace']}/{uri}"
        packed = {"include_knowledge": True, "only_sections": ["memories", "knowledge"]}
        reads = (
            ("a pack", "context.pack", packed, lambda out: cited in str(out.get("rendered"))),
            ("an ask", "memory.ask", {}, lambda out: int(out.get("knowledge_hits") or 0) > 0),
        )

        def listed(build: str, run_id: str, kind: str, item: str, *, wait: bool = True) -> bool:
            """Whether `run.reliance` on `build` lists the item under the run, within
            LINK_WAIT_S when `wait`: a receipt is written after its answer."""
            deadline = time.monotonic() + (LINK_WAIT_S if wait else 0)
            while True:
                items = self.call(build, "run.reliance", {**scope, "run_id": run_id}).get("items")
                held = any((i.get("kind"), i.get("key")) == (kind, item) for i in items or [])
                if held or time.monotonic() > deadline:
                    return held
                time.sleep(0.5)

        for what, op, named, shows in reads:
            runs = {}
            for label, build in self.builds.items():
                goal = {**self.ident, "goal": f"{op} on {label}"}
                run = runs[label] = str(self.call(label, "run.begin", goal)["run_id"])
                body, under = {**self.ident, "query": text, **named}, {"X-Loom-Run-Id": run}
                deadline = time.monotonic() + LINK_WAIT_S  # the document's chunks land late
                while not (shown := shows(build.call(self.token, op, body, under))):
                    if time.monotonic() > deadline:
                        break
                    time.sleep(0.5)
                self.check(shown, f"{label} shows the document's passage in {op}")
            if not recorded:
                continue
            if beside:
                self.check(
                    listed("N", runs["N"], "document", uri),
                    f"{what} N served lists its document under the run",
                )
            if beside and op == "context.pack":
                self.check(
                    listed("N-1", runs["N"], "document", uri),
                    "N-1 reads the passage receipt N wrote",
                )
            # The memory row of the base build's answer is in the insert a passage row
            # would share: once it is listed, a passage row would be too.
            self.check(
                listed("N", runs["N-1"], "memory", key),
                f"{what} N-1 served lists its memory under the run",
            )
            if base_writes:
                print(f"  skip  {what} N-1 served leaves no passage receipt: N-1 writes them")
                self.check(
                    listed("N", runs["N-1"], "document", uri),
                    f"{what} N-1 served lists its document under the run",
                )
            else:
                self.check(
                    not listed("N", runs["N-1"], "document", uri, wait=False),
                    f"{what} N-1 served leaves no passage receipt",
                )

    def reported_versions_across(self) -> None:
        """A report that names the version it relied on (`used_versions` on
        `run.complete`). A base build that does not know the field stores the keys,
        ignores the versions and names the field in `ignored_args`, from the op and from
        the Python run scope. A run N closes with the version it was served reads
        `reported_and_served`; a grade by such a base build writes the row again without
        the column, and N then reads the report as `reported` with no version. A base
        build that knows the field keeps the versions in each. What the run reads is
        skipped where N-1 has no private receipt store: N writes no receipt while it
        serves."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        key = "facts/reported-version"
        text = f"the gate reports relying on {uuid.uuid4().hex[:8]}"
        self.call("N", "memory.set", {**self.ident, "memory_key": key, "value": text})
        tree = self.builds["N-1"].tree
        models = tree / "server" / "tasks" / "api" / "models_run.py"
        knows = models.is_file() and "used_versions" in models.read_text()

        def row(run_id: str) -> dict[str, Any]:
            out = self.call("N", "run.get", {**self.ident, "run_id": run_id})
            return dict(out.get("run") or out)

        def kept(run_id: str, versions: list[str]) -> bool:
            """Whether N reads the run as closed with the key and `versions`."""
            run = row(run_id)
            return (
                run.get("status") == "completed"
                and run.get("memories_used") == [key]
                and list(run.get("used_versions") or []) == versions
            )

        version = str(self.get("N", key).get("version"))
        stored = [version] if knows else []
        run_id = str(
            self.call("N-1", "run.begin", {**self.ident, "goal": "closed on N-1"})["run_id"]
        )
        report = {"run_id": run_id, "memories_used": [key], "used_versions": [version]}
        closed = self.call("N-1", "run.complete", {**self.ident, "status": "completed", **report})
        named = "used_versions" in (closed.get("ignored_args") or [])
        self.check(
            kept(run_id, stored) and named != knows,
            "N-1 serves a complete that carries versions and "
            + ("stores them" if knows else "names them ignored"),
        )
        scoped = asyncio.run(self.closed_by_run_scope(key, int(version)))
        self.check(kept(scoped, stored), "the Python run scope closes a run on N-1 with a version")
        if not self.receipts_beside_base():
            print("  skip  a reported version read on N: N writes no receipt while N-1 serves")
            return
        run_id = str(self.call("N", "run.begin", {**self.ident, "goal": "closed on N"})["run_id"])
        under = {"X-Loom-Run-Id": run_id}
        read = self.builds["N"].call(
            self.token, "memory.get", {**self.ident, "memory_key": key}, under
        )
        version = str(dict(read.get("memory") or read).get("version"))
        report = {"run_id": run_id, "memories_used": [key], "used_versions": [version]}
        self.call("N", "run.complete", {**self.ident, "status": "completed", **report})

        def reads(state: str, reported_version: str) -> bool:
            """Whether `run.reliance` on N reads the key so, within LINK_WAIT_S: a
            receipt is written after its answer."""
            deadline = time.monotonic() + LINK_WAIT_S
            while True:
                items = self.call("N", "run.reliance", {**scope, "run_id": run_id}).get("items")
                item = next((i for i in items or [] if i.get("key") == key), {})
                held = (item.get("state"), item.get("reported_version")) == (
                    state,
                    reported_version,
                )
                if held or time.monotonic() > deadline:
                    return held
                time.sleep(0.5)

        self.check(
            reads("reported_and_served", version),
            "a run completed on N with the version it was served reads reported_and_served",
        )
        self.call("N-1", "run.grade", {**self.ident, "run_id": run_id, "grade": "pass"})
        graded = row(run_id).get("grade") == "pass" and kept(run_id, stored)
        if knows:
            self.check(
                graded and reads("reported_and_served", version),
                "a grade by N-1 keeps the version the run reported",
            )
        else:
            self.check(
                graded and reads("reported", ""),
                "a grade by N-1 leaves the run reading reported, with no version",
            )

    async def closed_by_run_scope(self, key: str, version: int) -> str:
        """The run the Python SDK's run scope opened and closed on N-1, naming `key` at
        `version` as a hit it relied on."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent

        base = self.builds["N-1"].url
        async with Agent(**self.ident, base_url=base, api_key=self.token) as agent:
            async with agent.run.scope(goal="closed by the run scope on N-1") as run:
                run.used({"memory_key": key, "version": version})
            return str(run.run_id)

    def base_restore_read_at_a_time(self) -> None:
        """A document N deleted and N-1 restored, read on N at a time between the two. A
        restore removes the delete's retirement rows, so only the restore's record says
        the document was deleted then. A base build whose record keeps no delete time
        leaves N unable to tell: N serves the document marked `restored_since` and lists
        the gap `not_recorded`. A base build whose record keeps it is read as N's own
        restore is: the document was deleted then. A base build with no such op restores
        nothing."""
        named = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "source_uri": "gate://restored-by-base",
        }
        text = "The lock keeper logs each vessel that passes the upper gate."
        what = "N reads a document N-1 restored, at a time before the restore"
        try:
            self.call("N", "knowledge.add", {**named, "content": text})
            self.call("N", "knowledge.delete", named)
            time.sleep(1.1)  # the delete is recorded to the second: ask in a later one
            asked = datetime.now(UTC).isoformat()
            time.sleep(1.1)
            restored = self.call("N-1", "knowledge.restore", named)
        except AssertionError as e:
            if not _no_such_op(e, "knowledge.restore"):
                print(f"  {e}")
                self.check(False, "N deletes a document and N-1 restores it")
            return
        if not restored.get("restored"):
            self.check(False, f"N-1 restores a document N deleted: {restored.get('reason')}")
            return
        # The base build writes its record after it answers.
        deadline = time.monotonic() + LINK_WAIT_S
        while True:
            try:
                out = self.call("N", "knowledge.get", {**named, "known_as_of": asked})
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"{what}: N answers knowledge.get")
                return
            gaps = (out.get("history_coverage") or {}).get("gaps") or []
            unrecorded = out.get("restored_since") is True and any(
                gap.get("kind") == "documents" and gap.get("reason") == "not_recorded"
                for gap in gaps
            )
            if out.get("found") is False or unrecorded or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        self.check(
            out.get("found") is False or unrecorded,
            f"{what}, as deleted then or as restored since with the gap not_recorded",
        )

    def past_time_list_across(self) -> None:
        """A list at another time on each build. N answers from the version history with
        a `coverage` block. A base build that lists only today's rows refuses
        `known_as_of` or names it in `ignored_args`, and answers `as_of` with no
        `coverage`, which is how a caller tells that the time asked was not answered."""
        asked = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        for field in ("known_as_of", "as_of"):
            body = {**self.ident, field: asked}
            new = self.call("N", "memory.list", body)
            self.check(
                isinstance(new.get("coverage"), dict),
                f"N answers a list with {field} with a coverage block",
            )
            try:
                old = self.call("N-1", "memory.list", body)
            except AssertionError as refusal:
                self.check(
                    field == "known_as_of" and "PAST_TIME_UNSUPPORTED" in str(refusal),
                    f"N-1 refuses a list with {field} only as a time field it cannot read",
                )
                continue
            if "coverage" in old:
                continue
            self.check(
                field == "as_of" or field in (old.get("ignored_args") or []),
                f"N-1 answers a list with {field} with no coverage, or names the field",
            )

    def past_time_search_across(self) -> None:
        """A search and an ask at another time on each build. N answers from the version
        history with a past-time `coverage` block, one whose `clock` is set. A base
        build that searches only today's rows answers a time field it has no argument
        for (`known_as_of` on the three ops, `as_of` on `search.query`) in one of two
        ways: it refuses the field, or it serves today's rows and names the field in
        `ignored_args`. It answers `as_of` on `memory.search` and `memory.ask` with a
        date filter on today's rows. None of the three carries a `coverage.clock`, which
        is how a caller tells that the time asked was not answered: `search.query`
        answers a present-time block on every request."""
        asked = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        for op in ("memory.search", "memory.ask", "search.query"):
            for field in ("known_as_of", "as_of"):
                body = {**scope, "query": "by N", field: asked}
                if op == "memory.ask":
                    body["allow_synthesis"] = False
                new = self.call("N", op, body)
                self.check(
                    _answers_past_time(new),
                    f"N answers {op} with {field} with a past-time coverage block",
                )
                try:
                    old = self.call("N-1", op, body)
                except AssertionError as refusal:
                    self.check(
                        "PAST_TIME_UNSUPPORTED" in str(refusal),
                        f"N-1 refuses {op} with {field} only as a time field it cannot read",
                    )
                    continue
                if _answers_past_time(old):
                    continue
                date_filter = field == "as_of" and op != "search.query"
                self.check(
                    date_filter or field in (old.get("ignored_args") or []),
                    f"N-1 answers {op} with {field} with no coverage only for a date "
                    "filter, or names the field",
                )

    def memory_changes_across(self) -> None:
        """The change list and a period of one key's history on each build. N lists the
        keys both builds wrote, with a `coverage` block and no text. A base build with
        no `memory.changes` answers 404, which a caller reads as no answer; one that
        does not read `since` and `until` on `memory.history` names them in
        `ignored_args`, which is how a caller tells the period was not applied."""
        since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        new = self.call("N", "memory.changes", {**scope, "since": since})
        listed = {c.get("memory_key") for c in new.get("changes") or []}
        self.check(
            isinstance(new.get("coverage"), dict) and {"facts/N", "facts/N-1"} <= listed,
            "N lists the keys both builds wrote as changes, with a coverage block",
        )
        self.check(
            all("value" not in c for c in new.get("changes") or []),
            "N's change list carries no text",
        )
        try:
            old = self.call("N-1", "memory.changes", {**scope, "since": since})
        except AssertionError as refusal:
            self.check(
                _no_such_op(refusal, "memory.changes"),
                "N-1 answers a change list it does not have as 404",
            )
        else:
            self.check(isinstance(old.get("coverage"), dict), "N-1 answers a change list as N does")
        period = {**self.ident, "memory_key": "facts/N-1", "since": since}
        period["until"] = datetime.now(UTC).isoformat()
        rows = self.call("N", "memory.history", period).get("rows") or []
        self.check(
            bool(rows) and all(isinstance(r.get("held_for"), dict) for r in rows),
            "N lists a period of the history of a key N-1 wrote, each revision with its period",
        )
        old = self.call("N-1", "memory.history", period)
        ignored = set(old.get("ignored_args") or [])
        self.check(
            bool(old.get("rows")) and ({"since", "until"} <= ignored or not ignored),
            "N-1 lists the key's history, and names since and until when it does not read them",
        )

    def memory_amend_across(self) -> None:
        """A correction of a past period on each build. N writes the correction and the
        head's copy above it. A base build with no `memory.amend` answers 404, which a
        caller reads as nothing written, and serves the head N amended with its text
        unchanged: both rows are ordinary versions to it."""
        now = datetime.now(UTC)
        key = {**self.ident, "memory_key": "facts/amended"}
        held = "the owner is A"
        start = (now - timedelta(days=30)).isoformat()
        self.call("N", "memory.set", {**key, "value": held, "valid_at": start})
        span = {
            "valid_from": (now - timedelta(days=20)).isoformat(),
            "valid_to": (now - timedelta(days=10)).isoformat(),
        }
        body = {**key, "value": "the owner was B", **span}
        new = self.call("N", "memory.amend", body)
        self.check(
            bool(new.get("amended")) and new.get("head_version") == new["correction_version"] + 2,
            "N amends a past period with a correction and the head's copy two stamps above",
        )
        self.check(
            self.get("N-1", "facts/amended").get("value") == held,
            "N-1 serves the head N amended, with its text unchanged",
        )
        try:
            old = self.call("N-1", "memory.amend", body)
        except AssertionError as refusal:
            self.check(
                _no_such_op(refusal, "memory.amend"),
                "N-1 answers an amend it does not have as 404",
            )
        else:
            self.check(bool(old.get("amended")), "N-1 amends a past period as N does")
        self.check(
            self.get("N", "facts/amended").get("value") == held,
            "N serves the amended key's current text after N-1 was asked to amend it",
        )

    def keyed_update_across(self) -> None:
        """A keyed `memory.update` on N stamps its revision with `client_op_id`. A revision
        N-1 writes over it carries the stamp where N-1 does not know the column (rule 2)
        and names none where it does; either way N, sent the key again once its stored
        answer is gone, answers its own revision as a committed replay and writes nothing,
        and N-1 serves the text it wrote."""
        key = {**self.ident, "memory_key": "facts/keyed-update"}
        self.call("N", "memory.set", {**key, "value": "deploys happen on Tuesday"})
        body = {**key, "value": "deploys happen on Thursday"}
        sent = {"Idempotency-Key": f"mixed-version-{uuid.uuid4().hex}"}
        first = self.new.call(self.token, "memory.update", body, sent)
        later = self.call("N-1", "memory.update", {**key, "value": "deploys happen on Friday"})

        def stamp(version: int) -> str:
            return sql(
                self.ch_port,
                "SELECT client_op_id FROM loom.memory_versions WHERE org = {org:String} "
                "AND namespace = {ns:String} AND memory_key = {k:String} "
                "AND version = {v:UInt64} LIMIT 1",
                {
                    "org": self.org,
                    "ns": key["namespace"],
                    "k": key["memory_key"],
                    "v": str(version),
                },
            )

        keyed = stamp(first["new_version"])
        self.check(bool(keyed), "N stamps the revision of a keyed memory.update")
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        knows = any(migrations.glob("*_memory_client_op_id.sql"))
        self.check(
            stamp(later["new_version"]) == ("" if knows else keyed),
            "N-1's revision over a keyed one "
            + ("names no key" if knows else "carries the stamp it does not know"),
        )
        sql(
            self.ch_port,
            "ALTER TABLE loom.idempotency DELETE WHERE org = {org:String} "
            "AND operation = 'memory.update'",
            {"org": self.org},
            settings={"mutations_sync": "2"},
        )
        again = self.new.call(self.token, "memory.update", body, sent)
        self.check(
            again.get("idempotent_replay") == "committed"
            and again.get("new_version") == first["new_version"],
            "N answers a keyed memory.update resent after its stored answer is gone with "
            "the revision the key wrote",
        )
        self.check(
            self.get("N-1", key["memory_key"]).get("value") == "deploys happen on Friday",
            "N-1 serves the text it wrote over the keyed revision",
        )

    def capture_offer_across(self) -> None:
        """A session capture sent with `expire_offered_before` alone, as after review is
        turned off, to a base build that does not know the field: N-1 names it in
        `ignored_args`, expires nothing and serves the capture's facts, which N lists for
        the session. Skipped where N-1 knows the field."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_bulk.py"
        if models.is_file() and "expire_offered_before:" in models.read_text():
            print("  skip  an offer time on N-1: N-1 knows expire_offered_before")
            return
        session = f"offered-{uuid.uuid4().hex[:8]}"
        body = {
            **self.ident,
            "session_id": session,
            "expire_offered_before": datetime.now(UTC).isoformat(),
            "defer": False,
            "messages": [{"role": "user", "content": "The gate releases on Fridays."}],
        }
        old = self.call("N-1", "memory.set_from_messages", body)
        written = {str(w.get("memory_key")) for w in old.get("written") or []}
        self.check(
            "expire_offered_before" in (old.get("ignored_args") or []),
            "N-1 names expire_offered_before in ignored_args",
        )
        listed = self.call("N", "memory.list", {**self.ident, "session_id": session, "limit": 50})
        served = {str(e.get("memory_key")) for e in listed.get("entries") or []}
        self.check(
            bool(written) and written <= served,
            "N serves the facts of a capture N-1 was sent an offer time with",
        )

    def record_version_across(self) -> None:
        """A `memory.record.write` sent with `if_record_version` to a base build that does
        not know the field: N-1 writes the record and names the field in `ignored_args`,
        and N refuses the version the key moved past with a 409 naming the current one.
        Skipped where N-1 knows the field."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_records.py"
        if models.is_file() and "if_record_version" in models.read_text():
            print("  skip  a record version on N-1: N-1 knows if_record_version")
            return
        schema = f"owner_{uuid.uuid4().hex[:8]}"
        self.call(
            "N",
            "memory_schema.register",
            {
                "org": self.org,
                "namespace": self.ident["namespace"],
                "name": schema,
                "fields": [{"name": "owner", "type": "string", "required": True}],
                "created_by": "mixed-version-gate",
            },
        )
        body = {
            **self.ident,
            "schema_name": schema,
            "memory_key": "record-version",
            "fields": {"owner": {"value": "ana"}},
        }
        self.call("N", "memory.record.write", {**body, "if_record_version": "absent"})
        old = self.call(
            "N-1",
            "memory.record.write",
            {**body, "fields": {"owner": {"value": "bo"}}, "if_record_version": "absent"},
        )
        self.check(
            "if_record_version" in (old.get("ignored_args") or []),
            "N-1 names if_record_version in ignored_args",
        )
        self.check(bool(old.get("record_id")), "N-1 writes the record it was sent a version for")
        stale = httpx.post(
            f"{self.new.url}/v1/memory.record.write",
            json={**body, "if_record_version": "absent"},
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=CALL_TIMEOUT_S,
        )
        detail = stale.json().get("detail", {}) if stale.status_code == 409 else {}
        self.check(
            detail.get("code") == "PRECONDITION_FAILED" and bool(detail.get("current_version")),
            "N refuses a record version the key moved past and names the current one",
        )

    def held_capture_across(self) -> None:
        """A session capture sent with `proposed` to a base build that does not know the
        field: N-1 names it in `ignored_args`, holds nothing and serves the capture's
        facts, which N lists for the session. Skipped where N-1 knows the field: it then
        holds the capture as N does."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_bulk.py"
        if models.is_file() and "proposed: bool" in models.read_text():
            print("  skip  a held capture on N-1: N-1 knows proposed")
            return
        session = f"held-{uuid.uuid4().hex[:8]}"
        said = "The gate deploys on Tuesdays and Thursdays."
        body = {
            **self.ident,
            "session_id": session,
            "proposed": True,
            "defer": False,
            "messages": [{"role": "user", "content": said}],
        }
        old = self.call("N-1", "memory.set_from_messages", body)
        written = {str(w.get("memory_key")) for w in old.get("written") or []}
        self.check(
            "proposed" in (old.get("ignored_args") or []) and not old.get("proposed"),
            "N-1 names proposed in ignored_args and holds nothing",
        )
        listed = self.call("N", "memory.list", {**self.ident, "session_id": session, "limit": 50})
        served = {str(e.get("memory_key")) for e in listed.get("entries") or []}
        self.check(
            bool(written) and written <= served,
            "N serves the facts of a capture N-1 did not hold",
        )

    def answer(
        self,
        build: str,
        op: str,
        body: dict[str, Any],
        token: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """The status `build` answers `op` with, and the detail of its refusal: empty for
        an answer that carries none. `token` replaces the gate's own; `headers` are sent
        beside it."""
        r = httpx.post(
            f"{self.builds[build].url}/v1/{op}",
            json=body,
            headers={**(headers or {}), "Authorization": f"Bearer {token or self.token}"},
            timeout=CALL_TIMEOUT_S,
        )
        detail: Any = None
        with contextlib.suppress(ValueError, AttributeError):
            detail = r.json().get("detail")
        return r.status_code, detail if isinstance(detail, dict) else {}

    def post_as(
        self, build: str, path: str, body: dict[str, Any], token: str
    ) -> tuple[int, dict[str, Any]]:
        """The status `build` answers `/v1/<path>` with for the caller of `token`, and its
        body: empty for one that is not a JSON object."""
        r = httpx.post(
            f"{self.builds[build].url}/v1/{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=CALL_TIMEOUT_S,
        )
        answer: Any = None
        with contextlib.suppress(ValueError):
            answer = r.json()
        return r.status_code, answer if isinstance(answer, dict) else {}

    def refusal(self, build: str, op: str, body: dict[str, Any]) -> tuple[int, Any]:
        """The status `build` answers `op` with, and the `retry_after_s` of its refusal."""
        status, detail = self.answer(build, op, body)
        return status, detail.get("retry_after_s")

    def schema_checks_wait_for_the_fleet(self) -> None:
        """What N refuses while a replica of N-1 serves. N-1's erasure has no step for
        a schema check, and its worker drafts from a source registered for schema
        checks only, so N answers a set, a run and such an add 503 with a 30-second
        retry, before it writes a row or contacts the source. N-1 answers the op it
        does not have as 404. A base build that carries the migration N waits for is no
        such replica, and serves the list as N does. N serves the list and one check
        beside either base: a read has no fleet gate."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        target = {**scope, "target_kind": "memory", "target_key": "facts/N"}
        detach = {**target, "objects": []}
        self.check(
            self.refusal("N", "knowledge.schema_checks.list", scope)[0] == 200,
            "N lists schema checks while N-1 serves",
        )
        self.check(
            self.refusal("N", "knowledge.schema_checks.get", target)[0] == 200,
            "N reads a schema check while N-1 serves",
        )
        if any(migrations.glob("*_knowledge_schema_checks.sql")):
            print("  skip  knowledge.schema_checks.set: N-1 has the schema-check table")
            self.check(
                self.refusal("N-1", "knowledge.schema_checks.list", scope)[0] == 200,
                "N-1 lists schema checks beside N",
            )
        else:
            self.check(
                self.refusal("N", "knowledge.schema_checks.set", detach) == (503, 30),
                "N refuses a schema check with a 503 and a 30-second retry while N-1 serves",
            )
            self.check(
                self.refusal("N", "knowledge.schema_checks.run", target) == (503, 30),
                "N refuses to run a schema check with a 503 and a 30-second retry while N-1 serves",
            )
            self.check(
                self.refusal("N-1", "knowledge.schema_checks.set", detach)[0] == 404,
                "N-1 answers a schema check it does not have as 404",
            )
        if any(migrations.glob("*_query_history_sources_query_log.sql")):
            print("  skip  knowledge.query_history.add: N-1 knows a source for checks only")
            return
        source = {"name": "gate", "host": "source.invalid", "user": "reader", "password": "-"}
        add = {**scope, **source, "databases": ["sales"], "query_log": False}
        self.check(
            self.refusal("N", "knowledge.query_history.add", add) == (503, 30),
            "N refuses a source for schema checks only with a 503 and a 30-second retry "
            "while N-1 serves",
        )

    def archive_import_waits_for_the_fleet(self) -> None:
        """N writes no archive import job while a replica of a base build without the job
        table serves: that build's originals sweep would delete a job's upload parts. N
        refuses every call, an empty dry run included, 503 `OVERLOADED` `rollout_incomplete`
        with a 30-second retry before it reads anything, and a base build without the op
        answers it 404. Once every process runs the table's migration, N answers the empty
        dry run 422 `MODE_REQUIRED` with the limits a client uploads within, a positive
        `max_bytes` and `max_parts`: beside a base build that carries it at once, and
        otherwise after the base build stops. The empty dry run stands in for one with
        uploads, which needs a chat source and archive parts the gate does not set up: the
        fleet gate refuses both before it reads anything, and the empty one writes no job."""
        op = "knowledge.source.import_archive"
        probe = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "name": "gate-chat",
            "dry_run": True,
        }

        def limits() -> bool:
            status, detail = self.answer("N", op, probe)
            named = [detail.get("max_bytes"), detail.get("max_parts")]
            return (status, detail.get("code")) == (422, "MODE_REQUIRED") and all(
                type(n) is int and n > 0 for n in named
            )

        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_knowledge_source_archive_imports.sql")):
            self.check(
                limits(),
                "N answers an empty archive import dry run 422 MODE_REQUIRED with its limits "
                "beside an N-1 that has the job table",
            )
            return
        status, detail = self.answer("N", op, probe)
        self.check(
            (status, detail.get("code"), detail.get("retry_after_s"), detail.get("reason"))
            == (503, "OVERLOADED", 30, "rollout_incomplete"),
            "N refuses an archive import with a 503 OVERLOADED rollout_incomplete and a "
            "30-second retry while N-1 serves",
        )
        self.check(
            self.refusal("N-1", op, probe)[0] == 404,
            "N-1 answers an archive import it does not have as 404",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            while self.refusal("N", op, probe)[0] == 503 and time.monotonic() < deadline:
                time.sleep(2)
            self.check(
                limits(),
                "N answers an empty archive import dry run 422 MODE_REQUIRED with its limits "
                "once N-1 has stopped",
            )
        finally:
            base.start()

    def archive_confirm_waits_for_its_fields(self) -> None:
        """A confirm that reaches a base build with the import op but no confirm starts
        nothing: that build's transport refuses a write sent a `preview_sha256` it has no
        field for (422 `UNKNOWN_ARGUMENT`, the key in `ignored_args`) before its handler
        runs, so the job stays previewed until a replica that confirms answers. Skipped
        where the base build has no such op, or knows the confirm."""
        model = self.builds["N-1"].tree / "server" / "knowledge" / "api"
        model = model / "models_archive_import.py"
        # The input's own field: the job a dry run answers has a preview_sha256 already.
        if not model.exists() or "\n    confirm: str" in model.read_text():
            print("  skip  archive import confirm: N-1 has no import op, or confirms")
            return
        body = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "name": "gate-chat",
            "confirm": "gate-chat",
            "preview_sha256": "0" * 64,
        }
        status, detail = self.answer("N-1", "knowledge.source.import_archive", body)
        self.check(
            (status, detail.get("code")) == (422, "UNKNOWN_ARGUMENT")
            and "preview_sha256" in (detail.get("ignored_args") or []),
            "N-1 refuses an archive import confirm it has no field for with 422 "
            "UNKNOWN_ARGUMENT naming preview_sha256",
        )

    def recording_scope_waits_for_the_fleet(self) -> None:
        """N stores no recording source that reads people while a replica of a base build
        without the scope's marker migration serves: that build reads such a source as an
        id list that names no meeting. N refuses the add 503 `OVERLOADED`
        `rollout_incomplete` with a 30-second retry. The add states that the notice was
        given and sends a placeholder credential, so the fleet gate is the one refusal
        before the probe, and once the base build stops, the probe refuses the credential
        422 `CREDENTIAL_REFUSED` before it asks any meeting store. Nothing is stored either
        way. A base build that carries the migration is no such replica."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_recording_scope_gate.sql")):
            print("  skip  a recording source by scope: N-1 reads one")
            return
        op = "knowledge.source.add"
        config = {
            "provider": "zoom",
            "scope": "users",
            "users": ["ada@example.com"],
            "participants_notified": True,
        }
        add = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "name": "gate-calls",
            "kind": "recording",
            "config": config,
            "credential": "{}",
        }
        status, detail = self.answer("N", op, add)
        refused = (status, detail.get("code"), detail.get("retry_after_s"), detail.get("reason"))
        self.check(
            refused == (503, "OVERLOADED", 30, "rollout_incomplete"),
            f"N refuses a recording source by scope while N-1 serves {refused}",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            while self.answer("N", op, add)[0] == 503 and time.monotonic() < deadline:
                time.sleep(2)
            status, detail = self.answer("N", op, add)
            self.check(
                (status, detail.get("code")) == (422, "CREDENTIAL_REFUSED"),
                "N takes a recording source by scope to its probe once N-1 has stopped "
                f"({status} {detail.get('code')})",
            )
        finally:
            base.start()

    def receipt_reads_wait_for_the_fleet(self) -> None:
        """N lists no read receipt while a replica of a base build without the private
        receipt store serves: that build writes receipts with no reader columns, and a
        mirror leg's into the ordinary table. N answers `audit.reads` 503 `OVERLOADED`
        `rollout_incomplete` with a 30-second retry before it reads anything, and serves
        the page once every process runs the store's migration: beside a base build that
        carries it at once, and otherwise after the base build stops."""
        op = "audit.reads"
        probe = {"org": self.org, "namespace": self.ident["namespace"]}

        def served() -> bool:
            status, _ = self.answer("N", op, probe)
            return status == 200

        if self.receipts_beside_base():
            self.check(served(), "N lists read receipts beside an N-1 with the private store")
            return
        status, detail = self.answer("N", op, probe)
        self.check(
            (status, detail.get("code"), detail.get("retry_after_s"), detail.get("reason"))
            == (503, "OVERLOADED", 30, "rollout_incomplete"),
            "N refuses audit.reads with a 503 OVERLOADED rollout_incomplete and a 30-second "
            "retry while N-1 serves",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            while self.refusal("N", op, probe)[0] == 503 and time.monotonic() < deadline:
                time.sleep(2)
            self.check(served(), "N lists read receipts once N-1 has stopped")
        finally:
            base.start()

    def evidence_pack_waits_for_the_fleet(self) -> None:
        """N writes no evidence pack while a replica of a base build without the export
        table serves: that build neither reads nor erases the export rows. N answers the
        plan and the stream route 503 `OVERLOADED` `rollout_incomplete` with a 30-second
        retry before it reads anything, and a base build without the op answers it 404.
        Once every process runs the table's migration, N plans and streams the pack: beside
        a base build that carries it at once, and otherwise after the base build stops. A
        fresh deployment may not have made its audit key yet: a 503 `evidence_unavailable`
        then counts as served, being past the fleet gate."""
        admin = mint(self.org, "*", role="org_admin")
        until = datetime.now(UTC) + timedelta(hours=1)
        probe = {
            "org": self.org,
            "since": (until - timedelta(days=1)).isoformat(),
            "until": until.isoformat(),
        }
        paths = ("compliance.export", "compliance/pack")

        def answers() -> list[tuple[int, Any, Any]]:
            return [
                (status, detail.get("retry_after_s"), detail.get("reason"))
                for status, detail in (self.answer("N", p, probe, token=admin) for p in paths)
            ]

        def served() -> bool:
            return all(
                status == 200 or (status, reason) == (503, "evidence_unavailable")
                for status, _, reason in answers()
            )

        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_compliance_exports.sql")):
            self.check(
                served(), "N plans and streams an evidence pack beside an N-1 with the table"
            )
            return
        self.check(
            answers() == [(503, 30, "rollout_incomplete")] * len(paths),
            "N refuses compliance.export and its pack route with a 503 rollout_incomplete and "
            "a 30-second retry while N-1 serves",
        )
        self.check(
            self.answer("N-1", "compliance.export", probe, token=admin)[0] == 404,
            "N-1 answers compliance.export, which it does not have, as 404",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            while (
                any(reason == "rollout_incomplete" for _, _, reason in answers())
                and time.monotonic() < deadline
            ):
                time.sleep(2)
            self.check(served(), "N plans and streams an evidence pack once N-1 has stopped")
        finally:
            base.start()

    def answer_feedback_waits_for_the_fleet(self) -> None:
        """N writes no answer feedback row while a replica of a base build without the
        table serves: that build's erasure has no step for it. N answers with no record (its
        completion's `feedback_recorded` false and no note bound, the answers it counts in
        `loom.answer.record_failures`) and refuses a label 503 `OVERLOADED`
        `rollout_incomplete` with a 30-second retry before it reads the run, and a base
        build without the op answers it 404. Once that base build stops, N records its next
        answer and takes its asker's label, and answers a label on the run it left
        unrecorded as missing; N-1 then starts again for the cases after this one. That run
        stands for one N-1 answered, which has no record either. Beside a base build that
        carries the table, N records an answer at once and answers a run no answer recorded
        as missing. A person granted viewer on the gate's namespace sends every ask and
        label (`granted_asker`)."""
        asker = self.granted_asker("gate-labeller@example.com")
        if asker is None:
            return
        op = "assistant.feedback.submit"
        probe = {"org": self.org, "run_id": "assistant-" + "0" * 32, "label": "wrong"}
        question = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "question": "When does the gate deploy?",
        }

        def asked() -> dict[str, Any]:
            return self.call("N", "assistant.ask", question, asker)

        def labelled(run_id: str) -> tuple[int, Any]:
            status, detail = self.answer("N", op, {**probe, "run_id": run_id}, asker)
            return status, detail.get("code")

        def taken(answer: dict[str, Any]) -> tuple[Any, Any]:
            """What the answer's completion says of its record: whether the run takes a
            label, and the note bound then."""
            done = answer.get("completion") or {}
            return done.get("feedback_recorded"), done.get("feedback_note_chars")

        def recorded(answer: dict[str, Any]) -> bool:
            return taken(answer)[0] is True and labelled(answer["run_id"])[0] == 200

        missing = (404, "RESOURCE_NOT_FOUND")
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_answer_feedback.sql")):
            self.check(
                recorded(asked()),
                "N records an answer and takes its asker's label beside an N-1 that has the table",
            )
            self.check(
                labelled(probe["run_id"]) == missing,
                "N answers a label on a run no answer recorded as missing beside an N-1 "
                "that has the table",
            )
            return
        status, detail = self.answer("N", op, probe, asker)
        self.check(
            (status, detail.get("code"), detail.get("retry_after_s"), detail.get("reason"))
            == (503, "OVERLOADED", 30, "rollout_incomplete"),
            "N refuses an answer label with a 503 OVERLOADED rollout_incomplete and a "
            "30-second retry while N-1 serves",
        )
        self.check(
            self.answer("N-1", op, probe, asker)[0] == 404,
            "N-1 answers an answer label it does not have as 404",
        )
        base = self.builds["N-1"]
        # The record's gate reads the fleet N holds in memory, which counts a base build
        # that has just started (an earlier case restarts it) only from N's next beat.
        time.sleep(max(0.0, base.serving_since + BEAT_READ_S - time.monotonic()))
        unrecorded = asked()
        self.check(
            taken(unrecorded) == (False, 0),
            "N answers with no record and no note bound while N-1 serves",
        )
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            answer = asked()
            while taken(answer)[0] is not True and time.monotonic() < deadline:
                time.sleep(2)  # until N reads a fleet without N-1
                answer = asked()
            self.check(
                recorded(answer),
                "N records an answer and takes its asker's label once N-1 has stopped",
            )
            self.check(
                labelled(unrecorded["run_id"]) == missing,
                "N answers a label on the run it left unrecorded beside N-1 as missing",
            )
        finally:
            base.start()

    def egress_enforce_waits_for_the_fleet(self) -> None:
        """N refuses `outbound_hosts_mode=enforce` at save (409 `fleet_not_ready`) while
        N-1, which runs no outbound host check, serves: it would keep sending to unlisted
        hosts. Nothing is stored, so `ops.capabilities` still reports `egress: off`. A base
        build that carries the gate migration is no such replica."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_egress_gate.sql")):
            print("  skip  outbound_hosts_mode=enforce: N-1 runs the outbound host check")
            return
        operator = mint(self.org, "*", role="platform_admin")
        status, reason = self.setting_saved(operator, "outbound_hosts_mode", "enforce")
        self.check(
            (status, reason) == (409, "fleet_not_ready"),
            f"N refuses outbound_hosts_mode=enforce while N-1 serves ({status} {reason})",
        )
        caps = self.call("N", "ops.capabilities", {})
        self.check(caps.get("egress") == "off", "N reports egress off after the refused save")

    def egress_implicit_off_waits_for_the_fleet(self) -> None:
        """N refuses `outbound_hosts_implicit=false` at save (409 `fleet_not_ready`) while
        N-1, which does not read the setting and keeps listing the hosts of the endpoint
        settings, serves. Nothing is stored: N still lists the setting as true and not as
        an override. Once N-1 stops, N stores it, and `enforce` beside it with an empty
        allowlist; N+1 adopts both rows and enforces, and N-1 then starts beside them
        (`rolled_back_beside_the_listing_off`). Beside it N refuses the allowlist saved
        empty: that leaves `enforce` with no entry as the mode saved last does, whichever
        setting the save names. The overrides are cleared after, the mode before the
        listing, N-1 serves again and N+1 enforces no longer: the cases after this one
        send to hosts no allowlist names. A base build that carries the gate migration is
        no such replica."""
        base = self.builds["N-1"]
        if any((base.tree / "schemas" / "migrations").glob("*_egress_implicit_gate.sql")):
            print("  skip  outbound_hosts_implicit=false: N-1 reads the setting")
            return
        operator = mint(self.org, "*", role="platform_admin")
        name, mode = "outbound_hosts_implicit", "outbound_hosts_mode"
        allowlist = "outbound_hosts_allowlist"

        def listed() -> tuple[Any, bool]:
            answer = self.call("N", "admin/settings.list", {"prefix": name}, operator)
            [row] = [s for s in answer["settings"] if s["name"] == name]
            return row["value"], row["source"] == "override"

        status, reason = self.setting_saved(operator, name, False)
        self.check(
            (status, reason) == (409, "fleet_not_ready"),
            f"N refuses {name}=false while N-1 serves ({status} {reason})",
        )
        self.check(listed() == (True, False), f"N stores no {name} after the refused save")
        stored: list[str] = []
        serving = False
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            status, reason = self.setting_saved(operator, name, False)
            while status == 409 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands, or its last beat leaves the live window
                status, reason = self.setting_saved(operator, name, False)
            stored += [name] if status == 200 else []
            self.check(
                status == 200 and listed() == (False, True),
                f"N stores {name}=false once N-1 has stopped ({status} {reason})",
            )
            if stored:
                status, reason = self.setting_saved(operator, mode, "enforce")
                stored += [mode] if status == 200 else []
                self.check(
                    status == 200,
                    f"N stores {mode}=enforce with no allowlist beside it ({status} {reason})",
                )
            if stored == [name, mode]:
                # An N+1 that never adopted the rows would say off after the clear too.
                deadline = time.monotonic() + OVERRIDE_WAIT_S
                while (held := self.next_egress()) == "off" and time.monotonic() < deadline:
                    time.sleep(1)
                self.check(held != "off", f"N+1 enforces beside both stored rows ({held})")
                logged = base.log.stat().st_size if base.log.exists() else 0
                base.start()
                serving = True
                self.rolled_back_beside_the_listing_off(logged)
                status, reason = self.setting_saved(operator, allowlist, "")
                stored += [allowlist] if status == 200 else []
                self.check(
                    (status, reason) == (409, "fleet_not_ready"),
                    f"N refuses {allowlist} saved empty beside enforce while N-1 serves "
                    f"({status} {reason})",
                )
        finally:
            # The mode first: enforce with no allowlist holds only beside the listing off.
            for setting in reversed(stored):
                self.call("N", "admin/settings.set", {"name": setting, "clear": True}, operator)
            if not serving:
                base.start()
        deadline = time.monotonic() + OVERRIDE_WAIT_S
        while (left := self.next_egress()) != "off" and time.monotonic() < deadline:
            time.sleep(1)
        self.check(left == "off", f"N+1 enforces nothing once the overrides are cleared ({left})")

    def next_egress(self) -> str:
        """How N+1 says it checks outbound hosts."""
        return str(self.next.call(self.token, "ops.capabilities", {}).get("egress"))

    def rolled_back_beside_the_listing_off(self, logged: int) -> None:
        """N-1 serving beside a stored `outbound_hosts_implicit=false` and `enforce` with
        an empty allowlist, as a replica rolled back to it does: it answers ready, says
        after byte `logged` of its log that it ignores each row (the setting it does not
        know, and the `enforce` that does not hold without it), and enforces nothing; N's
        Health and `ops.capabilities` say that enforcement waits for it."""
        base = self.builds["N-1"]
        ok, failing = base.ready()
        self.check(
            ok,
            "N-1 answers ready beside a stored listing off and enforce"
            + (f" ({failing})" if failing else ""),
        )
        names = ("outbound_hosts_implicit", "outbound_hosts_mode")

        def unsaid() -> list[str]:
            said = base.log.read_bytes()[logged:].decode(errors="replace")
            return [n for n in names if f"setting override {n} ignored" not in said]

        deadline = time.monotonic() + OVERRIDE_WAIT_S
        while unsaid() and time.monotonic() < deadline:
            time.sleep(1)
        self.check(not unsaid(), f"N-1 logs that it ignores each stored row ({unsaid()})")
        egress = self.call("N-1", "ops.capabilities", {}).get("egress", "off")
        self.check(egress == "off", f"N-1 enforces nothing beside the stored enforce ({egress})")

        def pending() -> bool:
            said: list[dict[str, Any]] = []
            with contextlib.suppress(httpx.HTTPError, ValueError):
                health = httpx.get(f"{self.new.url}/v1/health", timeout=CALL_TIMEOUT_S)
                said = list(health.json().get("problems") or [])
            waits = [p["message"] for p in said if p["code"] == "egress_pending"]
            return (
                any("outbound_hosts_implicit is false" in message for message in waits)
                and self.call("N", "ops.capabilities", {}).get("egress") == "pending"
            )

        deadline = time.monotonic() + SETTLE_S
        while not pending() and time.monotonic() < deadline:
            time.sleep(2)
        self.check(pending(), "N says egress_pending on Health and egress: pending beside N-1")

    def required_receipts_wait_for_the_fleet(self) -> None:
        """N refuses `audit_reads_required=bots` while N-1, which ignores the setting and
        serves a bot's read with no receipt committed before its reply, serves, and stores
        it once N-1 stops (`fleet_gated_setting`). A base build that carries the gate
        migration is no such replica."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_receipt_commit_gate.sql")):
            print("  skip  audit_reads_required: N-1 commits required receipts")
            return
        self.fleet_gated_setting("audit_reads_required", "bots")

    def document_bound_waits_for_the_fleet(self) -> None:
        """N refuses `knowledge_source_max_documents` above 200,000 while N-1, which holds
        its sources to its own bound, serves, and stores it once N-1 stops
        (`fleet_gated_setting`). A base build that carries the gate migration is no such
        replica."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_source_max_documents_gate.sql")):
            print("  skip  knowledge_source_max_documents: N-1 reads a bound above 200,000")
            return
        self.fleet_gated_setting("knowledge_source_max_documents", 1_000_000)

    def fleet_gated_setting(self, name: str, value: Any) -> None:
        """N refuses `name`=`value` at save (409 `fleet_not_ready`) while N-1 serves, and
        stores nothing. Once N-1 stops, N stores it; the override is then cleared and N-1
        starts again for the cases after this one."""
        operator = mint(self.org, "*", role="platform_admin")

        def stored() -> bool:
            listed = self.call("N", "admin/settings.list", {"prefix": name}, operator)
            [row] = [s for s in listed["settings"] if s["name"] == name]
            return (row["source"], row["value"]) == ("override", value)

        status, reason = self.setting_saved(operator, name, value)
        self.check(
            (status, reason) == (409, "fleet_not_ready"),
            f"N refuses {name}={value} while N-1 serves ({status} {reason})",
        )
        self.check(not stored(), f"N stores no {name} after the refused save")
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            status, reason = self.setting_saved(operator, name, value)
            while status == 409 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands, or its last beat leaves the live window
                status, reason = self.setting_saved(operator, name, value)
            self.check(
                status == 200 and stored(),
                f"N stores {name}={value} once N-1 has stopped ({status} {reason})",
            )
        finally:
            self.call("N", "admin/settings.set", {"name": name, "clear": True}, operator)
            base.start()

    def provenance_waits_for_the_fleet(self) -> None:
        """While N-1 serves, N stores a document's text and a memory with no author kind
        and no evidence class, the class its writer declared included: N-1 rewrites a
        Postgres head and a memory row without keys it does not know. N-1 reads both and
        writes over them, and N reads N-1's text with neither. Once N-1 stops, N stores the
        gate token's kind, `agent`, and the declared class; N-1, started again for the
        cases after this one, reads that text. Skipped where N-1 carries the migration."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_provenance_columns.sql")):
            print("  skip  provenance: N-1 stores author kinds and evidence classes")
            return
        scope = {"org": self.org, "namespace": "mixed-provenance"}
        token = mint(self.org, scope["namespace"])
        doc = {**scope, "source_uri": "handbook/ferry-times.md"}
        key = {**scope, "agent": "gate", "memory_key": "facts/ferry"}

        def write(build: str, text: str) -> None:
            body = {**doc, "content": text, "evidence_class": "firsthand"}
            self.call(build, "knowledge.upsert", body, token)
            body = {**key, "value": text, "evidence_class": "firsthand"}
            self.call(build, "memory.set", body, token)

        def read(build: str) -> tuple[str, str, str, str, str]:
            """The document's text, kind and class, and the memory's value and class."""
            got = self.call(build, "knowledge.get", doc, token)
            out = self.call(build, "memory.get", key, token)
            memory = dict(out.get("memory") or out)
            return (
                str(got.get("content") or ""),
                str(got.get("author_kind") or ""),
                str(got.get("evidence_class") or ""),
                str(memory.get("value") or ""),
                str(memory.get("evidence_class") or ""),
            )

        n_text, base_text = "The ferry leaves at seven.", "The ferry leaves at eight."
        try:
            write("N", n_text)
            self.check(
                read("N") == (n_text, "", "", n_text, ""),
                "N stores no author kind and no evidence class while N-1 serves",
            )
            self.check(
                read("N-1")[::3] == (n_text, n_text), "N-1 reads what N wrote before the gate"
            )
            write("N-1", base_text)
            self.check(
                read("N") == (base_text, "", "", base_text, ""),
                "N reads the text N-1 wrote over N's with no kind and no class",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build reads and writes text before the provenance gate")
            return
        base = self.builds["N-1"]
        base.stop()
        after, attempt = "", 0
        try:
            # N keeps its answer on the fleet for FLEET_CACHE_S after it reads it.
            deadline = time.monotonic() + REOPEN_WAIT_S + FLEET_CACHE_S
            while True:
                # New text each time: a write that keeps the text keeps what the row holds.
                attempt += 1
                after = f"The ferry leaves at nine, write {attempt}."
                write("N", after)
                if read("N")[1] or time.monotonic() > deadline:
                    break
                time.sleep(2)  # until N reads a fleet without N-1
            self.check(
                read("N") == (after, "agent", "firsthand", after, "firsthand"),
                "N stores its writer's kind and the class once N-1 has stopped",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N writes provenance once N-1 has stopped")
        finally:
            base.start()
        try:
            self.check(read("N-1")[::3] == (after, after), "N-1 reads what N wrote past the gate")
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N-1 reads what N wrote past the gate")

    def delete_version_withdrawal_across(self) -> None:
        """`memory.delete_version` with `withdraw_version` beside a base build that does not
        read a delete check's choice. N-1 refuses the call 422 `UNKNOWN_ARGUMENT`, the key
        being a close match of `version`, and N refuses it 503 `OVERLOADED`
        `rollout_incomplete` with a 30-second retry while N-1 serves: N-1's recovery of the
        withdrawal's check would record a refusal. Neither writes, so the row stays live at
        its version. Once N-1 has stopped, N withdraws the version and serves a
        `memory.set` of the same text, which a refusal recorded by either build would
        answer 422. Skipped where N-1 carries the migration."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_delete_check_refuse_value.sql")):
            print("  skip  a withdrawal: N-1 reads a delete check's choice")
            return
        op, name = "memory.delete_version", "facts/tide-table-copy"
        write = {**self.ident, "memory_key": name, "value": "The tide table copy lists six."}
        try:
            self.call("N", "memory.set", write)
            version = self.get("N", name)["version"]
            withdraw = {
                **self.ident,
                "memory_key": name,
                "version": version,
                "withdraw_version": True,
            }
            status, detail = self.answer("N-1", op, withdraw)
            self.check(
                (status, detail.get("code")) == (422, "UNKNOWN_ARGUMENT"),
                f"N-1 refuses a withdrawal as a misspelt version ({status} {detail.get('code')})",
            )
            status, detail = self.answer("N", op, withdraw)
            refused = (
                status,
                detail.get("code"),
                detail.get("retry_after_s"),
                detail.get("reason"),
            )
            self.check(
                refused == (503, "OVERLOADED", 30, "rollout_incomplete"),
                f"N refuses a withdrawal while N-1 serves {refused}",
            )
            head = self.get("N", name)
            self.check(
                (head.get("found"), head.get("version")) == (True, version),
                "the row neither build withdrew stays live at its version",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build refuses a withdrawal before the gate")
            return
        base = self.builds["N-1"]
        base.stop()
        try:
            # N keeps its answer on the fleet for FLEET_CACHE_S after it reads it.
            deadline = time.monotonic() + REOPEN_WAIT_S + FLEET_CACHE_S
            status = self.answer("N", op, withdraw)[0]
            while status == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N reads a fleet without N-1
                status = self.answer("N", op, withdraw)[0]
            self.check(
                status == 200 and self.get("N", name).get("found") is False,
                f"N withdraws the version once N-1 has stopped ({status})",
            )
            status, detail = self.answer("N", "memory.set", write)
            self.check(
                status == 200 and self.get("N", name).get("value") == write["value"],
                f"N writes the withdrawn text again ({status} {detail.get('reason')})",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N withdraws a version once N-1 has stopped")
        finally:
            base.start()

    def sealing(self, build: str, roots: dict[str, str], step: str, value: str) -> str:
        """What one `_SEALING` step prints, run as a process of `build`'s tree with its
        server's environment and the sealing `roots`: a replica of that build so configured,
        reading the fleet from the gate's ClickHouse as a server does."""
        srv = self.builds[build]
        done = subprocess.run(
            [sys.executable, "-c", _SEALING, step, "qa_sources.password", value],
            cwd=srv.tree,
            env={**srv.env(), **roots},
            capture_output=True,
            text=True,
            timeout=CALL_TIMEOUT_S,
        )
        if done.returncode:
            raise AssertionError(f"{build} {step}: exit {done.returncode}\n{done.stderr[-4000:]}")
        return done.stdout.strip()

    def sealed_values_across(self) -> None:
        """A stored value each build seals opens on the other, both holding the servers'
        sealing root: N seals under it while N-1 serves. A replica of N that holds the root
        only as `LOOM_SEALING_SECRET_PREVIOUS`, as the first roll of a new root leaves it,
        opens a value sealed under it."""
        plain = f"gate-{uuid.uuid4().hex}"
        previous = {"LOOM_SEALING_SECRET": "", "LOOM_SEALING_SECRET_PREVIOUS": SEALING_SECRET}
        by_base = self.sealing("N-1", {}, "seal", plain)
        self.check(self.sealing("N", {}, "open", by_base) == plain, "N opens a value N-1 sealed")
        by_new = self.sealing("N", {}, "seal", plain)
        self.check(
            self.sealing("N", {}, "root", by_new) == "sealing",
            "N seals under the sealing root while N-1 serves",
        )
        self.check(self.sealing("N-1", {}, "open", by_new) == plain, "N-1 opens a value N sealed")
        self.check(
            self.sealing("N", previous, "open", by_new) == plain,
            "a replica holding the root as LOOM_SEALING_SECRET_PREVIOUS alone opens a "
            "value sealed under it",
        )

    def bot_rows_across(self) -> None:
        """A bot N-1 registers reads on N as an unflagged bot, the token each build issues
        it is served by the other, as an unflagged bot's token carries no flag claim, and
        N replaces it, as it refuses to replace only a bot whose row carries a flag; N
        reports bot flags `pending` while an N-1 without the gate migration serves. N-1
        registers the bot on N's schema, and a refusal fails the gate."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if not any(migrations.glob("*_bot_flags_gate.sql")):
            caps = self.call("N", "ops.capabilities", {})
            self.check(caps.get("bot_flags") == "pending", "N reports bot flags pending")
        operator = mint(self.org, "*", role="platform_admin", subject="gate-operator", person=True)
        name = f"gate-bot-{uuid.uuid4().hex[:8]}"
        bot = {
            "name": name,
            "org": self.org,
            "namespace_roles": [f"{self.ident['namespace']}=viewer"],
            "generate_key": True,
        }
        created = self.call("N-1", "admin/bots.create", bot, operator)
        listed = self.call("N", "admin/bots.list", {}, operator)
        row = next((b for b in listed.get("bots", []) if b.get("name") == name), {})
        flags = row.get("flags") or {}
        unflagged = (
            not any(flags.get(f) for f in ("read_only", "grants_only", "require_audience"))
            and flags.get("acting_for") == "attribution"
            and flags.get("unknown") == []
            and row.get("label") == ""
        )
        self.check(bool(row) and unflagged, "N reads N-1's bot as unflagged")
        read = {**self.ident, "memory_key": f"gate-bot-{uuid.uuid4().hex[:8]}"}
        for issuer, server in (("N", "N-1"), ("N-1", "N")):
            token = self.bot_token(issuer, name, created["private_key_pem"])
            served = self.call(server, "memory.get", read, token)
            self.check(bool(served), f"{server} serves the bot's token {issuer} issues")
        replaced = self.call("N", "admin/bots.create", {**bot, "replace": True}, operator)
        self.check(bool(replaced), "N replaces N-1's unflagged bot")
        self.call("N", "admin/bots.disable", {"name": name}, operator)

    def bot_token(self, build: str, name: str, key_pem: str) -> str:
        """The token `build` issues bot `name` for a client assertion signed with its
        key, as the Python SDK's bot login asks for it."""
        return self._machine_login(build, name, key_pem).token()

    def client_assertion(self, build: str, name: str, key_pem: str) -> str:
        """A proof of bot `name`'s key for `build`'s token endpoint, as the Python SDK
        signs it."""
        return self._machine_login(build, name, key_pem).client_assertion()

    def _machine_login(self, build: str, name: str, key_pem: str) -> Any:
        """The Python SDK's bot login of `name` at `build`."""
        sdk = str(ROOT / "sdk" / "python")
        if sdk not in sys.path:  # this checkout's SDK, not an installed one
            sys.path.insert(0, sdk)
        from loom.machine import MachineLogin

        return MachineLogin(self.builds[build].url, name, key_source=("LOOM_CLIENT_KEY", key_pem))

    def bot_quota_across(self) -> None:
        """A bot quota is a `ratelimit.subject` override, which a build that does not know
        the kind never reads: past `daily_requests: 1`, N refuses the bot's call with 429
        `bot_daily_requests`, while N-1 serves the bot's calls on the org and subject tiers
        alone. A base build that carries the bot quota is no such replica."""
        if (self.builds["N-1"].tree / "server" / "core" / "bot_quota.py").exists():
            print("  skip  bot quota: N-1 carries it")
            return
        operator = mint(self.org, "*", role="platform_admin", subject="gate-operator", person=True)
        ns = self.ident["namespace"]
        name = f"gate-quota-{uuid.uuid4().hex[:8]}"
        bot = {"name": name, "org": self.org, "namespace_roles": [f"{ns}=viewer"]}
        self.call("N", "admin/bots.create", {**bot, "generate_key": True}, operator)
        quota = {"org": self.org, "subject": f"sa:{name}"}
        self.call("N", "admin/ratelimit.set", {**quota, "daily_requests": 1}, operator)
        token = mint(self.org, ns, role="viewer", subject=f"sa:{name}")
        read = {**self.ident, "memory_key": "gate/bot-quota"}

        def reason(build: str) -> str:
            """'' for a call `build` serves (the key is absent, so 404 serves it too), else
            a 429's reason or the status."""
            r = httpx.post(
                f"{self.builds[build].url}/v1/memory.get",
                json=read,
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_S,
            )
            if r.status_code in (200, 404):
                return ""
            detail = r.json().get("detail") if r.status_code == 429 else None
            return str((detail or {}).get("reason") or r.status_code)

        try:
            on_new = [reason("N") for _ in range(2)]
            self.check(
                on_new == ["", "bot_daily_requests"],
                f"N refuses a bot's call past its daily requests {on_new}",
            )
            on_base = [reason("N-1") for _ in range(3)]
            self.check(on_base == [""] * 3, f"N-1 serves the bot past N's quota {on_base}")
        finally:
            self.call("N", "admin/ratelimit.set", {**quota, "clear": True}, operator)
            self.call("N", "admin/bots.disable", {"name": name}, operator)

    def flagged_bots_wait_for_the_fleet(self) -> None:
        """While N-1 serves, N refuses to register a read-only, grants-only or strict bot
        (422 naming the gate migration): N-1 would serve its token wider than its flag
        allows. Once N-1 stops, N registers each and reports `enforced`. N-1, started again
        on N's schema, refuses the read-only and strict bots' tokens 503
        `bot_flags_pending` with a 30-second retry, and the grants-only bot's code read and
        grant 403, and N serves a read by the read-only bot's token N-1 issues and refuses
        its write; a base build that reads no bot flags is noted for that part, not judged,
        since a rollback to it needs those bots disabled first. A base build that carries
        the gate migration is no such replica."""
        from server.auth.bot_flags import BOT_FLAGS_MIGRATION

        base = self.builds["N-1"]
        migrations = base.tree / "schemas" / "migrations"
        if any(migrations.glob("*_bot_flags_gate.sql")):
            print("  skip  flagged bots: N-1 carries the bot flag gate")
            return
        operator = mint(self.org, "*", role="platform_admin", subject="gate-operator", person=True)
        ns = self.ident["namespace"]
        kinds = {
            "read-only": {"read_only": True},
            "grants-only": {"grants_only": True},
            "strict": {"acting_for": "strict"},
        }
        names = {kind: f"gate-{kind}-{uuid.uuid4().hex[:6]}" for kind in kinds}

        def register(kind: str) -> httpx.Response:
            body = {
                "name": names[kind],
                "org": self.org,
                "namespace_roles": [f"{ns}=admin"],
                "generate_key": True,
                **kinds[kind],
            }
            return httpx.post(
                f"{self.new.url}/v1/admin/bots.create",
                json=body,
                headers={"Authorization": f"Bearer {operator}"},
                timeout=CALL_TIMEOUT_S,
            )

        refused = register("grants-only")
        self.check(
            refused.status_code == 422 and f"migration {BOT_FLAGS_MIGRATION}" in refused.text,
            f"N refuses a grants-only bot while N-1 serves ({refused.status_code})",
        )
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            first = register("read-only")
            while first.status_code == 422 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                first = register("read-only")
            saved = [first.status_code] + [
                register(k).status_code for k in kinds if k != "read-only"
            ]
            self.check(saved == [200] * 3, f"N registers each flagged bot once N-1 stops {saved}")
            key = str(first.json().get("private_key_pem") or "") if first.status_code == 200 else ""
            caps = self.call("N", "ops.capabilities", {})
            self.check(caps.get("bot_flags") == "enforced", "N reports bot flags enforced")
        finally:
            base.start()
        try:
            if not any(migrations.glob("*_bot_flags.sql")):
                print("  note  N-1 reads no bot flags: a rollback to it disables them first")
                return
            self.flagged_tokens_on_the_base(base, kinds)
            if key:
                self.read_only_token_of_the_base(names["read-only"], key)
        finally:
            for name in names.values():
                with contextlib.suppress(AssertionError):
                    self.call("N", "admin/bots.disable", {"name": name}, operator)

    def flagged_tokens_on_the_base(self, base: Server, kinds: dict[str, dict[str, Any]]) -> None:
        """N-1's answers to the tokens of `flagged_bots_wait_for_the_fleet`'s bots."""
        ns = self.ident["namespace"]

        def post(flags: dict[str, Any], op: str, body: dict[str, Any]) -> httpx.Response:
            token = mint(self.org, ns, subject=f"sa:gate-{uuid.uuid4().hex[:6]}", bot_flags=flags)
            return httpx.post(
                f"{base.url}/v1/{op}",
                json={"org": self.org, "namespace": ns, **body},
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_S,
            )

        for kind in ("read-only", "strict"):
            for op in ("memory.search", "search.query"):
                r = post(kinds[kind], op, {"query": "gate"})
                reason = ""
                with contextlib.suppress(ValueError, AttributeError, KeyError):
                    reason = r.json()["detail"].get("reason", "")
                self.check(
                    (r.status_code, reason, r.headers.get("Retry-After"))
                    == (503, "bot_flags_pending", "30"),
                    f"N-1 refuses a {kind} bot's {op} until it enforces the flag "
                    f"({r.status_code} {reason})",
                )
        grants_only = kinds["grants-only"]
        read = post(grants_only, "code.search", {"query": "gate"})
        self.check(
            read.status_code == 403,
            f"N-1 refuses a grants-only bot's code read ({read.status_code})",
        )
        grant = post(grants_only, "grants.create", {"subject": "p@example.com", "role": "viewer"})
        self.check(
            grant.status_code == 403, f"N-1 refuses a grants-only bot's grant ({grant.status_code})"
        )

    def read_only_token_of_the_base(self, name: str, key: str) -> None:
        """N-1 issues read-only bot `name` a token carrying the flag beside the bot's
        registered roles; N reads every role of it at viewer, so it serves the bot's read
        and refuses its write. N-1's refusal to issue the token fails the gate."""
        token = self.bot_token("N-1", name, key)

        def post(op: str, body: dict[str, Any]) -> int:
            return httpx.post(
                f"{self.new.url}/v1/{op}",
                json={**self.ident, **body},
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_S,
            ).status_code

        key_name = f"gate/read-only/{uuid.uuid4().hex[:6]}"
        answers = (
            post("memory.search", {"query": "gate"}),
            post("memory.set", {"memory_key": key_name, "value": "a read-only bot's write"}),
        )
        self.check(
            answers == (200, 403),
            f"N serves a read by the read-only bot's token N-1 issues and refuses its write "
            f"{answers}",
        )

    def entity_address_decisions_wait_for_the_fleet(self) -> None:
        """N refuses `entity.decide` on two entity addresses, its dry run included, with a
        503, a 30-second retry and reason `rollout_incomplete` while N-1 serves, before it
        reads the namespace's entity kinds: an N-1 without the entity pairs table reads no
        such decision. An N-1 that refuses entity addresses answers the dry run 422
        `entity_address_unsupported` with no retry; another N-1's answer is printed, not
        judged. A base build that carries the entity pairs migration is no such replica:
        beside it, N takes the dry run past its fleet gate. Whether such an N-1 resolves
        N's decision alias as N does is not checked here."""
        body = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "decision": "same",
            "entity": "entity:service/billing",
            "other": "entity:service/payments",
            "reason": "one service under two names",
        }
        old = self.answer("N-1", "entity.decide", {**body, "dry_run": True})
        said = (old[0], old[1].get("retry_after_s"), old[1].get("reason"))
        if said[2] == "entity_address_unsupported":
            self.check(
                said == (422, None, "entity_address_unsupported"),
                f"N-1 refuses entity addresses on entity.decide with a 422 and no retry {said}",
            )
        else:
            print(f"  note  N-1 answers entity.decide on entity addresses {said}")
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_entity_pairs.sql")):
            status, detail = self.answer("N", "entity.decide", {**body, "dry_run": True})
            self.check(
                (status, detail.get("reason")) != (503, "rollout_incomplete"),
                "N takes entity.decide on entity addresses past its fleet gate beside an N-1 "
                f"with the entity pairs table {(status, detail.get('reason'))}",
            )
            return
        for dry_run in (True, False):
            status, detail = self.answer("N", "entity.decide", {**body, "dry_run": dry_run})
            refused = (status, detail.get("retry_after_s"), detail.get("reason"))
            self.check(
                refused == (503, 30, "rollout_incomplete"),
                f"N refuses entity.decide on entity addresses (dry_run {dry_run}) while N-1 "
                f"serves {refused}",
            )

    def live_bindings_wait_for_the_fleet(self) -> None:
        """An entity kind's live binding on a mixed fleet, in a namespace of its own. While
        N-1 serves, N refuses a `namespace.register_ontology` that sets `entity.live` with
        a 503, a 30-second retry and reason `rollout_incomplete`, before it checks the
        binding or stores anything: N-1 would rewrite the kind without it. The same kind
        without the binding is registered, so the refusal is the binding's. A spec's
        `catalogues` wait on the same migration; the gate's servers reach no live source,
        so the unit suite checks that refusal. Skipped where N-1 carries the entity
        catalogue gate, or has no entity records, whose own gate would refuse first."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_entity_catalog_gate.sql")):
            print("  skip  live bindings: N-1 carries the entity catalogue gate")
            return
        if not any(migrations.glob("*_entity_records.sql")):
            print("  skip  live bindings: N-1 has no entity records")
            return
        ns = f"binding-{uuid.uuid4().hex[:6]}"
        token = mint(self.org, ns)
        spec = {"key_pattern": "[a-z][a-z0-9-]{1,62}"}
        body = {"org": self.org, "namespace": ns, "kind": "entity_type", "name": "instance"}
        live = {"registration": "inventory", "operation": "instance", "key_param": "id"}
        status, detail = self.answer(
            "N", "namespace.register_ontology", {**body, "entity": {**spec, "live": live}}, token
        )
        self.check(
            (status, detail.get("retry_after_s"), detail.get("reason"))
            == (503, 30, "rollout_incomplete"),
            "N refuses an entity kind's live binding with a 503 and a 30-second retry while "
            f"N-1 serves ({status} {detail.get('reason')})",
        )
        plain, _ = self.answer("N", "namespace.register_ontology", {**body, "entity": spec}, token)
        self.check(
            plain == 200, f"N registers the kind without a binding while N-1 serves ({plain})"
        )

    def tracker_store_switch_across(self) -> None:
        """An N-1 that does not switch a tracker's store refuses `store` on
        `tracker.source.set_mapping` with a 422 `store_switch_unsupported` and no retry,
        before it reads the binding, so it never takes the call as a mapping change; another
        N-1's answer is printed, not judged. N reads the field: it answers the call for a
        binding the gate never registered as it answers any other call for one, never
        with that refusal."""
        body = {"org": self.org, "name": "gate-tracker-switch", "store": "loom"}
        old = self.answer("N-1", "tracker.source.set_mapping", body)
        said = (old[0], old[1].get("retry_after_s"), old[1].get("reason"))
        if said[2] == "store_switch_unsupported":
            self.check(
                said == (422, None, "store_switch_unsupported"),
                f"N-1 refuses a tracker store switch with a 422 and no retry {said}",
            )
        else:
            print(f"  note  N-1 answers a tracker store switch {said}")
        status, detail = self.answer("N", "tracker.source.set_mapping", body)
        self.check(
            detail.get("reason") != "store_switch_unsupported",
            f"N reads a tracker store switch {(status, detail.get('reason'))}",
        )

    def grant_field_classes_across(self) -> None:
        """A grant N-1 writes lists no field class on N, and N-1 lists the grants N
        writes. While N-1 serves, N refuses a `grants.create` that lists `field_classes`
        503 `OVERLOADED` `rollout_incomplete` with a 30-second retry: N-1 would serve the
        class's values in clear and drop the classes of the grants it writes. Clearing
        needs no fleet, so N writes `field_classes: []`, and N-1 names the field it drops
        in `ignored_args`. Once N-1 stops, N writes the class, and a role change N writes
        without `field_classes` keeps it, as a grant row is written whole. Once N-1 serves
        again, a grant it revokes and writes again lists no class on N: on ClickHouse,
        where this gate runs, each is a new row without the column (skipped where N-1
        carries the grant column's migration)."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        for label in self.builds:
            body = {**scope, "subject": f"gate-{label.lower()}", "role": "viewer"}
            self.call(label, "grants.create", body)
        rows = {r.get("subject"): r for r in self.call("N", "grants.list", scope)["rows"]}
        self.check(
            rows.get("gate-n-1", {}).get("field_classes") == [],
            "N lists the grant N-1 wrote with no field class",
        )
        self.check(
            self.refusal("N-1", "grants.list", scope)[0] == 200, "N-1 lists the grants N wrote"
        )
        if any(
            (self.builds["N-1"].tree / "schemas" / "migrations").glob("*_grant_field_classes.sql")
        ):
            print("  skip  field classes: N-1 carries the grant column")
            return
        classed = {
            **scope,
            "subject": "gate-classed",
            "role": "viewer",
            "field_classes": ["contact"],
        }
        status, detail = self.answer("N", "grants.create", classed)
        self.check(
            (status, detail.get("code"), detail.get("retry_after_s"), detail.get("reason"))
            == (503, "OVERLOADED", 30, "rollout_incomplete"),
            "N refuses a grant that lists a field class with a 503 OVERLOADED "
            "rollout_incomplete and a 30-second retry while N-1 serves",
        )
        cleared = self.call("N", "grants.create", {**classed, "field_classes": []})
        self.check(
            cleared.get("field_classes") == [],
            "N writes a grant that lists no field class while N-1 serves",
        )
        old = self.call("N-1", "grants.create", {**classed, "subject": "gate-classed-n-1"})
        self.check(
            "field_classes" in (old.get("ignored_args") or []),
            "N-1 names field_classes in ignored_args",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            status, _ = self.answer("N", "grants.create", classed)
            while status == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                status, _ = self.answer("N", "grants.create", classed)
            self.check(status == 200, f"N writes a field class once N-1 stops ({status})")
            changed = {**scope, "subject": "gate-classed", "role": "writer"}
            self.check(
                self.call("N", "grants.create", changed).get("field_classes") == ["contact"],
                "a role change N writes without field_classes keeps the grant's class",
            )
            rows = {r.get("subject"): r for r in self.call("N", "grants.list", scope)["rows"]}
            self.check(
                rows.get("gate-classed", {}).get("field_classes") == ["contact"],
                "N lists the class of the grant whose role changed",
            )
        finally:
            base.start()
        regrant = {**scope, "subject": "gate-classed"}
        self.call("N-1", "grants.revoke", regrant)
        self.call("N-1", "grants.create", {**regrant, "role": "viewer"})
        rows = {r.get("subject"): r for r in self.call("N", "grants.list", scope)["rows"]}
        self.check(
            rows.get("gate-classed", {}).get("field_classes") == [],
            "a grant N-1 revokes and writes again lists no field class on N",
        )

    def delegation_waits_for_the_fleet(self) -> None:
        """While N-1 serves, N answers a bot's delegation code redemption and token
        exchange 503 `temporarily_unavailable` with a 30-second retry, before it reads the
        bot's key proof: N-1 would serve a delegation token as the person's own token,
        without its bot and the checks of every request. Once N-1 stops, both reach
        delegation, which is off here, and answer `unauthorized_client`. A base build that
        carries the gate migration is no such replica."""
        from server.auth import machines

        base = self.builds["N-1"]
        if any((base.tree / "schemas" / "migrations").glob("*_delegation_gate.sql")):
            print("  skip  delegation: N-1 carries the delegation gate")
            return
        grants = {
            "code redemption": {
                "grant_type": "authorization_code",
                "client_id": "gate-bot",
                "client_assertion_type": machines.ASSERTION_TYPE,
                "client_assertion": "gate",
                "code": "gate",
            },
            "token exchange": {
                "grant_type": machines.TOKEN_EXCHANGE,
                "client_id": "gate-bot",
                "actor_token": "gate",
                "actor_token_type": machines.JWT_TOKEN_TYPE,
                "subject_token": "gate",
                "subject_token_type": machines.REFRESH_TOKEN_TYPE,
            },
        }

        def answer(form: dict[str, str]) -> tuple[int, str, str | None]:
            r = httpx.post(f"{self.new.url}/oauth/token", data=form, timeout=CALL_TIMEOUT_S)
            error = ""
            with contextlib.suppress(ValueError, AttributeError):
                error = str(r.json().get("error", ""))
            return r.status_code, error, r.headers.get("Retry-After")

        for kind, form in grants.items():
            got = answer(form)
            self.check(
                got == (503, "temporarily_unavailable", "30"),
                f"N refuses a delegation {kind} while N-1 serves {got}",
            )
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            got = answer(grants["code redemption"])
            while got[0] == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                got = answer(grants["code redemption"])
            answers = [got, answer(grants["token exchange"])]
            self.check(
                all(a[:2] == (400, "unauthorized_client") for a in answers),
                f"N reaches delegation, off here, once N-1 stops {answers}",
            )
        finally:
            base.start()

    def delegation_list_across(self) -> None:
        """N lists a signed-in person's consents, none here. N-1, which declares no
        `delegation.list`, answers it 404 as an op it does not serve; the consents
        themselves are a table both builds read."""
        ops = self.builds["N-1"].tree / "server" / "identity" / "api" / "ops_delegation.py"
        base_serves = ops.is_file() and '"delegation.list"' in ops.read_text()
        token = mint(
            self.org,
            self.ident["namespace"],
            "viewer",
            "gate@example.com",
            person=True,
            session_id="gate-session",
        )

        def listed(build: str) -> tuple[int, Any]:
            r = httpx.post(
                f"{self.builds[build].url}/v1/delegation.list",
                json={"org": self.org},
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_S,
            )
            rows: Any = None
            with contextlib.suppress(ValueError, AttributeError):
                rows = r.json().get("delegations")
            return r.status_code, rows

        got = listed("N")
        self.check(got == (200, []), f"N lists a signed-in person's consents {got}")
        if base_serves:
            print("  skip  delegation.list on N-1: N-1 declares the op")
            return
        status = listed("N-1")[0]
        self.check(
            status == 404, f"N-1 answers delegation.list as an op it does not serve {status}"
        )

    def consent_revoke_across(self) -> None:
        """A consent N revokes stops N-1 taking a token whose parents name it, as a
        delegation token's do, within the `effective_within_s` the revoke answers: N writes
        the revocation before the tombstone, and every build's revocation list reads it.
        N-1's whoami runs the verifier every op runs. The token carries no `act`, since
        delegation is off here; the parents check refuses a delegation token before any
        check of its own."""
        from server.auth import consent

        ns, person, consent_id = self.ident["namespace"], "consent@example.com", uuid.uuid4().hex
        stamp = "%Y-%m-%d %H:%M:%S"
        now = datetime.now(UTC)
        row = {
            "org": self.org,
            "bot_id": "gate-bot",
            "person_id": person,
            "consent_id": consent_id,
            "ns_roles": [[ns, "viewer"]],
            "granted_at": now.strftime(stamp),
            "expires_at": (now + timedelta(days=1)).strftime(stamp),
            "version": 1,  # N's tombstone is written past it, on ClickHouse's clock
        }
        sql(self.ch_port, f"INSERT INTO {consent.TABLE} FORMAT JSONEachRow\n{json.dumps(row)}")
        held = mint(self.org, ns, "viewer", person, person=True, parents=[consent_id])

        def taken() -> object:
            r = httpx.get(
                f"{self.builds['N-1'].url}/v1/whoami",
                headers={"Authorization": f"Bearer {held}"},
                timeout=CALL_TIMEOUT_S,
            )
            with contextlib.suppress(ValueError, AttributeError):
                return r.json().get("authenticated")
            return r.status_code

        got = taken()
        self.check(got is True, f"N-1 takes a token whose parents name a live consent {got}")
        session = mint(self.org, ns, "viewer", person, person=True, session_id="gate-consent")
        r = httpx.post(
            f"{self.new.url}/v1/delegation.revoke",
            json={"org": self.org, "consent_id": consent_id},
            headers={"Authorization": f"Bearer {session}"},
            timeout=CALL_TIMEOUT_S,
        )
        answer: dict[str, Any] = {}
        with contextlib.suppress(ValueError, AttributeError):
            answer = dict(r.json())
        revoked = r.status_code == 200 and answer.get("revoked") is True
        self.check(revoked, f"N revokes the person's consent {r.status_code} {answer}")
        if not revoked:
            return
        within = float(answer.get("effective_within_s") or 0)
        deadline = time.monotonic() + within + REVOCATION_WAIT_S
        got = taken()
        while got is True and time.monotonic() < deadline:
            time.sleep(2)  # until N-1's revocation list reads N's revocation
            got = taken()
        self.check(
            got is False,
            f"N-1 refuses the consent's token within {within:g} s of N's revoke {got}",
        )

    def branch_inheritance_waits_for_the_fleet(self) -> None:
        """No build serves a repository branch to its trunk's reader while N-1 serves: N-1
        knows no branch inheritance, and N applies it only once `machines.fleet_at` says
        every live process runs its migration, so both refuse the reader a branch stored
        to take the trunk's readers and serve them the trunk. N-1's access change copies
        the branch's row whole and keeps the stored value. A branch row written without
        the column, as N-1 adds one, reads undecided and N's refresher decides it. Once
        N-1 stops, N serves the reader the branch. A base build that carries the
        migration is no such replica."""
        base = self.builds["N-1"]
        if any((base.tree / "schemas" / "migrations").glob("*_branch_inheritance.sql")):
            print("  skip  branch inheritance: N-1 carries the migration")
            return
        trunk, added, older = "code-gate-main", "code-gate-26-3", "code-gate-26-1"

        def entry(namespace: str, branch: str, **column: int) -> dict[str, Any]:
            return {
                "org": self.org,
                "namespace": namespace,
                "repo": "acme/gate",
                "git_remote": "https://example.com/acme/gate.git",
                "git_branch": branch,
                "row_kind": "page",
                "classification": "standard",
                "join_policy": "open",
                "created_by": "gate",
                **column,
            }

        directory = [
            {
                "org": self.org,
                "namespace": ns,
                "owner_email": "gate",
                "kind": "code",
                "classification": "standard",
                "join_policy": "open",
                "visibility": "private",
            }
            for ns in (trunk, added, older)
        ]
        # The trunk; a branch added with the value set; one N-1 adds, without the column.
        registry = [
            entry(trunk, "main", inherits_trunk_access=2),
            entry(added, "26.3", inherits_trunk_access=1),
            entry(older, "26.1"),
        ]
        for table, rows in (("loom.namespaces", directory), ("loom.code_repos", registry)):
            lines = "\n".join(json.dumps(row) for row in rows)
            sql(self.ch_port, f"INSERT INTO {table} FORMAT JSONEachRow\n{lines}")

        def stored(namespace: str) -> str:
            return sql(
                self.ch_port,
                "SELECT inherits_trunk_access FROM loom.code_repos FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}",
                {"org": self.org, "ns": namespace},
            )

        reader = mint(
            self.org, trunk, role="viewer", subject="gate-reader@example.com", person=True
        )

        def reads(build: str, namespace: str) -> int:
            return httpx.post(
                f"{self.builds[build].url}/v1/code.index_status",
                json={"org": self.org, "namespace": namespace},
                headers={"Authorization": f"Bearer {reader}"},
                timeout=CALL_TIMEOUT_S,
            ).status_code

        time.sleep(REGISTRY_WAIT_S)  # every build reads the rows
        answers = {b: (reads(b, trunk), reads(b, added)) for b in ("N-1", "N")}
        self.check(
            all(t == 200 and a == 403 for t, a in answers.values()),
            f"each build serves the reader the trunk and refuses the branch while N-1 "
            f"serves {answers}",
        )
        maintainer = mint(self.org, added, subject="gate-maintainer@example.com", person=True)
        body = {"org": self.org, "namespace": added, "classification": "standard"}
        try:
            self.call("N-1", "code.repo.set_access", {**body, "join_policy": "open"}, maintainer)
        except AssertionError as refusal:
            first = str(refusal).partition(chr(10))[0][:200]
            self.check(False, f"N-1 sets the branch's access ({first})")
        self.check(stored(added) == "1", "N-1's access change keeps the stored value")
        deadline = time.monotonic() + 2 * REGISTRY_WAIT_S
        while stored(older) == "2" and time.monotonic() < deadline:
            time.sleep(2)  # until N's refresher decides it
        self.check(stored(older) == "1", f"N decides the branch N-1 added ({stored(older)})")
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S + REGISTRY_WAIT_S
            got = reads("N", added)
            while got == 403 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands and N asks the fleet again
                got = reads("N", added)
            self.check(got == 200, f"N serves the reader the branch once N-1 stops ({got})")
        finally:
            base.start()

    def reads_as_across(self) -> None:
        """A bot's identity labels and a source's `reads_as` mapping on a mixed fleet, which
        needs no gate: every build either applies a mapping or applies none. N registers a
        bot that declares a label, and N-1 serves the bot's own token, never 503: a label
        grants nothing N-1 would have to enforce. A mapping N stores on a mirrored source
        reads back on N, and N-1 lists the source. Sent to N-1 beside a change it knows
        (`discover_org_wide`), `reads_as` is named in `ignored_args`, and N-1's rewrite of
        the row drops the mapping, which narrows what a bot reads. The source is retired
        after the check. Skipped where N-1 maps labels on sources; the bot part is noted,
        not judged, where N registers no such bot, and the rewrite where N-1 has no
        discovery switch."""
        from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource, retired
        from server.knowledge.store import sources as sources_store

        rules = self.builds["N-1"].tree / "server" / "knowledge" / "domain" / "sources.py"
        known = rules.read_text() if rules.exists() else ""
        if 'READS_AS = "reads_as"' in known:
            print("  skip  reads_as: N-1 maps bot labels on sources")
            return
        ns = self.ident["namespace"]
        scope = {"org": self.org, "namespace": ns}

        def post(build: str, op: str, body: dict[str, Any], token: str) -> tuple[int, Any]:
            r = httpx.post(
                f"{self.builds[build].url}/v1/{op}",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_S,
            )
            with contextlib.suppress(ValueError):
                return r.status_code, r.json()
            return r.status_code, {}

        operator = mint(self.org, "*", role="platform_admin", subject="gate-operator", person=True)
        name = f"gate-desk-{uuid.uuid4().hex[:6]}"
        bot = {
            "name": name,
            "org": self.org,
            "namespace_roles": [f"{ns}=viewer"],
            "generate_key": True,
            "reads_as": ["gate"],
        }
        status, _ = post("N", "admin/bots.create", bot, operator)
        if status != 200:
            print(f"  note  N registers no labelled bot beside this N-1 ({status})")
        else:
            token = mint(self.org, ns, role="viewer", subject=f"sa:{name}")
            served, _ = post("N-1", "knowledge.search", {**scope, "query": "gate"}, token)
            self.check(served == 200, f"N-1 serves a labelled bot's own token ({served})")
            post("N", "admin/bots.disable", {"name": name}, operator)

        mapping = {"gate": ("user:desk@example.com",)}
        source = KnowledgeSource(
            **scope,
            name="gate-mapped",
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            items=[{"type": "folder", "id": "gate-folder"}],
            access=MIRRORED_ACCESS,
            reads_as=mapping,
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        rows = StoreRows(self.ch_port)
        asyncio.run(sources_store.insert_source(source, ch=rows))
        named = {**scope, "name": source.name}
        try:
            _, shown = post("N", "knowledge.source.inspect", named, self.token)
            self.check(
                shown.get("reads_as") == {"gate": ["user:desk@example.com"]},
                "N shows the mapping it stored to the namespace admin",
            )
            status, listed = post("N-1", "knowledge.source.list", scope, self.token)
            self.check(
                status == 200 and source.name in {s.get("name") for s in listed["sources"]},
                f"N-1 lists the mapped source ({status})",
            )
            if "DISCOVER_ORG_WIDE" not in known:
                print("  note  N-1 has no discovery switch to rewrite the mapped source with")
                return
            sent = {
                **named,
                "discover_org_wide": True,
                "reads_as": {"gate": ["user:x@example.com"]},
            }
            status, wrote = post("N-1", "knowledge.source.update", sent, self.token)
            self.check(
                status == 200 and "reads_as" in (wrote.get("ignored_args") or []),
                f"N-1 names reads_as it does not know in ignored_args ({status})",
            )
            _, shown = post("N", "knowledge.source.inspect", named, self.token)
            self.check(
                shown.get("discover_org_wide") is True and shown.get("reads_as") is None,
                "N-1's rewrite of the source drops the mapping",
            )
        finally:
            asyncio.run(sources_store.insert_source(retired(source, False), ch=rows))

    def run_reads_wait_for_the_fleet(self) -> None:
        """While N-1 serves, N writes no row of a run's reads and refuses no read: N-1's
        erasure has no step for the table, so N records nothing until every replica runs
        its migration, and a bot that can write is served as before. N-1 opens a run sent
        with `parent_run` and names the field in `ignored_args`, as it does any field it
        does not know. A base build that carries the migration is no such replica."""
        if any((self.builds["N-1"].tree / "schemas" / "migrations").glob("*_run_reads.sql")):
            print("  skip  run reads: N-1 carries the run reads migration")
            return
        goal = {**self.ident, "goal": "mixed-version run reads"}
        try:
            run_id = str(self.call("N", "run.begin", goal).get("run_id") or "")
            read = self.builds["N"].call(
                self.token,
                "memory.get",
                {**self.ident, "memory_key": "facts/N"},
                headers={"X-Loom-Run-Id": run_id},
            )
        except AssertionError as e:
            print(f"  {e}")
            run_id, read = "", {}
        self.check(bool(run_id) and bool(read), "N serves a writing bot's read under its run")
        held = sql(
            self.ch_port,
            "SELECT count() FROM loom.run_reads WHERE org = {org:String}",
            {"org": self.org},
        )
        self.check(held == "0", f"N records no run read while N-1 serves ({held} rows)")
        try:
            child = self.call("N-1", "run.begin", {**goal, "parent_run": run_id or "absent"})
        except AssertionError as e:
            print(f"  {e}")
            child = {}
        self.check(
            bool(child.get("run_id"))
            and "parent_run" in (child.get("ignored_args") or [])
            and not child.get("parent_run"),
            "N-1 opens a run sent with parent_run, naming the field in ignored_args",
        )

    def labelled_rows_across(self) -> None:
        """A memory row stored in `c`'s derived shadow under a label naming `r1`, seeded
        to ClickHouse as N stores it, once for no user and once for a user. A base build
        that admits no shadow row reads the shadow as a namespace nobody names: each read
        answers, and a reader of `c` and `r1` reads no shadow value and no shadow name
        through it, nor does an admin of both through a snapshot or an export of `c`, nor
        a platform admin through an org-wide export of the user. A write it takes with
        `labels` stores no row in the shadow (a base that does not know the field names it
        in `ignored_args`). While a base build without the label-write migration serves, N
        refuses the same write with a 503 `rollout_incomplete` and stores nothing. A base
        build that admits shadow rows is no such replica. While a base build without the
        write-labels gate serves, N reports `write_labels` pending: such a build stores no
        labelled write."""
        tree = self.builds["N-1"].tree
        if not any((tree / "schemas" / "migrations").glob("*_write_labels_gate.sql")):
            caps = self.call("N", "ops.capabilities", {})
            self.check(caps.get("write_labels") == "pending", "N reports write labels pending")
        admission = tree / "server" / "auth" / "namespace_labels.py"
        if admission.exists() and "def shadow_sets" in admission.read_text():
            print("  skip  labelled rows: N-1 admits shadow rows")
            return
        tag = uuid.uuid4().hex[:6]
        c, r1 = f"labels-c-{tag}", f"labels-r1-{tag}"
        token = mint(self.org, c, role="writer", subject=f"sa:labels-{tag}", also=(r1,))
        value = f"the shadow row {tag}"
        shadow, user = f"{c}~derived", f"labels-user-{tag}"
        seed = {"org": self.org, "ns": shadow, "value": value, "entry": f"{r1}#0"}
        for user_id in ("-", user):
            sql(
                self.ch_port,
                "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id,"
                " memory_key, memory_type, value, version, memory_id, label_set_id,"
                " input_namespaces) SELECT {org:String}, {ns:String}, 'gate', {user:String},"
                " '-', 'summary', 'semantic', {value:String}, 1, generateUUIDv4(), 7,"
                " [{entry:String}]",
                {**seed, "user": user_id},
            )
        at = {"org": self.org, "namespace": c, "agent": "gate"}
        admin = mint(self.org, c, role="admin", subject=f"sa:labels-admin-{tag}", also=(r1,))
        operator = mint(self.org, "*", role="platform_admin")
        export = {"org": self.org, "requester": "gate"}
        of_target = [
            ("memory.get", {**at, "memory_key": "summary"}, token),
            ("memory.list", at, token),
            ("memory.search", {**at, "query": "the shadow row"}, token),
            (
                "knowledge.search",
                {"org": self.org, "namespace": c, "query": "the shadow row"},
                token,
            ),
            ("namespace.snapshot", {"org": self.org, "namespace": c}, admin),
            ("erasure.export", {**export, "scope_type": "namespace", "scope_value": c}, admin),
        ]
        reads = [(f"the {op} of the target", op, body, caller) for op, body, caller in of_target]
        org_wide = {**export, "scope_type": "user_id", "scope_value": user}
        reads.append(
            ("the org-wide export of the row's user", "erasure.export", org_wide, operator)
        )
        for what, op, body, caller in reads:
            # A refusal shows nothing about shadow rows: each read must answer.
            try:
                text = json.dumps(self.call("N-1", op, body, caller))
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"N-1 answers {what}")
                continue
            self.check(
                value not in text and "~derived" not in text,
                f"N-1 serves no shadow row in {what}",
            )
        write = {**at, "memory_key": f"labelled-{tag}", "value": "a summary", "labels": [r1]}
        try:
            stored = self.call("N-1", "memory.set", write, token)
        except AssertionError as e:
            print(f"  {e}")
            stored = {}
        if not (tree / "server" / "memory" / "api" / "models_labels.py").exists():
            self.check(
                "labels" in (stored.get("ignored_args") or []),
                "N-1 names labels in ignored_args",
            )
        self.check(
            self.stored_rows(f"labelled-{tag}", shadow) == "0",
            "N-1 stores no row of a write sent with labels in the shadow",
        )
        if any((tree / "schemas" / "migrations").glob("*_run_reads.sql")):
            print("  skip  labelled write refusal: N-1 carries the label-write migration")
            return
        refused = httpx.post(
            f"{self.new.url}/v1/memory.set",
            json={**write, "memory_key": f"refused-{tag}"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=CALL_TIMEOUT_S,
        )
        self.check(
            refused.status_code == 503 and "rollout_incomplete" in refused.text,
            f"while N-1 serves, N refuses a labelled write ({refused.status_code})",
        )
        self.check(self.stored_rows(f"refused-{tag}") == "0", "N stores nothing of the write")

    def stored_rows(self, key: str, namespace: str = "") -> str:
        """How many `loom.memory` rows of the scenario's org hold `key`, in `namespace`
        when one is named."""
        where = " AND namespace = {ns:String}" if namespace else ""
        return sql(
            self.ch_port,
            "SELECT count() FROM loom.memory WHERE org = {org:String}"
            " AND memory_key = {key:String}" + where,
            {"org": self.org, "key": key, "ns": namespace},
        )

    def audience_across(self) -> None:
        """A `knowledge.search` sent for the audience `everyone`, in the field or the
        `X-Loom-Audience` header. N-1 serves it for the caller alone: the field is named
        in `ignored_args`, the header is not read, and neither answer echoes an audience,
        which the Python SDK, built with that audience, raises as `NotAppliedError`.
        N narrows it: `everyone` reads no ordinary namespace, so N refuses the gate's
        namespace in the words it refuses a namespace that does not exist, apart from the
        request id and the name. While N-1 serves, N reports
        `audience: pending` (rule 660 of `docs/architecture/rolling-upgrades.md`). A base
        build that carries the gate migration is no such replica."""
        if any((self.builds["N-1"].tree / "schemas" / "migrations").glob("*_audience_gate.sql")):
            print("  skip  audience: N-1 carries the audience gate")
            return
        caps = self.call("N", "ops.capabilities", {})
        self.check(caps.get("audience") == "pending", "N reports the audience pending")
        body = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "query": "mixed-version audience",
        }
        sent = {"X-Loom-Audience": "everyone"}
        try:
            field = self.call("N-1", "knowledge.search", {**body, "audience": "everyone"})
            header = self.builds["N-1"].call(self.token, "knowledge.search", body, headers=sent)
        except AssertionError as e:
            print(f"  {e}")
            field, header = {}, {}
        self.check(
            "audience" in (field.get("ignored_args") or []) and "audience" not in field,
            "N-1 serves a read sent with audience for the caller alone, naming the field",
        )
        self.check(
            bool(header) and "audience" not in header,
            "N-1 serves a read sent with X-Loom-Audience for the caller alone",
        )
        self.check(
            asyncio.run(self.audience_not_applied()),
            "the Python SDK raises NotAppliedError for the audience N-1 did not apply",
        )
        absent = f"absent-{uuid.uuid4().hex[:8]}"

        def refused(
            namespace: str, extra: dict[str, Any], headers: dict[str, str] | None
        ) -> tuple[int, str]:
            """N's status, and its refusal without the request id, `absent` read as the
            gate's namespace."""
            sent_body = {**body, **extra, "namespace": namespace}
            status, detail = self.answer("N", "knowledge.search", sent_body, headers=headers)
            words = json.dumps({k: v for k, v in detail.items() if k != "request_id"})
            return status, words.replace(absent, body["namespace"])

        for how, extra, headers in (
            ("field", {"audience": "everyone"}, None),
            ("header", {}, sent),
        ):
            status, words = refused(body["namespace"], extra, headers)
            self.check(
                status == 403 and (status, words) == refused(absent, extra, headers),
                f"N narrows a read sent with the audience in the {how}, refusing the "
                "namespace as one that does not exist",
            )

    async def audience_not_applied(self) -> bool:
        """Whether the Python SDK raises `NotAppliedError` for the audience it sends N-1 in
        `X-Loom-Audience`, which N-1 does not read."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent, NotAppliedError

        base = self.builds["N-1"].url
        async with Agent(
            **self.ident, base_url=base, api_key=self.token, audience="everyone"
        ) as agent:
            try:
                await agent.call("knowledge.search", query="mixed-version audience")
            except NotAppliedError as e:
                return "audience" in e.fields
        return False

    def audience_required_bots_wait_for_the_fleet(self) -> None:
        """While N-1 serves, N refuses to register a bot that must name an audience (422
        naming the gate migration), and N-1 refuses such a bot's token 503
        `bot_flags_pending` with a 30-second retry, since it cannot enforce the flag. Once
        N-1 stops, N registers the bot and refuses its `knowledge.search` that names no
        audience 400 `audience_required`. One sent with `X-Loom-Audience: everyone` is
        read for that audience, which reads no ordinary namespace, so N refuses the
        gate's namespace in the words it refuses a namespace that does not exist, apart
        from the request id and the name (rule 666 of
        `docs/architecture/rolling-upgrades.md`). A base build that carries the gate
        migration is no such replica."""
        from server.auth.bot_flags import REQUIRE_AUDIENCE_MIGRATION

        base = self.builds["N-1"]
        migrations = base.tree / "schemas" / "migrations"
        if any(migrations.glob("*_require_audience_gate.sql")):
            print("  skip  audience-required bots: N-1 carries the gate")
            return
        operator = mint(self.org, "*", role="platform_admin", subject="gate-operator", person=True)
        ns = self.ident["namespace"]
        flags = {"require_audience": True}
        name = f"gate-audience-{uuid.uuid4().hex[:6]}"
        token = mint(self.org, ns, role="viewer", subject=f"sa:{name}", bot_flags=flags)

        def register() -> httpx.Response:
            body = {
                "name": name,
                "org": self.org,
                "namespace_roles": [f"{ns}=viewer"],
                "generate_key": True,
                **flags,
            }
            return httpx.post(
                f"{self.new.url}/v1/admin/bots.create",
                json=body,
                headers={"Authorization": f"Bearer {operator}"},
                timeout=CALL_TIMEOUT_S,
            )

        def search(server: Server) -> httpx.Response:
            return httpx.post(
                f"{server.url}/v1/knowledge.search",
                json={"org": self.org, "namespace": ns, "query": "gate"},
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_S,
            )

        def said(r: httpx.Response) -> tuple[int, str, str | None]:
            reason = ""
            with contextlib.suppress(ValueError, AttributeError, KeyError):
                reason = str(r.json()["detail"].get("reason", ""))
            return r.status_code, reason, r.headers.get("Retry-After")

        refused = register()
        self.check(
            refused.status_code == 422
            and f"migration {REQUIRE_AUDIENCE_MIGRATION}" in refused.text,
            f"N refuses a bot that must name an audience while N-1 serves ({refused.status_code})",
        )
        if any(migrations.glob("*_bot_flags.sql")):
            got = said(search(base))
            self.check(
                got == (503, "bot_flags_pending", "30"),
                f"N-1 refuses the token of a bot that must name an audience {got}",
            )
        else:
            print("  note  N-1 reads no bot flags: a rollback to it disables the bot first")
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            saved = register()
            while saved.status_code == 422 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                saved = register()
            self.check(
                saved.status_code == 200,
                f"N registers the bot once N-1 stops ({saved.status_code})",
            )
            bare = said(search(self.new))
            self.check(
                bare[:2] == (400, "audience_required"),
                f"N refuses the bot's search that names no audience {bare}",
            )
            absent = f"absent-{uuid.uuid4().hex[:8]}"

            def withheld(namespace: str) -> tuple[int, str]:
                """N's status for the bot's search sent with the audience, and its refusal
                without the request id, `absent` read as the gate's namespace."""
                body = {"org": self.org, "namespace": namespace, "query": "gate"}
                sent = {"X-Loom-Audience": "everyone"}
                status, detail = self.answer("N", "knowledge.search", body, token, sent)
                words = json.dumps({k: v for k, v in detail.items() if k != "request_id"})
                return status, words.replace(absent, ns)

            named = withheld(ns)
            self.check(
                named[0] == 403 and named == withheld(absent),
                "N reads the bot's search sent with X-Loom-Audience for that audience, "
                f"refusing the namespace as one that does not exist ({named[0]})",
            )
        finally:
            base.start()
            with contextlib.suppress(AssertionError):
                self.call("N", "admin/bots.disable", {"name": name}, operator)

    def group_consent_across(self) -> None:
        """An org admin's group consent across the builds. N-1 reads every consent row as
        a person's own and never checks a token's `delegation_group`, so while it serves N
        refuses `delegation.admin_consent.set` 503 `rollout_incomplete` with a 30-second
        retry, writing nothing, and answers a bot's person-assertion exchange 503
        `temporarily_unavailable` with a 30-second retry, before it reads either assertion.
        Once N-1 stops, N sets the group consent and issues a member of the group a token
        that names the group; the consent is revoked before N-1 starts again. Delegation is
        turned on for the check through an override, cleared after it; the org, its
        accounts and the group are rows of their own. A base build that carries the group
        consents migration is no such replica."""
        import jwt

        from server.auth import machines

        base = self.builds["N-1"]
        if any((base.tree / "schemas" / "migrations").glob("*_group_consents.sql")):
            print("  skip  group consent: N-1 carries the group consents migration")
            return
        org, desk, group = f"mixed-gc-{uuid.uuid4().hex[:8]}", "desk", "gate-team"
        ada, bea = "ada@example.com", "bea@example.com"
        bot = f"gate-gc-{uuid.uuid4().hex[:6]}"

        def rows(table: str, *written: dict[str, Any]) -> None:
            lines = "\n".join(json.dumps(row) for row in written)
            sql(self.ch_port, f"INSERT INTO {table} FORMAT JSONEachRow\n{lines}")

        # The bot's namespace, an account of each member, which their address signs in to
        # (an active namespace they own, with no password), and the group that holds them.
        rows(
            "loom.namespaces",
            {"org": org, "namespace": desk, "owner_email": "owner@example.com"},
            *(
                {"org": org, "namespace": f"home-{p[:3]}", "owner_email": p, "contact_email": p}
                for p in (ada, bea)
            ),
        )
        rows(
            "loom.principal_groups",
            {"org": org, "group_id": group, "members": [ada, bea], "version": 1},
        )
        operator = mint(org, "*", role="platform_admin", subject="gate-operator", person=True)
        status, made = self.post_as(
            "N",
            "admin/bots.create",
            {
                "name": bot,
                "org": org,
                "namespace_roles": [f"{desk}=viewer"],
                "generate_key": True,
                "delegation": "consented",
                "redirect_uris": ["https://helper.example.com/back"],
            },
            operator,
        )
        key = str(made.get("private_key_pem") or "") if status == 200 else ""
        if not key:
            print(f"  note  N registers no consented bot beside this N-1 ({status})")
        admin = mint(org, "*", "org_admin", "lead@example.com", person=True, session_id="gate-gc")
        until = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        wanted = {"org": org, "bot": bot, "group": group, "expires_at": until}

        def set_consent() -> tuple[int, dict[str, Any]]:
            """N's answer to the org admin's set, and the detail of a refusal."""
            status, answer = self.post_as("N", "delegation.admin_consent.set", wanted, admin)
            detail = answer.get("detail")
            return status, detail if isinstance(detail, dict) else answer

        def exchange(person: str) -> tuple[int, dict[str, Any], str | None]:
            """N's answer to the bot's person-assertion exchange for `person`. Without the
            bot's key it sends placeholders, which N's gate answers before it reads them."""
            from loom.machine import MachineLogin

            actor, subject = "gate", "gate"
            if key:
                login = MachineLogin(self.new.url, bot, key_source=("LOOM_CLIENT_KEY", key))
                actor, subject = login.client_assertion(), login.person_assertion(person)
            form = {
                "grant_type": machines.TOKEN_EXCHANGE,
                "client_id": bot,
                "actor_token": actor,
                "actor_token_type": machines.JWT_TOKEN_TYPE,
                "subject_token": subject,
                "subject_token_type": machines.JWT_TOKEN_TYPE,
            }
            r = httpx.post(f"{self.new.url}/oauth/token", data=form, timeout=CALL_TIMEOUT_S)
            answer: dict[str, Any] = {}
            with contextlib.suppress(ValueError, AttributeError):
                answer = dict(r.json())
            return r.status_code, answer, r.headers.get("Retry-After")

        setting = "auth_delegation_enabled"
        self.call("N", "admin/settings.set", {"name": setting, "value": True}, operator)
        try:
            deadline = time.monotonic() + OVERRIDE_WAIT_S
            status, detail = set_consent()
            while detail.get("reason") == "delegation_disabled" and time.monotonic() < deadline:
                time.sleep(1)  # until N adopts the override
                status, detail = set_consent()
            got = (status, detail.get("reason"), detail.get("retry_after_s"))
            self.check(
                got == (503, "rollout_incomplete", 30),
                f"N refuses a group consent while N-1 serves {got}",
            )
            status, answer, retry = exchange(bea)
            got_exchange = (status, answer.get("error"), retry)
            self.check(
                got_exchange == (503, "temporarily_unavailable", "30"),
                f"N refuses a group-consent exchange while N-1 serves {got_exchange}",
            )
            if not key:
                return
            base.stop()
            try:
                deadline = time.monotonic() + REOPEN_WAIT_S
                status, detail = set_consent()
                while status == 503 and time.monotonic() < deadline:
                    time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                    status, detail = set_consent()
                self.check(
                    status == 200 and detail.get("created") is True,
                    f"N sets a group consent once N-1 stops ({status} {str(detail)[:200]})",
                )
                deadline = time.monotonic() + REOPEN_WAIT_S
                status, answer, _ = exchange(bea)
                while status == 503 and time.monotonic() < deadline:
                    time.sleep(2)  # until N's cached view of the fleet lapses
                    status, answer, _ = exchange(bea)
                claims: dict[str, Any] = {}
                with contextlib.suppress(KeyError, jwt.InvalidTokenError):  # judged below
                    token = str(answer["access_token"])
                    claims = jwt.decode(token, options={"verify_signature": False})
                refused = f"{answer.get('error', '')} {answer.get('error_description', '')}"
                self.check(
                    status == 200 and claims.get("delegation_group") == group,
                    f"N issues a group member a token naming the group once N-1 stops "
                    f"({status} {refused[:200]})",
                )
            finally:
                # No group consent is left live for N-1, which would read it as a person's.
                revoke = {"org": org, "bot": bot, "group": group}
                self.post_as("N", "delegation.admin_consent.revoke", revoke, admin)
                base.start()
        finally:
            self.call("N", "admin/settings.set", {"name": setting, "clear": True}, operator)

    def consent_audiences_wait_for_the_fleet(self) -> None:
        """While N-1 serves, N refuses a consented bot's consent link that asks for
        audiences 503 `rollout_incomplete` with a 30-second retry, and serves one that
        asks for none, which the person approves through N-1 with no audience stored: N-1
        mints the tokens of a consent unbound, reading as the person for any audience.
        Once N-1 stops, N serves the link with its audiences, and the person's approval
        through N gives the bot a token bound to the audience, which N-1, started again
        as in a rollback, refuses 403 `audience_bound` under another audience where it
        carries the audience gate (rule 683 of `docs/architecture/rolling-upgrades.md`).
        Delegation is turned on for the case and cleared after it. A base build that
        carries the migration, or serves no delegation, is no such replica."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_consent_audiences.sql")):
            print("  skip  consent audiences: N-1 carries the migration")
            return
        if not any(migrations.glob("*_delegation_gate.sql")):
            print("  skip  consent audiences: N-1 serves no delegation")
            return
        operator = mint(self.org, "*", role="platform_admin", subject="gate-operator", person=True)
        ns = self.ident["namespace"]
        name = f"gate-consent-{uuid.uuid4().hex[:6]}"
        back = "https://bot.example.com/loom/return"
        person = "ada@example.com"
        bot = {
            "name": name,
            "org": self.org,
            "namespace_roles": [f"{ns}=viewer"],
            "generate_key": True,
            "delegation": "consented",
            "redirect_uris": [back],
        }
        key_pem = str(self.call("N", "admin/bots.create", bot, operator).get("private_key_pem"))
        token = mint(self.org, ns, role="viewer", subject=f"sa:{name}")
        session = mint(
            self.org,
            ns,
            "viewer",
            person,
            person=True,
            session_id="gate-audiences",
            first_party=True,
        )

        def post(build: str, path: str, body: dict[str, Any], bearer: str) -> httpx.Response:
            return httpx.post(
                f"{self.builds[build].url}{path}",
                json=body,
                headers={"Authorization": f"Bearer {bearer}"},
                timeout=CALL_TIMEOUT_S,
            )

        def answer(r: httpx.Response, key: str) -> Any:
            with contextlib.suppress(ValueError, AttributeError, KeyError):
                return r.json()[key]
            return None

        def link(audiences: list[str]) -> tuple[int, str, str | None, str]:
            """N's status, refusal reason, retry and, when served, the link's state."""
            body = {
                "platform_user_hint": person,
                "return_url": back,
                "code_challenge": PKCE_CHALLENGE,
                **({"audiences": audiences} if audiences else {}),
            }
            r = post("N", "/v1/delegation.consent_link", body, token)
            detail = answer(r, "detail")
            reason = str(detail.get("reason", "")) if isinstance(detail, dict) else ""
            url = str(answer(r, "url") or "")
            state = parse_qs(urlsplit(url).query).get("state", [""])[0]
            return r.status_code, reason, r.headers.get("Retry-After"), state

        def approved(build: str, state: str) -> tuple[int, dict[str, Any]]:
            """The person's approval of the link `state` through `build`."""
            r = post(build, "/v1/delegation.grant", {"org": self.org, "state": state}, session)
            body = answer(r, "consent_id")
            return r.status_code, dict(r.json()) if body else {}

        def stored(consent_id: str) -> Any:
            """The audiences N lists for the person's consent `consent_id`."""
            r = post("N", "/v1/delegation.list", {"org": self.org}, session)
            rows = answer(r, "delegations") or []
            return next(
                (row.get("audiences") for row in rows if row.get("consent_id") == consent_id), None
            )

        setting = "auth_delegation_enabled"
        self.call("N", "admin/settings.set", {"name": setting, "value": True}, operator)
        base = self.builds["N-1"]
        try:
            time.sleep(OVERRIDE_WAIT_S)  # until every process reads the override
            plain = link([])
            self.check(
                plain[0] == 200,
                f"N serves a consent link that asks for no audience while N-1 serves {plain[:3]}",
            )
            status, grant = approved("N-1", plain[3])
            got = stored(str(grant.get("consent_id", "")))
            self.check(
                status == 200 and got == [],
                f"N-1 approves N's link that asks for no audience and stores none {status} {got}",
            )
            got = link(["everyone"])
            self.check(
                got[:3] == (503, "rollout_incomplete", "30"),
                f"N refuses a consent link that asks for audiences while N-1 serves {got[:3]}",
            )
            base.stop()
            try:
                deadline = time.monotonic() + REOPEN_WAIT_S
                got = link(["everyone"])
                while got[0] == 503 and time.monotonic() < deadline:
                    time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                    got = link(["everyone"])
                self.check(
                    got[0] == 200,
                    f"N serves the consent link's audiences once N-1 stops {got[:3]}",
                )
                bound = (
                    self._bound_token(name, key_pem, back, approved("N", got[3])[1])
                    if got[0] == 200
                    else ""
                )
            finally:
                base.start()
            if not bound:
                return  # a check above failed: N bound no token
            if not any(migrations.glob("*_audience_gate.sql")):
                print("  skip  consent audiences: N-1 reads no audience to refuse")
                return
            body = {"org": self.org, "namespace": ns, "query": "mixed-version audience"}
            r = httpx.post(
                f"{base.url}/v1/knowledge.search",
                json=body,
                headers={"Authorization": f"Bearer {bound}", "X-Loom-Audience": "public"},
                timeout=CALL_TIMEOUT_S,
            )
            detail = answer(r, "detail")
            reason = detail.get("reason") if isinstance(detail, dict) else None
            self.check(
                (r.status_code, reason) == (403, "audience_bound"),
                f"N-1 refuses another audience on a token N bound {r.status_code} {reason}",
            )
        finally:
            self.call("N", "admin/settings.set", {"name": setting, "clear": True}, operator)
            with contextlib.suppress(AssertionError):
                self.call("N", "admin/bots.disable", {"name": name}, operator)

    def _bound_token(self, name: str, key_pem: str, back: str, grant: dict[str, Any]) -> str:
        """The access token N issues bot `name` for the code of the approval `grant`
        (`delegation.grant`'s answer), bound to the consent's one audience; '' when N
        issues no bound token."""
        from server.auth import machines

        code = parse_qs(urlsplit(str(grant.get("redirect_url", ""))).query).get("code", [""])[0]
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": back,
            "code_verifier": PKCE_VERIFIER,
            "client_id": name,
            "client_assertion_type": machines.ASSERTION_TYPE,
            "client_assertion": self.client_assertion("N", name, key_pem),
        }
        r = httpx.post(f"{self.new.url}/oauth/token", data=form, timeout=CALL_TIMEOUT_S)
        body: dict[str, Any] = {}
        with contextlib.suppress(ValueError, AttributeError):
            body = dict(r.json())
        self.check(
            r.status_code == 200 and body.get("aud_principal") == "everyone",
            f"N binds the token of a consent of one audience to it {r.status_code} "
            f"{body.get('aud_principal', body.get('error'))}",
        )
        return str(body.get("access_token", "")) if r.status_code == 200 else ""

    def default_label_across(self) -> None:
        """A namespace's default label, set through N while N-1 serves. A base build that
        cannot read label settings would serve the namespace to every reader, so N refuses
        the change, its dry run included, with a 503, a 30-second retry and reason
        `rollout_incomplete`, and stores nothing. A base build that reads them and does
        not apply a default label answers the namespace as missing to every caller: N sets
        the label after its dry run, N-1 refuses a read of the namespace by a caller that
        reads the namespace the label names, which N serves, and N refuses the read to a
        caller that does not. Skipped where N-1 sets default labels as N does."""
        tree = self.builds["N-1"].tree
        if (tree / "server" / "identity" / "app" / "label_settings.py").exists():
            print("  skip  default label: N-1 sets default labels")
            return
        org = f"mixed-label-{uuid.uuid4().hex[:8]}"
        boss = mint(org, "*", role="org_admin")
        team, hr, owner = "team", "hr", "owner@example.com"
        for name in (team, hr):
            body = {"org": org, "namespace": name, "owner_email": owner}
            self.call("N", "namespace.register", body, boss)
        key = {"org": org, "namespace": team, "agent": "gate", "memory_key": "facts/labelled"}
        self.call("N", "memory.set", {**key, "value": "read beside hr alone"}, boss)
        change = {"org": org, "namespace": team, "owner_email": owner, "default_label": [hr]}
        if not any((tree / "schemas" / "migrations").glob("*_label_state.sql")):
            status, detail = self.answer(
                "N", "namespace.register", {**change, "dry_run": True}, token=boss
            )
            self.check(
                (status, detail.get("retry_after_s"), detail.get("reason"))
                == (503, 30, "rollout_incomplete"),
                "N refuses a default label with a 503 and a 30-second retry while N-1 cannot "
                f"read it ({status} {detail.get('reason')})",
            )
            stored = self.call("N", "namespace.get", {"org": org, "namespace": team}, boss)
            self.check(
                stored.get("label_settings") is None,
                "N stores no default label while N-1 cannot read it",
            )
            return
        try:
            dry = self.call("N", "namespace.register", {**change, "dry_run": True}, boss)
            sha = str((dry.get("label_preview") or {}).get("preview_sha256") or "")
            self.call("N", "namespace.register", {**change, "preview_sha256": sha}, boss)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N sets a default label after its dry run while N-1 serves")
            return
        holder = mint(org, "*", role="viewer", subject="sa:mixed-version-holder")
        lacking = mint(org, team, role="viewer", subject="sa:mixed-version-lacking")

        def settled(build: str, token: str, want: int) -> int:
            """The status `build` answers the labelled memory's read with: `want` once the
            build read the label, within `LINK_WAIT_S` of the change."""
            deadline = time.monotonic() + LINK_WAIT_S
            while (got := self.answer(build, "memory.get", key, token=token)[0]) != want:
                if time.monotonic() > deadline:
                    break
                time.sleep(0.5)
            return got

        got = settled("N-1", holder, 403)
        self.check(got == 403, f"N-1 answers a namespace with a default label as missing ({got})")
        got = settled("N", holder, 200)
        served = got == 200 and self.builds["N"].call(holder, "memory.get", key).get("found")
        self.check(served is True, f"N serves it to a caller that reads the label ({got})")
        got = settled("N", lacking, 403)
        self.check(got == 403, f"N refuses it to a caller that does not ({got})")

    def answer_sets_across(self) -> None:
        """A chat answer whose `loom` object names a namespace its asker cannot read. N
        answers over the home namespace alone, naming it in `namespaces_read` and counting
        the other in `namespaces_unread_count`. A base build that does not read the object
        answers without either field, which the Python SDK raises as `NotAppliedError`
        (rule 879 of `docs/architecture/rolling-upgrades.md`). The SDK sends an audience
        in the `X-Loom-Audience` header too, which such a base build refuses before the
        answer starts; one older than that refusal answers without the echo. A base build
        that reads the object is no such replica."""
        models = self.builds["N-1"].tree / "server" / "assistant" / "api" / "models.py"
        if "namespaces_read" in models.read_text():
            print("  skip  answer sets: N-1 reads the loom object")
            return
        token = self.granted_asker("gate-asker@example.com")
        if token is None:
            return
        named = [f"absent-{uuid.uuid4().hex[:8]}"]
        body = {
            "messages": [{"role": "user", "content": "What changed this week?"}],
            "loom": {"namespaces": named},
        }
        echo = ("namespaces_read", "namespaces_unread_count")
        status, answer = self.chat("N", token, body)
        self.check(
            status == 200 and [answer.get(k) for k in echo] == [[self.ident["namespace"]], 1],
            f"N answers over the home namespace and counts the name it left out ({status})",
        )
        status, answer = self.chat("N-1", token, body)
        self.check(
            status == 200 and not set(echo) & set(answer),
            f"N-1 answers a chat request naming namespaces without the echo ({status})",
        )
        self.check(
            asyncio.run(self.asked_of_base(token, namespaces=named)) == "not_applied:namespaces",
            "the Python SDK raises NotAppliedError for the namespaces N-1 did not read",
        )
        runtime = self.builds["N-1"].tree / "server" / "assistant" / "app" / "runtime.py"
        refuses = "assistant_audience_unsupported" in runtime.read_text()
        outcome = asyncio.run(self.asked_of_base(token, audience="everyone"))
        self.check(
            outcome == ("assistant_audience_unsupported" if refuses else "not_applied:audience"),
            f"N-1 answers no text for an audience the Python SDK sends ({outcome or 'answered'})",
        )

    def granted_asker(self, subject: str) -> str | None:
        """A person's viewer token for `subject` once N grants it viewer on the gate's
        namespace, or None, the failure recorded, when N refuses the grant. An answer reads
        under a token delegated from its asker's, and that token carries a namespace only
        where the asker's subject holds a grant (`server.auth.delegation.delegate`): the
        gate's own token reaches the namespace by its claim, with no grant, and N refuses
        its ask 403 `no_read`."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        try:
            self.call("N", "grants.create", {**scope, "subject": subject, "role": "viewer"})
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, f"N grants {subject} a read of the gate's namespace")
            return None
        return mint(self.org, scope["namespace"], "viewer", subject=subject, person=True)

    def chat(self, build: str, token: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """`build`'s status and whole chat answer to `body` on the gate's namespace, asked
        again while a 403 says the asker's new grant is not read yet."""
        deadline = time.monotonic() + SETTLE_S
        headers = {"Authorization": f"Bearer {token}", "X-Loom-Namespace": self.ident["namespace"]}
        while True:
            r = httpx.post(
                f"{self.builds[build].url}/v1/assistant/chat/completions",
                json=body,
                headers=headers,
                timeout=CALL_TIMEOUT_S,
            )
            answer: dict[str, Any] = {}
            with contextlib.suppress(ValueError, TypeError):
                answer = dict(r.json())
            if r.status_code != 403 or time.monotonic() > deadline:
                return r.status_code, answer
            time.sleep(2)

    async def asked_of_base(self, token: str, **asked: Any) -> str:
        """What the Python SDK raises for an answer asked of N-1 with `asked`:
        `not_applied:` and the fields a `NotAppliedError` names, another error's reason
        (its code when it names none), or '' for an answer it took."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent, LoomError, NotAppliedError

        base = self.builds["N-1"].url
        async with Agent(**self.ident, base_url=base, api_key=token) as agent:
            try:
                await agent.assistant.ask("What changed this week?", **asked)
            except NotAppliedError as e:
                return "not_applied:" + ",".join(e.fields)
            except LoomError as e:
                return str(e.detail.get("reason") or e.code)
        return ""

    def access_lists_wait_for_the_fleet(self) -> None:
        """N reports `access_lists: pending` and refuses a mirrored assignment, its
        preview included, 503 `rollout_incomplete` with a 30-second retry, while N-1
        serves: N-1 reads a copy's access list as unread and drops it on its next
        rewrite. Nothing is written, so N lists no source of the name. An N-1 that serves
        the assignment does not read `access`: the same call stores a source every reader
        of the namespace reads and names `access` in `ignored_args`, and that source is
        removed after the check. One with no such op answers 404, which is printed and
        not judged. A base build that carries the gate migration is no such replica."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_access_lists_gate.sql")):
            print("  skip  access=mirrored: N-1 stores access lists")
            return
        caps = self.call("N", "ops.capabilities", {})
        self.check(
            caps.get("access_lists") == "pending", "N reports access lists pending while N-1 serves"
        )
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        body = {
            **scope,
            "name": "gate-lists",
            "worker_subject": "sa:mixed-version-worker",
            "reader": "pages",
            "ref": "gate-1",
            "generation": 1,
            "profile_digest": "0" * 64,
            "selection": "selected",
            "items": [{"id": "page-1"}],
            "access": "mirrored",
        }
        for op in ("knowledge.source.worker_assign_preview", "knowledge.source.worker_assign"):
            status, detail = self.answer("N", op, body)
            refused = (status, detail.get("retry_after_s"), detail.get("reason"))
            self.check(
                refused == (503, 30, "rollout_incomplete"),
                f"N refuses {op} with access=mirrored while N-1 serves {refused}",
            )
        listed = self.call("N", "knowledge.source.list", scope)
        self.check(
            all(s.get("name") != "gate-lists" for s in listed.get("sources") or []),
            "N lists no source of a refused mirrored assignment",
        )
        op = "knowledge.source.worker_assign"
        try:
            old = self.call("N-1", op, body)
        except AssertionError as refusal:
            if _no_such_op(refusal, op):
                print(f"  note  N-1 serves no {op}")
            else:
                first = str(refusal).partition(chr(10))[0][:200]
                self.check(False, f"N-1 stores a mirrored assignment namespace-wide ({first})")
            return
        try:
            self.check(
                "access" in (old.get("ignored_args") or []),
                "N-1 names access in ignored_args of the assignment it stores namespace-wide",
            )
        finally:
            # The later checks run with no assigned source of the name in the store.
            self.call(
                "N-1",
                "knowledge.source.remove",
                {**scope, "name": "gate-lists", "confirm": "gate-lists"},
            )

    def person_sources_wait_for_the_fleet(self) -> None:
        """N refuses a person erasure whose scope names an upstream id, 503 `OVERLOADED`
        `rollout_incomplete` with a 30-second retry, while N-1 serves: a build before the
        person sources gate reads no upstream id in a stored scope and has no code-row
        step, so it would resume the saga and leave the person's change-history rows. The
        refusal comes before the saga is registered: no keep-out entry of the org holds a
        hash. Once N-1 stops, N accepts the same request, and the entry its saga writes
        holds the upstream id's hash; N-1 then starts again beside it, as a replica rolled
        back to it does (`person_entry_on_the_base`). The request is the one a preview of
        a namespace of its own by email builds, with the upstream id added: the saga it
        starts fences no namespace a later case reads. A base build that carries the gate
        migration is no such replica."""
        base = self.builds["N-1"]
        migrations = base.tree / "schemas" / "migrations"
        if any(migrations.glob("*_person_erasure_sources_gate.sql")):
            print("  skip  person erasure by upstream id: N-1 reads a person's upstream ids")
            return
        ns = "mixed-person"
        admin = mint(self.org, ns)
        email = "person@example.com"
        preview = {"org": self.org, "namespaces": [ns], "identifiers": {"emails": [email]}}
        answer = self.call("N", "erasure.speaker_preview", preview, admin)
        scope = {
            "preview_id": answer.get("preview_id"),
            "namespaces": [ns],
            "identifiers": {"emails": [email], "upstream_ids": ["github:gate-person"]},
        }
        body = {
            "org": self.org,
            "scope_type": "speaker",
            "scope_value": json.dumps(scope, separators=(",", ":")),
            "requester": "ops@example.com",
            "preview_sha256": answer.get("preview_sha256"),
        }
        status, detail = self.answer("N", "erasure.request", body, admin)
        refused = (status, detail.get("code"), detail.get("retry_after_s"), detail.get("reason"))
        self.check(
            refused == (503, "OVERLOADED", 30, "rollout_incomplete"),
            f"N refuses a person erasure by upstream id while N-1 serves {refused}",
        )
        entries = sql(
            self.ch_port,
            "SELECT count() FROM loom.speaker_suppressions WHERE org = {org:String}",
            {"org": self.org},
        )
        self.check(
            entries == "0", f"N writes no keep-out entry for the refused erasure ({entries})"
        )
        held = False
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            status, detail = self.answer("N", "erasure.request", body, admin)
            while status == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands, or its last beat leaves the live window
                status, detail = self.answer("N", "erasure.request", body, admin)
            self.check(
                status == 200,
                "N accepts the person erasure by upstream id once N-1 has stopped "
                f"({status} {detail.get('reason')})",
            )
            if status == 200:
                deadline = time.monotonic() + ENTRY_WAIT_S
                while not (held := self.uid_entries() > 0) and time.monotonic() < deadline:
                    time.sleep(1)
                self.check(held, "the keep-out entry N's saga writes holds the upstream id's hash")
        finally:
            base.start()
        if held:
            self.person_entry_on_the_base(ns, admin)

    def uid_entries(self) -> int:
        """The org's active keep-out entries that hold an upstream id's hash."""
        return int(
            sql(
                self.ch_port,
                "SELECT count() FROM loom.speaker_suppressions FINAL WHERE org = {org:String} "
                "AND state = 'active' AND notEmpty(uid_sha256)",
                {"org": self.org},
            )
        )

    def person_entry_on_the_base(self, ns: str, admin: str) -> None:
        """N-1 serving beside the keep-out entry N wrote with an upstream id's hash, as a
        replica rolled back to it does. The runbook's rollback check counts the entry. A
        base build that runs the keep-out of upstream ids (migration 296) lists it with its
        upstream id, from the same read its writes' keep-out applies; one that does not is
        the rollback that check refuses, noted and not judged."""
        counted = int(sql(self.ch_port, UID_ROLLBACK_CHECK))
        self.check(
            counted > 0, f"the runbook's rollback check counts the entry N wrote ({counted})"
        )
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if not any(migrations.glob("*_keep_out_upstream_ids.sql")):
            print("  note  N-1 reads no upstream id: the runbook's check refuses a rollback to it")
            return
        listed = self.call(
            "N-1", "erasure.suppressions_list", {"org": self.org, "namespace": ns}, admin
        )
        ids = [
            (e.get("identifiers") or {}).get("upstream_ids") for e in listed.get("entries") or []
        ]
        self.check(ids == [1], f"N-1 lists the entry N wrote with its upstream id ({ids})")

    def assigned_retention_waits_for_the_fleet(self) -> None:
        """N refuses retention and a first-run window on a source assigned to a worker
        subject, 503 `rollout_incomplete` with a 30-second retry, while N-1 serves, and
        answers a dry run: N-1 applies neither to such a source's uploads. N-1 refuses the
        retention (`not_governable`), and both builds list the source with no retention and
        no window, since nothing was written. The source is removed after the check. An N
        that assigns no source while N-1 serves is printed and not judged, and a base build
        that carries the window migration is no such replica."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_source_controls_backfill.sql")):
            print("  skip  assigned retention: N-1 reads a first-run window")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        at = {**scope, "name": "gate-window"}
        assignment = {
            **at,
            "worker_subject": "sa:mixed-version-worker",
            "reader": "pages",
            "ref": "gate-2",
            "generation": 1,
            "profile_digest": "0" * 64,
            "selection": "selected",
            "items": [{"id": "page-1"}],
        }
        status, detail = self.answer("N", "knowledge.source.worker_assign", assignment)
        if status != 200:
            print(f"  note  N assigns no source while N-1 serves ({status} {detail.get('reason')})")
            return
        op = "knowledge.source.set_retention"
        try:
            for sent in ({"retention_days": 30}, {"backfill_days": 30}):
                status, detail = self.answer("N", op, {**at, **sent})
                refused = (status, detail.get("retry_after_s"), detail.get("reason"))
                self.check(
                    refused == (503, 30, "rollout_incomplete"),
                    f"N refuses {sorted(sent)} on an assigned source while N-1 serves {refused}",
                )
            preview = self.answer("N", op, {**at, "retention_days": 30, "dry_run": True})
            self.check(
                preview[0] == 200, f"N previews an assigned source's retention ({preview[0]})"
            )
            status, detail = self.answer("N-1", op, {**at, "retention_days": 30})
            self.check(
                (status, detail.get("reason")) == (422, "not_governable"),
                f"N-1 refuses retention on an assigned source ({status} {detail.get('reason')})",
            )
            for build in self.builds:
                listed = self.call(build, "knowledge.source.list", scope).get("sources") or []
                entry = next((s for s in listed if s.get("name") == "gate-window"), {})
                # A base build that lists no assigned source is not judged on it.
                shown = bool(entry) or build == "N-1"
                self.check(
                    shown
                    and not entry.get("retention_days")
                    and entry.get("backfill_days") is None,
                    f"{build} lists the assigned source with no retention or window",
                )
        finally:
            self.call("N", "knowledge.source.remove", {**at, "confirm": "gate-window"})

    def setting_saved(self, operator: str, name: str, value: Any) -> tuple[int, str]:
        """The status N answers a save of `name`=`value` with, and its refusal's reason."""
        r = httpx.post(
            f"{self.new.url}/v1/admin/settings.set",
            json={"name": name, "value": value},
            headers={"Authorization": f"Bearer {operator}"},
            timeout=CALL_TIMEOUT_S,
        )
        reason = ""
        with contextlib.suppress(ValueError, AttributeError, KeyError):
            reason = r.json()["detail"].get("reason", "")
        return r.status_code, reason

    def workstream_briefs_across(self) -> None:
        """A workstream brief both builds save, each from its own branch. The revisions
        view fills a revision's repository and branch from the head row every build
        writes, so N serves both branches, and N-1 still reads both revisions. N-1's
        erasure has no step for a workstream mark, so N refuses a close with a 503 and a
        30-second retry while N-1 serves; a base build that carries the marks table is no
        such replica."""
        key = {**self.ident, "brief_key": "work/mixed"}
        for label, branch in (("N-1", "release/1.0"), ("N", "main")):
            sections = {"status": f"saved by {label}"}
            body = {**key, "repo": "org/gate", "branch": branch, "sections": sections}
            self.call(label, "session.brief_save", body)
        self.check(
            self.call("N", "session.brief_get", key).get("branches") == ["release/1.0", "main"],
            "N serves the branches both builds saved a workstream brief from",
        )
        old = self.call("N-1", "session.brief_get", key)
        self.check(
            old.get("found") is True and old.get("revision") == 2,
            "N-1 reads the workstream brief both builds saved",
        )
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_session_brief_workstreams.sql")):
            print("  skip  session.brief_close: N-1 has the marks table")
            return
        self.check(
            self.refusal("N", "session.brief_close", {**key, "state": "closed"}) == (503, 30),
            "N refuses a workstream close with a 503 and a 30-second retry while N-1 serves",
        )

    def relation_fields_across(self) -> None:
        """A relation field sent to `namespace.register_ontology`. N-1 does not know it:
        it names the field in `ignored_args` and stores none. While N-1 serves, N refuses
        the same call with a 503, a 30-second retry and reason `rollout_incomplete`, and
        still registers an entry with no relation field. Skipped where N-1's models
        declare the field: it then stores it as N does."""
        models = self.builds["N-1"].tree / "server" / "identity" / "api"
        models /= "models_namespace_catalog.py"
        if models.is_file() and "inverse:" in models.read_text():
            print("  skip  relation fields on N-1: N-1 declares them")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        body = {**scope, "kind": "relation_verb", "name": "closes", "inverse": "closed_by"}
        old = self.call("N-1", "namespace.register_ontology", body)
        self.check(
            "inverse" in (old.get("ignored_args") or []),
            "N-1 names a relation field it does not know in ignored_args",
        )
        listed = self.call(
            "N",
            "namespace.list_ontology",
            {**scope, "kind": "relation_verb", "origin": "namespace"},
        )
        stored = {e.get("name"): e for e in listed.get("entries") or []}
        self.check(
            stored.get("closes", {}).get("inverse") == "",
            "N-1 stores the entry without the relation field",
        )
        status, detail = self.answer("N", "namespace.register_ontology", body)
        self.check(
            (status, detail.get("retry_after_s"), detail.get("reason"))
            == (503, 30, "rollout_incomplete"),
            "N refuses a relation field with a 503 and a 30-second retry while N-1 serves",
        )
        plain = {**scope, "kind": "entity_type", "name": "service"}
        self.check(
            self.refusal("N", "namespace.register_ontology", plain)[0] == 200,
            "N registers an entry with no relation field while N-1 serves",
        )

    def entity_types_across(self) -> None:
        """A writer's entity types, in a namespace that accepts `service` and `team`. N-1
        does not know `entity_types`: it stores the write and names the field in
        `ignored_args`, as it names `with_entity_types` beside the read it serves. A type
        row N-1 writes carries `typed_at` 0: N serves its type, then the type a write of the
        same value stores, which outvotes it though N-1's sorts first, and clears it for a
        write of that value with `{}`. N-1 then reads the type rows N wrote, `typed_at` and
        the clears among them: it leaves the clears out and takes a row's first type by
        name (rule 890). Skipped where N-1 declares the field. A namespace of its own: each
        build caches a namespace's vocabulary for a minute, so one N-1 read before the
        types are registered would serve none."""
        tag = uuid.uuid4().hex[:8]
        typed, other = f"billing {tag}", f"ledger {tag}"
        scope = {"org": self.org, "namespace": f"mixed-types-{tag}"}
        token = mint(self.org, scope["namespace"])
        for name in ("service", "team"):
            body = {**scope, "kind": "entity_type", "name": name}
            self.call("N", "namespace.register_ontology", body, token)
        ident = {**self.ident, **scope}
        write = {
            **ident,
            "memory_key": "types",
            "value": f"{typed} reads from {other}.",
            "entities": [typed, other],
            "entity_types": {typed: "team"},
        }
        read = {**ident, "memory_key": "types", "with_entity_types": True}
        old = self.call("N-1", "memory.set", write, token)
        if "entity_types" not in (old.get("ignored_args") or []):
            print("  skip  a writer's entity types on N-1: N-1 declares the field")
            return
        self.check(bool(old.get("memory_id")), "N-1 stores a write whose entity_types it ignores")
        got = self.call("N-1", "memory.get", read, token)
        self.check(
            "with_entity_types" in (got.get("ignored_args") or []) and "entity_types" not in got,
            "N-1 names with_entity_types in ignored_args and answers no entity_types",
        )
        # The type row an N-1 extraction writes for the row: its named columns, no typed_at.
        sql(
            self.ch_port,
            "INSERT INTO loom.entity_type_rows (org, namespace, memory_id, user_id,"
            " content_sha256, agent, session_id, memory_key, entity, entity_type)"
            " SELECT org, namespace, memory_id, user_id, content_sha256, agent, session_id,"
            " memory_key, {entity:String}, 'service' FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
            " AND tombstoned_at IS NULL",
            {"org": self.org, "ns": scope["namespace"], "key": "types", "entity": typed},
        )
        got = self.call("N", "memory.get", read, token)
        self.check(
            got.get("entity_types") == {typed: "service"},
            f"N serves the type of a row N-1 typed at typed_at 0 ({got.get('entity_types')})",
        )
        self.call("N", "memory.set", write, token)
        got = self.call("N", "memory.get", read, token)
        self.check(
            got.get("entity_types") == {typed: "team"},
            "N serves the type a write of the same value stores over N-1's earlier one"
            f" ({got.get('entity_types')})",
        )
        self.call("N", "memory.set", {**write, "entity_types": {}}, token)
        got = self.call("N", "memory.get", read, token)
        self.check(
            got.get("entity_types") == {},
            f"N clears the type for the same value written with {{}} ({got.get('entity_types')})",
        )
        related = self.call("N-1", "facts.related", {**scope, "entity": typed}, token)
        self.check(
            related.get("entity_type") == "service",
            "N-1 reads the type rows N wrote, clears among them, and takes the row's first"
            f" type by name ({related.get('entity_type')!r})",
        )

    def branch_access_across(self) -> None:
        """A branch's `inherits_trunk_access` sent to `code.repo.set_access`, on a standard
        repository whose trunk and branch rows the gate writes, the branch set not to take
        the trunk's readers. N-1 does not know the field: sent alone, it refuses the call
        with a 422, as it needs a classification and a join policy, and writes nothing;
        sent with them, it names the field in `ignored_args` and writes the access over a
        copy of the row, so the stored value stays. N sets the field alone. Skipped where
        N-1's set_access declares the field: it then stores it as N does."""
        models = self.builds["N-1"].tree / "server" / "code" / "api" / "models_repos.py"
        text = models.read_text() if models.is_file() else ""
        accepted = text.partition("class CodeRepoSetAccessInput")[2].partition("\nclass ")[0]
        if "inherits_trunk_access" in accepted:
            print("  skip  a branch's trunk readers on N-1: N-1 declares the field")
            return
        tag = uuid.uuid4().hex[:8]
        org, repo = f"mixed-repos-{tag}", f"acme/gate-{tag}"
        trunk, branch = f"code-gate-{tag}", f"code-gate-{tag}-1-0"
        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        access = {"classification": "standard", "join_policy": "approval"}
        stamps = {"created_at": now, "updated_at": now}
        # The trunk undecided (2), the branch set not to take its readers (0).
        for namespace, ref, value in ((trunk, "main", 2), (branch, "release/1.0", 0)):
            directory = {
                **access,
                **stamps,
                "org": org,
                "namespace": namespace,
                "owner_email": "",
                "description": f"{repo} @ {ref}",
                "tags": ["code"],
                "kind": "code",
            }
            entry = {
                **access,
                **stamps,
                "org": org,
                "namespace": namespace,
                "repo": repo,
                "git_remote": f"https://example.com/{repo}.git",
                "git_branch": ref,
                "row_kind": "page",
                "inherits_trunk_access": value,
                "created_by": "mixed-version",
                "active": True,
                "version": time.time_ns(),
            }
            for table, row in (("loom.namespaces", directory), ("loom.code_repos", entry)):
                sql(self.ch_port, f"INSERT INTO {table} FORMAT JSONEachRow\n{json.dumps(row)}")

        def stored() -> str:
            return sql(
                self.ch_port,
                "SELECT inherits_trunk_access FROM loom.code_repos FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String}",
                {"org": org, "ns": branch},
            )

        token, scope = mint(org, branch), {"org": org, "namespace": branch}
        alone = {**scope, "inherits_trunk_access": True}
        status, _ = self.answer("N-1", "code.repo.set_access", alone, token)
        self.check(
            (status, stored()) == (422, "0"),
            f"N-1 refuses a branch's trunk readers sent alone with a 422 ({status})",
        )
        old = self.call("N-1", "code.repo.set_access", {**alone, **access}, token)
        self.check(
            "inherits_trunk_access" in (old.get("ignored_args") or []),
            "N-1 names a branch's trunk readers in ignored_args",
        )
        self.check(stored() == "0", "N-1 keeps the branch's stored trunk readers")
        new = self.call("N", "code.repo.set_access", alone, token)
        self.check(
            (new.get("inherits_trunk_access"), stored()) == (True, "1"),
            "N sets a branch's trunk readers alone",
        )

    def repo_audience_across(self) -> None:
        """A repository's `audience_grants` sent to `code.repo.set_access` on a standard
        trunk whose directory and registry rows the gate writes. N-1 does not know the
        field: it names it in `ignored_args`, applies the access sent beside it and stores
        no audience row. N stores it, and N-1, which reads no audience grant, still
        refuses a code search of the repository under that group while serving the
        caller alone: no audience reads more than the org-readable code there, which is
        narrower (skipped where N-1 carries no audience gate, as it then serves every
        audience for the caller alone). Skipped where N-1's set_access declares the
        field: it then stores it as N does."""
        models = self.builds["N-1"].tree / "server" / "code" / "api" / "models_repos.py"
        text = models.read_text() if models.is_file() else ""
        accepted = text.partition("class CodeRepoSetAccessInput")[2].partition("\nclass ")[0]
        if "audience_grants" in accepted:
            print("  skip  a repository's audience grants on N-1: N-1 declares the field")
            return
        tag = uuid.uuid4().hex[:8]
        org, repo, trunk = f"mixed-audience-{tag}", f"acme/aud-{tag}", f"code-aud-{tag}"
        now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        access = {"classification": "standard", "join_policy": "approval"}
        stamps = {"created_at": now, "updated_at": now}
        directory = {
            **access,
            **stamps,
            "org": org,
            "namespace": trunk,
            "owner_email": "",
            "description": f"{repo} @ main",
            "tags": ["code"],
            "kind": "code",
        }
        entry = {
            **access,
            **stamps,
            "org": org,
            "namespace": trunk,
            "repo": repo,
            "git_remote": f"https://example.com/{repo}.git",
            "git_branch": "main",
            "row_kind": "page",
            "inherits_trunk_access": 2,
            "created_by": "mixed-version",
            "active": True,
            "version": time.time_ns(),
        }
        for table, row in (("loom.namespaces", directory), ("loom.code_repos", entry)):
            sql(self.ch_port, f"INSERT INTO {table} FORMAT JSONEachRow\n{json.dumps(row)}")

        def stored() -> str:
            return sql(
                self.ch_port,
                "SELECT arrayStringConcat(audience_grants, ',') FROM loom.code_repo_audience FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String}",
                {"org": org, "ns": trunk},
            )

        token, scope = mint(org, trunk), {"org": org, "namespace": trunk}
        grants = {"audience_grants": ["group:h"]}
        old = self.call("N-1", "code.repo.set_access", {**scope, **access, **grants}, token)
        self.check(
            "audience_grants" in (old.get("ignored_args") or []) and stored() == "",
            "N-1 names a repository's audience grants in ignored_args and stores none",
        )
        new = self.call("N", "code.repo.set_access", {**scope, **grants}, token)
        self.check(
            (new.get("audience_grants"), stored()) == (["group:h"], "group:h"),
            "N stores a repository's audience grants",
        )
        if not any(
            (self.builds["N-1"].tree / "schemas" / "migrations").glob("*_audience_gate.sql")
        ):
            print("  skip  N-1 under a group audience: N-1 carries no audience gate")
            return
        # an audience names a group of the org with a member
        group = {
            "org": org,
            "group_id": "h",
            "members": ["user:mixed-member"],
            "version": time.time_ns(),
        }
        sql(
            self.ch_port,
            f"INSERT INTO loom.principal_groups FORMAT JSONEachRow\n{json.dumps(group)}",
        )
        search = {**scope, "query": "mixed-version audience"}
        alone, _ = self.answer("N-1", "code.search", search, token)
        grouped, _ = self.answer("N-1", "code.search", {**search, "audience": "group:h"}, token)
        self.check(
            alone != 403 and grouped == 403,
            "N-1 reads no audience grant: under group:h it refuses the repository whose "
            f"grants N stored, which it serves the caller alone ({alone}, {grouped})",
        )

    def vocabulary_fields_across(self) -> None:
        """An ontology entry's vocabulary fields. N-1 does not know them: it names the three
        register fields and the list's `names` in `ignored_args` and stores the rest of the
        call. An entity type's `aliases` it refuses as a relation field on another kind
        where its models declare the relation fields, and names in `ignored_args` where
        they declare none. N-1 would rewrite a row without them, so while it serves N
        refuses each with a 503, a 30-second retry and reason `rollout_incomplete`.
        Skipped where N-1's models declare the fields: it then stores them as N does."""
        models = self.builds["N-1"].tree / "server" / "identity" / "api"
        models /= "models_namespace_catalog.py"
        declared = models.read_text() if models.is_file() else ""
        if "usage_notes:" in declared:
            print("  skip  vocabulary fields on N-1: N-1 declares them")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        verb = {**scope, "kind": "relation_verb", "name": "depends_on"}
        fields = {"usage_notes": "Build order only.", "code_refs": [], "transitive": True}
        old = self.call("N-1", "namespace.register_ontology", {**verb, **fields})
        self.check(
            set(fields) <= set(old.get("ignored_args") or []),
            "N-1 names the vocabulary fields it does not know in ignored_args",
        )
        old = self.call("N-1", "namespace.list_ontology", {**scope, "names": ["depends_on"]})
        self.check(
            "names" in (old.get("ignored_args") or []),
            "N-1 names the list's names filter in ignored_args",
        )
        listed = self.call(
            "N",
            "namespace.list_ontology",
            {**scope, "kind": "relation_verb", "origin": "namespace"},
        )
        stored = {e.get("name"): e for e in listed.get("entries") or []}.get("depends_on", {})
        self.check(
            (stored.get("usage_notes"), stored.get("transitive")) == ("", False),
            "N-1 stores the entry without the vocabulary fields",
        )
        typed = {**scope, "kind": "entity_type", "name": "account", "aliases": ["client"]}
        if "aliases:" in declared:
            status, detail = self.answer("N-1", "namespace.register_ontology", typed)
            self.check(
                (status, detail.get("reason")) == (422, "relation_fields_on_kind"),
                "N-1 refuses an entity type's aliases with a 422 relation_fields_on_kind",
            )
        else:
            old = self.call("N-1", "namespace.register_ontology", typed)
            self.check(
                "aliases" in (old.get("ignored_args") or []),
                "N-1 names an entity type's aliases, which it has no field for, in ignored_args",
            )
        sends = [(name, {**verb, name: value}) for name, value in fields.items()]
        for name, body in [*sends, ("an entity type's aliases", typed)]:
            status, detail = self.answer("N", "namespace.register_ontology", body)
            self.check(
                (status, detail.get("retry_after_s"), detail.get("reason"))
                == (503, 30, "rollout_incomplete"),
                f"N refuses {name} with a 503 and a 30-second retry while N-1 serves",
            )

    def seed_layers_wait_for_the_fleet(self) -> None:
        """A namespace's choices about the seed relations (rule 785). While N-1 serves, N
        refuses a register that first stores a seed relation's row and an action of
        `namespace.set_inherited_ontology` with a 503, a 30-second retry and reason
        `rollout_incomplete`, and stores no row. Once N-1 stops, N stores the first row as
        `follows` and Stop using as `unused`; N-1, started again for the cases after this
        one, serves both rows at those statuses, which it reads as not accepted. Neither
        relation is used for memory facts by default, so N reads them as before. Skipped
        where N-1 carries the gate migration."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_ontology_layer_gate.sql")):
            print("  skip  seed relation layers: N-1 carries the gate migration")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        verb = {**scope, "kind": "relation_verb"}
        calls = (
            ("namespace.register_ontology", {**verb, "name": "blocks", "description": "Gates."}),
            (
                "namespace.set_inherited_ontology",
                {**verb, "name": "fixes", "action": "stop_using_for_memory_facts"},
            ),
        )

        def stored() -> dict[str, str]:
            listed = self.call(
                "N-1", "namespace.list_ontology", {**verb, "origin": "namespace", "status": None}
            )
            return {
                e["name"]: e["status"]
                for e in listed.get("entries") or []
                if e["name"] in ("blocks", "fixes")
            }

        for op, body in calls:
            status, detail = self.answer("N", op, body)
            self.check(
                (status, detail.get("retry_after_s"), detail.get("reason"))
                == (503, 30, "rollout_incomplete"),
                f"N refuses {op} over a seed relation with no row with a 503 "
                "rollout_incomplete and a 30-second retry while N-1 serves",
            )
        self.check(stored() == {}, "N stores no seed relation's row while N-1 serves")
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            for op, body in calls:
                status, detail = self.answer("N", op, body)
                # until N-1's stop row lands, or its last beat leaves the live window
                while status == 503 and time.monotonic() < deadline:
                    time.sleep(2)
                    status, detail = self.answer("N", op, body)
                self.check(
                    status == 200,
                    f"N serves {op} once N-1 has stopped ({status} {detail.get('reason')})",
                )
        finally:
            base.start()
        self.check(
            stored() == {"blocks": "follows", "fixes": "unused"},
            "N-1 serves the seed relations' rows N stored as follows and unused, not accepted",
        )

    def ontology_files_across(self) -> None:
        """A `loom-ontology/1` file's plan and apply (rule 910). N-1 has neither op: it
        answers both 404, and this checkout's `loom ontology apply` against it says the
        server does not support ontology files and exits 1. N-1 names `files_source` in
        the list's `ignored_args`, so `loom ontology applied --source` says the server did
        not apply it and exits 1 rather than read its answer as no applied version. An
        apply stores `source` and `parent_type` on each row, so beside an N-1 without the
        ontology types migration N answers it 503 `rollout_incomplete` with a 30-second
        retry; beside one with it, N applies the file and records its version, and N-1's
        register of the term keeps the `source` the apply stored. Skipped where N-1 serves
        the plan."""
        tree = self.builds["N-1"].tree
        ops = tree / "server" / "identity" / "api" / "ops_ontology.py"
        if ops.is_file() and "namespace.plan_ontology" in ops.read_text():
            print("  skip  ontology files on N-1: N-1 serves the plan")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        source, commit = "gate/ontology.yaml", "3f2a1c9"
        document = (
            "format: loom-ontology/1\nterms:\n"
            "  - kind: entity_type\n    name: ledger\n    description: A book of accounts.\n"
        )
        body = {**scope, "document": document, "source": source, "commit": commit}
        for op in ("namespace.plan_ontology", "namespace.apply_ontology"):
            self.check(
                self.answer("N-1", op, body)[0] == 404,
                f"N-1 answers {op}, which it does not have, as 404",
            )
        old = self.call("N-1", "namespace.list_ontology", {**scope, "files_source": source})
        self.check(
            "files_source" in (old.get("ignored_args") or []),
            "N-1 names the list's files_source in ignored_args",
        )
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "ontology.yaml"
            path.write_text(document)
            # an empty home: no saved sign-in or profile applies
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": home,
                "PYTHONPATH": str(ROOT / "sdk" / "python"),
                "LOOM_BASE_URL": self.builds["N-1"].url,
                "LOOM_API_KEY": self.token,
            }
            for argv in (["apply", str(path)], ["applied", "--source", source]):
                done = subprocess.run(
                    [sys.executable, "-m", "loom", "ontology", *argv]
                    + ["--org", self.org, "--namespace", self.ident["namespace"]],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=CALL_TIMEOUT_S,
                )
                # apply's own line, or the SDK's for a field the server did not apply
                self.check(
                    done.returncode == 1 and "try again after the upgrade" in done.stderr,
                    f"loom ontology {argv[0]} against N-1 says the server is older and exits "
                    f"1 ({done.returncode}: {done.stderr.strip()[-200:]})",
                )
        if not any((tree / "schemas" / "migrations").glob("*_ontology_types.sql")):
            status, detail = self.answer("N", "namespace.apply_ontology", body)
            self.check(
                (status, detail.get("retry_after_s"), detail.get("reason"))
                == (503, 30, "rollout_incomplete"),
                "N refuses an apply with a 503 rollout_incomplete and a 30-second retry while "
                "N-1 serves without the ontology types migration",
            )
            return
        applied = self.call("N", "namespace.apply_ontology", body)
        self.check(
            applied.get("applied", {}).get("written") == 1,
            "N applies a file while N-1 serves",
        )
        changed = "A book of entries."
        term = {**scope, "kind": "entity_type", "name": "ledger"}
        self.call("N-1", "namespace.register_ontology", {**term, "description": changed})
        listed = self.call(
            "N", "namespace.list_ontology", {**scope, "names": ["ledger"], "files_source": source}
        )
        entries = {e.get("name"): e for e in listed.get("entries") or []}
        entry = entries.get("ledger", {})
        self.check(
            (entry.get("description"), entry.get("source")) == (changed, f"file:{source}@{commit}"),
            f"N-1's register of a term a file wrote keeps its source ({entry.get('source')!r})",
        )
        self.check(
            [f.get("commit") for f in listed.get("files") or []] == [commit],
            "N records the version of the file it applied while N-1 serves",
        )

    def profile_extractors_across(self) -> None:
        """A dry run of a source profile change that sends `extractors`. A base build
        whose closed profile model has no such key refuses it with a 422, so an
        administrator applies the change on N, and an edit that leaves the extractors
        alone sends no such key and is served by either build. N previews it over the
        source's stored items, here none, and writes nothing. Skipped where N-1 has no
        source profile, or one that takes extractors."""
        from server.knowledge.domain.sources import KnowledgeSource
        from server.knowledge.store import sources as sources_store

        model = self.builds["N-1"].tree / "server" / "knowledge" / "domain" / "source_profile.py"
        if not model.exists():
            print("  skip  profile extractors: N-1 has no source profile")
            return
        if "    extractors:" in model.read_text(encoding="utf-8"):
            print("  skip  profile extractors: N-1's profile takes extractors")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        source = KnowledgeSource(
            **scope,
            name="gate-profile",
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            items=[{"type": "folder", "id": "gate-folder"}],
            credential_enc="not-a-sealed-value",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        asyncio.run(sources_store.insert_source(source, ch=StoreRows(self.ch_port)))
        body = {
            **scope,
            "name": source.name,
            "dry_run": True,
            "profile": {"extractors": [{"default": "url_references"}]},
        }
        status, detail = self.answer("N-1", "knowledge.source.update", body)
        self.check(
            status == 422,
            "N-1, whose profile takes no extractors, refuses profile.extractors with a 422 "
            f"({status} {detail.get('code')})",
        )
        try:
            preview = self.call("N", "knowledge.source.update", body).get("preview") or {}
        except AssertionError as e:
            print(f"  {e}")
            preview = {}
        added = ((preview.get("rules") or {}).get("extractors") or {}).get("added")
        self.check(
            preview.get("sampled") == 0 and added == ["url_references"],
            f"N previews a profile change with extractors while N-1 serves ({preview})",
        )

    def github_pulls_across(self) -> None:
        """An update of a `github` source whose added repository item sets `pulls`. A base
        build whose repository item has no such field refuses it with a 422 `BAD_CONFIG`
        naming the field, before it asks the installation anything, so an administrator
        sets it once every replica runs N. Skipped where N-1 has no `github` kind, or one
        whose repository item takes `pulls`. No turn of a source with pull requests runs
        here: the gate's servers reach no GitHub."""
        from server.knowledge.domain.sources import KnowledgeSource
        from server.knowledge.store import sources as sources_store

        model = self.builds["N-1"].tree / "server" / "knowledge" / "domain" / "sources.py"
        text = model.read_text(encoding="utf-8") if model.exists() else ""
        fields = next((ln for ln in text.splitlines() if '"github": {"repository":' in ln), "")
        if not fields:
            print("  skip  github pulls: N-1 has no github kind")
            return
        if '"pulls"' in fields:
            print("  skip  github pulls: N-1's repository item takes pulls")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        item = {"type": "repository", "id": "acme/api", "owner": "acme", "name": "api"}
        source = KnowledgeSource(
            **scope,
            name="gate-github",
            kind="github",
            source_id=str(uuid.uuid4()),
            items=[item],
            credential_enc="not-a-sealed-value",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        asyncio.run(sources_store.insert_source(source, ch=StoreRows(self.ch_port)))
        body = {**scope, "name": source.name, "add_items": [{**item, "pulls": True}]}
        status, detail = self.answer("N-1", "knowledge.source.update", body)
        self.check(
            (status, detail.get("code")) == (422, "BAD_CONFIG")
            and "pulls" in str(detail.get("message") or ""),
            "N-1, whose repository item has no pulls, refuses an item that sets it with a "
            f"422 BAD_CONFIG naming the field ({status} {detail.get('code')})",
        )

    def lifecycle_across(self) -> None:
        """An archive on a mixed fleet. N-1 does not know a search's `lifecycle` option
        and names it in `ignored_args`; on a card write of a source it stores the
        description it knows and names `archived_on` and `preferred_sources` there. A base
        build without the card table knows none of the three, so the write names nothing
        it can change and it refuses it with a 422 `BAD_CONFIG`. While N-1 serves, N
        refuses a `namespace.register` that sets `archived_on` with a 503, a 30-second
        retry and reason `rollout_incomplete`, before it writes, so no date is stored.
        Skipped where N-1 carries the lifecycle migration: the fleet is then at it."""
        from server.knowledge.domain.sources import KnowledgeSource
        from server.knowledge.store import sources as sources_store

        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_source_lifecycle.sql")):
            print("  skip  lifecycle on N-1: N-1 has the lifecycle columns")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        search = {**scope, "query": "mixed-version lifecycle", "lifecycle": "exclude_archived"}
        old = self.call("N-1", "knowledge.search", search)
        self.check(
            "lifecycle" in (old.get("ignored_args") or []),
            "N-1 names a search's lifecycle option it does not know in ignored_args",
        )
        source = KnowledgeSource(
            **scope,
            name="gate-wiki",
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            items=[{"type": "folder", "id": "gate-folder"}],
            credential_enc="not-a-sealed-value",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        asyncio.run(sources_store.insert_source(source, ch=StoreRows(self.ch_port)))
        card = {
            **scope,
            "name": source.name,
            "description": "The team's old wiki.",
            "archived_on": "2026-01-31",
            "preferred_sources": ["gate-handbook"],
        }
        if any(migrations.glob("*_knowledge_source_cards.sql")):
            wrote = self.call("N-1", "knowledge.source.update", card)
            self.check(
                {"archived_on", "preferred_sources"} <= set(wrote.get("ignored_args") or []),
                "N-1 names a source's archive fields it does not know in ignored_args",
            )
        else:
            status, detail = self.answer("N-1", "knowledge.source.update", card)
            self.check(
                (status, detail.get("code")) == (422, "BAD_CONFIG"),
                "N-1, which has no source card, refuses a write of card fields alone with a "
                f"422 BAD_CONFIG ({status} {detail.get('code')})",
            )
        # The token's own subject: N takes it as owner with no read, then answers the date.
        register = {**scope, "owner_email": "sa:mixed-version", "archived_on": "2026-01-31"}
        status, detail = self.answer("N", "namespace.register", register)
        self.check(
            (status, detail.get("retry_after_s"), detail.get("reason"))
            == (503, 30, "rollout_incomplete"),
            "N refuses an archive date with a 503 and a 30-second retry while N-1 serves",
        )
        self.check(
            self.call("N", "namespace.get", scope).get("archived_on") is None,
            "N stores no archive date while N-1 serves",
        )

    def link_target_checks_across(self) -> None:
        """A source profile that declares unresolvable schemes on a mixed fleet. N-1's
        erasure has no step for the link target checks, so while it serves N refuses such
        a profile with a 503, a 30-second retry and reason `rollout_incomplete` before it
        writes, after an empty list shows N's profile gate open, and N-1, which does not
        know the field, refuses it at the wire naming it. Once N-1 stops, N stores the
        schemes; N-1, started again, still reads the source and its stored profile. The
        source has no upstream, so no sync of it runs here: N-1's sync skips the profile
        rows (rule 719). Skipped where N-1 carries the checks' migration, since the fleet
        is then at it, and where N-1 applies no profile."""
        from server.knowledge.domain.sources import KnowledgeSource
        from server.knowledge.store import sources as sources_store

        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_link_target_checks.sql")):
            print("  skip  unresolvable schemes: N-1 has the link target checks table")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        source = KnowledgeSource(
            **scope,
            name="gate-tracker",
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            items=[{"type": "folder", "id": "gate-tracker-folder"}],
            credential_enc="not-a-sealed-value",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        asyncio.run(sources_store.insert_source(source, ch=StoreRows(self.ch_port)))
        op, named = "knowledge.source.update", {**scope, "name": source.name}
        status, _ = self.answer("N-1", op, {**named, "profile": {}})
        if status != 200:
            print(f"  skip  unresolvable schemes: N-1 applies no profile ({status})")
            return
        status, _ = self.answer("N", op, {**named, "profile": {"unresolvable_schemes": []}})
        self.check(status == 200, f"N applies a profile that declares no schemes ({status})")
        update = {**named, "profile": {"unresolvable_schemes": ["legacy"]}}
        status, detail = self.answer("N", op, update)
        self.check(
            (status, detail.get("retry_after_s"), detail.get("reason"))
            == (503, 30, "rollout_incomplete"),
            "N refuses unresolvable schemes with a 503 and a 30-second retry while N-1 serves",
        )
        status, detail = self.answer("N-1", op, update)
        where = [list(e.get("loc") or [])[-2:] for e in detail.get("errors") or []]
        self.check(
            status == 422 and ["profile", "unresolvable_schemes"] in where,
            f"N-1 refuses profile.unresolvable_schemes, which it does not know ({status})",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            status, detail = self.answer("N", op, update)
            while status == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                status, detail = self.answer("N", op, update)
            stored = self.call("N", "knowledge.source.inspect", named).get("profile") or {}
            self.check(
                status == 200 and stored.get("unresolvable_schemes") == ["legacy"],
                f"N stores unresolvable schemes once N-1 has stopped ({status})",
            )
        finally:
            base.start()
        status, _ = self.answer("N-1", "knowledge.source.inspect", named)
        self.check(status == 200, f"N-1 reads the source whose profile N stored ({status})")

    def unresolved_report_across(self) -> None:
        """`knowledge.source.list` with `unresolved` over a source every build lists. N
        answers its admin each source read in its own namespace with an unresolved-reference
        report and an empty `applied`, and a writer no report with the field named in
        `applied`. A base build that does not know the field answers the plain list and names
        `unresolved` in `ignored_args`, which the Python SDK raises as `NotAppliedError`. A
        base build that knows it answers as N does."""
        from server.knowledge.domain.sources import KnowledgeSource
        from server.knowledge.store import sources as sources_store

        models = self.builds["N-1"].tree / "server" / "knowledge" / "api" / "models_sources.py"
        base_knows = "\n    unresolved: bool" in models.read_text()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        source = KnowledgeSource(
            **scope,
            name="gate-unresolved",
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            items=[{"type": "folder", "id": "gate-unresolved-folder"}],
            credential_enc="not-a-sealed-value",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        asyncio.run(sources_store.insert_source(source, ch=StoreRows(self.ch_port)))
        body = {**scope, "unresolved": True}
        writer = mint(self.org, scope["namespace"], role="writer", subject="sa:mixed-writer")

        def entry(out: dict[str, Any]) -> dict[str, Any]:
            return next((e for e in out.get("sources") or [] if e["name"] == source.name), {})

        for label in self.builds:
            out = self.call(label, "knowledge.source.list", body)
            ignored = out.get("ignored_args") or []
            if label == "N" or base_knows:
                report = entry(out).get("unresolved") or {}
                self.check(
                    out.get("applied") == []
                    and "unresolved" not in ignored
                    and report.get("links") == 0
                    and report.get("complete") is False,
                    f"{label} answers its admin the source's unresolved-reference report",
                )
                plain = self.call(label, "knowledge.source.list", body, writer)
                named = [a.get("field") for a in plain.get("applied") or []]
                self.check(
                    named == ["unresolved"] and "unresolved" not in entry(plain),
                    f"{label} answers a writer no report and names the field in applied",
                )
                continue
            self.check(
                "unresolved" in ignored and entry(out) and "unresolved" not in entry(out),
                "N-1 answers the plain list and names unresolved in ignored_args",
            )
        if not base_knows:
            self.check(
                asyncio.run(
                    self.not_applied(
                        "unresolved",
                        lambda a: a.client.knowledge.source_list({"unresolved": True}),
                    )
                ),
                "the Python SDK raises NotAppliedError for the report N-1 did not apply",
            )

    def derived_relations_across(self) -> None:
        """A derived rule sent to `namespace.register_ontology`, and `links.derived` on
        `knowledge.get`. N-1 does not know the rule: it names `derived` in `ignored_args`
        and stores a plain relation verb, and it answers `links.derived` with 200, naming
        it in `ignored_args`, with no derived link. While N-1 serves, N refuses a rule
        with a 503, a 30-second retry and reason `rollout_incomplete` and writes nothing;
        once N-1 stops, N stores it. Skipped where N-1's models declare the rule: it then
        stores it as N does."""
        models = self.builds["N-1"].tree / "server" / "identity" / "api"
        models /= "models_namespace_catalog.py"
        if models.is_file() and "derived:" in models.read_text():
            print("  skip  derived rules on N-1: N-1 declares them")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        path = [{"relation": "fixes"}, {"relation": "references", "optional": True}]
        verb = {**scope, "kind": "relation_verb", "derived": {"path": path}}
        old = self.call("N-1", "namespace.register_ontology", {**verb, "name": "fix_scope_base"})
        self.check(
            "derived" in (old.get("ignored_args") or []),
            "N-1 names a derived rule it does not know in ignored_args",
        )

        def stored() -> dict[str, Any]:
            listed = self.call(
                "N",
                "namespace.list_ontology",
                {**scope, "kind": "relation_verb", "origin": "namespace"},
            )
            return {e.get("name"): e for e in listed.get("entries") or []}

        self.check(
            "fix_scope_base" in stored() and stored()["fix_scope_base"].get("derived") is None,
            "N-1 stores a plain relation verb in place of the rule",
        )
        rule = {**verb, "name": "fix_scope"}
        status, detail = self.answer("N", "namespace.register_ontology", rule)
        self.check(
            (status, detail.get("retry_after_s"), detail.get("reason"))
            == (503, 30, "rollout_incomplete"),
            "N refuses a derived rule with a 503 and a 30-second retry while N-1 serves",
        )
        self.check("fix_scope" not in stored(), "N writes no rule while N-1 serves")
        uri = "doc://mixed-version-derived"
        self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": "A change."})
        got = self.call(
            "N-1", "knowledge.get", {**scope, "source_uri": uri, "links": {"derived": True}}
        )
        ignored = got.get("ignored_args") or []
        edges = (got.get("graph") or {}).get("edges") or []
        self.check(
            bool({"links.derived", "links"} & set(ignored))
            and not any(e.get("derived") for e in edges),
            "N-1 answers links.derived with no derived link and names it in ignored_args",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            status, _ = self.answer("N", "namespace.register_ontology", rule)
            while status == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                status, _ = self.answer("N", "namespace.register_ontology", rule)
            self.check(
                status == 200 and (stored().get("fix_scope") or {}).get("derived") is not None,
                f"N stores a derived rule once N-1 has stopped ({status})",
            )
        finally:
            base.start()

    def findings_across(self) -> None:
        """A record schema's `link`. N-1 does not know it: it names `link` in
        `ignored_args` and stores the schema without it. A record N-1 wrote would then
        carry no link, so while N-1 serves N refuses `link` with a 503, a 30-second retry
        and reason `rollout_incomplete`, and still writes a record of the schema N-1
        stored, answering no `finding`. Once N-1 stops, N stores the link, and a record
        write answers the link it asserts. Skipped where N-1's models declare the field:
        it then stores it as N does."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_records.py"
        if models.is_file() and "link: SchemaLinkInput" in models.read_text():
            print("  skip  record schema links on N-1: N-1 declares them")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        fields = [
            {"name": "item", "type": "string", "identity": True},
            {"name": "summary", "type": "string", "required": True},
        ]
        link = {"relation": "references", "address_field": "item"}

        def schema(name: str) -> dict[str, Any]:
            return {**scope, "name": name, "description": "A finding", "fields": fields}

        def listed() -> dict[str, Any]:
            got = self.call("N", "memory_schema.list", scope)
            return {s.get("name"): s for s in got.get("schemas") or []}

        def record(name: str) -> dict[str, Any]:
            body = {
                **self.ident,
                "schema_name": name,
                "fields": {
                    "item": {"value": "issue://example/app/2"},
                    "summary": {"value": "The retry loop drops the last page."},
                },
            }
            return self.call("N", "memory.record.write", body)

        old = self.call("N-1", "memory_schema.register", {**schema("finding_base"), "link": link})
        self.check(
            "link" in (old.get("ignored_args") or []),
            "N-1 names a record schema's link it does not know in ignored_args",
        )
        self.check(
            "finding_base" in listed() and listed()["finding_base"].get("link") is None,
            "N-1 stores the schema without its link",
        )
        status, detail = self.answer(
            "N", "memory_schema.register", {**schema("finding"), "link": link}
        )
        self.check(
            (status, detail.get("retry_after_s"), detail.get("reason"))
            == (503, 30, "rollout_incomplete"),
            "N refuses a record schema's link with a 503 and a 30-second retry while N-1 serves",
        )
        self.check("finding" not in listed(), "N writes no schema while N-1 serves")
        plain = record("finding_base")
        self.check(
            bool(plain.get("record_id")) and "finding" not in plain,
            "N writes a record of a schema without link, with no finding, while N-1 serves",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            body = {**schema("finding"), "link": link}
            deadline = time.monotonic() + REOPEN_WAIT_S
            status, _ = self.answer("N", "memory_schema.register", body)
            while status == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands and N reads the fleet again
                status, _ = self.answer("N", "memory_schema.register", body)
            stored = (listed().get("finding") or {}).get("link") or {}
            self.check(
                status == 200 and stored.get("title_field") == "summary",
                f"N stores a record schema's link once N-1 has stopped ({status})",
            )
            finding = record("finding").get("finding") or {}
            self.check(
                (finding.get("relation"), finding.get("from_address"))
                == ("references", "issue://example/app/2")
                and str(finding.get("to_address", "")).startswith("record:mixed/finding/"),
                "N answers the link a record of a linked schema asserts",
            )
        finally:
            base.start()

    def person_grouping_waits_for_the_fleet(self) -> None:
        """A namespace's person grouping on a mixed fleet, in a namespace of its own. N-1
        does not know `facet_person_grouping`: it registers the namespace, names the field
        in `ignored_args` and stores nothing. While N-1 serves, N refuses a change with a
        503, a 30-second retry and reason `rollout_incomplete`, before it writes, since
        N-1 writes the row without the column, which reads `allow` again. Once N-1 stops,
        N stores the change; N-1 then starts again for the cases after this one. Skipped
        where N-1 carries the migration: the fleet is then at it."""
        base = self.builds["N-1"]
        if any((base.tree / "schemas" / "migrations").glob("*_facet_person_grouping.sql")):
            print("  skip  person grouping: N-1 has the column")
            return
        ns = f"grouping-{uuid.uuid4().hex[:6]}"
        token = mint(self.org, ns)
        scope = {"org": self.org, "namespace": ns}
        register = {**scope, "owner_email": "owner@example.com", "facet_person_grouping": "deny"}

        def stored() -> str | None:
            return self.call("N", "namespace.get", scope, token).get("facet_person_grouping")

        old = self.call("N-1", "namespace.register", register, token)
        self.check(
            "facet_person_grouping" in (old.get("ignored_args") or []),
            "N-1 names the person grouping it does not know in ignored_args",
        )
        status, detail = self.answer("N", "namespace.register", register, token)
        self.check(
            (status, detail.get("retry_after_s"), detail.get("reason"))
            == (503, 30, "rollout_incomplete"),
            "N refuses a person grouping change with a 503 and a 30-second retry while N-1 "
            f"serves ({status} {detail.get('reason')})",
        )
        self.check(stored() == "allow", "N stores no person grouping while N-1 serves")
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            status, detail = self.answer("N", "namespace.register", register, token)
            while status == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N-1's stop row lands, or its last beat leaves the live window
                status, detail = self.answer("N", "namespace.register", register, token)
            self.check(
                status == 200 and stored() == "deny",
                "N stores the person grouping once N-1 has stopped "
                f"({status} {detail.get('reason')})",
            )
        finally:
            base.start()

    def answer_defaults_across(self) -> None:
        """A default answer set on a mixed fleet, on a namespace of its own so that no
        other scenario reads its registration. N-1 does not know
        `assistant_default_namespaces`: its `namespace.register` registers the namespace
        and names the field in `ignored_args`. While N-1 serves, N refuses a
        `namespace.register` that sets the field with a 503, a 30-second retry and reason
        `rollout_incomplete`, before it writes, so N serves the namespace with an empty
        default set. Skipped where N-1 carries the migration: the fleet is then at it."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_namespace_answer_defaults.sql")):
            print("  skip  default answer set on N-1: N-1 has the column")
            return
        scope = {"org": self.org, "namespace": "mixed-answers"}
        token = mint(self.org, scope["namespace"])
        register = {
            **scope,
            "owner_email": "owner@example.com",
            "assistant_default_namespaces": ["mixed"],
        }
        old = self.call("N-1", "namespace.register", register, token)
        self.check(
            "assistant_default_namespaces" in (old.get("ignored_args") or []),
            "N-1 names a default answer set it does not know in ignored_args",
        )
        status, detail = self.answer("N", "namespace.register", register, token=token)
        self.check(
            (status, detail.get("retry_after_s"), detail.get("reason"))
            == (503, 30, "rollout_incomplete"),
            "N refuses a default answer set with a 503 and a 30-second retry while N-1 serves",
        )
        served = self.call("N", "namespace.get", scope, token)
        self.check(
            (served.get("found"), served.get("assistant_default_namespaces")) == (True, []),
            f"N serves no default answer set while N-1 serves ({served})",
        )

    def check_evidence_across(self) -> None:
        """A report that cites a schema check's result as evidence, filed through N
        about a shared memory. The result row is written here: the gate's servers reach
        no source. A base build that does not know the reference kind serves the report
        without the reference and refuses more evidence on it, since it validates the
        stored list with the new one; N serves the reference and takes more evidence. A
        base build that knows the kind serves the reference as N does. Skipped where
        N-1 has no report table: N files no report while such a replica serves."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if not any(migrations.glob("*_knowledge_reports.sql")):
            print("  skip  knowledge.reports.submit: N-1 has no report table")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        key, result_id = "recipes/checked", str(uuid.uuid4())
        self.call("N", "memory.set", {**self.ident, "memory_key": key, "value": "orders by day"})
        target = {"org": self.org, "ns": scope["namespace"], "agent": self.ident["agent"]}
        sql(
            self.ch_port,
            "INSERT INTO loom.knowledge_schema_checks (org, namespace, agent, target_kind,"
            " target_key, at, event, event_id, definition_id, outcome, actor, source_class)"
            " SELECT {org:String}, {ns:String}, {agent:String}, 'memory', {key:String},"
            " now64(3), 'result', {id:UUID}, generateUUIDv4(), 'drift', 'process:gate',"
            " 'derived'",
            {**target, "key": key, "id": result_id},
        )
        cited = f"schema_check:{result_id}"
        about = {"kind": "outdated", "target_kind": "memory", "target_key": key}
        words = {"problem": "The recipe names a column its table lost.", "evidence": [cited]}
        filed = self.call("N", "knowledge.reports.submit", {**self.ident, **about, **words})
        report = {**scope, "report_id": filed["report_id"]}

        def served(build: str) -> list[str] | None:
            got = self.call(build, "knowledge.reports.get", report)
            return list(got["report"]["evidence"]) if got.get("found") else None

        self.check(served("N") == [cited], "N serves a report's reference to a check result")
        rules = self.builds["N-1"].tree / "server" / "knowledge" / "domain" / "reports.py"
        if '"schema_check"' in rules.read_text():
            print("  skip  knowledge.reports.evidence: N-1 knows a check result as evidence")
            self.check(served("N-1") == [cited], "N-1 serves the reference beside N")
            return
        self.check(
            served("N-1") == [], "N-1 serves the report without the reference it does not know"
        )
        begun = self.call("N", "run.begin", {**self.ident, "goal": "count orders by day"})
        more = {**report, "evidence": [f"run:{begun['run_id']}"]}
        self.check(
            self.refusal("N-1", "knowledge.reports.evidence", more)[0] == 422,
            "N-1 refuses more evidence on a report that cites a check result",
        )
        self.check(
            self.refusal("N", "knowledge.reports.evidence", more)[0] == 200,
            "N takes more evidence on a report that cites a check result",
        )
        self.check(served("N") == [cited, *more["evidence"]], "N serves the reference and the run")

    def review_without_revision_across(self) -> None:
        """A document under stewardship whose `review` row holds no `target_revision`,
        as a build that does not know the column writes it. The row is inserted here: a
        review is recorded by a person, and the gate's token is a service account's.
        The text is then stored again with other spacing, which keeps the content hash
        and numbers a later revision. N reads the review as one that stored no
        revision: `last_review.target_revision` is null and `rewritten_since_review` is
        false, where a revision read as 0 would set the flag. A base build that does
        not know the column serves the item with neither field; one that knows it
        answers as N does. Skipped where N-1 has no stewardship ops."""
        scope = {"org": self.org, "namespace": "mixed-stewardship"}
        token = mint(self.org, scope["namespace"])
        uri = "handbook/tide-tables.md"
        target = {**scope, "target_kind": "document", "target_key": uri}
        text = "The tide tables are printed each spring.\nThey list every harbour."
        respaced = text.replace("\n", "\n\n").replace(" are ", "  are ")
        stored = {"org": self.org, "ns": scope["namespace"], "uri": uri}
        live = (
            " FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String}"
            " AND source_uri = {uri:String} AND superseded_at IS NULL"
        )

        def served(build: str) -> tuple[dict[str, Any], dict[str, Any]]:
            """The build's item of the document and the item's last review."""
            item = dict(self.call(build, "stewardship.get", target, token).get("item") or {})
            return item, dict(item.get("last_review") or {})

        try:
            self.call("N-1", "knowledge.add", {**scope, "source_uri": uri, "content": text}, token)
            try:
                self.call("N-1", "stewardship.assign", {**target, "review_every_days": 90}, token)
            except AssertionError as refusal:
                if not _no_such_op(refusal, "stewardship.assign"):
                    raise
                print("  skip  stewardship.get: N-1 has no stewardship ops")
                return
            # The columns a build without `target_revision` names, on the live head.
            sql(
                self.ch_port,
                "INSERT INTO loom.stewardship_events (org, namespace, target_kind, target_key,"
                " agent, at, event, result, sha256, target_version, actor)"
                " SELECT org, namespace, 'document', source_uri, '-', now64(3), 'review',"
                " 'confirmed', content_sha256, version, 'human:gate@example.com'" + live,
                stored,
            )
            reviewed = int(sql(self.ch_port, "SELECT revision" + live, stored))
            self.call(
                "N-1", "knowledge.upsert", {**scope, "source_uri": uri, "content": respaced}, token
            )
            rewritten = int(sql(self.ch_port, "SELECT revision" + live, stored))
            item, review = served("N")
            self.check(
                rewritten > reviewed
                and item.get("state") == "current"
                and review.get("result") == "confirmed",
                "the text stored again holds a later revision under the reviewed hash",
            )
            self.check(
                review.get("target_revision") is None
                and item.get("rewritten_since_review") is False,
                "N reads a review stored without a revision as no revision and no flag",
            )
            old, old_review = served("N-1")
            migrations = self.builds["N-1"].tree / "schemas" / "migrations"
            if any(migrations.glob("*_stewardship_target_revision.sql")):
                print("  skip  stewardship.get: N-1 knows the revision a review read")
                self.check(
                    old.get("state") == "current"
                    and old_review.get("target_revision") is None
                    and old.get("rewritten_since_review") is False,
                    "N-1 answers a review stored without a revision as N does",
                )
                return
            self.check(
                old.get("state") == "current"
                and "rewritten_since_review" not in old
                and "target_revision" not in old_review,
                "N-1 serves the item without the flag and the review without a revision",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build answers a review stored without a revision")

    def facets_dataset_across(self) -> None:
        """A `knowledge.query` over a facets dataset of a namespace with no source. A
        build that does not serve the kind refuses it with a 422 and no retry, whether it
        does not know the kind or names it unserved; N refuses the field the plan names
        with reason `unknown_facet`, as no source declares it. Neither answers a 5xx."""
        body = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "datasets": [{"kind": "facets", "fields": ["severity"]}],
            "group_by": [{"column": {"column": "severity"}}],
            "aggregates": [{"fn": "count", "name": "items"}],
        }
        status, detail = self.answer("N-1", "knowledge.query", body)
        self.check(
            (status, detail.get("retry_after_s")) == (422, None),
            "N-1 refuses a facets dataset with a 422 and no retry",
        )
        status, detail = self.answer("N", "knowledge.query", body)
        self.check(
            (status, detail.get("reason")) == (422, "unknown_facet"),
            "N refuses a facets dataset naming an undeclared field with unknown_facet",
        )

    def live_selection_across(self) -> None:
        """A `knowledge.search` naming one absent source: a build that knows the field
        answers a `live` section with its one outcome, a build that does not names the
        field in `ignored_args`. Neither refuses, and neither stays silent."""
        named = {"namespace": self.ident["namespace"], "name": "absent"}
        body = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "query": "mixed-version live selection",
            "live_sources": [named],
        }
        for label in self.builds:
            try:
                out = self.call(label, "knowledge.search", body)
            except AssertionError as e:
                print(f"  {e}")
                out = {}
            outcomes = (out.get("live") or {}).get("sources") or []
            answered = len(outcomes) == 1 and all(
                outcomes[0].get(key) == value for key, value in named.items()
            )
            ignored = "live_sources" in (out.get("ignored_args") or [])
            self.check(
                answered or ignored,
                f"{label} answers a live selection or names it in ignored_args",
            )

    def glossary_across(self) -> None:
        """A `knowledge.search` with `glossary`: a build that knows the field answers a
        `glossary` block saying what it did, a build that does not names both fields in
        `ignored_args`. Neither refuses, and neither stays silent."""
        body = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "query": "mixed-version glossary",
            "glossary": True,
            "glossary_namespaces": [self.ident["namespace"]],
        }
        for label in self.builds:
            try:
                out = self.call(label, "knowledge.search", body)
            except AssertionError as e:
                print(f"  {e}")
                out = {}
            answered = bool((out.get("glossary") or {}).get("status"))
            ignored = {"glossary", "glossary_namespaces"} <= set(out.get("ignored_args") or [])
            self.check(
                answered or ignored,
                f"{label} answers a glossary block or names both glossary fields in ignored_args",
            )

    def search_rerank_across(self) -> None:
        """A `search.query` with `rerank`: every build serves it, N names it in no
        `ignored_args`, and a base build that does not know it names it there. A base
        build that knows it answers as N does."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_loom_search.py"
        base_knows = "    rerank:" in models.read_text()
        body = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "query": "mixed-version rerank",
            "rerank": "none",
        }
        for label in self.builds:
            try:
                out: dict[str, Any] | None = self.call(label, "search.query", body)
            except AssertionError as e:
                print(f"  {e}")
                out = None
            self.check(out is not None, f"{label} serves a search.query that names rerank")
            ignored = "rerank" in ((out or {}).get("ignored_args") or [])
            if label == "N" or base_knows:
                self.check(not ignored, f"{label} takes search.query's rerank")
            else:
                self.check(ignored, "N-1 names search.query's rerank in ignored_args")

    def search_by_date_across(self) -> None:
        """A lexical `knowledge.search` with `order: "recent"` over one document N wrote:
        a build that knows the field answers the document as one unscored hit, a build
        that does not names the field in `ignored_args`. Neither refuses, and neither
        stays silent."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        uri = "gate://order-recent"
        text = "The harbour pilot boards the vessel at the outer buoy."
        search = {
            **scope,
            "query": "harbour",
            "search_mode": "lexical",
            "order": "recent",
            "namespace_scope": "this",
        }
        try:
            self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": text})
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N answers knowledge.add")
        for label in self.builds:
            try:
                out = self.call(label, "knowledge.search", search)
            except AssertionError as e:
                print(f"  {e}")
                out = {}
            hits = [hit for hit in out.get("results") or [] if hit.get("source_uri") == uri]
            ordered = len(hits) == 1 and hits[0].get("source") == UNSCORED_SOURCE
            ignored = "order" in (out.get("ignored_args") or [])
            self.check(
                ordered or ignored,
                f"{label} orders a search by date or names order in ignored_args",
            )

    def search_cursor_across(self) -> None:
        """The second page of a lexical `knowledge.search` with `order: "recent"` over
        two documents N wrote, read with the `next_cursor` N answers for a page of one:
        a build that knows `cursor` answers the older document and not the newer, a
        build that does not names `cursor` in `ignored_args`, where the caller stops.
        Neither refuses, and neither answers the first page again in silence."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        newer, older = "gate://cursor-newer", "gate://cursor-older"
        search = {
            **scope,
            "query": "lighthouse",
            "search_mode": "lexical",
            "order": "recent",
            "namespace_scope": "this",
            "top_k": 1,
        }
        cursor = None
        try:
            for uri, at in ((newer, "2024-03-20T09:00:00Z"), (older, "2024-03-10T09:00:00Z")):
                text = f"The lighthouse keeper logs the tide for {uri}."
                document = {"source_uri": uri, "content": text, "source_modified_at": at}
                self.call("N", "knowledge.add", {**scope, **document})
            cursor = self.call("N", "knowledge.search", search).get("next_cursor")
        except AssertionError as e:
            print(f"  {e}")
        self.check(bool(cursor), "N answers a next_cursor for a page of one of two documents")
        if not cursor:
            return
        for label in self.builds:
            try:
                out = self.call(label, "knowledge.search", {**search, "cursor": cursor})
            except AssertionError as e:
                print(f"  {e}")
                out = {}
            served = [hit.get("source_uri") for hit in out.get("results") or []]
            continued = served == [older]
            ignored = "cursor" in (out.get("ignored_args") or [])
            self.check(
                continued or ignored,
                f"{label} continues a search after its cursor or names cursor in ignored_args",
            )

    def listing_filters_across(self) -> None:
        """A `search.query` of the knowledge section with an empty query whose one filter
        is `not_linked`, over a document N wrote. A build that lists by the filter answers
        the document matched by the filter alone and names the order it served in
        `applied`; a build that does not refuses with 422 `ORDER_RECENT_NEEDS_A_WORD`,
        whether it reads the field or names it in `ignored_args`. N lists. Neither answers
        a 5xx, and neither lists with the filter ignored."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        uri = "gate://listing-filters"
        listing = {
            **scope,
            "query": "",
            "not_linked": {"relations": ["references"], "direction": "in"},
            "sections": ["knowledge"],
            "top_k": 50,
        }
        text = "The ferry timetable changes with the winter tides."
        try:
            self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": text})
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N answers knowledge.add")
            return
        for label in self.builds:
            status, detail = self.answer(label, "search.query", listing)
            refused = (status, detail.get("code")) == (422, "ORDER_RECENT_NEEDS_A_WORD")
            listed = status == 200 and self.lists_by_filter(label, listing, uri)
            if label == "N":
                self.check(listed, "N lists an empty query by not_linked")
            else:
                self.check(
                    listed or refused,
                    f"{label} lists an empty query by not_linked or refuses it with "
                    "ORDER_RECENT_NEEDS_A_WORD",
                )

    def lists_by_filter(self, build: str, body: dict[str, Any], uri: str) -> bool:
        """Whether `build` answers the `search.query` `body` with the document at `uri`
        among its knowledge hits, matched by the filters alone, reads every filter sent,
        and names the order it served in `applied`, once the document's insert lands."""
        deadline = time.monotonic() + LINK_WAIT_S
        while True:
            try:
                out = self.call(build, "search.query", body)
            except AssertionError as e:
                print(f"  {e}")
                return False
            hits = [h for h in _hits_at(out, "knowledge.results") if h.get("source_uri") == uri]
            if hits or time.monotonic() > deadline:
                break
            time.sleep(0.5)  # a document is listed once its insert lands
        ordered = any(
            (a.get("field"), a.get("served"), a.get("reason")) == ("order", "recent", "no_query")
            for a in out.get("applied") or []
        )
        read = not set(body) & set(out.get("ignored_args") or [])
        return ordered and read and [h.get("matched_by") for h in hits] == [["filter"]]

    def parked_pages_across(self) -> None:
        """A `knowledge.search` and a `search.query` reply N cuts to its budget park the
        hits they left out as a version 3 list. Both readers of that list must serve the
        same page. A reader of version 2 alone answers `page_expired` with no hits.
        N also serves the memory page the base build's `search.query` names.
        A base build without the reply budget names `page` on
        `knowledge.search` in `ignored_args` and serves that search's first hits as the
        page, runs its documents again on a `search.query` page, and parks a memory page
        without the scope of its first page, which N does not serve: N is not rolled out
        beside such a build, so every check but N's own is skipped there."""
        ns = "parked"
        token = mint(self.org, ns)
        scope = {"org": self.org, "namespace": ns}
        try:
            for i in range(8):
                text = f"Brindle ledger {i}. " + "brindle ledger entry " * (12 - i)
                document = {"source_uri": f"gate://parked-{i}", "content": text}
                self.call("N", "knowledge.add", {**scope, **document}, token)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N answers knowledge.add")
            return
        search = {**scope, "query": "brindle ledger", "namespace_scope": "this", "top_k": 20}
        searches: list[tuple[str, dict[str, Any], str]] = [
            ("knowledge.search", {**search, "search_mode": "lexical"}, "results"),
            ("search.query", {**search, "sections": ["knowledge"]}, "knowledge.results"),
        ]
        # The reference list reader shipped with the writer, for both search operations.
        tree = self.builds["N-1"].tree
        reads_refs = (tree / "server/memory/app/loom_search/parked.py").is_file()
        budgetless = False
        for op, body, path in searches:
            try:
                parked = self.parked_page(op, body, path, token)
                if parked is None or budgetless:
                    continue
                arguments, expected = parked
                out = self.call("N-1", op, arguments, token)
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"N and N-1 answer {op} and its page")
                continue
            ignored = "page" in (out.get("ignored_args") or [])
            expired = "page_expired" in (
                out.get("abstain_code"),
                (out.get("memory") or {}).get("abstain_code"),
            )
            if reads_refs:
                self.check(
                    not ignored and not expired and _page_chunks(out, path) == expected,
                    f"N-1 serves the same chunks in order on N's {op} page",
                )
            elif op == "knowledge.search" and ignored:
                budgetless = True
            else:
                self.check(
                    expired and not _hits_at(out, path),
                    f"N-1 answers N's {op} page page_expired with no hits",
                )
        if budgetless:
            print("  skip  N's pages on N-1 and N-1's memory page on N: N-1 has no reply budget")
            return
        try:
            self.memory_page_across(scope, token)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N-1 and N answer search.query and its memory page")

    def continuation_across(self) -> None:
        """A `knowledge.outline` reply N cuts to its budget names the call that reads on
        from a position (`reply_offset`, `reply_set`), which N serves from there. A base
        build whose outline takes no such fields serves the call from the start and names
        them in `ignored_args`, which the Python SDK raises as `NotAppliedError`; one that
        takes them serves it as N does."""
        base_knows = outline_resumes(self.builds["N-1"].tree)
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        uri = "gate://continued-outline"
        text = "# Guide\n\n" + "".join(
            f"## Shift {n:02d}\n\nThe crew of shift {n:02d} opens the north gate.\n\n"
            for n in range(30)
        )
        try:
            self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": text})
            outline = {**scope, "source_uri": uri}
            full = self.call("N", "knowledge.outline", outline)
            budget = len(json.dumps(full, separators=(",", ":"), ensure_ascii=False)) * 2 // 3
            cut = self.call("N", "knowledge.outline", {**outline, "reply_chars": budget})
            arguments = ((cut.get("cut") or {}).get("next") or {}).get("arguments") or {}
            offset = arguments.get("reply_offset")
            self.check(
                bool(offset) and bool(arguments.get("reply_set")),
                "N names the position its cut knowledge.outline reply reads on from",
            )
            if not offset:
                return
            # A base build may answer other fields of an entry: its path names it.
            paths = [entry["path"] for entry in full["sections"]]
            for label in self.builds:
                page = self.call(label, "knowledge.outline", arguments)
                ignored = {"reply_offset", "reply_set"} & set(page.get("ignored_args") or [])
                first = next((entry["path"] for entry in page.get("sections") or []), None)
                if label == "N" or base_knows:
                    self.check(
                        first == paths[offset] and not ignored,
                        f"{label} serves the outline from the position N named",
                    )
                else:
                    self.check(
                        first == paths[0] and ignored == {"reply_offset", "reply_set"},
                        "N-1 serves the outline from the start and names the position in "
                        "ignored_args",
                    )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N and N-1 answer knowledge.outline and its continuation")
            return
        if not base_knows:
            self.check(
                asyncio.run(self.continuation_not_applied(uri, arguments)),
                "the Python SDK raises NotAppliedError for the position N-1 did not apply",
            )

    async def continuation_not_applied(self, uri: str, arguments: dict[str, Any]) -> bool:
        """Whether the Python SDK raises `NotAppliedError` for the `reply_offset` of a
        continuation sent to N-1."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent, NotAppliedError

        position = {k: arguments[k] for k in ("reply_offset", "reply_set")}
        base = self.builds["N-1"].url
        async with Agent(**self.ident, base_url=base, api_key=self.token) as agent:
            try:
                await agent.client.knowledge.outline({"source_uri": uri, **position})
            except NotAppliedError as e:
                return "reply_offset" in e.fields
        return False

    def parked_page(
        self, op: str, body: dict[str, Any], path: str, token: str
    ) -> tuple[dict[str, Any], list[tuple[str, int]]] | None:
        """The arguments and ordered chunks of the page N serves after cutting its answer
        to two thirds of its size. Fail the check if N names no page or never serves it."""
        deadline = time.monotonic() + LINK_WAIT_S
        full = self.call("N", op, body, token)
        while len(_hits_at(full, path)) < 8 and time.monotonic() < deadline:
            time.sleep(0.5)  # a document is searchable once its insert lands
            full = self.call("N", op, body, token)
        budget = len(json.dumps(full, separators=(",", ":"), ensure_ascii=False)) * 2 // 3
        cut = self.call("N", op, {**body, "reply_chars": budget}, token)
        arguments = ((cut.get("cut") or {}).get("next") or {}).get("arguments") or {}
        self.check(bool(arguments.get("page")), f"N names a page of its cut {op} reply")
        if not arguments.get("page"):
            return None
        while True:
            page = self.call("N", op, arguments, token)
            served = page.get("abstain_code") != "page_expired" and bool(_hits_at(page, path))
            if served or time.monotonic() > deadline:
                break
            time.sleep(0.5)  # the list is parked by an unwaited insert
        self.check(served, f"N serves the page of its cut {op} reply")
        return (arguments, _page_chunks(page, path)) if served else None

    def memory_page_across(self, scope: dict[str, str], token: str) -> None:
        """The next memory page a base build's `search.query` names, read by N's."""
        query = "quillfeather rota"
        for i in range(5):
            row = {"agent": "gate", "memory_key": f"rota-{i}", "value": f"{query} {i}: dawn"}
            self.call("N-1", "memory.set", {**scope, **row}, token)
        search = {**scope, "query": query, "sections": ["memory"], "namespace_scope": "this"}
        deadline = time.monotonic() + LINK_WAIT_S
        handle = ""
        while not handle and time.monotonic() < deadline:
            memory = self.call("N-1", "search.query", {**search, "top_k": 2}, token)["memory"]
            following = ((memory.get("cut") or {}).get("next") or {}).get("arguments") or {}
            handle = str(memory.get("next_page") or following.get("page") or "")
            if not handle:
                time.sleep(0.5)  # a row is searchable once its insert lands
        self.check(bool(handle), "N-1's search.query names the memory section's next page")
        if not handle:
            return
        served: list[Any] = []
        while not served and time.monotonic() < deadline:
            out = self.call("N", "search.query", {**search, "page": handle}, token)
            served = list((out.get("memory") or {}).get("results") or [])
            if not served:
                time.sleep(0.5)  # the page is parked by an unwaited insert
        self.check(bool(served), "N serves the memory page N-1's search.query names")

    def catalog_cursor_across(self) -> None:
        """A `knowledge.catalog` chain over three sets pushed to a namespace, under a budget
        of one set a page, each page read on from the last one's `next` by the other
        replica of this checkout (N+1 runs N's server): it serves the whole answer's sets
        once and in order, so a cursor holds no state of the replica that made it. A base
        build sent N's first cursor reads on as N does or names `cursor` in
        `ignored_args`. Skipped where the base build has no catalogue: the sets are
        counted only once every process runs the stats table's migration. The sets are
        written before any build reads the catalogue, whose first read starts the count."""
        ns = "catalog-gate"
        token = mint(self.org, ns)
        scope = {"org": self.org, "namespace": ns}
        try:
            for shelf in "abc":
                document = {
                    "source_uri": f"gate://catalog/{shelf}",
                    "content": f"The shelf {shelf} holds the harbour charts.",
                    "tags": [f"gate:shelf-{shelf}"],
                }
                self.new.call(token, "knowledge.add", {**scope, **document})
        except AssertionError as e:
            print(f"  {e}")
        try:
            self.call("N-1", "knowledge.catalog", scope, token)
        except AssertionError as e:
            if _no_such_op(e, "knowledge.catalog"):
                print("  skip  a catalogue chain: N-1 has no catalogue, so no set is counted")
                return
            print(f"  {e}")
        whole: dict[str, Any] = {}
        try:
            deadline = time.monotonic() + SETTLE_S
            while time.monotonic() < deadline:
                whole = self.new.call(token, "knowledge.catalog", scope)
                legs = (whole.get("coverage") or {}).get("legs") or []
                if not any(leg.get("reason") == "sets_pending" for leg in legs):
                    break
                time.sleep(1)
        except AssertionError as e:
            print(f"  {e}")
        expected = [s.get("tag") for s in whole.get("pushed_sets") or []]
        self.check(len(expected) == 3, "N lists the three sets pushed to a namespace")
        least: Any = None
        if len(expected) == 3:
            # The least budget N serves the first page in: what it names refusing one character.
            one = {**scope, "reply_chars": 1}
            status, detail = self.answer("N", "knowledge.catalog", one, token)
            least = detail.get("min_reply_chars") if status == 422 else None
        self.check(isinstance(least, int), "N names the least budget of a catalogue page")
        if not isinstance(least, int):
            return
        # Room for one set a page, not two: the sets' answers differ by a few characters.
        body: dict[str, Any] = {**scope, "reply_chars": least + 16}
        served: list[Any] = []
        pages = 0
        first_next: dict[str, Any] | None = None
        try:
            for page in range(len(expected) + 1):
                out = (self.new, self.next)[page % 2].call(token, "knowledge.catalog", body)
                pages += 1
                served += [s.get("tag") for s in out.get("pushed_sets") or []]
                nxt = out.get("next")
                if not nxt:
                    break
                first_next = first_next or nxt
                body = {"org": self.org, **nxt["arguments"]}
        except AssertionError as e:
            print(f"  {e}")
        self.check(
            served == expected and pages == len(expected),
            "a catalogue chain read on by the other replica of N serves each set once, in order",
        )
        if first_next is None:
            return
        try:
            out = self.call(
                "N-1", "knowledge.catalog", {"org": self.org, **first_next["arguments"]}, token
            )
        except AssertionError as e:
            print(f"  {e}")
            out = {}
        continued = [s.get("tag") for s in out.get("pushed_sets") or []] == expected[1:2]
        ignored = "cursor" in (out.get("ignored_args") or [])
        self.check(
            continued or ignored,
            "N-1 reads a catalogue on after N's cursor or names cursor in ignored_args",
        )

    def context_listing_across(self) -> None:
        """The `context` listing and the fetch tool's names over MCP. N lists `loom_search`,
        `loom_fetch`, `loom_query` and `loom_op` on `?toolset=context`, in that order; a
        base build that lists `loom_fetch` there has the `context` toolset and lists the
        same, or the three without `loom_query`, in that order. N answers a call to the
        former fetch name `loom_knowledge_get` as an unknown tool. A base build serves
        `loom_fetch` when it lists it, and else the former name: a build without the
        `context` toolset answers `?toolset=context` with its default listing, which names
        neither, and serves `loom_knowledge_get`, by its own name before the rename and as
        an alias after it."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        uri = "gate://fetch-tool"
        text = "The ferry leaves the north pier on the hour."
        try:
            self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": text})
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N answers knowledge.add")
            return
        arguments = {"namespace": scope["namespace"], "source_uri": uri}
        roster = ["loom_search", "loom_fetch", "loom_query", "loom_op"]

        def listed(build: str) -> list[str]:
            out = self.builds[build].mcp(self.token, "tools/list", {}, toolset="context")
            return [str(t.get("name")) for t in out.get("tools") or []]

        def fetched(build: str, tool: str) -> dict[str, Any]:
            params = {"name": tool, "arguments": arguments}
            return self.builds[build].mcp(self.token, "tools/call", params, toolset="context")

        try:
            self.check(listed("N") == roster, "N lists the four context tools in order")
            base = listed("N-1")
            if "loom_fetch" in base:
                self.check(
                    base in (roster, [t for t in roster if t != "loom_query"]),
                    "N-1 lists its context tools in order, the same or all but loom_query",
                )
            former = fetched("N", "loom_knowledge_get")
            refusal = former.get("structuredContent") or {}
            self.check(
                former.get("isError") is True and refusal.get("code") == "UNKNOWN_OP",
                "N answers loom_knowledge_get as an unknown tool",
            )
            tool = "loom_fetch" if "loom_fetch" in base else "loom_knowledge_get"
            body = fetched("N-1", tool).get("structuredContent") or {}
            self.check(text in str(body.get("content") or ""), f"N-1 serves {tool}")
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build answers tools/list and tools/call over MCP")

    def fetch_items_across(self) -> None:
        """`knowledge.get` with `items` naming two documents N added. N answers both, in
        the order named. A base build without `items` needs `source_uri`, so it refuses
        the call with 422 and never answers part of it; a base build that has `items`
        answers as N does."""
        tree = self.builds["N-1"].tree
        base_knows = (tree / "server" / "knowledge" / "app" / "fetch_items.py").exists()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        texts = {
            "gate://fetch-items/a": "The east gate opens at seven.",
            "gate://fetch-items/b": "The west gate closes at nine.",
        }
        try:
            for uri, text in texts.items():
                self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": text})
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N answers knowledge.add")
            return
        body = {**scope, "items": [{"source_uri": uri} for uri in texts]}
        for label in self.builds:
            if label == "N-1" and not base_knows:
                status, _ = self.answer(label, "knowledge.get", body)
                self.check(status == 422, f"N-1 refuses knowledge.get with items alone ({status})")
                continue
            try:
                out = self.call(label, "knowledge.get", body)
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"{label} answers knowledge.get with items")
                continue
            items = out.get("items") or []
            self.check(
                [str(i.get("content") or "") for i in items] == list(texts.values()),
                f"{label} answers knowledge.get with both items, in the order named",
            )

    def fetch_fresh_across(self) -> None:
        """`knowledge.get` with `fresh` of a document N added, which no source sync wrote,
        over HTTP and as the MCP fetch tool (by the name the build lists). N serves its
        text with `fresh_unavailable: no_binding`; a base build without `fresh` serves the
        text alone and names the field in `ignored_args`, which the SDKs raise as not
        applied."""
        tree = self.builds["N-1"].tree
        base_knows = (tree / "server" / "knowledge" / "app" / "fresh_reads.py").exists()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        uri, text = "gate://fetch-fresh/a", "The north gate opens at eight."
        try:
            self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": text})
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N answers knowledge.add")
            return
        for label in self.builds:
            try:
                out = self.call(label, "knowledge.get", {**scope, "source_uri": uri, "fresh": True})
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"{label} answers knowledge.get with fresh")
                continue
            self.check(out.get("content") == text, f"{label} serves the stored text with fresh")
            if label == "N-1" and not base_knows:
                self.check(
                    "fresh" in (out.get("ignored_args") or []),
                    "N-1 names fresh in ignored_args",
                )
                continue
            self.check(
                out.get("fresh_unavailable") == "no_binding",
                f"{label} answers fresh_unavailable: no_binding for an added document",
            )
        arguments = {"namespace": scope["namespace"], "source_uri": uri, "fresh": True}
        for label, build in self.builds.items():
            try:
                listed = build.mcp(self.token, "tools/list", {}).get("tools") or []
                names = {str(tool.get("name")) for tool in listed}
                name = "loom_fetch" if "loom_fetch" in names else "loom_knowledge_get"
                out = build.mcp(self.token, "tools/call", {"name": name, "arguments": arguments})
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"{label} answers the MCP fetch tool with fresh")
                continue
            body = out.get("structuredContent") or {}
            self.check(
                out.get("isError") is False and text in str(body.get("content") or ""),
                f"{label} serves the stored text over MCP with fresh",
            )
            if label == "N-1" and not base_knows:
                self.check(
                    "fresh" in (body.get("ignored_args") or []),
                    "N-1 names fresh in ignored_args over MCP",
                )
                continue
            self.check(
                body.get("fresh_unavailable") == "no_binding",
                f"{label} answers fresh_unavailable: no_binding over MCP",
            )

    def links_across(self) -> None:
        """`knowledge.get` with `links` on each build, over links inserted as the link
        writer stores them: the order and continuation of an item's links
        (`links_order_across`), a walk past depth 1 and its hub (`links_depth_across`) and a
        read of several items (`links_items_across`). Skipped where the base build reads no
        links."""
        tree = self.builds["N-1"].tree
        if not (tree / "server" / "knowledge" / "app" / "item_links_read.py").is_file():
            print("  skip  links across: N-1 reads no links")
            return
        domain = tree / "server" / "knowledge" / "domain" / "item_links.py"
        walks = "def plan_hop(" in domain.read_text()
        world = LinkGateWorld(self.org)
        try:
            self.call("N", "knowledge.bulk_add", world.documents(), world.token)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N answers knowledge.bulk_add")
            return
        asyncio.run(StoreRows(self.ch_port).insert("loom.item_links", world.link_rows()))
        try:
            self.links_order_across(world)
            self.links_depth_across(world, walks)
            self.links_items_across(world, walks)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build answers knowledge.get with links")

    def links_pages(self, world: LinkGateWorld, order: list[str]) -> list[tuple[str, str]]:
        """The hub's links read with `authority: all` and `limit` 50, a page from each
        build of `order` in turn, each page by the `next` of the one before: each link's
        other end and authority, in the order served; [] when a build fails a page."""
        links = {"authority": "all", "limit": 50}
        body: dict[str, Any] = {**world.scope, "source_uri": world.hub, "links": links}
        served: list[tuple[str, str]] = []
        for page in range(LINK_PAGES_MAX):
            try:
                graph = self.call(order[page % len(order)], "knowledge.get", body, world.token)
            except AssertionError as e:
                print(f"  {e}")
                return []
            graph = graph.get("graph") or {}
            for edge in graph.get("edges") or []:
                other = edge["to"] if edge["from"] == world.hub else edge["from"]
                served.append((other, edge["authority"]))
            node = (graph.get("nodes") or [{}])[0]
            nxt = (node.get("cut") or graph.get("cut") or {}).get("next")
            if nxt is None:
                break
            body = nxt["arguments"]
        return served

    def links_order_across(self, world: LinkGateWorld) -> None:
        """Each build orders and continues an item's links alike: following each `next` on
        N, on N-1 and on the two in turn serves every link once, strong before lead and
        newest first, so either build continues the other's `limit` cursor."""
        expected = world.hub_order()
        for order in (["N"], ["N-1"], ["N", "N-1"], ["N-1", "N"]):
            self.check(
                self.links_pages(world, order) == expected,
                f"{' then '.join(order)} serve every link of an item once, strong then newest",
            )

    def links_depth_across(self, world: LinkGateWorld, walks: bool) -> None:
        """N walks an issue to its fix and the fix's backports at depth 2; a base build that
        reads at depth 1 answers that read at depth 1 with `links.depth` in `applied`. From
        the fix, N lists the hub at hop 1 with a `next` that asks for the graph alone, by
        naming no field but `source_uri`, which each build walks on from: the hub's links
        at the one hop left."""
        read = {**world.scope, "source_uri": world.issue, "links": {"depth": 2}}
        new = self.call("N", "knowledge.get", read, world.token)
        old = self.call("N-1", "knowledge.get", read, world.token)
        walked = {world.issue: 0, world.fix: 1, **dict.fromkeys(world.backports, 2), world.hub: 2}
        self.check(_hops(new) == walked, "N walks an issue to its fix and its backports")
        applied = [(a.get("field"), a.get("served")) for a in old.get("applied") or []]
        if walks:
            self.check(_hops(old) == walked, "N-1 walks the issue as N does")
        else:
            self.check(
                _hops(old) == {world.issue: 0, world.fix: 1} and ("links.depth", 1) in applied,
                "N-1 answers a read at depth 2 at depth 1 and names links.depth in applied",
            )
        read = {**world.scope, "source_uri": world.fix, "links": {"depth": 2}}
        graph = self.call("N", "knowledge.get", read, world.token).get("graph") or {}
        nodes = graph.get("nodes") or []
        hub: dict[str, Any] = next((n for n in nodes if n.get("address") == world.hub), {})
        nxt = ((hub.get("cut") or {}).get("next") or {}).get("arguments") or {}
        self.check(
            hub.get("hub") is True and nxt.get("fields") == ["source_uri"],
            "N lists a hub reached at hop 1 with a next that asks for the graph alone",
        )
        if not nxt:
            return
        for label in self.builds:
            self.check(
                _hops(self.call(label, "knowledge.get", nxt, world.token)).get(world.hub) == 0,
                f"{label} walks on from the hub by its next",
            )

    def links_items_across(self, world: LinkGateWorld, walks: bool) -> None:
        """A read of two items with `links`: N answers both and their graph, and a base build
        that reads at depth 1 both, no `graph` and `links` in `ignored_args`. A read of 45
        items with `links`: N reads the first `knowledge_fetch_max_items` and defers the
        rest under a `cap` cut whose `next`, of more than that many items, keeps `links`,
        which such a base build refuses with a 422 `limit_exceeded` (a base build that
        walks answers as N does). A read of 30 items with `fields`: the `cap` cut's `next`
        of the last 10 leaves `links` out, since the first graph walked from them, and
        either build reads it."""
        named = [{"source_uri": world.issue}, {"source_uri": world.fix}]
        two: dict[str, Any] = {**world.scope, "items": named, "links": {}}
        for label in self.builds:
            out = self.call(label, "knowledge.get", two, world.token)
            graphed = label == "N" or walks
            self.check(
                [i.get("found") for i in out.get("items") or []] == [True, True]
                and (
                    {world.issue, world.fix} <= set(_hops(out))
                    if graphed
                    else "graph" not in out and "links" in (out.get("ignored_args") or [])
                ),
                f"{label} answers a read of two items with links with both"
                + (" and their graph" if graphed else ", no graph and links ignored"),
            )
        named = [{"source_uri": u} for u in world.leaves[:45]]
        many: dict[str, Any] = {**world.scope, "items": named, "links": {}}
        out = self.call("N", "knowledge.get", many, world.token)
        cut = out.get("cut") or {}
        nxt = (cut.get("next") or {}).get("arguments") or {}
        self.check(
            cut.get("reason") == "cap" and len(nxt.get("items") or []) == 25 and "links" in nxt,
            "N defers the items past the documents one call reads with a next that keeps links",
        )
        status, detail = self.answer("N-1", "knowledge.get", nxt, world.token)
        refused = status == 422 and detail.get("setting") == "knowledge_fetch_max_items"
        self.check(
            status == 200 if walks else refused,
            f"N-1 {'reads on from' if walks else 'refuses with a 422'} a cap cut's next ({status})",
        )
        named = [{"source_uri": u} for u in world.leaves[:30]]
        few: dict[str, Any] = {**world.scope, "items": named, "links": {}, "fields": ["content"]}
        cut = self.call("N", "knowledge.get", few, world.token).get("cut") or {}
        nxt = (cut.get("next") or {}).get("arguments") or {}
        self.check(
            len(nxt.get("items") or []) == 10
            and "links" not in nxt
            and nxt.get("fields") == ["content"],
            "N leaves links out of a cap cut's next whose items its graph walked from",
        )
        status, _ = self.answer("N-1", "knowledge.get", nxt, world.token)
        self.check(status == 200, f"N-1 reads a cap cut's next without links ({status})")

    def catalog_section_across(self) -> None:
        """`search.query` over the gate's namespace, and `knowledge.get` of the
        `catalog://` address of a card the namespace does not hold. N answers a `catalog`
        section, and the address as `found: false`. A base build without the section
        answers the search without one and looks the address up as a document it does not
        hold, `found: false`; a base build that has it answers as N does."""
        tree = self.builds["N-1"].tree
        base_knows = (tree / "server" / "knowledge" / "app" / "catalog_section.py").exists()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        search = {**self.ident, "query": "mixed-version catalogue", "namespace_scope": "this"}
        address = f"catalog://{scope['namespace']}/absent-card"
        for label in self.builds:
            try:
                out = self.call(label, "search.query", search)
                fetched = self.call(label, "knowledge.get", {**scope, "source_uri": address})
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"{label} answers search.query and knowledge.get")
                continue
            sectioned = isinstance(out.get("catalog"), dict)
            if label == "N" or base_knows:
                self.check(sectioned, f"{label} answers search.query with a catalog section")
            else:
                self.check(not sectioned, "N-1 answers search.query without a catalog section")
            self.check(
                fetched.get("found") is False,
                f"{label} answers the catalog:// address of an absent card as found: false",
            )

    def entity_address_across(self) -> None:
        """`knowledge.get` of an `entity:` address no record answers (rule 876 of
        `docs/architecture/rolling-upgrades.md`). N reads it as an entity record the
        reader may not read, a base build without entity addresses as a document it does
        not hold, and each answers `found: false` with no record, which confirms
        nothing."""
        body = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "source_uri": "entity:gate_kind/absent",
        }
        for label in self.builds:
            try:
                fetched = self.call(label, "knowledge.get", body)
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"{label} answers knowledge.get of an entity address")
                continue
            self.check(
                fetched.get("found") is False and fetched.get("entity_record") is None,
                f"{label} answers an entity address no record answers as found: false",
            )

    def publication_across(self) -> None:
        """A publication the Python SDK writes on each build and reads on the other: the
        helper sends only ops and fields both builds serve. A base build whose document
        write answers no `outcome` does not say which revision it stored, and the marker
        lists each part's revision: the helper refuses that part as `unknown` and N reads
        the set, which has no marker, as absent."""
        models = self.builds["N-1"].tree / "server" / "knowledge" / "api" / "models_knowledge.py"
        says = models.is_file() and "outcome: Outcome" in models.read_text()
        for writer, reader in (("N-1", "N"), ("N", "N-1")):
            if writer == "N-1" and not says:
                outcome, absent = asyncio.run(self.unstored_across())
                self.check(
                    outcome == "unknown",
                    "the helper refuses a part N-1 answers without an outcome as unknown "
                    f"({outcome})",
                )
                self.check(absent, "a publication N-1 answers without an outcome reads absent on N")
                continue
            absent, complete, kept = asyncio.run(self.published_across(writer, reader))
            self.check(
                absent, f"a publication {writer} wrote without its marker reads absent on {reader}"
            )
            self.check(complete, f"a publication {writer} completed reads complete on {reader}")
            self.check(kept, f"{reader} keeps the parts of a publication {writer} completed")

    async def published_across(self, writer: str, reader: str) -> tuple[bool, bool, bool]:
        """(absent before the marker, complete after it, every part kept by
        `published_only`) as `reader` reads a publication `writer` wrote."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent

        publication_id = f"gate-{writer.lower()}"
        parts = {f"gate://{publication_id}/{n}": f"{writer} part {n}" for n in ("a", "b")}
        hits = [
            {"source_uri": uri, "tags": [f"publication:{publication_id}"], "revision": 1}
            for uri in parts
        ]
        on = {label: self.builds[label].url for label in (writer, reader)}
        async with (
            Agent(**self.ident, base_url=on[writer], api_key=self.token) as w,
            Agent(**self.ident, base_url=on[reader], api_key=self.token) as r,
        ):
            pub = w.publication(publication_id)
            for uri, text in parts.items():
                await pub.add(uri, text)
            absent = await r.publication(publication_id).read() is None
            await pub.complete()
            got = await r.publication(publication_id).read()
            complete = got is not None and [p.revision for p in got.parts] == [1, 1]
            kept = await r.published_only(hits) == hits
        return absent, complete, kept

    async def unstored_across(self) -> tuple[str, bool]:
        """(the outcome the helper names for a part it wrote on N-1, `stored` when it
        names none; whether N reads that publication as absent)."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent, PublicationError

        publication_id = "gate-n-1"
        async with (
            Agent(**self.ident, base_url=self.builds["N-1"].url, api_key=self.token) as w,
            Agent(**self.ident, base_url=self.builds["N"].url, api_key=self.token) as r,
        ):
            try:
                await w.publication(publication_id).add(f"gate://{publication_id}/a", "N-1 part a")
                outcome = "stored"
            except PublicationError as refused:
                outcome = refused.outcome
            return outcome, await r.publication(publication_id).read() is None

    def guarded_writes_across(self) -> None:
        """On each build, a `knowledge.upsert` and then a `knowledge.bulk_add` entry with
        `expected_revision: 5` over a document N wrote at revision 1. A build that knows
        the field stores neither and answers `conflict`, naming revision 1. One that does
        not stores both: it names the field in `ignored_args` on the upsert and drops it
        from the entry silently, so a client tells only by the missing `outcome` and
        `outcomes`. A base build that answers `outcome` without the guard gives a client
        no such sign for the entry, and is skipped."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        for label in self.builds:
            uri = f"gate://guarded-{label.lower()}"
            entry = {"source_uri": uri, "content": f"{label} bulk text", "expected_revision": 5}
            try:
                self.call("N", "knowledge.upsert", {**scope, "source_uri": uri, "content": "first"})
                single = self.call(
                    label,
                    "knowledge.upsert",
                    {
                        **scope,
                        "source_uri": uri,
                        "content": f"{label} text",
                        "expected_revision": 5,
                    },
                )
                bulk = self.call(label, "knowledge.bulk_add", {**scope, "entries": [entry]})
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, f"{label} answers a guarded knowledge.upsert and bulk_add")
                continue
            guarded = single.get("outcome") == "conflict"
            if guarded or label == "N":
                entries = bulk.get("outcomes") or [{}]
                self.check(
                    guarded
                    and (single.get("current") or {}).get("revision") == 1
                    and entries[0].get("outcome") == "conflict",
                    f"{label} stores no write that names a revision that is not live",
                )
                continue
            self.check(
                "expected_revision" in (single.get("ignored_args") or []),
                "N-1 names expected_revision in ignored_args when it does not apply it",
            )
            if "outcome" in single:
                print("  skip  N-1 answers outcome without applying expected_revision")
                continue
            self.check(
                "outcomes" not in bulk,
                "N-1 answers a guarded upsert without outcome and a guarded bulk_add without "
                "outcomes",
            )

    def stored_length_across(self) -> None:
        """A lexical `knowledge.search` on N over a namespace whose one document N-1
        added: N answers the document as a hit. N ranks with the mean of the stored chunk
        length, which ClickHouse computes for the insert of a build that does not name
        the column. A length of 0 gives a mean of 0, and then the search has no hit. The
        namespace holds no other document, whose length would give a mean above 0."""
        scope = {"org": self.org, "namespace": "mixed-stats"}
        token = mint(self.org, scope["namespace"])
        uri = "gate://stored-length"
        text = "The tide gauge at the breakwater reports every six minutes."
        search = {
            **scope,
            "query": "breakwater",
            "search_mode": "lexical",
            "namespace_scope": "this",
        }
        try:
            document = {**scope, "source_uri": uri, "content": text}
            self.call("N-1", "knowledge.add", document, token)
            out = self.call("N", "knowledge.search", search, token)
        except AssertionError as e:
            print(f"  {e}")
            out = {}
        served = [hit.get("source_uri") for hit in out.get("results") or []]
        self.check(served == [uri], "N ranks a lexical search over a document N-1 added")

    def windows_across(self) -> None:
        """A long document N-1 adds and one N adds, each cut into its own build's windows,
        in a namespace of their own: a lexical search on either build finds the passage at
        the end of both, so neither build's windows hide text from the other's reads."""
        scope = {"org": self.org, "namespace": "mixed-windows"}
        token = mint(self.org, scope["namespace"])
        filler = "The ferry timetable lists a departure for every pier on the harbour. " * 60
        docs = {
            "gate://windows-base": ("N-1", "The lantern room logs the fog signal."),
            "gate://windows-head": ("N", "The beacon room logs the fog signal."),
        }
        search = {
            **scope,
            "query": "logs fog signal",
            "search_mode": "lexical",
            "namespace_scope": "this",
            "top_k": 10,
        }
        found: dict[str, set[Any]] = {}
        try:
            for uri, (label, tail) in docs.items():
                body = {**scope, "source_uri": uri, "content": filler + tail}
                self.call(label, "knowledge.add", body, token)
            for label in ("N-1", "N"):
                out = self.call(label, "knowledge.search", search, token)
                found[label] = {hit.get("source_uri") for hit in out.get("results") or []}
        except AssertionError as e:
            print(f"  {e}")
        for label in ("N-1", "N"):
            self.check(
                found.get(label) == set(docs),
                f"{label} finds the end of a long document each build windowed",
            )

    def vector_methods_across(self) -> None:
        """A namespace's `method` row of `ivf`, and an `ivf` row of a code slot in it,
        which no build serves for code, in an org of its own so that no build holds its
        state from before the rows. A build whose tree carries the migration that stores
        chunk vectors in the coded copy alone (`vector_copy.VECTORS_IN_COPY_MIGRATION`)
        reads the namespace through its clusters, the whole copy as one cluster while no
        `ivf` build has run, and names `ivf` in `vector_methods`. An earlier base build
        scans it: one without the centroids' migration serves no `ivf`, and one with it
        reads the clusters only once an index worker pass has filled the copy and
        written its `ready` row, and the builds run no workers before `one_leader`.
        Either way a search returns what one that asks for brute force returns. Each
        answers the namespace's status: N one block per vector class with its default,
        and the documents namespace-wide scope configured `ivf` by its override, in a
        phase of an `ivf` build; a base build that predates the blocks its flat
        `brute_force` method. A `brute_force` set through N writes the class's scan over
        `ivf`, which a base build that compares the request with `hnsw` alone would
        answer as no change, and the base build searches by the scan once the method
        state it read before the set has aged out of its cache (`STATE_CACHE_SECONDS`).
        A search that sends `brute_force` names `brute_force` in `vector_methods` on
        either build, whatever scan ranked it. A base build with no vector search method
        is checked for nothing here."""
        from server.core.vectors.index.classes import VECTOR_CLASSES
        from server.core.vectors.index.domain import STATE_CACHE_SECONDS

        org = f"mixed-methods-{uuid.uuid4().hex[:8]}"
        scope = {"org": org, "namespace": "mixed-methods"}
        token = mint(org, scope["namespace"])
        for slot, cls in (("method", "documents"), ("method/code/repo@main", "code")):
            sql(
                self.ch_port,
                "INSERT INTO loom.chunk_vector_state "
                "(org, namespace, vector_class, slot, value, actor) VALUES "
                "({org:String}, {ns:String}, {cls:String}, {slot:String}, 'ivf', 'gate')",
                {"org": org, "ns": scope["namespace"], "cls": cls, "slot": slot},
            )
        texts = (
            "The ferry to the island leaves at dawn from the north pier.",
            "Lighthouse keepers log the weather every four hours.",
            "The harbour crane lifts containers onto the freight train.",
            "Fishing boats return to the harbour before the evening tide.",
        )
        entries = [{"source_uri": f"gate://methods/{i}", "content": t} for i, t in enumerate(texts)]
        search = {**scope, "query": "when do boats come back to the harbour", "top_k": 3}

        def answered(label: str, op: str, body: dict[str, Any]) -> dict[str, Any] | None:
            """The answer; None from a build with no such op."""
            try:
                return self.call(label, op, body, token)
            except AssertionError as e:
                if not _no_such_op(e, op):
                    print(f"  {e}")
                    return {}
                return None

        def hits(answer: dict[str, Any] | None) -> list[tuple[Any, Any]]:
            return [
                (h.get("source_uri"), h.get("distance"))
                for h in (answer or {}).get("results") or []
            ]

        added = answered("N", "knowledge.bulk_add", {**scope, "entries": entries}) or {}
        self.check(len(added.get("written") or []) == len(texts), "N adds the documents")
        # An `ivf` scope's phases before, during and after its build: a worker can take
        # the namespace's turn while the builds read it.
        ivf_phases = ("queued", "clustering", "verifying", "ready", "failed")
        scans: dict[str, list[tuple[Any, Any]]] = {}
        for label in self.builds:
            status = answered(label, "knowledge.vector_search_status", scope)
            if status is None and label == "N-1":
                print("  skipped: N-1 has no vector search method")
                continue
            blocks = (status or {}).get("classes") or []
            documents = next((c for c in blocks if c.get("vector_class") == "documents"), {})
            whole = next((s for s in documents.get("scopes") or [] if s.get("scope") == ""), {})
            self.check(
                (
                    [c.get("vector_class") for c in blocks] == list(VECTOR_CLASSES)
                    and (whole.get("configured"), whole.get("source")) == ("ivf", "override")
                    and whole.get("phase") in ivf_phases
                )
                or (label == "N-1" and (status or {}).get("method") == "brute_force"),
                f"{label} answers the status of a namespace whose stored method is ivf",
            )
            served = answered(label, "knowledge.search", search)
            exact = answered(label, "knowledge.search", {**search, "brute_force": True})
            # A tree with the migration that stores chunk vectors in the copy alone reads
            # a new `ivf` namespace through its clusters.
            migrations = self.builds[label].tree / "schemas" / "migrations"
            clustered = any(migrations.glob("*_chunk_vectors_in_copy.sql"))
            method = "ivf" if clustered else "brute_force"
            self.check(
                bool(hits(served))
                and hits(served) == hits(exact)
                and (served or {}).get("vector_methods") == [method]
                and (exact or {}).get("vector_methods") == ["brute_force"],
                f"{label} searches a namespace whose stored method is ivf "
                + ("through its clusters" if clustered else "by the scan"),
            )
            scans[label] = hits(exact)
        changed = answered("N", "knowledge.vector_search_set", {**scope, "method": "brute_force"})
        stored = sql(
            self.ch_port,
            "SELECT argMax(value, written_at) FROM loom.chunk_vector_state "
            "WHERE org = {org:String} AND namespace = {ns:String} AND slot = 'method'",
            {"org": org, "ns": scope["namespace"]},
        )
        self.check(
            (changed or {}).get("changed") is True and stored in ("exact", "codes_first"),
            "N writes a brute_force set over a stored ivf as the class's scan",
        )
        if "N-1" in scans:
            # N-1 serves the method state it read before the set until its cache ages out;
            # 5 s more for the search that reads the state again.
            deadline = time.monotonic() + STATE_CACHE_SECONDS + 5
            after = answered("N-1", "knowledge.search", search)
            while (after or {}).get("vector_methods") == ["ivf"] and time.monotonic() < deadline:
                time.sleep(2)
                after = answered("N-1", "knowledge.search", search)
            self.check(
                bool(hits(after))
                and hits(after) == scans["N-1"]
                and (after or {}).get("vector_methods") == ["brute_force"],
                "N-1 searches by the scan after N's brute_force set",
            )

    def decision_schema_across(self) -> None:
        """A namespace whose `decision` schema N-1 registered with the fields it knows:
        N's `decision.record` and `decision.outcome` add the optional provenance fields to
        that schema, never a second schema of the name, and N-1 records into it after
        them. N reads the decision's record as `memory.chain`'s seed (rule 449); what it
        reads after N-1 records an outcome on it is printed, not checked: a base build that
        knows the fields keeps them (rule 287)."""
        scope = {"org": self.org, "namespace": "mixed-decisions"}
        token = mint(self.org, scope["namespace"])
        decision = {
            **scope,
            "agent": "gate",
            "category": "deploy",
            "reasoning": "The runner image drifted twice this month.",
            "outcome": "pin the runner image by digest",
        }

        def answered(label: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
            try:
                out = self.call(label, op, body, token)
            except AssertionError as e:
                print(f"  {e}")
                out = {}
            self.check(bool(out), f"{label} answers {op} beside a schema N-1 registered")
            return out

        answered("N-1", "decision.record", {**decision, "scenario": "which image N-1 pins"})
        # The consumer an agent's command line names, which N stores as how the answer came.
        mine = {**decision, "scenario": "which image N pins", "consumer": "loom-cli-agent"}
        recorded = answered("N", "decision.record", mine)
        self.check(recorded.get("answered_via") == "agent_http", "N stores how a decision came")
        key = recorded.get("memory_key", "")
        outcome = {**scope, "memory_key": key, "realized_outcome": "held"}
        answered("N", "decision.outcome", outcome)
        answered("N-1", "decision.record", {**decision, "scenario": "which image N-1 pins next"})
        answered("N-1", "decision.outcome", {**outcome, "realized_outcome": "held again"})
        why = {**scope, "memory_key": key, "direction": "why", "depth": 1}
        seed = answered("N", "memory.chain", why).get("seed_decision") or {}
        self.check(seed.get("memory_key") == key, "N reads the decision's record as the seed")
        print(f"  after an N-1 outcome N reads answered_via {seed.get('answered_via', '')!r}")
        listed = answered("N", "memory_schema.list", scope)
        schemas = [s for s in listed.get("schemas") or [] if s.get("name") == "decision"]
        names = {f.get("name") for s in schemas for f in s.get("fields") or []}
        self.check(
            len(schemas) == 1 and {"answered_via", "addressed_to", "question_id"} <= names,
            "N adds the provenance fields to the decision schema N-1 registered",
        )

    def decision_people_across(self) -> None:
        """The people fields of `decision.record` beside N-1 (rule 537). A base build
        without them stores no owner and names it in `ignored_args`. N writes people keys
        only once every live server judges them in a person erasure: while a base build
        without that migration serves, N refuses a record naming an owner 503 `OVERLOADED`
        `rollout_incomplete` with a 30-second retry, writing nothing, and records one
        naming none. Beside a base build that carries it, N stores the owner `asserted`,
        and N-1's `decision.outcome` of that record keeps the owner and its basis, which
        N reads on the record as `memory.chain`'s seed."""
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        decision = {
            **scope,
            "agent": "gate",
            "category": "release",
            "reasoning": "One person signs off each step of the export.",
            "outcome": "ship the export behind a flag",
        }
        owned = {**decision, "owner": "Ana Ruiz"}

        def answered(label: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
            try:
                return self.call(label, op, body)
            except AssertionError as e:
                print(f"  {e}")
                return {}

        base = self.builds["N-1"].tree
        models = base / "server" / "memory" / "api" / "models_decision.py"
        if models.is_file() and "class EvidenceRef" in models.read_text():
            print("  skip  N-1 ignores an owner: it has the people fields")
        else:
            old = answered("N-1", "decision.record", {**owned, "scenario": "who ships on N-1"})
            self.check(
                "owner" in (old.get("ignored_args") or [])
                and "owner" not in (old.get("people") or {}),
                "N-1 stores no owner and names it in ignored_args",
            )
        if not any((base / "schemas" / "migrations").glob("*_person_decision_versions_gate.sql")):
            status, detail = self.answer("N", "decision.record", {**owned, "scenario": "who ships"})
            self.check(
                (status, detail.get("code"), detail.get("retry_after_s"), detail.get("reason"))
                == (503, "OVERLOADED", 30, "rollout_incomplete"),
                "N refuses an owner with a 503 OVERLOADED rollout_incomplete and a 30-second "
                "retry while N-1 serves",
            )
            plain = answered("N", "decision.record", {**decision, "scenario": "which flag"})
            self.check(bool(plain.get("memory_key")), "N records a decision naming no owner")
            return
        recorded = answered("N", "decision.record", {**owned, "scenario": "who ships"})
        people = recorded.get("people") or {}
        self.check(
            (people.get("owner"), people.get("owner_basis")) == ("Ana Ruiz", "asserted"),
            "N stores the owner asserted beside N-1",
        )
        key = recorded.get("memory_key", "")
        answered(
            "N-1", "decision.outcome", {**scope, "memory_key": key, "realized_outcome": "shipped"}
        )
        why = {**scope, "memory_key": key, "direction": "why", "depth": 1}
        seed = answered("N", "memory.chain", why).get("seed_decision") or {}
        self.check(
            (seed.get("realized_outcome"), seed.get("owner"), seed.get("owner_basis"))
            == ("shipped", "Ana Ruiz", "asserted"),
            "an outcome N-1 records keeps the owner N stored",
        )

    def withheld_copy_across(self) -> None:
        """A copy of an assigned source nobody verified for two days, in a namespace of
        its own. N answers `knowledge.get` of it as it answers an address that holds
        nothing, and `knowledge.search` without it. N-1 answers both without an error:
        a base build without the bound on a read of one document serves the copy, one
        with it does not, and which it did is printed, not checked. N-1 stays ready and
        answers after N set an override of the withhold setting, which a base build
        that does not know the setting ignores."""
        from server.knowledge.store import sources as sources_store

        scope = {"org": self.org, "namespace": "mixed-copies"}
        token = mint(self.org, scope["namespace"])
        operator = mint(self.org, "*", role="platform_admin")
        rows = StoreRows(self.ch_port)
        source = assigned_source.encode_assigned_source(
            **scope,
            name="gate-notes",
            source_id=str(uuid.uuid4()),
            worker_subject="sa:mixed-version-worker",
            registrant="sa:mixed-version",
            access=NAMESPACE_ACCESS,
            config=assigned_source.AssignedSourceConfig(
                version=1,
                reader="pages",
                ref="gate-1",
                generation=1,
                profile_digest="0" * 64,
                selection="selected",
                changed_since=False,
                max_documents=assigned_source.DEFAULT_MAX_DOCUMENTS,
                paused=False,
            ),
            items=(assigned_source.AssignedItem(id="page-1"),),
        )
        verified = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0).isoformat()
        state = {"status": "ok", "verified_at": verified, "turn_ended_at": verified}
        uri = assigned_source.assigned_uri(source.source_id, "page-1")
        absent = assigned_source.assigned_uri(str(uuid.uuid4()), "page-1")
        text = "The lamp room log lists every lens the keeper polished."
        search = {**scope, "query": "lamp room lens", "namespace_scope": "this"}
        setting = "knowledge_source_worker_copy_withhold_seconds"

        def read(label: str) -> tuple[dict[str, Any], list[str]]:
            """The build's `knowledge.get` of the copy and the addresses its search hit."""
            got = self.call(label, "knowledge.get", {**scope, "source_uri": uri}, token)
            found = self.call(label, "knowledge.search", search, token)
            return got, [str(hit.get("source_uri")) for hit in found.get("results") or []]

        try:
            # The rows first: a process that read the namespace before them would keep,
            # for the life of its stamp cache, that it holds no assigned source.
            asyncio.run(
                sources_store.write_state(
                    **scope,
                    name=source.name,
                    source_id=source.source_id,
                    state_value="",
                    detail=state,
                    ch=rows,
                )
            )
            asyncio.run(sources_store.insert_assigned_source(source, ch=rows))
            self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": text}, token)
            stored = sql(
                self.ch_port,
                "SELECT count() FROM loom.documents FINAL WHERE org = {org:String} "
                "AND namespace = {ns:String} AND source_uri = {uri:String} "
                "AND superseded_at IS NULL",
                {"org": self.org, "ns": scope["namespace"], "uri": uri},
            )
            self.check(stored == "1", "the copy N added is stored, so a read could serve it")
            got, hits = read("N")
            nothing = self.call("N", "knowledge.get", {**scope, "source_uri": absent}, token)
            as_absent = json.loads(json.dumps(got).replace(uri, absent))
            self.check(
                got.get("found") is False and as_absent == nothing,
                "N answers knowledge.get of a withheld copy as for a missing document",
            )
            self.check(uri not in hits, "N leaves a withheld copy out of knowledge.search")
            got, hits = read("N-1")
            served = [
                op
                for op, shown in (
                    ("knowledge.get", got.get("found")),
                    ("knowledge.search", uri in hits),
                )
                if shown
            ]
            print(f"  note  N-1 serves the withheld copy on: {', '.join(served) or 'no read'}")
            self.check(
                isinstance(got.get("found"), bool),
                "N-1 answers knowledge.get and knowledge.search of a withheld copy",
            )
            try:
                # The smallest bound a build accepts: the copy stays withheld on N.
                self.call("N", "admin/settings.set", {"name": setting, "value": 3600}, operator)
                time.sleep(OVERRIDE_WAIT_S)
                ok, failing = self.builds["N-1"].ready()
                read("N-1")
                self.check(
                    ok,
                    "N-1 stays ready and answers under an override of the withhold bound"
                    + (f" ({failing})" if failing else ""),
                )
            finally:
                self.call("N", "admin/settings.set", {"name": setting, "clear": True}, operator)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build answers the reads of a withheld copy")
        finally:
            # The later checks run with no assigned source in the store.
            retired = dataclasses.replace(source, active=False)
            asyncio.run(sources_store.insert_source(retired, ch=rows))

    def private_channels_across(self) -> None:
        """A chat source whose private channels' copies their members read, with one
        channel and no copy, as `knowledge.source.list` and `inspect` answer it. N-1's
        answer to a platform admin and to the namespace's admin is within N's to the same
        caller, channel by channel and field by field, and item by item; N shows the admin
        the channel by name, so the comparison is not empty; and neither build shows a
        viewer the channel or its id: a fleet mid-upgrade never shows a caller more of a
        private channel than N does (skipped where N-1 reads no private channel)."""
        from server.core.naming import new_mirror_name
        from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
        from server.knowledge.store import mirrors as mirrors_store
        from server.knowledge.store import sources as sources_store

        base = self.builds["N-1"].tree / "server" / "knowledge" / "domain" / "sources.py"
        if "def private_slack" not in base.read_text():
            print("  skip  N-1 reads no private channel")
            return
        scope = {"org": self.org, "namespace": "mixed-private"}
        channel, name = "C0MIXED01", "gate-private-chat"
        now = datetime.now(UTC).replace(microsecond=0)
        src = KnowledgeSource(
            **scope,
            name=name,
            kind="slack",
            source_id=str(uuid.uuid4()),
            created_at=now,
            items=[{"type": "channel", "id": channel}],
            kind_options={"private_channels": {"access": "members"}},
            access=MIRRORED_ACCESS,
            active=True,
        )
        mirror, rows = new_mirror_name(), StoreRows(self.ch_port)
        entry = {"name": "gate-plans", "status": "ok", "private": "1"}
        tokens = {
            "platform admin": mint(self.org, "*", role="platform_admin"),
            "namespace admin": mint(self.org, scope["namespace"], subject="sa:mixed-admin"),
            "viewer": mint(self.org, scope["namespace"], "viewer", "sa:mixed-viewer"),
        }

        def shown(label: str, who: str) -> list[dict[str, Any]]:
            """The source's list entry and its inspect answer on `label` to `who`."""
            listed = self.call(label, "knowledge.source.list", scope, tokens[who])
            [found] = [s for s in listed.get("sources") or [] if s.get("name") == name]
            body = {**scope, "name": name}
            return [found, self.call(label, "knowledge.source.inspect", body, tokens[who])]

        def within(old: dict[str, Any], new: dict[str, Any]) -> bool:
            """Whether every channel and item `old` shows, `new` shows with the same fields."""
            channels = new.get("channels") or []
            return all(
                any(all(c.get(k) == v for k, v in o.items()) for c in channels)
                for o in old.get("channels") or []
            ) and all(i in (new.get("items") or []) for i in old.get("items") or [])

        try:
            asyncio.run(sources_store.insert_source(src, ch=rows))
            asyncio.run(mirrors_store.add_mirror(self.org, scope["namespace"], mirror, ch=rows))
            asyncio.run(
                mirrors_store.record_listing(self.org, mirror, src.source_id, name, now, ch=rows)
            )
            asyncio.run(
                sources_store.write_state(
                    self.org,
                    mirror,
                    src.source_id,
                    source_id=src.source_id,
                    state_value="",
                    detail={"slack_channels": {channel: entry}},
                    ch=rows,
                )
            )
            for who in ("platform admin", "namespace admin"):
                old, new = shown("N-1", who), shown("N", who)
                self.check(
                    all(within(o, n) for o, n in zip(old, new, strict=True)),
                    f"N-1 shows the {who} no more of a private channel than N does",
                )
                self.check(
                    all(channel in [c.get("id") for c in n.get("channels") or []] for n in new),
                    f"N shows the {who} the private channel",
                )
            for label in self.builds:
                self.check(
                    channel not in json.dumps(shown(label, "viewer")),
                    f"{label} shows a viewer no private channel and no id of one",
                )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build answers list and inspect of a source of private channels")
        finally:
            # The later checks run with no source of private channels and no live mirror in
            # the store: a build that boots while a mirror is live sets the session latch,
            # which refuses this gate's undeclared session-content calls.
            retired = dataclasses.replace(src, active=False)
            asyncio.run(sources_store.insert_source(retired, ch=rows))
            asyncio.run(
                mirrors_store.forget_mirrors(self.org, {mirror: scope["namespace"]}, ch=rows)
            )

    def assignment_preview_unknown_to_base(self) -> None:
        """A preview of an assignment sent to N-1. A base build that does not serve the
        operation answers 404 and writes nothing, so neither build then lists a source
        of the name. A base build that serves it is not checked: its answer is its own."""
        op = "knowledge.source.worker_assign_preview"
        scope = {"org": self.org, "namespace": "mixed-preview"}
        token = mint(self.org, scope["namespace"])
        body = {
            **scope,
            "name": "gate-preview",
            "worker_subject": "sa:mixed-version-worker",
            "reader": "pages",
            "ref": "gate-1",
            "generation": 1,
            "profile_digest": "0" * 64,
            "selection": "selected",
            "items": [{"id": "page-1"}],
        }
        try:
            self.call("N-1", op, body, token)
        except AssertionError as refusal:
            if not _no_such_op(refusal, op):
                # A refusal with another status is the answer of a build that serves it.
                print(f"  note  N-1 serves {op}: {str(refusal).partition(chr(10))[0][:200]}")
                return
        else:
            print(f"  note  N-1 serves {op}")
            return
        try:
            listed = {
                label: [
                    str(source.get("name"))
                    for source in self.call(label, "knowledge.source.list", scope, token).get(
                        "sources"
                    )
                    or []
                ]
                for label in self.builds
            }
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build lists the sources after a preview N-1 does not serve")
            return
        self.check(
            all("gate-preview" not in names for names in listed.values()),
            "the preview sent to N-1 answers 404 and neither build lists a source of the name",
        )

    def labelled_outputs_unknown_to_base(self) -> None:
        """The labelled outputs' list and a declassify dry run sent to each build. A base
        build that does not serve them answers 404, which the dashboard's tab shows as
        unavailable; N answers both. A base build that serves them is not checked."""
        scope = {"org": self.org, "namespace": "mixed-labelled"}
        token = mint(self.org, scope["namespace"], subject="gate-admin@example.com", person=True)
        calls: dict[str, dict[str, Any]] = {
            "governance.labelled_list": {**scope, "view": "namespaces"},
            "governance.declassify": {**scope, "filter": {"lapsed": True}, "dry_run": True},
        }
        for op, body in calls.items():
            try:
                self.call("N-1", op, body, token)
            except AssertionError as refusal:
                if not _no_such_op(refusal, op):
                    print(f"  note  N-1 serves {op}: {str(refusal).partition(chr(10))[0][:200]}")
                    continue
            else:
                print(f"  note  N-1 serves {op}")
                continue
            try:
                self.call("N", op, body, token)
                served = True
            except AssertionError as e:
                print(f"  {e}")
                served = False
            self.check(served, f"N-1 answers {op} as an unknown op, and N answers it")

    def revoke_dry_run_across(self) -> None:
        """A revoke dry run sent to each build. N answers `dry_run: true`; N-1, whose
        revoke may have no `dry_run`, refuses it with 422 UNKNOWN_ARGUMENT or answers it the
        same. On either answer the grant stays active, as both builds list it."""
        scope = {"org": self.org, "namespace": "mixed-revoke"}
        token = mint(self.org, scope["namespace"], subject="gate-admin@example.com", person=True)
        grant = {**scope, "subject": "gate-reader@example.com", "role": "viewer"}
        try:
            self.call("N", "grants.create", grant, token)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N grants the subject a revoke dry run then names")
            return
        body = {**scope, "subject": grant["subject"], "dry_run": True}
        for label, srv in self.builds.items():
            r = httpx.post(
                f"{srv.url}/v1/grants.revoke",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=CALL_TIMEOUT_S,
            )
            answer: dict[str, Any] = {}
            with contextlib.suppress(ValueError):
                answer = r.json()
            detail = answer.get("detail")
            code = detail.get("code") if isinstance(detail, dict) else None
            if r.status_code == 422 and label == "N-1":
                self.check(
                    code == "UNKNOWN_ARGUMENT",
                    f"{label} refuses a revoke dry run it cannot honour ({code})",
                )
            else:
                self.check(
                    r.status_code == 200
                    and (answer.get("dry_run"), answer.get("revoked")) == (True, False),
                    f"{label} answers a revoke dry run as one ({r.status_code} {r.text[:200]})",
                )
        for label in self.builds:
            try:
                rows = self.call(label, "grants.list", scope, token).get("rows") or []
            except AssertionError as e:
                print(f"  {e}")
                rows = []
            self.check(
                any(
                    row.get("subject") == grant["subject"] and row.get("status") == "active"
                    for row in rows
                ),
                f"{label} lists the grant active after the dry runs",
            )

    def one_document_remove_on_the_base(self) -> None:
        """A one-document Remove of an entry that keeps one document out whole, its
        address sent as `address` and as `confirm`. A base build that does not know
        `address` refuses it 422 `CONFIRM_REQUIRED`, and the entry still holds the
        address; this build then lets the document back, and the entry, still active,
        holds it no more (rule 891; the base build's part skipped where it knows
        `address`). The entry is inserted as a speaker erasure writes one."""
        from server.erasure.app.speaker_entries import entry_id_of
        from server.knowledge.app.removal_audit import address_sha256

        scope = {"org": self.org, "namespace": "mixed-keep-out"}
        token = mint(self.org, scope["namespace"])
        erasure_id = str(uuid.uuid4())
        entry_id = entry_id_of(erasure_id, scope["namespace"])
        address = "doc://gate/kept-out-page"
        at = address_sha256(address)
        row = {
            **scope,
            "entry_id": entry_id,
            "erasure_id": erasure_id,
            "reference": "T-891",
            # Hashes no write of the gate holds: the entry keeps nothing else out.
            "email_sha256": ["0" * 64],
            "slack_id_sha256": [],
            "name_sha256": [],
            "title_token_sha256": [],
            "added_sha256": [at],
            "form_sha256": ["1" * 64],
            "state": "active",
            "version": time.time_ns(),
        }
        asyncio.run(StoreRows(self.ch_port).insert("loom.speaker_suppressions", [row]))

        def held() -> tuple[str, bool]:
            """The entry's state, and whether it still holds the address."""
            got = sql(
                self.ch_port,
                "SELECT state, has(added_sha256, {at:String}) FROM loom.speaker_suppressions"
                " FINAL WHERE org = {org:String} AND namespace = {ns:String}"
                " AND entry_id = {id:String}",
                {"org": self.org, "ns": scope["namespace"], "id": entry_id, "at": at},
            )
            state, _, has = got.partition("\t")
            return state, has == "1"

        body = {**scope, "entry_id": entry_id, "confirm": address, "address": address}
        op = "erasure.suppressions_remove"
        base = self.builds["N-1"].tree / "server" / "erasure" / "app" / "suppressions.py"
        if base.is_file() and "confirm_is_entry_id" in base.read_text(encoding="utf-8"):
            print("  skip  a one-document Remove on N-1: N-1 knows address")
        else:
            status, detail = self.answer("N-1", op, body, token=token)
            self.check(
                (status, detail.get("code")) == (422, "CONFIRM_REQUIRED"),
                "N-1 refuses a one-document Remove with a 422 CONFIRM_REQUIRED "
                f"({status} {detail.get('code')})",
            )
            self.check(
                held() == ("active", True),
                "the entry keeps the document out after N-1 refused the one-document Remove",
            )
        try:
            done = self.call("N", op, body, token)
        except AssertionError as e:
            print(f"  {e}")
            done = {}
        self.check(
            (done.get("removed"), done.get("address")) == (True, address),
            "N lets the one document back",
        )
        self.check(
            held() == ("active", False),
            "the entry N let the document out of stays active and holds its address no more",
        )

    def removal_lapse_across(self) -> None:
        """A bot's row N writes into the place `t` from the collection `n`, which everyone
        in the org reads, carries a removal of `n`. Both builds serve it to a reader of `t`
        alone; once N revokes `everyone` on `n`, each withholds it from that reader within
        `GRANT_WAIT_S` and still serves it to a reader of `n`."""
        tag = uuid.uuid4().hex[:6]
        n, t, key = f"col-mixed-lapse-{tag}", f"mixed-lapse-{tag}", "lapse_plan"
        owner_subject = f"gate-owner-{tag}"
        owner = mint(self.org, "*", role=["admin", "org_admin"], subject=owner_subject)
        writer = mint(self.org, t, role="writer", subject=f"gate-bot-{tag}", also=(n,))
        lacking = mint(self.org, t, role="viewer", subject=f"gate-reader-{tag}")
        holding = mint(self.org, t, role="viewer", subject=owner_subject, also=(n,))
        at = {"org": self.org, "namespace": t, "agent": "bot"}
        text = "The lighthouse keeper logs the tide twice a day."
        everyone = {"org": self.org, "namespace": n, "subject": "everyone"}
        try:
            self.call("N", "collection.create", {"org": self.org, "namespace": n}, owner)
            self.call("N", "grants.create", {**everyone, "role": "viewer"}, owner)
            source = {**at, "namespace": n, "memory_key": "src", "value": text, "labels": []}
            self.call("N", "memory.set", source, owner)
            derived = {**at, "memory_key": key, "value": text, "derived_from": [f"memory:{n}/src"]}
            self.call("N", "memory.set", derived, writer)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N writes a row from a collection everyone in the org reads")
            return
        stored = sql(
            self.ch_port,
            "SELECT arrayStringConcat(reach_removed, ',') FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND memory_key = {key:String} AND tombstoned_at IS NULL",
            {"org": self.org, "ns": t, "key": key},
        )
        self.check(
            stored.startswith(f"{n}#") and stored.endswith(":everyone") and "," not in stored,
            f"N stores the row with a removal of the collection ({stored!r})",
        )

        def served(label: str, token: str) -> bool | None:
            """Whether the build lists the row to `token`; None when it does not answer."""
            try:
                entries = self.call(label, "memory.list", at, token).get("entries") or []
            except AssertionError as e:
                print(f"  {e}")
                return None
            return any(entry.get("memory_key") == key for entry in entries)

        for label in self.builds:
            self.check(
                served(label, lacking) is True,
                f"{label} serves the row to a reader of the place alone before the revoke",
            )
        try:
            self.call("N", "grants.revoke", everyone, owner)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N revokes everyone on the collection")
            return
        for label in self.builds:
            deadline = time.monotonic() + GRANT_WAIT_S
            while (lacked := served(label, lacking)) is not False and time.monotonic() < deadline:
                time.sleep(1)
            self.check(
                lacked is False,
                f"{label} withholds the row from a reader who cannot read the collection",
            )
            self.check(
                served(label, holding) is True,
                f"{label} still serves the row to a reader of the collection",
            )

    def public_grant_across(self) -> None:
        """A grant of the collection `p` to `public`. A base build without its write path
        refuses it as a grant to the reserved subject, 422 `public_reserved`, and its dry
        run with a 422, and writes no grant; one that answers the dry run itself is
        printed, not judged. While a base build without the audience gate serves, N refuses
        the dry run 503 `rollout_incomplete` with a 30-second retry: that build would serve
        a child of a collection granted to `public` under it. Beside a base build that
        carries the gate, N grants `p` after its dry run, and a read for the audience
        `public` on the base build serves `p` within `GRANT_WAIT_S` and never its child
        `c`. The base build answers every reader of `p` the dry run's record as stored, so
        its `audit.list` of it holds no place and no count the caller's reach, read scope
        or removal entries decide, and not the hash N answered, which covers the removal
        entries of the caller's places (rule 867 of `docs/architecture/rolling-upgrades.md`)."""
        tag = uuid.uuid4().hex[:6]
        p, c = f"col-mixed-public-{tag}", f"col-mixed-public-{tag}-child"
        owner = mint(
            self.org, "*", role=["admin", "org_admin"], subject=f"gate-owner-{tag}", person=True
        )
        uris = {p: f"gate://public-{tag}/p", c: f"gate://public-{tag}/c"}
        grant = {"org": self.org, "namespace": p, "subject": "public", "role": "viewer"}

        def post(build: str, op: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            """The status `build` answers `op` with for the owner, and its JSON body."""
            r = httpx.post(
                f"{self.builds[build].url}/v1/{op}",
                json=body,
                headers={"Authorization": f"Bearer {owner}"},
                timeout=CALL_TIMEOUT_S,
            )
            answer: Any = None
            with contextlib.suppress(ValueError):
                answer = r.json()
            return r.status_code, answer if isinstance(answer, dict) else {}

        def refusal(answer: dict[str, Any]) -> dict[str, Any]:
            detail = answer.get("detail")
            return detail if isinstance(detail, dict) else {}

        try:
            self.call("N", "collection.create", {"org": self.org, "namespace": p}, owner)
            child = {"org": self.org, "namespace": c, "parent": p}
            self.call("N", "collection.create", child, owner)
            for namespace, uri in uris.items():
                text = "The harbour master posts the tide table at dawn."
                document = {"org": self.org, "namespace": namespace, "source_uri": uri}
                self.call("N", "knowledge.upsert", {**document, "content": text}, owner)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N makes a collection and its child, each with a document")
            return
        status, answer = post("N-1", "grants.create", grant)
        if status == 200 and answer.get("granted") is False:
            print("  skip  public grant: N-1 answers a grant to public with its dry run")
            return
        reason = refusal(answer).get("reason")
        self.check(
            (status, reason) == (422, "public_reserved"),
            f"N-1 refuses a grant to public as the reserved subject ({status} {reason})",
        )
        status, answer = post("N-1", "grants.create", {**grant, "dry_run": True})
        self.check(
            status == 422,
            f"N-1 refuses a dry run of a grant to public ({status} {refusal(answer).get('code')})",
        )
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if not any(migrations.glob("*_audience_gate.sql")):
            status, answer = post("N", "grants.create", {**grant, "dry_run": True})
            detail = refusal(answer)
            got = (status, detail.get("reason"), detail.get("retry_after_s"))
            self.check(
                got == (503, "rollout_incomplete", 30),
                f"N refuses a grant to public while N-1 serves {got}",
            )
            return
        try:
            preview = self.call("N", "grants.create", {**grant, "dry_run": True}, owner)
            confirm = {**grant, "preview_sha256": preview["preview"]["preview_sha256"]}
            self.call("N", "grants.create", confirm, owner)
        except (AssertionError, KeyError, TypeError) as e:
            print(f"  {e}")
            self.check(False, "N grants the collection to public after its dry run")
            return

        def served(namespace: str) -> bool | None:
            """Whether N-1 serves the namespace's document to a read for the audience
            `public`; None for an answer that is neither a result list nor a refusal."""
            body = {
                "org": self.org,
                "namespace": namespace,
                "query": "harbour tide table",
                "search_mode": "lexical",
                "namespace_scope": "this",
                "audience": "public",
            }
            status, answer = post("N-1", "knowledge.search", body)
            if status in (403, 404):
                return False
            if status != 200:
                return None
            return uris[namespace] in {hit.get("source_uri") for hit in answer.get("results") or []}

        deadline = time.monotonic() + GRANT_WAIT_S
        while (opened := served(p)) is not True and time.monotonic() < deadline:
            time.sleep(1)
        self.check(opened is True, "N-1 serves a collection N granted to public to its audience")
        self.check(
            served(c) is False,
            "N-1 does not serve the child of a collection N granted to public to its audience",
        )

        def recorded() -> list[str]:
            """The subjects of the dry run records on `p` N-1's `audit.list` answers."""
            body = {"org": self.org, "namespace": p, "event_type": "grants.public_preview"}
            rows = post("N-1", "audit.list", body)[1].get("rows")
            return [str(r.get("subject")) for r in rows] if isinstance(rows, list) else []

        deadline = time.monotonic() + GRANT_WAIT_S
        while not (subjects := recorded()) and time.monotonic() < deadline:
            time.sleep(1)
        reach = (
            "items_readable",
            "rows_readable",
            "lapsed_withheld",
            "shadow_rows_withheld",
            confirm["preview_sha256"],
        )
        told = [s for s in subjects if any(field in s for field in reach)]
        self.check(
            bool(subjects) and not told,
            "N-1 answers N's dry run record with no place and no count the caller's reach,"
            f" read scope or removal entries decide {told}",
        )

    def link_check_across(self) -> None:
        """A stored address checked on each build. N answers each entry in order, read
        from stored state. A base build that does not serve `knowledge.source.locate`
        answers 404, which the dashboard shows as a server that does not check links yet;
        one that serves it answers the same entries."""
        op = "knowledge.source.locate"
        entries = ["gdrive:mixed-version-check"]
        body = {"org": self.org, "namespace": self.ident["namespace"], "entries": entries}
        new = self.call("N", op, body)
        self.check(
            [e.get("entry") for e in new.get("entries") or []] == entries,
            "N answers a link check entry by entry",
        )
        try:
            old = self.call("N-1", op, body)
        except AssertionError as refusal:
            self.check(_no_such_op(refusal, op), "N-1 answers a link check it does not have as 404")
        else:
            self.check(
                [e.get("entry") for e in old.get("entries") or []] == entries,
                "N-1 answers a link check entry by entry, as N does",
            )

    def base_worker_features(self, poll: dict[str, Any], worker: str) -> list[str] | None:
        """The `server_features` N-1's claim answer lists, asked with a digest no source
        holds, so the answer is `none`. None from a base build with no claim op: it
        serves no worker turn, so a turn N claimed has no call that build answers."""
        op = "knowledge.source.worker.claim"
        try:
            answer = self.call("N-1", op, {**poll, "profile_digests": ["0" * 64]}, worker)
        except AssertionError as refusal:
            if not _no_such_op(refusal, op):
                raise
            return None
        return list(answer.get("server_features") or [])

    def qualification_across(self) -> None:
        """A worker turn N claimed names `qualify` and lists `contract_v2`. Its last
        commit, carrying a report and served by a base build that does not store one,
        is answered `ok` with `qualification` in `ignored_args`, and since that build
        records no try, N's next claim of the source asks again. A base build whose
        claim answer lists `contract_v2` stores reports and is not checked, nor is one
        that serves no worker turn."""
        scope = {"org": self.org, "namespace": "mixed-qualify"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-qualifier"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version qualification").hexdigest()
        source = {**scope, "name": "gate-qualify"}
        poll = {"org": self.org, "readers": ["pages"], "profile_digests": [digest]}
        claim = "knowledge.source.worker.claim"
        try:
            features = self.base_worker_features(poll, worker)
            if features is None:
                print("  skip  qualification: N-1 serves no worker turn")
                return
            if "contract_v2" in features:
                print("  skip  qualification: N-1 lists contract_v2 and stores reports")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            turn = self.call("N", claim, poll, worker)
            asked = (turn.get("source") or {}).get("qualify")
            self.check(
                "contract_v2" in (turn.get("server_features") or [])
                and asked == {"stage": "live", "reason": "first"},
                f"N's claim lists contract_v2 and asks the turn to qualify ({asked})",
            )
            report = {
                "spec_digest": digest,
                "stage": "live",
                "results": [{"word": "listing", "outcome": "proven"}],
                "ran_at": datetime.now(UTC).isoformat(),
            }
            last = {**source, "claim": turn["claim"], "seq": 1, "done": True}
            ended = self.call(
                "N-1",
                "knowledge.source.worker.commit",
                {**last, "listing": "complete", "qualification": report},
                worker,
            )
            self.check(
                ended.get("status") == "ok"
                and "qualification" in (ended.get("ignored_args") or [])
                and not ended.get("qualification"),
                "N-1 answers a last commit carrying a report ok and names it in ignored_args",
            )
            self.call("N", "knowledge.source.sync_now", source, admin)
            again = self.call("N", claim, poll, worker)
            asked = (again.get("source") or {}).get("qualify")
            self.check(
                asked == {"stage": "live", "reason": "first"},
                f"N asks the next turn to qualify after N-1 dropped the report ({asked})",
            )
            self.call(
                "N",
                "knowledge.source.worker.commit",
                {**source, "claim": again["claim"], "seq": 1, "done": True, "listing": "complete"},
                worker,
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a qualifying turn's claim and last commit")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-qualify"}, admin
                )

    def declared_contract_across(self) -> None:
        """A worker turn N claimed lists `contract_declared`. Its done commit, carrying the
        spec's contract and served by a base build that does not store one, is answered
        `ok` with `contract` in `ignored_args`, and N's inspect shows the one data set,
        `documents`, of a source that declares none. The next done commit, served by N,
        stores the contract, and N's inspect shows the data sets it declares. A base build
        whose claim answer lists `contract_declared` stores contracts and is not checked,
        nor is one that serves no worker turn."""
        scope = {"org": self.org, "namespace": "mixed-contract"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-declarer"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version declared contract").hexdigest()
        source = {**scope, "name": "gate-contract"}
        poll = {"org": self.org, "readers": ["pages"], "profile_digests": [digest]}
        claim = "knowledge.source.worker.claim"
        declared = {"data_sets": [{"name": "pages"}, {"name": "files"}]}

        def data_sets() -> list[str]:
            inspected = self.call("N", "knowledge.source.inspect", source, admin)
            shown = (inspected.get("contract") or {}).get("data_sets") or []
            return [str(d.get("name")) for d in shown]

        try:
            features = self.base_worker_features(poll, worker)
            if features is None:
                print("  skip  declared contract: N-1 serves no worker turn")
                return
            if "contract_declared" in features:
                print("  skip  declared contract: N-1 lists contract_declared and stores it")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            turn = self.call("N", claim, poll, worker)
            self.check(
                "contract_declared" in (turn.get("server_features") or []),
                "N's claim lists contract_declared",
            )
            done = {**source, "seq": 1, "done": True, "listing": "complete", "contract": declared}
            ended = self.call(
                "N-1", "knowledge.source.worker.commit", {**done, "claim": turn["claim"]}, worker
            )
            self.check(
                ended.get("status") == "ok" and "contract" in (ended.get("ignored_args") or []),
                "N-1 answers a done commit declaring a contract ok and names it in ignored_args",
            )
            shown = data_sets()
            self.check(
                shown == ["documents"],
                f"N shows the one data set of a source whose contract N-1 dropped ({shown})",
            )
            self.call("N", "knowledge.source.sync_now", source, admin)
            again = self.call("N", claim, poll, worker)
            stored = self.call(
                "N", "knowledge.source.worker.commit", {**done, "claim": again["claim"]}, worker
            )
            self.check(
                stored.get("status") == "ok"
                and "contract" not in (stored.get("ignored_args") or []),
                "N stores the contract the next done commit declares",
            )
            shown = data_sets()
            self.check(
                shown == ["pages", "files"],
                f"N shows the data sets the stored contract declares ({shown})",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a done commit that declares a contract")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-contract"}, admin
                )

    def table_contract_across(self) -> None:
        """A worker turn N claimed puts a document's declared links and facets and reports
        a table contract on its done commit. A base build that knows none of the three
        stores the copy without them and answers the done commit `ok`, naming each in
        `ignored_args`, so N shows the source no contract. The next turn, served by N,
        stores the links and facets with the document's next revision, and its done
        commit's contract, which list and inspect then answer. A base build that stores
        the links and facets is not checked, nor is one that serves no worker turn."""
        scope = {"org": self.org, "namespace": "mixed-table"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-tabler"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version table contract").hexdigest()
        source = {**scope, "name": "gate-table"}
        poll = {"org": self.org, "readers": ["pages"], "profile_digests": [digest]}
        claim, commit = "knowledge.source.worker.claim", "knowledge.source.worker.commit"
        contract = {
            "contract": 1,
            "kind": "table",
            "access": "namespace",
            "deletion_mode": "snapshot",
            "kit": {"passed": True},
        }
        declared = {
            "links": [{"relation": "references", "target": "https://wiki.example.com/a"}],
            "facets": {"priority": ["high"]},
        }

        def put(build: str, claimed: str, revision: str, text: str) -> dict[str, Any]:
            body = {
                **source,
                "claim": claimed,
                "document_id": "page-1",
                "revision": revision,
                "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "title": "Pump schedule",
                "mime_type": "text/markdown",
                "payload": text,
                **declared,
            }
            return self.call(build, "knowledge.source.worker.put", body, worker)

        def entries(uri: str) -> list[int]:
            """Whether the live copy keeps declared links, and declared facets."""
            row = sql(
                self.ch_port,
                "SELECT JSONHas(metadata, 'entry_links'), JSONHas(metadata, 'entry_facets') "
                "FROM loom.documents FINAL WHERE org = {org:String} "
                "AND namespace = {ns:String} AND source_uri = {uri:String} "
                "AND superseded_at IS NULL FORMAT JSONCompactEachRow",
                {"org": self.org, "ns": scope["namespace"], "uri": uri},
            )
            return list(json.loads(row)) if row else []

        def shown() -> list[Any]:
            listed = self.call("N", "knowledge.source.list", scope, admin).get("sources") or []
            inspected = self.call("N", "knowledge.source.inspect", source, admin)
            return [
                *(s.get("table_contract") for s in listed if s.get("name") == source["name"]),
                inspected.get("table_contract"),
            ]

        try:
            if self.base_worker_features(poll, worker) is None:
                print("  skip  table contract: N-1 serves no worker turn")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            turn = self.call("N", claim, poll, worker)
            claimed = str(turn["claim"])
            first = put("N-1", claimed, "r1", "The pump runs at dawn.")
            ignored = set(first.get("ignored_args") or [])
            if not {"links", "facets"} <= ignored:
                print("  skip  table contract: N-1 stores declared links and facets")
                return
            uri = str(first.get("source_uri"))
            self.check(
                first.get("status") == "stored" and entries(uri) == [0, 0],
                "N-1 stores a put declaring links and facets without them and names both "
                "in ignored_args",
            )
            done = {**source, "seq": 1, "done": True, "table_contract": contract}
            ended = self.call("N-1", commit, {**done, "claim": claimed}, worker)
            self.check(
                ended.get("status") == "ok"
                and "table_contract" in (ended.get("ignored_args") or []),
                "N-1 answers a done commit carrying a table contract ok and names it in "
                "ignored_args",
            )
            before = shown()
            self.check(
                before == [None, None],
                f"N shows no contract for a source whose report N-1 dropped ({before})",
            )
            self.call("N", "knowledge.source.sync_now", source, admin)
            again = str(self.call("N", claim, poll, worker)["claim"])
            second = put("N", again, "r2", "The pump runs at dawn and at dusk.")
            self.check(
                second.get("status") == "stored"
                and (second.get("links_invalid"), second.get("facets_invalid")) == (0, 0)
                and entries(uri) == [1, 1],
                "N stores the declared links and facets with the document's next revision",
            )
            stored = self.call("N", commit, {**done, "claim": again}, worker)
            self.check(
                stored.get("status") == "ok"
                and "table_contract" not in (stored.get("ignored_args") or []),
                "N stores the table contract the next done commit reports",
            )
            after = shown()
            self.check(
                len(after) == 2
                and all(
                    isinstance(c, dict)
                    and (c.get("contract"), c.get("kind"), c.get("kit_passed"))
                    == (1, "table", True)
                    for c in after
                ),
                f"N's list and inspect answer the stored contract ({after})",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a put declaring links and a table contract")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-table"}, admin
                )

    def access_probe_across(self) -> None:
        """A worker of this build lists `features` on its claim and says on its last
        commit whether it put the access probe (`canary_put`). A base build that stores
        reports and knows neither serves both, names each in `ignored_args`, asks for no
        probe and stores the report, so the worker keeps its turns on an older replica,
        and N reads that report: its next claim asks for no qualification. A base build
        that reads `features`, stores no report or serves no worker turn is not
        checked."""
        scope = {"org": self.org, "namespace": "mixed-probe"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-prober"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version access probe").hexdigest()
        source = {**scope, "name": "gate-probe"}
        poll = {"org": self.org, "readers": ["pages"], "profile_digests": [digest]}
        claim, commit = "knowledge.source.worker.claim", "knowledge.source.worker.commit"
        try:
            features = self.base_worker_features(poll, worker)
            if features is None or "contract_v2" not in features:
                print("  skip  access probe: N-1 stores no report or serves no worker turn")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            turn = self.call("N-1", claim, {**poll, "features": ["qualify_canary"]}, worker)
            if "features" not in (turn.get("ignored_args") or []):
                print("  skip  access probe: N-1 reads the claim's features")
                return
            asked = (turn.get("source") or {}).get("qualify") or {}
            self.check(
                turn.get("status") == "claimed" and "canary" not in asked,
                f"N-1 serves a claim listing features and asks for no access probe ({asked})",
            )
            report = {
                "spec_digest": digest,
                "stage": "live",
                "results": [{"word": "listing", "outcome": "proven"}],
                "ran_at": datetime.now(UTC).isoformat(),
            }
            last = {**source, "claim": turn["claim"], "seq": 1, "done": True}
            # As a worker sends it whose claim N answered with a probe it put.
            last |= {"listing": "complete", "qualification": report, "canary_put": True}
            ended = self.call("N-1", commit, last, worker)
            self.check(
                ended.get("status") == "ok"
                and "canary_put" in (ended.get("ignored_args") or [])
                and ended.get("qualification") == "stored",
                "N-1 stores the report of a last commit carrying canary_put and names it in "
                "ignored_args",
            )
            self.call("N", "knowledge.source.sync_now", source, admin)
            again = self.call("N", claim, {**poll, "features": ["qualify_canary"]}, worker)
            self.check(
                again.get("status") == "claimed" and "qualify" not in (again.get("source") or {}),
                "N reads the report N-1 stored and asks the next turn for no qualification",
            )
            self.call(
                "N",
                commit,
                {**source, "claim": again["claim"], "seq": 1, "done": True, "listing": "complete"},
                worker,
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a claim listing features and its last commit")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-probe"}, admin
                )

    def put_dates_across(self) -> None:
        """A worker turn N claimed lists `put_dates`, so the worker puts a document with
        its creation time and author. A base build that does not store them answers the
        put `stored`, names both in `ignored_args` and stores the copy without them. N
        then answers that copy at its revision and searchable, which is what makes the
        worker's next turn count it `unchanged` and send no put, and N stores both with
        the document's next revision. A base build whose claim answer lists `put_dates`
        stores them and is not checked, nor is one that serves no worker turn."""
        scope = {"org": self.org, "namespace": "mixed-dates"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-dater"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version put dates").hexdigest()
        source = {**scope, "name": "gate-dates"}
        poll = {"org": self.org, "readers": ["pages"], "profile_digests": [digest]}
        claim = "knowledge.source.worker.claim"
        dates = {"created_at": "2025-01-10T08:00:00+00:00", "source_author": "Ana Example"}

        def put(build: str, claimed: str, revision: str, text: str) -> dict[str, Any]:
            body = {
                **source,
                "claim": claimed,
                "document_id": "page-1",
                "revision": revision,
                "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "title": "Tide table",
                "mime_type": "text/markdown",
                "payload": text,
                **dates,
            }
            return self.call(build, "knowledge.source.worker.put", body, worker)

        def stamped(uri: str) -> list[str]:
            """The live copy's revision, creation time and author, '' where it has none."""
            row = sql(
                self.ch_port,
                "SELECT JSONExtractString(metadata, 'source_revision'), "
                "JSONExtractString(metadata, 'source_created_at'), "
                "JSONExtractString(metadata, 'source_author') "
                "FROM loom.documents FINAL WHERE org = {org:String} "
                "AND namespace = {ns:String} AND source_uri = {uri:String} "
                "AND superseded_at IS NULL FORMAT JSONCompactEachRow",
                {"org": self.org, "ns": scope["namespace"], "uri": uri},
            )
            return list(json.loads(row)) if row else []

        try:
            features = self.base_worker_features(poll, worker)
            if features is None:
                print("  skip  put dates: N-1 serves no worker turn")
                return
            if "put_dates" in features:
                print("  skip  put dates: N-1 lists put_dates and stores them")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            turn = self.call("N", claim, poll, worker)
            self.check(
                "put_dates" in (turn.get("server_features") or []),
                "N's claim answer lists put_dates, so the worker sends the two fields",
            )
            claimed = str(turn["claim"])
            first = put("N-1", claimed, "r1", "The tide table lists each slack water.")
            uri = str(first.get("source_uri"))
            self.check(
                first.get("status") == "stored"
                and {"created_at", "source_author"} <= set(first.get("ignored_args") or [])
                and stamped(uri) == ["r1", "", ""],
                "N-1 stores a put carrying a creation time and an author without them "
                "and names both in ignored_args",
            )
            held = self.call(
                "N",
                "knowledge.source.worker.stored",
                {**source, "claim": claimed, "document_ids": ["page-1"]},
                worker,
            ).get("items")
            self.check(
                [(item.get("revision"), item.get("searchable")) for item in held or []]
                == [("r1", True)],
                "N answers the copy N-1 stored at its revision and searchable, so the "
                f"worker's next turn puts nothing for it ({held})",
            )
            second = put("N", claimed, "r2", "The tide table lists each slack water, by day.")
            self.check(
                second.get("status") == "stored"
                and stamped(uri) == ["r2", dates["created_at"], dates["source_author"]],
                "N stores the creation time and the author with the document's next revision",
            )
            done = {**source, "claim": claimed, "seq": 1, "done": True}
            self.call("N", "knowledge.source.worker.commit", done, worker)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a put carrying a creation time and an author")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-dates"}, admin
                )

    def link_pattern_across(self) -> None:
        """A worker turn N claimed lists `link_patterns`. Its last commit, carrying a report,
        the link pattern the spec declares and the harness's check of it, served by a base
        build that stores reports and knows neither link field, is answered `ok` with both
        in `ignored_args` and the report stored, so N shows no link pattern: none is
        stored for the assigned digest. The next qualifying turn's last commit, served by
        N, stores both, and N shows the pattern proven. A base build that lists
        `link_patterns`, stores no report or serves no worker turn is not checked."""
        scope = {"org": self.org, "namespace": "mixed-links"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-linker"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version link pattern").hexdigest()
        source = {**scope, "name": "gate-links"}
        poll = {"org": self.org, "readers": ["pages"], "profile_digests": [digest]}
        claim, commit = "knowledge.source.worker.claim", "knowledge.source.worker.commit"
        pattern = "https://pages.example.com/p/{id}"

        def shown() -> Any:
            inspected = self.call("N", "knowledge.source.inspect", source, admin)
            return (inspected.get("contract") or {}).get("link_pattern")

        try:
            features = self.base_worker_features(poll, worker)
            if features is None or "contract_v2" not in features:
                print("  skip  link pattern: N-1 stores no report or serves no worker turn")
                return
            if "link_patterns" in features:
                print("  skip  link pattern: N-1 lists link_patterns and stores them")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            turn = self.call("N", claim, poll, worker)
            self.check(
                "link_patterns" in (turn.get("server_features") or []),
                "N's claim lists link_patterns, so the worker sends the pattern and its check",
            )
            report = {
                "spec_digest": digest,
                "stage": "live",
                "results": [{"word": "listing", "outcome": "proven"}],
                "ran_at": datetime.now(UTC).isoformat(),
            }
            last = {**source, "seq": 1, "done": True, "listing": "complete"}
            last |= {
                "qualification": report,
                "link_pattern": pattern,
                "link_pattern_check": {"outcome": "passed"},
            }
            ended = self.call("N-1", commit, {**last, "claim": turn.get("claim", "")}, worker)
            self.check(
                ended.get("status") == "ok"
                and {"link_pattern", "link_pattern_check"} <= set(ended.get("ignored_args") or [])
                and ended.get("qualification") == "stored",
                "N-1 stores the report of a last commit carrying a link pattern and its check "
                "and names both in ignored_args",
            )
            self.check(
                shown() is None, "N shows no link pattern for the digest after N-1 dropped it"
            )
            self.call("N", "knowledge.source.sync_now", {**source, "qualify": True}, admin)
            again = self.call("N", claim, poll, worker)
            stored = self.call("N", commit, {**last, "claim": again.get("claim", "")}, worker)
            self.check(
                stored.get("qualification") == "stored"
                and not {"link_pattern", "link_pattern_check"}
                & set(stored.get("ignored_args") or []),
                "N stores the link pattern and its check the next last commit carries",
            )
            proven = shown() or {}
            self.check(
                (proven.get("pattern"), proven.get("proven")) == (pattern, True),
                f"N shows the pattern proven once it stored its check ({proven})",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a last commit carrying a link pattern")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-links"}, admin
                )

    def revision_turn_across(self) -> None:
        """A namespace admin asks N to qualify a revision of a source's spec. A base build
        ignores the claim's `qualify_revision` and binds the turn to the assigned spec.
        The last commit of the turn N binds to the revision, served by a base build that
        declares `contract` and knows no revision, is refused 422 `UNKNOWN_ARGUMENT` when
        it carries `revision_contract`, a close match of `contract`, and writes nothing,
        so N shows the revision with no report. Sent without that field, as a revision
        that declares no contract sends it, that build serves it as a turn of the assigned
        spec whose report is of another digest, so it records no report of the revision,
        whose try N recorded at the claim; once the admin asks again, N's next claim binds
        the revision again and N records the report that turn's last commit carries. A
        base build that lists `link_patterns` knows revisions, and one that does not list
        `contract_declared` or serves no worker turn is not checked."""
        scope = {"org": self.org, "namespace": "mixed-revision"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-reviser"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version assigned spec").hexdigest()
        revision = hashlib.sha256(b"mixed-version revision").hexdigest()
        source = {**scope, "name": "gate-revision"}
        poll = {
            "org": self.org,
            "readers": ["pages"],
            "profile_digests": [digest, revision],
            "features": ["qualify_revision"],
        }
        claim, commit = "knowledge.source.worker.claim", "knowledge.source.worker.commit"

        def bound(turn: dict[str, Any]) -> tuple[Any, Any]:
            source_of = turn.get("source") or {}
            return source_of.get("profile_digest"), (source_of.get("qualify") or {}).get("revision")

        try:
            features = self.base_worker_features(poll, worker)
            if features is None:
                print("  skip  revision turn: N-1 serves no worker turn")
                return
            if "link_patterns" in features or "contract_declared" not in features:
                print("  skip  revision turn: N-1 lists link_patterns, or no contract_declared")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            asked = {**source, "qualify": True, "profile_digest": revision}
            self.call("N", "knowledge.source.sync_now", asked, admin)
            base = self.call("N-1", claim, poll, worker)
            self.check(
                bound(base) == (digest, None),
                f"N-1 binds a claim listing qualify_revision to the assigned spec ({bound(base)})",
            )
            ended = {**source, "seq": 1, "done": True, "listing": "complete"}
            self.call("N-1", commit, {**ended, "claim": base.get("claim", "")}, worker)
            self.call("N", "knowledge.source.sync_now", source, admin)
            turn = self.call("N", claim, poll, worker)
            self.check(
                bound(turn) == (revision, True),
                f"N binds the turn to the revision ({bound(turn)})",
            )
            report = {
                "spec_digest": revision,
                "stage": "live",
                "results": [{"word": "listing", "outcome": "proven"}],
                "ran_at": datetime.now(UTC).isoformat(),
            }
            last = {**source, "claim": turn.get("claim", ""), "seq": 1, "done": True}
            last |= {"listing": "partial", "qualification": report}
            declared = {"revision_contract": {"data_sets": [{"name": "pages"}]}}
            try:
                self.call("N-1", commit, last | declared, worker)
                refused = False
            except AssertionError as refusal:
                first = str(refusal).partition("\n")[0]
                refused = f"{commit}: 422 " in first and "UNKNOWN_ARGUMENT" in first
            self.check(
                refused,
                "N-1 refuses a last commit carrying revision_contract as a close match of contract",
            )
            inspected = self.call("N", "knowledge.source.inspect", source, admin)
            waiting = (inspected.get("contract") or {}).get("revision") or {}
            self.check(
                waiting.get("spec_digest") == revision and waiting.get("qualification") is None,
                f"N shows the revision with no report after N-1 refused its last commit "
                f"({waiting.get('qualification')})",
            )
            served = self.call("N-1", commit, last, worker)
            self.check(
                served.get("status") == "ok" and served.get("qualification") == "other_digest",
                "N-1 serves the revision turn's last commit without revision_contract as a "
                f"turn of the assigned spec ({served.get('qualification')})",
            )
            self.call("N", "knowledge.source.sync_now", asked, admin)
            again = self.call("N", claim, poll, worker)
            self.check(
                bound(again) == (revision, True),
                f"N binds the next turn to the revision again ({bound(again)})",
            )
            recorded = self.call(
                "N", commit, last | declared | {"claim": again.get("claim", "")}, worker
            )
            self.check(
                recorded.get("qualification") == "stored_revision",
                f"N records the revision's report ({recorded.get('qualification')})",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a revision turn's claim and last commit")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-revision"}, admin
                )

    def key_outputs_across(self) -> None:
        """N applies a profile whose extractor has a `mention` and a `key` output, then
        N-1's sync writes an item that says "error 62": N-1's derive writes the
        `mentions` link to `entity:error_code/62`, defers no document and leaves the
        item's record `current`, not `pending`, so a build before key outputs derives
        under such a profile and skips its keys. The write runs in N-1's tree in a
        process of its own (`sync_write`), as its sync worker writes; the source is
        retired after (skipped where N-1 runs no reference extractor)."""
        if not (self.builds["N-1"].tree / "server/knowledge/domain/extraction.py").exists():
            print("  skip  key outputs: N-1 runs no reference extractor")
            return
        from server.knowledge.domain.sources import KnowledgeSource
        from server.knowledge.store import sources as sources_store

        scope = {"org": self.org, "namespace": "mixed-keys"}
        rows = StoreRows(self.ch_port)
        source = KnowledgeSource(
            **scope,
            name="gate-keys",
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            created_by="sa:mixed-version",
        )
        uri = "https://tracker.example.com/acme/62"
        profile = {"extractors": [KEY_EXTRACTOR]}
        try:
            asyncio.run(sources_store.insert_source(source, ch=rows))
            self.call(
                "N",
                "knowledge.source.update",
                {**scope, "name": source.name, "profile": profile},
                mint(self.org, scope["namespace"]),
            )
            synced = self.sync_write("N-1", source, uri, "The deploy failed with error 62.")
        except (AssertionError, RuntimeError, ValueError) as e:
            print(f"  {e}")
            self.check(False, "N applies a profile with a key output and N-1 syncs under it")
            return
        finally:
            asyncio.run(
                sources_store.insert_source(dataclasses.replace(source, active=False), ch=rows)
            )
        where = {"org": self.org, "ns": scope["namespace"], "uri": uri}
        linked = sql(
            self.ch_port,
            "SELECT count() FROM loom.item_links FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND owner_uri = {uri:String} "
            "AND relation = 'mentions' AND to_address = {to:String} AND removed = 0",
            {**where, "to": "entity:error_code/62"},
        )
        state = sql(
            self.ch_port,
            "SELECT state FROM loom.item_derivations FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND source_uri = {uri:String}",
            where,
        )
        self.check(synced.get("wrote") is True, "N-1's sync writes the item")
        self.check(linked == "1", f"N-1's derive writes the mentions link to the entity ({linked})")
        self.check(
            synced.get("deferred") == 0,
            f"N-1's derive defers no document ({synced.get('deferred')})",
        )
        self.check(state == "current", f"N-1 leaves the item's record current ({state!r})")

    def sync_write(self, build: str, source: Any, uri: str, text: str) -> dict[str, Any]:
        """What `build`'s sync write of `uri` with `text` in `source` answered
        (SYNC_WRITE), run in that build's tree on its environment. RuntimeError, with
        what it printed last, when the process fails or outlasts two calls."""
        srv = self.builds[build]
        try:
            done = subprocess.run(
                [sys.executable, "-c", SYNC_WRITE, source.org, source.namespace, source.name]
                + [uri, text],
                cwd=srv.tree,
                env=srv.env(),
                capture_output=True,
                text=True,
                timeout=CALL_TIMEOUT_S * 2,
            )
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"{build}'s sync write did not end in {e.timeout:.0f} s") from e
        if done.returncode != 0:
            raise RuntimeError(f"{build}'s sync write failed:\n{done.stderr[-LOGGED_MAX:]}")
        return dict(json.loads(done.stdout.strip().rsplit("\n", 1)[-1]))

    def put_batch_across(self) -> None:
        """A worker turn N claimed lists `put_batch`, so the worker sends its uploads in
        batches. A base build that does not serve the op answers a batch 404, the answer
        on which the worker sends the rest of its turn by put, and stores the batch's
        document by put; N then stores the document's next revision in a batch. A base
        build whose claim answer lists `put_batch` serves it and is not checked, nor is
        one that serves no worker turn."""
        scope = {"org": self.org, "namespace": "mixed-batches"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-batcher"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version put batches").hexdigest()
        source = {**scope, "name": "gate-batches"}
        poll = {"org": self.org, "readers": ["pages"], "profile_digests": [digest]}
        claim = "knowledge.source.worker.claim"
        put_batch = "knowledge.source.worker.put_batch"

        def upload(revision: str, text: str) -> dict[str, Any]:
            return {
                "document_id": "page-1",
                "revision": revision,
                "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "title": "Tide table",
                "mime_type": "text/markdown",
                "payload": text,
            }

        try:
            features = self.base_worker_features(poll, worker)
            if features is None:
                print("  skip  put batches: N-1 serves no worker turn")
                return
            if "put_batch" in features:
                print("  skip  put batches: N-1 lists put_batch and serves it")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            turn = self.call("N", claim, poll, worker)
            self.check(
                "put_batch" in (turn.get("server_features") or []),
                "N's claim answer lists put_batch, so the worker sends its uploads in batches",
            )
            claimed = {**source, "claim": str(turn["claim"])}
            key = hashlib.sha256(claimed["claim"].encode()).hexdigest()[:32]
            first = upload("r1", "The tide table lists each slack water.")
            refused: AssertionError | None = None
            try:
                self.builds["N-1"].call(
                    worker,
                    put_batch,
                    {**claimed, "entries": [first]},
                    {"Idempotency-Key": key + ":1"},
                )
            except AssertionError as e:
                refused = e
            self.check(
                refused is not None and _no_such_op(refused, put_batch),
                "N-1 answers a put_batch 404, so the worker sends its turn's uploads by put",
            )
            put = self.call("N-1", "knowledge.source.worker.put", {**claimed, **first}, worker)
            self.check(
                put.get("status") == "stored",
                "N-1 stores the document of the batch it refused by put",
            )
            second = upload("r2", "The tide table lists each slack water, by day.")
            batch = self.builds["N"].call(
                worker, put_batch, {**claimed, "entries": [second]}, {"Idempotency-Key": key + ":2"}
            )
            held = self.call(
                "N",
                "knowledge.source.worker.stored",
                {**claimed, "document_ids": ["page-1"]},
                worker,
            ).get("items")
            self.check(
                [result.get("status") for result in batch.get("results") or []] == ["stored"]
                and [(item.get("revision"), item.get("searchable")) for item in held or []]
                == [("r2", True)],
                f"N stores the document's next revision in a batch ({batch}, {held})",
            )
            done = {**claimed, "seq": 1, "done": True}
            self.call("N", "knowledge.source.worker.commit", done, worker)
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a worker turn's uploads by put, N in batches")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-batches"}, admin
                )

    def api_version_hold_across(self) -> None:
        """A worker ends a turn whose upstream reports another API version
        `api_version_changed` only for a build whose claim answer lists
        `api_version_hold`. A base build that does not list it, and claimed the turn, is
        sent `mapping_changed` with no `observed_api_version`: it answers that last commit
        ok, and N then shows the source blocked as `mapping_changed` with no hold. A base
        build whose claim answer lists the word is not checked, nor is one that serves no
        worker turn."""
        scope = {"org": self.org, "namespace": "mixed-api-version"}
        admin = mint(self.org, scope["namespace"])
        subject = "sa:mixed-version-versioned"
        worker = mint(self.org, scope["namespace"], "writer", subject=subject)
        digest = hashlib.sha256(b"mixed-version api version").hexdigest()
        source = {**scope, "name": "gate-api-version"}
        poll = {"org": self.org, "readers": ["pages"], "profile_digests": [digest]}
        claim = "knowledge.source.worker.claim"
        try:
            features = self.base_worker_features(poll, worker)
            if features is None:
                print("  skip  api version hold: N-1 serves no worker turn")
                return
            if "api_version_hold" in features:
                print("  skip  api version hold: N-1 lists api_version_hold")
                return
            assign = {
                **source,
                "worker_subject": subject,
                "reader": "pages",
                "ref": "gate-1",
                "generation": 1,
                "profile_digest": digest,
                "selection": "selected",
                "items": [{"id": "page-1"}],
            }
            self.call("N", "knowledge.source.worker_assign", assign, admin)
            turn = self.call("N-1", claim, poll, worker)
            last = {**source, "claim": turn["claim"], "seq": 1, "done": True}
            ended = self.call(
                "N-1",
                "knowledge.source.worker.commit",
                {**last, "error": "mapping_changed"},
                worker,
            )
            self.check(
                ended.get("status") == "ok",
                "N-1 answers the last commit a worker sends it for another API version, "
                "mapping_changed",
            )
            listed = self.call("N", "knowledge.source.list", scope, admin).get("sources") or []
            sync = next(
                (s.get("sync") or {} for s in listed if s.get("name") == source["name"]), {}
            )
            shown = (sync.get("status"), sync.get("reason"), sync.get("api_version_held"))
            self.check(
                shown == ("blocked", "mapping_changed", None),
                f"N shows the source blocked as mapping_changed, with no hold ({shown})",
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build serves a turn that ends on another API version")
        finally:
            with contextlib.suppress(AssertionError):
                self.call(
                    "N", "knowledge.source.remove", {**source, "confirm": "gate-api-version"}, admin
                )

    def links_by_fact_maintained(self) -> None:
        """N-1 writes a row naming two entities, then makes it `high` naming one of
        them, which deletes the pair's row link with a lightweight `DELETE`. The link
        is in the `by_fact` projection N's migration added after the first write and
        in none of its parts after the second. The read names the link's row-key
        columns, which a build that inserts without them leaves empty and the
        projection still serves. Both run beside the response and fail open there, so
        the gate reads the projection and not the reply."""
        body = {**self.ident, "memory_key": "links/by-fact", "value": "Ana pilots in Porto"}
        for write, held, what in (
            ({"entities": ["Ana", "Porto"]}, 1, "insert of a row link enters"),
            ({"entities": ["Ana"], "sensitivity": "high"}, 0, "delete of a row link leaves"),
        ):
            try:
                self.call("N-1", "memory.set", {**body, **write})
            except AssertionError as e:
                print(f"  {e}")
                self.check(False, "N-1 answers memory.set")
            self.check(
                self.links_in_projection(("ana", "porto"), held),
                f"N-1's {what} the by_fact projection",
            )

    def links_in_projection(self, pair: tuple[str, str], want: int) -> bool:
        """Whether the `by_fact` projection of `loom.entity_edge_rows` comes to hold
        `want` links of `pair` in the gate's org within LINK_WAIT_S."""
        deadline = time.monotonic() + LINK_WAIT_S
        while True:
            held = sql(
                self.ch_port,
                "SELECT count() FROM mergeTreeProjection(loom, entity_edge_rows, by_fact) "
                "WHERE org = {org:String} AND (entity_a, entity_b) = ({a:String}, {b:String}) "
                # No key from a build that names its columns without the three, its
                # row's from one that writes it.
                "AND (agent, session_id, memory_key) IN "
                "(('', '', ''), ({agent:String}, {session:String}, {key:String}))",
                {
                    "org": self.org,
                    "a": pair[0],
                    "b": pair[1],
                    "agent": str(self.ident.get("agent") or ""),
                    "session": str(self.ident.get("session_id") or "-"),
                    "key": "links/by-fact",
                },
            )
            if held == str(want) or time.monotonic() > deadline:
                return held == str(want)
            time.sleep(0.5)

    def absence_precondition_across(self) -> None:
        for label in ("N", "N-1"):
            body = {
                **self.ident,
                "memory_key": f"conditional/{label}",
                "memory_type": "episodic",
                "value": {"first": True},
                "if_match_sha256": "absent",
                "clear_expiry": True,
            }
            srv = self.builds[label]
            reply = httpx.post(
                f"{srv.url}/v1/memory.set",
                json=body,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=CALL_TIMEOUT_S,
            )
            self.check(
                reply.status_code == 200 if label == "N" else reply.status_code in (200, 409),
                f"{label} accepts absence or refuses it without an unconditional write",
            )
            if reply.status_code == 409:
                self.check(
                    reply.json().get("detail", {}).get("code") == "PRECONDITION_FAILED",
                    f"{label} refuses unsupported absence as a precondition failure",
                )
                self.check(
                    not self.get("N", body["memory_key"])["found"],
                    f"{label} leaves the absent key untouched on refusal",
                )
                self.call("N", "memory.set", body)
            changed = httpx.post(
                f"{srv.url}/v1/memory.set",
                json={**body, "value": {"clobbered": True}},
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=CALL_TIMEOUT_S,
            )
            self.check(changed.status_code == 409, f"{label} refuses absence when a row exists")
            other = "N-1" if label == "N" else "N"
            row = self.get(other, body["memory_key"])
            self.check(
                row.get("value") == {"first": True},
                f"{other} reads the conditional creation unchanged",
            )
            self.call(
                other,
                "memory.set",
                {
                    **body,
                    "value": {"revised": True},
                    "if_match_sha256": row["content_sha256"],
                },
            )
            self.check(
                self.get(label, body["memory_key"]).get("value") == {"revised": True},
                f"{label} reads the other build's hash-conditional revision",
            )

    def analysis_across(self) -> None:
        if not (self.builds["N-1"].tree / "server/insights/domain/analysis.py").exists():
            print("  skip  insights.query: N-1 has no analysis plane")
            return
        # N first: it answers only once its own entities are written and probed.
        for label in ("N", "N-1"):
            self.check(self.answers_insights(label), f"{label} answers insights.query")
        self.ordinary_events_across()
        names = boundary.SettingNames("SQL_")  # the gate runs the default config
        version = sql(
            self.ch_port,
            "SELECT trim(BOTH '\\'' FROM value) FROM system.settings_profile_elements "
            "WHERE profile_name = {user:String} AND setting_name = {name:String}",
            {"user": boundary.ANALYST_USER, "name": names.version},
        )
        self.check(
            version == str(boundary.ENTITY_VERSION),
            f"the analyst entities are at N's version ({version})",
        )
        from server.insights.app.analysis import opened_secrets
        from server.settings import settings

        # The scope key from Loom's sealed row: from ClickHouse 26.12
        # system.row_policies prints a policy's key as [HIDDEN]. This process's
        # settings hold its own environment's sealing root, not the servers'.
        sealed = sql(self.ch_port, "SELECT sealed FROM loom.analysis_secrets FINAL WHERE id = 0")
        with mock.patch.object(settings, "sealing_secret", SEALING_SECRET):
            opened = opened_secrets(sealed)
        if opened is None:
            self.check(False, "loom.analysis_secrets opens under the servers' sealing root")
            return
        secrets = boundary.key_spellings(opened[0])
        # N's entities are written: a refused read from now on quotes N's policies.
        since = sql(self.ch_port, "SELECT now()")
        self.logs_hold_no_key(since, {"k": "[" + ", ".join(map(sql_string, secrets)) + "]"})

    def ordinary_events_across(self) -> None:
        """Actual requests from each build retain every ordinary catalog value."""
        table = next(t for t in boundary.TABLES if t.name == boundary.ORDINARY_EVENTS_VIEW)
        columns = ", ".join(f"toString({c.name})" for c in table.columns)
        stored = stored_event_columns(table)
        for writer in self.builds:
            agent = "event_" + uuid.uuid4().hex
            key = "events/" + writer
            self.call(
                writer,
                "memory.set",
                {
                    **self.ident,
                    "agent": agent,
                    "memory_key": key,
                    "value": {"writer": writer},
                },
            )
            where = (
                f"org = {sql_string(self.org)} AND namespace = 'mixed' "
                f"AND agent = {sql_string(agent)} AND operation = 'memory.set' "
                f"AND memory_key = {sql_string(key)}"
            )
            physical = f"SELECT {stored} FROM loom.agent_events WHERE {where}"
            statement = f"SELECT {columns} FROM loom.{table.name} WHERE {where}"
            deadline = time.monotonic() + SETTLE_S
            while True:
                raw = sql(self.ch_port, physical + " FORMAT JSONCompactEachRow")
                if raw or time.monotonic() > deadline:
                    break
                time.sleep(0.1)
            expected = [json.loads(line) for line in raw.splitlines()]
            self.check(len(expected) == 1, f"{writer} emits one real ordinary event")
            totals = (
                "toString(count()), toString(sum(input_tokens)), toString(sum(upstream_cost_usd))"
            )
            wanted = json.loads(
                sql(
                    self.ch_port,
                    f"SELECT {totals} FROM loom.agent_events WHERE {where} "
                    "FORMAT JSONCompactEachRow",
                )
            )
            aggregate = f"SELECT {totals} FROM loom.{table.name} WHERE {where}"
            for reader in self.builds:
                result = self.call(
                    reader,
                    "insights.query",
                    {
                        "org": self.org,
                        "namespace": "mixed",
                        "sql": statement,
                    },
                )
                self.check(
                    result["rows"] == expected,
                    f"{reader} reads all ordinary fields written by {writer}",
                )
                result = self.call(
                    reader,
                    "insights.query",
                    {
                        "org": self.org,
                        "namespace": "mixed",
                        "sql": aggregate,
                    },
                )
                self.check(
                    result["rows"] == [wanted],
                    f"{reader} aggregates {writer}'s ordinary event exactly",
                )
                result = self.call(
                    reader,
                    "insights.query",
                    {
                        "org": self.org,
                        "namespace": "mixed",
                        "sql": "SELECT toString(isNull(returned_items)), error_class "
                        f"FROM loom.{table.name} WHERE {where}",
                    },
                )
                # A write returns no items and a successful call has no error class.
                self.check(
                    result["rows"] == [["1", ""]],
                    f"{reader} answers no returned items and no error class "
                    f"for {writer}'s memory.set",
                )
        self.event_access_across()

    def event_access_across(self) -> None:
        marker = "event_private_" + uuid.uuid4().hex
        sql(
            self.ch_port,
            "INSERT INTO loom.agent_events_private "
            "(org, namespace, agent, request_id, mirror_marked, model, input_tokens) VALUES ("
            f"{sql_string(self.org)}, 'mixed', 'gate', {sql_string(marker)}, 1, 'private', 987)",
        )
        for label in self.builds:
            for table in boundary.EVENT_STORAGE_TABLES:
                response = httpx.post(
                    f"{self.builds[label].url}/v1/insights.query",
                    json={
                        "org": self.org,
                        "namespace": "mixed",
                        "sql": f"SELECT count() FROM loom.{table}",
                    },
                    headers={"Authorization": f"Bearer {self.token}"},
                    timeout=CALL_TIMEOUT_S,
                )
                self.check(response.status_code == 422, f"{label} cannot read physical {table}")
            ledger = self.call(
                label,
                "insights.query",
                {
                    "org": self.org,
                    "namespace": "mixed",
                    "sql": (
                        f"SELECT model, input_tokens FROM loom.{boundary.EVENTS_VIEW} "
                        f"WHERE request_id = {sql_string(marker)}"
                    ),
                },
            )
            self.check(ledger["rows"] == [["", 0]], f"{label} reads the masked event")

    def answers_insights(self, label: str) -> bool:
        """Whether `label` answers insights.query within SETTLE_S: a process
        answers once its own probe has passed."""
        body = {"org": self.org, "namespace": "mixed", "sql": "SELECT count() FROM loom.memory"}
        deadline = time.monotonic() + SETTLE_S
        while True:
            r = httpx.post(
                f"{self.builds[label].url}/v1/insights.query",
                json=body,
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=CALL_TIMEOUT_S,
            )
            if r.status_code == 200 or time.monotonic() > deadline:
                return r.status_code == 200
            time.sleep(2)

    def logs_hold_no_key(self, since: str, needles: dict[str, str]) -> None:
        """No statement text or error in query_log, and no server log error,
        holds a spelling of the key. Both logs are searched whole. query_log's
        search covers both builds' entity writes, whose text holds the key. The
        server log's search reads only Error lines, so it covers any error those
        writes raised. Each search first shows that a refused read of the probe
        reached its log, in the server log one since `since`."""
        sql(self.ch_port, "SYSTEM FLUSH LOGS query_log")
        refused = sql(
            self.ch_port,
            "SELECT count() FROM system.query_log WHERE user = {user:String} "
            "AND exception LIKE '%UNKNOWN_SETTING%'",
            {"user": boundary.ANALYST_USER},
        )
        self.check(refused != "0", f"the probe's refused reads are logged ({refused})")
        logged = sql(
            self.ch_port,
            "SELECT count() FROM system.query_log WHERE "
            "multiSearchAnyCaseInsensitive(query, {k:Array(String)}) "
            "OR multiSearchAnyCaseInsensitive(formatted_query, {k:Array(String)}) "
            "OR multiSearchAnyCaseInsensitive(log_comment, {k:Array(String)}) "
            "OR multiSearchAnyCaseInsensitive(exception, {k:Array(String)})",
            needles,
            boundary.LOG_TEXT_CUT,
        )
        self.check(logged == "0", "no logged statement or error holds the scope key")
        # The server log records each refused read's error, whatever log_queries says.
        deadline = time.monotonic() + SETTLE_S
        while True:
            sql(self.ch_port, "SYSTEM FLUSH LOGS text_log")
            quoted = sql(
                self.ch_port,
                "SELECT count() FROM system.text_log WHERE event_time >= {since:DateTime} "
                "AND level = 'Error' AND position(message, 'SQL_loom_') > 0 "
                "AND message LIKE '%UNKNOWN_SETTING%'",
                {"since": since},
            )
            if quoted != "0" or time.monotonic() > deadline:
                break
            time.sleep(2)
        self.check(quoted != "0", f"a probe's refused read reached the server log ({quoted})")
        errors = sql(
            self.ch_port,
            "SELECT count() FROM system.text_log "
            "WHERE level = 'Error' AND multiSearchAnyCaseInsensitive(message, {k:Array(String)})",
            needles,
            boundary.LOG_TEXT_CUT,
        )
        self.check(errors == "0", "no server log error holds the scope key")

    def run_completes_across(self, a: str, b: str) -> None:
        run_id = self.call(a, "run.begin", {**self.ident, "goal": f"begun on {a}"})["run_id"]
        done = {**self.ident, "run_id": run_id, "status": "completed"}
        self.call(b, "run.complete", done)
        run = self.call(a, "run.get", {**self.ident, "run_id": run_id})
        run = dict(run.get("run") or run)
        self.check(
            run.get("status") == "completed" and run.get("goal") == f"begun on {a}",
            f"a run begun on {a} and completed on {b} keeps its goal",
        )

    def verdict_survives(self, a: str, b: str) -> None:
        # Each direction has its own subject, so its pair is not judged against the other's.
        subject = "Logs" if a == "N" else "Backups"
        key = f"retention/{a}"
        for days in (30, 90):
            fact = {"memory_key": f"{key}/{days}", "value": f"{subject} are kept {days} days."}
            # The second is judged against the first's vector, then read at once: both wait.
            out = self.call(a, "memory.set", {**self.ident, **fact, "wait_for_verdict": True})
        verdict = self.get(a, f"{key}/90")
        self.check(verdict.get("status") == "conflicted", f"{a} judges the second fact conflicted")
        tags = {"org": self.org, "memory_id": out["memory_id"], "tags": ["touched"]}
        self.call(b, "memory.update_by_id", tags)
        after = self.get(a, f"{key}/90")
        self.check(
            after.get("status") == "conflicted"
            and after.get("conflict_with") == verdict.get("conflict_with"),
            f"{a}'s conflict verdict survives {b}'s version write",
        )

    def unknown_column_survives(self, ids: dict[str, str]) -> None:
        """A column only a newer schema has (added here as N+1's migration
        would) survives a version write by a build that does not know it."""
        sql(self.ch_port, "ALTER TABLE loom.memory ADD COLUMN gate_probe String DEFAULT ''")
        sql(
            self.ch_port,
            "INSERT INTO loom._migrations (filename, checksum, applied_by) "
            "VALUES ('998_gate_probe.sql', 'gate', 'mixed-version-gate')",
        )
        # What N+1's boot does before it writes the column: wait for every carrying
        # process to acknowledge it. The version writes below then come at once.
        self.await_carry_acks()
        for label in self.builds:
            where = f"org = '{self.org}' AND memory_key = 'facts/{label}'"
            sql(
                self.ch_port,
                "INSERT INTO loom.memory SELECT * REPLACE "
                "('kept' AS gate_probe, version + 1 AS version) "
                f"FROM loom.memory FINAL WHERE {where}",
            )
            tags = {"org": self.org, "memory_id": ids[label], "tags": ["v2"]}
            self.call(label, "memory.update_by_id", tags)
            probe = sql(self.ch_port, f"SELECT gate_probe FROM loom.memory FINAL WHERE {where}")
            self.check(probe == "kept", f"{label}'s version write keeps a column it does not know")
        # The drop adds no ledger row, so a build sees it only by loom.memory's metadata
        # time, which counts whole seconds: the drop lands in a later second than the add.
        time.sleep(1)
        sql(self.ch_port, "ALTER TABLE loom.memory DROP COLUMN gate_probe")
        # A build names the column in its next version write until it reads its lists again.
        self.await_carry_acks()

    def labels_survive_across(self, memory_id: str) -> None:
        """A memory and a document labelled as a later build labels them keep their
        label set and removal through a version write by each build in turn."""
        uri = "gate://labelled"
        self.call("N", "knowledge.add", {**self.ident, "source_uri": uri, "content": "Tide one."})
        rows = {
            "memory": ("loom.memory", "memory_key = {key:String}", {"key": "facts/N"}),
            "document": ("loom.documents", "source_uri = {uri:String}", {"uri": uri}),
        }
        scope = {"org": self.org, "ns": self.ident["namespace"]}
        where = "org = {org:String} AND namespace = {ns:String} AND "

        def stored(table: str, key: str, params: dict[str, str]) -> tuple[int, bool]:
            """The row's version, and whether it holds the label written below."""
            version, labelled = sql(
                self.ch_port,
                "SELECT version, label_set_id = 7 AND reach_removed = ['mixed#1:closed'] "
                f"FROM {table} FINAL WHERE {where}{key} FORMAT TSV",
                {**scope, **params},
            ).split("\t")
            return int(version), labelled == "1"

        written = {}
        for what, (table, key, params) in rows.items():
            sql(
                self.ch_port,
                f"INSERT INTO {table} SELECT * REPLACE "
                "(7 AS label_set_id, ['mixed#1:closed'] AS reach_removed, version + 1 AS version) "
                f"FROM {table} FINAL WHERE {where}{key}",
                {**scope, **params},
            )
            written[what] = stored(table, key, params)[0]
        for build in ("N-1", "N"):
            try:
                tags = {"org": self.org, "memory_id": memory_id, "tags": [f"by-{build}"]}
                self.call(build, "memory.update_by_id", tags)
                text = f"Tide two, as {build} stored it."
                self.call(
                    build, "knowledge.add", {**self.ident, "source_uri": uri, "content": text}
                )
            except AssertionError as e:
                print(f"  {e}")
            for what, (table, key, params) in rows.items():
                version, labelled = stored(table, key, params)
                self.check(
                    version > written[what] and labelled,
                    f"{build}'s version write of a labelled {what} keeps its label",
                )
                written[what] = version

    def await_carry_acks(self) -> None:
        """Every live `loom.carry_acks` row has loom.memory's current columns
        (the fingerprint of server/core/rmt_carry.py)."""
        names = sql(
            self.ch_port,
            "SELECT name FROM system.columns WHERE database = 'loom' AND table = 'memory' "
            "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS', 'EPHEMERAL')",
        ).split("\n")
        want = hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()[:16]
        deadline = time.monotonic() + CARRY_ACK_WAIT_S
        while True:
            acks = sql(
                self.ch_port,
                "SELECT JSONExtractString(fingerprints, 'loom.memory') FROM loom.carry_acks FINAL "
                "WHERE at > now64(3) - toIntervalSecond(30) "
                "AND JSONHas(fingerprints, 'loom.memory') FORMAT TSV",
            )
            behind = [a for a in acks.split("\n") if a and a != want]
            if not behind:
                return
            if time.monotonic() > deadline:
                raise RuntimeError(f"carrying processes never acknowledged the columns: {behind}")
            time.sleep(0.5)

    def cost_by_model_across(self) -> None:
        """A ledger row each build wrote reads in N's model breakdown, and a row that
        carries `cost_by_model` reads in both builds' breakdowns. The fake providers
        report no usage, so the test inserts a row with four models, one unpriced.
        N counts the op in `total_unpriced_ops`. Each build that declares `partial`
        reports the namespace's budget as partial. Older builds omit the field."""
        today = datetime.now(UTC).date()

        def by_model(reader: str, agent: str, operation: str) -> dict[str, Any]:
            body = {
                "org": self.org,
                "namespace": "mixed",
                "from_date": (today - timedelta(days=1)).isoformat(),
                "to_date": today.isoformat(),
                "group_by": ["model"],
                "agent": agent,
                # Each poll records its own cost.summary under the same agent.
                "operation": operation,
            }
            deadline = time.monotonic() + SETTLE_S
            while True:
                out = self.call(reader, "cost.summary", body)
                if out["rows"] or time.monotonic() > deadline:
                    return out
                time.sleep(0.5)

        for writer in self.builds:
            agent = "cost_" + uuid.uuid4().hex
            self.call(
                writer,
                "memory.set",
                {**self.ident, "agent": agent, "memory_key": "cost/" + writer, "value": "v"},
            )
            out = by_model("N", agent, "memory.set")
            booked = [(r["model"], r["ops"]) for r in out["rows"]]
            self.check(
                booked == [("", 1)] and out["total_ops"] == 1,
                f"N books the op {writer} served, which called no model, under '' ({booked})",
            )
        agent = "cost_" + uuid.uuid4().hex
        sql(
            self.ch_port,
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id, "
            "operation, request_id, latency_ms, success, kind, model, llm_calls, input_tokens, "
            "output_tokens, embedding_tokens, upstream_cost_usd, unpriced_calls, cost_by_model) "
            "VALUES (now64(3), {org:String}, 'mixed', {agent:String}, '-', '-', 'memory.ask', "
            "{request:String}, 10, true, 'request', 'model-large', 3, 1700, 160, 2000, 0.03, 1, "
            "[('model-large', 'llm', 1, 900, 0, 0, 80, 0.024, 0), "
            "('embed-small', 'embedding', 1, 2000, 0, 0, 0, 0.004, 0), "
            "('model-small', 'llm', 1, 400, 0, 0, 40, 0.002, 0), "
            "('model-unlisted', 'llm', 1, 400, 0, 0, 40, 0, 1)])",
            {"org": self.org, "agent": agent, "request": uuid.uuid4().hex},
        )
        out = by_model("N", agent, "memory.ask")
        costs = {r["model"]: round(r["cost_usd"], 6) for r in out["rows"]}
        unpriced = {r["model"] for r in out["rows"] if r.get("unpriced_ops")}
        self.check(
            costs
            == {
                "model-large": 0.024,
                "embed-small": 0.004,
                "model-small": 0.002,
                "model-unlisted": 0,
            }
            and out["total_ops"] == 1,
            f"N splits a row of four models into one row each, the op counted once ({costs})",
        )
        self.check(
            unpriced == {"model-unlisted"} and out.get("total_unpriced_ops") == 1,
            f"N counts the op once as unpriced, under the model with no price ({out['rows']})",
        )
        out = by_model("N-1", agent, "memory.ask")
        self.check(
            out["total_ops"] == 1 and round(out["total_cost_usd"], 6) == 0.03,
            f"N-1 reads the row of four models as one op of its whole cost ({out['rows']})",
        )
        status = {"org": self.org, "namespace": "mixed"}
        new_status = self.call("N", "cost.budget_status", status)
        self.check(
            new_status.get("partial") is True and (new_status.get("unpriced_ops") or 0) >= 1,
            f"N answers the namespace's budget as partial ({new_status})",
        )
        old_status = self.call("N-1", "cost.budget_status", status)
        # BudgetStatusOutput is the one model of the file that declares `partial`.
        status_model = self.builds["N-1"].tree / "server" / "insights" / "api" / "models_cost.py"
        if status_model.is_file() and "\n    partial: bool" in status_model.read_text():
            self.check(
                "over_cap" in old_status
                and old_status.get("partial") is True
                and (old_status.get("unpriced_ops") or 0) >= 1,
                f"N-1 answers the namespace's budget as partial ({old_status})",
            )
        else:
            self.check(
                "partial" not in old_status and "over_cap" in old_status,
                f"N-1 answers the budget without partial, read as absent ({old_status})",
            )

    def cost_turns_across(self) -> None:
        """A turn grouping is N's: N reads the op N-1 served as the undeclared group and
        lists the values it accepts; N-1 refuses the value and lists none, so the dashboard
        N serves offers none against it."""
        today = datetime.now(UTC).date()
        agent = "turns_" + uuid.uuid4().hex
        written = {**self.ident, "agent": agent, "memory_key": "turns/n1", "value": "v"}
        self.call("N-1", "memory.set", written)
        # The summaries' own rows carry the same agent and no turn: the operation filter
        # leaves them out of the undeclared group.
        body = {
            **self.ident,
            "agent": agent,
            "operation": "memory.set",
            "from_date": (today - timedelta(days=1)).isoformat(),
            "to_date": today.isoformat(),
        }
        old = self.call("N-1", "cost.summary", {**body, "group_by": ["operation"]})
        if "prompt_id" in old.get("group_by_values", []):
            print("  skip  a turn grouping on N-1: N-1 serves it")
        else:
            self.check(
                "group_by_values" not in old,
                f"N-1's summary lists no group_by values ({sorted(old)})",
            )
            refused = self.refusal("N-1", "cost.summary", {**body, "group_by": ["prompt_id"]})
            self.check(refused[0] == 422, f"N-1 refuses a turn grouping with a 422 ({refused})")
        deadline = time.monotonic() + SETTLE_S
        while True:
            out = self.call("N", "cost.summary", {**body, "group_by": ["prompt_id"]})
            if out["rows"] or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        groups = [(r["prompt_id"], r["calls"]) for r in out["rows"]]
        self.check(
            groups == [("", 1)] and "prompt_id" in out["group_by_values"],
            f"N reads the op N-1 served as the undeclared turn and lists the values ({groups})",
        )

    def cost_measures_across(self) -> None:
        """`cost.summary` with the storage measure, and grouped by `bot`. N answers both. A
        base build that does not know them serves the summary without the measure, names
        `measures` in `ignored_args`, which the Python SDK raises as `NotAppliedError`, and
        refuses the `group_by` value its list lacks with a 422. A base build that knows
        them answers as N does."""
        models = self.builds["N-1"].tree / "server" / "insights" / "api" / "models_cost.py"
        base_knows = "measures" in models.read_text()
        today = datetime.now(UTC).date().isoformat()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        window = {**scope, "from_date": today, "to_date": today}
        measured = {**window, "group_by": ["namespace"], "measures": ["storage"]}
        for label in self.builds:
            out = self.call(label, "cost.summary", measured)
            ignored = "measures" in (out.get("ignored_args") or [])
            sized = out.get("total_storage_bytes") is not None
            if label == "N" or base_knows:
                self.check(sized and not ignored, f"{label} answers cost.summary's storage measure")
            else:
                self.check(
                    ignored and not sized,
                    "N-1 serves cost.summary without the measure and names it in ignored_args",
                )
        if not base_knows:
            self.check(
                asyncio.run(self.measures_not_applied()),
                "the Python SDK raises NotAppliedError for the measure N-1 did not apply",
            )
        by_bot = {**window, "group_by": ["bot"]}
        for label in self.builds:
            want = 200 if label == "N" or base_knows else 422
            got = self.refusal(label, "cost.summary", by_bot)[0]
            self.check(got == want, f"{label} answers cost.summary grouped by bot with {got}")

    async def measures_not_applied(self) -> bool:
        """Whether the Python SDK raises `NotAppliedError` for `measures` sent to N-1."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent, NotAppliedError

        today = datetime.now(UTC).date()
        base = self.builds["N-1"].url
        async with Agent(**self.ident, base_url=base, api_key=self.token) as agent:
            try:
                await agent.cost.summary(from_date=today, to_date=today, measures=["storage"])
            except NotAppliedError:
                return True
        return False

    def literal_filters_across(self) -> None:
        """`search.query` with the literal filters, and with `phrase`, which `contains`
        replaced. N applies the filters and skips the sections that cannot as
        `filtered_out`, and names `phrase` in `ignored_args`, offering `contains`. A base
        build that does not know the filters serves every section without them and names
        them in `ignored_args`, which the Python SDK raises as `NotAppliedError`, and still
        reads `phrase` where its model declares it; one that declares neither names
        `phrase` in `ignored_args` too. A base build that knows them answers as N does."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_loom_search.py"
        declared = models.read_text()
        base_knows = "contains:" in declared
        filters = {"contains": "x-ab-12", "match": "all", "uri_prefix": ["gate://"]}
        search = {**self.ident, "query": "x-ab-12 rollout notes", "namespace_scope": "this"}
        for label in self.builds:
            out = self.call(label, "search.query", {**search, **filters})
            ignored = set(out.get("ignored_args") or []) & set(filters)
            skipped = {
                leg["leg"]
                for leg in (out.get("coverage") or {}).get("legs") or []
                if (leg.get("state"), leg.get("reason")) == ("skipped", "filtered_out")
            }
            if label == "N" or base_knows:
                self.check(
                    not ignored and "memory" in skipped,
                    f"{label} applies search.query's literal filters and skips memory",
                )
            else:
                self.check(
                    ignored == set(filters) and not skipped,
                    "N-1 serves search.query without the literal filters and names them in "
                    "ignored_args",
                )
        if not base_knows:
            body = {"query": "x-ab-12 rollout notes", "contains": "x-ab-12"}
            self.check(
                asyncio.run(self.not_applied("contains", lambda a: a.client.search.query(body))),
                "the Python SDK raises NotAppliedError for the literal filter N-1 did not apply",
            )
        for label in self.builds:
            out = self.call(label, "search.query", {**search, "phrase": "x-ab-12"})
            named = "phrase" in (out.get("ignored_args") or [])
            if label == "N" or base_knows:
                offered = (out.get("did_you_mean") or {}).get("phrase") == "contains"
                self.check(
                    named and offered, f"{label} names phrase in ignored_args, offering contains"
                )
            elif "phrase:" in declared:
                self.check(not named, "N-1 reads phrase")
            else:
                self.check(named, "N-1 names phrase, which it has no field for, in ignored_args")

    async def not_applied(self, field: str, send: Callable[[Any], Awaitable[object]]) -> bool:
        """Whether the Python SDK raises `NotAppliedError` naming `field` for the request
        `send` makes through an agent of N-1."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent, NotAppliedError

        base = self.builds["N-1"].url
        async with Agent(**self.ident, base_url=base, api_key=self.token) as agent:
            try:
                await send(agent)
            except NotAppliedError as e:
                return field in e.fields
        return False

    def search_filters_across(self) -> None:
        """`search.query` filtered by source and with an empty `query`, and a
        `knowledge.search` by date in `hybrid` mode, over three dated documents N wrote.
        N refuses a source the caller cannot read (`unknown_source`), lists newest first
        under a filter with no query word, and serves the hybrid search lexical, naming the
        mode in `applied`. A base build without these fields names `sources` in
        `ignored_args`, which the Python SDK raises as `NotAppliedError`, and refuses the
        empty `query` and the hybrid search by date. A base build that knows them answers
        as N does. Then the pages of a search by date (`listing_pages_across`)."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_loom_search.py"
        base_knows = "\n    sources:" in models.read_text()
        prefix = "gate://filters/"
        scope = {**self.ident, "namespace_scope": "this"}
        try:
            for day in (10, 11, 12):
                document = {
                    "source_uri": f"{prefix}{day}",
                    "content": f"The ferrule gauge reads true on March {day}.",
                    "source_modified_at": f"2024-03-{day}T09:00:00Z",
                }
                self.call("N", "knowledge.add", {**self.ident, **document})
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N answers knowledge.add")
            return
        wordless = {**scope, "query": "", "uri_prefix": [prefix], "sections": ["knowledge"]}
        newest = [f"{prefix}{day}" for day in (12, 11, 10)]
        deadline = time.monotonic() + LINK_WAIT_S
        served: list[Any] = []
        while served != newest and time.monotonic() < deadline:
            out = self.call("N", "search.query", wordless)
            served = [hit.get("source_uri") for hit in _hits_at(out, "knowledge.results")]
            if served != newest:
                time.sleep(0.5)  # a document is searchable once its insert lands
        self.check(served == newest, "N lists a search.query with an empty query newest first")
        sourced = {**scope, "query": "ferrule", "sections": ["knowledge"], "sources": ["absent"]}
        hybrid = {**scope, "query": "ferrule", "order": "recent", "search_mode": "hybrid"}
        absent = {"query": "ferrule", "sources": ["absent"]}  # sent through the Python SDK
        for label in self.builds:
            if label == "N" or base_knows:
                detail = self.refused(label, "search.query", sourced) or {}
                self.check(
                    detail.get("reason") == "unknown_source",
                    f"{label} refuses a source the caller cannot read as unknown_source",
                )
                out = self.call(label, "knowledge.search", hybrid)
                modes = [a for a in out.get("applied") or [] if a.get("field") == "search_mode"]
                self.check(
                    [a.get("served") for a in modes] == ["lexical"],
                    f"{label} serves a hybrid search by date lexical and names it in applied",
                )
                continue
            ignored = self.call(label, "search.query", sourced).get("ignored_args") or []
            self.check("sources" in ignored, "N-1 names sources in ignored_args")
            self.check(
                asyncio.run(self.not_applied("sources", lambda a: a.client.search.query(absent))),
                "the Python SDK raises NotAppliedError for the sources N-1 did not apply",
            )
            self.check(
                _on_query(self.refused(label, "search.query", wordless)),
                "N-1 refuses an empty query on the field",
            )
            detail = self.refused(label, "knowledge.search", hybrid) or {}
            self.check(
                detail.get("code") == "ORDER_RECENT_NEEDS_LEXICAL",
                "N-1 refuses a hybrid search by date",
            )
        self.listing_pages_across(wordless, base_knows)

    def listing_pages_across(self, wordless: dict[str, Any], base_knows: bool) -> None:
        """The page N's `search.query` names in `knowledge.cut.next` for a search by date
        with a word and for the listing `wordless`, each at one document a page. A base
        build without date order answers the first `page_expired` with no hits, and
        refuses the second on `query`, which its page call sends empty as the first call
        did; a base build that knows date order serves both."""
        worded = {**wordless, "query": "ferrule", "order": "recent", "uri_prefix": []}
        for body, kind in ((worded, "search by date"), (wordless, "listing with no word")):
            arguments = self.next_listing_page({**body, "top_k": 1}, kind)
            if arguments is None:
                continue
            if base_knows:
                page = self.call("N-1", "search.query", arguments)
                self.check(
                    bool(_hits_at(page, "knowledge.results")),
                    f"N-1 serves N's next page of a {kind}",
                )
            elif kind == "search by date":
                page = self.call("N-1", "search.query", arguments)
                self.check(
                    page.get("abstain_code") == "page_expired"
                    and not _hits_at(page, "knowledge.results"),
                    "N-1 answers N's page of a search by date page_expired with no hits",
                )
            else:
                self.check(
                    _on_query(self.refused("N-1", "search.query", arguments)),
                    "N-1 refuses N's page of a listing with no word on query",
                )

    def next_listing_page(self, body: dict[str, Any], kind: str) -> dict[str, Any] | None:
        """The arguments of the page N's `search.query` `body` names in `knowledge.cut.next`,
        once N serves it; None, the check failed, when N names no page or never serves it.
        `kind` names the search in the checks."""
        out = self.call("N", "search.query", body)
        cut = (out.get("knowledge") or {}).get("cut") or {}
        arguments = (cut.get("next") or {}).get("arguments") or {}
        self.check(bool(arguments.get("page")), f"N names the next page of a {kind}")
        if not arguments.get("page"):
            return None
        deadline = time.monotonic() + LINK_WAIT_S
        while True:
            page = self.call("N", "search.query", arguments)
            served = bool(_hits_at(page, "knowledge.results"))
            if served or time.monotonic() > deadline:
                break
            time.sleep(0.5)  # the list is parked by an unwaited insert
        self.check(served, f"N serves the next page of a {kind}")
        return arguments if served else None

    def refused(self, build: str, op: str, body: dict[str, Any]) -> dict[str, Any] | None:
        """The detail of `build`'s 422 to `op` `body`; None for any other answer."""
        status, detail = self.answer(build, op, body)
        return detail if status == 422 else None

    def named_namespaces_across(self) -> None:
        """`search.query` over a named set of namespaces, one the caller reads and one
        that does not exist, with the document filters. N reads the set, counts the other
        name in `namespaces_unread_count` and names none of the fields in `ignored_args`.
        A base build that does not know them searches its default scope without the
        filters, answers no count and names them in `ignored_args`, which the Python SDK
        raises as `NotAppliedError`. A base build that knows them answers as N does."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_loom_search.py"
        base_knows = " namespaces: " in models.read_text()
        fields = {
            "namespaces": [self.ident["namespace"], f"no-such-{uuid.uuid4().hex[:8]}"],
            "session_ids": ["gate-session"],
            "source_classes": ["asserted"],
            "formats": ["markdown"],
            "block_types": ["paragraph"],
        }
        search = {**self.ident, "query": "rollout notes"}
        for label in self.builds:
            out = self.call(label, "search.query", {**search, **fields})
            ignored = set(out.get("ignored_args") or []) & set(fields)
            unread = out.get("namespaces_unread_count")
            if label == "N" or base_knows:
                self.check(
                    not ignored and unread == 1,
                    f"{label} reads search.query's named set and counts the name it cannot read",
                )
            else:
                self.check(
                    ignored == set(fields) and unread is None,
                    "N-1 serves search.query without the named set and the document filters "
                    "and names them in ignored_args",
                )
        if not base_knows:
            named = {"query": "rollout notes", "namespaces": [self.ident["namespace"]]}
            self.check(
                asyncio.run(self.not_applied("namespaces", lambda a: a.client.search.query(named))),
                "the Python SDK raises NotAppliedError for the named set N-1 did not apply",
            )

    def recheck_across(self) -> None:
        """`search.query` and `knowledge.search` with `recheck_permissions`, over HTTP and
        MCP's `loom_op`. N applies the field. A base build that does not know it serves
        every hit as last synced and names it in `ignored_args`, which the Python SDK
        raises as `NotAppliedError`, so no answer reads as a recheck that did not run. A
        base build that knows the field answers as N does."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_loom_search.py"
        base_knows = "recheck_permissions" in models.read_text()
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        searches = {
            "search.query": {**self.ident, "query": "rollout notes", "namespace_scope": "this"},
            "knowledge.search": {**scope, "query": "rollout notes"},
        }
        for label, build in self.builds.items():
            for op, search in searches.items():
                body = {**search, "recheck_permissions": 3}
                call = {"name": "loom_op", "arguments": {"op": op, "arguments": body}}
                tool = build.mcp(self.token, "tools/call", call)
                self.check(tool.get("isError") is not True, f"{label} serves {op} via loom_op")
                answers = {
                    "HTTP": self.call(label, op, body),
                    "loom_op": dict(tool.get("structuredContent") or {}),
                }
                for via, out in answers.items():
                    named = "recheck_permissions" in (out.get("ignored_args") or [])
                    if label == "N" or base_knows:
                        self.check(not named, f"{label} applies recheck_permissions ({op}, {via})")
                    else:
                        self.check(
                            named, f"N-1 names recheck_permissions in ignored_args ({op}, {via})"
                        )
        if not base_knows:
            body = {"query": "rollout notes", "recheck_permissions": 3}
            sends = (
                lambda a: a.client.search.query(body),
                lambda a: a.knowledge.search("rollout notes", recheck_permissions=3),
            )
            self.check(
                all(asyncio.run(self.not_applied("recheck_permissions", send)) for send in sends),
                "the Python SDK raises NotAppliedError for the recheck N-1 did not apply",
            )

    def write_labels_across(self) -> None:
        """`memory.set` with `labels: []`, content from outside Loom, on each build. N
        computes the write's label and answers `label_checked: true`. A base build that
        does not label writes stores the write, names `labels` in `ignored_args`, and the
        Python SDK raises `NotAppliedError` saying the write was stored. A base build that
        labels writes answers as N does."""
        models = self.builds["N-1"].tree / "server" / "memory" / "api" / "models_labels.py"
        base_knows = models.exists()
        # Unrelated facts: a value close to another key's would be merged into it.
        facts = {"N-1": "The loading dock opens at six.", "N": "Parcels wait at reception."}
        for label in self.builds:
            key = f"labelled/{label.lower()}"
            body = {**self.ident, "memory_key": key, "value": facts[label], "labels": []}
            out = self.call(label, "memory.set", body)
            ignored = "labels" in (out.get("ignored_args") or [])
            if label == "N" or base_knows:
                self.check(
                    out.get("label_checked") is True and not ignored,
                    f"{label} computes the label of a memory.set that declares labels",
                )
            else:
                self.check(
                    ignored
                    and "label_checked" not in out
                    and self.get("N", key).get("value") == facts[label],
                    "N-1 stores a memory.set without its labels and names them in ignored_args",
                )
        if not base_knows:
            self.check(
                asyncio.run(self.labels_not_applied()),
                "the Python SDK raises NotAppliedError, stored, for the labels N-1 did not apply",
            )

    async def labels_not_applied(self) -> bool:
        """Whether the Python SDK raises `NotAppliedError` with `stored` true for `labels`
        sent to N-1."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import Agent, NotAppliedError

        base = self.builds["N-1"].url
        async with Agent(**self.ident, base_url=base, api_key=self.token) as agent:
            try:
                await agent.memory.set("labelled/sdk", "Visitors sign in at the gate.", labels=[])
            except NotAppliedError as e:
                return e.stored and "labels" in e.fields
        return False

    def facets_across(self) -> None:
        """`knowledge.search` with the facet fields. N reads the fields the sources in
        scope declare, so it refuses one none declares with a 422 `unknown_facet` before
        any search read. A base build that does not know the fields serves the search
        without them, answers no `facet_counts` and names the three in `ignored_args`,
        which the Python SDK raises as `NotAppliedError`. A base build that knows them
        answers as N does."""
        models = self.builds["N-1"].tree / "server" / "knowledge" / "api" / "models_knowledge.py"
        base_knows = "facet_counts:" in models.read_text()
        fields = {"facets": {"component": "A"}, "facet_counts": ["component"], "facet_values": 5}
        search = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "query": "mixed-version facets",
            "namespace_scope": "this",
            **fields,
        }
        for label in self.builds:
            if label == "N" or base_knows:
                status, detail = self.answer(label, "knowledge.search", search)
                self.check(
                    (status, detail.get("reason")) == (422, "unknown_facet"),
                    f"{label} refuses a facet no source declares with unknown_facet",
                )
                continue
            out = self.call(label, "knowledge.search", search)
            ignored = set(out.get("ignored_args") or []) & set(fields)
            self.check(
                ignored == set(fields) and "facet_counts" not in out,
                "N-1 serves knowledge.search without the facet fields and names them in "
                "ignored_args",
            )
        if not base_knows:
            counted = {"query": "mixed-version facets", "facet_counts": ["component"]}
            self.check(
                asyncio.run(
                    self.not_applied("facet_counts", lambda a: a.client.knowledge.search(counted))
                ),
                "the Python SDK raises NotAppliedError for the facet counts N-1 did not apply",
            )

    def source_tier_across(self) -> None:
        """A document source's environment tier on a mixed fleet (rule 855 of
        `docs/architecture/rolling-upgrades.md`): N-1 holds no source, and its rewrite of
        a source row drops the tier, so N stores none while N-1 serves. N-1 does not know
        `tier` or `tier_override_reason`, and names both in `ignored_args` on a card write
        it stores, which leaves the source with no tier. N answers an update that sets one
        with a 503 `OVERLOADED` `rollout_incomplete` and a 30-second retry, the source
        still with no tier, and once N-1 has stopped stores it and answers it from
        inspect. The source is retired after the check. A base build that carries the
        migration is no such replica."""
        from server.knowledge.domain.sources import KnowledgeSource, retired
        from server.knowledge.store import sources as sources_store

        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_knowledge_source_tier.sql")):
            print("  skip  a source tier: N-1 stores one")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        source = KnowledgeSource(
            **scope,
            name="gate-tiered",
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            items=[{"type": "folder", "id": "gate-folder"}],
            credential_enc="not-a-sealed-value",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        rows = StoreRows(self.ch_port)
        asyncio.run(sources_store.insert_source(source, ch=rows))
        named = {**scope, "name": source.name}
        tiered = {**named, "tier": "production"}
        try:
            card = {
                **tiered,
                "tier_override_reason": "a mixed-version gate check",
                "description": "The team's ferry notes.",
            }
            wrote = self.call("N-1", "knowledge.source.update", card)
            self.check(
                {"tier", "tier_override_reason"} <= set(wrote.get("ignored_args") or []),
                "N-1 names a source's tier and override reason it does not know in ignored_args",
            )
            status, detail = self.answer("N", "knowledge.source.update", tiered)
            refused = (status, detail.get("code"), detail.get("retry_after_s"))
            self.check(
                (*refused, detail.get("reason")) == (503, "OVERLOADED", 30, "rollout_incomplete"),
                f"N stores no source tier while N-1 serves {refused}",
            )
            shown = self.call("N", "knowledge.source.inspect", named)
            self.check("tier" not in shown, "N holds no tier for the source while N-1 serves")
            base = self.builds["N-1"]
            base.stop()
            try:
                deadline = time.monotonic() + REOPEN_WAIT_S
                while (
                    self.answer("N", "knowledge.source.update", tiered)[0] == 503
                    and time.monotonic() < deadline
                ):
                    time.sleep(2)
                shown = self.call("N", "knowledge.source.inspect", named)
                self.check(
                    shown.get("tier") == "production",
                    "N stores a source's tier once N-1 has stopped",
                )
            finally:
                base.start()
        finally:
            asyncio.run(sources_store.insert_source(retired(source, False), ch=rows))

    def live_tier_across(self) -> None:
        """A live source's environment tier on a mixed fleet (rule 864 of
        `docs/architecture/rolling-upgrades.md`): N-1 holds no live source, and its rewrite
        of a live source row drops the tier, so N stores none while N-1 serves. N answers
        an add that names one with a 503 `OVERLOADED` `rollout_incomplete` and a 30-second
        retry before its checklist runs, while the same add without the tier reaches the
        checklist, which refuses a host that does not resolve: the wait is the tier's.
        N-1 serves `tier` and `tier_override_reason` as fields it does not know: its add
        that sends them reaches the checklist as the add without them does (it names
        them in `ignored_args` on a stored add, which needs a target the gate does not
        run). Once N-1 has stopped, N's tiered add reaches the checklist too. Nothing is
        stored. A base build that carries the migration, or has no live sources, is no
        such replica."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_live_source_tier.sql")):
            print("  skip  a live source tier: N-1 stores one")
            return
        if not any(migrations.glob("*_live_sources.sql")):
            print("  skip  a live source tier: N-1 has no live sources")
            return
        source = {
            "org": self.org,
            "namespace": self.ident["namespace"],
            "name": "gate-tiered",
            "host": "gate.invalid",
            "login": "gate_reader",
            "credential": "gate-not-a-secret",
            "objects": ["logs.events"],
        }
        tiered = {**source, "tier": "production"}
        sent = {**tiered, "tier_override_reason": "a mixed-version gate check"}
        old = [self.answer("N-1", "live.source.add", body) for body in (sent, source)]
        shapes = [(status, detail.get("code"), detail.get("reason")) for status, detail in old]
        self.check(
            shapes[0] == shapes[1] and shapes[0][0] not in (200, 503),
            f"N-1 checks a live source that sends a tier as one that sends none {shapes}",
        )
        status, detail = self.answer("N", "live.source.add", tiered)
        refused = (status, detail.get("code"), detail.get("retry_after_s"), detail.get("reason"))
        self.check(
            refused == (503, "OVERLOADED", 30, "rollout_incomplete"),
            f"N stores no live source tier while N-1 serves {refused}",
        )
        status, _ = self.answer("N", "live.source.add", source)
        self.check(
            status != 503, f"N checks a live source with no tier while N-1 serves ({status})"
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            while (status := self.answer("N", "live.source.add", tiered)[0]) == 503:
                if time.monotonic() > deadline:
                    break
                time.sleep(2)
            self.check(
                status != 503, f"N checks a tiered live source once N-1 has stopped ({status})"
            )
            listed = self.call(
                "N", "live.source.list", {"org": self.org, "namespace": source["namespace"]}
            )
            names = [row.get("name") for row in listed.get("sources") or []]
            self.check(source["name"] not in names, "N stores no live source its checklist refused")
        finally:
            base.start()

    def unfurl_option_across(self) -> None:
        """A document source's unfurl option on a mixed fleet: N-1 does not know it, and
        names it in `ignored_args` on a card write it stores; its controls write drops the
        column, so N stores no option while N-1 serves. N answers an update that sets one
        with a 503 `OVERLOADED` `rollout_incomplete` and a 30-second retry, its inspect
        answering no option, and once N-1 has stopped stores it and answers its hosts. The
        source is retired after the check. A base build that carries the migration is no
        such replica."""
        from server.knowledge.domain.sources import KnowledgeSource, retired
        from server.knowledge.store import sources as sources_store

        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_unfurl.sql")):
            print("  skip  a source's unfurl option: N-1 stores one")
            return
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        source = KnowledgeSource(
            **scope,
            name="gate-unfurled",
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            items=[{"type": "folder", "id": "gate-folder"}],
            credential_enc="not-a-sealed-value",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
        rows = StoreRows(self.ch_port)
        asyncio.run(sources_store.insert_source(source, ch=rows))
        named = {**scope, "name": source.name}
        option = {**named, "unfurl": {"hosts": ["docs.example.com"]}}
        try:
            card = {**option, "description": "The team's ferry notes."}
            wrote = self.call("N-1", "knowledge.source.update", card)
            self.check(
                "unfurl" in (wrote.get("ignored_args") or []),
                "N-1 names a source's unfurl option it does not know in ignored_args",
            )
            status, detail = self.answer("N", "knowledge.source.update", option)
            refused = (status, detail.get("code"), detail.get("retry_after_s"))
            self.check(
                (*refused, detail.get("reason")) == (503, "OVERLOADED", 30, "rollout_incomplete"),
                f"N stores no unfurl option while N-1 serves {refused}",
            )
            shown = self.call("N", "knowledge.source.inspect", named)
            self.check("unfurl" not in shown, "N holds no unfurl option while N-1 serves")
            base = self.builds["N-1"]
            base.stop()
            try:
                deadline = time.monotonic() + REOPEN_WAIT_S
                while (
                    self.answer("N", "knowledge.source.update", option)[0] == 503
                    and time.monotonic() < deadline
                ):
                    time.sleep(2)
                shown = self.call("N", "knowledge.source.inspect", named)
                self.check(
                    (shown.get("unfurl") or {}).get("hosts") == ["docs.example.com"],
                    "N stores a source's unfurl option once N-1 has stopped",
                )
            finally:
                base.start()
        finally:
            asyncio.run(sources_store.insert_source(retired(source, False), ch=rows))

    def unfurl_sections_across(self) -> None:
        """A document N stored with a quoted page, on a mixed fleet: N-1, which does not
        know `unfurl_json`, keeps it through a metadata edit (`rmt_carry`), and its text
        write carries the value over other text, which N's read ignores and whose item
        hash is no longer the row's. The gate's server reaches no page host, so the
        sections are written over the row N stored, bound to it as N's write binds them. A
        base build that carries the migration is no such replica."""
        from server.core.hashing import sha256_text
        from server.knowledge.domain import unfurl

        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_unfurl.sql")):
            print("  skip  a document's quoted pages: N-1 stores them")
            return
        page = "https://docs.example.com/ferry"
        item = f"The ferry notes link {page}."
        content, sections = unfurl.append(
            item,
            [(page, datetime.now(UTC).replace(microsecond=0), "The ferry leaves at noon.")],
            item_sha256=sha256_text(item),
            skipped={},
        )
        scope = {"org": self.org, "namespace": self.ident["namespace"]}
        doc = {**scope, "source_uri": "gate://unfurled"}
        where = "org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        params = {"org": self.org, "ns": scope["namespace"], "uri": doc["source_uri"]}

        def row() -> dict[str, Any]:
            """The document's newest row: its version, `unfurl_json` and `content_sha256`."""
            got = json.loads(
                sql(
                    self.ch_port,
                    "SELECT version, unfurl_json, content_sha256 FROM loom.documents FINAL "
                    f"WHERE {where} ORDER BY version DESC LIMIT 1 FORMAT JSONEachRow",
                    params,
                )
            )
            return {**got, "version": int(got["version"])}  # a 64-bit integer comes quoted

        def quoted() -> list[str]:
            """The pages N's read of the document names in `unfurled`."""
            got = self.call("N", "knowledge.get", doc).get("unfurled") or {}
            return [s.get("url") for s in got.get("sections") or []]

        try:
            self.call("N", "knowledge.add", {**doc, "content": content})
            raw = sections.json(row_sha256=row()["content_sha256"])
            sql(
                self.ch_port,
                "INSERT INTO loom.documents SELECT * REPLACE "
                "({raw:String} AS unfurl_json, version + 1 AS version) "
                f"FROM loom.documents FINAL WHERE {where}",
                {**params, "raw": raw},
            )
            self.check(quoted() == [page], "N reads the quoted page a document stores")
            before = row()["version"]
            self.call("N-1", "knowledge.update_metadata", {**doc, "tags": ["ferry"]})
            edited = row()
            self.check(
                edited["version"] > before and edited["unfurl_json"] == raw,
                "N-1's metadata edit of a document keeps its quoted pages",
            )
            self.check(quoted() == [page], "N reads the quoted page after N-1's metadata edit")
            self.call("N-1", "knowledge.add", {**doc, "content": "The ferry notes moved."})
            written = row()
            self.check(
                written["unfurl_json"] == raw
                and unfurl.Sections.item_for(raw, written["content_sha256"]) is None,
                "N-1's text write carries the quoted pages over text they are not bound to",
            )
            self.check(quoted() == [], "N reads no quoted page over N-1's other text")
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N and N-1 answer the writes of a document with a quoted page")

    def pinned_fields_across(self) -> None:
        """`search.query` through N's Python SDK to N-1 with a field of N's stable-op
        vectors: the first field N-1's vectors lack (every field where N-1 has none) that
        N-1 names in `ignored_args` makes the SDK raise `NotAppliedError` naming it, as for
        any op with a contract. Skipped where N-1 names none."""
        vectors = "sdk/testdata/stable_op_vectors.json"

        def requests(path: Path) -> dict[str, dict[str, Any]]:
            if not path.is_file():
                return {}
            ops = json.loads(path.read_text(encoding="utf-8"))["ops"]
            return {
                r["field"]: r["body"]
                for v in ops
                if v["op"] == "search.query"
                for r in v["requests"]
            }

        known = requests(self.builds["N-1"].tree / vectors)
        for field, body in requests(ROOT / vectors).items():
            if field in known:
                continue
            r = httpx.post(
                f"{self.builds['N-1'].url}/v1/search.query",
                json={**self.ident, **body},
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=CALL_TIMEOUT_S,
            )
            if r.status_code != 200 or field not in (r.json().get("ignored_args") or []):
                continue
            self.check(
                asyncio.run(self.not_applied(field, lambda a, b=body: a.client.search.query(b))),
                f"the Python SDK raises NotAppliedError for the search.query {field} N-1 did "
                "not apply",
            )
            return

    def agent_turn_prompts_across(self) -> None:
        """A client turn's prompt id is N's: N-1 records a turn that names one without the
        id, so N reads it under the undeclared prompt; N-1 refuses the grouping with a 422.
        A base build that groups by it keeps the id, and N reads it."""
        today = datetime.now(UTC).date()
        agent = "prompts_" + uuid.uuid4().hex
        turn = {"message_id": "m-1", "model": "claude-opus-5-5", "output_tokens": 4}
        posted = self.call(
            "N-1",
            "cost.record_turns",
            {
                **self.ident,
                "agent": agent,
                "session_id": "s-prompts",
                "turns": [{**turn, "prompt_id": "p-gate", "reasoning_tokens": 2}],
            },
        )
        self.check(posted["recorded"] == 1, f"N-1 records a turn naming its prompt ({posted})")
        body = {
            **self.ident,
            "agent": agent,
            "from_date": (today - timedelta(days=1)).isoformat(),
            "to_date": today.isoformat(),
            "group_by": ["prompt_id"],
        }
        status, _ = self.refusal("N-1", "cost.agent_summary", body)
        kept = status == 200
        if kept:
            print("  skip  a prompt grouping refused by N-1: N-1 serves it")
        else:
            self.check(status == 422, f"N-1 refuses a prompt grouping with a 422 ({status})")
        deadline = time.monotonic() + SETTLE_S
        while True:
            out = self.call("N", "cost.agent_summary", body)
            if out["rows"] or time.monotonic() > deadline:
                break
            time.sleep(0.5)
        groups = [(r["prompt_id"], r["turns"]) for r in out["rows"]]
        want = [("p-gate" if kept else "", 1)]
        self.check(groups == want, f"N reads the turn N-1 recorded by its prompt ({groups})")

    def labelled_row_stays_hidden(self) -> None:
        """A row a labelled write stored in the namespace's derived shadow, with a label
        set the gate's token holds none of, is served by neither build: N-1 reads the
        namespace's own rows alone or, as N does, admits a shadow row by its label set.
        The row is read back from the shadow first, so the check fails when none was
        stored."""
        from server.core.naming import shadow_of

        key = f"labelled-{uuid.uuid4().hex[:8]}"
        row = {
            "org": self.org,
            "ns": shadow_of(self.ident["namespace"]),
            "agent": self.ident["agent"],
            "key": key,
        }
        sql(
            self.ch_port,
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, "
            "memory_key, value, label_set_id) VALUES ({org:String}, {ns:String}, "
            "{agent:String}, '-', '-', {key:String}, '\"labelled text\"', 1)",
            row,
        )
        stored = sql(
            self.ch_port,
            "SELECT count() FROM loom.memory WHERE org = {org:String} AND namespace = "
            "{ns:String} AND agent = {agent:String} AND memory_key = {key:String} "
            "AND label_set_id = 1",
            row,
        )
        self.check(stored == "1", f"the labelled row sits in the derived shadow ({stored})")
        for build in self.builds:
            self.check(
                self.get(build, key).get("found") is False,
                f"{build} does not serve a labelled row of the derived shadow",
            )

    def labelled_blocks_wait_for_the_fleet(self) -> None:
        """`working_memory.set` with `labels` naming `r1`, into `c`, from a writer of both,
        beside a base build without the working-memory gate. N-1 stores the block under
        `c` and names `labels` in `ignored_args`. While it serves, N reports `write_labels`
        pending and refuses the write with a 503 `OVERLOADED` `rollout_incomplete` and a
        30-second retry, storing nothing. Once N-1 has stopped, N stores the block in `c`'s
        derived shadow and tombstones its row under `c` at the same version, and serves it
        to its writer. N-1, started again, reads one head for the key at most, never its
        own earlier text: its get reads the target's tombstone. Skipped where N-1 carries
        the gate."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_working_memory_labels_gate.sql")):
            print("  skip  labelled blocks: N-1 reads a block in the shadow")
            return
        tag = uuid.uuid4().hex[:6]
        c, r1 = f"blocks-c-{tag}", f"blocks-r1-{tag}"
        shadow = f"{c}~derived"
        token = mint(self.org, c, role="writer", subject=f"sa:blocks-{tag}", also=(r1,))
        block = {"org": self.org, "namespace": c, "agent": "gate", "block_key": "notes"}
        earlier = "Ship on Friday."
        write = {**block, "content": "Ship once the audit clears.", "labels": [r1]}
        op = "working_memory.set"
        try:
            stored = self.call("N-1", op, {**write, "content": earlier}, token)
            heads = self.block_heads(c)
            self.check(
                "labels" in (stored.get("ignored_args") or [])
                and [h[:2] for h in heads] == [(c, True)],
                f"N-1 stores a block sent with labels under the target and names them {heads}",
            )
            caps = self.call("N", "ops.capabilities", {})
            self.check(
                caps.get("write_labels") == "pending",
                "N reports write labels pending while N-1 stores working memory unlabelled",
            )
            status, detail = self.answer("N", op, write, token)
            refused = (
                status,
                detail.get("code"),
                detail.get("retry_after_s"),
                detail.get("reason"),
            )
            self.check(
                refused == (503, "OVERLOADED", 30, "rollout_incomplete"),
                f"while N-1 serves, N refuses a labelled block {refused}",
            )
            self.check(self.block_heads(c) == heads, "N stores nothing of the refused block")
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "each build answers a labelled block before the gate")
            return
        base = self.builds["N-1"]
        base.stop()
        try:
            # N keeps its answer on the fleet for FLEET_CACHE_S after it reads it.
            deadline = time.monotonic() + REOPEN_WAIT_S + FLEET_CACHE_S
            status = self.answer("N", op, write, token)[0]
            while status == 503 and time.monotonic() < deadline:
                time.sleep(2)  # until N reads a fleet without N-1
                status = self.answer("N", op, write, token)[0]
            heads = self.block_heads(c)
            moved = [(ns, live) for ns, live, _ in heads] == [(c, False), (shadow, True)]
            self.check(
                status == 200 and moved and len({v for *_, v in heads}) == 1,
                f"N stores the block in the shadow once N-1 has stopped ({status} {heads})",
            )
            got = self.call("N", "working_memory.get", block, token)
            self.check(
                got.get("content") == write["content"], "N serves the labelled block to its writer"
            )
        except AssertionError as e:
            print(f"  {e}")
            self.check(False, "N stores a labelled block once N-1 has stopped")
        finally:
            base.start()
        try:
            got = self.call("N-1", "working_memory.get", block, token)
            keys = {k: v for k, v in block.items() if k != "block_key"}
            shown = self.call("N-1", "working_memory.render", keys, token).get("blocks") or []
            notes = [b.get("content") for b in shown if b.get("block_key") == "notes"]
        except AssertionError as e:
            print(f"  {e}")
            got, notes = {"found": True}, [earlier]
        self.check(
            got.get("found") is False and len(notes) <= 1 and earlier not in notes,
            f"N-1 reads one head for the key at most, never its earlier text ({notes})",
        )

    def block_heads(self, namespace: str) -> list[tuple[str, bool, int]]:
        """The newest row of the scenario org's working-memory key `notes` under `namespace`
        and under its derived shadow, in that order: (namespace, live, version)."""
        out = sql(
            self.ch_port,
            "SELECT namespace, isNull(tombstoned_at), version FROM loom.working_memory FINAL"
            " WHERE org = {org:String} AND namespace IN ({ns:String}, {shadow:String})"
            " AND block_key = 'notes' ORDER BY namespace",
            {"org": self.org, "ns": namespace, "shadow": f"{namespace}~derived"},
        )
        rows = [line.split("\t") for line in out.splitlines() if line.strip()]
        return [(ns, live == "1", int(version)) for ns, live, version in rows]

    def newer_ledger_warns(self) -> None:
        sql(
            self.ch_port,
            "INSERT INTO loom._migrations (filename, checksum, applied_by) "
            "VALUES ('999_gate_future.sql', 'gate', 'mixed-version-gate')",
        )
        self.new.restart()
        log = self.new.tail()
        self.check(
            "999_gate_future.sql" in log and "schema is newer than this build" in log,
            "N booting on a newer ledger logs the WARNING naming the file",
        )

    def sign_in_across(self) -> None:
        """A sign-in whose steps land on both builds fails cleanly, as a client
        can retry, and leaves the grant to the build that started it."""
        new, old = self.builds["N"], self.builds["N-1"]
        r = httpx.post(
            f"{new.url}/oauth/device_authorization", data={"client_id": "loom-cli"}, timeout=30
        )
        self.check(r.status_code == 200, f"N starts a device grant ({r.status_code})")
        if r.status_code != 200:
            return
        poll = {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": r.json()["device_code"],
            "client_id": "loom-cli",
        }
        answer = httpx.post(f"{old.url}/oauth/token", data=poll, timeout=30)
        self.check(
            answer.status_code < 500, f"N-1 answers N's device poll cleanly ({answer.status_code})"
        )
        again = httpx.post(f"{new.url}/oauth/token", data=poll, timeout=30)
        pending = again.status_code == 400 and "authorization_pending" in again.text
        self.check(pending, "N's device grant outlives a poll N-1 answered")
        refresh = {
            "grant_type": "refresh_token",
            "refresh_token": "not-a-token",
            "client_id": "loom-cli",
        }
        for label, srv in self.builds.items():
            got = httpx.post(f"{srv.url}/oauth/token", data=refresh, timeout=30)
            refused = got.status_code == 400 and "invalid_grant" in got.text
            # A build that serves no sign-in has no token endpoint at all.
            self.check(
                refused or (label == "N-1" and got.status_code == 404),
                f"{label} refuses an unknown refresh as invalid_grant ({got.status_code})",
            )
            if label == "N-1" and "Loom-Sessions" in got.headers:
                print("  note  N-1 keeps sessions; a refresh it answers is not checked")
                return
        self.check("Loom-Sessions" not in answer.headers, "N-1's answers say they are N-1's")
        self.refresh_across(old.url, kept=True)
        self.refresh_across(new.url, kept=False)

    def refresh_across(self, url: str, *, kept: bool) -> None:
        """The SDK refreshing a session against `url`: N-1's refusal leaves it
        to ask again, N's ends it."""
        sys.path.insert(0, str(ROOT / "sdk" / "python"))
        from loom import credentials
        from loom.errors import AuthInvalid, BackendUnavailable, LoomError

        real = credentials.CREDENTIALS_FILE
        with tempfile.TemporaryDirectory() as tmp:
            credentials.CREDENTIALS_FILE = Path(tmp) / "credentials"
            spent = {"access_token": "x", "refresh_token": "not-a-token", "expires_in": 0}
            credentials._save("gate", url, spent, session="s", marked=True)
            failed: Exception | None = None
            try:
                credentials.access_token("gate", refused="x")
            except LoomError as e:
                failed = e
            finally:
                stored = credentials.stored_login(url, "gate") is not None
                credentials.CREDENTIALS_FILE = real
        want = BackendUnavailable if kept else AuthInvalid
        label = "N-1" if kept else "N"
        self.check(
            isinstance(failed, want) and stored == kept,
            f"the SDK {'keeps' if kept else 'ends'} a session {label} refuses ({failed!r})",
        )

    def dashboard_loads_across(self) -> None:
        """A page served by one build asks any replica for its assets."""
        pages = {"N-1": self.builds["N-1"], "N": self.new, "N+1": self.next}
        built = {label: (srv.tree / "frontend" / "dist").exists() for label, srv in pages.items()}
        if not built["N"]:
            print("  note  no npm: the dashboard bundles are not built, nor checked")
            return
        for a, b in (("N", "N+1"), ("N+1", "N"), ("N", "N-1"), ("N-1", "N")):
            page, other = pages[a], pages[b]
            if not built[a]:
                print(f"  note  {a}'s bundle is not built; its page is not checked")
                continue
            assets = page.page_assets()
            missing = [p for p in assets if not self.resolves(other, p)]
            self.check(
                bool(assets) and not missing,
                f"every asset of {a}'s page loads from {b} ({len(assets)} files)"
                + (f"; missing {missing}" if missing else ""),
            )

    @staticmethod
    def resolves(srv: Server, path: str) -> bool:
        """200 for `path` on `srv` within SETTLE_S: a replica publishes after boot."""
        deadline = time.monotonic() + SETTLE_S
        while True:
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(f"{srv.url}{path}", timeout=10).status_code == 200:
                    return True
            if time.monotonic() > deadline:
                return False
            time.sleep(2)

    def chunk_vectors_wait_for_the_fleet(self) -> None:
        """While N-1 serves, a document N adds stores each chunk's vector in
        `loom.chunks` as well as in its copy row in `loom.chunk_ivf`: N-1 reads the
        chunks' vectors (rule 881). Once N-1 stops, a document N adds stores none there
        beside each chunk's width, its copy row holding it, and N-1 starts again. N, having
        seen every replica at the migration, then stores no such vector while N-1 serves:
        the check runs after every other that writes a document through N, and
        `one_leader` restarts every process after it. A base build that carries the
        migration is no such replica. A vector is a non-zero one: a coded column holds a
        zero placeholder of the vector's width where a write stores none."""
        migrations = self.builds["N-1"].tree / "schemas" / "migrations"
        if any(migrations.glob("*_chunk_vectors_in_copy.sql")):
            print("  skip  chunk vectors wait for the fleet: N-1 carries the migration")
            return
        scope = {"org": self.org, "namespace": "mixed-vectors"}
        token = mint(self.org, scope["namespace"])
        text = "The harbour master logs the draught of each vessel before it berths."

        def added(uri: str) -> tuple[int, int, int]:
            """N adds the document: its copy rows, its chunk rows of a vector's width, and
            those of them that store the vector."""
            self.call("N", "knowledge.add", {**scope, "source_uri": uri, "content": text}, token)
            where = "org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
            counted = sql(
                self.ch_port,
                f"SELECT (SELECT count() FROM loom.chunk_ivf WHERE {where}), "
                f"(SELECT count() FROM loom.chunks WHERE {where} AND embedding_dim > 0), "
                f"(SELECT countIf(arrayExists(x -> x != 0, embedding)) FROM loom.chunks "
                f"WHERE {where} AND embedding_dim > 0) FORMAT TSV",
                {"org": self.org, "ns": scope["namespace"], "uri": uri},
            )
            copies, chunks, stored = (int(n) for n in counted.split())
            return copies, chunks, stored

        copies, chunks, stored = added("gate://vectors-beside-base")
        self.check(
            chunks > 0 and copies == chunks and stored == chunks,
            f"N stores each chunk's vector in loom.chunks too while N-1 serves "
            f"({stored} of {chunks}, {copies} copy rows)",
        )
        base = self.builds["N-1"]
        base.stop()
        try:
            deadline = time.monotonic() + REOPEN_WAIT_S
            attempt = 0
            while (stored or copies != chunks) and time.monotonic() < deadline:
                attempt += 1
                copies, chunks, stored = added(f"gate://vectors-after-base-{attempt}")
                time.sleep(2)
            self.check(
                chunks > 0 and copies == chunks and stored == 0,
                f"N stores each chunk's vector in its copy row alone once N-1 has stopped "
                f"({stored} of {chunks} in loom.chunks, {copies} copy rows)",
            )
        finally:
            base.start()

    def one_leader(self) -> None:
        """Every process on `auto`: one holds the workers lease, and it is N+1,
        the build with the higher schema_version."""
        servers = {"N-1": self.builds["N-1"], "N": self.new, "N+1": self.next}
        for srv in servers.values():
            srv.workers = "auto"
            srv.restart()
        # N takes the lease first and hands it over once N+1's beats name it. A
        # first beat goes out before its lease exists, so N+1 may hold it before
        # the older builds read a beat of N+1's naming it: wait for both.
        deadline = time.monotonic() + SETTLE_S
        steady = 0
        holders: list[str] = []
        reasons: dict[str, str] = {}
        while time.monotonic() < deadline and steady < 3:
            state = {k: s.leader() for k, s in servers.items()}
            holders = [k for k, (held, _) in state.items() if held]
            reasons = {k: why for k, (_, why) in state.items()}
            aside = all("to a newer build" in reasons[k] for k in ("N-1", "N"))
            steady = steady + 1 if holders == ["N+1"] and aside else 0
            time.sleep(2)
        self.check(
            holders == ["N+1"],
            f"one process of the newest build runs the workers ({holders}; {reasons})",
        )
        for label in ("N-1", "N"):
            self.check(
                "to a newer build" in reasons[label],
                f"{label} leaves the lease to N+1 ({reasons[label]})",
            )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--base", default="", help="the N-1 revision (default: merge base with origin/main)"
    )
    ap.add_argument(
        "--schema-from-head",
        action="store_true",
        help="head creates the schema and the base build starts on it: for a published "
        "base whose migrations this ClickHouse release refuses",
    )
    ap.add_argument("--keep", action="store_true", help="keep ClickHouse and the logs")
    ap.add_argument(
        "--port-base", type=int, default=0, help="use PORT..PORT+3 (default: free ports)"
    )
    ap.add_argument(
        "--require", action="store_true", help="fail instead of skipping when it cannot run"
    )
    args = ap.parse_args(argv)
    if args.port_base:
        _PORTS.extend(range(args.port_base, args.port_base + 4))
    if not shutil.which("docker") or not shutil.which("git"):
        return _skip("needs docker and git", required=args.require)
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        return _skip("the docker daemon is not reachable", required=args.require)
    base = args.base
    if not base:
        mb = subprocess.run(
            ["git", "-C", str(ROOT), "merge-base", "HEAD", "origin/main"],
            capture_output=True,
            text=True,
        )
        if mb.returncode != 0:
            return _skip(
                "no origin/main to take the base build from (pass --base)",
                required=args.require,
            )
        base = mb.stdout.strip()
    work = Path(tempfile.mkdtemp(prefix="loom-mixed-"))
    failures: list[str] = []
    servers: list[Server] = []
    try:
        with clickhouse(args.keep) as ch_port:
            try:
                old = Server("base", base_tree(base, work / "base"), ch_port, work)
                new = Server("head", ROOT, ch_port, work)
                nxt = Server("next", worktree_copy(work / "next"), ch_port, work)
                servers += [old, new, nxt]
                print(f"next carries {add_noop_migration(nxt.tree)}")
                if build_frontend(ROOT):
                    print("dashboard bundles: base, head, and head with one line more")
                    build_frontend(old.tree)
                    with (nxt.tree / "frontend" / "src" / "main.tsx").open("a") as f:
                        f.write(NEXT_BUNDLE_LINE)
                    build_frontend(nxt.tree, node_modules=ROOT / "frontend" / "node_modules")
                if args.schema_from_head:
                    print("head boots on an empty ClickHouse and applies its migrations")
                    new.start()
                    print(f"base {base[:12]} starts on head's schema")
                    old.start()
                else:
                    print(f"base {base[:12]} boots on an empty ClickHouse")
                    old.start()
                    print("head boots and applies its migrations")
                    new.start()
                    print("base restarts on head's schema")
                    old.restart()
                nxt.start()
                failures = Scenario(old, new, nxt, ch_port).run_all()
            except Exception:
                # Read while ClickHouse is up: once it is removed, every log ends in
                # the build's failed reconnects, not in what failed the gate.
                for s in servers:
                    print(f"--- {s.name} log tail ---\n{s.tail()}")
                raise
    finally:
        for s in servers:
            s.stop()
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        else:
            print(f"logs kept in {work}")
    if failures:
        print(f"mixed-version gate: {len(failures)} failure(s)")
        return 1
    print("mixed-version gate: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
