---
paths:
  - "server/**/api/**"
  - "server/operations/**"
  - "server/transport/**"
  - "sdk/**"
  - "server/auth/**"
  - "server/observability/budgets.py"
---

# Wire operations, transports and auth

- `server/operations/base.py` defines `Operation`, `Role` and `grant_rank`; `server/transport/mcp_primer.py` renders the primer and answers `prompts/*` / `resources/*`; `server/observability/budgets.py::effective_budget_ms` resolves each op's latency budget (runtime and per-consumer overrides).
- Nothing below `server/transport/` imports it (`tests/unit/test_transport_layering.py`), and `package_contract_allowlist.txt` only shrinks: fix the import, never add an exception.
- Models in `server/<domain>/api/models_<group>.py` import no handler; the `Operation` and its `OPERATIONS` entry live in `ops_<group>.py`. `server/operations/registry.py` imports each list, and the handler in `server/<domain>/app/` imports its models at module top. Transports discover ops from the registry; a change that edits transport code to add an op is in the wrong place.
- After any op or field change: `python -m scripts.codegen.<gen>` for `sdk_py_gen`, `sdk_py_client_gen`, `sdk_ts_gen`, `sdk_rb_gen`, `sdk_rust_gen`, `sdk_rust_gen --fixtures`, `sdk_go_gen`, `docs_reference`, `contract_vectors`, `op_reach_census`, `plugin_eval_tools`, then `LOOM_UPDATE_SNAPSHOT=1 python -m pytest tests/unit/test_sdk_surface_contract.py` for the SDK surface snapshot. Generated SDK files are never edited by hand.
- `tests/unit/test_sdk_py_field_census.py` fails when an op that a hand-written method under `sdk/python/loom/` posts gains an input field no such method can send. Give the method a keyword-only parameter that sends the field when set, or, when the method leaves the field to `agent.client`, add the row the failure prints to `tests/unit/sdk_py_field_census.json`; delete a row the failure names as gone.
- Whether an agent's `memory.set` carries `pinned=true` is the model's judgement from the tool and field descriptions (`server/transport/mcp_descriptions.py`, the input model), not a pattern match: change the wording, not a regex.
- A field description is what a model reads when it calls the tool: one sentence on what the value does, its unit and its default.
- A list of an op input, or of a route's declared body, whose items can be refused states `max_length` or `Field(fail_fast=True)`; an object of typed keys or values, a set, a frozenset and a variable tuple always state `Field(fail_fast=True)`; and a model that refuses unknown keys, nested or a route's body itself, is a `ClosedModel` (`server/core/input_bounds.py`). `tests/unit/test_op_input_error_bound.py` is the check: it walks both and holds the most errors each can build at `ERRORS_BUILT_MAX`.
- The default MCP `tools/list` has a token ceiling (`test_mcp_listing_budget.py`); a new tool joins the default listing only when an agent needs it without asking.
- Auth fails closed and runs first: a revocation list not yet loaded, a missing grant or an unverifiable token refuses; an admin gate reads the effective auth mode, not a default; the idempotency replay is scoped to the caller and checked after auth.
- `tests/unit/test_session_content_senders.py` checks the sends its census (`tests/unit/session_content_senders.py`) finds against `tests/unit/session_content_senders.json`, so adding or changing a send, a file the JSON pins, or an op's `session_content` mark can fail it. Review what every send the edit reaches now carries, body builders in other files included. Session content no agent chose (a prompt, transcript, files or a figure derived from them) goes only to an op marked `session_content` (`server/operations/base.py`; every call of it then needs session protection) or in one of an op's `session_content_fields`, or is not sent. Every send the census finds to an op not marked `session_content` has an entry whose reason holds (a forwarder: `delivery`, saying which scanned sends build what it forwards), and its file and its body builders' files are pinned. Update the JSON, or the census for an error it raises or a new automatic sender outside its roots, in the same PR.
- A removed field is served and named in `ignored_args`; the PR body's changelog entry names it.
- An op with a `contract` changes additively; a break raises `contract` by one, with a released row in `server/operations/deprecations.py` and a Backward Incompatible Change entry naming the op (`tests/unit/test_stable_op_contracts.py`).
- A new output field holding text or rows a document, memory, record, code file or upstream wrote is `Annotated[..., CONTENT]` (`server/operations/content.py`); any other string-like output field matches a name rule or gets a reason in `server/operations/content_census.py` (`tests/unit/test_op_content_fields.py`).
- Guide: [adding-an-operation](../../docs/development/adding-an-operation.md).
