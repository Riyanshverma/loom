# HTTP API reference

Every Loom operation is one HTTP endpoint, `POST /v1/<operation>`, generated
from the operation registry in `server/operations/`
(`server/transport/http.py`, `build_router`). The
[Python](./python-sdk.md) and [TypeScript](./typescript-sdk.md) SDKs and the
[MCP transport](./mcp.md) wrap the same surface and run the same gates, so any
stack can reach all of Loom with HTTP and JSON. The list of operations is the
generated [operations reference](./operations.md).

Every server also serves its API reference in the browser, without a token:
`<server>/docs` (Swagger UI) and `<server>/redoc` list every operation with its request
and response schema, and `<server>/v1/api/openapi.json` is the OpenAPI document behind
them. The spec declares no authentication scheme, so the Swagger page has no token field:
its **Try it out** runs calls only on a server with auth off (the stock local stack). With
auth on, call the API with `curl`, an SDK or MCP.

## Routes

### Operations and discovery

| Method and path                                | Auth            | What it is                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ---------------------------------------------- | --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /v1/<operation>`                         | bearer          | One registry operation (`memory.set`, `memory.search`, `code.search`, `tracker.item`, …). The body is the op's input model; a 200 carries its output model.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `GET /v1/operations`                           | none            | Every op: `name`, `path`, `mcp_tool`, `idempotent`, `replays`, `budget_p99_ms`, `shape_budgets_p99_ms`, `required_role`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `GET /v1/api/openapi.json`                     | none            | An OpenAPI document with the input and output JSON Schema of every op, pinned to `v1` for code generation.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `GET /openapi.json`, `GET /docs`, `GET /redoc` | none            | The framework's own unversioned copy of the same OpenAPI document and its two browsable renderings. Pin code generation to `/v1/api/openapi.json` instead.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `POST /v1/ops.capabilities`                    | bearer (viewer) | The deployment's catalogue: `build_commit`, `schema_version`, `consumer_field` and, per op, `required_role`, `budget_p99_ms`, `shape_budgets_p99_ms`, `held_budget_ms`, `held_shape_budgets_ms`, `idempotent`, `replays`, `audit`, `request_fields`, `response_fields`, `mcp_tier`, `toolsets`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `GET /v1/whoami`                               | bearer          | The verified token: `subject`, `org`, `namespaces`, `roles` (as minted, but each at viewer on a token whose `bot_flags` claim sets `read_only`), `wielded_roles` (the flat roles the checks count for a call sent with the request's headers: `roles` with a `platform_admin` the call does not [wield](../architecture/security.md#who-wields-platform_admin) counted as `writer`, and a call acting for a subject wields no `platform_admin`; a token with `ns_roles` acts by those; the `/v1/admin` routes refuse a call acting for a subject whatever `wielded_roles` lists), `ns_roles` (on a token scoped per namespace: namespace → role, read as `roles` is; the gate caps each at a grant the subject holds there), `saves_to` (where a call that names no namespace saves, when the token records one), `is_service_account`, `delegated` (the token carries a `creator` and acts within that account's live grants), `reads_org` (the gate admits that call in the token's own org past its claim and grants: an org or platform admin's own reach, or a flat `*` claim), `kid`, `exp`, `iat`; `{"authenticated": false}` without one. |

When the token [limits reads](../concepts/identities-and-namespaces.md#read-scope-inside-a-namespace)
to one user or session, `GET /v1/whoami` also returns `read_scope` (`own_user` or
`own_session`) and `read_user_pinned`. If `read_user_pinned` is true, omit `user_id`
on reads and the server supplies it. The response leaves out the pinned ID.
For `own_session`, supply a `session_id` as well.

`GET /v1/whoami` also returns `effective_subject` and `impersonated_by`: the subject a
call sent with the request's `X-Loom-On-Behalf-Of` runs as, and the trusted caller acting
for it. `impersonated_by` is `""` when the header is ignored, as it is from a bearer outside
`LOOM_TRUSTED_CALLERS`, and an end-user token reports the service that signed it, with or
without the header. A server that predates them returns neither.

A trusted caller that sends the header also gets `acted_for_active`: whether a call for
that subject passes the acted-for check, false for a subject revoked outright, deprovisioned
or an ended bot. A check that cannot be read answers 503 `AUTH_UNAVAILABLE`. With
`?ceiling_access=true` a trusted caller also gets `ceiling_access`, one
`{"namespace", "open", "granted"}` for each namespace of its own `ns_roles` (`*` aside, at
most 100, in name order): `open` when `everyone` holds a grant there or on a collection
above it, or the public principal holds one there; `granted` when a person or a group holds
a live grant there or on a collection above it. A restricted namespace is listed only where
the caller holds a live direct grant that admits it, and is never `open`. It names no
grantee and describes the caller's own token, never the subject it acts for; each such
request reads the grants once, and a read that fails answers 503. Any other bearer gets
neither key, and a server that predates them returns neither
([chat app identity](../architecture/security.md#chat-app-identity)).

`GET /v1/whoami` also returns `bot_flags`, whether every replica enforces bot flags
(`pending` or `enforced`, as `ops.capabilities` reports it), and never the token's claim of
the same name, and `write_labels`, whether a write is labelled with the namespaces its
caller read ([labels](../architecture/labels.md); `pending` or `enforced`, as
`ops.capabilities` reports it). A bot's token (an `sa:` subject) gets `flags` too, the
flags the token carries in the shape `/v1/admin/bots.list` lists them: `read_only`, `grants_only`,
`grants_only_max_role` (`viewer` or `writer`), `acting_for` (`attribution` or `strict`),
`require_audience`, `companion_writer`, `declares_derivation`, `isolates_contexts` and
`unknown`. A bot token with a flag this server does not enforce, or
a flag name or value it cannot read, is answered 503 `AUTH_UNAVAILABLE` with
`reason: bot_flags_pending` and `Retry-After: 30`, here and on every route, so `unknown` is
always empty in a whoami answer. A SCIM route answers it in SCIM's error form, a 503 whose
`detail` names the flags, with the same `Retry-After`.
`act` and `acting_for_mode` say who acts in a call sent with this request and how, as the
op endpoint resolves the token and `X-Loom-On-Behalf-Of`: `""` and `own` for a caller
reading as itself; for a delegation token the bot that holds it and reads as the person in
`subject` (`sa:<bot>`) and `delegated`; for a call that acts for a subject the trusted
caller (`impersonated_by`) and `strict` (the call reads only what that subject may read,
within the caller's roles) or `attribution`. `ceiling`, for a bot's token or one acting
strictly that carries namespace roles, lists those roles, which bound every call
(`[{"namespace", "role"}]`). `holds_own_grant`, for a trusted caller acting for a subject,
says whether that subject holds a grant of its own (not through a group, `everyone` or a
public grant) of at least viewer on a namespace of the caller's token, or on a collection
above one; null when it cannot be read. A delegation token also gets `delegation_id`, the consent it
reads under, and `consent_expires_at`, when that consent ends (null for a token minted
without it). From `auth_delegation_renew_notice_days` before that end it also gets
`renewal_link`, a page where the person extends the consent
([bots that read as a person](../architecture/delegation.md#renewal)).
`private_notes` says whether the caller can keep a note private, with `private: true` on
`memory.set` or `memory.pin` ([private notes](../architecture/security.md#private-notes)):
`available`, and when that is false `why` (`no_person`, `no_reach`, `no_sign_in`, or
`rollout` while a server of an earlier release may still answer) and `fix`, what is missing
and the step to take. It is null when a read it needs fails, and a server that predates it
does not return it.
`sender_constrained` is true for a token bound to a proof key (its `cnf.jkt` claim), which
is served only with `Authorization: DPoP` and a proof of that key
([tokens bound to the bot's key](../operations/sso.md#tokens-bound-to-the-bots-key-dpop)).

The whoami answer is a [stable route](./operations.md#stable-contracts) at contract 1: a
field it answers is neither removed nor retyped without a new contract number.

### Health and keys

| Method and path                            | Auth | What it is                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ------------------------------------------ | ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /v1/health`                           | none | The status and alerting answer: 200 when this process's ClickHouse ping answers, 503 when it does not: a full pool fails it too, and so does a ping that waits past `LOOM_READINESS_CHECK_TIMEOUT_S` (2 s), so a store that stops answering shows within that bound. The body carries subsystem state and the problem list. `?include=workers,langfuse,events,embedding_cache,llm_cache,otel,mirrors,postgres,capacity` adds per-subsystem checks; `capacity` answers only an unscoped platform admin, and `capacity_org` with `capacity_namespace` observes one scope ([capacity observations](../architecture/cells.md#capacity-observations)).                                                                                                                                                                                                                   |
| `GET /v1/health/live`                      | none | Liveness: the process is up and its event loop answers. No ClickHouse call, so a ClickHouse outage or a full pool restarts no healthy replica.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `GET /v1/health/ready`                     | none | Readiness: 200 only when every required check passes, 503 with the failing checks otherwise. ClickHouse and the migrations are startup gates, read until they first pass, so a ClickHouse outage keeps a started replica in rotation until, with auth required, the revocation snapshot or the signing keyring is older than `LOOM_JWT_REVOCATION_MAX_STALE_SECONDS`; then every replica answers 503. A check listed with `required: false` is reported and never turns the answer 503. `keeper` is one: it names a lost ClickHouse Keeper, which the ClickHouse ping does not need, takes no replica out of rotation itself, and answers a probe from its last answer, read again behind the probe, unless that answer is more than 60 s past its 5 s cache time ([when a dependency is down](../architecture/failure-and-recovery.md#when-a-dependency-is-down)). |
| `GET /v1/health/deployment`                | none | The deployment id this process verified at boot (`""` before then), held in memory: it reads no store, so `loom cell prepare` and a cell's attach can check which deployment a host reaches ([preparing a cell](../architecture/cells.md#preparing-a-cell)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `GET /v1/.well-known/jwks.json`            | none | The public keys of the keyring's RS256 signing keys; `{"keys": []}` while every key is HS256.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `GET /v1/.well-known/openid-configuration` | none | The OIDC discovery document of the issuer of the identity tokens Loom signs for an inference gateway (`LOOM_INFERENCE_TOKEN_AUDIENCE`); 404 while it signs none.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

The health body, its problem codes and which probe reads which path are in
[Monitoring](../operations/monitoring.md#health-checks).

`?include=events` adds `events`, the answering process's own counts: `agent_events`
(the ledger's queue depth and the rows it lost), `stream` (the same for the events
stream) and `audit`, the
[audit rows](../features/observability/audit.md#limits-and-failure-modes) the process
could not write since it started (a fail-open write whose insert raised, a
`memory.set` receipt that was not acknowledged), as `dropped` (the total) and
`by_event_type` (a count per event type; `{}` while none raised).

### Streams and downloads

These routes take a file's bytes, or answer a file or a stream, where an op takes and
answers JSON, so none is a registry op. Two are `GET`-shaped because a browser or an
event-stream client needs a plain URL rather than a JSON body.

| Method and path                       | Auth                 | What it is                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ------------------------------------- | -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /v1/knowledge.download`          | bearer (viewer)      | `?org=&namespace=&source_uri=` (plus `inline=true` for an inline `Content-Disposition`) streams a knowledge document's original upload, or its stored text as Markdown when no original was kept; `X-Loom-Download-Source: blob\|text` says which.                                                                                                                                                                                                                                            |
| `GET /v1/task/watch`                  | bearer               | Server-sent events over the task inbox: a wake-up hint that an inbox (`inbox=`) or a task you posted (`posted_by_me=1`) moved. Reconnect with `Last-Event-ID` to resume; bounded by `max_seconds` (≤ 600).                                                                                                                                                                                                                                                                                    |
| `POST /v1/knowledge.upload`           | bearer (writer)      | `?org=&namespace=&filename=` (plus `content_type=` and `sha256=`) with the file as the raw body stores it for `knowledge.ingest`: a 201 carries the `upload_id`, `sha256`, `size`, `format` and `expires_at`. A body over `LOOM_KNOWLEDGE_UPLOAD_MAX_BYTES` answers 413, a legacy Office file name 415 `UNSUPPORTED_FILE`, and bytes that do not hash to the `sha256` sent 422 `CHECKSUM_MISMATCH` ([ingesting files](../features/knowledge.md#ingesting-files)).                             |
| `POST /v1/compliance/pack`            | bearer (`org_admin`) | Streams one org's evidence pack as a zip. The body is the `stream.body` of the plan `compliance.export` answers, and the caller is an org admin of that org or a platform admin. A window or an estimated size past its limit answers 422, a second export of the org while one streams 409 with `reason: export_running`, and a section or an audit key that cannot be read 503 with `reason: evidence_unavailable` ([evidence pack](../features/observability/evidence-pack.md#exporting)). |
| `POST /v1/assistant/chat/completions` | bearer (viewer)      | One answer from the assistant, as an OpenAI-compatible chat. The body holds `messages`, `stream` and the answer's options in `loom`; `X-Loom-Namespace` names the namespace, the token's default one when absent. With `stream: true` the answer arrives as chat-completion chunks in server-sent events, otherwise whole. 503 `ASSISTANT_UNAVAILABLE` while `LOOM_ASSISTANT_ENABLED` is off ([assistant](../architecture/assistant.md#surfaces)).                                            |

See [Task inbox](../features/tasks-and-decisions.md) for the watch stream.

`POST /v1/assistant/chat/completions` is a [stable route](./operations.md#stable-contracts)
at contract 1. Its contract pins the body keys it reads (`messages`, `stream` and the
`loom` options), the whole answer, and the `{"mirrored": true}` head frame and the
`loom.step`, `loom.text_retry`, `loom.text_done`, `loom.chart`, `loom.citations` and
`loom.done` events of a streamed one.
Only `user` and `assistant` messages are read: any other role (`system`, `developer`,
`tool`) is accepted and its message dropped. A message's `content` is text or a list of
parts, whose `text` parts are read. Any other key of a chat-completions body is accepted
and not read, and the traffic-class hint (`traffic_class`, `tags`, `consumer`) is read as
on every op, outside the contract. `mirrored`, `audience`, `live` and `ignored_args` are
sent only when set. A client skips a `loom.*` event it does not know, so a new event is
an additive change ([assistant surfaces](../architecture/assistant.md#surfaces)).
`loom.text_retry` voids the text streamed before it, which a client that skips it would
keep, so it is sent only to a request that sets `loom.citation_retry` to true
([the correction turn](../architecture/assistant.md#the-correction-turn)).

`GET /v1/knowledge.download` and `POST /v1/knowledge.upload` answer
`403 AUTH_INSUFFICIENT` for a `namespace` longer than 128 characters or an `org` longer
than 2,048 UTF-8 bytes, with a message that gives the size sent and the bound.
`POST /v1/assistant/chat/completions` answers the same 403 for a namespace in
`X-Loom-Namespace` longer than 128 characters, with `detail.reason` `no_read` and the
`outcome` and `next_step` every refusal of the route carries
([errors](errors.md#the-error-envelope-over-http)). `GET /v1/task/watch` answers
`422 VALIDATION_FAILED` for such an `org`, with `field` naming it and the same message.

A streamed answer of `POST /v1/assistant/chat/completions` sends one `loom.chart` event
per chart it declared over the rows of its own queries, after its text and before
`loom.citations`, which lists the charts it left out as `charts_dropped`; a whole answer
carries `charts` and `charts_dropped`. `loom.charts: false` in the body offers the answer
no chart ([charts](../architecture/assistant.md#charts)).

### MCP, sign-in and OAuth

`/oauth/link`, `/oauth/platform`, `/oauth/handoff`, `/oauth/choose`,
`/oauth/set-password`, `/oauth/alias-confirm` and the `/oauth/delegate` routes are served
where auth is required or `LOOM_OAUTH_ENABLED` is on; elsewhere they answer 404.

| Method and path                                                                                                                     | Auth   | What it is                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ----------------------------------------------------------------------------------------------------------------------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /mcp`, `DELETE /mcp`                                                                                                          | bearer | The MCP endpoint (JSON-RPC over streamable HTTP); see [MCP](./mcp.md).                                                                                                                                                                                                                                                                                                                                                                                                                |
| `GET /mcp/server-card`                                                                                                              | none   | The MCP Server Card, for discovery before a client connects; see [MCP](./mcp.md#endpoint).                                                                                                                                                                                                                                                                                                                                                                                            |
| `POST /v1/auth/login`                                                                                                               | none   | Dashboard sign-in with a password; answers a token.                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `POST /v1/auth/self-signup`                                                                                                         | none   | A person claims a namespace. Off unless `LOOM_SELF_SIGNUP=open`; closed when sign-in is delegated to an OIDC provider.                                                                                                                                                                                                                                                                                                                                                                |
| `POST /v1/auth/agent-signup`                                                                                                        | none   | A bot signs itself up: an `agent-<slug>` namespace, a writer token, and a claim code a person later uses to take ownership. Same gates.                                                                                                                                                                                                                                                                                                                                               |
| `GET`/`POST /oauth/agent-claim`                                                                                                     | none   | A person claims an agent's namespace: the claim code, once, and a password of their own, which replaces it. Closed under SSO.                                                                                                                                                                                                                                                                                                                                                         |
| `GET /.well-known/oauth-authorization-server`                                                                                       | none   | OAuth 2.1 discovery, served whenever auth is on; `dpop_signing_alg_values_supported` with `LOOM_AUTH_SENDER_CONSTRAINED_TOKENS=on`.                                                                                                                                                                                                                                                                                                                                                   |
| `POST /oauth/device_authorization`, `GET`/`POST /oauth/device`, `POST /oauth/device/approve`                                        | none   | The device grant `loom login` uses: a code, the approval page, the approval ([tokens and grants](../guides/tokens-and-grants.md#sign-in-from-a-terminal-or-a-notebook)).                                                                                                                                                                                                                                                                                                              |
| `POST /oauth/token`, `POST /oauth/revoke`, `GET /oauth/callback`, `GET /oauth/sso`                                                  | none   | Token exchange and refresh, revocation (RFC 7009), the OIDC provider's return and the dashboard's SSO button ([single sign-on](../operations/sso.md)).                                                                                                                                                                                                                                                                                                                                |
| `POST /oauth/link`                                                                                                                  | none   | The form a first SSO sign-in shows a person whose verified email a password account names: that account's password, once, links it to the SSO sign-in, or the person declines the account. A wrong password answers 401 and a throttled address 429, each with the form again ([accounts](../operations/sso.md#accounts)).                                                                                                                                                            |
| `GET /oauth/platform`, `GET /oauth/handoff`                                                                                         | none   | The two ends of a sign-in an org host hands to its cell host under `LOOM_OAUTH_LOGIN_PROVIDER=oidc`. The cell host's route runs the identity provider's round trip for the org (404 for an org whose host it does not serve); the org host's finishes the sign-in from the ticket, only in the browser that holds the cookie its start set ([platform sign-in](../architecture/cells.md#platform-sign-in)).                                                                           |
| `POST /oauth/choose`                                                                                                                | none   | The answer to the org chooser a sign-in shows under `LOOM_OIDC_JIT_ORG_MODE=personal`: an org the chooser listed, or a new one where it offered one; 400 for an org it did not offer ([platform sign-in](../architecture/cells.md#platform-sign-in)).                                                                                                                                                                                                                                 |
| `GET`/`POST /oauth/set-password`                                                                                                    | none   | The page of a one-time link from `loom sso password-link`, and its form's post: it gives the email's SSO accounts a password, once, and only while SSO is off. 400 for a link that expired, was used or is opened with SSO on ([turning SSO off](../operations/sso.md#turning-sso-off)).                                                                                                                                                                                              |
| `POST /oauth/alias-confirm`                                                                                                         | none   | Starts the proof of a pending email alias: the dashboard posts the ticket `person.alias_confirm` answered, and the person signs in with the alias at the identity provider, which signs nobody in. 400 for a ticket that expired or names no pending alias, 404 on a server with no identity provider ([a person's email aliases](../features/knowledge.md#a-persons-email-aliases)).                                                                                                 |
| `GET`/`POST /oauth/delegate`, `POST /oauth/delegate/decide`                                                                         | none   | The authorization page a bot's consent link (`delegation.consent_link`) opens. The person signs in, through the identity provider or the page's password form, sees the bot, the namespaces it asks for with a role on each and the expiry, and approves or denies; either answer spends the link ([the consent](../architecture/delegation.md#the-consent)).                                                                                                                         |
| `POST /v1/auth/org-signup`, `GET`/`POST /org/signup/verify`                                                                         | none   | Self-service org sign-up, served on the first cell, or with no router, while `LOOM_SELF_SIGNUP_NEW_ORG` is on; 404 `ORG_SIGNUP_DISABLED` elsewhere. The first names an org and an email and mails a link: 202, 409 `ORG_EXISTS` for a name in use, 429 `RATE_LIMITED`, 503 `MAIL_UNAVAILABLE`. The link's page changes nothing; its form's post creates the org and shows its owner claim once ([self-service sign-up](../architecture/cells.md#self-service-sign-up)).               |
| `GET`/`POST /org/claim`, `POST /org/claim/redeem`                                                                                   | none   | How a created org gets its first org admin. The owner posts the org and its one-time owner claim in the form, never in a URL (a `GET` with a query answers 400), and gets the redeem form; the redeem spends the claim and makes the owner's account through the deployment's sign-in method, the identity provider or a password. 404 for a claim that is not live, 429 past 30 failed tries from one address in 15 minutes ([owner claims](../architecture/cells.md#owner-claims)). |
| `GET`/`POST /org/find`                                                                                                              | none   | A form that takes an email and mails it a sign-in link for each org where it has an account; the answer is the same page for every address. Served by the first cell's own host under `LOOM_OIDC_JIT_ORG_MODE=personal` where Loom sends mail, 404 elsewhere; 429 past the hourly limits of an address or a mailbox ([platform sign-in](../architecture/cells.md#platform-sign-in)).                                                                                                  |
| `POST /v1/auth/security-events`                                                                                                     | none   | Security events an identity provider pushes (RFC 8417, push delivery RFC 8935): a verified OpenID CAEP `session-revoked` event revokes the person's earlier tokens. 202 when taken, 400 with an RFC 8935 `err`, 404 without `LOOM_AUTH_SECURITY_EVENT_TRANSMITTERS_JSON` ([session revocation events](../operations/sso.md#session-revocation-events)).                                                                                                                               |
| `GET /.well-known/oauth-protected-resource`, `POST /oauth/register`, `GET`/`POST /oauth/authorize`, `POST /oauth/authorize/approve` | none   | MCP one-click connect (the last is its consent under SSO), served only with `LOOM_OAUTH_ENABLED=true`; see [MCP](./mcp.md#oauth).                                                                                                                                                                                                                                                                                                                                                     |

A token exchange (`grant_type` `urn:ietf:params:oauth:grant-type:token-exchange`) at
`POST /oauth/token` answers a [stable route](./operations.md#stable-contracts) at contract 1:
the token and the consent fields beside it, and the OAuth error body. An exchange the person
the bot reads as must approve (again) is refused 400 `invalid_grant` with `reason`
`delegation_required` and, when the server can sign one, `consent_link`, the page to show
that person alone ([refusal reasons](./errors.md#refusal-reasons)). Its other refusals name
their `reason` too, such as `invalid_target` with `audience_not_permitted` for an audience
the person's consent does not bind.

### SCIM

An identity provider pushes people, and a service in front of Loom its groups, over SCIM
2.0 (RFC 7643, RFC 7644) under `/scim/v2`. A body is `application/scim+json`, and a route's
refusal is an RFC 7644 error: 401 for a missing or unknown bearer, 403 for a token or an
`X-Loom-Audience` header that names an audience, and 503 with `Retry-After` for a token
that cannot be checked yet and for a failure of the server's own.

The user routes are served where a SCIM token can reach them: with `LOOM_SCIM_TOKEN` set,
or under [the Postgres authority](../architecture/storage-authority.md) with
`LOOM_ORG_HOST_SUFFIX` set. Their bearer is a SCIM token: the deployment's, whose users
reach every org, or on an org's host a live token of that org (`org.scim.issue`), which
reads and writes that org's users alone. The group routes are always served. Their bearer
is a token of one org's admin that its principal uses itself, and the group lands in that
org.

| Method and path                                          | Auth                    | What it is                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| -------------------------------------------------------- | ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /scim/v2/ServiceProviderConfig`                     | SCIM token              | What the server's SCIM supports: `PATCH` and filters, at most 200 results a page; no bulk, sort, ETag or password change.                                                                                                                                                                                                                                                                                                                           |
| `GET /scim/v2/Users`, `POST /scim/v2/Users`              | SCIM token              | List users by `startIndex` and `count`, or with a filter: `userName eq`, `emails.value eq` or `emails[type eq "work"].value eq`. Create one: 201 with `Location`, 409 `uniqueness` for an email or a `userName` that exists. A user is keyed on an email; the Loom account comes from the person's first sign-in ([deprovisioning with SCIM](../operations/sso.md#deprovisioning-with-scim)).                                                       |
| `GET`/`PUT`/`PATCH`/`DELETE /scim/v2/Users/{uid}`        | SCIM token              | Read, replace, patch and delete one user; 404 for an id that names none, 204 for a delete. `active: false` deactivates the person, also in a request that is refused for another attribute. A changed email answers 400 `mutability`.                                                                                                                                                                                                               |
| `GET`/`POST`/`PUT`/`PATCH`/`DELETE /scim/v2/{rest:path}` | SCIM token              | Any other request under `/scim/v2` while the user routes are served: 405 with `Allow` for another method of a user route's path, else 404.                                                                                                                                                                                                                                                                                                          |
| `GET /scim/v2/Groups`, `POST /scim/v2/Groups`            | bearer (an org's admin) | List the org's groups by `startIndex` and `count`, or with a filter: `displayName eq` or `externalId eq`. Create one: its id is its `externalId` when that is a well-formed id, 201 with `Location`, 409 `uniqueness` for an id that exists. A member is a user id; any other member answers 400. A SCIM token lists no group and writes none (403) ([act for a service's end users](../guides/tokens-and-grants.md#act-for-a-services-end-users)). |
| `GET`/`PUT`/`PATCH`/`DELETE /scim/v2/Groups/{group_id}`  | bearer (an org's admin) | Read, replace, patch and delete one group of the token's org; 404 for an id that names none. `PATCH` takes `add`, `remove` and `replace` on `members` and `replace` on `displayName`. A delete answers 204 and revokes the grants that name the group.                                                                                                                                                                                              |

### Dashboard routes

These routes serve the dashboard: the page itself, the caller API (`/v1/me/*`, about the
authenticated caller) and the browser flows that connect a person's own account. They are
not an integration surface. They are not registry ops and can change in any release.

| Method and path                                                                                             | Auth   | What it is                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ----------------------------------------------------------------------------------------------------------- | ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GET /`, `GET /{page}`, `GET /me`, `GET /assets/*`, `GET /favicon.svg`                                      | none   | The dashboard single-page app and its assets, served from `frontend/dist/` (503 when not built). `{page}` is a first path segment the dashboard serves (`server/identity/app/dashboard_routes.py`, `PAGE_SEGMENTS`), with any path under it. `/me` is where a sign-in lands with its token in the URL fragment: it serves the page even when `LOOM_DASHBOARD_REDIRECT_URL` sends the others away. A path under `/v1`, `/mcp` or `/.well-known` never answers with the page. A browser's page load (a `GET` or `HEAD` that accepts `text/html`) of any other path that nothing serves answers the page with status 404.                                            |
| `GET /v1/me/service_accounts`, `POST /v1/me/service_accounts.create`, `POST /v1/me/service_accounts.revoke` | bearer | The caller's tokens: list, mint (with every MCP client's setup, on the MCP listing a `toolset` names when it is given, and `saves_to`: it takes one for a list token and answers where the token saves; a list names at most 500 namespaces) and revoke, for **Settings → Tokens**.                                                                                                                                                                                                                                                                                                                                                                               |
| `POST /v1/me/personal_tokens.create`                                                                        | bearer | Mint a token that reads as its signed-in creator: mirrored documents, every namespace they read when it names none (at the sign-in's role, capped by their grant in each), and their connected accounts live unless `live_accounts: false`. It takes the options of `service_accounts.create`, from the person's primary first-party sign-in session alone: any other token, and every caller with auth off, is answered 403 with `reason: sign_in_required` ([personal-agent reader identity](../guides/tokens-and-grants.md#personal-agent-reader-identity)).                                                                                                   |
| `POST /v1/me/set-default-namespace`                                                                         | bearer | Save the caller's default namespace, which a call that names none may use only where the token making the call reaches it by its claims and the caller's grants. `*` or a name longer than 128 characters answers 422.                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `GET /v1/me/default-namespace`                                                                              | bearer | Where a call from the token that names no namespace lands: `{"org", "namespace", "readable"}`, in the token's org, or for a `*` or org-less token the request host's org, else the sign-up org; the namespace MCP fills into such a call, never `*`; `namespace` is `""` when the token has none there, and `readable` then lists the namespaces it may name.                                                                                                                                                                                                                                                                                                     |
| `GET /v1/me/sharing-summary`                                                                                | bearer | Memory sharing across the namespaces the caller can read, as one dashboard payload.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `GET /v1/me/aliases`                                                                                        | bearer | The caller's own email aliases, pending and verified, for **Settings → Connected accounts**, where the person confirms a pending one. Only a person's own sign-in session lists them; any other token gets an empty list ([a person's email aliases](../features/knowledge.md#a-persons-email-aliases)).                                                                                                                                                                                                                                                                                                                                                          |
| `POST /v1/connect/{kind}/start`                                                                             | bearer | Starts connecting the caller's own `gdrive`, `notion` or `linear` account: it answers the provider's consent address as `authorization_url` and sets a cookie that binds the flow to this browser. The token must be a person's own sign-in session (403 with `reason: sign_in_session_required` otherwise). A kind that is unknown or not configured, an org host and a call sent with `X-Loom-On-Behalf-Of` answer 422 `CONNECTION_UNAVAILABLE` ([connected accounts](../architecture/document-sources.md#connected-accounts)).                                                                                                                                 |
| `GET /v1/connect/{kind}/callback`                                                                           | none   | Where the provider sends the browser back. It stores the connection for the person who started it, only when the request carries the cookie the start set, then redirects a browser to `/settings/connected-accounts` and answers any other client `{"connected": true}`. A missing cookie, a state already used and a declined consent answer 422 `CONNECTION_UNAVAILABLE`.                                                                                                                                                                                                                                                                                      |
| `POST /v1/worker-connect/start`, `POST /v1/worker-connect/finish`                                           | bearer | A person's own authorization on a source worker profile. The start takes `{org, namespace, worker_id, profile_digest}` and answers `{"status": "ok", "authorization_url": ...}` with a cookie, or `{"status": "unavailable"}` for every refusal of the caller, the approval, the profile, the worker or the store. The finish takes `{state, code}`, or `{state, error}` for a declined consent, with that cookie, and answers a `status` of `connected`, `declined`, `expired` or `unavailable`. Any other body answers 400 `{"status": "invalid"}` ([a person's own authorization](../architecture/mcp-source-worker-boundary.md#a-persons-own-authorization)). |

### Operator routes

The `/v1/admin/*` routes sit outside the op registry. Each runs its gate first,
the role the table names: `platform_admin` for the deployment-wide routes
(`require_admin`, `server/insights/app/admin_routes.py`), `org_admin` for the ones that
act inside the one org their body names (a token that wields `platform_admin` passes for
any org: [who wields platform_admin](../architecture/security.md#who-wields-platform_admin)).
Every gate refuses a trusted caller's call acting for a subject (`X-Loom-On-Behalf-Of`),
whatever its token holds, so no route serves it. With auth off, every gate passes, but
`settings.set` and the model routes still refuse a non-loopback Host and a cross-site
Origin, so a web page cannot reach them through DNS rebinding. A bot registered with
`--platform-admin` holds that role in every token it gets
([Bots and CI](../operations/sso.md#bots-and-ci)). The Python SDK has one method per route,
`agent.deployment.routes.<name>(body)` (`sdk/python/loom/admin_routes.py`, generated from
the same routes), and the curated `agent.deployment` methods over them.

<!-- BEGIN GENERATED: admin_routes -->
<!-- Generated by `python scripts/codegen/docs_reference.py`; edit the source, not this region. -->
<!-- prettier-ignore-start -->

| Method and path | Needs | What it is |
| --- | --- | --- |
| `POST /v1/admin/audit.summary` | `platform_admin` | Aggregate audit_log by event_type in a window, over the orgs the caller may read; a namespace the body names is counted only where the caller may read it. |
| `POST /v1/admin/bots.create` | `platform_admin` | Register a bot. |
| `POST /v1/admin/bots.disable` | `platform_admin` | Disable a bot: its proofs are refused, and the tokens it holds and every consent people gave it in its org revoked, whether or not it delegates now. |
| `POST /v1/admin/bots.list` | `org_admin` | The registered bots of the orgs the caller may read: each bot's namespaces and roles, key or issuer, limits, flags (`flags`, worded once in `label`), audience groups, redirect URIs, quota, the sources that map its identity labels (`reads_as`), its use over the last day (`use`) and whether it answered people it could not match to a Loom account over the last 30 days (`answers_unmapped`). |
| `POST /v1/admin/bots.provision_agent` | `platform_admin` | Make the namespace of a trust's agent before its first exchange, as that exchange would, so grants can name the agent first. |
| `POST /v1/admin/budget.set` | `platform_admin` | Install or clear a per-operation latency-budget override. |
| `POST /v1/admin/budget.violations` | `platform_admin` | Aggregate recent `budget.violated` events (loom.events): a sampled per-namespace drill-down of the requests over their latency budget, in the orgs and namespaces the caller may read. |
| `POST /v1/admin/cell.blacklist_global_add` | `platform_admin automation bot` | Add one exact global blacklist pattern with the verified bot as its author. |
| `POST /v1/admin/cell.blacklist_global_list` | `platform_admin automation bot` | List exact-global blacklist rows and report whether more rows exist. |
| `POST /v1/admin/cell.bot_identity` | `platform_admin bot` | Report the calling bot's fresh public identity; it grants no automation purpose. |
| `POST /v1/admin/cell.budget_set` | `platform_admin automation bot` | Change one latency budget through this verified cell's ordinary budget owner. |
| `POST /v1/admin/cell.capabilities` | `platform_admin automation bot` | Report this verified cell's supported administration actions and fixed limits. |
| `POST /v1/admin/cell.ratelimit_namespace_set` | `platform_admin automation bot` | Change a namespace-label rate override through the cell's ordinary limiter. |
| `POST /v1/admin/cell.settings_history` | `platform_admin automation bot` | Read the newest changes of one live setting in this verified cell. |
| `POST /v1/admin/cell.settings_list` | `platform_admin automation bot` | List non-secret settings after fresh cell and automation authorization. |
| `POST /v1/admin/cell.settings_set` | `platform_admin automation bot` | Change one live setting and confirm its completed cell administration audits. |
| `POST /v1/admin/cell.signing_keys_list` | `platform_admin automation bot` | List public signing-key metadata after fresh cell and automation authorization. |
| `POST /v1/admin/cell.signing_keys_retire` | `platform_admin automation bot` | Retire one signing key through this verified cell's ordinary retirement checks. |
| `POST /v1/admin/cell.signing_keys_rotate` | `platform_admin automation bot` | Rotate a signing key through the ordinary cell owner and return public metadata. |
| `POST /v1/admin/cell.subject_revoke` | `platform_admin automation bot` | Revoke one exact global subject through the ordinary subject revocation owner. |
| `POST /v1/admin/claim_release` | `org_admin` | Release a self-signup claim: revoke its grants, clear the owner, deactivate it; the name stays reserved. |
| `POST /v1/admin/consumers` | `platform_admin` | Per-consumer calls, error rate, p50, spend and outcome feedback over each requested window — read-only aggregates over agent_events and code_search_outcome, joined by consumer name, of the orgs and namespaces the caller may read. |
| `POST /v1/admin/events.tail` | `platform_admin` | Recent rows from `loom.agent_events` for live debugging, of the orgs and namespaces the caller may read. |
| `POST /v1/admin/fleet.cost` | `platform_admin` | Top-N tenants by attributed cost over a window, over the orgs the caller may read and, grouped by namespace or agent, the namespaces the caller may read. |
| `GET /v1/admin/models` | `platform_admin` | The LLM and embedding settings in force and any change pending, without the saved credentials. |
| `POST /v1/admin/models` | `platform_admin` | Save the LLM and embedding setup as the next configuration; an embedding change queues a rebuild of the vector tables. |
| `POST /v1/admin/models/discard` | `platform_admin` | Give up a failed model transition that never replaced a live table, keeping the settings in force. |
| `POST /v1/admin/models/reset` | `platform_admin` | Go back to the model settings the environment gives. |
| `POST /v1/admin/models/retry` | `platform_admin` | Run a failed model transition again. |
| `POST /v1/admin/models/validate` | `platform_admin` | Check a model setup against the providers before saving it. |
| `POST /v1/admin/namespace.adopt` | `org_admin` | Install a new admin on a namespace that has no remaining active admin grant: the recovery path for an orphaned one, a restricted one included, which an org admin of the org may adopt. |
| `POST /v1/admin/prompts.evaluate` | `platform_admin` | Compute a should-promote verdict for one prompt version. |
| `POST /v1/admin/ratelimit.set` | `platform_admin` | Install a per-(namespace\|org) rate-limit override, or a bot's own quota. |
| `POST /v1/admin/requests.alerts` | `org_admin` | Current request alerts for a signed-in administrator's own organization. |
| `GET /v1/admin/revocations` | `platform_admin` | The unexpired revocations the caller may read, newest first, at most `limit` (1000 by default); `?subject=` narrows them to one subject's own row, an operator cutoff's, SCIM's, and its revocations and cutoffs in one org, org admin removals and org SCIM revocations, `?since=` to those written since (see `loom revoke-token --list`). |
| `POST /v1/admin/revoke_subject` | `platform_admin` | Revoke every token and sign-in session of a subject in `org`, for good, and list the tokens it made there revoked (see `loom revoke-token --subject`). |
| `GET /v1/admin/schema.status` | `platform_admin` | Report the gap between what migrations expect and what's in CH. |
| `POST /v1/admin/security_canary.remove` | `platform_admin` | Disable the security canary's principal and erase and delete its namespaces. |
| `POST /v1/admin/security_canary.results` | `platform_admin` | Read a security canary round: running, finished with each check, or unknown. |
| `POST /v1/admin/security_canary.run` | `platform_admin` | Start a security canary round, or attach to the one running in the deployment. |
| `POST /v1/admin/settings.history` | `platform_admin` | The recorded changes of one setting, or of every setting, newest first: who made each, the value before and after. |
| `POST /v1/admin/settings.list` | `platform_admin` | Every setting with its value in force in this process, its default, where the value came from (override, dashboard, env, env_file, settings_file, inferred, default) and whether it is live; the oldest ClickHouse replica's version against Loom's floor; and the notices that hold while a value is in force. |
| `POST /v1/admin/settings.set` | `platform_admin` | Install a deployment-wide override of a live setting ({name, value}) or remove it ({name, clear: true}); with `expected`, only while that is the value in force. |
| `POST /v1/admin/sso.adopt` | `platform_admin` | The password accounts at a domain and why any is skipped; with `apply`, links the rest (see `loom sso adopt`). |
| `POST /v1/admin/sso.link` | `platform_admin` | Point one password account at the address its owner signs in with (see `loom sso link`). |
| `POST /v1/admin/sso.password_link` | `platform_admin` | A one-time link (valid for `password_link_ttl_seconds`) that gives the email's SSO accounts a password. |
| `POST /v1/admin/sso.unlink` | `platform_admin` | Detach the email's accounts from their SSO sign-in (see `loom sso unlink`). |
| `POST /v1/admin/tenant_inflight.set` | `platform_admin` | Set or clear an org's own in-flight request cap on every server process. |
| `POST /v1/admin/tenant_quota.list` | `platform_admin` | Each named org's limits beside what it holds, of the orgs the caller may read (docs/architecture/org-quotas.md). |
| `POST /v1/admin/tenant_quota.set` | `platform_admin` | Set or clear an org's own limit on what it holds (docs/architecture/org-quotas.md). |
| `POST /v1/admin/token.mint` | `org_admin` | Mint a Loom JWT. |
| `GET /v1/admin/workers.status` | `platform_admin` | Each background worker's configuration, state and most recent pass. |
<!-- prettier-ignore-end -->
<!-- END GENERATED: admin_routes -->

Monitoring use of these routes is in [Monitoring](../operations/monitoring.md),
and tokens in [Tokens and grants](../guides/tokens-and-grants.md). There is no
`/metrics` scrape endpoint; metrics leave over OpenTelemetry (see
[Telemetry](../features/observability/telemetry.md)).

### Provider callbacks

A document source's provider posts its change notifications to one route, the only
inbound webhook route: GitHub and tracker data are pulled by workers, and task-inbox
and memory webhooks are outbound (`task_webhook_deliver`, `memory_webhook_deliver`).
The route is not a registry op and takes no bearer token: the delivery's signature or
channel token is checked against the source's push setup.

| Method and path                                                        | Auth                 | What it is                                                                                                                                                                                                                                              |
| ---------------------------------------------------------------------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /hooks/knowledge/{namespace}/{source_id}/{generation}?org=<org>` | the provider's proof | A `gdrive`, `notion` or `linear` source's change notification, which asks for the source's sync turn; `knowledge.source.push_configure` answers this address as `callback_url` ([change notifications](../features/knowledge.md#change-notifications)). |

The route answers a delivery in the order it checks it:

- 422 for an address without `org`, or whose `source_id` or `generation` is not a
  UUID, before the handler runs.
- 403 for an org this server does not serve.
- 413 for a body over 64 KiB.
- 403 while `LOOM_KNOWLEDGE_SOURCE_PUSH_ENABLED` is off. The switch is read after
  the checks above, so a deployment with push off still answers them.
- 403 for a setup that is not current and for a proof that does not verify; 409
  `ERASURE_RUNNING` while an erasure of the namespace will still run; 422
  `SOURCE_NOT_SERVED` for a source this build does not serve, and
  `NAMESPACE_INACTIVE` or `PERSONAL_NAMESPACE` for a namespace that holds no source.
- 200 for a delivery it accepts.

The route's own 403, 413 and 200 have an empty body, so a refused delivery learns
nothing about the setup. The 422 before the handler lists the failed checks in
`detail`. The coded 409 and 422 answers, and other refusals such as a 503 while a
store the handler reads does not answer, carry their code in the
[error envelope](./errors.md#the-error-envelope-over-http). If the callback's
4-second deadline expires, the route returns 503 `OVERLOADED` with `Retry-After: 1`,
including when it is still waiting for the namespace's sources lease.

## Request

```bash
curl -sX POST "$LOOM/v1/memory.set" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H "Content-Type: application/json" \
  -d '{"org":"acme","namespace":"support","agent":"assistant",
       "memory_key":"deploy_window","value":"Deploys run Tue and Thu only; never Friday."}'
```

- **Auth.** `Authorization: Bearer <jwt>` (`DPoP <jwt>` with a proof for a token bound to
  a proof key). Required unless the deployment runs
  with `LOOM_AUTH_REQUIRED=false` or `LOOM_IDENTITY_PROVIDER=single-user`.
  Tokens come from `loom mint-token`, the dashboard, a sign-up route or OAuth;
  see [Tokens and grants](../guides/tokens-and-grants.md).
- **Identity.** `org`, `namespace` and `agent` travel in the body; `user_id`
  and `session_id` default to `"-"`. On `memory.set`, `memory.get` and the other ops
  that write or address a memory by its identity, an empty `user_id` or `session_id` is
  the same as leaving it out. The token decides which of them the caller
  may address. `code.*` ops default `org` and `namespace` to the deployment's code
  plane when the body omits them. A `tracker.*` op names its `namespace`, and its `org`
  defaults as any other op's: a tracker namespace belongs to one org. A token call that leaves
  out `org`, or sends a blank or `"-"` one, runs in the token's own org. A token of
  every org (`*`) has no org of its own, so its call names one, except on an
  [org host](../architecture/cells.md#org-hosts), whose org it takes. On a single-user server, a call with no token
  that names no `org`, or a blank or `"-"` one, runs in the install's org
  (`LOOM_SELF_SIGNUP_ORG`), the one MCP and the dashboard use; a code op keeps its
  plane org. A call with no token to `memory.set`, `memory.append_batch`,
  `memory.bulk_set`, `memory.get`, `memory.delete`, `memory.list`, `memory.history`,
  `memory.search`,
  `memory.search_trace`, `memory.ask`, `memory.update`, `search.query` or
  `knowledge.search` may also leave out `namespace` and `agent`: it runs in the
  install's namespace (`LOOM_DEFAULT_NAMESPACE`). With no agent, `memory.set`,
  `memory.append_batch` and `memory.bulk_set` write as agent `http`; `memory.delete`
  tries the key under agent `http`, then under any agent of the same user; `memory.list` reads
  every agent's rows of the call's user and session (`-` when it names none) and
  `memory.history` every agent's, user's and session's versions of the key, as on
  MCP; a `memory.history` that names a `user_id` or `session_id` names its agent
  too. An agent of `"-"` names no agent and is kept, as on any server: a write is
  recorded with no agent, which the dashboard's agents list leaves out;
  `memory.list` and `memory.history` read only rows with no agent; `memory.get` and
  `memory.delete` try the key under `-`, then under any agent of the same user. An
  op whose agent is optional and left out takes its default: a search reads every
  agent's rows, `memory.update` finds the key in the whole namespace, and `memory.get`
  tries the key under `-`, then under any agent of the same user. A
  key that misspells one of these (`namepsace`) is taken as naming it, so that field
  is not filled and, where the op requires it, the call is refused. Every other op
  names its own namespace and agent. A call with a token (one the Python SDK finds by
  itself included: [Credentials](python-sdk.md#credentials)) gets no namespace or agent
  filled, and neither does any call in another identity mode.
- **`consumer`.** Any body may carry `consumer`, a short tag for the product or
  module calling; it is stored on the request and audit ledgers. A token minted
  with a consumer overrides it. See
  [The consumer tag](http-api.md#the-consumer-tag).
- **Body size.** A body above `LOOM_MAX_REQUEST_BYTES` (32 MiB by default) is
  refused with `413 PAYLOAD_TOO_LARGE` before it is parsed
  (`server/transport/body_limit.py`). A JSON body also reserves its parsed size from the
  process's body pool before it is parsed, which a body of many small values can make
  several times its length; one that needs more than the whole pool is refused with the
  same 413, and one the pool cannot take now gets 429 `SERVER_BUSY`
  ([process admission](../architecture/failure-and-recovery.md#process-admission)).
- **Nesting.** Each argument of a call nests at most 100 arrays and objects inside one
  another: an argument that is an array or an object is level 1, and each dot in an
  object's key is one more level for what the key holds, since the store holds a dotted
  key as a path (a key of 101 dot-separated parts is past the bound). A call with a
  deeper argument is refused before validation with 422 `VALIDATION_FAILED`, on every op,
  read or write, and for an argument the op has no field for too. The `message` and
  `field` name the first such argument in sorted order, never its value: the message
  writes the name quoted and escaped, as
  [a refusal writes a name](errors.md#the-error-envelope-over-http), `field` holds it as
  sent, and a name the rule writes as `(name not shown)` is left out of both. Nothing is
  written and nothing runs. A write that builds
  a memory value around its arguments, as `procedure.add` does around `metadata`, answers
  422 `VALIDATION_FAILED` when the value it would store nests deeper, and stores nothing.

Discover field names from `/v1/api/openapi.json`, or once at start-up from
`ops.capabilities` (`request_fields[op]`), rather than hard-coding them.

### Gate order

A request passes these gates in order, and the first that refuses answers:

```mermaid
flowchart LR
  A["token"] --> B["JSON parse"] --> R["early rate charge"] --> C["misspelled write field"] --> C2["single-user fill"] --> D["input validation"]
  D --> E["role + namespace authz"] --> G["namespace rate limit"] --> F["history policy"]
  F --> H["idempotency replay"] --> I["handler"]
```

MCP `tools/call` runs the same sequence, but for the single-user fill, which is HTTP's
(MCP fills a call's identity from its own defaults). Consequences worth knowing:

- A `namespace`, `from_namespace`, `to_namespace` or `target_namespace` longer
  than 128 characters, or an `org` or `from_org` longer than 2,048 UTF-8 bytes, answers
  `422 VALIDATION_FAILED` with `field` naming it, after the early rate charge and before
  the call is authorized, with auth on and off. The message gives the size sent and the
  bound, never the name. The bound counts length only, for a new name and for one in use:
  a name past it gets this answer whatever its characters, and a name within it follows
  [the rule for new names](../features/namespaces-and-sharing.md#limits), must still
  encode as UTF-8 and is still subject to the reserved names. The value is measured as
  sent, so padding counts.
- A deployment that requires a token answers an anonymous request 401 whatever
  its body holds, and the anonymous check runs before the rate limiter, so an
  unauthenticated caller can never drain a tenant's bucket.
- An empty, blank or `"-"` `org` or `namespace` is treated as absent, as is an `org`
  the body leaves out where the op requires one: a code
  op takes its plane's org and the code namespace,
  except the `code.repo.*` writes, which must name their repository, and any other
  op the token's own org (on a single-user server with no token, the install's
  org and, on the ops listed under Identity above, its namespace), and a
  namespace with no org to pair it with is `400 IDENTITY_INCOMPLETE`. Over HTTP, a
  `*` token's call that leaves out `org`, where no plane or org host fills it, answers
  `422 VALIDATION_FAILED` naming `org` (MCP fills the sign-up org). On HTTP, on a
  single-user server and over MCP alike, a body with another key that has a word
  starting `org` (`Org`, `orgId`, `organization`, `tenant_org`) is taken as naming an
  org: no default fills `org`, so an op that requires it answers `VALIDATION_FAILED`
  naming it, and a write op refuses a key close to `org` first with
  `UNKNOWN_ARGUMENT` (over HTTP a 422, over MCP a tool error with that code). A blank or
  `"-"` namespace that nothing fills is left out of the body before validation: an
  op that requires one answers `422 VALIDATION_FAILED` naming `namespace`; one where
  it is optional runs without it, except a `code.*` op, which takes the code
  namespace. No op runs on the literal namespace, which the gate never checks. A
  padded `org` or `namespace` is stripped. Over MCP, a connection's `X-Loom-Code-Scope`
  names the repository for any `code.*` call that names none, the `code.repo.*` writes
  included.
- An idempotent replay is looked up only after authorization and policy admit
  the call, so a stored answer never reaches another principal; its key also holds the
  end user the token is pinned to and each party the call runs through, so it never
  reaches another end user of the same subject or a call through another party. A stored
  answer is served once the caller holds each role the first call's handler was admitted
  at on a namespace, and that of a call addressed by a row's id once the caller also
  holds the op's role on the namespace that held the row; otherwise the call runs as one
  sent with no key ([Idempotency](#idempotency)). A replayed call judged in its handler
  is served from the stored answer and asks no rule.
- The history policy step of this sequence judges a call by the rules of the
  namespace the role gate checked the caller's role on, and of no other. The
  history policy of a call addressed by a row's id, and of a copy into a
  namespace, runs in its handler for the namespace that holds the row (the one the
  copy writes to), after the handler's own check of the caller on it. So does that
  of `code.why`, `code.catch_up` and `code.draft_targets`, for the code namespace
  the handler reads: the trunk of the repository the call names, or for `code.why`
  and `code.catch_up` the branch namespace of that repository the call names.
  `audit.list` of a namespace, `memory.verify` by key, `extraction_policy.get` by
  an admin of the namespace and `namespace.register` of a namespace that is
  registered are judged in their handler, for the namespace they name, and
  `code.draft_doc` for the namespace it writes to. A `blacklist.sweep` with a
  namespace's pattern is judged at this step for the namespace it names and in
  its handler for the pattern's namespace. The refusal is the same
  `403 POLICY_FORBIDDEN`.
- A rate limiter or traffic classifier that fails lets the request through and
  logs the failure: an outage of that machinery degrades fairness, not
  availability.

[System overview](../architecture/system-overview.md) walks through what
each gate and the handler do.

## Headers

| Direction | Header                                                | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| --------- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| request   | `Authorization: Bearer <jwt>`                         | The token.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| request   | `Authorization: DPoP <jwt>` and `DPoP: <proof>`       | A token bound to a proof key (`cnf.jkt`), with one RFC 9449 proof of that key for this request: its method, its URL and the token's hash, made within 60 seconds. A bound token sent without them is refused 401 (`dpop_proof_required` or `dpop_proof_invalid`) with a `WWW-Authenticate: DPoP` challenge.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| request   | `Idempotency-Key: <string>`                           | Replay key for a call of any op but a `read` or `no replay` op; see [Idempotency](#idempotency).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| request   | `X-Request-Id`                                        | Your request id, 1 to 64 letters, digits, `.`, `_` or `-`; echoed back and stamped on every ledger row and ClickHouse query of the call, on an op and on the assistant's chat route alike. A fresh UUID when absent or of any other form.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| request   | `X-Loom-On-Behalf-Of: <subject>`                      | Act as another subject. Honoured only for a token whose subject is in `LOOM_TRUSTED_CALLERS`; the real caller is recorded as `impersonated_by`. `GET /v1/whoami` with it reports the subject the call runs as.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| request   | `X-Loom-Audience: <audience>`                         | Who will read the answer of a content read: `group:<id>`, `everyone`, `public` or `user:<handle or email>`. The op endpoint and `GET /v1/knowledge.download` then serve only what both the caller and the audience may read ([reading for an audience](../architecture/sharing.md#reading-for-an-audience)); a body `audience` that names another answers 400 `VALIDATION_FAILED` with reason `audience_conflict`, and a call that answers content by a bot registered with `require_audience` that names no audience by header, body or token answers 400 with reason `audience_required`. An op that answers no content does not read the header, and names a body `audience` in `ignored_args`. `assistant.ask` and the assistant's chat route read it for the answer they write ([answer sets](../architecture/answer-sets.md#audiences)). Every other route that verifies a bearer token, every `/mcp` request included, refuses it with `audience_unsupported`, but `/v1/whoami`, which reports it, and `/v1/health`, which serves its anonymous view. |
| request   | `X-Loom-Unmapped-Person: <id>`                        | The upstream user a trusted caller answers who has no Loom account: 1 to 256 letters, digits, `.`, `_`, `:`, `@` or `-`. Honoured only for a token whose subject is in `LOOM_TRUSTED_CALLERS`, sent without `X-Loom-On-Behalf-Of`: the call's read receipts record `person` `unmapped:<id>`, and when the call names no user that is also its user: the `user_id` of its ledger row and receipts, its spans, its model calls' identity headers and its per-user spend ([read receipts](../architecture/read-receipts.md#an-unmapped-person)). It grants nothing. A malformed value from such a caller answers 422 `VALIDATION_FAILED` with reason `unmapped_person_invalid`; from any other caller the header is named first in `ignored_args` and `X-Loom-Ignored-Args`.                                                                                                                                                                                                                                                                                    |
| request   | `X-Loom-Run-Id: <run_id>`                             | Label the call's ledger rows with a run without filtering the read. A body `run_id` on a read filters to that run's rows instead. On `run.intent` it also names the caller's run when the body names none, over HTTP and MCP, for a run active in the call's namespace ([how a call names its run](../features/runs.md#how-a-call-names-its-run)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| request   | `X-Loom-Repo: repo:<10 hex>`                          | The repository the call works in, as the coding-agent plugins tag it: a memory search, `context.pack` and `memory.for_file` leave out the memories an instruction file there already carries at their current text, and over MCP a `code.*` read that names no repository reads this one, or answers that it is not indexed. With no `X-Loom-Repo-Ids`, `memory.search` and `search.query` rank a memory tagged only with other repositories lower ([what is settled here ranks first](../concepts/retrieval-and-ranking.md#what-is-settled-here-ranks-first)). Any other value names none.                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| request   | `X-Loom-Repo-Ids: repo:<10 hex>,…`                    | Every repository the checkout answers to, a fork and its upstream for example: at most 16 ids, separated by commas; a malformed one is skipped. `context.pack` and `memory.stack` leave out a memory tagged only with other repositories; with no id, they leave out none. `memory.search` and `search.query` rank such a memory lower ([what is settled here ranks first](../concepts/retrieval-and-ranking.md#what-is-settled-here-ranks-first)); with no id, they read `X-Loom-Repo`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| request   | `X-Loom-Client: <client>`                             | The calling client, such as `claude-code` or `codex`, recorded on the call's trace. With `X-Loom-Repo`, a memory is left out only for a client (`claude-code` or `codex`) that loads the file holding it; without the header, only what both load is left out.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| request   | `X-Loom-Lineage: <id>`                                | The session line the call works in: a letter or digit, then up to 127 letters, digits, `_`, `.`, `:` or `-`, lowercased. Automatic surfaces serve a session-only memory on its line alone ([scoped memories](../architecture/memory-architecture.md#scoped-memories)); `memory.search` and `search.query` rank one of another session lower ([what is settled here ranks first](../concepts/retrieval-and-ranking.md#what-is-settled-here-ranks-first)). Any other value names none.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| request   | `X-Loom-Conversation-Id: <id>`                        | The conversation the call belongs to, recorded on its trace; over MCP also `conversation_id` in the call's `_meta.loom`. `memory.search` and `search.query` take it as the session when neither `X-Loom-Lineage` nor `session_id` names one ([what is settled here ranks first](../concepts/retrieval-and-ranking.md#what-is-settled-here-ranks-first)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| request   | `X-Loom-Branch: <branch>`                             | The branch the call works on, with `X-Loom-Repo`: the automatic surfaces serve a memory kept for one branch only on that branch of that repository, and `memory.search` and `search.query` rank one of another branch lower ([what is settled here ranks first](../concepts/retrieval-and-ranking.md#what-is-settled-here-ranks-first)). Trimmed and lowercased; a value outside `[a-z0-9._/+-]{1,200}` names none.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| request   | `X-Loom-SDK: <client>/<version>`                      | The first-party client's build, such as `loom-py/1.5.0`. Over HTTP, a call that names no build of the release serving the per-item read defaults and sends no `include_per_item`, on a read earlier clients make on their own, is served only the caller's own per-item rows ([which reads serve per-item content](../architecture/access-lists.md#which-reads-serve-per-item-content)).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| request   | `X-Loom-Read: automatic`                              | The client made the read on its own, as a hook or a recall callback does, not at a person's or a model's request. A marked read that sends `include_per_item: true` answers its `applied` entry as a recall read does.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| request   | `X-Loom-Call-Origin` and the other invocation headers | Optional caller metadata (origin, caller type, hook, conversation, prompt, tool call, benchmark ids) for the call's trace; see [Loom call observations](../operations/monitoring.md#loom-call-observations). A supplied `traceparent` parents the request span; the call span links to both.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| response  | `X-Request-Id`                                        | Quote it in a bug report; the SDK errors carry it as `request_id` / `requestId`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| response  | `X-Schema-Version`                                    | The data-plane schema version.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| response  | `Server-Timing`                                       | The request's time from the outermost ASGI layer (`app`), the handler's part of it, with the restricted-access audit row written after the handler (`handler`), its waits on model providers and live sources, which its budget leaves out (`provider`) and, for a request that [reads the whole namespace](../concepts/identities-and-namespaces.md#read-scope-inside-a-namespace), ClickHouse time, statement count and bytes read (`ch`) and pooled Postgres time and statement count ([`pg`](../architecture/storage-authority.md#pooled-connections)). The ledger row has the store figures of every request.                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| response  | `X-RateLimit-Limit` / `-Remaining` / `-Reset`         | Token-bucket state for the call's op class: of the [tiers](#rate-limits) the call drew, the bucket with the smallest share of its limit left, or on a 429 the one that refused.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| response  | `Retry-After`                                         | Seconds to wait, on an error that names a wait. With 429: `RATE_LIMITED`, `SERVER_BUSY`. With 409: `DIRECTORY_RECONCILING`. With 503: `OVERLOADED`, `BACKEND_UNAVAILABLE` (reason `idempotency_unavailable` included), `POSTGRES_UNAVAILABLE`, `AUTH_UNAVAILABLE`, `IDEMPOTENT_IN_PROGRESS`, `IDEMPOTENT_TAKEN_OVER`, `ADMISSION_CONTENDED`, `GRANT_BUSY`, `HOLDS_UNREADABLE`, `MIRROR_BEHIND`, `PROJECTION_BEHIND`, `PUBLICATION_PENDING`, `RETRY_BUDGET_EXHAUSTED`, `MODEL_CALL_DEFERRED`, `MODEL_CHANGE_IN_PROGRESS`, `CONFIG_DRIFT`, `PROCESS_STOPPING`, `SIGNUP_UNAVAILABLE`, `ASSISTANT_UNAVAILABLE` and `ASSISTANT_UPSTREAM_FAILED`. Below the table: when one of them names none.                                                                                                                                                                                                                                                                                                                                                                    |
| response  | `X-Loom-Traffic-Class`                                | The traffic class the call ran as and where it came from, `<class>;source=<source>`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| response  | `X-Idempotent-Replay: true`                           | The body is a stored replay, not a fresh execution.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| response  | `X-Loom-Audience`                                     | On a `knowledge.download` served for an audience, the audience it was served for, as sent. An op answer carries it as the `audience` field instead.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| response  | `X-Loom-Ignored-Args`                                 | What the call sent and Loom did not apply: request headers it did not honour, fields the op itself declined, then keys it does not read (see below).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| response  | `X-Loom-Hint` / `X-Loom-Hint-Code`                    | Advice about how the caller uses Loom, when one applies to this call. The body is unchanged; the SDKs log it once per distinct text.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| response  | `X-Trace-Id`                                          | The OpenTelemetry trace id of the call, when tracing is on.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

A browser client on another origin sees only the response headers the CORS
policy exposes when `LOOM_CORS_ORIGINS` is set: `X-Request-Id`,
`X-Schema-Version`, `Server-Timing`, the three `X-RateLimit-*` headers,
`X-Loom-Traffic-Class` and `Retry-After` (`server/main.py`).

`Retry-After` is the wait an error names. A typed error sets it from its
`retry_after_s` (`LoomServerError.headers`, `server/core/errors.py`), so the two are
the same number; the transports, the auth routes and the middleware in front of them
set it on the refusals they build themselves. `ASSISTANT_UNAVAILABLE` and
`ASSISTANT_UPSTREAM_FAILED` name a wait only for a reason that is retryable
([retrying](./errors.md#retrying)). A route outside the op registry can answer
`429 RATE_LIMITED` or `503 BACKEND_UNAVAILABLE` with no wait and no header: a sign-up
past its attempt limit, a bot whose create may be half done. Answers with no `code`
carry the header too: an HTML page of the sign-in flows, an OAuth error
(`temporarily_unavailable`, `slow_down`) and a SCIM 503.

## Unknown and removed fields

An op's input model ignores a top-level key it has no field for, so Loom names
the key instead of dropping it silently (`server/transport/arg_check.py`):

- A successful response carries `ignored_args` (the top-level keys the op did
  not apply) and, when one is a near miss for a real field, `did_you_mean`
  (`{"namepsace": "namespace"}`). A `422 VALIDATION_FAILED` carries the same two
  fields in `detail`, and its message names each guess: `memory.get` with `key`
  is told `did you mean 'memory_key' for 'key'?`. That clause writes the key
  quoted and escaped, as
  [a refusal writes a name](errors.md#the-error-envelope-over-http), or as
  `(name not shown)`; the two fields hold the key as sent. The identity keys
  (`org`, `namespace`, `agent`, `user_id`, `session_id`, `run_id`), `consumer`,
  `traffic_class`, `explain` and the idempotency keys are never reported.
- An op that **changes state** (role `writer` or higher, or a viewer op that
  is audited or records state: any op the catalogue does not mark read-only)
  refuses a near-miss key with `422 UNKNOWN_ARGUMENT` and writes nothing: the
  write it would have made is not the one asked for. Its message writes the key
  as the `did you mean` clause above does, and `ignored_args` and `did_you_mean`
  hold the key as sent. A key the op declares it accepts and never reads, such
  as a removed field (`memory.set` and `memory.pin` take `await_verdict`), is
  served instead, named in `ignored_args` and guessed at no field.
- `memory.update` and `memory.update_by_id` refuse `pinned` with
  `422 UNKNOWN_ARGUMENT`. No other changes in the request take effect.
  To pin a fact, read it first. `memory.pin` writes a full version. Send the row
  identity, the value and every field you want to keep, including `char_limit`.
  Pass the row’s `content_sha256` as `if_match_sha256`. An admin can remove the pin
  with `memory.unpin`.
- A call is refused with `422 VALIDATION_FAILED` before it runs, on any op, when
  the keys the op has no field for cannot all be listed: one is empty or not
  valid UTF-8, or together they pass 2,048 bytes, each counted as the longer of
  its JSON and its header form plus two. The refusal names no key. So
  `ignored_args` and the header always name every key the op did not read. About
  a hundred names of 16 characters fit.
- The nested objects of `memory.apply` (`target`, `target.filter`,
  `target.search`, each entry of `target.rows` and the `expire`, `lock`, `label`
  and `demote` blocks) refuse a key they have no field for with
  `422 VALIDATION_FAILED`: a filter the caller did not write must not select
  rows. The key's entry in `detail.errors` has the type `extra_forbidden` and
  the key's path as `loc` (`["target", "filter", "tag_any"]`; a key that cannot
  be listed ends it at its parent,
  [the error envelope](./errors.md#the-error-envelope-over-http)). The call is
  refused before it runs, with `dry_run` on or off. Over MCP the refusal also
  names the field a near miss most likely meant ([MCP errors](./mcp.md#errors)).
- The assistant's chat route names a key of its body's `loom` object it does not
  read as `loom.<key>`, in `X-Loom-Ignored-Args` and in a whole answer's
  `ignored_args`, and refuses the same way when those keys cannot all be listed
  ([answer sets](../architecture/answer-sets.md#naming-more-namespaces)).
- A field removed from the wire is treated as unknown: served, and named in
  `ignored_args`, so an older client keeps running without the feature. A field
  removed from one of `memory.apply`'s nested objects is refused instead.
- An op may report a field it reads but did not apply. That field is listed
  first in `ignored_args` and in the header, before the unread keys.
  `memory.set_from_messages` does this for `agent_learnings=true` while
  `memory_extract_agent_learnings` is off.
- A request header Loom did not honour is named before both:
  `X-Loom-Unmapped-Person` from a caller that may not send it.

`X-Loom-Ignored-Args` joins percent-encoded UTF-8 names with commas. Decode each
component after splitting the header. JSON `ignored_args` retains the original names.
Ordinary field names such as `unknown_field` have the same header spelling. The unread
keys take at most 2,046 bytes of the header.

Operations and fields can change between releases. Nothing keeps a registry of removed
fields: `ignored_args` is how a client finds out that the server no longer reads something it
sends, and the catalogue below is how it checks what the server serves before relying on it.

## Degraded answers

A response served from a fallback or a partial read names it in `degraded`, a list of
`provider: effect (kind)` entries such as `rerank: input_order_kept (ReadTimeout)` or
`code_index: calls_tests_dropped (DatabaseError)` (`server/observability/degradations.py`).
The transport adds the request's entries to every op's response, over HTTP and MCP, and
leaves the key out when no fallback was noted. A budget or token cut is not a fallback
and is not listed (below): an answer without `degraded` may still be cut to its budget.
The HTTP status stays 200. An entry names a Loom error's code and message, or another
error's kind only; the full text is in the server log.

- `degraded` is the one field any op can carry. A fallback the op also reports in its own
  fields (an abstain reason, `skipped`, a `partial_reason`, a `*_failed` count, most of a
  section's `failed`, an `unknown` verdict) is listed there too.
- An op whose output declares `degraded` (`memory.set`, `memory.search`,
  `memory.set_from_messages`) lists its own entries first; the request's other entries
  follow. An entry is listed once, and a request records at most 8.
- `code.review_brief` also answers `complete`: true only when a brief was served whole and
  the response has no `degraded`. A brief its build would not store is not whole, whichever
  of its sections this read serves: a read that failed (some, such as `code.impact`'s
  `new_side_failed`, are listed only in a section's `failed`) or fell back, or an open PR's
  overlay a later read may complete. A cap or token cut leaves it true. A response without
  `complete`, from an older server, is not complete.
- A code enrichment cut by `LOOM_CODE_ENRICH_TIMEOUT_S` is listed: the store answered
  slowly. One cut by what is left of the request's own deadline is the budget working,
  not a fallback, and is not listed.
- A `builtin:local` rerank that scores fewer than the candidates it reads is listed as
  `rerank:local: partly_reranked (first K of N scored)`. In `code.search`, a head whose
  end its request's `deadline_ms` set is the budget working, named in `partial_reason`
  and not listed. A `context.pack` section's short head is listed, though its end comes
  from the pack's `deadline_ms`
  ([a short head](../operations/deployment.md#providers)).
- `answer: nesting_cut` marks an answer nested deeper than the encoder writes: every array
  and object below level 116 of the answer (the answer object is level 1) is served as
  `null`. Only a value stored without the [nesting bound](#request) is that deep. The
  stored row is unchanged, and what the answer keeps of the value nests deeper than a
  write accepts, so writing back what was read is refused. That holds over MCP too: a cut
  answer, and its replay, is not trimmed, so each `null` stays where its array or object
  was. A memory whose stored text nests deeper than the parser reads is served as that
  text, with no note. A `memory.update`, a `memory.update_by_id` or a `memory.move` that
  sends no value would store the served string in place of the value, so each answers
  422 `VALIDATION_FAILED` and the memory is unchanged.
- Over MCP the trimmed result keeps `degraded` at the top and drops the copies inside its
  sections; `loom_search` also ends its text with a `Degraded:` line. An idempotent
  replay answers the `degraded` its first answer carried, on either transport.
- An answer served from a fallback is not kept as a whole answer: `code.search` and
  `code.ask` do not cache it, `code.map` does not keep its map, the PR overlay that
  `code.callers` and `code.impact` read is not kept, `memory.ask` stores no precedent,
  `tracker.duplicate_check` keeps no answer for `code.bisect_candidates` to reuse, and
  `code.review_brief` serves the brief unstored (`stored: false`). Each judges the
  entries its own reads recorded, so one the request recorded before it does not stop
  the cache.
- A `code.search` literal read cut at its bound lists nothing, since a literal that many
  functions hold names no definition, and counts `retrieval_work.literal_read_cut`. A slow
  store can cut a rare literal's read too, so `code.search` and `code.ask` do not cache an
  answer built on it, `memory.ask` stores no precedent from it, and a decision's code
  discovery is deferred.
- Loom never takes back an entry of a fallback the served answer used. `degraded` can
  also name one from work the served answer replaced, which costs that answer a cache
  entry and hides nothing. Loom takes back entries of the work it drops here:
  - a document search that lost access to a mirrored document mid-request and answers
    from its ordinary pass takes back the lost render's entries, and the `memory.ask`
    attempt discarded for the same reason takes back all of its own;
  - a search pass or section the answer leaves out takes back its renders' entries: a
    wider pass it did not need, a repository-docs leg dropped past its deadline, an
    ordinary render that failed, and a `context.pack` knowledge section dropped for a
    failed read, whose failure the caller names;
  - a `context.pack` memory-stack section dropped for a failed read takes back all of
    its build's entries;
  - `loom_search`'s repository search also takes back what its legs recorded, as one
    group, when the whole search is dropped: a wider pass the section did not need, a
    search whose base search failed, and the knowledge section dropped for a failed read.
- Elsewhere an entry of replaced work stays, for example:
  - what a dropped pass's legs recorded before it rendered, such as
    `knowledge: lexical_leg_dropped`, unless the whole repository search is dropped;
  - `knowledge: widened_hits_dropped` from `loom_search`'s renewed knowledge ranking
    when the ordinary section is served in its place;
  - what a repository-docs leg's own legs recorded, when the leg is dropped at its
    renewal, and that renewal's `knowledge: repo_docs_dropped` when the search it
    belongs to is left out;
  - the first pass's render entries when the wider pass is served.
- Some caches keep a fallback with its entries and name them on each answer served from
  it, for:
  - `LOOM_CODE_STATUS_TTL_S`: a `code.index_status` or `code.repos` status;
  - 30 seconds: a failed constructor-coverage or `overrides` probe, `code.index_status`'
    symbol-stats or unit-risk count, and `code.coverage`'s gap counts, which are not
    published to other processes;
  - 60 seconds: a failed lag read of the `as_of` block, and a block built from it
    30 seconds more, so about 90 seconds in all; `code.search`'s coverage note;
  - 300 seconds: `code.search`'s personalization directories and the `code.path_guards`
    guard stage;
  - `LOOM_MEMORY_SEARCH_KEY_AXIS_AUTO_TTL_SECONDS`, `LOOM_MEMORY_SUMMARY_ENTITY_TTL_S`
    and `LOOM_MEMORY_CALIBRATION_NAMESPACE_MISS_TTL_S`: `memory.search`'s key-axis
    probe, summary-entity vocabulary and namespace calibration;
  - `LOOM_MEMORY_PENDING_DISCLOSURE_TTL_S` and
    `LOOM_MEMORY_NAMESPACE_HEALTH_FAILURE_TTL_S`: the pending-extraction count and
    namespace health;
  - `LOOM_CODE_FORK_UPSTREAM_MISS_TTL_S`: a fork lookup of `code.repos` that failed;
  - `LOOM_CODE_PR_OVERLAY_FILE_TTL_S`: the PR overlay's per-file parse and edge results,
    including a parse or call extraction that failed, which each overlay built from them
    names;
  - 5 seconds: `ops.incidents`' ClickHouse ping, worker streaks and the org's request
    counts; 60 seconds: its failing sources and its `source_contract` incidents per
    collection reach, read side by side, each cached on its own. A read that failed is
    cached as long, and named on every answer that serves it.
- A later page of `code.search`, `code.grep` or `memory.search` names the entries of the
  run that ranked its pool. What each page reads for itself (the risk block, context
  lines, definitions, tags, bodies) it notes on its own.
- Whether Loom is degraded now, rather than one answer, is
  [`ops.incidents`](./operations/ops.md#opsincidents)
  ([incidents](../operations/monitoring.md#opsincidents)).

## Discovering what a deployment serves

Read the catalogue once at start-up rather than probing routes and reading
404s or 422s.

| Source                                        | Carries                                                                                                |
| --------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `POST /v1/ops.capabilities` (any token, `{}`) | `build_commit`, `schema_version` and every operation                                                   |
| `GET /v1/operations` (no token)               | every operation's name, path, MCP tool, idempotency, replay, required role and latency budgets         |
| `GET /v1/api/openapi.json` (no token)         | the full JSON Schemas of every request and response                                                    |
| `POST /v1/code.index_status`                  | the code plane's own catalogue and index state, with each code op's `maturity`, `reach` and `toolsets` |

`ops.capabilities` answers `build_commit`, `schema_version`, `consumer_field`
(the request field that carries the consumer tag) and `ops`, one entry per
operation with its `name` and (`server/operations/capabilities.py`,
`capability_snapshot`; `server/insights/api/models_ops.py`, `OpCapability`):

| Field                                     | Meaning                                                                                                                                                                                             |
| ----------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `path`, `mcp_tool`                        | the HTTP path and the MCP tool name                                                                                                                                                                 |
| `required_role`                           | minimum role, `VIEWER` to `PLATFORM_ADMIN`                                                                                                                                                          |
| `budget_p99_ms`, `shape_budgets_p99_ms`   | the build's declared p99 target, overall and per request shape                                                                                                                                      |
| `held_budget_ms`, `held_shape_budgets_ms` | the p99 target this deployment holds your requests to, for the consumer this request resolves to: the declared one after its per-consumer and per-op overrides and `LOOM_LATENCY_BUDGET_MULTIPLIER` |
| `idempotent`, `audit`                     | safe to retry with no key; whether success writes an audit row                                                                                                                                      |
| `replays`                                 | whether a retry sent with the first call's `Idempotency-Key` gets its stored answer (see [Idempotency](#idempotency)); false for a `read` op and a `no replay` op, whose retry runs again           |
| `request_fields`, `response_fields`       | the input and output fields, sorted                                                                                                                                                                 |
| `mcp_tier`, `toolsets`                    | `core`, `code`, `extended` or `hidden` on the MCP surface, and the `?toolset=` listings that include the op                                                                                         |

Set a client timeout with headroom above `held_budget_ms`: a call may run past it. Send
`ops.capabilities` the same `consumer` as your other calls, so it resolves the consumer they
do. The held budgets follow the deployment's runtime overrides, which an administrator may
change at any time: read them again after a run of timeouts. A held budget of `0` or less
(an override of `0`, or a `LOOM_LATENCY_BUDGET_MULTIPLIER` of `0` or below), or none (an
older build; the Rust SDK reads it as `0`), is not usable: read `budget_p99_ms`.

Without `reply_chars` the HTTP answer lists every op. A reply cut to its budget, as the whole
catalogue is over MCP, ends at an op and names the call that lists the ops after it in
`cut.next` and in `next_cursor`, the `cursor` to send
([reply budget](./read-envelope.md#reply-budget)).

Both SDKs wrap this: `probe(...)` compares your needs with the catalogue and
names what is missing, and `capabilities()` pairs it with what the token may
call ([Python](./python-sdk.md#calling-operations),
[TypeScript](./typescript-sdk.md#probe-before-you-rely)). Between two builds,
`scripts/codegen/wire_changelog.py <rev_a> <rev_b>` lists the operations and fields that
changed ([code generation](../development/code-generation.md#wire-changelog)).

## The consumer tag

Every operation accepts `consumer`, an identifier of up to 64 characters for the
client or product making the call (`qa-agent`, `support-bot`, a benchmark name).
It is a column on `loom.agent_events` and `loom.audit_log`, so a consumer's
calls, errors, latency, spend and outcome feedback are one `GROUP BY`; operators
read it through `POST /v1/admin/consumers`.

- A call without one is recorded under the token's subject class
  (`service-account`, `user` or `anonymous`).
- `loom mint-token --consumer NAME` binds the tag to a credential: every request
  under that token is attributed to `NAME` whatever its body says, and its
  ledger rows record the source as `claimed` rather than `self-reported`.
- Latency budgets can be set per consumer as well as per operation
  (`POST /v1/admin/budget.set` with `consumer`, or
  `LOOM_LATENCY_BUDGET_OVERRIDES_BY_CONSUMER`).
- Both SDKs take `consumer` at construction and stamp it on every body that
  does not name its own.

## Client and server versions

The server does not gate on client versions: an SDK or plugin of any version calls what the
server serves, and the catalogue above says what that is. A removed op is the exception: the
server answers it as an unknown operation, whichever SDK sends it: a POST to `/v1/<name>`
that names no operation answers `404 UNKNOWN_OP` with `did_you_mean`, the closest operation
names, as `loom_op` answers over MCP. `decision.chain` is
removed, so an SDK from an earlier release that calls it gets that answer; call
`memory.chain` instead. One more exception: a Rust SDK client whose upstream change-kind
enum has no `Unknown` variant fails to read an answer that carries an upstream change of
kind `refuted`, `set_aside` or `reinstated`, and one whose incident-kind enum has no
`Unknown` variant fails to read an `ops.incidents` answer that lists a `source_contract`
incident ([rolling upgrades](../architecture/rolling-upgrades.md)), so upgrade Rust SDK
clients together with the server. The SDKs name themselves in
`User-Agent` and `X-Loom-SDK` (`loom-py/<version>`, `loom-ts/<version>`). The server reads
`X-Loom-SDK` for one default alone, which per-item content a read serves an earlier client
that does not send `include_per_item`
([which reads serve per-item content](../architecture/access-lists.md#which-reads-serve-per-item-content));
attribute calls with the [consumer tag](#the-consumer-tag).
An op an SDK has no method for is still reachable by name (`call` in Python, `callRaw` in
TypeScript). The Claude Code and Codex plugins run on the client machine, so a server deploy
does not change them; update them through the client's plugin manager
(`claude plugin update clickhouse-loom@loom`).

## Idempotency

Every op but a `read` op and one of kind `idempotent, no replay` or `write, no replay` in
the [operations reference](./operations.md#reading-the-table) takes an `Idempotency-Key`
header (`server/core/idempotency.py`), so a write that is not idempotent applies once
however often it is sent with its key:

- The first successful response is stored in `loom.idempotency` for 24 hours,
  keyed by the caller's org, its subject and the end user its token is pinned to
  (`read_user_id`), each party the call runs through, the op and the key. The parties
  are the caller acting for the subject (a trusted caller that sends
  `X-Loom-On-Behalf-Of`, or the issuer of an end user's token), the bot of a delegation
  token and the agent an end user's token names. It is filed under the org the call
  acted in, and an erasure in that org removes it.
- A retry with the same key and the same body gets the stored body with
  `X-Idempotent-Replay: true`. The same key with a different body is
  `409 IDEMPOTENT_CONFLICT`. A retry sent while the first call still runs, on any
  replica, answers `503 IDEMPOTENT_IN_PROGRESS` with `Retry-After: 1`.
- A keyed call fails closed: when its stored answer cannot be read, or it has none and
  its in-progress claim cannot be taken, it answers `503 BACKEND_UNAVAILABLE` with
  `retryable: true` and `reason: "idempotency_unavailable"`, and runs nothing. Under the
  Postgres memory authority, which keeps both in Postgres, a Postgres that cannot answer
  refuses it the same way. Send it again with the same key. A stored answer or a
  conflicting body needs no claim, so it is still answered while only the claim store is
  down.
- A call of `knowledge.source.update` sent with `dry_run: true` stores no answer and
  takes no claim: it changes nothing and answers what its caller may read then, so a
  retry with the same key runs it again and a key sent again is never a conflict.
- The answer is stored once the call has run. When that store fails, a retry runs the
  call again, except for the writes that record their key with what they write:
  `memory.update` and `memory.update_by_id` (on the revision they write, or in its
  Postgres commit once every replica runs a release that reads such a commit), and
  `memory.set`, `memory.bulk_set` and `memory.append_batch` under the Postgres memory
  authority. A retry of one of those answers what the first call wrote, marked
  `idempotent_replay: committed`, with `X-Idempotent-Replay: true`, and writes nothing.
- A retry is the same caller's when it is sent under a token of the same org and
  subject pinned to the same end user, or with no pin when the first call had none,
  through the same parties, or through none when the first call ran through none.
  Under any other token or party of the subject the call runs and stores its own answer.
- "The same body" is the op's validated input, so a key sent over HTTP replays
  over MCP (as the `_idempotency_key` argument) and back.
- A stored answer records each namespace the call's handler was admitted on by the
  gate's check, with the role, beside the namespace the role gate checks: the pattern's
  namespace of `blacklist.sweep`, `from_namespace` of `skill.fork`, the name
  `namespace.register` registers. A retry gets the stored answer while its caller holds
  each recorded role there. Otherwise the call runs as one sent with no key: the handler
  answers, with no `X-Idempotent-Replay`, and the stored answer stays for a caller who
  holds them. A retry of `tracker.source.remove` that runs this way answers
  `NOT_A_SOURCE` once the removal landed, and a client reads that as done; one of
  `tracker.source.set_mapping` that its handler still admits (a token that does not name
  a restricted namespace of the source) writes the same mapping again. A call whose
  handler was admitted on more than 32 such namespaces stores no answer, so its retry
  runs: a retry of `code.repo.remove_all` past the bound answers `NOT_A_REPO` once the
  named branch is retired, and a client reads that as done.
- These admissions record nothing, and a retry is served the stored answer without
  them: an org-wide or platform role a handler reads from the token, a role map or a
  write claim the handler reads from the token itself, the join rule of `namespace.join`,
  and the right of the owner a first write named to complete that namespace's
  registration. A retry of a completion that handed the namespace to another owner is
  therefore served the first call's answer. The
  [row-scoped operations](../architecture/security.md#row-scoped-operations) section
  holds the full list, and the admissions a handler decides itself and records.
- The stored answer of a call addressed by a row's id (`memory.update_by_id`,
  `memory.apply_everywhere`, `memory.verify`, `memory.redact`, `blacklist.remove`,
  `decision.review`, `assistant.feedback.close`) records the namespace that held the row. A retry gets it once
  its caller holds the op's role on that namespace, wherever the row is by then.
  Otherwise the call runs as one sent with no key: the handler answers, as for an
  id no namespace holds where the caller does not reach the row, with no
  `X-Idempotent-Replay`, and the stored answer stays for a caller the namespace
  admits.
- A `read` op and an op of kind `idempotent, no replay` or `write, no replay` store no
  answer: a call repeated with one key runs again, and a reused key is never a
  conflict. `GET /v1/operations` and `ops.capabilities` name each op's `replays`: false
  for these ops. A `write, no replay` op is not made safe to resend by a key: its
  handler answers a repeat, as `grants.accept_invite` answers its accepter the role they
  hold now. A call of any other op whose answer is checked against its caller's access to
  a mirrored document before it is sent stores no answer either and runs again when
  repeated: a list of held values (`knowledge.source.held`) that holds such a document is
  one.
- A call of an op that is not a content write stores no answer when it served an item
  whose namespace could not be read: the stored answer would record less than the call
  served, so a call repeated with the key runs again and marks its run incomplete again
  ([run reads](../features/runs.md#run-reads-and-parent-runs)). A content write
  (`memory.set`, `task.create`) stores its answer all the same, since running it again
  would apply the write a second time.

The TypeScript SDK sends a fresh key with every call of an idempotent op that is
not read-only. The Python SDK sends one with every op call, except a call of a
read-only op, and the server ignores it where it keeps no replay of the call; it resends a
call refused with `reason: "idempotency_unavailable"` with the same key.
Neither sends a key for a read-only op unless the caller passes one. Pass your
own key to make a retry across processes replay.

An answer of the assistant is not replayed. Its turn key, `turn_key` on
`assistant.ask` and `loom.turn_key` in the body of `POST /v1/assistant/chat/completions`
(1 to 128 letters, digits, `.`, `_`, `:` or `-`), makes a repeat of the question from the
same caller answer `409 ANSWER_ALREADY_STARTED` with `detail.reason` `running` or
`completed` and the first answer's `detail.run_id`, on any replica, while that answer
runs and for `assistant_turn_key_window_s` after it completes. A whole answer runs until
its response has gone out, so a repeat sent the moment that response arrives can still
read `running`. A key out of shape is `422 VALIDATION_FAILED` with
`reason: "turn_key_invalid"`. When the claim cannot be checked the answer runs, and its
completion reads `turn_key_checked: false`
([turn keys](../architecture/assistant.md#turn-keys)).

## Pagination

Three shapes; each op's schema says which it takes.

| Shape  | Request                     | Response                                            | Ops                                                                                                                        |
| ------ | --------------------------- | --------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| cursor | `limit`, `cursor`           | `next_cursor` (empty when done), `has_more` on some | `knowledge.list`, `conversation.list`, `audit.list`, `memory.recall`, `memory.export_evidence`, `code.search`, `code.grep` |
| offset | `limit`, `offset`           | `total` / `truncated`, or `next_offset`             | `memory.list`, `memory.recall`, `conversation.get`, `context.fetch`, `code.impact`, `code.context_packs`                   |
| handle | `paging: true`, then `page` | `next_page`, `page_offset`, `candidates_total`      | `memory.search`: the next page is served from the ranked list the first call parked, without retrieving again              |

Cursors are opaque; pass them back unchanged. The TypeScript SDK's
`paginate` walks a cursor-paginated op for you.

## Rate limits

Every call that names a namespace the gate checks draws from token buckets keyed by
namespace and **op class** (a call to an op whose namespace only its handler checks draws
its org's bucket: [rate limits](../architecture/failure-and-recovery.md#rate-limits)):
`memory`, `memory.read` (exact-key reads such as
`memory.get`), `memory.import`, `knowledge.search`, `knowledge.query`,
`knowledge.read` (the other `read_only` knowledge ops, `knowledge.inspect`,
`knowledge.schema_checks.list`, `knowledge.grep` and `knowledge.citations.check` aside,
the writer reads `knowledge.corrections.get`,
`knowledge.corrections.list` and `knowledge.source.worker_resources`, and the
admin reads `knowledge.suites.get`, `knowledge.suites.list`,
`knowledge.suites.results`, `knowledge.gaps.list`,
`knowledge.query_history.list`, `knowledge.source.worker_profiles`,
`knowledge.source.push_status`, `knowledge.source.worker_assign_preview` and
`knowledge.access.explain`),
`knowledge.citations.check`,
`knowledge.add`,
`code`, `insights.query`, `live.query`, `assistant.ask` (its chat route too),
`skill.delete`,
`source.worker.poll` (`knowledge.source.worker.claim`, `knowledge.source.worker.stored`
and `knowledge.source.worker.renew`), `source.worker.write`
(`knowledge.source.worker.commit`, `knowledge.source.worker.put` and
`knowledge.source.worker.put_identities`), `run.progress` and `default` (`server/core/ratelimit.py`,
`DEFAULT_LIMITS`). Every tier that applies to the call must admit it:

| Tier         | Key                                                         | Default (burst / per second)                                                                                                                                                                                                                                                                                                                                                                                                                |
| ------------ | ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| namespace    | (namespace, op class)                                       | `memory` 100 / 17, `memory.read` 300 / 50, `memory.import` 10 / 2, `knowledge.search` 20 / 3, `knowledge.query` 20 / 3, `knowledge.read` 50 / 10, `knowledge.citations.check` 10 / 1, `knowledge.add` 10 / 2, `code` 60 / 10, `insights.query` 20 / 3, `live.query` 20 / 3, `assistant.ask` 10 / 1, `skill.delete` 10 / 1 a minute, `source.worker.poll` 20 / 2, `source.worker.write` 40 / 0.5, `run.progress` 100 / 50, `default` 50 / 10 |
| org          | (verified token org, op class)                              | 3 × the namespace limit, so a tenant with many namespaces cannot sustain many times one namespace's budget; `source.worker.poll` 200 / 40 and `source.worker.write` 200 / 20, since each agent polls its own namespace                                                                                                                                                                                                                      |
| slot         | (org, kind of call, token org and subject, op class)        | For a draw that names no namespace (below): the namespace limit of the op class. No override sizes it and it has no setting of its own; the replica share and a carved-out class's fraction apply as to a namespace's bucket. It has no actor bucket                                                                                                                                                                                        |
| actor        | (namespace, token subject)                                  | `LOOM_RATELIMIT_ACTOR_FRACTION` × the namespace limit; the default 1.0 creates no actor bucket                                                                                                                                                                                                                                                                                                                                              |
| subject      | (verified token org, credential, op class)                  | `LOOM_RATELIMIT_SUBJECT_FRACTION` × the org limit (default 1.0); the credential is the token's issuer for an end user's token, and a trusted caller has no subject bucket                                                                                                                                                                                                                                                                   |
| trust domain | (verified token org, trust of an agent's subject, op class) | `source.worker.poll` and `source.worker.write` only, for a service account's token whose subject is `sa:<trust>:<agent>`: the org limit divided by the trust domains of the org that made an attempt in that class in the last minute, never under one token of burst. One active domain has the whole org limit; no setting and no override, the share follows the org limit                                                               |
| bot          | (verified token org, the bot behind the call)               | None: a platform admin sets the bot's own `rate_per_s` (`burst` defaults to one second's calls) and `daily_requests` over a rolling 24 hours, drawn with the org and subject buckets by its own token, a delegation it holds or a trusted caller acting for it; `daily_cost_usd` is checked after authorization                                                                                                                             |

- The rates are deployment-wide targets: each process's bucket refills at the rate
  divided by the live serving replicas in `loom.instances` (at least
  `LOOM_REPLICA_COUNT`, which is also the count while those rows cannot be read),
  further divided by `LOOM_WEB_WORKERS` unless the web workers share one bucket file
  (`LOOM_RATELIMIT_SHARED`). Each keeps the configured burst; `skill.delete` and the
  `identity.members_in` bucket below divide their burst the same way, never under one
  token ([replicas](../operations/replicas.md#rate-limits)).
- `identity.members_in` also draws, in its handler before it reads anything, one token
  from a bucket of its own keyed (verified token org, the token's bearer, never a person
  it acts for): a burst of `LOOM_IDENTITY_MEMBERS_IN_PER_MINUTE` (default 60), then that
  many a minute. Each copy holds the burst and the rate divided by the copies, never
  under one token, so a caller whose calls all reach one copy is refused once that
  copy's share is spent, and a setting below the number of copies admits one call at
  each. Its 429 reports `tier` `subject`.
- The org, subject and trust-domain buckets are drawn as soon as the token is verified
  and the body parsed, before authorization reads anything; the namespace and actor
  buckets after authorization. A call refused before its handler starts gets its org
  token and its trust domain's back, never its subject token; a trusted caller, which
  has no subject bucket, keeps both spent; a call a history rule refuses in its handler
  keeps its charge ([rate limits](../architecture/failure-and-recovery.md#rate-limits)).
- Traffic class `bench` draws from its own bucket sized by
  `LOOM_RATELIMIT_CLASS_FRACTIONS` (default `{"bench": 0.5}`), so a benchmark
  never spends production's budget.
- `POST /v1/admin/ratelimit.set` installs a per-namespace or per-org override
  for one op class; its `capacity` is at least 1, the token one call costs. A
  namespace override applies to calls that name that namespace, and sizes no slot. A
  `namespace` override names no org and applies to the namespace of that name in every
  org: it is installed or cleared with auth off, or by a caller that every org of the
  namespace directory, and on a cell every org the cell holds, admits, and any other
  caller answers 403 `AUTH_INSUFFICIENT`. It is
  stored in `loom.runtime_overrides` and every process adopts it within
  `LOOM_RUNTIME_OVERRIDES_REFRESH_SECONDS` (default 10), so it survives a restart;
  `clear: true` removes it. Bucket fill stays per host. With `{org, subject}`, where
  `subject` is a bot's `sa:<name>` or name in that org, it sets the bot's own quota from
  any of `rate_per_s` (above 0, at most 10,000), `burst` (1 to 100,000, only with a rate),
  `daily_requests` (0 to 10^9) and `daily_cost_usd` (0 to 10^6), at least one of them
  bounding something; an unset field adds no bound. Each replica's copy of the daily
  request bucket holds its share of `daily_requests`, so a client pinned to one replica is
  refused after that share. The bot's quota is listed in `/v1/admin/bots.list` (`quota`).
- An empty bucket answers `429 RATE_LIMITED` with `Retry-After`, the
  `X-RateLimit-*` headers, `detail.retry_after_s` and `detail.tier`, the bucket that
  refused the call: `namespace`, `slot`, `org`, `actor`, `subject`, `trust_domain`,
  `bot_rate` or `bot_daily_requests`. A bot's refusal names the bot and its bound
  (`detail.bot`, `detail.limit`) with the same `reason`; past its daily cost bound the
  reason is `bot_daily_cost` (`detail.limit_usd`, `detail.spent_usd`). An MCP refusal
  carries the same `tier`. Both SDKs pace on these headers and wait out a 429 for up to
  15 s per call by default.
- A rate limiter that raises refuses the call with 503 `BACKEND_UNAVAILABLE`, reason
  `rate_limiter_unavailable` and `retry_after_s` 5, unless an operator set
  `LOOM_RATELIMIT_ON_ERROR` to admit a person's own interactive reads or every call.
- A draw that names no namespace draws a slot where a namespace's bucket would be: a
  bucket of the caller's own in the org the call acts in, keyed on the kind of call and
  on the token's org and subject, whatever end user the token is pinned to. No call
  that names a namespace draws a slot, whatever the name, and the org's bucket is drawn
  with the slot. The callers with no token share one slot a kind. Such draws are the
  session end of `DELETE /mcp`, an MCP `initialize` sent with a verified token
  ([MCP](./mcp.md)), the two below, and the
  [capacity observation](../architecture/cells.md#capacity-observations), whose one
  slot names no caller and no org and draws no org's bucket.
- `knowledge.source.worker.claim` names no namespace: it draws its buckets on the
  calling agent's own namespace, or for a subject that is no agent's on a slot of the
  caller's own, and its 429 carries `Retry-After` and `detail.retry_after_s` without
  the `X-RateLimit-*` headers.
- A `code.*` call refused for naming no namespace draws no bucket for itself. Reading
  the code namespaces its refusal names draws the `code` class's buckets on a slot of
  the caller's own, and the org's. With one of them empty the call is still
  answered its refusal, without the names.

Rate-limit tuning for a deployment is in
[Performance tuning](../guides/performance-tuning.md).

## Errors

A non-2xx response carries one envelope, `{"detail": {"code", "message", …}}`.
Match on `code`, never on the message. The envelope, retry rules, a
common-errors table with fixes, and the generated list of every code the server
answers with (including `SCHEMA_PENDING`, `OVERLOADED` and `BACKEND_TIMEOUT`,
the three faults a caller should retry or wait out) are in the
[errors reference](./errors.md).

## Related

- [Operations reference](./operations.md): every op with its role and kind.
- [Errors reference](./errors.md).
- [MCP](./mcp.md): the same ops as MCP tools.
- [Adding an operation](../development/adding-an-operation.md): declaring an op and regenerating the derived files.
