.PHONY: bootstrap dev dev-cloud down down-all migrate migrate-status migrate-dry schema-dump schema-check bench-matrix server frontend-build frontend-dev init onboard test test-unit test-integration test-integration-lite test-sdk-adapters test-mixed-version test-deployment-moves write-shapes write-parity previous-release test-unit-cov ingest bench bench-quick bench-algorithm-gate bench-capture-precision bench-decision-strata-check bench-quality-gate bench-revision bench-revision-dry bench-raw-vs-extracted bench-code-intel-dry bench-code-portability-dry bench-code-intel bench-code-legs bench-clickgap-replay bench-living-docs lint format format-check typecheck mypy-gate install clean bench-clickgap-golden check-alerts

# Interpreter for the python-invoking targets: the local .venv, which CI also
# builds from uv.lock (`uv sync --locked`).
PYTHON ?= .venv/bin/python

# Bench scripts run as `python bench/x.py`, which puts bench/ (not the repo
# root) first on sys.path, so `import bench.…` / `import server…` resolve
# through whatever else is on the path: with another checkout's venv, whose
# editable install adds that checkout, a worktree's bench would silently run
# that checkout's code. The repo root on PYTHONPATH comes first instead.
BENCH_PYTHON = PYTHONPATH=$(CURDIR)$(if $(PYTHONPATH),:$(PYTHONPATH)) $(PYTHON)

# Create the two gitignored files a fresh clone lacks but the dev stack needs:
# .env (compose env_file) and the ClickHouse named-collections config (a bind
# mount), and give an .env without one an extractor token. Idempotent — only
# fills what's missing, so it's safe as a dev prereq. An auth-on .env without a
# sealing root gets how to set one on stderr, and no failure: `make down` needs this.
bootstrap:
	@PYTHONPATH="$(CURDIR)" python3 -c 'import sys; from pathlib import Path; from server.cli.up import bootstrap; created, refusal = bootstrap(Path.cwd(), ".env"); [print("✓ " + line) for line in created]; refusal and print("! " + refusal, file=sys.stderr)'

# Local evaluation stack — Loom and its document extractor built from this
# checkout + the bundled ClickHouse (compose.yaml with the
# dev/docker-compose.dev.yml override). CH is Loom's only direct dependency;
# Langfuse and HyperDX are optional integrations that each have their own
# deployment story (see docs/operations/deployment.md).
# --build so a code change is actually reflected: plain `up` reuses the cached
# image and silently runs stale code. Docker layer caching keeps a no-change
# `make dev` fast. (For a tight backend loop, `make server` runs from source
# with --reload and skips the image entirely.)
# --env-file: compose reads the .env beside the first -f file, the root one
# here; the flag says so explicitly, and the cloud stack below (first file
# under dev/) needs it. --profile bundled starts the ClickHouse
# container whatever COMPOSE_PROFILES the .env names.
dev: bootstrap
	LOOM_BUILD_COMMIT="$$(git rev-parse --short HEAD 2>/dev/null || echo unknown)" \
		docker compose --env-file .env -f compose.yaml -f dev/docker-compose.dev.yml --profile bundled up -d --build
	@echo "✓ Loom:        http://localhost:7777/"
	@ch_port=$$(docker compose --env-file .env -f compose.yaml -f dev/docker-compose.dev.yml --profile bundled port clickhouse 8123 2>/dev/null | cut -d: -f2); \
	echo "✓ ClickHouse:  http://localhost:$${ch_port:-8123} (user=loom, pwd=loomdev)"
	@echo "  Migrations applied automatically by the Loom server on boot (FastAPI lifespan)."

# Loom built from this checkout against the ClickHouse in .env (LOOM_CH_*),
# with the web tier and the background workers in two containers. Run
# `loom ch-setup` against that ClickHouse once first.
dev-cloud: bootstrap
	LOOM_BUILD_COMMIT="$$(git rev-parse --short HEAD 2>/dev/null || echo unknown)" \
		docker compose --env-file .env -f dev/docker-compose.cloud.yml up -d --build
	@echo "✓ Loom:        http://localhost:7777/  (upstreams from .env)"

# bootstrap: --env-file .env below is a hard error if .env doesn't exist yet
# (unlike compose's own silent-if-absent default lookup), so these targets
# need the same prerequisite as dev/dev-cloud.
down: bootstrap
	docker compose --env-file .env -f compose.yaml -f dev/docker-compose.dev.yml --profile bundled down
	docker compose --env-file .env -f dev/docker-compose.cloud.yml down 2>/dev/null || true

down-all: bootstrap
	docker compose --env-file .env -f compose.yaml -f dev/docker-compose.dev.yml --profile bundled down -v
	docker compose --env-file .env -f dev/docker-compose.cloud.yml down -v 2>/dev/null || true

# Apply pending schema migrations idempotently.
# Reads LOOM_CH_* from the environment (same shape .env uses).
# Records each applied filename in loom._migrations so re-runs skip cleanly.
migrate:
	@$(PYTHON) -m server.cli migrate

migrate-status:
	@$(PYTHON) -m server.cli migrate --status

migrate-dry:
	@$(PYTHON) -m server.cli migrate --dry-run

# Regenerate schemas/schema.sql from a fresh ClickHouse (the version CI pins)
# with every migration applied. A failed dump leaves the file as it was.
schema-dump:
	@$(PYTHON) -m scripts.ops.dump_schema

# Exit 1, with the head of the diff, when schemas/schema.sql differs from a
# dump of the connected server. Writes nothing. CI runs it after a replay.
schema-check:
	@$(PYTHON) -m scripts.ops.dump_schema --check

# Run the retrieval bench matrix (search_mode × rerank × pool widths).
# Hits the dev server by default; override with BASE_URL=...
bench-matrix:
	@$(BENCH_PYTHON) bench/matrix.py \
		--base-url $${BASE_URL:-http://localhost:7777} \
		--limit $${BENCH_N:-30} \
		--out bench/MATRIX_RESULTS.md

# Run the Control Plane locally
# LOOM_INSTANCE_LABEL: a process outside the compose
# deployment refuses to boot unlabelled; this is the label its ledger rows
# and spans carry. Override: `LOOM_INSTANCE_LABEL=dev:me:7777 make server`.
# Binds LOOM_BIND_HOST (loopback by default); forwarded headers are honoured
# only from LOOM_TRUSTED_PROXIES, read as the server reads it (environment, env
# file, then settings file; server/settings/launch.py) so uvicorn trusts the
# peers the settings name. `python` and `uvicorn` both come from PATH (the active
# venv), so the resolver runs in the interpreter that serves.
# A dev server is outside any deployment, where `auto` runs no workers: it runs its
# own (`on`) unless LOOM_BACKGROUND_WORKERS says otherwise.
server:
	resolved=$$(python -m server.settings.launch trusted_proxies) && eval "$$resolved" && \
	LOOM_INSTANCE_LABEL="$${LOOM_INSTANCE_LABEL:-dev:make-server:7777}" \
	LOOM_BACKGROUND_WORKERS="$${LOOM_BACKGROUND_WORKERS:-on}" \
	LOOM_BIND_HOST="$${LOOM_BIND_HOST:-127.0.0.1}" \
		uvicorn server.main:app --host "$${LOOM_BIND_HOST:-127.0.0.1}" --port 7777 --reload --reload-dir server \
		--loop "$${LOOM_UVICORN_LOOP:-asyncio}" --forwarded-allow-ips "$${launch_trusted_proxies:-127.0.0.1}" --timeout-graceful-shutdown 10

# Build the React/Vite dashboard. Output lands in frontend/dist/
# which the server picks up automatically. Required before `make server`
# if you want the dashboard; without it, dashboard pages return 503.
frontend-build:
	cd frontend && npm install && npm run build

# Dev mode for the frontend — Vite dev server on :5173, proxies /v1 and /mcp
# to the Loom server on :7777. Run `make server` separately.
frontend-dev:
	cd frontend && npm install && npm run dev

# Onboarding: provision service account + .env + starter script.
# Usage:  make init NAMESPACE=eng-tooling AGENT=my-agent
init:
	@test -n "$(NAMESPACE)" || (echo "NAMESPACE=<ns> required" && exit 1)
	@test -n "$(AGENT)" || (echo "AGENT=<agent> required" && exit 1)
	$(PYTHON) dev/loom_init.py --namespace $(NAMESPACE) --agent $(AGENT) \
		--base-url $${LOOM_BASE_URL:-http://localhost:7777}

# Tenant onboarding: loom_init + raised rate limits + smoke test.
# Usage:  make onboard NAMESPACE=eng-tooling AGENT=my-agent
#         make onboard NAMESPACE=… AGENT=… FORCE=1   # overwrite an existing .env
# Without FORCE=1 dev/onboard_tenant.py refuses to clobber a .env it finds.
onboard:
	@test -n "$(NAMESPACE)" || (echo "NAMESPACE=<ns> required" && exit 1)
	@test -n "$(AGENT)" || (echo "AGENT=<agent> required" && exit 1)
	$(PYTHON) dev/onboard_tenant.py --namespace $(NAMESPACE) --agent $(AGENT) \
		--base-url $${LOOM_BASE_URL:-http://localhost:7777} $(if $(FORCE),--force,)

# Tests
test: test-integration

test-unit:
	$(PYTHON) -m pytest tests/unit -q -n auto
	$(PYTHON) -m pytest bench -q

# The cases marked `undeclared` need a deployment without the mirror latch, and the latch
# case sets it, so they run first, in that order, then the rest; each run goes on after a
# failure of the one before (tests/integration/_session_protection.py).
LATCH_CASE = tests/integration/test_mirror_latch_at_creation.py
test-integration:
	@status=0; \
	$(PYTHON) -m pytest tests/integration -v -m undeclared --ignore=$(LATCH_CASE) || status=1; \
	$(PYTHON) -m pytest $(LATCH_CASE) -v || status=1; \
	$(PYTHON) -m pytest tests/integration -v -m "not undeclared" || status=1; \
	exit $$status

# The integration suite against Loom Lite (tests/integration/_lite_server.py): a Lite
# process from source on a fresh directory, with its own extractor; needs chdb-core.
# ARGS replaces the pytest arguments (default: what CI's auth-off parts run, on every
# core). Lite boots with mirrored sources on, which sets the mirror latch, so a case marked
# `undeclared` skips there (tests/integration/conftest.py).
LITE_IT_ARGS = tests/integration -q -n auto \
	--ignore=tests/integration/test_mirror_checked_search_http.py \
	--ignore=tests/integration/test_mirror_checked_list_http.py \
	--ignore=tests/integration/test_per_item_reads.py \
	--ignore=tests/integration/test_cross_principal_leakage.py \
	--ignore=tests/integration/test_read_scope_isolation.py
test-integration-lite:
	$(PYTHON) -m tests.integration._lite_server $(or $(ARGS),$(LITE_IT_ARGS))

# The adapters whose framework is an SDK extra (tests in sdk/python/tests), each
# with the framework its extra names, in a venv of its own: a framework's
# dependencies would otherwise constrain the server's uv.lock, and two frameworks
# may pin one package incompatibly. SDK_ADAPTERS_RESOLUTION=lowest-direct installs
# every direct requirement (the SDK's own, the extra's, pytest) at its lower bound.
# mypy is the [dev] pin. `make test-sdk-adapter-crewai` runs one.
SDK_ADAPTER_EXTRAS := agno haystack langchain llamaindex openai-agents crewai autogen pydantic-ai ag2 agent-framework claude-memory google-adk pipecat dspy
SDK_ADAPTERS_VENV ?= .venv-sdk-adapters
SDK_ADAPTERS_PYTHON ?= 3.12
SDK_ADAPTERS_RESOLUTION ?= highest
# The adapters typed through structural twins need no extra: every venv checks them too.
SDK_ADAPTERS_NO_EXTRA = $(addprefix sdk/python/loom/integrations/,__init__.py langgraph.py strands.py)
test-sdk-adapters: $(addprefix test-sdk-adapter-,$(SDK_ADAPTER_EXTRAS))
.PHONY: test-sdk-mastra-memory test-sdk-mastra-memory-live
test-sdk-mastra-memory:
	npm --prefix sdk/typescript run test -- src/integrations/mastra-memory.test.ts

test-sdk-mastra-memory-live:
	@test -n "$(LOOM_BASE_URL)" || (echo "LOOM_BASE_URL must name the task's Loom server"; exit 1)
	@test -n "$(LOOM_API_KEY)" || (echo "LOOM_API_KEY must authorize the test namespace"; exit 1)
	npm --prefix sdk/typescript run test:integ -- test/integ/mastra-memory.test.ts

test-sdk-adapter-%: PY = $(abspath $(SDK_ADAPTERS_VENV))/$*/bin/python
test-sdk-adapter-%: MODULE = $(subst -,_,$*)
test-sdk-adapter-%:
	uv venv --clear -q --python $(SDK_ADAPTERS_PYTHON) $(SDK_ADAPTERS_VENV)/$*
	$(PY) scripts/gates/sdk_extra_requirements.py $* > $(SDK_ADAPTERS_VENV)/$*/requirements.txt
	uv pip install -q --python $(PY) --resolution $(SDK_ADAPTERS_RESOLUTION) \
	  -e ./sdk/python -r $(SDK_ADAPTERS_VENV)/$*/requirements.txt "pytest>=8.0" mypy==2.3.1
	uv pip list --python $(PY)
	cd sdk/python && $(PY) -m pytest -q tests/test_$(MODULE).py
	$(PY) -m mypy --strict --cache-dir $(SDK_ADAPTERS_VENV)/$*/.mypy_cache --python-version \
	  "$$($(PY) -c 'import sys; print("%d.%d" % sys.version_info[:2])')" sdk/python/loom/integrations/$(MODULE).py \
	  $(SDK_ADAPTERS_NO_EXTRA)

# Builds N-1 (BASE, default the merge base with origin/main) and N side by side
# on one throwaway ClickHouse (docker); skips without docker (REQUIRE=1 fails
# instead).
test-mixed-version:
	$(PYTHON) scripts/gates/mixed_version.py $(if $(BASE),--base $(BASE),) $(if $(REQUIRE),--require,)

# The upgrade from the newest release (BASE overrides it), every move up the deployment
# ladder and team deployments absorbed into a central one of each shape, on throwaway
# ClickHouse and Postgres containers (docker), the same data read back after each; BULK
# adds that many agent events and up to 3000 memories, STAGES picks some of ladder, lite,
# consolidate and consolidate-pg.
test-deployment-moves:
	$(PYTHON) scripts/gates/deployment_moves.py $(if $(BASE),--base $(BASE),) $(if $(BULK),--bulk $(BULK),) $(if $(REQUIRE),--require,) $(foreach s,$(STAGES),--stage $(s))

# Rewrites the statement-shape snapshots of the storage authority the server at
# LOOM_BASE_URL runs (tests/snapshots/mode_shapes/<authority>/): the ClickHouse
# statements of each write and of each read sent with no time field. Fails and writes
# no file against a server that lists no code repository (LOOM_CODE_ORG,
# LOOM_CODE_NAMESPACE and LOOM_CODE_REPO as .github/workflows/ci.yml sets them):
# memory.search reads a hit's code links only where one is configured.
write-shapes:
	LOOM_UPDATE_WRITE_SHAPES=1 $(PYTHON) -m pytest tests/integration/test_write_statement_shapes.py -q

# Rewrites tests/fixtures/previous_release.json from the release tags' trees: the highest
# version each first-party client was released at, which fixes its per-item entry
# (server/core/client_build.py). By hand only, never in CI, so the entries stay fixed.
previous-release:
	$(PYTHON) scripts/release/previous_release.py

# Write latency of the working tree against BASE (default the merge base with
# origin/main), per op and mode, under each storage authority or the one AUTHORITY
# names (clickhouse, postgres), on stores the run starts and removes (docker): a noise
# check first, then six interleaved pairs held to the bar. OUT names the JSON.
write-parity:
	PYTHONPATH=$(CURDIR) $(PYTHON) bench/write_parity.py \
		--out $(or $(OUT),bench/out/write_parity.json) $(if $(BASE),--base $(BASE),) \
		$(if $(AUTHORITY),--authority $(AUTHORITY),)

# Unit suite + coverage, as the CI `unit` parts and `unit-coverage` measure it
# together: branch coverage, the 40% floor, then the per-module floors.
test-unit-cov:
	$(PYTHON) -m pytest tests/unit -q -n auto \
		--cov=server --cov=sdk/python/loom --cov-branch \
		--cov-report=term-missing --cov-report=xml --cov-report=json:coverage.json \
		--cov-fail-under=40
	$(PYTHON) -m tests.inventory.coverage_floors coverage.json

ingest:
	@if [ -z "$(FILE)" ]; then echo "usage: make ingest FILE=path/to/doc.md [TAGS=foo,bar]"; exit 2; fi
	$(PYTHON) dev/loom_ingest.py $(FILE) $(if $(TAGS),--tags $(TAGS))

# Benchmark — drives concurrent load against a single op, reports p50/p95/p99.
# Usage:  make bench OP=memory.set C=10 D=30
#         make bench OP=memory.search C=5 D=60
bench:
	$(PYTHON) scripts/ops/benchmark.py \
		--op $(or $(OP),memory.set) \
		--concurrency $(or $(C),5) \
		--duration $(or $(D),10)

# Quality regression gate — 30-item LongMemEval slice + answer-judge.
# Run before changing LOOM_LLM_MODEL or LOOM_EMBEDDING_MODEL defaults.
# Requires LOOM_API_KEY + OPENAI_API_KEY in env. Output: per-category
# recall@30 + judge accuracy.
#
# Dataset default is the real-haystack -S split
# (bench/datasets/longmemeval_s_cleaned.json, ~47 sessions/item), so a
# 30-item run ingests ~1,400 sessions — one extraction LLM call each —
# i.e. roughly 25x the cost and wall-clock of the evidence-only oracle
# split (~2 sessions/item). The oracle split stays selectable for cheap
# smoke runs:
#   $(BENCH_PYTHON) bench/longmemeval.py \
#       --dataset bench/datasets/longmemeval_oracle.json ...
# Oracle-split numbers have near-zero retrieval pressure and are not
# comparable to -S figures in either direction.
#
# The instrument is pinned: reader=gpt-4o-mini, judge=gpt-4o-2024-08-06
# (the official LongMemEval snapshot). Neither follows LOOM_LLM_MODEL —
# that's the server-side variable this gate exists to vary. Numbers graded
# by an unpinned judge or on the oracle split are not comparable; baseline on
# -S under the pinned judge before comparing absolute numbers.
#
# Override scope:
#   make bench-quick LIMIT=100                       # tighter confidence
#   make bench-quick BENCH_JUDGE_MODEL=gpt-4o-mini   # cheap judge (non-comparable)
#   make bench-quick BENCH_READER_MODEL=gpt-4o       # stronger reader ablation
bench-quick:
	@$(BENCH_PYTHON) bench/longmemeval.py \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) \
		--limit $(or $(LIMIT),30) \
		--shuffle --answer-judge --concurrency 1 \
		--out /tmp/bench_quick_$$(date +%s).csv

# Fast algorithm regression gate. Requires a running Loom control plane.
# Covers prompt extraction and graph triple extraction on tiny fixtures so
# retrieval/extraction changes have a cheap smoke test before full benches.
bench-algorithm-gate:
	@$(BENCH_PYTHON) bench/extraction_eval.py \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) \
		--dataset bench/fixtures/extraction_regressions.json \
		--out /tmp/loom_extraction_gate_$$(date +%s).csv
	@$(BENCH_PYTHON) bench/graph_eval.py \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) \
		--dataset bench/fixtures/graph_regressions.json \
		--out /tmp/loom_graph_gate_$$(date +%s).csv

# Capture precision: coding sessions through the plugin's own body builder, scored without a judge.
# A real-provider run that spends provider money, never CI; CI runs its scorer offline
# (tests/unit/test_capture_precision.py). The script reads LOOM_TOKEN (an org-admin token for the
# bench org) and LOOM_ENV_FILE (the server's env file) from the environment; make passes both
# when they are given on its command line:
#   make bench-capture-precision LOOM_BASE_URL=... LOOM_TOKEN=... LOOM_ENV_FILE=...
bench-capture-precision:
	@$(BENCH_PYTHON) bench/capture_precision.py \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) \
		--out /tmp/loom_capture_precision_$$(date +%s).csv

# The public decision stratum's free checks: the gold set's structure, its provenance and at
# least 100 gold decisions per origin, with no server and no spend (bench/decision_strata.py;
# the paid run is on request).
bench-decision-strata-check:
	@$(BENCH_PYTHON) bench/decision_strata.py check --minimum 100

# Retrieval-quality release gate. Fails (exit 1) when recall falls under the
# recorded baseline, so a ranking regression can block a release instead of being
# noticed later on a dashboard.
#
# NOT wired into CI, deliberately. The CI integration job runs with
# LOOM_EMBEDDING_MODEL=fake-ngram-1024 and LOOM_LLM_PROVIDER=fake, so recall there
# measures nothing about real retrieval — a green gate would be worse than no gate.
# Enforcing it in CI needs a paid provider secret in the repo, which is a decision
# for whoever owns the account, not something to smuggle in via a workflow file.
#
# Run against a control plane with real providers. The threshold is the recorded
# baseline; re-baseline after any embedder change (see bench/README.md), because a
# new embedder moves the whole distance distribution.
bench-quality-gate:
	@$(BENCH_PYTHON) bench/quality.py \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) \
		--top-k 10 \
		--min-recall $(or $(MIN_RECALL),0.80) \
		--out /tmp/loom_quality_gate_$$(date +%s).csv

# Corrections and time: four harnesses on one generated corpus, the episodes of
# bench/pi_llm.py. A real-provider run, never CI: the defaults write 400
# namespaces and send 8,400 memory.ask calls, each question once right after
# the last write and once after the store settled, and at least 2,000
# memory.statuses reads.
#   make bench-revision EPISODES=5        # what ran, before the full run
#   make bench-revision OUT=/tmp/revision ORG=dev DEPTHS=1,2,5,10 REPEATS=3
# The legs run in one shell that continues past a leg that exits non-zero,
# prints each leg's exit code on its last line and exits 1 if any was not 0.
# pi_llm.py exits 0 only when the settled arm's gate reads pass: 1 for fail,
# 3 for unresolved or withheld. pi_llm.py and fama_forgetting.py
# call the server (LOOM_BASE_URL, and an org-admin LOOM_API_KEY for the
# erasure); models_used, forget_switch_eval.py and the audit inside pi_llm.py
# read the server's .env at the repository root. The audit's judge needs
# OPENAI_API_KEY: pi_llm.py exits 2 before its first write without it.
REVISION_DEPTHS = 1,2,5,10
REVISION_PI_LLM = bench/pi_llm.py --namespace bench-revision \
	--kinds current,current_2hop,asof,asof_2hop \
	--depths $(or $(DEPTHS),$(REVISION_DEPTHS)) --episodes $(or $(EPISODES),100) \
	--repeats $(or $(REPEATS),3) --gate --gate-min-delta -4

bench-revision:
	@out=$(or $(OUT),/tmp/loom_revision_$$(date +%s)); mkdir -p $$out; \
	$(BENCH_PYTHON) -m bench.models_used --out $$out/models.json; models=$$?; \
	$(BENCH_PYTHON) $(REVISION_PI_LLM) \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) --org $(or $(ORG),dev) \
		--out $$out/pi_llm.jsonl --audit-out $$out/supersession_audit.json; pi=$$?; \
	$(BENCH_PYTHON) bench/fama_forgetting.py \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) --org $(or $(ORG),dev) \
		--episodes $(or $(EPISODES),100) --out $$out/fama_forgetting.csv; fama=$$?; \
	$(BENCH_PYTHON) bench/forget_switch_eval.py --corpus-episodes $(or $(EPISODES),100) \
		--runs $(or $(REPEATS),3) --out $$out/forget_switch_eval.json; switch=$$?; \
	echo "bench-revision: artifacts in $$out"; \
	echo "bench-revision: exit codes models_used=$$models pi_llm=$$pi" \
		"fama_forgetting=$$fama forget_switch_eval=$$switch"; \
	[ "$$models$$pi$$fama$$switch" = 0000 ]

# The pi_llm.py leg with scripted readers in place of the server: the flags,
# the scorer, the gate and the artifact writer, offline.
bench-revision-dry:
	@out=$(or $(OUT),/tmp/loom_revision_dry_$$(date +%s)); mkdir -p $$out; \
	$(BENCH_PYTHON) $(REVISION_PI_LLM) --dry --out $$out/pi_llm.jsonl

# Raw sessions vs extracted memory: pilot, LongMemEval-S, BEAM, in that order. A real-provider run,
# never CI. DRY=1 writes and prints every stage's plan offline. STAGE=pilot|lme|beam runs one stage,
# which refuses unless the previous stage's record reads healthy; STAGE=<stage> RESUME=1 continues
# that stage's interrupted run in its folder. Needs LOOM_ENV_FILE (the server's env file),
# LOOM_API_KEY (the measurement token) and ANTHROPIC_API_KEY; docs/benchmarks/running.md has the
# runbook. MAX_SPEND_USD is one cap for the STAGE run (both BEAM runs); without it each run's cap
# is its own plan's high estimate (BEAM 100K: plus the 500K spend). On a resume it may only lower
# the cap the run started with. MODEL and ORG go into the plans (DRY=1); a STAGE run takes them
# from its plan and checks them only when set. A finished stage runs again after its folder is
# moved aside (mv OUT/lme OUT/lme.1); BEAM's two folders move together. The 100K run starts only
# on a healthy 500K record, and once the 500K run has a record, only with RESUME=1.
# BEAM reads its chats from OUT/beam-data (<scale>/<n>/chat.json), so a resume finds them again.
RVE_MODEL = $(or $(MODEL),claude-sonnet-5-5)
RVE_OUT = $(or $(OUT),/tmp/loom_raw_vs_extracted)
RVE_ORG = $(or $(ORG),dev)
RVE_URL = $(or $(LOOM_BASE_URL),http://localhost:7777)
RVE_CAP = $(if $(MAX_SPEND_USD),--max-spend-usd $(MAX_SPEND_USD))
RVE_ARGS = --answerer agent --base-url $(RVE_URL)
RVE_PLAN_ARGS = $(RVE_ARGS) --model $(RVE_MODEL) --org $(RVE_ORG)
RVE_RUN_ARGS = $(RVE_ARGS) $(if $(MODEL),--model $(MODEL)) $(if $(ORG),--org $(ORG))
RVE_BEAM_DATA = --data-dir $(RVE_OUT)/beam-data
RVE_LME_DRY = $(BENCH_PYTHON) bench/longmemeval.py $(RVE_PLAN_ARGS)
RVE_BEAM_DRY = $(BENCH_PYTHON) bench/beam.py $(RVE_BEAM_DATA) $(RVE_PLAN_ARGS)
RVE_LME = $(BENCH_PYTHON) bench/longmemeval.py $(RVE_RUN_ARGS)
RVE_BEAM = $(BENCH_PYTHON) bench/beam.py $(RVE_BEAM_DATA) $(RVE_RUN_ARGS)
RVE_CHECK = $(BENCH_PYTHON) -m bench.raw_sessions stage-check
RVE_100K = $(RVE_BEAM) --plan $(RVE_OUT)/plan-beam-100k.json $(RVE_CAP) \
	--spent-before $(RVE_OUT)/beam-500k/record.json --out $(RVE_OUT)/beam-100k
# A harness exit of 0 is not a healthy record (an isolated arm's failed proof exits 0), so the
# 500K record is checked before every 100K start.
RVE_AFTER_500K = $(RVE_CHECK) $(RVE_OUT)/beam-500k/record.json || { s=$$?; \
	echo "stage beam: the 500K run did not end healthy, so 100K does not start; see the stage-check lines above; to run the 500K run again, move beam-500k aside and run STAGE=beam (\"Running a stage again\" in docs/benchmarks/running.md)"; \
	exit $$s; }; $(RVE_100K)
bench-raw-vs-extracted:
	@mkdir -p $(RVE_OUT); \
	if [ -n "$(DRY)" ]; then \
	  if [ -n "$(MAX_SPEND_USD)$(RESUME)" ]; then \
	    echo "MAX_SPEND_USD and RESUME apply to a STAGE run; DRY=1 only writes plans, each with its own high estimate"; exit 2; fi; \
	  $(RVE_LME_DRY) --stage pilot --limit 30 --no-aa --dry --plan-out $(RVE_OUT)/plan-pilot.json && \
	  $(RVE_LME_DRY) --stage lme --limit 0 --listing-ab --full-context --dry --plan-out $(RVE_OUT)/plan-lme.json && \
	  $(RVE_BEAM_DRY) --stage beam --scale 500K --dry --plan-out $(RVE_OUT)/plan-beam-500k.json && \
	  $(RVE_BEAM_DRY) --stage beam --scale 100K --dry --plan-out $(RVE_OUT)/plan-beam-100k.json && \
	  echo "stages: pilot -> lme -> beam (beam skipped when lme reads raw clearly worse and both is not clearly best)"; \
	  exit $$?; fi; \
	case "$(STAGE)$(if $(RESUME),:resume)" in \
	  pilot) $(RVE_LME) --plan $(RVE_OUT)/plan-pilot.json --transcripts 10 $(RVE_CAP) --out $(RVE_OUT)/pilot ;; \
	  lme)   $(RVE_CHECK) $(RVE_OUT)/pilot/record.json || { s=$$?; echo "stage lme refused: see the stage-check lines above"; exit $$s; }; \
	         $(RVE_LME) --plan $(RVE_OUT)/plan-lme.json $(RVE_CAP) --out $(RVE_OUT)/lme ;; \
	  beam)  $(RVE_CHECK) $(RVE_OUT)/lme/record.json; s=$$?; \
	         if [ $$s = 4 ]; then exit 0; fi; \
	         if [ $$s != 0 ]; then echo "stage beam refused: see the stage-check lines above"; exit $$s; fi; \
	         if [ -f $(RVE_OUT)/beam-500k/record.json ] && [ ! -f $(RVE_OUT)/beam-100k/record.json ]; then \
	           echo "stage beam: the 500K run finished ($(RVE_OUT)/beam-500k/record.json) and the 100K run did not; start or continue it with make bench-raw-vs-extracted STAGE=beam RESUME=1 OUT=$(RVE_OUT) LOOM_BASE_URL=$(RVE_URL)$(if $(MAX_SPEND_USD), MAX_SPEND_USD=$(MAX_SPEND_USD)); to run both BEAM runs again instead, see \"Running a stage again\" in docs/benchmarks/running.md"; \
	           exit 2; fi; \
	         $(RVE_BEAM) --plan $(RVE_OUT)/plan-beam-500k.json $(RVE_CAP) --out $(RVE_OUT)/beam-500k || exit $$?; \
	         $(RVE_AFTER_500K) ;; \
	  pilot:resume) $(RVE_LME) --resume $(RVE_OUT)/pilot $(RVE_CAP) ;; \
	  lme:resume)   $(RVE_LME) --resume $(RVE_OUT)/lme $(RVE_CAP) ;; \
	  beam:resume) \
	    if [ ! -f $(RVE_OUT)/beam-500k/record.json ]; then \
	      $(RVE_BEAM) --resume $(RVE_OUT)/beam-500k $(RVE_CAP) || exit $$?; $(RVE_AFTER_500K); \
	    elif [ -f $(RVE_OUT)/beam-100k/record.json ]; then \
	      echo "stage beam: both BEAM runs wrote their records; nothing to resume; to run both again, see \"Running a stage again\" in docs/benchmarks/running.md"; exit 2; \
	    elif [ -f $(RVE_OUT)/beam-100k/run.json ]; then \
	      $(RVE_BEAM) --resume $(RVE_OUT)/beam-100k $(RVE_CAP); \
	    else \
	      $(RVE_AFTER_500K); fi ;; \
	  *) echo "set STAGE=pilot|lme|beam (add RESUME=1 to continue an interrupted one), or DRY=1"; exit 2 ;; \
	esac

# Code-intelligence gates (real-provider deployment; NEVER CI — the CI
# embedder is fake, and a green gate on fake embeddings is worse than none).
bench-code-intel-dry:
	@$(BENCH_PYTHON) bench/code_intel_qa.py --dry

# Every public-repository/language fixture must remain scoreable. This is the
# offline portability gate; run the same datasets without --dry against their
# indexed namespaces before changing retrieval defaults.
bench-code-portability-dry:
	@for dataset in code_intel_qa_multilang code_intel_qa_sqlsh code_intel_oss code_intel_qa_langfuse; do \
		$(BENCH_PYTHON) bench/code_intel_qa.py --dry --dataset bench/fixtures/$$dataset.jsonl || exit $$?; \
	done

bench-code-intel:
	@$(BENCH_PYTHON) bench/code_intel_qa.py \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) \
		--min-symbol-exact $(or $(MIN_SYMBOL_EXACT),0.95) \
		--min-callers-f1 $(or $(MIN_CALLERS_F1),0.85) \
		--min-recall5 $(or $(MIN_RECALL5),0.75) \
		--min-abstain-precision $(or $(MIN_ABSTAIN_PRECISION),0.8) \
		--min-abstain-recall $(or $(MIN_ABSTAIN_RECALL),0.8) \
		--max-mean-tokens $(or $(MAX_MEAN_TOKENS),4000)

# Leg ablation: the hybrid arm against lexical-only,
# lexical-only + query expansion, and vector-only, each a paired B arm; the
# bench prints per-arm via distribution and p50. Deltas under 3 points on
# the 36-question conceptual slice are noise (bench/README.md).
bench-code-legs:
	@rc=0; for arm in '{"legs":"lexical"}' '{"legs":"lexical","expand":true}' '{"legs":"vector"}'; do \
		$(BENCH_PYTHON) bench/code_intel_qa.py \
			--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) \
			--compare-extra "$$arm" --track-misses || rc=1; \
	done; exit $$rc

# Living documents release replay (bench/living_docs/README.md): the history replay of at
# least three repositories on a private ClickHouse, then the top-3 search replay on its final
# state. It indexes for hours, so it runs only on request; with the fake embedder and LLM in
# the env file it calls no provider. A killed run continues where it stopped. The labels and
# their score follow by hand (bench/living_docs_label.py):
#   make bench-living-docs REPOS="mono=<url> lib=<url> svc=<url>" LOOM_ENV_FILE=<its .env>
bench-living-docs:
	@test -n "$(LOOM_ENV_FILE)" || (echo "LOOM_ENV_FILE must name the private ClickHouse's env file"; exit 1)
	@$(BENCH_PYTHON) bench/living_docs_replay.py --env-file $(LOOM_ENV_FILE) \
		--out $(or $(OUT),/tmp/loom_living_docs) --work $(or $(WORK),/tmp/loom_living_docs_work) \
		$(foreach r,$(REPOS),--repo $(r))
	@$(BENCH_PYTHON) bench/living_docs_search_replay.py \
		--env-file $(LOOM_ENV_FILE) --replay $(or $(OUT),/tmp/loom_living_docs) \
		--seed $(or $(SEED),7) $(if $(CAPTURED),--captured $(CAPTURED))

bench-clickgap-replay:
	@$(BENCH_PYTHON) bench/clickgap_code_replay.py \
		--data $(or $(REPLAY_DATA),/tmp/bench/clickgap_prs.jsonl) \
		--base-url $(or $(LOOM_BASE_URL),http://localhost:7777) \
		--min-pack-hit $(or $(MIN_PACK_HIT),0.8) \
		--min-symbol-coverage $(or $(MIN_SYMBOL_COVERAGE),0.7) \
		--max-mean-tokens $(or $(MAX_MEAN_TOKENS),4000)

# Hygiene: the CI lint job's checks, minus formatting and types (format-check,
# typecheck). Every generated file with a --check (SDK tables, the refusal vectors,
# the SDK's copy of the section split, the plugins' copy of the `loom pr decisions`
# lines, Codex plugin copies, the served skills, the configuration and docs/reference
# tables, the reach manifest, the plugin eval's tool definitions, the
# invisible-character fixture, the stable-op vectors every SDK reads) must match its
# source; regenerate with the script named in the failure.
lint:
	$(PYTHON) -m ruff check server extractor sdk/python tests scripts .claude
	$(PYTHON) scripts/gates/function_length_gate.py
	$(PYTHON) scripts/gates/check_no_secrets.py
	$(PYTHON) scripts/codegen/sdk_py_gen.py --check
	$(PYTHON) scripts/codegen/sdk_py_client_gen.py --check
	$(PYTHON) scripts/codegen/sdk_py_admin_gen.py --check
	$(PYTHON) scripts/codegen/sdk_section_split.py --check
	$(PYTHON) scripts/codegen/sdk_ts_gen.py --check
	$(PYTHON) scripts/codegen/sdk_rb_gen.py --check
	$(PYTHON) scripts/codegen/sdk_rust_gen.py --check
	$(PYTHON) scripts/codegen/sdk_rust_gen.py --fixtures --check
	$(PYTHON) scripts/codegen/sdk_go_gen.py --check
	$(PYTHON) scripts/codegen/refusal_vectors.py --check
	$(PYTHON) scripts/codegen/contract_vectors.py --check
	$(PYTHON) scripts/codegen/pr_lines.py --check
	$(PYTHON) scripts/codegen/agent_plugin_sync.py --check
	$(PYTHON) scripts/codegen/standalone_skills.py --check
	$(PYTHON) scripts/codegen/served_skills.py --check
	$(PYTHON) scripts/codegen/settings_reference.py --check
	$(PYTHON) scripts/codegen/settings_schema.py --check
	$(PYTHON) scripts/codegen/settings_example.py --check
	$(PYTHON) scripts/codegen/docs_reference.py --check
	$(PYTHON) scripts/codegen/op_reach_census.py --check
	$(PYTHON) scripts/codegen/content_census.py --check
	$(PYTHON) scripts/codegen/plugin_eval_tools.py --check
	$(PYTHON) scripts/codegen/invisible_chars.py --check
	$(PYTHON) scripts/codegen/coverage_words.py --check
	$(BIOME) lint frontend/src

# Formatting: ruff (Python), Biome (JS/TS/JSON/CSS), Prettier (Markdown/YAML),
# Taplo (TOML), shfmt (shell). Versions are pinned so a local run and CI agree.
# Each tool's config names what keeps its bytes: test fixtures, generated
# files, migrations, extractor modules (their bytes are the code-index version
# stamp) and prompt Markdown.
BIOME    ?= npx --yes @biomejs/biome@2.5.14
PRETTIER ?= npx --yes prettier@3.9.9
TAPLO    ?= npx --yes @taplo/cli@0.7.0
SHFMT    ?= shfmt
SHELL_SOURCES = git ls-files '*.sh' 'integrations/*/bin/loom-node' ':!tests/fixtures'

format:
	@command -v $(SHFMT) >/dev/null 2>&1 || { echo "missing shfmt; install it (macOS: brew install shfmt, Linux: see https://github.com/mvdan/sh)" >&2; exit 127; }
	$(PYTHON) -m ruff format .
	$(BIOME) format --write .
	$(PRETTIER) --write --log-level warn "**/*.{md,yml,yaml}"
	$(TAPLO) format
	$(SHELL_SOURCES) | xargs $(SHFMT) -w

format-check:
	@command -v $(SHFMT) >/dev/null 2>&1 || { echo "missing shfmt; install it (macOS: brew install shfmt, Linux: see https://github.com/mvdan/sh)" >&2; exit 127; }
	$(PYTHON) -m ruff format --check .
	$(BIOME) format .
	$(PRETTIER) --check --log-level warn "**/*.{md,yml,yaml}"
	$(TAPLO) format --check
	$(SHELL_SOURCES) | xargs $(SHFMT) -d

typecheck: mypy-gate
	$(PYTHON) -m mypy --strict sdk/python/loom

# mypy ratchet gate (the CI `mypy-gate` step). Fails only on NEW type errors
# past the committed baseline, scripts/gates/mypy_baseline.json; `--update` lowers it.
mypy-gate:
	$(PYTHON) scripts/gates/mypy_gate.py

# The chart's alert rules under promtool: renders deploy/helm/loom's rules and runs
# rules/tests/*.test.yaml against them. Needs helm and promtool on PATH.
check-alerts:
	$(PYTHON) -m scripts.gates.alerts_promtool

install:
	pip install -e ".[dev,local-embedder]"

clean: down-all
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true

# The 30 golden PR fixtures through loom: G1 vs
# code.verify_citations at captured_sha and merge sha, affected_locations vs
# code.impact, G4 vs code.coverage_claim, the nine PUSHBACK fixtures as a
# memory.search negative gate on clickgap-public (read-only, auto_touch:false).
# Needs a token naming code-clickhouse, tracker-clickhouse and clickgap-public.
# The fixtures are private: GOLDEN_DIR is a checkout's tests/golden.
#   make bench-clickgap-golden GOLDEN_DIR=/path/clickgap/tests/golden LOOM_BASE_URL=http://127.0.0.1:7973 LOOM_API_KEY_FILE=/path/token
bench-clickgap-golden:
	@test -n "$(GOLDEN_DIR)" || { echo "GOLDEN_DIR is required: a checkout's tests/golden" >&2; exit 2; }
	@$(BENCH_PYTHON) bench/clickgap_golden_replay.py \
		--fixtures $(GOLDEN_DIR) \
		--base $(or $(LOOM_BASE_URL),http://localhost:7777) \
		$(if $(LOOM_API_KEY_FILE),--token-file $(LOOM_API_KEY_FILE),) \
		$(if $(GOLDEN_OUT),--out $(GOLDEN_OUT),) $(if $(GOLDEN_MD),--md $(GOLDEN_MD),)
