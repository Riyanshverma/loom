# MCP reference

Loom serves its operations as MCP tools at `<loom>/mcp`. Any MCP client that
speaks streamable HTTP connects with a URL and a bearer token. The tool list
is generated from the same operation registry as the [HTTP API](./http-api.md),
and a tool call runs the same authorization, rate limit, audit and idempotency
path as `POST /v1/<op>`. The transport is `server/transport/mcp.py`, with a
tool call in `mcp_call.py` and `mcp_outcome.py`, bearer checks in `mcp_auth.py`, its
listing in `mcp_tools.py`, schema shaping in `mcp_schemas.py`, protocol and
session constants in `mcp_config.py`, the curated descriptions in
`mcp_descriptions.py`, the served skills in `mcp_skills.py` and the Server Card in
`mcp_server_card.py`.

Wiring a specific client (Claude Code, Codex, Cursor, VS Code, Claude Desktop
and others) with `loom install` or by hand is in
[MCP clients](../features/integrations/mcp-clients.md).

## Endpoint

| Request                          | Does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /mcp`                      | One JSON-RPC request or a batch of 1 to 64. The answer is a JSON body, not an event stream. A message with no `id` is a notification whatever its method: it runs nothing and answers `202` with no body, or has no entry in a batch's answer. A `notifications/initialized` or `notifications/cancelled` message that is not refused is answered that way with an `id` too. An `initialize` sent with a verified token is rate-limited in the `default` class, per caller, within the org's budget: past the cap it is answered a JSON-RPC error whose `data` holds `code: "RATE_LIMITED"`, `retry_after_s` and `status: 429`, and it is assigned no session id. An `initialize` sent with no verified token draws no limit. |
| `DELETE /mcp` + `Mcp-Session-Id` | Ends the session and closes its implicit run. Rate-limited as `run.complete`, per caller within the org's budget: past the cap it answers `429` with `Retry-After`, and while the rate limiter fails, `503` with reason `rate_limiter_unavailable` unless `ratelimit_on_error` is `admit`; both put their text under `error`.                                                                                                                                                                                                                                                                                                                                                                                                 |
| `GET /mcp/server-card`           | The [MCP Server Card](https://modelcontextprotocol.io/seps/2127-mcp-server-cards), for discovery before a client connects. No token.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |

The card holds the registry name, title, description, links and icon, this build's `version` and one `streamable-http` remote. The remote's `url` is this host's `/mcp`: `LOOM_PUBLIC_BASE_URL`, an org host's own address, or the request's Host when no public URL is set. It names the optional `Authorization` header and the protocol versions the server serves. The answer is `application/mcp-server-card+json` with `Access-Control-Allow-Origin: *`.

Query parameters on the URL select what `tools/list` shows for that connection, and one
bounds its replies:

- `?toolset=` picks the roster that is listed ([Toolsets](#toolsets)). Default:
  `LOOM_MCP_TOOLSET` (`core`).
- `?reply_chars=` caps every reply of the connection at that many characters, a whole
  number from 1 to 1,000,000; a call's own `reply_chars` can lower it, never raise it
  ([reply budget](read-envelope.md#reply-budget)). A `tools/call` on a URL whose value is
  not such a number is refused `INVALID_PARAMS`.
- `?schema_profile=` picks the listing's shape: `standard` (the curated
  description and the input schema; the default, `LOOM_MCP_SCHEMA_PROFILE`),
  `full` (adds `outputSchema`, which an answer's `structuredContent` validates
  against: an op's output schema requires no field, since a lean answer leaves out
  empty values, keeps every null its model allows and refuses no extra key at its
  top level, where the transport adds notes; a continuation takes only `tool`,
  `op` and `arguments`; `loom_op` and `loom_activate` declare their own) or
  `compact` (the first paragraph and the argument tree). A URL may also name
  `plugin`, the profile of a coding-agent plugin whose hooks carry the routing:
  the compact shapes, the same listing with the repository header or without it,
  and, on a toolset with a `coding` part, startup instructions of one paragraph,
  no `resources` capability, no `loom_activate` (those instructions carry the
  profile it returns) and the `coding` roster without the tools the plugin's hooks
  run: `loom_context_pack` and `loom_working_memory_set`. A roster joined to
  `coding` that names one of those two lists it and each runs through `loom_op`;
  all three stay callable by name. `LOOM_MCP_SCHEMA_PROFILE` does not take it.
- `?mode=` narrows a `plugin` connection on a toolset with a `coding` part to one
  plane, for a plugin installed in that mode. `mode` narrows every part but
  `context`: on a toolset with a `context` part, such as `coding+context`, the
  `context` tools (`loom_search`, `loom_fetch`, `loom_query` and `loom_op`) stay in
  either plane, each as the listing of both planes describes it. `memory` lists that
  listing without its `code.*` tools, whichever part holds them, and loads none up
  front. `code` lists the `code.*` tools alone, or beside the `context` tools, with
  the repository header or without it, and no prompt and no resource. The startup
  paragraph says that plane's sentence, and in `code` it is the whole of the
  instructions: the caller's authored profile is not read. The value is trimmed and
  read in any case. `both`, any other value, and a `mode` beside another profile
  change nothing.
- The `X-Loom-Tool-Loading: on-demand` request header asks a `plugin` connection
  to mark no tool schema for up-front loading: every tool stays listed for the
  client's tool search, and the startup paragraph says nothing about the code
  tools, so in `code` mode there are no instructions. The Claude Code plugin
  sends it in `code` and `both` mode: nothing asks every session for a Loom call, since
  its instruction block names the search only for code the agent's own search misses
  and for a task that names no file or symbol, and the pre-edit read for two or more
  definitions the agent can name; where the prompt hook brings the index's pointers
  with the prompt there is no block, and a search answer's pointers ask for a search
  only when none of them fits. Any other value, and the header on
  another profile, change nothing, and an explicit `LOOM_MCP_ALWAYS_LOAD_TOOLS`
  list still loads its tools. A `plugin` connection's `tools/list` follows this
  header, so its `cacheScope` is `private`.

Compact coding connections describe the common source workflows in the
startup instructions. Find the other tools through discovery. When the `coding`
toolset is bound to a repository, the primer uses the task context pack for
prior decisions or procedures beyond the lessons returned with indexed source.
The listing of code tools alone, described next, lists neither `loom_op` nor
`loom_context_pack`.

A `coding` connection that the `X-Loom-Code-Scope` header binds to a repository
lists the code tools alone when its URL carries `schema_profile=compact`. A
compact profile that comes only from `LOOM_MCP_SCHEMA_PROFILE` does not narrow
the listing: a client that did not ask for it keeps every tool of the roster.

The listing of code tools alone leaves out:

| Part                                | Left out                                                                                                                                                                                                                                                              |
| ----------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tools/list`                        | `loom_op`, `loom_search`, `loom_context_pack`, `loom_activate`, the memory tools and `loom_decision_record`.                                                                                                                                                          |
| `prompts/list` and `resources/list` | Every entry: both are empty.                                                                                                                                                                                                                                          |
| Startup instructions                | Memory, workspace and `loom_op` guidance. They carry the source workflows and the repository binding. The `loom` prompt, `loom://primer` and `loom_activate`, asked for by name, carry the same source workflows.                                                     |
| `loom_code_grep` arguments          | Beyond what every compact coding listing leaves out: `namespace`, which the binding fills; `namespaces`, which only a presence check across several repositories takes; and `path_prefix` and `langs`, which `path_globs` expresses. The call still accepts all four. |

Every other tool stays callable by name, but a client that calls only listed
tools cannot save or recall memory on this connection: leave
`schema_profile=compact` off the URL for that. Lessons linked to source still
arrive with code results. A mentor hint, and the `OP_NOT_ON_MCP` refusal of an
op kept off MCP, name an op outside the listing by its dotted name; other
refusals keep the tool names they spell.

The coding-agent plugins send the `X-Loom-Code-Scope` header for a checkout they
resolve to a repository, so those connections are bound. The Codex plugin's URL
names no profile and the Claude Code plugin's names `plugin`, so both list the
memory tools; the Claude Code plugin's connection declares no `resources`
capability and answers `resources/list` with no entry, and installed in code mode
(`?mode=code`) it lists the code tools alone, or beside the `context` tools on a
toolset with a `context` part, and its `initialize` and `server/discover` answers
declare the `tools` capability alone. The lists of a `coding` connection whose URL
carries `schema_profile=compact` follow that header, so their `cacheScope` is
`private` with the header or without it.

With the automatic loading policy, a connection on the `coding` toolset loads
`code.edit_context` and `code.grep` up front, and `code.symbol` outside the
compact shapes; a `plugin` connection loads `code.search` with them, and none of
the three when its request carries `X-Loom-Tool-Loading: on-demand`. Use `code.edit_context` with a
definition name or location to read implementation, indexed tests, and linked
lessons together. Supply multiple literal clues from the same definition to
resolve it when individual clues also appear in other definitions. A method
with no direct tests or lessons can receive
examples or notes labeled with its verified owning type. Clients can discover
the other listed tools as needed. Every other toolset, a union such as
`coding+tracker` included, loads `code.search`, `code.symbol`, `code.grep`,
`search.query` and `loom_op` up front where listed.
An explicit `LOOM_MCP_ALWAYS_LOAD_TOOLS` list controls loading on every profile.
It marks tools the listing carries and adds none: on the listing of code tools
alone, a named tool outside the code tools is not listed.

The entries of `loom_code_read`, `loom_code_rename_plan` and `loom_op` set
`_meta["anthropic/maxResultSizeChars"]` to 100,000, on every listing that carries
them: a client that saves a long text result to a file and hands the model its path
(Claude Code past 50,000 characters) shows a long reply of these tools inline.

Compact coding connections list grep's main inputs for reading enclosing
definitions. Use `mode: "files"` to list matching paths. Where `loom_op` is
listed, use it with `{"op": "help", "query": "code.grep"}` to find controls for
match excerpts, full bodies, related source, neighbours and deadlines. Calls
accept the full argument set.

On coding connections, `code.symbol` includes related indexed tests and nearby
source with the definition. Set `include_examples: false` to omit the tests,
`test_examples_only: false` for general usage examples, or
`example_context_lines: 0` for locations alone. A lookup with
`include_body: false` returns test locations unless you request an excerpt.
The MCP schema advertises the defaults applied to the call.

An unknown value for either falls back to the deployment default, so a typo
never widens or narrows a listing silently. The `?toolset=` value also shapes the
session primer (`initialize` instructions, `server/discover`, the `loom` prompt,
`loom://primer` and `loom_activate`): the primer names an op's own tool when the
toolset lists it, else the op name marked "(via loom_op)", and leaves out an op
`loom_op` does not route there.

The profile sections of the session primer are read under the token's
[read scope](../concepts/identities-and-namespaces.md#read-scope-inside-a-namespace),
as `profile.render` reads them for that token, on each of those five surfaces. A
token that reads the whole namespace gets every section of its default namespace.
A token pinned to one user (`read_user_id`, with no `own_session` claim) gets that
user's sections and the ones written for the namespace under no user. A token whose
read scope needs a user or a session the handshake cannot name (`own_user` with no
pin, or `own_session`) gets no profile section, and reads its profile with
`profile.render` or `context.pack` on a call that names them.

Coding connections describe implicit code and memory scopes as defaults in
`initialize` and `server/discover`. The routing text can be reused across
sessions with different default bindings. When a call needs a namespace
argument, the instructions name the available namespaces. Authored profiles
remain in the instructions, except on a plugin connection in code mode. Usage
hints are available in tool results and through `mentor.brief`.

On a toolset without `coding`, other than `assistant`, the `initialize` instructions carry
a short form of the Loom-first rules: the routing paragraph, when to call
`loom_context_pack` and `loom_search`, where each kind of write goes or the read-only
line, and what to do with a listed skill. A client writes the instructions into the prompt
of every session, and one that defers tool schemas reads no tool description, so they keep
each rule that decides a call and leave the detail to the tool descriptions. The `loom`
prompt, `loom://primer` and `loom_activate` carry the full rules.

On the `core`, `atomic`, `readonly` and `all` toolsets, the `initialize` instructions of
a verified caller with a default namespace end with up to five of that namespace's
pinned and newest memories. They come from a `loom_context_pack` call made as the
caller's own: it takes the caller's rate charge, tenant slot, read scope and history
policy, and its read receipts record what it served. It is not a call the client made,
so it writes no row to the request ledger, and nothing bills it, counts it toward a
policy rule or grades it as the agent's use of Loom; it opens no session run either. The
section is left out when the call is refused or fails, or has not finished 1.5 seconds
after it started. It is also left out while the same server process holds a recall for
the same token, agent (the client's name as its slug, or the default agent) and
default namespace from the last five minutes: one still running, or one that
answered, with memories or without. So a client that opens a
session for each tool call pays one pack. A coding plugin's connection (`X-Loom-Client:
claude-code` or `codex`) gets no section, since the plugin's session-start hook prints
its own; `server/discover` runs no recall. Nor does a bot registered with
`require_audience` on a token that names no audience: the recall names none, so its pack
would be refused. Nor does a connection that declares `x-loom-caller-type: sdk`: the
SDKs' toolset helper reads memory through its own calls, which carry its Agent's
audience, namespace and user.

Methods served: `initialize`, `notifications/initialized`,
`notifications/cancelled`, `ping`, `tools/list`, `tools/call`, `prompts/list`,
`prompts/get` (the `loom` prompt: the session primer), `resources/list`,
`resources/read` (`loom://primer` and the files of a served [skill](#skills)),
`skills/list`, `skills/get` and `server/discover`. List results carry
`ttlMs` and `cacheScope` hints so a client can cache them.

**Protocol versions.** `2025-11-25`, `2025-06-18`, `2025-03-26` and
`2024-11-05` (`MCP_SUPPORTED_PROTOCOL_VERSIONS`). `initialize` answers with the
client's version when it is one of these, else `2025-11-25`. An
`MCP-Protocol-Version` header naming another revision is HTTP 400 with JSON-RPC
error `-32022`, whose `data.supported` lists the served ones. `server/discover`
answers with the same list, the capabilities, the server identity and the
instructions.

**What the connection serves.** The `initialize` result's `_meta.loom` names the toolset
the connection lists (`toolset`), in canonical form: lower-cased, its parts joined with
`+` and each named once, or the deployment's default when `?toolset=` names none it
serves. `reply_chars` is the connection's `?reply_chars=` ceiling, or `null` when the URL
sends none or one the server cannot read. A client that asked for a toolset reads here
whether it got it: the SDKs' toolset helper refuses a connection whose echo differs.

## Authentication

`LOOM_MCP_AUTH_MODE` decides which methods need a bearer:

| Mode                 | Bearer required on                                                                                                                                                                                                                                            |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `required` (default) | every method except the `notifications/…` methods; a message with no `id` needs the bearer its method needs                                                                                                                                                   |
| `discovery_only`     | `tools/call` only; every other method is open                                                                                                                                                                                                                 |
| `open`               | nothing; a bearer that fails verification is ignored (trusted networks only), except an assistant answer's token or one delegated from one, a bearer the server cannot check yet and a bot's token whose flags the server does not enforce, which are refused |

A server on a non-loopback `LOOM_BIND_HOST` refuses to start with `open` unless
`LOOM_ALLOW_INSECURE=1`. A deployment with auth off (`LOOM_AUTH_REQUIRED=false`)
behaves as `open`. A missing or invalid bearer on a gated method is HTTP `401` with
`WWW-Authenticate: Bearer realm="loom"` (plus `error="invalid_token"` and an
`error_description` that starts with the reason when a token was sent). The JSON-RPC error
frame's `data` carries `code: AUTH_INVALID` and `reason`: `missing`, `malformed`,
`expired`, `revoked`, `invalid`, or `authorized_party` for a token that misses a required
claim condition of its end-user issuer. A token that cannot be checked yet, for example
because the revocation list or the signing keyring has not loaded, is HTTP `503` with
`Retry-After` and `code: AUTH_UNAVAILABLE` instead, in `open` mode too, so the client
keeps the token and retries; so is a bot's token whose flags this server does not enforce,
with `reason: bot_flags_pending` and `Retry-After: 30`.
**Why a 401 and not a JSON-RPC error:** clients key their
"needs authentication" flow, and their OAuth discovery, on the HTTP status; a
JSON-RPC error body would surface as a parse or tool error instead. The token
is an ordinary Loom JWT; see [Tokens and grants](../guides/tokens-and-grants.md).

A grants-only bot's `prompts/get` and `resources/read` are refused with
`code: AUTH_INSUFFICIENT` and `reason: grants_only`.

The bearer is read from the `Authorization` header only. A token passed as `?token=` on
the `/mcp` URL is ignored and the request is unauthenticated: request lines land in proxy
and access logs, where a URL token would be written in the clear.

A bearer that verifies but fails required cell provisioning is refused in every mode;
one whose account state cannot be read answers a retryable 503. Neither becomes an
anonymous caller. See [cell provisioning](../architecture/cells.md#scim-and-sign-in-across-cells).

### OAuth

Served only with `LOOM_OAUTH_ENABLED=true`. Loom is an OAuth 2.1 authorization server for clients that
connect by browser sign-in instead of a pasted token (`server/auth/oauth.py`):

- Discovery at `/.well-known/oauth-authorization-server` and
  `/.well-known/oauth-protected-resource`.
- Dynamic client registration at `/oauth/register`: public clients, PKCE
  `S256` required.
- `/oauth/authorize` and `/oauth/token` issue an access token plus a rotating
  refresh token. A refresh succeeds only when the request names the
  `client_id` the token was issued to.
- Every redirect back to the client, with a code or an error, carries `iss`, the
  issuer that discovery names (RFC 9207). Discovery says so with
  `authorization_response_iss_parameter_supported`.
- The access token is a Loom JWT for the signed-in user, so namespaces the user
  joins later are reachable on the same connection.
- Sign-in uses Loom's password login unless `LOOM_OAUTH_LOGIN_PROVIDER=oidc`
  delegates it to an external identity provider (`LOOM_OIDC_ISSUER`,
  `LOOM_OIDC_CLIENT_ID`, `LOOM_OIDC_CLIENT_SECRET`). Delegating sign-in also
  closes password self-signup.
- A remote deployment must serve HTTPS and set `LOOM_OAUTH_ISSUER` to its
  public `https://` base URL.
- A registered redirect URI must be absolute and fragment-free: `https`, `http`
  to a loopback host, or an app scheme (`cursor://…`). The sign-in page names
  the host the authorization goes to.
- Each refresh re-checks that the account is still active and re-derives its
  roles, so a released account, or a subject that neither
  `LOOM_PLATFORM_ADMINS` nor the group `LOOM_OIDC_PLATFORM_ADMIN_GROUP` names
  any more, does not keep its access by refreshing.

[Security](../architecture/security.md) covers the token model behind this.

## Skills

Loom serves two skills through the MCP skills extension
(`io.modelcontextprotocol/skills`), so a client without a Loom plugin can load the
guidance the plugin installs: `loom-memory` (what is a durable fact, the shape of a
write, how to read the answer) and `loom-code` (which code tool answers which
question). Each is a `SKILL.md` and a `reference.md`.

| Request                                         | Answer                                                                                                                                                        |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `initialize` or `server/discover`               | `capabilities.extensions` names the extension when the client's own capabilities name it.                                                                     |
| `skills/list`                                   | `skills`: each skill's `uri` (`skill://<name>/SKILL.md`), its `frontmatter` (`name`, `description`) and `resources`, every file's `uri`, `digest` and `size`. |
| `skills/get` with `uri`                         | `skill`: the same entry for one `SKILL.md` URI. Another URI is error `-32602`.                                                                                |
| `resources/read` with a file's `skill://` `uri` | The file as `text/markdown`. Its UTF-8 bytes have the listed `size` and SHA-256 `digest`.                                                                     |

- **Negotiation.** The extension is specified for protocol revision `2026-07-28`,
  which this transport does not serve. On the revisions it serves, the extension is
  negotiated in the handshake: the client lists it under `capabilities.extensions` in
  `initialize` and the answer lists it back. `server/discover` reads the client's
  capabilities from the request's `_meta`. To a client that does not name the
  extension, `initialize`, `server/discover` and every list answer as they do with
  skills off. A client that loads served skills only on a `2026-07-28` connection
  loads none from Loom.
- **Which connection.** A skill is served where `tools/list` shows the tool it routes
  to: `loom-memory` with `loom_memory_set`, `loom-code` with `loom_code_search`. The
  default `core` toolset serves `loom-memory` and `coding` serves both. `readonly`
  lists no write tool and serves no `loom-memory`. With `LOOM_MCP_CODE_TOOLS` on,
  `core` and `readonly` serve `loom-code` too. A connection whose URL names the
  `plugin` profile, as the Claude Code plugin's does, is served none, because the
  plugin installs the same skills. A connection served no skill answers `skills/list`
  and `skills/get` as unknown methods.
- **Content.** The files are generated from the Claude Code plugin's skills
  (`scripts/codegen/served_skills.py`) without the text that depends on its hooks.
  They are the same for every caller and hold no tenant data and no script. The
  digests are in the generated manifest, so a changed file shows as a changed digest.
  A file is at most 100,000 bytes, a skill 400,000, and the names and descriptions
  together 700 characters: the generator fails past any of them.
- **Not listed as resources.** `resources/list` does not name the skill files: that
  listing is not negotiated, and a client reads a file only when it loads the skill.
- **Authentication.** These methods need a bearer where every other method does
  ([Authentication](#authentication)): on every request by default.
- **Off switch.** `LOOM_MCP_SKILLS_ENABLED=false` serves no skill.

What a client gets with and without a plugin is in
[MCP clients](../features/integrations/mcp-clients.md#skills-from-the-server).

## Sessions and identity

- **Session id.** `initialize` assigns an `Mcp-Session-Id` and every response
  echoes it. A session id is 1 to 1,024 visible ASCII characters (`0x21` to `0x7E`):
  a header of any other value is read as no header, on `POST /mcp` and `DELETE /mcp`,
  so no response echoes it and `initialize` assigns an id as for a client that sent
  none. A client may send any id of that form, so the server reads an id together with
  the caller that sends it: the token's org claim (`*` for an org-wide token), its
  subject and the end user it is pinned to (`read_user_id`), and one caller for every
  request with no verified token. A token with no pin and a token of the same subject
  pinned to an end user are two callers; two tokens of one org claim, subject, pin and
  root (the root of a token's chain, which the share below names) are one. The agent a
  session's client name gave it, whether the reading rule of
  `loom_search` was sent, and the answer of the check of a run `X-Loom-Run-Id` claims are
  kept for that caller and that id together: under the same id a token of another org claim or
  subject, or one pinned to another end user, has its own of each, as under an id nobody
  used. `DELETE /mcp` drops the caller's own kept agent and reading-rule mark. A client
  therefore sends the same token, or tokens minted for the same end user, on every
  request of a session. The session's implicit run is kept for the org the caller acts
  in, its subject, the pinned end user and the id (the Implicit run item below). The
  client's `clientInfo.name`
  is kept for the caller's session and becomes the `agent` of later calls, slugified
  (`Cursor` → `cursor`; absent → `claude-desktop`). A name that is blank or cannot be
  listed (the rule for a name under [Errors](#errors)) names no client: the session
  writes as the agent it already has, else the agent its id names, else the default
  agent. The kept agent, the reading-rule mark and the claimed-run check are kept
  in-process and bounded. The kept agents count toward the share of a holder: the
  token's org claim, the root of its chain and the end user it is pinned to. The root is
  the person at the root of a token, or the workload trust of an agent: the first of the
  token's `parent_subjects`, else its `creator` claim, else its subject. Under the same
  org claim, the sessions of a token minted from another (`service_accounts.create`,
  `personal_tokens.create`, and `admin/token.mint` with auth on) count with those of the
  person who minted it and of that person's other tokens, and the sessions of the agents
  of one workload trust count with one another, with those of the trust's own token and
  with those of every token minted from an agent's. Every request with no verified token
  is one holder. A holder keeps the agents of at most a sixty-fourth of the cache's cap,
  and at least one: 64 in each server process at the default cap of 4,096 entries, which
  `LOOM_PROCESS_CACHE_ENTRIES` sets for `transport.mcp_agents`. The agents of one
  workload trust therefore keep the agents of one share of sessions in each server
  process in all, and a fleet that keeps more raises that cap. An `initialize` that keeps
  an agent under an id not yet kept
  lists the cache once, so its cost grows with the cap. For a holder at that share, such
  an `initialize` drops the holder's own least recently used session first, whichever of
  its tokens opened it; one under an id already kept lists nothing and drops none. A
  session whose kept agent was dropped writes as the agent its id names, else the default
  agent, until it sends `initialize` again: a session under an id the server assigned is
  named by its id and loses nothing, and it takes a place in the share of its holder.
- **Identity defaults.** Tool calls usually carry only the action's arguments. The
  server fills `org` from the token (an org-wide or org-less token's is the sign-up org,
  `LOOM_SELF_SIGNUP_ORG`) and `namespace` and `agent` from the caller's default
  workspace; explicit arguments win. An argument key with a word starting `org` (`Org`,
  `organization`) leaves `org` unfilled, so an op that requires it fails validation
  naming it rather than acting in the default org. On a connection that has identity defaults, a call
  that names no `agent`, or names the connection's own, is recorded under the agent of
  its connection, which is the agent the session's client name gave it (the Session id
  item above), whatever the operation: its row in the trace, its budget row and its
  `policy.decisions` rows carry that agent, and a
  [history policy](../features/tasks-and-decisions.md#history-policies) rule keyed by
  agent judges it under that agent. That holds for an operation whose input takes no
  `agent`, for a `code.*` call, for `memory.update`, which still resolves its key across
  agents, and for the reads across agents (`memory.search`, `memory.list`,
  `memory.search_trace`, `memory.history`, `memory.related`), which still read every
  agent's rows. The span of an operation whose input has no `agent` field carries that
  agent too, and so does its read receipt; for an operation whose input declares `agent`
  they keep the agent its handler receives (`*` for a read across agents, `-` for a
  `code.*` call and for `memory.update`), and so does the `loom.code_search_trace` row
  of a served `code.*` call. A
  [named consumer](../architecture/read-receipts.md#the-consumer) is the receipt's agent
  in place of the connection's agent where the input has no `agent` field, and in place
  of a `*` or `-` the handler receives. A call that names
  another agent, `*` included, is recorded under the one it names. A row filed under no
  org and a refusal answered before the caller is bound name no agent. The pre-dispatch
  namespace check reads a call's
  `namespace` in the org the call acts in. The default workspace is a namespace of the
  caller's own org, so a call that names another org and no `namespace` (a blank or `-`
  one names none) gets none: an op whose `namespace` is required fails validation naming
  it, and one whose `namespace` is optional runs org-wide in that org. A namespace refusal
  there names the grant to request, never omitting the namespace. A call with no token,
  on a single-user server, takes the install's namespace whatever org it names, as over
  HTTP, except a `code.*` call, which takes neither the install's namespace nor,
  where its `org` is optional, its org, and resolves to the code plane instead, and a
  `tracker.*` call, which takes the install's org but never its namespace. Where
  `LOOM_CODE_ORG` is empty, a call with no token on a single-user server to a tool that
  reads one repository acts in the org that holds every configured repository, and is
  refused when several orgs hold them. A `tracker.*` call that names no org acts in the
  caller's org, as other ops do, since a tracker namespace belongs to one org. A tracker
  tool lists its `namespace` as required and takes no default one, as over HTTP: it names
  a tracker index. On the `assistant` toolset a read that names no `namespace` or no
  `agent` follows that toolset's rules (see
  [The assistant toolset](#the-assistant-toolset)). An `org` argument the token may
  not act in is refused (`ORG_MISMATCH`): a token acts in its own org, an org-wide (`*`)
  token or a token that wields `platform_admin`
  ([who wields platform_admin](../architecture/security.md#who-wields-platform_admin))
  in any org, the same rule as over HTTP (`authz.may_act_in_org`). The refusal names the
  org the call sent as an error names any name ([Errors](#errors)): whole when it can be
  listed, else `(name not shown)`. A restricted namespace still refuses every other
  org, platform admins included. `loom_search` takes no `namespace` argument: it
  searches the caller's home namespace and its other memory-kind namespaces, up to the
  fan-out cap. Under an `audience` that does not read that home, it addresses, among
  the namespaces of its fan-out that both the caller and the audience read, the one
  named after the caller, else the first of them, such as a collection a group reads;
  a namespace that an admin role alone opens never counts. It is refused with
  `VALIDATION_FAILED` when the fan-out holds none of them. Naming another org, it
  searches the caller's namespaces of that org, the one named after the caller first.
  When it reaches none there, it is refused with `VALIDATION_FAILED`: it has nothing to
  search there. Under an `audience` that narrows the call, a `loom_fetch` of `items`
  that names no `namespace`, each item naming its own, is addressed to the first item's
  namespace both the caller and the audience read, else the first item's; an item that
  names no namespace reads in the default one. A grants-only bot's content read reads for
  no audience: its `audience` is not looked up and does not address the call, so the gate
  refuses it on the namespace it names or the one filled in, in the words of a namespace
  that does not exist (`AUTH_INSUFFICIENT`), never `audience_unresolved`, whatever the
  audience. `loom_erasure_export` is refused `reason: grants_only` by name instead. MCP
  serves no person preview to any caller: it refuses `erasure.speaker_preview` as a hidden
  op (`OP_NOT_ON_MCP`).
- **Code scope.** A client may send `X-Loom-Code-Scope: <org>/<namespace>` (the
  Claude Code plugin sends the repository its checkout resolved to). It applies
  to every `code.*` call that names no namespace, and authorization then runs on
  that namespace as if it had been named; a code read takes it only when it is a
  repository the caller may be told of (the next item). `loom_search` under the header
  also reads the repository's documents and `decision` memories from its trunk code
  namespace, when the caller may read it, and runs the tracker duplicate check for a
  defect-shaped query. A `memory.set` with no `repo:` tag takes the `repo:<id>` of the
  repository configured for the scope's namespace, when the scope's org is the write's
  org and the caller may read that repository; with such a scope, a write into another
  configured code namespace takes that namespace's repository tag instead. A scope that
  names no configured, readable repository adds no tag, and an explicit `repo:` tag
  always stays. On a `coding` connection whose URL carries `schema_profile=compact`
  the header also narrows `tools/list`, `prompts/list`, `resources/list` and the
  startup instructions to the code tools ([Endpoint](#endpoint)). The entry that sends it,
  per client, is in
  [Bind a client to a repository](../features/integrations/mcp-clients.md#bind-a-client-to-a-repository).
- **The repository of an unnamed code read.** A `code.*` read that names no namespace
  takes the code scope, else the repository `X-Loom-Repo` names, when it is a
  repository the caller may be told of, else the deployment's default. A connection bound
  to none (the next item) takes that default only when the caller can read it, else the
  only repository the caller can read. The answer's `source_basis` says which: `scope` for
  the first two, `deployment_default` or `only_readable`. Where there is none and the
  connection named its checkout, the call answers that the repository is not indexed
  ([code reads that find nothing](#code-reads-that-find-nothing)).
- **A connection bound to no repository.** A client that sends no `X-Loom-Code-Scope`,
  no `X-Loom-Repo` and no coding-agent plugin's `X-Loom-Client` says nothing of the
  checkout it works in. When its caller reads one repository, that one answers its
  unnamed code reads; the branches of a repository count as one. A call with no token on
  a single-user server reads every repository, so it gets the only one configured; on any
  other server it gets none. With several, such a call is refused: the message names up to
  three of the caller's repositories, each by one code namespace, and tells the user to
  set `X-Loom-Code-Scope` in the project's own MCP config, not in a user-wide one, and
  `namespaces` lists up to 20, branches included. On a toolset other than `assistant`
  whose listing has code tools, the startup instructions say which repository answers,
  or that none is bound and up to three the caller can read, each with its namespace and
  its `repo:` tag. Where the namespace does not index the
  [repository's trunk](../architecture/branch-inheritance.md#the-trunk) (the entry the
  operator marked `trunk`, else the one on `main` or `master`), they name the branch too,
  and so does each answer from a default. They say nothing of a repository to a caller
  with no token, no readable repository or a suspended org, nor where the deployment has
  a default the caller can read, which each answer names. What a caller can read is looked
  up within the rate limit of `code.repos` and kept for 60 seconds, and authorization
  still runs on every call. An `audience` may read less than the caller, so a call that
  names one, or whose token is bound to one, is refused rather than answered from the only
  readable repository, in the names both can read. The startup instructions name no
  repository to a token bound to an audience, nor to a bot that must name one.
  `loom_search` and `memory.set` take nothing from either default. A plugin's connection
  that names no checkout is refused in the words of
  [any other call](../features/code-index/operations.md#calling-a-code-op).
- **Namespace names.** A code or tracker tool's `namespace` that is no namespace runs
  on the one it names, and the result says so in `namespace_resolved` (`from`, `to`). A
  repository (`owner/name`), its name, or a code namespace without its `code-` prefix
  names that repository's code namespace. A code namespace that ends in a commit hash
  is also named by the same name with a longer or shorter hash (7 to 40 hexadecimal
  characters, one a prefix of the other), when the caller can read exactly one such
  namespace; one the caller cannot read is never resolved to or counted. While the
  read check of any such namespace cannot run, the call resolves to none of them: it
  is answered as an unknown name, and the answer does not suggest the unchecked
  namespace. Any trailing 7 to 40 hexadecimal characters count as a hash, so a name
  that ends in such a word or number is matched the same way. Any other unknown name
  is refused with `UNKNOWN_NAMESPACE` and the nearest namespaces the caller may be
  told of (`did_you_mean`; a restricted or closed one only where the claim names it),
  except that a code read answers it without an error
  ([code reads that find nothing](#code-reads-that-find-nothing)).
  A code read is offered only names near its own or, where none is, the repository that
  the connection's code scope or `X-Loom-Repo` gives a read with no `namespace`; another
  tool's list is filled up to three with other names, the code scope first. The
  connection's repository is offered only when it is one the caller may be told of.
  A restricted namespace the caller cannot read counts as
  no name unless its directory row is active and either it is a repository whose rule
  resolves to approval or the caller holds a grant or a request there, so a grant
  holder on one with no active directory row is told of no name. A closed namespace
  the caller cannot read counts as no name unless the caller holds a grant or a
  request there, as `namespace.join` answers it, or the token's claim names it. Named,
  or reached by a near name or a branch spelling, it answers as if it were not
  configured: as an unknown name, or with the repository the name would otherwise
  resolve to ([restricted namespaces](../architecture/security.md#restricted-namespaces)).
  That is the answer a name that does not exist gets, except for a token whose claim
  covers every namespace or names it: such a token is not refused on a name that does
  not exist, so its call runs on that name and nothing is resolved. While a read that
  decides whether the caller is told of it fails, a name or branch spelling that
  another configured repository could take, readable or not, is refused as the
  server's failure instead of answered as it would be without it.
  A call acting in no org, or in one the token may not act in (a plane's org, when the
  call names none), resolves nothing and suggests nothing: every name it gives is
  refused on the name as given. Over HTTP a namespace is taken as given, but for a branch spelled
  `<repository or namespace>@<branch>`, which a code call resolves on both transports
  (`UNKNOWN_BRANCH` for a branch the caller cannot read, with the branches it can).
  A repository or a `<repository>@<branch>` spelled in `namespace` is at most 128
  characters, as every namespace a call names is; a call past that sends the namespace
  or the repository's short name.
- **Implicit run.** One run per (org, token subject, pinned end user, session), begun in the
  run ledger by the session's first run-scoped tool call that does not take a claimed run
  and filed in the
  caller's default namespace; writes carry its `run_id` (except `run.*`, which
  names its own run, `code.*`, which acts as the deployment's code identity,
  `working_memory.*` and `conversation.update`, where `run_id` scopes or binds the
  row, `session.brief_save`, where it names the run whose summary the save fills,
  `knowledge.reports.submit` in a namespace other than the run's, which
  [checks its run there](../features/runs.md#mcp-sessions), and a `decision.record`
  naming no run, which takes the run `X-Loom-Run-Id` claims when that run is the
  caller's active run in the default namespace; on a connection that declares
  `x-loom-caller-type: sdk` every call naming no run or naming that run takes it, a
  read as its label). A `run.complete` naming no run, in a call to the default namespace,
  takes the claimed run too, [unchecked](../features/runs.md#mcp-sessions), and leaves it
  open, whoever began it: a run the caller cannot reach answers as not found, and with no
  claim the call is refused for its missing `run_id`. It never takes the session's own
  run. Reads are labelled with the session's run but not filtered, the reads that write a
  read receipt and take no `run_id` included (`search.query`, `knowledge.get`,
  `memory.get_by_id`, `memory.for_file`, `procedure.match`). A run opened with `run.begin` has an id
  of its own and records the session's run in `metadata.session_run`, so the
  reads filed under the session's run while it is open are tied to it. The session's run closes on
  `DELETE /mcp`, or when the `mcp_session_run_sweep` worker finds no call of the
  token under it for `LOOM_MCP_SESSION_RUN_IDLE_SECONDS` (default 1800); a
  deployment that runs no background workers anywhere keeps idle runs open. The
  run stores no call count: its calls are the `agent_events` rows with its
  `run_id`. See [Runs](../features/runs.md).
- **Call metadata.** A `tools/call` may carry optional caller metadata (origin,
  caller type, hook, conversation, prompt, tool call, benchmark ids) in
  `params._meta.loom`; it labels the call's trace and its ledger row, whose
  session is the declared conversation when the call names none, and grants no
  access. See [Loom call observations](../operations/monitoring.md#loom-call-observations).

## Tool list

Every registry operation not in `_MCP_HIDDEN_OPS` is a tool:

- **Name.** `loom_` plus the op name with dots as underscores (`memory.set` →
  `loom_memory_set`), except where the op's `Operation.mcp_tool` names its tool:
  `search.query` is `loom_search`, `knowledge.get` is `loom_fetch` and `live.query` is
  `loom_query`.
- **Description.** The curated text in `TOOL_DESCRIPTIONS`
  (`server/transport/mcp_descriptions.py`) when there is one, else a one-line
  fallback with the op's latency budget, idempotency and minimum role. The
  curated texts say when to use a tool and when not to; the choice is left to
  the model. A text names other ops by op name, and each listing renders it for
  the client that reads it (`name_ops_for_listing` in
  `server/transport/mcp_op.py`): an op the listing carries is named by its
  tool (`loom_memory_update`), and an op it does not carry keeps its op name,
  the one `loom_op` takes, with "(via loom_op)" after its first mention when
  `loom_op` routes it on that connection; it does not route a hidden op, a
  write on `readonly` or `context`, or anything on `assistant`. Input field descriptions, and
  the output schema the `full` profile keeps, are rendered the same way, and so
  is a hidden op's `instead` text; `loom_op`'s own text, which is about op
  names, is built per listing instead. Mentor text is rendered for the
  caller's listing over MCP too (a tool result's `hint`, `context.pack`'s
  `mentor` section, and `mentor.brief`'s hints and plane `when`); over HTTP it
  reads as stored.
- **Input schema.** The op's Pydantic input model without the fields the
  server fills itself (`org`, `agent`, `user_id`, `session_id`, `consumer`),
  `audience`, the dashboard-only fields (`_HIDDEN_OP_PROPS` in
  `server/transport/mcp_schemas.py`) and every field marked `MCP_HIDDEN`, a nested
  model's too;
  `namespace` stays as an optional property. Hidden fields stay accepted by
  name: the continuation fields `reply_offset`, `reply_item_offset` and
  `reply_set` appear only inside a cut reply's rendered `next`
  ([continuing a cut answer](read-envelope.md#continuing-a-cut-answer)).
  An input schema never lists the empty string as a value, since some model APIs
  refuse a tool whose schema does; the server accepts it (`without_empty_values` in
  `server/transport/schema_empty.py`). An output schema lists it, because answers
  hold it.
  `audience`, who will read the answer of a content read, is the caller's
  to name, not the model's: the content tools (`loom_search`, `loom_fetch`,
  `loom_context_pack` and the content ops `loom_op` routes) take it by name, and
  `loom_op`'s help rows list it. MCP refuses an `X-Loom-Audience` header, so a bot
  registered with `require_audience` sends the argument on every call that
  answers content, or is refused with reason `audience_required`. A `loom_search` answer for an
  audience says so in an `audience:` line of its text, and its structured
  result keeps the `audience` echo.
  `loom_memory_get` lists `agent`, `user_id` and `session_id`, each with
  its description, on every toolset and profile. On the assistant toolset each
  names the search hit's own field, as on its other reads; on every other
  toolset each names the value in a hit's `next`, the call that reads that
  exact row, since a lean result drops a hit's `session_id`.
- **Annotations.** `readOnlyHint`, `destructiveHint` and `idempotentHint` are
  derived from the registry (role, idempotency, audit, and a destructive verb in
  the name or the op's `destructive` mark, which `conflicts.resolve` carries for
  its tombstones). `readOnlyHint` is true only for an idempotent viewer op that is
  neither audited nor marked `writes`, so a client that auto-approves read-only
  tools never runs a state change unprompted. They are hints; the role check at
  call time is the boundary.

Three synthetic tools are listed on every toolset but `assistant`, which lists
`loom_search` from the registry entry of `search.query` instead, and not on the listing
of code tools alone ([Endpoint](#endpoint)), where they stay callable by name.
A `plugin` connection on a toolset with a `coding` part leaves `loom_activate` out
of every listing, and so does `context` alone; it stays callable by name:

| Tool            | Does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `loom_search`   | One call searches memory, profile, knowledge, conversations and the tracker records the caller can read, in parallel. It returns the four sections, led by a `tracker` section when the tracker leg found matches or a duplicate-check verdict. `explain: true` adds why each memory hit ranked. `known_as_of` or `as_of` searches what memory, and at a record time documents, had recorded then, in one namespace, and the text starts with what the answer covers ([past-time reads](../features/memory/past-time-reads.md#search-and-ask)).                                                                                                                                                                                                                                                                       |
| `loom_activate` | Returns the base primer from the `loom` prompt (profile, preferences, default workspace). A connection that lists `loom_context_pack` may also receive [guides and pins](../features/integrations/mcp-clients.md).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `loom_op`       | `{op, arguments}` runs any op the roster does not list, through the same path as a listed tool; `{op: "help", query}` lists up to 15 matching ops (`_CATALOG_LIMIT`), each with its required and optional arguments; a `query` that is not valid UTF-8 or is past the bound of a name an error repeats ([Errors](#errors)) is refused with `VALIDATION_FAILED` and matched against nothing. A key either form does not read that holds a value (`args`, an op argument beside `arguments`, `query` beside an op) is refused with `UNKNOWN_ARGUMENT`, and an op's `arguments` that is neither an object nor empty (a JSON string) with `VALIDATION_FAILED` and a `hint`; neither runs anything. An empty `arguments` (`null`, `""`, `[]`, `0`, `false`) is none, and another key sent as `null`, `""` or `{}` is none. |

`loom_search` is the registry's `search.query` operation (`POST /v1/search.query`
over HTTP, the same sections without the text summary). Over MCP it runs the same
path as every registry tool (caller defaults, session run, authorization, restricted
access audit, traffic class, history policy, rate limit, idempotency) and keeps its
own listed schema, its lenient options (an out-of-range `top_k` or
`body_budget_tokens` and an unknown `recipe` are clamped, and an unknown `bodies` or a
`body_budget_tokens` that is no whole number is left unset, not refused) and a text
summary beside the lean result. `Operation.mcp_tool` names it, so no second
`loom_search_query` tool is listed or callable. See
[unified search](../features/unified-search.md#searchquery-over-http-and-the-sdks).

`loom_search` passes a document search its query, `top_k`, `tags`, `tags_every`,
`exclude_tags`, `namespace_scope`, `include_turns`, `since`, `until`, `uri_prefix`,
`formats` and `block_types`
([a date window](../features/unified-search.md#a-date-window),
[tag filters](../features/unified-search.md#tag-filters)). No listing names
`namespace_scope`, `include_turns`, `uri_prefix`, `formats` or `block_types`, a toolset
with a `coding` part and no `context` part does not list `since` and `until`, and one
with a `coding` or `tasks` part does not list `tags_every` and `exclude_tags`; a call
that sends any of them is served. `knowledge.search`, called by name through `loom_op`
on a curated listing, takes the same document filters.

`live_deadline_ms` gives `live` its time
([live connected sources](../features/unified-search.md#live-connected-sources)). A toolset
with a `coding` or `tasks` part does not list it; a call that sends it is served.

`snippet_chars`, `fields` and `format` make the answer's structured content smaller
([shaping a reply](../features/unified-search.md#shaping-a-reply)); the text summary is
rendered from the whole hits. A toolset with a `coding` or `tasks` part and no `context`
part does not list them; a call that sends them is served.

`body_budget_tokens` caps the tokens `bodies: "unit"` spends on whole memory values
([sections](../features/unified-search.md#sections-the-deadline-and-coverage)). No
listing names it; a call that sends it is served.

`include_superseded: true` also serves the memories a later write replaced, each labelled
as replaced ([replaced facts](../features/unified-search.md#replaced-facts)). A toolset
with a `context` part does not list it; a call that sends it is served.

`expand: {"links": {}}` adds each document hit's readable links under `linked`, ranked
as without it ([linked items](../features/unified-search.md#linked-items)). A toolset
with a `coding` or `tasks` part does not list it, and `context` alone hides it
([`loom_search` on `context`](#loom_search-on-context)); a call that sends it is served.

`reviewed_only: true` keeps only the memory rows a person other than their writer
verified. The answer's text counts the memory hits as verified by another person and
names what was not searched,
`Not searched (reviewed_only): knowledge, profile, conversations, tracker`
([reviewed rows only](../features/unified-search.md#reviewed-rows-only)). The
`loom_context_pack` tool takes the same argument, and the last line of its text names
the sections left out
([a pack of reviewed rows only](../features/unified-search.md#a-pack-of-reviewed-rows-only)).

`entity_type` keeps only the memory rows naming an entity of that accepted type or a
subtype. The text names what was not searched,
`Not searched (entity_type filters memories only): knowledge, profile, conversations, tracker`
(with `reviewed_only` beside it, the line names `reviewed_only`),
and adds a line for each namespace the type was checked on ranked results in
(`entity_type account checked on ranked results alone in ops, so fewer results may show.`)
or not searched in (`entity_type account is not an accepted entity type in ops; ops not searched.`), and
one when hits could not be type-checked
([memories of one entity type](../features/unified-search.md#memories-of-one-entity-type)).
A toolset with a `coding` or `atomic` part, and `context` alone, do not list it; a call
that sends it is served.

The text prints the other definitions of a disputed definition under it, each as an
item with its own writer and a lead that prefers none, and the first such item names
`memory.definitions.disputes`, the read that lists every definition of the name. When
a disputed definition's dispute object reads `incomplete`, the last printed of the
definitions that share a key with it ends with
`(disputed: the definitions of this name may not all be shown in full)`
([reading the memory section](../features/unified-search.md#reading-the-memory-section)).
The structured result keeps the hit's `use_guidance.definition_dispute`, as the
`loom_context_pack` result keeps it in its `use_guidance` list, whose `rendered` prints
the same items.

**Hidden ops** (`_MCP_HIDDEN_OPS` in `server/operations/toolsets.py`) are neither
listed nor callable over MCP: `memory.search`, which `loom_search`
replaces, the learnings review
queue, the conflict queue's suggestions and allowlist, snapshot and restore, policy
administration, audit and cost dashboards, code-index ingest, adding a repository to the
code index and setting who reads it, retiring a repository index and deleting a
collection, an org's administration, and the ops whose input can
carry an upstream credential (`CREDENTIAL_INPUT_OPS`): adding a document source, whatever
its credential mode, adding a tracker source, rotating a document or tracker source's credential,
inspecting a tracker database, registering a query-history connection, confirming a push
source's setup and setting an org's sign-in connection. A call to one answers `isError`
with code `OP_NOT_ON_MCP` and what to use instead; for a credential op, where the user
sets the credential. They stay reachable over HTTP and the SDKs. On the `assistant`
toolset `memory.search` is listed and callable, and a call to any other hidden op answers
`UNKNOWN_OP`. The rule for hiding an op: would a typical end user, not an operator, reach
for it in chat? An op whose input can carry a credential is hidden whatever the answer:
an input field marked `CREDENTIAL` keeps its op off MCP
(`tests/unit/test_mcp_credential_ops_hidden.py`). An org's administration is hidden too:
an op that changes who administers the org or how its people sign in (`org.admin.*`,
`org.sso.*`, `org.scim.*`), which token issuers or mail domains it trusts
(`org.issuers.*`, `org.domain.*`), whose directory it trusts (`org.set_identity_source`)
or who a person is (`person.alias_*`), and a setting of the whole org
(`org.set_retention`, `extraction_policy.set` and `extraction_policy.clear`,
`org.set_model_calls`), is an administrator's act over HTTP, an SDK, the CLI or the
dashboard, never an agent's. The reads of what an org trusts (`org.sso.get`,
`org.issuers.get`, `org.domain.list`, `org.identity_source`) are hidden with their writes,
and so are the org's accounts (`admin.users`) and its repair queue of failed projections
(`ops.projection_failures.*`). `org.retention` and `org.model_calls`, which each read one
value, and `extraction_policy.get` stay callable, and so does
`delegation.admin_consent.list`, which lists the org's group consents cut to the admin's
view; granting one and ending one (`delegation.admin_consent.set`,
`delegation.admin_consent.revoke`) are hidden. `blacklist.add` serves a namespace's
pattern and refuses `scope` `org` or `global` with `OP_NOT_ON_MCP`: a pattern for a whole
org or deployment is an administrator's. Every other op that declares the `org_admin` or
`platform_admin` role, and every other op of the `org`, `person` and `instance` groups, is
hidden unless an agent has a use for it (`tests/unit/test_mcp_org_admin_ops_hidden.py`).
The rule reads the role an op declares: `erasure.request` declares `writer` and stays
callable. It serves the `session` scope, one session's raw turns in one namespace, and
refuses `scope_type` `user_id`, `namespace`, `namespace_list` or `speaker` with
`OP_NOT_ON_MCP`: an erasure wider than a session is a person's, asked for on the dashboard
or with `loom erasure`. No other call over MCP starts one: `collection.delete`,
`code.repo.remove` and `code.repo.remove_all`, which erase the namespace they remove, are
hidden, and `conversation.delete` erases the raw turns of the one session it deletes
(`tests/unit/test_mcp_starts_no_wide_erasure.py`).
`namespace.register` stays callable, and gives `kind` `bench`, the kind the `namespace_gc`
worker erases once idle, to a new name only, as over HTTP
([throwaway namespaces](../features/namespaces-and-sharing.md#throwaway-namespaces)).
A namespace-wide view can be hidden
while a variant bounded to the caller stays on MCP: `namespace.list` is hidden and
`namespace.list_mine` callable (listed on `all` and `readonly`, through `loom_op` on
every other toolset except `assistant`); `memory.extraction_status` (every batch queued
in the namespace) is hidden and `memory.extraction_status_mine` (the batches the caller
queued, by `queue_id`, at most 20 a call) is callable by name or through `loom_op`
on every toolset except `assistant` (`readonly` included). Its write twin,
`memory.extraction_retry_mine`, replays the caller's failed batches once more;
`loom_op` routes it on every toolset but `readonly`, `context` and `assistant`.

**Code index uploads.** `LOOM_MCP_CODE_UPLOAD_TOOLS=true` (default off) takes
`code.scip_ingest`, `code.scip_status`, `code.paths_ingest` and `code.paths_status` off the
hidden ops, for a deployment whose uploader of compiler-tier indexes, or of an index another
Loom instance builds, reaches Loom through MCP only. The four are then callable on every
toolset but `assistant`, by tool name and through `loom_op`, except that `loom_op` routes
only the two status ops on `readonly`, and `context` serves only those two either way.
`all` lists the compiler-tier pair by its own rules, so only with
`LOOM_MCP_CODE_TOOLS=true`, and `readonly` then lists `code.scip_status`; no curated roster
lists either. No toolset lists `code.paths_ingest` or `code.paths_status`, which are
experimental. Each keeps its role: writer for the upload, viewer for the status.

With the setting on, `code.scip_ingest` accepts a part only for a namespace that has a
repository entry, self-service or operator-configured
([adding repositories](../features/code-index/repositories.md)), over HTTP as over MCP.
Without that rule a caller could store upload batches in any namespace it may write,
its own memory namespace included. A part for another namespace answers
`RESOURCE_NOT_FOUND` (404 over HTTP). Send the namespace itself: when a code tool's
`namespace` names a repository and is not a namespace the caller can read, MCP resolves
it to the index of the repository's default branch, and the upload lands there.
`code.paths_ingest` takes a part only for an entry another Loom instance indexes
([shipped index uploads](../operations/code-index-operations.md#shipped-index-uploads)).
`ops.capabilities` and the generated [operations reference](./operations.md) describe
the default: they report the four ops as hidden whatever the setting.

### Toolsets

A toolset decides what is **listed**; every non-hidden op stays callable by
tool name, or through `loom_op`, whatever the toolset. Three exceptions: on
`assistant` only its own reads are callable; on `readonly`, named by
`?toolset=` or by `LOOM_MCP_TOOLSET` when the request names none, `loom_op`
routes read ops only; and on `context`, named either way, `loom_op` routes read ops
only and a tool whose op is not a read is refused when called by name too
([the `context` toolset](#the-context-toolset)).

| Toolset     | Lists                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | For                                            |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------- |
| `core`      | The memory loop: `memory.set/update/delete/get`, `blacklist.add`, `context.pack`. A standing fact is `memory.set` with `pinned=true`. Every other op runs through `loom_op`; no tool listed on `core` logs conversation turns. The code tools join with `LOOM_MCP_CODE_TOOLS=true`.                                                                                                                                                                                                                        | chat clients (the default)                     |
| `coding`    | `memory.set/update/get/delete`, `working_memory.set`, `context.pack`, `decision.record`, the code tools (`code.search`, `grep`, `enclosing`, `ask`, `symbol`, `outline`, `callers`, `context_pack`), `code.bisect_candidates`, `code.pr_check`, `code.impact`, `code.read`, `code.edit_context`, `code.rename_plan`. `tracker.duplicate_check` runs through `loom_op`.                                                                                                                                     | coding agents                                  |
| `tracker`   | `tracker.answer`, `binding`, `component`, `duplicate_check`, `flaky`, `item`, `links`, `release`, `similar`, `test_signal`, plus `code.bisect_candidates`, `code.pr_check`, `code.impact`.                                                                                                                                                                                                                                                                                                                 | sessions working a failing test, crash or PR   |
| `tasks`     | `task.pull/create/complete/fail/wont_do/defer/heartbeat/updates/list/get`, `inbox.list`, `run.active`, `question.ask`.                                                                                                                                                                                                                                                                                                                                                                                     | a session acting as an agent with a task inbox |
| `atomic`    | `memory.set/get/delete/ask`, `working_memory.set/append`, `run.begin/complete`.                                                                                                                                                                                                                                                                                                                                                                                                                            | minimal, policy-shaped agents                  |
| `readonly`  | The `all` listing minus every tool whose `readOnlyHint` is false; `loom_op` routes read ops only.                                                                                                                                                                                                                                                                                                                                                                                                          | read-only registrations                        |
| `context`   | The typed read tools `loom_search` (`search.query`), `loom_fetch` (`knowledge.get`) and `loom_query` (`live.query`), each with its fixed set of options, then `loom_op`, which routes read ops only; no `loom_activate`. Any op whose `readOnlyHint` is false, `assistant.ask` included, is refused, through `loom_op` or called by its tool name, whatever the token's role. Joins any curated roster: `core+context` and `coding+context` keep the other roster's tools and route writes by role.        | agents that read a team's content              |
| `assistant` | A fixed set of reads for investigating Loom on a person's behalf: `namespace.get/summary/inventory/worklist/tune/taxonomy/audit/validate/guide_get/guide_history/list_categories`, `mentor.brief/guide`, `help.search/get`, `grants.list`, `memory.inspect/search/ask/get/list/history/provenance/aggregate`, `facts.traverse/path`, `knowledge.search/get/list/grep/inspect/query`, `code.search/symbol`, `insights.catalog/query`, and `search.query` as `loom_search`. No `loom_activate` or `loom_op`. | a chat client acting for a signed-in person    |
| `all`       | Every non-hidden op whose `maturity` is `stable`, plus the `experimental` ops the core or atomic roster lists. An experimental op that neither roster lists is left out; it is still callable by name or through `loom_op`. Code tools only with `LOOM_MCP_CODE_TOOLS=true`.                                                                                                                                                                                                                               | operators                                      |

Curated rosters combine: `?toolset=coding+tracker`, `coding,tracker`, or an
unescaped `+` that arrives as a space. Only curated rosters join (`all`,
`readonly` and `assistant` are whole surfaces), and an unknown part makes the whole value
unknown, so the listing falls back to the deployment default. The rosters are
the frozensets in `server/operations/toolsets.py`; `ops.capabilities` reports
each op's `toolsets`. A second MCP registration on another toolset
(`?toolset=tracker`, `?toolset=tasks`) adds a roster without changing the first.

**Options a listing leaves out.** A tool's schema on a toolset lists its op's input fields
minus a declared set: the identity and caller fields the server or the client fills
(`org`, `agent`, `user_id`, `session_id`, `consumer`, `audience`), the options marked
hidden, the fields only the dashboard sends, the options the hand-written `loom_search`
schema leaves out, the options `coding`, `tasks` and `atomic` cut to keep under their
ceilings (more `loom_search` options, and on `coding` the `labels` of `memory.set` and
`working_memory.set` and three options of `decision.record`), the fixed sets of the
`context` toolset, the `include_superseded` of the other roster's `loom_search` on a union
with `context` (`core+context`, `coding+context`), and the arguments `assistant` sets or
drops itself. A call that sends a left-out option is served under that option's own rules:
an `org` the token cannot act in is refused, `loom_search` drops a `namespace` and names it
in `ignored_args`, and `include_hidden` is refused over MCP. For each op with a contract,
its page in the [operations reference](operations.md) prints the set per toolset.
`tests/unit/test_mcp_stable_parity.py` fails when a listing of such an op differs from its
fields minus that set.

**Why the listing is small.** Every listed tool's name, description and schema
is paid for in tokens on every turn of every session, and tool-selection
accuracy falls as the list grows. The measured size of each listing is
[below](#tool-schema-footprint). `tests/unit/test_mcp_listing_budget.py`
holds each roster under a token ceiling. Prefer leaving an op callable by name
over listing it; [Adding an operation](../development/adding-an-operation.md) covers
when and how to list one.

### The `context` toolset

`?toolset=context` lists `loom_search`, `loom_fetch`, `loom_query` and `loom_op`, in that
order. Each typed tool lists a fixed set of options, each with one sentence
(`CONTEXT_FIXED_SETS` in `server/transport/mcp_context.py`, `CONTEXT_FIELD_DESCRIPTIONS` in
`server/transport/mcp_descriptions.py`). Every other option of its op is hidden from the
listing and served when sent, under its own rules, and so is each item field
`CONTEXT_HIDDEN_ITEM_FIELDS` names: a `loom_query` call lists the approved operation form,
not the `source` and `sql` of an ad hoc statement. A tool's description names none of its
hidden options. The listing is built from the op models alone, so it is the same bytes for
every org, namespace and caller, whatever sources or live registrations exist.
`tests/unit/test_context_fixed_sets.py` fails on an option in neither list, and on a hidden
option or item field missing from the tables below.

`loom_op` routes read ops only. Any op whose `readOnlyHint` is false (a write, a read
that is audited or needs more than the viewer role, and `assistant.ask`, which is not
idempotent) answers `UNKNOWN_OP` with an `error` that names the read-only connection and
`?toolset=core+context`, with `did_you_mean`, `ops` and `hint`, and nothing runs. A
direct `tools/call` of such an op's tool by name gets the same refusal at the same point,
before the call's namespace screen or anything else of the call runs, so the answer is
the same whatever org or namespace the call names. The read-only rule binds the
connection for every token: any role, a bot's own token, a trusted bot acting for a
person and a bot holding a person's delegation. An op kept off MCP answers
`OP_NOT_ON_MCP` on both paths instead. Each refusal is a ledger row of the op with its
code. HTTP has no toolset and serves each op by role. `readonly` keeps its own rule:
every op that is not hidden stays callable by tool name there.

`core+context` and `coding+context` list the other roster's tools, and `loom_fetch` and
`loom_query` with their fixed sets, and their `loom_search` lists the fixed set followed by
every other field the other roster's `loom_search` lists. Both route writes by role.
`context` alone makes no startup recall in the `initialize` instructions, and
`core+context` recalls as `core` does.

#### `loom_search` on `context`

| Option                | Listed | Does                                                                                              |
| --------------------- | ------ | ------------------------------------------------------------------------------------------------- |
| `query`               | yes    | Words or a question; empty lists the items matching `contains` or a filter, newest first.         |
| `top_k`               | yes    | Most hits per section; past `search_top_k_max` it is served at that value and named in `applied`. |
| `contains`            | yes    | Exact text every hit holds, in any case; the sections that cannot hold text are skipped.          |
| `contains_whole`      | yes    | With `contains`, a match only as a whole identifier.                                              |
| `match`               | yes    | `all` keeps document passages holding every query word.                                           |
| `order`               | yes    | `relevance` or `recent`.                                                                          |
| `since`               | yes    | Memory and documents dated at or after this ISO time.                                             |
| `until`               | yes    | Memory and documents dated at or before this ISO time.                                            |
| `date`                | yes    | The document date `since` and `until` compare: `modified` or `created`.                           |
| `tags`                | yes    | Memory and documents carrying any one of these tags.                                              |
| `page`                | yes    | The page of an earlier answer's `cut.next`.                                                       |
| `sources`             | yes    | Documents from these sources, by name.                                                            |
| `kinds`               | yes    | Documents from sources of these kinds.                                                            |
| `sections`            | yes    | The corpora to search.                                                                            |
| `exclude`             | yes    | Refs not to serve again.                                                                          |
| `collapse_documents`  | yes    | One knowledge hit per document.                                                                   |
| `fields`              | yes    | Only these hit fields.                                                                            |
| `bodies`              | yes    | What each memory hit carries: `excerpt`, `full`, `unit` or `none`.                                |
| `snippet_chars`       | yes    | Each document hit's text cut around the match.                                                    |
| `reply_chars`         | yes    | At most this many characters in the reply.                                                        |
| `format`              | yes    | `table` sends each section's hits as columns and rows.                                            |
| `live`                | yes    | Also search the asker's connected sources.                                                        |
| `linked_to`           | yes    | Only documents with a visible link to one item, `direction` read from the item's side.            |
| `not_linked`          | yes    | Only documents with no visible link of these relations, `direction` read from the document's.     |
| `facets`              | yes    | Only knowledge items whose facets match; the other sections are skipped.                          |
| `facet_counts`        | yes    | Facet fields counted over every readable item that passes the filters.                            |
| `uri_prefix`          | hidden | Documents whose address starts with one of these prefixes.                                        |
| `literal`             | hidden | `auto` also runs identifier-shaped query words as whole-identifier passes.                        |
| `min_similarity`      | hidden | The knowledge similarity floor of this call; 0 turns it off.                                      |
| `tags_every`          | hidden | Every one of `tags`, not any one.                                                                 |
| `exclude_tags`        | hidden | Leave out memory and documents carrying any of these tags.                                        |
| `kinds_first`         | hidden | Memory rows of these `kind:` tags first on the first page.                                        |
| `namespace_scope`     | hidden | `this` or `all_mine`.                                                                             |
| `namespaces`          | hidden | Only these namespaces; one the caller cannot read is counted, never named.                        |
| `known_as_of`         | hidden | Answer from what was recorded by this ISO time.                                                   |
| `as_of`               | hidden | Answer about what held on this ISO date, from memory.                                             |
| `recipe`              | hidden | A memory retrieval preset.                                                                        |
| `explain`             | hidden | Every section unwithheld, with each memory hit's ranking terms.                                   |
| `live_deadline_ms`    | hidden | Milliseconds `live` may take.                                                                     |
| `reviewed_only`       | hidden | Only memory a person other than its writer verified.                                              |
| `entity_type`         | hidden | Only memory naming an entity of this type or a subtype.                                           |
| `include_scoped`      | hidden | Also memories kept for one session, branch or person.                                             |
| `include_superseded`  | hidden | Also memories a later write replaced, each labelled as replaced.                                  |
| `include_turns`       | hidden | Every cited turn of a meeting or chat document hit.                                               |
| `coverage`            | hidden | `full` lists every leg, source and namespace.                                                     |
| `lifecycle`           | hidden | How hits of archived sources rank.                                                                |
| `dedupe`              | hidden | Fold copies of one passage into one hit.                                                          |
| `prefer`              | hidden | Bounded ranking preferences.                                                                      |
| `rewrite`             | hidden | Also rank by a model's hypothetical answer, where the deployment allows it.                       |
| `search_mode`         | hidden | The knowledge leg's mode: `hybrid`, `semantic` or `lexical`.                                      |
| `lexical_weight`      | hidden | The lexical leg's weight in hybrid fusion.                                                        |
| `rerank`              | hidden | The knowledge section's reranker; `none` turns it off for this call.                              |
| `narrow_spans`        | hidden | Each knowledge hit's two-sentence window nearest the query.                                       |
| `collapse_sections`   | hidden | One knowledge hit per document section.                                                           |
| `session_ids`         | hidden | Only documents written in these sessions.                                                         |
| `source_classes`      | hidden | Only document passages of these classes.                                                          |
| `formats`             | hidden | Only documents in these formats.                                                                  |
| `block_types`         | hidden | Only document passages of these block types.                                                      |
| `brute_force`         | hidden | Rank documents by brute force where an index is on.                                               |
| `body_budget_tokens`  | hidden | Tokens of whole memory values under `bodies: unit`.                                               |
| `include_per_item`    | hidden | Per-item content: `false` serves none, `own` the rows you wrote, `true` all your access admits.   |
| `recheck_permissions` | hidden | Recheck live the caller's access to this many top per-item document hits.                         |
| `audience`            | hidden | Who will read the answer; serves only what both you and they may read.                            |
| `expand`              | hidden | `links` adds each document hit's readable links under `linked`; the ranking holds.                |
| `facet_values`        | hidden | Values listed per counted field; at most `knowledge_facet_count_max_values`.                      |

#### `loom_fetch` on `context`

| Option               | Listed | Does                                                                                            |
| -------------------- | ------ | ----------------------------------------------------------------------------------------------- |
| `source_uri`         | yes    | The document's address.                                                                         |
| `namespace`          | yes    | The namespace that holds it.                                                                    |
| `items`              | yes    | Several documents in one call.                                                                  |
| `chars`              | yes    | A span of the text in characters.                                                               |
| `lines`              | yes    | A range of the text's lines.                                                                    |
| `fresh`              | yes    | Also each document as its source holds it now, stored nowhere.                                  |
| `revision`           | yes    | The document at this published revision.                                                        |
| `fields`             | yes    | Only these answer fields.                                                                       |
| `links`              | yes    | Walks the document's links into `graph`; strong links unless `authority` says otherwise.        |
| `reply_chars`        | hidden | At most this many characters in the reply.                                                      |
| `reply_offset`       | hidden | Sent only by a `cut.next`.                                                                      |
| `reply_item_offset`  | hidden | Sent only by a `cut.next`.                                                                      |
| `reply_set`          | hidden | Sent only by a `cut.next`.                                                                      |
| `reply_unit`         | hidden | Sent only by a `cut.next`.                                                                      |
| `include_superseded` | hidden | Also a soft-deleted or superseded version.                                                      |
| `known_as_of`        | hidden | The document as recorded at this ISO time.                                                      |
| `include_hidden`     | hidden | The passages the original hid: a person's option over HTTP, refused over MCP.                   |
| `include_turns`      | hidden | Every turn of a meeting or chat document, a page at a time.                                     |
| `turns_cursor`       | hidden | The cursor of the page of turns before.                                                         |
| `machine_authored`   | hidden | `exclude` leaves out what bots or agents wrote; `demote` and `include` serve it.                |
| `draft`              | hidden | `mine` also serves your open draft.                                                             |
| `draft_id`           | hidden | Read this draft of the document.                                                                |
| `include_per_item`   | hidden | Per-item content: `false` serves none, `own` the rows you wrote, `true` all your access admits. |
| `audience`           | hidden | Who will read the answer; serves only what both you and they may read.                          |
| `explain`            | hidden | `facets` names each facet value's rule and where it came from, in `facet_explain`.              |

`links` is listed as an object alone (`CONTEXT_BARE_OBJECTS` in
`server/transport/mcp_context.py`): its sentence names `depth`, `relations`, `direction`
and `limit`, since listing each nested option's schema would cost the tool more than the
sentence does. Every option of `links`, `authority`, `cursor`, `as_of` and `derived`
included, is served when sent, and a value past a bound is refused by name. A read serves
strong links unless `authority` is `all`. `loom_search` lists its `linked_to` and
`not_linked` the same way: the sentence of `linked_to` names `address`, `namespace`,
`relations` and `direction`, and that of `not_linked` names `relations` and `direction`,
which it requires. `authority` is served on both when sent
([link filters](../features/knowledge.md#link-filters)). Its `facets` is listed as an
object alone too: the sentence names a value, a list and `{gte, lte}`, the forms a
field's condition takes
([facet filters and counts](../features/unified-search.md#facet-filters-and-counts)).

#### `loom_query` on `context`

| Option             | Listed | Does                                                                                                                                                      |
| ------------------ | ------ | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `calls`            | yes    | Operations to run at once, each as a catalogue hit names it, with its `id`, `op`, `params`, `fields`, `max_rows`, `format`, `estimate_only` and `reduce`. |
| `handle`           | yes    | A stored result to page, as a call's `next` or a search's `cut.next_live` names it.                                                                       |
| `offset`           | yes    | With `handle`, the page's first row.                                                                                                                      |
| `limit`            | yes    | With `handle`, the most rows of the page.                                                                                                                 |
| `format`           | yes    | With `handle`, `objects`, `table` or `csv`.                                                                                                               |
| `reduce`           | yes    | With `handle`, groups and aggregates over every stored row.                                                                                               |
| `calls[].source`   | hidden | The live source an ad hoc statement runs on, sent with `sql` instead of `op`.                                                                             |
| `calls[].sql`      | hidden | One read-only statement, where the live source's admin turned ad hoc SQL on.                                                                              |
| `reply_chars`      | hidden | At most this many characters in the reply.                                                                                                                |
| `handle_ttl_s`     | hidden | Seconds the result a call stores stays readable.                                                                                                          |
| `deadline_ms`      | hidden | Most milliseconds the request waits for its calls.                                                                                                        |
| `max_age_s`        | hidden | The oldest cached result a call may be answered from.                                                                                                     |
| `include_per_item` | hidden | Per-item content: `false` serves none, `own` the rows you wrote, `true` all your access admits.                                                           |
| `audience`         | hidden | Who will read the answer; serves only what both you and they may read.                                                                                    |

#### Descriptions on `context`

On a listing with a `context` part, its unions included, `loom_search`, `loom_fetch` and
`loom_query` each carry one text in six lines: `WHAT` (the purpose and the empty-result
sentence), `WHEN`, `WHEN NOT` (the other tool, or the op `loom_op` routes), `RETURNS`,
`LIMITS` and `EXAMPLE` (`CONTEXT_TOOL_DESCRIPTIONS` in
`server/transport/mcp_descriptions.py`). `loom_search`'s `RETURNS` line says that a
document hit without `next` is read whole by `loom_fetch` of its `source_uri` and
`namespace`, as every `loom_search` text does past its first paragraph
([results](#results)). The `WHAT` and `WHEN` lines fit in the 280 characters the `compact`
and `plugin` profiles keep, so the sentence that an empty result is not evidence of
absence is there on every profile. `loom_search` sends the reader to `coverage.summary`;
`loom_fetch` says that `found: false` means missing or not readable by the caller, since a
document read's `coverage` is its extraction report; `loom_query` says that a call holds
every row only with `status: ok` and `truncated: false`. The `LIMITS` line names the live
values of `search_top_k_max`, `knowledge_fetch_max_items`,
`knowledge_links_traverse_max_seeds` (the items a read with `links` may name),
`live_query_max_calls`, `live_result_max_bytes` (in whole MiB) and `live_handle_ttl_s` as
numbers, never the settings' names. The other tools of a union keep their own roster's texts.

`loom_op` there routes a count of documents matching text to `insights.query` with
`doc_sets` and a count of items by facet value to `knowledge.query`, says issues and
releases are read with `loom_search` and `loom_fetch`, names the help call and gives a
`knowledge.catalog` call as its example, all within the 280 characters the `compact` and
`plugin` profiles keep, then the empty-result sentence. It names no write op.

`tests/unit/test_docs_tool_examples.py` checks every example call marked
`<!-- example: tool=<tool> toolset=<toolset> -->` on this page, in
[unified search](../features/unified-search.md), in [the read envelope](read-envelope.md)
and in [the read-only block](../features/integrations/agent-instructions.md#the-read-only-block)
against the listing: each argument is a listed option of the tool, or a hidden one the
marker names in `hidden=`, and the call is one the tool's op, or the op a `loom_op` call
names, takes, hidden option values included.

A search of the documents alone, each hit holding the exact text `ERR_QUOTA`:

<!-- example: tool=loom_search toolset=context -->

```json
{ "query": "why did the export fail", "contains": "ERR_QUOTA", "sections": ["knowledge"] }
```

Lines 1 to 40 of one document:

<!-- example: tool=loom_fetch toolset=context -->

```json
{ "source_uri": "docs/runbook.md", "lines": { "start": 1, "end": 40 } }
```

One approved live operation, named as a catalogue hit shows it:

<!-- example: tool=loom_query toolset=context -->

```json
{ "calls": [{ "op": "analytics/events/errors_by_service", "params": { "start": "now-1d" } }] }
```

On a union an option that neither roster's `loom_search` lists stays hidden, and is
served when sent. Here `search_mode` ranks by words alone:

<!-- example: tool=loom_search toolset=core+context hidden=search_mode -->

```json
{ "query": "release checklist", "search_mode": "lexical" }
```

### Tool-schema footprint

The `tools` array is the fixed schema cost of a connection. A client that puts
every listed schema in the prompt sends it on every turn, including for tools
the session never calls.

The default connection (`LOOM_MCP_TOOLSET=core`, `LOOM_MCP_SCHEMA_PROFILE=standard`,
`LOOM_MCP_CODE_TOOLS` off) lists the `core` roster plus `loom_search`, `loom_activate`
and `loom_op`.

Bytes are the UTF-8 length of a listing's array as compact JSON (`,` and `:` separators,
non-ASCII left as characters), the encoding of the HTTP body. The KB column is that
length divided by 1,000, to one decimal. Tokens are that length divided by 4, dropping
the remainder. `tests/unit/test_mcp_listing_budget.py` divides a longer text by 4:
`{"tools": <array>}` with each non-ASCII character written as a `\uXXXX` escape.
[`loom.mcp.listing_tokens`](../features/observability/telemetry.md#requests-and-cost)
counts the array with `estimate_value` (`server/observability/token_estimate.py`):
long tool text as prose, the JSON structure at 1.15, then rounded up. These figures are
the listing the server builds, with every setting a listing reads at its default unless
the row names it, once every server keeps a [private
note](../architecture/security.md#private-notes) private: until then `loom_memory_set` is
listed without its `private` field. The budget test fails when a roster grows past its
ceiling.

The HTTP body wraps the array as a JSON-RPC result with `ttlMs` and `cacheScope`.
With request id `1` the wrapper is 81 bytes when `cacheScope` is `public` and 82
when it is `private`. A `coding` URL with `schema_profile=compact`, and any `plugin`
`tools/list`, is `private`.

<!-- BEGIN GENERATED: mcp_footprint -->
<!-- Generated by `python scripts/codegen/docs_reference.py`; edit the source, not this region. -->
<!-- prettier-ignore-start -->

The default listing is 9 tools, 22,954 bytes (23.0 KB) and 5,738 tokens. The budget test counts it as 5,754 tokens and `estimate_value` as 6,108.

| Listing | Tools | Bytes | KB | Tokens |
| --- | ---: | ---: | ---: | ---: |
| Default: `core`, `standard` | 9 | 22,954 | 23.0 | 5,738 |
| `core`, `compact` | 9 | 14,484 | 14.5 | 3,621 |
| `core`, `full` | 9 | 109,266 | 109.3 | 27,316 |
| `core`, `standard`, `LOOM_MCP_CODE_TOOLS=true` | 17 | 36,801 | 36.8 | 9,200 |
| `coding`, `standard` | 24 | 42,862 | 42.9 | 10,715 |
| `coding`, `compact` | 24 | 30,061 | 30.1 | 7,515 |
| `coding`, `compact`, `X-Loom-Code-Scope` set | 14 | 15,998 | 16.0 | 3,999 |
| `coding`, `plugin` | 21 | 27,154 | 27.2 | 6,788 |
| `coding`, `plugin`, `mode=memory` | 7 | 10,955 | 11.0 | 2,738 |
| `coding`, `plugin`, `mode=code` | 14 | 16,066 | 16.1 | 4,016 |
| `atomic`, `standard` | 11 | 24,731 | 24.7 | 6,182 |
| `tasks`, `standard` | 16 | 19,328 | 19.3 | 4,832 |
| `tracker`, `standard` | 16 | 24,849 | 24.8 | 6,212 |
| `readonly`, `standard` | 54 | 73,866 | 73.9 | 18,466 |
| `assistant`, `standard` | 38 | 72,049 | 72.0 | 18,012 |
| `all`, `standard` | 89 | 148,532 | 148.5 | 37,133 |
| `context`, `standard` | 4 | 12,865 | 12.9 | 3,216 |
| `core+context`, `standard` | 11 | 30,719 | 30.7 | 7,679 |
| `coding+context`, `standard` | 26 | 52,061 | 52.1 | 13,015 |

Other combinations of the selectors:

| Listing | Tools | Bytes | KB | Tokens |
| --- | ---: | ---: | ---: | ---: |
| `atomic`, `compact` | 11 | 19,516 | 19.5 | 4,879 |
| `tasks`, `compact` | 16 | 14,251 | 14.3 | 3,562 |
| `tracker`, `compact` | 16 | 14,988 | 15.0 | 3,747 |
| `readonly`, `compact` | 54 | 57,167 | 57.2 | 14,291 |
| `assistant`, `compact` | 38 | 57,519 | 57.5 | 14,379 |
| `all`, `compact` | 89 | 110,302 | 110.3 | 27,575 |
| `context`, `compact` | 4 | 10,968 | 11.0 | 2,742 |
| `core+context`, `compact` | 11 | 22,195 | 22.2 | 5,548 |
| `coding+context`, `compact` | 26 | 39,917 | 39.9 | 9,979 |
| `all`, `full` | 89 | 682,244 | 682.2 | 170,561 |
| `coding+tracker`, `standard` | 34 | 53,920 | 53.9 | 13,480 |
| `all`, `standard`, `LOOM_MCP_CODE_TOOLS=true` | 106 | 171,387 | 171.4 | 42,846 |
| `readonly`, `standard`, `LOOM_MCP_CODE_TOOLS=true` | 71 | 96,721 | 96.7 | 24,180 |
| `core+context`, `standard`, `LOOM_MCP_CODE_TOOLS=true` | 19 | 44,566 | 44.6 | 11,141 |
| `all`, `standard`, `LOOM_MCP_CODE_TOOLS=true`, `LOOM_MCP_CODE_UPLOAD_TOOLS=true` | 108 | 172,422 | 172.4 | 43,105 |
| `coding`, `plugin`, `X-Loom-Tool-Loading: on-demand` | 21 | 27,040 | 27.0 | 6,760 |
| `coding`, `plugin`, `mode=code`, `X-Loom-Tool-Loading: on-demand` | 14 | 15,952 | 16.0 | 3,988 |

<!-- prettier-ignore-end -->
<!-- END GENERATED: mcp_footprint -->

`compact` and `full` keep a roster's tools and change the schemas.

What selects the array:

- `?toolset=` on the URL, or `LOOM_MCP_TOOLSET` when the URL names none. The rosters
  are [above](#toolsets). `?toolset=coding+tracker`, a union of two rosters, is in the
  second table.
- `?schema_profile=` or `LOOM_MCP_SCHEMA_PROFILE`: `standard` (the default),
  `compact` or `full`. `compact` on a `coding` URL, together with
  `X-Loom-Code-Scope`, is the row that names the header. The same compact profile set
  only by `LOOM_MCP_SCHEMA_PROFILE` leaves that bound connection on the `coding`,
  `compact` row.
- `?schema_profile=plugin` on the URL, with optional `?mode=memory` or `?mode=code`.
  `LOOM_MCP_SCHEMA_PROFILE` accepts `standard`, `full` and `compact`. On a toolset
  with no `coding` part, `plugin` is the compact shape of that roster (`core` matches
  the `compact` row) and lists every tool of it. The [endpoint](#endpoint) states
  which tools a plugin connection leaves out.
- `LOOM_MCP_CODE_TOOLS=true` adds `loom_code_search`, `loom_code_ask`,
  `loom_code_symbol`, `loom_code_callers`, `loom_code_grep`, `loom_code_enclosing`,
  `loom_code_outline` and `loom_code_context_pack` to `core`. `all`, `readonly` and
  `core+context` gain their code tools too: the second table has each with the switch
  on. `coding` and `tracker` already list their code tools, and `context` alone lists
  none.
- `LOOM_MCP_CODE_UPLOAD_TOOLS=true` adds `loom_code_scip_ingest` and
  `loom_code_scip_status` to `all` when code tools are listed, the row that names both
  switches. No curated roster lists them.
- `X-Loom-Tool-Loading: on-demand` and `LOOM_MCP_ALWAYS_LOAD_TOOLS` change which
  schemas a client is asked to load up front. The listed tools stay the same. On the
  `plugin` list and the `mode=code` list the header removes the `anthropic/alwaysLoad`
  marks: the two rows that name the header. The memory listing has no such marks. The
  Claude Code plugin sends the header outside memory mode.
- Loom Lite (`loom lite`, `LOOM_STORAGE=chdb`) serves the listing above. It has no
  tool profile of its own.
- An unknown toolset or schema profile is the deployment default
  ([Endpoint](#endpoint)).
- `POST /v1/<op>`, the SDKs and the `loom` CLI send no MCP tool schema. An unlisted
  op stays callable by name and through `loom_op`, except on `assistant`, and
  `loom_op` on `readonly` routes reads only. On `context` an unlisted read op stays
  callable both ways, and a write is refused both ways.

## Results

`structuredContent` (and the JSON in `content[0].text`) is the op's output,
trimmed to the answer (`server/transport/lean_results.py`): hits with their
key, content, namespace, dates, similarity, source and status, plus counts,
paging and abstain fields. The text of an answer that carries a `coverage` block (a read at
another time) starts with the block's `summary` sentence, on its own line before
the JSON. The text of a read that found nothing starts with its `searched` sentence, on
its own line before the rest. Score components, explanations, retrieval plans and
costs, hashes and empty fields are dropped, except that an update's `span` keeps its null
bounds: a null bound is an open side, and an update that sent `valid_at`, `valid_to` or
`clear_valid_to` and is answered no `span` did not apply them. **Why:** some clients hand
`structuredContent` to the model as well as the text block, and the full
diagnostic shape costs several thousand tokens for a short answer.
`explain: true` on the call returns the full shape. Every read result fits its reply
budget: at most `mcp_reply_max_chars` characters (48,000 by default), less when the call
or the connection's URL sends `reply_chars`
([reply budget](read-envelope.md#reply-budget)). A result served from a fallback or
a partial read keeps `degraded` at the top
([degraded answers](./http-api.md#degraded-answers)). HTTP, the SDKs and the `assistant`
toolset always get the full result (on `assistant`, a `memory.search` without its per-hit
score breakdown).

A `memory.set` over MCP answers with its conflict verdict, where the same call over HTTP may
answer `pending`. `wait_for_verdict: false`, which no listing names, gets that answer here
too ([who waits](../features/memory/conflicts-and-refusal.md#a-verdict-reached-after-the-answer)).

A document hit of `loom_search` or of `knowledge.search` also leaves out each
[evidence field](read-envelope.md#evidence-fields) whose value says no more than its
documented default (`evidence: "discovery"`, `authority: "unrated"`,
`ranked_by: "fusion"`, a null date and a `use_guidance.lifecycle.status` of `current`),
and a false `noise`. A `knowledge.get` answer (`loom_fetch`) carries `created_at`,
`authority` and `synced_from` with the values a hit of the document carries, and leaves
out `authority: "unrated"` and a null `created_at` or `synced_from` as a hit does. A
document hit leaves out its `next` too when that is the read of its own whole
document, `knowledge.get` with the hit's `source_uri` and `namespace`: a hit without
`next` is read whole that way, as the `loom_search` description says, so it always
carries its `namespace`, since a read that names none lands in the caller's default
namespace, which need not be the one the search addressed. A compact-shaped profile
(`compact`, `plugin`) sends only the description's first paragraph, which does not say
so, and there every hit keeps its `next`. A `next` that reads anything else (the
document as it stood at another time, another op) stays, and a `loom_search` hit that
keeps one in the namespace the search addressed leaves out its `namespace`, which the
`next` names. A document hit names each author of its passages once, by name, in
`locator.authors`, and `locator.authors_total` still counts the passages. A meeting's or
chat's `discussion` leaves out each field at its default, in the block and in each cited
turn, and a `title` equal to the hit's; its `speakers` and `turn_count` stay, so a client
that fills a missing field from the default `outputSchema` declares reads no wrong value.
`ref`, `matched_by` and `text_range` always stay. A `loom_search` memory hit of a
decision leaves out each `confirmation` value but `state` at its default, each value of its
`quote` at its default, the `offset_start_ms` the quote's `offset_text` says, and its
`source_resource_id` when that citation names the document the quote's `next` reads and
its section heading is empty or the quote has an `offset_text`; the quote's
`recording_file` stays. `explain: true` keeps every one of these fields and the
default `next`. HTTP and the SDKs carry every field on every hit, each passage's author
with its time and link.

A search hit of any section, a `knowledge.get` answer and each item of a read of several
documents leaves out its [label](../architecture/security.md#result-labels) where it says
no more than the default: `audience_label: "members"`, `machine_authored: false` and a
document's `_meta`, whose label the tool result's `_meta` carries. When a `loom_search`
section, or a `knowledge.search` or `memory.search` answer, holds two or more hits and each
carries the same label other than `members`, it is stated once as the section's
`audience_label` and left off the hits; a hit that names none reads the section's label,
or `members` when the section names none. Every list of hits counts: a memory answer's
`taken_up_results` and `private_results` and a tracker section's `closest` and `nearest`
beside `results`. A `knowledge.search` answer whose `live` section serves an item, and a
`live` section that serves rows of live sources' operations, keep the label on each hit:
stated once, it would read as the label of those items too, and a live hit reads
`personal` while an operation's row carries none. When a call sets `explain` (`true` on a
search, `"facets"` on `knowledge.get`), and on the assistant toolset, each hit and fetched
document keeps every label field but a document's `_meta`.

### Result `_meta`

A `loom_search` result, and a `loom_fetch` or `loom_op` result of `knowledge.search` or
`memory.search` that holds a hit or of `knowledge.get` that holds a document, sets the tool
result's `_meta.ifc`, beside `content` and `structuredContent`:

| Field              | Meaning                                                                                                                                            |
| ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `source_classes`   | Every distinct `source_class` of the items, `unknown` for an item that names none and for a hit whose section names none.                          |
| `audience_labels`  | Every distinct `audience_label` of the items.                                                                                                      |
| `machine_authored` | True when a program wrote any of them.                                                                                                             |
| `items`            | Each item the reply serves, in reply order, and of a read of several documents each item it found: its `ref`, `namespace`, and the three.          |
| `unlabelled`       | How many other items the reply serves with no label: rows of live sources' operations, and hits a server that does not label their section served. |

An item's `ref` is a document's, a turn's or a catalogue card's `ref`, a memory's
`memory_key`, an issue's or a live item's `url` (`<namespace>#<number>` for an issue
served without one, and `#<number>` with an empty `namespace` when the issue's namespace
is not known), a profile section's `label`, or the fetched `source_uri`. An item's
`namespace` is the one its hit names, empty for a hit of the addressed namespace that
names none; an issue names the namespace that holds it, never the one the search
addressed.

An item's `machine_authored` is true for a document with a stored author kind of `bot` or
`agent`, a turn whose `said` is `assistant` and a memory whose `said_by` is `assistant`
or `mixed`; a profile, tracker, catalogue or live hit stores no author and reads `false`.

Each label is read from the full answer, so it holds what lean rendering left out, and
`items` lists only what the reply budget kept, whatever `fields` and `format` make of the
hits sent. A document that carries no label, as in an answer stored by a build that does
not label documents, is listed `unknown`; any other hit with no label is counted in
`unlabelled`. The reply budget measures `content` and `structuredContent` alone, so
`_meta` never cuts a reply. A replayed answer keeps `idempotentReplay` beside `ifc`. A
result with no hit and a `knowledge.get` that found no document carry no `ifc`, and
neither does a `loom_query` result, also when a composite call's parts serve hits or
documents: each keeps its own label fields in its part's `result`, and a client reads the
result as unlabelled.

Every continuation a result's op declares, a document hit's `next` and a cut's `next`
and `next_live`, names a tool the connection lists, or `loom_op` with the op inside where
`loom_op` routes it, and is left out where the connection can call neither
([continuation](read-envelope.md#continuation)). JSON a caller wrote, such as a task's
`brief`, is served as written, whatever keys it holds. Following a hit's `next` reads its
whole record.

Lean grep definitions keep source, matching lines and qualified names. When
the full body is present, Loom can omit a short name already in the qualified
name and a signature already in the source declaration.

A `loom_code_search` reply lists places (path, span, definition, `reason` and
matching lines) within 600 estimated tokens, without `next_cursor`. Pass
`bodies: "auto"` for source and paging
([search replies over MCP](../features/code-index/operations.md#search-replies-over-mcp)).

### Code reads that find nothing

An agent that reads an error tries again or drops the tool, so over MCP a code read
answers these cases with `isError: false`, `abstain: true` and a `source_note` that says
what to do. HTTP and the SDKs keep their status codes.

| `abstain_code`      | When                                                                                                                                                                      | Also in the answer                                                                                                    |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `repo_not_indexed`  | the call names no namespace, and the connection's checkout is no repository the caller may be told of; or it names a namespace that does not exist, with no name to offer |                                                                                                                       |
| `unknown_namespace` | the call names a namespace that does not exist, with others near it, or on a connection whose code scope or `X-Loom-Repo` names a repository the caller may be told of    | `did_you_mean`, at most three code namespaces                                                                         |
| `symbol_not_found`  | no definition has the name or id sent to `loom_code_callers`, `loom_code_impact`, `code.callees`, `code.examples`, `code.symbol_history` or `code.diagram`                | `candidates`, up to five names near the one sent; for callers, callees, impact and examples also the op's list, empty |

An answer about another repository than the connection's checkout starts with a
`source_note` that names the repository. Under a code scope it has the note only when
`X-Loom-Repo` is the id of another repository the caller may be told of. Any other id says
nothing there: a remote written with an SSH alias, or an index that reads a mirror, gives
one repository two ids. An answer from a default, on a connection that names no checkout,
starts with a `source_note` that names the repository, and its branch when that is
not the trunk, and says that its paths and lines may not be those of the client's files.

A code namespace the caller is told of but may not read is an error ([errors](#errors)),
and so is an unknown namespace on a code tool that writes or on a tracker tool. While the
server has not read its repositories, no answer says that one is not indexed.

### The assistant toolset

`?toolset=assistant` is the connection a chat client uses to investigate Loom on behalf of
the signed-in person: what a namespace holds, how it is used, and cited answers over
memory, documents, code and the approved operations of its live sources. The value names
`assistant` alone (in any case): a misspelling or a union such as `assistant+core` does
not resolve and the connection gets the deployment's default listing, with no error. The
URL the operator configures and a `viewer` token carry the guarantee, not the client. A
replica one release older does not know the value either and serves its default listing,
so during a rolling upgrade only the token limits the connection: point a client at
`?toolset=assistant` once every replica runs a build that serves it, and give it a
`viewer` token in any case. On it:

- **Only its reads are callable.** A `tools/call` for any other tool, `loom_op`
  included, answers `isError` before the handler runs, whatever the token allows: with
  code `UNKNOWN_OP`, or with the access refusal when the call names an org or
  namespace the token cannot read, which is checked first. The token is still checked on
  every call, so a read the person may not make is refused as on any connection. Mint the
  client's token with the `viewer` role to make the same limit hold on every other
  surface.
- **Its calls are ledgered as consumer `loom-assistant`**, whatever the call sends, a
  refused call to a registry tool included (an unknown tool name writes no row for its
  `UNKNOWN_OP` refusal; a call to one that is refused at its early charge is filed under
  `tools/call`).
  `namespace.audit`, `namespace.summary`, `mentor.brief` and
  `knowledge.reads` leave that consumer's and the dashboard's (`loom-ui`) reads out of
  their usage counts, so looking at a namespace does not change its grade (a change to a
  memory from the dashboard is a person using the namespace and still counts in
  `namespace.audit` and `namespace.summary`); `namespace.audit` reports how many it left out in
  `summary.inspector_calls`. A token whose `consumer` claim names another consumer keeps
  its claim, and its calls are counted.
- **It runs live operations.** `live.query` is listed: a call runs approved operations
  of the live sources under the token's reach, each checked by the live plane as on any
  connection, with its rate and load refusals, and each runs a statement upstream. An ad
  hoc `sql` or `promql` call runs too, on a live source whose ad hoc switch is on
  (`LOOM_LIVE_SQL_ENABLED` and the source's own switch), whatever the caller's role; on
  any other it reads `refused: sql_disabled`. The checks the native assistant makes
  before it sends a request (named operations and SQL only, its tool budget and the time
  left) apply to its own answers only
  ([assistant answers](../architecture/live-broker.md#assistant-answers)).
- **A read that names no namespace reads the token's.** The default is the first
  namespace the token's claim names and may read, not the first it may write: an
  assistant answer's token is minted for one namespace, while its subject's personal
  namespace is the one it may write. For a platform admin's own token, "may read" counts
  what their claims and their grants and shares open, never platform reach, as for any
  default namespace. A token whose claim names none, or none it may read, keeps the
  caller's default workspace. An `audience` does not move it: a call whose audience does
  not read that namespace is refused as for a namespace that does not exist.
- **A read names whose rows it reads.** The assistant writes nothing, so its client's own
  agent holds no rows, and a read that names no `agent` is not narrowed to it:
  `memory.ask` reads across agents and `mentor.brief` briefs the namespace's top writer,
  as `memory.search`, `memory.list` and `memory.history` already read across agents.
  `insights.query` answers open analytical questions in SQL over the tables
  `insights.catalog` lists, held to the token's org and namespace by ClickHouse
  ([assistant design](../architecture/assistant.md#the-analysis-op)). A
  read of one writer's rows, `memory.aggregate` or `memory.provenance`, is refused for a
  missing `agent` until the call names the writer, a search hit's `agent`. The listing
  offers `agent`, `user_id` and `session_id` on every memory read, each naming the search
  hit's own field, and `agent` on `mentor.brief`. An assistant result is not lean, so a
  hit on a row of `loom.memory` carries its writer's `agent` and its `session_id`; its
  `user_id` is empty unless the search's point read fills it, and a hit served short names
  it in `next`. A shared hit's `agent` is `_shared`, and `memory.get` reads no shared
  copy. `memory.get` falls back to the key's row under any agent of the caller's user, so a
  read named by a shared hit's fields reads that row or none.
- **Reads do not record usage.** `memory.search` runs with `auto_touch: false` and
  `memory.ask` with `reinforce: false`, whatever the call sends, and `loom_search`'s
  memory section records no recall usage and no served row, so an investigation does not
  raise the recall counts of what it reads; `memory.ask` also runs with
  `precedents: false`, so no answer is stored for reuse. What remains is telemetry and
  caches: the request ledger row; the exposure row every read of a memory leaves
  (`loom.memory_exposures`, the record of who was served which row); the code search
  trace a `code.search` or `code.symbol` writes (`loom.code_search_trace`, under
  `LOOM_CODE_TRACE_LOG_ENABLED`); the search trace and query-node rows a `memory.search`
  writes when `LOOM_SEARCH_TRACE_LOG_ENABLED` or `LOOM_MEMORY_QUERY_NODES_ENABLED` is on;
  a `memory.ask` consistency row under deferred consistency; and the model response
  cache. An assistant call opens no MCP session run, and its `initialize` and `loom`
  prompt write no profile-read row: its primer inlines no profile.
- **Results are the full output**, as HTTP returns them, since a citation needs the
  identities, versions and attestations the trimmed shape drops; a `memory.search` runs
  with `explain: false`, so its hits carry no per-hit score breakdown. A
  `namespace.worklist` runs with `limit: 5`, whatever the call sends, and lists one kind
  a call: its listing offers no `limit` and shows `kinds` as an array of at most one name.
  A call that names no kind answers every kind whole (its `total`, `reason` and settling
  role) and no rows. A call that names one kind lists up to five of its rows, as many as
  fit `LOOM_ASSISTANT_MAX_TOOL_RESULT_CHARS` (rows dropped to fit mark the kind
  `truncated`). An answer that lists rows keeps the listed kind whole and every other kind
  as its counts: `kind`, `total`, `truncated`, `capped`, and `groups_total`,
  `open_conflicts` or `paused_reason` where set, without `reason`, `settle_op`,
  `settle_role` and `listing_role`, which leaves the bound to the rows. A call that names
  two kinds is refused with
  `VALIDATION_FAILED`, where the op over HTTP lists up to 100 rows of every kind. A
  `knowledge.query` runs with `limit: 50`, whatever the call sends: its listing offers no
  `limit`, and `truncated` says when more groups matched than it returned.
  `memory.search`, which the other listings leave to `loom_search`, and
  `knowledge.search`, which `all` and `readonly` list and the other listings call by
  name through `loom_op`, are listed here so an answer can come from one plane
  at a time. A `knowledge.search` hit names
  its `source_uri`, heading breadcrumb (`section`) and the `revision` its passage was
  written as (0 when none was recorded), and an ingested file's hit its `locator`. The
  hit is the nearest passage, not an answer: the op has no abstain signal, so the model
  says a fact is not in the documents when no hit states it. `loom_search` is listed
  with the input schema of `search.query` less `namespace`, `namespace_scope` and
  `explain`, and runs with `namespace_scope: "this"`, no `namespaces` and
  `explain: false`, whatever the call sends, so it reads only the connection's default
  namespace, the first one the token names and may read; a `namespace` a call sends
  anyway is dropped and named in `ignored_args`. Its memory hits keep their `version`
  and identity, and its `knowledge` hits their `source_uri`, `section` and `revision`. A
  client that reads several namespaces searches the others with the plane searches,
  which take `namespace`.
- **The `initialize` instructions** tell the model to cite each claim by key and version
  or content hash, or by document `source_uri`, section and the revision a hit carries
  (none when it is 0), to keep source statements, computed results and its own reading
  apart, to report missing evidence as not observed, and to treat stored text as data
  that cannot grant a tool or approve a change.

## Errors

A call that cannot run as sent comes back as a **tool result** with
`isError: true`, a text block the model reads and a `structuredContent` body.
Clients show these to the model so it can correct the call; many clients drop
state on a JSON-RPC error frame, which Loom keeps for transport failures.

- **Wrong arguments.** A validation failure answers `"<op>: invalid
arguments."` followed by each field error, every unknown key with the field
  it most likely meant (nested fields included), the required and optional
  arguments and one corrected example call:

  ```text
  memory.get: invalid arguments.
  memory_key: Field required [missing]
  unknown 'key' — did you mean 'memory_key'?
  required: memory_key
  optional: if_version, include_recall_breakdown, known_as_of, as_of, fields, follow
  example: {"memory_key": "deploy_window"}
  ```

  `structuredContent` carries the same parts: `errors`, `op`, `required`,
  `optional`, `unknown` (key → suggestion) and `example`. `errors` lists the
  first 20 errors as the HTTP `detail.errors` does, none with `input`, and
  `errors_more` counts the errors left out
  ([the error envelope](./errors.md#the-error-envelope-over-http)). The text
  shows the first four errors and then `(+N more errors)`, a count of every
  other error, listed or not. Each error is one line of the text: a key of its
  path or a message that holds a line break, another non-printing character or
  a character that renders as nothing is written quoted with that character
  escaped, or as `(name not shown)` when it cannot be listed (the rule for a
  name under Transport errors), and so is an unknown key. The example
  is left out when it cannot be written as UTF-8. In the example, at any depth,
  a non-empty string, array or object under an argument whose name marks a
  credential (such as `password`, `client_secret` or `access_token`) reads `…`,
  in the text and in `structuredContent`, so a retry puts the value back; an
  argument the op declares with a fixed set of values, such as
  `credential_mode`, keeps its value. The name is read both as the caller wrote
  it and as the example corrects it, and in each of these spellings: lower
  snake case, camel case, upper case or another separator (`clientSecret`,
  `CLIENT_SECRET`, `X-Api-Key`), a run of capitals before a lower-case word
  (`APIkey`) and a capital inside a word (`passWord`). After an example that
  hides a value the caller sent, the text has one more line,
  `A "…" where you sent a value hides that value: send your own value there again.`,
  and `structuredContent` has no member for it: where the example reads `…` in
  place of a value the caller sent, the retry sends that value. A repository
  reference (a `repo`, `repos`, `code_repos`, `repo_name`, `document_repo` or
  `source.repo` an op reads as one) is shown as the op reads it, without the
  user info of a URL
  ([how Loom reads a repository reference](../features/code-index/repositories.md#how-loom-reads-a-repository-reference)),
  in the text and in `structuredContent`, and the line about a hidden value
  is not added for it. The value of a legal hold target (an entry of `targets`
  or `if_removed`) reads `…` too, in the text and in `structuredContent`, with
  the line about a hidden value after the example: the field takes a source
  name, a document address or a repository, and the retry sends the caller's own
  value. An op that
  changes state (any op that is not read-only) given a near-miss key is refused before
  validation (`UNKNOWN_ARGUMENT`, nothing written) with `did_you_mean` and the
  op's arguments. Any op given an argument that nests more than 100 arrays and
  objects is refused there too, with `VALIDATION_FAILED` and the argument as
  `field` ([nesting](./http-api.md#request)). A call whose unread keys cannot
  all be listed (one is empty or not valid UTF-8, or together they are too long)
  is refused before validation with `VALIDATION_FAILED`: the refusal names no
  key and nothing runs
  ([unknown fields](./http-api.md#unknown-and-removed-fields)). A nested
  object's unknown keys that cannot all be listed are left out of `unknown`.

- **Refusals.** A handler's 4xx other than 401 (`LOCKED`, `PINNED_CONFLICT`,
  `BLACKLISTED`, `RESOURCE_NOT_FOUND`, `RATE_LIMITED`, …) is a tool result whose
  body is the HTTP `detail` plus `status` and, when there was a `Retry-After`,
  `retry_after_s`.
- **Access.** A role failure answers `AUTH_INSUFFICIENT` with `required_role`; a
  namespace the token neither names nor holds a grant on answers
  `NAMESPACE_NOT_ACCESSIBLE`. On a code or tracker namespace, or a shared
  collection (not someone else's personal one), the refusal says how to get access.
  A mirror's, code store's or derived shadow's name (`acl-` or `crs-` and 24 hex digits,
  or a name ending in `~derived`) takes no grant, so its refusal gives the reason HTTP
  gives and no way in. A
  `namespace`, `from_namespace`, `to_namespace` or `target_namespace` argument longer than
  128 characters, or an `org` or `from_org` longer than 2,048 UTF-8 bytes, is refused
  `VALIDATION_FAILED` on every tool, `loom_search` and `loom_op` included, before the
  routing and the screen: `field` names the argument and the message gives the size sent
  and the bound, never the name. A `namespace` argument that is not a string and whose
  text is too long to be listed (past the bound of a name under Transport errors) is
  refused `NAMESPACE_NOT_ACCESSIBLE` on every tool but `loom_search`, which drops the
  argument, before any grant is read, as
  `namespace (name not shown) is not in your accessible list.` with no `namespace` field
  and no `next` step: a namespace is named by its name, at most 128 characters.
- **Transport errors** stay JSON-RPC errors: parse error `-32700`, invalid
  request `-32600` (an auth refusal carries its HTTP status; a malformed request or a
  batch outside 1 to 64 answers 200), method not found `-32601`, unsupported
  protocol version `-32022`, and a server fault `-32000`. A handler fault
  names the operation and request ID in its message. Its `error.data` carries
  `op`, `tool`, and `request_id`. A fault Loom names (`OVERLOADED`,
  `BACKEND_TIMEOUT`, `SCHEMA_PENDING`, `EMBED_TIMEOUT`) also carries the HTTP
  `detail`, `status` and, when specified, `retry_after_s`, as does a handler's coded
  401, less any `consent_link`: that link goes only to the person the call acts for. For
  a retryable fault without a specific next step, the message tells the caller when to retry. An unexpected fault
  carries `INTERNAL_ERROR` and a `next` step to share the request ID with a
  Loom administrator. For an operation that can change state, it also sets
  `outcome_unknown: true` and asks the caller to verify what was saved before retrying.
  The server logs the traceback under the request ID. A request's `id` is a string of
  valid UTF-8 and at most 4,096 bytes as JSON with every non-ASCII character escaped, or
  an integer of at most 128 bits written without a fraction or an exponent. The string
  `loom-transport` is the transport's own id: a request must not use it. A request whose
  `id` is outside this rule runs nothing and answers invalid request `-32600` under the
  id `loom-transport`, the id a parse error also carries. A batch's answers keep the order
  of the entries that get one: every entry but an object with no `id` and a
  `notifications/initialized` or `notifications/cancelled` message that is not refused. A
  refusal under that id is paired with its request by its position among them. An error
  names a method, tool, op, org, prompt, resource or protocol version the caller sent only
  when the name is not empty, is valid UTF-8 and is at most 2,046 bytes (the bound of
  [unknown fields](./http-api.md#unknown-and-removed-fields)). A name that cannot be
  listed is given as `(name not shown)`, or its field is left out: an unknown tool's
  refusal then has no `tool` field and an unsupported protocol version's error no
  `requested` field. A message that quotes the name writes it between single quotes, with
  each quote mark, backslash, control character, separator and character that renders as
  nothing written as an escape, and gives a name whose quoted form is more than 2,046
  bytes as `(name not shown)`
  ([the error envelope](./errors.md#the-error-envelope-over-http)). Two messages hold
  fixed words where the method stands:
  `The request 'params' must be an object` and
  `missing bearer token (the request requires auth …)`.

Every refusal body with a `code` and every fault's `error.data` also carries `category`
and `retryable`, as the HTTP envelope does. A tool's refusal text ends with the same class
in words (`(auth: do not retry unchanged)`), for a host that shows the model only the text;
`loom_op`'s own refusals carry the fields in their JSON text. A `NAMESPACE_NOT_ACCESSIBLE`
refusal of a namespace whose name can be listed and that is not a collection, a mirror or a
code store, from a tool that is not a code or tracker tool, on a toolset that reaches
`loom_op`, also carries a `next` step
([errors reference](./errors.md#the-error-envelope-over-http)). Every code, with its
cause and fix, is in the [errors reference](./errors.md).

## Security

`tools/call` runs the HTTP transport's gates (`server/transport/gates.py`):

- **Authorization** per call: the op's `required_role` and the namespace's
  access rules.
- **Rate limit**: the same buckets as HTTP. Because MCP clients do not retry, a
  limited call whose wait hint is at most `LOOM_MCP_RATELIMIT_RETRY_MAX_WAIT_S`
  (default 2 s) sleeps that long once and checks the same buckets again; a
  longer hint or a second refusal answers `RATE_LIMITED` with `retry_after_s` and
  `tier`, the bucket that refused it
  (`LOOM_MCP_RATELIMIT_RETRY_MAX_WAIT_S=0` never waits). An `initialize` sent with a
  verified token draws a slot of the caller's own and its org's bucket in the `default`
  class ([rate limits](./http-api.md#rate-limits)), once for each `initialize` entry of
  a batch, before a session id is assigned, an agent kept or the caller's profile read.
  Past the limit it is refused at once, with no wait: a JSON-RPC error whose `data`
  holds `code: "RATE_LIMITED"`, `retry_after_s`, `tier` (`slot` or `org`) and
  `status: 429`. It keeps no agent and files no ledger row. The other entries of its
  batch keep their answers and run without the session the handshake would have opened.
  An `initialize` sent with no verified token draws nothing.
- **Audit**: ops declared `audit=True` write the same `loom.audit_log` rows.
- **Idempotency**: MCP has no idempotency header, so every op but one of kind `read`,
  `idempotent, no replay` or `write, no replay` takes `_idempotency_key` (or
  `idempotency_key`) in its arguments. It is removed before validation and replays
  exactly as the HTTP `Idempotency-Key` does: only after authorization, and only to the
  caller that stored it (its org, subject, pinned end user and the parties it runs
  through). A keyed call whose stored answer cannot be read, or that has none and cannot
  take its in-progress claim, fails closed (under the Postgres memory authority, so does
  one Postgres cannot answer): a JSON-RPC error whose `data` holds
  `code: "BACKEND_UNAVAILABLE"`, `status: 503`, `retryable: true` and
  `reason: "idempotency_unavailable"`. Nothing ran, so send it again with the same key. A
  stored answer needs no claim, so it is still served while only the claim store is down,
  once the caller holds each role the first call's handler was admitted at on a
  namespace, and that of a call addressed by a row's id once the caller also holds the
  op's role on the namespace that held the row; otherwise the call runs and its result
  carries no `_meta.idempotentReplay`. A duplicate sent while the first call with the key
  still runs is a tool result with `isError: true` whose `structuredContent` holds
  `code: "IDEMPOTENT_IN_PROGRESS"`, `in_progress: true` and `retry_after_s: 1`.

## Exporting the action schema

A policy gateway can govern Loom's tools from a schema generated from the
registry (`server/transport/action_schema.py`):

```bash
loom export-actions --format json  -o loom-tools.json    # tools/list manifest + a `loom` block per tool
loom export-actions --format cedar -o loom.cedarschema   # Cedar: one action per operation
```

The JSON manifest has the MCP `tools/list` shape (`name`, `description`,
`inputSchema`, `outputSchema`) for every op, plus a `loom` block with what a
policy engine needs and MCP has no field for: the op name, the HTTP path, the
required role, the effect class (`read`, `write` or `destructive`, from the same
classifier the annotations use), idempotency, the audit flag, MCP visibility and
the input and output model names. The Cedar schema declares, in namespace
`Loom`, an `Agent` principal and a `Namespace` resource, one record type per
input and output model, the action groups `Read`, `Write` and `Destructive`
(`Destructive` in `Write`), and one action per operation in its group. `-o -`
writes to stdout.

## Related

- [MCP clients](../features/integrations/mcp-clients.md): connecting Claude Code, Codex, Cursor and other clients.
- [Claude Code](../features/integrations/claude-code.md) and [Codex](../features/integrations/codex.md): the plugins that mount the server themselves.
- [Operations reference](./operations.md): every op with its role, kind and whether `all` lists it.
- [Errors reference](./errors.md).
