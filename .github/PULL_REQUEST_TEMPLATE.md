<!--
Linked issues and pull requests. Full GitHub URLs, one relationship per line; delete the lines you don't need.

Closes: https://github.com/ClickHouse/loom/issues/NNN   (closes the issue when this merges into main)
Related: https://github.com/ClickHouse/loom/pull/NNN
-->

### Changelog category (leave one):

- New Feature
- Improvement
- Performance Improvement
- Backward Incompatible Change
- Bug Fix (user-visible misbehavior in a release)
- Critical Bug Fix (data loss, cross-tenant read, auth bypass)
- Build/Testing/Packaging Improvement
- Documentation (changelog entry is not required)
- CI Fix or Improvement (changelog entry is not required)
- Not for changelog (changelog entry is not required)

### Changelog entry (one or two sentences a user of Loom can read without the diff; the release pull request collects these into the release notes):

...

### Why

The problem this solves and why this is the fix. The diff says what changed; this says why.

### Scope and risk

What this touches, what it deliberately leaves alone, and what could break: concurrency, stored data,
auth and tenant isolation, hooks running in a user's session.

### Compatibility, rollout and rollback

- Wire: every op or field added, changed or removed, and any changed default.
- Operator steps: new settings, a backfill, a re-index, the order to deploy in. Say "none" if none.
- Rollback: what reverting leaves behind (rows, migrations, generated files).

### Tests

What you ran and what it showed. For behaviour with no test, say why. A measurement that justifies
the change goes here with the command that reproduces it.

### AI assistance in the code (leave one; writing this description with AI is fine):

- None
- AI-assisted (completion, or questions while writing it)
- AI-generated (an agent wrote most of the diff): name the tool and say what you checked yourself

- [ ] I can explain every line of this diff and how it interacts with the rest of Loom.

### Checklist

- [ ] Local format, lint, type checks and focused tests pass. The full `make test-unit` and applicable integration results are reported by CI; a full local run is not required before pushing.
- [ ] Generated files are regenerated in this PR, not by hand: the SDK op tables, the stable-op vectors (`python scripts/codegen/contract_vectors.py`), `docs/reference/configuration.md` and the `docs/reference/` tables (`python scripts/codegen/docs_reference.py`), the reach manifest, `schemas/schema.sql` (`make schema-dump`), the Codex plugin copies (`python3 scripts/codegen/agent_plugin_sync.py`), the standalone skill bundles (`python3 scripts/codegen/standalone_skills.py`) and the statement shapes in `tests/analyzer/shapes.txt` (`LOOM_ENV_FILE= python -m tests.analyzer.corpus --write`). An added, renamed or removed op, or a change to the SDK's public surface (`loom.__all__`, a constructor keyword, a public method of `Agent` or of a client, or its parameters), also regenerates the SDK surface snapshot (`LOOM_UPDATE_SNAPSHOT=1 python -m pytest tests/unit/test_sdk_surface_contract.py`), and its diff is read.
- [ ] A new migration is additive and numbered after the latest on `main`; no merged migration is edited.
- [ ] A behaviour change to any file a plugin ships (`hooks/`, `lib/`, `bin/`, `skills/`, `.mcp.json`, the Codex `plugin-defaults.json`) bumps both plugin manifests' version, and no other open PR uses that version.
- [ ] The frontend builds (`npm --prefix frontend run build`) and its tests pass, if `frontend/` changed.
- [ ] Docs under `docs/` describe the system as it now is, and this description names any operator steps and wire changes.
- [ ] Repository text has no dates, people, host names, internal namespaces, ticket or decision numbers; the history goes in this description (`tests/unit/test_public_copy.py`).
- [ ] Commits are signed off (`git commit -s`), as CONTRIBUTING.md asks.
- [ ] I signed the Contributor License Agreement (CLA) if CLA assistant requested a signature.
